"""Placement 1217 integration checks through the real front request lifecycle.

All upstreams are loopback HTTP fakes and every settings/SQLite path is under
pytest's temporary directory.
"""
import asyncio
import sqlite3
import time

import ollama_front
import fleet_site
from tests import inproc_front as F


TINY = "tiny:latest"
HEAVY = "heavy:latest"
HUGE = "huge:latest"


def host_cfg(peer, slots=1):
    return {"name": peer.name, "url": peer.url, "slots": slots}


async def chat(client, model, host=None, wait=None):
    headers = {}
    if host:
        headers["X-Fleet-Device-Pin"] = host
    if wait is not None:
        headers["X-Client-Max-Wait"] = str(wait)
    return await client.post("/api/chat", json={"model": model, "messages": [{"role": "user", "content": "hi"}]},
                             headers=headers)


def run_front(monkeypatch, tmp_path, peers, scenario, env=None):
    app, state, db = F.build(monkeypatch, tmp_path, [host_cfg(p) for p in peers], env=env)

    async def run():
        await F.start(app, state, wait_for=[p.name for p in peers])
        try:
            async with F.client(app) as client:
                return await scenario(client, state, db)
        finally:
            await F.stop(state)
    try:
        return asyncio.run(run())
    finally:
        for peer in peers:
            peer.close()


def test_strict_device_pin_names_drain_trip_fit_and_yield(monkeypatch, tmp_path):
    models = {TINY: 10_000_000, HUGE: 10_000_000_000}
    a = F.FakeHost("a", models, gpu=("RTX 3070", 8192), used_mb=500)
    b = F.FakeHost("b", models, gpu=("RTX 3090", 24576), used_mb=500)

    async def scenario(client, state, _db):
        placement = state["placement"]
        saved = await client.post("/gpu/settings/wizard", json={"machine_drain": {"a": True}})
        assert saved.status_code == 200, saved.text
        response = await chat(client, TINY, "a", .2)
        assert response.status_code == 503 and "draining" in response.text and not b.posts

        assert (await client.post("/gpu/settings/wizard", json={"machine_drain": {"a": False}})).status_code == 200
        for _ in range(3):
            placement.breaker_result("a", 0, False, "integration failure")
        response = await chat(client, TINY, "a", .2)
        assert response.status_code == 503 and "tripped" in response.text

        response = await chat(client, HUGE, "a", .2)
        assert response.status_code == 503 and "tripped" in response.text
        placement.breaker_result("a", 0, True)
        response = await chat(client, HUGE, "a", .2)
        assert response.status_code == 503 and "not-fitting" in response.text

        a.yielded = True
        await asyncio.sleep(1.2)
        response = await chat(client, TINY, "a", .2)
        assert response.status_code == 503 and "yielded" in response.text

    run_front(monkeypatch, tmp_path, [a, b], scenario, env={"GPU_POLL_INTERVAL": "0.2"})


