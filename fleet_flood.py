#!/usr/bin/env python3
"""Fleet flood test: fire N parallel requests at the live front and judge the routing.

    .venv/bin/python fleet_flood.py --front http://127.0.0.1:11434 [--n 10] [--models a,b] [--api v1|native] [--timeout 180]

What it records per request: model, HTTP status, latency, TTFT (streaming), reply snippet and the device
that served it. The device comes only from real data the front itself produced: the x-served-by response
header, the route events in the front's events SQLite, or the /fleet/live routes. Anything else is the
literal string "not collected" -- never a guess.

Verdicts: spread (devices used, peak concurrency), no false busy (every 503/shed is checked against the
host slots sampled from /fleet/live before and during the burst) and inventory match (the serving device's
heartbeat/inventory report must list the model; "reported" lists are labelled unverified).
Every run is appended to the app SQLite (flood_runs / flood_requests); nothing is ever pruned or deleted.
Exit code: 0 PASS, 1 FAIL (false busy, inventory mismatch, or no request succeeded), 2 usage/unreachable.
"""
import argparse
import asyncio
import json
import os
import re
import sqlite3
import sys
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Optional

import httpx

import fleet_db

NOT_COLLECTED = "not collected"
TOOL_VERSION = 1

LIGHT_MODELS = ["qwen3:0.6b", "gemma3:1b", "qwen3:1.7b", "llama3.2:3b", "qwen2.5-coder:1.5b"]
MID_MODELS = ["qwen3:4b", "qwen2.5:7b", "gemma3:4b"]
HEAVY_MODELS = ["glm-4.7-flash"]
DEFAULT_MODELS = LIGHT_MODELS + MID_MODELS + HEAVY_MODELS
PROMPT = "Reply with the single word: ok"
NUM_PREDICT = 8

_IPV4 = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}(?::\d+)?\b")


# --------------------------------------------------------------------------- small helpers
def mask(text: Any, limit: int = 400) -> Optional[str]:
    """Never store or print raw addresses."""
    if text is None:
        return None
    return _IPV4.sub("x.x.x.x", str(text))[:limit]


def iso(ts: Optional[float]) -> Optional[str]:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat() if ts else None


def canon_name(value: Any) -> Optional[str]:
    """Comparable device/host name: lower case, without the server:/controller: id prefix."""
    if not isinstance(value, str) or not value.strip():
        return None
    v = value.strip().lower()
    for p in ("server:", "controller:"):
        if v.startswith(p):
            v = v[len(p):]
    return v


def looks_like_address(value: Any) -> bool:
    return isinstance(value, str) and ("://" in value or bool(_IPV4.search(value)) or value.startswith("url:"))


def canon_model(name: Any) -> Optional[str]:
    """Model identity for comparisons: ':latest' and the front's '-ctx64k' variant tags are the same model."""
    if not isinstance(name, str):
        return None
    n = name.strip().lower()
    n = re.sub(r"-ctx\d+k$", "", n)
    n = re.sub(r":latest$", "", n)
    n = re.sub(r"(:[^:]*?)-ctx\d+k$", r"\1", n)
    return n


def model_in(names, model: str) -> bool:
    want = canon_model(model)
    return any(canon_model(n) == want for n in names)


# --------------------------------------------------------------------------- shed ("why") parsing
def split_top(text: str, sep: str = ";") -> list:
    """Split on sep outside (...) and [...] (the why text nests '; ' inside both)."""
    out, depth, cur = [], 0, []
    for ch in text:
        if ch in "([":
            depth += 1
        elif ch in ")]":
            depth = max(0, depth - 1)
        if ch == sep and depth == 0:
            out.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
    out.append("".join(cur).strip())
    return [s for s in out if s]


_PREFIX = re.compile(r"^(?:fleet busy:\s*)?no capable host had a free slot for [^(]*\([^)]*\):\s*", re.I)
_TAIL = re.compile(r"^(\d+ still queued|retry-after\b.*|retry in\b.*)$", re.I)
_HOST = re.compile(r"^([^:\s][^:]*?):\s+(.+)$", re.S)


def parse_shed_why(text: Any) -> dict:
    """Parse the front's 'no capable host had a free slot...' text into per-host reasons.

    Returns {"parsed": bool, "hosts": {name: reason}, "tail": [...]}. Anything that is not the
    per-host format (e.g. a single-host 'X at capacity N') is parsed=False: it can't be audited.
    """
    s = str(text or "")
    s = re.sub(r"^.*?fleet busy:\s*", "", s, flags=re.I | re.S) if re.search(r"fleet busy:", s, re.I) else s
    s = re.sub(r";\s*retry in \d+s\s*$", "", s)
    m = _PREFIX.match(s)
    if not m:
        return {"parsed": False, "hosts": {}, "tail": []}
    hosts, tail = {}, []
    for seg in split_top(s[m.end():]):
        if _TAIL.match(seg):
            tail.append(seg)
            continue
        hm = _HOST.match(seg)
        if hm:
            hosts[hm.group(1).strip()] = hm.group(2).strip()
        else:
            tail.append(seg)
    return {"parsed": bool(hosts), "hosts": hosts, "tail": tail}


