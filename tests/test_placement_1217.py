import asyncio
import sqlite3
import time

import httpx
import pytest
from fastapi import FastAPI

import fleet_pins
from fleet_placement import PlacementEngine, PlacementError, install_routes, required_mb, spill_free


GB = 1024 ** 3


def dev(host, total=24576, used=500, gpu="RTX 3090", loaded=(), **extra):
    return {"host": host, "name": host, "gpu": 0, "gpu_name": gpu, "online": True,
            "vram_total_mb": total, "vram_used_mb": used, "temperature_c": 40,
            "loaded": list(loaded), **extra}


def model(name="m", gb=4, vram=None, **extra):
    size = int(gb * GB)
    return {"name": name, "size": size, "size_vram": size if vram is None else int(vram * GB), **extra}


@pytest.fixture
def engine(tmp_path):
    now = [1_800_000_000.0]
    e = PlacementEngine(str(tmp_path / "events.db"), clock=lambda: now[0])
    e.now = now
    yield e
    e.close()


def test_01_transient_fit_returns_hold_not_false_permanent(engine):
    choice = engine.choose([dev("v", yielded=True)], "m", 4 * GB)
    assert choice.action == "hold" and "yielded" in choice.reason


def test_02_heavy_reservation_blocks_small_and_times_out(engine):
    rid = engine.reserve("v", 0, "heavy", 10)
    assert engine.reservation("v", 0)["id"] == rid
    engine.now[0] += 11
    assert engine.reservation("v", 0) is None
    row = engine.conn.execute("SELECT released_reason FROM placement_reservations WHERE id=?", (rid,)).fetchone()
    assert row[0] == "timeout"


def test_02_reservation_cancel_releases(engine):
    async def run():
        with pytest.raises(asyncio.CancelledError):
            async with engine.heavy_reservation("v", 0, "heavy"):
                raise asyncio.CancelledError
    asyncio.run(run())
    assert engine.reservation("v", 0) is None


def test_03_weights_kv_parallel_and_90_percent_guard(engine):
    one = required_mb(10 * GB, 65536, 1, "q8_0")
    two = required_mb(10 * GB, 65536, 2, "q8_0")
    assert two > one
    ok, why, _ = engine.fit(dev("v", total=24576, used=23000), 2 * GB)
    assert not ok and "90%" in why


def test_03_model_larger_than_measured_gpu_never_placed(engine):
    c = engine.choose([dev("small", total=8192, used=0, gpu="GTX 1650")], "huge", 12 * GB)
    assert c.device is None and "measured GPU" in c.reason


def test_cold_fit_counts_only_measured_eviction_and_keeps_fixed_90_percent(engine):
    d = dev("v", total=24576, used=12000, reclaimable_mb=4000)
    assert not engine.fit(d, 20 * GB)[0]
    assert engine.fit(d, 14 * GB)[0]
    with pytest.raises(PlacementError):
        engine.set_setting("memory_guard_percent", 95, "gpu", "v:0")
    d["vram_used_mb"] = 24576 * .9
    assert not engine.fit(d, GB)[0]


def test_04_spill_detected_unloaded_and_recorded(tmp_path):
    calls = []
    async def unload(host, name): calls.append((host, name))
    e = PlacementEngine(str(tmp_path / "e.db"), unload=unload)
    try:
        got = asyncio.run(e.inspect_spills(dev("v", loaded=[model("m", 10, vram=6)]), 65536))
        assert got == ["m"] and calls == [("v", "m")]
        row = e.conn.execute("SELECT model,num_ctx,reason FROM placement_not_fits").fetchone()
        assert tuple(row) == ("m", 65536, "partial CPU offload")
    finally: e.close()


def test_04_spill_free_tolerance():
    assert spill_free(model(vram=3.9), .03)
    assert not spill_free(model(vram=3.0), .03)


def test_05_loaded_copy_stays_and_queues_by_default(engine):
    warm = dev("v", loaded=[model()], queue_wait_s=2)
    cold = dev("s")
    choice = engine.choose([warm, cold], "m", 4 * GB)
    assert choice.device is warm and choice.action == "stay_queue"


