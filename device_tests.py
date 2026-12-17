"""Device inventory and strictly pinned dashboard diagnostics."""
import asyncio
import json
import math
import os
import re
import time
from urllib.parse import urlsplit
from datetime import datetime, timezone

import httpx
import client_errors
import fleet_vramfit as vramfit
from gpu_monitor import SERVER_INVENTORY_MAX_AGE_S
from fleet_diagnostic import result, timeout_s, error_code


def _last_job_view(j):
    """The PC's last finished job from the controller's per-PC activity (speed only; no prompt, client or request id)."""
    if not isinstance(j, dict):
        return None
    def num(v):
        return v if isinstance(v, (int, float)) and not isinstance(v, bool) and v == v and abs(v) != float("inf") else None
    model = j.get("model")
    return {"model": model[:80] if isinstance(model, str) else None, "outcome": j.get("outcome") if isinstance(j.get("outcome"), str) else None,
            "tokens_per_s": num(j.get("tokens_per_s")), "eval_count": num(j.get("eval_count")), "finished_at": num(j.get("finished_at"))}


def iso(value):
    if isinstance(value, str):
        return value
    try:
        return datetime.fromtimestamp(value, timezone.utc).isoformat() if value else None
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def models(rows):
    return [{"name": m.get("name"), "digest": m.get("digest"), "size": m.get("size")}
            if isinstance(m, dict) else {"name": m, "digest": None, "size": None} for m in rows or []]


def loaded_rows(value):
    """The controller's /api/ps view of a PC: [{name, size_vram, expires_at}] (max 20), or None when it sent none."""
    if not isinstance(value, list):
        return None
    out = []
    for m in value:
        if not isinstance(m, dict) or not isinstance(m.get("name"), str) or not m["name"]:
            continue
        sv, exp = m.get("size_vram"), m.get("expires_at")
        out.append({"name": m["name"][:60],
                    "size_vram": sv if isinstance(sv, (int, float)) and not isinstance(sv, bool) and sv >= 0 else None,
                    "expires_at": exp[:40] if isinstance(exp, str) else None})
        if len(out) >= 20:
            break
    return out


def finite_nonnegative(value):
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    try:
        value = float(value)
    except (ValueError, OverflowError):
        return None
    return value if math.isfinite(value) and value >= 0 else None


def pc_inventory_age(p, now=None):
    age = finite_nonnegative(p.get("model_inventory_age_s"))
    received = finite_nonnegative(p.get("_model_inventory_received_monotonic"))
    current = finite_nonnegative(time.monotonic() if now is None else now)
    if age is None or received is None or current is None or received > current:
        return None
    return finite_nonnegative(age + (current - received))


def server_inventory_status(p, online=None, now=None):
    """Home servers: 'verified' only for a valid list collected recently; else offline/unavailable/stale/unverified/not_collected."""
    if online is False or p.get("online") is False:
        return "offline"
    rows = p.get("model_inventory", p.get("models"))
    reported = p.get("model_inventory_status")
    if rows is None:
        return reported if reported in ("unavailable", "stale", "offline") else "not_collected"
    if "model_inventory_status" not in p and "model_inventory_source" not in p:
        # Built outside FleetMonitor (tools/tests) with no provenance keys at all.
        # Every real source stamps them, so this is a pass-through, not a claim.
        return "verified"
    if not isinstance(rows, list) or any(not isinstance(m, dict) or not isinstance(m.get("name"), str) or not m["name"].strip() for m in rows):
        return "unverified"
    at = finite_nonnegative(p.get("model_inventory_at"))
    if at is None or reported != "verified" or not p.get("model_inventory_source"):
        return "unverified"
    return "stale" if (time.time() if now is None else now) - at > SERVER_INVENTORY_MAX_AGE_S else "verified"


LEGACY_LABEL = {"controller_legacy": "Reported by controller, not verified by agent",
                "controller_aggregate": "Controller-level list, not verified per PC"}


