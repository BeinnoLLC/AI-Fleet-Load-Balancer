"""Model placement: matrix + fit flags, install/remove routing per host type, LAN-only + Cloudflare refusal,
confirm, Hermes-reference warning, and the site op profile_model on a temp store. No network."""
import hashlib
import json
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import fleet_modelctl as mc  # noqa: E402
import fleet_remote as fr  # noqa: E402
import fleet_site_profiles as fsp  # noqa: E402

GB = 1_000_000_000
UPSTREAM = "http://127.0.0.1:11435"


def snapshot():
    return [
        {"name": "raider", "url": "http://192.168.1.11:11434", "is_self": True, "online": True, "mode": "pull",
         "gpus": [{"index": 0, "memory_total_mb": 16376}],
         "models": [{"name": "qwen3:4b", "size": int(2.5 * GB)}, {"name": "kimi-k3:cloud", "size": 0},
                    {"name": "hf.co/unsloth/Qwen3-8B-GGUF:UD-Q4_K_XL", "size": int(5.1 * GB)}]},
        {"name": "vulcan-g1", "url": "http://192.168.1.12:11445", "is_self": False, "online": True, "mode": "pull",
         "gpus": [{"index": 0, "memory_total_mb": 24576}, {"index": 1, "memory_total_mb": 24576}],
         "models": [{"name": "glm-4.7-flash:latest", "size": int(17 * GB)}]},
        {"name": "sonic", "url": "http://192.168.1.68:11435", "is_self": False, "online": True, "mode": "push",
         "gpus": [{"index": 0, "memory_total_mb": 24576}], "models": [{"name": "glm-4.7-flash:latest", "size": int(17 * GB)}]},
        {"name": "unsloth-cpu", "url": "http://127.0.0.1:8090", "is_self": False, "online": True, "backend": "llama_server",
         "gpus": [], "models": [{"name": "Qwen3-30B-A3B-UD-Q4_K_XL", "size": 0}]},
        {"name": "medianet-vm", "url": "http://tunnel/medianet-vm", "is_self": False, "online": True, "mode": "push",
         "gpus": [], "models": [{"name": "qwen3:1.7b", "size": int(1.4 * GB)}]},
    ]


CFG = {"http://192.168.1.12:11445": {"name": "vulcan-g1", "gpu_index": 1},
       "http://192.168.1.68:11435": {"name": "sonic", "mode": "push", "role": "ollama", "token": "hft-secret"},
       "http://127.0.0.1:8090": {"name": "unsloth-cpu", "backend": "llama_server"}}
STATE = {"medianet-vm": {"members": [{"name": "medianet1"}]}}
SITE_INV = {"at": 1000.0, "free_gb": 900.0,
            "main": [{"name": "qwen3:1.7b", "size": int(1.4 * GB)}, {"name": "qwen3:4b", "size": int(2.5 * GB)},
                     {"name": "gemma3:1b", "size": int(0.8 * GB)}, {"name": "qwen3:8b", "size": int(6.0 * GB)}],
            "profiles": {"1660": {"vram_mb": 4096, "models": [{"name": "qwen3:1.7b", "size": int(1.4 * GB)}]},
                         "3070": {"vram_mb": 8192, "models": [{"name": "qwen3:4b", "size": int(2.5 * GB)}]}}}


