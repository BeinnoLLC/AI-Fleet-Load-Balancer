"""ollama_front.py — put OpenJev "System One" BEHIND the Ollama endpoint.

Agents face ONE endpoint (this server, :11434) exactly as they do today. Real
Ollama runs just behind it on :11435. This front:

  * injects an `openjev:latest` tag into GET /api/tags  -> shows in `ollama list`
    and in GET /v1/models, side by side with every real model;
  * when a request selects that tag, answers it with the OpenJev decision engine
    (the same engine as ollama_jev.py, backed by JEV_OLLAMA_MODEL via Ollama);
  * passes EVERY other request straight through to real Ollama, streaming and
    all, so nothing else changes for existing clients.

So an agent keeps using http://<host>:11434 and simply adds one more model id:

      openjev:latest          (aliases: openjev, jev:latest, systemone:latest)

OpenJev-native callers can also POST the full {state, questions} body to
/v1/systemone through this same port.
"""
from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import time

import asyncio
import functools
import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse, HTMLResponse, FileResponse, Response
from starlette.background import BackgroundTask
from pathlib import Path

from gpu_monitor import FleetMonitor, read_local_gpus, DASHBOARD_HTML, inventory_report, reported_num_parallel
from dashboard_page import PAGE_BUILD
import gpu_monitor
import device_select
import cf_keepalive
import client_errors
import fleet_admission
import fleet_pins
import fleet_lb
import host_models
import fleet_vramfit as vramfit

# Ollama real server (the thing we front). The front owns :11434.
UPSTREAM = os.environ.get("OLLAMA_UPSTREAM", "http://127.0.0.1:11435").rstrip("/")
# --- GPU-aware fleet routing -------------------------------------------- #
# Plain (non-strata/non-jev) chat/generate/embeddings calls are routed to
# whichever host in fleet_hosts.json currently has the most GPU headroom.
# Add a new machine to that JSON file — no code or env change needed, no
# restart required; it's picked up within one poll cycle. Agents always
# talk to *this* front; they never need to know other hosts exist.
ENABLE_GPU_ROUTE = os.environ.get("ENABLE_GPU_ROUTE", "0") == "1"
FLEET_HOSTS_FILE = os.environ.get(
    "FLEET_HOSTS_FILE",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "fleet_hosts.json"),
)
FLEET_SELF_NAME = os.environ.get("FLEET_SELF_NAME") or None
GPU_POLL_INTERVAL = float(os.environ.get("GPU_POLL_INTERVAL", "5"))
GPU_STALE_AFTER = float(os.environ.get("GPU_STALE_AFTER", "30"))

# --- Dynamic num_ctx floor ------------------------------------------------ #
# Clients that never ask for context get models loaded at their Modelfile
# default window (often 32k or less), which silently truncates history and
# breaks tool use. Every chat/generate routed through this front is therefore
# pinned to at least NUM_CTX_MIN unless the caller set num_ctx itself, and the
# window is dynamically fitted to what the chosen host can actually hold
# (KV-cache geometry from /api/show + weight size from /api/tags).
NUM_CTX_MIN = max(8192, int(os.environ.get("FLEET_MIN_NUM_CTX", "65536")))
NUM_CTX_FLOOR = 4096
# Upper bound on the pinned window. Every distinct window is a distinct runner (and
# variant): clients asking 32k/64k/128k/256k for the same model made Ollama load the
# model again at each size (glm at 128k = 61 GB, mostly CPU). A fleet-wide cap keeps
# one resident runner per model. 0/unset = no cap.
NUM_CTX_MAX = int(os.environ.get("FLEET_MAX_NUM_CTX", "0") or 0)
# the model id the fleet advertises for the decision engine
JEV_TAG = os.environ.get("JEV_OLLAMA_TAG", "openjev:latest")
# every name an agent may use for the engine (all served by JEV_OLLAMA_MODEL)
JEV_ALIASES = {
    JEV_TAG,
    "openjev",
    "openjev:latest",
    "jev:latest",
    "systemone:latest",
    "systemone",
}
JEV_MODEL = os.environ.get("JEV_OLLAMA_MODEL", "qwen2.5:7b")
# Strata big-model server (OpenAI-compatible on :8090). The front advertises
# it as `strata:latest` so agents call it like any Ollama model.
def _strata_upstream_default():
    # 1) env var, 2) override file (works under systemd units that cannot read ~/.env), 3) local default
    import os as _os
    try:
        with open(_os.path.expanduser("~/workspace/openjev-ollama/strata_upstream.txt")) as _f:
            _u = _f.read().strip()
            if _u:
                return _u.rstrip("/")
    except OSError:
        pass
    return "http://127.0.0.1:8090"

STRATA_UPSTREAM = os.environ.get("STRATA_UPSTREAM", _strata_upstream_default()).rstrip("/")
STRATA_MODEL = os.environ.get("STRATA_MODEL", "qwen3.8-flash-next")
STRATA_TAG = os.environ.get("STRATA_OLLAMA_TAG", "strata:latest")
STRATA_ALIASES = {STRATA_TAG, "strata", "strata:latest"}
# question set used when an agent calls the engine *as a chat model* (no explicit
# questions). JSON object of OpenJev Questions; override via env.
DEFAULT_QUESTIONS = {
    "verdict": {
        "type": "noul",
        "instructions": "Decide whether the content satisfies the request or is true.",
        "criteria": {"true": "it does", "false": "it does not"},
    }
}

HOP = {"host", "content-length", "connection", "keep-alive", "transfer-encoding",
       "upgrade", "proxy-authenticate", "proxy-authorization", "te", "trailer"}

# A peer's 429/503 body is read this far to tell a controller's capacity refusal from a real failure.
PEER_ERROR_DRAIN_CAP = 65536


async def _buffer_peer_error(resp: httpx.Response, cap: int | None = None) -> tuple[httpx.Response, bytes]:
    """Read a peer's error body (at most `cap` bytes, decoded) and rebuild a self-consistent response.

    The upstream response is always closed. The rebuilt one carries the same status, request and
    headers except content-length / transfer-encoding / content-encoding, which describe the original
    wire body and no longer hold for the decoded, possibly capped bytes; httpx derives a correct
    content-length from them.
    """
    cap = PEER_ERROR_DRAIN_CAP if cap is None else cap
    raw = b""
    try:
        async for chunk in resp.aiter_bytes():
            raw += chunk
            if len(raw) >= cap:
                raw = raw[:cap]
                break
    finally:
        await resp.aclose()
    headers = httpx.Headers(resp.headers)
    for name in ("content-length", "transfer-encoding", "content-encoding"):
        headers.pop(name, None)
    return httpx.Response(resp.status_code, headers=headers, content=raw, request=resp.request), raw


async def _single_chunk(data: bytes):
    if data:
        yield data


# --- /api/tags snapshot ---------------------------------------------------- #
# Real Ollama re-parses GGUF metadata for every model on this endpoint; on a
# FUSE-backed model store that takes tens of seconds and health pollers can
# pile hundreds of concurrent requests onto the daemon.  Serve a short-lived
# last-known-good snapshot and bound each upstream attempt instead.
_TAGS_CACHE = {"models": [], "ts": 0.0}
_TAGS_TTL = max(1.0, float(os.environ.get("OLLAMA_TAGS_CACHE_TTL", "10")))
_TAGS_TIMEOUT = max(1.0, float(os.environ.get("OLLAMA_TAGS_TIMEOUT", "6")))
_TAGS_SEED_TIMEOUT = max(_TAGS_TIMEOUT, float(os.environ.get("OLLAMA_TAGS_SEED_TIMEOUT", "180")))
_TAGS_LOCK = asyncio.Lock()
_TAGS_SEED_FILE = Path(__file__).resolve().parent / "ollama_tags_cache.json"
try:
    if _TAGS_SEED_FILE.exists():
        _seed_models = (json.loads(_TAGS_SEED_FILE.read_text()).get("models") or [])
        if _seed_models:
            _TAGS_CACHE["models"] = _seed_models
            _TAGS_CACHE["ts"] = time.monotonic()  # serve seed before first refresh
except Exception:
    pass


def _load_questions() -> dict:
    raw = os.environ.get("JEV_DEFAULT_QUESTIONS")
    if raw:
        try:
            return json.loads(raw)
        except Exception:
            pass
    return DEFAULT_QUESTIONS


def _is_strata_model(name: str | None) -> bool:
    return bool(name) and name.strip().lower() in {a.lower() for a in STRATA_ALIASES}

def _is_jev_model(name: str | None) -> bool:
    return bool(name) and name.strip().lower() in {a.lower() for a in JEV_ALIASES}


def _last_user_text(payload: dict) -> str:
    """State = the last user message (chat) or the prompt (generate)."""
    msgs = payload.get("messages")
    if isinstance(msgs, list):
        for m in reversed(msgs):
            if isinstance(m, dict) and m.get("role") in (None, "user"):
                c = m.get("content")
                if isinstance(c, str):
                    return c
                if isinstance(c, list):
                    return " ".join(
                        p.get("text", "") for p in c if isinstance(p, dict)
                    ).strip()
    for key in ("prompt", "input", "state"):
        v = payload.get(key)
        if isinstance(v, str):
            return v
    return ""


# --- GPU lease ------------------------------------------------------------ #
# A local GPU job (Hermes video bots -> ComfyUI) leases this host's GPU. The lease is
# STRICT (user, 2026-11-01): while it is live, plain LLM traffic goes to peer hosts,
# never to this host's Ollama; with no peer to take it the request gets a 503 so the
# caller falls back to its next provider, and a peer's forwarded request is refused
# rather than bounced back. Every take/renewal unloads local models again, so a
# request that slipped in before the lease cannot keep its model in VRAM.
COMFY_LOCAL = os.environ.get("COMFYUI_LOCAL_URL", "http://127.0.0.1:8188").rstrip("/")
GPU_LEASE_FILE = Path(os.environ.get("GPU_LEASE_FILE", str(Path.home() / ".cache/openjev/gpu-lease.json")))
GPU_LEASE_MAX_S = 3600


def _read_lease() -> dict | None:
    try:
        lease = json.loads(GPU_LEASE_FILE.read_text())
    except (OSError, ValueError):
        return None
    return lease if float(lease.get("until", 0)) > time.time() else None


def _is_loopback(request: Request) -> bool:
    host = request.client.host if request.client else ""
    return host in {"127.0.0.1", "::1", "localhost"} or host == os.environ.get("FLEET_SELF_IP", "192.168.1.11")


def _queue_key(target, hosts):
    """The scheduler counts front URLs, including when this front uses raw local Ollama."""
    if target == UPSTREAM:
        return next((h["url"] for h in hosts if h.get("is_self")), target)
    return target


_PROXY_CAP: list[int] = []
import contextvars
_EXCLUDE_URLS: "contextvars.ContextVar[frozenset]" = contextvars.ContextVar("fleet_exclude_urls", default=frozenset())
HOP_HEADER = "x-fleet-hop"
YIELD_EXEMPT_HEADER = "x-fleet-yield-exempt"   # "1" on a hop forwarded for a Zed request; honoured only with HOP_HEADER


def _proxy_cap() -> int:
    """How many proxied inferences this host may run at once.

    JEV_PROXY_CONCURRENCY overrides (0 disables admission control). The default
    follows the VRAM actually present, so a 16 GB laptop GPU stops accepting
    four 30B requests at once while a 2x24 GB box still keeps four slots.
    """
    if _PROXY_CAP:
        return _PROXY_CAP[0]
    cap = -1
    raw = (os.environ.get("JEV_PROXY_CONCURRENCY") or "").strip()
    if raw:
        try:
            cap = max(0, int(raw))
        except ValueError:
            cap = -1
    if cap < 0:
        total_mb = 0
        try:
            import subprocess
            out = subprocess.run(["nvidia-smi", "--query-gpu=memory.total",
                                  "--format=csv,noheader,nounits"],
                                 capture_output=True, text=True, timeout=5).stdout
            total_mb = sum(int(x) for x in out.split() if x.strip().isdigit())
        except Exception:
            total_mb = 0
        cap = 4 if total_mb >= 40000 else 3 if total_mb >= 20000 else 2
    _PROXY_CAP.append(cap)
    return cap


def _dynamic_gpu_capacity(entry: dict) -> int:
    """Safe parallel ceiling from live GPU headroom, pressure and health.

    This is a ceiling, not a promise: model fit and heavy-model admission are
    applied per request later. A daemon-reported OLLAMA_NUM_PARALLEL always
    caps the result because the fleet must not queue work Ollama itself will
    serialise.
    """
    if not isinstance(entry, dict):
        return 0
    if entry.get("reachable") is False or entry.get("leased"):
        return 0
    circuit = str(entry.get("circuit") or "").lower()
    if circuit and circuit != "closed":
        return 0
    gpus = [g for g in (entry.get("gpus") or []) if isinstance(g, dict)]
    if not gpus:
        return 0
    loaded = entry.get("loaded_models") or entry.get("loaded") or []
    slots = 0
    for g in gpus:
        total = g.get("memory_total_mb", g.get("vram_total_mb"))
        used = g.get("memory_used_mb", g.get("vram_used_mb"))
        temp = g.get("temperature_c")
        util = g.get("utilization_pct")
        if not isinstance(total, (int, float)) or isinstance(total, bool) or total <= 0:
            continue
        if isinstance(temp, (int, float)) and not isinstance(temp, bool) and temp >= 83:
            continue
        free = total - used if isinstance(used, (int, float)) and not isinstance(used, bool) else total
        pressure = util if isinstance(util, (int, float)) and not isinstance(util, bool) else 0
        # One live request per pressured GPU; expand only when the card has room
        # and is not already saturated. A resident model still gets one slot even
        # when its weights make the reported free memory look small.
        per_gpu = 1 if loaded or free >= 1024 or pressure < 85 else 0
        if per_gpu and pressure <= 60 and free >= 4096:
            per_gpu = 2
        if per_gpu and pressure <= 35 and free >= 10240:
            per_gpu = 3
        if per_gpu and isinstance(temp, (int, float)) and temp > 75:
            per_gpu = max(1, per_gpu - 1)
        slots += per_gpu
    reported = entry.get("num_parallel")
    if isinstance(reported, int) and not isinstance(reported, bool) and reported > 0:
        slots = min(slots, reported)
    return max(0, slots)


def _target_cap_info(gpu, queue_target) -> tuple:
    """(slots, source) for one upstream.

    Explicit ``capacity_mode=fixed`` keeps an operator's fleet_hosts slot value.
    Otherwise live GPU health/headroom wins; a daemon-reported
    OLLAMA_NUM_PARALLEL caps that value. Hosts with no live GPU detail retain the
    legacy slots -> reported -> conservative-default order.
    """
    url = str(queue_target or "").rstrip("/")
    cfg = {}
    try:
        cfg = gpu.host_cfg(queue_target) or {}
    except Exception:
        pass
    try:
        fixed = int(cfg.get("slots") or 0)
    except (TypeError, ValueError):
        fixed = 0
    mode = str(cfg.get("capacity_mode") or "").lower()
    if fixed > 0 and mode != "auto":
        return fixed, "fleet_hosts fixed slots" if mode == "fixed" else "fleet_hosts slots"
    is_self = url == str(UPSTREAM).rstrip("/")
    known = False
    entry = None
    try:
        for candidate in list((getattr(gpu, "state", None) or {}).values()):
            if (candidate.get("url") or "").rstrip("/") == url:
                known, entry = True, candidate
                is_self = is_self or bool(candidate.get("is_self"))
                break
    except Exception:
        pass
    if entry is not None and mode == "auto" and os.environ.get("FLEET_DYNAMIC_CONCURRENCY", "1") != "0":
        dynamic = _dynamic_gpu_capacity(entry)
        measurable_gpus = any(
            isinstance(g.get("memory_total_mb", g.get("vram_total_mb")), (int, float))
            and not isinstance(g.get("memory_total_mb", g.get("vram_total_mb")), bool)
            and g.get("memory_total_mb", g.get("vram_total_mb")) > 0
            for g in entry.get("gpus") or [] if isinstance(g, dict)
        )
        if dynamic > 0 or measurable_gpus:
            return dynamic, "dynamic GPU capacity"
    # Preserve the legacy slots -> reported order for hosts whose live frame has
    # no per-GPU detail. Dynamic capacity takes over as soon as telemetry arrives.
    if fixed > 0:
        return fixed, "fleet_hosts slots"
    reported = (entry or {}).get("num_parallel")
    if isinstance(reported, int) and not isinstance(reported, bool) and reported > 0:
        return reported, "reported OLLAMA_NUM_PARALLEL"
    if known and not is_self:
        try:
            v = int(os.environ.get("FLEET_REMOTE_DEFAULT_SLOTS", "1"))
        except ValueError:
            v = 1
        return max(1, v), "remote default (FLEET_REMOTE_DEFAULT_SLOTS)"
    return _proxy_cap(), "front default"


def _target_cap(gpu, queue_target) -> int:
    """Admission slots for one upstream (see _target_cap_info for the order of sources)."""
    return _target_cap_info(gpu, queue_target)[0]


def _proxy_queue_wait(request: Request | None = None) -> float:
    """Seconds a request may wait for a free slot before being shed (0 = no wait).

    Honors an optional per-request header X-Client-Max-Wait (seconds).
    Semantics: effective wait = min(header value, JEV_QUEUE_MAX_WAIT).
    If header is absent, invalid, or negative, falls back to JEV_QUEUE_MAX_WAIT.
    """
    server_max = 20.0
    try:
        server_max = max(0.0, float(os.environ.get("JEV_QUEUE_MAX_WAIT", "20")))
    except ValueError:
        server_max = 20.0
    interactive = request is not None and fleet_lb.is_interactive(request.headers)
    if interactive:
        # A person in an editor/IDE (fleet_lb.is_interactive) waits up to FLEET_INTERACTIVE_MAX_WAIT
        # (default 180 s) for a busy GPU instead of a fast shed; keepalives cover the silence.
        server_max = max(server_max, _interactive_max_wait())

    if request is not None:
        header_val = request.headers.get("X-Client-Max-Wait")
        if header_val is not None:
            try:
                client_val = float(header_val)
                return min(max(0.0, client_val), server_max)
            except ValueError:
                pass
        # OpenAI-compatible /v1 callers (Hermes) have their own fallback chains: shed
        # them fast so they fail over instead of sitting in our queue (2026-12-11).
        try:
            path = request.url.path
        except Exception:
            path = ""
        if path.startswith("/v1/") and not interactive:
            try:
                v1_wait = max(0.0, float(os.environ.get("JEV_V1_MAX_WAIT", "20")))
            except ValueError:
                v1_wait = 20.0
            return min(v1_wait, server_max)
    return server_max


def _interactive_max_wait() -> float:
    try:
        return max(0.0, float(os.environ.get("FLEET_INTERACTIVE_MAX_WAIT", "180")))
    except ValueError:
        return 180.0


def _site_requeue_max() -> int:
    """How often one request may go back into the queue after a site's "all PCs busy" answer (FLEET_SITE_REQUEUE_MAX)."""
    try:
        return max(0, int(os.environ.get("FLEET_SITE_REQUEUE_MAX", "20")))
    except ValueError:
        return 20


def _proxy_busy_retry_after() -> int:
    """Retry-After seconds advertised when the proxy sheds due to full capacity."""
    try:
        val = int(os.environ.get("JEV_BUSY_RETRY_AFTER", str(int(_proxy_queue_wait()))))
        return max(1, val)
    except ValueError:
        return 20


def _proxy_lease_retry_after() -> int:
    """Retry-After seconds advertised when the GPU is reserved for a render lease."""
    try:
        val = int(os.environ.get("JEV_LEASE_RETRY_AFTER", "60"))
        return max(1, val)
    except ValueError:
        return 60


def _proxy_read_timeout() -> float:
    """Max seconds to wait for the next byte from an inference upstream.

    The shared httpx client has a 600 s timeout; a wedged daemon must not hold
    an admission slot for ten minutes. Applied to the proxied send() and to
    each upstream read below. Render relay keeps the client's long timeout.
    """
    try:
        return max(1.0, float(os.environ.get("JEV_PROXY_READ_TIMEOUT", "120")))
    except ValueError:
        return 120.0


def _stream_idle_timeout() -> float:
    """Max seconds between two chunks once the upstream has started streaming."""
    return max(1.0, fleet_lb.setting("JEV_STREAM_IDLE_TIMEOUT"))


def _peer_nocontent_max_s() -> float:
    """FLEET_PEER_NOCONTENT_MAX_S (default 900, 0 = off): seconds a peer front may answer a hub-forwarded request
    with nothing but keepalive bytes (cf_keepalive no-ops) before the hub abandons it, frees the slot and
    counts a failure for that host/model. Keepalives prove the peer front is up, not that its backend works."""
    try:
        return max(0.0, float(os.environ.get("FLEET_PEER_NOCONTENT_MAX_S", "900")))
    except ValueError:
        return 900.0


def _request_max_s() -> float:
    """End-to-end budget of one inference request (queue wait + cold load + generation).

    FLEET_REQUEST_MAX_S, default 3600 (the user's 1 hour, 2026-12-14). Inference reads wait for the
    remaining budget instead of JEV_PROXY_READ_TIMEOUT / JEV_STREAM_IDLE_TIMEOUT, so a long
    non-streaming generation or a long silent pause mid-stream is not cut; those two limits still
    apply to every other proxied call (pull, show, create...).
    """
    try:
        return max(1.0, float(os.environ.get("FLEET_REQUEST_MAX_S", "3600")))
    except ValueError:
        return 3600.0


async def _poll_client_disconnect(request: Request) -> None:
    """Complete only when the client has gone away.

    Racing this against the upstream read is what releases the slot when a
    client aborts before the front has written a byte (Starlette then never
    sees a send failure, so the async generator is never closed on its own).
    """
    while True:
        try:
            if await request.is_disconnected():
                return
        except Exception:
            pass  # a broken receive channel must not stop us polling
        await asyncio.sleep(0.25)


def _warm_host(model, hosts, counts, affinity, now):
    """Reuse a recently successful model on an idle healthy host before cold-loading elsewhere.

    This short hint is never a pin: stale/offline, hot, or busy hosts fall back
    to the existing fleet scheduler. Selection of physical hosts stays here.
    """
    hit = affinity.get(model) if model else None
    if not hit:
        return None
    if now - hit["at"] > 60:
        affinity.pop(model, None)
        return None
    host = next((h for h in hosts if h.get("url") == hit["url"]), None)
    if (not host or not host.get("online") or host.get("leased") or fleet_admission.host_yield_blocks(host)
            or not host_models.model_enabled(host.get("name"), model)):   # host-models.json may have disabled it since
        affinity.pop(model, None)
        return None
    # Never let the warm hint pin the strong self-host: once the local GPU
    # served this model it would keep re-pinning itself for as long as traffic
    # continues (each success refreshes the timestamp), defeating the
    # weak-first directive. A peer that declares the model must get the job.
    if host.get("is_self"):
        for h in hosts:
            if (h.get("is_self") or not h.get("online") or h.get("leased") or fleet_admission.host_yield_blocks(h)
                    or not host_models.model_enabled(h.get("name"), model)):
                continue
            names = {(m.get("name") if isinstance(m, dict) else m) for m in (h.get("models") or [])}
            if model in names or f"{model}:latest" in names:
                return None
    score = host.get("score") or {}
    if score.get("gpu_count", 0) < 1 or score.get("max_temp", 0) >= 85:
        return None
    if counts.get(host["url"], 0):
        return None
    return host["url"]


def _is_site(gpu, url) -> bool:
    """True for a site controller host (reports member PCs, e.g. medianet-vm)."""
    u = str(url or "").rstrip("/")
    for h in gpu.snapshot():
        if (h.get("url") or "").rstrip("/") == u:
            return isinstance((gpu.state.get(h.get("name")) or {}).get("members"), list)
    return False


def _send_variants(path: str, body) -> dict | None:
    """The exact model names _num_ctx_variant will send, for warm checks: {"host", "site"}.

    Native routes send the caller's name unchanged. /v1 sends a pinned "<model>:latest-ctxNk"
    variant to a plain host (N from the caller's num_ctx, else FLEET_MIN_NUM_CTX; a deliberate
    window <= 4096 keeps the name) and the base model to a site controller (served natively).
    A predicted name: the dynamic VRAM fit can still pick a smaller window on the target.
    """
    if not isinstance(body, dict) or not isinstance(body.get("model"), str) or not body["model"].strip():
        return None
    model = body["model"].strip()
    if not path.startswith("/v1/"):
        return {"host": model, "site": model}
    base = re.sub(r"(?:-ctx\d+k)+$", "", model) or model
    opts = body.get("options") if isinstance(body.get("options"), dict) else {}
    hint = opts.get("num_ctx") if isinstance(opts.get("num_ctx"), int) and not isinstance(opts.get("num_ctx"), bool) else None
    if hint is not None and hint <= 4096:
        return {"host": model, "site": base}
    n = min(1 << (hint - 1).bit_length(), 262144) if hint else NUM_CTX_MIN
    if NUM_CTX_MAX and n > NUM_CTX_MAX:
        n = NUM_CTX_MAX
    return {"host": f"{base if ':' in base else base + ':latest'}-ctx{n // 1024}k", "site": base}


def _remote_keep_alive():
    """keep_alive added to requests routed to a remote host that carry none (FLEET_REMOTE_KEEP_ALIVE,
    default "30m"; empty/"off" disables). Digits mean seconds, as Ollama reads a JSON number."""
    v = os.environ.get("FLEET_REMOTE_KEEP_ALIVE", "30m").strip()
    if not v or v.lower() in ("off", "none"):
        return None
    return int(v) if re.fullmatch(r"-?\d+", v) else v


def _site_ctx(path: str, body) -> dict | None:
    """Context window for a per-PC fit on a site controller, mirroring what _num_ctx_variant sends.

    /v1 without num_ctx: adjustable, between FLEET_SITE_NUM_CTX_MIN and the normal default
    (NUM_CTX_MIN, capped by NUM_CTX_MAX); the front injects the fitted window. A caller's
    num_ctx (and the native routes, which are never injected) is fixed: native without
    num_ctx is fitted at the floor, the daemon's own default window.
    """
    if path not in ("/api/chat", "/api/generate", "/v1/chat/completions", "/v1/completions") or not isinstance(body, dict):
        return None
    lo = fleet_admission.site_num_ctx_min()
    opts = body.get("options") if isinstance(body.get("options"), dict) else {}
    raw = opts.get("num_ctx")
    raw = raw if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0 else None
    v1 = path.startswith("/v1/")
    if raw is None:
        if v1:
            want = min(NUM_CTX_MIN, NUM_CTX_MAX) if NUM_CTX_MAX else NUM_CTX_MIN
            return {"want": max(lo, want), "min": lo, "adjust": True}
        return {"want": lo, "min": lo, "adjust": False}
    if v1 and raw > 4096:
        n = min(1 << (raw - 1).bit_length(), 262144)
        if NUM_CTX_MAX and n > NUM_CTX_MAX:
            n = NUM_CTX_MAX
        return {"want": n, "min": n, "adjust": False}
    return {"want": raw, "min": raw, "adjust": False}


def _hosts_with_model(model, hosts) -> list[dict]:
    """Filter hosts that have the requested model in their index.
    
    Hosts with no model list (pull-mode) are included (assume they can pull);
    push-mode hosts that don't declare the model are excluded.
    """
    if not model:
        return hosts
    return [h for h in hosts if host_models.model_enabled(h.get("name"), model) and (not h.get("models") or any(
        m.get("name") == model for m in h.get("models", [])
    ))]


def _remember_model(affinity, model, url, now):
    if not model:
        return
    affinity[model] = {"url": url, "at": now}
    while len(affinity) > 128:
        affinity.pop(min(affinity, key=lambda k: affinity[k]["at"]))


def _native_path(native: dict) -> str:
    return "/api/generate" if "prompt" in native else "/api/chat"


def _openai_to_native_generate(payload: dict, n: int, model_override: str | None = None) -> dict | None:
    """OpenAI /v1/completions body -> native /api/generate body carrying options.num_ctx.

    Used where a fitted window must be forwarded (a site controller serves natively); only a
    plain string prompt converts, anything else keeps the OpenAI passthrough.
    """
    model, prompt = payload.get("model"), payload.get("prompt")
    if not isinstance(model, str) or not model:
        return None
    if isinstance(prompt, list) and len(prompt) == 1 and isinstance(prompt[0], str):
        prompt = prompt[0]
    if not isinstance(prompt, str) or payload.get("n") not in (None, 1) or payload.get("suffix"):
        return None
    src = payload.get("options") if isinstance(payload.get("options"), dict) else {}
    opts: dict = {}
    for k in ("temperature", "top_p", "seed", "top_k", "repeat_penalty"):
        v = src.get(k, payload.get(k))
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            opts[k] = v
    mt = src.get("num_predict", payload.get("max_tokens"))
    if isinstance(mt, (int, float)) and not isinstance(mt, bool):
        opts["num_predict"] = mt
    st = src.get("stop", payload.get("stop"))
    if isinstance(st, str) and st:
        opts["stop"] = [st]
    elif isinstance(st, list) and st:
        opts["stop"] = st
    opts["num_ctx"] = n
    body = {"model": model_override or model, "prompt": prompt, "stream": bool(payload.get("stream")), "options": opts}
    if payload.get("keep_alive") is not None:
        body["keep_alive"] = payload["keep_alive"]
    return body