def accept_legacy_inventory():
    return os.environ.get("FLEET_ACCEPT_LEGACY_CONTROLLER_INVENTORY", "1") != "0"


PROVENANCE_KEYS = ("model_inventory_routing", "model_inventory_source", "model_inventory_status", "model_inventory_at")


def is_legacy_row(p):
    """A PC row from a controller that predates inventory provenance: it carries none of
    the provenance keys. A row with any of them is judged by the strict rules (fail closed)."""
    return all(p.get(k) is None for k in PROVENANCE_KEYS)


def legacy_inventory(p):
    """(rows, source) a pre-provenance controller reported for this PC, or (None, None).

    Only for rows with no provenance at all (an old controller): a new controller
    always sends model_inventory_routing, and an agent's own_ollama list always wins."""
    if not accept_legacy_inventory() or not is_legacy_row(p):
        return None, None
    per_pc = [p.get(key) for key in ("model_inventory", "models") if isinstance(p.get(key), list)]
    if per_pc:
        rows = next((r for r in per_pc if r), [])
        return (rows, "controller_legacy") if rows else (None, None)
    if isinstance(p.get("_controller_models"), list) and p["_controller_models"]:
        return p["_controller_models"], "controller_aggregate"
    return None, None


def pc_inventory_status(p, online=True, now=None):
    """verified (own Ollama, fresh) | reported (old controller list, never verified) | offline/stale/unavailable/unverified."""
    if online is not True:
        return "offline"
    if p.get("model_inventory_source") != "own_ollama":
        return "reported" if legacy_inventory(p)[0] else "unverified"
    if p.get("model_inventory_status") != "verified":
        return p["model_inventory_status"] if p.get("model_inventory_status") in ("unavailable", "stale", "offline") else "unverified"
    age = pc_inventory_age(p, now)
    if age is None:
        return "unverified"
    if age >= 40:
        return "stale"
    rows = p.get("model_inventory", p.get("models"))
    if not isinstance(rows, list) or any(not isinstance(m, dict) or not isinstance(m.get("name"), str) or not m["name"].strip() for m in rows):
        return "unverified"
    return "verified"


def server_inventory_error(d, now=None):
    """Why a home server's model list cannot be tested against, or None when verified and fresh."""
    status = d.get("model_inventory_status")
    at = finite_nonnegative(d.get("model_inventory_at"))
    if (d.get("states") or {}).get("heartbeat_online") is False:
        status = "offline"
    elif status == "verified" and at is not None and (time.time() if now is None else now) - at > SERVER_INVENTORY_MAX_AGE_S:
        status = "stale"
    if status == "verified":
        return None
    status = status or "not_collected"
    return {"code": "model_inventory_" + status, "message": "Selected server model inventory is " + status + "; wait for its own Ollama inventory"}


def pc_inventory_error(d):
    if d.get("kind") == "server":
        return server_inventory_error(d)
    if d.get("kind") != "pc" and not d.get("controller"):
        return None
    status = pc_inventory_status(d, (d.get("states") or {}).get("heartbeat_online"))
    if status == "reported" and d.get("models"):
        return None  # a real test request is itself the verification
    if status != "verified":
        return {"code": "model_inventory_" + status, "message": "Selected PC model inventory is " + status + "; refresh its own Ollama inventory"}
    return None


def physical_host(p, controller=None):
    if controller:
        return "site:" + controller['id'] + ":" + str(p.get('machine') or p.get('node_id') or 'unknown')
    # Ports/fronts never establish physical independence.
    return "home:" + str(p.get('machine') or urlsplit(p.get('url') or '').hostname or 'unknown')


