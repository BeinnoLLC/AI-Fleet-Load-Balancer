"""Fleet behaviour spec tests (case matrix ids like M-12, docs/FLEET_CASE_MATRIX.md).

Ported from the review's proposed gap tests. The routing-order, trial, refusal and API-surface
gaps are fixed in this series and pass for real; the two inventory-honesty gaps (M-20, M-21) are
not addressed here and stay as non-strict xfail documentation.
"""
import json
import os
import sys
import time

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
for p in (ROOT, os.path.dirname(HERE)):
    if p not in sys.path:
        sys.path.insert(0, p)

import device_select  # noqa: E402
import fleet_admission as fa  # noqa: E402
import fleet_lb  # noqa: E402

NOW = time.time()  # inventory timestamps use time.time() at fixture build: a module-level stamp went stale (>180 s) in a long full-suite run
gap = lambda why: pytest.mark.xfail(reason=why, strict=False)


# ---------------------------------------------------------------- fixtures
def inv(*names, size=1_400_000_000):
    return [{"name": n, "size": size, "digest": "sha256:" + n} for n in names]


def host(name, url, gpu, mb, models=("qwen3:1.7b",), cap=2, used=0, **kw):
    return dict(name=name, url=url, online=True, cap=cap, gpu_name=gpu, vram_total_mb=mb, temp=50,
                gpus=[{"name": gpu, "memory_total_mb": mb, "memory_used_mb": used, "temperature_c": 50}],
                models=inv(*models), model_inventory_status="verified", model_inventory_at=time.time(),
                model_inventory_source="own_ollama", **kw)


def pc(name, mb=4096, models=("qwen3:1.7b",), temp=45, **kw):
    return {"name": name, "online": True, "status": "approved", "ollama_ok": True, "model_inventory_routing": "verified",
            "routable_models": inv(*models),
            "gpus": [{"name": "GTX 1650" if mb == 4096 else "RTX 3070", "memory_total_mb": mb, "memory_used_mb": 0,
                      "temperature_c": temp}], **kw}


def controller(pcs, models=("qwen3:1.7b",)):
    return dict(name="medianet-vm", url="http://medianet-vm.tunnel.fleet:11434", online=True, cap=len(pcs),
                members=pcs, models=inv(*models), model_inventory_status="verified", model_inventory_at=time.time())


def plan(rows, model="qwen3:1.7b", size=1.4, tier="light", primary=None, counts=None, loaded=(), excluded=None,
         hermes=False, k=None):
    return fa.plan(rows, model=model, primary=primary, tier=tier, size_gb=size, counts=counts or {}, loaded=set(loaded),
                   excluded=excluded or {}, remaining_s=20, hermes=hermes, k=k)


def names(p, urls):
    by = {r["url"]: r["name"] for r in p.report.values()}
    return [by[u] for u in urls]


def fleet(**over):
    medianet = controller([pc("medianet1"), pc("medianet2"), pc("medianet6", 8192), pc("medianet7", 8192)])
    rows = dict(
        medianet=medianet,
        g0=host("vulcan-g0", "http://v:11444", "RTX 3060", 12288, cap=2),
        g1=host("vulcan-g1", "http://v:11445", "RTX 3090", 24576, cap=3, models=("qwen3:1.7b", "glm-4.7-flash:latest")),
        sonic=host("sonic", "http://s:11435", "RTX 3090", 24576, cap=2, models=("qwen3:1.7b", "glm-4.7-flash:latest")),
        raider=host("raider", "http://r:11434", "RTX 4090", 24576, cap=3, is_self=True, reserved_heavy=True,
                    models=("qwen3:1.7b", "glm-4.7-flash:latest")))
    rows.update(over)
    return rows


# ------------------------------------------------- routing order (M-xx rows)
def test_free_cold_medianet_beats_free_warm_stronger_host():
    f = fleet()
    p = plan(list(f.values()), loaded=[f["g1"]["url"]])
    assert names(p, [u for u, _ in p.choices])[0] == "medianet-vm"