def test_05_second_copy_when_queue_exceeds_load(engine):
    warm = dev("v", loaded=[model()], queue_wait_s=20)
    cold = dev("s")
    choice = engine.choose([warm, cold], "m", 4 * GB)
    assert choice.device is cold and choice.action == "second_copy" and "exceeds" in choice.reason


def test_05_second_copy_on_sustained_demand(engine):
    warm = dev("v", loaded=[model()], queue_wait_s=0)
    cold = dev("s")
    choice = engine.choose([warm, cold], "m", 4 * GB, demand_sustained=True)
    assert choice.device is cold and "demand sustained" in choice.reason


def test_06_residency_grows_is_bounded_and_hysteretic(engine):
    engine.set_setting("daily_pin_threshold_rph", 10.0)
    low = engine.residency_s("m")
    for _ in range(20): engine.record_usage("Hermes", "m")
    assert low < engine.residency_s("m") <= engine.setting("residency_max_s")
    d = dev("v")
    engine.note_loaded(d, "m")
    engine.now[0] += engine.setting("residency_max_s") + 1
    assert not engine.can_evict(d, "m", engine.setting("eviction_margin"))
    assert engine.can_evict(d, "m", engine.setting("eviction_margin") + .01)


def test_heavy_reservation_can_evict_after_minimum_but_never_a_pin(engine):
    d = dev("v")
    engine.note_loaded(d, "m")
    engine.now[0] += engine.setting("residency_min_s") + 1
    assert engine.can_evict(d, "m", 1.0, heavy_reservation=True)
    fleet_pins.add_pin(engine.conn, "v", 0, "m", kind="always", size_bytes=4 * GB,
                       vram_mb=24576, now=engine.now[0])
    assert not engine.can_evict(d, "m", 1.0, heavy_reservation=True)


def test_07_measured_loading_cost_controls_second_copy(engine):
    engine.record_usage("x", "m", host="s", load_ms=30_000)
    warm, cold = dev("v", loaded=[model()], queue_wait_s=20), dev("s")
    assert engine.choose([warm, cold], "m", 4 * GB).action == "stay_queue"


def test_08_rebalancer_bounds_moves_and_logs_every_decision(engine):
    engine.set_setting("daily_pin_threshold_rph", 9999.0)
    engine.set_setting("rebalance_max_moves", 1)
    for name in ("a", "b"):
        engine.record_usage("Hermes", name)
    ds = [dev("v", loaded=[model("a"), model("b")]), dev("s")]
    engine.rebalance(ds)
    assert engine.conn.execute("SELECT COUNT(*) FROM placement_decisions WHERE kind='rebalance'").fetchone()[0] >= 2


def test_08_hot_owner_goes_to_vulcan_and_lower_rate_model_to_sonic(engine):
    engine.set_setting("daily_pin_threshold_rph", 10.0)
    engine.set_setting("rebalance_max_moves", 2)
    for _ in range(20): engine.record_usage("Hermes", "qwen")
    for _ in range(5): engine.record_usage("Hermes", "glm")
    raider = dev("raider", gpu="RTX 4090", loaded=[model("qwen", 10), model("glm", 4)])
    vulcan = dev("vulcan-g1", slots=3)
    sonic = dev("sonic", slots=2)
    moves = engine.rebalance([raider, sonic, vulcan])
    assert any(m["model"] == "qwen" and m["host"] == "vulcan-g1" for m in moves)
    assert any(m["model"] == "glm" and m["host"] == "sonic" for m in moves)
    assert any(p["model"] == "qwen" and p["host"] == "vulcan-g1"
               for p in fleet_pins.active_pins(engine.conn, now=engine.now[0]))


def test_09_daily_pin_persists_across_rebalancer_cycles(engine):
    engine.set_setting("daily_pin_threshold_rph", 1.0)
    for _ in range(2): engine.record_usage("Hermes", "m")
    d = dev("v", loaded=[model()])
    engine.rebalance([d]); first = fleet_pins.active_pins(engine.conn)
    engine.rebalance([d]); second = fleet_pins.active_pins(engine.conn)
    assert len(first) == len(second) == 1 and first[0]["id"] == second[0]["id"] and first[0]["kind"] == "daily"


