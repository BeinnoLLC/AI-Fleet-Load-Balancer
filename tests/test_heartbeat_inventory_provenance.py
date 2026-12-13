import importlib.util
import json
import time
from pathlib import Path

import device_tests
import gpu_monitor

ROOT = Path(__file__).resolve().parents[1]


def _agent():
    spec = importlib.util.spec_from_file_location("fleet_agent_mod", ROOT / "fleet-agent.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_agent_reports_unreadable_inventory_as_unavailable_not_a_list():
    agent = _agent()
    fields = agent.inventory_fields(None, 123.0)
    assert fields["model_inventory_status"] == "unavailable" and "models" not in fields
    ok = agent.inventory_fields([{"name": "gemma3:1b", "digest": "d1", "size": 1}], 123.0)
    assert ok["model_inventory_status"] == "verified" and ok["models"][0]["digest"] == "d1"


def test_agent_reads_inventory_from_configured_ollama(monkeypatch):
    agent = _agent()
    monkeypatch.delenv("OLLAMA_URL", raising=False)
    assert agent.ollama_url({"OLLAMA_URL": "http://127.0.0.1:11435/"}) == "http://127.0.0.1:11435"
    assert agent.ollama_url({}) == "http://127.0.0.1:11434"


def _monitor(tmp_path):
    hosts = tmp_path / "hosts.json"
    hosts.write_text(json.dumps([{"name": "sonic", "url": "http://10.0.0.9:11435", "mode": "push"}]))
    return gpu_monitor.FleetMonitor(str(hosts))


def test_push_inventory_carries_hub_receipt_time_and_survives_model_less_heartbeat(tmp_path):
    mon = _monitor(tmp_path)
    before = time.time()
    assert mon.ingest_sample("sonic", [], [{"name": "a:1", "digest": "x", "size": 5}],
                             inventory={"model_inventory_source": "own_ollama"})
    entry = mon.state["sonic"]
    assert entry["model_inventory_status"] == "verified" and entry["model_inventory_at"] >= before
    at = entry["model_inventory_at"]
    assert mon.ingest_sample("sonic", [], None)  # old agents send a GPU-only push first
    assert mon.state["sonic"]["models"][0]["name"] == "a:1"
    assert mon.state["sonic"]["model_inventory_at"] == at
    assert mon.ingest_sample("sonic", [], None, inventory={"model_inventory_status": "unavailable"})
    assert mon.state["sonic"]["models"] is None
    assert mon.state["sonic"]["model_inventory_status"] == "unavailable"


def test_server_inventory_status_is_honest():
    now = time.time()
    rows = [{"name": "a"}]
    assert device_tests.server_inventory_status({"models": None}) == "not_collected"
    assert device_tests.server_inventory_status({"models": rows}) == "unverified"
    assert device_tests.server_inventory_status({"models": rows, "model_inventory_status": "verified", "model_inventory_at": now}) == "verified"
    assert device_tests.server_inventory_status({"models": rows, "model_inventory_status": "verified", "model_inventory_at": now - 999}) == "stale"
