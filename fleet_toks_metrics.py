"""Average generation speed (tok/s) across the fleet, for the dashboard.

Reads ``model_perf`` samples from the events store, attributes each sample to the
routing host (or site controller for medianet), and optionally joins a cheap
per-bucket online-device count aggregated from ``inventory_snapshots``.  SQL is
written for SQLite (``?`` placeholders) and translated by ``fleet_db`` for
PostgreSQL; the inventory query uses ``json_extract``/``json_valid`` so online
state is read from the top-level JSON key instead of matching serialized text.
Model-performance JSON is parsed in Python.
"""
from __future__ import annotations

import bisect
import json
import math
import os
import re
import time
from decimal import Decimal
from urllib.parse import urlsplit

import fleet_db

HOURS_ALLOWED = frozenset({1, 6, 24, 168})
# hours -> (bucket seconds, bucket count)
BUCKETS = {1: (120, 30), 6: (600, 36), 24: (1800, 48), 168: (10800, 56)}
INVALID_TOK_S = 10000.0
_MEDIANET_OLD_ID = re.compile(r"^medianet\d+$", re.IGNORECASE)
_MISSING = object()


def _get(row, key, default=None):
    if row is None:
        return default
    if isinstance(row, dict):
        return row.get(key, default)
    try:
        return row[key]
    except Exception:
        return default


def _json_obj(value):
    if isinstance(value, dict):
        return value
    if not isinstance(value, str) or not value.strip():
        return {}
    try:
        out = json.loads(value)
    except (TypeError, ValueError):
        return {}
    return out if isinstance(out, dict) else {}


def _num(value):
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        return None
    value = float(value)
    return value if math.isfinite(value) else None


def _classify_tok_s(value):
    """Return (valid, value), (uncollected, None), or (invalid, None)."""
    if value is _MISSING or value is None:
        return "uncollected", None
    value = _num(value)
    if value is None or value <= 0.0 or value >= INVALID_TOK_S:
        return "invalid", None
    return "valid", value


def _norm_url(value):
    return str(value or "").strip().rstrip("/")


def _mean(values):
    return sum(values) / len(values) if values else None


def _round(value):
    return round(value, 2) if value is not None else None


def _hostname(url):
    try:
        return (urlsplit(url).hostname or "").lower()
    except Exception:
        return ""


def _device_id_for_host(host, controller_names):
    """server:<name> for home hosts, controller:<name> for site controllers."""
    name = str(_get(host, "name") or "").strip()
    url = _norm_url(_get(host, "url"))
    stored = str(_get(host, "device_id") or "").strip()
    if stored.startswith(("server:", "controller:")):
        return stored
    if not name:
        return None
    kind = str(_get(host, "kind") or _get(host, "role") or "").lower()
    if kind in ("controller", "site", "site_controller") or name in controller_names:
        return "controller:" + name
    if _hostname(url).endswith(".tunnel.fleet"):
        return "controller:" + name
    return "server:" + name


def _prepare_url_map(hosts, controller_names):
    url_map = {}
    for host in hosts or []:
        url = _norm_url(_get(host, "url"))
        if not url:
            continue
        device_id = _device_id_for_host(host, controller_names)
        if device_id:
            url_map[url] = device_id
    return url_map


def _url_map_for(hosts, devices_now):
    """Build the same URL -> device map that ``compute`` uses for attribution."""
    controller_names = {
        str(_get(d, "id"))[len("controller:"):]
        for d in devices_now or []
        if str(_get(d, "id") or "").startswith("controller:")
    }
    return _prepare_url_map(hosts or [], controller_names)


def _perf_needs_routes(perf_rows, url_map, window_start, now):
    """Whether any attributable perf row has an upstream not in ``url_map``."""
    for perf in perf_rows or []:
        ts = _num(_get(perf, "ts"))
        if ts is None or ts < window_start or ts > now:
            continue
        why = _json_obj(_get(perf, "why"))
        state, _tok_s = _classify_tok_s(why.get("tok_s", _MISSING))
        if state != "valid":
            continue
        if _norm_url(_get(perf, "chosen_upstream")) not in url_map:
            return True
    return False


