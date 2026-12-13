import importlib.util
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import device_tests
import fleet_site
import gpu_monitor

ROOT = Path(__file__).resolve().parents[1]
REAL = {"name": "gemma3:1b", "digest": "d1", "size": 815319791, "modified_at": "2026-12-01T00:00:00Z", "details": {"family": "gemma3"}}
FAKE = [{"name": "openjev:latest", "digest": "openjev0system0one0decision0engine", "size": 0},
        {"name": "strata:latest", "digest": "strata0big0model0server", "size": 0}]


def _agent():
    spec = importlib.util.spec_from_file_location("fleet_agent_mod", ROOT / "fleet-agent.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _Ollama:
    """A tiny fake Ollama that records every request it receives."""

    def __init__(self, tags):
        outer = self
        self.seen = []
        self.tags = tags

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, obj):
                body = json.dumps(obj).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                outer.seen.append(("GET", self.path, None))
                self._send({"models": [{"name": "gemma3:1b"}]} if self.path == "/api/ps" else outer.tags)

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                outer.seen.append(("POST", self.path, json.loads(self.rfile.read(n) or b"{}")))
                self._send({})

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = "http://127.0.0.1:%d" % self.srv.server_address[1]

    def close(self):
        self.srv.shutdown()


def test_agent_url_order_defaults_to_own_daemon_not_front(monkeypatch):
    agent = _agent()
    for k in ("OLLAMA_URL", "OLLAMA_UPSTREAM"):
        monkeypatch.delenv(k, raising=False)
    assert agent.ollama_url({}) == "http://127.0.0.1:11435"
    assert agent.ollama_url({"OLLAMA_UPSTREAM": "http://127.0.0.1:11434/"}) == "http://127.0.0.1:11434"
    assert agent.ollama_url({"OLLAMA_URL": "http://h:1/", "OLLAMA_UPSTREAM": "http://h:2"}) == "http://h:1"


def test_agent_reads_own_daemon_drops_synthetic_and_keeps_digest():
    agent = _agent()
    srv = _Ollama({"models": [REAL] + FAKE})
    try:
        models, err = agent.read_local_ollama_models({"OLLAMA_URL": srv.url})
    finally:
        srv.close()
    assert err is None and [m["name"] for m in models] == ["gemma3:1b"]
    assert models[0]["digest"] == "d1" and models[0]["size"] == 815319791 and models[0]["modified_at"]
    assert ("GET", "/api/tags", None) in srv.seen


def test_agent_invalid_or_unreachable_inventory_is_unavailable():
    agent = _agent()
    for body in ({"models": "nope"}, {"models": [{"digest": "x"}]}, {}):
        srv = _Ollama(body)
        try:
            models, err = agent.read_local_ollama_models({"OLLAMA_URL": srv.url})
        finally:
            srv.close()
        assert models is None and err
        assert agent.inventory_fields(models, err, 1.0, 1.0)["model_inventory_status"] == "unavailable"
    models, err = agent.read_local_ollama_models({"OLLAMA_URL": "http://127.0.0.1:9"})
    assert models is None and "failed" in err


def test_agent_unload_hits_the_hosts_own_daemon():
    agent = _agent()
    srv = _Ollama({"models": []})
    try:
        agent._unload_models({"OLLAMA_URL": srv.url})
    finally:
        srv.close()
    assert ("GET", "/api/ps", None) in srv.seen
    posts = [s for s in srv.seen if s[0] == "POST"]
    assert posts and posts[0][1] == "/api/generate" and posts[0][2] == {"model": "gemma3:1b", "keep_alive": 0}


def test_agent_unload_default_is_not_the_front(monkeypatch):
    agent = _agent()
    for k in ("OLLAMA_URL", "OLLAMA_UPSTREAM"):
        monkeypatch.delenv(k, raising=False)
    urls = []

    class Boom(Exception):
        pass

    def fake_urlopen(req, timeout=None):
        urls.append(getattr(req, "full_url", req))
        raise Boom()

    monkeypatch.setattr(agent.urllib.request, "urlopen", fake_urlopen)
    agent._unload_models({})
    assert urls == ["http://127.0.0.1:11435/api/ps"]


def test_agent_logs_no_userinfo():
    agent = _agent()
    assert agent.safe_url("http://user:secret@10.0.0.2:11435/x?token=1") == "http://10.0.0.2:11435/x"


