"""Real hub front + two fake peers with one slot each: a queued request takes the first slot freed on ANY peer."""
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MODEL = "qwen3:0.6b"


def free_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p


class Peer:
    def __init__(self, name):
        self.name, self.delay, self.served = name, 0.2, []
        outer = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _json(self, obj, ctype="application/json"):
                b = (obj if isinstance(obj, bytes) else json.dumps(obj).encode())
                self.send_response(200); self.send_header("content-type", ctype)
                self.send_header("content-length", str(len(b))); self.end_headers(); self.wfile.write(b)

            def do_GET(self):
                if self.path.startswith("/gpu/status"):
                    return self._json({"gpus": [{"index": 0, "name": "NVIDIA GeForce RTX 3070", "utilization_pct": 1.0, "memory_used_mb": 500.0,
                                                 "memory_total_mb": 8192.0, "temperature_c": 45.0}],
                                       "models": [{"name": MODEL, "size": 500000000, "digest": "sha256:q"}], "num_parallel": 1})
                if self.path.startswith("/api/ps"):
                    return self._json({"models": []})
                return self._json({"models": [{"name": MODEL, "size": 500000000, "digest": "sha256:q"}]})

            def do_POST(self):
                n = int(self.headers.get("content-length") or 0)
                self.rfile.read(n)
                if self.path.startswith("/api/chat"):
                    outer.served.append(time.monotonic())
                    time.sleep(outer.delay)
                    return self._json(json.dumps({"message": {"role": "assistant", "content": outer.name}, "done": True}).encode() + b"\n",
                                      "application/x-ndjson")
                return self._json({})

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"


class FleetWideAdmission(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.d = tempfile.mkdtemp(prefix="fleet-adm-")
        cls.a, cls.b = Peer("peer-a"), Peer("peer-b")
        cls.port = free_port()
        hosts = os.path.join(cls.d, "fleet_hosts.json")
        json.dump([{"name": "home", "url": f"http://127.0.0.1:{cls.port}", "route": False},
                   {"name": "peer-a", "url": cls.a.url, "slots": 1},
                   {"name": "peer-b", "url": cls.b.url, "slots": 1}], open(hosts, "w"))
        cls.db = os.path.join(cls.d, "ev.db")
        env = {**os.environ, "JEV_PORT": str(cls.port), "JEV_HOST": "127.0.0.1", "JEV_EVENT_DB": cls.db, "ENABLE_GPU_ROUTE": "1",
               "FLEET_SELF_NAME": "home", "FLEET_HOSTS_FILE": hosts, "OLLAMA_UPSTREAM": "http://127.0.0.1:9", "GPU_POLL_INTERVAL": "1",
               "GPU_LEASE_FILE": os.path.join(cls.d, "l.json"), "JEV_TLS_PORT": "", "JEV_QUEUE_MAX_WAIT": "15", "FLEET_ROLE": "hub",
               "FLEET_STATE_DIR": os.path.join(cls.d, "state")}
        env.pop("DEVICE_SELECT", None)
        cls.proc = subprocess.Popen([os.path.join(ROOT, ".venv", "bin", "python"), os.path.join(ROOT, "ollama_front.py")],
                                    cwd=cls.d, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(80):
            try:
                fl = json.load(urllib.request.urlopen(f"http://127.0.0.1:{cls.port}/gpu/fleet", timeout=2))
                if sum(1 for h in fl.get("hosts", []) if h.get("name", "").startswith("peer") and h.get("online")) == 2:
                    break
            except Exception:
                pass
            time.sleep(0.5)
        else:
            raise RuntimeError("hub did not see both peers")
        time.sleep(1.5)

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        try:
            cls.proc.wait(8)
        except subprocess.TimeoutExpired:
            cls.proc.kill()
        shutil.rmtree(cls.d, ignore_errors=True)

    def chat(self):
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}/api/chat",
                                     data=json.dumps({"model": MODEL, "messages": [{"role": "user", "content": "hi"}], "stream": True}).encode(),
                                     headers={"Content-Type": "application/json"})
        t = time.monotonic()
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.status, r.read().decode(), time.monotonic() - t
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode(), time.monotonic() - t

    def run_round(self, slow, fast):
        slow.delay, fast.delay = 6.0, 1.0
        with ThreadPoolExecutor(3) as ex:
            first = [ex.submit(self.chat), ex.submit(self.chat)]
            time.sleep(0.5)                       # both peers now hold their only slot
            third = ex.submit(self.chat)
            results = [f.result() for f in first] + [third.result()]
        return results

    def test_queued_request_takes_first_free_slot_on_any_peer(self):
        for slow, fast in ((self.a, self.b), (self.b, self.a)):
            results = self.run_round(slow, fast)
            for status, body, _ in results:
                self.assertEqual(status, 200, body)              # never "fleet busy" while a peer frees up
            _, body, took = results[2]
            self.assertIn(fast.name, body)                    # served by the peer that freed first
            self.assertLess(took, 4.5, results)              # did not wait for the 6 s peer
        rows = sqlite3.connect(self.db).execute("SELECT why FROM events WHERE kind='routing' AND why LIKE 're-pick%'").fetchall()
        self.assertTrue(rows, "one of the rounds must have re-picked away from the scheduler's first choice")
        self.assertIn("took peer-", rows[0][0])


if __name__ == "__main__":
    unittest.main()
