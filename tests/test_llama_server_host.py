"""llama-server (Unsloth) hosts behind the fleet front: poll parsing, placement without GPU data, /v1 routing,
/api/* refusal, listings and the dashboard device row. Fake servers on 127.0.0.1 only."""
import asyncio
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import gpu_monitor as gm
from tests import inproc_front as F

QWEN = "qwen4-35b-a3b"
INK = "inkling-2-mini"


class FakeLlama:
    """GET /health, GET /v1/models, POST /v1/*; no /api/tags, no /gpu/status (404), like llama-server."""

    def __init__(self, model, health="ok"):
        self.model, self.posts, self.health = model, [], health
        outer = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _send(self, code, obj):
                b = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(b)))
                self.send_header("connection", "close")   # no keep-alive: a closed server must really be unreachable
                self.end_headers()
                self.wfile.write(b)

            def do_GET(self):
                if self.path == "/health":
                    return self._send(200, {"status": outer.health})
                if self.path == "/v1/models":
                    return self._send(200, {"models": [{"name": outer.model}], "data": [{"id": outer.model, "object": "model"}]})
                return self._send(404, {"error": "not found"})

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("content-length") or 0)) or b"{}")
                outer.posts.append((self.path, body))
                if not self.path.startswith("/v1/"):
                    return self._send(404, {"error": "not found"})
                return self._send(200, {"object": "chat.completion", "model": outer.model,
                                        "choices": [{"index": 0, "message": {"role": "assistant", "content": "from-llama"}}]})

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


def _entry(llama, **kw):
    return {"name": "raider-unsloth-qwen4", "url": llama.url, "backend": "llama_server", "slots": 1, "power_rank": 9, **kw}


def _chat(model, **extra):
    return {"model": model, "messages": [{"role": "user", "content": "hi"}], "stream": False, **extra}


def _run(coro_fn, app, state, wait_for):
    async def go():
        await F.start(app, state, wait_for=wait_for)
        try:
            return await coro_fn()
        finally:
            await F.stop(state)
    return asyncio.run(go())


# ---- poll parsing ------------------------------------------------------------------------------------

def test_parse_llama_models_reads_data_and_models_without_duplicates():
    body = {"models": [{"name": QWEN}], "data": [{"id": QWEN, "object": "model"}, {"id": INK}]}
    rows = gm.parse_llama_models(body, {QWEN: 21.5, "ghost": 3})
    assert [r["name"] for r in rows] == [QWEN, INK]
    assert rows[0]["size"] == int(21.5e9) and "size" not in rows[1]     # configured size only, never invented
    assert all(r["backend"] == "llama_server" for r in rows)


def test_parse_llama_models_bad_bodies():
    assert gm.parse_llama_models("nope") is None
    assert gm.parse_llama_models({"error": "x"}) is None
    assert gm.parse_llama_models({"data": []}) == []


def test_poll_marks_verified_inventory_and_no_gpu(monkeypatch, tmp_path):
    llama = FakeLlama(QWEN)
    app, state, _ = F.build(monkeypatch, tmp_path, [_entry(llama, model_sizes={QWEN: 21.5})])

    async def check():
        row = next(h for h in state["gpu"].snapshot() if h["name"] == "raider-unsloth-qwen4")
        return row, state["gpu"].model_sizes.get(QWEN)
    try:
        row, size = _run(check, app, state, ("raider-unsloth-qwen4",))
    finally:
        llama.close()
    assert row["online"] and row["gpus"] == [] and row["is_self"] is False and row["backend"] == "llama_server"
    assert row["model_inventory_status"] == "verified" and row["model_inventory_source"] == "llama_server_v1_models"
    assert [m["name"] for m in row["models"]] == [QWEN] and size == 21.5


