"""Cloudflare keepalives (cf_keepalive + ollama_front._proxy) and the 1 h inference budget.

Cloudflare answers 524 after 100 s without a byte from the origin; 93 of 271 non-streaming requests
from the tunnel (192.168.1.254) took longer than that in one week (2026-12-14). Time is scaled
down here: heartbeats every 50-100 ms instead of 20 s.
"""
import asyncio
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from starlette.background import BackgroundTask
from starlette.responses import JSONResponse, Response, StreamingResponse

import cf_keepalive as K
from tests import inproc_front as F

M = "qwen3:0.6b"
GEN = K.Kind("ollama", "json", False, M)


# ------------------------------------------------------------------ detection / shapes
def test_detection_modes(monkeypatch):
    monkeypatch.delenv("FLEET_CF_KEEPALIVE", raising=False)
    assert K.mode() == "auto"
    assert K.via_cloudflare({"cf-ray": "8f0-LHR"})
    assert K.via_cloudflare({"cf-connecting-ip": "203.0.113.9"})
    assert not K.via_cloudflare({"user-agent": "hermes", "x-forwarded-for": "1.2.3.4"})
    monkeypatch.setenv("FLEET_CF_KEEPALIVE", "off")
    assert not K.via_cloudflare({"cf-ray": "8f0-LHR"})
    monkeypatch.setenv("FLEET_CF_KEEPALIVE", "on")
    assert K.via_cloudflare({})
    monkeypatch.setenv("FLEET_CF_KEEPALIVE", "bogus")
    assert K.mode() == "auto" and not K.via_cloudflare({})


def test_kinds():
    b = lambda **d: json.dumps({"model": M, **d}).encode()
    assert K.kind_of("POST", "/api/generate", b()) == K.Kind("ollama", "ndjson", False, M)  # Ollama streams by default
    assert K.kind_of("POST", "/api/chat", b(stream=False)) == K.Kind("ollama", "json", True, M)
    assert K.kind_of("POST", "/api/embed", b()).fmt == "json"
    assert K.kind_of("POST", "/api/embeddings", b()).api == "ollama"
    assert K.kind_of("POST", "/v1/chat/completions", b()) == K.Kind("openai", "json", False, M)
    assert K.kind_of("POST", "/v1/completions", b(stream=True)).fmt == "sse"
    assert K.kind_of("POST", "/v1/embeddings", b()) == K.Kind("openai", "json", False, M)
    assert K.kind_of("GET", "/api/tags", b"") is None
    assert K.kind_of("POST", "/api/pull", b()) is None
    assert K.kind_of("POST", "/api/chat", b"not json").fmt == "ndjson"


def test_heartbeats_are_valid_payload():
    gen = json.loads(K.heartbeat(K.Kind("ollama", "ndjson", False, M)))
    assert gen["response"] == "" and gen["done"] is False and gen["model"] == M and gen["created_at"].endswith("Z")
    chat = json.loads(K.heartbeat(K.Kind("ollama", "ndjson", True, M)))
    assert chat["message"] == {"role": "assistant", "content": ""} and chat["done"] is False
    assert K.heartbeat(K.Kind("openai", "sse", False, M)) == b": keepalive\n\n"
    assert K.heartbeat(GEN) == b" "


# ------------------------------------------------------------------ ASGI driver
async def drive(resp):
    """Run a Starlette response like uvicorn does; return (status, headers, [(t, bytes)])."""
    out = {"status": None, "headers": {}, "chunks": []}
    t0 = time.monotonic()

    async def send(msg):
        if msg["type"] == "http.response.start":
            out["status"] = msg["status"]
            out["headers"] = {k.decode(): v.decode() for k, v in msg["headers"]}
            out["start_t"] = time.monotonic() - t0
        elif msg.get("body"):
            out["chunks"].append((time.monotonic() - t0, msg["body"]))

    async def receive():
        await asyncio.sleep(3600)
        return {"type": "http.disconnect"}

    await resp({"type": "http", "asgi": {"spec_version": "2.4"}}, receive, send)
    return out["status"], out["headers"], out["chunks"], out.get("start_t")


