# Phase 2 - Ollama nodes on the medianet PCs (Gizmo-enrolled, Shadow Defender safe)

## How it works
- The VM runs `openjev-fleet-site` (installed automatically by the next site-controller update): LAN server :8097 for the PCs, local API :8098 + `/ui`, the model/asset cache, the router across the PCs, and one outbound WebSocket to the hub (`wss://fleet.beinno.com/fleet/tunnel`). To the hub the site is one overflow-only host: used for small models when home hosts are busy or yielded.
- **Every PC boots clean** (Shadow Defender reverts all drives). A Gizmo client task `openjev-node-enroll`, bound to client startup and user login, runs on every PC; it fetches `/pc/enroll.ps1` from the VM and (once the panel says Install) downloads the portable Ollama + Python + node agent from the VM, copies the models (smallest first, throttled, paused while a customer is active), starts everything and rejoins. Identity = hostname + MAC; approved once, no re-approval after reboots.
- **Eligibility = no user activity at all.** A PC takes work only if: Gizmo reports no session/in-use for its host; no keyboard/mouse input within the idle window (default 180 s, GetLastInputInfo in a per-user logon task: works on Home and Pro); no fullscreen/game; no non-AI GPU use; and it is not inside a 15 min yield. Any signal => yielded 15 min, models unloaded, reported as `yielded` / `yield_until` / `yield_reason` (same names as the hub). If the idle helper is silent the PC counts as active.
- Models per VRAM from the hub config `model_profiles` (edit: `fleetctl hub config model_profiles='[...]'`): >= 7 GB: qwen2.5:7b + qwen2.5:3b; smaller: qwen2.5:3b + llama3.2:3b; context 8192, parallel 1, KV q8_0. Names starting `glm` or `clef` are filtered out in code. PCs never pull from the internet: only from the VM cache; the proxy on each PC blocks /api/pull, create, delete, copy, push.
- The VM never loads models (3 GB RAM): it only stores files (`MemoryMax=900M`; pulls skipped below 6 GB free disk).

## Local API (127.0.0.1:8098, header `X-Fleet-Api: <token from /etc/openjev/api.token>`, Host must be 127.0.0.1/localhost)
| Call | Meaning |
|---|---|
| `GET /v1/pcs` | every PC: name, ip, status (pending/approved/not-enrolled), online, yielded + reason + until, gpu, vram, models, user, uptime, last enroll, `needs_rerun`, `power` |
| `POST /v1/pcs/{name}/preflight` | reachability, enrolment, eligibility, plain-language advice (blank-password block, Gizmo task) |
| `POST /v1/pcs/{name}/install` , `/v1/pcs/install-all` | approve + enable the Gizmo task (idempotent) |
| `POST /v1/pcs/{name}/update` | signed job: refetch agent, restart |
| `POST /v1/pcs/{name}/rerun` , `/v1/pcs/rerun-all` | re-apply now: job if the agent is alive, otherwise the Gizmo task (see below) |
| `POST /v1/pcs/{name}/remove` , `/v1/pcs/remove-all` | stop job; remove-all also disables the Gizmo task |
| `POST /v1/pcs/{name}/logs` | job returning the agent log; poll `GET /v1/jobs/{id}` |
| `GET /v1/jobs/{id}` | queued / sent / done / failed + result |
| `POST /v1/discover` , `GET /v1/discover` | TCP sweep of 192.168.1.101-111 (135/445/5985/22/3389) + names |
| `PUT /v1/gizmo/credentials` `{url,user,password}` | stored encrypted (AES-256, key file 0600) on the VM only; `GET /v1/gizmo/status` |
| `GET /v1/gizmo/exec-candidates` | operations in Gizmo's own OpenAPI that might run something on a host now |
| `GET/PUT /v1/settings` | `yield_on_gizmo_user` (default true), `ctx` |
Embed: link or iframe `https://nodes.medianetcafe.com/ui` (see below). Swarm server-side code can call the loopback JSON API with the token file.

