"""Tunnel simulation: a real hub front (ENABLE_GPU_ROUTE=1), a 'site controller' dialing out over a WebSocket,
and a fake Ollama behind the site. A client request to the HUB's /api/chat must travel hub -> tunnel -> site -> fake PC."""
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import fleet_node as fn  # noqa: E402
import fleet_tunnel as ft  # noqa: E402


def free_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p


class TunnelSim(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.d = tempfile.mkdtemp(prefix="fleet-tun-")
        sd = os.path.join(cls.d, "state")
        cls.st = fn.FleetState(sd); cls.st.init_keys()
        jt = cls.st.create_join_token("t", auto_approve=True)
        cls.tok = cls.st.join(jt, "site-a", "id1", role="site-controller")["node_token"]
        cls.port = free_port()
        hosts = os.path.join(cls.d, "fleet_hosts.json")
        json.dump([{"name": "home", "url": f"http://127.0.0.1:{cls.port}", "route": False}], open(hosts, "w"))
        env = {**os.environ, "JEV_PORT": str(cls.port), "JEV_HOST": "127.0.0.1", "FLEET_ROLE": "hub", "FLEET_STATE_DIR": sd,
               "JEV_EVENT_DB": os.path.join(cls.d, "ev.db"), "ENABLE_GPU_ROUTE": "1", "FLEET_SELF_NAME": "home", "FLEET_HOSTS_FILE": hosts,
               "OLLAMA_UPSTREAM": "http://127.0.0.1:9", "GPU_LEASE_FILE": os.path.join(cls.d, "l.json"), "JEV_TLS_PORT": ""}
        py = os.path.join(ROOT, ".venv", "bin", "python")
        cls.proc = subprocess.Popen([py, os.path.join(ROOT, "ollama_front.py")], cwd=cls.d, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(60):
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{cls.port}/fleet/pubkey", timeout=2); break
            except Exception:
                time.sleep(0.5)
        else:
            raise RuntimeError("hub did not start")
        cls.seen = []

        def handler(method, path, headers, body):
            cls.seen.append((method, path, headers.get("x-fleet-hop")))
            if path == "/api/ps":
                return 200, {"content-type": "application/json"}, iter([b'{"models":[]}'])
            if path.startswith("/api/chat"):
                def gen():
                    for i in range(3):
                        yield (json.dumps({"message": {"content": f"tok{i}"}, "done": i == 2}) + "\n").encode()
                return 200, {"content-type": "application/x-ndjson"}, gen()
            return 404, {}, iter([b"{}"])

        gpus = [{"index": 0, "name": "NVIDIA GeForce RTX 3070", "utilization_pct": 3.0, "memory_used_mb": 500.0, "memory_total_mb": 8192.0, "temperature_c": 45.0}]
        cls.tc = ft.TunnelClient(f"ws://127.0.0.1:{cls.port}/fleet/tunnel", {"Authorization": f"Bearer {cls.tok}"}, handler,
                                 lambda: {"gpus": gpus, "models": [{"name": "qwen2.5:3b", "size": 1900000000}], "slots": 2, "yielded": False, "nodes": [{"name": "pc1", "online": True, "ollama_ok": True, "gpus": gpus}]},
                                 state_every=1.0)
        cls.tc.start()

    @classmethod
    def tearDownClass(cls):
        cls.tc.stop.set()
        cls.proc.terminate()
        try:
            cls.proc.wait(8)
        except subprocess.TimeoutExpired:
            cls.proc.kill()
        shutil.rmtree(cls.d, ignore_errors=True)

    def test_unapproved_or_wrong_token_refused(self):
        import fleet_ws
        with self.assertRaises(Exception):
            fleet_ws.WSClient.connect(f"ws://127.0.0.1:{self.port}/fleet/tunnel", {"Authorization": "Bearer fnt-bad"})

    def test_request_routed_through_tunnel(self):
        for _ in range(30):
            fl = json.load(urllib.request.urlopen(f"http://127.0.0.1:{self.port}/gpu/fleet", timeout=5))
            h = [x for x in fl["hosts"] if x["name"] == "site-a"]
            if h and h[0]["online"]:
                break
            time.sleep(0.5)
        self.assertTrue(h and h[0]["online"], fl)
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}/api/chat", data=json.dumps({"model": "qwen2.5:3b", "messages": [{"role": "user", "content": "hi"}], "stream": True}).encode(),
                                     headers={"Content-Type": "application/json"})
        body = urllib.request.urlopen(req, timeout=30).read().decode()
        self.assertIn("tok0", body)
        self.assertIn("tok2", body)
        self.assertTrue(any(p.startswith("/api/chat") and hop for _, p, hop in self.seen), self.seen)  # hub marked it as forwarded

    def test_state_frames_do_not_wipe_heartbeat_facts(self):
        hb = {"version": "v9", "stats": {"disk": {"/": {"free_gb": 42.0}}, "mem_mb": {"available": 1234, "total": 3000}},
              "last_update": {"result": "updated", "to": "v9"}, "reachable_nodes": []}
        rq = urllib.request.Request(f"http://127.0.0.1:{self.port}/fleet/heartbeat", data=json.dumps(hb).encode(), method="POST",
                                    headers={"Content-Type": "application/json", "Authorization": f"Bearer {self.tok}"})
        urllib.request.urlopen(rq, timeout=5).read()
        time.sleep(2.6)                                           # >= 2 state frames after the heartbeat
        site = [x for x in json.load(urllib.request.urlopen(f"http://127.0.0.1:{self.port}/fleet/sites", timeout=5))["sites"] if x["name"] == "site-a"][0]
        self.assertEqual(site["disk_free_gb"], 42.0); self.assertEqual(site["mem_available_mb"], 1234)
        self.assertEqual(site["last_update"]["result"], "updated")


if __name__ == "__main__":
    unittest.main()
