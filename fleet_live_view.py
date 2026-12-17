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

import hashlib
import json
import os
import re
import sqlite3
import time
from typing import Any, Callable, Optional
from urllib.parse import urlsplit

import fleet_db
from dashboard_api import ROUTE_EXPIRE_S, route_fields

try:  # priority names live next to the admission queue
    from fleet_lb import PRIORITY_NAMES, model_key
except Exception:  # pragma: no cover - keeps the feed alive if the queue module moves
    PRIORITY_NAMES = {}
    model_key = lambda name: name  # noqa: E731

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
    "per-PC slot capacity and queue depth (the controller does not report them)",
    "which PC served a request when neither the controller header nor its per-PC busy state settles it (left on the site row)",
]
EXPECTED_PCS = {"medianet-vm": [f"medianet{n}" for n in range(1, 12)]}
LOADED_SOURCE = "controller report (Ollama /api/ps)"
BASIS_HEADER = "x-served-by header"
BASIS_BUSY = "controller per-PC busy state (unambiguous)"
BASIS_DEVICE = "route device is the PC"
INFLIGHT_BUSY_SOURCE = "controller per-PC busy state"
PC_STATES = ("online", "offline", "user_active", "in_use", "not_reported", "unknown")
_GPU_SUFFIX = re.compile(r"[\s_-]*(g|gpu)\s*\d+$", re.IGNORECASE)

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
    conn = fleet_db.connect("events", db_path, readonly=True, timeout=2.0)
    try:
        conn.execute("PRAGMA query_only=1")
        return conn.execute(sql, args).fetchall()
    finally:
        conn.close()


COMPLETED_TTL_S = 20.0
_COMPLETED_CACHE: dict = {}     # db_path -> (computed_at, max_event_id, result)
RECENT_S = 900.0                # "recent throughput" window for the fire treatment: 15 min
_ZERO = {"today": 0, "day": 0, "failed_today": 0, "failed_day": 0, "recent": 0}


def _day_start(now: float) -> float:
    lt = time.localtime(now)
    return time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))


def completed_counts(db_path: str, now: float) -> Optional[dict]:
    """Finished and failed requests per device / PC from the route events: {"devices": {id: counts}, "pcs": {name: counts}}.

    One grouped query over the last 24 h, cached: it re-runs only after COMPLETED_TTL_S AND when new events exist,
    so polling the Live feed never scans the table per render. None when the event log cannot be read
    (or lacks SQLite JSON support): the badge then says "not collected"."""
    try:
        head = _read(db_path, "SELECT COALESCE(MAX(id),0) FROM events", ())[0][0]
    except Exception:
        return None
    hit = _COMPLETED_CACHE.get(db_path)
    if hit and (hit[1] == head or abs(now - hit[0]) < COMPLETED_TTL_S) and hit[0] <= now + 1:
        return hit[2]
    today = _day_start(now)
    try:
        j = lambda key: f"CASE WHEN json_valid(why) THEN json_extract(why,'$.{key}') END"
        rows = _read(db_path,
                     f"SELECT {j('device')}, {j('pc')}, {j('state')}, SUM(ts>=?), COUNT(*), SUM(ts>=?) FROM events "
                     f"WHERE kind='route' AND ts>=? AND {j('state')} IN ('finished','error') GROUP BY 1,2,3",
                     (today, now - RECENT_S, now - 86400))
    except Exception:
        return None
    devices: dict = {}
    pcs: dict = {}
    for device, pc, state, n_today, n_day, n_recent in rows:
        target = pcs.setdefault(pc, dict(_ZERO)) if isinstance(pc, str) and pc else (
            devices.setdefault(device, dict(_ZERO)) if isinstance(device, str) and device else None)
        if target is None:
            continue
        if state == "finished":
            target["today"] += int(n_today or 0)
            target["day"] += int(n_day or 0)
            target["recent"] += int(n_recent or 0)
        else:
            target["failed_today"] += int(n_today or 0)
            target["failed_day"] += int(n_day or 0)
    result = {"devices": devices, "pcs": pcs, "today_start": today}
    _COMPLETED_CACHE[db_path] = (now, head, result)
    return result


