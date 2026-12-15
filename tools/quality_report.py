#!/usr/bin/env python3
"""Fleet quality report from quality.db (written by the front, fleet_quality.py).

Best model per task kind (success rate, then explicit feedback, judge score and latency), per host,
and the most common failure signals and errors.

  .venv/bin/python tools/quality_report.py                 # last 7 days, quality.db next to events.db
  .venv/bin/python tools/quality_report.py --days 30 --min-n 10
  .venv/bin/python tools/quality_report.py --json          # same data as GET /fleet/quality/summary
  .venv/bin/python tools/quality_report.py --url http://192.168.1.11:11434   # ask a running front instead

Reads the DB read-only; never prints prompt or answer text.
"""
import argparse
import json
import os
import sys
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import fleet_quality  # noqa: E402


def _pct(v):
    return "-" if v is None else f"{v * 100:.0f}%"


def _f(v, fmt="{:.0f}"):
    return "-" if v is None else fmt.format(v)


def _table(rows, cols):
    head = [c[0] for c in cols]
    body = [[c[1](r) for c in cols] for r in rows]
    widths = [max(len(str(x)) for x in [h] + [b[i] for b in body]) for i, h in enumerate(head)]
    line = lambda xs: "  ".join(str(x).ljust(w) for x, w in zip(xs, widths))
    out = [line(head), line(["-" * w for w in widths])]
    out += [line(b) for b in body]
    return "\n".join(out)


STAT_COLS = [
    ("n", lambda r: r["n"]),
    ("success", lambda r: _pct(r["success_rate"])),
    ("feedback", lambda r: _f(r["avg_feedback"], "{:+.2f}") + (f" ({r['feedback_n']})" if r.get("feedback_n") else "")),
    ("judge", lambda r: _f(r["avg_judge"], "{:.1f}") + (f" ({r['judged']})" if r.get("judged") else "")),
    ("latency ms", lambda r: _f(r["avg_latency_ms"])),
    ("ttft ms", lambda r: _f(r["avg_ttft_ms"])),
    ("tok/s", lambda r: _f(r["avg_tok_s"], "{:.1f}")),
]


def render(s: dict) -> str:
    out = []
    t = s.get("total") or {}
    if not t or not t.get("n"):
        return f"No tracked requests in the last {s.get('window_days')} days ({s.get('db')})."
    out.append(f"Fleet quality, last {s['window_days']:g} days: {t['n']} requests, success {_pct(t['success_rate'])}, "
               f"avg latency {_f(t['avg_latency_ms'])} ms, avg {_f(t['avg_tok_s'], '{:.1f}')} tok/s")
    out.append("")
    out.append(f"Best model per task kind (at least {s['min_n']} requests):")
    best = s.get("best_by_kind") or {}
    if best:
        out.append(_table([{"kind": k, **v} for k, v in sorted(best.items())],
                          [("kind", lambda r: r["kind"]), ("model", lambda r: r["model"])] + STAT_COLS))
    else:
        out.append("  (no kind has enough requests yet)")
    for kind, lst in sorted((s.get("by_kind") or {}).items()):
        out.append("")
        out.append(f"[{kind}] all models:")
        out.append(_table(lst, [("model", lambda r: r["model"])] + STAT_COLS))
    out.append("")
    out.append("Per host and model:")
    out.append(_table(s.get("by_host") or [], [("host", lambda r: r["host"]), ("model", lambda r: r["model"])] + STAT_COLS))
    out.append("")
    out.append("Failure signals:")
    fails = s.get("failures") or []
    out.append(_table(fails, [("signal", lambda r: r["signal"]), ("n", lambda r: r["n"])]) if fails else "  none")
    errs = s.get("top_errors") or []
    if errs:
        out.append("")
        out.append("Top errors:")
        out.append(_table(errs, [("n", lambda r: r["n"]), ("model", lambda r: r["model"]), ("host", lambda r: r["host"]),
                                 ("error", lambda r: r["error"])]))
    return "\n".join(out)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--db", default=None, help="quality.db path (default: next to events.db, or FLEET_QUALITY_DB)")
    ap.add_argument("--url", default=None, help="read GET <url>/fleet/quality/summary from a running front instead")
    ap.add_argument("--days", type=float, default=7.0)
    ap.add_argument("--min-n", type=int, default=3)
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    if a.url:
        with urllib.request.urlopen(f"{a.url.rstrip('/')}/fleet/quality/summary?days={a.days}&min_n={a.min_n}",
                                    timeout=30) as r:
            s = json.load(r)
    else:
        db = a.db or fleet_quality.default_db_path()
        if not os.path.exists(db):
            print(f"no quality database at {db}", file=sys.stderr)
            return 1
        s = fleet_quality.summarize(db, days=a.days, min_n=a.min_n)
    print(json.dumps(s, indent=2) if a.json else render(s))
    return 0


if __name__ == "__main__":
    sys.exit(main())
