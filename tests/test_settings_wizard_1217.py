import json
import os
import subprocess
import sys
from types import SimpleNamespace

import pytest
from pathlib import Path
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


def test_credential_targets_group_gpus_by_machine_and_keep_store_hosts(tmp_path, monkeypatch):
    import fleet_settings

    rows = [
        {"name": "raider", "url": "http://192.168.1.11:11434"},
        {"name": "vulcan-g0", "url": "http://192.168.1.12:11444"},
        {"name": "vulcan-g1", "url": "http://192.168.1.12:11445"},
        {"name": "sonic", "url": "http://192.168.1.68:11435"},
    ]
    monkeypatch.setattr(fleet_settings, "read_fleet_hosts", lambda: rows)
    assert sw.credential_targets() == ["nas", "raider", "sonic", "vulcan"]
    assert sw.storage_targets() == ["raider", "sonic", "vulcan-g0", "vulcan-g1"]
    assert sw.credential_hosts() == {"nas": "nas", "raider": "192.168.1.11", "sonic": "192.168.1.68", "vulcan": "192.168.1.12"}


def test_vulcan_uses_one_ip_and_reuses_a_saved_password(tmp_path, monkeypatch):
    import fleet_settings

    rows = [
        {"name": "vulcan-g0", "url": "http://192.168.1.12:11444"},
        {"name": "vulcan-g1", "url": "http://192.168.1.12:11445"},
    ]
    monkeypatch.setattr(fleet_settings, "read_fleet_hosts", lambda: rows)
    monkeypatch.setattr(sw, "credentials_path", lambda: str(tmp_path / "credentials.json"))
    sw._atomic_json(sw.credentials_path(), {
        "vulcan-g0": {"username": "fleet", "password": "saved-secret", "method": "ssh"},
    }, 0o600)
    calls = []

    def runner(argv, **kwargs):
        calls.append((argv, kwargs))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    out = sw.test_credential("vulcan", "fleet", None, use_stored=True, runner=runner,
                             which=lambda name: "/usr/bin/sshpass" if name == "sshpass" else None)
    assert out["ok"] is True and out["target"] == "vulcan"
    assert calls[0][0][-2:] == ["fleet@192.168.1.12", "true"]
    assert calls[0][1]["env"]["SSHPASS"] == "saved-secret"
    public = sw.public_credentials()["vulcan"]
    assert public["username"] == "fleet" and public["has_password"] is True


def test_saving_grouped_credentials_migrates_legacy_gpu_keys(tmp_path, monkeypatch):
    import fleet_settings

    rows = [
        {"name": "vulcan-g0", "url": "http://192.168.1.12:11444"},
        {"name": "vulcan-g1", "url": "http://192.168.1.12:11445"},
    ]
    monkeypatch.setattr(fleet_settings, "read_fleet_hosts", lambda: rows)
    monkeypatch.setattr(sw, "credentials_path", lambda: str(tmp_path / "credentials.json"))
    sw._atomic_json(sw.credentials_path(), {
        "vulcan-g0": {"username": "old", "password": "old-secret", "method": "ssh"},
        "vulcan-g1": {"username": "old", "password": "old-secret", "method": "ssh"},
    }, 0o600)
    saved = sw.save_credential("vulcan", "fleet", None)
    assert saved["username"] == "fleet" and saved["has_password"] is True
    raw = sw._read_json(sw.credentials_path(), {})
    assert set(raw) == {"vulcan"} and raw["vulcan"]["password"] == "old-secret"


def test_creds_test_route_forwards_saved_password_opt_in(tmp_path, monkeypatch):
    captured = {}

    def fake_test(target, username, password, method="ssh", use_stored=False):
        captured.update(target=target, username=username, password=password,
                        method=method, use_stored=use_stored)
        return {"ok": True, "target": target, "method": method, "detail": "connected"}

    monkeypatch.setattr(sw, "test_credential", fake_test)
    app = FastAPI()
    sw.register(app, {"gpu": None}, None, tmp_path / "state.db", lambda request: None)
    response = TestClient(app).post("/gpu/settings/creds/test", json={
        "target": "vulcan", "username": "fleet", "method": "ssh", "use_stored": True,
    })
    assert response.status_code == 200 and response.json()["ok"] is True
    assert captured == {"target": "vulcan", "username": "fleet", "password": None,
                        "method": "ssh", "use_stored": True}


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
    assert ids == {"raider", "raider:g0", "offline-host"}
    assert "medianet4" not in ids


