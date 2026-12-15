#!/usr/bin/env python3
"""Build the medianet-fleet-helper Q&A set from our own written notes (markdown), locally.

  python3 finetune/build_dataset.py --src ~/workspace/medianet/knowledge [--src README.md ...] --out ~/workspace/medianet/finetune/data

Writes train.jsonl, eval.jsonl (30 held-out questions) and report.json. Each line is {"messages":[system,user,assistant], "q":..., "a":...}.
Safety rules (enforced here, tested in tests/test_finetune_dataset.py):
  * any line that looks like a credential (password / token / key / secret / bearer / private key / long random string) is dropped
    before a pair is built, and any answer that still matches is discarded;
  * no database, event log or prompt/reply history is ever read: only the markdown files named with --src;
  * the generated files hold internal addresses from the notes, so they stay out of git (keep --out outside the repo).
"""
import argparse
import hashlib
import json
import re
import sys
from pathlib import Path

SYSTEM = ("You are the Medianet fleet helper. You answer short, factual questions about the Medianet cafe PCs, the Ollama fleet "
          "load balancer, the NAS model store and the dashboard. If you do not know, say so.")
SECRET = re.compile(r"(pass(word|wd)?\b|passwd|secret|token|api[_ -]?key|\bkey\b|bearer|authorization|private[_ -]?key|BEGIN [A-Z ]*KEY|"
                    r"sk-[A-Za-z0-9]{10,}|ghp_[A-Za-z0-9]{10,}|xox[a-z]-|\b[A-Fa-f0-9]{32,}\b|\b[A-Za-z0-9+/]{40,}={0,2}\b|credential|\.env\b|secrets?/)", re.I)
HEAD = re.compile(r"^(#{1,4})\s+(.*\S)\s*$")
BULLET = re.compile(r"^\s*(?:[-*]|\d+\.)\s+(.*\S)\s*$")
LEAD = re.compile(r"^\*\*([^*]{2,60})\*\*\s*[:\-–—]\s*(.+)$|^`?([A-Za-z0-9_./ -]{2,40})`?\s*[:–—]\s+(.{12,})$")
EVAL_N = 30


def safe(line: str) -> bool:
    return not SECRET.search(line or "")


def clean(text: str) -> str:
    text = re.sub(r"\*\*|`", "", text)
    text = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", text)
    return re.sub(r"\s+", " ", text).strip()


def sections(md: str):
    """[(heading path, [lines])] for a markdown document, secret-looking lines already removed."""
    out, path, buf = [], [], []

    def flush():
        body = [l for l in buf if l.strip() and safe(l)]
        if path and body:
            out.append((" / ".join(path), body))

    for raw in md.splitlines():
        m = HEAD.match(raw)
        if m:
            flush()
            buf.clear()
            level = len(m.group(1))
            path[:] = path[:level - 1] + [clean(m.group(2))]
        elif not raw.lstrip().startswith("```"):
            buf.append(raw)
    flush()
    return out


def pairs_from(name: str, md: str):
    seen, out = set(), []

    def add(q, a):
        q, a = clean(q), clean(a)
        if len(a) < 25 or len(q) < 8 or not safe(a) or not safe(q) or (q.lower() in seen):
            return
        seen.add(q.lower())
        out.append({"q": q, "a": a[:700], "src": name})

    for title, lines in sections(md):
        last = title.split(" / ")[-1]
        body = " ".join(clean(l) for l in lines)
        add(f"What do the Medianet notes say about {last}?", body[:700])
        for l in lines:
            b = BULLET.match(l)
            text = clean(b.group(1)) if b else clean(l)
            m = LEAD.match(b.group(1) if b else l.strip())
            if m:
                term, desc = (m.group(1), m.group(2)) if m.group(1) else (m.group(3), m.group(4))
                add(f"In the {last} notes, what is meant by {clean(term)}?", f"{clean(term)}: {clean(desc)}")
            elif len(text) > 60:
                words = text.split()
                add(f"Complete this fact about {last}: {' '.join(words[:7])} ...", text)
    return out


def split(pairs, n_eval=EVAL_N):
    """Deterministic: order by a hash of the question, the first n_eval go to evaluation."""
    ranked = sorted(pairs, key=lambda p: hashlib.sha256(p["q"].encode()).hexdigest())
    return ranked[n_eval:], ranked[:n_eval]


def to_chat(p):
    return {"messages": [{"role": "system", "content": SYSTEM}, {"role": "user", "content": p["q"]}, {"role": "assistant", "content": p["a"]}],
            "q": p["q"], "a": p["a"], "src": p["src"]}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--src", action="append", required=True, help="markdown file or directory (repeatable)")
    ap.add_argument("--out", required=True)
    ap.add_argument("--eval", type=int, default=EVAL_N)
    a = ap.parse_args(argv)
    files = []
    for s in a.src:
        p = Path(s).expanduser()
        files += sorted(p.glob("*.md")) if p.is_dir() else [p]
    pairs, dropped = [], 0
    for f in files:
        text = f.read_text(errors="replace")
        dropped += sum(1 for l in text.splitlines() if l.strip() and not safe(l))
        pairs += pairs_from(f.name, text)
    train, ev = split(pairs, a.eval)
    out = Path(a.out).expanduser()
    out.mkdir(parents=True, exist_ok=True)
    for name, rows in (("train.jsonl", train), ("eval.jsonl", ev)):
        (out / name).write_text("".join(json.dumps(to_chat(p), ensure_ascii=False) + "\n" for p in rows))
    rep = {"files": [f.name for f in files], "pairs": len(pairs), "train": len(train), "eval": len(ev), "secret_looking_lines_dropped": dropped}
    (out / "report.json").write_text(json.dumps(rep, indent=1))
    print(json.dumps(rep))
    return 0


if __name__ == "__main__":
    sys.exit(main())
