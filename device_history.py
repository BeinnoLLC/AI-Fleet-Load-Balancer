"""Read-only device history from recorded events and monitor samples."""
import json
import math
import sqlite3
import time
from collections import deque
from datetime import datetime, timezone

import fleet_db

RANGES = {"1h": 3600, "6h": 21600, "24h": 86400, "7d": 604800}
UNITS = {"requests": "count", "errors": "count", "success_rate": "%", "gpu_temp_c": "°C",
         "gpu_util_pct": "%", "vram_used_mb": "MB", "tokens_per_s": "tokens/s", "cpu_pct": "%", "ram_used_mb": "MB", "ram_total_mb": "MB", "vram_total_mb": "MB"}
INFERENCE = {"/api/generate", "/api/chat", "/api/embed", "/api/embeddings",
             "/v1/chat/completions", "/v1/completions", "/v1/embeddings", "/v1/responses"}


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat()


def numeric(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def trace_of(event):
    try:
        value = json.loads(event.get("why") or "{}")
        return value if isinstance(value, dict) else {}
    except (ValueError, TypeError):
        return {}


def is_error(event):
    status = event.get("status")
    return event.get("kind") == "error" or (status is not None and status >= 400) or bool(trace_of(event).get("error"))


def read_history(db_path, device, range_, gpu_history, name_of, now=None, gpu_index=None):
    now = time.time() if now is None else now
    since = now - RANGES[range_]
    bucket_s = RANGES[range_] // 60
    series = {k: {"unit": unit, "collected": False, "points": []} for k, unit in UNITS.items()}
    per_gpu = {str(g["index"]): {k: {"unit": u, "collected": False, "points": []}
                              for k, u in UNITS.items()} for g in device.get("gpus", []) if g.get("index") is not None}
    buckets, speeds = {}, {}
    recent, errors = deque(maxlen=100), deque(maxlen=100)
    server = not device.get("controller") and device.get("kind") == "server"
    indices = list(per_gpu)

    def add(target, metric, ts, value):
        if numeric(value):
            target[metric]["collected"] = True
            target[metric]["points"].append([iso(ts), value])

    def count(target_key, ts, success, failed):
        b = int((ts - since) // bucket_s)
        cell = buckets.setdefault((target_key, b), [0, 0, 0, 0])
        cell[0] += 1
        cell[1] += int(failed)
        if success is not None:
            cell[2] += int(success)
            cell[3] += 1

    available = True
    try:
        conn = fleet_db.connect("events", db_path, readonly=True, timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            has_runs = conn.execute("SELECT 1 FROM sqlite_master WHERE name='test_runs'").fetchone()
            query = "SELECT ts,ts_iso,kind,path,model,chosen_upstream,status,duration_ms,why FROM events WHERE ts>=? AND ts<=?"
            args = [since, now]
            if has_runs:
                query += " AND (kind!='test' OR NOT EXISTS (SELECT 1 FROM test_runs WHERE json_extract(result_json,'$.source_event_id')=events.id AND device_id IS NOT NULL)) UNION ALL SELECT observed_at,NULL,'test','/gpu/test',model,NULL,CASE WHEN error_code IS NULL AND json_extract(result_json,'$.ok')=1 THEN 200 ELSE 502 END,latency_ms,result_json FROM test_runs WHERE observed_at>=? AND observed_at<=?"
                args += [since, now]
            rows = conn.execute(query + " ORDER BY ts", args)
            for row in rows:
                e = dict(row)
                trace = trace_of(e)
                actual = trace.get("actual") if isinstance(trace.get("actual"), dict) else {}
                selected = trace.get("selected") if isinstance(trace.get("selected"), dict) else {}
                confirmed = actual.get("confirmed") is True and actual.get("device") == device["id"]
                direct = server and e.get("chosen_upstream") and name_of(e["chosen_upstream"]) == device["host_label"]
                has_identity = bool(actual.get("device") or selected.get("device"))
                registered = server and actual.get('confirmation') == 'registered-endpoint' and actual.get('device') == device['id']
                attributed = confirmed or registered or (direct and not has_identity)
                attempted = e["kind"] == "test" and selected.get("device") == device["id"]
                if not (attributed or attempted):
                    continue
                index = actual.get("gpu") if confirmed else indices[0] if attributed and len(indices) == 1 else None
                index = str(index) if isinstance(index, (int, str)) else None
                if gpu_index is None or index == str(gpu_index):
                    recent.append(e)
                    if is_error(e):
                        errors.append(e)
                ts, status = e["ts"], e["status"]
                if e["kind"] == "test" or (e["kind"] in ("request", "error") and e["path"] in INFERENCE):
                    success = (not is_error(e) and 200 <= status < 300) if status is not None else False if is_error(e) else None
                    count(None, ts, success, is_error(e))
                    if attributed and index in per_gpu:
                        count(index, ts, success, is_error(e))
                if attributed:
                    speed = trace.get("tokens_per_s") if e["kind"] == "test" else trace.get("tok_s") if e["kind"] == "model_perf" else None
                    if numeric(speed):
                        for target_key in ([None, index] if index in per_gpu else [None]):
                            cell = speeds.setdefault((target_key, int((ts - since) // bucket_s)), [0, 0])
                            cell[0] += speed
                            cell[1] += 1
        finally:
            conn.close()
    except fleet_db.DB_ERRORS:
        available = False

    for (index, bucket), (requests, failed, successes, completed) in sorted(buckets.items(), key=lambda item: item[0][1]):
        target = series if index is None else per_gpu[index]
        ts = since + bucket * bucket_s
        add(target, "requests", ts, requests)
        add(target, "errors", ts, failed)
        if completed:
            add(target, "success_rate", ts, round(100 * successes / completed, 2))
    for (index, bucket), (total, count_) in sorted(speeds.items(), key=lambda item: item[0][1]):
        add(series if index is None else per_gpu[index], "tokens_per_s",
            since + bucket * bucket_s, round(total / count_, 2))
    if server and available:
        for metric in ("requests", "errors", "success_rate"):
            series[metric]["collected"] = True

    if server:
        for index, target in per_gpu.items():
            sample = gpu_history.get("series", {}).get(f"{device['host_label']}·GPU{index}", {})
            for metric, field, scale in (("gpu_temp_c", "c", 1), ("gpu_util_pct", "u", 1), ("vram_used_mb", "v", 1024)):
                times, values = sample.get("t", []), sample.get(field, [])
                offset = len(times) - len(values)
                for n, value in enumerate(values):
                    pos = n + offset
                    if pos < 0 or not numeric(value):
                        continue
                    if sample.get("measured") is not True and value == 0:
                        continue
                    ts = times[pos] / 1000
                    if since <= ts <= now:
                        add(target, metric, ts, round(value * scale, 2))
                if len(per_gpu) == 1:
                    series[metric] = {**target[metric], "points": list(target[metric]["points"])}

    # SQLite samples are authoritative and survive monitor/app restarts.
    try:
        with fleet_db.connect("events", db_path, readonly=True) as db:
            samples = db.execute("SELECT observed_at,gpu_index,util,vram_used_mb,temp_c,cpu_pct,ram_used_mb,ram_total_mb,vram_total_mb FROM health_samples WHERE device_id=? AND observed_at>=? AND observed_at<=? ORDER BY observed_at", (device['id'], since, now)).fetchall()
        if samples:
            for target in [series, *per_gpu.values()]:
                for key in ('gpu_temp_c', 'gpu_util_pct', 'vram_used_mb'):
                    target[key]['points'] = []
                    target[key]['collected'] = False
            for ts, index, util, vram, temp, cpu, ram_used, ram_total, vram_total in samples:
                target = per_gpu.setdefault(str(index), {k: {'unit': u, 'collected': False, 'points': []} for k, u in UNITS.items()}) if index is not None else series
                for key, value in (('gpu_temp_c', temp), ('gpu_util_pct', util), ('vram_used_mb', vram), ('cpu_pct', cpu), ('ram_used_mb', ram_used), ('ram_total_mb', ram_total), ('vram_total_mb', vram_total)):
                    add(target, key, ts, value)
                    if target is not series and (len(device.get('gpus', [])) == 1 or key in ('cpu_pct', 'ram_used_mb', 'ram_total_mb')):
                        if not series[key]['points'] or series[key]['points'][-1][0] != iso(ts):
                            add(series, key, ts, value)
    except fleet_db.DB_ERRORS:
        pass

    if gpu_index is not None:
        series = per_gpu.get(str(gpu_index), {k: {"unit": u, "collected": False, "points": []} for k, u in UNITS.items()})
    return {"range": range_, "since": iso(since), "until": iso(now), "bucket_s": bucket_s,
            "series": series, "gpus": per_gpu, "events_available": available,
            "gpu_retention_s": gpu_history.get("window_s", 0) / 1000,
            "recent_events": list(reversed(recent)), "recent_errors": list(reversed(errors))}