def test_get_endpoints_use_the_read_guard(tmp_path):
    from fastapi.responses import JSONResponse

    def write_refuse(request):
        return JSONResponse({"ok": False, "error": "write guard was used"}, status_code=403)

    app = FastAPI()
    sw.register(app, {"gpu": None}, None, tmp_path / "state.db", write_refuse,
                read_refuse=lambda request: None)
    client = TestClient(app)
    for path in ("/gpu/settings/models/overview", "/gpu/settings/pins",
                 "/gpu/settings/nas/jobs", "/gpu/settings/jobs/live",
                 "/gpu/settings/gpu-models", "/gpu/settings/nas/autoupdate",
                 "/gpu/settings/gpu-defaults", "/gpu/settings/creds"):
        response = client.get(path)
        assert response.status_code == 200, (path, response.text)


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


def test_jobs_live_endpoint_returns_real_fields_and_lan_guard(tmp_path):
    from fastapi.responses import JSONResponse

    def refuse(request):
        if request.headers.get("x-test-lan") != "yes":
            return JSONResponse({"ok": False, "error": "LAN only"}, status_code=403)

    app = FastAPI()
    sw.register(app, {"gpu": None}, None, tmp_path / "state.db", refuse)
    client = TestClient(app)

    denied = client.get("/gpu/settings/jobs/live")
    assert denied.status_code == 403
    assert denied.json()["error"] == "LAN only"

    ok = client.get("/gpu/settings/jobs/live", headers={"x-test-lan": "yes"})
    assert ok.status_code == 200
    body = ok.json()
    assert "jobs" in body and isinstance(body["jobs"], list)
    assert body["active_count"] == 0

    # create a job via direct DB usage to verify fields
    import fleet_nas_jobs as nas
    jobs = nas.Jobs(tmp_path / "state.db")
    j = jobs.create("push", "raider", ["qwen3:8b"])
    jobs.append_log(j["id"], "hello")
    body2 = client.get("/gpu/settings/jobs/live", headers={"x-test-lan": "yes"}).json()
    assert body2["active_count"] == 1
    got = body2["jobs"][0]
    for k in ("id", "kind", "state", "progress", "elapsed_s", "progress_reported", "log_tail"):
        assert k in got
    assert got["progress_reported"] is False
    assert got["elapsed_s"] >= 0
    assert any("hello" in x["line"] for x in got["log_tail"])


def test_gpu_models_bulk_enable_disable_validates_and_lan_guard(tmp_path):
    from fastapi.responses import JSONResponse

    def refuse(request):
        if request.headers.get("x-test-lan") != "yes":
            return JSONResponse({"ok": False, "error": "LAN only"}, status_code=403)

    app = FastAPI()
    sw.register(app, {"gpu": None}, None, tmp_path / "state.db", refuse)
    client = TestClient(app)
    headers = {"x-test-lan": "yes"}

    denied = client.post("/gpu/settings/gpu-models/bulk", json={"host": "raider", "gpu": 0, "action": "enable_fitting", "models": ["qwen3:8b"]})
    assert denied.status_code == 403

    # validation
    bad = client.post("/gpu/settings/gpu-models/bulk", headers=headers, json={"host": "", "gpu": 0, "action": "enable_fitting", "models": ["qwen3:8b"]})
    assert bad.status_code == 400
    bad2 = client.post("/gpu/settings/gpu-models/bulk", headers=headers, json={"host": "raider", "gpu": 0, "action": "nope", "models": ["qwen3:8b"]})
    assert bad2.status_code == 400
    bad3 = client.post("/gpu/settings/gpu-models/bulk", headers=headers, json={"host": "raider", "gpu": 0, "action": "enable_fitting", "models": ["bad;name"]})
    assert bad3.status_code == 400
    bad4 = client.post("/gpu/settings/gpu-models/bulk", headers=headers, json={"host": "raider", "gpu": -1, "action": "enable_fitting", "models": ["qwen3:8b"]})
    assert bad4.status_code == 400

    ok = client.post("/gpu/settings/gpu-models/bulk", headers=headers, json={"host": "raider", "gpu": 0, "action": "enable_fitting", "models": ["qwen3:8b", "llama3:8b"]})
    assert ok.status_code == 200
    body = ok.json()
    assert body["ok"] is True and body["updated"] == 2
    toggles = { (t["host"], t["gpu"], t["model"]): t["enabled"] for t in body["toggles"] }
    assert toggles[("raider", 0, "qwen3:8b")] is True
    assert toggles[("raider", 0, "llama3:8b")] is True

    off = client.post("/gpu/settings/gpu-models/bulk", headers=headers, json={"host": "raider", "gpu": 0, "action": "disable_all", "models": ["qwen3:8b", "llama3:8b"]})
    assert off.status_code == 200
    body2 = off.json()
    assert body2["updated"] == 2
    toggles2 = { (t["host"], t["gpu"], t["model"]): t["enabled"] for t in body2["toggles"] }
    assert toggles2[("raider", 0, "qwen3:8b")] is False
    assert toggles2[("raider", 0, "llama3:8b")] is False


