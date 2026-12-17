"""Per (model, host) outcome tracking for the fleet front.

Rolling, time-decayed success rate + TTFT / tok/s per model x host. Fed from the
events the front already writes (kind request/error), so it survives restarts by
replaying the last 24 h of the events DB; TTFT / tok/s are persisted as
kind='model_perf' rows. Used by routing in two ways:

  * factor(model, url)        multiplier >= 1 on the pick_host time estimate
  * excluded_for(model, urls) hosts to skip for this model (demoted below
                              DEMOTE_RATE over >= DEMOTE_MIN recent requests),
                              with one probe request let through every PROBE_S so
                              a host can recover. Never excludes every host.

Outcome classes (see classify()):
  ok        completed 2xx stream
  fail      502/504/500, timeouts, proxy failures, peer errors  -> counts against the host
  neutral   499 client cancel, 503 shed / retry-after (capacity), 400/404/405/415/422/501
            (capability mismatch: the model has no chat/tools/embedding endpoint the client
            used), yield refusals  -> not counted at all

Capability helpers at the bottom pick the right endpoint/payload for tests and probes.
"""
from __future__ import annotations

import json
import math
import sqlite3
import threading
import time
from collections import deque
from typing import Callable, Iterable, Optional

import fleet_db

try:  # model naming shared with the circuit breaker
    from fleet_lb import model_key as _model_key
except Exception:  # pragma: no cover
    def _model_key(name):
        if not name:
            return None
        n = str(name).strip()
        return n if ":" in n else f"{n}:latest"

HALF_LIFE_S = 2 * 3600.0       # recent outcomes weigh more
WINDOW_S = 24 * 3600.0
MAXLEN = 100
DEMOTE_RATE = 0.80
DEMOTE_MIN = 10                # requests in the window before a host can be demoted
PROBE_S = 120.0                # a demoted host gets one trial request per interval
MAX_FACTOR = 5.0

NEUTRAL_STATUS = {400, 404, 405, 413, 415, 422, 429, 499, 501, 503}


def classify(kind: str, status: Optional[int], why: str = "") -> str:
    w = (why or "").lower()
    if kind == "request" and status is not None and 200 <= status < 300:
        return "ok"
    if any(x in w.replace("_", " ").replace("-", " ") for x in ("tunnel closed", "unreachable")):
        return "fail"
    if status in NEUTRAL_STATUS:
        return "neutral"
    if any(x in w for x in ("does not support", "client disconnected", "client cancel", "no chat template")):
        return "neutral"
    if status is None and kind == "request":
        return "neutral"
    if kind == "error" or (status is not None and status >= 500):
        return "fail"
    if status is not None and 200 <= status < 300:
        return "ok"
    return "neutral"


class _Cell:
    __slots__ = ("hist", "ttft", "tok_s", "last_ok", "last_fail", "probe_at", "last_why",
                 "ok", "fail", "neutral")

    def __init__(self):
        self.hist: deque = deque(maxlen=MAXLEN)      # (ts, 1.0 ok / 0.0 fail)
        self.ttft: deque = deque(maxlen=50)          # (ts, ms)
        self.tok_s: deque = deque(maxlen=50)
        self.last_ok = self.last_fail = 0.0
        self.probe_at = 0.0
        self.last_why = ""
        self.ok = self.fail = self.neutral = 0


