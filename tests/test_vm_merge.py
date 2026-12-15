"""The cafe VM's site-controller changes merged with main (2026-12-15).

Both sets of behaviour in one release: per-PC activity and the Swarm panel's inventory fields next to the hub's
routing verdicts, the NAS-first PC setup next to warm model groups, the panel's exact-PC test next to the hub's
pinned diagnostic, pinned requests (X-Fleet-PC), and least-loaded ordering among equally good PCs.
"""
import json
import os
import re
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import fleet_nodeagent as na
import fleet_remote
import fleet_site
import fleet_site_pcactivity as act
import fleet_siteapi
import fleet_update as fu

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MODEL = "gemma3:1b"
PS = [{"name": MODEL, "size": 1_000_000_000, "size_vram": 900_000_000, "expires_at": "2026-12-15T06:30:00Z", "context_length": 8192}]


class FakePC:
    """PC agent stand-in: POST -> a short Ollama reply (final chunk carries eval stats), GET /api/ps -> PS."""

    def __init__(self, reply=None):
        outer = self
        self.posts, self.reply = [], reply

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, body):
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                self._send(json.dumps({"models": PS}).encode())

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("content-length") or 0)) or b"{}")
                outer.posts.append((self.path, body, dict(self.headers)))
                if outer.reply is not None:
                    return self._send(json.dumps(outer.reply).encode())
                self._send(b'{"response":"hi","done":false}\n{"response":"","done":true,"eval_count":40,"eval_duration":2000000000}\n')
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


def pc_row(port=1, vram=8.0, **extra):
    return {"ip": "127.0.0.1", "port": port, "ts": time.time(), "models": [{"name": MODEL, "size": 1_000_000_000, "digest": "sha256:a"}],
            "ollama_ok": True, "model_inventory_source": "own_ollama", "model_inventory_status": "verified", "model_inventory_at": time.time(),
            "model_inventory_age_s": 0.5, "_model_inventory_received_monotonic": time.monotonic(),
            "gpus": [{"index": 0, "name": "RTX 3070", "memory_total_mb": vram * 1024, "memory_used_mb": 500, "utilization_pct": 3, "temperature_c": 45}],
            "inflight": 0, "fails": 0, "open_until": 0, "vram_gb": vram, "loaded": [], **extra}


def make_site(tmp_path, pcs, nodes=None):
    site = fleet_site.Site(str(tmp_path / "site"))
    site.pcs = pcs
    reg = {"nodes": nodes or {n: {"status": "approved", "token": "test-only", "role": "pc", "node_id": "id-" + n,
                                  "serve_url": f"http://127.0.0.1:{p.get('port', 1)}"} for n, p in pcs.items()}}
    site.fst = SimpleNamespace(_read=lambda: reg, audit=lambda *a, **k: None)
    site.eligibility = lambda n: (True, None, None)
    return site


def ask(site, model=MODEL, headers=None, path="/api/generate"):
    status, hdrs, body = site.handle("POST", path, {"content-type": "application/json", **(headers or {})}, json.dumps({"model": model}).encode())
    return status, hdrs, b"".join(body)


# ------------------------------------------------------------------ per-PC activity (theirs)
def test_pc_activity_fields_reach_the_hub_frame(tmp_path):
    pc = FakePC()
    try:
        site = make_site(tmp_path, {"medianet3": pc_row(pc.port)})
        assert act.probe_one(site, "medianet3") is True                    # GET /api/ps through the agent proxy
        status, hdrs, raw = ask(site, headers={"X-Fleet-Request-Id": "req-1", "X-Fleet-Client": "hermes"})
        assert status == 200 and hdrs["x-served-by"] == "medianet3" and hdrs["x-fleet-pc"] == "medianet3" and hdrs["x-fleet-job"]
        node = next(n for n in site.state_frame()["nodes"] if n["name"] == "medianet3")
        assert node["pc_activity_version"] == 1 and node["pc_inflight"] == 0 and node["pc_jobs"] == []
        assert node["pc_loaded"][0]["name"] == MODEL and node["pc_loaded"][0]["context_length"] == 8192 and node["pc_loaded_source"] == "pc_ollama_ps"
        last = node["pc_last_job"]
        assert (last["model"], last["request_id"], last["client"], last["outcome"]) == (MODEL, "req-1", "hermes", "finished")
        assert last["eval_count"] == 40 and last["tokens_per_s"] == 20.0     # from the final chunk, never estimated
        # main's per-PC model list and warm fields are still on the same node
        assert "warm_assigned" in node and "model_inventory_routing" in node and node["inflight"] == 0
        assert site.pcs["medianet3"]["inflight"] == 0
    finally:
        pc.close()


