"""Per-PC model sets for the cafe PCs: profile_model pc_own / pc_group + pc-<name> targets on a temp store, the
site's restart-when-idle scheduler (fleet_site_pcprofile), the site API routes, and the hub matrix PC columns +
routes (LAN-only, confirm). No network beyond loopback test servers."""
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import fleet_modelctl as mc  # noqa: E402
import fleet_remote as fr  # noqa: E402
import fleet_site  # noqa: E402
import fleet_site_pcprofile as fpp  # noqa: E402
import fleet_site_profiles as fsp  # noqa: E402
from tests.test_fleet_modelctl import CFG, GB, SITE_INV, UPSTREAM, FakeFleet, put_model, snapshot  # noqa: E402


def blob(store, d):
    return os.path.join(store, "blobs", d.replace(":", "-"))


def digests(m):
    return [m["config"]["digest"]] + [l["digest"] for l in m["layers"]]


# ---------------------------------------------------------------- validation
class ValidateTest(unittest.TestCase):
    def test_pc_actions(self):
        self.assertEqual(fsp.validate_args({"action": "pc_own", "pc": "medianet4", "seed": "1660", "vram_mb": 4096}),
                         {"action": "pc_own", "pc": "medianet4", "seed": "1660", "vram_mb": 4096})
        self.assertEqual(fsp.validate_args({"action": "pc_group", "pc": "medianet11", "seed": "x"}), {"action": "pc_group", "pc": "medianet11"})
        self.assertEqual(fr.validate("profile_model", {"action": "pc_group", "pc": "medianet1"}), {"action": "pc_group", "pc": "medianet1"})
        self.assertEqual(fsp.validate_args({"action": "add", "profile": "pc-medianet4", "model": "qwen3:4b"})["profile"], "pc-medianet4")

    def test_rejects(self):
        bad = [{"action": "pc_own", "pc": "../x", "seed": "1660"}, {"action": "pc_own", "pc": "Medianet4", "seed": "1660"},
               {"action": "pc_own", "pc": "medianet123", "seed": "1660"}, {"action": "pc_own", "pc": "medianet4", "seed": "pc-medianet5"},
               {"action": "pc_own", "pc": "medianet4", "seed": ""}, {"action": "pc_own", "pc": "medianet4", "seed": "1660", "vram_mb": True},
               {"action": "pc_own", "pc": "medianet4", "seed": "1660", "vram_mb": 10}, {"action": "pc_group", "pc": "pc-medianet4"},
               {"action": "pc_group", "pc": "medianet 4"}, {"action": "pc_group"},
               {"action": "add", "profile": "pc-../../x", "model": "qwen3:4b"}, {"action": "add", "profile": "pc-Medianet4", "model": "qwen3:4b"},
               {"action": "remove", "profile": "pc-medianet4x", "model": "qwen3:4b"}, {"action": "rm -rf", "pc": "medianet4"}]
        for a in bad:
            with self.assertRaises(ValueError, msg=a):
                fr.validate("profile_model", a)

    def test_group_for_vram_mirrors_enroll(self):
        self.assertEqual(fsp.group_for_vram(4096), "1660")
        self.assertEqual(fsp.group_for_vram(4500), "1660")
        self.assertEqual(fsp.group_for_vram(8192), "3070")
        self.assertIsNone(fsp.group_for_vram(None))
        self.assertIsNone(fsp.group_for_vram(0))