def _completed_for(counts: Optional[dict], *keys) -> Optional[dict]:
    """Counts for the first known key (device id or PC name); zeros when the log was read but the key never completed a request."""
    if counts is None:
        return None
    for table, key in keys:
        if key and key in counts[table]:
            return dict(counts[table][key])
    return dict(_ZERO)


def _sum_completed(items: list) -> Optional[dict]:
    if not items or any(i is None for i in items):
        return None
    return {k: sum(i[k] for i in items) for k in _ZERO}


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


def read_routes(db_path: str, now: float, limit: int = 4000, strict: bool = False) -> list[dict]:
    """Latest lifecycle record per request id, newest first, with the first-seen queue time."""
    try:
        rows = _read(db_path,
                     "SELECT id,ts,model,why,duration_ms FROM events WHERE ts>=? AND kind='route' "
                     "ORDER BY id DESC LIMIT ?", (now - ROUTE_WINDOW_S, limit))
    except Exception:
        if strict:
            raise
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
            "gpu_index": item.get("gpu_index"), "pc": item.get("pc"), "offload": bool(item.get("offload")),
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


def _machine_base(name: Any) -> str:
    base = _GPU_SUFFIX.sub("", str(name or "")).strip()
    return base or str(name or "")


def _group_machines(hosts: list) -> None:
    """Tag every host row with its physical machine: same declared machine or same address = same machine.

    The address only decides the grouping; the key exposed to the page is a hash, never the address."""
    parent: dict = {}

    def root(k):
        parent.setdefault(k, k)
        while parent[k] != k:
            parent[k] = parent[parent[k]]
            k = parent[k]
        return k

    def tokens(h):
        t = []
        if h.get("_address"):
            t.append("addr:" + str(h["_address"]).lower())
        if h.get("_machine"):
            t.append("machine:" + str(h["_machine"]).strip().lower())
        return t or ["solo:" + str(h.get("name"))]

    for h in hosts:
        toks = tokens(h)
        for other in toks[1:]:
            parent[root(other)] = root(toks[0])
        root(toks[0])
    groups: dict = {}
    for h in hosts:
        groups.setdefault(root(tokens(h)[0]), []).append(h)
    for members in groups.values():
        declared = next((str(m["_machine"]).strip() for m in members if m.get("_machine") and str(m["_machine"]).strip()), None)
        if declared:
            key = "machine:" + re.sub(r"[^a-z0-9]+", "-", declared.lower()).strip("-")
            name = declared
        else:
            if len(members) == 1:
                name = str(members[0].get("name"))
            else:
                bases = list(dict.fromkeys(_machine_base(m.get("name")) for m in members))
                name = bases[0] if len(bases) == 1 else " + ".join(bases)
            anchor = next((m["_address"] for m in members if m.get("_address")), None)
            key = ("host:" + hashlib.sha1(str(anchor).lower().encode()).hexdigest()[:10]) if anchor else "solo:" + str(members[0].get("name"))
        name = host_label(name) or UNNAMED
        for m in members:
            m["machine"], m["machine_key"] = name, key
    for h in hosts:
        h.pop("_machine", None)
        h.pop("_address", None)


def collect(gpu: Any, queue: Any, view: dict, name_of: Callable, devices: Any = None) -> dict:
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
    site_load = {}
    for row in (view or {}).get("hosts") or []:
        url = (row.get("url") or "").rstrip("/")
        if ".tunnel.fleet" in url:
            # a site controller is not a GPU host card, but the requests the front has booked through it and its
            # slot limit belong in the fleet totals (the "In flight n of m slots" figure counts every site)
            site = row.get("name") or (urlsplit(url).hostname or "").split(".tunnel.fleet")[0]
            if site:
                site_load[str(site)[:64]] = {"inflight_count": row.get("inflight"), "slots": row.get("slots"), "state": row.get("state")}
            continue
        cfg = cfg_by_url.get(url, {})
        name = row.get("name") or name_of(url)
        device_id = cfg.get("device_id") or ("server:" + name if name else None)
        gi = cfg.get("gpu_index")
        hosts.append({"name": name, "device_id": device_id, "state": row.get("state"),
                      "slots": row.get("slots"), "inflight_count": row.get("inflight"),
                      "queue_depth": row.get("queued"), "route": row.get("route"),
                      "booked_at": booked.get(url, []),
                      "gpu_index": gi if isinstance(gi, int) and not isinstance(gi, bool) else None,
                      "_machine": cfg.get("machine") or row.get("machine"),
                      "_address": urlsplit(url).hostname if url else None})
    _group_machines(hosts)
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
    return {"hosts": hosts, "site_load": site_load, "waiters": waiters, "devices": devices,
            "limits": (snap.get("limits") or None), "counters": (snap.get("counters") or None),
            "wait_s_last_500": snap.get("wait_s_last_500") or None}


