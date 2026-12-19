"""Fleet-wide admission: free capacity anywhere beats waiting on the warm host."""
import asyncio
import time

import pytest

import fleet_admission as fa
import fleet_lb
import ollama_front

GLM, SMALL = "glm-4.7-flash:latest", "qwen3:0.6b"
K = {"enabled": True, "cold_s_per_gb": 2.0, "hot_c": 83.0, "self_reserve": 1, "default_hold_s": 30.0, "pc_slots": 1}


def host(name, port, gpu, vram_gb, cap, models=(GLM, SMALL), **extra):
    now = time.time()
    return {"name": name, "url": f"http://{name}:{port}", "online": True, "gpu_name": gpu, "vram_total_mb": vram_gb * 1024,
            "cap": cap, "models": [{"name": m, "digest": "d", "size": 1} for m in models],
            "model_inventory_status": "verified", "model_inventory_at": now, "model_inventory_source": "own_ollama", **extra}


def fleet():
    return [host("sonic", 11435, "RTX 3080", 10, 2), host("vulcan-g0", 11444, "RTX 3090", 24, 2),
            host("vulcan-g1", 11445, "RTX 3090", 24, 3), host("raider", 11434, "RTX 4090", 24, 3, is_self=True)]


def url(name, rows):
    return next(r["url"] for r in rows if r["name"] == name)


def plan(rows, model, primary, counts, size, tier=None, hermes=False, remaining=20.0, **kw):
    tier = tier or ("heavy" if "glm" in model else "light")
    return fa.plan(rows, model=model, primary=url(primary, rows) if "//" not in primary else primary, tier=tier,
                   size_gb=size, counts=counts, loaded=set(), excluded={}, remaining_s=remaining, hermes=hermes, k=K, **kw)


@pytest.mark.parametrize("model,size", [(GLM, 19.0), (SMALL, 0.5)])
def test_warm_host_full_routes_to_free_capable_host(model, size):
    rows = fleet()
    counts = {url("sonic", rows): 2}
    p = plan(rows, model, "sonic", counts, size)
    urls = [u for u, _ in p.choices]
    assert urls[0] == url("sonic", rows)                     # warm first choice still listed (it may free up)
    assert url("vulcan-g0", rows) in urls and url("vulcan-g1", rows) in urls
    assert url("raider", rows) not in urls                   # free Vulcan slots exist
    q = fleet_lb.AdmissionQueue(lambda: counts, lambda u: 0, lambda u: counts.__setitem__(u, counts.get(u, 0) + 1) or 1.0, lambda u, t: None)

    async def go():
        return await q.acquire_any(url("sonic", rows), lambda: plan(rows, model, "sonic", counts, size).choices, timeout=0.5)
    granted, _ = asyncio.run(go())
    assert granted == url("vulcan-g0", rows)                  # weakest free band, no 503


def test_cold_host_held_back_only_while_warm_wait_is_short():
    rows = fleet()
    counts = {url("sonic", rows): 2}
    # Warm Sonic should free within 5 s and a cold glm load costs ~38 s with a long window: wait for warm.
    p = plan(rows, GLM, "sonic", counts, 19.0, remaining=90.0, hold={url("sonic", rows): 5.0})
    assert [u for u, _ in p.choices] == [url("sonic", rows)]
    assert "free but cold" in p.report[url("vulcan-g0", rows)]["reason"]
    # Same wait but only 3 s left in the window: take the cold host instead of shedding.
    p = plan(rows, GLM, "sonic", counts, 19.0, remaining=3.0, hold={url("sonic", rows): 5.0})
    assert url("vulcan-g0", rows) in [u for u, _ in p.choices]


