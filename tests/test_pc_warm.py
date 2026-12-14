"""Medianet PC warm groups (default model per PC group), customer safety, node-version check, and the
reclaimable-VRAM fit (idle loaded models count as free because Ollama evicts them on demand)."""
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import fleet_admission as fa  # noqa: E402
import fleet_node as fn  # noqa: E402
import fleet_nodeagent as na  # noqa: E402
import fleet_site  # noqa: E402

GB = 1_000_000_000
GPU8 = json.dumps([{"index": 0, "name": "RTX 3070", "memory_total_mb": 8192}])
INV = [{"name": "qwen3:8b", "size": int(5.23 * GB)}, {"name": "qwen3:4b", "size": int(2.6 * GB)},
       {"name": "gemma3:1b", "size": int(0.8 * GB)}, {"name": "qwen3-vl:8b", "size": int(6.19 * GB)},
       {"name": "bge-m3:latest", "size": int(1.16 * GB)}, {"name": "nomic-embed-text:latest", "size": int(0.27 * GB)}]


class FakeOllama:
    def __init__(self, inventory=INV):
        self.inventory, self.loaded, self.calls = list(inventory), [], []
        self.on_load = None

    def jget(self, url, headers=None, timeout=8):
        if url.endswith("/api/tags"):
            return {"models": self.inventory}
        if url.endswith("/api/ps"):
            return {"models": [{"name": n} for n in self.loaded]}
        raise OSError(url)

    def jpost(self, url, body, headers=None, timeout=15):
        self.calls.append((url.rsplit("/", 1)[-1], body.get("model"), body.get("keep_alive")))
        if body.get("keep_alive") == 0:
            self.loaded = [n for n in self.loaded if n != body["model"]]
        elif body.get("keep_alive") == -1:
            if self.on_load:
                self.on_load()
            self.loaded = [body["model"]]   # MAX_LOADED_MODELS=1 on the PCs
        return {}