def test_running_job_is_listed_and_a_dropped_reply_is_recorded_as_closed(tmp_path):
    pc = FakePC()
    try:
        site = make_site(tmp_path, {"medianet3": pc_row(pc.port)})
        status, hdrs, body = site.handle("POST", "/api/chat", {"x-fleet-request-id": "r2"}, json.dumps({"model": MODEL}).encode())
        node = next(n for n in site.state_frame()["nodes"] if n["name"] == "medianet3")
        assert node["pc_inflight"] == 1 and node["pc_jobs"][0]["request_id"] == "r2" and node["pc_jobs"][0]["path"] == "/api/chat"
        assert node["inflight"] == 1 and node["busy"] is True
        body.close()                                                        # the hub went away before the reply ended
        node = next(n for n in site.state_frame()["nodes"] if n["name"] == "medianet3")
        assert node["pc_inflight"] == 0 and node["pc_last_job"]["outcome"] == "closed" and site.pcs["medianet3"]["inflight"] == 0
    finally:
        pc.close()


def test_activity_hooks_can_never_break_routing(tmp_path, monkeypatch):
    pc = FakePC()
    try:
        site = make_site(tmp_path, {"medianet3": pc_row(pc.port)})
        monkeypatch.setattr(act, "_watch_stream", lambda *a: (_ for _ in ()).throw(RuntimeError("boom")))
        monkeypatch.setattr(act.secrets, "token_hex", lambda n: (_ for _ in ()).throw(RuntimeError("boom")))
        status, hdrs, raw = ask(site)
        assert status == 200 and b"done" in raw and site.pcs["medianet3"]["inflight"] == 0
    finally:
        pc.close()


# ------------------------------------------------------------------ inventory for the Swarm panel (theirs) + routing verdicts (ours)
def test_pc_list_carries_both_the_panel_fields_and_the_hub_fields(tmp_path):
    site = make_site(tmp_path, {"medianet1": pc_row(), "medianet2": pc_row(model_inventory_status="unavailable", ollama_ok=False,
                                                                           model_inventory_error="Ollama /api/tags failed: URLError")})
    rows = {r["name"]: r for r in site.pc_list()}
    a, b = rows["medianet1"], rows["medianet2"]
    # the panel shows "verified" only with inventory_provenance.verified AND model_inventory_status == "verified"
    assert a["inventory_provenance"]["verified"] is True and a["model_inventory_status"] == "verified"
    assert a["inventory_provenance"]["state"] == "available" and a["inventory_provenance"]["max_age_s"] == fleet_site.ONLINE_S
    assert a["models"] == [MODEL] and a["models_last_seen"] == [MODEL] and a["model_inventory"][0]["name"] == MODEL
    assert a["enrolled_id"] == "id-medianet1" and a["node_id"] == "id-medianet1" and a["ts"] == a["heartbeat_at"]
    g = a["gpus"][0]
    assert g["memory_total_mb"] == 8192 and g["memory_total"] == 8192 and g["temperature"] == 45 and g["utilization"] == 3 and g["index"] == 0
    assert a["model_inventory_routing"] == "verified" and a["routable_models"][0]["name"] == MODEL          # ours
    assert b["inventory_provenance"]["verified"] is False and b["inventory_provenance"]["state"] == "unavailable"
    assert b["models"] == [] and b["models_last_seen"] == [MODEL] and b["ollama_ok"] is False
    assert b["model_inventory_error"].startswith("Ollama /api/tags failed") and b["model_inventory_routing"] == "blocked"


def test_stale_grace_is_shown_as_stale_to_the_panel_but_still_routable(tmp_path):
    site = make_site(tmp_path, {"medianet1": pc_row(model_inventory_age_s=fleet_site.ONLINE_S + 5)})
    r = site.pc_list()[0]
    assert r["inventory_provenance"]["verified"] is False and r["inventory_provenance"]["stale"] is True
    assert r["inventory_provenance"]["routing"] == "stale_grace" and r["model_inventory_routing"] == "stale_grace"
    assert site.pick(MODEL) == "medianet1"


def test_malformed_model_list_fails_closed(tmp_path):
    site = make_site(tmp_path, {"medianet1": pc_row(models=["gemma3:1b"])})         # names instead of rows
    r = site.pc_list()[0]
    assert r["inventory_provenance"]["malformed_models"] is True and r["inventory_provenance"]["state"] == "malformed_models"
    assert r["models"] == [] and r["models_last_seen"] == [] and site.pick(MODEL) is None


