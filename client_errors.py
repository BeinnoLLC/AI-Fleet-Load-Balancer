"""Readable, client-shaped errors for editors and apps (Zed, VS Code extensions, Open WebUI, SDKs).

Why (events.db, 2026-12-12..15, Zed on 192.168.1.170):
* the front's own errors were {"error": "<string>"} on /v1/* routes too. OpenAI clients (Zed's
  open_ai crate, the OpenAI SDKs) parse {"error": {"message", "type", "code"}}; Zed reads
  `code` as a string. A string error only survives as a raw "HTTP 503 <body>" fallback.
* a model no host has at all (an LM Studio style alias such as
  "text-embedding-nomic-embed-text-v1.5") got "All GPUs that can run X are busy; retry in 30 s"
  whenever raider was yielded to its user: a retry loop for a request that can never succeed.
  It is a 404 model_not_found, and a few well-known aliases map onto the fleet's real names.
* Ollama cloud models ("…:cloud") listed by a host that is not signed in to ollama.com answered
  401 with an empty reason: the editor then blames its own API key. The front now names the host,
  remembers the refusal (and stops advertising the model there) and answers 502.
* upstream 4xx bodies were never written to events.db, so 38 × 400 had no reason. upstream_reason()
  extracts the message for the log.

Pure helpers: no FastAPI app state, so they are unit-testable on their own.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from typing import Iterable, Optional

from starlette.responses import JSONResponse, Response

# ------------------------------------------------------------------ shapes

_TYPES = {400: "invalid_request_error", 401: "authentication_error", 403: "permission_error",
          404: "invalid_request_error", 409: "invalid_request_error", 413: "invalid_request_error",
          429: "rate_limit_error"}


def api_of(path: str) -> str:
    """'openai' for the OpenAI-compatible /v1/* routes, else 'ollama'."""
    return "openai" if (path or "").startswith("/v1/") else "ollama"


def error_doc(path: str, status: int, message: str, code: Optional[str] = None) -> dict:
    """The error body a client of this route expects."""
    if api_of(path) == "openai":
        return {"error": {"message": message,
                          "type": _TYPES.get(status, "server_error" if status >= 500 else "invalid_request_error"),
                          "param": None,
                          "code": str(code if code is not None else status)}}
    return {"error": message}


def error_response(path: str, status: int, message: str, code: Optional[str] = None,
                   retry_after: Optional[int] = None, headers: Optional[dict] = None) -> JSONResponse:
    h = dict(headers or {})
    if retry_after is not None:
        h["Retry-After"] = str(max(1, int(retry_after)))
    return JSONResponse(error_doc(path, status, message, code), status_code=status, headers=h)


def _default_retry_after() -> int:
    try:
        return max(1, int(os.environ.get("JEV_BUSY_RETRY_AFTER", "15")))
    except ValueError:
        return 15


def normalize(path: str, resp: Response) -> Response:
    """Reshape a front-generated JSON error for the route's API; add Retry-After to a bare 503/429.

    Only complete (non-streaming) JSON responses with status >= 400 are touched; streams and
    successful answers pass through unchanged. A body that already has an OpenAI error object
    keeps it. The status code and every other header are preserved.
    """
    status = getattr(resp, "status_code", 200) or 200
    if status < 400 or not hasattr(resp, "body") or getattr(resp, "body_iterator", None) is not None:
        return resp
    ctype = (resp.headers.get("content-type") or "").lower()
    raw = bytes(resp.body or b"")
    msg = None
    doc = None
    if "json" in ctype or raw[:1] in (b"{", b"["):
        try:
            doc = json.loads(raw or b"null")
        except ValueError:
            doc = None
    if isinstance(doc, dict) and isinstance(doc.get("error"), dict) and doc["error"].get("message"):
        msg = None  # already a proper OpenAI error object
    elif isinstance(doc, dict) and isinstance(doc.get("error"), str) and api_of(path) == "ollama":
        msg = None  # already the Ollama shape
    elif isinstance(doc, dict) and doc.get("error") is not None:
        msg = str(doc["error"])
    elif not raw:
        msg = f"HTTP {status} from the fleet front"
    elif doc is None:
        msg = " ".join(raw.decode("utf-8", "replace").split())[:2000]
    headers = {k: v for k, v in resp.headers.items() if k.lower() not in ("content-length", "content-type")}
    add_ra = status in (429, 503) and not any(k.lower() == "retry-after" for k in headers)
    if add_ra:
        headers["Retry-After"] = str(_default_retry_after())
    if msg is None:
        if not add_ra:
            return resp
        return Response(raw, status_code=status, headers=headers, media_type=ctype or "application/json")
    out = error_doc(path, status, msg)
    if api_of(path) == "openai" and isinstance(doc, dict):
        # keep the extras some callers read (retry_after, queue_depth...) at the top level
        for k, v in doc.items():
            if k != "error":
                out.setdefault(k, v)
    return JSONResponse(out, status_code=status, headers=headers)


def upstream_reason(status: int, raw: bytes, cap: int = 300) -> str:
    """'upstream 400: <message>' from an Ollama / OpenAI error body, for events.db."""
    text = (raw or b"")[-4096:].decode("utf-8", "replace").strip()
    msg = ""
    for line in reversed([ln for ln in text.splitlines() if ln.strip()] or [text]):
        s = line.strip()
        if s.startswith("data:"):
            s = s[5:].strip()
        try:
            doc = json.loads(s)
        except ValueError:
            continue
        if isinstance(doc, dict) and doc.get("error") is not None:
            err = doc["error"]
            msg = str(err.get("message") or json.dumps(err)) if isinstance(err, dict) else str(err)
            break
    if not msg:
        msg = " ".join(text.split())
    return f"upstream {status}: {msg or '(empty body)'}"[:cap]


# ------------------------------------------------------------------ model names

# Names other local-model tools use for models the fleet carries under Ollama names.
DEFAULT_ALIASES = {
    "text-embedding-nomic-embed-text-v1.5": "nomic-embed-text",
    "text-embedding-nomic-embed-text-v1": "nomic-embed-text",
    "nomic-embed-text-v1.5": "nomic-embed-text",
    "nomic-ai/nomic-embed-text-v1.5": "nomic-embed-text",
    "text-embedding-bge-m3": "bge-m3",
    "text-embedding-qwen3-embedding-0.6b": "qwen3-embedding:0.6b",
    # Ollama's bare / :latest tags for these families point at one size; the fleet carries them by size tag.
    "qwen3-coder": "qwen3-coder:30b",
    "qwen3-coder:latest": "qwen3-coder:30b",
    "qwen3.8": "qwen3.8:27b",
    "qwen3.8:latest": "qwen3.8:27b",
}


def aliases() -> dict:
    """DEFAULT_ALIASES plus FLEET_MODEL_ALIASES (JSON object, or "alias=model,alias2=model2")."""
    out = dict(DEFAULT_ALIASES)
    raw = (os.environ.get("FLEET_MODEL_ALIASES") or "").strip()
    if raw:
        try:
            doc = json.loads(raw)
            if isinstance(doc, dict):
                out.update({str(k).lower(): str(v) for k, v in doc.items()})
        except ValueError:
            for part in raw.split(","):
                if "=" in part:
                    k, v = part.split("=", 1)
                    if k.strip() and v.strip():
                        out[k.strip().lower()] = v.strip()
    return out


def _base(name: str) -> str:
    return re.sub(r"(?:-ctx\d+k)+$", "", name or "") or (name or "")


def known(name: str, names: Iterable[str]) -> bool:
    """name (or name:latest, or its base without a -ctxNk window suffix) is in names."""
    pool = set()
    for n in names:
        if isinstance(n, str) and n:
            pool.add(n)
            b = _base(n)
            pool.add(b)
            if b.endswith(":latest"):
                pool.add(b[:-7])
    b = _base(name)
    return bool(name) and (name in pool or b in pool or f"{b}:latest" in pool)


def resolve_alias(name: str, names: Iterable[str]) -> Optional[str]:
    """The fleet name for an alias, only when name itself is unknown and the target is known."""
    if not isinstance(name, str) or not name:
        return None
    names = list(names)
    if not names or known(name, names):
        return None
    target = aliases().get(name.lower())
    if target and known(target, names):
        return target
    return None


def is_cloud(model: Optional[str]) -> bool:
    """Ollama cloud models: 'kimi-k3:cloud', 'glm-5.3:cloud-ctx64k', 'gpt-oss:120b-cloud'."""
    b = _base(model or "")
    return b.endswith(":cloud") or b.endswith("-cloud")


def not_found_message(model: str) -> str:
    return (f"model '{model}' not found on any fleet host; GET /v1/models (or /api/tags) lists the "
            f"models the fleet can serve")


# ------------------------------------------------------------------ cloud sign-in refusals

class CloudRefusals:
    """(host, model) pairs whose host answered 401/403 for an Ollama cloud model (not signed in)."""

    def __init__(self, ttl_s: Optional[float] = None):
        self._ttl = ttl_s
        self._d: dict = {}
        self._lock = threading.Lock()

    def ttl(self) -> float:
        if self._ttl is not None:
            return self._ttl
        try:
            return max(1.0, float(os.environ.get("FLEET_CLOUD_REFUSAL_TTL_S", "21600")))
        except ValueError:
            return 21600.0

    def note(self, host: str, model: str, now: Optional[float] = None) -> None:
        now = time.monotonic() if now is None else now
        with self._lock:
            self._d[(host, _base(model))] = now + self.ttl()

    def refused(self, host: str, model: str, now: Optional[float] = None) -> bool:
        now = time.monotonic() if now is None else now
        key = (host, _base(model))
        with self._lock:
            until = self._d.get(key)
            if until is None:
                return False
            if until <= now:
                self._d.pop(key, None)
                return False
            return True

    def hosts_for(self, model: str, now: Optional[float] = None) -> list:
        now = time.monotonic() if now is None else now
        b = _base(model)
        with self._lock:
            return sorted(h for (h, m), until in self._d.items() if m == b and until > now)


def cloud_message(model: str, host: str) -> str:
    return (f"{model} is an Ollama cloud model, and fleet host {host} is not signed in to ollama.com "
            f"(it answered 401). Run `ollama signin` on that host, or pick a local model.")
