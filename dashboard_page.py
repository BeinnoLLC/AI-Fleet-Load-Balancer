"""Fleet dashboard page served at /gpu and /gpu/dashboard (self-contained, no build step).

Data: /gpu/overview (hosts, queue, cached stats), /gpu/history (10 min GPU series),
/gpu/feed (filtered ops events), /gpu/models + /gpu/test (catalog + smoke test).
/gpu/nodes (servers and their workers), /gpu/stats/models (router success per model x host).

Nodes tab: a SERVER is a machine (the hub, a GPU host, a site controller); a WORKER is one
routing entry of fleet_hosts.json or one PC behind a site. Routing entries are grouped into one
server by the optional fleet_hosts.json key "machine" (e.g. "machine": "vulcan" on vulcan-g0 and
vulcan-g1); without it they are grouped by the IP of their url. "gpu_index" picks the GPU a worker
owns when its machine reports several.

Rendering never replaces DOM wholesale: setHTML() morphs keyed nodes in place and relative times
are <span data-ago/data-until> text that a 1 s ticker rewrites, so polling causes no flicker.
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
.live i{width:7px;height:7px;border-radius:50%;background:var(--green);flex:none}
.live.stale i{background:var(--amber)}
.live.err i{background:var(--red)}
/* header never re-flows on refresh: fixed-width, tabular text boxes */
#livetxt{display:inline-block;width:7.5em;font-variant-numeric:tabular-nums;overflow:hidden;text-overflow:ellipsis}
#fleetpill{min-width:12.5em;justify-content:center;font-variant-numeric:tabular-nums}
.tnum{font-variant-numeric:tabular-nums}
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
.hosts{display:grid;grid-template-columns:repeat(auto-fill,minmax(360px,1fr));gap:.9rem;align-items:stretch}
.host{display:flex;flex-direction:column;gap:.8rem}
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
.bar>i{position:absolute;left:0;top:0;bottom:0;border-radius:99px}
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
.hfoot{display:flex;gap:.8rem;flex-wrap:wrap;font-size:.7rem;color:var(--mut);border-top:1px dashed var(--line);padding-top:.55rem;margin-top:auto}
.kpi{display:flex;flex-direction:column}.kpi .nospark,.kpi svg.spark{margin-top:auto!important}
.g2>.card{display:flex;flex-direction:column}
.g2>.card>.chart{flex:1 1 auto}
.hfoot b{color:var(--fg2);font-weight:600}
.empty{font-size:.78rem;color:var(--mut);padding:.4rem .1rem}
/* ---------- grids ---------- */
.g2{display:grid;grid-template-columns:minmax(0,1.6fr) minmax(0,1fr);gap:.9rem}
.chart{position:relative;height:230px}
.chart.sm{height:190px}
.qstats{display:grid;grid-template-columns:repeat(2,1fr);gap:.45rem}
.legend{display:flex;gap:.8rem;flex-wrap:wrap;font-size:.7rem;color:var(--mut)}
.legend i{display:inline-block;width:9px;height:9px;border-radius:3px;margin-right:.3rem;vertical-align:-1px}
/* ---------- GPU small multiples ---------- */
.fv{margin-bottom:.8rem}
.fvh{display:flex;justify-content:space-between;align-items:baseline;font-size:.74rem;color:var(--mut);margin-bottom:.35rem}
.fvh .k{font-weight:700;text-transform:uppercase;letter-spacing:.07em;font-size:.66rem}
.fvh b{color:var(--fg);font-size:.95rem}
.fvbar{display:flex;height:12px;border-radius:99px;background:var(--track);overflow:hidden;gap:2px}
.fvbar i{display:block;height:100%}
.fvleg{display:flex;flex-wrap:wrap;gap:.3rem .9rem;margin-top:.4rem;font-size:.7rem;color:var(--mut)}
.fvleg i,.wdot{display:inline-block;width:9px;height:9px;border-radius:3px;margin-right:.3rem;vertical-align:-1px;flex:none}
.fvleg b{color:var(--fg2)}
.gpanels{display:grid;grid-template-columns:repeat(var(--cols,2),minmax(0,1fr));gap:.6rem;align-items:stretch}
.gpanels[style*="--cols: 2"]>.gp:last-child:nth-child(odd){grid-column:1/-1}
.gp{display:flex;flex-direction:column;gap:.4rem;background:var(--card2);border:1px solid var(--line);border-radius:12px;padding:.6rem .7rem;min-width:0}
.gp.ws-user{border-color:color-mix(in srgb,var(--amber) 45%,var(--line))}
.gp.ws-circuit{border-color:color-mix(in srgb,var(--red) 45%,var(--line))}
.gp.ws-offline{opacity:.65}
.gph{display:flex;align-items:center;gap:.45rem}
.gph .pill{margin-left:auto}
.gpv{display:grid;grid-template-columns:1.5fr 1fr 1fr;gap:.4rem}
.gpv .big{font-size:1.25rem;font-weight:750;letter-spacing:-.02em}
.gpv small{color:var(--mut);font-weight:600;font-size:.72rem}
.gpv .lbl{font-size:.6rem;color:var(--mut);text-transform:uppercase;letter-spacing:.08em;font-weight:700}
.pchart{position:relative;height:92px}
.usp svg.spark{display:block;width:100%;height:26px}
.usp .nosp{height:26px}
.pchart.nochart{display:grid;place-items:center;font-size:.72rem;color:var(--mut);border:1px dashed var(--line);border-radius:8px}
.gp .wm{margin-top:auto}
.evcard{display:flex;flex-direction:column}
.evscroll{position:relative;flex:1;min-height:300px}
.evscroll>.tbl-wrap{position:absolute;inset:0;overflow:auto;margin:0}
@media (max-width:640px){.gpanels{grid-template-columns:1fr}.gpanels>.gp{grid-column:auto!important}.evscroll{min-height:0;height:340px;flex:none}}
/* ---------- list views ---------- */
.seg{display:inline-flex;gap:2px;background:var(--card);border:1px solid var(--line);border-radius:9px;padding:2px;margin-left:.6rem;text-transform:none;letter-spacing:0}
.seg button{appearance:none;border:0;background:none;color:var(--mut);font:600 .72rem/1 inherit;padding:.35rem .6rem;border-radius:7px;cursor:pointer}
.seg button.on{background:var(--card2);color:var(--fg);box-shadow:inset 0 0 0 1px var(--line2)}
.gbottom.single{grid-template-columns:1fr}
.gbottom.single .evscroll{min-height:0;height:360px;flex:none}
#hlistwrap .fv{margin-bottom:.6rem}
table.lt td{white-space:nowrap;vertical-align:middle}
table.lt td,table.lt th{padding-left:.4rem;padding-right:.4rem}
table.lt tr.wrow td{height:54px;padding-top:.3rem;padding-bottom:.3rem}
table.lt .sub{display:block;font-size:.66rem;color:var(--mut);font-weight:500;line-height:1.3}
table.lt td small{color:var(--mut);font-size:.68rem}
.ell{overflow:hidden;text-overflow:ellipsis;white-space:nowrap;min-width:0}
.wcell{display:flex;align-items:center;gap:.5rem;min-width:0}
.c-name .ell b{font-weight:700}
.lt .c-name{max-width:240px}
.lt .c-st{width:1%}.lt .c-st .sub{max-width:210px;margin-top:.2rem}
.rsn{color:var(--fg2)}.cd{color:var(--amber);font-weight:600}
.ib{display:grid;grid-template-columns:minmax(60px,1fr) auto;align-items:center;gap:.5rem;min-width:160px}
.ib .bar{height:7px}
.ib .num{font-weight:650;font-size:.78rem}
.lt svg.spark{display:block;width:90px;height:24px}
.lt .c-usp svg.spark{width:70px}
.lt .c-mod{max-width:220px}.lt .c-mod .ell{max-width:220px}
.lt .c-act{max-width:200px}.lt .c-act .ell{max-width:200px}
.lt .c-gpu .ell{max-width:140px}.lt .c-addr .ell{max-width:130px;font-size:.72rem;color:var(--mut)}
.lt tr.ws-offline td{opacity:.6}
.lt tr.ws-user td:first-child{box-shadow:inset 3px 0 0 var(--amber)}
.lt tr.ws-circuit td:first-child{box-shadow:inset 3px 0 0 var(--red)}
.lt tr.ws-busy td:first-child{box-shadow:inset 3px 0 0 var(--blue)}
#nt tr.srow td{white-space:normal;background:var(--card2);padding:.45rem .55rem;border-bottom:1px solid var(--line2)}
.sgrp{display:flex;align-items:center;gap:.55rem;flex-wrap:wrap;min-height:30px}
.sgrp .sn{font-size:.95rem}
.sgrp .sl{font-size:.64rem;font-weight:700;color:var(--purple);text-transform:uppercase;letter-spacing:.07em}
.sgrp .smeta{font-size:.7rem}
.sgrp .cnt{margin-left:auto;font-size:.7rem;color:var(--mut)}
.caret{appearance:none;border:1px solid var(--line);background:var(--card);color:var(--fg2);width:24px;height:24px;border-radius:7px;cursor:pointer;font-size:.7rem;line-height:1;padding:0}
.ico.sm{width:22px;height:22px;font-size:.7rem;border-radius:7px}
#nt td.ind{padding-left:2.2rem}
@media (max-width:760px){
  table.lt thead{display:none}
  table.lt,table.lt tbody{display:block;width:100%}
  table.lt tr.wrow{display:grid;grid-template-columns:minmax(0,1fr) auto;grid-template-areas:"name st" "vram util";gap:.2rem .6rem;padding:.5rem .4rem;border-bottom:1px solid var(--line);min-height:64px}
  table.lt tr.wrow td{display:block;height:auto;padding:0;border:0;min-width:0;max-width:none}
  table.lt td.hide-sm,table.lt .c-mod,table.lt .c-act,table.lt .c-seen{display:none!important}
  table.lt .c-name{grid-area:name}table.lt .c-st{grid-area:st;text-align:right;width:auto}
  table.lt .c-st .sub{display:none}
  table.lt .c-vram{grid-area:vram}table.lt .c-util{grid-area:util;text-align:right}
  table.lt .ml{display:inline;color:var(--mut);font-size:.68rem}
  .ib{min-width:0}
  #nt td.ind{padding-left:.9rem}
  #nt tr.wrow{margin-left:.5rem;border-left:2px solid var(--line2)}
  #nt tr.srow{display:block}#nt tr.srow td{display:block}
  .sgrp .smeta,.sgrp .sl{display:none}
  .sgrp .cnt{margin-left:0;width:100%}
  table.lt tr.wrow td.empty{grid-column:1/-1}
  table.lt tbody tr:hover td{background:none}
}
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
/* ---------- nodes: server cards -> worker cards ---------- */
.servers{display:grid;grid-template-columns:repeat(auto-fill,minmax(420px,1fr));gap:.9rem;align-items:stretch;margin-top:.9rem}
.server{display:flex;flex-direction:column;gap:.7rem}
.server.wide{grid-column:1/-1}
.sh{display:flex;align-items:center;gap:.65rem}
.sh .nm{font-size:1.12rem;font-weight:750;letter-spacing:-.01em;line-height:1.2}
.sh .sl{font-size:.7rem;font-weight:700;color:var(--purple);text-transform:uppercase;letter-spacing:.07em}
.sh .pill{margin-left:auto}
.ico{display:grid;place-items:center;width:26px;height:26px;border-radius:8px;flex:none;font-size:.8rem;color:var(--cyan);background:color-mix(in srgb,var(--cyan) 12%,transparent);border:1px solid color-mix(in srgb,var(--cyan) 25%,transparent)}
.ico.big{width:34px;height:34px;border-radius:10px;font-size:1rem;color:var(--purple);background:color-mix(in srgb,var(--purple) 13%,transparent);border-color:color-mix(in srgb,var(--purple) 28%,transparent)}
.smeta{display:flex;flex-wrap:wrap;gap:.35rem;align-items:center;font-size:.72rem;color:var(--mut)}
.smeta .dot{color:var(--dim)}
.workers{display:grid;grid-template-columns:repeat(auto-fill,minmax(250px,1fr));gap:.55rem;align-items:stretch;padding-left:.7rem;border-left:2px solid var(--line2)}
.worker{display:flex;flex-direction:column;gap:.4rem;background:var(--card2);border:1px solid var(--line);border-radius:12px;padding:.6rem .7rem;min-width:0}
.worker.ws-user{border-color:color-mix(in srgb,var(--amber) 45%,var(--line))}
.worker.ws-circuit{border-color:color-mix(in srgb,var(--red) 45%,var(--line))}
.worker.ws-busy{border-color:color-mix(in srgb,var(--blue) 45%,var(--line))}
.worker.ws-offline{opacity:.65}
.wh{display:flex;align-items:center;gap:.5rem}
.wh .pill{margin-left:auto}
.wn{font-weight:700;font-size:.9rem;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.wt{font-size:.66rem;font-weight:700;color:var(--cyan);text-transform:uppercase;letter-spacing:.06em;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.wm{display:flex;flex-wrap:wrap;gap:.25rem;font-size:.7rem}
.wf{display:flex;justify-content:space-between;gap:.5rem;flex-wrap:wrap;font-size:.68rem;color:var(--mut);margin-top:auto;border-top:1px dashed var(--line);padding-top:.35rem}
.sfoot{display:flex;gap:.9rem;flex-wrap:wrap;font-size:.72rem;color:var(--mut);border-top:1px dashed var(--line);padding-top:.5rem;margin-top:auto}
.sfoot .muted{margin-left:auto}
/* ---------- models: one row per (model, worker) ---------- */
.sr{display:inline-block;min-width:3.4em;text-align:center;font-weight:800;padding:.15rem .4rem;border-radius:6px;font-variant-numeric:tabular-nums}
.sr.g{color:var(--green);background:color-mix(in srgb,var(--green) 14%,transparent)}
.sr.a{color:var(--amber);background:color-mix(in srgb,var(--amber) 15%,transparent)}
.sr.r{color:var(--red);background:color-mix(in srgb,var(--red) 14%,transparent)}
.sr.n{color:var(--mut);background:color-mix(in srgb,var(--mut) 10%,transparent)}
.wk{font-weight:650}
#mt td{white-space:nowrap}
#mt td.p-model{white-space:normal;min-width:160px}
.ml{display:none}
@media (max-width:760px){
  .servers{grid-template-columns:1fr}
  .workers{grid-template-columns:1fr;padding-left:.5rem}
  #mt thead{display:none}
  #mt,#mt tbody{display:block;width:100%}
  #mt tr{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));grid-template-areas:"model model" "worker state" "sr n" "rpm err" "ttft tok" "lat lat" "ok fail";gap:.3rem .8rem;padding:.7rem .5rem;border-bottom:1px solid var(--line)}
  #mt td{display:block;border:0;padding:0;text-align:left!important;min-width:0!important;white-space:normal}
  #mt td.empty{grid-column:1/-1}
  #mt td.hide-sm{display:none}
  #mt .c-model{grid-area:model;font-size:.92rem}#mt .c-worker{grid-area:worker}#mt .c-state{grid-area:state;text-align:right!important}
  #mt .c-sr{grid-area:sr}#mt .c-n{grid-area:n}#mt .c-rpm{grid-area:rpm}#mt .c-err{grid-area:err}
  #mt .c-ttft{grid-area:ttft}#mt .c-tok{grid-area:tok}#mt .c-lat{grid-area:lat}#mt .c-ok{grid-area:ok}#mt .c-fail{grid-area:fail}
  #mt .ml{display:inline;color:var(--mut);font-size:.7rem;font-weight:600}
  #mt tbody tr:hover td{background:none}
}
/* ---------- toolbar ---------- */
.toolbar{display:flex;gap:.5rem;flex-wrap:wrap;align-items:center;margin-bottom:.8rem}
.chipbtn{appearance:none;border:1px solid var(--line);background:var(--card);color:var(--mut);font:600 .74rem/1 inherit;padding:.45rem .7rem;border-radius:999px;cursor:pointer;display:inline-flex;gap:.35rem;align-items:center}
.chipbtn.on{color:var(--fg);border-color:var(--line2);background:var(--card2);box-shadow:inset 0 0 0 1px color-mix(in srgb,var(--blue) 30%,transparent)}
.chipbtn .n{font-size:.66rem;color:var(--mut);font-weight:700}
select.in{max-width:220px;text-overflow:ellipsis}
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
    <span id="fleetpill" class="pill p-dim"><span id="fleetpilltxt">…</span></span>
  </div>
  <div class="hdr-right">
    <nav class="tabs" role="tablist">
      <button class="tab active" data-tab="overview">Overview</button>
      <button class="tab" data-tab="nodes">Nodes</button>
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

  <div class="section-title">Workers <span class="r muted" id="hostsnote"></span><span class="seg" data-view="overview"><button data-v="list">List</button><button data-v="cards">Cards</button></span></div>
  <div class="card" id="hlistwrap"><div id="fleetvram2" class="fv"></div>
    <div class="tbl-wrap"><table id="ht" class="lt"><thead><tr>
      <th>Worker</th><th>State</th><th>VRAM</th><th class="hide-sm">VRAM · 10 m</th><th class="r">Util</th><th class="hide-sm">Util · 10 m</th>
      <th class="r hide-sm">Temp</th><th class="r hide-sm">Slots</th><th class="r hide-sm">TTFT p50</th><th>Loaded models</th><th class="r hide-sm">15 m req</th>
    </tr></thead><tbody></tbody></table></div></div>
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
  <div class="g2 gbottom" id="gbottom" style="margin-top:.9rem">
    <div class="card" id="gpucard"><h2>GPU workers · last 10 min <span class="r muted">VRAM used vs total · util line below</span></h2>
      <div id="fleetvram" class="fv"></div>
      <div id="gpanels" class="gpanels"></div></div>
    <div class="card evcard"><h2>Recent ops events <span class="r"><a href="#" id="toevents" class="muted" style="text-decoration:none">all →</a></span></h2>
      <div class="evscroll"><div id="miniev" class="tbl-wrap"><table><tbody></tbody></table></div></div></div>
  </div>
</section>

<!-- ================= NODES ================= -->
<section id="tab-nodes" class="hide">
  <div class="kpis" id="nkpis"></div>
  <div class="toolbar" style="margin-top:.9rem">
    <select class="in" id="nsite"><option value="">All sites</option></select>
    <select class="in" id="nstate"><option value="">All states</option><option value="available">Available</option><option value="busy">In use</option><option value="user">User active</option><option value="circuit">Circuit open</option><option value="offline">Offline</option><option value="pending">Pending</option></select>
    <input class="in" id="nq" placeholder="Search name, IP, GPU, model…" style="flex:1;max-width:320px">
    <span class="muted" style="font-size:.74rem" id="nnote"></span>
    <span class="seg" data-view="nodes" style="margin-left:auto"><button data-v="list">List</button><button data-v="cards">Cards</button></span>
  </div>
  <div class="card" id="ntwrap"><div class="tbl-wrap"><table id="nt" class="lt"><thead><tr>
    <th class="sortable" data-k="name">Name</th><th class="sortable" data-k="state">Status</th><th class="hide-sm">GPU</th>
    <th class="sortable" data-k="vram">VRAM</th><th class="sortable r" data-k="util">Util</th><th class="sortable hide-sm" data-k="models">Models</th>
    <th>Activity</th><th class="sortable r" data-k="seen">Last seen</th><th class="hide-sm">Address</th>
  </tr></thead><tbody></tbody></table></div></div>
  <div class="servers" id="servers"></div>
</section>

<!-- ================= MODELS ================= -->
<section id="tab-models" class="hide">
  <div class="toolbar">
    <input class="in" id="msearch" placeholder="Search model, worker, failure…" style="flex:1;min-width:160px;max-width:300px">
    <select class="in" id="fm"><option value="">All models</option></select>
    <select class="in" id="fw"><option value="">All workers</option></select>
    <select class="in" id="fs"><option value="">All servers</option></select>
    <select class="in" id="fsite"><option value="">All sites</option></select>
    <select class="in" id="fst"><option value="">All states</option><option value="available">Available</option><option value="busy">In use</option><option value="demoted">Demoted</option><option value="circuit">Circuit open / half-open</option><option value="user">User active</option><option value="offline">Offline</option><option value="problem">Any problem</option><option value="gone">Not in fleet (history only)</option></select>
    <select class="in" id="msortsel" title="Sort"><option value="samples">most samples</option><option value="sr">success %</option><option value="rpm">req/min</option><option value="err24">errors</option><option value="ttft">TTFT</option><option value="toks">tok/s</option><option value="p50">latency</option><option value="lastOk">last ok</option><option value="lastFail">last fail</option><option value="model">model</option><option value="worker">worker</option></select>
    <label class="chipbtn" id="mactive-l"><input type="checkbox" id="mactive" checked style="margin:0"> active in 24 h</label>
    <span class="muted tnum" style="font-size:.74rem" id="mnote"></span>
  </div>
  <div class="card"><h2>Model × worker <span class="r legend"><span><i style="background:var(--green)"></i>≥ 95%</span><span><i style="background:var(--amber)"></i>80–95%</span><span><i style="background:var(--red)"></i>&lt; 80%</span><span><i style="background:var(--dim)"></i>&lt; 5 samples</span></span></h2>
    <div class="tbl-wrap"><table id="mt"><thead><tr>
      <th class="sortable" data-k="model">Model</th>
      <th class="sortable" data-k="worker">Worker</th>
      <th class="sortable hide-sm" data-k="server">Server</th>
      <th class="sortable hide-sm" data-k="site">Site</th>
      <th>State</th>
      <th class="sortable r" data-k="sr">Success</th>
      <th class="sortable r" data-k="samples">Samples</th>
      <th class="sortable r" data-k="rpm">Req/min<span class="sub">15 m</span></th>
      <th class="sortable r" data-k="err24">Errors<span class="sub">24 h · hover = codes</span></th>
      <th class="sortable r" data-k="ttft">TTFT<span class="sub">median</span></th>
      <th class="sortable r" data-k="toks">tok/s</th>
      <th class="sortable r" data-k="p50">Latency<span class="sub">p50 · p95</span></th>
      <th class="sortable r" data-k="lastOk">Last ok</th>
      <th class="sortable r" data-k="lastFail">Last fail</th>
    </tr></thead><tbody></tbody></table></div>
    <div class="muted" style="font-size:.7rem;margin-top:.5rem" id="mxnote"></div>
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
const gpuName=n=>String(n||'GPU').replace(/^NVIDIA (GeForce )?/,'');
function dur(s){s=Math.max(0,Math.round(s));if(s<60)return s+'s';const m=Math.floor(s/60);if(m<60)return m+'m '+String(s%60).padStart(2,'0')+'s';const h=Math.floor(m/60);if(h<48)return h+'h '+String(m%60).padStart(2,'0')+'m';return Math.floor(h/24)+'d'}
function ago(ts){if(!ts)return '—';return dur(Date.now()/1000-ts)+' ago'}
function hhmm(ts){const d=new Date(ts*1000);return d.toLocaleTimeString([],{hour:'2-digit',minute:'2-digit',second:'2-digit',hour12:false})}
function errCls(p){return p==null?'muted':(p>=20?'bad':(p>=5?'warn':'good'))}
/* Relative times are never baked into HTML: <span data-ago=ts> / <span data-until=ts> hold an
   absolute epoch and the 1 s ticker rewrites only their text node. That keeps every rendered
   string identical between polls unless real data changed. */
const AGO=(ts,pre)=>ts?`<span class="tnum" data-ago="${Math.round(ts)}"${pre?` data-prefix="${esc(pre)}"`:''}></span>`:'<span class="muted">—</span>';
const UNTIL=(ts,pre)=>`<span class="tnum" data-until="${Math.round(ts)}"${pre?` data-prefix="${esc(pre)}"`:''}></span>`;
function setText(el,t){const c=el.firstChild;if(c&&c.nodeType===3&&!c.nextSibling){if(c.nodeValue!==t)c.nodeValue=t}else el.textContent=t}
function liveTick(root){
  const now=Date.now()/1000;
  (root||document).querySelectorAll('[data-ago]').forEach(el=>setText(el,(el.dataset.prefix||'')+dur(now-(+el.dataset.ago))+' ago'));
  (root||document).querySelectorAll('[data-until]').forEach(el=>{const u=+el.dataset.until;setText(el,(el.dataset.prefix||'')+(u>now?dur(u-now):'now'))});
}

/* ---------- DOM morph: patch in place instead of innerHTML ---------- */
const TPL=document.createElement('template');
function setHTML(el,html){
  if(!el||el._h===html)return;
  el._h=html;TPL.innerHTML=html;morphKids(el,TPL.content);liveTick(el);
}
function morphKids(p,np){
  const nk=[...np.childNodes];
  const keyed=nk.length>0&&nk.every(n=>n.nodeType===1&&n.hasAttribute('data-k'));
  if(keyed){ // keyed children (rows, cards): reuse by key, keep order
    const old=new Map();
    [...p.childNodes].forEach(n=>{if(n.nodeType===1&&n.hasAttribute('data-k'))old.set(n.getAttribute('data-k'),n);else p.removeChild(n)});
    nk.forEach((n,i)=>{
      const k=n.getAttribute('data-k');let o=old.get(k);
      if(o&&o.nodeName===n.nodeName){old.delete(k);morphNode(o,n)}else o=document.importNode(n,true);
      if(p.childNodes[i]!==o)p.insertBefore(o,p.childNodes[i]||null);
    });
    old.forEach(o=>o.remove());
    return;
  }
  const ok=p.childNodes;
  for(let i=0;i<nk.length;i++){
    const n=nk[i],o=ok[i];
    if(!o)p.appendChild(document.importNode(n,true));
    else if(o.nodeType!==n.nodeType||o.nodeName!==n.nodeName||(o.nodeType===1&&o.getAttribute('data-k')!==n.getAttribute('data-k')))p.replaceChild(document.importNode(n,true),o);
    else morphNode(o,n);
  }
  while(ok.length>nk.length)p.removeChild(p.lastChild);
}
function morphNode(o,n){
  if(o.nodeType!==1){if(o.nodeValue!==n.nodeValue)o.nodeValue=n.nodeValue;return}
  if(o.hasAttribute('data-keep'))return; // owned by Chart.js
  for(const a of [...o.attributes])if(!n.hasAttribute(a.name))o.removeAttribute(a.name);
  for(const a of n.attributes)if(o.getAttribute(a.name)!==a.value)o.setAttribute(a.name,a.value);
  if(o.hasAttribute('data-ago')||o.hasAttribute('data-until'))return; // text owned by the ticker
  morphKids(o,n);
}

/* ---------- sparkline (inline SVG, no deps) ---------- */
function spark(vals,color,opts){
  opts=opts||{};const w=opts.w||120,h=opts.h||32,max=opts.max!=null?opts.max:Math.max(1,...vals.filter(v=>v!=null));
  if(!vals.length)return '';
  const step=vals.length>1?w/(vals.length-1):w;
  const d=vals.map((v,i)=>(i?'L':'M')+(i*step).toFixed(1)+' '+(h-2-((v||0)/max)*(h-4)).toFixed(1)).join(' ');
  const id='g'+(color+w+'x'+h).replace(/[^a-z0-9]/gi,'');  // deterministic: stable HTML between polls
  return `<svg class="spark" viewBox="0 0 ${w} ${h}" preserveAspectRatio="none"><defs><linearGradient id="${id}" x1="0" x2="0" y1="0" y2="1"><stop offset="0" stop-color="${color}" stop-opacity=".35"/><stop offset="1" stop-color="${color}" stop-opacity="0"/></linearGradient></defs><path d="${d} L${w} ${h} L0 ${h} Z" fill="url(#${id})"/><path d="${d}" fill="none" stroke="${color}" stroke-width="1.6" vector-effect="non-scaling-stroke" stroke-linejoin="round"/></svg>`;
}
function bin(arr,n){
  if(arr.length<=n)return arr.slice();const out=[],k=arr.length/n;
  for(let i=0;i<n;i++){const s=arr.slice(Math.floor(i*k),Math.floor((i+1)*k));out.push(s.length?Math.max(...s):0)}return out;
}

/* ---------- state ---------- */
let OV=null,HIST={},lastOk=0,timer=null,tab='overview';
const charts={};

/* ---------- servers & workers (shared by Nodes and Models) ---------- */
// A SERVER is a machine that routes or hosts (raider the hub, vulcan, sonic, a site controller).
// A WORKER is a unit that runs models: one routing entry of fleet_hosts.json (raider, vulcan-g0,
// vulcan-g1, sonic) or one PC behind a site. Router entries are grouped into servers by the optional
// fleet_hosts.json "machine" key, else by the IP of their url (vulcan-g0 + vulcan-g1 -> vulcan).
function ipOf(u){return String(u||'').replace(/^\w+:\/\//,'').split('/')[0].replace(/:\d+$/,'')}
function isTunnel(h){return !!(h.tunnel||/\.tunnel\.fleet/.test(h.url||''))}
function serverKey(h){return h.machine||(isTunnel(h)?'site:'+h.name:ipOf(h.url)||h.name)}
function commonName(names){
  if(names.length===1)return names[0];
  let p=names[0];for(const n of names)while(!n.startsWith(p))p=p.slice(0,-1);
  p=p.replace(/[-_.]+[a-z]?$/i,'').replace(/[-_.]+$/,'');
  return p.length>=2?p:null;
}
function groupServers(hosts){
  const by={};
  hosts.forEach(h=>(by[serverKey(h)]=by[serverKey(h)]||[]).push(h));
  return Object.entries(by).map(([k,hs])=>({key:k,hosts:hs,name:hs[0].machine||commonName(hs.map(h=>h.name))||ipOf(hs[0].url),
    ip:ipOf(hs[0].url),site:isTunnel(hs[0])?hs[0].name:'home',
    role:hs.some(h=>h.is_self)?'hub':(hs.some(h=>h.mode==='push')?'push':'peer')}));
}
function serverOfHost(name){
  if(!OV)return name;const hs=OV.hosts||[];const h=hs.find(x=>x.name===name);if(!h)return name;
  const g=groupServers(hs).find(s=>s.hosts.includes(h));return g?g.name:name;
}
function workerGpus(h){
  const g=h.gpus||[];
  if(h.gpu_index!=null&&g.length>1){const f=g.filter(x=>x.index===h.gpu_index);return f.length?f:g}
  return g;
}
function workerState(h){ // {key,cls,txt}
  if(h.kind==='pc'){
    if(h.status==='pending')return {key:'pending',cls:'p-warn',txt:'PENDING'};
    if(h.status==='revoked')return {key:'offline',cls:'p-bad',txt:'REVOKED'};
    if(h.online===false)return {key:'offline',cls:'p-dim',txt:'OFFLINE'};
    if(h.yielded||h.customer_active)return {key:'user',cls:'p-warn',txt:'USER ACTIVE'};
    if((h.inflight||0)>0)return {key:'busy',cls:'p-info',txt:'IN USE'};
    return {key:'available',cls:'p-ok',txt:'AVAILABLE'};
  }
  if(!h.online&&h.state!=='down')return {key:'offline',cls:'p-dim',txt:'OFFLINE'};
  if(h.state==='down')return {key:'circuit',cls:'p-bad',txt:'CIRCUIT OPEN'};
  if(h.yielded)return {key:'user',cls:'p-warn',txt:'USER ACTIVE'};
  if(h.state==='half_open')return {key:'circuit',cls:'p-warn',txt:'HALF-OPEN'};
  if(h.route===false)return {key:'offline',cls:'p-dim',txt:'NO ROUTE'};
  if((h.inflight||0)>=(h.slots||1))return {key:'busy',cls:'p-info',txt:'SATURATED'};
  if((h.inflight||0)>0)return {key:'busy',cls:'p-info',txt:'IN USE'};
  return {key:'available',cls:'p-ok',txt:'AVAILABLE'};
}
function hostState(h){const s=workerState(h);return {cls:s.cls,txt:s.key==='available'?'UP':s.txt,card:s.key==='circuit'?'st-bad':(s.key==='user'?'st-warn':(s.key==='offline'?'st-off':''))}}

/* ---------- KPIs ---------- */
function kpi(k,v,s,sp,cls,key){return `<div class="card kpi" data-k="${key||k}"><div class="k">${k}</div><div class="v ${cls||''}">${v}</div><div class="s">${s||'&nbsp;'}</div>${sp||'<div class="nospark"></div>'}</div>`}
function renderKPIs(d){
  const st=d.stats||{},f=st.fleet||{},td=st.today||{},tr=st.trend_30m_24h||{},pm=st.per_minute_60m||{};
  const hosts=d.hosts||[];
  const infl=hosts.reduce((a,h)=>a+(h.inflight||0),0),slots=hosts.reduce((a,h)=>a+(h.slots||0),0);
  const q=d.queue||{},w=q.wait_s_last_500||{};
  const B=css('--blue'),R=css('--red'),P=css('--purple'),C=css('--cyan');
  const errTrend=(tr.requests||[]).map((n,i)=>n?100*(tr.errors[i]||0)/n:0);
  setHTML($('#kpis'),[
    kpi('Requests today',fmtN(f.requests_today),`${fmtN(f.requests_24h)} in 24 h · ${fmtN(f.requests_60m)} last hour`,spark(tr.requests||[],B)),
    kpi('Throughput',(f.rpm_15m??0).toFixed(1)+'<small>req/min</small>',`${fmtN(f.requests_15m)} requests in 15 min`,spark(pm.requests||[],C)),
    kpi('Error rate · 15 m',fmtPct(f.err_pct_15m),`24 h: ${fmtPct(f.err_pct_24h)} · ${fmtN(f.errors_today)} errors today`,spark(errTrend,R,{max:100}),errCls(f.err_pct_15m)),
    kpi('Slots busy',`${infl}<small>/ ${slots}</small>`,`queue ${q.depth||0} · ${q.clients_waiting||0} client(s) waiting`,'',infl>=slots&&slots?'warn':''),
    kpi('Queue wait p95',w.p95!=null?fmtMs(w.p95*1000):'—',`p50 ${w.p50!=null?fmtMs(w.p50*1000):'—'} · ${w.samples||0} samples`,''),
    kpi('Shed today',fmtN(td.sheds),`${fmtN(td.refused||0)} refused · 503 busy`,spark(tr.sheds||[],P),td.sheds?'':'good'),
    kpi('Failovers today',fmtN(td.failovers),`${fmtN(td.circuit_opens)} circuit open(s)`,'',td.circuit_opens?'warn':''),
    kpi('Yields today',fmtN(td.yields),`watchdog restarts: ${st.watchdog_restarts_today==null?'n/a':st.watchdog_restarts_today}`,'',(st.watchdog_restarts_today||0)>0?'warn':''),
  ].join(''));
}

/* ---------- overview host cards ---------- */
function gpuBlock(h,g){
  const used=g.memory_used_mb/1024,tot=g.memory_total_mb/1024,mp=tot?100*used/tot:0,u=g.utilization_pct||0;
  const t=g.temperature_c,tc=t>=85?'bad':(t>=75?'warn':'');
  const pw=g.power_w!=null?`<span>${Math.round(g.power_w)} W${g.power_limit_w?'/'+Math.round(g.power_limit_w):''}</span>`:'';
  const s=HIST[`${h.name}·GPU${g.index}`];
  const sp=s&&s.u&&s.u.length>3?spark(bin(s.u,60),css('--cyan'),{w:300,h:30,max:100}):'';
  return `<div class="gpu" data-k="g${g.index}"><div class="gt"><span class="gn" title="${esc(g.name)}">${esc(gpuName(g.name))}</span><span class="tag">GPU${g.index}</span>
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
    return `<div class="lmr ${spill?'spill':''}" data-k="${esc(m.name)}"><span class="n" title="${esc(m.name)}">${esc(m.name)}</span>
      <span class="m num">${fmtGB(m.size_gb)} GB${m.context_length?' · '+Math.round(m.context_length/1024)+'k ctx':''}</span>
      <div class="split"><span class="${spill?'bad':'good'}" style="font-weight:700;min-width:64px">${spill?'CPU '+(100-gp).toFixed(0)+'%':'100% GPU'}</span>
      <div class="bar"><i class="gpuf" style="width:${gp}%"></i>${spill?`<i class="cpuf" style="width:${100-gp}%"></i>`:''}</div>
      ${exp?UNTIL(exp,'unload in '):'<span>pinned</span>'}</div></div>`}).join('')+`</div>`;
}
function hostCard(h,hs,srv){
  const S=hostState(h),p=h.perf||{},q=h.queue||{},bp=q.by_priority||{};
  const now=OV?OV.ts:Date.now()/1000;
  const tags=[];
  if(srv&&srv!==h.name)tags.push(`<span class="pill nodot p-dim">on ${esc(srv)}</span>`);
  if(h.is_self)tags.push('<span class="pill nodot p-info">this front</span>');
  if(h.secondary)tags.push('<span class="pill nodot p-dim">secondary</span>');
  if(h.mode==='push')tags.push('<span class="pill nodot p-vio">push</span>');
  if(h.max_model_gb)tags.push(`<span class="pill nodot p-dim">≤ ${h.max_model_gb} GB models</span>`);
  if(h.leased)tags.push('<span class="pill nodot p-warn">leased</span>');
  let banner='';
  if(h.yielded)banner=`<div class="banner warn"><b>User active — yielded</b> · back in <b>${UNTIL(h.yield_until)}</b>${h.yield_reason?'<br>'+esc(h.yield_reason):''}</div>`;
  else if(h.state==='down')banner=`<div class="banner bad"><b>Circuit open</b>${h.retry_in_s!=null?` · trial in <b>${UNTIL(now+h.retry_in_s)}</b>`:''}${h.opened_by_timeout?' · opened by timeout':''}<br>${esc(h.last_error||'')}</div>`;
  else if(h.state==='half_open')banner=`<div class="banner warn"><b>Half-open</b> — next request is a trial · ${esc(h.last_error||'')}</div>`;
  else if(!h.online)banner=`<div class="banner bad"><b>Not reporting</b> — last sample ${h.last_seen_s_ago!=null?AGO(now-h.last_seen_s_ago):'never'}</div>`;
  const gpus=workerGpus(h).map(g=>gpuBlock(h,g)).join('')||'<div class="empty">no GPU sample</div>';
  const slots=h.slots||0,inf=h.inflight||0;
  const sl=Array.from({length:Math.max(slots,inf)},(_,i)=>`<i class="${i<inf?(inf>=slots?'full':'on'):''}"></i>`).join('');
  const pri=['interactive','normal','background'].map(k=>bp[k]?`<span class="pill nodot ${k==='interactive'?'p-info':k==='normal'?'p-dim':'p-vio'}">${k} ${bp[k]}</span>`:'').join('');
  const er=hs&&hs.err_pct_15m;
  return `<div class="card host ${S.card}" data-k="h:${esc(h.name)}">
    <div class="hh"><div style="min-width:0"><div class="nm">${esc(h.name)}</div><div class="ad mono">${esc(String(h.url||'').replace(/^https?:\/\//,''))}</div><div class="tags">${tags.join('')}</div></div>
      <div class="right"><span class="pill ${S.cls}">${S.txt}</span><span class="muted" style="font-size:.68rem">since ${esc(String(h.state_since||'').slice(11,16))}</span></div></div>
    ${banner}
    <div class="gpus">${gpus}</div>
    <div class="stats3">
      <div class="st"><div class="k">Slots</div><div class="v num">${inf}<small> / ${slots}</small></div><div class="slots">${sl}</div></div>
      <div class="st"><div class="k">Queued</div><div class="v num">${q.depth||0}${q.oldest_wait_s?`<small> · ${Math.round(q.oldest_wait_s)}s</small>`:''}</div></div>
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
  if(VIEW.overview==='list'){renderHostList();const lr0=d.stats&&d.stats.last_route;setHTML($('#hostsnote'),lr0?`last routed: ${esc(lr0.model||'')} → ${esc(lr0.host)} · ${AGO(lr0.ts)}`:'');return}
  const hs=(d.stats&&d.stats.hosts)||{};
  const hosts=(d.hosts||[]).filter(h=>!(isTunnel(h)&&!(h.gpus||[]).length)).sort((a,b)=>(!!b.is_self-!!a.is_self)||(isTunnel(a)-isTunnel(b))||String(a.name).localeCompare(b.name));
  const srv={};groupServers(d.hosts||[]).forEach(s=>s.hosts.forEach(h=>srv[h.name]=s.name));
  setHTML($('#hosts'),hosts.map(h=>hostCard(h,hs[h.name],srv[h.name])).join(''));
  const lr=d.stats&&d.stats.last_route;
  setHTML($('#hostsnote'),lr?`last routed: ${esc(lr.model||'')} → ${esc(lr.host)} · ${AGO(lr.ts)}`:'');
}

/* ---------- queue + charts ---------- */
function renderQueue(d){
  const q=d.queue||{},c=q.counters||{},w=q.wait_s_last_500||{},l=q.limits||{};
  const tot=(c.admitted_direct||0)+(c.admitted_after_queue||0);
  setHTML($('#qpill'),`<span class="pill ${q.depth?'p-warn':'p-ok'}">${q.depth||0} queued</span>`);
  const st=(k,v,s)=>`<div class="st" data-k="${k}"><div class="k">${k}</div><div class="v num">${v}${s?`<small> ${s}</small>`:''}</div></div>`;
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
const same=(a,b)=>JSON.stringify(a)===JSON.stringify(b);
function renderTraffic(d){
  if(!window.Chart)return;
  const tr=(d.stats||{}).trend_30m_24h;if(!tr)return;
  const n=tr.requests.length,now=Math.floor(Date.now()/1800e3)*1800e3;
  const labels=tr.requests.map((_,i)=>new Date(now-(n-1-i)*1800e3).toLocaleTimeString([],{hour:'2-digit',minute:'2-digit',hour12:false}));
  const ok=tr.requests.map((v,i)=>v-(tr.errors[i]||0));
  const data=[ok,tr.errors,tr.sheds];
  if(!charts.traffic){const o=chartBase();o.scales.x.stacked=true;o.scales.y.stacked=true;
    const ds=[{label:'ok',backgroundColor:css('--blue'),stack:'r'},{label:'errors',backgroundColor:css('--red'),stack:'r'},{label:'shed (503 busy)',backgroundColor:css('--purple')+'99',stack:'s'}]
      .map((x,i)=>({...x,data:data[i],borderRadius:3,maxBarThickness:14}));
    charts.traffic=new Chart($('#c-traffic'),{type:'bar',data:{labels,datasets:ds},options:o})}
  else if(!same(charts.traffic.data.labels,labels)||!same(charts.traffic.data.datasets.map(x=>x.data),data)){
    charts.traffic.data.labels=labels;charts.traffic.data.datasets.forEach((x,i)=>x.data=data[i]);charts.traffic.update('none')}
  const pm=(d.stats||{}).per_minute_60m;if(!pm)return;
  const ml=pm.requests.map((_,i)=>i===59?'now':((59-i)%15===0?`-${59-i}m`:''));
  const md=[pm.requests,pm.errors];
  if(!charts.minute){const o=chartBase();o.scales.x.ticks.autoSkip=false;
    charts.minute=new Chart($('#c-minute'),{type:'line',data:{labels:ml,datasets:[
      {label:'requests/min',data:md[0],borderColor:css('--cyan'),backgroundColor:css('--cyan')+'22',fill:true,tension:.35,pointRadius:0,borderWidth:1.8},
      {label:'errors/min',data:md[1],borderColor:css('--red'),backgroundColor:'transparent',tension:.35,pointRadius:0,borderWidth:1.4,borderDash:[4,3]}]},options:o})}
  else if(!same(charts.minute.data.datasets.map(x=>x.data),md)){charts.minute.data.datasets.forEach((x,i)=>x.data=md[i]);charts.minute.update('none')}
}
/* ---------- GPU workers: small multiples (one panel per worker GPU) ---------- */
const WCOL={};  // worker key -> colour, assigned once so it stays the same across every chart
function wColor(k){if(!WCOL[k]){const p=PAL();WCOL[k]=p[Object.keys(WCOL).length%p.length]}return WCOL[k]}
function gpuPanels(){
  const out=[];
  (OV&&OV.hosts||[]).slice().sort((a,b)=>(!!b.is_self-!!a.is_self)||(isTunnel(a)-isTunnel(b))||String(a.name).localeCompare(b.name)).forEach(h=>{
    const gs=workerGpus(h);
    if(!gs.length&&!isTunnel(h))out.push({key:h.name+'·none',h,g:null});
    gs.forEach(g=>out.push({key:`${h.name}·GPU${g.index}`,h,g}));
  });
  out.forEach(p=>wColor(p.key));
  return out;
}
const WIN=600e3;
function fleetVramHTML(ps){
  let used=0,tot=0;ps.forEach(p=>{if(p.g){used+=p.g.memory_used_mb/1024;tot+=p.g.memory_total_mb/1024}});
  return `<div class="fvh"><span class="k">Fleet VRAM</span><span class="num"><b>${used.toFixed(1)}</b> / ${tot.toFixed(0)} GB · ${tot?Math.round(100*used/tot):0}%</span></div>
    <div class="fvbar">${ps.filter(p=>p.g).map(p=>`<i data-k="${esc(p.key)}" title="${esc(p.h.name)} GPU${p.g.index}: ${(p.g.memory_used_mb/1024).toFixed(1)} / ${(p.g.memory_total_mb/1024).toFixed(0)} GB" style="width:${tot?(100*p.g.memory_used_mb/1024/tot).toFixed(2):0}%;background:${WCOL[p.key]}"></i>`).join('')}</div>
    <div class="fvleg">${ps.filter(p=>p.g).map(p=>`<span data-k="${esc(p.key)}"><i style="background:${WCOL[p.key]}"></i>${esc(p.h.name)} <b class="num">${(p.g.memory_used_mb/1024).toFixed(1)}</b>/${(p.g.memory_total_mb/1024).toFixed(0)}</span>`).join('')}</div>`;
}
function renderGpuPanels(){
  if(!OV)return;
  const ps=gpuPanels(),srv={};groupServers(OV.hosts||[]).forEach(s=>s.hosts.forEach(h=>srv[h.name]=s.name));
  // fleet VRAM: one stacked bar, a segment per worker in its colour
  if(VIEW.overview==='list'){renderHostList();return}
  setHTML($('#fleetvram'),fleetVramHTML(ps));
  const n=ps.length,cols=n<=1?1:(n%3===0?3:2);
  const grid=$('#gpanels');if(grid.style.getPropertyValue('--cols')!==String(cols))grid.style.setProperty('--cols',cols);
  setHTML(grid,ps.map(p=>{
    const {h,g}=p,S=workerState(h),c=WCOL[p.key],s=HIST[p.key];
    const used=g?g.memory_used_mb/1024:null,tot=g?g.memory_total_mb/1024:null,u=g?Math.round(g.utilization_pct||0):null;
    const t=g&&g.temperature_c!=null?Math.round(g.temperature_c):null;
    const models=(h.loaded||[]).map(m=>m.name);
    const us=s&&s.u&&s.u.length>2?spark(bin(s.u,60),c,{w:300,h:26,max:100}):'<div class="nosp"></div>';
    return `<div class="gp ws-${S.key}" data-k="${esc(p.key)}">
      <div class="gph"><i class="wdot" style="background:${c}"></i><div style="min-width:0"><div class="wn">${esc(h.name)}</div>
        <div class="wt">${g?`GPU${g.index} ${esc(gpuName(g.name))}`:'no GPU sample'}${srv[h.name]&&srv[h.name]!==h.name?' · '+esc(srv[h.name]):''}</div></div><span class="pill ${S.cls}">${S.txt}</span></div>
      <div class="gpv"><div><span class="big num">${used!=null?used.toFixed(1):'—'}</span><small> / ${tot!=null?tot.toFixed(0):'—'} GB</small><div class="lbl">VRAM</div></div>
        <div><span class="big num">${u!=null?u+'%':'—'}</span><div class="lbl">util</div></div>
        <div><span class="big num ${t>=85?'bad':t>=75?'warn':''}">${t!=null?t+'°':'—'}</span><div class="lbl">temp</div></div></div>
      ${g?'<div class="pchart" data-k="c" data-keep="1"><canvas></canvas></div>':'<div class="pchart nochart" data-k="e">no GPU sample in the last 10 min</div>'}
      <div class="usp" title="GPU utilization, last 10 min">${us}</div>
      <div class="wm">${models.length?models.map(m=>`<span class="tag">${esc(m)}</span>`).join(' '):'<span class="muted">no models loaded</span>'}</div></div>`;
  }).join(''));
  // VRAM area chart per panel, updated in place
  if(!window.Chart)return;
  const now=Date.now(),live=new Set();
  ps.forEach(p=>{
    const el=grid.querySelector(`[data-k="${CSS.escape(p.key)}"] canvas`);if(!el||!p.g)return;
    const ck='gp:'+p.key;live.add(ck);
    const s=HIST[p.key]||{t:[],v:[]},c=WCOL[p.key],tot=+(p.g.memory_total_mb/1024).toFixed(1);
    const pts=[];for(let j=0;j<s.t.length;j++){if(j&&s.t[j]-s.t[j-1]>20000)pts.push({x:s.t[j-1]+1,y:null});pts.push({x:s.t[j],y:s.v[j]})}
    const lim=[{x:now-WIN,y:tot},{x:now,y:tot}];
    let ch=charts[ck];
    if(ch&&ch.canvas!==el){ch.destroy();ch=null}
    if(!ch){
      const o=chartBase();o.parsing=false;o.interaction={mode:'nearest',axis:'x',intersect:false};
      o.plugins.tooltip.callbacks={title:it=>it.length?new Date(it[0].parsed.x).toLocaleTimeString([],{hour12:false}):'',
        label:x=>x.datasetIndex?` total ${x.parsed.y} GB`:` VRAM ${x.parsed.y} / ${tot} GB`};
      o.plugins.tooltip.filter=x=>x.datasetIndex===0;
      o.scales.x={type:'linear',min:now-WIN,max:now,grid:{display:false},border:{color:css('--line')},
        ticks:{color:css('--mut'),font:{size:9},stepSize:120e3,maxRotation:0,callback:v=>{const m=Math.round((v-now)/60e3);return m?m+'m':'now'}}};
      o.scales.y.max=tot;o.scales.y.ticks={color:css('--mut'),font:{size:9},maxTicksLimit:3,callback:v=>v+'G'};
      charts[ck]=new Chart(el,{type:'line',data:{datasets:[
        {data:pts,borderColor:c,backgroundColor:c+'33',fill:'origin',borderWidth:1.6,pointRadius:0,tension:.25,spanGaps:false},
        {data:lim,borderColor:css('--line2'),borderDash:[3,3],borderWidth:1,pointRadius:0,fill:false}]},options:o});
    }else{
      ch.data.datasets[0].data=pts;ch.data.datasets[1].data=lim;ch.options.scales.x.min=now-WIN;ch.options.scales.x.max=now;ch.options.scales.y.max=tot;
      ch.options.scales.x.ticks.callback=v=>{const m=Math.round((v-now)/60e3);return m?m+'m':'now'};ch.update('none');
    }
  });
  for(const k of Object.keys(charts))if(k.startsWith('gp:')&&!live.has(k)){charts[k].destroy();delete charts[k]}
}

/* ---------- events ---------- */
const CATS={yield:['Yield','p-warn'],resume:['Resume','p-ok'],unload:['Unload','p-dim'],failover:['Failover','p-warn'],
  circuit_open:['Circuit open','p-bad'],circuit_close:['Circuit closed','p-ok'],circuit:['Circuit','p-warn'],
  shed:['Shed','p-vio'],refused:['Refused','p-vio'],error:['Error','p-bad'],lease:['GPU lease','p-info'],stats:['Stats','p-dim'],request:['Request','p-dim']};
function evRow(e,compact){
  const [lbl,cls]=CATS[e.cat]||[e.cat,'p-dim'];
  const st=e.status!=null?`<span class="code ${e.status==499?'c499':''}" style="${e.status>=200&&e.status<300?'background:transparent;color:var(--mut)':''}">${e.status}</span>`:'';
  const host=e.host||(String(e.why||'').match(/https?:\/\/[\d.]+:\d+/)||[''])[0].replace(/^https?:\/\//,'');
  if(compact)return `<tr data-k="${e.id}"><td class="num muted" style="white-space:nowrap">${hhmm(e.ts)}</td><td><span class="pill ${cls}">${lbl}</span></td><td class="why">${esc(host?host+' · ':'')}${esc(e.model?e.model+' · ':'')}${esc(e.why||'')} ${st}</td></tr>`;
  return `<tr data-k="${e.id}"><td class="num" style="white-space:nowrap">${hhmm(e.ts)}<span class="sub">${AGO(e.ts)}</span></td><td><span class="pill ${cls}">${lbl}</span></td>
    <td style="white-space:nowrap">${esc(host||'—')}</td><td class="hide-sm" style="white-space:nowrap">${esc(e.model||'—')}</td>
    <td class="why">${esc(e.why||e.path||'')}${e.duration_ms!=null?` <span class="muted">· ${fmtMs(e.duration_ms)}</span>`:''}</td><td class="r hide-sm">${st||'<span class="muted">—</span>'}</td></tr>`;
}
async function loadMiniEvents(){
  try{const d=await (await fetch('/gpu/feed?hours=24&limit=8')).json();
    setHTML($('#miniev tbody'),(d.events||[]).length?d.events.map(e=>evRow(e,true)).join(''):'<tr><td class="empty">No yields, failovers, circuit changes, sheds or errors in 24 h.</td></tr>');
  }catch(e){}
}
const EVSEL=new Set(['yield','failover','circuit','shed','error','lease']);
function renderEvCats(){
  const names={yield:'Yield / resume',failover:'Failover',circuit:'Circuit',shed:'Shed / refused',error:'Errors',lease:'GPU lease',request:'Requests'};
  setHTML($('#evcats'),Object.keys(names).map(k=>`<button class="chipbtn ${EVSEL.has(k)?'on':''}" data-c="${k}" data-k="${k}">${names[k]}</button>`).join(''));
}
$('#evcats').addEventListener('click',e=>{const b=e.target.closest('button[data-c]');if(!b)return;const c=b.dataset.c;EVSEL.has(c)?EVSEL.delete(c):EVSEL.add(c);if(!EVSEL.size)EVSEL.add(c);renderEvCats();loadEvents()});
let evT=null;
async function loadEvents(){
  const p=new URLSearchParams({cats:[...EVSEL].join(','),hours:$('#evhours').value,limit:'200',q:$('#evq').value});
  try{const d=await (await fetch('/gpu/feed?'+p)).json();
    setHTML($('#et tbody'),(d.events||[]).map(e=>evRow(e,false)).join('')||'<tr><td colspan="6" class="empty">No matching events.</td></tr>');
    setText($('#evnote'),`${(d.events||[]).length} event(s)${(d.events||[]).length>=200?' (newest 200)':''}`);
  }catch(e){}
}

/* ---------- models: one row per (model, worker) ---------- */
let msort={k:'samples',asc:false};
let RS=null,rsAt=0;
async function loadRouterStats(force){
  if(!force&&Date.now()-rsAt<15000)return;rsAt=Date.now();
  try{const r=await fetch('/gpu/stats/models',{cache:'no-store'});RS=r.ok?await r.json():null}catch(e){RS=null}
}
function mk(n){n=String(n||'').trim().replace(/-ctx\d+k$/,'');return n.includes(':')?n:n+':latest'}
function pairRows(){
  const st=OV.stats||{},hosts=OV.hosts||[],act=$('#mactive').checked;
  const byName={};hosts.forEach(h=>byName[h.name]=h);
  const srv={};groupServers(hosts).forEach(s=>s.hosts.forEach(h=>srv[h.name]=s));
  const rows={};
  const get=(m,w)=>rows[m+'|'+w]||(rows[m+'|'+w]={model:m,worker:w});
  (st.matrix_24h||[]).forEach(c=>{get(c.model,c.host).cell=c});
  ((RS&&RS.pairs)||[]).forEach(r=>{const w=(byName[r.host]?r.host:(hosts.find(h=>h.url===r.url)||{}).name)||String(r.host||r.url||'?').replace(/^https?:\/\//,'');get(mk(r.model),w).rp=r});
  if(!act)hosts.forEach(h=>(h.model_names||[]).forEach(n=>get(mk(n),h.name)));
  return Object.values(rows).map(r=>{
    const h=byName[r.worker],c=r.cell||{},p=r.rp||{},s=h?srv[h.name]:null;
    const useR=(p.requests||0)>0&&p.success_rate!=null;
    const sr=useR?p.success_rate*100:(c.n?c.success_pct:null);
    const samples=useR?p.requests:(c.n||0);
    let state;
    if(p.demoted)state={key:'demoted',cls:'p-bad',txt:'⬇ DEMOTED'};
    else if(h)state=workerState(h);
    else state={key:'gone',cls:'p-dim',txt:'NOT IN FLEET'};
    const lastOk=Math.max(p.last_ok||0,c.last_ok_ts||0)||null,lastFail=Math.max(p.last_fail||0,c.last_err_ts||0)||null;
    return {...r,h,server:s?s.name:(h?h.name:'—'),site:s?s.site:(h&&isTunnel(h)?h.name:'home'),state,sr,samples,
      rpm:c.rpm_15m||0,n24:c.n||0,err24:c.n?c.n-c.ok:0,errpct:c.n?100*(c.n-c.ok)/c.n:null,codes:c.codes||{},
      ttft:p.ttft_ms_median??null,toks:p.tok_s_median??null,p50:c.lat_p50_ms??null,p95:c.lat_p95_ms??null,
      lastOk,lastFail,why:p.last_fail_why||'',probe:p.next_probe_s,known:!!h};
  });
}
function fillSelect(sel,vals,label){
  const cur=sel.value,html=`<option value="">${label}</option>`+vals.map(v=>`<option value="${esc(v)}">${esc(v)}</option>`).join('');
  if(sel._h!==html){sel.innerHTML=html;sel._h=html;sel.value=vals.includes(cur)?cur:''}
}
function renderModels(){
  if(!OV)return;
  const gone=$('#fst').value==='gone';
  let rows=pairRows().filter(r=>gone?!r.known:r.known);
  const uniq=f=>[...new Set(rows.map(f))].filter(Boolean).sort();
  fillSelect($('#fm'),uniq(r=>r.model),'All models');fillSelect($('#fw'),uniq(r=>r.worker),'All workers');
  fillSelect($('#fs'),uniq(r=>r.server),'All servers');fillSelect($('#fsite'),uniq(r=>r.site),'All sites');
  const f={m:$('#fm').value,w:$('#fw').value,s:$('#fs').value,site:$('#fsite').value,st:$('#fst').value,q:$('#msearch').value.toLowerCase().trim()};
  rows=rows.filter(r=>(!f.m||r.model===f.m)&&(!f.w||r.worker===f.w)&&(!f.s||r.server===f.s)&&(!f.site||r.site===f.site)
    &&(!f.st||f.st==='gone'||r.state.key===f.st||(f.st==='problem'&&['demoted','circuit','offline'].includes(r.state.key)))
    &&(!f.q||(r.model+' '+r.worker+' '+r.server+' '+r.why).toLowerCase().includes(f.q)));
  const k=msort.k;rows.sort((a,b)=>{const x=a[k]??-1,y=b[k]??-1;return (typeof x==='string'?x.localeCompare(y):x-y)*(msort.asc?1:-1)||a.model.localeCompare(b.model)||a.worker.localeCompare(b.worker)});
  setHTML($('#mt tbody'),rows.map(r=>{
    const cls=r.samples<5||r.sr==null?'n':(r.sr>=95?'g':(r.sr>=80?'a':'r'));
    const codes=Object.entries(r.codes).sort((a,b)=>b[1]-a[1]).map(([c,n])=>`${c}×${n}`).join(' ');
    return `<tr data-k="${esc(r.model+'|'+r.worker)}">
      <td class="c-model"><b>${esc(r.model)}</b></td>
      <td class="c-worker"><span class="wk">${esc(r.worker)}</span></td>
      <td class="c-server hide-sm">${esc(r.server)}</td><td class="c-site hide-sm">${esc(r.site)}</td>
      <td class="c-state"><span class="pill ${r.state.cls}" ${r.state.key==='demoted'&&r.probe!=null?`title="recovery probe in ${r.probe}s"`:''}>${r.state.txt}</span></td>
      <td class="c-sr r"><span class="ml">success </span><span class="sr ${cls}">${r.sr==null?'—':fmtPct(r.sr)}</span></td>
      <td class="c-n r num"><span class="ml">samples </span>${fmtN(r.samples)}</td>
      <td class="c-rpm r num"><span class="ml">req/min </span>${r.rpm.toFixed(2)}</td>
      <td class="c-err r num" title="${esc(codes||'no errors')}"><span class="ml">errors 24 h </span>${r.err24?`<span class="${errCls(r.errpct)}">${r.err24}</span> <span class="muted">· ${fmtPct(r.errpct)}</span>`:'<span class="muted">0</span>'}</td>
      <td class="c-ttft r num"><span class="ml">TTFT </span>${fmtMs(r.ttft)}</td>
      <td class="c-tok r num"><span class="ml">tok/s </span>${r.toks!=null?Math.round(r.toks):'—'}</td>
      <td class="c-lat r num"><span class="ml">latency </span>${fmtMs(r.p50)} <span class="muted">· ${fmtMs(r.p95)}</span></td>
      <td class="c-ok r num muted"><span class="ml">last ok </span>${AGO(r.lastOk)}</td>
      <td class="c-fail r num muted" title="${esc(r.why)}"><span class="ml">last fail </span>${AGO(r.lastFail)}</td></tr>`}).join('')||'<tr><td colspan="14" class="empty">No rows match the filters.</td></tr>');
  setText($('#mnote'),`${rows.length} row(s)`);
  setText($('#mxnote'),(RS?'Success % = router success rate per (model, worker), time-decayed with a 2 h half-life; the events log fills pairs the router has no samples for.':'Success % from the events log (24 h).')+' Latency = full request time of ok requests (p50 · p95). TTFT / tok/s = router medians.');
  document.querySelectorAll('#mt th.sortable').forEach(th=>{th.classList.toggle('sorted',th.dataset.k===msort.k);th.classList.toggle('asc',th.dataset.k===msort.k&&msort.asc)});
  $('#msortsel').value=msort.k;
}
document.querySelectorAll('#mt th.sortable').forEach(th=>th.onclick=()=>{const k=th.dataset.k;msort=msort.k===k?{k,asc:!msort.asc}:{k,asc:['model','worker','server','site'].includes(k)};renderModels()});

/* ---------- nodes: servers -> workers ---------- */
let NODES=null;
async function loadNodes(){try{const r=await fetch('/gpu/nodes',{cache:'no-store'});if(!r.ok)throw 0;NODES=await r.json();renderNodes()}catch(e){}}
const ICON={hub:'◆',peer:'■',push:'▲',site:'⬢',gpu:'▣',pc:'▭'};
function workerCard(w,srvName){
  const S=workerState(w),now=NODES.ts;
  let title,gpuHtml='',models,meta=[];
  if(w.kind==='pc'){
    title=`Worker · PC${w.gpu?' · '+esc(gpuName(w.gpu)):''}`;
    gpuHtml=w.vram_gb?`<div class="meter"><span class="l">VRAM</span><div class="bar"><i class="f-mem" style="width:100%"></i></div><span class="vv num">${w.vram_gb} GB</span></div>`:'';
    models=(w.models||[]);
    if(w.ip)meta.push(`<span class="mono">${esc(w.ip)}</span>`);
    if(w.agent||w.version)meta.push(`<span class="mono">${esc(w.agent||w.version)}</span>`);
  }else{
    const gs=workerGpus(w);
    title=gs.length===1?`Worker · GPU${gs[0].index} ${esc(gpuName(gs[0].name))}`:(gs.length?`Worker · ${gs.length} GPUs`:'Worker · GPU (no sample)');
    gpuHtml=gs.map(g=>{const used=g.memory_used_mb/1024,tot=g.memory_total_mb/1024,mp=tot?100*used/tot:0,u=g.utilization_pct||0;
      return `<div data-k="g${g.index}"><div class="meter"><span class="l">VRAM</span><div class="bar"><i class="${mp>95?'f-hot':'f-mem'}" style="width:${mp.toFixed(1)}%"></i></div><span class="vv num">${used.toFixed(1)} / ${tot.toFixed(0)} GB</span></div>
        <div class="meter"><span class="l">Util</span><div class="bar"><i class="f-util" style="width:${u}%"></i></div><span class="vv num">${Math.round(u)}%${g.temperature_c!=null?' · '+Math.round(g.temperature_c)+'°C':''}</span></div></div>`}).join('');
    models=w.loaded||[];
    meta.push(`<span class="num">${w.inflight||0}/${w.slots||0}</span> slots`);
    const port=(String(w.url||'').match(/:(\d+)$/)||[])[1];if(port)meta.push(`<span class="mono">:${port}</span>`);
  }
  let act='';
  if(w.yielded||w.customer_active)act=`<div class="banner warn">${esc(w.yield_reason||(w.customer_active?'Gizmo: customer logged in':'user active'))}${w.yield_until&&w.yield_until>now?` · back in ${UNTIL(w.yield_until)}`:''}</div>`;
  else if(w.kind!=='pc'&&w.state==='down')act=`<div class="banner bad">Circuit open${w.retry_in_s!=null?` · trial in ${UNTIL(now+w.retry_in_s)}`:''}${w.last_error?'<br>'+esc(w.last_error):''}</div>`;
  const seen=w.last_seen_s_ago!=null?AGO(now-w.last_seen_s_ago):'<span class="muted">—</span>';
  const name=w.name+(srvName&&w.name!==srvName?'':'');
  return `<div class="worker ws-${S.key}" data-k="w:${esc(w.name)}">
    <div class="wh"><span class="ico">${w.kind==='pc'?ICON.pc:ICON.gpu}</span><div style="min-width:0"><div class="wn">${esc(name)}</div><div class="wt">${title}</div></div><span class="pill ${S.cls}">${S.txt}</span></div>
    ${act}${gpuHtml}
    <div class="wm">${models.length?models.slice(0,3).map(m=>`<span class="tag">${esc(m)}</span>`).join(' ')+(models.length>3?` <span class="muted">+${models.length-3}</span>`:''):'<span class="muted">no models loaded</span>'}</div>
    <div class="wf"><span>${meta.join(' · ')}</span><span class="muted">seen ${seen}</span></div></div>`;
}
function buildServers(d){
  const out=[];
  groupServers(d.home||[]).forEach(s=>{
    const on=s.hosts.some(h=>h.online);
    out.push({key:'srv:'+s.key,name:s.name,site:'home',kind:'machine',role:s.role,ip:s.ip,online:on,
      label:s.role==='hub'?'Server · hub (routes the fleet)':(s.role==='push'?'Server · push host':'Server · GPU host'),
      icon:ICON[s.role]||ICON.peer,workers:s.hosts,meta:[`<span class="mono">${esc(s.ip)}</span>`],
      status:on?{cls:'p-ok',txt:'ONLINE'}:{cls:'p-dim',txt:'OFFLINE'}});
  });
  (d.sites||[]).forEach(s=>{
    const st=s.status==='pending'?{cls:'p-warn',txt:'PENDING'}:s.status==='revoked'?{cls:'p-bad',txt:'REVOKED'}:(s.online?{cls:'p-ok',txt:'ONLINE'}:{cls:'p-dim',txt:'OFFLINE'});
    const meta=[];
    if(s.ip)meta.push(`<span class="mono">${esc(s.ip)}</span>`);
    if(s.version)meta.push(`<span class="mono">${esc(s.version)}</span>`);
    if(s.tunnel)meta.push('<span class="pill nodot p-info">tunnel up</span>');else if(s.online)meta.push('<span class="pill nodot p-dim">no tunnel</span>');
    if(s.load)meta.push(`load <span class="num">${(s.load[0]??0).toFixed(2)}</span>`);
    if(s.uptime_s)meta.push(`up ${dur(s.uptime_s)}`);
    if(s.last_seen_s_ago!=null)meta.push(`seen ${AGO(d.ts-s.last_seen_s_ago)}`);
    out.push({key:'site:'+s.name,name:s.name,site:s.name,kind:'site',role:'site',online:!!s.online,
      label:'Server · site controller (routes only, no GPU)',icon:ICON.site,
      workers:s.pcs||[], /* the controller routes only: never a worker row or count */ meta,status:st,empty:'No PCs reporting yet — they appear here once the site\'s tunnel sends per-PC state.'});
  });
  return out;
}
function renderNodes(){
  const d=NODES;if(!d)return;
  const servers=buildServers(d);
  fillSelect($('#nsite'),[...new Set(servers.map(s=>s.site))],'All sites');
  const site=$('#nsite').value,stf=$('#nstate').value,q=$('#nq').value.toLowerCase().trim();
  const wmatch=w=>(!stf||workerState(w).key===stf)&&(!q||JSON.stringify([w.name,w.ip,w.url,w.gpu,w.gpus&&w.gpus.map(g=>g.name),w.models,w.loaded]).toLowerCase().includes(q));
  const smatchF=s=>!q||(s.name+' '+s.ip).toLowerCase().includes(q);
  if(VIEW.nodes==='list')renderNodeList(servers.filter(s=>!site||s.site===site),wmatch,smatchF,stf);
  const cards=VIEW.nodes==='list'?'':servers.filter(s=>!site||s.site===site).map(s=>{
    const smatch=!q||(s.name+' '+s.ip).toLowerCase().includes(q);
    const ws=s.workers.filter(w=>wmatch(w)||(smatch&&!stf));
    if(!ws.length&&!(smatch&&!stf))return '';
    const avail=s.workers.filter(w=>workerState(w).key==='available').length,busy=s.workers.filter(w=>workerState(w).key==='busy').length;
    return `<div class="card server ${s.workers.length>4?'wide':''}" data-k="${esc(s.key)}">
      <div class="sh"><span class="ico big">${s.icon}</span><div style="min-width:0"><div class="nm">${esc(s.name)}</div><div class="sl">${s.label}</div></div><span class="pill ${s.status.cls}">${s.status.txt}</span></div>
      <div class="smeta">${s.meta.join('<span class="dot">·</span>')}</div>
      <div class="workers">${ws.map(w=>workerCard(w,s.name)).join('')||`<div class="empty">${s.empty||'No workers match.'}</div>`}</div>
      <div class="sfoot"><span><b class="num">${s.workers.length}</b> worker(s)</span><span><b class="num good">${avail}</b> available</span><span><b class="num info">${busy}</b> in use</span><span class="muted">${esc(s.site)}</span></div></div>`;
  }).join('');
  if(VIEW.nodes!=='list')setHTML($('#servers'),cards||'<div class="empty">No servers match.</div>');
  const all=servers.flatMap(s=>s.workers),st=all.map(workerState);
  const n=k=>st.filter(x=>x.key===k).length;
  setHTML($('#nkpis'),[
    kpi('Servers online',`${servers.filter(s=>s.online).length}<small>/ ${servers.length}</small>`,servers.map(s=>s.name).join(' · ')),
    kpi('Workers available',`${n('available')}<small>/ ${all.length}</small>`,'idle and allowed to take work','', n('available')?'good':'warn'),
    kpi('Workers in use',`${n('busy')}`,`${all.reduce((a,w)=>a+(w.inflight||0),0)} request(s) running`,'',n('busy')?'info':''),
    kpi('User active / offline',`${n('user')}<small> / ${n('offline')+n('circuit')}</small>`,'yielded to a person · offline or circuit open','',n('user')||n('offline')?'warn':''),
  ].join(''));
  setText($('#nnote'),`${servers.length} server(s) · ${all.length} worker(s)`);
}
$('#nsite').onchange=renderNodes;$('#nstate').onchange=renderNodes;$('#nq').oninput=renderNodes;

/* ---------- List / Cards view toggle (remembered per view, default List) ---------- */
const VIEW={overview:'list',nodes:'list'};
try{for(const k in VIEW){const v=localStorage.getItem('fleet.view.'+k);if(v==='cards'||v==='list')VIEW[k]=v}}catch(e){}
function applyView(){
  document.querySelectorAll('.seg[data-view]').forEach(sg=>sg.querySelectorAll('button').forEach(b=>{const on=b.dataset.v===VIEW[sg.dataset.view];if(b.classList.contains('on')!==on)b.classList.toggle('on',on)}));
  const ol=VIEW.overview==='list';
  $('#hlistwrap').classList.toggle('hide',!ol);$('#hosts').classList.toggle('hide',ol);
  $('#gpucard').classList.toggle('hide',ol);$('#gbottom').classList.toggle('single',ol);
  const nl=VIEW.nodes==='list';
  $('#ntwrap').classList.toggle('hide',!nl);$('#servers').classList.toggle('hide',nl);
}
document.addEventListener('click',e=>{
  const b=e.target.closest('.seg[data-view] button');if(!b)return;
  const v=b.closest('.seg').dataset.view;VIEW[v]=b.dataset.v;try{localStorage.setItem('fleet.view.'+v,VIEW[v])}catch(_){}
  applyView();
  if(v==='overview'&&OV){renderHosts(OV);renderGpuPanels();Object.values(charts).forEach(c=>c.resize())}
  if(v==='nodes')renderNodes();
});

/* ---------- Overview list: one row per worker GPU ---------- */
function reasonOf(h,now){
  if(h.yielded||h.customer_active)return {txt:h.yield_reason||(h.customer_active?'Gizmo: customer logged in':'user active'),until:h.yield_until&&h.yield_until>now?h.yield_until:null};
  if(h.state==='down')return {txt:'circuit open'+(h.last_error?' · '+h.last_error:''),until:h.retry_in_s!=null?now+h.retry_in_s:null,pre:'trial in '};
  if(h.state==='half_open')return {txt:'half-open: next request is a trial',until:null};
  if(h.online===false&&h.kind!=='pc')return {txt:'not reporting',until:null};
  return null;
}
function reasonHTML(r){return r?`<span class="rsn" title="${esc(r.txt)}">${esc(r.txt)}</span>${r.until?` <span class="cd">${UNTIL(r.until,r.pre||'back in ')}</span>`:''}`:''}
function vbar(used,tot){const p=tot&&used!=null?Math.min(100,100*used/tot):0;
  return `<div class="ib"><div class="bar"><i class="${p>95?'f-hot':'f-mem'}" style="width:${p.toFixed(1)}%"></i></div><span class="num">${used!=null?used.toFixed(1):'—'}<small> / ${tot!=null?tot.toFixed(0):'—'} GB</small></span></div>`}
function renderHostList(){
  if(!OV)return;
  const ps=gpuPanels(),hs=(OV.stats&&OV.stats.hosts)||{},now=OV.ts||Date.now()/1000;
  const srv={};groupServers(OV.hosts||[]).forEach(s=>s.hosts.forEach(h=>srv[h.name]=s.name));
  setHTML($('#fleetvram2'),fleetVramHTML(ps));
  setHTML($('#ht tbody'),ps.map(p=>{
    const {h,g}=p,S=workerState(h),c=WCOL[p.key],s=HIST[p.key],pf=h.perf||{},q=h.queue||{},st=hs[h.name]||{};
    const used=g?g.memory_used_mb/1024:null,tot=g?g.memory_total_mb/1024:null,u=g?Math.round(g.utilization_pct||0):null;
    const vs=s&&s.v&&s.v.length>2?spark(bin(s.v,40),c,{w:110,h:24,max:tot||undefined}):'';
    const us=s&&s.u&&s.u.length>2?spark(bin(s.u,40),css('--cyan'),{w:80,h:24,max:100}):'';
    const models=(h.loaded||[]).map(m=>m.name+((m.gpu_pct!=null&&m.gpu_pct<99.5)?' (CPU '+Math.round(100-m.gpu_pct)+'%)':''));
    const r=reasonOf(h,now);
    return `<tr class="wrow ws-${S.key}" data-k="${esc(p.key)}">
      <td class="c-name"><div class="wcell"><i class="wdot" style="background:${c}"></i><div class="ell"><b>${esc(h.name)}</b><span class="sub">${g?`GPU${g.index} ${esc(gpuName(g.name))}`:'no GPU sample'}${srv[h.name]&&srv[h.name]!==h.name?' · '+esc(srv[h.name]):''}</span></div></div></td>
      <td class="c-st"><span class="pill ${S.cls}">${S.txt}</span><span class="sub ell">${reasonHTML(r)||'&nbsp;'}</span></td>
      <td class="c-vram">${vbar(used,tot)}</td>
      <td class="c-vsp hide-sm">${vs}</td>
      <td class="c-util r num"><span class="ml">util </span><b>${u!=null?u+'%':'—'}</b></td>
      <td class="c-usp hide-sm">${us}</td>
      <td class="c-temp r num hide-sm">${g&&g.temperature_c!=null?Math.round(g.temperature_c)+'°C':'—'}<span class="sub">${g&&g.power_w!=null?Math.round(g.power_w)+' W':''}</span></td>
      <td class="c-slots r num hide-sm">${h.inflight||0}<small> / ${h.slots||0}</small><span class="sub">${q.depth?q.depth+' queued':'&nbsp;'}</span></td>
      <td class="c-perf r num hide-sm">${fmtMs(pf.ttft_p50_ms)}<span class="sub">${pf.tok_s_p50!=null?Math.round(pf.tok_s_p50)+' tok/s':'&nbsp;'}</span></td>
      <td class="c-mod"><div class="ell">${models.length?models.map(m=>`<span class="tag">${esc(m)}</span>`).join(' '):'<span class="muted">none loaded</span>'}</div></td>
      <td class="c-req r num hide-sm">${st.n15||0}<span class="sub ${errCls(st.err_pct_15m)}">${fmtPct(st.err_pct_15m)} err</span></td></tr>`;
  }).join('')||'<tr><td colspan="11" class="empty">No workers.</td></tr>');
}

/* ---------- Nodes list: server group rows with worker rows ---------- */
let NSORT={k:'',asc:true};
const COLL=new Set((()=>{try{return JSON.parse(localStorage.getItem('fleet.collapsed')||'[]')}catch(e){return []}})());
const SRANK={circuit:0,offline:1,pending:2,user:3,busy:4,available:5};
function wInfo(w){
  if(w.kind==='pc')return {gpu:w.gpu?gpuName(w.gpu):'—',used:null,tot:w.vram_gb??null,util:null,models:w.models||[]};
  const gs=workerGpus(w);
  return {gpu:gs.length?gs.map(g=>`GPU${g.index} ${gpuName(g.name)}`).join(', '):'no GPU sample',
    used:gs.length?gs.reduce((a,g)=>a+g.memory_used_mb/1024,0):null,tot:gs.length?gs.reduce((a,g)=>a+g.memory_total_mb/1024,0):null,
    util:gs.length?Math.max(...gs.map(g=>g.utilization_pct||0)):null,models:w.loaded||[]};
}
function renderNodeList(servers,wmatch,smatchF,stf){
  const now=NODES.ts,k=NSORT.k;
  const val=(w)=>{const i=wInfo(w);return k==='name'?w.name:k==='state'?SRANK[workerState(w).key]:k==='vram'?(i.used??i.tot??-1):k==='util'?(i.util??-1):k==='models'?i.models.length:k==='seen'?-(w.last_seen_s_ago??1e9):0};
  const rows=[];
  servers.forEach(s=>{
    const smatch=smatchF(s),ws=s.workers.filter(w=>wmatch(w)||(smatch&&!stf));
    if(!ws.length&&!(smatch&&!stf))return;
    if(k)ws.sort((a,b)=>{const x=val(a),y=val(b);return (typeof x==='string'?x.localeCompare(y):x-y)*(NSORT.asc?1:-1)});
    const avail=s.workers.filter(w=>workerState(w).key==='available').length,busy=s.workers.filter(w=>workerState(w).key==='busy').length;
    const col=COLL.has(s.key);
    rows.push(`<tr class="srow" data-k="${esc(s.key)}"><td colspan="9"><div class="sgrp">
      <button class="caret" data-s="${esc(s.key)}" aria-expanded="${!col}">${col?'▸':'▾'}</button><span class="ico">${s.icon}</span>
      <b class="sn">${esc(s.name)}</b><span class="sl">${s.label}</span><span class="pill ${s.status.cls}">${s.status.txt}</span>
      <span class="smeta">${s.meta.join('<span class="dot">·</span>')}</span>
      <span class="cnt num">${s.workers.length} worker(s) · <b class="good">${avail}</b> available · <b class="info">${busy}</b> in use</span></div></td></tr>`);
    if(col)return;
    if(!ws.length)rows.push(`<tr class="wrow" data-k="e:${esc(s.key)}"><td colspan="9" class="empty ind">${s.empty||'No workers match.'}</td></tr>`);
    ws.forEach(w=>{
      const S=workerState(w),i=wInfo(w),r=reasonOf(w,now);
      const label=w.kind==='pc'?'Worker · PC':(workerGpus(w).length===1?`Worker · GPU${workerGpus(w)[0].index}`:'Worker · GPU');
      const act=r?reasonHTML(r):(w.kind==='pc'?'<span class="muted">idle</span>':`<span class="num">${w.inflight||0}/${w.slots||0}</span> slots busy`);
      const port=(String(w.url||'').match(/:(\d+)$/)||[])[1];
      const addr=[w.ip,w.kind!=='pc'&&port?':'+port:'',w.agent||w.version||''].filter(Boolean).join(' · ');
      rows.push(`<tr class="wrow ws-${S.key}" data-k="w:${esc(s.key)}:${esc(w.name)}">
        <td class="c-name ind"><div class="wcell"><span class="ico sm">${w.kind==='pc'?ICON.pc:ICON.gpu}</span><div class="ell"><b>${esc(w.name)}</b><span class="sub">${label}</span></div></div></td>
        <td class="c-st"><span class="pill ${S.cls}">${S.txt}</span></td>
        <td class="c-gpu hide-sm"><div class="ell" title="${esc(i.gpu)}">${esc(i.gpu)}</div></td>
        <td class="c-vram">${i.used!=null?vbar(i.used,i.tot):`<div class="ib"><span class="num">${i.tot!=null?i.tot+' GB':'—'}</span></div>`}</td>
        <td class="c-util r num"><span class="ml">util </span>${i.util!=null?Math.round(i.util)+'%':'—'}</td>
        <td class="c-mod hide-sm"><div class="ell">${i.models.length?i.models.slice(0,3).map(m=>`<span class="tag">${esc(m)}</span>`).join(' ')+(i.models.length>3?` <span class="muted">+${i.models.length-3}</span>`:''):'<span class="muted">none loaded</span>'}</div></td>
        <td class="c-act"><div class="ell">${act}</div></td>
        <td class="c-seen r num">${w.last_seen_s_ago!=null?AGO(now-w.last_seen_s_ago):'<span class="muted">—</span>'}</td>
        <td class="c-addr hide-sm mono"><div class="ell">${esc(addr)||'—'}</div></td></tr>`);
    });
  });
  setHTML($('#nt tbody'),rows.join('')||'<tr data-k="none"><td colspan="9" class="empty">No servers match.</td></tr>');
  document.querySelectorAll('#nt th.sortable').forEach(th=>{th.classList.toggle('sorted',th.dataset.k===NSORT.k);th.classList.toggle('asc',th.dataset.k===NSORT.k&&NSORT.asc)});
}
$('#nt tbody').addEventListener('click',e=>{const b=e.target.closest('button.caret');if(!b)return;const k=b.dataset.s;COLL.has(k)?COLL.delete(k):COLL.add(k);try{localStorage.setItem('fleet.collapsed',JSON.stringify([...COLL]))}catch(_){}renderNodes()});
document.querySelectorAll('#nt th.sortable').forEach(th=>th.onclick=()=>{const k=th.dataset.k;NSORT=NSORT.k===k?{k,asc:!NSORT.asc}:{k,asc:k==='name'||k==='state'};renderNodes()});

/* ---------- catalog & smoke test (renders only on user action) ---------- */
let CAT=null;
async function loadCatalog(){
  try{CAT=await (await fetch('/gpu/models')).json()}catch(e){return}
  fillSelect($('#chost'),(CAT.hosts||[]).map(h=>h.name),'All machines');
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

/* ---------- header: stable elements, text/class only when changed ---------- */
function setClass(el,c){if(el.className!==c)el.className=c}
function renderHeader(){
  const s=OV.status||'?';
  setClass($('#fleetpill'),'pill '+(s==='ok'?'p-ok':s==='degraded'?'p-warn':'p-bad'));
  setText($('#fleetpilltxt'),`${s.toUpperCase()} · ${OV.hosts_up??'?'}/${OV.hosts_total??'?'} up`);
}

/* ---------- loop ---------- */
async function loadHistory(){try{const h=await (await fetch('/gpu/history',{cache:'no-store'})).json();HIST=h.series||{};if(tab==='overview')renderGpuPanels()}catch(e){}}
async function tick(){
  try{
    const r=await fetch('/gpu/overview',{cache:'no-store'});if(!r.ok)throw new Error('HTTP '+r.status);
    OV=await r.json();lastOk=Date.now();
    renderHeader();
    if(tab==='overview'){renderKPIs(OV);renderHosts(OV);renderQueue(OV);renderTraffic(OV);renderGpuPanels()}
    if(tab==='models'){await loadRouterStats();renderModels()}
    setClass($('#live'),'live');
  }catch(e){setClass($('#live'),'live err');setText($('#livetxt'),'offline')}
}
function schedule(){clearTimeout(timer);timer=setTimeout(async()=>{if(!document.hidden){await tick();if(tab==='overview')loadMiniEvents();if(tab==='events')loadEvents();if(tab==='nodes')loadNodes()}schedule()},5000)}
setInterval(()=>{ // 1 s: only text nodes of [data-ago]/[data-until] and the freshness label change
  if(document.hidden)return;
  liveTick($('#tab-'+tab)); // hidden tabs are refreshed when shown
  if(lastOk){const a=Math.round((Date.now()-lastOk)/1000);setText($('#livetxt'),a<2?'live':(a<60?a+'s ago':dur(a)+' ago'));if(a>20)setClass($('#live'),'live stale')}
},1000);
setInterval(()=>{if(!document.hidden&&tab==='overview')loadHistory()},10000);
document.addEventListener('visibilitychange',()=>{if(!document.hidden){tick();schedule()}});
function show(t){
  tab=t;document.querySelectorAll('.tab').forEach(b=>{const on=b.dataset.tab===t;if(b.classList.contains('active')!==on)b.classList.toggle('active',on)});
  ['overview','nodes','models','events'].forEach(x=>$('#tab-'+x).classList.toggle('hide',x!==t));
  if(t==='overview'&&OV){renderKPIs(OV);renderHosts(OV);renderQueue(OV);renderTraffic(OV);loadHistory();loadMiniEvents();Object.values(charts).forEach(c=>c.resize())}
  if(t==='models')loadRouterStats(true).then(renderModels);
  if(t==='nodes')loadNodes();
  if(t==='events')loadEvents();
  liveTick($('#tab-'+t));
  history.replaceState(null,'','#'+t);
}
document.querySelectorAll('.tab').forEach(b=>b.onclick=()=>show(b.dataset.tab));
$('#toevents').onclick=e=>{e.preventDefault();show('events')};
['#msearch'].forEach(s=>$(s).oninput=renderModels);
['#fm','#fw','#fs','#fsite','#fst','#mactive'].forEach(s=>$(s).onchange=renderModels);
$('#msortsel').onchange=e=>{const k=e.target.value;msort={k,asc:['model','worker','server','site'].includes(k)};renderModels()};
$('#csearch').oninput=renderCatalog;$('#chost').onchange=renderCatalog;
$('#catalog').addEventListener('toggle',e=>{if(e.target.open&&!CAT)loadCatalog()});
$('#evhours').onchange=loadEvents;$('#evq').oninput=()=>{clearTimeout(evT);evT=setTimeout(loadEvents,300)};
matchMedia('(prefers-color-scheme: light)').addEventListener('change',()=>{Object.values(charts).forEach(c=>c.destroy());for(const k in charts)delete charts[k];for(const k in WCOL)delete WCOL[k];if(OV){renderTraffic(OV);renderGpuPanels()}});
renderEvCats();applyView();
(async()=>{await Promise.all([tick(),loadHistory()]);if(OV&&tab==='overview')renderHosts(OV);loadMiniEvents();schedule();
  const h=location.hash.slice(1);if(['nodes','models','events'].includes(h))show(h)})();
</script>
</body></html>"""
