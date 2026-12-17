"""gpu_monitor.py — fleet-wide GPU awareness for ollama_front.py.

Generalized to N hosts, not a hardcoded pair. The source of truth is a
JSON file (default: fleet_hosts.json next to this module) listing every
front on the LAN:

    [
      {"name": "raider", "url": "http://192.168.1.11:11434"},
      {"name": "hermes", "url": "http://192.168.1.12:11434"}
    ]

Add a machine by adding a line to that file — no service restart, no code
change. The file is re-read on every poll cycle (mtime-cached), so a new
entry is picked up within one `poll_interval`.

Each cycle, every host in the file is probed:
  * If the URL points at this machine (matched against local IPs), GPU
    stats come from a local `nvidia-smi` call — zero network round trip.
  * Otherwise `{url}/gpu/status` is fetched over HTTP with a short timeout.
    A host that doesn't answer is marked unreachable/offline; its last
    known-good reading (if any) is kept but flagged stale, never used for
    routing.

This means:
  * GPU count/model changes (user adds/removes a card) are picked up
    automatically on the next nvidia-smi call — no config needed.
  * A machine going down/booting is detected within one poll interval.
  * A brand-new machine becomes routable as soon as it's added to
    fleet_hosts.json and its front is reachable — no other change needed.
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import socket
import threading
import time
from typing import Optional

import host_models

HISTORY_MS = 10 * 60 * 1000  # 10-minute server-side history window


async def read_local_gpus() -> list[dict]:
    """Return per-GPU stats from `nvidia-smi` on THIS machine, or [] if unavailable."""
    try:
        proc = await asyncio.create_subprocess_exec(
            "nvidia-smi",
            "--query-gpu=index,name,utilization.gpu,memory.used,memory.total,temperature.gpu,"
            "power.draw,power.limit",
            "--format=csv,noheader,nounits",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, _err = await asyncio.wait_for(proc.communicate(), timeout=5.0)
        if proc.returncode != 0:
            return []
        gpus = []
        for line in out.decode().strip().splitlines():
            parts = [p.strip() for p in line.split(",")]
            if len(parts) not in (6, 8):
                continue
            idx, name, util, mem_used, mem_total, temp = parts[:6]
            g = {
                "index": int(idx),
                "name": name,
                "utilization_pct": float(util),
                "memory_used_mb": float(mem_used),
                "memory_total_mb": float(mem_total),
                "temperature_c": float(temp),
            }
            for key, raw in zip(("power_w", "power_limit_w"), parts[6:]):
                try:
                    g[key] = round(float(raw), 1)  # dashboard only; "[N/A]" on some laptop GPUs
                except ValueError:
                    pass
            gpus.append(g)
        only = os.environ.get("FLEET_GPU_INDEXES", "").strip()   # per-GPU front: this host entry is only these GPUs
        if only:
            keep = {int(x) for x in only.replace(" ", "").split(",") if x.strip().isdigit()}
            gpus = [g for g in gpus if g["index"] in keep]
        return gpus
    except Exception:
        return []


def _temp_factor(temp_c: float) -> float:
    """Capacity multiplier that derates GPUs running hot (1.0 below 75C,
    sliding toward 0.4 at 90C+) so routing steers away from near-throttle cards."""
    if temp_c <= 75:
        return 1.0
    return max(0.4, 1.0 - (temp_c - 75) * 0.04)


def _gpu_power(name: str, total_mb: float) -> float:
    """Relative compute weight for a GPU model name; null where unknown,
    so the caller can fall back to a VRAM-proportional weight."""
    lname = (name or "").lower()
    for key, w in (
        # User preference: rank GPUs by generation, best first — 40-series and
        # newer go first; 3090 Ti deliberately LAST (idle reserve, not workhorse).
        ("h100", 3.0), ("b200", 3.5), ("a100", 1.6),
        ("5090", 2.2), ("4090", 2.0), ("5080", 1.4), ("4080", 1.3),
        ("l40", 1.5), ("5000", 1.4),
        ("4070 ti", 0.9), ("4070", 0.75), ("5070 ti", 0.9), ("5070", 0.7),
        ("3070 ti", 0.55), ("3070", 0.45), ("3080 ti", 0.5), ("3080", 0.42),
        ("4060", 0.4), ("4050", 0.3), ("3060", 0.3), ("3050", 0.2),
        ("3090 ti", 0.85),  # real workhorse per user: use it FIRST for jobs it can handle
    ):
        if key in lname:
            return w
    # Unknown model: assume capability roughly tracks VRAM (24GB card ≈ 0.85).
    return min(1.2, max(0.15, (total_mb or 8000) / 28000.0))


def _score(gpus: list[dict]) -> dict:
    """Summarize a host's GPUs into one comparable capacity score.

    `capacity` = sum over GPUs of  compute_power × free_VRAM(GB) ×
    idle_headroom × thermal_factor, i.e. how much *useful work* this host
    could take on right now. A 3090 Ti with 20GB free idles worth ~2x a
    4090 laptop with 2GB free and a busy card."""
    if not gpus:
        return {"free_mb": 0.0, "avg_util": 100.0, "gpu_count": 0, "capacity": 0.0,
                "max_temp": 0.0}
    free_mb = sum(g["memory_total_mb"] - g["memory_used_mb"] for g in gpus)
    avg_util = sum(g["utilization_pct"] for g in gpus) / len(gpus)
    max_temp = max(g.get("temperature_c", 0.0) for g in gpus)
    capacity = 0.0
    for g in gpus:
        power = _gpu_power(g.get("name", ""), g.get("memory_total_mb", 0.0))
        free_g = max(0.0, (g["memory_total_mb"] - g["memory_used_mb"]) / 1024.0)
        headroom = 1.0 - 0.5 * (g.get("utilization_pct", 0.0) / 100.0)
        factor = _temp_factor(g.get("temperature_c", 0.0))
        # User preference: the 4090 is the preferred workhorse. When it is
        # genuinely free (>= 8GB VRAM open, low load), boost it so it wins
        # the queue over nominally-higher-capacity hosts. Busy/hot 4090
        # keeps no boost and loses to idle hosts as usual.
        lname = (g.get("name", "") or "").lower()
        if "4090" in lname and free_g >= 8 and g.get("utilization_pct", 0) <= 50:
            factor *= 1.5
        capacity += power * free_g * headroom * factor
    return {"free_mb": free_mb, "avg_util": avg_util, "gpu_count": len(gpus),
            "capacity": round(capacity, 2), "max_temp": max_temp}


def _local_ips() -> set[str]:
    """Every IP this machine answers to, best-effort, for self-detection."""
    ips = {"127.0.0.1", "localhost"}
    try:
        ips.add(socket.gethostbyname(socket.gethostname()))
    except Exception:
        pass
    try:
        # Doesn't actually send a packet — just asks the kernel to pick the
        # outbound-route source IP, which is the LAN IP on a normal box.
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            ips.add(s.getsockname()[0])
    except Exception:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None):
            ips.add(info[4][0])
    except Exception:
        pass
    return ips


def _url_host(url: str) -> str:
    return url.split("://", 1)[-1].split("/", 1)[0].split(":")[0]


def _url_port(url: str) -> int:
    tail = url.split("://", 1)[-1].split("/", 1)[0]
    if ":" in tail:
        try:
            return int(tail.rsplit(":", 1)[1])
        except ValueError:
            return 80
    return 80



INVENTORY_KEYS = ("model_inventory_source", "model_inventory_status", "model_inventory_at", "model_inventory_error")
# A home server's list is only routable/confirmed while younger than this (hub clock).
SERVER_INVENTORY_MAX_AGE_S = float(os.environ.get("FLEET_SERVER_INVENTORY_MAX_AGE_S", "180"))
# Agents report how old their list was when sent; anything beyond this is not believed.
_MAX_REPORTED_AGE_S = 3600.0
# Names the front adds to its own /api/tags; they are not installed models.
SYNTHETIC_DIGESTS = frozenset({"strata0big0model0server", "openjev0system0one0decision0engine"})


def _finite(v) -> Optional[float]:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    v = float(v)
    return v if v == v and v not in (float("inf"), float("-inf")) else None


def clean_models(models):
    """(rows, error): a validated copy of a model list, or (None, reason). Never invents entries."""
    if models is None:
        return None, "inventory not reported"
    if not isinstance(models, list):
        return None, "inventory is not a list"
    rows = []
    for m in models:
        if not isinstance(m, dict) or not isinstance(m.get("name"), str) or not m["name"].strip():
            return None, "inventory has an entry without a model name"
        if m.get("digest") in SYNTHETIC_DIGESTS:
            continue
        rows.append(m)
    return rows, None


def inventory_report(body: dict) -> dict:
    """The inventory provenance an agent put in its heartbeat body (types checked, nothing trusted)."""
    out = {k: body[k] for k in ("model_inventory_source", "model_inventory_status", "model_inventory_error")
           if isinstance(body.get(k), str)}
    out.update({k: _finite(body.get(k)) for k in ("model_inventory_at", "model_inventory_age_s")
                if _finite(body.get(k)) is not None})
    return out


def _collected_at(reported: dict, received_at: float) -> float:
    """When the list was read, on the hub clock and never in the future.

    Prefer the agent's reported age (clock-skew free); else its reported time
    clamped to now; else the receipt time (the agent did not say).
    """
    age = _finite(reported.get("model_inventory_age_s"))
    if age is not None and 0 <= age <= _MAX_REPORTED_AGE_S:
        return received_at - age
    at = _finite(reported.get("model_inventory_at"))
    if at is not None:
        return min(at, received_at)
    return received_at


def _inventory(models, source: str, received_at: float, reported: Optional[dict] = None):
    """(rows, meta): validated list plus provenance. A missing/invalid list is 'unavailable', never filled in."""
    reported = reported or {}
    src = reported.get("model_inventory_source") or source
    rows, err = clean_models(models)
    if rows is None:
        return None, {"model_inventory_source": src, "model_inventory_status": "unavailable", "model_inventory_at": None,
                      "model_inventory_error": reported.get("model_inventory_error") or err}
    return rows, {"model_inventory_source": src, "model_inventory_status": "verified",
                  "model_inventory_at": _collected_at(reported, received_at), "model_inventory_error": None}


LLAMA_SERVER = "llama_server"
LLAMA_INVENTORY_SOURCE = "llama_server_v1_models"


def is_llama_server(h) -> bool:
    return isinstance(h, dict) and h.get("backend") == LLAMA_SERVER


def parse_llama_models(body, model_sizes=None):
    """Model rows from a llama-server GET /v1/models body ({"data":[{"id"}], "models":[{"name"}]}).
    None when the body has no usable shape (inventory 'unavailable'); [] when it lists nothing.
    model_sizes (host config, name -> GB) fills in a size; no size is ever invented."""
    if not isinstance(body, dict):
        return None
    names = []
    for key, fields in (("data", ("id", "model")), ("models", ("name", "model"))):
        for m in (body.get(key) or []):
            if not isinstance(m, dict):
                continue
            n = next((m[f] for f in fields if isinstance(m.get(f), str) and m[f].strip()), None)
            if n and n not in names:
                names.append(n)
    if not names and not isinstance(body.get("data"), list) and not isinstance(body.get("models"), list):
        return None
    sizes = model_sizes if isinstance(model_sizes, dict) else {}
    rows = []
    for n in names:
        row = {"name": n, "backend": LLAMA_SERVER}
        gb = _finite(sizes.get(n))
        if gb and gb > 0:
            row["size"] = int(gb * 1e9)
        rows.append(row)
    return rows


def reported_num_parallel(env=None) -> Optional[int]:
    """OLLAMA_NUM_PARALLEL as configured for THIS host's daemon (FLEET_NUM_PARALLEL wins), else None."""
    env = os.environ if env is None else env
    for key in ("FLEET_NUM_PARALLEL", "OLLAMA_NUM_PARALLEL"):
        try:
            v = int(str(env.get(key) or "").strip())
        except ValueError:
            continue
        if v > 0:
            return v
    return None