_FULL = re.compile(r"^full (\d+)/(\d+)")
_STRUCTURAL = ("routing disabled", "offline", "gpu leased", "yielded to its user", "hot ", "reserved for heavy",
               "model not on its", "too small for", "no medianet pc can take it", "already failed")


def classify_reason(reason: str) -> str:
    """full | free | free_cold | half_open | circuit_open | structural | other."""
    r = (reason or "").strip().lower()
    m = _FULL.match(r)
    if m:
        return "full" if int(m.group(1)) >= int(m.group(2)) else "free"
    if r.startswith("free but cold"):
        return "free_cold"
    if r.startswith("free "):
        return "free"
    if r.startswith("circuit half_open") or r.startswith("circuit half-open"):
        return "half_open"
    if r.startswith("circuit"):
        return "circuit_open"
    if any(r.startswith(p) for p in _STRUCTURAL):
        return "structural"
    return "other"


# --------------------------------------------------------------------------- live samples / inventory
def compact_live(live: dict, t_local: float) -> dict:
    """Keep only what the verdicts need from a /fleet/live payload (no addresses, no clients)."""
    hosts = {}
    for h in (live or {}).get("hosts") or []:
        name = h.get("name")
        if not name:
            continue
        hosts[name] = {"state": h.get("state"), "slots": h.get("slots"), "inflight": h.get("inflight_count"),
                       "route": h.get("route"), "device_id": h.get("device_id"),
                       "queue_depth": h.get("queue_depth")}
    return {"t": t_local, "front_ts": (live or {}).get("ts"), "sample_data": bool((live or {}).get("sample")),
            "queue_depth": ((live or {}).get("queue") or {}).get("depth"), "hosts": hosts}


def free_slots(host: Optional[dict]) -> Optional[int]:
    """Free slots from a sampled host row, or None when slots/inflight were not collected."""
    if not host:
        return None
    s, i = host.get("slots"), host.get("inflight")
    if isinstance(s, bool) or isinstance(i, bool) or not isinstance(s, int) or not isinstance(i, int):
        return None
    return s - i


def nearest_sample(samples: list, t: float) -> Optional[dict]:
    real = [s for s in samples if s and not s.get("sample_data") and s.get("hosts")]
    return min(real, key=lambda s: abs(s["t"] - t)) if real else None


def normalize_inventory(devices: list) -> dict:
    """{canonical name: {'models': [..], 'status': ..., 'label': ..., 'kind': ..., 'id': ...}} from /gpu/devices.

    A controller (Medianet) is the union of its PCs' lists; its status is the weakest PC status.
    """
    out, by_ctrl = {}, {}
    for d in devices or []:
        if not isinstance(d, dict):
            continue
        names = [m.get("name") if isinstance(m, dict) else m for m in (d.get("models") or [])]
        status = d.get("model_inventory_status") or ("collected" if d.get("models_collected") else None)
        entry = {"id": d.get("id"), "name": d.get("name"), "kind": d.get("kind"), "models": [n for n in names if n],
                 "status": status, "label": d.get("model_inventory_label"),
                 "source": d.get("model_inventory_source"), "online": (d.get("states") or {}).get("heartbeat_online")}
        for key in (canon_name(d.get("id")), canon_name(d.get("name"))):
            if key and (key not in out or d.get("kind") != "controller"):
                out[key] = entry
        ctrl = (d.get("controller") or {}).get("id") if isinstance(d.get("controller"), dict) else None
        if ctrl and d.get("kind") == "pc":
            by_ctrl.setdefault(canon_name(ctrl), []).append(entry)
    for ckey, pcs in by_ctrl.items():
        verified = [p for p in pcs if p["status"] == "verified"]
        reported = [p for p in pcs if p["status"] == "reported"]
        pool = verified or reported
        entry = {"id": "controller:" + str(ckey), "name": ckey, "kind": "controller",
                 "models": sorted({m for p in pool for m in p["models"]}),
                 "status": "verified" if verified else ("reported" if reported else (pcs[0]["status"] if pcs else None)),
                 "label": None if verified else (reported[0]["label"] if reported else None),
                 "source": "union of %d PC(s)" % len(pool), "online": any(p["online"] for p in pcs)}
        out[ckey] = entry
    return out


def inventory_from_snapshots(conn: sqlite3.Connection) -> Optional[list]:
    """Latest inventory_snapshots device_json per device (the same rows the front stores), or None."""
    try:
        rows = conn.execute("SELECT device_json FROM inventory_snapshots WHERE id IN "
                            "(SELECT max(id) FROM inventory_snapshots GROUP BY device_id)").fetchall()
        return [json.loads(r[0]) for r in rows]
    except (*fleet_db.DB_ERRORS, ValueError, TypeError):
        return None


