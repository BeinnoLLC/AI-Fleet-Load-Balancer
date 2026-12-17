# Placement settings keys

All keys are persisted in the event SQLite database (`placement_settings`). Read with `GET /fleet/placement/settings`; write one typed value with `POST /fleet/placement/settings` as `{"key": ..., "value": ..., "scope": ..., "target": ...}`. Machine targets are host names. GPU targets are `host:index`.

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

Drain state is exposed by `GET /fleet/placement/status` and in the local `/gpu/status` response.
