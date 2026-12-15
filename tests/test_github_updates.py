"""Site controller updates from GitHub releases: the VM finds the newest signed release of its channel on the
public repo, verifies it against the pinned root key exactly like a hub release, and applies it; the hub-side
publisher copies signed hub releases to GitHub. GitHub is played by a local HTTP server; `gh` by a fake runner."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import fleet_autopublish as ap  # noqa: E402
import fleet_client as fc  # noqa: E402
import fleet_github_release as fgr  # noqa: E402
import fleet_node as fn  # noqa: E402
import fleet_platform as fp  # noqa: E402
import fleet_remote as fr  # noqa: E402
import fleet_sign as fs  # noqa: E402
import fleet_update as fu  # noqa: E402

CH = "site-controller"


class FakeGithub:
    """GET /repos/<repo>/releases and GET /dl/<name>; records every request's headers."""

    def __init__(self):
        self.releases, self.files, self.seen = [], {}, []
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                outer.seen.append((self.path, dict(self.headers)))
                if self.path.startswith("/repos/o/r/releases"):
                    body, ctype = json.dumps(outer.releases).encode(), "application/json"
                elif self.path.startswith("/dl/") and self.path[4:] in outer.files:
                    body, ctype = outer.files[self.path[4:]], "application/octet-stream"
                else:
                    self.send_response(404); self.end_headers(); return
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def add(self, channel, manifest, zip_bytes, tag_version=None, prerelease=False, draft=False, assets=True):
        v = tag_version or manifest["version"]
        zname, mname = fu.github_asset_names(channel, v)
        rel = {"tag_name": fu.github_tag(channel, v), "draft": draft, "prerelease": prerelease, "assets": []}
        if assets:
            self.files[zname], self.files[mname] = zip_bytes, json.dumps(manifest).encode()
            rel["assets"] = [{"name": n, "browser_download_url": f"{self.url}/dl/{n}"} for n in (zname, mname)]
        self.releases.append(rel)

    def close(self):
        self.srv.shutdown()


class Base(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="fleet-gh-")
        self.st = fn.FleetState(os.path.join(self.d, "hub"))
        self.st.init_keys()
        self.pub = self.st.root_pubkey()
        self.src = os.path.join(self.d, "src")
        for f in fu.CHANNELS[CH]:
            os.makedirs(os.path.dirname(os.path.join(self.src, f)) or self.src, exist_ok=True)
            shutil.copy(os.path.join(ROOT, f), os.path.join(self.src, f))
        self.gh = FakeGithub()
        self.old = (fp.APP_ROOT, fp.DATA_DIR)
        fp.APP_ROOT, fp.DATA_DIR = os.path.join(self.d, "app"), os.path.join(self.d, "data")
        os.makedirs(fp.DATA_DIR)
        os.environ["FLEET_NO_POSTINSTALL"] = "1"

    def tearDown(self):
        os.environ.pop("FLEET_NO_POSTINSTALL", None)
        fp.APP_ROOT, fp.DATA_DIR = self.old
        self.gh.close()
        shutil.rmtree(self.d, ignore_errors=True)

    def publish(self, build, **kw):
        m = self.st.publish(CH, self.src, build=build)
        z = open(os.path.join(self.st.rel_dir(CH), m["version"] + ".zip"), "rb").read()
        self.gh.add(CH, m, z, **kw)
        return m

    def cfg(self, **kw):
        return {"FLEET_UPDATE_SOURCE": "github", "FLEET_GITHUB_REPO": "o/r", "FLEET_GITHUB_API": self.gh.url,
                "FLEET_ROOT_PUBKEY": self.pub, "CF_ACCESS_CLIENT_ID": "cf-id", "CF_ACCESS_CLIENT_SECRET": "cf-secret", **kw}

    def update(self, cfg=None, **kw):
        return fu.update(cfg or self.cfg(), restart=lambda: None, health=lambda t: True, **kw)


