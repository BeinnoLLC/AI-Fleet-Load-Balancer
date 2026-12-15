"""Editor/app-facing errors (client_errors): shapes, 404 for unknown models, aliases, cloud sign-in, logged reasons.

Seen in events.db 2026-12-12..15 (Zed and an undici client on 192.168.1.170): 24 x 401 for Ollama cloud
models on a host not signed in to ollama.com, 38 x 400 and 6 x 404 with no reason in the log, and
"busy, retry in 30 s" 503s for a model name no host has (LM Studio's "text-embedding-nomic-embed-text-v1.5").
"""
import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from starlette.responses import JSONResponse, StreamingResponse

import client_errors as CE
import ollama_front
from tests import inproc_front as F

ZED = {"user-agent": "Zed/1.32.0+stable.402.53049128656d3c46bf"}
MSG = [{"role": "user", "content": "hi"}]


# ------------------------------------------------------------------ unit

def test_error_doc_shapes():
    d = CE.error_doc("/v1/chat/completions", 404, "nope", code="model_not_found")
    assert d == {"error": {"message": "nope", "type": "invalid_request_error", "param": None, "code": "model_not_found"}}
    assert CE.error_doc("/v1/embeddings", 503, "busy")["error"]["type"] == "server_error"
    assert CE.error_doc("/v1/embeddings", 503, "busy")["error"]["code"] == "503"  # Zed reads code as a string
    assert CE.error_doc("/api/chat", 404, "nope") == {"error": "nope"}


def test_normalize_reshapes_front_errors_on_v1_only():
    r = CE.normalize("/v1/chat/completions", JSONResponse({"error": "All GPUs busy", "retry_after": 5}, status_code=503,
                                                          headers={"Retry-After": "5"}))
    body = json.loads(r.body)
    assert r.status_code == 503 and r.headers["retry-after"] == "5"
    assert body["error"]["message"] == "All GPUs busy" and body["retry_after"] == 5
    same = JSONResponse({"error": "All GPUs busy"}, status_code=503, headers={"Retry-After": "5"})
    assert CE.normalize("/api/chat", same) is same                    # Ollama shape already right
    bare = CE.normalize("/api/chat", JSONResponse({"error": "x"}, status_code=503))
    assert bare.headers["retry-after"]                                # a 503 always says when to retry
    ok = JSONResponse({"a": 1})
    assert CE.normalize("/v1/chat/completions", ok) is ok
    proper = JSONResponse({"error": {"message": "m", "type": "t"}}, status_code=400)
    assert CE.normalize("/v1/chat/completions", proper) is proper

    async def gen():
        yield b"x"
    s = StreamingResponse(gen(), status_code=500)
    assert CE.normalize("/v1/chat/completions", s) is s               # streams are never buffered here
    empty = CE.normalize("/v1/chat/completions", JSONResponse(None, status_code=502))
    assert json.loads(empty.body)["error"]["message"]


def test_upstream_reason():
    assert CE.upstream_reason(400, b'{"error":"registry.ollama.ai/library/gemma3:4b does not support tools"}') == \
        "upstream 400: registry.ollama.ai/library/gemma3:4b does not support tools"
    assert CE.upstream_reason(400, b'{"error":{"message":"bad tools","type":"api_error"}}') == "upstream 400: bad tools"
    assert CE.upstream_reason(500, b'data: {"error":{"message":"boom"}}\n\n') == "upstream 500: boom"
    assert CE.upstream_reason(401, b"") == "upstream 401: (empty body)"
    assert CE.upstream_reason(403, b"Forbidden\n") == "upstream 403: Forbidden"