def _prepare_routes(route_rows):
    """model -> sorted [(finished_at, device)] for finished route lifecycle rows."""
    by_model = {}
    for row in route_rows or []:
        why = _json_obj(_get(row, "why"))
        if str(why.get("state") or "").lower() != "finished":
            continue
        finished = _num(why.get("finished_at"))
        if finished is None:
            finished = _num(_get(row, "ts"))
        actual = why.get("actual") if isinstance(why.get("actual"), dict) else {}
        device = why.get("device") or actual.get("device")
        if finished is None or not device:
            continue
        model = str(_get(row, "model") or "")
        by_model.setdefault(model, []).append((finished, str(device)))
    for rows in by_model.values():
        rows.sort(key=lambda item: item[0])
    return by_model


def _route_device(by_model, model, ts):
    rows = by_model.get(str(model or ""))
    if not rows:
        return None
    pos = bisect.bisect_left(rows, (ts - 3.0, ""))
    best = None
    while pos < len(rows) and rows[pos][0] <= ts + 3.0:
        finished, device = rows[pos]
        gap = abs(finished - ts)
        if gap <= 3.0 and (best is None or gap < best[0]):
            best = (gap, device)
        pos += 1
    return best[1] if best else None


def _resolve_device(perf, url_map, routes):
    url = _norm_url(_get(perf, "chosen_upstream"))
    if url in url_map:
        return url_map[url]
    matched = _route_device(routes, _get(perf, "model"), _num(_get(perf, "ts")) or 0.0)
    if matched:
        return matched
    # Site controllers are reached through the tunnel; keep their samples on
    # the controller even when the hosts registry has no entry for it.
    hostname = _hostname(url)
    if hostname.endswith(".tunnel.fleet"):
        first = hostname.split(".", 1)[0]
        if first:
            return "controller:" + first
    return url or "unknown"


def _inventory_history(inventory_rows):
    """Build per-device online history from caller-supplied inventory rows.

    Only used when ``compute()`` receives ``inventory_rows`` (notably tests);
    ``load()`` aggregates online coverage in SQL instead.
    """
    history = {}
    all_times = []
    for row in inventory_rows or []:
        device = str(_get(row, "device_id") or "")
        if not device or _MEDIANET_OLD_ID.match(device):
            continue
        ts = _num(_get(row, "observed_at"))
        if ts is None:
            continue
        states = _json_obj(_get(row, "states_json"))
        online = states.get("heartbeat_online")
        if not isinstance(online, bool):
            continue
        history.setdefault(device, []).append((ts, online))
        all_times.append(ts)
    packed = {}
    for device, rows in history.items():
        rows.sort(key=lambda item: item[0])
        packed[device] = ([r[0] for r in rows], [r[1] for r in rows])
    all_times.sort()
    return packed, all_times


def _online_during(history, device, bucket_start, bucket_end):
    """Whether a device was online during a bucket; Python inventory path only.

    Matches the SQL path: only snapshots inside the bucket count.
    """
    item = history.get(device)
    if not item:
        return False
    times, flags = item
    lo = bisect.bisect_left(times, bucket_start)
    hi = bisect.bisect_left(times, bucket_end)
    return any(flags[lo:hi])


def _bucket_covered(all_times, bucket_start, bucket_end):
    """Whether inventory data exists inside a bucket; Python inventory path only."""
    if not all_times:
        return False
    pos = bisect.bisect_left(all_times, bucket_start)
    return pos < len(all_times) and all_times[pos] < bucket_end


def _running_devices(devices_now, stats):
    running = []
    seen = set()
    for device in devices_now or []:
        device_id = str(_get(device, "id") or "").strip()
        if not device_id or device_id in seen:
            continue
        states = _get(device, "states") or {}
        online = states.get("heartbeat_online") if isinstance(states, dict) else None
        if online is None:
            online = _get(device, "online")
        if online is not True:
            continue
        seen.add(device_id)
        kind = str(_get(device, "kind") or "").lower()
        name = _get(device, "name") or device_id.split(":", 1)[-1]
        stat = stats.get(device_id) or {}
        # Medianet PCs are not individually attributed; their throughput lives
        # on the site controller.
        if kind == "pc":
            avg = None
            samples = 0
        else:
            avg = stat.get("avg")
            samples = int(stat.get("samples") or 0)
        yielded = bool(_get(device, "yielded") or (
            isinstance(states, dict) and states.get("user_active") is True
        ))
        running.append({"id": device_id, "name": str(name), "online": True,
                        "yielded": yielded, "avg_tok_s": _round(avg),
                        "samples": samples, "kind": kind})
    return running


