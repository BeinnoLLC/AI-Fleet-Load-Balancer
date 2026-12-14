"""Hub side of SPEC_LOADED / SPEC_ATTRIB: loaded models per PC, per-PC busy state, request -> PC attribution, page + sample."""
import importlib.util
import os
import shutil
import subprocess
import time

import pytest

import device_tests
import fleet_live_view
from dashboard_api import route_event
from dashboard_page import DASHBOARD_HTML
from tests.test_fleet_live_pcs import NODE, SITE, _script, by_name, inventory, pc_row
from tests.test_fleet_live_pcs import build as _build

CTRL = "controller:" + SITE
HEADER, BUSY, DEVICE = "x-served-by header", "controller per-PC busy state (unambiguous)", "route device is the PC"


def build(tmp_path, *args, **kw):
    """One events database per call, so a test can build several scenarios."""
    sub = tmp_path / f"db{next(_N)}"
    sub.mkdir()
    return _build(sub, *args, **kw)


_N = iter(range(10_000))


def aged(fn, ts):
    """Run a route_event call, then move that event's timestamp back (an old, never-finished request)."""
    def run(log):
        fn(log)
        log._conn.execute("UPDATE events SET ts=? WHERE id=(SELECT MAX(id) FROM events)", (ts,))
        log._conn.commit()
    return run


def ps(*names):
    return [{"name": n, "size_vram": 1_500_000_000, "expires_at": "2026-12-14T07:00:00Z"} for n in names]


def pcs_with(now, **per_pc):
    """Eleven controller node rows; per_pc maps 'medianetN' to extra keys (inflight, loaded, ...)."""
    rows = [pc_row(n, now) for n in range(1, 12)]
    for r in rows:
        r.update(per_pc.get(r["name"], {}))
    return inventory(rows)


def started(rid, model, now, pc=None, device=CTRL, age=5):
    return lambda l: route_event(l, rid, model, "started", device=device, queued_at=now - age - 1, started_at=now - age, pc=pc)


# ---- hub inventory row: loaded / loaded_at / inflight pass-through --------------------------------------------------

def test_inventory_row_passes_loaded_models_and_time_through_sanitised():
    now = time.time()
    garbage = ps("gemma3:1b") + [{"nope": 1}, "junk", {"name": ""}, {"name": 7}, {"name": "x" * 90, "size_vram": -4, "expires_at": 5}]
    data = inventory([pc_row(1, now, loaded=garbage, loaded_at=now - 2, inflight=2), pc_row(2, now, loaded=[], loaded_at=now - 1, inflight=0),
                      pc_row(3, now), pc_row(4, now, loaded="nope", loaded_at="x")])
    rows = {d["name"]: d for d in data["devices"] if d["kind"] == "pc"}
    one = rows["medianet1"]
    assert one["loaded_models"][0] == {"name": "gemma3:1b", "size_vram": 1_500_000_000, "expires_at": "2026-12-14T07:00:00Z"}
    assert one["loaded_models"][1] == {"name": "x" * 60, "size_vram": None, "expires_at": None} and len(one["loaded_models"]) == 2
    assert one["loaded_models_at"] == pytest.approx(now - 2) and one["inflight"] == 2
    assert rows["medianet2"]["loaded_models"] == [] and rows["medianet2"]["inflight"] == 0
    assert rows["medianet3"]["loaded_models"] is None and rows["medianet3"]["loaded_models_at"] is None     # older controller: key absent
    assert rows["medianet4"]["loaded_models"] is None and rows["medianet4"]["loaded_models_at"] is None
    ctrl = next(d for d in data["devices"] if d["kind"] == "controller")
    assert ctrl["loaded_models"] is None and ctrl["loaded_models_at"] is None


def test_inventory_row_caps_loaded_models_at_twenty():
    data = inventory([pc_row(1, loaded=ps(*[f"m{i}" for i in range(40)]), loaded_at=time.time())])
    assert len(next(d for d in data["devices"] if d["kind"] == "pc")["loaded_models"]) == 20


# ---- /fleet/live pcs: loaded models and per-PC busy state ------------------------------------------------------------

