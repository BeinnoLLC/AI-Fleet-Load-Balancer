"""Fleet badges and leaderboard: measured from events.db, persisted in a separate small SQLite file.

The events database is opened read-only (mode=ro). Ingestion is incremental by row id: request/error/
model_perf events, health_samples and test_runs are rolled up into hourly summary tables in badges.db
(fleet-state/badges.db by default) with one cursor per source, inside the same transaction as the
summaries, so re-running never counts a row twice. Badge rules (badges_catalog.py) are evaluated over
facts computed from those summaries; awards are INSERT OR IGNORE keyed by (badge, holder type, holder),
so a badge is awarded once and keeps its first earned_at. The very first run over the history marks
its awards as backfill (earned_at = that run, not the historical moment).

FACTS (per holder unless noted; request counting follows achievements.py / model_stats.classify):
    ok_all, fail_all, n_all, acc_all      completed / failed / counted requests, success % (all time)
    acc_24h/7d/30d, n_24h/7d/30d          same over the window (hour resolution)
    timeouts_7d, timeouts_30d             failed requests whose reason mentions a timeout
    best_streak                           most completed requests in a row without a failure
    comebacks, max_comeback_fail          3+ failures in a row followed by 20 successes in a row
    max_hour_ok, max_day_ok               most completed requests in one clock hour / local day
    busy_h_all, max_day_busy_h            successful generation time (sum of duration_ms), total / best day
    max_ok_s                              longest successful request, seconds
    night_ok, dawn_ok, weekend_ok         completed requests 00-05h, 05-08h, Sat+Sun (local time)
    night_dawn_min                        min(night_ok, dawn_ok)
    days_active, day_streak, full_day, full_days   activity by local day
    tok_s_p50, tok_s_max, tok_s_n         model_perf tok/s (0 < v <= 1500)
    ttft_p50, ttft_n                      model_perf time to first token, ms
    gpus_served (model), models_served (gpu/device)
    avail_24h/7d/30d, avail_n_*, avail_h_*   health_samples: online, inference not "not ready", no active user;
                                          avail_h_* = hours in the window with >= 180 samples (sample rate varies)
    avail_run_h                           consecutive hours each >= 95% available with >= 180 samples
    temp_loaded_max/avg, loaded_n, loaded_h   GPU samples with util >= 50% (loaded_h = sum of loaded share per hour)
    temp_max, temp_n, temp_h              all GPU samples with a temperature (temp_h = hours with one)
    tests_passed, tests_total, tests_rate, test_tok_s_best   test_runs
    fleet only: max_gpus_hour, max_devices_hour, max_models_day, medianet_ready_hour, home_share_7d, fleet_ok_7d
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import statistics
import threading
import time
from typing import Callable, Optional

import fleet_db
from model_stats import classify
import badges_catalog as cat

MAX_TOK_S = 1500.0
_SKIP_PATHS = ("/api/show", "/api/tags", "/api/ps", "/api/version", "/gpu/test")
_NOT_HOSTS = ("shed", "refused", "failover", "yield", "local_none", "local", "engine")
# Upstream URLs recorded before the current fleet_hosts.json names existed (or by the old .12 front).
_FALLBACK_NAMES = {
    "http://127.0.0.1:11435": "raider", "http://192.168.1.11:11434": "raider", "http://192.168.1.11:11435": "raider",
    "http://192.168.1.12:11434": "vulcan", "http://192.168.1.12:11444": "vulcan-g0",
    "http://192.168.1.12:11445": "vulcan-g1", "http://192.168.1.68:11435": "sonic", "http://192.168.1.83:11435": "sonic",
}
FACT_NAMES = frozenset("""ok_all fail_all n_all acc_all acc_24h acc_7d acc_30d n_24h n_7d n_30d timeouts_7d timeouts_30d
best_streak comebacks max_comeback_fail max_hour_ok max_day_ok busy_h_all max_day_busy_h max_ok_s night_ok dawn_ok
weekend_ok night_dawn_min days_active day_streak full_day full_days tok_s_p50 tok_s_max tok_s_n ttft_p50 ttft_n gpus_served
models_served avail_24h avail_7d avail_30d avail_n_24h avail_n_7d avail_n_30d avail_h_24h avail_h_7d avail_h_30d avail_run_h
temp_loaded_max temp_loaded_avg loaded_n loaded_h temp_max temp_n temp_h tests_passed tests_total tests_rate test_tok_s_best
max_gpus_hour max_devices_hour max_models_day medianet_ready_hour home_share_7d fleet_ok_7d""".split())
_PSEUDO_MODELS = ("strata",)  # the external fallback engine, not a model
WINDOWS = {"24h": 86400, "7d": 7 * 86400, "30d": 30 * 86400, "all": None}
BATCH = 50000
COMEBACK_FAILS = 3
COMEBACK_OKS = 20
AVAIL_HOUR_MIN = 180
MIN_RATE = 20
MIN_SPEED = 5
MIN_HEALTH_H = 3  # measured hours (>= 180 samples each) a device needs on the availability board

_SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS req_hour(hour INTEGER, htype TEXT, holder TEXT, ok INTEGER DEFAULT 0, fail INTEGER DEFAULT 0,
  neutral INTEGER DEFAULT 0, timeouts INTEGER DEFAULT 0, busy_ms REAL DEFAULT 0, max_ok_ms REAL DEFAULT 0,
  PRIMARY KEY(hour, htype, holder));
CREATE INDEX IF NOT EXISTS req_hour_holder ON req_hour(htype, holder);
CREATE TABLE IF NOT EXISTS pair(model TEXT, gpu TEXT, ok INTEGER, PRIMARY KEY(model, gpu));
CREATE TABLE IF NOT EXISTS perf(ts REAL, model TEXT, gpu TEXT, device TEXT, metric TEXT, value REAL);
CREATE INDEX IF NOT EXISTS perf_ts ON perf(ts);
CREATE TABLE IF NOT EXISTS streak(htype TEXT, holder TEXT, cur_ok INTEGER, best_ok INTEGER, cur_fail INTEGER,
  comebacks INTEGER, pending INTEGER, max_comeback_fail INTEGER, PRIMARY KEY(htype, holder));
CREATE TABLE IF NOT EXISTS health_hour(hour INTEGER, htype TEXT, holder TEXT, samples INTEGER DEFAULT 0,
  avail INTEGER DEFAULT 0, loaded INTEGER DEFAULT 0, loaded_temp_max REAL, loaded_temp_sum REAL DEFAULT 0,
  loaded_temp_n INTEGER DEFAULT 0, temp_max REAL, temp_n INTEGER DEFAULT 0, PRIMARY KEY(hour, htype, holder));
CREATE TABLE IF NOT EXISTS tests(htype TEXT, holder TEXT, passed INTEGER DEFAULT 0, total INTEGER DEFAULT 0,
  best_tok_s REAL, PRIMARY KEY(htype, holder));
CREATE TABLE IF NOT EXISTS awards(badge TEXT, htype TEXT, holder TEXT, earned_at REAL, evidence TEXT,
  PRIMARY KEY(badge, htype, holder));
CREATE INDEX IF NOT EXISTS awards_time ON awards(earned_at);
"""


