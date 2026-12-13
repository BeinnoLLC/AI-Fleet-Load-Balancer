"""Fleet dashboard page served at /gpu and /gpu/dashboard (self-contained, no build step).

Data: /gpu/overview (hosts, queue, cached stats), /gpu/history (10 min GPU series),
/gpu/feed (filtered ops events), /gpu/models + /gpu/devices + /gpu/test (catalog and pinned diagnostics).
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
<!-- Fleet icon: concept 1a (isometric GPU die); copy this folder's files to /icons/ -->
<link rel="icon" href="/icons/favicon.ico" sizes="16x16 32x32 48x48">
<link rel="icon" type="image/svg+xml" href="/icons/icon-small.svg">
<link rel="icon" type="image/png" sizes="32x32" href="/icons/favicon-32.png">
<link rel="icon" type="image/png" sizes="16x16" href="/icons/favicon-16.png">
<link rel="apple-touch-icon" sizes="180x180" href="/icons/apple-touch-icon.png">
<link rel="manifest" href="/manifest.webmanifest">
<meta name="theme-color" content="#F7FAF9" media="(prefers-color-scheme: light)">
<meta name="theme-color" content="#0B1112" media="(prefers-color-scheme: dark)">

<style>
:root{
  --accent:#c9f500;--coral:#ff896d;--bg:#0b1112;--bg2:#0d1415;--card:#101718;--card2:#151e1f;--line:#253032;--line2:#536163;
  --fg:#f3f6f6;--fg2:#d1dada;--mut:#a0aeaf;--dim:#93a3a4;
  --blue:#58b4ff;--green:#28d5a0;--red:#ff647c;--amber:#eac36a;--purple:#bc94ff;--cyan:#43d9cb;--pink:#f17bc7;
  --glow:none;--track:#283537;--grad:none;--r:8px;--hover:#182325;--on-action:#182100;
}
:root[data-theme="light"]{
  --accent:#496900;--coral:#ad422c;--bg:#f7faf9;--bg2:#f0f5f3;--card:#fff;--card2:#f1f6f4;--line:#d7e1dd;--line2:#7b8c86;
  --fg:#14221e;--fg2:#354b43;--mut:#556b62;--dim:#5e726a;
  --blue:#1766b0;--green:#087b59;--red:#be2945;--amber:#8a600c;--purple:#7740b4;--cyan:#087b76;--pink:#b52f85;
  --glow:none;--track:#dfe9e4;--grad:none;--hover:#eaf2ee;--on-action:#fff;
}
*{box-sizing:border-box}
html{-webkit-text-size-adjust:100%}
body{margin:0;font:14px/1.5 Inter,ui-sans-serif,-apple-system,"Segoe UI",system-ui,sans-serif;color:var(--fg);
  background:var(--bg);
  min-height:100vh;padding:env(safe-area-inset-top) 0 2rem}
.num,.mono{font-variant-numeric:tabular-nums}
.mono{font-family:ui-monospace,SFMono-Regular,Menlo,monospace}
.wrap{max-width:1360px;margin:0 auto;padding:1.25rem 1.5rem}
/* ---------- header ---------- */
header{position:sticky;top:0;z-index:20;backdrop-filter:saturate(1.1) blur(10px);-webkit-backdrop-filter:saturate(1.1) blur(10px);
  background:color-mix(in srgb,var(--bg) 88%,transparent);border-bottom:1px solid var(--line)}
.hdr{display:flex;align-items:center;gap:1rem;flex-wrap:wrap;max-width:1360px;margin:0 auto;padding:.75rem 1.5rem}
.brand{display:flex;align-items:center;gap:.7rem;min-width:0}
.logo{width:32px;height:32px;border-radius:9px;display:grid;place-items:center;flex:none;
  background:var(--accent)}
.logo svg{width:18px;height:18px;color:var(--bg)}
.brand h1{font-size:1rem;margin:0;font-weight:700;letter-spacing:-.01em;white-space:nowrap}
.brand .sub{font-size:.72rem;color:var(--mut);white-space:nowrap}
.hdr-right{margin-left:auto;display:flex;align-items:center;gap:.6rem;flex-wrap:wrap}
.tabs{display:flex;gap:2px;background:transparent;border:1px solid var(--line);border-radius:10px;padding:3px}
.tab{appearance:none;border:0;background:none;color:var(--mut);font:600 .8rem/1 inherit;padding:.48rem .8rem;border-radius:7px;cursor:pointer;transition:color .15s,background .15s}
.tab:hover{color:var(--fg);background:color-mix(in srgb,var(--card2) 70%,transparent)}
.tab.active{background:color-mix(in srgb,var(--accent) 8%,var(--card));color:var(--accent);box-shadow:inset 0 -2px var(--accent)}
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
.card{background:var(--card);border:1px solid var(--line);border-radius:var(--r);box-shadow:var(--glow);padding:1rem 1.1rem;min-width:0}
.card h2{margin:0 0 .85rem;font-size:.72rem;font-weight:700;color:var(--mut);text-transform:uppercase;letter-spacing:.08em;display:flex;align-items:center;gap:.5rem}
.card h2 .r{margin-left:auto;text-transform:none;letter-spacing:0;font-weight:500}
.section-title{font-size:.78rem;font-weight:700;color:var(--mut);text-transform:uppercase;letter-spacing:.09em;margin:1.6rem 0 .7rem;display:flex;align-items:center;gap:.6rem}
.section-title:first-child{margin-top:.2rem}
.section-title .r{margin-left:auto;font-weight:500;text-transform:none;letter-spacing:0}
/* ---------- KPI ---------- */
.kpis{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:.8rem}
@media (max-width:1000px){.kpis{grid-template-columns:repeat(3,minmax(0,1fr))}}
.kpi{position:relative;overflow:hidden;padding:.9rem 1rem .8rem;background:var(--card)}
.kpi .k{font-size:.69rem;color:var(--mut);font-weight:600;text-transform:uppercase;letter-spacing:.06em}
.kpi .v{font-size:1.75rem;font-weight:700;letter-spacing:-.02em;margin-top:.2rem;line-height:1.1}
.kpi .v small{font-size:.78rem;font-weight:600;color:var(--mut);margin-left:.2rem}
.kpi .s{font-size:.72rem;color:var(--mut);margin-top:.2rem;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.kpi svg.spark{display:block;width:calc(100% + 2rem);height:34px;margin:.5rem -1rem -.8rem;opacity:.85;pointer-events:none}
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
.test-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:1rem}
.test-grid label{display:flex;flex-direction:column;gap:.4rem;min-width:0}
.test-grid .wide{grid-column:1/-1}
.test-grid select,.test-grid textarea,.test-grid input{width:100%;min-width:0;max-width:100%;background:var(--card2);color:var(--fg);border:1px solid var(--line2);border-radius:7px;padding:.65rem}
#t-result,#device-detail pre{white-space:pre-wrap;overflow-wrap:anywhere;word-break:break-word;max-width:100%;font-family:inherit}
.state-legend,#t-states{display:flex;flex-wrap:wrap;gap:.5rem;margin:.7rem 0}
.state-ico{border:1px solid var(--line2);border-radius:6px;padding:.25rem .5rem;font-size:.8rem}
#t-result[data-state="error"]{border-color:var(--red)}
#t-result[data-state="ok"]{border-color:var(--green)}
#t-result[data-state="running"]:before{content:"";display:inline-block;width:1em;height:1em;border:2px solid var(--mut);border-top-color:var(--blue);border-radius:50%;animation:spin 1s linear infinite;margin-right:.5em}
@keyframes spin{to{transform:rotate(360deg)}}
main,section,.card,.toolbar{min-width:0;max-width:100%}
.tabs{flex-wrap:wrap}.tbl-wrap{max-width:100%;overflow-x:auto}
@media(max-width:600px){.test-grid{grid-template-columns:minmax(0,1fr)}header{flex-wrap:wrap}nav.tabs{max-width:100%}.toolbar>*{min-width:0;max-width:100%}}

.hosts,.servers{grid-template-columns:repeat(auto-fit,minmax(min(100%,320px),1fr))}
.device-card{display:flex;flex-direction:column;gap:.7rem;overflow-wrap:anywhere}
.device-heading{display:flex;flex-wrap:wrap;gap:.3rem .8rem;align-items:baseline}
.device-heading b{font-size:1.05rem}.device-heading .muted{font-size:.75rem}
a{color:var(--blue)}
.device-states,.gpu-readings{display:flex;flex-wrap:wrap;gap:.5rem}
.device-models,.gpu-readings,.gpu-success{font-size:.76rem}
.state-legend{grid-column:1/-1;font-size:.75rem;overflow-wrap:anywhere}
.state-ico{display:inline-grid;place-items:center;width:2rem;height:2rem;padding:0;border:1px solid currentColor;background:color-mix(in srgb,currentColor 9%,var(--card));font-weight:700}
.brand{flex-wrap:wrap}.hdr-right{min-width:0;max-width:100%}.tabs{min-width:0;max-width:100%}
.section-title,.card h2{flex-wrap:wrap}.g2{min-width:0}
#et,#et tbody,#miniev table,#miniev tbody{display:block;width:100%}
#et thead{display:none}
#et tr,#miniev tr{display:flex;flex-wrap:wrap;gap:.4rem .8rem;padding:.65rem;border-bottom:1px solid var(--line);min-width:0}
#et td,#miniev td{display:block;min-width:0;max-width:100%;border:0;padding:0;white-space:normal!important;overflow-wrap:anywhere}
#et .why,#miniev .why{flex:1 1 100%;min-width:0;max-width:100%;white-space:normal}
#et .hide-sm{display:block}
.evscroll>.tbl-wrap{position:static}.evscroll{max-height:360px;overflow-y:auto;min-height:0}
@media(max-width:600px){.hdr,.wrap{padding-left:1rem;padding-right:1rem}.brand .sub{white-space:normal}.brand #fleetpill{min-width:0}.hdr-right{margin-left:0}.tab{padding:.45rem .55rem}.g2{grid-template-columns:minmax(0,1fr)}.qstats{grid-template-columns:minmax(0,1fr)}.card h2 .r{margin-left:0}.kpis{grid-template-columns:repeat(2,minmax(0,1fr))}}
.detail-grid,.detail-identity{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,280px),1fr));gap:1rem;margin:1rem 0}
#device-detail{min-width:0;overflow-wrap:anywhere}
.detail-grid>*{min-width:0}.detail-chart{padding:1rem}.detail-chart h3{margin:0 0 .4rem}
.detail-identity dd{margin:.3rem 0}.detail-identity dt,.detail-event time{color:var(--mut);font-size:.8rem}
.detail-nav{display:flex;align-items:center;flex-wrap:wrap;gap:1rem;margin:1rem 0}
.detail-plot{display:block;width:100%;height:auto;color:var(--mut)}.detail-plot text{fill:currentColor;font-size:10px}
.detail-empty{min-height:150px;display:grid;place-items:center;color:var(--mut)}
.detail-event{display:grid;gap:.3rem;border-bottom:1px solid var(--line);padding:.8rem 0}.detail-event p{margin:0;white-space:pre-wrap}
.detail-models{max-height:320px;overflow:auto}.detail-models article{padding:.5rem 0;border-bottom:1px solid var(--line)}
.kpi .v{color:var(--fg);font-size:1.6rem;font-weight:600}.delta{font-size:.72rem;margin:.35rem 0}
.legend i,.fvleg i,.wdot{border-radius:50%}.toolbar label{display:flex;align-items:center;gap:.4rem;min-width:0;max-width:100%;color:var(--mut);font-size:.78rem}
.toolbar select{min-width:0;max-width:100%}.toolbar input{min-width:0}.chipbtn.on{color:var(--accent);border-color:var(--accent)}
#overview-charts{grid-template-columns:repeat(3,minmax(0,1fr))}#overview-charts .card{padding:.8rem}
#traffic-plot .card,#minute-plot .card{padding:0;border:0;box-shadow:none;background:none}
#traffic-plot svg{width:100%;display:block}#overview-charts h3{overflow-wrap:anywhere}#overview-charts .detail-plot text,#minute-plot .detail-plot text{font-size:16px}.plot-note{font-size:.74rem;color:var(--mut);margin:.5rem 0}
@media(max-width:800px){#overview-charts{grid-template-columns:minmax(0,1fr)}.toolbar label{flex:1 1 140px}.toolbar label select{width:100%}}

.usage-bar{position:relative;isolation:isolate;overflow:hidden;border:1px solid var(--line);border-radius:4px;margin:5px 0;padding:3px 6px;font-size:12px;min-width:0;background:var(--bg)}
.usage-bar span{position:relative;z-index:1}.usage-bar i{position:absolute;inset:0;z-index:0;opacity:.28;background:var(--green)}.usage-bar[data-level="warn"] i{background:var(--amber)}.usage-bar[data-level="crit"] i{background:var(--red)}.usage-bar[data-level="none"]{border-style:dashed}
#t-table{width:100%;table-layout:fixed}#t-table td,#t-table th{white-space:normal;overflow-wrap:anywhere;padding:9px}#t-table .t-row{cursor:pointer}#t-table pre{white-space:pre-wrap;overflow-wrap:anywhere;max-width:100%;font-size:12px}#t-prompt{width:100%;box-sizing:border-box;margin:8px 0}#tab-tests .toolbar{flex-wrap:wrap}#tab-tests select{max-width:100%}
@media(max-width:600px){#t-table,#t-table tbody,#t-table tr,#t-table td{display:block;width:100%;box-sizing:border-box}#t-table thead{display:none}#t-table tr.t-row{border:1px solid var(--line);border-radius:8px;margin:10px 0;padding:8px}#t-table td{padding:4px}#t-table td[data-label]::before{content:attr(data-label) ': ';font-weight:600}#t-table tr.hide{display:none}}

.theme-sun{display:none}[data-theme="dark"] .theme-sun{display:block}[data-theme="dark"] .theme-moon{display:none}
.view-toggle[aria-pressed="true"] .view-list,.view-toggle[aria-pressed="false"] .view-grid{display:none}
.view-toggle{display:inline-flex;align-items:center;justify-content:center;margin-left:.6rem;padding:.5rem}
.models-chip{padding:4px 8px;border:1px solid var(--line);border-radius:6px;font-size:.75rem}
#hosts.list-view,#servers.list-view,#overview-charts.list-view,#d-charts.list-view,#d-gpus.list-view{grid-template-columns:minmax(0,1fr)}
@media(max-width:500px){#hosts,#servers{grid-template-columns:minmax(0,1fr)!important}.device-card{padding:1rem}.gpu-success{overflow-wrap:anywhere}main,.section,.device-card,.gpu{min-width:0;max-width:100%;box-sizing:border-box}}

.device-card{border-radius:8px;padding:1rem;background:var(--card);box-shadow:none}
#t-modal{width:min(620px,calc(100vw - 32px));box-sizing:border-box;background:var(--card);color:var(--fg);border:1px solid var(--line);border-radius:12px;padding:24px;max-height:85vh;overflow:auto}
#t-modal::backdrop{background:#0006}#t-modal progress{width:100%;accent-color:var(--accent)}
.t-lane{padding:12px 0;border-bottom:1px solid var(--line);overflow-wrap:anywhere}.t-lane p{margin:6px 0;color:var(--mut)}
.t-spinner{display:inline-block;width:12px;height:12px;border:2px solid var(--line);border-top-color:var(--accent);border-radius:50%;animation:spin 1s linear infinite}
#t-pill{position:fixed;right:16px;bottom:16px;z-index:100;background:var(--card);color:var(--fg);border:1px solid var(--line);border-radius:24px;padding:12px 20px;max-width:calc(100vw - 32px)}

@media(max-width:600px){#ht,#nt{table-layout:fixed;width:100%}.lt td{overflow-wrap:anywhere}.lt .ell{white-space:normal;overflow-wrap:anywhere}.sgrp{flex-wrap:wrap}.server,.worker,.host{min-width:0}.stats3{grid-template-columns:repeat(2,minmax(0,1fr))}.tbl-wrap{overflow-x:clip}}
/* Shared table and card treatment across Overview, Nodes, Tests and details. */
a{text-decoration:none}a:hover{text-decoration:underline}
.btn{background:var(--accent);color:var(--on-action);font-weight:600;border-radius:6px}
.view-toggle,#theme-toggle{background:var(--card);color:var(--mut);border:1px solid var(--line)}
.tab.active{color:var(--accent);background:color-mix(in srgb,var(--accent) 9%,var(--card));box-shadow:inset 0 -2px var(--accent)}
.card,.gpu,.worker,.gp,.st,.banner{border-radius:var(--r);box-shadow:none}
.host.st-bad,.host.st-warn,.worker.ws-user,.worker.ws-circuit,.worker.ws-busy{border-color:var(--line)}
.tbl-wrap{margin:0;overflow:visible;border:1px solid var(--line);border-radius:var(--r);background:var(--card)}
table{table-layout:fixed}th{position:static;background:var(--card2);font-weight:500;letter-spacing:.06em}
th:first-child{border-top-left-radius:var(--r)}th:last-child{border-top-right-radius:var(--r)}
td,th,table.lt td,table.lt th{padding:.75rem .65rem;overflow-wrap:anywhere;white-space:normal}
table.lt tr.wrow td{height:auto;padding-top:.75rem;padding-bottom:.75rem}
tbody tr:hover td{background:var(--hover)}
#hlistwrap,#ntwrap{padding:0;border:0;background:none}#fleetvram2{padding:.75rem}
#ht .c-name,#nt .c-name{width:auto;max-width:none}.lt .c-st{width:auto}.lt .ell{white-space:normal;overflow-wrap:anywhere}
#ht th:first-child,#nt th:first-child{width:17%}#ht th:nth-child(2),#nt th:nth-child(2){width:12%}
#ht th:nth-child(5),#nt th:nth-child(5){width:16%}#ht th:nth-child(10),#nt th:nth-child(6){width:13%}
#ht th:nth-child(4),#ht th:nth-child(6),#ht .c-vsp,#ht .c-usp{display:none}
.lt tr.ws-user td:first-child,.lt tr.ws-circuit td:first-child,.lt tr.ws-busy td:first-child{box-shadow:none}
.ib{display:flex;flex-wrap:wrap;min-width:0}.ib .bar{flex:1 1 100%;height:3px}.lt svg.spark{max-width:100%}
.f-mem,.f-util{background:var(--accent)}.f-hot{background:var(--amber)}
.models-chip,.gpu-chip,.vram-chip,.sr{display:inline-block;max-width:100%;padding:.15rem .5rem;border:1px solid var(--line);border-radius:999px;font-size:.72rem;font-weight:500;line-height:1.5;white-space:normal;overflow-wrap:anywhere;background:var(--card2);color:var(--fg2)}
.models-chip:hover{border-color:var(--accent);color:var(--accent)}.gpu-chip a{color:inherit}
.gpu-success{display:block;font-size:.68rem;margin-top:.4rem}.gpu-success .muted{display:block;margin-top:.2rem}
.last-tested{display:block;font-size:.7rem;margin-top:.4rem}
.status-dot{display:inline-block;flex:none;width:7px;height:7px;border-radius:50%;background:var(--mut)}
.status-dot.available{background:var(--green)}.status-dot.user,.status-dot.busy{background:var(--amber)}.status-dot.offline,.status-dot.circuit{background:var(--red)}
.state-ico{width:18px;height:18px;font-size:10px;border:0;border-radius:4px}.device-states{gap:4px;margin-top:.35rem}
.state-legend{font-size:.68rem;color:var(--mut);gap:.6rem}.device-card .gpu{background:transparent;padding:.6rem 0;border:0;border-top:1px solid var(--line);border-radius:0}
.device-footer{display:flex;align-items:center;justify-content:space-between;gap:.5rem;color:var(--mut);font-size:.75rem}
.usage-bar{border:0;border-radius:0;background:none;padding:0 0 7px;margin:.35rem 0;font-size:.7rem;color:var(--mut)}
.usage-bar::after{content:"";position:absolute;bottom:0;left:0;right:0;height:3px;background:var(--track);z-index:-1;border-radius:999px}
.usage-bar i{top:auto;bottom:0;height:3px;opacity:1;border-radius:999px;background:var(--accent)}
#d-gpus{display:block}#d-gpus .gpu-table{display:none}#d-gpus.list-view .gpu-table{display:block}#d-gpus.list-view .gpu-cards{display:none}
.detail-models{overflow-y:auto;overflow-x:clip}.detail-identity{border:1px solid var(--line);border-radius:var(--r);padding:1rem;background:var(--card)}
@media(max-width:1000px){
  table.lt,table.lt tbody{display:block;width:100%}table.lt thead{display:none}
  table.lt tr.wrow{display:block;margin:0!important;padding:.75rem;border-left:0!important;border-bottom:1px solid var(--line)}
  table.lt tr.wrow td,table.lt tr.wrow td.hide-sm,table.lt tr.wrow .c-mod,table.lt tr.wrow .c-act,table.lt tr.wrow .c-seen{display:grid!important;grid-template-columns:minmax(0,7rem) minmax(0,1fr);gap:.6rem;width:100%;height:auto;max-width:none;padding:.35rem 0;border:0;text-align:left;white-space:normal;grid-area:auto}
  table.lt tr.wrow td::before{content:attr(data-label);color:var(--mut);font-size:.7rem;font-weight:500}
  table.lt tr.wrow td>*{min-width:0;max-width:100%;grid-column:2}table.lt tr.wrow td::before{grid-column:1;grid-row:1}
  table.lt tr.wrow .c-vsp,table.lt tr.wrow .c-usp{display:none!important}
  table.lt tr.srow,table.lt tr.srow td{display:block}table.lt .ml{display:none}
  table.lt .c-st .sub{display:block}.sgrp .smeta,.sgrp .sl{display:flex}.sgrp .cnt{width:100%;margin:0}
}
@media(max-width:600px){
  .tbl-wrap{overflow:visible}table,tbody{display:block;width:100%}thead{display:none}
  tr{display:block;border-bottom:1px solid var(--line);padding:.65rem}tr:last-child{border-bottom:0}
  td{display:block;width:100%;border:0;white-space:normal;overflow-wrap:anywhere;min-width:0}
  td[data-label]::before{content:attr(data-label) ': ';font-size:.7rem;color:var(--mut)}
  #t-table tr.t-row{margin:0;border:0;border-bottom:1px solid var(--line);border-radius:0}
  #t-table td[data-label],#d-gpus td[data-label],.detail-models td[data-label]{display:grid;grid-template-columns:minmax(0,7rem) minmax(0,1fr);gap:.5rem;text-align:left}
  #t-table td[data-label]::before,#d-gpus td[data-label]::before,.detail-models td[data-label]::before{content:attr(data-label);font-weight:500}
  #t-table td>* ,#d-gpus td>*{min-width:0;max-width:100%}.detail-models{max-height:none}
  .why{min-width:0}.pill{white-space:normal}.sgrp>*{min-width:0;max-width:100%}.workers{padding-left:0;border-left:0}
}
.card h2{font-size:.94rem;color:var(--fg);text-transform:none;letter-spacing:0;font-weight:600}
.section-title{font-size:.9rem;text-transform:none;letter-spacing:0;color:var(--fg2)}
.kpi .k{font-size:.78rem;text-transform:none;letter-spacing:0;font-weight:500}
.kpi .v{font-size:1.85rem;letter-spacing:-.035em}
.tabs{border-color:transparent;border-bottom-color:var(--line);border-radius:0;padding:0;gap:.25rem}
.tab{border-radius:5px 5px 0 0;padding:.65rem .85rem}
.btn:hover:not(:disabled){filter:brightness(1.08)}
.btn.ok,.btn.err{color:var(--bg)}
:root[data-theme="light"] .btn.ok,:root[data-theme="light"] .btn.err{color:#fff}
button:focus-visible,a:focus-visible,input:focus-visible,select:focus-visible,summary:focus-visible{outline:2px solid var(--accent);outline-offset:3px}
input.in:focus-visible,select.in:focus-visible{outline-color:var(--accent);outline-offset:2px}
input[type="checkbox"]{accent-color:var(--accent)}
@media(max-width:600px){.tab{padding:.65rem .55rem}.tab,.btn,.chipbtn{min-height:44px}.tabs{flex-wrap:wrap}.card h2{flex-wrap:wrap}.toolbar .in{min-height:44px;font-size:16px}}
@media(prefers-reduced-motion:reduce){*,*::before,*::after{animation-duration:.01ms!important;animation-iteration-count:1!important;transition-duration:.01ms!important}}
@media(forced-colors:active){.tab.active{border-bottom:2px solid Highlight}.btn,.pill,.card{border:1px solid CanvasText}}
</style></head>
<body>
<header><div class="hdr">
  <div class="brand">
    <div class="logo"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="4" width="18" height="6" rx="2"/><rect x="3" y="14" width="18" height="6" rx="2"/><path d="M7 7h.01M7 17h.01"/></svg></div>
    <div><h1>Ollama Fleet</h1><div class="sub" id="subline">load balancer · fair priority queue</div></div>
    <span id="fleetpill" class="pill p-dim"><span id="fleetpilltxt">…</span></span>
  </div>
  <div class="hdr-right">
    <button id="theme-toggle" class="btn" aria-label="Toggle theme" title="Toggle theme"><svg viewBox="0 0 24 24" width="20" height="20" aria-hidden="true"><g class="theme-sun" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="4"/><path d="M12 1v3m0 16v3M1 12h3m16 0h3M4 4l2 2m12 12 2 2M4 20l2-2M18 6l2-2"/></g><path class="theme-moon" fill="currentColor" d="M20 16A9 9 0 0 1 8 4a9 9 0 1 0 12 12"/></svg></button>
    <nav class="tabs" role="tablist">
      <button class="tab active" data-tab="overview">Overview</button>
      <button class="tab" data-tab="nodes">Nodes</button>
      <button class="tab" data-tab="models">Models</button>
      <button class="tab" data-tab="tests">Tests</button>
      <button class="tab" data-tab="events">Events</button>
    </nav>
    <span class="live" id="live"><i></i><span id="livetxt">connecting…</span></span>
  </div>
</div></header>

<dialog id="t-modal" aria-labelledby="t-modal-title"><h2 id="t-modal-title">Test progress</h2><progress id="t-modal-progress" value="0" max="1"></progress><p id="t-modal-count" aria-live="polite"></p><div id="t-lanes"></div><div class="toolbar"><button class="btn" id="t-modal-stop">Stop</button><button class="btn" id="t-modal-min">Minimize</button></div></dialog><button id="t-pill" class="hide" aria-label="Restore test progress"></button>
<main class="wrap">
<!-- ================= OVERVIEW ================= -->
<section id="tab-overview">
  <div class="toolbar hide"><label>Traffic range <select id="o-range" class="in"><option value="1">Last hour</option><option value="6">Last 6 hours</option><option value="24" selected>Last 24 hours</option></select></label><span class="muted">Recorded fleet activity · 30-minute buckets</span></div>
  <div class="kpis" id="kpis"></div>

  <div class="section-title">Workers <span class="r muted" id="hostsnote"></span><button class="view-toggle btn" data-view-target="overview" aria-label="Toggle grid/list view" title="Toggle grid/list view" aria-pressed="false"><svg viewBox="0 0 24 24" width="20" height="20" aria-hidden="true"><path class="view-grid" fill="none" stroke="currentColor" stroke-width="2" d="M3 3h6v6H3zM15 3h6v6h-6zM3 15h6v6H3zM15 15h6v6h-6z"/><path class="view-list" fill="none" stroke="currentColor" stroke-width="2" d="M3 5h18M3 12h18M3 19h18"/></svg></button></div>
  <div class="card" id="hlistwrap"><div id="fleetvram2" class="fv"></div>
    <div class="tbl-wrap"><table id="ht" class="lt"><thead><tr>
      <th>Worker</th><th>State</th><th>VRAM</th><th class="hide-sm">VRAM · 10 m</th><th class="r">Usage / success</th><th class="hide-sm">Util · 10 m</th>
      <th class="r hide-sm">Temp</th><th class="r hide-sm">Slots</th><th class="r hide-sm">TTFT p50</th><th>Models</th><th class="r hide-sm">15 m req</th>
    </tr></thead><tbody></tbody></table></div></div>
  <div class="state-legend">G Gizmo · I installer · H heartbeat · ▶ inference · U user · gray unknown</div><div class="hosts" id="hosts"></div>

  <div class="section-title">Traffic</div>
  <div class="g2">
    <div class="card"><h2>Request outcomes <span class="r legend"><span><i style="background:var(--blue)"></i>Successful</span><span><i style="background:var(--pink)"></i>Errors</span><span><i style="background:var(--purple)"></i>Shed</span></span></h2>
      <canvas id="c-traffic" hidden></canvas><div id="traffic-plot"></div></div>
    <div class="card"><h2>Admission queue <span class="r" id="qpill"></span></h2>
      <div class="qstats" id="qstats"></div>
      <canvas id="c-minute" hidden></canvas><div id="minute-plot"></div>
    </div>
  </div>
  <div class="toolbar hide" style="margin-top:1rem"><label>GPU series <select id="o-gpu" class="in"><option value="">No recorded GPUs</option></select></label><label>GPU window <select id="o-gpu-range" class="in"><option value="2">Last 2 minutes</option><option value="10" selected>Last 10 minutes</option></select></label><span class="muted">Short-retention samples · gaps are not interpolated</span></div>
  <button class="view-toggle btn hide" data-view-target="charts" aria-label="Toggle grid/list view" title="Toggle grid/list view" aria-pressed="false"><svg viewBox="0 0 24 24" width="20" height="20" aria-hidden="true"><path class="view-grid" fill="none" stroke="currentColor" stroke-width="2" d="M3 3h6v6H3zM15 3h6v6h-6zM3 15h6v6H3zM15 15h6v6h-6z"/><path class="view-list" fill="none" stroke="currentColor" stroke-width="2" d="M3 5h18M3 12h18M3 19h18"/></svg></button>
  <div id="overview-charts" class="detail-grid hide"></div>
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
    <button class="view-toggle btn" data-view-target="nodes" aria-label="Toggle grid/list view" title="Toggle grid/list view" aria-pressed="false"><svg viewBox="0 0 24 24" width="20" height="20" aria-hidden="true"><path class="view-grid" fill="none" stroke="currentColor" stroke-width="2" d="M3 3h6v6H3zM15 3h6v6h-6zM3 15h6v6H3zM15 15h6v6h-6z"/><path class="view-list" fill="none" stroke="currentColor" stroke-width="2" d="M3 5h18M3 12h18M3 19h18"/></svg></button>
  </div>
  <div class="card" id="ntwrap"><div class="tbl-wrap"><table id="nt" class="lt"><thead><tr>
    <th class="sortable" data-k="name">Name</th><th class="sortable" data-k="state">Status</th><th class="hide-sm">GPU</th>
    <th class="sortable" data-k="vram">VRAM</th><th class="sortable r" data-k="util">Usage / success</th><th class="sortable hide-sm" data-k="models">Models</th>
    <th>Activity</th><th class="sortable r" data-k="seen">Last seen</th><th class="hide-sm">Address</th>
  </tr></thead><tbody></tbody></table></div></div>
  <div class="state-legend">G Gizmo · I installer · H heartbeat · ▶ inference · U user · gray unknown</div><div class="servers" id="servers"></div>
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
    <summary>Model catalog</summary>
    <div class="toolbar" style="margin-top:.8rem">
      <input class="in" id="csearch" placeholder="Search catalog…" style="flex:1;max-width:260px">
      <select class="in" id="chost"><option value="">All machines</option></select>
    </div>
    <div class="tbl-wrap"><table id="ct"><thead><tr><th>Machine</th><th>Model</th><th class="hide-sm">Details</th><th class="r">Size</th><th></th></tr></thead><tbody></tbody></table></div>
  </details>
</section>

<section id="tab-tests" class="hide">
  <h2>Tests</h2>
  <div class="toolbar">
    <label>Prompt <select id="t-preset"><option value="ping">Quick ping</option></select></label>
    <label>Controller <select id="t-controller-filter"><option value="*">All devices</option></select></label>
    <button id="t-run-all" class="btn">Test all</button><button id="t-stop" class="btn" disabled>Stop</button>
    <span id="t-progress" role="status" aria-live="polite">0 of 0</span>
  </div>
  <textarea id="t-prompt" class="hide" rows="3" aria-label="Custom prompt" placeholder="Custom prompt"></textarea>
  <table id="t-table"><thead><tr><th>PC / device</th><th>GPU</th><th>Model</th><th>Result</th><th>Latency</th><th>tok/s</th><th>Test</th></tr></thead><tbody></tbody></table>
</section>
<section id="device-detail" class="hide card" style="padding:1rem"></section>
<!-- ================= EVENTS ================= -->
<section id="tab-events" class="hide">
  <div class="toolbar" id="evcats"></div>
  <div class="toolbar">
    <select class="in" id="evhours"><option value="1">last hour</option><option value="6">last 6 h</option><option value="24" selected>last 24 h</option><option value="168">last 7 days</option></select>
    <label>Device <select class="in" id="evdevice"><option value="">All devices</option></select></label>
    <label>GPU <select class="in" id="evgpu"><option value="">All GPUs</option></select></label>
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
const PAL=()=>[css('--blue'),css('--pink'),css('--cyan'),css('--coral'),css('--purple'),css('--mut')];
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
  const window=trafficWindow(d,Number($('#o-range').value));
  const sum=key=>window.rows.length&&window.rows.every(r=>Number.isFinite(r[key]))?window.rows.reduce((v,r)=>v+r[key],0):null;
  const requests=sum('requests'),errors=sum('errors');
  setHTML($('#kpis'),[
    kpi('Requests · '+$('#o-range').value+'h',fmtN(requests),'Completed outcomes'+periodDelta(window.rows,window.previous,'requests'),requests==null?'':spark(window.rows.map(r=>r.requests),B)),
    kpi('Success rate',requests>0&&errors!=null?fmtPct(100*(requests-errors)/requests):'—','Successful / completed requests',spark(window.rows.filter(r=>r.requests>0&&Number.isFinite(r.errors)).map(r=>100*(r.requests-r.errors)/r.requests),C,{max:100})),
    kpi('Errors · '+$('#o-range').value+'h',fmtN(errors),'Recorded errors'+periodDelta(window.rows,window.previous,'errors'),errors==null?'':spark(window.rows.map(r=>r.errors),R)),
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
    <div class="meter"><span class="l">Util</span><div class="bar"><i class="f-util" style="width:${u}%"></i></div><span class="vv num">${Math.round(u)}%</span></div>${usageBar('gpu_util',u)}${hostSuccess(h,g)}${sp}</div>`;
}
function loadedBlock(h){return modelChip(h)}
function hostCard(h,hs,srv){return deviceCard(cardDevice(h,srv))}
function cardDevice(h,site){
  return enrolledDevice(h)||{id:h.device_id||h.node_id||'server:'+h.name,name:h.name,site:site||h.site||'home',kind:h.kind||'server',
    states:{heartbeat_online:h.online,inference_ready:h.online,user_active:h.yielded||h.customer_active},
    gpus:workerGpus(h).map(g=>({...g,gpu_util_pct:g.utilization_pct,vram_used_mb:g.memory_used_mb,vram_total_mb:g.memory_total_mb,gpu_temp_c:g.temperature_c})),models:h.models||[]};
}
function overviewHosts(){
  const hs=[...(OV?.hosts||[])].filter(h=>!isTunnel(h));
  for(const d of DEV.devices.filter(d=>d.site!=='home'))hs.push({name:d.name,device_id:d.id,kind:d.kind,online:d.states.heartbeat_online,customer_active:d.states.user_active,models:d.models,models_count:d.models.length,gpus:d.gpus.map(g=>({...g,memory_used_mb:g.vram_used_mb,memory_total_mb:g.vram_total_mb,utilization_pct:g.gpu_util_pct,temperature_c:g.gpu_temp_c})),url:'',site:d.site});
  return hs;
}
function renderHosts(d=OV){
  if(!d)return;
  if(VIEW.overview==='list'){renderHostList();return}
  const hs=d.stats?.hosts||{};
  setHTML($('#hosts'),overviewHosts().map(h=>hostCard(h,hs[h.name],h.site)).join(''));
  setText($('#hostsnote'),overviewHosts().length+' hosts');
}
function enrolledDevice(h){return DEV.devices.find(d=>d.id===h.device_id||d.id===h.node_id||d.name===h.name)}
function modelChip(h){const d=enrolledDevice(h);return `<a class="models-chip" href="#device/${encodeURIComponent(d?.id||'server:'+h.name)}">${d?.models?.length??h.models_count??h.models?.length??0} models</a>`}
function hostAdditions(h){const d=enrolledDevice(h);return d?`<div class="device-states">${stateIcons(d)}</div>`:''}
function hostSuccess(h,g){const d=enrolledDevice(h),gpu=d?.gpus.find(x=>x.index===g?.index);return successCell(gpu||{})}
function hostTested(h){return lastTested(enrolledDevice(h)||{})}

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
function trafficWindow(d,hours){
  const tr=d.stats?.trend_30m_24h||{},end=(d.stats?.generated_at??d.ts??Date.now()/1000)*1000,n=hours*2;
  const rows=(tr.requests||[]).map((v,i)=>({t:end-((tr.requests.length-i)*1800e3),requests:v,errors:tr.errors?.[i],sheds:tr.sheds?.[i]}));
  return {rows:rows.slice(-n),previous:rows.length>=2*n?rows.slice(-2*n,-n):[],end};
}
function periodDelta(rows,previous,key){
  if(!rows.length||rows.length!==previous.length||![...rows,...previous].every(r=>Number.isFinite(r[key])))return '';
  const sum=a=>a.reduce((v,r)=>v+r[key],0),before=sum(previous),after=sum(rows);
  if(!before)return '';
  const change=100*(after-before)/before;
  return `<div class="delta ${change>=0?'good':'bad'}">${change>=0?'↑':'↓'} ${Math.abs(change).toFixed(1)}% vs previous period</div>`;
}
function renderTraffic(d){
  const hours=Number($('#o-range').value),w=trafficWindow(d,hours),rows=w.rows;
  const h={range:hours+'h',since:new Date(w.end-hours*3600e3).toISOString(),until:new Date(w.end).toISOString(),bucket_s:1800};
  const valid=rows.filter(r=>[r.requests,r.errors,r.sheds].every(Number.isFinite));
  let plot='<div class="detail-empty">No data in this time range</div>';
  if(valid.length){
    const max=Math.max(1,...valid.map(r=>r.requests+r.sheds)),bw=480/Math.max(1,rows.length);
    plot=`<svg class="detail-plot" viewBox="0 0 560 180" role="img" aria-label="Stacked request outcomes, count per 30 minutes">
      <path d="M48 20V140H530" fill="none" stroke="var(--line)"/><text x="4" y="24">${max}</text><text x="4" y="140">0</text>
      ${rows.map((r,i)=>{if(!valid.includes(r))return '';let y=140;return [r.requests-r.errors,r.errors,r.sheds].map((v,j)=>{const height=v/max*112;y-=height;return `<rect x="${48+i*bw}" y="${y}" width="${Math.max(1,bw-2)}" height="${height}" fill="var(${['--blue','--pink','--purple'][j]})"><title>${esc(new Date(r.t).toLocaleString())} · ${['Successful','Errors','Shed'][j]}: ${v} count</title></rect>`}).join('')}).join('')}
      <text x="48" y="166">${esc(new Date(h.since).toLocaleString())}</text><text x="530" y="166" text-anchor="end">${esc(new Date(h.until).toLocaleString())}</text></svg>`;
  }
  setHTML($('#traffic-plot'),plot+'<p class="plot-note">Count / 30 min · '+hours+'h · shed requests shown separately from completed outcomes</p>');
  const points=rows.filter(r=>r.requests>0&&Number.isFinite(r.errors)).map(r=>[new Date(r.t).toISOString(),100*(r.requests-r.errors)/r.requests]);
  setHTML($('#minute-plot'),detailChart('success_rate',{unit:'%',collected:rows.length>0,points},h)+'<p class="plot-note">Successful / completed requests · empty buckets have no success rate</p>');
  renderOverviewGpu();
}
function overviewSamples(series,field,start,end,mul){
  const times=series.t||[],values=series[field]||[],offset=times.length-values.length;
  return values.map((v,i)=>[times[i+offset],v]).filter(([t,v])=>Number.isFinite(t)&&Number.isFinite(v)&&(series.measured===true||v!==0)&&t>=start&&t<=end).map(([t,v])=>[new Date(t).toISOString(),v*mul]);
}
function renderOverviewGpu(){
  const sel=$('#o-gpu'),old=sel.value,keys=Object.keys(HIST);
  setHTML(sel,keys.map(k=>`<option value="${esc(k)}">${esc(k)}</option>`).join('')||'<option value="">No recorded GPUs</option>');
  if(keys.includes(old))sel.value=old;
  const series=HIST[sel.value]||{},end=OV?.ts*1000||Date.now(),minutes=Number($('#o-gpu-range').value);
  const h={range:minutes+' min',since:new Date(end-minutes*60000).toISOString(),until:new Date(end).toISOString()};
  setHTML($('#overview-charts'),[['gpu_util_pct','u','%',1],['vram_used_mb','v','MB',1024],['gpu_temp_c','c','°C',1]].map(([key,field,unit,mul])=>{
    const points=overviewSamples(series,field,end-minutes*60000,end,mul);
    return detailChart(key,{unit,collected:overviewSamples(series,field,-Infinity,Infinity,mul).length>0,points},h,sel.value);
  }).join(''));
}
$('#o-range').onchange=()=>{if(OV){renderKPIs(OV);renderTraffic(OV)}};
$('#o-gpu').onchange=renderOverviewGpu;$('#o-gpu-range').onchange=renderOverviewGpu;
/* ---------- GPU workers: small multiples (one panel per worker GPU) ---------- */
const WCOL={};  // worker key -> colour, assigned once so it stays the same across every chart
function wColor(k){if(!WCOL[k]){const p=PAL();WCOL[k]=p[Object.keys(WCOL).length%p.length]}return WCOL[k]}
function gpuPanels(){
  const out=[];
  overviewHosts().slice().sort((a,b)=>(!!b.is_self-!!a.is_self)||(isTunnel(a)-isTunnel(b))||String(a.name).localeCompare(b.name)).forEach(h=>{
    const gs=workerGpus(h);
    if(!gs.length)out.push({key:h.name+'·none',h,g:null});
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
  if(!OV||$('#gpucard').classList.contains('hide'))return;
  const ps=gpuPanels(),srv={};groupServers(OV.hosts||[]).forEach(s=>s.hosts.forEach(h=>srv[h.name]=s.name));
  // fleet VRAM: one stacked bar, a segment per worker in its colour
  if(VIEW.overview==='list'){renderHostList();return}
  setHTML($('#fleetvram'),fleetVramHTML(ps));
  const n=ps.length,cols=n<=1?1:(n%3===0?3:2);
  const grid=$('#gpanels');if(grid.style.getPropertyValue('--cols')!==String(cols))grid.style.setProperty('--cols',cols);
  setHTML(grid,ps.map(p=>{
    const {h,g}=p,S=workerState(h),c=WCOL[p.key],s=HIST[p.key];
    const used=g?g.memory_used_mb/1024:null,tot=g?g.memory_total_mb/1024:null,u=Number.isFinite(g?.utilization_pct)?Math.round(g.utilization_pct):null;
    const t=g&&g.temperature_c!=null?Math.round(g.temperature_c):null;
    const models=(h.loaded||[]).map(m=>m.name);
    const us=s&&s.u&&s.u.length>2?spark(bin(s.u,60),c,{w:300,h:26,max:100}):'<div class="nosp"></div>';
    return `<div class="gp ws-${S.key}" data-k="${esc(p.key)}">
      <div class="gph">${statusDot(S.key)}<div style="min-width:0"><div class="wn">${esc(h.name)}</div>
        <div class="wt">${g?`<span class="gpu-chip">GPU${g.index} ${esc(gpuName(g.name))}</span>`:'no GPU sample'}${srv[h.name]&&srv[h.name]!==h.name?' · '+esc(srv[h.name]):''}</div></div><span class="pill ${S.cls}">${S.txt}</span></div>
      <div class="gpv"><div><span class="big num">${used!=null?used.toFixed(1):'—'}</span><small> / ${tot!=null?tot.toFixed(0):'—'} GB</small><div class="lbl">VRAM</div></div>
        <div><span class="big num">${u!=null?u+'%':'—'}</span><div class="lbl">util</div></div>
        <div><span class="big num ${t>=85?'bad':t>=75?'warn':''}">${t!=null?t+'°':'—'}</span><div class="lbl">temp</div></div></div>
      ${g?'<div class="pchart" data-k="c" data-keep="1"><canvas></canvas></div>':'<div class="pchart nochart" data-k="e">no GPU sample in the last 10 min</div>'}
      <div class="usp" title="GPU utilization, last 10 min">${us}</div>
      <div class="wm">${modelChip(h)}${hostTested(h)}</div></div>`;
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
  shed:['Shed','p-vio'],refused:['Refused','p-vio'],error:['Error','p-bad'],lease:['GPU lease','p-info'],stats:['Stats','p-dim'],test:['Test','p-info'],request:['Request','p-dim']};
function evRow(e,compact){
  const [lbl,cls]=CATS[e.cat]||[e.cat,'p-dim'];
  const st=e.status!=null?`<span class="code ${e.status==499?'c499':''}" style="${e.status>=200&&e.status<300?'background:transparent;color:var(--mut)':''}">${e.status}</span>`:'';
  const host=e.host||(String(e.why||'').match(/https?:\/\/[\d.]+:\d+/)||[''])[0].replace(/^https?:\/\//,'');
  if(compact)return `<tr data-k="${e.id}"><td class="num muted" style="white-space:nowrap">${hhmm(e.ts)}</td><td><span class="pill ${cls}">${lbl}</span></td><td class="why">${eventDeviceLinks(e,host)} · ${esc(e.model?e.model+' · ':'')}${esc(e.why||'')} ${st}</td></tr>`;
  return `<tr data-k="${e.id}"><td class="num" style="white-space:nowrap">${hhmm(e.ts)}<span class="sub">${AGO(e.ts)}</span></td><td><span class="pill ${cls}">${lbl}</span></td>
    <td style="white-space:nowrap">${eventDeviceLinks(e,host)}</td><td class="hide-sm" style="white-space:nowrap">${esc(e.model||'—')}</td>
    <td class="why">${esc(e.why||e.path||'')}${e.duration_ms!=null?` <span class="muted">· ${fmtMs(e.duration_ms)}</span>`:''}</td><td class="r hide-sm">${st||'<span class="muted">—</span>'}</td></tr>`;
}
async function loadMiniEvents(){
  try{const d=await (await fetch('/gpu/feed?hours=24&limit=8')).json();
    setHTML($('#miniev tbody'),(d.events||[]).length?d.events.map(e=>evRow(e,true)).join(''):'<tr><td class="empty">No yields, failovers, circuit changes, sheds or errors in 24 h.</td></tr>');
  }catch(e){}
}
const EVSEL=new Set(['test','yield','failover','circuit','shed','error','lease']);
function renderEvCats(){
  const names={test:'Tests',yield:'Yield / resume',failover:'Failover',circuit:'Circuit',shed:'Shed / refused',error:'Errors',lease:'GPU lease',request:'Requests'};
  setHTML($('#evcats'),Object.keys(names).map(k=>`<button class="chipbtn ${EVSEL.has(k)?'on':''}" data-c="${k}" data-k="${k}">${names[k]}</button>`).join(''));
}
$('#evcats').addEventListener('click',e=>{const b=e.target.closest('button[data-c]');if(!b)return;const c=b.dataset.c;EVSEL.has(c)?EVSEL.delete(c):EVSEL.add(c);if(!EVSEL.size)EVSEL.add(c);renderEvCats();loadEvents()});
let evT=null,EVROWS=[];
function eventIdentity(e){
  let trace={};try{trace=JSON.parse(e.why||'{}')||{}}catch(_){}
  const id=e.device_id??e.device??trace.actual?.device??trace.selected?.device;
  const matches=id?DEV.devices.filter(d=>d.id===id):DEV.devices.filter(d=>d.kind!=='pc'&&d.host_label===e.host);
  return {device:id??(matches.length===1?matches[0].id:null),gpu:e.gpu_index??e.gpu??trace.actual?.gpu??null};
}
function eventMatches(e,device,gpu){
  const identity=eventIdentity(e);
  return (!device||identity.device===device)&&(!gpu||(identity.gpu!=null&&String(identity.gpu)===gpu));
}
function eventFilters(){
  const ds=$('#evdevice'),gs=$('#evgpu'),device=ds.value,gpu=gs.value;
  const ids=new Set([...DEV.devices.map(d=>d.id),...EVROWS.map(e=>eventIdentity(e).device).filter(Boolean)]);
  setHTML(ds,'<option value="">All devices</option>'+[...ids].map(id=>`<option value="${esc(id)}">${esc(DEV.devices.find(d=>d.id===id)?.name||id)}</option>`).join(''));
  if(ids.has(device))ds.value=device;
  const indices=new Set(EVROWS.filter(e=>eventMatches(e,ds.value,'')).map(e=>eventIdentity(e).gpu).filter(v=>v!=null).map(String));
  if(gpu)indices.add(gpu);
  setHTML(gs,'<option value="">All GPUs</option>'+[...indices].sort().map(i=>`<option value="${esc(i)}">GPU ${esc(i)}</option>`).join(''));gs.value=gpu;
}
function renderEvents(){
  eventFilters();
  const rows=EVROWS.filter(e=>eventMatches(e,$('#evdevice').value,$('#evgpu').value));
  setHTML($('#et tbody'),rows.map(e=>evRow(e,false)).join('')||'<tr><td colspan="6" class="empty">No matching events. Events without recorded device/GPU identity are excluded by those filters.</td></tr>');
  setText($('#evnote'),`${rows.length} matching / ${EVROWS.length} loaded event(s)${EVROWS.length>=200?' · newest 200 only':''}`);
}
$('#evdevice').onchange=()=>{$('#evgpu').value='';renderEvents()};$('#evgpu').onchange=renderEvents;
async function loadEvents(){
  const p=new URLSearchParams({cats:[...EVSEL].join(','),hours:$('#evhours').value,limit:'200',q:$('#evq').value});
  try{const r=await fetch('/gpu/feed?'+p);if(!r.ok)throw Error('HTTP '+r.status);const d=await r.json();if(d.error)throw Error(d.error);EVROWS=d.events||[];renderEvents()}
  catch(e){setText($('#evnote'),'Events unavailable · '+String(e))}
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
      <td class="c-mod" data-label="Model">${esc(r.model)}${r.h?hostTested(r.h):''}</td>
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
async function loadNodes(){await refreshDevices();try{const r=await fetch('/gpu/nodes',{cache:'no-store'});if(r.ok)NODES=await r.json()}catch(_){}renderNodes()}
const ICON={hub:'◆',peer:'■',push:'▲',site:'⬢',gpu:'▣',pc:'▭'};
function workerCard(w,srvName){return deviceCard(cardDevice(w,srvName))}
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
      <div class="sh"><span class="ico big">${s.icon}</span><div style="min-width:0"><div class="nm">${statusDot(s.online?'available':'offline')} ${esc(s.name)}</div><div class="sl">${s.label}</div></div><span class="pill ${s.status.cls}">${s.status.txt}</span></div>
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
const VIEW={overview:'list',nodes:'list',charts:'cards',history:'cards',gpus:'list'};
try{for(const k in VIEW){const v=localStorage.getItem('fleetView:'+k);if(v==='cards'||v==='list')VIEW[k]=v}}catch(e){}
function applyView(){
  const ol=VIEW.overview==='list',nl=VIEW.nodes==='list';
  $('#hlistwrap').classList.toggle('hide',!ol);$('#hosts').classList.toggle('hide',ol);
  $('#gpucard').classList.toggle('hide',ol);$('#gbottom').classList.toggle('single',ol);
  $('#ntwrap').classList.toggle('hide',!nl);$('#servers').classList.toggle('hide',nl);
  for(const [view,id] of Object.entries({overview:'hosts',nodes:'servers',charts:'overview-charts',history:'d-charts',gpus:'d-gpus'})){
    $('#'+id)?.classList.toggle('list-view',VIEW[view]==='list');
    document.querySelector(`[data-view-target="${view}"]`)?.setAttribute('aria-pressed',String(VIEW[view]==='list'));
  }
}
document.addEventListener('click',e=>{
  const b=e.target.closest('button.view-toggle');if(!b)return;
  const v=b.dataset.viewTarget;VIEW[v]=VIEW[v]==='list'?'cards':'list';try{localStorage.setItem('fleetView:'+v,VIEW[v])}catch(_){}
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
  return `<div class="ib"><div class="bar"><i class="${p>95?'f-hot':'f-mem'}" style="width:${p.toFixed(1)}%"></i></div><span class="vram-chip num">${used!=null?used.toFixed(1):'—'}<small> / ${tot!=null?tot.toFixed(0):'—'} GB</small></span></div>`}
function renderHostList(){
  if(!OV)return;
  const ps=gpuPanels(),hs=(OV.stats&&OV.stats.hosts)||{},now=OV.ts||Date.now()/1000;
  const srv={};groupServers(OV.hosts||[]).forEach(s=>s.hosts.forEach(h=>srv[h.name]=s.name));
  setHTML($('#fleetvram2'),fleetVramHTML(ps));
  setHTML($('#ht tbody'),ps.map(p=>{
    const {h,g}=p,S=workerState(h),c=WCOL[p.key],s=HIST[p.key],pf=h.perf||{},q=h.queue||{},st=hs[h.name]||{};
    const used=g?g.memory_used_mb/1024:null,tot=g?g.memory_total_mb/1024:null,u=Number.isFinite(g?.utilization_pct)?Math.round(g.utilization_pct):null;
    const vs=s&&s.v&&s.v.length>2?spark(bin(s.v,40),c,{w:110,h:24,max:tot||undefined}):'';
    const us=s&&s.u&&s.u.length>2?spark(bin(s.u,40),css('--cyan'),{w:80,h:24,max:100}):'';
    const models=(h.loaded||[]).map(m=>m.name+((m.gpu_pct!=null&&m.gpu_pct<99.5)?' (CPU '+Math.round(100-m.gpu_pct)+'%)':''));
    const r=reasonOf(h,now);
    return `<tr class="wrow ws-${S.key}" data-k="${esc(p.key)}">
      <td class="c-name" data-label="Name"><div class="wcell">${statusDot(S.key)}<div class="ell"><b>${enrolledDevice(h)?deviceLink(enrolledDevice(h)):esc(h.name)}</b><span class="sub">${g?`<span class="gpu-chip">GPU${g.index} ${esc(gpuName(g.name))}</span>`:'no GPU sample'}${srv[h.name]&&srv[h.name]!==h.name?' · '+esc(srv[h.name]):''}</span></div></div></td>
      <td class="c-st" data-label="State"><span class="pill ${S.cls}">${S.txt}</span><span class="sub ell">${reasonHTML(r)||'&nbsp;'}</span>${hostAdditions(h)}</td>
      <td class="c-vram" data-label="VRAM">${vbar(used,tot)}</td>
      <td class="c-vsp hide-sm" data-label="VRAM history">${vs}</td>
      <td class="c-util r num" data-label="Usage / success"><span class="ml">util </span>${usageBar('gpu_util',u)}${hostSuccess(h,g)}</td>
      <td class="c-usp hide-sm" data-label="Usage history">${us}</td>
      <td class="c-temp r num hide-sm" data-label="Temperature">${g&&g.temperature_c!=null?Math.round(g.temperature_c)+'°C':'—'}<span class="sub">${g&&g.power_w!=null?Math.round(g.power_w)+' W':''}</span></td>
      <td class="c-slots r num hide-sm" data-label="Slots">${h.inflight||0}<small> / ${h.slots||0}</small><span class="sub">${q.depth?q.depth+' queued':'&nbsp;'}</span></td>
      <td class="c-perf r num hide-sm" data-label="Performance">${fmtMs(pf.ttft_p50_ms)}<span class="sub">${pf.tok_s_p50!=null?Math.round(pf.tok_s_p50)+' tok/s':'&nbsp;'}</span></td>
      <td class="c-mod" data-label="Models / tests">${modelChip(h)}${hostTested(h)}</td>
      <td class="c-req r num hide-sm" data-label="Requests">${st.n15||0}<span class="sub ${errCls(st.err_pct_15m)}">${fmtPct(st.err_pct_15m)} err</span></td></tr>`;
  }).join('')||'<tr><td colspan="11" class="empty">No workers.</td></tr>');
}

/* ---------- Nodes list: server group rows with worker rows ---------- */
let NSORT={k:'',asc:true};
const COLL=new Set((()=>{try{return JSON.parse(localStorage.getItem('fleet.collapsed')||'[]')}catch(e){return []}})());
const SRANK={circuit:0,offline:1,pending:2,user:3,busy:4,available:5};
function wInfo(w){
  if(w.kind==='pc')return {gpu:w.gpu?gpuName(w.gpu):'—',used:null,tot:w.vram_gb??null,util:null,models:w.models||[]};
  const gs=workerGpus(w),utils=gs.map(g=>g.utilization_pct).filter(Number.isFinite);
  return {gpu:gs.length?gs.map(g=>`GPU${g.index} ${gpuName(g.name)}`).join(', '):'no GPU sample',
    used:gs.length?gs.reduce((a,g)=>a+g.memory_used_mb/1024,0):null,tot:gs.length?gs.reduce((a,g)=>a+g.memory_total_mb/1024,0):null,
    util:utils.length?Math.max(...utils):null,models:w.loaded||[]};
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
      ${statusDot(s.online?'available':'offline')}<b class="sn">${esc(s.name)}</b><span class="sl">${s.label}</span><span class="pill ${s.status.cls}">${s.status.txt}</span>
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
        <td class="c-name ind" data-label="Name"><div class="wcell">${statusDot(S.key)}<div class="ell"><b>${enrolledDevice(w)?deviceLink(enrolledDevice(w)):esc(w.name)}</b><span class="sub">${label}</span></div></div></td>
        <td class="c-st" data-label="State"><span class="pill ${S.cls}">${S.txt}</span>${hostAdditions(w)}</td>
        <td class="c-gpu hide-sm" data-label="GPU"><span class="gpu-chip" title="${esc(i.gpu)}">${esc(i.gpu)}</span></td>
        <td class="c-vram" data-label="VRAM">${i.used!=null?vbar(i.used,i.tot):`<div class="ib"><span class="vram-chip num">${i.tot!=null?i.tot+' GB':'—'}</span></div>`}</td>
        <td class="c-util r num" data-label="Usage / success"><span class="ml">util </span>${usageBar('gpu_util',i.util)}${workerGpus(w).map(g=>hostSuccess(w,g)).join('')||successCell({})}</td>
        <td class="c-mod" data-label="Models / tests">${modelChip(w)}${hostTested(w)}</td>
        <td class="c-act" data-label="Activity"><div class="ell">${act}</div></td>
        <td class="c-seen r num" data-label="Last seen">${w.last_seen_s_ago!=null?AGO(now-w.last_seen_s_ago):'<span class="muted">—</span>'}</td>
        <td class="c-addr hide-sm mono" data-label="Address"><div class="ell">${esc(addr)||'—'}</div></td></tr>`);
    });
  });
  setHTML($('#nt tbody'),rows.join('')||'<tr data-k="none"><td colspan="9" class="empty">No servers match.</td></tr>');
  document.querySelectorAll('#nt th.sortable').forEach(th=>{th.classList.toggle('sorted',th.dataset.k===NSORT.k);th.classList.toggle('asc',th.dataset.k===NSORT.k&&NSORT.asc)});
}
$('#nt tbody').addEventListener('click',e=>{const b=e.target.closest('button.caret');if(!b)return;const k=b.dataset.s;COLL.has(k)?COLL.delete(k):COLL.add(k);try{localStorage.setItem('fleet.collapsed',JSON.stringify([...COLL]))}catch(_){}renderNodes()});
document.querySelectorAll('#nt th.sortable').forEach(th=>th.onclick=()=>{const k=th.dataset.k;NSORT=NSORT.k===k?{k,asc:!NSORT.asc}:{k,asc:k==='name'||k==='state'};renderNodes()});

/* ---------- catalog (renders only on user action) ---------- */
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
</tr>`).join('')||'<tr><td colspan="5" class="empty">No models.</td></tr>';
}
let DEV={devices:[],controllers:[]};
const stateLabels={gizmo_available:'Gizmo available',installer_ok:'installer OK',heartbeat_online:'heartbeat online',inference_ready:'inference ready',user_active:'user active'};
function stateText(d){return Object.entries(stateLabels).map(([k,v])=>v+': '+(d.states[k]===true?'yes':d.states[k]===false?'no':'unknown')).join(' · ')}
function stateIcons(d){return Object.entries(stateLabels).map(([k,v])=>{
  const value=d.states?.[k],txt=v+': '+(value===true?'yes':value===false?'no':'unknown');
  const color=value==null?'muted':k==='user_active'?(value?'warn':'good'):(value?'good':'bad');
  const symbol={gizmo_available:'G',installer_ok:'I',heartbeat_online:'H',inference_ready:'▶',user_active:'U'}[k];
  return `<span class="state-ico ${color}" role="img" title="${esc(txt)}" aria-label="${esc(txt)}">${symbol}</span>`;
}).join('')}
function stateLegend(){return '<div class="state-legend"><span>G Gizmo · I installer · H heartbeat · ▶ inference · U user</span><span class="good">● online / ready</span><span class="warn">● busy / reserved</span><span class="bad">● offline / error</span><span class="muted">● unknown</span></div>'}
function deviceState(d){const s=d.states||{};return s.user_active===true?'user':d.inflight>0?'busy':s.heartbeat_online===false?'offline':s.inference_ready===false?'circuit':s.inference_ready===true?'available':'pending'}
function deviceLink(d,label){return `<a href="#device/${encodeURIComponent(d.id)}">${esc(label||d.name||d.id)}</a>`}
function gpuLink(d,g){return `<a href="#gpu/${encodeURIComponent(d.id)}/${g.index==null?'unknown':encodeURIComponent(g.index)}">GPU ${g.index??'—'} · ${esc(g.name||'not collected')}</a>`}
function successCell(g){
  const o=g.outcomes,rate=o?.samples>0&&Number.isFinite(o.success_rate)?o.success_rate:null;
  const level=rate===null?'n':rate>=95?'g':rate>=80?'a':'r';
  return `<span class="gpu-success"><span class="sr ${level}" title="Success rate">${rate===null?'no data':rate+'%'}</span> <span class="muted">(${o?.samples??0} samples · ${esc(o?.window||'24h')})</span></span>`;
}
function lastTested(d){return `<span class="last-tested muted">Last tested: ${Number.isFinite(d.last_tested_at)?AGO(d.last_tested_at):'no data'}</span>`}
function statusDot(state){return `<i class="status-dot ${esc(state)}" role="img" aria-label="${esc(state)}" title="${esc(state)}"></i>`}
function usageBar(metric,value,total=null){
  const known=Number.isFinite(value)&&(total===null||Number.isFinite(total)&&total>0);
  const pct=known?(total===null?value:100*value/total):null;
  const level=pct===null?'none':pct>85?'crit':pct>=60?'warn':'ok';
  const label={gpu_util:'GPU',vram:'VRAM',cpu:'CPU',ram:'RAM'}[metric];
  const amount=x=>x>=1024?(x/1024).toFixed(1)+' GB':Math.round(x)+' MB';
  const text=known?(total===null?value.toFixed(0)+'%':amount(value)+' / '+amount(total)):'not collected';
  return `<div class="usage-bar" data-metric="${metric}" data-level="${level}"><span>${label}: ${text}</span><i style="width:${pct===null?0:Math.max(0,Math.min(100,pct))}%"></i></div>`;
}
function deviceCard(d){
  const val=(v,unit)=>v==null?'not collected':esc(v)+' '+unit;
  return `<article class="card device-card" data-k="${esc(d.id)}"><div class="device-heading">${statusDot(deviceState(d))}<b>${deviceLink(d)}</b><span class="muted">${esc(d.site||'—')} · ${esc(d.kind)}</span></div>
    <div class="device-states">${stateIcons(d)}${d.inflight>0?'<span class="state-ico warn" role="img" title="busy" aria-label="busy">↻</span>':''}</div>
    ${(d.gpus||[]).map(g=>`<div class="gpu"><div class="gpu-chip">${gpuLink(d,g)}</div><div>${successCell(g)}</div>${usageBar('gpu_util',g.gpu_util_pct)}<span class="vram-chip">VRAM ${val(g.vram_used_mb,'MB')} / ${val(g.vram_total_mb,'MB')}</span><div class="gpu-readings">Temp ${val(g.gpu_temp_c,'°C')}</div></div>`).join('')||'<div class="empty">GPU inventory not collected</div>'}
    <footer class="device-footer"><a class="models-chip" href="#device/${encodeURIComponent(d.id)}">${d.models_collected===false?'models not collected':(d.models||[]).length+' models'}</a><span>${val(d.tokens_per_s,'tok/s')}</span></footer>
    ${lastTested(d)}</article>`;
}
function renderDeviceGrid(el,devices){setHTML(el,stateLegend()+devices.map(deviceCard).join('')+(devices.length?'':'<div class="empty">No device inventory available.</div>'))}
async function refreshDevices(){
  try{const r=await fetch('/gpu/devices',{cache:'no-store'});if(!r.ok)throw Error('Device inventory unavailable');DEV=await r.json();if(tab==='overview')renderHosts();if(tab==='nodes')renderNodes()}
  catch(e){setText($('#hostsnote'),'Device inventory unavailable');setText($('#nnote'),'Device inventory unavailable')}
}
function eventDeviceLinks(e,host){
  let trace={};try{trace=JSON.parse(e.why||'{}')}catch(_){}
  const identity=trace.actual?.device||trace.selected?.device;
  const d=DEV.devices.find(d=>identity?d.id===identity:d.host_label===host);
  if(!d)return esc(host||'—');
  const gpu=trace.actual?.gpu;
  return deviceLink(d)+(gpu!=null?` · <a href="#gpu/${encodeURIComponent(d.id)}/${encodeURIComponent(gpu)}">GPU ${esc(gpu)}</a>`:(d.gpus||[]).map(g=>' · '+gpuLink(d,g)).join(''));
}
let TEST_PRESETS=[{id:'ping',label:'Quick ping',prompt:'Reply with OK'}],TEST_RESULTS=new Map(),TEST_BUSY=false,TEST_STOP=false;
const testKey=(device,model)=>JSON.stringify([device,model]);
function testPairs(){return DEV.devices.filter(d=>d.kind!=='controller'&&($('#t-controller-filter').value==='*'||(d.controller?.id||'')===$('#t-controller-filter').value)).flatMap(d=>(d.models||[]).map(m=>({d,m})))}
function renderTests(){
  $('#t-table tbody').innerHTML=testPairs().map(({d,m})=>{
    const r=TEST_RESULTS.get(testKey(d.id,m.name)),status=r?.running?'running':r?(r.ok?'ok':r.error?.code||'controller_unreachable'):d.states?.heartbeat_online===false?'offline':'idle';
    const state=['idle','running','ok','offline'].includes(status)?status:'error';
    const detail=r?JSON.stringify({selected:{...r.selected,gpu:d.gpus,digest:m.digest},actual:r.actual,model:r.model,digest:r.digest,confirmation:r.actual?.confirmation,ttft_ms:r.ttft_ms,error:r.error},null,2)+'\n\n'+(r.response||''):'No test yet';
    return `<tr class="t-row" data-device="${esc(d.id)}" data-model="${esc(m.name)}" data-status="${state}" tabindex="0" aria-expanded="false">
      <td data-label="Device">${statusDot(deviceState(d))} ${deviceLink(d)}</td><td data-label="GPU">${(d.gpus||[]).map(g=>`<span class="gpu-chip">${esc(g.name)}</span>`).join(' ')||'not collected'}</td><td data-label="Model">${esc(m.name)}</td>
      <td data-label="Result"><span class="state-ico ${state==='ok'?'good':state==='error'||state==='offline'?'bad':'muted'}" role="img" title="${esc(status)}" aria-label="${esc(status)}">${state==='ok'?'●':state==='running'?'<span class="t-spinner"></span>':state==='error'?'!':'○'}</span></td>
      <td data-label="Latency">${r?.elapsed_ms==null?'—':esc(r.elapsed_ms)+' ms'}</td><td data-label="tok/s">${r?.tokens_per_s==null?'—':Number(r.tokens_per_s).toFixed(1)}</td>
      <td><button class="btn t-test" ${TEST_BUSY?'disabled':''}>Test</button></td></tr><tr class="t-detail hide"><td colspan="7"><pre>${esc(detail)}</pre></td></tr>`;
  }).join('');
}
async function loadDevices(){
  await refreshDevices();
  const c=$('#t-controller-filter'),old=c.value;
  c.innerHTML='<option value="*">All devices</option><option value="">Home servers</option>'+DEV.controllers.map(c=>`<option value="${esc(c.id)}">${esc(c.name)}</option>`).join('');
  if([...c.options].some(o=>o.value===old))c.value=old;
  try{const r=await fetch('/gpu/test/results');if(r.ok)for(const x of (await r.json()).results)TEST_RESULTS.set(testKey(x.selected.device,x.model),x)}catch(_){}
  try{const r=await fetch('/gpu/test/presets');if(r.ok)TEST_PRESETS=(await r.json()).presets}catch(_){}
  const p=$('#t-preset'),selected=p.value;
  p.innerHTML=TEST_PRESETS.map(x=>`<option value="${esc(x.id)}">${esc(x.label)}</option>`).join('')+'<option value="custom">Custom</option>';
  if([...p.options].some(o=>o.value===selected))p.value=selected;
  renderTests();
}
$('#t-preset').onchange=()=>$('#t-prompt').classList.toggle('hide',$('#t-preset').value!=='custom');
$('#t-controller-filter').onchange=renderTests;
async function runTestPair({d,m},batchId){
  const key=testKey(d.id,m.name);TEST_RESULTS.set(key,{running:true});renderTests();
  const preset=$('#t-preset').value;
  const body={batch_id:batchId,device:d.id,controller:d.controller?.id||null,model:m.name,timeout_s:120,manual:true,...(preset==='custom'?{prompt:$('#t-prompt').value}:{preset})};
  const abort=new AbortController(),timer=setTimeout(()=>abort.abort(),125000);
  try{const r=await fetch('/gpu/test',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body),signal:abort.signal});const j=await r.json();if(!r.ok)throw Error(JSON.stringify(j));TEST_RESULTS.set(key,j)}
  catch(e){TEST_RESULTS.set(key,{ok:false,error:{code:e.name==='AbortError'?'timeout':'controller_unreachable',message:String(e)}})}
  finally{clearTimeout(timer);renderTests()}
}
// Reusable progress view: all execution and queues are owned by the API.
const TestProgress={state:null,minimized:false,timer:null,
  render(state){
    this.state=state;const rows=state.rows,done=rows.filter(r=>!['queued','running'].includes(r.status)).length;
    TEST_BUSY=state.status==='running';$('#t-run-all').disabled=TEST_BUSY;$('#t-stop').disabled=!TEST_BUSY||!!state.stop_requested;$('#t-modal-stop').disabled=!TEST_BUSY||!!state.stop_requested;
    const text=`${done} of ${rows.length} · ${Math.floor(((state.finished||Date.now()/1000)-state.started))}s · ${state.stop_requested&&state.status==='running'?'stopping — waiting for running tests':state.status}`;
    $('#t-progress').textContent=text;$('#t-modal-count').textContent=text;$('#t-pill').textContent=text;
    $('#t-modal-progress').max=rows.length||1;$('#t-modal-progress').value=done;
    const hosts=[...new Set(rows.map(r=>r.host))];
    $('#t-lanes').innerHTML=hosts.map(host=>{const lane=rows.filter(r=>r.host===host),current=lane.find(r=>r.status==='running');return `<div class="t-lane" data-host="${esc(host)}"><b>${esc(lane[0].host_label)}</b> ${current?'<span class="t-spinner" aria-label="Running"></span>':''}<p>${esc(current?.model||'—')}</p><small>${lane.filter(r=>r.status==='ok').length} done · ${lane.filter(r=>r.status==='failed').length} failed · ${lane.filter(r=>r.status==='queued').length} queued</small></div>`}).join('');
    for(const row of rows){if(row.result)TEST_RESULTS.set(testKey(row.device,row.model),row.result);else if(row.status==='running')TEST_RESULTS.set(testKey(row.device,row.model),{running:true});else if(['cancelled','interrupted'].includes(row.status))TEST_RESULTS.set(testKey(row.device,row.model),{ok:false,error:{code:row.status,message:'Test '+row.status}})}
    renderTests();if(!this.minimized&&!$('#t-modal').open)$('#t-modal').showModal();$('#t-pill').classList.toggle('hide',!this.minimized);
  },
  async attach(state){this.render(state);clearTimeout(this.timer);if(state.status==='running')this.timer=setTimeout(async()=>{try{const r=await fetch('/gpu/test/batches/'+encodeURIComponent(state.batch_id));if(r.ok)await this.attach(await r.json())}catch(_){this.attach(state)}},1000)},
  async stop(){if(this.state){const r=await fetch('/gpu/test/batches/'+encodeURIComponent(this.state.batch_id)+'/stop',{method:'POST'});if(r.ok)await this.attach(await r.json())}},
  minimize(){this.minimized=true;$('#t-modal').close();$('#t-pill').classList.remove('hide')}
};
$('#t-modal-min').onclick=()=>TestProgress.minimize();$('#t-modal').oncancel=e=>{e.preventDefault();TestProgress.minimize()};
$('#t-pill').onclick=()=>{TestProgress.minimized=false;TestProgress.render(TestProgress.state)};
$('#t-modal-stop').onclick=()=>TestProgress.stop();
async function runTestRows(rows,single=false){
  if(TEST_BUSY||!rows.length)return;
  TEST_BUSY=true;$('#t-run-all').disabled=true;
  try{
    if(single){await runTestPair(rows[0]);TEST_BUSY=false;renderTests();return}
    const preset=$('#t-preset').value,body={targets:rows.map(({d,m})=>({device:d.id,model:m.name})),manual:true,timeout_s:120,...(preset==='custom'?{prompt:$('#t-prompt').value}:{preset})};
    const response=await fetch('/gpu/test/batches',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
    const state=await response.json();if(!response.ok)throw Error(state.error||'Could not start batch');TestProgress.minimized=false;await TestProgress.attach(state);
  }catch(e){TEST_BUSY=false;$('#t-progress').textContent=String(e)}finally{$('#t-run-all').disabled=TEST_BUSY}
}
$('#t-run-all').onclick=()=>runTestRows(testPairs());
$('#t-stop').onclick=()=>TestProgress.stop();
async function reattachTests(){try{const r=await fetch('/gpu/test/batches/active');if(r.ok){const state=(await r.json()).batches[0];if(state)await TestProgress.attach(state)}}catch(_){}}
reattachTests();
$('#t-table').onclick=e=>{
  const row=e.target.closest('.t-row');if(!row||e.target.closest('a'))return;
  if(e.target.closest('.t-test')){const pair=testPairs().find(({d,m})=>d.id===row.dataset.device&&m.name===row.dataset.model);if(pair)runTestRows([pair],true);return}
  const detail=row.nextElementSibling;detail.classList.toggle('hide');row.setAttribute('aria-expanded',String(!detail.classList.contains('hide')));
};
$('#t-table').onkeydown=e=>{if((e.key==='Enter'||e.key===' ')&&e.target.matches('.t-row')){e.preventDefault();e.target.click()}};
const detailMetrics={requests:'Requests / usage',errors:'Errors',success_rate:'Success rate',gpu_temp_c:'GPU temperature',gpu_util_pct:'GPU utilization',vram_used_mb:'VRAM used',tokens_per_s:'Generation speed',cpu_pct:'CPU utilization',ram_used_mb:'RAM used',ram_total_mb:'RAM total',vram_total_mb:'VRAM total'};
function detailChart(key,s,h,label=''){
  const title=(label?label+' · ':'')+detailMetrics[key],unit=s?.unit||'—',points=s?.points||[];
  let content='<div class="detail-empty">'+(s?.collected?'No data in this time range':'Not collected')+'</div>';
  if(points.length){
    const start=Date.parse(h.since),end=Date.parse(h.until),values=points.map(p=>p[1]),lo=Math.min(...values),hi=Math.max(...values),span=hi-lo||1;
    const xy=points.map(p=>[48+((Date.parse(p[0])-start)/(end-start||1))*480,140-((p[1]-lo)/span)*112]);
    const gap=['gpu_temp_c','gpu_util_pct','vram_used_mb'].includes(key)?20000:(h.bucket_s||60)*1500;
    const lines=xy.slice(1).map((p,i)=>Date.parse(points[i+1][0])-Date.parse(points[i][0])<=gap?`<line x1="${xy[i][0]}" y1="${xy[i][1]}" x2="${p[0]}" y2="${p[1]}" stroke="var(--blue)" stroke-width="2"/>`:'').join('');
    content=`<svg class="detail-plot" viewBox="0 0 560 180" role="img" aria-label="${esc(title+' · '+h.range+' · '+unit+' · '+points.length+' samples')}">
      <path d="M48 20V140H530" fill="none" stroke="var(--line)"/>
      <text x="4" y="28">${esc(hi.toFixed(1))}</text><text x="4" y="140">${esc(lo.toFixed(1))}</text>
      ${lines}
      ${xy.map((p,i)=>`<circle cx="${p[0]}" cy="${p[1]}" r="3" fill="var(--blue)"><title>${esc(points[i][0]+' · '+points[i][1]+' '+unit)}</title></circle>`).join('')}
      <text x="48" y="166">${esc(new Date(start).toLocaleString())}</text><text x="530" y="166" text-anchor="end">${esc(new Date(end).toLocaleString())}</text></svg>
      <div class="muted">${points.length} samples · latest ${esc(points.at(-1)[1])} ${esc(unit)}</div>`;
  }
  return `<article class="card detail-chart"><h3>${esc(title)}</h3><div class="muted">${esc(unit)} · ${esc(h.range)}</div>${content}</article>`;
}
function detailEvents(rows){
  return rows?.length?rows.map(e=>{
    let why=e.why||'';try{const t=JSON.parse(why);why=t.error?.message||t.error?.code||(t.actual?.confirmed?'Answering device: '+t.actual.device:'')||why}catch(_){}
    return `<article class="detail-event"><time>${esc(e.ts_iso||new Date(e.ts*1000).toISOString())}</time><b>${esc(e.kind)} · ${esc(e.model||'—')}</b><span>Status ${esc(e.status??'—')} · ${esc(e.duration_ms??'—')} ms</span><p>${esc(why)}</p></article>`;
  }).join(''):'<p class="muted">No data in this time range.</p>';
}
async function detailHistory(d,index,route){
  const range=$('#d-range').value,box=$('#d-charts');box.textContent='Loading recorded history…';
  try{
    const r=await fetch('/gpu/devices/'+encodeURIComponent(d.id)+'/history?range='+range+(index==null?'':'&gpu_index='+encodeURIComponent(index)),{cache:'no-store'});
    if(!r.ok)throw Error('History unavailable');const h=await r.json();
    if(location.hash!==route||$('#d-range')?.value!==range)return;
    let content=Object.entries(detailMetrics).map(([k])=>detailChart(k,h.series[k],h)).join('');
    if(index==null&&Object.keys(h.gpus||{}).length>1){
      content=Object.entries(detailMetrics).filter(([k])=>!['gpu_temp_c','gpu_util_pct','vram_used_mb'].includes(k)).map(([k])=>detailChart(k,h.series[k],h)).join('');
      for(const [gpu,metrics] of Object.entries(h.gpus))for(const k of ['gpu_temp_c','gpu_util_pct','vram_used_mb'])content+=detailChart(k,metrics[k],h,'GPU '+gpu);
    }
    box.innerHTML=content;applyView();
    $('#d-window').textContent=h.since+' → '+h.until+' · request/error counts, success rate and mean generation speed per '+h.bucket_s+' s bucket. SQLite samples are retained without pruning; gaps are not filled. Missing legacy zero samples are omitted because their source is uncertain.';
    $('#d-events').innerHTML=h.events_available===false?'<p>Event store unavailable.</p>':detailEvents(h.recent_events);
    $('#d-errors').innerHTML=h.events_available===false?'<p>Event store unavailable.</p>':detailEvents(h.recent_errors);
  }catch(e){if(location.hash===route)box.textContent=String(e)}
}
function renderDeviceDetail(d,index,route){
  const panel=$('#device-detail'),val=v=>esc(v??'—'),gs=index==null?d.gpus:(d.gpus||[]).filter(g=>String(g.index??'unknown')===index);
  panel.innerHTML=`<nav class="detail-nav"><a href="#nodes">← All computers</a>${index!=null?deviceLink(d,'Device details'):''}<a href="#tests">Run a diagnostic</a></nav>
    <h2>${val(d.name)}${index!=null?' · GPU '+val(index):''}</h2><p>${val(d.status_text)}</p>
    <dl class="detail-identity"><div><dt>Stable device ID</dt><dd>${val(d.id)}</dd></div><div><dt>Controller</dt><dd>${val(d.controller?.name)} · ${val(d.controller?.id)}</dd></div><div><dt>Site</dt><dd>${val(d.site)}</dd></div><div><dt>Host label</dt><dd>${val(d.host_label)}</dd></div><div><dt>Kind</dt><dd>${val(d.kind)}</dd></div></dl>
    <h3>Device states</h3><div class="device-states">${stateIcons(d)}</div>${stateLegend()}
    <div class="detail-grid">${Object.entries(stateLabels).map(([k,label])=>`<div><b>${esc(label)}</b><p>${d.states?.[k]===true?'Yes':d.states?.[k]===false?'No':'Unknown'}</p></div>`).join('')}</div>
    <dl class="detail-identity">${['heartbeat','inventory','gizmo'].map(k=>`<div><dt>Last seen · ${k}</dt><dd>${val(d.last_seen?.[k])}</dd></div>`).join('')}</dl>
    <h3>GPU inventory <button class="view-toggle btn" data-view-target="gpus" aria-label="Toggle grid/list view" title="Toggle grid/list view" aria-pressed="false"><svg viewBox="0 0 24 24" width="20" height="20" aria-hidden="true"><path class="view-grid" fill="none" stroke="currentColor" stroke-width="2" d="M3 3h6v6H3zM15 3h6v6h-6zM3 15h6v6H3zM15 15h6v6h-6z"/><path class="view-list" fill="none" stroke="currentColor" stroke-width="2" d="M3 5h18M3 12h18M3 19h18"/></svg></button></h3><div id="d-gpus" class="detail-grid"><div class="tbl-wrap gpu-table"><table><thead><tr><th>GPU</th><th>VRAM</th><th>Usage / success</th><th>Driver</th><th>Temperature</th></tr></thead><tbody>${(gs||[]).map(g=>`<tr><td data-label="GPU"><span class="gpu-chip">${gpuLink(d,g)}</span></td><td data-label="VRAM"><span class="vram-chip">${val(g.vram_used_mb)} / ${val(g.vram_total_mb)} MB</span></td><td data-label="Usage / success">${usageBar('gpu_util',g.gpu_util_pct)}${successCell(g)}</td><td data-label="Driver">${val(g.driver)}</td><td data-label="Temperature">${val(g.gpu_temp_c)} °C</td></tr>`).join('')||'<tr><td colspan="5">GPU inventory not collected.</td></tr>'}</tbody></table></div><div class="gpu-cards">${deviceCard({...d,gpus:gs})}</div></div>
    <p>${lastTested(d)}</p>
    <h3>Installed models on this device</h3><div class="detail-models tbl-wrap"><table><thead><tr><th>Model</th><th>Digest</th><th>Size</th></tr></thead><tbody>${(d.models||[]).map(m=>`<tr><td data-label="Model">${val(m.name)}</td><td data-label="Digest" class="muted">${val(m.digest)}</td><td data-label="Size">${val(m.size)} bytes</td></tr>`).join('')||'<tr><td colspan="3">Model inventory not collected.</td></tr>'}</tbody></table></div>
    <div class="detail-nav"><h3>Recorded history</h3><label>Time range <select id="d-range" class="in">${['1h','6h','24h','7d'].map(r=>`<option>${r}</option>`).join('')}</select></label><button id="d-refresh" class="btn">Refresh</button></div>
    <button class="view-toggle btn" data-view-target="history" aria-label="Toggle grid/list view" title="Toggle grid/list view" aria-pressed="false"><svg viewBox="0 0 24 24" width="20" height="20" aria-hidden="true"><path class="view-grid" fill="none" stroke="currentColor" stroke-width="2" d="M3 3h6v6H3zM15 3h6v6h-6zM3 15h6v6H3zM15 15h6v6h-6z"/><path class="view-list" fill="none" stroke="currentColor" stroke-width="2" d="M3 5h18M3 12h18M3 19h18"/></svg></button><p id="d-window" class="muted"></p><div id="d-charts" class="detail-grid"></div>
    <h3>Recent errors</h3><div id="d-errors">${detailEvents(d.recent_errors)}</div>
    <h3>Recent device events / logs</h3><p class="muted">Latest 100 recorded events in the selected range. Device diagnostics include failed attempts; GPU views require attribution to that GPU.</p><div id="d-events">${detailEvents(d.recent_events)}</div>`;
  $('#d-range').onchange=()=>detailHistory(d,index,route);
  $('#d-refresh').onclick=()=>detailHistory(d,index,route);
  applyView();
  liveTick(panel);
  detailHistory(d,index,route);
}

function refreshThemeCharts(){Object.values(charts).forEach(c=>c.destroy());for(const k in charts)delete charts[k];for(const k in WCOL)delete WCOL[k];if(OV){renderKPIs(OV);renderTraffic(OV);renderGpuPanels()}}
function applyTheme(){let saved=null;try{saved=localStorage.getItem('fleetTheme')}catch(e){}document.documentElement.dataset.theme=['light','dark'].includes(saved)?saved:matchMedia('(prefers-color-scheme: dark)').matches?'dark':'light'}
applyTheme();
$('#theme-toggle').onclick=()=>{const next=document.documentElement.dataset.theme==='dark'?'light':'dark';document.documentElement.dataset.theme=next;try{localStorage.setItem('fleetTheme',next)}catch(e){}refreshThemeCharts()};
matchMedia('(prefers-color-scheme: dark)').addEventListener('change',()=>{applyTheme();refreshThemeCharts()});
async function routeHash(){
  const h=location.hash.slice(1),parts=h.split('/');
  if(parts[0]==='device'||parts[0]==='gpu'){
    show('nodes');history.replaceState(null,'','#'+h);$('#tab-nodes').classList.add('hide');const panel=$('#device-detail');panel.classList.remove('hide');panel.textContent='Loading device…';
    try{const r=await fetch('/gpu/devices/'+encodeURIComponent(decodeURIComponent(parts[1])));if(!r.ok)throw Error('Device unavailable');const d=await r.json();if(location.hash==='#'+h)renderDeviceDetail(d,parts[0]==='gpu'?decodeURIComponent(parts[2]):null,'#'+h)}catch(e){if(location.hash==='#'+h)panel.textContent=String(e)}
  }else show(['overview','nodes','models','tests','events'].includes(h)?h:'overview');
}
window.addEventListener('hashchange',routeHash);

/* ---------- header: stable elements, text/class only when changed ---------- */
function setClass(el,c){if(el.className!==c)el.className=c}
function renderHeader(){
  const s=OV.status||'?';
  setClass($('#fleetpill'),'pill '+(s==='ok'?'p-ok':s==='degraded'?'p-warn':'p-bad'));
  setText($('#fleetpilltxt'),`${s.toUpperCase()} · ${OV.hosts_up??'?'}/${OV.hosts_total??'?'} up`);
}

/* ---------- loop ---------- */
async function loadHistory(){try{const h=await (await fetch('/gpu/history',{cache:'no-store'})).json();HIST=h.series||{};if(tab==='overview'){renderGpuPanels();renderOverviewGpu()}}catch(e){}}
async function tick(){
  try{
    const [r]=await Promise.all([fetch('/gpu/overview',{cache:'no-store'}),(['overview','nodes'].includes(tab)?refreshDevices():Promise.resolve())]);if(!r.ok)throw new Error('HTTP '+r.status);
    OV=await r.json();lastOk=Date.now();
    renderHeader();
    if(tab==='overview'){renderKPIs(OV);renderHosts(OV);renderQueue(OV);renderTraffic(OV);renderGpuPanels()}
    if(tab==='models'){await loadRouterStats();renderModels()}
    setClass($('#live'),'live');
  }catch(e){setClass($('#live'),'live err');setText($('#livetxt'),'offline')}
}
function schedule(delay=5000){clearTimeout(timer);timer=setTimeout(async()=>{const start=Date.now();if(!document.hidden){await tick();if(tab==='overview')loadMiniEvents();if(tab==='events')loadEvents()}schedule(Math.max(0,5000-(Date.now()-start)))},delay)}
setInterval(()=>{ // 1 s: only text nodes of [data-ago]/[data-until] and the freshness label change
  if(document.hidden)return;
  liveTick($('#tab-'+tab)); // hidden tabs are refreshed when shown
  if(!$('#device-detail').classList.contains('hide'))liveTick($('#device-detail'));
  if(lastOk){const a=Math.round((Date.now()-lastOk)/1000);setText($('#livetxt'),a<2?'live':(a<60?a+'s ago':dur(a)+' ago'));if(a>20)setClass($('#live'),'live stale')}
},1000);
setInterval(()=>{if(!document.hidden&&tab==='overview')loadHistory()},10000);
document.addEventListener('visibilitychange',()=>{if(!document.hidden){tick();schedule()}});
function show(t){
  tab=t;document.querySelectorAll('.tab').forEach(b=>{const on=b.dataset.tab===t;if(b.classList.contains('active')!==on)b.classList.toggle('active',on)});
  ['overview','nodes','models','tests','events'].forEach(x=>$('#tab-'+x).classList.toggle('hide',x!==t));
  if(t==='overview'&&OV){renderKPIs(OV);renderHosts(OV);renderQueue(OV);renderTraffic(OV);loadHistory();loadMiniEvents();Object.values(charts).forEach(c=>c.resize())}
  if(t==='models')loadRouterStats(true).then(renderModels);
  if(t==='nodes')loadNodes();
  if(t==='events')refreshDevices().then(loadEvents);
  if(t==='tests')loadDevices();
  $('#device-detail').classList.add('hide');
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
  routeHash()})();
</script>
</body></html>"""