def test_settings_html_has_live_progress_and_bulk_buttons_and_no_text_inputs():
    # Rendered Settings HTML & JS should keep zero text/textarea/number inputs and include new controls.
    src = open('dashboard_page.py', encoding='utf-8').read()
    # Scope to settings-related section heuristically by checking required markers exist.
    assert 'id="sw-live-jobs"' in src
    assert 'data-sw="gpu-bulk-enable"' in src
    assert 'storage_targets' in src and "d.use_stored=(a==='sw-cred-test')" in src
    assert 'model_stores' in src and 'swModelWorkflow()' in src and 'swModelPolicySummary()' in src
    assert 'credential_hosts' in src and 'data-cred-result' in src
    assert 'class="sw-disk sw-switch"' in src and 'class="sw-nas-model sw-switch"' in src
    settings_js = src[src.index("function swHostConnections"):src.index("/* ---------- nodes:", src.index("function swHostConnections"))]
    checkbox_tags = [tag for tag in __import__("re").findall(r'<input\b[^>]*\btype="checkbox"[^>]*>', settings_js)]
    assert checkbox_tags and all("sw-switch" in tag for tag in checkbox_tags)
    switch_tags = __import__("re").findall(r'<[^>]+class="[^"]*sw-switch[^"]*"[^>]*>', settings_js)
    assert switch_tags and all(tag.startswith("<input") for tag in switch_tags)
    assert 'data-sw="gpu-bulk-disable"' in src
    assert "/gpu/settings/jobs/live" in src
    assert "/gpu/models/jobs" in src

    # Extract the settings tab block roughly (from settings tab marker to end of renderSettings block vicinity not trivial);
    # enforce the zero-input rule on settings-rendering JS/HTML literals by scanning lines that are in the settings functions.
    start = src.find("/* ---------- fleet settings ---------- */")
    end = src.find("/* ---------- nodes: servers -> workers ---------- */")
    assert start != -1 and end != -1 and end > start
    block = src[start:end]
    lower = block.lower()
    assert '<input type="text"' not in lower
    assert '<textarea' not in lower
    assert '<input type="number"' not in lower
    # also ensure no number/text input creation patterns
    assert 'type="number"' not in block
    assert "type='number'" not in block
    assert 'type="text"' not in block
    assert "type='text'" not in block
    assert '<textarea' not in lower


def test_atomic_settings_backup_and_permissions(tmp_path, monkeypatch):
    monkeypatch.setattr(sw, "settings_path", lambda: str(tmp_path / "settings.json"))
    monkeypatch.setattr(sw, "allowed_roots", lambda: (str(tmp_path),))
    out = sw.save_settings({"models_root": str(tmp_path), "mount_disks": ["/dev/sdb1"]})
    assert out["models_root"] == str(tmp_path)
    sw.save_settings({"mount_disks": []})
    assert (tmp_path / "settings.json.bak").exists()
    assert os.stat(tmp_path / "settings.json").st_mode & 0o777 == 0o600


def test_classify_model_source():
    cases = {
        "strata:latest": {"source_kind": "strata", "source_label": "Strata", "is_cloud": False},
        "strata": {"source_kind": "strata", "source_label": "Strata", "is_cloud": False},
        "hf.co/unsloth/Qwen3-8B-GGUF:UD-Q4_K_XL": {"source_kind": "unsloth", "source_label": "Unsloth", "is_cloud": False},
        "unsloth/gemma4:12b": {"source_kind": "unsloth", "source_label": "Unsloth", "is_cloud": False},
        "qwen3:8b": {"source_kind": "ollama", "source_label": "Ollama", "is_cloud": False},
        "deepseek-v4.1-flash:cloud-ctx64k": {"source_kind": "ollama", "source_label": "Ollama", "is_cloud": True},
        "legacy/glm-4.7-flash:latest": {"source_kind": "ollama", "source_label": "Ollama", "is_cloud": False},
    }
    for name, expected in cases.items():
        assert sw.classify_model_source(name) == expected, name