def compute(perf_rows, route_rows, inventory_rows, hosts, devices_now, hours, now) -> dict:
    """Pure calculation for /gpu/metrics/toks (no DB access)."""
    if hours not in HOURS_ALLOWED:
        raise ValueError("hours must be one of " + ", ".join(str(h) for h in sorted(HOURS_ALLOWED)))
    now = float(now)
    bucket_s, bucket_count = BUCKETS[hours]
    window_start = now - hours * 3600.0

    devices_now = devices_now or []
    url_map = _url_map_for(hosts, devices_now)
    routes = _prepare_routes(route_rows or [])
    history, all_times = _inventory_history(inventory_rows or [])

    stats = {}
    valid = []
    excluded_invalid = 0
    uncollected_samples = 0
    for perf in perf_rows or []:
        ts = _num(_get(perf, "ts"))
        if ts is None or ts < window_start or ts > now:
            continue
        why = _json_obj(_get(perf, "why"))
        state, tok_s = _classify_tok_s(why.get("tok_s", _MISSING))
        if state == "uncollected":
            uncollected_samples += 1
            continue
        if state == "invalid":
            excluded_invalid += 1
            continue
        device = _resolve_device(perf, url_map, routes)
        valid.append((ts, tok_s, device))
        bucket = stats.setdefault(device, {"sum": 0.0, "samples": 0})
        bucket["sum"] += tok_s
        bucket["samples"] += 1
    for item in stats.values():
        item["avg"] = item["sum"] / item["samples"] if item["samples"] else None

    running = _running_devices(devices_now, stats)
    running_ids = {r["id"] for r in running}
    running_pcs = sum(1 for r in running if r["kind"] == "pc")
    running_total = len(running) - running_pcs
    running_with_data = [r for r in running if r["avg_tok_s"] is not None]
    running_avg = _mean([r["avg_tok_s"] for r in running_with_data])
    weighted_num = sum(r["avg_tok_s"] * r["samples"] for r in running_with_data)
    weighted_den = sum(r["samples"] for r in running_with_data)
    running_weighted = weighted_num / weighted_den if weighted_den else None

    overall_avg = _mean([v for _, v, _ in valid])
    device_means = [s["avg"] for s in stats.values() if s["avg"] is not None]

    buckets = []
    for i in range(bucket_count):
        start = window_start + i * bucket_s
        end = now if i == bucket_count - 1 else start + bucket_s
        buckets.append({"start": start, "end": end, "by_device": {}, "samples": []})
    for ts, tok_s, device in valid:
        idx = int((ts - window_start) // bucket_s)
        idx = min(max(idx, 0), bucket_count - 1)
        buckets[idx]["samples"].append(tok_s)
        buckets[idx]["by_device"].setdefault(device, []).append(tok_s)

    series = []
    for bucket in buckets:
        by_device = bucket["by_device"]
        running_means = []
        for device, values in by_device.items():
            if device in running_ids:
                running_means.append(_mean(values))
        online_count = (sum(1 for device in history
                            if _online_during(history, device, bucket["start"], bucket["end"]))
                        if _bucket_covered(all_times, bucket["start"], bucket["end"]) else None)
        series.append({
            "ts": bucket["start"],
            "running_devices_avg_tok_s": _round(_mean(running_means)),
            "overall_avg_tok_s": _round(_mean(bucket["samples"])),
            "samples": len(bucket["samples"]),
            "active_devices": len(by_device),
            "online_devices": online_count,
        })

    return {
        "hours": hours,
        "generated_at": now,
        "window_start": window_start,
        "running_devices": [
            {k: v for k, v in r.items() if k != "kind"} for r in running
        ],
        "running_avg_tok_s": _round(running_avg),
        "running_weighted_avg_tok_s": _round(running_weighted),
        "running_with_data": len(running_with_data),
        "running_total": running_total,
        "running_pcs": running_pcs,
        "overall_avg_tok_s": _round(overall_avg),
        "overall_device_mean_tok_s": _round(_mean(device_means)),
        "overall_samples": len(valid),
        "excluded_invalid": excluded_invalid,
        "uncollected_samples": uncollected_samples,
        "series": [
            {"ts": _round(x["ts"]), "running_devices_avg_tok_s": x["running_devices_avg_tok_s"],
             "overall_avg_tok_s": x["overall_avg_tok_s"], "samples": x["samples"],
             "active_devices": x["active_devices"], "online_devices": x["online_devices"]}
            for x in series
        ],
        "bucket_s": bucket_s,
        "source": "model_perf events",
    }


def _column_names(cursor):
    return [getattr(col, "name", col[0]) for col in (getattr(cursor, "description", None) or [])]


def _query(conn, sql, args):
    """Run a SELECT and return dict rows for SQLite (tuple/Row) and PostgreSQL (Row)."""
    cursor = conn.execute(sql, args)
    rows = cursor.fetchall()
    keys = _column_names(cursor)
    out = []
    for row in rows:
        if isinstance(row, dict):
            out.append(row)
            continue
        try:
            out.append({key: row[key] for key in row.keys()})
        except (AttributeError, TypeError, IndexError):
            out.append(dict(zip(keys, row)))
    return out


def _inventory_online_counts(conn, window_start, now, bucket_s, bucket_count):
    """Per-bucket inventory coverage and online-device count, aggregated in SQL.

    ``CAST((observed_at - ?) / <literal> AS INTEGER)`` is floor division for the
    non-negative offsets in this window on SQLite and is translated by fleet_db
    to ``FLOOR(...)::BIGINT`` on PostgreSQL.  Grouping by the positional output
    column keeps PostgreSQL from seeing a distinct placeholder expression in
    GROUP BY (``$1`` there) and SELECT (``$4``); it also works on SQLite.  Only
    one row per bucket crosses the process boundary instead of every inventory
    snapshot in the range.
    """
    bucket_s = int(bucket_s)
    sql = (
        "SELECT CAST((observed_at - ?) / %d AS INTEGER) AS bucket_idx, "
        "COUNT(DISTINCT device_id) AS covered_devices, "
        "COUNT(DISTINCT CASE WHEN json_valid(states_json) THEN "
        "CASE WHEN json_extract(states_json, '$.heartbeat_online') = 1 "
        "THEN device_id END ELSE NULL END) AS online_devices "
        "FROM inventory_snapshots "
        "WHERE observed_at>=? AND observed_at<=? AND device_id IS NOT NULL AND device_id<>'' "
        "AND device_id NOT LIKE 'medianet%%' "
        "GROUP BY 1"
    ) % bucket_s
    out = {}
    for row in _query(conn, sql, (window_start, window_start, now)):
        if int(_num(_get(row, "covered_devices")) or 0) <= 0:
            continue
        idx = int(_num(_get(row, "bucket_idx")) or 0)
        idx = min(max(idx, 0), bucket_count - 1)
        online = int(_num(_get(row, "online_devices")) or 0)
        out[idx] = max(out.get(idx, 0), online)
    return out


_PERF_SQL = (
    "SELECT ts, chosen_upstream, model, why FROM events "
    "WHERE kind=? AND ts>=? AND ts<=? ORDER BY ts"
)
_ROUTE_SQL = (
    "SELECT ts, model, why FROM events "
    "WHERE kind=? AND ts>=? AND ts<=? ORDER BY ts"
)


def load(db_path, hosts=None, devices_now=None, hours=24, now=None) -> dict:
    """Read the events store read-only and return ``compute``'s payload."""
    if hours not in HOURS_ALLOWED:
        raise ValueError("hours must be one of " + ", ".join(str(h) for h in sorted(HOURS_ALLOWED)))
    now = float(time.time() if now is None else now)
    window_start = now - hours * 3600.0
    perf_rows = route_rows = []
    online_by_bucket = {}
    use_pg = fleet_db.postgres_enabled()
    url_map = _url_map_for(hosts, devices_now)
    if use_pg or (db_path and os.path.exists(str(db_path))):
        conn = fleet_db.connect("events", str(db_path), readonly=True)
        try:
            perf_rows = _query(conn, _PERF_SQL, ("model_perf", window_start, now))
            if _perf_needs_routes(perf_rows, url_map, window_start, now):
                route_rows = _query(
                    conn, _ROUTE_SQL, ("route", window_start - 5.0, now + 5.0),
                )
            online_by_bucket = _inventory_online_counts(
                conn, window_start, now, BUCKETS[hours][0], BUCKETS[hours][1],
            )
        finally:
            try:
                conn.close()
            except Exception:
                pass
    result = compute(perf_rows, route_rows, [], hosts, devices_now, hours, now)
    for idx, bucket in enumerate(result["series"]):
        bucket["online_devices"] = online_by_bucket.get(idx)
    return result