def test_known_and_aliases(monkeypatch):
    names = ["nomic-embed-text:latest", "glm-4.7-flash:latest-ctx64k", "qwen3:4b"]
    assert CE.known("nomic-embed-text", names) and CE.known("glm-4.7-flash", names)
    assert CE.known("glm-4.7-flash:latest-ctx128k", names) and CE.known("qwen3:4b-ctx64k", names)
    assert not CE.known("text-embedding-nomic-embed-text-v1.5", names)
    assert CE.resolve_alias("text-embedding-nomic-embed-text-v1.5", names) == "nomic-embed-text"
    assert CE.resolve_alias("TEXT-EMBEDDING-NOMIC-EMBED-TEXT-V1.5", names) == "nomic-embed-text"
    assert CE.resolve_alias("qwen3:4b", names) is None               # a real name is never re-mapped
    assert CE.resolve_alias("text-embedding-bge-m3", names) is None  # target not in the fleet: no alias
    assert CE.resolve_alias("anything", []) is None                  # nothing known yet: hands off
    monkeypatch.setenv("FLEET_MODEL_ALIASES", '{"gpt-4o-mini": "qwen3:4b"}')
    assert CE.resolve_alias("gpt-4o-mini", names) == "qwen3:4b"
    monkeypatch.setenv("FLEET_MODEL_ALIASES", "coder=qwen3:4b, x=")
    assert CE.resolve_alias("coder", names) == "qwen3:4b"


def test_cloud_detection_and_refusal_memory():
    assert CE.is_cloud("kimi-k3:cloud") and CE.is_cloud("glm-5.3:cloud-ctx64k") and CE.is_cloud("gpt-oss:120b-cloud")
    assert not CE.is_cloud("glm-4.7-flash:latest") and not CE.is_cloud("cloudy:1b")
    r = CE.CloudRefusals(ttl_s=10)
    r.note("sonic", "kimi-k3:cloud-ctx64k", now=100)
    assert r.refused("sonic", "kimi-k3:cloud", now=105) and not r.refused("vulcan-g1", "kimi-k3:cloud", now=105)
    assert r.hosts_for("kimi-k3:cloud", now=105) == ["sonic"]
    assert not r.refused("sonic", "kimi-k3:cloud", now=111)          # expires: a later sign-in is picked up


# ------------------------------------------------------------------ in-process front

