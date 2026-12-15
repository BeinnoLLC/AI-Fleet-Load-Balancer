"""The ONE model-fit rule: does a model fit a card's VRAM, and the largest model a device may be asked to run.

Standalone on purpose (standard library only): the Medianet PC agent (fleet_nodeagent.py) ships to the PCs and
cannot import the hub modules, while the hub (fleet_admission, device_tests, the tunnel, the dashboard) imports this
same file. One source of truth, no copies. It is listed in the node bundles (fleet_site.NODE_FILES,
fleet_update.CHANNELS).

Rule: a model of `size_gb` (bytes / 1e9) needs `size_gb * 1.2 + 1.5` GB (x1024 for MB, as the admission code always
did) and must fit ONE card's total VRAM. A device's limit is its largest single GPU.

Medianet cafe PCs (pc=True) are also held to MEDIANET_PC_MODEL_MAX_BYTES (6 GB decimal, a ceiling): limit =
min(ceiling, VRAM fit), so a 4 GB card keeps what it fits and 8/12 GB cards get up to 6 GB. FLEET_PC_MODEL_MAX_BYTES
(positive integer) replaces that 6 GB default. GPU hosts (pc=False) use the VRAM fit only, no ceiling.

When no VRAM is known the limit is the PC ceiling (6 GB) for a PC, FALLBACK_BYTES (5 GB) for a host, and the reason
string says so (it is the tooltip / refusal text).
"""
from __future__ import annotations

import os
from typing import Optional

FALLBACK_BYTES = 5_000_000_000      # GPU host, VRAM unknown: the old conservative flat cap (fail safe)
MEDIANET_PC_MODEL_MAX_BYTES = 6_000_000_000   # cafe PC ceiling and its VRAM-unknown fallback (env FLEET_PC_MODEL_MAX_BYTES)
WEIGHT_FACTOR = 1.2                 # weights x 1.2 ...
OVERHEAD_GB = 1.5                   # ... + 1.5 GB for context / compute buffers
ENV_CEILING = "FLEET_PC_MODEL_MAX_BYTES"
ENV_RAM_OFFLOAD = "FLEET_RAM_OFFLOAD_MB"          # this host's reserved RAM budget for offloaded layers (0 = off)
ENV_RAM_OFFLOAD_HOSTS = "FLEET_RAM_OFFLOAD_HOSTS"  # hub side, per host: "raider=65536,192.168.1.12=32768"
OFFLOAD_TIMEOUT_FACTOR = 3.0                      # an offloaded model streams slower: read timeouts x3
ENV_HARD_MAX = "FLEET_REQUEST_HARD_MAX_S"                 # global hard cap on any request's end-to-end budget, offload included
DEFAULT_HARD_MAX_S = 7200.0
OFFLOAD_SCORE_PENALTY = 1                         # sort key: after every host that fits fully in VRAM


def need_mb(size_gb) -> float:
    """VRAM (MB) a model of size_gb (bytes / 1e9) needs on one card; 0 when the size is unknown."""
    return (size_gb * WEIGHT_FACTOR + OVERHEAD_GB) * 1024 if size_gb else 0.0


def _num(v) -> Optional[float]:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v == v and v > 0 else None


def largest_vram_mb(gpus) -> Optional[float]:
    """Largest single GPU's total memory (MB) from a gpus list of dicts with memory_total_mb, or None if unknown."""
    best = 0.0
    for g in gpus or []:
        v = _num(g.get("memory_total_mb")) if isinstance(g, dict) else None
        if v and v > best:
            best = v
    return best or None


def pc_ceiling(env=None) -> int:
    """The cafe PC ceiling: FLEET_PC_MODEL_MAX_BYTES when a positive number, else MEDIANET_PC_MODEL_MAX_BYTES."""
    v = (os.environ if env is None else env).get(ENV_CEILING)
    try:
        n = int(float(v)) if v not in (None, "") else 0
    except (TypeError, ValueError):
        n = 0
    return n if n > 0 else MEDIANET_PC_MODEL_MAX_BYTES


