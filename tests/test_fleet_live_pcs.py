"""Live tab: one card per physical machine and per Medianet PC (backend payload + page rendering)."""
import json
import re
import shutil
import subprocess
import time

import pytest

import device_tests
import fleet_live_view
from dashboard_api import route_event
from dashboard_page import DASHBOARD_HTML
from event_log import EventLog

SITE = "medianet-vm"
NAMES = {"http://10.1.2.3:11434": "Sonic", "http://10.1.2.4:11444": "Vulcan g0", "http://10.1.2.4:11445": "Vulcan g1",
         "http://10.1.2.9:11434": "Foo g0", "http://10.1.2.9:11435": "Foo g1"}
name_of = lambda url: NAMES.get(url.rstrip("/"), "host")


def pc_row(n, now=None, **over):
    now = now or time.time()
    gtx = n <= 4
    row = {"name": f"medianet{n}", "node_id": f"medianet{n}", "online": n != 11, "user_active": n == 9, "ollama_ok": True,
           "heartbeat_at": now - 3, "model_inventory_source": "own_ollama", "model_inventory_status": "verified",
           "model_inventory_at": now - 4, "model_inventory_age_s": 4.0, "pc_models_source": "own_ollama",
           "model_inventory": [{"name": f"m{i}", "digest": "d", "size": 1} for i in range(13 + n % 4)],
           "gpus": [] if n == 5 else [{"index": 0, "name": "NVIDIA GeForce GTX 1650" if gtx else "NVIDIA GeForce RTX 3070",
                                       "memory_total_mb": 4096 if gtx else 8192, "memory_used_mb": 1000 + n,
                                       "utilization_pct": 10 + n, "temperature_c": 40 + n}]}
    row.update(over)
    return row


def inventory(rows, site_online=True):
    return device_tests.inventory([], {"sites": [{"name": SITE, "online": site_online, "tunnel": True, "pcs": rows}]}, {})


def eleven(now=None):
    rows = [pc_row(n, now) for n in range(1, 12)]
    rows[2]["gpus"][0]["temperature_c"] = None       # medianet3: temperature not reported
    rows[7]["gpus"][0]["utilization_pct"] = None     # medianet8: util not reported
    return inventory(rows)


def build(tmp_path, devices, events=None, now=None, hosts=None):
    log = EventLog(str(tmp_path / "e.db"))
    for fn in events or []:
        fn(log)
    collected = {"hosts": hosts or [], "waiters": None}
    if devices is not None:
        collected["devices"] = devices
    data = fleet_live_view.build(log.db_path, collected, name_of, now=now)
    log.close()
    return data


def by_name(data):
    return {p["name"]: p for p in data["pcs"]}


def test_eleven_pcs_with_the_inventory_fields(tmp_path):
    data = build(tmp_path, eleven())
    pcs = by_name(data)
    assert len(data["pcs"]) == 11 and set(pcs) == {f"medianet{n}" for n in range(1, 12)}
    assert data["collected"]["pcs"] is True
    one, seven, five = pcs["medianet1"], pcs["medianet7"], pcs["medianet5"]
    assert one["reported"] is True and one["site"] == SITE and one["state"] == "online" and one["inference_ready"] is True
    assert one["gpus"] == [{"index": 0, "name": "NVIDIA GeForce GTX 1650", "memory_total_mb": 4096, "memory_used_mb": 1001,
                            "utilization_pct": 11, "temperature_c": 41}]
    assert one["gpu_reported"] is True and seven["gpus"][0]["memory_total_mb"] == 8192
    assert five["gpus"] == [] and five["gpu_reported"] is False and five["state"] == "online"
    assert pcs["medianet11"]["state"] == "offline" and pcs["medianet11"]["online"] is False
    assert pcs["medianet9"]["state"] == "user_active"
    assert pcs["medianet3"]["gpus"][0]["temperature_c"] is None and pcs["medianet3"]["gpus"][0]["utilization_pct"] == 13
    assert pcs["medianet8"]["gpus"][0]["utilization_pct"] is None and pcs["medianet8"]["gpus"][0]["temperature_c"] == 48
    assert one["models_count"] == 14 and one["models_status"] == "verified" and 0 <= time.time() - one["models_read_at"] < 30
    assert one["last_heartbeat"].endswith("+00:00")
    assert one["slots"] is None and one["queue_depth"] is None and one["inflight_source"] == "route events"
    assert one["inflight_count"] == 0 and one["inflight"] == [] and one["last_route"] is None
    assert [s["name"] for s in data["sites"]] == [SITE]
    site = data["sites"][0]
    assert (site["pcs_total"], site["pcs_online"], site["pcs_reported"], site["online"]) == (11, 10, 11, True)
    assert not any("request attribution for site/Medianet PCs" in line for line in data["not_collected"])
    assert any("per-PC slot capacity and queue depth" in line for line in data["not_collected"])
    assert any("which PC served a request" in line for line in data["not_collected"])


