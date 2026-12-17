"""Placement 1217 integration checks through the real front request lifecycle.

All upstreams are loopback HTTP fakes and every settings/SQLite path is under
pytest's temporary directory.
"""
import asyncio
import sqlite3

import ollama_front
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
            "machine_drain": {"a": False}, "memory_guard_percent": {"a:0": 95},
            "breaker_cooldown": 1, "usage_preload": False, "preload_lead_time": 5,
        })
        assert saved.status_code == 200, saved.text
        assert placement.setting("load_guard_used_ratio", machine="a", gpu=0) == .95
        allowed = await chat(client, TINY, "a", .2)
        assert allowed.status_code == 200, allowed.text

        for _ in range(3):
            placement.breaker_result("a", 0, False)
        assert (await chat(client, TINY, "a", .2)).status_code == 503
        await asyncio.sleep(1.1)
        restored = await chat(client, TINY, "a", .5)
        assert restored.status_code == 200 and placement.breaker_state("a", 0) == "closed"

        assert (await client.post("/gpu/settings/wizard", json={"machine_drain": {"a": True}})).status_code == 200
        drained = await chat(client, TINY, "a", .2)
        assert drained.status_code == 503 and "draining" in drained.text
        live = (await client.get("/gpu/settings/wizard")).json()["routing_live"]
        assert "a" in live["drained_machines"]
        assert live["breaker_states"] != "not collected"

    run_front(monkeypatch, tmp_path, [a], scenario)


def test_reservations_release_on_admission_timeout_and_disconnect(monkeypatch, tmp_path):
    a = F.FakeHost("a", {HEAVY: 10_000_000_000}, gpu=("RTX 3090", 24576))

    async def scenario(client, state, db):
        placement = state["placement"]
        admitted = await chat(client, HEAVY, "a", .5)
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