def test_all_full_queues_and_takes_first_slot_freed_anywhere():
    rows = fleet()[:3]
    counts = {url("sonic", rows): 2, url("vulcan-g0", rows): 2, url("vulcan-g1", rows): 3}
    booked = []
    q = fleet_lb.AdmissionQueue(lambda: dict(counts), lambda u: 0,
                                lambda u: (counts.__setitem__(u, counts.get(u, 0) + 1), booked.append(u))[1] or 1.0,
                                lambda u, t: None)

    async def go():
        task = asyncio.ensure_future(q.acquire_any(url("sonic", rows), lambda: plan(rows, SMALL, "sonic", counts, 0.5).choices, timeout=5))
        await asyncio.sleep(0.05)
        assert not task.done() and q.depth() == 1               # everything full: queued, not shed
        counts[url("vulcan-g1", rows)] = 2                      # a slot frees on a DIFFERENT host
        q.dispatch()
        return await asyncio.wait_for(task, 1)
    granted, _ = asyncio.run(go())
    assert granted == url("vulcan-g1", rows) and booked == [granted]


def test_all_full_whole_window_sheds_with_per_host_reasons():
    rows = fleet() + [host("medianet-vm", 11434, None, 0, 1, members=[
        {"name": "medianet3", "online": False, "gpus": []},
        {"name": "medianet5", "online": True, "ollama_ok": True, "model_inventory_routing": "blocked", "models": [], "gpus": []}])]
    counts = {url("sonic", rows): 2, url("vulcan-g0", rows): 2, url("vulcan-g1", rows): 3, url("raider", rows): 3}
    q = fleet_lb.AdmissionQueue(lambda: counts, lambda u: 0, lambda u: 1.0, lambda u, t: None)
    seen = {}

    def choose():
        seen["p"] = plan(rows, GLM, "sonic", counts, 19.0)
        return seen["p"].choices

    async def go():
        await q.acquire_any(url("sonic", rows), choose, timeout=0.3)
    with pytest.raises(fleet_lb.QueueTimeout):
        asyncio.run(go())
    why = seen["p"].why()
    assert "sonic: full 2/2" in why and "vulcan-g0: full 2/2" in why and "vulcan-g1: full 3/3" in why
    assert "raider: full 3/2 (+1 kept for Hermes)" in why
    assert "medianet3: offline" in why and "medianet5: inventory blocked" in why
    assert fa.scores(seen["p"])["sonic"]["cap"] == 2


def test_pinned_device_stays_strict():
    rows = fleet()
    counts = {url("sonic", rows): 2}
    q = fleet_lb.AdmissionQueue(lambda: counts, lambda u: 2, lambda u: 1.0, lambda u, t: None)

    async def go():
        await q.acquire(url("sonic", rows), timeout=0.2)   # the single-host path pins use
    with pytest.raises(fleet_lb.QueueTimeout):
        asyncio.run(go())
    # A real pinned request through the hub is covered end to end by
    # tests/test_fleet_admission_e2e.py::test_pinned_test_request_stays_on_its_host.


def test_raider_used_last_for_glm_and_last_resort_for_light():
    rows = fleet()
    r = url("raider", rows)
    some_free = {url("sonic", rows): 2, url("vulcan-g0", rows): 2}
    assert r not in [u for u, _ in plan(rows, GLM, "sonic", some_free, 19.0).choices]
    # Raider chosen first by the old scheduler still waits behind a free Vulcan slot.
    assert r not in [u for u, _ in plan(rows, GLM, "raider", some_free, 19.0).choices]
    all_full = {url("sonic", rows): 2, url("vulcan-g0", rows): 2, url("vulcan-g1", rows): 3}
    choices = dict(plan(rows, GLM, "sonic", all_full, 19.0).choices)
    assert choices[r] == 2                                     # heavy may use Raider, keeping 1 slot for Hermes
    assert dict(plan(rows, GLM, "sonic", all_full, 19.0, hermes=True).choices)[r] == 3
    # Light work: Raider is the LAST resort (Hazem, 2026-12-14), never "never": not while the request
    # has only just queued, but taken after the normal queue wait instead of a 503, still keeping the
    # Hermes slot.
    light = plan(rows, SMALL, "sonic", all_full, 0.5, waited_s=0.0)
    assert r not in [u for u, _ in light.choices]
    assert light.report[r]["reason"].startswith("reserved: last resort for light work")
    late = plan(rows, SMALL, "sonic", all_full, 0.5, waited_s=16.0)
    assert [u for u, _ in late.choices][-1] == r and dict(late.choices)[r] == 2
    assert "light last resort" in late.report[r]["reason"]
    assert r in [u for u, _ in plan(rows, SMALL, "sonic", all_full, 0.5, remaining=0.5).choices]   # window ending
    # A free Vulcan slot always wins over Raider for light work, however long it waited.
    assert r not in [u for u, _ in plan(rows, SMALL, "sonic", some_free, 0.5, waited_s=60.0).choices]
    # Raider's own user yield stays a hard stop.
    yielded = [dict(x, yielded=True) if x["name"] == "raider" else x for x in rows]
    assert r not in [u for u, _ in plan(yielded, SMALL, "sonic", all_full, 0.5, waited_s=60.0).choices]


