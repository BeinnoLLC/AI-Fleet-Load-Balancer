"""Read-only feed behind the dashboard's Live tab (GET /fleet/live).

One snapshot of what the front is doing right now: who is waiting in the
admission queue, which requests occupy which host's slots, the latest
route lifecycle per request and the last routing decisions with their why
text. Everything comes from live in-memory state (admission queue, in-flight
bookings) and the events SQLite. Prompts, replies, tokens, URLs and
credentials are never selected or are scrubbed before they leave.

Values the front does not measure stay None / "not collected"; nothing is
estimated. This module has no import-time side effects and never writes.
"""

import re
import sqlite3
import time
from typing import Any, Callable, Optional

from dashboard_api import ROUTE_EXPIRE_S, route_fields

try:  # priority names live next to the admission queue
    from fleet_lb import PRIORITY_NAMES
except Exception:  # pragma: no cover - keeps the feed alive if the queue module moves
    PRIORITY_NAMES = {}

ROUTE_WINDOW_S = 3600          # lifecycle events considered
ACTIVE_MAX_AGE_S = ROUTE_EXPIRE_S   # queued/routed/started with no finished/error this old: "outcome not reported"
QUEUE_FALLBACK_AGE_S = 120     # route-event fallback: older "queued" rows are assumed dead
# One fixed wall-clock offset for the process: a waiter's monotonic enqueue time then maps to the
# same wall time on every poll, so the dashboard can key queue boxes on it without flicker.
WALL_OFFSET = time.time() - time.monotonic()
MATCH_TOLERANCE_S = 0.5        # queue waiter <-> route 'queued' event timing match
DECISION_KINDS = ("routing", "error")
NOT_COLLECTED = [
    "per-request tokens/s (only per-host recent medians exist)",
    "per-request GPU index on hosts that serve several GPUs behind one URL",
    "request attribution for site/Medianet PCs (their work is routed through a controller)",
]

_URL = re.compile(r"https?://[^\s,;)]+")
_SECRETISH = re.compile(
    r"(?i)(bearer\s+\S+|sk-[A-Za-z0-9_\-]{8,}|gh[pousr]_[A-Za-z0-9]{16,}|xox[abprs]-[A-Za-z0-9\-]{10,}"
    r"|(?:token|secret|password|api[_-]?key)\s*[=:]\s*\S+|[A-Za-z0-9_\-+/=]{32,})")
_IPV4 = re.compile(r"\b(\d{1,3}\.\d{1,3}\.\d{1,3})\.\d{1,3}\b")


UNNAMED = "unnamed host"


def host_label(value: Any) -> Optional[str]:
    """A display name that never carries a raw address: URLs / host:port become a generic label."""
    if value is None:
        return None
    s = str(value)
    if s.startswith("url:") or "://" in s or re.search(r"\b\d{1,3}(\.\d{1,3}){3}\b", s) or re.search(r":\d{2,5}\b", s):
        return UNNAMED
    return s


def safe_names(name_of: Callable) -> Callable:
    """Wrap a url -> name lookup so an unknown host comes back as a generic label, not its URL."""
    def f(u):
        try:
            return host_label(name_of(u)) or UNNAMED
        except Exception:
            return UNNAMED
    f.__wrapped__ = name_of
    return f


def scrub(text: Any, name_of: Optional[Callable] = None, limit: int = 300) -> Optional[str]:
    """Free text safe to show: URLs become host names, token-like runs vanish, length is capped."""
    if text is None:
        return None
    out = str(text)
    out = _URL.sub(lambda m: (name_of(m.group(0)) if name_of else "host") or "host", out)
    out = _SECRETISH.sub("[redacted]", out)
    return out[:limit]


def scrub_client(client: Any) -> Optional[str]:
    """Named clients pass through; peer addresses lose their last octet; token-like names vanish."""
    if not client:
        return None
    text = _SECRETISH.sub("[redacted]", str(client))[:60]
    return _IPV4.sub(r"\1.x", text)


def _short(request_id: Any) -> Optional[str]:
    return str(request_id)[:8] if request_id else None


def _read(db_path: str, sql: str, args: tuple) -> list:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
    try:
        conn.execute("PRAGMA query_only=1")
        return conn.execute(sql, args).fetchall()
    finally:
        conn.close()


def _decision_outcome(kind, upstream, why, status):
    text = (why or "").lower()
    if kind == "error":
        return "error"
    if upstream in ("shed", "refused"):
        return "shed"
    if upstream == "failover":
        return "rerouted"
    if "already loaded" in text or "reusing recently completed" in text:
        return "routed"
    if re.search(r"cold|will load|loading", text):
        return "cold_load"
    return "routed"