class MatrixTest(unittest.TestCase):
    def setUp(self):
        self.m = mc.build_matrix(snapshot(), lambda u: CFG.get(u, {}), STATE, UPSTREAM, SITE_INV, {"qwen3:4b": "Q4_K_M"})
        self.rows = {r["model"]: r for r in self.m["rows"]}
        self.cols = {c["id"]: c for c in self.m["columns"]}

    def test_columns(self):
        self.assertEqual(list(self.cols), ["raider", "vulcan-g1", "sonic", "unsloth-cpu", "cafe-1660", "cafe-3070", "pc-medianet1"])
        self.assertNotIn("medianet-vm", self.cols)      # site controller: its PCs are the cafe groups + PC columns
        self.assertEqual(self.cols["unsloth-cpu"]["kind"], "llama_server")
        self.assertFalse(self.cols["unsloth-cpu"]["manageable"])
        self.assertTrue(self.cols["sonic"]["manageable"])
        self.assertEqual(self.cols["vulcan-g1"]["vram_mb"], 24576)
        self.assertNotIn("base", self.cols["raider"])
        self.assertNotIn("hft-secret", json.dumps(self.m["columns"]))

    def test_rows_flags(self):
        self.assertNotIn("kimi-k3:cloud", self.rows)
        u = self.rows["hf.co/unsloth/Qwen3-8B-GGUF:UD-Q4_K_XL"]
        self.assertTrue(u["unsloth"])
        self.assertEqual(u["quant"], "UD-Q4_K_XL")
        self.assertEqual(self.rows["qwen3:4b"]["quant"], "Q4_K_M")
        self.assertTrue(self.rows["gemma3:1b"]["in_main_store"])
        self.assertTrue(self.rows["qwen3:4b"]["cells"]["raider"]["installed"])
        self.assertTrue(self.rows["qwen3:4b"]["cells"]["cafe-3070"]["installed"])
        self.assertFalse(self.rows["qwen3:4b"]["cells"]["cafe-1660"]["installed"])
        self.assertTrue(self.rows["qwen3:1.7b"]["cells"]["cafe-1660"]["installed"])

    def test_fit(self):
        # 1660: 2.08 GB limit; 3070: 5.42 GB limit
        self.assertTrue(self.rows["qwen3:1.7b"]["cells"]["cafe-1660"]["fits"])
        self.assertFalse(self.rows["qwen3:4b"]["cells"]["cafe-1660"]["fits"])
        self.assertTrue(self.rows["qwen3:4b"]["cells"]["cafe-3070"]["fits"])
        self.assertFalse(self.rows["qwen3:8b"]["cells"]["cafe-3070"]["fits"])
        self.assertFalse(self.rows["glm-4.7-flash:latest"]["cells"]["raider"]["fits"])
        self.assertTrue(self.rows["glm-4.7-flash:latest"]["cells"]["vulcan-g1"]["fits"])
        self.assertAlmostEqual(self.cols["cafe-1660"]["limit_bytes"] / GB, 2.08, places=2)
        self.assertAlmostEqual(self.cols["cafe-3070"]["limit_bytes"] / GB, 5.42, places=2)

    def test_no_site_inventory_shows_known_groups(self):
        m = mc.build_matrix(snapshot(), lambda u: CFG.get(u, {}), STATE, UPSTREAM, None)
        ids = [c["id"] for c in m["columns"]]
        self.assertIn("cafe-1660", ids)
        self.assertIn("cafe-3070", ids)

    def test_latest_inventory(self):
        cmds = [{"op": "profile_model", "status": "done", "result": {"result": {"inventory": {"at": 5}}}},
                {"op": "profile_model", "status": "done", "result": {"result": {"inventory": {"at": 9}}}},
                {"op": "diagnostics", "status": "done", "result": {"result": {"inventory": {"at": 99}}}}]
        self.assertEqual(mc.latest_site_inventory(cmds)["at"], 9)


class ManageAllowedTest(unittest.TestCase):
    def test_rules(self):
        self.assertTrue(mc.manage_allowed("192.168.1.20", {"host": "192.168.1.11:11434"})[0])
        self.assertTrue(mc.manage_allowed("127.0.0.1", {"host": "localhost:11434"})[0])
        self.assertFalse(mc.manage_allowed("10.0.0.5", {})[0])
        self.assertFalse(mc.manage_allowed("8.8.8.8", {})[0])
        self.assertFalse(mc.manage_allowed("127.0.0.1", {"cf-connecting-ip": "1.2.3.4"})[0])
        self.assertFalse(mc.manage_allowed("127.0.0.1", {"cf-ray": "abc"})[0])
        self.assertFalse(mc.manage_allowed("127.0.0.1", {"host": "ollama.beinno.com"})[0])

    def test_hermes_refs(self):
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, "profiles", "a"))
            open(os.path.join(d, "config.yaml"), "w").write("model: qwen3:4b\n")
            open(os.path.join(d, "profiles", "a", "config.yaml"), "w").write("x: qwen3:4b-ctx64k\n")
            os.makedirs(os.path.join(d, "profiles", "b"))
            open(os.path.join(d, "profiles", "b", "config.yaml"), "w").write("x: qwen3:4b-instruct qwen3:40b\n")
            self.assertEqual(mc.hermes_refs("qwen3:4b", d), ["config.yaml", os.path.join("profiles", "a", "config.yaml")])
            self.assertEqual(mc.hermes_refs("llama3.2:3b", d), [])


