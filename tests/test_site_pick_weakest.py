"""The site controller (fleet_site.Site.pick) sends a request to the WEAKEST free PC that can hold
the model, so the bigger cards stay free for bigger models (review 3, B). Only deployed where the
controller runs (medianet-vm), separately from the hub front."""
import time

import fleet_site
from fleet_placement import PlacementEngine


def test_site_picks_the_weakest_card_that_holds_the_model(tmp_path, monkeypatch):
    site = fleet_site.Site(str(tmp_path / "site"))
    gb = 1_400_000_000
    site.pcs = {"medianet7": {"vram_gb": 8.0, "models": [{"name": "qwen3:1.7b", "size": gb}, {"name": "qwen3:8b", "size": 5_200_000_000}]},
                "medianet1": {"vram_gb": 4.0, "models": [{"name": "qwen3:1.7b", "size": gb}]},
                "medianet2": {"vram_gb": 4.0, "models": [{"name": "qwen3:1.7b", "size": gb}]}}
    monkeypatch.setattr(site, "online", lambda p: True)
    monkeypatch.setattr(site, "effective_yield", lambda n, p: False)
    monkeypatch.setattr(site, "inventory_routing", lambda p: "verified")
    monkeypatch.setattr(site.fst, "_read", lambda: {"nodes": {n: {"status": "approved"} for n in site.pcs}})
    for p in site.pcs.values():
        p["ollama_ok"] = True
    assert site.pick("qwen3:1.7b") == "medianet1"                       # a 4 GB card, not the 8 GB one
    assert site.pick("qwen3:1.7b", exclude={"medianet1"}) == "medianet2"
    assert site.pick("qwen3:8b") == "medianet7"                         # only the 8 GB card holds 8b
    site.pcs["medianet1"]["inflight"] = 1
    site.pcs["medianet2"]["inflight"] = 1
    assert site.pick("qwen3:1.7b") == "medianet7"                       # weak cards busy: the bigger one


def test_site_measured_history_escalates_slow_and_failing(tmp_path, monkeypatch):
    site = fleet_site.Site(str(tmp_path / "site"))
    site.pcs = {name: {"vram_gb": size, "models": [{"name": "m", "size": 1_000_000_000}],
                       "ollama_ok": True} for name, size in (("small", 4), ("large", 8))}
    monkeypatch.setattr(site, "online", lambda p: True)
    monkeypatch.setattr(site, "effective_yield", lambda n, p: False)
    monkeypatch.setattr(site, "inventory_routing", lambda p: "verified")
    monkeypatch.setattr(site.fst, "_read", lambda: {"nodes": {n: {"status": "approved"} for n in site.pcs}})
    assert site._performance_flags("small")["latency_ms"] is None
    assert site.pick("m") == "small"
    site.pcs["small"]["open_until"] = time.time() + 30
    assert site._performance_flags("small")["failing"] is True
    site.pcs["small"]["open_until"] = 0
    for _ in range(3):
        site._record_performance("small", True, 40000)
    assert site.pcs["small"]["slow"] is True
    assert site.pick("m") == "large"
    for _ in range(3):
        site._record_performance("large", False, None)
    assert site.pcs["large"]["failing"] is True
    assert site.pick("m") is None


def test_site_pick_reads_persisted_hot_threshold(tmp_path, monkeypatch):
    db = tmp_path / "placement.db"
    engine = PlacementEngine(str(db))
    monkeypatch.setenv("FLEET_PLACEMENT_DB", str(db))
    site = fleet_site.Site(str(tmp_path / "site"))
    site.pcs = {"small": {"vram_gb": 4, "models": [{"name": "m", "size": 1_000_000_000}],
                          "ollama_ok": True, "gpus": [{"temperature_c": 75}]},
                "large": {"vram_gb": 8, "models": [{"name": "m", "size": 1_000_000_000}],
                          "ollama_ok": True, "gpus": [{"temperature_c": 45}]}}
    monkeypatch.setattr(site, "online", lambda p: True)
    monkeypatch.setattr(site, "effective_yield", lambda n, p: False)
    monkeypatch.setattr(site, "inventory_routing", lambda p: "verified")
    monkeypatch.setattr(site.fst, "_read", lambda: {"nodes": {n: {"status": "approved"} for n in site.pcs}})
    engine.set_setting("hot_temp_c", 70)
    assert site.pick("m") == "large"
    engine.set_setting("hot_temp_c", 90)
    assert site.pick("m") == "small"
    engine.close()
