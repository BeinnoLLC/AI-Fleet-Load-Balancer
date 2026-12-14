"""Review follow-ups: stale list status, KV term in the controller's pick, /v1/completions window to a
site, show-host disclosure, bounded show cache, exact-variant warmth without an /api/ps view."""
import asyncio
import json

import fleet_lb
import fleet_site
import ollama_front
import site_pc_models
from tests import inproc_front as F
from tests.test_site_num_ctx import M17, SIZE17, pc


# ---- a: a stale per-PC list is not stamped verified
def test_stale_list_is_not_stamped_verified():
    book = site_pc_models.PcModelBook()
    node = {"name": "medianet1", "model_inventory_source": "own_ollama", "model_inventory_status": "verified",
            "model_inventory_at": 1000.0, "model_inventory": [{"name": "qwen3:1.7b", "digest": "d"}]}
    fresh = book.apply("site", [node], now=1010.0)[0]
    assert fresh["model_inventory_routing"] == "verified" and fresh["model_inventory_status"] == "verified"
    old = book.apply("site", [{"name": "medianet1"}], now=1000.0 + 10 * 86400)[0]
    assert old["model_inventory_routing"] == "stale" and old["routable_models"] == []
    assert old["model_inventory_status"] == "stale"


# ---- b: the controller's pick counts the KV cache of the window
def _site(tmp_path, monkeypatch):
    site = fleet_site.Site(str(tmp_path / "site"))
    gb = 1_400_000_000
    site.pcs = {"medianet7": {"vram_gb": 8.0, "models": [{"name": "qwen3:1.7b", "size": gb}]},
                "medianet1": {"vram_gb": 4.0, "models": [{"name": "qwen3:1.7b", "size": gb}]}}
    monkeypatch.setattr(site, "online", lambda p: True)
    monkeypatch.setattr(site, "effective_yield", lambda n, p: False)
    monkeypatch.setattr(site, "inventory_routing", lambda p: "verified")
    monkeypatch.setattr(site.fst, "_read", lambda: {"nodes": {n: {"status": "approved"} for n in site.pcs}})
    for p in site.pcs.values():
        p["ollama_ok"] = True
    return site


def test_site_pick_includes_the_kv_term(tmp_path, monkeypatch):
    site = _site(tmp_path, monkeypatch)
    assert site.pick("qwen3:1.7b") == "medianet1"                     # floor window: 1.4 GB + KV fits 4 GB
    assert site.pick("qwen3:1.7b", num_ctx=4096) == "medianet1"
    assert site.pick("qwen3:1.7b", num_ctx=32768) == "medianet7"       # 32k KV = 4 GB: only the 8 GB card holds it
    monkeypatch.setenv("FLEET_SITE_KV_BYTES_PER_TOKEN", "16384")       # a cheaper KV cache fits again
    assert site.pick("qwen3:1.7b", num_ctx=32768) == "medianet1"


def test_site_handle_forwards_the_requests_window_to_pick(tmp_path, monkeypatch):
    site = _site(tmp_path, monkeypatch)
    seen = []
    monkeypatch.setattr(site, "pick", lambda model, exclude=(), num_ctx=None: seen.append((model, num_ctx)))
    site.handle("POST", "/api/chat", {}, json.dumps({"model": "qwen3:1.7b", "options": {"num_ctx": 16384}}).encode())
    assert seen[0] == ("qwen3:1.7b", 16384)


# ---- c: /v1/completions to a site carries the fitted window
def test_v1_completions_to_a_site_is_served_natively_at_the_fitted_window(monkeypatch, tmp_path):
    sizes = {M17: int(SIZE17 * 1e9)}
    site, vulcan = F.FakeHost("medianet-vm", sizes), F.FakeHost("vulcan-g1", sizes)
    hosts = [{"name": "medianet-vm", "url": site.url, "mode": "push", "token": "test-only"},
             {"name": "vulcan-g1", "url": vulcan.url, "slots": 2}]
    app, state, db = F.build(monkeypatch, tmp_path, hosts)
    pcs = [pc(1, 4096, 2.7), pc(2, 4096, 2.6)]

    async def go():
        await F.start(app, state, wait_for=("vulcan-g1",))
        try:
            F.feed_site(state, "medianet-vm", pcs, sizes)
            async with F.client(app) as c:
                return await c.post("/v1/completions", json={"model": M17, "prompt": "hello", "max_tokens": 5})
        finally:
            await F.stop(state)
    try:
        r = asyncio.run(go())
    finally:
        site.close()
        vulcan.close()
    path, body = site.posts[-1]
    assert path == "/api/generate" and body["options"]["num_ctx"] == 4096 and body["prompt"] == "hello"
    assert body["options"]["num_predict"] == 5
    assert r.status_code == 200 and r.json()["object"] == "text_completion"


