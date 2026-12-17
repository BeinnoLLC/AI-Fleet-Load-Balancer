"""Fleet achievements: twenty-five awards measured from the events database, never invented.

    Zeus    best model by success rate         events kind request/error, classified like model_stats
    Hammer  best GPU worker by success rate    same rows, grouped by the upstream that served them
    Aegis   best availability                  health_samples: online, not "inference not ready", no active user
    Falcon  highest measured generation speed  kind model_perf tok_s, median per (model, worker)
    Atlas   busiest model by request rate      counted client requests per hour

Twenty more (see _extra_awards): Hermes first token, Titan success streak, Lazarus comeback, Kraken busiest hour,
Leviathan busiest day, Odysseus longest request, Chronos generation hours, Nyx night owl, Eos early bird, Heracles
weekend hero, Sisyphus daily streak, Argus availability run, Boreas coolest under load, Halcyon fewest timeouts,
Proteus most models, Pantheon most GPUs, Themis test pass rate, Daedalus most improved speed, Hestia cafe PC ready
hours, Mercury cafe PC test speed.

Every award reports its window, sample count and the minimum sample count that a candidate
needs, so a single lucky request never wins. No candidate above the minimum = no winner
(the card says so). Read-only: opens the database with mode=ro.
"""
from __future__ import annotations

import json
import re
import sqlite3
import statistics
import threading
import time
from typing import Callable, Optional

import fleet_db
from model_stats import classify

WINDOWS = {"24h": 86400, "7d": 7 * 86400, "30d": 30 * 86400}
AWARD_IDS = ["zeus", "hammer", "aegis", "falcon", "atlas", "hermes", "titan", "lazarus", "kraken", "leviathan",
             "odysseus", "chronos", "nyx", "eos", "heracles", "sisyphus", "proteus", "pantheon", "halcyon", "daedalus",
             "argus", "hestia", "boreas", "themis", "mercury"]
MIN_REQUESTS = 20          # Zeus, Hammer, Atlas: counted requests (ok + fail) a candidate needs
MIN_SPEED_SAMPLES = 5      # Falcon: tok/s measurements per (model, worker)
MIN_HEALTH_SAMPLES = 360   # Aegis: about one hour of 10 s inventory samples
MIN_TTFT_SAMPLES = 20      # Hermes: first-token readings per worker
MIN_LOADED_SAMPLES = 60    # Boreas: GPU samples at >= 50 % utilisation (about ten minutes)
MIN_TIMEOUT_REQUESTS = 50  # Halcyon: counted requests a worker needs before its timeout rate means anything
MIN_RUN_HOURS = 3          # Argus, Hestia: measured hours (180+ samples each)
MIN_TESTS = 5              # Themis: diagnostic tests per machine
MIN_TEST_SPEEDS = 3        # Mercury: passed tests with a speed reading
MIN_DISTINCT = 2           # Proteus, Pantheon: distinct models / GPUs
AVAIL_HOUR_MIN = 180       # samples that make an hour measured (same as badges.py)
COMEBACK_FAILS, COMEBACK_OKS = 3, 20   # same comeback rule as badges.py
MAX_TOK_S = 1500.0         # Falcon: faster readings are timing artefacts (near-zero eval time), not generation
_SKIP_PATHS = ("/api/show", "/api/tags", "/api/ps", "/api/version", "/gpu/test")
_NOT_HOSTS = ("shed", "refused", "failover", "yield", "local_none", "local", "strata", "engine")
_cache: dict = {}
_lock = threading.Lock()


def _model(name: Optional[str]) -> Optional[str]:
    if not name:
        return None
    n = re.sub(r"-ctx\d+k$", "", str(name).strip())
    return n[:-7] if n.endswith(":latest") else n


def _tunnel(url: str) -> bool:
    return ".tunnel." in (url or "")


