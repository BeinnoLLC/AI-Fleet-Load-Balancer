"""Real hub front + fake peers with one slot each.

FleetWideAdmission      : a queued request takes the first slot freed on ANY peer (legacy scheduler).
WeakestCapableAdmission : the same under DEVICE_SELECT=weakest_capable, with a trailing-slash peer URL,
                          where an all-full fleet used to 503 ("no capable device available") before
                          admission ran, and the URL mismatch double-counted a peer's slot.
YieldedHub              : this host yielded to its user: work waits fleet-wide on busy peers instead of
                          a yield 503; the 503 comes only when no other host can run the model.
"""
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
PY = os.path.join(ROOT, ".venv", "bin", "python")
PY = PY if os.path.exists(PY) else sys.executable
MODEL = "qwen3:0.6b"


def free_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p


class Peer:
    def __init__(self, name, models=(MODEL,)):
        self.name, self.delay, self.served, self.posts = name, 0.2, [], []
        self.broken = False   # True: send half a stream, then drop the connection
        self.resident = False
        self.active = self.max_active = 0
        self.lock = threading.Lock()
        outer = self
        rows = [{"name": m, "size": 500000000, "digest": "sha256:q"} for m in models]

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _json(self, obj, ctype="application/json"):
                b = (obj if isinstance(obj, bytes) else json.dumps(obj).encode())
                try:
                    self.send_response(200); self.send_header("content-type", ctype)
                    self.send_header("content-length", str(len(b))); self.end_headers(); self.wfile.write(b)
                except OSError:
                    pass

            def do_GET(self):
                if self.path.startswith("/gpu/status"):
                    return self._json({"gpus": [{"index": 0, "name": "NVIDIA GeForce RTX 3070", "utilization_pct": 1.0, "memory_used_mb": 500.0,
                                                 "memory_total_mb": 8192.0, "temperature_c": 45.0}],
                                       "models": rows, "num_parallel": 1})
                if self.path.startswith("/api/ps"):
                    return self._json({"models": ([{**rows[0], "size_vram": rows[0]["size"]}]
                                                    if outer.resident and rows else [])})
                return self._json({"models": rows})

            def do_POST(self):
                n = int(self.headers.get("content-length") or 0)
                self.rfile.read(n)
                if not self.path.startswith("/api/show"):
                    outer.posts.append(self.path)
                if self.path.startswith(("/api/chat", "/api/generate")):
                    with outer.lock:
                        outer.served.append(time.monotonic())
                        outer.active += 1
                        outer.max_active = max(outer.max_active, outer.active)
                    try:
                        time.sleep(outer.delay)
                        if outer.broken:
                            self.send_response(200); self.send_header("content-type", "application/x-ndjson")
                            self.send_header("content-length", "4096"); self.end_headers()
                            self.wfile.write(b'{"message": {"content": "par'); self.wfile.flush()
                            self.close_connection = True
                            self.connection.shutdown(socket.SHUT_RDWR)
                            return
                        return self._json(json.dumps({"message": {"role": "assistant", "content": outer.name}, "done": True}).encode() + b"\n",
                                          "application/x-ndjson")
                    finally:
                        with outer.lock:
                            outer.active -= 1
                return self._json({})

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"