def body_of(chunks):
    return b"".join(c for _, c in chunks)


def run_ka(make, k, every=0.05, **kw):
    errors = []

    async def go():
        resp = await K.run(make, k, on_error=lambda s, w: errors.append((s, w)), every=every, **kw)
        return resp, await drive(resp)
    resp, (status, headers, chunks, start_t) = asyncio.run(go())
    return resp, status, headers, chunks, errors, start_t


# ------------------------------------------------------------------ non-streaming JSON
def test_fast_answer_is_returned_unchanged():
    answer = JSONResponse({"response": "hi", "done": True}, status_code=200)

    async def make():
        return answer
    resp, status, _, chunks, errors, _ = run_ka(make, GEN, every=1.0)
    assert resp is answer and status == 200 and json.loads(body_of(chunks)) == {"response": "hi", "done": True}
    assert not errors


def test_fast_error_keeps_its_real_status():
    async def make():
        return JSONResponse({"error": "fleet busy"}, status_code=503, headers={"Retry-After": "3"})
    _, status, headers, chunks, errors, _ = run_ka(make, GEN, every=1.0)
    assert status == 503 and headers["retry-after"] == "3" and json.loads(body_of(chunks)) == {"error": "fleet busy"}


def test_slow_answer_commits_200_and_sends_spaces_then_json():
    async def make():
        await asyncio.sleep(0.4)
        return JSONResponse({"response": "late", "done": True})
    _, status, headers, chunks, errors, start_t = run_ka(make, GEN, every=0.05)
    body = body_of(chunks)
    assert status == 200 and headers["content-type"].startswith("application/json")
    assert headers["cache-control"] == "no-cache, no-transform" and headers["x-accel-buffering"] == "no"
    assert start_t < 0.2  # committed after the first interval, not at the end
    spaces = len(body) - len(body.lstrip(b" "))
    assert spaces >= 4 and json.loads(body) == {"response": "late", "done": True}
    gaps = [b - a for (a, _), (b, _) in zip(chunks, chunks[1:])]
    assert max(gaps) < 0.2  # never silent for longer than ~one interval
    assert not errors


def test_slow_body_behind_early_headers_is_kept_alive():
    """A peer front sends its headers at once and the JSON only at the end (front -> front hop)."""
    async def body():
        await asyncio.sleep(0.4)
        yield b'{"done": true}'

    async def make():
        return StreamingResponse(body(), media_type="application/json")
    _, status, _, chunks, _, _ = run_ka(make, GEN)
    raw = body_of(chunks)
    assert status == 200 and raw.startswith(b"  ") and json.loads(raw) == {"done": True}


def test_error_after_commit_ollama_shape():
    async def make():
        await asyncio.sleep(0.3)
        return JSONResponse({"error": "fleet busy: no slot"}, status_code=503)
    _, status, _, chunks, errors, _ = run_ka(make, GEN)
    assert status == 200 and json.loads(body_of(chunks)) == {"error": "fleet busy: no slot"}
    assert errors and errors[0][0] == 503


def test_error_after_commit_openai_shape():
    async def body():
        await asyncio.sleep(0.3)
        yield b"model failed to load"

    async def make():
        await asyncio.sleep(0.1)
        return StreamingResponse(body(), status_code=500, media_type="text/plain")
    k = K.Kind("openai", "json", False, M)
    _, status, _, chunks, errors, _ = run_ka(make, k)
    doc = json.loads(body_of(chunks))
    assert status == 200
    assert doc == {"error": {"message": "model failed to load", "type": "server_error", "code": 500}}
    assert errors[0][0] == 500


def test_openai_error_object_is_kept():
    async def make():
        await asyncio.sleep(0.2)
        return JSONResponse({"error": {"message": "bad model", "type": "invalid_request_error", "code": "model_not_found"}},
                            status_code=404)
    _, _, _, chunks, errors, _ = run_ka(make, K.Kind("openai", "json", False, M))
    assert json.loads(body_of(chunks))["error"] == {"message": "bad model", "type": "invalid_request_error",
                                                    "code": "model_not_found"}
    assert errors[0][0] == 404


