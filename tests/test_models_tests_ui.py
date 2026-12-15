"""Tests and Models tabs: overview cards, selected vs answering device, PC model guard (Node, no browser)."""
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
const shortGpuName=n=>String(n||'GPU').replace(/NVIDIA |GeForce /g,'');
const fmtN=n=>String(n),fmtMs=ms=>Math.round(ms)+' ms',fmtPct=p=>p.toFixed(1)+'%',gpuLabel=n=>'<span>'+n+'</span>';
let OUT={};const setHTML=(el,h)=>{OUT[el]=h},$=s=>s;
const kpi=(k,v,s)=>'['+k+'|'+v+'|'+s+']';
function mk(n){n=String(n||'').trim().replace(/-ctx\d+k$/,'');return n.includes(':')?n:n+':latest'}
const inventoryVerified=d=>d.verified===true;
let TEST_RESULTS=new Map();const testKey=(a,b)=>JSON.stringify([a,b]);
function testPresentation(r){if(r.queued)return {state:'queued'};if(r.running)return {state:'running'};if(r.status==='skipped')return {state:'skipped'};return {state:r.ok?'ok':'error'}}
let DEV={devices:[{id:'server:a',name:'alpha',kind:'server',gpus:[{name:'RTX'}]},{id:'server:b',name:'beta',kind:'server'},
  {id:'pc3',name:'medianet3',kind:'pc',verified:true,model_inventory_source:'own_ollama',models:[{name:'qwen3:4b',storage:'nas'}]},
  {id:'pc4',name:'medianet4',kind:'pc',verified:false,models:[{name:'qwen3:4b'}]}]};
/*HELPERS*/
const d=DEV.devices[0],m={name:'m1'};
const ok=testWhereHTML(d,m,{ok:true,selected:{device:'server:a'},actual:{device:'server:a',gpu:0,confirmation:'registered-endpoint',model:'m1'}});
// the Device column already names the device: no "Ran on ...", confirmation method or "GPU not confirmed" sentence
assert.equal(ok,'');
const bad=testWhereHTML(d,m,{ok:false,selected:{device:'server:a'},actual:{device:'server:b',model:'m2'},error:{code:'timeout',message:'<late>'}});
assert(bad.includes('answered by <b class="warn">beta')&&bad.includes('answered as m2')&&bad.includes('timeout: &lt;late&gt;'),bad);
assert(!bad.includes('Ran on')&&!bad.includes('GPU not confirmed')&&!bad.includes('selected'),bad);
const none=testWhereHTML(d,m,{ok:false,actual:{device:null},error:'boom'});assert(none.includes('boom')&&!none.includes('not confirmed'),none);
assert.equal(testWhereHTML(d,m,{running:true}),'');assert.equal(testWhereHTML(d,m,null),'');
TEST_RESULTS.set(testKey('server:a','m1'),{ok:true,elapsed_ms:100});TEST_RESULTS.set(testKey('server:a','m2'),{ok:true,elapsed_ms:300});
TEST_RESULTS.set(testKey('server:b','m1'),{ok:false});TEST_RESULTS.set(testKey('server:b','m2'),{running:true});
renderTestKpis([{d,m:{name:'m1'}},{d,m:{name:'m2'}},{d:DEV.devices[1],m:{name:'m1'}},{d:DEV.devices[1],m:{name:'m2'}},{d:DEV.devices[1],m:{name:'m3'}}]);
const t=OUT['#t-kpis'];assert(t.includes('[Inventory pairs|5|')&&t.includes('[Passed|2|50% of 4 tested]')&&t.includes('[Failed|1|')&&t.includes('[Running / queued|1<small> / 0</small>')&&t.includes('[Average latency|200 ms|mean of 2 passed tests]'),t);
// PC guard: only that PC's own verified inventory counts
assert.equal(pcHasModel(modelPc('medianet3'),'qwen3:4b'),true);assert.equal(pcHasModel(modelPc('medianet3'),'gemma3:1b'),false);
assert.equal(pcHasModel(modelPc('medianet4'),'qwen3:4b'),false);assert.equal(modelPc('alpha'),null);
assert(modelProvenance({worker:'medianet3',model:'qwen3:4b'}).includes('NAS cache')&&modelProvenance({worker:'medianet3',model:'qwen3:4b'}).includes('own ollama'));
assert.equal(modelProvenance({worker:'alpha',model:'m1'}),'');
renderModelKpis([{samples:10,sr:99,toks:50},{samples:10,sr:70,toks:30},{samples:30,sr:90,toks:null},{samples:2,sr:10,toks:100}]);
const k=OUT['#m-kpis'];assert(k.includes('[Healthy pairs|1<small> / 3</small>')&&k.includes('[Below threshold|1|')&&k.includes('[Average success|87.8%|weighted by 50 samples]')&&k.includes('[Median generation speed|50<small> tok/s</small>|median of 3 pair medians]'),k);
renderModelKpis([]);assert(OUT['#m-kpis'].includes('no pair with ≥ 5 samples')&&OUT['#m-kpis'].includes('no speed measured'));
console.log('ui ok');
"""


class ModelsTestsUI(unittest.TestCase):
    def test_helpers(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("Node.js is not installed")
        script = DASHBOARD_HTML.split("<script>")[-1].split("</script>")[0]
        parts = [script[script.index("function testWhereHTML("):script.index("function renderTests(")],
                 script[script.index("function modelPc("):script.index("function renderModels(")]]
        out = subprocess.run([node, "-e", NODE.replace("/*HELPERS*/", "\n".join(parts))], capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr + out.stdout)
        self.assertIn("ui ok", out.stdout)

    def test_markup(self):
        self.assertIn('id="t-kpis"', DASHBOARD_HTML)
        self.assertIn('id="m-kpis"', DASHBOARD_HTML)
        self.assertNotIn("Controller: ${", DASHBOARD_HTML)


if __name__ == "__main__":
    unittest.main()
