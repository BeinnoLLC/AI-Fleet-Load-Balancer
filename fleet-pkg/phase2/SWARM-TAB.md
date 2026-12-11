# Task: add a "GPU Nodes" tab to the Swarm Command Center

You are changing the Swarm Command Center web app on this VM (dark single page app with tabs Overview, Bots, Network, Tasks, Messages, served on port 8099). You only have the Swarm source. Everything you need to know about the backend is in this file. Read all of it before you start.

## What this is
Eleven cafe PCs (192.168.1.101 to 192.168.1.111) run small Ollama nodes for the AI fleet. A separate service on this VM, `openjev-fleet-site`, manages them. It has a local HTTP API at `http://127.0.0.1:8098`. The new tab is a control panel for that service: it shows the PCs, lets the operator install, update, re-run and remove the node on each PC, and holds the form where the operator enters the Gizmo connection. The Swarm app does not implement any node logic. It only proxies the API and draws the tab.

## Hard rules
1. Do not break, move, rename or restyle the existing tabs, routes, styles or scripts. Add only. If you must touch shared code, keep the change minimal and re-test every existing tab afterwards.
2. No new dependencies if it can be avoided. Use what the app already uses (its HTTP server, its fetch helper, its CSS). Plain JavaScript is fine.
3. The proxy is server side only. The API token must never reach the browser: not in a page, a script, a response body, a header or a log line.
4. Never log or display the Gizmo password. Never keep it after forwarding it.
5. The new tab must look native: reuse the existing dark card, pill, button, table and font classes. Open the other tabs and copy their markup patterns instead of inventing new ones.
6. Do not change anything under /opt/openjev-fleet or /etc/openjev. They belong to another service and are read only for you, except reading the token file below.

## 1. Server side proxy
Add a route group `/api/gpu-nodes/*` to the Swarm server. It forwards to the site API and returns the answer unchanged (status code and JSON body).

Mapping:
- Browser path `/api/gpu-nodes/<rest>` goes to `http://127.0.0.1:8098/v1/<rest>`, keeping the query string, the method and the JSON body.
- Allowed methods: GET, POST, PUT. Anything else answers 405.
- Only forward paths that match the table in section 2 (allow list). Anything else answers 404 without contacting the API. Path parts after `pcs/` must match the pattern letters, digits, dash and underscore only, so a name can never contain a slash or dots.
- Add the request header `X-Fleet-Api` with the token.
- Connect to host `127.0.0.1` port 8098 and let the Host header be the normal `127.0.0.1:8098`. The API rejects other Host values.
- Timeouts: 20 seconds for everything, 60 seconds for `POST /v1/discover`.
- If the API is unreachable answer 502 with `{"error": "GPU node service not reachable"}`. If the token file is missing or unreadable answer 503 with `{"error": "token file not readable"}`. Never include the token or file contents in an error.
- The Swarm app already sits behind Cloudflare Access. Keep any existing auth check of the Swarm app in front of this route, exactly as the other API routes have it.

The token: read the file `/etc/openjev/api.token.swarm` (one line, trim whitespace). It is mode 0400 and owned by the user that runs the Swarm app, so no sudo is needed. Read it on every request or cache it for at most 60 seconds, and if the API answers 401 reread the file once and retry once (the token can be rotated). If the file does not exist yet, the tab should show the message "GPU node service is not set up on this VM yet" instead of an error.

## 2. API reference (all JSON, all through the proxy as `/api/gpu-nodes/<path after /v1/>`)
Errors always look like `{"error": "text"}` with a 4xx or 5xx status. Show the text in a toast or a red line in the tab.

