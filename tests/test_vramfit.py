"""The one VRAM-fit rule (fleet_vramfit): limits per card, picker, PC agent refusal, model list, bundle listing."""
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import fleet_admission as fa  # noqa: E402
import fleet_nodeagent as na  # noqa: E402
import fleet_vramfit as vf  # noqa: E402

GB = 1_000_000_000
# Approximate sizes as Ollama reports them (bytes)
SIZES = {"qwen3:8b": 5.2e9, "qwen2.5-coder:7b": 4.7e9, "llama3.1:8b": 4.9e9, "gemma3:4b": 3.3e9, "qwen3:4b": 2.5e9,
         "llama3.2:3b": 2.0e9, "qwen2.5-coder:3b": 1.9e9, "gemma3:12b": 8.1e9, "qwen3:14b": 9.3e9,
         "hf.co/unsloth/Qwen3-8B-GGUF:UD-Q4_K_XL": 5.14e9, "hf.co/unsloth/Llama-3.1-8B-Instruct-GGUF:UD-Q4_K_XL": 4.99e9,
         "hf.co/unsloth/Qwen3-4B-Instruct-2507-GGUF:UD-Q2_K_XL": 1.70e9, "hf.co/unsloth/Llama-3.2-3B-Instruct-GGUF:UD-Q3_K_XL": 1.74e9,
         "qwen3:1.7b": 1.4e9, "qwen3:0.6b": 0.52e9, "gemma3:1b": 0.82e9}
CARD = {4: 4096, 8: 8192, 12: 12288, 24: 24576}


def test_host_limits_per_card_are_vram_fit_only():
    lim = {g: vf.max_model_bytes(mb)[0] for g, mb in CARD.items()}
    assert 2.0 * GB <= lim[4] < 2.2 * GB
    assert 5.2 * GB < lim[8] < 5.7 * GB
    assert 8.1 * GB < lim[12] < 9.3 * GB
    assert 18 * GB < lim[24] < 19 * GB                     # a 24 GB host: no 6 GB ceiling
    assert vf.model_fits(8.1e9, 12288)[0] and vf.model_fits(18e9, 24576, env={"FLEET_PC_MODEL_MAX_BYTES": "1"})[0]


def test_pc_limit_is_min_of_6gb_and_card_fit():
    pc = {g: vf.max_model_bytes(mb, pc=True, env={})[0] for g, mb in CARD.items()}
    assert 2.0 * GB <= pc[4] < 2.2 * GB                    # GTX 1650 held to what the card fits
    assert 5.4 * GB < pc[8] < 5.5 * GB                     # RTX 3070: its own fit is below 6 GB
    assert pc[12] == pc[24] == vf.MEDIANET_PC_MODEL_MAX_BYTES == 6_000_000_000   # ceiling bites from ~9 GB cards
    assert vf.model_fits(5_225_388_164, 8192, pc=True, env={})[0]       # qwen3:8b on a 3070
    assert not vf.model_fits(5_225_388_164, 4096, pc=True, env={})[0]   # not on a 1650
    assert not vf.model_fits(6_190_000_000, 12288, pc=True, env={})[0]  # over 6 GB even on 12 GB
    assert "ceiling" in vf.max_model_bytes(12288, pc=True, env={})[1]


def test_unknown_vram_pc_6gb_host_5gb_and_says_so():
    for unknown in (None, 0, "x", float("nan")):
        lim, why = vf.max_model_bytes(unknown, pc=True, env={})
        assert lim == 6_000_000_000 and "unknown" in why and "6 GB" in why
        lim, why = vf.max_model_bytes(unknown, env={})
        assert lim == 5_000_000_000 and "unknown" in why and "5 GB" in why
    ok, why = vf.model_fits(6_100_000_000, None, pc=True, env={})
    assert not ok and "unknown" in why
    assert vf.model_fits(5_225_388_164, None, pc=True, env={})[0] and not vf.model_fits(5_225_388_164, None, env={})[0]
    assert vf.model_fits(None, None, pc=True, env={})[0]


def test_env_overrides_the_pc_ceiling_only():
    env = {"FLEET_PC_MODEL_MAX_BYTES": "5000000000"}
    assert vf.max_model_bytes(24576, pc=True, env=env)[0] == 5_000_000_000
    assert vf.max_model_bytes(None, pc=True, env=env)[0] == 5_000_000_000
    assert vf.max_model_bytes(4096, pc=True, env=env)[0] < 2.2 * GB
    assert vf.max_model_bytes(24576, env=env)[0] > 18 * GB          # hosts ignore it
    assert vf.max_model_bytes(None, pc=True, env={"FLEET_PC_MODEL_MAX_BYTES": "junk"})[0] == 6_000_000_000