def test_agent_inventory_fields_carry_real_fetch_time_and_age():
    agent = _agent()
    f = agent.inventory_fields([REAL], None, 1000.0, 50.0, now_mono=57.5)
    assert f["model_inventory_status"] == "verified" and f["model_inventory_at"] == 1000.0 and f["model_inventory_age_s"] == 7.5
    assert "models" not in agent.inventory_fields(None, "x", 1.0, 1.0)


def _monitor(tmp_path):
    hosts = tmp_path / "hosts.json"
    hosts.write_text(json.dumps([{"name": "sonic", "url": "http://10.0.0.9:11435", "mode": "push"}]))
    return gpu_monitor.FleetMonitor(str(hosts))


def test_hub_uses_agent_age_clamps_future_and_flags_stale(tmp_path):
    mon = _monitor(tmp_path)
    now = time.time()
    assert mon.ingest_sample("sonic", [], [REAL], inventory={"model_inventory_source": "own_ollama", "model_inventory_age_s": 50.0})
    at = mon.state["sonic"]["model_inventory_at"]
    assert now - 52 <= at <= now - 48 and mon.state["sonic"]["model_inventory_status"] == "verified"
    assert mon.ingest_sample("sonic", [], [REAL], inventory={"model_inventory_at": now + 9999})
    assert mon.state["sonic"]["model_inventory_at"] <= time.time()
    assert mon.ingest_sample("sonic", [], [REAL], inventory={"model_inventory_age_s": 9999.0, "model_inventory_at": now - 1000})
    entry = mon.state["sonic"]
    assert gpu_monitor.usable_models({**entry}, time.time()) is None  # older than the routing limit
    assert gpu_monitor.usable_models(entry, entry["model_inventory_at"] + 10) == [REAL]


def test_hub_validates_shape_and_drops_synthetic(tmp_path):
    mon = _monitor(tmp_path)
    assert mon.ingest_sample("sonic", [], [REAL] + FAKE)
    assert [m["name"] for m in mon.state["sonic"]["models"]] == ["gemma3:1b"]
    assert mon.ingest_sample("sonic", [], [{"digest": "x"}], inventory={"model_inventory_source": "own_ollama"})
    entry = mon.state["sonic"]
    assert entry["models"] is None and entry["model_inventory_status"] == "unavailable" and entry["model_inventory_error"]


def test_gpu_only_heartbeat_keeps_last_list_with_original_time(tmp_path):
    mon = _monitor(tmp_path)
    assert mon.ingest_sample("sonic", [], [REAL], inventory={"model_inventory_age_s": 30.0})
    at = mon.state["sonic"]["model_inventory_at"]
    assert mon.ingest_sample("sonic", [], None)
    assert mon.state["sonic"]["models"] == [REAL] and mon.state["sonic"]["model_inventory_at"] == at
    assert mon.ingest_sample("sonic", [], None, inventory={"model_inventory_status": "unavailable"})
    assert mon.state["sonic"]["models"] is None and mon.state["sonic"]["model_inventory_status"] == "unavailable"


def test_pick_host_does_not_route_model_traffic_on_stale_list(tmp_path):
    mon = _monitor(tmp_path)
    assert mon.ingest_sample("sonic", [], [REAL], inventory={"model_inventory_age_s": 0.0})
    entry = mon.state["sonic"]
    assert gpu_monitor.usable_models(entry) == [REAL]
    entry["model_inventory_at"] = time.time() - gpu_monitor.SERVER_INVENTORY_MAX_AGE_S - 5
    assert gpu_monitor.usable_models(entry) is None
    entry["model_inventory_at"], entry["model_inventory_status"] = time.time(), "unavailable"
    assert gpu_monitor.usable_models(entry) is None
    assert gpu_monitor.usable_models({"models": [REAL]}) == [REAL]  # hand-built state keeps the old behaviour