def expected_pcs() -> dict:
    """Roster of PCs each controller should report; FLEET_LIVE_EXPECTED_PCS (JSON) overrides, invalid -> default."""
    raw = os.environ.get("FLEET_LIVE_EXPECTED_PCS")
    if raw:
        try:
            val = json.loads(raw)
            if isinstance(val, dict) and all(isinstance(k, str) and isinstance(v, list) and all(isinstance(n, str) and n for n in v)
                                             for k, v in val.items()):
                return {k: list(v) for k, v in val.items()}
        except Exception:
            pass
    return {k: list(v) for k, v in EXPECTED_PCS.items()}


def _num(v: Any) -> Any:
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) and v == v and abs(v) != float("inf") else None


def _pc_roster(devices: Any) -> dict:
    """Medianet PCs (inventory kind 'pc') plus placeholders for expected names the inventory lacks."""
    if isinstance(devices, dict):
        rows, ctrls = devices.get("devices") or [], devices.get("controllers") or []
    elif isinstance(devices, list):
        rows, ctrls = devices, []
    else:
        return {"collected": False, "pcs": [], "controllers": {}}
    controllers: dict = {}
    for c in ctrls:
        if isinstance(c, dict) and c.get("name"):
            controllers[str(c["name"])] = c.get("online") if isinstance(c.get("online"), bool) else None
    pcs = []
    for d in rows:
        if not isinstance(d, dict):
            continue
        if d.get("kind") == "controller" and d.get("name"):
            hb = (d.get("states") or {}).get("heartbeat_online")
            controllers.setdefault(str(d["name"]), hb if isinstance(hb, bool) else None)
        elif d.get("kind") == "pc":
            site = d.get("site") or (d.get("controller") or {}).get("name")
            pcs.append({"id": str(d.get("id") or d.get("name")), "name": host_label(str(d.get("name") or d.get("id")))[:64],
                        "site": host_label(site) if site else None, "device": d})
    have = {(e["site"], k) for e in pcs for k in (e["id"], e["name"])}
    for site, names in expected_pcs().items():
        for n in names:
            if (site, n) not in have:
                pcs.append({"id": n, "name": n, "site": site, "device": None})
    return {"collected": True, "pcs": pcs, "controllers": controllers}


def _attribute(r: dict, pc_by_key: dict, site_by_key: dict, pc_by_site: dict) -> None:
    """Route -> PC (named by the controller's header, or the device is the PC) -> site controller. Never guessed."""
    named = r.get("pc")
    r["pc"], r["site"], r["attribution_basis"] = None, None, None
    device = r.get("device")
    site = site_by_key.get(device)
    if site is None and isinstance(device, str) and device.startswith("controller:"):
        site = host_label(device.split(":", 1)[1][:64])    # a controller the inventory does not list: still its site row
    entry, basis = None, None
    if isinstance(named, str) and named:
        entry = pc_by_site.get((site, named)) if site else pc_by_key.get(named)
        basis = BASIS_HEADER
    if entry is None and device:
        entry, basis = pc_by_key.get(device), BASIS_DEVICE
    if entry is not None:
        r["pc"], r["site"], r["device_name"], r["attribution_basis"] = entry["name"], entry["site"], entry["name"], basis
    elif site is not None:
        r["site"] = site


def _controller_inflight(d: Any) -> Optional[int]:
    """Per-PC busy count the controller reported for a PC that is online; None when it did not say."""
    if not isinstance(d, dict):
        return None
    hb = (d.get("states") or {}).get("heartbeat_online")
    v = d.get("inflight")
    return v if hb is True and isinstance(v, int) and not isinstance(v, bool) and v >= 0 else None