def test_gpu_model_toggles_persist_validate_and_guard(tmp_path):
    from fastapi.responses import JSONResponse

    def refuse(request):
        if request.headers.get("x-test-lan") != "yes":
            return JSONResponse({"ok": False, "error": "LAN only"}, status_code=403)

    app = FastAPI()
    sw.register(app, {"gpu": None}, None, tmp_path / "state.db", refuse)
    client = TestClient(app)
    headers = {"x-test-lan": "yes"}

    # guard
    assert client.get("/gpu/settings/gpu-models").status_code == 403
    assert client.post(
        "/gpu/settings/gpu-models/toggle",
        json={"host": "raider", "gpu": 0, "model": "qwen3:8b", "enabled": True},
    ).status_code == 403

    # empty
    out = client.get("/gpu/settings/gpu-models", headers=headers)
    assert out.status_code == 200
    assert out.json()["toggles"] == []

    # validate
    bad_host = client.post("/gpu/settings/gpu-models/toggle", headers=headers,
                           json={"host": "", "gpu": 0, "model": "qwen3:8b", "enabled": True})
    assert bad_host.status_code == 400
    bad_gpu = client.post("/gpu/settings/gpu-models/toggle", headers=headers,
                          json={"host": "raider", "gpu": -1, "model": "qwen3:8b", "enabled": True})
    assert bad_gpu.status_code == 400
    bad_model = client.post("/gpu/settings/gpu-models/toggle", headers=headers,
                            json={"host": "raider", "gpu": 0, "model": "bad;name", "enabled": True})
    assert bad_model.status_code == 400
    bad_enabled = client.post("/gpu/settings/gpu-models/toggle", headers=headers,
                              json={"host": "raider", "gpu": 0, "model": "qwen3:8b", "enabled": "yes"})
    assert bad_enabled.status_code == 400

    # persist
    ok = client.post("/gpu/settings/gpu-models/toggle", headers=headers,
                     json={"host": "raider", "gpu": 0, "model": "qwen3:8b", "enabled": False})
    assert ok.status_code == 200
    body = ok.json()
    assert body["ok"] is True
    toggle = body["toggle"]
    assert toggle["host"] == "raider"
    assert toggle["gpu"] == 0
    assert toggle["model"] == "qwen3:8b"
    assert toggle["enabled"] is False
    assert isinstance(toggle["updated_at"], float)

    listed = client.get("/gpu/settings/gpu-models", headers=headers).json()["toggles"]
    assert len(listed) == 1
    assert listed[0]["host"] == "raider"
    assert listed[0]["gpu"] == 0
    assert listed[0]["model"] == "qwen3:8b"
    assert listed[0]["enabled"] is False


