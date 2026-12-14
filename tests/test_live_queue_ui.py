"""Top Live queue: every waiting request plus diagnostic batch rows as 3D boxes; idle cards collapse.

Runs the FLEET-QUEUE block of the page script in Node with tiny DOM stubs (no browser needed)."""
import os
import shutil
import subprocess
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from dashboard_page import DASHBOARD_HTML  # noqa: E402

NODE = r"""
const assert=require('node:assert/strict');
const esc=s=>String(s??'').replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;').replaceAll('"','&quot;');
const modelHue=()=>120,dur=s=>Math.round(s)+'s',hhmm=()=>'12:00:00',shortGpuName=n=>String(n||'GPU'),fmtMs=ms=>ms+' ms';
const modelBadge=n=>'<span class="model-badge">'+esc(n)+'</span>';
const workerState=h=>({key:'available',cls:'p-ok',txt:'UP'});
const setText=()=>{},setHTML=()=>{},matchMedia=()=>({matches:false}),addEventListener=()=>{},innerWidth=1440,innerHeight=900;
const document={createElement:()=>({setAttribute(){},hidden:true}),body:{append(){}},querySelectorAll:()=>[]};
const $=()=>null,toggleDrawer=()=>{},renderDrawerEvents=()=>{};
/*LIVE*/
/*QUEUE*/
const live={queue:{entries:[
  {model:'glm-4.7-flash',client:'hermes-root',priority:'normal',wait_s:5,queued_at:990.5,targets:['Sonic'],any_capable:false,request_id:'r1',position:1},
  {model:'<img src=x onerror=1>',client:null,wait_s:null,queued_at:991,targets:[],any_capable:true,position:2}]},
  routes:[{request_id:'r9',model:'qwen3:8b',device_name:'Raider',gpu_index:0,outcome:'rerouted',from_device_name:'Sonic',state:'started',ts:995,latency_ms:null}],
  decisions:[{id:1,ts:990,outcome:'routed',model:'glm-4.7-flash',host:'Raider',client:'hermes-root',why:'other host'},
             {id:2,ts:991,outcome:'routed',model:'glm-4.7-flash',host:'Sonic',client:'hermes-root',why:'loaded there'}],
  hosts:[{name:'Raider',inflight:[{request_id:'r9',model:'qwen3:8b',gpu_index:0,rerouted_from:'Sonic'}]}],pcs:[]};
FL.live=live;
FQ.diag=[{id:'b1:0',device_label:'medianet3',gpu_index:0,model:'qwen3:4b',status:'queued',enqueued_at:980,wait_reason:'PC busy'},
         {id:'b1:1',device_label:'medianet4',model:'gemma3:1b',status:'running',started_at:985}];
let items=fqItems(live,1000);
assert.deepEqual(items.map(i=>i.key),['990.5|hermes-root','991|','diag:b1:0','diag:b1:1']);   // inference first, then diagnostic rows
assert.equal(items[0].since,995);assert.equal(items[1].since,null);assert.equal(items[2].since,980);assert.equal(items[3].since,985);
// visual reorder only: the stored order wins, unknown keys are pruned, new ones keep arrival order
FQ.order=['diag:b1:1','gone','991|'];items=fqItems(live,1000);
assert.deepEqual(items.map(i=>i.key),['diag:b1:1','991|','990.5|hermes-root','diag:b1:0']);assert.deepEqual(FQ.order,['diag:b1:1','991|']);
FQ.order=[];items=fqItems(live,1000);FQ.items=items;
const a=fqBoxHTML(items[0]),b=fqBoxHTML(items[1]),c=fqBoxHTML(items[2]),d=fqBoxHTML(items[3]);
for(const h of [a,b,c,d])assert(h.includes('fl-ff')&&h.includes('fl-ft')&&h.includes('fl-fs')&&h.includes('fl-box fq-box')&&h.includes('fq-grip'));
assert(a.includes('glm-4.7-flash')&&a.includes('hermes-root')&&a.includes('data-el="995.0"')&&a.includes('waits for Sonic')&&a.includes('#1 · normal'));
assert(!b.includes('<img')&&b.includes('&lt;img')&&b.includes('client not collected')&&b.includes('wait not reported')&&b.includes('any capable GPU'));
assert(c.includes('fq-diag')&&c.includes('PC busy')&&c.includes('diag'));assert(d.includes('fq-run')&&d.includes('running on medianet4'));
for(const h of [a,b,c,d])assert(!/NaN|undefined|>null</.test(h),h);
// drawer: request routing context; the decision must match the target host, not just the model
const dr=fqDrawerHTML(items[0]);
assert(dr.includes('Sonic (assigned, not started)')&&dr.includes('loaded there')&&!dr.includes('other host')&&dr.includes('no route event yet')&&dr.includes('no fallback recorded'));
const run=fqDrawerHTML(null,'r9');
assert(run.includes('Raider')&&run.includes('GPU 0')&&run.includes('rerouted from Sonic')&&run.includes('Rerouted'));
const dg=fqDrawerHTML(items[2]);assert(dg.includes('Diagnostic batch row')&&dg.includes('medianet3')&&dg.includes('PC busy'));
// idle cards collapse; a waiting request for that host keeps it expanded
const card=(name,used,q)=>({key:name,name,host:{name,inflight:used,slots:2,queue:{depth:q}},live:null});
assert.equal(fqIdleHost(card('V',0,0),[]),true);assert.equal(fqIdleHost(card('V',1,0),[]),false);
assert.equal(fqIdleHost(card('Sonic',0,0),live.queue.entries),false);assert.equal(fqIdleHost(card('V',null,0),[]),false);
assert(fqMarkIdle('<article class="fl-card ws-x">',true).startsWith('<article class="fl-card fl-idle '));
assert.equal(fqMarkIdle('<article class="fl-card ws-x">',false),'<article class="fl-card ws-x">');
assert.equal(fqIdlePc({inflight_count:0,inflight:[]}),true);assert.equal(fqIdlePc({inflight_count:null}),false);
console.log('queue ok');
"""


class LiveQueueUI(unittest.TestCase):
    def test_queue_block_renders(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("Node.js is not installed")
        script = DASHBOARD_HTML.split("<script>")[-1].split("</script>")[0]
        live = script[script.index("const FL_OUT="):script.index("function flDrawStatic(")]
        queue = script[script.index("/* FLEET-QUEUE-BEGIN"):script.index("/* FLEET-QUEUE-END */")]
        out = subprocess.run([node, "-e", NODE.replace("/*LIVE*/", live).replace("/*QUEUE*/", queue)],
                             capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr + out.stdout)
        self.assertIn("queue ok", out.stdout)

    def test_page_merges_diagnostic_queue_and_respects_reduced_motion(self):
        self.assertNotIn("Diagnostic batch queue", DASHBOARD_HTML)
        self.assertNotIn('id="work-lanes"', DASHBOARD_HTML)
        css = DASHBOARD_HTML[DASHBOARD_HTML.index('id="fleet-queue-css"'):]
        css = css[:css.index("</style>")]
        self.assertIn("prefers-reduced-motion", css)
        self.assertNotRegex(css, r"overflow(-x|-y)?\s*:\s*(auto|scroll)")
        self.assertIn("fqRenderLane(live,epoch)", DASHBOARD_HTML)


if __name__ == "__main__":
    unittest.main()
