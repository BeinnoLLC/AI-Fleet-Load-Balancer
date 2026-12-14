# Fleet load balancer: case matrix

Baseline: `fleet/stable-1214` @ 812632e + hotfix-soft.patch. Line numbers refer to that tree (hotfix applied). `proposed M-xx` means a test in `tests/proposed/test_spec_gaps.py` (xfail while the gap exists).

Totals: **107 cases: 58 OK, 17 BUG, 32 UNTESTED.**

| ID | Case | Expected behaviour | What the code does now (file:line) | Test that covers it | Status |
|---|---|---|---|---|---|
| A-01 | POST /api/chat, streaming | Routed across the fleet, NDJSON relayed chunk by chunk | ollama_front.py:1173,2555,3039 | test_fleet_admission_e2e::queued_request_takes_first_free_slot_on_any_peer | OK |
| A-02 | POST /api/chat, stream=false | Same path, one JSON document back | ollama_front.py:2572 (flag only recorded), :3152 | none (e2e helper always sends stream=true) | UNTESTED |
| A-03 | POST /api/generate (not pinned) | Routed like chat | ollama_front.py:1195,2560 | none (only the pinned diagnostic form is exercised) | UNTESTED |
| A-04 | POST /v1/chat/completions, streaming and not | OpenAI shape, routed; converted to native /api/chat and back when the host cannot pin a variant | ollama_front.py:1208,2325,2419,2728 | none for the converters (_openai_to_native_chat, _v1_native_relabeler) | UNTESTED |
| A-05 | POST /v1/completions | Routed, num_ctx handling | ollama_front.py:2560,2299-2303 (degrades to daemon default window) | none | UNTESTED |
| A-06 | Embeddings: /api/embed, /api/embeddings, /v1/embeddings | Routed to a host that has an embedding model | ollama_front.py:2560-2562 (routed, same planner) | none for routing (test_fleet_embedding only validates diagnostic payloads) | UNTESTED |
| A-07 | GET /api/tags | Lists models actually available in the fleet (verified lists only) | ollama_front.py:1013,1045 (Raider list + verified peer lists; adds strata/openjev stub entries :1073-1092) | none direct; list rules via test_routing_review_fixes::legacy_controller_pc_lists_are_routable_and_labelled | UNTESTED |
| A-08 | GET /v1/models | Same fleet list as /api/tags | ollama_front.py:1096-1109 (Raider's own /v1/models only + aliases) | proposed M-31 test_v1_models_lists_fleet_models | BUG |
| A-09 | POST /api/show for a fleet-only model | Capabilities (tools, vision, completion) of the model wherever it lives | ollama_front.py:2560 (not routed) then :3306 catch-all -> Raider's Ollama only; GET handler :1111 passes name= to Raider (Ollama has no GET show) | proposed M-30 test_api_show_reports_capabilities_for_a_fleet_model | BUG |
| A-10 | /api/show for qwen3:8b returned capabilities None (seen) | tools/completion listed | Same as A-09: answer comes from whatever Raider's Ollama returns; the front never rewrites or merges capabilities. Root cause on Raider cannot be checked from the box (not collected) | proposed M-30 | BUG |
| A-11 | GET /api/ps | Models resident across the fleet (or clearly Raider-only) | ollama_front.py:3306 -> Raider only; per-host residency is kept internally by HealthRegistry (fleet_lb.py:518) | none | UNTESTED |
| A-12 | Streaming error after first byte | Client sees the stream end; route row 'error', request event 'error', slot released | ollama_front.py:3089-3091,3142-3150 | test_fleet_admission_e2e::streamed_success_logs_one_request_and_mid_stream_error_logs_error | OK |
| A-13 | Client disconnect while queued | 499, slot never booked, route row closed | ollama_front.py:2860-2871 | test_fleet_lb::cancelled_waiter_after_grant_returns_slot (queue level); e2e z_every_started_route_is_closed_with_a_device | OK |
| A-14 | Client disconnect during send (cold load) | Upstream call cancelled, slot freed at once | ollama_front.py:2958-2978 | test_fleet_admission_e2e::z_every_started_route_is_closed_with_a_device | OK |
| A-15 | Client disconnect mid-stream | Upstream abandoned, slot freed, route 'error' | ollama_front.py:3061-3068,3142 | test_fleet_admission_e2e::local_route_rows_name_the_device_and_finish | OK |
| A-16 | Upstream sends no first byte within JEV_PROXY_READ_TIMEOUT (120 s) | Abandon, mark host wedged (hard circuit failure), route 'error' | ollama_front.py:3055,3073-3081 | test_review_fixes (timeout knob only) | UNTESTED |
| A-17 | Stream idle > JEV_STREAM_IDLE_TIMEOUT (120 s) | Same as A-16 after the first chunk | ollama_front.py:349,3073 | none | UNTESTED |
| A-18 | Send-phase timeout (no headers) | 502 JSON, failure recorded, one failover if ConnectTimeout | ollama_front.py:3155-3181 | none | UNTESTED |
| A-19 | Peer answers 404/502/503(no Retry-After)/504 before first byte | One failover to another host; the failed host excluded for the retry | ollama_front.py:2520-2553,2984-2996 | test_placement::exclude_urls_failover (selector only) | UNTESTED |
| A-20 | Peer 503 WITH Retry-After (controller 'no PC available') | Not a host fault; retry elsewhere or relay honestly | ollama_front.py:2984-2987 skips failover when Retry-After is present; then :2997 marks the host sick | proposed M-14 TestControllerRefusalScope | BUG |
| A-21 | Cold load: client gives up after ~8 s while Sonic needs 16 s (Hermes) | Front should not make a retry storm: prefer a warm host, or answer within the client's window, or keep the work alive | No early-byte, keep-alive or warm-up logic in the repo. Warm preference only (fleet_admission.py:288). Retries by the client each queue again (ollama_front.py:2850) | none | BUG |
| A-22 | Abandoned (timed-out) client request keeps running upstream | Slot released when the client socket closes | ollama_front.py:3042-3068 (watch task) | test_fleet_admission_e2e::z_every_started_route_is_closed_with_a_device | OK |
| A-23 | x-served-by / x-route-reason headers | Tell the caller which device served it (weakest_capable mode only) | ollama_front.py:2708-2717,3005-3010 | test_device_select::front_forwarding | OK |
| A-24 | Hermes hint stripping | hermes_route body key / X-Hermes-Route never forwarded upstream | device_select.py:34-47,ollama_front.py:2587-2590 | test_device_select::hint_inference_and_strip | OK |
| B-01 | Tier: tools, review, glm-4.7-flash, >8 GB => heavy | Heavy | device_select.py:50-57 | test_device_select::hint_inference_and_strip | OK |
| B-02 | Tier by size: <=3 GB light, <=5 standard, else heavy; unknown size => heavy | As stated | device_select.py:56-57 | test_device_select::bad_hints | UNTESTED |
| B-03 | Heavy hint from client text matching 'review' anywhere in the last user message | Only real review jobs heavy | device_select.py:45 regex \breviews?\b on the last user message: any message containing the word 'review' becomes heavy | test_device_select::hint_inference_and_strip | UNTESTED |
| M-01 | Light model, all bands free | Weakest band (Medianet) first, round-robin within the band | device_select.py:122-182,fleet_admission.py:292-299 | test_fleet_admission::free_verified_medianet_pc_is_picked_for_light_model_before_sonic | OK |
| M-02 | Round-robin inside a band | Cursor per (model, band), controller counts once per free PC | device_select.py:102-119 | test_device_select::band_round_robin, controller_free_slot_weighting | OK |
| M-03 | Controller band when many PCs are 3070s | Medianet remains the weakest band | fleet_admission.py:214-215: band = MEDIAN rank of eligible PCs (3070=40) so it sorts after an RTX 3060 (30) | proposed M-03 | BUG |
| M-04 | Free resident model on a stronger band vs free cold Medianet PC | Weakest capable band wins ('move up only when the band is busy/failing/hot/slow') | fleet_admission.py:288-296: warm hosts first, cold added only if warm wait > cold-load estimate; Vulcan has KEEP_ALIVE=-1 so it is always warm | proposed M-04, M-04b; test_fleet_admission::cold_host_held_back_only_while_warm_wait_is_short asserts the warm-first rule | BUG |
| M-05 | Move up a band only when the whole band is busy | Next band offered while the weak band is full | fleet_admission.py:299,fleet_lb.py:250 (re-planned every 0.5 s) | test_fleet_admission::all_full_queues_and_takes_first_slot_freed_anywhere | OK |
| M-06 | Whole band failing / hot / slow | Band skipped; stronger band used | fleet_admission.py:259 (hot), device_select.py:154-159 (failing, slow) | test_device_select::band_peers_must_all_be_unavailable_to_escalate | OK |
| M-07 | Half-open host with free slots while eligible hosts are full | Trial request goes to it (it is how it recovers); light requests are not shed | fleet_admission.py:313: trials only when NOTHING is eligible | proposed M-07; test_routing_review_fixes::broken_circuit_is_only_a_last_resort_trial | BUG |
| M-08 | Several soft-excluded hosts, no other host | All offered as trials, one per slot | fleet_admission.py:314-319 picks only trials[0] | proposed M-08; test_soft_exclusion_trial (single host) | BUG |
| M-09 | glm-4.7-flash with Raider and vulcan-g0 yielded, Sonic and vulcan-g1 'failing this model recently' | Not refused: last-resort trial | fleet_admission.py:44,245,313 (hotfix-soft.patch) | test_soft_exclusion_trial::soft_exclusions_cover_model_failures_and_cooldown | OK |
| M-10 | Host that failed THIS request | Never retried for it, never a trial | fleet_admission.py:239-246 (not in SOFT_EXCLUSIONS) | test_review2_fixes::host_failed_for_this_request_is_never_a_last_resort_trial | OK |
| M-11 | Light request, everything non-reserved full | Queue, then 503 only after the wait window | fleet_admission.py:270 reserved for heavy jobs; ollama_front.py:2876-2906 | test_fleet_admission::all_full_whole_window_sheds_with_per_host_reasons | OK |
| M-12 | Raider for light work | Never (spec text also says 'last resort': ambiguous) | fleet_admission.py:270 (excluded unless it is the scheduler's primary) | test_fleet_admission::raider_used_last_for_glm_and_never_for_light; proposed characterisation test | OK |
| M-13 | Raider for heavy work | Last, after every non-reserved eligible host is full | fleet_admission.py:290,297-298 | test_fleet_admission::raider_used_last_for_glm_and_never_for_light | OK |
| M-14 | Controller 503 'no PC available' for one model | Only that model is ruled out on the site | ollama_front.py:2993,2997 -> gpu_monitor.py:799 cooldown 30 s + health failure on the whole controller URL; ollama_front.py:2984 failover not taken because the controller sets Retry-After (fleet_site.py:536) | proposed M-14 (e2e); model_stats treats 503 as neutral only for per-model stats (model_stats.py:48) | BUG |
| M-15 | Raider headroom for Hermes on heavy work | FLEET_SELF_HERMES_RESERVE slots kept for Hermes-flagged calls | fleet_admission.py:225-226 | proposed characterisation test; test_device_select::reserve_heavy_headroom_and_pins | OK |
| M-16 | Hermes flag is client-controlled | Not an access control; any caller can claim it | ollama_front.py:2583-2586 | none | UNTESTED |
| M-17 | Unknown GPU model (GTX 1650, A-series, 2080) rank | Sensible weakest-first rank | device_select.py:70-77: names missing from the table fall back to VRAM GB + tok/s/10 (a 24 GB unknown card ranks 24, below a 3060) | none | UNTESTED |
| M-18 | Within Medianet, which PC is used first | Weakest GPU first (1650 before 3070) | fleet_site.py:457-473 (repo controller) chooses lowest inflight then HIGHEST vram_gb first; the front cannot steer the PC | none | BUG |
| M-19 | Warm hint cache (60 s) | Never re-pins Raider while a peer has the model | ollama_front.py:370-402 | none | UNTESTED |
| M-20 | Controller-wide (aggregate) model list | Never drives routing as if verified | fleet_admission.py:120-121 returns it as 'controller_aggregate' (labelled) when no per-PC list exists | proposed M-20 | BUG |
| M-21 | Legacy controller per-PC lists that are identical copies | Treated as shared, not verified | fleet_admission.py:114-119 accepts them (FLEET_ACCEPT_LEGACY_CONTROLLER_INVENTORY default 1, :61) | proposed M-21; test_routing_review_fixes::legacy_acceptance_can_be_switched_off | BUG |
| M-22 | Per-PC verified/stale_grace list | Used; empty list = no models | fleet_admission.py:97-101 | test_pc_inventory_contract; test_review2_fixes::explicitly_empty_verified_inventory_means_no_models; proposed characterisation test | OK |
| M-23 | Server inventory older than FLEET_SERVER_INVENTORY_MAX_AGE_S (180 s) | Not routed on | gpu_monitor.py:267-279 | test_heartbeat_inventory_provenance | OK |
| M-24 | Medianet PC inventory older than FLEET_INVENTORY_ROUTE_MAX_AGE_S (600 s) | Blocked / stale label | fleet_site.py:43 (controller side) | test_pc_inventory_contract | OK |
| M-25 | Per-PC model lists stored in SQLite and used by /fleet/live | Stored with no pruning | fleet_store.py:22 inventory_snapshots holds the device json every 10 s (ollama_front.py:1628); per-PC model lists of a controller are not reported yet (one combined list) | test_pass_g (persistence) | BUG |
| M-26 | Model fits the PC's VRAM incl. context window | Weights + KV for the effective num_ctx | fleet_admission.py:65-82 counts weights x1.2+1.5 GB only; unknown size fits | test_routing_review_fixes::fits_uses_free_memory (weights only) | BUG |
| M-27 | 4 GB PC and a model that needs more | Not offered | fleet_admission.py:76-81 | proposed characterisation test | OK |
| M-28 | Medianet PC offline / yielded / leased / Ollama down / hot | Dropped individually, others still count | fleet_admission.py:134-148 | proposed characterisation test; test_fleet_admission::blocked_medianet_pc_is_skipped_and_never_counted | OK |
| M-29 | Tunnel host max_model_gb default 6 | Models above it never go to Medianet | fleet_tunnel.py:128 (site_max_model_gb), fleet_admission.py:268 | test_routing_review_fixes::tunnel_hosts_use_tunnel_freshness_not_tcp (freshness only) | UNTESTED |
| Q-01 | Free slot on any capable host | Granted immediately | fleet_lb.py:261-266 | test_fleet_lb::direct_admission_under_capacity | OK |
| Q-02 | All full | Wait fleet-wide; take the first slot freed on any host | fleet_lb.py:250-297 | test_fleet_admission::all_full_queues_and_takes_first_slot_freed_anywhere; e2e queued_request_takes_first_free_slot_on_any_peer | OK |
| Q-03 | Wait window | JEV_QUEUE_MAX_WAIT 20 s, X-Client-Max-Wait lowers it, /v1 uses JEV_V1_MAX_WAIT (20 s; comment says 'shed fast' but equals the default) | ollama_front.py:282-315 | test_client_max_wait | OK |
| Q-04 | Slot frees just at the deadline | Fresh plan tried once before the 503 | ollama_front.py:2878-2889,fleet_lb.py:240 | test_routing_review_fixes::broken_planner_grants_nothing_and_try_now_books_a_free_slot | OK |
| Q-05 | Priority, per-client fairness, FIFO | interactive > normal > background; least-recently-served client first | fleet_lb.py:232 | test_fleet_lb::priority_beats_arrival_order, fairness_between_clients_same_priority | OK |
| Q-06 | Queue limits 48 total / 24 per client | 503 'queue full' | fleet_lb.py:270-275 | test_fleet_lb::queue_full | OK |
| Q-07 | Nobody can run the model at all | Immediate 503 with per-host reasons, not a long wait | ollama_front.py:2839-2849 | test_fleet_admission_e2e::model_only_on_yielded_host_gets_yield_503_with_alternatives | OK |
| Q-08 | Retry-After value | (queue/slot+1) x median wait, in [default, 4x default] | fleet_lb.py:354 | test_fleet_lb::retry_after_bounds; test_retry_after | OK |
| Q-09 | Parallel burst of N light requests | Spread over free slots on several hosts at once | fleet_lb.py:211-238 | test_load_fleet (load harness); e2e run_round | OK |
| Q-10 | Planner crashes | Grants nothing, request times out honestly | fleet_lb.py:187-197, ollama_front.py:760 (_PlanFailed) | test_routing_review_fixes::broken_planner_grants_nothing_and_try_now_books_a_free_slot | OK |
| Q-11 | Slots for a remote host that declares none | FLEET_REMOTE_DEFAULT_SLOTS (1) | ollama_front.py:265-273 | test_routing_review_fixes::remote_host_without_capacity_gets_conservative_default | OK |
| Q-12 | Medianet slots | One per usable PC (FLEET_MEDIANET_PC_SLOTS) vs the controller's own inflight accounting | fleet_admission.py:152; fleet_site.py:466 enforces 1 per PC independently, so a mismatch returns 503 'no PC available' | test_routing_review_fixes::controller_capacity_is_member_slots_not_primary_cap | UNTESTED |
| P-01 | Explicit pin, pinned device up | Only that device | device_select.py:138 | test_device_select::least_inflight_initial_tie_and_strict_pin | OK |
| P-02 | Explicit pin, pinned device down/busy | 503, no fallback | device_select.py:180; ollama_front.py:2603 (diagnostic path skips queue) | test_device_select; proposed characterisation test; e2e pinned_test_request_stays_on_its_host | OK |
| P-03 | Pin via ordinary /api/chat or /v1 | Not offered: no pin parameter exists on those paths | Only POST /gpu/test and /gpu/diagnostic/generate pin (:1936,:1183) | none | UNTESTED |
| Y-01 | Raider USER ACTIVE | Excluded, models unloaded, others queue fleet-wide | ollama_front.py:607-640,720-721; user_gpu.py:604 | test_user_yield (44 tests) | OK |
| Y-02 | Yielded and no other host can run the model | 503 with Retry-After and alternatives | ollama_front.py:788-799 | test_fleet_admission_e2e::model_only_on_yielded_host_gets_yield_503_with_alternatives | OK |
| Y-03 | GPU leased for a render | Excluded; refuse loading locally | ollama_front.py:2664-2673,726 | test_blocking_review, test_fleet_control (lease) | OK |
| Y-04 | GPU at/above FLEET_HOT_TEMP_C (83) | Host (or PC) excluded; cooler ones used | fleet_admission.py:259,74; device_select.py:148 | test_device_select::skip_bad | OK |
| Y-05 | Hot temp unknown (not collected) | Not treated as hot, not invented | temp None passes (:259 isinstance guard) | none | UNTESTED |
| H-01 | 3 soft failures open the circuit; backoff 15 s doubling to 300 s; half_open trial | As described | fleet_lb.py:421-510 | test_fleet_lb::breaker_soft_failures_then_backoff_and_probe_recovery | OK |
| H-02 | Hard failure (timeout) needs a real success to close | As described | fleet_lb.py:481-489 | test_fleet_lb::breaker_hard_failure_needs_real_request_success | OK |
| H-03 | Upstream 5xx cooldown FLEET_FAIL_COOLDOWN_S (30 s) | Host skipped for 30 s, then trial | gpu_monitor.py:799-815,350 | none (no test mentions the knob) | UNTESTED |
| H-04 | Per-model demotion (<80 % after 10 requests, one probe per 120 s, never all hosts) | As described | model_stats.py:219-250 | test_model_stats::demote_and_recover, needs_min_requests_and_never_all | OK |
| H-05 | Measured speed feeds 'slow' | Median tok/s per host under the tier target = slow | device_select.py:157-159; ollama_front.py:3120-3136 | test_device_select::provisional_health_windows_and_speed | OK |
| H-06 | Serving-port probe failing / tunnel stale > 45 s | Host excluded | fleet_tunnel/gpu_monitor.py:784-797 | test_routing_review_fixes::tunnel_hosts_use_tunnel_freshness_not_tcp | OK |
| H-07 | Active /api/ps probe feeds residency and circuit | Every 5 s | fleet_lb.py:518-555 | test_fleet_lb::probe_marks_dead_host_down_and_reads_ps | OK |
| C-01 | /v1 request without num_ctx | Window sized to what the chosen host can hold | ollama_front.py:2272 forces FLEET_MIN_NUM_CTX=65536; ollama_front.py:2181-2182 only hosts with ctx_fit get fitted; tunnel hosts have none | proposed none possible without a seam (closure in _build_app) | BUG |
| C-02 | /v1 request with explicit num_ctx > 4096 | Honoured (rounded up to a power of two), clamped to the host if needed | ollama_front.py:2262-2270 | test_yield_routing_e2e (partial) | UNTESTED |
| C-03 | num_ctx <= 4096 on /v1 | Honoured as a deliberate stub window | ollama_front.py:2269 | none | UNTESTED |
| C-04 | Native /api/chat without num_ctx | Daemon default (Raider/Vulcan units set 65536) | ollama_front.py:2254-2259 returns None | none | UNTESTED |
| C-05 | Variant chains (model-ctx64k-ctx64k) | Normalised to the base name | ollama_front.py:2261 | none | UNTESTED |
| C-06 | ctx64k vs plain tag on one host | Distinct models: residency of one must not be reported as the other for fit/warm | fleet_lb.py:394-399 collapses them to one key; fleet_admission.py:148 resident=True skips the free-VRAM check | proposed characterisation of model_key; no test for the fit side | BUG |
| C-07 | Host cannot store variants (create fails) | Remember, serve natively at the same window | ollama_front.py:2211-2233,2273-2278 | none | UNTESTED |
| C-08 | keep_alive handling | Pass through; affinity not kept when keep_alive=0 | ollama_front.py:2378-2379,3137-3141 | none | UNTESTED |
| C-09 | Cold-load estimate (size x FLEET_COLD_LOAD_S_PER_GB 2.0) | Decides cold vs warm host | fleet_admission.py:218,288 | test_fleet_admission::cold_host_held_back_only_while_warm_wait_is_short | OK |
| T-01 | Events, tests, inventory, health persisted, no pruning | Never deleted | event_log.py (no DELETE); fleet_store.py (no DELETE) | test_review_fixes::legacy_history_retains_unmigrated_events | OK |
| T-02 | GPU sparkline history | Health history stored in SQLite without pruning | fleet_store.py:139-148 health_samples rows are kept (no DELETE). gpu_monitor.py:412-452 prunes only the in-memory/JSON sparkline cache (HISTORY_MS = 10 min), which is a read cache | test_pass_g (persistence) | OK |
| T-03 | Telemetry not collected | Shown as null / 'not collected' | `_finite`/`clean_models` never invent (gpu_monitor.py:195-215); inventory 'unavailable' status | test_heartbeat_inventory_provenance | OK |
| T-04 | Each request: one start, one finish or error, with a device | Exactly one terminal event | ollama_front.py:2787-2800 (route_done), :3024 guard | test_fleet_admission_e2e::z_every_started_route_is_closed_with_a_device; test_pass_k3 | OK |
| T-05 | Failover attempt shares one request id | error row then finished row with fallback_from | ollama_front.py:2766,2801 | none | UNTESTED |
| T-06 | Route event with null device (ghost 'Unassigned') | Never | ollama_front.py:2770-2784 _route_device_for | test_fleet_admission_e2e::local_route_rows_name_the_device_and_finish | OK |
| T-07 | /fleet/live: per-device queues, busiest first, IPs masked | As described | fleet_live_view.py:231-373; ollama_front.py:1717 | test_fleet_live_view (16 tests) | OK |
| T-08 | Stale route rows (never finished) | 'Outcome not reported' after FLEET_ROUTE_EXPIRE_S (600) | dashboard_api.py:110-118 | test_review2_fixes::bad_route_expire_env_falls_back | OK |
| N-01 | Front talks to the controller only | Never 192.168.1.211 or a cafe PC | fleet_tunnel.py:128 (tunnel URL); 192.168.1.211 only in fleet_siteapi.py:273 enrol script | none asserting the absence | UNTESTED |
| N-02 | Medianet5 (no GPU) skipped | 'no GPU reported' reason | fleet_admission.py:69-70 | none | UNTESTED |
| N-03 | Tunnel down | Host excluded, in-flight fails with 'tunnel closed' | fleet_tunnel.py:136; model_stats.py:57 | test_fleet_tunnel; test_tunnel_cleanup | OK |
| N-04 | Controller state frame -> members | Per-PC rows ingested | gpu_monitor.py:576-620 | test_fleet_tunnel | OK |
| S-01 | Staging FLEET_STAGING=1 FRONT_PORT=11499 | 127.0.0.1 only, separate events DB, no control channel/TLS | ollama_front.py:434-438,3343,3301,3354 | test_pass_e/test_pass_g (staging source) | OK |
| S-02 | Hermes via the front (root and sp) | Goes through :11434 like any caller | No sp-specific code or name in the repo | none | UNTESTED |
| S-03 | Acasia VM 192.168.1.178 | Only use the model router, never change it | Not referenced anywhere in this repo | none | UNTESTED |

Notes
- OK: the code matches the requirement and a test exercises it (or a passing proposed test characterises it). BUG: the code contradicts a stated requirement. UNTESTED: the code looks right, or cannot be judged from the repo, and nothing asserts it.
- M-12 is ambiguous in the requirement text ("never used for light work" vs "last resort"). The code follows "never"; confirm with Hazem.
- A-10: the capabilities None seen for qwen3:8b is data from Raider's Ollama; the repo shows only that the front neither routes nor repairs /api/show.
- M-18 describes the repo's fleet_site.py; the production controller is the root-owned older copy and was not inspectable here.
