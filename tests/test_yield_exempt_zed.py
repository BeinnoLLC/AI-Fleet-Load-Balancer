"""Zed requests ignore the user yield of the owner's own hosts (FLEET_YIELD_EXEMPT_HOSTS) and nobody else's.

Unit level: the helper, the planner reasons, FleetMonitor candidate filtering.
End to end: a real front with its host yielded, a Zed / non-Zed / hop request each."""
import http.server
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

import fleet_admission as fa
from gpu_monitor import FleetMonitor

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GPU24 = [{"name": "NVIDIA GeForce RTX 3090", "memory_total_mb": 24576, "memory_used_mb": 1000, "utilization_pct": 0, "temperature_c": 40}]
ZED = {"User-Agent": "Zed/0.201.5 (linux; x86_64)"}


class Helper(unittest.TestCase):
    def tearDown(self):
        os.environ.pop("FLEET_YIELD_EXEMPT_HOSTS", None)

    def test_env_default_custom_and_empty(self):
        os.environ.pop("FLEET_YIELD_EXEMPT_HOSTS", None)
        self.assertEqual(fa.yield_exempt_hosts(), frozenset({"raider", "vulcan-g0", "vulcan-g1"}))
        os.environ["FLEET_YIELD_EXEMPT_HOSTS"] = " a , b,,"
        self.assertEqual(fa.yield_exempt_hosts(), frozenset({"a", "b"}))
        os.environ["FLEET_YIELD_EXEMPT_HOSTS"] = ""
        self.assertEqual(fa.yield_exempt_hosts(), frozenset())

    def test_blocks_only_when_yielded_and_not_exempt(self):
        h = {"name": "raider", "yielded": True}
        self.assertTrue(fa.host_yield_blocks(h))                       # no exemption in scope: unchanged behaviour
        self.assertFalse(fa.host_yield_blocks({"name": "raider", "yielded": False}))
        tok = fa.YIELD_EXEMPT.set(frozenset({"raider"}))
        try:
            self.assertFalse(fa.host_yield_blocks(h))
            self.assertTrue(fa.host_yield_blocks({"name": "sonic", "yielded": True}))
            self.assertTrue(fa.host_yield_blocks({"name": "medianet", "yielded": True}))
        finally:
            fa.YIELD_EXEMPT.reset(tok)
        self.assertTrue(fa.host_yield_blocks(h))


def _pc(name, **extra):
    return {"name": name, "online": True, "status": "approved", "ollama_ok": True, "model_inventory_routing": "verified",
            "routable_models": [{"name": "qwen3:8b", "size": 5_200_000_000}],
            "gpus": [{"name": "RTX 3070", "memory_total_mb": 8192, "memory_used_mb": 500, "temperature_c": 50}], **extra}