def _rank(rows: list, key, min_n: int, n_key: str = "samples") -> list:
    ok = [r for r in rows if r[n_key] >= min_n and r.get(key) is not None]
    return sorted(ok, key=lambda r: (-r[key], -r[n_key], str(r.get("name"))))


def _award(aid, title, metric, unit, definition, ranked, considered, min_n, since, until, samples):
    return {"id": aid, "title": title, "metric": metric, "unit": unit, "definition": definition,
            "winner": ranked[0] if ranked else None, "runners_up": ranked[1:3],
            "candidates": considered, "eligible": len(ranked), "min_samples": min_n,
            "samples": samples, "since": since, "until": until}


def _rank_by(rows: list, min_n: int, low: bool = False, positive: bool = False) -> list:
    """Eligible rows (enough samples, a value, and >0 for count awards) best first; ties go to more samples, then name."""
    ok = [r for r in rows if r["samples"] >= min_n and r.get("value") is not None and (not positive or r["value"] > 0)]
    return sorted(ok, key=lambda r: ((r["value"] if low else -r["value"]), -r["samples"], str(r["name"])))


def _is_pc(name: str) -> bool:
    n = str(name).lower()
    return n.startswith("medianet") and n != "medianet-site"


def _dev(device_id) -> Optional[str]:
    d = str(device_id or "")
    if not d or d.startswith("controller:"):
        return None
    return d.split(":", 1)[1] if d.startswith("server:") else d