def test_pcs_carry_loaded_models_with_source_and_age(tmp_path):
    now = time.time()
    data = build(tmp_path, pcs_with(now, medianet1={"loaded": ps("a:1", "b:2"), "loaded_at": now - 12},
                                    medianet2={"loaded": [], "loaded_at": now - 3}, medianet11={"loaded": None, "loaded_at": None}), now=now)
    pcs = by_name(data)
    assert pcs["medianet1"]["loaded_models"] == ["a:1", "b:2"] and pcs["medianet1"]["loaded_source"] == "controller report (Ollama /api/ps)"
    assert 11 <= pcs["medianet1"]["loaded_age_s"] <= 14
    assert pcs["medianet2"]["loaded_models"] == [] and pcs["medianet2"]["loaded_source"] == "controller report (Ollama /api/ps)"
    for n in ("medianet3", "medianet11"):          # older controller / offline PC: never invented
        assert pcs[n]["loaded_models"] is None and pcs[n]["loaded_source"] == "not collected" and pcs[n]["loaded_age_s"] is None
    placeholder = by_name(build(tmp_path, inventory([pc_row(n, now) for n in range(1, 11)]), now=now))["medianet11"]
    assert placeholder["reported"] is False and placeholder["loaded_models"] is None and placeholder["loaded_source"] == "not collected"
    assert "loaded" not in str(by_name(data)["medianet1"].get("loaded_models_detail"))


def test_pc_inflight_comes_from_the_controller_else_from_route_events(tmp_path):
    now = time.time()
    events = [started("r-hdr", "m1", now, pc="medianet2"), started("r-dev", "m2", now, pc=None, device="medianet4")]
    data = build(tmp_path, pcs_with(now, medianet1={"inflight": 0}, medianet2={"inflight": 3}, medianet4={}), events, now=now)
    pcs = by_name(data)
    assert (pcs["medianet1"]["inflight_count"], pcs["medianet1"]["inflight_source"], pcs["medianet1"]["inflight_unmatched"]) == (0, "controller per-PC busy state", 0)
    two = pcs["medianet2"]
    assert two["inflight_count"] == 3 and two["inflight_source"] == "controller per-PC busy state" and two["inflight_unmatched"] == 2 and len(two["inflight"]) == 1
    assert two["state"] == "in_use"
    four = pcs["medianet4"]                          # controller sent no inflight: the attributed chips count, from route events
    assert four["inflight_count"] == 1 and four["inflight_source"] == "route events" and four["inflight_unmatched"] is None
    assert four["inflight"][0]["attribution_basis"] == DEVICE


def test_controller_busy_state_marks_a_pc_in_use_without_any_route_event(tmp_path):
    now = time.time()
    pcs = by_name(build(tmp_path, pcs_with(now, medianet6={"inflight": 1}), now=now))
    assert pcs["medianet6"]["state"] == "in_use" and pcs["medianet6"]["inflight"] == [] and pcs["medianet6"]["inflight_unmatched"] == 1
    off = by_name(build(tmp_path, pcs_with(now, medianet11={"inflight": 4}), now=now))["medianet11"]   # offline PC: a stale busy count is not trusted
    assert off["state"] == "offline" and off["inflight_source"] == "route events" and off["inflight_unmatched"] is None


# ---- attribution: header, unambiguous busy state, site row -----------------------------------------------------------

def test_path_one_header_names_the_pc_and_the_chip_says_so(tmp_path):
    now = time.time()
    data = build(tmp_path, pcs_with(now, medianet3={"inflight": 1}), [started("r1", "qwen3:4b", now, pc="medianet3")], now=now)
    pc = by_name(data)["medianet3"]
    assert [(c["request_id"], c["attribution_basis"]) for c in pc["inflight"]] == [("r1", HEADER)]
    assert pc["inflight_count"] == 1 and pc["inflight_unmatched"] == 0 and pc["state"] == "in_use"
    assert data["sites"][0]["inflight"] == [] and data["unattributed_inflight"] == []


def test_path_two_unambiguous_busy_pc_gets_the_route(tmp_path):
    now = time.time()
    data = build(tmp_path, pcs_with(now, medianet7={"inflight": 1}), [started("r7", "m3", now)], now=now)    # m3 is in medianet7's verified list
    pcs = by_name(data)
    chip = pcs["medianet7"]["inflight"][0]
    assert chip["request_id"] == "r7" and chip["attribution_basis"] == BUSY
    assert pcs["medianet7"]["inflight_count"] == 1 and pcs["medianet7"]["inflight_unmatched"] == 0
    assert data["sites"][0]["inflight"] == [] and data["sites"][0]["inflight_count"] == 0 and data["unattributed_inflight"] == []
    route = next(r for r in data["routes"] if r["request_id"] == "r7")
    assert route["pc"] == "medianet7" and route["device_name"] == "medianet7"


