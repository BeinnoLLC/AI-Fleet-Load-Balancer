"""Measured-VRAM placement, admission reservations, and fleet housekeeping.

The module is deliberately independent of HTTP and Ollama clients.  The front
supplies telemetry and an async ``unload(host, model)`` callback; tests can use
pure dictionaries and a temporary SQLite database.  History tables are
append-only.  Mutable rows (settings, breakers and reservations) describe
current control state, never request history.
"""
from __future__ import annotations

import asyncio
import contextvars
import json
import math
import os
import socket
import sqlite3
import threading
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Awaitable, Callable, Iterable, Optional

import fleet_pins
from starlette.requests import Request

REQUEST_PIN: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar("fleet_placement_pin", default=None)


SETTING_SPECS = {
    "breaker_errors": (int, 3, "global"),
    "breaker_cooldown_s": (float, 30.0, "global"),
    "hot_temp_c": (float, 83.0, "global"),
    "preload_enabled": (bool, True, "global"),
    "preload_lead_min": (int, 15, "global"),
    "drain": (bool, False, "machine"),
    "mem_guard_free_mb": (float, 1536.0, "gpu"),
    "heavy_wait_s": (float, 150.0, "global"),
    "spill_tolerance": (float, 0.03, "global"),
    "residency_min_s": (float, 300.0, "global"),
    "residency_max_s": (float, 3600.0, "global"),
    "eviction_margin": (float, 0.20, "global"),
    "rebalance_interval_s": (float, 900.0, "global"),
    "rebalance_max_moves": (int, 2, "global"),
    "daily_pin_threshold_rph": (float, 300.0, "global"),
    "daily_pin_release_ratio": (float, 0.35, "global"),
    "second_copy_sustain_window_s": (float, 300.0, "global"),
    "load_mb_s": (float, 1500.0, "global"),
    "kv_bytes_per_token": (float, 32768.0, "global"),
    "load_guard_used_ratio": (float, 0.90, "global"),
    "preload_min_events": (int, 2, "global"),
    "preload_keep_alive_s": (float, 900.0, "global"),
}


def hot_temp_c(engine=None, db_path=None):
    """Live threshold: persisted setting, then environment, then policy default."""
    if engine is not None:
        row = engine.conn.execute("SELECT 1 FROM placement_settings WHERE scope='global' AND target='' AND key='hot_temp_c'").fetchone()
        if row:
            return float(engine.setting("hot_temp_c"))
    elif db_path and os.path.isfile(db_path):
        try:
            with sqlite3.connect(f"file:{db_path}?mode=ro", uri=True) as conn:
                row = conn.execute("SELECT value_json FROM placement_settings WHERE scope='global' AND target='' AND key='hot_temp_c'").fetchone()
                if row:
                    return float(json.loads(row[0]))
        except (sqlite3.Error, OSError, ValueError, TypeError):
            pass
    try:
        return float(os.environ.get("FLEET_HOT_TEMP_C", 83.0))
    except ValueError:
        return 83.0

WIZARD_KEYS = {
    "breaker_cooldown_s": "breaker_cooldown",
    "preload_enabled": "usage_preload",
    "preload_lead_min": "preload_lead_time",
    "drain": "machine_drain",
    "load_guard_used_ratio": "memory_guard_percent",
}
WIZARD_ALIASES = {v: k for k, v in WIZARD_KEYS.items()}

SCHEMA = """
CREATE TABLE IF NOT EXISTS placement_settings(
  scope TEXT NOT NULL, target TEXT NOT NULL, key TEXT NOT NULL,
  value_json TEXT NOT NULL, updated_at REAL NOT NULL,
  PRIMARY KEY(scope,target,key));
CREATE TABLE IF NOT EXISTS placement_not_fits(
  id INTEGER PRIMARY KEY, ts REAL NOT NULL, host TEXT NOT NULL, gpu INTEGER NOT NULL,
  model TEXT NOT NULL, num_ctx INTEGER, size INTEGER, size_vram INTEGER, reason TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_placement_not_fits ON placement_not_fits(host,gpu,model,ts);
CREATE TABLE IF NOT EXISTS placement_reservations(
  id INTEGER PRIMARY KEY, host TEXT NOT NULL, gpu INTEGER NOT NULL, model TEXT NOT NULL,
  created_at REAL NOT NULL, expires_at REAL NOT NULL, released_at REAL, released_reason TEXT);
CREATE TABLE IF NOT EXISTS placement_breakers(
  host TEXT NOT NULL, gpu INTEGER NOT NULL, failures INTEGER NOT NULL DEFAULT 0,
  state TEXT NOT NULL DEFAULT 'closed', opened_at REAL, probe_claimed INTEGER NOT NULL DEFAULT 0,
  reason TEXT, updated_at REAL NOT NULL, PRIMARY KEY(host,gpu));
CREATE TABLE IF NOT EXISTS placement_usage(
  id INTEGER PRIMARY KEY, ts REAL NOT NULL, caller TEXT NOT NULL, model TEXT NOT NULL,
  hour INTEGER NOT NULL, host TEXT, duration_ms REAL, load_ms REAL, num_ctx INTEGER);
CREATE INDEX IF NOT EXISTS idx_placement_usage_model_ts ON placement_usage(model,ts);
CREATE INDEX IF NOT EXISTS idx_placement_usage_hour ON placement_usage(caller,model,hour,ts);
CREATE TABLE IF NOT EXISTS placement_residency(
  host TEXT NOT NULL, gpu INTEGER NOT NULL, model TEXT NOT NULL, loaded_at REAL NOT NULL,
  last_used_at REAL NOT NULL, PRIMARY KEY(host,gpu,model));
CREATE TABLE IF NOT EXISTS placement_decisions(
  id INTEGER PRIMARY KEY, ts REAL NOT NULL, kind TEXT NOT NULL, model TEXT,
  host TEXT, gpu INTEGER, decision TEXT NOT NULL, reason TEXT NOT NULL);
"""


def _gpu_index(device: dict) -> int:
    try:
        return int(device.get("gpu", device.get("index", 0)))
    except (TypeError, ValueError):
        return 0


