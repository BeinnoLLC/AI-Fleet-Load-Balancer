"""Site simulation: VM site service + fake PCs (node agent + fake Ollama), router, yield, jobs, Gizmo connector, creds, local API."""
import hashlib
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import fleet_gizmo as fg  # noqa: E402
import fleet_models as fm  # noqa: E402
import fleet_nodeagent as na  # noqa: E402
import fleet_platform as fp  # noqa: E402
import fleet_site as fsite  # noqa: E402
import fleet_siteapi as api  # noqa: E402

GPU8 = json.dumps([{"index": 0, "name": "NVIDIA GeForce RTX 3070", "memory_total_mb": 8192.0, "memory_used_mb": 300.0, "utilization_pct": 1.0, "temperature_c": 40.0}])


def port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p


def fake_model(store, name, size):
    cfg = b'{"model_format":"gguf"}'
    layer = os.urandom(size)
    digs = []
    os.makedirs(os.path.join(store, "blobs"), exist_ok=True)
    for b in (cfg, layer):
        h = hashlib.sha256(b).hexdigest()
        open(os.path.join(store, "blobs", "sha256-" + h), "wb").write(b)
        digs.append((h, len(b)))
    m = {"schemaVersion": 2, "config": {"digest": "sha256:" + digs[0][0], "size": digs[0][1]}, "layers": [{"digest": "sha256:" + digs[1][0], "size": digs[1][1]}]}
    mp = fm.manifest_path(store, name)
    os.makedirs(os.path.dirname(mp), exist_ok=True)
    json.dump(m, open(mp, "w"))


def fake_ollama(store, log):
    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        def log_message(self, *a): pass
        def _j(self, o):
            b = json.dumps(o).encode(); self.send_response(200); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
        def do_GET(self):
            if self.path == "/api/tags": return self._j({"models": [{"name": m["name"], "size": m["size"]} for m in fm.local_models(store)]})
            return self._j({"models": []})
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
            log.append((self.path, body))
            if self.path == "/api/chat":
                data = b"".join((json.dumps({"message": {"content": f"t{i}"}, "done": i == 2}) + "\n").encode() for i in range(3))
                self.send_response(200); self.send_header("Content-Type", "application/x-ndjson"); self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data)
            else:
                self._j({})
    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