class Planner(unittest.TestCase):
    def test_member_pcs_never_exempt_customer_active(self):
        tok = fa.YIELD_EXEMPT.set(frozenset({"raider", "vulcan-g0", "vulcan-g1"}))
        try:
            _, _, skipped = fa.controller_members(
                [_pc("medianet1", customer_active=True), _pc("medianet2", yielded=True), _pc("medianet3", user_active=True)],
                "qwen3:8b", 5.2, fa.knobs())
        finally:
            fa.YIELD_EXEMPT.reset(tok)
        self.assertEqual(skipped, {n: "yielded to its user" for n in ("medianet1", "medianet2", "medianet3")})

    def test_customer_active_stays_blocked_even_if_pc_name_is_listed(self):
        tok = fa.YIELD_EXEMPT.set(frozenset({"medianet1"}))
        try:
            _, _, skipped = fa.controller_members([_pc("medianet1", customer_active=True), _pc("medianet2", yielded=True)],
                                                  "qwen3:8b", 5.2, fa.knobs())
        finally:
            fa.YIELD_EXEMPT.reset(tok)
        self.assertEqual(skipped, {"medianet1": "yielded to its user", "medianet2": "yielded to its user"})

    def _rows(self):
        def h(name, port, **kw):
            return {"name": name, "url": f"http://{name}:{port}", "online": True, "gpu_name": "RTX 3090", "vram_total_mb": 24576,
                    "cap": 2, "models": [{"name": "qwen3:0.6b", "digest": "d", "size": 1}], "model_inventory_status": "verified",
                    "model_inventory_at": time.time(), "model_inventory_source": "own_ollama", **kw}
        return [h("sonic", 11435, yielded=True), h("vulcan-g0", 11444, yielded=True), h("raider", 11434, is_self=True, yielded=True)]

    def _urls(self, rows):
        k = {"enabled": True, "cold_s_per_gb": 2.0, "hot_c": 83.0, "self_reserve": 1, "default_hold_s": 30.0, "pc_slots": 1}
        p = fa.plan(rows, model="qwen3:0.6b", primary=rows[0]["url"], tier="light", size_gb=0.5, counts={}, loaded=set(),
                    excluded={}, remaining_s=0.5, hermes=False, k=k)
        return {n: p.report[r["url"]]["reason"] for n, r in ((r["name"], r) for r in rows)}, [u for u, _ in p.choices]

    def test_planner_only_lifts_listed_hosts(self):
        rows = self._rows()
        reasons, choices = self._urls(rows)
        self.assertEqual(choices, [])
        self.assertTrue(all(v == "yielded to its user" for v in reasons.values()))
        tok = fa.YIELD_EXEMPT.set(frozenset({"raider", "vulcan-g0", "vulcan-g1"}))
        try:
            reasons, choices = self._urls(rows)
        finally:
            fa.YIELD_EXEMPT.reset(tok)
        self.assertEqual(reasons["sonic"], "yielded to its user")
        self.assertNotEqual(reasons["raider"], "yielded to its user")
        self.assertNotEqual(reasons["vulcan-g0"], "yielded to its user")
        self.assertNotIn("http://sonic:11435", choices)
        self.assertTrue({"http://raider:11434", "http://vulcan-g0:11444"} & set(choices))


class Monitor(unittest.TestCase):
    def _mon(self, yielded):
        hosts = [{"name": n, "url": f"http://{n}:11434"} for n in ("raider", "sonic")]
        tmp = tempfile.NamedTemporaryFile("w", delete=False, suffix=".json"); json.dump(hosts, tmp); tmp.close()
        self.addCleanup(os.unlink, tmp.name)
        m = FleetMonitor(hosts_file=tmp.name, self_name="raider")
        now = time.time()
        for h in hosts:
            m.state[h["name"]] = {"url": h["url"], "gpus": GPU24, "ts": now, "reachable": True,
                                  "is_self": h["name"] == "raider", "models": None}
            m.serve_probe[h["url"]] = (now, True)
        for n in yielded:
            m.state[n].update(yielded=True, yield_until=now + 600, yield_reason="steam")
        return m

    def test_pick_host_zed_takes_yielded_exempt_host_not_sonic(self):
        m = self._mon(["raider", "sonic"])
        self.assertIsNone(m.pick_host())                                   # non-Zed: unchanged, nobody
        tok = fa.YIELD_EXEMPT.set(frozenset({"raider"}))
        try:
            for _ in range(5):
                self.assertEqual(m.pick_host(), "http://raider:11434")     # never sonic
            m2 = self._mon(["sonic"])
            self.assertEqual(m2.pick_host(), "http://raider:11434")
            m3 = self._mon(["raider", "sonic"])
        finally:
            fa.YIELD_EXEMPT.reset(tok)
        self.assertIsNone(m3.pick_host())

    def test_pick_host_only_sonic_yielded_and_exempt_set_empty(self):
        m = self._mon(["raider"])
        tok = fa.YIELD_EXEMPT.set(frozenset())
        try:
            self.assertEqual(m.pick_host(), "http://sonic:11434")          # disabled feature == today's behaviour
        finally:
            fa.YIELD_EXEMPT.reset(tok)


