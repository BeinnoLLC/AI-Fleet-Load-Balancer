"""fleet/model_hub.py: model references, manifest parsing, sha256-checked streaming, blobs-before-manifest ordering, VRAM fit filter, dry-run, never-delete."""
import hashlib
import json
import os
import subprocess
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "fleet"))
import model_hub as H  # noqa: E402


def make_model(store: Path, ref: str, sizes=(300, 700, 50), corrupt_last=False):
    """A fake Ollama model in `store`: config + layers with real sha256 names; returns (digests, manifest text)."""
    layers, digs = [], []
    for i, n in enumerate(sizes):
        data = (ref + str(i)).encode() * n
        d = "sha256:" + hashlib.sha256(data).hexdigest()
        (store / "blobs").mkdir(parents=True, exist_ok=True)
        (store / "blobs" / H.blob_name(d)).write_bytes(data[:-1] + b"X" if (corrupt_last and i == len(sizes) - 1) else data)
        digs.append((d, len(data)))
        layers.append({"mediaType": "application/vnd.ollama.image.model", "digest": d, "size": len(data)})
    cfg, layers = layers[0], layers[1:]
    text = json.dumps({"schemaVersion": 2, "config": {"digest": cfg["digest"], "size": cfg["size"]}, "layers": layers})
    rel = store / H.manifest_rel(ref)
    rel.parent.mkdir(parents=True, exist_ok=True)
    rel.write_text(text)
    return digs, text


def test_references_map_to_ollama_manifest_paths():
    assert H.parse_ref("qwen3:14b") == ("registry.ollama.ai", "library/qwen3", "14b")
    assert H.parse_ref("llama3.1:latest") == ("registry.ollama.ai", "library/llama3.1", "latest")
    assert H.parse_ref("nomic-embed-text") == ("registry.ollama.ai", "library/nomic-embed-text", "latest")
    assert H.parse_ref("someone/tool:v2") == ("registry.ollama.ai", "someone/tool", "v2")
    assert H.parse_ref("hf.co/unsloth/gpt-oss-20b-GGUF:UD-Q4_K_XL") == ("hf.co", "unsloth/gpt-oss-20b-GGUF", "UD-Q4_K_XL")
    assert H.manifest_rel("hf.co/unsloth/Qwen3-Coder-30B-A3B-Instruct-GGUF:UD-Q4_K_XL") == "manifests/hf.co/unsloth/Qwen3-Coder-30B-A3B-Instruct-GGUF/UD-Q4_K_XL"
    assert H.manifest_rel("gemma3:4b") == "manifests/registry.ollama.ai/library/gemma3/4b"
    for bad in ("", "a b:c", "../x:1", "hf.co//x:1"):
        with pytest.raises(ValueError):
            H.parse_ref(bad)


def test_manifest_blobs_sizes_and_digest_names(tmp_path):
    digs, text = make_model(tmp_path, "m:1")
    got = H.manifest_blobs(text)
    assert got == digs and sum(s for _, s in got) == sum(s for _, s in digs)
    assert H.blob_name(digs[0][0]) == "sha256-" + digs[0][0].split(":")[1]
    with pytest.raises(ValueError):
        H.manifest_blobs(json.dumps({"config": {"digest": "md5:abc", "size": 1}, "layers": []}))
    assert H.model_gb(text) == pytest.approx(sum(s for _, s in digs) / 1e9)


def test_fit_rule_boundaries():
    assert H.fits(17.67, 24) and not H.fits(17.67, 16) and H.fits(11.87, 16) and not H.fits(13.8, 16)
    assert H.fits(18.75, 24) and not H.fits(18.76, 24) and H.fits(5.4, 8) and H.fits(99, None)
    assert H.fits(2.0, 4) and not H.fits(2.1, 4)


def test_models_file_parsing(tmp_path):
    f = tmp_path / "m.txt"
    f.write_text("# c\nqwen3:4b  # inline\n\n  hf.co/unsloth/x-GGUF:Q4_K_M\n")
    assert H.read_models(f) == ["qwen3:4b", "hf.co/unsloth/x-GGUF:Q4_K_M"]
    assert "hf.co/unsloth/Qwen3-Coder-30B-A3B-Instruct-GGUF:UD-Q4_K_XL" in H.read_models(ROOT / "fleet" / "models.txt")
    assert "hf.co/unsloth/gpt-oss-20b-GGUF:UD-Q4_K_XL" in H.read_models(ROOT / "fleet" / "models.txt")