def check_inventory(device: Optional[str], model: str, inv: dict) -> dict:
    """Is the model on the serving device's own report? Only a present list that lacks it is a MISMATCH."""
    if not device or device == NOT_COLLECTED:
        return {"verdict": "not_checked", "detail": "device " + NOT_COLLECTED}
    entry = inv.get(canon_name(device))
    if entry is None:
        return {"verdict": "not_checked", "detail": "no inventory report for this device (" + NOT_COLLECTED + ")"}
    status = entry.get("status")
    names = entry.get("models") or []
    if status == "verified":
        ok = model_in(names, model)
        return {"verdict": "ok" if ok else "mismatch", "basis": "verified",
                "detail": "model %s the verified inventory" % ("on" if ok else "NOT on")}
    if status == "reported" and names:
        ok = model_in(names, model)
        label = entry.get("label") or "reported by the controller, unverified"
        return {"verdict": "ok_unverified" if ok else "mismatch", "basis": "reported",
                "detail": "model %s the list (%s)" % ("on" if ok else "NOT on", label)}
    return {"verdict": "not_checked", "detail": "inventory %s (%s)" % (status or NOT_COLLECTED, "not verified, no list to compare")}


# --------------------------------------------------------------------------- attribution
def read_route_groups(db_path: str, t0: float, t1: float, models: set) -> Optional[list]:
    """Route lifecycle events (kind='route') in [t0, t1] grouped per request id, from the events SQLite.

    Returns None when the DB can't be read (the caller then uses /fleet/live routes).
    """
    if not db_path or (not fleet_db.postgres_enabled() and not os.path.exists(db_path)):
        return None
    try:
        conn = fleet_db.connect("events", db_path, readonly=True, timeout=3.0)
        try:
            conn.execute("PRAGMA query_only=1")
            rows = conn.execute("SELECT id, ts, model, why FROM events WHERE kind='route' AND ts>=? AND ts<=? ORDER BY id",
                                (t0, t1)).fetchall()
        finally:
            conn.close()
    except fleet_db.DB_ERRORS:
        return None
    groups: dict = {}
    for eid, ts, model, why in rows:
        try:
            tr = json.loads(why or "{}")
        except (ValueError, TypeError):
            continue
        if not isinstance(tr, dict) or model not in models:
            continue
        g = groups.setdefault(tr.get("request_id", str(eid)), {"request_id": tr.get("request_id", str(eid)),
                                                              "model": model, "devices": [], "states": [],
                                                              "first_ts": ts, "last_ts": ts, "final_device": None,
                                                              "finished": False})
        g["last_ts"] = max(g["last_ts"], ts)
        g["states"].append(tr.get("state"))
        dev = tr.get("device")
        if dev and (not g["devices"] or g["devices"][-1] != dev):
            g["devices"].append(dev)
        if tr.get("state") == "finished":
            g["finished"] = True
            g["final_device"] = dev or g["final_device"]
        if tr.get("fallback_from"):
            g["rerouted_from"] = tr["fallback_from"]
    for g in groups.values():
        if g["final_device"] is None and g["devices"]:
            g["final_device"] = g["devices"][-1]
    return list(groups.values())


def groups_from_live(live: Optional[dict]) -> list:
    """The same shape from /fleet/live routes (finished/started entries that name a device)."""
    out = []
    for r in (live or {}).get("routes") or []:
        dev = r.get("device_name") or r.get("device")
        t_end = r.get("finished_at") or r.get("ts")
        t_start = r.get("started_at") or r.get("queued_at") or r.get("ts")
        if not r.get("model") or not t_end:
            continue
        out.append({"request_id": r.get("request_id"), "model": r.get("model"), "devices": [dev] if dev else [],
                    "states": [r.get("state")], "first_ts": t_start or t_end, "last_ts": t_end,
                    "final_device": dev if r.get("state") == "finished" else dev, "finished": r.get("state") == "finished"})
    return out


def _strip_prefix(dev: str) -> str:
    return dev.split(":", 1)[1] if dev.split(":", 1)[0] in ("server", "controller") and ":" in dev else dev


def attribute(rec: dict, groups: list, tol: float, name_of_id: dict, skew: float = 0.0) -> dict:
    """Pick the device for one successful request from route-event groups; never guess.

    A group matches when it is the same model and its last event lands within tol of the request's end.
    Several matching groups naming different devices -> ambiguous -> not collected.
    """
    t_end = rec["t_end"] + skew
    t_start = rec["t_start"] + skew
    cands = [g for g in groups if g["model"] == rec["model"] and g["finished"]
             and abs(g["last_ts"] - t_end) <= tol and g["first_ts"] >= t_start - tol]
    devs = {}
    for g in cands:
        d = g["final_device"]
        if d:
            devs[d] = g
    if not devs:
        return {"device": NOT_COLLECTED, "source": None, "note": "no matching finished route event"}
    if len(devs) > 1:
        return {"device": NOT_COLLECTED, "source": None,
                "note": "ambiguous: %d route events with different devices match" % len(devs)}
    raw, g = next(iter(devs.items()))
    name = name_of_id.get(raw) or (None if looks_like_address(raw) else _strip_prefix(raw))
    if not name:
        return {"device": NOT_COLLECTED, "source": None, "note": "route event names an address only"}
    out = {"device": name, "source": "route events", "request_id": g.get("request_id"),
           "device_id": raw if raw != name else None, "note": None}
    if len(g["devices"]) > 1:
        out["rerouted_via"] = [name_of_id.get(d) or (None if looks_like_address(d) else _strip_prefix(d)) or "unnamed" for d in g["devices"][:-1]]
    return out