# ---------------------------------------------------------------- site op on a temp store
class PcSetTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = os.path.join(self.tmp.name, "ollama")
        os.makedirs(os.path.join(self.store, "profiles", "1660"))
        os.makedirs(os.path.join(self.store, "profiles", "3070"))
        self.small = put_model(self.store, "qwen3:1.7b", [500, int(1.4 * GB)])
        self.mid = put_model(self.store, "qwen3:4b", [500, int(2.5 * GB)])
        self.tiny = put_model(self.store, "gemma3:1b", [300, int(0.8 * GB)])
        fsp.run({"action": "add", "profile": "3070", "model": "qwen3:4b"}, self.store)
        fsp.run({"action": "add", "profile": "3070", "model": "qwen3:1.7b"}, self.store)
        self.main_before = self.snap_main()

    def tearDown(self):
        self.tmp.cleanup()

    def p(self, *a):
        return os.path.join(self.store, "profiles", *a)

    def snap_main(self):
        b = os.path.join(self.store, "blobs")
        return {f: open(os.path.join(b, f), "rb").read() for f in os.listdir(b)}

    def assert_main_intact(self):
        self.assertEqual(self.snap_main(), self.main_before)
        self.assertTrue(os.path.isfile(self.p("3070", "manifests", "registry.ollama.ai", "library", "qwen3", "4b")))
        for d in digests(self.mid):
            self.assertTrue(os.path.samefile(blob(self.store, d), blob(self.p("3070"), d)))

    def own(self, pc="medianet7", seed="3070", **kw):
        return fsp.run({"action": "pc_own", "pc": pc, "seed": seed, **kw}, self.store, known_pcs=["medianet7", "medianet2"])

    def test_own_seeds_from_group_with_hardlinks(self):
        out = self.own(vram_mb=8192)
        self.assertTrue(out["changed"])
        self.assertEqual(out["manifests"], 2)
        self.assertEqual(out["linked"], 4)
        mp = self.p("pc-medianet7", "manifests", "registry.ollama.ai", "library", "qwen3", "4b")
        self.assertEqual(open(mp, "rb").read(), open(self.p("3070", "manifests", "registry.ollama.ai", "library", "qwen3", "4b"), "rb").read())
        self.assertFalse(os.path.exists(self.p("pc-medianet7", "manifests-v2")))
        for d in digests(self.mid) + digests(self.small):
            self.assertTrue(os.path.samefile(blob(self.store, d), blob(self.p("pc-medianet7"), d)))
        self.assertEqual(json.load(open(self.p("pc-medianet7", "profile.json")))["vram_mb"], 8192)
        self.assertEqual([x for x in os.listdir(self.p()) if x.startswith(".")], [])       # no temp folder left
        inv = out["inventory"]["profiles"]["pc-medianet7"]
        self.assertEqual(sorted(m["name"] for m in inv["models"]), ["qwen3:1.7b", "qwen3:4b"])
        self.assertEqual(inv["vram_mb"], 8192)
        again = self.own()
        self.assertFalse(again["changed"])
        self.assertIn("already", again["note"])
        self.assert_main_intact()

    def test_own_refuses_unknown_pc_and_bad_seed(self):
        with self.assertRaises(ValueError):
            fsp.run({"action": "pc_own", "pc": "medianet9", "seed": "3070"}, self.store, known_pcs=["medianet7"])
        with self.assertRaises(ValueError):
            self.own(seed="9999")                       # not an existing group profile
        self.assertFalse(os.path.exists(self.p("pc-medianet7")))
        self.assertFalse(os.path.exists(self.p("pc-medianet9")))

    def test_own_skips_a_model_whose_blob_is_missing_everywhere(self):
        fsp.run({"action": "add", "profile": "1660", "model": "gemma3:1b"}, self.store)
        os.remove(blob(self.p("1660"), self.tiny["layers"][0]["digest"]))
        os.remove(blob(self.store, self.tiny["layers"][0]["digest"]))
        self.main_before = self.snap_main()
        out = self.own(pc="medianet2", seed="1660")
        self.assertEqual(out["manifests"], 0)
        self.assertEqual(len(out["skipped"]), 1)
        self.assertTrue(os.path.isdir(self.p("pc-medianet2", "manifests")))

    def test_add_remove_target_own_folder_only(self):
        with self.assertRaises(ValueError):            # no own set yet: never created implicitly
            fsp.run({"action": "add", "profile": "pc-medianet7", "model": "gemma3:1b"}, self.store)
        self.own()
        out = fsp.run({"action": "add", "profile": "pc-medianet7", "model": "gemma3:1b"}, self.store)
        self.assertTrue(out["changed"])
        self.assertTrue(os.path.isfile(self.p("pc-medianet7", "manifests", "registry.ollama.ai", "library", "gemma3", "1b")))
        self.assertFalse(os.path.exists(self.p("3070", "manifests", "registry.ollama.ai", "library", "gemma3")))
        out = fsp.run({"action": "remove", "profile": "pc-medianet7", "model": "qwen3:4b"}, self.store)
        self.assertEqual(out["blobs_removed"], 2)
        self.assertFalse(os.path.exists(self.p("pc-medianet7", "manifests", "registry.ollama.ai", "library", "qwen3", "4b")))
        self.assert_main_intact()

    def test_back_to_group_removes_only_that_folder(self):
        self.own()
        self.own(pc="medianet2", seed="3070")
        fsp.run({"action": "add", "profile": "pc-medianet7", "model": "gemma3:1b"}, self.store)
        out = fsp.run({"action": "pc_group", "pc": "medianet7"}, self.store)
        self.assertTrue(out["changed"])
        self.assertEqual(out["manifests_removed"], 3)
        self.assertEqual(out["blobs_removed"], 6)
        self.assertEqual(out["blobs_kept"], 0)
        self.assertFalse(os.path.exists(self.p("pc-medianet7")))
        self.assertNotIn("pc-medianet7", out["inventory"]["profiles"])
        self.assertIn("pc-medianet2", out["inventory"]["profiles"])
        self.assertTrue(os.path.isfile(self.p("pc-medianet2", "manifests", "registry.ollama.ai", "library", "qwen3", "4b")))
        self.assert_main_intact()
        again = fsp.run({"action": "pc_group", "pc": "medianet7"}, self.store)
        self.assertFalse(again["changed"])

    def test_back_to_group_keeps_a_sole_copy_and_hides_the_leftover(self):
        self.own()
        only = blob(self.p("pc-medianet7"), "sha256:" + "ab" * 32)
        open(only, "wb").write(b"only copy")
        out = fsp.run({"action": "pc_group", "pc": "medianet7"}, self.store)
        self.assertEqual(out["blobs_kept"], 1)
        self.assertFalse(os.path.exists(self.p("pc-medianet7")))
        left = os.path.join(self.store, out["left_in"])
        self.assertTrue(os.path.basename(left).startswith(".pc-medianet7.retired-"))
        self.assertTrue(os.path.isfile(os.path.join(left, "blobs", os.path.basename(only))))
        self.assertFalse(os.path.exists(os.path.join(left, "manifests")))     # the PC can never pick it
        self.assertNotIn(os.path.basename(left), fsp.list_profiles(self.store))
        self.assert_main_intact()

    def test_back_to_group_never_follows_links_into_the_main_store(self):
        pdir = self.p("pc-medianet7")
        os.makedirs(os.path.join(pdir, "manifests"))
        os.symlink(os.path.join(self.store, "blobs"), os.path.join(pdir, "blobs"))
        fsp.run({"action": "pc_group", "pc": "medianet7"}, self.store)
        self.assertFalse(os.path.lexists(pdir))
        self.assert_main_intact()
        os.makedirs(os.path.join(pdir, "blobs"))
        os.makedirs(os.path.join(pdir, "manifests"))
        d = digests(self.mid)[1]
        os.symlink(blob(self.store, d), blob(pdir, d))
        fsp.run({"action": "pc_group", "pc": "medianet7"}, self.store)
        self.assert_main_intact()

    def test_back_to_group_refuses_a_symlinked_pc_folder(self):
        os.symlink(self.p("3070"), self.p("pc-medianet7"))
        with self.assertRaises(RuntimeError):
            fsp.run({"action": "pc_group", "pc": "medianet7"}, self.store)
        self.assert_main_intact()

    def test_op_checks_site_pcs_and_schedules_restart(self):
        calls = []

        def api(method, path, body=None):
            calls.append((method, path, body))
            if path == "/v1/pcs/known":
                return {"pcs": ["medianet7"]}
            return {"ok": True, "state": "waiting", "want": body["want"]}
        with mock.patch.object(fsp, "site_store", return_value=self.store), mock.patch.object(fsp, "check_not_root_disk"):
            out = fsp.op_profile_model({"action": "pc_own", "pc": "medianet7", "seed": "3070"}, {}, api=api)
            self.assertEqual(out["restart"], {"scheduled": True, "state": "waiting", "want": "own"})
            with self.assertRaises(ValueError):
                fsp.op_profile_model({"action": "pc_own", "pc": "medianet2", "seed": "3070"}, {}, api=api)
            out = fsp.op_profile_model({"action": "pc_group", "pc": "medianet7"}, {}, api=api)
            self.assertEqual(out["restart"]["want"], "group")
            out = fsp.op_profile_model({"action": "add", "profile": "3070", "model": "gemma3:1b"}, {}, api=api)
            self.assertNotIn("restart", out)                 # live change, no restart

            def down(method, path, body=None):
                if path == "/v1/pcs/known":
                    return {"pcs": ["medianet7"]}
                raise OSError("connection refused")
            out = fsp.op_profile_model({"action": "pc_own", "pc": "medianet7", "seed": "3070"}, {}, api=down)
            self.assertTrue(out["changed"])
            self.assertFalse(out["restart"]["scheduled"])
        self.assertEqual([c[1] for c in calls], ["/v1/pcs/known", "/v1/pcs/medianet7/restart-when-idle", "/v1/pcs/known",
                                                 "/v1/pcs/medianet7/restart-when-idle"])


