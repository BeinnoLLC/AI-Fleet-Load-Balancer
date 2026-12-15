#!/usr/bin/env python3
"""Responsive check of the Live tab: no horizontal overflow and no overlapping cards at any of the usual widths.

Uses Playwright from the system Python with the installed Google Chrome (no browser download):
    python3 tools/live_view_layout_check.py http://127.0.0.1:11597/gpu --out /tmp/shots
For each width (1920 1440 1280 1117 1024 768 390 360) and theme (dark, light) it loads the Live tab, waits for the
feed, and fails when
  * the page scrolls sideways (scrollWidth > viewport width), or
  * any visible element of the Live tab ends right of the viewport (flying clones excluded), or
  * two machine cards' rectangles overlap (cards are measured with their running animations finished), or
  * a machine name, state pill, header number or queue title is cut off (its text is wider than its box), or
  * a Completed-tray brick is not the same height as a queue brick (one brick component everywhere), or
  * the page still has a per-site section (there is one queue, one Working zone and one idle grid).
Then it resizes the window across all widths while the page animates and checks again after each step.
Exit code 0 = all checks passed; screenshots go to --out when given.
"""
import argparse
import json
import sys

from playwright.sync_api import sync_playwright

WIDTHS = [1920, 1440, 1280, 1117, 1024, 768, 390, 360]
PROBE = r"""() => {
  document.getAnimations().forEach(a => { try { a.finish() } catch (_) {} });
  const vw = document.documentElement.clientWidth, bad = [];
  for (const el of document.querySelectorAll('#tab-live *')) {
    if (el.closest('.fb-ghost,svg,#fq-pop,details:not([open])')) continue;
    const r = el.getBoundingClientRect();
    if (!r.width || !r.height) continue;
    if (r.right > vw + 1 || r.left < -1) bad.push((el.id ? '#' + el.id : el.className || el.tagName) + ' ' + Math.round(r.left) + '..' + Math.round(r.right));
  }
  const cards = [...document.querySelectorAll('#fleet-live .fl-card')].map(el => ({k: el.dataset.k, r: el.getBoundingClientRect()})).filter(c => c.r.width);
  const overlaps = [];
  for (let i = 0; i < cards.length; i++) for (let j = i + 1; j < cards.length; j++) {
    const a = cards[i].r, b = cards[j].r;
    if (a.left < b.right - 1 && b.left < a.right - 1 && a.top < b.bottom - 1 && b.top < a.bottom - 1) overlaps.push(cards[i].k + ' x ' + cards[j].k);
  }
  const cut = [];
  for (const el of document.querySelectorAll('#fleet-live .fl-card h4,#fleet-live .fl-card header .pill,#fleet-live .fl-kpi strong,#fleet-live .fl-kpi span,#fl-queue h3,#fleet-live .fl-traysec h3')) {
    if (el.getClientRects().length && el.scrollWidth > el.clientWidth + 1) cut.push((el.closest('.fl-card')?.dataset.k || el.id || el.className) + ': ' + el.textContent.trim().slice(0, 30));
  }
  const hOf = sel => [...new Set([...document.querySelectorAll(sel)].map(e => Math.round(e.getBoundingClientRect().height)).filter(Boolean))];
  const qh = hOf('#fl-qlane>.bk.fb'), th = hOf('#fl-tray>.bk.fb');
  const sections = document.querySelectorAll('#fleet-live .fl-pcsec,#fleet-live .fl-pcnote,#fleet-live .fl-sec,#fleet-live .fl-grid.fl-work').length;
  return {vw, scrollWidth: document.documentElement.scrollWidth, overflow: bad.slice(0, 8), overflowCount: bad.length,
          overlaps: overlaps.slice(0, 8), cut: cut.slice(0, 8), queueBrickH: qh, trayBrickH: th, zones: sections,
          work: document.querySelectorAll('#fl-grid>.fl-card').length, idle: document.querySelectorAll('#fl-idle>.fl-card').length,
          cards: cards.length, bricks: document.querySelectorAll('#fleet-live .bk').length};
}"""


def check(page, label, failures):
    res = page.evaluate(PROBE)
    same = not res["queueBrickH"] or not res["trayBrickH"] or set(res["trayBrickH"]) <= set(res["queueBrickH"])
    ok = (res["scrollWidth"] <= res["vw"] + 1 and not res["overflowCount"] and not res["overlaps"] and not res["cut"]
          and same and res["zones"] == 1)
    print(("PASS " if ok else "FAIL ") + label + " " + json.dumps(res))
    if not ok:
        failures.append(label)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("url")
    ap.add_argument("--out", default="")
    ap.add_argument("--chrome", default="/usr/bin/google-chrome")
    a = ap.parse_args()
    failures = []
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=a.chrome, args=["--no-sandbox"])
        for theme in ("dark", "light"):
            for w in WIDTHS:
                mobile = w < 768
                ctx = browser.new_context(viewport={"width": w, "height": 900}, device_scale_factor=2 if mobile else 1, is_mobile=mobile, has_touch=mobile)
                page = ctx.new_page()
                page.goto(a.url + ("&" if "?" in a.url else "?") + "theme=" + theme + "#live")
                page.wait_for_selector("#fleet-live .fl-card", timeout=20000)
                page.wait_for_timeout(3500)
                check(page, f"{theme} {w}px", failures)
                if a.out:
                    page.screenshot(path=f"{a.out}/live-{theme}-{w}.png", full_page=True)
                ctx.close()
        # resize while the page animates (dark): the layout must hold after every step
        ctx = browser.new_context(viewport={"width": 1440, "height": 900})
        page = ctx.new_page()
        page.goto(a.url + ("&" if "?" in a.url else "?") + "theme=dark#live")
        page.wait_for_selector("#fleet-live .fl-card", timeout=20000)
        for w in WIDTHS + list(reversed(WIDTHS)):
            page.set_viewport_size({"width": w, "height": 900})
            page.wait_for_timeout(700)
            check(page, f"resize {w}px", failures)
        ctx.close()
        browser.close()
    print("failures:", failures or "none")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
