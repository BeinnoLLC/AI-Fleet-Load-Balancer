"""Live view / device rows show each Medianet PC's own list, its count and its age (0008)."""
import time
from types import SimpleNamespace

import device_tests as dt
from site_pc_models import PcModelBook
from tests.test_site_pc_models import NAS, node, own


def test_live_cards_show_each_pcs_list_and_age():
    now = time.time()
    book = PcModelBook()
    fresh = book.apply("mv", [node("medianet1", **own([NAS[0]], now - 3))], now=now)[0]
    stale = book.apply("mv", [node("medianet2", **own(NAS, now - 900))], now=now)[0]
    sessions = {"mv": SimpleNamespace(state_received_monotonic=time.monotonic(),
                                      state={"supports_device_targeting": True, "nodes": [fresh, stale]})}
    devs = {d["name"]: d for d in dt.inventory([], {"sites": [{"name": "mv", "online": True, "pcs": [fresh, stale]}]}, sessions)["devices"]}
    one, two = devs["medianet1"], devs["medianet2"]
    assert one["models_collected"] is True and [m["name"] for m in one["models"]] == ["qwen3:1.7b"]
    assert one["pc_models_source"] == "pc_ollama_tags" and one["model_inventory_at"] == now - 3
    assert two["models_collected"] is False and two["model_inventory_status"] == "stale"
    assert len(two["models"]) == 2 and two["model_inventory_age_s"] >= 900   # shown with its age, not routed
