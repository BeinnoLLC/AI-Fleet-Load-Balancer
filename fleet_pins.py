"""Append-only per-GPU warm-model pins using the shared routing schema.

Routing may call :func:`pinned_models_for_host`; this module deliberately does
not alter placement, eviction, or routing behaviour itself.
"""
from __future__ import annotations

import sqlite3
import threading
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import fleet_vramfit

_lock = threading.RLock()
PIN_COLUMNS = ["id", "host", "gpu", "model", "kind", "reason", "created_at", "expires_at",
               "released_at", "released_reason", "source"]

SCHEMA = """
CREATE TABLE IF NOT EXISTS gpu_pins(id INTEGER PRIMARY KEY, host TEXT NOT NULL, gpu INTEGER NOT NULL, model TEXT NOT NULL, kind TEXT NOT NULL CHECK(kind IN ('always','daily')), reason TEXT, created_at REAL NOT NULL, expires_at REAL, released_at REAL, released_reason TEXT, source TEXT)
"""

CAIRO = ZoneInfo("Africa/Cairo")


def _conn(db):
    if isinstance(db, sqlite3.Connection):
        db.row_factory = sqlite3.Row
        return db, False
    c = sqlite3.connect(str(db), check_same_thread=False)
    c.row_factory = sqlite3.Row
    return c, True


def init(db):
    c, close = _conn(db)
    try:
        with c:
            c.executescript(SCHEMA)
            actual = [row[1] for row in c.execute("PRAGMA table_info(gpu_pins)")]
            if actual != PIN_COLUMNS:
                raise RuntimeError(f"gpu_pins schema mismatch: expected {PIN_COLUMNS}, got {actual}")
    finally:
        if close:
            c.close()


def validate_pin(size_bytes, vram_mb, existing_pins_bytes=0):
    """Return ``(allowed, reason)`` using the fleet's VRAM-only fit rule."""
    if not isinstance(vram_mb, (int, float)) or isinstance(vram_mb, bool) or vram_mb <= 0:
        return False, "VRAM not collected"
    if not isinstance(size_bytes, (int, float)) or isinstance(size_bytes, bool) or size_bytes <= 0:
        return False, "size not collected"
    existing = max(0, float(existing_pins_bytes or 0))
    need = fleet_vramfit.need_mb(float(size_bytes) / 1e9)
    # need_mb includes one fixed runtime overhead, so apply it once to the
    # combined weights rather than once per pinned model.
    total_need = fleet_vramfit.need_mb((existing + float(size_bytes)) / 1e9)
    if need > float(vram_mb) + 1e-9:
        return False, "model spills to CPU"
    if total_need > float(vram_mb) + 1e-9:
        return False, "sum of active pins exceeds measured VRAM"
    return True, "fits fully in measured VRAM"


def _daily_expiry(now):
    local = datetime.fromtimestamp(now, CAIRO)
    return (datetime(local.year, local.month, local.day, tzinfo=CAIRO) + timedelta(days=1)).timestamp()


def add_pin(db, host, gpu, model, kind="always", reason=None, source="settings",
            size_bytes=None, vram_mb=None, existing_pins_bytes=0, now=None):
    """Add a pin after the caller supplies current measured fit evidence.

    Model sizes deliberately do not live in the shared table. Callers must sum
    the current telemetry sizes of active pins and pass ``existing_pins_bytes``.
    """
    if kind not in ("always", "daily"):
        raise ValueError("kind must be always or daily")
    ok, why = validate_pin(size_bytes, vram_mb, existing_pins_bytes)
    if not ok:
        raise ValueError(why)
    now = time.time() if now is None else float(now)
    expires_at = _daily_expiry(now) if kind == "daily" else None
    c, close = _conn(db)
    try:
        with _lock, c:
            duplicate = c.execute(
                "SELECT 1 FROM gpu_pins WHERE host=? AND gpu=? AND model=? "
                "AND released_at IS NULL AND (expires_at IS NULL OR expires_at>?) LIMIT 1",
                (str(host), int(gpu), str(model), now),
            ).fetchone()
            if duplicate:
                raise ValueError("model is already pinned on this GPU")
            cur = c.execute(
                "INSERT INTO gpu_pins(host,gpu,model,kind,reason,created_at,expires_at,released_at,released_reason,source) "
                "VALUES(?,?,?,?,?,?,?,NULL,NULL,?)",
                (str(host), int(gpu), str(model), kind, reason, now, expires_at, source),
            )
            row = c.execute("SELECT * FROM gpu_pins WHERE id=?", (cur.lastrowid,)).fetchone()
            return dict(row)
    finally:
        if close:
            c.close()


def release_pin(db, pin_id=None, host=None, gpu=None, model=None,
                released_reason="released from settings", now=None):
    if pin_id is None and (host is None or gpu is None or model is None):
        raise ValueError("give id or host, gpu and model")
    now = time.time() if now is None else float(now)
    c, close = _conn(db)
    try:
        with _lock, c:
            if pin_id is not None:
                cur = c.execute(
                    "UPDATE gpu_pins SET released_at=?,released_reason=? WHERE id=? "
                    "AND released_at IS NULL AND (expires_at IS NULL OR expires_at>?)",
                    (now, released_reason, int(pin_id), now),
                )
            else:
                cur = c.execute(
                    "UPDATE gpu_pins SET released_at=?,released_reason=? WHERE host=? AND gpu=? AND model=? "
                    "AND released_at IS NULL AND (expires_at IS NULL OR expires_at>?)",
                    (now, released_reason, str(host), int(gpu), str(model), now),
                )
            if not cur.rowcount:
                raise ValueError("active pin not found")
            return True
    finally:
        if close:
            c.close()


def active_pins(db, host=None, gpu=None, now=None):
    now = time.time() if now is None else float(now)
    c, close = _conn(db)
    try:
        clauses = ["released_at IS NULL", "(expires_at IS NULL OR expires_at>?)"]
        args = [now]
        if host is not None:
            clauses.append("host=?")
            args.append(str(host))
        if gpu is not None:
            clauses.append("gpu=?")
            args.append(int(gpu))
        q = "SELECT * FROM gpu_pins WHERE " + " AND ".join(clauses) + " ORDER BY id"
        return [dict(r) for r in c.execute(q, args).fetchall()]
    finally:
        if close:
            c.close()


def list_pins(db, active_only=True, now=None):
    if active_only:
        return active_pins(db, now=now)
    c, close = _conn(db)
    try:
        return [dict(r) for r in c.execute("SELECT * FROM gpu_pins ORDER BY id").fetchall()]
    finally:
        if close:
            c.close()


def pins_for(db, host, gpu):
    return active_pins(db, host, gpu)


def pinned_models_for_host(db, host):
    """Active models routing can keep warm (keep_alive=-1 / warm-on-start)."""
    return sorted({r["model"] for r in active_pins(db, host=host)})


def suggestions(gpu, installed_models, usage_counts=None):
    vram = gpu.get("vram_total_mb") or gpu.get("memory_total_mb")
    counts = usage_counts or {}
    out = []
    for m in installed_models or []:
        row = m if isinstance(m, dict) else {"name": str(m)}
        name, size = row.get("name") or row.get("model"), row.get("size") or row.get("size_bytes")
        ok, why = validate_pin(size, vram, 0)
        if ok:
            out.append({"model": name, "size_bytes": size, "source": "suggested by fit",
                        "reason": why, "usage_count": counts.get(name, 0)})
    return sorted(out, key=lambda x: (-x["usage_count"], x["model"] or ""))