# --------------------------------------------------------------------------- verdicts
def peak_concurrency(windows: list) -> int:
    events = sorted([(a, 1) for a, b in windows] + [(b, -1) for a, b in windows], key=lambda e: (e[0], e[1]))
    cur = peak = 0
    for _, d in events:
        cur += d
        peak = max(peak, cur)
    return peak


def spread_verdict(recs: list) -> dict:
    ok = [r for r in recs if r["status"] == 200]
    by_dev: dict = {}
    for r in ok:
        by_dev.setdefault(r["device"], []).append(r)
    per_dev_peak = {d: peak_concurrency([(r["t_start"], r["t_end"]) for r in rs]) for d, rs in by_dev.items()}
    starts = [r["t_start"] for r in recs]
    named = [d for d in by_dev if d != NOT_COLLECTED]
    notes = []
    if len(ok) >= 3 and len(by_dev) == 1:
        notes.append("WARN single_device: all %d successful requests landed on one device" % len(ok))
    unknown = sum(1 for r in ok if r["device"] == NOT_COLLECTED)
    if unknown:
        notes.append("WARN device " + NOT_COLLECTED + " for %d of %d successful request(s): spread/inventory not judged for them" % (unknown, len(ok)))
    if starts and max(starts) - min(starts) > 1.0:
        notes.append("WARN launch_skew: requests were not launched within 1s of each other")
    return {"devices": {d: len(rs) for d, rs in by_dev.items()}, "n_devices_named": len(named),
            "peak_concurrent_total": peak_concurrency([(r["t_start"], r["t_end"]) for r in recs]),
            "peak_concurrent_served": peak_concurrency([(r["t_start"], r["t_end"]) for r in ok]),
            "peak_concurrent_per_device": per_dev_peak,
            "launch_spread_ms": round((max(starts) - min(starts)) * 1000, 1) if starts else None,
            "notes": notes}


def false_busy(rec: dict, samples: list, inv: dict) -> dict:
    """Judge one 503/shed. verdict: FALSE_BUSY | real_busy | unverified, with per-host findings."""
    why = rec.get("shed_why") or ""
    parsed = parse_shed_why(why)
    if not parsed["parsed"]:
        return {"verdict": "unverified", "findings": [],
                "detail": "shed text has no per-host reasons, so it can't be audited"}
    sample = nearest_sample(samples, rec["t_end"])
    live = (sample or {}).get("hosts") or {}
    live_by = {canon_name(n): (n, h) for n, h in live.items()}
    findings = []
    listed = set()
    for name, reason in parsed["hosts"].items():
        key = canon_name(name)
        listed.add(key)
        kind = classify_reason(reason)
        _, h = live_by.get(key, (None, None))
        fs = free_slots(h)
        if kind == "free":
            findings.append({"host": name, "flag": "FALSE_BUSY", "why": "listed as free ('%s') yet the request was shed" % reason})
        elif kind == "free_cold":
            findings.append({"host": name, "flag": "FALSE_BUSY", "why": "free but skipped as cold ('%s')" % reason})
        elif kind == "half_open":
            if fs is not None and fs > 0:
                findings.append({"host": name, "flag": "FALSE_BUSY",
                                 "why": "circuit half_open with %d free slot(s) (sampled %.1fs from the shed)" % (fs, abs(sample["t"] - rec["t_end"]))})
            elif fs is None:
                findings.append({"host": name, "flag": "UNVERIFIED", "why": "circuit half_open; slots " + NOT_COLLECTED})
        elif kind == "circuit_open":
            if fs is not None and fs > 0:
                findings.append({"host": name, "flag": "SUSPECT",
                                 "why": "circuit open (down) with %d free slot(s); a failing host may be legitimately skipped" % fs})
        elif kind == "full":
            if fs is not None and fs > 0:
                findings.append({"host": name, "flag": "SUSPECT",
                                 "why": "reported '%s' but the nearest sample shows %d free slot(s); load may have moved" % (reason, fs)})
    for key, (name, h) in live_by.items():
        if key in listed:
            continue
        fs = free_slots(h)
        entry = inv.get(key)
        capable = bool(entry and entry.get("status") in ("verified", "reported") and model_in(entry.get("models") or [], rec["model"]))
        usable = h.get("route") is not False and h.get("state") not in ("down", "offline", "half_open")
        if fs is not None and fs > 0 and usable and capable:
            findings.append({"host": name, "flag": "FALSE_BUSY",
                             "why": "capable host (%d free slot(s), model on its inventory) not listed in the shed reasons" % fs})
    flags = {f["flag"] for f in findings}
    verdict = "FALSE_BUSY" if "FALSE_BUSY" in flags else ("unverified" if "UNVERIFIED" in flags and "SUSPECT" not in flags
                                                          else "real_busy")
    if sample is None:
        verdict = "FALSE_BUSY" if "FALSE_BUSY" in flags else "unverified"
    return {"verdict": verdict, "findings": findings, "sample_age_s": round(abs(sample["t"] - rec["t_end"]), 2) if sample else None,
            "detail": "no live sample (" + NOT_COLLECTED + ")" if sample is None else None}