def _free():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _fake(host, port, name, counts):
    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a): pass
        def _send(self, code, obj):
            b = json.dumps(obj).encode()
            self.send_response(code); self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(b))); self.end_headers(); self.wfile.write(b)
        def do_GET(self):
            if self.path.startswith("/gpu/status"):
                self._send(200, {"host": name, "gpus": GPU24, "leased": False, "models": [{"name": "qwen2.5:7b", "size": 4683087332}]})
            elif self.path.startswith("/api/ps"):
                self._send(200, {"models": [{"name": "qwen2.5:7b", "size": 4683087332,
                                                "size_vram": 4683087332}]})
            elif self.path.startswith("/api/tags"): self._send(200, {"models": [{"name": "qwen2.5:7b", "size": 4683087332}]})
            else: self._send(200, {})
        def do_POST(self):
            self.rfile.read(int(self.headers.get("content-length", 0)))
            if self.path.startswith("/api/show") or self.path.startswith("/api/generate"): return self._send(200, {})
            counts[name] += 1
            self._send(200, {"id": "x", "object": "chat.completion", "model": "qwen2.5:7b",
                             "choices": [{"index": 0, "message": {"role": "assistant", "content": name.upper() + "-OK"}, "finish_reason": "stop"}]})
    s = http.server.ThreadingHTTPServer((host, port), H)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    return s


class Front:
    """A real front whose own host ("selfhost") is yielded (force file), with one healthy peer."""
    def __init__(self, exempt):
        self.front, self.local, self.peer = _free(), _free(), _free()
        self.counts = {"local": 0, "peer": 0}
        self.tmp = tempfile.mkdtemp()
        state_dir = os.path.join(self.tmp, "state")
        os.makedirs(state_dir)
        with open(os.path.join(state_dir, "settings_wizard.json"), "w") as fh:
            json.dump({"memory_guard_percent": 99}, fh)
        force = os.path.join(self.tmp, "force")
        hosts = [{"name": "selfhost", "url": f"http://127.0.0.1:{self.front}",
                  "user_yield": {"enabled": True, "sustain_s": 0, "minutes": 15, "force_file": force}},
                 {"name": "peer", "url": f"http://127.0.0.2:{self.peer}"}]
        hf = os.path.join(self.tmp, "hosts.json")
        with open(hf, "w") as fh:
            json.dump(hosts, fh)
        self.srv = [_fake("127.0.0.1", self.local, "local", self.counts), _fake("127.0.0.2", self.peer, "peer", self.counts)]
        env = {**os.environ, "OLLAMA_UPSTREAM": f"http://127.0.0.1:{self.local}", "ENABLE_GPU_ROUTE": "1",
               "FLEET_SELF_NAME": "selfhost", "FLEET_HOSTS_FILE": hf, "JEV_PORT": str(self.front), "JEV_HOST": "127.0.0.1",
               "JEV_EVENT_DB": os.path.join(self.tmp, "e.db"), "GPU_POLL_INTERVAL": "1", "JEV_V1_MAX_WAIT": "4",
               "JEV_QUEUE_MAX_WAIT": "4", "FLEET_MAX_NUM_CTX": "8192", "FLEET_YIELD_EXEMPT_HOSTS": exempt,
               "FLEET_STATE_DIR": state_dir}
        self.proc = subprocess.Popen([sys.executable, os.path.join(HERE, "ollama_front.py")], cwd=HERE, env=env,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(60):
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{self.front}/health", timeout=1); break
            except Exception:
                time.sleep(0.5)
        time.sleep(3)
        open(force, "w").close()
        for _ in range(50):
            if json.loads(self.call("/gpu/status")[2]).get("yielded"):
                break
            time.sleep(0.5)
        else:
            raise AssertionError("host never yielded")

    def call(self, path, body=None, headers=None):
        req = urllib.request.Request(f"http://127.0.0.1:{self.front}{path}", data=json.dumps(body).encode() if body is not None else None,
                                     headers={"content-type": "application/json", **(headers or {})})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.status, dict(r.headers), r.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), e.read().decode()

    def chat(self, headers=None):
        self.counts["local"] = self.counts["peer"] = 0
        return self.call("/v1/chat/completions", {"model": "qwen2.5:7b", "max_tokens": 3,
                         "messages": [{"role": "user", "content": "hi"}]}, headers)

    def kill_peer(self):
        """Peer gone: the yielded host is the only one that could serve, so any 200 proves the exemption."""
        self.srv[1].shutdown(); self.srv[1].server_close()
        time.sleep(4)

    def why(self):
        import sqlite3
        return " | ".join(r[0] or "" for r in sqlite3.connect(os.path.join(self.tmp, "e.db")).execute("SELECT why FROM events"))

    def close(self):
        self.proc.terminate()
        try: self.proc.wait(10)
        except Exception: self.proc.kill()
        for s in self.srv:
            s.shutdown()