def model_name(name: Optional[str]) -> Optional[str]:
    if not name:
        return None
    n = re.sub(r"(-(ctx)?\d+k)+$", "", str(name).strip())  # num_ctx variants (-32k, -32k-ctx64k) are one model
    n = n[:-7] if n.endswith(":latest") else n
    return None if n in _PSEUDO_MODELS else n


def resolve(url: Optional[str], name_of: Optional[Callable] = None):
    """(gpu, device) holder names for an upstream URL; None where the row cannot name one honestly."""
    u = (url or "").rstrip("/")
    if not u or u in _NOT_HOSTS or u == "strata":
        return None, None
    if ".tunnel." in u:  # the Medianet site controller does not say which PC answered
        return None, "medianet-site"
    n = name_of(u) if name_of else u
    if not n or n == u or n.startswith("http") or n in _NOT_HOSTS:  # unnamed, or "local" with no self name
        n = _FALLBACK_NAMES.get(u)
    if not n or n in _NOT_HOSTS:
        return None, None
    device = re.sub(r"-g\d+$", "", n)
    gpu = None if n == "vulcan" else n  # the pre-split .12 front used both GPUs: machine known, GPU not
    return gpu, device


def _health_holders(device_id: str, gpu_index):
    d = str(device_id or "")
    if not d or d.startswith("controller:"):
        return None, None
    d = d.split(":", 1)[1] if d.startswith("server:") else d
    return (d if gpu_index not in (None, "") else None), re.sub(r"-g\d+$", "", d)


def _lt(ts: float):
    return time.localtime(ts)


def _day(ts: float) -> str:
    return time.strftime("%Y-%m-%d", _lt(ts))


def _median(v):
    return round(statistics.median(v), 1) if v else None


