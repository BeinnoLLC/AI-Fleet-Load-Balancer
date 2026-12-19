"""Home-machine model policy from the dashboard: host-models.json writes (remove disables, install re-enables, globs
refused), vulcan g0/g1 as one machine, matrix policy / sync / version state, pins honoured by model_hub and
fleet-sync, policy / pin / update / check-updates routes, audit rows, and the Settings routes. No network."""
import hashlib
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
sys.path.insert(0, os.path.join(ROOT, "fleet"))

import fleet_modelctl as mc  # noqa: E402
import fleet_settings as fset  # noqa: E402
import host_models as hm  # noqa: E402
import model_hub as mh  # noqa: E402

GB = 1_000_000_000
UPSTREAM = "http://127.0.0.1:11435"
D1 = "sha256:" + "a" * 64
D2 = "sha256:" + "b" * 64


def write_hm(path, machines=None):
    data = {"_doc": ["keep me"], "machines": machines or {"raider": {"enable": ["*"], "disable": []},
                                                          "vulcan": {"enable": ["*"], "disable": []},
                                                          "sonic": {"enable": ["*"], "disable": []}},
            "hosts": {"vulcan-g0": "vulcan", "vulcan-g1": "vulcan"}, "extra": 1}
    open(path, "w").write(hm.dumps(data))


