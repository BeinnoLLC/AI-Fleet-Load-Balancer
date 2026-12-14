"""Requests routed to a remote host carry keep_alive (FLEET_REMOTE_KEEP_ALIVE, default 30m) unless the caller set one.

Seen: Sonic unloaded glm-4.7-flash between requests; each cold 22 GB load took 16 s, clients
timed out at ~8 s and retried (1,100 routing decisions for 9 completions in an hour).
"""
import asyncio

import ollama_front
from tests import inproc_front as F

M = "qwen3:0.6b"


def test_knob(monkeypatch):
    monkeypatch.delenv("FLEET_REMOTE_KEEP_ALIVE", raising=False)
    assert ollama_front._remote_keep_alive() == "30m"
    monkeypatch.setenv("FLEET_REMOTE_KEEP_ALIVE", "1h")
    assert ollama_front._remote_keep_alive() == "1h"
    monkeypatch.setenv("FLEET_REMOTE_KEEP_ALIVE", "600")
    assert ollama_front._remote_keep_alive() == 600
    for off in ("", "off", "none"):
        monkeypatch.setenv("FLEET_REMOTE_KEEP_ALIVE", off)
        assert ollama_front._remote_keep_alive() is None


def _send(monkeypatch, tmp_path, bodies, env=None):
    sizes = {M: 500_000_000}
    peer = F.FakeHost("sonic", sizes)
    app, state, db = F.build(monkeypatch, tmp_path, [{"name": "sonic", "url": peer.url, "slots": 2}], env=env)

    async def go():
        await F.start(app, state, wait_for=("sonic",))
        try:
            async with F.client(app) as c:
                return [await c.post(path, json=b) for path, b in bodies]
        finally:
            await F.stop(state)

    try:
        replies = asyncio.run(go())
    finally:
        peer.close()
    assert all(r.status_code == 200 for r in replies), [r.text for r in replies]
    return [b for p, b in peer.posts if p in ("/api/chat", "/api/generate", "/v1/chat/completions")]


MSG = [{"role": "user", "content": "hi"}]


def test_remote_request_without_keep_alive_gets_the_default(monkeypatch, tmp_path):
    sent = _send(monkeypatch, tmp_path, [("/api/chat", {"model": M, "messages": MSG}),
                                         ("/api/generate", {"model": M, "prompt": "hi"})])
    assert [b.get("keep_alive") for b in sent] == ["30m", "30m"]


def test_callers_keep_alive_is_never_overridden(monkeypatch, tmp_path):
    sent = _send(monkeypatch, tmp_path, [("/api/chat", {"model": M, "messages": MSG, "keep_alive": 0}),
                                         ("/api/chat", {"model": M, "messages": MSG, "keep_alive": "2m"}),
                                         ("/api/chat", {"model": M, "messages": MSG, "keep_alive": None})])
    assert [b.get("keep_alive", "missing") for b in sent] == [0, "2m", None]


def test_env_value_and_off(monkeypatch, tmp_path):
    sent = _send(monkeypatch, tmp_path, [("/api/chat", {"model": M, "messages": MSG})], env={"FLEET_REMOTE_KEEP_ALIVE": "1h"})
    assert sent[-1]["keep_alive"] == "1h"


def test_off_sends_nothing(monkeypatch, tmp_path):
    sent = _send(monkeypatch, tmp_path, [("/api/chat", {"model": M, "messages": MSG})], env={"FLEET_REMOTE_KEEP_ALIVE": "off"})
    assert "keep_alive" not in sent[-1]


def test_v1_request_keeps_it_through_shaping(monkeypatch, tmp_path):
    sent = _send(monkeypatch, tmp_path, [("/v1/chat/completions", {"model": M, "messages": MSG})])
    assert sent and sent[-1]["keep_alive"] == "30m"