def usable_models(h: dict, now: Optional[float] = None):
    """The host's model list when it may be routed on, else None (treated as 'not declared').

    Routable = verified and collected within SERVER_INVENTORY_MAX_AGE_S. Entries
    without any provenance keys (hand-built state) keep the old behaviour.
    """
    models = h.get("models")
    if "model_inventory_status" not in h:
        return models
    at = _finite(h.get("model_inventory_at"))
    if h.get("model_inventory_status") != "verified" or at is None or not isinstance(models, list):
        return None
    return models if (now if now is not None else time.time()) - at <= SERVER_INVENTORY_MAX_AGE_S else None


class HostsFile:
    """Hot-reloading reader for the fleet host registry.

    Each entry: {"name": ..., "url": ..., "mode": "pull"|"push"}.
    `pull` (LAN default): the hub polls {url}/gpu/status as always.
    `push` (out-of-LAN): the remote agent POSTs samples to our /gpu/ingest;
      `url` is optional for push hosts (used only for display/deep-links).
    """

    def __init__(self, path: str):
        self.path = path
        self._mtime: float = -1.0
        self._hosts: list[dict] = []
        self._pollable: list[dict] = []

    def load(self) -> list[dict]:
        try:
            mtime = os.path.getmtime(self.path)
        except OSError:
            return self._hosts
        if mtime == self._mtime:
            return self._hosts
        try:
            with open(self.path, "r") as f:
                data = json.load(f)
            hosts = [h for h in data if h.get("name") and (h.get("url") or h.get("mode") == "push")]
            self._hosts = hosts
            self._pollable = [h for h in hosts if h.get("url") and h.get("mode", "pull") != "push"]
            self._mtime = mtime
        except Exception:
            pass  # keep last-known-good list rather than go blind on a bad edit
        return self._hosts

    def pull_hosts(self) -> list[dict]:
        """Only hosts this machine should actively poll (mode=pull, default)."""
        self.load()
        return self._pollable


def _yield_blocks(h: dict) -> bool:
    """Yielded to its user AND not exempted for the current request (fleet_admission.YIELD_EXEMPT)."""
    from fleet_admission import host_yield_blocks   # lazy: fleet_admission imports this module
    return host_yield_blocks(h)