class AgentWarm(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.oll = FakeOllama()
        self.p1 = mock.patch.object(na, "jget", self.oll.jget)
        self.p2 = mock.patch.object(na, "jpost", self.oll.jpost)
        self.p1.start(); self.p2.start()
        self.a = na.Agent({"FLEET_SITE_URL": "http://vm:8097", "FLEET_NODE_DIR": self.tmp, "FLEET_FAKE_GPUS": GPU8, "OLLAMA_URL": "http://o"})
        self.a.approved = True
        self.a.eligible_at = time.time()
        self.a.config = {"models": ["qwen3:4b"], "ctx": 4096, "warm": ["qwen3:8b"]}

    def tearDown(self):
        self.p1.stop(); self.p2.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_loads_the_group_default_with_keep_alive_forever(self):
        self.a.warm()
        self.assertEqual(self.oll.loaded, ["qwen3:8b"])
        self.assertIn(("generate", "qwen3:8b", -1), self.oll.calls)
        self.assertEqual(self.a.warm_status["state"], "loaded")
        self.assertEqual(self.a.warm_status["assigned"], ["qwen3:8b"])

    def test_no_load_during_a_customer_session(self):
        self.a.gizmo_yield = True
        self.a.warm()
        self.assertEqual(self.oll.calls, [])
        self.assertEqual(self.a.warm_status["state"], "yielded")

    def test_no_load_without_fresh_word_that_the_pc_is_free(self):
        self.a.eligible_at = time.time() - 120     # site sync failing: fail closed
        self.a.warm()
        self.assertEqual(self.oll.calls, [])

    def test_customer_arriving_during_the_load_gets_the_gpu_back(self):
        self.oll.on_load = lambda: setattr(self.a, "gizmo_yield", True)
        self.a.warm()
        self.assertEqual(self.oll.loaded, [])
        self.assertEqual(self.a.warm_status["state"], "yielded")

    def test_unload_on_yield_and_reload_when_free(self):
        self.a.warm()
        self.assertEqual(self.oll.loaded, ["qwen3:8b"])
        self.a.stop_work("Gizmo: not eligible")          # what sync_loop does on the yield transition
        self.assertEqual(self.oll.loaded, [])
        self.assertIn(("generate", "qwen3:8b", 0), self.oll.calls)
        self.a.gizmo_yield = True
        self.a.warm()
        self.assertEqual(self.oll.loaded, [])
        self.a.gizmo_yield = False                         # free again: the next minute's check reloads it
        self.a.eligible_at = time.time()
        self.a.warm()
        self.assertEqual(self.oll.loaded, ["qwen3:8b"])

    def test_other_model_served_then_default_rewarmed(self):
        self.a.warm()
        self.oll.loaded = ["gemma3:1b"]                    # a request brought another model in, evicting the default
        self.a.last_request = time.time()
        self.a.warm()
        self.assertEqual(self.oll.loaded, ["gemma3:1b"])  # never pinned against other work
        self.assertEqual(self.a.warm_status["state"], "other_loaded")
        self.a.last_request = time.time() - na.WARM_IDLE_S - 1
        self.a.warm()
        self.assertEqual(self.oll.loaded, ["qwen3:8b"])
        self.assertIn(("generate", "gemma3:1b", 0), self.oll.calls)

    def test_no_rewarm_while_a_request_is_in_flight(self):
        self.oll.loaded = ["gemma3:1b"]
        self.a.last_request = 0
        self.a.inflight.add(object())
        self.a.warm()
        self.assertEqual(self.oll.loaded, ["gemma3:1b"])
        self.assertEqual(self.a.warm_status["state"], "busy")

    def test_does_not_fit_falls_back_to_next_smaller_in_inventory(self):
        self.a.cfg["FLEET_FAKE_GPUS"] = json.dumps([{"index": 0, "name": "GTX 1660", "memory_total_mb": 6144}])
        self.a.warm()
        self.assertEqual(self.oll.loaded, ["qwen3:4b"])
        self.assertTrue(self.a.warm_status["reason"].startswith("fallback: qwen3:8b needs"))

    def test_missing_default_reported_and_fallback(self):
        self.oll.inventory = [m for m in INV if m["name"] != "qwen3:8b"]
        self.a.warm()
        self.assertIn("not in this PC's inventory yet", self.a.warm_status["reason"])
        self.assertEqual(self.oll.loaded, ["qwen3:4b"])

    def test_gpuless_pc_warms_embeddings_on_cpu(self):
        self.a.cfg["FLEET_FAKE_GPUS"] = "[]"
        with mock.patch.object(na, "smi_gpus", lambda: []):
            self.a.config["warm"] = ["bge-m3", "nomic-embed-text"]
            self.a.warm()
        self.assertEqual(self.oll.loaded, ["bge-m3:latest"])
        self.assertEqual(self.oll.calls[-1][0], "embed")

    def test_unlisted_pc_keeps_the_profile_behaviour(self):
        self.a.config = {"models": ["qwen3:4b"], "ctx": 4096, "warm": []}
        self.oll.loaded = ["gemma3:1b"]
        self.a.warm()
        self.assertEqual(self.oll.loaded, ["gemma3:1b"])  # something is loaded: left alone, as before
        self.oll.loaded = []
        self.a.warm()
        self.assertEqual(self.oll.loaded, ["qwen3:4b"])

    def test_version_check_raises_update_flag(self):
        here = os.path.dirname(na.__file__)
        files = ["fleet_nodeagent.py", "fleet_models.py"]
        same = fleet_site.node_files_hash(here, files)[0]
        self.assertEqual(same, na.files_hash(here, files))                 # VM and PC hash the same way
        with mock.patch.object(na, "jget", lambda u, timeout=10: {"node": same, "files": files, "enroll": "e1"}):
            self.assertFalse(self.a.check_version())
        with mock.patch.object(na, "jget", lambda u, timeout=10: {"node": "0" * 64, "files": files, "enroll": "e1"}):
            self.assertTrue(self.a.check_version())
        with mock.patch.object(na, "jget", lambda u, timeout=10: {"node": same, "files": files, "enroll": "e2"}):
            self.assertTrue(self.a.check_version())                          # enroll.ps1 changed since start


class SiteGroups(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.site = fleet_site.Site(os.path.join(self.tmp, "site"), cache_dir="")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_parse_groups(self):
        g = fleet_site.parse_warm_groups(fn.DEFAULT_CONFIG["pc_warm_groups"])
        self.assertEqual(g["medianet6"], ["qwen2.5:7b"])
        self.assertEqual(g["medianet10"], ["qwen3:8b"])
        self.assertEqual(g["medianet1"], ["gemma3:4b"])
        self.assertEqual(g["medianet5"], ["bge-m3", "nomic-embed-text"])
        self.assertEqual(fleet_site.pc_key("MEDIANET 6"), "medianet6")
        bad = fleet_site.parse_warm_groups([{"pcs": ["x1"], "models": ["glm-4.7-flash"]}, "junk", {"pcs": ["x2"]},
                                            {"pcs": ["x3"], "model": "qwen3:4b"}, {"pcs": ["x3"], "models": ["other"]}])
        self.assertEqual(bad, {"x3": ["qwen3:4b"]})                          # glm never, first group wins
        self.assertEqual(fleet_site.parse_warm_groups({"medianet-2": ["qwen3:4b"]}), {"medianet2": ["qwen3:4b"]})

    def test_config_assignment_and_fallback(self):
        with mock.patch.object(fleet_site.fc, "load_state", lambda: {"upstream_config": {"model_profiles": [
                {"min_vram_gb": 0, "models": ["qwen3:4b", "gemma3:1b"], "ctx": 8192}],
                "pc_warm_groups": [{"pcs": ["medianet9"], "models": ["qwen3:8b"]}]}}):
            c = self.site.node_config(8.0, "MEDIANET 9")
            self.assertEqual(c["warm"], ["qwen3:8b"])
            self.assertIn("qwen3:8b", c["models"])                           # copied to the PC like profile models
            self.assertIn("qwen3:4b", c["models"])                           # still serves the profile models
            u = self.site.node_config(8.0, "medianet3")                       # not in a group
            self.assertEqual(u["warm"], [])
            self.assertNotIn("qwen3:8b", u["models"])
            self.assertIn("qwen3:8b", self.site.needed_models())             # the VM caches group models
        with mock.patch.object(fleet_site.fc, "load_state", lambda: {}):     # hub not sending groups yet: built-in default
            self.assertEqual(self.site.warm_for("medianet7"), ["qwen2.5:7b"])

    def test_pick_prefers_no_eviction_then_weakest(self):
        s = self.site
        s.pcs = {"medianet9": {"vram_gb": 8.0, "loaded": [{"name": "qwen3:8b"}]},
                 "medianet6": {"vram_gb": 8.0, "loaded": [{"name": "qwen2.5:7b"}]},
                 "medianet7": {"vram_gb": 8.0, "loaded": []}}
        for p in s.pcs.values():
            p.update(ollama_ok=True, models=[{"name": "qwen3:8b", "size": int(5.23 * GB)}, {"name": "qwen3:4b", "size": int(2.6 * GB)}])
        s.online = lambda p: True
        s.effective_yield = lambda n, p: False
        s.inventory_routing = lambda p: "verified"
        s.fst._read = lambda: {"nodes": {n: {"status": "approved"} for n in s.pcs}}
        self.assertEqual(s.pick("qwen3:8b"), "medianet9")                   # warm default resident wins
        self.assertEqual(s.pick("qwen3:4b"), "medianet7")                   # empty card before evicting a warm default
        self.assertEqual(s.pick("qwen3:4b", exclude={"medianet7"}), "medianet6")   # then evicting an idle one is fine


K = {"hot_c": 85, "pc_slots": 1, "accept_legacy": True}
CTX = {"want": 4096, "min": 4096, "adjust": True}


def pc3070(name, used_gb, loaded=(), inflight=0, models=("qwen3:8b", "gemma3:1b")):
    return {"name": name, "online": True, "ollama_ok": True, "status": "approved", "inflight": inflight,
            "models": [{"name": m} for m in models], "loaded": [{"name": n, "size_vram": int(s * 1073741824)} for n, s in loaded],
            "gpus": [{"name": "RTX 3070", "memory_total_mb": 8192, "memory_used_mb": used_gb * 1024, "temperature_c": 50}]}


class ReclaimableVram(unittest.TestCase):
    def test_idle_small_model_is_reclaimable(self):
        """The 2026-12-15 refusal: 6.5 GB free of 8, needs 6.7 GB at 4096, while an idle gemma3:1b held 1.5 GB."""
        busy_view = [pc3070("medianet9", 1.5, loaded=[("gemma3:1b", 1.5)])]
        slots, eligible, skipped = fa.controller_members(busy_view, "qwen3:8b", 5.23, K, ctx=CTX)
        self.assertEqual(slots, 1, skipped)
        self.assertTrue(eligible[0]["evict_idle"])

    def test_inflight_work_is_never_counted(self):
        slots, _, skipped = fa.controller_members([pc3070("medianet9", 1.5, loaded=[("gemma3:1b", 1.5)], inflight=1)], "qwen3:8b", 5.23, K, ctx=CTX)
        self.assertEqual(slots, 0)
        self.assertIn("6.5 GB free of 8 GB", skipped["medianet9"])

    def test_unknown_inflight_counts_nothing(self):
        m = pc3070("medianet9", 1.5, loaded=[("gemma3:1b", 1.5)])
        m.pop("inflight")
        self.assertEqual(fa.controller_members([m], "qwen3:8b", 5.23, K, ctx=CTX)[0], 0)

    def test_fit_without_eviction_ranks_first(self):
        pcs = [pc3070("medianet9", 1.5, loaded=[("gemma3:1b", 1.5)]), pc3070("medianet10", 0.3)]
        _, eligible, _ = fa.controller_members(pcs, "qwen3:8b", 5.23, K, ctx=CTX)
        self.assertEqual([g["name"] for g in eligible], ["medianet10", "medianet9"])
        self.assertEqual([g["evict_idle"] for g in eligible], [False, True])

    def test_still_too_big_says_so(self):
        _, _, skipped = fa.controller_members([pc3070("medianet9", 2.5, loaded=[("gemma3:1b", 0.5)])], "qwen3:8b", 5.23, K, ctx=CTX)
        self.assertIn("held by idle models", skipped["medianet9"])

    def test_static_fit_also_reclaims(self):
        slots, eligible, _ = fa.controller_members([pc3070("medianet9", 1.6, loaded=[("gemma3:1b", 1.5)])], "qwen3:8b", 5.23, K)
        self.assertEqual(slots, 1)
        self.assertTrue(eligible[0]["evict_idle"])

    def test_warm_default_resident_is_plain_fit(self):
        """qwen3:8b warm on medianet9-11: the resident model is the one asked for, so no eviction is needed."""
        m = pc3070("medianet9", 6.6, loaded=[("qwen3:8b", 6.3)])
        _, eligible, _ = fa.controller_members([m], "qwen3:8b", 5.23, K, ctx=CTX)
        self.assertFalse(eligible[0]["evict_idle"])

    def test_qwen3_vl_8b_estimate_on_an_empty_3070(self):
        need = fleet_site.Site._need_gb(6.19, 4096)
        self.assertLess(need, 8.0)          # ~7.8 GB: fits an empty 8 GB card at ctx 4096 only
        self.assertGreater(fleet_site.Site._need_gb(6.19, 8192), 8.0)


if __name__ == "__main__":
    unittest.main()