# ---------------------------------------------------------------- site scheduler
def site_with(tmp, pcs, nodes=None):
    site = fleet_site.Site(os.path.join(tmp, "site"))
    site.pcs = pcs
    audits = []
    nodes = nodes if nodes is not None else {n: {"status": "approved", "role": "pc"} for n in pcs}
    site.fst = SimpleNamespace(_read=lambda: {"nodes": nodes}, audit=lambda *a, **k: audits.append((a, k)))
    site.eligibility = lambda name: (True, "", None)
    site.audits = audits
    return site


class SchedulerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.pc = {"ts": time.time(), "inflight": 0, "models_path": "Z:\\ollama\\profiles\\3070"}
        self.site = site_with(self.tmp, {"medianet7": self.pc}, nodes={"medianet7": {"role": "pc"}, "medianet-x": {"role": "site"}})

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def jobs(self):
        return [j for j in self.site.jobs.values() if j["node"] == "medianet7"]

    def test_folder_rules(self):
        self.assertEqual(fpp.folder_of("Z:\\ollama\\profiles\\pc-medianet7\\"), "pc-medianet7")
        self.assertEqual(fpp.folder_of("/mnt/ai-models/ollama/profiles/3070"), "3070")
        self.assertEqual(fpp.folder_of(None), "")
        self.assertTrue(fpp.applied("Z:\\ollama\\profiles\\PC-medianet7", "medianet7", "own"))
        self.assertFalse(fpp.applied("Z:\\ollama\\profiles\\3070", "medianet7", "own"))
        self.assertTrue(fpp.applied("Z:\\ollama\\profiles\\3070", "medianet7", "group"))
        self.assertIsNone(fpp.applied("", "medianet7", "own"))
        self.assertEqual(fpp.known(self.site), ["medianet7"])

    def test_schedule_validates(self):
        with self.assertRaises(KeyError):
            fpp.schedule(self.site, "medianet-x", "own")
        with self.assertRaises(ValueError):
            fpp.schedule(self.site, "medianet7", "reboot")

    def test_waits_for_idle_then_reruns_once(self):
        fpp.schedule(self.site, "medianet7", "own")
        self.assertEqual(self.site.meta[fpp.META_KEY]["medianet7"]["want"], "own")
        self.site.eligibility = lambda name: (False, "customer session", None)
        self.assertIsNone(fpp.tick(self.site, "medianet7"))
        self.assertEqual(fpp.node_fields(self.site, "medianet7")["profile_restart"]["reason"], "customer session")
        self.site.eligibility = lambda name: (True, "", None)
        self.pc["inflight"] = 1
        self.assertIsNone(fpp.tick(self.site, "medianet7"))
        self.pc["inflight"], self.pc["_pc_jobs"] = 0, {"r1": {}}
        self.assertIsNone(fpp.tick(self.site, "medianet7"))
        self.pc["_pc_jobs"], self.pc["yielded"] = {}, True
        self.assertIsNone(fpp.tick(self.site, "medianet7"))
        self.pc["yielded"], self.pc["ts"] = False, 0
        self.assertIsNone(fpp.tick(self.site, "medianet7"))
        self.assertEqual(fpp.node_fields(self.site, "medianet7")["profile_restart"]["reason"], "PC offline")
        self.assertEqual(self.jobs(), [])
        self.pc["ts"] = time.time()
        j = fpp.tick(self.site, "medianet7")
        self.assertEqual((j["type"], j["by"]), ("update_agent", "pc_profile"))
        self.assertIsNone(fpp.tick(self.site, "medianet7"))            # not again within RETRY_S
        self.assertEqual(len(self.jobs()), 1)
        self.assertEqual(fpp.node_fields(self.site, "medianet7")["profile_restart"]["state"], "restarting")
        self.pc["models_path"] = "Z:\\ollama\\profiles\\pc-medianet7"
        fpp.tick(self.site, "medianet7")
        self.assertEqual(fpp.node_fields(self.site, "medianet7"), {})
        self.assertNotIn("medianet7", self.site.meta[fpp.META_KEY])

    def test_retries_then_gives_up(self):
        fpp.schedule(self.site, "medianet7", "own")
        for i in range(fpp.MAX_TRIES):
            self.assertIsNotNone(fpp.tick(self.site, "medianet7"))
            self.site.meta[fpp.META_KEY]["medianet7"]["sent_at"] -= fpp.RETRY_S + 1
        self.assertIsNone(fpp.tick(self.site, "medianet7"))
        self.assertEqual(fpp.node_fields(self.site, "medianet7")["profile_restart"]["state"], "gave_up")
        self.assertEqual(len(self.jobs()), fpp.MAX_TRIES)

    def test_sync_delivers_the_job_and_state_frame_shows_it(self):
        fpp.schedule(self.site, "medianet7", "group")
        self.pc["models_path"] = "Z:\\ollama\\profiles\\pc-medianet7"
        self.site.fst = SimpleNamespace(_read=lambda: {"nodes": {"medianet7": {"role": "pc", "status": "approved", "serve_url": "http://192.168.1.107:11434"}}},
                                        audit=lambda *a, **k: None)
        r = self.site.sync("medianet7", {"models_path": "Z:\\ollama\\profiles\\pc-medianet7", "models": [], "gpus": []})
        self.assertEqual([j["type"] for j in r["jobs"]], ["update_agent"])
        n = next(x for x in self.site.state_frame()["nodes"] if x["name"] == "medianet7")
        self.assertEqual(n["profile_restart"]["want"], "group")
        self.site.sync("medianet7", {"models_path": "Z:\\ollama\\profiles\\3070", "models": [], "gpus": []})
        n = next(x for x in self.site.state_frame()["nodes"] if x["name"] == "medianet7")
        self.assertNotIn("profile_restart", n)

    def test_meta_persists(self):
        fpp.schedule(self.site, "medianet7", "own")
        again = fleet_site.Site(os.path.join(self.tmp, "site"))
        self.assertEqual(again.meta[fpp.META_KEY]["medianet7"]["want"], "own")