def read_decisions(db_path: str, name_of: Callable, limit: int, now: float) -> list[dict]:
    """Last routing decisions (host picks, sheds, failovers, errors) with scrubbed why text."""
    try:
        rows = _read(db_path,
                     "SELECT id,ts,kind,model,chosen_upstream,why,status,duration_ms,client FROM events "
                     "WHERE ts>=? AND ((kind='routing' AND IFNULL(chosen_upstream,'')!='yield') OR kind='error') "
                     "ORDER BY id DESC LIMIT ?", (now - 6 * 3600, limit))
    except Exception:
        return []
    out = []
    for eid, ts, kind, model, upstream, why, status, duration, client in rows:
        host = None
        if upstream and "://" in upstream:
            host = name_of(upstream)
        elif upstream == "local":
            host = "local"
        out.append({"id": eid, "ts": ts, "age_s": round(max(0.0, now - ts), 1), "kind": kind,
                    "outcome": _decision_outcome(kind, upstream, why, status),
                    "model": model, "host": host, "status": status, "duration_ms": duration,
                    "client": scrub_client(client), "why": scrub(why, name_of)})
    return out


def read_routes(db_path: str, now: float, limit: int = 4000) -> list[dict]:
    """Latest lifecycle record per request id, newest first, with the first-seen queue time."""
    try:
        rows = _read(db_path,
                     "SELECT id,ts,model,why,duration_ms FROM events WHERE ts>=? AND kind='route' "
                     "ORDER BY id DESC LIMIT ?", (now - ROUTE_WINDOW_S, limit))
    except Exception:
        return []
    latest: dict = {}
    for eid, ts, model, why, duration in rows:          # newest first
        item = {"id": eid, "ts": ts, "model": model, **route_fields(eid, ts, "route", why, None, duration)}
        rid = item["request_id"]
        if rid not in latest:
            latest[rid] = item
        elif item.get("queued_at") and not latest[rid].get("queued_at"):
            latest[rid]["queued_at"] = item["queued_at"]
    out = []
    for rid, item in latest.items():
        item["request_id"] = rid
        out.append(item)
    out.sort(key=lambda e: e["id"], reverse=True)
    return out[:limit]


def _device_id(dev: Any) -> Any:
    """Route device ids of the form url:<url> carry a raw address: show them as url:unnamed."""
    return "url:unnamed" if isinstance(dev, str) and dev.startswith("url:") else dev


def _decorate_route(item: dict, device_names: dict, now: float) -> dict:
    state = item.get("state")
    outcome = "error" if state == "error" else ("rerouted" if item.get("fallback_from") else "routed")
    stale = state in ("queued", "routed", "started") and now - item["ts"] > ACTIVE_MAX_AGE_S
    if stale:
        outcome = "not_reported"
    return {"request_id": item["request_id"], "short_id": _short(item["request_id"]), "model": item.get("model"),
            "state": state, "outcome": outcome, "stale": stale,
            "device": _device_id(item.get("device")), "device_name": device_names.get(item.get("device")),
            "gpu_index": item.get("gpu_index"),
            "from_device": _device_id(item.get("fallback_from")),
            "from_device_name": device_names.get(item.get("fallback_from")),
            "ts": item["ts"], "queued_at": item.get("queued_at"), "started_at": item.get("started_at"),
            "finished_at": item.get("finished_at"), "wait_ms": item.get("wait_ms"),
            "latency_ms": item.get("latency_ms")}


def _label_sheds(routes: list[dict], decisions: list[dict]) -> None:
    """A queue error followed at once by a shed decision for the same model is a shed, not a client error."""
    sheds = [d for d in decisions if d["outcome"] == "shed"]
    used: set = set()
    for r in routes:
        if r["state"] != "error" or r["started_at"] is not None:
            continue
        for d in sheds:
            if d["id"] in used or d["model"] != r["model"]:
                continue
            if r["ts"] - 0.5 <= d["ts"] <= r["ts"] + 2.0:
                r["outcome"], r["why"], r["outcome_basis"] = "shed", d["why"], "shed decision logged within 2s"
                used.add(d["id"])
                break


def _label_cold(routes: list[dict], decisions: list[dict], device_names: dict) -> None:
    """A pick whose decision text announces a cold load tags the request it queued."""
    colds = [d for d in decisions if d["outcome"] == "cold_load" and d["host"]]
    for r in routes:
        if r["outcome"] != "routed" or not r["queued_at"]:
            continue
        for d in colds:
            if d["model"] == r["model"] and d["host"] == r["device_name"] and r["queued_at"] - 5 <= d["ts"] <= r["queued_at"] + 1:
                r["outcome"], r["why"], r["outcome_basis"] = "cold_load", d["why"], "pick decision announced a load"
                break


