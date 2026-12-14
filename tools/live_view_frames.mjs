#!/usr/bin/env node
// Frame series and element shots of the Live tab over CDP (no npm packages; needs Node 22+).
//   node tools/live_view_frames.mjs <url> <outprefix> [width=1440] [mobile=0] [mode=cards]
// Modes:
//   cards    one PNG per card kind: <prefix>-home.png (busiest home card), <prefix>-pc.png (first PC card),
//            <prefix>-pc-idle.png and <prefix>-home-idle.png (first idle card of each kind), <prefix>-page.png
//   fly      waits for a box flight from the queue into a card (.fb-ghost.fb-to-card), then FRAMES frames GAP ms apart
//   tray     same, for a finished box flying into the Completed tray (.fb-ghost.fb-to-tray)
//   shed     waits for a refused box in the queue (.fb.fb-shed), then frames
//   page     full Live page (clipped at 4200 px)
// FRAMES (default 8) and GAP (default 150 ms) tune the series; TIMEOUT_MS (default 60000) bounds the wait.
// Page script errors are printed so a broken render cannot pass silently.
import { spawn } from 'node:child_process';
import { writeFileSync } from 'node:fs';
const [url, prefix, width = '1440', mobile = '0', mode = 'cards'] = process.argv.slice(2);
const FRAMES = +(process.env.FRAMES || 8), GAP = +(process.env.GAP || 150), TIMEOUT = +(process.env.TIMEOUT_MS || 60000);
const port = 9300 + Math.floor(Math.random() * 500);
const chrome = spawn(process.env.CHROME || 'google-chrome', ['--headless=new', '--no-sandbox', '--hide-scrollbars',
  '--remote-debugging-port=' + port, '--user-data-dir=/tmp/fl-frames-' + port, 'about:blank'], { stdio: 'ignore' });
const sleep = ms => new Promise(r => setTimeout(r, ms));
let target;
for (let i = 0; i < 60 && !target; i++) {
  try { target = (await (await fetch('http://127.0.0.1:' + port + '/json')).json()).find(t => t.type === 'page'); } catch {}
  if (!target) await sleep(250);
}
const ws = new WebSocket(target.webSocketDebuggerUrl);
await new Promise(r => (ws.onopen = r));
let id = 0; const waiting = new Map(); const errors = [];
ws.onmessage = m => { const d = JSON.parse(m.data); if (d.id && waiting.has(d.id)) { waiting.get(d.id)(d); waiting.delete(d.id); }
  else if (d.method === 'Runtime.exceptionThrown') errors.push(d.params.exceptionDetails.exception?.description || d.params.exceptionDetails.text); };
const send = (method, params = {}) => new Promise(r => { const n = ++id; waiting.set(n, r); ws.send(JSON.stringify({ id: n, method, params })); });
const evalJs = async e => (await send('Runtime.evaluate', { expression: e, returnByValue: true })).result?.result?.value;
await send('Page.enable'); await send('Runtime.enable');
if (process.env.REDUCED === '1') await send('Emulation.setEmulatedMedia', { features: [{ name: 'prefers-reduced-motion', value: 'reduce' }] });
const H = mobile === '1' ? 900 : 1000;
await send('Emulation.setDeviceMetricsOverride', { width: +width, height: H, deviceScaleFactor: mobile === '1' ? 2 : 1, mobile: mobile === '1' });
await send('Page.navigate', { url });
await sleep(3000);
const shot = async (file, clip) => {
  const r = await send('Page.captureScreenshot', { format: 'png', captureBeyondViewport: true, ...(clip ? { clip: { ...clip, scale: 1 } } : {}) });
  writeFileSync(file, Buffer.from(r.result.data, 'base64')); console.log('saved', file);
};
const rectOf = async sel => evalJs('(()=>{const e=' + sel + ';if(!e)return null;const r=e.getBoundingClientRect();return {x:Math.max(0,r.left+scrollX-8),y:Math.max(0,r.top+scrollY-8),width:r.width+16,height:r.height+16}})()');
if (mode === 'cards') {
  await evalJs("location.hash='#live'");
  await sleep(4000);
  const pick = {
    home: "[...document.querySelectorAll('#fl-grid>.fl-card')].find(e=>!e.classList.contains('fl-idle'))||document.querySelector('#fl-grid>.fl-card')",
    'home-idle': "document.querySelector('#fl-grid>.fl-card.fl-idle')",
    pc: "[...document.querySelectorAll('#fl-pcs>.fl-card')].find(e=>!e.classList.contains('fl-idle'))||document.querySelector('#fl-pcs>.fl-card')",
    'pc-idle': "document.querySelector('#fl-pcs>.fl-card.fl-idle')",
  };
  for (const [k, sel] of Object.entries(pick)) { const r = await rectOf(sel); if (r) await shot(prefix + '-' + k + '.png', r); else console.log('no element for', k); }
  const h = await evalJs('document.documentElement.scrollHeight');
  await shot(prefix + '-page.png', { x: 0, y: 0, width: +width, height: Math.min(h, 4200) });
} else if (mode === 'page') {
  await sleep(+(process.env.SETTLE_MS || 3000));
  const h = await evalJs('document.documentElement.scrollHeight');
  await shot(prefix + '.png', { x: 0, y: 0, width: +width, height: Math.min(h, 4200) });
} else {
  const sel = { fly: '.fb-ghost.fb-to-card', tray: '.fb-ghost.fb-to-tray', shed: '#fl-qlane .fb.fb-shed', arrive: '#fl-qlane .fb.fb-arriving' }[mode];
  await evalJs("location.hash='#live'"); await sleep(2500);
  // Keep the queue and the first cards (or the tray) in the viewport; ghosts are position:fixed, so frames are viewport shots.
  await evalJs(mode === 'tray' ? "(()=>{const t=document.querySelector('#fl-tray');if(t)scrollTo(0,Math.max(0,t.getBoundingClientRect().top+scrollY-" + Math.round(H * 0.6) + "))})()"
    : "(()=>{const q=document.querySelector('#fl-queue');if(q)scrollTo(0,q.getBoundingClientRect().top+scrollY-84)})()");
  const t0 = Date.now(); let found = false;
  while (Date.now() - t0 < TIMEOUT) { if (await evalJs('!!document.querySelector(' + JSON.stringify(sel) + ')')) { found = true; break; } await sleep(30); }
  if (!found) console.log('no', mode, 'event within', TIMEOUT, 'ms');
  for (let i = 0; i < FRAMES; i++) {
    const t = Date.now(); const r = await send('Page.captureScreenshot', { format: 'png' });
    const f = prefix + '-' + String(i + 1).padStart(2, '0') + '.png'; writeFileSync(f, Buffer.from(r.result.data, 'base64')); console.log('saved', f, '+' + (t - t0) + 'ms');
    await sleep(Math.max(0, GAP - (Date.now() - t)));
  }
}
console.log('page errors:', errors.length ? errors.join(' | ') : 'none');
ws.close(); chrome.kill();
process.exit(0);
