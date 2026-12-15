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
// every GPU host is its own machine with its own state: vulcan-g0 and vulcan-g1 are two cards, never a nested "vulcan" card
const g0c={key:'vulcan-g0',name:'vulcan-g0',host:{name:'vulcan-g0',yielded:true,inflight:0,slots:2,gpus:[],loaded:[],perf:{}},live:live.hosts.find(x=>x.name==='vulcan-g0')};
const g1c={key:'vulcan-g1',name:'vulcan-g1',host:{...host,inflight:1},live:g1};
h=flCardHTML(g0c,epoch);assert(h.includes('data-k="vulcan-g0"')&&h.includes('fl-disabled')&&!h.includes('SERVING')&&!h.includes('fl-sec'),h);
h=flCardHTML(g1c,epoch);assert(h.includes('data-k="vulcan-g1"')&&h.includes('aria-label="SERVING"')&&h.includes('data-slot="h:vulcan-g1"')&&!h.includes('fl-sec'),h);
assert.equal(typeof flMachines,'undefined');assert.equal(typeof flMachineState,'undefined');
// one card component: a home GPU host and a cafe PC give the same markup skeleton (tags and classes, in order)
const pcRow={id:'medianet4',name:'medianet4',site:'medianet-vm',reported:true,online:true,state:'in_use',inference_ready:true,gpus:[{index:0,name:'NVIDIA GeForce RTX 3070',memory_total_mb:8192,memory_used_mb:4000,utilization_pct:40,temperature_c:60}],
  models_count:4,models_status:'verified',loaded_models:['qwen3:4b'],loaded_age_s:3,inflight_count:1,inflight_unmatched:0,slots:1,tok_s_p50:33,
  inflight:[{request_id:'pcr1',short_id:'pcr1',model:'qwen3:4b',state:'started',elapsed_s:5}]};
const homeRow={key:'raider',name:'raider',host:{name:'raider',inflight:1,slots:1,gpus:pcRow.gpus,loaded:[{name:'qwen3:4b'}],perf:{tok_s_p50:33}},
  live:{slots:1,inflight_count:1,inflight_unmatched:0,inflight:pcRow.inflight}};
const skeleton=x=>(x.match(/<(article|header|h4|div|span|i|b)\b[^>]*?class="([^"]*)"/g)||[]).map(t=>t.replace(/ (data-[a-z-]+|title|style|aria-label|tabindex|role)="[^"]*"/g,'').replace(/ws-\w+|p-\w+/g,'')).join('|');
assert.equal(skeleton(flPcCardHTML(pcRow,epoch,null)),skeleton(flCardHTML(homeRow,epoch)),'same card for a cafe PC and a home GPU');
assert(flPcCardHTML(pcRow,epoch,null).includes('data-slot="p:medianet-vm/medianet4"')&&flPcCardHTML(pcRow,epoch,null).includes('33 tok/s'));

// (c) one source for waiting: a card never prints its own waiting count; queued requests are queue bricks
const withQ=clone(live);withQ.queue.entries=[{position:1,request_id:'q1',model:'gemma3:1b',client:'hermes-root',priority:'normal',wait_s:4,queued_at:live.ts-4,targets:['sonic'],any_capable:false}];
withQ.hosts.find(x=>x.name==='sonic').queue_depth=2;            // a stale per-host depth must not show up anywhere
FQ.items=fqItems(withQ,epoch);reset();
let plan=bxPlan(withQ,epoch,true,1000);
assert.deepEqual(plan.places.get('q'),['q1']);
for(const hh of withQ.hosts){const c=flCardHTML({key:hh.name,name:hh.name,host:{name:hh.name,inflight:hh.inflight_count,slots:hh.slots,gpus:[],loaded:[],perf:{},queue:{depth:2}},live:hh},epoch,null,new Map());
  assert(!/waiting/.test(c),c)}