def test_panel_probe_cannot_overwrite_node_fields(tmp_path):
    site = make_site(tmp_path, {"medianet1": pc_row()})
    site.row_extra["medianet1"] = {"power": "on", "needs_rerun": True, "models": ["evil"], "online": False, "ollama_ok": False}
    node = next(n for n in site.state_frame()["nodes"] if n["name"] == "medianet1")
    assert node["power"] == "on" and node["needs_rerun"] is True
    assert node["online"] is True and node["ollama_ok"] is True and node["models"][0]["name"] == MODEL


def test_frame_gpus_keep_their_keys_and_gain_the_panel_aliases(tmp_path):
    site = make_site(tmp_path, {"medianet1": pc_row()})
    f = site.state_frame()
    g = f["gpus"][0]
    assert g["name"] == "medianet1: RTX 3070" and g["memory_total_mb"] == 8192 and g["memory_used"] == 500 and g["index"] == 0
    assert f["supports_device_targeting"] is True and isinstance(f["ts"], float)


def test_sync_after_a_controller_restart_takes_the_ip_from_the_enrolled_url(tmp_path):
    site = make_site(tmp_path, {}, nodes={"medianet4": {"status": "approved", "token": "test-only", "role": "pc", "node_id": "m4",
                                                        "serve_url": "http://192.168.1.104:11434"}})
    site.sync("medianet4", {"models": [], "gpus": [], "ollama_ok": True})
    assert site.pcs["medianet4"]["ip"] == "192.168.1.104" and site.pcs["medianet4"]["port"] == 11434
    assert site._pc_addr("medianet4", {}) == ("192.168.1.104", 11434)


def test_enroll_compares_macs_without_case(tmp_path):
    site = fleet_site.Site(str(tmp_path / "site"))
    body = {"hostname": "MEDIANET9", "mac": "AABBCCDDEEFF", "gpus": []}
    r1 = site.enroll(body, "127.0.0.1")
    r2 = site.enroll({**body, "mac": "aabbccddeeff"}, "127.0.0.1")           # same card, other spelling: not "another MAC"
    assert r1["name"] == r2["name"] == "medianet9" and site.fst._read()["nodes"]["medianet9"]["info"]["mac"] == "aabbccddeeff"
    assert "warm" in r2["config"]                                             # ours: warm group travels with the config


def test_reenrolled_pc_is_not_routed_on_its_previous_model_list(tmp_path):
    site = fleet_site.Site(str(tmp_path / "site"))
    site.enroll({"hostname": "medianet9", "mac": "aa", "gpus": []}, "127.0.0.1")
    site.pcs["medianet9"].update(pc_row())
    assert site.inventory_routing(site.pcs["medianet9"]) == "verified"
    site.enroll({"hostname": "medianet9", "mac": "aa", "gpus": []}, "127.0.0.1")
    assert site.inventory_routing(site.pcs["medianet9"]) == "blocked"       # until its first sync after the restart


# ------------------------------------------------------------------ pick order: resident first, then least loaded (theirs) inside ours
def test_pick_resident_model_first_then_least_loaded_among_equal_pcs(tmp_path):
    site = make_site(tmp_path, {"medianet1": pc_row(), "medianet2": pc_row(), "medianet3": pc_row()})
    assert site.pick(MODEL) == "medianet1"                                   # all equal: by name
    site.pcs["medianet1"]["_last_pick"] = time.time()
    assert site.pick(MODEL) == "medianet2"                                   # least recently used
    site.pcs["medianet2"]["gpus"][0]["utilization_pct"] = 80                 # its GPU is busy with something
    assert site.pick(MODEL) == "medianet3"
    site.pcs["medianet3"]["_pc_jobs"] = {"j": {"started_at": time.time()}}   # a request the controller still tracks there
    assert site.pick(MODEL) == "medianet1"
    site.pcs["medianet2"]["loaded"] = [{"name": MODEL}]                      # the model is already loaded there: wins first
    assert site.pick(MODEL) == "medianet2"
    site.pcs["medianet2"]["inflight"] = 1                                    # but never a second request on a busy PC
    assert site.pick(MODEL) == "medianet1"


def test_requests_rotate_over_equal_pcs(tmp_path):
    pcs = [FakePC() for _ in range(3)]
    try:
        site = make_site(tmp_path, {f"medianet{i + 1}": pc_row(p.port) for i, p in enumerate(pcs)})
        served = [ask(site)[1]["x-served-by"] for _ in range(6)]
        assert served == ["medianet1", "medianet2", "medianet3"] * 2
    finally:
        for p in pcs:
            p.close()