class SiteSim(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.d = tempfile.mkdtemp(prefix="site-sim-")
        cls.old = (fp.DATA_DIR, fp.CONF_FILE)
        fp.DATA_DIR = os.path.join(cls.d, "data"); fp.CONF_FILE = os.path.join(cls.d, "etc", "site.env")
        os.makedirs(fp.DATA_DIR); os.makedirs(os.path.dirname(fp.CONF_FILE))
        cls.site = fsite.Site(os.path.join(cls.d, "site"))
        cls.site.profiles = lambda: [{"min_vram_gb": 7, "models": ["qwen2.5:7b", "qwen2.5:3b"], "ctx": 8192}, {"min_vram_gb": 0, "models": ["qwen2.5:3b"], "ctx": 8192}]
        fake_model(cls.site.store, "qwen2.5:3b", 200_000)
        fake_model(cls.site.store, "qwen2.5:7b", 600_000)
        cls.lan_port = port()
        cls.lan = fsite.serve_lan(cls.site, cls.lan_port, "127.0.0.1")
        cls.url = f"http://127.0.0.1:{cls.lan_port}"

    @classmethod
    def tearDownClass(cls):
        cls.lan.shutdown()
        fp.DATA_DIR, fp.CONF_FILE = cls.old
        shutil.rmtree(cls.d, ignore_errors=True)

    def start_pc(self, host, kbps=0):
        work = os.path.join(self.d, host)
        os.makedirs(work, exist_ok=True)
        log = []
        oll = fake_ollama(os.path.join(work, "models"), log)
        p = port()
        cfg = {"FLEET_SITE_URL": self.url, "FLEET_NODE_DIR": work, "OLLAMA_MODELS": os.path.join(work, "models"), "OLLAMA_URL": f"http://127.0.0.1:{oll.server_address[1]}",
               "FLEET_SERVE_PORT": str(p), "FLEET_ALLOW_FROM": "127.0.0.1", "FLEET_FAKE_GPUS": GPU8, "FLEET_SYNC_S": "0.3", "FLEET_COPY_KBPS": str(kbps)}
        a = na.Agent(cfg)
        a.name_override = host
        a.ystate.sampler = lambda: []
        a.ystate.session_fn = lambda: False
        a.work = work
        t0 = time.time()
        threading.Thread(target=a.run, daemon=True).start()
        return a, oll, log, t0

    def wait(self, fn, timeout=15):
        end = time.time() + timeout
        while time.time() < end:
            v = fn()
            if v:
                return v
            time.sleep(0.1)
        self.fail("timeout")

    def test_full_pc_lifecycle(self):
        socket.gethostname = lambda: "pc-test"
        a, oll, log, t0 = self.start_pc("pc-test")
        site = self.site
        self.wait(lambda: "pc-test" in site.fst._read()["nodes"])
        self.assertEqual(site.fst._read()["nodes"]["pc-test"]["status"], "pending")          # unknown PCs wait for the panel
        self.assertIsNone(site.pick("qwen2.5:3b"))                                           # never routed while pending
        # panel: Install -> approve + install flag (no Gizmo creds in this test: the flag is still set)
        class NoCreds:
            def get(self): return None
        ap = api.Api(site, NoCreds(), ("127.0.0.1", "127.0.0.1"))
        res = ap.install("pc-test")
        self.assertTrue(res["install_flag"]); self.assertIn("error", res["gizmo_task"])
        # smallest model first, copied from the VM cache with sha256 verification
        self.wait(lambda: a.first_model_at is not None)
        self.assertTrue(fm.have(a.store, "qwen2.5:3b"))
        self.wait(lambda: fm.have(a.store, "qwen2.5:7b"))
        print(f"\nboot -> first model on PC: {a.first_model_at:.2f}s (fake 0.2 MB model, LAN loopback)")
        self.assertEqual(site.config_for(8)["models"], ["qwen2.5:3b", "qwen2.5:7b"])        # smallest first
        self.assertEqual(site.config_for(6)["models"], ["qwen2.5:3b"])                         # 6 GB card: 3B only
        self.assertFalse(any(fsite.FORBIDDEN.match(m) for m in site.needed_models()))
        # eligibility = Gizmo says locked AND no session (settled); nothing else is consulted
        site.meta["settings"]["settle_s"] = 0
        def gz(locked=True, session=False, known=True, user=None):
            site.update_gizmo([{"name": "pc-test", "ip": "127.0.0.1", "locked": locked, "session": session, "session_user": user, "known": known, "off": False,
                                "out_of_order": False, "state": None, "fields": {}, "raw_status": {}}])
        self.assertIsNone(site.pick("qwen2.5:3b"))                                           # no Gizmo data yet: fail closed
        site.gizmo_failed("credentials not set", configured=False)
        self.assertIn("fail closed", site.eligibility("pc-test")[1])
        gz()
        # wait until both the site and the PC agent have processed the eligible state
        self.wait(lambda: site.pick("qwen2.5:3b") and not a.gizmo_yield)
        # routed inference through router -> agent proxy -> fake ollama (token enforced, ctx clamped)
        st, hdrs, it = site.handle("POST", "/api/chat", {"content-type": "application/json"}, json.dumps({"model": "qwen2.5:3b", "options": {"num_ctx": 131072}}).encode())
        body = b"".join(it).decode()
        self.assertEqual(st, 200); self.assertIn("t2", body)
        chat = [b for p, b in log if p == "/api/chat"][-1]
        self.assertEqual(chat["options"]["num_ctx"], 8192)
        st, _, it = site.handle("POST", "/api/chat", {}, json.dumps({"model": "glm-4.7-flash"}).encode())
        self.assertEqual(st, 503)                                                              # glm is nowhere: never pulled, never routed
        # nobody but the site (with the token) may talk to the PC proxy; pulls are blocked
        for hdr in ({}, {"X-Fleet-Token": "wrong"}):
            rq = urllib.request.Request(f"http://127.0.0.1:{a.port}/api/tags", headers=hdr)
            with self.assertRaises(urllib.error.HTTPError) as c:
                urllib.request.urlopen(rq, timeout=5)
            self.assertEqual(c.exception.code, 403)
        rq = urllib.request.Request(f"http://127.0.0.1:{a.port}/api/pull", data=b"{}", headers={"X-Fleet-Token": a.token})
        with self.assertRaises(urllib.error.HTTPError) as c:
            urllib.request.urlopen(rq, timeout=5)
        self.assertEqual(c.exception.code, 403)
        # user activity => yield (15 min), models unloaded, never routed, reported with hub field names
        open(os.path.join(a.work, "force-yield"), "w").write("1")
        self.wait(lambda: a.yielded)
        self.wait(lambda: site.effective_yield("pc-test", site.pcs["pc-test"]))
        self.assertIsNone(site.pick("qwen2.5:3b"))
        st, _, it = site.handle("POST", "/api/chat", {}, json.dumps({"model": "qwen2.5:3b"}).encode())
        self.assertEqual(st, 503)
        pc = [p for p in site.pc_list() if p["name"] == "pc-test"][0]
        self.assertTrue(pc["yielded"]); self.assertIn("forced", pc["yield_reason"]); self.assertIsNotNone(pc["yield_until"])
        self.assertFalse(site.state_frame()["slots"])                                          # site advertises no capacity to the hub
        os.remove(os.path.join(a.work, "force-yield"))
        a.ystate.until = 0  # fast-forward the 15 min window
        self.wait(lambda: not a.yielded)
        # Gizmo rules: session, unlocked, unknown, unreachable -> not eligible; settle delay after becoming eligible
        gz(); self.wait(lambda: site.pick("qwen2.5:3b"))
        gz(locked=False, session=False); self.assertEqual(site.pick("qwen2.5:3b"), "pc-test")   # default: the lock does not block
        site.meta["settings"]["require_locked"] = True
        self.assertIsNone(site.pick("qwen2.5:3b")); self.assertIn("not locked", site.eligibility("pc-test")[1])
        site.meta["settings"]["require_locked"] = False                                       # lock requirement off: unlocked + no session is fine
        gz(locked=False, session=False); self.assertEqual(site.pick("qwen2.5:3b"), "pc-test")
        gz(locked=False, session=True); self.assertIsNone(site.pick("qwen2.5:3b"))             # a session still blocks
        site.meta["settings"]["require_locked"] = True
        self.assertEqual(fsite.gz_key("MEDIANET 1"), "medianet1"); self.assertEqual(fg.derive_ip("MEDIANET 1"), "192.168.1.101"); self.assertEqual(fg.derive_ip("MEDIANET10"), "192.168.1.110")
        gz(locked=True, session=True, user="bob"); self.assertIsNone(site.pick("qwen2.5:3b")); self.assertIn("bob", site.eligibility("pc-test")[1])
        pc = [p for p in site.pc_list() if p["name"] == "pc-test"][0]
        self.assertTrue(pc["yielded"]); self.assertIn("Gizmo session", pc["yield_reason"]); self.assertEqual(pc["gizmo"]["user"], "bob")
        self.wait(lambda: a.gizmo_yield)                                                      # the PC itself stops too (unload + abort)
        gz(known=False); self.assertIsNone(site.pick("qwen2.5:3b")); self.assertIn("unknown", site.eligibility("pc-test")[1])
        site.meta["settings"]["settle_s"] = 1
        gz(); self.assertIsNone(site.pick("qwen2.5:3b")); self.assertIn("settling", site.eligibility("pc-test")[1])
        time.sleep(1.2); self.assertEqual(site.pick("qwen2.5:3b"), "pc-test")
        site.gizmo_ok_ts -= 60                                                                # Gizmo went silent
        self.assertIsNone(site.pick("qwen2.5:3b")); self.assertIn("unreachable", site.eligibility("pc-test")[1])
        site.meta["settings"]["settle_s"] = 0; gz(); self.wait(lambda: not a.gizmo_yield)
        nd = [x for x in site.state_frame()["nodes"] if x["name"] == "pc-test"][0]
        for k in ("ip", "gpu", "models", "yielded", "yield_reason", "locked", "session_user", "customer_active", "agent", "last_enroll_s_ago"):
            self.assertIn(k, nd)
        # no secret in the frame: neither the PC's token value nor any token-named key (pc_last_job's
        # tokens_per_s is a speed figure, so the check is on the value and on key names, not on the substring)
        self.assertNotIn(site.fst._read()["nodes"]["pc-test"]["token"], json.dumps(nd))
        self.assertFalse([k for k in nd if "token" in k.lower()])
        # an in-flight request is cut the moment the PC stops being eligible
        import http.client as hc
        c = hc.HTTPConnection("127.0.0.1", 1); site.conns.setdefault("pc-test", set()).add(c)
        closed = []
        c.close = lambda: closed.append(1)
        gz(locked=True, session=True); self.assertTrue(closed)
        gz()
        # jobs: diagnostic, logs, remove
        j = site.add_job("pc-test", "diagnostic")
        self.wait(lambda: site.jobs[j["id"]]["status"] == "done")
        self.assertTrue(site.jobs[j["id"]]["result"]["status"]["ollama_ok"])
        with self.assertRaises(Exception):
            site.add_job("pc-test", "run_script")                                              # no arbitrary exec
        ap.remove("pc-test")
        self.wait(lambda: a.removed)
        self.assertTrue(os.path.exists(os.path.join(a.work, "remove.flag")))
        self.assertFalse(site.meta["install"]["pc-test"])


class InstallMatch(unittest.TestCase):
    def test_flag_by_gizmo_name_matches_pc_by_ip(self):
        d = tempfile.mkdtemp(prefix="site-inst-")
        old = (fp.DATA_DIR, fp.CONF_FILE)
        try:
            fp.DATA_DIR = os.path.join(d, "data"); fp.CONF_FILE = os.path.join(d, "etc", "site.env")
            os.makedirs(fp.DATA_DIR); os.makedirs(os.path.dirname(fp.CONF_FILE))
            s = fsite.Site(os.path.join(d, "site"))
            s.gizmo = {"medianet4": {"ip": "192.168.1.104"}, "medianet5": {"ip": "192.168.1.105"}}
            s.meta["install"]["medianet4"] = True
            self.assertTrue(s.install_wanted("desktop-ab12cd", "192.168.1.104"))   # Windows name differs from Gizmo name
            self.assertFalse(s.install_wanted("desktop-ef34gh", "192.168.1.105"))  # medianet5 not flagged
            self.assertFalse(s.install_wanted("desktop-ab12cd", ""))
            r = s.enroll({"hostname": "DESKTOP-AB12CD", "mac": "aa:bb"}, "192.168.1.104")
            self.assertTrue(r["install"]); self.assertEqual(r["status"], "approved")
            r5 = s.enroll({"hostname": "DESKTOP-EF34GH", "mac": "cc:dd"}, "192.168.1.105")
            self.assertFalse(r5["install"]); self.assertEqual(r5["status"], "pending")
        finally:
            fp.DATA_DIR, fp.CONF_FILE = old
            shutil.rmtree(d, ignore_errors=True)


class FakeGizmo(BaseHTTPRequestHandler):
    tasks, ctasks = [], []
    def log_message(self, *a): pass
    def _j(self, o, code=200):
        b = json.dumps(o).encode(); self.send_response(code); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def _body(self): return json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
    def do_GET(self):
        p = self.path.split("?", 1)[0]
        if p == "/openapi/v3.json":
            # like the real Gizmo v3: integer enums described only in prose, and no PowerShell script type
            return self._j({"components": {"schemas": {"ScriptTypes": {"type": "integer", "description": "Values: 0 = Batch, 1 = VbScript, 2 = AutoItScript, 3 = RegistryScript"},
                            "ClientTaskActivationType": {"type": "integer", "description": "Values: 1 = Startup, 2 = Shutdown, 4 = Login, 8 = Logout"}}},
                            "paths": {"/api/v3/hosts/{id}/lock/{value}": {"post": {"operationId": "LockHost", "summary": "Lock host"}},
                                      "/api/v3/hosts/{id}/execute": {"post": {"operationId": "ExecuteOnHost", "summary": "Run a command on the host"}}}})
        if p == "/openapi/v3.json" and False: return
        if p == "/api/v3/tasks": return self._j({"result": {"data": [{"Type": 1, "Model": {"Id": t["id"], "Name": t.get("name"), "Type": t.get("type"), "Script": t.get("script")}} for t in self.tasks]}})
        if p == "/api/v3/clienttasks": return self._j({"result": self.ctasks})
        if p == "/api/v3/hosts": return self._j({"result": [{"id": 1, "name": "PC1", "ipAddress": "192.168.1.101"}, {"id": 2, "name": "PC2", "ipAddress": "192.168.1.102"}]})
        if p == "/api/v3/hosts/status": return self._j({"result": [{"hostId": 1, "number": 1, "name": "MEDIANET1", "isLocked": True, "isConnected": True, "isOutOfOrder": False, "isInMaintenance": False, "sessions": []}, {"hostId": 2, "number": 2, "name": "MEDIANET2", "isLocked": False, "isConnected": True, "isOutOfOrder": False, "isInMaintenance": False, "sessions": [{"userId": 5, "username": "bob", "state": 1}]}, {"hostId": 3, "number": 3, "name": "MEDIANET3", "isLocked": True, "isConnected": False, "isOutOfOrder": False, "isInMaintenance": False, "sessions": []}]})
        self._j({}, 404)
    def do_POST(self):
        if not self.headers.get("Authorization", "").startswith("Basic "): return self._j({}, 401)   # reads are anonymous, task changes need a login
        b = self._body()
        if self.path == "/api/v3/tasks/script":
            t = {"id": len(self.tasks) + 1, **b}; self.tasks.append(t); return self._j({"result": t})
        if self.path == "/api/v3/clienttasks":
            c = {"id": len(self.ctasks) + 10, **b}; self.ctasks.append(c); return self._j({"result": c})
        self._j({}, 404)
    def do_PUT(self):
        if not self.headers.get("Authorization", "").startswith("Basic "): return self._j({}, 401)
        b = self._body(); p = self.path
        if p.startswith("/api/v3/tasks/"):
            for t in self.tasks:
                if p.startswith(f"/api/v3/tasks/{t['id']}/"): t.update(b); return self._j({})
        for c in self.ctasks:
            if p == f"/api/v3/clienttasks/{c['id']}/enable": c["isEnabled"] = True; return self._j({})
            if p == f"/api/v3/clienttasks/{c['id']}/disable": c["isEnabled"] = False; return self._j({})
        self._j({}, 404)


class GizmoAndCreds(unittest.TestCase):
    def test_connector_idempotent_enable_disable_hosts(self):
        FakeGizmo.tasks, FakeGizmo.ctasks = [], []
        srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeGizmo)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        g = fg.Gizmo(f"http://127.0.0.1:{srv.server_address[1]}", "op", "pw")
        r = g.ensure_enroll_task("script-v1")
        r2 = g.ensure_enroll_task("script-v2")                                  # update, no duplicates
        self.assertEqual((len(FakeGizmo.tasks), len(FakeGizmo.ctasks)), (1, 2))
        # no PowerShell type on this Gizmo: Batch (0) wrapper that runs the script via -EncodedCommand
        self.assertEqual(FakeGizmo.tasks[0]["type"], 0); self.assertTrue(FakeGizmo.tasks[0]["script"].startswith("@echo off"))
        import base64; enc = FakeGizmo.tasks[0]["script"].split()[-1]
        self.assertEqual(base64.b64decode(enc).decode("utf-16-le"), "script-v2")
        self.assertEqual(sorted(c["activation"] for c in FakeGizmo.ctasks), [1, 4])       # Startup, Login
        self.assertTrue(all(c["isEnabled"] for c in FakeGizmo.ctasks))
        g.set_enabled(False)
        self.assertFalse(any(c["isEnabled"] for c in FakeGizmo.ctasks))
        cands = g.exec_candidates()
        self.assertEqual([c["path"] for c in cands], ["/api/v3/hosts/{id}/execute"])
        hs = g.hosts()
        self.assertEqual([(h["name"], h["locked"], h["session"], h["known"], fg.rule_eligible(h), h["ip"]) for h in hs],
                         [("MEDIANET1", True, False, True, True, "192.168.1.101"), ("MEDIANET2", False, True, True, False, "192.168.1.102"), ("MEDIANET3", True, False, True, False, "192.168.1.103")])
        # anonymous: reads work, creating the task needs a login and the error names the operation
        anon = fg.Gizmo(f"http://127.0.0.1:{srv.server_address[1]}")
        self.assertEqual(len(anon.hosts()), 3)
        with self.assertRaises(fg.GizmoAuthError) as ctx:
            anon.ensure_enroll_task("x")
        self.assertIn("/api/v3/tasks", ctx.exception.op); self.assertEqual(ctx.exception.status, 401)
        pr = fg.probe_anonymous(f"http://127.0.0.1:{srv.server_address[1]}")
        self.assertEqual(pr["checks"]["hosts_status"]["status"], 200)
        self.assertEqual(pr["checks"]["hosts_status"]["summary"], {"hosts": 3, "connected": 2, "locked": 2, "with_session": 1, "out_of_order": 0, "maintenance": 0, "eligible_by_rule": 1, "eligible_if_locked_required": 1, "unreadable": 0})
        self.assertTrue(pr["conclusion"]["task_create_needs_auth"] is True)
        self.assertNotIn("bob", json.dumps(pr))                                       # no personal data in the probe result
        self.assertIn("sessions", pr["checks"]["hosts_status"]["fields"])
        # whole path without credentials: poll -> site view keyed by name, IPs from MEDIANETn, panel rows merged by IP
        import tempfile as _tf
        dd = _tf.mkdtemp()
        os.environ["FLEET_API_TOKEN_FILE"] = dd + "/tok"; os.environ["FLEET_GIZMO_URL"] = f"http://127.0.0.1:{srv.server_address[1]}"
        try:
            ap = api.Api(fsite.Site(dd + "/s"), fg.Creds(dd + "/g", dd + "/k"), ("192.168.1.101", "192.168.1.103"))
            ap.refresh_gizmo()
            self.assertEqual(ap.site.gizmo["median" + "et1"]["ip"], "192.168.1.101")
            rows = {r["name"]: r for r in ap.pcs()}
            self.assertTrue(rows["medianet1"]["gizmo"]["locked"] and rows["medianet2"]["gizmo"]["session"])
            self.assertEqual(ap.gizmo_status()["mode"], "anonymous"); self.assertEqual(ap.gizmo_status()["eligible_by_rule"], 1)
            res = ap.install("medianet1")                                                     # task creation needs a login: says exactly which operation
            self.assertTrue(res["gizmo_task"]["needs_credentials"]); self.assertIn("/api/v3/tasks", res["gizmo_task"]["operation"])
            self.assertTrue(ap.gizmo_status()["needs_credentials"])
        finally:
            del os.environ["FLEET_GIZMO_URL"]; shutil.rmtree(dd, ignore_errors=True)
        srv.shutdown()

    def test_creds_encrypted_at_rest(self):
        d = tempfile.mkdtemp()
        c = fg.Creds(d + "/g.enc", d + "/k")
        c.set("http://gizmo", "operator", "s3cret-pass")
        raw = open(d + "/g.enc").read()
        self.assertNotIn("s3cret", raw); self.assertNotIn("operator", raw)
        self.assertEqual(c.get()["password"], "s3cret-pass")
        self.assertEqual(oct(os.stat(d + "/g.enc").st_mode & 0o777), "0o600")
        shutil.rmtree(d)


