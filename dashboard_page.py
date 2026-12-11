"""Fleet dashboard page served at /gpu and /gpu/dashboard (self-contained, no build step).

Data: /gpu/overview (hosts, queue, cached stats), /gpu/history (10 min GPU series),
/gpu/feed (filtered ops events), /gpu/models + /gpu/test (catalog + smoke test).
Only external asset: Chart.js from jsdelivr (already used by the previous page);
every sparkline is inline SVG so the page still works if the CDN is unreachable.
"""

DASHBOARD_HTML = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="color-scheme" content="dark light">
<title>Ollama Fleet</title>
<link rel="icon" href="/favicon.svg" type="image/svg+xml">
<style>
:root{
  --bg:#090c12;--bg2:#0e131c;--card:#121824;--card2:#161d2b;--line:#222b3b;--line2:#2c3748;
  --fg:#e7edf5;--fg2:#b8c2d0;--mut:#7f8a9b;--dim:#566173;
  --blue:#5aa9ff;--green:#3ecf7a;--red:#ff5d5d;--amber:#f0b429;--purple:#b48cff;--cyan:#3dd6d0;--pink:#f778ba;
  --glow:0 0 0 1px rgba(255,255,255,.02),0 8px 28px rgba(0,0,0,.35);
  --track:#1d2535;--grad:linear-gradient(160deg,rgba(90,169,255,.07),rgba(180,140,255,.03) 45%,transparent 70%);
  --r:16px;
}
@media (prefers-color-scheme: light){
  :root{--bg:#f4f6fa;--bg2:#eef1f6;--card:#ffffff;--card2:#f7f9fc;--line:#e2e7ef;--line2:#d3dae5;
  --fg:#111827;--fg2:#374151;--mut:#6b7280;--dim:#9aa3b2;
  --blue:#2563eb;--green:#16a34a;--red:#dc2626;--amber:#b7791f;--purple:#7c3aed;--cyan:#0e9f9a;--pink:#db2777;
  --glow:0 1px 2px rgba(16,24,40,.05),0 6px 20px rgba(16,24,40,.06);--track:#e8ecf3;
  --grad:linear-gradient(160deg,rgba(37,99,235,.05),rgba(124,58,237,.03) 45%,transparent 70%)}
}
*{box-sizing:border-box}
html{-webkit-text-size-adjust:100%}
body{margin:0;font:14px/1.45 Inter,ui-sans-serif,-apple-system,"Segoe UI",system-ui,sans-serif;color:var(--fg);
  background:radial-gradient(1100px 520px at 85% -12%,rgba(90,169,255,.10),transparent 60%),
             radial-gradient(900px 480px at -10% 0%,rgba(180,140,255,.07),transparent 55%),var(--bg);
  background-attachment:fixed;min-height:100vh;padding:env(safe-area-inset-top) 0 2rem}
.num,.mono{font-variant-numeric:tabular-nums}
.mono{font-family:ui-monospace,SFMono-Regular,Menlo,monospace}
.wrap{max-width:1360px;margin:0 auto;padding:1.25rem 1.5rem}
/* ---------- header ---------- */
header{position:sticky;top:0;z-index:20;backdrop-filter:saturate(1.4) blur(12px);-webkit-backdrop-filter:saturate(1.4) blur(12px);
  background:color-mix(in srgb,var(--bg) 78%,transparent);border-bottom:1px solid var(--line)}
.hdr{display:flex;align-items:center;gap:1rem;flex-wrap:wrap;max-width:1360px;margin:0 auto;padding:.8rem 1.5rem}
.brand{display:flex;align-items:center;gap:.65rem;min-width:0}
.logo{width:34px;height:34px;border-radius:10px;display:grid;place-items:center;flex:none;
  background:linear-gradient(135deg,var(--blue),var(--purple));box-shadow:0 6px 18px rgba(90,169,255,.35)}
