"""Live tab GPU graphic (2026-12-15): every machine card and idle tile shows one GPU card per GPU with a fan whose
speed follows that GPU's load, and its VRAM used / total with a bar (plus a machine total with several GPUs).

Checked here, with the page's own script in Node and small DOM stubs:
  - fan-speed mapping (util -> turns per second; fallback to in-flight / slots, then busy state; stopped when idle,
    offline, no report or in use by its user, with a lock for the user),
  - smooth speed changes: the speed goes through playbackRate and eases over frames, the angle is never reset,
  - prefers-reduced-motion: no spin, a load ring instead (CSS) and no playbackRate work (JS),
  - VRAM text on every card: one GPU, two GPUs + machine total, partly or wholly missing data, idle tiles,
  - temperature colour classes, and that the spin animates transform only.
"""
import os
import re
import shutil
import subprocess
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from dashboard_page import DASHBOARD_HTML  # noqa: E402

SCRIPT = DASHBOARD_HTML.split("<script>")[-1].split("</script>")[0]
STYLE = DASHBOARD_HTML[:DASHBOARD_HTML.index("<body")]

NODE = r"""
const assert=require('node:assert/strict');
const esc=s=>String(s??'').replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;').replaceAll('"','&quot;');
const modelHue=()=>120,dur=s=>Math.round(s)+'s',hhmm=()=>'12:00:00',shortGpuName=n=>String(n||'GPU').replace(/NVIDIA |GeForce /g,'');
const workerState=h=>h.yielded?{key:'user',cls:'p-warn',txt:'In use by its user'}:h.offline?{key:'offline',cls:'p-dim',txt:'Offline'}:(h.inflight>0?{key:'busy',cls:'p-info',txt:'Serving'}:{key:'available',cls:'p-ok',txt:'Ready'});
let REDUCED=false;const matchMedia=()=>({matches:REDUCED,addEventListener(){}});
let ROTORS=[];const document={querySelectorAll:s=>s.includes('fl-rotor')?ROTORS:[],querySelector:()=>null,hidden:false};
let RAF=[];const requestAnimationFrame=f=>{RAF.push(f);return RAF.length};
const setText=()=>{};
/*BRICKS*/
/*HELPERS*/
const epoch=1000,noBad=h=>assert(!/NaN|undefined|null/.test(h),h);
const rate=h=>h.split('class="fl-gpu ').slice(1).map(seg=>+(seg.match(/data-rate="([^"]*)"/)||[])[1]);   // one speed per GPU (all its fans turn together)
const gpu=(i,name,tot,used,util,temp)=>({index:i,name,memory_total_mb:tot,memory_used_mb:used,utilization_pct:util,temperature_c:temp});
const host=(o,l)=>flCardHTML({key:o.name,name:o.name,host:Object.assign({inflight:0,slots:2,gpus:[],loaded:[],perf:{}},o),live:l||null},epoch);
const pc=o=>flPcCardHTML(Object.assign({id:'medianet4',name:'medianet4',site:'medianet-vm',reported:true,online:true,state:'online',inference_ready:true,
  gpus:[gpu(0,'NVIDIA GeForce RTX 3070',8192,2048,40,55)],models_count:3,models_status:'verified',loaded_models:[],loaded_age_s:3,inflight_count:0,
  inflight_unmatched:0,slots:null,inflight:[]},o),epoch);

// ---- 1. fan-speed mapping: stopped at idle, faster with load, capped, monotonic
assert.equal(flFanRate(null),0);assert.equal(flFanRate(0),0);assert.equal(flFanRate(0.5),0);assert.equal(flFanRate(NaN),0);
assert(flFanRate(1)>=0.3&&flFanRate(1)<0.4,String(flFanRate(1)));
assert.equal(flFanRate(100),FL_FAN_MAX);assert.equal(flFanRate(180),FL_FAN_MAX);
let last=0;for(let l=1;l<=100;l++){const r=flFanRate(l);assert(r>=last,'monotonic at '+l);last=r}
assert(flFanRate(100)/flFanRate(5)>5,'full load spins much faster than light load');
assert(FL_FAN_MAX<=4,'never fast enough to strobe at 60 fps (7 blades)');

// ---- 2. load source: utilization, then in-flight / slots, then busy state; machines that must not spin
const U=(key,used,slots)=>({S:{key},used,slots});
assert.deepEqual([flFanLoad({utilization_pct:72},U('busy',1,2)).load,flFanLoad({utilization_pct:72},U('busy',1,2)).src],[72,'util']);
assert.deepEqual([flFanLoad({},U('busy',1,4)).load,flFanLoad({},U('busy',1,4)).src],[25,'slots']);
assert.deepEqual([flFanLoad({},U('busy',1,null)).load,flFanLoad({},U('busy',1,null)).src],[65,'busy']);
assert.deepEqual([flFanLoad({},U('busy',null,null)).load,flFanLoad({},U('busy',null,null)).src],[65,'busy']);
assert.deepEqual([flFanLoad({},U('available',0,null)).load,flFanLoad({},U('available',0,null)).src],[0,'idle']);
for(const k of ['offline','unknown','user','circuit'])assert.deepEqual([flFanLoad({utilization_pct:95},U(k,1,1)).load,flFanLoad({utilization_pct:95},U(k,1,1)).src],[0,'off'],k);
assert.equal(flFanLoad({utilization_pct:250},U('busy',1,1)).load,100);

// ---- 3. cards: home host with util, PC without util (busy state), idle PC, yielded host (lock), offline PC
let h=host({name:'raider',inflight:1,slots:2,gpus:[gpu(0,'NVIDIA GeForce RTX 4090',16384,9216,60,71)]});
assert.deepEqual(rate(h),[flFanRate(60)]);assert(h.includes('fl-gfx spin')&&h.includes('GPU utilization 60%')&&h.includes('t-warm'));noBad(h);
h=pc({state:'in_use',inflight_count:1,gpus:[gpu(0,'NVIDIA GeForce RTX 3070',8192,5000,null,63)]});
assert.deepEqual(rate(h),[flFanRate(65)]);assert(h.includes('serving a request (estimated)')&&!h.includes('util '));noBad(h);
h=pc({});assert.deepEqual(rate(h),[flFanRate(40)]);
h=pc({gpus:[gpu(0,'X',8192,1000,0,40)]});assert.deepEqual(rate(h),[0]);assert(!h.includes('fl-gfx spin')&&h.includes('t-cool'));
h=host({name:'vulcan-g0',yielded:true,inflight:0,gpus:[gpu(0,'NVIDIA GeForce RTX 3090 Ti',24576,20000,97,70)]});
assert.deepEqual(rate(h),[0]);assert(h.includes('fl-gpu t-warm off')&&h.includes('class="fl-lock"')&&h.includes('in use by its user'));noBad(h);
h=pc({state:'offline',online:false});assert.deepEqual(rate(h),[0]);assert(h.includes(' off"')&&!h.includes('fl-lock')&&h.includes('stopped: offline'));
h=pc({state:'user_active'});assert(h.includes('fl-lock')&&rate(h)[0]===0);
// temperature colour classes
for(const [t,c] of [[45,'t-cool'],[60,'t-warm'],[74,'t-warm'],[75,'t-hot'],[84,'t-hot'],[85,'t-crit'],[null,'t-na']])
  assert(pc({gpus:[gpu(0,'X',8192,1000,10,t)]}).includes('class="fl-gpu '+c),t+' '+c);

// ---- 4. VRAM per computer: one GPU; two GPUs with a machine total; partial and missing data; idle tile
h=pc({});assert(h.includes('<span class="fl-vk">VRAM </span><b>2.0</b> / 8 GB')&&h.includes('<i style="width:25.0%">'));
const two=host({name:'sonic',inflight:1,slots:2,gpus:[gpu(0,'NVIDIA GeForce GTX 1660 Super',6144,5120,80,79),gpu(1,'NVIDIA GeForce RTX 3060',12288,1024,9,49)]});
assert.equal((two.match(/class="fl-gfx/g)||[]).length,2,'one board per GPU');assert.equal((two.match(/class="fl-rotor"/g)||[]).length,4,'1660 SUPER and 3060 carry two fans each');
assert.deepEqual(rate(two),[flFanRate(80),flFanRate(9)]);
assert(two.includes('<b>5.0</b> / 6 GB')&&two.includes('<b>1.0</b> / 12 GB'),two);
assert(two.includes('Machine VRAM · 2 GPUs</span><b>6.0 / 18 GB</b>')&&two.includes('fl-gpus n2'),two);
assert(two.includes('GPU 0 · GTX 1660 Super')&&two.includes('GPU 1 · RTX 3060')&&two.includes('t-hot')&&two.includes('t-cool'));noBad(two);
const part=host({name:'p',gpus:[gpu(0,'A',8192,4096,10,50),gpu(1,'B',8192,null,10,50)]});
assert(part.includes('<b>4.0 / 16 GB*</b>')&&part.includes('some GPUs do not report VRAM')&&part.includes('<b>—</b> / 8 GB'),part);noBad(part);
const none2=host({name:'q',gpus:[gpu(0,'A',null,null,null,null),gpu(1,'B',null,null,null,null)]});
assert(none2.includes('<b>— / — GB*</b>')&&(none2.match(/VRAM not reported/g)||[]).length===2&&none2.includes('fl-vram na'));noBad(none2);
const bare=host({name:'acasia-vm',gpus:[],slots:null,inflight:null});
assert(bare.includes('fl-gpus n0')&&bare.includes('GPU not reported')&&bare.includes('VRAM not reported')&&rate(bare)[0]===0);noBad(bare);
h=pc({gpus:[gpu(0,'X',8192,null,null,null)]});assert(h.includes('<b>—</b> / 8 GB')&&h.includes('fl-vram na'));noBad(h);
FL.compact=true;h=fqMarkIdle(pc({}),true);FL.compact=false;
assert(h.includes('fl-card fl-idle')&&h.includes('fl-gpus n1')&&h.includes('<b>2.0</b> / 8 GB')&&h.includes('class="fl-rotor"'),h);
// the home host and the cafe PC still give one markup skeleton
const skel=x=>(x.match(/<(div|span)\b[^>]*?class="(fl-g[^"]*|fl-v[^"]*|fl-f[^"]*|fl-r[^"]*)"/g)||[]).map(t=>t.replace(/ (data-[a-z-]+|title|style|aria-label|role)="[^"]*"/g,'').replace(/ (t-\w+|off|spin)/g,'')).join('|');
assert.equal(skel(host({name:'raider',inflight:1,gpus:[gpu(0,'X',8192,2048,40,55)]})),skel(pc({})));

// ---- 5. smooth speed: first sight sets the rate (random phase once); later changes ease over frames, no reset
const fakeAnim=()=>({rates:[],phases:0,_t:0,set currentTime(v){this.phases++;this._t=v},get currentTime(){return this._t},updatePlaybackRate(r){this.rates.push(r)}});
const rotor=(r)=>{const a=fakeAnim();return {dataset:{rate:String(r)},isConnected:true,anim:a,getAnimations(){return [a]}}};
const A=rotor(0.3),B=rotor(3.5);ROTORS=[A,B];
flFanSync();assert.deepEqual(A.anim.rates,[0.3]);assert.deepEqual(B.anim.rates,[3.5]);assert.equal(RAF.length,0,'nothing to ease yet');
A.dataset.rate='3.5';flFanSync();
assert.equal(A.anim.rates.length,1,'a new speed is never applied in one jump');assert.equal(RAF.length,1);
let frames=0;while(RAF.length&&frames<400){const f=RAF.shift();f();frames++}
const seq=A.anim.rates;assert.equal(seq[seq.length-1],3.5);assert(frames>20&&frames<120,'eases in about a second: '+frames+' frames');
for(let i=1;i<seq.length;i++)assert(seq[i]>=seq[i-1]&&seq[i]-seq[i-1]<0.3,'small monotonic steps');
assert.equal(A.anim.phases,1,'the spin angle is set once, never reset by a refresh');assert.deepEqual(B.anim.rates,[3.5],'unchanged fans are left alone');
// a refresh that re-creates nothing keeps the eased value; slowing down to stopped also eases
A.dataset.rate='0';flFanSync();frames=0;while(RAF.length&&frames<400){RAF.shift()();frames++}
assert.equal(A.anim.rates[A.anim.rates.length-1],0);assert(frames>20);
// ---- 6. reduced motion: no playbackRate work at all
REDUCED=true;const C=rotor(2);ROTORS=[C];flFanSync();assert.deepEqual(C.anim.rates,[]);assert.equal(RAF.length,0);
// the ring carries the load for reduced motion
h=pc({gpus:[gpu(0,'X',8192,1000,42,50)]});assert(h.includes('pathLength="100" stroke-dasharray="42 100"'));
console.log('fans ok');
"""


