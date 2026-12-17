import json
import os
import subprocess
import sys
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import fleet_settings_wizard as sw


def test_directory_browse_roots_denies_and_filters_files(tmp_path):
    root = tmp_path / "allowed"
    root.mkdir()
    (root / "b").mkdir()
    (root / "a").mkdir()
    (root / "file.txt").write_text("no")
    out = sw.list_directories(str(root), roots=[str(root)])
    assert [x["name"] for x in out["directories"]] == ["a", "b"]
    with pytest.raises(ValueError):
        sw.validate_directory(str(root / ".."), roots=[str(root)])
    with pytest.raises(ValueError):
        sw.validate_directory(str(root / "missing"), roots=[str(root)])
    with pytest.raises(ValueError):
        sw.validate_directory("relative", roots=[str(root)])
    with pytest.raises(ValueError):
        sw.validate_directory("/proc", roots=["/"])
    with pytest.raises(ValueError):
        sw.validate_directory("/sys", roots=["/"])
    with pytest.raises(ValueError):
        sw.validate_directory("/dev", roots=["/"])


def test_directory_symlink_escape(tmp_path):
    root, outside = tmp_path / "root", tmp_path / "outside"
    root.mkdir(); outside.mkdir()
    (root / "escape").symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError):
        sw.validate_directory(str(root / "escape"), roots=[str(root)])
    assert sw.list_directories(str(root), roots=[str(root)])["directories"] == []


def test_parse_disks_fixture_and_failure():
    lsblk = {"blockdevices": [{"name": "sda", "path": "/dev/sda", "size": 1000, "type": "disk", "children": [
        {"name": "sda1", "path": "/dev/sda1", "size": 900, "type": "part", "fstype": "ext4", "mountpoints": ["/mnt/models"]}]}]}
    findmnt = {"filesystems": [{"target": "/mnt/models", "source": "/dev/sda1", "fstype": "ext4", "size": 900, "avail": 500, "use%": "44%"}]}
    rows = sw.parse_disks(lsblk, findmnt)
    assert len(rows) == 2
    assert rows[1]["parent"] == "/dev/sda"
    assert rows[1]["mount"]["target"] == "/mnt/models"

    def fail(*a, **k):
        raise subprocess.TimeoutExpired(a[0], 5)
    assert sw.probe_disks(fail)["disks"] == []
    assert "error" in sw.probe_disks(fail)


def test_creds_scrubs_password_timeout_and_unknown(monkeypatch):
    monkeypatch.setattr(sw, "credential_targets", lambda: ["nas", "host1"])
    monkeypatch.setenv("FLEET_MODEL_HUB", "user@nasbox:/models")
    secret = "do-not-leak"

    def bad_runner(*a, **k):
        return SimpleNamespace(returncode=1, stdout="", stderr=f"failure {secret}")
    out = sw.test_credential("nas", "user", secret, runner=bad_runner, which=lambda x: "/bin/sshpass" if x == "sshpass" else None)
    assert secret not in json.dumps(out)
    assert "[hidden]" in out["detail"]

    def timeout(*a, **k):
        raise subprocess.TimeoutExpired(a[0], 8)
    out = sw.test_credential("nas", "user", secret, runner=timeout, which=lambda _: "/bin/sshpass")
    assert out["detail"] == "connection timed out"
    assert secret not in json.dumps(out)
    with pytest.raises(ValueError):
        sw.test_credential("unknown", "u", secret)


def test_save_credential_validates_username_and_target(tmp_path, monkeypatch):
    monkeypatch.setattr(sw, "credential_targets", lambda: ["nas", "host1"])
    monkeypatch.setattr(sw, "credentials_path", lambda: str(tmp_path / "credentials.json"))
    assert sw.save_credential("host1", "fleet_user", "secret")["username"] == "fleet_user"
    with pytest.raises(ValueError, match="invalid username"):
        sw.save_credential("host1", "bad user", "secret")
    with pytest.raises(ValueError, match="unknown target"):
        sw.save_credential("invented", "fleet_user", "secret")

    app = FastAPI()
    sw.register(app, {"gpu": None}, None, tmp_path / "state.db", lambda request: None)
    client = TestClient(app)
    invalid_user = client.post("/gpu/settings/creds/save", json={
        "target": "host1", "username": "bad user", "password": "secret",
    })
    assert invalid_user.status_code == 400
    assert invalid_user.json()["error"] == "invalid username"
    invalid_target = client.post("/gpu/settings/creds/save", json={
        "target": "invented", "username": "fleet_user", "password": "secret",
    })
    assert invalid_target.status_code == 400
    assert invalid_target.json()["error"] == "unknown target"


