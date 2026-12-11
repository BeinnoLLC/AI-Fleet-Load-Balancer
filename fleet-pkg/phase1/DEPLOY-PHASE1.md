# Site controller, phase 1 - deploy guide

## What this is
A small program for the always-on Ubuntu VM at the remote site. It:
- joins the main machine ("hub", .11) with a one-time join token and then sends a heartbeat every 45 s (uptime, disk, load, version), so the main side sees the site online or offline;
- updates itself from the hub: it checks every ~15 min, downloads the new release, verifies the signature and checksum, switches to it atomically, health-checks it, and goes back to the old version by itself if the check fails;
- gives the main machine (Hermes / Claude on .11) a restricted way in over SSH: a user called `fleet` with a short, fixed list of things it may do as root.


It only makes outbound connections. It opens no listening port. Windows GPU nodes and glm-4.7-flash come in phase 2; the `fleetctl nodes|deploy|rollout|exec` commands exist as placeholders.

Requirements on the VM: Ubuntu 22.04 or newer (desktop or server; any Debian-like with systemd), python3 3.9 or newer (stdlib only, nothing is pip-installed), root access once for the install, outbound internet, and a way to reach https://fleet.beinno.com (Cloudflare Access token).

## 1. On the main machine (.11) - one time
Links go through Cloudflare only (no Tailscale, no VPN). Path: VM -> Cloudflare Access (service token) -> tunnel -> NginxProxyManager -> .11:11434, with NPM allowing only `/fleet/*` and blocking `/fleet/admin*`.
1. Enable the control channel in the front (not live until restarted): `sudo ~/.hermes/backups/ollama-20261211/apply-11-hub.sh` (adds `FLEET_ROLE=hub` and `FLEET_STATE_DIR` as a drop-in, restarts the front).
2. Key and admin token: `cd ~/workspace/openjev-ollama && .venv/bin/python fleetctl.py hub init` (admin token printed once). Note the key **fingerprint**; the VM installer shows it for you to compare.
3. Stage the bootstrap package (the zip and your PUBLIC key, no secrets) and publish a release:
   ```
   fleet-pkg/build-phase1.sh
   .venv/bin/python fleetctl.py hub bootstrap --zip ~/.hermes/backups/ollama-20261211/site-controller-phase1.zip --main-key ~/.ssh/id_fleet.pub
   .venv/bin/python fleetctl.py hub publish --channel site-controller
   ```
4. One-time join token (shown once, 24 h, single use): `.venv/bin/python fleetctl.py hub token create --label medianet-vm --ttl 24h`
5. Cloudflare/NPM side: Access policy with a service token on `fleet.beinno.com` (the machine caller sends `CF-Access-Client-Id` / `CF-Access-Client-Secret`); NPM host -> .11:11434 allowing only `/fleet/*`.

The hub treats every request as proxied: X-Forwarded-For / CF-Connecting-IP are used for the audit log only. Join, heartbeat and release downloads work from any client IP. The admin API refuses any request that carries those headers, so it cannot be reached through the tunnel.

## 2. On the VM (Ubuntu desktop is fine)
Paste ONE line (works with sudo-rs, which ignores `sudo -E`; kept in a file on .11; it asks for the two Cloudflare values with hidden input, so nothing secret lands in shell history or in `ps`):
```
read -rsp 'CF client id ' i; echo; read -rsp 'CF client secret ' s; echo; e=$(mktemp); f=$(mktemp); printf 'CF_ACCESS_CLIENT_ID=%s\nCF_ACCESS_CLIENT_SECRET=%s\n' "$i" "$s" > "$e"; printf 'header = "CF-Access-Client-Id: %s"\nheader = "CF-Access-Client-Secret: %s"\n' "$i" "$s" | curl -fsS -K - -o "$f" https://fleet.beinno.com/fleet/bootstrap/install && sudo env CF_ENV_FILE="$e" sh "$f"; rm -f "$e" "$f"; unset i s
```
It downloads the installer script, which downloads the package and your public SSH key from the hub, and runs `install.sh`. That asks for the join token (hidden), shows the hub key fingerprint to confirm, then does:
create user `fleet` (password locked, in `systemd-journal`); add the main key to its `authorized_keys` as `restrict,pty` (optionally `--ssh-from <cidr>`); install under `/opt/openjev-fleet`; install the sudoers drop-in; write `/etc/openjev/site.env` (mode 600: hub, join token until first join, pinned key, the Cloudflare token); start the heartbeat service and update timer.

