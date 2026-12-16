"""Dashboard model enable/disable per machine: local override file (precedence, hot reload, fail-open), minimal
list edits, atomic write, LAN-only guard, peer propagation (hop = local only, dead peer never fails the write),
matrix "enabled" flags and the vulcan-g0/g1 -> vulcan mapping. No network."""
import json
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import fleet_modelctl as mc  # noqa: E402
import host_models as hm  # noqa: E402
from test_fleet_modelctl import CFG, SITE_INV, STATE, UPSTREAM, FakeFleet, FakeGpu, snapshot  # noqa: E402

BASE = {"machines": {"raider": {"enable": ["*"], "disable": ["glm-4.7-flash*", "qwen3:30b"]},
                     "vulcan": {"enable": ["*"], "disable": []},
                     "sonic": {"enable": ["qwen3:*"], "disable": []}},
        "hosts": {"vulcan-g0": "vulcan", "vulcan-g1": "vulcan"}, "_doc": ["keep me"]}


def _write(path, obj=None, raw=None, bump=0):
    with open(path, "w") as fh:
        fh.write(raw if raw is not None else json.dumps(obj))
    t = time.time() + bump
    os.utime(path, (t, t))


class LocalOverride(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.tracked = os.path.join(self.tmp, "host-models.json")
        self.local = os.path.join(self.tmp, "host-models.local.json")
        self.stack = [mock.patch.object(hm, "DEFAULT_PATH", self.tracked), mock.patch.object(hm, "LOCAL_PATH", self.local),
                      mock.patch.dict(os.environ, {}, clear=False)]
        for p in self.stack:
            p.start()
        os.environ.pop("FLEET_HOST_MODELS", None)
        os.environ.pop("FLEET_HOST_MODELS_LOCAL", None)
        self.hm = hm.HostModels()

    def tearDown(self):
        for p in reversed(self.stack):
            p.stop()

    def test_local_wins_when_present_then_hot_reload(self):
        _write(self.tracked, BASE)
        self.assertFalse(self.hm.model_enabled("raider", "qwen3:30b"))
        self.assertTrue(self.hm.model_enabled("sonic", "qwen3:8b"))
        _write(self.local, {"machines": {"raider": {"enable": ["*"], "disable": []}}, "hosts": {}}, bump=5)
        self.assertTrue(self.hm.model_enabled("raider", "qwen3:30b"))          # local replaces tracked entirely
        self.assertTrue(self.hm.model_enabled("sonic", "llama3:8b"))            # sonic is no longer listed -> open
        os.remove(self.local)
        self.assertFalse(self.hm.model_enabled("raider", "qwen3:30b"))          # back to the tracked file

    def test_tracked_edit_is_ignored_while_local_exists(self):
        _write(self.tracked, BASE)
        _write(self.local, {"machines": {"raider": {"enable": ["*"], "disable": ["x:1b"]}}, "hosts": {}})
        self.assertFalse(self.hm.model_enabled("raider", "x:1b"))
        _write(self.tracked, {"machines": {"raider": {"enable": ["*"], "disable": ["y:1b"]}}, "hosts": {}}, bump=9)
        self.assertTrue(self.hm.model_enabled("raider", "y:1b"))

    def test_bad_local_falls_back_to_tracked_and_never_raises(self):
        _write(self.tracked, BASE)
        _write(self.local, raw="{ not json")
        self.assertFalse(self.hm.model_enabled("raider", "qwen3:30b"))          # tracked still applies
        _write(self.local, raw='{"machines": 5}', bump=3)
        self.assertFalse(self.hm.model_enabled("raider", "qwen3:30b"))

    def test_bad_everything_fails_open(self):
        _write(self.tracked, raw="nope")
        _write(self.local, raw="also nope")
        self.assertTrue(self.hm.model_enabled("raider", "qwen3:30b"))

    def test_env_override_beats_local(self):
        _write(self.local, {"machines": {"raider": {"enable": ["*"], "disable": ["a:1b"]}}, "hosts": {}})
        envf = os.path.join(self.tmp, "env.json")
        _write(envf, {"machines": {"raider": {"enable": ["*"], "disable": ["b:1b"]}}, "hosts": {}})
        os.environ["FLEET_HOST_MODELS"] = envf
        self.assertTrue(self.hm.model_enabled("raider", "a:1b"))
        self.assertFalse(self.hm.model_enabled("raider", "b:1b"))


class MinimalEdits(unittest.TestCase):
    def test_disable_adds_exact_entry_only(self):
        new, ch = hm.set_enabled(BASE, "vulcan", "Qwen3:8b", False)
        self.assertTrue(ch)
        self.assertEqual(new["machines"]["vulcan"], {"enable": ["*"], "disable": ["Qwen3:8b"]})
        self.assertEqual(new["machines"]["raider"], BASE["machines"]["raider"])
        self.assertEqual(new["_doc"], ["keep me"])
        self.assertEqual(BASE["machines"]["vulcan"]["disable"], [])             # input not mutated

    def test_disable_is_idempotent(self):
        _, ch = hm.set_enabled(BASE, "raider", "qwen3:30b", False)
        self.assertFalse(ch)

    def test_enable_removes_exact_entry(self):
        new, ch = hm.set_enabled(BASE, "raider", "qwen3:30b", True)
        self.assertTrue(ch)
        self.assertEqual(new["machines"]["raider"]["disable"], ["glm-4.7-flash*"])

    def test_enable_splits_covering_pattern_for_known_models(self):
        new, _ = hm.set_enabled(BASE, "raider", "glm-4.7-flash:latest", True, known=["glm-4.7-flash:latest", "glm-4.7-flash:q8", "qwen3:4b"])
        self.assertEqual(new["machines"]["raider"]["disable"], ["qwen3:30b", "glm-4.7-flash:q8"])

    def test_allow_listed_machine_edits_enable_list(self):
        new, _ = hm.set_enabled(BASE, "sonic", "gemma3:4b", True)
        self.assertEqual(new["machines"]["sonic"]["enable"], ["qwen3:*", "gemma3:4b"])
        self.assertEqual(new["machines"]["sonic"]["disable"], [])
        back, _ = hm.set_enabled(new, "sonic", "gemma3:4b", False)
        self.assertEqual(back["machines"]["sonic"], BASE["machines"]["sonic"])
        n2, _ = hm.set_enabled(BASE, "sonic", "qwen3:8b", False)               # covered by a glob: exact disable
        self.assertEqual(n2["machines"]["sonic"]["disable"], ["qwen3:8b"])

    def test_validation(self):
        for bad in ("", "  ", "x" * 500, "a\nb", "a\x00b", "qwen3:*"):
            with self.assertRaises(ValueError):
                hm.validate_model(bad)
        with self.assertRaises(ValueError):
            hm.validate_config({"machines": {"a": {"enable": "*"}}})
        with self.assertRaises(ValueError):
            hm.validate_config({"machines": {}, "bogus": 1})
        self.assertEqual(hm.validate_config({"machines": {"A": {}}, "hosts": {"H": "A"}})["machines"], {"a": {"enable": ["*"], "disable": []}})


class _Base(unittest.TestCase):
    def setUp(self):
        import httpx
        from fastapi import FastAPI
        self.tmp = tempfile.mkdtemp()
        self.path = os.path.join(self.tmp, "host-models.json")
        _write(self.path, BASE)
        self.env = mock.patch.dict(os.environ, {"FLEET_HOST_MODELS": self.path})
        self.env.start()
        self.peer_reqs, self.peer_fail = [], False

        def handler(req):
            if req.url.path.startswith("/gpu/models/enable"):
                self.peer_reqs.append(req)
                if self.peer_fail:
                    raise httpx.ConnectError("peer down")
                return httpx.Response(200, json={"ok": True})
            if req.url.path == "/api/tags":
                return httpx.Response(200, json={"models": []})
            return httpx.Response(404)

        app = FastAPI()
        mc.register(app, {"gpu": FakeGpu()}, UPSTREAM, None,
                    client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
                    fleet_state_fn=lambda: FakeFleet())
        self.app = app

    def tearDown(self):
        self.env.stop()

    def client(self, host="192.168.1.20"):
        from fastapi.testclient import TestClient
        return TestClient(self.app, client=(host, 50000))

    def disk(self):
        return json.load(open(self.path))


class EnableRoutes(_Base):
    def test_post_edits_minimally_and_writes_atomically(self):
        before = os.stat(self.path).st_ino
        r = self.client().post("/gpu/models/enable", json={"machine": "vulcan", "model": "qwen3:4b", "enabled": False})
        self.assertEqual(r.status_code, 200, r.text)
        j = r.json()
        self.assertTrue(j["ok"] and j["changed"])
        d = self.disk()
        self.assertEqual(d["machines"]["vulcan"]["disable"], ["qwen3:4b"])
        self.assertEqual(d["machines"]["raider"], BASE["machines"]["raider"])
        self.assertEqual(d["_doc"], ["keep me"])
        self.assertNotEqual(os.stat(self.path).st_ino, before)                  # tmp + rename, not in-place
        self.assertEqual([f for f in os.listdir(self.tmp) if f.endswith(".tmp")], [])
        self.assertFalse(hm.model_enabled("vulcan-g0", "qwen3:4b"))             # hot-reloaded by routing

    def test_enable_roundtrip(self):
        c = self.client()
        c.post("/gpu/models/enable", json={"machine": "vulcan", "model": "qwen3:4b", "enabled": False})
        r = c.post("/gpu/models/enable", json={"machine": "vulcan", "model": "qwen3:4b", "enabled": True})
        self.assertTrue(r.json()["changed"])
        self.assertEqual(self.disk()["machines"]["vulcan"]["disable"], [])

    def test_validation_errors(self):
        c = self.client()
        for body in ({"machine": "nope", "model": "a:1", "enabled": True}, {"machine": "vulcan", "model": "", "enabled": True},
                     {"machine": "vulcan", "model": "a\nb", "enabled": True}, {"machine": "vulcan", "model": "a:1", "enabled": "yes"},
                     {"machine": "vulcan", "model": "z" * 300, "enabled": False}):
            self.assertEqual(c.post("/gpu/models/enable", json=body).status_code, 400, body)
        self.assertEqual(self.disk(), BASE)

    def test_lan_guard_refuses_cloudflare_and_public_host(self):
        body = {"machine": "vulcan", "model": "qwen3:4b", "enabled": False}
        c = self.client()
        for h in ({"cf-connecting-ip": "1.2.3.4"}, {"cf-ray": "x"}, {"host": "ollama.beinno.com"}, {"host": "llm.beinno.com"}):
            self.assertEqual(c.post("/gpu/models/enable", json=body, headers=h).status_code, 403, h)
            self.assertEqual(c.put("/gpu/models/enable-config", json=BASE, headers=h).status_code, 403, h)
        self.assertEqual(self.client("8.8.8.8").post("/gpu/models/enable", json=body).status_code, 403)
        self.assertEqual(self.disk(), BASE)
        self.assertEqual(self.peer_reqs, [])

    def test_propagates_to_peer_fronts_only(self):
        r = self.client().post("/gpu/models/enable", json={"machine": "vulcan", "model": "qwen3:4b", "enabled": False})
        j = r.json()
        self.assertEqual([p["peer"] for p in j["peers"]], ["vulcan-g1"])       # not self, not sonic (raw ollama push), not the site, not llama-server
        self.assertTrue(j["peers"][0]["ok"])
        self.assertEqual(len(self.peer_reqs), 1)
        req = self.peer_reqs[0]
        self.assertEqual(str(req.url), "http://192.168.1.12:11445/gpu/models/enable")
        self.assertEqual(req.headers["x-fleet-hop"], "1")
        self.assertEqual(json.loads(req.content)["machine"], "vulcan")
        self.assertFalse(any(k.startswith("cf-") for k in req.headers))

    def test_hop_request_applies_locally_without_reforward(self):
        r = self.client().post("/gpu/models/enable", json={"machine": "vulcan", "model": "qwen3:4b", "enabled": False},
                               headers={"x-fleet-hop": "1"})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["hop"])
        self.assertEqual(r.json()["peers"], [])
        self.assertEqual(self.peer_reqs, [])
        self.assertEqual(self.disk()["machines"]["vulcan"]["disable"], ["qwen3:4b"])

    def test_dead_peer_does_not_fail_local_write(self):
        self.peer_fail = True
        r = self.client().post("/gpu/models/enable", json={"machine": "sonic", "model": "gemma3:4b", "enabled": True})
        j = r.json()
        self.assertEqual(r.status_code, 200)
        self.assertTrue(j["ok"])
        self.assertFalse(j["peers_ok"])
        self.assertFalse(j["peers"][0]["ok"])
        self.assertIn("ConnectError", j["peers"][0]["error"])
        self.assertIn("gemma3:4b", self.disk()["machines"]["sonic"]["enable"])

    def test_put_whole_config_validates_and_propagates(self):
        new = {"machines": {"raider": {"enable": ["*"], "disable": ["a:1b"]}}, "hosts": {"vulcan-g0": "vulcan"}}
        c = self.client()
        self.assertEqual(c.put("/gpu/models/enable-config", json={"config": {"machines": {"x": 5}}}).status_code, 400)
        self.assertEqual(self.disk(), BASE)
        r = c.put("/gpu/models/enable-config", json={"config": new})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.disk()["machines"]["raider"]["disable"], ["a:1b"])
        self.assertEqual(len(self.peer_reqs), 1)
        self.assertEqual(self.peer_reqs[0].method, "PUT")
        got = c.get("/gpu/models/enable-config").json()
        self.assertEqual(got["config"]["machines"]["raider"]["disable"], ["a:1b"])
        self.assertTrue(got["can_manage"])
        self.assertEqual(got["source"], self.path)

    def test_get_config_read_only_via_cloudflare(self):
        got = self.client().get("/gpu/models/enable-config", headers={"cf-ray": "x"}).json()
        self.assertFalse(got["can_manage"])
        self.assertIn("raider", got["machines"])


