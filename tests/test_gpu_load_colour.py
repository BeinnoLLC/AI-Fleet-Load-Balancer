"""GPU graphic: colour follows GPU utilization on one scale (idle <=10 grey-blue, <=50 green, <=80 amber, >80 red),
VRAM % is a second cue on its own bars and chips, no telemetry = neutral grey, the % is always printed next to the graphic."""
import re
import shutil
import subprocess

import pytest

from dashboard_page import DASHBOARD_HTML
from tests.test_fleet_live_pcs import _bricks, _script

STYLE = DASHBOARD_HTML[:DASHBOARD_HTML.index("<body")]

NODE = r"""
const assert=require('node:assert/strict');
const esc=s=>String(s??'').replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;').replaceAll('"','&quot;');
const modelHue=()=>120,dur=s=>Math.round(s)+'s',hhmm=()=>'12:00:00',shortGpuName=n=>String(n||'GPU').replace(/NVIDIA |GeForce /g,'');
const workerState=h=>h.yielded?{key:'user',cls:'p-warn',txt:'In use by its user'}:h.offline?{key:'offline',cls:'p-dim',txt:'Offline'}:(h.inflight>0?{key:'busy',cls:'p-info',txt:'Serving'}:{key:'available',cls:'p-ok',txt:'Ready'});
const matchMedia=()=>({matches:false,addEventListener(){}}),setText=()=>{};
/*HELPERS*/
const epoch=1000;
// ---- boundaries of the one scale: a value on the upper edge belongs to the lower band
for(const [v,l] of [[0,'idle'],[5,'idle'],[10,'idle'],[10.01,'low'],[11,'low'],[50,'low'],[50.01,'mid'],[51,'mid'],[80,'mid'],[80.01,'high'],[81,'high'],[100,'high'],[null,'na'],[undefined,'na'],[NaN,'na']])
  assert.equal(flLoadLevel(v),l,String(v)+' -> '+l);
const gpu=(util,used,tot)=>({index:0,name:'NVIDIA GeForce RTX 3090',memory_total_mb:tot,memory_used_mb:used,utilization_pct:util,temperature_c:60});
const host=(o,g)=>flCardHTML({key:'h',name:'h',host:Object.assign({inflight:1,slots:2,gpus:[g],loaded:[],perf:{}},o),live:null},epoch);
const ld=h=>(h.match(/class="fl-gpu [^"]*" data-ld="(\w+)"/)||[])[1];
const pill=h=>(h.match(/<span class="fl-lp"[^>]*>([^<]*)<\/span>/)||[])[1];
// ---- the graphic carries the level, and the % is printed next to it (colour is never the only cue)
for(const [u,l] of [[0,'idle'],[10,'idle'],[11,'low'],[50,'low'],[51,'mid'],[80,'mid'],[81,'high'],[100,'high']]){
  const h=host({},gpu(u,4096,24576));assert.equal(ld(h),l,u);assert.equal(pill(h),Math.round(u)+'%',u);
  assert(h.includes('<svg class="fl-art"')&&h.includes('class="fl-vchips"')&&!h.includes('<use'),'inline vector board and VRAM chips');
}
// ---- no telemetry: neutral grey, "—" with a "not collected" tooltip, never a made-up number
let h=host({},gpu(null,4096,24576));assert.equal(ld(h),'na');assert.equal(pill(h),'—');assert(h.includes('GPU load not collected'),h);
// a machine the fleet keeps off (yielded to its user) is neutral too, whatever the GPU says
h=host({yielded:true,inflight:0},gpu(97,20000,24576));assert.equal(ld(h),'na');assert(h.includes('fl-gpu')&&h.includes(' off"'),h);
// no GPU at all: placeholder, neutral
h=host({gpus:[]},null);h=flCardHTML({key:'b',name:'b',host:{name:'b',inflight:0,slots:1,gpus:[],loaded:[],perf:{}},live:null},epoch);
assert.equal(ld(h),'na');assert(h.includes('no GPU reported')&&!h.includes('not collected'),h);
// ---- VRAM % is a second cue on the memory bar (same scale) and lights proportional chips
h=host({},gpu(5,23000,24576));assert.equal(ld(h),'idle');assert(h.includes('class="fl-vram" data-vl="high"'),h);   // idle GPU, memory nearly full: bar red, graphic grey-blue
assert.equal((h.match(/<rect[^>]*class="on"/g)||[]).length,Math.round(23000/24576*flChipCount(24)));
h=host({},gpu(60,2048,24576));assert(h.includes('data-vl="idle"')&&(h.match(/<rect[^>]*class="on"/g)||[]).length===2);
h=host({},gpu(60,null,null));assert(h.includes('fl-vram na')&&h.includes('data-vl="na"')&&!/class="on"/.test(h));
// ---- accessibility text keeps the reason; no NaN/undefined leaks
for(const x of [0,10,50,80,100,null])assert(!/NaN|undefined|null/.test(host({},gpu(x,1000,8000))));
console.log('load colour ok');
"""


def _helpers(script):
    return script[script.index("const FL_OUT="):script.index("function flDrawStatic(")]


def test_load_to_colour_mapping_and_graphic_in_node():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is not installed")
    code = NODE.replace("/*HELPERS*/", _bricks() + _helpers(_script()))
    out = subprocess.run([node, "-e", code], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr[-3000:] + out.stdout[-500:]
    assert "load colour ok" in out.stdout


def test_css_scale_sizes_contrast_and_reduced_motion():
    for lvl in ("idle", "low", "mid", "high", "na"):
        assert re.search(r"--ld-%s:#[0-9a-fA-F]{6}" % lvl, STYLE), lvl
    for lvl in ("idle", "low", "mid", "high"):
        assert f".fl-gpu[data-ld={lvl}]{{--ld:var(--ld-{lvl})}}" in STYLE
        assert f".fl-vram[data-vl={lvl}] i{{background:var(--ld-{lvl})}}" in STYLE
    assert "@property --ld{syntax:'<color>'" in STYLE and "transition:--ld .6s" in STYLE   # colours ease between levels
    # sizes: the drawing scale --k grows idle tile < card < big Working card (board length is L units on top of that)
    k = lambda sel: float(re.search(r"(?:^|[}\n])" + re.escape(sel) + r"\{[^}]*?--k:(\.?\d+\.?\d*)", STYLE, re.M).group(1))
    assert k(".fl-card.fl-idle .fl-gfx") < k(".fl-gfx") < k(".fl-card.fl-big .fl-gfx")
    # reduced motion: no spin, ring shows the load, colour transitions off
    rm = [r for r in re.findall(r"@media\(prefers-reduced-motion:reduce\)\{(.*?)\}\s*$", STYLE, re.M) if ".fl-rotor" in r][0]
    assert ".fl-rotor{animation:none!important}" in rm and ".fl-ring{display:block}" in rm and "transition:none!important" in rm
    # the % pill text is the foreground colour (readable in light and dark); only the dot and border carry the accent
    assert re.search(r"\.fl-lp\{[^}]*color:var\(--foreground\)", STYLE)


def test_art_is_inline_vector_no_raster_no_blur():
    assert "shape-rendering:geometricPrecision" in STYLE
    assert 'id="gpu-art"' not in DASHBOARD_HTML          # the old fixed symbol is gone: every board is drawn per profile
    board = _script()[_script().index("function flBoardSVG("):_script().index("function flGfxHTML(")]
    for part in ("stroke-dasharray", "#b87333", "#d4a93a", "fl-vchips"):
        assert part in board
    assert not re.search(r"<image|<img|url\((?!#)|feGaussianBlur|data:image|https?://", board)
