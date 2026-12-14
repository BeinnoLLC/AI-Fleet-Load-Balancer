"""Home-node updater (sonic release mode, vulcan git mode) and raider's auto-publisher."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import fleet_sign as fs  # noqa: E402
import fleet_update as fu  # noqa: E402
import fleet_homeupdate as hu  # noqa: E402
import fleet_autopublish as ap  # noqa: E402

SEED, PUB = fs.generate_keypair()
OTHER_SEED, _ = fs.generate_keypair()


class Hub:
    """Fake hub: serves one signed manifest + its zip; /health answers from a dict."""

    def __init__(self, tmp):
        self.tmp, self.manifest, self.zip, self.health, self.calls = tmp, None, None, {}, []

    def publish(self, files: dict, channel="home-sonic", build=100, seed=SEED, extra=None, meta=None):
        src = tempfile.mkdtemp(dir=self.tmp)
        for n, txt in files.items():
            os.makedirs(os.path.dirname(os.path.join(src, n)) or src, exist_ok=True)
            open(os.path.join(src, n), "w").write(txt)
        self.zip = os.path.join(self.tmp, f"b{build}.zip")
        m = fu.build_bundle(src, channel, self.zip, build=build, files=list(files), extra=extra, meta=meta)
        self.manifest = fu.sign_manifest(m, seed)
        return self.manifest

    def http(self, url, timeout=15):
        self.calls.append(url)
        if "/fleet/release/latest" in url:
            return 200, dict(self.manifest)
        for k, v in self.health.items():
            if url.startswith(k):
                if isinstance(v, Exception):
                    raise v
                return v
        raise OSError("unreachable")

    def download(self, url, dest):
        shutil.copy(self.zip, dest)
        import hashlib
        return hashlib.sha256(open(dest, "rb").read()).hexdigest(), os.path.getsize(dest)


class Systemd:
    def __init__(self):
        self.restarts, self.fail_active = [], set()

    def run(self, cmd, cwd=None, timeout=120):
        if cmd[0] == "git":
            p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)
            return p.returncode, p.stdout + p.stderr
        if "restart" in cmd:
            self.restarts.append(cmd[-1])
            return 0, ""
        if "is-active" in cmd:
            return (3, "failed") if cmd[-1] in self.fail_active else (0, "active")
        return 0, ""


class Clock:
    def __init__(self):
        self.t = 1_000_000.0

    def now(self):
        return self.t

    def sleep(self, s):
        self.t += s


SONIC_FILES = {"fleet-agent.py": "agent v1", "user_gpu.py": "ug v1", "fleet/ollama-proxy.py": "proxy v1", "VERSION": "1.0"}


def sonic_cfg(tmp):
    return {"FLEET_ROOT_PUBKEY": PUB, "FLEET_CHANNEL": "home-sonic", "FLEET_HOME_MODE": "release", "FLEET_HUB_URL": "http://hub",
            "FLEET_APP_ROOT": os.path.join(tmp, "app"), "FLEET_DATA_DIR": os.path.join(tmp, "data"),
            "FLEET_HOME_UNITS": "fleet-agent.service=fleet-agent.py,user_gpu.py;ollama-fleet-proxy.service=fleet/ollama-proxy.py",
            "FLEET_HOME_IDLE": "ollama-fleet-proxy.service=http://hub/health#sonic",
            "FLEET_HOME_HEALTH": "ollama-fleet-proxy.service=http://127.0.0.1:11435/api/version;fleet-agent.service=active",
            "FLEET_HOME_IDLE_WAIT_S": "120", "FLEET_HOME_IDLE_POLL_S": "20", "FLEET_HOME_HEALTH_WAIT_S": "30", "FLEET_HOME_SETTLE_S": "1"}


class ReleaseMode(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.hub, self.sd, self.clock = Hub(self.tmp), Systemd(), Clock()
        self.hub.health = {"http://hub/health": (200, {"hosts": {"sonic": {"inflight": 0, "queued": 0}}}),
                           "http://127.0.0.1:11435": (200, {"version": "x"})}

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def up(self, **over):
        return hu.Updater({**sonic_cfg(self.tmp), **over}, http=self.hub.http, download=self.hub.download, runner=self.sd.run,
                          sleep=self.clock.sleep, now=self.clock.now)

    def first(self):
        self.hub.publish(SONIC_FILES, build=100)
        r = self.up().check(install_only=True)
        self.assertEqual(r["result"], "updated")
        self.assertEqual(self.sd.restarts, [])

    def test_install_then_up_to_date(self):
        self.first()
        self.assertTrue(os.path.exists(os.path.join(self.tmp, "app", "current", "fleet-agent.py")))
        self.assertEqual(self.up().check()["result"], "up-to-date")

    def test_signature_failure_changes_nothing(self):
        self.first()
        self.hub.publish({**SONIC_FILES, "fleet-agent.py": "evil"}, build=200, seed=OTHER_SEED)
        r = self.up().check()
        self.assertEqual(r["result"], "error")
        self.assertIn("signature", r["error"])
        self.assertEqual(open(os.path.join(self.tmp, "app", "current", "fleet-agent.py")).read(), "agent v1")
        self.assertEqual(self.sd.restarts, [])

    def test_wrong_channel_refused(self):
        self.first()
        self.hub.publish(SONIC_FILES, channel="home-vulcan", build=200)
        self.assertIn("signature", self.up().check()["error"])

    def test_checksum_mismatch_refused(self):
        self.first()
        self.hub.publish({**SONIC_FILES, "user_gpu.py": "ug v2"}, build=200)
        with open(self.hub.zip, "ab") as fh:
            fh.write(b"tampered")
        r = self.up().check()
        self.assertIn("checksum", r["error"])
        self.assertEqual(self.sd.restarts, [])

    def test_only_touched_units_restart(self):
        self.first()
        self.hub.publish({**SONIC_FILES, "user_gpu.py": "ug v2"}, build=200)
        r = self.up().check()
        self.assertEqual(r["result"], "updated")
        self.assertEqual(self.sd.restarts, ["fleet-agent.service"])

    def test_untouched_files_no_restart(self):
        self.first()
        self.hub.publish({**SONIC_FILES, "VERSION": "1.1"}, build=200)
        r = self.up().check()
        self.assertEqual(r["result"], "updated")
        self.assertEqual(self.sd.restarts, [])

    def test_idle_gate_defers_when_busy(self):
        self.first()
        self.hub.health["http://hub/health"] = (200, {"hosts": {"sonic": {"inflight": 1, "queued": 0}}})
        self.hub.publish({**SONIC_FILES, "fleet/ollama-proxy.py": "proxy v2"}, build=200)
        r = self.up().check()
        self.assertEqual(r["result"], "deferred")
        self.assertEqual(self.sd.restarts, [])
        self.assertEqual(open(os.path.join(self.tmp, "app", "current", "fleet", "ollama-proxy.py")).read(), "proxy v1")
        self.hub.health["http://hub/health"] = (200, {"hosts": {"sonic": {"inflight": 0, "queued": 0}}})
        self.assertEqual(self.up().check()["result"], "updated")
        self.assertEqual(self.sd.restarts, ["ollama-fleet-proxy.service"])

    def test_unreadable_remote_hub_counts_as_busy(self):
        self.first()
        self.hub.health["http://hub/health"] = OSError("down")
        self.hub.publish({**SONIC_FILES, "fleet/ollama-proxy.py": "proxy v2"}, build=200)
        self.assertEqual(self.up().check()["result"], "deferred")

    def test_rollback_on_health_failure(self):
        self.first()
        self.hub.publish({**SONIC_FILES, "fleet/ollama-proxy.py": "proxy broken"}, build=200)
        self.hub.health["http://127.0.0.1:11435"] = OSError("refused")
        r = self.up().check()
        self.assertEqual(r["result"], "rolled_back")
        self.assertEqual(open(os.path.join(self.tmp, "app", "current", "fleet", "ollama-proxy.py")).read(), "proxy v1")
        self.assertEqual(self.sd.restarts, ["ollama-fleet-proxy.service", "ollama-fleet-proxy.service"])
        # the bad version is remembered: no retry loop
        self.hub.health["http://127.0.0.1:11435"] = (200, {})
        self.assertEqual(self.up().check()["result"], "up-to-date")
        self.assertEqual(len(self.sd.restarts), 2)

    def test_rollback_when_unit_not_active(self):
        self.first()
        self.hub.publish({**SONIC_FILES, "fleet-agent.py": "agent crashes"}, build=200)
        self.sd.fail_active.add("fleet-agent.service")
        self.assertEqual(self.up().check()["result"], "rolled_back")

    def test_keeps_three_releases(self):
        self.first()
        for b in (200, 300, 400, 500):
            self.clock.t += 10
            self.hub.publish({**SONIC_FILES, "VERSION": str(b)}, build=b)
            self.assertEqual(self.up().check()["result"], "updated")
            os.utime(os.path.join(self.tmp, "app", "releases", self.hub.manifest["version"]), (self.clock.t, self.clock.t))
        self.assertEqual(len(os.listdir(os.path.join(self.tmp, "app", "releases"))), 3)

    def test_unit_matching(self):
        self.assertTrue(hu.match("ollama_front.py", "*.py"))
        self.assertFalse(hu.match("tests/test_x.py", "*.py"))
        self.assertTrue(hu.match("fleet/vulcan-split/hosts-g0.json", "fleet/vulcan-split/hosts-g0.json"))
        self.assertEqual(hu.units_for(["tests/a.py", "README.md"], {"u": ["*.py"]}), [])


class GitMode(unittest.TestCase):
    """vulcan: a checkout fast-forwarded to raider's signed main through a git bundle."""

    def git(self, cwd, *a):
        return subprocess.run(["git", *a], cwd=cwd, capture_output=True, text=True, check=True).stdout.strip()

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.raider, self.vulcan = os.path.join(self.tmp, "raider"), os.path.join(self.tmp, "vulcan")
        os.makedirs(self.raider)
        g = lambda *a: self.git(self.raider, *a)  # noqa: E731
        g("init", "-q", "-b", "main")
        g("config", "user.email", "t@t"); g("config", "user.name", "t")
        open(os.path.join(self.raider, "ollama_front.py"), "w").write("v1\n")
        open(os.path.join(self.raider, "notes.md"), "w").write("n\n")
        g("add", "."); g("commit", "-qm", "v1")
        subprocess.run(["git", "clone", "-q", self.raider, self.vulcan], check=True)
        self.git(self.vulcan, "config", "user.email", "t@t"); self.git(self.vulcan, "config", "user.name", "t")
        self.hub, self.sd, self.clock = Hub(self.tmp), Systemd(), Clock()
        self.hub.health = {"http://127.0.0.1:11444/health": (200, {"status": "ok", "hosts": {"vulcan-g0": {"inflight": 0, "queued": 0}}}),
                           "http://127.0.0.1:11445/health": (200, {"status": "ok", "hosts": {"vulcan-g1": {"inflight": 0, "queued": 0}}})}
        self.build = 100

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def commit(self, name, txt):
        open(os.path.join(self.raider, name), "w").write(txt)
        self.git(self.raider, "add", "."); self.git(self.raider, "commit", "-qm", name)
        c = self.git(self.raider, "rev-parse", "HEAD")
        b = os.path.join(self.tmp, f"repo{self.build}.bundle")
        self.git(self.raider, "bundle", "create", b, "refs/heads/main")
        self.build += 100
        self.hub.publish({"VERSION": "1"}, channel="home-vulcan", build=self.build, extra={"repo.bundle": b}, meta={"commit": c})
        return c

    def up(self):
        cfg = {"FLEET_ROOT_PUBKEY": PUB, "FLEET_CHANNEL": "home-vulcan", "FLEET_HOME_MODE": "git", "FLEET_HUB_URL": "http://hub",
               "FLEET_GIT_DIR": self.vulcan, "FLEET_DATA_DIR": os.path.join(self.tmp, "data"), "FLEET_HOME_SYSTEMCTL": "sudo -n /usr/bin/systemctl",
               "FLEET_HOME_UNITS": "ollama-front-g0.service=*.py;ollama-front-g1.service=*.py",
               "FLEET_HOME_IDLE": "ollama-front-g0.service=http://127.0.0.1:11444/health#vulcan-g0;ollama-front-g1.service=http://127.0.0.1:11445/health#vulcan-g1",
               "FLEET_HOME_HEALTH": "ollama-front-g0.service=http://127.0.0.1:11444/health;ollama-front-g1.service=http://127.0.0.1:11445/health",
               "FLEET_HOME_IDLE_WAIT_S": "60", "FLEET_HOME_HEALTH_WAIT_S": "20", "FLEET_HOME_SETTLE_S": "1"}
        return hu.Updater(cfg, http=self.hub.http, download=self.hub.download, runner=self.sd.run, sleep=self.clock.sleep, now=self.clock.now)

    def test_fast_forward_and_restart(self):
        c = self.commit("ollama_front.py", "v2\n")
        r = self.up().check()
        self.assertEqual(r["result"], "updated", r)
        self.assertEqual(self.git(self.vulcan, "rev-parse", "HEAD"), c)
        self.assertEqual(self.sd.restarts, ["ollama-front-g0.service", "ollama-front-g1.service"])
        self.assertEqual(self.up().check()["result"], "up-to-date")

    def test_docs_only_change_no_restart(self):
        self.commit("notes.md", "n2\n")
        self.assertEqual(self.up().check()["result"], "updated")
        self.assertEqual(self.sd.restarts, [])

    def test_busy_gpu_defers(self):
        self.hub.health["http://127.0.0.1:11445/health"] = (200, {"status": "ok", "hosts": {"vulcan-g1": {"inflight": 0, "queued": 2}}})
        old = self.git(self.vulcan, "rev-parse", "HEAD")
        self.commit("ollama_front.py", "v2\n")
        self.assertEqual(self.up().check()["result"], "deferred")
        self.assertEqual(self.git(self.vulcan, "rev-parse", "HEAD"), old)
        self.assertEqual(self.sd.restarts, [])

    def test_rollback_keeps_local_edits(self):
        open(os.path.join(self.vulcan, "notes.md"), "w").write("someone else's uncommitted edit\n")
        old = self.git(self.vulcan, "rev-parse", "HEAD")
        self.commit("ollama_front.py", "broken\n")
        self.hub.health["http://127.0.0.1:11444/health"] = OSError("refused")
        r = self.up().check()
        self.assertEqual(r["result"], "rolled_back", r)
        self.assertEqual(self.git(self.vulcan, "rev-parse", "HEAD"), old)
        self.assertEqual(open(os.path.join(self.vulcan, "ollama_front.py")).read(), "v1\n")
        self.assertEqual(open(os.path.join(self.vulcan, "notes.md")).read(), "someone else's uncommitted edit\n")

    def test_local_edit_in_the_way_refuses(self):
        open(os.path.join(self.vulcan, "ollama_front.py"), "w").write("local hack\n")
        self.commit("ollama_front.py", "v2\n")
        r = self.up().check()
        self.assertEqual(r["result"], "error")
        self.assertEqual(open(os.path.join(self.vulcan, "ollama_front.py")).read(), "local hack\n")

    def test_diverged_checkout_untouched(self):
        open(os.path.join(self.vulcan, "x.txt"), "w").write("x")
        self.git(self.vulcan, "add", "."); self.git(self.vulcan, "commit", "-qm", "local")
        self.commit("ollama_front.py", "v2\n")
        self.assertIn("diverged", self.up().check()["error"])

    def test_bad_signature_no_fetch(self):
        old = self.git(self.vulcan, "rev-parse", "HEAD")
        self.commit("ollama_front.py", "v2\n")
        self.hub.manifest = fu.sign_manifest({k: self.hub.manifest[k] for k in ("channel", "version", "build", "sha256", "size")}, OTHER_SEED)
        self.assertIn("signature", self.up().check()["error"])
        self.assertEqual(self.git(self.vulcan, "rev-parse", "HEAD"), old)

    def test_sudo_only_for_restart(self):
        u = self.up()
        self.assertEqual(u.systemctl[:2], ["sudo", "-n"])
        self.assertEqual(u.systemctl_query, ["/usr/bin/systemctl"])


