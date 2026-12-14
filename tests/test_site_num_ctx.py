"""Site (per-PC) fits use a context window that fits the card instead of a forced 64k.

02:55 production: a /v1 qwen3:1.7b request skipped every GTX 1650 ("2.4 GB free of 4 GB,
needs 3.1 GB") and the front would have forwarded num_ctx 65536 anyway. Now the window is the
largest in [FLEET_SITE_NUM_CTX_MIN, default] that every fitting PC holds (the floor), and that same
window is forwarded. Single hosts keep the old behaviour.
"""
import asyncio

import fleet_admission as fa
import ollama_front
from tests import inproc_front as F
from tests.test_routing_review_fixes import K

M17, SIZE17 = "qwen3:1.7b", 1.36
ADJ = {"want": 65536, "min": 4096, "adjust": True}


def pc(i, total_mb, free_gb, models=(M17,), **kw):
    return {"name": f"medianet{i}", "online": True, "ollama_ok": True, "status": "approved",
            "models": [{"name": m} for m in models], **kw,
            "gpus": [{"name": "GTX 1650" if total_mb < 5000 else "RTX 3070", "memory_total_mb": total_mb,
                      "memory_used_mb": total_mb - free_gb * 1024, "temperature_c": 50, "utilization_pct": 1.0}]}


PCS_1650 = [pc(1, 4096, 2.7), pc(2, 4096, 2.6), pc(3, 4096, 2.4)]


def test_static_fit_still_skips_the_1650s_without_a_window():
    slots, eligible, skipped = fa.controller_members(PCS_1650, M17, SIZE17, K)
    assert slots == 0 and "needs 3.1 GB" in skipped["medianet3"]


def test_1650s_take_a_light_model_at_the_floor_window():
    slots, eligible, skipped = fa.controller_members(PCS_1650, M17, SIZE17, K, ctx=ADJ)
    assert [g["name"] for g in eligible] == ["medianet1", "medianet2"] and slots == 2
    assert {g["num_ctx"] for g in eligible} == {4096}
    assert "needs 2.5 GB at num_ctx 4096" in skipped["medianet3"]            # even the floor does not fit


def test_window_is_the_floor_every_fitting_pc_holds_so_a_free_3070_never_knocks_out_the_1650s():
    pcs = PCS_1650 + [pc(6, 8192, 7.5)]
    slots, eligible, skipped = fa.controller_members(pcs, M17, SIZE17, K, ctx=ADJ)
    assert [g["name"] for g in eligible] == ["medianet1", "medianet2", "medianet6"] and slots == 3
    assert {g["num_ctx"] for g in eligible} == {4096}                        # the 1650s' floor, held by the 3070 too
    assert eligible[0]["name"] == "medianet1"                                # weakest GPU first
    assert list(skipped) == ["medianet3"] and "needs 2.5 GB at num_ctx 4096" in skipped["medianet3"]   # only a PC that cannot hold the floor
    # without the small cards the 3070 alone sets the window
    assert fa.controller_members([pc(6, 8192, 7.5)], M17, SIZE17, K, ctx=ADJ)[1][0]["num_ctx"] == 32768


def test_window_never_exceeds_the_default_and_never_goes_below_the_floor():
    roomy = [pc(6, 49152, 47.0)]
    assert fa.controller_members(roomy, M17, SIZE17, K, ctx=ADJ)[1][0]["num_ctx"] == 65536
    floor8k = dict(ADJ, min=8192)
    assert fa.controller_members(PCS_1650, M17, SIZE17, K, ctx=floor8k)[0] == 0


def test_a_callers_explicit_window_is_fixed():
    strict = {"want": 65536, "min": 65536, "adjust": False}
    slots, eligible, skipped = fa.controller_members([pc(6, 8192, 7.5)], M17, SIZE17, K, ctx=strict)
    assert slots == 0 and "at num_ctx 65536" in skipped["medianet6"]