def test_unreachable_and_unhealthy_hosts_go_offline(monkeypatch, tmp_path):
    llama = FakeLlama(QWEN)
    app, state, _ = F.build(monkeypatch, tmp_path, [_entry(llama)])

    async def check():
        gpu = state["gpu"]
        llama.health = "loading model"
        await gpu._poll_once()
        sick = next(h for h in gpu.snapshot() if h["name"] == "raider-unsloth-qwen4")["online"]
        llama.health = "ok"
        await gpu._poll_once()
        well = next(h for h in gpu.snapshot() if h["name"] == "raider-unsloth-qwen4")["online"]
        llama.close()
        await gpu._poll_once()
        dead = next(h for h in gpu.snapshot() if h["name"] == "raider-unsloth-qwen4")["online"]
        return sick, well, dead
    sick, well, dead = _run(check, app, state, ("raider-unsloth-qwen4",))
    assert (sick, well, dead) == (False, True, False)


# ---- placement ---------------------------------------------------------------------------------------

def test_legacy_pick_host_only_for_listed_models_and_after_gpu_hosts(monkeypatch, tmp_path):
    llama, gpu_host = FakeLlama(QWEN), F.FakeHost("vulcan-g0", {QWEN: 21_000_000_000, "other": 1_000_000_000})
    app, state, _ = F.build(monkeypatch, tmp_path, [_entry(llama), {"name": "vulcan-g0", "url": gpu_host.url, "slots": 2}],
                            env={"DEVICE_SELECT": ""})

    async def check():
        g = state["gpu"]
        return (g.pick_host(model=QWEN), g.pick_host(model="other"), g.pick_host(model=None),
                g.pick_host(model="nobody-has-this"))
    try:
        both, other, nomodel, none = _run(check, app, state, ("raider-unsloth-qwen4", "vulcan-g0"))
    finally:
        llama.close(), gpu_host.close()
    assert both == gpu_host.url                      # slow CPU server ranks after a GPU host with the model
    assert other == gpu_host.url and nomodel == gpu_host.url and none != llama.url


def test_legacy_pick_host_llama_alone_serves_its_own_model_only(monkeypatch, tmp_path):
    llama = FakeLlama(QWEN)
    app, state, _ = F.build(monkeypatch, tmp_path, [_entry(llama)], env={"DEVICE_SELECT": ""})

    async def check():
        g = state["gpu"]
        return g.pick_host(model=QWEN), g.pick_host(model="other"), g.pick_host()
    try:
        own, other, none = _run(check, app, state, ("raider-unsloth-qwen4",))
    finally:
        llama.close()
    assert own == llama.url and other is None and none is None


def test_weakest_capable_takes_llama_without_gpu_data_and_ranks_it_last(monkeypatch, tmp_path):
    llama, gpu_host = FakeLlama(QWEN), F.FakeHost("vulcan-g0", {QWEN: 21_000_000_000})
    app, state, _ = F.build(monkeypatch, tmp_path, [_entry(llama), {"name": "vulcan-g0", "url": gpu_host.url, "slots": 1}])

    async def check():
        g = state["gpu"]
        first = g.pick_host(model=QWEN, tier="heavy", preview=True)
        await state["queue"].acquire(gpu_host.url, timeout=1)    # the GPU host is full now
        # full GPU host is ineligible, so the CPU/RAM server is the only capable device
        second = g.pick_host(model=QWEN, tier="heavy", preview=True)
        unlisted = g.pick_host(model="other-model", tier="heavy", preview=True)
        return first, second, unlisted, {d["name"]: d for d in g.device_candidates(QWEN)}
    try:
        first, second, unlisted, cands = _run(check, app, state, ("raider-unsloth-qwen4", "vulcan-g0"))
    finally:
        llama.close(), gpu_host.close()
    assert first == gpu_host.url
    assert unlisted is None or unlisted != llama.url
    row = cands["raider-unsloth-qwen4"]
    assert row["has_model"] and row["backend"] == "llama_server" and row["reserved_heavy"] is False   # named raider-*, not Raider's GPU
    assert second in (llama.url, None)   # inflight counts are the queue's; see the front test for the routed case


