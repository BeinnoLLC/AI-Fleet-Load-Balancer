"""Interactive editor/IDE clients (Zed): longer queue wait, priority, keepalives, one-line 503s.

Seen 2026-12-14: Zed (User-Agent "Zed/1.3x") got 54 of 72 glm-4.7-flash requests shed with
"no capable host had a free slot for 20s (queue wait limit)" while Hermes kept sonic and
vulcan-g1 busy, and the "reserved for its user's GPU use" 503 was a JSON dump Zed printed whole.
"""
import asyncio
import json

import fleet_lb
import ollama_front
from tests import inproc_front as F
from tests.test_cf_keepalive import M, SlowHost

ZED = {"user-agent": "Zed/1.32.0+stable.402.53049128656d3c46bf"}
HERMES = {"user-agent": "hermes-agent/1.0 (openai-python)"}
MSG = [{"role": "user", "content": "hi"}]


class Req:
    def __init__(self, path, headers):
        self.headers = headers
        self.url = type("U", (), {"path": path})()


def test_interactive_detection(monkeypatch):
    monkeypatch.delenv("FLEET_INTERACTIVE_UA", raising=False)
    assert fleet_lb.is_interactive(ZED)
    assert fleet_lb.is_interactive({"user-agent": "Cursor/0.50 (vscode)"})
    assert not fleet_lb.is_interactive(HERMES)
    assert not fleet_lb.is_interactive({"user-agent": "Zed/1.32", "x-hermes-route": "brain"})
    assert not fleet_lb.is_interactive({"user-agent": "python-httpx/0.28"})
    assert not fleet_lb.is_interactive({})
    monkeypatch.setenv("FLEET_INTERACTIVE_UA", "myeditor/, other")
    assert fleet_lb.is_interactive({"user-agent": "MyEditor/2"}) and not fleet_lb.is_interactive(ZED)
    monkeypatch.setenv("FLEET_INTERACTIVE_UA", "off")
    assert not fleet_lb.is_interactive(ZED)


def test_priority(monkeypatch):
    monkeypatch.delenv("FLEET_INTERACTIVE_UA", raising=False)
    assert fleet_lb.classify_priority(ZED) == 0
    assert fleet_lb.classify_priority(HERMES) == 1
    assert fleet_lb.classify_priority({**HERMES, "x-fleet-priority": "background"}) == 2
    assert fleet_lb.classify_priority({**ZED, "x-fleet-priority": "cron"}) == 2  # an explicit marker always wins


def test_queue_wait(monkeypatch):
    monkeypatch.setenv("JEV_QUEUE_MAX_WAIT", "90")
    monkeypatch.setenv("JEV_V1_MAX_WAIT", "20")
    monkeypatch.delenv("FLEET_INTERACTIVE_MAX_WAIT", raising=False)
    w = ollama_front._proxy_queue_wait
    assert w(Req("/v1/chat/completions", ZED)) == 180
    assert w(Req("/api/chat", ZED)) == 180
    assert w(Req("/v1/chat/completions", HERMES)) == 20       # Hermes keeps its fast shed
    assert w(Req("/api/chat", HERMES)) == 90
    assert w(Req("/v1/chat/completions", {**ZED, "X-Client-Max-Wait": "30"})) == 30
    monkeypatch.setenv("FLEET_INTERACTIVE_MAX_WAIT", "300")
    assert w(Req("/v1/chat/completions", ZED)) == 300


def test_interactive_waiter_is_granted_before_background():
    async def go():
        busy = {"u": 1}
        q = fleet_lb.AdmissionQueue(lambda: dict(busy), lambda u: 1,
                                    lambda u: busy.__setitem__(u, busy.get(u, 0) + 1) or 1.0,
                                    lambda u, t: busy.__setitem__(u, busy[u] - 1))
        order = []

        async def want(prio, name):
            await q.acquire("u", priority=prio, client=name, timeout=5)
            order.append(name)
        bg = asyncio.ensure_future(want(fleet_lb.classify_priority({**HERMES, "x-fleet-priority": "background"}), "cron"))
        await asyncio.sleep(0.05)
        normal = asyncio.ensure_future(want(fleet_lb.classify_priority(HERMES), "hermes"))
        await asyncio.sleep(0.05)
        zed = asyncio.ensure_future(want(fleet_lb.classify_priority(ZED), "zed"))
        await asyncio.sleep(0.05)
        for _ in range(3):
            busy["u"] -= 1
            q.dispatch()
            await asyncio.sleep(0.05)
        await asyncio.gather(bg, normal, zed)
        return order
    assert asyncio.run(go()) == ["zed", "hermes", "cron"]