def test_server_inventory_status_is_honest():
    now = time.time()
    rows = [REAL]
    ok = {"models": rows, "model_inventory_status": "verified", "model_inventory_at": now, "model_inventory_source": "own_ollama"}
    assert device_tests.server_inventory_status({"models": None}) == "not_collected"
    assert device_tests.server_inventory_status({"models": None, "model_inventory_status": "unavailable"}) == "unavailable"
    assert device_tests.server_inventory_status({"models": rows}) == "verified"  # hand-built host, no provenance keys at all
    assert device_tests.server_inventory_status({"models": rows, "model_inventory_status": None, "model_inventory_source": "own_ollama"}) == "unverified"
    assert device_tests.server_inventory_status(ok) == "verified"
    assert device_tests.server_inventory_status({**ok, "model_inventory_at": now - 999}) == "stale"
    assert device_tests.server_inventory_status({**ok, "online": False}) == "offline"
    assert device_tests.server_inventory_status({**ok, "models": [{"digest": "x"}]}) == "unverified"
    assert device_tests.server_inventory_status({**ok, "model_inventory_source": None}) == "unverified"


def _row(host):
    return device_tests.inventory([host], {}, {})["devices"][0]


def test_inventory_rows_do_not_offer_unconfirmed_server_models():
    now = time.time()
    base = {"name": "sonic", "url": "http://10.0.0.9:11435", "online": True, "models": [REAL], "model_inventory_source": "own_ollama",
            "model_inventory_status": "verified", "model_inventory_at": now, "ollama_ok": True}
    good = _row(base)
    assert good["models_collected"] is True and good["models"][0]["digest"] == "d1" and good["last_seen"]["inventory"]
    assert device_tests.pc_inventory_error(good) is None
    for patch, want in (({"model_inventory_at": now - 999}, "stale"), ({"online": False}, "offline"), ({"model_inventory_status": None}, "unverified")):
        row = _row({**base, **patch})
        assert row["models_collected"] is False and row["models"] == [] and row["model_inventory_status"] == want
        assert device_tests.pc_inventory_error(row)["code"] == "model_inventory_" + want
    assert _row({**base, "online": False})["states"]["inference_ready"] is None  # an offline host is not "ready"


def test_server_row_that_goes_stale_after_it_was_built_is_refused():
    now = time.time()
    row = _row({"name": "sonic", "url": "http://10.0.0.9:11435", "online": True, "models": [REAL], "model_inventory_source": "own_ollama",
                "model_inventory_status": "verified", "model_inventory_at": now})
    assert device_tests.server_inventory_error(row, now=now + 5) is None
    assert device_tests.server_inventory_error(row, now=now + 999)["code"] == "model_inventory_stale"


def _pc(site, status="verified", age=5.0, ts=None, models=("gemma3:1b",), received=None):
    return {"ts": time.time() if ts is None else ts, "ollama_ok": True, "model_inventory_source": "own_ollama",
            "model_inventory_status": status, "model_inventory_age_s": age,
            "_model_inventory_received_monotonic": time.monotonic() if received is None else received,
            "models": [{"name": n, "digest": "d1", "size": 1} for n in models]}


def test_medianet_routing_policy_verified_stale_grace_blocked(tmp_path):
    site = fleet_site.Site(str(tmp_path / "site"))
    assert site.inventory_routing(_pc(site)) == "verified"
    recent = _pc(site, age=200.0)  # past the 40 s verified window, inside the 10 min grace window
    assert site.inventory_status(recent) == "stale" and site.inventory_routing(recent) == "stale_grace"
    assert site.inventory_routing(_pc(site, age=fleet_site.ROUTE_STALE_MAX_S + 1)) == "blocked"
    assert site.inventory_routing(_pc(site, ts=time.time() - 300)) == "blocked"        # heartbeat offline (medianet11)
    assert site.inventory_routing({**_pc(site), "model_inventory_source": "agent_push"}) == "blocked"
    assert site.inventory_routing({**_pc(site), "model_inventory_age_s": None}) == "blocked"
    assert site.inventory_routing({**_pc(site, status="unavailable")}) == "blocked"
    assert site.inventory_routing({k: v for k, v in _pc(site).items() if not k.startswith("model_inventory")}) == "blocked"


def test_api_tags_lists_stale_grace_models_marked_stale_and_hides_blocked(tmp_path):
    site = fleet_site.Site(str(tmp_path / "site"))
    site.pcs = {"a": _pc(site, models=("fresh:1b",)), "b": _pc(site, age=200.0, models=("old:1b",)),
                "c": _pc(site, ts=time.time() - 300, models=("gone:1b",))}
    code, _h, body = site.handle("GET", "/api/tags", {}, b"")
    models = {m["name"]: m["inventory_status"] for m in json.loads(b"".join(body))["models"]}
    assert code == 200 and models == {"fresh:1b": "verified", "old:1b": "stale"}