def test_paramiko_rejects_unknown_host_key(monkeypatch):
    monkeypatch.setattr(sw, "credential_targets", lambda: ["nas"])
    monkeypatch.setenv("FLEET_MODEL_HUB", "user@nasbox:/models")

    class SSHException(Exception):
        pass

    class Client:
        def load_system_host_keys(self):
            self.loaded = True

        def set_missing_host_key_policy(self, policy):
            assert isinstance(policy, RejectPolicy)

        def connect(self, *args, **kwargs):
            raise SSHException("Server 'nasbox' not found in known_hosts")

        def close(self):
            pass

    class RejectPolicy:
        pass

    fake = SimpleNamespace(SSHClient=Client, RejectPolicy=RejectPolicy,
                           ssh_exception=SimpleNamespace(SSHException=SSHException))
    monkeypatch.setitem(sys.modules, "paramiko", fake)
    out = sw.test_credential("nas", "user", "password", which=lambda _: None)
    assert out["detail"] == "unknown host key" and out["ok"] is False


def test_models_overview_missing_and_real_values():
    empty = sw.build_models_overview([])
    assert empty["source"] == "not collected"
    data = sw.build_models_overview([{"id": "raider", "gpus": [{"index": 0, "memory_total_mb": 24576,
                                                                    "vram_used_mb": 1024}],
                                      "models": [{"name": "qwen", "size": 1}], "loaded_models": [{"name": "qwen"}],
                                      "model_inventory_source": "api/tags", "model_inventory_at": 123}])
    card = data["devices"][0]
    assert card["vram_total_mb"] == 24576
    assert card["vram_used_mb"] == 1024
    assert card["installed_models"][0]["name"] == "qwen"
    assert card["source"] == "api/tags" and card["observed_at"] == 123


def test_models_overview_real_snapshot_shape_and_server_fit():
    snapshot = [{"name": "raider", "online": True,
                 "gpus": [{"index": 0, "name": "RTX 3090", "memory_total_mb": 24576.0,
                           "memory_used_mb": 1536.0, "utilization_pct": 3.0}],
                 "models": [{"name": "qwen3:8b", "size": 5_000_000_000}],
                 "model_inventory_source": "own_ollama", "model_inventory_at": 456}]
    card = sw.build_models_overview(snapshot)["devices"][0]
    assert card["device"] == "raider" and card["vram_used_mb"] == 1536.0
    assert card["installed_models"][0]["fit"] is True
    assert card["installed_models"][0]["fit_reason"] == "fits fully in measured VRAM"


def test_copy_digest_mismatch_refuses_before_apply():
    digest = "sha256:" + "a" * 64
    manifest = json.dumps({"config": {"digest": digest, "size": 10}, "layers": []})
    calls = []

    class Node:
        root = "/models"

        def size(self, rel):
            return 10

        def sha256(self, rel):
            return "b" * 64

        def run(self, argv, timeout=None):
            calls.append(("run", argv))
            return SimpleNamespace(returncode=0, stdout="Avail\n1000\n")

    class Hub:
        Node = staticmethod(lambda spec, opts: object())
        ssh_opts = staticmethod(lambda: [])
        host_node = staticmethod(lambda target: Node())
        plan_models = staticmethod(lambda src, dst, refs: [{"ref": refs[0], "state": "copy", "missing": [(digest, 10)],
                                                            "manifest": manifest, "size_gb": 0.1, "reason": ""}])
        manifest_blobs = staticmethod(lambda text: [(digest, 10)])
        blob_name = staticmethod(lambda value: value.replace(":", "-"))
        digest_hex = staticmethod(lambda value: value.split(":", 1)[1])

        @staticmethod
        def apply_plan(*args, **kwargs):
            calls.append(("apply", None))
            return {}

    with pytest.raises(ValueError, match="digest mismatch"):
        sw.copy_models_from_hub(Hub, "/hub", "raider", ["qwen3:8b"], {"raider": {"kind": "host"}})
    assert not any(call[0] == "apply" for call in calls)


