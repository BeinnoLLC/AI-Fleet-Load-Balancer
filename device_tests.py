"""Device inventory and strictly pinned dashboard diagnostics."""
import asyncio
import json
import time
from datetime import datetime, timezone

import httpx
from fleet_diagnostic import result, timeout_s, error_code


def iso(value):
    if isinstance(value, str):
        return value
    return datetime.fromtimestamp(value, timezone.utc).isoformat() if value else None


def models(rows):
    return [{"name": m.get("name"), "digest": m.get("digest"), "size": m.get("size")}
            if isinstance(m, dict) else {"name": m, "digest": None, "size": None} for m in rows or []]


def inventory(hosts, nodes, sessions):
    devices, controllers = [], []

    def row(p, identity, controller=None, kind="server"):
        gs = p.get("gpus") or []
        if not gs and p.get("gpu"):
            gs = [{"index": None, "name": p["gpu"],
                   "memory_total_mb": p["vram_gb"] * 1024 if p.get("vram_gb") is not None else None}]
        gz = p.get("gizmo") or {}
        return {"id": identity, "name": p.get("name"), "kind": kind, "controller": controller,
                "site": controller["name"] if controller else "home", "host_label": p.get("name"),
                "inflight": p.get("inflight"),
                "gpus": [{"index": g.get("index"), "name": g.get("name"),
                          "vram_total_mb": g.get("memory_total_mb"), "vram_used_mb": g.get("memory_used_mb"),
                          "driver": g.get("driver"), "gpu_temp_c": g.get("temperature_c"),
                          "gpu_util_pct": g.get("utilization_pct")} for g in gs], "models": models(p.get("model_inventory", p.get("models"))),
                "states": {"gizmo_available": gz.get("connected") if gz.get("known") else None,
                           "installer_ok": p.get("installer_ok"), "heartbeat_online": p.get("online"),
                           "inference_ready": p.get("ollama_ok"),
                           "user_active": p.get("user_active", p.get("customer_active"))},
                "last_seen": {"heartbeat": iso(p.get("heartbeat_at")), "inventory": iso(p.get("inventory_at")),
                              "gizmo": iso(p.get("gizmo_at"))}, "status_text": p.get("status") or p.get("yield_reason") or "not collected"}

    for h in hosts:
        if ".tunnel.fleet" in (h.get("url") or ""):
            continue
        devices.append(row(h, h.get("device_id") or "server:" + h["name"]))
    for s in nodes.get("sites", []):
        name = s["name"]
        frame = getattr(sessions.get(name), "state", {}) or {}
        ctrl = {"id": name, "name": name}
        controllers.append({**ctrl, "site": name, "online": s.get("online"),
                            "supports_device_targeting": frame.get("supports_device_targeting") is True})
        device = row(s, "controller:" + name, None, "controller")
        device["site"] = name
        device["gpus"], device["models"] = [], []
        devices.append(device)
        for p in frame.get("nodes", s.get("pcs", [])):
            identity = p.get("node_id") or p.get("name")
            if identity:
                devices.append(row(p, identity, ctrl, "pc"))
    return {"devices": devices, "controllers": controllers}


