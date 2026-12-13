"""Shared fleet dashboard tokens and UI primitives, including the review page."""

DS_CSS = """
:root {
  --background:#fff;--foreground:#101113;--card:#fff;--surface-raised:#fff;
  --muted:#f4f4f5;--muted-foreground:#71717a;--text-subtle:#8a8a92;
  --border:#e5e5e8;--border-strong:#d2d2d7;--primary:#b8ff00;
  --accent-bg:#eff8dc;--success:#15803d;--warning:#c6800a;--destructive:#dc2626;
  --info:#2563eb;--ring:#88bd00;--radius:8px;
  --radius-sm:4px;--radius-md:6px;--radius-lg:8px;--radius-xl:12px;
  --space-1:4px;--space-2:8px;--space-3:12px;--space-4:16px;
  --space-5:20px;--space-6:24px;--space-8:32px;
  --text-xs:12px;--text-sm:13px;--text-md:14px;--text-base:16px;
  --text-lg:20px;--text-xl:24px;
  --font-sans:"Plus Jakarta Sans",ui-sans-serif,system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;
  --font-mono:"Geist Mono",ui-monospace,SFMono-Regular,Menlo,monospace;
  --shadow-sm:0 1px 2px rgba(0,0,0,.024);--motion-fast:150ms;
  --motion-normal:240ms;--motion-ease:cubic-bezier(.2,.7,.2,1);
  --z-header:20;--z-popover:200;--z-drawer:240;--z-modal:300;
  --bg:var(--background);--fg:var(--foreground);--mut:var(--muted-foreground);
  --line:var(--border);--accent:var(--primary);--green:var(--success);
  --amber:var(--warning);--red:var(--destructive);--card2:var(--muted);
}
:root.dark {
  --background:#0b1012;--foreground:#e1e6e7;--card:#111617;
  --surface-raised:#181e1e;--muted:#252b2a;--muted-foreground:#9ca6a6;
  --text-subtle:#788484;--border:#293132;--border-strong:#3b4645;
  --primary:#c4f500;--accent-bg:#1b2811;--success:#35d17a;
  --warning:#f0b243;--destructive:#f36a6a;--info:#67a8ff;--ring:#c4f500;
}
body{font-family:var(--font-sans)}
.tab.active{color:var(--primary);box-shadow:inset 0 -2px var(--primary)}
.ds-sidebar{width:184px;flex:none;border-right:1px solid var(--border);padding:var(--space-4)}
.ds-sidebar a{display:block;padding:8px 12px;border-radius:var(--radius-md);color:var(--muted-foreground)}
.ds-sidebar a.active{background:var(--accent-bg);color:var(--primary)}
.ds-btn-primary{background:var(--primary);color:#111600;border:1px solid var(--primary);border-radius:var(--radius-md);padding:7px 12px;font-weight:600}
.ds-btn-secondary,.ds-chip,.ds-icon-button{background:var(--card);color:var(--foreground);border:1px solid var(--border);border-radius:var(--radius-md);padding:7px 11px}
.ds-icon-button{width:32px;height:32px;display:inline-grid;place-items:center;padding:0;cursor:pointer}
.ds-chip{font-size:var(--text-xs);white-space:nowrap}
.ds-card{background:var(--card);border:1px solid var(--border);border-radius:var(--radius-lg);padding:var(--space-4)}
.ds-skeleton{background:var(--muted);border-radius:var(--radius-sm);height:16px;animation:ds-pulse 1.4s ease-in-out infinite alternate}
@keyframes ds-pulse{to{opacity:.42}}
.ds-empty{text-align:center;padding:48px 20px;color:var(--muted-foreground)}
.ds-empty-icon{width:40px;height:40px;display:grid;place-items:center;margin:0 auto 12px;border-radius:var(--radius-lg);background:var(--muted)}
.ds-tooltip{background:var(--surface-raised);border:1px solid var(--border-strong);border-radius:var(--radius-lg);padding:10px 12px;font-size:var(--text-xs);color:var(--foreground);box-shadow:var(--shadow-sm)}
.ds-info{background:color-mix(in srgb,var(--info) 10%,var(--card));border:1px solid color-mix(in srgb,var(--info) 35%,var(--border));border-radius:var(--radius-lg);padding:12px 16px}
.gpu-name{font-size:var(--text-xs);color:var(--muted-foreground);font-weight:400;white-space:normal}
.state-ico{display:inline-grid;place-items:center;width:16px;height:16px;border:0;background:transparent;color:var(--muted-foreground);padding:0;border-radius:50%;font-size:14px}
.state-ico.good{color:var(--success)}.state-ico.warn{color:var(--warning)}.state-ico.bad{color:var(--destructive)}
.c-st{width:42px!important;max-width:42px;text-align:center}.c-st .sub,.c-st .device-states{display:none!important}
.row-actions{right:0!important;z-index:2}.row-popover{z-index:var(--z-popover)}
.rt-queue{padding:12px;border:1px solid var(--border);border-radius:var(--radius-lg);background:var(--surface-raised);min-width:130px}
.rt-visual{display:flex;align-items:center;gap:12px;min-width:0}.rt-stage{min-width:0;flex:1;max-height:520px}
.rt-queue strong{display:block;font-size:var(--text-lg)}.rt-queue-list{display:flex;flex-wrap:wrap;gap:6px;margin-top:8px;min-height:10px}
.rt-queue-slot{width:12px;height:12px;border-radius:50%;background:hsl(var(--h) 70% 62%);border:1px solid var(--card)}
.rt-legend{display:flex;align-items:center;gap:8px;flex-wrap:wrap;min-height:24px}
.rt-counts{grid-template-columns:repeat(5,minmax(0,1fr))}
.rt-tooltip{position:fixed;z-index:var(--z-popover);pointer-events:none;max-width:260px}
#ev-drawer{position:fixed;z-index:var(--z-drawer);top:0;right:0;height:100dvh;width:min(380px,100vw);background:var(--card);border-left:1px solid var(--border);transform:translateX(100%);transition:transform var(--motion-normal) var(--motion-ease);display:flex;flex-direction:column}
#ev-drawer[aria-hidden="false"]{transform:translateX(0)}
.ev-drawer-head{display:flex;align-items:center;gap:8px;padding:16px;border-bottom:1px solid var(--border)}
.ev-drawer-head h2{font-size:16px;margin:0;flex:1}.ev-drawer-body{overflow:auto;flex:1;padding:8px}
.ev-item{padding:12px;border-bottom:1px solid var(--border);font-size:13px;cursor:pointer}.ev-item:hover{background:var(--muted)}
.ev-item small{display:block;color:var(--muted-foreground)}
.ev-filterbar{display:flex;gap:6px;flex-wrap:wrap;padding:8px 16px;border-bottom:1px solid var(--border)}
.ev-filterbar button[aria-pressed="true"]{color:var(--primary);background:var(--accent-bg)}
#ev-backdrop{position:fixed;inset:0;z-index:calc(var(--z-drawer) - 1);background:#0009}
#ev-backdrop[hidden]{display:none}
#ev-unread{display:none;background:var(--destructive);color:#fff;border-radius:999px;font-size:10px;min-width:16px;padding:0 3px}
#ev-unread:not(:empty){display:inline-block}
#tab-events .toolbar{gap:8px;flex-wrap:wrap}
#et,#et tbody{display:table;width:100%}#et thead{display:table-header-group}#et tr{display:table-row}#et td{display:table-cell;padding:12px}
#et .why{max-width:30ch;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
@media(max-width:640px){.rt-visual{display:block}.rt-queue{width:100%}.rt-stage{width:100%;max-height:none}.rt-counts{grid-template-columns:repeat(2,minmax(0,1fr))}#ev-drawer{width:100vw}#et,#et tbody,#et tr,#et td{display:block;width:100%}#et thead{display:none}#et td::before{content:attr(data-label) ' ';color:var(--muted-foreground)}}
@media(prefers-reduced-motion:reduce){#ev-drawer,.ds-skeleton{transition:none;animation:none}}
#live-routing .rt-visual{display:flex;flex-direction:column;align-items:stretch;gap:20px}
#live-routing .rt-queue{width:100%;max-width:none;min-width:0;box-sizing:border-box;padding:18px;background:var(--card);border:1px solid var(--border)}
#live-routing .rt-queue>small{font-size:11px;letter-spacing:.07em;color:var(--muted-foreground)}
#live-routing .rt-queue>strong{margin-top:5px;font-size:18px;font-weight:600}
#live-routing .rt-queue-list{display:grid;grid-template-columns:repeat(auto-fill,minmax(min(100%,230px),1fr));gap:10px;max-height:320px;overflow:auto;padding:3px;margin-top:12px;align-items:start}
#live-routing .rt-queue-slot{display:block;position:relative;width:auto;height:auto;min-height:52px;box-sizing:border-box;padding:12px 14px;border-radius:8px;border:1px solid var(--border);border-left:3px solid hsl(var(--h) 65% 48%);background:var(--surface-raised);color:var(--foreground);font:500 13px/1.5 var(--font-sans);overflow-wrap:anywhere;transition:border-color var(--motion-fast),background var(--motion-fast)}
#live-routing .rt-queue-slot::before{content:attr(data-model)}
#live-routing .rt-queue-slot[data-model=""]::before{content:"Model not collected"}
#live-routing .rt-queue-slot:hover,#live-routing .rt-queue-slot:focus{outline:2px solid var(--ring);outline-offset:-2px;border-color:var(--ring);background:var(--accent-bg)}
#live-routing .rt-queue-slot:hover::after,#live-routing .rt-queue-slot:focus::after{content:attr(title);display:block;margin-top:8px;padding-top:8px;border-top:1px solid var(--border);font-size:12px;font-weight:400;color:var(--muted-foreground)}
#live-routing .rt-viewport{display:block;width:100%;min-width:0;min-height:300px;max-height:650px;overflow:auto;box-sizing:border-box;border:1px solid var(--border);border-radius:10px;background:var(--background);scrollbar-gutter:stable}
#live-routing .rt-stage{display:block;flex:none;width:100%;min-width:1120px;height:auto;max-height:none;margin:20px auto;overflow:visible}
#live-routing .rt-stage .rt-node{fill:var(--card);stroke:var(--border-strong)}
#live-routing .rt-stage .rt-edge{stroke:var(--border-strong);stroke-dasharray:none;opacity:.65}
#live-routing .rt-stage [tabindex]:focus{outline:none}
#live-routing .rt-stage [tabindex]:focus .rt-node{stroke:var(--ring);stroke-width:2}
#live-routing .rt-stage text{font-size:12px;font-weight:500}
#live-routing .rt-stage .rt-label{font-size:10px;font-weight:400}
#live-routing .rt-counts{gap:12px;grid-template-columns:repeat(auto-fit,minmax(145px,1fr));border:0;padding:0;margin:18px 0}
#live-routing .rt-counts>div{padding:14px;border:1px solid var(--border);border-radius:8px;background:var(--card)}
#live-routing .rt-counts strong{font-size:23px;letter-spacing:-.025em}
#live-routing .rt-counts span{line-height:1.5;margin-bottom:8px}
@media(max-width:640px){#live-routing .rt-stage{min-width:340px}#live-routing .rt-viewport{max-height:70dvh;min-height:280px}#live-routing .rt-queue{padding:14px}#live-routing .rt-queue-list{grid-template-columns:1fr;max-height:280px}#live-routing .rt-counts{grid-template-columns:repeat(2,minmax(0,1fr))}#live-routing .rt-counts>div{padding:12px}#live-routing .rt-counts strong{font-size:20px}}
@media(prefers-reduced-motion:reduce){#live-routing .rt-queue-slot{transition:none}#live-routing .rt-stage *{animation:none!important;transition:none!important}}

"""