def _wait_s(now_mono: float, enq: float) -> float:
    return round(max(0.0, now_mono - enq), 1)


def _waiter_urls(w: Any) -> list:
    """Hosts a queued request may take: its fleet-wide choices right now, else its single host."""
    choices = getattr(w, "choices", None)
    if choices is not None:
        try:
            urls = [u for u, _cap in choices() if u]
            if urls:
                return urls
        except Exception:
            pass
    return [w.url] if getattr(w, "url", None) else []


def collect(gpu: Any, queue: Any, view: dict, name_of: Callable) -> dict:
    """Pull plain data out of the live objects; the only place that touches their internals."""
    name_of = safe_names(name_of)
    now_wall, now_mono = time.time(), time.monotonic()
    cfg_by_url = {}
    if gpu is not None:
        try:
            for h in gpu.hosts.load():
                cfg_by_url[(h.get("url") or "").rstrip("/")] = h
        except Exception:
            pass
    booked = {}
    if gpu is not None:
        try:
            lock = getattr(gpu, "_inflight_lock", None)
            raw = dict(gpu.inflight) if lock is None else None
            if lock is not None:
                with lock:
                    raw = {u: list(v) for u, v in gpu.inflight.items()}
            booked = {u.rstrip("/"): [round(now_wall - (now_mono - t), 3) for t in v] for u, v in raw.items() if v}
        except Exception:
            booked = {}
    hosts = []
    for row in (view or {}).get("hosts") or []:
        url = (row.get("url") or "").rstrip("/")
        if ".tunnel.fleet" in url:
            continue
        cfg = cfg_by_url.get(url, {})
        name = row.get("name") or name_of(url)
        device_id = cfg.get("device_id") or ("server:" + name if name else None)
        hosts.append({"name": name, "device_id": device_id, "state": row.get("state"),
                      "slots": row.get("slots"), "inflight_count": row.get("inflight"),
                      "queue_depth": row.get("queued"), "route": row.get("route"),
                      "booked_at": booked.get(url, [])})
    waiters = None
    if queue is not None:
        try:
            waiters = []
            for w in list(getattr(queue, "_waiters", [])):
                if getattr(w, "fut", None) is not None and w.fut.done():
                    continue
                urls = _waiter_urls(w)
                waiters.append({"enq_wall": w.enq + WALL_OFFSET, "wait_s": _wait_s(now_mono, w.enq),
                                "priority": getattr(w, "priority", None), "client": getattr(w, "client", None),
                                "targets": list(dict.fromkeys(name_of(u) for u in urls)),
                                "any_capable": not urls or (getattr(w, "choices", None) is not None and len(urls) > 1)})
            waiters.sort(key=lambda w: (w["priority"] if w["priority"] is not None else 9, w["enq_wall"]))
        except Exception:
            waiters = None
    snap = {}
    if queue is not None:
        try:
            snap = queue.snapshot()
        except Exception:
            snap = {}
    return {"hosts": hosts, "waiters": waiters,
            "limits": (snap.get("limits") or None), "counters": (snap.get("counters") or None),
            "wait_s_last_500": snap.get("wait_s_last_500") or None}


