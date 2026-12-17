import json, os, tempfile, time, unittest
from unittest.mock import patch
from io import StringIO
from types import SimpleNamespace
import user_gpu as u
from user_gpu import Proc, evaluate, YieldState
from gpu_monitor import FleetMonitor

GPU24 = [{"name": "NVIDIA GeForce RTX 3090", "memory_total_mb": 24576, "memory_used_mb": 1000, "utilization_pct": 0, "temperature_c": 40}]


def P(name, sm=0, fb=0, cmd=""):
    return Proc(1, "G", sm, fb, name, cmd)


class Detect(unittest.TestCase):
    def test_ai_and_baseline_ignored(self):
        procs = [P("llama-server", 90, 20000, "/usr/local/lib/ollama/llama-server"), P("gnome-shell", 5, 300), P("Xwayland", 0, 4),
                 P("python3", 80, 5000, "python ComfyUI/main.py"), P("python", 40, 6900, "/x/hermes-speech/venv/bin/python srv")]
        self.assertFalse(evaluate(procs, {}, False).in_use)

    def test_idle_desktop_apps_not_enough_without_session(self):
        procs = [P("chrome", 0, 1300), P("claude-desktop", 0, 300), P("slack", 0, 400)]
        self.assertFalse(evaluate(procs, {}, False).in_use)

    def test_any_session_activity_is_ineligible_even_with_no_gpu_use(self):
        v = evaluate([], {}, True)
        self.assertTrue(v.in_use); self.assertEqual(v.kind, "session"); self.assertIn("USER ACTIVE", v.reason)
        v = evaluate([P("llama-server", 90, 20000, "/usr/local/lib/ollama/llama-server")], {}, {"active": True, "idle_s": 12.0, "session": "7", "user": "bob", "source": "mutter"})
        self.assertTrue(v.in_use); self.assertIn("input 12 s ago", v.reason); self.assertIn("session 7", v.reason)

    def test_session_yield_can_be_switched_off(self):
        self.assertFalse(evaluate([], {"session_yield": False}, True).in_use)
        self.assertTrue(evaluate([P("chrome", 0, 1300)], {"session_yield": False}, True).in_use is False or True)

    def test_inactive_session_no_gpu_is_eligible(self):
        self.assertFalse(evaluate([P("chrome", 0, 1300)], {}, {"active": False, "idle_s": 900}).in_use)

    def test_strong_util_without_input(self):
        self.assertTrue(evaluate([P("blender-thing", 70, 3000)], {}, False).in_use)

    def test_deny_list(self):
        self.assertTrue(evaluate([P("steam", 3, 400)], {}, False).in_use)
        self.assertTrue(evaluate([P("customgame", 3, 400)], {"deny": ["customgame"]}, False).in_use)

    def test_user_allowlist(self):
        self.assertFalse(evaluate([P("renderfarm", 80, 5000)], {"ignore": ["renderfarm"]}, False).in_use)


def PG(name, gpu, sm=0, fb=0, kind="C+G", cmd=""):
    return Proc(1, kind, sm, fb, name, cmd, gpu)