def final_verdict(recs: list, fb: list, inv_checks: list, strict: bool) -> dict:
    reasons = []
    n_false = sum(1 for f in fb if f["verdict"] == "FALSE_BUSY")
    n_mis = sum(1 for c in inv_checks if c["verdict"] == "mismatch")
    n_ok = sum(1 for r in recs if r["status"] == 200)
    n_err = sum(1 for r in recs if r["status"] != 200 and r["status"] != 503)
    if n_false:
        reasons.append("%d false busy" % n_false)
    if n_mis:
        reasons.append("%d inventory mismatch" % n_mis)
    if recs and n_ok == 0:
        reasons.append("no request succeeded")
    if strict and n_err:
        reasons.append("%d request error(s) (--strict)" % n_err)
    return {"pass": not reasons, "reasons": reasons, "ok": n_ok, "shed": sum(1 for r in recs if r["status"] == 503),
            "errors": n_err, "false_busy": n_false, "inventory_mismatch": n_mis}


# --------------------------------------------------------------------------- firing
def build_request(api: str, model: str, stream: bool):
    if api == "native":
        return "/api/chat", {"model": model, "stream": stream, "messages": [{"role": "user", "content": PROMPT}],
                             "options": {"num_predict": NUM_PREDICT, "temperature": 0}}
    return "/v1/chat/completions", {"model": model, "stream": stream, "max_tokens": NUM_PREDICT, "temperature": 0,
                                    "messages": [{"role": "user", "content": PROMPT}]}


def _chunk_text(api: str, line: str) -> Optional[str]:
    line = line.strip()
    if api == "v1":
        if not line.startswith("data:"):
            return None
        line = line[5:].strip()
        if not line or line == "[DONE]":
            return None
    try:
        obj = json.loads(line)
    except ValueError:
        return None
    if api == "native":
        return (obj.get("message") or {}).get("content")
    choices = obj.get("choices") or []
    return ((choices[0].get("delta") or {}).get("content") if choices else None)


async def fire_one(client, front, idx, model, api, stream, timeout, gate, headers) -> dict:
    path, body = build_request(api, model, stream)
    await gate.wait()
    t_start = time.time()
    m0 = time.monotonic()
    rec = {"idx": idx, "model": model, "status": None, "error": None, "t_start": t_start, "t_end": None,
           "latency_ms": None, "ttft_ms": None, "snippet": None, "served_by_header": None, "shed_why": None,
           "device": NOT_COLLECTED, "device_source": None, "device_note": None, "retry_after": None}
    text = []
    try:
        async with client.stream("POST", front + path, json=body, headers=headers, timeout=timeout) as resp:
            rec["status"] = resp.status_code
            sb = resp.headers.get("x-served-by")
            rec["served_by_header"] = None if looks_like_address(sb) else sb
            rec["retry_after"] = resp.headers.get("retry-after")
            if resp.status_code == 200 and stream:
                async for line in resp.aiter_lines():
                    piece = _chunk_text(api, line)
                    if piece:
                        if rec["ttft_ms"] is None:
                            rec["ttft_ms"] = round((time.monotonic() - m0) * 1000, 1)
                        text.append(piece)
            else:
                raw = (await resp.aread()).decode("utf-8", "replace")
                if resp.status_code == 200:
                    try:
                        obj = json.loads(raw)
                        text.append(((obj.get("choices") or [{}])[0].get("message") or {}).get("content")
                                    or (obj.get("message") or {}).get("content") or "")
                    except ValueError:
                        pass
                else:
                    try:
                        err = json.loads(raw)
                        msg = err.get("error") if isinstance(err, dict) else raw
                        if isinstance(msg, dict):
                            msg = msg.get("message")
                    except ValueError:
                        msg = raw
                    rec["error"] = mask(msg, 1500)
                    if resp.status_code == 503:
                        rec["shed_why"] = mask(msg, 1500)
    except Exception as exc:  # timeout, reset, DNS: recorded, never raised
        rec["error"] = "%s: %s" % (type(exc).__name__, mask(exc, 200))
        rec["status"] = rec["status"] or 0
    rec["t_end"] = time.time()
    rec["latency_ms"] = round((time.monotonic() - m0) * 1000, 1)
    rec["snippet"] = mask("".join(t for t in text if t).strip().replace("\n", " "), 80) or None
    return rec


async def sampler(client, front, samples, stop, interval, headers):
    while not stop.is_set():
        try:
            r = await client.get(front + "/fleet/live", headers=headers, timeout=5)
            if r.status_code == 200:
                samples.append(compact_live(r.json(), time.time()))
        except Exception:
            pass
        try:
            await asyncio.wait_for(stop.wait(), interval)
        except asyncio.TimeoutError:
            pass


async def fetch_json(client, url, headers, timeout=10):
    try:
        r = await client.get(url, headers=headers, timeout=timeout)
        return r.json() if r.status_code == 200 else None
    except Exception:
        return None


def pick_models(requested: list, available: list, n: int):
    """(plan of n model names, skipped [{model, reason}]). Cycles over the models that exist."""
    have = list(available)
    ok, skipped = [], []
    for m in requested:
        if model_in(have, m) and any(canon_model(h) == canon_model(m) for h in have):
            ok.append(m)
        else:
            skipped.append({"model": m, "reason": "not in the front's /api/tags"})
    plan = [ok[i % len(ok)] for i in range(n)] if ok else []
    return plan, skipped, ok


