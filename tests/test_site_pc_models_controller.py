"""Site controller heartbeat: each node carries its PC's own model list (fleet_site_pcmodels, 0008)."""
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import fleet_site
import fleet_site_pcmodels as pcm
NAS = [{"name": "qwen3:1.7b", "size": 1_400_000_000, "digest": "a"}, {"name": "qwen3:8b", "size": 5_200_000_000, "digest": "b"}]


# ---------------------------------------------------------------- controller side
class FakePC:
    def __init__(self, rows, token="test-only"):
        self.hits, outer = [], self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                outer.hits.append((self.path, self.headers.get("X-Fleet-Token")))
                ok = self.path == "/api/tags" and self.headers.get("X-Fleet-Token") == token and outer.rows is not None
                body = json.dumps({"models": outer.rows} if ok else {"error": "no"}).encode()
                self.send_response(200 if ok else 503)
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
        self.rows = rows
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()


def site_with(tmp_path, pcs):
    site = fleet_site.Site(str(tmp_path / "site"))
    site.pcs = pcs
    site.fst = SimpleNamespace(_read=lambda: {"nodes": {n: {"status": "approved", "token": "test-only"} for n in pcs}},
                               audit=lambda *a, **k: None)
    return site


def test_controller_reads_each_pcs_own_tags_and_heartbeat_adds_them(tmp_path):
    pc = FakePC([NAS[0]])
    try:
        site = site_with(tmp_path, {"medianet1": {"ip": "127.0.0.1", "port": pc.port, "ts": time.time(), "models": NAS,
                                                  "ollama_ok": True, "gpus": [], "inflight": 0}})
        assert pcm.probe_due(site) == ["medianet1"]
        assert pc.hits == [("/api/tags", "test-only")]
        p = site.pcs["medianet1"]
        assert p["pc_models"] == [{"name": "qwen3:1.7b", "size": 1_400_000_000, "digest": "a"}]
        at = p["pc_models_at"]
        assert pcm.probe_due(site) == []                                  # not again within FLEET_SITE_PC_MODELS_S
        pc.rows = None                                                    # the PC stops answering
        p["_pc_models_tried"] = 0
        assert pcm.probe_due(site) == [] and p["pc_models_at"] == at and "503" in p["pc_models_error"]
        fields = pcm.node_fields(site, "medianet1")
        assert fields == {"pc_models": p["pc_models"], "pc_models_at": at, "pc_models_source": "pc_ollama_tags", "pc_models_count": 1}
        frame = site.state_frame()
        n = next(x for x in frame["nodes"] if x["name"] == "medianet1")
        assert n["pc_models"] == p["pc_models"] and n["pc_models_count"] == 1
        assert "models" in frame and "models" in n                        # existing keys unchanged
    finally:
        pc.close()


def test_controller_takes_a_provenance_agents_own_list_from_sync(tmp_path):
    site = site_with(tmp_path, {"medianet1": {"ts": time.time()}})
    pcm.note_sync(site, "medianet1", {"model_inventory_source": "own_ollama", "model_inventory_status": "verified",
                                       "model_inventory_at": time.time() - 2, "models": [NAS[1]]})
    assert site.pcs["medianet1"]["pc_models_source"] == "agent_own_ollama"
    pcm.note_sync(site, "medianet1", {"model_inventory_source": None, "models": NAS})   # old agent: ignored
    assert site.pcs["medianet1"]["pc_models"][0]["name"] == "qwen3:8b"
    assert pcm.node_fields(site, "nobody") == {}
