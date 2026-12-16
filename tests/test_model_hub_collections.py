"""Collections sync (sha checks, no delete, overwrite backup), read-only discover, and the hub control endpoints."""
import hashlib
import json
import os
import sys
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "fleet"))
sys.path.insert(0, str(ROOT))
import model_hub as H  # noqa: E402

needs_yaml = pytest.mark.skipif(__import__("importlib").util.find_spec("yaml") is None, reason="PyYAML not installed")


def put(base: Path, rel: str, data: bytes):
    p = base / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    return p


def tree(base: Path):
    return {str(p.relative_to(base)): p.read_bytes() for p in base.rglob("*") if p.is_file()}


# ------------------------------------------------------------------------------------------ sync
def test_copies_missing_files_with_subfolders_and_verifies_sha(tmp_path):
    src, dst = tmp_path / "hub", tmp_path / "host"
    put(src, "checkpoints/a.safetensors", b"A" * 5000)
    put(src, "loras/sub/b.safetensors", b"B" * 300)
    res = H.sync_collection(H.Node(str(src)), H.Node(str(dst)), log=lambda s: None)
    assert sorted(res["copied"]) == ["checkpoints/a.safetensors", "loras/sub/b.safetensors"]
    assert (dst / "checkpoints/a.safetensors").read_bytes() == b"A" * 5000
    assert not list((dst / H.PART).glob("*"))                     # no .part left behind
    again = H.sync_collection(H.Node(str(src)), H.Node(str(dst)), log=lambda s: None)
    assert again["copied"] == [] and again["present"] == 2


def test_sha_mismatch_after_transfer_removes_part_and_never_lands(tmp_path, monkeypatch):
    src, dst = tmp_path / "hub", tmp_path / "host"
    put(src, "x.bin", b"data" * 100)
    real = H.Node.sha256
    monkeypatch.setattr(H.Node, "sha256", lambda self, rel: "0" * 64 if rel.startswith(H.PART) else real(self, rel))
    res = H.sync_collection(H.Node(str(src)), H.Node(str(dst)), log=lambda s: None)
    assert res["failed"] and not (dst / "x.bin").exists()
    assert not list((dst / H.PART).glob("*"))


def test_different_file_is_kept_without_overwrite_and_nothing_is_deleted(tmp_path):
    src, dst = tmp_path / "hub", tmp_path / "host"
    put(src, "m.ckpt", b"NEW" * 50)
    put(dst, "m.ckpt", b"OLD" * 50)                               # same size, different sha
    put(dst, "only-on-host.bin", b"keep me")
    res = H.sync_collection(H.Node(str(src)), H.Node(str(dst)), log=lambda s: None)
    assert res["conflicts"] == ["m.ckpt"] and res["copied"] == []
    assert tree(dst) == {"m.ckpt": b"OLD" * 50, "only-on-host.bin": b"keep me"}


def test_overwrite_moves_old_to_bak_date_then_copies(tmp_path):
    src, dst = tmp_path / "hub", tmp_path / "host"
    put(src, "m.ckpt", b"NEW" * 10)                               # different size too
    put(dst, "m.ckpt", b"OLD" * 99)
    res = H.sync_collection(H.Node(str(src)), H.Node(str(dst)), overwrite=True, today="2026-12-16", log=lambda s: None)
    assert res["backed_up"] == ["m.ckpt.bak-2026-12-16"]
    assert tree(dst) == {"m.ckpt": b"NEW" * 10, "m.ckpt.bak-2026-12-16": b"OLD" * 99}
    # a second overwrite the same day never clobbers the first backup
    put(src, "m.ckpt", b"NEWER" * 10)
    H.sync_collection(H.Node(str(src)), H.Node(str(dst)), overwrite=True, today="2026-12-16", log=lambda s: None)
    t = tree(dst)
    assert t["m.ckpt.bak-2026-12-16"] == b"OLD" * 99 and t["m.ckpt.bak-2026-12-16-2"] == b"NEW" * 10 and t["m.ckpt"] == b"NEWER" * 10


def test_dry_run_changes_nothing_and_include_filters(tmp_path):
    src, dst = tmp_path / "hub", tmp_path / "host"
    put(src, "a.safetensors", b"1")
    put(src, "notes.txt", b"2")
    put(src, ".hidden", b"3")
    out = []
    H.sync_collection(H.Node(str(src)), H.Node(str(dst)), include=["*.safetensors"], dry=True, log=out.append)
    assert not dst.exists() and any("a.safetensors" in o for o in out) and not any("notes.txt" in o for o in out)