async def run_flood(front: str, *, n: int = 10, models: Optional[list] = None, api: str = "v1", stream: bool = True,
                    timeout: float = 180.0, db: Optional[str] = None, settle: float = 3.0, tol: float = 2.0,
                    sample_interval: float = 0.4, strict: bool = False, api_key: Optional[str] = None,
                    transport=None) -> dict:
    front = front.rstrip("/")
    headers = {"User-Agent": "fleet-flood/%d" % TOOL_VERSION, "X-Fleet-Client": "fleet-flood"}
    if api_key:
        headers["Authorization"] = "Bearer " + api_key
    limits = httpx.Limits(max_connections=max(50, n * 3), max_keepalive_connections=max(50, n * 3))
    async with httpx.AsyncClient(transport=transport, limits=limits) as client:
        tags = await fetch_json(client, front + "/api/tags", headers)
        if tags is None:
            raise ConnectionError("front /api/tags not reachable at " + mask(front))
        available = [m.get("name") or m.get("model") for m in tags.get("models") or [] if isinstance(m, dict)]
        requested = models or DEFAULT_MODELS
        plan, skipped, usable = pick_models(requested, available, n)
        if not plan:
            raise LookupError("none of the requested models exist on the front: " + ", ".join(requested))
        pre = await fetch_json(client, front + "/fleet/live", headers)
        samples = []
        t_pre = time.time()
        if pre is not None:
            samples.append(compact_live(pre, t_pre))
        skew = 0.0
        if pre is not None and isinstance(pre.get("ts"), (int, float)):
            skew = pre["ts"] - t_pre
            if abs(skew) < 0.5:
                skew = 0.0
        gate, stop = asyncio.Event(), asyncio.Event()
        run_started = time.time()
        sampling = asyncio.create_task(sampler(client, front, samples, stop, sample_interval, headers))
        tasks = [asyncio.create_task(fire_one(client, front, i, m, api, stream, timeout, gate, headers))
                 for i, m in enumerate(plan)]
        await asyncio.sleep(0)
        gate.set()
        recs = await asyncio.gather(*tasks)
        await asyncio.sleep(0)
        stop.set()
        await sampling
        run_finished = time.time()
        post_live = await fetch_json(client, front + "/fleet/live", headers)
        if post_live is not None:
            samples.append(compact_live(post_live, time.time()))
        devices_payload = await fetch_json(client, front + "/gpu/devices", headers)

        recs = sorted(recs, key=lambda r: r["idx"])
        names_by_id = {}
        for s in samples:
            for name, h in s["hosts"].items():
                if h.get("device_id"):
                    names_by_id[h["device_id"]] = name
        model_set = set(plan)
        deadline = time.time() + settle
        while True:
            groups = read_route_groups(db, run_started - tol - 1 + skew, time.time() + tol + skew, model_set) if db else None
            source = "route events"
            if groups is None:  # no readable events DB: fall back to the front's own /fleet/live routes
                source = "/fleet/live routes"
                groups = groups_from_live(await fetch_json(client, front + "/fleet/live", headers))
            for r in recs:
                if r["status"] != 200:
                    continue
                if r["served_by_header"]:
                    r.update(device=r["served_by_header"], device_source="x-served-by header", device_note=None)
                    continue
                got = attribute(r, groups, tol, names_by_id, skew)
                r.update(device=got["device"], device_source=source if got.get("source") else None, device_note=got.get("note"))
                if got.get("rerouted_via"):
                    r["rerouted_via"] = got["rerouted_via"]
            if not any(r["status"] == 200 and r["device"] == NOT_COLLECTED for r in recs) or time.time() >= deadline:
                break
            await asyncio.sleep(0.5)

    # inventory: the front's live /gpu/devices first, else the stored inventory snapshots
    inv_source = NOT_COLLECTED
    devices = (devices_payload or {}).get("devices") if isinstance(devices_payload, dict) else None
    if devices:
        inv_source = "/gpu/devices"
    elif db and (fleet_db.postgres_enabled() or os.path.exists(db)):
        try:
            c = fleet_db.connect("events", db, readonly=True, timeout=3.0)
            devices = inventory_from_snapshots(c)
            c.close()
            if devices:
                inv_source = "inventory_snapshots"
        except fleet_db.DB_ERRORS:
            devices = None
    inv = normalize_inventory(devices or [])

    for r in recs:
        r["inventory"] = check_inventory(r["device"], r["model"], inv) if r["status"] == 200 else {"verdict": "n/a", "detail": "no reply"}
    fb = []
    for r in recs:
        if r["status"] == 503:
            r["false_busy"] = false_busy(r, samples, inv)
            fb.append(r["false_busy"])
    spread = spread_verdict(recs)
    inv_checks = [r["inventory"] for r in recs]
    verdict = final_verdict(recs, fb, inv_checks, strict)
    return {"run_id": uuid.uuid4().hex, "front": front, "api": api, "stream": stream, "n": n, "timeout": timeout,
            "started_at": run_started, "finished_at": run_finished, "clock_skew_s": round(skew, 3),
            "models_requested": requested, "models_skipped": skipped, "models_used": usable, "plan": plan,
            "requests": recs, "spread": spread, "false_busy": fb, "inventory_source": inv_source,
            "samples": samples, "verdict": verdict}


