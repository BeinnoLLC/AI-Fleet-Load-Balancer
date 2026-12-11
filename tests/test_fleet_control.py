"""Fleet control channel: signing, join/auth, release verification, update, rollback, and an end-to-end
simulation against a REAL front process (hub role) on a spare port with a throw-away state dir."""
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import fleet_client as fc  # noqa: E402
import fleet_node as fn  # noqa: E402
import fleet_platform as fp  # noqa: E402
import fleet_sign as fs  # noqa: E402
import fleet_update as fu  # noqa: E402

SEED = "9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60"


class Sign(unittest.TestCase):
    def test_rfc8032_vector(self):
        self.assertEqual(fs.public_key(SEED), "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a")
        sig = fs.sign(SEED, b"")
        self.assertEqual(sig, "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e065224901555fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b")
        self.assertTrue(fs.verify(fs.public_key(SEED), b"", sig))

    def test_tamper_and_wrong_key(self):
        pub = fs.public_key(SEED)
        sig = fs.sign(SEED, b"hello")
        self.assertFalse(fs.verify(pub, b"hellO", sig))
        self.assertFalse(fs.verify(fs.generate_keypair()[1], b"hello", sig))
        self.assertFalse(fs.verify(pub, b"hello", sig[:-2] + "00"))
        self.assertFalse(fs.verify(pub, b"hello", "zz"))


def mkstate():
    d = tempfile.mkdtemp(prefix="fleet-test-")
    st = fn.FleetState(os.path.join(d, "state"))
    st.init_keys()
    return d, st


class JoinAuth(unittest.TestCase):
    def setUp(self):
        self.d, self.st = mkstate()

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def test_join_requires_valid_token(self):
        with self.assertRaises(fn.FleetError) as c:
            self.st.join("fjt-nope", "vm1", "id1")
        self.assertEqual(c.exception.code, 401)

    def test_pending_until_approved_and_token_never_stored_plain_for_join(self):
        jt = self.st.create_join_token("t")
        raw = open(self.st.path).read()
        self.assertNotIn(jt, raw)  # only the hash is stored
        r = self.st.join(jt, "vm1", "id1")
        self.assertEqual(r["status"], "pending")
        n, v = self.st.node_by_token(r["node_token"])
        self.assertEqual((n, v["status"]), ("vm1", "pending"))
        self.assertTrue(self.st.set_status("vm1", "approved"))
        self.assertEqual(self.st.node_by_token(r["node_token"])[1]["status"], "approved")
        self.st.set_status("vm1", "revoked")
        self.assertEqual(self.st.node_by_token(r["node_token"])[1]["status"], "revoked")

    def test_auto_approve_single_use_and_expiry(self):
        jt = self.st.create_join_token("t", auto_approve=True, max_uses=1)
        self.assertEqual(self.st.join(jt, "vm1", "id1")["status"], "approved")
        with self.assertRaises(fn.FleetError):
            self.st.join(jt, "vm2", "id2")  # used up
        exp = self.st.create_join_token("e", ttl_s=1)
        time.sleep(1.1)
        with self.assertRaises(fn.FleetError):
            self.st.join(exp, "vm3", "id3")

    def test_name_hijack_refused_rejoin_idempotent(self):
        jt = self.st.create_join_token("t", max_uses=5)
        a = self.st.join(jt, "vm1", "idA")
        self.assertEqual(self.st.join(jt, "vm1", "idA")["node_token"], a["node_token"])
        with self.assertRaises(fn.FleetError) as c:
            self.st.join(jt, "vm1", "idB")
        self.assertEqual(c.exception.code, 409)
        with self.assertRaises(fn.FleetError):
            self.st.join(jt, "raider", "idC", static_names={"raider"})
        with self.assertRaises(fn.FleetError):
            self.st.join(jt, "Bad Name!", "idD")

    def test_admin_token_and_network_rule(self):
        tok = self.st.init_admin()
        self.assertTrue(self.st.check_admin(tok))
        self.assertFalse(self.st.check_admin("fat-wrong"))
        self.assertIsNone(self.st.init_admin())  # never re-issued silently
        self.assertTrue(fn.admin_network_ok("100.101.1.2", {}))
        self.assertTrue(fn.admin_network_ok("192.168.1.5", {}))
        self.assertFalse(fn.admin_network_ok("8.8.8.8", {}))
        self.assertFalse(fn.admin_network_ok("127.0.0.1", {"x-forwarded-for": "8.8.8.8"}))  # via proxy/Cloudflare


