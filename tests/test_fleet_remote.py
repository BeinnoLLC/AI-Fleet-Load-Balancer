"""Hub -> site signed remote commands: signing, allowlist, replay, set_env edit, end to end through FleetState."""
import json
import os
import shutil
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import fleet_client as fc  # noqa: E402
import fleet_node as fn  # noqa: E402
import fleet_platform as fp  # noqa: E402
import fleet_remote as fr  # noqa: E402
import fleet_sign as fs  # noqa: E402


class RemoteTests(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="remote-")
        self.old = (fp.DATA_DIR, fp.CONF_FILE, fp.APP_ROOT)
        fp.DATA_DIR, fp.CONF_FILE, fp.APP_ROOT = self.d + "/data", self.d + "/etc/site.env", self.d + "/app"
        os.makedirs(fp.DATA_DIR); os.makedirs(self.d + "/etc"); os.makedirs(fp.APP_ROOT)
        self.st = fn.FleetState(self.d + "/hub"); self.pub = self.st.init_keys()
        jt = self.st.create_join_token("t", auto_approve=True)
        self.tok = self.st.join(jt, "medianet-vm", "id1", role="site-controller")["node_token"]
        self.node = {"name": "medianet-vm", "root_pubkey": self.pub, "token": self.tok}
        self.cfg = {}
        fp.write_private(fc.node_file(), json.dumps(self.node))

    def tearDown(self):
        fp.DATA_DIR, fp.CONF_FILE, fp.APP_ROOT = self.old
        shutil.rmtree(self.d, ignore_errors=True)

    def test_signature_expiry_node_and_tamper(self):
        c = fr.make_command(self.st._seed(), "medianet-vm", "diagnostics", {})
        self.assertEqual(fr.verify_command(c, self.pub, "medianet-vm"), (True, ""))
        self.assertFalse(fr.verify_command(c, self.pub, "other-node")[0])
        self.assertFalse(fr.verify_command({**c, "op": "postinstall"}, self.pub, "medianet-vm")[0])         # tampered op
        self.assertFalse(fr.verify_command({**c, "args": {"x": 1}}, self.pub, "medianet-vm")[0])
        self.assertFalse(fr.verify_command(c, fs.generate_keypair()[1], "medianet-vm")[0])                 # other root key
        self.assertIn("expired", fr.verify_command(c, self.pub, "medianet-vm", now=time.time() + 4000)[1])
        self.assertFalse(fr.verify_command(c, "", "medianet-vm")[0])

    def test_allowlist(self):
        seed = self.st._seed()
        bad = [("shell", {"cmd": "id"}), ("set_env", {"set": {"PATH": "/x"}}), ("set_env", {"set": {"FLEET_CACHE_DIR": "/mnt/x; rm -rf /"}}),
               ("set_env", {"set": {"FLEET_CACHE_DIR": "a\nb"}}), ("restart", {"service": "ssh"}), ("site_settings", {"values": {"evil": 1}}),
               ("nfs_mount", {"server": "10.0.0.5", "export": "/mnt/user/ai"}), ("nfs_mount", {"server": "192.168.1.100", "export": "/etc"}),
               ("nfs_mount", {"server": "192.168.1.100", "export": "/mnt/user/../etc"}), ("nfs_mount", {"server": "192.168.1.100", "export": "/mnt/user/ai", "mountpoint": "/etc/x"}),
               ("update_now", None), ]
        for op, a in bad[:-1]:
            with self.assertRaises(ValueError, msg=op + str(a)):
                fr.make_command(seed, "medianet-vm", op, a)
        fr.make_command(seed, "medianet-vm", "nfs_mount", {"server": "192.168.1.100", "export": "/mnt/user/ai-models", "mountpoint": "/mnt/ai-models"})
        fr.make_command(seed, "medianet-vm", "set_env", {"set": {"FLEET_API_TOKEN_READERS": "hazem.hagrass"}, "unset": ["FLEET_API_BIND"]})
        self.assertEqual(fr.unit_name_for_path("/mnt/ai-models"), "mnt-ai\\x2dmodels.mount")

    def test_hub_queue_delivery_result_audit_and_dispatch_replay(self):
        q = self.st.queue_command("medianet-vm", "diagnostics")
        with self.assertRaises(fn.FleetError):
            self.st.queue_command("medianet-vm", "bash", {})
        with self.assertRaises(fn.FleetError):
            self.st.queue_command("ghost", "diagnostics")
        cmds = self.st.pending_commands("medianet-vm")
        self.assertEqual([c["id"] for c in cmds], [q["id"]])
        self.assertEqual(len(self.st.pending_commands("medianet-vm")), 1)                     # redelivered until a result arrives
        spawned = []
        orig = fr._spawn_unsandboxed
        fr._spawn_unsandboxed = lambda args, unit: spawned.append((args, unit)) or 0
        try:
            self.assertEqual(fr.dispatch(self.cfg, self.node, cmds), 1)
            self.assertEqual(fr.dispatch(self.cfg, self.node, cmds), 0)                       # replay / redelivery is ignored
            self.assertEqual(len(spawned), 1); self.assertIn("remote-exec", spawned[0][0])
            forged = dict(cmds[0], id="a" * 24)                                               # right shape, wrong signature
            self.assertEqual(fr.dispatch(self.cfg, self.node, [forged]), 0)
            self.assertIn("rejected", json.load(open(fr.cmd_dir() + "/" + "a" * 24 + ".result.json"))["error"])
        finally:
            fr._spawn_unsandboxed = orig
        # executor (runs as root in production; here: patched op, euid check bypassed by being root-equivalent is not possible -> patch)
        fr.EXEC["diagnostics"] = lambda a, ctx: {"hello": "world"}
        import fleet_remote
        real_geteuid = os.geteuid
        os.geteuid = lambda: 0
        try:
            self.assertEqual(fleet_remote.execute(q["id"], self.cfg), 0)
            self.assertEqual(fleet_remote.execute(q["id"], self.cfg), 0)                      # idempotent: not run twice
        finally:
            os.geteuid = real_geteuid
        res = json.load(open(fr.cmd_dir() + "/" + q["id"] + ".result.json"))
        self.assertTrue(res["ok"]); self.assertEqual(res["result"], {"hello": "world"})
        posted = []
        left = fr.report_results(self.cfg, self.node, lambda p, b: posted.append((p, b["id"])) or (200 if self.st.command_result("medianet-vm", b) else 404))
        self.assertEqual(posted[0][0], "/fleet/command_result")
        self.assertEqual(self.st.commands(cid=q["id"])[0]["status"], "done")
        self.assertEqual(self.st.pending_commands("medianet-vm"), [])
        n_before = len(posted)
        fr.report_results(self.cfg, self.node, lambda p, b: posted.append(1) or 200)                 # reported results are never sent twice
        self.assertEqual(len(posted), n_before)
        events = [e["event"] for e in self.st.audit_tail(100)]
        for ev in ("site_cmd_queued", "site_cmd_delivered", "site_cmd_result"):
            self.assertIn(ev, events)
        site_events = [json.loads(x)["event"] for x in open(fp.DATA_DIR + "/audit.log")]
        for ev in ("site_cmd_received", "site_cmd_rejected", "site_cmd_start", "site_cmd_done", "site_cmd_reported"):
            self.assertIn(ev, site_events)

    def test_set_env_edits_atomically_and_runs_follow_ups(self):
        open(fp.CONF_FILE, "w").write("# site\nFLEET_ROLE=site-controller\nFLEET_CACHE_DIR=/old\nexport FLEET_API_BIND=1.2.3.4\nOTHER=keep\n")
        os.chmod(fp.CONF_FILE, 0o640)
        calls = []
        orig_run, orig_pi = fr._run, fr.op_postinstall
        fr._run = lambda args, timeout=60, env=None: calls.append(args) or {"rc": 0, "out": "", "err": ""}
        fr.op_postinstall = lambda a, ctx: {"rc": 0}
        try:
            r = fr.op_set_env({"set": {"FLEET_CACHE_DIR": "/mnt/ai-models", "FLEET_API_TOKEN_READERS": "hazem.hagrass"}, "unset": ["FLEET_API_BIND"]}, {})
            txt = open(fp.CONF_FILE).read()
            self.assertIn("FLEET_CACHE_DIR=/mnt/ai-models\n", txt); self.assertIn("FLEET_API_TOKEN_READERS=hazem.hagrass\n", txt)
            self.assertNotIn("FLEET_API_BIND", txt); self.assertIn("OTHER=keep", txt); self.assertIn("# site", txt)
            self.assertEqual(oct(os.stat(fp.CONF_FILE).st_mode & 0o777), "0o640"); self.assertTrue(os.path.exists(fp.CONF_FILE + ".bak"))
            self.assertEqual(r["changed"]["FLEET_CACHE_DIR"], {"from": "/old", "to": "/mnt/ai-models"})
            self.assertIn(["systemctl", "restart", "openjev-fleet-site.service"], calls)
            calls.clear()
            r2 = fr.op_set_env({"set": {"FLEET_CACHE_DIR": "/mnt/ai-models"}, "unset": []}, {})     # idempotent: no change, no restart
            self.assertEqual(r2["changed"], {}); self.assertEqual(calls, [])
        finally:
            fr._run, fr.op_postinstall = orig_run, orig_pi

    def test_rotate_api_token(self):
        import pwd
        tf = self.d + "/etc/api.token"
        os.environ["FLEET_API_TOKEN_FILE"] = tf
        fp.write_private(tf, "old-token"); os.chmod(tf, 0o640)
        me = pwd.getpwuid(os.getuid()).pw_name
        open(fp.CONF_FILE, "w").write(f"FLEET_API_TOKEN_READERS={me}\n")
        fp.sync_token_copies()
        calls = []
        orig = fr._run
        fr._run = lambda args, timeout=60, env=None: calls.append(args) or {"rc": 0, "out": "", "err": ""}
        try:
            r = fr.op_rotate_api_token({}, {})
        finally:
            fr._run = orig
            del os.environ["FLEET_API_TOKEN_FILE"]
        new = open(tf).read().strip()
        self.assertNotEqual(new, "old-token"); self.assertGreaterEqual(len(new), 43)                  # 32 random bytes, urlsafe
        self.assertNotIn(new, json.dumps(r)); self.assertEqual(open(self.d + "/etc/api.token.swarm").read().strip(), new)
        self.assertEqual(oct(os.stat(tf).st_mode & 0o777), "0o640"); self.assertIn(["systemctl", "restart", "openjev-fleet-site.service"], calls)
        fr.make_command(self.st._seed(), "medianet-vm", "rotate_api_token", {})
        fr.make_command(self.st._seed(), "medianet-vm", "gizmo_probe", {})


if __name__ == "__main__":
    unittest.main()
