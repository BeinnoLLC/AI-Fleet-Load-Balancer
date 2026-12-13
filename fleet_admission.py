"""Fleet-wide admission: wait for the first free capable host, not one fixed host.

The scheduler (gpu_monitor.pick_host / device_select) chooses a PRIMARY host.
When that host is full, plan() lists every other host that can take the same
request right now, in policy order, and the admission queue grants the first
free slot on any of them. plan() is pure: it only reads the rows it is given.

The logic is model-agnostic: any model, any size. Size only enters through the
cold-load estimate, max_model_gb and per-GPU VRAM fit.

Medianet PCs behind a controller are real capacity: the controller is one
queue key whose slots are its PCs that are online, approved, not yielded or
leased, Ollama-ready, inventory routing verified or stale_grace, list the
model and fit it (FLEET_MEDIANET_PC_SLOTS per PC unless the PC reports slots).
Their GPUs are weak, so for light/mid models they form the first band.

Policy (unchanged from the scheduler, applied to the fallbacks):
  * hosts must be online, routable, not leased/yielded/user-active, not hot,
    not excluded (circuit open, failing this model, already failed this
    request), able to hold the model, and list the model on a verified, fresh
    inventory (gpu_monitor.usable_models). Medianet controllers only advertise
    models of PCs whose inventory is routable, so blocked PCs never count.
  * weakest band first: non-reserved hosts ordered by capability band, then
    load. Reserved hosts (Raider / reserved_heavy) come last and only when
    every non-reserved eligible host is full; light work never uses them.
    For heavy work a reserved host keeps FLEET_SELF_HERMES_RESERVE slots free
    for Hermes traffic.
  * warm first: the primary and hosts with the model resident are preferred.
    A cold host is used only when the best warm host's estimated wait is
    longer than the cold-load estimate (size GB x FLEET_COLD_LOAD_S_PER_GB) or
    longer than what is left of the caller's wait window.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Optional

import device_select
from fleet_lb import model_key
from gpu_monitor import usable_models


def _num(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return float(default)


def knobs() -> dict:
    return {
        "enabled": os.environ.get("FLEET_WIDE_ADMISSION", "1") != "0",
        "cold_s_per_gb": _num("FLEET_COLD_LOAD_S_PER_GB", 2.0),
        "hot_c": _num("FLEET_HOT_TEMP_C", 83.0),
        "self_reserve": max(0, int(_num("FLEET_SELF_HERMES_RESERVE", 1))),
        "default_hold_s": _num("FLEET_DEFAULT_HOLD_S", 30.0),
        "pc_slots": max(1, int(_num("FLEET_MEDIANET_PC_SLOTS", 1))),
    }


def _fits(gpus: list, size_gb: Optional[float], hot_c: float):
    """(best GPU dict, reason) for a PC: size x 1.2 + 1.5 GB must fit one card; unknown size fits."""
    cards = sorted([g for g in gpus or [] if isinstance(g, dict)], key=lambda g: g.get("memory_total_mb") or 0, reverse=True)
    if not cards:
        return None, "no GPU reported"
    for g in cards:
        if isinstance(g.get("temperature_c"), (int, float)) and g["temperature_c"] >= hot_c:
            continue
        if not size_gb or (g.get("memory_total_mb") or 0) >= (size_gb * 1.2 + 1.5) * 1024:
            return g, None
    return None, (f"does not fit {size_gb:.1f} GB" if size_gb else "hot")


def controller_members(members: list, model: Optional[str], size_gb: Optional[float], k: dict):
    """Medianet PCs behind one controller: (slots usable now, eligible GPUs, {pc: reason})."""
    want = model_key(model) if model else None
    slots, gpus, skipped = 0, [], {}
    for m in members or []:
        name = m.get("name") or m.get("node_id") or "?"
        routing = m.get("model_inventory_routing")
        rows = m.get("routable_models") if isinstance(m.get("routable_models"), list) else m.get("models")
        why = None
        if m.get("online") is not True:
            why = "offline"
        elif m.get("status") not in (None, "approved"):
            why = f"not approved ({m.get('status')})"
        elif m.get("yielded") or m.get("user_active") or m.get("customer_active"):
            why = "yielded to its user"
        elif m.get("leased"):
            why = "leased"
        elif m.get("ollama_ok") is False:
            why = "Ollama not ready"
        elif routing is not None and routing not in ("verified", "stale_grace"):
            why = f"inventory {routing}"
        elif want and not any(model_key(x.get("name") if isinstance(x, dict) else x) == want for x in rows or []):
            why = "model not on its inventory"
        card = None
        if why is None:
            card, why = _fits(m.get("gpus"), size_gb, k["hot_c"])
        if why:
            skipped[name] = why
            continue
        per = m.get("slots") if isinstance(m.get("slots"), int) and m.get("slots") > 0 else k["pc_slots"]
        slots += per
        gpus.append({"name": name, "gpu_name": card.get("name"), "vram_total_mb": card.get("memory_total_mb") or 0,
                     "temp": card.get("temperature_c"), "routing": routing or "verified"})
    return slots, gpus, skipped


def is_reserved(row: dict) -> bool:
    return bool(row.get("reserved_heavy") or "raider" in (row.get("name") or "").lower())


def has_model(row: dict, model: Optional[str]) -> bool:
    if not model:
        return True
    want = model_key(model)
    return any(model_key(m.get("name") if isinstance(m, dict) else m) == want for m in (usable_models(row) or []))


@dataclass
class Plan:
    choices: list = field(default_factory=list)   # [(url, capacity)] allowed right now, best first
    report: dict = field(default_factory=dict)    # url -> {name, reason, inflight, cap, est_wait_s, band, warm}
    cold_load_s: float = 0.0
    best_warm_wait_s: Optional[float] = None

    def why(self) -> str:
        """One line per host (Medianet PCs listed under their controller) and why it could not take the request."""
        parts = []
        for r in self.report.values():
            line = f"{r['name']}: {r['reason']}"
            pcs = r.get("pcs")
            if pcs and r["reason"] and not r["reason"].startswith("no Medianet PC"):
                skipped = ", ".join(f"{n}: {w}" for n, w in pcs["skipped"].items())
                line += f" [PCs usable: {', '.join(pcs['eligible']) or 'none'}" + (f"; skipped {skipped}" if skipped else "") + "]"
            parts.append(line)
        return "; ".join(parts) or "no hosts"


def plan(rows: list, *, model: Optional[str], primary: str, tier: str, size_gb: Optional[float],
         counts: dict, loaded: set, excluded: dict, remaining_s: float, hermes: bool,
         primary_cap: Optional[int] = None, depth: Optional[dict] = None,
         hold: Optional[dict] = None, oldest: Optional[dict] = None, k: Optional[dict] = None) -> Plan:
    """Which hosts may take this request right now. rows: snapshot rows + registry fields + 'cap'."""
    k = k or knobs()
    depth, hold, oldest = depth or {}, hold or {}, oldest or {}
    members_of = {}
    rows = [dict(r) for r in rows]
    for r in rows:
        if isinstance(r.get("members"), list):
            # A Medianet controller is one queue key whose capacity is its free-capable PCs.
            slots, gpus, skipped = controller_members(r["members"], model, size_gb, k)
            members_of[r["url"]] = (slots, gpus, skipped)
            r["cap"] = slots
            ranks = sorted(device_select.power_rank(g) for g in gpus)
            r["power_rank"] = ranks[len(ranks) // 2] if ranks else 0
            r["temp"] = max((g["temp"] for g in gpus if isinstance(g.get("temp"), (int, float))), default=None)
    bands = device_select.capability_bands(rows, tier, {**device_select.DEFAULTS}) if rows else {}
    out = Plan(cold_load_s=round((size_gb or 0.0) * k["cold_s_per_gb"], 1))
    eligible = []
    for r in rows:
        url = r["url"]
        reserved = is_reserved(r)
        cap = primary_cap if (url == primary and primary_cap) else int(r.get("cap") or 0)
        eff = cap
        if reserved and tier == "heavy" and not hermes and cap > 0:
            eff = max(0, cap - k["self_reserve"])
        inflight = counts.get(url, 0)
        temp = r.get("temp")
        full = cap > 0 and inflight >= eff
        est = 0.0
        if full:
            h = hold.get(url, k["default_hold_s"])
            est = max(1.0, h - oldest.get(url, 0.0)) + depth.get(url, 0) / max(1, eff or 1) * h
        why = None
        if r.get("route") is False:
            why = "routing disabled"
        elif r.get("online") is False:
            why = "offline"
        elif r.get("leased"):
            why = "GPU leased for a render"
        elif r.get("yielded") or r.get("active_user"):
            why = "yielded to its user"
        elif url in excluded:
            why = excluded[url]
        elif isinstance(temp, (int, float)) and temp >= k["hot_c"]:
            why = f"hot {temp:.0f}C"
        elif url in members_of and members_of[url][0] <= 0:
            why = "no Medianet PC can take it (" + (", ".join(f"{n}: {w}" for n, w in members_of[url][2].items()) or "no PCs") + ")"
        elif url not in members_of and url != primary and not has_model(r, model):
            why = "model not on its verified inventory"
        elif size_gb and r.get("max_model_gb") and size_gb > float(r["max_model_gb"]):
            why = f"too small for {size_gb:.0f} GB (max_model_gb {r['max_model_gb']})"
        elif reserved and tier != "heavy" and url != primary:
            why = "reserved for heavy jobs"
        band = (bands.get(url) or (reserved, 0))[1]
        row = {"name": r.get("name") or url, "url": url, "inflight": inflight, "cap": cap, "eff_cap": eff,
               "est_wait_s": round(est, 1), "band": band, "warm": url == primary or url in loaded,
               "reserved": reserved, "reason": why}
        if url in members_of:
            row["pcs"] = {"eligible": [g["name"] + ("" if g["routing"] == "verified" else " (stale inventory)") for g in members_of[url][1]],
                          "skipped": members_of[url][2]}
        out.report[url] = row
        if why is None:
            eligible.append(row)
    normal = [e for e in eligible if not e["reserved"]]
    warm_waits = [e["est_wait_s"] for e in normal if e["warm"]]
    out.best_warm_wait_s = min(warm_waits) if warm_waits else None
    cold_ok = (out.best_warm_wait_s is None or out.best_warm_wait_s > out.cold_load_s
               or out.best_warm_wait_s > max(0.0, remaining_s))
    reserved_ok = not any(e["eff_cap"] <= 0 or e["inflight"] < e["eff_cap"] for e in normal)

    def key(e):
        return (e["url"] != primary, e["band"], e["inflight"] / max(1, e["eff_cap"] or 1), e["name"])
    order = sorted([e for e in normal if e["warm"]], key=key)
    if cold_ok:
        order += sorted([e for e in normal if not e["warm"]], key=key)
    if reserved_ok:
        order += sorted([e for e in eligible if e["reserved"]], key=key)
    for e in eligible:
        full = e["cap"] > 0 and e["inflight"] >= e["eff_cap"]
        if full:
            e["reason"] = (f"full {e['inflight']}/{e['eff_cap']}"
                           + (f" (+{e['cap'] - e['eff_cap']} kept for Hermes)" if e["eff_cap"] < e["cap"] else "")
                           + f", est wait {e['est_wait_s']:.0f}s")
        elif e not in order:
            e["reason"] = (f"free but cold: warm wait {out.best_warm_wait_s:.0f}s <= cold-load {out.cold_load_s:.0f}s"
                           if not e["reserved"] else "reserved: used only when every other capable host is full")
        else:
            e["reason"] = f"free {e['inflight']}/{e['eff_cap']}" + (" (warm)" if e["warm"] else " (cold)")
    out.choices = [(e["url"], e["eff_cap"] if e["cap"] > 0 else None) for e in order]
    # The scheduler's own choice stays allowed (that is what the old code waited on),
    # but a reserved primary (Raider) is held back while any non-reserved capable host has a free slot.
    if primary in out.report and primary not in [u for u, _ in out.choices]:
        p = out.report[primary]
        entry = (primary, primary_cap or (p["eff_cap"] if p["cap"] > 0 else None))
        free_normal = any(e["eff_cap"] <= 0 or e["inflight"] < e["eff_cap"] for e in normal)
        if not (p["reserved"] and free_normal):
            out.choices.insert(0, entry)
        if p["reason"] and not p["reason"].startswith(("free", "full")):
            p["reason"] += " (scheduler's choice, still allowed)"
    return out


def scores(p: Plan) -> dict:
    """Compact per-host numbers for the events table."""
    return {r["name"]: {"inflight": r["inflight"], "cap": r["eff_cap"], "est_wait_s": r["est_wait_s"],
                        "band": r["band"], "warm": r["warm"], "reason": r["reason"],
                        **({"pcs": r["pcs"]} if r.get("pcs") else {})} for r in p.report.values()}
