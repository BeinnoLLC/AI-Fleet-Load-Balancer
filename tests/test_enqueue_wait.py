"""Queue time for the light last-resort gate is measured from the request's first enqueue.

The front builds a chooser per routing attempt (a failover re-pick builds another), so a clock
started inside the chooser restarted on every attempt. The chooser now takes the request's
enqueue stamp. These tests drive the real chooser and the real front, not a hand-injected waited_s.
"""
import asyncio
import time

import pytest

from tests import inproc_front as F

SMALL = "qwen3:0.6b"
SIZES = {SMALL: 500_000_000}


@pytest.fixture
def hub(monkeypatch, tmp_path):
    vulcan = F.FakeHost("vulcan-g1", SIZES, gpu=("NVIDIA GeForce RTX 3090", 24576))
    raider = F.FakeHost("raider", SIZES, gpu=("NVIDIA GeForce RTX 4090", 24576))
    hosts = [{"name": "vulcan-g1", "url": vulcan.url, "slots": 1},
             {"name": "raider", "url": raider.url, "slots": 3, "reserved_heavy": True}]
    app, state, db = F.build(monkeypatch, tmp_path, hosts,
                             env={"FLEET_LIGHT_RESERVED_AFTER_S": "1", "JEV_QUEUE_MAX_WAIT": "8"})
    yield app, state, vulcan, raider
    vulcan.close()
    raider.close()


def _urls(choices):
    return [u for u, _ in choices]


def test_the_real_chooser_opens_raider_only_after_the_time_since_enqueue(hub):
    app, state, vulcan, raider = hub

    async def go():
        await F.start(app, state, wait_for=("vulcan-g1", "raider"))
        try:
            await state["queue"].acquire(vulcan.url, timeout=1)  # the only normal host is now full
            make = state["fleet_chooser"]

            def choose(enqueued_at):
                return _urls(make(SMALL, vulcan.url, None, False, time.monotonic() + 8, None, {},
                                  enqueued_at=enqueued_at)())
            return choose(time.monotonic()), choose(time.monotonic() - 30)
        finally:
            await F.stop(state)

    fresh, waited = asyncio.run(go())
    assert raider.url not in fresh      # light work: Raider is never the first resort
    assert raider.url in waited         # enqueued 30 s ago (> FLEET_LIGHT_RESERVED_AFTER_S): the gate opens


def test_a_queued_light_request_reaches_raider_through_the_front_after_the_wait(hub):
    app, state, vulcan, raider = hub

    async def go():
        await F.start(app, state, wait_for=("vulcan-g1", "raider"))
        try:
            await state["queue"].acquire(vulcan.url, timeout=1)  # vulcan's only slot stays taken
            msg = {"messages": [{"role": "user", "content": "hi"}], "stream": False}
            t0 = time.monotonic()
            async with F.client(app) as c:
                r = await c.post("/api/chat", json={"model": SMALL, **msg})
            return r, time.monotonic() - t0
        finally:
            await F.stop(state)

    r, took = asyncio.run(go())
    assert r.status_code == 200 and "raider" in r.text, r.text
    assert 0.8 <= took < 6              # queued about FLEET_LIGHT_RESERVED_AFTER_S, then admitted
    assert not vulcan.posts and raider.posts