def test_plan_reports_the_site_window():
    rows = [{"name": "medianet-vm", "url": "http://medianet-vm.tunnel.fleet:11434", "online": True, "cap": 9,
             "members": PCS_1650, "models": [{"name": M17}]}]
    p = fa.plan(rows, model=M17, primary=None, tier="light", size_gb=SIZE17, counts={}, loaded=set(), excluded={},
                remaining_s=20.0, hermes=False, k=K, ctx=ADJ)
    row = p.report[rows[0]["url"]]
    assert row["num_ctx"] == 4096 and row["cap"] == 2 and p.choices


def test_site_ctx_follows_the_routes_num_ctx_rules(monkeypatch):
    v1 = "/v1/chat/completions"
    assert ollama_front._site_ctx(v1, {"model": M17}) == {"want": ollama_front.NUM_CTX_MIN, "min": 4096, "adjust": True}
    assert ollama_front._site_ctx(v1, {"options": {"num_ctx": 20000}}) == {"want": 32768, "min": 32768, "adjust": False}
    assert ollama_front._site_ctx(v1, {"options": {"num_ctx": 2048}})["adjust"] is False
    assert ollama_front._site_ctx("/api/chat", {"options": {"num_ctx": 12000}}) == {"want": 12000, "min": 12000, "adjust": False}
    assert ollama_front._site_ctx("/api/chat", {}) == {"want": 4096, "min": 4096, "adjust": False}
    assert ollama_front._site_ctx("/api/embed", {}) is None
    monkeypatch.setenv("FLEET_SITE_NUM_CTX_MIN", "8192")
    assert ollama_front._site_ctx(v1, {})["min"] == 8192


def _hub(monkeypatch, tmp_path, members):
    sizes = {M17: int(SIZE17 * 1e9)}
    site = F.FakeHost("medianet-vm", sizes)
    vulcan = F.FakeHost("vulcan-g1", sizes)
    hosts = [{"name": "medianet-vm", "url": site.url, "mode": "push", "token": "test-only"},
             {"name": "vulcan-g1", "url": vulcan.url, "slots": 2}]
    app, state, db = F.build(monkeypatch, tmp_path, hosts)
    return app, state, db, site, vulcan, sizes, members


def test_v1_request_to_the_site_is_forwarded_at_the_fitted_window(monkeypatch, tmp_path):
    app, state, db, site, vulcan, sizes, members = _hub(monkeypatch, tmp_path, PCS_1650)

    async def go():
        await F.start(app, state, wait_for=("vulcan-g1",))
        try:
            F.feed_site(state, "medianet-vm", members, sizes)
            async with F.client(app) as c:
                return await c.post("/v1/chat/completions", json={"model": M17, "messages": [{"role": "user", "content": "hi"}]})
        finally:
            await F.stop(state)

    try:
        r = asyncio.run(go())
    finally:
        site.close()
        vulcan.close()
    assert r.status_code == 200 and "medianet-vm" in r.text, r.text
    assert r.json()["object"] == "chat.completion"                         # still answered in OpenAI shape
    path, body = site.posts[-1]
    assert path == "/api/chat" and body["options"]["num_ctx"] == 4096         # never 65536 to a 4 GB card
    assert any("fitted to the floor every eligible site PC holds" in (e[4] or "") for e in F.events(db, "routing"))


def test_single_host_v1_keeps_the_default_window(monkeypatch, tmp_path):
    app, state, db, site, vulcan, sizes, members = _hub(monkeypatch, tmp_path, [pc(1, 4096, 0.5)])  # no PC fits

    async def go():
        await F.start(app, state, wait_for=("vulcan-g1",))
        try:
            F.feed_site(state, "medianet-vm", members, sizes)
            async with F.client(app) as c:
                return await c.post("/v1/chat/completions", json={"model": M17, "messages": [{"role": "user", "content": "hi"}]})
        finally:
            await F.stop(state)

    try:
        r = asyncio.run(go())
    finally:
        site.close()
        vulcan.close()
    assert r.status_code == 200 and "vulcan-g1" in r.text, r.text
    assert site.posts == []
    sent = [b for p, b in vulcan.posts if p.startswith("/v1/") or p == "/api/chat"]
    assert sent and sent[-1]["model"].endswith("-ctx64k")                    # unchanged: pinned 64k variant