def test_nas_autoupdate_persist_validate_guard_and_due(tmp_path):
    import sqlite3
    import time as _time

    from fastapi.responses import JSONResponse

    def refuse(request):
        if request.headers.get("x-test-lan") != "yes":
            return JSONResponse({"ok": False, "error": "LAN only"}, status_code=403)

    app = FastAPI()
    sw.register(app, {"gpu": None}, None, tmp_path / "state.db", refuse)
    client = TestClient(app)
    headers = {"x-test-lan": "yes"}

    # guard
    assert client.get("/gpu/settings/nas/autoupdate").status_code == 403
    assert client.post(
        "/gpu/settings/nas/autoupdate",
        json={"enabled": True, "interval": "24h", "auto_push": False},
    ).status_code == 403

    # defaults
    out = client.get("/gpu/settings/nas/autoupdate", headers=headers)
    assert out.status_code == 200
    body = out.json()
    assert body["enabled"] is False
    assert body["interval"] == "24h"
    assert body["auto_push"] is False
    assert body["last_run_at"] == "never"
    assert body["last_status"] == "not collected"

    # invalid interval
    bad = client.post("/gpu/settings/nas/autoupdate", headers=headers,
                      json={"enabled": True, "interval": "banana", "auto_push": False})
    assert bad.status_code == 400

    # persist
    ok = client.post("/gpu/settings/nas/autoupdate", headers=headers,
                     json={"enabled": True, "interval": "6h", "auto_push": True})
    assert ok.status_code == 200
    saved = ok.json()
    assert saved["ok"] is True
    cfg = saved["autoupdate"]
    assert cfg["enabled"] is True
    assert cfg["interval"] == "6h"
    assert cfg["auto_push"] is True
    assert isinstance(cfg["next_run_at"], float)

    got = client.get("/gpu/settings/nas/autoupdate", headers=headers).json()
    assert got["enabled"] is True
    assert got["interval"] == "6h"
    assert got["auto_push"] is True

    # run_due_nas_autoupdate
    class FakeJobs:
        def __init__(self):
            self.created = []

        def create(self, kind, runner=None):
            self.created.append((kind, runner))
            return {"id": "job-1", "kind": kind}

    jobs = FakeJobs()
    db = tmp_path / "state.db"
    # not due yet (next_run_at is in the future)
    assert sw.run_due_nas_autoupdate(db, jobs, runner=lambda: None, now=0) is None

    # force due
    with sqlite3.connect(str(db)) as c:
        c.execute("UPDATE nas_autoupdate_config SET next_run_at=? WHERE id=1", (_time.time() - 10,))
    job = sw.run_due_nas_autoupdate(db, jobs, runner=lambda: "ok", now=_time.time())
    assert job == {"id": "job-1", "kind": "update"}
    assert len(jobs.created) == 1
    assert jobs.created[0][0] == "update"

    after = sw.get_nas_autoupdate(db)
    assert after["last_status"] == "queued"
    assert len(after["recent_runs"]) == 1
    assert after["recent_runs"][0]["status"] == "queued"
    assert after["recent_runs"][0]["job_id"] == "job-1"


def test_build_models_overview_includes_source_metadata_and_counts():
    devices = [
        {
            "id": "raider",
            "gpus": [{"index": 0, "name": "RTX 4090", "memory_total_mb": 24576, "memory_used_mb": 1024}],
            "models": [
                {"name": "strata:latest", "size": 4_000_000_000},
                {"name": "hf.co/unsloth/Qwen3-8B-GGUF:UD-Q4_K_XL", "size": 5_000_000_000},
                {"name": "qwen3:8b", "size": 8_000_000_000},
                {"name": "deepseek-v4.1-flash:cloud-ctx64k", "size": 1},
            ],
            "loaded_models": [{"name": "qwen3:8b", "size": 1, "size_vram": 2}],
            "model_inventory_source": "ollama",
            "model_inventory_at": 123.0,
        }
    ]
    out = sw.build_models_overview(devices, strata={"ok": True})
    assert out["source"] == "fleet telemetry"
    assert out["source_counts"] == {"strata": 1, "ollama": 2, "unsloth": 1}

    catalog = {m["name"]: m for m in out["catalog_models"]}
    assert set(catalog) == {
        "strata:latest",
        "hf.co/unsloth/Qwen3-8B-GGUF:UD-Q4_K_XL",
        "qwen3:8b",
        "deepseek-v4.1-flash:cloud-ctx64k",
    }
    assert catalog["strata:latest"]["source_kind"] == "strata"
    assert catalog["hf.co/unsloth/Qwen3-8B-GGUF:UD-Q4_K_XL"]["source_kind"] == "unsloth"
    assert catalog["deepseek-v4.1-flash:cloud-ctx64k"]["is_cloud"] is True

    dev = out["devices"][0]
    assert dev["device"] == "raider"
    assert dev["source"] == "ollama"
    assert dev["observed_at"] == 123.0
    by_name = {m["name"]: m for m in dev["installed_models"]}
    assert by_name["strata:latest"]["source_kind"] == "strata"
    assert by_name["strata:latest"]["source_label"] == "Strata"
    assert by_name["strata:latest"]["is_cloud"] is False
    assert by_name["strata:latest"]["installed"] is True
    assert by_name["hf.co/unsloth/Qwen3-8B-GGUF:UD-Q4_K_XL"]["source_kind"] == "unsloth"
    assert by_name["deepseek-v4.1-flash:cloud-ctx64k"]["is_cloud"] is True
    assert by_name["qwen3:8b"]["fit"] is True
    assert by_name["qwen3:8b"]["fit_reason"] == "fits fully in measured VRAM"
    assert out["strata_front"] == {"ok": True}


