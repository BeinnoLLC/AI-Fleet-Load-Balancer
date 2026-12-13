import asyncio
import json
import re
import shutil
import sqlite3
import subprocess
import time

import httpx
import pytest

import fleet_live_view
from dashboard_api import route_event
from dashboard_page import DASHBOARD_HTML
from event_log import EventLog

NAMES = {"http://10.1.2.3:11434": "Sonic", "http://10.1.2.4:11444": "Vulcan g0"}
name_of = lambda url: NAMES.get(url.rstrip("/"), "host")


class Fut:
    def __init__(self, done=False):
        self._d = done

    def done(self):
        return self._d


class Waiter:
    def __init__(self, url, client, enq, priority=1, done=False):
        self.url, self.client, self.enq, self.priority, self.fut = url, client, enq, priority, Fut(done)


class Queue:
    def __init__(self, waiters):
        self._waiters = waiters

    def snapshot(self):
        return {"limits": {"max_total": 64}, "counters": {"admitted_direct": 3}, "wait_s_last_500": {"p50": 1.0}}


class Hosts:
    def load(self):
        return [{"url": "http://10.1.2.3:11434", "name": "Sonic", "device_id": "server:Sonic"},
                {"url": "http://10.1.2.4:11444", "name": "Vulcan g0"}]


class Gpu:
    hosts = Hosts()

    def __init__(self, inflight):
        self.inflight = inflight


def _view(sonic_inflight=1):
    return {"hosts": [
        {"name": "Sonic", "url": "http://10.1.2.3:11434", "state": "up", "inflight": sonic_inflight, "slots": 2, "queued": 1, "route": True},
        {"name": "Vulcan g0", "url": "http://10.1.2.4:11444", "state": "up", "inflight": 0, "slots": 2, "queued": 0, "route": True},
        {"name": "pc-1", "url": "http://x.tunnel.fleet:1", "state": "up", "inflight": 0, "slots": 1, "queued": 0, "route": True}]}


def test_snapshot_shape_queue_inflight_and_decisions(tmp_path):
    log = EventLog(str(tmp_path / "e.db"))
    now = time.time()
    route_event(log, "req-q", "glm-4.7-flash", "queued", queued_at=now - 6)
    route_event(log, "req-run", "qwen3:8b", "queued", queued_at=now - 20)
    route_event(log, "req-run", "qwen3:8b", "routed", queued_at=now - 20, device="server:Sonic", gpu_index=0)
    route_event(log, "req-run", "qwen3:8b", "started", queued_at=now - 20, started_at=now - 12, device="server:Sonic", gpu_index=0)
    log.log("routing", chosen_upstream="http://10.1.2.4:11444", model="qwen3:8b", client="hermes-root",
            why="cold load: model not resident; picked http://10.1.2.4:11444")
    log.log("routing", chosen_upstream="shed", model="glm-4.7-flash", client="10.9.8.7|python-httpx",
            why="http://10.1.2.3:11434 at capacity 2 for 20s (queue wait limit)")
    mono = time.monotonic()
    gpu = Gpu({"http://10.1.2.3:11434": [mono - 12]})
    queue = Queue([Waiter("http://10.1.2.3:11434", "hermes-sp", mono - 6, priority=0)])
    data = fleet_live_view.build(log.db_path, fleet_live_view.collect(gpu, queue, _view(), name_of), name_of, limit=20)

    assert set(data) >= {"ts", "sample", "collected", "queue", "hosts", "routes", "decisions", "unattributed_inflight", "not_collected"}
    assert data["sample"] is False and data["collected"] == {"queue": True, "inflight_counts": True}
    q = data["queue"]
    assert q["source"] == "admission queue" and q["depth"] == 1
    entry = q["entries"][0]
    assert entry["model"] == "glm-4.7-flash" and entry["client"] == "hermes-sp" and entry["priority"] == "interactive"
    assert entry["targets"] == ["Sonic"] and entry["any_capable"] is False and 5 <= entry["wait_s"] <= 8
    hosts = {h["name"]: h for h in data["hosts"]}
    assert set(hosts) == {"Sonic", "Vulcan g0"}                   # tunnel PC hosts are not GPU cards
    sonic = hosts["Sonic"]
    assert sonic["inflight_count"] == 1 and sonic["slots"] == 2 and len(sonic["booked_at"]) == 1
    assert sonic["inflight"][0]["model"] == "qwen3:8b" and sonic["inflight"][0]["tokens_per_s"] is None
    assert 10 <= sonic["inflight"][0]["elapsed_s"] <= 15 and sonic["inflight_unmatched"] == 0
    assert hosts["Vulcan g0"]["inflight"] == [] and hosts["Vulcan g0"]["device_id"] == "server:Vulcan g0"
    outcomes = {d["outcome"] for d in data["decisions"]}
    assert {"cold_load", "shed"} <= outcomes
    shed = next(d for d in data["decisions"] if d["outcome"] == "shed")
    assert "Sonic" in shed["why"] and "10.1.2.3" not in shed["why"]
    assert shed["client"] == "10.9.8.x|python-httpx"
    log.close()