def test_missing_expected_pc_is_a_placeholder_and_never_invented(tmp_path):
    rows = [pc_row(n) for n in range(1, 11)]
    data = build(tmp_path, inventory(rows))
    ph = by_name(data)["medianet11"]
    assert ph["reported"] is False and ph["state"] == "not_reported" and ph["site"] == SITE
    assert ph["gpus"] == [] and ph["gpu_reported"] is False and ph["models_count"] is None and ph["models_status"] == "not_collected"
    assert ph["models_read_at"] is None and ph["last_heartbeat"] is None and ph["inference_ready"] is None
    assert ph["slots"] is None and ph["queue_depth"] is None and ph["inflight_count"] is None and ph["inflight"] == []
    assert data["sites"][0]["pcs_total"] == 11 and data["sites"][0]["pcs_reported"] == 10


def test_expected_roster_env_override_and_invalid_fallback(tmp_path, monkeypatch):
    monkeypatch.setenv("FLEET_LIVE_EXPECTED_PCS", json.dumps({SITE: ["medianet1", "extra-pc"]}))
    data = build(tmp_path, inventory([pc_row(1)]))
    assert {p["name"] for p in data["pcs"]} == {"medianet1", "extra-pc"}
    monkeypatch.setenv("FLEET_LIVE_EXPECTED_PCS", "{not json")
    assert len(build(tmp_path, inventory([pc_row(1)]))["pcs"]) == 11
    monkeypatch.setenv("FLEET_LIVE_EXPECTED_PCS", json.dumps({SITE: "medianet1"}))
    assert len(build(tmp_path, inventory([pc_row(1)]))["pcs"]) == 11


def test_stale_reported_and_unavailable_model_lists(tmp_path):
    now = time.time()
    stale = pc_row(1, now, model_inventory_age_s=300.0, model_inventory_at=now - 300)
    legacy = {"name": "medianet2", "node_id": "medianet2", "online": True, "model_inventory": [{"name": "a"}, {"name": "b"}]}
    none = {"name": "medianet3", "node_id": "medianet3", "online": True}
    data = build(tmp_path, inventory([stale, legacy, none]))
    pcs = by_name(data)
    assert pcs["medianet1"]["models_status"] == "stale" and pcs["medianet1"]["models_count"] == 14
    assert pcs["medianet1"]["models_age_s"] >= 300
    assert pcs["medianet2"]["models_status"] == "reported" and pcs["medianet2"]["models_count"] == 2
    assert pcs["medianet3"]["models_status"] == "not_collected" and pcs["medianet3"]["models_count"] is None
    assert pcs["medianet3"]["models_read_at"] is None and pcs["medianet3"]["gpus"] == []


def test_routes_attributed_by_pc_field_by_device_and_to_the_site(tmp_path):
    now = time.time()
    ctrl = "controller:" + SITE
    events = [
        lambda l: route_event(l, "by-field", "qwen3:4b", "started", device=ctrl, queued_at=now - 9, started_at=now - 8, pc="medianet2"),
        lambda l: route_event(l, "by-device", "gemma3:1b", "started", device="medianet4", queued_at=now - 7, started_at=now - 6),
        lambda l: route_event(l, "via-site", "llama3.2:3b", "started", device=ctrl, queued_at=now - 5, started_at=now - 4),
        lambda l: route_event(l, "via-server-id", "qwen3:1.7b", "started", device="server:" + SITE, queued_at=now - 3, started_at=now - 2),
        lambda l: route_event(l, "done", "qwen3:8b", "queued", device=ctrl, queued_at=now - 60, pc="medianet6"),
        lambda l: route_event(l, "done", "qwen3:8b", "finished", device=ctrl, queued_at=now - 60, started_at=now - 58,
                              finished_at=now - 30, latency_ms=28000, pc="medianet6"),
        lambda l: route_event(l, "nowhere", "m", "started", device=None, queued_at=now - 3, started_at=now - 2),
    ]
    data = build(tmp_path, eleven(now), events, now=now)
    pcs = by_name(data)
    assert [c["request_id"] for c in pcs["medianet2"]["inflight"]] == ["by-field"]
    assert [c["request_id"] for c in pcs["medianet4"]["inflight"]] == ["by-device"]
    assert pcs["medianet2"]["inflight_count"] == 1 and pcs["medianet2"]["state"] == "in_use"
    chip = pcs["medianet2"]["inflight"][0]
    assert set(chip) == {"request_id", "short_id", "model", "state", "gpu_index", "started_at", "elapsed_s", "tokens_per_s", "outcome",
                         "rerouted_from", "attribution_basis"} and chip["attribution_basis"] == "x-served-by header" and chip["tokens_per_s"] is None and chip["model"] == "qwen3:4b" and 7 <= chip["elapsed_s"] <= 10
    for other in ("medianet1", "medianet3", "medianet5", "medianet6"):
        assert pcs[other]["inflight"] == []
    assert pcs["medianet6"]["last_route"]["outcome"] == "routed" and pcs["medianet6"]["last_route"]["model"] == "qwen3:8b"
    assert pcs["medianet6"]["last_route"]["device"] == "medianet6" and pcs["medianet6"]["state"] == "online"
    site = data["sites"][0]
    assert sorted(c["request_id"] for c in site["inflight"]) == ["via-server-id", "via-site"] and site["inflight_count"] == 2
    assert site["last_route"] is not None
    # attributed work never shows up as "device not reported"; a null-device request still does
    assert [u["request_id"] for u in data["unattributed_inflight"]] == ["nowhere"]
    routes = {r["request_id"]: r for r in data["routes"]}
    assert routes["by-field"]["pc"] == "medianet2" and routes["by-field"]["device_name"] == "medianet2"
    assert routes["by-device"]["pc"] == "medianet4" and routes["by-device"]["device_name"] == "medianet4"
    assert routes["via-site"]["pc"] is None and routes["via-site"]["device_name"] == SITE


