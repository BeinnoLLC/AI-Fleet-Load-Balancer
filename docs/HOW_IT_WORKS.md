# How the AI Fleet load balancer works

Source: `fleet/stable-1214` @ 812632e plus `hotfix-soft.patch` (soft exclusions become last-resort trials). Everything below is read from the code. "Not implemented" means I searched and it is not in this repo. Line numbers are in `/workspace/fleet-spec/repo`.

## 1. One front, one request

A client (Zed, Hermes, the OpenAI SDK) talks to the front on :11434 (`ollama_front.py`, FastAPI, built by `_build_app`:426). Raider's own Ollama sits behind it as `UPSTREAM` = 127.0.0.1:11435 (:43).

Only these paths are *routed* across the fleet (`_proxy_once`:2560): `/api/chat`, `/api/generate`, `/v1/chat/completions`, `/v1/completions`, `/v1/embeddings`, `/api/embed`, `/api/embeddings`. Everything else goes through the catch-all (:3306) to **Raider's Ollama only**: `POST /api/show`, `/api/ps` are not fleet-aware. `/api/tags` (:1045) is Raider's list plus every other host's verified list (:1013); `/v1/models` (:1096) is Raider's list only, plus the openjev/strata aliases.

```mermaid
flowchart TD
  C[client on :11434] --> P[_proxy :2520]
  P --> O[_proxy_once :2555: parse model, stream, hint, hermes flag]
  O --> PK[_pick_upstream :804: primary host]
  PK --> FW{primary found?}
  FW -- no --> FB[_fleet_fallback :768: best capable host busy or not]
  FW -- yes --> CH
  FB --> CH[_fleet_chooser :674 calls fleet_admission.plan]
  CH --> Q[AdmissionQueue.acquire_any fleet_lb.py:250]
  Q -- slot granted --> SH[_shape_for :2719: num_ctx variant or v1 to native]
  Q -- wait limit --> TN[try_now, else 503 fleet busy]
  SH --> UP[httpx send, stream relay :2958 and :3039]
  UP --> DONE[end_request, note_upstream_ok, model_perf event]
```

Lifecycle in order:
1. **Parse** the body, `model`, `stream`, an optional routing hint (`X-Hermes-Route` header or `hermes_route` body key, `device_select.request_hint`:34) and a Hermes flag (:2586).
2. **Tier**: `device_select.infer_tier`:50. Heavy if tools are present, the hint says review/heavy, the model name contains `glm-4.7-flash`, or size is over 8 GB. Otherwise size 3 GB or less is light, 5 GB or less standard.
3. **Primary pick** (:807). With `DEVICE_SELECT=weakest_capable` it calls `gpu_monitor.pick_host`:878 → `device_select.select_device`:122. Without it, the legacy score-based picker runs (:828 on). No shipped unit file in the repo sets this variable, so I cannot confirm production's value from the repo.
4. **Fleet-wide plan and queue** (section 5). The granted host may differ from the primary; the request body is then reshaped for that host.
5. **Send and relay.** One `StreamingResponse`; streamed and non-streaming responses use the same path. An OpenAI `/v1/chat/completions` call may be converted to native `/api/chat` and converted back on the way out (`_v1_native_relabeler`:2419).
6. **Finish.** The slot is released in the generator's `finally` (:3107). Success updates the cooldown, speed history and `model_perf` event.

## 2. Routing bands

`device_select.capability_bands`:80 sorts hosts by `power_rank`:70 (a fixed GPU-name table such as 4090=100, 3090=65, 3080=55, 3070=40, 3060=30; unknown cards fall back to VRAM GB plus tok/s over 10, or a `power_rank` set in the hosts file). Bands start at the weakest rank and span 25 % above their anchor. Reserved hosts (Raider, or `reserved_heavy`) form a separate last partition for non-heavy tiers.

```mermaid
flowchart LR
  A[Medianet PCs via medianet-vm] --> B[Sonic and Vulcan g0 g1] --> C[Raider 4090 reserved]
  A -. whole band busy, failing, hot or slow .-> B
  B -. same .-> C
```

Two layers apply the policy:
- **Selector** (`select_device`:122): excludes pinned-elsewhere, yielded or leased, excluded, circuit not closed, offline, hot (83 C), active user, full, failing (3 errors or success rate under 0.8), slow (tok/s under the tier target 40/30/20/10), does not fit. It then round-robins inside the weakest proven band with per-model, per-band cursors (:102); a controller counts once per free PC.
- **Planner** (`fleet_admission.plan`:194): the same exclusions plus inventory and VRAM per host, then orders candidates by `(not primary, band, inflight/capacity, name)` (:292). **Warm hosts (primary or model resident) are tried first; cold hosts are added only if the best warm wait is longer than the cold-load estimate or the caller's remaining wait** (:288). This warm-first rule can override the band order; see the gaps list.

