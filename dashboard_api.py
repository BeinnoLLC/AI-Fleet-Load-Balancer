"""Read-only data for the fleet dashboard (/gpu, /gpu/overview, /gpu/feed).

Everything here is observational: it reads the events SQLite log through its
own read-only connection, the in-memory monitor/health/queue state the front
already keeps, and each host's /api/ps. Nothing feeds back into routing.

Cost control: the events DB holds hundreds of thousands of rows, so every query
is bounded by a time window on the ts index (``+kind`` keeps SQLite from
choosing the much less selective kind index), heavy aggregates are cached for
STATS_TTL seconds, and callers run them in a worker thread so the event loop
that proxies inference never waits on the dashboard.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import sqlite3
import subprocess
import threading
import time
from datetime import datetime
from typing import Callable, Optional

STATS_TTL = 15.0      # s — model/fleet aggregates over 24 h
FEED_TTL = 1.0        # s — filtered events list
PS_TTL = 8.0          # s — per-host /api/ps detail
WATCHDOG_TTL = 120.0  # s — journalctl count
WATCHDOG_TAG = "ollama-front-watchdog"

_CTX_SUFFIX = re.compile(r"-ctx\d+k$")

# Feed categories -> SQL predicate (always combined with a ts lower bound).
FEED_CATS = {
    "test": "(+kind='test')",
    "yield": "(+kind='routing' AND chosen_upstream='yield')",
    "failover": "(+kind='routing' AND chosen_upstream='failover')",
    "circuit": "(+kind='health')",
    "shed": "(+kind='routing' AND chosen_upstream IN ('shed','refused'))",
    "error": "(+kind='error')",
    "lease": "(+kind='gpu_lease')",
    "request": "(+kind='request')",
    "route": "(+kind='route')",
}
DEFAULT_FEED = ("test", "yield", "failover", "circuit", "shed", "error", "lease", "route")


def model_key(name: Optional[str]) -> Optional[str]:
    """Same normalisation as fleet_lb.model_key: ctx variants fold into one row."""
    if not name:
        return None
    n = _CTX_SUFFIX.sub("", str(name).strip())
    return n if ":" in n else f"{n}:latest"


def _pct(sorted_vals: list, p: float):
    if not sorted_vals:
        return None
    return sorted_vals[min(len(sorted_vals) - 1, int(p * len(sorted_vals)))]


def _midnight_ts(now: float) -> float:
    d = datetime.fromtimestamp(now)
    return d.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


def _feed_category(kind: str, up: Optional[str], why: str) -> str:
    if kind == "health" and up == "model_stats":
        return "stats"
    if kind == "health":
        if "-> down" in why:
            return "circuit_open"
        if "-> up" in why:
            return "circuit_close"
        return "circuit"
    if kind == "routing":
        if up == "yield":
            return "resume" if why.startswith("resume") else ("unload" if why.startswith("unloaded") else "yield")
        if up in ("shed", "refused"):
            return up
        return up or "routing"
    if kind == "gpu_lease":
        return "lease"
    return kind


def route_event(events, request_id, model, state, *, device=None, gpu_index=None,
                queued_at=None, started_at=None, finished_at=None, latency_ms=None,
                wait_ms=None, fallback_from=None, pc=None, offload=False):
    """Only callers at actual routing lifecycle boundaries emit these records."""
    now = time.time()
    if not isinstance(gpu_index, (int, str)) or isinstance(gpu_index, bool):
        gpu_index = None
    finished_at = finished_at or (now if state in ('finished', 'error') else None)
    if wait_ms is None and queued_at is not None and started_at is not None:
        wait_ms = round(max(0, started_at - queued_at) * 1000, 1)
    if latency_ms is None and started_at is not None and finished_at is not None:
        latency_ms = round(max(0, finished_at - started_at) * 1000, 1)
    data = dict(request_id=request_id, model=model, state=state, device=device,
                gpu_index=gpu_index, queued_at=queued_at or now if state == 'queued' else queued_at,
                started_at=started_at, finished_at=finished_at,
                latency_ms=latency_ms, wait_ms=wait_ms, fallback_from=fallback_from)
    if isinstance(pc, str) and pc:
        data['pc'] = pc[:64]
    if offload:
        data['offload'] = True   # placement mode: part of the model runs from system RAM
    events.log('route', model=model, why=json.dumps(data), duration_ms=latency_ms)


# A route that logged queued/routed/started but never finished or errored is shown as "outcome not
# reported" after this long instead of running forever (10 min default).
def _route_expire_s(default: float = 600.0) -> float:
    try:
        v = float(os.environ.get("FLEET_ROUTE_EXPIRE_S", default))
    except (TypeError, ValueError):
        return default
    return v if v > 0 and v != float("inf") else default


ROUTE_EXPIRE_S = _route_expire_s()


def route_fields(eid, ts, kind, why, status, duration):
    try:
        trace = json.loads(why or '{}')
        if not isinstance(trace, dict):
            trace = {}
    except (ValueError, TypeError):
        trace = {}
    actual = trace.get('actual') or {}
    return dict(request_id=trace.get('request_id', str(eid)),
                **({'offload': True} if trace.get('offload') is True else {}),
                state=trace.get('state') if kind == 'route' else ('finished' if status and 200 <= status < 400 else 'error') if kind in ('request', 'test', 'error') else None,
                device=trace.get('device') or actual.get('device'),
                gpu_index=trace.get('gpu_index', actual.get('gpu')),
                queued_at=trace.get('queued_at'),
                started_at=trace.get('started_at'),
                finished_at=trace.get('finished_at', ts if kind in ('request', 'test', 'error') else None),
                latency_ms=trace.get('latency_ms', duration), wait_ms=trace.get('wait_ms'),
                fallback_from=trace.get('fallback_from'), pc=trace.get('pc'))


class DashboardData:
    def __init__(self, db_path: str):
        self.db_path = db_path
        self._lock = threading.Lock()
        self._stats: tuple[float, dict] = (0.0, {})
        self._feed: dict = {}
        self._watchdog: tuple[float, Optional[int]] = (0.0, None)
        self._ps: dict[str, tuple[float, list]] = {}
        self._ps_lock = asyncio.Lock()

    # ------------------------------------------------------------ sqlite
    def _conn(self) -> sqlite3.Connection:
        c = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True, timeout=2.0)
        c.execute("PRAGMA query_only=1")
        return c

    # ------------------------------------------------------------ stats
    def stats(self, name_of: Callable[[Optional[str]], str]) -> dict:
        """Fleet + per-model + per-host aggregates over 24 h. Cached STATS_TTL s; blocking (run in a thread)."""
        now = time.time()
        ts, cached = self._stats
        if cached and now - ts < STATS_TTL:
            return cached
        with self._lock:  # one computation at a time; late callers reuse it
            ts, cached = self._stats
            if cached and time.time() - ts < STATS_TTL:
                return cached
            try:
                out = self._compute_stats(name_of)
            except Exception as exc:  # a locked/missing DB must not break the page
                out = {"error": f"{type(exc).__name__}: {exc}", "fleet": {}, "models": [], "hosts": {}}
            out["watchdog_restarts_today"] = self._watchdog_restarts()
            self._stats = (time.time(), out)
            return out

    def _compute_stats(self, name_of) -> dict:
        t0 = time.monotonic()
        now = time.time()
        since24, since15, since60 = now - 86400, now - 900, now - 3600
        midnight = _midnight_ts(now)
        c = self._conn()
        try:
            reqs = c.execute(
                "SELECT ts, kind, model, chosen_upstream, status, duration_ms FROM events "
                "WHERE ts>=? AND +kind IN ('request','error')", (since24,)).fetchall()
            special = c.execute(
                "SELECT ts, kind, chosen_upstream, why, model FROM events WHERE ts>=? AND "
                "(+kind IN ('health','gpu_lease') OR (+kind='routing' AND chosen_upstream IN "
                "('yield','failover','shed','refused')))", (since24,)).fetchall()
            last_route = c.execute(
                "SELECT ts, chosen_upstream, model, why FROM events WHERE ts>=? AND +kind='routing' "
                "AND chosen_upstream NOT IN ('yield','failover','shed','refused') "
                "ORDER BY id DESC LIMIT 1", (since60,)).fetchone()
        finally:
            c.close()

        nb = 48  # 30-min buckets over 24 h
        trend = {"requests": [0] * nb, "errors": [0] * nb, "sheds": [0] * nb}
        minute = {"requests": [0] * 60, "errors": [0] * 60}

        def bucket(t):
            return min(nb - 1, max(0, int((t - since24) // 1800)))

        def is_ok(kind, status):
            return kind == "request" and status is not None and 200 <= status < 300

        models: dict[str, dict] = {}
        matrix: dict[tuple, dict] = {}  # (model_key, host name) -> success counts over 24 h
        hosts: dict[str, dict] = {}
        fleet = {"requests_today": 0, "errors_today": 0, "requests_24h": 0, "errors_24h": 0,
                 "requests_15m": 0, "errors_15m": 0, "requests_60m": 0}

        def mrow(k):
            return models.setdefault(k, {"model": k, "n15": 0, "e15": 0, "n24": 0, "e24": 0,
                                         "codes15": {}, "codes24": {}, "lat15": [], "lat24": [],
                                         "hosts": {}, "last_ts": 0.0, "shed15": 0, "shed24": 0})

        for t, kind, model, up, status, dur in reqs:
            ok = is_ok(kind, status)
            err = not ok
            b = bucket(t)
            trend["requests"][b] += 1
            fleet["requests_24h"] += 1
            if err:
                trend["errors"][b] += 1
                fleet["errors_24h"] += 1
            if t >= midnight:
                fleet["requests_today"] += 1
                fleet["errors_today"] += err
            recent = t >= since15
            if recent:
                fleet["requests_15m"] += 1
                fleet["errors_15m"] += err
            if t >= since60:
                fleet["requests_60m"] += 1
                mi = min(59, max(0, int((t - since60) // 60)))
                minute["requests"][mi] += 1
                minute["errors"][mi] += err
            if status is None:
                code = "proxy"          # proxy failure before any status
            elif kind == "error" and 200 <= status < 300:
                code = "cut"            # headers were 200 but the stream never completed
            else:
                code = str(status)
            hn = name_of(up)
            h = hosts.setdefault(hn, {"n15": 0, "e15": 0, "n24": 0, "e24": 0, "lat15": []})
            h["n24"] += 1
            h["e24"] += err
            if recent:
                h["n15"] += 1
                h["e15"] += err
                if ok and dur:
                    h["lat15"].append(dur)
            k = model_key(model)
            if not k:
                continue
            m = mrow(k)
            m["n24"] += 1
            m["last_ts"] = max(m["last_ts"], t)
            m["hosts"][hn] = m["hosts"].get(hn, 0) + 1
            cell = matrix.setdefault((k, hn), {"n": 0, "ok": 0, "n1h": 0, "ok1h": 0, "n15": 0, "e15": 0,
                                               "codes": {}, "last_ts": 0.0, "last_ok_ts": None,
                                               "last_err_ts": None, "lat": []})
            cell["n"] += 1
            cell["ok"] += ok
            cell["last_ts"] = max(cell["last_ts"], t)
            if ok:
                cell["last_ok_ts"] = max(cell["last_ok_ts"] or 0.0, t)
            else:
                cell["last_err_ts"] = max(cell["last_err_ts"] or 0.0, t)
                cell["codes"][code] = cell["codes"].get(code, 0) + 1
            if t >= since60:
                cell["n1h"] += 1
                cell["ok1h"] += ok
            if recent:
                cell["n15"] += 1
                cell["e15"] += err
            if ok and dur:
                cell["lat"].append(dur)
            if err:
                m["e24"] += 1
                m["codes24"][code] = m["codes24"].get(code, 0) + 1
            elif dur:
                m["lat24"].append(dur)
            if recent:
                m["n15"] += 1
                if err:
                    m["e15"] += 1
                    m["codes15"][code] = m["codes15"].get(code, 0) + 1
                elif dur:
                    m["lat15"].append(dur)

        counts_today = {"failovers": 0, "yields": 0, "resumes": 0, "sheds": 0, "refused": 0,
                        "circuit_opens": 0, "leases": 0}
        counts_24h = dict(counts_today)
        for t, kind, up, why, model in special:
            cat = _feed_category(kind, up, why or "")
            key = {"failover": "failovers", "yield": "yields", "resume": "resumes", "shed": "sheds",
                   "refused": "refused", "circuit_open": "circuit_opens", "lease": "leases"}.get(cat)
            if cat in ("shed", "refused"):
                trend["sheds"][bucket(t)] += 1
                k = model_key(model)
                if k:
                    m = mrow(k)
                    m["shed24"] += 1
                    if t >= since15:
                        m["shed15"] += 1
            if key:
                counts_24h[key] += 1
                if t >= midnight:
                    counts_today[key] += 1

        model_rows = []
        for m in models.values():
            l15, l24 = sorted(m.pop("lat15")), sorted(m.pop("lat24"))
            m["rpm_15m"] = round(m["n15"] / 15.0, 2)
            m["err_pct_15m"] = round(100.0 * m["e15"] / m["n15"], 1) if m["n15"] else None
            m["err_pct_24h"] = round(100.0 * m["e24"] / m["n24"], 1) if m["n24"] else None
            m["lat_p50_ms_15m"], m["lat_p95_ms_15m"] = _pct(l15, .5), _pct(l15, .95)
            m["lat_p50_ms_24h"], m["lat_p95_ms_24h"] = _pct(l24, .5), _pct(l24, .95)
            m["hosts"] = dict(sorted(m["hosts"].items(), key=lambda kv: -kv[1]))
            model_rows.append(m)
        model_rows.sort(key=lambda m: (-m["n15"], -m["n24"], m["model"]))

        matrix_rows = []
        for (mk, hn), cell in matrix.items():
            lat = sorted(cell.pop("lat"))
            matrix_rows.append({"model": mk, "host": hn, **cell,
                                "success_pct": round(100.0 * cell["ok"] / cell["n"], 1) if cell["n"] else None,
                                "success_pct_1h": round(100.0 * cell["ok1h"] / cell["n1h"], 1) if cell["n1h"] else None,
                                "rpm_15m": round(cell["n15"] / 15.0, 2),
                                "lat_p50_ms": _pct(lat, .5), "lat_p95_ms": _pct(lat, .95)})

        host_rows = {}
        for hn, h in hosts.items():
            lat = sorted(h.pop("lat15"))
            h["err_pct_15m"] = round(100.0 * h["e15"] / h["n15"], 1) if h["n15"] else None
            h["err_pct_24h"] = round(100.0 * h["e24"] / h["n24"], 1) if h["n24"] else None
            h["lat_p50_ms_15m"] = _pct(lat, .5)
            host_rows[hn] = h

        f = fleet
        f["err_pct_24h"] = round(100.0 * f["errors_24h"] / f["requests_24h"], 1) if f["requests_24h"] else None
        f["err_pct_15m"] = round(100.0 * f["errors_15m"] / f["requests_15m"], 1) if f["requests_15m"] else None
        f["rpm_15m"] = round(f["requests_15m"] / 15.0, 2)
        lr = None
        if last_route:
            lr = {"ts": last_route[0], "host": name_of(last_route[1]), "model": last_route[2],
                  "why": (last_route[3] or "")[:240]}
        return {"generated_at": now, "compute_ms": round((time.monotonic() - t0) * 1000, 1),
                "fleet": f, "today": counts_today, "last_24h": counts_24h,
                "trend_30m_24h": trend, "per_minute_60m": minute, "last_route": lr,
                "models": model_rows, "hosts": host_rows, "matrix_24h": matrix_rows}

    # ------------------------------------------------------------ feed
    def gpu_outcomes(self, devices, hosts, name_of):
        now = time.time()
        signature = tuple((d["id"], tuple(g.get("index") for g in d["gpus"])) for d in devices)
        key = ("gpu_outcomes", signature)
        hit = self._feed.get(key)
        if hit and now - hit[0] < STATS_TTL:
            return hit[1]
        counts = {(d["id"], g["index"]): [0, 0] for d in devices for g in d["gpus"] if g.get("index") is not None}
        by_host = {}
        for d in devices:
            if d.get("controller") or d["kind"] == "controller":
                continue
            h = next((h for h in hosts if h.get("name") == d["host_label"]), {})
            indices = [g["index"] for g in d["gpus"] if g.get("index") is not None]
            index = h.get("gpu_index")
            if index is None and len(indices) == 1:
                index = indices[0]
            if (d["id"], index) in counts:
                by_host[d["host_label"]] = (d["id"], index)
        try:
            c = self._conn()
            try:
                rows = c.execute("SELECT kind, chosen_upstream, status, why, path FROM events WHERE ts>=? "
                                 "AND +kind IN ('request','error','test')", (now - 86400,)).fetchall()
            finally:
                c.close()
        except sqlite3.Error:
            rows = []
        for kind, upstream, status, why, path in rows:
            if kind != "test" and path not in ("/api/generate", "/api/chat", "/api/embed", "/api/embeddings", "/v1/chat/completions", "/v1/completions", "/v1/embeddings", "/v1/responses"):
                continue
            target = None
            if kind == "test":
                try:
                    actual = json.loads(why or "{}").get("actual") or {}
                    if actual.get("confirmed") is True:
                        target = (actual.get("device"), actual.get("gpu"))
                        if not isinstance(target[1], (int, str, type(None))):
                            target = None
                except (ValueError, TypeError, AttributeError):
                    pass
            elif upstream:
                target = by_host.get(name_of(upstream))
            if target not in counts or (status is None and kind != "error"):
                continue
            counts[target][0] += 1
            counts[target][1] += int(kind != "error" and status is not None and 200 <= status < 300)
        out = {identity: {} for identity, _ in counts}
        for (identity, index), (samples, successes) in counts.items():
            out[identity][str(index)] = {"samples": samples, "successes": successes,
                "success_rate": round(100 * successes / samples, 1) if samples else None,
                "window": "24h", "since": now - 86400, "until": now}
        self._feed[key] = (now, out)
        return out

    def feed(self, cats: list[str], hours: float, limit: int, q: str,
             name_of: Callable[[Optional[str]], str]) -> dict:
        cats = [c for c in cats if c in FEED_CATS] or list(DEFAULT_FEED)
        hours = max(0.1, min(float(hours), 168.0))
        limit = max(1, min(int(limit), 500))
        q = (q or "").strip()[:80]
        key = (tuple(sorted(cats)), hours, limit, q)
        now = time.time()
        hit = self._feed.get(key)
        if hit and now - hit[0] < FEED_TTL:
            return hit[1]
        sql = ("SELECT id, ts, kind, model, chosen_upstream, why, status, duration_ms, client, path "
               "FROM events WHERE ts>=? AND (" + " OR ".join(FEED_CATS[c] for c in cats) + ")")
        args: list = [now - hours * 3600]
        if q:
            sql += " AND (IFNULL(model,'') LIKE ? OR IFNULL(why,'') LIKE ? OR IFNULL(chosen_upstream,'') LIKE ?)"
            like = f"%{q}%"
            args += [like, like, like]
        sql += " ORDER BY id DESC LIMIT ?"
        args.append(limit)
        try:
            c = self._conn()
            try:
                rows = c.execute(sql, args).fetchall()
            finally:
                c.close()
        except Exception as exc:
            return {"events": [], "error": f"{type(exc).__name__}: {exc}"}
        evs = []
        for (eid, ts, kind, model, up, why, status, dur, client, path) in rows:
            evs.append({"id": eid, "ts": ts, "kind": kind, "cat": _feed_category(kind, up, why or ""),
                        "model": model, "host": name_of(up) if up and "://" in up else None,
                        "upstream": up, "why": why, "status": status, "duration_ms": dur,
                        "client": client, "path": path,
                        **route_fields(eid, ts, kind, why, status, dur)})
        out = {"events": evs, "cats": cats, "hours": hours}
        if len(self._feed) > 64:
            self._feed.clear()
        self._feed[key] = (now, out)
        return out

    def routing_live(self, slots_total=None) -> dict:
        """Latest real transition per request, with a short completed trail."""
        now = time.time()
        try:
            c = self._conn()
            try:
                rows = c.execute(
                    "SELECT id,ts,model,why,duration_ms FROM events "
                    "WHERE ts>=? AND kind='route' ORDER BY id DESC LIMIT 4000",
                    (now - 3600,)).fetchall()
            finally:
                c.close()
        except Exception as exc:
            return {"queued": [], "active": [], "recent": [], "expired": [], "slots_total": slots_total,
                    "transitions": [],
                    "error": f"{type(exc).__name__}: {exc}"}
        latest = {}
        transitions = []
        for eid, ts, model, why, duration in rows:
            item = {"id": eid, "ts": ts, "kind": "route", "model": model,
                    **route_fields(eid, ts, "route", why, None, duration)}
            if len(transitions) < 400:
                transitions.append(item)
            if item["request_id"] not in latest:
                latest[item["request_id"]] = item
        ordered = list(latest.values())
        expired = [e for e in ordered if e["state"] in ("queued", "routed", "started") and now - e["ts"] > ROUTE_EXPIRE_S]
        dead = {id(e) for e in expired}
        ordered = [e for e in ordered if id(e) not in dead]
        queued = sorted((e for e in ordered if e["state"] == "queued"),
                        key=lambda e: e.get("queued_at") or e["ts"])
        active = sorted((e for e in ordered if e["state"] in ("routed", "started")),
                        key=lambda e: e.get("queued_at") or e["ts"])
        recent = [e for e in ordered if e["state"] in ("finished", "error")][:80]
        return {"queued": queued, "active": active, "recent": recent, "expired": expired[:50],
                "transitions": transitions, "slots_total": slots_total}

    def events_history(self, *, page=1, limit=50, event_type="", severity="",
                       device="", gpu="", model="", q="", since=None, until=None) -> dict:
        """Paginated SQLite history. Filters are applied before LIMIT."""
        page = max(1, int(page))
        limit = max(1, min(int(limit), 500))
        conditions = ["kind!='gpu_ingest'"]
        args = []
        if event_type:
            kinds = {"ops": ("health", "routing", "gpu_lease"),
                     "routing": ("route", "routing", "request"),
                     "test": ("test",), "error": ("error",),
                     "fallback": ("route",)}.get(event_type)
            if kinds:
                conditions.append("kind IN (" + ",".join("?" for _ in kinds) + ")")
                args.extend(kinds)
            if event_type == "fallback":
                conditions.append("json_valid(why) AND json_extract(why,'$.fallback_from') IS NOT NULL")
        if severity:
            conditions.append({"error": "(kind='error' OR status>=400)",
                               "warning": "(kind='routing' OR kind='gpu_lease')",
                               "info": "(status IS NULL OR status<400)"}.get(severity, "1=1"))
        if device:
            conditions.append("(chosen_upstream=? OR (json_valid(why) AND (json_extract(why,'$.device')=? OR json_extract(why,'$.actual.device')=? OR json_extract(why,'$.selected.device')=?)))")
            args.extend([device] * 4)
        if gpu != "":
            conditions.append("json_valid(why) AND (CAST(json_extract(why,'$.gpu_index') AS TEXT)=? OR CAST(json_extract(why,'$.actual.gpu') AS TEXT)=?)")
            args.extend([str(gpu)] * 2)
        if model:
            conditions.append("model=?")
            args.append(model)
        if q:
            conditions.append("(model LIKE ? OR why LIKE ? OR chosen_upstream LIKE ? OR path LIKE ?)")
            args.extend([f"%{q[:100]}%"] * 4)
        if since is not None:
            conditions.append("ts>=?")
            args.append(float(since))
        if until is not None:
            conditions.append("ts<=?")
            args.append(float(until))
        where = " WHERE " + " AND ".join(conditions)
        c = self._conn()
        try:
            count = c.execute("SELECT COUNT(*) FROM events" + where, args).fetchone()[0]
            rows = c.execute("SELECT id,ts,kind,model,chosen_upstream,why,status,duration_ms,client,path "
                             "FROM events" + where + " ORDER BY ts DESC,id DESC LIMIT ? OFFSET ?",
                             [*args, limit, (page - 1) * limit]).fetchall()
        finally:
            c.close()
        events = [{"id": eid, "ts": ts, "kind": kind,
                   "cat": _feed_category(kind, up, why or ""), "model": model,
                   "upstream": up, "why": why, "status": status,
                   "duration_ms": dur, "client": client, "path": path,
                   **route_fields(eid, ts, kind, why, status, dur)}
                  for eid, ts, kind, model, up, why, status, dur, client, path in rows]
        return {"events": events, "total": count, "page": page, "limit": limit,
                "pages": (count + limit - 1) // limit}

    # ------------------------------------------------------------ watchdog
    def _watchdog_restarts(self) -> Optional[int]:
        now = time.time()
        ts, val = self._watchdog
        if now - ts < WATCHDOG_TTL:
            return val
        val = None
        try:
            p = subprocess.run(["journalctl", "-t", WATCHDOG_TAG, "--since", "today", "-o", "cat",
                                "--no-pager", "-q"], capture_output=True, text=True, timeout=3)
            if p.returncode == 0:
                val = sum(1 for ln in p.stdout.splitlines() if "restarting" in ln)
        except Exception:
            val = None
        self._watchdog = (now, val)
        return val

    # ------------------------------------------------------------ /api/ps
    async def loaded_models(self, client, targets: list) -> dict:
        """targets: [(key_url, base_url)] -> {key_url: [model dicts] | None}. Cached PS_TTL s, 2 s timeout each."""
        now = time.time()
        stale = [(k, b) for k, b in targets if now - self._ps.get(k, (0.0, None))[0] >= PS_TTL]
        if stale:
            async with self._ps_lock:
                stale = [(k, b) for k, b in stale if time.time() - self._ps.get(k, (0.0, None))[0] >= PS_TTL]

                async def one(k, b):
                    try:
                        r = await asyncio.wait_for(client.get(f"{b.rstrip('/')}/api/ps"), timeout=2.0)
                        r.raise_for_status()
                        rows = []
                        for m in (r.json() or {}).get("models") or []:
                            size = float(m.get("size") or 0)
                            vram = float(m.get("size_vram") or 0)
                            rows.append({"name": m.get("name") or m.get("model"),
                                         "size_gb": round(size / 1e9, 2), "vram_gb": round(vram / 1e9, 2),
                                         "gpu_pct": round(100.0 * vram / size, 1) if size else None,
                                         "expires_at": m.get("expires_at"),
                                         "context_length": m.get("context_length"),
                                         "params": (m.get("details") or {}).get("parameter_size"),
                                         "quant": (m.get("details") or {}).get("quantization_level")})
                        self._ps[k] = (time.time(), rows)
                    except Exception:
                        self._ps[k] = (time.time(), None)
                await asyncio.gather(*(one(k, b) for k, b in stale), return_exceptions=True)
        return {k: self._ps.get(k, (0.0, None))[1] for k, _ in targets}


def perf_summary(perf: dict, url: str) -> dict:
    """p50/p95 of first-byte latency and tok/s from FleetMonitor.perf (1 h window, per host)."""
    p = perf.get(url) or {}
    fb = sorted(v for _, v in list(p.get("fb_ms") or []))
    tk = sorted(v for _, v in list(p.get("tok_s") or []))
    return {"ttft_p50_ms": _pct(fb, .5), "ttft_p95_ms": _pct(fb, .95), "ttft_n": len(fb),
            "tok_s_p50": _pct(tk, .5), "tok_s_p95": _pct(tk, .95), "tok_s_n": len(tk)}


# ---------------------------------------------------------------------------- nodes
TUNNEL_SUFFIX = ".tunnel.fleet"
_SAFE_PC_KEYS = ("model_inventory_age_s", "model_inventory_source", "model_inventory_status", "model_inventory_at", "model_inventory_error", "node_id", "heartbeat_at", "inventory_at", "gizmo_at", "installer_ok", "model_inventory", "name", "ip", "online", "status", "yielded", "yield_reason", "yield_until", "vram_gb", "gpu",
                 "gpus", "models", "loaded", "agent", "version", "last_seen_s_ago", "user", "customer_active",
                 "gizmo", "gizmo_user", "installed", "ollama_ok", "slots", "inflight", "cpu_pct", "ram_used_mb", "ram_total_mb",
                 "pc_models_source", "pc_models_at", "pc_models_count", "pc_models_stored", "model_inventory_routing",
                 # build fields the site sends since e62c47a (were dropped here, so the hub showed them null for every PC)
                 "agent_hash", "ollama_version", "asset_sha", "models_path", "up_to_date",
                 "gpu_procs", "max_loaded_models")


def _host_of(url: Optional[str]) -> Optional[str]:
    if not url:
        return None
    return url.split("//", 1)[-1].split("/", 1)[0].rsplit(":", 1)[0] or None


def _pc_row(p: dict, site: str, received=None) -> dict:
    """One machine behind a site controller, from the tunnel state frame (tolerant of missing fields)."""
    r = {k: p.get(k) for k in _SAFE_PC_KEYS if k in p}
    from device_tests import pc_inventory_age
    r["model_inventory_age_s"] = pc_inventory_age({**p, "_model_inventory_received_monotonic": received})
    gpus = p.get("gpus") or []
    if not r.get("gpu") and gpus:
        r["gpu"] = gpus[0].get("name") if isinstance(gpus[0], dict) else str(gpus[0])
    models = p.get("models") if isinstance(p.get("models"), list) else []
    if "model_inventory" not in r:
        r["model_inventory"] = p.get("models")
    r["models"] = [m.get("name") if isinstance(m, dict) else str(m) for m in models][:60]
    r.setdefault("name", "?")
    r["site"] = site
    r["kind"] = "pc"
    return r


def _git_head(repo: str):
    """HEAD commit of the checkout at repo, read from the .git files (no subprocess); None when it cannot be read."""
    try:
        gd = os.path.join(repo, ".git")
        if os.path.isfile(gd):                                   # a worktree: ".git" is a pointer file
            with open(gd) as f:
                gd = os.path.normpath(os.path.join(repo, f.read().split("gitdir:", 1)[1].strip()))
        with open(os.path.join(gd, "HEAD")) as f:
            head = f.read().strip()
        if not head.startswith("ref:"):
            return head if re.fullmatch(r"[0-9a-f]{40}", head) else None
        ref = head.split(":", 1)[1].strip()
        common = gd
        cd = os.path.join(gd, "commondir")
        if os.path.isfile(cd):
            with open(cd) as f:
                common = os.path.normpath(os.path.join(gd, f.read().strip()))
        for base in (gd, common):
            fp = os.path.join(base, ref)
            if os.path.isfile(fp):
                with open(fp) as f:
                    v = f.read().strip()
                return v if re.fullmatch(r"[0-9a-f]{40}", v) else None
        with open(os.path.join(common, "packed-refs")) as f:
            for line in f:
                if line.strip().endswith(" " + ref):
                    v = line.split()[0]
                    return v if re.fullmatch(r"[0-9a-f]{40}", v) else None
    except (OSError, IndexError, ValueError):
        pass
    return None


def _version_file(repo: str):
    try:
        with open(os.path.join(repo, "VERSION")) as f:
            return f.read().strip()[:40] or None
    except OSError:
        return None


# What this process is running: read once at import, i.e. when the front started (a later checkout does not change it).
_REPO = os.path.dirname(os.path.abspath(__file__))
RUNNING = {"commit": _git_head(_REPO), "version": _version_file(_REPO), "started_at": time.time()}


def _manifest(fst, channel):
    try:
        m = fst.manifest(channel) if fst is not None and channel else None
    except Exception:
        m = None
    return m if isinstance(m, dict) else {}


def _check_view(c):
    """A node's last update check / update, trimmed to what the Nodes page shows (no client address)."""
    if not isinstance(c, dict):
        return None
    out = {k: c.get(k) for k in ("ts", "result", "error", "version", "current", "from", "to", "reason") if c.get(k) is not None}
    for k, v in list(out.items()):
        if isinstance(v, str):
            out[k] = v[:120]
    return out or None