# ---------------------------------------------------------------- routes
class FakeGpu:
    def __init__(self):
        self.state = STATE

    def snapshot(self):
        return snapshot()

    def host_cfg(self, url):
        return CFG.get(url, {})


class FakeFleet:
    def __init__(self, inv=SITE_INV):
        self.queued, self.cmds = [], {}
        self.inv = inv

    def queue_command(self, node, op, args, ttl_s=600, by="admin"):
        fr.validate(op, args)
        cid = "%024x" % (len(self.queued) + 1)
        self.queued.append({"id": cid, "node": node, "op": op, "args": args, "ttl": ttl_s})
        self.cmds[cid] = {"id": cid, "node": node, "op": op, "args": args, "status": "queued", "queued": time.time(), "result": None}
        return {"id": cid, "node": node, "op": op, "args": args}

    def commands(self, node=None, cid=None, n=20):
        base = [{"id": "x" * 24, "node": "medianet-vm", "op": "profile_model", "args": {"action": "list"}, "status": "done",
                 "queued": 0, "result": {"ok": True, "result": {"action": "list", "inventory": {**self.inv, "at": time.time()}}}}]
        rows = base + list(self.cmds.values())
        return [r for r in rows if (not cid or r["id"] == cid) and (not node or r["node"] == node)]