def write_cfg(tmp, body):
    p = tmp / "hub.yaml"
    p.write_text(textwrap.dedent(body))
    return p


@needs_yaml
def test_config_collections_skip_hosts_without_path_and_refuse_delete(tmp_path):
    c = H.load_config(write_cfg(tmp_path, """
        hub: {store: /mnt/user/AIModels/ollama}
        hosts:
          raider: {ssh: "u@1.2.3.4"}
          sonic: {ssh: "e@1.2.3.5"}
        collections:
          comfyui:
            hub: comfyui
            hosts: {raider: /srv/ComfyUI/models, sonic: null}
    """))
    col = c["collections"]["comfyui"]
    assert col["hosts"] == {"raider": "u@1.2.3.4:/srv/ComfyUI/models", "sonic": None} and col["overwrite"] is False
    with pytest.raises(SystemExit):
        H.load_config(write_cfg(tmp_path, "collections: {x: {hub: a, delete: true}}\n"))
    with pytest.raises(SystemExit):
        H.load_config(write_cfg(tmp_path, "collections: {x: {hosts: {}}}\n"))


@needs_yaml
def test_cmd_collections_end_to_end_with_local_paths(tmp_path, monkeypatch):
    hub = tmp_path / "AIModels"
    put(hub, "comfyui/checkpoints/m.ckpt", b"Z" * 64)
    cfg = write_cfg(tmp_path, f"""
        hub: {{store: {hub}/ollama}}
        hosts: {{raider: {{ssh: "u@h"}}}}
        collections: {{comfyui: {{hub: comfyui, hosts: {{raider: /x, vulcan: null}}}}}}
    """)
    calls = []
    monkeypatch.setattr(H, "sync_collection", lambda src, dst, inc, ow, dry=False, log=print: calls.append((src.root, dst.host, dst.root, ow)) or
                        {"copied": [], "bytes": 0, "backed_up": [], "conflicts": [], "failed": [], "present": 0})
    out = []
    assert H.cmd_collections(__import__("argparse").Namespace(config=str(cfg), dry_run=True, host=None, name=None), out.append) == 0
    assert calls == [(f"{hub}/comfyui", "u@h", "/x", False)]
    assert any("vulcan" in o and "skipped" in o for o in out)


# ------------------------------------------------------------------------------------------ discover
def test_discover_lists_known_dirs_with_sizes_and_only_reads(tmp_path):
    put(tmp_path, "u/ComfyUI/models/checkpoints/a.safetensors", b"x" * 1000)
    put(tmp_path, "u/ComfyUI/models/loras/l.safetensors", b"y" * 10)
    put(tmp_path, "u/piper/voices/en.onnx", b"z" * 50)
    put(tmp_path, "u/xtts/model.pth", b"w" * 7)
    put(tmp_path, "u/other/ignored.bin", b"q")
    before = {p: os.stat(p).st_mtime_ns for p in tmp_path.rglob("*")}
    rows = H.discover(str(tmp_path))
    by = {os.path.relpath(r["path"], tmp_path): r for r in rows}
    assert by["u/ComfyUI/models/checkpoints"]["size_bytes"] == 1000 and by["u/ComfyUI/models/loras"]["files"] == 1
    assert by["u/piper/voices"]["kind"] == "voice" and by["u/xtts"]["size_bytes"] == 7
    assert not any("other" in k for k in by)
    assert before == {p: os.stat(p).st_mtime_ns for p in tmp_path.rglob("*")} and sorted(before) == sorted(tmp_path.rglob("*"))
    assert "checkpoints" in H.format_discovery(rows)
    assert H.discover(str(tmp_path / "missing")) == []


def test_discover_does_not_follow_symlinks(tmp_path):
    put(tmp_path, "outside/big.bin", b"x" * 500)
    (tmp_path / "ComfyUI/models/checkpoints").mkdir(parents=True)
    os.symlink(tmp_path / "outside/big.bin", tmp_path / "ComfyUI/models/checkpoints/link.bin")
    rows = H.discover(str(tmp_path))
    assert rows and rows[0]["size_bytes"] == 0