def test_unconfirmed_inflight_is_counted_but_not_invented(tmp_path):
    log = EventLog(str(tmp_path / "e.db"))
    mono = time.monotonic()
    gpu = Gpu({"http://10.1.2.3:11434": [mono - 3, mono - 2]})
    data = fleet_live_view.build(log.db_path, fleet_live_view.collect(gpu, Queue([]), _view(sonic_inflight=2), name_of), name_of)
    sonic = next(h for h in data["hosts"] if h["name"] == "Sonic")
    assert sonic["inflight_count"] == 2 and sonic["inflight"] == [] and sonic["inflight_unmatched"] == 2
    assert len(sonic["booked_at"]) == 2
    log.close()


def test_queue_match_refuses_ambiguous_timing(tmp_path):
    log = EventLog(str(tmp_path / "e.db"))
    now = time.time()
    route_event(log, "a", "m-a", "queued", queued_at=now - 5.00)
    route_event(log, "b", "m-b", "queued", queued_at=now - 5.05)
    mono = time.monotonic()
    queue = Queue([Waiter("http://10.1.2.3:11434", "c1", mono - 5.0), Waiter("http://10.1.2.3:11434", "c2", mono - 5.05)])
    data = fleet_live_view.build(log.db_path, fleet_live_view.collect(Gpu({}), queue, _view(0), name_of), name_of)
    assert [e["model"] for e in data["queue"]["entries"]] == [None, None]
    assert {e["model_source"] for e in data["queue"]["entries"]} == {"not collected"}
    assert {e["client"] for e in data["queue"]["entries"]} == {"c1", "c2"}
    log.close()


def test_any_capable_and_finished_waiters(tmp_path):
    log = EventLog(str(tmp_path / "e.db"))
    mono = time.monotonic()
    queue = Queue([Waiter("", "x", mono - 1), Waiter("http://10.1.2.3:11434", "gone", mono - 2, done=True)])
    data = fleet_live_view.build(log.db_path, fleet_live_view.collect(Gpu({}), queue, _view(0), name_of), name_of)
    assert len(data["queue"]["entries"]) == 1 and data["queue"]["entries"][0]["any_capable"] is True
    log.close()


def test_without_live_objects_values_are_not_collected(tmp_path):
    log = EventLog(str(tmp_path / "e.db"))
    route_event(log, "r1", "m", "queued", queued_at=time.time() - 2)
    data = fleet_live_view.build(log.db_path, fleet_live_view.collect(None, None, {"hosts": []}, name_of), name_of)
    assert data["collected"] == {"queue": False, "inflight_counts": False}
    assert data["queue"]["source"] == "route events" and data["queue"]["entries"][0]["client"] is None
    assert data["hosts"] == []
    log.close()


