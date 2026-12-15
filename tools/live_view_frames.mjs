#!/usr/bin/env node
// Frame series and element shots of the Live tab over CDP (no npm packages; needs Node 22+).
//   node tools/live_view_frames.mjs <url> <outprefix> [width=1440] [mobile=0] [mode=cards]
// Modes:
//   cards    one PNG per card: <prefix>-home.png / <prefix>-pc.png (first working home GPU / cafe PC card),
//            <prefix>-home-idle.png / <prefix>-pc-idle.png (first idle tile of each), <prefix>-page.png.
//            Home and cafe machines share one Working zone (#fl-grid) and one idle grid (#fl-idle); a cafe PC's
//            card key is "<site>/<id>", a home GPU host's key is its name.
//   fly      waits for a box flight from the queue into a card (.fb-ghost.fb-to-card), then FRAMES frames GAP ms apart
//   fly-pc   same, only a flight that lands on a cafe PC card; fly-home: only one that lands on a home GPU card
//   promote  waits for a cafe PC card sliding from the idle tiles up into the Working zone; demote: the way back
//   tray     same, for a finished box flying into the Completed tray (.fb-ghost.fb-to-tray)
//   shed     waits for a refused box in the queue (.fb.fb-shed), then frames
//   page     full Live page (clipped at 4200 px)
// FRAMES (default 8), GAP (default 150 ms) and SCALE (default 0.6, JPEG) tune the series; TIMEOUT_MS (default 60000) bounds the wait.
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
let id = 0; const waiting = new Map(); const errors = []; let screencast = null;
ws.onmessage = m => { const d = JSON.parse(m.data); if (d.id && waiting.has(d.id)) { waiting.get(d.id)(d); waiting.delete(d.id); }
  else if (d.method === 'Page.screencastFrame' && screencast) screencast(d.params);
  else if (d.method === 'Runtime.exceptionThrown') errors.push(d.params.exceptionDetails.exception?.description || d.params.exceptionDetails.text); };
const send = (method, params = {}) => new Promise(r => { const n = ++id; waiting.set(n, r); ws.send(JSON.stringify({ id: n, method, params })); });
const evalJs = async e => (await send('Runtime.evaluate', { expression: e, returnByValue: true })).result?.result?.value;
await send('Page.enable'); await send('Runtime.enable');
if (process.env.REDUCED === '1') await send('Emulation.setEmulatedMedia', { features: [{ name: 'prefers-reduced-motion', value: 'reduce' }] });
const H = +(process.env.HEIGHT || (mobile === '1' ? 900 : 1000));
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
    home: "[...document.querySelectorAll('#fl-grid>.fl-card')].find(e=>!e.dataset.k.includes('/'))",
    'home-idle': "[...document.querySelectorAll('#fl-idle>.fl-card')].find(e=>!e.dataset.k.includes('/'))",
    pc: "[...document.querySelectorAll('#fl-grid>.fl-card')].find(e=>e.dataset.k.includes('/'))",
    'pc-idle': "[...document.querySelectorAll('#fl-idle>.fl-card')].find(e=>e.dataset.k.includes('/'))",
  };
  for (const [k, sel] of Object.entries(pick)) { const r = await rectOf(sel); if (r) await shot(prefix + '-' + k + '.png', r); else console.log('no element for', k); }
  const h = await evalJs('document.documentElement.scrollHeight');
  await shot(prefix + '-page.png', { x: 0, y: 0, width: +width, height: Math.min(h, 4200) });
} else if (mode === 'page') {
  await sleep(+(process.env.SETTLE_MS || 3000));
  const h = await evalJs('document.documentElement.scrollHeight');
  await shot(prefix + '.png', { x: 0, y: 0, width: +width, height: Math.min(h, 4200) });
} else {
  const sel = { fly: '.fb-ghost.fb-to-card', 'fly-pc': '.fb-ghost.fb-to-card[data-to^="p:"]', 'fly-home': '.fb-ghost.fb-to-card[data-to^="h:"]',
    tray: '.fb-ghost.fb-to-tray', shed: '#fl-qlane .fb.bk-shed' }[mode];
  // promote / demote: a cafe PC card with a running move animation in the Working zone / the idle grid
  const moving = { promote: '#fl-grid', demote: '#fl-idle' }[mode];
  const probe = moving ? "[...document.querySelectorAll('" + moving + ">.fl-card')].some(e=>e._anim&&e.dataset.k.includes('/'))" : '!!document.querySelector(' + JSON.stringify(sel) + ')';
  await evalJs("location.hash='#live'"); await sleep(2500);
  // Keep the queue and the first cards (or the tray) in the viewport; ghosts are position:fixed, so frames are viewport shots.
  await evalJs(mode === 'tray' ? "(()=>{const t=document.querySelector('#fl-tray');if(t)scrollTo(0,Math.max(0,t.getBoundingClientRect().top+scrollY-" + Math.round(H * 0.6) + "))})()"
    : "(()=>{const q=document.querySelector('#fl-queue');if(q)scrollTo(0,q.getBoundingClientRect().top+scrollY-84)})()");
  // Screencast streams compositor frames with wall-clock timestamps; it runs from before the event, and the series
  // takes the frame nearest each GAP step from the moment the event appeared (true spacing, whatever a capture costs).
  const got = [];
  screencast = f => { got.push(f); send('Page.screencastFrameAck', { sessionId: f.sessionId }); };
  await send('Page.startScreencast', { format: 'jpeg', quality: 80, maxWidth: Math.round(+width * +(process.env.SCALE || 0.75)), everyNthFrame: 1 });
  const t0 = Date.now(); let found = false;
  while (Date.now() - t0 < TIMEOUT) { if (await evalJs(probe)) { found = true; break; } await sleep(30); }
  if (!found) console.log('no', mode, 'event within', TIMEOUT, 'ms');
  const tEvent = Date.now() / 1000 - 0.04;
  await sleep(FRAMES * GAP + 400);
  await send('Page.stopScreencast');
  const t0s = tEvent;
  for (let i = 0; i < FRAMES; i++) {
    const want = t0s + i * GAP / 1000;
    const f = got.reduce((a, b) => Math.abs(b.metadata.timestamp - want) < Math.abs(a.metadata.timestamp - want) ? b : a);
    const file = prefix + '-' + String(i + 1).padStart(2, '0') + '.jpg';
    writeFileSync(file, Buffer.from(f.data, 'base64'));
    console.log('saved', file, '+' + Math.round((f.metadata.timestamp - t0s) * 1000) + 'ms');
  }
  console.log('screencast frames received:', got.length);
}
console.log('page errors:', errors.length ? errors.join(' | ') : 'none');
ws.close(); chrome.kill();
process.exit(0);