def test_primary_in_stronger_band_does_not_outrank_free_weaker_band():
    f = fleet()
    p = plan(list(f.values()), primary=f["g1"]["url"])
    assert names(p, [u for u, _ in p.choices])[0] == "medianet-vm"


def test_medianet_is_the_weakest_band_even_with_many_3070s():
    pcs = [pc("medianet1"), pc("medianet2")] + [pc("medianet%d" % i, 8192) for i in range(6, 12)]
    f = fleet(medianet=controller(pcs))
    p = plan(list(f.values()))
    assert names(p, [u for u, _ in p.choices])[0] == "medianet-vm"


def test_trial_host_with_free_slots_is_used_when_every_eligible_host_is_full():
    f = fleet(g1=dict(fleet()["g1"], circuit="half_open"))
    counts = {f["medianet"]["url"]: 4, f["g0"]["url"]: 2, f["sonic"]["url"]: 2}
    p = plan(list(f.values()), counts=counts)
    assert f["g1"]["url"] in [u for u, _ in p.choices]


def test_all_soft_excluded_hosts_are_offered_as_trials():
    f = fleet()
    exc = {f["g1"]["url"]: "failing this model recently", f["sonic"]["url"]: "failing this model recently",
           f["raider"]["url"]: "yielded to its user (x)", f["g0"]["url"]: "yielded to its user (x)",
           f["medianet"]["url"]: "circuit open (recent failures)"}
    p = plan(list(f.values()), model="glm-4.7-flash:latest", size=19, tier="heavy", excluded=exc)
    assert {f["g1"]["url"], f["sonic"]["url"]} <= {u for u, _ in p.choices}


def test_raider_is_the_last_resort_for_light_work_when_everything_else_is_full():
    # Hazem's decision (2026-12-14): Raider's 4090 is the LAST resort for light work, not "never".
    f = fleet()
    counts = {f["medianet"]["url"]: 4, f["g0"]["url"]: 2, f["g1"]["url"]: 3, f["sonic"]["url"]: 2}
    rows = list(f.values())
    early = fa.plan(rows, model="qwen3:1.7b", primary=None, tier="light", size_gb=1.4, counts=counts, loaded=set(),
                    excluded={}, remaining_s=20, hermes=False, waited_s=0.0)
    assert f["raider"]["url"] not in [u for u, _ in early.choices]          # not while it has only just queued
    late = fa.plan(rows, model="qwen3:1.7b", primary=None, tier="light", size_gb=1.4, counts=counts, loaded=set(),
                   excluded={}, remaining_s=20, hermes=False, waited_s=30.0)
    assert [u for u, _ in late.choices][-1] == f["raider"]["url"]           # after the queue wait: Raider, not a 503
    assert dict(late.choices)[f["raider"]["url"]] == 2                      # one slot still kept for Hermes
    free = plan(rows, counts={f["g0"]["url"]: 2})
    assert f["raider"]["url"] not in [u for u, _ in free.choices]           # any free weaker host wins


def test_raider_keeps_one_slot_for_hermes_on_heavy_work(monkeypatch):
    monkeypatch.setenv("FLEET_HEAVY_ONE_PER_GPU_GB", "0")   # the Hermes reserve itself, without the one-heavy-per-GPU cap
    f = fleet()
    only = [f["raider"]]
    counts = {f["raider"]["url"]: 2}
    plain = plan(only, model="glm-4.7-flash:latest", size=19, tier="heavy", counts=counts)
    herm = plan(only, model="glm-4.7-flash:latest", size=19, tier="heavy", counts=counts, hermes=True)
    assert plain.choices[0][1] == 2 and plain.report[f["raider"]["url"]]["reason"].startswith("full 2/2")
    assert herm.choices[0][1] == 3 and herm.report[f["raider"]["url"]]["reason"].startswith("free 2/3")


