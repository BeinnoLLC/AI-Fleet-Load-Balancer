#!/usr/bin/env python3
"""Ask the held-out questions to a base and a tuned model on one Ollama daemon and write a side-by-side report.

  python3 finetune/eval.py --data DIR --ollama http://127.0.0.1:11437 --base qwen3:4b --tuned medianet-fleet-helper:4b --out eval.md

Score per answer = token F1 against the reference answer (0..1), plus the share of reference "facts" (numbers, hostnames, paths, quoted
terms) that the answer contains. Simple and reproducible, not a judge model. Reads only eval.jsonl; no secrets, no event logs.
"""
import argparse
import json
import re
import urllib.request
from pathlib import Path

SYSTEM = "You are the Medianet fleet helper. You answer short, factual questions about the Medianet cafe PCs, the Ollama fleet load balancer, the NAS model store and the dashboard. If you do not know, say so."
FACT = re.compile(r"\b\d[\d.:/-]*\b|[A-Za-z0-9_.-]+/[A-Za-z0-9_./-]+|\b[A-Z][A-Za-z0-9]+[A-Z0-9][A-Za-z0-9]*\b|\b[a-z0-9]+-[a-z0-9-]+\b")


def toks(s):
    return re.findall(r"[a-z0-9]+", (s or "").lower())


def f1(pred, ref):
    p, r = toks(pred), toks(ref)
    if not p or not r:
        return 0.0
    common = sum(min(p.count(t), r.count(t)) for t in set(p))
    if not common:
        return 0.0
    pr, rc = common / len(p), common / len(r)
    return 2 * pr * rc / (pr + rc)


def facts(ref, pred):
    fs = {f.lower() for f in FACT.findall(ref)}
    if not fs:
        return None
    low = (pred or "").lower()
    return sum(1 for f in fs if f in low) / len(fs)


def ask(url, model, q, timeout=300):
    body = json.dumps({"model": model, "stream": False, "think": False, "options": {"temperature": 0.2, "num_predict": 300},
                       "messages": [{"role": "system", "content": SYSTEM}, {"role": "user", "content": q}]}).encode()
    req = urllib.request.Request(url.rstrip("/") + "/api/chat", body, {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return (json.load(r).get("message") or {}).get("content", "").strip()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", required=True)
    ap.add_argument("--ollama", required=True)
    ap.add_argument("--base", required=True)
    ap.add_argument("--tuned", required=True)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    rows = [json.loads(l) for l in (Path(a.data) / "eval.jsonl").read_text().splitlines() if l.strip()]
    res = []
    for r in rows:
        row = {"q": r["q"], "ref": r["a"]}
        for tag, m in (("base", a.base), ("tuned", a.tuned)):
            try:
                ans = ask(a.ollama, m, r["q"])
            except Exception as e:  # noqa: BLE001 - keep going, record the failure
                ans = f"[error: {type(e).__name__}]"
            row[tag] = ans
            row[tag + "_f1"] = f1(ans, r["a"])
            row[tag + "_fact"] = facts(r["a"], ans)
        res.append(row)
    avg = lambda k: sum(x[k] for x in res if x[k] is not None) / max(1, sum(1 for x in res if x[k] is not None))
    lines = [f"# medianet-fleet-helper evaluation ({len(res)} held-out questions)", "",
             "| model | mean token F1 | mean fact recall |", "|---|---|---|",
             f"| base `{a.base}` | {avg('base_f1'):.3f} | {avg('base_fact'):.3f} |", f"| tuned `{a.tuned}` | {avg('tuned_f1'):.3f} | {avg('tuned_fact'):.3f} |",
             f"| tuned wins (F1) | {sum(1 for x in res if x['tuned_f1'] > x['base_f1'])} / {len(res)} | |", ""]
    for i, x in enumerate(res, 1):
        lines += [f"## {i}. {x['q']}", f"**Reference:** {x['ref']}", "", f"**Base** (F1 {x['base_f1']:.2f}): {x['base']}", "", f"**Tuned** (F1 {x['tuned_f1']:.2f}): {x['tuned']}", ""]
    Path(a.out).write_text("\n".join(lines))
    print("\n".join(lines[:7]))


if __name__ == "__main__":
    main()