def test_rerouted_and_shed_outcomes_from_route_events(tmp_path):
    log = EventLog(str(tmp_path / "e.db"))
    now = time.time()
    route_event(log, "rr", "m", "routed", queued_at=now - 3, device="server:Vulcan g0", fallback_from="server:Sonic")
    route_event(log, "sh", "glm", "error", queued_at=now - 21)
    log.log("routing", chosen_upstream="shed", model="glm", why="all capable GPUs full for 20s")
    mono = time.monotonic()
    data = fleet_live_view.build(log.db_path, fleet_live_view.collect(Gpu({}), Queue([]), _view(0), name_of), name_of)
    by = {r["request_id"]: r for r in data["routes"]}
    assert by["rr"]["outcome"] == "rerouted" and by["rr"]["from_device_name"] == "Sonic"
    assert by["sh"]["outcome"] == "shed" and "full" in by["sh"]["why"]
    log.close()


def test_payload_never_contains_prompts_replies_tokens_or_addresses(tmp_path):
    log = EventLog(str(tmp_path / "e.db"))
    secret = "sk-live-ABCDEF1234567890abcdef"
    long_token = "A1b2C3d4" * 6
    log.log("request", path="/api/chat", model="m", chosen_upstream="http://10.1.2.3:11434", client="Bearer " + secret,
            status=200, prompt="TOP-SECRET-PROMPT", reply="TOP-SECRET-REPLY", why="ok")
    log.log("routing", chosen_upstream="http://10.1.2.3:11434", model="m", client="10.20.30.40|curl",
            why=f"retry via http://user:pw@10.1.2.3:11434/api token={secret} header Bearer {long_token} password: hunter2")
    log.log("error", path="/api/chat", model="m", client="hermes", why="boom " + long_token, prompt="TOP-SECRET-PROMPT")
    data = fleet_live_view.build(log.db_path, fleet_live_view.collect(Gpu({}), Queue([]), _view(0), name_of), name_of)
    blob = json.dumps(data)
    for bad in ("TOP-SECRET-PROMPT", "TOP-SECRET-REPLY", secret, long_token, "hunter2", "user:pw", "10.1.2.3", "10.20.30.40"):
        assert bad not in blob
    assert "10.20.30.x|curl" in blob and "[redacted]" in blob
    log.close()


def test_scrub_limits_length_and_handles_none():
    assert fleet_live_view.scrub(None) is None and fleet_live_view.scrub_client("") is None
    assert len(fleet_live_view.scrub("x " * 500)) == 300


def test_fleet_live_endpoint_shape_and_read_only(tmp_path, monkeypatch):
    monkeypatch.setenv("FLEET_STAGING", "1")
    monkeypatch.setenv("FLEET_STAGING_EVENT_DB", str(tmp_path / "staging.db"))
    import ollama_front
    app = ollama_front._build_app()

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://fixture") as c:
            ok = await c.get("/fleet/live", params={"limit": 5})
            bad_method = await c.post("/fleet/live", json={})
            return ok, bad_method
    ok, bad = asyncio.run(run())
    assert ok.status_code == 200
    body = ok.json()
    assert set(body) >= {"ts", "sample", "collected", "queue", "hosts", "routes", "decisions", "not_collected"}
    assert body["sample"] is False and body["collected"]["queue"] is False   # staging has no admission queue
    assert body["queue"]["source"] == "route events" and body["hosts"] == []
    assert bad.status_code in (403, 405)


