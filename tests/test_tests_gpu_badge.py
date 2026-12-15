"""Tests tab GPU column: a badge per GPU (board graphic, short name, VRAM, class colour), narrowed to the GPU that
answered, with a muted "?" when that GPU is not confirmed; no "Ran on ... GPU not confirmed" sentence (Node, no browser)."""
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
/*SHORT*/
let DEV={devices:[]};
/*HELPERS*/
// class by model name, VRAM only as a fallback
assert.equal(gpuTier('NVIDIA GeForce RTX 3090 Ti'),'x');assert.equal(gpuTier('NVIDIA GeForce RTX 4090 Laptop GPU'),'x');
assert.equal(gpuTier('NVIDIA GeForce RTX 3070'),'hi');assert.equal(gpuTier('NVIDIA GeForce RTX 4080'),'hi');
assert.equal(gpuTier('NVIDIA GeForce RTX 3060'),'mid');assert.equal(gpuTier('NVIDIA GeForce GTX 1660 SUPER'),'lo');
assert.equal(gpuTier('NVIDIA GeForce RTX 3050'),'lo');assert.equal(gpuTier('AMD Radeon RX 7900 XTX'),'amd');
assert.equal(gpuTier('Intel Arc A770'),'intel');assert.equal(gpuTier('Some GPU',24576),'x');assert.equal(gpuTier(null,null),'na');
const g0={index:0,name:'NVIDIA GeForce RTX 3090 Ti',vram_total_mb:24564},g1={index:1,name:'NVIDIA GeForce RTX 3090',vram_total_mb:24576};
const raider={id:'server:raider',name:'raider',gpus:[{index:0,name:'NVIDIA GeForce RTX 4090 Laptop GPU',vram_total_mb:16376}]};
const sonic={id:'server:sonic',name:'sonic',gpus:[{index:0,name:'NVIDIA GeForce GTX 1660 SUPER',vram_total_mb:6144},{index:1,name:'NVIDIA GeForce RTX 3060',vram_total_mb:12288}]};
const two={id:'server:two',name:'two',gpus:[g0,g1]};
DEV.devices=[raider,sonic,two,{id:'pc:x',name:'medianet1',gpus:[]}];
const n=(h,s)=>h.split(s).length-1;
// badge: graphic, short name, VRAM, class
const b=testGpuBadge(g0,{});
assert(b.includes('class="tg tg-x"')&&b.includes('tg-gfx')&&b.includes('<svg')&&b.includes('>RTX 3090 Ti<')&&b.includes('>24 GB<')&&!b.includes('tg-q'),b);
assert(b.includes('title="NVIDIA GeForce RTX 3090 Ti · GPU 0 · 24 GB VRAM · Flagship class"'),b);
// not tested yet: the device's GPUs, plain; multi-GPU hosts carry the index
const idle=testGpuCell(sonic,null);assert.equal(n(idle,'class="tg tg-'),2);assert(idle.includes('GTX 1660 SUPER')&&idle.includes('RTX 3060')&&idle.includes('tg-i')&&!idle.includes('tg-q'),idle);
assert(!testGpuCell(raider,null).includes('tg-i'));
// running: still the device's GPUs, no "?"
assert(!testGpuCell(sonic,{running:true}).includes('tg-q'));
// confirmed GPU on a multi-GPU host: only that GPU
const c1=testGpuCell(two,{ok:true,selected:{device:'server:two'},actual:{device:'server:two',gpu:1}});
assert.equal(n(c1,'class="tg tg-'),1);assert(c1.includes('>RTX 3090<')&&c1.includes('reported by the test')&&!c1.includes('tg-q'),c1);
// registered endpoint on a one-GPU device: that GPU, no "?" (the only GPU it has)
const r1=testGpuCell(raider,{ok:true,selected:{device:'server:raider'},actual:{device:'server:raider',gpu:null,confirmation:'registered-endpoint'}});
assert(r1.includes('RTX 4090')&&r1.includes('>16 GB<')&&!r1.includes('tg-q')&&r1.includes('only GPU on this device'),r1);
// unconfirmed GPU on a two-GPU host: both GPUs, muted, "?" with the reason in the tooltip
const u=testGpuCell(sonic,{ok:true,selected:{device:'server:sonic'},actual:{device:'server:sonic',gpu:null}});
assert.equal(n(u,'tg-unsure'),2);assert.equal(n(u,'class="tg-q"'),2);assert(u.includes('Which of these GPUs answered was not reported')&&u.includes('GPU not confirmed'),u);
// answering device unknown, or another device answered: "?" too
assert(testGpuCell(raider,{ok:false,actual:{device:null}}).includes('device that answered was not confirmed'));
assert(testGpuCell(raider,{ok:true,selected:{device:'server:raider'},actual:{device:'server:sonic',gpu:0}}).includes('Another device answered'));
// no GPU reported
assert(testGpuCell(DEV.devices[3],null).includes('not collected'));
// escaping
assert(testGpuBadge({index:0,name:'<b>x</b>'},{}).includes('&lt;b&gt;'));
console.log('gpu badge ok');
"""


class TestsGpuBadge(unittest.TestCase):
    def script(self):
        return DASHBOARD_HTML.split("<script>")[-1].split("</script>")[0]

    def test_cell(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("Node.js is not installed")
        s = self.script()
        short = s[s.index("function shortGpuName("):s.index("function gpuLabel(")]
        helpers = s[s.index("const TG_TIER="):s.index("function renderTestKpis(")]
        out = subprocess.run([node, "-e", NODE.replace("/*SHORT*/", short).replace("/*HELPERS*/", helpers)],
                             capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr + out.stdout)
        self.assertIn("gpu badge ok", out.stdout)

    def test_markup(self):
        s = self.script()
        self.assertIn('<td data-label="GPU">${testGpuCell(d,r)}</td>', s)
        self.assertNotIn("GPU not confirmed'", s)          # the old sentence is gone
        self.assertNotIn("Ran on <b", s)
        self.assertIn(".tg-unsure{", DASHBOARD_HTML)
        self.assertIn(".tg-x{--tg:var(--purple)}", DASHBOARD_HTML)


if __name__ == "__main__":
    unittest.main()