def _oai_text(content) -> str:
    """Flatten OpenAI message content (str | None | parts list) to plain text."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join([p["text"] for p in content
                          if isinstance(p, dict) and p.get("type") == "text"
                          and isinstance(p.get("text"), str)])
    return "" if content is None else str(content)


_B64_RE = re.compile(r"[A-Za-z0-9+/=\s]+")


def _oai_images(content) -> list[str] | None:
    """Base64 images of an OpenAI parts list (image_url data URLs or bare base64), as native wants.

    None when a part cannot be carried natively (an http(s) URL: Ollama's own /v1 refuses those
    too), so the caller keeps the OpenAI passthrough instead of silently dropping the picture.
    """
    out: list[str] = []
    if not isinstance(content, list):
        return out
    for p in content:
        if not isinstance(p, dict) or p.get("type") not in ("image_url", "input_image"):
            continue
        iu = p.get("image_url")
        url = iu.get("url") if isinstance(iu, dict) else iu
        if not isinstance(url, str) or not url.strip():
            return None
        url = url.strip()
        if url.startswith("data:"):
            head, sep, data = url.partition(",")
            if not sep or ";base64" not in head:
                return None
            out.append(re.sub(r"\s+", "", data))
        elif "://" not in url and _B64_RE.fullmatch(url):
            out.append(re.sub(r"\s+", "", url))
        else:
            return None
    return out


def _native_tool_args(args) -> dict:
    """OpenAI function.arguments (JSON string) -> the object native /api/chat requires."""
    if isinstance(args, str):
        try:
            args = json.loads(args or "{}")
        except ValueError:
            return {}
    return args if isinstance(args, dict) else {}


def _openai_to_native_chat(payload: dict, n: int, model_override: str | None = None) -> dict | None:
    """OpenAI chat body -> native /api/chat body carrying options.num_ctx.

    Used where a fitted window must be forwarded: a site controller (served natively at the
    per-PC window) and a host that cannot store a pinned /v1 variant. Carries what Ollama's own
    /v1 layer carries: tools (tool_choice "none" drops them, a named function keeps only that
    one), assistant tool_calls (arguments as objects), tool results (tool_call_id -> tool_name),
    image parts (data URLs -> images), response_format. Returns None for a shape that cannot be
    converted faithfully (remote image URLs), so the caller keeps the OpenAI passthrough.
    """
    model = payload.get("model")
    if not isinstance(model, str) or not model:
        return None
    msgs = []
    call_names: dict = {}
    for m in payload.get("messages") or []:
        if not isinstance(m, dict):
            continue
        content = m.get("content")
        nm = {"role": m.get("role") or "user", "content": _oai_text(content)}
        imgs = _oai_images(content)
        if imgs is None:
            return None
        if isinstance(m.get("images"), list):
            imgs = imgs + [i for i in m["images"] if isinstance(i, str)]
        if imgs:
            nm["images"] = imgs
        tcs = m.get("tool_calls")
        if isinstance(tcs, list):  # native wants function.arguments as an object
            out = []
            for i, tc in enumerate(tcs):
                if not isinstance(tc, dict):
                    continue
                fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                name = fn.get("name") if isinstance(fn.get("name"), str) else ""
                if isinstance(tc.get("id"), str):
                    call_names[tc["id"]] = name
                ntc = {"function": {"index": i, "name": name, "arguments": _native_tool_args(fn.get("arguments"))}}
                if isinstance(tc.get("id"), str):
                    ntc["id"] = tc["id"]
                out.append(ntc)
            if out:
                nm["tool_calls"] = out
        if isinstance(m.get("name"), str):
            nm["name"] = m["name"]
        if nm["role"] == "tool":
            tname = m.get("tool_name") or m.get("name") or call_names.get(m.get("tool_call_id"))
            if isinstance(tname, str) and tname:
                nm["tool_name"] = tname
            if isinstance(m.get("tool_call_id"), str):
                nm["tool_call_id"] = m["tool_call_id"]
        msgs.append(nm)
    if not msgs:
        return None
    src = payload.get("options") if isinstance(payload.get("options"), dict) else {}
    opts: dict = {}
    for k in ("temperature", "top_p", "seed", "top_k", "repeat_penalty", "frequency_penalty", "presence_penalty"):
        v = src.get(k, payload.get(k))
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            opts[k] = v
    mt = src.get("num_predict", payload.get("max_tokens", payload.get("max_completion_tokens")))
    if isinstance(mt, (int, float)) and not isinstance(mt, bool):
        opts["num_predict"] = mt
    st = src.get("stop", payload.get("stop"))
    if isinstance(st, str) and st:
        opts["stop"] = [st]
    elif isinstance(st, list) and st:
        opts["stop"] = st
    opts["num_ctx"] = n
    model_out = model_override or model
    body = {"model": model_out, "messages": msgs,
            "stream": bool(payload.get("stream")), "options": opts}
    tools = [t for t in payload.get("tools") or [] if isinstance(t, dict)] if isinstance(payload.get("tools"), list) else []
    choice = payload.get("tool_choice")
    if tools and choice != "none":
        if isinstance(choice, dict) and isinstance((choice.get("function") or {}).get("name"), str):
            want = choice["function"]["name"]
            tools = [t for t in tools if (t.get("function") or {}).get("name") == want] or tools
        body["tools"] = tools
    if payload.get("keep_alive") is not None:
        body["keep_alive"] = payload["keep_alive"]
    rf = payload.get("response_format")
    if isinstance(rf, dict) and rf.get("type") == "json_object":
        body["format"] = "json"
    elif isinstance(rf, dict) and rf.get("type") == "json_schema":
        schema = (rf.get("json_schema") or {}).get("schema") if isinstance(rf.get("json_schema"), dict) else None
        body["format"] = schema if isinstance(schema, dict) else "json"
    return body


def _oai_tool_calls(tcs, start: int = 0, stream: bool = False) -> list[dict]:
    """Native message.tool_calls -> OpenAI tool_calls: string JSON arguments, a call id each,
    and (streaming) a running index, so calls spread over several chunks never share one."""
    out = []
    for i, tc in enumerate(t for t in tcs if isinstance(t, dict)):
        fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
        args = fn.get("arguments")
        if not isinstance(args, str):
            args = json.dumps(args if args is not None else {})
        cid = tc.get("id") if isinstance(tc.get("id"), str) and tc.get("id") else f"call_{os.urandom(6).hex()}"
        row = {"id": cid, "type": "function", "function": {"name": fn.get("name") or "", "arguments": args}}
        if stream:
            row = {"index": start + i, **row}
        out.append(row)
    return out


def _native_chat_reply_v1(d: dict, model: str) -> dict:
    """Native /api/chat JSON -> OpenAI chat.completion shape."""
    created = int(time.time())
    rid = "chatcmpl-native" + str(created)
    msg = d.get("message") or {}
    out_msg: dict = {"role": msg.get("role", "assistant"),
                     "content": _oai_text(msg.get("content"))}
    # Real ollama /v1 (verified 2026-11-10 against hermes's daemon):
    # native message.thinking is surfaced as message/delta .reasoning.
    th = msg.get("thinking")
    if isinstance(th, str) and th:
        out_msg["reasoning"] = th
    finish = "stop"
    if d.get("done_reason") == "length":
        finish = "length"   # num_predict truncation must not report "stop"
    tcs = msg.get("tool_calls")
    if isinstance(tcs, list) and tcs:
        out_msg["tool_calls"] = _oai_tool_calls(tcs)
        if not out_msg["content"]:
            out_msg["content"] = None
        finish = "tool_calls"
    pt, ct = d.get("prompt_eval_count") or 0, d.get("eval_count") or 0
    return {"id": rid, "object": "chat.completion", "created": created, "model": model,
            "system_fingerprint": "fp_ollama",
            "choices": [{"index": 0, "message": out_msg, "finish_reason": finish}],
            "usage": {"prompt_tokens": pt, "completion_tokens": ct, "total_tokens": pt + ct}}

def _v1_native_relabeler(model: str, stream: bool):
    """bytes-in / bytes-out converter: native /api/chat response -> OpenAI /v1.

    One instance per request: feed raw response chunks, then call with
    flush=True at end-of-stream. Streaming mode emits OpenAI SSE data
    frames plus a final [DONE]; non-streaming mode buffers the whole
    native JSON document and re-emits one chat.completion object. If the
    native bytes do not parse, the original bytes pass through unmodified.
    """
    rid = f"chatcmpl-native-{int(time.time())}"
    created = int(time.time())
    buf = b""
    role_sent = False
    finish = "stop"
    tool_index = 0

    def sse(delta: dict, fr=None, usage=None) -> bytes:
        d = {"id": rid, "object": "chat.completion.chunk", "created": created,
             "model": model, "system_fingerprint": "fp_ollama",
             "choices": [{"index": 0, "delta": delta, "finish_reason": fr}]}
        if usage is not None:
            d["usage"] = usage
        return b"data: " + json.dumps(d, separators=(",", ":")).encode() + b"\n\n"

    def feed(chunk: bytes, flush: bool = False) -> list[bytes]:
        nonlocal buf, role_sent, finish, tool_index
        if not stream:
            buf += chunk
            if not flush:
                return []
            try:
                doc = json.loads(buf.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                return [buf]
            return [json.dumps(_native_chat_reply_v1(doc, model),
                               separators=(",", ":")).encode("utf-8")]
        buf += chunk
        out = []
        while True:
            line, sep, rest = buf.partition(b"\n")
            if not sep:
                break
            buf = rest
            line = line.strip()
            if not line:
                continue
            try:
                d = json.loads(line)
            except ValueError:
                continue
            msg = d.get("message") or {}
            delta: dict = {}
            role_seen = False
            # Real ollama /v1 shape (verified against hermes's daemon):
            # reasoning chunks stream as {"content": "", "reasoning": t};
            # content chunks stream as {"content": t}; the first frame
            # carries the role alongside.
            th = msg.get("thinking")
            if isinstance(th, str) and th:
                # Real ollama reasoning frames carry content:"" alongside.
                mc = msg.get("content")
                delta = {"reasoning": th, "content": mc if isinstance(mc, str) else ""}
                role_seen = True
            elif msg.get("content"):
                delta["content"] = msg["content"]
                role_seen = True
            if delta:
                if not role_sent and role_seen:
                    delta = {"role": msg.get("role") or "assistant", **delta}
                    role_sent = True
                out.append(sse(delta))
            if isinstance(msg.get("tool_calls"), list) and msg["tool_calls"]:
                tcs = _oai_tool_calls(msg["tool_calls"], start=tool_index, stream=True)
                tool_index += len(tcs)
                delta = {"tool_calls": tcs}
                if not role_sent:
                    delta = {"role": msg.get("role") or "assistant", "content": None, **delta}
                    role_sent = True
                out.append(sse(delta))
                finish = "tool_calls"
            if d.get("done"):
                pt, ct = d.get("prompt_eval_count") or 0, d.get("eval_count") or 0
                # Real ollama maps native done_reason to the OpenAI finish
                # reason: num_predict truncation reports "length", not
                # "stop"; a tool-call turn keeps "tool_calls".
                if d.get("done_reason") == "length" and finish != "tool_calls":
                    finish = "length"
                usage = None
                if pt or ct:
                    usage = {"prompt_tokens": pt, "completion_tokens": ct,
                             "total_tokens": pt + ct}
                out.append(sse({}, fr=finish, usage=usage))
                out.append(b"data: [DONE]\n\n")
                buf = b""
                return out
        return out

    return feed


def _v1_native_completions_relabeler(model: str, stream: bool):
    """bytes-in / bytes-out converter: native /api/generate response -> OpenAI /v1/completions."""
    rid = f"cmpl-native-{int(time.time())}"
    created = int(time.time())
    buf = b""

    def doc(text: str, finish, usage=None) -> dict:
        d = {"id": rid, "object": "text_completion", "created": created, "model": model,
             "system_fingerprint": "fp_ollama", "choices": [{"index": 0, "text": text, "finish_reason": finish}]}
        if usage is not None:
            d["usage"] = usage
        return d

    def usage_of(d: dict):
        pt, ct = d.get("prompt_eval_count") or 0, d.get("eval_count") or 0
        return {"prompt_tokens": pt, "completion_tokens": ct, "total_tokens": pt + ct} if (pt or ct) else None

    def feed(chunk: bytes, flush: bool = False) -> list[bytes]:
        nonlocal buf
        buf += chunk
        if not stream:
            if not flush:
                return []
            try:
                d = json.loads(buf.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                return [buf]
            finish = "length" if d.get("done_reason") == "length" else "stop"
            return [json.dumps(doc(d.get("response") or "", finish, usage_of(d) or {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}),
                               separators=(",", ":")).encode("utf-8")]
        out = []
        while True:
            line, sep, rest = buf.partition(b"\n")
            if not sep:
                break
            buf = rest
            line = line.strip()
            if not line:
                continue
            try:
                d = json.loads(line)
            except ValueError:
                continue
            done = bool(d.get("done"))
            finish = ("length" if d.get("done_reason") == "length" else "stop") if done else None
            if d.get("response") or done:
                out.append(b"data: " + json.dumps(doc(d.get("response") or "", finish, usage_of(d) if done else None),
                                                   separators=(",", ":")).encode() + b"\n\n")
            if done:
                out.append(b"data: [DONE]\n\n")
                buf = b""
                return out
        return out

    return feed


def _build_app() -> FastAPI:
    # import the proven engine (it reads OLLAMA_URL, so point it at the upstream)
    os.environ.setdefault("OLLAMA_URL", UPSTREAM)
    from ollama_jev import build_prompt, ollama_first_token, score_question  # type: ignore

    app = FastAPI(title="OpenJev-behind-Ollama", version="0.1.0")
    state: dict = {"model_affinity": {}}
    from event_log import EventLog, DB_PATH
    staging = os.environ.get("FLEET_STAGING") == "1"
    staging_db = os.environ.get("FLEET_STAGING_EVENT_DB", "/tmp/openjev-staging-events.db")
    if staging and os.path.realpath(staging_db) == os.path.realpath(DB_PATH):
        raise ValueError("Staging event database must differ from production")
    events = EventLog(staging_db) if staging else EventLog()
    import fleet_placement

    async def _placement_unload(host: str, model: str):
        """Unload only (never delete) on the measured host selected by a guard."""
        gpu = state.get("gpu")
        row = next((h for h in (gpu.snapshot() if gpu else []) if h.get("name") == host), None)
        target = UPSTREAM if row and row.get("is_self") else (row or {}).get("url")
        if not target or not state.get("client"):
            raise RuntimeError(f"host {host} is not currently addressable")
        response = await state["client"].post(f"{target.rstrip('/')}/api/generate",
                                               headers={HOP_HEADER: "1"} if target != UPSTREAM else None,
                                               json={"model": model, "keep_alive": 0}, timeout=15)
        response.raise_for_status()
        return response

    import fleet_settings_wizard
    import fleet_gpu_defaults
    fleet_gpu_defaults.init(events.db_path)
    placement = fleet_placement.PlacementEngine(
        events.db_path, event=events.log, unload=_placement_unload,
        wizard_path=fleet_settings_wizard.settings_path(), machine_name=FLEET_SELF_NAME or socket.gethostname())
    placement.defaults_provider = lambda: fleet_gpu_defaults.get_defaults_map(events.db_path)
    state["placement"] = placement
    try:
        from fleet_modelctl import manage_allowed as _placement_manage_allowed
    except Exception:
        def _placement_manage_allowed(_client, _headers):
            return False, "placement controls unavailable: authorization guard failed to load"
    fleet_placement.install_routes(app, placement, state, _placement_manage_allowed)
    # Prompt/answer quality rows (fleet_quality.py, ~/.local/state/openjev-fleet/quality.db): X-Fleet-Request-Id on
    # every inference response, POST /fleet/feedback, GET /fleet/quality/summary. Writes run in its own thread.
    import fleet_quality
    if os.environ.get("JEV_EVENT_DB") is None and os.path.realpath(events.db_path) == os.path.realpath(DB_PATH):
        _qdb = None                       # production: fleet_quality.default_db_path(), outside the synced repo
    elif events.db_path == ":memory:":
        import tempfile
        _qdb = os.path.join(tempfile.mkdtemp(prefix="fleet-quality-"), "quality.db")
    else:                                 # staging / tests / custom JEV_EVENT_DB: next to that events DB
        _qdb = os.path.join(os.path.dirname(os.path.abspath(events.db_path)), "quality.db")
    quality = fleet_quality.QualityTracker(os.environ.get("FLEET_QUALITY_DB") or _qdb)
    state["quality"] = quality
    fleet_quality.register_routes(app, quality)
    app.add_middleware(fleet_quality.QualityMiddleware, tracker=quality)
    from fleet_store import FleetStore
    from staging_source import StagingSource
    store = FleetStore(events.db_path)
    source = StagingSource(store) if staging else None
    from fleet_scheduler import HostScheduler
    scheduler = HostScheduler(int(os.environ.get("FLEET_TEST_CONCURRENCY", "4")))
    # per (model, host) success rate / TTFT / tok-s (model_stats.py); fed by the events the front logs,
    # rebuilt from the events DB at start so scores survive restarts
    import model_stats as _ms

    def _canon_url(u):
        u = (u or "").rstrip("/")
        if u in ("", "local", UPSTREAM):
            g = state.get("gpu")
            me = next((h["url"] for h in (g.snapshot() if g else []) if h.get("is_self")), None)
            return (me or UPSTREAM).rstrip("/")
        return u

    mstats = _ms.ModelStats(canon_url=_canon_url)
    _orig_log = events.log

    def _log_and_track(kind, **fields):
        event_id = _orig_log(kind, **fields)
        if kind == 'test':
            try:
                trace = json.loads(fields.get('why') or '{}')
            except (ValueError, TypeError):
                trace = {}
            if not isinstance(trace, dict) or 'selected' not in trace:
                host = _dash_name_of()(fields.get('chosen_upstream'))
                d = next((d for d in store.devices() if d.get('host_label') == host), {})
                p = {'device': d.get('id'), 'model': fields.get('model'), 'prompt': fields.get('prompt') or '', 'gpu': d.get('gpus')}
                out = device_tests.result(p)
                out.update(ok=fields.get('status') == 200, response=fields.get('reply'), elapsed_ms=fields.get('duration_ms'))
                if not out['ok']:
                    out['error'] = {'code': 'controller_unreachable', 'message': str(fields.get('why') or 'Legacy diagnostic failed')}
                out['source_event_id'] = event_id
                store.save_test(p, out)
        try:
            mstats.observe_event(kind, fields)
        except Exception:
            pass
        return event_id
    events.log = _log_and_track
    state["mstats"] = mstats
    state["caps"] = _ms.CapabilityCache()
    from site_pc_models import PcModelBook
    state["pc_models"] = PcModelBook(store)   # per-PC Medianet model lists, SQLite pc_model_lists

    @app.on_event("startup")
    async def _up():
        state["client"] = httpx.AsyncClient(timeout=httpx.Timeout(600.0))
        state["sem"] = asyncio.Semaphore(int(os.environ.get("JEV_OLLAMA_CONCURRENCY", "4")))
        if ENABLE_GPU_ROUTE and not staging:
            state["gpu"] = FleetMonitor(FLEET_HOSTS_FILE, self_name=FLEET_SELF_NAME,
                                         poll_interval=GPU_POLL_INTERVAL, stale_after=GPU_STALE_AFTER,
                                         upstream_url=UPSTREAM)
            state["gpu"].performance_flags = placement.performance_flags
            state["gpu"].placement = placement
            state["gpu"].persist_sample = lambda: store.inventory(device_tests.inventory(state["gpu"].snapshot(), {}, {}))
            await state["gpu"].start(state["client"])
            _start_yield_watcher()
            gpu = state["gpu"]

            def _health_changed(h, old, why):
                events.log("health", chosen_upstream=h.url,
                           why=f"{h.name or h.url}: {old} -> {h.state} ({why})")

            health = fleet_lb.HealthRegistry(on_change=_health_changed)
            queue = fleet_lb.AdmissionQueue(gpu.inflight_counts, lambda u: _target_cap(gpu, u),
                                            gpu.begin_request, gpu.end_request)
            gpu.health = health
            gpu.device_metrics = mstats.device_metrics
            gpu.model_factor = mstats.factor
            try:
                _n = mstats.load_from_db(events.db_path)
                events.log("health", chosen_upstream="model_stats", why=f"model stats rebuilt from {_n} logged requests")
            except Exception:
                pass
            gpu.on_release = queue.dispatch
            state["health"], state["queue"] = health, queue

            def _probe_targets():
                out = []
                hosts = gpu.hosts.load()
                for h in hosts:
                    key = (h.get("url") or "").rstrip("/")
                    if key:
                        out.append((key, UPSTREAM if gpu._is_self(h) else key, h.get("name") or key))
                _prune_removed_hosts(hosts, {k for k, _, _ in out})
                return out

            def _prune_removed_hosts(hosts, urls):
                # Hosts dropped from fleet_hosts.json (e.g. vulcan split into vulcan-g0/g1) or a
                # tunnel host whose site went away: forget their breaker entry and monitor state,
                # otherwise they stay HALF-OPEN/offline forever and mark the fleet degraded.
                # Runs with the probe loop (every FLEET_PROBE_INTERVAL_S), so a hot reload of the
                # hosts file is picked up without a restart.
                try:
                    for stale in [u for u in list(health.hosts) if u not in urls]:
                        health.hosts.pop(stale, None)
                    names = {h.get("name") for h in hosts}
                    for stale in [n for n in list(gpu.state) if n not in names]:
                        gpu.state.pop(stale, None)
                except Exception:
                    pass

            await health.probe_once(state["client"], _probe_targets())
            health.start(state["client"], _probe_targets)
            queue.start()

            async def _placement_housekeeping():
                """Measured spill/memory checks plus the configured fleet-wide replan."""
                last_rebalance = 0.0
                async def load_on(device, model, why):
                    row = next((h for h in gpu.snapshot() if h.get("name") == device.get("host")), None)
                    target = UPSTREAM if row and row.get("is_self") else (row or {}).get("url")
                    if not target:
                        raise RuntimeError(f"host {device.get('host')} is not currently addressable")
                    keep = f"{placement.setting('preload_keep_alive_s'):.0f}s"
                    response = await state["client"].post(
                        f"{target.rstrip('/')}/api/generate",
                        headers={HOP_HEADER: "1"} if target != UPSTREAM else None,
                        json={"model": model, "keep_alive": keep}, timeout=30)
                    response.raise_for_status()
                    placement.note_loaded(device, model)
                    events.log("placement", model=model, chosen_upstream=device.get("host"), why=why)
                while True:
                    try:
                        await asyncio.sleep(max(0.05, float(os.environ.get("FLEET_PLACEMENT_HOUSEKEEPING_S", "30"))))
                        devices = []
                        extra_preload_devices = []
                        for h in gpu.snapshot():
                            cards = h.get("gpus") or []
                            card = max(cards, key=lambda x: x.get("memory_total_mb") or 0, default=None)
                            if not card:
                                continue
                            target = UPSTREAM if h.get("is_self") else h.get("url")
                            loaded = []
                            if target:
                                try:
                                    ps = await state["client"].get(f"{target.rstrip('/')}/api/ps", timeout=5)
                                    loaded = ps.json().get("models") or [] if ps.status_code == 200 else []
                                except Exception:
                                    loaded = []  # not collected; never fabricate resident models
                            d = {"host": h.get("name"), "name": h.get("name"), "url": h.get("url"),
                                 **placement.performance_flags(str(h.get("name")), str(h.get("url") or "")),
                                 "gpu": card.get("index", 0), "gpu_name": card.get("name"),
                                 "vram_total_mb": card.get("memory_total_mb"),
                                 "vram_used_mb": card.get("memory_used_mb"), "temperature_c": card.get("temperature_c"),
                                 "online": h.get("online"), "yielded": h.get("yielded"),
                                 "num_parallel": h.get("num_parallel") or 1, "slots": _target_cap(gpu, h.get("url")),
                                 "inflight": gpu.inflight_counts().get(h.get("url"), 0), "loaded": loaded,
                                 "inventory": [row for row in (h.get("models") or [])
                                               if isinstance(row, dict) and row.get("name") and (row.get("size") or row.get("size_bytes"))],
                                 "kv_type": (gpu.host_cfg(h.get("url")) or {}).get("kv_type") or
                                            (os.environ.get("OLLAMA_KV_CACHE_TYPE") if h.get("is_self") else None)}
                            devices.append(d)
                            ctx_values = []
                            for resident in loaded:
                                match = re.search(r"-ctx(\d+)k", str(resident.get("name") or resident.get("model") or ""), re.I)
                                if match:
                                    ctx_values.append(int(match.group(1)) * 1024)
                                context_length = resident.get("context_length") or (resident.get("options") or {}).get("num_ctx")
                                if isinstance(context_length, int) and context_length > 0:
                                    ctx_values.append(context_length)
                            d["num_ctx"] = max(ctx_values) if ctx_values else 4096
                            for resident in loaded:
                                resident_name = str(resident.get("name") or resident.get("model") or "")
                                ctx_values.append(placement.observed_num_ctx(resident_name))
                            spilled = await placement.inspect_spills(d, max(ctx_values) if ctx_values else None)
                            if spilled:
                                removed = [m for m in loaded if (m.get("name") or m.get("model")) in spilled]
                                d["loaded"] = [m for m in loaded if m not in removed]
                                # An unload response does not prove how much GPU memory
                                # was released. Keep the measured usage until fresh telemetry.
                            await placement.memory_guard(d)
                            if isinstance(d.get("temperature_c"), (int, float)) and d["temperature_c"] >= placement.setting("hot_temp_c"):
                                placement.breaker_result(d["host"], d["gpu"], False, "hot telemetry", hot=True)
                            # Ollama exposes residency per host; keep that conservative view on each card.
                            for other in cards:
                                if other is card:
                                    continue
                                extra_preload_devices.append({**d, "gpu": other.get("index", 0), "gpu_name": other.get("name"),
                                                "vram_total_mb": other.get("memory_total_mb"),
                                                "vram_used_mb": other.get("memory_used_mb"),
                                                "temperature_c": other.get("temperature_c")})
                        now = time.time()
                        if now - last_rebalance >= placement.setting("rebalance_interval_s"):
                            # Claim this interval before planning: one bad model/pin must not
                            # make the 30-second housekeeping loop rerun a 15-minute cycle.
                            last_rebalance = now
                            moves = placement.rebalance(devices, now=now)
                            for move in moves:
                                device = next((d for d in devices if d.get("host") == move["host"] and int(d.get("gpu") or 0) == move["gpu"]), None)
                                if device:
                                    try:
                                        await load_on(device, move["model"], f"rebalance executed: {move['action']}")
                                    except Exception as exc:
                                        placement.breaker_result(device["host"], device["gpu"], False, f"rebalance load: {type(exc).__name__}")
                                        events.log("error", model=move["model"], chosen_upstream=device["host"],
                                                   why=f"rebalance execution failed: {type(exc).__name__}: {exc}"[:500])
                        for warm in placement.expected_preloads(devices + extra_preload_devices, now=now):
                                d, name = warm["device"], warm["model"]
                                try:
                                    await load_on(d, name, f"usage preload: {warm['reason']}")
                                except Exception as exc:
                                    placement.breaker_result(d["host"], d["gpu"], False, f"preload: {type(exc).__name__}")
                                    events.log("error", model=name, chosen_upstream=d.get("host"),
                                               why=f"usage preload failed: {type(exc).__name__}: {exc}"[:500])
                    except asyncio.CancelledError:
                        return
                    except Exception as exc:
                        events.log("error", chosen_upstream="placement", why=f"housekeeping: {type(exc).__name__}: {exc}"[:500])

            state["placement_task"] = asyncio.create_task(_placement_housekeeping())
        else:
            state["gpu"] = None

    @app.on_event("shutdown")
    async def _down():
        # Executor threads (nvidia-smi, yield ticks) and stuck streams used to keep the
        # process alive after SIGTERM until systemd's 90 s SIGKILL, with the port closed.
        import threading
        hard = float(os.environ.get("JEV_SHUTDOWN_HARD_S", "10"))
        killer = threading.Timer(hard, lambda: os._exit(0))
        killer.daemon = True
        killer.start()
        yt = state.get("yield_task")
        if yt is not None:
            yt.cancel()  # the user-yield watcher must never delay shutdown
        if state.get("gpu"):
            await state["gpu"].stop()
        if state.get("health"):
            await state["health"].stop()
        pt = state.get("placement_task")
        if pt is not None:
            pt.cancel()
            await asyncio.gather(pt, return_exceptions=True)
        placement.close()
        if state.get("queue"):
            await state["queue"].stop()
        for batch_id in list(batches.tasks):
            await batches.stop(batch_id)
        await state["client"].aclose()
        if state.get('inventory_recorder'):
            state['inventory_recorder'].cancel()
            await asyncio.gather(state['inventory_recorder'], return_exceptions=True)
        store.close()
        events.close()
        quality.stop()

    # ------------------------------------------------------------ yield to the human user
    def _self_yield_cfg() -> dict | None:
        gpu = state.get("gpu")
        if gpu is None:
            return None
        for h in gpu.hosts.load():
            try:
                if gpu._is_self(h):
                    return h.get("user_yield") or {}
            except Exception:
                continue
        return {}

    def _yield_status() -> dict:
        w = state.get("yield")
        return w.status() if w else {"yielded": False, "yield_until": None, "yield_reason": None,
                                     "user_yield_enabled": False, "backend_gpus": "not collected"}

    def _self_yield_blocks() -> bool:
        """This host is yielded to its user AND the current request is not exempt for this host."""
        if not _yield_status().get("yielded"):
            return False
        g = state.get("gpu")
        nm = FLEET_SELF_NAME or next((h.get("name") for h in (g.snapshot() if g else []) if h.get("is_self")), None)
        return fleet_admission.host_yield_blocks({"yielded": True, "name": nm or socket.gethostname()})

    def _yield_exempt_note(target=None) -> str:
        """" (yield exempt (zed))" when this request's exemption let it onto a host that is yielded to its
        user (the chosen `target`, or this host when target is UPSTREAM/None), else ''."""
        ex = fleet_admission.YIELD_EXEMPT.get()
        if not ex:
            return ""
        g = state.get("gpu")
        t = str(target).rstrip("/") if target not in (None, UPSTREAM) else None
        for h in (g.snapshot() if g else []):
            if t is None and not h.get("is_self"):
                continue
            if t is not None and (h.get("url") or "").rstrip("/") != t:
                continue
            if h.get("is_self"):
                if _yield_status().get("yielded") and h.get("name") in ex:
                    return "; yield exempt (zed)"
            elif h.get("yielded") and h.get("name") in ex:
                return "; yield exempt (zed)"
        return ""

    async def _unload_local_models(why: str) -> None:
        """keep_alive 0 for everything resident: in-flight requests finish first (Ollama defers the unload)."""
        try:
            r = await state["client"].get(f"{UPSTREAM}/api/ps", timeout=5)
            names = [m.get("name") for m in (r.json().get("models") or []) if m.get("name")]
        except Exception:
            names = []
        for n in names:
            try:
                await state["client"].post(f"{UPSTREAM}/api/generate", json={"model": n, "keep_alive": 0}, timeout=15)
            except Exception:
                pass
        events.log("routing", chosen_upstream="yield", why=f"unloaded {len(names)} model(s) to free VRAM for the user ({why})")

    def _start_yield_watcher():
        from user_gpu import YieldState
        cfg = _self_yield_cfg()
        if cfg is None or cfg.get("enabled") is False:
            return
        w = YieldState(cfg)
        state["yield"] = w
        state["gpu"].local_yield_fn = _yield_status

        async def loop():
            while True:
                try:
                    cfg_now = _self_yield_cfg() or {}
                    w.cfg = {**w.cfg, **cfg_now}  # hot-reload thresholds from fleet_hosts.json
                    ev = await asyncio.to_thread(w.tick)
                    if ev in ("yield", "extend"):
                        events.log("routing", chosen_upstream="yield",
                                   why=f"{ev}: host yielded for {w.cfg['minutes']} min - {w.reason}")
                        print(f"[yield] {ev}: {w.reason}", flush=True)
                        await _unload_local_models(w.reason)
                    elif ev == "resume":
                        events.log("routing", chosen_upstream="yield", why="resume: user GPU use ended, host back in the fleet")
                        print("[yield] resume", flush=True)
                    # optional hard stop: abort local in-flight requests N s after the host yields
                    ab = w.cfg.get("inflight_abort_s")
                    if ab is not None and w.yielded and w.yield_started and time.time() - w.yield_started >= float(ab):
                        live = list(state.get("local_resps", ()))
                        if live:
                            for r in live:
                                asyncio.ensure_future(r.aclose())
                            events.log("routing", chosen_upstream="yield",
                                       why=f"aborted {len(live)} in-flight local request(s) {ab}s after the host yielded ({w.reason})")
                            await _unload_local_models(w.reason)
                except Exception as exc:  # never let the watcher die
                    print(f"[yield] watcher error: {exc}", flush=True)
                _fast = w.yielded and w.cfg.get("inflight_abort_s") is not None
                await asyncio.sleep(1 if _fast else 5)
        state["yield_task"] = asyncio.ensure_future(loop())
    def _loaded_pick(model, snap, excl):
        """A healthy host with a free slot that already has `model` resident.

        Peers before this host (weak-first), then the lowest load ratio.
        None when no such host exists, so the normal scheduler decides.
        """
        health, gpu = state.get("health"), state.get("gpu")
        if health is None or gpu is None or not model:
            return None
        # Only the exact variant this request will send counts as resident (a -ctx64k load does
        # not serve the plain tag without a second load).
        loaded = health.loaded_exact_on(fleet_admission.sent_variant(model, site=False))
        if not loaded:
            return None
        no_route = {h.get("name") for h in gpu.hosts.load() if h.get("route") is False}
        counts = gpu.inflight_counts()
        best = None
        for h in snap:
            url = (h.get("url") or "").rstrip("/")
            if (url not in loaded or url in excl or not h.get("online") or h.get("leased")
                    or fleet_admission.host_yield_blocks(h) or h.get("name") in no_route or not h.get("score")
                    or not host_models.model_enabled(h.get("name"), model)):   # fleet/host-models.json
                continue
            cap = _target_cap(gpu, url)
            used = counts.get(url, 0)
            if cap > 0 and used >= cap:
                continue
            key = (1 if h.get("is_self") else 0, used / cap if cap > 0 else 0.0)
            if best is None or key < best[0]:
                best = (key, h["url"])
        return best[1] if best else None

    def _resident_by_url(health, rows):
        """url -> model keys resident there (health's /api/ps view), for the busy-GPU eviction guard."""
        out = {}
        hosts = getattr(health, "hosts", None) or {}
        for r in rows:
            h = hosts.get((r.get("url") or "").rstrip("/")) or hosts.get(r.get("url"))
            if h is not None and getattr(h, "loaded", None):
                out[r["url"]] = set(h.loaded)
        return out

    def _fleet_chooser(model, primary, hint, hermes, deadline, primary_cap, box, enqueued_at=None):
        """choices() for AdmissionQueue.acquire_any: every host that may take this request now, best first.

        Re-evaluated on each dispatch, so the eligible set (free slots, health,
        inventory, Medianet PCs) stays current while the request is queued.
        The primary (scheduler's pick) is only preferred while it is itself
        eligible; a host whose circuit is half_open/down is never waited on;
        this host is excluded while it is yielded to its user.
        """
        gpu, health, queue = state.get("gpu"), state.get("health"), state.get("queue")
        size = (gpu.model_sizes.get(model) or gpu.model_sizes.get(f"{model}:latest")) if (gpu and model) else None
        tier = device_select.infer_tier(model, size, hint)
        failed = {u.rstrip("/") for u in _EXCLUDE_URLS.get()}  # captured now: dispatch runs outside this request
        ctx = fleet_admission.REQUEST_CTX.get()
        sent_host = fleet_admission.sent_variant(model, site=False) if model else None
        sent_site = fleet_admission.sent_variant(model, site=True) if model else None
        # Queue time is measured from the request's first enqueue (carried across failover re-picks),
        # never from this builder or a dispatch tick.
        started = enqueued_at if enqueued_at is not None else time.monotonic()
        k = fleet_admission.knobs(placement)
        box.update(tier=tier, size_gb=size)
        norm = lambda u: (u or "").rstrip("/")

        def choose():
            now = time.time()
            rows = []
            for h in gpu.snapshot():
                url = h.get("url")
                if not url:
                    continue
                cfg = gpu.host_cfg(url) or {}
                cards = h.get("gpus") or []
                card = max(cards, key=lambda g: g.get("memory_total_mb") or 0, default={})
                temps = [g.get("temperature_c") for g in cards if isinstance(g.get("temperature_c"), (int, float))]
                members = (gpu.state.get(h.get("name")) or {}).get("members")
                circuit = None
                if health is not None and hasattr(health, "device_health"):
                    try:
                        circuit = health.device_health(url)[1]
                    except Exception:
                        circuit = None
                health_row = getattr(health, "hosts", {}).get(norm(url)) if health is not None else None
                measured_loaded = list(getattr(health_row, "loaded_rows", []) or [])
                rows.append({**h, **placement.performance_flags(str(h.get("name")), str(url)),
                             "route": cfg.get("route"), "max_model_gb": cfg.get("max_model_gb"),
                             "reserved_heavy": cfg.get("reserved_heavy"), "power_rank": cfg.get("power_rank"),
                             "backend": cfg.get("backend"), "ram_offload_mb": cfg.get("ram_offload_mb"),
                             "gpu_name": card.get("name"), "vram_total_mb": card.get("memory_total_mb") or 0,
                             "vram_used_mb": card.get("memory_used_mb"), "gpu": card.get("index", 0),
                             "kv_type": cfg.get("kv_type") or h.get("kv_type") or
                                        (os.environ.get("OLLAMA_KV_CACHE_TYPE") if h.get("is_self") else None),
                             "num_parallel": h.get("num_parallel") or cfg.get("num_parallel") or 1,
                             "temp": max(temps) if temps else None, "cap": _target_cap(gpu, url),
                             "slots": _target_cap(gpu, url), "inflight": gpu.inflight_counts().get(url, 0),
                             "queue_wait_s": queue.depth(url) if queue is not None else 0,
                             "loaded": measured_loaded,
                             "circuit": circuit,
                             "members": members if isinstance(members, list) else None})
            down = {norm(u) for u in (health.down_urls() if health is not None else set())}
            any_n = {norm(u) for u in (health.loaded_on(model) if (health is not None and model) else set())}
            excluded = {}
            ys = _yield_status() if any(r.get("is_self") for r in rows) else {}
            explicit_device = fleet_placement.REQUEST_PIN.get()
            active_model_pins = [p for p in fleet_pins.active_pins(placement.conn, now=placement.clock()) if p["model"] == model] if model else []
            # Daily pins are availability promises, not traps. Release one immediately
            # when its device disappears/yields/drains or its observed runner spills.
            for pin in list(active_model_pins):
                pinned_row = next((r for r in rows if str(r.get("name")) == pin["host"] and int(r.get("gpu") or 0) == pin["gpu"]), None)
                resident = next((m for m in (pinned_row or {}).get("loaded") or []
                                 if fleet_lb.model_key(m.get("name") or m.get("model")) == fleet_lb.model_key(model)), None)
                unavailable = (not pinned_row or pinned_row.get("online") is False or pinned_row.get("yielded")
                               or placement.draining(pin["host"])
                               or (resident is not None and not fleet_placement.spill_free(
                                   resident, placement.setting("spill_tolerance"))))
                if unavailable and pin["kind"] == "daily":
                    fleet_pins.release_pin(placement.conn, pin_id=pin["id"], released_reason="GPU unavailable", now=placement.clock())
                    active_model_pins.remove(pin)
                    placement._decision("route", "release_daily_pin", "GPU unavailable", model, pinned_row)
            for r in rows:
                u = norm(r["url"])
                if explicit_device and explicit_device not in (r.get("name"), r.get("url"), u,
                                                                 f"{r.get('name')}:{r.get('gpu', 0)}"):
                    excluded[r["url"]] = "not the explicitly pinned device"
                elif not explicit_device and active_model_pins and not any(
                        p["host"] == str(r.get("name")) and p["gpu"] == int(r.get("gpu") or 0)
                        for p in active_model_pins):
                    excluded[r["url"]] = "model pinned to another GPU"
                elif placement.draining(r.get("name")):
                    excluded[r["url"]] = "draining"
                elif placement.reservation(str(r.get("name")), int(r.get("gpu") or 0)) and tier != "heavy":
                    excluded[r["url"]] = "reserved for queued heavy work"
                elif r.get("is_self") and ys.get("yielded") and fleet_admission.host_yield_blocks({"yielded": True, "name": r.get("name")}):
                    excluded[r["url"]] = f"yielded to its user ({ys.get('yield_reason') or 'user active'})"
                elif u in failed:
                    excluded[r["url"]] = fleet_admission.ALREADY_FAILED
                elif model and gpu.site_refused(u, model, now):
                    excluded[r["url"]] = "site refused this model recently"
                elif u in down:
                    excluded[r["url"]] = "circuit open (recent failures)"
                else:
                    breaker_key = (str(r.get("name")), int(r.get("gpu") or 0))
                    breaker = placement.breaker_state(*breaker_key)
                    if box.get("placement_probe") == breaker_key:
                        r["_breaker_probe_claimed"] = True
                    elif breaker == "probe" and box.get("placement_probe") is None:
                        placement.breaker_state(*breaker_key, claim_probe=True)
                        box["placement_probe"] = breaker_key
                        r["_breaker_probe_claimed"] = True
                    elif breaker != "closed":
                        excluded[r["url"]] = "tripped"
                if r["url"] in excluded:
                    continue
                if r.get("is_self") and _read_lease():
                    excluded[r["url"]] = "GPU leased for a render"
                elif not gpu._upstream_ok(r["url"], now):
                    excluded[r["url"]] = "cooling down after an upstream error"
                elif not r.get("is_self") and not gpu._serve_probe_ok(r["url"], now):
                    excluded[r["url"]] = "serving port unreachable"
                elif model and size and r.get("vram_total_mb") and r.get("members") is None:
                    resident = next((m for m in r.get("loaded") or []
                                     if fleet_lb.model_key(m.get("name") or m.get("model")) == fleet_lb.model_key(model)), None)
                    resident_ok = bool(resident and fleet_placement.spill_free(
                        resident, placement.setting("spill_tolerance")))
                    if (resident is not None and not resident_ok and isinstance(resident.get("size"), (int, float))
                            and isinstance(resident.get("size_vram"), (int, float))):
                        excluded[r["url"]] = "not-fitting: resident copy spills to CPU"
                        continue
                    if not resident_ok and not r.get("inflight") and r.get("loaded") and all(
                            placement.can_evict(r, str(m.get("name") or m.get("model") or ""), challenger_gain=1.0)
                            for m in r.get("loaded") or []):
                        measured = sum(float(m.get("size_vram") or 0) for m in r.get("loaded") or []) / 1048576.0
                        r["reclaimable_mb"] = min(measured, max(0.0, float(r.get("vram_used_mb") or 0)))
                    ok, why, _need = placement.fit(r, size * 1e9,
                                                   num_ctx=(ctx or {}).get("want", 4096),
                                                   parallel=r.get("num_parallel") or 1,
                                                   kv_type=r.get("kv_type"),
                                                   already_loaded=resident_ok)
                    if not ok:
                        excluded[r["url"]] = why
            policy_choice = None
            # A site controller is a virtual pool: fleet_admission fits the
            # reported member GPUs and selects the context window.  Treating
            # its aggregate row as one physical GPU rejects valid site fits.
            if model and size and not any(r.get("members") is not None and r["url"] not in excluded for r in rows):
                policy_rows = [r for r in rows if r["url"] not in excluded]
                try:
                    policy_choice = placement.choose(
                        policy_rows, model, size * 1e9,
                        num_ctx=(ctx or {}).get("want", 4096),
                        explicit_pin=explicit_device, tier=tier)
                    if policy_choice.device and policy_choice.action in ("route_loaded", "stay_queue"):
                        chosen_url = policy_choice.device.get("url")
                        for r in policy_rows:
                            if r["url"] != chosen_url and not placement._loaded_row(r, model):
                                excluded[r["url"]] = "placement policy: stay with spill-free loaded copy"
                except fleet_placement.PlacementError as exc:
                    box["pin_error"] = str(exc)
            try:
                bad = {norm(u) for u in mstats.excluded_for(model, [norm(r["url"]) for r in rows if r["url"] not in excluded])}
                for r in rows:
                    if norm(r["url"]) in bad:
                        excluded.setdefault(r["url"], "failing this model recently")
            except Exception:
                pass
            exact_host = {norm(u) for u in health.loaded_exact_on(sent_host)} if (health is not None and model) else set()
            exact_site = {norm(u) for u in health.loaded_exact_on(sent_site)} if (health is not None and model) else set()
            loaded_set, other_variant = set(), set()
            for r in rows:
                u = norm(r["url"])
                if u in any_n:
                    # warm only when the exact variant this request sends is resident there
                    hit = u in (exact_site if r.get("members") is not None else exact_host)
                    (loaded_set if hit else other_variant).add(r["url"])
            urls = [r["url"] for r in rows]
            # Match the scheduler's pick to its snapshot row by normalised URL (device
            # candidates strip a trailing slash, the snapshot may not): one host, one entry.
            # The existing admission scheduler owns cold-load band ordering
            # (including configured power ranks and round-robin). Placement
            # overrides that order only for residency/second-copy decisions.
            policy_primary = (policy_choice.device.get("url")
                              if policy_choice and policy_choice.device and policy_choice.action != "cold_load" else None)
            prim = next((r["url"] for r in rows if (policy_primary or primary) and norm(r["url"]) == norm(policy_primary or primary)), None)
            p = fleet_admission.plan(
                rows, model=model, primary=prim, tier=tier, size_gb=size, counts=gpu.inflight_counts(),
                loaded=loaded_set, other_variant=other_variant, waited_s=time.monotonic() - started, excluded=excluded,
                remaining_s=deadline - time.monotonic(), hermes=hermes, primary_cap=primary_cap,
                depth={u: queue.depth(u) for u in urls} if queue is not None else {},
                hold={u: gpu.hold_estimate(u, k["default_hold_s"]) for u in urls},
                oldest={u: gpu.oldest_booking_age(u) for u in urls}, k=k, ctx=ctx,
                resident=_resident_by_url(health, rows))
            if policy_primary:
                preferred = next((item for item in p.choices if norm(item[0]) == norm(policy_primary)), None)
                if preferred:
                    p.choices = [preferred] + [item for item in p.choices if item is not preferred]
                    p.candidates = [preferred[0]] + [u for u in p.candidates if norm(u) != norm(preferred[0])]
            if primary and prim is None and not explicit_device:
                # A pick with no snapshot row at all (e.g. this host's raw Ollama when it is
                # not in fleet_hosts.json) is a distinct host: allowed last, never first.
                p.choices.append((primary, primary_cap))
                p.candidates.append(primary)
            box["plan"] = p
            box["policy_choice"] = policy_choice
            return p.choices
        return choose
    state["fleet_chooser"] = _fleet_chooser

    class _PlanFailed:
        """Stands in for a Plan when the planner itself crashed: no claim about capability."""
        def __init__(self, err):
            self.error, self.report, self.candidates, self.choices = err, {}, [], []
            self.transient, self.permanent_only = [], False   # no claim either way: never "no GPU can run it"

        def why(self):
            return f"fleet planner error ({self.error}); host capability could not be determined"

    def _site_back_soon(plan):
        """URL of a site controller that answered "all PCs busy" for this model moments ago (the short per-model
        memory is still on), else None. Such a site is worth waiting for in the queue: it is not gone."""
        for url, row in (getattr(plan, "report", None) or {}).items():
            if "site refused this model recently" in str((row or {}).get("reason") or ""):
                return url
        return None

    def _fleet_fallback(model, hint, hermes, wait_s=20.0):
        """(url or None, plan) for a request no host can start right now.

        The best capable host by policy (weakest band first, Raider last), busy or
        not, so the request queues fleet-wide instead of getting a 503. None only
        when no host can run the model at all; plan.why() says why per host."""
        gpu = state.get("gpu")
        box: dict = {}
        if gpu is None:
            return None, None
        try:
            _fleet_chooser(model, None, hint, hermes, time.monotonic() + wait_s, None, box)()
        except Exception as exc:
            err = f"{type(exc).__name__}: {exc}"
            print(f"[fleet] fallback plan failed: {err}", flush=True)
            events.log("error", model=model, why=f"fleet planner error: {err}")
            return None, _PlanFailed(err)
        p = box.get("plan")
        return ((p.candidates[0] if p and p.candidates else None), p)

    def _yield_refusal(model, fb_plan):
        """503 for a yielded host when no OTHER host can run the model at all (not merely busy)."""
        nf = _unknown_model_404(model)
        if nf is not None:
            return nf
        st = _yield_status()
        left = max(1, int((st.get("yield_until") or 0) - time.time()))
        why = fb_plan.why() if fb_plan else "no hosts"
        ra = min(left, 30)
        events.log("routing", chosen_upstream="refused", model=model, status=503,
                   scores=fleet_admission.scores(fb_plan) if fb_plan else None,
                   why=(f"host yielded to a human user ({st.get('yield_reason')}, until {st.get('yield_until')}); "
                        f"no other host can run {model}: {why}"))
        return _short_503(model, ra, {"X-Fleet-Yielded": "1"})

    def _hold_on() -> bool:
        """FLEET_HOLD_TRANSIENT (default 1): hold a request whose capable hosts are only temporarily blocked."""
        return os.environ.get("FLEET_HOLD_TRANSIENT", "1").strip() != "0"

    def _held_urls(plan) -> list:
        """Hosts a request with no candidate right now may wait for: blocked only by a temporary reason
        (policy order). This host while IT is yielded does not count: its own user's yield is a refusal
        unless another host is merely blocked."""
        if not _hold_on() or plan is None or getattr(plan, "candidates", None):
            return []
        urls = list(getattr(plan, "transient", None) or [])
        gpu = state.get("gpu")
        if urls and gpu is not None and _yield_status().get("yielded"):
            me = _queue_key(UPSTREAM, gpu.snapshot())
            urls = [u for u in urls if u != me]
        return urls

    def _hold_target(urls):
        gpu = state.get("gpu")
        if gpu is None:
            return urls[0]
        snap = gpu.snapshot()
        yielded = {(h.get("url") or "").rstrip("/") for h in snap if h.get("yielded")}
        # the queue key only names where the wait starts; prefer a host that is not yielded to its user (grants
        # always come from a fresh plan, which never includes a yielded host)
        first = next((u for u in urls if (u or "").rstrip("/") not in yielded), urls[0])
        return UPSTREAM if first == _queue_key(UPSTREAM, snap) else first

    def _hold_retry_after(plan, urls):
        """Seconds until the earliest temporary blocker may lift (a yield expiring, a busy host's estimated
        finish), clamped to 1..30; None when none of them is known."""
        gpu = state.get("gpu")
        if gpu is None or plan is None:
            return None
        now, k = time.time(), fleet_admission.knobs(placement)
        norm = lambda u: (u or "").rstrip("/")
        snap = {norm(h.get("url")): h for h in gpu.snapshot()}
        report = getattr(plan, "report", None) or {}
        vals = []
        for u in urls:
            h, row = snap.get(norm(u)) or {}, (report.get(u) or {})
            until = h.get("yield_until")
            if h.get("yielded") and isinstance(until, (int, float)) and until > now:
                vals.append(until - now)
            elif row.get("inflight"):
                vals.append(max(1.0, gpu.hold_estimate(u, k["default_hold_s"]) - gpu.oldest_booking_age(u)))
        return max(1, min(30, int(min(vals)) + 1)) if vals else None

    def _log_hold(model, plan, urls, wait_s, who=None):
        rep = getattr(plan, "report", None) or {}
        parts = ", ".join(f"{(rep.get(u) or {}).get('name', u)}: {(rep.get(u) or {}).get('reason')}" for u in urls)
        events.log("routing", chosen_upstream="held", model=model, client=who, status=None,
                   scores=fleet_admission.scores(plan),
                   why=f"held: only temporary blockers ({parts}); waiting up to {wait_s:.0f}s")

    def _short_503(model, retry_after, headers=None, absent=False):
        """A one-line 503 for clients that print the body (Zed did, in full); details go to events.db."""
        ra = max(1, int(retry_after))
        name = model or "this model"
        msg = (f"No GPU in the fleet can run {name} right now; retry in {ra} s or use another provider" if absent
               else f"All GPUs that can run {name} are busy or reserved; retry in {ra} s")
        return JSONResponse({"error": msg}, status_code=503, headers={"Retry-After": str(ra), **(headers or {})})

    def _refusal_503(model, plan):
        """The immediate 503 when nothing can start the request: "No GPU in the fleet can run X" only when
        nothing could ever run it (the plan says permanent_only, or there is no plan); otherwise the busy wording
        with a Retry-After from the earliest temporary blocker. FLEET_HOLD_TRANSIENT=0 keeps the old absent
        wording. The busy wording needs the plan to say so (a non-empty `transient`), or a crashed planner
        (_PlanFailed makes no claim: never "no GPU can run it")."""
        if not _hold_on() or plan is None or getattr(plan, "permanent_only", None) is True:
            return _short_503(model, 3, absent=True)
        urls = list(getattr(plan, "transient", None) or [])
        if not urls and not isinstance(plan, _PlanFailed):
            return _short_503(model, 3, absent=True)
        return _short_503(model, (_hold_retry_after(plan, urls) if urls else None) or 3)

    state["hold_helpers"] = {"held_urls": _held_urls, "hold_target": _hold_target,
                             "hold_retry_after": _hold_retry_after, "refusal_503": _refusal_503}

    def _fleet_wide_on() -> bool:
        return fleet_admission.knobs(placement)["enabled"] and hasattr(state.get("queue"), "acquire_any")

    def _self_model_off(model) -> bool:
        """True when fleet/host-models.json disables `model` on THIS front's own machine."""
        if not model:
            return False
        gpu = state.get("gpu")
        name = next((h.get("name") for h in (gpu.snapshot() if gpu else []) if h.get("is_self")), None) or FLEET_SELF_NAME
        return bool(name) and not host_models.model_enabled(name, model)

    def _pick_upstream(model=None, expect_tokens=None, hint=None) -> str | None:
        """_pick_upstream_raw, but never this host's own Ollama for a model host-models.json disables here.

        Every "fail soft to local" / local-wins / warm-pin answer funnels through UPSTREAM, so one guard
        covers them; None is the existing "no host can take it now" result the callers already handle
        (fleet-wide queue or the usual "No GPU in the fleet can run X" 503/404)."""
        target = _pick_upstream_raw(model, expect_tokens=expect_tokens, hint=hint)
        if target == UPSTREAM and _self_model_off(model):
            events.log("routing", chosen_upstream="none", model=model,
                       why="model disabled on this host (host-models.json): not served locally")
            return None
        return target

    def _pick_upstream_raw(model=None, expect_tokens=None, hint=None) -> str | None:
        """Which host's front should answer the next plain request.

        Returns UPSTREAM (this host's raw Ollama, :11435) for local, or the
        best peer FRONT url (:11434) for a remote host — the peer's own
        front then recurses this same decision on its end, so routing never
        needs this host to know the peer's raw-Ollama port.
        
        If a model is specified and some hosts declare they have it, prefers
        hosts that actually carry the model (model-aware routing).
        """
        t0 = time.monotonic()
        gpu = state.get("gpu")
        if os.environ.get("DEVICE_SELECT") == "weakest_capable":
            size = (gpu.model_sizes.get(model) or gpu.model_sizes.get(f"{model}:latest")) if gpu else None
            tier = device_select.infer_tier(model, size, hint)
            best = gpu.pick_host(model=model, tier=tier, hint=hint,
                                 exclude_self=bool(_read_lease()), exclude_urls=set(_EXCLUDE_URLS.get())) if gpu else None
            reason = gpu._last_note if gpu else "no telemetry monitor"
            events.log("routing", chosen_upstream=best or ("queued" if _fleet_wide_on() else "shed"), model=model, tier=tier,
                       why=f"{reason}; tier={tier}" + ("" if best or not _fleet_wide_on() else "; every capable host busy: queueing fleet-wide")
                       + (_yield_exempt_note(best) if best else ""))
            if best is None:
                return None
            return UPSTREAM if any(h.get("is_self") and h.get("url") == best for h in gpu.snapshot()) else best
        if gpu is None:
            events.log("routing", chosen_upstream="local",
                       why="gpu routing disabled (ENABLE_GPU_ROUTE=0)")
            return UPSTREAM
        snap = gpu.snapshot()
        lease = _read_lease()
        if lease:  # this GPU is rendering: route around it
            snap = [h for h in snap if not h.get("is_self")]
        
        # Model-aware routing + smart selection: pick the host that will FINISH
        # the job quickest (history-measured speed, GPU capability, current
        # utilization, link speed over the trailing hour, cold-load cost) —
        # NOT automatically the strongest GPU. pick_host(model=...) does the
        # fit/speed estimate; _warm_host can still pin a recently-used host.
        snap_for_model = _hosts_with_model(model, snap)
        warm_url = _warm_host(model, snap_for_model, gpu.inflight_counts(), state["model_affinity"], time.monotonic())
        excl = set(_EXCLUDE_URLS.get())
        health = state.get("health")
        if health is not None:
            excl |= health.down_urls()
        # a host with user activity is never a candidate: no warm/loaded/pick path may select it
        excl |= {(h.get("url") or "").rstrip("/") for h in snap if fleet_admission.host_yield_blocks(h)}
        excl |= {(h.get("url") or "").rstrip("/") for h in snap if model and gpu.site_refused(h.get("url"), model)}
        # demote hosts that keep failing THIS model (one recovery probe per interval); yielded and
        # circuit-open hosts stay excluded regardless, this only ever removes more hosts
        _viable = [h["url"].rstrip("/") for h in snap_for_model
                   if h.get("online") and not fleet_admission.host_yield_blocks(h) and h["url"].rstrip("/") not in excl]
        excl |= mstats.excluded_for(model, _viable)
        if warm_url and warm_url.rstrip("/") in excl:
            warm_url = None
        loaded_url = None if warm_url else _loaded_pick(model, snap, excl)
        if loaded_url:
            events.log("routing", chosen_upstream=loaded_url, model=model,
                       why="model already loaded there (/api/ps) with a free slot" + _yield_exempt_note(loaded_url))
        best_url = warm_url or loaded_url or gpu.pick_host(
            exclude_self=bool(lease), model=model, exclude_urls=excl or None,
            expect_tokens=(float(expect_tokens)
                           if isinstance(expect_tokens, (int, float)) and expect_tokens > 0
                           else 250.0))
        # Note only reflects THIS request when pick_host actually ran (no warm pin).
        weak_note = "" if warm_url else ((getattr(gpu, "_last_note", "") or "") if gpu is not None else "")
        scores = {h["name"]: h.get("score") for h in snap if h.get("score")}
        if best_url is None:
            events.log("routing", chosen_upstream="local", scores=scores, model=model,
                       why=("gpu leased by " + str(lease.get("holder")) + " but no peer online — failing soft to local") if lease
                       else "no valid candidates (all stale/offline) — failing soft to local")
            return UPSTREAM
        # If the winning host is this machine, use the local raw upstream
        # directly rather than looping back through our own front.
        for h in snap:
            if h["url"] == best_url and h.get("is_self"):
                why = (f"local wins: capacity {h['score']['capacity']} pts "
                       f"(free {h['score']['free_mb']/1024:.1f}GB, util {h['score']['avg_util']}%, "
                       f"max {h['score']['max_temp']}°C) — {h['score'].get('gpu_count', 0)} GPU(s)")
                events.log("routing", chosen_upstream="local",
                           why=why + (("; " + weak_note) if weak_note else "")
                           + ("; reusing recently completed model" if warm_url else "") + _yield_exempt_note(best_url),
                           model=model, route_latency_ms=round((time.monotonic() - t0) * 1000, 1), scores=scores)
                return UPSTREAM
        winner = next((h for h in snap if h["url"] == best_url), {})
        ws = winner.get("score") or {}
        ls = scores.get(socket.gethostname()) or scores.get(FLEET_SELF_NAME or "") or {}
        why = (f"remote wins: {winner.get('name', best_url)} capacity {ws.get('capacity')} pts "
               f"(free {ws.get('free_mb', 0)/1024:.1f}GB, util {ws.get('avg_util')}%, "
               f"max {ws.get('max_temp')}°C) vs local {ls.get('capacity', 'n/a')} pts")
        events.log("routing", chosen_upstream=best_url,
                   why=why + (("; " + weak_note) if weak_note else "")
                   + ("; reusing recently completed model" if warm_url else "") + _yield_exempt_note(best_url),
                   model=model, route_latency_ms=round((time.monotonic() - t0) * 1000, 1), scores=scores)
        return best_url

    async def _run_engine(payload: dict) -> dict:
        """Answer DEFAULT_QUESTIONS about the request's state; return answers."""
        client = state["client"]
        sem = state["sem"]
        st = _last_user_text(payload)
        questions = _load_questions()

        async def one(name: str, qd: dict):
            prompt = build_prompt(qd, st)
            async with sem:
                r = await ollama_first_token(client, JEV_MODEL, prompt)
            return name, score_question(qd, r["top_logprobs"])

        results = await asyncio.gather(*(one(n, q) for n, q in questions.items()))
        return dict(results)

    def _render(answers: dict) -> str:
        """Human+JSON summary an agent reads as the assistant message."""
        lines = []
        for name, a in answers.items():
            if a.get("type") == "noul":
                p = a["noul"]
                lines.append(f"{name}: {'yes' if p >= 0.5 else 'no'} (p={p:.3f})")
            elif a.get("type") == "choice":
                lines.append(f"{name}: {a['choice']} (conf={a['confidence']:.3f})")
            else:
                lines.append(f"{name}: score={a['score']:.3f} (conf={a['confidence']:.3f})")
        return "\n".join(lines) + "\n\n" + json.dumps({"openjev": answers}, ensure_ascii=False)


    async def _strata_chat(payload: dict, want_model: str, stream: bool, openai: bool):
        """Forward a chat payload to the Strata server (OpenAI-compatible)."""
        t0 = time.monotonic()
        if not state.get("client"):
            state["client"] = httpx.AsyncClient(timeout=httpx.Timeout(600.0))
        body = {
            "model": STRATA_MODEL,
            "messages": payload.get("messages", []),
            "stream": bool(stream),
        }
        # tools/tool_choice must pass through or agents get "no tool available" replies
        for k in ("temperature", "top_p", "max_tokens", "stop", "seed", "tools", "tool_choice",
                  "parallel_tool_calls", "response_format", "stream_options"):
            if payload.get(k) is not None:
                body[k] = payload[k]
        # Ollama-style options object -> flat OpenAI fields
        opts = payload.get("options") or {}
        if opts.get("temperature") is not None: body["temperature"] = opts["temperature"]
        if opts.get("top_p") is not None: body["top_p"] = opts["top_p"]
        if opts.get("num_predict") is not None: body["max_tokens"] = opts["num_predict"]
        headers = {"content-type": "application/json"}
        url = f"{STRATA_UPSTREAM}/v1/chat/completions"
        if not stream:
            try:
                r = await state["client"].post(url, json=body, headers=headers)
                r.raise_for_status()
            except Exception as e:
                msg = f"strata server unreachable at {STRATA_UPSTREAM}: {type(e).__name__}"
                if openai:
                    return JSONResponse({"error": {"message": msg, "type": "strata_down"}},
                                        status_code=502)
                return JSONResponse({"error": msg, "model": want_model}, status_code=502)
            data = r.json()
            events.log("request", path="/v1/chat/completions" if openai else "/api/chat",
                       model=want_model, stream=False, chosen_upstream="strata",
                       status=r.status_code,
                       duration_ms=round((time.monotonic() - t0) * 1000, 1))
            if openai:
                data["model"] = want_model
                return JSONResponse(data)
            # OpenAI -> Ollama /api/chat shape
            msg = (data.get("choices") or [{}])[0].get("message", {})
            out_msg = {"role": msg.get("role", "assistant"), "content": msg.get("content") or ""}
            if msg.get("tool_calls"):
                tcs = []
                for tc in msg["tool_calls"]:
                    fn = dict(tc.get("function") or {})
                    if isinstance(fn.get("arguments"), str):
                        try:
                            fn["arguments"] = json.loads(fn["arguments"] or "{}")
                        except ValueError:
                            pass
                    tcs.append({"function": fn})
                out_msg["tool_calls"] = tcs
            return JSONResponse({
                "model": want_model,
                "created_at": "2026-01-01T00:00:00Z",
                "message": out_msg,
                "done": True,
                "done_reason": "stop",
                "total_duration": data.get("usage", {}).get("total_tokens", 0),
            })
        # streaming: re-label chunks so the agent still sees `strata:latest`
        try:
            req = state["client"].build_request("POST", url, json=body, headers=headers)
            resp = await state["client"].send(req, stream=True)
        except Exception as e:
            msg = f"strata server unreachable at {STRATA_UPSTREAM}: {type(e).__name__}"
            return JSONResponse({"error": {"message": msg, "type": "strata_down"}}, status_code=502)

        async def sse():
            try:
                async for chunk in resp.aiter_bytes():
                    yield chunk
            finally:
                events.log("request", path="/v1/chat/completions" if openai else "/api/chat",
                           model=want_model, stream=True, chosen_upstream="strata",
                           status=resp.status_code,
                           duration_ms=round((time.monotonic() - t0) * 1000, 1))

        return StreamingResponse(sse(), status_code=resp.status_code,
                                 media_type=resp.headers.get("content-type", "text/event-stream"),
                                 headers={"x-strata-relabeled": want_model})

    # ------------------------- model discovery ------------------------- #
    _CLOUD_REFUSALS = client_errors.CloudRefusals()
    state["cloud_refusals"] = _CLOUD_REFUSALS

    def _known_model_names() -> list:
        """Every model name any host has listed (online or not), this host's tags, the front's own tags.
        Empty while this host's tag list has not loaded yet (then nothing is called unknown)."""
        local = [m.get("name") or m.get("model") for m in (_TAGS_CACHE.get("models") or []) if isinstance(m, dict)]
        if not local:
            return []
        names = set(n for n in local if n)
        names.update((STRATA_TAG, JEV_TAG, "openjev:latest", "openjev", "jev:latest", "systemone:latest"))
        gpu = state.get("gpu")
        if gpu is not None and not callable(getattr(gpu, "snapshot", None)):
            return []  # no readable fleet view: never call a model unknown on partial data
        for h in (gpu.snapshot() if gpu is not None else []):
            for m in (h.get("models") or []):
                n = m.get("name") if isinstance(m, dict) else m
                if isinstance(n, str) and n:
                    names.add(n)
        try:
            names.update(r["name"] for r in _fleet_tag_rows())
        except Exception:
            pass
        return sorted(names)

    def _unknown_model_404(model):
        """A 404 model_not_found when no host lists `model` at all (instead of a retry-forever 503)."""
        if not isinstance(model, str) or not model:
            return None
        names = _known_model_names()
        if not names or client_errors.known(model, names):
            return None
        events.log("routing", chosen_upstream="refused", model=model, status=404,
                   why=f"model not found: no fleet host lists {model} ({len(names)} names known)")
        return JSONResponse({"error": client_errors.not_found_message(model)}, status_code=404)

    def _llama_only_model(model) -> bool:
        """True when `model` is listed by a llama-server host and by no Ollama host (so /api/* cannot serve it)."""
        gpu = state.get("gpu")
        if gpu is None or not callable(getattr(gpu, "snapshot", None)) or not isinstance(model, str) or not model:
            return False
        key = fleet_lb.model_key(model)
        on_llama = on_other = False
        for h in gpu.snapshot():
            names = {fleet_lb.model_key(m.get("name") if isinstance(m, dict) else m)
                     for m in (gpu_monitor.usable_models(h) or []) if (m.get("name") if isinstance(m, dict) else m)}
            if key in names:
                if h.get("backend") == "llama_server":
                    on_llama = True
                else:
                    on_other = True
        return on_llama and not on_other

    def _llama_api_refusal(model):
        """Clear 400 for an Ollama-API call (/api/chat, /api/generate) naming a llama-server-only model."""
        if not _llama_only_model(model):
            return None
        events.log("routing", chosen_upstream="refused", model=model, status=400,
                   why="model is served by a llama-server host: OpenAI /v1 API only")
        return JSONResponse({"error": f"model {model} is served by a llama-server backend that speaks only the OpenAI API: "
                                      "call POST /v1/chat/completions or /v1/completions, not the Ollama /api/* endpoints"},
                            status_code=400)

    def _fleet_tag_rows() -> list:
        """Models other fleet hosts can serve right now: verified inventories, and
        Medianet PCs' lists under the same rules routing uses (incl. an old
        controller's reported list, when FLEET_ACCEPT_LEGACY_CONTROLLER_INVENTORY=1)."""
        gpu = state.get("gpu")
        if gpu is None:
            return []
        k = fleet_admission.knobs(placement)
        out = {}
        for h in gpu.snapshot():
            if h.get("is_self"):
                continue
            llama = h.get("backend") == "llama_server"
            members = (gpu.state.get(h.get("name")) or {}).get("members")
            lists = []
            if isinstance(members, list):
                for m in members:
                    if isinstance(m, dict) and m.get("online") is True:
                        rows, _src, _why = fleet_admission.member_inventory(m, h.get("models"), k["accept_legacy"])
                        if rows:
                            lists.append(rows)
            else:
                lists.append(gpu_monitor.usable_models(h) or [])
            hkey = h.get("name") or h.get("url")
            for rows in lists:
                for m in rows:
                    name = m.get("name") if isinstance(m, dict) else m
                    if isinstance(name, str) and client_errors.is_cloud(name):
                        continue  # that host is not signed in to ollama.com: do not advertise it
                    if isinstance(name, str) and name.strip() and name not in out:
                        d = m if isinstance(m, dict) else {}
                        out[name] = {"name": name, "model": name, "size": d.get("size") or 0,
                                     "digest": d.get("digest") or "", "modified_at": d.get("modified_at") or "2026-01-01T00:00:00Z",
                                     "details": d.get("details") or {},
                                     **({"backend": "llama_server", "api": "openai-v1"} if llama else {})}
        return list(out.values())

    @app.get("/api/tags")
    async def tags():
        # Keep a snapshot so a slow/500ing upstream cannot stall health checks.
        now = time.monotonic()
        if now - _TAGS_CACHE["ts"] >= _TAGS_TTL:
            async with _TAGS_LOCK:
                if time.monotonic() - _TAGS_CACHE["ts"] >= _TAGS_TTL:
                    timeout = _TAGS_TIMEOUT if _TAGS_CACHE["models"] else _TAGS_SEED_TIMEOUT
                    try:
                        r = await state["client"].get(
                            f"{UPSTREAM}/api/tags", timeout=timeout)
                        r.raise_for_status()
                        fresh = (r.json() or {}).get("models") or []
                        if fresh:
                            _TAGS_CACHE["models"] = fresh
                    except Exception:
                        pass  # keep the last-known-good snapshot
                    _TAGS_CACHE["ts"] = time.monotonic()
        data = {"models": [m for m in _TAGS_CACHE["models"] if not client_errors.is_cloud(m.get("name") or m.get("model"))]}
        models = data["models"]
        try:
            have = {m.get("name") or m.get("model") for m in models}
            for row in _fleet_tag_rows():
                if row["name"] not in have:
                    have.add(row["name"])
                    models.append(row)
        except Exception as exc:
            print(f"[fleet] /api/tags merge failed: {type(exc).__name__}: {exc}", flush=True)
        if not any((m.get("name") or m.get("model")) == STRATA_TAG for m in models):
            models.append({
                "name": STRATA_TAG,
                "model": STRATA_TAG,
                "modified_at": "2026-01-01T00:00:00Z",
                "size": 0,
                "digest": "strata0big0model0server",
                "details": {"family": "strata", "parameter_size": "125B-moe",
                            "quantization_level": "gsq-rco"},
            })
        if not any((m.get("name") or m.get("model")) == JEV_TAG for m in models):
            models.append({
                "name": JEV_TAG,
                "model": JEV_TAG,
                "modified_at": "2026-01-01T00:00:00Z",
                "size": 0,
                "digest": "openjev0system0one0decision0engine",
                "details": {"family": "openjev", "parameter_size": f"backed by {JEV_MODEL}",
                            "quantization_level": "system-one"},
            })
        data["models"] = models
        return JSONResponse(data)

    @app.get("/v1/models")
    async def v1_models():
        out = []
        try:
            r = await state["client"].get(f"{UPSTREAM}/v1/models")
            out = (r.json() or {}).get("data", []) or []
        except Exception:
            pass
        out = [m for m in out if not client_errors.is_cloud(m.get("id"))]
        ids = {m.get("id") for m in out}
        try:
            # Same fleet models /api/tags merges (verified inventories, routable Medianet PC lists):
            # only names a host really lists, nothing invented.
            for row in _fleet_tag_rows():
                if row["name"] not in ids:
                    ids.add(row["name"])
                    out.append({"id": row["name"], "object": "model", "created": 1767225600, "owned_by": "fleet",
                                **({"backend": row["backend"]} if row.get("backend") else {})})
        except Exception as exc:
            print(f"[fleet] /v1/models merge failed: {type(exc).__name__}: {exc}", flush=True)
        out.append({"id": STRATA_TAG, "object": "model", "created": 1767225600, "owned_by": "strata"})
        for alias in ("openjev:latest", "openjev", "jev:latest", "systemone:latest"):
            if alias not in ids:
                out.append({"id": alias, "object": "model", "created": 1767225600, "owned_by": "openjev"})
        return {"object": "list", "data": out}

    _SHOW_CACHE: dict = {}
    state["show_cache"] = _SHOW_CACHE

    def _show_host_label(url: str) -> str:
        """The host NAME for X-Fleet-Show-Host; a peer URL (internal topology) is never exposed."""
        if url == UPSTREAM:
            return "local"
        gpu = state.get("gpu")
        u = (url or "").rstrip("/")
        for h in (gpu.snapshot() if gpu is not None else []):
            if (h.get("url") or "").rstrip("/") == u and h.get("name"):
                return str(h["name"])
        return "peer"

    def _show_cache_put(key, value, ttl: float) -> None:
        """Bounded cache: drop expired entries, then the oldest ones beyond FLEET_SHOW_CACHE_MAX."""
        now = time.monotonic()
        for k in [k for k, v in _SHOW_CACHE.items() if now - v[0] >= ttl]:
            _SHOW_CACHE.pop(k, None)
        limit = max(1, int(os.environ.get("FLEET_SHOW_CACHE_MAX", "256") or 256))
        _SHOW_CACHE[key] = value
        while len(_SHOW_CACHE) > limit:
            _SHOW_CACHE.pop(min(_SHOW_CACHE, key=lambda k: _SHOW_CACHE[k][0]), None)
    state["show_cache_put"] = _show_cache_put

    def _show_targets(model: str) -> list:
        """Where to ask /api/show for the model: hosts whose inventory lists it (the same lists routing
        uses: verified host inventories, routable Medianet PC lists), least busy first, and this
        host's own Ollama last and only when its own tags list the model (or are not known yet)."""
        key = fleet_lb.model_key(model)
        gpu, health = state.get("gpu"), state.get("health")
        peers = []
        if gpu is not None and key:
            down = {(u or "").rstrip("/") for u in (health.down_urls() if health is not None else set())}
            counts = gpu.inflight_counts()
            k = fleet_admission.knobs(placement)
            for h in gpu.snapshot():
                url = h.get("url")
                if (not url or h.get("is_self") or h.get("online") is False or url.rstrip("/") in down
                        or (gpu.host_cfg(url) or {}).get("route") is False):
                    continue
                members = (gpu.state.get(h.get("name")) or {}).get("members")
                if isinstance(members, list):
                    names = set()
                    for m in members:
                        if isinstance(m, dict) and m.get("online") is True:
                            rows, _src, _why = fleet_admission.member_inventory(m, h.get("models"), k["accept_legacy"])
                            names |= fleet_admission._names(rows)
                else:
                    names = fleet_admission._names(gpu_monitor.usable_models(h) or [])
                if key in names:
                    cap = _target_cap(gpu, url)
                    peers.append((counts.get(url, 0) / cap if cap > 0 else 0.0, h.get("name") or url, url))
        own_rows = [m for m in _TAGS_CACHE["models"] if isinstance(m, dict)]
        own = {fleet_lb.model_key(m.get("name") or m.get("model")) for m in own_rows}
        out = [u for _load, _name, u in sorted(peers)]
        if key in own or not own_rows or not out:
            out.append(UPSTREAM)
        return out

    async def _fleet_show(payload: dict, hop: bool):
        name = payload.get("model") or payload.get("name") or ""
        if _is_jev_model(name):
            return JSONResponse({
                "license": "MIT",
                "modelfile": f"# OpenJev System One, backed by {JEV_MODEL}",
                "details": {"family": "openjev", "parameter_size": f"backed by {JEV_MODEL}",
                            "quantization_level": "system-one"},
                "capabilities": ["completion"],
            })
        ttl = float(os.environ.get("FLEET_SHOW_CACHE_S", "60") or 0)
        ck = (name, bool(payload.get("verbose")))
        hit = _SHOW_CACHE.get(ck)
        if hit and time.monotonic() - hit[0] < ttl:
            return Response(hit[1], media_type="application/json", headers={"X-Fleet-Show-Host": hit[2]})
        # A request another front forwarded here is answered by this host's own Ollama only (no loops).
        targets = [UPSTREAM] if hop else _show_targets(name)
        last = (404, json.dumps({"error": f"model '{name}' not found on any fleet host"}).encode())
        for url in targets:
            try:
                r = await state["client"].post(f"{url.rstrip('/')}/api/show", json=payload, headers={HOP_HEADER: "1"},
                                               timeout=float(os.environ.get("FLEET_SHOW_TIMEOUT_S", "10")))
            except Exception as exc:
                last = (502, json.dumps({"error": f"/api/show failed on {url}: {type(exc).__name__}"}).encode())
                continue
            if r.status_code == 200:
                label = _show_host_label(url)
                if ttl > 0:
                    _show_cache_put(ck, (time.monotonic(), r.content, label), ttl)
                return Response(r.content, media_type="application/json", headers={"X-Fleet-Show-Host": label})
            last = (r.status_code, r.content)
        return Response(last[1], status_code=last[0], media_type="application/json")

    @app.post("/api/show")
    async def show_post(request: Request):
        try:
            payload = json.loads(await request.body() or b"{}")
        except ValueError:
            return JSONResponse({"error": "invalid JSON body"}, status_code=400)
        if not isinstance(payload, dict):
            return JSONResponse({"error": "invalid JSON body"}, status_code=400)
        return await _fleet_show(payload, bool(request.headers.get(HOP_HEADER)))

    @app.get("/api/show")
    async def show(request: Request, name: str = ""):
        return await _fleet_show({"model": name}, bool(request.headers.get(HOP_HEADER)))

    @app.get("/api/version")
    async def version():
        try:
            r = await state["client"].get(f"{UPSTREAM}/api/version")
            return r.json()
        except Exception:
            return {"version": "openjev-front"}

    # ------------------------- engine, as a model ------------------------- #
    def _chat_reply(answers: dict, model_echo: str, stream: bool, openai: bool):
        content = _render(answers)
        if stream:
            if openai:
                def gen():
                    yield ("data: " + json.dumps({
                        "id": "chatcmpl-openjev", "object": "chat.completion.chunk",
                        "created": 1767225600, "model": model_echo,
                        "choices": [{"index": 0, "delta": {"role": "assistant", "content": content},
                                     "finish_reason": None}],
                    }) + "\n\n").encode()
                    yield ("data: " + json.dumps({
                        "id": "chatcmpl-openjev", "object": "chat.completion.chunk",
                        "created": 1767225600, "model": model_echo,
                        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                    }) + "\n\n").encode()
                    yield b"data: [DONE]\n\n"
                return StreamingResponse(gen(), media_type="text/event-stream")
            def gen2():
                yield (json.dumps({"model": JEV_TAG, "created_at": "2026-01-01T00:00:00Z",
                                   "message": {"role": "assistant", "content": content},
                                   "done": False}) + "\n").encode()
                yield (json.dumps({"model": JEV_TAG, "created_at": "2026-01-01T00:00:00Z",
                                   "message": {"role": "assistant", "content": ""},
                                   "done": True, "done_reason": "stop"}) + "\n").encode()
            return StreamingResponse(gen2(), media_type="application/x-ndjson")
        if openai:
            return JSONResponse({
                "id": "chatcmpl-openjev", "object": "chat.completion", "created": 1767225600,
                "model": model_echo,
                "choices": [{"index": 0, "message": {"role": "assistant", "content": content},
                             "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
            })
        return JSONResponse({
            "model": JEV_TAG, "created_at": "2026-01-01T00:00:00Z",
            "message": {"role": "assistant", "content": content}, "done": True,
            "done_reason": "stop",
        })

    @app.post("/api/chat")
    async def api_chat(request: Request):
        payload = await request.json()
        if _is_strata_model(payload.get("model")):
            return await _strata_chat(payload, STRATA_TAG, bool(payload.get("stream")), openai=False)
        if _is_jev_model(payload.get("model")):
            answers = await _run_engine(payload)
            return _chat_reply(answers, JEV_TAG, bool(payload.get("stream")), openai=False)
        refusal = _llama_api_refusal(payload.get("model"))
        if refusal is not None:
            return refusal
        return await _proxy(request)

    @app.post("/gpu/diagnostic/generate")
    async def pinned_diagnostic(request: Request):
        import hmac
        token = os.environ.get("FLEET_DIAGNOSTIC_TOKEN", "")
        supplied = request.headers.get("x-fleet-diagnostic-token", "")
        if not token or not hmac.compare_digest(token, supplied):
            return JSONResponse({"error": "unauthorized diagnostic"}, status_code=403)
        payload = await request.json()
        request.state.pinned_diagnostic = True
        request.state.manual_diagnostic = payload.get("manual") is True
        return await _proxy_once(request)

    @app.post("/api/generate")
    async def api_generate(request: Request):
        payload = await request.json()
        if _is_strata_model(payload.get("model")):
            if not payload.get("messages") and payload.get("prompt") is not None:
                payload = dict(payload)
                payload["messages"] = [{"role": "user", "content": payload["prompt"]}]
            return await _strata_chat(payload, STRATA_TAG, bool(payload.get("stream")), openai=False)
        if _is_jev_model(payload.get("model")):
            answers = await _run_engine(payload)
            return _chat_reply(answers, JEV_TAG, bool(payload.get("stream")), openai=False)
        refusal = _llama_api_refusal(payload.get("model"))
        if refusal is not None:
            return refusal
        return await _proxy(request)

    @app.post("/v1/chat/completions")
    async def v1_chat(request: Request):
        payload = await request.json()
        if _is_strata_model(payload.get("model")):
            return await _strata_chat(payload, payload.get("model"), bool(payload.get("stream")), openai=True)
        if _is_jev_model(payload.get("model")):
            answers = await _run_engine(payload)
            return _chat_reply(answers, payload.get("model"), bool(payload.get("stream")), openai=True)
        return await _proxy(request)

    @app.post("/v1/systemone")
    async def v1_systemone(request: Request):
        """OpenJev-native: full {state, model, questions} answered by the engine.

        If the body names a real upstream decision model (e.g. clef, clef-flash
        — Ollama's own decision-capable models), pass it straight through
        so Ollama's native /v1/systemone answers it. Only a model absent from
        the alias set falls back to this engine."""
        payload = await request.json()
        if payload.get("model") and not _is_jev_model(payload.get("model")):
            return await _proxy(request)
        state_in = payload.get("state", "")
        questions = payload.get("questions") or _load_questions()
        client = state["client"]
        sem = state["sem"]

        async def one(name: str, qd: dict):
            prompt = build_prompt(qd, state_in)
            async with sem:
                r = await ollama_first_token(client, JEV_MODEL, prompt)
            return name, score_question(qd, r["top_logprobs"]), r["usage"]

        results = await asyncio.gather(*(one(n, q) for n, q in questions.items()))
        answers = {n: a for n, a, _ in results}
        return {
            "model": "openjev-0.1",
            "answers": answers,
            "usage": {"input_tokens": sum(u["input"] for _, _, u in results),
                      "output_tokens": sum(u["output"] for _, _, u in results)},
        }

    @app.get("/favicon.svg", include_in_schema=False)
    async def favicon():
        path = Path(__file__).resolve().parent / "favicon.svg"
        if path.exists():
            return FileResponse(path, media_type="image/svg+xml")
        return Response(status_code=404)

    ICON_NAMES = {"favicon.ico", "favicon-16.png", "favicon-32.png", "apple-touch-icon.png", "icon-192.png", "icon-512.png", "maskable-512.png", "icon.svg", "icon-small.svg", "maskable.svg", "apple-touch-icon.svg", "manifest.webmanifest", "head-links.html"}

    @app.get("/icons/{name}", include_in_schema=False)
    async def icon_asset(name: str):
        if name not in ICON_NAMES:
            return Response(status_code=404)
        path = Path(__file__).resolve().parent / "icons" / name
        types = {".ico": "image/x-icon", ".png": "image/png", ".svg": "image/svg+xml", ".webmanifest": "application/manifest+json", ".html": "text/html"}
        return FileResponse(path, media_type=types[path.suffix]) if path.is_file() else Response(status_code=404)

    @app.get("/manifest.webmanifest", include_in_schema=False)
    async def icon_manifest():
        return await icon_asset("manifest.webmanifest")

    def _fleet_view() -> dict:
        gpu, health, queue = state.get("gpu"), state.get("health"), state.get("queue")
        base = {"upstream": UPSTREAM, "jev_tag": JEV_TAG, "routing_policy": "fair-priority-queue-v2",
                "selection_counts": dict(getattr(gpu, "selection_counts", {}))}
        if gpu is None or health is None or queue is None:
            return {**base, "status": "ok", "routing": "disabled (local only)", "hosts": [], "queue": None}
        counts = gpu.inflight_counts()
        cfg = {(h.get("url") or "").rstrip("/"): h for h in gpu.hosts.load()}
        hosts = []
        for row in health.snapshot():
            c = cfg.get(row["url"], {})
            row.update(inflight=counts.get(row["url"], 0), slots=_target_cap(gpu, row["url"]),
                       queued=queue.depth(row["url"]), route=c.get("route", True) is not False,
                       secondary=bool(c.get("secondary")))
            hosts.append(row)
        up = [h for h in hosts if h["state"] != "down"]
        status = "ok" if len(up) == len(hosts) else ("degraded" if up else "down")
        return {**base, "status": status, "hosts_up": len(up), "hosts_total": len(hosts),
                "hosts": hosts, "queue": queue.snapshot()}

    @app.get("/health")
    async def health():
        view = _fleet_view()
        q = view.get("queue") or {}
        body = {k: view[k] for k in ("status", "upstream", "jev_tag", "routing_policy")}
        body.update(hosts={h["name"] or h["url"]: {"state": h["state"], "inflight": h["inflight"],
                                                   "slots": h["slots"], "queued": h["queued"]}
                           for h in view.get("hosts") or []},
                    queue_depth=q.get("depth", 0))
        return JSONResponse(body, status_code=503 if view["status"] == "down" else 200)

    @app.get("/status")
    async def fleet_status():
        view = _fleet_view()
        view["config"] = {**fleet_lb.effective_settings(),
                          "JEV_QUEUE_MAX_WAIT": _proxy_queue_wait(),
                          "JEV_V1_MAX_WAIT": os.environ.get("JEV_V1_MAX_WAIT", "20"),
                          "JEV_BUSY_RETRY_AFTER": _proxy_busy_retry_after(),
                          "JEV_PROXY_READ_TIMEOUT (first byte, non-inference)": _proxy_read_timeout(),
                          "FLEET_REQUEST_MAX_S (inference, end to end)": _request_max_s(),
                          "FLEET_CF_KEEPALIVE": cf_keepalive.mode(),
                          "FLEET_CF_KEEPALIVE_S": cf_keepalive.interval(),
                          "FLEET_MAX_REQ_SECONDS": float(os.environ.get("FLEET_MAX_REQ_SECONDS", "120"))}
        return view

    @app.get("/metrics")
    async def fleet_metrics():
        return await fleet_status()

    @app.get("/gpu/stats/models")
    async def gpu_stats_models(model: str = "", host: str = ""):
        """Per model x host routing stats: time-decayed success rate (2 h half-life, 24 h window), counts,
        demotion state and next recovery probe, TTFT / tok-s medians. Read-only, in-memory (rebuilt from
        the events DB at start)."""
        g = state.get("gpu")
        _snap = g.snapshot() if g else []
        _names = {h["url"].rstrip("/"): h["name"] for h in _snap if h.get("url")}
        _me = next((h["name"] for h in _snap if h.get("is_self")), "local")
        out = mstats.snapshot(lambda u: _names.get((u or "").rstrip("/"), _me if u in ("", "local", UPSTREAM) else u))
        if model:
            mk = _ms._model_key(model)
            out["pairs"] = [r for r in out["pairs"] if r["model"] == mk]
        if host:
            out["pairs"] = [r for r in out["pairs"] if host in (r["host"], r["url"])]
        return out

    @app.get("/gpu/status")
    async def gpu_status():
        """Raw local GPU snapshot — what a peer front polls to route traffic here."""
        gpus = await read_local_gpus()
        models = None
        try:
            tags = (await state["client"].get(f"{UPSTREAM}/api/tags")).json()
            models = [{"name": m.get("name"), "size": m.get("size"), "digest": m.get("digest")}
                      for m in (tags.get("models") or []) if m.get("name")]
        except Exception:
            models = None  # local Ollama down: routing treats us as declarable-any
        return {"host": socket.gethostname(), "gpus": gpus, "leased": bool(_read_lease()),
                "models": models, "num_parallel": reported_num_parallel(),
                "draining": placement.draining(FLEET_SELF_NAME or socket.gethostname()), **_yield_status()}

    @app.get("/gpu/lease")
    async def gpu_lease_get():
        return {"lease": _read_lease()}

    @app.post("/gpu/lease")
    async def gpu_lease_take(req: Request):
        """Take or renew the local GPU lease: {holder, seconds}. Loopback only. Unloads local models."""
        if not _is_loopback(req):
            return JSONResponse({"ok": False, "error": "lease is local-only"}, status_code=403)
        body = await req.json()
        holder = str(body.get("holder") or "").strip()
        seconds = min(max(int(body.get("seconds") or 600), 30), GPU_LEASE_MAX_S)
        cur = _read_lease()
        if not holder:
            return JSONResponse({"ok": False, "error": "holder required"}, status_code=400)
        if cur and cur.get("holder") != holder:
            return JSONResponse({"ok": False, "error": "gpu leased", "lease": cur}, status_code=409)
        lease = {"holder": holder, "until": time.time() + seconds, "since": (cur or {}).get("since", time.time())}
        GPU_LEASE_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = GPU_LEASE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(lease))
        tmp.replace(GPU_LEASE_FILE)
        unloaded = []
        try:  # every take AND renewal: evict whatever local Ollama holds
            ps = (await state["client"].get(f"{UPSTREAM}/api/ps")).json().get("models") or []
            for m in ps:
                await state["client"].post(f"{UPSTREAM}/api/generate", json={"model": m["name"], "keep_alive": 0})
                unloaded.append(m["name"])
        except (httpx.HTTPError, ValueError) as e:
            events.log("gpu_lease", detail=f"unload failed: {e}")
        if not cur or unloaded:
            events.log("gpu_lease", detail=f"{holder} {'took' if not cur else 'renewed'} the GPU for {seconds}s; unloaded {unloaded}")
        return {"ok": True, "lease": lease, "unloaded": unloaded}

    @app.delete("/gpu/lease")
    async def gpu_lease_release(req: Request, holder: str = ""):
        if not _is_loopback(req):
            return JSONResponse({"ok": False, "error": "lease is local-only"}, status_code=403)
        cur = _read_lease()
        if cur and cur.get("holder") != holder:
            return JSONResponse({"ok": False, "error": "held by another job", "lease": cur}, status_code=409)
        GPU_LEASE_FILE.unlink(missing_ok=True)
        if cur:
            events.log("gpu_lease", detail=f"{holder} released the GPU")
        return {"ok": True}

    @app.get("/gpu/tasks")
    async def gpu_tasks():
        """Delegated background tasks registry (agents write agent_tasks.json)."""
        path = Path(__file__).resolve().parent / "fleet" / "agent_tasks.json"
        try:
            return json.loads(path.read_text())
        except Exception:
            return {"tasks": []}

    @app.post("/gpu/ingest")
    async def gpu_ingest(req: Request):
        """Push-mode ingestion: a remote agent POSTs {host_name, gpus, token, models}.

        Used by out-of-LAN fleet members that the hub cannot poll. Sample is
        fed into the same FleetMonitor state as polled hosts, so routing,
        history and the dashboard need no changes. Token auth: the registry
        entry's `token` field (hft-...) must match. models is optional: a valid
        list replaces the host's list and is stamped with the agent's own
        provenance (model_inventory_source / _status / _age_s / _at, the age
        converted to a hub-clock collection time and never in the future).
        A malformed list is stored as unavailable; a heartbeat with no inventory
        fields keeps the last list with its ORIGINAL collection time so it ages
        out. Routing ignores lists older than SERVER_INVENTORY_MAX_AGE_S.
        """
        gpu = state.get("gpu")
        try:
            body = await req.json()
        except Exception:
            return JSONResponse({"ok": False, "error": "invalid json"}, status_code=400)
        name = (body.get("host_name") or "").strip()
        token = (body.get("token") or "").strip()
        gpus = body.get("gpus")
        models = body.get("models")  # optional: list of {name, size, details, ...}
        if not name or not isinstance(gpus, list):
            return JSONResponse({"ok": False, "error": "host_name and gpus[] required"}, status_code=400)
        if not gpu:
            return JSONResponse({"ok": False, "error": "routing disabled on hub"}, status_code=503)
        reg = next((h for h in gpu.hosts.load() if h.get("name") == name), None)
        if reg is None:
            return JSONResponse({"ok": False, "error": "unknown host"}, status_code=404)
        expected = (reg.get("token") or "").strip()
        if not expected or token != expected:
            return JSONResponse({"ok": False, "error": "invalid token"}, status_code=401)
        ok = gpu.ingest_sample(name, gpus, models,
                               telemetry={k: body.get(k) for k in ("cpu_pct", "ram_used_mb", "ram_total_mb", "num_parallel")},
                               yielded={"yielded": body.get("yielded"), "yield_until": body.get("yield_until"),
                                        "yield_reason": body.get("yield_reason")} if "yielded" in body else None,
                               inventory=inventory_report(body))
        if ok:
            # Push-mode hosts report every few seconds; logging each heartbeat
            # would flood the event log (and the dashboard's events pane) with
            # payload-free rows. One audit line per host per 5 minutes is enough.
            last = _ingest_logged.get(name, 0.0)
            if time.time() - last >= 300.0:
                _ingest_logged[name] = time.time()
                events.log("gpu_ingest", detail=f"{name} pushed {len(gpus)} gpu(s)" + (f" + {len(models)} model(s)" if models else ""))
            if not body.get("relayed"):
                # Relay this push to every OTHER front in the registry so the
                # whole fleet (not just this hub) routes with live push-host
                # data. Marked `relayed` so peers never re-relay (no loops).
                async def _relay_push():
                    for reg in gpu.hosts.load():
                        if reg.get("name") == name or gpu._is_self(reg):
                            continue
                        u = (reg.get("url") or "").rstrip("/")
                        if not u:
                            continue
                        try:
                            await asyncio.wait_for(
                                state["client"].post(f"{u}/gpu/ingest", json={**body, "relayed": 1}),
                                timeout=4.0)
                        except Exception:
                            pass  # relay is best-effort; sender already served
                asyncio.create_task(_relay_push())
        return JSONResponse({"ok": ok, "next_s": GPU_POLL_INTERVAL if ok else None},
                            status_code=(200 if ok else 400))

    @app.get("/gpu/fleet")
    async def gpu_fleet():
        """Agent/human-facing view of every host in fleet_hosts.json and current routing."""
        gpu = state.get("gpu")
        if gpu is None:
            local_gpus = await read_local_gpus()
            return {"routing_enabled": False,
                    "hosts": [{"name": socket.gethostname(), "url": None, "is_self": True,
                                "online": True, "last_seen_s_ago": 0, "gpus": local_gpus,
                                "score": None}],
                    "would_route_to": None}
        names = gpu.url_to_name()
        return {
            "routing_enabled": True,
            "hosts": gpu.snapshot(),
            "would_route_to": gpu.pick_host(preview=True),
            "selection_counts": dict(gpu.selection_counts),
            "queue": [
                {**q, "name": names.get(q["url"], q["url"])}
                for q in gpu.queue_snapshot()
            ],
        }

    @app.get("/gpu/history")
    async def gpu_history():
        """Server-side 10-min GPU memory-usage history — keeps recording with the page closed."""
        gpu = state.get("gpu")
        if gpu is None:
            return {"window_s": 600, "series": {}}
        return store.history()

    @app.get("/gpu/dashboard")
    async def gpu_dashboard():
        """Live HTML page: every fleet host, online/offline, GPUs, utilization."""
        return HTMLResponse(DASHBOARD_HTML, headers={"Cache-Control": "no-store"})  # a restart must never leave a stale page open

    # ------------------------------------------------------------ dashboard data (read-only)
    from dashboard_api import DashboardData, perf_summary
    dash = DashboardData(events.db_path)

    @app.get("/gpu", include_in_schema=False)
    async def gpu_page():
        return HTMLResponse(DASHBOARD_HTML, headers={"Cache-Control": "no-store"})  # a restart must never leave a stale page open

    @app.get("/gpu/design", include_in_schema=False)
    async def gpu_design():
        from dashboard_design import style_guide_html
        return HTMLResponse(style_guide_html())

    def _dash_name_of():
        gpu = state.get("gpu")
        snap = gpu.snapshot() if gpu else []
        names = {(h.get("url") or "").rstrip("/"): h.get("name") for h in (gpu.hosts.load() if gpu else [])
                 if h.get("url") and h.get("name")}
        names.update({h["url"]: h["name"] for h in snap if h.get("url")})
        self_name = next((h["name"] for h in snap if h.get("is_self")), "local")

        def name_of(u):
            u = (u or "").rstrip("/")
            if not u or u == "local" or u == UPSTREAM:
                return self_name
            return names.get(u, u)
        return name_of

    async def _dash_hosts(view: dict) -> list:
        gpu = state.get("gpu")
        snap = {h["url"]: h for h in (gpu.snapshot() if gpu else [])}
        cfg = {(h.get("url") or "").rstrip("/"): h for h in (gpu.hosts.load() if gpu else [])}
        targets = [(u, UPSTREAM if (snap.get(u) or {}).get("is_self") else u) for u in cfg if u]
        ps = await dash.loaded_models(state["client"], targets) if targets else {}
        qby = ((view.get("queue") or {}).get("by_host") or {})
        hosts = []
        for row in view.get("hosts") or []:
            u = row["url"]
            s = snap.get(u, {})
            c = cfg.get(u, {})
            hosts.append({**row, **{k: s.get(k) for k in ("mode", "is_self", "online", "last_seen_s_ago",
                                                          "gpus", "score", "leased", "yielded", "cpu_pct", "ram_used_mb", "ram_total_mb",
                                                          "yield_until", "yield_reason")},
                          "models_count": len(s.get("models") or []),
                          "model_names": sorted({m.get("name") for m in (s.get("models") or [])
                                                 if isinstance(m, dict) and m.get("name")}),
                          "max_model_gb": c.get("max_model_gb"),
                          "dynamic": bool(c.get("dynamic")), "tunnel": bool(c.get("tunnel")),
                          "gpu_index": c.get("gpu_index"), "machine": c.get("machine"),
                          "queue": qby.get(u) or {"depth": 0, "by_priority": {}, "oldest_wait_s": 0.0},
                          "loaded": ps.get(u),
                          "perf": perf_summary(gpu.perf, u) if gpu else {}})
        return hosts

    @app.get("/gpu/overview")
    async def gpu_overview():
        """One read-only payload for the dashboard: hosts (state, GPUs, loaded models, slots,
        queue by priority, TTFT/tok-s), fleet queue counters and cached 15 min / 24 h stats.
        Never calls pick_host() (that would move routing stickiness)."""
        view = _fleet_view()
        stats_task = asyncio.ensure_future(asyncio.to_thread(dash.stats, _dash_name_of()))
        hosts = await _dash_hosts(view)
        try:
            stats = await asyncio.wait_for(stats_task, timeout=8)
        except Exception as exc:
            stats = {"error": type(exc).__name__}
        q = view.get("queue") or {}
        queue = {k: q.get(k) for k in ("depth", "counters", "wait_s_last_500", "limits")}
        queue["clients_waiting"] = len(q.get("clients_waiting") or [])
        return {"ts": time.time(), "status": view.get("status"), "hosts_up": view.get("hosts_up"),
                "hosts_total": view.get("hosts_total"), "routing_policy": view.get("routing_policy"),
                "hosts": hosts, "queue": queue, "stats": stats, "page_build": PAGE_BUILD}

    @app.get("/gpu/metrics/toks")
    async def gpu_metrics_toks(hours: str = "24"):
        """Average measured tok/s across devices running now, plus a gap-aware history."""
        import fleet_toks_metrics
        try:
            hours = int(hours)
        except (TypeError, ValueError):
            hours = None
        if hours not in fleet_toks_metrics.HOURS_ALLOWED:
            return JSONResponse({"error": "hours must be one of 1, 6, 24, 168"}, status_code=400)
        try:
            gpu = state.get("gpu")
            hosts, seen_hosts = [], set()
            for source in ((gpu.hosts.load() if gpu else []), (gpu.snapshot() if gpu else [])):
                for h in source or []:
                    url = (h.get("url") or "").rstrip("/")
                    name = h.get("name")
                    key = (url, name)
                    if not url or not name or key in seen_hosts:
                        continue
                    seen_hosts.add(key)
                    hosts.append({"name": name, "url": url, "device_id": h.get("device_id"),
                                  "kind": h.get("kind") or h.get("role")})
            try:
                inventory = await device_inventory()
                devices_now = inventory.get("devices") or []
            except Exception:
                devices_now = []
            data = await asyncio.to_thread(fleet_toks_metrics.load, events.db_path, hosts,
                                           devices_now, hours)
            return JSONResponse(data)
        except Exception as exc:
            return JSONResponse({"error": type(exc).__name__}, status_code=500)

    @app.get("/gpu/nodes")
    async def gpu_nodes():
        """Every server connected to the fleet: home GPU hosts (router view), site controllers from the
        hub registry (FLEET_ROLE=hub) and the PCs behind each site (tunnel state frames). Read-only, no tokens."""
        from dashboard_api import build_nodes
        hosts = await _dash_hosts(_fleet_view())
        return build_nodes(hosts, getattr(app.state, "fleet", None), getattr(app.state, "tunnels", None))

    import device_tests
    import device_history

    async def device_inventory():
        if staging:
            data = await source.inventory(state["client"])
            last_tested = store.last_tested()
            for device in data["devices"]:
                device["last_tested_at"] = last_tested.get(device["id"])
            store.inventory(data)
            return data
        gpu = state.get("gpu")
        hosts = gpu.snapshot() if gpu else []
        cfg = {h["name"]: h for h in (gpu.hosts.load() if gpu else [])}
        for h in hosts:
            h["machine"] = cfg.get(h["name"], {}).get("machine")
            sample = gpu.state.get(h["name"], {})
            h["heartbeat_at"] = sample.get("ts")
            activity = (_yield_status() if h.get("is_self") else sample).get("user_active")
            h["user_active"] = activity if isinstance(activity, bool) else h.get("yielded")
        known = {h["name"] for h in hosts}
        hosts += [{"name": h["name"], "url": h.get("url")} for h in (gpu.hosts.load() if gpu else []) if h["name"] not in known]
        nodes = await gpu_nodes()
        sessions = getattr(getattr(app.state, "tunnels", None), "sessions", {})
        activity = {h["name"]: h.get("inflight") for h in nodes.get("home", [])}
        hosts = [{**h, "inflight": activity.get(h["name"])} for h in hosts]
        stats = store.latest()
        for h in hosts:
            latest = next((r for r in stats if r.get('selected', {}).get('device') == (h.get('device_id') or 'server:' + h['name'])), {})
            h['tokens_per_s'] = latest.get('tokens_per_s')
            h['last_error'] = (latest.get('error') or {}).get('message')
        data = device_tests.inventory(hosts, nodes, sessions)
        outcomes = await asyncio.to_thread(dash.gpu_outcomes, data["devices"], nodes.get("home", []), _dash_name_of())
        last_tested = store.last_tested()
        for device in data["devices"]:
            device["last_tested_at"] = last_tested.get(device["id"])
            for g in device["gpus"]:
                g["outcomes"] = outcomes.get(device["id"], {}).get(str(g["index"]))
        store.inventory(data)
        return data

    @app.on_event("startup")
    async def start_inventory_recording():
        async def record():
            while True:
                try:
                    await device_inventory()
                except Exception:
                    __import__("logging").getLogger(__name__).exception("Inventory persistence failed")
                await asyncio.sleep(10)
        state['inventory_recorder'] = asyncio.create_task(record())

    @app.on_event("shutdown")
    async def stop_inventory_recording():
        task = state.get('inventory_recorder')
        if task:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    @app.get("/gpu/devices")
    async def gpu_devices():
        return await device_inventory()

    @app.get("/gpu/devices/{device_id}/history")
    async def gpu_device_history(device_id: str, range: str = "1h", gpu_index: str = None):
        if range not in ("1h", "6h", "24h", "7d"):
            return JSONResponse({"error": "invalid range"}, status_code=400)
        data = await device_inventory()
        # live row (stored inventory rows only carry volatile fields up to FLEET_INVENTORY_PERSIST_S old);
        # a device no longer reported falls back to its last stored row
        d = next((d for d in data["devices"] if d["id"] == device_id), None) or \
            next((d for d in store.devices() if d["id"] == device_id), None)
        if d is None:
            return JSONResponse({"error": "device_unknown"}, status_code=404)
        gpu = state.get("gpu")
        samples = store.history(604800)
        return await asyncio.to_thread(device_history.read_history, events.db_path, d, range,
                                       samples, _dash_name_of(), gpu_index=gpu_index)

    @app.get("/gpu/devices/{device_id}")
    async def gpu_device(device_id: str):
        data = await device_inventory()
        # live row (stored inventory rows only carry volatile fields up to FLEET_INVENTORY_PERSIST_S old);
        # a device no longer reported falls back to its last stored row
        d = next((d for d in data["devices"] if d["id"] == device_id), None) or \
            next((d for d in store.devices() if d["id"] == device_id), None)
        if d is None:
            return JSONResponse({"error": "device_unknown"}, status_code=404)
        history = await asyncio.to_thread(device_history.read_history, events.db_path, d, "7d", {}, _dash_name_of())
        return {**d, "recent_events": history["recent_events"], "recent_errors": history["recent_errors"],
                "events_available": history["events_available"]}

    class StagingGuard:
        # Pure ASGI: avoid creating an extra task/stream around every response.
        def __init__(self, app):
            self.app = app

        async def __call__(self, scope, receive, send):
            if not staging or scope["type"] != "http":
                return await self.app(scope, receive, send)
            path = scope["path"]
            response = None
            if scope["method"] not in ("GET", "HEAD") and path not in ("/gpu/test", "/gpu/test/batch") and not path.startswith("/gpu/test/batches"):
                response = JSONResponse({"error": "staging is read-only except diagnostics"}, status_code=403)
            elif path in ("/gpu/overview", "/gpu/nodes", "/gpu/models", "/gpu/history", "/gpu/stats/models", "/gpu/feed"):
                try:
                    await source.refresh(state["client"])
                    payload = store.latest_telemetry(path) if source.payloads.get(path) else {"telemetry_available": False}
                    # PASS K: include staging diagnostics without writing production data.
                    if path == '/gpu/feed':
                        local = dash.feed(['route'], 24, 500, '', _dash_name_of())
                        payload = {**(payload or {}), 'events': (payload or {}).get('events', []) + local['events']}
                    response = JSONResponse(payload)
                except Exception:
                    response = JSONResponse({"telemetry_available": False, "error": "production telemetry unavailable",
                                             "hosts": [], "home": [], "sites": [], "stats": {}, "queue": {}, "status": "unavailable"})
            if response is not None:
                return await response(scope, receive, send)
            return await self.app(scope, receive, send)

    if staging:
        app.add_middleware(StagingGuard)

    @app.get("/gpu/achievements")
    async def gpu_achievements(window: str = "7d"):
        """Twenty-five measured awards (achievements.py). Staging reads the production events DB read-only."""
        import achievements
        if window not in achievements.WINDOWS:
            return JSONResponse({"error": "window must be one of " + ", ".join(achievements.WINDOWS)}, status_code=400)
        live_name = _dash_name_of()
        cfg = {}
        try:  # names for upstream URLs when no monitor runs (staging); never reads anything but url/name
            with open(FLEET_HOSTS_FILE) as fh:
                raw = json.load(fh)
            cfg = {(h.get("url") or "").rstrip("/"): h.get("name") for h in (raw.get("hosts", []) if isinstance(raw, dict) else raw)
                   if isinstance(h, dict) and h.get("url") and h.get("name")}
        except Exception:
            pass

        def name_of(u):
            n = live_name(u)
            if n == "local":
                return FLEET_SELF_NAME or n
            return cfg.get((u or "").rstrip("/"), n) if n == (u or "").rstrip("/") else n
        db = DB_PATH if staging else events.db_path
        data = await asyncio.to_thread(achievements.cached, db, window, name_of)
        return {**data, "source": "production events (read-only)" if staging else "events"}

    # FLEET-BADGES-BEGIN: badges + leaderboard (badges.py). Events read-only; awards in their own SQLite file.
    import badges as _fleet_badges
    _fleet_badges.register(
        app, lambda: DB_PATH if staging else events.db_path,
        os.environ.get("FLEET_BADGES_DB") or ("/tmp/openjev-staging-badges.db" if staging else
                                               os.path.join(os.path.dirname(os.path.abspath(__file__)), "fleet-state", "badges.db")),
        live_name=_dash_name_of, hosts_file=FLEET_HOSTS_FILE, self_name=FLEET_SELF_NAME)
    # FLEET-BADGES-END

    @app.get("/gpu/feed")
    async def gpu_feed(cats: str = "", hours: float = 24, limit: int = 150, q: str = ""):
        """Filtered operational events (yield/resume, failover, circuit, shed, error, lease[, request])."""
        cl = [c.strip() for c in cats.split(",") if c.strip()]
        return await asyncio.to_thread(dash.feed, cl, hours, limit, q, _dash_name_of())

    @app.get("/gpu/routing/live")
    async def gpu_routing_live():
        gpu = state.get("gpu")
        hosts = gpu.snapshot() if gpu else []
        slots = sum(h["slots"] for h in hosts) if hosts and all(isinstance(h.get("slots"), int) for h in hosts) else None
        return dash.routing_live(slots)

    @app.get("/fleet/live")
    async def fleet_live_feed(limit: int = 40):
        """Read-only Live-tab feed: admission queue, in-flight per host, route lifecycle, recent decisions."""
        import fleet_live_view
        try:
            devices = await device_inventory()
        except Exception:
            devices = None
        collected = fleet_live_view.collect(state.get("gpu"), state.get("queue"), _fleet_view(), _dash_name_of(), devices)
        live = await asyncio.to_thread(fleet_live_view.build, dash.db_path, collected, _dash_name_of(), limit=limit)
        live["page_build"] = PAGE_BUILD          # an open page reloads once when this differs from the one it was loaded with
        return live

    @app.get("/gpu/events")
    async def gpu_events(limit: int = 50, kind: str = "", exclude: str = "gpu_ingest"):
        """Recent request/routing events from the SQLite log.

        Heartbeat events (kind='gpu_ingest') are filtered out by default: they
        carry no request payload, so including them made the dashboard's events
        table show rows with every column blank.
        """
        rows = events.recent(limit=min(limit, 500), kind=kind or None,
                             exclude=exclude or None)
        return JSONResponse({"stats": events.stats(), "events": rows})

    @app.get("/gpu/events/history")
    async def gpu_events_history(page: int = 1, limit: int = 50, type: str = "",
                                 severity: str = "", device: str = "", gpu: str = "",
                                 model: str = "", q: str = "", since: float | None = None,
                                 until: float | None = None, export: str = ""):
        data = dash.events_history(page=1 if export == "csv" else page, limit=500 if export == "csv" else limit,
                                   event_type=type, severity=severity, device=device, gpu=gpu,
                                   model=model, q=q, since=since, until=until)
        if export != "csv":
            return data
        import csv
        import io
        out = io.StringIO()
        writer = csv.writer(out)
        page = 1
        keys = ("id", "ts", "kind", "state", "device", "gpu_index", "model", "why", "status", "latency_ms", "wait_ms")
        writer.writerow(keys)
        while True:
            writer.writerows([row.get(key) for key in keys] for row in data["events"])
            if page * 500 >= data["total"]:
                break
            page += 1
            data = dash.events_history(page=page, limit=500, event_type=type,
                                       severity=severity, device=device, gpu=gpu,
                                       model=model, q=q, since=since, until=until)
        return Response(out.getvalue(), media_type="text/csv", headers={"Content-Disposition": "attachment; filename=fleet-events.csv"})

    async def _fetch_tags(url: str):
        # A stalled Ollama daemon must not stall the dashboard tabs.  The shared
        # client may have a generous request timeout for inference traffic, so
        # enforce a short, endpoint-specific bound for this read-only probe.
        import asyncio as _aio
        try:
            r = await _aio.wait_for(
                state["client"].get(f"{url}/api/tags"),
                timeout=float(os.environ.get("GPU_MODELS_TIMEOUT_S", "4")),
            )
            r.raise_for_status()
            discovered = r.json().get("models", [])
            store.telemetry("discovery:" + url, {"models": discovered})
            return url, discovered
        except Exception:
            return url, []

    @app.get("/gpu/models")
    async def gpu_models():
        """Models available on every fleet host (aggregate of /api/tags)."""
        gpu = state.get("gpu")
        urls = [h["url"] for h in gpu.snapshot()] if gpu else [f"http://127.0.0.1:{os.environ.get('JEV_PORT','11434')}"]
        import asyncio as _aio
        pairs = await _aio.gather(*[_fetch_tags(u) for u in urls])
        snap = gpu.snapshot() if gpu else []
        names = {h["url"]: h["name"] for h in snap}
        selfurls = {h["url"] for h in snap if h.get("is_self")}
        hosts = []
        for url, models in pairs:
            hosts.append({"url": url, "name": names.get(url, url), "is_self": url in selfurls,
                          "models": [{"name": m.get("name"), "digest": m.get("digest"), "size": m.get("size"), "size_gb": round((m.get("size") or 0)/1e9, 1),
                                      "params": (m.get("details") or {}).get("parameter_size"),
                                      "quant": (m.get("details") or {}).get("quantization_level"),
                          "family": (m.get("details") or {}).get("family")} for m in models
                          if not client_errors.is_cloud(m.get("name"))]})
        # Per-model request trends + avg response time from event log
        recent = events.recent(limit=200, kind="request")
        model_stats = {}
        for e in recent:
            if e.get("kind") == "test":
                continue  # dashboard smoke-tests must not pollute traffic stats
            if e.get("model"):
                key = e["model"]
                ms = e.get("duration_ms") or 0
                s = model_stats.setdefault(key, {"count": 0, "dur_sum": 0.0, "dur_n": 0, "ok": 0})
                s["count"] += 1
                if e.get("duration_ms") and e.get("status") == 200:
                    s["dur_sum"] += e["duration_ms"]; s["dur_n"] += 1
                if e.get("status") == 200:
                    s["ok"] += 1
        for h in hosts:
            for m in h["models"]:
                s = model_stats.get(m["name"])
                m["request_count_20"] = s["count"] if s else 0
                m["total_calls"] = s["count"] if s else 0
                m["avg_ms"] = round(s["dur_sum"]/s["dur_n"], 0) if s and s["dur_n"] else None
                m["success_rate"] = round(100*s["ok"]/s["count"]) if s and s["count"] else None
        return JSONResponse({"hosts": hosts})

    async def targeted_test(p, admit=None):
        cancelled = False
        t0 = time.monotonic()
        # PASS K: real diagnostic lifecycle, sharing the existing event DB.
        from dashboard_api import route_event
        p = {**p, 'run_id': __import__('uuid').uuid4().hex}
        route_started = None
        route_queued = time.time()
        def log_guard(fn, *args, **kwargs):
            try:
                return fn(*args, **kwargs)
            except Exception as exc:
                print(f"[fleet] test event persistence failed: {type(exc).__name__}: {exc}", flush=True)

        log_guard(route_event, events, p['run_id'], p.get('model'), 'queued', device=p.get('device'), queued_at=route_queued)

        async def targeted():
            nonlocal route_started
            data = await device_inventory()
            gpu = state.get("gpu")
            hosts = gpu.snapshot() if gpu else []
            if staging:
                hosts = source.hosts
            elif gpu:
                hosts = [{**h, "diagnostic_transport": (gpu.host_cfg(h.get("url", "")) or {}).get("diagnostic_transport", "fleet")} for h in hosts]
            if admit is not None and not admit():
                return None
            # PASS K: admission has completed; GPU remains unknown until confirmed.
            route_started = time.time()
            try:
                route_event(events, p['run_id'], p.get('model'), 'routed', device=p.get('device'),
                            queued_at=route_queued)
                route_event(events, p['run_id'], p.get('model'), 'started', device=p.get('device'),
                            queued_at=route_queued, started_at=route_started)
            except Exception as exc:
                print(f"[fleet] test event persistence failed: {type(exc).__name__}: {exc}", flush=True)
            return await device_tests.run(p, data, hosts, state["client"], UPSTREAM, staging,
                                          local_resps=state.setdefault("local_resps", set()),
                                          yield_status=_yield_status)

        try:
            data = await device_inventory()
            d = next((d for d in data['devices'] if d['id'] == p.get('device')), {})
            p.setdefault('gpu', d.get('gpus'))
            out = await scheduler.run(d.get('machine_id'), lambda: asyncio.wait_for(targeted(), device_tests.timeout_s(p.get("timeout_s"))))
            if out is None:
                return None
        except (asyncio.TimeoutError, httpx.TimeoutException):
            out = device_tests.result(p)
            out["error"] = {"code": "timeout", "message": "Device test timed out"}
        except asyncio.CancelledError:
            cancelled = True
            out = device_tests.result(p)
            out["error"] = {"code": "timeout", "message": "Batch deadline exceeded"}
        except Exception:
            out = device_tests.result(p)
            out["error"] = {"code": "controller_unreachable", "message": "Device inventory unavailable"}
        out["elapsed_ms"] = round((time.monotonic() - t0) * 1000, 1)
        event_id = log_guard(events.log, "test", path="/gpu/test", model=p.get("model"),
                   why=json.dumps({"selected": out["selected"], "actual": out["actual"], "error": out["error"], "tokens_per_s": out["tokens_per_s"]}),
                   status=200 if out["ok"] else 502, duration_ms=out["elapsed_ms"],
                   prompt=str(p.get("prompt") or "")[:2000], reply=out["response"])
        # PASS K: completion identity comes only from the actual diagnostic result.
        log_guard(route_event, events, p['run_id'], p.get('model'), 'finished' if out['ok'] else 'error',
                  device=out['actual'].get('device') or p.get('device'), gpu_index=out['actual'].get('gpu'),
                  queued_at=route_queued, started_at=route_started)
        out['source_event_id'] = event_id
        log_guard(store.save_test, p, out)
        if cancelled:
            raise asyncio.CancelledError
        return out

    from diagnostic_batches import DiagnosticBatches
    batches = DiagnosticBatches(store, targeted_test, scheduled_execute=targeted_test)

    def _safe_endpoint(handler):
        from starlette.exceptions import HTTPException as _StarletteHTTPException
        @functools.wraps(handler)
        async def guarded(*args, **kwargs):
            try:
                return await handler(*args, **kwargs)
            except _StarletteHTTPException:
                raise
            except Exception as exc:
                print(f"[fleet] test endpoint error in {handler.__name__}: {type(exc).__name__}: {exc}", flush=True)
                return JSONResponse({"ok": False, "error": {"code": "internal_error",
                                     "message": "Internal server error"}}, status_code=500)
        return guarded

    @app.get("/gpu/test/batches/active")
    async def active_test_batches():
        return {"batches": store.active_batches()}

    @app.get("/gpu/test/batches/{batch_id}")
    async def get_test_batch(batch_id: str):
        state = store.get_batch(batch_id)
        return state if state else JSONResponse({"error": "Batch not found"}, status_code=404)

    @app.post("/gpu/test/batches")
    @_safe_endpoint
    async def start_test_batch(request: Request):
        try:
            body = await request.json()
            if not isinstance(body, dict):
                raise ValueError("JSON object required")
            return batches.start(body, await device_inventory())
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    @app.post("/gpu/test/batches/{batch_id}/stop")
    async def stop_test_batch(batch_id: str):
        state = await batches.stop(batch_id)
        return state if state else JSONResponse({"error": "Batch not found"}, status_code=404)

    # PASS K: latest/history aliases use the existing staging-isolated store.
    @app.get("/gpu/tests/history")
    async def test_history(device: str, model: str):
        return {"results": store.test_history(device, model)}

    @app.get("/gpu/tests/latest")
    @app.get("/gpu/test/results")
    async def test_results():
        return {"results": [r for r in store.latest() if not client_errors.is_cloud(r.get("model"))]}

    @app.get("/gpu/test/presets")
    async def test_presets():
        return {"presets": device_tests.presets()}

    @app.post("/gpu/test/batch")
    @_safe_endpoint
    async def test_batch(request: Request):
        try:
            body = await request.json()
            if not isinstance(body, dict):
                raise ValueError("JSON object required")
            data = await device_inventory()
            return await device_tests.batch(body, data, targeted_test, save_skipped=store.save_test)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    @app.post("/gpu/test")
    @_safe_endpoint
    async def gpu_test(request: Request):
        """Quick smoke-test: send 'Reply with OK only' to a model on a host.

        Falls back chat -> generate; if the model supports neither (decision/
        embedding-only models), probes /api/show and reports capabilities.
        """
        try:
            p = await request.json()
        except Exception:
            return JSONResponse({"error": "bad json"}, status_code=400)
        if not isinstance(p, dict):
            return JSONResponse({"error": "JSON object required"}, status_code=400)
        from client_errors import is_cloud as _is_cloud
        if _is_cloud(p.get("model")):
            out = device_tests.result(p)
            out["error"] = {"code": "not_applicable", "message": "Cloud model: runs on ollama.com, not on a fleet GPU"}
            out["status"] = "skipped"
            try:
                store.save_test(p, out)
            except Exception as exc:
                print(f"[fleet] cloud test persistence failed: {type(exc).__name__}: {exc}", flush=True)
            return JSONResponse(out)
        if p.get("device") is not None:
            try:
                p = device_tests.prompt_body(p)
            except ValueError as exc:
                return JSONResponse({"error": str(exc)}, status_code=400)
            return JSONResponse(await targeted_test(p))
        if staging:
            out = device_tests.result(p)
            out["error"] = {"code": "targeting_unsupported", "message": "Staging diagnostics require a device"}
            store.save_test(p, out)
            return JSONResponse(out)
        host = p.get("host"); model = p.get("model")
        prompt = (p.get("prompt") or "Reply with exactly: OK")[:2000]
        if not host or not model:
            return JSONResponse({"error": "host and model required"}, status_code=400)
        base = host.rstrip("/")
        if p.get("manual") is not True:
            gpu = state.get("gpu")
            hosts = gpu.snapshot() if gpu else []
            active = next((h for h in hosts
                           if (h.get("url") or "").rstrip("/") == base
                           and (h.get("user_active") or h.get("yielded"))), None)
            local = _yield_status()
            local_urls = {UPSTREAM.rstrip("/")} | {
                (h.get("url") or "").rstrip("/") for h in hosts if h.get("is_self")}
            if active is None and base in local_urls and (local.get("user_active") or local.get("yielded")):
                active = local
            if active is not None:
                return JSONResponse({"ok": False, "host": host, "model": model, "yielded": True,
                                     "error": "host has user activity; tests are not sent to it (" + str(active.get("yield_reason")) + ")"},
                                    status_code=409)
        diagnostic_headers = {"x-fleet-hop": "1", "x-fleet-diagnostic": "1"}
        t0 = time.monotonic()
        reply = None
        err = None
        status = None
        # capability first (cached per model): embedding models go to /api/embed, template-less /
        # completion-only models skip /api/chat. A "does not support" 400 is a capability mismatch,
        # never a host failure (and /gpu/test events are not counted in model_stats at all).
        caps = state["caps"].get(model)
        if caps is None:
            try:
                _sr = await state["client"].post(base + "/api/show", headers=diagnostic_headers, json={"model": model}, timeout=15)
                if _sr.status_code < 400:
                    caps = _ms.kind_from_show(_sr.json())
                    state["caps"].put(model, caps)
            except Exception:
                caps = None
        if caps and caps.get("embedding"):
            try:
                r = await state["client"].post(base + "/api/embed", headers=diagnostic_headers, json={"model": model, "input": "hello fleet"})
                vec = ((r.json().get("embeddings") or [[]])[0]) if r.status_code < 400 else []
                dur = round((time.monotonic() - t0) * 1000, 1)
                events.log("test", path="/gpu/test", model=model, chosen_upstream=host, status=r.status_code,
                           prompt="(embedding)", reply=f"vector length {len(vec)}", duration_ms=dur)
                return JSONResponse({"ok": bool(vec), "host": host, "model": model, "kind": "embedding",
                                     "reply": f"embedding vector length {len(vec)}", "latency_ms": dur,
                                     "capabilities": caps.get("capabilities")})
            except Exception as exc:
                return JSONResponse({"ok": False, "host": host, "model": model, "kind": "embedding",
                                     "error": f"{type(exc).__name__}: {exc}"})
        skip_chat = bool(caps) and not caps.get("chat") and not caps.get("vision")
        # 1) /api/chat
        try:
            if skip_chat:
                raise RuntimeError("completion-only model: skipping /api/chat")
            r = await state["client"].post(base + "/api/chat", headers=diagnostic_headers, json={
                "model": model, "stream": False,
                "messages": [{"role": "user", "content": prompt}],
                "options": {"num_predict": 128}})
            status = r.status_code
            if r.status_code < 400:
                j = r.json()
                msg = j.get("message") or {}
                reply = msg.get("content") or ""
                if msg.get("thinking"):
                    reply = (msg["thinking"] + ("\n---\n" if reply else "")) + reply
            else:
                err = r.text[:300]
        except Exception as exc:
            err = f"{type(exc).__name__}: {exc}"
        if skip_chat:
            err = None
        # 2) /api/generate fallback
        if reply is None:
            try:
                r = await state["client"].post(base + "/api/generate", headers=diagnostic_headers, json={
                    "model": model, "stream": False, "prompt": prompt,
                    "options": {"num_predict": 128}})
                status = r.status_code
                if r.status_code < 400:
                    reply = r.json().get("response", "")
                else:
                    err = r.text[:300]
            except Exception as exc:
                err = f"{type(exc).__name__}: {exc}"
        dur = round((time.monotonic() - t0) * 1000, 1)
        # 3) neither endpoint works -> capability probe
        if reply is None:
            caps = None
            try:
                r = await state["client"].post(base + "/api/show",
                                               headers=diagnostic_headers, json={"model": model})
                if r.status_code < 400:
                    caps = r.json().get("capabilities")
            except Exception:
                pass
            events.log("test", path="/gpu/test", model=model,
                       client=request.client.host if request.client else None,
                       chosen_upstream=host, status=status or 0,
                       prompt=prompt, reply=None, duration_ms=dur,
                       why=(err or "")[:500])
            return JSONResponse({
                "ok": False, "host": host, "model": model,
                "capabilities": caps,
                "error": (f"model does not support chat/generate"
                          + (f" (capabilities: {', '.join(caps)})" if caps else "")
                          + (f" — {err}" if err else "")),
                "latency_ms": dur})
        ok = bool(reply.strip())
        events.log("test", path="/gpu/test", model=model,
                   client=request.client.host if request.client else None,
                   chosen_upstream=host, status=status, prompt=prompt,
                   reply=reply[:4000], duration_ms=dur)
        return JSONResponse({"ok": ok, "host": host, "model": model,
                             "reply": reply, "latency_ms": dur})

    # num_ctx handling. Native /api/chat|generate routes honour options.num_ctx, so the
    # window is injected into the body; the OpenAI-compatible /v1 routes ignore
    # options.num_ctx and load every model at its default window, so a /v1 request is
    # served by a Modelfile variant pinning that window, created on first use (manifest
    # only, the weights are shared). Rounded to a power of two: few variants.
    ctx_variants: set = set()
    _kv_cache: dict = {}  # (target, model) -> (ts, (kv_bytes_per_token | None, weights_bytes | None))
    NUM_CTX_PATHS = {"/api/chat", "/api/generate", "/v1/chat/completions", "/v1/completions"}
    _dyn_ctx_logged: set = set()
    _v1_native_logged: set = set()
    _ingest_logged: dict = {}  # host name -> ts of last logged ingest heartbeat
    _ctx_pin_blocked: dict = {}  # target -> reason it cannot store a pinned variant

    def _host_free_vram(target: str) -> float | None:
        """Bytes of VRAM free on the freest GPU of the host serving `target`."""
        gpu = state.get("gpu")
        if gpu is None:
            return None
        for h in gpu.snapshot():
            if (h.get("is_self") and target == UPSTREAM) or (not h.get("is_self") and h.get("url") == target):
                frees = [(g.get("memory_total_mb") or 0) - (g.get("memory_used_mb") or 0)
                         for g in h.get("gpus", []) if g.get("memory_total_mb")]
                return max(frees) * 1e6 if frees else None
        return None

    async def _kv_stats(model: str, target: str) -> tuple[float | None, float | None]:
        """(KV-cache bytes per token, weight bytes) for model on `target`, cached 1 h."""
        now = time.monotonic()
        hit = _kv_cache.get((target, model))
        if hit and now - hit[0] < 3600.0:
            return hit[1]
        kv_tok = weights = None
        try:
            r = await state["client"].post(f"{target}/api/show", json={"model": model}, timeout=8)
            r.raise_for_status()
            info = r.json().get("model_info", {}) or {}
            arch, kv_heads = None, None
            for k, v in info.items():
                if k.endswith("attention.head_count_kv"):
                    arch = k.rsplit(".", 1)[0]
                    kv_heads = max(v) if isinstance(v, list) and v else v
            if arch and isinstance(kv_heads, int):
                n_layers = info.get(f"{arch}.block_count")
                head_dim = (info.get(f"{arch}.attention.key_length")
                            or info.get(f"{arch}.attention.value_length") or 128)
                if isinstance(n_layers, int):
                    kv_tok = float(2 * n_layers * kv_heads * int(head_dim) * 2)  # K+V, fp16
            r2 = await state["client"].get(f"{target}/api/tags", timeout=8)
            r2.raise_for_status()
            for m in r2.json().get("models", []):
                name = str(m.get("name", ""))
                if name == model or name.startswith(model + ":"):
                    weights = float(m.get("size") or 0) or None
                    break
        except Exception:
            pass
        stats = (kv_tok, weights)
        _kv_cache[(target, model)] = (now, stats)
        return stats

    def _local_hard_big(model: str) -> bool:
        """True when this host's config says max_model_hard and the model's weights exceed its max_model_gb."""
        try:
            g = state.get("gpu")
            cfg = _host_cfg_for(UPSTREAM) or {}
            cap = float(cfg.get("max_model_gb") or 0)
            if not g or not cap or not cfg.get("max_model_hard"):
                return False
            key = fleet_lb.model_key(model)
            for k in (model, f"{model}:latest", key, re.sub(r"-ctx\d+k$", "", key or "")):
                sz = g.model_sizes.get(k) if k else None
                if sz:
                    return float(sz) > cap
        except Exception:
            pass
        return False

    def _host_cfg_for(target: str) -> dict:
        gpu = state.get("gpu")
        if gpu is None:
            return {}
        if target == UPSTREAM:
            h = next((h for h in gpu.snapshot() if h.get("is_self")), None)
            return gpu.host_cfg(h.get("url")) if h else {}
        return gpu.host_cfg(target)

    def _host_total_vram(target: str) -> float | None:
        gpu = state.get("gpu")
        if gpu is None:
            return None
        for h in gpu.snapshot():
            if (h.get("is_self") and target == UPSTREAM) or (not h.get("is_self") and h.get("url") == target):
                tot = [g.get("memory_total_mb") or 0 for g in h.get("gpus", [])]
                return max(tot) * 1e6 if tot and max(tot) else None
        return None

    def _fit_num_ctx(want: int, kv_tok, weights, target: str) -> int | None:
        """Shrink `want` to what the host's GPU can hold next to the weights.

        Deterministic: sized from the card's TOTAL VRAM, never from what is free right
        now (free VRAM already contains the same model's resident copy, so a free-based
        fit shrank the window while the model was loaded -> a different variant ->
        reload thrash). Only hosts flagged "ctx_fit": true in fleet_hosts.json are fitted
        (the small laptop GPU); big hosts get the requested window as is.
        """
        if not _host_cfg_for(target).get("ctx_fit"):
            return 1 << max(11, want.bit_length() - 1) if want >= NUM_CTX_FLOOR else None
        if kv_tok and weights:
            total = _host_total_vram(target)
            if total:
                budget = total * 0.92 - weights - 2_000_000_000  # 2 GB for activations/compute buffers
                fit = int(budget // (kv_tok * 0.5)) if budget > 0 else 0  # q8_0 KV ~ half of fp16
                want = min(want, fit)
        if want < NUM_CTX_FLOOR:
            return None  # cannot fit even ~4k: leave the host's default window alone
        return 1 << max(11, want.bit_length() - 1)

    async def _variant_exists(target: str, name: str) -> bool:
        try:
            r = await asyncio.wait_for(state["client"].get(f"{target}/api/tags"), timeout=10)
            r.raise_for_status()
            return any((m.get("name") or m.get("model")) == name for m in r.json().get("models", []))
        except Exception:
            return False

    async def _ensure_variant(target: str, model: str, variant: str, n: int) -> bool:
        """Create (or confirm) a num_ctx-pinned Modelfile variant on the target.

        A failed create used to silently fall back to the model's default window,
        which is exactly the 32k regression this whole mechanism exists to stop —
        so retry once, and accept an already-present variant. The target daemon
        can refuse the write while it is mid-load.
        """
        body = {"model": variant, "from": model,
                "parameters": {"num_ctx": n}, "stream": False}
        if target in _ctx_pin_blocked:
            # Already proven unable to store a variant; stay silent so the events
            # table doesn't fill with one identical row per request.
            return False
        detail = ""
        # A create on a slow/FUSE-backed store can occupy the daemon for many
        # minutes. Fail fast and remember ANY failure: retrying two 180 s
        # creates on every request is what wedged the daemon (t_e9d04992).
        try:
            r = await state["client"].post(f"{target}/api/create", timeout=12, json=body)
            if r.status_code < 300:
                return True
            raw = r.text or ""
            detail = f"HTTP {r.status_code} {raw[:120]}".strip()
        except Exception as e:
            raw = f"{type(e).__name__}: {e}"
            detail = raw
        if await _variant_exists(target, variant):
            return True
        _ctx_pin_blocked[target] = detail or "variant create failed"
        events.log("routing", chosen_upstream=target, model=model,
                   why=f"num_ctx {n} variant create failed ({detail}); serving default window")
        return False

    async def _num_ctx_variant(path: str, body_json: dict, target: str, site_n: int | None = None) -> str | dict | None:
        """Returns str (variant model name, /v1), dict (body patch, native) or None.

        Second dict form is {"v1_native": n, "model": base} — an instruction to
        convert an OpenAI /v1/chat/completions body to native /api/chat with
        num_ctx n, because this target cannot store pinned variants.
        """
        if not (path.startswith("/v1/") or path in NUM_CTX_PATHS):
            return None
        model = body_json.get("model")
        if not isinstance(model, str) or not model:
            return None
        # strata:latest rides the external OpenAI-compatible server; leave it alone
        if model.startswith(STRATA_TAG) or model in JEV_ALIASES:
            return None
        raw_opts = body_json.get("options")
        opts: dict = raw_opts if isinstance(raw_opts, dict) else {}
        raw_n = opts.get("num_ctx")
        is_v1 = path.startswith("/v1/")
        if not is_v1:
            # Native /api/chat|generate already honour options.num_ctx. Never
            # issue metadata discovery just to inject a default window: on a
            # slow FUSE-backed model store /api/show and /api/tags take minutes
            # and wedge the daemon behind them (t_e9d04992).
            return None
        # "model-ctx128k" / "model-ctx64k-ctx64k" -> base name: the window is re-derived below.
        model = re.sub(r"(?:-ctx\d+k)+$", "", model) or model
        num_ctx_hint = raw_n if isinstance(raw_n, int) and not isinstance(raw_n, bool) else None
        if site_n and num_ctx_hint is None:
            # Site controller: the window the weakest eligible PC holds (fleet_admission
            # controller_members), not a forced 64k the 4/8 GB cards cannot hold. Served via
            # native /api/chat (a controller cannot store pinned variants).
            if path not in ("/v1/chat/completions", "/v1/completions"):
                return None
            key = (target, model, site_n, "site")
            if key not in _dyn_ctx_logged:
                _dyn_ctx_logged.add(key)
                events.log("routing", chosen_upstream=target, model=model,
                           why=f"num_ctx {site_n} fitted to the floor every eligible site PC holds (min "
                               f"{fleet_admission.site_num_ctx_min()}, default {NUM_CTX_MIN})")
            return {"v1_native": site_n, "model": model}
        if num_ctx_hint is not None:
            n = min(1 << (num_ctx_hint - 1).bit_length(), 262144) if num_ctx_hint > 0 else 0
            if NUM_CTX_MAX and n > NUM_CTX_MAX:
                n = NUM_CTX_MAX
            if not is_v1:
                return None  # native route honours the caller's num_ctx as-is
            if num_ctx_hint <= 4096:
                return None  # deliberate stub window, honour it
        else:
            n = NUM_CTX_MIN
        if is_v1 and target in _ctx_pin_blocked:
            # Metadata discovery is as slow as create on this store. Serve the
            # OpenAI shape natively at the requested window instead.
            suffix = f"-ctx{(n // 1024)}k"
            base = model[: -len(suffix)] if model.endswith(suffix) else model
            return {"v1_native": n, "model": base}
        kv_tok, weights = await _kv_stats(model, target)
        fitted = _fit_num_ctx(n, kv_tok, weights, target)
        if fitted is None:
            return None
        n = fitted
        if is_v1:
            suffix = f"-ctx{n // 1024}k"
            # A caller may already name a pinned variant ("foo:latest-ctx64k");
            # suffixing again used to mint "…-ctx64k-ctx64k" chains.
            if model.endswith(suffix):
                if target in _ctx_pin_blocked:
                    # This host cannot hold the variant — serve the base model
                    # natively at the same window instead of 404ing.
                    return {"v1_native": n, "model": model[: -len(suffix)]}
                return model
            variant = f"{model if ':' in model else model + ':latest'}{suffix}"
            # Cache per TARGET: a variant that exists in raider's store does not
            # exist on a peer whose model store is read-only.
            if (target, variant) not in ctx_variants:
                if not await _ensure_variant(target, model, variant, n):
                    if path == "/v1/chat/completions":
                        # Keep the caller's window: convert to the native route
                        # below instead of degrading to the daemon's default.
                        return {"v1_native": n}
                    return None
                ctx_variants.add((target, variant))
                events.log("routing", chosen_upstream=target, model=variant,
                           why=f"num_ctx variant created ({n} tokens, dynamic fit against free VRAM)")
            return variant
        key = (target, model, n)
        if key not in _dyn_ctx_logged:
            _dyn_ctx_logged.add(key)
            events.log("routing", chosen_upstream=target, model=model,
                       why=f"num_ctx {n} injected dynamically (fit against free VRAM)")
        return {"options": {**opts, "num_ctx": n}}

    # ------------------------- transparent passthrough ------------------------- #
    async def _proxy_cf(request: Request, k) -> StreamingResponse | Response:
        """_proxy with Cloudflare keepalives (see cf_keepalive): Cloudflare cuts a response after
        100 s without a byte from the origin (524)."""
        client = request.client.host if request.client else None
        via = "through Cloudflare" if cf_keepalive.via_cloudflare(request.headers) else "interactive client"

        def on_error(status, why):
            events.log("error", path=request.url.path, model=k.model or None, client=client, status=status,
                       why=(f"{via}: upstream answered {status} after the keepalive 200 was "
                            f"committed; sent a JSON error body instead: {why}")[:800])

        def backend_down(exc):
            if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)):
                return 503, f"local ollama backend unavailable: {exc.__class__.__name__}"
            return None

        request.state.cf_keepalive = True
        first_wait = None
        if k.fmt != "json" and fleet_lb.is_interactive(request.headers):
            # an editor's stream: headers + a no-op chunk early, before its own first-byte timer fires
            first_wait = min(cf_keepalive.interval(), cf_keepalive.interactive_first_wait())
        return await cf_keepalive.run(lambda: _proxy(request), k, on_error=on_error, backend_down=backend_down,
                                      first_wait=first_wait)

    async def _proxy(request: Request) -> StreamingResponse | Response:
        """_proxy_once with ONE failover retry on another host.

        Retried only when nothing has been streamed to the client yet and the
        failure says the chosen PEER cannot serve: connect refused/timeout, a
        peer 502/503/504, or a peer 404 'model not found'. The failed host is
        excluded for the retry (the local backend is the final fallback).

        Inference requests that came through Cloudflare (Cf-Ray / Cf-Connecting-Ip header,
        FLEET_CF_KEEPALIVE=auto|on|off) or from an interactive editor/IDE (fleet_lb.is_interactive,
        FLEET_KEEPALIVE_INTERACTIVE) run inside _proxy_cf's keepalives; Hermes never takes that path.
        """
        if not getattr(request.state, "cf_keepalive", False) and cf_keepalive.wanted(
                request.headers, fleet_lb.is_interactive(request.headers)):
            k = cf_keepalive.kind_of(request.method, request.url.path, await request.body())
            if k is not None:
                return await _proxy_cf(request, k)
        request.state.failover_url = None
        request.state.site_refused_url = None
        failover_used = False
        attempt = requeues = 0
        while True:
            tok = _EXCLUDE_URLS.set(frozenset(getattr(request.state, "tried", ())))
            try:
                resp = await _proxy_once(request)
            except (httpx.ConnectError, httpx.ConnectTimeout, httpx.RemoteProtocolError) as exc:
                # RemoteProtocolError here comes from send(): the peer hung up before any
                # response header, so nothing reached the client and a retry elsewhere is safe.
                bad = getattr(request.state, "chosen_url", None)
                if not failover_used and attempt < 2 and bad:
                    failover_used = True
                    attempt += 1
                    request.state.tried = set(getattr(request.state, "tried", ())) | {bad}
                    events.log("routing", chosen_upstream="failover", model=None,
                               why=f"{bad} unreachable ({type(exc).__name__}); retrying on another host")
                    continue
                raise
            finally:
                _EXCLUDE_URLS.reset(tok)
            refused = getattr(request.state, "site_refused_url", None)
            if refused:
                request.state.site_refused_url = None
                left = (getattr(request.state, "queue_deadline", None) or 0.0) - time.monotonic()
                if getattr(request.state, "site_requeue", False) and requeues < _site_requeue_max() and left > 0:
                    # "Every PC is busy" is a capacity answer, not a failure: the request goes back into THIS queue
                    # (the only one; the site holds nothing) for the rest of its normal wait. The site is not excluded
                    # for this request: the short per-model memory (FLEET_SITE_MODEL_REFUSAL_TTL_S) keeps it out for a
                    # moment, then it is a candidate again next to every other host.
                    request.state.site_requeue = False
                    request.state.requeued = True
                    requeues += 1
                    continue
                request.state.site_requeue = False
                if attempt < 2:
                    # Out of queue time (or a whole-site yield): re-pick at once without that site;
                    # its health is untouched and its other models stay routable.
                    attempt += 1
                    request.state.tried = set(getattr(request.state, "tried", ())) | {refused}
                    continue
            bad = getattr(request.state, "failover_url", None)
            if bad and not failover_used and attempt < 2:
                failover_used = True
                attempt += 1
                request.state.tried = set(getattr(request.state, "tried", ())) | {bad}
                request.state.failover_url = None
                events.log("routing", chosen_upstream="failover", model=None,
                           why=f"{bad} could not serve (peer error before first byte); retrying on another host")
                continue
            # Front-made errors in the caller's API shape (OpenAI error object on /v1/*), Retry-After on 503s.
            return client_errors.normalize(request.url.path, resp)

    async def _proxy_once(request: Request) -> StreamingResponse | Response:
        pinned = getattr(request.state, "pinned_diagnostic", False)
        path = "/api/generate" if pinned else request.url.path
        t0 = time.monotonic()
        diagnostic = pinned and getattr(request.state, "manual_diagnostic", False)
        routed = not diagnostic and path in ("/api/chat", "/api/generate", "/v1/chat/completions",
                          "/v1/completions", "/v1/embeddings", "/api/embed",
                          "/api/embeddings")
        headers = {k: v for k, v in request.headers.items() if k.lower() not in HOP and k.lower() not in {"x-fleet-diagnostic", "x-fleet-diagnostic-token"}}
        body = await request.body()
        # Inference gets one end-to-end budget (FLEET_REQUEST_MAX_S, from the first attempt's start);
        # every other proxied call keeps the short wedge-detection read timeouts.
        if getattr(request.state, "request_deadline", None) is None:
            request.state.request_deadline = t0 + _request_max_s()
        deadline = request.state.request_deadline

        place = {"offload": False}   # placement mode of the granted host (set after admission); False = in VRAM

        def _hard_cap() -> float:
            return vramfit.hard_cap_s(request.headers.get("x-fleet-request-timeout"))

        def _read_limit(first_ts=None) -> float:
            if routed:
                if place["offload"]:
                    # RAM-offloaded placement streams slower: the budget (and so the first-byte / idle reads) x3,
                    # never past the hard cap and never shorter than the normal budget. In-VRAM is untouched.
                    base = _request_max_s()
                    start = deadline - base
                    return max(0.01, start + vramfit.scale_timeout(base, "offload", _hard_cap()) - time.monotonic())
                return max(0.01, deadline - time.monotonic())
            return _proxy_read_timeout() if first_ts is None else _stream_idle_timeout()
        model = None
        stream = False
        with_suppress = None
        if routed:
            try:
                with_suppress = json.loads(body)
                model = with_suppress.get("model")
                stream = bool(with_suppress.get("stream"))
            except Exception:
                pass
        if not isinstance(model, str):
            model = None
        if routed and model and isinstance(with_suppress, dict) and not pinned and not request.headers.get(HOP_HEADER):
            # Names other local-model tools use ("text-embedding-nomic-embed-text-v1.5", LM Studio)
            # for a model the fleet carries under its Ollama name: serve the real one.
            alias_to = client_errors.resolve_alias(model, _known_model_names())
            if alias_to:
                events.log("routing", chosen_upstream="alias", model=model,
                           client=request.client.host if request.client else None,
                           why=f"model alias {model} -> {alias_to} (client_errors.DEFAULT_ALIASES / FLEET_MODEL_ALIASES)")
                with_suppress["model"] = model = alias_to
                body = json.dumps(with_suppress).encode()
                headers.pop("content-length", None)
        fleet_admission.REQUEST_CTX.set(_site_ctx(path, with_suppress) if routed else None)
        fleet_admission.REQUEST_VARIANT.set(_send_variants(path, with_suppress) if routed else None)
        fleet_admission.REQUEST_PATH.set(path if routed else None)
        # __import__ keeps the extracted-function safety tests self-contained:
        # they compile _proxy_once without the _build_app closure globals.
        __import__("fleet_placement").REQUEST_PIN.set(
            (request.headers.get("x-fleet-device-pin") or "").strip() or None)
        hint = {}
        hermes_req = False
        zed_req = False
        fleet_admission.YIELD_EXEMPT.set(frozenset())
        if routed and isinstance(with_suppress, dict):
            had_route = "hermes_route" in with_suppress
            hint = device_select.request_hint(with_suppress, request.headers.get("X-Hermes-Route"))
            caller = (request.headers.get("user-agent", "") + " " + request.headers.get("x-fleet-client", "")).lower()
            _placement = state.get("placement")
            _keep_alive = with_suppress.get("keep_alive")
            _internal_keep_alive = _keep_alive in (0, -1, "0", "0s", "-1")
            if (_placement is not None and not getattr(request.state, "placement_usage_recorded", False) and model
                    and not request.headers.get(HOP_HEADER) and not _internal_keep_alive):
                options = with_suppress.get("options") if isinstance(with_suppress.get("options"), dict) else {}
                observed_ctx = options.get("num_ctx") or with_suppress.get("context_length")
                _placement.record_usage(_placement.caller(request.headers), model,
                                        num_ctx=observed_ctx if isinstance(observed_ctx, int) and observed_ctx > 0 else None)
                request.state.placement_usage_recorded = True
            # NOTE: Hermes detection is client-controlled (X-Hermes-Route, a hermes_route
            # body key, or "hermes" in User-Agent / X-Fleet-Client). It only unlocks the
            # Raider headroom slot kept for Hermes; it is not an access control.
            hermes_req = bool(had_route or request.headers.get("X-Hermes-Route") or "hermes" in caller)
            # NOTE: Zed detection is client-controlled too ("zed/" in User-Agent, or "zed" in
            # X-Fleet-Client) and is not access control. It only lets this request ignore the
            # user yield of the owner's own hosts (FLEET_YIELD_EXEMPT_HOSTS); anyone can claim
            # it, and the worst case is using an owner box a human is also using. customer_active
            # at a Medianet PC and every non-listed host (sonic, cafes) are never exempted.
            zed_ua = "zed/" in request.headers.get("user-agent", "").lower() or "zed" in request.headers.get("x-fleet-client", "").lower()
            # a peer front forwarded this Zed request: honour its flag, but only together with HOP_HEADER
            zed_req = bool(zed_ua or (request.headers.get(HOP_HEADER) and request.headers.get(YIELD_EXEMPT_HEADER) == "1"))
            if zed_req:
                fleet_admission.YIELD_EXEMPT.set(fleet_admission.yield_exempt_hosts())
            if had_route:
                body = json.dumps(with_suppress).encode()
                headers.pop("content-length", None)
        headers.pop("x-hermes-route", None)
        headers.pop(YIELD_EXEMPT_HEADER, None)   # re-added below only on a hop we forward for a Zed request
        selection_cap = None
        held = False  # no host can start it now but every capable one is only temporarily blocked
        strict_target = False  # a deliberate single-host choice (num_ctx local pin): never re-picked
        route_reason = 'peer hop'
        target = None
        if routed:
            expect = None
            body_json = with_suppress or {}
            opts = body_json.get("options")
            if isinstance(opts, dict) and isinstance(opts.get("num_predict"), (int, float)):
                expect = opts["num_predict"]
            elif isinstance(body_json.get("max_tokens"), (int, float)):
                expect = body_json["max_tokens"]  # OpenAI-compatible
            explicit_device = __import__("fleet_placement").REQUEST_PIN.get()
            if explicit_device:
                matches = []
                for host in (state.get("gpu").snapshot() if state.get("gpu") else []):
                    for card in host.get("gpus") or [{}]:
                        gpu_index = int(card.get("index") or 0)
                        if explicit_device in (host.get("name"), host.get("url"),
                                               str(host.get("url") or "").rstrip("/"),
                                               f"{host.get('name')}:{gpu_index}"):
                            matches.append((host, card, gpu_index))
                if not matches:
                    return JSONResponse({"error": f"pinned device {explicit_device} is unknown"}, status_code=503)
                host, card, gpu_index = matches[0]
                pin_reason = None
                if host.get("online") is False:
                    pin_reason = "offline"
                elif placement.draining(str(host.get("name"))):
                    pin_reason = "draining"
                elif host.get("yielded") or (host.get("is_self") and _self_yield_blocks()):
                    pin_reason = "yielded"
                else:
                    breaker = placement.breaker_state(str(host.get("name")), gpu_index)
                    if breaker == "probe":
                        if not _fleet_wide_on():
                            placement.breaker_state(str(host.get("name")), gpu_index, claim_probe=True)
                            request.state.placement_probe = (str(host.get("name")), gpu_index)
                    elif breaker != "closed":
                        pin_reason = "tripped"
                if pin_reason is None and host.get("is_self") and _read_lease():
                    pin_reason = "GPU leased for a render"
                if pin_reason is None and not state["gpu"]._upstream_ok(str(host.get("url") or ""), time.time()):
                    pin_reason = "cooling down after an upstream error"
                if pin_reason is None and not host.get("is_self") and not state["gpu"]._serve_probe_ok(str(host.get("url") or ""), time.time()):
                    pin_reason = "serving port unreachable"
                if pin_reason is None:
                    size_gb = (state["gpu"].model_sizes.get(model) or state["gpu"].model_sizes.get(f"{model}:latest")) if model else None
                    if size_gb:
                        ctx_request = fleet_admission.REQUEST_CTX.get() or {}
                        health_row = getattr(state.get("health"), "hosts", {}).get(str(host.get("url") or "").rstrip("/"))
                        residents = list(getattr(health_row, "loaded_rows", []) or [])
                        resident = next((m for m in residents if fleet_lb.model_key(m.get("name") or m.get("model")) == fleet_lb.model_key(model)), None)
                        resident_ok = bool(resident and fleet_placement.spill_free(resident, placement.setting("spill_tolerance")))
                        device = {"host": host.get("name"), "gpu": gpu_index,
                                  "vram_total_mb": card.get("memory_total_mb"),
                                  "vram_used_mb": card.get("memory_used_mb"),
                                  "num_parallel": host.get("num_parallel") or 1,
                                  "kv_type": (state["gpu"].host_cfg(host.get("url")) or {}).get("kv_type"),
                                  "loaded": residents}
                        if not resident_ok and not state["gpu"].inflight_counts().get(host.get("url"), 0) and residents and all(
                                placement.can_evict(device, str(m.get("name") or m.get("model") or ""), challenger_gain=1.0)
                                for m in residents):
                            measured = sum(float(m.get("size_vram") or 0) for m in residents) / 1048576.0
                            device["reclaimable_mb"] = min(measured, max(0.0, float(device.get("vram_used_mb") or 0)))
                        ok, why, _ = placement.fit(device, size_gb * 1e9,
                                                   num_ctx=ctx_request.get("want", 4096),
                                                   parallel=device["num_parallel"], kv_type=device["kv_type"],
                                                   already_loaded=resident_ok)
                        if (resident is not None and not resident_ok and isinstance(resident.get("size"), (int, float))
                                and isinstance(resident.get("size_vram"), (int, float))):
                            ok, why = False, "not-fitting: resident copy spills to CPU"
                        if not ok:
                            pin_reason = why if str(why).startswith("not-fitting") else f"not-fitting: {why}"
                if pin_reason:
                    return JSONResponse({"error": f"pinned device {explicit_device} unavailable: {pin_reason}"}, status_code=503)
                target = UPSTREAM if host.get("is_self") else host.get("url")
                strict_target = True
                route_reason = f"strict device pin {explicit_device}"
                selection_cap = None
            elif pinned or request.headers.get(HOP_HEADER):
                # already forwarded by a peer front: serve here, never bounce back
                target = UPSTREAM
            else:
                target = _pick_upstream(model, expect_tokens=expect, hint=hint)
                route_reason = getattr(state.get("gpu"), "_last_note", "selected")
                selection_cap = getattr(state.get("gpu"), "_device_cap", None) if os.environ.get("DEVICE_SELECT") == "weakest_capable" else None
                if target is None and _fleet_wide_on():
                    # weakest_capable marks every FULL host ineligible and returns None:
                    # all-full must queue fleet-wide, not 503 before admission runs.
                    fb, fb_plan = _fleet_fallback(model, hint, hermes_req, _proxy_queue_wait(request))
                    back = _site_back_soon(fb_plan) if fb is None else None
                    if back is not None and (getattr(request.state, "queue_deadline", None) is None
                                             or request.state.queue_deadline > time.monotonic()):
                        # the only place with this model said "all PCs busy" a moment ago: wait for it in the queue
                        target, selection_cap = back, None
                        route_reason = "site busy a moment ago: waiting in the queue for one of its PCs"
                    elif fb is not None:
                        target = UPSTREAM if fb == _queue_key(UPSTREAM, state["gpu"].snapshot()) else fb
                        selection_cap = None
                        route_reason = "every capable host busy: queueing fleet-wide"
                    elif (held_urls := _held_urls(fb_plan)) and _proxy_queue_wait(request) > 0:
                        # nobody can start it now, but every capable host is only temporarily blocked
                        # (yielded, busy with another model, ...): hold it in the fleet-wide queue
                        held = True
                        target, selection_cap = _hold_target(held_urls), None
                        route_reason = "only temporary blockers: holding in the fleet-wide queue"
                    elif _self_yield_blocks():
                        return _yield_refusal(model, fb_plan)
                    else:
                        why = fb_plan.why() if fb_plan else "no hosts"
                        events.log("routing", chosen_upstream="refused", model=model, status=503,
                                   scores=fleet_admission.scores(fb_plan) if fb_plan and not isinstance(fb_plan, _PlanFailed) else None,
                                   why=(f"routing failed: {why}" if isinstance(fb_plan, _PlanFailed) else f"no capable device: {why}"))
                        return _unknown_model_404(model) or _refusal_503(model, fb_plan)
                if target is None:
                    return JSONResponse({"error": "no capable device available"}, status_code=503,
                                        headers={"Retry-After": "3"})
                if target == UPSTREAM and model and _local_hard_big(model) and _fleet_wide_on():
                    # Too big for this GPU, but a capable peer that is merely busy can still take it:
                    # queue there (up to the caller's wait limit) instead of shedding.
                    fb, _bp = _fleet_fallback(model, hint, hermes_req, _proxy_queue_wait(request))
                    if fb is not None and fb != _queue_key(UPSTREAM, state["gpu"].snapshot()):
                        target, selection_cap = fb, None
                        route_reason = "too big for this GPU; queueing on a busy capable host"
                if target == UPSTREAM and model and _local_hard_big(model):
                    # The local GPU (fleet_hosts.json "max_model_gb" + "max_model_hard") cannot hold this model and
                    # nobody else can take it right now (yielded / busy / failing): shed with Retry-After rather than
                    # loading it here and spilling to CPU. Callers fail over to their next provider or retry.
                    events.log("routing", chosen_upstream="shed", model=model, status=503,
                               why="model too big for this GPU (max_model_hard) and no other host can serve it now; Retry-After 30s")
                    return _short_503(model, 30, {"X-Fleet-Busy": "big-model"})
            # Only this host can pin a requested window (peer stores may be read-only), so a /v1
            # request asking for num_ctx stays local unless the GPU is leased for a render.
            # A peer FRONT (:11434) pins num_ctx itself (same code), so only raw-Ollama
            # peers (:11435, e.g. sonic) need this local pin. Pinning everything local
            # was keeping every Hermes /v1 call (they all carry num_ctx) on the 16 GB GPU.
            _big = False
            try:  # models the local GPU cannot hold (max_model_gb) must never be pinned back to this host
                _g = state.get("gpu")
                _sz = (_g.model_sizes.get(model) or _g.model_sizes.get(f"{model}:latest")) if (_g and model) else None
                _cap = float((_host_cfg_for(UPSTREAM) or {}).get("max_model_gb") or 0)
                _big = bool(_sz and _cap and _sz > _cap)
            except Exception:
                _big = False
            if (os.environ.get("DEVICE_SELECT") != "weakest_capable" and not _big and target != UPSTREAM and not held and not str(target).rstrip("/").endswith(":11434")
                    and not _self_yield_blocks() and not _self_model_off(model)
                    and path.startswith("/v1/") and isinstance(opts, dict)
                    and isinstance(opts.get("num_ctx"), int) and opts["num_ctx"] > 4096 and not _read_lease()):
                events.log("routing", chosen_upstream="local", model=model,
                           why=f"num_ctx {opts['num_ctx']} requested: only local can pin the window")
                target = UPSTREAM
                strict_target = True
        else:
            target = UPSTREAM
        gpu = state.get("gpu")
        lease = _read_lease() if routed else None
        if lease:
            client = request.client.host if request.client else ""
            from_peer = gpu is not None and any(
                client and not h.get("is_self") and f"//{client}:" in str(h.get("url")) for h in gpu.snapshot())
            if target == UPSTREAM or from_peer:
                why = (f"gpu leased by {lease.get('holder')} ("
                       f"{'forwarded by a peer' if from_peer else 'no peer can take it'}); refusing instead of loading a model here")
                events.log("routing", chosen_upstream="refused", why=why, model=model, client=client)
                return JSONResponse({"error": "this host's GPU is reserved for a render; retry later or use another provider",
                                     "lease_until": lease.get("until")}, status_code=503, headers={"Retry-After": str(_proxy_lease_retry_after())})
        if (routed and target == UPSTREAM and _self_yield_blocks() and not pinned
                and not request.headers.get(HOP_HEADER) and _fleet_wide_on() and not strict_target):
            # This host's user is active: never serve locally. The fleet chooser excludes
            # this host while yielded, so pick the best other capable host (busy or not)
            # and let admission wait fleet-wide for the first free slot. Refuse only when
            # no other host can run the model at all.
            fb, fb_plan = _fleet_fallback(model, hint, hermes_req, _proxy_queue_wait(request))
            if fb is not None and fb != _queue_key(UPSTREAM, gpu.snapshot()):
                target, selection_cap = fb, None
                route_reason = "this host yielded to its user: queueing fleet-wide"
            elif (held_urls := _held_urls(fb_plan)) and _proxy_queue_wait(request) > 0:
                held = True
                target, selection_cap = _hold_target(held_urls), None
                route_reason = "this host yielded to its user; other hosts only temporarily blocked: holding in the fleet-wide queue"
            else:
                return _yield_refusal(model, fb_plan)
        if routed and target == UPSTREAM and _self_yield_blocks() and not pinned and not request.headers.get(HOP_HEADER):
            # This host's user is active: wait (up to the caller's queue limit) for another eligible
            # host to free up, never serve locally. Hermes /v1 callers get the short JEV_V1_MAX_WAIT.
            _deadline = time.monotonic() + _proxy_queue_wait(request)
            while target == UPSTREAM and _self_yield_blocks() and time.monotonic() < _deadline:
                await asyncio.sleep(3.0)
                if await request.is_disconnected():
                    return Response(status_code=499)
                target = _pick_upstream(model, expect_tokens=expect, hint=hint)
                route_reason = getattr(state.get("gpu"), "_last_note", "selected")
                selection_cap = getattr(state.get("gpu"), "_device_cap", None) if os.environ.get("DEVICE_SELECT") == "weakest_capable" else None
                if target is None:
                    # every capable host busy right now (not absent): keep waiting until the deadline
                    target = UPSTREAM
        if routed and target == UPSTREAM and _self_yield_blocks():
            st = _yield_status()
            left = max(1, int((st.get("yield_until") or 0) - time.time()))
            events.log("routing", chosen_upstream="refused", model=model, status=503,
                       why=(f"host yielded to a human user ({st.get('yield_reason')}, until {st.get('yield_until')}); "
                            f"no other host could take it"))
            return _unknown_model_404(model) or _short_503(model, min(left, 30), {"X-Fleet-Yielded": "1"})
        def _route_headers_for(target, reason):
            if not (routed and os.environ.get("DEVICE_SELECT") == "weakest_capable"):
                return {}
            host = next((h for h in (gpu.snapshot() if gpu else [])
                         if (target == UPSTREAM and h.get("is_self")) or (h.get("url") or "").rstrip("/") == str(target).rstrip("/")), {})
            return {
                "x-served-by": host.get("name") or (FLEET_SELF_NAME or socket.gethostname()
                                                    if target == UPSTREAM else target),
                "x-route-reason": str(reason or "selected").split(';', 1)[0][:120],
            }
        route_headers = _route_headers_for(target, route_reason)
        site_plan: dict = {}

        def _site_window(target):
            """num_ctx a site controller target is served at: the planner's per-PC fit, else a fresh one."""
            ctx = fleet_admission.REQUEST_CTX.get()
            if gpu is None or target == UPSTREAM or not ctx or not ctx.get("adjust") or not _is_site(gpu, target):
                return None
            p = site_plan.get("plan")
            row = next((r for u, r in (getattr(p, "report", None) or {}).items()
                        if str(u).rstrip("/") == str(target).rstrip("/")), None)
            if row and row.get("num_ctx"):
                return row["num_ctx"]
            h = next((h for h in gpu.snapshot() if (h.get("url") or "").rstrip("/") == str(target).rstrip("/")), {})
            members = (gpu.state.get(h.get("name")) or {}).get("members")
            size = (gpu.model_sizes.get(model) or gpu.model_sizes.get(f"{model}:latest")) if model else None
            _s, pcs, _sk = fleet_admission.controller_members(members, model, size, fleet_admission.knobs(placement),
                                                              aggregate=h.get("models"), ctx=ctx)
            return pcs[0].get("num_ctx") if pcs else None

        async def _shape_for(target, body, with_suppress):
            """Per-target body (num_ctx variant / native /api/chat). Re-run when admission re-picks the host."""
            v1_native = None
            try:
                llama = bool(gpu is not None and target != UPSTREAM and (gpu.host_cfg(target) or {}).get("backend") == "llama_server")
            except Exception:
                llama = False
            if llama:
                # llama-server: same path, body untouched (no Ollama keep_alive, no pinned num_ctx variants).
                return body, with_suppress, None
            if (routed and isinstance(with_suppress, dict) and with_suppress and not pinned and target != UPSTREAM
                    and "keep_alive" not in with_suppress):
                # A remote host unloads after Ollama's 5 min default; a cold 22 GB glm load took 16 s and
                # tripped client timeouts. Never overrides a caller's keep_alive (0 = unload stays 0).
                ka = _remote_keep_alive()
                if ka is not None:
                    with_suppress = {**with_suppress, "keep_alive": ka}
                    body = json.dumps(with_suppress).encode()
            if routed and with_suppress and not pinned:
                patch = await _num_ctx_variant(path, with_suppress, target, site_n=_site_window(target))
                v1_native = None
                if isinstance(patch, str):
                    body = json.dumps({**with_suppress, "model": patch}).encode()
                elif isinstance(patch, dict) and "v1_native" in patch:
                    if path in ("/v1/chat/completions", "/v1/completions"):
                        convert = _openai_to_native_chat if path == "/v1/chat/completions" else _openai_to_native_generate
                        native = convert(with_suppress, patch["v1_native"], patch.get("model"))
                        if native:
                            v1_native = native
                            body = json.dumps(native).encode()
                            with_suppress = native
                            key = (target, model, patch["v1_native"])
                            if isinstance(key[1], str) and key not in _v1_native_logged:
                                _v1_native_logged.add(key)
                                events.log("routing", chosen_upstream=target, model=model,
                                           why=(f"this host cannot store pinned variants — serving "
                                                f"OpenAI shape via native {_native_path(native)} at num_ctx {patch['v1_native']}"))
                    else:
                        # Not a shape we can convert; degrade (daemon default window), keep OpenAI passthrough.
                        events.log("routing", chosen_upstream=target, model=model,
                                   why=f"cannot pin on this host ({patch.get('model') or 'variant create failed'}); serving default window")
                elif isinstance(patch, dict):
                    with_suppress = {**with_suppress, **patch}
                    body = json.dumps(with_suppress).encode()
            return body, with_suppress, v1_native
        _orig_body, _orig_ws = body, with_suppress
        # Fleet-wide admission may grant a different host than the first pick, so the
        # num_ctx variant / native shaping runs once, for the granted host, after admission.
        fleet_wide_planned = (routed and gpu is not None and fleet_admission.knobs(placement)["enabled"] and not pinned
                              and not strict_target and not request.headers.get(HOP_HEADER)
                              and hasattr(state.get("queue"), "acquire_any"))
        if fleet_wide_planned:
            v1_native = None
        else:
            body, with_suppress, v1_native = await _shape_for(target, body, with_suppress)
        queue_target = _queue_key(target, gpu.snapshot()) if gpu is not None else target
        def _placement_device_for(url):
            key = str(url or "").rstrip("/")
            host = next((h for h in (gpu.snapshot() if gpu else [])
                         if str(h.get("url") or "").rstrip("/") == key), None)
            if not host and target == UPSTREAM:
                host = next((h for h in (gpu.snapshot() if gpu else []) if h.get("is_self")), None)
            card = max((host or {}).get("gpus") or [], key=lambda g: g.get("memory_total_mb") or 0, default={})
            return ({"host": (host or {}).get("name"), "name": (host or {}).get("name"),
                     "gpu": int(card.get("index") or 0), "url": (host or {}).get("url"),
                     "vram_total_mb": card.get("memory_total_mb"), "vram_used_mb": card.get("memory_used_mb")}
                    if host else None)
        request.state.chosen_url = queue_target if target != UPSTREAM else None
        if routed and target != UPSTREAM:
            headers[HOP_HEADER] = "1"
            headers["X-Fleet-Hot-Temp-C"] = str(fleet_admission.knobs(placement)["hot_c"])
            headers.pop("x-fleet-device-pin", None)
            if zed_req:
                headers[YIELD_EXEMPT_HEADER] = "1"
        # PASS K: real proxy lifecycle; unknown site PC/GPU attribution stays null.
        from dashboard_api import route_event
        route_id = getattr(request.state, 'route_id', None) or __import__('uuid').uuid4().hex
        request.state.route_id = route_id
        route_start = None
        route_queued = time.time()  # LIVE ROUTING: real admission start, reused by every phase.
        if getattr(request.state, "enqueued_at", None) is None:
            request.state.enqueued_at = time.monotonic()  # stamped once; later failover attempts keep it
        def _route_device_for(tgt, qkey):
            """Dashboard device id for a route event; never null (ghost rows had device=None
            when this host served from its own Ollama, whose URL has no registry entry)."""
            cfg = (gpu.host_cfg(qkey) or {}) if gpu is not None and hasattr(gpu, 'host_cfg') else {}
            tunnel = bool(cfg.get('tunnel')) or '.tunnel.fleet' in (cfg.get('url') or '') or '.tunnel.fleet' in str(qkey or '')
            if cfg.get('device_id'):
                return cfg['device_id'], cfg
            row = next((h for h in (gpu.snapshot() if gpu is not None else [])
                        if (h.get('url') or '').rstrip('/') == str(qkey or '').rstrip('/')), {})
            name = cfg.get('name') or row.get('name')
            if tgt == UPSTREAM or row.get('is_self'):
                return 'server:' + (name or os.environ.get("FLEET_SELF_NAME") or __import__('socket').gethostname()), cfg
            if name:
                return ('controller:' if tunnel else 'server:') + name, cfg
            return 'url:' + str(qkey or tgt), cfg
        route_device, route_cfg = _route_device_for(target, queue_target)
        route_done = False
        route_pc = None
        def emit_route(phase, keep_start=False):
            nonlocal route_start, route_done
            if phase in ('finished', 'error'):
                if route_done:
                    return  # exactly one terminal event per request
                route_done = True
            if phase == 'started' and not keep_start:
                route_start = time.time()
            request.state.route_device, request.state.route_pc = route_device, route_pc  # quality rows (fleet_quality)
            if routed:
                route_event(events, route_id, model, phase, device=route_device,
                            gpu_index=route_cfg.get('gpu_index'), queued_at=route_queued,
                            started_at=route_start, pc=route_pc,
                            fallback_from=getattr(request.state, 'route_previous_device', None),
                            offload=place["offload"])
                if phase == 'error':
                    request.state.route_previous_device = route_device
        def on_site_pick(pc):
            """The site controller named the PC it picked (tunnel "pick" frame), before that PC answered:
            the running route row names the PC now, so the Live tab shows the request on that PC at once."""
            nonlocal route_pc
            pc = re.sub(r'[^A-Za-z0-9._-]', '', str(pc or ''))[:64]
            if (not pc or route_done or route_start is None or pc == route_pc
                    or pc == str(route_device).split(':', 1)[-1]):
                return
            route_pc = pc
            emit_route('started', keep_start=True)
        pick_ext = {"fleet_on_pick": on_site_pick}   # read only by the tunnel transport (fleet_tunnel.PICK_EXTENSION)
        upstream_path = _native_path(v1_native) if v1_native is not None else path
        url = f"{target}{upstream_path}"
        # Per-request timeout belongs on build_request(): httpx >=0.20 stores
        # it in request.extensions and send() deliberately has no timeout kwarg.
        # The shared client keeps its 600 s timeout for non-inference traffic.
        req = state["client"].build_request(
            request.method, url, headers=headers, content=body,
            params=dict(request.query_params),
            timeout=httpx.Timeout(_read_limit(), connect=5.0),
            extensions=pick_ext,
        )
        if routed and gpu is not None:
            # ---- admission control ------------------------------------------
            # Bound concurrent inference per upstream so a burst of large-prompt
            # requests waits a SHORT, bounded time at the front and then gets a
            # fast honest 503. Without this the daemon's OLLAMA_NUM_PARALLEL
            # slots serialise them for minutes, every client hits its own 60 s
            # timeout, retries, and the queue never drains (observed: 26k-token
            # prefills stacked 4 deep on one 16 GB GPU => 350-430 s replies).
            cap = _target_cap(gpu, queue_target)
            queue = state.get("queue")
            wait_s = _proxy_queue_wait(request)
            _model_size = gpu.model_sizes.get(model) or gpu.model_sizes.get(f"{model}:latest") if model else None
            _tier = device_select.infer_tier(model, _model_size, hint)
            # The placement setting supplies the heavy-tier default.  An explicit
            # client cap or legacy server env remains a hard operator override.
            if _tier == "heavy" and not request.headers.get("X-Client-Max-Wait"):
                wait_s = max(wait_s, placement.setting("heavy_wait_s"))
            if getattr(request.state, "queue_deadline", None) is None:
                request.state.queue_deadline = time.monotonic() + wait_s     # one queue budget per request
            elif getattr(request.state, "requeued", False):
                # back in the queue after a site's "all PCs busy": only what is left of the same budget
                wait_s = max(0.0, min(wait_s, request.state.queue_deadline - time.monotonic()))
            prio = fleet_lb.classify_priority(request.headers, path)
            who = fleet_lb.client_key(request.headers, request.client.host if request.client else None)
            emit_route('queued')  # PASS K: entered real admission queue
            # Fleet-wide admission: wait for the first free slot on ANY capable host
            # (re-evaluated while queued), not only on the scheduler's first choice.
            fleet_wide = fleet_wide_planned  # decided before shaping (shaping waits for the grant)
            admit_box: dict = {}
            choose = None
            if fleet_wide:
                choose = _fleet_chooser(model, queue_target, hint, hermes_req, time.monotonic() + wait_s,
                                        selection_cap or cap, admit_box, enqueued_at=request.state.enqueued_at)
                try:
                    choose()
                except Exception:
                    admit_box.pop("plan", None)
                p0 = admit_box.get("plan")
                if fleet_placement.REQUEST_PIN.get() and (admit_box.get("pin_error") or not (p0 and p0.candidates)):
                    reason = admit_box.get("pin_error") or next(
                        (str(r.get("reason")) for r in (p0.report or {}).values() if r.get("reason")),
                        "not-fitting")
                    if getattr(request.state, "placement_reservation", None):
                        placement.release_reservation(request.state.placement_reservation, "strict pin rejected")
                    emit_route('error')
                    return JSONResponse(
                        {"error": f"pinned device {fleet_placement.REQUEST_PIN.get()} unavailable: {reason}"},
                        status_code=503)
                reserve_options = list(p0.candidates if p0 is not None else [])
                if not reserve_options and p0 is not None:
                    reserve_options = [u for u in p0.transient if any(
                        word in str((p0.report.get(u) or {}).get("reason") or "")
                        for word in ("full", "busy", "measured free"))]
                if (_tier == "heavy" and wait_s > 0 and reserve_options
                        and getattr(request.state, "placement_reservation", None) is None):
                    reserve_url = reserve_options[0]
                    reserve_row = next((h for h in gpu.snapshot()
                                        if (h.get("url") or "").rstrip("/") == (reserve_url or "").rstrip("/")), None)
                    if reserve_row:
                        reserve_card = max(reserve_row.get("gpus") or [],
                                           key=lambda g: g.get("memory_total_mb") or 0, default={})
                        request.state.placement_reservation = placement.reserve(
                            str(reserve_row.get("name")), int(reserve_card.get("index") or 0), model,
                            min(wait_s, placement.setting("heavy_wait_s")))
                # A site that answered "all PCs busy" a moment ago is only out for a few seconds: wait for it in
                # the queue instead of answering "no capable device" when it is the only place with this model.
                site_back_soon = bool(wait_s > 0 and _site_back_soon(p0) is not None)
                held_urls = _held_urls(p0) if (p0 is not None and wait_s > 0) else []
                if held_urls:
                    # every capable host is only temporarily blocked: wait in the queue (the chooser re-plans on
                    # every dispatch) for a slot, a lifted yield or an acceptable eviction; never a yielded host
                    held = True
                    _log_hold(model, p0, held_urls, wait_s, who)
                if p0 is not None and not p0.candidates and not site_back_soon and not held_urls:
                    # Nobody can run it at all (not merely busy): answer now instead of
                    # holding the caller for the whole queue window.
                    emit_route('error')
                    if _self_yield_blocks():
                        return _yield_refusal(model, p0)
                    events.log("routing", chosen_upstream="refused", model=model, client=who, status=503,
                               scores=fleet_admission.scores(p0), why=f"no capable device: {p0.why()}")
                    return _unknown_model_404(model) or _refusal_503(model, p0)
                acq = asyncio.ensure_future(queue.acquire_any(queue_target, choose, priority=prio, client=who, timeout=wait_s))
            else:
                acq = asyncio.ensure_future(queue.acquire(queue_target, priority=prio, client=who, timeout=wait_s, capacity=selection_cap))
            gone = asyncio.ensure_future(_poll_client_disconnect(request))
            try:
                await asyncio.wait({acq, gone}, return_when=asyncio.FIRST_COMPLETED)
            except BaseException:
                acq.cancel()
                gone.cancel()
                if getattr(request.state, "placement_reservation", None):
                    placement.release_reservation(request.state.placement_reservation, "cancelled")
                raise
            if not acq.done():
                acq.cancel()
                try:
                    await acq
                except BaseException:
                    pass
                emit_route('error')  # PASS K: client left the queue
                events.log("error", path=path, model=model, stream=stream, client=who,
                           chosen_upstream=target, status=499,
                           why="client disconnected while queued for a slot",
                           duration_ms=round((time.monotonic() - t0) * 1000, 1))
                if getattr(request.state, "placement_reservation", None):
                    placement.release_reservation(request.state.placement_reservation, "client disconnected")
                return Response(status_code=499)
            gone.cancel()
            rescued = None
            try:
                slot_token = acq.result()
            except (fleet_lb.QueueFull, fleet_lb.QueueTimeout) as qexc:
                full = isinstance(qexc, fleet_lb.QueueFull)
                if fleet_wide and not full and hasattr(queue, "try_now"):
                    try:
                        # One fresh plan at the deadline: a slot that freed between the last
                        # dispatch and the timeout is taken instead of shedding.
                        rescued = queue.try_now(choose())
                    except Exception:
                        rescued = None
                if rescued is not None:
                    slot_token = rescued
                    events.log("routing", chosen_upstream=rescued[0], model=model, client=who,
                               why=f"queue wait limit {wait_s:.0f}s reached, but a fresh plan found a free slot on {rescued[0]}; not shed")
                else:
                    if getattr(request.state, "placement_reservation", None):
                        placement.release_reservation(request.state.placement_reservation, "queue timeout")
                    emit_route('error')  # PASS K: actual admission rejection
                    ra = queue.retry_after(queue_target, _proxy_busy_retry_after())
                    if held:
                        _pn = admit_box.get("plan")
                        ra = _hold_retry_after(_pn, list(getattr(_pn, "transient", None) or [])) or ra
                    shed_scores = None
                    if fleet_wide and not full:
                        plan_now = admit_box.get("plan")
                        shed_scores = fleet_admission.scores(plan_now) if plan_now else None
                        why = (f"no capable host had a free slot for {wait_s:.0f}s (queue wait limit; "
                               f"tier={admit_box.get('tier')}): " + (plan_now.why() if plan_now else f"{queue_target} at capacity {cap}"))
                    else:
                        why = (f"queue full ({qexc})" if full else
                               f"{queue_target} at capacity {cap} for {wait_s:.0f}s (queue wait limit)")
                    events.log("routing", chosen_upstream="shed", model=model, client=who, scores=shed_scores,
                               why=f"{why}; {queue.depth()} still queued; Retry-After {ra}s")
                    if fleet_lb.is_interactive(request.headers):
                        # Editors print the body: one line; the per-host reasons are in events.db.
                        return _short_503(model, ra)
                    return JSONResponse(
                        {"error": f"fleet busy: {why}; retry in {ra}s",
                         "retry_after": ra, "queue_depth": queue.depth()},
                        status_code=503, headers={"Retry-After": str(ra)})
            if getattr(request.state, "placement_reservation", None):
                placement.release_reservation(request.state.placement_reservation, "admitted")
                request.state.placement_reservation = None
            if fleet_wide:
                granted_url, slot_token = slot_token
                first_choice = queue_target
                _pl = admit_box.get("plan")
                place["offload"] = bool(((getattr(_pl, "report", None) or {}).get(granted_url) or {}).get("offload"))
                if granted_url != queue_target:
                    plan_now = admit_box.get("plan")
                    rep = plan_now.report if plan_now else {}
                    def _desc(u):
                        r = rep.get(u) or {}
                        return f"{r.get('name', u)} ({r.get('reason') or 'n/a'})"
                    events.log("routing", chosen_upstream=granted_url, model=model, client=who,
                               scores=fleet_admission.scores(plan_now) if plan_now else None,
                               why=(f"re-pick after {time.monotonic() - t0:.1f}s: first choice {_desc(queue_target)}; took "
                                    f"{_desc(granted_url)}; cold-load est {plan_now.cold_load_s if plan_now else 'n/a'}s, "
                                    f"best warm wait {plan_now.best_warm_wait_s if plan_now else 'n/a'}s; tier={admit_box.get('tier')}"
                                    + _yield_exempt_note(granted_url)))
                # Always shape for the granted host (shaping was deferred until now).
                try:
                    self_url = _queue_key(UPSTREAM, gpu.snapshot())
                    target = UPSTREAM if granted_url == self_url else granted_url
                    queue_target = granted_url
                    request.state.chosen_url = queue_target if target != UPSTREAM else None
                    if target != UPSTREAM:
                        headers[HOP_HEADER] = "1"
                        if zed_req:
                            headers[YIELD_EXEMPT_HEADER] = "1"
                    else:
                        headers.pop(HOP_HEADER, None)
                        headers.pop(YIELD_EXEMPT_HEADER, None)
                    route_device, route_cfg = _route_device_for(target, queue_target)
                    route_pc = None
                    if granted_url != first_choice:
                        route_reason = f"re-picked {granted_url} after {time.monotonic() - t0:.1f}s (first choice {first_choice} busy)"
                    route_headers = _route_headers_for(target, route_reason)
                    site_plan["plan"] = admit_box.get("plan")
                    body, with_suppress, v1_native = await _shape_for(target, _orig_body, _orig_ws)
                    upstream_path = _native_path(v1_native) if v1_native is not None else path
                    url = f"{target}{upstream_path}"
                    req = state["client"].build_request(
                        request.method, url, headers=headers, content=body,
                        params=dict(request.query_params),
                        timeout=httpx.Timeout(_read_limit(), connect=5.0),
                        extensions=pick_ext,
                    )
                except BaseException:
                    gpu.end_request(granted_url, slot_token)
                    raise
            emit_route('routed')  # LIVE ROUTING: slot acquired; chosen target is now admitted.
        else:
            slot_token = None
            emit_route('routed')
        status = None
        send_watch = None
        placement_device = None
        placement_outcome_recorded = False
        def _placement_outcome(success, reason):
            nonlocal placement_outcome_recorded
            if placement_outcome_recorded or not placement_device:
                return
            placement_outcome_recorded = True
            placement.breaker_result(placement_device["host"], placement_device["gpu"], bool(success), reason)
            if success and model:
                placement.note_loaded(placement_device, model)
        try:
            # A client may abort while the upstream is still producing headers
            # (cold model load can take minutes). The streaming watcher below
            # starts only after send() returns, so race send() itself here —
            # otherwise the slot booked above leaks until the read timeout.
            emit_route('started')  # PASS K: actual upstream send
            placement_device = _placement_device_for(queue_target) if routed else None
            if placement_device:
                placement.breaker_state(placement_device["host"], placement_device["gpu"], claim_probe=True)
            send_task = asyncio.ensure_future(state["client"].send(req, stream=True))
            send_watch = asyncio.ensure_future(_poll_client_disconnect(request))
            try:
                await asyncio.wait({send_task, send_watch},
                                   return_when=asyncio.FIRST_COMPLETED)
            except BaseException:
                send_task.cancel()
                raise
            if send_watch.done() and not send_task.done():
                # Client gone before headers: abandon the upstream call and
                # release our admission slot immediately.
                send_task.cancel()
                emit_route('error')
                if routed and gpu is not None:
                    gpu.end_request(queue_target, slot_token)
                events.log("error", path=path, model=model, stream=stream,
                           client=request.client.host if request.client else None,
                           chosen_upstream=target, status=499,
                           why="client disconnected during upstream send — slot released",
                           duration_ms=round((time.monotonic() - t0) * 1000, 1))
                return Response(status_code=499)
            send_watch.cancel()
            resp = send_task.result()
            status = resp.status_code
            if target == UPSTREAM and not diagnostic:  # tracked so a yielded host can abort in-flight work (user_yield.inflight_abort_s)
                state.setdefault("local_resps", set()).add(resp)
            buffered = False
            if routed and gpu is not None and target != UPSTREAM and model and status in (429, 503):
                # A site controller's 503 may be a capacity refusal for THIS model ("no PC
                # available"): read the small body to tell it apart from a real failure. Any
                # peer is checked (a controller may be reached through a peer front, or not yet
                # report members); only the controller's own wording counts as a refusal.
                resp, raw = await _buffer_peer_error(resp)
                buffered = True
                text = raw[:4096].decode("utf-8", "replace")
                refused_model = fleet_admission.is_site_refusal(status, text)
                if refused_model or fleet_admission.is_site_yield(status, text):
                    gpu.end_request(queue_target, slot_token)
                    if refused_model:
                        # every PC busy: the request is still queued here, so its row goes back to "queued"
                        # (no error row); _proxy puts it back into the admission queue
                        route_start = route_pc = None
                        emit_route('queued')
                        request.state.route_previous_device = route_device
                        request.state.site_requeue = True
                    else:
                        emit_route('error')  # this attempt is over; the re-pick is a new route row
                    ttl = fleet_admission.knobs(placement)["site_refusal_ttl_s"]
                    if refused_model:
                        gpu.note_site_refusal(queue_target, model, ttl)
                    site_name = next((h.get("name") for h in gpu.snapshot()
                                      if (h.get("url") or "").rstrip("/") == str(queue_target).rstrip("/")), queue_target)
                    detail = " ".join(text.split())[:160]
                    what = (f"site refused this model: {site_name} answered {status} ({detail}); {model} treated as "
                            f"unavailable there for {ttl:.0f}s, other models stay routable, host health unchanged; re-picking"
                            if refused_model else
                            f"site yielded: {site_name} answered {status} ({detail}); nothing remembered about {model}, "
                            f"host health unchanged; re-picking")
                    events.log("routing", chosen_upstream=queue_target, model=model, status=status,
                               client=request.client.host if request.client else None, why=what)
                    request.state.site_refused_url = queue_target
                    return JSONResponse({"error": f"site {site_name} has no PC for {model} right now ({detail})"},
                                        status_code=status, headers={"Retry-After": "3"})
                # Not a refusal: the rebuilt response hands the already-read body on.
            if routed and model and status in (401, 403) and client_errors.is_cloud(model) and not buffered:
                # An Ollama cloud model on a host that is not signed in to ollama.com. A 401 would make
                # the editor blame its own API key: name the host, stop advertising the model there.
                resp, raw = await _buffer_peer_error(resp)
                if gpu is not None:
                    gpu.end_request(queue_target, slot_token)
                emit_route('error')
                hname = target if target == UPSTREAM else queue_target
                for h in (gpu.snapshot() if gpu is not None else []):
                    if (target == UPSTREAM and h.get("is_self")) or (
                            (h.get("url") or "").rstrip("/") == str(queue_target).rstrip("/")):
                        hname = h.get("name") or h.get("url") or hname
                        _CLOUD_REFUSALS.note(h.get("name") or h.get("url"), model)
                msg = client_errors.cloud_message(model, hname)
                events.log("request", path=path, model=model, stream=stream,
                           client=request.client.host if request.client else None, chosen_upstream=target,
                           status=502, why=f"{msg} [{client_errors.upstream_reason(status, raw)}]",
                           duration_ms=round((time.monotonic() - t0) * 1000, 1))
                return JSONResponse({"error": msg}, status_code=502)
            if (routed and gpu is not None and target != UPSTREAM
                    and not getattr(request.state, "tried", None)
                    and (status in (404, 502, 503, 504))
                    and (not resp.headers.get("retry-after") or resp.headers.get("x-fleet-yielded"))):
                # Peer cannot serve (model missing / daemon down behind its front):
                # nothing reached the client yet, so hand the job to _proxy for a retry elsewhere.
                gpu.end_request(queue_target, slot_token)
                emit_route('error')  # this attempt is over; the retry is a new route row
                if status != 404:
                    gpu.note_upstream_fail(queue_target)
                await resp.aclose()
                request.state.failover_url = queue_target
                return JSONResponse({"error": f"peer {queue_target} answered {status}"}, status_code=status)
            if routed and gpu is not None and status >= 500:
                # Mark the host sick: an upstream 5xx (e.g. ollama failed to
                # load the model) triggers a pick_host cooldown so the next
                # burst of traffic stops landing here.
                gpu.note_upstream_fail(queue_target)
                _placement_outcome(False, f"upstream HTTP {status}")
            if routed and (route_cfg.get('tunnel') or str(route_device).startswith('controller:')):
                served = re.sub(r'[^A-Za-z0-9._-]', '', resp.headers.get('x-served-by') or resp.headers.get('x-fleet-pc') or '')[:64]
                if served and served != str(route_device).split(':', 1)[-1] and served != route_pc:
                    route_pc = served  # the controller named the PC that serves this request
                    if not route_done:
                        emit_route('started', keep_start=True)  # same request, same start: the running row now names its PC
            fwd = {k: v for k, v in resp.headers.items() if k.lower() not in HOP}
            # Set only headers; leave the streaming iterator untouched. A peer's
            # serving identity is more precise (e.g. a controller's worker).
            if route_headers:
                fwd.setdefault("x-served-by", route_headers["x-served-by"])
                fwd["x-route-reason"] = route_headers["x-route-reason"]
            else:
                fwd.pop("x-served-by", None)
                fwd.pop("x-route-reason", None)
            media_type_out = resp.headers.get("content-type")
            conv = None
            if (v1_native is not None and isinstance(model, str)
                    and 200 <= (status or 0) < 300):
                # The request was converted to native /api/chat; re-shape the
                # native response (NDJSON / one JSON doc) back into the OpenAI
                # /v1 payload the caller actually asked for.
                conv = (_v1_native_completions_relabeler if "prompt" in v1_native else _v1_native_relabeler)(
                    model, bool(v1_native.get("stream")))
                fwd = {k: v for k, v in fwd.items() if k.lower() not in ("content-length",)}
                media_type_out = ("text/event-stream" if v1_native.get("stream")
                                  else "application/json")
            iter_state = {"started": False}

            async def _route_guard():
                # Runs after the response (also when the client vanished before the body
                # was ever iterated, so the generator's finally never ran): close the route
                # row and free the slot exactly once.
                if route_done:
                    return
                emit_route('error')
                if not iter_state["started"] and routed and gpu is not None and slot_token is not None:
                    gpu.end_request(queue_target, slot_token)
                events.log("error", path=path, model=model, stream=stream,
                           client=request.client.host if request.client else None,
                           chosen_upstream=target, status=499,
                           why="response closed before the stream finished (client disconnected)",
                           duration_ms=round((time.monotonic() - t0) * 1000, 1))

            async def _iter_with_release():
                iter_state["started"] = True
                completed = False
                first_ts = None
                body_bytes = 0
                tail = b""
                err_why = None
                upstream_iter = _single_chunk(resp.content) if buffered else resp.aiter_raw()
                watch_task = asyncio.ensure_future(_poll_client_disconnect(request))
                chunk_task = None
                nocontent_max = _peer_nocontent_max_s() if (routed and gpu is not None and target != UPSTREAM and not buffered) else 0.0
                nocontent_until = time.monotonic() + nocontent_max
                content_seen = nocontent_max <= 0
                try:
                    while True:
                        chunk_task = asyncio.ensure_future(upstream_iter.__anext__())
                        limit_s, nocontent_hit = _read_limit(first_ts), False
                        if not content_seen:
                            left = max(0.01, nocontent_until - time.monotonic())
                            if left < limit_s:
                                limit_s, nocontent_hit = left, True
                        try:
                            done, _ = await asyncio.wait(
                                {chunk_task, watch_task},
                                timeout=limit_s,
                                return_when=asyncio.FIRST_COMPLETED)
                        except BaseException:
                            chunk_task.cancel()
                            raise
                        if watch_task in done:
                            # The client aborted before we wrote a byte to it:
                            # Starlette sees no send failure, so without this
                            # watcher the generator would sit on the upstream
                            # read (600 s client timeout) holding the slot.
                            chunk_task.cancel()
                            err_why = "client disconnected - upstream stream abandoned"
                            break
                        if chunk_task not in done:
                            # Upstream has not produced a byte within the read
                            # timeout: stop holding an admission slot for it.
                            chunk_task.cancel()
                            phase = "first byte" if first_ts is None else "next chunk (idle stream)"
                            if nocontent_hit:
                                # a peer front that only sends keepalive no-ops is up but its backend is stuck:
                                # free the slot and count the failure instead of holding it for the whole budget
                                err_why = (f"peer front sent only keepalive bytes, no response content, for "
                                           f"FLEET_PEER_NOCONTENT_MAX_S={nocontent_max:g}s - abandoning stream, host flagged as wedged")
                                gpu.note_upstream_fail(queue_target)
                                if state.get("health") is not None:
                                    state["health"].record_failure(queue_target, err_why, hard=True)
                                break
                            if routed:
                                # Budget spent. Only a host that never sent a byte is flagged wedged:
                                # a long generation that is still streaming says nothing bad about it.
                                err_why = (f"request budget FLEET_REQUEST_MAX_S={_request_max_s():g}s spent waiting for the "
                                           f"{phase} - abandoning stream"
                                           + (", host flagged as wedged" if first_ts is None else ""))
                            else:
                                limit = _proxy_read_timeout() if first_ts is None else _stream_idle_timeout()
                                err_why = (f"upstream {phase} timeout after {limit:g}s - "
                                           f"abandoning stream, host flagged as wedged")
                            if routed and gpu is not None and first_ts is None:
                                gpu.note_upstream_fail(queue_target)
                                if state.get("health") is not None:
                                    state["health"].record_failure(queue_target, err_why, hard=True)
                            break
                        try:
                            chunk = chunk_task.result()
                        except asyncio.CancelledError:
                            raise
                        except StopAsyncIteration:
                            completed = True
                            break
                        except BaseException as _sx:
                            err_why = f"upstream stream failed: {type(_sx).__name__}: {_sx}"
                            break
                        if first_ts is None:  # first chunk: link+sched latency
                            first_ts = time.monotonic()
                        if not content_seen and not cf_keepalive.is_heartbeat_only(chunk):
                            content_seen = True
                        body_bytes += len(chunk)
                        if tail is not None:
                            tail = (tail + chunk)[-2500:]
                            if len(tail) >= 2500:
                                tail = None  # stopped caring once we hold enough
                        if conv is not None:
                            for piece in conv(chunk):
                                yield piece
                        else:
                            yield chunk
                    if completed and conv is not None:
                        for piece in conv(b"", flush=True):
                            yield piece
                finally:
                    state.get("local_resps", set()).discard(resp)
                    # Cancel AND reap the pending chunk read and the disconnect watcher (no "Task was destroyed but
                    # it is pending"), then close the upstream iterator. Never lets a cancellation skip the release below.
                    pending = [t for t in (chunk_task, watch_task) if t is not None]
                    for t in pending:
                        if not t.done():
                            t.cancel()
                    try:
                        await asyncio.wait_for(asyncio.gather(*pending, return_exceptions=True), 5.0)
                        await asyncio.wait_for(upstream_iter.aclose(), 5.0)   # bounded: the slot release below must run
                    except BaseException:
                        pass
                    if routed and gpu is not None:
                        gpu.end_request(queue_target, slot_token)
                        if completed:
                            # Feed the smart router: measure first-byte latency
                            # and generation speed from the response.
                            if 200 <= (status or 0) < 300:
                                gpu.note_upstream_ok(queue_target)
                            first_ms = round((first_ts - t0) * 1000, 1) if first_ts else None
                            tok_s = None
                            if 200 <= (status or 0) < 300 and tail:
                                try:
                                    last_line = tail.strip().rsplit(b"\n", 1)[-1]
                                    d = json.loads(last_line)
                                    ec = d.get("eval_count")
                                    ed = d.get("eval_duration")
                                    if ec and ed:
                                        tok_s = round(ec / (ed / 1e9), 1)
                                except Exception:
                                    tok_s = None
                            if first_ms is not None or tok_s is not None:
                                gpu.record_req(queue_target, first_ms=first_ms, tok_s=tok_s)
                                mstats.note_perf(model, target, first_ms, tok_s)
                                events.log("model_perf", model=model, chosen_upstream=_canon_url(target),
                                           why=json.dumps({"ttft_ms": first_ms, "tok_s": tok_s}))
                        keep_alive = (with_suppress or {}).get("keep_alive") if isinstance(with_suppress, dict) else None
                        if completed and 200 <= status < 300 and keep_alive not in (0, "0", "0s"):
                            _remember_model(state["model_affinity"], model, queue_target, time.monotonic())
                        elif (state["model_affinity"].get(model) or {}).get("url") == queue_target:
                            state["model_affinity"].pop(model, None)
                    if routed and not completed and not err_why:
                        err_why = "client disconnected mid-stream"
                    if routed and completed and not err_why and (status or 0) >= 400:
                        # The upstream's own reason ("does not support tools", "not found"...) for events.db.
                        err_why = client_errors.upstream_reason(status, tail or b"")
                    if routed:
                        if completed:
                            _placement_outcome(bool(status is not None and status < 500 and not err_why),
                                               err_why or f"upstream HTTP {status}")
                        elif err_why and "client disconnected" not in err_why:
                            _placement_outcome(False, err_why)
                        emit_route('finished' if completed and status and 200 <= status < 400 else 'error')  # PASS K
                        extra = {"why": err_why} if err_why else {}
                        events.log("request" if completed else "error", path=path, model=model, stream=stream,
                                   client=request.client.host if request.client else None,
                                   chosen_upstream=target, status=status,
                                   duration_ms=round((time.monotonic() - t0) * 1000, 1), **extra)
                    await resp.aclose()
            return StreamingResponse(_iter_with_release(), status_code=resp.status_code,
                                     headers=fwd, media_type=media_type_out,
                                     background=BackgroundTask(_route_guard) if routed else None)
        except httpx.TimeoutException as _tex:
            _placement_outcome(False, f"upstream timeout ({type(_tex).__name__})")
            emit_route('error')  # PASS K: real upstream timeout
            if send_watch is not None and not send_watch.done():
                send_watch.cancel()
            # Upstream never responded in time (send-phase timeout — nothing
            # was streamed yet). Clean 502 instead of a stack-trace 500.
            if routed and gpu is not None:
                gpu.end_request(queue_target, slot_token)
                gpu.note_upstream_fail(queue_target)
                if state.get("health") is not None:
                    state["health"].record_failure(
                        queue_target, f"no response headers ({type(_tex).__name__})",
                        hard=not isinstance(_tex, httpx.ConnectTimeout))
            if (state["model_affinity"].get(model) or {}).get("url") == queue_target:
                state["model_affinity"].pop(model, None)
            if (routed and target != UPSTREAM and isinstance(_tex, httpx.ConnectTimeout)
                    and not getattr(request.state, "tried", None)):
                request.state.failover_url = queue_target
            events.log("error" if routed else "request", path=path, model=model, stream=stream,
                       client=request.client.host if request.client else None,
                       chosen_upstream=target, status=502,
                       why=f"upstream timeout ({type(_tex).__name__}) — host accepted but never responded",
                       duration_ms=round((time.monotonic() - t0) * 1000, 1))
            return JSONResponse(
                {"error": "upstream timeout: the chosen ollama host did not respond in time"},
                status_code=502,
            )
        except BaseException as exc:
            if not isinstance(exc, asyncio.CancelledError):
                _placement_outcome(False, f"proxy failure: {type(exc).__name__}")
            if send_watch is not None and not send_watch.done():
                send_watch.cancel()
            if routed:
                emit_route('error')  # PASS K: failed proxy execution
                if gpu is not None:
                    gpu.end_request(queue_target, slot_token)
                    gpu.note_upstream_fail(queue_target)
                    if (state["model_affinity"].get(model) or {}).get("url") == queue_target:
                        state["model_affinity"].pop(model, None)
                events.log("error", path=path, model=model, client=request.client.host if request.client else None,
                           chosen_upstream=target, why=f"proxy failure: {type(exc).__name__}: {exc}",
                           duration_ms=round((time.monotonic() - t0) * 1000, 1))
            raise

    # ------------------------------------------------------------ render hosts (ComfyUI)
    # Every front exposes its own ComfyUI at /comfy/*. The .11 front is the single entry point
    # for video clients: /render/pick chooses a host, /render/<name>/comfy/* and
    # /render/<name>/gpu/lease reach that host through its front. Clients never call peers.

    async def _relay(request: Request, url: str):
        body = await request.body()
        headers = {k: v for k, v in request.headers.items() if k.lower() not in HOP}
        req = state["client"].build_request(request.method, url, params=request.query_params,
                                            content=body, headers=headers,
                                            timeout=httpx.Timeout(600.0, connect=5.0))
        try:
            resp = await state["client"].send(req, stream=True)
        except httpx.HTTPError as e:
            return JSONResponse({"ok": False, "error": f"render host unreachable: {e}"}, status_code=502)

        async def body_iter():
            try:
                async for chunk in resp.aiter_raw():
                    yield chunk
            finally:
                await resp.aclose()
        out_headers = {k: v for k, v in resp.headers.items() if k.lower() not in HOP}
        return StreamingResponse(body_iter(), status_code=resp.status_code, headers=out_headers)

    @app.api_route("/comfy/{path:path}", methods=["GET", "POST", "DELETE"])
    async def comfy_local(path: str, request: Request):
        """This host's ComfyUI, for the .11 front only (ComfyUI runs arbitrary graphs: never open it to the LAN)."""
        if not _is_loopback(request):
            return JSONResponse({"ok": False, "error": "comfy is local-only"}, status_code=403)
        return await _relay(request, f"{COMFY_LOCAL}/{path}")

    def _render_hosts() -> list[dict]:
        gpu = state.get("gpu")
        if gpu is None:
            return [{"name": socket.gethostname(), "url": None, "is_self": True, "online": True}]
        return [h for h in gpu.snapshot() if h.get("mode", "pull") == "pull" and (h.get("is_self") or h.get("url"))]

    def _render_base(name: str) -> str | None:
        for h in _render_hosts():
            if h["name"] == name:
                return None if h.get("is_self") else str(h["url"]).rstrip("/")
        raise KeyError(name)

    @app.get("/render/hosts")
    async def render_hosts():
        """Every render host: ComfyUI reachable?, GPU lease, free VRAM."""
        async def probe(h):
            base = COMFY_LOCAL if h.get("is_self") else f"{str(h['url']).rstrip('/')}/comfy"
            try:
                r = await asyncio.wait_for(state["client"].get(f"{base}/system_stats"), timeout=4.0)
                dev = (r.json().get("devices") or [{}])[0] if r.status_code == 200 else {}
                comfy = r.status_code == 200
            except Exception:
                dev, comfy = {}, False
            lease = _read_lease() if h.get("is_self") else None
            return {"name": h["name"], "is_self": bool(h.get("is_self")), "online": h.get("online", True),
                    "comfy": comfy, "leased": bool(lease) if h.get("is_self") else bool(h.get("leased")),
                    "vram_free_gb": round(dev.get("vram_free", 0) / 1e9, 1) if dev else None}
        return {"hosts": list(await asyncio.gather(*(probe(h) for h in _render_hosts())))}

    @app.get("/render/pick")
    async def render_pick():
        """Best host for the next render: ComfyUI up and GPU not leased; prefer the one with most free VRAM."""
        hosts = (await render_hosts())["hosts"]
        ready = [h for h in hosts if h["comfy"] and h["online"]]
        free = sorted([h for h in ready if not h["leased"]], key=lambda h: -(h["vram_free_gb"] or 0))
        if free:
            return {"host": free[0]["name"], "busy": False, "hosts": hosts}
        if ready:  # all busy: queue on the first ready host (the client waits for its lease)
            return {"host": ready[0]["name"], "busy": True, "hosts": hosts}
        self_name = next((h["name"] for h in hosts if h["is_self"]), None)
        return {"host": self_name, "busy": False, "hosts": hosts, "note": "no ComfyUI reachable; client may start the local one"}

    @app.api_route("/render/{name}/comfy/{path:path}", methods=["GET", "POST", "DELETE"])
    async def render_comfy(name: str, path: str, request: Request):
        if not _is_loopback(request):
            return JSONResponse({"ok": False, "error": "render is local-only"}, status_code=403)
        try:
            base = _render_base(name)
        except KeyError:
            return JSONResponse({"ok": False, "error": f"unknown render host {name}"}, status_code=404)
        return await _relay(request, f"{COMFY_LOCAL}/{path}" if base is None else f"{base}/comfy/{path}")

    @app.api_route("/render/{name}/gpu/lease", methods=["GET", "POST", "DELETE"])
    async def render_lease(name: str, request: Request):
        try:
            base = _render_base(name)
        except KeyError:
            return JSONResponse({"ok": False, "error": f"unknown render host {name}"}, status_code=404)
        if base is None:  # this host: the normal lease (loopback rules apply)
            if request.method == "GET":
                return await gpu_lease_get()
            if request.method == "POST":
                return await gpu_lease_take(request)
            return await gpu_lease_release(request, holder=request.query_params.get("holder", ""))
        if not _is_loopback(request):
            return JSONResponse({"ok": False, "error": "lease is local-only"}, status_code=403)
        return await _relay(request, f"{base}/gpu/lease")

    # Models control page: hub.yaml models vs hosts, and a queued (never executed here) install request. Admin-only, off by default.
    try:
        import fleet_hubcontrol
        fleet_hubcontrol.register(app, events, device_inventory)
    except Exception as e:  # optional; never stop the front
        print(f"fleet_hubcontrol: NOT mounted: {e}", flush=True)

    try:  # model placement matrix + install / remove (LAN-only POSTs; see fleet_modelctl.py)
        import fleet_modelctl
        fleet_modelctl.register(app, state, UPSTREAM, events)
    except Exception as e:  # optional; never stop the front
        print(f"fleet_modelctl: NOT mounted: {e}", flush=True)

    # Fleet control channel (join / heartbeat / signed releases / admin): only when FLEET_ROLE=hub|site-hub.
    # Must be registered before the catch-all proxy route below.
    try:
        import fleet_node
        if fleet_node.enabled() and not staging:
            fleet_node.mount(app, lambda: [h.get("name") for h in (state["gpu"].hosts.load() if state.get("gpu") else [])], state)
    except Exception as e:  # never let the optional control channel stop the front
        print(f"fleet_node: control channel NOT mounted: {e}", flush=True)

    @app.api_route("/{path:path}",
                   methods=["GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"])
    async def catchall(path: str, request: Request):
        try:
            return await _proxy(request)
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            # local backend is down (stopped, crashed, conflicting unit): say so cleanly instead of a 500
            return JSONResponse({"error": f"local ollama backend unavailable: {exc.__class__.__name__}"}, status_code=503,
                                headers={"Retry-After": "10", "X-Fleet-Backend-Down": "1"})

    return app


app = _build_app()

def _ensure_self_signed(cert: str, key: str, days: int = 3650) -> bool:
    """Generate a self-signed cert/key pair if missing. Returns True on success."""
    if os.path.exists(cert) and os.path.exists(key):
        return True
    try:
        subprocess.run(
            ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
             "-days", str(days), "-subj", "/CN=ollama-fleet-hub",
             "-addext", "subjectAltName=DNS:localhost,IP:127.0.0.1",
             "-keyout", key, "-out", cert],
            check=True, capture_output=True)
        os.chmod(key, 0o600)
        return True
    except Exception as e:
        print(f"tls: self-signed cert generation failed: {e}", flush=True)
        return False