def test_page_serves_new_live_view_and_keeps_classic_list():
    for needle in ('id="fleet-live"', 'id="fl-qlane"', 'id="fl-grid"', 'id="fl-ticker"', 'id="fl-svg"', 'id="fl-unrep"',
                   'id="live-routing"', 'id="lb-queue"', 'id="lb-unreported"'):
        assert needle in DASHBOARD_HTML
    css = DASHBOARD_HTML[DASHBOARD_HTML.index('id="fleet-live-css"'):]
    css = css[:css.index("</style>")]
    assert "prefers-reduced-motion" in css and "max-width:760px" in css
    for face in ("fl-ff", "fl-ft", "fl-fs"):                     # front, top, side faces of the 3D box
        assert "." + face + "{" in css
    assert "preserve-3d" in css and "perspective:" in css and "rotateX(90deg)" in css and "rotateY(90deg)" in css
    block = DASHBOARD_HTML[DASHBOARD_HTML.index("FLEET-LIVE-BEGIN"):DASHBOARD_HTML.index("FLEET-LIVE-END")]
    assert not re.search(r"https?://", css + block)            # no CDNs or external assets
    assert "/fleet/live" in block and "FL_TICKER_MAX=30" in block
    assert "Unassigned device" not in DASHBOARD_HTML


def test_live_tab_has_no_inner_scroll_containers_in_its_css():
    css = DASHBOARD_HTML[DASHBOARD_HTML.index('id="fleet-live-css"'):]
    css = css[:css.index("</style>")]
    # the only max-height / overflow:auto|scroll left in the block are the overrides that switch them off
    for rule in re.findall(r"([^{}]+)\{([^{}]*)\}", css):
        selector, body = rule
        if re.search(r"overflow(-x|-y)?\s*:\s*(auto|scroll)", body) or re.search(r"max-height\s*:\s*(?!none)", body):
            raise AssertionError("inner scroll container: " + selector.strip())
    override = re.search(r"(#tab-live \.rt-viewport[^{]*)\{([^}]*)\}", css)
    assert override and "overflow:visible!important" in override.group(2) and "max-height:none!important" in override.group(2)
    for cls in ("rt-viewport", "work-lanes", "rt-queue-list", "lb-requests", "lb-workers", "fl-qlane", "fl-ticker ol"):
        assert cls in override.group(1)
    assert ".fl-qlane{display:flex;flex-wrap:wrap" in css


def _fresh_events(tmp_path):
    return EventLog(str(tmp_path / "e.db"))


def test_started_request_without_device_is_not_a_device_card_and_never_runs_forever(tmp_path):
    """Production case: b50e642e38c24697ac2b6b650c94fc00 logged queued/routed/started with device null, never finished."""
    log = _fresh_events(tmp_path)
    rid = "b50e642e38c24697ac2b6b650c94fc00"
    now = time.time()
    for state, off in (("queued", 40), ("routed", 39), ("started", 38)):
        route_event(log, rid, "qwen3:0.6b", state, device=None, queued_at=now - 40,
                    started_at=now - 38 if state == "started" else None)
    mono = time.monotonic()
    collected = fleet_live_view.collect(Gpu({}), Queue([]), _view(0), name_of)
    data = fleet_live_view.build(log.db_path, collected, name_of)
    assert all(h["inflight"] == [] for h in data["hosts"])                       # no host claims it
    assert not any(h["name"] in ("Unassigned device", None) for h in data["hosts"])
    un = data["unattributed_inflight"]
    assert [u["request_id"] for u in un] == [rid] and un[0]["device_reported"] is False and un[0]["device"] is None
    assert data["not_reported"] == []

    later = fleet_live_view.build(log.db_path, collected, name_of, now=now + fleet_live_view.ACTIVE_MAX_AGE_S + 5)
    assert later["unattributed_inflight"] == [] and all(h["inflight"] == [] for h in later["hosts"])
    nr = later["not_reported"]
    assert len(nr) == 1 and nr[0]["request_id"] == rid and nr[0]["outcome"] == "not_reported" and nr[0]["last_state"] == "started"
    assert nr[0]["age_s"] >= fleet_live_view.ACTIVE_MAX_AGE_S
    assert rid not in {r["request_id"] for r in later["routes"]}               # expired work is not shown as a route
    log.close()