def test_weakest_card_that_fits_still_beats_load(tmp_path):
    site = make_site(tmp_path, {"medianet1": pc_row(vram=4.0), "medianet7": pc_row(vram=8.0)})
    site.pcs["medianet1"]["_last_pick"] = time.time()                        # the small card was used a moment ago
    assert site.pick(MODEL) == "medianet1"                                   # ours: bigger cards stay free for bigger models


# ------------------------------------------------------------------ pinned requests (theirs)
def test_pinned_request_goes_to_that_pc_or_nowhere(tmp_path):
    a, b = FakePC(), FakePC()
    try:
        site = make_site(tmp_path, {"medianet1": pc_row(a.port), "medianet2": pc_row(b.port)})
        status, hdrs, raw = ask(site, headers={"X-Fleet-PC": "medianet2"})
        assert status == 200 and hdrs["x-served-by"] == "medianet2" and len(b.posts) == 1 and not a.posts
        assert "X-Fleet-Token" in b.posts[0][2] and site.pcs["medianet2"]["inflight"] == 0
        for name, model, code, err in (("nope", MODEL, 409, "pinned_pc_unknown"), ("medianet2", "qwen3:4b", 409, "pinned_pc_model_missing")):
            status, hdrs, raw = ask(site, model=model, headers={"x-fleet-pc": name})
            assert (status, json.loads(raw)["error"]) == (code, err)
        site.pcs["medianet2"]["ts"] = 0
        assert json.loads(ask(site, headers={"x-fleet-pc": "medianet2"})[2])["error"] == "pinned_pc_offline"
        site.pcs["medianet2"]["ts"] = time.time()
        site.eligibility = lambda n: (False, "session active", None)          # a customer is on it: never forced
        status, hdrs, raw = ask(site, headers={"x-fleet-pc": "medianet2"})
        assert status == 503 and json.loads(raw)["error"] == "pinned_pc_yielded" and hdrs["retry-after"] == "30"
        assert len(a.posts) == 0 and len(b.posts) == 1                        # no fallback, ever
    finally:
        a.close()
        b.close()


def test_pinned_request_to_an_unreachable_pc_is_a_named_502(tmp_path):
    site = make_site(tmp_path, {"medianet1": pc_row(1), "medianet2": pc_row(1)})
    status, hdrs, raw = ask(site, headers={"x-fleet-pc": "medianet1"})
    assert status == 502 and json.loads(raw)["error"] == "pinned_pc_unreachable" and hdrs["x-fleet-pc"] == "medianet1"
    assert site.pcs["medianet1"]["inflight"] == 0 and site.pcs["medianet2"]["inflight"] == 0


# ------------------------------------------------------------------ warm groups (ours) with the cafe's small-card rule (theirs)
def test_warm_groups_and_small_card_rule_together(tmp_path, monkeypatch):
    site = fleet_site.Site(str(tmp_path / "site"))
    site.profiles = lambda: [{"min_vram_gb": 7, "models": ["qwen3:4b", "qwen3:1.7b"], "ctx": 8192},
                             {"min_vram_gb": 0, "models": ["qwen3:4b", "qwen3:1.7b", "gemma3:1b"], "ctx": 8192}]
    monkeypatch.setattr(site, "warm_groups", lambda: fleet_site.parse_warm_groups([{"pcs": ["MEDIANET 1"], "models": ["gemma3:1b"]},
                                                                                    {"pcs": ["medianet7"], "models": ["qwen3:4b", "glm-4.7-flash"]}]))
    sizes = {"qwen3:4b": 2.5e9, "qwen3:1.7b": 1.4e9, "gemma3:1b": 0.82e9, "qwen3:0.6b": 0.52e9}
    monkeypatch.setattr(site, "_model_size", lambda m: sizes.get(m, 10 ** 18))
    assert sorted(site.config_for(8)["models"]) == ["qwen3:1.7b", "qwen3:4b"]
    assert sorted(site.config_for(6)["models"]) == ["gemma3:1b", "qwen3:1.7b", "qwen3:4b"]   # 4b (2.5 GB) fits 6 GB by the VRAM rule
    assert sorted(site.config_for(4)["models"]) == ["gemma3:1b", "qwen3:1.7b"]       # but not a 4 GB card (2.1 GB limit)
    monkeypatch.setattr(site, "_have", lambda name: name == fleet_site.SMALL_CARD_EXTRA)
    assert fleet_site.SMALL_CARD_EXTRA in site.config_for(6)["models"]              # the tiny model only when the store has it
    assert fleet_site.SMALL_CARD_EXTRA not in site.config_for(8)["models"]
    cfg1, cfg7 = site.node_config(6, "medianet1"), site.node_config(8, "medianet7")
    assert cfg1["warm"] == ["gemma3:1b"] and cfg7["warm"] == ["qwen3:4b"]            # glm never lands on a PC
    assert site.node_config(8, "medianet3")["warm"] == []
    row = {r["name"]: r for r in make_site(tmp_path, {"medianet1": pc_row(warm={"model": "gemma3:1b", "state": "loaded", "reason": "group default"})}).pc_list()}["medianet1"]
    assert row["warm_model"] == "gemma3:1b" and row["warm_state"] == "loaded"


