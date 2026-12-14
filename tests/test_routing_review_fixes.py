"""Routing review fixes: eligible primaries only, broken circuits never waited on, honest legacy
Medianet inventory, tunnel serving viability, one plan per waiter per dispatch, conservative caps."""
import asyncio
import os
import time
from types import SimpleNamespace

import pytest

import device_tests as dt
import fleet_admission as fa
import fleet_lb
import ollama_front
from tests.test_placement import mk

GLM, SMALL = "glm-4.7-flash:latest", "qwen3:0.6b"
K = {"enabled": True, "cold_s_per_gb": 2.0, "hot_c": 83.0, "self_reserve": 1, "default_hold_s": 30.0,
     "pc_slots": 1, "accept_legacy": True}
CARD = {"name": "RTX 3060", "memory_total_mb": 12288, "memory_used_mb": 300, "temperature_c": 45}


def host(name, port, gpu, vram_gb, cap, models=(GLM, SMALL), **extra):
    return {"name": name, "url": f"http://{name}:{port}", "online": True, "gpu_name": gpu, "vram_total_mb": vram_gb * 1024,
            "cap": cap, "models": [{"name": m, "digest": "d", "size": 1} for m in models],
            "model_inventory_status": "verified", "model_inventory_at": time.time(), "model_inventory_source": "own_ollama", **extra}


def fleet(**sonic):
    return [host("sonic", 11435, "RTX 3080", 10, 2, **sonic), host("vulcan-g0", 11444, "RTX 3090", 24, 2),
            host("vulcan-g1", 11445, "RTX 3090", 24, 3), host("raider", 11434, "RTX 4090", 24, 3, is_self=True)]


def plan(rows, primary, counts=None, model=SMALL, size=0.5, excluded=None, **kw):
    return fa.plan(rows, model=model, primary=primary, tier="heavy" if "glm" in model else "light", size_gb=size,
                   counts=counts or {}, loaded=set(), excluded=excluded or {}, remaining_s=20.0, hermes=False, k=K, **kw)


S, G0, G1, R = "http://sonic:11435", "http://vulcan-g0:11444", "http://vulcan-g1:11445", "http://raider:11434"


# ---- blocker 2: the scheduler's pick is preferred only while it is itself eligible
@pytest.mark.parametrize("sonic,excluded,why", [
    ({"online": False}, {}, "offline"),
    ({"leased": True}, {}, "leased"),
    ({"temp": 90}, {}, "hot"),
    ({"circuit": "half_open"}, {}, "circuit half_open"),
    ({"circuit": "open"}, {}, "circuit open"),
    ({}, {S: "already failed this request"}, "already failed"),
    ({"max_model_gb": 0.1}, {}, "too small"),
])
def test_ineligible_primary_is_never_a_choice(sonic, excluded, why):
    p = plan(fleet(**sonic), S, excluded=excluded)
    urls = [u for u, _ in p.choices]
    assert S not in urls and urls, p.why()
    assert why in p.report[S]["reason"]


def test_primary_missing_from_snapshot_is_not_invented():
    p = plan(fleet(), "http://sonic:11435/")       # trailing-slash key the snapshot does not use
    assert [u for u, _ in p.choices].count(S) == 1
    assert "http://sonic:11435/" not in [u for u, _ in p.choices]


def test_declared_inventory_without_the_model_disqualifies_a_remote_primary():
    p = plan(fleet(models=(GLM,)), S)
    assert S not in [u for u, _ in p.choices]


# ---- live finding A: half_open / down hosts are never the waited-on target
def test_half_open_host_never_waited_on_while_others_exist():
    rows = fleet()
    rows[2]["circuit"] = "half_open"                     # vulcan-g1
    counts = {S: 2, G0: 2, G1: 3}                        # everyone busy, vulcan-g1 too
    p = plan(rows, G1, counts=counts)
    assert G1 not in [u for u, _ in p.choices] and G1 not in p.candidates
    assert "circuit half_open" in p.report[G1]["reason"]
    # With free slots it is taken last as a trial rather than shedding (tests/test_trial_when_all_full.py),
    # but it is still never a waited-on candidate.
    p = plan(rows, G1, counts={S: 2, G0: 2})
    assert [u for u, _ in p.choices][-1] == G1 and G1 not in p.candidates