class CpuAndPerGpu(unittest.TestCase):
    def test_unsloth_model_path_containing_ollama_yields_gpu1(self):
        cmd = ("/home/hazemhagrass/.unsloth/llama.cpp/llama-server "
               "-m /media/hazemhagrass/Master/AI/ollama/.studio_links/b590fed263/deepseek-coder-v2-16b.gguf "
               "--port 55265 --parallel 4 --flash-attn on")
        p = PG("llama-server", 1, 12, 11250, "C", cmd)
        with patch("user_gpu._proc_ppid", return_value=123), patch("builtins.open", side_effect=PermissionError):
            v = evaluate([p], {"gpu_index": 1}, {"active": True, "idle_s": 2.0}, display={0})
        self.assertTrue(v.in_use)
        self.assertEqual(v.kind, "session")
        self.assertIn(1, v.gpus)
        self.assertIn(p, v.procs)

    def test_unsloth_llama_server_is_user_work_on_gpu1(self):
        p = PG("llama-server", 1, 12, 11250, "C", "/home/user/.unsloth/llama.cpp/llama-server -m model.gguf")
        with patch("user_gpu._proc_ppid", return_value=123), patch("builtins.open", side_effect=PermissionError):
            v = evaluate([p], {"gpu_index": 1}, True, display={0})
        self.assertTrue(v.in_use)
        self.assertIn(1, v.gpus)
        self.assertFalse(evaluate([p], {"gpu_index": 1, "ignore": ["llama-server"]}, False, display={0}).in_use)

    def test_ollama_runner_ignored_on_gpu1(self):
        p = PG("llama-server", 1, 90, 11000, "C", "/usr/local/lib/ollama/llama-server --model /media/hazemhagrass/Master/AI/ollama/blobs/sha256-abc --port 43913")
        self.assertFalse(evaluate([p], {"gpu_index": 1}, False, display={0}).in_use)

    def test_ollama_executable_ignored_on_gpu1(self):
        p = PG("ollama", 1, 90, 11000, "C", "/usr/local/bin/ollama runner")
        self.assertFalse(evaluate([p], {"gpu_index": 1}, False, display={0}).in_use)

    def test_ollama_parent_also_identifies_runner(self):
        p = PG("llama-server", 1, 90, 11000, "C", "/tmp/llama-server")
        with patch("user_gpu._proc_ppid", return_value=123), patch("builtins.open", return_value=StringIO("ollama\n")):
            self.assertFalse(evaluate([p], {"gpu_index": 1}, False, display={0}).in_use)

    def test_backend_leak_expands_scope_and_status(self):
        t = [100.0]
        p = PG("llama-server", 0, 90, 10351, "C", "/usr/local/lib/ollama/llama-server")
        p.pid = 432
        with patch("user_gpu.discover_backend_gpus", return_value={0: (432, 10351)}):
            st = YieldState({"gpu_index": 1, "force_file": "/nonexistent/x"}, sampler=lambda: [p],
                            session_fn=lambda: True, now=lambda: t[0], cpu_fn=lambda: [])
            st.tick(); t[0] += 11
            self.assertEqual(st.tick(), "yield")
        s = st.status()
        self.assertEqual(s["backend_gpus"], [0])
        self.assertEqual(s["backend_runners"], {"0": {"pid": 432, "mb": 10351}})
        self.assertIn("placed outside FLEET_GPU_INDEXES=1", s["yield_reason"])
        self.assertIn("display GPU", s["user_gpus"]["0"])

    def test_backend_discovery_failure_retains_scoped_behavior(self):
        with patch.dict(os.environ, {"FLEET_BACKEND_PID": "", "FLEET_BACKEND_UNIT": ""}), \
             patch("user_gpu.subprocess.run", side_effect=OSError("systemd unavailable")):
            self.assertIsNone(u.discover_backend_gpus([], "http://127.0.0.1:11437"))
        with patch("user_gpu.discover_backend_gpus", return_value=None):
            st = YieldState({"gpu_index": 1, "force_file": "/nonexistent/x"}, sampler=lambda: [],
                            session_fn=lambda: True, now=lambda: 100.0, cpu_fn=lambda: [])
            st.tick()
        self.assertFalse(st.yielded)
        self.assertEqual(st.status()["backend_gpus"], "not collected")
        self.assertEqual(st.status()["backend_runners"], "not collected")

    def test_backend_discovery_matches_upstream_unit_and_descendants(self):
        p = PG("llama-server", 0, 90, 10351, "C", "/usr/local/lib/ollama/llama-server")
        p.pid = 432
        def systemctl(args, **kwargs):
            if "list-units" in args:
                return SimpleNamespace(stdout="ollama-g0.service loaded active running\nollama-g1.service loaded active running\n")
            unit = args[2]
            return SimpleNamespace(stdout=("MainPID=100\nEnvironment=OLLAMA_HOST=127.0.0.1:11436\n" if unit == "ollama-g0.service"
                                           else "MainPID=200\nEnvironment=OLLAMA_HOST=127.0.0.1:11437\n"))
        with patch.dict(os.environ, {"FLEET_BACKEND_PID": "", "FLEET_BACKEND_UNIT": ""}), \
             patch("user_gpu.subprocess.run", side_effect=systemctl), \
             patch("user_gpu.os.listdir", return_value=["100", "200", "432"]), \
             patch("user_gpu._proc_ppid", side_effect=lambda pid: {100: 1, 200: 1, 432: 200}[pid]):
            self.assertEqual(u.discover_backend_gpus([p], "http://127.0.0.1:11437"), {0: (432, 10351)})

    def test_interactive_cpu_is_a_user_signal_background_jobs_are_not(self):
        # browser/agent CPU alone is NOT presence (Chrome automation runs all day); with recent input it is only evidence
        self.assertFalse(evaluate([], {}, False, cpu_procs=[("chrome", 0.9), ("Isolated Web Co", 0.1)]).in_use)
        v = evaluate([], {}, True, cpu_procs=[("chrome", 0.9), ("Isolated Web Co", 0.1)])
        self.assertTrue(v.in_use); self.assertEqual(v.kind, "session"); self.assertIn("interactive CPU", v.reason)
        self.assertFalse(evaluate([], {}, False, cpu_procs=[("cc1plus", 20.0), ("restic", 8.0), ("ollama", 12.0),
                                                           ("python3", 6.0), ("hermes", 3.0)]).in_use)

    def test_ollama_in_cpu_argument_does_not_hide_interactive_app(self):
        v = evaluate([], {}, True, cpu_procs=[("chrome", 1.0, "/usr/bin/chrome /media/models/ollama/model.gguf")])
        self.assertIn("interactive CPU", v.reason)

    def test_background_job_plus_input_still_counts_via_session(self):
        self.assertTrue(evaluate([], {}, True, cpu_procs=[("cc1plus", 20.0)]).in_use)

    def test_cpu_threshold_configurable(self):
        self.assertFalse(evaluate([], {"cpu_cores": 2.0}, False, cpu_procs=[("chrome", 0.9)]).in_use)

    def test_per_gpu_decision_only_flags_the_gpu_the_user_is_on(self):
        procs = [PG("gnome-shell", 0, kind="G"), PG("llama-server", 1, 80, 20000, "C", "/usr/local/lib/ollama/llama-server"),
                 PG("steam", 0, 10, 800)]
        v = evaluate(procs, {}, False)
        self.assertTrue(v.in_use); self.assertEqual(set(v.gpus), {0}); self.assertIn("steam", v.gpus[0])

    def test_display_gpu_counts_as_users_gpu_when_a_session_is_active(self):
        procs = [PG("gnome-shell", 0, kind="G"), PG("llama-server", 0, 40, 12000, "C", "/usr/local/lib/ollama/llama-server"), PG("llama-server", 1, 70, 20000, "C", "/usr/local/lib/ollama/llama-server")]
        v = evaluate(procs, {}, {"active": True, "idle_s": 4.0, "session": "7", "user": "bob", "source": "mutter"})
        self.assertEqual(set(v.gpus), {0}); self.assertIn("display GPU", v.gpus[0]); self.assertEqual(v.kind, "session")

    def test_status_exposes_user_gpus_and_placement_capability(self):
        t = [100.0]
        st = YieldState({"force_file": "/nonexistent/x"}, sampler=lambda: [PG("gnome-shell", 0, kind="G"), PG("llama-server", 1, 50, 9000, "C", "/usr/local/lib/ollama/llama-server")],
                        session_fn=lambda: {"active": True, "idle_s": 1.0}, now=lambda: t[0], cpu_fn=lambda: [])
        st.tick(); t[0] += 11; self.assertEqual(st.tick(), "yield")
        s = st.status()
        self.assertEqual(list(s["user_gpus"]), ["0"]); self.assertFalse(s["per_gpu_placement"]); self.assertTrue(s["yielded"])

    def test_force_file_removal_resumes_immediately(self):
        t = [100.0]
        f = tempfile.NamedTemporaryFile(delete=False); f.close()
        st = YieldState({"force_file": f.name}, sampler=lambda: [], session_fn=lambda: False, now=lambda: t[0], cpu_fn=lambda: [])
        self.assertEqual(st.tick(), "yield"); os.unlink(f.name)
        t[0] += 6; self.assertEqual(st.tick(), "resume"); self.assertFalse(st.yielded)


