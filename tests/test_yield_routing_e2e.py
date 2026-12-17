"""End-to-end: a host with user activity is never served locally and never a fallback.
Starts a real front (subprocess) with a fake local backend and a fake peer front."""
import json, os, socket, subprocess, sys, tempfile, threading, time, unittest, http.server, urllib.request, urllib.error

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_PORTS = set()
def _free():
    while True:
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        if port not in _PORTS:
            _PORTS.add(port)
            return port


FRONT, LOCAL, PEER = _free(), _free(), _free()
posts = {"local": 0, "peer": 0}


def _srv(host, port, name, state):
    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a): pass
        def _send(self, code, obj):
            b = json.dumps(obj).encode()
            self.send_response(code); self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(b))); self.end_headers(); self.wfile.write(b)
        def do_GET(self):
            if self.path.startswith("/gpu/status"):
                self._send(200, {"host": name, "gpus": [{"index": 0, "name": "NVIDIA GeForce RTX 3090", "utilization_pct": 0,
                                 "memory_used_mb": 500, "memory_total_mb": 24576, "temperature_c": 40}],
                                 "leased": False, "models": [{"name": "qwen2.5:7b", "size": 4683087332}]})
            elif self.path.startswith("/api/ps"):
                self._send(200, {"models": [{"name": "qwen2.5:7b", "size": 4683087332,
                                                "size_vram": 4683087332}]})
            elif self.path.startswith("/api/tags"): self._send(200, {"models": [{"name": "qwen2.5:7b", "size": 4683087332}]})
            else: self._send(200, {})
        def do_POST(self):
            self.rfile.read(int(self.headers.get("content-length", 0)))
            if self.path.startswith("/api/show") or self.path.startswith("/api/generate"): return self._send(200, {})
            posts[name] += 1
            self._send(200, {"id": "x", "object": "chat.completion", "model": "qwen2.5:7b",
                             "choices": [{"index": 0, "message": {"role": "assistant", "content": name.upper() + "-OK"}, "finish_reason": "stop"}]})
    s = http.server.ThreadingHTTPServer((host, port), H)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    return s


def call(path, body=None, headers=None, timeout=30):
    req = urllib.request.Request(f"http://127.0.0.1:{FRONT}{path}", data=json.dumps(body).encode() if body is not None else None,
                                 headers={"content-type": "application/json", **(headers or {})})
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, dict(r.headers), r.read().decode(), time.time() - t0
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read().decode(), time.time() - t0


class YieldRouting(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.force = os.path.join(cls.tmp, "force")
        state_dir = os.path.join(cls.tmp, "state")
        os.makedirs(state_dir)
        with open(os.path.join(state_dir, "settings_wizard.json"), "w") as fh:
            json.dump({"memory_guard_percent": 99}, fh)
        hosts = [{"name": "selfhost", "url": f"http://127.0.0.1:{FRONT}",
                  "user_yield": {"enabled": True, "sustain_s": 0, "minutes": 15, "force_file": cls.force}},
                 {"name": "peer", "url": f"http://127.0.0.2:{PEER}"}]
        hf = os.path.join(cls.tmp, "hosts.json")
        with open(hf, "w") as fh:
            json.dump(hosts, fh)
        cls.local = _srv("127.0.0.1", LOCAL, "local", {})
        cls.peer = _srv("127.0.0.2", PEER, "peer", {})
        env = {**os.environ, "OLLAMA_UPSTREAM": f"http://127.0.0.1:{LOCAL}", "ENABLE_GPU_ROUTE": "1", "FLEET_SELF_NAME": "selfhost",
               "FLEET_HOSTS_FILE": hf, "JEV_PORT": str(FRONT), "JEV_HOST": "127.0.0.1", "JEV_EVENT_DB": os.path.join(cls.tmp, "e.db"),
               "GPU_POLL_INTERVAL": "1", "JEV_V1_MAX_WAIT": "4", "JEV_QUEUE_MAX_WAIT": "4", "FLEET_MAX_NUM_CTX": "8192",
               "FLEET_STATE_DIR": state_dir}
        cls.proc = subprocess.Popen([sys.executable, os.path.join(HERE, "ollama_front.py")], cwd=HERE, env=env,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(60):
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{FRONT}/health", timeout=1); break
            except Exception:
                time.sleep(0.5)
        time.sleep(3)

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        try: cls.proc.wait(10)
        except Exception: cls.proc.kill()
        cls.local.shutdown(); cls.peer.shutdown()

    def chat(self, **kw):
        return call("/v1/chat/completions", {"model": "qwen2.5:7b", "max_tokens": 3,
                    "messages": [{"role": "user", "content": "hi"}]}, **kw)

    def wait_yield(self, want, secs=25):
        for _ in range(secs * 2):
            st = json.loads(call("/gpu/status")[2])
            if bool(st.get("yielded")) == want: return st
            time.sleep(0.5)
        self.fail(f"yielded never became {want}")

    def test_1_to_6(self):
        # baseline: nobody is active -> the local host (or peer) serves
        self.wait_yield(False)
        # 1. user active here: the peer takes the work, local gets none
        open(self.force, "w").close(); st = self.wait_yield(True)
        self.assertTrue(st["user_active"] if "user_active" in st else st["yielded"])
        posts["local"] = posts["peer"] = 0
        code, hdr, body, _ = self.chat()
        self.assertEqual(code, 200); self.assertIn("PEER-OK", body); self.assertEqual(posts["local"], 0)
        # 2. peer gone (serving port dead): no other host can run it, so an immediate
        #    503 + Retry-After naming why per host, never local. (Busy peers are waited
        #    on fleet-wide instead: tests/test_fleet_admission_e2e.py YieldedHub.)
        self.peer.shutdown(); self.peer.server_close()
        time.sleep(4)
        t0 = time.time(); code, hdr, body, dt = self.chat()
        self.assertEqual(code, 503); self.assertTrue(any(k.lower() == "retry-after" for k in hdr))
        self.assertTrue(any(k.lower() == "x-fleet-yielded" for k in hdr))
        # one short line in the body (editors print it); the per-host reasons are in events.db
        self.assertIn("All GPUs that can run qwen2.5:7b are busy or reserved", body); self.assertEqual(posts["local"], 0)
        import sqlite3
        why = sqlite3.connect(os.path.join(self.tmp, "e.db")).execute(
            "SELECT scores FROM events WHERE chosen_upstream='refused' ORDER BY id DESC").fetchone()[0]
        self.assertIn("peer", why)
        # 3. forwarded by a peer (hop header): immediate 503, never local
        code, hdr, body, dt = self.chat(headers={"X-Fleet-Hop": "1"})
        self.assertEqual(code, 503); self.assertLess(dt, 3.0); self.assertEqual(posts["local"], 0)
        # 4. dashboard Test button never reaches a yielded host
        code, hdr, body, dt = call("/gpu/test", {"host": f"http://127.0.0.1:{FRONT}", "model": "qwen2.5:7b"})
        self.assertEqual(code, 409); self.assertIn("user activity", body); self.assertEqual(posts["local"], 0)
        # 5. refusals are not failures in the per-model stats
        stats = json.loads(call("/gpu/stats/models")[2])
        for row in stats["pairs"]:
            self.assertEqual(row["fail_total"], 0, row)
        # 6. activity over -> local serves again
        os.unlink(self.force); self.wait_yield(False, 40)
        code, hdr, body, dt = self.chat()
        self.assertEqual(code, 200); self.assertIn("LOCAL-OK", body)


if __name__ == "__main__":
    unittest.main()
