"""Per-PC model lists from Medianet site controllers: normalise, store, never fall back.

A site controller's heartbeat (tunnel state frame) may carry, per node, the list that PC's own
Ollama reports (fleet_site_pcmodels.py: pc_models, pc_models_at, pc_models_source). A new agent
behind the repo's controller may instead carry an own_ollama verified model_inventory. Either is
a PER-PC list. PcModelBook.apply() runs on every frame, before routing and the dashboard see it:

  * a node carrying a per-PC list: the list is kept in memory and appended to SQLite
    (pc_model_lists) when it changes or every FLEET_PC_MODELS_PERSIST_S (default 300 s);
  * a node WITHOUT a list whose PC has sent one before (this run or a stored row): its last list
    is injected with its ORIGINAL collection time. It never falls back to the controller list;
  * a PC that has never sent a per-PC list is left untouched: the existing legacy / combined
    controller-list fallback applies and stays labelled reported (unverified).

Every per-PC list is mapped onto the inventory provenance contract the router and the UI already
use: model_inventory_source "own_ollama", model_inventory_status "verified" (the list itself is
the PC's own), model_inventory_at = when it was read on the PC, model_inventory_age_s, and
model_inventory_routing by age: verified (< 40 s), stale_grace (< FLEET_INVENTORY_ROUTE_MAX_AGE_S,
default 600 s, the controller's own grace) and stale (blocked for routing, still shown with its
age). Extra keys: pc_models_source, pc_models_at, pc_models_count, pc_models_stored (True when the
list was not in this frame).
"""
from __future__ import annotations

import math
import os
import threading
import time

VERIFIED_S = 40.0


def _env(name, default):
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return float(default)


def route_max_s() -> float:
    return max(VERIFIED_S, _env("FLEET_INVENTORY_ROUTE_MAX_AGE_S", 600.0))


def persist_s() -> float:
    return max(0.0, _env("FLEET_PC_MODELS_PERSIST_S", 300.0))


def _finite(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x) and x >= 0


def _rows(models):
    if not isinstance(models, list):
        return None
    out = []
    for m in models:
        name = (m.get("name") or m.get("model")) if isinstance(m, dict) else None
        if not isinstance(name, str) or not name.strip():
            return None
        out.append({"name": name.strip(), "size": m.get("size") if _finite(m.get("size")) else None,
                    "digest": m.get("digest") if isinstance(m.get("digest"), str) else None})
    return out


def per_pc_list(node: dict):
    """(rows, collected_at, source) when this frame carries the PC's own list, else None."""
    rows, at = _rows(node.get("pc_models")), node.get("pc_models_at")
    if rows is not None and _finite(at):
        return rows, float(at), str(node.get("pc_models_source") or "pc_ollama_tags")
    if node.get("model_inventory_source") == "own_ollama" and node.get("model_inventory_status") == "verified" \
            and _finite(node.get("model_inventory_at")):
        rows = _rows(node.get("model_inventory") if isinstance(node.get("model_inventory"), list) else node.get("models"))
        if rows is not None:
            return rows, float(node["model_inventory_at"]), "agent_own_ollama"
    return None


def routing_for(age: float) -> str:
    if age < VERIFIED_S:
        return "verified"
    if age < route_max_s():
        return "stale_grace"
    return "stale"


class PcModelBook:
    def __init__(self, store=None):
        self.store = store
        self.lock = threading.Lock()
        self.lists: dict = {}       # (site, pc) -> {"rows", "at", "source", "saved_at", "sig"}
        if store is not None and hasattr(store, "latest_pc_models"):
            try:
                for key, (at, source, rows) in store.latest_pc_models().items():
                    rows = _rows(rows)
                    if rows is not None and _finite(at):
                        self.lists[key] = {"rows": rows, "at": float(at), "source": source, "saved_at": 0.0,
                                           "sig": self._sig(rows, source)}
            except Exception as exc:  # a broken store must not stop the front
                print(f"[pc-models] could not load stored per-PC lists: {type(exc).__name__}: {exc}", flush=True)

    @staticmethod
    def _sig(rows, source):
        return (source, tuple(sorted((r["name"], r.get("digest") or "") for r in rows)))

    def _record(self, site, pc, rows, at, source, now):
        key = (site, pc)
        sig = self._sig(rows, source)
        with self.lock:
            prev = self.lists.get(key)
            if prev is not None and at < prev["at"]:
                return  # an older read than the one we hold: ignore
            due = prev is None or prev["sig"] != sig or now - prev.get("saved_at", 0.0) >= persist_s()
            self.lists[key] = {"rows": rows, "at": at, "source": source, "sig": sig,
                               "saved_at": now if due else prev.get("saved_at", 0.0)}
        if due and self.store is not None:
            try:
                self.store.save_pc_models(site, pc, at, source, rows, observed_at=now)
            except Exception as exc:
                print(f"[pc-models] store failed for {site}/{pc}: {type(exc).__name__}: {exc}", flush=True)

    def known(self, site, pc) -> bool:
        return (site, pc) in self.lists

    def apply(self, site: str, nodes: list, now: float | None = None) -> list:
        """New node dicts for one controller's frame (inputs are not modified)."""
        now = time.time() if now is None else now
        out = []
        for node in nodes or []:
            if not isinstance(node, dict) or not isinstance(node.get("name"), str):
                out.append(node)
                continue
            pc = node["name"]
            got = per_pc_list(node)
            stored = False
            if got is not None:
                rows, at, source = got
                self._record(site, pc, rows, min(at, now), source, now)
            with self.lock:
                held = self.lists.get((site, pc))
            if held is None:
                out.append(node)      # never sent a per-PC list: legacy fallback, labelled reported
                continue
            if got is None:
                stored = True
            rows, at, source = held["rows"], held["at"], held["source"]
            age = max(0.0, now - at)
            routing = routing_for(age)
            n = dict(node)
            n.update(model_inventory_source="own_ollama",
                     model_inventory_status="stale" if routing == "stale" else "verified", model_inventory_at=at,
                     model_inventory_age_s=round(age, 1), model_inventory=list(rows), models=list(rows),
                     routable_models=list(rows) if routing in ("verified", "stale_grace") else [],
                     model_inventory_routing=routing, model_inventory_error=None,
                     pc_models_source=source, pc_models_at=at, pc_models_count=len(rows), pc_models_stored=stored)
            out.append(n)
        return out