class HubCase(unittest.TestCase):
    ENV: dict = {}
    TRAILING = ""
    __test__ = False

    @classmethod
    def hosts(cls):
        return [{"name": "home", "url": f"http://127.0.0.1:{cls.port}", "route": False},
                {"name": "peer-a", "url": cls.a.url + cls.TRAILING, "slots": 1},
                {"name": "peer-b", "url": cls.b.url, "slots": 1}]

    @classmethod
    def upstream(cls):
        return "http://127.0.0.1:9"

    @classmethod
    def setUpClass(cls):
        cls.d = tempfile.mkdtemp(prefix="fleet-adm-")
        cls.a, cls.b = Peer("peer-a"), Peer("peer-b")
        cls.port = free_port()
        cls.prepare()
        hosts = os.path.join(cls.d, "fleet_hosts.json")
        json.dump(cls.hosts(), open(hosts, "w"))
        cls.db = os.path.join(cls.d, "ev.db")
        env = {**os.environ, "JEV_PORT": str(cls.port), "JEV_HOST": "127.0.0.1", "JEV_EVENT_DB": cls.db, "ENABLE_GPU_ROUTE": "1",
               "FLEET_SELF_NAME": "home", "FLEET_HOSTS_FILE": hosts, "OLLAMA_UPSTREAM": cls.upstream(), "GPU_POLL_INTERVAL": "1",
               "GPU_LEASE_FILE": os.path.join(cls.d, "l.json"), "JEV_TLS_PORT": "", "JEV_QUEUE_MAX_WAIT": "15", "FLEET_ROLE": "hub",
               "FLEET_STATE_DIR": os.path.join(cls.d, "state")}
        env.pop("DEVICE_SELECT", None)
        env.update(cls.ENV)
        cls.proc = subprocess.Popen([PY, os.path.join(ROOT, "ollama_front.py")],
                                    cwd=cls.d, env=env, stdout=subprocess.DEVNULL,
                                    stderr=open(os.path.join(tempfile.gettempdir(), f"fleet-e2e-{cls.__name__}.log"), "w"))
        for _ in range(80):
            try:
                fl = json.load(urllib.request.urlopen(f"http://127.0.0.1:{cls.port}/gpu/fleet", timeout=2))
                if sum(1 for h in fl.get("hosts", []) if h.get("name", "").startswith("peer") and h.get("online")) == 2 and cls.ready():
                    break
            except Exception:
                pass
            time.sleep(0.5)
        else:
            cls.tearDownClass()
            raise RuntimeError("hub did not become ready")
        time.sleep(1.5)

    @classmethod
    def prepare(cls):
        pass

    @classmethod
    def ready(cls):
        return True

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        try:
            cls.proc.wait(8)
        except subprocess.TimeoutExpired:
            cls.proc.kill()
        shutil.rmtree(cls.d, ignore_errors=True)

    def post(self, path, body, timeout=30):
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
        t = time.monotonic()
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, r.read().decode(), time.monotonic() - t
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode(), time.monotonic() - t

    def chat(self, model=MODEL):
        return self.post("/api/chat", {"model": model, "messages": [{"role": "user", "content": "hi"}], "stream": True})

    def run_round(self, slow, fast):
        slow.delay, fast.delay = 6.0, 1.0
        with ThreadPoolExecutor(3) as ex:
            first = [ex.submit(self.chat), ex.submit(self.chat)]
            time.sleep(0.5)                       # both peers now hold their only slot
            third = ex.submit(self.chat)
            results = [f.result() for f in first] + [third.result()]
        return results

    def routes(self):
        out = {}
        for (why,) in sqlite3.connect(self.db).execute("SELECT why FROM events WHERE kind='route' ORDER BY id").fetchall():
            d = json.loads(why)
            out.setdefault(d["request_id"], []).append(d)
        return out


class FleetWideAdmission(HubCase):
    __test__ = True

    def test_queued_request_takes_first_free_slot_on_any_peer(self):
        self.a.max_active = self.b.max_active = 0
        for slow, fast in ((self.a, self.b), (self.b, self.a)):
            results = self.run_round(slow, fast)
            for status, body, _ in results:
                self.assertEqual(status, 200, body)              # never "fleet busy" while a peer frees up
            _, body, took = results[2]
            self.assertIn(fast.name, body)                    # served by the peer that freed first
            self.assertLess(took, 4.5, results)              # did not wait for the 6 s peer
        self.assertLessEqual(self.a.max_active, 1)           # one slot each: never double-booked
        if self.ENV.get("DEVICE_SELECT") == "weakest_capable":
            ups = [u for (u,) in sqlite3.connect(self.db).execute("SELECT chosen_upstream FROM events WHERE kind='routing'")]
            self.assertNotIn("shed", ups)                    # a request that queues is logged as queued
            self.assertIn("queued", ups)
        self.assertLessEqual(self.b.max_active, 1)
        rows = sqlite3.connect(self.db).execute("SELECT why FROM events WHERE kind='routing' AND why LIKE 're-pick%'").fetchall()
        self.assertTrue(rows, "one of the rounds must have re-picked away from the scheduler's first choice")
        self.assertIn("took peer-", rows[0][0])

    def test_pinned_test_request_stays_on_its_host(self):
        # A device-pinned request (dashboard Test on peer-a) while peer-a is busy:
        # it goes to peer-a only; the free peer-b receives nothing.
        self.a.delay, self.b.delay = 2.0, 0.1
        with ThreadPoolExecutor(1) as ex:
            busy = ex.submit(self.chat)
            time.sleep(0.4)
            b_before, a_before = len(self.b.posts), len(self.a.posts)
            if not self.a.active:      # the scheduler put the filler on peer-b; occupy peer-a directly
                self.skipTest("filler request did not land on peer-a")
            status, body, _ = self.post("/gpu/test", {"host": self.a.url, "model": MODEL})
            busy.result()
        self.assertEqual(len(self.b.posts), b_before, body)
        self.assertGreater(len(self.a.posts), a_before, body)

    def test_z_every_started_route_is_closed_with_a_device(self):
        # Client disconnect mid-request must still close its route row.
        self.a.delay = self.b.delay = 2.5
        s = socket.create_connection(("127.0.0.1", self.port))
        body = json.dumps({"model": MODEL, "messages": [{"role": "user", "content": "bye"}], "stream": True}).encode()
        s.sendall(b"POST /api/chat HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\nContent-Length: "
                  + str(len(body)).encode() + b"\r\n\r\n" + body)
        time.sleep(0.6)
        s.close()
        time.sleep(4.0)
        self.a.delay = self.b.delay = 0.2
        routes = self.routes()
        self.assertTrue(routes)
        for rid, evs in routes.items():
            states = [e["state"] for e in evs]
            for e in evs:
                self.assertTrue(e["device"], (rid, evs))                 # never device=null
            if "started" in states or "routed" in states:
                self.assertEqual(sum(s in ("finished", "error") for s in states), 1, (rid, states))


