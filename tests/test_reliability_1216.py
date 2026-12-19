"""Reliability fixes 2026-12-16: site disk floor + disk_cleanup, GitHub upload account, autopublish failure detail and
flaky rerun, cafe PC reclaimable VRAM from Ollama runner processes, PC build fields at the hub, strata ignored as
user GPU use, persisted home update checks, rate-limited Donna alerts."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import dashboard_api  # noqa: E402
import fleet_admission as fa  # noqa: E402
import fleet_alerts  # noqa: E402
import fleet_autopublish as ap  # noqa: E402
import fleet_client as fc  # noqa: E402
import fleet_github_release as fgr  # noqa: E402
import fleet_node as fn  # noqa: E402
import fleet_nodeagent as na  # noqa: E402
import fleet_platform as fp  # noqa: E402
import fleet_remote as fr  # noqa: E402
import fleet_site  # noqa: E402
import fleet_update as fu  # noqa: E402
from user_gpu import Proc, evaluate  # noqa: E402


class _Dirs(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="rel1216-")
        self.old = (fp.APP_ROOT, fp.DATA_DIR, fp.CONF_FILE)
        fp.APP_ROOT, fp.DATA_DIR, fp.CONF_FILE = self.d + "/app", self.d + "/data", self.d + "/etc/site.env"
        os.makedirs(fp.APP_ROOT + "/releases"); os.makedirs(fp.DATA_DIR); os.makedirs(self.d + "/etc")

    def tearDown(self):
        fp.APP_ROOT, fp.DATA_DIR, fp.CONF_FILE = self.old
        shutil.rmtree(self.d, ignore_errors=True)

    def mkrel(self, name, age=0):
        p = os.path.join(fp.APP_ROOT, "releases", name)
        os.makedirs(p, exist_ok=True)
        open(os.path.join(p, "VERSION"), "w").write(name)
        t = time.time() - age
        os.utime(p, (t, t))
        return p


# ------------------------------------------------------------------ 1. site disk
class DiskTests(_Dirs):
    def test_prune_keeps_current_and_previous_only(self):
        for i, n in enumerate(["v1", "v2", "v3", "v4", "v5"]):
            self.mkrel(n, age=100 - i)
        fu.swap_link(os.path.join(fp.APP_ROOT, "current"), "releases/v3")
        fu.swap_link(os.path.join(fp.APP_ROOT, "previous"), "releases/v1")
        os.makedirs(os.path.join(fp.APP_ROOT, "releases", "v6.partial"))
        old_part = os.path.join(fp.APP_ROOT, "releases", "v0.partial")
        os.makedirs(old_part)
        os.utime(old_part, (time.time() - 7200, time.time() - 7200))
        removed = fu.prune()
        self.assertEqual(sorted(os.listdir(os.path.join(fp.APP_ROOT, "releases"))), ["v1", "v3", "v6.partial"])
        self.assertEqual(sorted(removed), ["v0.partial", "v2", "v4", "v5"])

    def test_prune_without_links_keeps_newest_two(self):
        for i, n in enumerate(["a", "b", "c"]):
            self.mkrel(n, age=100 - i)
        fu.prune()
        self.assertEqual(sorted(os.listdir(os.path.join(fp.APP_ROOT, "releases"))), ["b", "c"])

    def test_disk_guard_floor_and_bundle(self):
        with mock.patch.object(fu, "free_mb", return_value=382.0):                    # the VM on 2026-12-16
            self.assertIsNone(fu.disk_guard({}, 165 * 1024))                           # 150 + 3x165 KB needed
            self.assertIsNone(fu.disk_guard({}, 70 * 1024 * 1024))                     # 150 + 210 MB
            self.assertIn("3x bundle", fu.disk_guard({}, 80 * 1024 * 1024))           # 150 + 240 MB
            self.assertIn("low disk", fu.disk_guard({"FLEET_UPDATE_MIN_FREE_MB": "600"}, 165 * 1024))
        with mock.patch.object(fu, "free_mb", return_value=140.0):
            self.assertIn("low disk", fu.disk_guard({}, 165 * 1024))

    def test_low_disk_runs_cleanup_then_proceeds(self):
        m = {"channel": "site-controller", "version": "1.0.0-20991231000000", "build": 4102358400, "sha256": "x", "size": 165 * 1024}
        free = iter([100.0, 400.0, 400.0])                                              # release low; release+staging after cleanup
        cleaned = []
        with mock.patch.object(fu, "_find_release", return_value={"manifest": m, "url": "http://nowhere/b.zip", "token": None, "cfg": None, "source": "hub"}), \
             mock.patch.object(fu, "free_mb", side_effect=lambda p: next(free)), \
             mock.patch.object(fu, "cleanup_disk", side_effect=lambda: cleaned.append(1) or {"releases_removed": [], "staging_removed": [], "root_free_mb_before": 100, "root_free_mb_after": 400}), \
             mock.patch.object(fc, "http_download", side_effect=RuntimeError("download reached")), \
             mock.patch.object(fu, "ensure_site_unit", return_value=False):
            res = fu.update({"FLEET_ROOT_PUBKEY": "k", "FLEET_UPDATE_SOURCE": "github"}, restart=lambda: None, health=lambda t: True)
        self.assertEqual(cleaned, [1])
        self.assertIn("download reached", res["error"])                                 # not refused for disk

    def test_update_refuses_on_low_disk_and_reports_last_update(self):
        m = {"channel": "site-controller", "version": "1.0.0-20991231000000", "build": 4102358400, "sha256": "x", "size": 5 * 1024 * 1024}
        with mock.patch.object(fu, "_find_release", return_value={"manifest": m, "url": "http://nowhere/b.zip", "token": None, "cfg": None, "source": "hub"}), \
             mock.patch.object(fu, "free_mb", return_value=120.0), \
             mock.patch.object(fu, "cleanup_disk", return_value={"releases_removed": [], "staging_removed": [], "root_free_mb_before": 120, "root_free_mb_after": 120}) as cl, \
             mock.patch.object(fc, "http_download", side_effect=AssertionError("must not download")), \
             mock.patch.object(fu, "ensure_site_unit", return_value=False):
            res = fu.update({"FLEET_ROOT_PUBKEY": "k", "FLEET_UPDATE_SOURCE": "github"}, restart=lambda: None, health=lambda t: True)
        self.assertEqual(res["result"], "error")
        self.assertTrue(res["low_disk"])
        lu = fc.load_state()["last_update"]
        self.assertEqual(lu["result"], "skipped")
        self.assertIn("low disk", lu["reason"])
        self.assertIn("120 MB free", lu["reason"])
        cl.assert_called_once()

    def test_disk_cleanup_op_is_argless_and_cleans(self):
        self.assertEqual(fr.validate("disk_cleanup", {}), {})
        self.assertEqual(fr.validate("disk_cleanup", {"path": "/"}), {})          # extra args are dropped, never used
        for i, n in enumerate(["v1", "v2", "v3"]):
            self.mkrel(n, age=100 - i)
        fu.swap_link(os.path.join(fp.APP_ROOT, "current"), "releases/v3")
        fu.swap_link(os.path.join(fp.APP_ROOT, "previous"), "releases/v2")
        os.makedirs(os.path.join(fp.DATA_DIR, "staging"))
        open(os.path.join(fp.DATA_DIR, "staging", "old.zip"), "w").write("z")
        open(os.path.join(fp.DATA_DIR, "manifest-abc.json"), "w").write("{}")
        open(os.path.join(fp.DATA_DIR, "state.json"), "w").write("{}")
        calls = []
        with mock.patch.object(fr, "_run", side_effect=lambda args, timeout=60, env=None: calls.append(args) or {"rc": 0, "out": "", "err": ""}):
            out = fr.EXEC["disk_cleanup"]({}, {})
        self.assertEqual(out["releases_removed"], ["v1"])
        self.assertEqual(sorted(out["staging_removed"]), ["manifest-abc.json", "staging/old.zip"])
        self.assertTrue(os.path.exists(os.path.join(fp.DATA_DIR, "state.json")))
        self.assertEqual(calls, [["journalctl", "--vacuum-size=100M"]])
        self.assertEqual(fu.cleanup_disk(vacuum=lambda: {"rc": 0})["releases_removed"], [])   # idempotent
        self.assertIsInstance(out["root_free_mb_after"], int)

    def test_disk_cleanup_signed_end_to_end(self):
        st = fn.FleetState(self.d + "/hub"); pub = st.init_keys()
        jt = st.create_join_token("t", auto_approve=True)
        st.join(jt, "medianet-vm", "id1", role="site-controller")
        q = st.queue_command("medianet-vm", "disk_cleanup", {})
        c = st._read()["commands"][q["id"]]["cmd"]
        self.assertEqual(fr.verify_command(c, pub, "medianet-vm"), (True, ""))

    def test_host_stats_and_sites_low_flag(self):
        self.assertIsInstance(fp.host_stats().get("root_free_mb"), int)
        st = fn.FleetState(self.d + "/hub2"); st.init_keys()
        jt = st.create_join_token("t", auto_approve=True)
        st.join(jt, "medianet-vm", "id1", role="site-controller")
        st.join(st.create_join_token("t2", auto_approve=True), "other-vm", "id2", role="site-controller")
        st.live["medianet-vm"] = {"ts": time.time(), "payload": {"stats": {"root_free_mb": 382, "disk": {"/": {"free_gb": 0.4}}}}}
        st.live["other-vm"] = {"ts": time.time(), "payload": {"stats": {"disk": {"/": {"free_gb": 12.5}}}}}   # older agent
        rows = {r["name"]: r for r in st.sites_public()}
        self.assertEqual(rows["medianet-vm"]["root_free_mb"], 382)
        self.assertTrue(rows["medianet-vm"]["disk_low"])
        self.assertEqual(rows["other-vm"]["root_free_mb"], 12500)
        self.assertFalse(rows["other-vm"]["disk_low"])


# ------------------------------------------------------------------ 2. release pipeline
class GithubUserTests(unittest.TestCase):
    def test_token_only_in_subprocess_env(self):
        fake = mock.Mock(return_value=subprocess.CompletedProcess([], 0, stdout="gho_SECRETVALUE123\n", stderr=""))
        self.assertEqual(fgr.gh_token_for("bot-user", run=fake), "gho_SECRETVALUE123")
        self.assertEqual(fake.call_args[0][0], ["gh", "auth", "token", "-u", "bot-user"])
        env = fgr.gh_env("bot-user", token_fn=lambda u: "gho_SECRETVALUE123")
        self.assertEqual(env["GH_TOKEN"], "gho_SECRETVALUE123")
        self.assertNotIn("GITHUB_TOKEN", env)
        with mock.patch.dict(os.environ, {"FLEET_GH_USER": ""}):
            self.assertIsNone(fgr.gh_env())

    def test_bad_user_and_not_logged_in(self):
        with self.assertRaises(RuntimeError):
            fgr.gh_token_for("bad user; rm")
        fail = mock.Mock(return_value=subprocess.CompletedProcess([], 1, stdout="", stderr="no account"))
        with self.assertRaises(RuntimeError) as cm:
            fgr.gh_token_for("someone", run=fail)
        self.assertIn("not logged in", str(cm.exception))

    def test_upload_passes_env_and_scrubs(self):
        d = tempfile.mkdtemp(prefix="ghu-")
        try:
            st = fn.FleetState(d); st.init_keys()
            src = tempfile.mkdtemp(prefix="ghsrc-", dir=d)
            for f in fu.CHANNELS["home-vulcan"]:
                open(os.path.join(src, f), "w").write("1.0.0")
            st.publish("home-vulcan", src)
            seen = []

            def runner(cmd, cwd=None, timeout=600, env=None):
                seen.append((cmd[:3], (env or {}).get("GH_TOKEN")))
                if cmd[:3] == ["gh", "release", "view"]:
                    return 1, "not found"
                return 1, "HTTP 403 token gho_TOK999 lacks workflow scope"
            r = fgr.upload(d, "home-vulcan", None, "o/r", runner=runner, gh_user="bot-user", token_fn=lambda u: "gho_TOK999")
            self.assertEqual(r["result"], "error")
            self.assertNotIn("gho_TOK999", json.dumps(r))
            self.assertEqual([t for _, t in seen], ["gho_TOK999", "gho_TOK999"])
            # unset: no env passed at all (gh's active account, as before)
            seen.clear()
            with mock.patch.dict(os.environ, {"FLEET_GH_USER": ""}):
                fgr.upload(d, "home-vulcan", None, "o/r", runner=runner)
            self.assertEqual([t for _, t in seen], [None, None])
        finally:
            shutil.rmtree(d, ignore_errors=True)


class AutopublishTests(unittest.TestCase):
    OUT_FAIL = ("....F..E\nnodeagent: sync failed\nFAILED tests/test_a.py::A::test_x - AssertionError\n"
                "ERROR tests/test_b.py::B::test_y - OSError\n2 failed, 400 passed, 1 error in 99.1s\nnodeagent: noise\n")

    def mk(self, outputs, notifier=None):
        self.tmp = tempfile.mkdtemp(prefix="ap1216-")
        self.calls = []
        self.envs = []
        it = iter(outputs)

        def runner(cmd, cwd=None, timeout=600, env=None):
            self.calls.append(cmd)
            self.envs.append(env)
            return next(it)
        a = ap.AutoPublisher(self.tmp, os.path.join(self.tmp, "st"), os.path.join(self.tmp, "fs"), "py", runner=runner, notifier=notifier)
        a.log = lambda event, **kw: self.logs.append((event, kw))
        self.logs = []
        return a

    def tearDown(self):
        shutil.rmtree(getattr(self, "tmp", ""), ignore_errors=True)

    def test_parse(self):
        ids, summary = ap.parse_pytest(self.OUT_FAIL)
        self.assertEqual(ids, ["tests/test_a.py::A::test_x", "tests/test_b.py::B::test_y"])
        self.assertEqual(summary, "2 failed, 400 passed, 1 error in 99.1s")

    def test_flaky_pass_reruns_only_failed_ids(self):
        a = self.mk([(1, self.OUT_FAIL), (0, "2 passed in 1.0s")])
        ok, tail = a.test("/src")
        self.assertTrue(ok)
        self.assertIn("flaky-pass", tail)
        self.assertEqual(self.calls[1][-2:], ["tests/test_a.py::A::test_x", "tests/test_b.py::B::test_y"])
        self.assertNotIn("--ignore=tests/test_load_fleet.py", self.calls[1])
        self.assertIn("tests_flaky_pass", [e for e, _ in self.logs])

    def test_tests_run_with_durable_tmpdir(self):
        a = self.mk([(0, "1 passed in 1.0s")])
        self.assertTrue(a.test("/src")[0])
        self.assertEqual(self.envs[0]["TMPDIR"], os.path.join(a.state_dir, "test-tmp"))

    def test_real_failure_logs_ids_and_summary(self):
        a = self.mk([(1, self.OUT_FAIL), (1, "FAILED tests/test_a.py::A::test_x - boom\n1 failed, 1 passed in 1.0s")])
        ok, tail = a.test("/src")
        self.assertFalse(ok)
        self.assertEqual(tail, "2 failed, 400 passed, 1 error in 99.1s")
        self.assertEqual(a.last_test["failed"], ["tests/test_a.py::A::test_x"])
        self.assertEqual(a.last_test["rerun_summary"], "1 failed, 1 passed in 1.0s")

    def test_too_many_failures_no_rerun(self):
        out = "".join(f"FAILED tests/t.py::T::t{i} - x\n" for i in range(30)) + "30 failed in 5.0s\n"
        a = self.mk([(1, out)])
        self.assertFalse(a.test("/src")[0])
        self.assertEqual(len(self.calls), 1)

    def test_once_alerts_on_failure(self):
        sent = []
        n = mock.Mock(); n.notify.side_effect = lambda kind, text, lines=(): sent.append((kind, text, list(lines)))
        a = self.mk([(0, "abc123\n"), (1, self.OUT_FAIL), (1, self.OUT_FAIL)], notifier=n)
        exports = []
        a.export = lambda commit, dest: exports.append(dest)
        res = a.once()
        self.assertEqual(os.path.commonpath([exports[0], a.state_dir]), a.state_dir)
        self.assertEqual(res["result"], "tests-failed")
        self.assertEqual(res["failed"], ["tests/test_a.py::A::test_x", "tests/test_b.py::B::test_y"])
        self.assertEqual(sent[0][0], "autopublish_failed")
        self.assertIn("2 failed", sent[0][1])
        ev = dict(self.logs)["tests_failed"]
        self.assertEqual(ev["summary"], "2 failed, 400 passed, 1 error in 99.1s")

    def test_github_failure_alerts(self):
        n = mock.Mock()
        a = self.mk([], notifier=n)
        a.github_channels = ("site-controller",)
        with mock.patch.object(fgr, "upload", return_value={"result": "error", "tag": "t", "error": "workflow scope"}):
            a.github({"site-controller": "v1"})
        self.assertEqual(n.notify.call_args[0][0], "github_upload_failed")


# ------------------------------------------------------------------ 3. reclaimable VRAM on cafe PCs
def _pc(**kw):
    base = {"name": "medianet3", "online": True, "status": "approved", "ollama_ok": True, "yielded": False, "inflight": 0,
            "model_inventory_routing": "verified", "routable_models": [{"name": "qwen3:4b"}],
            "gpus": [{"name": "RTX 3070", "memory_total_mb": 8192, "memory_used_mb": 6500, "temperature_c": 50}], "loaded": []}
    base.update(kw)
    return base


class ReclaimTests(unittest.TestCase):
    def k(self):
        return {**fa.knobs(), "hot_c": 85.0, "pc_slots": 1}

    def test_runner_vram_counts_with_max_loaded_1(self):
        m = _pc(max_loaded_models=1, gpu_procs=[{"pid": 9, "name": "ollama.exe", "used_mb": 5800.0}])
        d = fa.reclaim_detail(m, None)
        self.assertEqual(d["runner_mb"], 5800.0)
        self.assertEqual(d["reclaim_mb"], 5800.0)
        slots, gpus, skipped = fa.controller_members([m], "qwen3:4b", 2.6, self.k())
        self.assertEqual(skipped, {})
        self.assertTrue(gpus[0]["evict_idle"])

    def test_no_runner_credit_without_max_loaded_1_or_when_busy(self):
        procs = [{"pid": 9, "name": "ollama", "used_mb": 5800.0}]
        self.assertEqual(fa.reclaim_detail(_pc(gpu_procs=procs), None)["reclaim_mb"], 0.0)
        self.assertEqual(fa.reclaim_detail(_pc(gpu_procs=procs, max_loaded_models=2), None)["reclaim_mb"], 0.0)
        self.assertEqual(fa.reclaim_detail(_pc(gpu_procs=procs, max_loaded_models=1, inflight=1), None)["reclaim_mb"], 0.0)
        self.assertEqual(fa.reclaim_detail(_pc(gpu_procs=procs, max_loaded_models=1, inflight=None), None)["reclaim_mb"], 0.0)
        other = [{"pid": 3, "name": "chrome.exe", "used_mb": 5800.0}]
        self.assertEqual(fa.reclaim_detail(_pc(gpu_procs=other, max_loaded_models=1), None)["reclaim_mb"], 0.0)

    def test_wddm_na_estimate(self):
        m = _pc(max_loaded_models=1, gpu_procs=[{"pid": 9, "name": "ollama.exe", "used_mb": None}])
        d = fa.reclaim_detail(m, None)
        self.assertTrue(d["estimate"])
        self.assertEqual(d["reclaim_mb"], 6500 - fa.DESKTOP_BASELINE_MB)

    def test_skip_reason_carries_numbers(self):
        m = _pc(gpus=[{"name": "GTX 1660", "memory_total_mb": 6144, "memory_used_mb": 5800, "temperature_c": 50}],
                loaded=[{"name": "gemma3:1b", "size_vram": 1 << 30}], inflight=1)
        _, _, skipped = fa.controller_members([m], "qwen3:4b", 2.6, self.k())
        why = skipped["medianet3"]
        self.assertIn("inflight 1", why)
        self.assertIn("loaded 1.0 GB", why)
        self.assertIn("reclaimable 0.0 GB", why)

    def test_agent_parses_compute_apps_and_max_loaded(self):
        rows = na.parse_compute_apps("1234, C:\\Program Files\\Ollama\\ollama.exe, [N/A]\n55, /usr/bin/ollama, 5120\njunk\n")
        self.assertEqual(rows, [{"pid": 1234, "name": "ollama.exe", "used_mb": None}, {"pid": 55, "name": "ollama", "used_mb": 5120.0}])
        with mock.patch.dict(os.environ, {"OLLAMA_MAX_LOADED_MODELS": "1"}):
            self.assertEqual(na.max_loaded_models({}), 1)
        with mock.patch.dict(os.environ, {"OLLAMA_MAX_LOADED_MODELS": ""}):
            self.assertIsNone(na.max_loaded_models({}))
            self.assertEqual(na.max_loaded_models({"OLLAMA_MAX_LOADED_MODELS": "3"}), 3)

    def test_site_sanitises_gpu_fields(self):
        f = fleet_site._pc_gpu_fields({"gpu_procs": [{"pid": 1, "name": "ollama.exe<script>", "used_mb": 10}, "bad", {"pid": True, "used_mb": -1}],
                                       "max_loaded_models": 1})
        self.assertEqual(f["gpu_procs"], [{"pid": 1, "name": "ollama.exescript", "used_mb": 10.0}, {"pid": None, "name": "", "used_mb": None}])
        self.assertEqual(f["max_loaded_models"], 1)
        self.assertEqual(fleet_site._pc_gpu_fields({}), {"gpu_procs": None, "max_loaded_models": None})
        self.assertIn("gpu_procs", fleet_site.Site.NODE_FIELDS)


# ------------------------------------------------------------------ 4. PC build fields at the hub
class BuildFieldTests(unittest.TestCase):
    def test_hub_row_keeps_build_fields(self):
        p = {"name": "medianet4", "online": True, "agent": "node-2", "agent_hash": "a" * 64, "ollama_version": "0.40.21",
             "models_path": "Z:\\ollama", "up_to_date": True, "asset_sha": {"ollama.zip": "b" * 64}, "max_loaded_models": 1,
             "gpu_procs": [{"pid": 1, "name": "ollama.exe", "used_mb": None}], "token": "never"}
        r = dashboard_api._pc_row(p, "medianet-vm")
        for k in ("agent_hash", "ollama_version", "models_path", "up_to_date", "asset_sha", "agent", "max_loaded_models", "gpu_procs"):
            self.assertEqual(r[k], p[k], k)
        self.assertNotIn("token", r)


# ------------------------------------------------------------------ 5. strata is our own AI
class StrataTests(unittest.TestCase):
    def test_strata_not_user_gpu_use(self):
        procs = [Proc(77, "C", 95, 14000, "strata", "/home/x/workspace/Strata/build-raider/strata --serve --pack p"),
                 Proc(78, "C", 5, 900, "python", "/home/x/workspace/Strata/.venv/bin/python serve/server.py --engine strata")]
        self.assertFalse(evaluate(procs, {}, False).in_use)


# ------------------------------------------------------------------ 6. home checks survive restarts
class HomeCheckTests(unittest.TestCase):
    def test_persisted(self):
        d = tempfile.mkdtemp(prefix="hc-")
        try:
            st = fn.FleetState(d)
            st.note_home_check("home-sonic", "192.168.1.68", "1.0.0-1", "up-to-date")
            st2 = fn.FleetState(d)
            self.assertEqual(st2.home_checks["home-sonic"]["current"], "1.0.0-1")
            self.assertEqual(st2.home_checks["home-sonic"]["result"], "up-to-date")
            self.assertEqual(oct(os.stat(os.path.join(d, "home-checks.json")).st_mode & 0o777), "0o600")
            open(os.path.join(d, "home-checks.json"), "w").write("[bad")
            self.assertEqual(fn.FleetState(d).home_checks, {})
        finally:
            shutil.rmtree(d, ignore_errors=True)


# ------------------------------------------------------------------ 7. alerts
class AlertTests(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="alerts-")
        self.box = os.path.join(self.d, "box", "outbox.md")
        self.t = [1_800_000_000.0]
        self.n = fleet_alerts.Notifier(self.box, os.path.join(self.d, "st", "alerts.json"), now=lambda: self.t[0])

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def test_off_without_outbox_dir(self):
        self.assertFalse(self.n.enabled)
        self.assertFalse(self.n.notify("host_down", "x"))
        self.assertFalse(os.path.exists(self.box))

    def test_rate_limit_and_append(self):
        os.makedirs(os.path.dirname(self.box))
        open(self.box, "w").write("[fleet-utilization 2026-12-16 18:12] Report only - pending scan note\n")
        self.assertTrue(self.n.notify("site_disk_low", "VM low", ["medianet-vm: 382 MB"]))
        self.assertFalse(self.n.notify("site_disk_low", "again"))                 # same kind within 6 h
        self.assertTrue(self.n.notify("host_down", "sonic down"))                # other kind
        self.t[0] += 6 * 3600 + 1
        self.assertTrue(self.n.notify("site_disk_low", "still low"))
        text = open(self.box).read()
        self.assertTrue(text.startswith("[fleet-utilization"))                    # pending scan note kept
        self.assertEqual(text.count("[fleet-alert "), 3)
        self.assertIn("- medianet-vm: 382 MB", text)
        with self.assertRaises(ValueError):
            self.n.notify("nope", "x")
        with mock.patch.dict(os.environ, {"FLEET_ALERTS": "0"}):
            self.assertFalse(self.n.enabled)

    def test_host_down_after_15_min(self):
        os.makedirs(os.path.dirname(self.box))
        rows = [{"name": "sonic", "online": False, "last_seen_s_ago": 60}, {"name": "raider", "online": True}]
        self.assertFalse(self.n.check_hosts(rows))
        self.t[0] += 14 * 60 + 30
        self.assertTrue(self.n.check_hosts(rows))
        self.assertIn("- sonic: not seen for 16 min", open(self.box).read())
        self.t[0] += 60
        self.assertFalse(self.n.check_hosts(rows))                               # rate limited
        self.n.check_hosts([{"name": "sonic", "online": True}])
        self.assertEqual(self.n.state()["down_since"], {})

    def test_watchdog_stamp(self):
        os.makedirs(os.path.dirname(self.box))
        stamp = os.path.join(self.d, "wd.last")
        open(stamp, "w").write(str(int(self.t[0] - 7200)))
        self.assertFalse(self.n.check_watchdog(stamp))                           # first, old: only recorded
        open(stamp, "w").write(str(int(self.t[0] - 10)))
        self.assertTrue(self.n.check_watchdog(stamp))
        self.assertFalse(self.n.check_watchdog(stamp))                           # same stamp again
        self.assertFalse(self.n.check_watchdog(os.path.join(self.d, "missing")))

    def test_sites_and_hub_tick_isolated(self):
        os.makedirs(os.path.dirname(self.box))
        fst = mock.Mock(); fst.sites_public.return_value = [{"name": "medianet-vm", "disk_low": True, "root_free_mb": 382, "disk_low_mb": 1024.0}]
        gpu = mock.Mock(); gpu.snapshot.side_effect = RuntimeError("boom")
        with mock.patch.object(fleet_alerts, "WATCHDOG_STAMP", os.path.join(self.d, "none")):
            out = fleet_alerts.hub_tick(self.n, fst, gpu)
        self.assertTrue(out["sites"])
        self.assertTrue(str(out["hosts"]).startswith("error"))
        self.assertIn("disk-cleanup", open(self.box).read())


if __name__ == "__main__":
    unittest.main()