def test_copy_target_must_be_in_real_allow_list():
    class Hub:
        ssh_opts = staticmethod(lambda: [])

    with pytest.raises(ValueError, match="unknown target"):
        sw.copy_models_from_hub(Hub, "/hub", "invented", ["qwen3:8b"],
                                {"raider": {"kind": "host"}})


def test_nas_targets_come_from_hosts_gpus_and_controller_inventory(tmp_path, monkeypatch):
    import fleet_settings

    class Gpu:
        state = {"medianet-vm": {"members": [{"name": "medianet4"}]}}

        def snapshot(self):
            return [{"name": "raider", "gpus": [{"index": 0, "memory_total_mb": 24576}]},
                    {"name": "medianet-vm", "gpus": []},
                    {"name": "10.0.0.8", "gpus": [{"index": 0}]}]

    monkeypatch.setattr(fleet_settings, "read_fleet_hosts",
                        lambda: [{"name": "raider"}, {"name": "offline-host"}, {"name": "10.0.0.9"}])
    app = FastAPI()
    sw.register(app, {"gpu": Gpu()}, None, tmp_path / "state.db", lambda request: None,
                fleet_state_fn=lambda: None, site_node_fn=lambda: "medianet-vm")
    rows = TestClient(app).get("/gpu/settings/nas/targets").json()["targets"]
    ids = {row["id"] for row in rows}
    assert ids == {"raider", "raider:g0", "offline-host", "medianet4"}
    assert next(row for row in rows if row["id"] == "medianet4")["via_controller"] is True


def test_guarded_read_endpoints_refuse_non_lan_requests(tmp_path):
    from fastapi.responses import JSONResponse

    def refuse(request):
        if request.headers.get("x-test-lan") != "yes":
            return JSONResponse({"ok": False, "error": "LAN only"}, status_code=403)

    app = FastAPI()
    sw.register(app, {"gpu": None}, None, tmp_path / "state.db", refuse)
    client = TestClient(app)
    for path in ("/gpu/settings/fs/list?path=/", "/gpu/settings/fs/disks",
                 "/gpu/settings/creds", "/gpu/settings/nas/targets",
                 "/gpu/settings/wizard", "/gpu/settings/models/overview",
                 "/gpu/settings/pins", "/gpu/settings/nas/jobs",
                 "/gpu/settings/nas/jobs/missing"):
        response = client.get(path)
        assert response.status_code == 403, path
        assert response.json()["error"] == "LAN only"


def test_pins_add_uncollected_gpu_index_is_400(tmp_path):
    class Gpu:
        def snapshot(self):
            return [{"name": "raider", "gpus": [{"index": "not collected", "memory_total_mb": 8192}],
                     "models": [{"name": "small", "size": 1_000_000_000}]}]

    app = FastAPI()
    sw.register(app, {"gpu": Gpu()}, None, tmp_path / "state.db", lambda request: None)
    response = TestClient(app).post(
        "/gpu/settings/pins", json={"host": "raider", "gpu": 0, "model": "small"}
    )
    assert response.status_code == 400
    assert response.json()["error"] == "GPU not collected"


def test_atomic_settings_backup_and_permissions(tmp_path, monkeypatch):
    monkeypatch.setattr(sw, "settings_path", lambda: str(tmp_path / "settings.json"))
    monkeypatch.setattr(sw, "allowed_roots", lambda: (str(tmp_path),))
    out = sw.save_settings({"models_root": str(tmp_path), "mount_disks": ["/dev/sdb1"]})
    assert out["models_root"] == str(tmp_path)
    sw.save_settings({"mount_disks": []})
    assert (tmp_path / "settings.json.bak").exists()
    assert os.stat(tmp_path / "settings.json").st_mode & 0o777 == 0o600