def test_wizard_settings_change_live_drain_memory_guard_and_breaker_cooldown(monkeypatch, tmp_path):
    a = F.FakeHost("a", {TINY: 10_000_000}, gpu=("RTX 3070", 8192), used_mb=7400)

    async def scenario(client, state, _db):
        placement = state["placement"]
        blocked = await chat(client, TINY, "a", .2)
        assert blocked.status_code == 503 and "load guard 90%" in blocked.text

        saved = await client.post("/gpu/settings/wizard", json={
            "machine_drain": {"a": False}, "memory_guard_percent": {"a:0": 90},
            "breaker_cooldown": 1, "usage_preload": False, "preload_lead_time": 5,
        })
        assert saved.status_code == 200, saved.text
        assert placement.setting("load_guard_used_ratio", machine="a", gpu=0) == .90
        assert (await client.post("/gpu/settings/wizard", json={"memory_guard_percent": {"a:0": 95}})).status_code == 400
        a.used_mb = 500
        for _ in range(30):
            if next(h for h in state["gpu"].snapshot() if h["name"] == "a")["gpus"][0]["memory_used_mb"] == 500:
                break
            await asyncio.sleep(.1)
        else:
            raise AssertionError("fresh measured VRAM sample never arrived")
        allowed = await chat(client, TINY, "a", .2)
        assert allowed.status_code == 200, allowed.text

        for _ in range(3):
            placement.breaker_result("a", 0, False)
        assert (await chat(client, TINY, "a", .2)).status_code == 503
        for _ in range(30):
            if placement.breaker_state("a", 0) == "probe":
                break
            await asyncio.sleep(.1)
        else:
            raise AssertionError("breaker cooldown did not expire")
        restored = await chat(client, TINY, "a", .5)
        assert restored.status_code == 200 and placement.breaker_state("a", 0) == "closed"

        assert (await client.post("/gpu/settings/wizard", json={"machine_drain": {"a": True}})).status_code == 200
        drained = await chat(client, TINY, "a", .2)
        assert drained.status_code == 503 and "draining" in drained.text
        live = (await client.get("/gpu/settings/wizard")).json()["routing_live"]
        assert "a" in live["drained_machines"]
        assert live["breaker_states"] != "not collected"

    run_front(monkeypatch, tmp_path, [a], scenario)


def test_persisted_hot_threshold_changes_front_route(monkeypatch, tmp_path):
    a = F.FakeHost("a", {TINY: 10_000_000}, gpu=("RTX 3070", 8192))
    b = F.FakeHost("b", {TINY: 10_000_000}, gpu=("RTX 3090", 24576))
    a.temperature_c = 75

    async def scenario(client, state, _db):
        for _ in range(30):
            if next(h for h in state["gpu"].snapshot() if h["name"] == "a")["gpus"][0]["temperature_c"] == 75:
                break
            await asyncio.sleep(.1)
        placement = state["placement"]
        placement.set_setting("hot_temp_c", 70)
        first = await chat(client, TINY, wait=.5)
        assert first.status_code == 200 and "b" in first.text, first.text
        placement.set_setting("hot_temp_c", 90)
        second = await chat(client, TINY, wait=.5)
        assert second.status_code == 200 and "a" in second.text, second.text

    run_front(monkeypatch, tmp_path, [a, b], scenario, env={"GPU_POLL_INTERVAL": ".2"})


def test_reservations_release_on_admission_timeout_and_disconnect(monkeypatch, tmp_path):
    a = F.FakeHost("a", {HEAVY: 10_000_000_000}, gpu=("RTX 3090", 24576))

    async def scenario(client, state, db):
        placement = state["placement"]
        admitted = await chat(client, HEAVY, wait=.5)
        assert admitted.status_code == 200

        token = state["gpu"].begin_request(a.url)
        timed_out = await chat(client, HEAVY, wait=.15)
        state["gpu"].end_request(a.url, token)
        assert timed_out.status_code == 503

        token = state["gpu"].begin_request(a.url)
        original = ollama_front._poll_client_disconnect
        async def disconnected(_request):
            await asyncio.sleep(.05)
            return True
        monkeypatch.setattr(ollama_front, "_poll_client_disconnect", disconnected)
        left = await chat(client, HEAVY, wait=1)
        monkeypatch.setattr(ollama_front, "_poll_client_disconnect", original)
        state["gpu"].end_request(a.url, token)
        assert left.status_code == 499
        assert placement.reservation("a", 0) is None
        reasons = [r[0] for r in sqlite3.connect(db).execute(
            "SELECT released_reason FROM placement_reservations WHERE released_at IS NOT NULL ORDER BY id")]
        assert "admitted" in reasons and ({"timeout", "queue timeout"} & set(reasons)) and "client disconnected" in reasons

    run_front(monkeypatch, tmp_path, [a], scenario)