def test_broken_circuit_is_only_a_last_resort_trial():
    rows = [host("vulcan-g1", 11445, "RTX 3090", 24, 3, circuit="half_open")]
    p = plan(rows, G1)
    assert p.choices == [(G1, 3)] and "last-resort trial" in p.report[G1]["reason"]


# ---- should-fix: controller capacity is its PCs, never the scheduler's primary_cap
def legacy_pc(i, **kw):
    return {"name": f"medianet{i}", "online": True, "ollama_ok": True, "status": "approved",
            "models": [{"name": SMALL}], "gpus": [dict(CARD)], **kw}


def controller(members, **kw):
    return {"name": "medianet-vm", "url": "http://medianet-vm.tunnel.fleet:11434", "online": True, "cap": 9,
            "members": members, "models": [{"name": SMALL}], **kw}


def test_controller_capacity_is_member_slots_not_primary_cap():
    rows = [controller([legacy_pc(1), legacy_pc(2)])]
    p = plan(rows, rows[0]["url"], primary_cap=5)
    assert p.report[rows[0]["url"]]["cap"] == 2


# ---- should-fix: _fits uses free VRAM unless the model is resident
def test_fits_uses_free_memory():
    busy = {"name": "RTX 3070", "memory_total_mb": 8192, "memory_used_mb": 7000, "temperature_c": 40}
    assert fa._fits([busy], 2.0, 83)[0] is None
    assert fa._fits([busy], 2.0, 83, resident=True)[0] is busy
    assert fa._fits([dict(busy, memory_used_mb=0)], 2.0, 83)[0] is not None


# ---- live finding B: honest legacy controller inventory
def test_legacy_controller_pc_lists_are_routable_and_labelled():
    slots, pcs, skipped = fa.controller_members([legacy_pc(1), legacy_pc(2), legacy_pc(3, online=False)], SMALL, 0.5, K)
    assert slots == 2 and {p["routing"] for p in pcs} == {"controller_legacy"}
    assert skipped == {"medianet3": "offline"}
    p = plan([controller([legacy_pc(1)])], None)
    assert p.choices and "(reported by controller)" in p.report["http://medianet-vm.tunnel.fleet:11434"]["pcs"]["eligible"][0]


def test_legacy_acceptance_can_be_switched_off():
    slots, _, skipped = fa.controller_members([legacy_pc(1)], SMALL, 0.5, {**K, "accept_legacy": False})
    assert slots == 0 and "not accepted" in skipped["medianet1"]


def test_aggregate_only_without_any_per_pc_list_and_empty_list_means_none():
    bare = {"name": "medianet1", "online": True, "ollama_ok": True, "gpus": [dict(CARD)]}
    slots, pcs, _ = fa.controller_members([bare], SMALL, 0.5, K, aggregate=[{"name": SMALL}])
    assert slots == 1 and pcs[0]["routing"] == "controller_aggregate"
    slots, _, skipped = fa.controller_members([dict(bare, models=[])], SMALL, 0.5, K, aggregate=[{"name": SMALL}])
    assert slots == 0 and "no models" in skipped["medianet1"]
    slots, _, skipped = fa.controller_members([bare], SMALL, 0.5, K, aggregate=None)
    assert slots == 0 and skipped["medianet1"] == "no model list from controller or agent"


def test_provenance_wins_and_fails_closed():
    own = legacy_pc(1, model_inventory_source="own_ollama", model_inventory_status="verified", models=[{"name": GLM}])
    assert fa.controller_members([own], SMALL, 0.5, K)[0] == 0          # own list wins over anything reported
    half = legacy_pc(2, model_inventory_status="verified")              # provenance keys, no source: fail closed
    assert fa.controller_members([half], SMALL, 0.5, K)[0] == 0
    routed = legacy_pc(3, model_inventory_routing="blocked")
    assert fa.controller_members([routed], SMALL, 0.5, K)[2]["medianet3"] == "inventory blocked"


def _site_inventory(nodes, frame_models=None):
    sessions = {"site": SimpleNamespace(state_received_monotonic=time.monotonic(),
                                        state={"nodes": nodes, "models": frame_models})}
    return dt.inventory([], {"sites": [{"name": "site", "online": True, "pcs": nodes}]}, sessions)["devices"]