def inventory(hosts, nodes, sessions):
    devices, controllers = [], []
    # Union aliases by shared URL host or declared machine. A different port is
    # never evidence of an independent machine.
    parents = {}
    def root(key):
        parents.setdefault(key, key)
        if parents[key] != key:
            parents[key] = root(parents[key])
        return parents[key]
    for h in hosts:
        address = urlsplit(h.get('url') or '').hostname
        if address and h.get('machine'):
            a, b = root('home:' + address), root('machine:' + str(h['machine']))
            parents[max(a, b)] = min(a, b)


    def row(p, identity, controller=None, kind="server"):
        gs = p.get("gpus") or []
        if not gs and p.get("gpu"):
            gs = [{"index": None, "name": p["gpu"],
                   "memory_total_mb": p["vram_gb"] * 1024 if p.get("vram_gb") is not None else None}]
        gz = p.get("gizmo") or {}
        limit_bytes, limit_why = vramfit.max_model_bytes(vramfit.largest_vram_mb(
            [{"memory_total_mb": g.get("memory_total_mb")} for g in gs if isinstance(g, dict)]), pc=kind == "pc")
        inventory_status = pc_inventory_status(p, p.get("online")) if kind == "pc" else \
            server_inventory_status(p) if kind == "server" else None
        offline = kind in ("pc", "server") and p.get("online") is False
        inventory_at = finite_nonnegative(p.get("model_inventory_at"))
        if inventory_at is not None and iso(inventory_at) is None:
            inventory_at = None
        inventory_rows = p.get("model_inventory", p.get("models"))
        inventory_source = p.get("model_inventory_source")
        if kind == "pc" and inventory_status == "reported":
            inventory_rows, inventory_source = legacy_inventory(p)
        elif (kind == "pc" and inventory_status in ("stale", "offline") and p.get("pc_models_source")
              and isinstance(p.get("model_inventory"), list)):
            inventory_rows = p["model_inventory"]  # the PC's last own list, shown with its age; never routed while stale
        elif kind in ("pc", "server") and inventory_status != "verified":
            inventory_rows = []
        llama = p.get("backend") == "llama_server"   # CPU/RAM server: no GPU board, its health is the poll
        return {"id": identity, "name": p.get("name"), "kind": kind, "controller": controller,
                **({"backend": "llama_server"} if llama else {}),
                "site": controller["name"] if controller else "home", "host_label": p.get("name"), "machine_id": physical_host(p, controller),
                "model_limit_bytes": limit_bytes, "model_limit_reason": limit_why,
                "last_error": p.get("last_error"), "tokens_per_s": p.get("tokens_per_s"),
                "last_job": _last_job_view(p.get("pc_last_job")) if kind == "pc" else None,
                "inflight": p.get("inflight"), "cpu_pct": p.get("cpu_pct"),
                "loaded_models": loaded_rows(p.get("loaded")) if kind in ("pc", "server") else None,
                "loaded_models_at": finite_nonnegative(p.get("loaded_at")) if kind in ("pc", "server") else None,
                "ram_used_mb": p.get("ram_used_mb"), "ram_total_mb": p.get("ram_total_mb"),
                "models_collected": inventory_status == "verified" if kind in ("pc", "server") else inventory_rows is not None,
                "model_inventory_source": inventory_source, "model_inventory_status": inventory_status,
                "model_inventory_label": LEGACY_LABEL.get(inventory_source) if inventory_status == "reported" else None,
                "model_inventory_at": inventory_at, "model_inventory_age_s": pc_inventory_age(p) if kind == "pc" else (
                    round(time.time() - inventory_at, 1) if kind == "server" and inventory_at is not None else None),
                "model_inventory_error": p.get("model_inventory_error"),
                "pc_models_source": p.get("pc_models_source") if kind == "pc" else None,
                "pc_models_stored": bool(p.get("pc_models_stored")) if kind == "pc" else None,
                "_model_inventory_received_monotonic": time.monotonic(),
                "gpus": [{"index": g.get("index"), "name": g.get("name"),
                          "vram_total_mb": g.get("memory_total_mb"), "vram_used_mb": g.get("memory_used_mb"),
                          "driver": g.get("driver"), "gpu_temp_c": g.get("temperature_c"),
                          "gpu_util_pct": g.get("utilization_pct"), "outcomes": g.get("outcomes")} for g in gs], "models": models(inventory_rows),
                "states": {"gizmo_available": gz.get("connected") if gz.get("known") else None,
                           "installer_ok": p.get("installer_ok"), "heartbeat_online": p.get("online"),
                           "inference_ready": (p.get("ollama_ok") if p.get("ollama_ok") is False else None) if offline else (p.get("online") if llama else p.get("ollama_ok")),
                           "user_active": p.get("user_active", p.get("customer_active", p.get("yielded")))},
                "last_seen": {"heartbeat": iso(p.get("heartbeat_at") or (time.time() - p["last_seen_s_ago"] if isinstance(p.get("last_seen_s_ago"), (int, float)) else None)), "inventory": iso(p.get("model_inventory_at") if kind in ("pc", "server") else p.get("inventory_at")),
                              "gizmo": iso(p.get("gizmo_at"))}, "status_text": p.get("status") or p.get("yield_reason") or "not collected"}

    for h in hosts:
        if ".tunnel.fleet" in (h.get("url") or ""):
            continue
        device = row(h, h.get("device_id") or "server:" + h["name"])
        address = urlsplit(h.get('url') or '').hostname
        device['machine_id'] = root('home:' + address) if address else root('machine:' + str(h['machine'])) if h.get('machine') else 'home:unknown'
        devices.append(device)
    for s in nodes.get("sites", []):
        name = s["name"]
        session = sessions.get(name)
        frame = getattr(session, "state", {}) or {}
        ctrl = {"id": name, "name": name}
        controllers.append({**ctrl, "site": name, "online": s.get("online"),
                            "supports_device_targeting": frame.get("supports_device_targeting") is True})
        device = row(s, "controller:" + name, None, "controller")
        device["site"] = name
        device["gpus"], device["models"] = [], []
        devices.append(device)
        aggregate = frame.get("models")
        aggregate = list(aggregate.values()) if isinstance(aggregate, dict) else aggregate
        for p in frame.get("nodes", s.get("pcs", [])):
            identity = p.get("node_id") or p.get("name")
            if identity:
                p = {**p, "_controller_models": aggregate if isinstance(aggregate, list) else None,
                     "_model_inventory_received_monotonic": getattr(session, "state_received_monotonic", None) if session else time.monotonic()}
                if s.get("online") is not True or not (sessions.get(name) or s.get("tunnel") is True):
                    p = {**p, "online": False}
                devices.append(row(p, identity, ctrl, "pc"))
    for device in devices:
        device["models"] = [m for m in device["models"] if not client_errors.is_cloud(m.get("name"))]
    return {"devices": devices, "controllers": controllers}


