import asyncio
import time

import pytest

import fleet_lb
from fleet_lb import AdmissionQueue, HealthRegistry, QueueFull, QueueTimeout


class Slots:
    def __init__(self, cap):
        self.cap = cap
        self.inflight = {}
        self.n = 0

    def counts(self):
        return dict(self.inflight)

    def begin(self, url):
        self.inflight[url] = self.inflight.get(url, 0) + 1
        self.n += 1
        return self.n

    def end(self, url, token):
        self.inflight[url] -= 1


def make(cap=1):
    s = Slots(cap)
    q = AdmissionQueue(s.counts, lambda u: s.cap, s.begin, s.end)
    return s, q


def release(s, q, url="u"):
    s.end(url, None)
    q.dispatch()


def run(coro):
    return asyncio.run(coro)


def test_direct_admission_under_capacity():
    async def go():
        s, q = make(2)
        await q.acquire("u", timeout=1)
        await q.acquire("u", timeout=1)
        assert s.inflight["u"] == 2
        assert q.snapshot()["counters"]["admitted_direct"] == 2
    run(go())


def test_waiter_gets_slot_on_release_instead_of_503():
    async def go():
        s, q = make(1)
        await q.acquire("u", timeout=1)
        t = asyncio.ensure_future(q.acquire("u", timeout=5))
        await asyncio.sleep(0.05)
        assert q.depth() == 1 and not t.done()
        release(s, q)
        await asyncio.wait_for(t, 1)
        assert s.inflight["u"] == 1 and q.depth() == 0
    run(go())


def test_priority_beats_arrival_order():
    async def go():
        s, q = make(1)
        await q.acquire("u", timeout=1)
        order = []

        async def one(name, prio):
            await q.acquire("u", priority=prio, client=name, timeout=5)
            order.append(name)
        bg = asyncio.ensure_future(one("bg", 2))
        await asyncio.sleep(0.01)
        nm = asyncio.ensure_future(one("normal", 1))
        await asyncio.sleep(0.01)
        ia = asyncio.ensure_future(one("voice", 0))
        await asyncio.sleep(0.01)
        for _ in range(3):
            release(s, q)
            await asyncio.sleep(0.01)
        await asyncio.gather(bg, nm, ia)
        assert order == ["voice", "normal", "bg"]
    run(go())


def test_fairness_between_clients_same_priority():
    async def go():
        s, q = make(1)
        await q.acquire("u", client="greedy", timeout=1)
        order = []

        async def one(client):
            await q.acquire("u", client=client, timeout=5)
            order.append(client)
        tasks = [asyncio.ensure_future(one("greedy")) for _ in range(3)]
        await asyncio.sleep(0.01)
        tasks.append(asyncio.ensure_future(one("quiet")))
        await asyncio.sleep(0.01)
        for _ in range(4):
            release(s, q)
            await asyncio.sleep(0.01)
        await asyncio.gather(*tasks)
        assert order[0] == "quiet"
    run(go())


def test_wait_timeout_raises_and_leaves_no_waiter():
    async def go():
        s, q = make(1)
        await q.acquire("u", timeout=1)
        with pytest.raises(QueueTimeout):
            await q.acquire("u", timeout=0.1)
        assert q.depth() == 0
        assert q.snapshot()["counters"]["shed_wait_timeout"] == 1
    run(go())


def test_queue_full(monkeypatch):
    monkeypatch.setenv("FLEET_QUEUE_MAX", "2")
    fleet_lb._file_cache["ts"] = 0

    async def go():
        s, q = make(1)
        await q.acquire("u", timeout=1)
        a = asyncio.ensure_future(q.acquire("u", client="a", timeout=5))
        b = asyncio.ensure_future(q.acquire("u", client="b", timeout=5))
        await asyncio.sleep(0.01)
        with pytest.raises(QueueFull):
            await q.acquire("u", client="c", timeout=5)
        a.cancel()
        b.cancel()
        await asyncio.gather(a, b, return_exceptions=True)
        assert q.depth() == 0
    run(go())


def test_cancelled_waiter_after_grant_returns_slot():
    async def go():
        s, q = make(1)
        await q.acquire("u", timeout=1)
        t = asyncio.ensure_future(q.acquire("u", timeout=5))
        await asyncio.sleep(0.01)
        release(s, q)
        t.cancel()
        await asyncio.gather(t, return_exceptions=True)
        assert s.inflight["u"] in (0, 1)
        if t.cancelled():
            assert s.inflight["u"] == 0
    run(go())