def test_hub_manifest_paths_become_model_refs():
    root = "/mnt/user/AIModels/ollama/manifests"
    assert sw.hub_ref_from_manifest_path(root, root + "/registry.ollama.ai/library/qwen3/14b") == "qwen3:14b"
    assert sw.hub_ref_from_manifest_path(root, root + "/hf.co/unsloth/Qwen3-8B-GGUF/UD-Q4_K_XL") == "hf.co/unsloth/Qwen3-8B-GGUF:UD-Q4_K_XL"
    assert sw.hub_ref_from_manifest_path(root, "/other/qwen3/14b") is None
    assert sw.hub_ref_from_manifest_path(root, root + "/bad") is None


def test_host_model_roots_persist_and_override_environment(tmp_path, monkeypatch):
    monkeypatch.setattr(sw, "settings_path", lambda: str(tmp_path / "settings.json"))
    monkeypatch.setenv("FLEET_MODEL_STORES", "raider=/old/raider;sonic=/old/sonic")
    out = sw.save_settings({"host_model_roots": {"raider": "/mnt/models", "sonic": "/media/models/"}})
    assert out["host_model_roots"] == {"raider": "/mnt/models", "sonic": "/media/models"}
    assert sw.configured_model_stores() == {"raider": "/mnt/models", "sonic": "/media/models"}
    with pytest.raises(ValueError, match="invalid model-store path"):
        sw.save_settings({"host_model_roots": {"raider": "relative"}})
    with pytest.raises(ValueError, match="invalid host"):
        sw.save_settings({"host_model_roots": {"bad host": "/mnt/models"}})
    with pytest.raises(ValueError, match="invalid model-store path"):
        sw.save_settings({"host_model_roots": {"raider": "/dev/sda"}})


def test_wizard_route_exposes_effective_model_store_paths(tmp_path, monkeypatch):
    monkeypatch.setattr(sw, "settings_path", lambda: str(tmp_path / "settings.json"))
    monkeypatch.delenv("FLEET_MODEL_STORES", raising=False)
    roots = {
        "raider": "/media/hazemhagrass/New Volume/llm-models",
        "sonic": "/mnt/drive1/llm-models",
        "vulcan-g0": "/media/hazemhagrass/Master/AI/ollama",
        "vulcan-g1": "/media/hazemhagrass/Master/AI/ollama",
    }
    sw.save_settings({"host_model_roots": roots})
    app = FastAPI()
    sw.register(app, {"gpu": None}, None, tmp_path / "state.db", lambda request: None)
    body = TestClient(app).get("/gpu/settings/wizard").json()
    assert body["model_stores"] == roots


def test_nas_catalog_route_reports_manifest_inventory(tmp_path, monkeypatch):
    monkeypatch.setattr(sw, "configured_hub_spec", lambda: "root@nas:/models")
    monkeypatch.setattr(sw, "list_hub_models", lambda spec: ["qwen3:14b", "hf.co/unsloth/Test:Q4"])
    app = FastAPI()
    sw.register(app, {"gpu": None}, None, tmp_path / "state.db", lambda request: None)
    body = TestClient(app).get("/gpu/settings/nas/catalog").json()
    assert body == {"configured": True, "hub": "root@nas:/models",
                    "models": ["qwen3:14b", "hf.co/unsloth/Test:Q4"], "error": None}


def test_nas_update_rejects_duplicate_active_job(tmp_path, monkeypatch):
    monkeypatch.setattr(sw, "configured_hub_spec", lambda: "root@nas:/models")
    app = FastAPI()
    db = tmp_path / "state.db"
    sw.register(app, {"gpu": None}, None, db, lambda request: None)
    import fleet_nas_jobs as nas
    active = nas.Jobs(db).create("update")
    response = TestClient(app).post("/gpu/settings/nas/update", json={})
    assert response.status_code == 409
    assert response.json()["job"]["id"] == active["id"]
    assert "already running" in response.json()["error"]