def test_no_guessing_a_pc_from_model_or_order(tmp_path):
    now = time.time()
    events = [lambda l: route_event(l, "r1", "qwen3:4b", "started", device="controller:" + SITE, queued_at=now - 3, started_at=now - 2),
              lambda l: route_event(l, "r2", "m", "started", device="controller:" + SITE, queued_at=now - 3, started_at=now - 2, pc="not-a-known-pc")]
    data = build(tmp_path, eleven(now), events, now=now)
    assert all(p["inflight"] == [] for p in data["pcs"])
    assert data["sites"][0]["inflight_count"] == 2


def test_route_event_pc_round_trips(tmp_path):
    log = EventLog(str(tmp_path / "e.db"))
    now = time.time()
    route_event(log, "a", "m", "started", device="controller:x", started_at=now, pc="medianet4")
    route_event(log, "b", "m", "started", device="controller:x", started_at=now, pc="")
    route_event(log, "c", "m", "started", device="controller:x", started_at=now, pc=7)
    route_event(log, "d", "m", "started", device="controller:x", started_at=now, pc="p" * 100)
    route_event(log, "e", "m", "started", device="controller:x", started_at=now)
    rows = {r["request_id"]: r for r in fleet_live_view.read_routes(log.db_path, now + 1)}
    assert rows["a"]["pc"] == "medianet4" and rows["d"]["pc"] == "p" * 64
    assert rows["b"]["pc"] is None and rows["c"]["pc"] is None and rows["e"]["pc"] is None
    log.close()
    import sqlite3
    conn = sqlite3.connect(log.db_path)
    raw = {json.loads(w)["request_id"]: json.loads(w) for (w,) in conn.execute("SELECT why FROM events WHERE kind='route'")}
    conn.close()
    assert "pc" not in raw["b"] and "pc" not in raw["c"] and "pc" not in raw["e"]


def test_without_devices_there_are_no_pcs_and_the_flag_says_so(tmp_path):
    data = build(tmp_path, None)
    assert data["pcs"] == [] and data["sites"] == [] and data["collected"]["pcs"] is False and data["machines"] == []
    collected = fleet_live_view.collect(None, None, {"hosts": []}, name_of)
    assert collected["devices"] is None
    collected = fleet_live_view.collect(None, None, {"hosts": []}, name_of, eleven())
    log = EventLog(str(tmp_path / "x.db"))
    assert len(fleet_live_view.build(log.db_path, collected, name_of)["pcs"]) == 11
    log.close()


def test_route_feed_unavailable_keeps_pc_inflight_unknown(tmp_path):
    data = fleet_live_view.build(str(tmp_path / "missing" / "e.db"), {"hosts": [], "devices": eleven()}, name_of)
    assert all(p["inflight_count"] is None and p["inflight"] == [] for p in data["pcs"])
    assert data["sites"][0]["inflight_count"] is None


def test_payload_has_no_urls_or_addresses(tmp_path):
    rows = [pc_row(n) for n in range(1, 4)]
    rows[0]["url"] = "http://10.9.8.7:11434"
    rows[0]["ip"] = "10.9.8.7"
    data = build(tmp_path, inventory(rows))
    blob = json.dumps(data)
    assert "10.9.8" not in blob and "http://" not in blob and "https://" not in blob


# ---- machines ------------------------------------------------------------------------------------------------------

class Hosts:
    def __init__(self, cfg):
        self.cfg = cfg

    def load(self):
        return self.cfg


class Gpu:
    def __init__(self, cfg):
        self.hosts, self.inflight = Hosts(cfg), {}


def collect(cfg, view_hosts, names=None):
    names = names or NAMES
    return fleet_live_view.collect(Gpu(cfg), None, {"hosts": view_hosts}, lambda u: names.get(u.rstrip("/"), "host"))


def vh(name, url, inflight=1, slots=2, queued=0, state="up"):
    return {"name": name, "url": url, "state": state, "inflight": inflight, "slots": slots, "queued": queued, "route": True}


