"""Fleet-wide admission: wait for the first free capable host, not one fixed host.

The scheduler (gpu_monitor.pick_host / device_select) chooses a PRIMARY host.
When that host is full, plan() lists every other host that can take the same
request right now, in policy order, and the admission queue grants the first
free slot on any of them. plan() is pure: it only reads the rows it is given.

The logic is model-agnostic: any model, any size. Size only enters through the
cold-load estimate, max_model_gb and per-GPU VRAM fit.

Medianet PCs behind a controller are real capacity: the controller is one
queue key whose slots are its PCs that are online, approved, not yielded or
leased, Ollama-ready, inventory routing verified or stale_grace, list the
model and fit it (FLEET_MEDIANET_PC_SLOTS per PC unless the PC reports slots).
Their GPUs are weak, so for light/mid models they form the first band.

Policy (unchanged from the scheduler, applied to the fallbacks):
  * hosts must be online, routable, not leased/yielded/user-active, not hot,
    not excluded (circuit open, failing this model, already failed this
    request), able to hold the model, and list the model on a verified, fresh
    inventory (gpu_monitor.usable_models). Medianet controllers only advertise
    models of PCs whose inventory is routable, so blocked PCs never count.
  * weakest band first: non-reserved hosts ordered by capability band, then
    warmth, then load. A site controller (Medianet) is the bottom band whenever
    any of its PCs can take the request (FLEET_SITE_RANK=bottom, default; or
    "weakest": its weakest eligible PC's rank). Reserved hosts (Raider /
    reserved_heavy) come last and only when every non-reserved eligible host is
    full. Heavy work may use them at once; light work only as the last resort,
    after waiting FLEET_LIGHT_RESERVED_AFTER_S (default 15 s) or near the end of
    the caller's wait window, or at once when nothing else could ever take it.
    A reserved host keeps FLEET_SELF_HERMES_RESERVE slots free for Hermes.
  * warm first, inside a band only: the primary and hosts with the exact model
    variant resident are preferred over cold hosts of the SAME band. A cold host
    of a band is used only when that band's best warm host's estimated wait is
    longer than the cold-load estimate (size GB x FLEET_COLD_LOAD_S_PER_GB) or
    than what is left of the caller's wait window. A warm host never outranks a
    free host of a weaker band.
  * permanent vs transient: a host that cannot take the request is PERMANENT (routing disabled, offline, model not on
    its verified inventory, too small, backend cannot serve the path, a controller none of whose PCs can ever hold the
    model) or TRANSIENT (yielded, leased, hot, circuit / cool-down / recent failures, busy with another model, a
    controller whose PCs carry the model but are only yielded / busy / offline). Plan.transient lists the hosts blocked
    only transiently; Plan.permanent_only is "nothing could ever run it". The front holds a request for transient hosts.
  * trials: when every eligible host is full (or none is eligible), every
    soft-excluded host (circuit, recent model failure, upstream cool-down) with
    a free slot is offered, weakest band first, before queueing or shedding.
"""
from __future__ import annotations

import contextvars
import os
import re
import time
from dataclasses import dataclass, field
from typing import Optional

import device_select
import host_models
from fleet_lb import model_key, variant_key
import fleet_vramfit as vf
from fleet_vramfit import need_mb as _need_mb
from gpu_monitor import usable_models


SOFT_EXCLUSIONS = ("circuit", "failing this model recently", "cooling down after an upstream error")
# The exclusion reason the front records for a host that already failed THIS request (ollama_front._fleet_chooser):
# never a trial and never transient. One text, shared by the front and plan().
ALREADY_FAILED = "already failed this request"

# A site controller (fleet_site.py) answers 503 "no PC available for this request" when none of
# its PCs can take THIS model right now: a per-model capacity answer, never a sick host. Its
# whole-site yield wording "no PC is locked and free" is a yield, not a refusal: the request is
# re-picked elsewhere, but nothing is remembered about the model.
SITE_REFUSAL = re.compile(r"no pc (?:is )?available", re.I)
SITE_YIELD = re.compile(r"no pc is locked and free", re.I)


def is_site_refusal(status, text) -> bool:
    """True when a site controller declined this model for capacity rather than failing it."""
    return status in (429, 503) and bool(SITE_REFUSAL.search(text or ""))


def is_site_yield(status, text) -> bool:
    """True when a site controller answered with its whole-site yield wording (every PC locked or busy)."""
    return status in (429, 503) and bool(SITE_YIELD.search(text or "")) and not is_site_refusal(status, text)


class Blocker(str):
    """A per-PC skip reason that also says whether it can lift by itself (`transient`): a PC that is
    yielded, busy, leased, hot or offline but DOES carry the model comes back; one without the model,
    too small for it or not approved does not. Compares and prints as the plain reason text."""
    transient: bool = False

    def __new__(cls, text, transient: bool = False):
        o = super().__new__(cls, text)
        o.transient = bool(transient)
        return o


_FREE_OF = re.compile(r"([\d.]+) GB free of ([\d.]+) GB, needs ([\d.]+) GB")
_PLACEMENT_FREE = re.compile(r"needs ([\d.]+) MB, only ([\d.]+) MB measured free")