Raider: for non-heavy work it is excluded with "reserved for heavy jobs" (:270) unless the scheduler picked it as primary. For heavy work, `FLEET_SELF_HERMES_RESERVE` (default 1) slots stay free for requests flagged as Hermes (:225).

## 3. Health, errors and performance

- **Circuit** (`fleet_lb.HealthRegistry`:421): up → down after 3 soft failures (`FLEET_CB_FAILURES`) or one hard one (timeout); backoff 15 s doubling to 300 s; then half_open allows a trial. A probe of `/api/ps` every 5 s feeds it and records what is resident (:518).
- **Cooldown**: `note_upstream_fail` (gpu_monitor:799) stamps the host for `FLEET_FAIL_COOLDOWN_S` = 30 s and also counts a circuit failure. It is called on any 5xx (:2997), send timeout (:3163), first-byte or idle timeout (:3078).
- **Per-model history** (`model_stats.py`): 24 h window, outcome ok/fail/neutral (503 and 4xx are neutral, :48). A host is demoted for a model at under 80 % success after 10 requests; one probe per 120 s slips through; it never excludes every host (:233).
- **Speed**: `tok_s` from the final NDJSON chunk and first-byte latency are recorded per host (:3120-3136); medians feed the "slow" test.
- **Temperature**: any GPU at or above `FLEET_HOT_TEMP_C` (83) removes the host (plan :259; a Medianet PC is dropped alone in `_fits`:65).
- **Soft exclusions** (hotfix): circuit, "failing this model recently" and "cooling down" hosts become last-resort *trials* when no other host is eligible (`SOFT_EXCLUSIONS`:44, plan :245 and :313). "Already failed this request" stays hard.
- **Failover**: `_proxy`:2520 retries once, on another host, if nothing was sent yet and the peer gave connect error, 404, 502, 503 (without Retry-After) or 504.

## 4. Strict pins

A pin is strict in the selector (`select_device`:138: any other device is "not pinned device"; no candidate yields "pinned device unavailable", never a fallback). The HTTP pin is `POST /gpu/diagnostic/generate` (:1183), token-guarded, sent to the local upstream with the hop header and **no queue or re-pick** (:2603). Ordinary `/api/chat` requests carry no pin parameter in this code.

## 5. Parallel spreading, slots and the queue

- **Slots**: `fleet_hosts.json slots` → daemon-reported `OLLAMA_NUM_PARALLEL` → remote default `FLEET_REMOTE_DEFAULT_SLOTS` (1) → this host's VRAM default 2-4 (`_target_cap_info`:243). A Medianet controller's capacity is its number of usable PCs × `FLEET_MEDIANET_PC_SLOTS` (1) (`controller_members`:125).
- **Queue** (`AdmissionQueue`:132): priority, then least-recently-served client, then FIFO. `acquire_any` re-runs the planner every dispatch (each release and every 0.5 s) so a waiter takes the first free slot on any eligible host. Limits: 48 total, 24 per client.
- **Wait window**: `JEV_QUEUE_MAX_WAIT` 20 s; `/v1` calls use `JEV_V1_MAX_WAIT` 20 s; `X-Client-Max-Wait` can lower it (:282). At the deadline one fresh plan is tried (`try_now`:240) before a 503 "fleet busy" with Retry-After.
- **A 503 "no capable device"** is returned immediately when the plan has no candidates at all (:2839).

## 6. The Medianet path

The Medianet site controller (medianet-vm) dials **out** to the hub over a WebSocket (`fleet_tunnel.py`: `mount_tunnel`:108). The front sees one host, `http://medianet-vm.tunnel.fleet:11434` (:128), with `secondary: true` and `max_model_gb` = `site_max_model_gb` (default 6). The controller pushes a `state` frame every 10 s; `ingest_sample` (gpu_monitor:576) stores its `nodes` as `members`. **The front never opens a connection to 192.168.1.211 or to a cafe PC**: the only URL it uses is the tunnel. (`192.168.1.211` appears once, in `fleet_siteapi.py`:273, as the default address in an enrol script that runs on the site side.)

Per PC, `controller_members` (:125) requires: online, approved, not yielded/leased, Ollama ready, model on its inventory, and a GPU whose free VRAM covers `size × 1.2 + 1.5` GB (context window is **not** part of this check). The PC list is median-ranked into one band entry (:214).