def test_hot_or_unusable_medianet_pcs_are_dropped_individually():
    pcs = [pc("medianet1", temp=90), pc("medianet2", temp=82), pc("medianet3", yielded=True),
           pc("medianet4", leased=True), pc("medianet6", 8192, ollama_ok=False), pc("medianet7", 8192, online=False),
           pc("medianet8", 8192)]
    slots, eligible, skipped = fa.controller_members(pcs, "qwen3:1.7b", 1.4, fa.knobs())
    assert sorted(g["name"] for g in eligible) == ["medianet2", "medianet8"] and slots == 2
    assert skipped["medianet1"] == "hot"
    assert skipped["medianet3"] == "yielded to its user" and skipped["medianet4"] == "leased"
    assert skipped["medianet6"] == "Ollama not ready" and skipped["medianet7"] == "offline"


def test_a_model_too_big_for_a_card_is_never_sent_to_that_pc():
    pcs = [pc("medianet1", 4096, models=("qwen3:8b",)), pc("medianet6", 8192, models=("qwen3:8b",))]
    _, eligible, skipped = fa.controller_members(pcs, "qwen3:8b", 5.2, fa.knobs())  # needs 5.2*1.2+1.5 = 7.7 GB
    assert [g["name"] for g in eligible] == ["medianet6"]
    assert skipped["medianet1"].startswith("does not fit")


def test_ctx_suffix_and_latest_are_one_model_key():
    keys = {fleet_lb.model_key(n) for n in ("glm-4.7-flash", "glm-4.7-flash:latest", "glm-4.7-flash:latest-ctx64k")}
    assert keys == {"glm-4.7-flash:latest"}


def test_selector_pin_is_strict_even_when_the_pinned_device_is_down():
    devs = [dict(name="a", url="http://a", online=False, vram_total_mb=8192, has_model=True),
            dict(name="b", url="http://b", online=True, vram_total_mb=8192, has_model=True, success_rate=1, tok_s=50, temp=40,
                 success_count_24h=5)]
    chosen, note, _ = device_select.select_device(devs, "m", 1.0, "light", pin="a")
    assert chosen is None and "pinned device unavailable" in note


# ----------------------------------------------- inventory honesty (M-2x rows)
@gap("M-20: a controller-wide list copied to every PC is accepted as 'controller_aggregate' by default "
     "(fleet_admission.py:120). Requirement: a shared list never drives routing as if verified.")
def test_controller_wide_list_alone_does_not_make_a_pc_eligible_by_default():
    m = {"name": "medianet1", "online": True, "status": "approved", "ollama_ok": True,
         "gpus": [{"name": "GTX 1650", "memory_total_mb": 4096, "memory_used_mb": 0, "temperature_c": 40}]}
    rows, source, why = fa.member_inventory(m, aggregate=inv("qwen3:1.7b"), accept_legacy=True)
    assert rows is None


@gap("M-21: FLEET_ACCEPT_LEGACY_CONTROLLER_INVENTORY defaults to 1 and the legacy per-PC lists of an old controller are "
     "identical copies of one NAS list; identical lists on every PC should be treated as shared, not per-PC.")
def test_identical_legacy_lists_on_every_pc_are_not_treated_as_per_pc_inventory():
    shared = inv(*("model%d:1b" % i for i in range(17)))
    pcs = [dict(pc("medianet%d" % i), model_inventory_routing=None, routable_models=None, models=shared) for i in (1, 2, 3)]
    for m in pcs:
        m.pop("model_inventory_routing"), m.pop("routable_models")
    slots, eligible, _ = fa.controller_members(pcs, "model3:1b", 1.0, fa.knobs(), aggregate=shared)
    assert slots == 0


def test_per_pc_verified_list_is_authoritative_and_empty_means_none():
    ok = pc("medianet1", models=("a:1b",))
    empty = dict(pc("medianet2", models=("a:1b",)), routable_models=[])
    _, eligible, skipped = fa.controller_members([ok, empty], "a:1b", 1.0, fa.knobs())
    assert [g["name"] for g in eligible] == ["medianet1"] and skipped["medianet2"] == "model not on this PC"


# ------------------------------------------ front level (E2E) gaps, real process
try:
    from test_fleet_admission_e2e import HubCase, MODEL, Peer
except Exception:  # pragma: no cover - harness unavailable
    HubCase = None