class Sources(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(fu.update_sources({}), ["hub"])
        self.assertEqual(fu.update_sources({"FLEET_UPDATE_SOURCE": "github"}), ["github"])
        self.assertEqual(fu.update_sources({"FLEET_UPDATE_SOURCE": " GitHub , hub,github"}), ["github", "hub"])
        self.assertEqual(fu.update_sources({"FLEET_UPDATE_SOURCE": "ftp"}), ["hub"])

    def test_names(self):
        self.assertEqual(fu.github_tag(CH, "1.0.0-20261215120000"), "fleet-site-controller-1.0.0-20261215120000")
        self.assertEqual(fu.github_asset_names(CH, "1.0.0-1"), ("site-controller-1.0.0-1.zip", "site-controller-1.0.0-1.manifest.json"))

    def test_bad_repo(self):
        with self.assertRaises(ValueError):
            fu.GithubReleases("no-slash")

    def test_remote_set_env_can_switch_source(self):
        a = fr.validate("set_env", {"set": {"FLEET_UPDATE_SOURCE": "github,hub", "FLEET_GITHUB_REPO": "BeinnoLLC/AI-Fleet-Load-Balancer"}})
        self.assertEqual(a["set"]["FLEET_UPDATE_SOURCE"], "github,hub")
        with self.assertRaises(ValueError):
            fr.validate("set_env", {"set": {"FLEET_GITHUB_API": "http://evil"}})

    def test_timer_every_6h(self):
        t = open(os.path.join(ROOT, "fleet-pkg", "phase1", "openjev-fleet-update.timer")).read()
        self.assertIn("OnUnitActiveSec=6h", t)
        self.assertNotIn("15min", t)


class FromGithub(Base):
    def test_update_applies_newest_signed_release(self):
        m1 = self.publish(1000)
        m2 = self.publish(2000)
        self.publish(3000, prerelease=True)          # withdrawn
        self.publish(4000, draft=True)
        res = self.update()
        self.assertEqual((res["result"], res["to"], res["source"]), ("updated", m2["version"], "github"), res)
        self.assertEqual(fu.link_target(os.path.join(fp.APP_ROOT, "current")), m2["version"])
        self.assertEqual(fc.load_state()["last_update"]["source"], "github")
        self.assertEqual(self.update()["result"], "up-to-date")
        # pinned older version on request
        self.assertEqual(self.update(version=m1["version"])["to"], m1["version"])

    def test_no_token_or_cf_headers_sent_to_github(self):
        self.publish(1000)
        fc.save_node({"token": "fnt-secret-node-token", "root_pubkey": self.pub})
        self.assertEqual(self.update()["result"], "updated")
        self.assertTrue(self.gh.seen)
        for path, h in self.gh.seen:
            low = {k.lower(): v for k, v in h.items()}
            self.assertNotIn("authorization", low, path)
            self.assertNotIn("cf-access-client-id", low, path)
            self.assertNotIn("cf-access-client-secret", low, path)

    def test_forged_newest_release_is_refused_and_older_valid_used(self):
        m1 = self.publish(1000)
        other_seed, _ = fs.generate_keypair()
        forged = fu.build_bundle(self.src, CH, os.path.join(self.d, "forged.zip"), build=9000)
        forged = fu.sign_manifest(forged, other_seed)
        self.gh.add(CH, forged, open(os.path.join(self.d, "forged.zip"), "rb").read())
        res = self.update()
        self.assertEqual((res["result"], res["to"]), ("updated", m1["version"]), res)

    def test_only_forged_release_is_an_error(self):
        other_seed, _ = fs.generate_keypair()
        forged = fu.sign_manifest(fu.build_bundle(self.src, CH, os.path.join(self.d, "f.zip"), build=9000), other_seed)
        self.gh.add(CH, forged, open(os.path.join(self.d, "f.zip"), "rb").read())
        res = self.update()
        self.assertEqual(res["result"], "error")
        self.assertIn("INVALID", res["error"])
        self.assertFalse(os.path.exists(os.path.join(fp.APP_ROOT, "current")))

    def test_tag_must_match_signed_version(self):
        m = self.st.publish(CH, self.src, build=1000)
        z = open(os.path.join(self.st.rel_dir(CH), m["version"] + ".zip"), "rb").read()
        self.gh.add(CH, m, z, tag_version="1.0.0-29991231235959")   # a valid manifest re-tagged as newer
        res = self.update()
        self.assertEqual(res["result"], "error")
        self.assertIn("mismatch", res["error"])

    def test_tampered_bundle_rejected(self):
        m = self.publish(1000)
        zname, _ = fu.github_asset_names(CH, m["version"])
        self.gh.files[zname] = self.gh.files[zname][:-10] + b"0123456789"
        res = self.update()
        self.assertEqual(res["result"], "error")
        self.assertIn("checksum", res["error"])
        self.assertFalse(os.path.exists(os.path.join(fp.APP_ROOT, "current")))

    def test_other_channels_and_missing_assets_ignored(self):
        self.gh.releases.append({"tag_name": "fleet-home-sonic-1.0.0-29990101000000", "draft": False, "prerelease": False, "assets": []})
        m1 = self.publish(1000)
        self.publish(2000, assets=False)
        res = self.update()
        self.assertEqual((res["result"], res["to"]), ("updated", m1["version"]), res)

    def test_failed_health_rolls_back_and_blacklists(self):
        m1 = self.publish(1000)
        self.assertEqual(self.update()["to"], m1["version"])
        m2 = self.publish(2000)
        res = fu.update(self.cfg(), restart=lambda: None, health=lambda t: False)
        self.assertEqual(res["result"], "rolled_back")
        self.assertEqual(fu.link_target(os.path.join(fp.APP_ROOT, "current")), m1["version"])
        self.assertIn(m2["version"], fc.load_state()["bad_versions"])
        self.assertEqual(self.update()["result"], "up-to-date")

    def test_github_down_falls_back_to_next_source(self):
        cfg = self.cfg(FLEET_GITHUB_API="http://127.0.0.1:9", FLEET_UPDATE_SOURCE="github,hub")
        res = self.update(cfg)
        self.assertEqual(res["result"], "error")
        self.assertIn("github:", res["error"])
        self.assertIn("hub:", res["error"])     # tried next; not joined here

    def test_dry_run_reports_source(self):
        m = self.publish(1000)
        res = self.update(dry_run=True)
        self.assertEqual((res["result"], res["version"], res["source"]), ("available", m["version"], "github"))


class Publisher(Base):
    def runner(self, view_rc=1, create_rc=0):
        calls = []

        def run(cmd, cwd=None, timeout=600, env=None):
            calls.append(cmd)
            if cmd[:3] == ["gh", "release", "view"]:
                return view_rc, ""
            if cmd[:3] == ["gh", "release", "create"]:
                # assets exist at call time and carry the exact signed bytes
                za, ma = cmd[4], cmd[5]
                m = json.load(open(ma))
                self.assertTrue(fu.verify_manifest(m, self.pub, CH))
                import hashlib
                self.assertEqual(hashlib.sha256(open(za, "rb").read()).hexdigest(), m["sha256"])
                return create_rc, "" if create_rc == 0 else "HTTP 422: target commit not found"
            return ap.sh(cmd, cwd=cwd, timeout=timeout, env=env)
        return run, calls

    def test_upload_creates_tagged_release(self):
        m = self.st.publish(CH, self.src, build=1000, meta={"commit": "abc123"})
        run, calls = self.runner()
        r = fgr.upload(os.path.join(self.d, "hub"), CH, None, "o/r", runner=run)
        self.assertEqual(r["result"], "uploaded", r)
        create = [c for c in calls if c[:3] == ["gh", "release", "create"]][0]
        self.assertEqual(create[3], fu.github_tag(CH, m["version"]))
        self.assertEqual([os.path.basename(p) for p in create[4:6]], list(fu.github_asset_names(CH, m["version"])))
        self.assertIn("--latest=false", create)
        self.assertEqual(create[create.index("--target") + 1], "abc123")
        self.assertEqual(create[create.index("--repo") + 1], "o/r")
        # never uploads the private key
        self.assertFalse(any("root.key" in x or "root.seed" in x for x in create))

    def test_existing_tag_left_alone(self):
        self.st.publish(CH, self.src, build=1000)
        run, calls = self.runner(view_rc=0)
        self.assertEqual(fgr.upload(os.path.join(self.d, "hub"), CH, None, "o/r", runner=run)["result"], "exists")
        self.assertFalse(any(c[:3] == ["gh", "release", "create"] for c in calls))

    def test_refuses_unsigned_or_tampered(self):
        m = self.st.publish(CH, self.src, build=1000)
        zp = os.path.join(self.st.rel_dir(CH), m["version"] + ".zip")
        with open(zp, "ab") as fh:
            fh.write(b"x")
        run, calls = self.runner()
        with self.assertRaises(RuntimeError):
            fgr.upload(os.path.join(self.d, "hub"), CH, None, "o/r", runner=run)
        self.assertEqual(calls, [])

    def test_roundtrip_publisher_to_updater(self):
        """What the publisher uploads is exactly what the updater accepts."""
        m = self.st.publish(CH, self.src, build=1000)
        uploaded = {}

        def run(cmd, cwd=None, timeout=600, env=None):
            if cmd[:3] == ["gh", "release", "view"]:
                return 1, ""
            if cmd[:3] == ["gh", "release", "create"]:
                uploaded["zip"], uploaded["manifest"] = open(cmd[4], "rb").read(), json.load(open(cmd[5]))
                uploaded["tag"] = cmd[3]
                return 0, ""
            raise AssertionError(cmd)
        self.assertEqual(fgr.upload(os.path.join(self.d, "hub"), CH, None, "o/r", runner=run)["result"], "uploaded")
        self.gh.add(CH, uploaded["manifest"], uploaded["zip"])
        self.assertEqual(self.gh.releases[-1]["tag_name"], uploaded["tag"])
        self.assertEqual(self.update()["to"], m["version"])


class AutoPublishGithub(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.repo = os.path.join(self.tmp, "repo")
        os.makedirs(self.repo)
        g = lambda *a: subprocess.run(["git", *a], cwd=self.repo, capture_output=True, text=True, check=True).stdout.strip()  # noqa: E731
        g("init", "-q", "-b", "main"); g("config", "user.email", "t@t"); g("config", "user.name", "t")
        for f in set(sum((fu.CHANNELS[c] for c in ap.DEFAULT_CHANNELS), [])) | {"fleet_node.py", "fleet_remote.py"}:
            os.makedirs(os.path.dirname(os.path.join(self.repo, f)) or self.repo, exist_ok=True)
            src = os.path.join(ROOT, f)
            shutil.copy(src, os.path.join(self.repo, f)) if os.path.exists(src) else open(os.path.join(self.repo, f), "w").write("x")
        g("add", "."); g("commit", "-qm", "init")
        self.calls = []

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def pub(self, channels, gh_channels, create_rc=0):
        def runner(cmd, cwd=None, timeout=600, env=None):
            if "pytest" in cmd:
                return 0, "1 passed"
            if cmd[0] == "gh":
                self.calls.append(cmd)
                if cmd[2] == "view":
                    return 1, ""
                return create_rc, "" if create_rc == 0 else "gh: HTTP 403"
            return ap.sh(cmd, cwd=cwd, timeout=timeout, env=env)
        return ap.AutoPublisher(self.repo, os.path.join(self.tmp, "st"), os.path.join(self.tmp, "fs"), sys.executable, runner=runner,
                                channels=channels, github_repo="o/r", github_channels=gh_channels)

    def test_off_by_default(self):
        r = ap.AutoPublisher(self.repo, os.path.join(self.tmp, "st"), os.path.join(self.tmp, "fs"), sys.executable,
                             runner=lambda cmd, **k: (0, "1 passed") if "pytest" in cmd else ap.sh(cmd, **k))
        self.assertEqual(r.github_channels, ())

    def test_uploads_only_published_github_channels(self):
        r = self.pub(["site-controller", "home-sonic"], ["site-controller"]).once()
        self.assertEqual(r["result"], "published", r)
        self.assertEqual(r["github"]["site-controller"]["result"], "uploaded")
        creates = [c for c in self.calls if c[2] == "create"]
        self.assertEqual(len(creates), 1)
        self.assertTrue(creates[0][3].startswith("fleet-site-controller-"))

    def test_held_channel_never_uploaded(self):
        # the site channel is held (not in --channels): even if listed for GitHub it is not uploaded
        r = self.pub(["home-sonic", "home-vulcan"], ["site-controller"]).once()
        self.assertEqual(r["result"], "published")
        self.assertNotIn("github", r)
        self.assertEqual(self.calls, [])

    def test_github_failure_keeps_hub_publish(self):
        r = self.pub(["site-controller"], ["site-controller"], create_rc=1).once()
        self.assertEqual(r["result"], "published")
        self.assertEqual(r["github"]["site-controller"]["result"], "error")
        self.assertTrue(os.path.exists(os.path.join(self.tmp, "fs", "releases", "site-controller", "latest.json")))


if __name__ == "__main__":
    unittest.main()
