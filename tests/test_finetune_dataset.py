"""finetune/build_dataset.py: secret filter, Q&A pairs from markdown, deterministic 30-question holdout."""
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "finetune"))
import build_dataset as B  # noqa: E402

MD = """# NAS and models
- Primary: Unraid NAS at 192.168.1.100 exports /mnt/user/ai-models over NFS4.2 and the PCs mount it read-only as Z:.
- **Policy**: lightweight models, each under 5 GB, shared via the NAS, never downloaded onto C:.
- Admin password is hunter2hunter2 and must never be shared.
- token: ghp_abcdefghijklmnopqrstuvwxyz0123456789
- The api key lives in ~/.secrets/fleet.env on the host.
## Boot
Startup tasks mount the NAS once and then a supervisor retries until the share answers, so a late NAS recovers by itself.
"""


def test_secret_lines_never_reach_a_pair():
    pairs = B.pairs_from("x.md", MD)
    blob = json.dumps(pairs).lower()
    for bad in ("hunter2", "ghp_", "api key", "fleet.env", "password", "token"):
        assert bad not in blob, bad
    assert any("lightweight models" in p["a"] for p in pairs) and any("192.168.1.100" in p["a"] for p in pairs)
    assert not B.safe("password: x") and not B.safe("Authorization: Bearer abc") and not B.safe("a" * 45) and B.safe("RAM is 16 GB")


def test_pairs_are_chat_formatted_and_split_is_deterministic(tmp_path):
    src = tmp_path / "notes"
    src.mkdir()
    big = "\n".join(f"## Topic {i}\n- **Term{i}**: a long enough description of item {i} that becomes a fact worth asking about number {i}.\n- Plain statement {i} that is long enough to turn into a completion question about topic {i} for sure." for i in range(40))
    (src / "a.md").write_text("# Notes\n" + big)
    out1, out2 = tmp_path / "o1", tmp_path / "o2"
    for out in (out1, out2):
        subprocess.run([sys.executable, str(ROOT / "finetune" / "build_dataset.py"), "--src", str(src), "--out", str(out)], check=True, capture_output=True)
    ev1 = (out1 / "eval.jsonl").read_text()
    assert ev1 == (out2 / "eval.jsonl").read_text() and (out1 / "train.jsonl").read_text() == (out2 / "train.jsonl").read_text()
    rep = json.loads((out1 / "report.json").read_text())
    assert rep["eval"] == 30 and rep["train"] >= 80 and rep["pairs"] == rep["train"] + rep["eval"]
    row = json.loads(ev1.splitlines()[0])
    assert [m["role"] for m in row["messages"]] == ["system", "user", "assistant"] and row["messages"][1]["content"] == row["q"]
    held = {json.loads(l)["q"] for l in ev1.splitlines()}
    assert not held & {json.loads(l)["q"] for l in (out1 / "train.jsonl").read_text().splitlines()}


def test_modelfile_and_models_entry_and_eval_scoring():
    mf = (ROOT / "finetune" / "Modelfile").read_text()
    assert mf.startswith("# medianet-fleet-helper:4b") and "FROM ./medianet-fleet-helper-4b-Q4_K_M.gguf" in mf and "<|im_start|>" in mf
    assert "medianet-fleet-helper:4b" in (ROOT / "fleet" / "models.txt").read_text()
    sys.path.insert(0, str(ROOT / "finetune"))
    import eval as E  # noqa: E402
    assert E.f1("the NAS is mounted as Z:", "the NAS is mounted as Z:") == 1.0 and E.f1("", "x") == 0.0
    assert 0.3 < E.f1("NAS mounted as drive Z", "the NAS is mounted as Z:") < 1.0
    assert E.facts("exports /mnt/user/ai-models at 192.168.1.100", "it is at 192.168.1.100") == 0.5 and E.facts("no facts here", "x") is None
