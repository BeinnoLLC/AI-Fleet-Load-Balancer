"""RAM offload placements: read/first-token budget x OFFLOAD_TIMEOUT_FACTOR (capped), flag carried on live route records, chip rendered."""
import re
import time

import fleet_live_view
import fleet_vramfit as vf
from dashboard_api import route_event, route_fields
from dashboard_page import DASHBOARD_HTML
from event_log import EventLog


def test_only_offload_is_scaled():
    assert vf.scale_timeout(3600, "vram", 7200) == 3600
    assert vf.scale_timeout(3600, None, 7200) == 3600
    assert vf.scale_timeout(100, "offload", None) == 100 * vf.OFFLOAD_TIMEOUT_FACTOR


def test_offload_scaling_is_capped_and_never_shorter():
    assert vf.scale_timeout(3600, "offload", 7200) == 7200            # 3x would be 10800: the hard cap wins
    assert vf.scale_timeout(100, "offload", 250) == 250               # client cap below 3x
    assert vf.scale_timeout(3600, "offload", 600) == 3600             # a cap under the normal budget never shortens it


def test_hard_cap_global_and_client():
    assert vf.hard_cap_s(env={}) == vf.DEFAULT_HARD_MAX_S
    assert vf.hard_cap_s(env={"FLEET_REQUEST_HARD_MAX_S": "1800"}) == 1800
    assert vf.hard_cap_s("900", env={"FLEET_REQUEST_HARD_MAX_S": "1800"}) == 900      # the client may only lower it
    assert vf.hard_cap_s("99999", env={"FLEET_REQUEST_HARD_MAX_S": "1800"}) == 1800   # never raise it
    assert vf.hard_cap_s("junk", env={}) == vf.DEFAULT_HARD_MAX_S
    assert vf.hard_cap_s(env={"FLEET_REQUEST_HARD_MAX_S": "0"}) == vf.DEFAULT_HARD_MAX_S


def test_front_wires_the_scaled_budget_only_for_offload():
    src = open("ollama_front.py").read()
    assert 'if place["offload"]:' in src and "vramfit.scale_timeout(base, \"offload\"" in src
    assert 'place["offload"] = bool(' in src and "offload=place[\"offload\"]" in src
    # in-VRAM branch is the original remaining-budget line
    assert "return max(0.01, deadline - time.monotonic())" in src


def _events(tmp_path):
    return EventLog(str(tmp_path / "ev.db"))


def test_route_event_carries_offload_flag(tmp_path):
    ev = _events(tmp_path)
    now = time.time()
    route_event(ev, "r-off", "big:30b", "started", device="server:Raider", queued_at=now - 2, started_at=now - 1, offload=True)
    route_event(ev, "r-vram", "small:7b", "started", device="server:Raider", queued_at=now - 2, started_at=now - 1)
    routes = {r["request_id"]: r for r in fleet_live_view.read_routes(str(tmp_path / "ev.db"), time.time())}
    assert routes["r-off"]["offload"] is True
    assert not routes["r-vram"].get("offload")
    assert "offload" not in route_fields(1, now, "route", '{"state":"started"}', None, None)


def test_live_record_and_chip_carry_offload(tmp_path):
    ev = _events(tmp_path)
    now = time.time()
    route_event(ev, "r-off", "big:30b", "started", device="server:Raider", queued_at=now - 2, started_at=now - 1, offload=True)
    item = fleet_live_view.read_routes(str(tmp_path / "ev.db"), time.time())[0]
    dec = fleet_live_view._decorate_route(item, {}, time.time())
    assert dec["offload"] is True
    chip = fleet_live_view._chip({**dec, "from_device_name": None}, time.time())
    assert chip["offload"] is True
    plain = fleet_live_view._chip({**dec, "offload": False, "from_device_name": None}, time.time())
    assert "offload" not in plain


def test_page_renders_chip_with_tooltip_on_cards_and_rows():
    tip = "Runs partly in system RAM: slower, fits a bigger model"
    assert tip in DASHBOARD_HTML
    assert "function flOffChip" in DASHBOARD_HTML
    # route card (task brick) and request row both use the one chip, only when the record says offload
    assert "(o.offload?flOffChip():'')" in DASHBOARD_HTML
    assert "offload:!!c.offload" in DASHBOARD_HTML
    assert re.search(r"flJobModel=\(m,off\)=>.*\(off\?flOffChip\(\):''\)", DASHBOARD_HTML)