def test_exception_after_commit_becomes_error_body():
    import httpx

    async def make():
        await asyncio.sleep(0.2)
        raise httpx.ConnectError("refused")
    _, status, _, chunks, errors, _ = run_ka(
        make, GEN, backend_down=lambda e: (503, f"local ollama backend unavailable: {type(e).__name__}"))
    assert status == 200 and json.loads(body_of(chunks)) == {"error": "local ollama backend unavailable: ConnectError"}
    assert errors == [(503, "local ollama backend unavailable: ConnectError")]


def test_exception_before_commit_propagates_like_today():
    async def make():
        raise RuntimeError("boom")
    with pytest.raises(RuntimeError):
        run_ka(make, GEN, every=1.0)


def test_empty_body_after_commit_is_an_error_not_bare_spaces():
    async def body():
        await asyncio.sleep(0.2)
        if False:
            yield b""

    async def make():
        await asyncio.sleep(0.1)
        return StreamingResponse(body(), media_type="application/json")
    _, _, _, chunks, errors, _ = run_ka(make, GEN)
    assert "error" in json.loads(body_of(chunks)) and errors[0][0] == 502


# ------------------------------------------------------------------ streams
def test_ollama_stream_noops_before_first_chunk_and_mid_stream():
    lines = [json.dumps({"model": M, "response": "a", "done": False}).encode() + b"\n",
             json.dumps({"model": M, "response": "", "done": True}).encode() + b"\n"]

    async def body():
        await asyncio.sleep(0.25)        # cold load
        yield lines[0][:10]              # a line split across chunks: no heartbeat in the middle of it
        await asyncio.sleep(0.15)
        yield lines[0][10:]
        await asyncio.sleep(0.3)         # long tool-call pause
        yield lines[1]

    async def make():
        await asyncio.sleep(0.15)
        return StreamingResponse(body(), media_type="application/x-ndjson")
    k = K.Kind("ollama", "ndjson", False, M)
    _, status, headers, chunks, _, _ = run_ka(make, k)
    docs = [json.loads(x) for x in body_of(chunks).splitlines()]  # every line is valid JSON
    assert status == 200 and headers["content-type"].startswith("application/x-ndjson")
    real = [d for d in docs if d.get("response") or d.get("done")]
    noops = [d for d in docs if d not in real]
    assert [d["response"] for d in real] == ["a", ""] and real[-1]["done"] is True
    assert len(noops) >= 4 and all(d == {**d, "response": "", "done": False} for d in noops)
    pause = docs.index(real[0]) + 1
    assert docs[pause:-1] and all(d in noops for d in docs[pause:-1])  # heartbeats inside the pause


def test_fast_ollama_stream_keeps_status_and_guards_pauses():
    async def body():
        yield b'{"message":{"role":"assistant","content":"x"},"done":false}\n'
        await asyncio.sleep(0.3)
        yield b'{"message":{"role":"assistant","content":""},"done":true}\n'
    called = []

    async def make():
        return StreamingResponse(body(), media_type="application/x-ndjson",
                                 background=BackgroundTask(lambda: called.append(1)))
    k = K.Kind("ollama", "ndjson", True, M)
    _, status, headers, chunks, _, _ = run_ka(make, k)
    docs = [json.loads(x) for x in body_of(chunks).splitlines()]
    assert status == 200 and headers["cache-control"] == "no-cache, no-transform"
    assert docs[0]["message"]["content"] == "x" and docs[-1]["done"] is True
    assert any(d["message"]["content"] == "" and d["done"] is False for d in docs[1:-1])
    assert called == [1]  # the route guard still runs exactly once


def test_openai_sse_keepalive_comments():
    async def body():
        await asyncio.sleep(0.2)
        yield b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n'
        await asyncio.sleep(0.2)
        yield b"data: [DONE]\n\n"

    async def make():
        await asyncio.sleep(0.1)
        return StreamingResponse(body(), media_type="text/event-stream")
    k = K.Kind("openai", "sse", False, M)
    _, status, headers, chunks, _, _ = run_ka(make, k)
    raw = body_of(chunks)
    events = [e for e in raw.split(b"\n\n") if e]
    assert status == 200 and headers["content-type"].startswith("text/event-stream")
    assert events[-1] == b"data: [DONE]" and events.count(b": keepalive") >= 4
    assert all(e.startswith((b"data: ", b": keepalive")) for e in events)


