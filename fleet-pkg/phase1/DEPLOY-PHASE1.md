# Site controller, phase 1 - deploy guide

## What this is
A small program for the always-on Ubuntu VM at the remote site. It:
- joins the main machine ("hub", .11) with a one-time join token and then sends a heartbeat every 45 s (uptime, disk, load, version, Tailscale IP), so the main side sees the site online or offline;
- updates itself from the hub: it checks every ~15 min, downloads the new release, verifies the signature and checksum, switches to it atomically, health-checks it, and goes back to the old version by itself if the check fails;
- gives the main machine (Hermes / Claude on .11) a restricted way in over SSH: a user called `fleet` with a short, fixed list of things it may do as root.

It only makes outbound connections. It opens no listening port. Windows GPU nodes and glm-4.7-flash come in phase 2; the `fleetctl nodes|deploy|rollout|exec` commands exist as placeholders.

Requirements on the VM: Ubuntu 22.04 or newer (any Debian-like with systemd), python3 3.9 or newer (stdlib only, nothing is pip-installed), root access once for the install, outbound internet, and a way to reach the hub (Tailscale recommended).

## 1. On the main machine (.11) - one time
1. Enable the control channel in the front (not live until you restart it):
   ```
   sudo mkdir -p /etc/systemd/system/ollama-openjev-front.service.d
   printf '[Service]\nEnvironment=FLEET_ROLE=hub\nEnvironment=FLEET_STATE_DIR=/home/hazemhagrass/workspace/openjev-ollama/fleet-state\n' | sudo tee /etc/systemd/system/ollama-openjev-front.service.d/20-fleet-control.conf
   sudo systemctl daemon-reload && sudo systemctl restart ollama-openjev-front
   ```
2. Create the signing key and admin token (the admin token is printed once; store it in your password manager):
   `cd ~/workspace/openjev-ollama && .venv/bin/python fleetctl.py hub init`
   Note the **fingerprint**; the VM installer will show it for you to compare.
3. Publish the first release: `.venv/bin/python fleetctl.py hub publish --channel site-controller`
   (run it again whenever the controller code changes; VMs pick it up within ~15 min).
4. Create a join token for the VM (shown once, valid 24 h, single use):
   `.venv/bin/python fleetctl.py hub token create --label site-vm --ttl 24h`
   Give it to the person at the VM. Never put it in git or chat logs.

How the VM reaches the hub (pick one):
- **Tailscale (recommended)**: install Tailscale on .11 too (`curl -fsSL https://tailscale.com/install.sh | sh`, then `sudo tailscale up`). Hub URL for the VM: `http://<tailscale-ip-of-.11>:11434`.
- **Public hostname, interim**: `https://llmstudio1.hazemhagrass.com` already goes Cloudflare -> NginxProxyManager -> .11:11434. Only the token-protected `/fleet/*` endpoints are used. The admin endpoint refuses any request that came through a proxy, so it is not usable from the internet.
- **WireGuard** works equally well as a tunnel: give both ends a wg address and use the .11 wg address as the hub URL. It needs manual key and peer management, so Tailscale is simpler.

## 2. On the VM
```
unzip site-controller-phase1.zip && cd openjev-site-controller
scp user@main:~/.ssh/id_fleet.pub ./main-key.pub        # PUBLIC key only
sudo ./install.sh --hub http://100.x.y.z:11434 --name site-vm --main-key ./main-key.pub
```
Preview first with `--dry-run` (changes nothing). The installer will: install Tailscale if you agree (official script), create user `fleet` (password locked), add the key to `/home/fleet/.ssh/authorized_keys` with `from="<tailnet>",restrict,pty`, install the program under `/opt/openjev-fleet`, install the sudoers drop-in, ask for the join token (hidden input, stored in `/etc/openjev/site.env` mode 600 and deleted after the first successful join), fetch and show the hub key fingerprint for you to confirm, and start the heartbeat service and the update timer.

Then, on the VM: `sudo tailscale up --hostname=site-vm` (log in with your own account or your own auth key; nothing here ever stores one).
Tell the main-machine side the VM's Tailscale IP (`tailscale ip -4`; it is also sent in every heartbeat).
Back on .11: `fleetctl hub nodes` (shows `pending`), then `fleetctl hub approve site-vm`. Use `--auto-approve` when creating the token to skip this step.

