"""Wire format for pinned diagnostics; usable by the stdlib worker."""
import math

def timeout_s(value):
    try:
        value = float(value)
        return max(5, min(300, value)) if math.isfinite(value) else 120
    except (TypeError, ValueError):
        return 120


def result(body):
    return {"ok": False, "selected": {"controller": body.get("controller"), "device": body.get("device"), "model": body.get("model")},
            "actual": {"controller": None, "device": None, "host": None, "gpu": None, "confirmed": False, "confirmation": "none", "model": None, "digest": None},
            "model": body.get("model"), "digest": None, "response": None, "elapsed_ms": None, "ttft_ms": None,
            "eval_count": None, "prompt_eval_count": None, "tokens_per_s": None, "error": None}


def error_code(message, status=None):
    low = str(message).lower()
    if any(s in low for s in ("out of memory", "insufficient memory", "cannot allocate", "requires more", "cuda malloc", "oom")):
        return "insufficient_memory"
    if "not found" in low or status == 404:
        return "model_unavailable"
    if "reserved" in low:
        return "reserved_for_user"
    return "controller_unreachable"