def max_model_bytes(vram_mb, pc: bool = False, env=None):
    """(limit in bytes, reason) for one device whose largest GPU has vram_mb total memory (None = unknown)."""
    vram = _num(vram_mb)
    ceil = pc_ceiling(env) if pc else None
    if vram:
        limit = int(max(0.0, vram / 1024 - OVERHEAD_GB) / WEIGHT_FACTOR * 1e9)
        reason = f"fits the {vram / 1024:.0f} GB card (size x {WEIGHT_FACTOR} + {OVERHEAD_GB} GB)"
        if ceil is not None and ceil < limit:
            limit, reason = ceil, f"cafe PC ceiling {ceil / 1e9:g} GB (card has {vram / 1024:.0f} GB)"
    else:
        limit = ceil if ceil is not None else FALLBACK_BYTES
        reason = f"GPU memory unknown: conservative {limit / 1e9:g} GB cap"
    return limit, reason


def model_fits(size_bytes, vram_mb, pc: bool = False, env=None):
    """(ok, reason): may a device with this much VRAM run a model of size_bytes? Unknown size is allowed."""
    limit, why = max_model_bytes(vram_mb, pc, env)
    if _num(size_bytes) is None:
        return True, why
    ok = size_bytes <= limit
    return ok, (why if ok else f"{size_bytes / 1e9:.1f} GB model over the {limit / 1e9:.1f} GB limit: {why}")


def pick_models(models, vram_mb, pc: bool = False, env=None) -> list:
    """The test-picker filter: rows (dicts with name/size, or bare names) this device may be asked to run."""
    return [m for m in models or [] if model_fits(m.get("size") if isinstance(m, dict) else None, vram_mb, pc, env)[0]]


def _mb(v) -> float:
    try:
        n = float(v)
    except (TypeError, ValueError):
        return 0.0
    return n if n > 0 and n == n else 0.0


def ram_offload_mb(host=None, env=None) -> float:
    """Reserved RAM (MB) a host may spend on offloaded layers. Hub side: FLEET_RAM_OFFLOAD_HOSTS maps host name / ip /
    url to MB. Host side (or no match): FLEET_RAM_OFFLOAD_MB. Default 0 = off, so every device stays VRAM-only."""
    e = os.environ if env is None else env
    if host:
        h = str(host).lower().replace("http://", "").replace("https://", "").split("/")[0].split(":")[0]
        for part in str(e.get(ENV_RAM_OFFLOAD_HOSTS) or "").split(","):
            k, _, v = part.partition("=")
            if k.strip().lower() == h and _mb(v):
                return _mb(v)
    return _mb(e.get(ENV_RAM_OFFLOAD))


def fit_class(size_bytes, vram_mb, ram_mb=0, pc: bool = False, env=None) -> str:
    """"vram" (fits the largest card, the normal rule), "offload" (needs VRAM + the reserved RAM budget) or "no".

    Cafe PCs (pc=True) never offload: they stay VRAM-only and under the 6 GB ceiling. Unknown size counts as "vram"."""
    ok, _ = model_fits(size_bytes, vram_mb, pc, env)
    if ok:
        return "vram"
    ram = 0.0 if pc else _mb(ram_mb)
    vram = _num(vram_mb)
    if ram and vram and _num(size_bytes) and need_mb(size_bytes / 1e9) <= vram + ram:
        return "offload"
    return "no"


def model_fits_offload(size_bytes, vram_mb, ram_mb=0, pc: bool = False, env=None):
    """(ok, mode): mode is "vram", "offload" or "no"; the reason text for "no" comes from model_fits."""
    c = fit_class(size_bytes, vram_mb, ram_mb, pc, env)
    return c != "no", c


def hard_cap_s(client_s=None, env=None) -> float:
    """Tightest hard cap (seconds) on a request's budget: FLEET_REQUEST_HARD_MAX_S (default 7200; 0 or bad = default)
    and, when the caller sent one, its own limit. Always > 0."""
    e = os.environ if env is None else env
    try:
        g = float(e.get(ENV_HARD_MAX, DEFAULT_HARD_MAX_S))
    except (TypeError, ValueError):
        g = DEFAULT_HARD_MAX_S
    cap = g if g > 0 else DEFAULT_HARD_MAX_S
    try:
        c = float(client_s)
        if c > 0 and c != float("inf"):
            cap = min(cap, c)
    except (TypeError, ValueError):
        pass
    return cap


def scale_timeout(base_s: float, mode, cap_s=None) -> float:
    """The read / first-token budget for a placement. Only "offload" is scaled (x OFFLOAD_TIMEOUT_FACTOR), and never
    past cap_s; it is never shorter than base_s. Any other mode (vram, None) returns base_s unchanged."""
    if mode != "offload":
        return base_s
    v = base_s * OFFLOAD_TIMEOUT_FACTOR
    if cap_s is not None and cap_s > 0:
        v = min(v, cap_s)
    return max(base_s, v)