class _Tmp(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.path = os.path.join(self.d, "host-models.json")
        write_hm(self.path)
        self.env = mock.patch.dict(os.environ, {"FLEET_HOST_MODELS": self.path, "FLEET_HERMES_HOME": self.d,
                                                "FLEET_MODEL_LATEST_FILE": os.path.join(self.d, "latest.json"),
                                                "FLEET_MODELS_TXT": os.path.join(self.d, "models.txt"),
                                                "FLEET_HOSTS": "192.168.1.11 192.168.1.12",
                                                "FLEET_HOST_MACHINES": "192.168.1.11=raider 192.168.1.12=vulcan 192.168.1.68=sonic"})
        self.env.start()
        open(os.environ["FLEET_MODELS_TXT"], "w").write("# canonical\nqwen3:4b\ngemma3:1b  # small\nqwen3:8b\n")
        hm._default._sig = None

    def tearDown(self):
        self.env.stop()
        hm._default._sig = None
        shutil.rmtree(self.d, ignore_errors=True)

    def raw(self):
        return json.load(open(self.path))


class PolicyWrites(_Tmp):
    def test_disable_adds_exact_entry_and_keeps_other_keys(self):
        changed, det = hm.set_enabled("raider", "qwen3:4b", False)
        self.assertTrue(changed)
        d = self.raw()
        self.assertEqual(d["machines"]["raider"]["disable"], ["qwen3:4b"])
        self.assertEqual(d["_doc"], ["keep me"])
        self.assertEqual(d["extra"], 1)
        self.assertFalse(hm.HostModels(self.path).machine_enabled("raider", "qwen3:4b"))
        self.assertEqual(hm.HostModels(self.path).policy("raider", "qwen3:4b")["state"], "disabled-exact")
        self.assertFalse(hm.set_enabled("raider", "qwen3:4b", False)[0])        # idempotent
        self.assertEqual([f for f in os.listdir(self.d) if f.startswith(".tmp-")], [])

    def test_enable_removes_exact_entry_only(self):
        write_hm(self.path, {"sonic": {"enable": ["*"], "disable": ["qwen3:4b", "*-70b*"]}})
        hm.set_enabled("sonic", "qwen3:4b", True)
        self.assertEqual(self.raw()["machines"]["sonic"]["disable"], ["*-70b*"])

    def test_enable_refused_when_a_glob_disables(self):
        write_hm(self.path, {"sonic": {"enable": ["*"], "disable": ["llama*"]}})
        before = open(self.path).read()
        with self.assertRaises(hm.PolicyConflict) as cm:
            hm.set_enabled("sonic", "llama3.2:3b", True)
        self.assertEqual(cm.exception.rule, "llama*:latest" if ":" not in "llama*" and False else "llama*")
        self.assertEqual(open(self.path).read(), before)
        self.assertEqual(hm.HostModels(self.path).policy("sonic", "llama3.2:3b")["state"], "disabled-rule")

    def test_enable_adds_exact_enable_when_no_glob_matches(self):
        write_hm(self.path, {"sonic": {"enable": ["qwen3:*"], "disable": []}})
        hm.set_enabled("sonic", "gemma3:1b", True)
        self.assertEqual(self.raw()["machines"]["sonic"]["enable"], ["qwen3:*", "gemma3:1b"])

    def test_unlisted_machine_is_created(self):
        hm.set_enabled("newbox", "qwen3:4b", False)
        self.assertEqual(self.raw()["machines"]["newbox"], {"enable": ["*"], "disable": ["qwen3:4b"]})

    def test_pin_and_unpin(self):
        hm.set_pin("vulcan", "glm-4.7-flash", D1)
        self.assertEqual(self.raw()["machines"]["vulcan"]["pin"], {"glm-4.7-flash:latest": D1})
        self.assertEqual(hm.HostModels(self.path).pins("vulcan-g1"), {"glm-4.7-flash:latest": D1})
        hm.set_pin("vulcan", "glm-4.7-flash:latest", None)
        self.assertNotIn("pin", self.raw()["machines"]["vulcan"])
        with self.assertRaises(ValueError):
            hm.set_pin("vulcan", "x:1", "sha256:short")

    def test_bad_names_refused(self):
        for bad in ("*", "qwen*"):
            with self.assertRaises(ValueError):
                hm.set_enabled("raider", bad, False)
        with self.assertRaises(ValueError):
            hm.set_enabled("../etc", "qwen3:4b", False)

    def test_pinned_cli(self):
        hm.set_pin("vulcan", "qwen3:8b", D1)
        out = subprocess.run([sys.executable, os.path.join(ROOT, "host_models.py"), "pinned", "192.168.1.12"],
                             capture_output=True, text=True, env=dict(os.environ)).stdout
        self.assertEqual(out.strip(), f"qwen3:8b\t{D1}")


class HubPins(_Tmp):
    def test_apply_pins(self):
        text = '{"layers":[]}'
        dig = "sha256:" + hashlib.sha256(text.encode()).hexdigest()
        plan = [{"ref": "qwen3:8b", "state": "copy", "manifest": text, "reason": ""},
                {"ref": "qwen3:4b", "state": "manifest-only", "manifest": text, "reason": ""},
                {"ref": "gemma3:1b", "state": "copy", "manifest": text, "reason": ""},
                {"ref": "llama3.2:3b", "state": "present", "manifest": text, "reason": ""}]
        mh.apply_pins("vulcan", plan, {"qwen3:8b:latest" if False else "qwen3:8b": D1, "qwen3:4b": dig, "llama3.2:3b": D1})
        self.assertEqual([p["state"] for p in plan], ["pinned", "manifest-only", "copy", "present"])

    def test_apply_pins_reads_host_models(self):
        hm.set_pin("vulcan", "qwen3:8b", D1)
        plan = [{"ref": "qwen3:8b", "state": "copy", "manifest": "{}", "reason": ""}]
        mh.apply_pins("192.168.1.12", plan)
        self.assertEqual(plan[0]["state"], "pinned")

    def test_fleet_sync_skips_pinned_and_disabled_pulls(self):
        src = open(os.path.join(ROOT, "fleet", "fleet-sync.sh")).read()
        self.assertIn('host_models.py" list "$h"', src)                       # pulls iterate the enabled list only
        self.assertIn('host_models.py" pinned "$h"', src)
        self.assertIn("pinned on this machine", src)
        self.assertIn("export FLEET_MODEL_HUB FLEET_MODEL_STORES FLEET_HOST_MACHINES FLEET_HOST_VRAM_GB", src)
        self.assertNotRegex(src, r"ollama (rm|delete)|/api/delete")             # sync never deletes


def snapshot():
    return [
        {"name": "raider", "url": "http://192.168.1.11:11434", "is_self": True, "online": True, "mode": "pull",
         "gpus": [{"index": 0, "memory_total_mb": 16376}],
         "models": [{"name": "qwen3:4b", "size": int(2.5 * GB), "digest": "a" * 64}]},
        {"name": "vulcan-g0", "url": "http://192.168.1.12:11444", "is_self": False, "online": False, "mode": "pull",
         "gpus": [{"index": 0, "memory_total_mb": 24576}], "models": []},
        {"name": "vulcan-g1", "url": "http://192.168.1.12:11445", "is_self": False, "online": True, "mode": "pull",
         "gpus": [{"index": 1, "memory_total_mb": 24576}],
         "models": [{"name": "glm-4.7-flash:latest", "size": int(17 * GB), "digest": "c" * 64},
                    {"name": "qwen3:4b", "size": int(2.5 * GB), "digest": "a" * 64}]},
        {"name": "sonic", "url": "http://192.168.1.68:11435", "is_self": False, "online": True, "mode": "push",
         "gpus": [{"index": 0, "memory_total_mb": 24576}], "models": [{"name": "glm-4.7-flash:latest", "size": int(17 * GB)}]},
    ]


CFG = {"http://192.168.1.12:11444": {"name": "vulcan-g0", "gpu_index": 0}, "http://192.168.1.12:11445": {"name": "vulcan-g1", "gpu_index": 1},
       "http://192.168.1.68:11435": {"name": "sonic", "mode": "push", "role": "ollama"}}


class Annotate(_Tmp):
    def build(self, latest=None):
        m = mc.build_matrix(snapshot(), lambda u: CFG.get(u, {}), {}, UPSTREAM, None)
        mc.annotate_home(m, snapshot(), hm=hm.HostModels(self.path), latest=latest)
        return m, {r["model"]: r for r in m["rows"]}, {c["id"]: c for c in m["_cols"]}

    def test_vulcan_is_one_machine(self):
        m, rows, cols = self.build()
        self.assertEqual(cols["vulcan-g0"]["machine"], "vulcan")
        self.assertEqual(cols["vulcan-g0"]["shared_with"], ["vulcan-g1"])
        g = rows["glm-4.7-flash:latest"]["cells"]
        self.assertTrue(g["vulcan-g0"]["installed"])           # g0 offline, but the store is shared
        self.assertEqual(g["vulcan-g0"]["digest"], "c" * 12)
        self.assertIn("one model store", cols["vulcan-g1"]["note"])

    def test_policy_states_and_sync(self):
        write_hm(self.path, {"raider": {"enable": ["*"], "disable": ["qwen3:4b", "gemma*"]},
                             "vulcan": {"enable": ["*"], "disable": []}, "sonic": {"enable": ["qwen3:*"], "disable": []}})
        m, rows, cols = self.build()
        c = rows["qwen3:4b"]["cells"]
        self.assertEqual((c["raider"]["policy"], c["raider"]["routing_blocked"]), ("disabled-exact", True))
        self.assertEqual(rows["gemma3:1b"]["cells"]["raider"]["policy"], "disabled-rule")
        self.assertEqual(rows["gemma3:1b"]["cells"]["raider"]["policy_rule"], "gemma*")
        self.assertTrue(rows["gemma3:1b"]["in_catalogue"])     # catalogue row added though nowhere installed
        self.assertTrue(rows["gemma3:1b"]["cells"]["vulcan-g1"]["sync_pull"])
        self.assertFalse(rows["gemma3:1b"]["cells"]["raider"]["sync_pull"])
        self.assertFalse(rows["qwen3:8b"]["cells"]["sonic"]["sync_pull"])      # sonic is not a synced host
        self.assertEqual(rows["glm-4.7-flash:latest"]["cells"]["sonic"]["policy"], "not-enabled")
        self.assertFalse(cols["sonic"]["synced"])
        self.assertNotIn("policy", rows["qwen3:4b"]["cells"].get("cafe-1660", {}))

    def test_update_available_and_pin(self):
        hm.set_pin("vulcan", "glm-4.7-flash:latest", "sha256:" + "c" * 64)
        m, rows, cols = self.build(latest={"glm-4.7-flash:latest": {"digest": D2, "checked_at": 1}, "qwen3:4b": {"digest": "sha256:" + "a" * 64}})
        g = rows["glm-4.7-flash:latest"]["cells"]["vulcan-g1"]
        self.assertTrue(g["update_available"] and g["pinned_behind"])
        self.assertEqual(g["pin"], "c" * 12)
        self.assertFalse(rows["qwen3:4b"]["cells"]["raider"]["update_available"])
        self.assertFalse(rows["glm-4.7-flash:latest"]["cells"]["sonic"]["update_available"])   # no digest reported


class FakeGpu:
    state = {}

    def snapshot(self):
        return snapshot()

    def host_cfg(self, url):
        return CFG.get(url, {})


class FakeEvents:
    def __init__(self):
        self.rows = []

    def log(self, kind, **kw):
        self.rows.append((kind, kw))


class FakeFleet:
    def __init__(self):
        self.audits, self.queued = [], []

    def audit(self, event, **kw):
        self.audits.append((event, kw))

    def commands(self, node=None, cid=None, n=20):
        return [{"id": "y" * 24, "node": node, "op": "site_settings", "status": "done", "queued": 5.0,
                 "result": {"ok": True, "result": {"settings": {"asset_canary": "medianet7"}}}}]

    def queue_command(self, node, op, args, ttl_s=600, by="admin"):
        import fleet_remote as fr
        fr.validate(op, args)
        self.queued.append((node, op, args, by))
        return {"id": "%024x" % len(self.queued)}


class RoutesBase(_Tmp):
    def setUp(self):
        super().setUp()
        import httpx
        from fastapi import FastAPI
        self.reqs = []
        self.delete_status = 200

        def handler(req):
            self.reqs.append(req)
            if req.url.path == "/api/pull":
                return httpx.Response(200, content=b'{"status":"success"}\n')
            if req.url.path == "/api/delete":
                return httpx.Response(self.delete_status, text="model not found" if self.delete_status == 404 else "")
            if req.url.path == "/api/version":
                return httpx.Response(200, json={"version": "0.40.21"})
            if "/manifests/" in req.url.path:
                return httpx.Response(200, content=b'{"new":1}')
            return httpx.Response(200, json={"models": []})

        self.events, self.fleet = FakeEvents(), FakeFleet()
        self.app = FastAPI()
        mc.register(self.app, {"gpu": FakeGpu()}, UPSTREAM, self.events,
                    client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
                    fleet_state_fn=lambda: self.fleet)

    def client(self, host="192.168.1.20"):
        from fastapi.testclient import TestClient
        return TestClient(self.app, client=(host, 5000), headers={"origin": "http://testserver", "x-fleet-csrf": mc.CSRF_TOKEN})

    def wait(self, c, jid):
        for _ in range(200):
            j = c.get(f"/gpu/models/jobs/{jid}").json()
            if j["state"] != "running":
                return j
            time.sleep(0.01)
        return j



class Routes(RoutesBase):
    def test_remove_disables_and_audits(self):
        with self.client() as c:
            r = c.post("/gpu/models/remove", json={"host": "raider", "model": "qwen3:4b", "confirm": True})
        self.assertEqual(r.status_code, 202, r.text)
        self.assertTrue(r.json()["policy"]["changed"])
        self.assertEqual(self.raw()["machines"]["raider"]["disable"], ["qwen3:4b"])
        kinds = [k for k, _ in self.events.rows]
        self.assertIn("policy", kinds)
        row = next(kw for k, kw in self.events.rows if k == "policy")
        self.assertIn("192.168.1.20", row["client"])
        self.assertIn("disable qwen3:4b on machine raider", row["why"])
        self.assertEqual(self.fleet.audits[0][0], "model_policy")

    def test_remove_absent_still_disables_failure_does_not(self):
        self.delete_status = 404
        with self.client() as c:
            r = c.post("/gpu/models/remove", json={"host": "sonic", "model": "qwen3:8b", "confirm": True})
            self.assertEqual(r.status_code, 202)
            self.assertEqual(self.raw()["machines"]["sonic"]["disable"], ["qwen3:8b"])
            self.delete_status = 500
            r = c.post("/gpu/models/remove", json={"host": "raider", "model": "qwen3:8b", "confirm": True})
        self.assertEqual(r.json()["job_view"]["state"], "failed")
        self.assertEqual(self.raw()["machines"]["raider"]["disable"], [])

    def test_vulcan_remove_acts_once_on_the_machine(self):
        with self.client() as c:
            r = c.post("/gpu/models/remove", json={"host": "vulcan-g0", "model": "qwen3:4b", "confirm": True})
        self.assertEqual(r.status_code, 202, r.text)
        dels = [q for q in self.reqs if q.url.path == "/api/delete"]
        self.assertEqual(len(dels), 1)
        self.assertEqual(dels[0].url.port, 11445)                 # g0 offline: carried out through g1
        self.assertEqual(r.json()["job_view"]["target"], "vulcan")
        self.assertEqual(self.raw()["machines"]["vulcan"]["disable"], ["qwen3:4b"])
        self.assertNotIn("vulcan-g0", self.raw()["machines"])

    def test_install_reenables_and_glob_conflict(self):
        hm.set_enabled("raider", "gemma3:1b", False)
        with self.client() as c:
            r = c.post("/gpu/models/install", json={"host": "raider", "model": "gemma3:1b"})
            self.assertEqual(r.status_code, 202, r.text)
            self.wait(c, r.json()["job"])
            self.assertEqual(self.raw()["machines"]["raider"]["disable"], [])
            write_hm(self.path, {"raider": {"enable": ["*"], "disable": ["gemma*"]}})
            hm._default._sig = None
            r = c.post("/gpu/models/install", json={"host": "raider", "model": "gemma3:1b"})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["rule"], "gemma*")
        self.assertEqual(len([q for q in self.reqs if q.url.path == "/api/pull"]), 1)

    def test_policy_route(self):
        with self.client() as c:
            self.assertEqual(c.post("/gpu/models/policy", json={"host": "sonic", "model": "qwen3:4b", "enabled": False}).status_code, 400)
            r = c.post("/gpu/models/policy", json={"host": "sonic", "model": "qwen3:4b", "enabled": False, "confirm": True})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(self.raw()["machines"]["sonic"]["disable"], ["qwen3:4b"])
            m = c.get("/gpu/models/matrix").json()
            cell = next(x for x in m["rows"] if x["model"] == "qwen3:4b")["cells"]["sonic"]
            self.assertEqual(cell["policy"], "disabled-exact")
            r = c.post("/gpu/models/policy", json={"host": "sonic", "model": "qwen3:4b", "enabled": True})
            self.assertEqual(self.raw()["machines"]["sonic"]["disable"], [])
            self.assertEqual(c.post("/gpu/models/policy", json={"host": "cafe-1660", "model": "qwen3:4b", "enabled": True}).status_code, 404)
        self.assertFalse([q for q in self.reqs if q.url.path in ("/api/pull", "/api/delete")])   # policy only

    def test_writes_refused_off_lan_and_via_cloudflare(self):
        with self.client("8.8.8.8") as c:
            self.assertEqual(c.post("/gpu/models/policy", json={"host": "sonic", "model": "qwen3:4b", "enabled": True}).status_code, 403)
            self.assertEqual(c.post("/gpu/settings/models_txt", json={"add": ["qwen3:14b"]}).status_code, 403)
            s = c.get("/gpu/settings").json()
            self.assertFalse(any(x["writable"] for x in s["settings"]))
        with self.client() as c:
            self.assertEqual(c.post("/gpu/models/pin", json={"host": "raider", "model": "qwen3:4b", "pin": True},
                                    headers={"cf-connecting-ip": "1.2.3.4"}).status_code, 403)

    def test_pin_then_update_skips_pinned(self):
        with self.client() as c:
            r = c.post("/gpu/models/pin", json={"host": "vulcan-g1", "model": "qwen3:4b", "pin": True})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(self.raw()["machines"]["vulcan"]["pin"], {"qwen3:4b": "sha256:" + "a" * 64})
            self.assertEqual(c.post("/gpu/models/pin", json={"host": "sonic", "model": "glm-4.7-flash", "pin": True}).status_code, 409)
            r = c.post("/gpu/models/update", json={"host": "vulcan-g0", "model": "qwen3:4b"})
            self.assertEqual(r.status_code, 409)
            r = c.post("/gpu/models/update", json={"model": "qwen3:4b", "all": True})
            self.assertEqual(r.status_code, 202, r.text)
            self.assertEqual(len(r.json()["jobs"]), 1)                    # raider only
            self.assertEqual(r.json()["skipped"][0]["machine"], "vulcan")
            self.wait(c, r.json()["jobs"][0])
        pulls = [q for q in self.reqs if q.url.path == "/api/pull"]
        self.assertEqual([str(q.url) for q in pulls], [UPSTREAM + "/api/pull"])

    def test_check_updates(self):
        with self.client() as c:
            r = c.post("/gpu/models/check-updates", json={})
            self.assertEqual(r.status_code, 202)
            self.wait(c, r.json()["job"])
            m = c.get("/gpu/models/matrix").json()
        want = "sha256:" + hashlib.sha256(b'{"new":1}').hexdigest()
        self.assertEqual(json.load(open(os.environ["FLEET_MODEL_LATEST_FILE"]))["qwen3:4b"]["digest"], want)
        cell = next(x for x in m["rows"] if x["model"] == "qwen3:4b")["cells"]["raider"]
        self.assertTrue(cell["update_available"])
        hosts = {q.url.host for q in self.reqs if "/manifests/" in q.url.path}
        self.assertEqual(hosts, {"registry.ollama.ai"})

    def test_settings_get_and_writes(self):
        udir = os.path.join(self.d, "systemd")
        os.makedirs(udir)
        open(os.path.join(udir, "fleet-autopublish.timer"), "w").write("[Timer]\nOnUnitActiveSec=6h\n")
        calls = []
        with mock.patch.dict(os.environ, {"FLEET_SYSTEMD_USER_DIR": udir, "FLEET_FRONT_UNIT_DIR": self.d}), \
                mock.patch.object(fset, "run_systemctl_user", lambda *a: (calls.append(a), (0, ""))[1]):
            with self.client() as c:
                s = c.get("/gpu/settings").json()
                ids = [x["id"] for x in s["settings"]]
                for want in ("host_models", "models_txt", "model_sync_schedule", "autopublish_timer", "ollama_versions",
                             "site_settings", "strata", "front_tunables"):
                    self.assertIn(want, ids)
                vers = next(x for x in s["settings"] if x["id"] == "ollama_versions")["value"]
                self.assertIn(("raider", "raider", "0.40.21"), [(x["host"], x["machine"], x["version"]) for x in vers])
                site = next(x for x in s["settings"] if x["id"] == "site_settings")["value"]
                self.assertEqual(site["known"], {"asset_canary": "medianet7"})
                r = c.post("/gpu/settings/models_txt", json={"add": ["qwen3:14b"], "remove": ["gemma3:1b"]})
                self.assertEqual(r.json()["added"], ["qwen3:14b"])
                txt = open(os.environ["FLEET_MODELS_TXT"]).read()
                self.assertEqual(txt, "# canonical\nqwen3:4b\nqwen3:8b\nqwen3:14b\n")
                self.assertEqual(c.post("/gpu/settings/models_txt", json={"add": ["qwen*"]}).status_code, 400)
                r = c.post("/gpu/settings/host_models", json={"machine": "sonic", "enable": ["qwen3:*"], "disable": ["*-70b*"]})
                self.assertTrue(r.json()["changed"])
                self.assertEqual(self.raw()["machines"]["sonic"], {"enable": ["qwen3:*"], "disable": ["*-70b*"]})
                self.assertEqual(c.post("/gpu/settings/host_models", json={"machine": "sonic", "enable": "x"}).status_code, 400)
                self.assertEqual(c.post("/gpu/settings/autopublish_timer", json={"interval": "15min"}).status_code, 400)
                self.assertEqual(c.post("/gpu/settings/autopublish_timer", json={"interval": "1h"}).status_code, 400)
                r = c.post("/gpu/settings/autopublish_timer", json={"interval": "12h"})
                self.assertEqual(r.status_code, 200, r.text)
                self.assertEqual(fset.timer_interval("fleet-autopublish.timer", udir)["OnUnitActiveSec"], "12h")
                self.assertEqual(calls, [("daemon-reload",), ("restart", "fleet-autopublish.timer")])
                r = c.post("/gpu/settings/site_settings", json={"values": {"asset_canary": "medianet3"}})
                self.assertEqual(r.status_code, 202, r.text)
                self.assertEqual(self.fleet.queued[-1][:3], ("medianet-vm", "site_settings", {"values": {"asset_canary": "medianet3"}}))
                self.assertEqual(c.post("/gpu/settings/site_settings", json={"values": {"evil": 1}}).status_code, 400)
                self.assertEqual(c.post("/gpu/settings/front_tunables", json={}).status_code, 405)
        audited = [kw["why"] for k, kw in self.events.rows if k == "settings"]
        self.assertEqual(len(audited), 4)          # models_txt, host_models, autopublish_timer, site_settings