def _run(monkeypatch, tmp_path, host, plan, env):
    """plan: [(delay_s, headers, body)] sent concurrently (each after its delay)."""
    app, state, db = F.build(monkeypatch, tmp_path, [{"name": "sonic", "url": host.url, "slots": 1}], env=env)

    async def go():
        await F.start(app, state, wait_for=("sonic",))
        try:
            async with F.client(app) as c:
                async def one(delay, headers, body):
                    await asyncio.sleep(delay)
                    loop = asyncio.get_running_loop()
                    t = loop.time()
                    r = await c.post("/v1/chat/completions", json=body, headers=headers)
                    return r.status_code, r.content, loop.time() - t
                return await asyncio.gather(*(one(*p) for p in plan))
        finally:
            await F.stop(state)
    try:
        return asyncio.run(go()), db
    finally:
        host.close()


NONSTREAM = {"model": M, "messages": MSG, "stream": False}


def test_zed_waits_for_a_busy_host_where_hermes_is_shed(monkeypatch, tmp_path):
    """One slot, held 2 s by a first request. A Hermes /v1 call (wait 0.5 s here, 20 s live) is shed;
    a Zed call (FLEET_INTERACTIVE_MAX_WAIT) waits and is served."""
    env = {"JEV_V1_MAX_WAIT": "0.5", "JEV_QUEUE_MAX_WAIT": "0.5", "FLEET_INTERACTIVE_MAX_WAIT": "8",
           "FLEET_KEEPALIVE_INTERACTIVE": "0"}
    (first, hermes, zed), _ = _run(monkeypatch, tmp_path, SlowHost(delay=2.0),
                                   [(0.0, HERMES, NONSTREAM), (0.3, HERMES, NONSTREAM), (0.3, ZED, NONSTREAM)], env)
    assert first[0] == 200
    assert hermes[0] == 503 and hermes[2] < 1.5
    assert b"fleet busy" in hermes[1]                     # automation keeps the detailed body (fleet_flood audits it)
    assert zed[0] == 200 and zed[2] > 1.0, zed


def test_zed_shed_body_is_one_line(monkeypatch, tmp_path):
    env = {"JEV_V1_MAX_WAIT": "0.5", "JEV_QUEUE_MAX_WAIT": "0.5", "FLEET_INTERACTIVE_MAX_WAIT": "0.6",
           "FLEET_KEEPALIVE_INTERACTIVE": "0"}
    (_, zed), db = _run(monkeypatch, tmp_path, SlowHost(delay=2.5), [(0.0, HERMES, NONSTREAM), (0.3, ZED, NONSTREAM)], env)
    assert zed[0] == 503
    err = json.loads(zed[1])["error"]  # OpenAI error object on /v1 (client_errors.normalize)
    msg = err["message"]
    assert msg == f"All GPUs that can run {M} are busy or reserved; retry in {msg.split('retry in ')[1].split(' ')[0]} s"
    assert err["code"] == "503" and err["type"] == "server_error"
    assert len(msg) < 120 and "\n" not in msg
    assert any("no capable host had a free slot" in (r[4] or "") for r in F.events(db, "routing"))  # details kept


def test_zed_wait_is_kept_alive(monkeypatch, tmp_path):
    """A LAN Zed request that queues gets keepalives too (FLEET_KEEPALIVE_INTERACTIVE default on)."""
    env = {"JEV_V1_MAX_WAIT": "0.5", "FLEET_INTERACTIVE_MAX_WAIT": "8", "FLEET_CF_KEEPALIVE_S": "0.2"}
    (_, zed), _ = _run(monkeypatch, tmp_path, SlowHost(delay=1.5),
                       [(0.0, HERMES, NONSTREAM), (0.2, ZED, {**NONSTREAM, "stream": True})], env)
    assert zed[0] == 200 and zed[1].startswith(b": keepalive\n\n"), zed[1][:200]