class ScriptedHost:
    """A peer: lists `models`; POSTs for a model in `answers` get (status, body), else a normal chat reply."""

    def __init__(self, models, answers=None):
        rows = [{"name": m, "size": 500_000_000, "digest": "sha256:x"} for m in models]
        self.posts = []
        outer = self
        answers = answers or {}

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _send(self, code, b, ctype="application/json"):
                b = b if isinstance(b, bytes) else json.dumps(b).encode()
                self.send_response(code)
                self.send_header("content-type", ctype)
                self.send_header("content-length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

            def do_GET(self):
                if self.path.startswith("/gpu/status"):
                    return self._send(200, {"gpus": [{"index": 0, "name": "RTX 3090", "utilization_pct": 1.0,
                                                      "memory_used_mb": 500.0, "memory_total_mb": 24576.0,
                                                      "temperature_c": 45.0}], "models": rows, "num_parallel": 2})
                if self.path.startswith("/api/ps"):
                    return self._send(200, {"models": []})
                return self._send(200, {"models": rows})

            def do_POST(self):
                n = int(self.headers.get("content-length") or 0)
                body = json.loads(self.rfile.read(n) or b"{}")
                if self.path.startswith("/api/show"):
                    return self._send(200, {"model_info": {}})
                outer.posts.append((self.path, body))
                base = CE._base(body.get("model") or "")
                for name, (code, doc) in answers.items():
                    if base in (name, f"{name}:latest") or CE._base(name) == base:
                        return self._send(code, doc)
                return self._send(200, json.dumps({"model": body.get("model"), "message": {"role": "assistant", "content": "ok"},
                                                   "done": True}).encode() + b"\n", "application/x-ndjson")

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


def _run(monkeypatch, tmp_path, host, calls, env=None, local_tags=("local-only:1b",)):
    """calls: [(method, path, json)] in order; returns [(status, headers, body)] and the events db."""
    monkeypatch.setitem(ollama_front._TAGS_CACHE, "models", [{"name": n} for n in local_tags])
    monkeypatch.setitem(ollama_front._TAGS_CACHE, "ts", 1e18)  # never refreshed from the (absent) local daemon
    app, state, db = F.build(monkeypatch, tmp_path, [{"name": "sonic", "url": host.url, "slots": 2}],
                             env={"FLEET_KEEPALIVE_INTERACTIVE": "0", **(env or {})})

    async def go():
        await F.start(app, state, wait_for=("sonic",))
        try:
            out = []
            async with F.client(app) as c:
                for method, path, body in calls:
                    r = await c.request(method, path, json=body, headers=ZED)
                    out.append((r.status_code, r.headers, r.content))
            return out
        finally:
            await F.stop(state)
    try:
        return asyncio.run(go()), db
    finally:
        host.close()


def test_unknown_model_is_404_not_busy(monkeypatch, tmp_path):
    host = ScriptedHost(["qwen3:4b"])
    (oai, native), db = _run(monkeypatch, tmp_path, host, [
        ("POST", "/v1/chat/completions", {"model": "no-such-model:7b", "messages": MSG, "stream": True}),
        ("POST", "/api/chat", {"model": "no-such-model:7b", "messages": MSG}),
    ])
    assert oai[0] == 404, oai
    err = json.loads(oai[2])["error"]
    assert "no-such-model:7b" in err["message"] and "/v1/models" in err["message"] and err["type"] == "invalid_request_error"
    assert native[0] == 404 and "not found" in json.loads(native[2])["error"]
    assert not host.posts
    assert any(r[3] == 404 and "model not found" in (r[4] or "") for r in F.events(db, "routing"))


def test_alias_is_served_by_the_real_model(monkeypatch, tmp_path):
    host = ScriptedHost(["nomic-embed-text:latest", "qwen3:4b"])
    (r,), db = _run(monkeypatch, tmp_path, host, [
        ("POST", "/api/chat", {"model": "text-embedding-nomic-embed-text-v1.5", "messages": MSG, "stream": False}),
    ])
    assert r[0] == 200, r
    assert host.posts and CE._base(host.posts[-1][1]["model"]).startswith("nomic-embed-text")
    assert any("model alias text-embedding-nomic-embed-text-v1.5 -> nomic-embed-text" in (e[4] or "")
               for e in F.events(db, "routing"))


def test_cloud_model_on_unsigned_host_names_the_host(monkeypatch, tmp_path):
    host = ScriptedHost(["kimi-k3:cloud", "qwen3:4b"], answers={"kimi-k3:cloud": (401, {"error": "unauthorized"})})
    (r, models), db = _run(monkeypatch, tmp_path, host, [
        ("POST", "/v1/chat/completions", {"model": "kimi-k3:cloud", "messages": MSG, "stream": False}),
        ("GET", "/v1/models", None),
    ])
    assert r[0] == 502, r                                       # not 401: the editor's own key is fine
    msg = json.loads(r[2])["error"]["message"]
    assert "sonic" in msg and "ollama signin" in msg and "kimi-k3:cloud" in msg
    ids = {m["id"] for m in json.loads(models[2])["data"]}
    assert "qwen3:4b" in ids and "kimi-k3:cloud" not in ids    # no longer advertised there
    rows = [e for e in F.events(db, "request") if e[3] == 502]
    assert rows and "upstream 401: unauthorized" in rows[-1][4]


def test_upstream_4xx_reason_is_logged_and_passed_on(monkeypatch, tmp_path):
    why = "registry.ollama.ai/library/qwen3:4b does not support tools"
    host = ScriptedHost(["qwen3:4b"], answers={"qwen3:4b": (400, {"error": why})})
    (r,), db = _run(monkeypatch, tmp_path, host, [
        ("POST", "/api/chat", {"model": "qwen3:4b", "messages": MSG, "stream": False,
                               "tools": [{"type": "function", "function": {"name": "f", "parameters": {}}}]}),
    ])
    assert r[0] == 400 and why in r[2].decode()
    assert any(e[3] == 400 and e[4] == f"upstream 400: {why}" for e in F.events(db, "request"))


# ------------------------------------------------------------------ early first byte for editor streams

def test_interactive_first_wait_knob(monkeypatch):
    import cf_keepalive
    monkeypatch.delenv("FLEET_INTERACTIVE_FIRST_BYTE_S", raising=False)
    assert cf_keepalive.interactive_first_wait() == 5.0
    monkeypatch.setenv("FLEET_INTERACTIVE_FIRST_BYTE_S", "0.5")
    assert cf_keepalive.interactive_first_wait() == 0.5
    monkeypatch.setenv("FLEET_INTERACTIVE_FIRST_BYTE_S", "junk")
    assert cf_keepalive.interactive_first_wait() == 5.0


def test_zed_stream_gets_first_byte_early_while_the_host_is_slow(monkeypatch, tmp_path):
    """Keepalive interval 20 s (live default), editor first byte 0.3 s: an editor's stream is committed
    after 0.3 s of silence; its non-streaming call and automation keep the 20 s interval.
    (httpx's ASGITransport buffers whole responses, so the wait handed to cf_keepalive.run is checked.)"""
    import cf_keepalive
    from tests.test_cf_keepalive import M, SlowHost
    seen = []
    real_run = cf_keepalive.run

    async def spy(make, k, **kw):
        seen.append((k.fmt, kw.get("first_wait")))
        return await real_run(make, k, **kw)
    monkeypatch.setattr(cf_keepalive, "run", spy)
    host = SlowHost(delay=0.6)
    app, state, db = F.build(monkeypatch, tmp_path, [{"name": "sonic", "url": host.url, "slots": 1}],
                             env={"FLEET_CF_KEEPALIVE_S": "20", "FLEET_INTERACTIVE_FIRST_BYTE_S": "0.3"})

    async def go():
        await F.start(app, state, wait_for=("sonic",))
        try:
            async with F.client(app) as c:
                out = []
                for body in ({"model": M, "messages": MSG, "stream": True}, {"model": M, "messages": MSG, "stream": False}):
                    r = await c.post("/v1/chat/completions", headers=ZED, json=body)
                    out.append((r.status_code, r.content))
                r = await c.post("/v1/chat/completions", headers={"user-agent": "hermes-agent/1.0"},
                                 json={"model": M, "messages": MSG, "stream": True})
                out.append((r.status_code, r.content))
                return out
        finally:
            await F.stop(state)
    try:
        (stream, nonstream, hermes) = asyncio.run(go())
    finally:
        host.close()
    assert stream[0] == 200 and stream[1].startswith(b": keepalive\n\n"), stream[1][:200]   # committed at 0.3 s
    assert nonstream[0] == 200 and hermes[0] == 200
    assert seen == [("sse", 0.3), ("json", None)]   # Hermes never takes the keepalive path


def test_qwen_latest_tags_map_to_the_sized_models_the_fleet_carries():
    names = ["qwen3-coder:30b", "qwen3.8:27b", "qwen3:4b"]
    for alias, target in (("qwen3-coder:latest", "qwen3-coder:30b"), ("qwen3-coder", "qwen3-coder:30b"),
                          ("qwen3.8", "qwen3.8:27b"), ("qwen3.8:latest", "qwen3.8:27b"),
                          ("Qwen3.8:Latest", "qwen3.8:27b")):
        assert CE.resolve_alias(alias, names) == target, alias
    assert CE.resolve_alias("qwen3-coder:30b", names) is None          # the exact tag is never re-mapped
    assert CE.resolve_alias("qwen3.8", ["qwen3:4b"]) is None            # target not in the fleet: still unknown
    assert CE.resolve_alias("qwen3.8", ["qwen3.8", "qwen3.8:27b"]) is None   # a real bare name wins
