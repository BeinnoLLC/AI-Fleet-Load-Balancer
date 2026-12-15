"""A machine with work gets the BIG Working card with job details (model, elapsed, tok/s, in flight / slots, queue, last
route, GPU / VRAM / temperature); idle machines stay compact tiles. Per-machine "N today" badge and the fire treatment."""
import shutil
import subprocess

import pytest

import fleet_live_view
from dashboard_page import DASHBOARD_HTML
from tests.test_fleet_live_pcs import _bricks, _script
from event_log import EventLog

NODE = r"""
const assert=require('node:assert/strict');
const esc=s=>String(s??'').replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;').replaceAll('"','&quot;');
const modelHue=()=>120,dur=s=>Math.round(s)+'s',hhmm=()=>'12:00:00',shortGpuName=n=>String(n||'GPU').replace(/NVIDIA |GeForce /g,'');
const workerState=h=>h.online===false?{key:'offline',cls:'p-dim',txt:'OFFLINE'}:({key:h.inflight>=h.slots?'busy':'available',cls:'p-ok',txt:h.inflight>=h.slots?'SATURATED':'UP'});
const setText=()=>{},matchMedia=()=>({matches:false});
/*HELPERS*/
const epoch=1000;
const gpuT=(name,tot,used,util,temp)=>({index:0,name,memory_total_mb:tot,memory_used_mb:used,utilization_pct:util,temperature_c:temp});
const pc=(o)=>({id:'medianet8',name:'medianet8',site:'medianet-vm',reported:true,online:true,state:'in_use',inference_ready:true,last_heartbeat:'x',
  gpus:[gpuT('NVIDIA GeForce RTX 3060',12288,4000,70,61)],gpu_reported:true,models_count:5,models_status:'verified',models_read_at:990,models_age_s:4,
  slots:null,slots_rule:1,slots_rule_note:'one request at a time per PC (controller rule)',tokens_per_s:22.4,inflight_count:1,inflight_source:'controller busy count',
  inflight:[{request_id:'r8',short_id:'r8',model:'gemma3:1b',state:'started',gpu_index:null,elapsed_s:12,outcome:'routed',rerouted_from:null}],
  queue_depth:null,last_route:{outcome:'finished',model:'qwen3:4b',ts:Date.now()/1000-90,device:'medianet8',pc:'medianet8'},
  completed:{today:41,day:60,failed_today:1,failed_day:2,recent:7},...o});
const unitOf=(p,extra)=>Object.assign(flPcUnit(p,null,0),extra||{});

// 1) a working PC: big card, model + elapsed + tok/s + in flight / slots + queue + last route + GPU / VRAM / temperature
let u=unitOf(pc({}),{qAll:4,qLocal:2});
let h=flUnitHTML(u,epoch);
assert(h.includes('fl-big')&&h.includes('ws-busy')&&h.includes('aria-label=\"Serving\"'),h);
assert(h.includes('class="fl-job"')&&h.includes('>gemma3:1b</b>')&&h.includes('data-el="988.0"')&&h.includes('22 tok/s'),h);   // model, elapsed (ticks), speed
assert(h.includes('title="In flight 1 of 1 slots · one request at a time per PC (controller rule)"')&&h.includes('<b>1/1</b>'),h);                  // slots from the controller rule
assert(h.includes('aria-label="Queue 2"')&&h.includes('<b>2</b>')&&h.includes('4 queued in the whole fleet'),h);
assert(h.includes('aria-label="Last route finished"')&&h.includes('Last route: finished · qwen3:4b · 90s ago')&&h.includes('<small>qwen3:4b</small>'),h);
assert(h.includes('RTX 3060')&&h.includes('<b>3.9</b>/12 GB')&&h.includes('61°C')&&h.includes('>70%<')&&!h.includes('GPU 0 ·'),h);
assert(h.includes('✓ 41 <span class="bad">· 1 ✗</span>')&&h.includes('class="pill p-info dot"')&&!h.includes('today</span>'),h);

// 2) an idle machine in the idle grid stays a compact tile: no job panel
FL.compact=true;
const idle=flUnitHTML(unitOf(pc({state:'online',inference_ready:true,inflight_count:0,inflight:[]}),{}),epoch);
FL.compact=false;
assert(!idle.includes('fl-big')&&!idle.includes('fl-jobs')&&!idle.includes('fl-stats'),idle);

// 3) a Working-zone card without a job yet (lingering) keeps the old layout
const lingering=flUnitHTML(unitOf(pc({state:'online',inflight_count:0,inflight:[]}),{}),epoch);
assert(!lingering.includes('fl-jobs'),lingering);

// 4) busy but the controller has not named the request: a dashed "running" row, never an invented model
h=flUnitHTML(unitOf(pc({inflight:[],inflight_count:1,inflight_unmatched:1,loaded_models:null}),{qAll:0,qLocal:0}),epoch);
assert(h.includes('fl-job pad')&&h.includes('title="A task is running here"')&&h.includes('<b>1/1</b>'),h);

// 5) a GPU host with a job gets the same card (sonic-style): slots, queue and speed come from its own row
const hostV=(name,inflight,slots)=>({name,inflight,slots,online:true,state:'up',gpus:[gpuT('NVIDIA GeForce RTX 3090',24576,9000,55,64)],loaded:[{name:'qwen3:8b'}],perf:{tok_s_p50:48},queue:{depth:3}});
h=flCardHTML({key:'Sonic',name:'Sonic',host:hostV('Sonic',1,2),live:{slots:2,inflight_count:1,queue_depth:3,inflight_unmatched:0,completed:{today:9,day:9,failed_today:0,failed_day:0,recent:0},
  inflight:[{request_id:'s1',model:'qwen3:8b',elapsed_s:30,gpu_index:0,state:'started',outcome:'routed'}]}},epoch);
assert(h.includes('fl-big')&&h.includes('>qwen3:8b</b>')&&h.includes('<b>1/2</b>')&&h.includes('aria-label="Queue 3"')&&h.includes('48 tok/s')&&h.includes('64°C')&&h.includes('✓ 9')&&!h.includes('today</span>'),h);

// 6) fire: the busiest recent throughput gets tier 1-3, top 3 only, at least 5 in 15 min
const m=flFireMap([['a',40],['b',16],['c',6],['d',5],['e',4],['f',null]]);
assert.deepEqual([...m],[['a',3],['b',2],['c',1]]);
flFire=m;
assert(flFireCls('a')===' fl-fire fl-fire-3'&&flFireCls('zzz')==='');
assert(flDoneHTML({today:3,day:3,failed_today:0,failed_day:0,recent:40},'a').includes('🔥 ✓ 3'));
assert(flDoneHTML(null,'a').includes('✓ —'));
h=flUnitHTML(unitOf(pc({}),{key:'a'}),epoch);assert(h.includes('fl-fire fl-fire-3'));
flFire=new Map();
console.log('work card ok');
"""


