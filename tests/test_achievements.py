"""Achievements: measured awards with minimum sample counts and an honest no-data state."""
import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import achievements  # noqa: E402
from dashboard_page import DASHBOARD_HTML  # noqa: E402
from event_log import EventLog  # noqa: E402

A, B = "http://10.0.0.1:11434", "http://10.0.0.2:11434"


class Achievements(unittest.TestCase):
    def setUp(self):
        self.db = os.path.join(tempfile.mkdtemp(), "events.db")
        log = EventLog(self.db)
        self.conn = log._conn
        self.now = time.time()
        self.log = log

    def add(self, kind, model, up, status=None, why="", path="/v1/chat/completions", age=60):
        cur = self.conn.execute("INSERT INTO events (ts, ts_iso, kind, path, model, chosen_upstream, status, why) VALUES (?,?,?,?,?,?,?,?)",
                                (self.now - age, "t", kind, path, model, up, status, why))
        return cur

    def tearDown(self):
        self.log.close()

    def test_empty_database_has_no_winners(self):
        d = achievements.compute(self.db, "7d", now=self.now)
        self.assertTrue(d["available"])
        self.assertEqual([a["id"] for a in d["awards"]], achievements.AWARD_IDS)
        for a in d["awards"]:
            self.assertIsNone(a["winner"])
            self.assertEqual(a["samples"], 0)
            self.assertGreaterEqual(a["min_samples"], 2)

    def test_minimum_samples_beat_a_one_request_fluke(self):
        for _ in range(25):
            self.add("request", "big:latest", A, 200)
        for _ in range(5):
            self.add("error", "big:latest", A, 502)
        self.add("request", "fluke", B, 200)                      # 100 % from one request: not eligible
        for _ in range(10):
            self.add("request", "big-ctx64k", A, 499)             # client cancel: neutral, not counted
        self.add("request", "big", A, 200, path="/api/show")      # metadata call: ignored
        self.add("request", "big", A, 200, age=9 * 86400)         # outside the 7 d window
        for v in (40, 50, 60, 70, 99999):                         # 99999 = timing artefact, dropped
            self.add("model_perf", "big", A, why=json.dumps({"tok_s": v}))
        for v in (90, 95, 100, 105):
            self.add("model_perf", "fast", B, why=json.dumps({"tok_s": v}))    # only 4 readings
        self.conn.commit()
        d = achievements.compute(self.db, "7d", name_of=lambda u: {A: "alpha"}.get(u, u), now=self.now)
        aw = {a["id"]: a for a in d["awards"]}
        z = aw["zeus"]["winner"]
        self.assertEqual((z["name"], z["samples"], z["ok"], z["fail"], z["neutral"], z["value"]), ("big", 30, 25, 5, 10, 83.3))
        self.assertEqual(aw["zeus"]["eligible"], 1)
        self.assertEqual(aw["hammer"]["winner"]["name"], "alpha")
        self.assertIsNone(aw["falcon"]["winner"])                 # 4 valid readings each, minimum is 5
        self.assertIn("dropped (1 in this window)", aw["falcon"]["definition"])
        self.assertEqual(aw["atlas"]["winner"]["requests"], 40)
        self.assertAlmostEqual(aw["atlas"]["winner"]["value"], round(40 / 168, 2))

    def test_availability_counts_only_online_ready_unused_samples(self):
        rows = []
        for i in range(400):
            rows.append(("server:a", json.dumps({"heartbeat_online": True, "inference_ready": None, "user_active": i < 100})))
            rows.append(("pc1", json.dumps({"heartbeat_online": True, "inference_ready": i >= 40, "user_active": False})))
            rows.append(("controller:site", json.dumps({"heartbeat_online": True})))
        self.conn.execute("CREATE TABLE IF NOT EXISTS health_samples(id INTEGER PRIMARY KEY, observed_at REAL, device_id TEXT, gpu_index TEXT, util REAL, "
                          "vram_used_mb REAL, vram_total_mb REAL, temp_c REAL, cpu_pct REAL, ram_used_mb REAL, ram_total_mb REAL, states_json TEXT)")
        self.conn.executemany("INSERT INTO health_samples(observed_at, device_id, states_json) VALUES (?,?,?)", [(self.now - 100, d, s) for d, s in rows])
        self.conn.commit()
        aegis = achievements.compute(self.db, "24h", now=self.now)["awards"][2]
        self.assertEqual((aegis["winner"]["name"], aegis["winner"]["value"]), ("pc1", 90.0))
        self.assertEqual(aegis["runners_up"][0]["value"], 75.0)
        self.assertEqual(aegis["candidates"], 2)                  # the site controller is not a GPU

    def test_page_has_tab_and_no_data_state(self):
        self.assertIn('data-tab="achievements"', DASHBOARD_HTML)
        self.assertIn('id="tab-achievements"', DASHBOARD_HTML)
        block = DASHBOARD_HTML[DASHBOARD_HTML.index("ACHIEVEMENTS-BEGIN"):DASHBOARD_HTML.index("ACHIEVEMENTS-END")]
        self.assertIn("/gpu/achievements", block)
        self.assertIn("No winner in this window", block)

    # ---- the 25-award catalogue: each explained, none invented when the data is missing

    def test_twenty_five_distinct_awards_each_with_a_definition(self):
        d = achievements.compute(self.db, "7d", now=self.now)
        ids = [a["id"] for a in d["awards"]]
        self.assertEqual(len(ids), 25)
        self.assertEqual(len(set(ids)), 25)
        for a in d["awards"]:
            self.assertTrue(a["title"] and a["metric"] and a["unit"], a["id"])
            self.assertGreater(len(a["definition"]), 20, a["id"])     # plain-words "how it is earned"
            self.assertIsNone(a["winner"], a["id"])                    # empty database: not yet earned, nothing invented
            self.assertEqual(a["runners_up"], [], a["id"])

    def test_every_award_has_an_svg_icon_and_a_tooltip_in_the_page(self):
        for aid in achievements.AWARD_IDS:
            self.assertRegex(DASHBOARD_HTML, r"(?m)^\s*%s:" % aid, aid)   # ACH_ICON entry
        for needle in ("function achTip", 'tabindex="0" title="', "aria-label"):
            self.assertIn(needle, DASHBOARD_HTML)

    def test_a_real_winner_is_computed_from_events(self):
        for _ in range(30):
            self.add("request", "big:latest", A, 200)
        self.add("request", "big:latest", A, 200, age=3 * 86400)
        self.conn.commit()
        d = achievements.compute(self.db, "7d", name_of=lambda u: {A: "alpha"}.get(u, u), now=self.now)
        aw = {a["id"]: a for a in d["awards"]}
        self.assertIsNotNone(aw["zeus"]["winner"])
        self.assertEqual(aw["zeus"]["winner"]["value"], 100.0)

if __name__ == "__main__":
    unittest.main()