## Reaching the panel from a browser (nodes.medianetcafe.com)
The tunnel connector runs on the Unraid box, so the API can also listen on the VM LAN address. It stays off until all of these are set in `/etc/openjev/fleet.conf` on the VM (then `sudo systemctl restart openjev-fleet-site`):

    FLEET_API_BIND=192.168.1.211              # LAN listener (loopback :8098 always stays)
    FLEET_API_ALLOW_IPS=192.168.1.82          # connector IP(s), comma separated (default 192.168.1.82)
    FLEET_API_HOSTS=nodes.medianetcafe.com    # accepted Host header(s) (default nodes.medianetcafe.com)
    FLEET_ACCESS_TEAM=beinno.cloudflareaccess.com
    FLEET_ACCESS_AUD=<Application Audience (AUD) tag of the nodes.medianetcafe.com Access app>

Cloudflare: hostname `nodes.medianetcafe.com` -> `http://192.168.1.211:8098`, behind an Access application. A request is served only if it comes from an allowed connector IP, has an allowed Host, and its `Cf-Access-Jwt-Assertion` verifies (RS256 against `https://<team>/cdn-cgi/access/certs`, issuer, audience, exp/nbf). `/ui` then carries the API token for its own calls; API calls without the token header still get 401 (so the JWT cookie alone cannot trigger actions cross-site). Loopback callers keep using the token only.

## Update status
`/fleet/sites` shows per site `last_update` (updated / rolled_back, from, to, ts), `last_check` (last update attempt, incl. up-to-date and errors), `previous` and `bad_versions`.

## Updates from GitHub (FLEET_UPDATE_SOURCE, 2026-12-15)
- `/etc/openjev/site.env` `FLEET_UPDATE_SOURCE=hub` (default), `github`, or `github,hub` (tried in order). `FLEET_GITHUB_REPO` defaults to `BeinnoLLC/AI-Fleet-Load-Balancer` (public: no token).
- With `github` the VM's 6 h timer reads `api.github.com/repos/<repo>/releases`, takes the newest non-draft, non-pre-release tag `fleet-<channel>-<version>`, downloads `<channel>-<version>.manifest.json`, verifies it against the root key pinned at join (and that the tag matches the signed version), then downloads `<channel>-<version>.zip` and checks the signed sha256/size. Install, health check, rollback and bad-version memory are the same as for hub releases. No join token or Cloudflare Access header is sent to GitHub.
- Publish side (raider): `fleet_github_release.py --channel site-controller [--version V]` copies a signed hub release to a GitHub release (`--latest=false`, `--target <commit>`, so the commit must be on GitHub). `fleet_autopublish.py --github-channels site-controller` does it after each publish; a GitHub failure never undoes the hub publish, and a held channel (left out of `--channels`) is never uploaded.
- Withdraw a release on GitHub: mark it pre-release (or delete it). Switch the VM remotely: `fleetctl hub site-cmd medianet-vm set-env FLEET_UPDATE_SOURCE=github,hub` (needs a VM release that already contains this code).

## Running it now without a reboot
- Agent alive on the PC: Update / Re-run now = signed job over our channel (no Gizmo).
- Agent not there (fresh boot, wiped): the Gizmo task runs at that PC's next startup or customer login (a cafe has logins all day). For immediate effect: Gizmo Manager > Tasks > select PCs > Execute `openjev-node-enroll`. No "execute now on host" endpoint was found in what I could verify; `GET /v1/gizmo/exec-candidates` lists any the real spec has.
- The panel shows `needs re-run` when a PC is installed, answering network probes, but its node has not rejoined.

## Not tested against the real thing
PowerShell scripts (no pwsh here, only brace balance checked), the Gizmo connector against the real server (tested against a fake that follows the spec facts we have: bodies, enums via x-enum-varnames), the Windows GPU counters/idle helper, and real LAN timings. Simulated boot-to-first-model with a 0.2 MB fake model: 0.02 s; the real figure is dominated by Ollama zip (~2 GB) + qwen2.5:3b (~2 GB) over the LAN: expect ~30 s on gigabit, ~3-4 min on 100 Mbps, once per boot.