def style_guide_html():
    """A self-contained, hidden review surface for the component library."""
    return f'''<!doctype html><html class="dark" data-theme="dark"><head><meta name="viewport" content="width=device-width,initial-scale=1"><title>Fleet design system</title><style>{DS_CSS}</style></head>
<body style="margin:0;background:var(--background);color:var(--foreground)"><header style="padding:16px 24px;border-bottom:1px solid var(--border)"><b>Ollama Fleet · Design system</b><button class="ds-icon-button" style="float:right" onclick="document.documentElement.classList.toggle('dark')" aria-label="Toggle theme">◐</button></header>
<div style="display:flex"><aside class="ds-sidebar"><small>WORKSPACE</small><a class="active">▣ Overview</a><a>◇ Nodes</a><a>◷ Tests</a><a>≡ Events</a></aside><main style="padding:32px;max-width:1100px;flex:1"><h1>Components</h1><p>OpenRouter inspired fleet UI tokens, in dark and light.</p>
<section class="ds-card"><h2>Color tokens</h2><div style="display:flex;gap:8px;flex-wrap:wrap">{''.join(f'<div style="background:var(--{x});padding:20px;border:1px solid var(--border)">{x}</div>' for x in ('background','card','muted','border','primary','success','warning','destructive','info'))}</div></section>
<section class="ds-card" style="margin-top:16px"><h2>Actions and filters</h2><button class="ds-btn-primary">+ New</button> <button class="ds-btn-secondary">Secondary</button> <button class="ds-icon-button">↻</button> <span class="ds-chip">Model is Qwen ×</span> <span class="ds-chip">1d Past 24 Hours</span></section>
<section class="ds-card" style="margin-top:16px"><h2>Loading and empty</h2><div class="ds-skeleton" style="width:60%"></div><div class="ds-empty"><div class="ds-empty-icon">◇</div><b>No requests yet</b><p>Recorded events will appear here.</p></div></section>
<section class="ds-card" style="margin-top:16px"><h2>Data table</h2><table style="width:100%;border-collapse:collapse"><tr><th>Model</th><th>Device</th><th>Latency</th><th>Actions</th></tr><tr><td>Qwen 3</td><td>Server</td><td>412 ms</td><td>⋮</td></tr></table></section>
<section class="ds-card" style="margin-top:16px"><h2>Charts and feedback</h2><div style="display:flex;align-items:end;gap:5px;height:90px"><i style="height:40%;width:24px;background:var(--success)"></i><i style="height:60%;width:24px;background:var(--info)"></i><i style="height:82%;width:24px;background:var(--warning)"></i></div><p class="ds-info">Information banner · <a href="#">Learn more</a></p><div class="ds-tooltip">Tooltip · Total 3 requests</div><progress value="65" max="100"></progress></section>
</main></div></body></html>'''