def test_inventory_gate_and_fit_are_model_agnostic():
    rows = fleet()
    rows[1]["models"] = [{"name": GLM}]                       # vulcan-g0 lacks the small model
    rows[2]["model_inventory_at"] = time.time() - 999          # vulcan-g1 list is stale
    rows[0]["max_model_gb"] = 10                               # sonic cannot hold glm
    p = plan(rows, SMALL, "raider", {}, 0.5)
    assert p.report[rows[1]["url"]]["reason"] == "model not on its verified inventory"
    assert p.report[rows[2]["url"]]["reason"] == "model not on its verified inventory"
    assert p.choices[0][0] == rows[0]["url"]
    assert "too small for 19 GB" in plan(rows, GLM, "raider", {}, 19.0).report[rows[0]["url"]]["reason"]


def medianet(*pcs):
    return host("medianet-vm", 11434, None, 0, 0, members=list(pcs), models=[], tunnel=True)


def pc(name, routing="verified", models=(SMALL,), vram_gb=8, **extra):
    return {"name": name, "online": True, "ollama_ok": True, "status": "approved", "model_inventory_routing": routing,
            "routable_models": [{"name": m} for m in models] if routing != "blocked" else [],
            "gpus": [{"name": "NVIDIA GeForce RTX 3070", "memory_total_mb": vram_gb * 1024, "temperature_c": 50}], **extra}


def test_free_verified_medianet_pc_is_picked_for_light_model_before_sonic():
    rows = [medianet(pc("medianet1"), pc("medianet2", routing="stale_grace"), pc("medianet3", yielded=True))] + fleet()
    mv = url("medianet-vm", rows)
    p = plan(rows, SMALL, "vulcan-g1", {url("vulcan-g1", rows): 3}, 0.5)
    urls = [u for u, _ in p.choices]
    assert urls.index(mv) < urls.index(url("sonic", rows))     # weakest band first
    assert dict(p.choices)[mv] == 2                           # verified + stale_grace PCs, 1 slot each
    assert p.report[mv]["pcs"]["skipped"] == {"medianet3": "yielded to its user"}
    q = fleet_lb.AdmissionQueue(lambda: {url("vulcan-g1", rows): 3}, lambda u: 0, lambda u: 1.0, lambda u, t: None)
    granted, _ = asyncio.run(q.acquire_any(url("vulcan-g1", rows), lambda: p.choices, timeout=0.2))
    assert granted == mv
    # glm does not fit an 8 GB PC: the controller is not a candidate for it.
    big = [medianet(pc("medianet1", models=(SMALL, GLM)))] + fleet()
    assert "medianet1: 19.0 GB model over the 6 GB cafe PC limit" in plan(big, GLM, "sonic", {}, 19.0).report[mv]["reason"]