def test_path_two_needs_the_model_when_the_inventory_is_verified(tmp_path):
    now = time.time()
    data = build(tmp_path, pcs_with(now, medianet7={"inflight": 1}), [started("r7", "not-on-this-pc:9b", now)], now=now)
    assert by_name(data)["medianet7"]["inflight"] == [] and by_name(data)["medianet7"]["inflight_unmatched"] == 1
    assert [c["request_id"] for c in data["sites"][0]["inflight"]] == ["r7"]
    # an unverified list proves nothing either way: the busy state alone decides
    legacy = {"model_inventory_status": None, "model_inventory_source": None, "model_inventory": [{"name": "other"}], "model_inventory_at": None}
    data = build(tmp_path, pcs_with(now, medianet7={"inflight": 1, **legacy}), [started("r7", "not-on-this-pc:9b", now)], now=now)
    assert [c["attribution_basis"] for c in by_name(data)["medianet7"]["inflight"]] == [BUSY]


def test_ambiguous_cases_are_never_guessed(tmp_path):
    now = time.time()
    # several routes through the controller, one busy PC
    data = build(tmp_path, pcs_with(now, medianet7={"inflight": 1}), [started("a", "m3", now), started("b", "m4", now)], now=now)
    assert all(p["inflight"] == [] for p in data["pcs"]) and data["sites"][0]["inflight_count"] == 2
    # one route, several busy PCs
    data = build(tmp_path, pcs_with(now, medianet7={"inflight": 1}, medianet8={"inflight": 1}), [started("a", "m3", now)], now=now)
    assert all(p["inflight"] == [] for p in data["pcs"]) and data["sites"][0]["inflight_count"] == 1
    assert by_name(data)["medianet7"]["inflight_unmatched"] == 1 and by_name(data)["medianet8"]["inflight_unmatched"] == 1
    # one route, nobody reports busy
    data = build(tmp_path, pcs_with(now), [started("a", "m3", now)], now=now)
    assert all(p["inflight"] == [] for p in data["pcs"]) and data["sites"][0]["inflight_count"] == 1
    # one route that has not been sent yet ("routed"): the busy PC may still be finishing something else
    data = build(tmp_path, pcs_with(now, medianet7={"inflight": 1}),
                 [lambda l: route_event(l, "a", "m3", "routed", device=CTRL, queued_at=now - 3)], now=now)
    assert all(p["inflight"] == [] for p in data["pcs"])
    # an offline PC's count never counts
    data = build(tmp_path, pcs_with(now, medianet11={"inflight": 1}), [started("a", "m3", now)], now=now)
    assert by_name(data)["medianet11"]["inflight"] == [] and data["sites"][0]["inflight_count"] == 1


def test_header_and_busy_state_work_together_but_never_double_count(tmp_path):
    now = time.time()
    events = [started("h", "qwen3:4b", now, pc="medianet3"), started("u", "m3", now)]
    data = build(tmp_path, pcs_with(now, medianet3={"inflight": 1}, medianet7={"inflight": 1}), events, now=now)
    pcs = by_name(data)
    assert [(c["request_id"], c["attribution_basis"]) for c in pcs["medianet3"]["inflight"]] == [("h", HEADER)]
    assert [(c["request_id"], c["attribution_basis"]) for c in pcs["medianet7"]["inflight"]] == [("u", BUSY)]
    # medianet3 already explained by the header route: it is not a second candidate for the unnamed one
    events = [started("h", "qwen3:4b", now, pc="medianet3"), started("u", "m3", now)]
    data = build(tmp_path, pcs_with(now, medianet3={"inflight": 1}), events, now=now)
    assert by_name(data)["medianet3"]["inflight_count"] == 1 and len(by_name(data)["medianet3"]["inflight"]) == 1
    assert [c["request_id"] for c in data["sites"][0]["inflight"]] == ["u"]
    # but if medianet3 is also running something unnamed on top of the header request (count 2), it is the only candidate
    data = build(tmp_path, pcs_with(now, medianet3={"inflight": 2}), events, now=now)
    assert sorted(c["request_id"] for c in by_name(data)["medianet3"]["inflight"]) == ["h", "u"]