class FleetMonitor:
    """Polls every host in fleet_hosts.json; local host is read via nvidia-smi,
    remote hosts via their front's /gpu/status. Feeds routing decisions."""

    def __init__(self, hosts_file: str, self_name: Optional[str] = None,
                 poll_interval: float = 5.0, stale_after: float = 30.0,
                 upstream_url: Optional[str] = None):
        self.hosts = HostsFile(hosts_file)
        self.self_name = self_name
        self.poll_interval = poll_interval
        self.stale_after = stale_after
        self.state: dict[str, dict] = {}  # name -> {url, gpus, ts, reachable, is_self}
        self._last_pick: Optional[str] = None  # routing stickiness (anti-flapping)
        # Weaker-GPU preference (user directive): a host finishing within
        # FIT_TOLERANCE of the best estimate still counts as "can do the job
        # fine"; among those we prefer the least powerful card.
        self.FIT_TOLERANCE = float(os.environ.get("FLEET_FIT_TOLERANCE", "1.8"))
        # Serving-port viability: monitoring samples arriving via push say
        # nothing about whether SERVING to this host works. Cached per poll
        # cycle: url -> (ts, tcp_connect_ok).
        self.serve_probe: dict[str, tuple[float, bool]] = {}
        # Upstream health: hosts that just 500'd or timed out get a short
        # cooldown so a burst of failures stops hitting the same sick host.
        self.upstream_err: dict[str, float] = {}  # url -> last failure time.time()
        # (site url, model key) -> time.time() until which that site controller is treated as
        # not having the model: it answered "no PC available" for it (a capacity refusal, not
        # a host failure, so it never touches upstream_err or the circuit breaker).
        self.site_refusals: dict[tuple, float] = {}
        self.health = None      # fleet_lb.HealthRegistry, attached by the front
        self.on_release = None  # called after a slot is released (wakes the admission queue)
        # How long a booked slot is usually held, per url (EWMA of begin->end),
        # used to estimate the wait on a full host. Seeded by FLEET_DEFAULT_HOLD_S.
        self.hold_s: dict[str, float] = {}
        self.FAIL_COOLDOWN_S = float(os.environ.get("FLEET_FAIL_COOLDOWN_S", "30"))
        # Resident-fit headroom: a model file of N GB needs ~2x that in free
        # VRAM once KV cache, context and CUDA workspace are added. Without
        # this, small models got sent to hosts whose RAM was eaten by a big
        # idle resident model and llama.cpp fell back to slow CPU offload.
        self.VRAM_HEADROOM = float(os.environ.get("FLEET_VRAM_HEADROOM", "2.0"))
        # Quick-window (user directive: "utilizing lower GPUs that can do the
        # task fine before stronger GPU"). When the fastest host would finish
        # in under this many seconds, a weak GPU that finishes within the same
        # absolute window counts as "can do the task fine" no matter how many
        # times slower it is — 2 s on the 4090 vs 5 s on the 3090 Ti is still
        # quick, so spread the load instead of stacking the 4090.
        self.QUICK_WINDOW_S = float(os.environ.get("FLEET_QUICK_WINDOW_S", "6.0"))
        self._last_note: str = ""  # human-readable pick rationale for events
        # In-flight request registry per host URL — the backbone of queue-aware
        # routing. Each entry maps url -> list of monotonic start timestamps.
        self.inflight: dict[str, list[float]] = {}
        self._inflight_lock = threading.Lock()
        # Safety net for a slot whose owner vanished before it could release.
        # 1800 s let one aborted client shed "fleet busy" for half an hour;
        # normal release is immediate (now with an exact token), so 120 s is
        # ample. Override with FLEET_MAX_REQ_SECONDS if a site needs longer.
        self.max_req_seconds = float(os.environ.get("FLEET_MAX_REQ_SECONDS", "120"))
        self.upstream_url = upstream_url  # local Ollama, for self-models in routing
        self.local_yield_fn = None  # set by the front: () -> {"yielded":..,"yield_until":..,"yield_reason":..}
        self.device_metrics = None
        self._device_request_index = 0
        self._device_cursors = {}
        self.selection_counts = {}
        self._device_select_lock = threading.RLock()
        self.model_factor = None  # set by the front: (model, url) -> time-estimate multiplier >= 1 (model_stats)
        # Smart routing: per-host performance history (1 h rolling window) and a
        # model-size registry. tok_s = measured generation speed from proxied
        # completions; fb_ms = first-byte link latency per host. Feeds
        # pick_host()'s "who finishes this job quickest" estimate.
        self.perf: dict[str, dict] = {}  # url -> {"tok_s": deque[(ts, v)], "fb_ms": deque[(ts, v)]}
        self.model_sizes: dict[str, float] = {}  # model name -> size GB (from /api/tags pushes)
        self.PERF_WINDOW = float(os.environ.get("FLEET_PERF_WINDOW_S", "3600"))
        self._client = None
        self._task: Optional[asyncio.Task] = None
        self._local_ips = _local_ips()
        # Server-side utilization history (10 min window), survives page close.
        self.hist_path = os.path.join(os.path.dirname(os.path.abspath(hosts_file)), ".gpu_history.json")
        self.history: dict[str, dict] = {}  # key "{host}·GPU{i}" -> {t:[ms], v:[GB]}
        self._hist_loaded = False
        self._hist_flush_at = 0.0
        self._load_history()

    def _load_history(self) -> None:
        """Restore previous history window from disk (fills the gap after a restart)."""
        try:
            with open(self.hist_path, "r") as f:
                data = json.load(f)
            now_ms = time.time() * 1000.0
            self.history = {
                k: s for k, s in (data or {}).items()
                if isinstance(s, dict) and s.get("t") and now_ms - s["t"][-1] <= HISTORY_MS
            }
        except Exception:
            self.history = {}
        self._hist_loaded = True

    def _record_history(self) -> None:
        """Append one sample per online GPU; prune the 10-minute window; flush periodically."""
        if getattr(self, "persist_sample", None):
            self.persist_sample()
        now_ms = time.time() * 1000.0
        for name, entry in self.state.items():
            if not entry.get("reachable") or not entry.get("gpus"):
                continue
            for g in entry["gpus"]:
                k = f"{name}·GPU{g.get('index', 0)}"
                s = self.history.setdefault(k, {"t": [], "v": [], "u": [], "c": [], "measured": True})
                if s.get("measured") is not True:
                    for field in ("v", "u"):
                        s[field] = [v if v else None for v in s.get(field, [])]
                    s["measured"] = True
                for field in ("v", "u", "c"):
                    s.setdefault(field, [])
                    s[field][:0] = [None] * (len(s["t"]) - len(s[field]))
                s["t"].append(now_ms)
                for field, source, scale in (("v", "memory_used_mb", 1024),
                                             ("u", "utilization_pct", 1), ("c", "temperature_c", 1)):
                    value = g.get(source)
                    s[field].append(round(float(value) / scale, 2) if value is not None else None)
                while s["t"] and now_ms - s["t"][0] > HISTORY_MS:
                    for field in ("t", "v", "u", "c"):
                        s[field].pop(0)
        # prune series not seen in the window
        for k in list(self.history.keys()):
            s = self.history[k]
            if not s["t"] or now_ms - s["t"][-1] > HISTORY_MS:
                del self.history[k]
        # flush to disk at most every 30s so a service restart loses <30s
        if time.time() >= self._hist_flush_at:
            self._hist_flush_at = time.time() + 30.0
            try:
                tmp = self.hist_path + ".tmp"
                with open(tmp, "w") as f:
                    json.dump(self.history, f)
                os.replace(tmp, self.hist_path)
            except Exception:
                pass

    def history_snapshot(self) -> dict:
        return {"window_s": HISTORY_MS, "series": self.history}

    def _is_self(self, host: dict) -> bool:
        if self.self_name and host["name"] == self.self_name:
            return True
        if self.self_name and any(h.get("name") == self.self_name for h in self.hosts.load()):
            return False   # several entries share this machine's IP (per-GPU hosts): only the named one is self
        return _url_host(host["url"]) in self._local_ips

    async def start(self, client) -> None:
        self._client = client
        await self._poll_once()  # warm cache before serving traffic
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()

    async def _loop(self) -> None:
        while True:
            try:
                await asyncio.sleep(self.poll_interval)
                await self._poll_once()
            except asyncio.CancelledError:
                break
            except Exception:
                await asyncio.sleep(self.poll_interval)

    async def _poll_llama_server(self, host: dict, url: str, prev: dict) -> None:
        """Poll a llama-server host: GET /health then /v1/models (3 s each). The ids it serves are its verified
        inventory (provenance llama_server_v1_models); it reports no GPU telemetry (a CPU/RAM server)."""
        name = host["name"]
        try:
            h = await self._client.get(f"{url}/health", timeout=3.0)
            hb = h.json() if h.status_code == 200 else {}
            if h.status_code != 200 or (isinstance(hb, dict) and hb.get("status") not in (None, "ok")):
                raise RuntimeError(f"/health {h.status_code} {hb}")
            r = await self._client.get(f"{url}/v1/models", timeout=3.0)
            r.raise_for_status()
            rows = parse_llama_models(r.json(), host.get("model_sizes"))
            now_ts = time.time()
            models, inv = _inventory(rows, LLAMA_INVENTORY_SOURCE, now_ts)
            self.state[name] = {"url": url, "gpus": [], "ts": now_ts, "reachable": True, "is_self": False,
                                "backend": LLAMA_SERVER, "models": models, **inv}
            for m in (models or []):
                if m.get("size"):
                    self.model_sizes[m["name"]] = float(m["size"]) / 1e9
        except Exception:
            self.state[name] = {**prev, "url": url, "reachable": False, "is_self": False,
                                "backend": LLAMA_SERVER, "ts": prev.get("ts", 0.0)}

    async def _poll_once(self) -> None:
        hosts = self.hosts.pull_hosts()  # push-mode hosts arrive via ingest_sample() instead
        for host in hosts:
            name, url = host["name"], host["url"].rstrip("/")
            prev = self.state.get(name, {})
            if host.get("backend") == LLAMA_SERVER:
                # A llama-server (Unsloth) instance has no /gpu/status or /api/tags, and may sit on this
                # machine's own loopback: never treat it as the local Ollama.
                await self._poll_llama_server(host, url, prev)
                continue
            is_self = self._is_self(host)
            if is_self:
                gpus = await read_local_gpus()
                models = None
                if self.upstream_url and self._client:
                    try:
                        tags = (await self._client.get(f"{self.upstream_url}/api/tags", timeout=10.0)).json()
                        models = [{"name": m.get("name"), "size": m.get("size"), "digest": m.get("digest")}
                                  for m in (tags.get("models") or []) if m.get("name")]
                    except Exception:
                        models = None
                now_ts = time.time()
                models, inv = _inventory(models, "own_ollama", now_ts)
                self.state[name] = {"url": url, "gpus": gpus, "ts": now_ts,
                                     "reachable": True, "is_self": True, "models": models, **inv,
                                     "num_parallel": reported_num_parallel(),
                                     **(self.local_yield_fn() if self.local_yield_fn else {})}
                for m in (models or []):
                    try:
                        if m.get("name") and m.get("size"):
                            self.model_sizes[m["name"]] = float(m["size"]) / 1e9
                    except (TypeError, ValueError, AttributeError):
                        pass
                continue
            try:
                r = await self._client.get(f"{url}/gpu/status", timeout=3.0)
                data = r.json()
                # A peer whose GPU is leased for a render serves no LLM traffic: never route to it.
                now_ts = time.time()
                peer_models, inv = _inventory(data.get("models"), "peer_own_ollama", now_ts)
                self.state[name] = {"url": url, "gpus": data.get("gpus", []), "leased": bool(data.get("leased")),
                                    "ts": now_ts, "reachable": True, "is_self": False,
                                    "models": peer_models, **inv,
                                    **{k: data.get(k) for k in ("cpu_pct", "ram_used_mb", "ram_total_mb", "num_parallel")},
                                    "yielded": bool(data.get("yielded")), "yield_until": data.get("yield_until"),
                                    "yield_reason": data.get("yield_reason"),
                                    "presence": data.get("presence"),
                                    "active_user": bool(data.get("active_user"))}
                for m in (peer_models or []):
                    try:
                        if m.get("name") and m.get("size"):
                            self.model_sizes[m["name"]] = float(m["size"]) / 1e9
                    except (TypeError, ValueError, AttributeError):
                        pass
            except Exception:
                # Keep last-known gpu reading (for display) but mark unreachable now;
                # freshness check in snapshot() prevents stale data from being routed to.
                self.state[name] = {**prev, "url": url, "reachable": False,
                                     "is_self": False, "ts": prev.get("ts", 0.0)}
        # Serving-reachability probe: push agents report GPU samples on time
        # while the host's serving port can be dead (firewall reject, stopped
        # fleet proxy). Route data and serving viability are separate signals:
        # probe every remote host's serve URL with a cheap TCP connect each
        # poll cycle; pick_host() drops hosts with a fresh failing probe.
        remote = [(n, str(u)) for n, e in self.state.items()
                  if (u := e.get("url")) and not e.get("is_self")]
        # A tunnel host (Medianet controller, http://<name>.tunnel.fleet:11434) has no
        # TCP port the hub can dial: requests ride the controller's own websocket. The
        # TCP probe always failed for it, opened its circuit and dropped it from every
        # pick, so Medianet was never routed. Its serving viability is the tunnel
        # session's freshness (state frames arrive every few seconds while connected).
        remote = self._tunnel_serving(remote, time.time())

        async def _probe(url: str):
            hn, pn = _url_host(url), _url_port(url)
            try:
                _, w = await asyncio.wait_for(asyncio.open_connection(hn, pn), timeout=1.5)
                w.close()
                return url, True
            except Exception:
                return url, False

        if remote:
            now_t = time.time()
            results = await asyncio.gather(*(_probe(u) for _, u in remote))
            for (_, _url), outcome in zip(remote, results):
                self.serve_probe[_url] = (now_t, outcome[1])
            dead = [n for (n, _), (_, ok) in zip(remote, results) if not ok]
            if dead:
                print(f"[probe] serving port unreachable: {dead}", flush=True)
        # Drop hosts removed from the registry so the dashboard doesn't show ghosts.
        # Push-mode hosts never appear in pull_hosts(), so keep them alive explicitly.
        known = {h["name"] for h in hosts}
        known |= {h["name"] for h in self.hosts.load() if h.get("mode") == "push"}
        for stale_name in list(self.state.keys()):
            if stale_name not in known:
                del self.state[stale_name]
        self._record_history()

    def ingest_sample(self, name: str, gpus: list[dict], models: Optional[list] = None,
                      yielded: Optional[dict] = None, telemetry: Optional[dict] = None,
                      members: Optional[list] = None, inventory: Optional[dict] = None) -> bool:
        """Accept a pushed sample from a push-mode remote agent (out-of-LAN host).

        Mirrors what _poll_once does for pull hosts: update state so routing,
        history and the dashboard see it exactly like a polled host. Rejects
        names not present in fleet_hosts.json with mode=push. Models (if provided)
        are validated, stored with their provenance (source, status, collection
        time on the hub clock via the agent-reported age, clamped to now), and
        used so routing can avoid hosts that lack the requested model. A list
        that is invalid, unreported or older than SERVER_INVENTORY_MAX_AGE_S is
        never routed on.
        """
        entry = next((h for h in self.hosts.load()
                      if h.get("name") == name and h.get("mode") == "push"), None)
        if entry is None:
            return False
        now_ts = time.time()
        prev = self.state.get(name) or {}
        not_reported = models is None
        models, inv = _inventory(models, "agent_push", now_ts, inventory)
        if not_reported and (inventory or {}).get("model_inventory_status") is None \
                and isinstance(prev.get("models"), list) and prev.get("model_inventory_at"):
            # A GPU-only heartbeat (no inventory fields at all) keeps this host's
            # own last list with its original collection time, so it ages out.
            models = prev["models"]
            inv = {k: prev.get(k) for k in INVENTORY_KEYS}
        self.state[name] = {"url": entry.get("url"), "gpus": gpus if isinstance(gpus, list) else [],
                            "ts": now_ts, "reachable": True, "is_self": False,
                            "mode": "push", "models": models, **inv,
                            **{k: (telemetry or {}).get(k) for k in ("cpu_pct", "ram_used_mb", "ram_total_mb", "num_parallel")},
                            "members": members,
                            **({"yielded": bool(yielded.get("yielded")), "yield_until": yielded.get("yield_until"),
                                "yield_reason": yielded.get("yield_reason"),
                                "active_user": bool(yielded.get("active_user"))} if isinstance(yielded, dict) else {})}
        if models is not None:
            for m in models:
                try:
                    if m.get("name") and m.get("size"):
                        self.model_sizes[m["name"]] = float(m["size"]) / 1e9
                except (TypeError, ValueError, AttributeError):
                    pass
        self._record_history()
        return True

    def _fresh(self, entry: dict) -> bool:
        return entry.get("reachable", False) and (time.time() - entry.get("ts", 0.0)) <= self.stale_after

    def snapshot(self) -> list[dict]:
        """Full table for the dashboard / /gpu/fleet endpoint."""
        out = []
        for name, entry in sorted(self.state.items()):
            if entry.get("is_self") and self.local_yield_fn:
                entry = {**entry, **self.local_yield_fn()}  # live, not up to one poll stale
            fresh = self._fresh(entry)
            score = _score(entry.get("gpus", [])) if fresh else None
            out.append({
                "name": name,
                "url": entry.get("url"),
                "mode": entry.get("mode", "pull"),
                "is_self": entry.get("is_self", False),
                **({"backend": entry["backend"]} if entry.get("backend") else {}),
                "online": fresh,
                "last_seen_s_ago": round(time.time() - entry["ts"], 1) if entry.get("ts") else None,
                "gpus": entry.get("gpus", []),
                **{k: entry.get(k) for k in ("cpu_pct", "ram_used_mb", "ram_total_mb", "num_parallel")},
                "score": score,
                "leased": entry.get("leased", False),
                "active_user": entry.get("active_user", False),
                "models": entry.get("models"),
                **{k: entry[k] for k in INVENTORY_KEYS if k in entry},
                "yielded": bool(entry.get("yielded")) and (entry.get("yield_until") or 0) > time.time(),
                "yield_until": entry.get("yield_until"),
                "yield_reason": entry.get("yield_reason"),
                "presence": entry.get("presence"),  # which signal (local / remote / synthetic) and how old
            })
        return out

    def url_to_name(self) -> dict[str, str]:
        """Map host front URL -> friendly hostname for display."""
        out = {}
        for h in self.snapshot():
            if h.get("url"):
                out[h["url"]] = h["name"]
        return out

    # -------------------------- queue tracking --------------------------- #
    def begin_request(self, url: str) -> float:
        """Register that one proxied inference request started on `url`.

        Returns an opaque token (the monotonic booking time) identifying this
        exact slot. Pass it to end_request() so overlapping requests release
        their OWN booking instead of an arbitrary one.
        """
        token = time.monotonic()
        with self._inflight_lock:
            self.inflight.setdefault(url, []).append(token)
        return token

    def end_request(self, url: str, token: Optional[float] = None) -> None:
        """Unregister a finished (or failed/aborted) request on `url`.

        With a token, remove exactly that booking. The old lst.pop() removed
        the NEWEST entry even when the finishing request was the oldest one,
        so an aborted client's stale slot survived and shed 503s. Callers
        without a token (legacy) remove the oldest booking instead.
        """
        with self._inflight_lock:
            lst = self.inflight.get(url)
            if not lst:
                return
            if token is None:
                lst.pop(0)  # oldest first: aborts arrive in start order
            else:
                try:
                    lst.remove(token)
                    held = time.monotonic() - token
                    if 0 <= held < 3600:
                        old = self.hold_s.get(url)
                        self.hold_s[url] = held if old is None else 0.7 * old + 0.3 * held
                except ValueError:
                    pass  # already reaped by _reap_inflight — nothing to do
            if not lst:
                self.inflight.pop(url, None)
        if self.on_release is not None:
            try:
                self.on_release()
            except Exception:
                pass

    # ------------------------- performance history ------------------------- #
    def record_req(self, url: str, first_ms: Optional[float] = None,
                   tok_s: Optional[float] = None) -> None:
        """Record one completed request's observed metrics for `url`.

        first_ms = send→first-byte latency (link + upstream scheduling);
        tok_s = measured generation speed (eval_count / eval_duration when the
        upstream reports it). Both feed pick_host()'s speed estimate; both
        keep a rolling window (PERF_WINDOW, default 1 h) so a host's recent
        behaviour — including transient link slowness — dominates.
        """
        if not url or (first_ms is None and tok_s is None):
            return
        now = time.time()
        p = self.perf.setdefault(url, {"tok_s": [], "fb_ms": []})
        if tok_s is not None and tok_s > 0:
            p["tok_s"].append((now, float(tok_s)))
        if first_ms is not None and first_ms >= 0:
            p["fb_ms"].append((now, float(first_ms)))
        for key in ("tok_s", "fb_ms"):
            lst = p[key]
            while lst and now - lst[0][0] > self.PERF_WINDOW:
                lst.pop(0)

    def link_s(self, url: str) -> Optional[float]:
        """Mean first-byte latency (s) over the window; None if unmeasured."""
        p = self.perf.get(url)
        if not p or not p["fb_ms"]:
            return None
        return sum(v for _, v in p["fb_ms"]) / len(p["fb_ms"]) / 1000.0

    def hist_tok_s(self, url: str) -> Optional[float]:
        """Mean measured generation speed (tok/s) over the window; None if unmeasured."""
        p = self.perf.get(url)
        if not p or not p["tok_s"]:
            return None
        return sum(v for _, v in p["tok_s"]) / len(p["tok_s"])

    def _reap_inflight(self) -> None:
        """Drop entries older than max_req_seconds (default 120 s) so a vanished
        client can't permanently skew routing (belts-and-braces; end_request is
        the normal path)."""
        cutoff = time.monotonic() - self.max_req_seconds
        with self._inflight_lock:
            for url in list(self.inflight):
                self.inflight[url] = [t for t in self.inflight[url] if t >= cutoff]
                if not self.inflight[url]:
                    del self.inflight[url]

    def hold_estimate(self, url: str, default: float = 30.0) -> float:
        """Typical seconds one request holds a slot on url (EWMA), else default."""
        return self.hold_s.get(url, default)

    def oldest_booking_age(self, url: str) -> float:
        """Seconds the oldest current booking on url has been running (0 when idle)."""
        with self._inflight_lock:
            lst = self.inflight.get(url) or []
            return max(0.0, time.monotonic() - min(lst)) if lst else 0.0

    def inflight_counts(self) -> dict[str, int]:
        """url -> number of requests currently executing (or queued) on it."""
        self._reap_inflight()
        with self._inflight_lock:
            return {u: len(v) for u, v in self.inflight.items() if v}

    def queue_snapshot(self) -> list[dict]:
        """Dashboard payload: recent in-flight requests that are still running
        or waiting, oldest first."""
        self._reap_inflight()
        now = time.monotonic()
        out = []
        with self._inflight_lock:
            for url, lst in self.inflight.items():
                if not lst:
                    continue
                out.append({"url": url, "count": len(lst),
                            "age_ms": round((now - min(lst)) * 1000, 1)})
        return sorted(out, key=lambda q: q["count"], reverse=True)

    def _tunnel_serving(self, remote: list, now_t: float) -> list:
        """Record tunnel hosts' serving viability from tunnel freshness; return the hosts to TCP-probe."""
        for n, u in remote:
            if ".tunnel.fleet" in u:
                self.serve_probe[u] = (now_t, now_t - float(self.state.get(n, {}).get("ts") or 0.0) < 45.0)
        return [(n, u) for n, u in remote if ".tunnel.fleet" not in u]

    def _serve_probe_ok(self, url: str, now_t: float) -> bool:
        pb = self.serve_probe.get(url)
        if pb is None:
            return True  # no probe yet — allow through, fail open
        if now_t - pb[0] > 45.0:
            return True  # stale — allow through
        return pb[1]

    def note_upstream_fail(self, url: str) -> None:
        """Record an upstream failure (5xx / timeout / proxy error) for cooldown."""
        self.upstream_err[url] = time.time()
        if self.health is not None:
            self.health.record_failure(url, "upstream error or 5xx")

    def note_upstream_ok(self, url: str) -> None:
        """Clear any cooldown on a host that just completed a request fine."""
        self.upstream_err.pop(url, None)
        if self.health is not None:
            self.health.record_success(url)

    def note_site_refusal(self, url: str, model: Optional[str], ttl_s: float) -> None:
        """A site controller refused this model ("no PC available"): skip it for that model for ttl_s."""
        from fleet_lb import model_key
        key = model_key(model)
        if key and ttl_s > 0:
            self.site_refusals[((url or "").rstrip("/"), key)] = time.time() + ttl_s

    def site_refused(self, url: str, model: Optional[str], now_t: Optional[float] = None) -> bool:
        from fleet_lb import model_key
        key = model_key(model)
        if not key:
            return False
        until = self.site_refusals.get(((url or "").rstrip("/"), key))
        if until is None:
            return False
        if (now_t if now_t is not None else time.time()) >= until:
            self.site_refusals.pop(((url or "").rstrip("/"), key), None)
            return False
        return True

    def _upstream_ok(self, url: str, now_t: float) -> bool:
        last = self.upstream_err.get(url)
        if last is None:
            return True
        return (now_t - last) >= self.FAIL_COOLDOWN_S

    def host_cfg(self, url: str) -> dict:
        """Registry entry (fleet_hosts.json) of the host whose front/serve URL is `url`."""
        u = (url or "").rstrip("/")
        for h in self.hosts.load():
            if (h.get("url") or "").rstrip("/") == u:
                return h
        return {}

    def device_candidates(self, model):
        """Adapt cached telemetry only. Never probe or expose host credentials."""
        from fleet_lb import model_key
        from device_select import power_rank
        counts = self.inflight_counts()
        rows = []
        for h in self.snapshot():
            url = (h.get("url") or "").rstrip("/")
            cfg = self.host_cfg(url)
            if cfg.get("route") is False:
                continue
            if model and not host_models.model_enabled(h.get("name"), model):
                continue   # fleet/host-models.json: this model is disabled on this machine
            cards = h.get("gpus") or []
            card = max(cards, key=lambda g: g.get("memory_total_mb", 0), default={})
            status, circuit, loaded = self.health.device_health(url) if self.health else ("UNKNOWN", "closed", set())
            metrics = self.device_metrics(model, url) if self.device_metrics else {}
            names = {model_key(m.get("name") if isinstance(m, dict) else m) for m in usable_models(h) or []}
            row = dict(name=h["name"], url=url, is_self=h.get("is_self"), online=h.get("online"),
                       gpu_name=card.get("name"), vram_total_mb=card.get("memory_total_mb", 0),
                       vram_free_mb=card.get("memory_total_mb", 0) - card.get("memory_used_mb", 0),
                       slots=cfg.get("slots"), inflight=counts.get(url, 0), loaded_models=sorted(loaded),
                       has_model=bool(model and (model_key(model) in names or model_key(model) in loaded)),
                       temp=max((g["temperature_c"] for g in cards if g.get("temperature_c") is not None), default=None), util=(h.get("score") or {}).get("avg_util"),
                       yielded=h.get("yielded"), leased=h.get("leased"), circuit=circuit,
                       active_user=h.get("active_user", cfg.get("active_user", False)),
                       secondary=cfg.get("secondary", cfg.get("cafe", False)),
                       ram_offload_mb=cfg.get("ram_offload_mb"), backend=cfg.get("backend"),
                       reserved_heavy=cfg.get("reserved_heavy", "raider" in h["name"].lower() and cfg.get("backend") != LLAMA_SERVER),
                       **metrics)
            if callable(getattr(self, "performance_flags", None)):
                row.update(self.performance_flags(h["name"], url))
            # Successful model observations are also real health samples.
            row["health"] = "KNOWN" if metrics.get("samples") else status
            if not self._upstream_ok(url, time.time()) or not self._serve_probe_ok(url, time.time()):
                row["circuit"] = "open"
            members = self.state.get(h["name"], {}).get("members")
            if isinstance(members, list):
                # These are the same state-frame nodes exposed as controller members
                # by /gpu/devices. Never treat their combined VRAM as one GPU.
                # One rule for both schedulers: fleet_admission.controller_members checks
                # online, approval, yield, lease, Ollama, inventory routing (verified /
                # stale_grace / honest legacy controller list) and free VRAM per PC.
                from fleet_admission import REQUEST_CTX, controller_members, knobs as _fa_knobs
                size = self.model_sizes.get(model) or self.model_sizes.get(f"{model}:latest")
                slots, eligible, _skipped = controller_members(members, model, size, _fa_knobs(getattr(self, "placement", None)),
                                                               aggregate=h.get("models"), ctx=REQUEST_CTX.get())
                row.update(controller=True, cafe=True, slots=slots, has_model=bool(eligible))
                # Bottom band while any PC can take it (FLEET_SITE_RANK, fleet_admission.site_rank).
                from fleet_admission import site_rank
                row["power_rank"] = site_rank(eligible, _fa_knobs(getattr(self, "placement", None)))
                # Unavailable members must not make the whole controller hot.
                row["temp"] = max((g["temp"] for g in eligible if g.get("temp") is not None), default=None)
            else:
                row["power_rank"] = cfg.get("power_rank", power_rank(row))
            if self.site_refused(url, model):
                row.update(has_model=False, site_refused=True)
            row["cafe"] = row.get("cafe", cfg.get("cafe", False))
            row["model_loaded"] = model_key(model) in loaded
            rows.append(row)
        return rows

    def pick_host(self, exclude_self: bool = False, model: Optional[str] = None,
                  expect_tokens: float = 250.0,
                  exclude_urls: Optional[set] = None, *, tier=None, hint=None, pin=None, cfg=None, preview=False) -> Optional[str]:
        """Return the front URL of the host that should take the next job.

        Smart selection (user directive: never jump to the strongest GPU by
        default): for each candidate estimate the seconds to finish a typical
        request and pick the MINIMUM:

            est = link_overhead          (measured mean first-byte latency,
                                         trailing ~1 h window)
                + load_penalty           (model not resident → cold load cost,
                                         ~1.5 GB/s NVMe offload estimate; only
                                         when the model's size is known)
                + queue_penalty          (already-busy hosts: ~25 s penalty per
                                         queued/serving request)
                + gen_time               (expect_tokens / est_tok_s; est_tok_s =
                                         measured history speed if ≥3 samples,
                                         else capability-based: 55 tok/s on a
                                         power-1.0 GPU × power × thermal/util
                                         headroom — so a weak card that fits
                                         the model comfortably beats a busy
                                         strong one)

        The model must fit: a host whose best GPU has less free VRAM than the
        model size (when known) is not selectable for it. Hosts with a fresh
        failing serving-port probe are never candidates.

        Weaker-GPU preference (user directive: don't let the strongest GPU do
        everything): hosts finishing within FIT_TOLERANCE (env
        FLEET_FIT_TOLERANCE, default 1.8x) of the best estimate all count as
        "can do the job fine"; among those the weakest wins (largest gen_time
        = least powerful card), tie-broken by lower GPU utilization, then
        faster est. Anti-flap: the previous pick is kept while it remains
        equally-weak (its gen_time within 15% of the chosen one).
        """
        if os.environ.get("DEVICE_SELECT") == "weakest_capable":
            from device_select import select_device
            with self._device_select_lock:
                if not preview:
                    self._device_request_index += 1
                size = self.model_sizes.get(model) or self.model_sizes.get(f"{model}:latest")
                devices = [dict(d, yielded=_yield_blocks(d) or (exclude_self and d.get('is_self')),
                                excluded=d['url'] in (exclude_urls or set()) or bool(d.get('site_refused')))
                           for d in self.device_candidates(model)]
                try:
                    env_cfg = json.loads(os.environ.get("DEVICE_SELECT_CONFIG", "{}"))
                    if not isinstance(env_cfg, dict):
                        env_cfg = {}
                except ValueError:
                    env_cfg = {}
                chosen, note, scores = select_device(
                    devices, model, size, tier, hint, pin,
                    {"reserve_slots_self": int(os.environ.get("RESERVE_SLOTS_SELF", "1")),
                     **env_cfg, **(cfg or {}), "request_index": self._device_request_index},
                    cursors=dict(self._device_cursors) if preview else self._device_cursors)
                if not preview:
                    self._last_note, self._device_scores = note, scores
                    self._device_cap = next((r["slots"] for r in scores
                                             if chosen and r["name"] == chosen["name"]), 0)
                if chosen and not preview:
                    name = chosen["name"]
                    self.selection_counts[name] = self.selection_counts.get(name, 0) + 1
                return chosen["url"] if chosen else None
        self._reap_inflight()
        # fleet_hosts.json escape hatch: entry with "route": false never takes
        # LLM traffic (keeps GPU-reporter/link roles). Lives in the hosts file
        # so both the hub front and every peer front enforce it with one edit.
        no_route = {h.get("name") for h in self.hosts.load() if h.get("route") is False}
        candidates = [h for h in self.snapshot()
                      if h["online"] and (is_llama_server(h) or (h["score"] and h["score"]["gpu_count"] > 0
                                                                   and h["score"]["capacity"] > 0))
                      and h.get("name") not in no_route
                      and not (model and not host_models.model_enabled(h.get("name"), model))  # fleet/host-models.json
                      and not (exclude_self and h.get("is_self"))
                      and not h.get("leased")
                      and not _yield_blocks(h)]  # a human is using this host's GPU: stay off it (unless this request is exempt for it)
        if not model:
            candidates = [h for h in candidates if not is_llama_server(h)]   # only ever chosen for a model it lists
        if exclude_urls:
            # failover retry: never hand the job back to a host that just failed it
            candidates = [h for h in candidates if (h.get("url") or "").rstrip("/") not in exclude_urls]
        if not candidates:
            return None

        # Model-aware candidate pruning: a host that declares its models (push
        # hosts) and doesn't have this one cannot serve it. Hosts without a
        # declared list (poll hosts) are assumed pull-capable / resident.
        size_gb = self.model_sizes.get(model) if model else None
        if model and not size_gb and ":" not in model:
            size_gb = self.model_sizes.get(model + ":latest")
        # Placement by weight size (fleet_hosts.json "max_model_gb"): a host that
        # cannot hold the model fully in VRAM (e.g. the 16 GB laptop GPU and a 19 GB
        # glm) is not a candidate while any host that can is available. Soft rule:
        # if nobody that fits is left, the original list stays (degraded > 503).
        if model and size_gb:
            def _cap(h):
                try:
                    return float(self.host_cfg(h.get("url")).get("max_model_gb") or 0)
                except (TypeError, ValueError):
                    return 0.0
            fits = [h for h in candidates if not _cap(h) or size_gb <= _cap(h)]
            if fits and len(fits) < len(candidates):
                self._last_note = f"placement: {model} ({size_gb:.1f} GB) kept off hosts with a smaller max_model_gb"
                candidates = fits
        if model:
            kept = []
            for h in candidates:
                # Only a verified, recent list counts as "declared"; a stale or
                # unverified one is treated like no list (never routed on).
                mlist = usable_models(h, time.time()) or []
                names = {m.get("name") if isinstance(m, dict) else m for m in mlist}
                names.discard(None)
                if is_llama_server(h):
                    # A CPU/RAM server with no GPU data: only ever a candidate for a model it lists.
                    if model in names or f"{model}:latest" in names:
                        kept.append(h)
                    continue
                # declared-but-lacking -> reject; undeclared/empty -> keep as
                # assumed pull-capable. Tolerate ollama's ":latest" suffix.
                if names and model not in names and f"{model}:latest" not in names:
                    continue
                # A push-mode host that has not declared ANY model list (agent just
                # restarted / front just rebooted) must not take model-specific
                # traffic: it 404s instantly. Pull hosts without a list stay eligible.
                if not names and h.get("mode") == "push":
                    continue
                kept.append(h)
            if any(not is_llama_server(h) for h in kept):
                kept = [h for h in kept if not is_llama_server(h)]   # slow CPU server: after every GPU host with the model
            if kept:
                candidates = kept
            else:
                # Nobody declares the model: only fall back to hosts with NO
                # declared list (assumed pull-capable). Never route to a push
                # host that explicitly lacks the model — that 404s instantly.
                candidates = [h for h in candidates if not usable_models(h, time.time()) and not is_llama_server(h)]
                print(f"[pick_host] {model!r} nobody-declared fallback -> {[h['name'] for h in candidates]}", flush=True)
            if not candidates:
                print(f"[pick_host] {model!r} raw={[h['name'] for h in candidates]} -> None", flush=True)
                return None  # caller fails soft to local

        # Serving-port viability: a host whose samples arrive via push but
        # whose serving port just failed a TCP probe cannot take requests.
        now_t = time.time()
        kept = [h for h in candidates if h.get("is_self") or self._serve_probe_ok(h["url"], now_t)]
        if len(kept) < len(candidates):
            ok_urls = {h["url"] for h in kept}
            print(f"[pick_host] dropped unreachable-serving candidates: "
                  f"{[h['name'] for h in candidates if h['url'] not in ok_urls]}", flush=True)
        if not kept:
            print(f"[pick_host] serving probes all failing, data fresh "
                  f"{[h['name'] for h in candidates]} -> None", flush=True)
            return None  # caller fails soft to local
        candidates = kept

        # Upstream cooldown: a host that just 500'd / timed out gets a short
        # penalty — skip it while fresh failures are cooling down.
        cool = [h for h in candidates if h.get("is_self") or self._upstream_ok(h["url"], now_t)]
        if len(cool) < len(candidates):
            bad = [h["name"] for h in candidates if h["url"] not in {c["url"] for c in cool}]
            print(f"[pick_host] cooling down failed hosts {bad} "
                  f"({self.FAIL_COOLDOWN_S:g}s)", flush=True)
            candidates = cool
        if not candidates:
            self._last_note = "all remote candidates cooling down after failures"
            print(f"[pick_host] {self._last_note} -> None (fail soft to local)", flush=True)
            return None

        counts = self.inflight_counts()

        # "secondary": true hosts (shared / not always on, e.g. sonic) only take
        # overflow: used when no primary candidate has a free slot (or none is up).
        def _slots(h):
            try:
                return int(self.host_cfg(h.get("url")).get("slots") or 2)
            except (TypeError, ValueError):
                return 2
        prim = [h for h in candidates if not self.host_cfg(h.get("url")).get("secondary")]
        if prim and len(prim) < len(candidates):
            if any(counts.get(h["url"], 0) < _slots(h) for h in prim):
                candidates = prim

        def est_secs(h: dict) -> "tuple[float, float]":
            # Generation speed: trust history when measurable (≥3 samples).
            hist = self.hist_tok_s(h["url"])
            if hist and len(self.perf.get(h["url"], {}).get("tok_s", [])) >= 3:
                tok = hist
            else:
                # Capability estimate from its best (highest-power) GPU.
                tok = 0.0
                for g in h.get("gpus", []):
                    pw = _gpu_power(g.get("name", ""), g.get("memory_total_mb", 8000) or 8000)
                    if pw is None:
                        continue
                    util = g.get("utilization_pct", g.get("util", 0)) or 0
                    temps = _temp_factor(g.get("temperature_c", g.get("temp_c", 60)) or 60)
                    load_head = 1.0 - min(0.85, util / 100.0 * 0.85)
                    tok = max(tok, 55.0 * pw * temps * load_head)
                tok = min(max(tok, 3.0), 400.0)
                if tok < 1:
                    tok = 30.0
            gen = expect_tokens / max(1.0, tok)
            # Capability gen for the weak-first preference: derived from the GPU
            # power table (NOT measured speed). History-measured tok/s would
            # invert it whenever a weak host happens to be faster for the same
            # model (e.g. hot 3b on 2×3090 Ti at 238 tok/s vs idle 4090), and
            # the pick would flip back to the strong GPU mid-wave. Capability
            # stays stable, so small jobs stay on the weak host while it's fit.
            # Capability gen for the weak-first preference is taken from the
            # host's STRONGEST single GPU (max, not sum): a job lands on one
            # card, so summing a 2×3090 host made it look stronger than the
            # 4090's 82.5 and the "prefer the weaker host" rule then chose the
            # 4090 for every small job (verified live: 8/8 qwen2.5:3b burst
            # stack on raider while both 3090s sat idle).
            cap = 0.0
            for g in h.get("gpus", []):
                pw = _gpu_power(g.get("name", ""), g.get("memory_total_mb", 8000) or 8000)
                if pw is not None:
                    cap = max(cap, 55.0 * pw)
            gen_c = expect_tokens / max(3.0, cap) if cap else gen
            # Utilization brake: a host actively generating is slower than its
            # idle numbers imply. (Schema note: realtime samples carry
            # "utilization_pct"; older snapshots may still say "util".)
            util = max((g.get("utilization_pct", g.get("util", 0)) or 0)
                       for g in h.get("gpus", [])) if h.get("gpus") else 0
            gen *= 1.0 + min(1.2, util / 100.0)
            # VRAM fit: when the size is known, require headroom for KV cache,
            # context and CUDA workspace (~VRAM_HEADROOM × file size, default
            # 2x). A model file that nominally "fits" in 2.5 GB free still
            # slow-loads when a big resident model ate the GPU — treat that as
            # a CPU/RAM-hybrid-bound host.
            if size_gb and h.get("gpus"):
                free_best = max((g.get("memory_total_mb", 0) - g.get("memory_used_mb", 0)) / 1024.0
                                for g in h["gpus"])
                need_gb = size_gb * self.VRAM_HEADROOM
                if free_best < need_gb:
                    # Weight must live mostly in system RAM: measured CPU-offload
                    # throughput is ~10-30x slower than a resident fit, so only
                    # ever prefer this over a host whose queue has stacked up.
                    gen *= 10.0
            # Queue cost scales with THIS host's throughput: a fast host burns
            # queued small jobs in well under a second each, so the old flat
            # 25 s/queued inflated every burst onto whichever host looked
            # least-loaded. Cap at 25 s = the old per-job worst case.
            queue_cost = min(25.0, gen)
            est = (self.link_s(h["url"]) or 0.0) + queue_cost * counts.get(h["url"], 0)
            # Cold-load penalty: only if we know the size AND the host declares
            # a models list that lacks the model. DeclaredResidents skip it.
            mlist = usable_models(h)
            if size_gb and mlist is not None and model not in mlist:
                est += size_gb * 2.0  # ~1.5 GB/s load → ~2 s per GB
            return est + gen, gen_c

        parts = {h["url"]: est_secs(h) for h in candidates}
        if model and self.model_factor is not None:
            # per-(model, host) success history: a host that keeps failing this model looks slower
            for _u, (_e, _g) in list(parts.items()):
                try:
                    parts[_u] = (_e * float(self.model_factor(model, _u)), _g)
                except Exception:
                    pass
        est_best = min(p[0] for p in parts.values())
        tol = self.FIT_TOLERANCE
        # Quick-window: tiny jobs on the strongest GPU count as "quick" even
        # when the weak GPU would take several times longer — spread them.
        if est_best <= self.QUICK_WINDOW_S:
            tol = max(tol, self.QUICK_WINDOW_S / max(est_best, 0.1))
        eligible = [h for h in candidates if parts[h["url"]][0] <= est_best * tol]

        def util_of(h: dict) -> float:
            return max((g.get("utilization_pct", g.get("util", 0)) or 0)
                       for g in h.get("gpus", [])) if h.get("gpus") else 0.0

        # Weakest-but-fine preference (user directive: the strongest GPU stops
        # taking everything): among hosts that finish within tol of the best,
        # route to the least powerful one — largest gen_time. Lower
        # utilization, then faster est, break ties.
        pick = min(eligible or candidates,
                   key=lambda h: (-parts[h["url"]][1], util_of(h), parts[h["url"]][0]))
        note = (f"weak-fit: {pick.get('name')} est={parts[pick['url']][0]:.1f}s "
                f"gen={parts[pick['url']][1]:.1f}s best={est_best:.1f}s tol={tol:g} "
                f"eligible={[h.get('name') for h in eligible]}"
                + (" · quick-window" if est_best <= self.QUICK_WINDOW_S else ""))
        self._last_pick = pick["url"]
        self._last_note = note
        return pick["url"]


# The dashboard page lives in dashboard_page.py (served at /gpu and /gpu/dashboard);
# re-exported here so existing imports keep working.
from dashboard_page import DASHBOARD_HTML  # noqa: E402,F401
