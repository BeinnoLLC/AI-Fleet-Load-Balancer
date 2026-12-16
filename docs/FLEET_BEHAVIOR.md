# Fleet load balancer: required behaviour

This is the specification the code is judged against (source: Hazem's stated requirements; "code today" notes point to docs/FLEET_CASE_MATRIX.md row ids). Each rule has an id used in test names and the matrix.

## 1. API surface
1.1 One front listens on :11434 (public name llmstudio1.hazemhagrass.com). Raider's own Ollama is behind it on :11435.
1.2 Ollama native API: /api/chat, /api/generate, /api/embed, /api/embeddings are routed across the fleet; /api/tags, /api/show, /api/ps, /api/version answer for the fleet. Streaming (NDJSON) and non-streaming both work.
1.3 OpenAI API: /v1/chat/completions, /v1/completions, /v1/embeddings (routed) and /v1/models; streaming (SSE) and non-streaming; a native host may serve the OpenAI shape through /api/chat and the front converts both ways.
1.4 /api/tags and /v1/models list only models a fleet host can actually serve now (verified inventory). Nothing is invented. [matrix A-07, A-08]
1.5 /api/show returns the real capabilities (completion, tools, vision, thinking, embedding) of the model wherever it lives, so clients such as Zed detect tool support. A tools request to a model without tool support is rejected by Ollama itself; that is correct. [A-09, A-10]
1.6 /api/ps reports what is resident in the fleet, or states clearly that it is one host. [A-11]
1.7 A response says which device served it (x-served-by, x-route-reason). [A-23]

## 2. Devices and bands (weakest to strongest)
2.1 Band 1: Medianet PCs behind the site controller medianet-vm (medianet1-4 GTX 1650 4 GB, medianet6-11 RTX 3070 8 GB). medianet5 has no GPU and is skipped. All traffic goes through the controller's tunnel; the front never contacts 192.168.1.211 or a cafe PC. [N-01, N-02]
2.2 Band 2: Sonic (bare Ollama 192.168.1.68:11435) and Vulcan (g0 on :11444, g1 on :11445). Band 3: Raider RTX 4090, last. The Acasia VM (192.168.1.178) may exist; its model router belongs to another system and this repo does not touch it.
2.3 A device's rank comes from its GPU (fixed table, or a configured power_rank); bands span 25 % above their weakest rank; reserved hosts (Raider) form a separate last partition for non-heavy work.

## 3. Selection
3.1 Pick the weakest GPU that can run the model quickly: it has the model on a verified, fresh inventory, enough VRAM for weights and the context window, and is online, not yielded or leased, not hot, not failing, not slow. [M-01, M-26]
3.2 Round-robin inside a band; least-loaded first for the first pick; a controller counts once per free PC. [M-02]
3.3 Move to the next band only when the whole band is busy, failing, hot or slow. A warm (resident) model on a stronger band does not outrank a free capable weaker band. [M-04, M-05, M-06]
3.4 Within Medianet, the weakest PC that fits is preferred. [M-18]
3.5 Tier: tools, review, glm-4.7-flash or size over 8 GB is heavy; otherwise 3 GB or less is light; 5 GB or less standard. [B-01..B-03]
3.6 Raider's 4090 is never used for light work and keeps FLEET_SELF_HERMES_RESERVE slots for Hermes on heavy work; it is the last resort for heavy work. [M-12, M-13, M-15]
3.7 Raider yields to its human user: while USER ACTIVE it is excluded, models are unloaded, and work queues on the rest of the fleet. A 503 is returned only when no other host can run the model. [Y-01, Y-02]
3.8 Explicit device pins are strict: only that device, no silent fallback, 503 if it cannot take the request. [P-01..P-03]

## 4. Admission, queueing and busy
4.1 Every host has slots (hosts file, else reported OLLAMA_NUM_PARALLEL, else FLEET_REMOTE_DEFAULT_SLOTS); a controller's slots are its usable PCs times FLEET_MEDIANET_PC_SLOTS.
4.2 A request takes the first free slot on any eligible host; if none, it waits fleet-wide (priority, then fairness, then FIFO), re-planned on every release and every 0.5 s. [Q-01, Q-02, Q-05]
4.3 Busy (503 with Retry-After) only after the bounded wait (JEV_QUEUE_MAX_WAIT, JEV_V1_MAX_WAIT, X-Client-Max-Wait) and a final fresh plan; or immediately when no host can ever run it. It should almost never happen while a capable host has free slots. [Q-03, Q-04, Q-07, M-07]
4.4 Requests run in parallel across devices whenever slots exist. [Q-09]
4.5 Limits: 48 queued in total, 24 per client. [Q-06]

## 5. Health and failure
5.1 Circuit breaker per host: 3 soft failures or one hard failure opens it; backoff 15 s doubling to 300 s; half_open allows a trial. Probes of /api/ps every 5 s. [H-01, H-02, H-07]
5.2 Failing, circuit-open, per-model-failing and cooling-down hosts are last-resort trials, never permanent exclusions; a host that failed THIS request is not retried for it. A trial may use any such host with free slots, not only one. [M-07..M-10]
5.3 An upstream failure is scoped to what failed: a controller refusal (503 "no PC available") for one model rules out that model on the site for a short time, not the whole site or other models. [M-14, A-20]
5.4 Measured performance (first-byte latency, tok/s, per-model success over 24 h) and GPU temperature (FLEET_HOT_TEMP_C = 83) feed selection. [H-04, H-05, Y-04]
5.5 One failover to another host if nothing has been streamed yet. [A-19]
5.6 Timeouts: first byte 120 s, idle stream 120 s; client disconnects free the slot immediately. A cold load must not cause a retry storm. [A-13..A-18, A-21]

## 6. Context windows and keep-alive
6.1 An explicit num_ctx is honoured (rounded up to a power of two) and clamped to what the chosen host can hold. [C-02]
6.2 When the client gives none, a /v1 request gets FLEET_MIN_NUM_CTX only if the chosen host can hold it; a 4 GB PC must never be skipped or overrun because of a default window. [C-01]
6.3 glm-4.7-flash, its :latest tag and its -ctx64k variant are three Ollama names; routing treats a resident variant as a different model for fit and warm decisions. [C-06]
6.4 keep_alive is passed through; keep_alive 0 never leaves a stale warm hint. [C-08]

## 7. Inventory (Medianet and others)
7.1 Every PC reports its own model list; the front stores it with source, status and collection time. [M-22, M-25]
7.2 A copied or shared (17-model) list never drives routing as if verified. Without a verified per-PC list the UI shows "unverified" or "not collected". [M-20, M-21]
7.3 A list older than FLEET_SERVER_INVENTORY_MAX_AGE_S (180 s; controller side FLEET_INVENTORY_ROUTE_MAX_AGE_S 600 s) is not routed on. [M-23, M-24]
7.4 A PC is dropped individually when offline, unapproved, yielded, leased, Ollama not ready, hot, lacking the model or lacking VRAM. [M-28]

## 8. Telemetry, SQLite and the live view
8.1 Tests, events, inventory and health history are stored in the app's SQLite and never pruned. [T-01, T-02]
8.2 Telemetry is never fabricated; unknown shows as null / "not collected". [T-03]
8.3 Every routed request has one queued row, one started row and exactly one finished or error row, always naming a device (never "Unassigned"). [T-04, T-06]
8.4 /fleet/live shows per-device queues, busiest devices first, requests with their device, masks IP addresses, and marks rows without an outcome as "not reported" after FLEET_ROUTE_EXPIRE_S. [T-07, T-08]

## 9. Hermes
9.1 Hermes root traffic and the sp starvation traffic go through this front like any client. Hermes is recognised by X-Hermes-Route, a hermes_route body key, or "hermes" in User-Agent / X-Fleet-Client; this only unlocks Raider's headroom slot and is not an access control. There is no sp-specific code. [M-16, S-02]

## 10. Operations
10.1 Production: system unit ollama-openjev-front.service; restart needs sudo (handled by Hazem). Fleet routing needs ENABLE_GPU_ROUTE=1; weakest-first selection needs DEVICE_SELECT=weakest_capable (planner ordering applies regardless).
10.2 Staging (FLEET_STAGING=1 FRONT_PORT=11499) serves the API surface only: no monitor, health, queue or Medianet. [S-01]

## 11. Knobs and defaults
| Knob | Default | Meaning |
|---|---|---|
| FLEET_WIDE_ADMISSION | 1 | fleet-wide queueing (0 = per-host queue) |
| FLEET_ACCEPT_LEGACY_CONTROLLER_INVENTORY | 1 | accept old-controller per-PC and controller-wide lists (spec says copied lists must not count) |
| FLEET_REMOTE_DEFAULT_SLOTS | 1 | slots for a remote host that declares none |
| FLEET_MEDIANET_PC_SLOTS | 1 | slots per Medianet PC |
| FLEET_SELF_HERMES_RESERVE | 1 | Raider slots kept for Hermes on heavy work |
| FLEET_HOT_TEMP_C | 83 | GPU temperature that removes a host/PC |
| FLEET_ROUTE_EXPIRE_S | 600 | unfinished route rows become "outcome not reported" |
| FLEET_SERVER_INVENTORY_MAX_AGE_S | 180 | max age of a host's model list |
| FLEET_INVENTORY_ROUTE_MAX_AGE_S | 600 | controller side: PC list stale limit |
| FLEET_COLD_LOAD_S_PER_GB | 2.0 | cold-load estimate |
| FLEET_DEFAULT_HOLD_S | 30 | assumed slot hold time for wait estimates |
| FLEET_FAIL_COOLDOWN_S | 30 | host cooldown after an upstream error |
| FLEET_MIN_NUM_CTX / FLEET_MAX_NUM_CTX | 65536 / 0 (none) | default and cap for /v1 num_ctx |
| JEV_QUEUE_MAX_WAIT / JEV_V1_MAX_WAIT | 20 / 20 s | queue wait windows |
| JEV_PROXY_READ_TIMEOUT / JEV_STREAM_IDLE_TIMEOUT | 120 / 120 s | first byte and idle limits |
| FLEET_QUEUE_MAX / FLEET_QUEUE_MAX_PER_CLIENT | 48 / 24 | queue limits |
| FLEET_CB_FAILURES / FLEET_CB_OPEN_S / FLEET_CB_MAX_OPEN_S | 3 / 15 / 300 | circuit breaker |
| FLEET_PROBE_INTERVAL_S / FLEET_PROBE_TIMEOUT_S | 5 / 3 | /api/ps probe |
| JEV_BUSY_RETRY_AFTER | = queue wait | Retry-After floor |
| DEVICE_SELECT / DEVICE_SELECT_CONFIG | unset / {} | weakest_capable selector and its JSON overrides |
| ENABLE_GPU_ROUTE | 0 | fleet routing on/off |
| GPU_POLL_INTERVAL / GPU_STALE_AFTER | 5 / 30 s | host polling and staleness |
| RESERVE_SLOTS_SELF | 1 | selector's Raider reserve |