def _helpers():
    return SCRIPT[SCRIPT.index("const FL_OUT="):SCRIPT.index("function flDrawStatic(")]


def _bricks():
    i, j = SCRIPT.index("function modelBadge(name,o)"), SCRIPT.index("function taskBrick(")
    return SCRIPT[i:SCRIPT.index("\n}\n", j) + 3]


def _fqmark():
    i = SCRIPT.index("function fqMarkIdle(")
    return SCRIPT[i:SCRIPT.index("\n", i)]


class GpuFanPage(unittest.TestCase):
    def test_fan_mapping_vram_and_smooth_speed_in_node(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("Node.js is not installed")
        code = NODE.replace("/*BRICKS*/", _bricks()).replace("/*HELPERS*/", _helpers() + "\n" + _fqmark())
        out = subprocess.run([node, "-e", code], capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr[-3000:] + out.stdout[-1000:])
        self.assertIn("fans ok", out.stdout)

    def test_reduced_motion_stops_the_spin_and_shows_the_ring(self):
        rules = re.findall(r"@media\(prefers-reduced-motion:reduce\)\{(.*?)\}\s*$", STYLE, re.M)
        fan = [r for r in rules if ".fl-rotor" in r]
        self.assertTrue(fan, "a reduced-motion rule for the fan")
        self.assertIn(".fl-rotor{animation:none!important}", fan[0])
        self.assertIn(".fl-ring{display:block}", fan[0])
        self.assertIn(".fl-ring{position:absolute;", STYLE)
        self.assertRegex(STYLE, r"\.fl-ring\{[^}]*display:none")   # hidden while the fan can spin
        self.assertIn("matchMedia('(prefers-reduced-motion: reduce)').addEventListener('change',()=>{if(tab==='live')flFanSync()})", SCRIPT)

    def test_spin_is_transform_only_and_light(self):
        self.assertIn("@keyframes fl-spin{to{transform:rotate(1turn)}}", STYLE)
        rotor = re.search(r"\.fl-rotor\{([^}]*)\}", STYLE).group(1)
        self.assertIn("animation:fl-spin 1s linear infinite", rotor)
        self.assertIn("will-change:transform", rotor)
        # the speed never goes through animation-duration (that restarts the spin); playbackRate keeps the angle
        self.assertNotIn("animation-duration", _helpers())
        self.assertIn("updatePlaybackRate", _helpers())
        # the GPU graphic is inline (no external images, fonts or CDNs)
        gfx = _helpers()[_helpers().index("const FL_BLADES"):_helpers().index("function flGpusHTML(")]
        self.assertNotRegex(gfx, r"https?://|<img|url\(")

    def test_idle_tiles_keep_the_gpu_graphic(self):
        self.assertNotRegex(STYLE, r"\.fl-card\.fl-idle \.fl-gpus[^{]*\{display:none")
        self.assertIn(".fl-card.fl-idle .fl-gpus{gap:5px}", STYLE)


if __name__ == "__main__":
    unittest.main()
