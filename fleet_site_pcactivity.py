"""Per-PC activity for the site controller's heartbeat (tunnel state frame nodes).

Each node entry gains what the hub needs to show which Medianet GPU is doing what:
  pc_loaded        [{"name", "size", "size_vram", "expires_at", "context_length"?}]: the models the PC's OWN
                   Ollama has loaded (GET /api/ps through the agent proxy, X-Fleet-Token), every
                   FLEET_SITE_PC_PS_S seconds. A PC that never produced a read gets none of the pc_loaded* keys;
                   a failed read keeps the last list and its original time (the hub ages it).
  pc_loaded_at     epoch seconds of the successful read
  pc_loaded_source "pc_ollama_ps"
  pc_loaded_error  last read failure (None after a successful read)
  pc_jobs          [{"request_id", "client", "model", "path", "started_at"}]: requests running on that PC now
  pc_inflight      the controller's booking count (routed, pinned and relay requests share it)
  pc_last_job      {"model", "request_id", "started_at", "finished_at", "outcome", "eval_count", "tokens_per_s", ...}
                   outcome "finished" | "error" | "closed" | "abandoned"; eval_count / tokens_per_s come only from the
                   final Ollama chunk (last 8 KB of the stream) and stay None when it was not seen, never estimated
  pc_activity_version 1
The request id and client come from the hub's X-Fleet-Request-Id / X-Fleet-Client request headers; the PC that answered
is named in the response headers x-served-by / x-fleet-pc (and x-fleet-job). Additive and backward compatible: every
existing node key and the frame's top-level lists are unchanged. Every hook catches its own exceptions and only logs,
so this module can never break request routing or the heartbeat.

Drop-in for an existing controller (no wholesale replacement): copy this file next to fleet_site.py and add four hooks:
  Site.handle(), right after response_headers is built:
                                       fleet_site_pcactivity.on_start(self, n, owner, headers, doc, response_headers, path=pth)
  _SiteResponse.close(), after the "with self.site.lock:" block (never inside it), outcome "finished" | "error" | "closed":
                                       fleet_site_pcactivity.on_end(self.site, self.name, self, outcome)
  Site.state_frame(), the per-PC node dict:      ... | fleet_site_pcmodels.node_fields(self, n) | fleet_site_pcactivity.node_fields(self, n)
  startup, next to fleet_site_pcmodels.start(site):  fleet_site_pcactivity.start(site)
Env: FLEET_SITE_PC_PS_S (default 5) seconds between /api/ps reads per PC; FLEET_SITE_PC_PS_TIMEOUT_S (3);
FLEET_SITE_JOB_MAX_S (1800) age after which a job that never closed is dropped as "abandoned".
"""
from __future__ import annotations

import concurrent.futures
import http.client
import json
import logging
import math
import os
import re
import secrets
import threading
import time

log = logging.getLogger("fleet_site_pcactivity")
VERSION = 1
TAIL_BYTES = 8192
_ID_BAD = re.compile(r"[^A-Za-z0-9._-]")
_CLIENT_BAD = re.compile(r"[^A-Za-z0-9._:|@/+ -]")
_PC_BAD = re.compile(r"[^A-Za-z0-9._-]")
OUTCOMES = ("finished", "error", "closed", "abandoned")


def _env_float(key: str, default: float, low: float) -> float:
    try:
        v = float(os.environ.get(key, default))
        return max(low, v) if math.isfinite(v) else default
    except ValueError:
        return default


def every_s() -> float:
    return _env_float("FLEET_SITE_PC_PS_S", 5.0, 1.0)


def timeout_s() -> float:
    return _env_float("FLEET_SITE_PC_PS_TIMEOUT_S", 3.0, 0.5)


def job_max_s() -> float:
    return _env_float("FLEET_SITE_JOB_MAX_S", 1800.0, 1.0)


def _finite(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x) and x >= 0


def _safe_pc(name) -> str:
    return _PC_BAD.sub("", str(name or ""))[:64]


def _header(headers, key: str):
    """Case-insensitive header lookup in a plain dict."""
    for k, v in (headers or {}).items():
        if str(k).lower() == key:
            return v
    return None


def clean_request_id(value):
    s = _ID_BAD.sub("", str(value))[:64] if isinstance(value, str) else ""
    return s or None


def clean_client(value):
    s = _CLIENT_BAD.sub("", str(value)).strip()[:48] if isinstance(value, str) else ""
    return s or None