class SiteApiTest(unittest.TestCase):
    def test_known_and_restart_routes(self):
        import fleet_gizmo as fg
        import fleet_siteapi as api
        d = tempfile.mkdtemp()
        try:
            with mock.patch.dict(os.environ, {"FLEET_API_TOKEN_FILE": d + "/tok"}):
                site = site_with(d, {"medianet7": {"ts": time.time()}})
                a = api.Api(site, fg.Creds(d + "/g.enc", d + "/k"), ("127.0.0.1", "127.0.0.1"))
                srv = ThreadingHTTPServer(("127.0.0.1", 0), api.make_handler(a))
                threading.Thread(target=srv.serve_forever, daemon=True).start()

                def call(method, path, body=None, tok=a.token):
                    rq = urllib.request.Request(f"http://127.0.0.1:{srv.server_address[1]}{path}", method=method,
                                                data=json.dumps(body).encode() if body is not None else None,
                                                headers={"X-Fleet-Api": tok, "Content-Type": "application/json"})
                    try:
                        with urllib.request.urlopen(rq, timeout=10) as r:
                            return r.status, json.loads(r.read())
                    except urllib.error.HTTPError as e:
                        return e.code, json.loads(e.read() or b"{}")
                try:
                    self.assertEqual(call("GET", "/v1/pcs/known"), (200, {"pcs": ["medianet7"]}))
                    self.assertEqual(call("GET", "/v1/pcs/known", tok="wrong")[0], 401)
                    st, j = call("POST", "/v1/pcs/medianet7/restart-when-idle", {"want": "own"})
                    self.assertEqual((st, j["want"], j["state"]), (200, "own", "waiting"))
                    self.assertEqual(call("POST", "/v1/pcs/nobody/restart-when-idle", {"want": "own"})[0], 404)
                    self.assertEqual(call("POST", "/v1/pcs/medianet7/restart-when-idle", {"want": "now"})[0], 400)
                finally:
                    srv.shutdown()
        finally:
            shutil.rmtree(d)