class Release(unittest.TestCase):
    def setUp(self):
        self.d, self.st = mkstate()
        self.src = os.path.join(self.d, "src")
        os.makedirs(self.src)
        for f in fu.CHANNELS["site-controller"]:
            os.makedirs(os.path.dirname(os.path.join(self.src, f)), exist_ok=True)
            shutil.copy(os.path.join(ROOT, f), os.path.join(self.src, f))

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def test_publish_verify_tamper(self):
        m = self.st.publish("site-controller", self.src, build=1000)
        pub = self.st.root_pubkey()
        self.assertTrue(fu.verify_manifest(m, pub, "site-controller"))
        self.assertFalse(fu.verify_manifest({**m, "sha256": "0" * 64}, pub))
        self.assertFalse(fu.verify_manifest({**m, "build": 9999}, pub))
        self.assertFalse(fu.verify_manifest(m, fs.generate_keypair()[1]))
        self.assertFalse(fu.verify_manifest(m, pub, "other-channel"))
        self.assertFalse(fu.verify_manifest({k: v for k, v in m.items() if k != "sig"}, pub))

    def test_zip_slip_rejected(self):
        z = os.path.join(self.d, "evil.zip")
        with zipfile.ZipFile(z, "w") as zf:
            zf.writestr("../escape.txt", "x")
        with self.assertRaises(ValueError):
            fu.safe_extract(z, os.path.join(self.d, "out"))
        self.assertFalse(os.path.exists(os.path.join(self.d, "escape.txt")))


def start_fake_edge(target, cf):
    """Stand-in for Cloudflare Access + NginxProxyManager: demands the service-token headers, adds the
    forwarding headers a real proxy adds (so the hub sees a proxied client), and relays the request."""
    import threading
    import urllib.error
    import urllib.request
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def handle_any(self):
            if self.headers.get("CF-Access-Client-Id") != cf["CF_ACCESS_CLIENT_ID"] or self.headers.get("CF-Access-Client-Secret") != cf["CF_ACCESS_CLIENT_SECRET"]:
                self.send_response(403); self.end_headers(); self.wfile.write(b"cf access denied"); return
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0)) or None
            hdrs = {k: v for k, v in self.headers.items() if k.lower() not in ("host", "connection", "content-length")}
            hdrs.update({"X-Forwarded-For": "203.0.113.9", "CF-Connecting-IP": "203.0.113.9", "X-Forwarded-Proto": "https", "X-Forwarded-Host": "fleet.example.test"})
            req = urllib.request.Request(target + self.path, data=body, headers=hdrs, method=self.command)
            try:
                r = urllib.request.urlopen(req, timeout=30)
            except urllib.error.HTTPError as e:
                r = e
            data = r.read()
            self.send_response(r.status if hasattr(r, "status") else r.code)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = handle_any

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


def free_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p