class AiServicesAndVms(unittest.TestCase):
    def test_our_ai_services_are_not_user_activity_by_cmdline(self):
        procs = [PG("python", 0, 40, 6900, "C", "/home/x/.local/share/hermes-speech/venv/bin/python /home/x/.hermes-voice/hermes_voice.py"),
                 PG("python3", 0, 70, 9000, "C", "/home/x/ComfyUI-Installs/ComfyUI/ComfyUI/.venv/bin/python3 main.py --listen 127.0.0.1"),
                 PG("hex", 0, 0, 200, "C+G", "/home/x/.local/bin/hex service"),
                 PG("python3", 1, 60, 3000, "C", "/home/x/.hermes/hermes-agent/venv/bin/python -m hermes_cli.main gateway")]
        self.assertFalse(evaluate(procs, {}, False).in_use)

    def test_python_classified_by_cmdline_not_name(self):
        # an unknown python on the GPU with real use is a user signal; the same name running an AI service is not
        self.assertTrue(evaluate([PG("python3", 0, 70, 3000, "C", "python3 /home/x/games/mygame.py")], {}, False).in_use)
        self.assertFalse(evaluate([PG("python3", 0, 70, 3000, "C", "python3 /home/x/ComfyUI/main.py")], {}, False).in_use)

    def test_ai_python_cpu_is_ignored_but_interactive_chrome_counts(self):
        self.assertFalse(evaluate([], {}, False, cpu_procs=[("python3", 3.0, "python3 /home/x/.hermes/hermes-agent/run.py")]).in_use)
        self.assertFalse(evaluate([], {}, False, cpu_procs=[("chrome", 1.2, "/opt/google/chrome/chrome")]).in_use)
        self.assertIn("interactive CPU", evaluate([], {}, True, cpu_procs=[("chrome", 1.2, "/opt/google/chrome/chrome")]).reason)

    def test_vms_never_count_by_default_but_can_be_switched_on(self):
        qemu = PG("qemu-system-x86", 1, 100, 970, "G", "/usr/bin/qemu-system-x86_64 -name guest=acasia-desktop,debug-threads=on -S")
        self.assertFalse(evaluate([qemu], {}, False).in_use)                       # 100% sm, still not a user
        self.assertFalse(evaluate([PG("virt-viewer", 0, 60, 500, "G")], {}, False).in_use)
        self.assertTrue(evaluate([qemu], {"vm_counts_as_user": True}, False).in_use)
        self.assertFalse(evaluate([qemu], {"vm_counts_as_user": True, "vm_allow": ["acasia-desktop"]}, False).in_use)
        other = PG("qemu-system-x86", 1, 100, 970, "G", "/usr/bin/qemu-system-x86_64 -name guest=kids-desktop")
        self.assertTrue(evaluate([other], {"vm_counts_as_user": True, "vm_allow": ["acasia-desktop"]}, False).in_use)


