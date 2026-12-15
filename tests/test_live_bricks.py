"""Live tab brick engine against a recorded /fleet/live sample (tests/fixtures/live_feed_recorded.json).

Checks the three accuracy rules from the user's screenshot review:
  (a) a model that is running on a GPU shows as loaded there,
  (c) waiting is shown once, as queue bricks (cards carry no separate "waiting here" count),
  (e) bricks follow the feed only: keyed by request id, held in the queue on first sight, landing on the exact
      GPU / PC shelf, timers from the real start, leaving a card only when the request really ended.
Plus the zone rule (only fleet tasks make a machine "working") and the ranking hysteresis.
Runs the page's own script blocks in Node with tiny DOM stubs."""
import json
import os
import shutil
import subprocess
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from dashboard_page import DASHBOARD_HTML  # noqa: E402

FIXTURE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "live_feed_recorded.json")

NODE = r"""
const assert=require('node:assert/strict');
const esc=s=>String(s??'').replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;').replaceAll('"','&quot;');
const modelHue=()=>120,dur=s=>Math.round(s)+'s',hhmm=()=>'12:00:00',shortGpuName=n=>String(n||'GPU').replace(/NVIDIA |GeForce /g,''),fmtMs=ms=>ms+' ms';
const workerState=h=>h.yielded?{key:'user',cls:'p-warn',txt:'USER ACTIVE'}:(h.inflight>0?{key:'busy',cls:'p-info',txt:'SERVING'}:{key:'available',cls:'p-ok',txt:'IDLE'});
const setText=()=>{},setHTML=()=>{},matchMedia=()=>({matches:false}),addEventListener=()=>{},innerWidth=1440,innerHeight=900,tab='live';
const document={createElement:()=>({setAttribute(){},hidden:true,content:{}}),body:{append(){}},querySelectorAll:()=>[],querySelector:()=>null};
const $=()=>null,toggleDrawer=()=>{},renderDrawerEvents=()=>{},CSS={escape:s=>s};
function flRender(){}
/*BRICKS*/
/*LIVE*/
/*QUEUE*/
/*BOXES*/
const live=/*FEED*/;
const clone=o=>JSON.parse(JSON.stringify(o));
const epoch=live.ts;
const g1=live.hosts.find(h=>h.name==='vulcan-g1'),run=g1.inflight[0];
const sonicRun=live.hosts.find(h=>h.name==='sonic').inflight[0];
const reset=()=>{BX.recs.clear();BX.retired.clear();BX.els.clear()};

// (a) the running model is shown as loaded on that GPU, without a duplicate for a -ctxNk variant of the same model
let host={name:'vulcan-g1',inflight:1,slots:2,gpus:[],loaded:[{name:'glm-4.7-flash:latest-ctx64k'}],perf:{}};
let h=flCardHTML({key:'vulcan-g1',name:'vulcan-g1',host,live:{...g1,inflight:[{...run,model:'qwen3:14b'}]}},epoch,null,new Map());
assert(h.includes('data-model="qwen3:14b"')&&h.includes('data-model="glm-4.7-flash:latest-ctx64k"'),h);
h=flCardHTML({key:'vulcan-g1',name:'vulcan-g1',host,live:g1},epoch,null,new Map());
assert.equal((h.match(/data-model="glm-4\.7-flash/g)||[]).length,1,h);
// per-GPU truth: the machine pill counts the whole box while it serves, each GPU section keeps its own state,
// and the hover text names every GPU (never one GPU's state for the whole box)
const vul={key:'vulcan',name:'vulcan',members:[{key:'vulcan-g0',name:'vulcan-g0',host:{name:'vulcan-g0',yielded:true,inflight:0,slots:2,gpus:[],loaded:[],perf:{}},live:live.hosts.find(x=>x.name==='vulcan-g0')},
  {key:'vulcan-g1',name:'vulcan-g1',host:{...host,inflight:1},live:g1}]};
h=flCardHTML(vul,epoch,null,new Map());assert(h.includes('title="g0 user · g1 serving">Serving 1/4<')&&h.includes('>USER ACTIVE<')&&h.includes('>SERVING<'),h);
const vulIdle={...vul,members:[vul.members[0],{...vul.members[1],host:{...host,inflight:0},live:{...g1,inflight:[],inflight_count:0}}]};
h=flCardHTML(vulIdle,epoch,null,new Map());assert(h.includes('>g0 user · g1 ready<'),h);

// (c) one source for waiting: a card never prints its own waiting count; queued requests are queue bricks
const withQ=clone(live);withQ.queue.entries=[{position:1,request_id:'q1',model:'gemma3:1b',client:'hermes-root',priority:'normal',wait_s:4,queued_at:live.ts-4,targets:['sonic'],any_capable:false}];
withQ.hosts.find(x=>x.name==='sonic').queue_depth=2;            // a stale per-host depth must not show up anywhere
FQ.items=fqItems(withQ,epoch);reset();
let plan=bxPlan(withQ,epoch,true,1000);
assert.deepEqual(plan.places.get('q'),['q1']);
for(const hh of withQ.hosts){const c=flCardHTML({key:hh.name,name:hh.name,host:{name:hh.name,inflight:hh.inflight_count,slots:hh.slots,gpus:[],loaded:[],perf:{},queue:{depth:2}},live:hh},epoch,null,new Map());
  assert(!/waiting/.test(c),c)}
// ... and it counts as a fleet task for the machine it waits for (zone rule), user activity alone never does
const sonicCard={key:'sonic',name:'sonic',members:[{key:'sonic',name:'sonic',host:{name:'sonic',inflight:0,slots:2},live:{...withQ.hosts.find(x=>x.name==='sonic'),inflight_count:0,inflight:[]}}]};
assert.equal(flMachineTasks(sonicCard,withQ.queue.entries,new Set()),1);
const raider={key:'raider',name:'raider',members:[{key:'raider',name:'raider',host:{name:'raider',yielded:true,inflight:0,slots:2,gpus:[{utilization_pct:97}]},live:live.hosts.find(x=>x.name==='raider')}]};
assert.equal(flMachineTasks(raider,[],new Set()),0);
FL.lastBusy.clear();assert.equal(flWorking('m:raider',0,5000),false);
assert.equal(flWorking('m:sonic',1,5000),true);assert.equal(flWorking('m:sonic',0,9000),true);assert.equal(flWorking('m:sonic',0,15001+5000),false); // 10 s hold, then down

// (e) bricks follow the feed
FQ.items=fqItems(live,epoch);reset();
plan=bxPlan(live,epoch,true,1000);
let all=[...plan.places.values()].flat();
for(const hh of live.hosts)for(const x of hh.inflight)assert.equal(all.filter(k=>k===x.request_id).length,1,'one brick per running request: '+x.request_id);
assert.deepEqual(plan.places.get('h:vulcan-g1'),[run.request_id],'a request already running for '+run.elapsed_s+'s is not replayed as an arrival');
// a request that just started (2 s): first shown in the queue as routing, then it moves
reset();
const young=clone(live);young.hosts.find(x=>x.name==='vulcan-g1').inflight[0].elapsed_s=2;run.elapsed_s=2;
plan=bxPlan(young,epoch,true,1000);
assert(plan.places.get('q').includes(run.request_id),'first sight while live: shown in the queue as routing');
assert.equal(BX.recs.get(run.request_id).state,'route');
plan=bxPlan(young,epoch,true,1000+BX_HOLD_MS+1);
assert.deepEqual(plan.places.get('h:vulcan-g1'),[run.request_id],'lands on the exact GPU (g1, not g0)');
assert(!plan.places.has('h:vulcan-g0'));
assert(plan.html.get(run.request_id).includes('data-el="'+(epoch-run.elapsed_s).toFixed(1)+'"'),'timer counts from the real start');
for(let t=0;t<5;t++){plan=bxPlan(young,epoch,true,5000+t*1500);assert.deepEqual(plan.places.get('h:vulcan-g1'),[run.request_id],'stays while running')}
// it really ends: finished in the feed -> green on the same shelf, then the tray
const ended=clone(young);const eg1=ended.hosts.find(x=>x.name==='vulcan-g1');eg1.inflight=[];eg1.inflight_count=0;
ended.routes=ended.routes.filter(r=>r.request_id!==run.request_id);   // the feed keeps the latest record per request
ended.routes.unshift({request_id:run.request_id,short_id:run.short_id,model:run.model,state:'finished',outcome:'routed',device_name:'vulcan-g1',gpu_index:1,ts:live.ts+1,finished_at:live.ts+1,started_at:run.started_at,latency_ms:52000,wait_ms:10});
plan=bxPlan(ended,epoch,true,20000);
assert.deepEqual(plan.places.get('h:vulcan-g1'),[run.request_id]);assert(plan.html.get(run.request_id).includes('bk-ok'));
plan=bxPlan(ended,epoch,true,20000+BX_END_MS+1);
assert(plan.places.get('tray')[0]===run.request_id&&plan.html.get(run.request_id).includes('bk-ok')&&plan.html.get(run.request_id).includes('52s'));
assert(!(plan.places.get('h:vulcan-g1')||[]).length);
// a request that leaves the feed without an end never stays on a card: grey in the tray while live, dropped on a snap
const vanished=clone(young);const vs=vanished.hosts.find(x=>x.name==='sonic');vs.inflight=[];vs.inflight_count=0;
plan=bxPlan(vanished,epoch,true,30000);
assert(plan.places.get('tray').includes(sonicRun.request_id)&&plan.html.get(sonicRun.request_id).includes('bk-gone'));
plan=bxPlan(vanished,epoch,false,31000);                         // tab back / reduced motion: snap to the feed
assert(!plan.html.has(sonicRun.request_id));
// a refused request: red in the queue for a few seconds, then the tray; the reason is in the hover text
reset();FQ.items=[];
const shed=live.routes.find(r=>r.outcome==='shed');
const fresh=clone(live);fresh.routes=[{...shed,ts:live.ts,finished_at:null}];fresh.hosts.forEach(x=>{x.inflight=[];x.inflight_count=0});
plan=bxPlan(fresh,epoch,true,40000);                             // first sight: queue (routing) for the hold
assert.deepEqual(plan.places.get('q'),[shed.request_id]);
plan=bxPlan(fresh,epoch,true,40000+BX_HOLD_MS+1);
assert(plan.places.get('q').includes(shed.request_id)&&plan.html.get(shed.request_id).includes('bk-shed'));
plan=bxPlan(fresh,epoch,true,40000+BX_HOLD_MS+BX_SHED_MS+2);
assert.deepEqual(plan.places.get('tray'),[shed.request_id]);
// first load: no motion, ended requests go straight to the tray (newest first, capped), running ones straight to their shelf
reset();FQ.items=fqItems(live,epoch);
plan=bxPlan(live,epoch,false,50000);
assert.deepEqual(plan.places.get('h:vulcan-g1'),[run.request_id]);assert.deepEqual(plan.places.get('h:sonic'),[sonicRun.request_id]);
const ends=live.routes.filter(r=>r.state==='finished'||r.state==='error').length;
assert.equal(plan.places.get('tray').length,Math.min(ends,BX_TRAY));
// ranking: tasks first, utilisation within 15 points keeps the previous order (no back-and-forth)
const m=(key,t,u)=>({key,name:key,t,u});const sc=x=>[x.t,x.u];
assert.deepEqual(flRankWork([m('a',1,10),m('b',2,0),m('c',1,90)],[],sc).map(x=>x.key),['b','c','a']);
assert.deepEqual(flRankWork([m('a',1,50),m('c',1,60)],['a','c'],sc).map(x=>x.key),['a','c']);
assert.deepEqual(flRankWork([m('a',1,50),m('c',1,60)],['c','a'],sc).map(x=>x.key),['c','a']);
assert.deepEqual(flRankIdle([{name:'off',k:'offline'},{name:'u',k:'user'},{name:'b',k:'available'},{name:'a',k:'available'}],x=>x.k).map(x=>x.name),['a','b','u','off']);
console.log('bricks ok');
process.exit(0);
"""


