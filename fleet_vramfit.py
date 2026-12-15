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
