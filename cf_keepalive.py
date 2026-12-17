"""Keep slow Ollama requests alive through Cloudflare.

Cloudflare answers 524 when the origin sends no byte for 100 s (not raisable below Enterprise).
llm.beinno.com reaches this front through the "Hazem" tunnel, and a queued / cold-loading /
non-streaming generation easily stays silent longer. For requests that came through Cloudflare
(a Cf-Ray or Cf-Connecting-Ip header; FLEET_CF_KEEPALIVE=auto|on|off) this module:

* non-streaming JSON: when the answer is not ready within FLEET_CF_KEEPALIVE_S (20 s), commits a
  200 with the endpoint's Content-Type and sends one space per interval (leading whitespace is
  valid JSON), then the real body. An upstream failure after that point becomes a JSON error body
  in the endpoint's own shape ({"error": "..."} for Ollama, {"error": {message,type,code}} for
  OpenAI) and is reported through on_error so the real status lands in events.db.
* Ollama NDJSON streams: a valid no-op chunk (empty response / empty assistant message,
  done=false) per interval of silence, before the first chunk and mid-stream.
* OpenAI SSE streams: an SSE comment line ": keepalive" per interval of silence.

A request that is answered within the first interval keeps its real status code and body.
LAN requests (no Cloudflare header) never reach this module.
"""
from __future__ import annotations

import asyncio
import json
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Awaitable, Callable, Optional

from starlette.responses import Response, StreamingResponse

ERROR_BODY_CAP = 65536

# Cloudflare and any proxy in between: stream, never buffer or compress.
STREAM_HEADERS = {"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"}

_OLLAMA_JSON = ("/api/embed", "/api/embeddings")
_OLLAMA_STREAMABLE = ("/api/generate", "/api/chat")
_OPENAI_STREAMABLE = ("/v1/chat/completions", "/v1/completions")
_OPENAI_JSON = ("/v1/embeddings",)


def mode() -> str:
    m = (os.environ.get("FLEET_CF_KEEPALIVE") or "auto").strip().lower()
    return m if m in ("auto", "on", "off") else "auto"


def via_cloudflare(headers) -> bool:
    """True when this request should get Cloudflare keepalives (header detection, or forced by env)."""
    m = mode()
    if m == "off":
        return False
    if m == "on":
        return True
    return bool(headers.get("cf-ray") or headers.get("cf-connecting-ip"))


def wanted(headers, interactive: bool = False) -> bool:
    """Keepalives for this request: it came through Cloudflare, or it is an interactive editor/IDE
    client that may now wait minutes in the queue (FLEET_KEEPALIVE_INTERACTIVE=1 default, 0 = off)."""
    if mode() == "off":
        return False
    if via_cloudflare(headers):
        return True
    return interactive and (os.environ.get("FLEET_KEEPALIVE_INTERACTIVE", "1").strip().lower()
                            not in ("0", "off", "no", "false"))


def interval() -> float:
    try:
        return max(0.01, float(os.environ.get("FLEET_CF_KEEPALIVE_S", "20")))
    except ValueError:
        return 20.0


def interactive_first_wait() -> float:
    """Seconds of silence before an interactive editor's STREAMING request gets its 200 + first no-op
    chunk (FLEET_INTERACTIVE_FIRST_BYTE_S, default 5). Editors and HTTP stacks run a first-byte /
    headers timer that the 20 s Cloudflare interval could exceed while the request queues or a model
    cold-loads; the validation errors that matter (unknown model, unsupported tools, cloud sign-in)
    normally answer well within it and keep their real status. Non-streaming JSON keeps interval()."""
    try:
        return max(0.01, float(os.environ.get("FLEET_INTERACTIVE_FIRST_BYTE_S", "5")))
    except ValueError:
        return 5.0


@dataclass(frozen=True)
class Kind:
    api: str      # "ollama" | "openai"
    fmt: str      # "json" | "ndjson" | "sse"
    chat: bool    # Ollama /api/chat (no-op chunk carries a message)
    model: str


def kind_of(method: str, path: str, body: bytes) -> Optional[Kind]:
    """The response shape of an inference request, or None when keepalives do not apply."""
    if method.upper() != "POST":
        return None
    if path not in _OLLAMA_JSON + _OLLAMA_STREAMABLE + _OPENAI_STREAMABLE + _OPENAI_JSON:
        return None
    try:
        doc = json.loads(body or b"{}")
    except ValueError:
        doc = {}
    if not isinstance(doc, dict):
        doc = {}
    model = doc.get("model") if isinstance(doc.get("model"), str) else ""
    if path in _OLLAMA_STREAMABLE:
        # Ollama streams unless the caller says "stream": false.
        return Kind("ollama", "json" if doc.get("stream") is False else "ndjson", path == "/api/chat", model)
    if path in _OLLAMA_JSON:
        return Kind("ollama", "json", False, model)
    if path in _OPENAI_STREAMABLE:
        return Kind("openai", "sse" if doc.get("stream") is True else "json", False, model)
    return Kind("openai", "json", False, model)