def test_route_whose_device_is_the_pc_has_that_basis_and_unknown_header_names_stay_on_the_site(tmp_path):
    now = time.time()
    events = [started("d", "m1", now, device="medianet4"), started("x", "m2", now, pc="not-a-known-pc")]
    data = build(tmp_path, pcs_with(now), events, now=now)
    assert [c["attribution_basis"] for c in by_name(data)["medianet4"]["inflight"]] == [DEVICE]
    assert [c["request_id"] for c in data["sites"][0]["inflight"]] == ["x"]


def test_header_name_is_looked_up_in_the_controllers_own_site(tmp_path):
    now = time.time()
    other = {"name": "medianet-lab", "online": True, "tunnel": True, "pcs": [pc_row(3, now, name="medianet3", node_id="medianet3", inflight=0)]}
    devices = device_tests.inventory([], {"sites": [{"name": SITE, "online": True, "tunnel": True, "pcs": [pc_row(n, now) for n in range(1, 12)]}, other]}, {})
    data = build(tmp_path, devices, [started("a", "m", now, pc="medianet3", device="controller:medianet-lab")], now=now)
    chips = {(p["site"], p["name"]): len(p["inflight"]) for p in data["pcs"]}
    assert chips[("medianet-lab", "medianet3")] == 1 and chips[(SITE, "medianet3")] == 0


# ---- site row and the generic "Device not reported" box --------------------------------------------------------------

def test_controller_routes_never_appear_as_device_not_reported(tmp_path):
    now = time.time()
    events = [started("c1", "m3", now), started("c2", "m4", now), started("nodev", "m5", now, device=None),
              aged(lambda l: route_event(l, "old", "m6", "started", device=CTRL, queued_at=now - 2000, started_at=now - 1999), now - 2000)]
    for devices in (pcs_with(now, medianet7={"inflight": 1}, medianet8={"inflight": 1}), None):
        data = build(tmp_path, devices, events, now=now)
        assert [u["request_id"] for u in data["unattributed_inflight"]] == ["nodev"]
        site = next(s for s in data["sites"] if s["name"] == SITE)
        assert sorted(c["request_id"] for c in site["inflight"]) == ["c1", "c2"] and site["inflight_count"] == 2
        old = next(x for x in data["not_reported"] if x["request_id"] == "old")
        assert old["site"] == SITE and old["device_reported"] is False and old["device"] == SITE
    assert data["collected"]["pcs"] is False and data["pcs"] == []         # no inventory at all: the site row still exists


def test_stale_route_on_a_pc_keeps_the_device_text(tmp_path):
    now = time.time()
    ev = [aged(lambda l: route_event(l, "old", "m6", "started", device="medianet4", queued_at=now - 2000, started_at=now - 1999), now - 2000)]
    x = build(tmp_path, pcs_with(now), ev, now=now)["not_reported"][0]
    assert x["device_reported"] is True and x["device"] == "medianet4" and x["site"] == SITE