class WeakestCapableAdmission(FleetWideAdmission):
    ENV = {"DEVICE_SELECT": "weakest_capable"}
    TRAILING = "/"


class YieldedHub(HubCase):
    __test__ = True
    ENV = {"DEVICE_SELECT": "weakest_capable", "JEV_V1_MAX_WAIT": "15"}

    @classmethod
    def prepare(cls):
        cls.local = Peer("local", models=(MODEL, "local-only:1b"))
        cls.force = os.path.join(cls.d, "force")
        open(cls.force, "w").close()

    @classmethod
    def upstream(cls):
        return cls.local.url

    @classmethod
    def hosts(cls):
        return [{"name": "home", "url": f"http://127.0.0.1:{cls.port}", "slots": 2,
                 "user_yield": {"enabled": True, "sustain_s": 0, "minutes": 15, "force_file": cls.force}},
                {"name": "peer-a", "url": cls.a.url, "slots": 1},
                {"name": "peer-b", "url": cls.b.url, "slots": 1}]

    @classmethod
    def ready(cls):
        st = json.load(urllib.request.urlopen(f"http://127.0.0.1:{cls.port}/gpu/status", timeout=2))
        return bool(st.get("yielded"))

    def test_busy_peers_are_waited_on_not_refused(self):
        results = self.run_round(self.a, self.b)
        for status, body, _ in results:
            self.assertEqual(status, 200, body)                  # no "reserved for its user" 503
        self.assertIn("peer-b", results[2][1])
        self.assertEqual(self.local.served, [])                   # never the yielded host

    def test_model_only_on_yielded_host_gets_short_yield_503_details_in_events(self):
        status, body, took = self.chat("local-only:1b")
        self.assertEqual(status, 503, body)
        d = json.loads(body)
        # one line for editors that print the body (Zed); the per-host reasons live in events.db
        self.assertEqual(set(d), {"error"})
        self.assertRegex(d["error"], r"^All GPUs that can run local-only:1b are busy or reserved; retry in \d+ s$")
        row = sqlite3.connect(self.db).execute(
            "SELECT scores, why FROM events WHERE kind='routing' AND chosen_upstream='refused' "
            "AND model='local-only:1b' ORDER BY id DESC").fetchone()
        scores = json.loads(row[0])
        self.assertIn("peer-a", scores)
        self.assertIn("not on its verified inventory", scores["peer-a"]["reason"])
        self.assertIn("yielded to a human user", row[1])
        self.assertLess(took, 3.0)
        self.assertEqual(self.local.served, [])


class LocalServes(HubCase):
    """The ghost-row path: this host serves from its own Ollama (no registry URL for it)."""
    __test__ = True

    @classmethod
    def prepare(cls):
        cls.local = Peer("local")
        cls.local.resident = True
        state_dir = os.path.join(cls.d, "state")
        os.makedirs(state_dir, exist_ok=True)
        # This test exercises route lifecycle, not the runner's current host GPU
        # occupancy. Keep it deterministic when the developer machine happens to
        # be above the production 90% cold-load guard.
        json.dump({"memory_guard_percent": 99}, open(os.path.join(state_dir, "settings_wizard.json"), "w"))

    @classmethod
    def upstream(cls):
        return cls.local.url

    @classmethod
    def hosts(cls):
        return [{"name": "home", "url": f"http://127.0.0.1:{cls.port}", "slots": 2},
                {"name": "peer-a", "url": cls.a.url, "route": False},
                {"name": "peer-b", "url": cls.b.url, "route": False}]

    def events_of(self, kind):
        return sqlite3.connect(self.db).execute("SELECT status, why FROM events WHERE kind=? AND path='/api/chat'", (kind,)).fetchall()

    def test_streamed_success_logs_one_request_and_mid_stream_error_logs_error(self):
        before_req, before_err = len(self.events_of("request")), len(self.events_of("error"))
        status, body, _ = self.chat()
        self.assertEqual(status, 200, body)
        time.sleep(0.5)
        self.assertEqual(len(self.events_of("request")), before_req + 1)
        self.local.broken = True
        try:
            try:
                self.chat()
            except Exception:
                pass                                   # the client may see the truncated stream as an error
            time.sleep(1.0)
        finally:
            self.local.broken = False
        errs = self.events_of("error")[before_err:]
        self.assertTrue(errs, "a mid-stream upstream failure must log an error event")
        self.assertTrue(any("upstream stream failed" in (w or "") or "disconnected" in (w or "") for _, w in errs), errs)
        self.assertEqual(len(self.events_of("request")), before_req + 1)

    def test_local_route_rows_name_the_device_and_finish(self):
        status, body, _ = self.chat()
        self.assertEqual(status, 200, body)
        self.assertIn("local", body)
        time.sleep(0.5)
        routes = self.routes()
        self.assertTrue(routes)
        for rid, evs in routes.items():
            self.assertEqual({e["device"] for e in evs}, {"server:home"}, evs)
            self.assertEqual([e["state"] for e in evs][-1], "finished", evs)


if __name__ == "__main__":
    unittest.main()