if __name__ == "__main__":
    import asyncio
    import uvicorn

    host = "127.0.0.1" if os.environ.get("FLEET_STAGING") == "1" else os.environ.get("JEV_HOST", "0.0.0.0")
    servers = [uvicorn.Config(app, host=host,
                              port=int(os.environ.get("FRONT_PORT", os.environ.get("JEV_PORT", "11434"))),
                              log_level="warning",
                              timeout_graceful_shutdown=int(os.environ.get("JEV_SHUTDOWN_GRACE_S", "5")))]

    # Optional second HTTPS listener for push agents (fleet-agent.py).
    # Enable with JEV_TLS_PORT (e.g. 11443). Cert/key default to a self-signed
    # pair auto-generated next to this file; agents use FLEET_TLS_INSECURE=1
    # (or FLEET_CA_FILE=<hub cert>) when pushing over https.
    tls_port = os.environ.get("JEV_TLS_PORT")
    if tls_port and os.environ.get("FLEET_STAGING") != "1":
        tls_cert = os.environ.get("JEV_TLS_CERT")
        tls_key = os.environ.get("JEV_TLS_KEY")
        if not (tls_cert and tls_key):
            tls_cert = tls_cert or os.path.join(os.path.dirname(os.path.abspath(__file__)), "hub-cert.pem")
            tls_key = tls_key or os.path.join(os.path.dirname(os.path.abspath(__file__)), "hub-key.pem")
            if _ensure_self_signed(tls_cert, tls_key):
                os.chmod(tls_cert, 0o644)
        if os.path.exists(tls_cert) and os.path.exists(tls_key):
            servers.append(uvicorn.Config(app, host=host, port=int(tls_port),
                                          log_level="warning",
                                          ssl_certfile=tls_cert, ssl_keyfile=tls_key))
        else:
            print("tls: JEV_TLS_PORT set but no usable cert/key — no HTTPS listener", flush=True)

    async def _serve_all(cfgs):
        insts = [uvicorn.Server(c) for c in cfgs]
        await asyncio.gather(*(i.serve() for i in insts))

    asyncio.run(_serve_all(servers))
    os._exit(0)  # never wait on leftover executor or non-daemon threads after the servers stop

# wedge restart marker 2026-12-07 (benign)
