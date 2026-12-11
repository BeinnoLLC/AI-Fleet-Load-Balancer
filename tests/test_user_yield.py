import json, os, tempfile, time, unittest
import user_gpu as u
from user_gpu import Proc, evaluate, YieldState
from gpu_monitor import FleetMonitor

GPU24 = [{"name": "NVIDIA GeForce RTX 3090", "memory_total_mb": 24576, "memory_used_mb": 1000, "utilization_pct": 0, "temperature_c": 40}]


def P(name, sm=0, fb=0, cmd=""):
    return Proc(1, "G", sm, fb, name, cmd)


class Detect(unittest.TestCase):
    def test_ai_and_baseline_ignored(self):
        procs = [P("llama-server", 90, 20000), P("gnome-shell", 5, 300), P("Xwayland", 0, 4),
                 P("python3", 80, 5000, "python ComfyUI/main.py"), P("python", 40, 6900, "/x/hermes-speech/venv/bin/python srv")]
        self.assertFalse(evaluate(procs, {}, True).in_use)

    def test_idle_desktop_apps_not_enough_without_session(self):
        procs = [P("chrome", 0, 1300), P("claude-desktop", 0, 300), P("slack", 0, 400)]
        self.assertFalse(evaluate(procs, {}, False).in_use)

    def test_active_session_with_vram_or_util(self):
        self.assertTrue(evaluate([P("chrome", 0, 1300), P("slack", 0, 400)], {}, True).in_use)
        self.assertTrue(evaluate([P("firefox", 20, 200)], {}, True).in_use)
        self.assertFalse(evaluate([P("firefox", 2, 200)], {}, True).in_use)

    def test_strong_util_without_input(self):
        self.assertTrue(evaluate([P("blender-thing", 70, 3000)], {}, False).in_use)

    def test_deny_list(self):
        self.assertTrue(evaluate([P("steam", 3, 400)], {}, False).in_use)
        self.assertTrue(evaluate([P("customgame", 3, 400)], {"deny": ["customgame"]}, False).in_use)

    def test_user_allowlist(self):
        self.assertFalse(evaluate([P("renderfarm", 80, 5000)], {"ignore": ["renderfarm"]}, True).in_use)


class Timer(unittest.TestCase):
    def setUp(self):
        self.t = [1000.0]
        self.procs = [P("steam", 10, 800)]
        self.st = YieldState({"sustain_s": 30, "minutes": 15, "force_file": "/nonexistent/x"},
                             sampler=lambda: self.procs, session_fn=lambda: True, now=lambda: self.t[0])

    def test_sustain_then_yield_extend_resume(self):
        self.assertIsNone(self.st.tick()); self.assertFalse(self.st.yielded)
        self.t[0] += 29; self.assertIsNone(self.st.tick())
        self.t[0] += 2; self.assertEqual(self.st.tick(), "yield"); self.assertTrue(self.st.yielded)
        self.assertIn("steam", self.st.status()["yield_reason"])
        self.t[0] += 600; self.assertIsNone(self.st.tick()); self.assertTrue(self.st.yielded)
        self.t[0] += 301; self.assertFalse(self.st.yielded)
        self.assertEqual(self.st.tick(), "extend")  # still in use -> another 15 min
        self.assertTrue(self.st.yielded)
        self.procs = []
        self.t[0] += 15 * 60 + 1
        self.assertEqual(self.st.tick(), "resume"); self.assertFalse(self.st.yielded)

    def test_blip_does_not_yield(self):
        self.st.tick(); self.t[0] += 20; self.procs = []; self.st.tick()
        self.procs = [P("steam", 10, 800)]; self.t[0] += 20; self.st.tick(); self.t[0] += 20
        self.assertIsNone(self.st.tick()); self.assertFalse(self.st.yielded)

    def test_disabled(self):
        st = YieldState({"enabled": False}, sampler=lambda: self.procs, session_fn=lambda: True, now=lambda: self.t[0])
        self.t[0] += 999
        self.assertIsNone(st.tick()); self.assertFalse(st.yielded)

    def test_force_file(self):
        f = tempfile.NamedTemporaryFile(delete=False); f.close()
        st = YieldState({"sustain_s": 0, "force_file": f.name}, sampler=lambda: [], session_fn=lambda: False, now=lambda: self.t[0])
        self.assertEqual(st.tick(), "yield"); os.unlink(f.name)


class Routing(unittest.TestCase):
    def test_yielded_host_not_picked_and_none_when_all_yielded(self):
        hosts = [{"name": "a", "url": "http://a:11434"}, {"name": "b", "url": "http://b:11434"}]
        tmp = tempfile.NamedTemporaryFile("w", delete=False, suffix=".json"); json.dump(hosts, tmp); tmp.close()
        m = FleetMonitor(hosts_file=tmp.name, self_name="a")
        now = time.time()
        for h in hosts:
            m.state[h["name"]] = {"url": h["url"], "gpus": GPU24, "ts": now, "reachable": True,
                                  "is_self": h["name"] == "a", "models": None}
            m.serve_probe[h["url"]] = (now, True)
        m.state["a"].update(yielded=True, yield_until=now + 600, yield_reason="steam")
        for _ in range(5):
            self.assertEqual(m.pick_host(), "http://b:11434")
        snap = {h["name"]: h for h in m.snapshot()}
        self.assertTrue(snap["a"]["yielded"]); self.assertEqual(snap["a"]["yield_reason"], "steam")
        self.assertFalse(snap["b"]["yielded"])
        m.state["b"].update(yielded=True, yield_until=now + 600)
        self.assertIsNone(m.pick_host())
        m.state["a"]["yield_until"] = now - 1  # window over -> routable again
        self.assertEqual(m.pick_host(), "http://a:11434")
        os.unlink(tmp.name)


if __name__ == "__main__":
    unittest.main()