Manual alternative: unzip the package, `sudo env CF_ENV_FILE=<file> ./install.sh --main-key ./main-key.pub` (`--hub` defaults to https://fleet.beinno.com; `--dry-run` previews; the Cloudflare values come from the environment or hidden prompts).
Then on .11: `fleetctl hub nodes` (shows `pending`) and `fleetctl hub approve <name>` (skip with `--auto-approve` on the token).
Verify: `fleetctl status` on the VM; `curl` of `/fleet/sites` through the edge (with the CF headers) shows `online: true`.

## 3. What the `fleet` user may do (exactly)
`/etc/sudoers.d/openjev-fleet` allows only `/usr/local/sbin/openjev-fleet-root` with these arguments: `update`, `update --check`, `update --force`, `update --version <V>`, `rollback`, `restart`, `apt-update`, `apt-upgrade`. The wrapper is root-owned, validates its arguments, and runs only fixed commands. Not allowed: shells, arbitrary commands, installing packages, editing files, rebooting. `fleet` is in group `systemd-journal`, so `fleetctl logs` works without sudo. Review it with `sudo cat /etc/sudoers.d/openjev-fleet`.

For stricter control, give the Hermes bot a read-only key by prefixing its line in `/home/fleet/.ssh/authorized_keys` with `command="/usr/local/bin/fleetctl gate --mode ro"`: it can then run only `version|status|logs|nodes|selfcheck|audit`. A second key with `--mode rw` adds `update|rollback|restart`.

## 4. Hermes / OPS bot access (later step, nothing was edited)
SSH control will go through Cloudflare too: a tunnel hostname `vm-ssh.medianetcafe.com` on the VM (`cloudflared`), and on .11 `cloudflared access ssh` as ProxyCommand, behind an Access policy. Proposed `~/.ssh/config` entry once that exists:
```
Host site-vm
  HostName vm-ssh.medianetcafe.com
  User fleet
  IdentityFile ~/.ssh/id_fleet
  IdentitiesOnly yes
  BatchMode yes
  ConnectTimeout 8
  ProxyCommand cloudflared access ssh --hostname %h
```
Proposed owner: `beinno-vms`, read-only by default (`ssh site-vm fleetctl status|version|logs`); changes (`update|rollback|restart`) need the bot's normal approval. Because sshd then sees the connection from localhost, leave `--ssh-from` at its default (any) and rely on Access plus the key.

## 5. Updates and rollback
- Automatic: `openjev-fleet-update.timer` (boot + 3 min, then every 15 min). Manual: `fleetctl update` (`--check` only looks, `--force` reinstalls).
- Trust: the hub signs every release manifest (Ed25519). The VM pins the hub's public key at install time and refuses anything that does not verify, or whose size or sha256 differs from the signed manifest, or whose zip tries to write outside its folder.
- Swap: new files go to `/opt/openjev-fleet/releases/<version>`, then the `current` link is switched atomically (`previous` keeps the old one), then the heartbeat service restarts. If it does not report a good heartbeat within 120 s, the link is switched back, the bad version is remembered and not retried, and the journal says why.
- Manual rollback: `fleetctl rollback`. History: `fleetctl version` (shows last update result).
- Ollama is never touched by this program.

## 6. Monitoring
`GET /fleet/sites` on the hub returns name, online, last seen, version, load and uptime for each approved site (no tokens, no addresses). On .11: `fleetctl hub nodes` shows more (disk, memory, last update result) and `fleetctl hub audit` lists every join, approval, revoke and publish. A site counts as offline after 150 s without heartbeat. (Showing it on the /gpu dashboard page is not done yet.)

## 7. Revoke / remove
- Cut a VM off: `fleetctl hub revoke site-vm` (its token stops working immediately). Re-enable with `approve`.
- Uninstall on the VM: `sudo ./uninstall.sh` (keeps data) or `sudo ./uninstall.sh --purge` (removes /opt/openjev-fleet, /var/lib/openjev-fleet, /etc/openjev and user `fleet`).

## 8. Troubleshooting
| Symptom | Check |
|---|---|
| installer cannot fetch the hub key | front not restarted with FLEET_ROLE=hub (the edge then answers 404), wrong Cloudflare id/secret (302 to a login page), or NPM path rule |
| `fleetctl status` says hub_reachable false | same as above; `fleetctl logs` |
| heartbeat 403 "node is pending" | approve it on the hub |
| heartbeat 401 | token revoked or the hub state was reset; re-install with a new join token (`rm /var/lib/openjev-fleet/node.json` first) |
| update says "signature INVALID" | the hub key changed or the release was tampered; compare fingerprints, never use --force around it |
| SSH from .11 refused | `from=` restriction set with `--ssh-from`, or the cloudflared SSH hostname is not set up yet |