class LocalApi(unittest.TestCase):
    def test_token_host_check_and_endpoints(self):
        d = tempfile.mkdtemp()
        os.environ["FLEET_API_TOKEN_FILE"] = d + "/tok"
        site = fsite.Site(d + "/site")
        a = api.Api(site, fg.Creds(d + "/g.enc", d + "/k"), ("127.0.0.1", "127.0.0.1"))
        srv = api.serve_api(a, 0)
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        def call(m, p, body=None, hdr=None):
            rq = urllib.request.Request(base + p, data=json.dumps(body).encode() if body is not None else None, method=m, headers={"Content-Type": "application/json", **(hdr or {})})
            try:
                with urllib.request.urlopen(rq, timeout=10) as r: return r.status, json.loads(r.read() or b"{}")
            except urllib.error.HTTPError as e: return e.code, json.loads(e.read() or b"{}")
        self.assertEqual(call("GET", "/v1/pcs")[0], 401)
        H = {"X-Fleet-Api": a.token}
        self.assertEqual(call("GET", "/v1/pcs", hdr=H)[0], 200)
        self.assertEqual(call("PUT", "/v1/gizmo/credentials", {"url": "http://x", "user": "u", "password": "p"}, H)[0], 200)
        self.assertTrue(call("GET", "/v1/gizmo/status", hdr=H)[1]["configured"])
        self.assertEqual(call("GET", "/v1/jobs/nope", hdr=H)[0], 404)
        self.assertEqual(call("POST", "/v1/pcs/ghost/preflight", {}, H)[0], 404)
        # empty site: all 11 PCs of the range are listed; disk info present; Gizmo form saves and never echoes the password
        a2 = api.Api(fsite.Site(d + "/site2"), fg.Creds(d + "/g2.enc", d + "/k2"), ("192.168.1.101", "192.168.1.111"))
        rows = a2.pcs()
        self.assertEqual(len(rows), 11); self.assertEqual(rows[0]["name"], "pc-101"); self.assertIn("not installed", rows[0]["state_text"])
        self.assertIn("free_gb", a2.disk()); self.assertEqual(a2.disk()["needed_gb"], 12)
        os.environ["FLEET_GIZMO_URL"] = "http://127.0.0.1:9"                              # nothing listens: no real LAN access from tests
        st0 = a2.gizmo_status()
        self.assertEqual((st0["configured"], st0["mode"], st0["connected"]), (False, "anonymous", False))
        a2.creds.set("http://127.0.0.1:9", "op", "s3cret-pw")
        st = a2.gizmo_status()
        self.assertTrue(st["configured"]); self.assertEqual(st["mode"], "credentials"); self.assertFalse(st["connected"]); self.assertNotIn("s3cret-pw", json.dumps(st))
        sc, pj = call("PUT", "/v1/gizmo/credentials", {"url": "http://127.0.0.1:9", "user": "op", "password": "s3cret-pw"}, H)
        self.assertEqual(sc, 200); self.assertNotIn("s3cret-pw", json.dumps(pj))
        # cache share: unmounted dir => nothing downloaded and the panel says so; mounted => ollama/ + assets/ layout, free disk from the share
        cdir = d + "/share"; os.makedirs(cdir)
        sc = fsite.Site(d + "/site3", cache_dir=cdir)
        self.assertEqual((sc.store, sc.assets), (cdir + "/ollama", cdir + "/assets"))
        self.assertFalse(sc.cache_mounted())
        sc.ASSETS = {"x.zip": "http://127.0.0.1:9/x"}
        sc.provision_once()
        self.assertEqual(sc.prov_status["x.zip"], "cache share not mounted"); self.assertFalse(os.path.exists(cdir + "/assets"))
        a3 = api.Api(sc, fg.Creds(d + "/g3.enc", d + "/k3"), ("127.0.0.1", "127.0.0.1"))
        self.assertFalse(a3.disk()["ok"]); self.assertFalse(a3.disk()["cache"]["mounted"])
        os.environ["FLEET_CACHE_NO_MOUNT_CHECK"] = "1"
        try:
            sc.ASSETS = {}; sc.needed_models = lambda: []
            sc.provision_once()
            self.assertTrue(os.path.isdir(cdir + "/assets") and os.path.isdir(cdir + "/ollama"))
            self.assertTrue(a3.disk()["cache"]["writable"])
        finally:
            del os.environ["FLEET_CACHE_NO_MOUNT_CHECK"]
        self.assertIsNone(fp.site_dropin_text({})); self.assertIn("RequiresMountsFor=/mnt/ai-models", fp.site_dropin_text({"FLEET_CACHE_DIR": "/mnt/ai-models"}))
        # token copy for a non-root reader (Swarm app): 0400, owned by that user, kept in sync, sudo-free
        import pwd
        me = pwd.getpwuid(os.getuid()).pw_name
        out = fp.sync_token_copies({"FLEET_API_TOKEN_READERS": me + ",nosuchuser_xyz"})
        self.assertEqual(out, [d + "/api.token.swarm"])
        self.assertEqual(oct(os.stat(out[0]).st_mode & 0o777), "0o400"); self.assertEqual(open(out[0]).read().strip(), a.token)
        self.assertEqual(fp.sync_token_copies({}), [])
        html = urllib.request.urlopen(urllib.request.Request(base + "/ui")).read().decode()
        self.assertIn(a.token, html)                                                      # same-origin page carries the token
        self.assertEqual(call("GET", "/v1/pcs", hdr={**H, "Host": "evil.example"})[0], 403)     # DNS-rebinding guard
        srv.shutdown(); shutil.rmtree(d)

    def test_lan_edge_requires_connector_ip_host_and_access_jwt(self):
        import base64, subprocess, threading, time as _t
        import fleet_access as fa
        from http.server import ThreadingHTTPServer
        d = tempfile.mkdtemp()
        subprocess.run(["openssl", "genrsa", "-out", d + "/k.pem", "2048"], check=True, capture_output=True)
        mod = subprocess.run(["openssl", "rsa", "-in", d + "/k.pem", "-noout", "-modulus"], check=True, capture_output=True, text=True).stdout.split("=")[1].strip()
        b64 = lambda b: base64.urlsafe_b64encode(b).rstrip(b"=").decode()
        jwks = {"keys": [{"kty": "RSA", "kid": "k1", "n": b64(bytes.fromhex(mod)), "e": b64(b"\x01\x00\x01")}]}
        def mk(aud="AUD", iss="https://beinno.cloudflareaccess.com", exp=3600, kid="k1"):
            h = b64(json.dumps({"alg": "RS256", "kid": kid}).encode()); p = b64(json.dumps({"aud": [aud], "iss": iss, "exp": _t.time() + exp}).encode())
            sig = subprocess.run(["openssl", "dgst", "-sha256", "-sign", d + "/k.pem"], input=f"{h}.{p}".encode(), check=True, capture_output=True).stdout
            return f"{h}.{p}.{b64(sig)}"
        ver = fa.AccessVerifier("beinno.cloudflareaccess.com", "AUD", lambda: jwks)
        os.environ["FLEET_API_TOKEN_FILE"] = d + "/tok"
        a = api.Api(fsite.Site(d + "/site"), fg.Creds(d + "/g.enc", d + "/k"), ("127.0.0.1", "127.0.0.1"))
        def serve(allow):
            srv = ThreadingHTTPServer(("127.0.0.1", 0), api.make_handler(a, api.Edge(allow, ["nodes.medianetcafe.com"], ver), lan=True))
            threading.Thread(target=srv.serve_forever, daemon=True).start(); return srv
        def get(srv, path, hdr):
            rq = urllib.request.Request(f"http://127.0.0.1:{srv.server_address[1]}{path}", headers=hdr)
            try:
                with urllib.request.urlopen(rq, timeout=10) as r: return r.status, r.read().decode()
            except urllib.error.HTTPError as e: return e.code, e.read().decode()
        srv = serve(["127.0.0.1"])
        H = {"Host": "nodes.medianetcafe.com", "Cf-Access-Jwt-Assertion": mk()}
        self.assertEqual(get(srv, "/ui", H)[0], 200)
        self.assertIn(a.token, get(srv, "/ui", H)[1])
        self.assertEqual(get(srv, "/v1/pcs", H)[0], 401)                       # JWT alone does not pass the token check
        self.assertEqual(get(srv, "/v1/pcs", {**H, "X-Fleet-Api": a.token})[0], 200)
        self.assertEqual(get(srv, "/ui", {"Host": "nodes.medianetcafe.com"})[0], 403)                       # no JWT
        self.assertEqual(get(srv, "/ui", {**H, "Cf-Access-Jwt-Assertion": mk(aud="OTHER")})[0], 403)        # wrong audience
        self.assertEqual(get(srv, "/ui", {**H, "Cf-Access-Jwt-Assertion": mk(exp=-600)})[0], 403)           # expired
        self.assertEqual(get(srv, "/ui", {**H, "Cf-Access-Jwt-Assertion": mk(iss="https://evil.cloudflareaccess.com")})[0], 403)
        self.assertEqual(get(srv, "/ui", {**H, "Cf-Access-Jwt-Assertion": H["Cf-Access-Jwt-Assertion"][:-6] + "AAAAAA"})[0], 403)  # bad signature
        self.assertEqual(get(srv, "/ui", {**H, "Host": "evil.example"})[0], 403)
        srv.shutdown()
        srv = serve(["192.168.1.82"])                                           # connector IP not allowed
        self.assertEqual(get(srv, "/ui", H)[0], 403)
        srv.shutdown(); shutil.rmtree(d)


if __name__ == "__main__":
    unittest.main()
