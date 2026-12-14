"""Hub dropbox: PUT /fleet/dropbox/<name> with a one-time upload code (hashed at rest, expiry, single use,
lock after bad attempts), 8 MiB cap, name rules, 0600 storage, audit line, no listing/download over HTTP,
and the fleetctl commands. The last test drives a REAL front process to prove the route is mounted ahead of
the catch-all proxy and works with Cloudflare headers present."""
import contextlib
import hashlib
import io
import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import fleet_node as fn  # noqa: E402

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

H = "X-Fleet-Upload-Code"
CF = {"CF-Connecting-IP": "203.0.113.9", "X-Forwarded-For": "203.0.113.9", "CF-Visitor": '{"scheme":"https"}'}


def tree_text(d: str) -> str:
    """Everything stored as text under d (file names included), to prove a secret is not on disk."""
    out = []
    for base, _, files in os.walk(d):
        for f in files:
            out.append(f)
            with open(os.path.join(base, f), "rb") as fh:
                out.append(fh.read().decode("latin-1"))
    return "\n".join(out)


class Base(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="fleet-dbx-")
        self.st = fn.FleetState(os.path.join(self.d, "state"))
        self.dbx = self.st.dropbox
        app = FastAPI()
        fn.mount_dropbox(app, self.st)
        self.c = TestClient(app)

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def put(self, name, body, code, headers=None):
        return self.c.put(f"/fleet/dropbox/{name}", content=body, headers={H: code, **(headers or {})})

    def events(self, ev):
        return [e for e in self.st.audit_tail(500) if e["event"] == ev]


