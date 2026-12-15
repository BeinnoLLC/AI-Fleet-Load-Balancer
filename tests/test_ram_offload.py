"""RAM offload: the fit rule (VRAM + reserved RAM), routing order (fully-in-VRAM hosts first), llama-server backend, dashboard chip."""
import fleet_admission as fa
import fleet_vramfit as vf
from tests.test_fleet_admission import K, host, plan, url

GB = 1e9
BIG = 30.0   # needs 30*1.2+1.5 = 37.5 GB: over a 24 GB card, inside 24 GB + 64 GB of RAM


def test_default_is_vram_only():
    assert vf.ram_offload_mb(env={}) == 0
    assert vf.fit_class(BIG * GB, 24 * 1024, 0) == "no"
    assert vf.fit_class(10 * GB, 24 * 1024, 0) == "vram"


def test_offload_needs_vram_plus_reserved_ram():
    assert vf.fit_class(BIG * GB, 24 * 1024, 64 * 1024) == "offload"
    assert vf.fit_class(BIG * GB, 24 * 1024, 8 * 1024) == "no"          # RAM budget too small
    assert vf.fit_class(80 * GB, 24 * 1024, 64 * 1024) == "no"          # 97.5 GB needed > 88 GB
    ok, mode = vf.model_fits_offload(BIG * GB, 24 * 1024, 64 * 1024)
    assert (ok, mode) == (True, "offload")


def test_cafe_pcs_never_offload():
    assert vf.fit_class(8 * GB, 8 * 1024, 64 * 1024, pc=True) == "no"
    assert vf.fit_class(BIG * GB, 24 * 1024, 64 * 1024, pc=True) == "no"


def test_unknown_vram_or_size():
    assert vf.fit_class(None, 24 * 1024, 0) == "vram"
    assert vf.fit_class(BIG * GB, None, 64 * 1024) == "no"


def test_env_per_host_map_and_default():
    env = {"FLEET_RAM_OFFLOAD_HOSTS": "raider=65536, 192.168.1.12=32768", "FLEET_RAM_OFFLOAD_MB": "1000"}
    assert vf.ram_offload_mb("http://raider:11434", env) == 65536
    assert vf.ram_offload_mb("192.168.1.12", env) == 32768
    assert vf.ram_offload_mb("sonic", env) == 1000
    assert vf.ram_offload_mb("sonic", {}) == 0


def _rows():
    return [host("raider", 11434, "RTX 4090", 24, 3, is_self=True, ram_offload_mb=64 * 1024, models=("big:30b",)),
            host("vulcan-g0", 11444, "RTX 3090", 48, 2, models=("big:30b",))]


def test_fully_in_vram_host_is_tried_before_the_offload_host():
    rows = _rows()
    p = plan(rows, "big:30b", "raider", {}, BIG, tier="heavy")
    assert p.report[url("raider", rows)]["offload"] is True
    assert p.report[url("vulcan-g0", rows)]["offload"] is False
    assert p.candidates.index(url("vulcan-g0", rows)) < p.candidates.index(url("raider", rows))
    assert fa.scores(p)["raider"].get("offload") is True and "offload" not in fa.scores(p)["vulcan-g0"]


def test_without_a_budget_nothing_is_marked_offload():
    rows = [host("raider", 11434, "RTX 4090", 24, 3, is_self=True)]
    p = plan(rows, "big:30b", "raider", {}, BIG, tier="heavy")
    assert p.report[url("raider", rows)]["offload"] is False


def test_llama_server_backend_only_takes_v1_paths():
    rows = [host("raider", 11434, "RTX 4090", 24, 3, is_self=True),
            host("ink", 8080, "RTX 4090", 24, 1, backend="llama_server", models=("inkling-2-mini",))]
    native = plan(rows, "inkling-2-mini", "raider", {}, 8.0, tier="heavy", path="/api/chat")
    assert "OpenAI API" in native.report[url("ink", rows)]["reason"]
    v1 = plan(rows, "inkling-2-mini", "raider", {}, 8.0, tier="heavy", path="/v1/chat/completions")
    assert v1.report[url("ink", rows)]["reason"] is None or "OpenAI" not in str(v1.report[url("ink", rows)]["reason"])
    assert url("ink", rows) in v1.candidates


def test_dashboard_marks_ram_offload():
    from dashboard_page import DASHBOARD_HTML
    assert "RAM offload" in DASHBOARD_HTML