def fit_reason_transient(why: str) -> bool:
    """True when a VRAM-fit reason can lift later: a hot card, or a card that is big enough but not free
    right now. A card (or PC) too small for the model, or with no GPU reported, never fits."""
    if why.startswith("hot"):
        return True
    m = _FREE_OF.search(why)
    if m:
        return float(m.group(2)) + 0.5 >= float(m.group(3))
    return bool(_PLACEMENT_FREE.search(why) or why.startswith("blocked: measured VRAM"))


def _num(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return float(default)


def knobs(placement=None) -> dict:
    from fleet_placement import hot_temp_c
    return {
        "enabled": os.environ.get("FLEET_WIDE_ADMISSION", "1") != "0",
        "cold_s_per_gb": _num("FLEET_COLD_LOAD_S_PER_GB", 2.0),
        "hot_c": hot_temp_c(placement),
        "self_reserve": max(0, int(_num("FLEET_SELF_HERMES_RESERVE", 1))),
        "default_hold_s": _num("FLEET_DEFAULT_HOLD_S", 30.0),
        "pc_slots": max(1, int(_num("FLEET_MEDIANET_PC_SLOTS", 1))),
        "accept_legacy": os.environ.get("FLEET_ACCEPT_LEGACY_CONTROLLER_INVENTORY", "1") != "0",
        "site_refusal_ttl_s": max(0.0, _num("FLEET_SITE_MODEL_REFUSAL_TTL_S", 10.0)),
        "site_kv_bytes": max(1.0, _num("FLEET_SITE_KV_BYTES_PER_TOKEN", 131072.0)),
        "site_rank": "weakest" if os.environ.get("FLEET_SITE_RANK", "bottom").strip().lower() == "weakest" else "bottom",
        "light_reserved_after_s": max(0.0, _num("FLEET_LIGHT_RESERVED_AFTER_S", 15.0)),
        # A model above this size runs one request per GPU (0 = off): two 64k glm streams on one 24 GB card
        # spilled KV to the CPU and hit the 300 s first-byte timeout (vulcan-g1, 2026-12-14).
        "heavy_one_gb": max(0.0, _num("FLEET_HEAVY_ONE_PER_GPU_GB", 12.0)),
    }


# The request's context window for per-PC fits, set by the front for each routed request:
# {"want": n, "min": floor, "adjust": bool} or None (static fit). Read by both schedulers.
REQUEST_CTX: contextvars.ContextVar = contextvars.ContextVar("fleet_request_ctx", default=None)
# The exact model names the front will send, set per routed request: {"host": name for a plain
# host (e.g. "glm-4.7-flash:latest-ctx64k" for /v1), "site": name for a site controller (served
# natively, never a pinned variant)} or None. Only that exact variant being resident makes a host
# warm; another variant of the same model means a second load.
# The request path (e.g. /v1/chat/completions) so a llama-server backend is only offered /v1/* calls.
REQUEST_PATH: contextvars.ContextVar = contextvars.ContextVar("fleet_request_path", default=None)
REQUEST_VARIANT: contextvars.ContextVar = contextvars.ContextVar("fleet_request_variant", default=None)
# Host names this request may use even while they are "yielded to their user" (set by the front for a
# Zed request from FLEET_YIELD_EXEMPT_HOSTS; empty = every host yields as usual). It never lifts
# customer_active: a cafe customer at a Medianet PC always wins.
YIELD_EXEMPT: contextvars.ContextVar = contextvars.ContextVar("fleet_yield_exempt", default=frozenset())

DEFAULT_YIELD_EXEMPT_HOSTS = "raider,vulcan-g0,vulcan-g1"


def yield_exempt_hosts() -> frozenset:
    """FLEET_YIELD_EXEMPT_HOSTS: comma-separated host names (the monitor's `name`) whose user yield a
    Zed request ignores. Unset = the owner's own hosts; an empty string disables the feature."""
    raw = os.environ.get("FLEET_YIELD_EXEMPT_HOSTS", DEFAULT_YIELD_EXEMPT_HOSTS)
    return frozenset(n.strip() for n in raw.split(",") if n.strip())


def host_yield_blocks(h, keys=("yielded",)) -> bool:
    """True when host dict `h` is yielded to its user (any of `keys` truthy) and this request has no
    exemption for it. With no YIELD_EXEMPT set this is exactly `any(h.get(k) for k in keys)`."""
    if not isinstance(h, dict) or not any(h.get(k) for k in keys):
        return False
    return h.get("name") not in YIELD_EXEMPT.get()


def sent_variant(model, site: bool):
    v = REQUEST_VARIANT.get() or {}
    return variant_key(v.get("site" if site else "host") or model)


def site_rank(eligible: list, k: dict):
    """Band rank of a site controller for this request: 0 (the bottom band) while any PC can take it
    (FLEET_SITE_RANK=bottom), or its weakest eligible PC's rank (FLEET_SITE_RANK=weakest)."""
    if not eligible:
        return 0
    if k.get("site_rank", "bottom") == "bottom":
        return 0
    return min(device_select.power_rank(g) for g in eligible)


def site_num_ctx_min() -> int:
    return max(512, int(_num("FLEET_SITE_NUM_CTX_MIN", 4096)))


def _ctx_base_mb(size_gb) -> float:
    """Weights plus compute buffers for a PC fit at an explicit window (the KV cache is added per token)."""
    return ((size_gb or 0.0) * 1.1 + 0.5) * 1024


def _ctx_window(g: dict, size_gb, resident: bool, kv: float, lo: int, hi: int):
    """Largest window in [lo, hi] (a power of two below hi) whose fp16 KV cache fits this card, or None."""
    total = g.get("memory_total_mb") or 0
    used = g.get("memory_used_mb") if isinstance(g.get("memory_used_mb"), (int, float)) else 0
    room = (total if resident else total - used) - _ctx_base_mb(size_gb)
    n = int(room * 1048576 // kv) if room > 0 else 0
    if n >= hi:
        return hi
    if n < lo:
        return None
    return max(lo, 1 << (n.bit_length() - 1))


def _ctx_fits(gpus: list, size_gb, hot_c: float, resident: bool, kv: float, lo: int, hi: int):
    """(best window, card, reason) for one PC when the request carries an explicit num_ctx range."""
    cards = sorted([g for g in gpus or [] if isinstance(g, dict)], key=lambda g: g.get("memory_total_mb") or 0, reverse=True)
    if not cards:
        return None, None, "no GPU reported"
    best, card, why = None, None, "hot"
    for g in cards:
        if isinstance(g.get("temperature_c"), (int, float)) and g["temperature_c"] >= hot_c:
            continue
        if not size_gb:
            w = lo  # unknown size: the safe floor, never a guessed big window
        else:
            w = _ctx_window(g, size_gb, resident, kv, lo, hi)
        if w is not None and (best is None or w > best):
            best, card = w, g
        elif w is None and best is None:
            total = g.get("memory_total_mb") or 0
            used = g.get("memory_used_mb") if isinstance(g.get("memory_used_mb"), (int, float)) else 0
            need = _ctx_base_mb(size_gb) + lo * kv / 1048576
            why = f"{(total - used) / 1024:.1f} GB free of {total / 1024:.0f} GB, needs {need / 1024:.1f} GB at num_ctx {lo}"
    return best, card, (None if best is not None else why)


def _fits(gpus: list, size_gb: Optional[float], hot_c: float, resident: bool = False):
    """(best GPU dict, reason) for a PC. The model (size x 1.2 + 1.5 GB) must fit one card's
    FREE memory (total - used) unless it is already resident there; unknown size fits."""
    cards = sorted([g for g in gpus or [] if isinstance(g, dict)], key=lambda g: g.get("memory_total_mb") or 0, reverse=True)
    if not cards:
        return None, "no GPU reported"
    need_mb = _need_mb(size_gb)  # fleet_vramfit: the one fit rule
    why = "hot"
    for g in cards:
        if isinstance(g.get("temperature_c"), (int, float)) and g["temperature_c"] >= hot_c:
            continue
        total = g.get("memory_total_mb") or 0
        used = g.get("memory_used_mb") if isinstance(g.get("memory_used_mb"), (int, float)) else 0
        if not need_mb or (resident and total >= need_mb) or total - used >= need_mb:
            return g, None
        why = (f"does not fit {size_gb:.1f} GB" if total < need_mb
               else f"{(total - used) / 1024:.1f} GB free of {total / 1024:.0f} GB, needs {need_mb / 1024:.1f} GB")
    return None, why


DESKTOP_BASELINE_MB = 512.0


def _is_runner(proc) -> bool:
    """An Ollama process on the GPU (Linux `ollama runner`, Windows ollama.exe / older ollama_llama_server.exe)."""
    name = str((proc or {}).get("name") or "").replace("\\", "/").rsplit("/", 1)[-1].lower()
    return name.startswith("ollama")


def reclaim_detail(m: dict, sent) -> dict:
    """What a PC's idle VRAM looks like to admission, with the numbers behind it:
      ps_mb      size_vram of models /api/ps lists, other than the one asked for
      runner_mb  GPU memory of Ollama runner processes (agent's nvidia-smi --query-compute-apps)
      reclaim_mb what a fit may treat as free
    Nothing counts while a request is in flight or the in-flight count is unknown. With OLLAMA_MAX_LOADED_MODELS=1
    (cafe PCs) loading the requested model evicts whatever Ollama holds, so the runners' VRAM counts too even when
    /api/ps has already dropped the model (expiring / unloading runner still on the card). When the driver does not
    report per-process memory (Windows WDDM: [N/A]) and /api/ps lists nothing, the GPU's used memory minus a
    512 MB desktop baseline is the estimate."""
    inflight = m.get("inflight")
    out = {"inflight": inflight, "ps_mb": 0.0, "runner_mb": 0.0, "reclaim_mb": 0.0, "max_loaded": m.get("max_loaded_models"), "estimate": False}
    for x in m.get("loaded") or []:
        if not isinstance(x, dict):
            continue
        if sent and variant_key(x.get("name")) == sent:
            continue
        sv = x.get("size_vram")
        if isinstance(sv, (int, float)) and not isinstance(sv, bool) and sv > 0:
            out["ps_mb"] += sv / 1048576
    runners = [p for p in (m.get("gpu_procs") or []) if isinstance(p, dict) and _is_runner(p)]
    for p in runners:
        mb = p.get("used_mb")
        if isinstance(mb, (int, float)) and not isinstance(mb, bool) and mb > 0:
            out["runner_mb"] += float(mb)
    if not isinstance(inflight, (int, float)) or isinstance(inflight, bool) or inflight > 0:
        return out
    reclaim = out["ps_mb"]
    if m.get("max_loaded_models") == 1 and runners:
        runner = out["runner_mb"]
        if not runner and not out["ps_mb"] and not (m.get("loaded") or []):
            used = [g.get("memory_used_mb") for g in m.get("gpus") or [] if isinstance(g, dict) and isinstance(g.get("memory_used_mb"), (int, float))]
            if used:   # minus what the desktop itself keeps on the card (no session on an eligible PC)
                runner, out["estimate"] = max(0.0, max(used) - DESKTOP_BASELINE_MB), True
        reclaim = max(reclaim, runner)
    out["reclaim_mb"] = reclaim
    return out


def _reclaimable_mb(m: dict, sent) -> float:
    """VRAM held on a PC by IDLE loaded models other than the one asked for (see reclaim_detail)."""
    return reclaim_detail(m, sent)["reclaim_mb"]


def _reclaim_note(d: dict) -> str:
    inf = d.get("inflight")
    return (f"loaded {d['ps_mb'] / 1024:.1f} GB (api/ps), runners {d['runner_mb'] / 1024:.1f} GB"
            f"{' (est.)' if d.get('estimate') else ''}, inflight {inf if inf is not None else '?'}, "
            f"reclaimable {d['reclaim_mb'] / 1024:.1f} GB, max_loaded {d.get('max_loaded') if d.get('max_loaded') is not None else '?'}")


def _with_reclaim(gpus: list, mb: float) -> list:
    out = []
    for g in gpus or []:
        if isinstance(g, dict) and isinstance(g.get("memory_used_mb"), (int, float)):
            g = {**g, "memory_used_mb": max(0.0, g["memory_used_mb"] - mb)}
        out.append(g)
    return out


def _names(rows) -> set:
    return {model_key(x.get("name") if isinstance(x, dict) else x) for x in rows or []} - {None}


def member_inventory(m: dict, aggregate=None, accept_legacy: bool = True):
    """(model rows or None, source label, reason when None) for one Medianet PC.

    new controller : model_inventory_routing verified / stale_grace -> its routable list
    old controller : no provenance at all, but the PC's own row lists models
                     -> "controller_legacy" (reported, never verified)
    old controller, no per-PC list: the controller-level list -> "controller_aggregate"
    """
    routing = m.get("model_inventory_routing")
    if routing is not None:
        if routing in ("verified", "stale_grace"):
            rows = m.get("routable_models") if isinstance(m.get("routable_models"), list) else m.get("models")
            return rows or [], routing, None
        return None, routing, f"inventory {routing}"
    if m.get("model_inventory_source") == "own_ollama":
        # New agent behind an old-ish controller without routing: only a verified list counts.
        if m.get("model_inventory_status") == "verified":
            rows = m.get("model_inventory") if isinstance(m.get("model_inventory"), list) else m.get("models")
            return rows if isinstance(rows, list) else [], "verified", None
        return None, "unverified", "inventory " + str(m.get("model_inventory_status") or "unverified")
    if any(m.get(key) is not None for key in ("model_inventory_source", "model_inventory_status", "model_inventory_at")):
        # Carries provenance but no routing verdict and no own_ollama list: fail closed.
        return None, "unverified", "inventory unverified"
    if not accept_legacy:
        return None, "unverified", "inventory unverified (legacy controller lists not accepted)"
    per_pc = [m.get(key) for key in ("model_inventory", "models") if isinstance(m.get(key), list)]
    if per_pc:
        # The controller reported a list for THIS PC; an empty one means no models
        # (never widened to the controller-level list).
        rows = next((r for r in per_pc if r), [])
        return (rows, "controller_legacy", None) if rows else (None, "controller_legacy", "controller reported no models for this PC")
    if isinstance(aggregate, list) and aggregate:
        return aggregate, "controller_aggregate", None
    return None, "none", "no model list from controller or agent"


def controller_members(members: list, model: Optional[str], size_gb: Optional[float], k: dict, aggregate=None,
                       ctx: Optional[dict] = None):
    """Medianet PCs behind one controller: (slots usable now, eligible PC dicts, {pc: reason}).

    ctx {"want", "min", "adjust"} is the request's context window. Without it a PC must fit the
    static estimate (size x 1.2 + 1.5 GB). With it the fit includes the KV cache: when "adjust"
    is set the window is the largest in [min, want] that EVERY fitting PC can hold (the floor, so the
    weakest PC stays eligible), and each eligible dict carries it as "num_ctx".
    """
    want = model_key(model) if model else None
    slots, gpus, skipped = 0, [], {}
    fitted = []
    for m in members or []:
        if not isinstance(m, dict):
            continue
        name = m.get("name") or m.get("node_id") or "?"
        rows, source, why = member_inventory(m, aggregate, k.get("accept_legacy", True))
        has_m = why is None and (not want or want in _names(rows))   # carries the model on its own inventory
        if m.get("online") is not True:
            why = "offline" if m.get("online") is False else "heartbeat not reported online"
        elif m.get("status") not in (None, "approved"):
            why = f"not approved ({m.get('status')})"
        elif m.get("customer_active") or host_yield_blocks(m, ("yielded", "user_active")):
            why = "yielded to its user"
        elif "yielded" in m and not isinstance(m["yielded"], bool):
            # fail closed: a frame that carries the field but not as true/false (null, text, number) is unknown state
            why = "yield state not reported"
        elif m.get("leased"):
            why = "leased"
        elif (m.get("slow") or m.get("failing") or
              (isinstance(m.get("open_until"), (int, float)) and m["open_until"] > time.time())):
            why = "unhealthy"
        elif m.get("ollama_ok") is False:
            why = "Ollama not ready"
        elif why is None and want and want not in _names(rows):
            why = "model not on this PC"
        soft = why is not None and has_m and not str(why).startswith("not approved")   # offline / yielded / leased / not ready
        if why is None and size_gb and size_gb * 1e9 > vf.pc_ceiling():   # cafe PC ceiling (the card fit is _fits below)
            why = f"{size_gb:.1f} GB model over the {vf.pc_ceiling() / 1e9:g} GB cafe PC limit"
        card, win = None, None
        sent = sent_variant(model, site=True)
        resident = bool(sent and sent in {variant_key(x.get("name") if isinstance(x, dict) else x) for x in m.get("loaded") or []})
        evict = False
        if why is None:
            def fit(cards):
                if ctx:
                    lo = int(ctx["min"]) if ctx.get("adjust") else int(ctx["want"])
                    return _ctx_fits(cards, size_gb, k["hot_c"], resident, k.get("site_kv_bytes", 131072.0), lo, max(lo, int(ctx["want"])))
                c, w = _fits(cards, size_gb, k["hot_c"], resident=resident)
                return None, c, w
            win, card, why = fit(m.get("gpus"))
            detail = None if resident else reclaim_detail(m, sent)
            reclaim = detail["reclaim_mb"] if detail else 0.0
            if why and reclaim > 0:
                # fits once Ollama evicts the idle model(s) it holds: eligible, ranked after PCs that fit as they are
                w2, c2, why2 = fit(_with_reclaim(m.get("gpus"), reclaim))
                if why2 is None:
                    win, card, why, evict = w2, c2, None, True
                else:
                    why = f"{why2} (counting {reclaim / 1024:.1f} GB held by idle models; {_reclaim_note(detail)})"
            elif why and detail and (detail["ps_mb"] or detail["runner_mb"] or detail["estimate"] or m.get("loaded")):
                why = f"{why} ({_reclaim_note(detail)})"
        if why is None and isinstance(m.get("inflight"), (int, float)) and m["inflight"] >= 1:
            why = f"busy (inflight {m['inflight']})"
        if why:
            skipped[name] = Blocker(why, soft or (has_m and fit_reason_transient(why)))
            continue
        fitted.append((m, name, card, source, win, evict))
    # The floor every candidate can hold: a PC is skipped only when _ctx_fits already found no
    # window for it, so a free big card never knocks the small ones out (weakest GPU first).
    chosen = min((f[4] for f in fitted), default=None) if ctx else None
    for m, name, card, source, win, evict in fitted:
        per = m.get("slots") if isinstance(m.get("slots"), int) and m.get("slots") > 0 else k["pc_slots"]
        slots += per
        gpus.append({"name": name, "gpu_name": card.get("name"), "vram_total_mb": card.get("memory_total_mb") or 0,
                     "temp": card.get("temperature_c"), "routing": source, "evict_idle": evict,
                     **({"num_ctx": chosen} if chosen is not None else {})})
    # a PC where the model fits as things are first, then one that needs idle models evicted; weakest capable PC first
    gpus.sort(key=lambda g: (g.get("evict_idle", False), device_select.power_rank(g), g["name"]))
    return slots, gpus, skipped


def usable_gpu_count(row: dict, hot_c: float) -> int:
    """GPUs that are currently cool enough to contribute admission slots."""
    count = 0
    for gpu in row.get("gpus") or []:
        if not isinstance(gpu, dict):
            continue
        temp = gpu.get("temperature_c")
        if isinstance(temp, (int, float)) and not isinstance(temp, bool) and temp >= hot_c:
            continue
        count += 1
    return count


def is_reserved(row: dict) -> bool:
    if row.get("backend") == "llama_server":   # a CPU/RAM llama-server on Raider is not Raider's reserved GPU
        return bool(row.get("reserved_heavy"))
    return bool(row.get("reserved_heavy") or "raider" in (row.get("name") or "").lower())


def has_model(row: dict, model: Optional[str]) -> bool:
    if not model:
        return True
    return model_key(model) in _names(usable_models(row))


@dataclass
class Plan:
    choices: list = field(default_factory=list)     # [(url, capacity)] allowed right now, best first
    report: dict = field(default_factory=dict)      # url -> {name, reason, inflight, cap, est_wait_s, band, warm}
    candidates: list = field(default_factory=list)  # every capable url in policy order, busy or not
    cold_load_s: float = 0.0
    best_warm_wait_s: Optional[float] = None
    transient: list = field(default_factory=list)   # urls blocked ONLY by a temporary reason (weakest band first, reserved last)

    @property
    def permanent_only(self) -> bool:
        """True when nothing can take the request and nothing is merely waiting: no host could ever run it."""
        return not self.candidates and not self.transient

    def why(self) -> str:
        """One line per host (Medianet PCs listed under their controller) and why it could not take the request."""
        parts = []
        for r in self.report.values():
            line = f"{r['name']}: {r['reason']}"
            pcs = r.get("pcs")
            if pcs and r["reason"] and not r["reason"].startswith("no Medianet PC"):
                skipped = ", ".join(f"{n}: {w}" for n, w in pcs["skipped"].items())
                line += f" [PCs usable: {', '.join(pcs['eligible']) or 'none'}" + (f"; skipped {skipped}" if skipped else "") + "]"
            parts.append(line)
        return "; ".join(parts) or "no hosts"


_LABEL = {"verified": "", "stale_grace": " (stale inventory)", "controller_legacy": " (reported by controller)",
          "controller_aggregate": " (controller-level list)"}


def plan(rows: list, *, model: Optional[str], primary: Optional[str], tier: str, size_gb: Optional[float],
         counts: dict, loaded: set, excluded: dict, remaining_s: float, hermes: bool,
         primary_cap: Optional[int] = None, depth: Optional[dict] = None,
         hold: Optional[dict] = None, oldest: Optional[dict] = None, k: Optional[dict] = None,
         ctx: Optional[dict] = None, waited_s: Optional[float] = None, other_variant: Optional[set] = None,
         resident: Optional[dict] = None, path: Optional[str] = None) -> Plan:
    """Which hosts may take this request right now. rows: snapshot rows + registry fields + 'cap'.

    primary (the scheduler's pick) is preferred only while it is itself eligible;
    an offline, hot, circuit-open, excluded or too-small primary is never waited on.
    primary=None plans without a preference (used when the scheduler found nothing free).
    ctx: the request's context window for per-PC fits (controller_members); a controller's
    report row carries the window it would be served at as "num_ctx".
    waited_s: how long the request has already queued (light work may take a reserved host after
    FLEET_LIGHT_RESERVED_AFTER_S). other_variant: hosts with ANOTHER variant of the model resident
    (e.g. :latest-ctx64k for a plain-tag request); they are cold, and while busy a second copy must
    fit next to it in free memory.
    """
    k = k or knobs()
    path = path or REQUEST_PATH.get()
    depth, hold, oldest = depth or {}, hold or {}, oldest or {}
    members_of = {}
    rows = [dict(r) for r in rows]
    for r in rows:
        if isinstance(r.get("members"), list):
            # A Medianet controller is one queue key whose capacity is its free-capable PCs.
            slots, gpus, skipped = controller_members(r["members"], model, size_gb, k, aggregate=r.get("models"), ctx=ctx)
            members_of[r["url"]] = (slots, gpus, skipped)
            r["cap"] = slots
            ranks = sorted(device_select.power_rank(g) for g in gpus)
            r["power_rank"] = site_rank(gpus, k)
            r["temp"] = max((g["temp"] for g in gpus if isinstance(g.get("temp"), (int, float))), default=None)
    other_variant = other_variant or set()
    resident = resident or {}   # url -> model keys resident there (/api/ps); unknown hosts are never guessed busy
    want_key = model_key(model) if model else None
    bands = device_select.capability_bands(rows, tier, {**device_select.DEFAULTS}) if rows else {}
    out = Plan(cold_load_s=round((size_gb or 0.0) * k["cold_s_per_gb"], 1))
    eligible = []
    for r in rows:
        url = r["url"]
        reserved = is_reserved(r)
        cap = primary_cap if (url == primary and primary_cap and url not in members_of) else int(r.get("cap") or 0)
        eff = cap
        if reserved and not hermes and cap > 0:
            eff = max(0, cap - k["self_reserve"])
        if k.get("heavy_one_gb") and size_gb and size_gb > k["heavy_one_gb"] and url not in members_of and eff > 1:
            # A heavy model gets at most one stream per usable GPU. Vulcan's two
            # cards can therefore serve two heavy requests, while a single-card
            # host is capped at one instead of using a static front-wide slot count.
            gpu_ceiling = usable_gpu_count(r, k["hot_c"]) or 1
            eff = min(eff, gpu_ceiling)
        inflight = counts.get(url, 0)
        temp = r.get("temp")
        full = cap > 0 and inflight >= eff
        est = 0.0
        if full:
            h = hold.get(url, k["default_hold_s"])
            est = max(1.0, h - oldest.get(url, 0.0)) + depth.get(url, 0) / max(1, eff or 1) * h
        why = None
        offload = r.get("backend") == "llama_server"   # CPU/RAM server: the slow tier, after every GPU host
        if size_gb and url not in members_of and not offload:
            # RAM offload (fleet_vramfit.fit_class): too big for the largest card but inside VRAM + the reserved RAM
            # budget. Still eligible, just slower: sorted after every host that fits fully in VRAM.
            ram = r.get("ram_offload_mb")
            ram = vf.ram_offload_mb(r.get("name") or url) if ram is None else ram
            offload = vf.fit_class(size_gb * 1e9, vf.largest_vram_mb(r.get("gpus")) or r.get("vram_total_mb"), ram) == "offload"
        # A broken circuit (down / half_open) is held apart: such a host is never
        # waited on while any other capable host exists, but it is the last-resort
        # trial when nothing else can run the request (that trial is how it recovers).
        circuit_block = None
        if url in excluded:
            # Only a circuit reason can become a trial; e.g. "already failed this
            # request" stays excluded whatever the circuit says.
            # Soft health reasons (circuit, recent per-model failures, upstream
            # cool-down) are trial-eligible: never waited on while another capable
            # host exists, but tried rather than refusing outright.
            if str(excluded[url]).startswith(SOFT_EXCLUSIONS):
                circuit_block = excluded[url]
        elif r.get("circuit") not in (None, "closed"):
            circuit_block = f"circuit {r['circuit']}"
        if r.get("route") is False:
            why = "routing disabled"
        elif model and url not in members_of and not host_models.model_enabled(r.get("name"), model):
            why = "model disabled on this host (host-models.json)"
        elif r.get("online") is False:
            why = "offline"
        elif r.get("leased"):
            why = "GPU leased for a render"
        elif r.get("backend") == "llama_server" and path and not str(path).startswith("/v1/"):
            why = "llama-server backend serves only the OpenAI API (/v1/...)"
        elif host_yield_blocks(r, ("yielded", "active_user")):
            why = "yielded to its user"
        elif url in excluded and not circuit_block:
            why = excluded[url]
        elif isinstance(temp, (int, float)) and temp >= k["hot_c"]:
            why = f"hot {temp:.0f}C"
        elif url in members_of and members_of[url][0] <= 0:
            why = "no Medianet PC can take it (" + (", ".join(f"{n}: {w}" for n, w in members_of[url][2].items()) or "no PCs") + ")"
        elif url not in members_of and not has_model(r, model) and not (
                url == primary and (r.get("is_self") or usable_models(r) is None)):
            # The scheduler's pick is exempt only where the list cannot say no: this
            # host's own daemon (aliases / pinned variants) or an undeclared inventory.
            why = "model not on its verified inventory"
        elif size_gb and r.get("max_model_gb") and size_gb > float(r["max_model_gb"]):
            why = f"too small for {size_gb:.0f} GB (max_model_gb {r['max_model_gb']})"
        elif url in other_variant and inflight > 0 and size_gb and not _fits(r.get("gpus"), size_gb, k["hot_c"])[0]:
            why = (f"another variant of {model} is resident and busy; a second load does not fit "
                   f"({_fits(r.get('gpus'), size_gb, k['hot_c'])[1]})")
        elif (url not in members_of and inflight > 0 and size_gb and url not in loaded and url not in other_variant
              and resident.get(url) and want_key not in resident[url]
              and r.get("gpus") and not _fits(r.get("gpus"), size_gb, k["hot_c"])[0]):
            # A cold model on a GPU that is serving another model: Ollama would hold this request until the
            # running ones finish, evict them, load, and the evicted model reloads next (the gemma3:12b /
            # qwen3:14b <-> glm swaps behind vulcan-g1's timeouts). Wait until it is idle or go elsewhere.
            why = (f"busy with another model; loading {model} would evict it "
                   f"({_fits(r.get('gpus'), size_gb, k['hot_c'])[1]})")
        trial = False
        if why is None and circuit_block:
            why, trial = circuit_block, True
        # PERMANENT blockers never lift by themselves, whatever reason is reported first (a yielded host
        # that lacks the model is still permanent); everything else that blocks a host is TRANSIENT.
        permanent = bool(
            r.get("route") is False or r.get("online") is False
            or str(why or "").startswith("model disabled on this host")
            or (r.get("backend") == "llama_server" and path and not str(path).startswith("/v1/"))
            or (url in members_of and members_of[url][0] <= 0
                and not any(getattr(w, "transient", False) for w in members_of[url][2].values()))
            or (url not in members_of and not has_model(r, model)
                and not (url == primary and (r.get("is_self") or usable_models(r) is None)))
            or (size_gb and r.get("max_model_gb") and size_gb > float(r["max_model_gb"])))
        if str(excluded.get(url) or "").startswith("not-fitting:"):
            permanent = permanent or not fit_reason_transient(str(excluded[url]))
        transient = bool(why is not None and not permanent
                         and not str(excluded.get(url) or "").startswith(ALREADY_FAILED))
        band = (bands.get(url) or (reserved, 0))[1]
        row = {"name": r.get("name") or url, "url": url, "inflight": inflight, "cap": cap, "eff_cap": eff,
               "est_wait_s": round(est, 1), "band": band,
               "warm": (url == primary or url in loaded) and url not in other_variant,
               "reserved": reserved, "reason": why, "trial": trial, "offload": offload, "transient": transient}
        if url in members_of:
            row["pcs"] = {"eligible": [g["name"] + _LABEL.get(g["routing"], "") for g in members_of[url][1]],
                          "skipped": members_of[url][2]}
            if members_of[url][1] and "num_ctx" in members_of[url][1][0]:
                row["num_ctx"] = members_of[url][1][0]["num_ctx"]
        out.report[url] = row
        if why is None:
            eligible.append(row)
    normal = [e for e in eligible if not e["reserved"]]
    warm_waits = [e["est_wait_s"] for e in normal if e["warm"]]
    out.best_warm_wait_s = min(warm_waits) if warm_waits else None
    others_full = not any(e["eff_cap"] <= 0 or e["inflight"] < e["eff_cap"] for e in normal)
    all_trials = [r for r in out.report.values() if r["trial"]]
    # A reserved host in trial (half-open circuit, cool-down) is still reserved: for light work it
    # is held to the same last-resort gate as a healthy one, never a way around it.
    trial_hosts = [r for r in all_trials if tier == "heavy" or not r["reserved"]]
    held_trials = [r for r in all_trials if r not in trial_hosts]
    if tier == "heavy":
        reserved_ok = others_full
    else:
        # Light work: the reserved host is the LAST resort, never the first choice. Taken only once
        # every other capable host is full (or none can run it) AND the request has waited its turn,
        # or at once when nothing else could ever take it (no other eligible host, no trial).
        nothing_else = not normal and not trial_hosts
        waited_enough = (waited_s is not None and waited_s >= k.get("light_reserved_after_s", 15.0)) or remaining_s <= 1.0
        reserved_ok = others_full and (nothing_else or waited_enough)

    def key(e):
        # band first; inside a band warm (exact variant resident / the scheduler's pick) before cold
        return (e.get("offload", False), e["band"], not e["warm"], e["url"] != primary, e["inflight"] / max(1, e["eff_cap"] or 1), e["name"])
    order, band_warm = [], {}
    for b in sorted({e["band"] for e in normal}):
        inb = [e for e in normal if e["band"] == b]
        waits = [e["est_wait_s"] for e in inb if e["warm"]]
        best = min(waits) if waits else None
        band_warm[b] = best
        order += sorted([e for e in inb if e["warm"]], key=key)
        if best is None or best > out.cold_load_s or best > max(0.0, remaining_s):
            order += sorted([e for e in inb if not e["warm"]], key=key)
    order.sort(key=lambda e: e.get("offload", False))   # stable: fully-in-VRAM hosts first, RAM-offload hosts after
    def is_full(e):
        return e["cap"] > 0 and e["inflight"] >= e["eff_cap"]
    reserved_rows = sorted([e for e in eligible if e["reserved"]], key=key)
    # Trials: once every healthy host in play is full (heavy: all eligible incl. reserved; light: all
    # non-reserved, since the reserved host is the light last resort), every soft-excluded host with a
    # free slot is offered (weakest band first) before queueing or shedding. With no healthy host at all
    # every soft-excluded host is offered, free ones first. A circuit still inside its open back-off
    # goes after half_open / cooling-down hosts. "already failed this request" is never a trial.
    healthy = eligible if tier == "heavy" else normal
    none_healthy = not healthy
    trials = []
    if trial_hosts and all(is_full(e) for e in healthy):
        pool = trial_hosts if none_healthy else [t for t in trial_hosts if not is_full(t)]
        trials = sorted(pool, key=lambda e: (is_full(e), str(e["reason"]).startswith("circuit open"), e["band"],
                                             e["url"] != primary, e["name"]))
        suffix = (" - last-resort trial: no other capable host" if none_healthy
                  else " - last-resort trial: every healthy capable host is full")
        for t in trials:
            t["reason"] += suffix
    final = list(order)
    if tier == "heavy":
        final += (reserved_rows if reserved_ok else []) + trials
    else:
        final += trials
        if reserved_ok:
            reserved_trials = sorted([t for t in held_trials if not is_full(t)], key=lambda e: (e["band"], e["name"]))
            for t in reserved_trials:
                t["reason"] += " - light last resort: every other capable host is full"
            final += reserved_rows + reserved_trials
    for t in held_trials:
        if t not in final:
            t["reason"] += " (reserved: last resort for light work, not open yet)"
    if none_healthy and trials:
        out.candidates = [t["url"] for t in trials] + [e["url"] for e in reserved_rows if e["eff_cap"] > 0 or e["cap"] <= 0]
    else:
        out.candidates = [e["url"] for e in sorted(normal, key=key) + reserved_rows if e["eff_cap"] > 0 or e["cap"] <= 0]
    out.candidates += [t["url"] for t in held_trials if t["url"] not in out.candidates]
    for e in eligible:
        if is_full(e):
            e["reason"] = (f"full {e['inflight']}/{e['eff_cap']}"
                           + (f" (+{e['cap'] - e['eff_cap']} kept for Hermes)" if e["eff_cap"] < e["cap"] else "")
                           + f", est wait {e['est_wait_s']:.0f}s")
        elif e not in final:
            e["reason"] = (f"free but cold: warm wait {band_warm.get(e['band']) or 0:.0f}s in its band <= cold-load {out.cold_load_s:.0f}s"
                           if not e["reserved"] else
                           "reserved: used only when every other capable host is full" if tier == "heavy" else
                           "reserved: last resort for light work, used only after the queue wait when every other capable host is full")
        else:
            e["reason"] = (f"free {e['inflight']}/{e['eff_cap']}" + (" (warm)" if e["warm"] else " (cold)")
                           + (" - light last resort: every other capable host is full" if e["reserved"] and tier != "heavy" else ""))
    out.choices = [(e["url"], e["eff_cap"] if e["cap"] > 0 else None) for e in final]
    out.transient = [r["url"] for r in sorted((r for r in out.report.values() if r["transient"] and r["url"] not in out.candidates),
                                              key=lambda r: (r["reserved"], r["band"], r["name"]))]
    return out


def scores(p: Plan) -> dict:
    """Compact per-host numbers for the events table."""
    return {r["name"]: {"inflight": r["inflight"], "cap": r["eff_cap"], "est_wait_s": r["est_wait_s"],
                        "band": r["band"], "warm": r["warm"], "reason": r["reason"],
                        **({"offload": True} if r.get("offload") else {}),
                        **({"pcs": r["pcs"]} if r.get("pcs") else {})} for r in p.report.values()}