## Eligibility (Gizmo lock rule, replaces the local activity signals for the cafe PCs)
A PC takes AI work only when Gizmo reports it **locked** and with **no session**, and that has held for `settle_s` (default 60 s). Session, unlocked, off, out of order, status fields not found, Gizmo not configured or unreachable (no answer for `gizmo_stale_s`, default 15 s) all mean NOT eligible (fail closed). There is no 15-minute cooldown: the lock state is the signal. Gizmo is polled every 2 s; when a PC stops being eligible the VM cuts its in-flight connections at once and the PC unloads its models and aborts running requests on its next sync (3 s). The panel shows the Gizmo state (locked/unlocked, session user or none) as the reason. The Gizmo field names are matched by meaning (lock, user/session/inuse) and logged on the first live response; per-host `/api/v3/hosts/{id}/status` is used for hosts missing from the list. The old local signals (input idle, fullscreen, audio) only exist as the optional non-AI GPU check (`gpu_check`, off by default).

`GET/PUT /v1/settings`: `require_gizmo` (true), `settle_s` (60), `gizmo_stale_s` (15), `gpu_check` (false), `minutes` (15, only for gpu_check), `ctx`.
The site's tunnel state frames carry per PC: ip, gpu, vram_gb, models, yielded/yield_reason/yield_until, locked, session_user, customer_active, agent version, last enroll/seen, uptime, power, needs_rerun (no tokens).

