"""Per-model GPU board art: nvidia-smi names map to a board profile (length, fans, slot thickness, connectors, fins, VRAM chips),
so a 3060, a 3070, a 3090 and a 4090 look different side by side. No vendor marks, one spinning rotor per fan."""
import re
import shutil
import subprocess

import pytest

from dashboard_page import DASHBOARD_HTML
from tests.test_fleet_live_pcs import _bricks, _script
from tests.test_gpu_load_colour import _helpers

NODE = r"""
const assert=require('node:assert/strict');
const esc=s=>String(s??'').replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;').replaceAll('"','&quot;');
const modelHue=()=>120,dur=s=>Math.round(s)+'s',hhmm=()=>'12:00:00',shortGpuName=n=>String(n||'GPU').replace(/NVIDIA |GeForce /g,'');
const workerState=h=>h.inflight>0?{key:'busy',cls:'p-info',txt:'Serving'}:{key:'available',cls:'p-ok',txt:'Ready'};
const matchMedia=()=>({matches:false,addEventListener(){}}),setText=()=>{};
/*HELPERS*/
const epoch=1000;
const P=n=>flGpuProfile(n);
// ---- name -> profile (nvidia-smi spellings, Ti / SUPER suffixes, unknown)
const k=n=>P(n).key;
assert.equal(k('NVIDIA GeForce RTX 3070'),'3070');assert.equal(k('RTX 3060'),'3060');assert.equal(k('NVIDIA GeForce RTX 3060 Ti'),'3060ti');
assert.equal(k('NVIDIA GeForce RTX 3090'),'3090');assert.equal(k('NVIDIA GeForce RTX 3090 Ti'),'3090ti');assert.equal(k('GeForce RTX 3090Ti'),'3090ti');
assert.equal(k('NVIDIA GeForce RTX 4090'),'4090');assert.equal(k('NVIDIA GeForce RTX 4080 SUPER'),'4080s');assert.equal(P('RTX 4080 SUPER').L,P('RTX 4080').L);
assert.equal(k('RTX 4070 Ti SUPER'),'4070tis');assert.equal(P('RTX 4070 Ti SUPER').L,P('RTX 4070 Ti').L);
assert.equal(k('NVIDIA GeForce GTX 1660 SUPER'),'1660s');assert.equal(k('GTX 1660 Ti'),'1660ti');assert.equal(k('GTX 1660'),'1660');assert.equal(k('GTX 1650'),'1650');
assert.equal(k('GTX 3070'),'3070','a GTX-spelled 30-series name still gets its board');
for(const n of ['','Tesla T4','NVIDIA RTX A4000','Quadro P2200','Radeon RX 7900','RTX 5090',null,undefined,12])assert.deepEqual([k(n),P(n).known],['generic',false],String(n));
assert(P('RTX 3070').known&&P('RTX 3090 Ti').known);
// ---- the requested families: counts, connectors, accents
const f=n=>{const p=P(n);return [p.fans,p.slot>=3?3:p.slot>=2.5?2.5:2,p.pins.length,p.rtx]};
for(const n of ['RTX 3060','RTX 3060 Ti','RTX 3070'])assert.deepEqual(f(n),[2,2,1,1],n);                    // short, 2 fans, dual slot, 1 connector
for(const n of ['RTX 3080','RTX 3090']){assert.equal(P(n).fans,3,n);assert(P(n).slot>=2.7,n);assert(P(n).L>=300,n)}     // long, 3 fans, thicker
for(const n of ['RTX 3090 Ti','RTX 4080','RTX 4090']){const p=P(n);assert.equal(p.fans,3,n);assert(p.slot>=3,n);assert.deepEqual(p.pins,[12],n);assert(p.fins>=14,n);assert(p.L>=315,n)}
for(const n of ['GTX 1660','GTX 1660 SUPER','GTX 1650']){const p=P(n);assert(p.fans>=1&&p.fans<=2,n);assert.equal(p.rtx,0,n);assert(p.L<=230,n)}
assert.equal(P('GTX 1660 SUPER').fans,2);assert.equal(P('GTX 1660').fans,1);
// ---- proportions are visibly different side by side (length at least 4% apart between neighbours, different fan/fin/slot data)
const order=['GTX 1660 SUPER','RTX 3060','RTX 3070','RTX 3080','RTX 3090','RTX 3090 Ti','RTX 4090'];
for(let i=1;i<order.length;i++)assert(P(order[i]).L>=P(order[i-1]).L,order[i]);
assert(P('RTX 3090').L>=1.25*P('RTX 3070').L&&P('RTX 3090').H>=1.2*P('RTX 3070').H,'3090 is much bigger than 3070');
assert(P('RTX 3090 Ti').L>P('RTX 3090').L&&P('RTX 3090 Ti').slot>P('RTX 3070').slot);
const sig=n=>{const p=P(n);return [p.L,p.H,p.fans,p.slot,p.fins,p.pins.join('+')].join('/')};
assert.equal(new Set(['RTX 3060','RTX 3070','RTX 3090','RTX 3090 Ti','RTX 4090','GTX 1660 SUPER','Mystery GPU'].map(sig)).size,7,'every sampled board is distinct');
// ---- VRAM chips follow the real memory size
for(const [gb,n] of [[null,8],[2,4],[6,6],[8,8],[12,12],[16,16],[24,24],[48,24]])assert.equal(flChipCount(gb),n,String(gb));
// ---- rendered cards: one fan per board fan, every rotor carries the load speed, boards differ in markup, no brand text
const gpu=(name,tot,used,util)=>({index:0,name,memory_total_mb:tot,memory_used_mb:used,utilization_pct:util,temperature_c:60});
const card=g=>flCardHTML({key:'x',name:'x',host:{name:'x',inflight:1,slots:2,gpus:[g],loaded:[],perf:{}},live:null},epoch);
const rotors=h=>(h.match(/class="fl-rotor"/g)||[]).length,rates=h=>[...new Set((h.match(/data-rate="([^"]*)"/g)||[]))];
let h3060=card(gpu('NVIDIA GeForce RTX 3060',12288,4000,40)),h3070=card(gpu('NVIDIA GeForce RTX 3070',8192,4000,40)),h3090=card(gpu('NVIDIA GeForce RTX 3090',24576,4000,40)),
    hti=card(gpu('NVIDIA GeForce RTX 3090 Ti',24576,4000,40)),h4090=card(gpu('NVIDIA GeForce RTX 4090',24576,4000,40)),h16=card(gpu('NVIDIA GeForce GTX 1660 SUPER',6144,4000,40)),hu=card(gpu('Mystery GPU 9000',8192,4000,40));
assert.deepEqual([h3060,h3070,h3090,hti,h4090,h16,hu].map(rotors),[2,2,3,3,3,2,2]);
for(const h of [h3060,h3090,h4090,hu])assert.equal(rates(h).length,1,'all fans of one board turn at the same load speed');
assert(h3070.includes('data-board="3070"')&&hti.includes('data-board="3090ti"')&&hu.includes('data-board="generic"')&&hu.includes('generic board'),'board key on the markup');
assert(h3090.includes('style="--L:315;')&&h3060.includes('style="--L:235;'),'drawn at its own length');
assert.equal((h3060.match(/<g class="fl-vchips">(.*?)<\/g>/)[1].match(/<rect/g)||[]).length,12);
assert.equal((h3070.match(/<g class="fl-vchips">(.*?)<\/g>/)[1].match(/<rect/g)||[]).length,8);
assert.equal((h3090.match(/<g class="fl-vchips">(.*?)<\/g>/)[1].match(/<rect/g)||[]).length,24);
assert(!/nvidia|geforce|rtx<|logo/i.test(h3090.replace(/title="[^"]*"|aria-label="[^"]*"|>GPU 0 · [^<]*</g,'').replace(/<b>[^<]*<\/b>/g,'')),'no brand marks drawn');
assert(!/NaN|undefined|null/.test(h3090+hu+h16));
// stopped fans (no spin) still draw every board; the 12-pin board has one wide connector, the 3090 two 8-pin
assert(hti.includes('width="22" height="7"')&&(h3090.match(/width="13" height="7"/g)||[]).length===2&&(h3070.match(/width="13" height="7"/g)||[]).length===1);
console.log('boards ok');
"""


def test_name_to_profile_mapping_chips_fans_and_markup():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is not installed")
    code = NODE.replace("/*HELPERS*/", _bricks() + _helpers(_script()))
    out = subprocess.run([node, "-e", code], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr[-3500:] + out.stdout[-500:]
    assert "boards ok" in out.stdout


def test_reduced_motion_still_stops_every_fan_and_sizes_scale_with_board_length():
    style = DASHBOARD_HTML[:DASHBOARD_HTML.index("<body")]
    rm = [r for r in re.findall(r"@media\(prefers-reduced-motion:reduce\)\{(.*?)\}\s*$", style, re.M) if ".fl-rotor" in r][0]
    assert ".fl-rotor{animation:none!important}" in rm and ".fl-ring{display:block}" in rm
    assert "width:calc(var(--L)*var(--k)*1px)" in style and "aspect-ratio:var(--L)/var(--T)" in style   # real proportions, not one fixed box
    assert re.search(r"\.fl-fan\{[^}]*aspect-ratio:1", style)