def content_type(k: Kind) -> str:
    return {"json": "application/json", "ndjson": "application/x-ndjson", "sse": "text/event-stream"}[k.fmt]


def heartbeat(k: Kind) -> bytes:
    if k.fmt == "json":
        return b" "
    if k.fmt == "sse":
        return b": keepalive\n\n"
    now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    doc = {"model": k.model, "created_at": now}
    if k.chat:
        doc["message"] = {"role": "assistant", "content": ""}
    else:
        doc["response"] = ""
    doc["done"] = False
    return (json.dumps(doc) + "\n").encode()


_NOOP_KEYS = {"model", "created_at", "message", "response", "done"}


def is_heartbeat_only(chunk: bytes) -> bool:
    """True when `chunk` is nothing but keepalive output of heartbeat(): whitespace, an SSE comment line, or
    Ollama no-op NDJSON lines (done=false, empty response / assistant content, nothing else). Anything that
    does not parse as exactly that (partial lines, real tokens, errors, thinking text) is real content."""
    if not chunk.strip():
        return True
    for line in chunk.split(b"\n"):
        line = line.strip()
        if not line or line.startswith(b":"):
            continue
        try:
            d = json.loads(line)
        except ValueError:
            return False
        if not isinstance(d, dict) or not set(d) <= _NOOP_KEYS or d.get("done") is not False:
            return False
        if d.get("response", "") != "":
            return False
        m = d.get("message")
        if m is not None and not (isinstance(m, dict) and set(m) <= {"role", "content"} and m.get("content", "") == ""):
            return False
    return True


def _can_beat(k: Kind, sent: bytes, body_started: bool) -> bool:
    """A heartbeat may only go where it keeps the payload valid."""
    if k.fmt == "json":
        return not body_started              # whitespace only before the JSON document
    if not body_started:
        return True
    if k.fmt == "ndjson":
        return sent.endswith(b"\n")          # between lines
    return sent.endswith(b"\n\n")            # between SSE events


def error_message(status: int, raw: bytes) -> tuple[str, object]:
    """(message, OpenAI error object or None) taken from an upstream error body."""
    text = raw[:ERROR_BODY_CAP].decode("utf-8", "replace").strip()
    try:
        doc = json.loads(text) if text else None
    except ValueError:
        doc = None
    if isinstance(doc, dict) and "error" in doc:
        err = doc["error"]
        if isinstance(err, dict):
            return str(err.get("message") or json.dumps(err)), err
        return str(err), None
    return (" ".join(text.split())[:2000] or f"upstream answered HTTP {status}"), None


def error_body(k: Kind, status: int, message: str, oai: object = None) -> bytes:
    if k.api == "openai":
        err = dict(oai) if isinstance(oai, dict) else {}
        err.setdefault("message", message)
        err.setdefault("type", "invalid_request_error" if 400 <= status < 500 else "server_error")
        err.setdefault("code", status)
        doc = {"error": err}
    else:
        doc = {"error": message}
    data = json.dumps(doc).encode()
    if k.fmt == "sse":
        return b"data: " + data + b"\n\n"
    if k.fmt == "ndjson":
        return data + b"\n"
    return data


async def _beats_until(fut: asyncio.Future, k: Kind, every: float, state: dict):
    """Yield heartbeats while fut is pending, one per `every` seconds of silence (where valid)."""
    while not fut.done():
        await asyncio.wait({fut}, timeout=every)
        if not fut.done() and _can_beat(k, state["tail"], state["body_started"]):
            state["beats"] += 1
            yield heartbeat(k)


async def _cancel(fut):
    if fut is not None and not fut.done():
        fut.cancel()
        try:
            await fut
        except BaseException:
            pass


async def _close_inner(resp, it, task):
    if it is not None:
        try:
            await it.aclose()
        except BaseException:
            pass
    if task is not None and not task.done():
        task.cancel()
        try:
            await task
        except BaseException:
            pass
    bg = getattr(resp, "background", None) if resp is not None else None
    if bg is not None:
        await bg()


def _note(state: dict, chunk: bytes):
    if chunk:
        state["body_started"] = True
        state["tail"] = (state["tail"] + chunk)[-2:]
        state["bytes"] += len(chunk)