class RoutesTest(unittest.TestCase):
    def setUp(self):
        import httpx
        from fastapi import FastAPI
        self.reqs = []

        def handler(req):
            self.reqs.append(req)
            if req.url.path == "/api/pull":
                lines = [{"status": "pulling manifest"}, {"status": "downloading", "total": 100, "completed": 50},
                         {"status": "downloading", "total": 100, "completed": 100}, {"status": "success"}]
                return httpx.Response(200, content="\n".join(json.dumps(x) for x in lines).encode())
            if req.url.path == "/api/delete":
                return httpx.Response(200)
            if req.url.path == "/api/tags":
                return httpx.Response(200, json={"models": []})
            return httpx.Response(404)

        self.hhome = tempfile.TemporaryDirectory()
        open(os.path.join(self.hhome.name, "config.yaml"), "w").write("fallback: glm-4.7-flash:latest\n")
        import shutil
        self.hm_file = os.path.join(self.hhome.name, "host-models.json")
        shutil.copyfile(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "fleet", "host-models.json"), self.hm_file)
        self.env = mock.patch.dict(os.environ, {"FLEET_HERMES_HOME": self.hhome.name, "FLEET_HOST_MODELS": self.hm_file,
                                                "FLEET_MODEL_LATEST_FILE": os.path.join(self.hhome.name, "latest.json")})
        self.env.start()
        self.fleet = FakeFleet()
        app = FastAPI()
        mc.register(app, {"gpu": FakeGpu()}, UPSTREAM, None,
                    client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
                    fleet_state_fn=lambda: self.fleet)
        self.app = app

    def tearDown(self):
        self.env.stop()
        self.hhome.cleanup()

    def client(self, host="192.168.1.20"):
        from fastapi.testclient import TestClient
        return TestClient(self.app, client=(host, 50000), headers={"origin": "http://testserver", "x-fleet-csrf": mc.CSRF_TOKEN})

    def wait_job(self, c, jid):
        for _ in range(100):
            j = c.get(f"/gpu/models/jobs/{jid}").json()
            if j["state"] != "running":
                return j
            time.sleep(0.02)
        return j

    def test_install_on_self_uses_raw_upstream(self):
        with self.client() as c:
            r = c.post("/gpu/models/install", json={"host": "raider", "model": "gemma3:1b"})
            self.assertEqual(r.status_code, 202, r.text)
            j = self.wait_job(c, r.json()["job"])
        self.assertEqual(j["state"], "done", j)
        self.assertEqual((j["completed"], j["total"]), (100, 100))
        pulls = [q for q in self.reqs if q.url.path == "/api/pull"]
        self.assertEqual(str(pulls[0].url), UPSTREAM + "/api/pull")
        self.assertNotIn("x-fleet-hop", pulls[0].headers)
        self.assertEqual(json.loads(pulls[0].content)["model"], "gemma3:1b")

    def test_install_on_peer_front_sets_hop(self):
        with self.client() as c:
            r = c.post("/gpu/models/install", json={"host": "vulcan-g1", "model": "qwen3:8b"})
            self.assertEqual(r.status_code, 202, r.text)
            self.wait_job(c, r.json()["job"])
        pull = [q for q in self.reqs if q.url.path == "/api/pull"][0]
        self.assertEqual(pull.url.host, "192.168.1.12")
        self.assertEqual(pull.url.port, 11445)
        self.assertEqual(pull.headers.get("x-fleet-hop"), "1")

    def test_install_on_push_ollama_host(self):
        with self.client() as c:
            r = c.post("/gpu/models/install", json={"host": "sonic", "model": "qwen3:8b"})
            self.wait_job(c, r.json()["job"])
        pull = [q for q in self.reqs if q.url.path == "/api/pull"][0]
        self.assertEqual((pull.url.host, pull.url.port), ("192.168.1.68", 11435))
        self.assertNotIn("authorization", pull.headers)

    def test_install_llama_server_read_only(self):
        with self.client() as c:
            r = c.post("/gpu/models/install", json={"host": "unsloth-cpu", "model": "qwen3:4b"})
        self.assertEqual(r.status_code, 409)

    def test_install_too_big_needs_force(self):
        with self.client() as c:
            r = c.post("/gpu/models/install", json={"host": "raider", "model": "glm-4.7-flash:latest"})
            self.assertEqual(r.status_code, 409)
            self.assertTrue(r.json()["can_force"])
            r = c.post("/gpu/models/install", json={"host": "raider", "model": "glm-4.7-flash:latest", "force": True})
            self.assertEqual(r.status_code, 202)

    def test_install_cafe_queues_site_op(self):
        with self.client() as c:
            r = c.post("/gpu/models/install", json={"group": "cafe-1660", "model": "gemma3:1b"})
            self.assertEqual(r.status_code, 202, r.text)
            q = self.fleet.queued[-1]
            self.assertEqual((q["node"], q["op"]), ("medianet-vm", "profile_model"))
            self.assertEqual(q["args"], {"action": "add", "profile": "1660", "model": "gemma3:1b", "force": False})
            jid = r.json()["job"]
            self.assertEqual(c.get(f"/gpu/models/jobs/{jid}").json()["state"], "running")
            self.fleet.cmds[q["id"]].update(status="done", result={"ok": True, "result": {"action": "add", "linked": 2, "inventory": SITE_INV}})
            j = c.get(f"/gpu/models/jobs/{jid}").json()
        self.assertEqual(j["state"], "done")
        self.assertEqual(j["result"]["linked"], 2)
        self.assertNotIn("_site_cmd", j)

    def test_install_cafe_fit_refused(self):
        with self.client() as c:
            r = c.post("/gpu/models/install", json={"group": "cafe-1660", "model": "qwen3:4b"})
        self.assertEqual(r.status_code, 409)
        self.assertFalse(self.fleet.queued)

    def test_bad_requests(self):
        with self.client() as c:
            self.assertEqual(c.post("/gpu/models/install", json={"model": "qwen3:4b"}).status_code, 400)
            self.assertEqual(c.post("/gpu/models/install", json={"host": "raider", "model": "../etc"}).status_code, 400)
            self.assertEqual(c.post("/gpu/models/install", json={"host": "raider", "model": "kimi-k3:cloud"}).status_code, 400)
            self.assertEqual(c.post("/gpu/models/install", json={"host": "nope", "model": "qwen3:4b"}).status_code, 404)
            self.assertEqual(c.post("/gpu/models/install", json={"group": "raider", "model": "qwen3:4b"}).status_code, 404)

    def test_lan_only_and_cloudflare(self):
        for host, hdr in (("10.0.0.5", {}), ("8.8.8.8", {}), ("127.0.0.1", {"CF-Connecting-IP": "1.2.3.4"}),
                          ("127.0.0.1", {"Cf-Ray": "8abc"}), ("192.168.1.20", {"host": "ollama.beinno.com"})):
            with self.client(host) as c:
                for path, body in (("/gpu/models/install", {"host": "raider", "model": "gemma3:1b"}),
                                   ("/gpu/models/remove", {"host": "raider", "model": "qwen3:4b", "confirm": True})):
                    r = c.post(path, json=body, headers=hdr)
                    self.assertEqual(r.status_code, 403, (host, hdr, path))
                m = c.get("/gpu/models/matrix", headers=hdr).json()
                self.assertFalse(m["can_manage"])
        self.assertFalse([q for q in self.reqs if q.url.path in ("/api/pull", "/api/delete")])
        self.assertFalse(self.fleet.queued)
        with self.client("127.0.0.1") as c:
            self.assertTrue(c.get("/gpu/models/matrix").json()["can_manage"])

    def test_remove_needs_confirm(self):
        with self.client() as c:
            r = c.post("/gpu/models/remove", json={"host": "raider", "model": "qwen3:4b"})
            self.assertEqual(r.status_code, 400)
            r = c.post("/gpu/models/remove", json={"host": "raider", "model": "qwen3:4b", "confirm": "yes"})
            self.assertEqual(r.status_code, 400)
        self.assertFalse([q for q in self.reqs if q.url.path == "/api/delete"])

    def test_remove_home_deletes(self):
        with self.client() as c:
            r = c.post("/gpu/models/remove", json={"host": "vulcan-g1", "model": "qwen3:4b", "confirm": True})
            self.assertEqual(r.status_code, 202, r.text)
            self.assertEqual(r.json()["job_view"]["state"], "done")
        d = [q for q in self.reqs if q.url.path == "/api/delete"][0]
        self.assertEqual(d.method, "DELETE")
        self.assertEqual(json.loads(d.content), {"model": "qwen3:4b"})
        self.assertEqual(d.headers.get("x-fleet-hop"), "1")

    def test_remove_hermes_reference_warns(self):
        with self.client() as c:
            r = c.post("/gpu/models/remove", json={"host": "sonic", "model": "glm-4.7-flash:latest", "confirm": True})
            self.assertEqual(r.status_code, 409)
            j = r.json()
            self.assertEqual(j["hermes_refs"], ["config.yaml"])
            self.assertIn("vulcan-g1", j["still_installed_on"])
            self.assertFalse([q for q in self.reqs if q.url.path == "/api/delete"])
            r = c.post("/gpu/models/remove", json={"host": "sonic", "model": "glm-4.7-flash:latest", "confirm": True, "override": True})
            self.assertEqual(r.status_code, 202)
        self.assertEqual(len([q for q in self.reqs if q.url.path == "/api/delete"]), 1)

    def test_remove_cafe_queues_site_op(self):
        with self.client() as c:
            r = c.post("/gpu/models/remove", json={"group": "cafe-3070", "model": "qwen3:4b", "confirm": True})
        self.assertEqual(r.status_code, 202, r.text)
        self.assertEqual(self.fleet.queued[-1]["args"], {"action": "remove", "profile": "3070", "model": "qwen3:4b"})

    def test_matrix_route(self):
        with self.client() as c:
            m = c.get("/gpu/models/matrix").json()
        self.assertTrue(m["can_manage"])
        self.assertIn("cafe-3070", [x["id"] for x in m["columns"]])
        self.assertNotIn("_cols", m)


