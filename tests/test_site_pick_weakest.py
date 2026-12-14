"""The site controller (fleet_site.Site.pick) sends a request to the WEAKEST free PC that can hold
the model, so the bigger cards stay free for bigger models (review 3, B). Only deployed where the
controller runs (medianet-vm), separately from the hub front."""
import fleet_site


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