// ... and it counts as a fleet task for the machine it waits for (zone rule), user activity alone never does
const sonicCard={key:'sonic',name:'sonic',host:{name:'sonic',inflight:0,slots:2},live:{...withQ.hosts.find(x=>x.name==='sonic'),inflight_count:0,inflight:[]}};
assert.equal(flHostTasks(sonicCard,withQ.queue.entries,new Set()),1);
const raider={key:'raider',name:'raider',host:{name:'raider',yielded:true,inflight:0,slots:2,gpus:[{utilization_pct:97}]},live:{...live.hosts.find(x=>x.name==='raider'),inflight_count:0,inflight:[]}};
assert.equal(flHostTasks(raider,[],new Set()),0);                 // raider with no task is an idle tile like any other machine
assert.equal(flPcTasks({...pcRow,inflight_count:0,inflight:[]},new Set()),0);assert.equal(flPcTasks(pcRow,new Set()),1);
assert.equal(flPcTasks({...pcRow,inflight_count:0,inflight:[]},new Set(['p:medianet-vm/medianet4'])),1);   // a brick on its shelf keeps a PC in the Working zone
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
// the Completed tray uses the queue's brick: same component and size (no "sm"), model on the left, duration on the right
const trayHTML=plan.html.get(run.request_id);
assert(/^<span class="bk fb bk-ok fb-c"/.test(trayHTML)&&!/\bsm\b/.test(trayHTML.split('>')[0])&&/<span class="bk-n">[^<]+<\/span><span class="bk-t">52s<\/span>/.test(trayHTML),trayHTML);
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
// ONE queue: a request the cafe site accepted without naming the PC is a "routing" brick in the top queue (no site row)
reset();FQ.items=[];BX.guess.clear();
const pcs=n=>({id:'medianet'+n,name:'medianet'+n,site:'medianet-vm',reported:true,online:true,state:'online',inference_ready:true,gpus:[],loaded_models:[],inflight_count:0,inflight_unmatched:0,inflight:[]});
const siteReq={request_id:'s1',short_id:'s1',model:'qwen3:4b',state:'started',elapsed_s:30};
const base=clone(live);base.hosts.forEach(x=>{x.inflight=[];x.inflight_count=0});base.routes=[];base.queue.entries=[];
const at=(o)=>({...clone(base),...o});
let f1=at({pcs:[pcs(1),pcs(2)],sites:[{name:'medianet-vm',online:true,booked_count:1,slots:11,inflight:[siteReq]}]});
plan=bxPlan(f1,epoch,true,60000);
assert.deepEqual(plan.places.get('q'),['s1']);assert(![...plan.places.keys()].some(k=>k.startsWith('s:')),'no site row slot');
assert(plan.html.get('s1').includes('bk-route')&&plan.html.get('s1').includes('fb-q')&&!plan.html.get('s1').includes('medianet-vm'),'site name only in the hover card');
assert(bxFields(BX.recs.get('s1')).some(([k,v])=>k==='Site'&&v.startsWith('medianet-vm')));
assert.equal(plan.busy.size,0);
// ... the hub learns the PC: the same brick (same key) goes straight to that PC's shelf
let f2=at({pcs:[pcs(1),{...pcs(2),state:'in_use',inflight_count:1,inflight:[{...siteReq,attribution_basis:'x-served-by header'}]}],sites:[{name:'medianet-vm',online:true,booked_count:1,slots:11,inflight:[]}]});
plan=bxPlan(f2,epoch,true,61500);
assert.deepEqual(plan.places.get('p:medianet-vm/medianet2'),['s1']);assert(!(plan.places.get('q')||[]).length);
assert(plan.busy.has('p:medianet-vm/medianet2')&&plan.html.get('s1').includes('bk-run'));
// old site build (the PC is never named): the brick goes to the one PC the site reports busy with that model ...
reset();BX.guess.clear();
const busy=(n,loaded)=>({...pcs(n),state:'in_use',inflight_count:1,inflight_unmatched:1,loaded_models:loaded});
let f3=at({pcs:[pcs(1),busy(2,['qwen3:4b']),busy(3,['gemma3:1b'])],sites:[{name:'medianet-vm',online:true,booked_count:2,slots:11,inflight:[siteReq,{...siteReq,request_id:'s2',model:'gemma3:1b'}]}]});
plan=bxPlan(f3,epoch,false,70000);
assert.deepEqual(plan.places.get('p:medianet-vm/medianet2'),['s1']);assert.deepEqual(plan.places.get('p:medianet-vm/medianet3'),['s2']);
assert.equal(plan.taken.get('p:medianet-vm/medianet2'),1);
assert(!flPcCardHTML(f3.pcs[1],epoch,f3.sites[0],plan.taken.get('p:medianet-vm/medianet2')).includes('bk-pad'),'the landing pad gives way to the brick');
assert(flPcCardHTML(f3.pcs[1],epoch,f3.sites[0],0).includes('bk-pad'));
assert(bxFields(BX.recs.get('s1')).some(([k])=>k==='PC match'));
// ... and when that is not exactly one PC it waits in the queue and goes from there to the tray when it ends
reset();BX.guess.clear();
let f4=at({pcs:[busy(2,['qwen3:4b']),busy(3,['qwen3:4b'])],sites:[{name:'medianet-vm',online:true,booked_count:2,slots:11,inflight:[siteReq,{...siteReq,request_id:'s2'}]}]});
plan=bxPlan(f4,epoch,true,80000);plan=bxPlan(f4,epoch,true,80000+BX_HOLD_MS+5);
assert.deepEqual(plan.places.get('q').slice().sort(),['s1','s2']);assert(!plan.taken.size&&plan.html.get('s1').includes('bk-route'));
let f5=at({pcs:[pcs(2),pcs(3)],sites:[{name:'medianet-vm',online:true,booked_count:0,slots:11,inflight:[]}],
  routes:['s1','s2'].map(id=>({request_id:id,short_id:id,model:'qwen3:4b',state:'finished',outcome:'routed',device_name:'medianet-vm',ts:live.ts+2,finished_at:live.ts+2,latency_ms:31000}))});