class BadgeEngine:
    def __init__(self, events_db: str, badges_db: str, name_of: Optional[Callable] = None):
        self.events_db = events_db
        self.badges_db = badges_db
        self.name_of = name_of
        self._lock = threading.Lock()
        self.last_run: Optional[dict] = None
        if not fleet_db.postgres_enabled():
            d = os.path.dirname(os.path.abspath(badges_db))
            os.makedirs(d, exist_ok=True)
        with self._db() as c:
            c.executescript(_SCHEMA)

    # ------------------------------------------------------------------ connections
    def _db(self):
        c = fleet_db.connect("badges", self.badges_db, timeout=30)
        c.execute("PRAGMA busy_timeout=30000")
        return c

    def _src(self):
        return fleet_db.connect("events", self.events_db, readonly=True, timeout=10)

    @staticmethod
    def _meta(c, k, default=None):
        r = c.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
        return r[0] if r else default

    @staticmethod
    def _set_meta(c, k, v):
        c.execute("INSERT INTO meta(k, v) VALUES(?, ?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, str(v)))

    # ------------------------------------------------------------------ ingestion
    def ingest_events(self, src, max_batches: int = 10 ** 6) -> int:
        done = 0
        name_of = self.name_of
        for _ in range(max_batches):
            with self._db() as c:
                cur = int(self._meta(c, "events_id", 0))
                rows = src.execute(
                    "SELECT id, ts, kind, path, model, chosen_upstream, status, why, duration_ms FROM events "
                    "WHERE id > ? ORDER BY id LIMIT ?", (cur, BATCH)).fetchall()
                if not rows:
                    return done
                streaks = {(h, n): list(r) for h, n, *r in c.execute(
                    "SELECT htype, holder, cur_ok, best_ok, cur_fail, comebacks, pending, max_comeback_fail FROM streak")}
                hours: dict = {}
                pairs: dict = {}
                perf = []
                for rid, ts, kind, path, model, up, status, why, dur in rows:
                    if kind == "model_perf":
                        m = model_name(model)
                        try:
                            data = json.loads(why or "{}") or {}
                        except (ValueError, TypeError):
                            data = {}
                        g, d = resolve(up, name_of)
                        if not m or not (g or d):
                            continue
                        v = data.get("tok_s")
                        if isinstance(v, (int, float)) and 0 < v <= MAX_TOK_S:
                            perf.append((ts, m, g, d, "tok_s", float(v)))
                        v = data.get("ttft_ms")
                        if isinstance(v, (int, float)) and v > 0:
                            perf.append((ts, m, g, d, "ttft_ms", float(v)))
                        continue
                    if kind not in ("request", "error") or not model:
                        continue
                    p = path or ""
                    if not (p.startswith("/v1/") or p.startswith("/api/")) or p in _SKIP_PATHS:
                        continue
                    m = model_name(model)
                    if not m:
                        continue
                    outcome = classify(kind, status, why or "")
                    g, d = resolve(up, name_of)
                    holders = [("model", m), ("fleet", "fleet")] + ([("gpu", g)] if g else []) + ([("device", d)] if d else [])
                    if (up or "") == "strata":
                        holders.append(("ext", "strata"))
                    hour = int(ts // 3600)
                    timeout = outcome == "fail" and "timeout" in (why or "").lower()
                    for h, n in holders:
                        a = hours.setdefault((hour, h, n), [0, 0, 0, 0, 0.0, 0.0])
                        a[{"ok": 0, "fail": 1, "neutral": 2}[outcome]] += 1
                        if timeout:
                            a[3] += 1
                        if outcome == "ok" and isinstance(dur, (int, float)) and dur > 0:
                            a[4] += dur
                            a[5] = max(a[5], dur)
                        if outcome == "neutral" or h == "ext":
                            continue
                        s = streaks.setdefault((h, n), [0, 0, 0, 0, 0, 0])
                        if outcome == "ok":
                            if s[2] >= COMEBACK_FAILS:
                                s[4] = max(s[4], s[2])  # pending: size of the failure run we are climbing out of
                            s[2] = 0
                            s[0] += 1
                            s[1] = max(s[1], s[0])
                            if s[4] and s[0] >= COMEBACK_OKS:
                                s[3] += 1
                                s[5] = max(s[5], s[4])
                                s[4] = 0
                        else:
                            s[0] = 0
                            s[2] += 1
                            s[4] = 0  # a failure before 20 successes ends the comeback attempt
                    if outcome == "ok" and g:
                        pairs[(m, g)] = pairs.get((m, g), 0) + 1
                c.executemany(
                    "INSERT INTO req_hour(hour, htype, holder, ok, fail, neutral, timeouts, busy_ms, max_ok_ms) "
                    "VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(hour, htype, holder) DO UPDATE SET ok=ok+excluded.ok, "
                    "fail=fail+excluded.fail, neutral=neutral+excluded.neutral, timeouts=timeouts+excluded.timeouts, "
                    "busy_ms=busy_ms+excluded.busy_ms, max_ok_ms=MAX(max_ok_ms, excluded.max_ok_ms)",
                    [(k[0], k[1], k[2], *v) for k, v in hours.items()])
                c.executemany("INSERT INTO pair(model, gpu, ok) VALUES(?,?,?) ON CONFLICT(model, gpu) DO UPDATE "
                              "SET ok=ok+excluded.ok", [(k[0], k[1], v) for k, v in pairs.items()])
                c.executemany("INSERT INTO perf(ts, model, gpu, device, metric, value) VALUES(?,?,?,?,?,?)", perf)
                c.executemany("INSERT OR REPLACE INTO streak VALUES(?,?,?,?,?,?,?,?)",
                              [(k[0], k[1], *v) for k, v in streaks.items()])
                self._set_meta(c, "events_id", rows[-1][0])
                done += len(rows)
            if len(rows) < BATCH:
                return done
            time.sleep(0.02)
        return done

    def ingest_health(self, src, step: int = 300000) -> int:
        try:
            top = src.execute("SELECT MAX(id) FROM health_samples").fetchone()[0] or 0
        except fleet_db.DB_ERRORS:
            return 0
        done = 0
        while True:
            with self._db() as c:
                cur = int(self._meta(c, "health_id", 0))
                if cur >= top:
                    return done
                hi = min(top, cur + step)
                rows = src.execute(
                    "SELECT device_id, gpu_index, CAST(observed_at / 3600 AS INTEGER), COUNT(*), "
                    "SUM(CASE WHEN json_extract(states_json,'$.heartbeat_online') = 1 "
                    "AND COALESCE(json_extract(states_json,'$.inference_ready'), 1) = 1 "
                    "AND COALESCE(json_extract(states_json,'$.user_active'), 0) = 0 THEN 1 ELSE 0 END), "
                    "SUM(CASE WHEN util >= 50 THEN 1 ELSE 0 END), "
                    "MAX(CASE WHEN util >= 50 THEN temp_c END), "
                    "SUM(CASE WHEN util >= 50 AND temp_c IS NOT NULL THEN temp_c ELSE 0 END), "
                    "SUM(CASE WHEN util >= 50 AND temp_c IS NOT NULL THEN 1 ELSE 0 END), "
                    "MAX(temp_c), SUM(CASE WHEN temp_c IS NOT NULL THEN 1 ELSE 0 END) "
                    "FROM health_samples WHERE id > ? AND id <= ? GROUP BY 1, 2, 3", (cur, hi)).fetchall()
                agg: dict = {}
                for dev, gi, hour, n, av, ld, ltmax, ltsum, ltn, tmax, tn in rows:
                    g, d = _health_holders(dev, gi)
                    for h, name in (("gpu", g), ("device", d)):
                        if not name or (h == "gpu" and gi in (None, "")):
                            continue
                        a = agg.setdefault((hour, h, name), [0, 0, 0, None, 0.0, 0, None, 0])
                        a[0] += n; a[1] += av or 0
                        if h == "gpu":
                            a[2] += ld or 0
                            a[3] = ltmax if a[3] is None else (max(a[3], ltmax) if ltmax is not None else a[3])
                            a[4] += ltsum or 0; a[5] += ltn or 0
                            a[6] = tmax if a[6] is None else (max(a[6], tmax) if tmax is not None else a[6])
                            a[7] += tn or 0
                c.executemany(
                    "INSERT INTO health_hour(hour, htype, holder, samples, avail, loaded, loaded_temp_max, loaded_temp_sum, "
                    "loaded_temp_n, temp_max, temp_n) VALUES(?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(hour, htype, holder) DO UPDATE "
                    "SET samples=samples+excluded.samples, avail=avail+excluded.avail, loaded=loaded+excluded.loaded, "
                    "loaded_temp_max=MAX(COALESCE(loaded_temp_max, excluded.loaded_temp_max), COALESCE(excluded.loaded_temp_max, loaded_temp_max)), "
                    "loaded_temp_sum=loaded_temp_sum+excluded.loaded_temp_sum, loaded_temp_n=loaded_temp_n+excluded.loaded_temp_n, "
                    "temp_max=MAX(COALESCE(temp_max, excluded.temp_max), COALESCE(excluded.temp_max, temp_max)), "
                    "temp_n=temp_n+excluded.temp_n",
                    [(k[0], k[1], k[2], *v) for k, v in agg.items()])
                self._set_meta(c, "health_id", hi)
                done += hi - cur
            time.sleep(0.02)

    def ingest_tests(self, src) -> int:
        with self._db() as c:
            cur = int(self._meta(c, "tests_id", 0))
            try:
                rows = src.execute("SELECT id, device_id, model, tokens, tokens_per_s, error_code FROM test_runs "
                                   "WHERE id > ? ORDER BY id", (cur,)).fetchall()
            except fleet_db.DB_ERRORS:
                return 0
            if not rows:
                return 0
            agg: dict = {}
            for rid, dev, model, tokens, tps, err in rows:
                g, d = _health_holders(dev, 0)
                m = model_name(model)
                ok = not err and (tokens or 0) > 0
                speed = float(tps) if ok and isinstance(tps, (int, float)) and 0 < tps <= MAX_TOK_S else None
                for h, n in (("gpu", g), ("device", d), ("model", m)):
                    if not n:
                        continue
                    a = agg.setdefault((h, n), [0, 0, None])
                    a[0] += 1 if ok else 0
                    a[1] += 1
                    if speed is not None:
                        a[2] = speed if a[2] is None else max(a[2], speed)
            c.executemany("INSERT INTO tests(htype, holder, passed, total, best_tok_s) VALUES(?,?,?,?,?) "
                          "ON CONFLICT(htype, holder) DO UPDATE SET passed=passed+excluded.passed, total=total+excluded.total, "
                          "best_tok_s=MAX(COALESCE(best_tok_s, excluded.best_tok_s), COALESCE(excluded.best_tok_s, best_tok_s))",
                          [(k[0], k[1], *v) for k, v in agg.items()])
            self._set_meta(c, "tests_id", rows[-1][0])
            return len(rows)

    # ------------------------------------------------------------------ facts
    def facts(self, now: Optional[float] = None) -> dict:
        now = now if now is not None else time.time()
        nh = int(now // 3600)
        F: dict = {}
        with self._db() as c:
            reqs = c.execute("SELECT hour, htype, holder, ok, fail, neutral, timeouts, busy_ms, max_ok_ms FROM req_hour").fetchall()
            streak = c.execute("SELECT htype, holder, best_ok, comebacks, max_comeback_fail FROM streak").fetchall()
            pairs = c.execute("SELECT model, gpu FROM pair WHERE ok > 0").fetchall()
            perf = c.execute("SELECT model, gpu, device, metric, value FROM perf").fetchall()
            health = c.execute("SELECT hour, htype, holder, samples, avail, loaded, loaded_temp_max, loaded_temp_sum, "
                               "loaded_temp_n, temp_max, temp_n FROM health_hour").fetchall()
            tests = c.execute("SELECT htype, holder, passed, total, best_tok_s FROM tests").fetchall()

        def f(h, n):
            return F.setdefault(h, {}).setdefault(n, {})

        acc: dict = {}
        fleet_hours: dict = {}
        for hour, h, n, ok, fail, neu, to, busy, mx in reqs:
            if h == "ext":
                continue
            a = acc.setdefault((h, n), {"ok": 0, "fail": 0, "w": {}, "to7": 0, "to30": 0, "busy": 0.0, "mx": 0.0,
                                        "hour_ok": 0, "days": {}, "night": 0, "dawn": 0, "weekend": 0})
            a["ok"] += ok; a["fail"] += fail; a["busy"] += busy or 0; a["mx"] = max(a["mx"], mx or 0)
            a["hour_ok"] = max(a["hour_ok"], ok)
            age = nh - hour
            for w, hrs in (("24h", 24), ("7d", 168), ("30d", 720)):
                if age < hrs:
                    ww = a["w"].setdefault(w, [0, 0])
                    ww[0] += ok; ww[1] += fail
            if age < 168:
                a["to7"] += to
            if age < 720:
                a["to30"] += to
            if ok:
                lt = _lt(hour * 3600)
                day = time.strftime("%Y-%m-%d", lt)
                dd = a["days"].setdefault(day, [0, 0.0, set()])
                dd[0] += ok; dd[1] += busy or 0; dd[2].add(lt.tm_hour)
                if lt.tm_hour < 5:
                    a["night"] += ok
                elif lt.tm_hour < 8:
                    a["dawn"] += ok
                if lt.tm_wday >= 5:
                    a["weekend"] += ok
                if h in ("gpu", "device"):
                    fh = fleet_hours.setdefault(hour, [set(), set()])
                    fh[0 if h == "gpu" else 1].add(n)
        model_days: dict = {}
        for (h, n), a in acc.items():
            x = f(h, n)
            n_all = a["ok"] + a["fail"]
            x.update(ok_all=a["ok"], fail_all=a["fail"], n_all=n_all,
                     acc_all=round(100.0 * a["ok"] / n_all, 2) if n_all else None,
                     timeouts_7d=a["to7"], timeouts_30d=a["to30"], busy_h_all=round(a["busy"] / 3.6e6, 2),
                     max_ok_s=round(a["mx"] / 1000.0, 1), max_hour_ok=a["hour_ok"], night_ok=a["night"],
                     dawn_ok=a["dawn"], weekend_ok=a["weekend"], night_dawn_min=min(a["night"], a["dawn"]))
            for w in ("24h", "7d", "30d"):
                ok, fail = a["w"].get(w, [0, 0])
                x[f"n_{w}"] = ok + fail
                x[f"acc_{w}"] = round(100.0 * ok / (ok + fail), 2) if ok + fail else None
            days = a["days"]
            x["days_active"] = len(days)
            x["max_day_ok"] = max((d[0] for d in days.values()), default=0)
            x["max_day_busy_h"] = round(max((d[1] for d in days.values()), default=0) / 3.6e6, 2)
            x["full_day"] = max((len(d[2]) for d in days.values()), default=0)
            x["full_days"] = sum(1 for d in days.values() if len(d[2]) >= 24)
            best = run = 0
            prev = None
            for day in sorted(days):
                t = time.mktime(time.strptime(day, "%Y-%m-%d"))
                run = run + 1 if prev is not None and round((t - prev) / 86400) == 1 else 1
                best = max(best, run)
                prev = t
            x["day_streak"] = best
            if h == "model":
                for day in days:
                    model_days.setdefault(day, set()).add(n)
        for h, n, best, cb, mcf in streak:
            f(h, n).update(best_streak=best, comebacks=cb, max_comeback_fail=mcf)
        for m, g in pairs:
            f("model", m).setdefault("_g", set()).add(g)
            f("gpu", g).setdefault("_m", set()).add(m)
            dev = re.sub(r"-g\d+$", "", g)
            f("device", dev).setdefault("_m", set()).add(m)
        for h in ("model", "gpu", "device"):
            for x in F.get(h, {}).values():
                x["gpus_served"] = len(x.pop("_g", ())) if h == "model" else x.get("gpus_served")
                if h != "model":
                    x["models_served"] = len(x.pop("_m", ()))
        pv: dict = {}
        for m, g, d, metric, v in perf:
            for h, n in (("model", m), ("gpu", g), ("device", d)):
                if n:
                    pv.setdefault((h, n, metric), []).append(v)
        for (h, n, metric), vals in pv.items():
            x = f(h, n)
            if metric == "tok_s":
                x.update(tok_s_p50=_median(vals), tok_s_max=round(max(vals), 1), tok_s_n=len(vals))
            else:
                x.update(ttft_p50=_median(vals), ttft_n=len(vals))
        hh: dict = {}
        ready_hours: dict = {}
        for hour, h, n, s, av, ld, ltmax, ltsum, ltn, tmax, tn in health:
            a = hh.setdefault((h, n), {"w": {}, "hours": {}, "ld": 0, "ltmax": None, "ltsum": 0.0, "ltn": 0,
                                      "tmax": None, "tn": 0})
            age = nh - hour
            for w, hrs in (("24h", 24), ("7d", 168), ("30d", 720)):
                if age < hrs:
                    ww = a["w"].setdefault(w, [0, 0, 0])
                    ww[0] += s; ww[1] += av; ww[2] += 1 if s >= AVAIL_HOUR_MIN else 0
            a["hours"][hour] = (s, av)
            a["ldh"] = a.get("ldh", 0.0) + ((ld or 0) / s if s else 0.0)  # loaded share of the hour
            a["th"] = a.get("th", 0) + (1 if tn else 0)
            a["ld"] += ld or 0; a["ltsum"] += ltsum or 0; a["ltn"] += ltn or 0; a["tn"] += tn or 0
            if ltmax is not None:
                a["ltmax"] = ltmax if a["ltmax"] is None else max(a["ltmax"], ltmax)
            if tmax is not None:
                a["tmax"] = tmax if a["tmax"] is None else max(a["tmax"], tmax)
            if h == "device" and n.startswith("medianet") and n != "medianet-site" and s >= AVAIL_HOUR_MIN and av >= s / 2:
                ready_hours.setdefault(hour, set()).add(n)
        for (h, n), a in hh.items():
            x = f(h, n)
            for w in ("24h", "7d", "30d"):
                s, av, hrs = a["w"].get(w, [0, 0, 0])
                x[f"avail_n_{w}"] = s
                x[f"avail_h_{w}"] = hrs
                x[f"avail_{w}"] = round(100.0 * av / s, 2) if s else None
            best = run = 0
            prev = None
            for hour in sorted(a["hours"]):
                s, av = a["hours"][hour]
                good = s >= AVAIL_HOUR_MIN and av >= 0.95 * s
                run = (run + 1 if prev == hour - 1 else 1) if good else 0
                prev = hour if good else None
                best = max(best, run)
            x["avail_run_h"] = best
            if h == "gpu":
                x.update(loaded_n=a["ld"], loaded_h=round(a.get("ldh", 0.0), 2), temp_h=a.get("th", 0), temp_loaded_max=a["ltmax"] if a["ltn"] else None,
                         temp_loaded_avg=round(a["ltsum"] / a["ltn"], 1) if a["ltn"] else None,
                         temp_max=a["tmax"], temp_n=a["tn"])
        for h, n, passed, total, best in tests:
            f(h, n).update(tests_passed=passed, tests_total=total,
                           tests_rate=round(100.0 * passed / total, 1) if total else None, test_tok_s_best=best)
        fl = f("fleet", "fleet")
        fl["max_gpus_hour"] = max((len(v[0]) for v in fleet_hours.values()), default=0)
        fl["max_devices_hour"] = max((len(v[1]) for v in fleet_hours.values()), default=0)
        fl["max_models_day"] = max((len(v) for v in model_days.values()), default=0)
        fl["medianet_ready_hour"] = max((len(v) for v in ready_hours.values()), default=0)
        ext7 = sum(r[3] for r in reqs if r[1] == "ext" and nh - r[0] < 168)
        ok7 = sum(r[3] for r in reqs if r[1] == "fleet" and nh - r[0] < 168)
        fl["fleet_ok_7d"] = ok7
        fl["home_share_7d"] = round(100.0 * (ok7 - ext7) / ok7, 2) if ok7 else None
        return F

    # ------------------------------------------------------------------ rules
    @staticmethod
    def check(badge: dict, x: dict):
        """(earned, progress 0..1, value, samples, label) for one holder's facts."""
        r = badge["rule"]
        v = x.get(r["fact"])
        n = x.get(r["min_fact"]) if r["min_fact"] else None
        if r["min_fact"] and (n or 0) < r["min"]:
            return False, min(1.0, (n or 0) / r["min"]) * 0.5, v, n, f"{_fmt(n or 0)}/{_fmt(r['min'])} {r['min_unit']}"
        if v is None:
            return False, 0.0, None, n, f"no {r['unit']} measured yet"
        if r["op"] == ">=":
            ok = v >= r["target"]
            prog = 1.0 if ok else (max(0.0, v / r["target"]) if r["target"] else 0.0)
        else:
            ok = v <= r["target"]
            prog = 1.0 if ok else (r["target"] / v if v > 0 else 0.0)
        base = 0.5 if r["min_fact"] else 0.0
        return ok, base + (1 - base) * prog, v, n, f"{_fmt(v)}/{_fmt(r['target'])} {r['unit']}"

    def evaluate(self, facts: dict, now: Optional[float] = None, backfill: bool = False,
                 backfill_ids: frozenset = frozenset()) -> list:
        now = now if now is not None else time.time()
        new = []
        with self._db() as c:
            have = {(b, h, n) for b, h, n in c.execute("SELECT badge, htype, holder FROM awards")}
            for b in cat.BADGES:
                for h in b["holders"]:
                    for n, x in sorted(facts.get(h, {}).items()):
                        if (b["id"], h, n) in have:
                            continue
                        ok, _, v, s, _ = self.check(b, x)
                        if not ok:
                            continue
                        ev = {"fact": b["rule"]["fact"], "value": v, "target": b["rule"]["target"],
                              "unit": b["rule"]["unit"], "samples": s, "min_samples": b["rule"]["min"] or None,
                              "backfill": backfill or b["id"] in backfill_ids}
                        c.execute("INSERT OR IGNORE INTO awards VALUES(?,?,?,?,?)", (b["id"], h, n, now, json.dumps(ev)))
                        new.append({"badge": b["id"], "htype": h, "holder": n, "earned_at": now, "evidence": ev})
        return new

    def run(self, now: Optional[float] = None) -> dict:
        with self._lock:
            t0 = time.monotonic()
            src = self._src()
            try:
                ne = self.ingest_events(src)
                nhl = self.ingest_health(src)
                nt = self.ingest_tests(src)
            finally:
                src.close()
            with self._db() as c:
                first = self._meta(c, "evaluated_at") is None
                known = self._meta(c, "catalogue_ids")
            # Badges added to the catalogue after the first run find their holders in old history: mark those as
            # backfill too, so a new catalogue never floods the screen with "unlocked just now".
            fresh = (frozenset() if first else cat.ADDED_LATER) if known is None else \
                frozenset(b["id"] for b in cat.BADGES) - frozenset(json.loads(known))
            facts = self.facts(now)
            new = self.evaluate(facts, now, backfill=first, backfill_ids=fresh)
            with self._db() as c:
                self._set_meta(c, "evaluated_at", now if now is not None else time.time())
                self._set_meta(c, "catalogue_ids", json.dumps(sorted(b["id"] for b in cat.BADGES)))
            self._facts = facts
            self.last_run = {"at": time.time(), "took_s": round(time.monotonic() - t0, 2), "events_rows": ne,
                             "health_rows": nhl, "test_rows": nt, "new_awards": len(new), "backfill": first}
            return {**self.last_run, "new": new}

    # ------------------------------------------------------------------ views
    def awards(self) -> list:
        with self._db() as c:
            return [{"badge": b, "htype": h, "holder": n, "earned_at": t, "evidence": json.loads(e or "{}")}
                    for b, h, n, t, e in c.execute("SELECT badge, htype, holder, earned_at, evidence FROM awards "
                                                    "ORDER BY earned_at DESC, badge")]

    @staticmethod
    def public_badge(b: dict, earned: bool) -> dict:
        out = {k: b[k] for k in ("id", "name", "icon", "tier", "category", "holders", "hidden", "desc")}
        out["points"] = cat.TIERS[b["tier"]]
        out["rule"] = dict(b["rule"])
        out["svg"] = cat.GLYPHS[b["icon"]]
        nx = cat.BY_ID.get(cat.NEXT_TIER.get(b["id"], ""))
        out["next_tier"] = {"id": nx["id"], "name": nx["name"], "tier": nx["tier"], "target": nx["rule"]["target"],
                            "unit": nx["rule"]["unit"]} if nx and not (nx["hidden"] and not earned) else None
        if b["hidden"] and not earned:
            out.update(name="???", icon="unknown", svg=cat.GLYPHS["unknown"], next_tier=None,
                       desc="A hidden badge: revealed when somebody earns it.", rule=None)
        return out

    def next_progress(self, b: dict, htype: str, holder: str) -> Optional[dict]:
        """How far a holder is towards the next tier of the same measurement (None when b is the top tier)."""
        nx = cat.BY_ID.get(cat.NEXT_TIER.get(b["id"], ""))
        x = (getattr(self, "_facts", None) or {}).get(htype, {}).get(holder)
        if not nx or nx["hidden"] or x is None or htype not in nx["holders"]:
            return None
        _ok, prog, v, _n, label = self.check(nx, x)
        return {"id": nx["id"], "name": nx["name"], "tier": nx["tier"], "progress": round(prog, 3), "label": label}

    def catalogue(self) -> dict:
        aw = self.awards()
        by_badge: dict = {}
        shelves: dict = {}
        for a in aw:
            by_badge.setdefault(a["badge"], []).append(a)
            b = cat.BY_ID.get(a["badge"])
            if not b:
                continue
            s = shelves.setdefault((a["htype"], a["holder"]), {"htype": a["htype"], "holder": a["holder"], "points": 0,
                                                                "badges": []})
            s["points"] += cat.TIERS[b["tier"]]
            s["badges"].append(a["badge"])
        badges = []
        for b in cat.BADGES:
            holders = by_badge.get(b["id"], [])
            pb = self.public_badge(b, bool(holders))
            pb["earned_by"] = [{**{k: a[k] for k in ("htype", "holder", "earned_at", "evidence")},
                                "next": self.next_progress(b, a["htype"], a["holder"])} for a in holders]
            pb["best_open"] = None if b["hidden"] and not holders else self._best_open(b, {a["holder"] for a in holders})
            badges.append(pb)
        tiers: dict = {}
        cats: dict = {}
        for b in cat.BADGES:
            tiers[b["tier"]] = tiers.get(b["tier"], 0) + 1
            cats[b["category"]] = cats.get(b["category"], 0) + 1
        return {"badges": badges, "tiers": cat.TIERS, "categories": cat.CATEGORIES, "count": len(cat.BADGES),
                "count_by_tier": tiers, "count_by_category": cats, "awarded": len(aw),
                "shelves": sorted(shelves.values(), key=lambda s: (-s["points"], s["htype"], s["holder"])),
                "last_run": self.last_run}

    def _best_open(self, b: dict, have: set) -> Optional[dict]:
        """The holder closest to earning b (progress 0..1), for the "not earned yet" tile."""
        best = None
        facts = getattr(self, "_facts", None) or {}
        for h in b["holders"]:
            for n, x in facts.get(h, {}).items():
                if n in have:
                    continue
                _ok, prog, _v, _s, label = self.check(b, x)
                if prog > 0 and (best is None or prog > best["progress"]):
                    best = {"htype": h, "holder": n, "progress": round(prog, 3), "label": label}
        return best

    def recent(self, limit: int = 20) -> dict:
        out = []
        for a in self.awards()[:max(1, min(200, limit))]:
            b = cat.BY_ID.get(a["badge"])
            if b:
                out.append({**a, "badge": self.public_badge(b, True)})
        return {"recent": out, "last_run": self.last_run}

    def holders(self) -> dict:
        """Earned badges per holder, best tier first: {"gpu:raider": [{id, name, icon, tier, desc}, ...]} (for Live cards)."""
        rank = {t: i for i, t in enumerate(reversed(list(cat.TIERS)))}  # legendary first
        out: dict = {}
        for a in self.awards():
            b = cat.BY_ID.get(a["badge"])
            if b and a["htype"] != "fleet":
                out.setdefault(f'{a["htype"]}:{a["holder"]}', []).append(
                    ((rank[b["tier"]], -a["earned_at"]),
                     {"id": b["id"], "name": b["name"], "icon": b["icon"], "svg": cat.GLYPHS[b["icon"]],
                      "tier": b["tier"], "desc": b["desc"], "since": a["earned_at"],
                      "backfill": bool((a.get("evidence") or {}).get("backfill")),
                      "next": self.next_progress(b, a["htype"], a["holder"])}))
        out = {k: [x for _, x in sorted(v, key=lambda t: t[0])] for k, v in out.items()}
        return {"holders": out, "last_run": self.last_run}

    def progress(self, holder: Optional[str] = None, htype: Optional[str] = None, limit: int = 12) -> dict:
        facts = getattr(self, "_facts", None) or self.facts()
        have = {(a["badge"], a["htype"], a["holder"]) for a in self.awards()}
        earned, goals = [], []
        for b in cat.BADGES:
            for h in b["holders"]:
                if htype and h != htype:
                    continue
                for n, x in facts.get(h, {}).items():
                    if holder and n != holder:
                        continue
                    if (b["id"], h, n) in have:
                        earned.append({"badge": b["id"], "htype": h, "holder": n})
                        continue
                    if b["hidden"]:
                        continue
                    ok, prog, v, s, label = self.check(b, x)
                    if prog <= 0:
                        continue
                    goals.append({"badge": self.public_badge(b, False), "htype": h, "holder": n,
                                  "progress": round(prog, 3), "value": v, "samples": s, "label": label})
        goals.sort(key=lambda g: (-g["progress"], -cat.TIERS[g["badge"]["tier"]], g["holder"]))
        pts = sum(cat.TIERS[cat.BY_ID[e["badge"]]["tier"]] for e in earned if e["badge"] in cat.BY_ID)
        return {"holder": holder, "htype": htype, "earned": earned, "points": pts, "next_goals": goals[:limit]}

    # ------------------------------------------------------------------ leaderboard
    def leaderboard(self, window: str = "7d", now: Optional[float] = None) -> dict:
        now = now if now is not None else time.time()
        window = window if window in WINDOWS else "7d"
        span = WINDOWS[window]
        aw = self.awards()
        pts: dict = {}
        cnt: dict = {}
        for a in aw:
            b = cat.BY_ID.get(a["badge"])
            if b:
                k = (a["htype"], a["holder"])
                pts[k] = pts.get(k, 0) + cat.TIERS[b["tier"]]
                cnt[k] = cnt.get(k, 0) + 1
        with self._db() as c:
            def boards_at(until):
                since = until - span if span else 0
                lo, hi = int(since // 3600), int(until // 3600)
                req = c.execute("SELECT htype, holder, SUM(ok), SUM(fail), SUM(neutral) FROM req_hour WHERE hour >= ? AND hour <= ? "
                                "AND htype IN ('model','gpu','device') GROUP BY 1, 2", (lo, hi)).fetchall()
                hl = c.execute("SELECT holder, SUM(samples), SUM(avail), SUM(samples >= ?) FROM health_hour WHERE htype='device' "
                               "AND hour >= ? AND hour <= ? GROUP BY 1", (AVAIL_HOUR_MIN, lo, hi)).fetchall()
                pf = c.execute("SELECT model, COALESCE(gpu, device), value FROM perf WHERE metric='tok_s' AND ts > ? AND ts <= ?",
                               (since, until)).fetchall()
                hof = {}
                for a in aw:
                    b = cat.BY_ID.get(a["badge"])
                    if b and a["earned_at"] <= until:
                        k = (a["htype"], a["holder"])
                        hof[k] = hof.get(k, 0) + cat.TIERS[b["tier"]]
                B = {}

                def rate(h):
                    rows = [{"htype": h, "name": n, "ok": ok, "fail": fail, "samples": ok + fail,
                             "value": round(100.0 * ok / (ok + fail), 2)} for hh, n, ok, fail, _ in req
                            if hh == h and ok + fail >= MIN_RATE]
                    return sorted(rows, key=lambda r: (-r["value"], -r["samples"], r["name"]))
                B["accuracy"] = rate("model")
                B["gpu"] = rate("gpu")
                B["device"] = rate("device")
                B["availability"] = sorted([{"htype": "device", "name": n, "samples": s, "available": av, "hours": hrs,
                                             "value": round(100.0 * av / s, 2)} for n, s, av, hrs in hl if hrs >= MIN_HEALTH_H],
                                           key=lambda r: (-r["value"], -r["samples"], r["name"]))
                sp: dict = {}
                for m, w, v in pf:
                    if w:
                        sp.setdefault((m, w), []).append(v)
                B["fastest"] = sorted([{"htype": "gpu", "name": f"{m} on {w}", "model": m, "worker": w, "samples": len(v),
                                        "value": _median(v)} for (m, w), v in sp.items() if len(v) >= MIN_SPEED],
                                      key=lambda r: (-r["value"], -r["samples"], r["name"]))
                B["busiest"] = sorted([{"htype": "model", "name": n, "samples": ok + fail + neu, "value": ok + fail + neu}
                                       for hh, n, ok, fail, neu in req if hh == "model" and ok + fail + neu >= MIN_RATE],
                                      key=lambda r: (-r["value"], r["name"]))
                B["points"] = sorted([{"htype": k[0], "name": k[1], "samples": cnt.get(k, 0), "value": v}
                                      for k, v in hof.items()], key=lambda r: (-r["value"], r["name"]))
                return B
            cur = boards_at(now)
            prev = boards_at(now - 86400)
        meta = {
            "accuracy": ("Best model", "% success", f"Completed ÷ (completed + failed), at least {MIN_RATE} counted requests."),
            "gpu": ("Best GPU", "% success", f"Success rate per GPU worker, at least {MIN_RATE} counted requests."),
            "device": ("Best machine", "% success", f"Success rate per machine (the Medianet site is one), at least {MIN_RATE}."),
            "availability": ("Always available", "% available", f"Inventory samples online, ready, no user; at least {MIN_HEALTH_H} measured hours."),
            "fastest": ("Fastest", "tok/s", f"Median measured tok/s per model and worker, at least {MIN_SPEED} readings."),
            "busiest": ("Busiest model", "requests", f"Client requests in the window, every outcome, at least {MIN_RATE}."),
            "points": ("Hall of fame", "points", "Badge points: " + ", ".join(f"{t} {p}" for t, p in cat.TIERS.items()) + "."),
        }
        boards = []
        for key, rows in cur.items():
            before = {(r["htype"], r["name"]): i + 1 for i, r in enumerate(prev.get(key, []))}
            out = []
            for i, r in enumerate(rows[:10]):
                k = (r["htype"], r.get("worker") or r["name"]) if key == "fastest" else (r["htype"], r["name"])
                p = before.get((r["htype"], r["name"]))
                out.append({**r, "rank": i + 1, "move": (p - (i + 1)) if p else None, "new": p is None,
                            "badges": cnt.get(k, 0), "points": pts.get(k, 0)})
            title, unit, definition = meta[key]
            boards.append({"id": key, "title": title, "unit": unit, "definition": definition, "rows": out,
                           "eligible": len(rows)})
        return {"window": window, "until": now, "since": (now - span) if span else None, "boards": boards,
                "movement": "rank change against the same board 24 hours earlier", "last_run": self.last_run}


def _fmt(v):
    if isinstance(v, float):
        return f"{v:,.1f}".rstrip("0").rstrip(".") if abs(v) < 1000 else f"{v:,.0f}"
    return f"{v:,}" if isinstance(v, int) else str(v)


# ---------------------------------------------------------------------- front wiring
def make_name_of(live_name: Optional[Callable], hosts_file: Optional[str], self_name: Optional[str]):
    cfg = {}
    try:
        with open(hosts_file) as fh:
            raw = json.load(fh)
        cfg = {(h.get("url") or "").rstrip("/"): h.get("name") for h in (raw.get("hosts", []) if isinstance(raw, dict) else raw)
               if isinstance(h, dict) and h.get("url") and h.get("name")}
    except Exception:
        pass
    live = live_name() if live_name else (lambda u: u)

    def name_of(u):
        u = (u or "").rstrip("/")
        n = live(u)
        if n == "local":
            return self_name or n
        return cfg.get(u, n) if n == u else n
    return name_of


def register(app, events_db: Callable[[], str], badges_db: str, live_name=None, hosts_file=None, self_name=None,
             interval_s: float = 600.0, first_delay_s: float = 20.0, start: bool = True) -> BadgeEngine:
    """Add /gpu/badges, /gpu/badges/recent, /gpu/badges/progress, /gpu/leaderboard and start the background run."""
    import asyncio
    from fastapi.responses import JSONResponse

    eng = BadgeEngine(events_db(), badges_db, None)
    state = {"last_demand": 0.0, "running": False}

    def run_once():
        if state["running"]:
            return None
        state["running"] = True
        try:
            eng.name_of = make_name_of(live_name, hosts_file, self_name)
            return eng.run()
        except Exception as exc:  # never break the front
            eng.last_run = {"at": time.time(), "error": str(exc)}
            return None
        finally:
            state["running"] = False

    def loop():
        time.sleep(first_delay_s)
        while True:
            run_once()
            time.sleep(interval_s)

    if start:
        threading.Thread(target=loop, name="fleet-badges", daemon=True).start()

    async def maybe_refresh(refresh: int):
        if refresh and time.monotonic() - state["last_demand"] > 30:
            state["last_demand"] = time.monotonic()
            await asyncio.to_thread(run_once)

    @app.get("/gpu/badges")
    async def gpu_badges(refresh: int = 0):
        await maybe_refresh(refresh)
        return await asyncio.to_thread(eng.catalogue)

    @app.get("/gpu/badges/recent")
    async def gpu_badges_recent(limit: int = 20):
        return await asyncio.to_thread(eng.recent, limit)

    @app.get("/gpu/badges/holders")
    async def gpu_badges_holders():
        return await asyncio.to_thread(eng.holders)

    @app.get("/gpu/badges/progress")
    async def gpu_badges_progress(holder: str = "", htype: str = "", limit: int = 12):
        if htype and htype not in ("model", "gpu", "device", "fleet"):
            return JSONResponse({"error": "htype must be model, gpu, device or fleet"}, status_code=400)
        return await asyncio.to_thread(eng.progress, holder or None, htype or None, max(1, min(100, limit)))

    @app.get("/gpu/leaderboard")
    async def gpu_leaderboard(window: str = "7d"):
        if window not in WINDOWS:
            return JSONResponse({"error": "window must be one of " + ", ".join(WINDOWS)}, status_code=400)
        return await asyncio.to_thread(eng.leaderboard, window)

    return eng