_DIAG_HEADERS = {"x-fleet-hop": "1", "x-fleet-diagnostic": "1"}
_KIND_CACHE: dict = {}


async def _model_kind(client, base, model):
    """'embedding' | 'other' (no completion capability, e.g. a 'decision' model) | 'chat' (default, also when unknown)."""
    key = (base, model)
    if key in _KIND_CACHE:
        return _KIND_CACHE[key]
    kind = "chat"
    try:
        r = await client.post(base + "/api/show", headers=_DIAG_HEADERS, json={"model": model}, timeout=10, follow_redirects=False)
        caps = r.json().get("capabilities") if r.status_code < 400 else None
        if isinstance(caps, list) and caps:
            kind = "chat" if "completion" in caps else ("embedding" if "embedding" in caps else "other")
            _KIND_CACHE[key] = kind
    except Exception:
        pass
    return kind


async def run(body, data, hosts, client, upstream, staging=False, *, local_resps=None, yield_status=None):
    out = result(body)
    start = time.monotonic()
    route = [""]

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
            return fail("tunnel_error", "site PCs are only reachable through the production instance's tunnel")
        if d["states"]["heartbeat_online"] is False:
            return fail("device_offline", "Device heartbeat is offline")
        out["user_active"] = d["states"].get("user_active")
        if body.get("manual") is not True and out["user_active"]:
            return fail("reserved_for_user", "Device is reserved for its user")
        if client_errors.is_cloud(body.get("model")):
            # Ollama Cloud stubs run on ollama.com, not on this GPU: a device test of them measures nothing
            # (and on a host that is not signed in to ollama.com every one fails with 401).
            fail("not_applicable", "Cloud model: runs on ollama.com, not on this device's GPU")
            out["status"] = "skipped"
            return out
        if d.get("kind") == "controller":
            return fail("device_unknown", "Controllers are not testable devices")
        inventory_error = pc_inventory_error(d)
        if inventory_error:
            return fail(inventory_error["code"], inventory_error["message"])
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
        route[0] = h["url"].rstrip("/")
        payload = {**body, "controller": cid, "timeout_s": timeout_s(body.get("timeout_s"))}
        if not cid:
            manual = body.get("manual") is True
            transport = h.get("diagnostic_transport", "fleet")
            if transport not in ("fleet", "ollama"):
                return fail("diagnostic_configuration", "Unknown registered diagnostic transport")
            if transport == "ollama" and not manual:
                return fail("manual_required", "Plain Ollama diagnostics require an explicit manual test")
            path = "/api/generate" if transport == "ollama" else "/gpu/diagnostic/generate"
            headers = {} if transport == "ollama" else {"x-fleet-diagnostic-token": os.environ.get("FLEET_DIAGNOSTIC_TOKEN", "")}
            def yielded():
                return not manual and h.get("is_self") and yield_status and yield_status().get("yielded")
            if yielded():
                return fail("reserved_for_user", "Device is reserved for its user")
            out["actual"].update(device=d["id"], host=h["name"], confirmed=False,
                                 confirmation="registered-endpoint")
            out["digest"] = None
            try:
                tags = await client.get(route[0] + "/api/tags", timeout=5, follow_redirects=False)
                out["digest"] = next((m.get("digest") for m in tags.json().get("models", []) if m.get("name") == body["model"]), None)
            except Exception:
                pass
            async def not_a_text_model():
                """Only after the selected endpoint answered 400: an embedding or 'decision' model cannot take a prompt.
                Asks the same endpoint for the model's capabilities; returns a finished result or None (real error)."""
                kind = await _model_kind(client, route[0], body["model"])
                if kind == "embedding":
                    t_e = time.monotonic()
                    er = await client.post(route[0] + "/api/embed", headers=_DIAG_HEADERS, json={"model": body["model"], "input": "hello fleet"},
                                           timeout=payload["timeout_s"], follow_redirects=False)
                    vec = ((er.json().get("embeddings") or [[]])[0]) if er.status_code < 400 else []
                    if not vec:
                        return fail("diagnostic_http_error", "Embedding endpoint returned HTTP " + str(er.status_code) + " and no vector")
                    out["actual"]["model"] = body["model"]
                    out["ttft_ms"] = round((time.monotonic() - t_e) * 1000, 1)
                    out.update(ok=True, response=f"embedding vector length {len(vec)}", eval_count=None, prompt_eval_count=None)
                    return out
                if kind == "other":
                    return fail("not_applicable", "Model does not generate text (no completion capability); nothing to test with a prompt")
                return None
            j = {}
            async with client.stream("POST", route[0] + path, headers=headers, json={
                    "manual": body.get("manual") is True, "model": body["model"], "prompt": str(body.get("prompt") or "Reply with OK")[:32000],
                    "stream": True, "options": {"num_predict": 128}}, timeout=payload["timeout_s"], follow_redirects=False) as r:
                if 300 <= r.status_code < 400:
                    return fail("diagnostic_redirect", "Selected diagnostic endpoint returned a redirect; no alternate endpoint was contacted")
                if r.status_code == 400:
                    special = await not_a_text_model()
                    if special is not None:
                        return special
                if r.status_code >= 400:
                    if r.status_code in (401, 403):
                        return fail("diagnostic_unauthorized", "Selected diagnostic endpoint rejected authentication (HTTP " + str(r.status_code) + ")")
                    raw = bytearray()
                    async for chunk in r.aiter_bytes():
                        raw.extend(chunk[:4097 - len(raw)])
                        if len(raw) > 4096:
                            break
                    try:
                        error = json.loads(raw).get("error", "") if len(raw) <= 4096 else ""
                    except (ValueError, AttributeError):
                        error = ""
                    code = error_code(error)
                    if r.status_code in (404, 405) and code != "model_unavailable":
                        return fail("diagnostic_endpoint_missing", "Registered endpoint does not implement " + path)
                    if code == "insufficient_memory":
                        return fail(code, "Selected backend reported insufficient memory")
                    if code == "model_unavailable":
                        return fail(code, "Selected backend reported the model unavailable")
                    return fail("diagnostic_http_error", "Selected diagnostic endpoint returned HTTP " + str(r.status_code))
                if not manual and h.get("is_self") and local_resps is not None:
                    local_resps.add(r)
                try:
                    if yielded():
                        return fail("reserved_for_user", "Device is reserved for its user")
                    async for line in r.aiter_lines():
                        if yielded():
                            return fail("reserved_for_user", "Device is reserved for its user")
                        if not line.strip():
                            continue
                        try:
                            part = json.loads(line)
                        except ValueError:
                            return fail("invalid_response", "Selected endpoint returned invalid JSON in its inference stream")
                        if not isinstance(part, dict):
                            return fail("invalid_response", "Selected endpoint returned a non-object inference record")
                        if (part.get("response") or part.get("thinking")) and out["ttft_ms"] is None:
                            out["ttft_ms"] = round((time.monotonic() - start) * 1000, 1)
                        text = j.get("response", "") + part.get("response", "")
                        j.update(part)
                        j["response"] = text
                        if part.get("done") is True or part.get("error"):
                            break
                    if yielded():
                        return fail("reserved_for_user", "Device is reserved for its user")
                finally:
                    if local_resps is not None:
                        local_resps.discard(r)
            out["actual"]["model"] = j.get("model")
            out["actual"]["digest"] = j.get("digest")
            if r.status_code >= 400 or j.get("error"):
                code = error_code(j.get("error"), r.status_code)
                return fail(code, {"insufficient_memory": "Selected backend reported insufficient memory", "model_unavailable": "Selected backend reported the model unavailable"}.get(code, "Selected backend reported an inference error"))
            if j.get("done") is not True:
                return fail("incomplete_stream", "Inference stream ended before done: true")
            if j.get("model") != body.get("model"):
                return fail("model_mismatch", "Executed model is missing or differs from selection")
            out.update(ok=True, response=j.get("response"), eval_count=j.get("eval_count"), prompt_eval_count=j.get("prompt_eval_count"))
            if j.get("eval_duration") and j.get("eval_count") is not None:
                out["tokens_per_s"] = j["eval_count"] * 1e9 / j["eval_duration"]
            return out
        r = await client.post(h["url"].rstrip("/") + "/gpu/test", json=payload, timeout=payload["timeout_s"])
        j = r.json()
        if not isinstance(j, dict):
            return fail("invalid_response", "Controller returned a non-object diagnostic response")
        if not isinstance(j.get("actual"), dict):
            return fail("targeting_unsupported", "Endpoint did not return an answering device identity")
        out["actual"].update({k: j["actual"].get(k) for k in out["actual"]})
        if out["actual"].get("confirmation") not in ("worker-reported", "registered-endpoint", "none"):
            out["actual"]["confirmation"] = "none"
        out["actual"]["confirmed"] = (out["actual"].get("confirmed") is True and
                                      out["actual"].get("confirmation") == "worker-reported")
        if out["actual"].get("device") not in (None, d["id"]):
            return fail("device_mismatch", "Answering worker differs from selected device")
        if out["actual"].get("controller") not in (None, cid) and cid:
            return fail("device_mismatch", "Answering controller differs from selected controller")
        if j.get("error") is not None or r.status_code >= 400:
            raw = j.get("error")
            message = raw.get("message") if isinstance(raw, dict) else raw
            if not isinstance(message, str) or not message.strip():
                message = "Controller rejected the selected-device test"
            code = raw.get("code") if isinstance(raw, dict) else None
            if not isinstance(code, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", code):
                code = "device_busy" if "device busy" in message.lower() else error_code(message, r.status_code)
            message = re.sub(r"(?i)(bearer\s+|(?:token|password|secret|api[_-]?key)\s*[=:]\s*)[^\s,;]+", r"\1[REDACTED]", message)
            return fail(code, message[:2000])
        if not ((out["actual"].get("confirmed") is True and out["actual"].get("confirmation") == "worker-reported" and out["actual"].get("device") == d["id"]) or
                (not cid and out["actual"].get("confirmation") == "registered-endpoint" and out["actual"].get("device") == d["id"])):
            return fail("targeting_unsupported", "Answering device was not confirmed")
        if out["actual"].get("model") != body.get("model"):
            return fail("model_mismatch", "Executed model is missing or differs from selection")
        out.update({k: j.get(k) for k in ("model", "digest", "response", "eval_count", "prompt_eval_count", "tokens_per_s", "ttft_ms")})
        out["ok"] = j.get("ok") is True and r.status_code < 400
        if not out["ok"]:
            return fail("controller_unreachable", "Device returned an unsuccessful response")
        return out

    try:
        await asyncio.wait_for(execute(), timeout_s(body.get("timeout_s")))
    except (asyncio.TimeoutError, httpx.TimeoutException):
        fail("timeout", "Device test timed out")
    except Exception as exc:
        endpoint = urlsplit(route[0])
        address = str(endpoint.hostname or "unknown") + (":" + str(endpoint.port) if endpoint.port else "")
        message = str(exc).replace(route[0], address) if route[0] else str(exc)
        message = re.sub(r"(https?://)[^/@\s]+@", r"\1", message)
        fail("tunnel_error" if out["selected"]["controller"] else "controller_unreachable", f"{address}: {type(exc).__name__}: {message}")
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


def presets():
    notes = '\n'.join(
        f'Warehouse journal {i:02d}: Team {"North" if i % 2 else "South"} inspected bay {i % 9 + 1}. '
        f'They received {20 + i} sealed cartons, checked labels against the manifest, and moved '
        f'{3 + i % 7} cartons to dispatch. The supervisor recorded code AX-{1000 + i} '
        'and asked the next shift to verify the remaining stock before closing the ledger.'
        for i in range(1, 33))
    return [{"id": id_, "label": label, "prompt": prompt} for id_, label, prompt in [
        ('ping', 'Quick ping', 'Reply with OK'),
        ('qa_en', 'English Q&A', 'Why does ice float on water? Answer in two short sentences.'),
        ('arabic', 'Arabic', 'لماذا تتغير فصول السنة؟ أجب بالعربية في جملتين قصيرتين.'),
        ('code', 'Code', 'Write a Python function that returns the unique items in a list in their original order.'),
        ('math', 'Math', 'A store has 48 boxes with 12 pencils each. It sells 175 pencils. How many remain? Show the calculation and check your answer.'),
        ('json', 'JSON', 'Return only JSON describing two planets, with keys name and moons; use Earth (1) and Mars (2).'),
        ('tool_call', 'Tool call', 'Function: get_weather(city: string, unit: "celsius" | "fahrenheit"). The user asks for Cairo weather in Celsius. Return the appropriate call as JSON with name and arguments. Do not execute it.'),
        ('long_context', 'Long context', notes + '\nQuestion: In journal 17, which team inspected which bay, how many cartons arrived, and what code was recorded?')]]


def prompt_body(body):
    out = dict(body)
    if 'prompt' not in out:
        pid = out.get('preset', 'ping')
        preset = next((p for p in presets() if p['id'] == pid), None)
        if preset is None:
            raise ValueError('Unknown preset')
        out['prompt'] = preset['prompt']
    if not isinstance(out['prompt'], str) or len(out['prompt']) > 32000:
        raise ValueError('Prompt must be text of at most 32000 characters')
    return out


BATCH_TIMEOUT_S = 300


async def batch(body, data, execute, save_skipped=None):
    """Fixed worker pool, no fallback. Each execution uses the single-test logger."""
    if not isinstance(body.get('model'), str) or not body['model']:
        raise ValueError('model required')
    ids = body.get('devices', [d['id'] for d in data['devices']])
    if not isinstance(ids, list) or not all(isinstance(x, str) for x in ids):
        raise ValueError('devices must be stable ids')
    controllers = {d['id'] for d in data['devices'] if d.get('kind') == 'controller'}
    ids = [id_ for id_ in dict.fromkeys(ids) if id_ not in controllers]
    chosen = body.get('presets', [body.get('preset', 'ping')]) if 'prompt' not in body else ['custom']
    if not isinstance(chosen, list) or not chosen or len(chosen) > 16:
        raise ValueError('presets must contain 1–16 ids')
    prompts = [prompt_body({**body, 'preset': pid}) for pid in chosen]
    try:
        concurrency = max(1, min(4, int(body.get('concurrency', 4))))
    except (ValueError, TypeError, OverflowError):
        raise ValueError('Invalid concurrency')
    jobs = [(id_, pid, p) for id_ in ids for pid, p in zip(chosen, prompts)]
    if len(jobs) > 512:
        raise ValueError('Batch limited to 512 rows')
    body = {**body, "batch_id": body.get("batch_id") or __import__("uuid").uuid4().hex}
    prompts = [{**p, "batch_id": body["batch_id"]} for p in prompts]
    jobs = [(id_, pid, p) for id_ in ids for pid, p in zip(chosen, prompts)]
    started = iso(time.time())
    rows = [None] * len(jobs)
    queues = {}
    for i, job in enumerate(jobs):
        d = next((d for d in data['devices'] if d['id'] == job[0]), {})
        queues.setdefault(d.get('machine_id', 'unknown'), []).append((i, job))
    started_jobs = set()
    slots = asyncio.Semaphore(concurrency)
    async def worker(queue):
        for i, (id_, pid, p) in queue:
            d = next((d for d in data['devices'] if d['id'] == id_), {})
            p = {**p, 'device': id_, 'controller': (d.get('controller') or {}).get('id'), 'gpu': d.get('gpus')}
            async with slots:
                inventory_error = pc_inventory_error(d)
                if inventory_error or (d and not any(m['name'] == body['model'] for m in d.get('models', []))):
                    out = result(p)
                    out['error'] = inventory_error or {'code': 'model_not_installed', 'message': 'Model not installed on this device'}
                    if save_skipped:
                        save_skipped(p, out)
                else:
                    started_jobs.add(i)
                    out = await execute(p)
                rows[i] = {**out, 'device': id_, 'device_name': d.get('name'), 'gpu': d.get('gpus', []),
                           'preset': pid, 'status': 'ok' if out['ok'] else (out.get('error') or {}).get('code', 'controller_unreachable')}
    tasks = [asyncio.create_task(worker(queue)) for queue in queues.values()]
    try:
        await asyncio.wait_for(asyncio.gather(*tasks), BATCH_TIMEOUT_S)
    except asyncio.TimeoutError:
        for i, (id_, pid, p) in enumerate(jobs):
            if rows[i] is None:
                d = next((d for d in data['devices'] if d['id'] == id_), {})
                rows[i] = {**result({**p, 'device': id_}), 'device': id_, 'device_name': d.get('name'),
                           'gpu': d.get('gpus', []), 'preset': pid, 'status': 'timeout',
                           'error': {'code': 'timeout', 'message': 'Batch deadline exceeded'}}
                if save_skipped and i not in started_jobs:
                    save_skipped({**p, 'device': id_, 'gpu': d.get('gpus')}, rows[i])
    return {'batch_id': body['batch_id'], 'model': body['model'], 'started': started, 'finished': iso(time.time()), 'results': rows}