class Upload(Base):
    def test_happy_path_through_cloudflare_headers(self):
        code = self.dbx.create_code()["code"]
        body = os.urandom(128 * 1024)
        r = self.put("opencode-src.tar.gz", body, code, CF)
        self.assertEqual(r.status_code, 200, r.text)
        sha = hashlib.sha256(body).hexdigest()
        self.assertEqual(r.json(), {"ok": True, "size": len(body), "sha256": sha})
        p = os.path.join(self.dbx.dir, "opencode-src.tar.gz")
        self.assertEqual(open(p, "rb").read(), body)
        self.assertEqual(stat.S_IMODE(os.stat(p).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(self.dbx.dir).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(self.dbx.codes_path).st_mode), 0o600)
        self.assertEqual([f for f in os.listdir(self.dbx.dir) if f.startswith(".part-")], [])

    def test_audit_line(self):
        code = self.dbx.create_code()["code"]
        body = b"hello dropbox"
        self.assertEqual(self.put("a.tgz", body, code, CF).status_code, 200)
        ev = self.events("dropbox_put")
        self.assertEqual(len(ev), 1)
        self.assertEqual((ev[0]["name"], ev[0]["size"], ev[0]["sha256"], ev[0]["ip"]), ("a.tgz", len(body), hashlib.sha256(body).hexdigest(), "203.0.113.9"))
        self.assertTrue(self.events("dropbox_code_created"))
        self.assertNotIn(code, open(os.path.join(self.st.dir, "audit.log")).read())

    def test_plain_code_never_on_disk(self):
        r = self.dbx.create_code(name="x.bin")
        code, secret = r["code"], r["code"].split("-", 2)[2]
        rec = json.load(open(self.dbx.codes_path))[r["id"]]
        self.assertEqual(rec["hash"], hashlib.sha256(code.encode()).hexdigest())
        self.assertNotIn(secret, tree_text(self.d))
        self.put("x.bin", b"data", code[:-1] + ("A" if code[-1] != "A" else "B"))  # a failed try
        self.assertEqual(self.put("x.bin", b"data", code).status_code, 200)
        self.assertEqual(self.put("x.bin", b"data", code).status_code, 401)  # and a reuse
        self.assertNotIn(secret, tree_text(self.d))

    def test_code_is_single_use(self):
        code = self.dbx.create_code()["code"]
        self.assertEqual(self.put("one.bin", b"1", code).status_code, 200)
        r = self.put("two.bin", b"2", code)
        self.assertEqual((r.status_code, r.json()["error"]), (401, "bad upload code"))
        self.assertFalse(os.path.exists(os.path.join(self.dbx.dir, "two.bin")))
        self.assertEqual(self.dbx.list_codes()[0]["state"], "used")

    def test_wrong_missing_and_malformed_code(self):
        good = self.dbx.create_code()
        cid = good["id"]
        for bad in ("", "nope", "fdc-000000000000-" + "a" * 43, f"fdc-{cid}-" + "a" * 43, good["code"] + "x", good["code"].upper()):
            r = self.put("f.bin", b"x", bad)
            self.assertEqual((r.status_code, r.json()["error"]), (401, "bad upload code"), bad[:8])
        self.assertEqual(self.c.put("/fleet/dropbox/f.bin", content=b"x").status_code, 401)  # no header at all
        self.assertEqual(os.listdir(self.dbx.dir).count("f.bin"), 0)
        self.assertEqual(self.put("f.bin", b"x", good["code"]).status_code, 200)  # 2 misses on its id did not lock it

    def test_expired_code(self):
        r = self.dbx.create_code(ttl_s=60)
        d = json.load(open(self.dbx.codes_path)); d[r["id"]]["expires"] = time.time() - 1
        json.dump(d, open(self.dbx.codes_path, "w"))
        self.assertEqual(self.put("f.bin", b"x", r["code"]).status_code, 401)
        self.assertFalse(os.path.exists(os.path.join(self.dbx.dir, "f.bin")))
        self.assertEqual(self.dbx.list_codes()[0]["state"], "expired")
        self.assertEqual(self.events("dropbox_denied")[-1]["reason"], "expired")

    def test_default_ttl_is_24h(self):
        r = self.dbx.create_code()
        self.assertAlmostEqual(r["expires"] - time.time(), 86400, delta=5)

    def test_five_bad_tries_lock_the_code(self):
        r = self.dbx.create_code()
        bad = f"fdc-{r['id']}-" + "b" * 43
        self.assertEqual([self.put("f.bin", b"x", bad).status_code for _ in range(5)], [401, 401, 401, 401, 429])
        self.assertEqual(self.put("f.bin", b"x", r["code"]).status_code, 429)  # even the right code: locked for good
        self.assertFalse(os.path.exists(os.path.join(self.dbx.dir, "f.bin")))
        self.assertEqual(self.dbx.list_codes()[0]["state"], "locked")
        other = self.dbx.create_code()["code"]  # other codes are not affected
        self.assertEqual(self.put("g.bin", b"x", other).status_code, 200)

    def test_unknown_code_flood_is_rate_limited_but_real_codes_still_work(self):
        codes = [self.put("f.bin", b"x", f"fdc-{i:012x}-" + "c" * 43).status_code for i in range(fn.DROPBOX_UNKNOWN_MAX + 3)]
        self.assertEqual(codes, [401] * fn.DROPBOX_UNKNOWN_MAX + [429] * 3)
        self.assertEqual(self.put("f.bin", b"x", self.dbx.create_code()["code"]).status_code, 200)

    def test_bad_names(self):
        code = self.dbx.create_code()["code"]
        for name in (".hidden", "..x", "codes.json", "codes.json.tmp.1", "CODES.JSON", "a b", "a%00b", "x" * 81, "na;me", "a%5Cb"):
            r = self.put(name, b"x", code)
            self.assertEqual(r.status_code, 400, name)
        for name in ("a/b", "..", "%2e%2e", "..%2Fx", "%2e%2e%2ffleet-state.json"):  # never a single safe path segment
            self.assertIn(self.put(name, b"x", code).status_code, (400, 404), name)
        self.assertLessEqual(set(os.listdir(self.st.dir)), {"dropbox", "audit.log"})  # nothing written outside the dropbox
        self.assertLessEqual(set(os.listdir(self.d)), {"state"})
        self.assertEqual([f for f in os.listdir(self.dbx.dir) if not f.startswith((".lock", "codes.json"))], [])
        self.assertEqual(self.put("ok_Name-1.tar.gz", b"x", code).status_code, 200)  # the code was not burnt by bad names

    def test_oversize_declared_and_streamed(self):
        code = self.dbx.create_code()["code"]
        big = b"\0" * (fn.DROPBOX_MAX_BYTES + 1)
        r = self.put("big.bin", big, code)
        self.assertEqual(r.status_code, 413)

        def gen():  # chunked: no Content-Length, the limit must hold while streaming
            for _ in range(9):
                yield b"\0" * (1024 * 1024)
        r = self.c.put("/fleet/dropbox/big.bin", content=gen(), headers={H: code})
        self.assertEqual(r.status_code, 413)
        self.assertEqual([f for f in os.listdir(self.dbx.dir) if f.startswith(".part-") or f == "big.bin"], [])
        exact = b"\1" * fn.DROPBOX_MAX_BYTES  # exactly 8 MiB is accepted, and the code survived the refusals
        r = self.put("big.bin", exact, code)
        self.assertEqual((r.status_code, r.json()["size"]), (200, 8 * 1024 * 1024))

    def test_oversize_needs_a_valid_code_first(self):
        self.assertEqual(self.put("big.bin", b"\0" * (fn.DROPBOX_MAX_BYTES + 1), "fdc-000000000000-" + "a" * 43).status_code, 401)

    def test_empty_body_refused_and_code_kept(self):
        code = self.dbx.create_code()["code"]
        self.assertEqual(self.put("e.bin", b"", code).status_code, 400)
        self.assertEqual(self.put("e.bin", b"x", code).status_code, 200)

    def test_never_overwrites(self):
        a, b = self.dbx.create_code()["code"], self.dbx.create_code()["code"]
        self.assertEqual(self.put("same.bin", b"first", a).status_code, 200)
        self.assertEqual(self.put("same.bin", b"second", b).status_code, 409)
        self.assertEqual(open(os.path.join(self.dbx.dir, "same.bin"), "rb").read(), b"first")
        self.assertEqual(self.put("other.bin", b"second", b).status_code, 200)  # b is still usable under a new name

    def test_code_bound_to_a_name(self):
        code = self.dbx.create_code(name="only-this.tgz")["code"]
        self.assertEqual(self.put("else.tgz", b"x", code).status_code, 403)
        self.assertEqual(self.put("only-this.tgz", b"x", code).status_code, 200)
        with self.assertRaises(fn.FleetError):
            self.dbx.create_code(name="../x")

    def test_no_listing_download_or_delete_over_http(self):
        code = self.dbx.create_code()["code"]
        self.assertEqual(self.put("f.bin", b"x", code).status_code, 200)
        for method, path in (("GET", "/fleet/dropbox/f.bin"), ("GET", "/fleet/dropbox"), ("GET", "/fleet/dropbox/"), ("GET", "/fleet/dropbox/codes.json"),
                             ("DELETE", "/fleet/dropbox/f.bin"), ("POST", "/fleet/dropbox/f.bin"), ("HEAD", "/fleet/dropbox/f.bin")):
            r = self.c.request(method, path, headers={H: code})
            self.assertIn(r.status_code, (404, 405), (method, path))
            self.assertNotIn(b"sha256", r.content)

    def test_two_processes_share_codes_file(self):
        """fleetctl (another FleetState) adds a code while the front holds an older view: neither loses the other's write."""
        a = self.dbx.create_code()["code"]
        other = fn.FleetState(self.st.dir).dropbox
        b = other.create_code()["code"]
        self.assertEqual(self.put("a.bin", b"x", a).status_code, 200)
        self.assertEqual(self.put("b.bin", b"x", b).status_code, 200)
        self.assertEqual(sorted(c["state"] for c in other.list_codes()), ["used", "used"])


