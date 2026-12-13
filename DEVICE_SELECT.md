# Weakest capable routing

Opt in with `DEVICE_SELECT=weakest_capable`. With the flag absent, the previous
routing policy is retained. No services need changing to run the unit tests.

The policy in `device_select.py` groups devices by ascending GPU power, then
round-robins over qualifying peers in the weakest available band. Default bands
start at the weakest remaining power rank and include ranks up to 1.25 times
that anchor (inclusive); they do not chain overlapping 25% neighborhoods.
Busy or unhealthy devices remain in the band inventory so temporary load does
not shift the boundaries. A stronger band is used only when no peer in the weaker
band qualifies. Active-user hosts are unavailable. Raider is always in a final,
reserved partition for non-heavy requests, even with a low explicit power rank.

Cursors belong to the monitor and are independent per model and band. Peers have
a stable name/URL order; least-inflight breaks the initial tie, and subsequent
picks advance to the next eligible peer. Each controller contributes one entry
per free member slot, while each ordinary host contributes one entry. Thus 11
free PCs behind medianet-vm receive 11 shares for each ordinary band peer's one.
The caller can supply `cursors` to the policy directly for deterministic tests. The monitor adapts cached
GPU readings, model inventory, model-specific request history and circuit state.
Missing success or performance samples are UNKNOWN, not positive health evidence.
An UNKNOWN candidate can receive a probe only when no proven candidate is free,
on every tenth selection call. There is no local fallback in this mode: no
candidate produces a retryable 503. Circuit-open, yielded, hot and measured-slow
hosts cannot be recovery probes. The existing `/gpu/test` device pin path remains
strict and independent of automatic routing; the pure selector also supports
strict name/URL pins.

`X-Hermes-Route` accepts JSON with tier, lang, tools, difficulty and conf. The body
field `hermes_route` accepts the same object. Header precedence applies; malformed
hints fall back to inference. Body metadata and the header are removed before
forwarding. Tools, review difficulty, glm-4.7-flash and models larger than 8 GB
force heavy. Otherwise the default size tiers are <=3 GB light, <=5 GB standard,
and heavy. Explicit valid tier hints can refine that classification.

`DEVICE_SELECT_CONFIG` accepts a JSON object overriding `device_select.DEFAULTS`:
`targets` (per-tier tok/s), `max_temp`, `min_success_rate`, `max_errors`,
`context_factor`, `context_gb`, `max_slots`, `reserve_slots_self`, `probe_every`, `band_tolerance` (default `0.25`), and `band_boundaries`.
For example, `"band_boundaries": [35, 55, 80]` defines inclusive upper rank
limits and a final band above 80; it overrides the relative tolerance.
Probe frequency is capped at one per ten calls even if configured more frequently.
`RESERVE_SLOTS_SELF` defaults to 1; the JSON override takes precedence.
Host configuration can set `power_rank`, `reserved_heavy`, `secondary`, `cafe`,
and `slots`. Explicit host slots win; otherwise slots are
floor((VRAM GB - 1.5)/(model GB * 1.2)), clamped to 1..6.
Raider defaults to reserved-heavy. Non-heavy requests leave its reserved slots
unused, including during admission. Heavy requests use its normal capacity.
Routing events persist the reason and tier in `why`.

Selection totals appear as `selection_counts` (host name → count) on `/metrics`,
`/status`, and `/gpu/fleet`. They count successful routing selections, including
pins, recovery probes, and retry selections, rather than completed requests.
Counters and cursors are in memory and reset when the monitor restarts. Status
previews do not advance cursors, probe cadence, counters, or routing diagnostics.

## Band round-robin validation

Using `/home/hazemhagrass/workspace/openjev-ollama/.venv/bin/python` with
`PYTHONPATH=.`:

- `-m pytest -q tests/test_device_select.py`: 51 passed.
- `-m pytest -q --continue-on-collection-errors`: 159 passed, 4 failed, 6 errors.
  All unsuccessful cases are blocked by sandbox socket creation permissions;
  their names match the previous validation record below (including the
  collection error for `test_yield_routing_e2e.py`).

Tests cover 30 requests split 10/10/10, escalation and recovery, unhealthy peers,
configurable boundaries, independent model cursors, strict pins, Raider last,
11:1 and partially busy controller weighting, counters, and read-only previews.