def _attribute_by_busy_state(routes: list, roster: dict) -> None:
    """Controller route with no PC name: attribute only when the controller's own busy state leaves one answer.

    After the header-named requests are accounted for, exactly one started route through the controller must be
    left and exactly one PC of that site must still report more in-flight work than the requests already placed on
    it (and, when its model list is verified, hold the route's model). Anything else stays on the site row."""
    for site in roster["controllers"]:
        running = [r for r in routes if r["site"] == site and r["state"] in ("routed", "started") and not r["stale"]]
        left = [r for r in running if not r["pc"]]
        if len(left) != 1 or left[0]["state"] != "started":
            continue
        placed: dict = {}
        for r in running:
            if r["pc"]:
                placed[r["pc"]] = placed.get(r["pc"], 0) + 1
        busy = []
        for e in roster["pcs"]:
            n = _controller_inflight(e["device"]) if e["site"] == site else None
            if n is not None and n - placed.get(e["name"], 0) >= 1:
                busy.append(e)
        if len(busy) != 1:
            continue
        e, r = busy[0], left[0]
        d = e["device"]
        if d.get("model_inventory_status") == "verified":
            have = {model_key(m.get("name")) for m in d.get("models") or [] if isinstance(m, dict)}
            if model_key(r.get("model")) not in have:
                continue
        r["pc"], r["device_name"], r["attribution_basis"] = e["name"], e["name"], BASIS_BUSY


def _chip(r: dict, now: float) -> dict:
    return {"request_id": r["request_id"], "short_id": r["short_id"], "model": r["model"], "state": r["state"],
            "gpu_index": r["gpu_index"], "started_at": r["started_at"] or r["ts"],
            "elapsed_s": round(max(0.0, now - (r["started_at"] or r["ts"])), 1),
            "tokens_per_s": None, "outcome": r["outcome"], "rerouted_from": r["from_device_name"],
            **({"offload": True} if r.get("offload") else {})}


def _pc_chip(r: dict, now: float) -> dict:
    return {**_chip(r, now), "attribution_basis": r.get("attribution_basis")}


def _last_route(rows: list) -> Optional[dict]:
    done = [r for r in rows if r["state"] in ("finished", "error", "started") and not r["stale"]]
    if not done:
        return None
    r = max(done, key=lambda x: x["ts"])
    return {"outcome": r["outcome"], "model": r["model"], "ts": r["ts"], "device": r["device_name"], "pc": r["pc"]}


def _gpu_row(g: dict) -> dict:
    return {"index": g.get("index") if isinstance(g.get("index"), (int, str)) and not isinstance(g.get("index"), bool) else None,
            "name": str(g["name"])[:80] if g.get("name") else None,
            "memory_total_mb": _num(g.get("vram_total_mb")), "memory_used_mb": _num(g.get("vram_used_mb")),
            "utilization_pct": _num(g.get("gpu_util_pct")), "temperature_c": _num(g.get("gpu_temp_c"))}


def _pc_state(hb: Any, user_active: Any, busy: bool) -> str:
    if hb is False:
        return "offline"
    if user_active is True:
        return "user_active"
    if busy:
        return "in_use"
    return "online" if hb is True else "unknown"


def _loaded_view(d: dict, now: float) -> dict:
    lm = d.get("loaded_models")
    names = [str(m["name"])[:60] for m in lm if isinstance(m, dict) and m.get("name")] if isinstance(lm, list) else None
    at = _num(d.get("loaded_models_at"))
    return {"loaded_models": names, "loaded_source": LOADED_SOURCE if names is not None else "not collected",
            "loaded_age_s": round(max(0.0, now - at), 1) if names is not None and at is not None else None}


BOOKING_TOLERANCE_S = 3.0      # a slot booking and its route's start are logged within moments of each other