class Cli(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="fleet-dbx-cli-")
        self.env = os.environ.get("FLEET_STATE_DIR")
        os.environ["FLEET_STATE_DIR"] = os.path.join(self.d, "state")

    def tearDown(self):
        if self.env is None:
            os.environ.pop("FLEET_STATE_DIR", None)
        else:
            os.environ["FLEET_STATE_DIR"] = self.env
        shutil.rmtree(self.d, ignore_errors=True)

    def run_cli(self, *argv):
        import fleetctl
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = fleetctl.main(list(argv))
        return rc, buf.getvalue()

    def test_code_then_upload_then_list(self):
        rc, txt = self.run_cli("hub", "dropbox-code", "--ttl", "2h", "--name", "src.tgz")
        self.assertEqual(rc, 0)
        o = json.loads(txt)
        code = o["upload_code"]
        self.assertRegex(code, r"^fdc-[0-9a-f]{12}-[A-Za-z0-9_-]{40,}$")
        self.assertEqual(o["file_name"], "src.tgz")
        st = fn.FleetState()
        rec = json.load(open(st.dropbox.codes_path))[o["id"]]
        self.assertAlmostEqual(rec["expires"] - time.time(), 7200, delta=5)
        self.assertNotIn(code.split("-", 2)[2], tree_text(self.d))
        rc, txt = self.run_cli("hub", "dropbox-list")
        self.assertEqual((json.loads(txt)["files"], json.loads(txt)["codes"][0]["state"]), ([], "active"))
        self.assertNotIn(code.split("-", 2)[2], txt)

        app = FastAPI(); fn.mount_dropbox(app, st)
        body = b"tarball bytes" * 100
        self.assertEqual(TestClient(app).put("/fleet/dropbox/src.tgz", content=body, headers={H: code}).status_code, 200)
        rc, txt = self.run_cli("hub", "dropbox-list")
        o = json.loads(txt)
        self.assertEqual([(f["name"], f["size"], f["sha256"]) for f in o["files"]], [("src.tgz", len(body), hashlib.sha256(body).hexdigest())])
        self.assertEqual(o["codes"][0]["state"], "used")
        self.assertNotIn("hash", txt)

    def test_default_ttl_and_two_codes_differ(self):
        a = json.loads(self.run_cli("hub", "dropbox-code")[1])
        b = json.loads(self.run_cli("hub", "dropbox-code")[1])
        self.assertNotEqual(a["upload_code"], b["upload_code"])
        rec = json.load(open(fn.FleetState().dropbox.codes_path))[a["id"]]
        self.assertAlmostEqual(rec["expires"] - time.time(), 86400, delta=5)