def _model_name(row: dict) -> str:
    return str(row.get("model") or row.get("name") or "")


def _loaded(device: dict) -> list[dict]:
    return [x for x in (device.get("loaded") or device.get("models") or []) if isinstance(x, dict)]


def spill_free(row: dict, tolerance: float = 0.03) -> bool:
    """True only with positive measured weights and nearly equal VRAM bytes."""
    size, vram = row.get("size"), row.get("size_vram")
    if not isinstance(size, (int, float)) or size <= 0:
        return False
    return isinstance(vram, (int, float)) and vram > 0 and vram >= size * (1.0 - max(0.0, tolerance))


def kv_factor(kv_type: Optional[str]) -> float:
    value = str(kv_type or "f16").lower().replace("_", "")
    if "q4" in value:
        return .25
    if "q8" in value or "f8" in value:
        return .5
    if "f32" in value:
        return 2.0
    return 1.0


def required_mb(size_bytes: float, num_ctx: int = 4096, parallel: int = 1,
                kv_type: str = "f16", kv_bytes_per_token: float = 32768.0) -> float:
    """Weights + fixed compute buffers + KV cache for all parallel slots."""
    weights = max(0.0, float(size_bytes)) / 1048576.0
    kv = max(0, int(num_ctx)) * max(1, int(parallel)) * max(0.0, float(kv_bytes_per_token))
    kv = kv * kv_factor(kv_type) / 1048576.0
    return weights * 1.03 + 512.0 + kv


@dataclass
class Choice:
    device: Optional[dict]
    action: str
    reason: str


class PlacementError(ValueError):
    pass