# ---------------------------------------------------------------- site op on a temp store
def put_model(store, name, sizes, tree="manifests"):
    """Write blobs (small real files) + a manifest whose declared sizes are `sizes` (config first)."""
    os.makedirs(os.path.join(store, "blobs"), exist_ok=True)
    digests = []
    for i, sz in enumerate(sizes):
        data = f"{name}-{i}".encode()
        d = "sha256:" + hashlib.sha256(data).hexdigest()
        open(os.path.join(store, "blobs", d.replace(":", "-")), "wb").write(data)
        digests.append((d, sz))
    m = {"schemaVersion": 2, "config": {"digest": digests[0][0], "size": digests[0][1]},
         "layers": [{"digest": d, "size": s} for d, s in digests[1:]]}
    host, ns, n, tag = __import__("fleet_models").parse_ref(name)
    if tree == "manifests-v2" and host == "registry.ollama.ai":
        host = "ollama.com"
    p = os.path.join(store, tree, host, ns, n, tag)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    open(p, "w").write(json.dumps(m))
    return m


class SiteOpTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = os.path.join(self.tmp.name, "ollama")
        os.makedirs(os.path.join(self.store, "profiles", "1660"))
        os.makedirs(os.path.join(self.store, "profiles", "3070"))
        self.small = put_model(self.store, "qwen3:1.7b", [500, int(1.4 * GB)])
        self.mid = put_model(self.store, "qwen3:4b", [500, int(2.5 * GB)])

    def tearDown(self):
        self.tmp.cleanup()

    def p(self, *a):
        return os.path.join(self.store, "profiles", *a)

    def test_add_links_and_legacy_manifest(self):
        out = fsp.run({"action": "add", "profile": "3070", "model": "qwen3:4b"}, self.store)
        self.assertTrue(out["changed"])
        self.assertEqual(out["linked"], 2)
        self.assertFalse(out["pulled"])
        mp = self.p("3070", "manifests", "registry.ollama.ai", "library", "qwen3", "4b")
        self.assertTrue(os.path.isfile(mp))
        self.assertFalse(os.path.exists(self.p("3070", "manifests-v2")))
        for d in [self.mid["config"]["digest"]] + [l["digest"] for l in self.mid["layers"]]:
            a = os.path.join(self.store, "blobs", d.replace(":", "-"))
            b = self.p("3070", "blobs", d.replace(":", "-"))
            self.assertTrue(os.path.samefile(a, b))
        names = [m["name"] for m in out["inventory"]["profiles"]["3070"]["models"]]
        self.assertEqual(names, ["qwen3:4b"])
        self.assertIn("qwen3:4b", [m["name"] for m in out["inventory"]["main"]])
        again = fsp.run({"action": "add", "profile": "3070", "model": "qwen3:4b"}, self.store)
        self.assertFalse(again["changed"])
        self.assertEqual(again["already_linked"], 2)

    def test_add_hf_name_from_v2_main_store(self):
        name = "hf.co/unsloth/Qwen3-1.7B-GGUF:UD-Q4_K_XL"
        put_model(self.store, name, [400, int(1.1 * GB)], tree="manifests-v2")
        fsp.run({"action": "add", "profile": "1660", "model": name}, self.store)
        self.assertTrue(os.path.isfile(self.p("1660", "manifests", "hf.co", "unsloth", "Qwen3-1.7B-GGUF", "UD-Q4_K_XL")))
        self.assertFalse(os.path.exists(self.p("1660", "manifests-v2")))

    def test_fit_refusal_and_force(self):
        with self.assertRaises(ValueError):
            fsp.run({"action": "add", "profile": "1660", "model": "qwen3:4b"}, self.store)
        self.assertFalse(os.path.exists(self.p("1660", "manifests", "registry.ollama.ai")))
        out = fsp.run({"action": "add", "profile": "1660", "model": "qwen3:4b", "force": True}, self.store)
        self.assertTrue(out["changed"])

    def test_pull_when_missing_and_free_space_guard(self):
        pulled = []

        def fake_pull(store, name, log):
            pulled.append(name)
            put_model(store, name, [300, int(0.8 * GB)])

        manifest = {"config": {"digest": "sha256:" + "0" * 64, "size": 300}, "layers": [{"digest": "sha256:" + "1" * 64, "size": int(0.8 * GB)}]}
        with self.assertRaises(RuntimeError):
            fsp.add(self.store, "1660", "gemma3:1b", pull=fake_pull, fetch_manifest=lambda n: manifest, free_bytes=lambda s: 2 * GB)
        self.assertEqual(pulled, [])
        out = fsp.add(self.store, "1660", "gemma3:1b", pull=fake_pull, fetch_manifest=lambda n: manifest, free_bytes=lambda s: 500 * GB)
        self.assertEqual(pulled, ["gemma3:1b"])
        self.assertTrue(out["pulled"])
        self.assertTrue(os.path.isfile(self.p("1660", "manifests", "registry.ollama.ai", "library", "gemma3", "1b")))

    def test_fit_checked_before_pull(self):
        manifest = {"config": {"digest": "sha256:" + "0" * 64, "size": 300}, "layers": [{"digest": "sha256:" + "1" * 64, "size": 7 * GB}]}
        with self.assertRaises(ValueError):
            fsp.add(self.store, "3070", "qwen3:14b", pull=lambda *a: self.fail("pulled"), fetch_manifest=lambda n: manifest,
                    free_bytes=lambda s: 500 * GB)

    def test_remove_keeps_main_store_and_shared_blobs(self):
        fsp.run({"action": "add", "profile": "3070", "model": "qwen3:4b"}, self.store)
        fsp.run({"action": "add", "profile": "3070", "model": "qwen3:1.7b"}, self.store)
        # make the two models share one blob in the profile: qwen3:1.7b's manifest also references qwen3:4b's config
        mp17 = self.p("3070", "manifests", "registry.ollama.ai", "library", "qwen3", "1.7b")
        m17 = json.load(open(mp17))
        m17["layers"].append({"digest": self.mid["config"]["digest"], "size": 500})
        open(mp17, "w").write(json.dumps(m17))
        main_before = sorted(os.listdir(os.path.join(self.store, "blobs")))
        out = fsp.run({"action": "remove", "profile": "3070", "model": "qwen3:4b"}, self.store)
        self.assertTrue(out["changed"])
        self.assertEqual(out["blobs_removed"], 1)                       # the layer; the shared config stays
        self.assertFalse(os.path.exists(self.p("3070", "manifests", "registry.ollama.ai", "library", "qwen3", "4b")))
        self.assertTrue(os.path.isdir(self.p("3070", "manifests")))
        self.assertTrue(os.path.isfile(self.p("3070", "blobs", self.mid["config"]["digest"].replace(":", "-"))))
        self.assertFalse(os.path.exists(self.p("3070", "blobs", self.mid["layers"][0]["digest"].replace(":", "-"))))
        self.assertEqual(sorted(os.listdir(os.path.join(self.store, "blobs"))), main_before)
        self.assertTrue(__import__("fleet_models").have(self.store, "qwen3:4b"))
        again = fsp.run({"action": "remove", "profile": "3070", "model": "qwen3:4b"}, self.store)
        self.assertFalse(again["changed"])

    def test_remove_keeps_unique_copy(self):
        fsp.run({"action": "add", "profile": "3070", "model": "qwen3:4b"}, self.store)
        layer = self.mid["layers"][0]["digest"].replace(":", "-")
        pb = self.p("3070", "blobs", layer)
        os.remove(pb)
        open(pb, "wb").write(b"a unique copy")         # not a link, and a different size than the main blob
        os.remove(os.path.join(self.store, "blobs", layer))
        out = fsp.run({"action": "remove", "profile": "3070", "model": "qwen3:4b"}, self.store)
        self.assertEqual(out["blobs_kept"], 1)
        self.assertTrue(os.path.isfile(pb))

    def test_profiles_validation(self):
        with self.assertRaises(ValueError):
            fsp.run({"action": "add", "profile": "9999", "model": "qwen3:1.7b"}, self.store)
        with self.assertRaises(ValueError):
            fsp.run({"action": "add", "profile": "../x", "model": "qwen3:1.7b"}, self.store)
        os.makedirs(self.p("2060"))
        with self.assertRaises(ValueError):            # existing dir, VRAM unknown -> refused unless force
            fsp.run({"action": "add", "profile": "2060", "model": "qwen3:1.7b"}, self.store)
        json.dump({"vram_mb": 6144}, open(self.p("2060", "profile.json"), "w"))
        self.assertTrue(fsp.run({"action": "add", "profile": "2060", "model": "qwen3:1.7b"}, self.store)["changed"])
        inv = fsp.run({"action": "list"}, self.store)["inventory"]
        self.assertEqual(sorted(inv["profiles"]), ["1660", "2060", "3070"])
        self.assertEqual(inv["profiles"]["1660"]["vram_mb"], 4096)

    def test_validate_args(self):
        for bad in ({"action": "nuke"}, {"action": "add", "profile": "3070", "model": "Bad Name"},
                    {"action": "add", "profile": "3070", "model": "kimi-k3:cloud"}, {"action": "add", "profile": "", "model": "qwen3:4b"}):
            with self.assertRaises(ValueError):
                fsp.validate_args(bad)
        self.assertEqual(fr.validate("profile_model", {"action": "list", "junk": 1}), {"action": "list"})
        self.assertIn("profile_model", fr.OPS)
        self.assertIn("profile_model", fr.EXEC)

    def test_site_store_refuses_without_share(self):
        with mock.patch("fleet_platform.load_conf", return_value={}):
            with self.assertRaises(RuntimeError):
                fsp.site_store()
        with mock.patch("fleet_platform.load_conf", return_value={"FLEET_CACHE_DIR": self.tmp.name}):
            with self.assertRaises(RuntimeError):        # a plain directory, not a mounted share
                fsp.site_store()
        with self.assertRaises(RuntimeError):
            fsp.check_not_root_disk("/")


if __name__ == "__main__":
    unittest.main()