def _revive_booked(routes: list, hosts: list) -> None:
    """A started route older than the expiry is still running when the front still holds its slot.

    Long generations (many minutes) pass ROUTE_EXPIRE_S without an end event; they are not "outcome not
    reported" while the host's own booking list has a slot taken at that route's start time. Each booking
    vouches for at most one route, and bookings already explained by a live route are used up first."""
    for h in hosts:
        booked = sorted(t for t in (h.get("booked_at") or []) if isinstance(t, (int, float)))
        dev = h.get("device_id")
        if not booked or not dev:
            continue
        mine = [r for r in routes if r["device"] == dev and r["state"] in ("routed", "started")]

        def take(r):
            t = r["started_at"] or r["ts"]
            best = min(booked, key=lambda b: abs(b - t), default=None)
            if best is None or abs(best - t) > BOOKING_TOLERANCE_S:
                return False
            booked.remove(best)
            return True
        for r in mine:
            if not r["stale"]:
                take(r)
        for r in sorted((r for r in mine if r["stale"]), key=lambda r: r["ts"], reverse=True):
            if booked and take(r):
                r["stale"], r["outcome"], r["outcome_basis"] = False, "routed", "slot still booked on the host"


def _count(v: Any) -> Optional[int]:
    return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else None


def _totals(out_hosts: list, sites: list) -> dict:
    """Fleet-wide in-flight requests and slots: every home GPU host plus every site controller.

    In-flight is None when any part of it was not reported (never a partial sum that looks complete). Slots are
    the sum of the limits that are known; slots_complete says whether every host and site reported one."""
    used = [_count(h.get("inflight_count")) for h in out_hosts] + [_count(s.get("booked_count")) for s in sites]
    slots = [_count(h.get("slots")) for h in out_hosts] + [_count(s.get("slots")) for s in sites]
    known = [v for v in slots if v is not None]
    return {"inflight": _sum_or_none(used) if used else None, "slots": sum(known) if known else None,
            "slots_complete": bool(slots) and len(known) == len(slots),
            "home_inflight": _sum_or_none([_count(h.get("inflight_count")) for h in out_hosts]) if out_hosts else 0,
            "site_inflight": _sum_or_none([_count(s.get("booked_count")) for s in sites]) if sites else 0}


PC_SLOTS = 1      # a cafe PC runs one request at a time (the controller books one slot per PC)
PC_SLOTS_SOURCE = "one request at a time per PC (controller rule)"


