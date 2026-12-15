"""Models control page backend: hub.yaml's model list vs what each host has, plus a queued "install on host" request.

GET  /gpu/hub/models    read-only table (model x host: present / missing / not-reported, fit vram | offload | no | unknown).
POST /gpu/hub/install   {"model": ref, "host": name}: NEVER runs anything. It appends a request to a JSON file under the
                        front's data dir and answers 202; the hub runner (fleet/model-hub.sh requests) picks it up later.
                        Off unless FLEET_HUB_CONTROL=1. Admin only: the fleet admin token (x-fleet-admin, same one as
                        /fleet/admin/call) AND a direct private/loopback/tailnet client (no proxy headers). Each request
                        is logged as a 'hub' event.
Config: FLEET_HUB_CONFIG = path of hub.yaml (needs PyYAML); FLEET_HUB_REQUESTS_FILE overrides the queue file
(default: <dir of the events db>/hub-install-requests.json).
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "fleet"))

import fleet_vramfit as vf  # noqa: E402


def enabled() -> bool:
    return os.environ.get("FLEET_HUB_CONTROL") == "1"


def _mh():
    import model_hub
    return model_hub


def load_hub_view(path=None):
    """{"models": [...], "hosts": {name: {vram_gb}}, "store": ...} from hub.yaml; {} when absent or unreadable."""
    path = path or os.environ.get("FLEET_HUB_CONFIG")
    if not path or not os.path.isfile(path):
        return {}
    try:
        import yaml
        raw = yaml.safe_load(open(path, encoding="utf-8").read()) or {}
    except Exception:  # noqa: BLE001
        return {}
    hosts = {n: {"vram_gb": (h or {}).get("vram_gb"), "has_path": bool((h or {}).get("ssh") and ((h or {}).get("models_path")
                                                                                                  or (raw.get("defaults") or {}).get("models_path")))}
             for n, h in (raw.get("hosts") or {}).items()}
    return {"models": [str(m) for m in raw.get("models") or []], "hosts": hosts, "store": (raw.get("hub") or {}).get("store")}


def _norm(name: str) -> str:
    n = str(name or "").strip().lower()
    for pre in ("registry.ollama.ai/", "library/"):
        if n.startswith(pre):
            n = n[len(pre):]
    return n if ":" in n.rsplit("/", 1)[-1] else n + ":latest"


def _device_for(host: str, devices):
    h = host.lower()
    for d in devices or []:
        if h in {str(d.get(k) or "").lower() for k in ("name", "host_label", "id", "device_name")} or str(d.get("id") or "").lower() == "server:" + h:
            return d
    return None


def _ram_mb(d):
    for k in ("ram_offload_mb", "ram_mb"):
        if d and d.get(k):
            return d[k]
    return 0


def hub_model_bytes(ref: str, store, devices):
    """Model size in bytes: from the hub's manifest when the store is a local directory here, else from any host that reports it."""
    mh = _mh()
    if store and os.path.isdir(str(store)):
        try:
            return int(mh.model_gb(open(os.path.join(store, mh.manifest_rel(ref)), encoding="utf-8").read()) * mh.GB)
        except (OSError, ValueError):
            pass
    want = _norm(ref)
    for d in devices or []:
        for m in d.get("models") or []:
            if _norm(m.get("name")) == want and m.get("size"):
                return int(m["size"])
    return None


def build_view(cfg, devices):
    rows = []
    for ref in cfg.get("models", []):
        size = hub_model_bytes(ref, cfg.get("store"), devices)
        per = {}
        for host, h in cfg.get("hosts", {}).items():
            d = _device_for(host, devices)
            vram_mb = float(h["vram_gb"]) * 1024 if h.get("vram_gb") else (vf.largest_vram_mb(d.get("gpus")) if d else None)
            fit = vf.fit_class(size, vram_mb, _ram_mb(d)) if size and vram_mb else "unknown"
            if d is None:
                has = "not-reported"
            elif d.get("model_inventory_status") not in ("verified", "reported") and not d.get("models"):
                has = "not-reported"
            else:
                has = "present" if any(_norm(m.get("name")) == _norm(ref) for m in d.get("models") or []) else "missing"
            per[host] = {"has": has, "fit": fit, "fit_label": "RAM offload" if fit == "offload" else fit,
                         "can_install": bool(h.get("has_path")) and has != "present" and fit != "no"}
        rows.append({"model": ref, "size_gb": round(size / 1e9, 2) if size else None, "hosts": per})
    return {"enabled": enabled(), "hosts": sorted(cfg.get("hosts", {})), "models": rows}


def requests_path(events_db: str) -> str:
    return os.environ.get("FLEET_HUB_REQUESTS_FILE") or os.path.join(os.path.dirname(os.path.abspath(events_db)), "hub-install-requests.json")


def validate_request(cfg, model, host):
    """None when fine, else an error string. The model must be on hub.yaml's list and the host must be one of its hosts."""
    if not isinstance(model, str) or not isinstance(host, str):
        return "model and host are required"
    try:
        _mh().parse_ref(model)
    except ValueError as e:
        return str(e)
    if model not in cfg.get("models", []):
        return "model is not on the hub list"
    h = cfg.get("hosts", {}).get(host)
    if h is None:
        return "unknown host"
    if not h.get("has_path"):
        return "host has no models path in hub.yaml"
    return None


def register(app, events, devices_fn, config_path_fn=lambda: None):
    """Mount the two routes. `events` has .log(kind, **fields) and .db_path; devices_fn is async and returns the /gpu/devices dict."""
    from fastapi import Request
    from fastapi.responses import JSONResponse

    def admin_ok(req: Request):
        import fleet_node
        client = req.client.host if req.client else ""
        if not fleet_node.admin_network_ok(client, req.headers):
            return False, "admin action not reachable from this network path", 403
        fst = getattr(app.state, "fleet", None) or fleet_node.FleetState()
        if not fst.check_admin(req.headers.get("x-fleet-admin", "")):
            return False, "bad admin token", 401
        return True, "", 200

    @app.get("/gpu/hub/models")
    async def hub_models():
        cfg = load_hub_view(config_path_fn())
        if not cfg:
            return {"enabled": enabled(), "configured": False, "hosts": [], "models": []}
        try:
            devs = (await devices_fn()).get("devices", [])
        except Exception:  # noqa: BLE001
            devs = []
        return {**build_view(cfg, devs), "configured": True}

    @app.post("/gpu/hub/install")
    async def hub_install(request: Request):
        if not enabled():
            return JSONResponse({"ok": False, "error": "hub control is disabled (set FLEET_HUB_CONTROL=1)"}, status_code=403)
        ok, msg, code = admin_ok(request)
        if not ok:
            return JSONResponse({"ok": False, "error": msg}, status_code=code)
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            body = None
        body = body if isinstance(body, dict) else {}
        cfg = load_hub_view(config_path_fn())
        if not cfg:
            return JSONResponse({"ok": False, "error": "hub.yaml not configured (FLEET_HUB_CONFIG)"}, status_code=503)
        model, host = body.get("model"), body.get("host")
        bad = validate_request(cfg, model, host)
        if bad:
            return JSONResponse({"ok": False, "error": bad}, status_code=400)
        req, created = _mh().queue_request(requests_path(events.db_path), model, host, by="admin-api")
        if created:
            events.log("hub", model=model, chosen_upstream=host, status=202, why=f"install requested on {host} (queued {req['id']})")
        return JSONResponse({"ok": True, "queued": created, "request": req}, status_code=202)
