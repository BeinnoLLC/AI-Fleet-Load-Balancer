"""/v1 requests served natively by a site controller keep tools, tool calls, tool results and images.

2026-12-15 production: Hermes (OpenAI /v1/chat/completions) got no tool calls from cafe PCs and
gemma3:4b answered "Blue" for a red picture, while native /api/chat on the same PCs worked. The
front converts /v1 to native /api/chat for a site controller (served at the per-PC window), and
that converter dropped `tools`, flattened image parts to their text and mislabeled tool results.
These tests cover the conversion both ways (streaming and not), the hub front against a fake
site, and the real site controller + PC agent relay to a fake Ollama.
"""
import asyncio
import json
import os
import shutil
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import ollama_front as of
from tests import inproc_front as F
from tests.test_site_num_ctx import pc

RED = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4z8AAAAMBAQDJ/pLvAAAAAElFTkSuQmCC"
TOOLS = [{"type": "function", "function": {"name": "get_weather", "description": "Weather for a city",
                                           "parameters": {"type": "object", "properties": {"city": {"type": "string"}},
                                                          "required": ["city"]}}},
         {"type": "function", "function": {"name": "get_time", "parameters": {"type": "object", "properties": {}}}}]


def oai_tool_request(**kw):
    return {"model": "qwen2.5:7b", "messages": [{"role": "user", "content": "Weather in Paris?"}], "tools": TOOLS, **kw}