def _build_pcs(roster: dict, routes: list, now: float, route_feed: bool, site_load: Optional[dict] = None) -> tuple:
    running = [r for r in routes if r["state"] in ("routed", "started") and not r["stale"]]
    pcs = []
    for e in roster["pcs"]:
        mine = [r for r in routes if r["pc"] == e["name"] and r["site"] == e["site"]]
        chips = [_pc_chip(r, now) for r in sorted((r for r in running if r["pc"] == e["name"] and r["site"] == e["site"]),
                                                  key=lambda r: r["started_at"] or r["ts"], reverse=True)] if route_feed else []
        d = e["device"]
        base = {"id": e["id"], "name": e["name"], "site": e["site"], "inflight_source": "route events", "inflight_unmatched": None,
                "slots": None, "slots_rule": PC_SLOTS, "slots_rule_note": PC_SLOTS_SOURCE, "queue_depth": None, "tokens_per_s": None,
                "last_route": _last_route(mine)}
        if d is None:
            pcs.append({**base, "reported": False, "online": None, "state": "not_reported", "inference_ready": None,
                        "last_heartbeat": None, "gpus": [], "gpu_reported": False, "models_count": None,
                        "models_status": "not_collected", "models_read_at": None, "models_age_s": None,
                        "loaded_models": None, "loaded_source": "not collected", "loaded_age_s": None,
                        "inflight_count": len(chips) if chips else None, "inflight": chips})
            continue
        states = d.get("states") or {}
        hb = states.get("heartbeat_online") if isinstance(states.get("heartbeat_online"), bool) else None
        gpus = [_gpu_row(g) for g in (d.get("gpus") or []) if isinstance(g, dict)]
        models = d.get("models") if isinstance(d.get("models"), list) else []
        status = d.get("model_inventory_status")
        ctl = _controller_inflight(d)
        if ctl is not None:
            count, source, unmatched = ctl, INFLIGHT_BUSY_SOURCE, max(0, ctl - len(chips))
        else:
            count, source, unmatched = (len(chips) if route_feed else None), "route events", None
        lj = d.get("last_job") if isinstance(d.get("last_job"), dict) else None
        tps = _num(d.get("tokens_per_s"))
        if tps is None and lj:
            tps = _num(lj.get("tokens_per_s"))
        slots_n = _num(d.get("slots"))
        if slots_n and slots_n >= 1:
            base["slots"] = int(slots_n)
        base["tokens_per_s"] = round(tps, 1) if tps is not None and tps > 0 else None
        base["last_job"] = lj
        pcs.append({**base, "reported": True, "online": hb is True,
                    "state": _pc_state(hb, states.get("user_active"), bool(chips) or (count or 0) >= 1),
                    "inference_ready": states.get("inference_ready") if isinstance(states.get("inference_ready"), bool) else None,
                    "last_heartbeat": (d.get("last_seen") or {}).get("heartbeat") or None,
                    "gpus": gpus, "gpu_reported": bool(gpus),
                    "models_count": len(models) if d.get("models_collected") is True or models else None,
                    "models_status": status if status in ("verified", "stale", "reported", "offline") else "not_collected",
                    "models_read_at": _num(d.get("model_inventory_at")),
                    "models_age_s": round(_num(d.get("model_inventory_age_s")), 1) if _num(d.get("model_inventory_age_s")) is not None else None,
                    **_loaded_view(d, now),
                    "inflight_count": count, "inflight_source": source, "inflight_unmatched": unmatched, "inflight": chips})
    online_of = dict(roster["controllers"])
    for r in running:       # a controller named only by routes still gets its row: its requests never go to "device not reported"
        if r["site"] and r["site"] not in online_of:
            online_of[r["site"]] = None
    sites = []
    for name, online in online_of.items():
        members = [p for p in pcs if p["site"] == name]
        through = [r for r in routes if r["site"] == name]
        unnamed = sorted((r for r in running if r["site"] == name and not r["pc"]), key=lambda r: r["started_at"] or r["ts"], reverse=True)
        load = (site_load or {}).get(name) or {}
        on_pcs = sum(len(p["inflight"]) for p in members)
        booked = _count(load.get("inflight_count"))
        if booked is None and route_feed:
            booked = len(unnamed) + on_pcs          # no booking count from the front: what the route events show
        sites.append({"name": name, "online": online, "pcs_total": len(members),
                      "booked_count": booked, "slots": _count(load.get("slots")),
                      "pcs_online": sum(1 for p in members if p["online"]),
                      "pcs_reported": sum(1 for p in members if p["reported"]),
                      "inflight_count": len(unnamed) if route_feed else None,
                      "inflight": [_chip(r, now) for r in unnamed] if route_feed else [],
                      "last_route": _last_route(through)})
    return pcs, sites


def _sum_or_none(values: list) -> Any:
    return None if any(not isinstance(v, int) or isinstance(v, bool) for v in values) else sum(values)


def _build_machines(out_hosts: list) -> list:
    """One entry per physical machine; aggregates are None as soon as one member is not collected."""
    groups: dict = {}
    for h in out_hosts:
        groups.setdefault(h["machine_key"], []).append(h)
    machines = []
    for key, members in groups.items():
        states = [m["state"] for m in members]
        if any(st is None for st in states):
            state = None
        elif len(set(states)) == 1:
            state = states[0]
        else:
            state = "degraded"
        machines.append({"key": key, "name": members[0]["machine"], "kind": "server", "state": state,
                         "hosts": [m["name"] for m in members],
                         "slots": _sum_or_none([m["slots"] for m in members]),
                         "inflight_count": _sum_or_none([m["inflight_count"] for m in members]),
                         "queue_depth": _sum_or_none([m["queue_depth"] for m in members]),
                         "completed": _sum_completed([m.get("completed") for m in members])})
    return machines