def _median(vals: list) -> Optional[float]:
    if not vals:
        return None
    s = sorted(vals)
    return round(s[len(s) // 2], 1)


class ModelStats:
    def __init__(self, now: Callable[[], float] = time.time,
                 canon_url: Optional[Callable[[str], str]] = None):
        self._now = now
        self._canon = canon_url or (lambda u: (u or "").rstrip("/"))
        self._cells: dict = {}
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ recording
    def _cell(self, model: str, url: str) -> _Cell:
        key = (_model_key(model), self._canon(url))
        c = self._cells.get(key)
        if c is None:
            c = self._cells[key] = _Cell()
        return c

    def record(self, model: Optional[str], url: Optional[str], outcome: str, *,
               ts: Optional[float] = None, why: str = "") -> None:
        if not model or not url or url in ("shed", "refused", "failover", "yield", "local_none"):
            return
        ts = ts if ts is not None else self._now()
        with self._lock:
            c = self._cell(model, url)
            if outcome == "ok":
                c.ok += 1
                c.hist.append((ts, 1.0))
                c.last_ok = max(c.last_ok, ts)
                if c.probe_at:
                    c.probe_at = 0.0
            elif outcome == "fail":
                c.fail += 1
                c.hist.append((ts, 0.0))
                c.last_fail = max(c.last_fail, ts)
                c.last_why = (why or "")[:160]
            else:
                c.neutral += 1

    def observe_event(self, kind: str, f: dict) -> None:
        """Hook for events.log(kind, **fields): only real client traffic counts."""
        if kind not in ("request", "error"):
            return
        path = f.get("path") or ""
        if not (path.startswith("/v1/") or path.startswith("/api/")):
            return
        if path in ("/api/show", "/api/tags", "/api/ps", "/api/version", "/gpu/test"):
            return
        self.record(f.get("model"), f.get("chosen_upstream"),
                    classify(kind, f.get("status"), f.get("why") or ""), why=f.get("why") or "")

    def note_perf(self, model: Optional[str], url: Optional[str], ttft_ms=None, tok_s=None,
                  ts: Optional[float] = None) -> None:
        if not model or not url:
            return
        ts = ts if ts is not None else self._now()
        with self._lock:
            c = self._cell(model, url)
            if ttft_ms:
                c.ttft.append((ts, float(ttft_ms)))
            if tok_s:
                c.tok_s.append((ts, float(tok_s)))

    # ------------------------------------------------------------------ persistence
    def load_from_db(self, db_path: str, hours: float = 24.0) -> int:
        """Replay the events table (request/error/model_perf) so scores survive restarts."""
        n = 0
        try:
            conn = fleet_db.connect("events", db_path, readonly=True, timeout=5)
            rows = conn.execute(
                "SELECT ts, kind, path, model, chosen_upstream, status, why, duration_ms FROM events "
                "WHERE ts > ? AND kind IN ('request','error','model_perf') AND model IS NOT NULL "
                "ORDER BY ts", (self._now() - hours * 3600,)).fetchall()
            conn.close()
        except Exception:
            return 0
        for ts, kind, path, model, up, status, why, dur in rows:
            if kind == "model_perf":
                try:
                    d = json.loads(why or "{}")
                    self.note_perf(model, up, d.get("ttft_ms"), d.get("tok_s"), ts=ts)
                except Exception:
                    pass
                continue
            path = path or ""
            if not (path.startswith("/v1/") or path.startswith("/api/")):
                continue
            if path in ("/api/show", "/api/tags", "/api/ps", "/api/version"):
                continue
            self.record(model, up, classify(kind, status, why or ""), ts=ts, why=why or "")
            n += 1
        return n

    # ------------------------------------------------------------------ scoring
    def rate(self, model: Optional[str], url: str) -> tuple:
        """(time-decayed success rate 0..1 or None, requests counted in window)."""
        if not model:
            return None, 0
        now = self._now()
        with self._lock:
            c = self._cells.get((_model_key(model), self._canon(url)))
            if not c:
                return None, 0
            items = [(t, v) for t, v in c.hist if now - t <= WINDOW_S]
        if not items:
            return None, 0
        num = den = 0.0
        for t, v in items:
            w = 0.5 ** (max(0.0, now - t) / HALF_LIFE_S)
            num += w * v
            den += w
        return (num / den if den else None), len(items)

    def device_metrics(self, model, url):
        """Only trailing-window observations; absence is unknown, never success."""
        rate, count = self.rate(model, url)
        now = self._now()
        with self._lock:
            cell = self._cells.get((_model_key(model), self._canon(url)))
            host_cells = [c for (_, u), c in self._cells.items() if u == self._canon(url)]
            return dict(success_rate=rate, samples=count,
                        success_count_24h=sum(c.last_ok > 0 and now - c.last_ok <= WINDOW_S for c in host_cells),
                        error_count_15m=sum(c.last_fail > 0 and now - c.last_fail <= 900 for c in host_cells),
                        speed_samples=sum(now - t <= WINDOW_S for t, _ in cell.tok_s) if cell else 0,
                        error_count=sum(v == 0 for t, v in cell.hist if now - t <= WINDOW_S) if cell else 0,
                        tok_s=_median([v for t, v in cell.tok_s if now - t <= WINDOW_S]) if cell else None,
                        p50_latency=_median([v for t, v in cell.ttft if now - t <= WINDOW_S]) if cell else None)

    def demoted(self, model: Optional[str], url: str) -> bool:
        r, n = self.rate(model, url)
        return r is not None and n >= DEMOTE_MIN and r < DEMOTE_RATE

    def factor(self, model: Optional[str], url: str) -> float:
        """Time-estimate multiplier >= 1: a host that fails this model looks slower."""
        r, n = self.rate(model, url)
        if r is None or n < 3:
            return 1.0
        # shrink toward 1.0 with few samples
        conf = min(1.0, n / DEMOTE_MIN)
        eff = 1.0 - (1.0 - r) * conf
        return min(MAX_FACTOR, 1.0 / max(eff, 1.0 / MAX_FACTOR)) if eff < 1.0 else 1.0

    def excluded_for(self, model: Optional[str], urls: Iterable[str]) -> set:
        """Demoted hosts to skip for this model. One probe per PROBE_S slips through, and the
        result never excludes every host (a degraded answer beats a refusal)."""
        urls = [(u or "").rstrip("/") for u in urls if u]
        if not model or len(urls) < 2:
            return set()
        now = self._now()
        bad = [u for u in urls if self.demoted(model, u)]
        if not bad or len(bad) >= len(urls):
            return set()
        out = set()
        with self._lock:
            for u in bad:
                c = self._cell(model, u)
                if now - c.probe_at >= PROBE_S:
                    c.probe_at = now          # let one request through to test recovery
                else:
                    out.add(u)
        return out

    def snapshot(self, name_of: Optional[Callable[[str], str]] = None) -> dict:
        now = self._now()
        rows = []
        with self._lock:
            cells = list(self._cells.items())
        for (model, url), c in cells:
            r, n = self.rate(model, url)
            tt = [v for t, v in c.ttft if now - t <= WINDOW_S]
            ts = [v for t, v in c.tok_s if now - t <= WINDOW_S]
            rows.append({
                "model": model, "host": name_of(url) if name_of else url, "url": url,
                "success_rate": None if r is None else round(r, 3), "requests": n,
                "ok_total": c.ok, "fail_total": c.fail, "neutral_total": c.neutral,
                "demoted": r is not None and n >= DEMOTE_MIN and r < DEMOTE_RATE,
                "factor": round(self.factor(model, url), 2),
                "ttft_ms_median": _median(tt), "tok_s_median": _median(ts),
                "last_ok": c.last_ok or None, "last_fail": c.last_fail or None,
                "last_fail_why": c.last_why or None,
                "next_probe_s": (max(0, round(PROBE_S - (now - c.probe_at))) if c.probe_at else None),
            })
        rows.sort(key=lambda x: (x["model"], x["host"]))
        return {"ts": now, "demote_below": DEMOTE_RATE, "demote_min_requests": DEMOTE_MIN,
                "probe_every_s": PROBE_S, "half_life_s": HALF_LIFE_S, "window_s": WINDOW_S,
                "pairs": rows}


# ---------------------------------------------------------------------- capabilities
_TINY_PNG_B64 = ("iVBORw0KGgoAAAANSUhEUgAAAAgAAAAICAIAAABLbSncAAAAFUlEQVR4nGP8z8Dwn4EIwESMolGFlAEAjYoB"
                 "CTRZdU4AAAAASUVORK5CYII=")


def kind_from_show(show: dict) -> dict:
    """Reduce an /api/show answer to the facts that decide endpoint choice."""
    caps = [str(c).lower() for c in (show.get("capabilities") or [])]
    tmpl = (show.get("template") or "").strip()
    return {"capabilities": caps, "has_template": bool(tmpl),
            "embedding": "embedding" in caps,
            "vision": "vision" in caps,
            "tools": "tools" in caps,
            "insert": "insert" in caps,
            "chat": ("completion" in caps or not caps) and bool(tmpl) and "embedding" not in caps}


def test_plan(model: str, info: dict, prompt: str = "Reply with the single word: ready") -> list:
    """Ordered (path, payload, label) attempts that fit the model's capabilities.
    A 400 'does not support ...' on an attempt is a capability mismatch, never a failure."""
    if info.get("embedding"):
        return [("/api/embed", {"model": model, "input": "hello fleet"}, "embed")]
    plans = []
    if info.get("vision") and not info.get("chat_only_text"):
        plans.append(("/api/chat", {"model": model, "stream": False, "options": {"num_predict": 32},
                                    "messages": [{"role": "user", "content": "Describe this image in two words.",
                                                  "images": [_TINY_PNG_B64]}]}, "vision"))
    if info.get("chat") or not info.get("capabilities"):
        plans.append(("/api/chat", {"model": model, "stream": False, "options": {"num_predict": 64},
                                    "messages": [{"role": "user", "content": prompt}]}, "chat"))
    if info.get("tools"):
        plans.append(("/api/chat", {"model": model, "stream": False, "options": {"num_predict": 96},
                                    "messages": [{"role": "user", "content": "What is the weather in Cairo? Use the tool."}],
                                    "tools": [{"type": "function", "function": {
                                        "name": "get_weather", "description": "Weather by city",
                                        "parameters": {"type": "object", "properties": {"city": {"type": "string"}},
                                                       "required": ["city"]}}}]}, "tools"))
    plans.append(("/api/generate", {"model": model, "stream": False, "prompt": prompt,
                                    "options": {"num_predict": 64}}, "generate"))
    return plans


def check_reply(label: str, body: dict) -> bool:
    if label == "embed":
        v = (body.get("embeddings") or [[]])[0]
        return len(v) > 0
    if label == "tools":
        return bool((body.get("message") or {}).get("tool_calls"))
    if label in ("chat", "vision"):
        m = body.get("message") or {}
        return bool((m.get("content") or m.get("thinking") or "").strip())
    return bool((body.get("response") or body.get("thinking") or "").strip())


def is_capability_error(status: int, text: str) -> bool:
    t = (text or "").lower()
    return status in (400, 404, 405, 422, 501) and any(
        k in t for k in ("does not support", "not support", "template", "embedding", "completion", "insert",
                         "tools", "chat"))


class CapabilityCache:
    """/api/show facts cached per (model, digest); digest comes from /api/tags when known."""

    def __init__(self, ttl_s: float = 6 * 3600):
        self.ttl = ttl_s
        self._d: dict = {}

    def get(self, model: str, digest: Optional[str] = None) -> Optional[dict]:
        hit = self._d.get(model)
        if not hit:
            return None
        if digest and hit["digest"] and digest != hit["digest"]:
            return None
        return hit["info"] if time.time() - hit["at"] < self.ttl else None

    def put(self, model: str, info: dict, digest: Optional[str] = None) -> None:
        self._d[model] = {"info": info, "digest": digest, "at": time.time()}