async def run(body, data, hosts, client, upstream, staging=False):
    out = result(body)
    start = time.monotonic()

    def fail(code, message):
        out["error"] = {"code": code, "message": message}
        return out

    async def execute():
        matches = [d for d in data["devices"] if d["id"] == body.get("device") and
                   (not body.get("controller") or (d.get("controller") or {}).get("id") == body["controller"])]
        if len(matches) != 1:
            return fail("device_unknown", "Select one known device and its controller")
        d = matches[0]
        cid = (d.get("controller") or {}).get("id")
        out["selected"]["controller"] = cid
        if cid and staging:
            return fail("tunnel_error", "Staging has no controller tunnel session")
        if d["states"]["heartbeat_online"] is False:
            return fail("device_offline", "Device heartbeat is offline")
        if d["states"]["user_active"] is True and body.get("manual") is not True:
            return fail("reserved_for_user", "this host is reserved for its user's GPU use")
        model = next((m for m in d["models"] if m["name"] == body.get("model")), None)
        if model is None:
            return fail("model_unavailable", "Model is not installed on this device")
        out["digest"] = model.get("digest")
        if cid:
            c = next((c for c in data["controllers"] if c["id"] == cid), {})
            if not c.get("supports_device_targeting"):
                return fail("targeting_unsupported", "Controller does not advertise device targeting")
            h = next((h for h in hosts if h.get("name") == cid and ".tunnel.fleet" in (h.get("url") or "")), None)
        else:
            h = next((h for h in hosts if (h.get("device_id") or "server:" + h["name"]) == d["id"]), None)
        if not h:
            return fail("controller_unreachable", "No registered route to this device")
        if h.get("yielded") is True and body.get("manual") is not True and not cid:
            return fail("reserved_for_user", "this host is reserved for its user's GPU use")
        payload = {**body, "controller": cid, "timeout_s": timeout_s(body.get("timeout_s"))}
        if not cid and h.get("is_self") and not staging:
            r = await client.post(upstream + "/api/generate", json={"model": body["model"], "prompt": str(body.get("prompt") or "Reply with exactly: OK")[:2000],
                                                                    "stream": False, "options": {"num_predict": 128}}, timeout=payload["timeout_s"])
            j = r.json()
            out["actual"].update(device=d["id"], host=h["name"], confirmed=True)
            if r.status_code >= 400 or j.get("error"):
                return fail(error_code(j.get("error"), r.status_code), str(j.get("error") or "Backend error"))
            out.update(ok=True, response=j.get("response"), eval_count=j.get("eval_count"), prompt_eval_count=j.get("prompt_eval_count"))
            if j.get("eval_duration") and j.get("eval_count") is not None:
                out["tokens_per_s"] = j["eval_count"] * 1e9 / j["eval_duration"]
            return out
        r = await client.post(h["url"].rstrip("/") + "/gpu/test", json=payload, timeout=payload["timeout_s"])
        j = r.json()
        if not isinstance(j.get("actual"), dict):
            return fail("targeting_unsupported", "Endpoint did not return an answering device identity")
        out["actual"].update({k: j["actual"].get(k) for k in out["actual"]})
        out["actual"]["confirmed"] = out["actual"].get("confirmed") is True
        if out["actual"].get("device") not in (None, d["id"]):
            return fail("device_mismatch", "Answering worker differs from selected device")
        if out["actual"].get("controller") not in (None, cid) and cid:
            return fail("device_mismatch", "Answering controller differs from selected controller")
        if j.get("error"):
            out["error"] = j["error"]
            return out
        if out["actual"].get("confirmed") is not True or out["actual"].get("device") != d["id"]:
            return fail("targeting_unsupported", "Answering device was not confirmed")
        out.update({k: j.get(k) for k in ("model", "digest", "response", "eval_count", "prompt_eval_count", "tokens_per_s")})
        out["ok"] = j.get("ok") is True and r.status_code < 400
        if not out["ok"]:
            return fail("controller_unreachable", "Device returned an unsuccessful response")
        return out

    try:
        await asyncio.wait_for(execute(), timeout_s(body.get("timeout_s")))
    except (asyncio.TimeoutError, httpx.TimeoutException):
        fail("timeout", "Device test timed out")
    except Exception:
        fail("tunnel_error" if out["selected"]["controller"] else "controller_unreachable", "Device route failed")
    out["elapsed_ms"] = round((time.monotonic() - start) * 1000, 1)
    return out


def history(events, device, range_):
    seconds = {"1h": 3600, "6h": 21600, "24h": 86400, "7d": 604800}[range_]
    rows = []
    for e in events:
        try:
            trace = json.loads(e.get("why") or "{}")
            if trace.get("selected", {}).get("device") == device and e["ts"] >= time.time() - seconds:
                rows.append(e)
        except (ValueError, TypeError, AttributeError):
            pass
    units = {"requests": "count", "errors": "count", "success_rate": "%", "gpu_temp_c": "°C", "gpu_util_pct": "%", "vram_used_mb": "MB", "tokens_per_s": "tokens/s"}
    series = {k: {"unit": u, "collected": False, "points": []} for k, u in units.items()}
    for e in sorted(rows, key=lambda e: e["ts"]):
        trace = json.loads(e["why"])
        values = {"requests": 1, "errors": int(e.get("status") != 200),
                  "success_rate": 100 if e.get("status") == 200 else 0,
                  "tokens_per_s": trace.get("tokens_per_s")}
        for key, value in values.items():
            if value is not None:
                series[key]["collected"] = True
                series[key]["points"].append([iso(e["ts"]), value])
    return {"range": range_, "series": series}, rows
