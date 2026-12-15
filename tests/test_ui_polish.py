"""Dashboard polish of 2026-12-15: the four things the owner saw wrong on the live page, plus what came with them.

1. Badge unlocks are a corner toast, one at a time, never a full-screen modal; awards found in old history get at most
   three toasts per page load.
2. A task running on a cafe PC is a real brick on that PC's shelf. The site names the PC the moment it picks it
   (tunnel "pick" frame -> route row with the PC while the request still runs); until a request is named, the PC shows
   a landing pad with the model, never a grey "+1 running" count, and the request rests on the always-present site row.
3. "In flight n of m slots" counts every site, not only the home GPU hosts.
4. Plain worker states (Serving n/m, Ready, In use by its user, Offline) and no Offline for one missed sample.
Also: a long generation whose slot is still booked stays a running brick, and the Nodes rows carry release info.
The page checks run the page's own script blocks in Node with small DOM stubs."""
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import dashboard_api  # noqa: E402
import fleet_live_view  # noqa: E402
import fleet_node as fn  # noqa: E402
import fleet_site  # noqa: E402
import fleet_tunnel as ft  # noqa: E402
from dashboard_api import route_event  # noqa: E402
from dashboard_page import DASHBOARD_HTML  # noqa: E402
from event_log import EventLog  # noqa: E402

SCRIPT = DASHBOARD_HTML.split("<script>")[-1].split("</script>")[0]
STYLE = DASHBOARD_HTML[:DASHBOARD_HTML.index("<body")]


def block(start, end):
    return SCRIPT[SCRIPT.index(start):SCRIPT.index(end)]


def run_node(test, code):
    node = shutil.which("node")
    if not node:
        test.skipTest("Node.js is not installed")
    out = subprocess.run([node, "-e", code], capture_output=True, text=True, timeout=30)
    test.assertEqual(out.returncode, 0, out.stderr[-3000:] + out.stdout[-1000:])
    return out.stdout


# ----------------------------------------------------------------------------------------------- 1. unlock toasts
TOAST_JS = r"""
const assert=require('node:assert/strict');
const esc=s=>String(s??'').replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('"','&quot;');
class El{constructor(){this.children=[];this.listeners={};this.style={setProperty(){}};const s=new Set();this.classList={add:c=>s.add(c),remove:c=>s.delete(c),contains:c=>s.has(c)};this.innerHTML=''}
  setAttribute(){} append(c){this.children.push(c);c.parent=this} remove(){const i=this.parent.children.indexOf(this);if(i>=0)this.parent.children.splice(i,1)}
  addEventListener(t,f){this.listeners[t]=f} contains(){return false} matches(){return false}}
const body=new El();let box=null;
const document={createElement:()=>new El(),body:{append(e){box=e;body.append(e)}},querySelector:()=>null,activeElement:null};
const $=s=>s==='#fb-toasts'?box:null;
const matchMedia=()=>({matches:false});
const store={};const localStorage={getItem:k=>k in store?store[k]:null,setItem:(k,v)=>{store[k]=String(v)}};
const timers=[];const setTimeout=(f,ms)=>{timers.push({f,ms});return timers.length};const clearTimeout=()=>{};
const runTimers=max=>{for(const t of timers.splice(0))if(t.ms<=max)t.f()};
const FB={seenKey:'fleetBadgeSeen'},FB_TIERS=['legendary','platinum','gold','silver','bronze'],FB_HT={};
const fbBrick=b=>'<span class="fb-brick">'+b.icon+'</span>';
function fbReveal(){throw Error('the full-screen reveal must never open by itself')}
/*TOASTS*/
const award=(i,tier,backfill,at)=>({badge:{id:'b'+i,name:'Badge '+i,tier,icon:'*',points:5,desc:'d'},holder:'h'+i,htype:'model',earned_at:at,evidence:{value:1,unit:'x',backfill}});
const shown=()=>box?box.children.length:0;

// first visit ever (nothing seen): only the single latest award gets a toast
fbCheckNew({recent:[award(1,'bronze',true,100),award(2,'gold',true,100),award(3,'silver',true,90)]});
assert.equal(shown(),1);assert.equal(FB_Q.length,0);assert(box.children[0].innerHTML.includes('Badge 2'));
assert.equal(store.fleetBadgeSeen,'100');
// it is a toast: no dialog, no modal, a click target for Achievements and a dismiss button
const html=box.children[0].innerHTML;
assert(!/aria-modal|role="dialog"/.test(html)&&html.includes('data-fb-open')&&html.includes('data-fb-dismiss')&&html.includes('from history'),html);
// it leaves by itself after FB_TOAST_MS (about 6 s)
assert(FB_TOAST_MS>=5000&&FB_TOAST_MS<=7000);
assert(timers.some(t=>t.ms===FB_TOAST_MS));
runTimers(FB_TOAST_MS);runTimers(1000);assert.equal(shown(),0);

// six more awards found in history: queued one at a time, and only FB_BACKFILL_MAX (3) per page load in total -> 2 left
fbCheckNew({recent:[1,2,3,4,5,6].map(i=>award(10+i,i===4?'legendary':'bronze',true,200+i))});
assert.equal(shown(),1,'one toast at a time');assert.equal(FB_Q.length,1);
assert(box.children[0].innerHTML.includes('Badge 14'),'best tier first');
let seenToasts=1;
for(let i=0;i<6;i++){runTimers(FB_TOAST_MS);assert(shown()<=1,'never two toasts');runTimers(1000);if(shown())seenToasts++}
assert.equal(seenToasts,2);assert.equal(FBT.backfill,FB_BACKFILL_MAX);
assert.equal(FBT.shown,3,'three history toasts in total for this page load');
// the last history toast says how many more are only in the list
// a later poll with yet more history awards shows nothing; a genuinely new award still gets its toast
for(let i=0;i<3;i++){runTimers(FB_TOAST_MS);runTimers(1000)}
fbCheckNew({recent:[award(30,'gold',true,300),award(31,'gold',true,301)]});
assert.equal(shown(),0);assert.equal(FB_Q.length,0);
fbCheckNew({recent:[award(40,'silver',false,400)]});
assert.equal(shown(),1);assert(!box.children[0].innerHTML.includes('from history'));
// the "+n more" note sits on the last toast of a batch
const pick=fbPickNew([1,2,3,4,5].map(i=>award(50+i,'bronze',false,500+i)),'450',0);
assert.equal(pick.fresh.length,FB_BATCH_MAX);assert.equal(pick.fresh[pick.fresh.length-1].more,2);assert.equal(pick.fresh[0].more,0);
console.log('toasts ok');
"""