def test_blocked_medianet_pc_is_skipped_and_never_counted():
    rows = [medianet(pc("medianet4", routing="blocked"), pc("medianet11", online=False))] + fleet()
    p = plan(rows, SMALL, "sonic", {}, 0.5)
    mv = url("medianet-vm", rows)
    assert mv not in [u for u, _ in p.choices]
    assert p.report[mv]["reason"] == "no Medianet PC can take it (medianet4: inventory blocked, medianet11: offline)"
    one_ok = [medianet(pc("medianet4", routing="blocked"), pc("medianet6"))] + fleet()
    assert dict(plan(one_ok, SMALL, "sonic", {url("sonic", one_ok): 2}, 0.5).choices)[mv] == 1


def test_capacity_reads_slots_then_reported_num_parallel():
    class G:
        def __init__(self, slots):
            self.slots = slots
            self.state = {"sonic": {"url": "http://sonic:11435", "num_parallel": 2}}

        def host_cfg(self, u):
            return {"slots": self.slots} if self.slots else {}
    assert ollama_front._target_cap_info(G(None), "http://sonic:11435") == (2, "reported OLLAMA_NUM_PARALLEL")
    assert ollama_front._target_cap_info(G(3), "http://sonic:11435") == (3, "fleet_hosts slots")


def test_slot_hold_estimate_and_num_parallel_report(monkeypatch, tmp_path):
    import gpu_monitor
    monkeypatch.setenv("OLLAMA_NUM_PARALLEL", "2")
    monkeypatch.delenv("FLEET_NUM_PARALLEL", raising=False)
    assert gpu_monitor.reported_num_parallel() == 2
    hosts = tmp_path / "h.json"
    hosts.write_text("[]")
    mon = gpu_monitor.FleetMonitor(str(hosts))
    tok = mon.begin_request("http://a")
    assert mon.oldest_booking_age("http://a") >= 0
    mon.end_request("http://a", tok)
    assert mon.hold_estimate("http://a") < 5 and mon.hold_estimate("http://b", 30.0) == 30.0
def test_dynamic_capacity_uses_live_gpu_pressure_and_reported_ceiling(monkeypatch):
    monkeypatch.setenv("FLEET_DYNAMIC_CONCURRENCY", "1")

    class G:
        state = {"sonic": {"url": "http://sonic:11435", "reachable": True,
                           "gpus": [{"memory_total_mb": 24576, "memory_used_mb": 4096,
                                     "utilization_pct": 20, "temperature_c": 55},
                                    {"memory_total_mb": 24576, "memory_used_mb": 4096,
                                     "utilization_pct": 25, "temperature_c": 60}],
                           "num_parallel": 3}}

        def host_cfg(self, url):
            return {"slots": 1, "capacity_mode": "auto"}

    slots, source = ollama_front._target_cap_info(G(), "http://sonic:11435")
    assert (slots, source) == (3, "dynamic GPU capacity")
    G.state["sonic"]["gpus"][0]["temperature_c"] = 90
    slots, source = ollama_front._target_cap_info(G(), "http://sonic:11435")
    assert (slots, source) == (3, "dynamic GPU capacity")  # the cool GPU keeps its parallel capacity
    G.state["sonic"]["gpus"][1]["temperature_c"] = 91
    assert ollama_front._target_cap_info(G(), "http://sonic:11435") == (0, "dynamic GPU capacity")
    fixed = G()
    fixed.host_cfg = lambda url: {"slots": 1, "capacity_mode": "fixed"}
    assert ollama_front._target_cap_info(fixed, "http://sonic:11435") == (1, "fleet_hosts fixed slots")


def test_heavy_model_can_use_one_slot_per_usable_gpu():
    rows = [host("vulcan", 11444, "RTX 3090", 24, 6,
                 gpus=[{"memory_total_mb": 24576, "memory_used_mb": 2048, "temperature_c": 50},
                       {"memory_total_mb": 24576, "memory_used_mb": 2048, "temperature_c": 50}])]
    p = fa.plan(rows, model=GLM, primary=None, tier="heavy", size_gb=19.0, counts={}, loaded=set(),
                excluded={}, remaining_s=20.0, hermes=False, k={**K, "heavy_one_gb": 12.0})
    assert p.choices and p.choices[0][1] == 2