def test_completions_conversion_and_relabeling():
    conv = ollama_front._openai_to_native_generate
    assert conv({"model": "m", "prompt": ["hi"], "stream": True, "stop": "x"}, 8192)["options"] == {"stop": ["x"], "num_ctx": 8192}
    assert conv({"model": "m", "prompt": [[1, 2]]}, 4096) is None and conv({"model": "m", "prompt": "a", "n": 2}, 4096) is None
    rel = ollama_front._v1_native_completions_relabeler("m", False)
    rel(b'{"response":"hi","done":true,"eval_count":3,"prompt_eval_count":2}')
    out = json.loads(b"".join(rel(b"", flush=True)))
    assert out["choices"][0]["text"] == "hi" and out["usage"]["total_tokens"] == 5 and out["object"] == "text_completion"
    srel = ollama_front._v1_native_completions_relabeler("m", True)
    frames = srel(b'{"response":"a","done":false}\n{"response":"","done":true,"done_reason":"length"}\n')
    assert json.loads(frames[0][6:])["choices"][0]["text"] == "a"
    assert json.loads(frames[1][6:])["choices"][0]["finish_reason"] == "length" and frames[-1] == b"data: [DONE]\n\n"


# ---- d, e: /api/show host label and cache bound
def test_show_header_is_the_host_name_never_the_peer_url(monkeypatch, tmp_path):
    host = F.FakeHost("vulcan-g1", {"qwen3:0.6b": 500_000_000})
    app, state, db = F.build(monkeypatch, tmp_path, [{"name": "vulcan-g1", "url": host.url, "slots": 2}])

    async def go():
        await F.start(app, state, wait_for=("vulcan-g1",))
        try:
            async with F.client(app) as c:
                return [await c.post("/api/show", json={"model": "qwen3:0.6b"}) for _ in range(2)]   # miss, then cached
        finally:
            await F.stop(state)
    try:
        first, cached = asyncio.run(go())
    finally:
        host.close()
    for r in (first, cached):
        assert r.status_code == 200 and r.headers["x-fleet-show-host"] == "vulcan-g1"
        assert "127.0.0.1" not in r.headers["x-fleet-show-host"] and "http" not in r.headers["x-fleet-show-host"]


def test_show_cache_is_bounded(monkeypatch, tmp_path):
    host = F.FakeHost("vulcan-g1", {"qwen3:0.6b": 500_000_000})
    app, state, db = F.build(monkeypatch, tmp_path, [{"name": "vulcan-g1", "url": host.url, "slots": 2}])
    monkeypatch.setenv("FLEET_SHOW_CACHE_MAX", "5")
    put, cache = state["show_cache_put"], state["show_cache"]
    import time
    for i in range(40):
        put((f"m{i}", False), (time.monotonic(), b"{}", "x"), 60.0)
    host.close()
    assert len(cache) == 5
    assert ("m39", False) in cache and ("m0", False) not in cache      # the oldest are evicted


# ---- f: without an exact /api/ps view a -ctx variant is never inferred from the plain tag
def test_loaded_exact_fallback_does_not_collapse_ctx_variants():
    reg = fleet_lb.HealthRegistry()
    h = reg.get("http://s:11435", "sonic")
    h.loaded, h.loaded_exact = {"glm-4.7-flash:latest"}, None
    assert reg.loaded_exact_on("glm-4.7-flash:latest") == {"http://s:11435"}
    assert reg.loaded_exact_on("glm-4.7-flash") == {"http://s:11435"}
    assert reg.loaded_exact_on("glm-4.7-flash:latest-ctx64k") == set()