# --------------------------------------------------------------------------- persistence (append-only)
_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS flood_runs(id INTEGER PRIMARY KEY, run_id TEXT UNIQUE NOT NULL, started_at REAL, started_iso TEXT, "
    "finished_at REAL, front TEXT, api TEXT, stream INTEGER, n INTEGER, tool_version INTEGER, passed INTEGER, reasons_json TEXT, "
    "models_json TEXT, skipped_json TEXT, spread_json TEXT, false_busy_json TEXT, inventory_source TEXT, "
    "samples_json TEXT, summary_json TEXT)",
    "CREATE TABLE IF NOT EXISTS flood_requests(id INTEGER PRIMARY KEY, run_id TEXT NOT NULL, idx INTEGER, model TEXT, status INTEGER, "
    "error TEXT, t_start REAL, t_end REAL, latency_ms REAL, ttft_ms REAL, snippet TEXT, device TEXT, device_source TEXT, "
    "served_by_header TEXT, shed_why TEXT, false_busy TEXT, inventory_verdict TEXT, inventory_detail TEXT, detail_json TEXT)",
    "CREATE INDEX IF NOT EXISTS flood_requests_run ON flood_requests(run_id, idx)",
    "CREATE INDEX IF NOT EXISTS flood_runs_time ON flood_runs(started_at)",
)


def ensure_schema(conn: sqlite3.Connection) -> None:
    """Idempotent CREATE IF NOT EXISTS only: no DROP/DELETE/ALTER, nothing is ever pruned."""
    with conn:
        for stmt in _SCHEMA:
            conn.execute(stmt)


def save_run(db_path: str, result: dict, mirror_test_runs: bool = False) -> int:
    """Append the run and its per-request rows. Returns the number of request rows written."""
    conn = fleet_db.connect("events", db_path, timeout=30.0)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        ensure_schema(conn)
        v = result["verdict"]
        with conn:
            conn.execute(
                "INSERT INTO flood_runs(run_id,started_at,started_iso,finished_at,front,api,stream,n,tool_version,passed,reasons_json,"
                "models_json,skipped_json,spread_json,false_busy_json,inventory_source,samples_json,summary_json) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (result["run_id"], result["started_at"], iso(result["started_at"]), result["finished_at"], result["front"],
                 result["api"], int(result["stream"]), result["n"], TOOL_VERSION, int(v["pass"]), json.dumps(v["reasons"]),
                 json.dumps(result["models_used"]), json.dumps(result["models_skipped"]), json.dumps(result["spread"]),
                 json.dumps(result["false_busy"]), result["inventory_source"], json.dumps(result["samples"]),
                 json.dumps({"verdict": v, "clock_skew_s": result["clock_skew_s"], "plan": result["plan"]})))
            for r in result["requests"]:
                fbv = (r.get("false_busy") or {}).get("verdict")
                conn.execute(
                    "INSERT INTO flood_requests(run_id,idx,model,status,error,t_start,t_end,latency_ms,ttft_ms,snippet,device,device_source,"
                    "served_by_header,shed_why,false_busy,inventory_verdict,inventory_detail,detail_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (result["run_id"], r["idx"], r["model"], r["status"], r["error"], r["t_start"], r["t_end"], r["latency_ms"],
                     r["ttft_ms"], r["snippet"], r["device"], r["device_source"], r["served_by_header"], r["shed_why"], fbv,
                     r["inventory"]["verdict"], r["inventory"].get("detail"), json.dumps(r)))
        if mirror_test_runs:
            _mirror(conn, result)
    finally:
        conn.close()
    return len(result["requests"])


def _mirror(conn: sqlite3.Connection, result: dict) -> None:
    """Optional: also append one test_runs row per answered request (schema owned by fleet_store.FleetStore)."""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(test_runs)")}
    if not cols:
        return
    with conn:
        for r in result["requests"]:
            dev = None if r["device"] == NOT_COLLECTED else r["device"]
            vals = dict(observed_at=r["t_end"], device_id=dev, model=r["model"], preset="flood", prompt=PROMPT,
                        actual_device=dev, confirmed=0, confirmation=r.get("device_source"), ttft_ms=r["ttft_ms"],
                        latency_ms=r["latency_ms"], answer_snippet=r["snippet"], error_code=None if r["status"] == 200 else str(r["status"]),
                        error_message=r["error"], manual=0, batch_id=result["run_id"], result_json=json.dumps({"source": "fleet_flood", **r}))
            vals = {k: v for k, v in vals.items() if k in cols}
            conn.execute("INSERT INTO test_runs(%s) VALUES (%s)" % (",".join(vals), ",".join("?" for _ in vals)), tuple(vals.values()))