# ------------------------------------------------------------------------------------------ requests file
def test_queue_request_dedupes_and_validates(tmp_path):
    f = tmp_path / "q.json"
    r1, c1 = H.queue_request(f, "qwen3:14b", "raider")
    r2, c2 = H.queue_request(f, "qwen3:14b", "raider")
    assert c1 and not c2 and r1["id"] == r2["id"] and len(H.read_requests(f)) == 1
    with pytest.raises(ValueError):
        H.queue_request(f, "bad ref", "raider")
    H.update_request(f, r1["id"], state="done")
    assert H.queue_request(f, "qwen3:14b", "raider")[1] is True


# ------------------------------------------------------------------------------------------ endpoint
HUB_YAML = """
hub: {store: /nonexistent/ollama}
defaults: {models_path: /m}
models: [qwen3:14b, "hf.co/unsloth/gpt-oss-20b-GGUF:UD-Q4_K_XL"]
hosts:
  raider: {ssh: "u@1.1.1.1", vram_gb: 16}
  sonic: {ssh: "e@1.1.1.2", vram_gb: 24}
  nopath: {vram_gb: 8}
"""
GB = 1_000_000_000


class FakeEvents:
    def __init__(self, db):
        self.db_path, self.rows = db, []

    def log(self, kind, **kw):
        self.rows.append((kind, kw))