def test_agent_keeps_the_group_default_and_falls_back_when_it_does_not_fit(tmp_path):
    a = na.Agent({"FLEET_SITE_URL": "http://127.0.0.1:9", "FLEET_NODE_DIR": str(tmp_path), "FLEET_NAS_MODELS": "Z:\\ollama"})
    assert a.nas_mode is True and a.status()["nas_mode"] is True
    a.config = {"models": ["qwen3:1.7b", "qwen2.5:7b"], "warm": ["qwen2.5:7b"], "ctx": 8192}
    inv = [{"name": "qwen2.5:7b", "size": 4_700_000_000}, {"name": "qwen3:1.7b", "size": 1_400_000_000}, {"name": "glm-4.7-flash:latest", "size": 11_000_000_000}]
    assert a.pick_warm(inv, 8.0) == ("qwen2.5:7b", "group default")
    model, why = a.pick_warm(inv, 6.0)                                        # the 7B (the VM's old config[0] preload) does not fit 6 GB
    assert model == "qwen3:1.7b" and why.startswith("fallback")
    assert na.Agent({"FLEET_SITE_URL": "http://127.0.0.1:9", "FLEET_NODE_DIR": str(tmp_path)}).nas_mode is False


def test_nas_mode_never_copies_models(tmp_path, monkeypatch):
    a = na.Agent({"FLEET_SITE_URL": "http://127.0.0.1:9", "FLEET_NODE_DIR": str(tmp_path), "FLEET_NAS_MODELS": str(tmp_path)})
    a.config = {"models": ["qwen3:1.7b"]}
    pulls = []
    monkeypatch.setattr(na.fm, "pull_site", lambda *x, **k: pulls.append(x))
    t = threading.Thread(target=a.copier, daemon=True)
    t.start()
    time.sleep(0.2)
    a.stop.set()
    assert pulls == []


# ------------------------------------------------------------------ /gpu/test: the panel's test (theirs) and the hub's diagnostic (ours)
def fake_ollama():
    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _j(self, o):
            b = (json.dumps(o) + "\n").encode()
            self.send_response(200); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)

        def do_GET(self):
            self._j({"models": [{"name": MODEL, "size": 800_000_000, "digest": "sha256:a"}]})

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
            if self.path == "/api/show":
                return self._j({"capabilities": ["completion"], "details": {"parameter_size": "1B", "family": "gemma3"}})
            self._j({"model": body.get("model"), "response": "OK", "done": True, "eval_count": 10, "eval_duration": 500_000_000})
    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def free_port():
    import socket
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close()
    return p


def start_agent(tmp_path):
    oll = fake_ollama()
    os.makedirs(tmp_path, exist_ok=True)
    port = free_port()
    a = na.Agent({"FLEET_SITE_URL": "http://127.0.0.1:9", "FLEET_NODE_DIR": str(tmp_path), "OLLAMA_URL": f"http://127.0.0.1:{oll.server_address[1]}",
                  "FLEET_SERVE_PORT": str(port), "FLEET_ALLOW_FROM": "127.0.0.1", "FLEET_NAS_MODELS": str(tmp_path), "OLLAMA_MODELS": str(tmp_path),
                  "FLEET_FAKE_GPUS": "[]"})
    a.token, a.name, a.node_id, a.approved = "test-only", "medianet3", "id-medianet3", True
    a.eligible_at = time.time()
    srv = a.serve()

    def close():
        srv.shutdown(); srv.server_close(); oll.shutdown(); oll.server_close()
    return a, port, close


def post(port, body):
    rq = urllib.request.Request(f"http://127.0.0.1:{port}/gpu/test", data=json.dumps(body).encode(), method="POST",
                                headers={"X-Fleet-Token": "test-only", "Content-Type": "application/json"})
    with urllib.request.urlopen(rq, timeout=20) as r:
        return json.loads(r.read())


