"""Review 3 routing fixes, by behaviour: exact-variant warmth (E), context-aware PC fit (D) and
Raider as the light last resort through the real admission queue (G). Band order, the site
controller's band and the trials are covered by tests/test_spec_gaps.py and test_fleet_admission.py."""
import asyncio
import os
import time

import pytest

import fleet_admission as fa
import fleet_lb
import ollama_front

GLM, SMALL = "glm-4.7-flash:latest", "qwen3:1.7b"
NOW = time.time()


def host(name, url, gpu, mb, cap=2, used=0, models=(GLM, SMALL), **kw):
    return dict(name=name, url=url, online=True, cap=cap, gpu_name=gpu, vram_total_mb=mb, temp=50,
                gpus=[{"name": gpu, "memory_total_mb": mb, "memory_used_mb": used, "temperature_c": 50}],
                models=[{"name": m, "size": 1, "digest": "d"} for m in models], model_inventory_status="verified",
                model_inventory_at=time.time(), model_inventory_source="own_ollama", **kw)


def plan(rows, model=GLM, size=19.0, tier="heavy", **kw):
    args = dict(model=model, primary=None, tier=tier, size_gb=size, counts={}, loaded=set(), excluded={},
                remaining_s=20, hermes=False)
    args.update(kw)
    return fa.plan(rows, **args)


# ---------------------------------------------------------------- E: exact variant warmth
def test_ctx_variant_resident_is_not_warm_for_the_plain_tag():
    reg = fleet_lb.HealthRegistry()
    g1, sonic = reg.get("http://v:11445", "vulcan-g1"), reg.get("http://s:11435", "sonic")
    g1.loaded, g1.loaded_exact = {GLM}, {GLM + "-ctx64k"}
    sonic.loaded, sonic.loaded_exact = {GLM}, {GLM}
    assert reg.loaded_on(GLM) == {"http://v:11445", "http://s:11435"}       # same model (inventory view)
    assert reg.loaded_exact_on(GLM) == {"http://s:11435"}                    # only sonic serves the plain tag warm
    assert reg.loaded_exact_on(GLM + "-ctx64k") == {"http://v:11445"}
    assert reg.loaded_exact_on("glm-4.7-flash") == {"http://s:11435"}        # a missing tag means :latest


def test_send_variants_name_what_is_really_sent():
    assert ollama_front._send_variants("/api/chat", {"model": GLM}) == {"host": GLM, "site": GLM}
    v1 = ollama_front._send_variants("/v1/chat/completions", {"model": "glm-4.7-flash"})
    assert v1 == {"host": f"glm-4.7-flash:latest-ctx{ollama_front.NUM_CTX_MIN // 1024}k", "site": "glm-4.7-flash"}
    assert ollama_front._send_variants("/v1/chat/completions", {"model": GLM, "options": {"num_ctx": 2048}})["host"] == GLM


def test_other_variant_host_is_cold_and_needs_room_for_a_second_load():
    g1 = host("vulcan-g1", "http://v:11445", "RTX 3090", 24576, cap=3, used=22000)
    sonic = host("sonic", "http://s:11435", "RTX 3090", 24576, cap=2)
    # g1 holds glm :latest-ctx64k (22 GB); the request sends the plain tag. Sonic, same band, is preferred.
    p = plan([g1, sonic], loaded={g1["url"]}, other_variant={g1["url"]})
    assert p.report[g1["url"]]["warm"] is False
    assert [u for u, _ in p.choices][0] == sonic["url"]
    # g1 busy with the resident variant: a second 19 GB copy cannot fit in 2.5 GB free -> never waited on.
    busy = plan([g1, sonic], counts={g1["url"]: 1}, loaded={g1["url"]}, other_variant={g1["url"]})
    assert g1["url"] not in [u for u, _ in busy.choices]
    assert "second load does not fit" in busy.report[g1["url"]]["reason"]
    # The exact variant resident on g1: warm again.
    assert plan([g1, sonic], loaded={g1["url"]}).report[g1["url"]]["warm"] is True