def test_machines_group_by_declared_machine_and_gpu_index(tmp_path):
    cfg = [{"url": "http://10.1.2.3:11434", "name": "Sonic"},
           {"url": "http://10.1.2.4:11444", "name": "Vulcan g0", "machine": "Vulcan", "gpu_index": 0},
           {"url": "http://10.1.2.5:11444", "name": "Vulcan g1", "machine": "Vulcan", "gpu_index": 1}]
    names = dict(NAMES, **{"http://10.1.2.5:11444": "Vulcan g1"})
    view = [vh("Sonic", "http://10.1.2.3:11434"), vh("Vulcan g0", "http://10.1.2.4:11444", 2, 2, 1),
            vh("Vulcan g1", "http://10.1.2.5:11444", 0, 2, 3)]
    log = EventLog(str(tmp_path / "e.db"))
    data = fleet_live_view.build(log.db_path, collect(cfg, view, names), name_of)
    machines = {m["name"]: m for m in data["machines"]}
    assert list(machines) == ["Sonic", "Vulcan"]
    v = machines["Vulcan"]
    assert v["kind"] == "server" and v["hosts"] == ["Vulcan g0", "Vulcan g1"] and v["key"].startswith("machine:")
    assert (v["slots"], v["inflight_count"], v["queue_depth"], v["state"]) == (4, 2, 4, "up")
    hosts = {h["name"]: h for h in data["hosts"]}
    assert hosts["Vulcan g0"]["gpu_index"] == 0 and hosts["Vulcan g1"]["gpu_index"] == 1 and hosts["Sonic"]["gpu_index"] is None
    assert hosts["Vulcan g0"]["machine"] == "Vulcan" and hosts["Vulcan g0"]["machine_key"] == hosts["Vulcan g1"]["machine_key"]
    assert hosts["Sonic"]["machine"] == "Sonic" and hosts["Sonic"]["machine_key"] != v["key"]
    assert "10.1.2" not in json.dumps(data)
    log.close()


def test_machines_group_by_shared_hostname_and_ports_do_not_split(tmp_path):
    cfg = [{"url": "http://10.1.2.9:11434", "name": "Foo g0"}, {"url": "http://10.1.2.9:11435", "name": "Foo g1"},
           {"url": "http://10.1.2.3:11434", "name": "Sonic"}]
    view = [vh("Foo g0", "http://10.1.2.9:11434"), vh("Foo g1", "http://10.1.2.9:11435"), vh("Sonic", "http://10.1.2.3:11434")]
    log = EventLog(str(tmp_path / "e.db"))
    data = fleet_live_view.build(log.db_path, collect(cfg, view), name_of)
    machines = data["machines"]
    assert [(m["name"], m["hosts"]) for m in machines] == [("Foo", ["Foo g0", "Foo g1"]), ("Sonic", ["Sonic"])]
    assert machines[0]["key"].startswith("host:") and "10.1.2.9" not in json.dumps(data)
    assert machines[0]["key"] != machines[1]["key"]
    log.close()


def test_machine_display_name_strips_gpu_suffixes_only():
    for names, expect in ((["vulcan-g0", "vulcan-g1"], "vulcan"), (["Box GPU 0", "Box GPU 1"], "Box"), (["rig_g2", "rig_g3"], "rig"),
                          (["Raider"], "Raider"), (["Vulcan g0"], "Vulcan g0")):
        rows = [{"name": n, "_address": "same.example"} for n in names]
        fleet_live_view._group_machines(rows)
        assert {r["machine"] for r in rows} == {expect}, names
    rows = [{"name": "alpha", "_address": "h"}, {"name": "beta", "_address": "h"}]
    fleet_live_view._group_machines(rows)
    assert rows[0]["machine"] == "alpha + beta"
    rows = [{"name": "a", "_address": "h1", "_machine": "Decl"}, {"name": "b", "_address": "h2", "_machine": "Decl"}]
    fleet_live_view._group_machines(rows)
    assert {r["machine"] for r in rows} == {"Decl"} and rows[0]["machine_key"] == rows[1]["machine_key"]
    assert "_address" not in rows[0] and "_machine" not in rows[0]


def test_machine_aggregates_propagate_unknowns(tmp_path):
    cfg = [{"url": "http://10.1.2.9:11434", "name": "Foo g0"}, {"url": "http://10.1.2.9:11435", "name": "Foo g1"}]
    log = EventLog(str(tmp_path / "e.db"))
    view = [vh("Foo g0", "http://10.1.2.9:11434", 1, 2, 2), vh("Foo g1", "http://10.1.2.9:11435", None, None, None)]
    m = fleet_live_view.build(log.db_path, collect(cfg, view), name_of)["machines"][0]
    assert m["slots"] is None and m["inflight_count"] is None and m["queue_depth"] is None and m["state"] == "up"
    view = [vh("Foo g0", "http://10.1.2.9:11434", 1, 2, 2), vh("Foo g1", "http://10.1.2.9:11435", 0, 2, 0, state="down")]
    m = fleet_live_view.build(log.db_path, collect(cfg, view), name_of)["machines"][0]
    assert (m["slots"], m["inflight_count"], m["queue_depth"], m["state"]) == (4, 1, 2, "degraded")
    view = [vh("Foo g0", "http://10.1.2.9:11434", 1, 2, 2, state=None), vh("Foo g1", "http://10.1.2.9:11435")]
    assert fleet_live_view.build(log.db_path, collect(cfg, view), name_of)["machines"][0]["state"] is None
    log.close()


