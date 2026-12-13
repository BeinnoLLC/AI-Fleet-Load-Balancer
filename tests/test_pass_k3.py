import asyncio
import json
import sqlite3
import subprocess
import time

import httpx

from dashboard_api import DashboardData, route_event
from dashboard_page import DASHBOARD_HTML
from event_log import EventLog


def test_routing_lifecycle_and_live_snapshot(tmp_path):
    log = EventLog(str(tmp_path / "events.db"))
    queued = time.time() - 1
    started = queued + 0.4
    route_event(log, "req-1", "qwen3:0.6b", "queued", queued_at=queued)
    route_event(log, "req-1", "qwen3:0.6b", "routed", queued_at=queued,
                device="server:a", gpu_index=2)
    route_event(log, "req-1", "qwen3:0.6b", "started", queued_at=queued,
                started_at=started, device="server:a", gpu_index=2)
    data = DashboardData(log.db_path)
    active = data.routing_live(4)["active"][0]
    assert active["request_id"] == "req-1"
    assert active["wait_ms"] == 400
    assert active["gpu_index"] == 2
    route_event(log, "req-1", "qwen3:0.6b", "finished", queued_at=queued,
                started_at=started, device="server:b", gpu_index=1,
                fallback_from="server:a")
    result = data.routing_live(4)
    assert result["queued"] == result["active"] == []
    assert result["slots_total"] == 4
    assert result["recent"][0]["fallback_from"] == "server:a"
    assert result["recent"][0]["latency_ms"] >= 0
    assert [item["state"] for item in result["transitions"][:4]] == ["finished", "started", "routed", "queued"]
    log.close()


def test_live_transition_buffer_is_bounded(tmp_path):
    log = EventLog(str(tmp_path / "events.db"))
    for n in range(450):
        route_event(log, f"req-{n}", "m", "finished", device="server:a")
    data = DashboardData(log.db_path).routing_live()
    assert len(data["transitions"]) == 400
    assert data["transitions"][0]["request_id"] == "req-449"
    log.close()


def test_live_error_keeps_failed_device_and_gpu(tmp_path):
    log = EventLog(str(tmp_path / "events.db"))
    route_event(log, "failed-1", "m", "error", device="server:bad", gpu_index=1,
                queued_at=time.time() - 0.2, started_at=time.time() - 0.1)
    row = DashboardData(log.db_path).routing_live()["recent"][0]
    assert row["state"] == "error"
    assert row["device"] == "server:bad" and row["gpu_index"] == 1
    assert row["wait_ms"] >= 0 and row["latency_ms"] >= 0
    log.close()


def test_events_history_filters_and_pagination(tmp_path):
    log = EventLog(str(tmp_path / "events.db"))
    route_event(log, "req-1", "m", "finished", device="server:a", gpu_index=0,
                fallback_from="server:b", started_at=time.time() - 0.2)
    log.log("test", model="n", why=json.dumps({"actual": {"device": "server:c", "gpu": 1}}), status=200)
    data = DashboardData(log.db_path)
    assert data.events_history(event_type="fallback")["total"] == 1
    assert data.events_history(device="server:c", gpu="1")["total"] == 1
    assert data.events_history(model="m", limit=1)["events"][0]["model"] == "m"
    assert data.events_history(limit=1, page=2)["pages"] == 2
    log.close()


def test_k3_markup_and_gpu_short_name():
    for marker in ('id="ev-drawer-toggle"', 'id="ev-drawer" inert aria-hidden="true"',
                   'id="lb-queue"', 'id="lb-workers"', 'id="rt-wait"', 'data-tab="events"',
                   'data-model-row=', 'gpu-name', '/gpu/routing/live'):
        assert marker in DASHBOARD_HTML
    script = DASHBOARD_HTML.split("<script>")[-1].split("</script>")[0]
    helper = script[script.index("function shortGpuName"):script.index("function stateText")]
    code = helper + "\nconsole.log(shortGpuName('NVIDIA GeForce RTX 4090 Laptop GPU'))"
    result = subprocess.run(["node", "-e", code], capture_output=True, text=True, check=True)
    assert result.stdout.strip() == "RTX 4090"


def test_events_history_api(tmp_path, monkeypatch):
    monkeypatch.setenv("FLEET_STAGING", "1")
    monkeypatch.setenv("FLEET_STAGING_EVENT_DB", str(tmp_path / "staging.db"))
    import ollama_front
    log = EventLog(str(tmp_path / "staging.db"))
    log.log("error", model="m", why="real failure", status=502)
    log.close()

    async def check():
        app = ollama_front._build_app()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://fixture") as client:
            response = await client.get("/gpu/events/history", params={"type": "error"})
            assert response.status_code == 200
            assert response.json()["total"] == 1
            assert (await client.get("/gpu/design")).status_code == 200
            assert (await client.get("/gpu/routing/live")).status_code == 200
    asyncio.run(check())


def test_events_csv_exports_all_filtered_pages(tmp_path, monkeypatch):
    monkeypatch.setenv("FLEET_STAGING", "1")
    monkeypatch.setenv("FLEET_STAGING_EVENT_DB", str(tmp_path / "staging.db"))
    import ollama_front
    log = EventLog(str(tmp_path / "staging.db"))
    for n in range(501):
        log.log("error", model="m", why=f"error {n}", status=502)
    log.close()

    async def check():
        app = ollama_front._build_app()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://fixture") as client:
            response = await client.get("/gpu/events/history", params={"type": "error", "export": "csv", "page": 2})
            assert response.status_code == 200
            assert len(response.text.splitlines()) == 502
    asyncio.run(check())