def test_pull_with_retries_is_bounded_and_reports_each_attempt():
    results = iter([17, 17, 0])
    delays, lines = [], []

    def run(*_args, **_kwargs):
        return types.SimpleNamespace(returncode=next(results))

    rc = H.pull_ref("qwen3:4b", {}, log=lines.append, run=run, sleep=delays.append, attempts=3)
    assert rc == 0
    assert delays == [2, 8]
    assert any("attempt 1/3 failed" in line for line in lines)
    assert any("retry 3/3" in line for line in lines)


def test_pull_skips_hub_manifests_before_starting_staging(tmp_path, monkeypatch):
    refs = ["qwen3:4b", "medianet-fleet-helper:4b"]
    present = {H.manifest_rel(refs[0]): "{}"}

    class FakeHub:
        def read_text(self, rel):
            return present.get(rel)

    monkeypatch.setattr(H, "hub_node", lambda: FakeHub())
    monkeypatch.delenv("FLEET_MODEL_SEED_STORES", raising=False)
    monkeypatch.setattr(H.subprocess, "Popen", lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("staging must not start")))
    lines = []
    rc = H.cmd_pull(types.SimpleNamespace(refs=refs, staging=str(tmp_path / "stage")), log=lines.append)
    assert rc == 0
    assert any("progress 1/2 present qwen3:4b" in line for line in lines)
    assert any("progress 2/2 manual-only medianet-fleet-helper:4b" in line for line in lines)
    assert any("no downloads were needed" in line for line in lines)
    assert not (tmp_path / "stage").exists()


def test_pull_seeds_from_an_existing_fleet_store_before_download(tmp_path, monkeypatch):
    source, hub = tmp_path / "source", tmp_path / "hub"
    make_model(source, "qwen3-coder:30b")
    monkeypatch.setenv("FLEET_MODEL_HUB", str(hub))
    monkeypatch.setenv("FLEET_MODEL_SEED_STORES", str(source))
    monkeypatch.setenv("FLEET_SSH_KEY", "/nonexistent")
    monkeypatch.setattr(H, "pull_ref", lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("download must not start")))
    lines = []
    rc = H.cmd_pull(types.SimpleNamespace(refs=["qwen3-coder:30b"], staging=str(tmp_path / "stage"), from_store=[]), log=lines.append)
    assert rc == 0
    assert (hub / H.manifest_rel("qwen3-coder:30b")).exists()
    assert any("progress 1/1 seeded qwen3-coder:30b" in line for line in lines)
    assert not (tmp_path / "stage").exists()


def test_manifest_hydrates_over_matching_blobs_with_a_stale_declared_size(tmp_path):
    hub = tmp_path / "hub"
    digest, _size = make_model(hub, "qwen3-coder:30b")[0][0]
    manifest_path = hub / H.manifest_rel("qwen3-coder:30b")
    doc = json.loads(manifest_path.read_text())
    doc["config"]["size"] -= 3  # registry metadata can disagree on a tiny config blob
    text = json.dumps(doc)
    assert H.blob_ok(H.Node(str(hub)), digest, H.manifest_blobs(text)[0][1])
    manifest_path.unlink()
    assert H.hydrate_manifest(H.Node(str(hub)), "qwen3-coder:30b", text) is True
    assert manifest_path.read_text() == text


def test_fetch_registry_manifest_requests_oci_manifest_without_layers(monkeypatch):
    seen = {}
    body = json.dumps({"schemaVersion": 2, "config": {"digest": "sha256:" + "a" * 64, "size": 1}, "layers": []})

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self):
            return body.encode()

    def urlopen(req, timeout):
        seen.update(url=req.full_url, accept=req.get_header("Accept"), timeout=timeout)
        return Response()

    monkeypatch.setattr(H.urllib.request, "urlopen", urlopen)
    assert H.fetch_registry_manifest("qwen3-coder:30b") == body
    assert seen["url"] == "https://registry.ollama.ai/v2/library/qwen3-coder/manifests/30b"
    assert "application/vnd.docker.distribution.manifest.v2+json" in seen["accept"]
    assert seen["timeout"] == 20