# ---------------------------------------------------------------- loaded models (/api/ps)
def rows_of(models):
    """[{"name", "size", "size_vram", "expires_at", "context_length"?}] from an Ollama /api/ps "models" list (max 20),
    or None when malformed."""
    if not isinstance(models, list):
        return None
    out = []
    for m in models:
        name = (m.get("name") or m.get("model")) if isinstance(m, dict) else None
        if not isinstance(name, str) or not name.strip():
            return None
        row = {"name": name.strip()[:80], "size": m.get("size") if _finite(m.get("size")) else None,
               "size_vram": m.get("size_vram") if _finite(m.get("size_vram")) else None,
               "expires_at": m["expires_at"][:40] if isinstance(m.get("expires_at"), str) else None}
        if isinstance(m.get("context_length"), int) and not isinstance(m["context_length"], bool) and m["context_length"] > 0:
            row["context_length"] = m["context_length"]
        out.append(row)
        if len(out) >= 20:
            break
    return out


def _token(site, name: str):
    node = site.fst._read()["nodes"].get(name) or {}
    return node.get("token") if node.get("status") == "approved" else None


def probe_one(site, name: str) -> bool:
    """GET /api/ps on this PC through its agent proxy; True when a list was stored."""
    p = site.pcs.get(name)
    if not p or not p.get("ip") or not site.online(p):
        return False
    tok = _token(site, name)
    if not tok:
        return False
    conn = http.client.HTTPConnection(p["ip"], p.get("port", 11434), timeout=timeout_s())
    try:
        conn.request("GET", "/api/ps", headers={"X-Fleet-Token": tok})
        r = conn.getresponse()
        body = r.read(1_000_000)
        if r.status != 200:
            raise ValueError(f"/api/ps answered {r.status}")
        rows = rows_of((json.loads(body or b"{}") or {}).get("models"))
        if rows is None:
            raise ValueError("malformed /api/ps")
    except Exception as exc:  # keep the last list and its time; the hub ages it
        with site.lock:
            p["pc_loaded_error"] = f"{type(exc).__name__}: {exc}"[:200]
        return False
    finally:
        conn.close()
    with site.lock:
        p.update(pc_loaded=rows, pc_loaded_at=time.time(), pc_loaded_source="pc_ollama_ps", pc_loaded_error=None)
    return True


def probe_due(site, now=None) -> list:
    """Read every online, approved PC whose list is older than FLEET_SITE_PC_PS_S (in parallel: one slow PC must not
    delay the others)."""
    now = time.time() if now is None else now
    period, due = every_s(), []
    for n, p in list(site.pcs.items()):
        if now - p.get("_pc_ps_tried", 0) < period:
            continue
        p["_pc_ps_tried"] = now
        due.append(n)
    if not due:
        return []
    done = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(due)), thread_name_prefix="pc-ps") as pool:
        for n, ok in zip(due, pool.map(lambda n: _safe(probe_one, site, n), due)):
            if ok:
                done.append(n)
    return done


def _safe(fn, *a):
    try:
        return fn(*a)
    except Exception as exc:
        log.warning("per-PC activity: %s", exc)
        return None


def start(site) -> threading.Thread:
    def loop():
        while True:
            try:
                probe_due(site)
            except Exception as exc:  # never let the loop die
                log.warning("per-PC /api/ps probe: %s", exc)
            time.sleep(1)
    t = threading.Thread(target=loop, daemon=True, name="pc-activity")
    t.start()
    return t


# ---------------------------------------------------------------- per-PC jobs
def final_stats(tail) -> dict:
    """eval_count / tokens_per_s from the last NDJSON / JSON line of an Ollama reply tail, else Nones (never estimated)."""
    out = {"eval_count": None, "tokens_per_s": None}
    try:
        lines = [ln for ln in bytes(tail or b"")[-TAIL_BYTES:].strip().split(b"\n") if ln.strip()]
        doc = json.loads(lines[-1]) if lines else None
        if not isinstance(doc, dict):
            return out
        ec, ed = doc.get("eval_count"), doc.get("eval_duration")
        if _finite(ec) and _finite(ed) and ec > 0 and ed > 0:
            out["eval_count"] = int(ec)
            out["tokens_per_s"] = round(ec / (ed / 1e9), 1)
    except Exception:
        pass
    return out


def _watch_stream(owner, job: dict) -> None:
    """Keep the last TAIL_BYTES of the PC's reply on the job: wraps the response's read(), nothing else changes."""
    resp = getattr(owner, "response", None)
    read = getattr(resp, "read", None)
    if resp is None or read is None:
        return
    tail = job["_tail"] = bytearray()

    def read_and_note(*args, **kwargs):
        chunk = read(*args, **kwargs)
        if chunk:
            tail.extend(chunk)
            del tail[:-TAIL_BYTES]
        return chunk
    resp.read = read_and_note