# ---------------------------------------------------------------- hub matrix + routes
MEMBERS = [
    {"name": "medianet2", "node_id": "n2", "online": True, "vram_gb": 4.0, "gpu": "GTX 1650", "inflight": 0,
     "models_path": "Z:\\ollama\\profiles\\1660", "models": [{"name": "qwen3:1.7b", "size": int(1.4 * GB)}]},
    {"name": "medianet7", "node_id": "n7", "online": True, "vram_gb": 8.0, "inflight": 1, "customer_active": False,
     "models_path": "Z:\\ollama\\profiles\\3070", "pc_models": [{"name": "qwen3:4b", "size": int(2.5 * GB)}],
     "profile_restart": {"want": "own", "state": "waiting", "reason": "a request is in flight"}},
    {"name": "medianet9", "node_id": "n9", "online": False, "vram_gb": 8.0, "models_path": "Z:\\ollama\\profiles\\pc-medianet9"},
    {"name": "medianet 1", "node_id": "gizmo:medianet 1", "online": None},
    {"name": "pc-105", "node_id": "n105", "online": True, "vram_gb": 8.0},
]
INV = {**SITE_INV, "profiles": {**SITE_INV["profiles"],
                                "pc-medianet7": {"vram_mb": 8192, "models": [{"name": "qwen3:4b", "size": int(2.5 * GB)},
                                                                             {"name": "gemma3:1b", "size": int(0.8 * GB)}]},
                                "pc-medianet9": {"vram_mb": 8192, "models": []}}}