Verify: `fleetctl status` on the VM; `curl http://<hub>/fleet/sites` shows `online: true` within a minute.
Nothing public: `sudo ss -tlnp` must show only sshd (and tailscaled if it listens); this package adds no listener.

## 3. What the `fleet` user may do (exactly)
`/etc/sudoers.d/openjev-fleet` allows only `/usr/local/sbin/openjev-fleet-root` with these arguments: `update`, `update --check`, `update --force`, `update --version <V>`, `rollback`, `restart`, `apt-update`, `apt-upgrade`; plus `/usr/bin/tailscale status`. The wrapper is root-owned, validates its arguments, and runs only fixed commands. Not allowed: shells, arbitrary commands, installing packages, editing files, rebooting. `fleet` is in group `systemd-journal`, so `fleetctl logs` works without sudo. Review it with `sudo cat /etc/sudoers.d/openjev-fleet`.

For stricter control, give the Hermes bot a read-only key by prefixing its line in `/home/fleet/.ssh/authorized_keys` with `command="/usr/local/bin/fleetctl gate --mode ro"`: it can then run only `version|status|logs|nodes|selfcheck|audit`. A second key with `--mode rw` adds `update|rollback|restart`.

## 4. Hermes / OPS bot access (proposal, nothing was edited)
Add to `~/.ssh/config` on .11:
```
Host site-vm
  HostName <tailscale-ip-or-name-of-the-VM>
  User fleet
  IdentityFile ~/.ssh/id_fleet
  IdentitiesOnly yes
  BatchMode yes
  ConnectTimeout 8
  StrictHostKeyChecking accept-new
```
Proposed owner: `beinno-vms` (OPS group), read-only by default: `ssh site-vm fleetctl status`, `fleetctl logs -n 200`, `fleetctl version`. Changes (`fleetctl update`, `fleetctl rollback`, `fleetctl restart`) need the bot's normal approval step.

## 5. Updates and rollback
- Automatic: `openjev-fleet-update.timer` (boot + 3 min, then every 15 min). Manual: `fleetctl update` (`--check` only looks, `--force` reinstalls).
- Trust: the hub signs every release manifest (Ed25519). The VM pins the hub's public key at install time and refuses anything that does not verify, or whose size or sha256 differs from the signed manifest, or whose zip tries to write outside its folder.
- Swap: new files go to `/opt/openjev-fleet/releases/<version>`, then the `current` link is switched atomically (`previous` keeps the old one), then the heartbeat service restarts. If it does not report a good heartbeat within 120 s, the link is switched back, the bad version is remembered and not retried, and the journal says why.
- Manual rollback: `fleetctl rollback`. History: `fleetctl version` (shows last update result).
- Ollama is never touched by this program.

## 6. Monitoring
`GET /fleet/sites` on the hub returns name, online, last seen, version, load and uptime for each approved site (no tokens, no addresses). On .11: `fleetctl hub nodes` shows more (disk, memory, Tailscale IP, last update result) and `fleetctl hub audit` lists every join, approval, revoke and publish. A site counts as offline after 150 s without heartbeat. (Adding this to the /gpu dashboard page is not done yet.)

## 7. Revoke / remove
- Cut a VM off: `fleetctl hub revoke site-vm` (its token stops working immediately). Re-enable with `approve`.
- Uninstall on the VM: `sudo ./uninstall.sh` (keeps data) or `sudo ./uninstall.sh --purge` (removes /opt/openjev-fleet, /var/lib/openjev-fleet, /etc/openjev and user `fleet`). Tailscale is left alone.

## 8. Troubleshooting
| Symptom | Check |
|---|---|
| installer cannot fetch the hub key | hub URL wrong, Tailscale not up on one side, or the front was not restarted with FLEET_ROLE=hub; try `curl <hub>/fleet/pubkey` |
| `fleetctl status` says hub_reachable false | same as above; `fleetctl logs` |
| heartbeat 403 "node is pending" | approve it on the hub |
| heartbeat 401 | token revoked or the hub state was reset; re-install with a new join token (`rm /var/lib/openjev-fleet/node.json` first) |
| update says "signature INVALID" | the hub key changed or the release was tampered; compare fingerprints, never use --force around it |
| SSH from .11 refused | `from=` restriction: connect over Tailscale, or reinstall with `--ssh-from <cidr>` |