def test_spill_is_excluded_guard_blocks_cold_load_and_real_failure_trips_breaker(monkeypatch, tmp_path):
    size = 1_000_000_000
    spilled = [{"name": TINY, "size": size, "size_vram": 500_000_000}]
    a = F.FakeHost("a", {TINY: size}, ps_models=spilled, response_status=500)
    b = F.FakeHost("b", {TINY: size})

    async def scenario(client, state, _db):
        routed = await chat(client, TINY, wait=.5)
        assert routed.status_code == 200 and b.posts and not a.posts

        # A strict real request outcome, not a direct engine call, feeds the breaker.
        state["health"].get(a.url).loaded_rows = []
        failed = await chat(client, TINY, "a", .2)
        assert failed.status_code >= 500
        row = state["placement"].conn.execute(
            "SELECT failures FROM placement_breakers WHERE host='a' AND gpu=0").fetchone()
        assert row and row[0] >= 1

        a.response_status = 200
        a.ps_models = []
        state["placement"].breaker_result("a", 0, True)
        monkeypatch.setattr(state["gpu"], "_upstream_ok", lambda *_: True)
        a.used_mb = 23500
        await asyncio.sleep(1.1)
        state["health"].get(a.url).loaded_rows = []
        guarded = await chat(client, TINY, "a", .2)
        assert guarded.status_code == 503 and "load guard" in guarded.text

    run_front(monkeypatch, tmp_path, [a, b], scenario)


def test_housekeeping_executes_rebalance_move_on_target(monkeypatch, tmp_path):
    size = 1_000_000_000
    resident = [{"name": TINY, "size": size, "size_vram": size}]
    a = F.FakeHost("a", {TINY: size}, ps_models=resident)
    b = F.FakeHost("b", {TINY: size})

    async def scenario(_client, state, _db):
        placement = state["placement"]
        placement.set_setting("daily_pin_threshold_rph", 999999.0)
        placement.record_usage("Hermes", TINY)
        placement.record_usage("Hermes", TINY)
        for _ in range(30):
            if any(body.get("model") == TINY and body.get("keep_alive") not in (None, 0, -1)
                   for _path, body in b.posts):
                break
            await asyncio.sleep(.05)
        assert any(body.get("model") == TINY and body.get("keep_alive") not in (None, 0, -1)
                   for _path, body in b.posts), b.posts

    run_front(monkeypatch, tmp_path, [a, b], scenario,
              env={"FLEET_PLACEMENT_HOUSEKEEPING_S": ".05"})