def test_null_device_never_attaches_to_a_host_with_no_device_id(tmp_path):
    log = _fresh_events(tmp_path)
    route_event(log, "n1", "m", "started", device=None, queued_at=time.time() - 3, started_at=time.time() - 2)
    collected = {"hosts": [{"name": "Nameless", "device_id": None, "state": "up", "slots": 2, "inflight_count": 1,
                            "queue_depth": 0, "route": True, "booked_at": []}], "waiters": None}
    data = fleet_live_view.build(log.db_path, collected, name_of)
    assert data["hosts"][0]["inflight"] == [] and data["hosts"][0]["inflight_unmatched"] == 1
    assert [u["request_id"] for u in data["unattributed_inflight"]] == ["n1"]
    log.close()


def test_explicit_front_host_device_shows_under_that_host_only(tmp_path):
    log = _fresh_events(tmp_path)
    now = time.time()
    route_event(log, "own", "qwen3:0.6b", "started", device="server:Sonic", queued_at=now - 4, started_at=now - 3)
    mono = time.monotonic()
    data = fleet_live_view.build(log.db_path, fleet_live_view.collect(Gpu({"http://10.1.2.3:11434": [mono - 3]}), Queue([]), _view(1), name_of), name_of)
    sonic = next(h for h in data["hosts"] if h["name"] == "Sonic")
    assert [c["request_id"] for c in sonic["inflight"]] == ["own"] and data["unattributed_inflight"] == []
    log.close()


def test_routing_live_expires_stuck_requests(tmp_path):
    from dashboard_api import DashboardData, ROUTE_EXPIRE_S
    log = _fresh_events(tmp_path)
    route_event(log, "stuck", "m", "started", device=None, queued_at=time.time() - 5, started_at=time.time() - 4)
    data = DashboardData(log.db_path)
    assert [e["request_id"] for e in data.routing_live()["active"]] == ["stuck"]
    conn = sqlite3.connect(log.db_path)
    conn.execute("UPDATE events SET ts = ts - ?", (ROUTE_EXPIRE_S + 60,))
    conn.commit()
    conn.close()
    result = data.routing_live()
    assert result["active"] == [] and result["queued"] == [] and [e["request_id"] for e in result["expired"]] == ["stuck"]
    log.close()