class ZedEndToEnd(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.f = Front("selfhost")
        cls.f.kill_peer()

    @classmethod
    def tearDownClass(cls):
        cls.f.close()

    def test_zed_user_agent_is_served_by_the_yielded_exempt_host(self):
        code, _, body = self.f.chat(ZED)
        self.assertEqual(code, 200); self.assertIn("LOCAL-OK", body); self.assertEqual(self.f.counts["peer"], 0)
        self.assertIn("yield exempt (zed)", self.f.why())

    def test_x_fleet_client_zed_also_counts(self):
        code, _, body = self.f.chat({"X-Fleet-Client": "my-Zed-plugin"})
        self.assertEqual(code, 200); self.assertIn("LOCAL-OK", body)

    def test_non_zed_is_unchanged_and_refused(self):
        for h in (None, {"User-Agent": "curl/8.5"}, {"User-Agent": "Hermes/1"}, {"User-Agent": "zedd"}):
            code, _, _ = self.f.chat(h)
            self.assertEqual(code, 503); self.assertEqual(self.f.counts["local"], 0)

    def test_hop_header_honoured_only_with_hop_header(self):
        # a peer front forwarded a Zed request: both headers -> served here although yielded
        code, _, body = self.f.chat({"X-Fleet-Hop": "1", "X-Fleet-Yield-Exempt": "1"})
        self.assertEqual(code, 200); self.assertIn("LOCAL-OK", body)
        # hop without the flag (a non-Zed forward): refused, as before
        code, hdr, _ = self.f.chat({"X-Fleet-Hop": "1"})
        self.assertEqual(code, 503); self.assertEqual(self.f.counts["local"], 0)
        # the flag without the hop header is ignored, like any non-Zed request
        code, _, _ = self.f.chat({"X-Fleet-Yield-Exempt": "1"})
        self.assertEqual(code, 503); self.assertEqual(self.f.counts["local"], 0)


class ZedFeatureOff(unittest.TestCase):
    def test_empty_env_disables_the_exemption(self):
        f = Front("")
        try:
            code, _, body = f.chat(ZED)
            self.assertEqual(code, 200); self.assertIn("PEER-OK", body); self.assertEqual(f.counts["local"], 0)
            f.kill_peer()
            code, _, _ = f.chat(ZED)
            self.assertEqual(code, 503); self.assertEqual(f.counts["local"], 0)
            code, _, _ = f.chat({**ZED, "X-Fleet-Hop": "1", "X-Fleet-Yield-Exempt": "1"})
            self.assertEqual(code, 503); self.assertEqual(f.counts["local"], 0)
        finally:
            f.close()

    def test_unlisted_host_name_is_not_exempt(self):
        f = Front("raider,vulcan-g0")        # selfhost not listed
        try:
            f.kill_peer()
            code, _, _ = f.chat(ZED)
            self.assertEqual(code, 503); self.assertEqual(f.counts["local"], 0)
        finally:
            f.close()


if __name__ == "__main__":
    unittest.main()