**Inventory today.** `member_inventory`:89 accepts, in order: a verified/stale_grace per-PC list; an own-Ollama verified list; and, with `FLEET_ACCEPT_LEGACY_CONTROLLER_INVENTORY` = 1 (default), whatever list the old controller attaches to the PC row or, failing that, the controller-wide list. The production controller is the old, root-owned one, so it supplies **one combined 17-model list for the whole site, not a per-PC list**. The front therefore labels it "controller_legacy / reported" but still routes on it. **Per-PC model lists are NOT yet reported.** A change so each PC reports its own list, stored in SQLite and used for routing and /fleet/live, is being written; it also needs a controller update on the Medianet VM that needs root. The repo's own `fleet_site.py`:394 already emits per-PC provenance fields, but that code is not what runs in production.

## 7. Sonic and the ctx64k pitfall

Sonic is a bare Ollama on 192.168.1.68:11435, registered as a push host with `secondary: true` and 2 slots (example hosts file). Its models arrive by heartbeat. `fleet_lb.model_key`:394 strips a `-ctxNk` suffix, so `glm-4.7-flash`, `glm-4.7-flash:latest` and `glm-4.7-flash:latest-ctx64k` are **one key** for inventory, residency and `_fits`. Ollama itself holds the 22 GB ctx64k variant and the ~19 GB plain tag as two names. If only the variant is resident, the front sees "warm" and "resident, fits", yet a plain-tag request may need a second load that does not fit. For `/v1` requests the front forces `num_ctx` 65536 (`FLEET_MIN_NUM_CTX`, :66) by creating a `<model>-ctx64k` variant (:2201) or, if the host cannot store variants, converting to native `/api/chat` with `num_ctx` (:2276). Native `/api/chat` calls are passed through unchanged (:2254).

## 8. Vulcan's two fronts

Vulcan (192.168.1.12) runs one Ollama and one front per GPU: g0 on :11444 (Ollama :11436, GPU 0, 2 slots, max_model_gb 9) and g1 on :11445 (GPU 1, 3 slots, max_model_gb 23), see `fleet/vulcan-split/`. Both set `OLLAMA_KEEP_ALIVE=-1` and 64k context, so models stay resident (they appear as "warm" to the planner). The hub treats them as two peers; the peer front recurses the routing and the hop header stops loops (:2603).

## 8b. Which models run on which machine (`fleet/host-models.json`)

One file says which models are enabled on **raider**, **vulcan** and **sonic**. A model is enabled on a machine when it matches an `enable` glob and no `disable` glob (names are case-insensitive, a missing tag means `:latest`, a `-ctx64k` suffix is ignored). `hosts` maps fleet host names to machines (`vulcan-g0` and `vulcan-g1` are both `vulcan`); an unlisted machine or host has everything enabled, which is also the shipped default. Path override: `FLEET_HOST_MODELS`. The file is re-read when it changes, so edits apply without a restart; a malformed file fails open (everything enabled, one log line). Medianet sites are not covered (they keep their per-GPU profile stores).

It changes **routing and syncing only**. A disabled model is never routed to that machine: `pick_host`/`device_candidates` (`gpu_monitor.py`), the planner (`fleet_admission.plan`, reason "model disabled on this host (host-models.json)") and the front's warm, loaded and local-pin pickers (`ollama_front.py`) all skip it, and if this front's own machine disables it the request goes to another host or gets the usual "No GPU in the fleet can run X" 503/404. `/api/tags` and `/v1/models` still list the fleet union, and a request a peer already forwarded (hop header) is served where it lands. `fleet-sync.sh` and `model_hub.py` (`all-that-fit` and the default sync set) only pull or copy the enabled models and never delete a disabled one that is already on disk. `fleet.env` `FLEET_HOST_MACHINES` maps host IPs to machines for the sync scripts.

**Editing from the dashboard.** The Model placement matrix (`/gpu/dashboard`, "Model placement") has an on / off switch per model on the raider, vulcan and sonic columns. Edits are written to the untracked `fleet/host-models.local.json` (same format; used instead of the tracked file when it exists and parses, a bad local file falls back to the tracked one; `FLEET_HOST_MODELS` still beats both), so `git pull` never conflicts. `POST /gpu/models/enable {machine, model, enabled}` adds or removes one exact entry (a covering `disable` pattern is split into exact entries for the other known models); `PUT /gpu/models/enable-config` replaces the whole config; `GET /gpu/models/enable-config` reads it. Both writes are LAN-only (never via Cloudflare) and are forwarded to every peer front with `X-Fleet-Hop: 1` (a hop request applies locally only); a dead peer is listed in the response and never fails the local write.

    python3 host_models.py list  vulcan            # models.txt entries enabled on vulcan
    python3 host_models.py check sonic qwen3:14b   # exit 0 = enabled, 1 = disabled

## 9. Acasia VM

Nothing in this repo references 192.168.1.178 or the Acasia model router. Not implemented here; Banner owns it.

## 10. Hermes and sp starvation

