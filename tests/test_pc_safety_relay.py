"""Customer safety on the per-PC public relay and the hub: the relay books the PC's one slot through the controller's
loopback gate (same `inflight` as pinned/routed traffic), never serves a yielded / unapproved / busy PC, fails closed
when the gate is down; the hub never lets a client pin a PC; a frame with an unreadable yield state is not served."""
import importlib.util
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

import fleet_admission as fa
import fleet_site
import fleet_site_pcactivity as act
import fleet_tunnel

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location("ollama_relay", os.path.join(ROOT, "fleet-pkg", "site", "ollama_relay.py"))
relay = importlib.util.module_from_spec(spec)
spec.loader.exec_module(relay)

MODEL = "gemma3:1b"


def pc_row(**extra):
    return {"ts": time.time(), "models": [{"name": MODEL, "size": 1_000_000_000}], "ollama_ok": True, "inflight": 0, "fails": 0,
            "open_until": 0, "vram_gb": 8.0, "loaded": [], "gpus": [], **extra}


@pytest.fixture
def site(tmp_path):
    s = fleet_site.Site(str(tmp_path / "site"))
    s.pcs = {"medianet3": pc_row()}
    s.fst = SimpleNamespace(_read=lambda: {"nodes": {"medianet3": {"status": "approved", "token": "t", "role": "pc", "node_id": "medianet3"}}},
                            audit=lambda *a, **k: None)
    s.inventory_routing = lambda p: "verified"
    s.eligibility = lambda n: (True, None, None)
    return s


def test_relay_acquire_shares_the_inflight_count_and_blocks_a_second_job(site):
    code, g = site.relay_acquire("medianet3")
    assert code == 200 and site.pcs["medianet3"]["inflight"] == 1
    nf = act.node_fields(site, "medianet3")
    assert nf["pc_inflight"] == 1 and any(j["path"] == "relay" for j in nf["pc_jobs"])
    code2, doc = site.relay_acquire("medianet3")
    assert code2 == 503 and doc["error"] == "pinned_pc_busy"
    assert site.pcs["medianet3"]["inflight"] == 1
    site.relay_release(g["lease"])
    nf = act.node_fields(site, "medianet3")
    assert site.pcs["medianet3"]["inflight"] == 0 and nf["pc_inflight"] == 0 and nf["pc_last_job"]["outcome"] == "finished"
    site.relay_release(g["lease"])                      # a second release never goes negative
    assert site.pcs["medianet3"]["inflight"] == 0


def test_routed_request_blocks_relay_and_relay_blocks_routed(site):
    site.pcs["medianet3"]["inflight"] = 1               # a routed/pinned job is running
    assert site.relay_acquire("medianet3")[0] == 503
    site.pcs["medianet3"]["inflight"] = 0
    assert site.relay_acquire("medianet3")[0] == 200
    status, hdrs, body = site.handle("POST", "/api/generate", {"content-type": "application/json"}, json.dumps({"model": MODEL}).encode())
    assert status == 503 and json.loads(b"".join(body))["reason"] == "all_pcs_busy"


def test_relay_refuses_a_yielded_customer_pc(site):
    site.eligibility = lambda n: (False, "Gizmo session: x", None)
    code, doc = site.relay_acquire("medianet3")
    assert code == 503 and doc["error"] == "pinned_pc_yielded" and site.pcs["medianet3"]["inflight"] == 0


def test_expired_lease_frees_the_slot(site):
    _, g = site.relay_acquire("medianet3")
    site.relay_leases[g["lease"]] = ("medianet3", time.time() - 1)
    assert site.relay_acquire("medianet3")[0] == 200     # purge freed the dead lease, then booked a new one
    assert site.pcs["medianet3"]["inflight"] == 1 and len(site.relay_leases) == 1


def test_gate_http_books_and_is_loopback_only(site):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), fleet_site.make_relay_gate_handler(site))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    old = relay.GATE_URL
    relay.GATE_URL = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        c, g = relay.gate("acquire", {"pc": "medianet3"})
        assert c == 200 and site.pcs["medianet3"]["inflight"] == 1
        assert relay.gate("acquire", {"pc": "medianet3"})[0] == 503
        relay.gate("release", {"lease": g["lease"]})
        assert site.pcs["medianet3"]["inflight"] == 0
    finally:
        relay.GATE_URL = old
        srv.shutdown()


def test_relay_gate_down_fails_closed():
    old = relay.GATE_URL
    relay.GATE_URL = "http://127.0.0.1:1"
    try:
        assert relay.gate("acquire", {"pc": "medianet3"})[0] == 503
    finally:
        relay.GATE_URL = old


