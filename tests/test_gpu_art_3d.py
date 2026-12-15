"""3D GPU board art: depth from slot count, lit shroud, recessed fan wells, VRAM chips, hot-only thermometer, LOD, reduced motion."""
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
const workerState=h=>({key:'busy',cls:'p-info',txt:'Serving'});
const matchMedia=()=>({matches:false,addEventListener(){}}),setText=()=>{};
/*HELPERS*/
const g=(n,t,u,ut,tp)=>({index:0,name:n,memory_total_mb:t,memory_used_mb:u,utilization_pct:ut,temperature_c:tp});
const U={S:{key:'busy'},used:1,slots:2,inflight:[]};
// thickness follows the slot count: 3-slot 3090 Ti is visibly deeper than a 2-slot 3070
const th=n=>flBoardGeo(flGpuProfile(n),24).th;
assert(th('RTX 3090 Ti')>=th('RTX 3070')*1.5,'3090 Ti thicker than 3070');
const hot=flGpuHTML(g('RTX 3090 Ti',24576,23000,96,86),U),cool=flGpuHTML(g('RTX 3090 Ti',24576,23000,96,60),U),nul=flGpuHTML(g('RTX 3070',8192,1000,5,null),U);
for(const k of ['linearGradient','radialGradient','fl-edge','fl-fine','fl-vchips'])assert(cool.includes(k),k);
assert(hot.includes('class="fl-hot"')&&hot.includes('fl-shim')&&!cool.includes('fl-hot')&&!nul.includes('fl-hot'),'thermometer only when >=80C');
assert(!/<image|<img|filter=|feGaussianBlur|https?:/.test(hot),'inline vector only');
const ids=[...hot.matchAll(/id="(fb\d+\w)"/g)].map(m=>m[1]);assert(new Set(ids).size===ids.length&&ids.length>=5,'unique gradient ids');
const two=flGpuHTML(g('RTX 3070',8192,1000,5,null),U);assert(two.match(/id="(fb\d+)s"/)[1]!==nul.match(/id="(fb\d+)s"/)[1],'ids differ per card');
// VRAM chips fill in proportion
const on=h=>(h.match(/<rect[^>]*class="on"/g)||[]).length;
assert(on(flGpuHTML(g('RTX 3070',8192,8000,50,50),U))>on(flGpuHTML(g('RTX 3070',8192,2000,50,50),U)),'more VRAM, more lit chips');
"""


@pytest.mark.skipif(not shutil.which("node"), reason="node missing")
def test_3d_board_art():
    js = NODE.replace("/*HELPERS*/", _bricks() + _helpers(_script()))
    r = subprocess.run(["node", "-e", js], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-2500:]


def test_css_lod_and_reduced_motion():
    css = "\n".join(re.findall(r"<style[^>]*>(.*?)</style>", DASHBOARD_HTML, re.S))
    assert ".fl-card.fl-idle .fl-fine{display:none}" in css
    rm = [r for r in re.findall(r"@media\(prefers-reduced-motion:reduce\)\{(.*?)\}\s*$", css, re.M) if ".fl-rotor" in r][0]
    assert ".fl-shim{animation:none!important" in rm