def home_release(row: dict, fst=None) -> dict:
    """Installed release / commit and last update check of a home host.

    The hub runs the checkout it publishes from: its commit is what this process started on. sonic and vulcan pull
    signed releases from their channel (home-<machine>); what they run is what they reported at their last update
    check, which the hub keeps in memory only, so it is None until the first check after a hub restart."""
    if row.get("is_self"):
        return {"role": "publisher", "channel": None, "installed": RUNNING["version"], "commit": RUNNING["commit"],
                "started_at": RUNNING["started_at"], "latest": None, "latest_commit": None, "last_check": None}
    name = str(row.get("machine") or row.get("name") or "")
    cands = ["home-" + name, "home-" + re.sub(r"[-_ ]?(g|gpu)\d+$", "", name, flags=re.IGNORECASE)]
    try:
        import fleet_update as fu
        known = [c for c in fu.CHANNELS if c.startswith(fu.HOME_PREFIX)]
    except Exception:
        known = []
    channel = next((c for c in cands if c in known), None)
    if channel is None:
        return {"role": "node", "channel": None, "installed": None, "commit": None, "latest": None, "latest_commit": None, "last_check": None}
    m = _manifest(fst, channel)
    chk = (getattr(fst, "home_checks", None) or {}).get(channel) if fst is not None else None
    installed = (chk or {}).get("current")
    return {"role": "node", "channel": channel, "installed": installed,
            "commit": m.get("commit") if installed and installed == m.get("version") else None,
            "latest": m.get("version"), "latest_commit": m.get("commit"), "last_check": _check_view(chk)}


