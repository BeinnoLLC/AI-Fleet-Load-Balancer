"""Badges + leaderboard: rules over a small synthetic events DB, min-sample guards, hidden reveal,
idempotent persistence, API shapes, and the responsive dashboard block."""
import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import badges  # noqa: E402
import badges_catalog as cat  # noqa: E402
from event_log import EventLog  # noqa: E402

A = "http://10.0.0.1:11434"   # named "alpha" by the test name_of
B = "http://10.0.0.2:11434"   # "beta-g1": GPU beta-g1 on machine beta
NAMES = {A: "alpha", B: "beta-g1"}


def name_of(u):
    return NAMES.get((u or "").rstrip("/"), u)


class Base(unittest.TestCase):
    def setUp(self):
        d = tempfile.mkdtemp()
        self.db = os.path.join(d, "events.db")
        self.bdb = os.path.join(d, "state", "badges.db")
        self.log = EventLog(self.db)
        self.conn = self.log._conn
        self.now = time.time()
        self.conn.execute("CREATE TABLE IF NOT EXISTS health_samples(id INTEGER PRIMARY KEY, observed_at REAL, device_id TEXT, "
                          "gpu_index TEXT, util REAL, vram_used_mb REAL, vram_total_mb REAL, temp_c REAL, cpu_pct REAL, "
                          "ram_used_mb REAL, ram_total_mb REAL, states_json TEXT)")
        self.conn.execute("CREATE TABLE IF NOT EXISTS test_runs(id INTEGER PRIMARY KEY, observed_at REAL, device_id TEXT, model TEXT, "
                          "tokens INTEGER, tokens_per_s REAL, error_code TEXT)")
        self.conn.commit()

    def tearDown(self):
        self.log.close()

    def req(self, model, up, status=200, kind="request", why="", age=60, dur=1000.0, n=1, path="/v1/chat/completions"):
        rows = [(self.now - age, "t", kind, path, model, up, status, why, dur) for _ in range(n)]
        self.conn.executemany("INSERT INTO events (ts, ts_iso, kind, path, model, chosen_upstream, status, why, duration_ms) "
                              "VALUES (?,?,?,?,?,?,?,?,?)", rows)
        self.conn.commit()

    def perf(self, model, up, tok_s=None, ttft=None, n=1, age=60):
        why = json.dumps({"tok_s": tok_s, "ttft_ms": ttft})
        self.conn.executemany("INSERT INTO events (ts, ts_iso, kind, model, chosen_upstream, why) VALUES (?,?,?,?,?,?)",
                              [(self.now - age, "t", "model_perf", model, up, why)] * n)
        self.conn.commit()

    def engine(self):
        return badges.BadgeEngine(self.db, self.bdb, name_of)

    def holders(self, eng, badge):
        return {(a["htype"], a["holder"]) for a in eng.awards() if a["badge"] == badge}


class Catalogue(unittest.TestCase):
    def test_about_one_hundred_badges_with_valid_rules(self):
        self.assertGreaterEqual(len(cat.BADGES), 100)
        tiers = {b["tier"] for b in cat.BADGES}
        self.assertEqual(tiers, set(cat.TIERS))
        for b in cat.BADGES:
            self.assertIn(b["category"], cat.CATEGORIES, b["id"])
            self.assertTrue(set(b["holders"]) <= {"model", "gpu", "device", "fleet"}, b["id"])
            self.assertIn(b["rule"]["op"], (">=", "<="), b["id"])
            self.assertIn(b["rule"]["fact"], badges.FACT_NAMES, b["id"])
            if b["rule"]["min_fact"]:
                self.assertIn(b["rule"]["min_fact"], badges.FACT_NAMES, b["id"])
            if b["rule"]["op"] == "<=" or "acc" in b["rule"]["fact"] or b["rule"]["fact"] in ("avail_24h", "avail_7d", "avail_30d"):
                self.assertTrue(b["rule"]["min_fact"] and b["rule"]["min"] > 0, f"{b['id']} needs a minimum sample")
        self.assertGreaterEqual(sum(b["hidden"] for b in cat.BADGES), 10)

    def test_model_names_and_resolution(self):
        self.assertEqual(badges.model_name("glm-4.7-flash:latest-32k-ctx64k"), "glm-4.7-flash")
        self.assertEqual(badges.model_name("qwen3:14b-ctx128k"), "qwen3:14b")
        self.assertIsNone(badges.model_name("strata"))
        self.assertEqual(badges.resolve(B, name_of), ("beta-g1", "beta"))
        self.assertEqual(badges.resolve("http://medianet-vm.tunnel.fleet:11434", name_of), (None, "medianet-site"))
        self.assertEqual(badges.resolve("http://192.168.1.12:11434", None), (None, "vulcan"))
        self.assertEqual(badges.resolve("http://127.0.0.1:11999", None), (None, None))
        self.assertEqual(badges.resolve("strata", name_of), (None, None))
        self.assertEqual(badges.resolve("http://127.0.0.1:11435", lambda u: "local"), ("raider", "raider"))