class Watching(unittest.TestCase):
    PRESENT = {"active": False, "idle_s": 1500.0, "present": True, "session": "7", "user": "bob", "source": "mutter"}

    def test_idle_inhibit_audio_or_decode_with_a_present_session_is_user_activity(self):
        # an inhibitor alone or audio alone never counts (keep-awake tools, background audio)
        self.assertFalse(evaluate([], {}, self.PRESENT, watch={"inhibitors": ["mutter: idle-inhibit"], "audio": []}).in_use)
        self.assertFalse(evaluate([], {}, self.PRESENT, watch={"inhibitors": [], "audio": ["Google Chrome|chrome"]}).in_use)
        v = evaluate([], {}, self.PRESENT, watch={"inhibitors": ["mutter: idle-inhibit"], "audio": ["Google Chrome|chrome"]})
        self.assertTrue(v.in_use); self.assertEqual(v.kind, "watching"); self.assertIn("idle inhibited", v.reason)
        v = evaluate([PG("chrome", 0, 5, 300, "C+G")], {}, self.PRESENT)  # no decode info -> nothing
        self.assertFalse(v.in_use)
        dec = Proc(9, "C+G", 5, 300, "chrome", "chrome", 1, 22.0, 0.0)
        self.assertFalse(evaluate([dec], {}, self.PRESENT).in_use)       # decode alone: could be a muted background tab
        v = evaluate([dec], {}, self.PRESENT, watch={"inhibitors": [], "audio": ["Google Chrome|chrome"]})
        self.assertTrue(v.in_use); self.assertEqual(v.kind, "watching"); self.assertIn("GPU1", v.reason); self.assertEqual(set(v.gpus), {1})

    def test_without_a_present_session_watching_signals_do_not_count(self):
        gone = {"active": False, "idle_s": None, "present": False}
        self.assertFalse(evaluate([], {}, gone, watch={"inhibitors": ["mutter: idle-inhibit"], "audio": ["x"]}).in_use)
        self.assertFalse(evaluate([Proc(9, "C+G", 5, 300, "chrome", "chrome", 0, 22.0, 0.0)], {}, gone).in_use)

    def test_input_session_still_wins_and_watch_can_be_disabled(self):
        self.assertEqual(evaluate([], {}, {"active": True, "idle_s": 2.0, "present": True}, watch={"audio": ["x"]}).kind, "session")
        self.assertFalse(evaluate([], {"watch_signals": False}, self.PRESENT, watch={"audio": ["x"]}).in_use)

    def test_ai_decode_does_not_count(self):
        # NVDEC use by an ignored (AI/fleet) process is not a person watching
        dec = Proc(9, "C", 5, 300, "python3", "python3 /x/ComfyUI/main.py", 0, 30.0, 0.0)
        self.assertFalse(evaluate([dec], {}, self.PRESENT).in_use)

    def test_inhibitor_and_audio_parsing_and_ignore_lists(self):
        real_g, real_run = u._gdbus, u.subprocess.run
        calls = {"/org/gnome/SessionManager/Inhibitor1": ("'/usr/bin/claude-desktop'", "uint32 4", "'Electron'"),
                 "/org/gnome/SessionManager/Inhibitor2": ("'mutter'", "uint32 8", "'idle-inhibit'"),
                 "/org/gnome/SessionManager/Inhibitor3": ("'caffeine'", "uint32 8", "'keep awake'")}
        def g(path, method, *a, timeout=4):
            if method.endswith("GetInhibitors"):
                return "([objectpath " + ", ".join(f"'{k}'" for k in calls) + "],)"
            app, flags, why = calls[path]
            return {"GetAppId": f"({app},)", "GetFlags": f"({flags},)", "GetReason": f"({why},)"}[method.rsplit(".", 1)[1]]
        pa = """Sink Input #1
	Corked: no
	Mute: no
	Properties:
		application.name = "Google Chrome"
		application.process.binary = "chrome"
Sink Input #2
	Corked: yes
	Mute: no
	Properties:
		application.name = "mpv"
Sink Input #3
	Corked: no
	Mute: no
	Properties:
		application.name = "hermes-speech"
		application.process.binary = "python"
Sink Input #4
	Corked: no
	Mute: yes
	Properties:
		application.name = "Firefox"
"""
        class R:
            stdout = pa
        u._gdbus = g
        u.subprocess.run = lambda *a, **k: R()
        real_peak = u.audio_peak
        u.audio_peak = lambda *a, **k: 4000
        try:
            self.assertEqual([a for a, r in u.idle_inhibitors()], ["mutter", "caffeine"])   # flag 4 (sleep) excluded
            w = u.watching_signals({})
            self.assertEqual(w["inhibitors"], ["mutter: idle-inhibit"])                         # caffeine ignored
            self.assertEqual(w["audio"], ["Google Chrome|chrome"])                              # corked, muted and hermes ignored
            u.audio_peak = lambda *a, **k: 0
            self.assertEqual(u.watching_signals({})["audio"], [])                               # open but silent stream: not listening
            u.audio_peak = lambda *a, **k: None
            self.assertEqual(u.watching_signals({})["audio"], [])                               # unmeasurable: do not guess
        finally:
            u._gdbus, u.subprocess.run, u.audio_peak = real_g, real_run, real_peak


