import asyncio
import time
import sqlite3
from types import SimpleNamespace

import device_tests as dt
import fleet_store
import diagnostic_batches
from tests.test_client_errors import ScriptedHost, _run, ZED
from tests import inproc_front as F


CLOUD_MODELS = ["kimi-k3:cloud", "kimi-k3.1-pro:cloud", "kimi-k2.7:cloud", "glm-5.3:cloud",
                "glm-5.3-flash:cloud", "glm-5.2:cloud", "deepseek-v4.1-flash:cloud-ctx64k",
                "gpt-oss:120b-cloud"]


def test_inventory_and_tag_endpoints_exclude_cloud_models(monkeypatch, tmp_path):
    hosts = [{"name": "home", "url": "http://home.invalid", "is_self": True, "online": True,
              "model_inventory_source": "own_ollama", "model_inventory_status": "verified",
              "model_inventory_at": time.time(),
              "models": [{"name": "tiny", "size": 1}, {"name": CLOUD_MODELS[0]}]}]
    frame = {"supports_device_targeting": True, "nodes": [
        {"name": "pc", "node_id": "pc1", "online": True, "model_inventory_source": "own_ollama",
         "model_inventory_status": "verified", "model_inventory_at": time.time(),
         "_model_inventory_received_monotonic": time.monotonic(),
         "models": [{"name": CLOUD_MODELS[1], "size": 1}, {"name": CLOUD_MODELS[6]}]}]}
    data = dt.inventory(hosts, {"sites": []}, {})
    assert [m["name"] for m in data["devices"][0]["models"]] == ["tiny"]

    host = ScriptedHost(["tiny"] + CLOUD_MODELS)
    results, _ = _run(monkeypatch, tmp_path, host, [
        ("GET", "/api/tags", None), ("GET", "/v1/models", None)],
        local_tags=["tiny"] + CLOUD_MODELS)
    assert not any(name in results[0][2].decode() for name in CLOUD_MODELS)
    assert not any(name in results[1][2].decode() for name in CLOUD_MODELS)


def test_results_endpoint_excludes_historical_cloud_models(monkeypatch, tmp_path):
    host = ScriptedHost(["tiny"])
    async def scenario(client, state, db):
        r = await client.post("/gpu/test", json={"host": host.url, "model": "kimi-k3:cloud", "manual": True}, headers=ZED)
        assert r.status_code == 200
        payload = r.json()
        assert payload["error"]["code"] == "not_applicable" and payload["status"] == "skipped"
        latest = (await client.get("/gpu/tests/latest")).json()["results"]
        assert not any(r.get("model", "").find("cloud") >= 0 for r in latest)
        return []
    app, state, db = F.build(monkeypatch, tmp_path, [{"name": "home", "url": host.url, "slots": 2}])
    async def go():
        await F.start(app, state, wait_for=("home",))
        try:
            async with F.client(app) as client:
                return await scenario(client, state, db)
        finally:
            await F.stop(state)
    asyncio.run(go())


def test_direct_device_tests_run_cloud_models_are_skipped():
    hosts = [{"name": "home", "url": "http://home.invalid", "is_self": True, "online": True,
              "model_inventory_source": "own_ollama", "model_inventory_status": "verified",
              "model_inventory_at": time.time(), "models": [{"name": "tiny", "size": 1}]}]
    data = dt.inventory(hosts, {"sites": []}, {})
    for model in CLOUD_MODELS:
        out = asyncio.run(dt.run({"device": "server:home", "model": model, "manual": True}, data, hosts, None, ""))
        assert out["error"]["code"] == "not_applicable"
        assert out["status"] == "skipped"


def test_save_test_uses_int_flags_and_skips_not_applicable(tmp_path):
    store = fleet_store.FleetStore(str(tmp_path / "fleet.db"))
    captured = []
    orig_insert = store.insert
    def spy_insert(table, values):
        captured.append((table, dict(values)))
        return orig_insert(table, values)
    store.insert = spy_insert
    try:
        out = {"ok": False, "actual": {"device": "d", "confirmed": True},
               "error": {"code": "not_applicable", "message": "cloud"}}
        store.save_test({"device": "d", "model": "tiny", "manual": True}, out)
        assert out["status"] == "skipped"
        assert captured and captured[0][0] == "test_runs"
        vals = captured[0][1]
        assert type(vals["confirmed"]) is int and vals["confirmed"] == 1
        assert type(vals["manual"]) is int and vals["manual"] == 1
        assert not any(type(v) is bool for v in vals.values())
        row = dict(store.db.execute("SELECT confirmed, manual, error_code FROM test_runs").fetchone())
        assert type(row["confirmed"]) is int and type(row["manual"]) is int
        assert row["error_code"] == "not_applicable"
    finally:
        store.close()


def test_gpu_test_unexpected_exception_returns_internal_error_json(monkeypatch, tmp_path):
    monkeypatch.setattr(dt, "prompt_body", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    host = ScriptedHost(["tiny"])
    app, state, db = F.build(monkeypatch, tmp_path, [{"name": "home", "url": host.url, "slots": 2}])
    async def go():
        await F.start(app, state, wait_for=("home",))
        try:
            async with F.client(app) as client:
                return await client.post("/gpu/test", json={"device": "server:home", "model": "tiny"}, headers=ZED)
        finally:
            await F.stop(state)
    try:
        r = asyncio.run(go())
    finally:
        host.close()
    assert r.status_code == 500
    assert r.headers["content-type"].startswith("application/json")
    assert r.json()["ok"] is False and r.json()["error"]["code"] == "internal_error"


def test_diagnostic_batches_marks_not_applicable_skipped(tmp_path):
    store = fleet_store.FleetStore(str(tmp_path / "fleet.db"))
    async def execute(p, admit=None):
        if p.get("model") == "ok_model":
            return {"ok": True, "response": "OK"}
        return {"ok": False, "error": {"code": "not_applicable", "message": "cloud"}}
    devices = [{"id": "d", "kind": "pc", "machine_id": "m", "host_label": "D", "controller": None}]
    batches = diagnostic_batches.DiagnosticBatches(store, execute)
    async def go():
        state = batches.start({"targets": [{"device": "d", "model": "tiny"}, {"device": "d", "model": "ok_model"}]}, {"devices": devices})
        await batches.run(state)
        return state
    state = asyncio.run(go())
    assert state["rows"][0]["status"] == "skipped"
    assert state["rows"][1]["status"] == "ok"
    store.close()


def test_dashboard_cloud_filters_safe_json_and_legend():
    source = open("dashboard_page.py", encoding="utf-8").read()
    assert "function isCloudModelName" in source
    assert "!isCloudModelName(m.name)" in source
    assert "JSON.parse(await r.text())" in source
    assert "Server returned HTTP '+r.status+' (non-JSON response)" in source
    assert ".t-where .t-note" in source
    legend_pos = source.index('<div class="fl-legend"')
    stage_pos = source.index('<div id="fl-stage"')
    tray_pos = source.index('<section id="fl-traysec"')
    ticker_pos = source.index('<section class="fl-ticker"')
    assert legend_pos < stage_pos < tray_pos < ticker_pos
    assert '<span class="bk xs bk-wait">' not in source
