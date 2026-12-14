"""Fleet achievements: five awards measured from the events database, never invented.

    Zeus    best model by success rate         events kind request/error, classified like model_stats
    Hammer  best GPU worker by success rate    same rows, grouped by the upstream that served them
    Aegis   best availability                  health_samples: online, not "inference not ready", no active user
    Falcon  highest measured generation speed  kind model_perf tok_s, median per (model, worker)
    Atlas   busiest model by request rate      counted client requests per hour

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

from model_stats import classify

WINDOWS = {"24h": 86400, "7d": 7 * 86400, "30d": 30 * 86400}
MIN_REQUESTS = 20          # Zeus, Hammer, Atlas: counted requests (ok + fail) a candidate needs
MIN_SPEED_SAMPLES = 5      # Falcon: tok/s measurements per (model, worker)
MIN_HEALTH_SAMPLES = 360   # Aegis: about one hour of 10 s inventory samples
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


def compute(db_path: str, window: str = "7d", name_of: Optional[Callable[[str], str]] = None,
            now: Optional[float] = None) -> dict:
    span = WINDOWS.get(window, WINDOWS["7d"])
    window = window if window in WINDOWS else "7d"
    until = now if now is not None else time.time()
    since = until - span
    name_of = name_of or (lambda u: u)
    out = {"window": window, "since": since, "until": until, "awards": [], "available": True}
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
    except Exception as exc:  # pragma: no cover - depends on the filesystem
        return {**out, "available": False, "error": str(exc)}
    try:
        reqs = conn.execute(
            "SELECT kind, path, model, chosen_upstream, status, why FROM events "
            "WHERE ts > ? AND ts <= ? AND kind IN ('request','error') AND model IS NOT NULL",
            (since, until)).fetchall()
        perf = conn.execute(
            "SELECT model, chosen_upstream, why FROM events WHERE ts > ? AND ts <= ? AND kind = 'model_perf'",
            (since, until)).fetchall()
        try:
            health = conn.execute(
                "SELECT device_id, COUNT(*), SUM(CASE WHEN json_extract(states_json,'$.heartbeat_online') = 1 "
                "AND COALESCE(json_extract(states_json,'$.inference_ready'), 1) = 1 "
                "AND COALESCE(json_extract(states_json,'$.user_active'), 0) = 0 THEN 1 ELSE 0 END) "
                "FROM health_samples WHERE observed_at > ? AND observed_at <= ? GROUP BY device_id",
                (since, until)).fetchall()
        except sqlite3.OperationalError:
            health = []
    except Exception as exc:
        conn.close()
        return {**out, "available": False, "error": str(exc)}
    conn.close()

    by_model: dict = {}
    by_host: dict = {}
    counted = 0
    for kind, path, model, up, status, why in reqs:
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
        if up and up not in _NOT_HOSTS and not _tunnel(up):
            ch = by_host.setdefault(name_of(up) or up, {"ok": 0, "fail": 0, "neutral": 0})
            ch[outcome] += 1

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