def test_09_daily_pin_released_when_gpu_unavailable(engine):
    fleet_pins.add_pin(engine.conn, "v", 0, "m", kind="daily", size_bytes=4 * GB,
                       vram_mb=24576, now=engine.now[0])
    engine.record_usage("Hermes", "m")
    engine.rebalance([dev("v", loaded=[model()], online=False)])
    assert fleet_pins.active_pins(engine.conn) == []


def test_10_always_pin_is_strict_and_survives_rebalance(engine):
    fleet_pins.add_pin(engine.conn, "v", 0, "m", kind="always", size_bytes=4 * GB, vram_mb=24576)
    with pytest.raises(PlacementError, match="pinned device unavailable.*draining"):
        engine.set_drain("v", True); engine.choose([dev("v")], "m", 4 * GB)
    engine.rebalance([dev("v", online=False)])
    assert len(fleet_pins.active_pins(engine.conn)) == 1


def test_11_bands_round_robin_and_move_up_only_when_blocked(engine):
    weak1 = dev("w1", gpu="RTX 3070")
    weak2 = dev("w2", gpu="RTX 3070")
    strong = dev("s", gpu="RTX 3090")
    assert [engine.choose([weak1, weak2, strong], "m", 2 * GB).device["host"] for _ in range(2)] == ["w1", "w2"]
    weak1["slow"], weak2["failing"] = True, True
    assert engine.choose([weak1, weak2, strong], "m", 2 * GB).device is strong


@pytest.mark.parametrize("field,reason", [("yielded", "yielded"), ("online", "offline")])
def test_12_explicit_pin_errors_name_reason(engine, field, reason):
    d = dev("v"); d[field] = False if field == "online" else True
    with pytest.raises(PlacementError, match=f"v:0 {reason}"):
        engine.choose([d], "m", 2 * GB, explicit_pin="v")


def test_13_breaker_trip_one_probe_and_restore(engine):
    for _ in range(3): engine.breaker_result("v", 0, False)
    assert engine.breaker_state("v", 0) == "open"
    engine.now[0] += engine.setting("breaker_cooldown_s") + 1
    assert engine.breaker_state("v", 0, claim_probe=True) == "probe"
    assert engine.breaker_state("v", 0, claim_probe=True) == "open"
    engine.breaker_result("v", 0, True)
    assert engine.breaker_state("v", 0) == "closed"


def test_abandoned_breaker_probe_expires(engine):
    for _ in range(3): engine.breaker_result("v", 0, False)
    engine.now[0] += engine.setting("breaker_cooldown_s") + 1
    assert engine.breaker_state("v", 0, claim_probe=True) == "probe"
    assert engine.breaker_state("v", 0) == "open"
    engine.now[0] += engine.setting("breaker_cooldown_s") + 1
    assert engine.breaker_state("v", 0, claim_probe=True) == "probe"


def test_background_plans_never_use_unclaimed_breaker_probe(engine):
    for _ in range(3):
        engine.breaker_result("v", 0, False)
    engine.now[0] += engine.setting("breaker_cooldown_s") + 1
    assert engine.breaker_state("v", 0) == "probe"
    choice = engine.choose([dev("v")], "m", 2 * GB)
    assert choice.device is None and "tripped" in choice.reason
    engine.record_usage("Hermes", "m", now=engine.now[0])
    engine.record_usage("Hermes", "m", now=engine.now[0] + 1)
    inventory = dev("v", inventory=[{"name": "m", "size": 2 * GB}])
    assert engine.expected_preloads([inventory]) == []
    assert engine.rebalance([inventory]) == []
    assert engine.breaker_state("v", 0) == "probe"


def test_measured_host_history_produces_slow_and_failing(engine):
    engine.conn.execute("CREATE TABLE events(id INTEGER PRIMARY KEY, ts REAL, ts_iso TEXT, kind TEXT, chosen_upstream TEXT, status INTEGER, duration_ms REAL)")
    assert engine.performance_flags("v")["latency_ms"] is None
    for _ in range(3):
        engine.breaker_result("breaker-only", 0, False)
    assert engine.performance_flags("breaker-only")["failing"] is True
    for i in range(3):
        engine.conn.execute("INSERT INTO events(ts,ts_iso,kind,chosen_upstream,status,duration_ms) VALUES(?,?,?,?,?,?)",
                            (engine.now[0] + i, "", "request", "v", 200, 40000))
    assert engine.performance_flags("v")["slow"] is True
    for i in range(3):
        engine.conn.execute("INSERT INTO events(ts,ts_iso,kind,chosen_upstream,status,duration_ms) VALUES(?,?,?,?,?,?)",
                            (engine.now[0] + i + 3, "", "request", "v", 502, None))
    assert engine.performance_flags("v")["failing"] is True