class E2E(unittest.TestCase):
    """Real front process as hub; this process is the site controller VM."""

    @classmethod
    def setUpClass(cls):
        cls.d = tempfile.mkdtemp(prefix="fleet-sim-")
        cls.sdir = os.path.join(cls.d, "hubstate")
        cls.st = fn.FleetState(cls.sdir)
        cls.st.init_keys()
        cls.admin = cls.st.init_admin()
        cls.src = os.path.join(cls.d, "src")
        os.makedirs(cls.src)
        for f in fu.CHANNELS["site-controller"]:
            os.makedirs(os.path.dirname(os.path.join(cls.src, f)), exist_ok=True)
            shutil.copy(os.path.join(ROOT, f), os.path.join(cls.src, f))
        cls.port = free_port()
        env = {**os.environ, "JEV_PORT": str(cls.port), "JEV_HOST": "127.0.0.1", "FLEET_ROLE": "hub", "FLEET_STATE_DIR": cls.sdir,
               "JEV_EVENT_DB": os.path.join(cls.d, "ev.db"), "ENABLE_GPU_ROUTE": "0", "OLLAMA_UPSTREAM": "http://127.0.0.1:9",
               "GPU_LEASE_FILE": os.path.join(cls.d, "lease.json"), "JEV_TLS_PORT": ""}
        py = os.path.join(ROOT, ".venv", "bin", "python")
        cls.proc = subprocess.Popen([py if os.path.exists(py) else sys.executable, os.path.join(ROOT, "ollama_front.py")], cwd=cls.d, env=env,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        cls.direct = f"http://127.0.0.1:{cls.port}"
        cls.cf = {"CF_ACCESS_CLIENT_ID": "test-id.access", "CF_ACCESS_CLIENT_SECRET": "test-secret"}
        for _ in range(60):
            try:
                if fc.http_json("GET", cls.direct + "/fleet/pubkey", timeout=2)[0] == 200:
                    break
            except Exception:
                time.sleep(0.5)
        else:
            raise RuntimeError("front did not start")
        cls.proxy, cls.url = start_fake_edge(cls.direct, cls.cf)
        # act as the VM
        cls.old = (fp.APP_ROOT, fp.DATA_DIR)
        fp.APP_ROOT, fp.DATA_DIR = os.path.join(cls.d, "app"), os.path.join(cls.d, "data")
        os.makedirs(fp.DATA_DIR)

    @classmethod
    def tearDownClass(cls):
        fp.APP_ROOT, fp.DATA_DIR = cls.old
        cls.proxy.shutdown()
        cls.proc.terminate()
        try:
            cls.proc.wait(8)
        except subprocess.TimeoutExpired:
            cls.proc.kill()
        shutil.rmtree(cls.d, ignore_errors=True)

    def admin_call(self, op, headers=None, **args):
        return fc.http_json("POST", self.url + "/fleet/admin/call", {"op": op, "args": args}) if headers is None else self._raw(op, headers, args)

    def _raw(self, op, headers, args):
        import urllib.request, urllib.error
        req = urllib.request.Request(self.direct + "/fleet/admin/call", data=json.dumps({"op": op, "args": args}).encode(), headers={"Content-Type": "application/json", **headers})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    def test_full_flow(self):
        H = {"X-Fleet-Admin": self.admin}
        # admin API: needs token; refused when it looks proxied
        self.assertEqual(self._raw("nodes", {}, {})[0], 401)
        self.assertEqual(self._raw("nodes", {**H, "X-Forwarded-For": "1.2.3.4"}, {})[0], 403)
        self.assertEqual(self._raw("nodes", H, {})[0], 200)

        # v1 installed by "install.sh"
        m1 = self.st.publish("site-controller", self.src, build=1000)
        pub = self.st.root_pubkey()
        zp = os.path.join(self.d, "v1.zip")
        code, _ = 0, fc.http_download  # (bundle pulled via the hub below once joined)
        jt = self.st.create_join_token("sim", ttl_s=600)
        cfg = {**self.cf, "FLEET_HUB_URL": self.url, "FLEET_JOIN_TOKEN": jt, "FLEET_NODE_NAME": "site-vm", "FLEET_ROLE": "site-controller"}

        # 1. join -> pending; heartbeat refused until approved
        node = fc.ensure_joined(cfg)
        self.assertEqual(node["root_pubkey"], pub)
        self.assertEqual(oct(os.stat(fc.node_file()).st_mode & 0o777), "0o600")
        self.assertEqual(fc.heartbeat_once(cfg, node)[0], 403)
        self.assertEqual(self._raw("approve", H, {"name": "site-vm"})[1]["result"], True)
        code, hb = fc.heartbeat_once(cfg, node)
        self.assertEqual(code, 200)
        self.assertEqual(hb["latest"]["version"], m1["version"])
        q = self.st.queue_command("site-vm", "diagnostics")                      # signed remote command rides the heartbeat reply
        hb2 = fc.heartbeat_once(cfg, node)[1]
        self.assertEqual([c["id"] for c in hb2["commands"]], [q["id"]])
        import fleet_remote as fr
        self.assertTrue(fr.verify_command(hb2["commands"][0], pub, "site-vm")[0])
        self.assertEqual(fc.http_json("POST", self.url + "/fleet/command_result", {"id": q["id"], "ok": True, "result": {"x": 1}}, token=node["token"], cfg=cfg)[0], 200)
        self.assertEqual(fc.http_json("POST", self.url + "/fleet/command_result", {"id": "f" * 24, "ok": True}, token=node["token"], cfg=cfg)[0], 404)
        self.assertEqual(fc.http_json("POST", self.url + "/fleet/command_result", {"id": q["id"]}, token="fnt-bad", cfg=cfg)[0], 401)
        self.assertEqual(self.st.commands(cid=q["id"])[0]["status"], "done")
        self.assertEqual(fc.heartbeat_once(cfg, node)[1]["commands"], [])
        sites = fc.http_json("GET", self.url + "/fleet/sites", cfg=cfg)[1]["sites"]
        self.assertTrue(sites[0]["online"])
        self.assertNotIn("token", json.dumps(sites))
        # revoked tokens stop working immediately
        self.st.set_status("site-vm", "revoked")
        self.assertEqual(fc.heartbeat_once(cfg, node)[0], 403)
        self.st.set_status("site-vm", "approved")

        # 2. bootstrap v1 locally
        res = fu.update(cfg, force=True, restart=lambda: None, health=lambda t: True)
        self.assertEqual(res["result"], "updated", res)
        cur = os.path.join(fp.APP_ROOT, "current")
        self.assertEqual(fu.link_target(cur), m1["version"])
        self.assertEqual(fc.current_release()["build"], 1000)
        self.assertEqual(fu.update(cfg, restart=lambda: None, health=lambda t: True)["result"], "up-to-date")

        # 3. v2 -> updated atomically, previous kept
        m2 = self.st.publish("site-controller", self.src, build=2000)
        res = fu.update(cfg, restart=lambda: None, health=lambda t: True)
        self.assertEqual((res["result"], res["to"]), ("updated", m2["version"]))
        self.assertEqual(fu.link_target(cur), m2["version"])
        self.assertEqual(fu.link_target(os.path.join(fp.APP_ROOT, "previous")), m1["version"])

        # 4. v3 fails its health check -> automatic rollback, version blacklisted, not retried
        m3 = self.st.publish("site-controller", self.src, build=3000)
        restarts = []
        res = fu.update(cfg, restart=lambda: restarts.append(1), health=lambda t: False)
        self.assertEqual(res["result"], "rolled_back")
        self.assertEqual(fu.link_target(cur), m2["version"])
        self.assertIn(m3["version"], fc.load_state()["bad_versions"])
        self.assertEqual(len(restarts), 2)  # restarted onto v3, then back onto v2
        self.assertEqual(fu.update(cfg, restart=lambda: None, health=lambda t: True)["result"], "up-to-date")
        # the site reports its last update / rollback / check to the hub (visible in /fleet/sites)
        self.assertEqual(fc.heartbeat_once(cfg, node)[0], 200)
        site = fc.http_json("GET", self.url + "/fleet/sites", cfg=cfg)[1]["sites"][0]
        self.assertEqual((site["last_update"]["result"], site["last_update"]["to"]), ("rolled_back", m2["version"]))
        self.assertEqual(site["last_check"]["result"], "up-to-date")
        self.assertIn(m3["version"], site["bad_versions"])
        self.assertEqual(site["previous"], m1["version"])

        # 5. tampered manifest / bundle are refused, current untouched
        m4 = self.st.publish("site-controller", self.src, build=4000)
        lf = os.path.join(self.sdir, "releases", "site-controller", "latest.json")
        good = open(lf).read()
        open(lf, "w").write(json.dumps({**json.loads(good), "sha256": "ab" * 32}))
        self.assertIn("INVALID", fu.update(cfg, restart=lambda: None, health=lambda t: True)["error"])
        open(lf, "w").write(good)
        bp = os.path.join(self.sdir, "releases", "site-controller", m4["version"] + ".zip")
        with open(bp, "ab") as fh:
            fh.write(b"garbage")
        self.assertIn("mismatch", fu.update(cfg, restart=lambda: None, health=lambda t: True)["error"])
        self.assertEqual(fu.link_target(cur), m2["version"])

        # 6. manual rollback
        r = fu.rollback("test", restart=lambda: None)
        self.assertTrue(r["ok"])
        self.assertEqual(fu.link_target(cur), m1["version"])

        # 7. unauthenticated release access is refused (at the hub), and the edge refuses calls without the CF token
        self.assertEqual(fc.http_json("GET", self.url + "/fleet/release/latest?channel=site-controller", cfg=cfg)[0], 401)
        self.assertEqual(fc.http_json("GET", self.url + "/fleet/release/latest?channel=site-controller", token="fnt-bogus", cfg=cfg)[0], 401)
        self.assertEqual(fc.http_json("GET", self.url + "/fleet/sites")[0], 403)
        # 8. admin is refused when the request comes through the proxy even with the right admin token + CF token
        self.assertEqual(fc.http_json("POST", self.url + "/fleet/admin/call", {"op": "nodes"}, cfg=cfg)[0], 403)
        import urllib.request as ur
        rq = ur.Request(self.url + "/fleet/admin/call", data=b'{"op":"nodes"}', headers={**fc.cf_headers(cfg), "X-Fleet-Admin": self.admin, "Content-Type": "application/json"})
        with self.assertRaises(Exception):
            ur.urlopen(rq, timeout=5)  # 403 from the hub
        # 9. bootstrap package + one-line installer are served through the edge
        bd = os.path.join(self.sdir, "bootstrap"); os.makedirs(bd, exist_ok=True)
        open(os.path.join(bd, "site-controller.zip"), "wb").write(b"PK-test"); open(os.path.join(bd, "main-key.pub"), "w").write("ssh-ed25519 AAAA test\n")
        rq = ur.Request(self.url + "/fleet/bootstrap/install", headers=fc.cf_headers(cfg))
        script = ur.urlopen(rq, timeout=5).read().decode()
        self.assertIn("https://fleet.example.test", script)  # public URL derived from X-Forwarded-Proto/Host
        self.assertNotIn("__HUB__", script)
        self.assertEqual(ur.urlopen(ur.Request(self.url + "/fleet/bootstrap/site-controller.zip", headers=fc.cf_headers(cfg)), timeout=5).read(), b"PK-test")
        self.assertEqual(self.st.audit_tail(100)[-1]["event"] != "", True)
        self.assertTrue(any(e["event"] == "join_from" and e.get("ip") == "203.0.113.9" for e in self.st.audit_tail(100)))
        audit = [e["event"] for e in self.st.audit_tail(100)]
        for ev in ("join", "node_approved", "node_revoked", "release_published"):
            self.assertIn(ev, audit)


if __name__ == "__main__":
    unittest.main()


class Gate(unittest.TestCase):
    def run_gate(self, cmd, mode="ro"):
        import fleetctl
        os.environ["SSH_ORIGINAL_COMMAND"] = cmd
        try:
            return fleetctl.main(["gate", "--mode", mode])
        finally:
            os.environ.pop("SSH_ORIGINAL_COMMAND")

    def test_ro_blocks_changes_and_shells(self):
        for bad in ("fleetctl update", "rollback", "bash -c id", "fleetctl version; id", "", "cat /etc/shadow", "fleetctl hub init"):
            self.assertEqual(self.run_gate(bad), 126, bad)

    def test_ro_allows_version(self):
        self.assertEqual(self.run_gate("fleetctl version"), 0)

    def test_rw_allows_update_check_name_only(self):
        self.assertNotEqual(self.run_gate("bash", "rw"), 0)