def test_no_route_feed_keeps_site_and_pc_counts_unknown_but_controller_busy_is_still_shown(tmp_path, monkeypatch):
    now = time.time()
    monkeypatch.setattr(fleet_live_view, "read_routes", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db")))
    data = build(tmp_path, pcs_with(now, medianet7={"inflight": 2}), now=now)
    seven = by_name(data)["medianet7"]
    assert seven["inflight_count"] == 2 and seven["inflight_unmatched"] == 2 and seven["inflight"] == []
    assert data["sites"][0]["inflight_count"] is None


# ---- page ------------------------------------------------------------------------------------------------------------

NODE_LOADED = r"""
// --- every PC card carries the host-card telemetry block incl. Loaded now (per-field not collected)
let h=flPcCardHTML(pc({loaded_models:['qwen3:4b','gemma3:1b'],loaded_source:'controller report (Ollama /api/ps)',loaded_age_s:4}),epoch);
assert(h.includes('<div class="fl-k">Loaded now</div>')&&h.includes('<span title="qwen3:4b">qwen3:4b</span>')&&h.includes('gemma3:1b')&&!h.includes('as of'));
assert(h.includes('GPU 0 · GTX 1650')&&h.includes('55°C')&&h.includes('<b>1.5</b> / 4 GB')&&h.includes('util 40%')&&h.includes('fl-vram')&&h.includes('tok/s not collected')&&h.includes('queue not collected'));
noBad(h);
assert(flPcCardHTML(pc({loaded_models:[],loaded_age_s:3}),epoch).includes('none loaded'));
assert(flPcCardHTML(pc({loaded_models:null}),epoch).includes('<div class="fl-models"><span>not collected</span></div>'));
assert(flPcCardHTML(pc({}),epoch).includes('<div class="fl-models"><span>not collected</span></div>'));
assert(flPcCardHTML(pc({loaded_models:['a'],loaded_age_s:400}),epoch).includes('as of 7m old'));
h=flPcCardHTML(pc({loaded_models:['<img src=x>']}),epoch);assert(!h.includes('<img')&&h.includes('&lt;img'));
// per-field not collected, each independently
h=flPcCardHTML(pc({gpus:[{index:0,name:'NVIDIA GeForce RTX 3070',memory_total_mb:8192,memory_used_mb:2048,utilization_pct:null,temperature_c:null}]}),epoch);
assert(h.includes('temp not collected')&&h.includes('util not collected')&&h.includes('<b>2.0</b> / 8 GB'));noBad(h);
h=flPcCardHTML(pc({gpus:[{index:0,name:'X',memory_total_mb:8192,memory_used_mb:null,utilization_pct:30,temperature_c:60}]}),epoch);
assert(h.includes('used not collected / 8 GB')&&h.includes('util 30%')&&h.includes('60°C'));noBad(h);
h=flPcCardHTML(pc({gpus:[{index:0,name:'X',memory_total_mb:null,memory_used_mb:2048,utilization_pct:30,temperature_c:60}]}),epoch);
assert(h.includes('<b>2.0</b> GB / total not collected'));noBad(h);
h=flPcCardHTML(pc({gpus:[{index:0,name:null,memory_total_mb:null,memory_used_mb:null,utilization_pct:null,temperature_c:null}]}),epoch);
assert(h.includes('name not collected')&&h.includes('temp not collected')&&h.includes('VRAM not collected')&&h.includes('util not collected'));noBad(h);
// no GPU row at all still shows the block, field by field
h=flPcCardHTML(pc({gpus:[],gpu_reported:false}),epoch);
assert(h.includes('no GPU reported by this PC')&&h.includes('temp not collected')&&h.includes('VRAM not collected')&&h.includes('util not collected')&&h.includes('Loaded now'));noBad(h);
// host cards use the same Loaded now markup
const hostCard={key:'Sonic',name:'Sonic',host:{name:'Sonic',inflight:0,slots:2,online:true,state:'up',gpus:[gpuT('NVIDIA GeForce GTX 1660 Super',6144,1000,10,50)],loaded:[{name:'qwen3:8b'}],perf:{},queue:{depth:0}},live:null};
assert(flCardHTML(hostCard,epoch,null,[]).includes('<div class="fl-models"><span title="qwen3:8b">qwen3:8b</span></div>'));
// in-flight: controller busy state, attribution basis on the chip, unmatched remainder
const chip=(id,basis)=>({request_id:id,short_id:id,model:'qwen3:4b',state:'started',gpu_index:null,elapsed_s:7,outcome:'routed',rerouted_from:null,attribution_basis:basis});
h=flPcCardHTML(pc({state:'in_use',inflight_count:3,inflight_source:'controller per-PC busy state',inflight_unmatched:2,inflight:[chip('h1','x-served-by header')]}),epoch);
assert(h.includes('3 in flight · from controller per-PC busy state')&&h.includes('PC: x-served-by header')&&h.includes('+2 running (request details not collected)')&&h.includes('data-k="ghost"'));noBad(h);
h=flPcCardHTML(pc({state:'in_use',inflight_count:1,inflight_source:'controller per-PC busy state',inflight_unmatched:0,inflight:[chip('u1','controller per-PC busy state (unambiguous)')]}),epoch);
assert(h.includes('PC: controller per-PC busy state (unambiguous)')&&!h.includes('request details not collected'));
h=flPcCardHTML(pc({inflight_count:0,inflight_source:'controller per-PC busy state',inflight_unmatched:0}),epoch);
assert(h.includes('0 in flight · from controller per-PC busy state')&&h.includes('No request in flight (controller per-PC busy state)'));
h=flPcCardHTML(pc({state:'in_use',inflight_count:1,inflight_unmatched:1,inflight_source:'controller per-PC busy state'}),epoch);
assert(h.includes('+1 running (request details not collected)')&&!h.includes('In-flight not collected'));
// the site row sits inside the Medianet PCs heading block, with its chips, and says where the PC is unknown
const row=(n,chips,online)=>({name:'medianet-vm',online:online!==false,pcs_total:11,pcs_online:10,pcs_reported:11,inflight_count:n,last_route:null,inflight:chips});
h=flPcHeadHTML([pc({})],[row(2,[{request_id:'v1',model:'gemma3:4b',elapsed_s:8},{request_id:'v2',model:'qwen3:1.7b',elapsed_s:3}])],epoch);
assert(h.startsWith('<h4>Medianet PCs')&&h.indexOf('medianet-vm · PC not reported yet — 2 running')>h.indexOf('</h4>')&&(h.match(/class="fl-nchip"/g)||[]).length===2&&!h.includes('Device not reported'));
// "Device not reported" gives a stale controller route the site name, never "on <device>"
h=flUnrepHTML([],[{request_id:'o',model:'m6',last_state:'started',site:'medianet-vm',device_reported:false,device:'medianet-vm',age_s:900}],epoch);
assert(h.includes('via the medianet-vm controller')&&!h.includes(' on medianet-vm')&&h.includes('outcome not reported'));
h=flUnrepHTML([],[{request_id:'o',model:'m6',last_state:'started',site:'medianet-vm',device_reported:true,device:'medianet4',age_s:900}],epoch);
assert(h.includes(' on medianet4')&&!h.includes('via the'));
h=flUnrepHTML([{request_id:'n',model:'m',device_reported:false,device:null,elapsed_s:70}],[],epoch);
assert(h.includes('running, device not reported')&&!h.includes('controller'));
console.log('loaded ok');
"""


def test_page_pc_cards_show_loaded_now_attribution_and_the_site_row():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is not installed")
    script = _script()
    helpers = script[script.index("const FL_OUT="):script.index("function flDrawStatic(")]
    head = NODE.split("// --- PC card: GTX 1650 4 GB")[0].replace("/*HELPERS*/", helpers)
    out = subprocess.run([node, "-e", head + NODE_LOADED], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0 and "loaded ok" in out.stdout, out.stderr + out.stdout


def test_page_never_routes_a_site_request_to_the_generic_box():
    script = _script()
    render = script[script.index("function flRender()"):script.index("function flTick()")]
    assert "flPcHeadHTML(pcs,sites,epoch)" in render and "flUnrepHTML(un,nr,epoch)" in render
    assert "PC not reported yet" in script and "whose PC was not reported" not in script


# ---- sample tool -----------------------------------------------------------------------------------------------------

def _sample():
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools", "live_view_sample.py")
    spec = importlib.util.spec_from_file_location("live_view_sample", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_sample_tool_shows_every_attribution_path_and_loaded_state(tmp_path):
    _overview, devices, live = _sample().sample_payloads(str(tmp_path / "s.db"))
    pcs = {p["name"]: p for p in live["pcs"]}
    assert [(c["request_id"], c["attribution_basis"]) for c in pcs["medianet3"]["inflight"]] == [("pcrun-0003", HEADER)]
    assert [(c["request_id"], c["attribution_basis"]) for c in pcs["medianet7"]["inflight"]] == [("pcrun-0007", BUSY)]
    assert pcs["medianet7"]["inflight_count"] == 1 and pcs["medianet7"]["inflight_source"] == "controller per-PC busy state"
    assert pcs["medianet3"]["loaded_models"] == ["qwen3:4b"] and pcs["medianet7"]["loaded_models"] == ["llama3.2:3b"]
    assert pcs["medianet10"]["loaded_models"] is None and pcs["medianet11"]["loaded_models"] is None
    assert pcs["medianet2"]["loaded_models"] == []
    assert pcs["medianet3"]["gpus"][0]["temperature_c"] is None and pcs["medianet8"]["gpus"][0]["utilization_pct"] is None
    lab = next(s for s in live["sites"] if s["name"] == "medianet-lab")
    assert sorted(c["request_id"] for c in lab["inflight"]) == ["pcrun-lab01", "pcrun-lab02"]
    assert all(p["inflight"] == [] and p["inflight_unmatched"] == 1 for p in live["pcs"] if p["site"] == "medianet-lab")
    assert next(s for s in live["sites"] if s["name"] == SITE)["inflight"] == []
    assert [u["request_id"] for u in live["unattributed_inflight"]] == ["b50e642e38c24697ac2b6b650c94fc00"]
    assert live["sample"] is True
    assert any(d["kind"] == "pc" and d["name"] == "medianet3" and d["loaded_models"] for d in devices["devices"])