def test_relay_only_resolves_approved_pcs(tmp_path):
    p = tmp_path / "state.json"
    p.write_text(json.dumps({"nodes": {"medianet1": {"status": "approved", "token": "t", "serve_url": "http://10.0.0.1:11434"},
                                       "medianet2": {"status": "revoked", "token": "t", "serve_url": "http://10.0.0.2:11434"}}}))
    old = relay.STATE_PATH
    relay.STATE_PATH = str(p)
    relay._state_cache.update(mtime=None, nodes={})
    try:
        assert relay.resolve_pc("ollama1.medianetcafe.com")[0] == "medianet1"
        assert relay.resolve_pc("ollama2.medianetcafe.com") is None
    finally:
        relay.STATE_PATH = old
        relay._state_cache.update(mtime=None, nodes={})


def test_relay_http_end_to_end_releases_and_refuses(tmp_path):
    calls = []

    class Gate(BaseHTTPRequestHandler):
        refuse = False

        def log_message(self, *a): pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
            calls.append((self.path, body))
            if self.path.endswith("acquire") and Gate.refuse:
                code, obj = 503, {"error": "pinned_pc_yielded"}
            else:
                code, obj = 200, {"lease": "L1"}
            b = json.dumps(obj).encode()
            self.send_response(code); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    gs = ThreadingHTTPServer(("127.0.0.1", 0), Gate); threading.Thread(target=gs.serve_forever, daemon=True).start()

    hits = []

    class PC(BaseHTTPRequestHandler):
        def log_message(self, *a): pass

        def do_GET(self):
            hits.append(self.path); b = b'{"models":[]}'
            self.send_response(200); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    ps = ThreadingHTTPServer(("127.0.0.1", 0), PC); threading.Thread(target=ps.serve_forever, daemon=True).start()
    sp = tmp_path / "state.json"
    sp.write_text(json.dumps({"nodes": {"medianet1": {"status": "approved", "token": "tok", "serve_url": f"http://127.0.0.1:{ps.server_address[1]}"}}}))
    old = (relay.STATE_PATH, relay.GATE_URL)
    relay.STATE_PATH, relay.GATE_URL = str(sp), f"http://127.0.0.1:{gs.server_address[1]}"
    relay._state_cache.update(mtime=None, nodes={})
    rs = ThreadingHTTPServer(("127.0.0.1", 0), relay.RelayHandler); threading.Thread(target=rs.serve_forever, daemon=True).start()
    import http.client
    try:
        c = http.client.HTTPConnection("127.0.0.1", rs.server_address[1], timeout=10)
        c.request("GET", "/api/tags", headers={"Host": "ollama1.medianetcafe.com"}); r = c.getresponse(); r.read()
        assert r.status == 200 and hits == ["/api/tags"]
        deadline = time.time() + 3
        while time.time() < deadline and not any(p.endswith("release") for p, _ in calls):
            time.sleep(0.05)
        assert [p for p, _ in calls] == ["/relay/acquire", "/relay/release"] and calls[1][1] == {"lease": "L1"}
        Gate.refuse = True
        c = http.client.HTTPConnection("127.0.0.1", rs.server_address[1], timeout=10)
        c.request("GET", "/api/tags", headers={"Host": "ollama1.medianetcafe.com"}); r = c.getresponse(); r.read()
        assert r.status == 503 and hits == ["/api/tags"]          # the PC was not contacted
        c = http.client.HTTPConnection("127.0.0.1", rs.server_address[1], timeout=10)
        c.putrequest("POST", "/api/generate", skip_host=True); c.putheader("Host", "ollama1.medianetcafe.com")
        c.putheader("Content-Length", "abc"); c.endheaders()
        assert c.getresponse().status == 400
    finally:
        relay.STATE_PATH, relay.GATE_URL = old
        relay._state_cache.update(mtime=None, nodes={})
        for x in (rs, gs, ps):
            x.shutdown()


def test_hub_strips_client_pin_headers_from_the_tunnel_request():
    src = open(os.path.join(ROOT, "fleet_tunnel.py")).read()
    for h in ("x-fleet-pc", "x-fleet-target-pc", "x-fleet-controller"):
        assert f'"{h}"' in src.split("hdrs = {k: v for k, v in request.headers.items()")[1].split("\n")[0]


def test_controller_member_with_unreadable_yield_state_is_not_served():
    k = fa.knobs() if hasattr(fa, "knobs") else {}
    base = {"name": "medianet1", "online": True, "status": "approved", "ollama_ok": True, "models": [{"name": "tiny"}]}
    for bad in (None, "no", 0):
        slots, pcs, why = fa.controller_members([{**base, "yielded": bad}], "tiny", 1.0, k or {"hot_c": 80, "accept_legacy": True})
        assert slots == 0 and why["medianet1"] in ("yield state not reported", "yielded to its user")
    slots, pcs, why = fa.controller_members([{**base, "yielded": True}], "tiny", 1.0, k or {"hot_c": 80, "accept_legacy": True})
    assert why["medianet1"] == "yielded to its user"