.logo svg{width:19px;height:19px;color:#fff}
.brand h1{font-size:1.06rem;margin:0;font-weight:700;letter-spacing:-.01em;white-space:nowrap}
.brand .sub{font-size:.74rem;color:var(--mut);white-space:nowrap}
.hdr-right{margin-left:auto;display:flex;align-items:center;gap:.6rem;flex-wrap:wrap}
.tabs{display:flex;gap:2px;background:var(--card);border:1px solid var(--line);border-radius:11px;padding:3px}
.tab{appearance:none;border:0;background:none;color:var(--mut);font:600 .82rem/1 inherit;padding:.5rem .85rem;border-radius:8px;cursor:pointer}
.tab:hover{color:var(--fg)}
.tab.active{background:var(--card2);color:var(--fg);box-shadow:inset 0 0 0 1px var(--line2)}
.live{display:inline-flex;align-items:center;gap:.4rem;font-size:.74rem;color:var(--mut);white-space:nowrap}
.live i{width:7px;height:7px;border-radius:50%;background:var(--green);box-shadow:0 0 0 0 rgba(62,207,122,.6);animation:ping 2s infinite}
.live.stale i{background:var(--amber);animation:none}
.live.err i{background:var(--red);animation:none}
@keyframes ping{0%{box-shadow:0 0 0 0 rgba(62,207,122,.55)}70%{box-shadow:0 0 0 7px rgba(62,207,122,0)}100%{box-shadow:0 0 0 0 rgba(62,207,122,0)}}
/* ---------- pills ---------- */
.pill{display:inline-flex;align-items:center;gap:.35rem;padding:.2rem .6rem;border-radius:999px;font-size:.7rem;font-weight:700;letter-spacing:.03em;white-space:nowrap;border:1px solid transparent}
.pill::before{content:"";width:6px;height:6px;border-radius:50%;background:currentColor}
.pill.nodot::before{display:none}
.p-ok{color:var(--green);background:color-mix(in srgb,var(--green) 13%,transparent);border-color:color-mix(in srgb,var(--green) 25%,transparent)}
.p-warn{color:var(--amber);background:color-mix(in srgb,var(--amber) 14%,transparent);border-color:color-mix(in srgb,var(--amber) 28%,transparent)}
.p-bad{color:var(--red);background:color-mix(in srgb,var(--red) 13%,transparent);border-color:color-mix(in srgb,var(--red) 28%,transparent)}
.p-info{color:var(--blue);background:color-mix(in srgb,var(--blue) 12%,transparent);border-color:color-mix(in srgb,var(--blue) 25%,transparent)}
.p-vio{color:var(--purple);background:color-mix(in srgb,var(--purple) 12%,transparent);border-color:color-mix(in srgb,var(--purple) 25%,transparent)}
.p-dim{color:var(--mut);background:color-mix(in srgb,var(--mut) 12%,transparent);border-color:color-mix(in srgb,var(--mut) 20%,transparent)}
.tag{display:inline-block;font-size:.66rem;font-weight:600;padding:.1rem .45rem;border-radius:6px;color:var(--fg2);background:var(--card2);border:1px solid var(--line);white-space:nowrap}
/* ---------- cards ---------- */
.card{background:var(--grad),var(--card);border:1px solid var(--line);border-radius:var(--r);box-shadow:var(--glow);padding:1rem 1.1rem;min-width:0}
.card h2{margin:0 0 .8rem;font-size:.72rem;font-weight:700;color:var(--mut);text-transform:uppercase;letter-spacing:.09em;display:flex;align-items:center;gap:.5rem}
.card h2 .r{margin-left:auto;text-transform:none;letter-spacing:0;font-weight:500}
.section-title{font-size:.78rem;font-weight:700;color:var(--mut);text-transform:uppercase;letter-spacing:.09em;margin:1.6rem 0 .7rem;display:flex;align-items:center;gap:.6rem}
.section-title:first-child{margin-top:.2rem}
.section-title .r{margin-left:auto;font-weight:500;text-transform:none;letter-spacing:0}
/* ---------- KPI ---------- */
.kpis{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:.8rem}
@media (max-width:1000px){.kpis{grid-template-columns:repeat(3,minmax(0,1fr))}}
.kpi{position:relative;overflow:hidden;padding:.85rem 1rem .75rem}
.kpi .k{font-size:.7rem;color:var(--mut);font-weight:600;text-transform:uppercase;letter-spacing:.07em}
.kpi .v{font-size:1.65rem;font-weight:750;letter-spacing:-.02em;margin-top:.15rem;line-height:1.15}
.kpi .v small{font-size:.8rem;font-weight:600;color:var(--mut);margin-left:.2rem}
.kpi .s{font-size:.72rem;color:var(--mut);margin-top:.1rem;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.kpi svg.spark{display:block;width:calc(100% + 2rem);height:34px;margin:.45rem -1rem -.75rem;opacity:.9;pointer-events:none}
.kpi .nospark{height:34px;margin-bottom:-.75rem}
.good{color:var(--green)}.warn{color:var(--amber)}.bad{color:var(--red)}.info{color:var(--blue)}.muted{color:var(--mut)}
/* ---------- hosts ---------- */
.hosts{display:grid;grid-template-columns:repeat(auto-fill,minmax(360px,1fr));gap:.9rem;align-items:start}
.host{display:flex;flex-direction:column;gap:.8rem;transition:border-color .3s}
.host.st-bad{border-color:color-mix(in srgb,var(--red) 45%,var(--line))}
.host.st-warn{border-color:color-mix(in srgb,var(--amber) 45%,var(--line))}
.host.st-off{opacity:.72}
.hh{display:flex;align-items:flex-start;gap:.6rem}
.hh .nm{font-size:1.12rem;font-weight:750;letter-spacing:-.01em;line-height:1.2}
.hh .ad{font-size:.72rem;color:var(--mut)}
.hh .right{margin-left:auto;display:flex;flex-direction:column;align-items:flex-end;gap:.3rem}
.tags{display:flex;gap:.3rem;flex-wrap:wrap;margin-top:.3rem}
.banner{font-size:.76rem;border-radius:10px;padding:.5rem .65rem;line-height:1.35}
.banner.warn{background:color-mix(in srgb,var(--amber) 10%,transparent);border:1px solid color-mix(in srgb,var(--amber) 30%,transparent);color:var(--fg2)}
.banner.bad{background:color-mix(in srgb,var(--red) 9%,transparent);border:1px solid color-mix(in srgb,var(--red) 30%,transparent);color:var(--fg2)}
.banner b{color:var(--fg)}
.gpu{background:var(--card2);border:1px solid var(--line);border-radius:12px;padding:.65rem .75rem}
.gpu .gt{display:flex;align-items:center;gap:.5rem;font-size:.8rem;font-weight:650;margin-bottom:.45rem}
.gpu .gt .gn{white-space:nowrap;overflow:hidden;text-overflow:ellipsis;min-width:0}
.gpu .gt .x{margin-left:auto;display:flex;gap:.6rem;font-size:.72rem;color:var(--mut);font-weight:600;white-space:nowrap}
.meter{display:grid;grid-template-columns:44px 1fr auto;align-items:center;gap:.55rem;font-size:.72rem;margin:.25rem 0}
.meter .l{color:var(--mut);font-weight:600}
.meter .vv{font-weight:650;min-width:92px;text-align:right}
.bar{height:8px;border-radius:99px;background:var(--track);overflow:hidden;position:relative}
.bar>i{position:absolute;left:0;top:0;bottom:0;border-radius:99px;transition:width .6s cubic-bezier(.2,.8,.2,1)}
.f-mem{background:linear-gradient(90deg,var(--blue),var(--purple))}
.f-util{background:linear-gradient(90deg,var(--cyan),var(--green))}
.f-hot{background:linear-gradient(90deg,var(--amber),var(--red))}
.gpu svg.spark{width:100%;height:30px;display:block;margin-top:.35rem}
.stats3{display:grid;grid-template-columns:repeat(4,1fr);gap:.4rem}
.st{background:var(--card2);border:1px solid var(--line);border-radius:10px;padding:.45rem .55rem;min-width:0}
.st .k{font-size:.62rem;color:var(--mut);text-transform:uppercase;letter-spacing:.07em;font-weight:700;white-space:nowrap}
.st .v{font-size:.95rem;font-weight:700;margin-top:.1rem;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.st .v small{font-size:.68rem;color:var(--mut);font-weight:600}
.slots{display:flex;gap:4px;margin-top:.3rem}
.slots i{flex:1;height:6px;border-radius:3px;background:var(--track)}
.slots i.on{background:linear-gradient(90deg,var(--blue),var(--cyan))}
.slots i.full{background:linear-gradient(90deg,var(--amber),var(--red))}
.qchips{display:flex;gap:.3rem;flex-wrap:wrap;align-items:center;font-size:.72rem;color:var(--mut)}
.lm{display:flex;flex-direction:column;gap:.35rem}
.lmr{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:.15rem .6rem;padding:.45rem .55rem;border-radius:10px;background:var(--card2);border:1px solid var(--line)}
.lmr.spill{border-color:color-mix(in srgb,var(--red) 50%,var(--line));background:color-mix(in srgb,var(--red) 6%,var(--card2))}
.lmr .n{font-weight:650;font-size:.8rem;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.lmr .m{font-size:.7rem;color:var(--mut);text-align:right;white-space:nowrap}
.lmr .split{grid-column:1/-1;display:flex;align-items:center;gap:.5rem;font-size:.68rem;color:var(--mut)}
.lmr .split .bar{flex:1;height:5px}
.split .gpuf{background:var(--green)}
.split .cpuf{background:var(--red);left:auto!important;right:0}
.hfoot{display:flex;gap:.8rem;flex-wrap:wrap;font-size:.7rem;color:var(--mut);border-top:1px dashed var(--line);padding-top:.55rem}
.hfoot b{color:var(--fg2);font-weight:600}
.empty{font-size:.78rem;color:var(--mut);padding:.4rem .1rem}
/* ---------- grids ---------- */
.g2{display:grid;grid-template-columns:minmax(0,1.6fr) minmax(0,1fr);gap:.9rem}
.chart{position:relative;height:230px}
.chart.sm{height:190px}
.qstats{display:grid;grid-template-columns:repeat(2,1fr);gap:.45rem}
.legend{display:flex;gap:.8rem;flex-wrap:wrap;font-size:.7rem;color:var(--mut)}
.legend i{display:inline-block;width:9px;height:9px;border-radius:3px;margin-right:.3rem;vertical-align:-1px}
/* ---------- tables ---------- */
.tbl-wrap{overflow-x:auto;-webkit-overflow-scrolling:touch;margin:0 -.3rem}
table{width:100%;border-collapse:separate;border-spacing:0;font-size:.8rem}
th{position:sticky;top:0;text-align:left;font-size:.66rem;color:var(--mut);font-weight:700;text-transform:uppercase;letter-spacing:.07em;padding:.5rem .55rem;border-bottom:1px solid var(--line);white-space:nowrap;background:var(--card)}
th.sortable{cursor:pointer;user-select:none}
th.sortable:hover{color:var(--fg)}
th.sorted::after{content:" ↓"}
th.sorted.asc::after{content:" ↑"}
td{padding:.5rem .55rem;border-bottom:1px solid var(--line);vertical-align:middle}
tr:last-child td{border-bottom:0}
tbody tr:hover td{background:color-mix(in srgb,var(--blue) 4%,transparent)}
td.r,th.r{text-align:right}
td .sub{display:block;font-size:.68rem;color:var(--mut)}
th .sub{display:block;font-size:.6rem;font-weight:600;letter-spacing:.04em;color:var(--dim);text-transform:none}
.why{max-width:520px;white-space:normal;color:var(--fg2);font-size:.76rem;line-height:1.35}
.codes{display:flex;gap:.25rem;flex-wrap:wrap}
.code{font-size:.64rem;font-weight:700;padding:.05rem .35rem;border-radius:5px;background:color-mix(in srgb,var(--red) 13%,transparent);color:var(--red)}
.code.c499{background:color-mix(in srgb,var(--amber) 14%,transparent);color:var(--amber)}
.code.cshed{background:color-mix(in srgb,var(--purple) 14%,transparent);color:var(--purple)}
.hostchips{display:flex;gap:.25rem;flex-wrap:wrap}
#mx td.cell{padding:.3rem}
.hm{border-radius:9px;padding:.4rem .5rem;min-width:118px;line-height:1.25;border:1px solid transparent}
.hm b{font-size:.92rem}
.hm .sub{font-size:.66rem}
.hm.g{background:color-mix(in srgb,var(--green) 16%,transparent);border-color:color-mix(in srgb,var(--green) 30%,transparent)}
.hm.g b{color:var(--green)}
.hm.a{background:color-mix(in srgb,var(--amber) 16%,transparent);border-color:color-mix(in srgb,var(--amber) 32%,transparent)}
.hm.a b{color:var(--amber)}
.hm.r{background:color-mix(in srgb,var(--red) 15%,transparent);border-color:color-mix(in srgb,var(--red) 32%,transparent)}
.hm.r b{color:var(--red)}
.hm.n{background:color-mix(in srgb,var(--mut) 9%,transparent);color:var(--mut)}
.hm.dem{box-shadow:inset 0 0 0 2px color-mix(in srgb,var(--red) 70%,transparent)}
.hm.none{opacity:.35;text-align:center}
/* ---------- toolbar ---------- */
.toolbar{display:flex;gap:.5rem;flex-wrap:wrap;align-items:center;margin-bottom:.8rem}
.chipbtn{appearance:none;border:1px solid var(--line);background:var(--card);color:var(--mut);font:600 .74rem/1 inherit;padding:.45rem .7rem;border-radius:999px;cursor:pointer;display:inline-flex;gap:.35rem;align-items:center}
.chipbtn.on{color:var(--fg);border-color:var(--line2);background:var(--card2);box-shadow:inset 0 0 0 1px color-mix(in srgb,var(--blue) 30%,transparent)}
.chipbtn .n{font-size:.66rem;color:var(--mut);font-weight:700}
input.in,select.in{background:var(--card);border:1px solid var(--line);color:var(--fg);border-radius:10px;padding:.5rem .7rem;font:inherit;font-size:.82rem;min-width:0}
input.in:focus,select.in:focus{outline:2px solid color-mix(in srgb,var(--blue) 45%,transparent);outline-offset:0}
.btn{appearance:none;border:0;background:var(--blue);color:#fff;font:700 .74rem/1 inherit;padding:.5rem .8rem;border-radius:9px;cursor:pointer}
.btn.ghost{background:var(--card2);color:var(--fg2);border:1px solid var(--line)}
.btn.ok{background:var(--green)}.btn.err{background:var(--red)}
.btn:disabled{opacity:.55;cursor:wait}
.mres{font-size:.76rem;padding:.55rem .7rem;border-radius:10px;background:var(--card2);border-left:3px solid var(--line2);white-space:pre-wrap;word-break:break-word}
.mres.ok{border-left-color:var(--green)}.mres.err{border-left-color:var(--red)}
details.cat summary{cursor:pointer;list-style:none;font-size:.72rem;color:var(--mut);font-weight:700;text-transform:uppercase;letter-spacing:.09em}
details.cat summary::-webkit-details-marker{display:none}
details.cat summary::before{content:"▸ "}
details.cat[open] summary::before{content:"▾ "}
.foot{color:var(--dim);font-size:.72rem;text-align:center;margin-top:1.6rem}
.foot a{color:var(--mut)}
.hide{display:none!important}
/* ---------- responsive ---------- */
@media (max-width:1000px){.g2{grid-template-columns:1fr}}
@media (max-width:640px){
  .wrap{padding:.9rem .75rem}
  .hdr{padding:.6rem .75rem;gap:.55rem}
  .brand .sub{display:none}
  .hdr-right{width:100%;margin-left:0;justify-content:space-between}
  .tab{padding:.5rem .65rem}
  .kpis{grid-template-columns:repeat(2,minmax(0,1fr));gap:.55rem}
  .kpi{padding:.7rem .75rem .6rem}
  .kpi .v{font-size:1.3rem}
  .kpi svg.spark{height:26px;width:calc(100% + 1.5rem);margin:.35rem -.75rem -.6rem}
  .kpi .nospark{height:26px;margin-bottom:-.6rem}
  #miniev .why{min-width:0;word-break:break-word}
  .hosts{grid-template-columns:1fr}
  .stats3{grid-template-columns:repeat(2,1fr)}
  .meter .vv{min-width:78px}
  .chart{height:200px}
  .hide-sm{display:none}
  .why{min-width:220px}
}
</style></head>
<body>
<header><div class="hdr">
  <div class="brand">
    <div class="logo"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="4" width="18" height="6" rx="2"/><rect x="3" y="14" width="18" height="6" rx="2"/><path d="M7 7h.01M7 17h.01"/></svg></div>
    <div><h1>Ollama Fleet</h1><div class="sub" id="subline">load balancer · fair priority queue</div></div>
    <span id="fleetpill" class="pill p-dim">…</span>
  </div>
  <div class="hdr-right">
    <nav class="tabs" role="tablist">
      <button class="tab active" data-tab="overview">Overview</button>
      <button class="tab" data-tab="models">Models</button>
      <button class="tab" data-tab="events">Events</button>
    </nav>
    <span class="live" id="live"><i></i><span id="livetxt">connecting…</span></span>
  </div>
</div></header>

<main class="wrap">
<!-- ================= OVERVIEW ================= -->
<section id="tab-overview">
  <div class="kpis" id="kpis"></div>

  <div class="section-title">Hosts <span class="r muted" id="hostsnote"></span></div>
  <div class="hosts" id="hosts"></div>

  <div class="section-title">Traffic</div>
  <div class="g2">
    <div class="card"><h2>Requests · last 24 h <span class="r legend"><span><i style="background:var(--blue)"></i>ok</span><span><i style="background:var(--red)"></i>errors</span><span><i style="background:var(--purple)"></i>shed</span></span></h2>
      <div class="chart"><canvas id="c-traffic"></canvas></div></div>
    <div class="card"><h2>Admission queue <span class="r" id="qpill"></span></h2>
      <div class="qstats" id="qstats"></div>
      <div style="margin-top:.8rem" class="chart sm"><canvas id="c-minute"></canvas></div>
    </div>
  </div>
  <div class="g2" style="margin-top:.9rem">
    <div class="card"><h2>GPU VRAM &amp; utilization · 10 min <span class="r muted">solid = VRAM GB · dashed = util %</span></h2>
      <div class="chart"><canvas id="c-gpu"></canvas></div></div>
    <div class="card"><h2>Recent ops events <span class="r"><a href="#" id="toevents" class="muted" style="text-decoration:none">all →</a></span></h2>
      <div id="miniev"></div></div>
  </div>
</section>

<!-- ================= MODELS ================= -->
<section id="tab-models" class="hide">
  <div class="toolbar">
    <input class="in" id="msearch" placeholder="Filter models…" style="flex:1;max-width:320px">
    <label class="chipbtn" id="mactive-l"><input type="checkbox" id="mactive" checked style="margin:0"> active in 24 h</label>
    <span class="muted" style="font-size:.74rem" id="mnote"></span>
  </div>
  <div class="card" style="margin-bottom:.9rem"><h2>Success rate · model × host · 24 h <span class="r legend"><span><i style="background:var(--green)"></i>≥ 95%</span><span><i style="background:var(--amber)"></i>80–95%</span><span><i style="background:var(--red)"></i>&lt; 80%</span><span><i style="background:var(--dim)"></i>&lt; 5 samples</span><span>⬇ demoted by router</span></span></h2>
    <div class="tbl-wrap"><table id="mx"><thead></thead><tbody></tbody></table></div>
    <div class="muted" style="font-size:.7rem;margin-top:.5rem" id="mxnote"></div></div>
  <div class="card"><h2>Per-model traffic <span class="r muted">latency = full request time (ok only); TTFT/tok-s are per host on the Overview</span></h2>
    <div class="tbl-wrap"><table id="mt"><thead><tr>
      <th class="sortable" data-k="model">Model</th>
      <th class="sortable r" data-k="rpm_15m">Req/min<span class="sub">15 m</span></th>
      <th class="sortable r" data-k="n24">Requests<span class="sub">15 m · 24 h</span></th>
      <th class="sortable r" data-k="err_pct_15m">Errors<span class="sub">15 m · 24 h</span></th>
      <th>Codes (24 h)</th>
      <th class="sortable r" data-k="lat_p50_ms_15m">Latency<span class="sub">p50 · p95</span></th>
      <th class="hide-sm">Served by</th>
      <th class="sortable r hide-sm" data-k="last_ts">Last</th>
    </tr></thead><tbody></tbody></table></div>
  </div>
  <details class="cat card" style="margin-top:.9rem" id="catalog">
    <summary>Model catalog &amp; smoke test</summary>
    <div class="toolbar" style="margin-top:.8rem">
      <input class="in" id="csearch" placeholder="Search catalog…" style="flex:1;max-width:260px">
      <select class="in" id="chost"><option value="">All machines</option></select>
      <input class="in" id="cprompt" value="Reply with exactly: OK" style="flex:2;min-width:180px">
    </div>
    <div class="tbl-wrap"><table id="ct"><thead><tr><th>Machine</th><th>Model</th><th class="hide-sm">Details</th><th class="r">Size</th><th></th></tr></thead><tbody></tbody></table></div>
  </details>
</section>

<!-- ================= EVENTS ================= -->
<section id="tab-events" class="hide">
  <div class="toolbar" id="evcats"></div>
  <div class="toolbar">
    <select class="in" id="evhours"><option value="1">last hour</option><option value="6">last 6 h</option><option value="24" selected>last 24 h</option><option value="168">last 7 days</option></select>
    <input class="in" id="evq" placeholder="Search model, host, reason…" style="flex:1;max-width:340px">
    <span class="muted" style="font-size:.74rem" id="evnote"></span>
  </div>
  <div class="card"><div class="tbl-wrap"><table id="et"><thead><tr>
    <th>Time</th><th>Event</th><th>Host</th><th class="hide-sm">Model</th><th>Detail</th><th class="r hide-sm">Status</th>
  </tr></thead><tbody></tbody></table></div></div>
</section>
<div class="foot">read-only view · overview refreshes every 5 s (paused while hidden) · <a href="/status">/status</a> · <a href="/health">/health</a> · <a href="/gpu/fleet">/gpu/fleet</a> · <a href="/gpu/overview">/gpu/overview</a></div>
</main>

<script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.0/dist/chart.umd.min.js"></script>
<script>
'use strict';
const $=s=>document.querySelector(s);
const esc=s=>String(s==null?'':s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const css=v=>getComputedStyle(document.documentElement).getPropertyValue(v).trim();
const PAL=()=>[css('--blue'),css('--purple'),css('--cyan'),css('--amber'),css('--pink'),css('--green')];
const fmtN=n=>n==null?'—':(n>=10000?(n/1000).toFixed(1)+'k':String(Math.round(n)));
const fmtMs=ms=>ms==null?'—':(ms<1000?Math.round(ms)+' ms':(ms<60000?(ms/1000).toFixed(ms<10000?1:0)+' s':(ms/60000).toFixed(1)+' m'));
const fmtGB=g=>g==null?'—':(g>=10?g.toFixed(0):g.toFixed(1));
const fmtPct=p=>p==null?'—':(p>=10||p===0?p.toFixed(0):p.toFixed(1))+'%';
function dur(s){s=Math.max(0,Math.round(s));if(s<60)return s+'s';const m=Math.floor(s/60);if(m<60)return m+'m '+String(s%60).padStart(2,'0')+'s';const h=Math.floor(m/60);if(h<48)return h+'h '+String(m%60).padStart(2,'0')+'m';return Math.floor(h/24)+'d'}
function ago(ts){if(!ts)return '—';return dur(Date.now()/1000-ts)+' ago'}
function hhmm(ts){const d=new Date(ts*1000);return d.toLocaleTimeString([],{hour:'2-digit',minute:'2-digit',second:'2-digit',hour12:false})}
function errCls(p){return p==null?'muted':(p>=20?'bad':(p>=5?'warn':'good'))}
function setHTML(el,html){if(el&&el._h!==html){el.innerHTML=html;el._h=html}}

/* ---------- sparkline (inline SVG, no deps) ---------- */
function spark(vals,color,opts){
  opts=opts||{};const w=opts.w||120,h=opts.h||32,max=opts.max!=null?opts.max:Math.max(1,...vals.filter(v=>v!=null));
  if(!vals.length)return '';
  const step=vals.length>1?w/(vals.length-1):w;
  const pts=vals.map((v,i)=>[i*step,h-2-((v||0)/max)*(h-4)]);
  const d=pts.map((p,i)=>(i?'L':'M')+p[0].toFixed(1)+' '+p[1].toFixed(1)).join(' ');
  const id='g'+Math.random().toString(36).slice(2,8);
  return `<svg class="spark" viewBox="0 0 ${w} ${h}" preserveAspectRatio="none"><defs><linearGradient id="${id}" x1="0" x2="0" y1="0" y2="1"><stop offset="0" stop-color="${color}" stop-opacity=".35"/><stop offset="1" stop-color="${color}" stop-opacity="0"/></linearGradient></defs><path d="${d} L${w} ${h} L0 ${h} Z" fill="url(#${id})"/><path d="${d}" fill="none" stroke="${color}" stroke-width="1.6" vector-effect="non-scaling-stroke" stroke-linejoin="round"/></svg>`;
}
function bin(arr,n){ // downsample to n buckets (max)
  if(arr.length<=n)return arr.slice();const out=[],k=arr.length/n;
  for(let i=0;i<n;i++){const s=arr.slice(Math.floor(i*k),Math.floor((i+1)*k));out.push(s.length?Math.max(...s):0)}return out;
}

/* ---------- state ---------- */
let OV=null,HIST={},lastOk=0,timer=null,tab='overview';
const charts={};

/* ---------- KPIs ---------- */
function kpi(k,v,s,sp,cls){return `<div class="card kpi"><div class="k">${k}</div><div class="v ${cls||''}">${v}</div><div class="s">${s||'&nbsp;'}</div>${sp||'<div class="nospark"></div>'}</div>`}
function renderKPIs(d){
  const st=d.stats||{},f=st.fleet||{},td=st.today||{},tr=st.trend_30m_24h||{},pm=st.per_minute_60m||{};
  const hosts=d.hosts||[];
  const infl=hosts.reduce((a,h)=>a+(h.inflight||0),0),slots=hosts.reduce((a,h)=>a+(h.slots||0),0);
  const q=d.queue||{},w=q.wait_s_last_500||{};
  const B=css('--blue'),R=css('--red'),P=css('--purple'),G=css('--green'),A=css('--amber'),C=css('--cyan');
  const errTrend=(tr.requests||[]).map((n,i)=>n?100*(tr.errors[i]||0)/n:0);
  const html=[
    kpi('Requests today',fmtN(f.requests_today),`${fmtN(f.requests_24h)} in 24 h · ${fmtN(f.requests_60m)} last hour`,spark(tr.requests||[],B)),
    kpi('Throughput',(f.rpm_15m??0).toFixed(1)+'<small>req/min</small>',`${fmtN(f.requests_15m)} requests in 15 min`,spark(pm.requests||[],C)),
    kpi('Error rate · 15 m',fmtPct(f.err_pct_15m),`24 h: ${fmtPct(f.err_pct_24h)} · ${fmtN(f.errors_today)} errors today`,spark(errTrend,R,{max:100}),errCls(f.err_pct_15m)),
    kpi('Slots busy',`${infl}<small>/ ${slots}</small>`,`queue ${q.depth||0} · ${q.clients_waiting||0} client(s) waiting`,'',infl>=slots&&slots?'warn':''),
    kpi('Queue wait p95',w.p95!=null?fmtMs(w.p95*1000):'—',`p50 ${w.p50!=null?fmtMs(w.p50*1000):'—'} · ${w.samples||0} samples`,''),
    kpi('Shed today',fmtN(td.sheds),`${fmtN(td.refused||0)} refused · 503 busy`,spark(tr.sheds||[],P),td.sheds?'':'good'),
    kpi('Failovers today',fmtN(td.failovers),`${fmtN(td.circuit_opens)} circuit open(s)`,'',td.circuit_opens?'warn':''),
    kpi('Yields today',fmtN(td.yields),`watchdog restarts: ${st.watchdog_restarts_today==null?'n/a':st.watchdog_restarts_today}`,'',(st.watchdog_restarts_today||0)>0?'warn':''),
  ].join('');
  setHTML($('#kpis'),html);
}

/* ---------- hosts ---------- */
function hostState(h){
  if(!h.online&&h.state!=='down')return {cls:'p-dim',txt:'OFFLINE',card:'st-off'};
  if(h.state==='down')return {cls:'p-bad',txt:'CIRCUIT OPEN',card:'st-bad'};
  if(h.yielded)return {cls:'p-warn',txt:'YIELDED',card:'st-warn'};
  if(h.state==='half_open')return {cls:'p-warn',txt:'HALF-OPEN',card:'st-warn'};
  if(h.route===false)return {cls:'p-dim',txt:'NO ROUTE',card:''};
  if((h.inflight||0)>=(h.slots||1))return {cls:'p-info',txt:'SATURATED',card:''};
  return {cls:'p-ok',txt:'UP',card:''};
}
function gpuBlock(h,g){
  const used=g.memory_used_mb/1024,tot=g.memory_total_mb/1024,mp=tot?100*used/tot:0,u=g.utilization_pct||0;
  const t=g.temperature_c,tc=t>=85?'bad':(t>=75?'warn':'');
  const pw=g.power_w!=null?`<span>${Math.round(g.power_w)} W${g.power_limit_w?'/'+Math.round(g.power_limit_w):''}</span>`:'';
  const key=`${h.name}·GPU${g.index}`,s=HIST[key];
  const sp=s&&s.u&&s.u.length>3?spark(bin(s.u,60),css('--cyan'),{w:300,h:30,max:100}):'';
  return `<div class="gpu"><div class="gt"><span class="gn" title="${esc(g.name)}">${esc(String(g.name||'GPU').replace(/^NVIDIA (GeForce )?/,''))}</span><span class="tag">GPU${g.index}</span>
    <span class="x"><span class="${tc}">${t!=null?Math.round(t)+'°C':''}</span>${pw}</span></div>
    <div class="meter"><span class="l">VRAM</span><div class="bar"><i class="${mp>95?'f-hot':'f-mem'}" style="width:${mp.toFixed(1)}%"></i></div><span class="vv num">${used.toFixed(1)} / ${tot.toFixed(0)} GB</span></div>
    <div class="meter"><span class="l">Util</span><div class="bar"><i class="f-util" style="width:${u}%"></i></div><span class="vv num">${Math.round(u)}%</span></div>${sp}</div>`;
}
function loadedBlock(h){
  const L=h.loaded;
  if(L==null)return `<div class="empty">/api/ps unavailable</div>`;
  if(!L.length)return `<div class="empty">No models resident — next request cold-loads</div>`;
  return `<div class="lm">`+L.map(m=>{
    const gp=m.gpu_pct==null?100:m.gpu_pct,spill=gp<99.5;
    const exp=m.expires_at?Date.parse(m.expires_at)/1000:null;
    return `<div class="lmr ${spill?'spill':''}"><span class="n" title="${esc(m.name)}">${esc(m.name)}</span>
      <span class="m num">${fmtGB(m.size_gb)} GB${m.context_length?' · '+Math.round(m.context_length/1024)+'k ctx':''}</span>
      <div class="split"><span class="${spill?'bad':'good'}" style="font-weight:700;min-width:64px">${spill?'CPU '+(100-gp).toFixed(0)+'%':'100% GPU'}</span>
      <div class="bar"><i class="gpuf" style="width:${gp}%"></i>${spill?`<i class="cpuf" style="width:${100-gp}%"></i>`:''}</div>
      <span class="num" ${exp?`data-until="${exp}" data-prefix="unload in "`:''}>${exp?'unload in '+dur(exp-Date.now()/1000):'pinned'}</span></div></div>`}).join('')+`</div>`;
}
function hostCard(h,hs){
  const S=hostState(h),p=h.perf||{},q=h.queue||{},bp=q.by_priority||{};
  const tags=[];
  if(h.is_self)tags.push('<span class="pill nodot p-info">this front</span>');
  if(h.secondary)tags.push('<span class="pill nodot p-dim">secondary</span>');
  if(h.mode==='push')tags.push('<span class="pill nodot p-vio">push</span>');
  if(h.max_model_gb)tags.push(`<span class="pill nodot p-dim">≤ ${h.max_model_gb} GB models</span>`);
  if(h.leased)tags.push('<span class="pill nodot p-warn">leased</span>');
  let banner='';
  if(h.yielded)banner=`<div class="banner warn"><b>Yielded to the user</b> — back in <b class="num" data-until="${h.yield_until}">${dur(h.yield_until-Date.now()/1000)}</b>${h.yield_reason?'<br>'+esc(h.yield_reason):''}</div>`;
  else if(h.state==='down')banner=`<div class="banner bad"><b>Circuit open</b>${h.retry_in_s!=null?` — trial in <b class="num" data-until="${Date.now()/1000+h.retry_in_s}">${dur(h.retry_in_s)}</b>`:''}${h.opened_by_timeout?' · opened by timeout':''}<br>${esc(h.last_error||'')}</div>`;
  else if(h.state==='half_open')banner=`<div class="banner warn"><b>Half-open</b> — next request is a trial · ${esc(h.last_error||'')}</div>`;
  else if(!h.online)banner=`<div class="banner bad"><b>Not reporting</b> — last sample ${h.last_seen_s_ago!=null?dur(h.last_seen_s_ago)+' ago':'never'}</div>`;
  const gpus=(h.gpus||[]).map(g=>gpuBlock(h,g)).join('')||'<div class="empty">no GPU sample</div>';
  const slots=h.slots||0,inf=h.inflight||0;
  const sl=Array.from({length:Math.max(slots,inf)},(_,i)=>`<i class="${i<inf?(inf>=slots?'full':'on'):''}"></i>`).join('');
  const pri=['interactive','normal','background'].map(k=>bp[k]?`<span class="pill nodot ${k==='interactive'?'p-info':k==='normal'?'p-dim':'p-vio'}">${k} ${bp[k]}</span>`:'').join('');
  const er=hs&&hs.err_pct_15m;
  return `<div class="card host ${S.card}" data-host="${esc(h.name)}">
    <div class="hh"><div style="min-width:0"><div class="nm">${esc(h.name)}</div><div class="ad mono">${esc(String(h.url||'').replace(/^https?:\/\//,''))}</div><div class="tags">${tags.join('')}</div></div>
      <div class="right"><span class="pill ${S.cls}">${S.txt}</span><span class="muted" style="font-size:.68rem">since ${esc(String(h.state_since||'').slice(11,16))}</span></div></div>
    ${banner}
    ${gpus}
    <div class="stats3">
      <div class="st"><div class="k">Slots</div><div class="v num">${inf}<small> / ${slots}</small></div><div class="slots">${sl}</div></div>
      <div class="st"><div class="k">Queued</div><div class="v num">${q.depth||0}${q.oldest_wait_s?`<small> · ${dur(q.oldest_wait_s)}</small>`:''}</div></div>
      <div class="st"><div class="k">TTFT p50</div><div class="v num">${fmtMs(p.ttft_p50_ms)}</div></div>
      <div class="st"><div class="k">tok/s p50</div><div class="v num">${p.tok_s_p50!=null?p.tok_s_p50.toFixed(0):'—'}</div></div>
    </div>
    ${pri?`<div class="qchips">waiting: ${pri}</div>`:''}
    <div>${loadedBlock(h)}</div>
    <div class="hfoot"><span>15 m <b class="num">${hs?hs.n15:0}</b> req · <b class="${errCls(er)} num">${fmtPct(er)}</b> err</span>
      <span>24 h <b class="num">${hs?fmtN(hs.n24):0}</b> · <b class="${errCls(hs&&hs.err_pct_24h)} num">${fmtPct(hs&&hs.err_pct_24h)}</b></span>
      <span>TTFT p95 <b class="num">${fmtMs(p.ttft_p95_ms)}</b></span>
      <span>probe <b class="num">${h.probe_ms!=null?Math.round(h.probe_ms)+' ms':'—'}</b></span>
      <span>${h.models_count||0} models</span>
      ${h.last_error&&h.state==='up'?`<span title="${esc(h.last_error)}" style="max-width:100%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">last error: ${esc(h.last_error)}</span>`:''}</div>
  </div>`;
}
function renderHosts(d){
  const wrap=$('#hosts'),hs=(d.stats&&d.stats.hosts)||{};
  const hosts=(d.hosts||[]).slice().sort((a,b)=>(b.is_self-a.is_self)||String(a.name).localeCompare(b.name));
  const seen=new Set();
  for(const h of hosts){
    seen.add(h.name);
    let el=wrap.querySelector(`[data-slot="${CSS.escape(h.name)}"]`);
    if(!el){el=document.createElement('div');el.dataset.slot=h.name;el.style.display='contents';wrap.appendChild(el)}
    setHTML(el,hostCard(h,hs[h.name]));
  }
  wrap.querySelectorAll('[data-slot]').forEach(el=>{if(!seen.has(el.dataset.slot))el.remove()});
  const lr=d.stats&&d.stats.last_route;
  $('#hostsnote').textContent=lr?`last routed: ${lr.model||''} → ${lr.host} · ${ago(lr.ts)}`:'';
}

/* ---------- queue + charts ---------- */
function renderQueue(d){
  const q=d.queue||{},c=q.counters||{},w=q.wait_s_last_500||{},l=q.limits||{};
  const tot=(c.admitted_direct||0)+(c.admitted_after_queue||0);
  setHTML($('#qpill'),`<span class="pill ${q.depth?'p-warn':'p-ok'}">${q.depth||0} queued</span>`);
  const st=(k,v,s)=>`<div class="st"><div class="k">${k}</div><div class="v num">${v}${s?`<small> ${s}</small>`:''}</div></div>`;
  setHTML($('#qstats'),[
    st('Admitted',fmtN(tot),tot?`${Math.round(100*(c.admitted_after_queue||0)/tot)}% waited`:''),
    st('Shed',fmtN((c.shed_queue_full||0)+(c.shed_wait_timeout||0)),`full ${c.shed_queue_full||0} · timeout ${c.shed_wait_timeout||0}`),
    st('Wait p50 / p95',w.p50!=null?`${w.p50.toFixed(1)}s / ${w.p95.toFixed(1)}s`:'—',''),
    st('Abandoned',fmtN(c.abandoned_by_client||0),`limit ${l.max_total||'?'} · ${l.max_per_client||'?'}/client`),
  ].join(''));
}
function chartBase(){
  const mut=css('--mut'),line=css('--line');
  return {responsive:true,maintainAspectRatio:false,animation:false,
    interaction:{mode:'index',intersect:false},
    plugins:{legend:{display:false},tooltip:{backgroundColor:css('--card2'),titleColor:css('--fg'),bodyColor:css('--fg2'),borderColor:line,borderWidth:1,padding:9,cornerRadius:8}},
    scales:{x:{grid:{display:false},ticks:{color:mut,font:{size:10},maxRotation:0,autoSkip:true,maxTicksLimit:8},border:{color:line}},
            y:{beginAtZero:true,grid:{color:line},ticks:{color:mut,font:{size:10},precision:0},border:{display:false}}}};
}
function renderTraffic(d){
  if(!window.Chart)return;
  const tr=(d.stats||{}).trend_30m_24h;if(!tr)return;
  const n=tr.requests.length,now=Date.now();
  const labels=tr.requests.map((_,i)=>{const t=new Date(now-(n-1-i)*1800e3);return t.toLocaleTimeString([],{hour:'2-digit',minute:'2-digit',hour12:false})});
  const ok=tr.requests.map((v,i)=>v-(tr.errors[i]||0));
  const ds=[{label:'ok',data:ok,backgroundColor:css('--blue'),stack:'r',borderRadius:3,maxBarThickness:14},
            {label:'errors',data:tr.errors,backgroundColor:css('--red'),stack:'r',borderRadius:3,maxBarThickness:14},
            {label:'shed (503 busy)',data:tr.sheds,backgroundColor:css('--purple')+'99',stack:'s',borderRadius:3,maxBarThickness:14}];
  if(!charts.traffic){const o=chartBase();o.scales.x.stacked=true;o.scales.y.stacked=true;
    charts.traffic=new Chart($('#c-traffic'),{type:'bar',data:{labels,datasets:ds},options:o})}
  else{charts.traffic.data.labels=labels;charts.traffic.data.datasets.forEach((x,i)=>x.data=ds[i].data);charts.traffic.update('none')}
  const pm=(d.stats||{}).per_minute_60m;if(!pm)return;
  const ml=pm.requests.map((_,i)=>i===59?'now':((59-i)%15===0?`-${59-i}m`:''));
  const mds=[{label:'requests/min',data:pm.requests,borderColor:css('--cyan'),backgroundColor:css('--cyan')+'22',fill:true,tension:.35,pointRadius:0,borderWidth:1.8},
             {label:'errors/min',data:pm.errors,borderColor:css('--red'),backgroundColor:'transparent',tension:.35,pointRadius:0,borderWidth:1.4,borderDash:[4,3]}];
  if(!charts.minute){const o=chartBase();o.scales.x.ticks.autoSkip=false;
    charts.minute=new Chart($('#c-minute'),{type:'line',data:{labels:ml,datasets:mds},options:o})}
  else{charts.minute.data.labels=ml;charts.minute.data.datasets.forEach((x,i)=>x.data=mds[i].data);charts.minute.update('none')}
}
function renderGpuChart(){
  if(!window.Chart)return;
  const pal=PAL(),keys=Object.keys(HIST).sort(),ds=[];
  keys.forEach((k,i)=>{const s=HIST[k],c=pal[i%pal.length];
    const pts=(arr)=>{const out=[];for(let j=0;j<s.t.length;j++){if(j&&s.t[j]-s.t[j-1]>20000)out.push({x:s.t[j-1]+1,y:null});out.push({x:s.t[j],y:arr[j]})}return out};
    ds.push({label:k+' VRAM',data:pts(s.v),yAxisID:'y',borderColor:c,borderWidth:1.8,pointRadius:0,tension:.25,spanGaps:false});
    ds.push({label:k+' util',data:pts(s.u||[]),yAxisID:'y1',borderColor:c,borderWidth:1.1,borderDash:[4,3],pointRadius:0,tension:.2,spanGaps:false});
  });
  if(!charts.gpu){const o=chartBase();o.parsing=false;o.interaction={mode:'nearest',axis:'x',intersect:false};
    o.plugins.legend={display:true,position:'bottom',labels:{color:css('--mut'),boxWidth:8,boxHeight:8,font:{size:10},filter:it=>it.text.endsWith('VRAM')}};
    o.plugins.tooltip.callbacks={label:c=>` ${c.dataset.label}: ${c.parsed.y}${c.dataset.yAxisID==='y1'?'%':' GB'}`};
    o.scales.x={type:'linear',grid:{display:false},border:{color:css('--line')},ticks:{color:css('--mut'),font:{size:10},maxTicksLimit:6,callback:v=>new Date(v).toLocaleTimeString([],{hour:'2-digit',minute:'2-digit',hour12:false})}};
    o.scales.y.ticks.callback=v=>v+'G';
    o.scales.y1={position:'right',beginAtZero:true,max:100,grid:{drawOnChartArea:false},border:{display:false},ticks:{color:css('--mut'),font:{size:10},callback:v=>v+'%'}};
    charts.gpu=new Chart($('#c-gpu'),{type:'line',data:{datasets:ds},options:o})}
  else{charts.gpu.data.datasets=ds;charts.gpu.update('none')}
}

/* ---------- events ---------- */
const CATS={yield:['Yield','p-warn'],resume:['Resume','p-ok'],unload:['Unload','p-dim'],failover:['Failover','p-warn'],
  circuit_open:['Circuit open','p-bad'],circuit_close:['Circuit closed','p-ok'],circuit:['Circuit','p-warn'],
  shed:['Shed','p-vio'],refused:['Refused','p-vio'],error:['Error','p-bad'],lease:['GPU lease','p-info'],stats:['Stats','p-dim'],request:['Request','p-dim']};
function evRow(e,compact){
  const [lbl,cls]=CATS[e.cat]||[e.cat,'p-dim'];
  const st=e.status!=null?`<span class="code ${e.status==499?'c499':''}" style="${e.status>=200&&e.status<300?'background:transparent;color:var(--mut)':''}">${e.status}</span>`:'';
  const host=e.host||(String(e.why||'').match(/https?:\/\/[\d.]+:\d+/)||[''])[0].replace(/^https?:\/\//,'');
  if(compact)return `<tr><td class="num muted" style="white-space:nowrap">${hhmm(e.ts)}</td><td><span class="pill ${cls}">${lbl}</span></td><td class="why">${esc(host?host+' · ':'')}${esc(e.model?e.model+' · ':'')}${esc(e.why||'')} ${st}</td></tr>`;
  return `<tr><td class="num" style="white-space:nowrap">${hhmm(e.ts)}<span class="sub">${ago(e.ts)}</span></td><td><span class="pill ${cls}">${lbl}</span></td>
    <td style="white-space:nowrap">${esc(host||'—')}</td><td class="hide-sm" style="white-space:nowrap">${esc(e.model||'—')}</td>
    <td class="why">${esc(e.why||e.path||'')}${e.duration_ms!=null?` <span class="muted">· ${fmtMs(e.duration_ms)}</span>`:''}</td><td class="r hide-sm">${st||'<span class="muted">—</span>'}</td></tr>`;
}
async function loadMiniEvents(){
  try{const d=await (await fetch('/gpu/feed?hours=24&limit=8')).json();
    setHTML($('#miniev'),(d.events||[]).length?`<div class="tbl-wrap"><table><tbody>${d.events.map(e=>evRow(e,true)).join('')}</tbody></table></div>`:'<div class="empty">No yields, failovers, circuit changes, sheds or errors in 24 h.</div>');
  }catch(e){}
}
const EVSEL=new Set(['yield','failover','circuit','shed','error','lease']);
function renderEvCats(){
  const names={yield:'Yield / resume',failover:'Failover',circuit:'Circuit',shed:'Shed / refused',error:'Errors',lease:'GPU lease',request:'Requests'};
  $('#evcats').innerHTML=Object.keys(names).map(k=>`<button class="chipbtn ${EVSEL.has(k)?'on':''}" data-c="${k}">${names[k]}</button>`).join('');
  $('#evcats').querySelectorAll('button').forEach(b=>b.onclick=()=>{const c=b.dataset.c;EVSEL.has(c)?EVSEL.delete(c):EVSEL.add(c);if(!EVSEL.size)EVSEL.add(c);renderEvCats();loadEvents()});
}
let evT=null;
async function loadEvents(){
  const p=new URLSearchParams({cats:[...EVSEL].join(','),hours:$('#evhours').value,limit:'200',q:$('#evq').value});
  try{const d=await (await fetch('/gpu/feed?'+p)).json();
    setHTML($('#et tbody'),(d.events||[]).map(e=>evRow(e,false)).join('')||'<tr><td colspan="6" class="empty">No matching events.</td></tr>');
    $('#evnote').textContent=`${(d.events||[]).length} event(s)${(d.events||[]).length>=200?' (newest 200)':''}`;
  }catch(e){}
}

/* ---------- models ---------- */
let msort={k:'n24',asc:false};
function renderModels(){
  if(!OV)return;
  const st=OV.stats||{},q=$('#msearch').value.toLowerCase().trim(),act=$('#mactive').checked;
  let rows=(st.models||[]).filter(m=>(!q||m.model.toLowerCase().includes(q))&&(!act||m.n24>0));
  const k=msort.k;rows.sort((a,b)=>{const x=a[k]??-1,y=b[k]??-1;return (typeof x==='string'?x.localeCompare(y):x-y)*(msort.asc?1:-1)});
  const known=new Set((OV.hosts||[]).map(h=>h.name));
  setHTML($('#mt tbody'),rows.map(m=>{
    const codes=Object.entries(m.codes24||{}).sort((a,b)=>b[1]-a[1]).map(([c,n])=>`<span class="code ${c==='499'?'c499':''}" title="${c==='cut'?'stream cut before completion':c==='proxy'?'proxy failure, no status':'HTTP '+c}">${c} × ${n}</span>`).join('')+(m.shed24?`<span class="code cshed" title="503 fleet busy (shed before routing)">shed × ${m.shed24}</span>`:'');
    const hosts=Object.entries(m.hosts||{}).map(([h,n])=>`<span class="tag" ${known.has(h)?'':'style="opacity:.6"'}>${esc(String(h).replace(/^https?:\/\//,''))} ${n}</span>`).join('');
    const p50=m.lat_p50_ms_15m??m.lat_p50_ms_24h,p95=m.lat_p95_ms_15m??m.lat_p95_ms_24h,w=m.lat_p50_ms_15m!=null?'15 m':'24 h';
    return `<tr><td><b>${esc(m.model)}</b></td><td class="r num">${m.rpm_15m.toFixed(2)}</td>
      <td class="r num">${m.n15} <span class="muted">· ${fmtN(m.n24)}</span></td>
      <td class="r num"><span class="${errCls(m.err_pct_15m)}">${fmtPct(m.err_pct_15m)}</span> <span class="muted">·</span> <span class="${errCls(m.err_pct_24h)}">${fmtPct(m.err_pct_24h)}</span></td>
      <td><div class="codes">${codes||'<span class="muted">—</span>'}</div></td>
      <td class="r num">${fmtMs(p50)} <span class="muted">· ${fmtMs(p95)}</span><span class="sub">${p50!=null?w:''}</span></td>
      <td class="hide-sm"><div class="hostchips">${hosts}</div></td><td class="r num muted hide-sm" style="white-space:nowrap">${m.last_ts?ago(m.last_ts):'—'}</td></tr>`}).join('')||'<tr><td colspan="8" class="empty">No model traffic matches.</td></tr>');
  loadRouterStats().then(renderMatrix);
  $('#mnote').textContent=`${rows.length} model(s) · stats computed in ${st.compute_ms??'?'} ms, cached 15 s`;
  document.querySelectorAll('#mt th.sortable').forEach(th=>{th.classList.toggle('sorted',th.dataset.k===msort.k);th.classList.toggle('asc',th.dataset.k===msort.k&&msort.asc)});
}
/* model x host success matrix: events-table view, merged with the router's own
   per-(model,host) stats (/gpu/stats/models, owned by the routing code) when that endpoint exists. */
let RS=null,rsAt=0;
async function loadRouterStats(){
  if(Date.now()-rsAt<20000)return;rsAt=Date.now();
  try{const r=await fetch('/gpu/stats/models',{cache:'no-store'});RS=r.ok?await r.json():null}catch(e){RS=null}
}
function routerCells(){ // tolerant reader: list of rows, {rows|models|stats:[...]}, or {model:{host:{...}}}
  const out={};if(!RS)return out;
  const put=(m,h,v)=>{if(m&&h&&v&&typeof v==='object')out[mk(m)+'|'+h]=v};
  let rows=Array.isArray(RS)?RS:(RS.rows||RS.stats||RS.models||RS.pairs);
  if(Array.isArray(rows))rows.forEach(r=>put(r.model,r.host||r.host_name||r.name,r));
  else{const obj=(rows&&typeof rows==='object')?rows:RS;
    for(const [m,hs] of Object.entries(obj))if(hs&&typeof hs==='object')for(const [h,v] of Object.entries(hs))put(m,h,v)}
  return out;
}
function mk(n){n=String(n||'').trim().replace(/-ctx\d+k$/,'');return n.includes(':')?n:n+':latest'}
const hostLabel=(OV0,h)=>{const x=(OV0.hosts||[]).find(z=>z.url===h||z.name===h);return x?x.name:String(h).replace(/^https?:\/\//,'')};
function renderMatrix(){
  if(!OV)return;
  const cells=((OV.stats||{}).matrix_24h)||[],rc=routerCells(),q=$('#msearch').value.toLowerCase().trim();
  const known=(OV.hosts||[]).map(h=>h.name);
  const byM={};cells.forEach(c=>{(byM[c.model]=byM[c.model]||{})[c.host]=c});
  for(const [k,v] of Object.entries(rc)){const [m,h0]=k.split('|'),h=hostLabel(OV,h0);(byM[m]=byM[m]||{});byM[m][h]=Object.assign({model:m,host:h,n:0,ok:0},byM[m][h]||{},{router:v})}
  const hosts=[...known,...new Set(Object.values(byM).flatMap(o=>Object.keys(o)).filter(h=>!known.includes(h)&&/[a-z]/i.test(h)&&!h.includes('127.0.0.1')))];
  const models=Object.keys(byM).filter(m=>!q||m.toLowerCase().includes(q))
    .sort((a,b)=>Object.values(byM[b]).reduce((s,c)=>s+c.n,0)-Object.values(byM[a]).reduce((s,c)=>s+c.n,0));
  $('#mx thead').innerHTML='<tr><th>Model</th>'+hosts.map(h=>`<th>${esc(h)}</th>`).join('')+'</tr>';
  setHTML($('#mx tbody'),models.map(m=>'<tr><td><b>'+esc(m)+'</b></td>'+hosts.map(h=>{
    const c=byM[m][h];if(!c)return '<td class="cell"><div class="hm none">—</div></td>';
    const r=c.router||{};
    const rn=r.requests??r.n??r.count??r.total;
    // router success_rate is a 0..1 fraction (time-decayed); *_pct fields are percentages
    const useR=rn>0&&r.success_rate!=null;
    const sr=useR?r.success_rate*100:(c.n?c.success_pct:null);
    const n=c.n||rn||0;
    const ttft=r.ttft_ms_median??r.ttft_p50_ms??null;
    const dem=!!(r.demoted||r.demote||r.penalized||r.penalised||(r.state&&/demot|penal/.test(r.state)));
    const cls=(useR?rn:c.n)<5||sr==null?'n':(sr>=95?'g':(sr>=80?'a':'r'));
    return `<td class="cell"><div class="hm ${cls} ${dem?'dem':''}" title="${esc(m)} on ${esc(h)}: ${c.ok}/${c.n} ok in 24 h (events log)${c.n1h?`; last hour ${c.ok1h}/${c.n1h}`:''}${rn!=null?`; router: ${rn} samples`:''}${dem?'; router is demoting this host for this model'+(r.next_probe_s!=null?' (recovery probe in '+r.next_probe_s+'s)':''):''}${r.last_fail_why?'; last failure: '+esc(r.last_fail_why):''}${r.tok_s_median!=null?'; '+Math.round(r.tok_s_median)+' tok/s':''}">
      <b class="num">${sr==null?'—':fmtPct(sr)}</b>${dem?' <span class="bad" style="font-weight:800">⬇ demoted</span>':''}
      <span class="sub num">n=${fmtN(n)}${ttft!=null?' · TTFT '+fmtMs(ttft):''}${c.lat_p50_ms!=null?' · p50 '+fmtMs(c.lat_p50_ms):''}</span></div></td>`}).join('')+'</tr>').join('')||`<tr><td class="empty">No traffic in 24 h.</td></tr>`);
  $('#mxnote').textContent=RS?'Success rate (time-decayed, 2 h half-life), TTFT and demotion come from the router (/gpu/stats/models); pairs it has not seen fall back to the events log. p50 = full request time of ok requests.'
    :'From the events log (request + error rows, 24 h). Per-pair TTFT and demotion appear once the router exposes /gpu/stats/models. p50 = full request time of ok requests.';
}
document.querySelectorAll('#mt th.sortable').forEach(th=>th.onclick=()=>{const k=th.dataset.k;msort=msort.k===k?{k,asc:!msort.asc}:{k,asc:k==='model'};renderModels()});
let CAT=null;
async function loadCatalog(){
  try{CAT=await (await fetch('/gpu/models')).json()}catch(e){return}
  const sel=$('#chost'),cur=sel.value;
  sel.innerHTML='<option value="">All machines</option>'+(CAT.hosts||[]).map(h=>`<option>${esc(h.name)}</option>`).join('');sel.value=cur;
  renderCatalog();
}
function renderCatalog(){
  if(!CAT)return;const q=$('#csearch').value.toLowerCase(),hf=$('#chost').value,rows=[];
  (CAT.hosts||[]).forEach(h=>(h.models||[]).forEach(m=>{if((!hf||h.name===hf)&&(!q||m.name.toLowerCase().includes(q)))rows.push({h,m})}));
  $('#ct tbody').innerHTML=rows.map(({h,m},i)=>`<tr><td><span class="tag">${esc(h.name)}</span></td><td><b>${esc(m.name)}</b></td>
    <td class="hide-sm muted">${esc(m.params||'?')} · ${esc(m.quant||'?')} · ${esc(m.family||'')}</td><td class="r num">${m.size_gb} GB</td>
    <td class="r"><button class="btn ghost" data-i="${i}">Test</button></td></tr><tr class="hide" id="cr-${i}"><td colspan="5"><div class="mres"></div></td></tr>`).join('')||'<tr><td colspan="5" class="empty">No models.</td></tr>';
  $('#ct tbody').querySelectorAll('button[data-i]').forEach(b=>b.onclick=()=>testModel(rows[+b.dataset.i],b,+b.dataset.i));
}
async function testModel({h,m},btn,i){
  const row=$('#cr-'+i),box=row.querySelector('.mres');row.classList.remove('hide');
  btn.disabled=true;btn.textContent='…';box.className='mres';box.textContent='running '+m.name+' on '+h.name+'…';
  try{const j=await (await fetch('/gpu/test',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({host:h.url,model:m.name,prompt:$('#cprompt').value||'Reply with exactly: OK'})})).json();
    const lat=j.latency_ms!=null?fmtMs(j.latency_ms):'—';
    btn.textContent=j.ok?'OK '+lat:'Failed';btn.className='btn '+(j.ok?'ok':'err');
    box.className='mres '+(j.ok?'ok':'err');box.textContent=(j.ok?j.reply||'(empty reply)':j.error||'error')+'\n— '+lat;
  }catch(e){btn.textContent='Failed';btn.className='btn err';box.className='mres err';box.textContent=String(e)}
  finally{btn.disabled=false}
}

/* ---------- loop ---------- */
async function loadHistory(){try{const h=await (await fetch('/gpu/history')).json();HIST=h.series||{};renderGpuChart()}catch(e){}}
async function tick(){
  try{
    const r=await fetch('/gpu/overview',{cache:'no-store'});if(!r.ok)throw new Error('HTTP '+r.status);
    OV=await r.json();lastOk=Date.now();
    const p=$('#fleetpill'),s=OV.status||'?';
    p.className='pill '+(s==='ok'?'p-ok':s==='degraded'?'p-warn':'p-bad');p.textContent=`${s.toUpperCase()} · ${OV.hosts_up??'?'}/${OV.hosts_total??'?'} up`;
    if(tab==='overview'){renderKPIs(OV);renderHosts(OV);renderQueue(OV);renderTraffic(OV)}
    if(tab==='models')renderModels();
    $('#live').className='live';
  }catch(e){$('#live').className='live err';$('#livetxt').textContent='offline — retrying'}
}
function schedule(){clearTimeout(timer);timer=setTimeout(async()=>{if(!document.hidden){await tick();if(tab==='overview'&&Math.random()<.34)loadMiniEvents();if(tab==='events')loadEvents()}schedule()},5000)}
setInterval(()=>{ // 1 s: countdowns + freshness label, no network
  const now=Date.now()/1000;
  document.querySelectorAll('[data-until]').forEach(el=>{const u=+el.dataset.until;el.textContent=(el.dataset.prefix||'')+(u>now?dur(u-now):'now')});
  if(lastOk){const a=(Date.now()-lastOk)/1000;$('#livetxt').textContent=a<2?'live':'updated '+Math.round(a)+'s ago';if(a>20)$('#live').className='live stale'}
},1000);
setInterval(()=>{if(!document.hidden&&tab==='overview')loadHistory()},30000);
document.addEventListener('visibilitychange',()=>{if(!document.hidden){tick();schedule()}});
function show(t){
  tab=t;document.querySelectorAll('.tab').forEach(b=>b.classList.toggle('active',b.dataset.tab===t));
  ['overview','models','events'].forEach(x=>$('#tab-'+x).classList.toggle('hide',x!==t));
  if(t==='overview'&&OV){renderKPIs(OV);renderHosts(OV);renderQueue(OV);renderTraffic(OV);loadMiniEvents();Object.values(charts).forEach(c=>c.resize())}
  if(t==='models')renderModels();
  if(t==='events')loadEvents();
  history.replaceState(null,'','#'+t);
}
document.querySelectorAll('.tab').forEach(b=>b.onclick=()=>show(b.dataset.tab));
$('#toevents').onclick=e=>{e.preventDefault();show('events')};
$('#msearch').oninput=renderModels;$('#mactive').onchange=renderModels;
$('#csearch').oninput=renderCatalog;$('#chost').onchange=renderCatalog;
$('#catalog').addEventListener('toggle',e=>{if(e.target.open&&!CAT)loadCatalog()});
$('#evhours').onchange=loadEvents;$('#evq').oninput=()=>{clearTimeout(evT);evT=setTimeout(loadEvents,300)};
matchMedia('(prefers-color-scheme: light)').addEventListener('change',()=>{Object.values(charts).forEach(c=>c.destroy());for(const k in charts)delete charts[k];if(OV){renderTraffic(OV);renderGpuChart()}});
renderEvCats();
(async()=>{await Promise.all([tick(),loadHistory()]);if(OV&&tab==='overview')renderHosts(OV);loadMiniEvents();schedule();
  const h=location.hash.slice(1);if(['models','events'].includes(h))show(h)})();
</script>
</body></html>"""
