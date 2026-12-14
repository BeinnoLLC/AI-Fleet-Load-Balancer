"""Per-PC model lists from Medianet (0008): each PC's own Ollama list drives routing and the UI.

Controller side (fleet_site_pcmodels): node entries carry pc_models from the PC's own /api/tags.
Hub side (site_pc_models.PcModelBook): stored in SQLite (pc_model_lists, never pruned), mapped to the
inventory provenance contract, and once a PC has sent its own list it never falls back to the
controller's combined list. No network beyond 127.0.0.1.
"""

import fleet_admission as fa
from fleet_store import FleetStore
from site_pc_models import PcModelBook

NAS = [{"name": "qwen3:1.7b", "size": 1_400_000_000, "digest": "a"}, {"name": "qwen3:8b", "size": 5_200_000_000, "digest": "b"}]


def node(name, **kw):
    return {"name": name, "online": True, "status": "approved", "ollama_ok": True, "vram_gb": 8.0,
            "gpus": [{"name": "RTX 3070", "memory_total_mb": 8192, "memory_used_mb": 0, "temperature_c": 45}], **kw}


def own(rows, at):
    return {"pc_models": rows, "pc_models_at": at, "pc_models_source": "pc_ollama_tags"}


def test_per_pc_list_is_stored_verified_and_drives_routing(tmp_path):
    store = FleetStore(str(tmp_path / "events.db"))
    book = PcModelBook(store)
    now = 1_000_000.0
    frame = [node("medianet1", models=NAS, **own([NAS[0]], now - 5)), node("medianet6", models=NAS, **own(NAS, now - 5))]
    out = book.apply("medianet-vm", frame, now=now)
    m1 = out[0]
    assert m1["model_inventory_source"] == "own_ollama" and m1["model_inventory_routing"] == "verified"
    assert [m["name"] for m in m1["routable_models"]] == ["qwen3:1.7b"] and m1["pc_models_count"] == 1
    assert m1["model_inventory_at"] == now - 5 and m1["pc_models_stored"] is False
    assert frame[0]["models"] == NAS                                    # the input frame is not modified
    # Routing uses each PC's own list: medianet1 lacks qwen3:8b although the combined list has it.
    tok = fa.REQUEST_VARIANT.set(None)
    try:
        slots, eligible, skipped = fa.controller_members(out, "qwen3:8b", 5.2, fa.knobs(), aggregate=NAS)
    finally:
        fa.REQUEST_VARIANT.reset(tok)
    assert [g["name"] for g in eligible] == ["medianet6"] and skipped["medianet1"] == "model not on this PC"
    rows = store.db.execute("SELECT site, pc, collected_at, source, model_count FROM pc_model_lists ORDER BY id").fetchall()
    assert [tuple(r) for r in rows] == [("medianet-vm", "medianet1", now - 5, "pc_ollama_tags", 1),
                                        ("medianet-vm", "medianet6", now - 5, "pc_ollama_tags", 2)]


def test_once_reported_a_pc_never_falls_back_and_ages_out_for_routing(tmp_path):
    store = FleetStore(str(tmp_path / "events.db"))
    book = PcModelBook(store)
    t0 = 2_000_000.0
    book.apply("medianet-vm", [node("medianet1", models=NAS, **own([NAS[0]], t0))], now=t0)
    # A later heartbeat omits the per-PC list but still carries the controller's combined list.
    later = book.apply("medianet-vm", [node("medianet1", models=NAS)], now=t0 + 120)[0]
    assert [m["name"] for m in later["models"]] == ["qwen3:1.7b"]       # its own last list, not the NAS list
    assert later["pc_models_stored"] is True and later["model_inventory_at"] == t0
    assert later["model_inventory_routing"] == "stale_grace" and later["model_inventory_age_s"] == 120
    old = book.apply("medianet-vm", [node("medianet1", models=NAS)], now=t0 + 601)[0]
    assert old["model_inventory_routing"] == "stale" and old["routable_models"] == []
    assert [m["name"] for m in old["models"]] == ["qwen3:1.7b"]          # still shown, with its age
    slots, eligible, skipped = fa.controller_members([old], "qwen3:1.7b", 1.4, fa.knobs(), aggregate=NAS)
    assert slots == 0 and skipped["medianet1"] == "inventory stale"
    # The same after a restart: the stored list is loaded and still wins over the combined list.
    again = PcModelBook(FleetStore(str(tmp_path / "events.db"))).apply("medianet-vm", [node("medianet1", models=NAS)], now=t0 + 30)[0]
    assert [m["name"] for m in again["models"]] == ["qwen3:1.7b"] and again["model_inventory_routing"] == "verified"


def test_a_pc_that_never_sent_a_list_keeps_the_labelled_fallback(tmp_path):
    book = PcModelBook(FleetStore(str(tmp_path / "events.db")))
    legacy = node("medianet3", models=NAS)
    out = book.apply("medianet-vm", [legacy], now=5_000.0)[0]
    assert out is legacy and "pc_models_source" not in out
    rows, source, why = fa.member_inventory(out, aggregate=NAS)
    assert source == "controller_legacy" and why is None                 # reported, never verified
    p = fa.plan([{"name": "medianet-vm", "url": "http://mv", "online": True, "cap": 1, "members": [out], "models": NAS}],
                model="qwen3:1.7b", primary=None, tier="light", size_gb=1.4, counts={}, loaded=set(), excluded={},
                remaining_s=20, hermes=False)
    assert "(reported by controller)" in p.why() or "medianet3 (reported by controller)" in str(p.report["http://mv"]["pcs"])


def test_store_appends_on_change_and_periodically_never_prunes(tmp_path, monkeypatch):
    monkeypatch.setenv("FLEET_PC_MODELS_PERSIST_S", "300")
    store = FleetStore(str(tmp_path / "events.db"))
    book = PcModelBook(store)
    t = 3_000_000.0
    for dt_s in (0, 10, 20):                                             # same list: one row
        book.apply("mv", [node("medianet1", **own(NAS, t + dt_s))], now=t + dt_s)
    book.apply("mv", [node("medianet1", **own([NAS[0]], t + 30))], now=t + 30)   # changed: a row
    book.apply("mv", [node("medianet1", **own([NAS[0]], t + 400))], now=t + 400)  # unchanged, 370 s later: a row
    counts = [r[0] for r in store.db.execute("SELECT model_count FROM pc_model_lists ORDER BY id")]
    assert counts == [2, 1, 1]
    assert [h["model_count"] for h in store.pc_model_history("mv", "medianet1")] == [1, 1, 2]
    assert store.db.execute("SELECT count(*) FROM schema_version").fetchone()[0] == 3


def test_agent_own_list_counts_as_per_pc(tmp_path):
    book = PcModelBook(FleetStore(str(tmp_path / "events.db")))
    n = node("medianet1", model_inventory_source="own_ollama", model_inventory_status="verified", model_inventory_at=100.0,
             model_inventory=[NAS[1]], models=[NAS[1]])
    out = book.apply("mv", [n], now=110.0)[0]
    assert out["pc_models_source"] == "agent_own_ollama" and out["model_inventory_routing"] == "verified"