class LiveBricks(unittest.TestCase):
    def test_engine_against_recorded_feed(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("Node.js is not installed")
        from tests.test_fleet_live_pcs import _bricks
        script = DASHBOARD_HTML.split("<script>")[-1].split("</script>")[0]
        live = script[script.index("const FL_OUT="):script.index("function flRender(){")]
        queue = script[script.index("/* FLEET-QUEUE-BEGIN"):script.index("/* FLEET-QUEUE-END */")]
        boxes = script[script.index("/* FLEET-BOXES-BEGIN"):script.index("/* FLEET-BOXES-END */")]
        with open(FIXTURE) as f:
            feed = f.read()
        code = (NODE.replace("/*BRICKS*/", _bricks()).replace("/*LIVE*/", live).replace("/*QUEUE*/", queue)
                .replace("/*BOXES*/", boxes).replace("/*FEED*/", feed))
        out = subprocess.run([node, "-e", code], capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr + out.stdout)
        self.assertIn("bricks ok", out.stdout)

    def test_fixture_is_a_real_feed_shape(self):
        with open(FIXTURE) as f:
            d = json.load(f)
        self.assertFalse(d["sample"])
        self.assertTrue(any(h["inflight"] for h in d["hosts"]))
        self.assertTrue(any(r["outcome"] == "shed" for r in d["routes"]))


if __name__ == "__main__":
    unittest.main()