def test_sync_copies_blobs_verifies_and_writes_manifest_last(tmp_path):
    hub, host = tmp_path / "hub", tmp_path / "host dir"          # a space in the path on purpose
    digs, text = make_model(hub, "qwen3:4b")
    src, dst = H.Node(str(hub)), H.Node(str(host))
    plan = H.plan_models(src, dst, ["qwen3:4b", "nope:1"])
    assert [p["state"] for p in plan] == ["copy", "not-in-source"]
    order = []
    orig_move = H.Node.move
    H.Node.move = lambda self, a, b: (order.append(b), orig_move(self, a, b))[1]
    try:
        res = H.apply_plan(src, dst, plan, log=lambda s: None)
    finally:
        H.Node.move = orig_move
    assert res["failed"] == [] and res["manifests"] == ["qwen3:4b"] and res["copied_blobs"] == len(digs)
    assert order[-1].startswith("manifests/") and all(o.startswith("blobs/") for o in order[:-1])      # manifest strictly last
    for d, s in digs:
        assert (host / "blobs" / H.blob_name(d)).stat().st_size == s
    assert (host / H.manifest_rel("qwen3:4b")).read_text() == text
    assert list((host / H.PART).iterdir()) == []                                                          # no leftovers
    assert [p["state"] for p in H.plan_models(src, dst, ["qwen3:4b"])] == ["present"]                       # second run is a no-op


def test_digest_mismatch_leaves_no_manifest_and_no_blob(tmp_path):
    hub, host = tmp_path / "hub", tmp_path / "host"
    digs, _ = make_model(hub, "bad:1", corrupt_last=True)
    src, dst = H.Node(str(hub)), H.Node(str(host))
    res = H.apply_plan(src, dst, H.plan_models(src, dst, ["bad:1"]), log=lambda s: None)
    assert res["failed"] and "sha256 mismatch" in res["failed"][0][1] and res["manifests"] == []
    assert not (host / H.manifest_rel("bad:1")).exists()                                                   # the model never becomes visible
    assert not (host / "blobs" / H.blob_name(digs[-1][0])).exists()
    assert not any((host / H.PART).iterdir())                                                              # the bad part is removed


def test_never_deletes_and_skips_blobs_already_there(tmp_path):
    hub, host = tmp_path / "hub", tmp_path / "host"
    digs, _ = make_model(hub, "a:1")
    make_model(host, "keep:1")                                                                              # an unrelated model on the host
    extra = host / "blobs" / ("sha256-" + "0" * 64)
    extra.write_bytes(b"orphan")
    shutil_copy = host / "blobs" / H.blob_name(digs[0][0])
    shutil_copy.write_bytes((hub / "blobs" / H.blob_name(digs[0][0])).read_bytes())                         # one blob already present
    before = {p for p in host.rglob("*") if p.is_file()}
    src, dst = H.Node(str(hub)), H.Node(str(host))
    plan = H.plan_models(src, dst, ["a:1"])
    assert len(plan[0]["missing"]) == len(digs) - 1
    H.apply_plan(src, dst, plan, log=lambda s: None)
    assert before <= {p for p in host.rglob("*") if p.is_file()}, "nothing may disappear from the host"


def test_resume_continues_from_the_part_file(tmp_path):
    hub, host = tmp_path / "hub", tmp_path / "host"
    digs, _ = make_model(hub, "r:1", sizes=(100, 4000))
    d, s = digs[1]
    data = (hub / "blobs" / H.blob_name(d)).read_bytes()
    part = host / H.PART / H.blob_name(d)
    part.parent.mkdir(parents=True)
    part.write_bytes(data[:1500])                                                                          # an interrupted earlier transfer
    moved = H.copy_blob(H.Node(str(hub)), H.Node(str(host)), d, s)
    assert moved == s - 1500 and (host / "blobs" / H.blob_name(d)).read_bytes() == data and not part.exists()