def test_pc_with_another_variant_resident_must_fit_in_free_memory():
    pc = {"name": "medianet6", "online": True, "status": "approved", "ollama_ok": True, "model_inventory_routing": "verified",
          "routable_models": [{"name": "qwen3:8b", "size": 5_200_000_000}],
          "loaded": [{"name": "qwen3:8b-ctx64k"}],
          "gpus": [{"name": "RTX 3070", "memory_total_mb": 8192, "memory_used_mb": 7000, "temperature_c": 50}]}
    tok = fa.REQUEST_VARIANT.set({"host": "qwen3:8b", "site": "qwen3:8b"})
    try:
        slots, eligible, skipped = fa.controller_members([pc], "qwen3:8b", 5.2, fa.knobs())
        assert slots == 0 and "free of 8 GB" in skipped["medianet6"]
        fa.REQUEST_VARIANT.set({"host": "qwen3:8b-ctx64k", "site": "qwen3:8b-ctx64k"})
        assert fa.controller_members([pc], "qwen3:8b", 5.2, fa.knobs())[0] == 1   # exact variant resident
    finally:
        fa.REQUEST_VARIANT.reset(tok)


# ---------------------------------------------------------------- D: KV cache in the PC fit
def test_pc_fit_counts_the_kv_cache_of_the_window_actually_sent():
    pc = {"name": "medianet6", "online": True, "status": "approved", "ollama_ok": True, "model_inventory_routing": "verified",
          "routable_models": [{"name": "m:4b", "size": 4_000_000_000}],
          "gpus": [{"name": "RTX 3070", "memory_total_mb": 8192, "memory_used_mb": 0, "temperature_c": 50}]}
    # weights 4 GB fit an 8 GB card (static 6.3 GB) ...
    assert fa.controller_members([pc], "m:4b", 4.0, fa.knobs())[0] == 1
    # ... but not with the fp16 KV cache of a forwarded num_ctx 32768 (4.9 GB + 4 GB)
    slots, _e, skipped = fa.controller_members([pc], "m:4b", 4.0, fa.knobs(), ctx={"want": 32768, "min": 4096, "adjust": False})
    assert slots == 0 and "needs 8.9 GB at num_ctx 32768" in skipped["medianet6"]
    # and an adjustable request is served at the window the card can hold
    _s, eligible, _k = fa.controller_members([pc], "m:4b", 4.0, fa.knobs(), ctx={"want": 32768, "min": 4096, "adjust": True})
    assert eligible[0]["num_ctx"] == 16384


# ---------------------------------------------------------------- G: Raider, light last resort, real queue
def test_light_request_gets_raider_after_the_queue_wait_instead_of_a_503(monkeypatch):
    monkeypatch.setenv("FLEET_LIGHT_RESERVED_AFTER_S", "0.3")
    rows = [host("vulcan-g0", "http://v:11444", "RTX 3060", 12288, cap=2),
            host("raider", "http://r:11434", "RTX 4090", 24576, cap=3, is_self=True, reserved_heavy=True)]
    counts = {"http://v:11444": 2}
    q = fleet_lb.AdmissionQueue(lambda: dict(counts), lambda u: 0, lambda u: counts.__setitem__(u, counts.get(u, 0) + 1) or 1.0,
                                lambda u, t: None)
    start = time.monotonic()

    def choose():
        return plan(rows, model=SMALL, size=1.4, tier="light", counts=dict(counts),
                    waited_s=time.monotonic() - start).choices

    async def go():
        q.start()   # the production 0.5 s dispatch tick re-plans queued requests
        try:
            return await q.acquire_any("http://v:11444", choose, timeout=3)
        finally:
            await q.stop()
    granted, _ = asyncio.run(go())
    waited = time.monotonic() - start
    assert granted == "http://r:11434" and 0.25 <= waited < 2.5