def test_one_endpoint_answers_both_the_panel_test_and_the_hub_diagnostic(tmp_path):
    a, port, close = start_agent(tmp_path)
    try:
        panel = post(port, {"model": MODEL, "operation": "generate", "timeout_s": 30})       # what the Swarm tab sends
        assert panel["pc"] == "medianet3" and panel["nas_mode"] is True and panel["ollama_ok"] is True
        assert panel["inference"]["ok"] is True and panel["inference"]["tokens_per_s"] == 20.0 and "manifests" in panel
        hub = post(port, {"controller": "medianet-vm", "device": "id-medianet3", "model": MODEL, "manual": True, "timeout_s": 30})
        assert hub["ok"] is True and hub["actual"]["device"] == "id-medianet3" and hub["actual"]["confirmed"] is True
        wrong = post(port, {"device": "someone-else", "model": MODEL, "manual": True})
        assert wrong["ok"] is False and wrong["error"]["code"] == "device_mismatch"
    finally:
        close()


def test_panel_exact_pc_test_goes_through_the_site_api(tmp_path, monkeypatch):
    import fleet_platform as fp
    monkeypatch.setattr(fp, "CONF_FILE", str(tmp_path / "etc" / "site.env"))
    monkeypatch.setattr(fp, "DATA_DIR", str(tmp_path / "data"))
    os.makedirs(tmp_path / "etc"); os.makedirs(tmp_path / "data")
    a, port, close = start_agent(tmp_path / "pc")
    try:
        site = make_site(tmp_path, {"medianet3": pc_row(port)})
        api = fleet_siteapi.Api(site, SimpleNamespace(get=lambda: None), ("127.0.0.1", "127.0.0.1"))
        res = api.gpu_test("medianet3", {"model": MODEL, "operation": "generate", "timeout_s": 30})
        assert res["pc"] == "medianet3" and res["targeting"] == "exact" and res["no_fallback"] is True and res["inference"]["ok"] is True
        assert "token" not in res
        try:
            api.gpu_test("medianet9", {})
            raise AssertionError("unknown PC accepted")
        except fleet_site.fn.FleetError as e:
            assert "unknown enrolled PC" in str(e)
    finally:
        close()


def test_hub_diagnostic_works_through_the_site_with_a_new_agent(tmp_path):
    a, port, close = start_agent(tmp_path)
    try:
        site = make_site(tmp_path, {"medianet3": pc_row(port)})
        status, _, body = site.handle("POST", "/gpu/test", {}, json.dumps({"controller": site.controller_id, "device": "id-medianet3", "model": MODEL,
                                                                           "manual": True, "timeout_s": 30}).encode())
        out = json.loads(b"".join(body))
        assert status == 200 and out["ok"] is True and out["actual"]["confirmed"] is True and out["actual"]["controller"] == site.controller_id
        assert "legacy_agent" not in out
    finally:
        close()


def test_hub_diagnostic_understands_the_reply_of_the_cafes_older_agent(tmp_path):
    """PCs keep the VM's own agent until they enroll again: its /gpu/test reply has no "actual" block."""
    old = FakePC(reply={"pc": "medianet3", "gpu": [{"name": "RTX 3070"}], "ollama_ok": True, "nas_mode": True, "manifests": 12,
                        "inference": {"ok": True, "operation": "generate", "model": MODEL, "prefix": "OK", "eval_count": 3, "tokens_per_s": 41.5}})
    try:
        site = make_site(tmp_path, {"medianet3": pc_row(old.port)})
        body = {"controller": site.controller_id, "device": "id-medianet3", "model": MODEL, "manual": True, "timeout_s": 30}
        out = json.loads(b"".join(site.handle("POST", "/gpu/test", {}, json.dumps(body).encode())[2]))
        assert out["ok"] is True and out["legacy_agent"] is True and out["error"] is None
        assert out["actual"]["device"] == "id-medianet3" and out["actual"]["confirmed"] is True and out["actual"]["host"] == "medianet3"
        assert out["tokens_per_s"] == 41.5 and out["response"] == "OK"
        old.reply = {**old.reply, "pc": "medianet8"}                          # another PC answered on that address: never confirmed
        out = json.loads(b"".join(site.handle("POST", "/gpu/test", {}, json.dumps(body).encode())[2]))
        assert out["ok"] is False and out["error"]["code"] == "device_mismatch"
        old.reply = {"pc": "medianet3", "gpu": [], "ollama_ok": True, "inference": {"ok": False, "error": "model_not_in_store"}}
        out = json.loads(b"".join(site.handle("POST", "/gpu/test", {}, json.dumps(body).encode())[2]))
        assert out["ok"] is False and out["error"]["code"] == "model_unavailable"
    finally:
        old.close()