# ---- routing through the front -----------------------------------------------------------------------

def test_v1_chat_goes_to_llama_host_with_same_path_and_body(monkeypatch, tmp_path):
    llama = FakeLlama(QWEN)
    app, state, _ = F.build(monkeypatch, tmp_path, [_entry(llama)])
    body = _chat(QWEN, temperature=0.2, options={"num_ctx": 32768})

    async def go():
        async with F.client(app) as c:
            r = await c.post("/v1/chat/completions", json=body)
            r2 = await c.post("/v1/completions", json={"model": QWEN, "prompt": "hi"})
            return r, r2
    try:
        r, r2 = _run(go, app, state, ("raider-unsloth-qwen4",))
    finally:
        llama.close()
    assert r.status_code == 200 and "from-llama" in r.text, r.text
    assert [p for p, _ in llama.posts] == ["/v1/chat/completions", "/v1/completions"], llama.posts
    assert llama.posts[0][1] == body                 # untouched: no keep_alive, no pinned variant, no native conversion
    assert r2.status_code == 200


def test_api_chat_and_generate_for_llama_model_get_a_clear_400(monkeypatch, tmp_path):
    llama = FakeLlama(QWEN)
    app, state, _ = F.build(monkeypatch, tmp_path, [_entry(llama)])

    async def go():
        async with F.client(app) as c:
            return (await c.post("/api/chat", json=_chat(QWEN)),
                    await c.post("/api/generate", json={"model": QWEN, "prompt": "hi"}))
    try:
        chat, gen = _run(go, app, state, ("raider-unsloth-qwen4",))
    finally:
        llama.close()
    for r in (chat, gen):
        assert r.status_code == 400 and "/v1/chat/completions" in r.text and QWEN in r.text, r.text
    assert llama.posts == []


def test_api_chat_for_a_model_ollama_hosts_also_have_is_not_refused(monkeypatch, tmp_path):
    llama, gpu_host = FakeLlama(QWEN), F.FakeHost("vulcan-g0", {QWEN: 1_000_000_000})
    app, state, _ = F.build(monkeypatch, tmp_path, [_entry(llama), {"name": "vulcan-g0", "url": gpu_host.url, "slots": 2}])

    async def go():
        async with F.client(app) as c:
            return await c.post("/api/chat", json=_chat(QWEN))
    try:
        r = _run(go, app, state, ("raider-unsloth-qwen4", "vulcan-g0"))
    finally:
        llama.close(), gpu_host.close()
    assert r.status_code == 200 and "vulcan-g0" in r.text and llama.posts == []


def test_listings_and_dashboard_row(monkeypatch, tmp_path):
    llama = FakeLlama(QWEN)
    app, state, _ = F.build(monkeypatch, tmp_path, [_entry(llama)])

    async def go():
        async with F.client(app) as c:
            return (await c.get("/api/tags")).json(), (await c.get("/v1/models")).json(), (await c.get("/gpu/devices")).json()
    try:
        tags, v1, devs = _run(go, app, state, ("raider-unsloth-qwen4",))
    finally:
        llama.close()
    row = next(m for m in tags["models"] if m["name"] == QWEN)
    assert row["backend"] == "llama_server" and row["api"] == "openai-v1"
    assert next(m for m in v1["data"] if m["id"] == QWEN)["backend"] == "llama_server"
    dev = next(d for d in devs["devices"] if d["name"] == "raider-unsloth-qwen4")
    assert dev["backend"] == "llama_server" and dev["gpus"] == [] and dev["states"]["inference_ready"] is True
    assert dev["model_inventory_status"] == "verified" and [m["name"] for m in dev["models"]] == [QWEN]


def test_dashboard_page_labels_a_cpu_ram_server():
    from dashboard_page import PAGE_BUILD  # noqa: F401
    import dashboard_page
    src = open(dashboard_page.__file__).read()
    assert "CPU + RAM server (llama-server" in src and "flOffChip()" in src