class UnlockToasts(unittest.TestCase):
    def test_toasts_queue_one_at_a_time_and_cap_history_awards(self):
        toasts = block("const FB_Q=[],FB_TOAST_MS", "function fbReveal(a,more){")
        self.assertIn("toasts ok", run_node(self, TOAST_JS.replace("/*TOASTS*/", toasts)))

    def test_toast_sits_in_a_corner_and_does_not_block_the_page(self):
        css = STYLE[STYLE.index(".fb-toasts{"):]
        rule = css[:css.index("}")]
        self.assertIn("position:fixed", rule)
        self.assertIn("bottom:", rule)
        self.assertIn("right:", rule)
        self.assertIn("pointer-events:none", rule)      # the container never swallows clicks meant for the page
        self.assertNotIn("inset:0", rule)
        # only the two deliberate actions open the full reveal: the replay button and a Recently earned row
        self.assertEqual(SCRIPT.count("fbReveal("), 3, "definition + replay button + Recently earned row")
        self.assertIn("$('#fb-replay').onclick", SCRIPT)


# ----------------------------------------------------------------------------------------------- 2. PC bricks
def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class FakePC:
    """An Ollama-like PC that answers only when released, so the test can look while the request is running."""

    def __init__(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        self.release = threading.Event()
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers.get("content-length") or 0))
                outer.release.wait(15)
                body = b'{"response":"ok"}'
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.release.set()
        self.srv.shutdown()


class SitePickNotice(unittest.TestCase):
    def test_site_announces_the_pc_before_that_pc_answers(self):
        d = tempfile.mkdtemp(prefix="site-pick-")
        pc = FakePC()
        try:
            site = fleet_site.Site(os.path.join(d, "site"))
            site.pcs = {"medianet3": {"ip": "127.0.0.1", "port": pc.port, "ts": time.time(), "ollama_ok": True, "inflight": 0, "fails": 0,
                                      "open_until": 0, "vram_gb": 4.0, "loaded": [], "models": [{"name": "gemma3:1b", "size": 1_000_000_000}],
                                      "gpus": [{"index": 0, "name": "GTX 1650", "memory_total_mb": 4096, "memory_used_mb": 1500}]}}
            site.fst = SimpleNamespace(_read=lambda: {"nodes": {"medianet3": {"status": "approved", "token": "test-only", "role": "pc", "node_id": "medianet3"}}},
                                       audit=lambda *a, **k: None)
            site.inventory_routing = lambda p: "verified"
            site.eligibility = lambda n: (True, None, None)
            notices, result = [], {}

            def call():
                result["r"] = site.handle("POST", "/api/generate", {"content-type": "application/json"},
                                          json.dumps({"model": "gemma3:1b"}).encode(), notify=notices.append)
            t = threading.Thread(target=call, daemon=True)
            t.start()
            for _ in range(100):
                if notices:
                    break
                time.sleep(0.05)
            self.assertEqual(notices, [{"pc": "medianet3"}])
            self.assertNotIn("r", result, "the notice came before the PC answered")
            pc.release.set()
            t.join(10)
            status, headers, body = result["r"]
            self.assertEqual(status, 200)
            self.assertEqual(headers["x-fleet-pc"], "medianet3")
            self.assertEqual(b"".join(body), b'{"response":"ok"}')
            # a caller without notify (older tunnel client) is served exactly as before
            status, _, body = site.handle("POST", "/api/generate", {"content-type": "application/json"}, json.dumps({"model": "gemma3:1b"}).encode())
            self.assertEqual((status, b"".join(body)), (200, b'{"response":"ok"}'))
        finally:
            pc.close()
            shutil.rmtree(d, ignore_errors=True)