STATE = {"medianet-vm": {"members": MEMBERS}}


class PcMatrixTest(unittest.TestCase):
    def setUp(self):
        self.m = mc.build_matrix(snapshot(), lambda u: CFG.get(u, {}), STATE, UPSTREAM, INV)
        self.cols = {c["id"]: c for c in self.m["columns"]}
        self.rows = {r["model"]: r for r in self.m["rows"]}

    def test_columns(self):
        ids = list(self.cols)
        self.assertEqual(ids[-4:], ["pc-medianet2", "pc-medianet7", "pc-medianet9", "pc-pc-105"])
        self.assertIn("cafe-1660", ids)
        self.assertIn("cafe-3070", ids)
        self.assertNotIn("cafe-pc-medianet7", ids)                    # a PC set is never a group column
        self.assertFalse([c for c in ids if "medianet 1" in c])        # Gizmo-only row skipped
        self.assertFalse(self.cols["pc-pc-105"]["manageable"])         # name outside the strict shape
        self.assertFalse(self.cols["pc-pc-105"]["can_own"])

    def test_follows_group(self):
        c = self.cols["pc-medianet2"]
        self.assertEqual((c["follows"], c["group"], c["profile"], c["folder"]), ("group", "1660", "1660", "1660"))
        self.assertFalse(c["manageable"])
        self.assertTrue(c["can_own"])
        self.assertFalse(c["applies_at_restart"])
        self.assertEqual(c["vram_mb"], 4096)
        self.assertAlmostEqual(c["limit_bytes"] / GB, 2.08, places=2)
        self.assertFalse(c["busy"])
        self.assertTrue(self.rows["qwen3:1.7b"]["cells"]["pc-medianet2"]["installed"])
        self.assertTrue(self.rows["qwen3:1.7b"]["cells"]["pc-medianet2"]["live"])
        self.assertFalse(self.rows["qwen3:4b"]["cells"]["pc-medianet2"]["fits"])

    def test_own_set_pending_restart(self):
        c = self.cols["pc-medianet7"]
        self.assertEqual((c["follows"], c["profile"], c["folder"]), ("own", "pc-medianet7", "3070"))
        self.assertTrue(c["applies_at_restart"])
        self.assertEqual(c["restart"]["state"], "waiting")
        self.assertTrue(c["manageable"])
        self.assertTrue(c["can_group"])
        self.assertTrue(c["busy"])
        self.assertEqual(c["busy_reason"], "request in flight")
        self.assertTrue(self.rows["gemma3:1b"]["cells"]["pc-medianet7"]["installed"])
        self.assertFalse(self.rows["gemma3:1b"]["cells"]["pc-medianet7"]["live"])
        self.assertTrue(self.rows["qwen3:4b"]["cells"]["pc-medianet7"]["live"])
        self.assertFalse(self.rows["qwen3:1.7b"]["cells"]["pc-medianet7"]["installed"])

    def test_own_set_applied(self):
        c = self.cols["pc-medianet9"]
        self.assertEqual(c["follows"], "own")
        self.assertFalse(c["applies_at_restart"])
        self.assertFalse(c["online"])
        self.assertFalse(c["busy"])

    def test_back_to_group_pending(self):
        inv = {**INV, "profiles": {k: v for k, v in INV["profiles"].items() if k != "pc-medianet9"}}
        c = next(x for x in mc.build_matrix([], lambda u: {}, STATE, UPSTREAM, inv)["columns"] if x["id"] == "pc-medianet9")
        self.assertEqual((c["follows"], c["profile"], c["folder"]), ("group", "3070", "pc-medianet9"))
        self.assertTrue(c["applies_at_restart"])

    def test_no_inventory(self):
        c = next(x for x in mc.build_matrix([], lambda u: {}, STATE, UPSTREAM, None)["columns"] if x["id"] == "pc-medianet2")
        self.assertIsNone(c["own"])
        self.assertFalse(c["manageable"])
        self.assertFalse(c["can_own"])
        self.assertFalse(c["applies_at_restart"])