def test_fit_filter_and_dry_run_write_nothing(tmp_path):
    hub, host = tmp_path / "hub", tmp_path / "host"
    make_model(hub, "small:1", sizes=(100, 2_000_000))                                                     # ~0.002 GB
    big_digs, _ = make_model(hub, "big:1", sizes=(100, 1000))
    big_manifest = json.loads((hub / H.manifest_rel("big:1")).read_text())
    big_manifest["layers"][0]["size"] = int(20e9)                                                          # claims 20 GB
    (hub / H.manifest_rel("big:1")).write_text(json.dumps(big_manifest))
    src, dst = H.Node(str(hub)), H.Node(str(host))
    plan = H.plan_models(src, dst, ["small:1", "big:1"], vram_gb=16)
    assert [p["state"] for p in plan] == ["copy", "too-big"] and "VRAM" in plan[1]["reason"]
    lines = []
    res = H.apply_plan(src, dst, plan, dry=True, log=lines.append)
    assert not host.exists() or not any(host.rglob("*")), "dry run writes nothing"
    assert any("would copy" in l for l in lines) and any("would write manifest" in l for l in lines) and res["copied_blobs"] == 0
    assert [p["state"] for p in H.plan_models(src, dst, ["big:1"], vram_gb=24)] == ["too-big"]              # 20*1.2+1.5 = 25.5 > 24
    assert [p["state"] for p in H.plan_models(src, dst, ["big:1"], vram_gb=None)] == ["copy"]


def test_cli_sync_seed_and_fits_via_environment(tmp_path):
    hub, host, src = tmp_path / "hub", tmp_path / "host", tmp_path / "src"
    make_model(src, "tiny:1")
    env = dict(os.environ, FLEET_MODEL_HUB=str(hub), FLEET_MODEL_STORES=f"localhost={host};10.9.9.9=/x", FLEET_HOST_VRAM_GB="localhost=4", FLEET_SSH_KEY="/nonexistent")
    run = lambda *a: subprocess.run([sys.executable, str(ROOT / "fleet" / "model_hub.py"), *a], env=env, capture_output=True, text=True)
    r = run("seed", "--from-store", str(src), "tiny:1")
    assert r.returncode == 0 and (hub / H.manifest_rel("tiny:1")).exists(), r.stdout + r.stderr
    r = run("sync", "localhost", "--dry-run", "tiny:1")
    assert r.returncode == 0 and "would copy" in r.stdout and not host.exists()
    assert run("sync", "localhost", "tiny:1").returncode == 0 and (host / H.manifest_rel("tiny:1")).exists()
    assert run("fits", "localhost", "tiny:1").returncode == 0 and run("fits", "localhost", "unknown:9").returncode == 0
    r = run("sync", "10.9.9.8", "tiny:1")
    assert r.returncode != 0 and "no store path" in (r.stdout + r.stderr)


def test_fleet_sync_uses_the_hub_first_and_keeps_the_internet_fallback():
    sh = (ROOT / "fleet" / "fleet-sync.sh").read_text()
    assert 'FLEET_MODEL_HUB' in sh and 'model_hub.py" sync "$h"' in sh and '--dry-run' in sh
    assert sh.index('model hub: copying from') < sh.index('_pull "$line" "$slice"') and 'ollama pull "$1"' in sh      # hub step before, pull loop still there
    assert 'model_hub.py" fits "$h" "$line"' in sh
    assert subprocess.run(["bash", "-n", str(ROOT / "fleet" / "fleet-sync.sh")]).returncode == 0
    assert subprocess.run(["bash", "-n", str(ROOT / "fleet" / "model-hub.sh")]).returncode == 0
    env = (ROOT / "fleet" / "fleet.env").read_text()
    assert 'FLEET_MODEL_HUB="${FLEET_MODEL_HUB:-}"' in env and "192.168.1.12=/media/hazemhagrass/Master/AI/ollama" in env     # Vulcan: one store for g0 and g1


def test_ssh_opts_tries_fleet_then_default_identity(tmp_path, monkeypatch):
    home = tmp_path / "home"
    sshdir = home / ".ssh"
    sshdir.mkdir(parents=True)
    (sshdir / "id_fleet").write_text("fleet")
    (sshdir / "id_rsa").write_text("default")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("FLEET_SSH_KEY", raising=False)
    opts = H.ssh_opts(fallback=True)
    pairs = [(opts[i], opts[i + 1]) for i in range(len(opts) - 1) if opts[i] == "-i"]
    assert [path for _, path in pairs] == [str(sshdir / "id_fleet"), str(sshdir / "id_rsa")]
    assert "IdentitiesOnly=yes" in opts
    strict = H.ssh_opts()
    assert strict[strict.index("-i") + 1] == str(sshdir / "id_fleet")
