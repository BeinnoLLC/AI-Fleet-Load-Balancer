# Placement settings keys

Most keys are persisted in the event SQLite database (`placement_settings`). Read with `GET /fleet/placement/settings`; write one typed value with `POST /fleet/placement/settings` as `{"key": ..., "value": ..., "scope": ..., "target": ...}`. Machine targets are host names. GPU targets are `host:index`.

The five routing-safety controls owned by the settings wizard are the exception: their source of truth is `fleet_settings_wizard.settings_path()` (`settings_wizard.json`). Both `GET/POST /gpu/settings/wizard` and `GET/POST /fleet/placement/settings` read/write those same keys, so there is no SQLite shadow copy. The placement endpoint also accepts the five wizard names together in one JSON object. `GET /gpu/settings/wizard` returns live `routing_live` fields for breaker states, drained machines, active reservations, active pins, and the last rebalance decision; a field says `not collected` only when that field is unavailable.

| Wizard key | Placement meaning | Validation | Endpoints |
|---|---|---|---|
| `breaker_cooldown` | `breaker_cooldown_s` | number, 1–86400 seconds | `/gpu/settings/wizard`, `/fleet/placement/settings` |
| `usage_preload` | `preload_enabled` | boolean | same |
| `preload_lead_time` | `preload_lead_min` | integer, 0–1440 minutes | same |
| `machine_drain` | per-machine `drain` | boolean for this front, or `{machine: boolean}` | same |
| `memory_guard_percent` | per-GPU maximum used ratio; low-free threshold is `(100 - value)%` of measured total VRAM | number 50–90, or `{host:index: number}` | same |

| Key | Type | Default | Scope | Endpoint |
|---|---:|---:|---|---|
| `breaker_errors` | integer | `3` | global | `/fleet/placement/settings` |
| `breaker_cooldown_s` | number | `30` | global | `/fleet/placement/settings` |
| `hot_temp_c` | number | `83` | global | `/fleet/placement/settings` |
| `preload_enabled` | boolean | `true` | global | `/fleet/placement/settings` |
| `preload_lead_min` | integer | `15` | global | `/fleet/placement/settings` |
| `drain` | boolean | `false` | per-machine | `/fleet/placement/settings`; convenience toggle `/fleet/placement/drain` |
| `mem_guard_free_mb` | number | `1536` | per-GPU | `/fleet/placement/settings` |
| `heavy_wait_s` | number | `150` | global | `/fleet/placement/settings` |
| `spill_tolerance` | number | `0.03` | global | `/fleet/placement/settings` |
| `residency_min_s` | number | `300` | global | `/fleet/placement/settings` |
| `residency_max_s` | number | `3600` | global | `/fleet/placement/settings` |
| `eviction_margin` | number | `0.20` | global | `/fleet/placement/settings` |
| `rebalance_interval_s` | number | `900` | global | `/fleet/placement/settings` |
| `rebalance_max_moves` | integer | `2` | global | `/fleet/placement/settings` |
| `daily_pin_threshold_rph` | number | `300` | global | `/fleet/placement/settings` |
| `daily_pin_release_ratio` | number | `0.35` | global | `/fleet/placement/settings` |
| `second_copy_sustain_window_s` | number | `300` | global | `/fleet/placement/settings` |
| `load_mb_s` | number | `1500` | global | `/fleet/placement/settings` |
| `kv_bytes_per_token` | number | `32768` | global | `/fleet/placement/settings` |
| `load_guard_used_ratio` | number | `0.90` | global | `/fleet/placement/settings` |
| `preload_min_events` | integer | `2` | global | `/fleet/placement/settings` |
| `preload_keep_alive_s` | number | `900` | global | `/fleet/placement/settings` |

Drain state is exposed by `GET /fleet/placement/status`, `GET /gpu/settings/wizard` (`routing_live.drained_machines`), and the local `/gpu/status` response. Placement values are bounded: spill tolerance cannot exceed `0.25`, memory guard must be `0.50–0.90`, ratios must be `0–1`, and `residency_min_s` cannot exceed `residency_max_s`. Cold loads have a fixed 90% measured-used ceiling independent of the memory guard. Existing wizard values above 90 are clamped to 90 when read; new values above 90 are rejected.

`hot_temp_c` is read live by admission and placement from SQLite; the site controller also accepts the front's current threshold on routed requests. If unset, `FLEET_HOT_TEMP_C` applies, then 83 °C. `FLEET_SLOW_LATENCY_MS` (default 30000 ms) is the measured-history slow threshold; at least three successful durations are required. Unknown history remains not collected and does not mark a host slow. `FLEET_PLACEMENT_DB` can point an independently running site controller at its local placement settings DB.

For a spill row with no reported context and no usage observation, 4096 tokens is an **inferred default**, not a measured context window. It is used only to key the not-fitting observation and to estimate unknown context in background planning.