# ------------------------------------------------------------------ an older PC agent's sync still works (no warm, no node_version, no nas_mode)
def test_sync_from_an_older_agent_is_accepted_and_routable(tmp_path):
    site = fleet_site.Site(str(tmp_path / "site"))
    r = site.enroll({"hostname": "medianet2", "mac": "aa11", "gpus": [{"index": 0, "name": "RTX 3060", "memory_total_mb": 6144}], "agent_version": "node-1"}, "127.0.0.1")
    site.fst._mutate(lambda d: d["nodes"]["medianet2"].update(status="approved"))
    site.eligibility = lambda n: (True, None, None)
    old_status = {"models": [{"name": MODEL, "size": 800_000_000, "digest": "sha256:a"}], "model_inventory_source": "own_ollama",
                  "model_inventory_status": "verified", "model_inventory_at": time.time(), "model_inventory_age_s": 0.2, "model_inventory_error": None,
                  "loaded": [], "gpus": [{"index": 0, "name": "RTX 3060", "memory_total_mb": 6144.0, "memory_used_mb": 200.0, "utilization_pct": 0.0, "temperature_c": 40.0}],
                  "yielded": False, "yield_reason": None, "version": "node-1", "uptime_s": 100.0, "ollama_ok": True, "user": "cafe"}
    out = site.sync("medianet2", old_status)
    for k in ("ok", "approved", "install", "config", "jobs", "eligible", "customer_active", "settings"):      # everything the old agent reads
        assert k in out
    assert out["config"]["models"] is not None and "warm" in out["config"]      # the extra key is ignored by an old agent
    assert site.pick(MODEL) == "medianet2"
    row = site.pc_list()[0]
    assert row["agent"] == "node-1" and row["warm_state"] is None and row["inventory_provenance"]["verified"] is True
    # an agent from before provenance (the plain bundle agent of the VM build) is never routed: same as on the VM today
    site.sync("medianet2", {k: v for k, v in old_status.items() if not k.startswith("model_inventory_")})
    assert site.pick(MODEL) is None and site.pc_list()[0]["inventory_provenance"]["state"] == "unverified"


# ------------------------------------------------------------------ Windows enrollment: NAS-first settings and keep-alive
def enroll_ps1():
    return open(os.path.join(ROOT, "fleet-pkg", "windows", "enroll.ps1"), encoding="utf-8").read()


def test_enroll_script_is_nas_first():
    ps = enroll_ps1()
    assert "ServicesForNFS-ClientOnly" in ps and "casesensitive=yes" in ps and "'Z:'" in ps
    assert "$ModelsPath = 'Z:\\ollama'" in ps and "OLLAMA_MODELS=$ModelsPath" in ps
    assert 'Add-Content "$Work\\node\\node.env" "FLEET_NAS_MODELS=$ModelsPath"' in ps          # switches the agent to NAS mode
    start = ps[ps.index("function Start-Ollama"):ps.index("function Start-Agent")]
    assert "$env:OLLAMA_MODELS = $ModelsPath" in start and '"$Work\\models"' not in start        # never back to the local folder when the NAS is up
    assert "$env:OLLAMA_MAX_LOADED_MODELS = '1'" in start and "$env:OLLAMA_NUM_PARALLEL = '1'" in start
    # daemon default 10 minutes; only the group default is held with keep_alive -1, by the agent, per load
    assert "$env:OLLAMA_KEEP_ALIVE = '10m'" in start and "OLLAMA_KEEP_ALIVE = '-1'" not in ps
    assert '"keep_alive": -1' in open(os.path.join(ROOT, "fleet_nodeagent.py")).read()
    assert "AbandonedMutexException" in ps and "Remove-Item \"$Work\\node.zip\"" in ps
    assert "<<<<<<<" not in ps and ">>>>>>>" not in ps