# --------------------------------------------------------------------------- output
def render(result: dict) -> str:
    lines = []
    lines.append("fleet flood  front=%s api=%s n=%d stream=%s run=%s" % (result["front"], result["api"], result["n"], result["stream"], result["run_id"][:8]))
    for s in result["models_skipped"]:
        lines.append("  SKIPPED %-22s %s" % (s["model"], s["reason"]))
    hdr = "%-3s %-22s %-6s %9s %9s  %-16s %-14s %s" % ("#", "model", "status", "lat_ms", "ttft_ms", "device", "inventory", "reply / error")
    lines.append(hdr)
    for r in result["requests"]:
        inv = r["inventory"]["verdict"]
        tail = r["snippet"] or (r["error"] or "")
        if r.get("false_busy"):
            tail = "[%s] %s" % (r["false_busy"]["verdict"], (r["error"] or "")[:60])
        lines.append("%-3d %-22s %-6s %9s %9s  %-16s %-14s %s" % (
            r["idx"], r["model"][:22], r["status"], "%.0f" % r["latency_ms"] if r["latency_ms"] is not None else "-",
            "%.0f" % r["ttft_ms"] if r["ttft_ms"] is not None else "-", str(r["device"])[:16], inv, str(tail)[:70]))
    sp = result["spread"]
    lines.append("")
    lines.append("SPREAD   devices=%s  peak concurrent=%s (served %s)  launch spread=%sms" % (
        json.dumps(sp["devices"]), sp["peak_concurrent_total"], sp["peak_concurrent_served"], sp["launch_spread_ms"]))
    for note in sp["notes"]:
        lines.append("         " + note)
    fbs = [r for r in result["requests"] if r.get("false_busy")]
    lines.append("BUSY     %d shed(s): %s" % (len(fbs), ", ".join("#%d %s" % (r["idx"], r["false_busy"]["verdict"]) for r in fbs) or "none"))
    for r in fbs:
        for f in r["false_busy"]["findings"]:
            lines.append("         #%d %s %s: %s" % (r["idx"], f["flag"], f["host"], f["why"]))
        if r["false_busy"].get("detail"):
            lines.append("         #%d %s" % (r["idx"], r["false_busy"]["detail"]))
    mism = [r for r in result["requests"] if r["inventory"]["verdict"] == "mismatch"]
    unv = [r for r in result["requests"] if r["inventory"]["verdict"] == "ok_unverified"]
    nc = [r for r in result["requests"] if r["inventory"]["verdict"] == "not_checked"]
    lines.append("INVENTORY source=%s  mismatch=%d  ok-but-unverified(reported)=%d  not checked=%d" % (result["inventory_source"], len(mism), len(unv), len(nc)))
    for r in mism + unv:
        lines.append("         #%d %s on %s: %s" % (r["idx"], r["model"], r["device"], r["inventory"]["detail"]))
    v = result["verdict"]
    lines.append("")
    lines.append("%s  ok=%d shed=%d errors=%d%s" % ("PASS" if v["pass"] else "FAIL", v["ok"], v["shed"], v["errors"],
                                                  "  (" + "; ".join(v["reasons"]) + ")" if v["reasons"] else ""))
    return "\n".join(lines)


def default_db() -> str:
    try:
        import event_log
        return event_log.DB_PATH
    except Exception:
        return os.environ.get("JEV_EVENT_DB", os.path.expanduser("~/workspace/openjev-ollama/events.db"))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--front", default="http://127.0.0.1:11434")
    ap.add_argument("--n", type=int, default=10)
    ap.add_argument("--models", default=None, help="comma-separated; default is the light/mid/heavy mix")
    ap.add_argument("--api", choices=("v1", "native"), default="v1")
    ap.add_argument("--timeout", type=float, default=180.0)
    ap.add_argument("--db", default=None, help="events SQLite (default: the front's events.db, JEV_EVENT_DB)")
    ap.add_argument("--no-stream", action="store_true", help="non-streaming requests (no TTFT)")
    ap.add_argument("--settle", type=float, default=3.0, help="seconds to wait for route events after the burst")
    ap.add_argument("--attrib-tol", type=float, default=2.0)
    ap.add_argument("--strict", action="store_true", help="also fail on non-503 request errors")
    ap.add_argument("--api-key-env", default=None, help="name of an env var holding a bearer token (never printed)")
    ap.add_argument("--mirror-test-runs", action="store_true", help="also append rows to the dashboard test_runs table")
    ap.add_argument("--no-store", action="store_true")
    ap.add_argument("--json", action="store_true", help="print the full result as JSON")
    a = ap.parse_args(argv)
    if a.n < 1:
        print("--n must be >= 1", file=sys.stderr)
        return 2
    db = a.db or default_db()
    key = os.environ.get(a.api_key_env) if a.api_key_env else None
    models = [m.strip() for m in a.models.split(",") if m.strip()] if a.models else None
    try:
        result = asyncio.run(run_flood(a.front, n=a.n, models=models, api=a.api, stream=not a.no_stream, timeout=a.timeout,
                                       db=db, settle=a.settle, tol=a.attrib_tol, strict=a.strict, api_key=key))
    except (ConnectionError, LookupError) as exc:
        print("fleet_flood: " + str(exc), file=sys.stderr)
        return 2
    print(json.dumps(result, indent=1, default=str) if a.json else render(result))
    if not a.no_store:
        try:
            n = save_run(db, result, a.mirror_test_runs)
            print("stored run %s (%d request rows) in %s" % (result["run_id"], n, os.path.basename(db)))
        except fleet_db.DB_ERRORS as exc:
            print("fleet_flood: could not store the run: %s" % exc, file=sys.stderr)
    return 0 if result["verdict"]["pass"] else 1


if __name__ == "__main__":
    sys.exit(main())