class _Extra:
    """Per-model and per-worker tallies for the extra awards, filled in the same pass as Zeus/Hammer/Atlas."""

    def __init__(self):
        self.m: dict = {}
        self.h: dict = {}
        self._cal: dict = {}

    def _clock(self, hour: int):
        c = self._cal.get(hour)
        if c is None:
            lt = time.localtime(hour * 3600)
            c = self._cal[hour] = (time.strftime("%Y-%m-%d", lt), lt.tm_hour, lt.tm_wday)
        return c

    def add(self, model, host, outcome, ts, dur, timeout):
        if outcome == "neutral":
            return
        ok = outcome == "ok"
        hour = int(ts // 3600)
        day, lh, wd = self._clock(hour)
        m = self.m.setdefault(model, {"n": 0, "ok": 0, "hours": {}, "maxdur": 0.0, "weekend": 0, "hosts": set()})
        m["n"] += 1
        if ok:
            m["ok"] += 1
            m["hours"][hour] = m["hours"].get(hour, 0) + 1
            if isinstance(dur, (int, float)) and dur > m["maxdur"]:
                m["maxdur"] = float(dur)
            if wd >= 5:
                m["weekend"] += 1
            if host:
                m["hosts"].add(host)
        if not host:
            return
        h = self.h.setdefault(host, {"n": 0, "ok": 0, "busy_ms": 0.0, "night": 0, "dawn": 0, "days": {}, "models": set(),
                                     "cur": 0, "best": 0, "fails": 0, "pending": 0, "comebacks": 0, "maxfail": 0,
                                     "timeouts": 0})
        h["n"] += 1
        if ok:
            h["ok"] += 1
            if isinstance(dur, (int, float)) and dur > 0:
                h["busy_ms"] += dur
            if lh < 5:
                h["night"] += 1
            elif lh < 8:
                h["dawn"] += 1
            h["days"][day] = h["days"].get(day, 0) + 1
            h["models"].add(model)
            if h["fails"] >= COMEBACK_FAILS:
                h["pending"] = h["fails"]
            h["fails"] = 0
            h["cur"] += 1
            h["best"] = max(h["best"], h["cur"])
            if h["pending"] and h["cur"] >= COMEBACK_OKS:
                h["comebacks"] += 1
                h["maxfail"] = max(h["maxfail"], h["pending"])
                h["pending"] = 0
        else:
            h["cur"] = 0
            h["fails"] += 1
            h["pending"] = 0
            if timeout:
                h["timeouts"] += 1


def _day_streak(days) -> int:
    best = run = 0
    prev = None
    for d in sorted(days):
        t = time.mktime(time.strptime(d, "%Y-%m-%d"))
        run = run + 1 if prev is not None and round((t - prev) / 86400) == 1 else 1
        best = max(best, run)
        prev = t
    return best


def _extra_awards(ex: "_Extra", health_h: list, perf: list, perf_prev: list, tests: list, name_of,
                  since: float, until: float) -> list:
    """The twenty awards after the first five. Same rules: measured in the window, minimum samples, no minimum = no winner."""
    out = []

    def add(aid, title, htype, metric, unit, definition, rows, min_n, low=False, positive=False):
        ranked = _rank_by(rows, min_n, low, positive)
        a = _award(aid, title, metric, unit, definition, ranked, len(rows), min_n, since, until,
                   sum(r["samples"] for r in rows))
        a["holder_type"] = htype
        a["better"] = "lower" if low else "higher"
        out.append(a)

    def hrows(fn):
        return [r for r in (fn(n, h) for n, h in ex.h.items()) if r]

    def mrows(fn):
        return [r for r in (fn(n, m) for n, m in ex.m.items()) if r]

    # --- first token (model_perf ttft_ms), per worker
    ttft: dict = {}
    for model, up, why in perf:
        try:
            v = (json.loads(why or "{}") or {}).get("ttft_ms")
        except (ValueError, TypeError):
            v = None
        if up and isinstance(v, (int, float)) and v > 0:
            ttft.setdefault("Medianet site" if _tunnel(up) else (name_of(up) or up), []).append(float(v))
    add("hermes", "Hermes", "GPU worker", "Fastest first token", "ms",
        "Median time to first token (model_perf ttft_ms) per worker; the lowest wins.",
        [{"name": w, "samples": len(v), "value": round(statistics.median(v), 0)} for w, v in ttft.items()], MIN_TTFT_SAMPLES, low=True)

    add("titan", "Titan", "GPU worker", "Longest success streak", "in a row",
        f"Most completed requests in a row without a failure (client cancels and sheds are skipped). Needs {MIN_REQUESTS} counted requests.",
        hrows(lambda n, h: {"name": n, "samples": h["n"], "value": h["best"], "ok": h["ok"]}), MIN_REQUESTS, positive=True)

    add("lazarus", "Lazarus", "GPU worker", "Best comeback", "failures survived",
        f"Longest run of failures ({COMEBACK_FAILS}+ in a row) that a worker climbed out of with {COMEBACK_OKS} successes in a row.",
        hrows(lambda n, h: {"name": n, "samples": h["n"], "value": h["maxfail"], "comebacks": h["comebacks"]}),
        MIN_REQUESTS, positive=True)

    add("kraken", "Kraken", "model", "Busiest hour", "in one hour",
        "Most completed requests in a single clock hour.",
        mrows(lambda n, m: {"name": n, "samples": m["n"], "value": max(m["hours"].values(), default=0)}), MIN_REQUESTS, positive=True)

    add("leviathan", "Leviathan", "GPU worker", "Busiest day", "in one day",
        "Most completed requests in one local calendar day; a day cut by the window counts only its part inside.",
        hrows(lambda n, h: {"name": n, "samples": h["n"], "value": max(h["days"].values(), default=0)}), MIN_REQUESTS, positive=True)

    add("odysseus", "Odysseus", "model", "Longest request", "s",
        "Longest successful request (duration of a completed 2xx answer).",
        mrows(lambda n, m: {"name": n, "samples": m["ok"], "value": round(m["maxdur"] / 1000.0, 1)}), MIN_REQUESTS, positive=True)

    add("chronos", "Chronos", "GPU worker", "Most generation time", "h",
        "Summed duration of successful requests; parallel requests add up.",
        hrows(lambda n, h: {"name": n, "samples": h["ok"], "value": round(h["busy_ms"] / 3.6e6, 2)}), MIN_REQUESTS, positive=True)

    add("nyx", "Nyx", "GPU worker", "Night owl", "00-05h",
        "Completed requests between midnight and 5 am (server local time).",
        hrows(lambda n, h: {"name": n, "samples": h["n"], "value": h["night"]}), MIN_REQUESTS, positive=True)

    add("eos", "Eos", "GPU worker", "Early bird", "05-08h",
        "Completed requests between 5 and 8 am (server local time).",
        hrows(lambda n, h: {"name": n, "samples": h["n"], "value": h["dawn"]}), MIN_REQUESTS, positive=True)

    add("heracles", "Heracles", "model", "Weekend hero", "on Sat-Sun",
        "Completed requests on Saturdays and Sundays (server local time).",
        mrows(lambda n, m: {"name": n, "samples": m["n"], "value": m["weekend"]}), MIN_REQUESTS, positive=True)

    add("sisyphus", "Sisyphus", "GPU worker", "Longest daily streak", "days",
        "Most consecutive calendar days with at least one completed request. Needs 3 active days.",
        hrows(lambda n, h: {"name": n, "samples": len(h["days"]), "value": _day_streak(h["days"])}), 3, positive=True)

    add("proteus", "Proteus", "GPU worker", "Most models served", "models",
        "Distinct models a worker completed requests for. Needs 2.",
        hrows(lambda n, h: {"name": n, "samples": len(h["models"]), "value": len(h["models"])}), MIN_DISTINCT, positive=True)

    add("pantheon", "Pantheon", "model", "Most GPUs", "GPUs",
        "Distinct GPU workers that completed requests for a model. Needs 2.",
        mrows(lambda n, m: {"name": n, "samples": len(m["hosts"]), "value": len(m["hosts"])}), MIN_DISTINCT, positive=True)

    add("halcyon", "Halcyon", "GPU worker", "Fewest timeouts", "per 1000",
        f"Failed requests that timed out per 1000 counted requests; the lowest wins. Needs {MIN_TIMEOUT_REQUESTS} counted requests.",
        hrows(lambda n, h: {"name": n, "samples": h["n"], "timeouts": h["timeouts"],
                            "value": round(1000.0 * h["timeouts"] / h["n"], 1) if h["n"] else None}), MIN_TIMEOUT_REQUESTS, low=True)

    # --- speed vs the previous window (model_perf tok/s per model and worker)
    def speeds(rows):
        d: dict = {}
        for model, up, why, *_ in rows:
            try:
                v = (json.loads(why or "{}") or {}).get("tok_s")
            except (ValueError, TypeError):
                v = None
            m = _model(model)
            if m and up and isinstance(v, (int, float)) and 0 < v <= MAX_TOK_S:
                d.setdefault((m, "Medianet site" if _tunnel(up) else (name_of(up) or up)), []).append(float(v))
        return d
    now_s, prev_s = speeds([(a, b, c) for a, b, c in perf]), speeds(perf_prev)
    imp = []
    for key, v in now_s.items():
        pv = prev_s.get(key)
        if pv and len(pv) >= MIN_SPEED_SAMPLES and len(v) >= MIN_SPEED_SAMPLES:
            cur, old = statistics.median(v), statistics.median(pv)
            imp.append({"name": f"{key[0]} on {key[1]}", "model": key[0], "worker": key[1], "samples": min(len(v), len(pv)),
                        "value": round(100.0 * (cur - old) / old, 1), "now": round(cur, 1), "before": round(old, 1)})
    add("daedalus", "Daedalus", "model on GPU worker", "Most improved speed", "% faster",
        f"Change in median tok/s against the previous window of the same length, per model and worker. Needs {MIN_SPEED_SAMPLES} readings in both.",
        imp, MIN_SPEED_SAMPLES, positive=True)

    # --- health: hourly availability per machine, loaded temperature per GPU
    hours: dict = {}
    loaded: dict = {}
    for dev, gi, hour, n, av, ln, lsum in health_h:
        d = _dev(dev)
        if not d:
            continue
        a = hours.setdefault(d, {}).setdefault(hour, [0, 0])
        a[0] += n
        a[1] += av or 0
        if gi not in (None, "") and ln:
            c = loaded.setdefault(d, [0, 0.0])
            c[0] += ln
            c[1] += lsum or 0.0

    def run_stats(d):
        good = sorted(h for h, (n, av) in hours[d].items() if n >= AVAIL_HOUR_MIN and av >= 0.95 * n)
        best = run = 0
        prev = None
        for h in good:
            run = run + 1 if prev == h - 1 else 1
            best, prev = max(best, run), h
        return best, len(good), sum(1 for n, _ in hours[d].values() if n >= AVAIL_HOUR_MIN)
    stats = {d: run_stats(d) for d in hours}
    add("argus", "Argus", "machine", "Longest availability run", "h in a row",
        f"Consecutive hours each at least 95% available (online, ready, no user; an hour needs {AVAIL_HOUR_MIN} samples). Needs {MIN_RUN_HOURS} measured hours.",
        [{"name": d, "samples": s[2], "value": s[0]} for d, s in stats.items()], MIN_RUN_HOURS, positive=True)
    add("hestia", "Hestia", "cafe PC", "Most ready hours", "h",
        f"Medianet cafe PC with the most hours at least 95% available. Needs {MIN_RUN_HOURS} measured hours.",
        [{"name": d, "samples": s[2], "value": s[1]} for d, s in stats.items() if _is_pc(d)], MIN_RUN_HOURS, positive=True)
    add("boreas", "Boreas", "GPU worker", "Coolest under load", "°C avg",
        f"Mean GPU temperature while at least 50% busy; the lowest wins. Needs {MIN_LOADED_SAMPLES} loaded samples.",
        [{"name": d, "samples": c[0], "value": round(c[1] / c[0], 1)} for d, c in loaded.items() if c[0]], MIN_LOADED_SAMPLES, low=True)

    # --- diagnostic tests
    tt: dict = {}
    speed: dict = {}
    for dev, tokens, tps, err in tests:
        d = _dev(dev)
        if not d:
            continue
        d = re.sub(r"-g\d+$", "", d)
        ok = not err and (tokens or 0) > 0
        t = tt.setdefault(d, [0, 0])
        t[0] += 1 if ok else 0
        t[1] += 1
        if ok and _is_pc(d) and isinstance(tps, (int, float)) and 0 < tps <= MAX_TOK_S:
            speed.setdefault(d, []).append(float(tps))
    add("themis", "Themis", "machine", "Best test pass rate", "% passed",
        f"Diagnostic tests answered with tokens and no error, per machine. Needs {MIN_TESTS} tests.",
        [{"name": d, "samples": t[1], "passed": t[0], "value": round(100.0 * t[0] / t[1], 1)} for d, t in tt.items()], MIN_TESTS)
    add("mercury", "Mercury", "cafe PC", "Fastest test speed", "tok/s",
        f"Median tok/s of passed diagnostic tests on a Medianet cafe PC. Needs {MIN_TEST_SPEEDS} readings.",
        [{"name": d, "samples": len(v), "value": round(statistics.median(v), 1)} for d, v in speed.items()],
        MIN_TEST_SPEEDS, positive=True)
    return out


def compute(db_path: str, window: str = "7d", name_of: Optional[Callable[[str], str]] = None,
            now: Optional[float] = None) -> dict:
    span = WINDOWS.get(window, WINDOWS["7d"])
    window = window if window in WINDOWS else "7d"
    until = now if now is not None else time.time()
    since = until - span
    name_of = name_of or (lambda u: u)
    out = {"window": window, "since": since, "until": until, "awards": [], "available": True}
    try:
        conn = fleet_db.connect("events", db_path, readonly=True, timeout=5)
    except Exception as exc:  # pragma: no cover - depends on the filesystem
        return {**out, "available": False, "error": str(exc)}
    try:
        reqs = conn.execute(
            "SELECT kind, path, model, chosen_upstream, status, why, ts, duration_ms FROM events "
            "WHERE ts > ? AND ts <= ? AND kind IN ('request','error') AND model IS NOT NULL ORDER BY ts",
            (since, until)).fetchall()
        # one extra window before this one, for "most improved" (model_perf rows are few)
        perf_all = conn.execute(
            "SELECT model, chosen_upstream, why, ts FROM events WHERE ts > ? AND ts <= ? AND kind = 'model_perf'",
            (since - span, until)).fetchall()
        perf = [r[:3] for r in perf_all if r[3] > since]
        perf_prev = [r for r in perf_all if r[3] <= since]
        try:  # one scan of the window: per device, GPU row and clock hour (Aegis sums it back up per device)
            health_h = conn.execute(
                "SELECT device_id, gpu_index, CAST(observed_at / 3600 AS INTEGER), COUNT(*), "
                "SUM(CASE WHEN json_extract(states_json,'$.heartbeat_online') = 1 "
                "AND COALESCE(json_extract(states_json,'$.inference_ready'), 1) = 1 "
                "AND COALESCE(json_extract(states_json,'$.user_active'), 0) = 0 THEN 1 ELSE 0 END), "
                "SUM(CASE WHEN util >= 50 AND temp_c IS NOT NULL THEN 1 ELSE 0 END), "
                "SUM(CASE WHEN util >= 50 AND temp_c IS NOT NULL THEN temp_c ELSE 0 END) "
                "FROM health_samples WHERE observed_at > ? AND observed_at <= ? GROUP BY 1, 2, 3",
                (since, until)).fetchall()
        except fleet_db.DB_ERRORS:
            health_h = []
        try:
            tests = conn.execute(
                "SELECT device_id, tokens, tokens_per_s, error_code FROM test_runs WHERE observed_at > ? AND observed_at <= ?",
                (since, until)).fetchall()
        except fleet_db.DB_ERRORS:
            tests = []
    except Exception as exc:
        conn.close()
        return {**out, "available": False, "error": str(exc)}
    conn.close()

    health: dict = {}
    for dev, _gi, _hour, n, av, _ln, _lt in health_h:
        a = health.setdefault(dev, [0, 0])
        a[0] += n
        a[1] += av or 0
    health = [(dev, v[0], v[1]) for dev, v in health.items()]

    by_model: dict = {}
    by_host: dict = {}
    ex = _Extra()
    counted = 0
    for kind, path, model, up, status, why, ts, dur in reqs:
        path = path or ""
        if not (path.startswith("/v1/") or path.startswith("/api/")) or path in _SKIP_PATHS:
            continue
        m = _model(model)
        if not m:
            continue
        outcome = classify(kind, status, why or "")
        counted += 1
        cm = by_model.setdefault(m, {"ok": 0, "fail": 0, "neutral": 0})
        cm[outcome] += 1
        host = None
        if up and up not in _NOT_HOSTS and not _tunnel(up):
            host = name_of(up) or up
            ch = by_host.setdefault(host, {"ok": 0, "fail": 0, "neutral": 0})
            ch[outcome] += 1
        ex.add(m, host, outcome, ts, dur, "timeout" in (why or "").lower())

    def rate_rows(d):
        rows = []
        for name, c in d.items():
            n = c["ok"] + c["fail"]
            rows.append({"name": name, "samples": n, "ok": c["ok"], "fail": c["fail"], "neutral": c["neutral"],
                         "value": round(100.0 * c["ok"] / n, 1) if n else None})
        return rows

    hours = span / 3600.0
    zeus_rows = rate_rows(by_model)
    hammer_rows = rate_rows(by_host)
    atlas_rows = [{"name": m, "samples": c["ok"] + c["fail"] + c["neutral"], "requests": c["ok"] + c["fail"] + c["neutral"],
                   "value": round((c["ok"] + c["fail"] + c["neutral"]) / hours, 2)} for m, c in by_model.items()]

    speeds: dict = {}
    dropped = 0
    for model, up, why in perf:
        try:
            v = (json.loads(why or "{}") or {}).get("tok_s")
        except (ValueError, TypeError):
            v = None
        m = _model(model)
        if not m or not up or not isinstance(v, (int, float)) or v <= 0:
            continue
        if v > MAX_TOK_S:
            dropped += 1
            continue
        where = "Medianet site" if _tunnel(up) else (name_of(up) or up)
        speeds.setdefault((m, where), []).append(float(v))
    falcon_rows = [{"name": f"{m} on {w}", "model": m, "worker": w, "samples": len(v),
                    "value": round(statistics.median(v), 1)} for (m, w), v in speeds.items()]

    aegis_rows = []
    for dev, n, up_n in health:
        if not dev or str(dev).startswith("controller:"):
            continue
        aegis_rows.append({"name": str(dev).split(":", 1)[-1], "device_id": dev, "samples": n, "available": up_n or 0,
                           "value": round(100.0 * (up_n or 0) / n, 1) if n else None})

    out["awards"] = [
        _award("zeus", "Zeus", "Best model", "% success",
               "Success rate per model: completed 2xx requests ÷ (completed + failed). Client cancels, capacity sheds "
               "and capability mismatches are not counted (same rules as the router's model stats).",
               _rank(zeus_rows, "value", MIN_REQUESTS), len(zeus_rows), MIN_REQUESTS, since, until,
               sum(r["samples"] for r in zeus_rows)),
        _award("hammer", "Hammer", "Best GPU worker", "% success",
               "Success rate per GPU worker that served the request (same counting as Zeus). Medianet requests go "
               "through the site controller, which does not name one GPU here, so they are left out.",
               _rank(hammer_rows, "value", MIN_REQUESTS), len(hammer_rows), MIN_REQUESTS, since, until,
               sum(r["samples"] for r in hammer_rows)),
        _award("aegis", "Aegis", "Best availability", "% available",
               "Share of inventory samples (about every 10 s) in which the device was online, not reporting "
               "inference as not ready, and had no active user.",
               _rank(aegis_rows, "value", MIN_HEALTH_SAMPLES), len(aegis_rows), MIN_HEALTH_SAMPLES, since, until,
               sum(r["samples"] for r in aegis_rows)),
        _award("falcon", "Falcon", "Fastest generation", "tok/s",
               "Median measured generation speed (model_perf tok/s) per model and worker. Readings above "
               f"{MAX_TOK_S:.0f} tok/s are timing artefacts and are dropped ({dropped} in this window).",
               _rank(falcon_rows, "value", MIN_SPEED_SAMPLES), len(falcon_rows), MIN_SPEED_SAMPLES, since, until,
               sum(r["samples"] for r in falcon_rows)),
        _award("atlas", "Atlas", "Busiest model", "req/h",
               "Client requests per hour over the window, every outcome counted.",
               _rank(atlas_rows, "value", MIN_REQUESTS), len(atlas_rows), MIN_REQUESTS, since, until,
               sum(r["samples"] for r in atlas_rows)),
    ]
    for a in out["awards"]:
        a.setdefault("holder_type", {"zeus": "model", "hammer": "GPU worker", "aegis": "machine",
                                     "falcon": "model on GPU worker", "atlas": "model"}[a["id"]])
    out["awards"] += _extra_awards(ex, health_h, perf, perf_prev, tests, name_of, since, until)
    out["requests_counted"] = counted
    return out


def cached(db_path: str, window: str, name_of=None, ttl: float = 120.0) -> dict:
    """compute() with a short per-window cache: the 30-day health scan takes seconds on a large database."""
    key = (db_path, window)
    with _lock:
        hit = _cache.get(key)
        if hit and time.monotonic() - hit[0] < ttl:
            return hit[1]
    data = compute(db_path, window, name_of)
    with _lock:
        _cache[key] = (time.monotonic(), data)
    return data
