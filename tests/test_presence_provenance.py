"""Input provenance for the user-activity yield (2026-12-14): only real human input counts.

Mutter's idle clock is reset by any input. On .11 the resets came from the user's RDP window on .12
(no /dev/input event at all) while the user worked on .12; ydotool-style automation also resets it.
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import user_gpu as u
from user_gpu import RemoteInput, YieldState, classify_input, evaluate


class FakeWatch:
    def __init__(self, physical=0.0, virtual=0.0):
        self.last = {"physical": physical, "virtual": virtual}
        self.last_name = {"physical": "USB keyboard", "virtual": "ydotoold virtual device"}
        self.ok = True


DEVICES = """I: Bus=0011 Vendor=0001 Product=0001 Version=ab83
N: Name="AT Translated Set 2 keyboard"
P: Phys=isa0060/serio0/input0
S: Sysfs=/devices/platform/i8042/serio0/input/input3
H: Handlers=sysrq kbd event3 leds

I: Bus=0019 Vendor=0000 Product=0001 Version=0000
N: Name="Power Button"
S: Sysfs=/devices/platform/PNP0C0C:00/input/input2
H: Handlers=kbd event2

I: Bus=0003 Vendor=1b1c Product=1b7f Version=0111
N: Name="Corsair Gaming Dongle"
S: Sysfs=/devices/pci0000:00/0000:00:14.0/usb1/1-3/1-3:1.0/0003:1B1C:1B7F.0004/input/input14
H: Handlers=mouse2 event14

I: Bus=0006 Vendor=2333 Product=6666 Version=0000
N: Name="ydotoold virtual device"
S: Sysfs=/devices/virtual/input/input37
H: Handlers=sysrq kbd mouse3 event37 leds