Hermes is recognised only from client-controlled signals: `X-Hermes-Route`, a `hermes_route` body key, or "hermes" in User-Agent / `X-Fleet-Client` (:2586). The flag only unlocks Raider's reserved headroom slot (`FLEET_SELF_HERMES_RESERVE`). `X-Fleet-Priority` / a "voice" user agent give interactive priority (fleet_lb:77). **"sp starvation" traffic has no special handling or name anywhere in the repo.** Raider also yields to its human user (`user_gpu.YieldState`:604; `_start_yield_watcher`:607): while yielded it is excluded and its models are unloaded; the request waits fleet-wide, and a 503 is returned only if no other host can run the model (:788).

## 11. Telemetry and SQLite

Events go to `events.db` (`event_log.py`; no delete or prune statement exists). `fleet_store.py` adds test_runs, inventory_snapshots (written every 10 s, :1628), health_samples, telemetry_snapshots; none are deleted. Route events (`dashboard_api.route_event`:89) carry queued/routed/started/finished/error with a device. Not collected is shown as null/"not collected" rather than estimated. The GPU sparkline history is the exception: a 10-minute rolling window in memory and a JSON file (gpu_monitor:412), pruned by design.

## 12. Staging

`FLEET_STAGING=1 FRONT_PORT=11499 .venv/bin/python ollama_front.py` binds 127.0.0.1 (:3343) and uses a separate events DB (`FLEET_STAGING_EVENT_DB`, :435; it refuses the production DB). The control channel and TLS listener are not mounted. **In staging the fleet monitor, health registry and admission queue are not created at all** (`state["gpu"] = None`, :490, :548), so staging verifies only the API surface and the dashboard, never routing, queueing or Medianet. Fleet routing in production also needs `ENABLE_GPU_ROUTE=1` (default 0, :50). The Medianet controller and tunnel push only to production :11434, so the Medianet path can only be verified there.

## Request under light load

```mermaid
sequenceDiagram
  participant Z as Client
  participant F as Front :11434
  participant S as select_device + plan
  participant Q as AdmissionQueue
  participant M as medianet-vm tunnel
  Z->>F: POST /v1/chat/completions qwen3:1.7b
  F->>S: tier=light, weakest capable host
  S-->>F: choices medianet-vm cap 3
  F->>Q: acquire_any
  Q-->>F: free slot on medianet-vm
  F->>M: shaped body over the tunnel
  M-->>F: streamed NDJSON
  F-->>Z: stream relayed, slot released
  F->>F: model_perf, route finished
```

## Request under pressure

```mermaid
sequenceDiagram
  participant Z as Client
  participant F as Front
  participant Q as AdmissionQueue
  participant A as Band 1 hosts
  participant B as Band 2 hosts
  Z->>F: request, every band-1 host full
  F->>Q: acquire_any, wait up to 20 s
  loop each release and every 0.5 s
    Q->>F: re-plan, choices
  end
  alt a slot frees in band 1
    Q-->>F: grant band 1
  else band 1 stays busy, band 2 has room
    Q-->>F: grant band 2, logged as re-pick
  else wait limit
    F->>Q: try_now with a fresh plan
    Q-->>F: none
    F-->>Z: 503 fleet busy, Retry-After
  end
  Note over F,B: a 5xx or timeout on the granted host triggers one failover to another host
```

## Known issues being fixed

These are the production failures reported; section references are to this file.
1. **glm-4.7-flash refused** while Raider and vulcan-g0 were yielded and Sonic and vulcan-g1 were "failing this model recently": the soft reasons were not trial-eligible. Fixed by `hotfix-soft.patch` (§3), though only when *no* host is eligible.
2. **Light requests shed while vulcan-g1 (half_open) had 3 free slots**: a trial host is used only when nothing else is eligible (plan :313). Still true; I reproduced it.
3. **One controller "no PC available" opened the whole Medianet circuit**: any 5xx/503 calls `note_upstream_fail` on the controller URL (:2993, :2997), which cools down and opens the circuit for the whole site.
4. **64k `num_ctx` forced on /v1** made qwen3:1.7b need 3.1 GB so 4 GB PCs were skipped (:2272, no per-host clamp for tunnel hosts, :2182).
5. **Hermes timed out at about 8 s during Sonic's 16 s cold load of glm**, then retried repeatedly. The repo has no early response, keep-alive or warm-up for cold loads; it only prefers warm hosts.
6. **Zed's "gemma3:12b-ctx64k does not support tools"** is Ollama's correct answer. The front must report capabilities correctly: `/api/show` always asks Raider's Ollama (§1), so a model that is not installed there returns no capabilities.
7. **"Unassigned device" ghost card** came from route events with a null device; `_route_device_for`:2770 now always names one (0005).
8. **Not seeing Medianet used, Vulcan instead**: see gaps 1 and 2 in the case matrix (warm-first beats band order; the controller is ranked by its median PC).