## Panel additions (release after 184937)
- `/ui` has a "Gizmo connection" form (URL prefilled http://192.168.1.1, user, password): Save stores it encrypted on the VM and shows connected / host count / field names used; the password is never returned.
- The PC list always shows every IP of the range (default .101-.111) as "not installed / unknown|PC on|PC off", merged by IP/name with Gizmo hosts and enrolled PCs. A TCP discovery sweep runs at start and every 10 min; the Discover button runs it now.
- The top of the page shows VM free disk against the ~12 GB needed and the status of each asset/model download; "Retry downloads" (`POST /v1/provision`) re-runs provisioning without waiting for the 10 min cycle. `GET /v1/disk` returns the same.
- Self-heal: the heartbeat (root) and each update start check that `openjev-fleet-site.service` exists and matches the release; if not, `postinstall.py` runs.

## Cache on an NFS share (FLEET_CACHE_DIR)
In `/etc/openjev/site.env` on the VM:

    FLEET_CACHE_DIR=/mnt/ai-models        # unset = old behaviour (cache under /var/lib/openjev-fleet/site)
    # FLEET_CACHE_MOUNT=/mnt/ai-models    # only if the mountpoint differs from the cache dir

Layout on the share: `ollama/{blobs,manifests}` (models) and `assets/` (python-embed, ollama-windows zips). The registry, credentials and state stay in `/var/lib/openjev-fleet`. Disk-free checks, `/v1/disk` and `/ui` use the share.
- Not mounted (the dir is not a mountpoint, e.g. an empty folder on the root fs): nothing is downloaded, every item shows "cache share not mounted", `/ui` shows a red banner.
- NFS-safe: downloads go to `.part`, are fsynced, re-read and sha256-compared, then renamed; models are sha256-verified per blob before they become visible; no chown/chmod is used (works with all_squash 99:100); OSErrors (dropped mount) are retried 3x with backoff and then reported per item without stopping the service.
- systemd: `postinstall.py` writes `/etc/systemd/system/openjev-fleet-site.service.d/cache.conf` (`RequiresMountsFor=` + `ReadWritePaths=`) only when FLEET_CACHE_DIR is set, and removes it when unset. The heartbeat self-heal (every 5 min) notices a conf change and re-runs postinstall (restarts the site service once).

## Swarm Command Center tab
The control UI now lives in the Swarm app as a "GPU Nodes" tab; the spec for the coding agent is `fleet-pkg/phase2/SWARM-TAB.md` (installed at `/opt/openjev-fleet/current/fleet-pkg/phase2/SWARM-TAB.md`). The Swarm server proxies `/api/gpu-nodes/*` to `127.0.0.1:8098/v1/*`.
- Token without sudo: add `FLEET_API_TOKEN_READERS=hazem.hagrass` to `/etc/openjev/site.env`. The service (at start), `postinstall.py` and the heartbeat self-heal (every 5 min) then keep `/etc/openjev/api.token.swarm` (mode 0400, owned by that user) in step with the API token. Further users get `api.token.swarm.<user>`.
- The LAN listener (`FLEET_API_BIND`, nodes.medianetcafe.com) is off unless `FLEET_API_BIND`, `FLEET_ACCESS_TEAM` and `FLEET_ACCESS_AUD` are all set; remove those lines once the tab is in use. The `/ui` page code stays.

## Remote control of the site VM from the hub (no SSH, no pasting)
Hub side (on .11): `fleetctl hub site-cmd <node> <op> [args] [--ttl 10m] [--wait 120 | --no-wait]`, `fleetctl hub site-cmds [--node N] [--id ID] [-n 20]`.
Ops (nothing else is accepted; there is no shell):
- `set-env KEY=VALUE ... unset=KEY1,KEY2` for FLEET_CACHE_DIR, FLEET_CACHE_MOUNT, FLEET_API_TOKEN_READERS, FLEET_API_BIND, FLEET_API_ALLOW_IPS, FLEET_API_HOSTS, FLEET_ACCESS_TEAM, FLEET_ACCESS_AUD, FLEET_PC_FROM, FLEET_PC_TO (atomic edit of site.env with a .bak, then postinstall, token-copy sync and a site restart)
- `site-settings require_gizmo=true settle_s=60 gizmo_stale_s=15 gpu_check=false minutes=15 ctx=8192` (through the local API)
- `restart site|heartbeat`, `update-now`, `rollback`, `postinstall`, `diagnostics`, `rotate-api-token`
- `nfs-mount server=192.168.1.100 export=/mnt/user/ai-models [mountpoint=/mnt/ai-models] [vers=4]` (server allowlist: 192.168.1.100, export under /mnt/user/, mountpoint /mnt/<name>; installs nfs-common if missing; writes a systemd mount unit; refuses to replace a mount from a different source)
Security: each command is signed with the hub root key (Ed25519) with id, node, op, args, nonce, issued-at and expiry (max 1 h); the heartbeat service verifies it against the key pinned at join, stores the id (a replay or redelivery is ignored), and hands it to a transient root unit (`systemd-run`, outside the heartbeat sandbox) that verifies again and runs exactly one allowlisted operation. Results go back to the hub (`/fleet/command_result`). Both sides audit: hub `audit.log` (`site_cmd_queued/delivered/result`), site `/var/lib/openjev-fleet/audit.log` (`site_cmd_received/start/done/rejected/reported`).
The local API token is 256-bit (`token_urlsafe(32)`), compared in constant time, and `rotate-api-token` replaces it, refreshes the `api.token.swarm` copies and restarts the site service (the token is never returned).

## Gizmo without a login
The connector works anonymously (URL `http://192.168.1.1`, or `FLEET_GIZMO_URL`); saved credentials are used only if present. Eligibility uses the real `/api/v3/hosts/status` fields: `isConnected && isLocked && sessions empty && !isOutOfOrder && !isInMaintenance`, then the settle delay; any read failure or refusal means not eligible. `MEDIANETn` is PC number n at `192.168.1.(100+n)`; when discovery finds the reverse-DNS/NetBIOS name at a different IP, discovery wins and the row shows a mapping warning. A login is requested only when Gizmo answers 401/403 to an operation that needs it (creating or updating the install task); the answer names that operation (`needs_credentials` in `/v1/gizmo/status` and in the install result).
Probe from the hub: `fleetctl hub site-cmd medianet-vm gizmo-probe` returns status codes, field names and counts for hosts, hosts/status and clienttasks, an OPTIONS on tasks/script, and a malformed POST (creates nothing) to learn whether task creation needs auth. No usernames are returned.

Update: `require_locked` (default **false**): eligibility is `isConnected && no sessions && !isInMaintenance && !isOutOfOrder` plus the settle delay; `isLocked` is reported but only blocks when `require_locked` is true (`fleetctl hub site-cmd medianet-vm site-settings require_locked=true`). Names are matched with whitespace removed ("MEDIANET 1" = MEDIANET1). A session starting cuts in-flight work at once (VM side) and the PC unloads within one sync (3 s).