class Rules(Base):
    def test_milestones_streaks_and_min_sample_guard(self):
        self.req("m1", A, n=60)                         # 60 ok in a row
        self.req("m2", B, n=10)                         # 10 ok: below the accuracy minimum of 50
        eng = self.engine()
        r = eng.run(self.now)
        self.assertTrue(r["backfill"])
        self.assertIn(("model", "m1"), self.holders(eng, "first-light"))
        self.assertIn(("gpu", "alpha"), self.holders(eng, "hot-hand"))
        self.assertIn(("model", "m1"), self.holders(eng, "on-a-roll"))
        self.assertNotIn(("model", "m1"), self.holders(eng, "unstoppable"))
        self.assertIn(("model", "m1"), self.holders(eng, "steady-hand"))   # 100% over 60 >= 50
        self.assertNotIn(("model", "m2"), self.holders(eng, "steady-hand"))  # 100% but only 10 samples
        self.assertIn(("device", "beta"), self.holders(eng, "first-light"))
        self.assertIn(("gpu", "beta-g1"), self.holders(eng, "first-light"))
        p = eng.progress("m2", "model")
        g = next(x for x in p["next_goals"] if x["badge"]["id"] == "steady-hand")
        self.assertEqual(g["label"], "10/50 counted requests")
        self.assertAlmostEqual(g["progress"], 0.1)

    def test_failures_break_streak_and_comeback(self):
        self.req("m", A, n=5, age=500)
        self.req("m", A, status=502, kind="error", why="upstream timeout (ReadTimeout)", n=4, age=400)
        self.req("m", A, n=25, age=300)
        self.req("m", A, status=499, why="client disconnected", n=3, age=200)  # neutral: ignored
        eng = self.engine()
        eng.run(self.now)
        f = eng._facts["model"]["m"]
        self.assertEqual(f["best_streak"], 25)
        self.assertEqual(f["comebacks"], 1)
        self.assertEqual(f["max_comeback_fail"], 4)
        self.assertEqual(f["timeouts_7d"], 4)
        self.assertEqual((f["ok_all"], f["fail_all"]), (30, 4))
        self.assertIn(("model", "m"), self.holders(eng, "comeback-kid"))
        self.assertNotIn(("model", "m"), self.holders(eng, "no-timeouts"))

    def test_speed_needs_readings(self):
        self.perf("fast", A, tok_s=120, ttft=200, n=4)
        eng = self.engine()
        eng.run(self.now)
        self.assertNotIn(("model", "fast"), self.holders(eng, "rapid"))
        self.perf("fast", A, tok_s=120, ttft=200, n=1)
        self.perf("fast", A, tok_s=99999, n=3)  # artefact readings are dropped
        eng.run(self.now)
        self.assertIn(("model", "fast"), self.holders(eng, "rapid"))
        self.assertNotIn(("model", "fast"), self.holders(eng, "hypersonic"))
        self.assertEqual(eng._facts["model"]["fast"]["tok_s_n"], 5)

    def test_availability_and_thermal_from_health(self):
        hour0 = int(self.now // 3600) - 30
        rows = []
        for h in range(26):
            for i in range(200):
                ts = (hour0 + h) * 3600 + i * 10
                rows.append((ts, "server:beta-g1", "1", 80.0, 44.0, json.dumps({"heartbeat_online": True, "user_active": False})))
        self.conn.executemany("INSERT INTO health_samples(observed_at, device_id, gpu_index, util, temp_c, states_json) "
                              "VALUES (?,?,?,?,?,?)", rows)
        self.conn.commit()
        eng = self.engine()
        eng.run(self.now)
        x = eng._facts["gpu"]["beta-g1"]
        self.assertEqual(x["avail_run_h"], 26)
        self.assertIn(("gpu", "beta-g1"), self.holders(eng, "day-shift"))
        self.assertIn(("device", "beta"), self.holders(eng, "day-shift"))
        self.assertIn(("gpu", "beta-g1"), self.holders(eng, "ice-cold"))
        self.assertIn(("gpu", "beta-g1"), self.holders(eng, "polar-bear"))  # hidden badge, now revealed
        self.assertNotIn(("device", "beta"), self.holders(eng, "ice-cold"))  # thermal is per GPU

    def test_tests_and_fleet_teamwork(self):
        self.conn.executemany("INSERT INTO test_runs(observed_at, device_id, model, tokens, tokens_per_s, error_code) VALUES (?,?,?,?,?,?)",
                              [(self.now, "medianet3", "qwen3:4b", 40, 110.0, None)] * 3 + [(self.now, "medianet3", "qwen3:4b", 0, None, "timeout")])
        self.conn.commit()
        self.req("m", A, n=3)
        self.req("m", B, n=3)
        eng = self.engine()
        eng.run(self.now)
        self.assertIn(("gpu", "medianet3"), self.holders(eng, "bench-sprinter"))
        self.assertIn(("model", "qwen3:4b"), self.holders(eng, "examined"))
        self.assertEqual(eng._facts["gpu"]["medianet3"]["tests_total"], 4)
        self.assertIn(("fleet", "fleet"), self.holders(eng, "duet"))
        self.assertNotIn(("fleet", "fleet"), self.holders(eng, "trio"))
        self.assertIn(("model", "m"), self.holders(eng, "well-travelled"))


class Persistence(Base):
    def test_rerun_awards_nothing_twice_and_keeps_earned_at(self):
        self.req("m", A, n=12)
        eng = self.engine()
        first = eng.run(self.now)
        self.assertGreater(first["new_awards"], 0)
        t = {a["badge"]: a["earned_at"] for a in eng.awards()}
        again = eng.run(self.now + 50)
        self.assertEqual(again["new_awards"], 0)
        self.assertFalse(again["backfill"])
        self.assertEqual({a["badge"]: a["earned_at"] for a in eng.awards()}, t)
        # a new engine on the same files resumes from the cursors: nothing re-counted
        eng2 = self.engine()
        eng2.run(self.now + 60)
        self.assertEqual(eng2._facts["model"]["m"]["ok_all"], 12)
        self.req("m", A, n=90)
        new = eng2.run(self.now + 70)
        self.assertEqual(eng2._facts["model"]["m"]["ok_all"], 102)
        ids = {a["badge"] for a in new["new"]}
        self.assertIn("centurion", ids)
        self.assertFalse(new["new"][0]["evidence"]["backfill"])

    def test_events_db_is_never_written(self):
        self.req("m", A, n=3)
        self.log.close()
        os.chmod(self.db, 0o444)
        try:
            eng = self.engine()
            eng.run(self.now)
            self.assertTrue(eng.awards())
        finally:
            os.chmod(self.db, 0o644)
            self.log = EventLog(self.db)


class Views(Base):
    def test_hidden_badges_are_masked_until_earned(self):
        self.req("m", A, n=45, age=120)  # 45 in one hour -> "The Answer" (hidden, 42 in an hour)
        eng = self.engine()
        eng.run(self.now)
        cv = eng.catalogue()
        by = {b["id"]: b for b in cv["badges"]}
        self.assertEqual(by["the-answer"]["name"], "The Answer")
        self.assertTrue(by["the-answer"]["earned_by"])
        self.assertEqual(by["lucky-seven"]["name"], "???")
        self.assertIsNone(by["lucky-seven"]["rule"])
        self.assertEqual(cv["count"], len(cat.BADGES))
        self.assertEqual(sum(cv["count_by_tier"].values()), len(cat.BADGES))
        # hidden badges never appear as goals
        self.assertFalse([g for g in eng.progress(limit=500)["next_goals"] if g["badge"]["hidden"]])
        rec = eng.recent(5)["recent"]
        self.assertLessEqual(len(rec), 5)
        self.assertTrue(all({"badge", "htype", "holder", "earned_at", "evidence"} <= set(r) for r in rec))

    def test_leaderboard_ranks_movement_and_points(self):
        self.req("good", A, n=30, age=3600 * 30)
        self.req("good", A, status=502, kind="error", n=10, age=60)   # good drops today
        self.req("better", B, n=25, age=3600 * 30)
        self.req("better", B, n=25, age=60)
        self.req("tiny", B, n=5, age=60)
        eng = self.engine()
        eng.run(self.now)
        lb = eng.leaderboard("all", self.now)
        self.assertEqual([b["id"] for b in lb["boards"]], ["accuracy", "gpu", "device", "availability", "fastest", "busiest", "points"])
        acc = next(b for b in lb["boards"] if b["id"] == "accuracy")
        names = [r["name"] for r in acc["rows"]]
        self.assertEqual(names, ["better", "good"])          # tiny is under the minimum
        # 24 h ago both were 100% and good led on volume (30 vs 25); now better leads
        self.assertEqual((acc["rows"][0]["move"], acc["rows"][1]["move"]), (1, -1))
        for r in acc["rows"]:
            self.assertTrue({"rank", "name", "value", "samples", "move", "badges", "points"} <= set(r))
            self.assertGreater(r["badges"], 0)
        day = eng.leaderboard("24h", self.now)
        acc24 = next(b for b in day["boards"] if b["id"] == "accuracy")
        self.assertEqual([r["name"] for r in acc24["rows"]], ["better"])  # good has 10 today, all failed: n=10 < 20
        pts = next(b for b in lb["boards"] if b["id"] == "points")
        self.assertTrue(pts["rows"] and pts["rows"][0]["value"] >= pts["rows"][-1]["value"])

    def test_movement_against_yesterday(self):
        # yesterday: x 100% (20/20), y 90% (18/20). Today y gets 30 more ok -> y 96%, x stays 100%
        self.req("x", A, n=20, age=3600 * 30)
        self.req("y", A, n=18, age=3600 * 30)
        self.req("y", A, status=502, kind="error", n=2, age=3600 * 30)
        self.req("x", A, status=502, kind="error", n=5, age=60)   # x falls to 80%
        self.req("y", A, n=30, age=60)
        eng = self.engine()
        eng.run(self.now)
        acc = next(b for b in eng.leaderboard("all", self.now)["boards"] if b["id"] == "accuracy")
        rows = {r["name"]: r for r in acc["rows"]}
        self.assertEqual(rows["y"]["rank"], 1)
        self.assertEqual(rows["y"]["move"], 1)
        self.assertEqual(rows["x"]["move"], -1)


class Api(Base):
    def test_routes_and_shapes(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        self.req("m", A, n=30)
        app = FastAPI()
        eng = badges.register(app, lambda: self.db, self.bdb, start=False)
        eng.name_of = name_of
        eng.run(self.now)
        c = TestClient(app)
        r = c.get("/gpu/badges").json()
        self.assertTrue({"badges", "tiers", "categories", "count", "shelves", "count_by_tier", "count_by_category"} <= set(r))
        self.assertTrue(r["shelves"] and {"htype", "holder", "points", "badges"} <= set(r["shelves"][0]))
        self.assertIn("recent", c.get("/gpu/badges/recent?limit=3").json())
        p = c.get("/gpu/badges/progress?holder=m&htype=model").json()
        self.assertTrue({"earned", "next_goals", "points"} <= set(p))
        self.assertEqual(c.get("/gpu/badges/progress?htype=nope").status_code, 400)
        lb = c.get("/gpu/leaderboard?window=24h").json()
        self.assertEqual(lb["window"], "24h")
        self.assertEqual(len(lb["boards"]), 7)
        self.assertEqual(c.get("/gpu/leaderboard?window=1y").status_code, 400)
        self.assertEqual(c.get("/gpu/badges?refresh=1").status_code, 200)


class Dashboard(unittest.TestCase):
    def test_block_is_self_contained_and_responsive(self):
        from dashboard_page import DASHBOARD_HTML as h
        self.assertIn('<style id="fleet-badges-css">', h)
        self.assertEqual(h.count("/* FLEET-BADGES-BEGIN"), 1)
        self.assertEqual(h.count("/* FLEET-BADGES-END */"), 1)
        css = h.split('<style id="fleet-badges-css">', 1)[1].split("</style>", 1)[0]
        self.assertIn("auto-fill", css)
        self.assertIn("prefers-reduced-motion", css)
        self.assertNotRegex(css, r"(?<![-\w])width:\s*\d{3,}px")  # no fixed pixel widths of 100px+
        for path in ("/gpu/leaderboard", "/gpu/badges", "/gpu/badges/recent", "/gpu/badges/progress"):
            self.assertIn(path, h)


if __name__ == "__main__":
    unittest.main()


class IconsAndTiers(Base):
    """Real inline SVG icons (no emoji), four classic tiers plus legendary, next-tier chains, holder tooltips data."""

    def test_every_badge_has_svg_icon_description_and_tier(self):
        self.assertTrue({"bronze", "silver", "gold", "platinum"} <= set(cat.TIERS))
        for b in cat.BADGES:
            self.assertIn(b["icon"], cat.GLYPHS, b["id"])
            self.assertTrue(b["icon"].isascii() and b["icon"].isalpha(), b["id"])      # a glyph key, never an emoji
            self.assertIn(b["tier"], cat.TIERS, b["id"])
            self.assertGreater(len(b["desc"]), 15, b["id"])
        for k, svg in cat.GLYPHS.items():
            self.assertTrue(svg.isascii(), k)                 # no emoji
            self.assertNotIn("http", svg, k)                  # no external asset or network
            self.assertIn("currentColor", svg, k)             # tier colour comes from CSS, readable in light and dark

    def test_public_badge_carries_svg_and_next_tier(self):
        eng = self.engine()
        pb = eng.public_badge(cat.BY_ID["centurion"], True)
        self.assertIn("<", pb["svg"])
        self.assertEqual(pb["next_tier"]["id"], "kilo")
        hidden = eng.public_badge(next(b for b in cat.BADGES if b["hidden"]), False)
        self.assertEqual(hidden["icon"], "unknown")
        self.assertIsNone(hidden["next_tier"])

    def test_holders_report_since_and_progress_to_next_tier(self):
        self.req("m", A, n=150)
        eng = self.engine()
        eng.run(self.now)
        mine = eng.holders()["holders"]["model:m"]
        cent = next(x for x in mine if x["id"] == "centurion")
        self.assertIn("<", cent["svg"])
        self.assertAlmostEqual(cent["since"], self.now, delta=5)
        self.assertEqual(cent["next"]["id"], "kilo")
        self.assertAlmostEqual(cent["next"]["progress"], 0.15)
        self.assertEqual(cent["next"]["label"], "150/1,000 completed requests")

    def test_catalogue_shows_closest_holder_for_open_badges_and_is_idempotent(self):
        self.req("m", A, n=150)
        eng = self.engine()
        eng.run(self.now)
        n1 = len(eng.awards())
        eng.run(self.now + 5)
        self.assertEqual(len(eng.awards()), n1)
        kilo = next(b for b in eng.catalogue()["badges"] if b["id"] == "kilo")
        self.assertEqual(kilo["earned_by"], [])
        self.assertAlmostEqual(kilo["best_open"]["progress"], 0.15)
        centurion = next(b for b in eng.catalogue()["badges"] if b["id"] == "centurion")
        self.assertTrue(all(e["next"]["id"] == "kilo" for e in centurion["earned_by"]))

    def test_page_uses_svg_icons_and_accessible_tooltips(self):
        from dashboard_page import DASHBOARD_HTML as h
        for needle in ("const bdgSvg", "function fbTip", "fl-bdg", 'tabindex="0"'):
            self.assertIn(needle, h)
        self.assertNotIn("esc(b.icon)", h)
        self.assertNotIn("a.badge.icon+", h)