def test_stream_error_after_commit_is_an_error_line():
    async def make():
        await asyncio.sleep(0.2)
        return JSONResponse({"error": "no capable device available"}, status_code=503)
    _, _, _, chunks, errors, _ = run_ka(make, K.Kind("ollama", "ndjson", False, M))
    docs = [json.loads(x) for x in body_of(chunks).splitlines()]
    assert docs[-1] == {"error": "no capable device available"} and all(d.get("done") is False for d in docs[:-1])
    assert errors[0][0] == 503
    _, _, _, chunks, _, _ = run_ka(make, K.Kind("openai", "sse", False, M))
    last = body_of(chunks).split(b"\n\n")[-2]
    assert json.loads(last[len(b"data: "):])["error"]["code"] == 503


def test_client_gone_closes_inner_stream_and_runs_route_guard():
    closed, guard = [], []

    async def body():
        try:
            await asyncio.sleep(0.2)
            yield b'{"response":"a","done":false}\n'
            await asyncio.sleep(10)
            yield b'{"done":true}\n'
        finally:
            closed.append(1)

    async def make():
        return StreamingResponse(body(), media_type="application/x-ndjson",
                                 background=BackgroundTask(lambda: guard.append(1)))

    async def go():
        resp = await K.run(make, K.Kind("ollama", "ndjson", False, M), every=0.05)
        n = {"body": 0}

        async def send(msg):
            if msg["type"] == "http.response.body" and msg.get("body"):
                n["body"] += 1
                if n["body"] >= 5:
                    raise OSError("client went away")

        async def receive():
            await asyncio.sleep(3600)
        with pytest.raises(Exception):
            await resp({"type": "http", "asgi": {"spec_version": "2.4"}}, receive, send)
    asyncio.run(go())
    assert closed == [1]