class MatrixFlags(_Base):
    def test_enabled_flags_and_machine_mapping(self):
        j = self.client().get("/gpu/models/matrix").json()
        cols = {c["id"]: c for c in j["columns"]}
        self.assertEqual(cols["vulcan-g1"]["machine"], "vulcan")                # vulcan-g0/g1 -> vulcan
        self.assertEqual(cols["vulcan-g1"]["enable_machine"], "vulcan")
        self.assertEqual(cols["raider"]["enable_machine"], "raider")
        self.assertIsNone(cols["unsloth-cpu"]["enable_machine"])
        rows = {r["model"]: r for r in j["rows"]}
        self.assertFalse(rows["glm-4.7-flash:latest"]["cells"]["raider"]["enabled"])
        self.assertTrue(rows["glm-4.7-flash:latest"]["cells"]["vulcan-g1"]["enabled"])
        self.assertFalse(rows["glm-4.7-flash:latest"]["cells"]["sonic"]["enabled"])   # sonic allow-list is qwen3:* only
        self.assertTrue(rows["qwen3:4b"]["cells"]["sonic"]["enabled"])
        self.assertNotIn("enabled", rows["qwen3:4b"]["cells"]["cafe-3070"])
        self.assertEqual(j["host_models"]["source"], self.path)
        self.assertTrue(j["host_models"]["can_manage"])

    def test_vulcan_columns_share_one_machine_and_toggle_follows_at_once(self):
        c = self.client()
        c.get("/gpu/models/matrix")                                             # fills the 10 s cache
        c.post("/gpu/models/enable", json={"machine": "vulcan", "model": "glm-4.7-flash:latest", "enabled": False})
        j = c.get("/gpu/models/matrix").json()
        rows = {r["model"]: r for r in j["rows"]}
        self.assertFalse(rows["glm-4.7-flash:latest"]["cells"]["vulcan-g1"]["enabled"])
        m = mc.build_matrix(snapshot() + [{**snapshot()[1], "name": "vulcan-g0"}], lambda u: CFG.get(u, {}), STATE, UPSTREAM, SITE_INV)
        cols = {x["id"]: x for x in m["columns"]}
        self.assertEqual({cols["vulcan-g0"]["machine"], cols["vulcan-g1"]["machine"]}, {"vulcan"})

    def test_cloudflare_view_is_read_only_but_shows_state(self):
        j = self.client().get("/gpu/models/matrix", headers={"cf-connecting-ip": "1.1.1.1"}).json()
        self.assertFalse(j["can_manage"])
        self.assertFalse(j["host_models"]["can_manage"])
        rows = {r["model"]: r for r in j["rows"]}
        self.assertFalse(rows["glm-4.7-flash:latest"]["cells"]["raider"]["enabled"])


if __name__ == "__main__":
    unittest.main()