def test_largest_single_gpu_not_the_sum():
    gpus = [{"memory_total_mb": 4096}, {"memory_total_mb": 8192}, {"memory_total_mb": None}, "x"]
    assert vf.largest_vram_mb(gpus) == 8192 and vf.largest_vram_mb([]) is None and vf.largest_vram_mb(None) is None


def test_admission_uses_the_same_rule():
    """fleet_admission._fits needs exactly fleet_vramfit.need_mb on one card's total."""
    for size in (2.0, 5.2, 8.1, 9.3):
        for mb in CARD.values():
            card, why = fa._fits([{"memory_total_mb": mb, "memory_used_mb": 0}], size, 99)
            assert (card is not None) == (vf.need_mb(size) <= mb)
            assert (card is not None) == vf.model_fits(size * 1e9, mb, env={})[0] or size > 6


def test_picker_filters_by_device_vram_and_ceiling():
    rows = [{"name": n, "size": s} for n, s in SIZES.items()]
    names = lambda mb, pc=True: {m["name"] for m in vf.pick_models(rows, mb, pc, env={})}  # noqa: E731
    assert "qwen3:8b" not in names(4096) and "llama3.2:3b" in names(4096) and "qwen3:1.7b" in names(4096)
    assert "qwen3:8b" in names(8192) and "gemma3:12b" not in names(8192)
    assert "gemma3:12b" not in names(12288) and "qwen3:14b" not in names(12288)       # over the 6 GB PC ceiling
    assert "gemma3:12b" in names(12288, pc=False) and "qwen3:14b" in names(24576, pc=False)
    assert "qwen3:8b" in names(None) and "gemma3:12b" not in names(None)
    assert "qwen3:8b" not in names(None, pc=False)
    assert vf.pick_models([{"name": "x", "size": None}], 4096, True, env={})
    # never picks what the PC agent would refuse
    for mb in (None, 4096, 8192, 12288, 24576):
        for m in vf.pick_models(rows, mb, True, env={}):
            assert vf.model_fits(m["size"], mb, pc=True, env={})[0]


def test_device_row_carries_limit_and_dashboard_filters(monkeypatch):
    import device_tests as dt
    from dashboard_page import DASHBOARD_HTML as html
    assert "model_limit_bytes" in open(dt.__file__).read()
    assert "function testModelAllowed(d,m)" in html and "m.size>d.model_limit_bytes" in html
    assert "filter(m=>testModelAllowed(d,m))" in html and "d.model_limit_reason" in html


# ---- the PC agent's own refusal ------------------------------------------------------------
class FakeAgent:
    pass


def _agent_cls():
    return next(v for v in vars(na).values() if isinstance(v, type) and hasattr(v, "run_gpu_test"))


def _run(tmp_path, monkeypatch, vram_mb, size):
    store = tmp_path / "store"
    mf = store / "manifests/registry.ollama.ai/library/m/t"
    mf.parent.mkdir(parents=True, exist_ok=True)
    mf.write_text(json.dumps({"config": {"size": 0}, "layers": [{"size": size}]}))
    monkeypatch.setattr(na, "smi_gpus", lambda: [{"index": 0, "name": "t", "memory_total_mb": vram_mb}] if vram_mb else [])
    monkeypatch.setattr(na, "jget", lambda *a, **k: {"models": [{"name": "m:t", "size": size}]})
    monkeypatch.setattr(na, "jpost", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("stop")), raising=False)
    a = FakeAgent()
    a.store, a.ollama, a.config, a.name, a.nas_mode = str(store), "http://x", {}, "pc", True
    try:
        return _agent_cls().run_gpu_test(a, {"model": "m:t"})
    except Exception as e:   # reached inference: not refused
        return {"inference": {"error": "reached:" + str(e)}}