def test_dashboard_rows_for_legacy_pcs(monkeypatch):
    d = _site_inventory([legacy_pc(1)])[1]
    assert d["model_inventory_status"] == "reported" and d["models_collected"] is False
    assert [m["name"] for m in d["models"]] == [SMALL]
    assert d["model_inventory_source"] == "controller_legacy"
    assert d["model_inventory_label"] == "Reported by controller, not verified by agent"
    bare = {"name": "medianet2", "online": True, "ollama_ok": True}
    d = _site_inventory([bare], {SMALL: {"name": SMALL}})[1]
    assert d["model_inventory_source"] == "controller_aggregate" and [m["name"] for m in d["models"]] == [SMALL]
    monkeypatch.setenv("FLEET_ACCEPT_LEGACY_CONTROLLER_INVENTORY", "0")
    d = _site_inventory([legacy_pc(1)])[1]
    assert d["model_inventory_status"] == "unverified" and d["models"] == []


def test_device_candidates_count_legacy_pcs_with_the_same_rule():
    m, path = mk({}, {SMALL: 0.5})
    try:
        members = [legacy_pc(i) for i in range(1, 4)] + [legacy_pc(4, model_inventory_routing="blocked")]
        assert m.ingest_sample("sonic", [], [{"name": SMALL}], members=members)
        row = next(d for d in m.device_candidates(SMALL) if d["name"] == "sonic")
        assert row["controller"] and row["slots"] == 3
    finally:
        os.unlink(path)


def test_tunnel_hosts_use_tunnel_freshness_not_tcp():
    m, path = mk({}, {})
    try:
        now = time.time()
        m.state["medianet-vm"] = {"url": "http://medianet-vm.tunnel.fleet:11434", "ts": now - 2}
        m.state["gone-vm"] = {"url": "http://gone-vm.tunnel.fleet:11434", "ts": now - 120}
        left = m._tunnel_serving([("medianet-vm", "http://medianet-vm.tunnel.fleet:11434"),
                                  ("gone-vm", "http://gone-vm.tunnel.fleet:11434"),
                                  ("sonic", "http://sonic:11435")], now)
        assert left == [("sonic", "http://sonic:11435")]
        assert m._serve_probe_ok("http://medianet-vm.tunnel.fleet:11434", now)
        assert not m._serve_probe_ok("http://gone-vm.tunnel.fleet:11434", now)
    finally:
        os.unlink(path)


# ---- should-fix: one plan per waiter per dispatch; a broken planner grants nothing
def _queue(counts, cap=1):
    return fleet_lb.AdmissionQueue(lambda: counts, lambda u: cap, lambda u: time.monotonic(), lambda u, t: None)


def test_dispatch_plans_each_waiter_once():
    async def go():
        counts = {"a": 1, "b": 1}
        q = _queue(counts)
        calls = []

        def choices(tag):
            def f():
                calls.append(tag)
                return [("a", 1), ("b", 1)]
            return f
        tasks = [asyncio.ensure_future(q.acquire_any("a", choices(i), timeout=2)) for i in range(5)]
        await asyncio.sleep(0.05)
        calls.clear()
        counts["a"] = counts["b"] = 0
        q.dispatch()
        assert sorted(calls) == [0, 1, 2, 3, 4]          # not O(waiters^2)
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    asyncio.run(go())


def test_broken_planner_grants_nothing_and_try_now_books_a_free_slot():
    async def go():
        q = _queue({"a": 0})

        def boom():
            raise RuntimeError("planner bug")
        with pytest.raises(fleet_lb.QueueTimeout):
            await q.acquire_any("a", boom, timeout=0.2)
        got = q.try_now([("a", 1)])
        assert got and got[0] == "a"
        assert _queue({"a": 1}).try_now([("a", 1)]) is None
    asyncio.run(go())


# ---- should-fix: a remote host with no declared capacity gets a conservative default
def test_remote_host_without_capacity_gets_conservative_default(monkeypatch):
    class G:
        state = {"sonic": {"url": "http://sonic:11435"}, "raider": {"url": "http://raider:11434", "is_self": True}}

        def host_cfg(self, u):
            return {}
    assert ollama_front._target_cap_info(G(), "http://sonic:11435") == (1, "remote default (FLEET_REMOTE_DEFAULT_SLOTS)")
    monkeypatch.setenv("FLEET_REMOTE_DEFAULT_SLOTS", "2")
    assert ollama_front._target_cap_info(G(), "http://sonic:11435")[0] == 2
    assert ollama_front._target_cap_info(G(), "http://raider:11434")[1] == "front default"
