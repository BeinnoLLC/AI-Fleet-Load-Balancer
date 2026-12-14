"""Per-PC model lists for the site controller's heartbeat (tunnel state frame nodes).

Each node entry gains the list of models that PC's OWN Ollama reports:
  agent_own_ollama  the PC agent's /site/sync carried its own /api/tags with provenance
                    (model_inventory_source "own_ollama", status "verified")
  pc_ollama_tags    the controller read GET /api/tags from the PC through its agent proxy
                    (X-Fleet-Token), for agents that predate provenance
Additive and backward compatible: the frame's top-level combined "models" list and every
existing node key are unchanged; nodes gain
  pc_models        [{"name", "size", "digest"}] (an empty list means the PC has no models)
  pc_models_at     epoch seconds when that list was read on the PC
  pc_models_source "agent_own_ollama" | "pc_ollama_tags"
  pc_models_count  len(pc_models)
A PC that never produced a list gets none of these keys, so the hub keeps its old fallback
for it. A failed read keeps the last list and its original time (the hub ages it out).

Drop-in for an existing controller (no wholesale replacement): copy this file next to
fleet_site.py and add three hooks:
  Site.sync(), right AFTER its "with self.lock:" block (never inside it; it takes site.lock):
                                                 fleet_site_pcmodels.note_sync(self, name, status)
  Site.state_frame(), the per-PC node dict:      ... | self._node_extra(n) | fleet_site_pcmodels.node_fields(self, n)
  startup, after site = fleet_site.Site():      fleet_site_pcmodels.start(site)
Env: FLEET_SITE_PC_MODELS_S (default 30) seconds between reads per PC; FLEET_SITE_PC_MODELS_TIMEOUT_S (4).
"""
from __future__ import annotations

import http.client
import json
import logging
import math
import os
import threading
import time

log = logging.getLogger("fleet_site_pcmodels")


def every_s() -> float:
    try:
        return max(5.0, float(os.environ.get("FLEET_SITE_PC_MODELS_S", "30")))
    except ValueError:
        return 30.0


def timeout_s() -> float:
    try:
        return max(0.5, float(os.environ.get("FLEET_SITE_PC_MODELS_TIMEOUT_S", "4")))
    except ValueError:
        return 4.0


def rows_of(models):
    """[{"name", "size", "digest"}] from an Ollama /api/tags "models" list, or None when malformed."""
    if not isinstance(models, list):
        return None
    out = []
    for m in models:
        name = m.get("name") or m.get("model") if isinstance(m, dict) else None
        if not isinstance(name, str) or not name.strip():
            return None
        out.append({"name": name.strip(), "size": m.get("size") if isinstance(m.get("size"), (int, float)) else None,
                    "digest": m.get("digest") if isinstance(m.get("digest"), str) else None})
    return out


def _finite(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x) and x >= 0


def note_sync(site, name: str, status: dict) -> None:
    """A provenance agent's own verified /api/tags list is this PC's list (no extra probe needed)."""
    if status.get("model_inventory_source") != "own_ollama" or status.get("model_inventory_status") != "verified":
        return
    rows, at = rows_of(status.get("models")), status.get("model_inventory_at")
    if rows is None or not _finite(at):
        return
    with site.lock:
        p = site.pcs.get(name)
        if p is not None:
            p.update(pc_models=rows, pc_models_at=min(float(at), time.time()), pc_models_source="agent_own_ollama",
                     pc_models_error=None)


def _token(site, name: str):
    node = site.fst._read()["nodes"].get(name) or {}
    return node.get("token") if node.get("status") == "approved" else None


def probe_one(site, name: str) -> bool:
    """GET /api/tags on this PC through its agent proxy; True when a list was stored."""
    p = site.pcs.get(name)
    if not p or not p.get("ip") or not site.online(p):
        return False
    tok = _token(site, name)
    if not tok:
        return False
    conn = http.client.HTTPConnection(p["ip"], p.get("port", 11434), timeout=timeout_s())
    try:
        conn.request("GET", "/api/tags", headers={"X-Fleet-Token": tok})
        r = conn.getresponse()
        body = r.read(4_000_000)
        if r.status != 200:
            raise ValueError(f"/api/tags answered {r.status}")
        rows = rows_of((json.loads(body or b"{}") or {}).get("models"))
        if rows is None:
            raise ValueError("malformed /api/tags")
    except Exception as exc:  # keep the last list and its time; the hub ages it
        with site.lock:
            p["pc_models_error"] = f"{type(exc).__name__}: {exc}"[:200]
        return False
    finally:
        conn.close()
    with site.lock:
        p.update(pc_models=rows, pc_models_at=time.time(), pc_models_source="pc_ollama_tags", pc_models_error=None)
    return True


def probe_due(site, now=None) -> list:
    """Read every online PC whose list is older than FLEET_SITE_PC_MODELS_S (agents that report their
    own list on every sync are skipped while it is fresh)."""
    now = time.time() if now is None else now
    done, period = [], every_s()
    for n, p in list(site.pcs.items()):
        at = p.get("pc_models_at") or 0
        if p.get("pc_models_source") == "agent_own_ollama" and now - at < period:
            continue
        if now - p.get("_pc_models_tried", 0) < period:
            continue
        p["_pc_models_tried"] = now
        if probe_one(site, n):
            done.append(n)
    return done


def start(site) -> threading.Thread:
    def loop():
        while True:
            try:
                probe_due(site)
            except Exception as exc:  # never let the loop die
                log.warning("per-PC model probe: %s", exc)
            time.sleep(5)
    t = threading.Thread(target=loop, daemon=True, name="pc-models")
    t.start()
    return t


def node_fields(site, name: str) -> dict:
    p = site.pcs.get(name) or {}
    rows = p.get("pc_models")
    if not isinstance(rows, list):
        return {}
    return {"pc_models": rows, "pc_models_at": p.get("pc_models_at"), "pc_models_source": p.get("pc_models_source"),
            "pc_models_count": len(rows)}