plan=bxPlan(f5,epoch,true,90000);
assert.deepEqual(plan.places.get('q').slice().sort(),['s1','s2']);assert(plan.html.get('s1').includes('bk-ok'));
plan=bxPlan(f5,epoch,true,90000+BX_END_MS+1);
assert.deepEqual(plan.places.get('tray').slice().sort(),['s1','s2']);assert(!(plan.places.get('q')||[]).length);
// a guess is kept while that PC stays busy, even if a second PC loads the same model later
reset();BX.guess.clear();
plan=bxPlan(at({pcs:[busy(2,['qwen3:4b']),pcs(3)],sites:[{name:'medianet-vm',online:true,inflight:[siteReq]}]}),epoch,false,95000);
assert.deepEqual(plan.places.get('p:medianet-vm/medianet2'),['s1']);
plan=bxPlan(at({pcs:[busy(2,['qwen3:4b']),busy(3,['qwen3:4b'])],sites:[{name:'medianet-vm',online:true,inflight:[siteReq]}]}),epoch,true,96500);
assert.deepEqual(plan.places.get('p:medianet-vm/medianet2'),['s1'],'no flight back to the queue');
// ranking: tasks first, utilisation within 15 points keeps the previous order (no back-and-forth)
const m=(key,t,u)=>({key,name:key,t,u});const sc=x=>[x.t,x.u];
assert.deepEqual(flRankWork([m('a',1,10),m('b',2,0),m('c',1,90)],[],sc).map(x=>x.key),['b','c','a']);
assert.deepEqual(flRankWork([m('a',1,50),m('c',1,60)],['a','c'],sc).map(x=>x.key),['a','c']);
assert.deepEqual(flRankWork([m('a',1,50),m('c',1,60)],['c','a'],sc).map(x=>x.key),['c','a']);
assert.deepEqual(flRankIdle([{name:'off',k:'offline'},{name:'u',k:'user'},{name:'b',k:'available'},{name:'a',k:'available'}],x=>x.k).map(x=>x.name),['a','b','u','off']);
// one idle grid for the whole fleet: ready first, then in use by its user / customer, then offline; home and cafe mixed, natural name order
const mixed=[['vulcan-g0','user'],['medianet10','available'],['raider','user'],['medianet2','available'],['sonic','available'],['medianet11','offline'],['vulcan-g1','available'],['medianet9','user']].map(([name,k])=>({name,k}));
assert.deepEqual(flRankIdle(mixed,x=>x.k).map(x=>x.name),['medianet2','medianet10','sonic','vulcan-g1','medianet9','raider','vulcan-g0','medianet11']);
assert.deepEqual(flRankIdle(mixed.slice().reverse(),x=>x.k).map(x=>x.name),flRankIdle(mixed,x=>x.k).map(x=>x.name),'stable whatever the feed order');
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

    def test_one_fleet_no_site_section_and_tray_like_the_queue(self):
        import re
        html = DASHBOARD_HTML
        for gone in ("Medianet PCs", "fl-pcsec", "fl-pchead", "fl-pcnote", 'id="fl-pcs"', 'id="fl-pcidle"', "flPcHeadHTML", "'s:'+", "fl-secs"):
            self.assertNotIn(gone, html)
        self.assertEqual(html.count('class="fl-grid fl-work"'), 1)          # one Working zone
        self.assertEqual(html.count('class="fl-grid fl-idlegrid"'), 1)      # one idle grid
        render = html[html.index("function flRender(){"):html.index("function flTick(){")]
        self.assertIn("hostCards.map(c=>Object.assign(flHostUnit(c)", render)
        self.assertIn(".concat(pcs.map(p=>Object.assign(flPcUnit(p", render)
        self.assertEqual(render.count("flUnitHTML(u,epoch)"), 2)             # the same card for both zones, whatever the site
        self.assertIn("flCardFlip(beforeCards)", render)                     # a machine changing zone slides, it never pops
        self.assertNotIn("live.machines", html)
        # the tray lays its bricks out exactly like the queue lane, and no smaller brick variant is left
        lane = re.search(r"\.fl-qlane\{(display:[^}]*)\}", html).group(1)
        tray = re.search(r"\.fl-tray\{([^}]*)\}", html).group(1)
        for rule in ("display:flex", "flex-wrap:wrap", "gap:8px 6px", "padding:8px 2px 4px", "align-items:flex-start"):
            self.assertIn(rule, lane)
            self.assertIn(rule, tray)
        self.assertNotIn(".bk.fb.sm", html)
        self.assertNotIn("'sm fb-c'", html)

    def test_page_reloads_once_when_the_server_serves_a_new_page(self):
        import dashboard_page
        self.assertRegex(dashboard_page.PAGE_BUILD, r"^[0-9a-f]{12}$")
        self.assertNotIn("__PAGE_BUILD__", DASHBOARD_HTML)
        self.assertIn("const PAGE_BUILD='%s';" % dashboard_page.PAGE_BUILD, DASHBOARD_HTML)
        node = shutil.which("node")
        if not node:
            self.skipTest("Node.js is not installed")
        script = DASHBOARD_HTML.split("<script>")[-1].split("</script>")[0]
        fn = script[script.index("const PAGE_BUILD="):script.index("async function loadHistory()")]
        code = r"""
const assert=require('node:assert/strict');
let reloads=0;const store=new Map();
const location={reload(){reloads++}},sessionStorage={getItem:k=>store.has(k)?store.get(k):null,setItem:(k,v)=>store.set(k,v)};
const FQ={drag:null},TEST_PENDING=new Set(),document={activeElement:null};
""" + fn + r"""
assert.equal(pageBuildCheck(undefined),false);assert.equal(pageBuildCheck(''),false);assert.equal(pageBuildCheck(PAGE_BUILD),false);assert.equal(reloads,0);
FQ.drag={};assert.equal(pageBuildCheck('newbuild0001'),false);FQ.drag=null;            // never while a brick is dragged
document.activeElement={tagName:'INPUT'};assert.equal(pageBuildCheck('newbuild0001'),false);document.activeElement=null;
TEST_PENDING.add('x');assert.equal(pageBuildCheck('newbuild0001'),false);TEST_PENDING.clear();
assert.equal(reloads,0);
assert.equal(pageBuildCheck('newbuild0001'),true);assert.equal(reloads,1);
assert.equal(pageBuildCheck('newbuild0001'),false);assert.equal(reloads,1);             // once per version: no reload loop
assert.equal(pageBuildCheck('newbuild0002'),true);assert.equal(reloads,2);
console.log('reload ok');
"""
        out = subprocess.run([node, "-e", code], capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr + out.stdout)
        self.assertIn("reload ok", out.stdout)

    def test_feeds_carry_the_page_build(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "ollama_front.py")) as f:
            front = f.read()
        self.assertIn("from dashboard_page import PAGE_BUILD", front)
        self.assertIn('"stats": stats, "page_build": PAGE_BUILD}', front)
        self.assertIn('live["page_build"] = PAGE_BUILD', front)

    def test_fixture_is_a_real_feed_shape(self):
        with open(FIXTURE) as f:
            d = json.load(f)
        self.assertFalse(d["sample"])
        self.assertTrue(any(h["inflight"] for h in d["hosts"]))
        self.assertTrue(any(r["outcome"] == "shed" for r in d["routes"]))


if __name__ == "__main__":
    unittest.main()
