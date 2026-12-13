#!/usr/bin/env node
// Screenshot the Live tab with headless Chrome over CDP (no npm packages; needs Node 22+).
//   node tools/live_view_screenshot.mjs <url> <out.png> [width=1440] [mobile=0] [waitForPulse=1]
// Waits for the page to draw a route pulse (.fl-trace) so the animation shows in the picture.
// PULSE_SELECTOR narrows it, e.g. PULSE_SELECTOR='[stroke="var(--warning)"]' for a reroute.
// REDUCED=1 emulates prefers-reduced-motion (PROBE_MS=n prints how many flights/slides/drops ran).
// WAIT_SELECTOR waits for any CSS selector instead (e.g. '#fl-qlane .fl-box' for a populated queue lane).
// Page script errors are printed so a broken render cannot pass silently.
import { spawn } from 'node:child_process';
import { writeFileSync } from 'node:fs';
const [url, out, width = '1440', mobile = '0', pulse = '1'] = process.argv.slice(2);
const port = 9300 + Math.floor(Math.random() * 500);
const chrome = spawn(process.env.CHROME || 'google-chrome', ['--headless=new', '--no-sandbox', '--disable-gpu', '--hide-scrollbars',
  '--remote-debugging-port=' + port, '--user-data-dir=/tmp/fl-shot-' + port, 'about:blank'], { stdio: 'ignore' });
const sleep = ms => new Promise(r => setTimeout(r, ms));
let target;
for (let i = 0; i < 60 && !target; i++) {
  try { target = (await (await fetch('http://127.0.0.1:' + port + '/json')).json()).find(t => t.type === 'page'); } catch {}
  if (!target) await sleep(250);
}
const ws = new WebSocket(target.webSocketDebuggerUrl);
await new Promise(r => (ws.onopen = r));
let id = 0; const waiting = new Map();
const errors = [];
ws.onmessage = m => { const d = JSON.parse(m.data); if (d.id && waiting.has(d.id)) { waiting.get(d.id)(d); waiting.delete(d.id); }
  else if (d.method === 'Runtime.exceptionThrown') errors.push(d.params.exceptionDetails.exception?.description || d.params.exceptionDetails.text); };
const send = (method, params = {}) => new Promise(r => { const n = ++id; waiting.set(n, r); ws.send(JSON.stringify({ id: n, method, params })); });
const evalJs = async e => (await send('Runtime.evaluate', { expression: e, returnByValue: true })).result?.result?.value;
await send('Page.enable');
if (process.env.REDUCED === '1') await send('Emulation.setEmulatedMedia', { features: [{ name: 'prefers-reduced-motion', value: 'reduce' }] });
await send('Runtime.enable');
await send('Emulation.setDeviceMetricsOverride', { width: +width, height: mobile === '1' ? 900 : 1100, deviceScaleFactor: mobile === '1' ? 2 : 1, mobile: mobile === '1' });
if (process.env.PROBE_MS) await send('Page.addScriptToEvaluateOnNewDocument', { source: "window.__probe={fly:0,slide:0,drop:0,order:[]};const a=Element.prototype.animate;Element.prototype.animate=function(k,o){if(this.classList.contains('fl-ghost'))window.__probe.fly++;else if(this.matches('#fl-grid>*,.fl-pc,.fl-box'))window.__probe.slide++;return a.call(this,k,o)};new MutationObserver(m=>{for(const r of m)for(const n of r.addedNodes)if(n.classList&&n.classList.contains('fl-drop'))window.__probe.drop++}).observe(document,{subtree:true,childList:true,attributes:true,attributeFilter:['class']});setInterval(()=>{const o=[...document.querySelectorAll('#fl-grid>[data-k]')].map(e=>e.dataset.k).join();const p=window.__probe;if(p.order[p.order.length-1]!==o)p.order.push(o)},500)" });
await send('Page.navigate', { url });
await sleep(2500);
for (let i = 0; i < 80; i++) {
  if (process.env.WAIT_SELECTOR) { if (await evalJs('!!document.querySelector(' + JSON.stringify(process.env.WAIT_SELECTOR) + ')')) { await sleep(300); break; } await sleep(200); continue; }
  if (pulse !== '1') break;
  if (await evalJs('document.querySelectorAll(' + JSON.stringify('#fl-pulses .fl-trace' + (process.env.PULSE_SELECTOR || '')) + ').length>0')) { await sleep(450); break; }
  await sleep(250);
}
// No inner scroll containers and no horizontal page scroll (the Live tab scrolls as one long page).
const audit = await evalJs("(()=>{document.querySelectorAll('#tab-live details').forEach(d=>d.open=true);const bad=[];document.querySelectorAll('#tab-live *').forEach(el=>{if(el.closest('svg'))return;const cs=getComputedStyle(el);if(/(auto|scroll)/.test(cs.overflowX+' '+cs.overflowY)&&el.getClientRects().length)bad.push((el.id||el.className||el.tagName)+'')});document.querySelectorAll('#tab-live details').forEach(d=>d.open=false);const d=document.documentElement;return JSON.stringify({scrollContainers:bad.slice(0,12),pageScrollWidth:d.scrollWidth,viewportWidth:innerWidth,horizontalOverflow:d.scrollWidth>innerWidth+1})})()");
console.log('scroll audit:', audit);
if (process.env.PROBE_MS) { await sleep(+process.env.PROBE_MS); console.log('probe:', JSON.stringify(await evalJs('window.__probe'))); }
const metrics = (await send('Page.getLayoutMetrics')).result;
const h = Math.ceil(metrics.cssContentSize?.height || metrics.contentSize.height);
const shot = await send('Page.captureScreenshot', { format: 'png', captureBeyondViewport: true,
  clip: { x: 0, y: 0, width: +width, height: Math.min(h, 4200), scale: 1 } });
writeFileSync(out, Buffer.from(shot.result.data, 'base64'));
console.log('page errors:', errors.length ? errors.join(' | ') : 'none');
console.log('saved', out, 'height', h, 'pulses', await evalJs("document.querySelectorAll('#fl-pulses .fl-trace').length"));
ws.close(); chrome.kill();
process.exit(0);