async def run(make_response: Callable[[], Awaitable[Response]], k: Kind,
              on_error: Callable[[int, str], None] | None = None,
              every: float | None = None, first_wait: float | None = None,
              backend_down: Callable[[BaseException], Optional[tuple[int, str]]] | None = None) -> Response:
    """Run the proxy coroutine; keep the Cloudflare connection alive while it is silent.

    backend_down(exc) -> (status, message) maps an exception raised by the proxy after the 200
    was committed to an error body (None: unknown, message from the exception).
    """
    every = interval() if every is None else every
    first_wait = every if first_wait is None else first_wait
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    task = asyncio.ensure_future(make_response())
    try:
        await asyncio.wait({task}, timeout=first_wait)
    except BaseException:
        task.cancel()
        raise
    resp = None
    it = None
    first = None
    if task.done():
        resp = task.result()  # an exception here propagates exactly as without keepalives
        if not isinstance(resp, StreamingResponse):
            return resp  # a complete answer within the first interval: unchanged
        it = resp.body_iterator.__aiter__()
        first = asyncio.ensure_future(it.__anext__())
        try:
            await asyncio.wait({first}, timeout=max(0.0, first_wait - (loop.time() - t0)))
        except BaseException:
            await _cancel(first)
            await _close_inner(resp, it, None)
            raise
        if first.done():
            # Upstream already speaking: keep its real status and headers, only guard silences.
            resp.headers.update(STREAM_HEADERS)
            resp.body_iterator = _passthrough(resp, it, first, k, every)
            return resp
    state = {"tail": b"", "body_started": False, "bytes": 0, "beats": 0}
    return StreamingResponse(_committed(task, resp, it, first, k, every, state, on_error, backend_down),
                             status_code=200, media_type=content_type(k), headers=dict(STREAM_HEADERS))


async def _passthrough(resp, it, first, k: Kind, every: float):
    state = {"tail": b"", "body_started": False, "bytes": 0, "beats": 0}
    fut = first
    try:
        while True:
            if k.fmt != "json":
                async for hb in _beats_until(fut, k, every, state):
                    yield hb
            try:
                chunk = await fut
            except StopAsyncIteration:
                return
            fut = None
            _note(state, chunk)
            yield chunk
            fut = asyncio.ensure_future(it.__anext__())
    finally:
        await _cancel(fut)
        try:
            await it.aclose()
        except BaseException:
            pass


async def _committed(task, resp, it, first, k: Kind, every: float, state: dict, on_error, backend_down):
    """Body of a response whose 200 is already committed: heartbeats, then the real body or an error."""
    fut = None
    try:
        state["beats"] += 1
        yield heartbeat(k)  # flush headers + first byte at once
        if resp is None:
            async for hb in _beats_until(task, k, every, state):
                yield hb
            try:
                resp = task.result()
            except Exception as exc:
                mapped = backend_down(exc) if backend_down else None
                status, msg = mapped or (502, f"proxy failure: {type(exc).__name__}: {exc}")
                if on_error:
                    on_error(status, msg)
                yield error_body(k, status, msg)
                return
        status = resp.status_code
        if not isinstance(resp, StreamingResponse):
            raw = bytes(resp.body or b"")
            if 200 <= status < 300:
                _note(state, raw)
                yield raw
            else:
                msg, oai = error_message(status, raw)
                if on_error:
                    on_error(status, msg)
                yield error_body(k, status, msg, oai)
            return
        if it is None:
            it = resp.body_iterator.__aiter__()
        fut = first if first is not None else asyncio.ensure_future(it.__anext__())
        first = None
        err_raw = b"" if not (200 <= status < 300) else None
        while True:
            async for hb in _beats_until(fut, k, every, state):
                yield hb
            try:
                chunk = await fut
            except StopAsyncIteration:
                fut = None
                break
            fut = None
            if err_raw is not None:
                if len(err_raw) < ERROR_BODY_CAP:
                    err_raw += chunk
            elif chunk:
                _note(state, chunk)
                yield chunk
            fut = asyncio.ensure_future(it.__anext__())
        if err_raw is not None:
            msg, oai = error_message(status, err_raw)
            if on_error:
                on_error(status, msg)
            yield error_body(k, status, msg, oai)
        elif k.fmt == "json" and state["bytes"] == 0:
            msg = "upstream closed the response without a body (see the fleet events log)"
            if on_error:
                on_error(502, msg)
            yield error_body(k, 502, msg)
    finally:
        await _cancel(fut)
        await _cancel(first)
        await _close_inner(resp, it, task)