def test_medianet_band_route_through_front(monkeypatch, tmp_path):
    model, large = "light:latest", "large:latest"
    sizes = {model: 400_000_000, large: 9_000_000_000}
    controller = fleet_site.Site(str(tmp_path / "site-state"))
    members = []
    for i, (name, total, card) in enumerate((("medianet1", 4096, "GTX 1650"),
                                             ("medianet2", 4096, "GTX 1650"),
                                             ("medianet7", 8192, "RTX 3070"),
                                             ("medianet8", 8192, "RTX 3070"))):
        m = F.site_pc(i, sizes, total_mb=total, name=name)
        m["gpus"][0]["name"] = card
        members.append(m)
    controller.pcs = {m["name"]: {"vram_gb": m["gpus"][0]["memory_total_mb"] / 1024,
                                  "gpus": m["gpus"], "models": [{"name": k, "size": v} for k, v in sizes.items()],
                                  "online": True, "ollama_ok": True} for m in members}
    monkeypatch.setattr(controller, "online", lambda p: p.get("online", False))
    monkeypatch.setattr(controller, "effective_yield", lambda n, p: p.get("yielded", False))
    monkeypatch.setattr(controller, "inventory_routing", lambda p: "verified")
    monkeypatch.setattr(controller.fst, "_read", lambda: {"nodes": {n: {"status": "approved"} for n in controller.pcs}})

    def site_reply(_path, body):
        pc = controller.pick(body["model"])
        if pc:
            controller.pcs[pc]["_last_pick"] = time.time()
        return (f'{{"message":{{"role":"assistant","content":"{pc}"}},"done":true}}\n').encode()

    site = F.FakeHost("medianet-vm", sizes, reply=site_reply)
    sonic = F.FakeHost("sonic", sizes, gpu=("RTX 3090", 24576))
    vulcan = F.FakeHost("vulcan-g1", sizes, gpu=("RTX 3090 Ti", 24576))
    raider = F.FakeHost("raider", sizes, gpu=("RTX 4090", 16384))
    hosts = ([{"name": "medianet-vm", "url": site.url, "mode": "push", "token": "test-only"}]
             + [host_cfg(p) for p in (sonic, vulcan, raider)])
    app, state, _db = F.build(monkeypatch, tmp_path, hosts)

    async def go():
        await F.start(app, state, wait_for=("sonic", "vulcan-g1", "raider"))
        try:
            F.feed_site(state, "medianet-vm", members, sizes)
            async with F.client(app) as client:
                async def ask(which=model):
                    return await chat(client, which, wait=.2)
                picks = [(await ask()).text for _ in range(4)]
                assert "medianet1" in picks[0] and "medianet2" in picks[1]
                assert "medianet1" in picks[2] and "medianet2" in picks[3]
                assert not sonic.posts and not vulcan.posts and not raider.posts
                for m in members[:2]:
                    m["inflight"] = 1
                    controller.pcs[m["name"]]["inflight"] = 1
                F.feed_site(state, "medianet-vm", members, sizes)
                picks = [(await ask()).text for _ in range(2)]
                assert "medianet7" in picks[0] and "medianet8" in picks[1]
                for m in members[2:]:
                    m["inflight"] = 1
                    controller.pcs[m["name"]]["inflight"] = 1
                F.feed_site(state, "medianet-vm", members, sizes)
                spill = await ask()
                assert "sonic" in spill.text or "vulcan-g1" in spill.text
                assert not raider.posts
                for m in members:
                    m["inflight"] = 0
                    controller.pcs[m["name"]]["inflight"] = 0
                members[0]["online"] = False
                members[1]["yielded"] = True
                controller.pcs["medianet1"]["online"] = False
                controller.pcs["medianet2"]["yielded"] = True
                for m in members[2:]:
                    controller.pcs[m["name"]]["inflight"] = 0
                F.feed_site(state, "medianet-vm", members, sizes)
                available = await ask()
                assert "medianet7" in available.text or "medianet8" in available.text
                members[2]["gpus"][0]["temperature_c"] = 90
                controller.pcs["medianet7"]["gpus"][0]["temperature_c"] = 90
                members[3]["slow"] = True
                controller.pcs["medianet8"]["slow"] = True
                F.feed_site(state, "medianet-vm", members, sizes)
                spill = await ask()
                assert "sonic" in spill.text or "vulcan-g1" in spill.text
                members[2]["gpus"][0]["temperature_c"] = 45
                controller.pcs["medianet7"]["gpus"][0]["temperature_c"] = 45
                members[2]["failing"] = True
                controller.pcs["medianet7"]["failing"] = True
                F.feed_site(state, "medianet-vm", members, sizes)
                spill = await ask()
                assert "sonic" in spill.text or "vulcan-g1" in spill.text
                members[2]["failing"] = False
                controller.pcs["medianet7"]["failing"] = False
                members[2]["open_until"] = time.time() + 30
                controller.pcs["medianet7"]["open_until"] = members[2]["open_until"]
                F.feed_site(state, "medianet-vm", members, sizes)
                spill = await ask()
                assert "sonic" in spill.text or "vulcan-g1" in spill.text
                site_posts = len(site.posts)
                large_reply = await ask(large)
                assert large_reply.status_code == 200 and len(site.posts) == site_posts
                assert ("sonic" in large_reply.text or "vulcan-g1" in large_reply.text)
                assert "raider" not in large_reply.text
                assert "medianet" not in large_reply.text
        finally:
            await F.stop(state)
            for peer in (site, sonic, vulcan, raider):
                peer.close()

    asyncio.run(go())