def test_work_card_rendering():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is not installed")
    script = _script()
    helpers = script[script.index("const FL_OUT="):script.index("function flDrawStatic(")]
    out = subprocess.run([node, "-e", NODE.replace("/*HELPERS*/", _bricks() + helpers)], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0 and "work card ok" in out.stdout, out.stderr + out.stdout


def test_css_big_card_two_columns_responsive_and_dot():
    css = DASHBOARD_HTML
    assert "#fleet-live .fl-grid.fl-work>.fl-card.fl-big{grid-column:span 2!important" in css
    assert "@media(max-width:720px){#fleet-live .fl-grid.fl-work>.fl-card.fl-big{grid-column:1/-1!important}}" in css
    assert ".pill.p-info::before{background:var(--blue)}" in css       # the grey dot on "Serving"
    assert "@keyframes fl-flame" in css and "prefers-reduced-motion:reduce){.fl-card.fl-fire::after" in css


def test_feed_carries_slots_rule_speed_last_job_and_completed(tmp_path):
    log = EventLog(str(tmp_path / "e.db"))
    dev = {"id": "medianet8", "name": "medianet8", "kind": "pc", "site": "medianet-vm", "tokens_per_s": None,
           "last_job": {"model": "gemma3:1b", "outcome": "finished", "tokens_per_s": 31.46, "eval_count": 100, "finished_at": 5.0},
           "states": {"heartbeat_online": True, "user_active": False, "inference_ready": True}, "models": [], "gpus": []}
    data = fleet_live_view.build(log.db_path, {"hosts": [], "waiters": None, "devices": {"devices": [dev], "controllers": [{"name": "medianet-vm", "online": True}]}},
                                 lambda u: u)
    p = next(x for x in data["pcs"] if x["name"] == "medianet8")
    assert p["slots"] is None and p["slots_rule"] == 1 and "one request at a time" in p["slots_rule_note"]
    assert p["tokens_per_s"] == 31.5 and p["last_job"]["model"] == "gemma3:1b"
    assert p["completed"] == {"today": 0, "day": 0, "failed_today": 0, "failed_day": 0, "recent": 0}
    log.close()