def site_release(n: dict, fst=None) -> dict:
    """Installed release and last update check of a site controller, as its heartbeat reports them."""
    m = _manifest(fst, n.get("channel"))
    installed = n.get("version")
    return {"role": "site", "channel": n.get("channel"), "installed": installed,
            "commit": m.get("commit") if installed and installed == m.get("version") else None,
            "latest": m.get("version"), "latest_commit": m.get("commit"),
            "last_check": _check_view(n.get("last_check")), "last_update": _check_view(n.get("last_update")),
            "previous": n.get("previous")}


def build_nodes(router_hosts: list, fst=None, tunnels=None) -> dict:
    """Every server connected to the fleet, read-only and without secrets.

    router_hosts: rows from /gpu/overview (home GPU hosts + any dynamic ones).
    fst: fleet_node.FleetState when FLEET_ROLE=hub (site controllers / registered nodes).
    tunnels: fleet_tunnel.Registry (live reverse tunnels and their latest state frames).
    """
    sessions = dict(getattr(tunnels, "sessions", {}) or {}) if tunnels is not None else {}
    home, tunnel_rows = [], {}
    for h in router_hosts:
        host = _host_of(h.get("url")) or ""
        row = {"kind": "host", "name": h.get("name"), "site": "home",
               "role": "hub" if h.get("is_self") else ("push" if h.get("mode") == "push" else "peer"),
               "secondary": h.get("secondary"), "state": h.get("state"), "online": h.get("online"),
               "yielded": h.get("yielded"), "yield_until": h.get("yield_until"), "yield_reason": h.get("yield_reason"),
               "presence": h.get("presence"), "retry_in_s": h.get("retry_in_s"), "last_error": h.get("last_error"),
               "last_seen_s_ago": h.get("last_seen_s_ago"), "ip": host, "gpus": h.get("gpus") or [],
               "loaded": [m.get("name") for m in (h.get("loaded") or [])], "models_count": h.get("models_count"),
               "inflight": h.get("inflight"), "slots": h.get("slots"), "version": None,
               "url": h.get("url"), "machine": h.get("machine"), "gpu_index": h.get("gpu_index"),
               "is_self": h.get("is_self"), "mode": h.get("mode")}
        if not host.endswith(TUNNEL_SUFFIX):
            row["release"] = home_release(row, fst)
        if host.endswith(TUNNEL_SUFFIX):
            tunnel_rows[host[: -len(TUNNEL_SUFFIX)]] = row
        else:
            home.append(row)
    sites = []
    reg_nodes = []
    try:
        reg_nodes = fst.nodes() if fst is not None else []
    except Exception:
        reg_nodes = []
    seen = set()
    for n in reg_nodes:
        name = n.get("name")
        if n.get("role") == "pc":
            continue  # PCs registered directly are listed under their site below when the frame names them
        seen.add(name)
        sess = sessions.get(name)
        st = (getattr(sess, "state", None) or {}) if sess else {}
        stats = n.get("stats") or {}
        mem = stats.get("mem_mb") or {}
        pcs = [_pc_row(p, name, getattr(sess, "state_received_monotonic", None)) for p in (st.get("nodes") or n.get("reachable_nodes") or []) if isinstance(p, dict)]
        tr = tunnel_rows.pop(name, None)
        sites.append({"kind": "site", "name": name, "site": name, "role": n.get("role") or "site-controller",
                      "status": n.get("status"), "online": n.get("online"), "tunnel": sess is not None,
                      "version": n.get("version") or st.get("version"), "channel": n.get("channel"),
                      "last_seen_s_ago": n.get("last_seen_s_ago"), "ip": _host_of(n.get("serve_url")),
                      "load": stats.get("load"), "uptime_s": stats.get("uptime_s"),
                      "mem_total_mb": mem.get("total"), "mem_available_mb": mem.get("available"),
                      "slots": st.get("slots"), "yielded": st.get("yielded"), "yield_reason": st.get("yield_reason"),
                      "yield_until": st.get("yield_until"),
                      "gpus": st.get("gpus") or [], "models": [m.get("name") if isinstance(m, dict) else str(m)
                                                               for m in (st.get("models") or [])][:60],
                      "release": site_release(n, fst),
                      "router": tr, "pcs": pcs})
    for name, sess in sessions.items():  # tunnel up but not (or no longer) in the registry view
        if name in seen:
            continue
        st = getattr(sess, "state", None) or {}
        sites.append({"kind": "site", "name": name, "site": name, "role": "site-controller", "status": "?",
                      "online": True, "tunnel": True, "version": st.get("version"), "gpus": st.get("gpus") or [],
                      "models": [m.get("name") if isinstance(m, dict) else str(m) for m in (st.get("models") or [])][:60],
                      "slots": st.get("slots"), "yielded": st.get("yielded"), "yield_reason": st.get("yield_reason"),
                      "router": tunnel_rows.pop(name, None),
                      "pcs": [_pc_row(p, name, getattr(sess, "state_received_monotonic", None)) for p in (st.get("nodes") or []) if isinstance(p, dict)]})
    for name, row in tunnel_rows.items():  # router knows a tunnel host but the hub registry is not mounted here
        sites.append({"kind": "site", "name": name, "site": name, "role": "site-controller", "status": None,
                      "online": row.get("online"), "tunnel": True, "router": row, "gpus": row.get("gpus"),
                      "models": row.get("loaded"), "pcs": []})
    sites.sort(key=lambda s: s["name"] or "")
    npcs = sum(len(s["pcs"]) for s in sites)
    return {"ts": time.time(), "hub_registry": fst is not None, "home": home, "sites": sites,
            "counts": {"home": len(home), "sites": len(sites), "pcs": npcs,
                       "online": sum(1 for h in home if h.get("online")) + sum(1 for s in sites if s.get("online"))
                       + sum(1 for s in sites for p in s["pcs"] if p.get("online"))}}