def test_agent_refuses_over_own_vram_and_allows_on_bigger_card(tmp_path, monkeypatch):
    monkeypatch.delenv("FLEET_PC_MODEL_MAX_BYTES", raising=False)
    out = _run(tmp_path, monkeypatch, 4096, 5_225_388_164)                      # 1650: refused
    assert out["inference"]["error"] == "model_over_vram_limit" and out["inference"]["vram_mb"] == 4096
    assert not str(_run(tmp_path, monkeypatch, 8192, 5_225_388_164)["inference"].get("error")).startswith("model_over")
    assert not str(_run(tmp_path, monkeypatch, None, 5_225_388_164)["inference"].get("error")).startswith("model_over")  # unknown: 6 GB
    big = _run(tmp_path, monkeypatch, None, 6_100_000_000)["inference"]
    assert big["error"] == "model_over_vram_limit" and "unknown" in big["reason"]
    assert _run(tmp_path, monkeypatch, 12288, 6_100_000_000)["inference"]["error"] == "model_over_vram_limit"   # 6 GB ceiling


def test_agent_is_standalone_and_shipped():
    import fleet_site
    import fleet_update
    src = open(na.__file__).read()
    assert "import fleet_vramfit as vf" in src and "fleet_admission" not in src and "gpu_monitor" not in src
    assert "fleet_vramfit.py" in fleet_site.NODE_FILES and "fleet_vramfit.py" in fleet_update.CHANNELS["site-controller"]
    assert not re.search(r"^\s*(import|from)\s+(?!__future__)(?!os\b|sys\b|re\b|json\b|math\b|typing\b)\w+", open(vf.__file__).read(), re.M)


# ---- the cafe model list ------------------------------------------------------------------
def _groups():
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "fleet", "medianet-models.txt")
    groups, cur = {}, None
    for line in open(path):
        line = line.strip()
        m = re.match(r"#\s*---\s*(.*?)\s*\(?(?:\)|---)?\s*$", line) if line.startswith("# ---") else None
        if m:
            cur = line
            groups[cur] = []
        elif line and not line.startswith("#"):
            groups[cur].append(line)
    return groups


def test_model_list_groups_fit_their_card_class():
    g = _groups()
    classes = {"all PCs": 4096, "RTX 3070": 8192}
    seen = 0
    for header, tags in g.items():
        mb = next(v for k, v in classes.items() if k in header)
        assert tags
        for t in tags:
            seen += 1
            assert vf.model_fits(SIZES[t], mb, pc=True, env={})[0], f"{t} does not fit {header}"
    assert seen == 14 and len(g) == 2
    allm = sum(g.values(), [])
    for t in ("gemma3:12b", "qwen3:14b"):      # over the 6 GB PC ceiling even on the 12 GB card
        assert t not in allm and not vf.model_fits(SIZES[t], 12288, pc=True, env={})[0]


def test_controller_members_apply_the_pc_ceiling_and_card_fit():
    k = fa.knobs()
    def pc(name, mb):
        return {"name": name, "online": True, "ollama_ok": True, "model_inventory_routing": "verified", "inflight": 0,
                "routable_models": [{"name": "m"}], "gpus": [{"memory_total_mb": mb, "memory_used_mb": 0}]} if mb else \
               {"name": name, "online": True, "ollama_ok": True, "model_inventory_routing": "verified", "inflight": 0,
                "routable_models": [{"name": "m"}], "gpus": []}
    slots, ok, skipped = fa.controller_members([pc("a", 4096), pc("b", 8192), pc("c", 24576)], "m", 5.2, k)
    assert {g["name"] for g in ok} == {"b", "c"} and "a" in skipped
    slots, ok, skipped = fa.controller_members([pc("b", 8192), pc("c", 24576)], "m", 6.2, k)
    assert not ok and "6 GB" in skipped["c"] or "ceiling" in skipped["c"]


def test_self_update_waits_for_the_customer_to_leave(tmp_path, monkeypatch):
    import threading
    logs = []
    monkeypatch.setattr(na, "log", lambda m: logs.append(m))
    a = FakeAgent()
    a.stop, a.inflight, a.inflight_lock, a.work = threading.Event(), 0, threading.Lock(), str(tmp_path)
    state = {"customer": True, "polls": 0}
    a.busy_for_customer = lambda: state["customer"]
    def wait(t):
        state["polls"] += 1
        assert not os.path.exists(tmp_path / "update.flag") or state["customer"] is False
        if state["polls"] == 3:
            state["customer"] = False
    a.stop.wait = wait
    assert _agent_cls().flag_update_when_idle(a, poll=0) is True
    assert state["polls"] == 3 and (tmp_path / "update.flag").exists()
    assert logs.count("update waiting: customer on PC") == 1