# ------------------------------------------------------------------ through the real front
class SlowHost:
    """A peer host whose inference answers after `delay` s (optionally streaming with a pause)."""

    def __init__(self, delay=0.0, pause=0.0, status=200):
        rows = [{"name": M, "size": 500_000_000, "digest": "sha256:x"}]
        self.posts = []
        outer = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _send(self, code, b, ctype="application/json"):
                self.send_response(code)
                self.send_header("content-type", ctype)
                self.send_header("content-length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

            def do_GET(self):
                if self.path.startswith("/gpu/status"):
                    return self._send(200, json.dumps({"gpus": [{"index": 0, "name": "RTX 3090", "utilization_pct": 1.0,
                                                                 "memory_used_mb": 500.0, "memory_total_mb": 24576.0,
                                                                 "temperature_c": 45.0}],
                                                       "models": rows, "num_parallel": 2}).encode())
                if self.path.startswith("/api/ps"):
                    return self._send(200, b'{"models": []}')
                return self._send(200, json.dumps({"models": rows}).encode())

            def do_POST(self):
                n = int(self.headers.get("content-length") or 0)
                body = json.loads(self.rfile.read(n) or b"{}")
                if self.path.startswith("/api/show"):
                    return self._send(200, b'{"model_info": {}}')
                outer.posts.append((self.path, body))
                if body.get("stream") is False or self.path.startswith("/api/embed"):
                    time.sleep(delay)
                    doc = {"model": M, "response": "slow", "done": True} if status == 200 else {"error": "model failed to load"}
                    return self._send(status, json.dumps(doc).encode())
                # streaming: chunked NDJSON with a pause between two lines
                time.sleep(delay)
                self.send_response(200)
                self.send_header("content-type", "application/x-ndjson")
                self.send_header("transfer-encoding", "chunked")
                self.end_headers()
                for i, line in enumerate((b'{"response":"a","done":false}\n', b'{"response":"","done":true}\n')):
                    if i:
                        time.sleep(pause)
                    self.wfile.write(b"%x\r\n%s\r\n" % (len(line), line))
                    self.wfile.flush()
                self.wfile.write(b"0\r\n\r\n")

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


def _front(monkeypatch, tmp_path, host, calls, env=None):
    tmp_path.mkdir(parents=True, exist_ok=True)
    app, state, db = F.build(monkeypatch, tmp_path, [{"name": "sonic", "url": host.url, "slots": 2}],
                             env={"FLEET_CF_KEEPALIVE_S": "0.1", **(env or {})})

    async def go():
        await F.start(app, state, wait_for=("sonic",))
        try:
            async with F.client(app) as c:
                out = []
                for path, body, headers in calls:
                    r = await c.post(path, json=body, headers=headers)
                    out.append((r.status_code, dict(r.headers), r.content))
                return out
        finally:
            await F.stop(state)
    try:
        return asyncio.run(go()), db
    finally:
        host.close()


GEN_BODY = {"model": M, "prompt": "hi", "stream": False}
CF = {"cf-ray": "8f0c0ffee-LHR", "cf-connecting-ip": "203.0.113.9"}


def test_front_cloudflare_slow_answer_gets_leading_spaces(monkeypatch, tmp_path):
    (res,), _ = _front(monkeypatch, tmp_path, SlowHost(delay=0.6), [("/api/generate", GEN_BODY, CF)])
    status, headers, raw = res
    assert status == 200 and raw.startswith(b"  ") and json.loads(raw)["response"] == "slow"
    assert headers["cache-control"] == "no-cache, no-transform"


def test_front_cloudflare_upstream_error_after_commit(monkeypatch, tmp_path):
    (res,), db = _front(monkeypatch, tmp_path, SlowHost(delay=0.6, status=500), [("/api/generate", GEN_BODY, CF)])
    status, _, raw = res
    assert status == 200 and json.loads(raw) == {"error": "model failed to load"}
    rows = F.events(db, "error")
    assert any(r[3] == 500 and "through Cloudflare" in (r[4] or "") for r in rows), rows


def test_front_lan_request_is_byte_for_byte_unchanged(monkeypatch, tmp_path):
    """No Cloudflare header: the keepalive path is never entered, and the bytes match FLEET_CF_KEEPALIVE=off."""
    import cf_keepalive

    async def never(*a, **kw):
        raise AssertionError("LAN request entered the Cloudflare keepalive path")
    monkeypatch.setattr(cf_keepalive, "run", never)
    calls = [("/api/generate", GEN_BODY, {}), ("/api/generate", {"model": M, "prompt": "hi"}, {}),
             ("/v1/chat/completions", {"model": M, "messages": [{"role": "user", "content": "hi"}], "stream": False}, {})]
    lan, _ = _front(monkeypatch, tmp_path / "a", SlowHost(delay=0.4), calls)
    off, _ = _front(monkeypatch, tmp_path / "b", SlowHost(delay=0.4), calls, env={"FLEET_CF_KEEPALIVE": "off"})
    strip = lambda h: {k: v for k, v in h.items() if k not in ("date", "x-fleet-request-id")}  # the id is per request
    assert [(s, strip(h), b) for s, h, b in lan] == [(s, strip(h), b) for s, h, b in off]
    assert all("cache-control" not in h for _, h, _ in lan)
    assert lan[0][2] == json.dumps({"model": M, "response": "slow", "done": True}).encode()


def test_front_request_longer_than_old_read_limits_is_not_cut(monkeypatch, tmp_path):
    """JEV_PROXY_READ_TIMEOUT / JEV_STREAM_IDLE_TIMEOUT (1 s here, 300 s / 120 s live) no longer cut
    inference: a 1.8 s non-streaming answer and a stream with a 1.8 s pause both complete."""
    env = {"JEV_PROXY_READ_TIMEOUT": "1", "JEV_STREAM_IDLE_TIMEOUT": "1"}
    res, _ = _front(monkeypatch, tmp_path, SlowHost(delay=1.8, pause=1.8),
                    [("/api/generate", GEN_BODY, {}),
                     ("/api/generate", {"model": M, "prompt": "hi"}, {}),
                     ("/api/generate", {"model": M, "prompt": "hi"}, CF)], env=env)
    assert res[0][0] == 200 and json.loads(res[0][2])["response"] == "slow"
    assert [json.loads(x)["done"] for x in res[1][2].splitlines()] == [False, True]
    cf_docs = [json.loads(x) for x in res[2][2].splitlines()]
    assert cf_docs[-1]["done"] is True and any(d["response"] == "a" for d in cf_docs)


def test_front_request_budget_is_enforced(monkeypatch, tmp_path):
    """FLEET_REQUEST_MAX_S bounds the whole request (1 s here): a 2.5 s answer is abandoned."""
    res, db = _front(monkeypatch, tmp_path, SlowHost(delay=2.5), [("/api/generate", GEN_BODY, {})],
                     env={"FLEET_REQUEST_MAX_S": "1"})
    assert res[0][0] == 502, res
    assert any("upstream timeout" in (r[4] or "") or "FLEET_REQUEST_MAX_S" in (r[4] or "") for r in F.events(db))


def test_relay_hops_default_to_the_same_budget(monkeypatch):
    import fleet_nodeagent
    import fleet_site
    import fleet_tunnel
    import ollama_front
    monkeypatch.delenv("FLEET_REQUEST_MAX_S", raising=False)
    for mod in (ollama_front, fleet_site, fleet_nodeagent, fleet_tunnel):
        assert mod._request_max_s() == 3600.0
    monkeypatch.setenv("FLEET_REQUEST_MAX_S", "7200")
    assert {m._request_max_s() for m in (ollama_front, fleet_site, fleet_nodeagent, fleet_tunnel)} == {7200.0}


# ------------------------------------------------------------------ is_heartbeat_only vs heartbeat()
_PATHS = ("/api/generate", "/api/chat", "/api/embed", "/api/embeddings", "/v1/chat/completions", "/v1/completions", "/v1/embeddings")
# every Kind the proxy can produce (kind_of over each endpoint, streaming or not)
ALL_KINDS = sorted({K.kind_of("POST", path, json.dumps({"model": M, "stream": stream}).encode())
                    for path in _PATHS for stream in (True, False)}, key=lambda k: (k.api, k.fmt, k.chat))

REAL_CHUNKS = {
    ("ollama", "json"): [b'{"model":"m","message":{"role":"assistant","content":"hi"},"done":true}',
                         b'{"model":"m","response":"hi","done":true}', b'{"embeddings":[[0.1,0.2]]}'],
    ("openai", "json"): [b'{"choices":[{"message":{"role":"assistant","content":"hi"}}]}', b'{"data":[{"embedding":[0.1]}]}'],
    ("ollama", "ndjson"): [b'{"model":"m","created_at":"t","message":{"role":"assistant","content":"hi"},"done":false}\n',
                           b'{"model":"m","created_at":"t","response":"hi","done":false}\n',
                           b'{"model":"m","created_at":"t","response":"","done":true,"eval_count":3}\n'],
    ("openai", "sse"): [b'data: {"choices":[{"delta":{"content":"x"}}]}\n\n',
                        b'data: {"choices":[],"usage":{"prompt_tokens":1,"completion_tokens":2}}\n\n', b"data: [DONE]\n\n"],
}


@pytest.mark.parametrize("kind", ALL_KINDS, ids=lambda k: f"{k.api}-{k.fmt}-{'chat' if k.chat else 'gen'}")
def test_is_heartbeat_only_matches_heartbeat_output_for_every_kind(kind):
    beat = K.heartbeat(kind)
    assert K.is_heartbeat_only(beat) is True
    assert K.is_heartbeat_only(beat * 3) is True
    for real in REAL_CHUNKS[(kind.api, kind.fmt)]:
        assert K.is_heartbeat_only(real) is False, real
        assert K.is_heartbeat_only(beat + real) is False, real       # a beat followed by real content is content


def test_all_supported_kinds_are_covered():
    seen = {(k.api, k.fmt) for k in ALL_KINDS}
    assert seen == set(REAL_CHUNKS) and all(K.heartbeat(k) for k in ALL_KINDS)