def on_start(site, name: str, owner, req_headers, doc, response_headers, path=None) -> None:
    """The controller picked PC `name` and has its response headers: record the job, name the PC in the headers."""
    try:
        safe = _safe_pc(name)
        job = {"job_id": secrets.token_hex(6), "request_id": clean_request_id(_header(req_headers, "x-fleet-request-id")),
               "client": clean_client(_header(req_headers, "x-fleet-client")),
               "model": doc.get("model") if isinstance(doc, dict) and isinstance(doc.get("model"), str) else None,
               "path": path[:80] if isinstance(path, str) else None, "started_at": time.time()}
        response_headers["x-served-by"] = response_headers["x-fleet-pc"] = safe
        response_headers["x-fleet-job"] = job["job_id"]
        try:
            _watch_stream(owner, job)
        except Exception as exc:
            log.warning("per-PC activity: reply tail not tracked: %s", exc)
        with site.lock:
            p = site.pcs.get(name)
            if p is not None:
                p.setdefault("_pc_jobs", {})[job["job_id"]] = job
        try:
            owner.pc_job_id = job["job_id"]
        except Exception:
            pass
    except Exception as exc:
        log.warning("per-PC activity on_start: %s", exc)


def _last_job(job: dict, outcome: str, now: float) -> dict:
    return {"job_id": job.get("job_id"), "model": job.get("model"), "request_id": job.get("request_id"), "client": job.get("client"),
            "started_at": job.get("started_at"), "finished_at": now, "outcome": outcome if outcome in OUTCOMES else "closed",
            **final_stats(job.get("_tail"))}


def on_end(site, name: str, owner, outcome: str) -> None:
    """The response was finished, failed or closed: drop the job, remember it as the PC's last one."""
    try:
        jid = getattr(owner, "pc_job_id", None)
        now = time.time()
        with site.lock:
            p = site.pcs.get(name)
            job = (p.get("_pc_jobs") or {}).pop(jid, None) if p is not None and jid else None
            if job is not None:
                p["pc_last_job"] = _last_job(job, outcome, now)
    except Exception as exc:
        log.warning("per-PC activity on_end: %s", exc)


def note_relay_start(site, name: str, lease: str) -> None:
    """A relay request booked the PC (same `inflight` booking as every other request): show it as the PC's running job."""
    try:
        with site.lock:
            p = site.pcs.get(name)
            if p is not None:
                p.setdefault("_pc_jobs", {})["relay:" + lease] = {"job_id": "relay:" + lease, "request_id": None, "client": "relay",
                                                                  "model": None, "path": "relay", "started_at": time.time()}
    except Exception as exc:
        log.warning("per-PC activity note_relay_start: %s", exc)


def note_relay_end(site, name: str, lease: str, outcome: str = "finished") -> None:
    try:
        with site.lock:
            p = site.pcs.get(name)
            job = (p.get("_pc_jobs") or {}).pop("relay:" + lease, None) if p is not None else None
            if job is not None:
                p["pc_last_job"] = _last_job(job, outcome, time.time())
    except Exception as exc:
        log.warning("per-PC activity note_relay_end: %s", exc)


def reap(site, name: str, now=None) -> None:
    """Jobs older than FLEET_SITE_JOB_MAX_S never closed: dropped as 'abandoned' (kept as the PC's last job)."""
    now = time.time() if now is None else now
    limit = job_max_s()
    with site.lock:
        p = site.pcs.get(name)
        jobs = (p or {}).get("_pc_jobs") or {}
        for jid in [j for j, job in jobs.items() if now - job.get("started_at", now) > limit]:
            p["pc_last_job"] = _last_job(jobs.pop(jid), "abandoned", now)


def node_fields(site, name: str) -> dict:
    """The extra keys of this PC's state-frame node (see the module docstring)."""
    try:
        reap(site, name)
        with site.lock:
            p = site.pcs.get(name) or {}
            jobs = sorted(((p.get("_pc_jobs") or {}).values()), key=lambda j: j.get("started_at") or 0)
            out = {}
            if isinstance(p.get("pc_loaded"), list):
                out.update(pc_loaded=[dict(r) for r in p["pc_loaded"]], pc_loaded_at=p.get("pc_loaded_at"),
                           pc_loaded_source=p.get("pc_loaded_source"), pc_loaded_error=p.get("pc_loaded_error"))
            out.update(pc_jobs=[{k: j.get(k) for k in ("request_id", "client", "model", "path", "started_at")} for j in jobs],
                       pc_inflight=max(0, int(p.get("inflight") or 0)), pc_last_job=dict(p["pc_last_job"]) if p.get("pc_last_job") else None,
                       pc_activity_version=VERSION)
            return out
    except Exception as exc:
        log.warning("per-PC activity node_fields: %s", exc)
        return {}