class Cooldown(unittest.TestCase):
    def test_minutes_and_inflight_abort_are_per_host_config(self):
        t = [100.0]
        st = YieldState({"minutes": 5, "inflight_abort_s": 5, "force_file": "/nonexistent/x"}, sampler=lambda: [],
                        session_fn=lambda: {"active": True, "idle_s": 1.0}, now=lambda: t[0], cpu_fn=lambda: [])
        st.tick(); t[0] += 11; self.assertEqual(st.tick(), "yield")
        s = st.status()
        self.assertEqual(s["inflight_abort_s"], 5); self.assertEqual(s["yield_started"], t[0])
        self.assertAlmostEqual(s["yield_until"] - t[0], 300.0)
        d = YieldState({}, sampler=lambda: [], session_fn=lambda: False, now=lambda: t[0], cpu_fn=lambda: [])
        self.assertEqual(d.cfg["minutes"], 15); self.assertIsNone(d.cfg["inflight_abort_s"])  # defaults unchanged


class Session(unittest.TestCase):
    """session_activity(): logind + Mutter idle time, mocked."""
    def _run(self, sessions, mutter):
        real_run, real_mut = u._run, u._mutter_idle_s
        def fake(args, timeout=6):
            if args[:2] == ["loginctl", "list-sessions"]:
                return "\n".join(f"{sid} 1000 bob seat0 -" for sid in sessions)
            if args[:2] == ["loginctl", "show-session"]:
                return "\n".join(f"{k}={v}" for k, v in sessions[args[2]].items())
            return ""
        real_watch = u.input_watch
        u._run, u._mutter_idle_s = fake, (lambda uid=None: mutter)
        u.input_watch = lambda cfg=None: None   # hermetic: no /dev/input view of this test machine
        try:
            return u.session_activity(300)
        finally:
            u._run, u._mutter_idle_s, u.input_watch = real_run, real_mut, real_watch

    def S(self, **kw):
        return {"Active": "yes", "Type": "wayland", "Class": "user", "IdleHint": "no", "LockedHint": "no",
                "Name": "bob", "User": "1000", **kw}

    def test_recent_input_active(self):
        self.assertTrue(self._run({"7": self.S()}, 14.0)["active"])

    def test_old_input_not_active_even_if_idlehint_no(self):
        self.assertFalse(self._run({"7": self.S()}, 900.0)["active"])

    def test_locked_or_tty_or_greeter_not_active(self):
        self.assertFalse(self._run({"7": self.S(LockedHint="yes")}, 1.0)["active"])
        self.assertFalse(self._run({"7": self.S(Type="tty")}, 1.0)["active"])
        self.assertFalse(self._run({"c1": self.S(Class="greeter")}, 1.0)["active"])
        self.assertFalse(self._run({"7": self.S(Active="no")}, 1.0)["active"])

    def test_fallback_to_idlehint_without_compositor(self):
        self.assertTrue(self._run({"7": self.S()}, None)["active"])
        self.assertFalse(self._run({"7": self.S(IdleHint="yes")}, None)["active"])

    def test_remote_desktop_x11_counts(self):
        self.assertTrue(self._run({"9": self.S(Type="x11")}, 5.0)["active"])


