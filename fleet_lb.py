"""Fleet load balancer primitives for ollama_front.py.

AdmissionQueue  bounded, priority-ordered, per-client-fair wait for an upstream slot.
HealthRegistry  per-host circuit breaker fed by active /api/ps probes and passive
                request outcomes; also records which models each host has loaded.

Settings come from environment variables, optionally overridden by a JSON file
named by FLEET_LB_CONFIG (default: fleet_lb.json next to this file, if present).
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

log = logging.getLogger("fleet_lb")

PRIORITIES = {"interactive": 0, "voice": 0, "high": 0, "normal": 1, "default": 1,
              "background": 2, "batch": 2, "low": 2, "cron": 2}
PRIORITY_NAMES = {0: "interactive", 1: "normal", 2: "background"}

DEFAULTS = {
    "FLEET_QUEUE_MAX": 48,
    "FLEET_QUEUE_MAX_PER_CLIENT": 24,
    "FLEET_FAIR_WINDOW_S": 300,
    "FLEET_DEFAULT_PRIORITY": "normal",
    "FLEET_PROBE_INTERVAL_S": 5,
    "FLEET_PROBE_TIMEOUT_S": 3,
    "FLEET_CB_FAILURES": 3,
    "FLEET_CB_OPEN_S": 15,
    "FLEET_CB_MAX_OPEN_S": 300,
    "JEV_STREAM_IDLE_TIMEOUT": 120,
}

_file_cache: dict = {"ts": 0.0, "data": {}}


def _file_config() -> dict:
    now = time.monotonic()
    if now - _file_cache["ts"] < 5.0:
        return _file_cache["data"]
    path = os.environ.get("FLEET_LB_CONFIG") or str(Path(__file__).resolve().parent / "fleet_lb.json")
    try:
        with open(path) as fh:
            data = json.load(fh)
        data = data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        data = {}
    _file_cache.update(ts=now, data=data)
    return data


def setting(name: str, cast=float):
    """fleet_lb.json wins over env, env wins over the built-in default."""
    raw = _file_config().get(name)
    if raw is None:
        raw = os.environ.get(name)
    if raw is None or raw == "":
        raw = DEFAULTS.get(name)
    try:
        return cast(raw)
    except (TypeError, ValueError):
        return cast(DEFAULTS[name])


def effective_settings() -> dict:
    return {k: setting(k, type(v)) for k, v in DEFAULTS.items()}


# Editors / IDEs a person is typing into (2026-12-15: Zed got 54 of 72 glm requests shed after the
# 20 s /v1 wait while Hermes kept sonic and vulcan-g1 busy). Substrings of the lower-cased
# User-Agent; FLEET_INTERACTIVE_UA replaces the list ("off" or empty: none).
DEFAULT_INTERACTIVE_UA = ("zed/", "cursor/", "vscode", "visual studio code", "code-oss", "jetbrains", "intellij",
                          "pycharm", "webstorm", "goland", "continue/", "cline", "roo-code", "windsurf")


def interactive_ua_patterns() -> tuple:
    raw = os.environ.get("FLEET_INTERACTIVE_UA")
    if raw is None:
        return DEFAULT_INTERACTIVE_UA
    if raw.strip().lower() in ("", "off", "none"):
        return ()
    return tuple(p.strip().lower() for p in raw.split(",") if p.strip())


def is_interactive(headers) -> bool:
    """A person waiting in an editor/IDE (User-Agent match). Hermes and automation never are."""
    ua = (headers.get("user-agent") or "").lower()
    if not ua or "hermes" in ua or headers.get("x-hermes-route"):
        return False
    return any(p in ua for p in interactive_ua_patterns())


def classify_priority(headers, path: str = "") -> int:
    """X-Fleet-Priority (name or 0-2) wins; a 'voice' or editor/IDE user agent is interactive; else the default."""
    raw = (headers.get("x-fleet-priority") or "").strip().lower()
    if raw:
        if raw.isdigit():
            return max(0, min(2, int(raw)))
        if raw in PRIORITIES:
            return PRIORITIES[raw]
    ua = (headers.get("user-agent") or "").lower()
    if "voice" in ua or is_interactive(headers):
        return 0
    return PRIORITIES.get(str(setting("FLEET_DEFAULT_PRIORITY", str)).lower(), 1)


def client_key(headers, peer: Optional[str]) -> str:
    """X-Fleet-Client names the caller; otherwise peer address + user-agent product."""
    named = (headers.get("x-fleet-client") or "").strip()
    if named:
        return named[:80]
    ua = (headers.get("user-agent") or "-").split(" ")[0][:40]
    return f"{peer or '?'}|{ua}"


class QueueFull(Exception):
    pass


class QueueTimeout(Exception):
    pass


@dataclass
class _Waiter:
    url: str
    priority: int
    client: str
    enq: float
    seq: int
    fut: asyncio.Future
    capacity: Optional[int] = None
    # Fleet-wide waiters: re-evaluated on every dispatch, returns the hosts this
    # request may take right now as [(url, capacity or None)] in preference order.
    choices: Optional[Callable[[], list]] = None


@dataclass
class _Stats:
    admitted_direct: int = 0
    admitted_queued: int = 0
    shed_full: int = 0
    shed_timeout: int = 0
    abandoned: int = 0
    waits: deque = field(default_factory=lambda: deque(maxlen=500))


class AdmissionQueue:
    """Hands out upstream slots.

    Occupancy is whatever inflight_fn() reports, so FleetMonitor's booking
    (begin_request / end_request / reaper) stays the single source of truth.
    A grant books the slot itself (begin_fn) before waking the waiter, so a
    freed slot can never be taken twice.
    """

    def __init__(self, inflight_fn: Callable[[], dict], cap_fn: Callable[[str], int],
                 begin_fn: Callable[[str], object], end_fn: Callable[[str, object], None]):
        self._inflight = inflight_fn
        self._cap = cap_fn
        self._begin = begin_fn
        self._end = end_fn
        self._waiters: list[_Waiter] = []
        self._grants: dict[str, deque] = {}
        self._seq = 0
        self.stats = _Stats()
        self._ticker: Optional[asyncio.Task] = None

    def start(self) -> None:
        if self._ticker is None:
            self._ticker = asyncio.ensure_future(self._tick())

    async def stop(self) -> None:
        if self._ticker:
            self._ticker.cancel()
            self._ticker = None

    async def _tick(self) -> None:
        while True:
            try:
                await asyncio.sleep(0.5)
                self.dispatch()
            except asyncio.CancelledError:
                return
            except Exception:
                log.exception("admission tick failed")

    def _recent_grants(self, client: str, now: float) -> int:
        dq = self._grants.get(client)
        if not dq:
            return 0
        window = setting("FLEET_FAIR_WINDOW_S")
        while dq and now - dq[0] > window:
            dq.popleft()
        return len(dq)

    def _note_grant(self, client: str, now: float) -> None:
        self._grants.setdefault(client, deque(maxlen=1000)).append(now)

    def depth(self, url: Optional[str] = None) -> int:
        return sum(1 for w in self._waiters if url is None or w.url == url)

    def _options(self, w: "_Waiter") -> list:
        """This waiter's current [(url, capacity)] choices; one planner run per call."""
        if w.choices is None:
            return [(w.url, w.capacity)]
        try:
            return list(w.choices())
        except Exception:
            # A broken planner grants nothing (never an unchecked, possibly unlimited
            # primary that ignores exclusions); the waiter times out and sheds honestly.
            log.exception("admission choices failed; granting nothing this round")
            return []

    def _free_choice(self, w: "_Waiter", counts: dict) -> Optional[str]:
        """The first host this waiter may take a slot on right now, or None."""
        return self._pick_free(self._options(w), counts)

    def _pick_free(self, options: list, counts: dict) -> Optional[str]:
        for url, capacity in options:
            cap = self._cap(url) if capacity is None else capacity
            unlimited = capacity is None and cap <= 0
            if unlimited or counts.get(url, 0) < cap:
                return url
        return None

    def dispatch(self) -> None:
        """Grant free slots to the best waiters: priority, then the client served least recently, then FIFO.

        A fleet-wide waiter takes the first free slot on ANY of its current
        choices, so a request never waits on one full host while another
        capable host has a free slot.
        """
        self._waiters = [w for w in self._waiters if not w.fut.done()]
        if not self._waiters:
            return
        now = time.monotonic()
        counts = dict(self._inflight())
        # Plan each waiter once per dispatch (not once per grant round): the
        # planner walks every host, so re-planning inside the loop was
        # O(waiters^2 x hosts) on every release/tick.
        options = {id(w): self._options(w) for w in self._waiters if not w.fut.done()}
        while True:
            ready = [(w, url) for w in self._waiters if not w.fut.done()
                     for url in [self._pick_free(options.get(id(w), []), counts)] if url is not None]
            if not ready:
                break
            best, url = min(ready, key=lambda p: (p[0].priority, self._recent_grants(p[0].client, now), p[0].enq, p[0].seq))
            self._waiters.remove(best)
            token = self._begin(url)
            counts[url] = counts.get(url, 0) + 1
            self._note_grant(best.client, now)
            best.url = url  # the slot actually booked; _drop() releases this one
            best.fut.set_result(token)

    def try_now(self, choices: list) -> Optional[tuple]:
        """Book a slot on the first free host of a fresh plan right now: (url, token) or None.

        Used for one last look after a queue timeout so a request is never shed
        while a capable host has just freed up."""
        url = self._pick_free(list(choices or []), dict(self._inflight()))
        if url is None:
            return None
        return url, self._begin(url)

    async def acquire_any(self, primary: str, choices: Callable[[], list], *, priority: int = 1,
                          client: str = "?", timeout: float = 20.0) -> tuple:
        """Return (url, token) for the first free slot on any host choices() allows, waiting up to timeout s.

        choices() is called again on every dispatch (each release and every
        0.5 s tick), so the eligible set and its order stay current while queued.
        """
        now = time.monotonic()
        self._seq += 1
        w = _Waiter(primary, priority, client, now, self._seq, asyncio.get_running_loop().create_future(), None, choices)
        self.dispatch()  # waiters ahead get first pick of anything already free
        direct = self._free_choice(w, dict(self._inflight()))
        if direct is not None:
            self.stats.admitted_direct += 1
            self.stats.waits.append(0.0)
            self._note_grant(client, now)
            return direct, self._begin(direct)
        if timeout <= 0:
            self.stats.shed_timeout += 1
            raise QueueTimeout(primary)
        if self.depth() >= int(setting("FLEET_QUEUE_MAX")):
            self.stats.shed_full += 1
            raise QueueFull("queue full")
        if sum(1 for x in self._waiters if x.client == client) >= int(setting("FLEET_QUEUE_MAX_PER_CLIENT")):
            self.stats.shed_full += 1
            raise QueueFull("per-client queue limit")
        self._waiters.append(w)
        self.dispatch()
        try:
            token = await asyncio.wait_for(asyncio.shield(w.fut), timeout)
        except asyncio.TimeoutError:
            if w.fut.done() and not w.fut.cancelled():
                token = w.fut.result()
            else:
                self._drop(w)
                self.stats.shed_timeout += 1
                raise QueueTimeout(primary)
        except BaseException:
            self._drop(w)
            self.stats.abandoned += 1
            raise
        waited = time.monotonic() - now
        self.stats.admitted_queued += 1
        self.stats.waits.append(waited)
        if waited >= 1.0:
            log.warning("queue: %s waited %.1fs, granted %s (primary %s, %d still queued)",
                        client, waited, w.url, primary, self.depth())
        return w.url, token

    async def acquire(self, url: str, *, priority: int = 1, client: str = "?",
                      timeout: float = 20.0, capacity: Optional[int] = None):
        """Return a booked slot token for `url`, waiting up to `timeout` s in the queue."""
        now = time.monotonic()
        cap = self._cap(url)
        ahead = [w for w in self._waiters if w.url == url and w.priority <= priority and not w.fut.done()]
        available = (cap <= 0 or self._inflight().get(url, 0) < cap) if capacity is None else self._inflight().get(url, 0) < capacity
        if (capacity is None and cap <= 0) or (not ahead and available):
            self.stats.admitted_direct += 1
            self.stats.waits.append(0.0)
            self._note_grant(client, now)
            return self._begin(url)
        if timeout <= 0:
            self.stats.shed_timeout += 1
            raise QueueTimeout(url)
        if self.depth() >= int(setting("FLEET_QUEUE_MAX")):
            self.stats.shed_full += 1
            raise QueueFull("queue full")
        if sum(1 for w in self._waiters if w.client == client) >= int(setting("FLEET_QUEUE_MAX_PER_CLIENT")):
            self.stats.shed_full += 1
            raise QueueFull("per-client queue limit")
        self._seq += 1
        w = _Waiter(url, priority, client, now, self._seq, asyncio.get_running_loop().create_future(), capacity)
        self._waiters.append(w)
        self.dispatch()
        try:
            token = await asyncio.wait_for(asyncio.shield(w.fut), timeout)
        except asyncio.TimeoutError:
            if w.fut.done() and not w.fut.cancelled():
                token = w.fut.result()
            else:
                self._drop(w)
                self.stats.shed_timeout += 1
                raise QueueTimeout(url)
        except BaseException:
            self._drop(w)
            self.stats.abandoned += 1
            raise
        waited = time.monotonic() - now
        self.stats.admitted_queued += 1
        self.stats.waits.append(waited)
        if waited >= 1.0:
            log.warning("queue: %s waited %.1fs for %s (priority %s, %d still queued)",
                        client, waited, url, PRIORITY_NAMES.get(priority, priority), self.depth())
        return token

    def _drop(self, w: _Waiter) -> None:
        if w in self._waiters:
            self._waiters.remove(w)
        if w.fut.done() and not w.fut.cancelled():
            self._end(w.url, w.fut.result())  # granted at the last moment: give the slot back
            self.dispatch()
        elif not w.fut.done():
            w.fut.cancel()

    def retry_after(self, url: str, default: int) -> int:
        """Seconds a shed client should wait: (queue per slot + 1) x median wait, within [default, 4 x default]."""
        default = max(1, int(default))
        cap = max(1, self._cap(url))
        waits = sorted(self.stats.waits)
        med = waits[len(waits) // 2] if waits else 0.0
        est = int((self.depth(url) / cap + 1) * max(med, 2.0))
        return max(default, min(default * 4, est))

    def snapshot(self) -> dict:
        now = time.monotonic()
        waits = sorted(self.stats.waits)

        def pct(p):
            return round(waits[min(len(waits) - 1, int(p * len(waits)))], 2) if waits else None
        by_url: dict[str, dict] = {}
        for w in self._waiters:
            if w.fut.done():
                continue
            d = by_url.setdefault(w.url, {"depth": 0, "by_priority": {}, "oldest_wait_s": 0.0})
            d["depth"] += 1
            name = PRIORITY_NAMES.get(w.priority, str(w.priority))
            d["by_priority"][name] = d["by_priority"].get(name, 0) + 1
            d["oldest_wait_s"] = round(max(d["oldest_wait_s"], now - w.enq), 1)
        return {"depth": sum(d["depth"] for d in by_url.values()), "by_host": by_url,
                "clients_waiting": sorted({w.client for w in self._waiters if not w.fut.done()}),
                "limits": {"max_total": int(setting("FLEET_QUEUE_MAX")),
                           "max_per_client": int(setting("FLEET_QUEUE_MAX_PER_CLIENT"))},
                "counters": {"admitted_direct": self.stats.admitted_direct,
                             "admitted_after_queue": self.stats.admitted_queued,
                             "shed_queue_full": self.stats.shed_full,
                             "shed_wait_timeout": self.stats.shed_timeout,
                             "abandoned_by_client": self.stats.abandoned},
                "wait_s_last_500": {"p50": pct(0.5), "p95": pct(0.95),
                                    "max": round(waits[-1], 2) if waits else None, "samples": len(waits)}}


_CTX_SUFFIX = re.compile(r"-ctx\d+k$")


def model_key(name: Optional[str]) -> Optional[str]:
    """glm-4.7-flash, glm-4.7-flash:latest and glm-4.7-flash:latest-ctx64k are one model."""
    if not name:
        return None
    n = _CTX_SUFFIX.sub("", str(name).strip())
    return n if ":" in n else f"{n}:latest"


def variant_key(name) -> Optional[str]:
    """The exact variant a request names: only a missing tag is completed (glm -> glm:latest).
    Unlike model_key, glm-4.7-flash:latest and glm-4.7-flash:latest-ctx64k stay distinct:
    they are separate loads in Ollama (different num_ctx), so one being resident does not
    make the other warm."""
    if not name or not isinstance(name, str):
        return None
    n = name.strip()
    return n if ":" in n else f"{n}:latest"


@dataclass
class HostHealth:
    url: str
    name: str = ""
    state: str = "up"           # up | down | half_open
    fails: int = 0              # consecutive request failures
    probe_fails: int = 0        # consecutive probe failures (counted separately: a host can answer /api/ps yet fail real work)
    open_for: float = 0.0
    opened_at: float = 0.0
    hard: bool = False          # opened by a request timeout: only a real request success closes it
    last_change: float = field(default_factory=time.time)
    last_error: Optional[str] = None
    request_ok: Optional[bool] = None
    probe_ok: Optional[bool] = None
    probe_ms: Optional[float] = None
    probe_ts: Optional[float] = None
    loaded: set = field(default_factory=set)
    loaded_exact: Optional[set] = None  # exact variants from /api/ps (None: never probed)
    loaded_rows: list = field(default_factory=list)  # measured /api/ps rows; size_vram is required for spill decisions


class HealthRegistry:
    """Circuit breaker per host URL.

    up --(N soft failures, or one hard failure)--> down --(backoff elapsed)--> half_open
    half_open --(request ok, or probe ok when not opened by a timeout)--> up
    half_open --(any failure)--> down with doubled backoff (capped)
    """

    def __init__(self, on_change: Optional[Callable[[HostHealth, str, str], None]] = None):
        self.hosts: dict[str, HostHealth] = {}
        self._on_change = on_change
        self._task: Optional[asyncio.Task] = None

    def get(self, url: str, name: str = "") -> HostHealth:
        key = (url or "").rstrip("/")
        h = self.hosts.get(key)
        if h is None:
            h = self.hosts[key] = HostHealth(url=key, name=name)
        elif name and not h.name:
            h.name = name
        return h

    def _set(self, h: HostHealth, state: str, why: str) -> None:
        if h.state == state:
            return
        old, h.state, h.last_change = h.state, state, time.time()
        log.warning("host %s (%s): %s -> %s (%s)", h.name or h.url, h.url, old, state, why)
        if self._on_change:
            try:
                self._on_change(h, old, why)
            except Exception:
                log.exception("health change hook failed")

    def _expire(self, h: HostHealth) -> None:
        if h.state == "down" and time.monotonic() - h.opened_at >= h.open_for:
            self._set(h, "half_open", f"backoff {h.open_for:.0f}s elapsed, allowing a trial")

    def routable(self, url: str) -> bool:
        key = (url or "").rstrip("/")
        h = self.hosts.get(key)
        if h is None:
            return True
        self._expire(h)
        return h.state != "down"

    def device_health(self, url):
        """Strict selector view without changing legacy circuit semantics."""
        h = self.hosts.get((url or "").rstrip("/"))
        if h is None:
            return "UNKNOWN", "closed", set()
        self._expire(h)
        return ("KNOWN" if h.probe_ok is not None or h.request_ok is not None else "UNKNOWN",
                "closed" if h.state == "up" and h.probe_ok is not False else (h.state if h.state != "up" else "open"), set(h.loaded))

    def down_urls(self) -> set:
        return {u for u in list(self.hosts) if not self.routable(u)}

    def record_success(self, url: str, source: str = "request") -> None:
        h = self.get(url)
        if source == "probe":
            h.probe_ok = True
            self._expire(h)
            h.probe_fails = 0
            if h.state == "half_open" and not h.hard and h.fails < int(setting("FLEET_CB_FAILURES")):
                self._set(h, "up", "probe ok after backoff")
            return
        h.request_ok = True
        h.fails, h.probe_fails, h.hard, h.open_for = 0, 0, False, 0.0
        self._set(h, "up", f"{source} ok")

    def record_failure(self, url: str, why: str, *, hard: bool = False, source: str = "request") -> None:
        h = self.get(url)
        h.last_error = f"{source}: {why}"[:300]
        if source == "probe":
            h.probe_ok = False
        self._expire(h)
        if h.state == "down":
            return
        if source == "probe":
            h.probe_fails += 1
        else:
            h.request_ok = False
            h.fails += 1
        limit = int(setting("FLEET_CB_FAILURES"))
        if hard or h.state == "half_open" or h.fails >= limit or h.probe_fails >= limit:
            base = setting("FLEET_CB_OPEN_S")
            h.open_for = base if h.state == "up" else min(max(h.open_for, base) * 2, setting("FLEET_CB_MAX_OPEN_S"))
            h.opened_at = time.monotonic()
            h.hard = h.hard or hard
            self._set(h, "down", f"{h.last_error}; retry in {h.open_for:.0f}s")

    def loaded_on(self, model: Optional[str]) -> set:
        key = model_key(model)
        if not key:
            return set()
        return {u for u, h in self.hosts.items() if key in h.loaded and self.routable(u)}

    def loaded_exact_on(self, variant: Optional[str]) -> set:
        """Hosts with this EXACT variant resident (a -ctx64k variant does not count for the plain tag)."""
        v = variant_key(variant)
        if not v:
            return set()
        out = set()
        for u, h in self.hosts.items():
            if not self.routable(u):
                continue
            if h.loaded_exact is None:
                # No exact view yet (fed without /api/ps names): h.loaded holds model keys, so only a
                # plain tag can be matched; a -ctxNk variant is never inferred from it.
                if v == model_key(v) and v in h.loaded:
                    out.add(u)
            elif v in h.loaded_exact:
                out.add(u)
        return out

    async def probe_once(self, client, targets: list) -> None:
        """targets: [(key_url, probe_base_url, name)]; GET <probe_base>/api/ps for each, concurrently."""
        timeout = setting("FLEET_PROBE_TIMEOUT_S")

        async def one(key, base, name):
            h = self.get(key, name)
            t0 = time.monotonic()
            try:
                r = await client.get(f"{base.rstrip('/')}/api/ps", timeout=timeout)
                if r.status_code != 200:
                    raise RuntimeError(f"/api/ps answered {r.status_code}")
                models = (r.json() or {}).get("models") or []
                h.loaded_rows = [dict(m) for m in models if isinstance(m, dict)]
                h.loaded = {model_key(m.get("name") or m.get("model")) for m in models if isinstance(m, dict)} - {None}
                h.loaded_exact = {variant_key(m.get("name") or m.get("model")) for m in models if isinstance(m, dict)} - {None}
                h.probe_ms = round((time.monotonic() - t0) * 1000, 1)
                h.probe_ts = time.time()
                self.record_success(key, source="probe")
            except Exception as exc:  # any probe failure counts
                h.probe_ms = round((time.monotonic() - t0) * 1000, 1)
                h.probe_ts = time.time()
                h.loaded = set()
                h.loaded_exact = set()
                h.loaded_rows = []
                self.record_failure(key, f"{type(exc).__name__}: {exc}"[:200], source="probe")
        await asyncio.gather(*(one(*t) for t in targets), return_exceptions=True)

    def start(self, client, targets_fn: Callable[[], list]) -> None:
        async def loop():
            while True:
                try:
                    await self.probe_once(client, targets_fn())
                except asyncio.CancelledError:
                    return
                except Exception:
                    log.exception("health probe loop failed")
                try:
                    await asyncio.sleep(setting("FLEET_PROBE_INTERVAL_S"))
                except asyncio.CancelledError:
                    return
        if self._task is None:
            self._task = asyncio.ensure_future(loop())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            self._task = None

    def snapshot(self) -> list[dict]:
        out = []
        now = time.monotonic()
        for u, h in sorted(self.hosts.items()):
            self._expire(h)
            out.append({"name": h.name, "url": u, "state": h.state, "consecutive_failures": h.fails, "consecutive_probe_failures": h.probe_fails,
                        "retry_in_s": round(max(0.0, h.opened_at + h.open_for - now), 1) if h.state == "down" else None,
                        "opened_by_timeout": h.hard, "last_error": h.last_error,
                        "probe_ok": h.probe_ok, "probe_ms": h.probe_ms,
                        "probe_age_s": round(time.time() - h.probe_ts, 1) if h.probe_ts else None,
                        "loaded_models": sorted(h.loaded),
                        "state_since": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(h.last_change))})
        return out
