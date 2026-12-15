"""Live cards: a machine yielded to its user is a disabled, shaded tile (name + neutral GPU art, reason in the tooltip); every other
card shows icons, numbers and colour, with the explanations in tooltips / aria-labels."""
import re
import shutil
import subprocess

import pytest

from dashboard_page import DASHBOARD_HTML
from tests.test_fleet_live_pcs import _bricks, _script
from tests.test_gpu_load_colour import _helpers

STYLE = DASHBOARD_HTML[:DASHBOARD_HTML.index("<body")]

NODE = r"""
const assert=require('node:assert/strict');
const esc=s=>String(s??'').replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;').replaceAll('"','&quot;');
const modelHue=()=>120,dur=s=>Math.round(s)+'s',hhmm=()=>'12:00:00',shortGpuName=n=>String(n||'GPU').replace(/NVIDIA |GeForce /g,'');
const workerState=h=>h.yielded?{key:'user',cls:'p-warn',txt:'In use by its user'}:h.offline?{key:'offline',cls:'p-dim',txt:'Offline'}:(h.inflight>0?{key:'busy',cls:'p-info',txt:'Serving'}:{key:'available',cls:'p-ok',txt:'Ready'});
const matchMedia=()=>({matches:false,addEventListener(){}}),setText=()=>{};
/*HELPERS*/
const epoch=1000;
const gpu=(n,u)=>({index:0,name:n,memory_total_mb:24576,memory_used_mb:9000,utilization_pct:u,temperature_c:62});
const host=(o,g,l)=>flCardHTML({key:o.name,name:o.name,host:Object.assign({inflight:0,slots:2,gpus:[g],loaded:[],perf:{}},o),live:l||null},epoch);
const visible=h=>h.replace(/<(svg|style)[\s\S]*?<\/\1>/g,'').replace(/<[^>]*>/g,' ').replace(/\s+/g,' ').trim();   // the text a person reads

// ---- disabled tile: GPU host yielded to its user
let h=host({name:'vulcan-g0',yielded:true},gpu('NVIDIA GeForce RTX 3090 Ti',97));
assert(h.includes('class="fl-card fl-anchor ws-user fl-disabled"')&&h.includes('aria-disabled="true"'),h);
assert(h.includes('title="In use by its user: fleet paused on this machine"')&&h.includes('aria-label="vulcan-g0 · In use by its user: fleet paused on this machine"'),h);
assert(!/pill|fl-done|fl-shelf|fl-stats|fl-slots|fl-job/.test(h),'no status pill, badge, shelf or job rows: '+h.slice(0,300));
assert(!/In use by its user/.test(visible(h)),'no status text in the body: '+visible(h));
assert(h.includes('data-ld="na"')&&h.includes('fl-gpu')&&h.includes(' off"'),'GPU art stays neutral grey');
assert(visible(h).startsWith('vulcan-g0'),'the machine name stays readable: '+visible(h));
// the controller's own reason wins
h=host({name:'sonic',yielded:true,yield_reason:'Gizmo: customer logged in'},gpu('NVIDIA GeForce RTX 3060',3));
assert(h.includes('title="In use by its user · Gizmo: customer logged in"'),h);
// cafe PC with a customer
h=flPcCardHTML({id:'medianet7',name:'medianet7',site:'medianet-vm',reported:true,online:true,state:'user_active',inference_ready:false,gpus:[gpu('NVIDIA GeForce RTX 3060',40)],models_count:3,models_status:'verified',loaded_models:[],inflight_count:0,inflight:[]},epoch,null,0);
assert(h.includes('fl-disabled')&&h.includes('title="In use by its user: fleet paused on this machine"')&&!/pill|fl-shelf/.test(h),h);
// compact (idle grid) keeps it the same small tile
FL.compact=true;h=fqMarkIdle(host({name:'x',yielded:true},gpu('NVIDIA GeForce RTX 3060',3)),true);FL.compact=false;
assert(h.includes('fl-disabled')&&h.includes('fl-idle'),h);

// ---- minimal text on the working card: icons, numbers, colour
const pc=o=>flPcCardHTML(Object.assign({id:'medianet8',name:'medianet8',site:'medianet-vm',reported:true,online:true,state:'in_use',inference_ready:true,gpus:[gpu('NVIDIA GeForce RTX 3060',70)],gpu_reported:true,
  models_count:5,models_status:'verified',loaded_models:['gemma3:1b'],slots:null,slots_rule:1,slots_rule_note:'one request at a time per PC (controller rule)',tokens_per_s:22.4,inflight_count:1,
  inflight_source:'controller busy count',inflight:[{request_id:'r8',short_id:'r8',model:'gemma3:1b',state:'started',elapsed_s:12,outcome:'routed'}],queue_depth:2,
  last_route:{outcome:'finished',model:'qwen3:4b',ts:Date.now()/1000-90},completed:{today:41,day:60,failed_today:0,failed_day:0,recent:7}},o),epoch,null,0);
h=pc({});
const t=visible(h);
for(const phrase of ['In flight','Queue','Last route','Speed','median over','not collected','controller','waiting','source','one request at a time','Serving','Ready','today','GPU 0','util '])
  assert(!t.includes(phrase),phrase+' must live in a tooltip, not the body: '+t);
assert(t.includes('⏱')&&t.includes('12s')&&/22 tok\/s/.test(t)&&t.includes('1/1')&&/RTX 3060/.test(t)&&/8\.8 ?\/24 GB/.test(t)&&t.includes('62°C')&&t.includes('70%')&&t.includes('✓ 41'),t);
assert(t.split(' ').length<=45,'short body: '+t);
// the words are still there for people who hover or use a screen reader
assert(h.includes('title="Serving"')&&h.includes('aria-label="Serving"')&&h.includes('title="one request at a time')||h.includes('one request at a time per PC (controller rule)'),h);
assert(h.includes('aria-label="Queue 2"')&&h.includes('aria-label="Last route finished"')&&h.includes('title="GPU utilization 70%"')&&h.includes('title="VRAM used / total"')&&h.includes('41 completed today'),h);
// idle tile
FL.compact=true;h=fqMarkIdle(pc({state:'online',inflight_count:0,inflight:[]}),true);FL.compact=false;
assert(!/Ready|Online|Serving/.test(visible(h)),visible(h));
console.log('minimal text ok');
"""


def test_disabled_tile_and_minimal_text_in_node():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is not installed")
    code = NODE.replace("/*HELPERS*/", _bricks() + _helpers(_script()) + "\n" + _script()[_script().index("function fqMarkIdle("):].split("\n", 1)[0])
    out = subprocess.run([node, "-e", code], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr[-3500:] + out.stdout[-500:]
    assert "minimal text ok" in out.stdout


def test_css_disabled_tile_is_shaded_not_clickable_and_name_stays_readable():
    css = re.search(r"\.fl-card\.fl-disabled\{([^}]*)\}", STYLE).group(1)
    assert "cursor:not-allowed" in css and "grayscale" in css and "repeating-linear-gradient" in css
    assert not re.search(r"\.fl-card\.fl-disabled[^{]*\{[^}]*opacity", STYLE.replace(".fl-card.fl-disabled .fl-gpus{opacity:.55}", ""))   # the whole card is never faded: the name keeps full contrast
    assert re.search(r"\.fl-card\.fl-disabled header h4\{color:var\(--foreground\)\}", STYLE)
    assert re.search(r"\.pill\.dot\{[^}]*width:14px", STYLE)
