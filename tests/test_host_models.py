"""fleet/host-models.json: per-machine enabled models for routing and syncing.

Unit: glob rules, :latest normalisation, machine mapping, fail-open, hot reload.
Routing: FleetMonitor.pick_host, the planner reason, device_candidates.
End to end: a real front whose own host disables the model; CLI list/check."""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request

import fleet_admission as fa
import host_models as hm
from gpu_monitor import FleetMonitor
from test_yield_exempt_zed import Front as _BaseFront, GPU24, HERE

MODEL = "qwen2.5:7b"


def _cfg(machines=None, hosts=None):
    return {"machines": machines or {}, "hosts": hosts if hosts is not None else {"vulcan-g0": "vulcan", "vulcan-g1": "vulcan"}}


class _Env(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.path = os.path.join(self.tmp, "host-models.json")
        self._old = os.environ.get("FLEET_HOST_MODELS")
        os.environ["FLEET_HOST_MODELS"] = self.path

    def tearDown(self):
        if self._old is None:
            os.environ.pop("FLEET_HOST_MODELS", None)
        else:
            os.environ["FLEET_HOST_MODELS"] = self._old

    def write(self, obj, raw=None):
        with open(self.path, "w") as fh:
            fh.write(raw if raw is not None else json.dumps(obj))
        t = time.time() + getattr(self, "_bump", 0)
        self._bump = getattr(self, "_bump", 0) + 2      # distinct mtime even on coarse filesystems
        os.utime(self.path, (t, t))


class Rules(_Env):
    def test_default_file_enables_everything(self):
        os.environ["FLEET_HOST_MODELS"] = os.path.join(HERE, "fleet", "host-models.json")
        for h in ("raider", "vulcan", "vulcan-g0", "vulcan-g1", "sonic", "medianet-vm"):
            self.assertTrue(hm.model_enabled(h, "anything:7b"))

    def test_glob_enable_and_disable(self):
        self.write(_cfg({"sonic": {"enable": ["qwen3:*", "gemma3:*"], "disable": ["qwen3:70b", "*-coder*"]}}))
        self.assertTrue(hm.model_enabled("sonic", "qwen3:8b"))
        self.assertTrue(hm.model_enabled("sonic", "GEMMA3:12b"))              # case-insensitive
        self.assertFalse(hm.model_enabled("sonic", "qwen3:70b"))               # disable wins over enable
        self.assertFalse(hm.model_enabled("sonic", "qwen3-coder:30b"))         # not matched by enable, and disabled
        self.assertFalse(hm.model_enabled("sonic", "llama3:8b"))               # not in enable
        self.assertTrue(hm.model_enabled("raider", "llama3:8b"))               # other machine unaffected

    def test_latest_normalisation(self):
        self.write(_cfg({"raider": {"enable": ["glm-4.7-flash", "phi4:latest"], "disable": []}}))
        for n in ("glm-4.7-flash", "glm-4.7-flash:latest", "glm-4.7-flash:latest-ctx64k", "phi4", "PHI4:latest"):
            self.assertTrue(hm.model_enabled("raider", n), n)
        self.assertFalse(hm.model_enabled("raider", "glm-4.7-flash:q4"))
        self.write(_cfg({"raider": {"enable": ["*"], "disable": ["glm-4.7-flash"]}}))
        self.assertFalse(hm.model_enabled("raider", "glm-4.7-flash:latest"))
        self.assertFalse(hm.model_enabled("raider", "glm-4.7-flash"))
        self.assertTrue(hm.model_enabled("raider", "glm-4.7-flash:q4"))

    def test_unknown_machine_and_missing_file_are_enabled(self):
        self.write(_cfg({"raider": {"enable": [], "disable": ["*"]}}))
        self.assertFalse(hm.model_enabled("raider", "x:1b"))
        self.assertTrue(hm.model_enabled("cafe-box", "x:1b"))
        self.assertTrue(hm.model_enabled("medianet-vm", "x:1b"))
        os.remove(self.path)
        self.assertTrue(hm.model_enabled("raider", "x:1b"))

    def test_vulcan_gpus_map_to_one_machine(self):
        self.write(_cfg({"vulcan": {"enable": ["*"], "disable": ["big:70b"]}}))
        for h in ("vulcan-g0", "vulcan-g1", "vulcan"):
            self.assertFalse(hm.model_enabled(h, "big:70b"), h)
            self.assertTrue(hm.model_enabled(h, "small:1b"), h)
        self.assertTrue(hm.model_enabled("raider", "big:70b"))

    def test_host_ip_map_from_env(self):
        self.write(_cfg({"raider": {"enable": ["*"], "disable": ["x:1b"]}}))
        os.environ["FLEET_HOST_MACHINES"] = "192.168.1.11=raider 192.168.1.12=vulcan"
        try:
            self.assertFalse(hm.model_enabled("192.168.1.11", "x:1b"))
            self.assertTrue(hm.model_enabled("192.168.1.12", "x:1b"))
        finally:
            os.environ.pop("FLEET_HOST_MACHINES")

    def test_malformed_file_fails_open_and_warns_once(self):
        self.write(None, raw="{ not json")
        import io, contextlib
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            for _ in range(3):
                self.assertTrue(hm.model_enabled("raider", "x:1b"))
        self.assertEqual(err.getvalue().count("[host_models]"), 1)
        self.write(_cfg({"raider": "oops"}))                                   # wrong shape also fails open
        self.assertTrue(hm.model_enabled("raider", "x:1b"))
        self.write(_cfg({"raider": {"enable": [], "disable": ["*"]}}))        # a fixed file applies at once
        self.assertFalse(hm.model_enabled("raider", "x:1b"))

    def test_hot_reload_on_mtime_change(self):
        self.write(_cfg({"raider": {"enable": ["*"], "disable": []}}))
        self.assertTrue(hm.model_enabled("raider", "x:1b"))
        self.write(_cfg({"raider": {"enable": ["*"], "disable": ["x:1b"]}}))
        self.assertFalse(hm.model_enabled("raider", "x:1b"))
        self.write(_cfg({"raider": {"enable": ["*"], "disable": []}}))
        self.assertTrue(hm.model_enabled("raider", "x:1b"))

    def test_enabled_models_filters_a_catalogue(self):
        self.write(_cfg({"sonic": {"enable": ["*"], "disable": ["b:*"]}}))
        self.assertEqual(hm.enabled_models("sonic", ["a:1b", "b:2b", "c"]), ["a:1b", "c"])
        self.assertEqual(hm.enabled_models("raider", ["a:1b", "b:2b"]), ["a:1b", "b:2b"])


class Cli(_Env):
    def run_cli(self, *args):
        return subprocess.run([sys.executable, os.path.join(HERE, "host_models.py"), *args], capture_output=True, text=True,
                              env={**os.environ, "FLEET_HOST_MODELS": self.path})

    def test_list_and_check(self):
        cat = os.path.join(self.tmp, "models.txt")
        with open(cat, "w") as fh:
            fh.write("# comment\nqwen3:8b\n\nglm-4.7-flash   # inline\nbig:70b\n")
        self.write(_cfg({"vulcan": {"enable": ["*"], "disable": ["big:*"]}, "sonic": {"enable": ["qwen3:*"], "disable": []}}))
        r = self.run_cli("list", "vulcan-g0", "--catalogue", cat)
        self.assertEqual(r.returncode, 0); self.assertEqual(r.stdout.split(), ["qwen3:8b", "glm-4.7-flash"])
        self.assertEqual(self.run_cli("list", "sonic", "--catalogue", cat).stdout.split(), ["qwen3:8b"])
        self.assertEqual(self.run_cli("list", "raider", "--catalogue", cat).stdout.split(), ["qwen3:8b", "glm-4.7-flash", "big:70b"])
        self.assertEqual(self.run_cli("check", "vulcan", "big:70b").returncode, 1)
        self.assertEqual(self.run_cli("check", "vulcan", "qwen3:8b").returncode, 0)
        self.assertEqual(self.run_cli("check", "raider", "big:70b").returncode, 0)

    def test_list_defaults_to_repo_models_txt_and_fails_open(self):
        self.write(None, raw="garbage")
        r = self.run_cli("list", "raider")
        self.assertEqual(r.returncode, 0)
        self.assertGreater(len(r.stdout.split()), 0)

    def test_model_hub_default_set_honours_it(self):
        sys.path.insert(0, os.path.join(HERE, "fleet"))
        import model_hub
        self.write(_cfg({"raider": {"enable": ["*"], "disable": ["b:*"]}}))
        self.assertEqual(model_hub.enabled_for("raider", ["a:1b", "b:2b"]), ["a:1b"])
        self.assertEqual(model_hub.enabled_for("vulcan", ["a:1b", "b:2b"]), ["a:1b", "b:2b"])


def _rows(model_names=(MODEL,)):
    def h(name, port, **kw):
        return {"name": name, "url": f"http://{name}:{port}", "online": True, "gpu_name": "RTX 3090", "vram_total_mb": 24576,
                "cap": 2, "models": [{"name": n, "digest": "d", "size": 1} for n in model_names], "model_inventory_status": "verified",
                "model_inventory_at": time.time(), "model_inventory_source": "own_ollama", **kw}
    return [h("sonic", 11435), h("vulcan-g0", 11444), h("raider", 11434, is_self=True)]


class Routing(_Env):
    def _mon(self):
        hosts = [{"name": n, "url": f"http://{n}:11434"} for n in ("raider", "sonic", "vulcan-g0")]
        tmp = tempfile.NamedTemporaryFile("w", delete=False, suffix=".json"); json.dump(hosts, tmp); tmp.close()
        self.addCleanup(os.unlink, tmp.name)
        m = FleetMonitor(hosts_file=tmp.name, self_name="raider")
        now = time.time()
        for h in hosts:
            m.state[h["name"]] = {"url": h["url"], "gpus": GPU24, "ts": now, "reachable": True,
                                  "is_self": h["name"] == "raider", "models": None}
            m.serve_probe[h["url"]] = (now, True)
        return m

    def test_pick_host_skips_disabled_host_and_falls_back(self):
        self.write(_cfg({"raider": {"enable": ["*"], "disable": [MODEL]}, "vulcan": {"enable": ["*"], "disable": [MODEL]}}))
        m = self._mon()
        for _ in range(6):
            self.assertEqual(m.pick_host(model=MODEL), "http://sonic:11434")   # raider + vulcan-g0 disabled
        self.write(_cfg({"raider": {"enable": ["*"], "disable": []}, "sonic": {"enable": ["*"], "disable": [MODEL]},
                         "vulcan": {"enable": ["*"], "disable": [MODEL]}}))
        self.assertEqual(m.pick_host(model=MODEL), "http://raider:11434")     # hot reload, no restart
        self.write(_cfg({n: {"enable": ["*"], "disable": [MODEL]} for n in ("raider", "sonic", "vulcan")}))
        self.assertIsNone(m.pick_host(model=MODEL))                            # nobody left
        self.assertIsNotNone(m.pick_host(model="other:1b"))                    # other models unaffected
        self.assertIsNotNone(m.pick_host())                                    # no model named: unaffected

    def test_device_candidates_drop_disabled_hosts(self):
        self.write(_cfg({"sonic": {"enable": ["*"], "disable": [MODEL]}}))
        names = {d["name"] for d in self._mon().device_candidates(MODEL)}
        self.assertEqual(names, {"raider", "vulcan-g0"})

    def test_admission_reason_text_and_no_choice(self):
        self.write(_cfg({"sonic": {"enable": ["*"], "disable": [MODEL]}, "vulcan": {"enable": ["*"], "disable": ["qwen*"]}}))
        rows = _rows()
        k = {"enabled": True, "cold_s_per_gb": 2.0, "hot_c": 83.0, "self_reserve": 1, "default_hold_s": 30.0, "pc_slots": 1}
        p = fa.plan(rows, model=MODEL, primary=rows[0]["url"], tier="light", size_gb=0.5, counts={}, loaded=set(),
                    excluded={}, remaining_s=5, hermes=False, k=k)
        why = {r["name"]: p.report[r["url"]]["reason"] for r in rows}
        self.assertEqual(why["sonic"], "model disabled on this host (host-models.json)")
        self.assertEqual(why["vulcan-g0"], "model disabled on this host (host-models.json)")
        self.assertNotIn("disabled", str(why["raider"]))
        self.assertEqual([u for u, _ in p.choices], ["http://raider:11434"])
        self.assertNotIn("http://sonic:11435", p.candidates)


class SelfHostDisabled(_Env):
    """A real front whose own host ("selfhost") disables the model, with one healthy peer."""


    def test_routes_to_peer_then_refuses_when_peer_is_gone_then_hot_reload_restores(self):
        self.write(_cfg({"selfhost": {"enable": ["*"], "disable": [MODEL]}}))
        f = _FrontNoYield(self.path)
        try:
            for _ in range(3):
                code, _, body = f.chat()
                self.assertEqual(code, 200); self.assertIn("PEER-OK", body); self.assertEqual(f.counts["local"], 0)
            # the fleet union is still listed: only routing changes
            code, _, body = f.call("/api/tags")
            self.assertEqual(code, 200)
            f.kill_peer()
            code, _, body = f.chat()
            self.assertIn(code, (404, 503)); self.assertEqual(f.counts["local"], 0)
            if code == 503:
                self.assertTrue("No GPU in the fleet can run" in body or "fleet busy" in body, body)
            # a client pinning num_ctx must not bring the request back to the disabled local host either
            code, _, _ = f.call("/v1/chat/completions", {"model": MODEL, "max_tokens": 3, "options": {"num_ctx": 16384},
                                                           "messages": [{"role": "user", "content": "hi"}]})
            self.assertIn(code, (404, 503)); self.assertEqual(f.counts["local"], 0)
            # enabling it again applies without a restart
            self.write(_cfg({"selfhost": {"enable": ["*"], "disable": []}}))
            time.sleep(1)
            code, _, body = f.chat()
            self.assertEqual(code, 200); self.assertIn("LOCAL-OK", body)
        finally:
            f.close()


class _FrontNoYield(_BaseFront):
    """Test_yield_exempt_zed.Front, but the host is not yielded and the env carries FLEET_HOST_MODELS."""

    def __init__(self, hm_path):
        import http.server  # noqa: F401  (kept for clarity: reuses the base fakes)
        from test_yield_exempt_zed import _free, _fake
        self.front, self.local, self.peer = _free(), _free(), _free()
        self.counts = {"local": 0, "peer": 0}
        self.tmp = tempfile.mkdtemp()
        state_dir = os.path.join(self.tmp, "state")
        os.makedirs(state_dir)
        with open(os.path.join(state_dir, "settings_wizard.json"), "w") as fh:
            json.dump({"memory_guard_percent": 99}, fh)
        hosts = [{"name": "selfhost", "url": f"http://127.0.0.1:{self.front}"},
                 {"name": "peer", "url": f"http://127.0.0.2:{self.peer}"}]
        hf = os.path.join(self.tmp, "hosts.json")
        with open(hf, "w") as fh:
            json.dump(hosts, fh)
        self.srv = [_fake("127.0.0.1", self.local, "local", self.counts), _fake("127.0.0.2", self.peer, "peer", self.counts)]
        env = {**os.environ, "OLLAMA_UPSTREAM": f"http://127.0.0.1:{self.local}", "ENABLE_GPU_ROUTE": "1",
               "FLEET_SELF_NAME": "selfhost", "FLEET_HOSTS_FILE": hf, "JEV_PORT": str(self.front), "JEV_HOST": "127.0.0.1",
               "JEV_EVENT_DB": os.path.join(self.tmp, "e.db"), "GPU_POLL_INTERVAL": "1", "JEV_V1_MAX_WAIT": "4",
               "JEV_QUEUE_MAX_WAIT": "4", "FLEET_MAX_NUM_CTX": "8192", "FLEET_HOST_MODELS": hm_path,
               "FLEET_STATE_DIR": state_dir}
        self.proc = subprocess.Popen([sys.executable, os.path.join(HERE, "ollama_front.py")], cwd=HERE, env=env,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(60):
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{self.front}/health", timeout=1); break
            except Exception:
                time.sleep(0.5)
        time.sleep(3)


if __name__ == "__main__":
    unittest.main()