def test_14_preload_uses_usage_and_respects_fit(engine):
    future = engine.now[0] + engine.setting("preload_lead_min") * 60
    engine.record_usage("Hermes", "m", now=future)
    engine.record_usage("Hermes", "m", now=future + 1)
    source = dev("source", loaded=[model(gb=10)], yielded=True)
    small = dev("small", total=8192, used=0, gpu="GTX 1650")
    big = dev("big", total=24576, used=0, inventory=[{"name": "m", "size": 10 * GB}])
    rows = engine.expected_preloads([source, small, big])
    assert len(rows) == 1 and rows[0]["device"]["host"] == big["host"]


def test_preload_requires_inventory_on_chosen_host(engine):
    future = engine.now[0] + engine.setting("preload_lead_min") * 60
    engine.record_usage("Hermes", "m", now=future)
    engine.record_usage("Hermes", "m", now=future + 1)
    missing = dev("small", total=8192, used=0, gpu="GTX 1650", inventory=[])
    present = dev("large", total=24576, used=0, inventory=[{"name": "m", "size": 2 * GB}])
    rows = engine.expected_preloads([missing, present])
    assert len(rows) == 1 and rows[0]["device"]["host"] == "large"


def test_cold_inventory_preload_obeys_wizard_switch_lead_and_context(engine):
    d = dev("v", total=8192, used=0, inventory=[{"name": "m", "size": 2 * GB}], num_parallel=2)
    engine.record_usage("Hermes", "m", now=engine.now[0] + 300, num_ctx=131072)
    engine.record_usage("Hermes", "m", now=engine.now[0] + 301, num_ctx=131072)
    engine.set_setting("usage_preload", False)
    assert engine.expected_preloads([d]) == []
    engine.set_setting("usage_preload", True)
    engine.set_setting("preload_lead_time", 5)
    assert engine.expected_preloads([d]) == []  # measured free cannot hold 128k x 2 KV
    d["vram_total_mb"] = 24576
    assert len(engine.expected_preloads([d])) == 1


def test_15_drain_is_persisted_and_blocks_new_routes(engine):
    engine.set_drain("v", True)
    assert engine.draining("v")
    assert engine.choose([dev("v")], "m", GB).action == "hold"
    same_db = engine.db_path
    other = PlacementEngine(same_db)
    try: assert other.draining("v")
    finally: other.close()


def test_16_memory_guard_lru_never_touches_pins(tmp_path):
    calls = []
    async def unload(host, name): calls.append(name)
    e = PlacementEngine(str(tmp_path / "e.db"), unload=unload)
    try:
        fleet_pins.add_pin(e.conn, "v", 0, "p", size_bytes=2 * GB, vram_mb=24576)
        e.set_setting("mem_guard_free_mb", 4000.0, "gpu", "v:0")
        d = dev("v", used=23000, loaded=[model("p", 2, last_used_at=1), model("old", 3, last_used_at=2)])
        assert asyncio.run(e.memory_guard(d)) == ["old"] and calls == ["old"]
    finally: e.close()


def test_17_settings_api_typed_persisted_and_scoped(tmp_path):
    e = PlacementEngine(str(tmp_path / "e.db"))
    app = FastAPI(); install_routes(app, e, {})
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
            assert (await c.post("/fleet/placement/settings", json={"key": "heavy_wait_s", "value": 175})).status_code == 200
            bad = await c.post("/fleet/placement/settings", json={"key": "drain", "value": "yes", "scope": "machine", "target": "v"})
            assert bad.status_code == 400
            got = await c.get("/fleet/placement/settings")
            return got.json()
    try:
        got = asyncio.run(run())
        assert e.setting("heavy_wait_s") == 175 and any(x["key"] == "heavy_wait_s" for x in got["settings"])
    finally: e.close()
