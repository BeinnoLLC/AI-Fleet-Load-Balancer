#!/usr/bin/env python3
"""Responsive check for the Achievements tab (champions, leaderboard, badges, trophy shelves).

Opens the dashboard at several widths in light and dark, fails if the page scrolls horizontally,
if any card/brick sticks out of its container or the viewport, or if two cards overlap.
Optionally saves screenshots. Needs playwright (system python):

    python3 tools/badges_layout_check.py http://127.0.0.1:11595/ --shots DIR
"""
import argparse
import json
import os
import sys

WIDTHS = (1920, 1440, 1024, 768, 390, 360)
CHECK_JS = r"""
() => {
  const vw = document.documentElement.clientWidth, bad = [];
  if (document.documentElement.scrollWidth > vw + 1) bad.push('page scrolls horizontally: ' + document.documentElement.scrollWidth + ' > ' + vw);
  const cards = [...document.querySelectorAll('#tab-achievements .ach-card, #tab-achievements .fb-board, #tab-achievements .fb-panel, #tab-achievements .fb-shelf, #tab-achievements .fb-tile')]
    .filter(e => e.offsetParent);
  for (const e of cards) {
    const r = e.getBoundingClientRect(), p = e.parentElement.getBoundingClientRect();
    if (r.right > vw + 1 || r.left < -1) bad.push('outside viewport: ' + e.className + ' ' + Math.round(r.left) + '..' + Math.round(r.right));
    if (r.right > p.right + 1 || r.left < p.left - 1) bad.push('outside parent: ' + e.className);
    if (e.scrollWidth > e.clientWidth + 2) bad.push('content wider than card: ' + e.className + ' ' + e.scrollWidth + '>' + e.clientWidth);
  }
  const groups = new Map();
  cards.forEach(e => { const k = e.parentElement; if (!groups.has(k)) groups.set(k, []); groups.get(k).push(e.getBoundingClientRect()); });
  for (const rs of groups.values()) for (let i = 0; i < rs.length; i++) for (let j = i + 1; j < rs.length; j++) {
    const a = rs[i], b = rs[j];
    if (a.left < b.right - 1 && b.left < a.right - 1 && a.top < b.bottom - 1 && b.top < a.bottom - 1) bad.push('cards overlap');
  }
  document.querySelectorAll('#tab-achievements .fb-bricks').forEach(s => {
    const p = s.getBoundingClientRect();
    s.querySelectorAll('.fb-brick').forEach(b => { const r = b.getBoundingClientRect(); if (r.right > p.right + 1) bad.push('brick overflows shelf'); });
  });
  return {cards: cards.length, bad: [...new Set(bad)].slice(0, 20)};
}
"""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("url")
    ap.add_argument("--shots")
    ap.add_argument("--widths", default=",".join(map(str, WIDTHS)))
    a = ap.parse_args()
    from playwright.sync_api import sync_playwright
    fails = 0
    with sync_playwright() as p:
        br = p.chromium.launch()
        for theme in ("dark", "light"):
            for w in map(int, a.widths.split(",")):
                pg = br.new_page(viewport={"width": w, "height": 900})
                pg.add_init_script("try{localStorage.setItem('fleetBadgeSeen','9e12')}catch(e){}")
                pg.goto(a.url.rstrip("/") + f"/gpu/dashboard?theme={theme}#achievements", wait_until="domcontentloaded")
                pg.wait_for_selector("#fb-boards .fb-board", timeout=60000)
                pg.wait_for_selector("#fb-cat .fb-tile", timeout=60000)
                pg.wait_for_selector("#ach-grid .ach-card", timeout=90000)
                pg.wait_for_timeout(1200)
                res = pg.evaluate(CHECK_JS)
                ok = not res["bad"]
                fails += 0 if ok else 1
                print(json.dumps({"theme": theme, "width": w, "cards": res["cards"], "ok": ok, "problems": res["bad"]}))
                if a.shots:
                    os.makedirs(a.shots, exist_ok=True)
                    pg.screenshot(path=os.path.join(a.shots, f"achievements-{w}-{theme}.png"), full_page=True)
                pg.close()
        br.close()
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