def build(db_path: str, collected: dict, name_of: Callable, *, limit: int = 40, now: Optional[float] = None) -> dict:
    """Assemble the JSON payload from collect() output plus the events SQLite."""
    now = now if now is not None else time.time()
    limit = max(1, min(int(limit), 200))
    name_of = safe_names(name_of)
    hosts = collected.get("hosts") or []
    device_names = {h["device_id"]: h["name"] for h in hosts if h.get("device_id")}
    decisions = read_decisions(db_path, name_of, limit, now)
    try:
        raw_routes, route_feed = read_routes(db_path, now, strict=True), True
    except Exception:
        raw_routes, route_feed = [], False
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

    roster = _pc_roster(collected.get("devices"))
    pc_by_key, site_by_key, pc_by_site = {}, {}, {}
    for e in roster["pcs"]:
        for k in (e["id"], e["name"]):
            pc_by_key.setdefault(k, e)
            pc_by_site.setdefault((e["site"], k), e)
    for name in roster["controllers"]:
        site_by_key["controller:" + name] = site_by_key["server:" + name] = name
    for r in routes:
        _attribute(r, pc_by_key, site_by_key, pc_by_site)
    _attribute_by_busy_state(routes, roster)
    _revive_booked(routes, hosts)

    running = [r for r in routes if r["state"] in ("routed", "started") and not r["stale"] and not r["pc"] and not r["site"]]
    by_device: dict = {}
    for r in running:
        by_device.setdefault(r["device"], []).append(r)
    counts = completed_counts(db_path, now)
    out_hosts = []
    for h in hosts:
        chips_src = sorted(by_device.pop(h["device_id"], []) if h["device_id"] else [], key=lambda r: r["started_at"] or r["ts"], reverse=True)
        count = h.get("inflight_count")
        confirmed = isinstance(count, int)
        if confirmed:
            chips_src = chips_src[:count]
        chips = [_chip(r, now) for r in chips_src]
        out_hosts.append({"name": h["name"], "device_id": h["device_id"], "state": h["state"], "slots": h["slots"],
                          "inflight_count": count, "queue_depth": h["queue_depth"], "route": h["route"],
                          "booked_at": h["booked_at"], "inflight": chips,
                          "machine": h.get("machine") or h["name"],
                          "machine_key": h.get("machine_key") or "solo:" + str(h["name"]),
                          "gpu_index": h.get("gpu_index"),
                          "completed": _completed_for(counts, ("devices", h["device_id"])) if h["device_id"] else None,
                          "inflight_unmatched": max(0, count - len(chips)) if confirmed else None})
    unattributed = [{"request_id": r["request_id"], "short_id": r["short_id"], "model": r["model"], "state": r["state"],
                     "device_reported": bool(r["device"]),
                     "device": r["device_name"] or r["device"], "started_at": r["started_at"] or r["ts"],
                     "elapsed_s": round(max(0.0, now - (r["started_at"] or r["ts"])), 1)}
                    for rows in by_device.values() for r in rows]
    pcs, sites = _build_pcs(roster, routes, now, route_feed, collected.get("site_load"))
    for p in pcs:
        p["completed"] = _completed_for(counts, ("pcs", p["name"]), ("devices", p["name"]), ("devices", p["id"]))
    return {"ts": now, "sample": False,
            "completed_window": {"source": "route events (finished / error), grouped per device and per PC, cached",
                                 "today_start": counts["today_start"] if counts else None, "collected": counts is not None},
            "collected": {"queue": waiters is not None, "inflight_counts": any(isinstance(h.get("inflight_count"), int) for h in hosts),
                          "pcs": roster["collected"]},
            "queue": {"source": source, "depth": len(entries), "entries": entries[:100],
                      "limits": collected.get("limits"), "counters": collected.get("counters"),
                      "wait_s_last_500": collected.get("wait_s_last_500")},
            "hosts": out_hosts, "machines": _build_machines(out_hosts), "pcs": pcs, "sites": sites,
            "totals": _totals(out_hosts, sites),
            "unattributed_inflight": unattributed,
            "routes": [r for r in routes if r["state"] in ("finished", "error", "routed", "started") and not r["stale"]][:80],
            "not_reported": [{"request_id": r["request_id"], "short_id": r["short_id"], "model": r["model"], "last_state": r["state"],
                              "site": r["site"], "device_reported": bool(r["device"]) and not (r["site"] and not r["pc"]),
                              "device": r["device_name"] or r["device"],
                              "last_event_at": r["ts"], "age_s": round(max(0.0, now - r["ts"]), 1),
                              "outcome": "not_reported"} for r in routes if r["stale"]][:30],
            "decisions": decisions,
            "not_collected": NOT_COLLECTED}