NODE_RENDER = r"""
const assert=require('node:assert/strict');
const esc=s=>String(s??'').replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;').replaceAll('"','&quot;');
const modelHue=()=>120,dur=s=>Math.round(s)+'s',hhmm=()=>'12:00:00',shortGpuName=n=>String(n||'GPU');
const workerState=h=>({key:h.inflight>=h.slots?'busy':'available',cls:'p-ok',txt:h.inflight>=h.slots?'SATURATED':'UP'});
const setText=()=>{},matchMedia=()=>({matches:false});
/*HELPERS*/
const epoch=1000;
const E=[
 {model:'glm-4.7-flash',client:'hermes-root',priority:'normal',wait_s:5,queued_at:990.5,targets:['Sonic'],any_capable:false,request_id:'r1'},
 {model:null,client:null,priority:null,wait_s:2,queued_at:991,targets:[],any_capable:true},
 {model:'<img src=x onerror=alert(1)>',client:'c',wait_s:1,queued_at:992,targets:['A','B'],any_capable:false},
 {model:'orphan',client:'c',wait_s:1,queued_at:993,targets:['Gone'],any_capable:false}];
assert.equal(flQKey(E[0]),'990.5|hermes-root');
// lane vs per-GPU stack
const sp=flSplitQueue(E,new Set(['Sonic','A']));
assert.deepEqual(sp.lane.map(e=>e.queued_at),[991,992,993]);                       // any-capable, multi-target and unknown-card waits stay in the lane
assert.deepEqual([...sp.stack.keys()],['Sonic']);
// 3D box: three faces, model, ticking wait, escaping
const big=flBoxHTML(E[0],epoch,false),nm=flBoxHTML(E[1],epoch,false),xss=flBoxHTML(E[2],epoch,true,3);
assert(big.includes('fl-ff')&&big.includes('fl-ft')&&big.includes('fl-fs')&&big.includes('glm-4.7-flash')&&big.includes('data-el="995.0"')&&big.includes('waits for Sonic')&&big.includes('hermes-root'));
assert(nm.includes('model not collected')&&nm.includes('client not collected')&&nm.includes('any capable GPU'));
assert(!xss.includes('<img')&&xss.includes('&lt;img')&&xss.includes('fl-box sm')&&xss.includes('z-index:3')&&xss.includes('any of 2 GPUs'));
assert(!flStackHTML([],epoch));
const st=flStackHTML(Array.from({length:7},(_,i)=>({...E[0],queued_at:i,client:'c'+i})),epoch);
assert(st.includes('Waiting for this GPU · 7')&&(st.match(/class="fl-box sm/g)||[]).length===5&&st.includes('+2 more waiting'));
// card: stack, chips, honesty
const card=flCardHTML({key:'Sonic',name:'Sonic',
  host:{name:'Sonic',inflight:2,slots:2,gpus:[{index:0,name:'GTX',memory_used_mb:5120,memory_total_mb:6144,utilization_pct:60,temperature_c:79}],loaded:[{name:'qwen3:8b'}],perf:{tok_s_p50:31.4},queue:{depth:3}},
  live:{slots:2,inflight_count:2,queue_depth:3,inflight_unmatched:1,inflight:[{request_id:'r1',model:'qwen3:8b',elapsed_s:7,gpu_index:0,state:'started',outcome:'cold_load',rerouted_from:'Raider'}]}},epoch,{outcome:'rerouted',model:'m'},[E[0]]);
assert(card.includes('2 / 2 slots')&&card.includes('SATURATED')&&card.includes('data-el="993.0"')&&card.includes('Waiting for this GPU · 1')&&card.includes('fl-box sm'));
assert(card.includes('tok/s not collected')&&card.includes('+1 running')&&card.includes('request details not collected'));
assert(card.includes('79°C')&&card.includes('fl-temp warn')&&card.includes('31 tok/s')&&card.includes('3 waiting here')&&card.includes('from Raider')&&card.includes('cold-load'));
assert(card.includes('Rerouted')&&card.includes('color:var(--warning)'));
const bare=flCardHTML({key:'Acasia',name:'Acasia',host:{name:'Acasia',inflight:null,slots:null,gpus:[],loaded:null,perf:{}},live:null},epoch,null,[]);
assert(bare.includes('slot capacity not collected')&&bare.includes('GPU telemetry not collected')&&bare.includes('<span>not collected</span>')&&bare.includes('tok/s not collected')&&bare.includes('queue not collected')&&bare.includes('no recent route'));
assert(!/NaN|undefined|null/.test(bare),bare);
const idle=flCardHTML({key:'V',name:'V',host:{name:'V',inflight:0,slots:2,gpus:[],loaded:[],perf:{}},live:{slots:2,inflight_count:0,queue_depth:0,inflight:[],inflight_unmatched:0}},epoch,null,[]);
assert(idle.includes('Idle')&&idle.includes('none loaded')&&idle.includes('0 / 2 slots')&&!idle.includes('fl-stack'));
// device not reported area
const un=flUnrepHTML([{request_id:'b50e642e38c24697ac2b6b650c94fc00',model:'qwen3:0.6b',device_reported:false,device:null,elapsed_s:30}],
  [{request_id:'old',model:'llama3.2:3b',last_state:'started',device_reported:false,device:null,age_s:900}],epoch);
assert(un.includes('Device not reported')&&un.includes('device not reported · started')&&un.includes('outcome not reported')&&un.includes('qwen3:0.6b')&&!un.includes('Unassigned'));
assert.equal(flUnrepHTML([],[],epoch),'');
// ticker, pcs, kpis
const row=flTickerHTML({id:1,ts:1,outcome:'shed',model:'glm',host:null,client:null,why:'all <busy>'});
assert(row.includes('fl-oc shed')&&row.includes('Shed')&&row.includes('all &lt;busy&gt;'));
assert(flTickerHTML({id:2,ts:1,outcome:'not_reported'}).includes('Outcome not reported'));
const pcs=flPcsHTML([{id:'p1',name:'pc1',states:{heartbeat_online:true,inference_ready:true},inflight:0,models_collected:false},{id:'p2',name:'pc2',states:{heartbeat_online:false},inflight:null,models_collected:false}]);
assert(pcs.includes('1 / 2 online')&&pcs.includes('models unverified')&&pcs.includes('offline'));
const g={tx:7,ly:100,anchors:new Map([['A',{cx:50,top:200,rail:184}],['B',{cx:300,top:200,rail:184}],['C',{cx:50,top:400,rail:384}]])};
assert.equal(flPathTo(g,'C'),'M7 100V384H50.0V400.0');
assert.equal(flReroutePath(g,'B','C'),'M300.0 200.0V184H7V384H50.0V400.0');
assert.equal(flPathTo(g,'Z'),null);assert.equal(flReroutePath(g,'B','Z'),null);
assert(flKpis(null,[]).includes('not collected'));
const cards=flCards({hosts:[{name:'Gone'}]},{hosts:[{name:'A'},{name:'PC',tunnel:true}]});
assert.deepEqual(cards.map(c=>c.key),['A','Gone']);
// busiest first: in flight + waiting, then slot utilisation, then recent rate; ties keep the previous order
const mk=(name,used,slots,wait)=>({key:name,name,host:{name,inflight:used,slots,queue:{depth:wait}},live:null});
const live={ts:1000,routes:[{device_name:'D',ts:990},{device_name:'D',ts:980},{device_name:'E',ts:995},{device_name:'E',ts:100}]};
let order=flSortCards([mk('A',1,4,0),mk('B',2,2,1),mk('C',2,4,1),mk('D',1,2,0),mk('E',1,2,0),mk('F',null,null,0)],live,[]);
assert.deepEqual(order.map(c=>c.key),['B','C','D','E','A','F']);                   // B 3 busy/100%, C 3/50%, D&E 1 busy/50% (D higher rate), A 1/25%, unknown last
const tie=[mk('X',1,2,0),mk('Y',1,2,0),mk('Z',1,2,0)];
const first=flSortCards(tie,null,[]).map(c=>c.key);
assert.deepEqual(flSortCards(tie.slice().reverse(),null,first).map(c=>c.key),first);   // same scores, shuffled input: unchanged order
assert.deepEqual(flSortCards(tie,null,['Z','X','Y']).map(c=>c.key),['Z','X','Y']);
const pcOrder=flSortPcs([{id:'a',name:'a',inflight:0},{id:'b',name:'b',inflight:1},{id:'c',name:'c',inflight:0},{id:'d',name:'d',inflight:null}],[]);
assert.deepEqual(pcOrder.map(p=>p.id),['b','a','c','d']);
assert.deepEqual(flSortPcs([{id:'a',name:'a',inflight:0},{id:'c',name:'c',inflight:0}].reverse(),['a','c']).map(p=>p.id),['a','c']);
console.log('render ok');
"""


def test_live_view_render_functions():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is not installed")
    script = DASHBOARD_HTML.split("<script>")[-1].split("<\/script>")[0]
    helpers = script[script.index("const FL_OUT="):script.index("function flDrawStatic(")]
    out = subprocess.run([node, "-e", NODE_RENDER.replace("/*HELPERS*/", helpers)], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0 and "render ok" in out.stdout, out.stderr + out.stdout