@pytest.fixture
def hub_app(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    import fleet_hubcontrol as hc
    import fleet_node
    cfg = {"models": ["qwen3:14b", "hf.co/unsloth/gpt-oss-20b-GGUF:UD-Q4_K_XL"], "store": "/nonexistent/ollama",
           "hosts": {"raider": {"vram_gb": 16, "has_path": True}, "sonic": {"vram_gb": 24, "has_path": True}, "nopath": {"vram_gb": 8, "has_path": False}}}
    monkeypatch.setattr(hc, "load_hub_view", lambda path=None: cfg)          # the yaml parsing itself is covered below (needs PyYAML)
    monkeypatch.setenv("FLEET_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.delenv("FLEET_HUB_CONTROL", raising=False)
    monkeypatch.delenv("FLEET_HUB_REQUESTS_FILE", raising=False)
    token = fleet_node.FleetState().init_admin()
    devices = {"devices": [
        {"id": "server:raider", "name": "raider", "models": [{"name": "qwen3:14b", "size": 9 * GB}], "model_inventory_status": "verified",
         "gpus": [{"memory_total_mb": 16384}]},
        {"id": "server:sonic", "name": "sonic", "models": [], "model_inventory_status": "verified", "gpus": [{"memory_total_mb": 24576}]},
    ]}

    async def devs():
        return devices

    ev = FakeEvents(str(tmp_path / "events.db"))
    app = FastAPI()
    hc.register(app, ev, devs)

    def client(host="127.0.0.1"):
        return TestClient(app, client=(host, 50000))
    return client, token, ev, tmp_path


def test_view_compares_hub_list_with_host_inventory_and_fit(hub_app):
    client, _, _, _ = hub_app
    v = client().get("/gpu/hub/models").json()
    assert v["configured"] and v["enabled"] is False and v["hosts"] == ["nopath", "raider", "sonic"]
    q = next(r for r in v["models"] if r["model"] == "qwen3:14b")
    assert q["size_gb"] == 9.0 and q["hosts"]["raider"]["has"] == "present" and q["hosts"]["sonic"]["has"] == "missing"
    assert q["hosts"]["nopath"]["has"] == "not-reported" and q["hosts"]["nopath"]["can_install"] is False
    assert q["hosts"]["sonic"]["can_install"] is True and q["hosts"]["raider"]["can_install"] is False
    assert q["hosts"]["raider"]["fit"] == "vram"
    g = next(r for r in v["models"] if "gpt-oss" in r["model"])
    assert g["size_gb"] is None and g["hosts"]["raider"]["fit"] == "unknown"


def test_fit_flags_too_big_and_ram_offload(monkeypatch):
    import fleet_hubcontrol as hc
    cfg = {"models": ["big:1"], "hosts": {"h": {"vram_gb": 16, "has_path": True}}, "store": None}
    dev = lambda extra: [dict({"name": "h", "models": [{"name": "big:1", "size": 24 * GB}], "model_inventory_status": "verified"}, **extra)]  # noqa: E731
    assert hc.build_view(cfg, dev({}))["models"][0]["hosts"]["h"]["fit"] == "no"
    off = hc.build_view(cfg, dev({"ram_offload_mb": 64000}))["models"][0]["hosts"]["h"]
    assert off["fit"] == "offload" and off["fit_label"] == "RAM offload"


def post(c, token=None, body=None, headers=None):
    h = dict(headers or {}, **({"x-fleet-admin": token} if token else {}))
    return c.post("/gpu/hub/install", json=body if body is not None else {"model": "qwen3:14b", "host": "sonic"}, headers=h)


def test_install_is_disabled_by_default(hub_app):
    client, token, ev, tmp = hub_app
    r = post(client(), token)
    assert r.status_code == 403 and "disabled" in r.json()["error"]
    assert not (tmp / "hub-install-requests.json").exists() and ev.rows == []


def test_install_needs_admin_token_and_direct_network(hub_app, monkeypatch):
    client, token, ev, tmp = hub_app
    monkeypatch.setenv("FLEET_HUB_CONTROL", "1")
    assert post(client()).status_code == 401
    assert post(client(), "wrong").status_code == 401
    assert post(client("8.8.8.8"), token).status_code == 403                        # public client
    assert post(client(), token, headers={"x-forwarded-for": "1.2.3.4"}).status_code == 403   # via proxy
    assert not (tmp / "hub-install-requests.json").exists() and ev.rows == []


def test_install_queues_a_file_logs_an_event_and_runs_nothing(hub_app, monkeypatch):
    import subprocess
    client, token, ev, tmp = hub_app
    monkeypatch.setenv("FLEET_HUB_CONTROL", "1")
    for name in ("run", "Popen", "check_call", "check_output"):
        monkeypatch.setattr(subprocess, name, lambda *a, **k: pytest.fail("a web request must not execute anything"))
    r = post(client(), token)
    assert r.status_code == 202 and r.json()["queued"] is True
    rows = json.loads((tmp / "hub-install-requests.json").read_text())
    assert [(x["model"], x["host"], x["state"]) for x in rows] == [("qwen3:14b", "sonic", "queued")]
    assert ev.rows[0][0] == "hub" and ev.rows[0][1]["model"] == "qwen3:14b" and ev.rows[0][1]["chosen_upstream"] == "sonic"
    again = post(client(), token)                                                   # duplicate: 202, not queued twice
    assert again.status_code == 202 and again.json()["queued"] is False and len(json.loads((tmp / "hub-install-requests.json").read_text())) == 1
    assert len(ev.rows) == 1


@pytest.mark.parametrize("body", [{"model": "other:1", "host": "sonic"}, {"model": "qwen3:14b", "host": "ghost"},
                                  {"model": "qwen3:14b", "host": "nopath"}, {"model": "bad ref", "host": "sonic"}, {"model": 5}, []])
def test_install_rejects_unlisted_models_unknown_hosts_and_bad_bodies(hub_app, monkeypatch, body):
    client, token, ev, tmp = hub_app
    monkeypatch.setenv("FLEET_HUB_CONTROL", "1")
    assert post(client(), token, body).status_code == 400
    assert not (tmp / "hub-install-requests.json").exists()


@needs_yaml
def test_load_hub_view_reads_hub_yaml(tmp_path):
    import fleet_hubcontrol as hc
    (tmp_path / "hub.yaml").write_text(HUB_YAML)
    v = hc.load_hub_view(str(tmp_path / "hub.yaml"))
    assert v["models"][0] == "qwen3:14b" and v["hosts"]["raider"] == {"vram_gb": 16, "has_path": True} and v["hosts"]["nopath"]["has_path"] is False


def test_load_hub_view_without_config_is_empty(tmp_path):
    import fleet_hubcontrol as hc
    assert hc.load_hub_view(str(tmp_path / "nope.yaml")) == {}


def test_front_mounts_the_routes_and_dashboard_dropped_the_dead_panel():
    import ollama_front
    from dashboard_page import DASHBOARD_HTML
    paths = {getattr(r, "path", None) for r in ollama_front._build_app().routes}
    assert {"/gpu/hub/models", "/gpu/hub/install"} <= paths
    # the panel ("No hub.yaml configured", admin token in a prompt) was removed; placement + Settings replace it
    assert 'id="hubmodels"' not in DASHBOARD_HTML and "window.prompt('Admin token" not in DASHBOARD_HTML