def test_retry_after_bounds():
    s, q = make(1)
    assert q.retry_after("u", 15) == 15
    q.stats.waits.extend([200.0] * 10)
    assert q.retry_after("u", 15) == 60


def test_breaker_soft_failures_then_backoff_and_probe_recovery(monkeypatch):
    monkeypatch.setenv("FLEET_CB_OPEN_S", "0.05")
    fleet_lb._file_cache["ts"] = 0
    h = HealthRegistry()
    for _ in range(2):
        h.record_failure("u", "x", source="probe")
    assert h.routable("u")
    h.record_failure("u", "x", source="probe")
    assert not h.routable("u") and h.down_urls() == {"u"}
    time.sleep(0.06)
    assert h.routable("u") and h.get("u").state == "half_open"
    h.record_success("u", source="probe")
    assert h.get("u").state == "up"


def test_breaker_hard_failure_needs_real_request_success(monkeypatch):
    monkeypatch.setenv("FLEET_CB_OPEN_S", "0.05")
    fleet_lb._file_cache["ts"] = 0
    h = HealthRegistry()
    h.record_failure("u", "ttfb timeout", hard=True)
    assert not h.routable("u")
    time.sleep(0.06)
    h.record_success("u", source="probe")
    assert h.get("u").state == "half_open"
    h.record_failure("u", "again")
    assert h.get("u").state == "down" and h.get("u").open_for == pytest.approx(0.1)
    time.sleep(0.11)
    h.record_success("u")
    assert h.get("u").state == "up" and not h.get("u").hard


def test_model_key_and_loaded_on():
    assert fleet_lb.model_key("glm-4.7-flash") == "glm-4.7-flash:latest"
    assert fleet_lb.model_key("glm-4.7-flash:latest-ctx64k") == "glm-4.7-flash:latest"
    h = HealthRegistry()
    h.get("a").loaded = {"glm-4.7-flash:latest"}
    h.get("b").loaded = {"glm-4.7-flash:latest"}
    h.record_failure("b", "x", hard=True)
    assert h.loaded_on("glm-4.7-flash") == {"a"}


def test_classify_priority_and_client():
    assert fleet_lb.classify_priority({"x-fleet-priority": "interactive"}) == 0
    assert fleet_lb.classify_priority({"x-fleet-priority": "background"}) == 2
    assert fleet_lb.classify_priority({"user-agent": "hermes-voice/1"}) == 0
    assert fleet_lb.classify_priority({}) == 1
    assert fleet_lb.client_key({"x-fleet-client": "brain-root"}, "1.2.3.4") == "brain-root"
    assert fleet_lb.client_key({"user-agent": "OpenAI/Python 1.0"}, "1.2.3.4") == "1.2.3.4|OpenAI/Python"


def test_probe_marks_dead_host_down_and_reads_ps():
    import httpx

    def handler(request):
        if request.url.host == "dead":
            raise httpx.ConnectError("refused")
        return httpx.Response(200, json={"models": [{"name": "glm-4.7-flash:latest-ctx64k"}]})

    async def go():
        h = HealthRegistry()
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            for _ in range(3):
                await h.probe_once(c, [("http://ok", "http://ok", "ok"), ("http://dead", "http://dead", "dead")])
        assert h.get("http://ok").state == "up"
        assert h.get("http://ok").loaded == {"glm-4.7-flash:latest"}
        assert h.get("http://dead").state == "down"
    run(go())


def test_probe_success_does_not_hide_request_failures(monkeypatch):
    monkeypatch.setenv("FLEET_CB_OPEN_S", "0.05")
    fleet_lb._file_cache["ts"] = 0
    h = HealthRegistry()
    for _ in range(2):
        h.record_failure("u", "server disconnected")
        h.record_success("u", source="probe")
    h.record_failure("u", "server disconnected")
    assert h.get("u").state == "down"
    time.sleep(0.06)
    h.record_success("u", source="probe")
    assert h.get("u").state == "half_open"
    h.record_success("u")
    assert h.get("u").state == "up" and h.get("u").fails == 0
