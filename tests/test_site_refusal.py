"""A site controller's "no PC available" is a per-model capacity refusal, never a host failure.

02:55 production: medianet-vm answered 503 "no PC available for this request" for qwen3:4b,
which opened its circuit, and every later request for every model (gemma3:1b, qwen3:0.6b, ...)
was pushed to Vulcan/Sonic. Now the refusal only marks (site, model) unavailable for
FLEET_SITE_MODEL_REFUSAL_TTL_S and the request is re-picked at once.
"""
import asyncio
import time

import pytest

import fleet_admission as fa
from tests import inproc_front as F
from tests.test_placement import mk

BIG, SMALL = "qwen3:4b", "qwen3:0.6b"
SIZES = {BIG: 2_500_000_000, SMALL: 500_000_000}


def test_refusal_wording_matches_the_controller_and_nothing_else():
    assert fa.is_site_refusal(503, '{"error": "no PC available for this request"}')
    assert fa.is_site_refusal(503, '{"error": "No PC Available"}')
    assert not fa.is_site_refusal(429, "no PC is locked and free in Gizmo")      # a yield, not a per-model refusal
    assert fa.is_site_yield(429, "no PC is locked and free in Gizmo")
    assert fa.is_site_yield(503, '{"error": "No PC is locked and free"}')
    assert not fa.is_site_yield(503, '{"error": "no PC available for this request"}')
    assert not fa.is_site_yield(500, "no PC is locked and free in Gizmo")
    assert not fa.is_site_refusal(500, "no PC available for this request")       # a real failure
    assert not fa.is_site_refusal(503, '{"error": "model failed to load"}')
    assert not fa.is_site_refusal(503, "")


def test_refusal_ttl_knob(monkeypatch):
    assert fa.knobs()["site_refusal_ttl_s"] == 10.0                         # a busy answer, not a 5 minute ban
    monkeypatch.setenv("FLEET_SITE_MODEL_REFUSAL_TTL_S", "45")
    assert fa.knobs()["site_refusal_ttl_s"] == 45.0
    monkeypatch.setenv("FLEET_SITE_MODEL_REFUSAL_TTL_S", "soon")
    assert fa.knobs()["site_refusal_ttl_s"] == 10.0


def test_refused_model_expires_and_other_models_stay():
    m, path = mk({}, {})
    try:
        m.note_site_refusal("http://mv:11434/", BIG, 300)
        assert m.site_refused("http://mv:11434", BIG)
        assert m.site_refused("http://mv:11434", "qwen3:4b")
        assert not m.site_refused("http://mv:11434", SMALL)
        assert not m.site_refused("http://other:11434", BIG)
        assert not m.site_refused("http://mv:11434", BIG, now_t=time.time() + 301)
        assert not m.site_refused("http://mv:11434", BIG)                     # expired entries are dropped
        assert m.upstream_err == {}                                            # never a cooldown
    finally:
        import os
        os.unlink(path)


@pytest.fixture
def hub(monkeypatch, tmp_path):
    site = F.FakeHost("medianet-vm", SIZES, refuse={BIG})
    vulcan = F.FakeHost("vulcan-g1", SIZES)
    hosts = [{"name": "medianet-vm", "url": site.url, "mode": "push", "token": "test-only"},
             {"name": "vulcan-g1", "url": vulcan.url, "slots": 2}]
    app, state, db = F.build(monkeypatch, tmp_path, hosts)
    yield app, state, db, site, vulcan
    site.close()
    vulcan.close()


def test_refusal_repicks_now_keeps_site_healthy_and_other_models_routable(hub):
    app, state, db, site, vulcan = hub

    async def go():
        await F.start(app, state, wait_for=("vulcan-g1",))
        try:
            F.feed_site(state, "medianet-vm", [F.site_pc(1, [BIG, SMALL]), F.site_pc(6, [BIG, SMALL])], SIZES)
            msg = {"messages": [{"role": "user", "content": "hi"}], "stream": False}
            async with F.client(app) as c:
                r0 = await c.post("/api/chat", json={"model": SMALL, **msg})
                assert r0.status_code == 200 and "medianet-vm" in r0.text, r0.text   # Medianet first
                r1 = await c.post("/api/chat", json={"model": BIG, **msg})
                r2 = await c.post("/api/chat", json={"model": SMALL, **msg})
                site_posts = len(site.posts)
                r3 = await c.post("/api/chat", json={"model": BIG, **msg})
            return r1, r2, r3, site_posts
        finally:
            gpu, health = state["gpu"], state["health"]
            hstate = health.device_health(site.url)[1]
            cooldown = site.url in gpu.upstream_err
            refused = gpu.site_refused(site.url, BIG), gpu.site_refused(site.url, SMALL)
            await F.stop(state)
            go.result = (hstate, cooldown, refused)

    r1, r2, r3, site_posts = asyncio.run(go())
    hstate, cooldown, refused = go.result
    assert [p[1]["model"] for p in site.posts][:2] == [SMALL, BIG]   # Medianet was the first choice
    assert r1.status_code == 200 and "vulcan-g1" in r1.text      # re-picked to the next band at once
    assert r2.status_code == 200 and "medianet-vm" in r2.text    # other models still go to Medianet
    assert r3.status_code == 200 and "vulcan-g1" in r3.text
    assert len(site.posts) == site_posts                          # the refused model skips the site now
    assert hstate == "closed" and not cooldown                    # no circuit / failure stats
    assert refused == (True, False)
    rows = F.events(db, "routing")
    hit = [r for r in rows if "site refused this model" in (r[4] or "")]
    assert len(hit) == 1 and hit[0][1] == site.url and hit[0][2] == BIG and hit[0][3] == 503
    assert "10s" in hit[0][4]
    errors = [r for r in F.events(db, "error") if r[1] == site.url]
    assert errors == []                                           # nothing feeds per-model failure stats