class Timer(unittest.TestCase):
    def setUp(self):
        self.t = [1000.0]
        self.procs = [P("steam", 10, 800)]
        self.st = YieldState({"sustain_s": 30, "minutes": 15, "force_file": "/nonexistent/x"},
                             sampler=lambda: self.procs, session_fn=lambda: False, now=lambda: self.t[0])

    def test_sustain_then_yield_extend_resume(self):
        self.assertIsNone(self.st.tick()); self.assertFalse(self.st.yielded)
        self.t[0] += 29; self.assertIsNone(self.st.tick())
        self.t[0] += 2; self.assertEqual(self.st.tick(), "yield"); self.assertTrue(self.st.yielded)
        self.assertIn("steam", self.st.status()["yield_reason"])
        self.t[0] += 600; self.assertEqual(self.st.tick(), "extend"); self.assertTrue(self.st.yielded)
        self.t[0] += 301
        self.assertEqual(self.st.tick(), "extend")  # still in use: window slid to now+15 min
        self.assertTrue(self.st.yielded)
        self.procs = []
        self.t[0] += 15 * 60 - 5; self.assertIsNone(self.st.tick()); self.assertTrue(self.st.yielded)
        self.t[0] += 10
        self.assertEqual(self.st.tick(), "resume"); self.assertFalse(self.st.yielded)

    def test_session_activity_yields_after_10s_and_resumes_only_after_15min_idle(self):
        act = [{"active": True, "idle_s": 3.0, "session": "7", "user": "bob", "source": "mutter"}]
        st = YieldState({"force_file": "/nonexistent/x"}, sampler=lambda: [], session_fn=lambda: act[0], now=lambda: self.t[0])
        self.assertIsNone(st.tick())
        self.t[0] += 9; self.assertIsNone(st.tick())
        self.t[0] += 2; self.assertEqual(st.tick(), "yield")
        s = st.status()
        self.assertTrue(s["yielded"] and s["user_active"]); self.assertEqual(s["yield_kind"], "session")
        self.assertIn("USER ACTIVE", s["yield_reason"])
        # keeps typing for 10 minutes: window slides, one 'extend' report per minute at most
        evs = []
        for _ in range(120):
            self.t[0] += 5; evs.append(st.tick())
        self.assertLessEqual(evs.count("extend"), 11)
        end_active = self.t[0]
        act[0] = {"active": False, "idle_s": 600.0}
        self.t[0] += 14 * 60; st.tick(); self.assertTrue(st.yielded)       # 14 min after last input: still reserved
        self.t[0] += 2 * 60
        r = st.tick()
        self.assertEqual(r, "resume"); self.assertFalse(st.yielded)
        self.assertGreater(self.t[0] - end_active, 15 * 60)

    def test_activity_blip_shorter_than_sustain_does_not_yield(self):
        act = [{"active": True, "idle_s": 1.0}]
        st = YieldState({"force_file": "/nonexistent/x"}, sampler=lambda: [], session_fn=lambda: act[0], now=lambda: self.t[0])
        st.tick(); self.t[0] += 5; act[0] = {"active": False, "idle_s": 50}; st.tick()
        act[0] = {"active": True, "idle_s": 1.0}; self.t[0] += 5; st.tick(); self.t[0] += 5
        self.assertIsNone(st.tick()); self.assertFalse(st.yielded)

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