## Validation record

Baseline HEAD: `e0064c5` (another person's WIP snapshot; preserved).
Interpreter: `/home/hazemhagrass/workspace/openjev-ollama/.venv/bin/python`.

The required `-m pytest tests -q` command, run before edits and after changes,
stops at collection with `PermissionError: Operation not permitted` from socket
creation in `tests/test_yield_routing_e2e.py`.

The supplemental run with `--ignore=tests/test_yield_routing_e2e.py` at HEAD had
108 passed, 4 failed and 5 errors. After implementation it has 138 passed, the
same 4 failures and the same 5 errors. All 30 new selector/integration cases pass.
No new failures. Existing unsuccessful tests:

- `test_fleet_site.py::GizmoAndCreds::test_connector_idempotent_enable_disable_hosts`
- `test_fleet_site.py::LocalApi::test_lan_edge_requires_connector_ip_host_and_access_jwt`
- `test_fleet_site.py::LocalApi::test_token_host_check_and_endpoints`
- `test_load_fleet.py::test_load_against_mock_backend`
- `test_fleet_control.py::E2E::test_full_flow`
- `test_fleet_site.py::SiteSim::test_full_pc_lifecycle`
- `test_fleet_tunnel.py::TunnelSim::test_request_routed_through_tunnel`
- `test_fleet_tunnel.py::TunnelSim::test_state_frames_do_not_wipe_heartbeat_facts`
- `test_fleet_tunnel.py::TunnelSim::test_unapproved_or_wrong_token_refused`

New forwarding tests use ASGI and mock transports without opening sockets or
contacting hosts. No services were restarted and no fleet configuration or
credentials were edited.

## Fleet-wide admission (any model)

The scheduler's pick is only the first choice. Admission (fleet_admission.py,
AdmissionQueue.acquire_any) grants the first free slot on any host that can
take the same request, and re-evaluates that set on every release and every
0.5 s while the request is queued. A 503 "fleet busy" is returned only when no
capable host had a free slot for the whole wait window; its why text (and the
events row's scores) lists every host, and every Medianet PC, with its reason.
Every re-pick is logged as a routing event whose why starts with "re-pick".

Eligible: online, routable, not leased/yielded/user-active, not hot, not
circuit-open, failing this model or already failed by this request, model on a
verified inventory younger than FLEET_SERVER_INVENTORY_MAX_AGE_S, model fits
(max_model_gb, per-GPU VRAM for PCs). Order: the scheduler's choice and hosts
with the model resident first, then the weakest band (Medianet PCs, then
Sonic/Vulcan by power rank), lowest load first. A cold host is used only when
the best warm host's estimated wait exceeds the cold-load estimate or what is
left of the window. Raider (reserved) is used only when every other eligible
host is full, never for light work, and keeps FLEET_SELF_HERMES_RESERVE slots
for Hermes on heavy work. Device pins (/gpu/test), peer hops and the num_ctx
local pin stay strict. A Medianet controller counts one slot per PC that is
online, approved, not yielded or leased, Ollama-ready, inventory routing
verified or stale_grace, lists the model and fits it.

Capacity per host: fleet_hosts.json "slots", else the num_parallel the host
reports (peer /gpu/status or push heartbeat, from FLEET_NUM_PARALLEL or
OLLAMA_NUM_PARALLEL in that host's environment), else the front default.

| Env | Default | Meaning |
| --- | --- | --- |
| FLEET_WIDE_ADMISSION | 1 | 0 restores single-host admission |
| FLEET_COLD_LOAD_S_PER_GB | 2.0 | cold-load estimate per GB of model |
| FLEET_DEFAULT_HOLD_S | 30 | assumed slot hold time until measured (EWMA per host) |
| FLEET_HOT_TEMP_C | 83 | GPU temperature that excludes a host or PC |
| FLEET_SELF_HERMES_RESERVE | 1 | Raider slots kept for Hermes on heavy work |
| FLEET_MEDIANET_PC_SLOTS | 1 | slots per Medianet PC when it reports none |
| FLEET_NUM_PARALLEL | unset | overrides the reported daemon parallelism |