def test_enroll_script_uses_the_bundle_agent_unless_the_site_setting_is_on(tmp_path):
    ps = enroll_ps1()
    assert "fleet_nodeagent-nas.py" not in ps and "$AgentAsset = '__AGENT_ASSET__'" in ps
    site = fleet_site.Site(str(tmp_path / "site"))
    srv = fleet_site.serve_lan(site, 0, "127.0.0.1")
    try:
        url = f"http://127.0.0.1:{srv.server_address[1]}/pc/enroll.ps1"
        txt = urllib.request.urlopen(url, timeout=10).read().decode()
        assert "$AgentAsset = ''" in txt and "__SITE_URL__" not in txt and "__AGENT_ASSET__" not in txt
        site.meta.setdefault("settings", {})["legacy_nas_agent"] = True
        txt = urllib.request.urlopen(url, timeout=10).read().decode()
        assert "$AgentAsset = 'fleet_nodeagent-nas.py'" in txt
    finally:
        srv.shutdown()
    assert fleet_siteapi.SETTING_KEYS["legacy_nas_agent"] is bool and "legacy_nas_agent" in fleet_remote.SETTING_KEYS
    assert fleet_siteapi._check_settings({"legacy_nas_agent": "yes"}) and not fleet_siteapi._check_settings({"legacy_nas_agent": True})


def test_gizmo_bootstrap_retries_and_takes_the_site_address_from_the_caller():
    ps = open(os.path.join(ROOT, "fleet-pkg", "windows", "enroll-gizmo.ps1"), encoding="utf-8").read()
    assert "__SITE_URL__/pc/enroll.ps1" in ps and "$i -lt 12" in ps and "192.168." not in ps
    import fleet_gizmo
    assert "192.168.1.211" not in open(os.path.join(ROOT, "fleet_gizmo.py")).read()          # no address baked into the task builder
    bat = fleet_gizmo.ps_to_batch(ps.replace("__SITE_URL__", "http://192.168.1.211:8097"))
    assert "-EncodedCommand" in bat and len(bat) < 8000                                        # fits one cmd.exe line


# ------------------------------------------------------------------ release bundle
def test_site_bundle_ships_the_new_module_and_builds(tmp_path):
    files = fu.CHANNELS["site-controller"]
    assert "fleet_site_pcactivity.py" in files and "fleet_site_pcmodels.py" in files and "fleet_diagnostic.py" in files
    # source of record only: neither the relay nor the Swarm dashboard is shipped or installed by a release
    assert not [f for f in files if "ollama_relay" in f or "swarm-dashboard" in f]
    for f in ("fleet-pkg/site/ollama_relay.py", "fleet-pkg/site/swarm-dashboard"):
        assert os.path.isfile(os.path.join(ROOT, f))
    used = set()
    for base, _, names in os.walk(ROOT):
        if any(part in base for part in (".git", ".venv", "__pycache__", os.path.join("fleet-pkg", "site"), "tests")):
            continue
        for n in names:
            if n.endswith((".py", ".sh", ".service", ".ps1", ".timer")):
                txt = open(os.path.join(base, n), errors="replace").read()
                if re.search(r"ollama_relay|swarm-dashboard", txt):
                    used.add(n)
    assert used == set(), used


def test_agent_accepts_enrolled_token_bearer_and_api_key_only():
    import fleet_nodeagent as na
    a = na.Agent.__new__(na.Agent)
    a.token, a.api_key = "enrolled-tok", "nas-key"
    assert a.token_ok({"X-Fleet-Token": "enrolled-tok"})
    assert a.token_ok({"Authorization": "Bearer enrolled-tok"})
    assert a.token_ok({"X-Fleet-Token": "nas-key"})
    assert a.token_ok({"Authorization": "bearer nas-key"})
    assert not a.token_ok({"X-Fleet-Token": "wrong"})
    assert not a.token_ok({})
    a.token, a.api_key = "", ""
    assert not a.token_ok({"X-Fleet-Token": ""})


def test_agent_keeps_last_inventory_when_listing_times_out_but_ollama_answers():
    import fleet_nodeagent as na
    from unittest.mock import patch
    a = na.Agent.__new__(na.Agent)
    a.cfg, a.ollama, a.yielded, a.yield_reason, a.port = {"FLEET_FAKE_GPUS": "[{}]"}, "http://x", False, None, 1
    def ok(url, timeout=8, headers=None):
        return {"models": [{"name": "qwen3:4b"}]}
    with patch.object(na, "jget", side_effect=ok):
        assert a.status()["ollama_ok"] is True
    def slow(url, timeout=8, headers=None):
        if url.endswith("/api/tags"):
            raise TimeoutError()
        return {"models": []}
    with patch.object(na, "jget", side_effect=slow):
        st = a.status()
    assert st["ollama_ok"] is True and [m["name"] for m in st["models"]] == ["qwen3:4b"]
    assert st["model_inventory_status"] == "verified" and st["model_inventory_error"]
    def dead(url, timeout=8, headers=None):
        raise TimeoutError()
    with patch.object(na, "jget", side_effect=dead):
        assert a.status()["ollama_ok"] is False