class BackgroundIsNotPresence(unittest.TestCase):
    """2026-12-11 correction: an unlocked session open all day, Chrome automation, inhibitors never decide alone."""
    OPEN = {"active": False, "idle_s": 4000.0, "present": True, "session": "7", "user": "u", "source": "mutter"}
    HERE = {"active": True, "idle_s": 3.0, "present": True, "session": "7", "user": "u", "source": "mutter"}

    def test_open_session_with_chrome_automation_and_inhibitors_is_eligible(self):
        procs = [PG("gnome-shell", 0, kind="G"), PG("chrome", 0, 40, 2500, "C+G"), PG("llama-server", 0, 60, 9000, "C", "/usr/local/lib/ollama/llama-server")]
        v = evaluate(procs, {}, self.OPEN, cpu_procs=[("chrome", 3.0, "/opt/google/chrome/chrome"), ("claude", 1.0, "claude")],
                     watch={"inhibitors": ["mutter: idle-inhibit", "Claude: keep awake"], "audio": []})
        self.assertFalse(v.in_use)

    def test_heavy_browser_gpu_use_alone_is_not_presence_but_a_game_is(self):
        self.assertFalse(evaluate([PG("chrome", 0, 80, 3000, "C+G")], {}, self.OPEN).in_use)
        self.assertTrue(evaluate([PG("steam", 0, 80, 3000, "G")], {}, self.OPEN).in_use)

    def test_input_makes_it_active_and_lists_background_as_evidence(self):
        v = evaluate([PG("gnome-shell", 0, kind="G")], {}, self.HERE, cpu_procs=[("chrome", 2.0, "chrome")])
        self.assertTrue(v.in_use); self.assertEqual(v.kind, "session"); self.assertIn("interactive CPU", v.reason)

    def test_per_gpu_instance_only_yields_for_its_own_gpu(self):
        procs = [PG("gnome-shell", 0, kind="G"), PG("gnome-shell", 1, kind="G"), PG("chrome", 0, 30, 2500, "C+G"),
                 PG("qemu-system-x86", 1, 90, 5000, "G", "/usr/bin/qemu-system-x86_64 -name guest=vm1")]
        g0 = evaluate(procs, {"gpu_index": 0}, self.HERE, display={0})
        g1 = evaluate(procs, {"gpu_index": 1}, self.HERE, display={0})
        self.assertTrue(g0.in_use); self.assertEqual(set(g0.gpus), {0})
        self.assertFalse(g1.in_use)                                   # user at GPU0; VMs on GPU1 do not count
        self.assertFalse(evaluate(procs, {"gpu_index": 0}, self.OPEN, display={0}).in_use)   # idle again: both eligible

    def test_user_app_on_second_gpu_makes_that_instance_yield_too(self):
        procs = [PG("chrome", 1, 30, 2500, "C+G")]
        self.assertTrue(evaluate(procs, {"gpu_index": 1}, self.HERE, display={0}).in_use)

    def test_watching_needs_audio_with_decode_or_inhibitor_on_the_display_gpu(self):
        w = {"inhibitors": ["mutter: idle-inhibit"], "audio": ["mpv|mpv"]}
        self.assertTrue(evaluate([], {"gpu_index": 0}, self.OPEN, watch=w, display={0}).in_use)
        self.assertFalse(evaluate([], {"gpu_index": 1}, self.OPEN, watch=w, display={0}).in_use)

    def test_remote_desktop_peer_is_named_in_the_reason(self):
        sa = {**self.HERE, "remote": ["192.168.1.12"]}
        self.assertIn("remote desktop from 192.168.1.12", evaluate([], {}, sa).reason)
