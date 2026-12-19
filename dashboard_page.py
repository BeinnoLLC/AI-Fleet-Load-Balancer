"""Fleet dashboard page served at /gpu and /gpu/dashboard (self-contained, no build step).

Data: /gpu/overview (hosts, queue, cached stats), /gpu/history (10 min GPU series),
/gpu/feed (filtered ops events), /gpu/models + /gpu/devices + /gpu/test (catalog and pinned diagnostics).
/gpu/nodes (servers and their workers), /gpu/stats/models (router success per model x host).

Nodes tab: a SERVER is a machine (the hub, a GPU host, a site controller); a WORKER is one
routing entry of fleet_hosts.json or one PC behind a site. Routing entries are grouped into one
server by the optional fleet_hosts.json key "machine" (e.g. "machine": "vulcan" on vulcan-g0 and
vulcan-g1); without it they are grouped by the IP of their url. "gpu_index" picks the GPU a worker
owns when its machine reports several.

Live tab: /fleet/live (fleet_live_view.py) feeds the queue lane, per-GPU in-flight chips, route
pulses and the decision ticker; device telemetry comes from /gpu/overview and /gpu/devices.
tools/live_view_sample.py serves clearly labelled synthetic data for screenshots.

Rendering never replaces DOM wholesale: setHTML() morphs keyed nodes in place and relative times
are <span data-ago/data-until> text that a 1 s ticker rewrites, so polling causes no flicker.
Charts and routing are local SVG; no external assets are requested.
"""

MODEL_BADGE_HUES = {"qwen3:0.6b": 199, "gemma3:1b": 38, "qwen3:1.7b": 172,
                    "llama3.2:3b": 262, "glm-4.7-flash": 346, "qwen3.5:9b": 152, "qwen2.5:7b": 24}


def model_badge_hue(name):
    name = str(name).removesuffix(":latest").removesuffix("-ctx64k").removesuffix(":latest")
    value = 0
    for char in name:
        value = (value * 31 + ord(char)) & 0xffffffff
    return MODEL_BADGE_HUES.get(name, [199, 38, 172, 262, 346, 152, 24, 210, 300, 95][value % 10])


DASHBOARD_HTML = r"""<!doctype html>
<html lang="en" data-theme="dark" class="dark"><head><meta charset="utf-8">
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
<meta name="theme-color" content="#0b1112">

<style>
:root{
  --background:#f7faf9;--foreground:#14221e;--card:#fff;--card-foreground:#14221e;
  --muted:#edf3f0;--muted-foreground:#556b62;--border:#d7e1dd;
  --primary:#496900;--success:#087b59;--warning:#8a600c;--destructive:#be2945;--ring:#496900;--radius:10px;
  --blue:#1766b0;--pink:#b52f85;--cyan:#087b76;--purple:#7740b4;--coral:#ad422c;
  --secondary:var(--muted);--accent:var(--primary);--input:var(--border);--popover:var(--card);
  --bg:var(--background);--bg2:var(--background);--fg:var(--foreground);--fg2:var(--foreground);--mut:var(--muted-foreground);--dim:var(--muted-foreground);
  --card2:var(--muted);--line:var(--border);--line2:#7b8c86;--green:var(--success);--amber:var(--warning);--red:var(--destructive);
  --glow:none;--grad:none;--r:var(--radius);--track:var(--muted);--hover:color-mix(in srgb,var(--muted) 65%,transparent);--on-action:#fff;
}
:root.dark{
  --background:#0b1112;--foreground:#f3f6f6;--card:#101718;--card-foreground:#f3f6f6;
  --muted:#182325;--muted-foreground:#a0aeaf;--border:#253032;--ring:#c9f500;--primary:#c9f500;
  --success:#28d5a0;--warning:#eac36a;--destructive:#ff647c;--line2:#536163;--on-action:#182100;
  --blue:#58b4ff;--pink:#f17bc7;--cyan:#43d9cb;--purple:#bc94ff;--coral:#ff896d;
}
*{box-sizing:border-box}
html{-webkit-text-size-adjust:100%}
body{margin:0;font:14px/1.5 "Plus Jakarta Sans",ui-sans-serif,system-ui,-apple-system,"Segoe UI",Roboto,"Helvetica Neue",Arial,sans-serif;color:var(--fg);
  background:var(--bg);
  min-height:100vh;padding:env(safe-area-inset-top) 0 2rem}
.num,.mono{font-variant-numeric:tabular-nums}
.mono{font-family:"Geist Mono",ui-monospace,SFMono-Regular,Menlo,monospace}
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
.f-mem{background:var(--muted-foreground)}
.f-util{background:var(--muted-foreground)}
.f-hot{background:var(--muted-foreground)}
.gpu svg.spark{width:100%;height:30px;display:block;margin-top:.35rem}
.stats3{display:grid;grid-template-columns:repeat(4,1fr);gap:.4rem}
.st{background:var(--card2);border:1px solid var(--line);border-radius:10px;padding:.45rem .55rem;min-width:0}
.st .k{font-size:.62rem;color:var(--mut);text-transform:uppercase;letter-spacing:.07em;font-weight:700;white-space:nowrap}
.st .v{font-size:.95rem;font-weight:700;margin-top:.1rem;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.st .v small{font-size:.68rem;color:var(--mut);font-weight:600}
.slots{display:flex;gap:4px;margin-top:.3rem}
.slots i{flex:1;height:6px;border-radius:3px;background:var(--track)}
.slots i.on{background:var(--muted-foreground)}
.slots i.full{background:var(--muted-foreground)}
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
#mt td.c-model{white-space:normal;min-width:160px;overflow-wrap:anywhere}
.ml{display:none}
@media (max-width:800px){
  .servers{grid-template-columns:1fr}
  .workers{grid-template-columns:1fr;padding-left:.5rem}
  #mt thead{display:none}
  #mt,#mt tbody{display:block;width:100%}
  #mt tr{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));grid-template-areas:"model model" "worker worker" "state state" "sr n" "rpm err" "ttft tok" "lat lat" "ok fail";gap:.3rem .8rem;padding:.7rem .5rem;border-bottom:1px solid var(--line)}
  #mt td{display:block;border:0;padding:0;text-align:left!important;min-width:0!important;max-width:100%;white-space:normal;overflow-wrap:anywhere}
  #mt td.empty{grid-column:1/-1}
  #mt td.hide-sm{display:none}
  #mt .c-model{grid-area:model;font-size:.92rem}#mt .c-worker{grid-area:worker}#mt .c-state{grid-area:state;text-align:left!important}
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
.tab.active{color:var(--accent);background:var(--card2);box-shadow:none}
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
/* OpenRouter typography and restrained surfaces. */
.wrap,.hdr{max-width:1280px}.wrap{padding-top:28px}.hdr{min-height:56px;padding-top:0;padding-bottom:0;gap:24px}.hdr-right{flex:1}.tabs{order:-1;margin-right:auto;border:0;padding:0;border-radius:0;height:56px;align-items:stretch}.tab{border-radius:0;font-weight:500}.tab.active{background:none;color:var(--foreground);box-shadow:inset 0 -2px var(--primary)}
header{background:var(--background);backdrop-filter:none}.logo,.brand .sub,#fleetpill{display:none}.brand h1{font-size:20px;font-weight:600;letter-spacing:-.025em}.section-title,.card h2,h3{font-size:14px;font-weight:600;letter-spacing:0;text-transform:none;color:var(--foreground)}.section-title{margin-top:28px}.kpi .k{font-size:12px;font-weight:400;text-transform:none;letter-spacing:0}.kpi .v{font-size:24px;font-weight:600}.kpi .nospark{display:none}.kpis{margin-bottom:28px}
:focus-visible{outline:2px solid var(--ring);outline-offset:2px}td,.kpi,.rt-counts{font-variant-numeric:tabular-nums}th{font-size:12px;font-weight:500;color:var(--muted-foreground);letter-spacing:0;background:var(--card)}td{font-size:14px;font-weight:400}table{border-collapse:collapse}td,th,table.lt td,table.lt th{padding:12px 14px}small,.sub,.last-tested{font-size:12px!important;color:var(--muted-foreground)}
.btn{background:transparent;border:1px solid var(--border);color:var(--foreground);font-weight:500}.btn:hover{background:var(--muted)}#t-run-all,.t-test{border-color:var(--primary)}#t-run-all:hover,.t-test:hover{background:color-mix(in srgb,var(--primary) 12%,transparent)}
.pill,.tag,.sr,.models-chip,.gpu-chip,.vram-chip{color:var(--foreground);background:transparent;border-color:var(--border);border-radius:6px;font-weight:400}.pill{padding:0;border:0;letter-spacing:0;font-size:12px}.pill::before{width:8px;height:8px;background:var(--muted-foreground)}.p-ok::before{background:var(--success)}.p-warn::before{background:var(--warning)}.p-bad::before{background:var(--destructive)}.status-dot{width:8px;height:8px}.status-dot.offline{background:var(--muted-foreground)}.good,.warn,.bad,.info,.sr.g,.sr.a,.sr.r{color:var(--foreground)}.state-ico{color:var(--muted-foreground)}.usage-bar i,.usage-bar[data-level] i,.f-mem,.f-util,.f-hot{background:var(--muted-foreground)}.spark path[fill]:not([fill="none"]){fill:none}.spark polyline,.spark path{stroke:var(--muted-foreground)}
.model-badge{box-sizing:border-box;white-space:normal;display:inline-block;font:500 11px/1.6 "Geist Mono",ui-monospace,SFMono-Regular,Menlo,monospace;padding:1px 8px;border-radius:6px;max-width:100%;overflow-wrap:anywhere;background:hsl(var(--h) 70% 45% / .10);color:hsl(var(--h) 70% 28%);border:1px solid hsl(var(--h) 60% 45% / .35)}.dark .model-badge{background:hsl(var(--h) 60% 60% / .13);color:hsl(var(--h) 75% 78%);border-color:hsl(var(--h) 60% 60% / .35)}
#t-modal::backdrop{background:rgba(0,0,0,.6)}progress{accent-color:var(--primary)}#t-modal progress{accent-color:var(--primary)}.t-lane progress{display:block;height:4px;border:0}.t-spinner{border-top-color:var(--muted-foreground)}
.row-actions{position:sticky;right:0;width:40px!important;padding:6px!important;text-align:right;background:var(--card);z-index:1}.row-menu{width:28px;height:28px;padding:4px;border:0;border-radius:6px;color:var(--muted-foreground);background:transparent;opacity:.55;cursor:pointer}.row-menu:hover,tr:hover .row-menu,.row-menu:focus-visible{opacity:1;background:var(--muted)}.row-menu svg{width:18px;height:18px}.row-popover{position:fixed;z-index:200;min-width:180px;max-width:calc(100vw - 16px);max-height:calc(100vh - 16px);overflow:auto;padding:4px;background:var(--card);border:1px solid var(--border);border-radius:8px;box-shadow:0 4px 16px rgba(0,0,0,.35)}.row-popover [role=menuitem]{display:block;width:100%;padding:8px 12px;font:400 13px/1.4 inherit;text-align:left;background:none;border:0;border-radius:4px;color:var(--foreground);text-decoration:none;cursor:pointer}.row-popover [role=menuitem]:hover,.row-popover [role=menuitem]:focus{background:var(--muted)}
#live-routing{margin-bottom:28px;padding:20px}.rt-heading{display:flex;align-items:center;justify-content:space-between;gap:12px}.rt-heading h2{margin:0;font-size:14px}.rt-heading p{font-size:12px;color:var(--muted-foreground);margin:4px 0}.rt-stage{width:100%;display:block;overflow:visible;margin:12px 0}.rt-stage .rt-node{fill:var(--card);stroke:var(--border);stroke-width:1}.rt-stage .rt-edge{fill:none;stroke:var(--border);stroke-width:1}.rt-stage text{fill:var(--foreground);font:12px "Plus Jakarta Sans",system-ui,sans-serif}.rt-stage .rt-label{fill:var(--muted-foreground);font-size:10px}.rt-counts{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:16px;border-top:1px solid var(--border);padding-top:16px}.rt-counts span{font-size:12px;color:var(--muted-foreground);display:block}.rt-counts strong{font-size:20px;font-weight:600}.rt-offline{opacity:.4}#rt-idle{font-size:12px;color:var(--muted-foreground)}
@media(pointer:coarse){.row-menu{opacity:1}}
@media(max-width:800px){.hdr{gap:8px;flex-wrap:wrap;padding-top:10px}.hdr-right{flex-wrap:wrap}.tabs{width:100%;height:42px;order:3}.brand h1{font-size:20px}.live{margin-left:auto}#livetxt{width:auto}.tab{flex:1;padding:8px}.hdr-right{gap:8px}.wrap{padding:16px}.row-menu{opacity:1}}
@media(max-width:640px){.rt-counts{grid-template-columns:repeat(2,minmax(0,1fr))}#live-routing{padding:14px}td.row-actions,table.lt tr.wrow td.row-actions{display:flex!important;justify-content:flex-end;width:100%!important}.row-actions::before{display:none!important}.rt-heading{align-items:flex-start}}

.wrap,.hdr{max-width:1440px}.wrap{padding:30px 32px}.hdr{min-height:68px;padding:0 32px}
.brand h1{font-size:18px}.logo{display:grid;width:30px;height:30px;background:var(--primary)}.logo svg{color:var(--on-action)}
.tab.active{color:var(--primary);background:color-mix(in srgb,var(--primary) 7%,transparent);box-shadow:inset 0 -2px var(--primary)}
.fleet-heading{display:flex;align-items:flex-end;justify-content:space-between;gap:20px;margin-bottom:24px}.fleet-heading h2{font-size:30px;letter-spacing:-.04em;margin:4px 0;font-weight:650}.fleet-heading p{margin:0;color:var(--mut);font-size:14px}.eyebrow{font-size:11px;letter-spacing:.13em;text-transform:uppercase;color:var(--mut);font-weight:650}.heading-tag{display:inline-flex;align-items:center;gap:8px;border:1px solid var(--line);border-radius:999px;padding:7px 12px;color:var(--mut);font-size:12px;white-space:nowrap}
.kpis{gap:12px;margin:18px 0 28px}.kpi{min-height:130px;padding:18px 20px;position:relative}.kpi .k{font-size:12px;color:var(--mut)}.kpi .v{font-size:30px;line-height:1.25;letter-spacing:-.035em;margin:8px 0}.kpi .s{font-size:12px;white-space:normal;overflow:visible}.kpi .spark{height:24px!important;opacity:.65;margin-top:12px!important}.kpi:first-child{border-color:color-mix(in srgb,var(--primary) 40%,var(--line))}.kpi:first-child .v{color:var(--primary)}
.card{padding:20px}.section-title{font-size:16px;margin:30px 0 14px}.card h2{font-size:15px;margin-bottom:16px}.toolbar{gap:12px}.toolbar label{font-size:12px;color:var(--mut)}.in{border-radius:7px;background:var(--card);color:var(--fg);min-height:36px}#o-range{margin-left:8px}.range-toolbar{justify-content:space-between;border-bottom:1px solid var(--line);padding-bottom:12px}
#live-routing{padding:22px;margin:0 0 28px;background:radial-gradient(ellipse at 50% 0%,color-mix(in srgb,var(--primary) 4%,transparent),transparent 65%),var(--card)}.rt-heading h2{font-size:16px}.rt-heading p{font-size:12px}.rt-viewport{max-height:360px;overflow:auto;scrollbar-width:thin;scrollbar-color:var(--line2) transparent}.rt-stage .rt-node{fill:var(--card2);stroke:var(--line2)}.rt-stage .rt-edge{stroke:var(--line2);stroke-dasharray:3 5;opacity:.6}.rt-counts strong{font-size:24px;letter-spacing:-.035em}.rt-counts>div{padding:4px 0}.rt-counts>div+div{border-left:1px solid var(--line);padding-left:20px}.rt-counts span{margin-bottom:8px}#rt-idle{padding:8px 0;border-top:1px solid var(--line)}
.btn{border-radius:7px;transition:background .18s,border-color .18s,transform .18s}.btn:hover{border-color:var(--line2)}.btn:active{transform:translateY(1px)}#t-run-all{background:var(--primary);color:var(--on-action)}#t-run-all:hover{background:var(--primary);filter:brightness(1.08)}.row-menu{width:36px;height:36px;opacity:.8}.row-popover{padding:6px}.row-popover [role=menuitem]{min-height:36px}.card,.device-card{transition:border-color .2s}.device-card:hover{border-color:var(--line2)}
.good,.sr.g{color:var(--success)}.warn,.sr.a{color:var(--warning)}.bad,.sr.r{color:var(--destructive)}.info{color:var(--blue)}.usage-bar i,.f-mem{background:var(--cyan)}.f-util{background:var(--success)}.f-hot,.usage-bar[data-level="high"] i{background:var(--warning)}.bar>i,.usage-bar i{transition:width .4s ease}.slots i.on{background:var(--cyan)}.slots i.full{background:var(--warning)}.spark path{stroke:var(--cyan)}
.detail-chart h3{font-size:14px;margin:0}.detail-chart{min-width:0;padding:18px}.chart-meta{display:flex;align-items:center;justify-content:space-between;gap:8px;color:var(--mut);font-size:12px;margin:8px 0 12px}.chart-value{font-size:24px;font-weight:600;color:var(--fg);letter-spacing:-.03em}.chart-value small{font-size:12px!important;font-weight:400}.detail-plot{display:block;width:100%;height:auto;min-height:170px;overflow:visible}.detail-plot text{font-size:11px;fill:var(--mut)}.chart-grid{stroke:var(--line);stroke-dasharray:3 5;stroke-width:1}.chart-line{stroke:var(--cyan);stroke-width:2;vector-effect:non-scaling-stroke}.chart-point{fill:var(--cyan);stroke:var(--card);stroke-width:1.5;vector-effect:non-scaling-stroke}.detail-empty{min-height:180px;display:grid;place-content:center;gap:8px;text-align:center;background:repeating-linear-gradient(0deg,transparent,transparent 44px,var(--line) 45px,transparent 46px);border:1px dashed var(--line);border-radius:8px;color:var(--mut);font-size:13px}.detail-empty::before{content:'—';font-size:28px;color:var(--dim)}.chart-foot{display:flex;justify-content:space-between;gap:8px;color:var(--mut);font-size:11px;margin-top:8px}.plot-note{font-size:12px;line-height:1.6;color:var(--mut)}#minute-plot .card{padding:16px 0 0;border:0;background:none}#overview-charts{grid-template-columns:repeat(3,minmax(0,1fr));margin:16px 0 28px}.gpu-section{margin-top:28px}.g2{gap:16px}
@keyframes fleet-enter{from{opacity:0;transform:translateY(8px)}to{opacity:1;transform:translateY(0)}}
@media(prefers-reduced-motion:no-preference){main>section:not(.hide){animation:fleet-enter .28s ease-out}.kpi{animation:fleet-enter .35s ease-out both}.kpi:nth-child(2){animation-delay:35ms}.kpi:nth-child(3){animation-delay:70ms}.kpi:nth-child(4){animation-delay:105ms}.row-popover:not([hidden]){animation:fleet-enter .14s ease-out}}
@media(max-width:1000px){#overview-charts{grid-template-columns:1fr}.wrap{padding:24px}.hdr{padding-left:24px;padding-right:24px}.kpis{grid-template-columns:repeat(2,minmax(0,1fr))}}
@media(min-width:641px) and (max-width:800px){.hdr{padding:12px 16px 0}.hdr-right{flex-basis:100%}.tabs{height:44px;overflow-x:auto;flex-wrap:nowrap}}@media(min-width:801px) and (max-width:1100px){.hdr{gap:10px;padding-left:16px;padding-right:16px}.hdr-right{flex-wrap:nowrap;gap:6px}.tab{padding-left:8px;padding-right:8px}#livetxt{width:auto}}@media(max-width:640px){.gpu-toolbar{display:grid;grid-template-columns:1fr}.gpu-toolbar label{display:grid;grid-template-columns:80px minmax(0,1fr);align-items:center}.gpu-toolbar select{width:100%;min-width:0}.wrap{padding:20px 16px}.hdr{padding:12px 16px 0}.hdr-right{flex-basis:100%}.tabs{width:100%;height:44px;overflow-x:auto;flex-wrap:nowrap}.tab{flex-shrink:0}.tab{min-height:44px}.fleet-heading{align-items:flex-start;flex-direction:column;gap:12px}.fleet-heading h2{font-size:26px}.fleet-heading p{font-size:13px}.heading-tag{display:none}.card{padding:16px}.kpi{padding:14px;min-height:120px}.kpi .v{font-size:26px}.kpi .s{font-size:11px}.kpis{gap:10px}.range-toolbar{align-items:flex-start}.range-toolbar>span{font-size:11px}.rt-viewport{max-height:320px}.rt-counts{gap:16px}.rt-counts>div+div{padding-left:0;border:0}.rt-counts strong{font-size:22px}.rt-counts span{font-size:11px}#live-routing{padding:16px}.rt-heading{align-items:flex-start}.rt-heading h2{font-size:15px}.rt-heading p{max-width:190px}.btn,.row-menu,.row-popover [role=menuitem]{min-height:44px}.row-menu{width:44px}.detail-plot{min-height:150px}.detail-chart{padding:14px}.chart-foot{flex-wrap:wrap}.toolbar .in{font-size:16px}.legend{gap:10px}}
@media(prefers-reduced-motion:reduce){*,*::before,*::after{animation:none!important;transition:none!important;scroll-behavior:auto!important}}
@media(forced-colors:active){.tab.active{border-bottom:2px solid Highlight}.chart-line,.chart-point{stroke:CanvasText}.card,.btn{border:1px solid CanvasText}}

.work-board{margin:0 0 20px;padding:22px;border:1px solid var(--line);border-radius:12px;background:var(--card)}.work-heading{display:flex;justify-content:space-between;align-items:center;gap:16px}.work-heading h2{font-size:16px;margin:0}.work-heading p{font-size:12px;color:var(--mut);margin:6px 0}.work-count{font-size:12px;color:var(--primary);white-space:nowrap}.work-lanes{display:grid;gap:14px;margin-top:18px;max-height:620px;overflow:auto;padding:2px;scrollbar-width:thin}.work-lane{border:1px solid var(--line);border-radius:10px;overflow:hidden}.work-lane>header{display:flex;justify-content:space-between;gap:12px;padding:12px 16px;background:var(--card2);font-size:13px}.work-columns{display:grid;grid-template-columns:1fr 1fr;gap:1px;background:var(--line)}.work-column{background:var(--card);padding:14px;min-width:0}.work-column>h3{font-size:11px;text-transform:uppercase;letter-spacing:.1em;color:var(--mut);margin:0 0 12px}.work-item{border:1px solid var(--line);border-left:3px solid var(--warning);border-radius:7px;margin:8px 0;background:var(--bg);font-size:12px}.work-item[data-status=running]{border-left-color:var(--success)}.work-item>summary{padding:12px;cursor:pointer;min-height:44px;overflow-wrap:anywhere;display:flex;align-items:center;justify-content:space-between;gap:8px}.work-item>summary::after{content:'＋';color:var(--mut)}.work-item[open]>summary::after{content:'−'}.work-item>summary:focus-visible{outline-offset:-3px}.work-detail{padding:0 12px 12px;display:none;overflow-wrap:anywhere}.work-detail dl{display:grid;grid-template-columns:100px minmax(0,1fr);gap:8px;margin:0}.work-detail dt{color:var(--mut)}.work-detail dd{margin:0}.work-item[open]>.work-detail{display:block}.work-empty{padding:18px;color:var(--mut);font-size:13px;border:1px dashed var(--line);border-radius:8px}.work-note{font-size:12px;color:var(--mut);line-height:1.5}.work-muted{color:var(--mut);font-size:12px}.work-age{font-variant-numeric:tabular-nums;color:var(--mut);white-space:nowrap}@media(hover:hover){.work-item:hover>.work-detail{display:block}}@media(max-width:640px){.work-board{padding:16px}.work-heading{align-items:flex-start;flex-direction:column;gap:4px}.work-columns{grid-template-columns:1fr}.work-lanes{max-height:700px}.work-lane>header{flex-wrap:wrap}.work-detail dl{grid-template-columns:80px minmax(0,1fr)}}
.test-outcome{display:flex;flex-direction:column;gap:5px}.test-state{font-size:12px}.test-state-ok{color:var(--success)}.test-state-error{color:var(--error)}.test-state-skipped,.test-state-idle{color:var(--muted-fg)}.test-reason{font-size:12px;line-height:1.5}.test-outcome time{font-size:10px}.test-result-detail{padding:16px}.test-result-detail h4{margin:0 0 8px}.test-result-detail>p{margin:0 0 16px}.test-result-detail summary{cursor:pointer;color:var(--muted-fg)}.test-embedding{margin:16px 0}.test-embedding dl{display:grid;grid-template-columns:minmax(0,180px) 1fr;gap:8px}.test-embedding dd{margin:0;font-variant-numeric:tabular-nums}
@media(max-width:800px){#tab-models .toolbar>*{max-width:100%;min-width:0;box-sizing:border-box}#tab-models .card>h2{display:flex;flex-wrap:wrap;gap:12px}#tab-models .legend{float:none;flex-wrap:wrap}#mt .pill{white-space:normal;overflow-wrap:anywhere}#mt .last-tested{display:block;margin-top:6px}}
</style>
<style id="fleet-live-css">
/* Live fleet view: queue lane, device grid, route traces, decision ticker. CSS + SVG only. */
#fleet-live{--fl-routed:var(--success);--fl-rerouted:var(--warning);--fl-cold:var(--blue);--fl-shed:var(--destructive);--fl-error:var(--purple);margin:0 0 24px;padding:20px;background:radial-gradient(ellipse at 50% 0%,color-mix(in srgb,var(--primary) 5%,transparent),transparent 62%),var(--card)}
.fl-head{display:flex;align-items:flex-start;justify-content:space-between;gap:12px;flex-wrap:wrap}.fl-head h2{margin:0;font-size:18px;letter-spacing:-.02em}.fl-head p{margin:4px 0 0;font-size:12px;color:var(--muted-foreground)}
.fl-head-r{display:flex;align-items:center;gap:10px}
.fl-pill{display:inline-flex;align-items:center;gap:6px;font-size:11px;font-weight:600;letter-spacing:.03em;padding:3px 9px;border-radius:999px;border:1px solid color-mix(in srgb,var(--c,var(--muted-foreground)) 40%,transparent);color:var(--c,var(--muted-foreground));background:color-mix(in srgb,var(--c,var(--muted-foreground)) 11%,transparent);white-space:nowrap}
.fl-pill::before{content:"";width:6px;height:6px;border-radius:50%;background:currentColor}
.fl-pill.live::before{animation:fl-beat 1.6s ease-in-out infinite}
.fl-pill.g{--c:var(--success)}.fl-pill.a{--c:var(--warning)}.fl-pill.r{--c:var(--destructive)}.fl-pill.b{--c:var(--blue)}.fl-pill.v{--c:var(--purple)}.fl-pill.d{--c:var(--muted-foreground)}
.fl-sample{margin:12px 0 0;padding:8px 12px;border:1px dashed var(--warning);border-radius:8px;color:var(--warning);font-size:12px;font-weight:600;background:color-mix(in srgb,var(--warning) 9%,transparent)}
.fl-kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(120px,1fr));gap:1px;margin:16px 0;border:1px solid var(--line);border-radius:10px;overflow:hidden;background:var(--line)}@media(max-width:900px){.fl-kpis{grid-template-columns:repeat(3,minmax(0,1fr))}}@media(max-width:520px){.fl-kpis{grid-template-columns:repeat(2,minmax(0,1fr))}}
.fl-kpi{background:var(--card);padding:10px 14px;min-width:0}.fl-kpi span{display:block;font-size:11px;color:var(--muted-foreground)}.fl-kpi strong{display:block;font-size:22px;letter-spacing:-.03em;font-variant-numeric:tabular-nums;line-height:1.25}.fl-kpi small{font-size:11px;font-weight:400;color:var(--muted-foreground);letter-spacing:0}
.fl-kpi.bad strong{color:var(--fl-shed)}.fl-kpi.warn strong{color:var(--fl-rerouted)}
.fl-stage{position:relative;padding-left:18px}
.fl-svg{position:absolute;left:0;top:0;width:100%;height:100%;pointer-events:none;overflow:visible;z-index:2}
.fl-rail{fill:none;stroke:var(--line2);stroke-width:1.25;stroke-dasharray:2 5;opacity:.5}
.fl-trace{fill:none;stroke-width:2.5;stroke-linecap:round;stroke-linejoin:round;stroke-dasharray:1;stroke-dashoffset:1;animation:fl-draw .9s ease-out forwards,fl-fade .9s 1s ease-in forwards}
.fl-shedmark text{font:700 11px "Plus Jakarta Sans",system-ui,sans-serif;fill:var(--fl-shed)}.fl-shedmark{animation:fl-fade 1.2s 2.4s ease-in forwards}
.fl-queue{position:relative;z-index:1;border:1px solid var(--line);border-radius:12px;padding:12px 14px 14px;background:color-mix(in srgb,var(--card2) 60%,var(--card));transition:border-color .3s,box-shadow .3s}
.fl-queue.flash{border-color:var(--fl-shed);box-shadow:0 0 0 3px color-mix(in srgb,var(--fl-shed) 22%,transparent)}
.fl-lane-head{display:flex;align-items:baseline;justify-content:space-between;gap:10px;flex-wrap:wrap;margin-bottom:10px}.fl-lane-head h3{margin:0;font-size:13px;letter-spacing:.02em}.fl-lane-head h3 span{color:var(--muted-foreground);font-weight:500;margin-left:6px}
.fl-note{font-size:11px;color:var(--muted-foreground)}
.fl-empty{margin:0;font-size:12px;color:var(--muted-foreground)}
.fl-enter{animation:fl-in .42s cubic-bezier(.2,.7,.2,1) both}
.fl-leave{animation:fl-out .4s cubic-bezier(.5,0,.8,.4) forwards;pointer-events:none}
.fl-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(262px,1fr));gap:34px 14px;margin-top:34px}
.fl-card{position:relative;z-index:1;border:1px solid var(--line);border-top:3px solid var(--line2);border-radius:12px;padding:12px 13px;background:var(--card);display:grid;gap:10px;align-content:start;min-width:0;transition:box-shadow .3s,border-color .3s}
.fl-card.ws-busy{border-top-color:var(--blue)}.fl-card.ws-available{border-top-color:var(--success)}.fl-card.ws-user,.fl-card.ws-pending{border-top-color:var(--warning)}.fl-card.ws-circuit{border-top-color:var(--destructive)}.fl-card.ws-offline,.fl-card.ws-unknown{border-top-color:var(--line2);opacity:.78}
.fl-card.hit{border-color:var(--hit);box-shadow:0 0 0 3px color-mix(in srgb,var(--hit) 22%,transparent)}
.fl-card header{position:static;display:flex;align-items:center;justify-content:space-between;gap:8px;border:0;background:none;backdrop-filter:none;padding:0}.fl-card h4{margin:0;font-size:14px;letter-spacing:-.01em;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.fl-sub{font-size:11px;color:var(--muted-foreground)}
.fl-slots{display:flex;align-items:center;gap:8px}.fl-seg{display:flex;gap:3px;flex:1}.fl-seg i{height:8px;flex:1;max-width:28px;border-radius:2px;background:var(--muted);border:1px solid var(--line)}.fl-seg i.on{background:var(--blue);border-color:var(--blue);animation:fl-beat 1.8s ease-in-out infinite}.fl-slots b{font-size:12px;font-variant-numeric:tabular-nums;white-space:nowrap}
.fl-chips{display:grid;gap:6px;min-height:34px;align-content:start}
.fl-chip{--h:200;position:relative;display:grid;grid-template-columns:minmax(0,1fr) auto;gap:1px 8px;padding:6px 9px 8px;border-radius:8px;border:1px solid color-mix(in srgb,hsl(var(--h) 70% 60%) 45%,var(--line));background:color-mix(in srgb,hsl(var(--h) 70% 60%) 9%,var(--card));overflow:hidden;font-size:11px;color:var(--muted-foreground)}
.fl-chip .fl-cm{font-size:12px;font-weight:700;color:var(--foreground);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.fl-chip .fl-ct{font-weight:700;color:var(--foreground);font-variant-numeric:tabular-nums}
.fl-chip .fl-cx{grid-column:1/-1;display:flex;gap:10px;flex-wrap:wrap}
.fl-off{font-style:normal;font-size:9.5px;font-weight:700;margin-left:5px;padding:0 5px;border-radius:999px;border:1px solid color-mix(in srgb,var(--warning) 60%,var(--line2));color:var(--warning);white-space:nowrap}
.fl-chip .fl-cold{color:var(--fl-cold);font-weight:700}.fl-chip .fl-re{color:var(--fl-rerouted);font-weight:700}
.fl-chip::after{content:"";position:absolute;left:0;bottom:0;height:3px;width:42%;background:linear-gradient(90deg,transparent,hsl(var(--h) 75% 62%),transparent);animation:fl-sweep 1.5s linear infinite}
.fl-chip.ghost{border-style:dashed;background:none}.fl-chip.ghost::after{display:none}
.fl-none{font-size:12px;color:var(--muted-foreground);padding:4px 0}
.fl-gpus{display:grid;gap:8px}
.fl-gpu{--fan:var(--ld);display:grid;grid-template-columns:auto minmax(0,1fr) auto;align-items:center;gap:2px 9px;font-size:11px;color:var(--muted-foreground)}
.fl-gpu b{color:var(--foreground);font-variant-numeric:tabular-nums}.fl-gpu>b{grid-column:3;grid-row:1}
.fl-gname{grid-column:2;grid-row:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.fl-vtxt,.fl-gpu>.fl-vram{grid-column:2/4}.fl-vtxt{min-width:0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.fl-vram{grid-column:1/-1;height:5px;border-radius:3px;background:var(--muted);overflow:hidden}.fl-vram i{display:block;height:100%;background:var(--cyan);transition:width .4s,background-color .6s}.fl-vram[data-vl=idle] i{background:var(--ld-idle)}.fl-vram[data-vl=low] i{background:var(--ld-low)}.fl-vram[data-vl=mid] i{background:var(--ld-mid)}.fl-vram[data-vl=high] i{background:var(--ld-high)}.fl-vram.na{background:repeating-linear-gradient(90deg,var(--muted) 0 4px,transparent 4px 7px)}
.fl-vtot{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:3px 8px;font-size:11px;color:var(--muted-foreground);border-top:1px dashed var(--line);padding-top:6px}.fl-vtot b{color:var(--foreground);font-variant-numeric:tabular-nums}
/* GPU card graphic: a vector board (shroud, fan well, heatsink fins, heat pipes, PCIe edge) from the #gpu-art symbol, one real fan on
   top and a row of VRAM chips that light up with memory use. Only the rotor moves (transform), so 30+ cards stay on the
   compositor. Colour follows GPU utilization on one scale: idle <=10 grey-blue, <=50 green, <=80 amber, >80 red; no
   telemetry = neutral grey. --ld is a registered colour so it eases between levels. */
@property --ld{syntax:'<color>';inherits:true;initial-value:#8a8f98}
:root{--ld-idle:#7d93ab;--ld-low:#2bb673;--ld-mid:#e8a317;--ld-high:#ef4a4a;--ld-na:#8a8f98}
.fl-gpu{--ld:var(--ld-na);transition:--ld .6s ease}
.fl-gpu[data-ld=idle]{--ld:var(--ld-idle)}.fl-gpu[data-ld=low]{--ld:var(--ld-low)}.fl-gpu[data-ld=mid]{--ld:var(--ld-mid)}.fl-gpu[data-ld=high]{--ld:var(--ld-high)}
.fl-gcol{grid-column:1;grid-row:1/4;display:grid;justify-items:start;gap:4px;align-self:start}
.fl-gfx{--k:.3;position:relative;display:block;width:calc(var(--L)*var(--k)*1px);aspect-ratio:var(--L)/var(--T);margin:0}
.fl-art{position:absolute;inset:0;width:100%;height:100%;display:block;overflow:visible;shape-rendering:geometricPrecision;transition:filter .6s}
.fl-gpu[data-ld=low] .fl-art,.fl-gpu[data-ld=mid] .fl-art,.fl-gpu[data-ld=high] .fl-art{filter:drop-shadow(0 0 3px color-mix(in srgb,var(--ld) 55%,transparent))}
.fl-gpu[data-ld=high] .fl-art{filter:drop-shadow(0 0 5px color-mix(in srgb,var(--ld) 75%,transparent))}
.fl-vchips rect{fill:color-mix(in srgb,var(--foreground) 14%,var(--card2));stroke:color-mix(in srgb,var(--foreground) 30%,var(--card2));stroke-width:.7;transition:fill .6s}.fl-vchips rect.on{fill:var(--vl,var(--ld));stroke:color-mix(in srgb,var(--vl,var(--ld)) 60%,#fff)}
.fl-fan{position:absolute;aspect-ratio:1;border-radius:50%;color:var(--fan);transition:color .6s;background:radial-gradient(circle at 38% 32%,color-mix(in srgb,var(--background) 80%,transparent),color-mix(in srgb,#000 55%,var(--background)));box-shadow:inset 0 0 0 1px color-mix(in srgb,var(--fan) 60%,var(--line2)),inset 1px 2px 4px rgba(0,0,0,.55),inset -1px -1px 2px rgba(255,255,255,.12)}
.fl-fan::after{content:"";position:absolute;left:50%;top:50%;width:26%;aspect-ratio:1;transform:translate(-50%,-50%);border-radius:50%;background:radial-gradient(circle at 34% 28%,rgba(255,255,255,.85),color-mix(in srgb,var(--fan) 40%,#555) 55%,rgba(0,0,0,.4));box-shadow:0 0 0 1px rgba(0,0,0,.3);pointer-events:none}
.fl-shim{animation:fl-shim 1.6s ease-in-out infinite;opacity:0}
@keyframes fl-shim{0%{transform:translateY(2px);opacity:0}30%{opacity:.75}100%{transform:translateY(-6px);opacity:0}}
.fl-card.fl-idle .fl-fine{display:none}.fl-card.fl-idle .fl-edge{stroke-width:2.6}
.fl-rotor{position:absolute;inset:6%;display:block;animation:fl-spin 1s linear infinite;will-change:transform;backface-visibility:hidden}
.fl-rotor svg{display:block;width:100%;height:100%;fill:currentColor}
.fl-ring{position:absolute;left:-6%;top:-6%;width:112%;height:112%;display:none;transform:rotate(-90deg);overflow:visible}
.fl-ring circle{fill:none;stroke-width:3}.fl-ring-t{stroke:var(--muted)}.fl-ring-v{stroke:var(--fan);stroke-linecap:round}
.fl-lp{display:inline-flex;align-items:center;gap:4px;padding:0 6px;border-radius:999px;font-size:10.5px;font-weight:600;line-height:16px;color:var(--foreground);font-variant-numeric:tabular-nums;border:1px solid color-mix(in srgb,var(--ld) 70%,var(--line2));background:color-mix(in srgb,var(--ld) 16%,transparent)}
.fl-lp::before{content:"";width:6px;height:6px;border-radius:50%;background:var(--ld)}
.fl-lock{position:absolute;right:7%;top:30%;width:12%;height:auto;aspect-ratio:12/14;color:var(--warning);fill:var(--warning);filter:none}
.fl-gpu.off{--fan:var(--muted-foreground)}.fl-gpu.off .fl-vram i{background:var(--muted-foreground)}.fl-gpu.off .fl-gcol .fl-gfx{opacity:.6}.fl-gpu.off .fl-art{filter:none}.fl-gpu.off .fl-gfx .fl-lock{opacity:1}
.fl-gpus.n0 .fl-gpu{--fan:var(--muted-foreground)}.fl-gpus.n0 .fl-gfx{opacity:.55}
/* Tests tab GPU badges (testGpuBadge): static, so nothing to change for reduced motion. */
.tg-list{display:flex;flex-wrap:wrap;gap:4px;min-width:0}
.tg{--tg:var(--muted-foreground);position:relative;display:inline-flex;align-items:center;gap:5px;max-width:100%;min-width:0;box-sizing:border-box;padding:2px 8px 2px 3px;border-radius:999px;border:1px solid color-mix(in srgb,var(--tg) 45%,var(--line));background:color-mix(in srgb,var(--tg) 10%,var(--card));font-size:11.5px;line-height:1.35;color:var(--foreground);white-space:nowrap;vertical-align:middle;cursor:default}
.tg-n{font-weight:650;min-width:0;overflow:hidden;text-overflow:ellipsis}.tg-v{flex:none;color:var(--tg);font-weight:650;font-variant-numeric:tabular-nums}
.tg-i{flex:none;font-size:10px;font-weight:700;line-height:1.2;color:var(--muted-foreground);border:1px solid var(--line2);border-radius:4px;padding:0 3px}
.tg-gfx{position:relative;flex:none;display:block;width:25px;height:14px;margin-bottom:2px;border-radius:3px;border:1px solid color-mix(in srgb,var(--tg) 55%,var(--line2));background:linear-gradient(180deg,var(--card2),color-mix(in srgb,var(--card2) 70%,var(--background)))}
.tg-gfx::before{content:"";position:absolute;right:2px;top:3px;bottom:3px;width:8px;border-radius:1px;background:repeating-linear-gradient(90deg,var(--line2) 0 1px,transparent 1px 2.5px);opacity:.8}
.tg-gfx::after{content:"";position:absolute;left:6px;right:5px;bottom:-3px;height:2px;border-radius:0 0 1px 1px;background:repeating-linear-gradient(90deg,color-mix(in srgb,var(--warning) 75%,transparent) 0 1.5px,transparent 1.5px 2.5px)}
.tg-fan{position:absolute;left:1px;top:1px;width:10px;height:10px;border-radius:50%;border:1px solid color-mix(in srgb,var(--tg) 65%,var(--line2));background:var(--card);color:var(--tg)}.tg-fan svg{display:block;width:100%;height:100%;fill:currentColor}
.tg-x{--tg:var(--purple)}.tg-hi{--tg:var(--blue)}.tg-mid{--tg:var(--cyan)}.tg-lo{--tg:var(--warning)}.tg-amd{--tg:var(--coral)}.tg-intel{--tg:var(--blue)}.tg-na{--tg:var(--muted-foreground)}
.tg-x:not(.tg-unsure){box-shadow:0 0 0 1px color-mix(in srgb,var(--purple) 18%,transparent),0 0 8px color-mix(in srgb,var(--purple) 22%,transparent)}
.tg-unsure{border-style:dashed;background:transparent;color:var(--muted-foreground)}.tg-unsure .tg-v{color:var(--muted-foreground)}.tg-unsure .tg-gfx{opacity:.6;filter:grayscale(.7)}
.tg-q{flex:none;display:inline-grid;place-items:center;width:13px;height:13px;border-radius:50%;border:1px solid var(--line2);font-size:9.5px;font-weight:700;line-height:1;color:var(--muted-foreground);cursor:help}
.tg-sr{position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0 0 0 0);white-space:nowrap}
.tg-none{border-style:dashed;background:transparent}.tg-none .tg-n{font-weight:500;color:var(--muted-foreground)}.tg-none .tg-gfx{border-style:dashed;opacity:.6}
@keyframes fl-spin{to{transform:rotate(1turn)}}
@media(prefers-reduced-motion:reduce){.fl-rotor{animation:none!important}.fl-ring{display:block}.fl-fan,.fl-gpu,.fl-art,.fl-vram i,.fl-vchips rect{transition:none!important}.fl-shim{animation:none!important;opacity:.7!important}}
.fl-temp.warn{color:var(--warning)}.fl-temp.bad{color:var(--destructive)}
.fl-models{display:flex;flex-wrap:wrap;gap:4px}.fl-models span{font-size:11px;padding:1px 7px;border-radius:5px;border:1px solid var(--line);color:var(--foreground);max-width:100%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.fl-foot{display:flex;justify-content:space-between;gap:8px;flex-wrap:wrap;font-size:11px;color:var(--muted-foreground);border-top:1px solid var(--line);padding-top:8px}
.fl-last{font-weight:600}
.fl-k{font-size:10px;letter-spacing:.06em;text-transform:uppercase;color:var(--muted-foreground)}
.fl-card.ws-online{border-top-color:var(--cyan)}
.fl-sum{font-size:12px;color:var(--muted-foreground)}.fl-sum b{color:var(--foreground);font-variant-numeric:tabular-nums}
.fl-mline{font-size:12px;color:var(--foreground);overflow-wrap:anywhere}
.fl-chip .fl-basis{color:var(--foreground)}.fl-models .fl-sub{border:0;padding:1px 2px}
.fl-nchip{--h:200;display:inline-flex;gap:6px;align-items:baseline;padding:1px 8px;border-radius:6px;border:1px solid color-mix(in srgb,hsl(var(--h) 70% 60%) 45%,var(--line));background:color-mix(in srgb,hsl(var(--h) 70% 60%) 9%,var(--card));font-size:11px;max-width:100%}.fl-nchip b{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.fl-legend{display:flex;flex-wrap:wrap;gap:5px 12px;margin:0 0 10px;padding:7px 10px;border:1px solid var(--line);border-radius:8px;font-size:11px;color:var(--muted-foreground);align-items:center;background:color-mix(in srgb,var(--muted-foreground) 4%,transparent)}.fl-legend i{display:inline-block;width:7px;height:7px;border-radius:50%;margin-right:6px;vertical-align:middle;background:var(--c)}.fl-legend .fl-legend-label{margin-right:2px;font-weight:600}.fl-legend .lg-wait{--c:hsl(101 54% 31%)}.fl-legend .lg-route{--c:hsl(212 62% 42%)}.fl-legend .lg-run{--c:hsl(174 64% 29%)}.fl-legend .lg-ok{--c:hsl(135 66% 39%)}.fl-legend .lg-fail{--c:hsl(0 66% 43%)}.fl-legend .lg-model{--c:hsl(262 40% 33%)}
.fl-ticker{margin-top:18px;border-top:1px solid var(--line);padding-top:14px}.fl-ticker h3{margin:0 0 8px;font-size:13px;display:flex;justify-content:space-between;align-items:center;gap:8px}
.fl-ticker ol{list-style:none;margin:0;padding:0;display:flex;flex-direction:column}
.fl-ticker li{display:grid;grid-template-columns:62px 92px minmax(0,1fr);gap:4px 10px;align-items:baseline;padding:6px 0;border-bottom:1px solid var(--line);font-size:12px}
.fl-ticker ol:not(.all) li.fl-more{display:none}.fl-tmore{font-size:11px;padding:2px 10px;min-height:0;height:auto}
.fl-ticker time{color:var(--muted-foreground);font-variant-numeric:tabular-nums}
.fl-ticker .fl-why{grid-column:3;color:var(--muted-foreground);font-size:11px;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;overflow-wrap:anywhere}
.fl-ticker .fl-what{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.fl-ticker .fl-what b{margin-right:8px}
.fl-oc{--c:var(--muted-foreground);justify-self:start;font-size:11px;font-weight:700;padding:1px 8px;border-radius:5px;color:var(--c);background:color-mix(in srgb,var(--c) 13%,transparent);border:1px solid color-mix(in srgb,var(--c) 35%,transparent);white-space:nowrap}
.fl-oc.routed{--c:var(--fl-routed)}.fl-oc.rerouted{--c:var(--fl-rerouted)}.fl-oc.cold_load{--c:var(--fl-cold)}.fl-oc.shed{--c:var(--fl-shed)}.fl-oc.error{--c:var(--fl-error)}
.fl-attr{margin:12px 0 0;font-size:12px;color:var(--muted-foreground)}
.fl-stale .fl-grid,.fl-stale .fl-queue{opacity:.55}
.fl-classic{margin:0 0 24px}.fl-classic>summary{cursor:pointer;color:var(--muted-foreground);font-size:12px;padding:6px 2px}
@keyframes fl-in{from{opacity:0;transform:translateX(-26px) scale(.96)}to{opacity:1;transform:none}}
@keyframes fl-out{to{opacity:0;transform:translateY(34px) scale(.92)}}
@keyframes fl-sweep{from{transform:translateX(-100%)}to{transform:translateX(260%)}}
@keyframes fl-beat{50%{opacity:.45}}
@keyframes fl-draw{to{stroke-dashoffset:0}}
@keyframes fl-fade{to{opacity:0}}
@media(max-width:760px){#fleet-live{padding:14px}.fl-grid{grid-template-columns:minmax(0,1fr);gap:28px}.fl-stage{padding-left:14px}.fl-ticker li{grid-template-columns:56px minmax(0,1fr)}.fl-ticker .fl-what,.fl-ticker .fl-why{grid-column:1/-1}.fl-ticker .fl-oc{grid-column:2;grid-row:1}.fl-kpi strong{font-size:19px}}
@media(prefers-reduced-motion:reduce){.fl-enter,.fl-leave,.fl-chip::after,.fl-seg i.on,.fl-pill.live::before{animation:none!important}.fl-leave{display:none}.fl-trace{display:none}.fl-qlane{scroll-behavior:auto}}

/* ---- 3D boxes (CSS 3D transforms only), per-GPU stacks, device-not-reported area, no inner scrolling ---- */
.fl-qlane{display:flex;flex-wrap:wrap;gap:8px 6px;padding:8px 2px 4px;align-items:flex-start;overflow:visible}.fl-qlane:empty{display:none}
.fl-unrep{margin-top:26px;border:1px dashed var(--line2);border-radius:12px;padding:12px 13px;background:color-mix(in srgb,var(--card2) 40%,var(--card));position:relative;z-index:1}
.fl-unrep h4{margin:0 0 8px;font-size:13px;display:flex;gap:10px;align-items:baseline;flex-wrap:wrap}.fl-unrep h4 span{font-size:11px;font-weight:400;color:var(--muted-foreground)}
.fl-urgrid{display:grid;grid-template-columns:repeat(auto-fill,minmax(230px,1fr));gap:8px}
.fl-ur{border:1px solid var(--line);border-radius:8px;padding:6px 9px;font-size:11px;color:var(--muted-foreground);min-width:0;display:grid;gap:1px}.fl-ur b{font-size:12px;color:var(--foreground);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.fl-ur em{color:var(--warning);font-style:normal;font-weight:600}
.fl-chip{animation:fl-pop .35s ease-out}
#tab-live .rt-viewport,#tab-live .work-lanes,#tab-live .rt-queue-list,#tab-live .lb-requests,#tab-live .lb-workers,#tab-live .fl-qlane,#tab-live .fl-grid,#tab-live .fl-ticker ol{max-height:none!important;overflow:visible!important}
#tab-live,#tab-live .fl-stage,#tab-live .card{min-width:0;max-width:100%}
@keyframes fl-pop{from{opacity:0;transform:scale(.94)}}
</style>
<style id="fleet-queue-css">
/* Top queue: every waiting request (inference + diagnostic batch) as a large 3D box; drag = visual order only. */
.fq-hint{font-size:11px;color:var(--muted-foreground)}
.fq-reset{font-size:11px;padding:1px 8px;border-radius:6px;border:1px solid var(--line);background:none;color:var(--muted-foreground);cursor:pointer}
#fq-pop{position:fixed;z-index:500;width:min(330px,calc(100vw - 16px));padding:10px 12px;border:1px solid var(--line2);border-radius:10px;background:var(--card);box-shadow:0 12px 32px rgba(0,0,0,.35);font-size:12px;pointer-events:none}
#fq-pop dl,.fq-dl{display:grid;grid-template-columns:96px minmax(0,1fr);gap:5px 10px;margin:6px 0 0}#fq-pop dt,.fq-dl dt{color:var(--muted-foreground)}#fq-pop dd,.fq-dl dd{margin:0;overflow-wrap:anywhere}
.fq-detail{padding:12px;font-size:13px}.fq-detail h3{margin:6px 0 2px;font-size:15px}.fq-detail h4{margin:14px 0 4px;font-size:11px;letter-spacing:.08em;text-transform:uppercase;color:var(--muted-foreground)}
.fq-detail .fq-back{font-size:12px;padding:3px 10px;border-radius:6px;border:1px solid var(--line);background:none;color:var(--foreground);cursor:pointer}
.fq-note{color:var(--muted-foreground);font-size:11.5px;margin:6px 0 0}
.fl-card.fl-idle{gap:6px;padding:9px 11px;opacity:.86}
.fl-card.fl-idle>.fl-chips,.fl-card.fl-idle>div:has(>.fl-models),.fl-card.fl-idle>div:has(>.fl-mline),.fl-card.fl-idle>.fl-foot,.fl-card.fl-idle>.fl-sum{display:none}
.fl-card.fl-idle .fl-slots .fl-sub{font-size:10.5px}
.fl-idletag{font-size:11px;color:var(--muted-foreground)}
</style>
<style id="brick-css">
/* One brick for every task and every model: flat front face, lighter top, darker right side (oblique, ~7 px deep).
   Colour = state for tasks, model hue for models, health on the Models grid. Front face text: name + time only. */
.bk{--h:200;--s:55%;--l:32%;--d:7px;position:relative;display:inline-flex;align-items:center;gap:10px;box-sizing:border-box;vertical-align:middle;
  max-width:calc(100% - var(--d) - 2px);min-width:0;margin:var(--d) calc(var(--d) + 2px) 5px 0;padding:4px 9px;min-height:26px;border-radius:2px;
  font:700 12px/1.25 system-ui,-apple-system,"Segoe UI",sans-serif;letter-spacing:0;color:#fff;text-shadow:0 1px 0 rgba(0,0,0,.28);white-space:nowrap;
  background:linear-gradient(180deg,hsl(var(--h) var(--s) calc(var(--l) + 4%)),hsl(var(--h) var(--s) var(--l)));
  box-shadow:inset 0 0 0 1px hsl(var(--h) var(--s) calc(var(--l) - 6%)),0 7px 9px -5px rgba(0,0,0,.55);transition:background-color .3s,filter .3s}
.bk::before{content:"";position:absolute;left:0;right:0;bottom:100%;height:var(--d);background:hsl(var(--h) var(--s) calc(var(--l) + 15%));transform-origin:0 100%;transform:skewX(-45deg);border-radius:2px 2px 0 0;pointer-events:none}
.bk::after{content:"";position:absolute;top:0;bottom:0;left:100%;width:var(--d);background:hsl(var(--h) var(--s) calc(var(--l) - 11%));transform-origin:0 0;transform:skewY(-45deg);border-radius:0 2px 2px 0;pointer-events:none}
.bk-n{overflow:hidden;text-overflow:ellipsis;min-width:0}
.bk-t{margin-left:auto;flex:none;font-variant-numeric:tabular-nums;font-weight:700;opacity:.95}
.bk.sm{--d:5px;min-height:20px;padding:2px 7px;font-size:11px;gap:6px;margin:var(--d) calc(var(--d) + 2px) 3px 0}
.bk.xs{--d:4px;min-height:16px;padding:1px 6px;font-size:10px;gap:4px;margin:var(--d) calc(var(--d) + 2px) 2px 0}
/* task states */
.bk-wait{--h:101;--s:54%;--l:31%}.bk-route{--h:212;--s:62%;--l:42%}.bk-run{--h:174;--s:64%;--l:29%}
.bk-ok{--h:135;--s:66%;--l:39%}.bk-fail,.bk-shed{--h:0;--s:66%;--l:43%}.bk-gone{--h:220;--s:6%;--l:40%}
.bk-diag{background-image:repeating-linear-gradient(135deg,transparent 0 7px,rgba(255,255,255,.12) 7px 10px),linear-gradient(180deg,hsl(var(--h) var(--s) calc(var(--l) + 4%)),hsl(var(--h) var(--s) var(--l)))}
/* model health (Models grid): green healthy, amber below threshold, red failing, grey no data */
.bk-g{--h:135;--s:58%;--l:33%}.bk-a{--h:38;--s:82%;--l:36%}.bk-r{--h:0;--s:64%;--l:40%}.bk-x{--h:220;--s:6%;--l:40%}
.bk-lock{--h:38;--s:20%;--l:36%}
.bk.fb{min-width:118px;max-width:min(210px,calc(100% - var(--d) - 2px));cursor:pointer}
.bk.fb:focus-visible{outline:2px solid var(--primary);outline-offset:2px}
.model-badge.bk{border:0;border-radius:2px;background:linear-gradient(180deg,hsl(var(--h) var(--s) calc(var(--l) + 4%)),hsl(var(--h) var(--s) var(--l)));color:#fff;font-family:system-ui,-apple-system,"Segoe UI",sans-serif;font-weight:700;line-height:1.25;overflow:visible;overflow-wrap:normal}
.dark .model-badge.bk{background:linear-gradient(180deg,hsl(var(--h) var(--s) calc(var(--l) + 4%)),hsl(var(--h) var(--s) var(--l)));color:#fff;border:0}
.model-badge.bk.bk-m{--s:40%;--l:33%}
.bk-n.wrap{white-space:normal;overflow-wrap:anywhere}
/* the shelf every card's bricks sit on: inset tray with a floor line */
.fl-shelf{display:flex;flex-wrap:wrap;align-items:flex-end;gap:0 2px;min-height:44px;padding:6px 8px 5px;border-radius:9px;
  background:linear-gradient(180deg,color-mix(in srgb,var(--foreground) 5%,transparent),color-mix(in srgb,var(--foreground) 2%,transparent));
  box-shadow:inset 0 3px 7px rgba(0,0,0,.28),inset 0 -1px 0 color-mix(in srgb,var(--foreground) 6%,transparent);border-bottom:3px solid var(--line2);position:relative;min-width:0}
.fl-shelf.dim{opacity:.55;filter:saturate(.5)}
.fb-tasks{display:contents}
.node-bricks{display:flex;flex-wrap:wrap;align-items:flex-end;margin-bottom:2px}
.fl-card.fl-idle .fl-shelf{min-height:34px;padding:4px 7px 3px}
.bk-t{min-width:2.4em;text-align:right}
.bk.fb.fq-dragging{opacity:.85;z-index:50;cursor:grabbing}
@media(max-width:760px){.fq-hint{display:none}}
/* one fleet, two zones: every machine with fleet work on top (big cards), every other machine as a compact tile below */
#fleet-live .fl-grid.fl-work,#fleet-live .fl-grid.fl-idlegrid{grid-auto-flow:row;align-items:start;margin-top:18px}
#fleet-live .fl-grid.fl-work{grid-template-columns:repeat(auto-fill,minmax(min(100%,260px),1fr));gap:16px}
#fleet-live .fl-grid.fl-idlegrid{grid-template-columns:repeat(auto-fill,minmax(min(100%,172px),1fr));gap:10px}
#fleet-live .fl-grid>.fl-card{grid-column:auto!important;min-width:0}
/* A machine with work is a BIG card: two idle-tile columns wide (one full-width column on a narrow screen), roomier type, job details */
#fleet-live .fl-grid.fl-work>.fl-card.fl-big{grid-column:span 2!important;padding:16px 18px;gap:14px}
@media(max-width:720px){#fleet-live .fl-grid.fl-work>.fl-card.fl-big{grid-column:1/-1!important}}
.fl-card.fl-big header h4{font-size:1.05rem}
.fl-card.fl-big .fl-gfx{--k:.52}.fl-card.fl-big .fl-gpu{font-size:12px;gap:3px 12px}.fl-card.fl-big .fl-lp{font-size:12px;line-height:20px;padding:0 9px}
.fl-jobs{display:grid;gap:8px}
.fl-job{display:grid;grid-template-columns:minmax(0,1fr) auto auto auto;gap:6px 14px;align-items:center;padding:8px 10px;border-radius:8px;background:color-mix(in srgb,var(--blue) 8%,var(--card));border:1px solid color-mix(in srgb,var(--blue) 22%,var(--line))}
.fl-job.pad{border-style:dashed}
.fl-job .fl-jt,.fl-job .fl-js,.fl-job .fl-jst{font-size:.82rem;white-space:nowrap;font-variant-numeric:tabular-nums}
.fl-job .fl-jt b,.fl-job .fl-js b{font-size:.98rem}
.fl-job .fl-jst{color:var(--muted-foreground)}
.fl-jmodel{font:600 .95rem/1.3 "Geist Mono",ui-monospace,Menlo,monospace;overflow-wrap:anywhere}.fl-nojob{font-size:.82rem;color:var(--muted-foreground)}
.fl-stats>div{min-width:0}.fl-stats dt{font-size:.68rem;text-transform:uppercase;letter-spacing:.05em;color:var(--muted-foreground);margin:0}
.fl-stats dd{margin:2px 0 0;font-size:.92rem;font-weight:600;font-variant-numeric:tabular-nums;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.fl-stats dd.fl-lr{white-space:normal;font-size:.84rem;line-height:1.35}.fl-stats dd small{font-weight:400;color:var(--muted-foreground)}
@media(max-width:460px){.fl-job{grid-template-columns:minmax(0,1fr) auto}}
.pill.p-info::before{background:var(--blue)}.pill.dot{padding:0;border:0;background:none;width:14px;height:14px;justify-content:center;gap:0}.pill.dot::before{width:9px;height:9px}
.fl-stats{display:flex;flex-wrap:wrap;gap:6px 14px;align-items:center;margin:0}.fl-st{display:inline-flex;align-items:center;gap:5px;font-variant-numeric:tabular-nums;white-space:nowrap}.fl-st i[aria-hidden]{font-style:normal;color:var(--muted-foreground);font-size:.78rem}.fl-st b{font-size:.92rem}.fl-st small{color:var(--muted-foreground);max-width:12ch;overflow:hidden;text-overflow:ellipsis}
.fl-sd{display:inline-block;width:8px;height:8px;border-radius:50%;background:var(--muted-foreground)}.fl-sd-running{background:var(--success)}.fl-sd-starting,.fl-sd-cold-load{background:var(--warning)}.fl-sd-failed{background:var(--destructive)}
/* disabled (yielded to its user) tile: shaded, desaturated, name stays readable, reason in the tooltip */
.fl-card.fl-disabled{cursor:not-allowed;gap:6px;border-top-color:var(--line2);background:repeating-linear-gradient(135deg,color-mix(in srgb,var(--foreground) 5%,var(--card)) 0 7px,color-mix(in srgb,var(--foreground) 9%,var(--card)) 7px 14px);filter:grayscale(.9)}
.fl-card.fl-disabled header h4{color:var(--foreground)}.fl-card.fl-disabled .fl-gpus{opacity:.55}.pill.p-dim::before{background:var(--muted-foreground)}
.fl-done{margin-left:auto;margin-right:8px;font-size:.7rem;font-weight:600;color:var(--muted-foreground);background:var(--muted);border-radius:999px;padding:1px 8px;white-space:nowrap;align-self:center}.fl-done.dim{opacity:.6;font-weight:400}.fl-done .bad{color:var(--destructive,#e5484d)}
.fl-done.fire{color:#ff9a3c;background:rgba(255,120,30,.14)}.fl-done.fire-3{color:#ffb15a}
/* Fire: a glowing halo on a ::after layer (out of flow, no layout shift); only opacity animates */
.fl-card.fl-fire{border-color:rgba(255,140,40,.6)}
.fl-card.fl-fire::after{content:"";position:absolute;inset:-3px;border-radius:15px;pointer-events:none;border:1px solid rgba(255,150,50,.75);box-shadow:0 0 10px 1px rgba(255,120,30,.45),0 0 24px 4px rgba(255,70,0,.2);opacity:.8;animation:fl-flame 1.8s ease-in-out infinite alternate}
.fl-card.fl-fire-2::after{box-shadow:0 0 14px 2px rgba(255,130,30,.6),0 0 32px 8px rgba(255,70,0,.3);animation-duration:1.25s}
.fl-card.fl-fire-3::after{border-width:2px;border-color:rgba(255,190,70,.9);box-shadow:0 0 18px 3px rgba(255,150,40,.75),0 0 44px 12px rgba(255,60,0,.38);animation-duration:.8s}
@keyframes fl-flame{0%{opacity:.55}35%{opacity:1}60%{opacity:.7}100%{opacity:.95}}
@media (prefers-reduced-motion:reduce){.fl-card.fl-fire::after{animation:none;opacity:.9}}
#fleet-live .fl-grid:empty{display:none}
#fleet-live .fl-card h4{min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
#fleet-live .fl-card header .pill{flex:none;max-width:60%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
#fl-svg{display:none}#fleet-live .fl-stage{padding-left:0}
.fl-card.fl-idle .fl-slots,.fl-card.fl-idle .fl-foot{display:none}
/* idle tiles keep the GPU graphic and VRAM: smaller card, no GPU name or util, VRAM and temperature on one line */
.fl-card.fl-idle .fl-gpus{gap:5px}.fl-card.fl-idle .fl-gpu{gap:2px 7px;font-size:10.5px}
.fl-card.fl-idle .fl-gname,.fl-card.fl-idle .fl-ut,.fl-card.fl-idle .fl-vk{display:none}
.fl-card.fl-idle .fl-gfx{--k:.2}.fl-card.fl-idle .fl-gcol{grid-row:1/3;gap:3px}.fl-card.fl-idle .fl-lp{font-size:10px;line-height:14px;padding:0 5px}
.fl-card.fl-idle .fl-vtxt{grid-row:1;grid-column:2}.fl-card.fl-idle .fl-gpu>.fl-vram{grid-row:2}
.fl-card.fl-idle .fl-vtot{font-size:10.5px;padding-top:4px}
.fl-traysec{margin-top:20px;padding-top:10px;border-top:1px dashed var(--line2);min-width:0}
.fl-traysec h3{margin:0 0 2px;font-size:12px;letter-spacing:.06em;text-transform:uppercase;color:var(--muted-foreground)}
.fl-tray{display:flex;flex-wrap:wrap;gap:8px 6px;padding:8px 2px 4px;align-items:flex-start;min-height:44px;min-width:0}
.fb-ghost{position:fixed!important;margin:0!important;z-index:450;pointer-events:none;transform-origin:0 0;will-change:transform}
.fb-hide{visibility:hidden}
.fl-stale .fl-tray,.fl-stale .fl-idlegrid{opacity:.55}
#fl-stalenote{margin:10px 0 0;font-size:12px;color:var(--warning)}
/* Nodes: installed release per machine */
.nrel{display:grid;grid-template-columns:repeat(auto-fill,minmax(min(100%,250px),1fr));gap:12px;margin:14px 0 4px}.nrel:empty{display:none}
.rel-card{min-width:0;border:1px solid var(--border);border-left:3px solid var(--line2);border-radius:12px;background:var(--card);padding:12px 14px;display:grid;gap:5px;align-content:start}
.rel-card.rel-ok{border-left-color:var(--success)}.rel-card.rel-warn{border-left-color:var(--warning)}
.rel-card header{position:static;display:flex;justify-content:space-between;align-items:flex-start;gap:8px;border:0;background:none;backdrop-filter:none;padding:0;min-width:0}
.rel-card header>div{min-width:0}.rel-card h4{margin:0;font-size:14px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.rel-card small{display:block;font-size:11px;color:var(--muted-foreground);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.rel-card .pill{flex:none}
.rel-main{font-size:15px;font-variant-numeric:tabular-nums;overflow-wrap:anywhere}.rel-v{font-size:12px;color:var(--muted-foreground)}
.rel-c{font:600 12px ui-monospace,SFMono-Regular,Menlo,monospace;padding:1px 6px;border-radius:5px;background:var(--muted);color:var(--foreground)}
.rel-line{font-size:12px;color:var(--muted-foreground);overflow-wrap:anywhere}.rel-line .warn{color:var(--warning)}.rel-line .bad{color:var(--destructive)}
/* landing pad: a running task whose request brick is not on this shelf yet (dashed outline in the running colour) */
.bk.bk-pad{--h:174;--s:64%;--l:29%;background:color-mix(in srgb,hsl(var(--h) var(--s) 45%) 14%,transparent);color:hsl(var(--h) 60% 62%);text-shadow:none;
  box-shadow:none;outline:1.5px dashed hsl(var(--h) 55% 48%);outline-offset:-1.5px;min-width:0}
.bk.bk-pad::before,.bk.bk-pad::after{opacity:.28}
:root:not(.dark) .bk.bk-pad{color:hsl(var(--h) 70% 24%)}
.bk-dots{display:inline-block;width:14px;height:4px;border-radius:2px;background:radial-gradient(circle,currentColor 1.5px,transparent 1.8px) 0 0/5px 4px repeat-x;animation:fl-beat 1.2s ease-in-out infinite}
.bk.bk-pad .bk-t{min-width:0}
.fl-kpi.run strong{color:hsl(174 60% 42%)}
/* tiles: the state drops under the name when the two do not fit on one line (nothing is cut) */
#fleet-live .fl-card.fl-idle header{flex-wrap:wrap;gap:2px 8px}
#fleet-live .fl-card.fl-idle header .pill{max-width:100%}
#fleet-live .fl-card header .pill{max-width:72%}
@media(prefers-reduced-motion:reduce){.bk-dots{animation:none}}
@media(max-width:760px){.bk.fb{max-width:min(190px,calc(100% - var(--d) - 2px))}}
@media(prefers-reduced-motion:reduce){.bk{transition:none}}
</style>
<style id="achievements-css">
/* Achievements: twenty-five measured awards. Colours come from the theme tokens, so light and dark both read. */
.ach-head{display:flex;justify-content:space-between;align-items:flex-end;gap:12px;flex-wrap:wrap;margin-bottom:16px}
.ach-head p{margin:4px 0 0;color:var(--muted-foreground);font-size:13px}
.ach-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(min(100%,210px),1fr));gap:12px}
.ach-card{--c:var(--primary);position:relative;overflow:hidden;border:1px solid color-mix(in srgb,var(--c) 38%,var(--border));border-radius:14px;padding:14px;background:radial-gradient(120% 90% at 100% 0%,color-mix(in srgb,var(--c) 14%,transparent),transparent 60%),var(--card);display:grid;gap:8px;align-content:start;min-width:0;cursor:help}
.ach-card.zeus,.ach-card.k0{--c:var(--warning)}.ach-card.hammer,.ach-card.k1{--c:var(--coral)}.ach-card.aegis,.ach-card.k2{--c:var(--cyan)}.ach-card.falcon,.ach-card.k3{--c:var(--purple)}.ach-card.atlas,.ach-card.k4{--c:var(--success)}.ach-card.k5{--c:var(--blue)}
.ach-top{display:flex;align-items:center;gap:10px}
.ach-ico{flex:none;width:38px;height:38px;border-radius:11px;display:grid;place-items:center;color:var(--c);background:color-mix(in srgb,var(--c) 15%,transparent);border:1px solid color-mix(in srgb,var(--c) 40%,transparent)}
.ach-ico svg{width:21px;height:21px}
.ach-top>div{min-width:0}.ach-top h3{margin:0;font-size:16px;letter-spacing:-.01em}.ach-top small{display:block;color:var(--muted-foreground);font-size:11.5px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.ach-win{display:grid;gap:2px;padding-top:8px;border-top:1px dashed var(--border);min-width:0}
.ach-name{font-size:14px;font-weight:700;overflow-wrap:anywhere;min-width:0}
.ach-val{font-size:28px;font-weight:800;letter-spacing:-.03em;color:var(--c);font-variant-numeric:tabular-nums;white-space:nowrap;line-height:1.1}.ach-val small{font-size:12px;font-weight:600;color:var(--muted-foreground);margin-left:4px}
.ach-none{padding:8px 0 0;border-top:1px dashed var(--border);font-size:12.5px;color:var(--muted-foreground)}
.ach-card.ach-empty{padding:10px 14px;gap:4px;opacity:.72;background:var(--card)}.ach-card.ach-empty .ach-ico{width:30px;height:30px;color:var(--muted-foreground);background:transparent;border-color:var(--border)}.ach-card.ach-empty .ach-ico svg{width:17px;height:17px}.ach-card.ach-empty .ach-top h3{font-size:14px}.ach-card.ach-empty .ach-none{padding-top:4px}
.ach-bar{height:5px;border-radius:3px;background:var(--muted);overflow:hidden}.ach-bar i{display:block;height:100%;background:var(--c)}
.fl-bdgs{display:flex;flex-wrap:wrap;align-items:center;gap:3px;min-height:20px}
.fl-bdg{--tc:#b87333;display:inline-grid;place-items:center;min-width:20px;height:20px;padding:0 3px;border-radius:10px;font-size:11px;line-height:1;border:1.5px solid var(--tc);color:var(--tc);background:color-mix(in srgb,var(--tc) 16%,transparent);cursor:help}.fl-bdg svg{width:13px;height:13px}.fl-bdg:focus-visible{outline:2px solid var(--primary);outline-offset:1px}
.fl-bdg.t-silver{--tc:#7d8a99}.fl-bdg.t-gold{--tc:#c8920a}.fl-bdg.t-platinum{--tc:#2b9ab8}.fl-bdg.t-legendary{--tc:#9a4fe0}
.fb-prog{display:block;margin-top:4px}.fb-tile[tabindex]:focus-visible,.fb-ibadge:focus-visible{outline:2px solid var(--primary);outline-offset:2px}
.fl-bdg.more{font-size:10px;font-weight:700;color:var(--muted-foreground);border-color:var(--border);background:transparent}
.fl-card.fl-idle .fl-bdgs{min-height:0}
.ach-foot{margin-top:14px;font-size:12px;color:var(--muted-foreground)}
</style>
<style id="fleet-badges-css">
/* FLEET-BADGES: leaderboard, badge bricks, trophy shelves, reveal. Grids reflow (auto-fill/minmax), no fixed widths. */
.fb-root{display:grid;gap:22px;margin-top:28px;min-width:0}
.fb-root h3.fb-h{margin:0 0 10px;font-size:15px;letter-spacing:-.01em}
.fb-head{display:flex;justify-content:space-between;align-items:flex-end;gap:12px;flex-wrap:wrap}
.fb-head p{margin:4px 0 0;color:var(--muted-foreground);font-size:13px;max-width:70ch}
.fb-tools{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
.fb-boards{display:grid;grid-template-columns:repeat(auto-fill,minmax(min(100%,290px),1fr));gap:14px}
.fb-board,.fb-panel,.fb-shelf,.fb-tile{min-width:0;border:1px solid var(--border);border-radius:14px;background:var(--card);padding:14px}
.fb-board header{display:flex;justify-content:space-between;align-items:baseline;gap:8px;margin-bottom:8px;min-width:0}
.fb-board header b{font-size:14px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;min-width:0}
.fb-board header small{color:var(--muted-foreground);font-size:11.5px;white-space:nowrap}
.fb-rows{list-style:none;margin:0;padding:0;display:grid;gap:2px}
.fb-row{display:grid;grid-template-columns:1.6em 2.6em minmax(0,1fr) auto;align-items:center;gap:6px;padding:6px 4px;border-radius:8px;font-size:13px}
.fb-row:nth-child(1){background:color-mix(in srgb,var(--warning) 10%,transparent)}
.fb-rank{font-weight:800;font-variant-numeric:tabular-nums;color:var(--muted-foreground)}.fb-row:nth-child(1) .fb-rank{color:var(--warning)}
.fb-mv{font-size:11px;font-weight:700;font-variant-numeric:tabular-nums;white-space:nowrap}.fb-up{color:var(--success)}.fb-dn{color:var(--destructive)}.fb-eq{color:var(--muted-foreground)}.fb-new{color:var(--primary)}
.fb-nm{min-width:0;display:grid}.fb-nm span{overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-weight:600}
.fb-nm small{color:var(--muted-foreground);font-size:11px;overflow-wrap:anywhere}.fb-nm span{white-space:normal!important;overflow-wrap:anywhere}
.fb-val{font-weight:800;font-variant-numeric:tabular-nums;white-space:nowrap;text-align:right}
.fb-def{margin:8px 0 0;font-size:11px;color:var(--muted-foreground);line-height:1.4}
.fb-empty{padding:10px;border:1px dashed var(--border);border-radius:10px;font-size:12.5px;color:var(--muted-foreground)}
.fb-two{display:grid;grid-template-columns:repeat(auto-fill,minmax(min(100%,360px),1fr));gap:14px}
.fb-recent,.fb-goals{list-style:none;margin:0;padding:0;display:grid;gap:8px}
.fb-item{display:grid;grid-template-columns:auto minmax(0,1fr);gap:10px;align-items:center;min-width:0}
.fb-item>div{min-width:0}
.fb-item b,.fb-item .fb-sub{display:block;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.fb-sub{font-size:11.5px;color:var(--muted-foreground)}
.fb-bar{height:6px;border-radius:3px;background:var(--muted);overflow:hidden;margin-top:4px}.fb-bar i{display:block;height:100%;background:var(--primary)}
.fb-shelves{display:grid;grid-template-columns:repeat(auto-fill,minmax(min(100%,270px),1fr));gap:12px}
.fb-shelf header{display:flex;justify-content:space-between;gap:8px;align-items:baseline;min-width:0;margin-bottom:8px}
.fb-shelf header b{overflow:hidden;text-overflow:ellipsis;white-space:nowrap;min-width:0}
.fb-shelf header small{white-space:nowrap;color:var(--muted-foreground);font-size:11.5px}
.fb-bricks{display:flex;flex-wrap:wrap;gap:6px 4px;padding:6px 6px 8px;border-bottom:6px solid color-mix(in srgb,var(--foreground) 14%,transparent);border-radius:0 0 4px 4px}
.fb-filters{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:10px}
.fb-cat{display:grid;grid-template-columns:repeat(auto-fill,minmax(min(100%,210px),1fr));gap:10px}
.fb-tile{display:grid;grid-template-columns:auto minmax(0,1fr);gap:10px;align-items:start;padding:10px}
.fb-tile b{display:block;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.fb-tile p{margin:2px 0 0;font-size:11.5px;color:var(--muted-foreground);line-height:1.35;display:-webkit-box;-webkit-line-clamp:3;-webkit-box-orient:vertical;overflow:hidden}
.fb-tier{font-size:10px;font-weight:700;letter-spacing:.06em;text-transform:uppercase;color:hsl(var(--h) var(--sat) 45%)}
.fb-tile.fb-locked{opacity:.62}
.fb-more{justify-self:start}
/* brick: flat front face, lighter top, darker right side, colour by tier */
.fb-brick{--s:clamp(30px,7vw,40px);--d:calc(var(--s)*.22);position:relative;flex:none;display:inline-block;width:calc(var(--s) + var(--d));height:calc(var(--s) + var(--d));vertical-align:middle}
.fb-brick i{position:absolute;inset:0;font-style:normal}
.fb-brick .fb-bt{clip-path:polygon(0 var(--d),var(--d) 0,100% 0,var(--s) var(--d));background:hsl(var(--h) var(--sat) 68%)}
.fb-brick .fb-bs{clip-path:polygon(var(--s) var(--d),100% 0,100% var(--s),var(--s) 100%);background:hsl(var(--h) var(--sat) 32%)}
.fb-brick .fb-bf{inset:auto;left:0;top:var(--d);width:var(--s);height:var(--s);display:grid;place-items:center;font-size:calc(var(--s)*.52);line-height:1;border-radius:2px;background:linear-gradient(170deg,hsl(var(--h) var(--sat) 56%),hsl(var(--h) var(--sat) 46%));box-shadow:inset 0 0 0 1px hsl(var(--h) var(--sat) 38%)}
.fb-brick.lg{--s:clamp(84px,26vw,124px)}
.fb-brick.sm{--s:clamp(24px,6vw,30px)}
.fb-brick .fb-bf svg{width:60%;height:60%;color:hsl(var(--h) 60% 12%);filter:drop-shadow(0 1px 0 hsl(var(--h) var(--sat) 72% / .55))}
.fb-brick.t-legendary .fb-bf svg{color:#fff;filter:drop-shadow(0 1px 1px rgba(40,0,70,.6))}
.fb-brick.locked{filter:grayscale(1);opacity:.5}
.fb-brick.locked .fb-bf svg{color:var(--foreground);filter:none}
.t-bronze{--h:28;--sat:58%}.t-silver{--h:212;--sat:12%}.t-gold{--h:45;--sat:88%}.t-platinum{--h:186;--sat:48%}.t-legendary{--h:285;--sat:68%}
.fb-chip{display:inline-flex;align-items:center;gap:3px;font-size:11px;font-variant-numeric:tabular-nums;color:var(--muted-foreground);white-space:nowrap}
/* reveal */
.fb-reveal{position:fixed;inset:0;z-index:1000;display:grid;place-items:center;padding:16px;background:color-mix(in srgb,#000 55%,transparent);overflow:hidden}
.fb-reveal.hide{display:none}
.fb-rcard{position:relative;z-index:2;width:min(100%,420px);border-radius:18px;background:var(--card);border:1px solid var(--border);padding:22px 20px;display:grid;justify-items:center;gap:8px;text-align:center;box-shadow:0 20px 60px rgba(0,0,0,.4)}
.fb-rcard h2{margin:6px 0 0;font-size:22px;overflow-wrap:anywhere}.fb-rcard p{margin:0;color:var(--muted-foreground);font-size:13px;overflow-wrap:anywhere}
.fb-rcard .fb-eyebrow{font-size:11px;letter-spacing:.14em;text-transform:uppercase;color:var(--primary);font-weight:800}
.fb-stage{perspective:700px;padding:10px}
.fb-flip{animation:fb-flip 1.1s cubic-bezier(.2,.8,.2,1) both}
@keyframes fb-flip{0%{transform:rotateY(180deg) scale(.4);filter:grayscale(1)}60%{transform:rotateY(-15deg) scale(1.12);filter:none}100%{transform:none}}
.fb-confetti{position:absolute;inset:0;pointer-events:none;z-index:1}
.fb-confetti i{position:absolute;top:-12px;left:var(--x);width:8px;height:12px;border-radius:2px;background:hsl(var(--c) 85% 60%);animation:fb-fall var(--t) linear var(--dl) forwards}
@keyframes fb-fall{to{transform:translate(var(--dx),110vh) rotate(var(--r))}}
@media(prefers-reduced-motion:reduce){.fb-flip,.fb-confetti i{animation:none!important}.fb-confetti{display:none}}
/* unlock toast: bottom-right corner, never over the page content; one at a time */
.fb-toasts{position:fixed;right:max(16px,env(safe-area-inset-right));bottom:max(16px,env(safe-area-inset-bottom));z-index:900;display:grid;gap:10px;justify-items:end;pointer-events:none;width:min(340px,calc(100vw - 24px))}
.fb-toast{--h:28;--sat:58%;position:relative;pointer-events:auto;width:100%;box-sizing:border-box;display:grid;grid-template-columns:minmax(0,1fr) auto;align-items:start;border-radius:14px;border:1px solid color-mix(in srgb,hsl(var(--h) var(--sat) 55%) 45%,var(--border));background:var(--card);box-shadow:0 14px 40px rgba(0,0,0,.38),0 0 0 1px rgba(0,0,0,.04);overflow:hidden;animation:fb-toast-in .42s cubic-bezier(.2,.8,.2,1) both}
.fb-tmain{all:unset;box-sizing:border-box;cursor:pointer;display:grid;grid-template-columns:auto minmax(0,1fr);gap:12px;align-items:center;padding:12px 4px 14px 14px;min-width:0;color:var(--foreground)}
.fb-tmain:focus-visible,.fb-tx:focus-visible{outline:2px solid var(--primary);outline-offset:-2px;border-radius:12px}
.fb-tbrick{position:relative;display:grid;place-items:center;perspective:500px}
.fb-ttext{display:grid;gap:1px;min-width:0}.fb-ttext b{font-size:15px;line-height:1.25;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.fb-ttext .fb-eyebrow{font-size:10px;letter-spacing:.12em;text-transform:uppercase;color:var(--primary);font-weight:800}
.fb-ttext .fb-sub{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.fb-tx{all:unset;box-sizing:border-box;cursor:pointer;width:32px;height:32px;margin:4px 4px 0 0;display:grid;place-items:center;border-radius:8px;font-size:18px;line-height:1;color:var(--muted-foreground)}.fb-tx:hover{color:var(--foreground);background:var(--muted)}
.fb-tbar{position:absolute;left:0;bottom:0;height:3px;width:100%;transform-origin:0 50%;background:hsl(var(--h) var(--sat) 55%);animation:fb-toast-bar var(--left,6000ms) linear forwards}
.fb-toast.paused .fb-tbar{animation-play-state:paused}
.fb-burst{position:absolute;left:50%;top:50%;width:0;height:0;pointer-events:none}
.fb-burst i{position:absolute;left:-3px;top:-4px;width:6px;height:9px;border-radius:2px;background:hsl(var(--c) 85% 60%);opacity:0;animation:fb-burst .9s cubic-bezier(.15,.7,.3,1) var(--dl) forwards}
@keyframes fb-toast-in{from{transform:translateX(28px) scale(.96);opacity:0}to{transform:none;opacity:1}}
@keyframes fb-toast-bar{to{transform:scaleX(0)}}
@keyframes fb-burst{0%{transform:none;opacity:1}70%{opacity:1}100%{transform:translate(var(--dx),var(--dy)) rotate(var(--r));opacity:0}}
.fb-click{cursor:pointer;border-radius:10px;padding:4px;margin:-4px}.fb-click:hover{background:var(--muted)}.fb-click:focus-visible{outline:2px solid var(--primary)}
@media(max-width:520px){.fb-toasts{right:12px;left:12px;width:auto}}
@media(prefers-reduced-motion:reduce){.fb-toast,.fb-tbar,.fb-burst i{animation:none!important}.fb-burst{display:none}}
</style>
</head>
<body>
<header><div class="hdr">
  <div class="brand">
    <div class="logo"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="4" width="18" height="6" rx="2"/><rect x="3" y="14" width="18" height="6" rx="2"/><path d="M7 7h.01M7 17h.01"/></svg></div>
    <div><h1>Ollama Fleet</h1><div class="sub" id="subline">load balancer · fair priority queue</div></div>
    <span id="fleetpill" class="pill p-dim"><span id="fleetpilltxt">…</span></span>
  </div>
  <div class="hdr-right">
    <button id="theme-toggle" class="btn" aria-label="Toggle theme" title="Toggle theme"><svg viewBox="0 0 24 24" width="20" height="20" aria-hidden="true"><g class="theme-sun" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="4"/><path d="M12 1v3m0 16v3M1 12h3m16 0h3M4 4l2 2m12 12 2 2M4 20l2-2M18 6l2-2"/></g><path class="theme-moon" fill="currentColor" d="M20 16A9 9 0 0 1 8 4a9 9 0 1 0 12 12"/></svg></button>
    <button id="ev-drawer-toggle" class="ds-icon-button" aria-label="Open events drawer" aria-controls="ev-drawer" aria-expanded="false" title="Events">♧<span id="ev-unread"></span></button>
    <nav class="tabs" role="tablist">
      <button class="tab active" data-tab="overview">Overview</button>
      <button class="tab" data-tab="live">Live</button>
      <button class="tab" data-tab="nodes">Nodes</button>
      <button class="tab" data-tab="models">Models</button>
      <button class="tab" data-tab="tests">Tests</button>
      <button class="tab" data-tab="events">Events</button>
      <button class="tab" data-tab="achievements">Achievements</button>
      <button class="tab" data-tab="settings">Settings</button>
    </nav>
    <span class="live" id="live"><i></i><span id="livetxt">connecting…</span></span>
  </div>
</div></header>
<div id="ev-backdrop" hidden></div><aside id="ev-drawer" inert aria-hidden="true" aria-label="Recent events" role="dialog" aria-modal="false"><div class="ev-drawer-head"><h2>Events</h2><a id="ev-full" class="ds-icon-button" href="#events" aria-label="Open full Events page" title="Open full page">↗</a><button id="ev-close" class="ds-icon-button" aria-label="Close events drawer">×</button></div><div class="ev-filterbar" id="ev-drawer-filters"><button class="ds-chip" data-ev-filter="all" aria-pressed="true">All</button><button class="ds-chip" data-ev-filter="errors" aria-pressed="false">Errors</button><button class="ds-chip" data-ev-filter="routing" aria-pressed="false">Routing</button><button class="ds-chip" data-ev-filter="tests" aria-pressed="false">Tests</button></div><div id="ev-drawer-list" class="ev-drawer-body"></div></aside>

<dialog id="t-modal" aria-labelledby="t-modal-title"><h2 id="t-modal-title">Test progress</h2><div id="t-modal-progress"></div><p id="t-modal-count" aria-live="polite"></p><div id="t-lanes"></div><div class="toolbar"><button class="btn" id="t-modal-stop">Stop</button><button class="btn" id="t-modal-min">Minimize</button></div></dialog><button id="t-pill" class="hide" aria-label="Restore test progress"></button>
<main class="wrap">
<!-- ================= OVERVIEW ================= -->
<section id="tab-overview">
  <div class="fleet-heading"><div><div class="eyebrow">Fleet command center</div><h2>Every device. One fleet.</h2><p>Availability, model activity and performance across your connected machines.</p></div><span class="heading-tag">Measured activity · local time</span></div>


  <div class="toolbar range-toolbar"><label>Traffic range <select id="o-range" class="in"><option value="1">Last hour</option><option value="6">Last 6 hours</option><option value="24" selected>Last 24 hours</option></select></label><span class="muted">Recorded fleet activity · 30-minute buckets</span></div>
  <div class="kpis" id="kpis"></div>

  <div class="card toks-card" id="toks-card">
    <div class="toks-head">
      <div><h2>Fleet tok/s</h2><p class="muted">Measured generation speed · devices online now</p></div>
      <div class="toks-pills" id="toks-pills" role="group" aria-label="Fleet tok/s time range">
        <button type="button" class="toks-pill" data-toks-hours="1">1h</button>
        <button type="button" class="toks-pill" data-toks-hours="6">6h</button>
        <button type="button" class="toks-pill active" data-toks-hours="24">24h</button>
        <button type="button" class="toks-pill" data-toks-hours="168">7d</button>
      </div>
    </div>
    <div class="toks-kpis">
      <div class="toks-kpi"><div class="toks-kpi-label">Running devices avg tok/s</div><div class="toks-kpi-value" id="toks-running">not collected</div><div class="toks-kpi-sub" id="toks-running-sub">0 of 0 running devices with samples</div></div>
      <div class="toks-kpi"><div class="toks-kpi-label">Overall avg tok/s</div><div class="toks-kpi-value" id="toks-overall">not collected</div><div class="toks-kpi-sub" id="toks-overall-sub">0 samples</div></div>
    </div>
    <div class="toks-chart-wrap">
      <div class="toks-chart" id="toks-chart" role="img" aria-label="Fleet tok/s over time"></div>
      <div class="toks-tip hide" id="toks-tip" role="status"></div>
    </div>
    <div class="toks-legend"><span><i class="toks-swatch toks-running-line"></i>Running devices avg tok/s</span><span><i class="toks-swatch toks-overall-line"></i>Overall avg tok/s</span></div>
    <div class="toks-devices" id="toks-devices"></div>
    <div class="muted toks-note" id="toks-note"></div>
  </div>


  <div class="card workers-summary"><h2>Workers · VRAM summary</h2><div id="fleetvram2" class="fv"></div></div>
  <div class="section-title">Traffic</div>
  <div class="g2">
    <div class="card"><h2>Request outcomes <span class="r legend"><span><i style="background:var(--blue)"></i>Successful</span><span><i style="background:var(--pink)"></i>Errors</span><span><i style="background:var(--purple)"></i>Shed</span></span></h2>
      <canvas id="c-traffic" hidden></canvas><div id="traffic-plot"></div></div>
    <div class="card"><h2>Admission queue <span class="r" id="qpill"></span></h2>
      <div class="qstats" id="qstats"></div>
      <canvas id="c-minute" hidden></canvas><div id="minute-plot"></div>
    </div>
  </div>
  <div class="section-title gpu-section">GPU telemetry</div><div class="toolbar gpu-toolbar"><label>GPU series <select id="o-gpu" class="in"><option value="">No recorded GPUs</option></select></label><label>GPU window <select id="o-gpu-range" class="in"><option value="2">Last 2 minutes</option><option value="10" selected>Last 10 minutes</option></select></label><span class="muted">Short-retention samples · gaps are not interpolated</span></div>
  <button class="view-toggle btn hide" data-view-target="charts" aria-label="Toggle grid/list view" title="Toggle grid/list view" aria-pressed="false"><svg viewBox="0 0 24 24" width="20" height="20" aria-hidden="true"><path class="view-grid" fill="none" stroke="currentColor" stroke-width="2" d="M3 3h6v6H3zM15 3h6v6h-6zM3 15h6v6H3zM15 15h6v6h-6z"/><path class="view-list" fill="none" stroke="currentColor" stroke-width="2" d="M3 5h18M3 12h18M3 19h18"/></svg></button>
  <div id="overview-charts" class="detail-grid"></div>
  <div class="section-title">Workers <span class="r muted" id="hostsnote"></span><button class="view-toggle btn" data-view-target="overview" aria-label="Toggle grid/list view" title="Toggle grid/list view" aria-pressed="false"><svg viewBox="0 0 24 24" width="20" height="20" aria-hidden="true"><path class="view-grid" fill="none" stroke="currentColor" stroke-width="2" d="M3 3h6v6H3zM15 3h6v6h-6zM3 15h6v6H3zM15 15h6v6h-6z"/><path class="view-list" fill="none" stroke="currentColor" stroke-width="2" d="M3 5h18M3 12h18M3 19h18"/></svg></button></div>
  <div class="card" id="hlistwrap">
    <div class="tbl-wrap"><table id="ht" class="lt"><thead><tr>
      <th>Worker</th><th>State</th><th>VRAM</th><th class="hide-sm">VRAM · 10 m</th><th class="r">Usage / success</th><th class="hide-sm">Util · 10 m</th>
      <th class="r hide-sm">Temp</th><th class="r hide-sm">Slots</th><th class="r hide-sm">TTFT p50</th><th>Models</th><th class="r hide-sm">15 m req</th>
    </tr></thead><tbody></tbody></table></div></div>
  <div class="state-legend">G Gizmo · I installer · H heartbeat · ▶ inference · U user · gray unknown</div><div class="hosts" id="hosts"></div>

  <div class="g2 gbottom" id="gbottom" style="margin-top:.9rem">
    <div class="card" id="gpucard"><h2>GPU workers · last 10 min <span class="r muted">VRAM used vs total · util line below</span></h2>
      <div id="fleetvram" class="fv"></div>
      <div id="gpanels" class="gpanels"></div></div>
  </div>
</section>

<!-- ================= NODES ================= -->
<section id="tab-live" class="hide">

  <section id="fleet-live" class="card" aria-label="Live fleet view">
    <div class="fl-head"><div><h2 title="Every request as the front logs it; values that are not reported are left out">Live fleet</h2></div><div class="fl-head-r"><span id="fl-status" class="fl-pill d" role="status">Connecting…</span><button id="fl-pause" class="btn" aria-pressed="false">Ⅱ Pause</button></div></div>
    <div class="fl-legend" aria-label="Request status legend"><span class="fl-legend-label">Legend</span><span class="lg-wait"><i aria-hidden="true"></i>waiting</span><span class="lg-route"><i aria-hidden="true"></i>routing</span><span class="lg-run"><i aria-hidden="true"></i>running</span><span class="lg-ok"><i aria-hidden="true"></i>done</span><span class="lg-fail"><i aria-hidden="true"></i>failed · refused</span><span class="lg-model"><i aria-hidden="true"></i>loaded model</span></div>
    <p id="fl-stalenote" hidden role="status"></p>
    <p id="fl-sample" class="fl-sample hide" role="note">SAMPLE DATA · synthetic requests for a screenshot, not the live fleet</p>
    <div id="fl-kpis" class="fl-kpis"></div>
    <div id="fl-stage" class="fl-stage">
      <svg id="fl-svg" class="fl-svg" aria-hidden="true" focusable="false"><g id="fl-static"></g><g id="fl-pulses"></g></svg>
      <section id="fl-queue" class="fl-queue" aria-label="Request queue"><div class="fl-lane-head"><h3 title="Drag a brick, or Alt+←/→, to reorder on this screen only · click a brick for details">Queue<span id="fl-qcount">waiting for feed</span></h3><span id="fl-qnote" class="fl-note"></span></div><div id="fl-qlane" class="fl-qlane" role="list"></div><p id="fl-qempty" class="fl-empty">Waiting for feed</p></section>
      <div id="fl-grid" class="fl-grid fl-work" aria-label="Working: every machine with a fleet task, busiest first"></div><div id="fl-idle" class="fl-grid fl-idlegrid" aria-label="Every other machine: ready, in use by its user, offline"></div>
      <section id="fl-unrep" class="fl-unrep hide" aria-label="Device not reported"></section>
      <section id="fl-traysec" class="fl-traysec" aria-label="Completed requests"><h3>Completed</h3><div id="fl-tray" class="fl-tray" role="list"></div></section>
    </div>
    <section class="fl-ticker" aria-label="Routing decisions"><h3>Routing decisions <button id="fl-tmore" class="btn fl-tmore" type="button" hidden aria-controls="fl-ticker"></button></h3><ol id="fl-ticker"></ol><p id="fl-tempty" class="fl-empty">Waiting for feed</p></section>
  </section>
  <details class="fl-classic"><summary>Classic routing list · per-request details</summary>
  <section id="live-routing" class="card" aria-label="Live routing">
    <div class="rt-heading"><div><h2>Live routing</h2><p>From admission to completion · real fleet activity</p></div><button id="rt-pause" class="btn" aria-pressed="false">Ⅱ Pause</button></div>
    <div class="rt-counts"><div><span>Queued</span><strong id="rt-queued">0</strong></div><div><span>Active / GPU slots</span><strong id="rt-active">0 / not collected</strong></div><div><span>Succeeded / failed · retained events</span><strong id="rt-completed">—</strong></div><div><span>Requests / s · last 30s</span><strong id="rt-rate">0.00</strong></div><div><span>Average wait</span><strong id="rt-wait">—</strong></div></div>
    <div class="lb-board" id="lb-board" data-stale="true"><section class="lb-section"><h3>Queue <span id="rt-queue-title">Waiting for feed</span></h3><div id="lb-queue" class="lb-requests" aria-label="Queued requests"></div><p id="lb-queue-empty" class="lb-empty">Waiting for request inventory</p></section><section class="lb-section"><h3>GPU workers <small>Routed targets · execution identity is not independently confirmed</small></h3><div id="lb-workers" class="lb-workers"></div></section><section class="lb-section" id="lb-unreported" hidden><h3>Device not reported <small>The event named no device · not shown as a GPU card</small></h3><div id="lb-unreported-jobs" class="lb-requests"></div></section><section class="lb-section"><h3>Recent outcomes <small>Up to 100 recorded results · last 5 minutes</small></h3><div id="lb-recent" class="lb-requests" aria-label="Recent request outcomes"></div><p id="lb-recent-empty" class="lb-empty">No terminal outcomes reported</p></section></div>
    <p id="rt-idle" role="status">Waiting for live feed</p>
  </section>
  </details>

</section>
<section id="tab-nodes" class="hide">
  <div class="kpis" id="nkpis"></div>
  <section id="nrel" class="nrel" aria-label="Installed releases"></section>
  <div class="toolbar" style="margin-top:.9rem">
    <select class="in" id="nsite"><option value="">All sites</option></select>
    <select class="in" id="nstate"><option value="">All states</option><option value="available">Ready</option><option value="busy">Serving</option><option value="user">In use by its user</option><option value="circuit">Not answering</option><option value="offline">Offline</option><option value="pending">Pending</option></select>
    <input class="in" id="nq" placeholder="Search name, IP, GPU, model…" style="flex:1;max-width:320px">
    <span class="muted" style="font-size:.74rem" id="nnote"></span>
    <button class="view-toggle btn" data-view-target="nodes" aria-label="Toggle grid/list view" title="Toggle grid/list view" aria-pressed="false"><svg viewBox="0 0 24 24" width="20" height="20" aria-hidden="true"><path class="view-grid" fill="none" stroke="currentColor" stroke-width="2" d="M3 3h6v6H3zM15 3h6v6h-6zM3 15h6v6H3zM15 15h6v6h-6z"/><path class="view-list" fill="none" stroke="currentColor" stroke-width="2" d="M3 5h18M3 12h18M3 19h18"/></svg></button>
  </div>
  <div class="card" id="ntwrap"><div class="tbl-wrap"><table id="nt" class="lt"><thead><tr>
    <th class="sortable" data-k="name">Name</th><th class="sortable" data-k="state">Status · activity</th><th class="hide-sm">GPU</th>
    <th class="sortable" data-k="vram">VRAM</th><th class="sortable r" data-k="util">Usage / success ↓</th><th class="sortable hide-sm" data-k="models">Models</th>
    <th class="sortable r" data-k="seen">Last seen</th><th class="hide-sm">Address</th>
  </tr></thead><tbody></tbody></table></div></div>
  <div class="state-legend">G Gizmo · I installer · H heartbeat · ▶ inference · U user · gray unknown</div><div class="servers" id="servers"></div>
</section>

<!-- ================= MODELS ================= -->
<section id="tab-models" class="hide">
  <div class="kpis" id="m-kpis"></div>
  <div class="toolbar">
    <input class="in" id="msearch" placeholder="Search model, worker, failure…" style="flex:1;min-width:160px;max-width:300px">
    <select class="in" id="fm" aria-label="Filter model"><option value="">All models</option></select><span id="model-filter-badge"></span>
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
  <details class="card" style="margin-top:.9rem" id="placement">
    <summary>Model placement: install / remove per host and cafe group</summary>
    <div class="toolbar" style="margin-top:.6rem">
      <input class="in" id="psearch" placeholder="Search model…" style="flex:1;min-width:160px;max-width:300px">
      <label class="chipbtn"><input type="checkbox" id="pinst" style="margin:0"> installed somewhere</label>
      <label class="chipbtn"><input type="checkbox" id="punsloth" style="margin:0"> Unsloth only</label>
      <button class="chipbtn" id="prefresh">Refresh</button>
      <button class="chipbtn" id="pcheckupd" title="Ask the registries for the newest digest of every model on a home machine (on demand only)">Check for updates</button>
      <span class="muted tnum" style="font-size:.74rem" id="pnote">Open to load.</span>
    </div>
    <div class="muted" style="font-size:.74rem;margin:.3rem 0" id="pmanage"></div>
    <div class="tbl-wrap"><table id="pt"><thead></thead><tbody></tbody></table></div>
    <div id="pjobs" style="margin-top:.6rem;font-size:.74rem"></div>
  </details>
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
  <div class="kpis" id="t-kpis"></div>
  <div class="toolbar">
    <label>Prompt <select id="t-preset" class="in"><option value="ping">Quick ping</option></select></label>
    <label>Site <select id="t-controller-filter" class="in"><option value="*">All devices</option></select></label>
    <button id="t-run-all" class="btn">Test all</button><button id="t-stop" class="btn" disabled>Stop</button>
    <span id="t-progress" role="status" aria-live="polite">0 of 0</span><span id="t-single-status" class="muted" role="status" aria-live="polite"></span>
  </div>
  <textarea id="t-prompt" class="hide" rows="3" aria-label="Custom prompt" placeholder="Custom prompt"></textarea>
  <div class="tbl-wrap"><table id="t-table"><thead><tr><th>PC / device</th><th>GPU</th><th>Model</th><th>Result</th><th>Latency</th><th>Generation speed</th><th class="row-actions" aria-label="Actions"></th></tr></thead><tbody></tbody></table></div>
</section>
<section id="device-detail" class="hide card" style="padding:1rem"></section>
<!-- ================= ACHIEVEMENTS ================= -->
<section id="tab-achievements" class="hide">
  <div class="ach-head"><div><div class="eyebrow">Hall of fame</div><h2>Achievements</h2></div>
    <label>Window <select id="ach-window" class="in"><option value="24h">Last 24 hours</option><option value="7d" selected>Last 7 days</option><option value="30d">Last 30 days</option></select></label></div>
  <div id="ach-grid" class="ach-grid" aria-live="polite"></div>
  <p id="ach-foot" class="ach-foot"></p>
  <!-- FLEET-BADGES-BEGIN: leaderboard, badges, trophy shelves (GET /gpu/leaderboard, /gpu/badges, /gpu/badges/recent, /gpu/badges/progress) -->
  <div id="fb-root" class="fb-root">
    <div class="fb-head"><div><div class="eyebrow">Leaderboard</div><h2>Rankings &amp; badges</h2></div>
      <div class="fb-tools"><label>Window <select id="fb-window" class="in"><option value="24h">Last 24 hours</option><option value="7d" selected>Last 7 days</option><option value="30d">Last 30 days</option><option value="all">All time</option></select></label>
        <button id="fb-replay" class="btn" type="button">Replay latest badge</button></div></div>
    <div id="fb-boards" class="fb-boards" aria-live="polite"></div>
    <div class="fb-two">
      <section class="fb-panel"><h3 class="fb-h">Recently earned</h3><ol id="fb-recent" class="fb-recent"></ol></section>
      <section class="fb-panel"><h3 class="fb-h">Next goals</h3><ol id="fb-goals" class="fb-goals"></ol></section>
    </div>
    <section><h3 class="fb-h">Trophy shelves</h3><div id="fb-shelves" class="fb-shelves"></div><button id="fb-shelves-more" class="btn fb-more hide" type="button"></button></section>
    <section><h3 class="fb-h" id="fb-cat-title">All badges</h3>
      <div class="fb-filters"><select id="fb-fcat" class="in" aria-label="Category"><option value="">All categories</option></select><select id="fb-ftier" class="in" aria-label="Tier"><option value="">All tiers</option></select><select id="fb-fstate" class="in" aria-label="State"><option value="">Earned and locked</option><option value="earned">Earned</option><option value="locked">Locked</option></select></div>
      <div id="fb-cat" class="fb-cat"></div></section>
    <p id="fb-foot" class="ach-foot"></p>
  </div>
  <!-- FLEET-BADGES-END -->
</section>
<!-- ================= SETTINGS ================= -->
<section id="tab-settings" class="hide">
  <style>
    .sw-steps{display:grid;grid-template-columns:repeat(6,1fr);gap:6px;margin:18px 0}.sw-step{min-height:58px;border:1px solid var(--line);border-radius:8px;background:var(--card);color:var(--mut);cursor:pointer}.sw-step.active{border-color:var(--primary);color:var(--primary);background:color-mix(in srgb,var(--primary) 8%,var(--card))}.sw-step b{display:block;font-size:11px}.sw-step span{font-size:12px}.sw-field{display:grid;gap:6px;margin:14px 0}.sw-field>label{font-size:13px;font-weight:600}.sw-help{font-size:12px;color:var(--mut);line-height:1.5}.sw-nav{display:flex;justify-content:space-between;gap:10px;border-top:1px solid var(--line);padding-top:16px;margin-top:20px}.sw-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:12px}.sw-gpu{border:1px solid var(--line);border-radius:9px;padding:14px}.sw-vram{height:7px;background:var(--track);border-radius:9px;overflow:hidden;margin:8px 0}.sw-vram i{display:block;height:100%;background:var(--cyan)}.sw-checks{display:grid;gap:8px}.sw-checks label{display:flex;gap:8px;align-items:flex-start}.sw-warning{border:1px solid var(--destructive);color:var(--destructive);padding:10px;border-radius:8px;font-size:12px}.sw-modal{width:min(720px,92vw);max-height:80vh;background:var(--card);color:var(--fg);border:1px solid var(--line);border-radius:10px}.sw-dir{display:flex;width:100%;align-items:center;justify-content:space-between;padding:10px;border:0;border-bottom:1px solid var(--line);background:none;color:var(--fg);text-align:left;cursor:pointer}.sw-dir:hover{background:var(--muted)}.chipbtn.active{border-color:var(--primary);color:var(--primary);background:color-mix(in srgb,var(--primary) 10%,transparent)}.sw-switch{appearance:none;width:34px;height:20px;border-radius:999px;background:var(--line);position:relative;cursor:pointer;vertical-align:middle;flex:0 0 auto;border:1px solid var(--line)}.sw-switch::after{content:"";position:absolute;top:2px;left:2px;width:14px;height:14px;border-radius:50%;background:var(--card);transition:transform .15s ease}.sw-switch:checked{background:color-mix(in srgb,var(--primary) 65%,#22c55e)}.sw-switch:checked::after{transform:translateX(14px)}.sw-switch:disabled{opacity:.5;cursor:not-allowed}.sw-ind{height:8px;border-radius:999px;background:linear-gradient(90deg,transparent,color-mix(in srgb,var(--primary) 35%,transparent),transparent);background-size:200% 100%;animation:swInd 1.2s linear infinite;border:1px solid var(--line)}@keyframes swInd{0%{background-position:200% 0}100%{background-position:-200% 0}}.sw-joblog{max-height:180px;overflow:auto;background:var(--muted);border:1px solid var(--line);border-radius:8px;padding:8px;font-size:11px;white-space:pre-wrap;margin-top:8px}
    .sw-workflow{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:8px;margin:14px 0 18px}.sw-workflow>button,.sw-workflow>div{border:1px solid var(--line);border-radius:9px;padding:10px 12px;background:var(--card2);min-width:0;text-align:left;color:var(--fg);font:inherit;cursor:pointer}.sw-workflow>button:hover{border-color:var(--primary);background:color-mix(in srgb,var(--primary) 7%,var(--card2))}.sw-workflow b{display:inline-grid;place-items:center;width:22px;height:22px;border-radius:50%;background:color-mix(in srgb,var(--primary) 18%,var(--card));color:var(--primary);font-size:12px;margin-right:6px}.sw-workflow strong{font-size:12px}.sw-workflow span{display:block;color:var(--mut);font-size:11px;line-height:1.45;margin-top:5px}.sw-policy{border:1px solid var(--line);border-radius:9px;padding:12px;background:var(--card2)}.sw-policy code{display:block;white-space:normal;word-break:break-word;margin-top:7px}.cred-result{font-size:11px;line-height:1.4;max-width:100%;overflow-wrap:anywhere}.cred-result[data-state=ok]{color:var(--success)}.cred-result[data-state=error]{color:var(--destructive)}@media(max-width:900px){.sw-workflow{grid-template-columns:repeat(2,minmax(0,1fr))}}@media(max-width:560px){.sw-workflow{grid-template-columns:1fr}}.sw-overview{display:flex;gap:8px;flex-wrap:wrap;margin:14px 0 18px}.sw-overview .pill{font-size:12px}.sw-section{border:1px solid var(--line);border-radius:12px;padding:18px;margin:16px 0;background:var(--card)}.sw-section-head{display:flex;justify-content:space-between;gap:14px;align-items:flex-start;flex-wrap:wrap}.sw-section-head h3{margin:0 0 4px}.sw-section-head p{margin:0;max-width:760px;color:var(--mut);font-size:12px;line-height:1.5}.sw-host-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(280px,1fr));gap:12px;margin-top:14px}.sw-host-card{border:1px solid var(--line);border-radius:10px;padding:14px;background:color-mix(in srgb,var(--card) 92%,var(--muted))}.sw-host-card header{display:flex;justify-content:space-between;gap:8px;align-items:center;margin-bottom:10px}.sw-inline{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px}.sw-inline label,.sw-root-row label{display:grid;gap:5px;font-size:12px;color:var(--mut)}.sw-root-list{display:grid;gap:10px;margin-top:12px}.sw-root-row{display:grid;grid-template-columns:minmax(120px,180px) minmax(220px,1fr) auto;gap:10px;align-items:end}.sw-model-list{display:grid;gap:4px;max-height:430px;overflow:auto;margin-top:10px;padding-right:4px}.sw-model-row{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:10px;align-items:center;padding:8px 0;border-bottom:1px solid var(--line)}.sw-model-row label{display:flex;gap:9px;align-items:flex-start;min-width:0}.sw-model-row code{white-space:normal;word-break:break-all}.sw-model-pills{display:flex;gap:5px;flex-wrap:wrap}.sw-gpu>summary{cursor:pointer;display:flex;gap:10px;align-items:center;justify-content:space-between;list-style:none}.sw-gpu>summary::-webkit-details-marker{display:none}.sw-advanced{margin:16px 0;border:1px solid var(--line);border-radius:12px;padding:14px}.sw-advanced>summary{cursor:pointer;font-weight:700}.sw-empty{padding:12px;border:1px dashed var(--line);border-radius:8px;color:var(--mut);font-size:12px}
    @media(max-width:800px){.sw-inline,.sw-root-row{grid-template-columns:1fr}.sw-section{padding:14px}.sw-model-row{grid-template-columns:1fr}}
  </style>
  <h2>Fleet setup</h2><p class="muted">One page for host access, model storage, model availability and NAS automation. Changes are LAN-only, CSRF-protected, atomic and audited.</p>
  <div class="sw-overview" id="swsteps" aria-label="Fleet setup summary"></div>
  <div class="card" id="setlist"></div>
  <div class="toolbar" style="margin-top:12px"><button class="chipbtn" id="setrefresh">Refresh</button><span class="muted" style="font-size:.74rem" id="setnote">Open to load.</span></div>
  <dialog id="swbrowse" class="sw-modal"><form method="dialog"><div class="toolbar" style="justify-content:space-between"><strong>Choose local models directory</strong><button class="chipbtn">Close</button></div></form><div id="swpath" class="muted"></div><div id="swdirs"></div></dialog>
</section>
<!-- ================= EVENTS ================= -->
<section id="tab-events" class="hide">
  <h2>Events</h2><p class="muted">Recorded fleet activity</p>
  <div class="toolbar" id="evcats"></div>
  <div class="toolbar">
    <select class="in" id="evhours"><option value="0">All time</option><option value="1">Last hour</option><option value="24" selected>Past 24 hours</option><option value="168">Past 7 days</option><option value="720">Past 30 days</option><option value="custom">Custom</option></select><input id="evsince" type="datetime-local" class="in hide" aria-label="From"><input id="evuntil" type="datetime-local" class="in hide" aria-label="Until">
    <select class="in" id="evseverity" aria-label="Severity"><option value="">All severities</option><option value="error">Error</option><option value="warning">Warning</option><option value="info">Info</option></select>
    <select class="in" id="evtype" aria-label="Event type"><option value="">All types</option><option value="ops">Ops</option><option value="routing">Routing</option><option value="test">Test</option><option value="error">Error</option><option value="fallback">Fallback</option></select>
    <label>Device <select class="in" id="evdevice"><option value="">All devices</option></select></label>
    <label>GPU <select class="in" id="evgpu"><option value="">All GPUs</option></select></label>
    <label>Model <select class="in" id="evmodel"><option value="">All models</option></select></label>
    <input class="in" id="evq" placeholder="Search model, host, reason…" style="flex:1;max-width:340px">
    <button id="ev-clear" class="ds-btn-secondary">Clear all</button><button id="ev-export" class="ds-btn-secondary">Export CSV</button>
    <span class="muted" style="font-size:.74rem" id="evnote"></span>
  </div>
  <button id="ev-new" class="ds-chip hide" aria-live="polite"></button>
  <div class="card"><div class="tbl-wrap"><table id="et"><thead><tr>
    <th>Time</th><th>Type</th><th>Severity</th><th>Device</th><th>GPU</th><th>Model</th><th>Message</th><th>Latency / status</th><th class="row-actions">Actions</th>
  </tr></thead><tbody></tbody></table></div></div>
  <div class="toolbar"><button id="ev-prev" class="ds-btn-secondary">Previous</button><span id="ev-page" class="muted"></span><button id="ev-next" class="ds-btn-secondary">Next</button></div>
</section>
<div class="foot">read-only view · overview refreshes every 5 s (paused while hidden) · <a href="/status">/status</a> · <a href="/health">/health</a> · <a href="/gpu/fleet">/gpu/fleet</a> · <a href="/gpu/overview">/gpu/overview</a></div>
</main>


<script>
'use strict';
const $=s=>document.querySelector(s);
const esc=s=>String(s==null?'':s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const MODEL_BADGE_HUES={"qwen3:0.6b":199,"gemma3:1b":38,"qwen3:1.7b":172,"llama3.2:3b":262,"glm-4.7-flash":346,"qwen3.5:9b":152,"qwen2.5:7b":24};
function modelHue(name){const n=String(name).replace(/:latest$/,'').replace(/-ctx64k$/,'').replace(/:latest$/,'');let h=0;for(const c of n)h=(Math.imul(h,31)+c.codePointAt(0))>>>0;return MODEL_BADGE_HUES[n]??[199,38,172,262,346,152,24,210,300,95][h%10]}
function modelBadge(name,o){o=o||{};const lb=modelLabel(name),full=lb!==String(name)?String(name):'';return `<span class="model-badge bk bk-m ${o.size||'sm'}${o.cls?' '+o.cls:''}" data-model="${esc(name)}"${/\bbk-[garx]\b/.test(o.cls||'')?'':` style="--h:${modelHue(name)}"`}${o.title||full?` title="${esc([full,o.title].filter(Boolean).join(' · '))}"`:''}><span class="bk-n${o.wrap?' wrap':''}">${esc(lb)}</span></span>`}
/* Name on a brick face: the model without the ":latest" tag and the "-ctx64k" context suffix (the full name stays in the tooltip and data-model). */
function modelLabel(name){const n=String(name==null?'':name).replace(/-ctx\d+k$/,'').replace(/:latest$/,'');return n||String(name||'')}
/* Task brick: model + time on the front face; everything else goes in the hover card. */
const FL_OFF_TIP='Runs partly in system RAM: slower, fits a bigger model';
function flOffChip(){return '<i class="fl-off" title="'+esc(FL_OFF_TIP)+'">RAM offload</i>'}
function taskBrick(o){
  const t=o.since!=null?'<span class="bk-t" data-el="'+Number(o.since).toFixed(1)+'"></span>':(o.time?'<span class="bk-t">'+esc(o.time)+'</span>':'');
  return '<span class="bk fb bk-'+(o.state||'run')+(o.cls?' '+o.cls:'')+'"'+(o.k!=null?' data-k="'+esc(o.k)+'"':'')+' tabindex="0" role="listitem"'
   +(o.title?' title="'+esc(o.title)+'"':'')+' aria-label="'+esc(o.aria||((o.model||'request')+(o.title?' · '+o.title:'')))+'"><span class="bk-n">'+esc(o.model?modelLabel(o.model):'request')+'</span>'+(o.offload?flOffChip():'')+t+'</span>';
}
/* One shared action popover; row payloads preserve existing action attributes. */
function prepareRows(html){
  const t=document.createElement('template');t.innerHTML=html;
  for(const row of t.content.querySelectorAll('tr')){
    if(row.querySelector('.row-menu')||row.classList.contains('t-detail')||row.querySelector('th'))continue;
    const items=[],name=row.dataset.device||row.querySelector('.sn')?.textContent.trim()||row.querySelector('td')?.textContent.trim()||'row';
    for(const item of row.querySelectorAll('a:not(.models-chip),button:not(.status-trigger),.device-states .state-ico[title]')){
      if(item.matches('.state-ico')){items.push(`<button role="menuitem" data-action="status" title="${esc(item.title)}">${esc(item.textContent)} · ${esc(item.title)}</button>`);item.remove();continue}
      const clone=item.cloneNode(true);clone.setAttribute('role','menuitem');if(clone.matches('.caret'))clone.textContent=clone.getAttribute('aria-expanded')==='true'?'Collapse server group':'Expand server group';
      if(clone.matches('.t-test')){clone.dataset.device=row.dataset.device;clone.dataset.modelRow=row.dataset.modelRow;clone.dataset.action='test'}
      if(clone.tagName==='A'){clone.dataset.action='details';clone.textContent=clone.getAttribute('href').startsWith('#gpu/')?'GPU details · '+clone.textContent:'Device details · '+clone.textContent}
      items.push(clone.outerHTML);
      if(item.tagName==='A'){const text=document.createElement('span');text.textContent=item.textContent;item.replaceWith(text)}else item.remove();
    }
    if(row.classList.contains('t-row'))items.push(`<button role="menuitem" data-action="result" data-device="${esc(row.dataset.device)}" data-model-row="${esc(row.dataset.modelRow)}">View result details</button>`);
    if(row.dataset.eventId){const id=esc(row.dataset.eventId);items.push(`<button role="menuitem" data-action="event-details" data-event-id="${id}">View details</button>`,`<button role="menuitem" data-action="event-copy" data-event-id="${id}">Copy event</button>`,`<button role="menuitem" data-action="event-device" data-event-id="${id}">Filter by device</button>`,`<button role="menuitem" data-action="event-model" data-event-id="${id}">Filter by model</button>`)}
    if(!items.length)items.push('<button role="menuitem" data-action="copy-row">Copy row</button>');
    if(!items.some(item=>item.includes('data-action="test"'))&&row.querySelector('.models-chip'))items.push('<a href="#tests" role="menuitem" data-action="tests">Run a test…</a>');
    let cell=row.lastElementChild;
    if(cell.textContent.trim()||cell.children.length){cell=document.createElement('td');row.append(cell)}
    cell.className='row-actions';cell.dataset.label='Actions';
    cell.innerHTML=`<button class="row-menu" aria-label="Actions for ${esc(name)}" aria-haspopup="menu" aria-expanded="false" data-items="${esc(JSON.stringify(items))}"><svg viewBox="0 0 20 20" fill="currentColor" aria-hidden="true"><circle cx="10" cy="4" r="1.5"/><circle cx="10" cy="10" r="1.5"/><circle cx="10" cy="16" r="1.5"/></svg></button>`;
  }
  return t.innerHTML;
}
const rowPopover=document.createElement('div');rowPopover.className='row-popover';rowPopover.role='menu';rowPopover.hidden=true;document.body.append(rowPopover);let menuAnchor=null;
function closeRowMenu(focus=false){rowPopover.hidden=true;if(menuAnchor){menuAnchor.setAttribute('aria-expanded','false');if(focus)menuAnchor.focus()}menuAnchor=null}
function openRowMenu(button){closeRowMenu();menuAnchor=button;button.setAttribute('aria-expanded','true');rowPopover.innerHTML=JSON.parse(button.dataset.items).join('');rowPopover.hidden=false;const r=button.getBoundingClientRect(),m=rowPopover.getBoundingClientRect();rowPopover.style.left=Math.max(8,Math.min(innerWidth-m.width-8,r.right-m.width))+'px';rowPopover.style.top=Math.max(8,r.bottom+m.height>innerHeight-8?r.top-m.height:r.bottom+4)+'px';rowPopover.querySelector('[role=menuitem]')?.focus()}
document.addEventListener('click',e=>{const b=e.target.closest('.row-menu');if(b){e.stopPropagation();openRowMenu(b);return}if(!rowPopover.contains(e.target))closeRowMenu()},true);
document.addEventListener('keydown',e=>{const b=e.target.closest('.row-menu');if(b&&['Enter',' ','ArrowDown'].includes(e.key)){e.preventDefault();openRowMenu(b)}});
rowPopover.addEventListener('keydown',e=>{const items=[...rowPopover.querySelectorAll('[role=menuitem]')],i=items.indexOf(document.activeElement);let n=null;if(e.key==='ArrowDown')n=(i+1)%items.length;if(e.key==='ArrowUp')n=(i-1+items.length)%items.length;if(e.key==='Home')n=0;if(e.key==='End')n=items.length-1;if(n!==null){e.preventDefault();items[n].focus()}if(e.key==='Escape'){e.preventDefault();closeRowMenu(true)}if(e.key==='Tab')closeRowMenu();if(e.key===' '){e.preventDefault();document.activeElement.click()}});
rowPopover.addEventListener('click',e=>{const item=e.target.closest('[role=menuitem]');if(!item)return;if(item.matches('.caret')){const key=item.dataset.s;COLL.has(key)?COLL.delete(key):COLL.add(key);try{localStorage.setItem('fleet.collapsed',JSON.stringify([...COLL]))}catch(_){}renderNodes()}if(item.dataset.action==='copy-row')navigator.clipboard?.writeText(menuAnchor?.closest('tr')?.innerText||'');if(item.dataset.action==='result'){const row=[...document.querySelectorAll('#t-table .t-row')].find(r=>r.dataset.device===item.dataset.device&&r.dataset.modelRow===item.dataset.modelRow);row?.click()}if(item.dataset.action==='test'){const d=DEV.devices.find(d=>d.id===item.dataset.device),m=d?.models?.find(m=>m.name===item.dataset.modelRow);if(d&&m)runTestRows([{d,m}],true)}if(item.dataset.action?.startsWith('event-')){const ev=EVROWS.find(x=>String(x.id)===item.dataset.eventId);if(ev){if(item.dataset.action==='event-details')showEventDetails(ev);if(item.dataset.action==='event-copy')navigator.clipboard?.writeText(JSON.stringify(ev));if(item.dataset.action==='event-device'){show('events');$('#evdevice').value=eventIdentity(ev).device||'';loadEvents()}if(item.dataset.action==='event-model'){show('events');$('#evmodel').value=ev.model||'';loadEvents()}}}closeRowMenu(true)});
addEventListener('scroll',()=>closeRowMenu(),true);addEventListener('resize',()=>closeRowMenu());

const css=v=>getComputedStyle(document.documentElement).getPropertyValue(v).trim();
const PAL=()=>[css('--cyan'),css('--blue'),css('--purple'),css('--pink'),css('--coral')];
const fmtN=n=>n==null?'—':(n>=10000?(n/1000).toFixed(1)+'k':String(Math.round(n)));
const fmtMs=ms=>ms==null?'—':(ms<1000?Math.round(ms)+' ms':(ms<60000?(ms/1000).toFixed(ms<10000?1:0)+' s':(ms/60000).toFixed(1)+' m'));
const fmtGB=g=>g==null?'—':(g>=10?g.toFixed(0):g.toFixed(1));
const fmtPct=p=>p==null?'—':(p>=10||p===0?p.toFixed(0):p.toFixed(1))+'%';
const gpuName=n=>shortGpuName(n);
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
  el._h=html;TPL.innerHTML=prepareRows(html);morphKids(el,TPL.content);liveTick(el);
  if(el.tagName==='TBODY'&&el.querySelector('.row-menu')){const head=el.closest('table')?.querySelector('thead tr');if(head&&!head.querySelector('.row-actions')){const th=document.createElement('th');th.className='row-actions';th.textContent='';th.setAttribute('aria-label','Actions');head.append(th)}}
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
  if(o.hasAttribute('data-ago')||o.hasAttribute('data-until')||o.hasAttribute('data-el'))return; // text owned by the ticker
  morphKids(o,n);
}

/* ---------- sparkline (inline SVG, no deps) ---------- */
function spark(vals,color,opts){
  opts=opts||{};const w=opts.w||120,h=opts.h||32,max=opts.max!=null?opts.max:Math.max(1,...vals.filter(v=>v!=null));
  if(!vals.length)return '';
  const step=vals.length>1?w/(vals.length-1):w;
  const d=vals.map((v,i)=>(i?'L':'M')+(i*step).toFixed(1)+' '+(h-2-((v||0)/max)*(h-4)).toFixed(1)).join(' ');
  const id='g'+(color+w+'x'+h).replace(/[^a-z0-9]/gi,'');  // deterministic: stable HTML between polls
  return `<svg class="spark" viewBox="0 0 ${w} ${h}" preserveAspectRatio="none"><path d="${d}" fill="none" stroke="var(--muted-foreground)" stroke-width="1.6" vector-effect="non-scaling-stroke" stroke-linejoin="round"/></svg>`;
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
function measuredUtil(h){const values=(workerGpus(h).length?workerGpus(h):enrolledDevice(h)?.gpus||[]).map(g=>g.utilization_pct??g.gpu_util_pct).filter(Number.isFinite);return values.length?Math.max(...values):null}
function compareUtil(a,b,nameA,nameB,tieA='',tieB=''){
  if(a===null&&b!==null)return 1;if(b===null&&a!==null)return -1;
  return (a!==null&&b!==null?b-a:0)||String(nameA||'').localeCompare(String(nameB||''),undefined,{numeric:true})||String(tieA).localeCompare(String(tieB),undefined,{numeric:true});
}
function serverUtil(server){const values=server.workers.map(measuredUtil).filter(Number.isFinite);return values.length?Math.max(...values):null}
function compareWorkers(a,b){return compareUtil(measuredUtil(a),measuredUtil(b),a.name,b.name,a.gpu_index??a.device_id??'',b.gpu_index??b.device_id??'')}
function workerGpus(h){
  const g=h.gpus||[];
  if(h.gpu_index!=null&&g.length>1){const f=g.filter(x=>x.index===h.gpu_index);return f.length?f:g}
  return g;
}
/* FLEET-STATES-BEGIN: four plain states for a worker: Serving n/m, Ready, In use by its user, Offline. Anything else
   is a short plain exception (Pending, Not answering, Checking, Not routed, Not ready) with the detail in the tooltip. */
const ST_USER='In use by its user';
function workerState(h){ // {key,cls,txt,tip}
  if(h.kind==='pc'){
    if(h.status==='pending')return {key:'pending',cls:'p-warn',txt:'Pending',tip:'Waiting for approval'};
    if(h.status==='revoked')return {key:'offline',cls:'p-bad',txt:'Revoked'};
    if(h.online===false)return {key:'offline',cls:'p-dim',txt:'Offline'};
    if(h.yielded||h.customer_active)return {key:'user',cls:'p-warn',txt:ST_USER};
    if((h.inflight||0)>0)return {key:'busy',cls:'p-info',txt:'Serving '+h.inflight};
    const ready=enrolledDevice(h)?.states?.inference_ready??h.inference_ready;
    return ready===false?{key:'available',cls:'p-dim',txt:'Not ready',tip:'Online, but its Ollama did not answer the last check'}:{key:'available',cls:'p-ok',txt:'Ready'};
  }
  if(!h.online&&h.state!=='down')return {key:'offline',cls:'p-dim',txt:'Offline'};
  if(h.state==='down')return {key:'circuit',cls:'p-bad',txt:'Not answering',tip:'Requests to it failed; the front retries it shortly (circuit open)'};
  if(h.yielded)return {key:'user',cls:'p-warn',txt:ST_USER};
  if(h.state==='half_open')return {key:'circuit',cls:'p-warn',txt:'Checking',tip:'Trying one request after failures (half-open)'};
  if(h.route===false)return {key:'offline',cls:'p-dim',txt:'Not routed',tip:'Switched off for routing in the fleet configuration'};
  if((h.inflight||0)>0)return {key:'busy',cls:'p-info',txt:`Serving ${h.inflight}/${h.slots||1}`}; // fleet work, not a person
  const ready=enrolledDevice(h)?.states?.inference_ready??h.inference_ready;
  return ready===false?{key:'available',cls:'p-dim',txt:'Not ready',tip:'Up, but its last test did not answer'}:{key:'available',cls:'p-ok',txt:'Ready'};
}
/* Offline only when a host is really unreachable: one missed sample (a busy probe, a GPU that just resumed from its
   user) keeps the last state. A host that was online turns Offline after OFF_MIN_SAMPLES missed samples in a row
   that also span OFF_MIN_MS; a host that was never seen online shows Offline at once. */
const OFF_SEEN=new Map(),OFF_MIN_SAMPLES=3,OFF_MIN_MS=12000;
function settleOnline(rows,ns,now){
  now=now==null?Date.now():now;
  for(const h of rows||[]){
    if(!h||h.kind==='pc')continue;
    const k=(ns||'')+h.name;let s=OFF_SEEN.get(k);
    if(h.online!==false||h.state==='down'){OFF_SEEN.set(k,{was:h.online===true||(s&&s.was),n:0,t:0});continue}
    if(!s)s={was:false,n:0,t:0};
    if(!s.n)s.t=now;s.n++;OFF_SEEN.set(k,s);
    if(s.was&&(s.n<OFF_MIN_SAMPLES||now-s.t<OFF_MIN_MS)){h.online=true;h.settling=true}
  }
  return rows;
}
/* FLEET-STATES-END */
function hostState(h){const s=workerState(h);return {cls:s.cls,txt:s.txt,card:s.key==='circuit'?'st-bad':(s.key==='user'?'st-warn':(s.key==='offline'?'st-off':''))}}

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
    kpi('Average speed','<span id="toks-kpi-value">—</span><small id="toks-kpi-unit"></small>','<span id="toks-kpi-sub">Waiting for fleet measurements</span>','','', 'Average speed'),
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
  const used=Number.isFinite(g.memory_used_mb)?g.memory_used_mb/1024:null,tot=Number.isFinite(g.memory_total_mb)?g.memory_total_mb/1024:null,mp=tot&&used!=null?100*used/tot:0,u=Number.isFinite(g.utilization_pct)?g.utilization_pct:null;
  const t=g.temperature_c,tc=t>=85?'bad':(t>=75?'warn':'');
  const pw=g.power_w!=null?`<span>${Math.round(g.power_w)} W${g.power_limit_w?'/'+Math.round(g.power_limit_w):''}</span>`:'';
  const s=HIST[`${h.name}·GPU${g.index}`];
  const sp=s&&s.u&&s.u.length>3?spark(bin(s.u,60),css('--cyan'),{w:300,h:30,max:100}):'';
  return `<div class="gpu" data-k="g${g.index}"><div class="gt"><span class="gn">${gpuLabel(g.name)}</span><span class="tag">GPU${g.index??' —'}</span>
    <span class="x"><span class="${tc}">${t!=null?Math.round(t)+'°C':''}</span>${pw}</span></div>
    <div class="meter"><span class="l">VRAM</span><div class="bar"><i class="${mp>95?'f-hot':'f-mem'}" style="width:${mp.toFixed(1)}%"></i></div><span class="vv num">${used==null?'not collected':used.toFixed(1)} / ${tot==null?'unknown':tot.toFixed(0)} GB</span></div>
    <div class="meter"><span class="l">Util</span><div class="bar"><i class="f-util" style="width:${u??0}%"></i></div><span class="vv num">${u==null?'not collected':Math.round(u)+'%'}</span></div>${usageBar('gpu_util',u)}${hostSuccess(h,g)}${sp}</div>`;
}
function loadedBlock(h){return modelChip(h)}
function hostCard(h,hs,srv){return deviceCard(cardDevice(h,srv))}
function cardDevice(h,site){
  return enrolledDevice(h)||{id:h.device_id||h.node_id||'server:'+h.name,name:h.name,site:site||h.site||'home',kind:h.kind||'server',
    states:{heartbeat_online:h.online,inference_ready:h.inference_ready??null,user_active:h.yielded||h.customer_active},
    gpus:workerGpus(h).map(g=>({...g,gpu_util_pct:g.utilization_pct,vram_used_mb:g.memory_used_mb,vram_total_mb:g.memory_total_mb,gpu_temp_c:g.temperature_c})),models:h.models||[]};
}
function overviewHosts(){
  const hs=[...(OV?.hosts||[])].filter(h=>!isTunnel(h));
  for(const d of DEV.devices.filter(d=>d.site!=='home'))hs.push({name:d.name,device_id:d.id,kind:d.kind,online:d.states.heartbeat_online,customer_active:d.states.user_active,models:d.models,models_count:d.models.length,gpus:d.gpus.map(g=>({...g,memory_used_mb:g.vram_used_mb,memory_total_mb:g.vram_total_mb,utilization_pct:g.gpu_util_pct,temperature_c:g.gpu_temp_c})),url:'',site:d.site});
  return hs.sort(compareWorkers);
}
function renderHosts(d=OV){
  if(!d)return;
  setHTML($('#fleetvram2'),fleetVramHTML(gpuPanels()));
  if(VIEW.overview==='list'){renderHostList();return}
  const hs=d.stats?.hosts||{};
  setHTML($('#hosts'),overviewHosts().map(h=>hostCard(h,hs[h.name],h.site)).join(''));
  setText($('#hostsnote'),overviewHosts().length+' hosts');
}
function enrolledDevice(h){const ids=[h.device_id,h.node_id].filter(Boolean);if(ids.length)return DEV.devices.find(d=>ids.includes(d.id));const matches=DEV.devices.filter(d=>d.name===h.name&&(h.site?d.site===h.site:d.site==='home'));return matches.length===1?matches[0]:undefined}
function inventoryVerified(d){if(d?.models_collected!==true||!Array.isArray(d.models))return false;const age=d.model_inventory_age_s;return d.model_inventory_status==='verified'&&Number.isFinite(age)&&age>=0&&age+(performance.now()-(d._receivedAt??0))/1000<(d.kind==='pc'?40:180)}
function inventoryLabel(d){if(d?.kind==='pc'&&d?.pc_models_source&&!inventoryVerified(d)&&Array.isArray(d.models)&&d.models.length)return flPcModels(d);if(d?.model_inventory_status==='reported'&&Array.isArray(d.models))return d.models.length+' models · '+(d.model_inventory_label||'Reported by controller, not verified by agent');return inventoryVerified(d)?d.models.length+' models':'Inventory '+String(d?.model_inventory_status==='verified'?'stale':d?.model_inventory_status||'unverified').replace(/_/g,' ')}
function modelChip(h){const d=enrolledDevice(h);return `<a class="models-chip" href="#device/${encodeURIComponent(d?.id||'server:'+h.name)}">${esc(inventoryLabel(d))}</a>`}
function hostAdditions(h){const d=enrolledDevice(h);return d?`<div class="device-states">${stateIcons(d)}</div><span class="sub">Heartbeat: ${d.states?.heartbeat_online===true?'online':d.states?.heartbeat_online===false?'offline':'unknown'} · inference: ${d.states?.inference_ready===true?'ready':d.states?.inference_ready===false?'not ready':'unknown'}</span>`:''}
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
/* ---------- Fleet tok/s: measured model_perf samples, running vs overall ---------- */
const TOKS={hours:24,data:null,err:null,timer:null};
const TOKS_HOURS=[1,6,24,168];
function toksFmt(v){return v==null||!Number.isFinite(Number(v))?'not collected':Number(v).toFixed(1)}
function toksStep(raw){if(!(raw>0))return 1;const p=Math.pow(10,Math.floor(Math.log10(raw)));const n=raw/p;return (n<=1?1:n<=2?2:n<=2.5?2.5:n<=5?5:10)*p}
function toksNiceMax(v){if(!(v>0))return 1;const step=toksStep(v/4);return Math.ceil(v/step-1e-9)*step}
function toksKPI(){
  const d=TOKS.data;
  const running=flNum(d&&d.running_avg_tok_s);
  setText($('#toks-running'),toksFmt(running));
  setText($('#toks-running-sub'),d?`${d.running_with_data||0} of ${d.running_total||0} running devices with samples`:'0 of 0 running devices with samples');
  setText($('#toks-overall'),toksFmt(d&&d.overall_avg_tok_s));
  setText($('#toks-overall-sub'),d?`${d.overall_samples||0} samples`:'0 samples');
  const value=$('#toks-kpi-value'),unit=$('#toks-kpi-unit'),sub=$('#toks-kpi-sub');
  if(value)setText(value,running==null?'—':running.toFixed(1));
  if(unit)setText(unit,running==null?'':' tok/s');
  if(sub)setText(sub,d?(running==null?'No current device speed samples':`${d.running_with_data||0} of ${d.running_total||0} running devices · ${TOKS.hours}h`):'Waiting for fleet measurements');
}
function toksNote(){
  const d=TOKS.data,parts=[];
  if(d&&d.uncollected_samples>0)parts.push(`${d.uncollected_samples} samples not collected`);
  if(d&&d.excluded_invalid>0)parts.push(`${d.excluded_invalid} invalid samples excluded`);
  if(TOKS.err)parts.push(TOKS.err);
  setText($('#toks-note'),parts.join(' · '));
}
function toksDevices(){
  const d=TOKS.data,box=$('#toks-devices');
  if(!d){setHTML(box,'');return}
  const rows=d.running_devices||[];
  if(!rows.length){setHTML(box,'<span class="toks-chip empty">No devices running now</span>');return}
  setHTML(box,rows.map(x=>{
    const val=x.avg_tok_s==null?'<span class="val nc">not collected</span>':`<span class="val">${esc(Number(x.avg_tok_s).toFixed(1))} tok/s</span>`;
    const yld=x.yielded?' yielded':'';
    return `<span class="toks-chip" title="${esc(x.id||x.name||'')}${x.yielded?' · yielded':''}"><i class="dot${yld}"></i><b>${esc(x.name||x.id||'device')}</b>${val}</span>`;
  }).join(''));
}
function toksTipHTML(i){
  const b=(TOKS.data&&TOKS.data.series||[])[i];
  if(!b)return '';
  const val=v=>v==null||!Number.isFinite(Number(v))?'not collected':toksFmt(v)+' tok/s';
  return `<b>${esc(new Date(b.ts*1000).toLocaleString())}</b><br>`+
    `Running devices avg: ${esc(val(b.running_devices_avg_tok_s))}<br>`+
    `Overall avg: ${esc(val(b.overall_avg_tok_s))}<br>`+
    `Samples: ${esc(b.samples)}`;
}
function toksChart(){
  const box=$('#toks-chart'),d=TOKS.data;
  if(!d||!d.series||!d.series.length){setHTML(box,'<div class="muted toks-empty">No tok/s samples in this range</div>');return}
  const S=d.series,n=S.length,W=760,H=238,L=48,R=14,T=14,B=32,PW=W-L-R,PH=H-T-B;
  const keys=['running_devices_avg_tok_s','overall_avg_tok_s'];
  if(!S.some(b=>keys.some(k=>Number.isFinite(b[k])))){setHTML(box,'<div class="muted toks-empty">No tok/s samples in this range</div>');return}
  let max=0;
  for(const b of S)for(const k of keys){const v=b[k];if(Number.isFinite(v)&&v>max)max=v}
  const ymax=toksNiceMax(max),step=toksStep(ymax/4);
  const y=v=>T+PH-(Math.max(0,Math.min(Number(v)||0,ymax))/ymax)*PH;
  const x=i=>L+(i+0.5)*(PW/n);
  const path=key=>{let out='',pen=false,cur='';for(let i=0;i<n;i++){const v=S[i][key];if(v==null||!Number.isFinite(v)){if(cur){out+=cur+' ';cur='';pen=false}continue}cur+=(pen?'L':'M')+x(i).toFixed(1)+' '+y(v).toFixed(1)+' ';pen=true}if(cur)out+=cur;return out.trim()};
  const markers=(key,color)=>S.map((b,i)=>{const v=b[key];if(v==null||!Number.isFinite(v))return '';return `<circle cx="${x(i).toFixed(1)}" cy="${y(v).toFixed(1)}" r="2.5" fill="${color}" pointer-events="none"/>`}).join('');
  const long=d.hours>=168;
  const xfmt=ts=>{const dt=new Date(ts*1000);return long?dt.toLocaleString([],{month:'short',day:'numeric',hour:'2-digit',minute:'2-digit'}):dt.toLocaleTimeString([],{hour:'2-digit',minute:'2-digit'})};
  let grid='',ticks='';
  for(let t=0;t<=ymax+1e-9;t+=step){const gy=y(t);grid+=`<line x1="${L}" y1="${gy.toFixed(1)}" x2="${W-R}" y2="${gy.toFixed(1)}" stroke="var(--line)" stroke-width="1" vector-effect="non-scaling-stroke"/>`;ticks+=`<text x="${L-8}" y="${(gy+4).toFixed(1)}" text-anchor="end">${esc(t%1?t.toFixed(1):t)}</text>`}
  const lx=i=>Math.max(L+2,Math.min(x(i),W-R-2));
  const xl=[];const want=Math.min(7,n);for(let j=0;j<want;j++){const i=Math.round(j*(n-1)/Math.max(1,want-1));xl.push(`<text x="${lx(i).toFixed(1)}" y="${H-10}" text-anchor="${j===0?'start':j===want-1?'end':'middle'}">${esc(xfmt(S[i].ts))}</text>`)}
  const hits=S.map((b,i)=>`<rect data-ti="${i}" x="${(L+i*PW/n).toFixed(1)}" y="${T}" width="${(PW/n).toFixed(1)}" height="${PH}" fill="transparent" style="cursor:crosshair"/>`).join('');
  const svg=`<svg viewBox="0 0 ${W} ${H}" role="img" aria-label="Fleet tok/s over time">${grid}${ticks}${xl}
    <path d="${path('overall_avg_tok_s')}" fill="none" stroke="var(--purple)" stroke-width="2" stroke-linejoin="round" stroke-linecap="round" vector-effect="non-scaling-stroke"/>
    <path d="${path('running_devices_avg_tok_s')}" fill="none" stroke="var(--cyan)" stroke-width="2.4" stroke-linejoin="round" stroke-linecap="round" vector-effect="non-scaling-stroke"/>
    ${markers('overall_avg_tok_s','var(--purple)')}${markers('running_devices_avg_tok_s','var(--cyan)')}
    ${hits}</svg>`;
  setHTML(box,svg);
}
function toksRender(){toksKPI();toksNote();toksDevices();toksChart()}
async function loadToks(){
  const hours=TOKS.hours;
  try{
    const r=await fetch('/gpu/metrics/toks?hours='+hours,{cache:'no-store'});
    let data=null;try{data=await r.json()}catch(_){}
    if(!r.ok)throw new Error((data&&data.error)||('HTTP '+r.status));
    if(hours!==TOKS.hours)return;
    TOKS.data=data;TOKS.err=null;
  }catch(e){
    if(hours!==TOKS.hours)return;
    TOKS.data=null;
    TOKS.err='Fleet tok/s unavailable'+(e&&e.message?': '+e.message:'');
  }
  toksRender();
}
function toksPlaceTip(e){
  const tip=$('#toks-tip');if(tip.classList.contains('hide'))return;
  const wrap=tip.parentElement.getBoundingClientRect();
  let left=e.clientX-wrap.left+14,top=e.clientY-wrap.top+14;
  const tw=tip.offsetWidth,th=tip.offsetHeight;
  left=Math.max(4,Math.min(left,wrap.width-tw-4));
  top=Math.max(4,Math.min(top,wrap.height-th-4));
  tip.style.left=left+'px';tip.style.top=top+'px';
}
$('#toks-chart').addEventListener('mouseover',e=>{
  const r=e.target.closest('[data-ti]');if(!r)return;
  const tip=$('#toks-tip');tip.innerHTML=toksTipHTML(Number(r.dataset.ti));tip.classList.remove('hide');
  toksPlaceTip(e);
});
$('#toks-chart').addEventListener('mousemove',e=>{
  toksPlaceTip(e);
});
$('#toks-chart').addEventListener('mouseleave',()=>$('#toks-tip').classList.add('hide'));
$('#toks-pills').addEventListener('click',e=>{
  const b=e.target.closest('[data-toks-hours]');if(!b)return;
  const h=Number(b.dataset.toksHours);if(!TOKS_HOURS.includes(h))return;
  TOKS.hours=h;
  $('#toks-pills').querySelectorAll('[data-toks-hours]').forEach(x=>x.classList.toggle('active',Number(x.dataset.toksHours)===h));
  TOKS.data=null;TOKS.err=null;toksRender();loadToks();
});
setInterval(()=>{if(!document.hidden&&tab==='overview')loadToks()},30000);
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
  return out.sort((a,b)=>compareUtil(Number.isFinite(a.g?.utilization_pct)?a.g.utilization_pct:null,Number.isFinite(b.g?.utilization_pct)?b.g.utilization_pct:null,a.h.name,b.h.name,a.g?.index??'',b.g?.index??''));
}
const WIN=600e3;
function fleetVramHTML(ps){
  const measured=ps.filter(p=>Number.isFinite(p.g?.memory_used_mb)&&Number.isFinite(p.g?.memory_total_mb));
  const used=measured.reduce((n,p)=>n+p.g.memory_used_mb/1024,0),tot=measured.reduce((n,p)=>n+p.g.memory_total_mb/1024,0);
  const coverage=measured.length+' / '+ps.length+' GPU samples reported';
  return `<div class="fvh"><span class="k">Measured VRAM · ${coverage}</span><span class="num">${measured.length?'<b>'+used.toFixed(1)+'</b> / '+tot.toFixed(0)+' GB':'Telemetry missing'}</span></div>
    <div class="fvbar">${measured.map(p=>`<i data-k="${esc(p.key)}" title="${esc(p.h.name)}: ${(p.g.memory_used_mb/1024).toFixed(1)} / ${(p.g.memory_total_mb/1024).toFixed(0)} GB" style="width:${tot?(100*p.g.memory_used_mb/1024/tot).toFixed(2):0}%;background:${WCOL[p.key]}"></i>`).join('')}</div>`;
}
function renderGpuPanels(){
  if(!OV||$('#gpucard').classList.contains('hide'))return;
  const ps=gpuPanels(),srv={};groupServers(OV.hosts||[]).forEach(s=>s.hosts.forEach(h=>srv[h.name]=s.name));
  // fleet VRAM: one stacked bar, a segment per worker in its colour
  setHTML($('#fleetvram2'),fleetVramHTML(gpuPanels()));
  if(VIEW.overview==='list'){renderHostList();return}
  setHTML($('#fleetvram'),fleetVramHTML(ps));
  const n=ps.length,cols=n<=1?1:(n%3===0?3:2);
  const grid=$('#gpanels');if(grid.style.getPropertyValue('--cols')!==String(cols))grid.style.setProperty('--cols',cols);
  setHTML(grid,ps.map(p=>{
    const {h,g}=p,S=workerState(h),c=WCOL[p.key],s=HIST[p.key];
    const used=Number.isFinite(g?.memory_used_mb)?g.memory_used_mb/1024:null,tot=Number.isFinite(g?.memory_total_mb)?g.memory_total_mb/1024:null,u=Number.isFinite(g?.utilization_pct)?Math.round(g.utilization_pct):null;
    const t=g&&g.temperature_c!=null?Math.round(g.temperature_c):null;
    const models=(h.loaded||[]).map(m=>m.name);
    const us=s&&s.u&&s.u.length>2?spark(bin(s.u,60),c,{w:300,h:26,max:100}):'<div class="nosp"></div>';
    return `<div class="gp ws-${S.key}" data-k="${esc(p.key)}">
      <div class="gph">${statusDot(S.key)}<div style="min-width:0"><div class="wn">${esc(h.name)}</div>
        <div class="wt">${g?`<span class="gpu-chip">GPU${g.index??' —'} ${gpuLabel(g.name)}</span>`:'no GPU sample'}${srv[h.name]&&srv[h.name]!==h.name?' · '+esc(srv[h.name]):''}</div></div><span class="pill ${S.cls}">${S.txt}</span></div>
      <div class="gpv"><div><span class="big num">${used!=null?used.toFixed(1):'—'}</span><small> / ${tot!=null?tot.toFixed(0):'—'} GB</small><div class="lbl">VRAM</div></div>
        <div><span class="big num">${u!=null?u+'%':'—'}</span><div class="lbl">util</div></div>
        <div><span class="big num ${t>=85?'bad':t>=75?'warn':''}">${t!=null?t+'°':'—'}</span><div class="lbl">temp</div></div></div>
      ${g?'<div class="pchart">'+(s?.v?.length>1?spark(s.v,css('--muted-foreground'),{w:300,h:80,max:tot}):'<span class="muted">No recorded VRAM samples</span>')+'</div>':'<div class="pchart nochart">no GPU sample in the last 10 min</div>'}
      <div class="usp" title="GPU utilization, last 10 min">${us}</div>
      <div class="wm">${modelChip(h)}${hostTested(h)}</div></div>`;
  }).join(''));
}

/* ---------- events ---------- */
const CATS={yield:['Yield','p-warn'],resume:['Resume','p-ok'],unload:['Unload','p-dim'],failover:['Failover','p-warn'],
  circuit_open:['Circuit open','p-bad'],circuit_close:['Circuit closed','p-ok'],circuit:['Circuit','p-warn'],
  shed:['Shed','p-vio'],refused:['Refused','p-vio'],error:['Error','p-bad'],lease:['GPU lease','p-info'],stats:['Stats','p-dim'],test:['Test','p-info'],request:['Request','p-dim']};
function evRow(e,compact){
  const [lbl,cls]=CATS[e.cat]||[e.cat,'p-dim'];
  const st=e.status!=null?`<span class="code ${e.status==499?'c499':''}" style="${e.status>=200&&e.status<300?'background:transparent;color:var(--mut)':''}">${e.status}</span>`:'';
  const host=e.host||(String(e.why||'').match(/https?:\/\/[\d.]+:\d+/)||[''])[0].replace(/^https?:\/\//,'');
  if(compact)return `<tr data-k="${e.id}"><td class="num muted" style="white-space:nowrap">${hhmm(e.ts)}</td><td><span class="pill ${cls}">${lbl}</span></td><td class="why">${eventDeviceLinks(e,host)} · ${e.model?modelBadge(e.model)+' · ':''}${esc(e.why||'')} ${st}</td></tr>`;
  return `<tr data-k="${e.id}"><td class="num" style="white-space:nowrap">${hhmm(e.ts)}<span class="sub">${AGO(e.ts)}</span></td><td><span class="pill ${cls}">${lbl}</span></td>
    <td style="white-space:nowrap">${eventDeviceLinks(e,host)}</td><td class="hide-sm" style="white-space:nowrap">${e.model?modelBadge(e.model):'—'}</td>
    <td class="why">${esc(e.why||e.path||'')}${e.duration_ms!=null?` <span class="muted">· ${fmtMs(e.duration_ms)}</span>`:''}</td><td class="r hide-sm">${st||'<span class="muted">—</span>'}</td></tr>`;
}
async function loadMiniEvents(){
  try{const d=await (await fetch('/gpu/events/history?limit=30',{cache:'no-store'})).json();DRAWER_EVENTS=d.events||[];renderDrawerEvents();const newest=DRAWER_EVENTS[0]?.id||0;let seen=0;try{seen=Number(localStorage.getItem('fleetEventsSeen')||0)}catch(_){}const n=DRAWER_EVENTS.filter(e=>e.id>seen).length;$('#ev-unread').textContent=n?String(n):''}catch(e){}
}
let DRAWER_EVENTS=[],drawerFilter='all',eventsPage=1,eventsTotal=0,eventsNewest=0;
function eventSeverity(e){return e.kind==='error'||e.state==='error'||e.status>=400?'error':e.cat==='failover'||e.cat==='yield'?'warning':'info'}
function drawerMatches(e){return drawerFilter==='all'||drawerFilter==='errors'&&eventSeverity(e)==='error'||drawerFilter==='routing'&&['route','routing','request'].includes(e.kind)||drawerFilter==='tests'&&e.kind==='test'}
function renderDrawerEvents(){const rows=DRAWER_EVENTS.filter(drawerMatches);$('#ev-drawer-list').innerHTML=rows.length?rows.map(e=>`<div class="ev-item" data-event-id="${e.id}" tabindex="0"><small>${hhmm(e.ts)} · ${esc(e.cat||e.kind)} · ${esc(eventSeverity(e))}</small><div>${esc((e.why||e.state||e.path||'Recorded event').slice(0,110))}</div>${e.model?modelBadge(e.model):''} ${esc(e.device||e.upstream||'')}</div>`).join(''):'<div class="ds-empty"><div class="ds-empty-icon">◷</div>No events yet</div>'}
function toggleDrawer(open){$('#ev-drawer').inert=!open;$('#ev-drawer').setAttribute('aria-hidden',String(!open));$('#ev-drawer-toggle').setAttribute('aria-expanded',String(open));$('#ev-backdrop').hidden=!open;if(open){try{localStorage.setItem('fleetEventsSeen',String(DRAWER_EVENTS[0]?.id||0))}catch(_){}$('#ev-unread').textContent='';$('#ev-close').focus()}else $('#ev-drawer-toggle').focus()}
$('#ev-drawer-toggle').onclick=()=>toggleDrawer(true);$('#ev-close').onclick=()=>toggleDrawer(false);$('#ev-backdrop').onclick=()=>toggleDrawer(false);$('#ev-full').onclick=()=>{toggleDrawer(false);show('events')};
document.addEventListener('keydown',e=>{if(e.key==='Escape'&&$('#ev-drawer').getAttribute('aria-hidden')==='false')toggleDrawer(false)});
$('#ev-drawer-filters').onclick=e=>{const b=e.target.closest('[data-ev-filter]');if(!b)return;drawerFilter=b.dataset.evFilter;$('#ev-drawer-filters').querySelectorAll('button').forEach(x=>x.setAttribute('aria-pressed',String(x===b)));renderDrawerEvents()};
$('#ev-drawer-list').onclick=e=>{const item=e.target.closest('[data-event-id]');if(item)showEventDetails(DRAWER_EVENTS.find(x=>String(x.id)===item.dataset.eventId))};
const EVSEL=new Set(['test','yield','failover','circuit','shed','error','lease']);
function renderEvCats(){
  const names={ops:'Ops',routing:'Routing',test:'Tests',error:'Errors',fallback:'Fallback'};
  setHTML($('#evcats'),Object.entries(names).map(([k,v])=>`<button class="ds-chip" data-c="${k}" data-k="${k}" aria-pressed="${$('#evtype').value===k}">${v}</button>`).join(''));
}
$('#evcats').addEventListener('click',e=>{const b=e.target.closest('button[data-c]');if(!b)return;$('#evtype').value=$('#evtype').value===b.dataset.c?'':b.dataset.c;eventsPage=1;renderEvCats();loadEvents()});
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
  setHTML($('#et tbody'),EVROWS.map(e=>{const identity=eventIdentity(e),d=DEV.devices.find(d=>d.id===identity.device),g=d?.gpus?.find(g=>String(g.index)===String(identity.gpu));return `<tr data-k="${e.id}" data-event-id="${e.id}" tabindex="0"><td data-label="Time" class="num">${hhmm(e.ts)}<span class="sub">${AGO(e.ts)}</span></td><td data-label="Type">${esc(e.cat||e.kind)}</td><td data-label="Severity">${stateCell(eventSeverity(e)==='error'?'circuit':eventSeverity(e)==='warning'?'busy':'available',eventSeverity(e))}</td><td data-label="Device">${esc(identity.device||e.upstream||'—')}</td><td data-label="GPU">${g?gpuLabel(g.name):identity.gpu??'—'}</td><td data-label="Model">${e.model?modelBadge(e.model):'—'}</td><td data-label="Message" class="why">${esc(e.state||e.why||e.path||'—')}</td><td data-label="Latency / status" class="num">${e.latency_ms==null?'—':fmtMs(e.latency_ms)} · ${e.status??'—'}</td><td></td></tr>`}).join('')||'<tr><td colspan="9" class="ds-empty">No matching events.</td></tr>');
  setText($('#evnote'),`${eventsTotal} matching event${eventsTotal===1?'':'s'}`);setText($('#ev-page'),`Page ${eventsPage} of ${Math.max(1,Math.ceil(eventsTotal/50))}`);
  $('#ev-prev').disabled=eventsPage<=1;$('#ev-next').disabled=eventsPage*50>=eventsTotal;
}
function eventParams(){const p=new URLSearchParams({page:String(eventsPage),limit:'50'});for(const [id,key] of [['evtype','type'],['evseverity','severity'],['evdevice','device'],['evgpu','gpu'],['evmodel','model'],['evq','q']])if($('#'+id).value)p.set(key,$('#'+id).value);const h=$('#evhours').value;if(h==='custom'){if($('#evsince').value)p.set('since',String(new Date($('#evsince').value).getTime()/1000));if($('#evuntil').value)p.set('until',String(new Date($('#evuntil').value).getTime()/1000))}else if(Number(h)>0)p.set('since',String(Date.now()/1000-Number(h)*3600));return p}
function syncEventUrl(){if(tab==='events')history.replaceState(null,'','#events?'+eventParams())}
function showEventDetails(e){if(!e)return;const identity=eventIdentity(e);$('#ev-drawer-list').innerHTML=`<div class="ev-item"><small>${new Date(e.ts*1000).toLocaleString()} · ${esc(e.kind)}</small><h3>${esc(e.state||e.cat||e.kind)}</h3><p>${esc(e.why||e.path||'No message recorded')}</p><p>Device: ${esc(identity.device||'not collected')}</p><p>GPU: ${esc(identity.gpu??'not collected')}</p><p>Model: ${e.model?modelBadge(e.model):'not collected'}</p><p>Wait: ${e.wait_ms==null?'not collected':fmtMs(e.wait_ms)}</p><p>Latency: ${e.latency_ms==null?'not collected':fmtMs(e.latency_ms)}</p><p>Fallback from: ${esc(e.fallback_from||'none')}</p></div>`;toggleDrawer(true)}
$('#et tbody').onclick=e=>{const row=e.target.closest('[data-event-id]');if(row&&!e.target.closest('.row-menu,.status-trigger'))showEventDetails(EVROWS.find(x=>String(x.id)===row.dataset.eventId))};
$('#evdevice').onchange=()=>{$('#evgpu').value='';eventsPage=1;loadEvents()};$('#evgpu').onchange=()=>{eventsPage=1;loadEvents()};
async function loadEvents(){
  for(const [id,options] of [['evdevice',(DEV.devices||[]).map(d=>[d.id,d.name||d.id])],['evgpu',[...new Set((DEV.devices||[]).flatMap(d=>(d.gpus||[]).map(g=>String(g.index))))].map(x=>[x,'GPU '+x])],['evmodel',[...new Set((DEV.devices||[]).flatMap(d=>(d.models||[]).map(m=>m.name)))].map(x=>[x,x])]]){const el=$('#'+id),old=el.value,first=el.options[0].outerHTML;el.innerHTML=first+options.map(([v,label])=>`<option value="${esc(v)}">${esc(label)}</option>`).join('');el.value=old}
  const p=eventParams();syncEventUrl();
  try{const r=await fetch('/gpu/events/history?'+p);if(!r.ok)throw Error('HTTP '+r.status);const d=await r.json();if(d.error)throw Error(d.error);EVROWS=d.events||[];eventsTotal=d.total||0;const newest=EVROWS[0]?.id||0;if(eventsNewest&&newest>eventsNewest&&eventsPage!==1){$('#ev-new').textContent=(newest-eventsNewest)+' new events';$('#ev-new').classList.remove('hide')}eventsNewest=Math.max(eventsNewest,newest);renderEvents()}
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
/* Models overview + guards. A PC row is shown only when that PC's own verified inventory lists the model;
   provenance shows where the model list came from, and NAS / local storage only when an entry reports it. */
function modelPc(worker){return (DEV&&DEV.devices||[]).find(d=>d.kind==='pc'&&(d.name===worker||d.host_label===worker))||null}
function pcHasModel(d,model){const want=mk(model);return inventoryVerified(d)&&(d.models||[]).some(m=>mk(m.name)===want)}
function modelProvenance(r){
  const d=modelPc(r.worker),entry=d?(d.models||[]).find(m=>mk(m.name)===mk(r.model)):null;
  const storage=entry&&String(entry.storage||entry.store||entry.origin||'').toLowerCase();
  const where=storage==='nas'||storage==='nfs'?'NAS cache':storage==='local'?'local disk':null;
  const src=d?(d.model_inventory_source||d.pc_models_source||null):null;
  if(!where&&!src)return '';
  return `<span class="m-prov" title="${esc((where?'Stored on '+where+'. ':'Storage location not reported. ')+(src?'Model list from '+src+'.':''))}">${where?esc(where):'storage not reported'}${src?' · '+esc(String(src).replace(/_/g,' ')):''}</span>`;
}
function renderModelKpis(rows){
  const known=rows.filter(r=>r.samples>=5&&r.sr!=null);
  const healthy=known.filter(r=>r.sr>=95).length,below=known.filter(r=>r.sr<80).length;
  const tot=known.reduce((a,r)=>a+r.samples,0),avg=tot?known.reduce((a,r)=>a+r.sr*r.samples,0)/tot:null;
  const sp=rows.map(r=>r.toks).filter(Number.isFinite).sort((a,b)=>a-b),med=sp.length?(sp.length%2?sp[(sp.length-1)/2]:(sp[sp.length/2-1]+sp[sp.length/2])/2):null;
  setHTML($('#m-kpis'),[
    kpi('Healthy pairs',`${healthy}<small> / ${known.length}</small>`,'success ≥ 95% · pairs with ≥ 5 samples','',healthy?'good':''),
    kpi('Below threshold',`${below}`,'success < 80% (the router demotes below 80%)','',below?'bad':''),
    kpi('Average success',avg==null?'—':fmtPct(avg),tot?'weighted by '+fmtN(tot)+' samples':'no pair with ≥ 5 samples'),
    kpi('Median generation speed',med==null?'—':Math.round(med)+'<small> tok/s</small>',sp.length?'median of '+sp.length+' pair medians':'no speed measured'),
  ].join(''));
}
function renderModels(){
  if(!OV)return;
  const gone=$('#fst').value==='gone';
  let rows=pairRows().filter(r=>gone?!r.known:r.known).filter(r=>{const d=modelPc(r.worker);return !d||pcHasModel(d,r.model)});
  const uniq=f=>[...new Set(rows.map(f))].filter(Boolean).sort();
  fillSelect($('#fm'),uniq(r=>r.model),'All models');setHTML($('#model-filter-badge'),$('#fm').value?modelBadge($('#fm').value):'');fillSelect($('#fw'),uniq(r=>r.worker),'All workers');
  fillSelect($('#fs'),uniq(r=>r.server),'All servers');fillSelect($('#fsite'),uniq(r=>r.site),'All sites');
  const f={m:$('#fm').value,w:$('#fw').value,s:$('#fs').value,site:$('#fsite').value,st:$('#fst').value,q:$('#msearch').value.toLowerCase().trim()};
  rows=rows.filter(r=>(!f.m||r.model===f.m)&&(!f.w||r.worker===f.w)&&(!f.s||r.server===f.s)&&(!f.site||r.site===f.site)
    &&(!f.st||f.st==='gone'||r.state.key===f.st||(f.st==='problem'&&['demoted','circuit','offline'].includes(r.state.key)))
    &&(!f.q||(r.model+' '+r.worker+' '+r.server+' '+r.why).toLowerCase().includes(f.q)));
  renderModelKpis(rows);
  const k=msort.k;rows.sort((a,b)=>{const x=a[k]??-1,y=b[k]??-1;return (typeof x==='string'?x.localeCompare(y):x-y)*(msort.asc?1:-1)||a.model.localeCompare(b.model)||a.worker.localeCompare(b.worker)});
  setHTML($('#mt tbody'),rows.map(r=>{
    const cls=r.samples<5||r.sr==null?'n':(r.sr>=95?'g':(r.sr>=80?'a':'r'));
    const codes=Object.entries(r.codes).sort((a,b)=>b[1]-a[1]).map(([c,n])=>`${c}×${n}`).join(' ');
    return `<tr data-k="${esc(r.model+'|'+r.worker)}">
      <td class="c-model" data-label="Model">${modelBadge(r.model,{size:'',cls:'bk-'+(cls==='n'?'x':cls),title:[r.worker,r.sr==null?'no success data':fmtPct(r.sr)+' success',fmtN(r.samples)+' samples',r.toks!=null?Math.round(r.toks)+' tok/s':null,r.ttft!=null?'TTFT '+fmtMs(r.ttft):null].filter(Boolean).join(' · ')})}${r.h?hostTested(r.h):''}</td>
      <td class="c-worker"><span class="wk">${esc(r.worker)}</span>${modelProvenance(r)}</td>
      <td class="c-server hide-sm">${esc(r.server)}</td><td class="c-site hide-sm">${esc(r.site)}</td>
      <td class="c-state">${stateCell(r.state.key==='gone'||(r.state.key==='available'&&r.state.cls==='p-dim')?'pending':r.state.key,r.state.key==='demoted'&&r.probe!=null?'Recovery probe in '+r.probe+'s':'',r.state.txt)}</td>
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

/* (the old "Model hub: wanted vs installed" panel was removed 2026-12-16: it showed "No hub.yaml configured" and asked for an
   admin token in a prompt; Model placement + Settings replace it. The /gpu/hub/* routes still exist for fleetctl.) */

/* ---------- model placement: model x host matrix, install / remove (LAN only; the public domain is view-only) ---------- */
let PM=null,PMT=null;
const PUBLIC_VIEW=/(^|\.)beinno\.com$/i.test(location.hostname);
async function loadPlacement(){
  try{const r=await fetch('/gpu/models/matrix',{cache:'no-store'});if(!r.ok)throw new Error('HTTP '+r.status);PM=await r.json()}catch(e){setText($('#pnote'),'Matrix unavailable: '+e.message);return}
  renderPlacement();
  clearTimeout(PMT);if($('#placement').open&&((PM.jobs||[]).some(j=>j.state==='running'||PM.site&&PM.site.pending_list)||(PM.columns||[]).some(c=>c.applies_at_restart)))PMT=setTimeout(loadPlacement,(PM.columns||[]).some(c=>c.applies_at_restart)?15000:4000);
}
function pmCanManage(){return PM&&PM.can_manage&&!PUBLIC_VIEW}
function pmCell(r,c){
  const x=r.cells[c.id]||{},fit=x.fits===true?'<span class="pill p-ok" title="'+esc(x.fit_reason)+'">fits</span>':x.fits===false?'<span class="pill p-bad" title="'+esc(x.fit_reason)+'">too big</span>':'<span class="pill p-dim" title="'+esc(x.fit_reason||'')+'">fit ?</span>';
  const inst=(x.installed?'<span class="pill p-info">installed</span>':'<span class="muted">—</span>')+(c.kind==='cafe_pc'&&x.live?' <span class="pill p-ok" title="the PC\'s own Ollama lists it now">live</span>':'');
  let btn='';const dis=pmCanManage()?'':' disabled title="'+esc(PM&&PM.manage_note||'view-only')+'"',dd=`data-model="${esc(r.model)}" data-col="${esc(c.id)}" data-kind="${esc(c.kind)}"`;
  if(c.manageable){
    btn=x.installed?`<button class="chipbtn pm-act" data-act="remove" ${dd}${dis}>Remove</button>`
                   :`<button class="chipbtn pm-act" data-act="install" ${dd} data-fits="${x.fits===false?'0':'1'}"${dis}>Install</button>`}
  if(x.policy!==undefined){ /* home machine: policy (host-models.json), sync, version */
    const P={'enabled':['p-ok','enabled','routing and sync may use it'],'unlisted':['p-ok','enabled','machine not listed in host-models.json: everything enabled'],
      'disabled-exact':['p-bad','disabled','disabled by the dashboard (exact entry '+(x.policy_rule||'')+')'],'disabled-rule':['p-bad','disabled by rule','disabled by the glob '+(x.policy_rule||'')+': change it on the Settings tab'],
      'not-enabled':['p-dim','not enabled','no enable entry matches'],'unknown':['p-dim','policy ?','host-models.json unreadable']}[x.policy]||['p-dim',x.policy,''];
    let pol=`<span class="pill ${P[0]}" title="${esc(P[2])}">${esc(P[1])}</span>`;
    if(x.routing_blocked)pol+=' <span class="pill p-warn" title="installed, but the policy disables it: routing does not use it here">routing blocked</span>';
    if(x.sync_pull)pol+=' <span class="pill p-info" title="in models.txt and enabled: the next fleet-sync pulls it here">sync will pull</span>';
    if(x.digest)pol+=` <span class="muted tnum" title="installed digest" style="font-size:.7rem">${esc(x.digest)}</span>`;
    if(x.pin)pol+=` <span class="pill p-vio" title="pinned at ${esc(x.pin)}: sync and Update leave it alone">pinned</span>`;
    if(x.update_available)pol+=` <span class="pill p-warn" title="registry has ${esc((r.latest||{}).digest||'')}">update${x.pin?' (pinned)':''}</span>`;
    const tog=x.policy==='disabled-rule'?'':`<button class="chipbtn pm-pol" data-on="${x.enabled?'0':'1'}" data-inst="${x.installed?'1':''}" ${dd}${dis} title="policy only: nothing is downloaded or deleted">${x.enabled?'Disable':'Enable'}</button>`;
    const upd=c.manageable&&x.installed&&x.update_available&&!x.pin?`<button class="chipbtn pm-upd" ${dd}${dis}>Update</button>`:'';
    const pin=c.manageable&&x.installed&&(x.digest||x.pin)?`<button class="chipbtn pm-pin" data-pin="${x.pin?'0':'1'}" ${dd}${dis}>${x.pin?'Unpin':'Pin'}</button>`:'';
    return `<td data-label="${esc(c.label)}"><div style="display:flex;gap:.3rem;flex-wrap:wrap;align-items:center">${inst}${fit}${pol}${btn}${tog}${upd}${pin}</div></td>`}
  return `<td data-label="${esc(c.label)}"><div style="display:flex;gap:.3rem;flex-wrap:wrap;align-items:center">${inst}${fit}${btn}</div></td>`;
}
/* one cafe PC column header: state, folder, own set or group, pending restart, own-set / back-to-group buttons */
function pmPcHead(c){
  const st=!c.online?'offline':c.busy?'busy: '+(c.busy_reason||''):'idle';
  const lim=c.limit_bytes?' · fit ≤ '+(c.limit_bytes/1e9).toFixed(2)+' GB':'';
  const fol=c.follows==='own'?'own set':c.follows==='returning'?'returning to cafe-'+(c.group||'?'):c.follows==='group'?'follows cafe-'+(c.group||'?')+(String(c.group_source||'').startsWith('last seen')?' ('+c.group_source+')':''):'set unknown';
  const rs=c.restart||null,pend=c.applies_at_restart?`<span class="sub" style="color:var(--warning)" title="${esc(rs?(rs.state||'')+': '+(rs.reason||''):'the PC picks its folder when its node restarts')}">${c.retiring?'returning to group ':''}(applies at next restart)${rs&&rs.state?' '+esc(rs.state):''}</span>`:(c.retiring?'<span class="sub" style="color:var(--warning)">old folder being deleted</span>':'');
  const old=c.site_supports===false&&c.note?`<span class="sub" style="color:var(--warning)">${esc(c.note)}</span>`:'';
  const dis=pmCanManage()?'':' disabled title="'+esc(PM&&PM.manage_note||'view-only')+'"';
  const btn=c.can_own?`<button class="chipbtn pm-pc" data-mode="own" data-pc="${esc(c.pc)}" data-group="${esc(c.group||'')}" data-cancel="${c.retiring?'1':''}"${dis}>${c.retiring?'Cancel return':'Own model set'}</button>`
           :c.can_group?`<button class="chipbtn pm-pc" data-mode="group" data-pc="${esc(c.pc)}" data-group="${esc(c.group||'')}"${dis}>Back to group</button>`:'';
  return `<span class="sub">${esc(st)}</span><span class="sub">${c.vram_mb?Math.round(c.vram_mb/1024)+' GB':'VRAM ?'}${esc(lim)}</span><span class="sub">${esc(fol)} · uses ${esc(c.folder||'?')}</span>${pend}${old}${btn?'<div style="margin-top:.2rem">'+btn+'</div>':''}`;
}
function renderPlacement(){
  const m=PM;if(!m)return;
  const cols=m.columns||[],q=($('#psearch').value||'').toLowerCase(),oi=$('#pinst').checked,ou=$('#punsloth').checked;
  const rows=(m.rows||[]).filter(r=>(!q||r.model.toLowerCase().includes(q))&&(!oi||Object.values(r.cells).some(c=>c.installed))&&(!ou||r.unsloth));
  setHTML($('#pt thead'),'<tr><th>Model</th><th class="r">Size</th><th>Quant</th>'+cols.map(c=>`<th title="${esc([c.kind,c.pcs,c.gpu,c.vram_mb?Math.round(c.vram_mb/1024)+' GB VRAM':'VRAM unknown',c.limit_reason,c.models_path?'runs from '+c.models_path:'',c.note].filter(Boolean).join(' · '))}">${esc(c.label)}${c.kind==='llama_server'?'<span class="sub">read-only</span>':c.kind==='cafe'?'<span class="sub">cafe</span>':''}${c.kind==='cafe_pc'?pmPcHead(c):(c.online?'':'<span class="sub">offline</span>')}${(c.shared_with||[]).length?'<span class="sub" title="one model store: actions apply to the whole machine">machine '+esc(c.machine)+'</span>':''}</th>`).join('')+'</tr>');
  setHTML($('#pt tbody'),rows.map(r=>`<tr><td data-label="Model">${modelBadge(r.model)}${r.unsloth?' <span class="pill p-vio">Unsloth</span>':''}${r.in_main_store?' <span class="pill p-dim" title="in the cafe NAS main store">NAS</span>':''}${r.in_catalogue?' <span class="pill p-dim" title="in fleet/models.txt: fleet-sync pulls it where enabled">catalogue</span>':''}${Object.values(r.cells).filter(x=>x.update_available&&!x.pin).length>1&&pmCanManage()?` <button class="chipbtn pm-updall" data-model="${esc(r.model)}">Update all</button>`:''}</td><td class="r num" data-label="Size">${r.size_gb==null?'—':r.size_gb+' GB'}</td><td data-label="Quant">${esc(r.quant||'—')}</td>${cols.map(c=>pmCell(r,c)).join('')}</tr>`).join('')||`<tr><td colspan="${3+cols.length}" class="empty">No models match.</td></tr>`);
  const s=m.site||{};
  setText($('#pnote'),`${rows.length} model(s) · cafe inventory ${s.inventory_at?new Date(s.inventory_at*1000).toLocaleTimeString():'not received yet'}${s.pending_list?' (refresh requested)':''}${s.free_gb!=null?' · NAS free '+s.free_gb+' GB':''}`);
  setText($('#pmanage'),pmCanManage()?'Home machines: the dashboard is the source of truth. Remove also disables the model on that machine (fleet-sync will not pull it back); Install re-enables it. Enable / Disable change the policy only. Update re-pulls the same tag; Pin freezes the installed digest (sync and Update skip it). vulcan-g0 and vulcan-g1 share one store: actions apply once to machine vulcan. '+(m.latest_checked_at?'Last update check '+new Date(m.latest_checked_at*1000).toLocaleString()+'. ':'No update check yet. ')+'Install pulls on that host (cafe groups: pulled into the NAS main store if missing, then linked into the profile; the PCs see it within seconds). A cafe PC column is managed once it has its own model set; changing its set applies at its next restart, done for you when it is idle. Fit is reported by the server from fleet VRAM evidence.':'View-only: '+(PUBLIC_VIEW?'model changes are not available on the public dashboard.':(m.manage_note||'not allowed from here')));
  setHTML($('#pjobs'),(m.jobs||[]).slice().reverse().map(j=>{const pct=j.total?Math.round(100*(j.completed||0)/j.total)+'%':'';const cls=j.state==='done'?'p-ok':j.state==='failed'?'p-bad':'p-warn';
    return `<div style="margin:.2rem 0"><span class="pill ${cls}">${esc(j.state)}</span> ${esc(j.action)} ${esc(j.model)} on ${esc(j.target)} <span class="muted">${esc(j.status||'')} ${pct}${j.error?' · '+esc(j.error):''}</span></div>`}).join(''));
}
const FLEET_CSRF='__FLEET_CSRF__';
async function pmPost(url,body){const r=await fetch(url,{method:'POST',headers:{'content-type':'application/json','x-fleet-csrf':FLEET_CSRF},body:JSON.stringify(body)});return [r,await r.json().catch(()=>({}))]}
$('#placement').addEventListener('toggle',()=>{if($('#placement').open)loadPlacement()});
$('#prefresh').onclick=loadPlacement;
$('#pcheckupd').onclick=async()=>{if(!pmCanManage())return;const [r,j]=await pmPost('/gpu/models/check-updates',{});setText($('#pnote'),r.ok?'Checking the registries for newer digests…':'Not started: '+(j.error||'HTTP '+r.status));setTimeout(loadPlacement,1500)};['#psearch','#pinst','#punsloth'].forEach(s=>$(s).addEventListener('input',renderPlacement));
$('#pt').addEventListener('click',async ev=>{
  const p=ev.target.closest('.pm-pc');
  if(p){if(p.disabled||!pmCanManage())return;const d=p.dataset,body={pc:d.pc,mode:d.mode};
    if(d.mode==='own'&&!d.cancel&&!window.confirm(`Give ${d.pc} its own model set?\n\nIt starts as a copy of cafe-${d.group} (hardlinks, no extra space). Installs and removes on ${d.pc} then change only this PC. It applies when the PC's node restarts: the site re-runs it once it is idle (no customer, no request).`))return;
    if(d.mode==='group'){if(!window.confirm(`Put ${d.pc} back on its group cafe-${d.group}?\n\nThe PC keeps its own set until its node is re-run (done when it is idle), then its own folder (profiles/pc-${d.pc}: manifests and blob links; the NAS main store is never touched) is deleted. That deletion cannot be undone; until the re-run you can cancel.`))return;body.confirm=true}
    p.disabled=true;const [r,j]=await pmPost('/gpu/models/pc-profile',body);
    setText($('#pnote'),r.ok?(j.already?j.note:`${d.mode==='own'?'Own model set':'Back to group'} for ${d.pc} started: ${j.note||''}`):'Not started: '+(j.error||'HTTP '+r.status));
    loadPlacement();return}
  const pol=ev.target.closest('.pm-pol,.pm-upd,.pm-pin,.pm-updall');
  if(pol){if(pol.disabled||!pmCanManage())return;const d=pol.dataset;let r,j;
    if(pol.classList.contains('pm-pol')){const on=d.on==='1',body={host:d.col,model:d.model,enabled:on};
      if(!on){if(!window.confirm(`Disable ${d.model} on ${d.col}?\n\nRouting stops using it there and fleet-sync will not pull it. ${d.inst?'It stays on disk (Remove deletes it).':''}`))return;body.confirm=true}
      pol.disabled=true;[r,j]=await pmPost('/gpu/models/policy',body);setText($('#pnote'),r.ok?`${d.model} on ${j.machine||d.col}: ${j.note}`:'Not changed: '+(j.error||'HTTP '+r.status))}
    else if(pol.classList.contains('pm-upd')){pol.disabled=true;[r,j]=await pmPost('/gpu/models/update',{host:d.col,model:d.model});setText($('#pnote'),r.ok?`Update of ${d.model} on ${d.col} started.`:'Not updated: '+(j.error||'HTTP '+r.status))}
    else if(pol.classList.contains('pm-updall')){if(!window.confirm(`Re-pull ${d.model} on every home machine that has it (pinned machines are skipped)?`))return;pol.disabled=true;[r,j]=await pmPost('/gpu/models/update',{model:d.model,all:true});
      setText($('#pnote'),r.ok?`Update of ${d.model} started on ${(j.jobs||[]).length} machine(s)`+((j.skipped||[]).length?'; skipped: '+j.skipped.map(x=>x.machine+' ('+x.why+')').join(', '):''):'Not updated: '+(j.error||'HTTP '+r.status))}
    else{const p=d.pin==='1';if(!window.confirm(p?`Pin ${d.model} on ${d.col} at its installed digest?\n\nfleet-sync and Update will not change it there until you unpin.`:`Unpin ${d.model} on ${d.col}?`))return;
      pol.disabled=true;[r,j]=await pmPost('/gpu/models/pin',{host:d.col,model:d.model,pin:p});setText($('#pnote'),r.ok?`${d.model} on ${j.machine}: ${p?'pinned at '+j.pin:'unpinned'}`:'Not changed: '+(j.error||'HTTP '+r.status))}
    loadPlacement();return}
  const b=ev.target.closest('.pm-act');if(!b||b.disabled||!pmCanManage())return;
  const d=b.dataset,key=d.kind==='cafe'?'group':d.kind==='cafe_pc'?'pc':'host',body={[key]:d.kind==='cafe_pc'?d.col.replace(/^pc-/,''):d.col,model:d.model};
  if(d.act==='install'){
    if(d.fits==='0'&&!window.confirm(`${d.model} does not fit ${d.col} by the VRAM rule. Install anyway?`))return;
    if(d.fits==='0')body.force=true;
    b.disabled=true;const [r,j]=await pmPost('/gpu/models/install',body);
    setText($('#pnote'),r.ok?(j.already?j.note:`Install of ${d.model} on ${d.col} started.`+(j.policy&&j.policy.changed?' Re-enabled on this machine.':'')):'Not started: '+(j.error||'HTTP '+r.status));
  }else{
    if(!window.confirm(`Remove ${d.model} from ${d.col}?\n\nThis deletes the model from that ${d.kind==='cafe'?'cafe profile store (the PCs lose it within seconds)':d.kind==='cafe_pc'?'PC\'s own model set (it loses it within seconds)':'machine and disables it there, so fleet-sync does not pull it back (Install or Enable undoes the policy)'} and cannot be undone.`))return;
    body.confirm=true;b.disabled=true;let [r,j]=await pmPost('/gpu/models/remove',body);
    if(r.status===409&&j.can_override){
      const msg=`${d.model} is named in ${j.hermes_ref_count||(j.hermes_refs||[]).length} Hermes config file(s), e.g.\n${(j.hermes_refs||[]).slice(0,5).join('\n')}\n\nStill installed on: ${(j.still_installed_on||[]).join(', ')||'nothing else'}.\n\nRemove anyway?`;
      if(window.confirm(msg)){body.override=true;[r,j]=await pmPost('/gpu/models/remove',body)}else{b.disabled=false;return}
    }
    setText($('#pnote'),r.ok?`Remove of ${d.model} on ${d.col} started.`:'Not removed: '+(j.error||'HTTP '+r.status));
  }
  loadPlacement();
});

/* ---------- settings tab: GET /gpu/settings, POST /gpu/settings/<id> (LAN only; fleet_settings.py) ---------- */
let SET=null;
function setCan(){return SET&&SET.can_manage&&!PUBLIC_VIEW}
async function setPost(id,body){const r=await fetch('/gpu/settings/'+encodeURIComponent(id),{method:'POST',headers:{'content-type':'application/json','x-fleet-csrf':FLEET_CSRF},body:JSON.stringify(body)});return [r,await r.json().catch(()=>({}))]}

/* ---------- fleet settings ---------- */
let SW={step:0,wizard:null,overview:null,disks:null,jobs:null,pins:[],placement:null,nasTargets:[],gpuToggles:[],gpuDefaults:[],nasAuto:null,nasModels:[],showAllModels:false,filterSource:'all',filterState:'all',liveJobs:[],liveActive:0,livePoll:null,liveLastFetch:0,liveErrors:0};
async function swJSON(url,opt){const r=await fetch(url,opt);return [r,await r.json().catch(()=>({}))]}
async function swRead(r,fallback){if(r.ok)return await r.json();const j=await r.json().catch(()=>({}));SW.readError=SW.readError||(j.error||'HTTP '+r.status);return fallback}
function swJobKindLabel(kind){const k=String(kind||'').toLowerCase();if(k==='push')return 'Model Push';if(k==='update')return 'NAS Pull';if(k==='install')return 'Model Install';if(k==='fleet_update'||k==='fleet-update')return 'Fleet Update';if(k==='pull')return 'NAS Pull';return (kind||'Job').replace(/[_-]+/g,' ').replace(/\b\w/g,c=>c.toUpperCase())}
function swJobBadgeClass(state){return state==='done'?'p-ok':state==='failed'?'p-bad':state==='running'?'p-info':'p-dim'}
function swJobRow(j){
  const state=String(j.state||'queued');
  const rawProg=Number(j.progress);
  const prog=Number.isFinite(rawProg)?Math.max(0,Math.min(100,rawProg)):0;
  const reported=!!j.progress_reported&&Number.isFinite(rawProg);
  const active=state==='queued'||state==='running';
  const elapsed=(j.elapsed_s===null||j.elapsed_s===undefined)?'—':(Number(j.elapsed_s).toFixed(1)+'s');
  const target=j.target?esc(String(j.target)):'';
  const models=Array.isArray(j.models)&&j.models.length?esc(j.models.join(', ')):(j.model?esc(String(j.model)):'');
  const lines=Array.isArray(j.log_tail)?j.log_tail:[];
  const latest=lines.length?lines[lines.length-1]:null;
  const logText=lines.map(x=>`[${x&&x.ts?new Date(Number(x.ts)*1000).toLocaleTimeString():'?'}] ${String((x&&x.line)||'')}`).join('\n');
  const bar=reported?`<progress value="${Math.max(0,Math.min(100,prog))}" max="100" style="width:100%"></progress><small>${Math.round(prog)}% · ${esc(String(j.kind)==='update'?'of models processed':String(j.result&&j.result.work||'worker progress'))}</small>`:(active?`<small class="muted">${state==='queued'?'Queued for the NAS worker.':'Active. Heartbeat and Ollama output stream below.'}</small>`:`<div class="muted" style="font-size:.72rem">No progress was reported.</div>`);
  return `<div class="sw-gpu"><div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap"><span class="pill p-info">${esc(swJobKindLabel(j.kind))}</span>${target?`<span class="pill p-dim">${target}</span>`:''}<span class="pill ${swJobBadgeClass(state)}">${esc(state)}</span><span class="muted" style="font-size:.72rem">elapsed ${esc(elapsed)}</span></div>${models?`<div class="muted" style="font-size:.75rem;margin-top:6px">Models: ${models}</div>`:''}<div style="margin-top:8px">${bar}</div>${latest?`<div class="muted" style="font-size:.75rem;margin-top:8px;overflow-wrap:anywhere"><b>Latest:</b> ${esc(String(latest.line||''))}</div>`:''}${j.error?`<div class="sw-warning" style="margin-top:8px">${esc(String(j.error))}</div>`:''}<details style="margin-top:8px"><summary class="muted" style="cursor:pointer;font-size:.75rem">Recent Ollama output (${lines.length})</summary><pre class="sw-joblog">${esc(logText||'No log lines yet.')}</pre></details></div>`}

function swLivePanel(){
  const jobs=Array.isArray(SW.liveJobs)?SW.liveJobs:[];
  const active=Number(SW.liveActive||0);
  if(!jobs.length)return `<div id="sw-live-jobs" class="sw-gpu" style="margin:18px 0 0"><div style="display:flex;justify-content:space-between;gap:10px;align-items:center;flex-wrap:wrap"><b>NAS activity</b><span class="pill p-dim">No jobs yet</span></div><div class="muted" style="font-size:.75rem;margin-top:6px">Updates, skips, retries and push jobs appear here.</div></div>`;
  return `<div id="sw-live-jobs" style="margin:18px 0 0"><div style="display:flex;justify-content:space-between;gap:10px;align-items:center;flex-wrap:wrap;margin-bottom:10px"><div><b>NAS activity</b><div class="muted" style="font-size:.75rem">${active>0?'Live output refreshes every 2.5 seconds.':'Showing the latest jobs.'}</div></div><span class="pill ${active>0?'p-info':'p-dim'}">${active} active</span></div><div class="sw-grid">${jobs.slice(0,8).map(swJobRow).join('')}</div></div>`}

function swStopLivePoll(){if(SW.livePoll){clearTimeout(SW.livePoll);SW.livePoll=null}}
async function swPollLiveJobs(){if(tab!=='settings'){swStopLivePoll();return}
  try{
    const [a,b]=await Promise.all([fetch('/gpu/settings/jobs/live',{cache:'no-store'}),fetch('/gpu/models/jobs',{cache:'no-store'})]);
    if(a.status===401||a.status===403){swStopLivePoll();return}
    if(!a.ok)throw new Error('NAS job status HTTP '+a.status)
    SW.liveErrors=0;
    const aj=await a.json().catch(()=>({jobs:[],active_count:0}));
    const bj=await b.json().catch(()=>({jobs:[]}));
    const nas=Array.isArray(aj.jobs)?aj.jobs:[];
    const modelJobs=(Array.isArray(bj.jobs)?bj.jobs:Array.isArray(bj)?bj:[]).map(j=>Object.assign({kind:j.kind||j.type||'install',progress_reported:(j.progress_reported!==undefined?!!j.progress_reported:(Number(j.progress)||0)>0||j.state==='done'),elapsed_s:(j.elapsed_s!==undefined?j.elapsed_s:null),log_tail:Array.isArray(j.log_tail)?j.log_tail:[]},j));
    // Prefer NAS endpoint's job objects; merge model jobs by id if present.
    const seen=new Set(nas.map(j=>String(j.id||'')));
    const merged=[...nas,...modelJobs.filter(j=>!seen.has(String(j.id||'')))];
    merged.sort((x,y)=>Number(y.updated_at||y.created_at||0)-Number(x.updated_at||x.created_at||0));
    SW.liveJobs=merged;SW.jobs={jobs:nas};SW.liveActive=Number(aj.active_count||nas.filter(j=>j.state==='queued'||j.state==='running').length||0);
    // If model jobs have active ones, keep polling.
    const modelActive=modelJobs.some(j=>j.state==='queued'||j.state==='running');
    SW.liveLastFetch=Date.now();
    const panel=document.getElementById('sw-live-jobs');
    if(panel){const wrap=document.createElement('div');wrap.innerHTML=swLivePanel();panel.replaceWith(wrap.firstElementChild)}
    else if(tab==='settings'){/* rendered on next renderSettings */}
    if((SW.liveActive>0||modelActive)&&tab==='settings'){swStopLivePoll();SW.livePoll=setTimeout(swPollLiveJobs,2500)}
    else {swStopLivePoll()}
  }catch(e){SW.liveErrors=Number(SW.liveErrors||0)+1;if(SW.liveErrors>=5){swStopLivePoll();setText($('#setnote'),'Live job progress unavailable: '+String(e&&e.message||e));return}if(tab==='settings'){swStopLivePoll();SW.livePoll=setTimeout(swPollLiveJobs,2500)}}
}
function swStartLivePoll(){SW.liveErrors=0;swStopLivePoll();if(tab==='settings')swPollLiveJobs()}

async function loadSettings(){
  try{
    const [a,b,c,d,e,f,g,h,i,j,k]=await Promise.all([fetch('/gpu/settings',{cache:'no-store'}),fetch('/gpu/settings/wizard',{cache:'no-store'}),fetch('/gpu/settings/models/overview',{cache:'no-store'}),fetch('/gpu/settings/fs/disks',{cache:'no-store'}),fetch('/gpu/settings/nas/jobs',{cache:'no-store'}),fetch('/gpu/settings/pins',{cache:'no-store'}),fetch('/fleet/placement/settings',{cache:'no-store'}),fetch('/gpu/settings/nas/targets',{cache:'no-store'}),fetch('/gpu/settings/gpu-models',{cache:'no-store'}),fetch('/gpu/settings/nas/autoupdate',{cache:'no-store'}),fetch('/gpu/settings/gpu-defaults',{cache:'no-store'})]);
    if(!a.ok)throw new Error('HTTP '+a.status);SET=await a.json();SW.readError=null;SW.wizard=await swRead(b,{settings:{},credentials:{},credential_targets:[],nas_configured:false,routing_live:'not collected'});SW.overview=await swRead(c,{devices:[],source:'not collected'});SW.disks=await swRead(d,{disks:[]});SW.jobs=await swRead(e,{jobs:[]});SW.pins=(await swRead(f,{pins:[]})).pins||[];SW.placement=g.ok?await g.json():null;SW.nasTargets=(await swRead(h,{targets:[]})).targets||[];SW.gpuToggles=(await swRead(i,{toggles:[]})).toggles||[];SW.gpuDefaults=(await swRead(k,{cards:[]})).cards||[];SW.nasAuto=await swRead(j,{enabled:false,interval:'24h',auto_push:false,last_run_at:'never',last_status:'not collected',last_error:null,next_run_at:null,recent_runs:[]});
  }catch(e){setText($('#setnote'),'Settings unavailable: '+e.message);return}
  renderSettings(); swStartLivePoll(); swLoadNasCatalog();
}
async function swLoadNasCatalog(){try{const r=await fetch('/gpu/settings/nas/catalog',{cache:'no-store'});const j=await r.json().catch(()=>({}));if(!r.ok)throw Error(j.error||('HTTP '+r.status));SW.nasModels=Array.isArray(j.models)?j.models:[];SW.nasError=j.error||null;const section=$('#sw-nas-section');if(section)section.outerHTML=swNasSimple();const count=$('#sw-nas-count');if(count){count.className='pill '+(SW.nasError?'p-bad':'p-dim');count.textContent=SW.nasError?'NAS catalog unavailable':((SW.nasModels||[]).length+' NAS models')}}catch(e){SW.nasError=String(e.message||e);const section=$('#sw-nas-section');if(section)section.outerHTML=swNasSimple();setText($('#setnote'),'NAS catalogue: '+SW.nasError)}}
function swDis(){return setCan()?'':' disabled'}
function swOpts(vals,cur){const chosen=new Set(Array.isArray(cur)?cur.map(String):[String(cur)]);return vals.map(x=>`<option value="${esc(x)}"${chosen.has(String(x))?' selected':''}>${esc(x)}</option>`).join('')}
function swKnownModels(){const s=new Set(),raw=((SET.settings||[]).find(x=>x.id==='models_txt')||{}).value,cat=Array.isArray(raw)?raw:[],devices=Array.isArray(SW.overview.devices)?SW.overview.devices:[];cat.forEach(x=>s.add(x));for(const d of devices)if(Array.isArray(d.installed_models))d.installed_models.forEach(x=>{if(x&&typeof x==='object')s.add(x.name||x.model)});return [...s].filter(Boolean).sort()}
function swField(label,help,control){return `<div class="sw-field"><label>${label}</label>${control}<div class="sw-help">${help}</div></div>`}
function swStorage(){const w=SW.wizard.settings||{},disks=SW.disks.disks||[],sel=new Set(w.mount_disks||[]),cur=String(w.models_root||'/mnt');const roots=['/mnt','/media','/home'];const presets=[];for(const r of roots)presets.push(r);for(const x of disks){const t=x&&x.mount&&x.mount.target?String(x.mount.target):'';if(t&&t.startsWith('/')&&!presets.includes(t))presets.push(t)}if(cur&&!presets.includes(cur))presets.push(cur);const presetOpts=presets.map(p=>`<option value="${esc(p)}"${p===cur?' selected':''}>${esc(p)}</option>`).join('');return `<h3>1. Storage</h3>
  ${swField('Local models root','Choose a detected mount or allowed root, or use Browse. The path is validated server-side.',`<div class="toolbar" style="gap:8px;flex-wrap:wrap"><code id="sw-root" data-path="${esc(cur)}" style="padding:8px 10px;min-width:min(320px,70vw);display:inline-block">${esc(cur)}</code><select class="in" id="sw-root-preset"${swDis()}>${presetOpts}</select><button class="chipbtn" data-sw="browse"${swDis()}>Browse</button></div>`)}
  ${swField('Disks and partitions to use at mount time','This records the selection only; the dashboard never mounts or formats a disk.',`<div class="sw-checks">${disks.map(x=>`<label><input type="checkbox" class="sw-disk sw-switch" value="${esc(x.path||'')}"${sel.has(x.path)?' checked':''}${swDis()}><span><b>${esc(x.label||x.name||x.path)}</b> · ${esc(x.fstype||'unformatted')} · ${x.size?Math.round(x.size/1e9)+' GB':'size not collected'}<br><small>${esc(x.path||'')} ${x.mount&&x.mount.target?'mounted at '+esc(x.mount.target):'not mounted'}</small></span></label>`).join('')||'<span class="muted">No disk telemetry collected.</span>'}</div>`)}
  <button class="btn" data-sw="save-storage"${swDis()}>Save storage</button>`}
function swCredentials(){const W=SW.wizard,targets=W.credential_targets||[],creds=W.credentials||{},target=targets[0]||'nas',users=[...new Set(['fleet','ollama','admin',...Object.values(creds).map(x=>x.username).filter(Boolean)])];return `<h3>2. Credentials</h3>
  ${swField('Target','NAS hub or a configured fleet host.',`<select class="in" id="sw-cred-target"${swDis()}>${swOpts(targets,target)}</select>`)}
  ${swField('Connection method','SSH is used for model stores; SMB is available when the target exposes it.',`<select class="in" id="sw-cred-method"${swDis()}>${swOpts(['ssh','smb'],'ssh')}</select>`)}
  ${swField('Username','Choose a deployment account. Existing saved usernames are offered without exposing secrets.',`<select class="in" id="sw-cred-user"${swDis()}>${swOpts(users,(creds[target]||{}).username||users[0])}</select>`)}
  ${swField('Password','Stored only when Save is pressed, in a mode-0600 state file. It is never returned by the API.',`<div class="toolbar"><input class="in" type="password" id="sw-cred-pass" autocomplete="new-password"${swDis()}></div>`)}
  <div class="toolbar"><button class="btn" data-sw="test-creds"${swDis()}>Test connection</button><button class="btn" data-sw="save-creds"${swDis()}>Save credentials</button></div>`}
function swModelSource(name){const n=String(name||'').toLowerCase();if(n==='strata'||n.startsWith('strata:')||n.startsWith('strata/'))return {source_kind:'strata',source_label:'Strata',is_cloud:false};if(n.includes('unsloth'))return {source_kind:'unsloth',source_label:'Unsloth',is_cloud:false};return {source_kind:'ollama',source_label:'Ollama',is_cloud:n.includes(':cloud')}}
function swSourceBadge(meta){const k=(meta&&meta.source_kind)||'ollama',lab=(meta&&meta.source_label)||(k==='strata'?'Strata':k==='unsloth'?'Unsloth':'Ollama');const cls=k==='strata'?'p-vio':k==='unsloth'?'p-warn':'p-info';return `<span class="pill ${cls}">${esc(lab)}</span>${meta&&meta.is_cloud?'<span class="pill p-info">Cloud</span>':''}`}
function swKnownModelRows(){const by={};const add=(name,meta)=>{const n=String(name||'').trim();if(!n)return;const m=Object.assign({name:n},swModelSource(n),meta||{});by[n]=Object.assign(by[n]||{name:n},m,{name:n})};const cat=((SET.settings||[]).find(x=>x.id==='models_txt')||{}).value||[];cat.forEach(n=>add(n,{}));(Array.isArray(SW.nasModels)?SW.nasModels:[]).forEach(n=>add(n,{}));(Array.isArray(SW.overview&&SW.overview.catalog_models)?SW.overview.catalog_models:[]).forEach(m=>add(m.name||m.model,m));(Array.isArray(SW.overview&&SW.overview.devices)?SW.overview.devices:[]).forEach(d=>(Array.isArray(d.installed_models)?d.installed_models:[]).forEach(m=>add(m.name||m.model,m)));return Object.values(by).sort((a,b)=>String(a.source_kind).localeCompare(String(b.source_kind))||String(a.name).localeCompare(String(b.name)))}
function swGpuDefault(g){const c=(SW.gpuDefaults||[]).find(x=>x.host===g.device&&Number(x.gpu)===Number(g.gpu_index));if(!c)return `<div class="sw-warning">Default model information not collected.</div>`;const current=Array.isArray(c.current)?c.current:[],rec=c.recommended||{},models=Array.isArray(rec.models)?rec.models:[],fits=Array.isArray(c.options)?c.options:[],installed=Array.isArray(c.installed)?c.installed:[],choices=[...fits,...installed.filter(x=>!fits.includes(x))],last=c.last_change&&c.last_change!=='never'?new Date(Number(c.last_change.ts)*1000).toLocaleString():'never';return `<div style="margin-top:12px;padding:10px;border:1px solid var(--line);border-radius:8px"><b>Default loaded model</b><div>Current: ${esc(current.join(', ')||'none')}</div><div class="muted">Recommended: ${esc(models.join(', ')||'none')} — ${esc(rec.reason||'not collected')}</div><div class="toolbar" style="gap:8px;flex-wrap:wrap;margin-top:8px"><button class="chipbtn" data-sw="gpu-default-apply" data-host="${esc(g.device)}" data-gpu="${esc(g.gpu_index)}"${swDis()}>Apply recommended</button><select class="in" data-sw="gpu-default-pick" data-host="${esc(g.device)}" data-gpu="${esc(g.gpu_index)}" aria-label="Default loaded model"${swDis()}>${current.length>1?'<option value="" selected disabled>Choose a replacement</option>':''}<option value=""${current.length===0?' selected':''}>None (clear)</option>${swOpts(choices,current.length===1?current[0]:'')}</select></div><small class="muted">Last change: ${esc(last)} · models outside Recommended may need CPU offload.</small></div>`}
function swModels(){const known=swKnownModelRows(),cat=((SET.settings||[]).find(x=>x.id==='models_txt')||{}).value||[],hm=((SET.settings||[]).find(x=>x.id==='host_models')||{}).value||{},pins=Array.isArray(SW.pins)?SW.pins:[],toggles=Array.isArray(SW.gpuToggles)?SW.gpuToggles:[],devices=Array.isArray(SW.overview.devices)?SW.overview.devices:[];const active=(h,g,m)=>pins.find(x=>x.host===h&&Number(x.gpu)===Number(g)&&x.model===m);const toggleOn=(h,g,m)=>{const t=toggles.find(x=>x.host===h&&Number(x.gpu)===Number(g)&&x.model===m);return t?t.enabled:false};const counts={all:known.length,strata:0,ollama:0,unsloth:0};known.forEach(m=>{if(counts[m.source_kind]!=null)counts[m.source_kind]++});const srcPill=(id,label)=>`<button class="chipbtn${SW.filterSource===id?' active':''} " data-sw="filter-source" data-value="${id}"${SW.filterSource===id?' aria-pressed="true"':' aria-pressed="false"'}>${label} (${counts[id]??0})</button>`;const statePill=(id,label)=>`<button class="chipbtn${SW.filterState===id?' active':''}" data-sw="filter-state" data-value="${id}"${SW.filterState===id?' aria-pressed="true"':' aria-pressed="false"'}>${label}</button>`;const catalogGrouped=['strata','ollama','unsloth'].map(kind=>{const rows=known.filter(m=>m.source_kind===kind);if(!rows.length)return '';return `<div style="margin:8px 0"><div class="muted" style="font-size:.72rem;margin-bottom:6px">${esc(kind==='strata'?'Strata':kind==='unsloth'?'Unsloth':'Ollama')}</div><div class="sw-checks">${rows.map(m=>`<label><input type="checkbox" class="sw-catalog-model" value="${esc(m.name)}"${cat.includes(m.name)?' checked':''}${swDis()}> <span>${esc(m.name)} ${swSourceBadge(m)}</span></label>`).join('')}</div></div>`}).join('');
  const sourceCallout=`<div class="sw-gpu" style="margin:10px 0 14px"><b>Model sources: benefits & trade-offs</b><div class="sw-grid" style="margin-top:10px"><div><div style="margin-bottom:6px">${swSourceBadge({source_kind:'strata',source_label:'Strata'})}</div><div class="muted" style="font-size:.78rem"><b>Benefit:</b> Fleet-curated/custom Strata upstream model tag (configured via <code>STRATA_UPSTREAM</code> / <code>STRATA_OLLAMA_TAG</code>, e.g. <code>strata:latest</code>) served by the dedicated Strata engine rather than standard Ollama pulls.</div><div class="muted" style="font-size:.78rem;margin-top:6px"><b>Trade-off:</b> Prompt cap and idle unload live in the Strata server config (read-only in this front).</div></div><div><div style="margin-bottom:6px">${swSourceBadge({source_kind:'unsloth',source_label:'Unsloth'})}</div><div class="muted" style="font-size:.78rem"><b>Benefit:</b> Dynamic-quant GGUF builds (<code>hf.co/unsloth/...</code> and <code>unsloth/...</code>, plus read-only llama-server backends where present) designed to pack stronger model quality into tighter GPU VRAM footprints.</div><div class="muted" style="font-size:.78rem;margin-top:6px"><b>Trade-off:</b> Larger tag names / GGUF-specific packaging; read-only on llama-server nodes.</div></div><div><div style="margin-bottom:6px">${swSourceBadge({source_kind:'ollama',source_label:'Ollama'})}</div><div class="muted" style="font-size:.78rem"><b>Benefit:</b> Official upstream Ollama registry models (standard tags, <code>legacy/*</code>, and <code>:cloud</code> stubs) with standard templates, simple fleet-sync / NAS hub pulls, and easy digest-verified updates.</div><div class="muted" style="font-size:.78rem;margin-top:6px"><b>Trade-off:</b> Standard quantizations may use more VRAM than dynamic-quant GGUFs, and <code>:cloud</code> stubs run on ollama.com rather than local GPU.</div></div></div></div>`;
  return `<h3>3. Models & GPUs</h3><button class="btn" data-sw="gpu-default-apply-all"${swDis()}>Apply all recommended</button><p class="sw-help">Measured values are passed through from fleet telemetry. Missing evidence is shown as “not collected”. A pin is accepted only when its measured model size and the sum of active pins fit fully in measured VRAM.</p>
  ${sourceCallout}
  <div class="toolbar" style="gap:8px;flex-wrap:wrap;margin:10px 0"><span class="muted" style="font-size:.72rem">Source</span>${srcPill('all','All')}${srcPill('strata','Strata')}${srcPill('ollama','Ollama')}${srcPill('unsloth','Unsloth')}</div>
  <div class="toolbar" style="gap:8px;flex-wrap:wrap;margin:0 0 14px"><span class="muted" style="font-size:.72rem">State</span>${statePill('all','All')}${statePill('installed','Installed')}${statePill('not_installed','Not installed')}${statePill('enabled','Enabled')}${statePill('pinned','Pinned')}</div>
  <div class="sw-grid">${devices.map(g=>{const total=Number(g.vram_total_mb),used=Number(g.vram_used_mb),pct=total>0&&used>=0?Math.min(100,100*used/total):0,ims=Array.isArray(g.installed_models)?g.installed_models:[],installedBy={};ims.forEach(m=>{installedBy[String(m.name||m.model)]=m});const rows=known.map(m=>{const inst=installedBy[m.name];const pin=active(g.device,g.gpu_index,m.name);const enabled=toggleOn(g.device,g.gpu_index,m.name);const fit=inst?(inst.fit===true?true:inst.fit===false?false:null):null;const installed=!!inst;return {model:m,inst,installed,pin,enabled,fit}}).filter(r=>{if(SW.filterSource!=='all'&&r.model.source_kind!==SW.filterSource)return false;if(SW.filterState==='installed'&&!r.installed)return false;if(SW.filterState==='not_installed'&&r.installed)return false;if(SW.filterState==='enabled'&&!r.enabled)return false;if(SW.filterState==='pinned'&&!r.pin)return false;return true});return `<div class="sw-gpu"><b>${esc(g.device)} · GPU ${esc(g.gpu_index)}</b><div class="muted">${esc(g.gpu_name)}</div><div class="sw-vram"><i style="width:${pct}%"></i></div><small>${total>0?Math.round(used)+' / '+Math.round(total)+' MB':'VRAM not collected'} · source: ${esc(g.source||'not collected')}</small>${swGpuDefault(g)}<div class="toolbar" style="gap:8px;margin-top:10px;flex-wrap:wrap"><button class="chipbtn" data-sw="gpu-bulk-apply-fit" data-host="${esc(g.device)}" data-gpu="${esc(g.gpu_index)}"${swDis()}>Apply fit models to PC</button><button class="chipbtn" data-sw="gpu-bulk-enable" data-host="${esc(g.device)}" data-gpu="${esc(g.gpu_index)}"${swDis()}>Enable all fitting</button><button class="chipbtn" data-sw="gpu-bulk-disable" data-host="${esc(g.device)}" data-gpu="${esc(g.gpu_index)}"${swDis()}>Disable all</button></div><div class="sw-checks" style="margin-top:10px">${rows.map(r=>{const n=r.model.name;const pin=r.pin;const fit=r.fit;return `<div style="display:flex;gap:8px;align-items:flex-start;padding:6px 0;border-bottom:1px solid var(--line)"><label style="display:flex;gap:8px;align-items:flex-start;flex:1"><input type="checkbox" class="sw-switch" data-sw="gpu-model-toggle" data-host="${esc(g.device)}" data-gpu="${esc(g.gpu_index)}" data-model="${esc(n)}"${r.enabled?' checked':''}${swDis()}><span><div>${esc(n)} ${swSourceBadge(r.model)}</div><div style="display:flex;gap:6px;flex-wrap:wrap;margin-top:4px"><span class="pill ${r.installed?'p-ok':'p-dim'}">${r.installed?'installed':'not installed'}</span><span class="pill ${fit===true?'p-ok':fit===false?'p-bad':'p-dim'}">${fit===true?'fits':fit===false?'spills':'not collected'}</span></div></span></label>${r.installed?`<label style="display:flex;gap:6px;align-items:center;font-size:.72rem"><input type="checkbox" data-sw="pin" data-host="${esc(g.device)}" data-gpu="${esc(g.gpu_index)}" data-model="${esc(n)}"${pin?' checked':''}${swDis()}>Pin</label><select class="in" data-sw="pin-kind" data-host="${esc(g.device)}" data-gpu="${esc(g.gpu_index)}" data-model="${esc(n)}"${swDis()} style="max-width:92px">${swOpts(['always','daily'],pin?pin.kind:'always')}</select>`:''}</div>`}).join('')||'<span class="muted">No models match the selected filters.</span>'}</div><div class="sw-warning" style="margin-top:10px">Pins that exceed measured VRAM are refused; CPU spill cannot be overridden.</div></div>`}).join('')||'<div class="muted">Device telemetry not collected.</div>'}</div>
  <h3 style="margin-top:20px">Canonical model set</h3>${swField('Models fleet-sync should carry','Choose from known fleet models. Grouped by Strata, Ollama, and Unsloth.',`<div>${catalogGrouped||'<span class="muted">No known models.</span>'}</div>`)}<button class="btn" data-sw="save-catalog"${swDis()}>Save model selection</button>
  <h3 style="margin-top:20px">Per-machine model policy</h3><div class="sw-grid">${Object.entries(hm.machines||{}).map(([machine,p])=>`<div class="sw-gpu" data-sw-machine="${esc(machine)}"><b>${esc(machine)}</b>${swField('Enabled models','Enabled models for this machine.',`<div class="sw-checks">${['strata','ollama','unsloth'].map(kind=>{const rows=known.filter(m=>m.source_kind===kind);if(!rows.length)return '';return `<div style="margin:6px 0"><div class="muted" style="font-size:.7rem">${esc(kind)}</div>${rows.map(m=>`<label style="display:flex;gap:8px;align-items:center"><input type="checkbox" class="sw-hm-enable" value="${esc(m.name)}"${(p.enable||[]).includes(m.name)||(p.enable||[]).includes('*')?' checked':''}${swDis()}> <span>${esc(m.name)} ${swSourceBadge(m)}</span></label>`).join('')}</div>`}).join('')}</div>`)}${swField('Disabled models','Disabled always wins.',`<div class="sw-checks">${['strata','ollama','unsloth'].map(kind=>{const rows=known.filter(m=>m.source_kind===kind);if(!rows.length)return '';return `<div style="margin:6px 0"><div class="muted" style="font-size:.7rem">${esc(kind)}</div>${rows.map(m=>`<label style="display:flex;gap:8px;align-items:center"><input type="checkbox" class="sw-hm-disable" value="${esc(m.name)}"${(p.disable||[]).includes(m.name)?' checked':''}${swDis()}> <span>${esc(m.name)} ${swSourceBadge(m)}</span></label>`).join('')}</div>`}).join('')}</div>`)}<button class="chipbtn" data-sw="save-machine"${swDis()}>Save machine policy</button></div>`).join('')||'<span class="muted">No per-machine policy configured.</span>'}</div>`}
function swNas(){const jobs=Array.isArray(SW.jobs.jobs)?SW.jobs.jobs:[],targets=(Array.isArray(SW.nasTargets)?SW.nasTargets:[]).map(x=>x.id),known=swKnownModelRows(),auto=SW.nasAuto||{enabled:false,interval:'24h',auto_push:false,last_run_at:'never',last_status:'not collected',next_run_at:null};const lastRun=(auto.last_run_at===null||auto.last_run_at===undefined||auto.last_run_at==='never')?'never':new Date(Number(auto.last_run_at)*1000).toLocaleString();const lastStatus=(auto.last_status===null||auto.last_status===undefined||auto.last_status==='')?'not collected':auto.last_status;const nextRun=(!auto.enabled||auto.next_run_at===null||auto.next_run_at===undefined)?'disabled':new Date(Number(auto.next_run_at)*1000).toLocaleString();const modelChecks=known.map(m=>`<label style="display:flex;gap:8px;align-items:center"><input type="checkbox" class="sw-nas-model sw-switch" value="${esc(m.name)}"${swDis()}> <span>${esc(m.name)} ${swSourceBadge(m)}</span></label>`).join('')||'<span class="muted">No known models.</span>';return `<h3>4. NAS model controls</h3>${SW.wizard.nas_configured?'':'<div class="sw-warning">NAS not configured. Save NAS credentials and configure FLEET_MODEL_HUB before running model jobs.</div>'}
  ${swField('Update models on NAS','Pull the configured model catalogue to the hub. Existing models are never deleted.',`<button class="btn" data-sw="nas-update"${swDis()}>Update models on NAS</button>`)}
  <div class="sw-gpu" style="margin:10px 0"><b>Auto-update models through NAS</b><div class="muted" style="font-size:.78rem;margin:6px 0 10px">Runs a NAS hub update on a schedule. Optional push-after-update queues follow-up work after the hub refresh.</div>
    <div style="display:flex;gap:14px;flex-wrap:wrap;align-items:end">
      <label style="display:flex;gap:8px;align-items:center"><input type="checkbox" class="sw-switch" id="sw-nas-auto-enabled"${auto.enabled?' checked':''}${swDis()}> Enabled</label>
      ${swField('Cadence','How often the scheduled NAS update runs.',`<select class="in" id="sw-nas-auto-interval"${swDis()}>${swOpts(['6h','12h','24h','7d'],auto.interval||'24h')}</select>`)}
      <label style="display:flex;gap:8px;align-items:center"><input type="checkbox" class="sw-switch" id="sw-nas-auto-push"${auto.auto_push?' checked':''}${swDis()}> Auto-push after NAS update</label>
      <button class="btn" data-sw="save-nas-auto"${swDis()}>Save auto-update</button>
    </div>
    <div style="display:flex;gap:8px;flex-wrap:wrap;margin-top:10px"><span class="pill p-dim">Last run: ${esc(String(lastRun))}</span><span class="pill ${lastStatus==='failed'?'p-bad':lastStatus==='not collected'||lastStatus==='never'?'p-dim':'p-info'}">Last status: ${esc(String(lastStatus))}</span><span class="pill p-dim">Next run: ${esc(String(nextRun))}</span></div>
  </div>
  ${swField('Push to device','Copies missing, digest-verified blobs after a free-space check. Cafe devices are routed through the Medianet controller.',`<div class="toolbar" style="align-items:flex-start;gap:10px;flex-wrap:wrap"><select class="in" id="sw-nas-target"${swDis()}>${swOpts(targets,targets[0])}</select><div class="sw-checks" style="min-width:min(420px,100%)">${modelChecks}</div><button class="btn" data-sw="nas-push"${swDis()}>Push to device</button></div>`)}
  <div class="sw-grid">${jobs.map(j=>`<div class="sw-gpu"><b>${esc(j.kind)} ${j.target?'→ '+esc(j.target):''}</b> <span class="pill ${j.state==='done'?'p-ok':j.state==='failed'?'p-bad':'p-info'}">${esc(j.state)}</span><progress value="${Number(j.progress)||0}" max="100" style="width:100%"></progress><small>${Math.round(Number(j.progress)||0)}%</small>${j.error?'<div class="sw-warning">'+esc(j.error)+'</div>':''}</div>`).join('')||'<span class="muted">No NAS jobs yet.</span>'}</div>`}
function swSafety(){const live=SW.placement!==null,w=live?(SW.placement.settings||SW.placement):{},dis=swDis()+(live?'':' disabled');return `<h3>5. Routing safety</h3><p class="sw-help">Current placement settings: <b>${live?'collected from /fleet/placement/settings':'not collected'}</b>.</p>
  <div class="toolbar" style="gap:8px;flex-wrap:wrap;margin:10px 0"><span class="muted" style="font-size:.72rem">Quick presets</span><button class="chipbtn" data-sw="routing-preset" data-breaker="60" data-memory="85" data-preload="1" data-lead="60" data-drain="0"${dis}>Conservative (85% VRAM, 60s breaker)</button><button class="chipbtn" data-sw="routing-preset" data-breaker="60" data-memory="90" data-preload="1" data-lead="60" data-drain="0"${dis}>Balanced (90% VRAM, 60s breaker)</button></div>
  ${swField('Circuit breaker cooldown','Wait before retrying a tripped upstream.',`<select class="in" id="sw-breaker"${dis}>${swOpts(['30','60','120','300'],String(w.breaker_cooldown||60))}</select>`)}
  ${swField('Usage-based preload','Warm likely models ahead of demand.',`<label style="display:flex;gap:8px;align-items:center"><input type="checkbox" class="sw-switch" id="sw-preload"${w.usage_preload?' checked':''}${dis}> <span>Enabled</span></label><select class="in" id="sw-lead"${dis}>${swOpts(['30','60','120','300'],String(w.preload_lead_time||60))}</select>`)}
  ${swField('Per-machine drain','Stop new work while allowing in-flight work to finish.',`<label style="display:flex;gap:8px;align-items:center"><input type="checkbox" class="sw-switch" id="sw-drain"${w.machine_drain?' checked':''}${dis}> <span>Drain enabled</span></label>`)}
  ${swField('Per-GPU memory guard threshold','Stop placement before VRAM is exhausted.',`<select class="in" id="sw-memory"${dis}>${swOpts(['70','75','80','85','90','95'],String(w.memory_guard_percent||90))}</select>`)}
  <button class="btn" data-sw="save-safety"${dis}>Save routing safety</button>`}
function swReview(){const items=SET.settings||[],auto=items.find(x=>x.id==='autopublish_timer'),hosts=(items.find(x=>x.id==='fleet_hosts')||{}).value||[],site=(items.find(x=>x.id==='site_settings')||{}).value||{},pcs=(SW.overview.devices||[]).map(x=>x.device).filter((x,i,a)=>a.indexOf(x)===i);const slotVals=(cur)=>{const base=[1,2,3,4,6,8,12,16,24,32],v=Number(cur||1);return (base.includes(v)?base:[...base,v]).sort((a,b)=>a-b)};const maxVals=(cur)=>{const base=[0,4,8,12,16,24,32,48,64,96,128,256],v=Number(cur||0);return (base.includes(v)?base:[...base,v]).sort((a,b)=>a-b)};return `<h3>6. Review & save</h3><div class="sw-grid"><div class="sw-gpu"><b>Saved wizard settings</b><pre>${esc(JSON.stringify(SW.wizard.settings||{},null,2))}</pre></div><div class="sw-gpu"><b>Automatic release checks</b>${swField('Interval','Existing autopublish setting.',`<select class="in" id="sw-autopub"${swDis()}>${swOpts(['6h','12h','24h'],(auto&&auto.value&&auto.value.OnUnitActiveSec)||'6h')}</select>`)}<button class="chipbtn" data-sw="save-autopub"${swDis()}>Save interval</button></div></div>
  <h3>Routing safety presets</h3><div class="sw-gpu" style="margin-bottom:14px"><div class="muted" style="font-size:.75rem;margin-bottom:8px">Apply a common routing profile without free-text input.</div><div class="toolbar" style="gap:8px;flex-wrap:wrap"><button class="chipbtn" data-sw="routing-preset-save" data-breaker="60" data-memory="85" data-preload="1" data-lead="60" data-drain="0"${swDis()}>Conservative (85% VRAM, 60s breaker)</button><button class="chipbtn" data-sw="routing-preset-save" data-breaker="60" data-memory="90" data-preload="1" data-lead="60" data-drain="0"${swDis()}>Balanced (90% VRAM, 60s breaker)</button></div></div>
  <h3>Fleet hosts</h3><div class="sw-grid">${hosts.map(h=>{const slotOpts=[...new Set([1,2,3,4,5,6,7,8,12,16,24,32,Number(h.slots||1)].map(String))].sort((a,b)=>Number(a)-Number(b));const maxOpts=[...new Set([0,4,8,12,16,24,32,48,64,96,128,192,256,Number(h.max_model_gb||0)].map(String))].sort((a,b)=>Number(a)-Number(b));return `<div class="sw-gpu" data-sw-host="${esc(h.name)}"><b>${esc(h.name)}</b>${swField('Route','Allow new inference traffic.',`<select class="in sw-host-route"${swDis()}>${swOpts(['enabled','disabled'],h.route===false?'disabled':'enabled')}</select>`)}${swField('Dynamic concurrency','Derive live slots from GPU health, temperature, pressure and daemon limits.',`<label style="display:flex;gap:8px;align-items:center"><input class="sw-host-dynamic sw-switch" type="checkbox"${h.capacity_mode==='auto'?' checked':''}${swDis()}> <span>${h.capacity_mode==='auto'?'Automatic':'Fixed slots'}</span></label>`)}${swField('Slots','Operator ceiling when dynamic concurrency is off.',`<select class="in sw-host-slots"${swDis()}>${swOpts(slotOpts,String(h.slots||1))}</select>`)}${swField('Maximum model size','Placement cap in GB.',`<select class="in sw-host-max"${swDis()}>${swOpts(maxOpts,String(h.max_model_gb||0))}</select>`)}${swField('Mode','Connection mode.',`<select class="in sw-host-mode"${swDis()}>${swOpts(['pull','push'],h.mode||'pull')}</select>`)}${swField('User yield','Yield GPU capacity to the user.',`<label style="display:flex;gap:8px;align-items:center"><input class="sw-host-yield sw-switch" type="checkbox"${h.user_yield&&h.user_yield.enabled!==false?' checked':''}${swDis()}> <span>Enabled</span></label>`)}<button class="chipbtn" data-sw="save-host"${swDis()}>Save host</button></div>`}).join('')}</div>
  <h3>Cafe site setting</h3>${swField('Asset canary','Queue through the signed Medianet controller operation.',`<select class="in" id="sw-canary"${swDis()}><option value="">Automatic</option>${swOpts(pcs,(site.known||{}).asset_canary||'')}</select>`)}<button class="chipbtn" data-sw="save-canary"${swDis()}>Queue signed setting</button>`}
function swTargetLabel(t){return {'nas':'NAS shared store','raider':'Raider','sonic':'Sonic','vulcan':'Vulcan'}[t]||String(t||'').replace(/[-_]+/g,' ').replace(/\b\w/g,c=>c.toUpperCase())}
function swDefaultUser(t){return t==='nas'?'root':t==='sonic'?'eslam':'hazemhagrass'}
function swSection(title,help,body,actions='',id=''){return `<section class="sw-section"${id?` id="${esc(id)}"`:''}><div class="sw-section-head"><div><h3>${esc(title)}</h3><p>${esc(help)}</p></div><div class="toolbar">${actions}</div></div>${body}</section>`}
function swHostConnections(){const W=SW.wizard||{},targets=Array.isArray(W.credential_targets)?W.credential_targets:[],creds=W.credentials||{},hosts=W.credential_hosts||{};const cards=targets.map(t=>{const c=creds[t]||{};const where=hosts[t]&&hosts[t]!==t?t+' · '+hosts[t]:t;return `<article class="sw-host-card" data-cred-row="${esc(t)}" data-has-password="${c.has_password?'1':'0'}"><header><div><b>${esc(swTargetLabel(t))}</b><div class="muted" style="font-size:.72rem">${esc(where)}</div></div><span class="pill ${c.has_password?'p-ok':'p-dim'}">${c.has_password?'credentials saved':'needs credentials'}</span></header><div class="sw-inline"><label>Username<input class="in swq-cred-user" autocomplete="username" value="${esc(c.username||swDefaultUser(t))}"${swDis()}></label><label>Password<input class="in swq-cred-pass" type="password" autocomplete="new-password" placeholder="${c.has_password?'saved · leave blank to keep':'enter password'}"${swDis()}></label><label>Method<select class="in swq-cred-method"${swDis()}>${swOpts(['ssh','smb'],c.method||'ssh')}</select></label><div><div style="display:flex;gap:8px;align-items:end;flex-wrap:wrap"><button class="chipbtn" data-sw="sw-cred-test"${swDis()}>Test</button><button class="btn" data-sw="sw-cred-save"${swDis()}>Save</button></div><span class="cred-result" data-cred-result aria-live="polite"></span></div></div></article>`}).join('')||'<div class="sw-empty">No hosts discovered.</div>';return swSection('Devices & access','Enter one account per machine, test it, and save it. Passwords stay server-side and are never returned.',`<div class="sw-host-grid">${cards}</div>`)}
function swDrivePaths(){const out=['/mnt','/media','/var/lib/ollama','/home'],set=new Set();for(const d of (SW.disks&&SW.disks.disks)||[]){const p=d&&d.mount&&d.mount.target;if(p&&p!=='/'&&!set.has(p)){set.add(p);out.push(p)}}return [...new Set(out)]}
function swStorageSimple(){const w=(SW.wizard&&SW.wizard.settings)||{},targets=((SW.wizard&&SW.wizard.storage_targets)||(SW.wizard&&SW.wizard.credential_targets)||[]),hostStores=(SW.wizard&&SW.wizard.model_stores)||{},roots=Object.assign({},hostStores,w.host_model_roots||{}),paths=swDrivePaths(),cur=String(w.models_root||'/mnt');if(!paths.includes(cur))paths.unshift(cur);const rootRows=targets.filter(t=>t!=='nas').map(t=>{const val=roots[t]||'';const opts=val&&!paths.includes(val)?[val,...paths]:paths;return `<div class="sw-root-row" data-root-row="${esc(t)}"><b>${esc(swTargetLabel(t))}</b><label>Model drive / Ollama store<select class="in swq-host-root" data-host="${esc(t)}"${swDis()}><option value="">Use environment default</option>${swOpts(opts,val)}</select></label><span class="pill ${val?'p-ok':'p-dim'}">${val?'selected':'inherited'}</span></div>`}).join('');const diskChecks=((SW.disks&&SW.disks.disks)||[]).map(x=>`<label class="sw-model-row"><span><input type="checkbox" class="sw-disk sw-switch" value="${esc(x.path||'')}"${(w.mount_disks||[]).includes(x.path)?' checked':''}${swDis()}> <b>${esc(x.label||x.name||x.path)}</b><small class="muted"> · ${esc(x.fstype||'unformatted')} · ${x.size?Math.round(x.size/1e9)+' GB':'size not collected'} · ${x.mount&&x.mount.target?'mounted at '+esc(x.mount.target):'not mounted'}</small></span><span class="pill p-dim">${esc(x.path||'')}</span></label>`).join('');return swSection('Model storage','Choose the hub directory and the Ollama model-store drive used when NAS jobs copy models to each machine.',`<div class="sw-root-row"><b>Hub local root</b><label>Raider models directory<select class="in" id="sw-root-preset"${swDis()}>${swOpts(paths,cur)}</select></label><code id="sw-root" data-path="${esc(cur)}">${esc(cur)}</code></div><div class="sw-root-list">${rootRows||'<div class="sw-empty">No machines configured.</div>'}</div><details style="margin-top:14px"><summary class="muted" style="cursor:pointer">Detected disks</summary><div class="sw-checks">${diskChecks||'<span class="muted">No disk telemetry collected.</span>'}</div></details>`,`<button class="chipbtn" data-sw="sw-save-storage"${swDis()}>Save storage</button><button class="chipbtn" data-sw="sw-save-roots"${swDis()}>Save host drives</button>`)}
function swModelRowsFor(gpu){const known=swKnownModelRows(),toggles=Array.isArray(SW.gpuToggles)?SW.gpuToggles:[],installedBy={};for(const m of gpu.installed_models||[]){const n=String(m.name||m.model||'');if(n)installedBy[n]=m}const nas=new Set((SW.nasModels||[]).map(String));const defaults=(SW.gpuDefaults||[]).find(x=>x.host===gpu.device&&Number(x.gpu)===Number(gpu.gpu_index))||{};const rec=new Set(Array.isArray((defaults.recommended||{}).models)?defaults.recommended.models:[]);return known.map(m=>{const inst=installedBy[m.name],toggle=toggles.find(x=>x.host===gpu.device&&Number(x.gpu)===Number(gpu.gpu_index)&&x.model===m.name),enabled=inst&&inst.enabled!==undefined?inst.enabled===true:(toggle?toggle.enabled:!!inst);return {model:m,installed:!!inst,onNas:nas.has(m.name),recommended:rec.has(m.name),enabled,fit:inst?(inst.fit===true?true:inst.fit===false?false:null):null}}).filter(r=>SW.showAllModels||r.installed||r.onNas||r.recommended)}
function swModelWorkflow(){
  const stores=(SW.wizard&&SW.wizard.model_stores)||{},stored=Object.keys(stores).length;
  return `<div class="sw-workflow" aria-label="Model configuration steps"><div><b>1</b><strong>Confirm storage</strong><span>${stored} model-store path${stored===1?'':'s'} resolved for this fleet.</span></div><div><b>2</b><strong>Review inventory</strong><span>Installed, NAS-shared, and recommended models stay side by side.</span></div><div><b>3</b><strong>Configure each machine</strong><span>Use one switch per model and GPU; changes save immediately.</span></div><div><b>4</b><strong>Apply defaults</strong><span>Use Auto-set recommended, then verify enabled and fitting models.</span></div></div>`;
}
function swModelPolicySummary(){
  const hm=(((SET.settings||[]).find(x=>x.id==='host_models')||{}).value)||{},machines=hm.machines||{},hostMap=hm.hosts||{};
  const rows=Object.entries(machines).map(([name,cfg])=>{const hosts=Object.entries(hostMap).filter(([,machine])=>machine===name).map(([host])=>host);const enable=Array.isArray(cfg&&cfg.enable)?cfg.enable:[],disable=Array.isArray(cfg&&cfg.disable)?cfg.disable:[];return `<div class="sw-policy"><div><b>${esc(name)}</b><span class="pill p-info">${enable.length} enable rules</span> <span class="pill ${disable.length?'p-warn':'p-ok'}">${disable.length} disable rules</span></div>${hosts.length?`<small class="muted">Fleet hosts: ${esc(hosts.join(', '))}</small>`:''}<code>enable: ${esc(enable.join(', ')||'none')}</code><code>disable: ${esc(disable.join(', ')||'none')}</code></div>`}).join('');
  return rows?`<details class="sw-section" style="padding:14px;margin:0 0 14px;background:var(--card2)"><summary style="cursor:pointer"><b>Saved machine model policy</b> <small class="muted">from host-models.json</small></summary><div class="sw-grid" style="margin-top:12px">${rows}</div></details>`:'';
}
function swModelsSimple(){const devices=Array.isArray(SW.overview&&SW.overview.devices)?SW.overview.devices:[];const cards=devices.map(g=>{const rows=swModelRowsFor(g),total=Number(g.vram_total_mb),used=Number(g.vram_used_mb),pct=total>0&&used>=0?Math.min(100,100*used/total):0,installed=rows.filter(r=>r.installed).length,nas=rows.filter(r=>r.onNas).length;const list=rows.map(r=>`<div class="sw-model-row"><label><input type="checkbox" class="sw-switch" data-sw="gpu-model-toggle" data-host="${esc(g.device)}" data-gpu="${esc(g.gpu_index)}" data-model="${esc(r.model.name)}"${r.enabled?' checked':''}${swDis()}><span><code>${esc(r.model.name)}</code><div class="sw-model-pills"><span class="pill ${r.installed?'p-ok':'p-dim'}">${r.installed?'on machine':'not installed'}</span><span class="pill ${r.onNas?'p-info':'p-dim'}">${r.onNas?'on NAS':'not on NAS'}</span>${r.recommended?'<span class="pill p-warn">recommended</span>':''}${r.fit===false?'<span class="pill p-bad">does not fit</span>':''}</div></span></label></div>`).join('')||'<div class="sw-empty">No installed, NAS-shared, or recommended models for this GPU.</div>';return `<details class="sw-gpu" open><summary><span><b>${esc(g.device)} · GPU ${esc(g.gpu_index)}</b><small class="muted"> · ${esc(g.gpu_name||'GPU details not collected')}</small></span><span class="pill p-dim">${installed} installed · ${nas} on NAS</span></summary><div class="sw-vram"><i style="width:${pct}%"></i></div><small>${total>0?Math.round(used)+' / '+Math.round(total)+' MB':'VRAM not collected'} · source: ${esc(g.source||'not collected')}</small>${swGpuDefault(g)}<div class="toolbar" style="gap:8px;margin-top:10px"><button class="chipbtn" data-sw="gpu-bulk-enable" data-host="${esc(g.device)}" data-gpu="${esc(g.gpu_index)}"${swDis()}>Enable all fitting</button><button class="chipbtn" data-sw="gpu-bulk-disable" data-host="${esc(g.device)}" data-gpu="${esc(g.gpu_index)}"${swDis()}>Disable all</button></div><div class="sw-model-list">${list}</div></details>`}).join('')||'<div class="sw-empty">Device telemetry not collected.</div>';return swSection('GPU model controls','Follow the four steps below. Installed models are discovered per machine; NAS availability and recommendations stay visible while each model toggle controls routing for that GPU.',`${swModelWorkflow()}${swModelPolicySummary()}<div class="sw-grid">${cards}</div>`,`<button class="btn" data-sw="gpu-default-apply-all"${swDis()}>Auto-set all recommended</button><button class="chipbtn" data-sw="show-models">${SW.showAllModels?'Show relevant models':'Show all fleet models'}</button>`)}
function swNasSimple(){const w=((SW.wizard||{}).settings)||{},targets=(Array.isArray(SW.nasTargets)?SW.nasTargets:[]).map(x=>x.id),nas=Array.isArray(SW.nasModels)?SW.nasModels:[],auto=SW.nasAuto||{enabled:false,interval:'24h',auto_push:false,last_run_at:'never',last_status:'not collected',next_run_at:null};const lastRun=(auto.last_run_at===null||auto.last_run_at===undefined||auto.last_run_at==='never')?'never':new Date(Number(auto.last_run_at)*1000).toLocaleString(),nextRun=(!auto.enabled||auto.next_run_at===null||auto.next_run_at===undefined)?'disabled':new Date(Number(auto.next_run_at)*1000).toLocaleString();const checks=nas.map(n=>`<label class="sw-model-row"><span><input type="checkbox" class="sw-nas-model sw-switch" value="${esc(n)}"${swDis()}> <code>${esc(n)}</code></span><span class="pill p-info">NAS</span></label>`).join('')||'<div class="sw-empty">No NAS manifests collected.</div>';return swSection('NAS shared models','Refresh the shared catalogue, push missing models to a machine, or schedule recurring pull/push work. Updates never delete existing models.',`${SW.nasError?`<div class="sw-warning">NAS catalogue: ${esc(SW.nasError)}</div>`:''}<div class="toolbar" style="gap:8px;flex-wrap:wrap"><span class="pill ${w.nas_hub?'p-ok':'p-dim'}">NAS: ${esc(String(w.nas_hub||'not configured'))}</span><span class="pill ${SW.wizard.nas_configured?'p-ok':'p-bad'}">${SW.wizard.nas_configured?'NAS configured':'NAS not configured'}</span><span class="pill p-dim">Last run: ${esc(String(lastRun))}</span><span class="pill ${auto.last_status==='failed'?'p-bad':'p-info'}">Last status: ${esc(String(auto.last_status||'not collected'))}</span><span class="pill p-dim">Next run: ${esc(String(nextRun))}</span></div><div class="sw-inline" style="margin-top:14px"><label>Update cadence<select class="in" id="sw-nas-auto-interval"${swDis()}>${swOpts(['6h','12h','24h','7d'],auto.interval||'24h')}</select></label><label>Push target<select class="in" id="sw-nas-target"${swDis()}>${swOpts(targets,targets[0])}</select></label><label><span><input type="checkbox" class="sw-switch" id="sw-nas-auto-enabled"${auto.enabled?' checked':''}${swDis()}> Auto-update from public model sources</span></label><label><span><input type="checkbox" class="sw-switch" id="sw-nas-auto-push"${auto.auto_push?' checked':''}${swDis()}> Push after update</span></label></div><details style="margin-top:12px"><summary style="cursor:pointer"><b>Shared NAS models (${nas.length})</b> · select models for an immediate push</summary><div class="toolbar" style="margin:10px 0"><button class="chipbtn" data-sw="nas-select-all">Select all</button><button class="chipbtn" data-sw="nas-select-none">Clear</button></div><div class="sw-model-list">${checks}</div></details><div style="margin-top:18px">${swLivePanel()}</div>`,`<button class="btn" data-sw="nas-update"${swDis()}>Update NAS now</button><button class="chipbtn" data-sw="save-nas-auto"${swDis()}>Save automation</button><button class="btn" data-sw="nas-push"${swDis()}>Push selected</button>`,'sw-nas-section')}
function renderSettings(){
  if(!Array.isArray(SW.liveJobs)||!SW.liveJobs.length){SW.liveJobs=Array.isArray(SW.jobs&&SW.jobs.jobs)?SW.jobs.jobs:[]}
  SW.liveActive=Array.isArray(SW.liveJobs)?SW.liveJobs.filter(j=>j&&(j.state==='queued'||j.state==='running')).length:0;
  const hosts=((SW.wizard&&SW.wizard.credential_targets)||[]).length;
  const gpus=((SW.overview&&SW.overview.devices)||[]).length;
  const creds=Object.values((SW.wizard&&SW.wizard.credentials)||{}).filter(x=>x&&x.has_password).length;
  const nasCount=SW.nasError?'NAS unavailable':((SW.nasModels||[]).length+' NAS models');
  setHTML($('#swsteps'),`<div class="sw-overview"><span class="pill p-info">${hosts} machines</span><span class="pill ${hosts?(creds===hosts?'p-ok':'p-warn'):'p-dim'}">${hosts?creds+'/'+hosts+' credentials':'no credentials'}</span><span class="pill p-info">${gpus} GPU cards</span><span class="pill ${SW.wizard&&SW.wizard.nas_configured?'p-ok':'p-bad'}">${SW.wizard&&SW.wizard.nas_configured?'NAS connected':'NAS not configured'}</span><span id="sw-nas-count" class="pill ${SW.nasError?'p-bad':'p-dim'}">${nasCount}</span></div><div class="sw-workflow"><button type="button" data-jump="0"><b>1</b><strong>NAS activity & models</strong><span>Run updates, inspect live output, and choose push targets.</span></button><button type="button" data-jump="1"><b>2</b><strong>Devices & access</strong><span>Test accounts once per physical machine.</span></button><button type="button" data-jump="2"><b>3</b><strong>Storage</strong><span>Choose the Raider hub drive and each machine model store.</span></button><button type="button" data-jump="3"><b>4</b><strong>GPU model controls</strong><span>Enable, disable, or apply fitting models with toggles.</span></button></div>`);
  setHTML($('#setlist'),swNasSimple()+swHostConnections()+swStorageSimple()+swModelsSimple()+`<details class="sw-advanced"><summary>Advanced routing policy</summary>${swSafety()}${swReview()}</details>`);
  setText($('#setnote'),SW.readError||(setCan()?'Ready. Each section saves independently.':'Read-only: '+(PUBLIC_VIEW?'public dashboard':SET.manage_note||'not allowed')))
}

async function swPost(url,data){return swJSON(url,{method:'POST',headers:{'content-type':'application/json','x-fleet-csrf':FLEET_CSRF},body:JSON.stringify(data)})}
if($('#swsteps'))$('#swsteps').onclick=e=>{const b=e.target.closest('[data-jump]');if(!b)return;const section=document.querySelectorAll('#setlist .sw-section')[Number(b.dataset.jump)];if(section)section.scrollIntoView({behavior:'smooth',block:'start'})};
function swToast(message,tone='info'){
  let box=document.getElementById('sw-save-toast');
  if(!box){box=document.createElement('div');box.id='sw-save-toast';box.setAttribute('role','status');box.setAttribute('aria-live','polite');Object.assign(box.style,{position:'fixed',top:'18px',right:'18px',zIndex:'10000',maxWidth:'min(420px,calc(100vw - 36px))',padding:'10px 14px',borderRadius:'9px',boxShadow:'0 8px 28px rgba(0,0,0,.28)',fontSize:'13px',fontWeight:'650',color:'var(--fg)',background:'var(--card2)',border:'1px solid var(--line)',transition:'opacity .18s ease'});document.body.append(box)}
  const colors={info:'var(--info,#3b82f6)',success:'var(--ok,#22c55e)',queued:'var(--warn,#f59e0b)',error:'var(--bad,#ef4444)'};
  box.textContent=String(message||'');box.style.borderLeft='4px solid '+(colors[tone]||colors.info);box.style.opacity='1';clearTimeout(box._hideTimer);box._hideTimer=setTimeout(()=>{box.style.opacity='0'},tone==='error'?6500:2800);
}
function swRestoreControl(control, prior){
  if(!control||!prior)return;
  if('checked' in prior)control.checked=prior.checked;
  if('value' in prior)control.value=prior.value;
}
async function swRunSave(control,task,opts={}){
  if(control&&control.dataset.saving==='1')return [null,{}];
  const prior=control?{checked:control.checked,value:control.value,disabled:control.disabled}:null;
  if(control){control.dataset.saving='1';control.disabled=true;control.setAttribute('aria-busy','true')}
  const busy=opts.busyText||'Saving…';setText($('#setnote'),busy);swToast(busy,'info');
  try{
    const [r,j]=await task();const good=!!r&&r.ok&&(!j||j.ok!==false);
    if(!good){
      if(opts.restore!==false)swRestoreControl(control,prior);
      const msg=(opts.errorText||'Not saved: ')+((j&&(j.error||j.detail))||(r?'HTTP '+r.status:'request failed'));
      setText($('#setnote'),msg);swToast(msg,'error');return [r,j||{error:msg}];
    }
    if(opts.reload!==false)await loadSettings();
    const queued=r.status===202||!!(j&&j.job);const msg=opts.successText?(opts.successText(j,r)||'Saved'):(queued?'Queued':'Saved');
    setText($('#setnote'),msg);swToast(msg,queued?'queued':'success');return [r,j];
  }catch(e){
    if(opts.restore!==false)swRestoreControl(control,prior);
    const msg='Not saved: '+String(e&&e.message||e);setText($('#setnote'),msg);swToast(msg,'error');return [null,{error:msg}];
  }finally{
    if(control){delete control.dataset.saving;control.removeAttribute('aria-busy');if(control.isConnected)control.disabled=!setCan()}
  }
}
$('#setlist').addEventListener('click',async e=>{
  const b=e.target.closest('[data-sw]');if(!b||b.disabled)return;const a=b.dataset.sw;
  if(a==='gpu-default-apply-all'){await swRunSave(b,()=>swPost('/gpu/settings/gpu-defaults/apply-all',{}));return}
  if(a==='gpu-default-apply'){await swRunSave(b,()=>swPost('/gpu/settings/gpu-defaults/apply',{host:b.dataset.host,gpu:Number(b.dataset.gpu)}));return}
  if(a==='sw-cred-test'||a==='sw-cred-save'){
    const row=b.closest('[data-cred-row]');if(!row)return;const pass=row.querySelector('.swq-cred-pass').value;const d={target:row.dataset.credRow,method:row.querySelector('.swq-cred-method').value,username:row.querySelector('.swq-cred-user').value};if(pass)d.password=pass;else if(row.dataset.hasPassword==='1')d.use_stored=(a==='sw-cred-test');else d.password='';
    const [r,j]=await swRunSave(b,()=>swPost('/gpu/settings/creds/'+(a==='sw-cred-test'?'test':'save'),d),{busyText:a==='sw-cred-test'?'Testing connection…':'Saving…',reload:a==='sw-cred-save',successText:x=>a==='sw-cred-test'?'Connected':'Saved: '+((x.credential&&x.credential.username)||d.username)});
    const result=row.querySelector('[data-cred-result]');if(result&&r){const good=r.ok&&j.ok!==false;result.dataset.state=good?'ok':'error';setText(result,good?(a==='sw-cred-test'?'Connected':'Credential saved'):(j.error||j.detail||'HTTP '+r.status))}return;
  }
  if(a==='sw-save-storage'||a==='save-storage'){await swRunSave(b,()=>swPost('/gpu/settings/wizard',{models_root:(($('#sw-root')&&$('#sw-root').dataset.path)||'/mnt'),mount_disks:[...document.querySelectorAll('.sw-disk:checked')].map(x=>x.value)}),{successText:()=> 'Storage saved'});return}
  if(a==='sw-save-roots'){const roots={};document.querySelectorAll('.swq-host-root').forEach(x=>{if(x.value)roots[x.dataset.host]=x.value});await swRunSave(b,()=>swPost('/gpu/settings/wizard',{host_model_roots:roots}),{successText:()=> 'Machine model drives saved'});return}
  if(a==='show-models'){SW.showAllModels=!SW.showAllModels;renderSettings();return}
  if(a==='nas-select-all'||a==='nas-select-none'){document.querySelectorAll('.sw-nas-model').forEach(x=>x.checked=a==='nas-select-all');return}
  if(a==='prev'||a==='next'){SW.step+=a==='next'?1:-1;renderSettings();return}
  if(a==='filter-source'){SW.filterSource=b.dataset.value||'all';renderSettings();return}
  if(a==='filter-state'){SW.filterState=b.dataset.value||'all';renderSettings();return}
  if(a==='routing-preset'){const br=$('#sw-breaker'),mem=$('#sw-memory'),pre=$('#sw-preload'),lead=$('#sw-lead'),dr=$('#sw-drain');if(br)br.value=String(b.dataset.breaker||br.value);if(mem)mem.value=String(b.dataset.memory||mem.value);if(pre)pre.checked=(b.dataset.preload==='1');if(lead)lead.value=String(b.dataset.lead||lead.value);if(dr)dr.checked=(b.dataset.drain==='1');setText($('#setnote'),'Preset applied locally. Saving now…');await swRunSave(b,()=>swPost('/fleet/placement/settings',{breaker_cooldown:Number(b.dataset.breaker||60),usage_preload:(b.dataset.preload==='1'),preload_lead_time:Number(b.dataset.lead||60),machine_drain:(b.dataset.drain==='1'),memory_guard_percent:Number(b.dataset.memory||90)}),{successText:()=> 'Routing preset saved'});return}
  if(a==='browse'){await swBrowse(($('#sw-root')&&$('#sw-root').dataset.path)||'/mnt');return}
  if(a==='test-creds'||a==='save-creds'){const d={target:$('#sw-cred-target').value,method:$('#sw-cred-method').value,username:$('#sw-cred-user').value,password:$('#sw-cred-pass').value};await swRunSave(b,()=>swPost('/gpu/settings/creds/'+(a==='test-creds'?'test':'save'),d),{busyText:a==='test-creds'?'Testing connection…':'Saving…',reload:a==='save-creds',successText:x=>a==='test-creds'?'Connected':'Saved: '+((x.credential&&x.credential.username)||d.username)});return}
  if(a==='gpu-bulk-apply-fit'||a==='gpu-bulk-enable'||a==='gpu-bulk-disable'){const action=a==='gpu-bulk-apply-fit'?'apply_fitting':a==='gpu-bulk-enable'?'enable_fitting':'disable_all';await swRunSave(b,()=>swPost('/gpu/settings/gpu-models/bulk',{host:b.dataset.host,gpu:Number(b.dataset.gpu),action}),{successText:(x,r)=>r.status===202?'Model changes queued':(action==='apply_fitting'?'Fit models applied':'Model policy saved')});return}
  if(a==='suggest'){await swRunSave(b,()=>swPost('/gpu/settings/pins',{host:b.dataset.host,gpu:Number(b.dataset.gpu),model:b.dataset.model,kind:b.previousElementSibling.value,reason:'accepted fit suggestion'}));return}
  if(a==='save-catalog'){const old=((SET.settings.find(x=>x.id==='models_txt')||{}).value||[]),now=[...document.querySelectorAll('.sw-catalog-model:checked')].map(x=>x.value);await swRunSave(b,()=>setPost('models_txt',{add:now.filter(x=>!old.includes(x)),remove:old.filter(x=>!now.includes(x))}),{successText:()=> 'Model catalogue saved'});return}
  if(a==='save-machine'){const c=b.closest('[data-sw-machine]'),vals=s=>[...c.querySelectorAll(s+':checked')].map(x=>x.value);await swRunSave(b,()=>setPost('host_models',{machine:c.dataset.swMachine,enable:vals('.sw-hm-enable'),disable:vals('.sw-hm-disable')}),{successText:()=> 'Machine policy saved'});return}
  if(a==='nas-update'){await swRunSave(b,()=>swPost('/gpu/settings/nas/update',{}),{successText:()=> 'NAS update started',reload:true});return}
  if(a==='nas-push'){const models=[...document.querySelectorAll('.sw-nas-model:checked')].map(x=>x.value);await swRunSave(b,()=>swPost('/gpu/settings/nas/push',{target:$('#sw-nas-target').value,models}),{successText:()=> 'Model push started',reload:true});return}
  if(a==='save-nas-auto'){await swRunSave(b,()=>swPost('/gpu/settings/nas/autoupdate',{enabled:$('#sw-nas-auto-enabled').checked,interval:$('#sw-nas-auto-interval').value,auto_push:$('#sw-nas-auto-push').checked}),{successText:()=> 'NAS automation saved'});return}
  if(a==='routing-preset-save'){await swRunSave(b,()=>swPost('/fleet/placement/settings',{breaker_cooldown:Number(b.dataset.breaker||60),usage_preload:(b.dataset.preload==='1'),preload_lead_time:Number(b.dataset.lead||60),machine_drain:(b.dataset.drain==='1'),memory_guard_percent:Number(b.dataset.memory||90)}),{successText:()=> 'Routing preset saved'});return}
  if(a==='save-safety'){await swRunSave(b,()=>swPost('/fleet/placement/settings',{breaker_cooldown:Number($('#sw-breaker').value),usage_preload:$('#sw-preload').checked,preload_lead_time:Number($('#sw-lead').value),machine_drain:$('#sw-drain').checked,memory_guard_percent:Number($('#sw-memory').value)}),{successText:()=> 'Routing safety saved'});return}
  if(a==='save-autopub'){await swRunSave(b,()=>setPost('autopublish_timer',{interval:$('#sw-autopub').value}),{successText:()=> 'Autopublish timer saved'});return}
  if(a==='save-host'){const c=b.closest('[data-sw-host]');await swRunSave(b,()=>setPost('fleet_hosts',{name:c.dataset.swHost,set:{route:c.querySelector('.sw-host-route').value==='enabled',slots:Number(c.querySelector('.sw-host-slots').value),capacity_mode:c.querySelector('.sw-host-dynamic').checked?'auto':'fixed',max_model_gb:Number(c.querySelector('.sw-host-max').value),mode:c.querySelector('.sw-host-mode').value,user_yield:{enabled:c.querySelector('.sw-host-yield').checked}}}),{successText:()=> 'Host settings saved'});return}
  if(a==='save-canary'){await swRunSave(b,()=>setPost('site_settings',{values:{asset_canary:$('#sw-canary').value}}),{successText:()=> 'Canary setting saved'});return}
});
$('#setlist').addEventListener('change',async e=>{
  const x=e.target;
  if(x.matches('[data-sw=gpu-default-pick]')){const card=(SW.gpuDefaults||[]).find(c=>c.host===x.dataset.host&&Number(c.gpu)===Number(x.dataset.gpu))||{},force=!!x.value&&!((card.options||[]).includes(x.value));await swRunSave(x,()=>swPost('/gpu/settings/gpu-defaults/set',{host:x.dataset.host,gpu:Number(x.dataset.gpu),models:x.value?[x.value]:[],force}),{successText:()=> 'Default model saved'});return}
  if(x.matches('[data-sw=pin]')){const row=x.closest('div');const kindSel=row?row.querySelector('[data-sw=pin-kind]'):document.querySelector(`[data-sw=pin-kind][data-host="${CSS.escape(x.dataset.host)}"][data-gpu="${CSS.escape(x.dataset.gpu)}"][data-model="${CSS.escape(x.dataset.model)}"]`);const kind=(kindSel&&kindSel.value)||'always';await swRunSave(x,()=>x.checked?swPost('/gpu/settings/pins',{host:x.dataset.host,gpu:Number(x.dataset.gpu),model:x.dataset.model,kind,reason:'settings wizard'}):swPost('/gpu/settings/pins/remove',{host:x.dataset.host,gpu:Number(x.dataset.gpu),model:x.dataset.model,released_reason:'released from settings'}),{successText:()=>x.checked?'Model pinned':'Pin released'});return}
  if(x.matches('[data-sw=gpu-model-toggle]')){await swRunSave(x,()=>swPost('/gpu/settings/gpu-models/toggle',{host:x.dataset.host,gpu:Number(x.dataset.gpu),model:x.dataset.model,enabled:x.checked}),{successText:(j,r)=>r.status===202?'Model change queued':(x.checked?'Model enabled':'Model disabled')});return}
});
async function swBrowse(path){const [r,j]=await swJSON('/gpu/settings/fs/list?path='+encodeURIComponent(path));if(!r.ok){setText($('#setnote'),j.error||'Cannot browse');return}setText($('#swpath'),j.path);setHTML($('#swdirs'),(j.parent?`<button class="sw-dir" data-path="${esc(j.parent)}">↥ Up</button>`:'')+(j.directories||[]).map(x=>`<button class="sw-dir" data-path="${esc(x.path)}"><span>📁 ${esc(x.name)}</span><small>${x.is_symlink?'symlink · ':''}${x.readable?'readable':'not readable'}</small></button>`).join(''));$('#swbrowse').showModal()}
$('#swdirs').onclick=e=>{const b=e.target.closest('[data-path]');if(!b)return;const root=$('#sw-root');if(root){root.dataset.path=b.dataset.path;root.textContent=b.dataset.path;const preset=$('#sw-root-preset');if(preset){let has=[...preset.options].some(o=>o.value===b.dataset.path);if(!has){const o=document.createElement('option');o.value=b.dataset.path;o.textContent=b.dataset.path;preset.appendChild(o)}preset.value=b.dataset.path}}swBrowse(b.dataset.path)};
$('#setrefresh').onclick=loadSettings;

/* ---------- nodes: servers -> workers ---------- */
let NODES=null;
async function loadNodes(){await refreshDevices();try{const r=await fetch('/gpu/nodes',{cache:'no-store'});if(r.ok){NODES=await r.json();settleOnline(NODES.home,'n:')}}catch(_){}renderNodes();renderReleases();loadReleaseFallback().then(renderReleases)}
/* FLEET-RELEASES-BEGIN: one card per machine with the release it runs, its commit and its last update check.
   Rows of /gpu/nodes carry "release"; an older front without it is completed from /fleet/home-releases and /fleet/sites. */
let REL_FALLBACK=null;
async function loadReleaseFallback(){
  if(!NODES||(NODES.home||[]).some(h=>h.release))return;
  try{const [a,b]=await Promise.all([fetch('/fleet/home-releases',{cache:'no-store'}).then(r=>r.ok?r.json():null),fetch('/fleet/sites',{cache:'no-store'}).then(r=>r.ok?r.json():null)]);
    REL_FALLBACK={channels:(a&&a.channels)||{},sites:(b&&b.sites)||[]}}catch(_){REL_FALLBACK=REL_FALLBACK||{channels:{},sites:[]}}
}
/* "1.0.0-20261214230904" -> {base:'1.0.0', built:<Date>} (the suffix is the build time, UTC). */
function relParse(v){
  const m=/^(.*?)-(\d{4})(\d\d)(\d\d)(\d\d)(\d\d)(\d\d)$/.exec(String(v||''));
  if(!m)return v?{base:String(v),built:null}:null;
  const d=new Date(Date.UTC(+m[2],+m[3]-1,+m[4],+m[5],+m[6],+m[7]));
  return {base:m[1],built:isNaN(d)?null:d};
}
function relLabel(v){const p=relParse(v);if(!p)return '';return p.built?p.built.toLocaleString([],{month:'short',day:'numeric',hour:'2-digit',minute:'2-digit',hour12:false}):p.base}
const relCommit=c=>c?'<code class="rel-c" title="'+esc(c)+'">'+esc(String(c).slice(0,7))+'</code>':'';
/* Machines: the hub, each home machine (its GPUs share one install) and each site controller with its PCs. */
function releaseMachines(d){
  const out=[],fb=REL_FALLBACK||{channels:{},sites:[]},seen=new Map();
  for(const h of d.home||[]){
    const base=String(h.machine||h.name||'').replace(/[-_ ]?(g|gpu)\d+$/i,'')||h.name;
    let rel=h.release;
    if(!rel){const ch=['home-'+h.name,'home-'+base].find(c=>fb.channels[c]),c=ch?fb.channels[ch]:null;
      rel=h.is_self?{role:'publisher'}:c?{role:'node',channel:ch,installed:c.last_check&&c.last_check.current||null,latest:c.latest,latest_commit:c.commit,commit:c.last_check&&c.last_check.current===c.latest?c.commit:null,last_check:c.last_check}:{role:'node'}}
    const key=rel.channel||('h:'+base);
    if(seen.has(key)){seen.get(key).members.push(h.name);continue}
    const m={key,name:rel.channel?base:h.name,kind:rel.role==='publisher'?'hub':'home',rel,members:[h.name],online:h.online!==false};seen.set(key,m);out.push(m);
  }
  for(const s of d.sites||[]){
    let rel=s.release;
    if(!rel){const f=fb.sites.find(x=>x.name===s.name)||{};rel={role:'site',channel:s.channel,installed:s.version||f.version,last_check:f.last_check,last_update:f.last_update,previous:f.previous}}
    const agents=[...new Set((s.pcs||[]).map(p=>p.agent).filter(Boolean))];
    out.push({key:'site:'+s.name,name:s.name,kind:'site',rel,members:[],online:!!s.online,pcs:(s.pcs||[]).length,agents});
  }
  return out;
}
function releaseState(m,now){
  const r=m.rel||{};
  if(r.role==='publisher')return {cls:'p-ok',txt:'Running',key:'ok'};
  const lu=r.last_update;
  if(lu&&lu.result==='rolled_back'&&r.installed&&lu.to===r.installed)return {cls:'p-warn',txt:'Rolled back',key:'warn'};
  if(!r.installed)return {cls:'p-dim',txt:'Not reported',key:'dim'};
  if(r.latest&&r.installed!==r.latest)return {cls:'p-warn',txt:'Update waiting',key:'warn'};
  if(r.latest)return {cls:'p-ok',txt:'Up to date',key:'ok'};
  return {cls:'p-dim',txt:'Installed',key:'dim'};
}
function releaseCardHTML(m,now){
  const r=m.rel||{},S=releaseState(m,now),chk=r.last_check,lu=r.last_update,L=[];
  let main;
  if(r.role==='publisher')main=(relCommit(r.commit)||'<span class="muted">commit not read</span>')+(r.installed?' <span class="rel-v">'+esc(r.installed)+'</span>':'');
  else if(r.installed)main='<b title="'+esc(r.installed)+'">'+esc(relLabel(r.installed))+'</b> '+relCommit(r.commit);
  else main='<span class="muted">'+(r.latest?'latest '+esc(relLabel(r.latest))+' ':'')+'</span>'+relCommit(r.latest_commit);
  if(r.role==='publisher')L.push(r.started_at?'started '+AGO(r.started_at):'the hub: publishes the releases');
  else{
    if(r.installed&&r.latest&&r.installed!==r.latest)L.push('latest '+esc(relLabel(r.latest))+' '+relCommit(r.latest_commit));
    if(lu&&lu.result==='rolled_back')L.push('<span class="warn">rolled back from '+esc(relLabel(lu.from))+(lu.reason?' ('+esc(lu.reason)+')':'')+'</span> '+(lu.ts?AGO(lu.ts):''));
    L.push(chk&&chk.ts?'checked '+AGO(chk.ts)+(chk.result?' · '+esc(String(chk.result).replace(/_/g,' ')):'')+(chk.error?' · <span class="bad">'+esc(chk.error)+'</span>':''):'no update check since the hub started');
  }
  if(m.kind==='site'&&m.pcs)L.push(m.pcs+' PCs'+(m.agents.length?' · agent '+esc(m.agents.join(', ')):''));
  const sub=m.kind==='hub'?'hub':m.kind==='site'?'site controller':m.members.length>1?esc(m.members.join(' · ')):'home host';
  return '<article class="rel-card rel-'+S.key+'" data-k="'+esc(m.key)+'"><header><div><h4 title="'+esc(m.name)+'">'+esc(m.name)+'</h4><small>'+sub+(r.channel?' · '+esc(r.channel):'')+'</small></div><span class="pill '+S.cls+'">'+S.txt+'</span></header>'
   +'<div class="rel-main">'+main+'</div>'+L.map(x=>'<div class="rel-line">'+x+'</div>').join('')+'</article>';
}
function renderReleases(){
  const box=$('#nrel');if(!box||!NODES)return;
  setHTML(box,releaseMachines(NODES).map(m=>releaseCardHTML(m,NODES.ts)).join(''));
  liveTick(box);
}
/* FLEET-RELEASES-END */
const ICON={hub:'◆',peer:'■',push:'▲',site:'⬢',gpu:'▣',pc:'▭'};
function workerCard(w,srvName){return deviceCard(cardDevice(w,srvName))}
function buildServers(d){
  const out=[];
  groupServers(d.home||[]).forEach(s=>{
    const on=s.hosts.some(h=>h.online);
    out.push({key:'srv:'+s.key,name:s.name,site:'home',kind:'machine',role:s.role,ip:s.ip,online:on,
      label:s.role==='hub'?'Server · hub (routes the fleet)':(s.role==='push'?'Server · push host':'Server · GPU host'),
      icon:ICON[s.role]||ICON.peer,workers:s.hosts,meta:[`<span class="mono">${esc(s.ip)}</span>`],
      status:on?{cls:'p-ok',txt:'Online'}:{cls:'p-dim',txt:'Offline'}});
  });
  (d.sites||[]).forEach(s=>{
    const st=s.status==='pending'?{cls:'p-warn',txt:'Pending'}:s.status==='revoked'?{cls:'p-bad',txt:'Revoked'}:(s.online?{cls:'p-ok',txt:'Online'}:{cls:'p-dim',txt:'Offline'});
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
  const servers=buildServers(d).sort((a,b)=>compareUtil(serverUtil(a),serverUtil(b),a.name,b.name));
  fillSelect($('#nsite'),[...new Set(servers.map(s=>s.site))],'All sites');
  const site=$('#nsite').value,stf=$('#nstate').value,q=$('#nq').value.toLowerCase().trim();
  const wmatch=w=>(!stf||workerState(w).key===stf)&&(!q||JSON.stringify([w.name,w.ip,w.url,w.gpu,w.gpus&&w.gpus.map(g=>g.name),w.models,w.loaded]).toLowerCase().includes(q));
  const smatchF=s=>!q||(s.name+' '+s.ip).toLowerCase().includes(q);
  if(VIEW.nodes==='list')renderNodeList(servers.filter(s=>!site||s.site===site),wmatch,smatchF,stf);
  const cards=VIEW.nodes==='list'?'':servers.filter(s=>!site||s.site===site).map(s=>{
    const smatch=!q||(s.name+' '+s.ip).toLowerCase().includes(q);
    const ws=s.workers.filter(w=>wmatch(w)||(smatch&&!stf)).sort(compareWorkers);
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
    kpi('Ready',`${n('available')}<small>/ ${all.length}</small>`,'workers free to take work','', n('available')?'good':'warn','Workers available'),
    kpi('Serving',`${n('busy')}`,`${all.reduce((a,w)=>a+(w.inflight||0),0)} request(s) running`,'',n('busy')?'info':'','Workers in use'),
    kpi('In use by its user / offline',`${n('user')}<small> / ${n('offline')+n('circuit')}</small>`,'yielded to a person · unreachable','',n('user')||n('offline')?'warn':'','User active / offline'),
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
    const used=Number.isFinite(g?.memory_used_mb)?g.memory_used_mb/1024:null,tot=Number.isFinite(g?.memory_total_mb)?g.memory_total_mb/1024:null,u=Number.isFinite(g?.utilization_pct)?Math.round(g.utilization_pct):null;
    const vs=s&&s.v&&s.v.length>2?spark(bin(s.v,40),c,{w:110,h:24,max:tot||undefined}):'';
    const us=s&&s.u&&s.u.length>2?spark(bin(s.u,40),css('--cyan'),{w:80,h:24,max:100}):'';
    const models=(h.loaded||[]).map(m=>m.name+((m.gpu_pct!=null&&m.gpu_pct<99.5)?' (CPU '+Math.round(100-m.gpu_pct)+'%)':''));
    const r=reasonOf(h,now);
    return `<tr class="wrow ws-${S.key}" data-k="${esc(p.key)}">
      <td class="c-name" data-label="Name"><div class="wcell">${statusDot(S.key)}<div class="ell"><b>${enrolledDevice(h)?deviceLink(enrolledDevice(h)):esc(h.name)}</b><span class="sub">${g?`<span class="gpu-chip">GPU${g.index??' —'} ${gpuLabel(g.name)}</span>`:'no GPU sample'}${srv[h.name]&&srv[h.name]!==h.name?' · '+esc(srv[h.name]):''}</span></div></div></td>
      <td class="c-st" data-label="State">${workerStatusCell(h)}</td>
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
let NSORT={k:'util',asc:false};
const COLL=new Set((()=>{try{return JSON.parse(localStorage.getItem('fleet.collapsed')||'[]')}catch(e){return []}})());
const SRANK={circuit:0,offline:1,pending:2,user:3,busy:4,available:5};
function wInfo(w){
  if(w.kind==='pc'&&!workerGpus(w).length)return {gpu:w.gpu?gpuName(w.gpu):'—',used:null,tot:w.vram_gb??null,util:measuredUtil(w),models:w.models||[]};
  const gs=workerGpus(w),utils=gs.map(g=>g.utilization_pct).filter(Number.isFinite);
  return {gpu:gs.length?gs.map(g=>`${g.index==null?'GPU':`GPU ${g.index}`} ${gpuName(g.name)}`).join(', '):'no GPU sample',
    used:gs.length&&gs.every(g=>Number.isFinite(g.memory_used_mb))?gs.reduce((a,g)=>a+g.memory_used_mb/1024,0):null,tot:gs.length&&gs.every(g=>Number.isFinite(g.memory_total_mb))?gs.reduce((a,g)=>a+g.memory_total_mb/1024,0):null,
    util:measuredUtil(w),models:w.loaded||w.models||[]};
}
/* One plain row per worker/device, all servers mixed, sorted by measured GPU utilisation (unknown last).
   The server is a sub-label, the state is an icon plus a short activity label; the full reason is the tooltip. */
function nodeActivity(w,now){
  const r=reasonOf(w,now);
  if(r){const short=String(r.txt).split(/[:;·(]/)[0].trim().replace(/\s+/g,' '),cut=short.length>30?short.slice(0,29)+'…':short;
    return `<span class="nact warn" title="${esc(r.txt)}">${esc(cut===cut.toUpperCase()?cut.charAt(0)+cut.slice(1).toLowerCase():cut.charAt(0).toUpperCase()+cut.slice(1))}</span>${r.until?` <span class="cd">${UNTIL(r.until,r.pre||'back in ')}</span>`:''}`}
  const S=workerState(w);
  if(S.key!=='available'&&S.key!=='busy')return `<span class="nact${S.key==='user'||S.key==='pending'?' warn':''}"${S.tip?` title="${esc(S.tip)}"`:''}>${esc(S.txt)}</span>`;
  if(w.kind==='pc')return (w.inflight||0)>0?`<span class="nact info">Serving ${w.inflight}</span>`:`<span class="nact">${esc(S.txt)}</span>`;
  return (w.inflight||0)>0?`<span class="nact info num">Serving ${w.inflight}/${w.slots||0}</span>`:`<span class="nact num">${esc(S.txt)} · ${w.slots||0} slots</span>`;
}
/* Loaded models as bricks (first three, then a +N brick with the rest on hover). */
function nodeLoadedBricks(w){
  const names=(Array.isArray(w.loaded)?w.loaded:[]).map(m=>typeof m==='string'?m:m&&m.name).filter(Boolean);
  if(!names.length)return '';
  const more=names.slice(3);
  return '<div class="node-bricks">'+names.slice(0,3).map(n=>modelBadge(n,{size:'xs',title:'loaded now'})).join('')
   +(more.length?'<span class="bk xs bk-x" title="'+esc(more.join(', '))+'"><span class="bk-n">+'+more.length+'</span></span>':'')+'</div>';
}
function renderNodeList(servers,wmatch,smatchF,stf){
  const now=NODES.ts,list=[];
  servers.forEach(s=>{const smatch=smatchF(s);s.workers.filter(w=>wmatch(w)||(smatch&&!stf)).forEach(w=>list.push({s,w}))});
  list.sort((a,b)=>compareWorkers(a.w,b.w));
  const rows=list.map(({s,w})=>{
    const S=workerState(w),i=wInfo(w);
    const label=w.kind==='pc'?'PC':(workerGpus(w).length===1?`GPU${workerGpus(w)[0].index==null?'':' '+workerGpus(w)[0].index}`:'GPU host');
    const port=(String(w.url||'').match(/:(\d+)$/)||[])[1];
    const addr=[w.ip,w.kind!=='pc'&&port?':'+port:'',w.agent||w.version||''].filter(Boolean).join(' · ');
    return `<tr class="wrow nrow ws-${S.key}" data-k="w:${esc(s.key)}:${esc(w.name)}">
      <td class="c-name" data-label="Name"><div class="wcell">${statusDot(S.key)}<div class="ell"><b>${enrolledDevice(w)?deviceLink(enrolledDevice(w)):esc(w.name)}</b><span class="sub">${esc(label)} · ${esc(s.name)}</span></div></div></td>
      <td class="c-st" data-label="Status"><div class="nstat">${workerStatusCell(w)}${nodeActivity(w,now)}</div></td>
      <td class="c-gpu hide-sm" data-label="GPU"><span class="gpu-chip" title="${esc(i.gpu)}">${esc(i.gpu)}</span></td>
      <td class="c-vram" data-label="VRAM">${i.used!=null?vbar(i.used,i.tot):`<div class="ib"><span class="vram-chip num">${i.tot!=null?i.tot+' GB':'—'}</span></div>`}</td>
      <td class="c-util r num" data-label="Usage / success"><span class="ml">util </span>${usageBar('gpu_util',i.util)}${workerGpus(w).map(g=>hostSuccess(w,g)).join('')||successCell({})}</td>
      <td class="c-mod" data-label="Models / tests">${nodeLoadedBricks(w)}${modelChip(w)}${hostTested(w)}</td>
      <td class="c-seen r num" data-label="Last seen">${w.last_seen_s_ago!=null?AGO(now-w.last_seen_s_ago):'<span class="muted">—</span>'}</td>
      <td class="c-addr hide-sm mono" data-label="Address"><div class="ell">${esc(addr)||'—'}</div></td></tr>`;
  });
  setHTML($('#nt tbody'),rows.join('')||'<tr data-k="none"><td colspan="8" class="empty">No workers match.</td></tr>');
}
function toggleServerRow(row){const k=row.dataset.k;COLL.has(k)?COLL.delete(k):COLL.add(k);try{localStorage.setItem('fleet.collapsed',JSON.stringify([...COLL]))}catch(_){}renderNodes();[...document.querySelectorAll('#nt .srow')].find(r=>r.dataset.k===k)?.focus({preventScroll:true})}
$('#nt tbody').addEventListener('click',e=>{if(e.target.closest('button,a,input,select,textarea,[role=menu]'))return;const row=e.target.closest('.srow');if(row)toggleServerRow(row)});
$('#nt tbody').addEventListener('keydown',e=>{if(e.target.matches('.srow')&&(e.key==='Enter'||e.key===' ')){e.preventDefault();toggleServerRow(e.target)}});
document.querySelectorAll('#nt th.sortable').forEach(th=>{th.classList.remove('sortable');if(th.dataset.k==='util'){th.setAttribute('aria-sort','descending');th.title='Always sorted by measured GPU utilization, highest first; unknown last'}});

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
  $('#ct tbody').innerHTML=rows.map(({h,m},i)=>`<tr><td><span class="tag">${esc(h.name)}</span></td><td><b>${modelBadge(m.name)}</b></td>
    <td class="hide-sm muted">${esc(m.params||'?')} · ${esc(m.quant||'?')} · ${esc(m.family||'')}</td><td class="r num">${m.size_gb} GB</td>
</tr>`).join('')||'<tr><td colspan="5" class="empty">No models.</td></tr>';
}
let DEV={devices:[],controllers:[]},DEV_RECEIVED=performance.now(),DEV_FETCH_FAILED=false;
const stateLabels={gizmo_available:'Gizmo available',installer_ok:'installer OK',heartbeat_online:'heartbeat online',inference_ready:'inference ready',user_active:'user active'};
function shortGpuName(n){return String(n||'GPU').replace(/\((?:TM|R)\)/gi,'').replace(/\b(?:NVIDIA|GeForce|AMD|Radeon|Laptop GPU|Laptop|Mobile|Graphics)\b/gi,'').replace(/\s+/g,' ').trim()||'GPU'}
function gpuLabel(n){return `<span class="gpu-name" title="${esc(n||'GPU not collected')}">${esc(shortGpuName(n))}</span>`}
function stateText(d){return Object.entries(stateLabels).map(([k,v])=>v+': '+(d.states[k]===true?'yes':d.states[k]===false?'no':'unknown')).join(' · ')}
function stateIcons(d){return Object.entries(stateLabels).map(([k,v])=>{
  const value=d.states?.[k],txt=v+': '+(value===true?'yes':value===false?'no':'unknown');
  const color=value==null?'muted':k==='user_active'?(value?'warn':'good'):(value?'good':'bad');
  const symbol={gizmo_available:'G',installer_ok:'I',heartbeat_online:'H',inference_ready:'▶',user_active:'U'}[k];
  return `<span class="state-ico ${color}" role="img" title="${esc(txt)}" aria-label="${esc(txt)}">${symbol}</span>`;
}).join('')}
function stateCell(key,detail,labelOverride){
  const names={available:'Ready',user:'In use by its user',busy:'Serving',offline:'Offline',circuit:'Error',demoted:'Demoted',pending:'Not collected',ok:'Passed',error:'Failed',idle:'Not tested',skipped:'Skipped',running:'Running',queued:'Queued'};
  const label=labelOverride||names[key]||key,color=['available','ok'].includes(key)?'good':['user','busy','running','queued'].includes(key)?'warn':['offline','circuit','error','demoted'].includes(key)?'bad':'muted';
  const symbol={available:'✓',ok:'✓',user:'◒',busy:'◷',running:'◷',queued:'⋯',offline:'○',circuit:'!',error:'!',demoted:'↓',pending:'?',idle:'—',skipped:'↷'}[key]||'●';
  const text=label+(detail?' · '+detail:'');
  return `<button type="button" class="state-ico status-trigger ${color}" data-status-detail="${esc(text)}" aria-label="${esc(text)}" aria-expanded="false" aria-controls="status-popover" title="${esc(text)}">${symbol}</button>`;
}
function workerStatusCell(h){
  const state=workerState(h),device=enrolledDevice(h),reason=reasonOf(h,Date.now()/1000),states=device?.states||{};
  const heartbeat=states.heartbeat_online??h.online,ready=states.inference_ready??h.inference_ready;
  const detail=[reason?.txt,'Heartbeat: '+(heartbeat===true?'online':heartbeat===false?'offline':'unknown'),'Inference: '+(ready===true?'ready':ready===false?'not ready':'not tested yet')].filter(Boolean).join(' · ');
  return stateCell(state.key==='available'&&ready===false?'pending':state.key,detail,state.txt);
}
const statusPopover=document.createElement('div');statusPopover.id='status-popover';statusPopover.setAttribute('popover','manual');statusPopover.setAttribute('role','tooltip');document.body.append(statusPopover);
let statusAnchor=null,statusPinned=false;
function closeStatusPopover(){if(statusPopover.matches(':popover-open'))statusPopover.hidePopover();statusAnchor?.setAttribute('aria-expanded','false');statusAnchor?.removeAttribute('aria-describedby');statusAnchor=null;statusPinned=false}
function openStatusPopover(button,pinned=false){
  closeStatusPopover();statusAnchor=button;statusPinned=pinned;statusPopover.textContent=button.dataset.statusDetail;button.setAttribute('aria-expanded','true');button.setAttribute('aria-describedby','status-popover');statusPopover.showPopover();
  const rect=button.getBoundingClientRect(),box=statusPopover.getBoundingClientRect();statusPopover.style.left=Math.max(8,Math.min(rect.left,innerWidth-box.width-8))+'px';statusPopover.style.top=Math.max(8,Math.min(rect.bottom+8,innerHeight-box.height-8))+'px';
}
document.addEventListener('pointerover',event=>{const button=event.target.closest('.status-trigger');if(button&&!statusPinned&&button!==statusAnchor)openStatusPopover(button)});
statusPopover.addEventListener('pointerleave',()=>{if(!statusPinned)closeStatusPopover()});
document.addEventListener('pointerout',event=>{if(!statusPinned&&event.target.closest('.status-trigger')&&!statusPopover.contains(event.relatedTarget)&&!statusAnchor?.contains(event.relatedTarget))closeStatusPopover()});
document.addEventListener('focusin',event=>{const button=event.target.closest('.status-trigger');if(button&&!statusPinned)openStatusPopover(button)});
document.addEventListener('focusout',event=>{if(!statusPinned&&event.target.closest('.status-trigger'))closeStatusPopover()});
document.addEventListener('click',event=>{const button=event.target.closest('.status-trigger');if(button){const closing=statusPinned&&statusAnchor===button;if(closing)closeStatusPopover();else openStatusPopover(button,true)}else if(!statusPopover.contains(event.target))closeStatusPopover()});
document.addEventListener('keydown',event=>{if(event.key==='Escape')closeStatusPopover()});
window.addEventListener('scroll',closeStatusPopover,true);window.addEventListener('resize',closeStatusPopover);
function stateLegend(){return '<div class="state-legend"><span>G Gizmo · I installer · H heartbeat · ▶ inference · U user</span><span class="good">● online / ready</span><span class="warn">● busy / reserved</span><span class="bad">● offline / error</span><span class="muted">● unknown</span></div>'}
function deviceState(d){const s=d.states||{};return s.user_active===true?'user':d.inflight>0?'busy':s.heartbeat_online===false?'offline':s.inference_ready===false?'circuit':s.inference_ready===true?'available':'pending'}
function deviceLink(d,label){return `<a href="#device/${encodeURIComponent(d.id)}">${esc(label||d.name||d.id)}</a>`}
function gpuLink(d,g){return `<a href="#gpu/${encodeURIComponent(d.id)}/${g.index==null?'unknown':encodeURIComponent(g.index)}">GPU ${g.index??'—'} · ${gpuLabel(g.name)}</a>`}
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
  const text=known?(total===null?value.toFixed(0)+'%':amount(value)+' / '+amount(total)):'telemetry missing';
  return `<div class="usage-bar" data-metric="${metric}" data-level="${level}"><span>${label}: ${text}</span><i style="width:${pct===null?0:Math.max(0,Math.min(100,pct))}%"></i></div>`;
}
function deviceCard(d){
  const val=(v,unit)=>v==null?'not collected':esc(v)+' '+unit;
  return `<article class="card device-card" data-k="${esc(d.id)}"><div class="device-heading">${statusDot(deviceState(d))}<b>${deviceLink(d)}</b><span class="muted">${esc(d.site||'—')} · ${esc(d.kind)}</span></div>
    <div class="device-states">${stateIcons(d)}${d.inflight>0?'<span class="state-ico warn" role="img" title="busy" aria-label="busy">↻</span>':''}</div><p class="muted">Heartbeat: ${d.states?.heartbeat_online===true?'online':d.states?.heartbeat_online===false?'offline':'unknown'} · Inference: ${d.states?.inference_ready===true?'ready':d.states?.inference_ready===false?'not ready':'unknown'}</p>
    ${(d.gpus||[]).map(g=>`<div class="gpu"><div class="gpu-chip">${gpuLink(d,g)}</div><div>${successCell(g)}</div>${usageBar('gpu_util',g.gpu_util_pct)}<span class="vram-chip">VRAM ${val(g.vram_used_mb,'MB')} / ${val(g.vram_total_mb,'MB')}</span><div class="gpu-readings">Temp ${val(g.gpu_temp_c,'°C')}</div></div>`).join('')||(d.backend==='llama_server'?'<div class="gpu"><span class="vram-chip">CPU + RAM server (llama-server, /v1 API)</span>'+flOffChip()+'</div>':'<div class="empty">GPU inventory not collected</div>')}
    <footer class="device-footer"><a class="models-chip" href="#device/${encodeURIComponent(d.id)}">${esc(inventoryLabel(d))}</a><span>${val(d.tokens_per_s,'tok/s')}</span></footer>
    ${lastTested(d)}</article>`;
}
function renderDeviceGrid(el,devices){setHTML(el,stateLegend()+devices.map(deviceCard).join('')+(devices.length?'':'<div class="empty">No device inventory available.</div>'))}
async function refreshDevices(){
  try{const r=await fetch('/gpu/devices',{cache:'no-store'});if(!r.ok)throw Error('Device inventory unavailable');DEV=await r.json();DEV_FETCH_FAILED=false;DEV_RECEIVED=performance.now();for(const d of DEV.devices){d._receivedAt=DEV_RECEIVED;d.models=(d.models||[]).filter(m=>!isCloudModelName(m.name))}refreshDetailInventory();if(tab==='tests')renderTests();if(tab==='overview')renderHosts();if(tab==='nodes')renderNodes()}
  catch(e){DEV_FETCH_FAILED=true;setText($('#hostsnote'),'Device inventory unavailable');setText($('#nnote'),'Device inventory unavailable');if(tab==='tests')renderTests();refreshDetailInventory()}
}
function eventDeviceLinks(e,host){
  let trace={};try{trace=JSON.parse(e.why||'{}')}catch(_){}
  const identity=trace.actual?.device||trace.selected?.device;
  const d=DEV.devices.find(d=>identity?d.id===identity:d.host_label===host);
  if(!d)return esc(host||'—');
  const gpu=trace.actual?.gpu;
  return deviceLink(d)+(gpu!=null?` · <a href="#gpu/${encodeURIComponent(d.id)}/${encodeURIComponent(gpu)}">GPU ${esc(gpu)}</a>`:(d.gpus||[]).map(g=>' · '+gpuLink(d,g)).join(''));
}
let TEST_PRESETS=[{id:'ping',label:'Quick ping',prompt:'Reply with OK'}],TEST_RESULTS=new Map(),TEST_PENDING=new Set(),TEST_BUSY=false,TEST_STOP=false;
const testKey=(device,model)=>JSON.stringify([device,model]);
function testRunMeta(result,meta={}){
  const stamp=value=>Number.isFinite(value)?value*1000:typeof value==='string'&&Number.isFinite(Date.parse(value))?Date.parse(value):null;
  const finished=stamp(result.finished_at_iso??result.finished_at??result.finished);
  const started=stamp(result.started_at_iso??result.started_at??result.started);
  return {id:meta.id??result._uiRun?.id??result.batch_id??null,started:meta.started??result._uiRun?.started??started??(finished!==null&&Number.isFinite(result.elapsed_ms)?finished-result.elapsed_ms:finished)};
}
const TEST_DEFERRED=new Map();
function testResultCanReplace(current,result,next){
  if(!current)return true;
  const previous=testRunMeta(current),same=next.id&&previous.id&&next.id===previous.id;
  const rank=value=>value.queued?0:value.running||value.pending?1:2;
  if(same)return rank(result)>=rank(current);
  if(previous.started!==null)return next.started!==null&&next.started>previous.started;
  return next.started!==null;
}
function mergeTestResult(key,result,meta={}){
  const next=testRunMeta(result,meta),candidate={...result,_uiRun:next};
  if(TEST_PENDING.has(key)){
    if(testResultCanReplace(TEST_DEFERRED.get(key),candidate,next))TEST_DEFERRED.set(key,candidate);
    return false;
  }
  if(!testResultCanReplace(TEST_RESULTS.get(key),candidate,next))return false;
  TEST_RESULTS.set(key,candidate);return true;
}
function isCloudModelName(name){const n=String(name||'').replace(/-ctx\d+k$/i,'');return n.endsWith(':cloud')||n.endsWith('-cloud')||n.includes(':cloud-')}
function testModelAllowed(d,m){return !isCloudModelName(m?.name)&&!(Number.isFinite(d?.model_limit_bytes)&&Number.isFinite(m?.size)&&m.size>d.model_limit_bytes)}
function testPairs(){return DEV.devices.filter(d=>d.kind!=='controller'&&inventoryVerified(d)&&($('#t-controller-filter').value==='*'||(d.controller?.id||'')===$('#t-controller-filter').value)).flatMap(d=>(d.models||[]).filter(m=>testModelAllowed(d,m)).map(m=>({d,m})))}
function testAction(d,m){const r=TEST_RESULTS.get(testKey(d.id,m.name));return `<button role="menuitem" class="btn t-test" ${TEST_PENDING.has(testKey(d.id,m.name))||r?.running||r?.queued?'disabled':''}>Test</button>`}
function testPresentation(r){
  if(!r)return {state:'idle',label:'Not tested',reason:'Run a test to check this model on this device.'};
  if(r.queued)return {state:'queued',label:'Queued',reason:'Waiting for an execution slot.'};
  if(r.running)return {state:'running',label:'Running',reason:r.pending?'Waiting for the server result.':'Test in progress.'};
  const skipped=['skipped','cancelled','interrupted'].includes(r.status)||['cancelled','interrupted','not_applicable'].includes(r.error?.code);
  const reason=typeof r.error==='string'?r.error:r.error?.message||r.error?.code;
  if(skipped)return {state:'skipped',label:'Skipped',reason:reason||'This test did not complete.'};
  if(r.ok)return {state:'ok',label:'Passed',reason:r.operation==='embed'?'Embedding request completed.':'Model request completed.'};
  return {state:'error',label:'Failed',reason:reason||'The server did not provide an error reason. Open details for the recorded response.'};
}
function testEmbeddingDetails(r){
  if(r?.operation!=='embed')return '';
  const e=r.embedding||{},s=e.similarities||{};
  const fields=[['Dimensions',e.dimensions],['Embedding count',e.count],['Related similarity',s.related],['Unrelated A similarity',s.unrelated_a],['Unrelated B similarity',s.unrelated_b]];
  return '<div class="test-embedding"><h4>Embedding result</h4><dl>'+fields.filter(([,v])=>Number.isFinite(v)).map(([k,v])=>'<dt>'+esc(k)+'</dt><dd>'+esc(k.includes('similarity')?v.toFixed(4):v)+'</dd>').join('')+'</dl><p class="muted">Similarity scores are reported measurements, not a quality verdict.</p></div>';
}
/* Under a test result: only what the Device and GPU columns cannot say (another device or model answered, the error). */
function testWhereHTML(d,m,r){
  if(!r||r.running||r.queued)return '';
  const a=r.actual||{},sel=r.selected||{},name=id=>{const x=DEV.devices.find(v=>v.id===id);return x?(x.name||x.id):id};
  const selDev=sel.device||d.id,actDev=a.device||null,mismatch=actDev&&actDev!==selDev;
  const modelMismatch=a.model&&a.model!==m.name;
  const neutral=['skipped','cancelled','interrupted'].includes(r.status)||['cancelled','interrupted','not_applicable'].includes(r.error?.code);
  let err=r.error?(typeof r.error==='string'?r.error:[r.error.code,r.error.message].filter(Boolean).join(': ')):'';
  if(neutral)err=String(err).replace(/^not_applicable:\s*/,'');
  const errClass=neutral?'t-note':'t-err';
  const bits=[mismatch?`<span class="warn">answered by <b class="warn">${esc(name(actDev))}</b></span>`:'',modelMismatch?`<span class="warn">answered as ${esc(a.model)}</span>`:'',err?`<span class="${errClass}">${esc(err)}</span>`:''].filter(Boolean);
  return bits.length?`<div class="t-where">${bits.join('')}</div>`:'';
}
/* Tests tab GPU column: one badge per GPU with a small static GPU board (the Live card look: board, fins, fan),
   the short name, VRAM, and a colour by class (flagship / high-end / mid-range / entry, AMD, Intel).
   After a finished test it narrows to the GPU that answered; when that GPU is not confirmed the badge goes muted
   and dashed with a "?" whose tooltip says why. */
const TG_TIER={x:'Flagship class',hi:'High-end class',mid:'Mid-range class',lo:'Entry class',amd:'AMD',intel:'Intel',na:'Class unknown'};
function gpuTier(name,mb){
  const n=String(name||'');
  if(/\b(?:AMD|Radeon)\b|\bRX\s?\d{3,4}/i.test(n))return 'amd';
  if(/\bIntel\b|\bArc\b/i.test(n))return 'intel';
  if(/\b(?:A100|H100|H200|B200|L40S?|RTX\s*A6000|RTX\s*6000)\b/i.test(n))return 'x';
  const m=n.match(/\b(GTX|RTX)\s*(\d{3,4})/i);
  if(m){if(m[1].toUpperCase()==='GTX')return 'lo';const s=+m[2]%100;return s>=90?'x':s>=70?'hi':s>=60?'mid':'lo'}
  const gb=Number(mb)/1024;return !(gb>0)?'na':gb>=20?'x':gb>=12?'hi':gb>=8?'mid':'lo';
}
const TG_GFX=(()=>{let b='';for(let i=0;i<5;i++)b+='<path transform="rotate('+(i*72)+')" d="M0-2.2C2.6-3 4.6-6.2 2.9-9.8C.9-9.2-.8-6.6 0-2.2Z"/>';return '<span class="tg-gfx" aria-hidden="true"><span class="tg-fan"><svg viewBox="-11 -11 22 22">'+b+'<circle r="2.4"/></svg></span></span>'})();
function testGpuBadge(g,o){
  g=g||{};o=o||{};
  const mb=g.vram_total_mb??g.memory_total_mb,tier=gpuTier(g.name,mb);
  const label=g.name?shortGpuName(g.name):g.index!=null?'GPU '+g.index:'GPU';
  const vram=Number.isFinite(mb)&&mb>0?Math.round(mb/1024)+' GB':'';
  const tip=[g.name||'GPU name not reported',g.index!=null?'GPU '+g.index:'',vram?vram+' VRAM':'VRAM not reported',TG_TIER[tier],o.why||''].filter(Boolean).join(' · ');
  return '<span class="tg tg-'+tier+(o.unsure?' tg-unsure':'')+'" title="'+esc(tip)+'">'+TG_GFX
   +(o.multi&&g.index!=null?'<span class="tg-i" aria-label="GPU '+esc(g.index)+'">'+esc(g.index)+'</span>':'')
   +'<span class="tg-n">'+esc(label)+'</span>'+(vram?'<span class="tg-v">'+vram+'</span>':'')
   +(o.unsure?'<span class="tg-q" aria-hidden="true">?</span><span class="tg-sr">, GPU not confirmed</span>':'')+'</span>';
}
function testGpuCell(d,r){
  const gs=(d.gpus||[]).filter(g=>g&&typeof g==='object'),multi=gs.length>1,list=x=>'<span class="tg-list">'+x+'</span>';
  const a=r&&!r.running&&!r.queued&&!r.pending?(r.actual||{}):null;
  if(!gs.length&&a?.gpu==null)return list('<span class="tg tg-na tg-none" title="This device did not report a GPU">'+TG_GFX+'<span class="tg-n">not collected</span></span>');
  if(!a)return list(gs.map(g=>testGpuBadge(g,{multi})).join(''));
  const other=a.device&&a.device!==((r.selected||{}).device||d.id);
  if(a.gpu!=null&&!other)return list(testGpuBadge(gs.find(g=>String(g.index)===String(a.gpu))||{index:a.gpu},{multi,why:'Answered on this GPU (reported by the test)'}));
  if(!other&&gs.length===1&&a.device===d.id)return list(testGpuBadge(gs[0],{why:"The only GPU on this device; the test was answered by this device's endpoint"}));
  const why=other?'Another device answered this test (see Result), so this GPU did not':!a.device?'The device that answered was not confirmed':'Which of these GPUs answered was not reported';
  return list(gs.map(g=>testGpuBadge(g,{multi,unsure:true,why})).join(''));
}
function renderTestKpis(pairs){
  const rs=pairs.map(({d,m})=>TEST_RESULTS.get(testKey(d.id,m.name))).filter(Boolean);
  const v=rs.map(testPresentation),n=k=>v.filter(x=>x.state===k).length;
  const lat=rs.filter(r=>r.ok&&Number.isFinite(r.elapsed_ms)).map(r=>r.elapsed_ms);
  const avg=lat.length?lat.reduce((a,b)=>a+b,0)/lat.length:null;
  setHTML($('#t-kpis'),[
    kpi('Inventory pairs',fmtN(pairs.length),'device × model pairs with a verified inventory'),
    kpi('Passed',fmtN(n('ok')),rs.length?Math.round(100*n('ok')/rs.length)+'% of '+rs.length+' tested':'no results yet','',n('ok')?'good':''),
    kpi('Failed',fmtN(n('error')),n('skipped')?n('skipped')+' skipped / cancelled':'latest result per pair','',n('error')?'bad':''),
    kpi('Running / queued',`${n('running')}<small> / ${n('queued')}</small>`,'this browser and active batches','',n('running')?'info':''),
    kpi('Average latency',avg==null?'—':fmtMs(avg),lat.length?'mean of '+lat.length+' passed tests':'no passed tests with a latency'),
  ].join(''));
}
function renderTests(){
  const body=$('#t-table tbody'),active=document.activeElement;
  const focusDetail=active?.closest('.t-detail');
  const focusRow=active?.closest('.t-row')||focusDetail?.previousElementSibling,focusKey=focusRow?testKey(focusRow.dataset.device,focusRow.dataset.modelRow):null;
  const openDetails=new Set([...body.querySelectorAll('.t-detail details[open]')].map(d=>{const r=d.closest('.t-detail').previousElementSibling;return testKey(r.dataset.device,r.dataset.modelRow)}));
  const focusIndex=focusRow?[...focusRow.querySelectorAll('a,button,[tabindex]')].indexOf(active):-1;
  const expanded=new Set([...body.querySelectorAll('.t-row[aria-expanded="true"]')].map(r=>testKey(r.dataset.device,r.dataset.modelRow)));
  renderTestKpis(testPairs());
  body.innerHTML=prepareRows(testPairs().map(({d,m})=>{
    const r=TEST_RESULTS.get(testKey(d.id,m.name)),view=testPresentation(r),state=view.state;
    const finished=r?.finished_at_iso||(Number.isFinite(r?.finished_at)?new Date(r.finished_at*1000).toISOString():null);
    const detail=r?JSON.stringify({selected:{...r.selected,gpu:d.gpus,digest:m.digest},actual:r.actual,operation:r.operation,model:r.model,digest:r.digest,confirmation:r.actual?.confirmation,finished_at_iso:finished,elapsed_ms:r.elapsed_ms,ttft_ms:r.operation==='embed'?undefined:r.ttft_ms,embedding:r.embedding,error:r.error},null,2)+'\n\n'+(r.response||''):'No test has been run for this device and model.';
    return `<tr class="t-row" data-device="${esc(d.id)}" data-model-row="${esc(m.name)}" data-status="${state}" tabindex="0" aria-expanded="false">
      <td data-label="Device" title="${esc(d.model_limit_reason||'')}">${statusDot(deviceState(d))} ${deviceLink(d)}</td><td data-label="GPU">${testGpuCell(d,r)}</td><td data-label="Model">${modelBadge(m.name)}</td>
      <td data-label="Result">${stateCell(state,view.reason+(finished&&!Number.isNaN(Date.parse(finished))?' · Finished: '+new Date(finished).toLocaleString():''),view.label)}${testWhereHTML(d,m,r)}</td>
      <td data-label="Latency">${Number.isFinite(r?.elapsed_ms)?esc(r.elapsed_ms)+' ms':'—'}</td><td data-label="Generation speed">${r?.operation==='embed'?'<span class="muted">Embedding</span>':Number.isFinite(r?.tokens_per_s)?r.tokens_per_s.toFixed(1)+' tok/s':'—'}</td>
      <td>${testAction(d,m)}</td></tr><tr class="t-detail hide"><td colspan="7"><div class="test-result-detail"><h4>${esc(view.label)}</h4><p>${esc(view.reason)}</p>${testEmbeddingDetails(r)}<details><summary>Technical details</summary><pre>${esc(detail)}</pre></details></div></td></tr>`;
  }).join(''));
  for(const row of body.querySelectorAll('.t-row'))if(expanded.has(testKey(row.dataset.device,row.dataset.modelRow))){row.setAttribute('aria-expanded','true');row.nextElementSibling?.classList.remove('hide')}
  for(const row of body.querySelectorAll('.t-row'))if(openDetails.has(testKey(row.dataset.device,row.dataset.modelRow))){const details=row.nextElementSibling?.querySelector('details');if(details)details.open=true}
  if(focusKey){const row=[...body.querySelectorAll('.t-row')].find(r=>testKey(r.dataset.device,r.dataset.modelRow)===focusKey);if(row){const target=focusDetail?row.nextElementSibling?.querySelector('summary'):focusIndex<0?row:row.querySelectorAll('a,button,[tabindex]')[focusIndex];target?.focus({preventScroll:true})}}
  if(DEV_FETCH_FAILED)body.insertAdjacentHTML('beforeend','<tr><td colspan="7">Device inventory could not be refreshed. Model availability is unverified until a fresh response arrives.</td></tr>');
  const unknown=DEV.devices.filter(d=>d.kind==='pc'&&!inventoryVerified(d));
  if(unknown.length)body.insertAdjacentHTML('beforeend','<tr><td colspan="7">Inventory unavailable or stale: '+unknown.map(d=>esc(d.name||d.id)).join(', ')+'. Tests require fresh device model inventory.</td></tr>');
}
async function loadDevices(){
  await refreshDevices();
  const c=$('#t-controller-filter'),old=c.value;
  c.innerHTML='<option value="*">All devices</option><option value="">Home servers</option>'+DEV.controllers.map(c=>`<option value="${esc(c.id)}">${esc(c.name)}</option>`).join('');
  if([...c.options].some(o=>o.value===old))c.value=old;
  try{const r=await fetch('/gpu/tests/latest');if(r.ok)for(const x of (await r.json()).results)mergeTestResult(testKey(x.selected.device,x.model),x)}catch(_){}
  try{const r=await fetch('/gpu/test/presets');if(r.ok)TEST_PRESETS=(await r.json()).presets}catch(_){}
  const p=$('#t-preset'),selected=p.value;
  p.innerHTML=TEST_PRESETS.map(x=>`<option value="${esc(x.id)}">${esc(x.label)}</option>`).join('')+'<option value="custom">Custom</option>';
  if([...p.options].some(o=>o.value===selected))p.value=selected;
  renderTests();
}
$('#t-preset').onchange=()=>$('#t-prompt').classList.toggle('hide',$('#t-preset').value!=='custom');
$('#t-controller-filter').onchange=renderTests;
async function runTestPair({d,m},batchId){
  d=DEV.devices.find(current=>current.id===d.id);if(!inventoryVerified(d)||!d.models.some(current=>current.name===m.name)){$('#t-single-status').textContent='Inventory changed or expired. Refresh devices before testing.';renderTests();return}
  const key=testKey(d.id,m.name);if(TEST_PENDING.has(key))return;TEST_PENDING.add(key);const execution={id:batchId||'manual-'+Date.now()+'-'+Math.random().toString(36).slice(2),started:Date.now()};TEST_RESULTS.set(key,{running:true,pending:true,_uiRun:execution});$('#t-single-status').textContent=d.name||d.id;$('#t-single-status').append(' · '+m.name+' · waiting for server result');renderTests();
  const preset=$('#t-preset').value;
  const body={batch_id:batchId,device:d.id,controller:d.controller?.id||null,model:m.name,timeout_s:120,manual:true,...(preset==='custom'?{prompt:$('#t-prompt').value}:{preset})};
  const started=performance.now(),abort=new AbortController(),timer=setTimeout(()=>abort.abort(),125000);
  try{const r=await fetch('/gpu/test',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body),signal:abort.signal});let j=null;try{j=JSON.parse(await r.text())}catch(_){j={ok:false,error:{code:'http_'+r.status,message:'Server returned HTTP '+r.status+' (non-JSON response)'}}}if(!r.ok){const error=typeof j.error==='object'?j.error:{code:'http_'+r.status,message:typeof j.error==='string'?j.error:'Test request returned HTTP '+r.status};TEST_RESULTS.set(key,{...j,ok:false,error,finished_at_iso:new Date().toISOString(),elapsed_ms:Math.round(performance.now()-started)})}else TEST_RESULTS.set(key,j)}
  catch(e){TEST_RESULTS.set(key,{ok:false,selected:{device:d.id,controller:d.controller?.id||null},model:m.name,finished_at_iso:new Date().toISOString(),elapsed_ms:Math.round(performance.now()-started),error:{code:e.name==='AbortError'?'timeout':'request_failed',message:e.name==='AbortError'?'The browser stopped waiting for the test response. The server may still be running it.':String(e)}})}
  finally{clearTimeout(timer);const completed=TEST_RESULTS.get(key);TEST_RESULTS.set(key,{...completed,_uiRun:execution});TEST_PENDING.delete(key);const deferred=TEST_DEFERRED.get(key);TEST_DEFERRED.delete(key);if(deferred)mergeTestResult(key,deferred);const result=TEST_RESULTS.get(key);$('#t-single-status').textContent=(d.name||d.id)+' · '+m.name+' · '+(result?.ok?'passed':result?.error?.message||'failed');renderTests()}
}
// Reusable progress view: all execution and queues are owned by the API.
function testProgressSegments(rows){
  const order=[['ok','Passed'],['interrupted','Interrupted'],['cancelled','Cancelled'],['skipped','Skipped'],['running','Running'],['queued','Queued'],['unknown','Unknown'],['failed','Failed']];
  const counts=Object.fromEntries(order.map(([key])=>[key,0]));
  for(const row of rows)counts[Object.hasOwn(counts,row.status)?row.status:'unknown']++;
  const summary=order.filter(([key])=>counts[key]).map(([key,label])=>counts[key]+' '+label.toLowerCase()).join(' · ')||'No tests';
  return `<div class="test-segments" role="img" aria-label="${esc(summary)}">${order.filter(([key])=>counts[key]).map(([key,label])=>`<span class="segment-${key}" style="width:${counts[key]/rows.length*100}%" title="${counts[key]} ${label.toLowerCase()}"></span>`).join('')}</div><div class="test-segment-legend">${order.filter(([key])=>counts[key]).map(([key,label])=>`<span><i class="segment-${key}" aria-hidden="true"></i>${counts[key]} ${label.toLowerCase()}</span>`).join('')||'<span>No tests</span>'}</div>`;
}
function testProgressDevice(row,index){
  const controller=row.controller?.id||row.controller||row.body?.controller||'';
  const device=row.device||row.body?.device;
  return {key:device?JSON.stringify([controller,device]):'unidentified-'+index,label:device||'Device not reported',controller};
}
const TestProgress={state:null,minimized:false,timer:null,
  render(state){
    this.state=state;const rows=state.rows,done=rows.filter(r=>['ok','failed','interrupted','cancelled','skipped'].includes(r.status)).length;
    TEST_BUSY=state.status==='running';$('#t-run-all').disabled=TEST_BUSY;$('#t-stop').disabled=!TEST_BUSY||!!state.stop_requested;$('#t-modal-stop').disabled=!TEST_BUSY||!!state.stop_requested;
    const text=`${done} of ${rows.length} completed · ${Math.floor(((state.finished||Date.now()/1000)-state.started))}s · ${state.stop_requested&&state.status==='running'?'stopping — waiting for running tests':state.status}`;
    $('#t-progress').textContent=text;$('#t-modal-count').textContent=text;$('#t-pill').textContent=text;
    $('#t-modal-progress').innerHTML=testProgressSegments(rows);
    const lanes=new Map();rows.forEach((row,index)=>{const target=testProgressDevice(row,index);if(!lanes.has(target.key))lanes.set(target.key,{...target,rows:[]});lanes.get(target.key).rows.push(row)});
    $('#t-lanes').innerHTML=[...lanes.values()].map(lane=>{const current=lane.rows.filter(r=>r.status==='running');return `<div class="t-lane" data-device="${esc(lane.label)}"><b>${esc(lane.label)}</b> ${current.length?'<span class="t-spinner" aria-label="Running"></span>':''}<p>${current.length?current.map(r=>modelBadge(r.model)).join(' '):'No test running'}</p>${testProgressSegments(lane.rows)}</div>`}).join('');
    for(const row of rows){
      const key=testKey(row.device,row.model),meta={id:state.batch_id,started:Number.isFinite(state.started)?state.started*1000:null};
      if(row.result)mergeTestResult(key,row.result,meta);
      else if(['running','queued'].includes(row.status))mergeTestResult(key,{running:row.status==='running',queued:row.status==='queued'},meta);
      else if(['cancelled','interrupted'].includes(row.status))mergeTestResult(key,{ok:false,status:'skipped',finished_at:state.finished,error:{code:row.status,message:'Test '+row.status}},meta);
    }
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
  if(!rows.length)return;
  if(single){await runTestPair(rows[0]);return}
  if(TEST_BUSY)return;
  TEST_BUSY=true;$('#t-run-all').disabled=true;
  try{
    const preset=$('#t-preset').value,body={source:'test_all',targets:rows.map(({d,m})=>({device:d.id,model:m.name})),manual:true,timeout_s:120,...(preset==='custom'?{prompt:$('#t-prompt').value}:{preset})};
    const response=await fetch('/gpu/test/batches',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
    let state=null;try{state=JSON.parse(await response.text())}catch(_){state={error:{code:'http_'+response.status,message:'Server returned HTTP '+response.status+' (non-JSON response)'}}}if(!response.ok)throw Error((typeof state?.error==='string'?state.error:state?.error?.message)||'Could not start batch');TestProgress.minimized=false;await TestProgress.attach(state);
  }catch(e){TEST_BUSY=false;$('#t-progress').textContent=String(e)}finally{$('#t-run-all').disabled=TEST_BUSY}
}
$('#t-run-all').onclick=()=>runTestRows(testPairs());
$('#t-stop').onclick=()=>TestProgress.stop();
async function reattachTests(){try{const r=await fetch('/gpu/test/batches/active');if(r.ok){const state=(await r.json()).batches[0];if(state)await TestProgress.attach(state)}}catch(_){}}
reattachTests();
$('#t-table').onclick=e=>{
  const row=e.target.closest('.t-row');if(!row||e.target.closest('a,.row-menu,.status-trigger'))return;
  if(e.target.closest('.t-test')){const pair=testPairs().find(({d,m})=>d.id===row.dataset.device&&m.name===row.dataset.modelRow);if(pair)runTestRows([pair],true);return}
  const detail=row.nextElementSibling;detail.classList.toggle('hide');row.setAttribute('aria-expanded',String(!detail.classList.contains('hide')));
};
$('#t-table').onkeydown=e=>{if((e.key==='Enter'||e.key===' ')&&e.target.matches('.t-row')){e.preventDefault();e.target.click()}};
const detailMetrics={requests:'Requests / usage',errors:'Errors',success_rate:'Success rate',gpu_temp_c:'GPU temperature',gpu_util_pct:'GPU utilization',vram_used_mb:'VRAM used',tokens_per_s:'Generation speed',cpu_pct:'CPU utilization',ram_used_mb:'RAM used',ram_total_mb:'RAM total',vram_total_mb:'VRAM total'};
function detailChart(key,s,h,label=''){
  const title=(label?label+' · ':'')+detailMetrics[key],unit=s?.unit||'—';
  const start=Date.parse(h.since),end=Date.parse(h.until);
  const points=(s?.points||[]).filter(p=>Number.isFinite(Date.parse(p[0]))&&Number.isFinite(p[1])&&Date.parse(p[0])>=start&&Date.parse(p[0])<=end).sort((a,b)=>Date.parse(a[0])-Date.parse(b[0]));
  let content='<div class="detail-empty">'+(s?.collected?'No data in this time range':'Not collected')+'</div>';
  if(points.length){
    const values=points.map(p=>p[1]),lo=Math.min(0,...values),hi=unit==='%'?Math.max(100,...values):Math.max(1,...values),span=hi-lo||1;
    const format=v=>Number(v).toLocaleString(undefined,{maximumFractionDigits:1});
    const time=v=>new Date(v).toLocaleTimeString(undefined,{hour:'2-digit',minute:'2-digit'});
    const xy=points.map(p=>[48+((Date.parse(p[0])-start)/(end-start||1))*480,140-((p[1]-lo)/span)*112]);
    const gap=['gpu_temp_c','gpu_util_pct','vram_used_mb'].includes(key)?20000:(h.bucket_s||60)*1500;
    const lines=xy.slice(1).map((p,i)=>Date.parse(points[i+1][0])-Date.parse(points[i][0])<=gap?`<line class="chart-line" x1="${xy[i][0]}" y1="${xy[i][1]}" x2="${p[0]}" y2="${p[1]}" stroke="var(--cyan)" stroke-width="2.5"/>`:'').join('');
    content=`<div class="chart-value">${esc(format(points.at(-1)[1]))}<small> ${esc(unit)}</small><span class="muted" style="font-size:12px;font-weight:400"> latest</span></div>
      <svg class="detail-plot" viewBox="0 0 560 180" role="img" aria-label="${esc(title+' · '+h.range+' · '+unit+' · '+points.length+' samples; gaps are not filled')}">
      ${[0,.5,1].map(t=>`<path class="chart-grid" d="M48 ${140-t*112}H530" fill="none" stroke="var(--line)"/><text x="4" y="${144-t*112}">${esc(format(lo+t*span))}</text>`).join('')}
      ${lines}${xy.map((p,i)=>`<circle class="chart-point" cx="${p[0]}" cy="${p[1]}" r="${points.length===1?4:2}" fill="var(--cyan)"><title>${esc(new Date(points[i][0]).toLocaleString()+' · '+points[i][1]+' '+unit)}</title></circle>`).join('')}
      <text x="48" y="166">${esc(time(start))}</text><text x="530" y="166" text-anchor="end">${esc(time(end))}</text></svg>
      <div class="chart-foot muted"><span>${points.length} measured samples</span><span>Latest ${esc(new Date(points.at(-1)[0]).toLocaleString())} · local time</span></div>`;
  }
  return `<article class="card detail-chart"><h3>${esc(title)}</h3><div class="chart-meta muted">${esc(unit)} · ${esc(h.range)}</div>${content}</article>`;
}
let WORKLOADS=null,WORKLOADS_LOADING=false;
function renderWorkloads(data,error=false){
  /* Diagnostic batch rows are drawn in the top Live queue (FLEET-QUEUE block); this only stores them. */
  if(error||!data?.collected||!Array.isArray(data.items)){FQ.diagErr=true;FQ.diag=[];return}
  WORKLOADS=data;FQ.diagErr=false;FQ.diag=data.items.filter(x=>['queued','running'].includes(x.status));
}
function detailEvents(rows){
  return rows?.length?rows.map(e=>{
    let why=e.why||'';try{const t=JSON.parse(why);why=t.error?.message||t.error?.code||(t.actual?.confirmed?'Answering device: '+t.actual.device:'')||why}catch(_){}
    return `<article class="detail-event"><time>${esc(e.ts_iso||new Date(e.ts*1000).toISOString())}</time><b>${esc(e.kind)} · ${e.model?modelBadge(e.model):'—'}</b><span>Status ${esc(e.status??'—')} · ${esc(e.duration_ms??'—')} ms</span><p>${esc(why)}</p></article>`;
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
let DETAIL_DEVICE=null;
function detailInventoryHTML(d){const val=v=>esc(v??'—');return `<h3>Models confirmed by this device</h3><p>${esc(inventoryLabel(d))} · Source: ${val(d.model_inventory_source)} · Collected: ${val(d.last_seen?.inventory)}</p><div class="detail-models tbl-wrap"><table><thead><tr><th>Model</th><th>Digest</th><th>Size</th></tr></thead><tbody>${(inventoryVerified(d)?d.models||[]:[]).map(m=>`<tr><td data-label="Model">${modelBadge(m.name)}</td><td data-label="Digest" class="muted">${val(m.digest)}</td><td data-label="Size">${val(m.size)} bytes</td></tr>`).join('')||`<tr><td colspan="3">${inventoryVerified(d)?'No models installed.':esc(inventoryLabel(d))}</td></tr>`}</tbody></table></div>`}
function refreshDetailInventory(){
  const box=$('#detail-inventory');if(!box||!DETAIL_DEVICE)return;
  const current=DEV.devices.find(d=>d.id===DETAIL_DEVICE.id);
  if(current&&current._receivedAt>DETAIL_DEVICE._receivedAt)DETAIL_DEVICE=current;
  setHTML(box,detailInventoryHTML(DETAIL_DEVICE));
}
function renderDeviceDetail(d,index,route){
  DETAIL_DEVICE=d;
  const panel=$('#device-detail'),val=v=>esc(v??'—'),gs=index==null?d.gpus:(d.gpus||[]).filter(g=>String(g.index??'unknown')===index);
  panel.innerHTML=`<nav class="detail-nav"><a href="#nodes">← All computers</a>${index!=null?deviceLink(d,'Device details'):''}<a href="#tests">Run a diagnostic</a></nav>
    <h2>${val(d.name)}${index!=null?' · GPU '+val(index):''}</h2><p>${val(d.status_text)}</p>
    <dl class="detail-identity"><div><dt>Stable device ID</dt><dd>${val(d.id)}</dd></div><div><dt>Controller</dt><dd>${val(d.controller?.name)} · ${val(d.controller?.id)}</dd></div><div><dt>Site</dt><dd>${val(d.site)}</dd></div><div><dt>Host label</dt><dd>${val(d.host_label)}</dd></div><div><dt>Kind</dt><dd>${val(d.kind)}</dd></div></dl>
    <h3>Device states</h3><div class="device-states">${stateIcons(d)}</div>${stateLegend()}
    <div class="detail-grid">${Object.entries(stateLabels).map(([k,label])=>`<div><b>${esc(label)}</b><p>${d.states?.[k]===true?'Yes':d.states?.[k]===false?'No':'Unknown'}</p></div>`).join('')}</div>
    <dl class="detail-identity">${['heartbeat','inventory','gizmo'].map(k=>`<div><dt>Last seen · ${k}</dt><dd>${val(d.last_seen?.[k])}</dd></div>`).join('')}</dl>
    <h3>GPU inventory <button class="view-toggle btn" data-view-target="gpus" aria-label="Toggle grid/list view" title="Toggle grid/list view" aria-pressed="false"><svg viewBox="0 0 24 24" width="20" height="20" aria-hidden="true"><path class="view-grid" fill="none" stroke="currentColor" stroke-width="2" d="M3 3h6v6H3zM15 3h6v6h-6zM3 15h6v6H3zM15 15h6v6h-6z"/><path class="view-list" fill="none" stroke="currentColor" stroke-width="2" d="M3 5h18M3 12h18M3 19h18"/></svg></button></h3><div id="d-gpus" class="detail-grid"><div class="tbl-wrap gpu-table"><table><thead><tr><th>GPU</th><th>VRAM</th><th>Usage / success</th><th>Driver</th><th>Temperature</th></tr></thead><tbody>${(gs||[]).map(g=>`<tr><td data-label="GPU"><span class="gpu-chip">${gpuLink(d,g)}</span></td><td data-label="VRAM"><span class="vram-chip">${val(g.vram_used_mb)} / ${val(g.vram_total_mb)} MB</span></td><td data-label="Usage / success">${usageBar('gpu_util',g.gpu_util_pct)}${successCell(g)}</td><td data-label="Driver">${val(g.driver)}</td><td data-label="Temperature">${val(g.gpu_temp_c)} °C</td></tr>`).join('')||'<tr><td colspan="5">GPU inventory not collected.</td></tr>'}</tbody></table></div><div class="gpu-cards">${deviceCard({...d,gpus:gs})}</div></div>
    <p>${lastTested(d)}</p>
    <section id="detail-inventory">${detailInventoryHTML(d)}</section>
    <div class="detail-nav"><h3>Recorded history</h3><label>Time range <select id="d-range" class="in">${['1h','6h','24h','7d'].map(r=>`<option>${r}</option>`).join('')}</select></label><button id="d-refresh" class="btn">Refresh</button></div>
    <button class="view-toggle btn" data-view-target="history" aria-label="Toggle grid/list view" title="Toggle grid/list view" aria-pressed="false"><svg viewBox="0 0 24 24" width="20" height="20" aria-hidden="true"><path class="view-grid" fill="none" stroke="currentColor" stroke-width="2" d="M3 3h6v6H3zM15 3h6v6h-6zM3 15h6v6H3zM15 15h6v6h-6z"/><path class="view-list" fill="none" stroke="currentColor" stroke-width="2" d="M3 5h18M3 12h18M3 19h18"/></svg></button><p id="d-window" class="muted"></p><div id="d-charts" class="detail-grid"></div>
    <h3>Recent errors</h3><div id="d-errors">${detailEvents(d.recent_errors)}</div>
    <h3>Recent device events / logs</h3><p class="muted">Latest 100 recorded events in the selected range. Device diagnostics include failed attempts; GPU views require attribution to that GPU.</p><div id="d-events">${detailEvents(d.recent_events)}</div>`;
  $('#d-range').onchange=()=>detailHistory(d,index,route);
  $('#d-refresh').onclick=()=>detailHistory(d,index,route);
  panel.innerHTML=prepareRows(panel.innerHTML);
  applyView();
  liveTick(panel);
  detailHistory(d,index,route);
}

const routing={paused:false,initialized:false,requests:new Map(),cards:new Map(),lanes:new Map(),slots:null,stale:true,lastUpdated:null,suppressMotion:true,animations:new Set()};
const rtTerminal=e=>e.state==='finished'||e.state==='error';
const rtRank={queued:0,routed:1,started:2,finished:3,error:3};
const rtKey=(device,gpu)=>JSON.stringify([device??null,gpu==null?null:String(gpu)]);
function rtLane(e){const d=(DEV.devices||[]).find(d=>String(d.id)===String(e.device));if(!d)return rtKey(e.device,null);const g=e.gpu_index==null?null:(d.gpus||[]).find(g=>g.index!=null&&String(g.index)===String(e.gpu_index));return rtKey(d.id,g?g.index:null)}
function rtStopMotion(){for(const a of routing.animations)a.cancel();routing.animations.clear();$('#lb-board').dataset.motion='off'}
function rtAge(value){return Number.isFinite(value)?fmtMs(Math.max(0,Date.now()/1000-value)*1000):'Not sampled'}
function rtCard(e){
 const id=String(e.request_id);let card=routing.cards.get(id);
 if(!card){card=document.createElement('details');card.className='lb-request';card.dataset.requestId=id;card.innerHTML='<summary><strong></strong><span></span></summary><div class="lb-detail"></div>';routing.cards.set(id,card)}
 card.dataset.state=e.state;card.style.setProperty('--request-hue',modelHue(e.model||''));card.querySelector('summary strong').textContent=e.model||'Model not collected';
 const state={queued:'Queued',routed:'Assigned',started:'Running',finished:'Succeeded',error:'Failed'}[e.state]||e.state;
 card.querySelector('summary span').textContent=state+' · '+id.slice(0,12);
 const duration=e.latency_ms==null?'Not sampled':fmtMs(e.latency_ms),wait=e.wait_ms==null?(e.state==='queued'?rtAge(e.queued_at??e.ts):'Not sampled'):fmtMs(e.wait_ms);
 card.querySelector('.lb-detail').innerHTML='<dl>'+Object.entries({'Request':id,'State':state,'Routed device':e.device||'Device not reported','Routed GPU':e.gpu_index??'Unconfirmed','Wait':wait,'Latency':duration,...(e.started_at&&e.state==='started'?{'Elapsed':rtAge(e.started_at)}:{}),...(e.error?{'Error':typeof e.error==='string'?e.error:JSON.stringify(e.error)}:{}),...(e.fallback_from?{'Previous target':e.fallback_from}:{})}).map(([k,v])=>`<dt>${esc(k)}</dt><dd>${esc(v)}</dd>`).join('')+'</dl>';
 return card;
}
function routingLayout(){
 const defs=new Map();for(const d of DEV.devices||[]){for(const g of d.gpus||[]){if(g.index==null)continue;defs.set(rtKey(d.id,g.index),{d,g})}if(!(d.gpus||[]).some(g=>g.index!=null))defs.set(rtKey(d.id,null),{d,g:null})}
 for(const e of routing.requests.values())if(['routed','started'].includes(e.state)&&e.device!=null){const key=rtLane(e);if(!defs.has(key))defs.set(key,{d:(DEV.devices||[]).find(d=>String(d.id)===String(e.device))||{id:e.device,name:String(e.device)},g:null})}
 for(const [key,{d,g}]of defs){let lane=routing.lanes.get(key);if(!lane){lane=document.createElement('section');lane.className='lb-worker';lane.dataset.lane=key;lane.innerHTML='<header><h4></h4><p></p><small></small></header><div class="lb-worker-jobs"></div><p class="lb-empty">No active request reported</p>';routing.lanes.set(key,lane)}
 lane.querySelector('h4').textContent=d.name||d.id;lane.querySelector('header p').textContent=g?'GPU '+g.index+' · '+(g.name||'Name not sampled'):'GPU unconfirmed';
 const st=d.states||{};lane.querySelector('header small').textContent='Heartbeat: '+(st.heartbeat_online===true?'online':st.heartbeat_online===false?'offline':'unknown')+' · GPU utilization: '+(Number.isFinite(g?.gpu_util_pct)?g.gpu_util_pct+'%':'not sampled');$('#lb-workers').append(lane)}
 for(const[key,lane]of routing.lanes)if(!defs.has(key)){lane.remove();routing.lanes.delete(key)}
}
function routingCounters(){
 const focused=document.activeElement;
 const rows=[...routing.requests.values()],queued=rows.filter(e=>e.state==='queued').sort((a,b)=>(a.queued_at??a.ts)-(b.queued_at??b.ts)||String(a.request_id).localeCompare(String(b.request_id))),active=rows.filter(e=>['routed','started'].includes(e.state)),recent=rows.filter(rtTerminal).sort((a,b)=>(b.finished_at??b.ts)-(a.finished_at??a.ts)).slice(0,100);
 $('#rt-queued').textContent=routing.initialized?queued.length:'—';$('#rt-queue-title').textContent=routing.initialized?queued.length+' waiting':'Waiting for feed';$('#rt-active').textContent=routing.initialized?active.length+' / '+(routing.slots??'not sampled'):'—';$('#rt-completed').textContent=routing.initialized?rows.filter(e=>e.state==='finished').length+' / '+rows.filter(e=>e.state==='error').length:'—';
 $('#rt-rate').textContent=routing.initialized?(rows.filter(e=>rtTerminal(e)&&(e.finished_at??e.ts)>Date.now()/1000-30).length/30).toFixed(2):'—';const waits=rows.map(e=>e.wait_ms).filter(Number.isFinite);$('#rt-wait').textContent=waits.length?fmtMs(waits.reduce((a,b)=>a+b,0)/waits.length):'—';
 routingLayout();const shown=new Set();for(const e of queued){$('#lb-queue').append(rtCard(e));shown.add(String(e.request_id))}for(const e of active){const lane=routing.lanes.get(rtLane(e));(lane?lane.querySelector('.lb-worker-jobs'):$('#lb-unreported-jobs')).append(rtCard(e));shown.add(String(e.request_id))}$('#lb-unreported').hidden=!$('#lb-unreported-jobs').children.length;for(const e of recent){$('#lb-recent').append(rtCard(e));shown.add(String(e.request_id))}
 for(const[id,card]of routing.cards)if(!shown.has(id)){card.remove();routing.cards.delete(id)}
 for(const lane of routing.lanes.values())lane.querySelector(':scope>.lb-empty').hidden=!!lane.querySelector('.lb-request');$('#lb-queue-empty').hidden=queued.length>0;$('#lb-queue-empty').textContent=routing.initialized?'No queued requests reported':'Waiting for request inventory';$('#lb-recent-empty').hidden=recent.length>0;
 $('#lb-board').dataset.stale=String(routing.stale);$('#lb-board').dataset.motion=(!routing.stale&&!routing.paused&&!document.hidden&&tab==='live')?'on':'off';$('#rt-idle').textContent=(routing.paused?'Paused · ':routing.stale?'Feed unavailable · ':'Live · ')+(routing.lastUpdated?'last updated '+new Date(routing.lastUpdated).toLocaleTimeString():'no snapshot received')+' · routed targets, not verified execution';
 if(focused?.isConnected&&focused!==document.activeElement)focused.focus({preventScroll:true});
}
function applyRoutingSnapshot(d){
 if(!Array.isArray(d.queued)||!Array.isArray(d.active)||!Array.isArray(d.recent))throw Error('Invalid routing snapshot');
 const previous=new Map(routing.requests),origins=new Map();for(const[id,e]of previous)if(e.state==='queued'&&routing.cards.has(id))origins.set(id,routing.cards.get(id).getBoundingClientRect());
 const events=[...(d.transitions||[]),...d.queued,...d.active,...d.recent].filter(e=>e.request_id!=null&&e.kind==='route'&&e.state in rtRank&&Number.isFinite(e.ts)).sort((a,b)=>a.ts-b.ts||(Number(a.id)||0)-(Number(b.id)||0)||rtRank[a.state]-rtRank[b.state]);
 for(const e of events){const id=String(e.request_id),old=routing.requests.get(id);if(old&&(e.ts<old.ts||(e.ts===old.ts&&(rtRank[e.state]<rtRank[old.state]||(Number(e.id)||0)<(Number(old.id)||0)))||(rtTerminal(old)&&!rtTerminal(e))))continue;routing.requests.set(id,e)}
 const live=new Set([...d.queued,...d.active].map(e=>String(e.request_id)));for(const[id,e]of routing.requests)if((!rtTerminal(e)&&!live.has(id))||(rtTerminal(e)&&(e.finished_at??e.ts)<Date.now()/1000-300))routing.requests.delete(id);
 const animate=routing.initialized&&!routing.suppressMotion&&!routing.stale&&!routing.paused&&!document.hidden&&tab==='live'&&!matchMedia('(prefers-reduced-motion: reduce)').matches;
 routing.slots=d.slots_total??null;routing.initialized=true;routing.stale=false;routing.lastUpdated=Date.now();routingCounters();
 if(animate)for(const[id,from]of origins){const e=routing.requests.get(id),card=routing.cards.get(id);if(!e||!card||!['routed','started'].includes(e.state)||e.device==null||e.gpu_index==null||rtLane(e)!==rtKey(e.device,e.gpu_index))continue;const to=card.getBoundingClientRect();if(!from.width||!to.width)continue;const animation=card.animate([{transform:`translate(${from.left-to.left}px,${from.top-to.top}px)`,opacity:.6},{transform:'translate(0,0)',opacity:1}],{duration:500,easing:'cubic-bezier(.2,.7,.2,1)'});routing.animations.add(animation);animation.onfinish=()=>routing.animations.delete(animation);animation.oncancel=()=>routing.animations.delete(animation)}
 routing.suppressMotion=false;
}
async function loadWorkloads(){
  if(WORKLOADS_LOADING||document.hidden||tab!=='live'||routing.paused)return;
  WORKLOADS_LOADING=true;
  try{
    const r=await fetch('/gpu/test/batches/active',{cache:'no-store'});if(!r.ok)throw Error('Queue feed unavailable');
    const data=await r.json();if(!Array.isArray(data.batches))throw Error('Queue inventory unavailable');
    const items=data.batches.flatMap(batch=>(batch.rows||[]).map((row,index)=>({id:batch.batch_id+':'+index,resource_key:row.resource_key||null,device:row.device,device_label:row.device_label||row.device,gpu_index:row.gpu_index,gpu_label:row.gpu_label,model:row.model,status:row.status,enqueued_at:batch.started,started_at:row.started_at,wait_reason:row.wait_reason})).filter(row=>['queued','running'].includes(row.status)));
    if(!document.hidden&&tab==='live'&&!routing.paused)renderWorkloads({collected:true,complete:false,items});
  }catch(_){if(!document.hidden&&tab==='live'&&!routing.paused)renderWorkloads(null,true)}
  finally{WORKLOADS_LOADING=false}
}
async function pollRouting(){
 if(!document.hidden&&tab==='live'&&!routing.paused){loadWorkloads();try{const r=await fetch('/gpu/routing/live',{cache:'no-store',signal:AbortSignal.timeout(10000)});if(!r.ok)throw Error('Feed unavailable');const d=await r.json();if(!document.hidden&&tab==='live'&&!routing.paused)applyRoutingSnapshot(d);else routing.suppressMotion=true}catch(_){routing.stale=true;routing.suppressMotion=true;rtStopMotion();routingCounters()}}
 setTimeout(pollRouting,1000);
}
$('#rt-pause').onclick=()=>{routing.paused=!routing.paused;routing.suppressMotion=true;rtStopMotion();$('#rt-pause').textContent=routing.paused?'▶ Resume':'Ⅱ Pause';$('#rt-pause').setAttribute('aria-pressed',String(routing.paused));routingCounters()};
document.addEventListener('visibilitychange',()=>{routing.suppressMotion=true;rtStopMotion()});
matchMedia('(prefers-reduced-motion: reduce)').addEventListener('change',rtStopMotion);
setTimeout(pollRouting,0);

/* FLEET-LIVE-BEGIN */
const FL_OUT={routed:{g:'→',t:'Routed',v:'--success'},rerouted:{g:'↪',t:'Rerouted',v:'--warning'},cold_load:{g:'❄',t:'Cold-load',v:'--blue'},shed:{g:'✕',t:'Shed · busy',v:'--destructive'},error:{g:'!',t:'Error',v:'--purple'},not_reported:{g:'?',t:'Outcome not reported',v:'--muted-foreground'}};
const FL_TICKER_MAX=30,FL_TICKER_SHORT=6,FL_STACK_MAX=5;
const FL={paused:false,live:null,fetchedAt:0,failed:false,primed:false,seen:new Set(),t:new Map(),geo:null,timer:null,busy:false,order:[],hostKey:new Map(),reqOf:new Map(),anim:new Map(),compact:false,fetchEpoch:0,lastBusy:new Map(),zoneWake:null,fans:[],fanRaf:0};
const flReduced=()=>matchMedia('(prefers-reduced-motion: reduce)').matches;
const flNum=v=>typeof v==='number'&&Number.isFinite(v)?v:null;
const flOut=o=>FL_OUT[o]||{g:'·',t:o||'not collected',v:'--muted-foreground'};
function flTarget(e){
  if(e.any_capable)return 'any capable GPU';
  if((e.targets||[]).length===1)return 'waits for '+e.targets[0];
  if((e.targets||[]).length>1)return 'any of '+e.targets.length+' GPUs';
  return 'target not collected';
}
function flQKey(e){return String(e.queued_at)+'|'+(e.client||'')}
function flChipTitle(c){
  const tps=flNum(c.tokens_per_s);
  return [c.state==='routed'?'starting':'running',c.gpu_index!=null?'GPU '+c.gpu_index:null,tps!=null?Math.round(tps)+' tok/s':null,
    c.outcome==='cold_load'?'cold load':null,c.offload?FL_OFF_TIP:null,c.rerouted_from?'rerouted from '+c.rerouted_from:null,c.attribution_basis?'PC match: '+c.attribution_basis:null,
    c.short_id?'request '+c.short_id:null].filter(Boolean).join(' · ');
}
function flChipHTML(c,epoch){
  return taskBrick({k:c.request_id||c.short_id||c.started_at,model:c.model,since:epoch-(flNum(c.elapsed_s)||0),state:c.state==='routed'?'route':'run',cls:'fb-c',offload:!!c.offload,title:flChipTitle(c)});
}
/* Landing pad: work the machine reports that no request brick on its shelf accounts for yet (a cafe PC the
   controller says is busy before it has named the request; a booked slot whose route event has not arrived).
   A dashed teal outline in the running colour with the model when it is certain: the slot is taken, the brick
   lands on it. It is never a second copy of a request and never a grey "+n running" count. */
function flPadBrick(n,model,why){
  if(!(n>0))return '';
  const label=(model?modelLabel(model):'running')+(n>1?' ×'+n:'');
  return '<span class="bk sm bk-pad" data-k="pad" role="listitem" title="'+esc((n>1?n+' tasks running here':'A task is running here')+(model?' ('+model+')':'')+' · '+(why||'its request is not named in the feed yet'))+'"><span class="bk-n">'+esc(label)+'</span><span class="bk-t" aria-hidden="true"><i class="bk-dots"></i></span></span>';
}
const flGhostBrick=n=>flPadBrick(n,null);
/* The model a busy PC must be running when the controller has not named its request: the one model of the requests
   the site accepted that are still in the queue, else the PC's single loaded model. null = not certain, the pad says "running". */
function flPadModel(p,site){
  const waiting=[...new Set(((site&&site.inflight)||[]).map(x=>flCanon(x.model)).filter(Boolean))],loaded=(p.loaded_models||[]).map(flCanon);
  if(waiting.length===1&&(!loaded.length||loaded.includes(waiting[0])))return ((site.inflight||[]).find(x=>flCanon(x.model)===waiting[0])||{}).model;
  const both=waiting.filter(m=>loaded.includes(m));
  if(both.length===1)return (p.loaded_models||[]).find(m=>flCanon(m)===both[0]);
  return !waiting.length&&loaded.length===1?p.loaded_models[0]:null;
}
/* The shelf: task bricks first (data-slot names the card so flights know where to land), then the loaded-model bricks. */
function flShelf(slot,tasks,models,o){
  o=o||{};models=models||[];
  const max=o.compact?1:models.length,more=models.slice(max);
  return '<div class="fl-shelf'+(o.dim?' dim':'')+'" role="list" aria-label="Tasks and loaded models">'
   +'<span class="fb-tasks" data-keep data-slot="'+esc(slot)+'">'+(tasks||'')+'</span>'+(o.extra||'')
   +(o.lock?'<span class="bk sm bk-lock" title="'+esc(o.lock)+'"><span class="bk-n">🔒</span></span>':'')
   +models.slice(0,max).map(n=>modelBadge(n,{title:'loaded now'+(o.note?' · '+o.note:'')})).join('')
   +(more.length?'<span class="bk sm bk-x" title="'+esc('also loaded: '+more.join(', '))+'"><span class="bk-n">+'+more.length+'</span></span>':'')+'</div>';
}
/* Slot bar only when both numbers are known; nothing otherwise (unknown = not shown). */
function flSlotsHTML(used,slots){
  if(slots==null||used==null)return '';
  const n=Math.min(slots,16);let segs='';for(let i=0;i<n;i++)segs+='<i class="'+(i<used?'on':'')+'"></i>';
  return '<div class="fl-slots" title="'+used+' of '+slots+' slots in use"><span class="fl-seg" aria-hidden="true">'+segs+'</span><b>'+used+' / '+slots+'</b></div>';
}
/* GPU line: a small GPU card graphic whose fan spins with that GPU's load, then name, temperature, VRAM used / total
   with a bar (always shown: "—" for a value that is not reported) and util when known.
   Fan load: utilization % when the GPU reports it, else the machine's in-flight / slots, else its busy state
   (a cafe PC without live util spins at a fixed "serving" speed). Offline, no-report, circuit-open and "in use by
   its user" machines: fan stopped and greyed, plus a lock for the user. The speed goes out as data-rate (turns per
   second) and flFanSync applies it through the Web Animations playbackRate, so a refresh never restarts the spin. */
const FL_BLADES=(()=>{let s='';for(let i=0;i<7;i++)s+='<path transform="rotate('+(i*360/7).toFixed(1)+')" d="M0-2.4C2.9-3.2 5-6.6 3.1-10.4C1-9.8-.9-7-.0-2.4Z"/>';return s})();
const FL_FAN_MAX=3.5;                                   // turns per second at 100% load
const flClampPct=v=>Math.max(0,Math.min(100,v));
function flFanLoad(g,u){
  const k=u&&u.S?u.S.key:'unknown';
  if(k==='offline'||k==='unknown'||k==='circuit')return {load:0,src:'off',why:'stopped: '+(k==='circuit'?'circuit open':k==='offline'?'offline':'no report')};
  if(k==='user')return {load:0,src:'off',why:'stopped: in use by its user, the fleet keeps off this GPU'};
  const ut=flNum(g&&g.utilization_pct);
  if(ut!=null)return {load:flClampPct(ut),src:'util',why:'GPU utilization '+Math.round(ut)+'%'};
  const used=flNum(u&&u.used),slots=flNum(u&&u.slots);
  if(used!=null&&slots)return {load:flClampPct(100*used/slots),src:'slots',why:'utilization not reported, '+used+' of '+slots+' slots in use'};
  if((used||0)>0||k==='busy')return {load:65,src:'busy',why:'utilization not reported, serving a request (estimated)'};
  return {load:0,src:'idle',why:'utilization not reported, nothing running'};
}
/* turns per second: 0 = stopped (idle), then 0.3 at the first percent up to FL_FAN_MAX at 100% */
const flFanRate=load=>load==null||!(load>=1)?0:+(0.3+(FL_FAN_MAX-0.3)*Math.min(100,load)/100).toFixed(2);
/* one load scale for the graphic, the % pill and the VRAM bars: <=10 idle, <=50 green, <=80 amber, >80 red; no number = neutral */
const flLoadLevel=p=>p==null||!isFinite(p)?'na':p>80?'high':p>50?'mid':p>10?'low':'idle';
const flTempCls=t=>t==null?'':t>=85?'t-crit':t>=75?'t-hot':t>=60?'t-warm':'t-cool';
const flGB=mb=>mb==null?'—':(mb/1024).toFixed(1),flGBt=mb=>mb==null?'—':(mb/1024).toFixed(0);
const FL_LOCK='<svg class="fl-lock" viewBox="0 0 12 14" aria-hidden="true"><path d="M3.5 6V4.2a2.5 2.5 0 0 1 5 0V6" fill="none" stroke="currentColor" stroke-width="1.6"/><rect x="1.5" y="6" width="9" height="7" rx="1.6"/></svg>';
/* Board profiles: the reported GPU name picks a stylized side-on board with that family's proportions (length, shroud height,
   fan count, slot thickness, power connectors, fin density, VRAM chip count from the real memory size). Original artwork,
   no vendor marks. L/H are board length and shroud height in mm-ish units; the drawing scale is shared, so a 3060 is visibly
   shorter than a 3090 Ti. pins: 8 = 8-pin (13 wide), 12 = 12-pin (22 wide). rtx = RTX accent stripe (not on 16/10-series). */
const FL_BOARDS={
 '4090':{L:330,H:142,fans:3,slot:3.5,pins:[12],fins:15,rtx:1},'4080':{L:315,H:136,fans:3,slot:3.2,pins:[12],fins:14,rtx:1},
 '4070ti':{L:285,H:126,fans:3,slot:2.6,pins:[12],fins:12,rtx:1},'4070':{L:245,H:110,fans:2,slot:2,pins:[8],fins:9,rtx:1},
 '4060ti':{L:235,H:104,fans:2,slot:2,pins:[8],fins:8,rtx:1},'4060':{L:230,H:102,fans:2,slot:2,pins:[8],fins:7,rtx:1},
 '3090ti':{L:330,H:142,fans:3,slot:3.2,pins:[12],fins:15,rtx:1},'3090':{L:315,H:132,fans:3,slot:3,pins:[8,8],fins:13,rtx:1},
 '3080ti':{L:310,H:130,fans:3,slot:2.8,pins:[8,8],fins:12,rtx:1},'3080':{L:300,H:126,fans:3,slot:2.7,pins:[8,8],fins:12,rtx:1},
 '3070ti':{L:255,H:108,fans:2,slot:2,pins:[8],fins:10,rtx:1},'3070':{L:245,H:106,fans:2,slot:2,pins:[8],fins:9,rtx:1},
 '3060ti':{L:240,H:104,fans:2,slot:2,pins:[8],fins:8,rtx:1},'3060':{L:235,H:100,fans:2,slot:2,pins:[8],fins:7,rtx:1},
 '3050':{L:215,H:94,fans:2,slot:2,pins:[8],fins:6,rtx:1},
 '2080ti':{L:285,H:122,fans:2,slot:2.1,pins:[8,8],fins:11,rtx:1},'2080':{L:270,H:118,fans:2,slot:2,pins:[8,8],fins:10,rtx:1},
 '2070':{L:250,H:112,fans:2,slot:2,pins:[8],fins:9,rtx:1},'2060':{L:235,H:102,fans:2,slot:2,pins:[8],fins:8,rtx:1},
 '1660':{L:215,H:90,fans:1,slot:2,pins:[8],fins:6,rtx:0},'1650':{L:185,H:84,fans:1,slot:1.5,pins:[],fins:5,rtx:0},
 '1080ti':{L:270,H:112,fans:2,slot:2,pins:[8,8],fins:9,rtx:0},'1080':{L:255,H:108,fans:2,slot:2,pins:[8],fins:8,rtx:0},
 '1070':{L:245,H:104,fans:2,slot:2,pins:[8],fins:8,rtx:0},'1060':{L:215,H:92,fans:1,slot:2,pins:[8],fins:6,rtx:0}};
const FL_BOARD_GENERIC={L:260,H:110,fans:2,slot:2,pins:[8],fins:8,rtx:0};
const FL_BOARD_SERIES={'40':'4070','30':'3070','20':'2070','16':'1660','10':'1070'};
function flGpuProfile(name){
  const n=String(name||'').toUpperCase();
  const m=n.match(/(?:RTX|GTX|GT)\s*(\d{3,4})((?:\s*(?:TI|SUPER)\b)*)/);
  if(!m)return Object.assign({key:'generic',known:false},FL_BOARD_GENERIC);
  const num=m[1],ti=/TI/.test(m[2]),sup=/SUPER/.test(m[2]);
  const key=num+(ti?'ti':'');
  const b=FL_BOARDS[key]||FL_BOARDS[num]||FL_BOARDS[FL_BOARD_SERIES[num.slice(0,2)]];   // exact name, same number, else the family's mid-range board
  if(!b)return Object.assign({key:'generic',known:false},FL_BOARD_GENERIC);
  const o=Object.assign({key:key+(sup?'s':''),known:true},b);
  if(sup&&num.startsWith('16'))o.fans=2;                         // 1660/1650 SUPER carry two fans
  if(num==='1660'&&ti)o.fans=2;
  return o;
}
const flChipCount=gb=>gb==null?8:Math.max(4,Math.min(24,Math.round(gb)));
const flBoardGeo=(p,gb)=>{
  const H=p.H,L=p.L,x0=8,y0=6,fw=p.fins*(p.H>=130?3:2.6)+6,x1=L-fw-4,Ls=x1-x0,n=p.fans;
  const d=Math.min(n>1?Ls/n-8:Ls*.55,H*.84),cy=y0+H/2,fans=[];
  for(let i=0;i<n;i++)fans.push({cx:x0+Ls*(i+.5)/n,cy,d});
  return {L,H,x0,y0,x1,fw,Ls,fans,T:H+27,th:+(p.slot*3.4).toFixed(1),nch:flChipCount(gb)};
};
let FL_UID=0;
/* 3D board: cabinet projection. The shroud face stays flat to the viewer (so the real fans overlay it as true circles); the
   slot thickness is extruded up and to the right (top edge lit, right edge in shade), over a back-plate sheet and a soft
   floor shadow. Light comes from the top-left. Thickness scales with the card's slot count, so a 3-slot 3090 Ti is visibly
   deeper than a 2-slot 3070. Detail marked .fl-fine is dropped in the small idle tile (LOD). */
function flBoardSVG(p,G,pct,lvl,temp){
  const f=n=>+n.toFixed(1),{L,H,x0,y0,x1,fw,Ls,T,th}=G,hv=y0+H,id='fb'+(++FL_UID),dx=th,dy=+(th*.55).toFixed(1),Lr=L-2;
  const M=(a,b,c)=>'color-mix(in srgb,'+a+' '+c+'%,'+b+')',FACE='color-mix(in srgb,var(--foreground) 14%,var(--card))';
  let s='<svg class="fl-art" viewBox="0 0 '+L+' '+T+'" aria-hidden="true" style="--vl:var(--ld-'+(lvl==='na'?'idle':lvl)+')"><defs>'
   +'<linearGradient id="'+id+'s" x1="0" y1="0" x2="1" y2="1"><stop offset="0" style="stop-color:'+M('#fff',FACE,26)+'"/><stop offset=".55" style="stop-color:'+FACE+'"/><stop offset="1" style="stop-color:'+M('#000',FACE,30)+'"/></linearGradient>'
   +'<linearGradient id="'+id+'b" x1="0" y1="0" x2="1" y2="0"><stop offset="0" stop-color="#eef1f5"/><stop offset=".35" stop-color="#a2abb5"/><stop offset=".6" stop-color="#dfe4ea"/><stop offset="1" stop-color="#76808b"/></linearGradient>'
   +'<radialGradient id="'+id+'w" cx=".5" cy=".5" r=".5"><stop offset=".62" style="stop-color:'+M('#000','var(--background)',20)+'"/><stop offset=".92" style="stop-color:'+M('#000','var(--background)',62)+'"/><stop offset="1" style="stop-color:'+M('#000','var(--background)',72)+'"/></radialGradient>'
   +'<linearGradient id="'+id+'r" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#000" stop-opacity=".55"/><stop offset=".5" stop-color="#000" stop-opacity="0"/><stop offset="1" stop-color="#fff" stop-opacity=".5"/></linearGradient>'
   +'<radialGradient id="'+id+'f" cx=".5" cy=".5" r=".5"><stop offset="0" stop-color="#000" stop-opacity=".42"/><stop offset="1" stop-color="#000" stop-opacity="0"/></radialGradient></defs>';
  s+='<ellipse cx="'+f((x0+L)/2+dx)+'" cy="'+(hv+14)+'" rx="'+f((L-x0)/2+6)+'" ry="9" fill="url(#'+id+'f)"/>';
  s+='<rect x="0" y="'+(y0-1)+'" width="5" height="'+(H+10)+'" rx="1" fill="url(#'+id+'b)"/><path class="fl-fine" d="M0 '+(hv+8)+'h5v6h-5z" fill="#9aa3ad"/>';
  s+='<path d="M'+(x0+dx)+' '+(y0-dy)+'H'+(Lr+dx)+'V'+(hv-dy)+'H'+(x0+dx)+'Z" style="fill:'+M('#000','var(--card2)',40)+'"/>';
  s+='<path d="M'+x0+' '+y0+'L'+(x0+dx)+' '+(y0-dy)+'H'+(Lr+dx)+'L'+Lr+' '+y0+'Z" style="fill:'+M('#fff',FACE,34)+'"/>';
  s+='<path d="M'+Lr+' '+y0+'L'+(Lr+dx)+' '+(y0-dy)+'V'+(hv-dy)+'L'+Lr+' '+hv+'Z" style="fill:'+M('#000',FACE,46)+'"/>';
  s+='<path class="fl-edge" d="M'+(x0+dx)+' '+(y0-dy)+'H'+(Lr+dx)+'V'+(hv-dy)+'" style="fill:none;stroke:var(--ld);stroke-width:1.4;stroke-linejoin:round;opacity:.9"/>';
  s+='<path d="M'+(x0+dx)+' '+(y0-dy)+'H'+(Lr+dx)+'V'+(hv-dy)+'" style="fill:none;stroke:var(--ld);stroke-width:4.5;opacity:.16"/>';
  s+='<rect x="'+x0+'" y="'+y0+'" width="'+(Lr-x0)+'" height="'+H+'" rx="3" style="fill:'+M('#000','color-mix(in srgb,var(--foreground) 10%,var(--card2))',14)+';stroke:var(--line2);stroke-width:.9"/>';
  const ff=p.H>=130?3:2.6,fx=x1+5;
  s+='<g class="fl-fine" style="fill:color-mix(in srgb,var(--foreground) 42%,var(--card2))">';
  for(let i=0;i<p.fins;i++)s+='<rect x="'+f(fx+i*ff)+'" y="'+(y0+8)+'" width="'+(p.H>=130?2.1:1.4)+'" height="'+(H-16)+'" rx=".5"/>';
  s+='</g><path class="fl-fine" d="';
  for(const k of [.28,.5,.72])s+='M'+f(fx-2)+' '+f(y0+H*k)+'H'+f(L-6);
  s+='" style="fill:none;stroke:#b87333;stroke-width:'+(p.H>=130?3:2.2)+';stroke-linecap:round;opacity:.9"/>';
  s+='<path d="M'+x0+' '+y0+'H'+(x1-12)+'L'+x1+' '+(y0+14)+'V'+hv+'H'+x0+'Z" fill="url(#'+id+'s)" class="fl-edge" style="stroke:var(--ld);stroke-width:1.3;stroke-linejoin:round"/>';
  s+='<path class="fl-fine" d="M'+(x0+1.5)+' '+(hv-1.5)+'V'+(y0+1.5)+'H'+(x1-12)+'" style="fill:none;stroke:#fff;stroke-opacity:.35;stroke-width:1"/>';
  if(p.rtx)s+='<path d="M'+f(x1-Ls*.30)+' '+hv+'L'+f(x1-Ls*.30+H*.32)+' '+y0+'H'+f(x1-Ls*.30+H*.32+10)+'L'+f(x1-Ls*.30+10)+' '+hv+'Z" style="fill:color-mix(in srgb,var(--ld) 55%,var(--card));opacity:.9"/>';
  s+='<path d="M'+(x0+6)+' '+(y0+7)+'H'+f(x1-18)+'" style="fill:none;stroke:var(--ld);stroke-width:5;stroke-linecap:round;opacity:.2"/><path d="M'+(x0+6)+' '+(y0+7)+'H'+f(x1-18)+'" style="fill:none;stroke:var(--ld);stroke-width:2;stroke-linecap:round"/>';
  for(const c of G.fans){const r=c.d/2+4;
    s+='<circle cx="'+f(c.cx)+'" cy="'+f(c.cy)+'" r="'+f(r)+'" fill="url(#'+id+'w)"/>'
     +'<circle cx="'+f(c.cx)+'" cy="'+f(c.cy)+'" r="'+f(r-.6)+'" fill="none" stroke="url(#'+id+'r)" stroke-width="1.6"/>'
     +'<circle class="fl-fine" cx="'+f(c.cx)+'" cy="'+f(c.cy)+'" r="'+f(r+.6)+'" style="fill:none;stroke:var(--ld);stroke-width:.8;opacity:.6"/>';}
  let px=L-12;
  for(const k of p.pins){const w=k===12?22:13;px-=w;s+='<rect x="'+px+'" y="'+(y0-6)+'" width="'+w+'" height="7" rx="1.2" style="fill:'+M('#000','var(--line2)',30)+'"/><rect x="'+(px+2)+'" y="'+(y0-3.2)+'" width="'+(w-4)+'" height="2.4" rx=".6" style="fill:var(--background)"/>';px-=4}
  const cw=Math.min(9,(Ls-8)/G.nch*.7),st=(Ls-8)/G.nch,on=pct==null?0:Math.round(flClampPct(pct)/100*G.nch);
  s+='<g class="fl-vchips">';
  for(let i=0;i<G.nch;i++)s+='<rect x="'+f(x0+4+i*st)+'" y="'+(hv+3)+'" width="'+f(cw)+'" height="8" rx="1.2"'+(i<on?' class="on"':'')+'/>';
  s+='</g>';
  const ey=hv+15;
  s+='<path class="fl-fine" d="M'+(x0+14)+' '+ey+'H'+f(x0+14+L*.13)+'M'+f(x0+22+L*.13)+' '+ey+'H'+f(x0+22+L*.34)+'" style="fill:none;stroke:#d4a93a;stroke-width:5;stroke-dasharray:1.6 1.1"/>';
  s+='<circle class="fl-fine" cx="'+(L-12)+'" cy="'+(hv+7)+'" r="1.6" style="fill:var(--ld)"/><circle class="fl-fine" cx="'+(L-20)+'" cy="'+(hv+7)+'" r="1.6" style="fill:var(--ld);opacity:.5"/>';
  if(temp!=null&&temp>=80){
    const hx=L-18,hy=y0+10,hh=Math.min(1,(temp-75)/20),tc=temp>=85?'var(--ld-high)':'var(--ld-mid)';
    s+='<g class="fl-hot" data-temp="'+Math.round(temp)+'"><rect x="'+(hx-2.4)+'" y="'+hy+'" width="4.8" height="26" rx="2.4" style="fill:var(--background);stroke:'+tc+';stroke-width:1.2"/>'
     +'<circle cx="'+hx+'" cy="'+(hy+28)+'" r="5" style="fill:'+tc+';stroke:var(--background);stroke-width:1"/><rect x="'+(hx-1.2)+'" y="'+f(hy+25-hh*21)+'" width="2.4" height="'+f(hh*21+4)+'" rx="1.2" style="fill:'+tc+'"/>';
    for(let i=0;i<3;i++){const sx=x1+10+i*Math.max(14,fw/3.4);s+='<path class="fl-shim" style="animation-delay:'+(i*.5)+'s;fill:none;stroke:'+tc+';stroke-width:1.8;stroke-linecap:round" d="M'+f(sx)+' '+(y0-3)+'q3-5 0-9t0-9"/>';}
    s+='</g>';
  }
  return s+'</svg>';
}
function flGfxHTML(g,u,name,pct,vlvl){
  const L=flFanLoad(g,u),rate=flFanRate(L.load),lock=u&&u.S&&u.S.key==='user';
  const tot=flNum(g&&g.memory_total_mb),P=flGpuProfile(g&&g.name),G=flBoardGeo(P,tot==null?null:tot/1024);
  const fans=G.fans.map(c=>'<span class="fl-fan" style="left:'+(100*(c.cx-c.d/2)/G.L).toFixed(2)+'%;top:'+(100*(c.cy-c.d/2)/G.T).toFixed(2)+'%;width:'+(100*c.d/G.L).toFixed(2)+'%"><span class="fl-rotor" data-rate="'+rate+'"><svg viewBox="-11 -11 22 22" aria-hidden="true">'+FL_BLADES+'<circle r="2.6"/></svg></span>'
   +'<svg class="fl-ring" viewBox="0 0 36 36" aria-hidden="true"><circle class="fl-ring-t" cx="18" cy="18" r="15.5"/><circle class="fl-ring-v" cx="18" cy="18" r="15.5" pathLength="100" stroke-dasharray="'+Math.round(L.load)+' 100"/></svg></span>').join('');
  return '<span class="fl-gfx'+(rate>0?' spin':'')+'" data-board="'+P.key+'" data-fans="'+P.fans+'" style="--L:'+G.L+';--T:'+G.T+'" role="img" aria-label="'+esc(name+' fan · '+L.why)+'" title="'+esc(name+' fan · '+L.why+(rate>0?' · '+rate+' turns/s':'')+(P.known?'':' · generic board'))+'">'
   +flBoardSVG(P,G,pct,vlvl,flNum(g&&g.temperature_c))+fans+(lock?FL_LOCK:'')+'</span>';
}
function flGpuHTML(g,u,label){
  g=g||{};
  const used=flNum(g.memory_used_mb),tot=flNum(g.memory_total_mb),ut=flNum(g.utilization_pct),t=flNum(g.temperature_c);
  const pct=used!=null&&tot?flClampPct(100*used/tot):null,off=flFanLoad(g,u).src==='off';
  const multi=u&&u.gpus&&u.gpus.length>1,name=label||((multi&&g.index!=null?g.index+' · ':'')+(g.name?shortGpuName(g.name):'GPU'));
  const vram=used==null&&tot==null?'<span class="fl-vt" title="VRAM not reported">—</span>':'<span class="fl-vt" title="VRAM used / total"><b>'+flGB(used)+'</b>/'+flGBt(tot)+' GB</span>';
  const lvl=off?'na':flLoadLevel(ut),vl=flLoadLevel(pct);
  const lp=lvl==='na'?'<span class="fl-lp" title="'+esc(off?flFanLoad(g,u).why:Object.keys(g).length?'GPU load not collected':'no GPU reported')+'">—</span>':'<span class="fl-lp" title="GPU utilization '+Math.round(ut)+'%" aria-label="GPU utilization '+Math.round(ut)+' percent">'+Math.round(ut)+'%</span>';
  return '<div class="fl-gpu '+(flTempCls(t)||'t-na')+(off?' off':'')+'" data-ld="'+lvl+'">'+'<span class="fl-gcol">'+flGfxHTML(g,u,name,pct,vl)+lp+'</span>'
   +'<span class="fl-gname"'+(g.name?' title="'+esc(g.name)+'"':'')+'>'+esc(name)+'</span>'
   +'<b>'+(t!=null?'<span class="fl-temp '+(t>=85?'bad':t>=75?'warn':'')+'">'+Math.round(t)+'°C</span>':'')+'</b>'
   +'<span class="fl-vtxt">'+vram+'</span>'
   +'<span class="fl-vram'+(pct==null?' na':'')+'" data-vl="'+vl+'"><i style="width:'+(pct==null?0:pct.toFixed(1))+'%"></i></span></div>';
}
/* Every machine shows its GPUs (a placeholder card when none is reported) and, with several GPUs, the machine total. */
function flGpusHTML(u){
  const gs=(u.gpus||[]).filter(g=>g&&typeof g==='object');
  if(!gs.length)return '<div class="fl-gpus n0">'+flGpuHTML({},u,'no GPU')+'</div>';
  let tot='';
  if(gs.length>1){
    const us=gs.map(g=>flNum(g.memory_used_mb)),ts=gs.map(g=>flNum(g.memory_total_mb));
    const su=us.some(v=>v!=null)?us.reduce((a,v)=>a+(v||0),0):null,st=ts.some(v=>v!=null)?ts.reduce((a,v)=>a+(v||0),0):null;
    const part=us.some(v=>v==null)||ts.some(v=>v==null),pct=su!=null&&st?flClampPct(100*su/st):null;
    tot='<div class="fl-vtot" title="'+esc(gs.length+' GPUs'+(part?' · some GPUs do not report VRAM, the total covers the ones that do':''))+'"><span title="Machine VRAM, '+gs.length+' GPUs">Σ</span><b>'+flGB(su)+'/'+flGBt(st)+' GB'+(part?'*':'')+'</b>'
     +'<span class="fl-vram'+(pct==null?' na':'')+'" data-vl="'+flLoadLevel(pct)+'"><i style="width:'+(pct==null?0:pct.toFixed(1))+'%"></i></span></div>';
  }
  return '<div class="fl-gpus n'+Math.min(gs.length,4)+'">'+gs.map((g,i)=>flGpuHTML(g.index==null?Object.assign({},g,{index:i}):g,u)).join('')+tot+'</div>';
}
/* Fan speed: each rotor's CSS spin runs at 1 turn/s; its playbackRate eases toward data-rate (about 1 s), which keeps
   the current angle, so new data never makes a fan jump. Reduced motion: no spin (CSS), the ring shows the load. */
function flFanSync(){
  const els=FL.fans=[...document.querySelectorAll('#fleet-live .fl-rotor')];
  if(flReduced())return;
  let moving=false;
  for(const el of els){
    const a=el.getAnimations?el.getAnimations()[0]:null,t=+el.dataset.rate||0;if(!a)continue;
    if(el._fan!==a){el._fan=a;el._rate=t;try{a.currentTime=Math.random()*1000}catch(_){}flFanSet(a,t);continue}
    if(Math.abs(el._rate-t)>0.004)moving=true;
  }
  if(moving&&!FL.fanRaf)FL.fanRaf=requestAnimationFrame(flFanStep);
}
function flFanSet(a,r){if(a.updatePlaybackRate)a.updatePlaybackRate(r);else a.playbackRate=r}
function flFanStep(){
  FL.fanRaf=0;let more=false;
  for(const el of FL.fans||[]){
    const a=el._fan;if(!a||!el.isConnected)continue;
    const t=+el.dataset.rate||0,d=t-el._rate;if(Math.abs(d)<=0.004)continue;
    el._rate=Math.abs(d)<0.02?t:el._rate+d*0.07;flFanSet(a,el._rate);more=true;
  }
  if(more&&!document.hidden)FL.fanRaf=requestAnimationFrame(flFanStep);
}
const flSum=a=>a.length&&a.every(v=>v!=null)?a.reduce((x,y)=>x+y,0):null;
function flMemberData(m){
  const h=m.host,l=m.live;
  return {h,l,slots:flNum(l&&l.slots)??flNum(h&&h.slots),used:flNum(l&&l.inflight_count)??flNum(h&&h.inflight),
    q:flNum(l&&l.queue_depth)??flNum(h&&h.queue&&h.queue.depth),perf:h&&h.perf||{}};
}
const flPillDot=s=>'<span class="pill '+s.cls+' dot" role="img" aria-label="'+esc(s.txt)+'" title="'+esc(s.txt+(s.tip?' · '+s.tip:''))+'"></span>';
const flPill=s=>'<span class="pill '+s.cls+'"'+(s.tip?' title="'+esc(s.tip)+'"':'')+'>'+esc(s.txt)+'</span>';
/* Loaded models plus every model running here (a running model is resident even before /api/ps catches up). */
const flCanon=n=>String(n||'').replace(/-ctx\d+k$/,'').replace(/:latest$/,'');
function flLoadedNames(loaded,running){
  const out=(loaded||[]).slice(),have=new Set(out.map(flCanon));
  for(const n of running||[])if(n&&!have.has(flCanon(n))){out.push(n);have.add(flCanon(n))}
  return out;
}
/* ONE card for every machine. A home GPU host (each GPU host is its own machine: vulcan-g0, vulcan-g1) and a cafe PC
   are both turned into the same "unit" and drawn by flUnitHTML: name + state, slot bar, shelf (task bricks, landing
   pad, loaded-model bricks), GPU lines, speed. A value that is not known is left out; nothing depends on the site. */
/* Small count badge: requests completed today (tooltip: last 24 h and failures), from the route events. null = not collected.
   The cards with the highest recent throughput (>= FL_FIRE_MIN completions in 15 min, top FL_FIRE_TOP) get a fire tier 1-3. */
const FL_FIRE_MIN=5,FL_FIRE_TOP=3;
let flFire=new Map();
const flFireTier=n=>n>=30?3:n>=15?2:n>=FL_FIRE_MIN?1:0;
const flFireCls=key=>{const t=flFire.get(key);return t?' fl-fire fl-fire-'+t:''};
function flFireMap(items){return new Map(items.filter(([k,n])=>Number.isFinite(n)&&n>=FL_FIRE_MIN).sort((a,b)=>b[1]-a[1]).slice(0,FL_FIRE_TOP).map(([k,n])=>[k,flFireTier(n)]))}
function flDoneHTML(d,key){
  if(!d||!['today','day','failed_today','failed_day'].every(k=>Number.isFinite(d[k])))return '<span class="fl-done dim" title="completed count unavailable">✓ —</span>';
  const fire=flFire.get(key),rc=Number.isFinite(d.recent)?' · '+d.recent+' in the last 15 min':'';
  return '<span class="fl-done'+(fire?' fire fire-'+fire:'')+'" title="'+esc(d.today+' completed today · '+d.day+' in the last 24 h · '+d.failed_today+' failed today · '+d.failed_day+' failed in 24 h'+rc)+'">'+(fire?'🔥 ':'')+'✓ '+d.today+(d.failed_today>0?' <span class="bad">· '+d.failed_today+' ✗</span>':'')+'</span>';
}
function flHostUnit(c){
  const d=flMemberData(c),l=d.l,h=d.h,inflight=(l&&l.inflight)||[];
  const pad=l&&flNum(l.inflight_unmatched)>0?l.inflight_unmatched:(!l&&d.used>0?d.used:0);
  const loaded=flLoadedNames(h&&Array.isArray(h.loaded)?h.loaded.map(x=>x.name):[],inflight.map(x=>x.model));
  return {key:c.key,name:c.name,anchor:c.key,slot:'h:'+c.name,S:h?workerState(h):{key:'unknown',cls:'p-dim',txt:'No report'},
    used:d.used,slots:d.slots,inflight,pad,padModel:pad===1&&loaded.length===1?loaded[0]:null,padWhy:'its route event has not reached the feed yet',
    loaded,gpus:h?(h.gpus||[]):[],tps:flNum(d.perf.tok_s_p50),tpsNote:'median over the last hour',tip:'',dim:false,lock:null,note:'',
    done:(l&&l.completed)||null,last:null,q:flNum(l&&l.queue_depth),yieldWhy:h&&h.yield_reason?String(h.yield_reason):''};
}
function flPcUnit(p,site,taken){
  const S=flPcStatus(p),up=p.reported&&p.state!=='offline'&&p.state!=='unknown';
  const age=flNum(p.loaded_age_s),tps=flNum(p.tok_s_p50),ml=flPcModelsLine(p),locked=p.state==='user_active'?'customer active':null;
  return {key:flPcKey(p),name:p.name,anchor:p.name,slot:'p:'+flPcKey(p),S,used:flNum(p.inflight_count),slots:flNum(p.slots),inflight:p.inflight||[],
    pad:Math.max(0,(flNum(p.inflight_unmatched)||0)-(taken||0)),padModel:flPadModel(p,site),padWhy:'the '+(p.site||'site')+' controller has not named its request yet; the brick waits in the queue',
    loaded:flLoadedNames(p.loaded_models||[],(p.inflight||[]).map(x=>x.model)),gpus:p.gpus||[],tps:flNum(p.tokens_per_s)??tps,
    slotsRule:flNum(p.slots_rule),slotsNote:p.slots_rule_note||'',tpsNote:flNum(p.tokens_per_s)!=null?'speed of its last finished request':'median over the last hour',done:p.completed||null,last:p.last_route||null,q:flNum(p.queue_depth),
    tip:[p.site,ml==='models not collected'?null:ml,p.inflight_source?'in flight from '+p.inflight_source:null].filter(Boolean).join(' · '),
    dim:!!locked||!up,lock:locked,note:p.loaded_models!=null&&age!=null&&age>90?'as of '+flPcAge(age):'',yieldWhy:p.yield_reason?String(p.yield_reason):''};
}
const flStDot=w=>'<span class="fl-jst" role="img" aria-label="'+esc(w)+'" title="'+esc(w)+'"><i class="fl-sd fl-sd-'+esc(w.replace(' ','-'))+'"></i></span>';
const flJobModel=(m,off)=>'<b class="fl-jmodel" title="'+esc((m||'model not named')+' · model running now'+(off?' · '+FL_OFF_TIP:''))+'">'+esc(m?modelLabel(m):'?')+'</b>'+(off?flOffChip():'');
const flAgo=ts=>Number.isFinite(ts)?dur(Date.now()/1000-ts)+' ago':null;
/* What a busy machine is doing right now: one row per request (model, elapsed, speed, state), then the numbers that matter. */
function flJobsHTML(u,epoch){
  const spd=c=>{const t=flNum(c.tokens_per_s);return t!=null?'<b>'+Math.round(t)+' tok/s</b>':u.tps!=null?'<span title="'+esc(u.tpsNote||'')+'">~<b>'+Math.round(u.tps)+' tok/s</b></span>':'<b>— tok/s</b>'};
  let rows=u.inflight.map(c=>{const el=flNum(c.elapsed_s)||0;
    return '<div class="fl-job" data-k="job-'+esc(c.request_id||c.short_id||c.started_at)+'"><span>'+flJobModel(c.model,c.offload)+'</span>'
     +'<span class="fl-jt" title="time since the request started">⏱ <b data-el="'+(epoch-el).toFixed(1)+'">'+dur(el)+'</b></span><span class="fl-js">'+spd(c)+'</span>'
     +flStDot(c.state==='routed'?'starting':c.outcome==='cold_load'?'cold load':'running')+'</div>'}).join('');
  if(u.pad>0)rows+='<div class="fl-job pad" data-k="job-pad" title="'+esc(u.padWhy)+'"><span>'+(u.padModel?flJobModel(u.padModel):'<span class="fl-nojob" title="A task is running here">running</span>')+(u.pad>1?' ×'+u.pad:'')
     +'</span><span class="fl-jt">⏱ <b>—</b></span><span class="fl-js">'+(u.tps!=null?'<span title="'+esc(u.tpsNote||'')+'">~<b>'+Math.round(u.tps)+' tok/s</b></span>':'<b>— tok/s</b>')+'</span>'+flStDot('running')+'</div>';
  const used=u.used!=null?u.used:(u.inflight.length+(u.pad||0)),q=u.q!=null?u.q:u.qLocal,last=u.last||u.lastSeen;
  const slotsN=u.slots!=null?u.slots:u.slotsRule!=null?u.slotsRule:null,lrOk=last&&(last.outcome==='finished'||last.outcome==='routed'||last.outcome==='ok'||last.state==='finished');
  const stats='<div class="fl-stats">'
    +'<span class="fl-st" title="'+esc('In flight '+used+(slotsN!=null?' of '+slotsN+' slots':'')+(u.slots==null&&u.slotsRule!=null?' · '+(u.slotsNote||''):''))+'" aria-label="'+esc('In flight '+used+(slotsN!=null?' of '+slotsN:''))+'"><i aria-hidden="true">▶</i><b>'+used+'/'+(slotsN!=null?slotsN:'—')+'</b></span>'
    +'<span class="fl-st" title="queued for this machine'+(u.qAll!=null?' · '+u.qAll+' queued in the whole fleet':'')+'" aria-label="'+esc('Queue '+(q!=null?q:'unknown'))+'"><i aria-hidden="true">☰</i><b>'+(q!=null?q:'—')+'</b></span>'
    +'<span class="fl-st fl-lr" title="'+esc(last?'Last route: '+(last.outcome||'route')+' · '+(last.model||'')+(Number.isFinite(last.ts)?' · '+flAgo(last.ts):''):'No route yet')+'" aria-label="'+esc(last?'Last route '+(last.outcome||'route'):'No route yet')+'"><i aria-hidden="true">↺</i>'+(last?'<i class="fl-sd fl-sd-'+(lrOk?'running':'failed')+'"></i><small>'+esc(modelLabel(last.model||''))+'</small>':'<small>—</small>')+'</span></div>';
  return '<div class="fl-jobs">'+(rows||'<div class="fl-nojob">Starting…</div>')+'</div>'+stats;
}
const FL_YIELD_DEFAULT='In use by its user: fleet paused on this machine';
/* A machine yielded to its user is a disabled, shaded tile: name, neutral GPU art and the reason in a tooltip. No status text, no tasks. */
function flDisabledHTML(u){
  const why=u.yieldWhy?FL_YIELD_DEFAULT.split(':')[0]+' · '+u.yieldWhy:FL_YIELD_DEFAULT;
  return '<article class="fl-card fl-anchor ws-user fl-disabled" aria-disabled="true" aria-label="'+esc(u.name+' · '+why)+'" title="'+esc(why)+'" data-k="'+esc(u.key)+'" data-anchor="'+esc(u.anchor)+'">'
   +'<header><h4>'+esc(u.name)+'</h4></header><span class="fb-tasks" data-keep data-slot="'+esc(u.slot)+'" hidden></span>'+flGpusHTML(u)+'</article>';
}
function flUnitHTML(u,epoch){
  if(u.S.key==='user')return flDisabledHTML(u);
  const big=!FL.compact&&(u.inflight.length>0||u.pad>0||u.S.key==='busy');   // a machine with work gets the big card with job details
  return '<article class="fl-card fl-anchor ws-'+u.S.key+(big?' fl-big':'')+flFireCls(u.key)+'" data-k="'+esc(u.key)+'" data-anchor="'+esc(u.anchor)+'">'
   +'<header><h4 title="'+esc(u.name+(u.tip?' · '+u.tip:''))+'">'+esc(u.name)+'</h4>'+flDoneHTML(u.done,u.key)+flPillDot(u.S)+'</header>'
   +(big?flJobsHTML(u,epoch):flSlotsHTML(u.used,u.slots))
   +flShelf(u.slot,u.inflight.map(x=>flChipHTML(x,epoch)).join(''),u.loaded,{extra:flPadBrick(u.pad,u.padModel,u.padWhy),dim:u.dim,lock:u.lock,note:u.note,compact:FL.compact})
   +flGpusHTML(u)+flBadgeChips(u.name)
   +(!big&&u.tps!=null?'<div class="fl-foot"><span title="median over the last hour">'+Math.round(u.tps)+' tok/s</span></div>':'')+'</article>';
}
/* Earned badges of this machine / GPU / cafe PC (GET /gpu/badges/holders): at most 5 chips, then "+N"; names are in the tooltips. */
var FBH={map:{}};
function flBadgeChips(name){
  const k=String(name||'').toLowerCase().trim().replace(/\s+/g,'-'),seen=new Set(),all=[];
  for(const t of ['gpu','device'])for(const b of (FBH.map[t+':'+k]||[]))if(!seen.has(b.id)){seen.add(b.id);all.push(b)}
  if(!all.length)return '';
  const order=['legendary','platinum','gold','silver','bronze'];all.sort((a,b)=>order.indexOf(a.tier)-order.indexOf(b.tier));
  const top=all.slice(0,5),rest=all.slice(5);
  const tip=b=>b.name+' ('+b.tier+') — '+b.desc+(b.since?' Earned '+(b.backfill?'(found in history) ':'')+fbWhen(b.since)+'.':'')+(b.next?' Next: '+b.next.name+' ('+b.next.tier+'), '+Math.round(b.next.progress*100)+'% there ('+b.next.label+').':'');
  return '<div class="fl-bdgs" role="list" aria-label="'+esc(all.length+' badges earned: '+all.map(b=>b.name).join(', '))+'">'
    +top.map(b=>'<span class="fl-bdg t-'+esc(b.tier)+'" role="listitem" tabindex="0" title="'+esc(tip(b))+'" aria-label="'+esc(tip(b))+'">'+bdgSvg(b)+'</span>').join('')
    +(rest.length?'<span class="fl-bdg more" role="listitem" tabindex="0" title="'+esc(rest.map(tip).join('\n'))+'" aria-label="'+esc('and '+rest.length+' more badges: '+rest.map(b=>b.name).join(', '))+'">+'+rest.length+'</span>':'')+'</div>';
}
const flCardHTML=(c,epoch)=>flUnitHTML(flHostUnit(c),epoch);
const flPcCardHTML=(p,epoch,site,taken)=>flUnitHTML(flPcUnit(p,site,taken),epoch);
const FL_PC_STATE={online:['Online','p-dim','online'],ready:['Ready','p-ok','available'],in_use:['Serving','p-info','busy'],user_active:['In use by its user','p-warn','user'],
  offline:['Offline','p-dim','offline'],not_reported:['No report','p-dim','unknown'],unknown:['No report','p-dim','unknown']};
function flPcStatus(p){
  const k=p.state==='online'&&p.inference_ready===true?'ready':(FL_PC_STATE[p.state]?p.state:'unknown'),v=FL_PC_STATE[k];
  return {txt:v[0],cls:v[1],key:v[2]};
}
function flPcAge(s){return !Number.isFinite(s)?'age unknown':s<90?Math.round(s)+'s old':s<5400?Math.round(s/60)+'m old':Math.round(s/3600)+'h old'}
function flPcModels(d){const n=Array.isArray(d?.models)?d.models.length:0,st=d?.model_inventory_status; if(d?.models_collected===true&&Array.isArray(d?.models))return n+' models verified'+(Number.isFinite(d.model_inventory_at)?' · '+new Date(d.model_inventory_at*1000).toLocaleTimeString([],{hour:'2-digit',minute:'2-digit',second:'2-digit'}):''); if((st==='stale'||st==='offline'||st==='verified')&&d?.pc_models_source&&n)return n+' models · last PC list, '+flPcAge(d.model_inventory_age_s); if(st==='reported'&&n)return n+' models reported · unverified (controller list)'; return 'models unverified'}
function flPcModelsLine(p){
  const n=flNum(p.models_count),st=p.models_status,at=flNum(p.models_read_at);
  if(!p.reported||n==null||!['verified','stale','reported','offline'].includes(st))return 'models not collected';
  const read=at!=null?' · read '+hhmm(at):'',head=n+(n===1?' model':' models')+read;
  if(st==='stale')return head+' · stale, '+flPcAge(flNum(p.models_age_s));
  if(st==='reported')return head+' · reported by controller, not verified';
  if(st==='offline')return head+' · last list, PC offline';
  return head;
}
/* The "Loaded now" chips shared by host and PC cards: names only; null = never collected, [] = nothing loaded. */
function flLoadedHTML(names,note){
  return names&&names.length?'<div class="fl-models">'+names.map(n=>modelBadge(n,{title:'loaded now'+(note?' · '+note:'')})).join('')+'</div>':'';
}
/* Requests whose end was never logged: small grey bricks; where they ran and when is in the hover text. */
function flUnrepHTML(un,nr,epoch){
  if(!un.length&&!nr.length)return '';
  const where=x=>x.site&&!x.device_reported?'via the '+x.site+' controller':(x.device_reported&&x.device?'on '+x.device:'device not reported');
  const b=(x,txt)=>taskBrick({k:x.request_id||x.short_id||x.model,model:x.model,state:'gone',cls:'fb-c',title:txt});
  return '<h4>No outcome reported</h4><div class="fl-tray">'
   +un.map(x=>b(x,'running, '+where(x)+' · started '+dur(flNum(x.elapsed_s)||0)+' ago')).join('')
   +nr.map(x=>b(x,'outcome not reported · last event “'+(x.last_state||'?')+'” '+where(x)+' · '+dur(flNum(x.age_s)||0)+' ago')).join('')+'</div>';
}
function flTickerHTML(d){
  const o=flOut(d.outcome);
  return '<time datetime="'+new Date(d.ts*1000).toISOString()+'">'+hhmm(d.ts)+'</time><span class="fl-oc '+esc(d.outcome)+'">'+o.g+' '+esc(o.t)+'</span>'
   +'<span class="fl-what"><b>'+esc(d.model||'model not collected')+'</b>'+(d.host?'→ '+esc(d.host):'')+(d.client?' · '+esc(d.client):'')+'</span><span class="fl-why" title="'+esc(d.why||'')+'">'+esc(d.why||'no reason recorded')+'</span>';
}
/* Fleet-wide in flight and slots: every home GPU host plus every site (the cafe controller's bookings and its slot
   limit). The feed's totals win; an older feed without them is completed from the overview's tunnel hosts. */
function flTotals(live,cards,ov){
  const T=live&&live.totals;
  if(T&&(flNum(T.inflight)!=null||flNum(T.slots)!=null))return {used:flNum(T.inflight),slots:flNum(T.slots),home:flNum(T.home_inflight),sites:flNum(T.site_inflight),partial:T.slots_complete===false};
  const hu=cards.map(c=>flNum(c.live&&c.live.inflight_count)??flNum(c.host&&c.host.inflight)),hs=cards.map(c=>flNum(c.live&&c.live.slots)??flNum(c.host&&c.host.slots));
  const tun=new Map(((ov&&ov.hosts)||[]).filter(h=>h.tunnel).map(h=>[h.name,h])),su=[],ss=[];
  const names=new Set([...((live&&live.sites)||[]).map(s=>s.name),...tun.keys()]);
  for(const n of names){
    const s=((live&&live.sites)||[]).find(x=>x.name===n),h=tun.get(n),pcs=((live&&live.pcs)||[]).filter(p=>p.site===n);
    const seen=(s?(s.inflight||[]).length:0)+pcs.reduce((a,p)=>a+(p.inflight||[]).length,0);   // request bricks on screen: never fewer than these
    su.push(Math.max(flNum(s&&s.booked_count)??flNum(h&&h.inflight)??0,seen));ss.push(flNum(s&&s.slots)??flNum(h&&h.slots));
  }
  const all=hu.concat(su),known=hs.concat(ss).filter(v=>v!=null),home=flSum(hu);
  return {used:all.length&&all.every(v=>v!=null)?all.reduce((a,b)=>a+b,0):null,slots:known.length?known.reduce((a,b)=>a+b,0):null,
    home,sites:su.reduce((a,b)=>a+b,0),partial:known.length<hs.length+ss.length};
}
function flCurrentSpeed(live){
  const seen=new Set(),values=[];
  const take=(chip,key)=>{
    if(seen.has(key))return;
    seen.add(key);
    const tps=flNum(chip&&chip.tokens_per_s);
    if(tps!=null&&tps>0)values.push(tps);
  };
  for(const [kind,items] of [['host',(live&&live.hosts)||[]],['pc',(live&&live.pcs)||[]],['site',(live&&live.sites)||[]]]){
    for(const [itemIndex,item] of items.entries())for(const [chipIndex,chip] of ((item&&item.inflight)||[]).entries()){
      const id=String((chip&&(chip.request_id||chip.short_id))||'');
      take(chip,id||`${kind}:${item.id||item.name||itemIndex}:${chipIndex}`);
    }
  }
  for(const [index,chip] of ((live&&live.unattributed_inflight)||[]).entries()){
    const id=String((chip&&(chip.request_id||chip.short_id))||'');
    take(chip,id||`unattributed:${index}`);
  }
  const history=(typeof TOKS==='undefined'?null:TOKS.data)||null;
  const fallback=flNum(history&&history.running_avg_tok_s);
  return {avg:values.length?values.reduce((a,b)=>a+b,0)/values.length:fallback,samples:values.length,
    source:values.length?'live':(fallback==null?'none':'fleet'),running_with_data:flNum(history&&history.running_with_data),running_total:flNum(history&&history.running_total)};
}
function flKpis(live,cards,ov){
  const q=live&&live.collected&&live.collected.queue?live.queue.depth:null;
  const decisions=(live&&live.decisions)||[];
  const recent=o=>decisions.filter(d=>d.outcome===o&&d.age_s<=300).length;
  const T=flTotals(live,cards,ov),used=T.used,slots=T.slots,speed=flCurrentSpeed(live);
  const entries=(live&&live.queue&&live.queue.entries)||[];
  const oldest=entries.length?Math.max(...entries.map(e=>flNum(e.wait_s)||0)):null;
  const speedNote=speed.avg==null?'':speed.samples?`tok/s · ${speed.samples} active ${speed.samples===1?'request':'requests'}`:`tok/s · ${speed.running_with_data||0} of ${speed.running_total||0} running devices`;
  const k=(label,val,cls,sub,tip)=>'<div class="fl-kpi '+(cls||'')+'"'+(tip?' title="'+esc(tip)+'"':'')+'><span>'+label+'</span><strong>'+val+(sub?' <small>'+sub+'</small>':'')+'</strong></div>';
  return k('Queued',q==null?'<small>not collected</small>':q,q>0?'warn':'')
   +k('In flight',used==null?'<small>not collected</small>':used,used>0?'run':'',slots!=null?'of '+slots+(T.partial?'+':'')+' slots':'',T.sites>0?T.home+' home · '+T.sites+' at sites':'')
   +k('Current avg speed',speed.avg==null?'<small>not collected</small>':esc(speed.avg.toFixed(1)),speed.avg==null?'':'run',speedNote,speed.samples?'Average tokens/s across current in-flight requests':'Measured average across the current running-device set')
   +k('Oldest wait',oldest==null?(q===0?'—':'<small>not collected</small>'):dur(oldest))
   +k('Shed · 5 min',live?recent('shed'):'<small>not collected</small>',live&&recent('shed')>0?'bad':'')
   +k('Rerouted · 5 min',live?recent('rerouted'):'<small>not collected</small>',live&&recent('rerouted')>0?'warn':'')
   +k('Errors · 5 min',live?recent('error'):'<small>not collected</small>',live&&recent('error')>0?'bad':'');
}
function flCards(live,ov){
  const lh=new Map(((live&&live.hosts)||[]).map(h=>[h.name,h]));
  const hosts=((ov&&ov.hosts)||[]).filter(h=>!h.tunnel&&h.kind!=='pc');
  const names=new Set(hosts.map(h=>h.name));
  const cards=hosts.map(h=>({key:h.name,name:h.name,host:h,live:lh.get(h.name)||null}));
  for(const l of ((live&&live.hosts)||[]))if(!names.has(l.name))cards.push({key:l.name,name:l.name,host:null,live:l});
  return cards;
}
const flPcKey=p=>(p.site||'')+'/'+p.id;
function flGeometry(){
  const st=$('#fl-stage'),lane=$('#fl-queue');if(!st||!lane)return null;
  const S=st.getBoundingClientRect(),L=lane.getBoundingClientRect(),tx=7,ly=L.bottom-S.top;
  const anchors=new Map();
  st.querySelectorAll('.fl-anchor:not(.hide)').forEach(el=>{const r=el.getBoundingClientRect();if(!r.width)return;const top=r.top-S.top;anchors.set(el.dataset.anchor,{cx:r.left-S.left+r.width/2,top,rail:top-16})});
  return {tx,ly,anchors,w:S.width,h:S.height};
}
function flPathTo(g,key){const a=g.anchors.get(key);return a?'M'+g.tx+' '+g.ly+'V'+a.rail+'H'+a.cx.toFixed(1)+'V'+a.top.toFixed(1):null}
function flReroutePath(g,from,to){const a=g.anchors.get(from),b=g.anchors.get(to);return a&&b?'M'+a.cx.toFixed(1)+' '+a.top.toFixed(1)+'V'+a.rail+'H'+g.tx+'V'+b.rail+'H'+b.cx.toFixed(1)+'V'+b.top.toFixed(1):null}
function flDrawStatic(){
  const g=FL.geo=flGeometry();if(!g)return;
  const svg=$('#fl-svg');svg.setAttribute('viewBox','0 0 '+Math.max(1,g.w)+' '+Math.max(1,g.h));
  let d='';for(const key of g.anchors.keys())d+='<path class="fl-rail" d="'+flPathTo(g,key)+'"/>';
  $('#fl-static').innerHTML=d;
}
function flPulse(outcome,path,labelAt,label){
  if(flReduced()||!path||document.hidden)return;
  const c='var('+flOut(outcome).v+')',box=$('#fl-pulses'),id='p'+Math.random().toString(36).slice(2,8);
  let html='<g id="'+id+'"><path class="fl-trace" pathLength="1" d="'+path+'" stroke="'+c+'"/><circle r="5.5" fill="'+c+'"><animateMotion dur="0.9s" begin="0s" fill="freeze" path="'+path+'"/></circle>';
  if(labelAt)html+='<g class="fl-shedmark"><text x="'+labelAt.x+'" y="'+labelAt.y+'">✕ '+esc(label||'')+'</text></g>';
  box.insertAdjacentHTML('beforeend',html+'</g>');
  setTimeout(()=>{const el=document.getElementById(id);if(el)el.remove()},3800);
}
function flHit(key,outcome){
  if(flReduced())return;
  const el=document.querySelector('.fl-card[data-anchor="'+CSS.escape(key)+'"]');if(!el)return;
  el.style.setProperty('--hit','var('+flOut(outcome).v+')');el.classList.add('hit');setTimeout(()=>el.classList.remove('hit'),1300);
}
function flRoutePulses(live){
  const g=FL.geo;if(!g)return;
  const fresh=r=>live.ts-r.ts<=30;
  for(const r of ((live&&live.routes)||[]).slice().reverse()){
    if(r.outcome==='not_reported')continue;
    const key=r.request_id+'|'+(r.device||'-')+'|'+r.outcome;
    if(FL.seen.has(key))continue;FL.seen.add(key);
    if(!FL.primed||!fresh(r))continue;
    const to=r.device_name;
    if(r.outcome==='shed'||(r.outcome==='error'&&!to)){
      const p='M'+g.tx+' '+g.ly+'V'+(g.ly+26);
      flPulse(r.outcome,p,{x:g.tx+10,y:g.ly+22},r.outcome==='shed'?'shed · busy':'error');
      const lane=$('#fl-queue');lane.classList.add('flash');setTimeout(()=>lane.classList.remove('flash'),1200);
    }else if(to){
      const mk=n=>FL.hostKey.get(n)||n,from=r.from_device_name;
      const p=r.outcome==='rerouted'&&from&&g.anchors.has(mk(from))?flReroutePath(g,mk(from),mk(to)):flPathTo(g,mk(to));
      flPulse(r.outcome,p);flHit(mk(to),r.outcome);
    }
  }
  if(FL.seen.size>3000)FL.seen.clear();
}
function flRenderTicker(live){
  const ol=$('#fl-ticker'),ds=((live&&live.decisions)||[]).slice(0,FL_TICKER_MAX);
  const keep=new Set();
  ds.forEach((d,i)=>{
    const key=String(d.id);keep.add(key);let li=FL.t.get(key);const html=flTickerHTML(d);
    if(!li){li=document.createElement('li');if(FL.primed&&!flReduced())li.className='fl-enter';li.dataset.k=key;FL.t.set(key,li);ol.append(li)}
    if(li._h!==html){li.innerHTML=html;li._h=html}
    li.style.order=i;li.classList.toggle('fl-more',i>=FL_TICKER_SHORT);
  });
  for(const[key,li]of FL.t)if(!keep.has(key)){FL.t.delete(key);li.remove()}
  const tm=$('#fl-tmore');if(tm){tm.hidden=ds.length<=FL_TICKER_SHORT;setText(tm,ol.classList.contains('all')?'Show fewer':'Show all '+ds.length)}
  $('#fl-tempty').hidden=ds.length>0;$('#fl-tempty').textContent=live?'No routing decisions recorded yet':'Waiting for feed';
}
/* ---- zones: a machine is "working" only while a fleet task runs on it or waits for it (user activity, VRAM,
   loaded models do not count). It stays up for FL_ZONE_HOLD_MS after its last task so short gaps do not bounce it. */
const FL_ZONE_HOLD_MS=10000,FL_RANK_MS=4000;
function flUtil(gpus){const u=(gpus||[]).map(g=>flNum(g.utilization_pct)).filter(v=>v!=null);return u.length?Math.max(...u):0}
function flHostTasks(c,entries,busySlots){
  const d=flMemberData(c),n=Math.max(d.used||0,(c.live&&c.live.inflight||[]).length,busySlots.has('h:'+c.name)?1:0);
  return n+entries.filter(e=>(e.targets||[]).length===1&&e.targets[0]===c.name).length;
}
const flPcTasks=(p,busySlots)=>Math.max(flNum(p.inflight_count)||0,(p.inflight||[]).length,busySlots.has('p:'+flPcKey(p))?1:0);
function flWorking(key,tasks,now){
  if(tasks>0){FL.lastBusy.set(key,now);return true}
  const t=FL.lastBusy.get(key);if(t==null)return false;
  if(now-t<FL_ZONE_HOLD_MS){flWakeAt(t+FL_ZONE_HOLD_MS+50);return true}
  FL.lastBusy.delete(key);return false;
}
/* Busiest first by tasks, then GPU utilisation; utilisation within 15 points keeps the previous order (hysteresis). */
function flRankWork(list,prev,score){
  const idx=new Map((prev||[]).map((k,i)=>[k,i])),sc=new Map(list.map(x=>[x.key,score(x)]));
  return list.slice().sort((a,b)=>{const x=sc.get(a.key),y=sc.get(b.key);
    return y[0]-x[0]||(Math.abs(y[1]-x[1])>15?y[1]-x[1]:0)||(idx.get(a.key)??1e6)-(idx.get(b.key)??1e6)||String(a.name).localeCompare(String(b.name),undefined,{numeric:true})});
}
/* Idle tiles: ready first, then in use by its user / customer, then offline and unknown; by name inside each group,
   so a tile only moves when its own state changes. */
const FL_IDLE_RANK={available:0,online:0,busy:0,pending:1,user:2,circuit:3,offline:4,unknown:5};
function flRankIdle(list,stateKey){
  return list.slice().sort((a,b)=>(FL_IDLE_RANK[stateKey(a)]??5)-(FL_IDLE_RANK[stateKey(b)]??5)||String(a.name).localeCompare(String(b.name),undefined,{numeric:true}));
}
function flWakeAt(t){const d=Math.max(30,t-performance.now());if(FL.zoneWake&&FL.zoneWake.at<=t)return;clearTimeout(FL.zoneWake&&FL.zoneWake.id);FL.zoneWake={at:t,id:setTimeout(()=>{FL.zoneWake=null;if(tab==='live'&&!document.hidden&&!FL.paused)flRender()},d)}}
function flCardRects(){const m=new Map();document.querySelectorAll('#fleet-live .fl-card[data-k]').forEach(el=>m.set(el.dataset.k,el.getBoundingClientRect()));return m}
/* Card FLIP: a moved card slides from where it was (transform only, layout never overlaps); a card that changes size
   scales from its old box; a card that only grows reveals its new height with a clip. */
function flCardFlip(before){
  document.querySelectorAll('#fleet-live .fl-card[data-k]').forEach(el=>{
    const o=before.get(el.dataset.k);if(!o)return;
    const n=el.getBoundingClientRect(),dx=o.left-n.left,dy=o.top-n.top,dw=Math.abs(o.width-n.width)>2,grow=n.height-o.height>2;
    if(Math.abs(dx)<1&&Math.abs(dy)<1&&!dw&&!grow)return;
    if(el._anim)el._anim.cancel();
    let kf;
    if(dw)kf=[{transformOrigin:'0 0',transform:'translate('+dx+'px,'+dy+'px) scale('+(o.width/n.width)+','+(o.height/n.height)+')'},{transformOrigin:'0 0',transform:'none'}];
    else kf=[{transform:'translate('+dx+'px,'+dy+'px)',clipPath:grow?'inset(0 0 '+(n.height-o.height)+'px 0 round 12px)':'inset(0 round 12px)'},{transform:'none',clipPath:'inset(0 round 12px)'}];
    const a=el.animate(kf,{duration:520,easing:BX_EASE});el._anim=a;a.onfinish=a.oncancel=()=>{if(el._anim===a)el._anim=null};
  });
}
function flRender(){
  const live=FL.live,ov=typeof OV!=='undefined'?OV:null,epoch=FL.fetchEpoch||Date.now()/1000,now=performance.now();
  const motion=FL.primed&&!flReduced()&&!FL.paused&&!document.hidden&&tab==='live';
  const beforeCards=motion?flCardRects():null,beforeBricks=bxRects();
  if(!motion)bxCancelAll();
  const entries=(live&&live.queue&&live.queue.entries)||[];
  $('#fleet-live').classList.toggle('fl-stale',!!FL.failed);
  $('#fl-sample').classList.toggle('hide',!(live&&live.sample===true));
  FQ.items=fqItems(live,epoch);
  const plan=bxPlan(live,epoch,motion,now);
  // one fleet: every home GPU host and every cafe PC is the same kind of unit
  const hostCards=flCards(live,ov),pcs=(live&&live.pcs)||[],siteOf=new Map(((live&&live.sites)||[]).map(s=>[s.name,s]));
  FL.hostKey=new Map(hostCards.map(c=>[c.name,c.key]));
  const units=hostCards.map(c=>Object.assign(flHostUnit(c),{tasks:flHostTasks(c,entries,plan.busy),util:flUtil(c.host&&c.host.gpus)}))
    .concat(pcs.map(p=>Object.assign(flPcUnit(p,siteOf.get(p.site),plan.taken.get('p:'+flPcKey(p))),{tasks:flPcTasks(p,plan.busy),util:flUtil(p.gpus)})));
  const qOn=!!(live&&live.collected&&live.collected.queue),routesNow=(live&&live.routes)||[];
  for(const u of units){   // per-machine queue and last route (feeds that do not name them are derived from the queue entries / route list)
    u.qAll=qOn?entries.length:null;u.qLocal=qOn?entries.filter(e=>(e.targets||[]).includes(u.name)).length:null;
    const r=routesNow.find(x=>x.device_name===u.name||x.pc===u.name);u.lastSeen=r&&(r.state==='finished'||r.state==='error')?{outcome:r.outcome||r.state,model:r.model,ts:r.ts}:null}
  flFire=flFireMap(units.map(u=>[u.key,(u.done||{}).recent]));
  const work=units.filter(u=>flWorking('u:'+u.key,u.tasks,now)),idle=units.filter(u=>!work.includes(u));
  const workSorted=fqHoldOrder('u',work,u=>u.key,l=>flRankWork(l,FL.order,u=>[u.tasks,u.util]),FL_RANK_MS);FL.order=workSorted.map(u=>u.key);
  const idleSorted=flRankIdle(idle,u=>u.S.key);
  setHTML($('#fl-kpis'),flKpis(live,hostCards,ov));
  FL.compact=false;setHTML($('#fl-grid'),workSorted.map(u=>flUnitHTML(u,epoch)).join(''));
  FL.compact=true;setHTML($('#fl-idle'),idleSorted.map(u=>fqMarkIdle(flUnitHTML(u,epoch),true)).join(''));FL.compact=false;
  flFanSync();
  if(!units.length)setHTML($('#fl-grid'),'<p class="fl-empty" data-k="empty">'+(ov?'No machines reported':'Waiting for fleet overview')+'</p>');
  // bricks into their containers, then motion
  bxApply(plan,motion,beforeBricks);
  const qdiag=FQ.items.filter(q=>q.kind==='diagnostic').length,collected=live&&live.collected&&live.collected.queue;
  const routing=(plan.places.get('q')||[]).filter(k=>(BX.recs.get(k)||{}).state==='route').length;
  $('#fl-qcount').textContent=!live?'waiting for feed':entries.length+' waiting'+(routing?' · '+routing+' routing':'')+(qdiag?' · '+qdiag+' diagnostic':'')+(FQ.diagErr?' · diagnostic feed unavailable':'');
  $('#fl-qnote').textContent='';$('#fl-qnote').title=live&&live.queue&&live.queue.source?'source: '+live.queue.source+(collected?'':' (route events)'):'';
  const empty=$('#fl-qempty');empty.hidden=$('#fl-qlane').children.length>0;
  empty.textContent=!live?'Waiting for feed':'Queue empty';
  const unrep=$('#fl-unrep'),un=(live&&live.unattributed_inflight)||[],nr=(live&&live.not_reported)||[];
  unrep.classList.toggle('hide',!nr.length);setHTML(unrep,flUnrepHTML([],nr,epoch));
  $('#fl-traysec').classList.toggle('hide',!$('#fl-tray').children.length);
  flRenderTicker(live);
  if(motion){
    // measure every landing spot in the final layout before any card starts its own FLIP transform
    document.querySelectorAll('#fleet-live .fl-card').forEach(el=>{if(el._anim){el._anim.cancel();el._anim=null}});
    for(const el of BX.els.values())if(el._anim){el._anim.cancel();el._anim=null}
    const afterBricks=bxRects();
    flCardFlip(beforeCards);bxAnimate(beforeBricks,afterBricks);
  }
  fqRefreshDrawer();
  flTick();
}
function flTick(){
  const now=Date.now()/1000;
  document.querySelectorAll('#fleet-live [data-el]').forEach(el=>setText(el,dur(now-(+el.dataset.el))));
  const s=$('#fl-status');let cls='fl-pill d',txt='Connecting…';
  const age=FL.fetchedAt?(performance.now()-FL.fetchedAt)/1000:null,stale=!FL.paused&&age!=null&&age>10;
  if(FL.paused){cls='fl-pill a';txt='Paused'}
  else if(FL.failed){cls='fl-pill r';txt=FL.fetchedAt?'Feed unavailable · last data '+dur(age)+' ago':'Feed unavailable'}
  else if(stale){cls='fl-pill a';txt='Stale · last data '+dur(age)+' ago'}
  else if(FL.live){cls='fl-pill g live';txt='Live · updated '+dur(age)+' ago'}
  setClass(s,cls);setText(s,txt);
  $('#fleet-live').classList.toggle('fl-stale',!!FL.failed||stale);
  const sn=$('#fl-stalenote');if(sn){sn.hidden=!stale&&!FL.failed;if(!sn.hidden)setText(sn,'The live feed has not answered for '+dur(age||0)+'; what you see is the last snapshot.')}
}
async function flPoll(){
  if(FL.busy||FL.paused||document.hidden||tab!=='live')return;
  FL.busy=true;
  try{
    const r=await fetch('/fleet/live?limit=100',{cache:'no-store',signal:AbortSignal.timeout(8000)});
    if(!r.ok)throw Error('HTTP '+r.status);
    const d=await r.json();if(!d||!Array.isArray(d.hosts)||!d.queue)throw Error('Invalid live feed');
    if(pageBuildCheck(d.page_build))return;
    FL.live=d;FL.failed=false;FL.fetchedAt=performance.now();FL.fetchEpoch=Date.now()/1000;
  }catch(_){FL.failed=true}
  finally{FL.busy=false}
  flRender();FL.primed=FL.primed||!!FL.live;
}
function flKick(){clearInterval(FL.timer);flPoll();FL.timer=setInterval(()=>{if(tab!=='live'){clearInterval(FL.timer);FL.timer=null;return}flPoll()},1500)}
setInterval(()=>{if(tab==='live'&&!document.hidden)flTick()},1000);
$('#fl-tmore').onclick=()=>{const ol=$('#fl-ticker'),all=ol.classList.toggle('all');$('#fl-tmore').setAttribute('aria-expanded',String(all));flRenderTicker(FL.live)};
$('#fl-pause').onclick=()=>{FL.paused=!FL.paused;$('#fl-pause').textContent=FL.paused?'▶ Resume':'Ⅱ Pause';$('#fl-pause').setAttribute('aria-pressed',String(FL.paused));if(!FL.paused){FL.primed=false;flKick()}flTick()};
addEventListener('resize',()=>{if(tab==='live')flDrawStatic()});
matchMedia('(prefers-reduced-motion: reduce)').addEventListener('change',()=>{if(tab==='live')flFanSync()});
document.addEventListener('visibilitychange',()=>{if(document.hidden){bxCancelAll();return}if(tab==='live'){FL.primed=false;flKick()}});
if(typeof ResizeObserver!=='undefined')new ResizeObserver(()=>{if(tab==='live')flDrawStatic()}).observe($('#fl-stage'));
/* FLEET-LIVE-END */
/* FLEET-QUEUE-BEGIN: one top queue for every waiting request (admission queue + diagnostic batch rows).
   Boxes are draggable to reorder them on screen only (the front's order is unchanged), hover shows the
   details, click opens them in the Events drawer with the routing context the live feed carries. */
const FQ={order:[],sel:null,selItem:null,drag:null,diag:[],diagAt:null,diagErr:null,idle:new Set(),items:[]};
function fqItems(live,epoch){
  const out=[];
  for(const e of ((live&&live.queue&&live.queue.entries)||[])){
    const w=flNum(e.wait_s);
    out.push({key:e.request_id?String(e.request_id):flQKey(e),queued_at:e.queued_at??null,kind:'inference',model:e.model||null,client:e.client||null,priority:e.priority||null,status:'queued',
      since:w!=null?epoch-w:null,request_id:e.request_id||null,position:e.position??null,targets:e.targets||[],any:!!e.any_capable,
      target:flTarget(e),model_source:e.model_source||null});
  }
  for(const d of FQ.diag){
    const st=d.status==='running'?d.started_at:d.enqueued_at;
    const gpu=d.gpu_label||(d.gpu_index!=null?'GPU '+d.gpu_index:null);
    out.push({key:'diag:'+d.id,kind:'diagnostic',model:d.model||null,client:'diagnostic batch',priority:null,status:d.status,
      since:Number.isFinite(st)?st:null,request_id:null,batch:String(d.id).split(':')[0],device:d.device_label||d.device||null,gpu,
      target:(d.status==='running'?'running on ':'for ')+(d.device_label||d.device||'device not reported')+(gpu?' · '+gpu:''),reason:d.wait_reason||null});
  }
  const idx=new Map(FQ.order.map((k,i)=>[k,i]));
  const sorted=out.map((it,i)=>({it,i})).sort((a,b)=>{const x=idx.has(a.it.key)?idx.get(a.it.key):1e6+a.i,y=idx.has(b.it.key)?idx.get(b.it.key):1e6+b.i;return x-y}).map(x=>x.it);
  FQ.order=FQ.order.filter(k=>out.some(it=>it.key===k));
  return sorted;
}
function fqStateText(it){
  if(it.kind==='diagnostic')return it.status==='running'?'running':'queued';
  return (it.position!=null?'#'+it.position+' · ':'')+(it.priority||'waiting');
}
function fqBoxHTML(it){
  const st=it.kind==='diagnostic'?(it.status==='running'?'run':'wait'):(it.state||'wait');
  const tip=[it.client,fqStateText(it),it.reason||it.target].filter(Boolean).join(' · ');
  return taskBrick({k:it.key,model:it.model,since:it.since,state:st,cls:'fq-box fb-q'+(it.kind==='diagnostic'?' bk-diag fq-diag':'')+(FQ.sel===it.key?' fq-sel':''),aria:(it.model||'request')+' · '+tip});
}
function fqFields(it){
  const now=Date.now()/1000;
  return [['Kind',it.kind==='diagnostic'?'Diagnostic batch row':'Inference request'],['Model',it.model||'not collected'],['Client',it.client||'not collected'],
    ['State',fqStateText(it)],['Wait',it.since!=null?dur(now-it.since):'not reported'],
    ...(it.kind==='diagnostic'?[['Device',it.device||'not reported'],['GPU',it.gpu||'not reported'],['Wait reason',it.reason||'not reported'],['Batch',it.batch]]
      :[['Target',it.target],['Candidates',it.any?'any capable GPU':(it.targets.length?it.targets.join(', '):'not collected')],['Request',it.request_id||'not collected']])];
}
const fqDL=rows=>'<dl class="fq-dl">'+rows.map(([k,v])=>'<dt>'+esc(k)+'</dt><dd>'+(typeof v==='object'&&v&&v.html?v.html:esc(v))+'</dd>').join('')+'</dl>';
/* Routing context for one request id from the live feed: route phases carry device/GPU/fallback; routing
   decisions carry no request id, so the nearest one with the same model (and client) is shown and labelled. */
function fqContext(rid,it){
  const live=FL.live||{},routes=rid?(live.routes||[]).filter(r=>String(r.request_id)===String(rid)):[];
  let card=null;for(const c of (live.hosts||[]))for(const x of (c.inflight||[]))if(String(x.request_id)===String(rid))card={host:c.name,x};
  for(const p of (live.pcs||[]))for(const x of (p.inflight||[]))if(String(x.request_id)===String(rid))card={host:p.name,x};
  const r=routes.slice().sort((a,b)=>(b.ts||0)-(a.ts||0))[0]||null;
  const model=(it&&it.model)||(r&&r.model)||(card&&card.x.model),client=it&&it.client,t0=(it&&it.since)||(r&&r.queued_at)||null;
  const host=(r&&r.device_name)||(card&&card.host)||(it&&it.targets&&it.targets.length===1?it.targets[0]:null);
  const dec=(live.decisions||[]).filter(d=>d.model&&model&&d.model===model&&(!client||!d.client||d.client===client)&&(!host||!d.host||d.host===host)&&(t0==null||Math.abs((d.ts||0)-t0)<120))
    .sort((a,b)=>Math.abs((a.ts||0)-(t0||a.ts||0))-Math.abs((b.ts||0)-(t0||b.ts||0)))[0]||null;
  return {r,card,dec,routes};
}
function fqDrawerHTML(it,rid){
  const c=fqContext(rid||(it&&it.request_id),it),r=c.r,x=c.card&&c.card.x;
  const model=(it&&it.model)||(r&&r.model)||(x&&x.model);
  const head=it?(FQ.items.some(q=>q.key===it.key)?'Waiting in the queue':'Left the queue'):(x?'Running':'Request');
  const dev=(r&&r.device_name)||(c.card&&c.card.host)||(it&&it.kind==='diagnostic'?it.device:null);
  const gpu=r&&r.gpu_index!=null?'GPU '+r.gpu_index:x&&x.gpu_index!=null?'GPU '+x.gpu_index:(it&&it.gpu)||null;
  const fb=(r&&(r.from_device_name||r.from_device))||(x&&x.rerouted_from)||null;
  const rows=[['Selected device',dev||(it&&it.kind!=='diagnostic'?(it.targets.length===1?it.targets[0]+' (assigned, not started)':'not selected yet'):'not reported')],
    ['GPU',gpu||'not reported'],['Model',{html:model?modelBadge(model):'not collected'}],
    ['Wait',r&&Number.isFinite(r.wait_ms)?fmtMs(r.wait_ms):(it&&it.since!=null?dur(Date.now()/1000-it.since)+(head==='Waiting in the queue'?' so far':''):'not reported')],
    ['Outcome',r?(flOut(r.outcome).t+' · '+(r.state||'state not reported')):(x?'running':'no route event yet')],
    ['Latency',r&&Number.isFinite(r.latency_ms)?fmtMs(r.latency_ms):'not reported'],
    ['Fallback',fb?'rerouted from '+fb:'no fallback recorded'],
    ...(r&&r.attribution_basis?[['PC match',r.attribution_basis]]:[]),...(r&&r.why?[['Route note',r.why]]:[])];
  return '<div class="fq-detail" id="fq-detail"><button class="fq-back" type="button" data-fq-back>← All events</button>'
   +'<small style="display:block;margin-top:10px;color:var(--muted-foreground)">Live item · '+esc(head)+'</small><h3>'+esc(model||'model not collected')+'</h3>'
   +(it?'<h4>Queue item</h4>'+fqDL(fqFields(it)):'')
   +'<h4>Routing</h4>'+fqDL(rows)
   +'<h4>Routing decision</h4>'+(c.dec?fqDL([['Time',hhmm(c.dec.ts)],['Outcome',flOut(c.dec.outcome).t],['Host',c.dec.host||'not recorded'],['Client',c.dec.client||'not recorded'],['Reason',c.dec.why||'no reason recorded']])
      +'<p class="fq-note">Decisions carry no request id: this is the nearest decision for the same model'+(it&&it.client?', client':'')+' and host within 2 minutes, so it may belong to a sibling request.</p>':'<p class="fq-note">No matching routing decision (same model'+(it&&it.client?', client':'')+' and host, within 2 minutes) in the recent decisions.</p>')
   +(c.routes.length>1?'<h4>Route phases</h4>'+fqDL(c.routes.slice().sort((a,b)=>(a.ts||0)-(b.ts||0)).map(p=>[hhmm(p.ts),(p.state||'?')+' · '+(p.device_name||'device not reported')])):'')
   +'</div>';
}
function fqOpen(it,rid){
  FQ.sel=it?it.key:null;FQ.selItem=it||null;FQ.selRid=rid||(it&&it.request_id)||null;
  $('#ev-drawer-list').innerHTML=fqDrawerHTML(it,FQ.selRid);toggleDrawer(true);
  document.querySelectorAll('#fl-qlane .fq-box').forEach(b=>b.classList.toggle('fq-sel',b.dataset.k===FQ.sel));
}
function fqRefreshDrawer(){
  if(!$('#fq-detail')||$('#ev-drawer').getAttribute('aria-hidden')!=='false')return;
  const it=FQ.items.find(q=>q.key===FQ.sel)||FQ.selItem;if(it)FQ.selItem=it;
  const html=fqDrawerHTML(it,FQ.selRid);const box=$('#ev-drawer-list');if(box._fq!==html){box.innerHTML=html;box._fq=html}
}
const fqPop=document.createElement('div');fqPop.id='fq-pop';fqPop.hidden=true;fqPop.setAttribute('role','tooltip');document.body.append(fqPop);
function fqShowPop(el){
  if(FQ.drag)return;
  const it=FQ.items.find(q=>q.key===el.dataset.k),rec=BX.recs.get(el.dataset.k);
  if(!it&&!rec)return;
  const rows=it?fqFields(it):bxFields(rec),model=(it&&it.model)||(rec&&rec.model);
  fqPop.innerHTML='<b>'+esc(model||'request')+'</b>'+fqDL(rows)+'<div class="fq-note">Click for routing details</div>';
  fqPop.hidden=false;const r=el.getBoundingClientRect(),w=fqPop.offsetWidth,h=fqPop.offsetHeight;
  let left=Math.min(Math.max(8,r.left),innerWidth-w-8),top=r.bottom+6;if(top+h>innerHeight-8)top=Math.max(8,r.top-h-6);
  fqPop.style.left=left+'px';fqPop.style.top=top+'px';
}
function fqHidePop(){fqPop.hidden=true}
function fqRenderLane(live,epoch){FQ.items=fqItems(live,epoch);return FQ.items}
/* drag to reorder: the box moves inside the lane while the pointer crosses other boxes; order is kept per session */
function fqDragStart(e,box){
  if(e.button>0)return;
  const onGrip=!!e.target.closest('.fq-grip');if(e.pointerType==='touch'&&!onGrip)return;
  FQ.drag={box,x:e.clientX,y:e.clientY,moved:false,id:e.pointerId};
}
function fqDragMove(e){
  const d=FQ.drag;if(!d||e.pointerId!==d.id)return;
  if(!d.moved){if(Math.hypot(e.clientX-d.x,e.clientY-d.y)<6)return;d.moved=true;d.box.classList.add('fq-dragging');fqHidePop();try{d.box.setPointerCapture(e.pointerId)}catch(_){}}
  e.preventDefault();
  const lane=$('#fl-qlane'),boxes=[...lane.querySelectorAll('.fq-box')].filter(b=>b!==d.box);
  let before=null;for(const b of boxes){const r=b.getBoundingClientRect();if(e.clientY<r.top-4)continue;if(e.clientY>r.bottom+4)continue;if(e.clientX<r.left+r.width/2){before=b;break}}
  if(!before){const firstBelow=boxes.find(b=>b.getBoundingClientRect().top>e.clientY+4);before=firstBelow||null}
  if(before!==d.box.nextSibling)lane.insertBefore(d.box,before);
}
function fqDragEnd(e){
  const d=FQ.drag;if(!d||(e&&e.pointerId!==d.id))return;FQ.drag=null;
  if(d.moved){d.box.classList.remove('fq-dragging');FQ.order=[...$('#fl-qlane').querySelectorAll('.fq-box')].map(b=>b.dataset.k);d.box._noclick=true;fqHint()}
}
function fqMove(box,dir){
  const keys=FQ.items.map(q=>q.key),i=keys.indexOf(box.dataset.k),j=i+dir;if(i<0||j<0||j>=keys.length)return;
  [keys[i],keys[j]]=[keys[j],keys[i]];FQ.order=keys;flRender();const nb=$('#fl-qlane').querySelector('[data-k="'+CSS.escape(keys[j])+'"]');if(nb)nb.focus();fqHint();
}
function fqHint(){const h=$('#fq-hint');if(h)h.innerHTML=FQ.order.length?'Custom order on this screen only · <button type="button" class="fq-reset" data-fq-reset>Reset</button>':''}
(function fqWire(){
  const lane=$('#fl-qlane');if(!lane)return;
  const head=$('#fl-queue .fl-lane-head');if(head&&!$('#fq-hint'))head.insertAdjacentHTML('beforeend','<span id="fq-hint" class="fq-hint"></span>');fqHint();
  lane.addEventListener('pointerdown',e=>{const b=e.target.closest('.fq-box');if(b&&e.pointerType!=='touch')fqDragStart(e,b)});
  addEventListener('pointermove',fqDragMove,{passive:false});addEventListener('pointerup',fqDragEnd);addEventListener('pointercancel',e=>{const d=FQ.drag;if(d){d.box.classList.remove('fq-dragging');FQ.drag=null}});
  lane.addEventListener('click',e=>{const b=e.target.closest('.fb[data-k]');if(!b)return;if(b._noclick){b._noclick=false;return}const it=FQ.items.find(q=>q.key===b.dataset.k);fqHidePop();if(it)fqOpen(it);else fqOpen(null,b.dataset.k)});
  lane.addEventListener('keydown',e=>{const b=e.target.closest('.fq-box');if(!b)return;if(e.key==='Enter'||e.key===' '){e.preventDefault();const it=FQ.items.find(q=>q.key===b.dataset.k);if(it)fqOpen(it)}else if(e.altKey&&(e.key==='ArrowLeft'||e.key==='ArrowRight')){e.preventDefault();fqMove(b,e.key==='ArrowLeft'?-1:1)}});
  lane.addEventListener('pointerover',e=>{const b=e.target.closest('.fb[data-k]');if(b&&e.pointerType!=='touch')fqShowPop(b)});
  lane.addEventListener('pointerout',e=>{const b=e.target.closest('.fb[data-k]');if(b&&!b.contains(e.relatedTarget))fqHidePop()});
  lane.addEventListener('focusin',e=>{const b=e.target.closest('.fb[data-k]');if(b)fqShowPop(b)});lane.addEventListener('focusout',fqHidePop);
  addEventListener('scroll',fqHidePop,{passive:true});
  $('#fl-queue').addEventListener('click',e=>{if(e.target.closest('[data-fq-reset]')){FQ.order=[];fqHint();flRender()}});
  const stage=$('#fl-stage');
  stage.addEventListener('click',e=>{const c=e.target.closest('.fb[data-k]');if(!c||c.closest('#fl-qlane'))return;fqHidePop();fqOpen(null,c.dataset.k)});
  stage.addEventListener('keydown',e=>{const c=e.target.closest('.fb[data-k]');if(!c||c.closest('#fl-qlane')||(e.key!=='Enter'&&e.key!==' '))return;e.preventDefault();fqOpen(null,c.dataset.k)});
  stage.addEventListener('pointerover',e=>{const b=e.target.closest('.fb[data-k]');if(b&&e.pointerType!=='touch'&&!b.closest('#fl-qlane'))fqShowPop(b)});
  stage.addEventListener('pointerout',e=>{const b=e.target.closest('.fb[data-k]');if(b&&!b.contains(e.relatedTarget)&&!b.closest('#fl-qlane'))fqHidePop()});
  $('#ev-drawer-list').addEventListener('click',e=>{if(e.target.closest('[data-fq-back]')){FQ.sel=null;FQ.selItem=null;FQ.selRid=null;renderDrawerEvents();document.querySelectorAll('#fl-qlane .fq-sel').forEach(b=>b.classList.remove('fq-sel'))}},true);
})();
/* Re-rank at most every 6 s; in between keep the shown order (new cards go last, gone ones drop out). */
const FQ_HOLD={};
function fqHoldOrder(id,list,key,sort,ms){
  const h=FQ_HOLD[id],now=Date.now();
  if(!h||now-h.at>(ms||6000)){const out=sort(list);FQ_HOLD[id]={at:now,order:out.map(key)};return out}
  const idx=new Map(h.order.map((k,i)=>[k,i]));
  const out=list.slice().sort((a,b)=>(idx.has(key(a))?idx.get(key(a)):1e6)-(idx.has(key(b))?idx.get(key(b)):1e6));
  h.order=out.map(key);return out;
}
function fqMarkIdle(html,idle,key){return idle?html.replace('<article class="fl-card ','<article class="fl-card fl-idle '):html}
/* FLEET-QUEUE-END */
/* FLEET-BOXES-BEGIN: every request is one brick for its whole life, keyed by request id and kept as the same DOM
   node: it arrives in the top queue (the only queue: shown there for at least BX_HOLD_MS even when routed at once,
   and for as long as a site has it without naming the PC), flies to the exact GPU / PC shelf that runs it, turns green or red when it really ends, then flies to the Completed tray.
   Motion only follows the feed: a brick moves when its request changes state, nothing is simulated. */
const BX={els:new Map(),recs:new Map(),retired:new Map(),air:0,stagger:0,ghosts:new Set(),guess:new Map()};
const BX_HOLD_MS=1200,BX_END_MS=900,BX_FAIL_MS=1800,BX_SHED_MS=3000,BX_TRAY=14,BX_MAX_AIR=40,BX_FRESH_S=20,BX_EASE='cubic-bezier(.2,.8,.2,1)';
const bxLat=ms=>ms==null?null:ms<10000?(ms/1000).toFixed(1)+'s':dur(ms/1000);
/* Feed -> one entry per request id: running on a card shelf, waiting in the queue, or ended. */
function bxFeed(live,epoch){
  const feed=new Map(),routes=new Map(((live&&live.routes)||[]).map(r=>[String(r.request_id),r]));
  if(!live)return {feed,routes};
  const run=(slot,x)=>{const k=String(x.request_id||x.short_id||'');if(!k||feed.has(k))return;
    feed.set(k,{slot,model:x.model,since:epoch-(flNum(x.elapsed_s)||0),state:x.state==='routed'?'route':'run',chip:x,route:routes.get(k)||null})};
  for(const h of live.hosts||[])for(const x of h.inflight||[])run('h:'+h.name,x);
  for(const p of live.pcs||[])for(const x of p.inflight||[])run('p:'+flPcKey(p),x);
  // a request its site accepted, PC not named: it stays in the top queue ("routing") unless the site's own busy report leaves one PC
  const guess=bxSiteGuess(live);
  for(const s of live.sites||[])for(const x of s.inflight||[]){const k=String(x.request_id||x.short_id||'');run(guess.get(k)||'q',x);const f=feed.get(k);if(f&&f.chip===x){f.site=s.name;f.guessed=guess.has(k)}}
  for(const x of live.unattributed_inflight||[])run('q',x);
  for(const it of FQ.items)if(!feed.has(it.key))feed.set(it.key,{slot:'q',wait:true,item:it,model:it.model,since:it.since,
    state:it.kind==='diagnostic'?(it.status==='running'?'run':'wait'):'wait',route:routes.get(it.key)||null});
  for(const [k,r] of routes)if(!feed.has(k)&&(r.state==='finished'||r.state==='error'))
    feed.set(k,{ended:true,route:r,model:r.model,outcome:r.state==='finished'?'ok':r.outcome==='shed'?'shed':'fail',endTs:r.finished_at||r.ts});
  return {feed,routes};
}
/* Old site builds never tell the hub which PC took a request. The site still reports each PC busy and what it has
   loaded, so a request goes to the one PC of its site that is busy with an unnamed task and holds that model; when
   that is not exactly one PC it stays in the queue until it ends. A guess is kept while that PC stays busy. */
function bxSiteGuess(live){
  const out=new Map(),left=new Map(),all=new Set();
  for(const s of live.sites||[]){
    const R=s.inflight||[],P=(live.pcs||[]).filter(p=>p.site===s.name&&flNum(p.inflight_unmatched)>0),key=x=>String(x.request_id||x.short_id||'');
    for(const p of P)left.set('p:'+flPcKey(p),p.inflight_unmatched);
    for(const x of R){all.add(key(x));const g=BX.guess.get(key(x));if(g&&left.get(g)>0){out.set(key(x),g);left.set(g,left.get(g)-1)}}
    for(const x of R){
      if(!key(x)||out.has(key(x)))continue;
      const m=flCanon(x.model),same=R.filter(y=>!out.has(key(y))&&flCanon(y.model)===m).length;
      const c=P.filter(p=>left.get('p:'+flPcKey(p))>0&&(p.loaded_models==null?P.length===1:p.loaded_models.map(flCanon).includes(m)));
      if(c.length!==1||same>left.get('p:'+flPcKey(c[0])))continue;
      const g='p:'+flPcKey(c[0]);out.set(key(x),g);left.set(g,left.get(g)-1);
    }
  }
  for(const k of [...BX.guess.keys()])if(!all.has(k))BX.guess.delete(k);
  for(const [k,g] of out)BX.guess.set(k,g);
  return out;
}
/* Client of a routed request: only when exactly one routing decision matches its model, host and queue time. */
function bxClient(r,live){
  if(!r||!r.model)return null;
  const t=r.queued_at||r.ts,d=((live&&live.decisions)||[]).filter(x=>x.client&&x.model===r.model&&(!r.device_name||!x.host||x.host===r.device_name)&&Math.abs((x.ts||0)-t)<=3);
  return d.length===1?d[0].client:null;
}
function bxPlan(live,epoch,motion,now){
  const {feed}=bxFeed(live,epoch),places=new Map(),html=new Map(),busy=new Set(),taken=new Map(),primed=motion;
  let wake=Infinity;const wakeAt=t=>{if(t>now&&t<wake)wake=t};
  // a waiting brick known only by its queue time takes the request id once the route names it (same node, no pop)
  for(const [k,f] of feed){
    if(BX.recs.has(k)||!f.route||!f.route.queued_at)continue;
    for(const [ok,rec] of BX.recs)if(!feed.has(ok)&&rec.queuedAt!=null&&Math.abs(rec.queuedAt-f.route.queued_at)<0.3&&(!rec.model||!f.model||rec.model===f.model)){
      BX.recs.delete(ok);rec.k=k;BX.recs.set(k,rec);const el=BX.els.get(ok);if(el){BX.els.delete(ok);el.dataset.k=k;el._h=null;BX.els.set(k,el)}break}
  }
  for(const [k,f] of feed){
    let rec=BX.recs.get(k);
    if(!rec){
      if(BX.retired.has(k))continue;
      rec={k,born:now,slot:null,endAt:null,holdUntil:0,trayAt:null,queuedAt:f.item?f.item.queued_at:(f.route&&f.route.queued_at)||null};
      const age=f.ended?(live.ts-(f.endTs||live.ts)):f.chip?flNum(f.chip.elapsed_s)||0:0;
      if(f.ended&&(!primed||age>8)){rec.trayAt=now-age*1000;rec.endAt=rec.trayAt;rec.phase='tray'}
      else if(primed&&!f.wait&&age<=BX_FRESH_S)rec.holdUntil=now+BX_HOLD_MS;   // seen first: show it in the queue before it moves
      BX.recs.set(k,rec);
    }
    rec.model=f.model||rec.model;rec.route=f.route||rec.route;rec.item=f.item||null;rec.chip=f.chip||null;rec.site=f.site||(f.ended?rec.site:null);rec.guessed=!!f.guessed;
    let place,state=f.state,since=f.since;
    if(f.ended){
      rec.outcome=f.outcome;if(rec.endAt==null)rec.endAt=now;
      const t0=Math.max(rec.endAt,rec.holdUntil||0),stay=f.outcome==='ok'?BX_END_MS:f.outcome==='shed'?BX_SHED_MS:BX_FAIL_MS;
      if(rec.phase==='tray'||now>=t0+stay){place='tray';if(rec.phase!=='tray'){rec.phase='tray';rec.trayAt=now}}
      else if(now<(rec.holdUntil||0)){place='q';state='route';wakeAt(rec.holdUntil)}
      else{place=f.outcome==='shed'?'q':(rec.slot||bxRouteSlot(f.route,live)||'q');state=f.outcome;wakeAt(t0+stay)}
      since=null;if(place==='tray')state=f.outcome;
    }else if(now<(rec.holdUntil||0)){place='q';state='route';wakeAt(rec.holdUntil);const r=f.route;if(r&&r.queued_at&&live.ts)since=epoch-(live.ts-r.queued_at)}
    else{place=f.slot;if(place!=='q')rec.slot=place;else if(f.site)state='route';
      if(f.site&&place!=='q')taken.set(place,(taken.get(place)||0)+1)}
    rec.state=state;rec.place=place;
    if(place!=='q'&&place!=='tray')busy.add(place);
    const lat=rec.route&&rec.route.latency_ms,tray=place==='tray';
    const brick=rec.item&&place==='q'?fqBoxHTML({...rec.item,state}):taskBrick({k,model:rec.model,since:tray?null:since,time:tray||f.ended?bxLat(lat):null,
      state:tray&&rec.outcome==='gone'?'gone':state,cls:place==='q'?'fb-q':'fb-c',aria:(rec.model||'request')+' · '+bxStateText(rec)});
    html.set(k,brick);
    if(!places.has(place))places.set(place,[]);places.get(place).push(k);
  }
  // requests that left the feed without an end: grey brick to the tray while live, dropped on a snap
  for(const [k,rec] of BX.recs){
    if(feed.has(k))continue;
    if(!primed){BX.recs.delete(k);continue}
    if(rec.phase!=='tray'){rec.phase='tray';rec.trayAt=now;rec.outcome='gone';rec.state='gone'}
    html.set(k,taskBrick({k,model:rec.model,state:rec.outcome==='gone'?'gone':rec.outcome||'ok',cls:'fb-c',time:bxLat(rec.route&&rec.route.latency_ms),aria:(rec.model||'request')+' · '+bxStateText(rec)}));
    if(!places.has('tray'))places.set('tray',[]);places.get('tray').push(k);
  }
  for(const k of [...BX.retired.keys()])if(!feed.has(k))BX.retired.delete(k);
  // queue: waiting items in queue order, then arrivals, then refusals; tray: newest first, capped
  const q=places.get('q')||[],order=new Map(FQ.items.map((it,i)=>[it.key,i]));
  places.set('q',q.sort((a,b)=>(order.get(a)??1e6)-(order.get(b)??1e6)||(BX.recs.get(a).born-BX.recs.get(b).born)));
  const tray=(places.get('tray')||[]).sort((a,b)=>BX.recs.get(b).trayAt-BX.recs.get(a).trayAt);
  for(const k of tray.slice(BX_TRAY)){BX.recs.delete(k);BX.retired.set(k,now);html.delete(k)}
  places.set('tray',tray.slice(0,BX_TRAY));
  if(wake<Infinity)flWakeAt(wake+20);
  return {places,html,busy,taken};
}
/* The card a finished request ran on, from its route (a request can start and end between two polls). */
function bxRouteSlot(r,live){
  if(!r)return null;
  if(r.pc){const p=((live&&live.pcs)||[]).find(x=>x.name===r.pc||x.id===r.pc);if(p)return 'p:'+flPcKey(p)}
  if(r.device_name&&((live&&live.hosts)||[]).some(h=>h.name===r.device_name))return 'h:'+r.device_name;
  return null;
}
function bxStateText(rec){
  const r=rec.route;
  if(rec.state==='shed')return 'refused'+(r&&r.why?': '+r.why:'');
  if(rec.state==='fail')return 'failed'+(r&&r.why?': '+r.why:'');
  if(rec.state==='ok'||rec.outcome==='ok')return 'finished';
  if(rec.state==='gone')return 'left the feed without an end';
  if(rec.state==='route')return 'routing…';
  if(rec.state==='wait')return 'waiting';
  return 'running';
}
function bxFields(rec){
  const r=rec.route,c=rec.chip,live=FL.live,now=Date.now()/1000;
  const dev=(r&&r.device_name)||null,gpu=r&&r.gpu_index!=null?r.gpu_index:c&&c.gpu_index!=null?c.gpu_index:null,client=bxClient(r,live),tps=c&&flNum(c.tokens_per_s);
  return [['State',bxStateText(rec)],...(client?[['Client',client]]:[]),...(dev?[['Device',dev+(gpu!=null?' · GPU '+gpu:'')]]:[]),
    ...(rec.site?[['Site',rec.site+(rec.place==='q'&&!rec.outcome?' · PC not named yet':'')]]:[]),...(rec.guessed?[['PC match','the only PC its site reports busy with this model']]:[]),
    ...(r&&r.wait_ms!=null?[['Wait',fmtMs(r.wait_ms)]]:[]),...(c&&c.elapsed_s!=null&&rec.state!=='ok'?[['Running',dur(flNum(c.elapsed_s)||0)]]:[]),
    ...(r&&r.latency_ms!=null?[['Latency',fmtMs(r.latency_ms)]]:[]),...(tps!=null?[['Speed',Math.round(tps)+' tok/s']]:[]),
    ...(r&&(r.from_device_name||r.from_device)?[['Fallback','from '+(r.from_device_name||r.from_device)]]:[]),
    ...(c&&c.attribution_basis?[['PC match',c.attribution_basis]]:[]),['Request',String(rec.k).slice(0,12)]];
}
function bxRects(){const m=new Map();for(const [k,el] of BX.els)if(el.isConnected){const g=el._ghost&&el._ghost.isConnected?el._ghost:el,r=g.getBoundingClientRect();if(r.width)m.set(k,{ck:el._ck,rect:r})}return m}
function bxBox(ck){return ck==='q'?$('#fl-qlane'):ck==='tray'?$('#fl-tray'):document.querySelector('#fleet-live .fb-tasks[data-slot="'+CSS.escape(ck)+'"]')}
const BX_TPL=document.createElement('template');
function bxNode(html){BX_TPL.innerHTML=html;return BX_TPL.content.firstElementChild}
/* Patch a brick in place: class, attributes and children only when they changed; the node itself is never replaced. */
function bxPatch(el,html){
  if(el._h===html)return false;
  const n=bxNode(html),hide=el.classList.contains('fb-hide');
  for(const a of [...el.attributes])if(!n.hasAttribute(a.name))el.removeAttribute(a.name);
  for(const a of n.attributes)if(el.getAttribute(a.name)!==a.value)el.setAttribute(a.name,a.value);
  if(hide)el.classList.add('fb-hide');
  if(el.innerHTML!==n.innerHTML)el.innerHTML=n.innerHTML;
  el._h=html;return true;
}
function bxApply(plan,motion,before){
  const keep=new Set();
  for(let [ck,keys] of plan.places){
    let box=bxBox(ck);
    if(!box){box=bxBox('q');ck='q'}                       // no card for that slot: the brick waits in the queue lane
    if(ck==='q'&&FQ.drag)continue;
    keys.forEach((k,i)=>{
      const html=plan.html.get(k);if(!html)return;keep.add(k);
      let el=BX.els.get(k);
      if(!el){el=[...box.children].find(c=>c.dataset.k===k)||bxNode(html);BX.els.set(k,el)}
      const prevState=el._state;bxPatch(el,html);el._state=(BX.recs.get(k)||{}).state;
      if(motion&&el._state==='shed'&&prevState&&prevState!=='shed')el._shake=true;
      el._ck=ck;
      const at=box.children[i];if(at!==el)box.insertBefore(el,at||null);
    });
  }
  // strays: duplicates a re-rendered card brought in its HTML, and bricks whose request is gone
  for(const box of document.querySelectorAll('#fleet-live .fb-tasks,#fl-qlane,#fl-tray'))
    for(const c of [...box.children])if(BX.els.get(c.dataset.k)!==c)c.remove();
  for(const [k,el] of BX.els)if(!keep.has(k)){
    BX.els.delete(k);
    if(motion&&el.isConnected&&before.has(k))bxLeave(el,before.get(k).rect);else el.remove();
  }
}
function bxCancel(el){if(el._anim){el._anim.cancel();el._anim=null}if(el._fly){el._fly.cancel();el._fly=null}}
function bxCancelAll(){for(const el of BX.els.values())bxCancel(el);for(const g of [...BX.ghosts])g.remove();BX.ghosts.clear();BX.air=0}
function bxRun(el,kf,opt){bxCancel(el);const a=el.animate(kf,{easing:BX_EASE,...opt});el._anim=a;a.onfinish=a.oncancel=()=>{if(el._anim===a)el._anim=null};return a}
function bxAnimate(before,after){
  BX.stagger=0;
  for(const [k,el] of BX.els){
    if(!el.isConnected)continue;
    const b=before.get(k),a=after.get(k);if(!a)continue;const r=a.rect;
    if(!b){if(el._ck==='q'){bxRun(el,[{transform:'translate(-90px,-28px) rotate(-8deg)',opacity:0},{transform:'none',opacity:1}],{duration:560,delay:BX.stagger,fill:'backwards'});BX.stagger=Math.min(BX.stagger+60,900)}continue}
    if(b.ck!==el._ck){bxFlight(el,b.rect,r,el._ck);continue}
    const dx=b.rect.left-r.left,dy=b.rect.top-r.top;
    if((Math.abs(dx)>1||Math.abs(dy)>1)&&!el._fly)bxRun(el,[{transform:'translate('+dx+'px,'+dy+'px)'},{transform:'none'}],{duration:460});
    if(el._shake){el._shake=false;bxRun(el,[{transform:'none'},{transform:'translateX(-6px)'},{transform:'translateX(6px)'},{transform:'translateX(-4px)'},{transform:'translateX(3px)'},{transform:'none'}],{duration:420,easing:'ease-in-out'})}
  }
}
/* Flight: a clone of the brick (its faces are part of the same element) sits at the target, transformed back to the
   source, and travels on a slight arc with a 3D tilt that settles flat. The real brick holds its landing spot hidden. */
function bxFlight(el,from,to,ck){
  bxCancel(el);
  if(BX.air>=BX_MAX_AIR||!from.width||!to.width||!from.height)return;
  const g=el.cloneNode(true);g.classList.remove('fb-hide');g.classList.add('fb-ghost',ck==='tray'?'fb-to-tray':'fb-to-card');g.removeAttribute('tabindex');g.setAttribute('aria-hidden','true');g.dataset.to=ck;
  Object.assign(g.style,{left:to.left+'px',top:to.top+'px',width:to.width+'px',height:to.height+'px'});
  document.body.append(g);BX.ghosts.add(g);el.classList.add('fb-hide');el._ghost=g;BX.air++;
  const dx=from.left-to.left,dy=from.top-to.top,sx=from.width/to.width,sy=from.height/to.height,dist=Math.hypot(dx,dy);
  const arc=Math.min(120,24+dist*.16),T=(x,y,rx,ry,a,b)=>'translate('+x.toFixed(1)+'px,'+y.toFixed(1)+'px) perspective(600px) rotateX('+rx+'deg) rotateY('+ry+'deg) scale('+a.toFixed(3)+','+b.toFixed(3)+')';
  const kf=[{transform:T(dx,dy,0,0,sx,sy)},{offset:.5,transform:T(dx/2,dy/2-arc,12,-14,(sx+1)/2*1.05,(sy+1)/2*1.05)},{transform:T(0,0,0,0,1,1)}];
  const a=g.animate(kf,{duration:Math.round(Math.min(650,Math.max(450,320+dist*.3))),delay:BX.stagger,easing:BX_EASE,fill:'both'});
  BX.stagger=Math.min(BX.stagger+70,1200);
  const done=()=>{if(!BX.ghosts.has(g))return;BX.ghosts.delete(g);g.remove();if(el._ghost===g)el._ghost=null;el.classList.remove('fb-hide');BX.air=Math.max(0,BX.air-1);if(el._fly===a)el._fly=null};
  a.onfinish=done;a.oncancel=done;el._fly=a;
}
/* A brick pushed off the end of the tray slides out to the right and fades (it never just vanishes). */
function bxLeave(el,rect){
  const g=el.cloneNode(true);g.classList.remove('fb-hide');g.classList.add('fb-ghost');g.setAttribute('aria-hidden','true');
  Object.assign(g.style,{left:rect.left+'px',top:rect.top+'px',width:rect.width+'px',height:rect.height+'px'});
  el.remove();document.body.append(g);BX.ghosts.add(g);
  const a=g.animate([{transform:'none',opacity:1},{transform:'translateX(48px)',opacity:0}],{duration:420,easing:BX_EASE,fill:'forwards'});
  a.onfinish=a.oncancel=()=>{BX.ghosts.delete(g);g.remove()};
}
/* FLEET-BOXES-END */
/* ACHIEVEMENTS-BEGIN: twenty-five awards measured from events.db (GET /gpu/achievements); no number is made up here. */
const ACH={data:null,window:'7d',loading:false,err:null};
const ACH_ICON={
  zeus:'<path d="M13 2 4 14h7l-1 8 9-12h-7z" fill="currentColor"/>',
  hammer:'<path d="M3 8l5-5 4 4-2 2 9 9-3 3-9-9-2 2z" fill="none" stroke="currentColor" stroke-width="2" stroke-linejoin="round"/>',
  aegis:'<path d="M12 2 4 5v6c0 5 3.5 9 8 11 4.5-2 8-6 8-11V5z" fill="none" stroke="currentColor" stroke-width="2" stroke-linejoin="round"/><path d="m8.5 12 2.5 2.5 4.5-5" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"/>',
  falcon:'<path d="M2 12c6-1 9-5 12-9 0 4-1 7-3 9l10 1-11 2c-2 3-5 5-8 6 2-3 3-5 3-7z" fill="currentColor"/>',
  atlas:'<circle cx="12" cy="12" r="9" fill="none" stroke="currentColor" stroke-width="2"/><path d="M3 12h18M12 3c3 3 3 15 0 18M12 3c-3 3-3 15 0 18" fill="none" stroke="currentColor" stroke-width="1.6"/>'};
const ACH_I=(d,f)=>'<path d="'+d+'" fill="'+(f?'currentColor':'none')+'" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/>';
Object.assign(ACH_ICON,{
  hermes:ACH_I('M3 12h12M10 6l6 6-6 6M3 7h6M3 17h6'),
  titan:ACH_I('M5 20V8l7-5 7 5v12M9 20v-6h6v6'),
  lazarus:ACH_I('M12 3v10M8 7l4-4 4 4M5 21c0-4 3-6 7-6s7 2 7 6'),
  kraken:ACH_I('M12 4c-4 0-6 3-6 6 0 2 1 3 1 5l-3 4M12 4c4 0 6 3 6 6 0 2-1 3-1 5l3 4M12 4v13'),
  leviathan:ACH_I('M2 14c3-5 6-5 9-1s6 4 11-2M5 18c2 1 4 1 6 0'),
  odysseus:ACH_I('M12 3v18M7 8c0-3 10-3 10 0 0 4-5 5-5 9'),
  chronos:'<circle cx="12" cy="12" r="9" fill="none" stroke="currentColor" stroke-width="2"/>'+ACH_I('M12 7v5l3 2'),
  nyx:ACH_I('M20 14A8 8 0 1 1 10 4a6 6 0 0 0 10 10z'),
  eos:ACH_I('M3 18h18M7 18a5 5 0 0 1 10 0M12 4v4M5 8l2 2M19 8l-2 2'),
  heracles:ACH_I('M4 9h4v6H4zM16 9h4v6h-4zM8 12h8M2 11v2M22 11v2'),
  sisyphus:ACH_I('M3 20 14 9M14 9a4 4 0 1 0 5-5 4 4 0 0 0-5 5z'),
  proteus:ACH_I('M4 6h6v6H4zM14 6h6v6h-6zM9 14h6v6H9z'),
  pantheon:ACH_I('M3 9l9-5 9 5M5 9v9M9 9v9M15 9v9M19 9v9M3 20h18'),
  halcyon:ACH_I('M2 12c3-4 6-4 10 0s7 4 10 0M2 17c3-3 6-3 10 0s7 3 10 0'),
  daedalus:ACH_I('M3 20 9 10l4 5 8-11M15 4h6v6'),
  argus:'<path d="M2 12c3-5 7-7 10-7s7 2 10 7c-3 5-7 7-10 7s-7-2-10-7z" fill="none" stroke="currentColor" stroke-width="2"/><circle cx="12" cy="12" r="3" fill="currentColor"/>',
  hestia:ACH_I('M3 11 12 4l9 7M5 10v10h14V10M10 20v-5h4v5'),
  boreas:ACH_I('M12 3v18M4 7l16 10M20 7 4 17'),
  themis:ACH_I('M12 3v17M6 20h12M4 8h16M4 8l-2 6a3 3 0 0 0 6 0zM20 8l-2 6a3 3 0 0 0 6 0z'),
  mercury:ACH_I('M13 2 4 14h7l-1 8 9-12h-7zM3 6h5M2 10h4')});
/* Holder kinds that show as a model chip, as "model on worker", or as plain text. */
const ACH_MODEL=new Set(['zeus','atlas','kraken','odysseus','heracles','pantheon']),ACH_PAIR=new Set(['falcon','daedalus']);
const ACH_INT=new Set(['titan','lazarus','kraken','leviathan','nyx','eos','heracles','sisyphus','proteus','pantheon','argus','hestia','hermes']);
function achFmt(v,unit,id){if(v==null)return '—';if(ACH_INT.has(id))return fmtN(v);return unit==='tok/s'||unit==='req/h'?(v>=100?Math.round(v):v.toFixed(1)):v.toFixed(1)}
function achRange(a){const f=t=>new Date(t*1000).toLocaleString([],{month:'short',day:'numeric',hour:'2-digit',minute:'2-digit'});return f(a.since)+' → '+f(a.until)}
/* A worker that history knows only by its old address is shown as a retired host, never as a raw URL. */
const achName=n=>/^\w+:\/\/|^\d{1,3}(\.\d{1,3}){3}/.test(String(n||''))?'retired host':String(n==null?'':n);
/* All the explaining lives in the tooltip and aria-label: definition, window, samples, minimum, runners-up. */
function achTip(a){
  const w=a.winner,pct=a.unit.startsWith('%');
  return [a.title+' — '+a.metric+(a.holder_type?' ('+a.holder_type+')':''),a.definition,
    'Window '+achRange(a)+' · samples '+fmtN(a.samples)+' · minimum '+fmtN(a.min_samples)+' · eligible '+a.eligible+' of '+a.candidates,
    w?'Winner: '+achName(w.name)+' '+achFmt(w.value,a.unit,a.id)+' '+a.unit+' (n='+fmtN(w.samples)+')':'No candidate reached the minimum.',
    (a.runners_up||[]).map((r,i)=>(i+2)+'. '+achName(r.name)+' '+achFmt(r.value,a.unit,a.id)+' '+a.unit+' (n='+fmtN(r.samples)+')').join('; ')].filter(Boolean).join('\n');
}
function achCardHTML(a,i){
  const w=a.winner,pct=a.unit.startsWith('%'),tip=achTip(a);
  const nm=w?(ACH_MODEL.has(a.id)?modelBadge(w.name):ACH_PAIR.has(a.id)?modelBadge(w.model)+' <span class="muted">on '+esc(achName(w.worker))+'</span>':esc(achName(w.name))):'';
  return '<article class="ach-card '+esc(a.id)+' k'+((i||0)%6)+(w?'':' ach-empty')+'" data-k="'+esc(a.id)+'" role="group" tabindex="0" title="'+esc(tip)+'" aria-label="'+esc(tip.replace(/\n/g,'. '))+'"><div class="ach-top"><span class="ach-ico"><svg viewBox="0 0 24 24" aria-hidden="true">'+(ACH_ICON[a.id]||'')+'</svg></span><div><h3>'+esc(a.title)+'</h3><small>'+esc(a.metric)+'</small></div></div>'
   +(w?'<div class="ach-win"><span class="ach-name">'+nm+'</span><span class="ach-val">'+achFmt(w.value,a.unit,a.id)+'<small>'+esc(a.unit)+'</small></span></div>'
      +(pct?'<div class="ach-bar" aria-hidden="true"><i style="width:'+Math.max(0,Math.min(100,w.value))+'%"></i></div>':'')
     :'<div class="ach-none">No winner in this window</div>')
   +'</article>';
}
function renderAchievements(){
  const box=$('#ach-grid');if(!box)return;
  if(ACH.err&&!ACH.data){setHTML(box,'<div class="ach-none" data-k="err">Achievements unavailable: '+esc(ACH.err)+'</div>');return}
  if(!ACH.data){setHTML(box,'<div class="ach-none" data-k="wait">Loading measured awards…</div>');return}
  const d=ACH.data;
  if(d.available===false){setHTML(box,'<div class="ach-none" data-k="err">Events database unavailable'+(d.error?': '+esc(d.error):'')+'</div>');return}
  setHTML(box,(d.awards||[]).map((a,i)=>achCardHTML(a,i)).join(''));
  setText($('#ach-foot'),'Measured from '+(d.source||'events')+' · '+fmtN(d.requests_counted)+' client requests in the window · refreshed '+new Date().toLocaleTimeString()+(ACH.err?' · last refresh failed: '+ACH.err:''));
}
async function loadAchievements(){
  if(ACH.loading)return;ACH.loading=true;
  try{const r=await fetch('/gpu/achievements?window='+encodeURIComponent(ACH.window),{cache:'no-store',signal:AbortSignal.timeout(30000)});if(!r.ok)throw Error('HTTP '+r.status);ACH.data=await r.json();ACH.err=null}
  catch(e){ACH.err=String(e.message||e)}
  finally{ACH.loading=false}
  renderAchievements();
}
$('#ach-window').onchange=e=>{ACH.window=e.target.value;ACH.data=null;renderAchievements();loadAchievements()};
setInterval(()=>{if(tab==='achievements'&&!document.hidden)loadAchievements()},60000);
/* ACHIEVEMENTS-END */
/* FLEET-BADGES-BEGIN: leaderboard, badge bricks, next goals, trophy shelves and the unlock reveal. Every number comes from the API. */
const FB={win:'7d',lb:null,cat:null,goals:null,recent:null,err:null,loading:false,shelvesAll:false,seenKey:'fleetBadgeSeen'};
const FB_HT={model:'model',gpu:'GPU',device:'machine',fleet:'fleet'};
const FB_TIERS=['legendary','platinum','gold','silver','bronze'];
/* Inline SVG glyph of a badge (markup comes from the server catalogue: no emoji, no external asset). */
const bdgSvg=b=>'<svg viewBox="0 0 24 24" aria-hidden="true" focusable="false">'+(b&&b.svg||'')+'</svg>';
const fbWhen=t=>new Date(t*1000).toLocaleDateString([],{year:'numeric',month:'short',day:'numeric'});
/* Plain-words tooltip: what it means, how it is earned, who holds it since when, what comes next. */
function fbTip(b,held,next){
  const r=b.rule,how=r?'Earned when '+(r.op==='>='?'at least ':'at most ')+fbNum(r.target)+' '+r.unit+(r.min?' (needs '+fbNum(r.min)+' '+r.min_unit+' first)':'')+'.':'';
  return [b.name+' · '+b.tier+' badge · '+b.points+' points',b.desc,how,
    held&&held.length?'Held by '+held.slice(0,4).map(h=>h.holder+' since '+fbWhen(h.earned_at||h.since)).join(', ')+(held.length>4?' and '+(held.length-4)+' more':'')+'.':'Nobody holds it yet.',
    next?'Next: '+next.name+' ('+next.tier+') — '+next.label+'.':''].filter(Boolean).join('\n')}
function fbSet(el,html){if(el&&el._fb!==html){el._fb=html;el.innerHTML=html}}
function fbAgo(t){const s=Math.max(0,Date.now()/1000-t);return s<90?'just now':s<5400?Math.round(s/60)+' min ago':s<129600?Math.round(s/3600)+' h ago':Math.round(s/86400)+' d ago'}
function fbNum(v){if(v==null)return '—';if(typeof v!=='number')return esc(v);return Math.abs(v)>=1000?Math.round(v).toLocaleString():(Math.round(v*10)/10).toString()}
function fbBrick(b,cls,locked){const t=b?b.tier:'bronze';
  return '<span class="fb-brick t-'+esc(t)+(cls?' '+cls:'')+(locked?' locked':'')+'" aria-hidden="true"><i class="fb-bt"></i><i class="fb-bs"></i><i class="fb-bf">'+(b?bdgSvg(b):'')+'</i></span>'}
function fbMove(r){if(r.new)return '<span class="fb-mv fb-new" title="Not on this board 24 hours ago">NEW</span>';if(!r.move)return '<span class="fb-mv fb-eq" title="Same rank as 24 hours ago">•</span>';
  return r.move>0?'<span class="fb-mv fb-up" title="Up '+r.move+' since 24 hours ago">▲'+r.move+'</span>':'<span class="fb-mv fb-dn" title="Down '+(-r.move)+' since 24 hours ago">▼'+(-r.move)+'</span>'}
const fbName=n=>/^\w+:\/\/|^\d{1,3}(\.\d{1,3}){3}/.test(String(n||''))?'retired host':String(n==null?'':n);
function fbBoard(b){
  const mixed=new Set(b.rows.map(r=>r.htype)).size>1;
  const rows=b.rows.length?'<ol class="fb-rows">'+b.rows.map(r=>{const full=(FB_HT[r.htype]||r.htype)+' · n='+fmtN(r.samples)+' · '+r.badges+' badge'+(r.badges===1?'':'s')+' · '+fmtN(r.points)+' pts';
    const sub=(mixed?(FB_HT[r.htype]||r.htype)+' · ':'')+'n='+fmtN(r.samples)+' · '+r.badges+' badge'+(r.badges===1?'':'s');
    return '<li class="fb-row"><span class="fb-rank">'+r.rank+'</span>'+fbMove(r)+'<span class="fb-nm" title="'+esc(fbName(r.name)+' — '+full)+'"><span>'+esc(fbName(r.name))+'</span><small>'+esc(sub)+'</small></span><span class="fb-val">'+fbNum(r.value)+'<small class="muted"> '+esc(b.unit)+'</small></span></li>'}).join('')+'</ol>'
    :'<div class="fb-empty">No candidate reached the minimum in this window.</div>';
  return '<article class="fb-board" data-k="'+esc(b.id)+'"><header title="'+esc(b.definition||'')+'"><b>'+esc(b.title)+'</b><small>'+b.eligible+' ranked</small></header>'+rows+'</article>'}
function fbBadge(id){return (FB.cat&&FB.cat.badges||[]).find(b=>b.id===id)}
function fbRender(){
  const root=$('#fb-root');if(!root)return;
  if(FB.err&&!FB.lb){fbSet($('#fb-boards'),'<div class="fb-empty">Leaderboard unavailable: '+esc(FB.err)+'</div>');return}
  if(!FB.lb){fbSet($('#fb-boards'),'<div class="fb-empty">Loading rankings…</div>');return}
  fbSet($('#fb-boards'),FB.lb.boards.map(fbBoard).join(''));
  const rec=(FB.recent&&FB.recent.recent)||[];
  fbSet($('#fb-recent'),rec.length?rec.slice(0,12).map((a,i)=>'<li class="fb-item fb-click" data-i="'+i+'" tabindex="0" role="button" aria-label="'+esc('Replay '+a.badge.name)+'">'+fbBrick(a.badge,'sm')+'<div><b title="'+esc(a.badge.name+' — '+a.badge.desc)+'">'+esc(a.badge.name)+' <span class="fb-tier t-'+esc(a.badge.tier)+'">'+esc(a.badge.tier)+'</span></b><span class="fb-sub" title="'+esc(a.holder)+'">'+esc(a.holder)+' ('+esc(FB_HT[a.htype]||a.htype)+') · '+esc(fbNum(a.evidence.value))+' '+esc(a.evidence.unit||'')+' · '+(a.evidence.backfill?'from history':fbAgo(a.earned_at))+'</span></div></li>').join(''):'<li class="fb-empty">No badge earned yet.</li>');
  const g=(FB.goals&&FB.goals.next_goals)||[];
  fbSet($('#fb-goals'),g.length?g.map(x=>'<li class="fb-item">'+fbBrick(x.badge,'sm',true)+'<div><b title="'+esc(x.badge.name+' — '+x.badge.desc)+'">'+esc(x.badge.name)+' · '+esc(x.holder)+'</b><span class="fb-sub" title="'+esc(x.label)+'">'+esc(x.label)+' · '+esc(FB_HT[x.htype]||x.htype)+'</span><div class="fb-bar" role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-valuenow="'+Math.round(x.progress*100)+'"><i style="width:'+Math.round(x.progress*100)+'%"></i></div></div></li>').join(''):'<li class="fb-empty">No open goals measured yet.</li>');
  const c=FB.cat;if(!c)return;
  const sh=c.shelves||[],show=FB.shelvesAll?sh:sh.slice(0,8);
  fbSet($('#fb-shelves'),show.length?show.map(s=>'<article class="fb-shelf" data-k="'+esc(s.htype+':'+s.holder)+'"><header><b title="'+esc(s.holder)+'">'+esc(s.holder)+'</b><small>'+esc(FB_HT[s.htype]||s.htype)+' · '+s.badges.length+' badges · '+fmtN(s.points)+' pts</small></header><div class="fb-bricks">'
    +s.badges.map(fbBadge).filter(Boolean).sort((a,b)=>FB_TIERS.indexOf(a.tier)-FB_TIERS.indexOf(b.tier)).map(b=>{const e=b.earned_by.find(x=>x.holder===s.holder&&x.htype===s.htype),t=fbTip(b,e?[e]:[],e&&e.next);return '<span class="fb-ibadge" tabindex="0" role="img" title="'+esc(t)+'" aria-label="'+esc(t.replace(/\n/g,' '))+'">'+fbBrick(b,'sm')+'</span>'}).join('')+'</div></article>').join(''):'<div class="fb-empty">No trophies yet.</div>');
  const more=$('#fb-shelves-more');more.classList.toggle('hide',sh.length<=8);more.textContent=FB.shelvesAll?'Show top 8':'Show all '+sh.length+' shelves';
  const fc=$('#fb-fcat');if(fc.options.length<2){Object.entries(c.categories).forEach(([k,v])=>fc.add(new Option(v+' ('+(c.count_by_category[k]||0)+')',k)));Object.keys(c.tiers).forEach(t=>$('#fb-ftier').add(new Option(t+' · '+c.tiers[t]+' pts ('+(c.count_by_tier[t]||0)+')',t)))}
  const fcv=fc.value,ft=$('#fb-ftier').value,fs=$('#fb-fstate').value;
  const list=c.badges.filter(b=>(!fcv||b.category===fcv)&&(!ft||b.tier===ft)&&(!fs||(fs==='earned')===(b.earned_by.length>0)));
  const earned=c.badges.filter(b=>b.earned_by.length).length;
  setText($('#fb-cat-title'),'All badges · '+earned+' of '+c.count+' earned');
  fbSet($('#fb-cat'),list.map(b=>{const n=b.earned_by.length,lock=!n;const who=n?b.earned_by.slice(0,3).map(e=>e.holder).join(', ')+(n>3?' +'+(n-3):''):'';
    const nx=n?b.earned_by.map(e=>e.next).filter(Boolean).sort((x,y)=>y.progress-x.progress)[0]:null,bo=!n&&b.best_open?{name:b.name,tier:b.tier,label:b.best_open.holder+': '+b.best_open.label,progress:b.best_open.progress}:null;
    const pr=nx||bo,tip=fbTip(b,b.earned_by,nx)+(bo?'\nClosest: '+bo.label+' ('+Math.round(bo.progress*100)+'%).':'');
    return '<div class="fb-tile t-'+esc(b.tier)+(lock?' fb-locked':'')+'" tabindex="0" role="group" title="'+esc(tip)+'" aria-label="'+esc(tip.replace(/\n/g,' '))+'">'+fbBrick(b,'',lock)+'<div><b>'+esc(b.name)+'</b><span class="fb-tier">'+esc(b.tier)+' · '+b.points+' pts</span><p>'+esc(b.desc)+'</p><span class="fb-sub">'+(n?'Held by '+esc(who):b.hidden?'Hidden':'Not earned yet')+'</span>'
      +(pr?'<span class="fb-prog"><span class="fb-sub">'+(nx?'Next: '+esc(nx.name):'Closest')+' · '+Math.round(pr.progress*100)+'%</span><div class="fb-bar" role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-valuenow="'+Math.round(pr.progress*100)+'"><i style="width:'+Math.round(pr.progress*100)+'%"></i></div></span>':'')+'</div></div>'}).join('')||'<div class="fb-empty">No badge matches.</div>');
  const lr=c.last_run||{};
  setText($('#fb-foot'),c.count+' badges · '+c.awarded+' awarded · engine '+(lr.error?'error: '+lr.error:lr.at?'ran '+fbAgo(lr.at)+' in '+lr.took_s+' s':'has not run yet')+(FB.err?' · last refresh failed: '+FB.err:''));
}
async function fbJSON(u){const r=await fetch(u,{cache:'no-store',signal:AbortSignal.timeout(30000)});if(!r.ok)throw Error('HTTP '+r.status);return r.json()}
async function fbLoad(){
  if(FB.loading)return;FB.loading=true;
  try{const [lb,cat,goals,recent]=await Promise.all([fbJSON('/gpu/leaderboard?window='+encodeURIComponent(FB.win)),fbJSON('/gpu/badges'),fbJSON('/gpu/badges/progress?limit=10'),fbJSON('/gpu/badges/recent?limit=40')]);
    Object.assign(FB,{lb,cat,goals,recent,err:null});fbCheckNew(recent)}
  catch(e){FB.err=String(e.message||e)}finally{FB.loading=false}
  fbRender();
}
/* Unlocks: a corner toast, one at a time, that never covers the page (the Live view keeps running under it).
   The brick flips in with a small confetti burst inside the toast, it leaves by itself after FB_TOAST_MS, and a
   click opens Achievements. Awards the engine found in old history ("backfill") get at most FB_BACKFILL_MAX
   toasts per page load; the rest are only listed under Recently earned. The full-screen reveal is kept for the
   "Replay latest badge" button and for a click on a Recently earned row. */
const FB_Q=[],FB_TOAST_MS=6000,FB_BACKFILL_MAX=3,FB_BATCH_MAX=3;
const FBT={el:null,timer:null,left:0,started:0,backfill:0,shown:0};
/* Which awards of this fetch get a toast: [{a,more}] in display order (best tier first). */
function fbPickNew(list,seen,budget){
  if(!list.length)return {fresh:[],top:null,used:0};
  const top=Math.max(...list.map(a=>a.earned_at)),rank=a=>FB_TIERS.indexOf(a.badge.tier);
  let cand=seen==null?list.filter(a=>a.earned_at===top).sort((a,b)=>rank(a)-rank(b)).slice(0,1):list.filter(a=>a.earned_at>+seen).sort((a,b)=>rank(a)-rank(b));
  const out=[];let used=0,hidden=0,live=0;
  for(const a of cand){
    const bf=!!(a.evidence&&a.evidence.backfill);
    if(bf?used>=budget:live>=FB_BATCH_MAX){hidden++;continue}
    bf?used++:live++;out.push({a,more:0});
  }
  if(out.length&&hidden)out[out.length-1].more=hidden;
  return {fresh:out,top,used};
}
function fbCheckNew(recent){
  const list=(recent&&recent.recent)||[];if(!list.length)return;
  let seen=null;try{seen=localStorage.getItem(FB.seenKey)}catch(_){}
  const r=fbPickNew(list,seen,Math.max(0,FB_BACKFILL_MAX-FBT.backfill));
  try{localStorage.setItem(FB.seenKey,String(r.top))}catch(_){}
  FBT.backfill+=r.used;
  for(const x of r.fresh)FB_Q.push(x);
  fbNext();
}
function fbToastHTML(a,more,reduce){
  const conf=reduce?'':'<span class="fb-burst" aria-hidden="true">'+Array.from({length:18},(_,i)=>{const ang=(i/18)*Math.PI*2+Math.random()*.5,d=46+Math.random()*46;
    return '<i style="--dx:'+(Math.cos(ang)*d).toFixed(0)+'px;--dy:'+(Math.sin(ang)*d-18).toFixed(0)+'px;--r:'+(Math.random()*540-270).toFixed(0)+'deg;--c:'+Math.floor(Math.random()*360)+';--dl:'+(.25+Math.random()*.2).toFixed(2)+'s"></i>'}).join('')+'</span>';
  const ev=a.evidence||{};
  return '<button type="button" class="fb-tmain" data-fb-open aria-label="'+esc('Badge unlocked: '+a.badge.name+', '+a.holder+'. Open Achievements')+'">'
    +'<span class="fb-tbrick"><span class="'+(reduce?'':'fb-flip')+'">'+fbBrick(a.badge,'')+'</span>'+conf+'</span>'
    +'<span class="fb-ttext"><span class="fb-eyebrow">Badge unlocked'+(a.badge.hidden?' · surprise':'')+'</span><b>'+esc(a.badge.name)+'</b>'
    +'<span class="fb-sub"><span class="fb-tier t-'+esc(a.badge.tier)+'">'+esc(a.badge.tier)+'</span> · '+esc(a.holder)+(ev.backfill?' · from history':'')+'</span>'
    +(more?'<span class="fb-sub">+'+more+' more in Recently earned</span>':'')+'</span></button>'
    +'<button type="button" class="fb-tx" data-fb-dismiss aria-label="Dismiss">×</button><i class="fb-tbar" aria-hidden="true"></i>';
}
function fbToast(a,more){
  let box=$('#fb-toasts');
  if(!box){box=document.createElement('div');box.id='fb-toasts';box.className='fb-toasts';box.setAttribute('role','status');box.setAttribute('aria-live','polite');document.body.append(box)}
  const reduce=matchMedia('(prefers-reduced-motion: reduce)').matches;
  const el=document.createElement('div');el.className='fb-toast t-'+a.badge.tier;el.innerHTML=fbToastHTML(a,more,reduce);
  box.append(el);FBT.el=el;FBT.shown++;
  const arm=ms=>{clearTimeout(FBT.timer);FBT.left=ms;FBT.started=Date.now();FBT.timer=setTimeout(()=>fbToastClose(el),ms);el.style.setProperty('--left',ms+'ms');el.classList.remove('paused')};
  const hold=()=>{if(FBT.el!==el||el.classList.contains('paused'))return;clearTimeout(FBT.timer);FBT.left=Math.max(1200,FBT.left-(Date.now()-FBT.started));el.classList.add('paused')};
  el.addEventListener('mouseenter',hold);el.addEventListener('focusin',hold);
  el.addEventListener('mouseleave',()=>{if(FBT.el===el&&!el.contains(document.activeElement))arm(FBT.left)});
  el.addEventListener('focusout',()=>{if(FBT.el===el&&!el.matches(':hover'))arm(FBT.left)});
  el.addEventListener('click',e=>{
    if(e.target.closest('[data-fb-dismiss]')){fbToastClose(el);return}
    if(e.target.closest('[data-fb-open]')){fbToastClose(el);if(typeof show==='function')show('achievements');const r=$('#fb-recent');if(r&&r.scrollIntoView)r.scrollIntoView({block:'center',behavior:reduce?'auto':'smooth'})}
  });
  el.addEventListener('keydown',e=>{if(e.key==='Escape')fbToastClose(el)});
  arm(FB_TOAST_MS);
}
function fbToastClose(el){
  if(!el||el._closing)return;el._closing=true;clearTimeout(FBT.timer);
  const gone=()=>{el.remove();if(FBT.el===el)FBT.el=null;setTimeout(fbNext,180)};
  if(matchMedia('(prefers-reduced-motion: reduce)').matches||!el.animate){gone();return}
  el.classList.add('out');const a=el.animate([{transform:'none',opacity:1},{transform:'translateX(24px)',opacity:0}],{duration:260,easing:'ease-in',fill:'forwards'});a.onfinish=a.oncancel=gone;
}
/* One toast at a time; nothing while the full reveal is open. */
function fbNext(){
  if(FBT.el||document.querySelector('#fb-reveal:not(.hide)'))return;
  const x=FB_Q.shift();if(x)fbToast(x.a,x.more);
}
function fbReveal(a,more){
  let ov=$('#fb-reveal');
  if(!ov){ov=document.createElement('div');ov.id='fb-reveal';ov.className='fb-reveal hide';ov.setAttribute('role','dialog');ov.setAttribute('aria-modal','true');ov.setAttribute('aria-labelledby','fb-reveal-title');document.body.append(ov);
    ov.addEventListener('click',e=>{if(e.target===ov||e.target.closest('[data-fb-close]'))fbClose()});document.addEventListener('keydown',e=>{if(e.key==='Escape'&&!ov.classList.contains('hide'))fbClose()})}
  const reduce=matchMedia('(prefers-reduced-motion: reduce)').matches;
  const conf=reduce?'':'<div class="fb-confetti">'+Array.from({length:70},()=>'<i style="--x:'+(Math.random()*100).toFixed(1)+'%;--dx:'+(Math.random()*160-80).toFixed(0)+'px;--r:'+(Math.random()*900-450).toFixed(0)+'deg;--c:'+Math.floor(Math.random()*360)+';--t:'+(2.2+Math.random()*2).toFixed(2)+'s;--dl:'+(Math.random()*.6).toFixed(2)+'s"></i>').join('')+'</div>';
  const ev=a.evidence||{};
  ov.innerHTML=conf+'<div class="fb-rcard"><div class="fb-eyebrow">Badge unlocked'+(a.badge.hidden?' · surprise!':'')+'</div><div class="fb-stage"><div class="'+(reduce?'':'fb-flip')+'">'+fbBrick(a.badge,'lg')+'</div></div>'
    +'<h2 id="fb-reveal-title">'+esc(a.badge.name)+'</h2><p><b>'+esc(a.holder)+'</b> ('+esc(FB_HT[a.htype]||a.htype)+') · <span class="fb-tier t-'+esc(a.badge.tier)+'">'+esc(a.badge.tier)+'</span> · '+a.badge.points+' pts</p><p>'+esc(a.badge.desc)+'</p>'
    +'<p>Measured: <b>'+esc(fbNum(ev.value))+'</b> '+esc(ev.unit||'')+(ev.samples!=null?' · n='+esc(fbNum(ev.samples)):'')+(ev.backfill?' · found in history':' · '+fbAgo(a.earned_at))+'</p>'
    +(more?'<p>+'+more+' more in Recently earned</p>':'')+'<button class="btn" type="button" data-fb-close>Nice!</button></div>';
  ov.classList.remove('hide');ov.querySelector('[data-fb-close]').focus();
  clearTimeout(FB.t);FB.t=setTimeout(fbClose,9000);
}
function fbClose(){const ov=$('#fb-reveal');if(ov){ov.classList.add('hide');ov.innerHTML=''}clearTimeout(FB.t);setTimeout(fbNext,250)}
async function fbHolders(){try{const r=await fbJSON('/gpu/badges/holders');FBH.map=r.holders||{}}catch(_){}}
setTimeout(fbHolders,3000);setInterval(()=>{if(!document.hidden)fbHolders()},120000);
$('#fb-window').onchange=e=>{FB.win=e.target.value;FB.lb=null;fbRender();fbLoad()};
['#fb-fcat','#fb-ftier','#fb-fstate'].forEach(s=>$(s).onchange=fbRender);
$('#fb-shelves-more').onclick=()=>{FB.shelvesAll=!FB.shelvesAll;fbRender()};
(()=>{const open=e=>{const li=e.target.closest('.fb-click');if(!li)return;if(e.type==='keydown'&&e.key!=='Enter'&&e.key!==' ')return;e.preventDefault();const a=((FB.recent&&FB.recent.recent)||[])[+li.dataset.i];if(a)fbReveal(a,0)};$('#fb-recent').addEventListener('click',open);$('#fb-recent').addEventListener('keydown',open)})();
$('#fb-replay').onclick=()=>{const r=(FB.recent&&FB.recent.recent)||[];if(r.length){const top=Math.max(...r.map(a=>a.earned_at));const a=r.filter(x=>x.earned_at===top).sort((x,y)=>FB_TIERS.indexOf(x.badge.tier)-FB_TIERS.indexOf(y.badge.tier))[0];fbReveal(a,0)}};
(()=>{const sec=$('#tab-achievements');if(!sec)return;const vis=()=>!sec.classList.contains('hide');
  new MutationObserver(()=>{if(vis())fbLoad()}).observe(sec,{attributes:true,attributeFilter:['class']});
  if(vis())fbLoad();
  setInterval(()=>{if(document.hidden)return;if(vis())fbLoad();else fbJSON('/gpu/badges/recent?limit=40').then(r=>{FB.recent=r;fbCheckNew(r)}).catch(()=>{})},120000);
  setTimeout(()=>{if(!vis())fbJSON('/gpu/badges/recent?limit=40').then(r=>{FB.recent=r;fbCheckNew(r)}).catch(()=>{})},4000);
})();
/* FLEET-BADGES-END */

function refreshThemeCharts(){Object.values(charts).forEach(c=>c.destroy());for(const k in charts)delete charts[k];for(const k in WCOL)delete WCOL[k];if(OV){renderKPIs(OV);renderTraffic(OV);renderGpuPanels()}}
function applyTheme(value){let saved='dark';try{saved=localStorage.getItem('fleetTheme')||'dark'}catch(_){}
  const query=new URLSearchParams(location.search).get('theme');
  const theme=value||(['dark','light'].includes(query)?query:saved);
  const next=theme==='light'?'light':'dark';document.documentElement.dataset.theme=next;document.documentElement.classList.toggle('dark',next==='dark');
  try{localStorage.setItem('fleetTheme',next)}catch(_){}
}
applyTheme();
$('#theme-toggle').onclick=()=>{applyTheme(document.documentElement.dataset.theme==='dark'?'light':'dark');refreshThemeCharts()};
async function routeHash(){
  const raw=location.hash.slice(1),h=raw.split('?')[0],parts=h.split('/');
  if(parts[0]==='device'||parts[0]==='gpu'){
    show('nodes');history.replaceState(null,'','#'+h);$('#tab-nodes').classList.add('hide');const panel=$('#device-detail');panel.classList.remove('hide');panel.textContent='Loading device…';
    try{const r=await fetch('/gpu/devices/'+encodeURIComponent(decodeURIComponent(parts[1])));if(!r.ok)throw Error('Device unavailable');const d=await r.json();d._receivedAt=performance.now();if(location.hash==='#'+h)renderDeviceDetail(d,parts[0]==='gpu'?decodeURIComponent(parts[2]):null,'#'+h)}catch(e){if(location.hash==='#'+h)panel.textContent=String(e)}
  }else{if(h==='events'&&raw.includes('?')){const q=new URLSearchParams(raw.split('?')[1]);for(const [key,id] of [['type','evtype'],['severity','evseverity'],['device','evdevice'],['gpu','evgpu'],['model','evmodel'],['q','evq']])if(q.has(key))$('#'+id).value=q.get(key);eventsPage=Number(q.get('page')||1)}show(['overview','live','nodes','models','tests','events','achievements','settings'].includes(h)?h:'overview')}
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
/* Stale page guard: the feeds carry the server's page version. When it differs from the one this page was loaded
   with, reload once (never twice for the same version, never while a brick is dragged, a field is being typed in or
   a test batch is being started). */
const PAGE_BUILD='__PAGE_BUILD__';
function pageBuildCheck(b){
  if(typeof b!=='string'||!b||b===PAGE_BUILD||/^__/.test(PAGE_BUILD))return false;
  const a=document.activeElement;
  if(FQ.drag||TEST_PENDING.size||(a&&/^(INPUT|TEXTAREA|SELECT)$/.test(a.tagName)))return false;
  try{if(sessionStorage.getItem('fleetPageReloadedFor')===b)return false;sessionStorage.setItem('fleetPageReloadedFor',b)}catch(_){return false}
  location.reload();return true;
}
async function loadHistory(){try{const h=await (await fetch('/gpu/history',{cache:'no-store'})).json();HIST=h.series||{};if(tab==='overview'){renderGpuPanels();renderOverviewGpu()}}catch(e){}}
async function tick(){
  try{
    const [r]=await Promise.all([fetch('/gpu/overview',{cache:'no-store'}),((['overview','live','nodes','tests','models'].includes(tab)||!$('#device-detail').classList.contains('hide'))?refreshDevices():Promise.resolve())]);if(!r.ok)throw new Error('HTTP '+r.status);
    OV=await r.json();settleOnline(OV.hosts,'o:');lastOk=Date.now();if(pageBuildCheck(OV.page_build))return;
    renderHeader();
    if(tab==='overview'){renderKPIs(OV);renderHosts(OV);renderQueue(OV);renderTraffic(OV);renderGpuPanels()}
    if(tab==='models'){await loadRouterStats();renderModels()}
    setClass($('#live'),'live');
  }catch(e){setClass($('#live'),'live err');setText($('#livetxt'),'offline')}
}
function schedule(delay=5000){clearTimeout(timer);timer=setTimeout(async()=>{const start=Date.now();if(!document.hidden){await tick();if(tab==='overview')loadMiniEvents();if(tab==='events')loadEvents()}schedule(Math.max(0,5000-(Date.now()-start)))},delay)}
setInterval(()=>{ // 1 s: only text nodes of [data-ago]/[data-until] and the freshness label change
  if(document.hidden)return;
  refreshDetailInventory();
  liveTick($('#tab-'+tab)); // hidden tabs are refreshed when shown
  if(!$('#device-detail').classList.contains('hide'))liveTick($('#device-detail'));
  if(lastOk){const a=Math.round((Date.now()-lastOk)/1000);setText($('#livetxt'),a<2?'live':(a<60?a+'s ago':dur(a)+' ago'));if(a>20)setClass($('#live'),'live stale')}
},1000);
setInterval(()=>{if(!document.hidden&&tab==='overview')loadHistory()},10000);
document.addEventListener('visibilitychange',()=>{if(!document.hidden){tick();schedule()}});
function show(t){
  if(tab!==t){routing.suppressMotion=true;rtStopMotion()}
  tab=t;document.querySelectorAll('.tab').forEach(b=>{const on=b.dataset.tab===t;if(b.classList.contains('active')!==on)b.classList.toggle('active',on)});
  ['overview','live','nodes','models','tests','events','achievements','settings'].forEach(x=>$('#tab-'+x).classList.toggle('hide',x!==t));
  if(t!=='settings'&&typeof swStopLivePoll==='function')swStopLivePoll();
  if(t==='overview'&&OV){renderKPIs(OV);renderHosts(OV);renderQueue(OV);renderTraffic(OV);loadHistory();loadMiniEvents();loadToks();Object.values(charts).forEach(c=>c.resize())}
  if(t==='live'){routingLayout();refreshDevices().then(routingLayout);loadWorkloads();FL.primed=false;flKick()}
  if(t==='models')loadRouterStats(true).then(renderModels);
  if(t==='nodes')loadNodes();
  if(t==='events')refreshDevices().then(loadEvents);
  if(t==='tests')loadDevices();
  if(t==='achievements'){renderAchievements();loadAchievements()}
  if(t==='settings')loadSettings();
  $('#device-detail').classList.add('hide');
  liveTick($('#tab-'+t));
  history.replaceState(null,'','#'+t);
}
document.querySelectorAll('.tab').forEach(b=>b.onclick=()=>show(b.dataset.tab));
['#msearch'].forEach(s=>$(s).oninput=renderModels);
['#fm','#fw','#fs','#fsite','#fst','#mactive'].forEach(s=>$(s).onchange=renderModels);
$('#msortsel').onchange=e=>{const k=e.target.value;msort={k,asc:['model','worker','server','site'].includes(k)};renderModels()};
$('#csearch').oninput=renderCatalog;$('#chost').onchange=renderCatalog;
$('#catalog').addEventListener('toggle',e=>{if(e.target.open&&!CAT)loadCatalog()});
$('#evhours').onchange=()=>{const custom=$('#evhours').value==='custom';$('#evsince').classList.toggle('hide',!custom);$('#evuntil').classList.toggle('hide',!custom);eventsPage=1;loadEvents()};$('#evq').oninput=()=>{clearTimeout(evT);evT=setTimeout(()=>{eventsPage=1;loadEvents()},300)};
for(const id of ['evtype','evseverity','evmodel','evsince','evuntil'])$('#'+id).onchange=()=>{eventsPage=1;loadEvents()};
$('#ev-clear').onclick=()=>{for(const id of ['evtype','evseverity','evdevice','evgpu','evmodel','evq'])$('#'+id).value='';$('#evhours').value='0';eventsPage=1;loadEvents()};
$('#ev-export').onclick=()=>{const p=eventParams();p.set('export','csv');location.href='/gpu/events/history?'+p};
$('#ev-prev').onclick=()=>{eventsPage=Math.max(1,eventsPage-1);loadEvents()};$('#ev-next').onclick=()=>{eventsPage++;loadEvents()};$('#ev-new').onclick=()=>{eventsPage=1;$('#ev-new').classList.add('hide');loadEvents()};
renderEvCats();applyView();
(async()=>{await Promise.all([tick(),loadHistory(),loadToks()]);if(OV&&tab==='overview')renderHosts(OV);loadMiniEvents();schedule();
  routeHash()})();
</script>
</body></html>"""

from dashboard_design import DS_CSS

DASHBOARD_UI_OVERRIDES = """
#nt .srow{cursor:pointer}#nt .srow:focus-visible{outline:2px solid var(--primary);outline-offset:-2px}.row-chevron{display:inline-grid;place-items:center;flex:none}.workers-summary{margin:16px 0}
#et{display:table!important;width:100%;min-width:1040px;table-layout:auto}#et thead{display:table-header-group!important}#et tbody{display:table-row-group!important;width:auto!important}#et tr{display:table-row!important;width:auto!important}#et td,#et th{display:table-cell!important;width:auto;white-space:nowrap!important;word-break:normal;overflow-wrap:normal;padding:12px}#et td:before{display:none!important}#et .why{min-width:220px;max-width:36ch;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}#tab-events .tbl-wrap{max-width:100%;overflow-x:auto}.rt-viewport{display:flex;align-items:center;justify-content:center;align-self:stretch;min-height:280px}.rt-stage{display:block;margin:auto}.rt-counts{margin:12px 0 20px}

.status-trigger{display:inline-flex!important;align-items:center;justify-content:center;flex:none;width:30px;height:30px;padding:0!important;border:1px solid var(--border);border-radius:7px;background:transparent;cursor:pointer;font-size:15px;font-weight:600;line-height:1}.status-trigger:hover,.status-trigger:focus-visible{background:var(--muted);outline:2px solid var(--primary);outline-offset:2px}#status-popover{position:fixed;inset:auto;margin:0;max-width:min(340px,calc(100vw - 32px));padding:12px 14px;border:1px solid var(--border);border-radius:9px;background:var(--card);color:var(--foreground);box-shadow:0 8px 30px #0003;font:13px/1.55 Inter,system-ui,sans-serif;overflow-wrap:anywhere}#ht .c-st,#nt .c-st,#mt .c-state{width:44px!important;max-width:44px;text-align:center;white-space:nowrap}#t-table td[data-label="Result"]{width:48px}#ht .c-st:before,#nt .c-st:before,#mt .c-state:before,#t-table td[data-label="Result"]:before{display:none!important}

.test-segments{display:flex;width:100%;height:9px;border-radius:5px;overflow:hidden;background:var(--border);margin:12px 0 8px}.test-segments span{height:100%;flex-shrink:0}.segment-ok{background:#1f9e72}.segment-failed{background:#e34d61}.segment-interrupted,.segment-skipped{background:#c79224}.segment-cancelled{background:#7c8796}.segment-running{background:#7294f6}.segment-queued{background:#485360}.segment-unknown{background:#9764b4}.test-segment-legend{display:flex;flex-wrap:wrap;gap:5px 13px;font-size:12px;color:var(--muted-foreground)}.test-segment-legend>span{display:inline-flex;align-items:center;gap:5px}.test-segment-legend i{width:7px;height:7px;border-radius:2px}#t-lanes .t-lane{min-width:0;overflow-wrap:anywhere;padding:14px 0;border-bottom:1px solid var(--border)}#t-lanes .t-lane p{display:flex;flex-wrap:wrap;gap:6px}#t-modal{max-width:min(620px,calc(100vw - 32px));box-sizing:border-box}#t-modal-progress{width:100%}

:root:not(.dark){--primary:#496900;--muted-foreground:#556b62}
#mt .c-worker,#mt .c-server,#mt .c-site{white-space:normal;overflow-wrap:anywhere}
#nt .c-st,#ht .c-st{width:44px!important;max-width:44px;text-align:center}
#nt .c-st .sub,#ht .c-st .sub{display:block!important;white-space:normal}
.m-prov{display:block;font-size:11px;color:var(--muted-foreground);white-space:normal}#t-kpis{grid-template-columns:repeat(auto-fit,minmax(180px,1fr))}@media(max-width:600px){#t-table td[data-label="Result"]{width:100%!important;display:block!important}#t-table td[data-label] .t-where{grid-column:1/-1}}.t-where span{white-space:normal;overflow-wrap:anywhere}.t-where{display:flex;flex-wrap:wrap;gap:2px 10px;margin-top:4px;font-size:11.5px;color:var(--muted-foreground)}.t-where b{color:var(--foreground);font-weight:600}.t-where .warn,.t-where b.warn{color:var(--warning)}.t-where .t-err{flex-basis:100%;color:var(--destructive);overflow-wrap:anywhere}.t-where .t-note{flex-basis:100%;color:var(--muted-foreground);overflow-wrap:anywhere}
#nt .c-st{width:auto!important;max-width:220px!important;text-align:left}#nt .nstat{display:flex;flex-wrap:wrap;align-items:center;gap:4px 8px;min-width:0}#nt .nact{font-size:12px;color:var(--muted-foreground);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;max-width:180px}#nt .nact.warn{color:var(--warning)}#nt .nact.info{color:var(--blue)}#nt .nstat .cd{font-size:11px;white-space:nowrap}#nt th:nth-child(2){width:15%}
.rt-viewport{flex:1;min-width:0}.rt-queue{max-width:220px}.rt-queue-list{max-height:240px;overflow:auto}.rt-queue-slot{flex:none}
#mt{table-layout:auto!important}#mt td,#mt th{width:auto!important;white-space:nowrap!important;overflow-wrap:normal!important;word-break:normal!important}#mt .c-worker{min-width:170px!important}#mt .c-model{min-width:232px!important;white-space:nowrap!important;overflow-wrap:normal!important;word-break:normal!important}#mt .c-model .model-badge{white-space:nowrap!important;overflow-wrap:normal!important;word-break:normal!important;max-width:none!important}#tab-models .tbl-wrap{max-width:100%;overflow-x:auto}
@media(max-width:800px){#mt{display:table!important;width:100%;min-width:1100px}#mt thead{display:table-header-group!important}#mt tbody{display:table-row-group!important}#mt tr{display:table-row!important}#mt td,#mt th{display:table-cell!important;padding:10px 12px!important;vertical-align:middle}#mt td.hide-sm,#mt th.hide-sm{display:none!important}#mt td .ml{display:none}#mt .c-worker{min-width:170px}#mt .c-model{min-width:232px!important}}
@media(max-width:560px){#mt{display:block!important;width:100%;min-width:0;table-layout:auto!important}#mt thead{display:none!important}#mt tbody{display:block!important;width:100%!important}#mt tr{display:grid!important;grid-template-columns:repeat(2,minmax(0,1fr));grid-template-areas:"model model" "worker worker" "state state" "sr n" "rpm err" "ttft tok" "lat lat" "ok fail";gap:.3rem .8rem}#mt td{display:block!important;width:auto!important;padding:0!important;min-width:0!important;max-width:100%;white-space:normal!important;overflow-wrap:anywhere!important;word-break:normal!important}#mt .c-model{grid-area:model;min-width:0!important;white-space:normal!important;overflow-wrap:anywhere!important}#mt .c-model .model-badge{box-sizing:border-box;max-width:100%!important;white-space:normal!important;overflow-wrap:anywhere!important}#mt .c-worker{grid-area:worker;min-width:0!important}#mt .c-state{grid-area:state;width:100%!important;max-width:none;text-align:left!important}#mt .c-sr{grid-area:sr}#mt .c-n{grid-area:n}#mt .c-rpm{grid-area:rpm}#mt .c-err{grid-area:err}#mt .c-ttft{grid-area:ttft}#mt .c-tok{grid-area:tok}#mt .c-lat{grid-area:lat}#mt .c-ok{grid-area:ok}#mt .c-fail{grid-area:fail}#mt .row-actions{grid-column:1/-1;justify-self:end}#mt td .ml{display:inline}}
@media(max-width:640px){.rt-queue{max-width:none;width:100%;box-sizing:border-box}}
#lb-board{display:grid;gap:24px}.lb-section h3{font-size:14px;margin:0 0 14px;display:flex;gap:10px;align-items:baseline;flex-wrap:wrap}.lb-section h3 small,.lb-section h3 span{font-size:12px;font-weight:400;color:var(--muted-foreground)}.lb-requests{display:grid;grid-template-columns:repeat(auto-fill,minmax(min(100%,230px),1fr));gap:10px;max-height:360px;overflow:auto;padding:3px}.lb-workers{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,280px),1fr));gap:14px;max-height:650px;overflow:auto;padding:3px}.lb-worker{border:1px solid var(--border);border-radius:10px;background:var(--card);min-width:0;overflow-wrap:anywhere}.lb-worker header{padding:16px;border-bottom:1px solid var(--border);background:var(--surface-raised)}.lb-worker h4{font-size:14px;margin:0 0 6px}.lb-worker header p{font-size:13px;margin:0 0 8px}.lb-worker header small{font-size:11px;color:var(--muted-foreground);line-height:1.6}.lb-worker-jobs{display:grid;gap:10px;padding:12px}.lb-worker-jobs:empty{padding:0}.lb-empty{font-size:12px;color:var(--muted-foreground);padding:16px;margin:0}.lb-request{min-width:0;border:1px solid var(--border);border-left:3px solid hsl(var(--request-hue) 60% 48%);border-radius:8px;background:var(--background);overflow-wrap:anywhere}.lb-request summary{cursor:pointer;padding:12px;min-height:44px;box-sizing:border-box;list-style:none}.lb-request summary::after{content:'Details ＋';display:block;font-size:11px;color:var(--muted-foreground);margin-top:8px}.lb-request[open] summary::after{content:'Details −'}.lb-request summary strong{display:block;font-size:13px;font-weight:500;line-height:1.5}.lb-request summary span{display:block;font:11px/1.5 var(--font-mono);color:var(--muted-foreground);margin-top:8px}.lb-request summary:focus-visible{outline:2px solid var(--ring);outline-offset:-2px;border-radius:7px}.lb-detail{padding:0 12px 12px}.lb-detail dl{display:grid;grid-template-columns:85px minmax(0,1fr);gap:8px;font-size:12px;margin:0}.lb-detail dt{color:var(--muted-foreground)}.lb-detail dd{margin:0}.lb-request[data-state=error]{border-left-color:var(--destructive)}.lb-request[data-state=finished]{border-left-color:var(--success)}.lb-request[data-state=started]{border-left-color:var(--primary)}#lb-board[data-motion=on] .lb-request[data-state=started] summary::after{content:'Running · details ＋';animation:lb-working 1.6s ease-in-out infinite alternate}#lb-board[data-motion=on] .lb-request[data-state=started][open] summary::after{content:'Running · details −'}@keyframes lb-working{to{opacity:.45}}#lb-board[data-stale=true]{border-top:2px solid var(--warning);padding-top:14px}@media(prefers-reduced-motion:reduce){#lb-board *{animation:none!important;transition:none!important}}@media(max-width:640px){.lb-workers,.lb-requests{grid-template-columns:1fr}.lb-workers{max-height:70dvh}.lb-detail dl{grid-template-columns:75px minmax(0,1fr)}}

/* ---------- Fleet tok/s card ---------- */
.toks-card{margin:16px 0}
.toks-head{display:flex;align-items:flex-start;justify-content:space-between;gap:12px;flex-wrap:wrap}
.toks-head h2{margin:0}
.toks-head p{margin:4px 0 0}
.toks-pills{display:inline-flex;gap:4px;border:1px solid var(--border);border-radius:8px;padding:3px;background:var(--card2);flex:none}
.toks-pill{border:0;background:transparent;color:var(--muted-foreground);font:inherit;font-size:12px;padding:5px 11px;border-radius:6px;cursor:pointer;min-height:30px}
.toks-pill:hover,.toks-pill:focus-visible{color:var(--foreground);background:var(--muted);outline:none}
.toks-pill.active{background:var(--primary);color:var(--on-action)}
.toks-kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px;margin:14px 0}
.toks-kpi{border:1px solid var(--border);border-radius:9px;background:var(--card2);padding:12px 14px;min-width:0}
.toks-kpi-label{font-size:12px;color:var(--muted-foreground)}
.toks-kpi-value{font-size:26px;font-weight:600;line-height:1.2;font-variant-numeric:tabular-nums;margin-top:4px;overflow-wrap:anywhere}
.toks-kpi-sub{font-size:11.5px;color:var(--muted-foreground);margin-top:3px}
.toks-chart-wrap{position:relative;width:100%;min-width:0}
.toks-chart svg{display:block;width:100%;height:auto;overflow:visible;touch-action:pan-y}
.toks-chart text{fill:var(--muted-foreground);font-size:11px;font-family:inherit}
.toks-empty{font-size:12px;padding:28px 0;text-align:center}
.toks-tip{position:absolute;z-index:5;pointer-events:none;background:var(--card);border:1px solid var(--border);border-radius:8px;padding:8px 10px;font-size:12px;line-height:1.55;box-shadow:0 6px 20px rgba(0,0,0,.4);color:var(--foreground);white-space:nowrap;max-width:calc(100vw - 32px)}
.toks-tip.hide{display:none}
.toks-legend{display:flex;flex-wrap:wrap;gap:6px 18px;font-size:12px;color:var(--muted-foreground);margin:6px 0}
.toks-legend span{display:inline-flex;align-items:center;gap:6px}
.toks-swatch{display:inline-block;width:14px;height:3px;border-radius:2px}
.toks-running-line{background:var(--cyan)}
.toks-overall-line{background:var(--purple)}
.toks-devices{display:flex;flex-wrap:wrap;gap:6px;margin-top:10px}
.toks-chip{display:inline-flex;align-items:center;gap:6px;border:1px solid var(--border);border-radius:999px;background:var(--card2);padding:4px 10px;font-size:12px;color:var(--foreground);max-width:100%}
.toks-chip .dot{width:7px;height:7px;border-radius:50%;background:var(--success);flex:none}
.toks-chip .dot.yielded{background:var(--warning)}
.toks-chip .val{color:var(--muted-foreground);font-variant-numeric:tabular-nums}
.toks-chip .val.nc{font-style:italic}
.toks-chip.empty{color:var(--muted-foreground);border-style:dashed}
.toks-note{font-size:11.5px;margin-top:8px;min-height:1em}
@media(max-width:560px){.toks-kpi-value{font-size:22px}.toks-pills{width:100%;justify-content:space-between}.toks-pill{flex:1}}
"""
DASHBOARD_HTML = DASHBOARD_HTML.replace("</style>", DS_CSS + DASHBOARD_UI_OVERRIDES + "</style>", 1)

# Page version: a short hash of the page itself. The page carries it, /gpu/overview and /fleet/live repeat it, and an
# open page reloads once when the server starts serving a different one (after a restart with new code).
import hashlib  # noqa: E402

PAGE_BUILD = hashlib.sha256(DASHBOARD_HTML.encode("utf-8")).hexdigest()[:12]
DASHBOARD_HTML = DASHBOARD_HTML.replace("__PAGE_BUILD__", PAGE_BUILD)
try:  # write guard: the page token every dashboard POST to /gpu/models/* and /gpu/settings/* sends (fleet_modelctl.write_allowed)
    from fleet_modelctl import CSRF_TOKEN as _CSRF
except Exception:  # noqa: BLE001 - a page without the token can still read; writes are refused
    _CSRF = ""
DASHBOARD_HTML = DASHBOARD_HTML.replace("__FLEET_CSRF__", _CSRF)