class AutoPublish(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.repo = os.path.join(self.tmp, "repo")
        os.makedirs(self.repo)
        here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        g = lambda *a: subprocess.run(["git", *a], cwd=self.repo, capture_output=True, text=True, check=True).stdout.strip()  # noqa: E731
        self.g = g
        g("init", "-q", "-b", "main"); g("config", "user.email", "t@t"); g("config", "user.name", "t")
        for f in set(sum((fu.CHANNELS[c] for c in ap.DEFAULT_CHANNELS), [])) | {"fleet_node.py", "fleet_remote.py"}:
            os.makedirs(os.path.dirname(os.path.join(self.repo, f)) or self.repo, exist_ok=True)
            src = os.path.join(here, f)
            shutil.copy(src, os.path.join(self.repo, f)) if os.path.exists(src) else open(os.path.join(self.repo, f), "w").write("x")
        g("add", "."); g("commit", "-qm", "init")
        self.tested = []

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def pub(self, test_rc=0):
        def runner(cmd, cwd=None, timeout=600, env=None):
            if "pytest" in cmd:
                self.tested.append(cwd)
                self.assertFalse(os.path.exists(os.path.join(cwd, "dirty.txt")), "export must not carry the working tree")
                return test_rc, "1 passed" if test_rc == 0 else "1 failed"
            return ap.sh(cmd, cwd=cwd, timeout=timeout, env=env)
        return ap.AutoPublisher(self.repo, os.path.join(self.tmp, "st"), os.path.join(self.tmp, "fs"), sys.executable, runner=runner)

    def test_publish_once_then_unchanged(self):
        open(os.path.join(self.repo, "dirty.txt"), "w").write("uncommitted, someone else's")
        r = self.pub().once()
        self.assertEqual(r["result"], "published", r)
        rd = os.path.join(self.tmp, "fs", "releases")
        self.assertEqual(sorted(os.listdir(rd)), sorted(ap.DEFAULT_CHANNELS))
        m = json.load(open(os.path.join(rd, "home-vulcan", "latest.json")))
        self.assertTrue(fu.verify_manifest(m, open(os.path.join(self.tmp, "fs", "root.pub")).read().strip(), "home-vulcan"))
        self.assertEqual(m["commit"], self.g("rev-parse", "HEAD"))
        import zipfile
        names = zipfile.ZipFile(os.path.join(rd, "home-vulcan", m["version"] + ".zip")).namelist()
        self.assertIn("repo.bundle", names)
        self.assertEqual(self.pub().once()["result"], "unchanged")
        self.assertEqual(len(self.tested), 1)

    def test_failed_tests_publish_nothing(self):
        r = self.pub(test_rc=1).once()
        self.assertEqual(r["result"], "tests-failed")
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "fs", "releases")))
        self.assertEqual(self.pub(test_rc=1).once()["result"], "skipped-failed")
        self.assertEqual(len(self.tested), 1)


if __name__ == "__main__":
    unittest.main()