class SettingsHelpers(unittest.TestCase):
    def test_front_env_masks_secrets(self):
        d = tempfile.mkdtemp()
        try:
            open(os.path.join(d, "ollama-openjev-front.service"), "w").write("[Service]\nEnvironment=A=1\nEnvironment=FLEET_TOKEN=abc \"B=two words\"\n")
            os.makedirs(os.path.join(d, "ollama-openjev-front.service.d"))
            open(os.path.join(d, "ollama-openjev-front.service.d", "10.conf"), "w").write("[Service]\nEnvironment=A=2\nEnvironmentFile=/etc/x.env\n")
            fe = fset.front_env(unit_dir=d)
            self.assertEqual(fe["env"], {"A": "2", "FLEET_TOKEN": "(set, hidden)", "B": "two words"})
            self.assertEqual(fe["environment_files"], ["/etc/x.env"])
            self.assertNotIn("abc", json.dumps(fe))
        finally:
            shutil.rmtree(d)

    def test_seconds_and_cron(self):
        self.assertEqual(fset.seconds("6h"), 21600)
        self.assertEqual(fset.seconds("15min"), 900)
        d = tempfile.mkdtemp()
        try:
            os.makedirs(os.path.join(d, "cron"))
            json.dump({"jobs": [{"id": "1", "name": "ollama-fleet-sync", "schedule": {"kind": "interval", "minutes": 15}}]},
                      open(os.path.join(d, "cron", "jobs.json"), "w"))
            self.assertEqual(fset.hermes_cron_job(home=d)["seconds"], 900)
        finally:
            shutil.rmtree(d)

    def test_fleet_env_value(self):
        d = tempfile.mkdtemp()
        try:
            p = os.path.join(d, "fleet.env")
            open(p, "w").write('FLEET_HOSTS="${FLEET_HOSTS:-1.1.1.1 2.2.2.2}"\nX="plain"  # c\n')
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("FLEET_HOSTS", None)
                self.assertEqual(mc.fleet_env_value("FLEET_HOSTS", p), "1.1.1.1 2.2.2.2")
                self.assertEqual(mc.fleet_env_value("X", p), "plain")
        finally:
            shutil.rmtree(d)