class FakeGpu:
    state = STATE

    def snapshot(self):
        return snapshot()

    def host_cfg(self, url):
        return CFG.get(url, {})


class PcRoutesTest(unittest.TestCase):
    def setUp(self):
        import httpx
        from fastapi import FastAPI
        self.hhome = tempfile.TemporaryDirectory()
        open(os.path.join(self.hhome.name, "config.yaml"), "w").write("x: 1\n")
        self.env = mock.patch.dict(os.environ, {"FLEET_HERMES_HOME": self.hhome.name})
        self.env.start()
        self.fleet = FakeFleet(INV)
        self.app = FastAPI()
        mc.register(self.app, {"gpu": FakeGpu()}, UPSTREAM, None,
                    client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"models": []}))),
                    fleet_state_fn=lambda: self.fleet)

    def tearDown(self):
        self.env.stop()
        self.hhome.cleanup()

    def client(self, host="192.168.1.20"):
        from fastapi.testclient import TestClient
        return TestClient(self.app, client=(host, 50000))

    def test_install_remove_on_own_set(self):
        with self.client() as c:
            r = c.post("/gpu/models/install", json={"pc": "medianet7", "model": "qwen3:1.7b"})
            self.assertEqual(r.status_code, 202, r.text)
            self.assertEqual(self.fleet.queued[-1]["args"], {"action": "add", "profile": "pc-medianet7", "model": "qwen3:1.7b", "force": False})
            r = c.post("/gpu/models/install", json={"pc": "medianet7", "model": "gemma3:1b"})
            self.assertTrue(r.json().get("already"))
            r = c.post("/gpu/models/remove", json={"pc": "medianet7", "model": "gemma3:1b", "confirm": True})
            self.assertEqual(r.status_code, 202, r.text)
            self.assertEqual(self.fleet.queued[-1]["args"], {"action": "remove", "profile": "pc-medianet7", "model": "gemma3:1b"})
            self.assertEqual(c.post("/gpu/models/remove", json={"pc": "medianet7", "model": "gemma3:1b"}).status_code, 400)

    def test_pc_following_group_is_not_changed_by_installs(self):
        with self.client() as c:
            r = c.post("/gpu/models/install", json={"pc": "medianet2", "model": "gemma3:1b"})
            self.assertEqual(r.status_code, 409)
            self.assertTrue(r.json()["can_own"])
            self.assertEqual(c.post("/gpu/models/install", json={"pc": "medianet5", "model": "gemma3:1b"}).status_code, 404)
            self.assertEqual(c.post("/gpu/models/install", json={"pc": "../x", "model": "gemma3:1b"}).status_code, 400)
            self.assertEqual(c.post("/gpu/models/install", json={"pc": "medianet7", "host": "raider", "model": "gemma3:1b"}).status_code, 400)
            self.assertEqual(c.post("/gpu/models/install", json={"host": "pc-medianet7", "model": "gemma3:1b"}).status_code, 404)
        self.assertFalse(self.fleet.queued)

    def test_own_set_and_back_to_group(self):
        with self.client() as c:
            r = c.post("/gpu/models/pc-profile", json={"pc": "medianet2", "mode": "own"})
            self.assertEqual(r.status_code, 202, r.text)
            self.assertEqual(self.fleet.queued[-1]["args"], {"action": "pc_own", "pc": "medianet2", "seed": "1660", "vram_mb": 4096})
            self.assertIn("next restart", r.json()["note"])
            jid = r.json()["job"]
            q = self.fleet.queued[-1]
            self.fleet.cmds[q["id"]].update(status="done", result={"ok": True, "result": {"action": "pc_own", "changed": True,
                                                                                          "restart": {"scheduled": True}, "inventory": INV}})
            j = c.get(f"/gpu/models/jobs/{jid}").json()
            self.assertEqual((j["state"], j["action"], j["target"]), ("done", "own_set", "pc-medianet2"))
            self.assertTrue(c.post("/gpu/models/pc-profile", json={"pc": "medianet7", "mode": "own"}).json()["already"])
            self.assertEqual(c.post("/gpu/models/pc-profile", json={"pc": "medianet7", "mode": "group"}).status_code, 400)
            self.assertEqual(c.post("/gpu/models/pc-profile", json={"pc": "medianet7", "mode": "group", "confirm": "yes"}).status_code, 400)
            r = c.post("/gpu/models/pc-profile", json={"pc": "medianet7", "mode": "group", "confirm": True})
            self.assertEqual(r.status_code, 202, r.text)
            self.assertEqual(self.fleet.queued[-1]["args"], {"action": "pc_group", "pc": "medianet7"})
            self.assertTrue(c.post("/gpu/models/pc-profile", json={"pc": "medianet2", "mode": "group", "confirm": True}).json()["already"])
            self.assertEqual(c.post("/gpu/models/pc-profile", json={"pc": "medianet2", "mode": "reboot"}).status_code, 400)
            self.assertEqual(c.post("/gpu/models/pc-profile", json={"pc": "pc-105", "mode": "own"}).status_code, 400)
            self.assertEqual(c.post("/gpu/models/pc-profile", json={"pc": "medianet5", "mode": "own"}).status_code, 404)
        self.assertEqual(len(self.fleet.queued), 2)

    def test_lan_only(self):
        for host, hdr in (("10.0.0.5", {}), ("127.0.0.1", {"CF-Connecting-IP": "1.2.3.4"}), ("192.168.1.20", {"host": "ollama.beinno.com"})):
            with self.client(host) as c:
                self.assertEqual(c.post("/gpu/models/pc-profile", json={"pc": "medianet2", "mode": "own"}, headers=hdr).status_code, 403)
                self.assertEqual(c.post("/gpu/models/install", json={"pc": "medianet7", "model": "qwen3:1.7b"}, headers=hdr).status_code, 403)
        self.assertFalse(self.fleet.queued)

    def test_matrix_route_lists_pc_columns(self):
        with self.client() as c:
            m = c.get("/gpu/models/matrix").json()
        pcs = [x for x in m["columns"] if x["kind"] == "cafe_pc"]
        self.assertEqual([x["pc"] for x in pcs], ["medianet2", "medianet7", "medianet9", "pc-105"])
        self.assertNotIn("_cols", m)


if __name__ == "__main__":
    unittest.main()