| Proxy path | Method | Body | Answer |
|---|---|---|---|
| `pcs` | GET | none | `{pcs: [PC], disk: Disk, models_cached: {item: statusText}, site_range: [firstIp, lastIp], discovered_at: epochSeconds or null}` |
| `pcs/<name>/preflight` | POST | `{}` | `{name, ip, verdict, checks: [{check, ok, detail}], advice: [text]}` verdict is ready, waiting-for-enrollment or needs-gizmo-credentials |
| `pcs/<name>/install` | POST | `{}` | `{ok, install_flag, gizmo_task}` where gizmo_task is an object, or `{error, note}` when Gizmo is not configured |
| `pcs/<name>/update` | POST | `{}` | `{ok, job: jobId}` |
| `pcs/<name>/rerun` | POST | `{}` | `{ok, results: [{name, method, job?, note?}]}` method is job or gizmo |
| `pcs/<name>/remove` | POST | `{}` | `{ok, jobs: [jobId]}` |
| `pcs/<name>/logs` | POST | `{}` | `{ok, job: jobId}` the log text comes back in the job result |
| `pcs/install-all` | POST | `{}` | `{ok, install_flag, gizmo_task}` |
| `pcs/rerun-all` | POST | `{}` | `{ok, results: [...]}` |
| `pcs/remove-all` | POST | `{}` | `{ok, jobs: [jobId], gizmo_task}` |
| `jobs/<id>` | GET | none | `{id, node, type, status, result, created, done?}` status is queued, sent, done or failed. For type collect_logs the text is in `result.log`. For type diagnostic `result.status` has the PC status |
| `discover` | POST | `{}` | `{hosts: [{ip, name, up, ping, arp, enrolled, ports: {rpc, netbios, smb, ssh, rdp, winrm: bool}}], at}` runs a sweep now, takes up to 10 seconds |
| `disk` | GET | none | Disk (below) |
| `provision` | POST | `{}` | `{ok, note}` starts the model and asset downloads again right away |
| `gizmo/status` | GET | none | `{configured: bool (a login is saved), mode: "anonymous" or "credentials", url, user?, connected: bool, hosts?: number, eligible_by_rule?: number, fields_used?: {locked, session, connected}, unreadable?: [hostNames], needs_credentials: [{operation, status}], error?}` |
| `gizmo/credentials` | PUT | `{url, user, password}` | `{ok, stored, ...same fields as gizmo/status}` the password is never returned |
| `settings` | GET | none | `{require_gizmo, require_locked, settle_s, gizmo_stale_s, gpu_check, minutes, ctx, gizmo: {configured, error, age_s}}` |
| `settings` | PUT | any of `{require_gizmo: bool, require_locked: bool, settle_s: number, gizmo_stale_s: number, gpu_check: bool, minutes: number, ctx: number}` | the same object as GET |

PC object (one per row, 11 rows by default):
- `name` string, `ip` string, `status` one of `not-installed`, `not-enrolled`, `pending`, `approved`, `revoked`
- `state_text` string, set for PCs that are not installed, for example "not installed / PC on"
- `online` bool: the node agent on the PC is talking to the VM right now
- `installed` bool: Install was pressed for it
- `yielded` bool: true means the PC is NOT taking AI work right now. `yield_reason` string says why (for example "Gizmo session: bob", "Gizmo: PC not locked", "Gizmo locked, no session: settling (40s left)"). `yield_until` epoch seconds or null
- `gizmo` object or null: `{locked: bool or null, session: bool, user: string or null, known: bool, state, off: bool}`. known false means the lock or session could not be read
- `gpu` string, `vram_gb` number, `models` array of model names
- `agent` string (agent version), `uptime_s` number or null, `last_enroll_s_ago` number or null, `last_seen_s_ago` number or null
- `power` "on" or "off" or null, `needs_rerun` bool (the PC is on but its node has not re-joined since the last reboot)
- `user` string or null (Windows user name)

Disk object: `{path, free_gb, needed_gb, ok, assets_min_gb, models_min_gb, provision: {item: statusText}, cache: {configured, path, mounted, writable, free_gb}}`.

## 3. The tab (browser side)
Add a tab button "GPU Nodes" after the last existing tab and a matching panel, wired the same way the other tabs are wired. Use the same dark card, pill and table styling. Layout from top to bottom:

1. Status line (a card, one row). Left: cache and disk. Show "Cache /mnt/ai-models mounted" in the normal color when `disk.cache.mounted` is true, a red pill "cache share not mounted, downloads paused" when `disk.cache.configured` is true and mounted is false. Then "Free X GB (needs about Y GB)" red when `disk.ok` is false. Then the download statuses from `disk.provision` as small pills (ready is green, anything starting with "error" or "skipped" or "cache" is red or amber, everything else neutral).
2. Gizmo connection card. Reading the Gizmo status works WITHOUT a login, so the card normally shows a green pill "connected (anonymous), N hosts, M free now". The login form is optional and only matters when `needs_credentials` is not empty: then show a red line "Gizmo needs a login for: <operation>" and make the form prominent. Fields: URL (prefilled `http://192.168.1.1` when nothing is configured, else the saved URL), user (prefilled when saved), password (`type="password"`, `autocomplete="new-password"`, never prefilled). Button "Save and test" sends `PUT gizmo/credentials`, clears the password field immediately, and shows the answer: a green pill "connected, N hosts" with the lock and session field names that were used, or a red pill with the error text, or an amber pill "not configured". If `unreadable` is not empty show it in red: those PCs cannot take work. Load the saved status with `GET gizmo/status` when the tab opens.
3. Action bar: buttons Install all, Re-run all, Remove all (this one asks for confirmation first), Discover, Retry downloads, Refresh. Each posts to the matching path and shows the result in the job area (below). Remove all and Remove per row both need a confirm dialog.
4. PC table, one row per PC, sorted by IP. Columns: PC (name), IP, State, Gizmo, GPU, Models, Last enroll / uptime, Actions.
   - State: when `yielded` is false and `online` is true show a green pill "taking work". When `online` is true and `yielded` is true show an amber pill "not available" and the `yield_reason` text next to it. When `online` is false show a grey pill with `state_text` or `status`. If `needs_rerun` is true add a red pill "needs re-run". If `power` is "off" show "off".
   - Gizmo: "locked" or "unlocked" plus "session <user>" or "no session". Show "unknown" in red when `gizmo` is present with `known` false, and a dash when `gizmo` is null.
   - GPU: `gpu` and `vram_gb` GB.
   - Models: the names as small pills.
   - Last enroll / uptime: minutes or hours ago for `last_enroll_s_ago`, and the uptime from `uptime_s`. A dash when null.
   - Actions: small buttons Preflight, Install, Update, Re-run now, Remove, Logs. Preflight shows the checks as a list with green or red marks, plus the advice lines and the verdict. Logs shows the log text in a scrollable box once the job is done.
5. Job area under the table. When an action returns job ids (`job`, `jobs` or `results[].job`) poll `GET jobs/<id>` every 2 seconds up to 2 minutes until status is done or failed and show the status and result. Show plain text results in a monospace box.

Refresh: when the tab is visible reload `GET pcs` every 5 seconds. Stop the timer when the tab is hidden. Keep the scroll position and any text the user typed in the Gizmo form (do not redraw that card on refresh, only update its status pill).

Overview tiles, only if the Overview tab already uses a tile grid that makes this easy: "GPU nodes online" = count of PCs with `online` true out of the total, and "PCs in use" = count of PCs with `online` true and `yielded` true. Load them from the same `GET pcs` call. If the service is not reachable show a dash. Do not change the other tiles.

## 4. Test before you finish
1. Open the app and click through every existing tab. Nothing may have changed.
2. Open the new tab. You should see 11 rows (192.168.1.101 to .111). Most show "not installed" at first. That is normal.
3. In the browser developer tools search all responses and the page source for the token text. It must not appear anywhere.
4. Check `GET /api/gpu-nodes/pcs` works, an unknown path such as `/api/gpu-nodes/../x` answers 404, and DELETE answers 405.
5. Stop and think about the Gizmo form: after Save the password field must be empty and the password must not appear in any response, the DOM or the console.
6. Do not press Install, Update, Remove or Re-run on any real PC while testing. Only Preflight, Refresh and Discover are safe to try. Do not enter any credentials yourself: the operator types the Gizmo login.

When done, list the files you changed and the routes you added.