def test_hand_built_collected_hosts_still_become_machines(tmp_path):
    log = EventLog(str(tmp_path / "e.db"))
    collected = {"hosts": [{"name": "Nameless", "device_id": None, "state": "up", "slots": 2, "inflight_count": 0,
                            "queue_depth": 0, "route": True, "booked_at": []}], "waiters": None}
    data = fleet_live_view.build(log.db_path, collected, name_of)
    assert [(m["name"], m["hosts"]) for m in data["machines"]] == [("Nameless", ["Nameless"])]
    log.close()


# ---- page rendering ------------------------------------------------------------------------------------------------

NODE = r"""
const assert=require('node:assert/strict');
const esc=s=>String(s??'').replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;').replaceAll('"','&quot;');
const modelHue=()=>120,dur=s=>Math.round(s)+'s',hhmm=()=>'12:00:00',shortGpuName=n=>String(n||'GPU').replace(/NVIDIA |GeForce /g,'');
const workerState=h=>h.online===false?{key:'offline',cls:'p-dim',txt:'OFFLINE'}:({key:h.inflight>=h.slots?'busy':'available',cls:'p-ok',txt:h.inflight>=h.slots?'SATURATED':'UP'});
const setText=()=>{},matchMedia=()=>({matches:false});
/*HELPERS*/
const epoch=1000,noBad=(h,w)=>assert(!/NaN|undefined|null/.test(h),(w||'')+h);
const gpuT=(name,tot,used,util,temp)=>({index:0,name,memory_total_mb:tot,memory_used_mb:used,utilization_pct:util,temperature_c:temp});
const pc=(o)=>({id:'medianet1',name:'medianet1',site:'medianet-vm',reported:true,online:true,state:'online',inference_ready:true,last_heartbeat:'x',
  gpus:[gpuT('NVIDIA GeForce GTX 1650',4096,1500,40,55)],gpu_reported:true,models_count:14,models_status:'verified',models_read_at:990,models_age_s:4,
  slots:null,inflight_count:0,inflight_source:'route events',inflight:[],queue_depth:null,last_route:null,...o});

// --- PC card: GTX 1650 4 GB
let h=flPcCardHTML(pc({}),epoch);
assert(h.includes('fl-card')&&h.includes('data-k="medianet-vm/medianet1"')&&h.includes('data-anchor="medianet1"')&&!h.includes('fl-anchor'));
assert(h.includes('>READY<')&&h.includes('p-ok')&&h.includes('ws-available'));
assert(h.includes('GPU 0 · GTX 1650')&&h.includes('<b>1.5</b> / 4 GB')&&h.includes('55°C')&&h.includes('util 40%')&&h.includes('fl-vram'));
assert(h.includes('0 in flight · from route events')&&h.includes('slot capacity not collected')&&h.includes('No request in flight (route events)'));
assert(h.includes('<div class="fl-k">Models</div>')&&h.includes('14 models · read 12:00:00')&&h.includes('Loaded now')&&h.includes('<span>not collected</span>'));
assert(h.includes('tok/s not collected')&&h.includes('queue not collected')&&h.includes('no recent route'));
noBad(h);
// --- in use + chips + last route + status wording
h=flPcCardHTML(pc({state:'in_use',inflight_count:1,inflight:[{request_id:'r1',short_id:'r1',model:'qwen3:4b',state:'started',gpu_index:null,elapsed_s:7,outcome:'routed',rerouted_from:null}],
  last_route:{outcome:'rerouted',model:'m',ts:1,device:'medianet1',pc:'medianet1'},models_status:'stale',models_age_s:300}),epoch);
assert(h.includes('>IN USE<')&&h.includes('ws-busy')&&h.includes('1 in flight · from route events')&&h.includes('class="fl-chip"')&&h.includes('data-k="r1"')&&h.includes('qwen3:4b')&&h.includes('GPU not collected')&&h.includes('tok/s not collected'));
assert(h.includes('stale, 5m old')&&h.includes('Rerouted'));
assert(flPcCardHTML(pc({models_status:'reported',gpus:[gpuT('X',8192,null,null,null)]}),epoch).includes('14 models · read 12:00:00 · reported by controller, not verified'));
assert(flPcCardHTML(pc({models_status:'offline'}),epoch).includes('PC offline'));
assert(flPcCardHTML(pc({models_count:1}),epoch).includes('1 model · read'));
assert(flPcCardHTML(pc({models_status:'not_collected',models_count:null,models_read_at:null}),epoch).includes('models not collected'));
assert(flPcCardHTML(pc({state:'online',inference_ready:false}),epoch).includes('>ONLINE<'));
assert(flPcCardHTML(pc({state:'user_active'}),epoch).includes('>USER ACTIVE<'));
// --- unreported temperature / utilisation
h=flPcCardHTML(pc({gpus:[gpuT('NVIDIA GeForce RTX 3070',8192,2000,null,null)]}),epoch);
assert(h.includes('temp not collected')&&h.includes('util not collected')&&h.includes('<b>2.0</b> / 8 GB')&&h.includes('RTX 3070'));
h=flPcCardHTML(pc({gpus:[gpuT('NVIDIA GeForce RTX 3070',null,null,null,null)]}),epoch);
assert(h.includes('VRAM not collected')&&!h.includes('fl-vram"><i'));noBad(h);
// --- no GPU reported (online) vs GPU not collected (offline / placeholder)
h=flPcCardHTML(pc({gpus:[],gpu_reported:false}),epoch);assert(h.includes('no GPU reported by this PC')&&!h.includes('GPU not collected'));
h=flPcCardHTML(pc({state:'offline',online:false,gpus:[],gpu_reported:false,models_status:'offline',models_count:null}),epoch);
assert(h.includes('>OFFLINE<')&&h.includes('ws-offline')&&h.includes('GPU not collected')&&h.includes('models not collected'));noBad(h);
// --- placeholder: everything not collected
h=flPcCardHTML({id:'medianet11',name:'medianet11',site:'medianet-vm',reported:false,online:null,state:'not_reported',inference_ready:null,last_heartbeat:null,gpus:[],gpu_reported:false,
  models_count:null,models_status:'not_collected',models_read_at:null,models_age_s:null,slots:null,inflight_count:null,inflight:[],queue_depth:null,last_route:null},epoch);
assert(h.includes('>NOT REPORTED<')&&h.includes('GPU not collected')&&h.includes('models not collected')&&h.includes('in flight not collected · slot capacity not collected')&&h.includes('In-flight not collected')&&h.includes('queue not collected')&&h.includes('tok/s not collected'));
assert(!h.includes('no GPU reported'));noBad(h);
// --- escaping
h=flPcCardHTML(pc({name:'<b>x</b>',id:'a"b',site:'<i>s',gpus:[gpuT('<script>alert(1)</script>',4096,1,1,1)]}),epoch);
assert(!h.includes('<script>')&&!h.includes('<b>x</b>')&&h.includes('&lt;b&gt;x&lt;/b&gt;')&&h.includes('&lt;script&gt;')&&!h.includes('data-k="<'));
// --- section heading, site notice line (no card)
const pcs=[pc({}),pc({id:'medianet2',name:'medianet2',state:'in_use',inflight_count:1}),pc({id:'medianet3',name:'medianet3',online:false,state:'offline'}),
  pc({id:'medianet4',name:'medianet4',reported:false,online:null,state:'not_reported'})];
const site={name:'medianet-vm',online:true,pcs_total:4,pcs_online:2,pcs_reported:3,inflight_count:2,last_route:null,
  inflight:[{request_id:'v1',model:'gemma3:4b',elapsed_s:8},{request_id:'v2',model:'<img src=x>',elapsed_s:4}]};
h=flPcHeadHTML(pcs,[site],epoch);
assert(h.includes('Medianet PCs <span>2 / 4 online · 1 in use</span>'),h);
assert(h.includes('medianet-vm · PC not reported yet — 2 running')&&h.includes('fl-nchip')&&h.includes('gemma3:4b')&&!h.includes('<img')&&!h.includes('fl-card'));
h=flPcHeadHTML(pcs,[{...site,inflight_count:0,inflight:[],online:false}],epoch);
assert(h.includes('PC not reported yet — 0 running')&&h.includes('controller offline')&&!h.includes('fl-nchip'));noBad(h);
assert(flPcHeadHTML(pcs,[{...site,inflight_count:null,inflight:[]}],epoch).includes('PC not reported yet — not collected'));
// --- PC sort: in flight first, then recent rate; offline / unreported last; ties keep the previous order
const sp=(id,state,n)=>pc({id,name:id,state,inflight_count:n,reported:state!=='not_reported',online:state==='offline'?false:true});
const list=[sp('a','offline',0),sp('b','online',0),sp('c','in_use',2),sp('d','not_reported',null),sp('e','online',0),sp('f','in_use',1),sp('g','online',null)];
const live={ts:1000,routes:[{device_name:'e',ts:990},{device_name:'e',ts:980},{device_name:'b',ts:995}]};
let order=flSortPcs(list,live,[]).map(p=>p.id);
assert.deepEqual(order,['c','f','e','b','g','a','d']);
assert.deepEqual(flSortPcs(list.slice().reverse(),live,order.map(i=>'medianet-vm/'+i)).map(p=>p.id),order);
const ties=[sp('m1','online',0),sp('m2','online',0),sp('m10','online',0)];
const first=flSortPcs(ties,null,[]).map(p=>p.id);assert.deepEqual(first,['m1','m2','m10']);
assert.deepEqual(flSortPcs(ties,null,['m10','m1','m2'].map(i=>'medianet-vm/'+i)).map(p=>p.id),['m10','m1','m2']);

// --- machine card with two GPU sections
const hostV=(name,inflight,slots,gpu,q)=>({name,inflight,slots,online:true,state:'up',gpus:[gpu],loaded:[{name:'qwen3:8b'}],perf:{tok_s_p50:40},queue:{depth:q}});
const g0={key:'Vulcan g0',name:'Vulcan g0',host:hostV('Vulcan g0',2,2,gpuT('NVIDIA GeForce RTX 3060',12288,6000,60,66),1),
  live:{slots:2,inflight_count:2,queue_depth:1,gpu_index:0,inflight_unmatched:0,inflight:[{request_id:'a1',model:'qwen3:8b',elapsed_s:5,gpu_index:0,state:'started',outcome:'routed'}]}};
const g1={key:'Vulcan g1',name:'Vulcan g1',host:hostV('Vulcan g1',0,2,gpuT('NVIDIA GeForce RTX 3060',12288,4000,10,50),0),
  live:{slots:2,inflight_count:0,queue_depth:0,gpu_index:1,inflight_unmatched:0,inflight:[]}};
g1.host.gpus[0].index=1;g0.host.gpus[0].index=0;
const wq=new Map([['Vulcan g0',[{model:'glm',client:'c',queued_at:990,wait_s:3,targets:['Vulcan g0'],any_capable:false}]]]);
h=flCardHTML({key:'machine:vulcan',name:'Vulcan',members:[g0,g1]},epoch,{outcome:'routed',model:'m'},wq);
assert.equal((h.match(/<article/g)||[]).length,1);
assert(h.includes('class="fl-card fl-anchor ws-busy"')&&h.includes('data-k="machine:vulcan"')&&h.includes('data-anchor="machine:vulcan"')&&h.includes('<h4 title="Vulcan">Vulcan</h4>'));
assert.equal((h.match(/<span class="pill/g)||[]).length,1);
assert.equal((h.match(/<section class="fl-sec"/g)||[]).length,2);
assert(h.includes('data-k="Vulcan g0"')&&h.includes('data-k="Vulcan g1"')&&h.includes('GPU 0 · RTX 3060')&&h.includes('GPU 1 · RTX 3060'));
assert(h.includes('2 / 4 slots')&&h.includes('<b>2</b> in flight')&&h.includes('<b>1</b> waiting')&&h.includes('2 GPUs'));
assert(h.includes('2 / 2 slots')&&h.includes('0 / 2 slots'));
assert.equal((h.match(/Waiting for this GPU/g)||[]).length,1);
assert(h.indexOf('Waiting for this GPU')>h.indexOf('data-k="Vulcan g0"')&&h.indexOf('Waiting for this GPU')<h.indexOf('data-k="Vulcan g1"'));
assert((h.match(/class="fl-chip"/g)||[]).length===1&&h.includes('<b>5.9</b> / 12 GB')&&(h.match(/Loaded now/g)||[]).length===2&&h.includes('last route'));noBad(h);
// unknown slots in one member: machine totals say not collected
const g1u={...g1,host:{...g1.host,slots:null,inflight:null,queue:{}},live:{...g1.live,slots:null,inflight_count:null,queue_depth:null}};
h=flCardHTML({key:'k',name:'V',members:[g0,g1u]},epoch,null,null);
assert(h.includes('slot capacity not collected')&&h.includes('(not collected)')&&h.includes('waiting not collected'));
h=flCardHTML({key:'k',name:'V',members:[g0,{...g1,host:{...g1.host,online:false}}]},epoch,null,null);
assert(h.includes('PARTLY DOWN')&&h.includes('ws-pending'));
// single-section card looks like a plain card: no sub-header, no section
h=flCardHTML({key:'machine:s',name:'Sonic',members:[g1]},epoch,null,null);
assert(!h.includes('fl-sec')&&!h.includes('fl-sechead')&&h.includes('0 / 2 slots')&&h.includes('Loaded now')&&h.includes('tok/s'));
// legacy single-host shape still renders
assert(flCardHTML(g0,epoch,null,[]).includes('2 / 2 slots'));
// machine sort: sum of members in flight + waiting, then utilisation, then rate over member names
const mc=(key,ms)=>({key,name:key,members:ms});
const mm=(name,used,slots,q)=>({key:name,name,host:{name,inflight:used,slots,queue:{depth:q}},live:null});
const lv={ts:1000,routes:[{device_name:'p',ts:990},{device_name:'q',ts:995},{device_name:'q',ts:996}]};
const cardsM=[mc('A',[mm('a',1,2,0)]),mc('B',[mm('b1',1,2,0),mm('b2',1,2,0)]),mc('C',[mm('p',1,2,0)]),mc('D',[mm('q',1,2,0)]),mc('E',[mm('e1',null,null,0)])];
order=flSortCards(cardsM,lv,[]).map(c=>c.key);
assert.deepEqual(order,['B','D','C','A','E']);
assert.deepEqual(flSortCards(cardsM.slice().reverse(),lv,order).map(c=>c.key),order);
// machines grouping from the feed
const hostCards=[{key:'Vulcan g0',name:'Vulcan g0'},{key:'Vulcan g1',name:'Vulcan g1'},{key:'Sonic',name:'Sonic'},{key:'Lone',name:'Lone'}];
const ms=flMachines({machines:[{key:'machine:vulcan',name:'Vulcan',hosts:['Vulcan g0','Vulcan g1']},{key:'host:s',name:'Sonic',hosts:['Sonic']}]},hostCards);
assert.deepEqual(ms.map(m=>[m.key,m.members.map(x=>x.name)]),[['machine:vulcan',['Vulcan g0','Vulcan g1']],['host:s',['Sonic']],['Lone',['Lone']]]);
assert.deepEqual(flMachines(null,hostCards).map(m=>m.key),['Vulcan g0','Vulcan g1','Sonic','Lone']);
const lr=new Map([['Vulcan g0',{ts:5,outcome:'routed'}],['Vulcan g1',{ts:9,outcome:'error'}]]);
assert.equal(flMachineLast(ms[0],lr).ts,9);assert.equal(flMachineLast(ms[1],lr),null);
// KPIs count member hosts
assert(flKpis({collected:{queue:true},queue:{depth:0,entries:[]},decisions:[]},[{members:[g0,g1]}]).includes('of 4 slots'));
console.log('render ok');
"""