class RealFront(unittest.TestCase):
    """The real front as hub: the PUT route is reached (not the catch-all proxy), with Cloudflare headers."""

    @classmethod
    def setUpClass(cls):
        cls.d = tempfile.mkdtemp(prefix="fleet-dbx-front-")
        cls.sdir = os.path.join(cls.d, "hubstate")
        cls.st = fn.FleetState(cls.sdir)
        s = socket.socket(); s.bind(("127.0.0.1", 0)); cls.port = s.getsockname()[1]; s.close()
        env = {**os.environ, "JEV_PORT": str(cls.port), "JEV_HOST": "127.0.0.1", "FLEET_ROLE": "hub", "FLEET_STATE_DIR": cls.sdir,
               "JEV_EVENT_DB": os.path.join(cls.d, "ev.db"), "ENABLE_GPU_ROUTE": "0", "OLLAMA_UPSTREAM": "http://127.0.0.1:9",
               "GPU_LEASE_FILE": os.path.join(cls.d, "lease.json"), "JEV_TLS_PORT": ""}
        py = os.path.join(ROOT, ".venv", "bin", "python")
        cls.proc = subprocess.Popen([py if os.path.exists(py) else sys.executable, os.path.join(ROOT, "ollama_front.py")], cwd=cls.d, env=env,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        cls.url = f"http://127.0.0.1:{cls.port}"
        for _ in range(100):
            try:
                urllib.request.urlopen(cls.url + "/fleet/pubkey", timeout=1).read()
                return
            except Exception:
                time.sleep(0.2)
        raise RuntimeError("front did not start")

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        try:
            cls.proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            cls.proc.kill()
        shutil.rmtree(cls.d, ignore_errors=True)

    def call(self, method, path, body=None, headers=None):
        rq = urllib.request.Request(self.url + path, data=body, method=method, headers=headers or {})
        try:
            with urllib.request.urlopen(rq, timeout=20) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    def test_put_via_cloudflare_then_no_read_back(self):
        code = self.st.dropbox.create_code()["code"]  # made by "fleetctl" while the front is already running
        body = os.urandom(128 * 1024)
        s, _ = self.call("PUT", "/fleet/dropbox/src.tar.gz", body, {**CF, H: "fdc-000000000000-" + "a" * 43})
        self.assertEqual(s, 401)
        s, raw = self.call("PUT", "/fleet/dropbox/src.tar.gz", body, {**CF, H: code})
        self.assertEqual(s, 200, raw)
        self.assertEqual(json.loads(raw), {"ok": True, "size": len(body), "sha256": hashlib.sha256(body).hexdigest()})
        self.assertEqual(open(os.path.join(self.sdir, "dropbox", "src.tar.gz"), "rb").read(), body)
        s, _ = self.call("PUT", "/fleet/dropbox/again.tar.gz", body, {**CF, H: code})
        self.assertEqual(s, 401)
        s, raw = self.call("GET", "/fleet/dropbox/src.tar.gz", None, {H: code})
        self.assertNotEqual(s, 200)
        self.assertNotIn(body[:64], raw)
        ev = [e for e in self.st.audit_tail(50) if e["event"] == "dropbox_put"]
        self.assertEqual((len(ev), ev[0]["ip"], ev[0]["size"]), (1, "203.0.113.9", len(body)))


if __name__ == "__main__":
    unittest.main()