if __name__ == "__main__":
    unittest.main()


class WriteGuard(unittest.TestCase):
    H = {"host": "192.168.1.11:11434", "content-type": "application/json", "origin": "http://192.168.1.11:11434", "x-fleet-csrf": "tok"}

    def ok(self, ip="192.168.1.20", **over):
        h = {k: v for k, v in {**self.H, **over}.items() if v is not None}
        return mc.write_allowed(ip, h, token="tok")

    def test_same_origin_with_token(self):
        self.assertEqual(self.ok(), (True, ""))
        self.assertTrue(self.ok(origin=None, referer="http://192.168.1.11:11434/gpu#models")[0])

    def test_refusals(self):
        self.assertFalse(self.ok(**{"content-type": "text/plain"})[0])
        self.assertFalse(self.ok(**{"content-type": None})[0])
        self.assertFalse(self.ok(origin="http://evil.example")[0])
        self.assertFalse(self.ok(origin="null")[0])
        self.assertFalse(self.ok(origin=None)[0])                        # LAN browser without Origin/Referer
        self.assertFalse(self.ok(**{"x-fleet-csrf": "wrong"})[0])
        self.assertFalse(self.ok(**{"x-fleet-csrf": None})[0])
        self.assertFalse(self.ok(ip="8.8.8.8")[0])
        self.assertFalse(self.ok(**{"cf-ray": "x"})[0])

    def test_loopback_cli_without_origin(self):
        self.assertTrue(self.ok(ip="127.0.0.1", origin=None, **{"x-fleet-csrf": None})[0])
        self.assertFalse(self.ok(ip="127.0.0.1", origin="http://evil.example")[0])

    def test_routes_enforce_it(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        app = FastAPI()
        mc.register(app, {}, UPSTREAM, None, fleet_state_fn=lambda: None)
        c = TestClient(app, client=("192.168.1.20", 1))
        self.assertEqual(c.post("/gpu/models/policy", json={}).status_code, 403)
        self.assertEqual(c.post("/gpu/settings/models_txt", json={}, headers={"origin": "http://testserver"}).status_code, 403)

    def test_page_carries_the_token(self):
        import dashboard_page
        self.assertIn(mc.CSRF_TOKEN, dashboard_page.DASHBOARD_HTML)
        self.assertNotIn("__FLEET_CSRF__", dashboard_page.DASHBOARD_HTML)


class Part2(_Tmp):
    def test_warm_list_and_script(self):
        hm.set_machine("raider", warm=["gemma3:12b", "llama3.2:3b"])
        self.assertEqual(self.raw()["machines"]["raider"]["warm"], ["gemma3:12b", "llama3.2:3b"])
        with self.assertRaises(ValueError):
            hm.set_machine("raider", warm=["qwen*"])
        out = subprocess.run(["bash", os.path.join(ROOT, "fleet", "warm-models.sh"), "fallback:1b"], capture_output=True, text=True, timeout=60,
                             env=dict(os.environ, WARM_MACHINE="raider", WARM_FRONT="http://127.0.0.1:9", WARM_TIMEOUT="2", FLEET_LOCAL_FRONTS="9")).stdout
        self.assertIn("warm list for raider from host-models.json: gemma3:12b llama3.2:3b", out)
        self.assertIn("warm gemma3:12b", out)
        self.assertNotIn("fallback:1b", out)
        out = subprocess.run(["bash", os.path.join(ROOT, "fleet", "warm-models.sh"), "fallback:1b"], capture_output=True, text=True, timeout=60,
                             env=dict(os.environ, WARM_MACHINE="sonic", WARM_FRONT="http://127.0.0.1:9", WARM_TIMEOUT="2", FLEET_LOCAL_FRONTS="9")).stdout
        self.assertIn("warm fallback:1b", out)

    def test_no_silent_ollama_upgrades(self):
        env = open(os.path.join(ROOT, "fleet", "fleet.env")).read()
        self.assertIn('JEV_UPDATE_OLLAMA="${JEV_UPDATE_OLLAMA:-0}"', env)
        self.assertIn('UPDATE_OLLAMA="${JEV_UPDATE_OLLAMA:-0}"', open(os.path.join(ROOT, "fleet", "fleet-sync.sh")).read())

    def test_fleet_hosts_edit_keeps_secrets(self):
        p = os.path.join(self.d, "fleet_hosts.json")
        json.dump([{"name": "raider", "url": "http://a", "slots": 2, "user_yield": {"enabled": True, "minutes": 15, "deny": ["x"]}},
                   {"name": "sonic", "url": "http://b", "mode": "push", "token": "hft-SECRET", "ssh": "u@h", "route": True}], open(p, "w"))
        with mock.patch.dict(os.environ, {"FLEET_HOSTS_FILE": p}):
            shown = json.dumps(fset.read_fleet_hosts())
            self.assertNotIn("hft-SECRET", shown)
            self.assertNotIn("u@h", shown)
            ch, det = fset.set_fleet_host("sonic", {"route": False, "slots": 3, "capacity_mode": "auto"})
            self.assertTrue(ch)
            self.assertEqual(det["needs_restart"], [])
            ch, det = fset.set_fleet_host("raider", {"user_yield": {"minutes": 10, "inflight_abort_s": 30}, "max_model_gb": None})
            self.assertEqual(det["needs_restart"], ["user_yield"])
            d = json.load(open(p))
            self.assertEqual(d[1]["token"], "hft-SECRET")
            self.assertEqual((d[1]["route"], d[1]["slots"], d[1]["capacity_mode"]), (False, 3, "auto"))
            self.assertEqual(d[0]["user_yield"], {"enabled": True, "minutes": 10, "deny": ["x"], "inflight_abort_s": 30})
            for bad in ({"token": "x"}, {"slots": 0}, {"slots": True}, {"capacity_mode": "sometimes"}, {"mode": "weird"}, {"user_yield": {"ignore": []}},
                        {"user_yield": {"minutes": 0}}, {"route": "yes"}, {}):
                with self.assertRaises(ValueError):
                    fset.set_fleet_host("sonic", bad)
            with self.assertRaises(ValueError):
                fset.set_fleet_host("nobody", {"route": True})

    def test_store_health(self):
        os.makedirs(os.path.join(self.d, "store", "blobs"))
        rows = fset.store_health(f"10.0.0.1={self.d}/store;10.0.0.2=/x y/llm", local_ips=["10.0.0.1"])
        self.assertTrue(rows[0]["local"] and rows[0]["writable"])
        self.assertIsNotNone(rows[0]["used_pct"])
        self.assertFalse(rows[1]["local"])
        self.assertEqual(rows[1]["store"], "/x y/llm")

    def test_pc_group_fallback(self):
        mc._PC_VRAM_SEEN.clear()
        online = {"name": "medianet7", "online": True, "vram_gb": 8, "pc_sets": 1}
        col = mc.pc_column(online, "medianet-vm", {"profiles": {"3070": {}, "1660": {}}})
        self.assertEqual((col["group"], col["group_source"]), ("3070", "vram"))
        off = {"name": "medianet7", "online": False, "pc_sets": 1}
        col = mc.pc_column(off, "medianet-vm", {"profiles": {"3070": {}, "1660": {}}})
        self.assertEqual((col["group"], col["group_source"]), ("3070", "last seen VRAM"))
        col = mc.pc_column({"name": "medianet3", "online": False, "pc_sets": 1}, "medianet-vm", {"profiles": {"3070": {}, "1660": {}}})
        self.assertEqual((col["group"], col["group_source"]), ("1660", "last seen (by name)"))
        self.assertIsNone(mc.name_group("medianet12"))


class Part2Routes(RoutesBase):
    def test_settings_new_items(self):
        p = os.path.join(self.d, "fleet_hosts.json")
        json.dump([{"name": "sonic", "url": "http://b", "token": "hft-SECRET"}], open(p, "w"))
        with mock.patch.dict(os.environ, {"FLEET_HOSTS_FILE": p}), mock.patch.object(fset, "ollama_client_version", lambda: "0.41.0"):
            with self.client() as c:
                s = c.get("/gpu/settings")
                self.assertNotIn("hft-SECRET", s.text)
                items = {x["id"]: x for x in s.json()["settings"]}
                for k in ("fleet_hosts", "store_health", "fleet_versions", "admission_knobs", "ollama_auto_upgrade"):
                    self.assertIn(k, items)
                raider = next(x for x in items["ollama_versions"]["value"] if x["host"] == "raider")
                self.assertEqual((raider["client"], raider["restart_pending"]), ("0.41.0", True))
                r = c.post("/gpu/settings/fleet_hosts", json={"name": "sonic", "set": {"route": False}})
                self.assertEqual(r.status_code, 200, r.text)
                self.assertNotIn("hft-SECRET", r.text)
                self.assertEqual(c.post("/gpu/settings/fleet_hosts", json={"name": "sonic", "set": {"token": "x"}}).status_code, 400)
                r = c.post("/gpu/settings/host_models", json={"machine": "raider", "warm": ["gemma3:12b"]})
                self.assertEqual(self.raw()["machines"]["raider"]["warm"], ["gemma3:12b"])
        self.assertEqual(json.load(open(p))[0]["token"], "hft-SECRET")


class StateCopies(unittest.TestCase):
    """Dashboard writes go to the state dir, never into the git checkout; readers prefer the state copy."""

    def setUp(self):
        self.d = tempfile.mkdtemp()
        env = {k: v for k, v in os.environ.items() if k not in ("FLEET_HOST_MODELS", "FLEET_MODELS_TXT")}
        env["FLEET_POLICY_DIR"] = os.path.join(self.d, "state")
        self.env = mock.patch.dict(os.environ, env, clear=True)
        self.env.start()
        hm._default._sig = None
        self.repo_hm = open(hm.repo_default("host-models.json"), "rb").read()
        self.repo_mt = open(hm.repo_default("models.txt"), "rb").read()

    def tearDown(self):
        self.env.stop()
        hm._default._sig = None
        shutil.rmtree(self.d, ignore_errors=True)
        self.assertEqual(open(hm.repo_default("host-models.json"), "rb").read(), self.repo_hm)   # the checkout is never written
        self.assertEqual(open(hm.repo_default("models.txt"), "rb").read(), self.repo_mt)

    def test_first_write_seeds_state_copy_and_readers_follow(self):
        self.assertEqual(hm.active_source("host-models.json"), "repo")
        self.assertEqual(hm.active_path("host-models.json"), hm.repo_default("host-models.json"))
        hm.set_enabled("raider", "qwen3:4b", False)
        st = os.path.join(self.d, "state", "host-models.json")
        self.assertEqual(hm.active_path("host-models.json"), st)
        d = json.load(open(st))
        repo_disable = json.loads(self.repo_hm)["machines"].get("raider", {}).get("disable", [])
        self.assertEqual(d["machines"]["raider"]["disable"], repo_disable + ["qwen3:4b"])   # repo rules kept, exact entry added
        self.assertIn("_doc", d)                                         # seeded from the repo default
        self.assertFalse(hm._default.machine_enabled("raider", "qwen3:4b"))
        out = subprocess.run([sys.executable, os.path.join(ROOT, "host_models.py"), "path", "host-models.json"],
                             capture_output=True, text=True, env=dict(os.environ)).stdout.strip()
        self.assertEqual(out, st)
        bak = hm.reset_to_default("host-models.json")
        self.assertTrue(bak and os.path.isfile(bak))
        self.assertEqual(hm.active_source("host-models.json"), "repo")
        self.assertIsNone(hm.reset_to_default("host-models.json"))

    def test_models_txt_state_copy_used_by_sync_tools(self):
        fset.edit_models_txt(add=["qwen3:14b-test"])
        st = os.path.join(self.d, "state", "models.txt")
        self.assertTrue(open(st).read().endswith("qwen3:14b-test\n"))
        self.assertIn("qwen3:14b-test", hm.read_catalogue())
        self.assertIn("qwen3:14b-test", mh.default_models())
        self.assertIn(mc.norm("qwen3:14b-test"), mc.read_catalogue())
        src = open(os.path.join(ROOT, "fleet", "fleet-sync.sh")).read()
        self.assertIn('MODELS_FILE="$(python3 "$REPO/host_models.py" path models.txt', src)
        self.assertIn("--exclude 'fleet-state/*'", src)

    def test_default_state_dir_is_the_repo_fleet_state(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("FLEET_POLICY_DIR", None)
            os.environ.pop("FLEET_STATE_DIR", None)
            self.assertEqual(hm.state_dir(), os.path.join(ROOT, "fleet-state"))
            os.environ["FLEET_STATE_DIR"] = "/x/fleet-state"
            self.assertEqual(hm.state_copy("models.txt"), "/x/fleet-state/models.txt")

    def test_settings_reset_route_and_copy_info(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        app = FastAPI()
        mc.register(app, {}, UPSTREAM, None, fleet_state_fn=lambda: None)
        c = TestClient(app, client=("192.168.1.20", 1), headers={"origin": "http://testserver", "x-fleet-csrf": mc.CSRF_TOKEN})
        c.post("/gpu/settings/host_models", json={"machine": "sonic", "disable": ["*-70b*"]})
        item = next(x for x in c.get("/gpu/settings").json()["settings"] if x["id"] == "host_models")
        self.assertEqual(item["copy"]["source"], "state")
        self.assertEqual(c.post("/gpu/settings/host_models", json={"reset": True}).status_code, 400)
        r = c.post("/gpu/settings/host_models", json={"reset": True, "confirm": True}).json()
        self.assertTrue(r["changed"])
        self.assertEqual(r["copy"]["source"], "repo")

    def test_fleet_hosts_write_keeps_bak(self):
        p = os.path.join(self.d, "fleet_hosts.json")
        json.dump([{"name": "sonic", "url": "u", "token": "t", "slots": 1}], open(p, "w"), indent=2)
        before = open(p).read()
        fset.set_fleet_host("sonic", {"slots": 2}, path=p)
        self.assertEqual(open(p + ".bak").read(), before)
        self.assertEqual(list(json.load(open(p))[0]), ["name", "url", "token", "slots"])
