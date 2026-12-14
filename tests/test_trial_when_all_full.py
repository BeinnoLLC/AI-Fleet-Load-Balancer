"""A broken-circuit host with free slots is taken when every healthy capable host is full (02:55 shed)."""
import time

import fleet_lb
from tests.test_routing_review_fixes import K, SMALL, host, plan, legacy_pc, controller

S, G0, G1, R = "http://sonic:11435", "http://vulcan-g0:11444", "http://vulcan-g1:11445", "http://raider:11434"
MV = "http://medianet-vm.tunnel.fleet:11434"


def shed_fleet():
    """The production shed: medianet-vm circuit open, raider yielded, sonic failed this request and
    full, vulcan-g0 full, vulcan-g1 half_open with 3 idle slots."""
    return [controller([legacy_pc(1), legacy_pc(6)]),
            host("raider", 11434, "RTX 4090", 24, 3, is_self=True),
            host("sonic", 11435, "RTX 3080", 10, 2),
            host("vulcan-g0", 11444, "RTX 3090", 24, 2),
            host("vulcan-g1", 11445, "RTX 3090", 24, 3, circuit="half_open")]


def shed_plan(counts=None):
    excluded = {MV: "circuit open (recent failures)", R: "yielded to its user (user active)",
                S: "already failed this request"}
    return plan(shed_fleet(), None, counts=counts or {S: 2, G0: 2}, excluded=excluded)


def test_light_request_goes_to_half_open_host_with_free_slots_instead_of_shedding():
    p = shed_plan()
    urls = [u for u, _ in p.choices]
    assert G1 in urls, p.why()
    assert "last-resort trial" in p.report[G1]["reason"]
    assert S not in urls and R not in urls                       # failed this request / yielded: never
    assert urls.index(G1) > urls.index(G0)                       # healthy hosts keep priority
    assert urls.index(G1) < urls.index(MV)                       # half_open before a circuit still in back-off


def test_admission_queue_grants_the_idle_half_open_host_immediately():
    import asyncio
    counts = {S: 2, G0: 2}
    caps = {G0: 2, G1: 3, MV: 2}

    async def go():
        q = fleet_lb.AdmissionQueue(lambda: counts, lambda u: caps.get(u, 1), lambda u: time.monotonic(),
                                    lambda u, t: None)
        p = shed_plan(counts)
        granted = await asyncio.wait_for(q.acquire_any(G0, lambda: shed_plan(counts).choices, timeout=2.0), 3.0)
        return p, granted

    p, granted = asyncio.run(go())
    assert granted[0] == G1, p.why()


def test_full_half_open_host_is_never_waited_on():
    p = shed_plan({S: 2, G0: 2, G1: 3})
    assert G1 not in [u for u, _ in p.choices]


def test_soft_cooldown_host_with_free_slots_is_also_a_trial_when_others_are_full():
    rows = [host("vulcan-g0", 11444, "RTX 3090", 24, 2), host("vulcan-g1", 11445, "RTX 3090", 24, 3)]
    p = plan(rows, None, counts={G0: 2}, excluded={G1: "cooling down after an upstream error"})
    assert [u for u, _ in p.choices] == [G0, G1]
    p = plan(rows, None, counts={G0: 1}, excluded={G1: "cooling down after an upstream error"})
    assert [u for u, _ in p.choices] == [G0]                     # a healthy free host: no trial