I: Bus=0000 Vendor=0000 Product=0000 Version=0000
N: Name="HDA NVidia HDMI/DP,pcm=3"
S: Sysfs=/devices/pci0000:00/0000:00:01.0/0000:01:00.1/sound/card0/input21
H: Handlers=event21
"""


class Devices(unittest.TestCase):
    def test_physical_and_virtual_devices_are_told_apart(self):
        got = u._input_devices(DEVICES)
        self.assertIn(("event3", "AT Translated Set 2 keyboard", "physical"), got)
        self.assertIn(("event14", "Corsair Gaming Dongle", "physical"), got)
        self.assertIn(("event37", "ydotoold virtual device", "virtual"), got)
        names = [g[1] for g in got]
        self.assertNotIn("Power Button", names)                 # system buttons are not a person
        self.assertNotIn("HDA NVidia HDMI/DP,pcm=3", names)     # jack sense, no kbd/mouse handler


class Classify(unittest.TestCase):
    NOW = 10_000.0
    CFG = {"idle_s": 300, "remote_idle_s": 120, "remote_min_events": 2, "remote_connect_grace_s": 10}

    def test_physical_input_is_local_presence(self):
        r = classify_input(4.0, [], self.CFG, now=self.NOW, watch=FakeWatch(physical=self.NOW - 4.0), tracker=RemoteInput())
        self.assertTrue(r["active"]); self.assertEqual(r["signal"], "local")
        self.assertAlmostEqual(r["age_s"], 4.0)

    def test_ydotool_input_is_ignored(self):
        r = classify_input(3.0, [], self.CFG, now=self.NOW,
                           watch=FakeWatch(physical=self.NOW - 5000, virtual=self.NOW - 3.0), tracker=RemoteInput())
        self.assertFalse(r["active"]); self.assertEqual(r["signal"], "synthetic")
        self.assertIn("ydotoold", r["detail"])

    def test_non_physical_input_without_a_remote_client_is_automation(self):
        r = classify_input(3.0, [], self.CFG, now=self.NOW, watch=FakeWatch(physical=self.NOW - 5000), tracker=RemoteInput())
        self.assertFalse(r["active"]); self.assertEqual(r["signal"], "synthetic")

    def test_single_remote_poke_is_not_presence_but_a_burst_is(self):
        tr, w, peers = RemoteInput(), FakeWatch(physical=self.NOW - 5000), ["192.168.1.12"]
        tr.peers = {"192.168.1.12": self.NOW - 3600}       # connected an hour ago
        r = classify_input(2.0, peers, self.CFG, now=self.NOW, watch=w, tracker=tr)
        self.assertFalse(r["active"]); self.assertEqual(r["signal"], "remote")
        self.assertIn("connected but idle", r["detail"])
        r = classify_input(1.0, peers, self.CFG, now=self.NOW + 5, watch=w, tracker=tr)
        self.assertTrue(r["active"]); self.assertIn("192.168.1.12", r["detail"])

    def test_connected_but_idle_remote_session_is_not_present(self):
        tr, w, peers = RemoteInput(), FakeWatch(physical=self.NOW - 5000), ["192.168.1.12"]
        tr.peers = {"192.168.1.12": self.NOW - 3600}
        classify_input(2.0, peers, self.CFG, now=self.NOW, watch=w, tracker=tr)
        classify_input(1.0, peers, self.CFG, now=self.NOW + 5, watch=w, tracker=tr)
        # nothing touched for 2 minutes: the same last input, now 125 s old
        r = classify_input(125.0, peers, self.CFG, now=self.NOW + 129, watch=w, tracker=tr)
        self.assertFalse(r["active"])

    def test_input_right_after_a_client_connects_is_handshake(self):
        tr, w, peers = RemoteInput(), FakeWatch(physical=self.NOW - 5000), ["192.168.1.12"]
        r1 = classify_input(0.5, peers, self.CFG, now=self.NOW, watch=w, tracker=tr)      # connect seen now
        r2 = classify_input(0.5, peers, self.CFG, now=self.NOW + 3, watch=w, tracker=tr)  # sync input 3 s later
        self.assertFalse(r1["active"] or r2["active"])

    def test_older_physical_input_still_counts_when_newer_input_is_remote(self):
        tr = RemoteInput(); tr.peers = {"192.168.1.12": self.NOW - 3600}
        r = classify_input(2.0, ["192.168.1.12"], self.CFG, now=self.NOW, watch=FakeWatch(physical=self.NOW - 60), tracker=tr)
        self.assertTrue(r["active"]); self.assertEqual(r["signal"], "local")

    def test_without_evdev_remote_still_needs_a_burst(self):
        tr = RemoteInput(); tr.peers = {"10.0.0.2": self.NOW - 3600}
        self.assertFalse(classify_input(2.0, ["10.0.0.2"], self.CFG, now=self.NOW, watch=None, tracker=tr)["active"])
        self.assertTrue(classify_input(1.0, ["10.0.0.2"], self.CFG, now=self.NOW + 6, watch=None, tracker=tr)["active"])
        self.assertTrue(classify_input(9.0, [], self.CFG, now=self.NOW, watch=None, tracker=RemoteInput())["active"])


class Tail(unittest.TestCase):
    def test_yield_ends_minutes_after_the_last_real_input_and_reason_ages_live(self):
        t = [1000.0]
        last_in = [995.0]
        def sess():
            age = t[0] - last_in[0]
            return {"active": age < 300, "idle_s": age, "present": True, "session": "7", "user": "bob",
                    "source": "mutter", "signal": "remote", "input_ts": last_in[0],
                    "detail": "remote desktop input from 192.168.1.12 (3 input(s) in 120 s, needs 2)"}
        st = YieldState({"minutes": 10, "force_file": "/nonexistent/x"}, sampler=lambda: [], session_fn=sess,
                        now=lambda: t[0], cpu_fn=lambda: [], watch_fn=lambda: {})
        st.tick(); t[0] += 11; self.assertEqual(st.tick(), "yield")
        self.assertAlmostEqual(st.until, 995.0 + 600)        # 10 min after the input, not after it was seen
        s = st.status()
        self.assertEqual(s["presence"]["signal"], "remote")
        self.assertIn("last input 16 s ago", s["yield_reason"])
        t[0] += 100
        self.assertIn("last input 116 s ago", st.status()["yield_reason"])   # not frozen at the yield moment
        t[0] = 995.0 + 600 + 1
        self.assertEqual(st.tick(), "resume")

    def test_gpu_kinds_still_slide_from_now(self):
        t = [1000.0]
        st = YieldState({"sustain_s": 0, "minutes": 5, "force_file": "/nonexistent/x"},
                        sampler=lambda: [u.Proc(1, "C", 10, 800, "steam")], session_fn=lambda: False,
                        now=lambda: t[0], cpu_fn=lambda: [])
        self.assertEqual(st.tick(), "yield"); self.assertAlmostEqual(st.until, 1300.0)


class Evaluate(unittest.TestCase):
    def test_session_verdict_carries_presence_evidence(self):
        v = evaluate([], {}, {"active": True, "idle_s": 3.0, "present": True, "session": "7", "user": "bob",
                              "source": "mutter", "signal": "local", "input_ts": 997.0,
                              "detail": "keyboard/mouse at the machine (USB keyboard)"})
        self.assertTrue(v.in_use); self.assertEqual(v.input_ts, 997.0)
        self.assertEqual(v.presence["signal"], "local")
        self.assertIn("keyboard/mouse at the machine", v.reason)


if __name__ == "__main__":
    unittest.main()