def build(db_path: str, collected: dict, name_of: Callable, *, limit: int = 40, now: Optional[float] = None) -> dict:
    """Assemble the JSON payload from collect() output plus the events SQLite."""
    now = now if now is not None else time.time()
    limit = max(1, min(int(limit), 200))
    name_of = safe_names(name_of)
    hosts = collected.get("hosts") or []
    device_names = {h["device_id"]: h["name"] for h in hosts if h.get("device_id")}
    decisions = read_decisions(db_path, name_of, limit, now)
    raw_routes = read_routes(db_path, now)
    for r in raw_routes:  # names for devices only seen in events (PCs, retired hosts)
        for key in ("device", "fallback_from"):
            if r.get(key) and r[key] not in device_names:
                device_names[r[key]] = host_label(str(r[key]).split(":", 1)[-1][:40]) if not str(r[key]).startswith("url:") else UNNAMED
    routes = [_decorate_route(r, device_names, now) for r in raw_routes]
    _label_sheds(routes, decisions)
    _label_cold(routes, decisions, device_names)
    for r in routes:
        r.setdefault("why", None)
        r.setdefault("outcome_basis", None)

    waiters = collected.get("waiters")
    queued_routes = [r for r in routes if r["state"] == "queued" and not r["stale"] and now - r["ts"] <= QUEUE_FALLBACK_AGE_S]
    entries, source = [], "not collected"
    if waiters is not None:
        source = "admission queue"
        for i, w in enumerate(waiters):
            cands = [r for r in queued_routes if r["queued_at"] and abs(r["queued_at"] - w["enq_wall"]) <= MATCH_TOLERANCE_S]
            back = [x for x in waiters if abs(x["enq_wall"] - (cands[0]["queued_at"] if cands else -1e9)) <= MATCH_TOLERANCE_S] if cands else []
            match = cands[0] if len(cands) == 1 and len(back) == 1 else None
            entries.append({"position": i + 1, "request_id": match["request_id"] if match else None,
                            "short_id": match["short_id"] if match else None,
                            "model": match["model"] if match else None,
                            "model_source": "route event matched by queue-entry time" if match else "not collected",
                            "client": scrub_client(w["client"]),
                            "priority": PRIORITY_NAMES.get(w["priority"], str(w["priority"])) if w["priority"] is not None else None,
                            "wait_s": w["wait_s"], "queued_at": round(w["enq_wall"], 3),
                            "targets": w["targets"], "any_capable": w["any_capable"]})
    else:
        source = "route events"
        for i, r in enumerate(sorted(queued_routes, key=lambda r: r["queued_at"] or r["ts"])):
            entries.append({"position": i + 1, "request_id": r["request_id"], "short_id": r["short_id"], "model": r["model"],
                            "model_source": "route event", "client": None, "priority": None,
                            "wait_s": round(max(0.0, now - (r["queued_at"] or r["ts"])), 1),
                            "queued_at": r["queued_at"],
                            "targets": [r["device_name"]] if r["device_name"] else [], "any_capable": not r["device_name"]})

    running = [r for r in routes if r["state"] in ("routed", "started") and not r["stale"]]
    by_device: dict = {}
    for r in running:
        by_device.setdefault(r["device"], []).append(r)
    out_hosts = []
    for h in hosts:
        chips_src = sorted(by_device.pop(h["device_id"], []) if h["device_id"] else [], key=lambda r: r["started_at"] or r["ts"], reverse=True)
        count = h.get("inflight_count")
        confirmed = isinstance(count, int)
        if confirmed:
            chips_src = chips_src[:count]
        chips = [{"request_id": r["request_id"], "short_id": r["short_id"], "model": r["model"], "state": r["state"],
                  "gpu_index": r["gpu_index"], "started_at": r["started_at"] or r["ts"],
                  "elapsed_s": round(max(0.0, now - (r["started_at"] or r["ts"])), 1),
                  "tokens_per_s": None, "outcome": r["outcome"], "rerouted_from": r["from_device_name"]} for r in chips_src]
        out_hosts.append({"name": h["name"], "device_id": h["device_id"], "state": h["state"], "slots": h["slots"],
                          "inflight_count": count, "queue_depth": h["queue_depth"], "route": h["route"],
                          "booked_at": h["booked_at"], "inflight": chips,
                          "inflight_unmatched": max(0, count - len(chips)) if confirmed else None})
    unattributed = [{"request_id": r["request_id"], "short_id": r["short_id"], "model": r["model"], "state": r["state"],
                     "device_reported": bool(r["device"]),
                     "device": r["device_name"] or r["device"], "started_at": r["started_at"] or r["ts"],
                     "elapsed_s": round(max(0.0, now - (r["started_at"] or r["ts"])), 1)}
                    for rows in by_device.values() for r in rows]
    return {"ts": now, "sample": False,
            "collected": {"queue": waiters is not None, "inflight_counts": any(isinstance(h.get("inflight_count"), int) for h in hosts)},
            "queue": {"source": source, "depth": len(entries), "entries": entries[:100],
                      "limits": collected.get("limits"), "counters": collected.get("counters"),
                      "wait_s_last_500": collected.get("wait_s_last_500")},
            "hosts": out_hosts, "unattributed_inflight": unattributed,
            "routes": [r for r in routes if r["state"] in ("finished", "error", "routed", "started") and not r["stale"]][:80],
            "not_reported": [{"request_id": r["request_id"], "short_id": r["short_id"], "model": r["model"], "last_state": r["state"],
                              "device_reported": bool(r["device"]), "device": r["device_name"] or r["device"],
                              "last_event_at": r["ts"], "age_s": round(max(0.0, now - r["ts"]), 1),
                              "outcome": "not_reported"} for r in routes if r["stale"]][:30],
            "decisions": decisions,
            "not_collected": NOT_COLLECTED}
