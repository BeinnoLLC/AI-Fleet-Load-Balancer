# DEPLOY: Medianet PC cards on the Live tab (controller change, medianet-vm)

NOT deployed. Needs root on medianet-vm. The hub side (this repo) works without it and shows every field it does
not get as "not collected"; this change is what fills the per-PC fields.

## What the code already does (no change needed)
* Each PC agent (fleet_nodeagent.py) already reports per sync: GPUs from nvidia-smi (name, memory_total_mb,
  memory_used_mb, utilization_pct, temperature_c) and the models loaded in its Ollama (/api/ps).
* The controller already forwards gpus and the model inventory to the hub (state frame nodes[].gpus).

## What was missing (found by reading the code, 2026-12-14)
| Need | Path checked | Result |
|---|---|---|
| Which PC served a request | response header from Site.handle() | only content-type was returned, so no PC name |
| Which PC is busy | state frame nodes[].inflight | Site.pcs[n]["inflight"] was tracked but never forwarded (hub showed inflight null) |
| Loaded models per PC | state frame nodes[].loaded | collected from /api/ps but never forwarded |
| Stream body | not inspected | the hub never parses bodies for identity |

## Change (fleet_site.py only)
* handle(): response headers add x-served-by and x-fleet-pc = the serving PC's name (sanitised to [A-Za-z0-9._-], 64 chars).
* pc_list() / NODE_FIELDS: nodes[] gain inflight (int, None when the PC is offline), loaded
  ([{name, size_vram, expires_at}], max 20, None when offline) and loaded_at (epoch of the PC's last sync).
* No new connections: the controller only republishes what the PCs already send on their existing sync. Nothing contacts a PC directly.

## Hub side (this repo; ollama_front.py, device_tests.py, fleet_live_view.py, dashboard_page.py)
* The tunnel already forwards the controller's response headers to the front (fleet_tunnel.py sends them in the "head" frame and
  rebuilds the httpx response from them), so x-served-by / x-fleet-pc arrive unchanged. The front reads either one.
* The header is only known once the answer starts, so the front logs a second "started" route row (same start time) that carries the
  PC; the request then shows on that PC's card while it is still running. Basis on the chip: "x-served-by header".
* Without a header, a controller request is placed only when the controller's own per-PC busy state leaves one answer: exactly one
  started route is left (after the header-named ones), exactly one online PC reports more in-flight work than is already placed on
  it, and that PC's model list (when verified) contains the route's model. Basis: "controller per-PC busy state (unambiguous)".
  Several routes or several busy PCs: nothing is guessed and the request stays on the "<site> · PC not reported yet" row at the top of
  the Medianet PCs section (never in "Device not reported").
* PC cards: in flight = the controller's per-PC count (else the matched route chips), "+N running (request details not collected)"
  when the controller reports more than was matched, and the same GPU block as the host cards with "Loaded now" from loaded_models
  (not collected per field; an older controller that sends no loaded list shows "not collected").

## Deploy (as root on medianet-vm)
    cd /opt/openjev-fleet/current            # the controller's install dir (see openjev-fleet-site.service ExecStart)
    cp fleet_site.py fleet_site.py.bak-$(date +%Y%m%d-%H%M%S)
    install -m 0644 /path/to/new/fleet_site.py fleet_site.py
    sudo systemctl restart openjev-fleet-site.service
    sudo systemctl status openjev-fleet-site.service --no-pager | head
The hub (Raider, ollama-openjev-front.service) needs this repo's version for the cards; restart it with
sudo systemctl restart ollama-openjev-front.service. The tunnel reconnects by itself within ~10 s.

## Verify (read-only, from any machine that can reach the hub)
    curl -s http://192.168.1.11:11434/gpu/devices | python3 -c "import json,sys; d=json.load(sys.stdin); print([(x['name'], x['inflight']) for x in d['devices'] if x['kind']=='pc'])"
    curl -s http://192.168.1.11:11434/fleet/live | python3 -c "import json,sys; d=json.load(sys.stdin); print([(p['name'], p['inflight_count'], p.get('loaded_models')) for p in d['pcs']])"
Expect integers for inflight and a model-name list (or []) for loaded_models; send one gemma3:1b request and the
chip appears on the PC card that served it (basis "x-served-by header").

## Rollback
Restore fleet_site.py.bak-*, restart openjev-fleet-site.service. The hub then falls back to "PC not reported yet"
on the medianet-vm row (and the unambiguous-only busy-state rule needs inflight, so it also degrades to that row).