class PlacementEngine:
    def __init__(self, db_path: str, event: Optional[Callable[..., object]] = None,
                 unload: Optional[Callable[[str, str], Awaitable[object]]] = None,
                 clock: Callable[[], float] = time.time, wizard_path: Optional[str] = None,
                 machine_name: Optional[str] = None):
        self.db_path, self.event, self.unload, self.clock = db_path, event, unload, clock
        self.defaults_provider = None
        self._lock = threading.RLock()
        self._rr: dict[tuple, int] = {}
        self.machine_name = str(machine_name or os.environ.get("FLEET_SELF_NAME") or socket.gethostname())
        self.wizard_path = str(wizard_path or (str(db_path) + ".wizard.json"))
        self.conn = sqlite3.connect(db_path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        with self.conn:
            self.conn.executescript(SCHEMA)
            if "num_ctx" not in {r[1] for r in self.conn.execute("PRAGMA table_info(placement_usage)")}:
                self.conn.execute("ALTER TABLE placement_usage ADD COLUMN num_ctx INTEGER")
        fleet_pins.init(self.conn)

    def close(self):
        self.conn.close()

    def _decision(self, kind: str, decision: str, reason: str, model=None, device=None):
        now = self.clock()
        host = (device or {}).get("host") or (device or {}).get("name")
        gpu = _gpu_index(device or {}) if device else None
        with self._lock, self.conn:
            self.conn.execute("INSERT INTO placement_decisions(ts,kind,model,host,gpu,decision,reason) VALUES(?,?,?,?,?,?,?)",
                              (now, kind, model, host, gpu, decision, reason))
        if self.event:
            self.event("placement", model=model, chosen_upstream=host, why=f"{kind}: {decision}: {reason}")

    # ---- settings ---------------------------------------------------------
    def _wizard_settings(self):
        if not self.wizard_path:
            return {}
        try:
            with open(self.wizard_path, encoding="utf-8") as f:
                value = json.load(f)
            return value if isinstance(value, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save_wizard_settings(self, changes):
        if not self.wizard_path:
            raise PlacementError("settings wizard path is unavailable")
        from fleet_settings_wizard import save_settings
        # Tests and deployments may provide an explicit path instead of the module default.
        if os.path.abspath(self.wizard_path) == os.path.abspath(__import__("fleet_settings_wizard").settings_path()):
            return save_settings(changes)
        doc = self._wizard_settings()
        doc.update(changes)
        directory = os.path.dirname(self.wizard_path)
        os.makedirs(directory, exist_ok=True)
        tmp = self.wizard_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(doc, f, indent=2, sort_keys=True)
            f.write("\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.wizard_path)
        return doc

    @staticmethod
    def _target_value(value, target, default):
        if isinstance(value, dict):
            return value.get(str(target), default)
        return value if value is not None else default

    def _wizard_value(self, key, *, machine="", gpu=None):
        alias = WIZARD_KEYS.get(key)
        if not alias:
            return None
        doc = self._wizard_settings()
        if alias not in doc:
            return None
        value = doc[alias]
        if key == "drain":
            target = machine or self.machine_name
            if not isinstance(value, dict) and target != self.machine_name:
                return None
            return bool(self._target_value(value, target, False))
        if key == "load_guard_used_ratio":
            target = f"{machine}:{int(gpu or 0)}" if machine else ""
            pct = self._target_value(value, target, value if not isinstance(value, dict) else None)
            # Older wizard files allowed 99. Clamp them on read so they cannot
            # relax the fixed cold-load ceiling or break routing after upgrade.
            return None if pct is None else min(90.0, max(50.0, float(pct))) / 100.0
        return value

    def _validate_setting(self, key, value, scope):
        if key not in SETTING_SPECS:
            raise PlacementError(f"unknown placement setting {key}")
        typ, _default, allowed = SETTING_SPECS[key]
        if scope != allowed:
            raise PlacementError(f"{key} has {allowed} scope")
        if typ is bool:
            if not isinstance(value, bool):
                raise PlacementError(f"{key} must be boolean")
        elif typ is int:
            if isinstance(value, bool) or not isinstance(value, int):
                raise PlacementError(f"{key} must be integer")
        elif isinstance(value, bool) or not isinstance(value, (int, float)):
            raise PlacementError(f"{key} must be number")
        if typ is not bool and value < 0:
            raise PlacementError(f"{key} must be non-negative")
        bounds = {
            "breaker_errors": (1, 100), "breaker_cooldown_s": (1, 86400),
            "hot_temp_c": (30, 120), "preload_lead_min": (0, 1440),
            "mem_guard_free_mb": (0, 1048576), "heavy_wait_s": (0, 3600),
            "spill_tolerance": (0, .25), "residency_min_s": (0, 86400),
            "residency_max_s": (0, 604800), "eviction_margin": (0, 1),
            "rebalance_interval_s": (30, 86400), "rebalance_max_moves": (0, 100),
            "daily_pin_threshold_rph": (0, 1000000), "daily_pin_release_ratio": (0, 1),
            "second_copy_sustain_window_s": (1, 86400), "load_mb_s": (1, 100000),
            "kv_bytes_per_token": (1, 1048576), "load_guard_used_ratio": (.5, .90),
            "preload_min_events": (1, 1000000), "preload_keep_alive_s": (1, 86400),
        }
        if key in bounds and not bounds[key][0] <= value <= bounds[key][1]:
            raise PlacementError(f"{key} must be between {bounds[key][0]} and {bounds[key][1]}")
        if key == "residency_min_s" and value > self.setting("residency_max_s"):
            raise PlacementError("residency_min_s must not exceed residency_max_s")
        if key == "residency_max_s" and value < self.setting("residency_min_s"):
            raise PlacementError("residency_max_s must not be below residency_min_s")
        return typ(value)

    def set_setting(self, key: str, value, scope: str = "global", target: str = ""):
        if key in WIZARD_ALIASES:
            key = WIZARD_ALIASES[key]
            scope = SETTING_SPECS[key][2]
            if key == "load_guard_used_ratio":
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    raise PlacementError("memory_guard_percent must be number")
                value = float(value) / 100.0
            if key == "drain" and not target:
                target = self.machine_name
        value = self._validate_setting(key, value, scope)
        target = "" if scope == "global" else str(target or "").strip()
        if scope != "global" and not target:
            raise PlacementError(f"{scope} target required")
        if key in WIZARD_KEYS:
            alias = WIZARD_KEYS[key]
            stored = value
            if key == "load_guard_used_ratio":
                stored = round(value * 100.0, 4)
            if scope != "global":
                old = self._wizard_settings().get(alias)
                values = dict(old) if isinstance(old, dict) else {}
                values[target] = stored
                stored = values
            self._save_wizard_settings({alias: stored})
            return value
        with self._lock, self.conn:
            self.conn.execute("INSERT INTO placement_settings(scope,target,key,value_json,updated_at) VALUES(?,?,?,?,?) "
                              "ON CONFLICT(scope,target,key) DO UPDATE SET value_json=excluded.value_json,updated_at=excluded.updated_at",
                              (scope, target, key, json.dumps(value), self.clock()))
        return value

    def setting(self, key: str, *, machine: str = "", gpu: Optional[int] = None):
        if key not in SETTING_SPECS:
            raise PlacementError(f"unknown placement setting {key}")
        _typ, default, scope = SETTING_SPECS[key]
        wizard = self._wizard_value(key, machine=machine, gpu=gpu)
        if wizard is not None:
            return self._validate_setting(key, wizard, scope)
        target = "" if scope == "global" else str(machine) if scope == "machine" else f"{machine}:{int(gpu or 0)}"
        row = self.conn.execute("SELECT value_json FROM placement_settings WHERE scope=? AND target=? AND key=?",
                                (scope, target, key)).fetchone()
        return json.loads(row[0]) if row else default

    def settings(self):
        rows = {(r["scope"], r["target"], r["key"]): json.loads(r["value_json"])
                for r in self.conn.execute("SELECT * FROM placement_settings")}
        return [{"key": k, "type": t.__name__, "default": d, "scope": s,
                 "value": self.setting(k, machine=self.machine_name, gpu=0) if s != "gpu" else self.setting(k, machine=self.machine_name, gpu=0),
                 **({"wizard_key": WIZARD_KEYS[k]} if k in WIZARD_KEYS else {}),
                 "overrides": [{"target": target, "value": v} for (scope, target, key), v in rows.items()
                               if scope == s and key == k]}
                for k, (t, d, s) in SETTING_SPECS.items()]

    def set_drain(self, machine: str, draining: bool):
        return self.set_setting("drain", draining, "machine", machine)

    def draining(self, machine: str) -> bool:
        return bool(self.setting("drain", machine=machine))

    # ---- fit and spill ----------------------------------------------------
    def fit(self, device: dict, size_bytes: float, *, num_ctx=4096, parallel=None,
            kv_type=None, already_loaded=False) -> tuple[bool, str, float]:
        total = device.get("vram_total_mb", device.get("memory_total_mb"))
        used = device.get("vram_used_mb", device.get("memory_used_mb"))
        if not isinstance(total, (int, float)) or total <= 0:
            return False, "VRAM not collected", 0.0
        if not isinstance(used, (int, float)) and already_loaded:
            used = 0.0  # physical-capacity-only check; free memory is irrelevant for a resident/reclaimable load
        if not isinstance(used, (int, float)):
            return False, "free VRAM not collected", 0.0
        need = required_mb(size_bytes, num_ctx, parallel or device.get("num_parallel") or 1,
                           kv_type or device.get("kv_type") or "f16", self.setting("kv_bytes_per_token"))
        if need > total:
            return False, f"not-fitting: needs {need:.0f} MB, measured GPU has {total:.0f} MB", need
        host, gpu = str(device.get("host") or device.get("name") or ""), _gpu_index(device)
        guard_ratio = self.setting("load_guard_used_ratio", machine=host, gpu=gpu)
        # Cold loads have an absolute 90% safety ceiling. The memory guard may
        # reclaim earlier, but its setting can never relax this admission rule.
        cold_limit = min(0.90, guard_ratio)
        if not already_loaded and used / total >= cold_limit:
            return False, (f"blocked: measured VRAM is {used / total:.0%} used "
                           f"(load guard {cold_limit:.0%})"), need
        reclaim = device.get("reclaimable_mb") if not already_loaded else 0.0
        reclaim = float(reclaim) if isinstance(reclaim, (int, float)) and reclaim > 0 else 0.0
        free = min(total, total - used + reclaim)
        if not already_loaded and need > free:
            return False, f"not-fitting: needs {need:.0f} MB, only {free:.0f} MB measured free", need
        return True, f"fits spill-free: needs {need:.0f} MB of {free:.0f} MB free", need

    async def inspect_spills(self, device: dict, num_ctx: Optional[int] = None) -> list[str]:
        tolerance = self.setting("spill_tolerance")
        host, gpu = str(device.get("host") or device.get("name")), _gpu_index(device)
        spilled = []
        for row in _loaded(device):
            if spill_free(row, tolerance):
                continue
            model = _model_name(row)
            if (not model or not isinstance(row.get("size"), (int, float))
                    or not isinstance(row.get("size_vram"), (int, float))):
                continue
            with self._lock, self.conn:
                self.conn.execute("INSERT INTO placement_not_fits(ts,host,gpu,model,num_ctx,size,size_vram,reason) VALUES(?,?,?,?,?,?,?,?)",
                                  (self.clock(), host, gpu, model, num_ctx, row.get("size"), row.get("size_vram"), "partial CPU offload"))
            pinned = any(p["model"] == model for p in fleet_pins.active_pins(self.conn, host, gpu, now=self.clock()))
            self._decision("spill", "unload", "partial CPU offload" + ("; active pin unhealthy" if pinned else ""), model, device)
            if self.unload:
                try:
                    await self.unload(host, model)
                except Exception as exc:
                    self._decision("spill", "unload_failed", type(exc).__name__, model, device)
                    continue
            spilled.append(model)
        return spilled

    # ---- reservations -----------------------------------------------------
    def expire_reservations(self):
        now = self.clock()
        with self._lock, self.conn:
            cur = self.conn.execute("UPDATE placement_reservations SET released_at=?,released_reason='timeout' "
                                    "WHERE released_at IS NULL AND expires_at<=?", (now, now))
        return cur.rowcount

    def reserve(self, host: str, gpu: int, model: str, timeout_s: Optional[float] = None) -> int:
        self.expire_reservations()
        now = self.clock()
        timeout_s = self.setting("heavy_wait_s") if timeout_s is None else max(0.0, timeout_s)
        with self._lock, self.conn:
            cur = self.conn.execute("INSERT INTO placement_reservations(host,gpu,model,created_at,expires_at) VALUES(?,?,?,?,?)",
                                    (host, int(gpu), model, now, now + timeout_s))
        self._decision("reservation", "created", f"heavy reservation for at most {timeout_s:.0f}s", model,
                       {"host": host, "gpu": gpu})
        return cur.lastrowid

    def release_reservation(self, reservation_id: int, reason="completed"):
        with self._lock, self.conn:
            self.conn.execute("UPDATE placement_reservations SET released_at=?,released_reason=? WHERE id=? AND released_at IS NULL",
                              (self.clock(), reason, reservation_id))
        self._decision("reservation", "released", reason)

    def reservation(self, host: str, gpu: int) -> Optional[dict]:
        self.expire_reservations()
        row = self.conn.execute("SELECT * FROM placement_reservations WHERE host=? AND gpu=? AND released_at IS NULL ORDER BY id LIMIT 1",
                                (host, int(gpu))).fetchone()
        return dict(row) if row else None

    @asynccontextmanager
    async def heavy_reservation(self, host, gpu, model, timeout_s=None):
        rid = self.reserve(host, gpu, model, timeout_s)
        try:
            yield rid
        except asyncio.CancelledError:
            self.release_reservation(rid, "cancelled")
            raise
        else:
            self.release_reservation(rid, "completed")

    # ---- circuit breaker --------------------------------------------------
    def breaker_state(self, host: str, gpu: int, claim_probe=False) -> str:
        row = self.conn.execute("SELECT * FROM placement_breakers WHERE host=? AND gpu=?", (host, int(gpu))).fetchone()
        if not row or row["state"] == "closed":
            return "closed"
        if self.clock() - (row["opened_at"] or 0) < self.setting("breaker_cooldown_s"):
            return "open"
        if row["probe_claimed"] and self.clock() - row["updated_at"] < self.setting("breaker_cooldown_s"):
            return "open"
        if claim_probe:
            with self._lock, self.conn:
                self.conn.execute("UPDATE placement_breakers SET probe_claimed=1,updated_at=? WHERE host=? AND gpu=?",
                                  (self.clock(), host, int(gpu)))
        return "probe"

    def breaker_result(self, host: str, gpu: int, success: bool, reason="request error", hot=False):
        now = self.clock()
        old = self.conn.execute("SELECT * FROM placement_breakers WHERE host=? AND gpu=?", (host, int(gpu))).fetchone()
        failures = int(old["failures"] if old else 0)
        state = old["state"] if old else "closed"
        if success:
            failures, new, opened, probe = 0, "closed", None, 0
        else:
            failures += 1
            new = "open" if failures >= self.setting("breaker_errors") else state
            opened = now if new == "open" else (old["opened_at"] if old else None)
            probe = 0
        with self._lock, self.conn:
            self.conn.execute("INSERT INTO placement_breakers(host,gpu,failures,state,opened_at,probe_claimed,reason,updated_at) "
                              "VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(host,gpu) DO UPDATE SET failures=excluded.failures,state=excluded.state,"
                              "opened_at=excluded.opened_at,probe_claimed=excluded.probe_claimed,reason=excluded.reason,updated_at=excluded.updated_at",
                              (host, int(gpu), failures, new, opened, probe, "hot" if hot else reason, now))
        if new != state:
            self._decision("breaker", "restored" if new == "closed" else "tripped", reason, device={"host": host, "gpu": gpu})
        return new

    # ---- usage, residency, selection -------------------------------------
    @staticmethod
    def caller(headers) -> str:
        text = " ".join(str(headers.get(k) or "") for k in ("x-fleet-client", "user-agent")).lower()
        if "hermes" in text:
            return "Hermes"
        if "bot" in text or "cron" in text:
            return "bots"
        return (str(headers.get("x-fleet-client") or "").strip()[:80] or "unknown")

    def record_usage(self, caller: str, model: str, host=None, duration_ms=None, load_ms=None, now=None, num_ctx=None):
        now = self.clock() if now is None else now
        hour = time.localtime(now).tm_hour
        with self._lock, self.conn:
            self.conn.execute("INSERT INTO placement_usage(ts,caller,model,hour,host,duration_ms,load_ms,num_ctx) VALUES(?,?,?,?,?,?,?,?)",
                              (now, caller or "unknown", model, hour, host, duration_ms, load_ms, num_ctx))

    def observed_num_ctx(self, model: str) -> int:
        row = self.conn.execute("SELECT MAX(num_ctx) FROM placement_usage WHERE model=?", (model,)).fetchone()
        return int(row[0]) if row and row[0] else 4096

    def performance_flags(self, host: str, url: str = "") -> dict:
        """Recent measured request outcomes; absent samples are unknown."""
        try:
            rows = self.conn.execute(
                "SELECT status,duration_ms FROM events WHERE kind='request' AND ts>=? "
                "AND chosen_upstream IN (?,?) AND status IS NOT NULL ORDER BY id DESC LIMIT 20",
                (self.clock() - 3600, host, url)).fetchall()
        except sqlite3.Error:
            rows = []
        errors = 0
        for row in rows:
            if row[0] >= 500:
                errors += 1
            else:
                break
        durations = [float(r[1]) for r in rows if 200 <= r[0] < 300 and r[1] is not None]
        limit = float(os.environ.get("FLEET_SLOW_LATENCY_MS", "30000"))
        breaker_rows = self.conn.execute("SELECT gpu FROM placement_breakers WHERE host=? AND state='open'", (host,)).fetchall()
        breaker_open = any(self.breaker_state(host, int(row[0])) == "open" for row in breaker_rows)
        return {"failing": breaker_open or errors >= self.setting("breaker_errors"),
                "slow": len(durations) >= 3 and sum(durations) / len(durations) >= limit,
                "latency_ms": sum(durations) / len(durations) if durations else None,
                "performance_status": "measured" if rows else "not collected"}

    def rate_rph(self, model: str, window_s=3600.0) -> float:
        n = self.conn.execute("SELECT COUNT(*) FROM placement_usage WHERE model=? AND ts>=?", (model, self.clock() - window_s)).fetchone()[0]
        return n * 3600.0 / max(1.0, window_s)

    def residency_s(self, model: str) -> float:
        lo, hi = self.setting("residency_min_s"), self.setting("residency_max_s")
        threshold = max(1.0, self.setting("daily_pin_threshold_rph"))
        return min(hi, lo + (hi - lo) * min(1.0, self.rate_rph(model) / threshold))

    def note_loaded(self, device: dict, model: str, now=None):
        now = self.clock() if now is None else now
        host, gpu = str(device.get("host") or device.get("name")), _gpu_index(device)
        with self._lock, self.conn:
            self.conn.execute("INSERT INTO placement_residency(host,gpu,model,loaded_at,last_used_at) VALUES(?,?,?,?,?) "
                              "ON CONFLICT(host,gpu,model) DO UPDATE SET last_used_at=excluded.last_used_at",
                              (host, gpu, model, now, now))

    def can_evict(self, device: dict, model: str, challenger_gain: float = 0.0,
                  heavy_reservation: bool = False) -> bool:
        """Apply bounded residency and hysteresis; active pins always win."""
        host, gpu = str(device.get("host") or device.get("name")), _gpu_index(device)
        if any(p["model"] == model for p in fleet_pins.active_pins(self.conn, host, gpu, now=self.clock())):
            return False
        row = self.conn.execute("SELECT * FROM placement_residency WHERE host=? AND gpu=? AND model=?",
                                (host, gpu, model)).fetchone()
        if not row:
            return True
        age = self.clock() - row["loaded_at"]
        minimum = self.setting("residency_min_s") if heavy_reservation else self.residency_s(model)
        return age >= minimum and challenger_gain > self.setting("eviction_margin")

    def _load_s(self, size_bytes, model=None, host=None):
        args, q = [model], "SELECT AVG(load_ms) FROM placement_usage WHERE model=? AND load_ms IS NOT NULL"
        if host:
            q += " AND host=?"; args.append(host)
        measured = self.conn.execute(q, args).fetchone()[0] if model else None
        return measured / 1000.0 if measured else float(size_bytes) / 1048576.0 / self.setting("load_mb_s")

    def _loaded_row(self, device, model):
        return next((r for r in _loaded(device) if _model_name(r) == model and spill_free(r, self.setting("spill_tolerance"))), None)

    def _band(self, d):
        name = str(d.get("gpu_name") or d.get("name") or "").lower()
        if "raider" in str(d.get("host") or d.get("name") or "").lower() or "4090" in name:
            return 3
        if "1650" in name:
            return 0
        if "3070" in name:
            return 1
        return 2

    def choose(self, devices: Iterable[dict], model: str, size_bytes: float, *, num_ctx=4096,
               parallel=None, kv_type=None, explicit_pin=None, queue_wait_s=None,
               demand_sustained=False, tier="standard") -> Choice:
        devices = list(devices)
        pinrow = None
        if explicit_pin:
            devices = [d for d in devices if explicit_pin in (d.get("host"), d.get("name"), d.get("url"), f"{d.get('host')}:{_gpu_index(d)}")]
            if not devices:
                raise PlacementError(f"pinned device {explicit_pin} is unknown")
        else:
            pins = [p for p in fleet_pins.active_pins(self.conn, now=self.clock()) if p["model"] == model]
            if pins:
                pinrow = pins[0]
                devices = [d for d in devices if str(d.get("host") or d.get("name")) == pinrow["host"] and _gpu_index(d) == pinrow["gpu"]]
        eligible, rejected = [], []
        for d in devices:
            host, gpu = str(d.get("host") or d.get("name")), _gpu_index(d)
            why = None
            if self.draining(host): why = "draining"
            elif d.get("yielded"): why = "yielded"
            elif d.get("online") is False: why = "offline"
            elif d.get("failing") or d.get("slow"): why = "failing" if d.get("failing") else "slow"
            elif isinstance(d.get("temperature_c", d.get("temp")), (int, float)) and d.get("temperature_c", d.get("temp")) >= self.setting("hot_temp_c"): why = "hot"
            else:
                br = self.breaker_state(host, gpu)
                # Background planning cannot consume the one permitted live probe.
                if br != "closed" and not d.get("_breaker_probe_claimed"): why = "tripped"
            loaded = self._loaded_row(d, model)
            if why is None:
                ok, why_fit, need = self.fit(d, size_bytes, num_ctx=num_ctx,
                                             parallel=parallel or d.get("num_parallel") or 1,
                                             kv_type=kv_type or d.get("kv_type"), already_loaded=bool(loaded))
                if not ok: why = why_fit
                elif not loaded and d.get("slots") is not None and d.get("inflight", 0) >= d.get("slots", 0): why = "busy"
            if why:
                rejected.append(f"{host}:{gpu} {why}")
            else:
                eligible.append((d, loaded, need))
        if not eligible:
            reason = "; ".join(rejected) or "no devices"
            if explicit_pin or pinrow:
                raise PlacementError(f"pinned device unavailable: {reason}")
            return Choice(None, "hold", reason)

        warm = [(d, row, need) for d, row, need in eligible if row]
        cold = [(d, row, need) for d, row, need in eligible if not row]
        if warm:
            best = min(warm, key=lambda x: (float(x[0].get("queue_wait_s", queue_wait_s or 0)), self._band(x[0])))
            wait = float(best[0].get("queue_wait_s", queue_wait_s or 0))
            load_s = min((self._load_s(size_bytes, model, str(d.get("host") or d.get("name"))) for d, _, _ in cold), default=math.inf)
            if not cold or (wait <= load_s and not demand_sustained):
                return Choice(best[0], "stay_queue" if wait > 0 else "route_loaded", f"loaded spill-free copy; queue {wait:.1f}s <= load {load_s:.1f}s")
            if wait > load_s:
                reason = f"second copy: loaded queue {wait:.1f}s exceeds load {load_s:.1f}s"
            else:
                reason = f"second copy: demand sustained {self.setting('second_copy_sustain_window_s'):.0f}s with spare room"
            pool = cold
            action = "second_copy"
        else:
            pool, action, reason = cold, "cold_load", "no spill-free loaded copy"
        minband = min(self._band(d) for d, _, _ in pool)
        band = sorted([x for x in pool if self._band(x[0]) == minband], key=lambda x: str(x[0].get("host") or x[0].get("name")))
        key = (model, minband)
        idx = self._rr.get(key, -1) + 1
        self._rr[key] = idx % len(band)
        chosen = band[self._rr[key]][0]
        self._decision("route", action, reason, model, chosen)
        return Choice(chosen, action, reason)

    # ---- guards, preload, rebalance --------------------------------------
    async def memory_guard(self, device: dict) -> list[str]:
        host, gpu = str(device.get("host") or device.get("name")), _gpu_index(device)
        total = device.get("vram_total_mb", device.get("memory_total_mb"))
        used = device.get("vram_used_mb", device.get("memory_used_mb"))
        if not isinstance(total, (int, float)) or not isinstance(used, (int, float)):
            return []
        guard_ratio = self.setting("load_guard_used_ratio", machine=host, gpu=gpu)
        threshold = max(self.setting("mem_guard_free_mb", machine=host, gpu=gpu), total * (1.0 - guard_ratio))
        free = total - used
        if free >= threshold:
            return []
        pinned = {p["model"] for p in fleet_pins.active_pins(self.conn, host=host, now=self.clock())}
        def last_used(row):
            dbrow = self.conn.execute("SELECT last_used_at FROM placement_residency WHERE host=? AND gpu=? AND model=?",
                                      (host, gpu, _model_name(row))).fetchone()
            return float(row.get("last_used_at") or (dbrow[0] if dbrow else 0) or 0)
        rows = sorted(_loaded(device), key=last_used)
        unloaded = []
        for row in rows:
            model = _model_name(row)
            if model in pinned:
                continue
            if self.unload:
                try:
                    await self.unload(host, model)
                except Exception as exc:
                    self._decision("memory_guard", "unload_failed", type(exc).__name__, model, device)
                    continue
            unloaded.append(model)
            free += float(row.get("size_vram") or 0) / 1048576.0
            self._decision("memory_guard", "unload", f"free VRAM below {threshold:.0f} MB; LRU non-pin", model, device)
            if free >= threshold:
                break
        return unloaded

    def expected_preloads(self, devices, now=None):
        now = self.clock() if now is None else now
        future = now + self.setting("preload_lead_min") * 60
        hour = time.localtime(future).tm_hour
        hist = (self.conn.execute("SELECT model,COUNT(*) n FROM placement_usage WHERE hour=? GROUP BY model HAVING COUNT(*)>=? ORDER BY n DESC",
                                  (hour, self.setting("preload_min_events"))).fetchall()
                if self.setting("preload_enabled") else [])
        result = []
        devices = list(devices)
        planned_used = {(str(d.get("host") or d.get("name")), _gpu_index(d)):
                        d.get("vram_used_mb", d.get("memory_used_mb")) for d in devices}
        planned_models = set()
        defaults = self.defaults_provider() if self.defaults_provider else {}
        for (host, gpu), models in sorted(defaults.items()):
            device = next((d for d in devices if str(d.get("host") or d.get("name")) == host and _gpu_index(d) == gpu), None)
            if not device:
                continue
            key = (host, gpu)
            for model in models:
                if any(_model_name(r) == model for r in _loaded(device)) or (key, model) in planned_models:
                    continue
                size = next(((r.get("size") or r.get("size_bytes")) for r in (device.get("inventory") or [])
                             if isinstance(r, dict) and _model_name(r) == model
                             and isinstance(r.get("size") or r.get("size_bytes"), (int, float))
                             and not isinstance(r.get("size") or r.get("size_bytes"), bool)
                             and math.isfinite(r.get("size") or r.get("size_bytes"))
                             and (r.get("size") or r.get("size_bytes")) > 0), None)
                if not size:
                    continue
                simulated = {**device, "vram_used_mb": planned_used[key], "reclaimable_mb": 0}
                ctx = max(self.observed_num_ctx(model), int(device.get("num_ctx") or 4096))
                try:
                    choice = self.choose([simulated], model, size, num_ctx=ctx, explicit_pin=f"{host}:{gpu}")
                except PlacementError:
                    continue
                if choice.device:
                    result.append({"model": model, "device": choice.device, "reason": "settings default"})
                    planned_models.add((key, model))
                    planned_used[key] += required_mb(size, ctx, device.get("num_parallel") or 1,
                                                   device.get("kv_type") or "f16", self.setting("kv_bytes_per_token"))
        for row in hist:
            model = row["model"]
            # A size must come from measured inventory, never a static machine spec.
            size = next((r.get("size") for d in devices for r in (_loaded(d) + list(d.get("inventory") or []))
                         if _model_name(r) == model and r.get("size")), None)
            if not size:
                continue
            simulated = [{**d, "vram_used_mb": planned_used[(str(d.get("host") or d.get("name")), _gpu_index(d))]}
                         for d in devices if ((str(d.get("host") or d.get("name")), _gpu_index(d)), model) not in planned_models and any(_model_name(r) == model for r in
                                                  (_loaded(d) + list(d.get("inventory") or [])))]
            if not simulated:
                continue
            try:
                choice = self.choose(simulated, model, size, num_ctx=max(self.observed_num_ctx(model),
                                     max(int(d.get("num_ctx") or 4096) for d in simulated)),
                                     demand_sustained=True)
            except PlacementError as exc:
                self._decision("preload", "skip", str(exc), model)
                continue
            if choice.device and not self._loaded_row(choice.device, model):
                result.append({"model": model, "device": choice.device, "reason": f"expected hour {hour}"})
                key = (str(choice.device.get("host") or choice.device.get("name")), _gpu_index(choice.device))
                planned_used[key] += required_mb(size, max(self.observed_num_ctx(model), choice.device.get("num_ctx") or 4096),
                                                 choice.device.get("num_parallel") or 1,
                                                 choice.device.get("kv_type") or "f16", self.setting("kv_bytes_per_token"))
        return result

    def rebalance(self, devices: list[dict], now=None) -> list[dict]:
        now = self.clock() if now is None else now
        moves, max_moves, actions = [], self.setting("rebalance_max_moves"), 0
        planned_targets = set()
        models = [r[0] for r in self.conn.execute("SELECT model FROM placement_usage WHERE ts>=? GROUP BY model ORDER BY COUNT(*) DESC", (now - 3600,))]
        for model in models:
            pinned_now = False
            rate = self.rate_rph(model)
            pins = [p for p in fleet_pins.active_pins(self.conn, now=now) if p["model"] == model]
            if pins:
                unavailable = []
                for p in pins:
                    d = next((x for x in devices if str(x.get("host") or x.get("name")) == p["host"] and _gpu_index(x) == p["gpu"]), None)
                    loaded_any = next((r for r in _loaded(d or {}) if _model_name(r) == model), None)
                    if (not d or d.get("online") is False or d.get("yielded") or self.draining(p["host"])
                            or (loaded_any is not None and not spill_free(loaded_any, self.setting("spill_tolerance")))):
                        unavailable.append(p)
                if unavailable:
                    for p in unavailable:
                        if p["kind"] == "daily":
                            fleet_pins.release_pin(self.conn, pin_id=p["id"], released_reason="GPU unavailable or pin not spill-free", now=now)
                            self._decision("rebalance", "release_daily_pin", "GPU unavailable or pin not spill-free", model)
                elif rate < self.setting("daily_pin_threshold_rph") * self.setting("daily_pin_release_ratio"):
                    for p in pins:
                        if p["kind"] == "daily":
                            fleet_pins.release_pin(self.conn, pin_id=p["id"], released_reason="demand dropped", now=now)
                            self._decision("rebalance", "release_daily_pin", f"rate {rate:.1f} rph", model)
                else:
                    self._decision("rebalance", "stay_pinned", f"active pin; rate {rate:.1f} rph", model)
                continue
            size = next((r.get("size") for d in devices for r in (_loaded(d) + list(d.get("inventory") or []))
                         if _model_name(r) == model and r.get("size")), None)
            if not size:
                self._decision("rebalance", "stay", "measured model size not collected", model)
                continue
            pool = [d for d in devices if (str(d.get("host") or d.get("name")), _gpu_index(d)) not in planned_targets] or devices
            choice = None
            if rate >= self.setting("daily_pin_threshold_rph"):
                # Give the hottest steady model one capable 3090-class owner before
                # planning lower-rate models. Prefer measured concurrency/headroom;
                # deterministic host order makes vulcan-g1 win a tie over Sonic.
                capable = []
                for candidate in pool:
                    ok, _why, _need = self.fit(candidate, size, num_ctx=max(self.observed_num_ctx(model), candidate.get("num_ctx") or 4096),
                                               parallel=candidate.get("num_parallel") or 1,
                                               kv_type=candidate.get("kv_type"),
                                               already_loaded=bool(self._loaded_row(candidate, model)))
                    if (ok and self._band(candidate) < 3 and not candidate.get("yielded")
                            and candidate.get("online") is not False and not self.draining(str(candidate.get("host") or candidate.get("name")))
                            and self.breaker_state(str(candidate.get("host") or candidate.get("name")), _gpu_index(candidate)) == "closed"
                            and int(candidate.get("inflight") or 0) < int(candidate.get("slots") or 1)):
                        capable.append(candidate)
                preferred = max(capable, key=lambda d: (int(d.get("slots") or 0),
                                                          float(d.get("vram_total_mb") or 0),
                                                          str(d.get("host") or d.get("name"))), default=None)
                if preferred:
                    try:
                        choice = self.choose(pool, model, size, num_ctx=max(self.observed_num_ctx(model), preferred.get("num_ctx") or 4096),
                                             demand_sustained=True,
                                             explicit_pin=f"{preferred.get('host') or preferred.get('name')}:{_gpu_index(preferred)}")
                    except PlacementError:
                        choice = None
            if choice is None:
                choice = self.choose(pool, model, size, num_ctx=max(self.observed_num_ctx(model),
                                     max(int(d.get("num_ctx") or 4096) for d in pool)),
                                     demand_sustained=True)
            if rate >= self.setting("daily_pin_threshold_rph") and choice.device:
                d, host, gpu = choice.device, str(choice.device.get("host") or choice.device.get("name")), _gpu_index(choice.device)
                existing = sum((r.get("size") or 0) for r in _loaded(d) if any(
                    p["model"] == _model_name(r) for p in fleet_pins.active_pins(self.conn, host, gpu, now=now)))
                if actions < max_moves:
                    try:
                        fleet_pins.add_pin(self.conn, host, gpu, model, kind="daily", reason=f"steady {rate:.1f} rph", source="rebalancer",
                                           size_bytes=size, vram_mb=d.get("vram_total_mb", d.get("memory_total_mb")), existing_pins_bytes=existing, now=now)
                        self._decision("rebalance", "daily_pin", f"steady {rate:.1f} rph", model, d)
                        actions += 1
                        pinned_now = True
                        planned_targets.add((host, gpu))
                    except ValueError as exc:
                        self._decision("rebalance", "skip_daily_pin", str(exc), model, d)
            if choice.device and choice.action in ("cold_load", "second_copy") and (pinned_now or actions < max_moves):
                moves.append({"model": model, "host": choice.device.get("host") or choice.device.get("name"), "gpu": _gpu_index(choice.device), "action": choice.action})
                if not pinned_now:
                    actions += 1
                planned_targets.add((str(choice.device.get("host") or choice.device.get("name")), _gpu_index(choice.device)))
                self._decision("rebalance", "move", choice.reason, model, choice.device)
            else:
                self._decision("rebalance", "stay", choice.reason, model, choice.device)
        return moves

    def live_status(self):
        def rows(query, args=()):
            return [dict(r) for r in self.conn.execute(query, args).fetchall()]
        breakers = rows("SELECT host,gpu,failures,state,opened_at,reason,updated_at FROM placement_breakers ORDER BY host,gpu")
        reservations = rows("SELECT id,host,gpu,model,created_at,expires_at FROM placement_reservations WHERE released_at IS NULL AND expires_at>? ORDER BY id",
                            (self.clock(),))
        drained = sorted({r["target"] for r in self.conn.execute("SELECT target FROM placement_settings WHERE scope='machine' AND key='drain' AND value_json='true'")})
        wizard_drain = self._wizard_settings().get("machine_drain")
        if isinstance(wizard_drain, dict):
            drained = sorted(set(drained) | {str(k) for k, v in wizard_drain.items() if v})
        elif wizard_drain:
            drained = sorted(set(drained) | {self.machine_name})
        last = self.conn.execute("SELECT * FROM placement_decisions WHERE kind='rebalance' ORDER BY id DESC LIMIT 1").fetchone()
        return {"breaker_states": breakers, "drained_machines": drained,
                "reservations": reservations,
                "active_pins": fleet_pins.active_pins(self.conn, now=self.clock()),
                "last_rebalance_decision": dict(last) if last else "not collected"}


def install_routes(app, engine: PlacementEngine, state: dict, manage_allowed=None):
    """Small JSON control surface; callers may inject the existing LAN guard."""
    from fastapi.responses import JSONResponse

    @app.get("/fleet/placement/settings")
    async def placement_settings_get(request: Request):
        if manage_allowed:
            ok, why = manage_allowed(request.client.host if request.client else "", request.headers)
            if not ok:
                return JSONResponse({"ok": False, "error": why}, status_code=403)
        wizard = engine._wizard_settings()
        aliases = {alias: wizard.get(alias) for alias in WIZARD_ALIASES}
        return {"settings": engine.settings(), **aliases,
                "endpoint": "/fleet/placement/settings", "wizard_endpoint": "/gpu/settings/wizard"}

    @app.post("/fleet/placement/settings")
    async def placement_settings_post(request: Request):
        if manage_allowed:
            ok, why = manage_allowed(request.client.host if request.client else "", request.headers)
            if not ok:
                return JSONResponse({"ok": False, "error": why}, status_code=403)
        try:
            body = await request.json()
            if not isinstance(body, dict):
                raise PlacementError("JSON object required")
            aliases = {k: body[k] for k in WIZARD_ALIASES if k in body}
            if aliases:
                # The dashboard writes the wizard names in one request. Validate all
                # before the single atomic settings-wizard save.
                checked = {}
                for alias, value in aliases.items():
                    canonical = WIZARD_ALIASES[alias]
                    if alias == "memory_guard_percent":
                        if isinstance(value, bool) or not isinstance(value, (int, float)) or not 50 <= value <= 90:
                            raise PlacementError("memory_guard_percent must be between 50 and 90")
                    elif alias == "machine_drain":
                        if not isinstance(value, (bool, dict)):
                            raise PlacementError("machine_drain must be boolean or a machine map")
                    else:
                        validate = float(value) / 100.0 if alias == "memory_guard_percent" else value
                        engine._validate_setting(canonical, validate, SETTING_SPECS[canonical][2])
                    checked[alias] = value
                saved = engine._save_wizard_settings(checked)
                return {"ok": True, "settings": saved}
            value = engine.set_setting(body.get("key"), body.get("value"), body.get("scope", "global"), body.get("target", ""))
            return {"ok": True, "key": body.get("key"), "value": value}
        except (ValueError, TypeError) as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

    @app.get("/fleet/placement/status")
    async def placement_status():
        gpu = state.get("gpu")
        hosts = []
        for h in (gpu.snapshot() if gpu else []):
            name = h.get("name")
            hosts.append({"machine": name, "draining": engine.draining(name), "inflight": h.get("inflight", 0)})
        return {"hosts": hosts}

    @app.post("/fleet/placement/drain")
    async def placement_drain(request: Request):
        if manage_allowed:
            ok, why = manage_allowed(request.client.host if request.client else "", request.headers)
            if not ok:
                return JSONResponse({"ok": False, "error": why}, status_code=403)
        try:
            body = await request.json()
            if not isinstance(body.get("drain"), bool) or not body.get("machine"):
                raise ValueError("machine and boolean drain required")
            engine.set_drain(str(body["machine"]), body["drain"])
            return {"ok": True, "machine": body["machine"], "draining": body["drain"]}
        except (ValueError, TypeError) as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