def test_single_page_settings_exposes_host_access_storage_and_nas_models():
    src = open(Path(__file__).resolve().parent.parent / "dashboard_page.py", encoding="utf-8").read()
    for marker in ("sw-host-card", "swq-cred-user", "sw-cred-test", "sw-cred-save",
                   "swq-host-root", "sw-save-roots", "host_model_roots",
                   "/gpu/settings/nas/catalog", "Shared NAS models",
                   "Auto-set all recommended", "Show all fleet models",
                   "Apply fit models to PC", "sw-save-toast", "swRunSave"):
        assert marker in src, marker
    nas = src[src.index("function swNasSimple()"):src.index("function renderSettings()")]
    assert "const w=((SW.wizard||{}).settings)||{}" in nas
    assert "swLivePanel()" in nas
    assert "jobs.slice(0,6).map(swJobRow)" not in nas
    assert "section.outerHTML=swNasSimple()" in src
    assert "setHTML(section,swNasSimple())" not in src
    render = src[src.index("function renderSettings()"):src.index("async function swPost(")]
    assert "setHTML($('#setlist'),swNasSimple()+swHostConnections()" in render
    assert "swLivePanel()+swHostConnections()" not in render
    assert "data-jump=\"0\"" in render and "data-jump=\"3\"" in render
    assert "Active. Heartbeat and Ollama output stream below." in src
    wizard = open(Path(__file__).resolve().parent.parent / "fleet_settings_wizard.py", encoding="utf-8").read()
    assert "medianet-models.txt" in wizard and "medianet_refs + fleet_refs" in wizard
    assert "FLEET_MODEL_SEED_STORES" in wizard
    assert "_connection_host(_machine_name(host))" in wizard
    assert "address in local_addresses" in wizard and "source = path" in wizard
def test_bulk_apply_fitting_changes_real_machine_policy(tmp_path, monkeypatch):
    import json
    monkeypatch.setenv("FLEET_STATE_DIR", str(tmp_path / "fleet-state"))

    class Gpu:
        state = {}

        def snapshot(self):
            return [{
                "name": "edge",
                "gpus": [{"index": 0, "name": "GPU", "memory_total_mb": 8192}],
                "models": [{"name": "small:latest", "size": 1_000_000_000},
                           {"name": "large:latest", "size": 7_000_000_000}],
            }]

    app = FastAPI()
    sw.register(app, {"gpu": Gpu()}, None, tmp_path / "state.db", lambda request: None)
    response = TestClient(app).post("/gpu/settings/gpu-models/bulk", json={
        "host": "edge", "gpu": 0, "action": "apply_fitting",
    })
    assert response.status_code == 200, response.text
    assert response.json()["scope"] == "machine_policy"
    import host_models
    policy = json.loads(open(host_models.writable_path("host-models.json"), encoding="utf-8").read())
    assert "large:latest" in policy["machines"]["edge"]["disable"]
    assert "small:latest" not in policy["machines"]["edge"]["disable"]


def test_medianet_fit_application_uses_shared_group_not_pc_store(tmp_path, monkeypatch):
    monkeypatch.setenv("FLEET_STATE_DIR", str(tmp_path / "fleet-state"))
    queued = []

    class FleetState:
        def queue_command(self, node, op, args, ttl, **kwargs):
            queued.append((node, op, args, ttl, kwargs))
            return {"id": f"cmd-{len(queued)}"}

    class Gpu:
        state = {"medianet-vm": {"members": [{"name": "medianet4"}]}}

        def snapshot(self):
            return [{
                "name": "medianet-vm",
                "gpus": [{"index": 0, "name": "medianet4: NVIDIA GeForce GTX 1650", "memory_total_mb": 4096}],
                "models": [{"name": "small:latest", "size": 500_000_000},
                           {"name": "large:latest", "size": 3_500_000_000}],
            }]

    async def matrix():
        return {"_cols": [
            {"kind": "cafe", "id": "cafe-1660", "group": "1660", "node": "medianet-vm", "pcs": "medianet1-5"},
            {"kind": "cafe_pc", "pc": "medianet4", "group": "1660", "node": "medianet-vm", "own": False},
        ]}

    app = FastAPI()
    sw.register(app, {"gpu": Gpu()}, None, tmp_path / "state.db", lambda request: None,
                matrix_fn=matrix, fleet_state_fn=lambda: FleetState(), site_node_fn=lambda: "medianet-vm")
    response = TestClient(app).post("/gpu/settings/gpu-models/bulk", json={
        "host": "medianet-vm", "gpu": 0, "action": "apply_fitting",
    })
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["scope"] == "shared_group" and body["group"] == "1660"
    assert queued and all(command[2]["profile"] == "1660" for command in queued)
    assert all(command[2]["profile"] != "pc-medianet4" for command in queued)
    assert {command[2]["action"] for command in queued} == {"remove"}
    assert [command[2]["model"] for command in queued] == ["large:latest"]
