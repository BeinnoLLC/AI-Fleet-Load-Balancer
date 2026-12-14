"""Site controller -> hub: which PC served a request, per-PC busy state and loaded models (Live cards)."""
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import fleet_site

LOADED = [{"name": "gemma3:1b", "size_vram": 1_500_000_000, "expires_at": "2026-12-14T06:30:00Z", "digest": "x", "details": {"secret": 1}},
          {"nope": 1}, "junk", {"name": "", "size_vram": 3}]


class FakePC:
    def __init__(self):
        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers.get("content-length") or 0))
                body = b'{"response":"ok"}'
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()


def make_site(tmp_path, pcs):
    site = fleet_site.Site(str(tmp_path / "site"))
    site.pcs = pcs
    site.fst = SimpleNamespace(_read=lambda: {"nodes": {n: {"status": "approved", "token": "test-only", "role": "pc", "node_id": n} for n in pcs}},
                               audit=lambda *a, **k: None)
    return site


def pc_row(port=1, **extra):
    return {"ip": "127.0.0.1", "port": port, "ts": time.time(), "models": [{"name": "gemma3:1b", "size": 1_000_000_000}],
            "ollama_ok": True, "gpus": [{"index": 0, "name": "GTX 1650", "memory_total_mb": 4096, "memory_used_mb": 1500,
                                          "utilization_pct": 12, "temperature_c": 51}],
            "inflight": 0, "fails": 0, "open_until": 0, "vram_gb": 4.0, "loaded": LOADED, **extra}


def test_response_names_the_serving_pc(tmp_path):
    pc = FakePC()
    try:
        site = make_site(tmp_path, {"medianet3": pc_row(pc.port)})
        site.inventory_routing = lambda p: "verified"          # routing eligibility is covered elsewhere
        site.eligibility = lambda n: (True, None, None)
        status, headers, body = site.handle("POST", "/api/generate", {"content-type": "application/json"},
                                            json.dumps({"model": "gemma3:1b"}).encode())
        assert status == 200
        assert headers["x-served-by"] == "medianet3" and headers["x-fleet-pc"] == "medianet3"
        assert b"".join(body) == b'{"response":"ok"}'
    finally:
        pc.close()


def test_state_frame_carries_per_pc_busy_state_and_loaded_models(tmp_path):
    site = make_site(tmp_path, {"medianet3": pc_row(inflight=1), "medianet4": pc_row()})
    site.pcs["medianet4"]["ts"] = time.time() - 3600          # silent PC: offline
    nodes = {n["name"]: n for n in site.state_frame()["nodes"]}
    on, off = nodes["medianet3"], nodes["medianet4"]
    assert on["inflight"] == 1 and nodes["medianet3"]["online"] is True
    assert on["loaded"] == [{"name": "gemma3:1b", "size_vram": 1_500_000_000, "expires_at": "2026-12-14T06:30:00Z"}]   # junk dropped, no digest/details
    assert isinstance(on["loaded_at"], float)
    assert off["online"] is False and off["inflight"] is None and off["loaded"] is None and off["loaded_at"] is None
    assert on["gpus"][0]["temperature_c"] == 51


def test_loaded_view_is_bounded_and_header_name_is_sanitised():
    rows = [{"name": "m%d" % i + "x" * 100, "size_vram": True} for i in range(40)]
    out = fleet_site._loaded_view(rows)
    assert len(out) == 20 and all(len(r["name"]) == 60 and r["size_vram"] is None for r in out)
    assert fleet_site._loaded_view(None) == [] and fleet_site._safe_pc("a b\r\nX-Evil: 1/") == "abX-Evil1"
