# Fleet flood test (fleet_flood.py)

Fires N requests truly in parallel at the live front and judges the routing. Read-only toward the fleet
(it only sends tiny chat requests and GETs /api/tags, /fleet/live, /gpu/devices); it writes only its own
tables in the app SQLite. No sudo, no device pins, no cafe/Medianet contact except through the front.

    .venv/bin/python fleet_flood.py --front http://127.0.0.1:11434 [--n 10] [--models a,b,c] [--api v1|native] [--timeout 180]
    options: --db PATH (default: the front's events.db / JEV_EVENT_DB)  --no-stream  --strict  --json  --no-store
             --mirror-test-runs  --settle SECS  --attrib-tol SECS  --api-key-env VARNAME

Default mix: qwen3:0.6b gemma3:1b qwen3:1.7b llama3.2:3b qwen2.5-coder:1.5b | qwen3:4b qwen2.5:7b gemma3:4b | glm-4.7-flash.
Models missing from the front's /api/tags are skipped and listed with the reason; the rest are cycled to fill N.

Device per request is real data only: x-served-by header, then route events in events.db (kind='route', same
model, finished within --attrib-tol of the client's end time), then /fleet/live routes. Otherwise "not collected".

Verdicts: SPREAD (devices, peak concurrency) | BUSY (every 503 audited against /fleet/live slots sampled before
and during the burst: FALSE_BUSY, real_busy, unverified) | INVENTORY (serving device's own list must contain the
model; "reported" lists are labelled unverified). Exit 0 PASS, 1 FAIL (false busy, inventory mismatch, nothing
succeeded, or with --strict any non-503 error), 2 front unreachable / no usable model.

Stored (append-only, never pruned): flood_runs, flood_requests. --mirror-test-runs also appends test_runs rows.
