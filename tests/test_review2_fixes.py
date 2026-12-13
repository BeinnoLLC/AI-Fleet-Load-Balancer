"""Second review: failed hosts never become trials, empty verified lists, live-view masking, defensive env."""
import importlib
import time
from types import SimpleNamespace

import fleet_admission as fa
import fleet_live_view as lv
from tests.test_routing_review_fixes import K, SMALL, host, plan, legacy_pc

G1 = "http://vulcan-g1:11445"


def test_host_failed_for_this_request_is_never_a_last_resort_trial():
    rows = [host("vulcan-g1", 11445, "RTX 3090", 24, 3, circuit="half_open")]
    p = plan(rows, G1, excluded={G1: "already failed this request"})
    assert p.choices == [] and p.candidates == []
    assert p.report[G1]["reason"] == "already failed this request"


def test_explicitly_empty_verified_inventory_means_no_models():
    pc = legacy_pc(1, model_inventory_source="own_ollama", model_inventory_status="verified", model_inventory=[])
    rows, source, why = fa.member_inventory(pc)
    assert rows == [] and source == "verified"
    assert fa.controller_members([pc], SMALL, 0.5, K)[0] == 0


def test_live_view_waiter_targets_come_from_choices_and_never_show_urls():
    names = {"http://sonic:11435": "sonic"}
    name_of = lv.safe_names(lambda u: names.get(u, u))
    w = SimpleNamespace(url="http://sonic:11435", choices=lambda: [("http://sonic:11435", 1), ("http://10.0.0.9:11444", 1)])
    urls = lv._waiter_urls(w)
    assert urls == ["http://sonic:11435", "http://10.0.0.9:11444"]
    assert [name_of(u) for u in urls] == ["sonic", lv.UNNAMED]
    single = SimpleNamespace(url="http://sonic:11435", choices=None)
    assert lv._waiter_urls(single) == ["http://sonic:11435"]
    assert lv._device_id("url:http://192.168.1.12:11445") == "url:unnamed"
    assert lv.host_label("vulcan-g1") == "vulcan-g1"
    assert lv.scrub("routed to http://192.168.1.12:11445 ok", name_of) == "routed to unnamed host ok"


def test_bad_route_expire_env_falls_back(monkeypatch):
    import dashboard_api
    monkeypatch.setenv("FLEET_ROUTE_EXPIRE_S", "ten minutes")
    assert dashboard_api._route_expire_s() == 600.0
    monkeypatch.setenv("FLEET_ROUTE_EXPIRE_S", "-5")
    assert dashboard_api._route_expire_s() == 600.0
    monkeypatch.setenv("FLEET_ROUTE_EXPIRE_S", "120")
    assert dashboard_api._route_expire_s() == 120.0