if HubCase is not None:
    import io
    import urllib.request

    def _patch_peer(peer, show=None, status_models=None, boom=None):
        """Wrap a harness Peer's handler: custom /api/show, advertised models, and a model that always 503s."""
        base = peer.srv.RequestHandlerClass

        class H(base):
            def do_GET(self):
                if status_models is not None and self.path.startswith("/gpu/status"):
                    rows = [{"name": m, "size": 500000000, "digest": "sha256:" + m} for m in status_models]
                    return self._json({"gpus": [{"index": 0, "name": "NVIDIA GeForce RTX 3070", "utilization_pct": 1.0,
                                                 "memory_used_mb": 500.0, "memory_total_mb": 8192.0, "temperature_c": 45.0}],
                                       "models": rows, "num_parallel": 1})
                return super().do_GET()

            def do_POST(self):
                n = int(self.headers.get("content-length") or 0)
                data = self.rfile.read(n)
                self.rfile = io.BytesIO(data)
                try:
                    model = (json.loads(data or b"{}") or {}).get("model")
                except ValueError:
                    model = None
                if show is not None and self.path.startswith("/api/show"):
                    return self._json(show)
                if boom and model == boom and self.path.startswith(("/api/chat", "/api/generate")):
                    b = json.dumps({"error": "no PC available for this request"}).encode()
                    self.send_response(503); self.send_header("content-type", "application/json")
                    self.send_header("retry-after", "3"); self.send_header("content-length", str(len(b)))
                    self.end_headers(); self.wfile.write(b)
                    return
                return super().do_POST()
        peer.srv.RequestHandlerClass = H

    def _get(case, path):
        with urllib.request.urlopen(f"http://127.0.0.1:{case.port}{path}", timeout=15) as r:
            return r.status, json.loads(r.read().decode())

    class TestFrontApiSurface(HubCase):
        """M-30..M-33: model discovery and capabilities must reflect the fleet, not just Raider's own Ollama."""
        __test__ = True

        @classmethod
        def prepare(cls):
            _patch_peer(cls.a, show={"capabilities": ["completion", "tools"], "model_info": {}})

        def test_api_show_reports_capabilities_for_a_fleet_model(self):
            status, body, _ = self.post("/api/show", {"model": MODEL})
            assert status == 200, body
            assert "tools" in json.loads(body).get("capabilities", [])

        def test_v1_models_lists_fleet_models(self):
            _, data = _get(self, "/v1/models")
            assert MODEL in {m["id"] for m in data["data"]}

        def test_api_tags_lists_fleet_models(self):
            _, data = _get(self, "/api/tags")
            assert MODEL in {m.get("name") for m in data["models"]}

    class TestControllerRefusalScope(HubCase):
        """M-14: a controller 503 'no PC available' for ONE model must not remove the whole site for other models."""
        __test__ = True
        ENV = {"DEVICE_SELECT": "weakest_capable"}
        TRAILING = ""

        @classmethod
        def hosts(cls):
            return [{"name": "home", "url": f"http://127.0.0.1:{cls.port}", "route": False},
                    {"name": "peer-a", "url": cls.a.url, "slots": 2, "power_rank": 10},
                    {"name": "peer-b", "url": cls.b.url, "slots": 2, "power_rank": 50}]

        @classmethod
        def prepare(cls):
            _patch_peer(cls.a, status_models=[MODEL, "boom:1b"], boom="boom:1b")
            _patch_peer(cls.b, status_models=[MODEL, "boom:1b"])

        def test_refusal_for_one_model_keeps_the_site_first_choice_for_others(self):
            self.a.delay = self.b.delay = 0.05
            s0, body0, _ = self.chat()
            assert s0 == 200 and "peer-a" in body0, body0          # weakest host serves first (sanity)
            self.post("/api/chat", {"model": "boom:1b", "messages": [{"role": "user", "content": "x"}], "stream": False})
            s1, body1, _ = self.chat()
            assert s1 == 200 and "peer-a" in body1, body1          # still the weakest host for a different model