class PickFrameThroughTheHub(unittest.TestCase):
    """Real hub front, a site dialing out over the tunnel: the route row names the PC while the request is still open."""

    @classmethod
    def setUpClass(cls):
        cls.d = tempfile.mkdtemp(prefix="fleet-pick-")
        sd = os.path.join(cls.d, "state")
        cls.st = fn.FleetState(sd)
        cls.st.init_keys()
        jt = cls.st.create_join_token("t", auto_approve=True)
        cls.tok = cls.st.join(jt, "site-a", "id1", role="site-controller")["node_token"]
        cls.port = free_port()
        cls.db = os.path.join(cls.d, "ev.db")
        hosts = os.path.join(cls.d, "fleet_hosts.json")
        with open(hosts, "w") as f:
            json.dump([{"name": "home", "url": f"http://127.0.0.1:{cls.port}", "route": False}], f)
        env = {**os.environ, "JEV_PORT": str(cls.port), "JEV_HOST": "127.0.0.1", "FLEET_ROLE": "hub", "FLEET_STATE_DIR": sd,
               "JEV_EVENT_DB": cls.db, "ENABLE_GPU_ROUTE": "1", "FLEET_SELF_NAME": "home", "FLEET_HOSTS_FILE": hosts,
               "OLLAMA_UPSTREAM": "http://127.0.0.1:9", "GPU_LEASE_FILE": os.path.join(cls.d, "l.json"), "JEV_TLS_PORT": ""}
        py = os.path.join(ROOT, ".venv", "bin", "python")
        cls.proc = subprocess.Popen([py, os.path.join(ROOT, "ollama_front.py")], cwd=cls.d, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(60):
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{cls.port}/fleet/pubkey", timeout=2)
                break
            except Exception:
                time.sleep(0.5)
        else:
            raise RuntimeError("hub did not start")
        cls.hold = threading.Event()

        def handler(method, path, headers, body, notify=None):
            if path == "/api/ps":
                return 200, {"content-type": "application/json"}, iter([b'{"models":[]}'])
            if path.startswith("/api/chat"):
                if notify:
                    notify({"pc": "pc 1<>"})          # sanitised to "pc1" on the way
                cls.hold.wait(20)                     # the PC is still thinking: no reply head yet
                return 200, {"content-type": "application/json", "x-served-by": "pc1"}, iter([json.dumps({"message": {"content": "done"}, "done": True}).encode()])
            return 404, {}, iter([b"{}"])

        gpus = [{"index": 0, "name": "NVIDIA GeForce RTX 3070", "utilization_pct": 3.0, "memory_used_mb": 500.0, "memory_total_mb": 8192.0, "temperature_c": 45.0}]
        cls.tc = ft.TunnelClient(f"ws://127.0.0.1:{cls.port}/fleet/tunnel", {"Authorization": f"Bearer {cls.tok}"}, handler,
                                 lambda: {"gpus": gpus, "models": [{"name": "qwen2.5:3b", "size": 1900000000}], "slots": 2, "yielded": False,
                                          "nodes": [{"name": "pc1", "online": True, "ollama_ok": True, "gpus": gpus, "inflight": 0}]},
                                 state_every=1.0)
        cls.tc.start()

    @classmethod
    def tearDownClass(cls):
        cls.hold.set()
        cls.tc.stop.set()
        cls.proc.terminate()
        try:
            cls.proc.wait(8)
        except subprocess.TimeoutExpired:
            cls.proc.kill()
        shutil.rmtree(cls.d, ignore_errors=True)

    def rows(self):
        try:
            c = sqlite3.connect(f"file:{self.db}?mode=ro", uri=True, timeout=2)
            try:
                return [json.loads(w) for (w,) in c.execute("SELECT why FROM events WHERE kind='route' ORDER BY id")]
            finally:
                c.close()
        except sqlite3.Error:
            return []

    def test_running_route_names_the_pc_before_the_reply_head(self):
        self.assertTrue(self.tc.handler_notifies)
        for _ in range(40):
            fl = json.load(urllib.request.urlopen(f"http://127.0.0.1:{self.port}/gpu/fleet", timeout=5))
            h = [x for x in fl["hosts"] if x["name"] == "site-a"]
            if h and h[0]["online"]:
                break
            time.sleep(0.5)
        self.assertTrue(h and h[0]["online"], fl)
        answer = {}

        def ask():
            req = urllib.request.Request(f"http://127.0.0.1:{self.port}/api/chat", headers={"Content-Type": "application/json"},
                                         data=json.dumps({"model": "qwen2.5:3b", "messages": [{"role": "user", "content": "hi"}], "stream": False}).encode())
            answer["body"] = urllib.request.urlopen(req, timeout=40).read().decode()
        t = threading.Thread(target=ask, daemon=True)
        t.start()
        named = []
        for _ in range(100):
            named = [r for r in self.rows() if r.get("state") == "started" and r.get("pc") == "pc1"]
            if named:
                break
            time.sleep(0.1)
        try:
            self.assertTrue(named, "no running route row named the PC while the request was open: %r" % self.rows())
            self.assertNotIn("body", answer, "the PC was named while the request was still running")
            self.assertFalse([r for r in self.rows() if r.get("state") in ("finished", "error")])
            live = json.load(urllib.request.urlopen(f"http://127.0.0.1:{self.port}/fleet/live", timeout=10))
            running = [r for r in live["routes"] if r["state"] == "started"]
            self.assertTrue(running and running[0]["pc"] in ("pc1", None))     # the feed carries the same row
        finally:
            self.hold.set()
            t.join(40)
        self.assertIn("done", answer.get("body", ""))
        started = [r for r in self.rows() if r.get("state") == "started"]
        self.assertEqual(len([r for r in started if r.get("pc") == "pc1"]), 1, "the reply head repeating the same PC adds no second row")
        self.assertEqual(len({r["started_at"] for r in started}), 1, "naming the PC keeps the request's start time")
        fin = [r for r in self.rows() if r.get("state") == "finished"]
        self.assertTrue(fin and fin[-1].get("pc") == "pc1")


LIVE_STUBS = r"""
const assert=require('node:assert/strict');
const esc=s=>String(s??'').replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;').replaceAll('"','&quot;');
const modelHue=()=>120,dur=s=>Math.round(s)+'s',hhmm=()=>'12:00:00',shortGpuName=n=>String(n||'GPU').replace(/NVIDIA |GeForce /g,''),fmtMs=ms=>ms+' ms';
const setText=()=>{},setHTML=()=>{},matchMedia=()=>({matches:false}),addEventListener=()=>{},innerWidth=1440,innerHeight=900,tab='live';
const document={createElement:()=>({setAttribute(){},hidden:true,content:{}}),body:{append(){}},querySelectorAll:()=>[],querySelector:()=>null};
const $=()=>null,toggleDrawer=()=>{},renderDrawerEvents=()=>{},CSS={escape:s=>s};
const enrolledDevice=()=>null;
function flRender(){}
/*BRICKS*/
/*STATES*/
/*LIVE*/
"""

PC_JS = LIVE_STUBS + r"""
const epoch=1000;
const pc=(o)=>({id:'medianet3',name:'medianet3',site:'medianet-vm',reported:true,online:true,state:'in_use',inference_ready:true,gpus:[],
  loaded_models:['gemma3:1b'],loaded_age_s:3,inflight_count:1,inflight_unmatched:0,inflight:[],...o});
const chip={request_id:'r1',short_id:'r1',model:'gemma3:1b',state:'started',elapsed_s:15,started_at:985,attribution_basis:'x-served-by header'};
const site={name:'medianet-vm',online:true,inflight:[],booked_count:1,slots:11};

// a named request is a real running brick on the PC's own shelf: model name + live timer from its real start
let h=flPcCardHTML(pc({inflight:[chip]}),epoch,site);
assert(/class="bk fb bk-run fb-c" data-k="r1"/.test(h)&&h.includes('<span class="bk-n">gemma3:1b</span>')&&h.includes('data-el="985.0"'),h);
assert(h.includes('data-slot="p:medianet-vm/medianet3"')&&!h.includes('bk-pad')&&!/\+\d+ running/.test(h),h);
assert(h.includes('aria-label=\"Serving\"')&&h.includes('ws-busy'));

// busy per the controller but the request is not named yet: a landing pad in the running colour with the model the
// waiting requests share -- never the grey "+1 running" count, and never a second request brick
const waiting={...site,inflight:[{...chip,request_id:'w1'},{...chip,request_id:'w2'}]};
h=flPcCardHTML(pc({inflight_unmatched:1}),epoch,waiting);
assert(h.includes('class="bk sm bk-pad"')&&h.includes('<span class="bk-n">gemma3:1b</span>')&&!/\+\d+ running/.test(h)&&!h.includes('bk-gone')&&!h.includes('class="bk fb'),h);
// two different models wait and the PC holds exactly one of them: that one
h=flPcCardHTML(pc({inflight_unmatched:1,loaded_models:['qwen3:4b']}),epoch,{...site,inflight:[{...chip,request_id:'w1'},{...chip,request_id:'w2',model:'qwen3:4b'}]});
assert(h.includes('bk-pad')&&h.includes('<span class="bk-n">qwen3:4b</span>'),h);
// nothing certain (two models wait, the PC holds both): the pad says only "running"
h=flPcCardHTML(pc({inflight_unmatched:1,loaded_models:['qwen3:4b','gemma3:1b']}),epoch,{...site,inflight:[{...chip,request_id:'w1'},{...chip,request_id:'w2',model:'qwen3:4b'}]});
assert(h.includes('bk-pad')&&h.includes('<span class="bk-n">running</span>'),h);
assert.equal(flPadModel(pc({loaded_models:['gemma3:1b']}),{...site,inflight:[]}),'gemma3:1b');
assert.equal(flPadBrick(0,'x'),'');assert(flPadBrick(3,null).includes('running ×3'));

// there is no site row: one queue for the whole fleet. A request its site accepted without naming the PC waits in the
// top queue as a "routing" brick and moves to the PC shelf when the feed names it (same key = the same DOM node, so it
// flies there), and it never goes back
assert.equal(typeof flPcHeadHTML,'undefined');
/*QUEUE*/
/*BOXES*/
const feedAt=(where)=>({ts:epoch,hosts:[],machines:[],queue:{entries:[]},routes:[],decisions:[],unattributed_inflight:[],
  pcs:[pc({inflight:where==='pc'?[chip]:[],inflight_unmatched:where==='pc'?0:1})],sites:[{...site,inflight:where==='site'?[chip]:[]}]});
FQ.items=[];
const other=pc({id:'medianet5',name:'medianet5',inflight_unmatched:1});       // a second busy PC with the same model: the site's report does not single one out
const twoBusy=f=>({...f,pcs:[...f.pcs,other]});
let plan=bxPlan(twoBusy(feedAt('site')),epoch,false,1000);
assert.deepEqual(plan.places.get('q'),['r1']);assert(!plan.places.get('s:medianet-vm')&&plan.html.get('r1').includes('bk-route'));
plan=bxPlan(twoBusy(feedAt('pc')),epoch,true,2500);
assert.deepEqual(plan.places.get('p:medianet-vm/medianet3'),['r1']);assert(!(plan.places.get('q')||[]).length);
assert(plan.busy.has('p:medianet-vm/medianet3'));
console.log('pc bricks ok');
"""

KPI_JS = LIVE_STUBS + r"""
const card=(name,used,slots)=>({key:name,name,host:{name,inflight:used,slots,gpus:[],loaded:[],perf:{}},live:{name,inflight_count:used,slots,inflight:[]}});
const cards=[card('raider',0,2),card('vulcan-g0',0,2),card('vulcan-g1',1,2),card('sonic',0,2)];
// what the owner saw: 1 request at home, 7 at the cafe, cafe slot limit 11 -> "8 of 19", not "1 of 8"
const ov={hosts:[{name:'medianet-vm',tunnel:true,inflight:7,slots:11},{name:'raider',inflight:0,slots:2}]};
const oldFeed={hosts:[],queue:{depth:0,entries:[]},collected:{queue:true},decisions:[],pcs:[],sites:[{name:'medianet-vm',online:true,inflight:[],inflight_count:0}]};
let T=flTotals(oldFeed,cards,ov);
assert.deepEqual([T.used,T.slots,T.home,T.sites],[8,19,1,7]);
let k=flKpis(oldFeed,cards,ov);
assert(/In flight<\/span><strong>8 <small>of 19 slots<\/small>/.test(k),k);
assert(k.includes('1 home · 7 at sites'),k);
// the new feed states the totals itself (hub bookings through every controller); they win over the fallback
const newFeed={...oldFeed,totals:{inflight:9,slots:19,slots_complete:true,home_inflight:1,site_inflight:8}};
T=flTotals(newFeed,cards,null);assert.deepEqual([T.used,T.slots],[9,19]);
// request bricks on screen are never undercounted when the booking number lags, and the pill never double counts a
// busy PC whose request still waits on the site row
const lag={...oldFeed,sites:[{name:'medianet-vm',online:true,inflight:[{request_id:'a'},{request_id:'b'}]}],
  pcs:[{site:'medianet-vm',inflight:[{request_id:'c'}],inflight_count:1},{site:'medianet-vm',inflight:[],inflight_count:1}]};
T=flTotals(lag,cards,{hosts:[{name:'medianet-vm',tunnel:true,inflight:1,slots:11}]});
assert.deepEqual([T.used,T.sites],[4,3]);
// a slot limit that is not reported: the sum of the known ones, marked as a lower bound
T=flTotals({...oldFeed,sites:[{name:'lab',online:true,inflight:[]}]},cards,null);
assert.equal(T.slots,8);assert(T.partial);
assert(flKpis({...oldFeed,sites:[{name:'lab',online:true,inflight:[]}]},cards,null).includes('of 8+ slots'));
console.log('kpi ok');
"""

STATE_JS = r"""
const assert=require('node:assert/strict');
let DEV=null;const enrolledDevice=h=>DEV;
/*STATES*/
const home=o=>({name:'vulcan-g0',online:true,state:'up',route:true,inflight:0,slots:2,...o});
// the four plain states
assert.equal(workerState(home({})).txt,'Ready');
assert.equal(workerState(home({inflight:1})).txt,'Serving 1/2');
assert.equal(workerState(home({inflight:2})).txt,'Serving 2/2');
assert.equal(workerState(home({yielded:true})).txt,'In use by its user');
assert.equal(workerState(home({online:false})).txt,'Offline');
// readiness that was simply never tested is not a state of its own (it was "IDLE · READINESS UNKNOWN")
assert.equal(workerState(home({inference_ready:null})).txt,'Ready');
assert.equal(workerState(home({inference_ready:false})).txt,'Not ready');
assert.deepEqual([workerState(home({state:'down'})).txt,workerState(home({state:'down'})).key],['Not answering','circuit']);
assert.equal(workerState({kind:'pc',online:true}).txt,'Ready');
assert.equal(workerState({kind:'pc',online:true,inflight:1}).txt,'Serving 1');
assert.equal(workerState({kind:'pc',online:true,customer_active:true}).txt,'In use by its user');
assert.equal(workerState({kind:'pc',online:false}).txt,'Offline');
for(const h of [home({}),home({inflight:1}),home({yielded:true}),home({online:false}),home({state:'down'}),home({state:'half_open'}),home({route:false}),{kind:'pc',online:true},{kind:'pc',status:'pending'}]){
  const t=workerState(h).txt;assert(!/UNKNOWN|READINESS|·/.test(t)&&t.length<=20&&t!==t.toUpperCase(),t)}

// Offline needs more than one missed sample: a host that was up keeps its state through a single miss ...
const sample=(online,extra)=>[home({online,...extra})];
let t0=1000000;
let rows=settleOnline(sample(true),'t:',t0);assert.equal(workerState(rows[0]).txt,'Ready');
rows=settleOnline(sample(false,{yielded:true}),'t:',t0+5000);
assert.equal(rows[0].online,true);assert.equal(rows[0].settling,true);assert.equal(workerState(rows[0]).txt,'In use by its user');
rows=settleOnline(sample(false),'t:',t0+10000);assert.notEqual(workerState(rows[0]).txt,'Offline');
// ... and turns Offline when it really stays away (3 samples in a row spanning 12 s)
rows=settleOnline(sample(false),'t:',t0+17000);assert.equal(rows[0].online,false);assert.equal(workerState(rows[0]).txt,'Offline');
rows=settleOnline(sample(false),'t:',t0+22000);assert.equal(workerState(rows[0]).txt,'Offline');
// back online clears the count: the next single miss is forgiven again
rows=settleOnline(sample(true),'t:',t0+27000);assert.equal(workerState(rows[0]).txt,'Ready');
rows=settleOnline(sample(false),'t:',t0+32000);assert.notEqual(workerState(rows[0]).txt,'Offline');
// three quick misses inside the time floor are still not enough
rows=settleOnline(sample(false),'t:',t0+33000);rows=settleOnline(sample(false),'t:',t0+34000);assert.notEqual(workerState(rows[0]).txt,'Offline');
// a host that was never seen online shows Offline at once (page load with a host really down)
rows=settleOnline([home({name:'dead',online:false})],'t:',t0);assert.equal(workerState(rows[0]).txt,'Offline');
// an open circuit is the front's own verdict after repeated failures: shown as it is
rows=settleOnline([home({name:'c',online:false,state:'down'})],'t:',t0);assert.equal(workerState(rows[0]).txt,'Not answering');
console.log('states ok');
"""


class PcBricksOnThePage(unittest.TestCase):
    def blocks(self, js):
        from tests.test_fleet_live_pcs import _bricks
        return (js.replace("/*BRICKS*/", _bricks()).replace("/*STATES*/", block("/* FLEET-STATES-BEGIN", "/* FLEET-STATES-END */"))
                .replace("/*LIVE*/", block("const FL_OUT=", "function flRender(){"))
                .replace("/*QUEUE*/", block("/* FLEET-QUEUE-BEGIN", "/* FLEET-QUEUE-END */"))
                .replace("/*BOXES*/", block("/* FLEET-BOXES-BEGIN", "/* FLEET-BOXES-END */")))

    def test_running_task_is_a_brick_on_the_pc_and_unnamed_work_a_landing_pad(self):
        self.assertIn("pc bricks ok", run_node(self, self.blocks(PC_JS)))

    def test_no_grey_running_count_is_left_in_the_page(self):
        self.assertNotIn("+'+n+' running", SCRIPT)
        self.assertNotIn("READINESS UNKNOWN", DASHBOARD_HTML)

    # ------------------------------------------------------------------------------------------- 3. header totals
    def test_in_flight_counts_every_site(self):
        self.assertIn("kpi ok", run_node(self, self.blocks(KPI_JS)))


class FeedTotals(unittest.TestCase):
    def build(self, collected, events=(), now=None):
        d = tempfile.mkdtemp(prefix="feed-")
        try:
            log = EventLog(os.path.join(d, "e.db"))
            for ts, kw in events:
                rid = route_event(log, **kw)
                log._conn.execute("UPDATE events SET ts=? WHERE id=(SELECT MAX(id) FROM events)", (ts,))
                log._conn.commit()
            out = fleet_live_view.build(log.db_path, collected, lambda u: "host", now=now)
            log.close()
            return out
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_collect_keeps_the_site_controllers_load(self):
        view = {"hosts": [{"name": "raider", "url": "http://10.0.0.1:11434", "state": "up", "inflight": 1, "slots": 2, "queued": 0, "route": True},
                          {"name": "medianet-vm", "url": "http://medianet-vm.tunnel.fleet:11434", "state": "up", "inflight": 7, "slots": 11, "queued": 0, "route": True}]}
        c = fleet_live_view.collect(None, None, view, lambda u: "host")
        self.assertEqual([h["name"] for h in c["hosts"]], ["raider"])                       # still no GPU card for a controller
        self.assertEqual(c["site_load"], {"medianet-vm": {"inflight_count": 7, "slots": 11, "state": "up"}})

    def test_totals_add_every_site_to_the_home_hosts(self):
        hosts = [{"name": n, "device_id": "server:" + n, "state": "up", "slots": 2, "inflight_count": u, "queue_depth": 0, "route": True, "booked_at": []}
                 for n, u in (("raider", 0), ("vulcan-g0", 0), ("vulcan-g1", 1), ("sonic", 0))]
        devices = {"devices": [], "controllers": [{"name": "medianet-vm", "online": True}]}
        out = self.build({"hosts": hosts, "waiters": [], "devices": devices, "site_load": {"medianet-vm": {"inflight_count": 7, "slots": 11, "state": "up"}}})
        self.assertEqual(out["totals"], {"inflight": 8, "slots": 19, "slots_complete": True, "home_inflight": 1, "site_inflight": 7})
        site = [s for s in out["sites"] if s["name"] == "medianet-vm"][0]
        self.assertEqual((site["booked_count"], site["slots"]), (7, 11))
        # no site at all: the totals are the home hosts
        out = self.build({"hosts": hosts, "waiters": [], "devices": {"devices": [], "controllers": []}})
        self.assertEqual((out["totals"]["inflight"], out["totals"]["slots"], out["totals"]["site_inflight"]), (1, 8, 0))
        # a site whose limit is unknown: slots are the known sum, flagged incomplete, never invented
        out = self.build({"hosts": hosts, "waiters": [], "devices": devices, "site_load": {"medianet-vm": {"inflight_count": 2, "slots": None}}})
        self.assertEqual((out["totals"]["inflight"], out["totals"]["slots"], out["totals"]["slots_complete"]), (3, 8, False))

    def test_long_generation_with_its_slot_still_booked_stays_running(self):
        now = time.time()
        old = now - fleet_live_view.ACTIVE_MAX_AGE_S - 120            # started well past the expiry, never finished
        ev = lambda rid, t, state: (t, dict(request_id=rid, model="glm-4.7-flash:latest", state=state, device="server:vulcan-g1", queued_at=t - 1, started_at=t if state == "started" else None))
        events = [ev("long1", old, "started"), ev("ghost", old - 50, "started")]
        host = {"name": "vulcan-g1", "device_id": "server:vulcan-g1", "state": "up", "slots": 2, "inflight_count": 1, "queue_depth": 0, "route": True,
                "booked_at": [old + 0.4]}
        out = self.build({"hosts": [host], "waiters": [], "devices": None}, events, now=now)
        h = out["hosts"][0]
        self.assertEqual([c["request_id"] for c in h["inflight"]], ["long1"])             # a real brick with its real timer
        self.assertGreater(h["inflight"][0]["elapsed_s"], fleet_live_view.ACTIVE_MAX_AGE_S)
        self.assertEqual(h["inflight_unmatched"], 0)
        self.assertEqual([r["request_id"] for r in out["not_reported"]], ["ghost"])        # no booking vouches for this one
        # without the booking both are "no outcome reported", as before
        out = self.build({"hosts": [{**host, "booked_at": [], "inflight_count": 0}], "waiters": [], "devices": None}, events, now=now)
        self.assertEqual(sorted(r["request_id"] for r in out["not_reported"]), ["ghost", "long1"])


# ----------------------------------------------------------------------------------------------- 4. plain states
class PlainStates(unittest.TestCase):
    def test_states_and_offline_debounce(self):
        self.assertIn("states ok", run_node(self, STATE_JS.replace("/*STATES*/", block("/* FLEET-STATES-BEGIN", "/* FLEET-STATES-END */"))))

    def test_overview_and_nodes_samples_go_through_the_debounce(self):
        self.assertIn("OV=await r.json();settleOnline(OV.hosts,'o:')", SCRIPT)
        self.assertIn("settleOnline(NODES.home,'n:')", SCRIPT)


# ----------------------------------------------------------------------------------------------- Nodes: releases
class NodeReleases(unittest.TestCase):
    def fst(self, checks=None):
        manifests = {"home-sonic": {"version": "1.0.0-20261214230903", "commit": "a" * 40},
                     "home-vulcan": {"version": "1.0.0-20261214230904", "commit": "a" * 40},
                     "site-controller": {"version": "1.0.0-20261214230905", "commit": "a" * 40}}
        nodes = [{"name": "medianet-vm", "role": "site-controller", "status": "approved", "online": True, "version": "1.0.0-20261211212349",
                  "channel": "site-controller", "last_seen_s_ago": 3, "serve_url": None, "stats": {}, "reachable_nodes": [],
                  "last_check": {"ts": 100.0, "result": "updated", "error": None, "version": "1.0.0-20261214213435"},
                  "last_update": {"ts": 200.0, "result": "rolled_back", "from": "1.0.0-20261214213435", "to": "1.0.0-20261211212349", "reason": "manual"},
                  "previous": "1.0.0-20261211212349"}]
        return SimpleNamespace(manifest=lambda ch, v=None: manifests.get(ch), home_checks=checks or {}, nodes=lambda: nodes)

    def test_rows_carry_installed_release_commit_and_last_check(self):
        hosts = [{"name": "raider", "url": "http://10.0.0.11:11434", "is_self": True, "online": True},
                 {"name": "vulcan-g0", "url": "http://10.0.0.12:11444", "online": True},
                 {"name": "sonic", "url": "http://10.0.0.68:11435", "mode": "push", "online": True}]
        checks = {"home-sonic": {"ts": 500.0, "client": "10.0.0.68", "current": "1.0.0-20261214230903", "result": "up_to_date"}}
        out = dashboard_api.build_nodes(hosts, self.fst(checks), None)
        rel = {h["name"]: h["release"] for h in out["home"]}
        self.assertEqual(rel["raider"]["role"], "publisher")
        self.assertEqual(rel["raider"]["commit"], dashboard_api.RUNNING["commit"])
        self.assertEqual(rel["sonic"]["installed"], "1.0.0-20261214230903")
        self.assertEqual(rel["sonic"]["commit"], "a" * 40)                       # installed == latest: its commit is known
        self.assertEqual(rel["sonic"]["last_check"], {"ts": 500.0, "current": "1.0.0-20261214230903", "result": "up_to_date"})
        self.assertNotIn("client", rel["sonic"]["last_check"])                   # no address in the page payload
        self.assertEqual(rel["vulcan-g0"]["channel"], "home-vulcan")             # both vulcan GPUs share the machine's channel
        self.assertIsNone(rel["vulcan-g0"]["installed"])                         # not reported since the hub started: None, not guessed
        self.assertEqual(rel["vulcan-g0"]["latest"], "1.0.0-20261214230904")
        site = out["sites"][0]["release"]
        self.assertEqual((site["installed"], site["latest"]), ("1.0.0-20261211212349", "1.0.0-20261214230905"))
        self.assertIsNone(site["commit"])                                        # an older build: its commit is not known here
        self.assertEqual(site["last_update"]["result"], "rolled_back")
        self.assertEqual(site["last_check"]["ts"], 100.0)

    def test_running_commit_is_read_from_the_checkout(self):
        c = dashboard_api.RUNNING["commit"]
        self.assertTrue(c is None or (len(c) == 40 and set(c) <= set("0123456789abcdef")))
        d = tempfile.mkdtemp(prefix="git-")
        try:
            os.makedirs(os.path.join(d, ".git", "refs", "heads"))
            with open(os.path.join(d, ".git", "HEAD"), "w") as f:
                f.write("ref: refs/heads/main\n")
            with open(os.path.join(d, ".git", "refs", "heads", "main"), "w") as f:
                f.write("b" * 40 + "\n")
            self.assertEqual(dashboard_api._git_head(d), "b" * 40)
            self.assertIsNone(dashboard_api._git_head(os.path.join(d, "nope")))
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_page_draws_a_release_card_per_machine(self):
        js = r"""
const assert=require('node:assert/strict');
const esc=s=>String(s??'').replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('"','&quot;');
const AGO=ts=>'<span data-ago="'+Math.round(ts)+'"></span>';let NODES=null;const $=()=>null,setHTML=()=>{},liveTick=()=>{};
/*REL*/
const d={ts:1000,home:[{name:'raider',is_self:true,online:true,release:{role:'publisher',installed:'1.0.0',commit:'58118a5fece30b4acbe3ccfb680b4395dfb4e086',started_at:900}},
  {name:'vulcan-g0',online:true,release:{role:'node',channel:'home-vulcan',installed:null,latest:'1.0.0-20261214230904',latest_commit:'58118a5fece3'}},
  {name:'vulcan-g1',online:true,release:{role:'node',channel:'home-vulcan',installed:null,latest:'1.0.0-20261214230904',latest_commit:'58118a5fece3'}},
  {name:'sonic',online:true,release:{role:'node',channel:'home-sonic',installed:'1.0.0-20261214230903',commit:'58118a5fece3',latest:'1.0.0-20261214230903',latest_commit:'58118a5fece3',last_check:{ts:950,result:'up_to_date'}}}],
 sites:[{name:'medianet-vm',online:true,pcs:[{agent:'node-1'},{agent:'node-1'}],release:{role:'site',channel:'site-controller',installed:'1.0.0-20261211212349',latest:'1.0.0-20261214230905',
   last_check:{ts:800,result:'updated'},last_update:{ts:850,result:'rolled_back',from:'1.0.0-20261214213435',to:'1.0.0-20261211212349',reason:'manual'}}}]};
const ms=releaseMachines(d);
assert.deepEqual(ms.map(m=>[m.name,m.kind,m.members.length]),[['raider','hub',1],['vulcan','home',2],['sonic','home',1],['medianet-vm','site',0]]);
assert.deepEqual(ms.map(m=>releaseState(m).txt),['Running','Not reported','Up to date','Rolled back']);
const html=ms.map(m=>releaseCardHTML(m,d.ts));
assert(html[0].includes('58118a5')&&html[0].includes('started'),html[0]);
assert(html[1].includes('no update check since the hub started')&&html[1].includes('vulcan-g0 · vulcan-g1'),html[1]);
assert(html[2].includes('checked ')&&html[2].includes('up to date')&&html[2].includes('58118a5'),html[2]);
assert(html[3].includes('rolled back from')&&html[3].includes('(manual)')&&html[3].includes('2 PCs · agent node-1'),html[3]);
assert.equal(relParse('1.0.0-20261214230904').built.toISOString(),'2026-12-14T23:09:04.000Z');
console.log('releases ok');
"""
        self.assertIn("releases ok", run_node(self, js.replace("/*REL*/", block("/* FLEET-RELEASES-BEGIN", "/* FLEET-RELEASES-END */"))))


if __name__ == "__main__":
    unittest.main()