def _script():
    return DASHBOARD_HTML.split("<script>")[-1].split(r"<\/script>")[0]


def test_page_pc_and_machine_card_rendering():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is not installed")
    script = _script()
    helpers = script[script.index("const FL_OUT="):script.index("function flDrawStatic(")]
    out = subprocess.run([node, "-e", NODE.replace("/*HELPERS*/", helpers)], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0 and "render ok" in out.stdout, out.stderr + out.stdout


def test_page_layout_markers_and_no_inner_scroll_for_pc_grid():
    for needle in ('id="fl-pcsec"', 'id="fl-pchead"', 'id="fl-pcs"', 'id="fl-grid"'):
        assert needle in DASHBOARD_HTML
    assert DASHBOARD_HTML.index('id="fl-grid"') < DASHBOARD_HTML.index('id="fl-pcs"') < DASHBOARD_HTML.index('id="fl-unrep"')
    css = DASHBOARD_HTML[DASHBOARD_HTML.index('id="fleet-live-css"'):]
    css = css[:css.index("</style>")]
    for selector, body in re.findall(r"([^{}]+)\{([^{}]*)\}", css):
        assert not re.search(r"overflow(-x|-y)?\s*:\s*(auto|scroll)", body), selector
        assert not re.search(r"max-height\s*:\s*(?!none)", body), selector
    for gone in (".fl-pc{", ".fl-pcgrid", "flPcsHTML", "flPcState"):
        assert gone not in DASHBOARD_HTML
    block = DASHBOARD_HTML[DASHBOARD_HTML.index("FLEET-LIVE-BEGIN"):DASHBOARD_HTML.index("FLEET-LIVE-END")]
    assert '"' * 3 not in DASHBOARD_HTML
    assert "#fl-pcs>[data-k]" in block and ".fl-pc[" not in block
    assert "prefers-reduced-motion" in css and "max-width:760px" in css


# ---- the proxy names the serving PC from the controller's x-served-by header ----------------------------------------

def _route_rows(db, request_ids=None):
    import sqlite3
    with sqlite3.connect(db) as c:
        rows = [json.loads(w) for (w,) in c.execute("SELECT why FROM events WHERE kind='route' ORDER BY id")]
    return rows


@pytest.mark.parametrize("served_by,header,expect", [("medianet4", "x-served-by", "medianet4"), ("bad name<>;medianet5", "x-served-by", "badnamemedianet5"),
                                                      ("medianet6", "x-fleet-pc", "medianet6"), ("medianet-vm", "x-served-by", None), (None, "x-served-by", None)])
def test_proxy_passes_the_serving_pc_to_later_route_phases(monkeypatch, tmp_path, served_by, header, expect):
    import asyncio
    from tests import inproc_front as F
    site = F.FakeHost("medianet-vm", {"qwen3:0.6b": 500_000_000}, served_by=served_by, served_header=header)
    vulcan = F.FakeHost("vulcan-g1", {"qwen3:0.6b": 500_000_000})
    hosts = [{"name": "medianet-vm", "url": site.url, "mode": "push", "token": "test-only", "device_id": "controller:medianet-vm"},
             {"name": "vulcan-g1", "url": vulcan.url, "slots": 2}]
    app, state, db = F.build(monkeypatch, tmp_path, hosts)

    async def go():
        await F.start(app, state, wait_for=("vulcan-g1",))
        try:
            F.feed_site(state, "medianet-vm", [F.site_pc(1, ["qwen3:0.6b"])], {"qwen3:0.6b": 500_000_000})
            async with F.client(app) as c:
                return await c.post("/api/chat", json={"model": "qwen3:0.6b", "messages": [{"role": "user", "content": "hi"}], "stream": False})
        finally:
            await F.stop(state)

    try:
        r = asyncio.run(go())
    finally:
        site.close()
        vulcan.close()
    assert r.status_code == 200 and "medianet-vm" in r.text
    rows = [x for x in _route_rows(db) if x.get("device") == "controller:medianet-vm"]
    by_state = {x["state"]: x for x in rows}
    assert {"routed", "started", "finished"} <= set(by_state)
    assert "pc" not in by_state["routed"]                                          # not known before the answer
    started = [x for x in rows if x["state"] == "started"]
    assert "pc" not in started[0]                                                  # the upstream send
    # the answer's headers name the PC while the body still streams: a second "started" row (same start time) carries it
    assert (len(started) == 2 and started[-1].get("pc") == expect and started[-1]["started_at"] == started[0]["started_at"]) if expect else len(started) == 1
    assert by_state["finished"].get("pc") == expect