def oai_image_request(**kw):
    return {"model": "gemma3:4b", "messages": [{"role": "user", "content": [
        {"type": "text", "text": "Which colour?"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64," + RED}}]}], **kw}


def native_answer(body) -> bytes:
    """What Ollama's /api/chat answers: a tool call when tools came, "Red" when an image came."""
    stream = body.get("stream", True)
    if body.get("tools"):
        calls = [{"function": {"name": "get_weather", "arguments": {"city": "Paris"}}}]
        if stream:   # Ollama streams one call per chunk when a model emits two
            calls2 = [{"function": {"name": "get_time", "arguments": {}}}]
            frames = [{"message": {"role": "assistant", "content": "", "tool_calls": calls}, "done": False},
                      {"message": {"role": "assistant", "content": "", "tool_calls": calls2}, "done": False},
                      {"message": {"role": "assistant", "content": ""}, "done": True, "done_reason": "stop",
                       "prompt_eval_count": 150, "eval_count": 20}]
            return b"".join(json.dumps(f).encode() + b"\n" for f in frames)
        return json.dumps({"message": {"role": "assistant", "content": "", "tool_calls": calls}, "done": True,
                           "done_reason": "stop", "prompt_eval_count": 150, "eval_count": 20}).encode()
    msgs = body.get("messages") or []
    word = "Red" if any(m.get("images") == [RED] for m in msgs) else "Blue"
    if stream:
        return b"".join(json.dumps(f).encode() + b"\n" for f in (
            {"message": {"role": "assistant", "content": word}, "done": False},
            {"message": {"role": "assistant", "content": ""}, "done": True, "done_reason": "stop",
             "prompt_eval_count": 270, "eval_count": 2}))
    return json.dumps({"message": {"role": "assistant", "content": word}, "done": True, "done_reason": "stop",
                       "prompt_eval_count": 270, "eval_count": 2}).encode()


def sse_frames(raw: bytes) -> list:
    out = []
    for line in raw.split(b"\n"):
        line = line.strip()
        if line.startswith(b"data: ") and line != b"data: [DONE]":
            out.append(json.loads(line[6:]))
    return out


def relabel(raw: bytes, model: str, stream: bool) -> bytes:
    feed = of._v1_native_relabeler(model, stream)
    out = feed(raw)
    out += feed(b"", flush=True)
    return b"".join(out)


# ---------------------------------------------------------------- request: OpenAI -> native
def test_tools_are_forwarded():
    n = of._openai_to_native_chat(oai_tool_request(), 8192)
    assert n["tools"] == TOOLS and n["options"]["num_ctx"] == 8192


def test_tool_choice_none_drops_tools_and_a_named_function_keeps_only_it():
    assert "tools" not in of._openai_to_native_chat(oai_tool_request(tool_choice="none"), 4096)
    n = of._openai_to_native_chat(oai_tool_request(tool_choice={"type": "function", "function": {"name": "get_time"}}), 4096)
    assert [t["function"]["name"] for t in n["tools"]] == ["get_time"]
    assert len(of._openai_to_native_chat(oai_tool_request(tool_choice="required"), 4096)["tools"]) == 2


def test_image_data_url_becomes_native_images():
    n = of._openai_to_native_chat(oai_image_request(), 4096)
    m = n["messages"][0]
    assert m["images"] == [RED] and m["content"] == "Which colour?"


def test_remote_image_url_keeps_the_openai_passthrough():
    body = {"model": "gemma3:4b", "messages": [{"role": "user", "content": [
        {"type": "image_url", "image_url": {"url": "https://example.invalid/a.png"}}]}]}
    assert of._openai_to_native_chat(body, 4096) is None


def test_tool_round_trip_history():
    body = {"model": "qwen2.5:7b", "tools": TOOLS, "messages": [
        {"role": "user", "content": "Weather in Paris?"},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "call_1", "type": "function", "function": {"name": "get_weather", "arguments": "{\"city\": \"Paris\"}"}}]},
        {"role": "tool", "tool_call_id": "call_1", "content": "18 C, sunny"}]}
    n = of._openai_to_native_chat(body, 4096)
    a, t = n["messages"][1], n["messages"][2]
    assert a["content"] == "" and a["tool_calls"][0]["function"] == {"index": 0, "name": "get_weather", "arguments": {"city": "Paris"}}
    assert t == {"role": "tool", "content": "18 C, sunny", "tool_name": "get_weather", "tool_call_id": "call_1"}


def test_response_format_json_schema_and_max_completion_tokens():
    schema = {"type": "object", "properties": {"a": {"type": "string"}}}
    n = of._openai_to_native_chat({"model": "m", "messages": [{"role": "user", "content": "x"}], "max_completion_tokens": 7,
                                   "response_format": {"type": "json_schema", "json_schema": {"name": "s", "schema": schema}}}, 4096)
    assert n["format"] == schema and n["options"]["num_predict"] == 7


# ---------------------------------------------------------------- reply: native -> OpenAI
def test_non_streaming_tool_call_reply():
    d = json.loads(relabel(native_answer({"tools": TOOLS, "stream": False}), "qwen2.5:7b", False))
    ch = d["choices"][0]
    assert ch["finish_reason"] == "tool_calls" and ch["message"]["content"] is None
    tc = ch["message"]["tool_calls"][0]
    assert tc["type"] == "function" and tc["id"].startswith("call_")
    assert tc["function"]["name"] == "get_weather" and json.loads(tc["function"]["arguments"]) == {"city": "Paris"}


def test_streaming_tool_call_deltas_have_role_ids_and_distinct_indexes():
    frames = sse_frames(relabel(native_answer({"tools": TOOLS, "stream": True}), "qwen2.5:7b", True))
    deltas = [f["choices"][0]["delta"] for f in frames]
    assert deltas[0]["role"] == "assistant"
    calls = [tc for d in deltas for tc in d.get("tool_calls", [])]
    assert [c["index"] for c in calls] == [0, 1]                       # never two calls on index 0
    assert [c["function"]["name"] for c in calls] == ["get_weather", "get_time"]
    assert all(c["id"].startswith("call_") and isinstance(c["function"]["arguments"], str) for c in calls)
    assert len({c["id"] for c in calls}) == 2
    assert frames[-1]["choices"][0]["finish_reason"] == "tool_calls"
    assert frames[-1]["usage"]["prompt_tokens"] == 150


def test_native_tool_call_id_is_kept():
    raw = json.dumps({"message": {"role": "assistant", "content": "", "tool_calls": [
        {"id": "call_abc", "function": {"name": "f", "arguments": {}}}]}, "done": True}).encode()
    d = json.loads(relabel(raw, "m", False))
    assert d["choices"][0]["message"]["tool_calls"][0]["id"] == "call_abc"


# ---------------------------------------------------------------- hub front -> fake site controller
SIZES = {"qwen2.5:7b": int(4.7e9), "gemma3:4b": int(3.3e9)}


def _front_against_site(monkeypatch, tmp_path, requests):
    site = F.FakeHost("medianet-vm", SIZES, reply=lambda path, body: native_answer(body))
    vulcan = F.FakeHost("vulcan-g1", {})   # a home host without these models: the site must serve them
    hosts = [{"name": "medianet-vm", "url": site.url, "mode": "push", "token": "test-only"},
             {"name": "vulcan-g1", "url": vulcan.url, "slots": 2}]
    app, state, _db = F.build(monkeypatch, tmp_path, hosts)
    members = [pc(i, 8192, 7.0, models=tuple(SIZES)) for i in (1, 2)]

    async def go():
        await F.start(app, state, wait_for=("vulcan-g1",))
        try:
            F.feed_site(state, "medianet-vm", members, SIZES)
            out = []
            async with F.client(app) as c:
                for body in requests:
                    out.append(await c.post("/v1/chat/completions", json=body))
            return out
        finally:
            await F.stop(state)

    try:
        return asyncio.run(go()), site
    finally:
        site.close()
        vulcan.close()


def test_front_v1_to_site_keeps_tools_and_images(monkeypatch, tmp_path):
    reqs = [oai_tool_request(stream=False), oai_tool_request(stream=True),
            oai_image_request(stream=False), oai_image_request(stream=True)]
    (r_tool, r_tool_s, r_img, r_img_s), site = _front_against_site(monkeypatch, tmp_path, reqs)
    sent = [b for p, b in site.posts if p == "/api/chat"]
    assert len(sent) == 4, site.posts
    assert all(b["tools"] == TOOLS for b in sent[:2])
    assert all(b["messages"][0]["images"] == [RED] for b in sent[2:])
    j = r_tool.json()
    assert j["choices"][0]["finish_reason"] == "tool_calls", j
    assert json.loads(j["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"]) == {"city": "Paris"}
    frames = sse_frames(r_tool_s.content)
    calls = [tc for f in frames for tc in f["choices"][0]["delta"].get("tool_calls", [])]
    assert [c["function"]["name"] for c in calls] == ["get_weather", "get_time"] and frames[-1]["choices"][0]["finish_reason"] == "tool_calls"
    assert r_img.json()["choices"][0]["message"]["content"] == "Red"
    assert "".join(f["choices"][0]["delta"].get("content") or "" for f in sse_frames(r_img_s.content)) == "Red"


# ---------------------------------------------------------------- real site controller + PC agent relay
class SiteRelay(unittest.TestCase):
    """The converted body crosses fleet_site -> fleet_nodeagent -> Ollama unchanged (tools, images)."""

    def test_site_and_pc_agent_relay_tools_and_images(self):
        import fleet_models as fm
        import fleet_nodeagent as na
        import fleet_platform as fp
        import fleet_site as fsite
        import fleet_siteapi as api
        from tests.test_fleet_site import GPU8, fake_model, port

        d = tempfile.mkdtemp(prefix="site-v1-")
        old = (fp.DATA_DIR, fp.CONF_FILE)
        fp.DATA_DIR = os.path.join(d, "data"); fp.CONF_FILE = os.path.join(d, "etc", "site.env")
        os.makedirs(fp.DATA_DIR); os.makedirs(os.path.dirname(fp.CONF_FILE))
        log = []

        class Oll(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _send(self, b, ctype="application/json"):
                self.send_response(200); self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)

            def do_GET(self):
                if self.path == "/api/tags":
                    return self._send(json.dumps({"models": [{"name": m["name"], "size": m["size"]} for m in fm.local_models(store)]}).encode())
                return self._send(b'{"models": []}')

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                log.append((self.path, body))
                if self.path == "/api/chat":
                    return self._send(native_answer(body), "application/x-ndjson")
                return self._send(b"{}")

        work = os.path.join(d, "pc")
        store = os.path.join(work, "models")
        os.makedirs(work)
        import socket
        real_hostname = socket.gethostname
        socket.gethostname = lambda: "pc-v1"     # enrollment names the PC by its hostname
        oll = ThreadingHTTPServer(("127.0.0.1", 0), Oll)
        threading.Thread(target=oll.serve_forever, daemon=True).start()
        lan = None
        try:
            site = fsite.Site(os.path.join(d, "site"))
            site.profiles = lambda: [{"min_vram_gb": 0, "models": ["qwen2.5:3b"], "ctx": 8192}]
            fake_model(site.store, "qwen2.5:3b", 100_000)
            lp = port()
            lan = fsite.serve_lan(site, lp, "127.0.0.1")
            cfg = {"FLEET_SITE_URL": f"http://127.0.0.1:{lp}", "FLEET_NODE_DIR": work, "OLLAMA_MODELS": store,
                   "OLLAMA_URL": f"http://127.0.0.1:{oll.server_address[1]}", "FLEET_SERVE_PORT": str(port()),
                   "FLEET_ALLOW_FROM": "127.0.0.1", "FLEET_FAKE_GPUS": GPU8, "FLEET_SYNC_S": "0.3", "FLEET_COPY_KBPS": "0"}
            a = na.Agent(cfg)
            a.name_override = "pc-v1"
            a.ystate.sampler = lambda: []
            a.ystate.session_fn = lambda: False
            a.work = work
            threading.Thread(target=a.run, daemon=True).start()

            def wait(fn, timeout=20):
                end = time.time() + timeout
                while time.time() < end:
                    v = fn()
                    if v:
                        return v
                    time.sleep(0.1)
                self.fail("timeout")

            wait(lambda: "pc-v1" in site.fst._read()["nodes"])

            class NoCreds:
                def get(self):
                    return None
            api.Api(site, NoCreds(), ("127.0.0.1", "127.0.0.1")).install("pc-v1")
            wait(lambda: fm.have(a.store, "qwen2.5:3b"))
            site.meta["settings"]["settle_s"] = 0
            site.update_gizmo([{"name": "pc-v1", "ip": "127.0.0.1", "locked": True, "session": False, "session_user": None,
                                "known": True, "off": False, "out_of_order": False, "state": None, "fields": {}, "raw_status": {}}])
            wait(lambda: site.pick("qwen2.5:3b"))

            for stream in (False, True):
                native = of._openai_to_native_chat(oai_tool_request(model="qwen2.5:3b", stream=stream), 8192)
                st, _h, it = site.handle("POST", "/api/chat", {"content-type": "application/json"}, json.dumps(native).encode())
                raw = b"".join(it)
                self.assertEqual(st, 200, raw)
                self.assertEqual([b for p, b in log if p == "/api/chat"][-1]["tools"], TOOLS)
                out = relabel(raw, "qwen2.5:3b", stream)
                if stream:
                    calls = [tc for f in sse_frames(out) for tc in f["choices"][0]["delta"].get("tool_calls", [])]
                    self.assertEqual([c["function"]["name"] for c in calls], ["get_weather", "get_time"])
                else:
                    self.assertEqual(json.loads(out)["choices"][0]["finish_reason"], "tool_calls")

            native = of._openai_to_native_chat(oai_image_request(model="qwen2.5:3b", stream=False), 8192)
            st, _h, it = site.handle("POST", "/api/chat", {"content-type": "application/json"}, json.dumps(native).encode())
            raw = b"".join(it)
            self.assertEqual([b for p, b in log if p == "/api/chat"][-1]["messages"][0]["images"], [RED])
            self.assertEqual(json.loads(relabel(raw, "qwen2.5:3b", False))["choices"][0]["message"]["content"], "Red")
        finally:
            socket.gethostname = real_hostname
            if lan is not None:
                lan.shutdown()
            oll.shutdown()
            fp.DATA_DIR, fp.CONF_FILE = old
            shutil.rmtree(d, ignore_errors=True)