def test_other_site_503_is_still_a_failure(monkeypatch, tmp_path):
    site = F.FakeHost("medianet-vm", SIZES, refuse={BIG}, fail_body={"error": "model runner crashed"})
    vulcan = F.FakeHost("vulcan-g1", SIZES)
    hosts = [{"name": "medianet-vm", "url": site.url, "mode": "push", "token": "test-only"},
             {"name": "vulcan-g1", "url": vulcan.url, "slots": 2}]
    app, state, db = F.build(monkeypatch, tmp_path, hosts)

    async def go():
        await F.start(app, state, wait_for=("vulcan-g1",))
        try:
            F.feed_site(state, "medianet-vm", [F.site_pc(1, [BIG, SMALL])], SIZES)
            async with F.client(app) as c:
                r = await c.post("/api/chat", json={"model": BIG, "messages": [{"role": "user", "content": "hi"}]})
            return r, state["gpu"].site_refused(site.url, BIG), site.url in state["gpu"].upstream_err
        finally:
            await F.stop(state)

    try:
        r, refused, cooldown = asyncio.run(go())
    finally:
        site.close()
        vulcan.close()
    assert len(site.posts) == 1
    assert r.status_code == 503 and "model runner crashed" in r.text   # body passed through intact
    assert not refused and cooldown                                     # counted as a host failure, as before


def test_refusal_from_a_peer_without_members_is_per_model_too(monkeypatch, tmp_path):
    # A controller reached as a plain peer (no member PCs reported, e.g. through another front or
    # before its first state frame) answers with the same wording: still a per-model refusal.
    site = F.FakeHost("medianet-vm", SIZES, refuse={BIG})
    vulcan = F.FakeHost("vulcan-g1", SIZES)
    hosts = [{"name": "medianet-vm", "url": site.url, "slots": 2, "power_rank": 10},
             {"name": "vulcan-g1", "url": vulcan.url, "slots": 2, "power_rank": 50}]
    app, state, db = F.build(monkeypatch, tmp_path, hosts, env={"DEVICE_SELECT": "weakest_capable"})

    async def go():
        await F.start(app, state, wait_for=("medianet-vm", "vulcan-g1"))
        try:
            msg = {"messages": [{"role": "user", "content": "hi"}], "stream": False}
            async with F.client(app) as c:
                r1 = await c.post("/api/chat", json={"model": BIG, **msg})
                r2 = await c.post("/api/chat", json={"model": SMALL, **msg})
            return r1, r2, state["gpu"].site_refused(site.url, BIG), site.url in state["gpu"].upstream_err
        finally:
            await F.stop(state)
    try:
        r1, r2, refused, cooldown = asyncio.run(go())
    finally:
        site.close()
        vulcan.close()
    assert r1.status_code == 200 and "vulcan-g1" in r1.text, r1.text    # re-picked at once
    assert r2.status_code == 200 and "medianet-vm" in r2.text, r2.text  # other models keep the weakest host
    assert refused and not cooldown


def test_site_yield_repicks_but_is_never_cached_as_a_model_refusal(monkeypatch, tmp_path):
    site = F.FakeHost("medianet-vm", SIZES, refuse={BIG}, fail_body={"error": "no PC is locked and free in Gizmo"})
    vulcan = F.FakeHost("vulcan-g1", SIZES)
    hosts = [{"name": "medianet-vm", "url": site.url, "mode": "push", "token": "test-only"},
             {"name": "vulcan-g1", "url": vulcan.url, "slots": 2}]
    app, state, db = F.build(monkeypatch, tmp_path, hosts)

    async def go():
        await F.start(app, state, wait_for=("vulcan-g1",))
        try:
            F.feed_site(state, "medianet-vm", [F.site_pc(1, [BIG, SMALL])], SIZES)
            msg = {"messages": [{"role": "user", "content": "hi"}], "stream": False}
            async with F.client(app) as c:
                r1 = await c.post("/api/chat", json={"model": BIG, **msg})
                r2 = await c.post("/api/chat", json={"model": BIG, **msg})
            gpu = state["gpu"]
            return r1, r2, gpu.site_refused(site.url, BIG), site.url in gpu.upstream_err, state["health"].device_health(site.url)[1]
        finally:
            await F.stop(state)
    try:
        r1, r2, refused, cooldown, circuit = asyncio.run(go())
    finally:
        site.close()
        vulcan.close()
    assert r1.status_code == 200 and "vulcan-g1" in r1.text, r1.text    # re-picked at once, not a failure
    assert not refused                                                   # nothing cached for the model
    assert len([p for p in site.posts if p[1]["model"] == BIG]) == 2     # the second request asked the site again
    assert r2.status_code == 200 and "vulcan-g1" in r2.text
    assert not cooldown and circuit == "closed"
    why = [r[4] for r in F.events(db, "routing") if "site yielded" in (r[4] or "")]
    assert len(why) == 2 and "nothing remembered" in why[0]
