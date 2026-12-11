import json, os, sqlite3, tempfile, time, unittest
import model_stats as ms
from tests.test_placement import mk

V, S, R = "http://v:11434", "http://s:11435", "http://r:11434"


class Clock:
    t = 1_000_000.0
    def __call__(self): return self.t


def fresh():
    c = Clock()
    return ms.ModelStats(now=c), c


class Classify(unittest.TestCase):
    def test_classes(self):
        self.assertEqual(ms.classify("request", 200), "ok")
        self.assertEqual(ms.classify("error", 502), "fail")
        self.assertEqual(ms.classify("error", 500, "proxy failure: X"), "fail")
        self.assertEqual(ms.classify("error", None, "proxy failure: ReadError"), "fail")
        for st in (499, 503, 404, 400, 501, 422):
            self.assertEqual(ms.classify("error", st), "neutral", st)
        self.assertEqual(ms.classify("error", 500, "gemma3 does not support tools"), "neutral")

    def test_capability_400_never_counts(self):
        s, _ = fresh()
        for _ in range(20):
            s.observe_event("error", {"path": "/api/chat", "model": "gemma3:12b", "chosen_upstream": V,
                                      "status": 400, "why": "does not support tools"})
        self.assertEqual(s.rate("gemma3:12b", V), (None, 0))
        self.assertFalse(s.demoted("gemma3:12b", V))

    def test_tests_and_non_inference_paths_ignored(self):
        s, _ = fresh()
        s.observe_event("error", {"path": "/gpu/test", "model": "m", "chosen_upstream": V, "status": 502})
        s.observe_event("error", {"path": "/api/show", "model": "m", "chosen_upstream": V, "status": 502})
        self.assertEqual(s.rate("m", V), (None, 0))


class Scoring(unittest.TestCase):
    def test_demote_and_recover(self):
        s, c = fresh()
        for i in range(12):
            s.record("glm", V, "fail" if i % 2 else "ok", ts=c.t)
        self.assertTrue(s.demoted("glm", V))           # 50% over 12
        s.record("glm", S, "ok", ts=c.t)
        ex = s.excluded_for("glm", [V, S])
        self.assertEqual(ex, set())                    # first call hands out the recovery probe
        self.assertEqual(s.excluded_for("glm", [V, S]), {V})
        c.t += ms.PROBE_S + 1
        self.assertEqual(s.excluded_for("glm", [V, S]), set())   # next probe slot
        for _ in range(30):                            # probe succeeded repeatedly -> recovers
            s.record("glm", V, "ok", ts=c.t)
        self.assertFalse(s.demoted("glm", V))

    def test_needs_min_requests_and_never_all(self):
        s, c = fresh()
        for _ in range(5):
            s.record("glm", V, "fail", ts=c.t)
        self.assertFalse(s.demoted("glm", V))          # < 10 requests
        for _ in range(10):
            s.record("glm", V, "fail", ts=c.t); s.record("glm", S, "fail", ts=c.t)
        self.assertEqual(s.excluded_for("glm", [V, S]), set())   # all bad -> keep everyone

    def test_decay_forgives_old_failures(self):
        s, c = fresh()
        for _ in range(15):
            s.record("glm", V, "fail", ts=c.t)
        c.t += 6 * 3600
        for _ in range(10):
            s.record("glm", V, "ok", ts=c.t)
        r, n = s.rate("glm", V)
        self.assertGreater(r, 0.8)

    def test_factor(self):
        s, c = fresh()
        self.assertEqual(s.factor("glm", V), 1.0)
        for _ in range(12):
            s.record("glm", V, "fail", ts=c.t)
        self.assertGreater(s.factor("glm", V), 3.0)

    def test_latest_alias_and_local_canon(self):
        s = ms.ModelStats(canon_url=lambda u: R if u in ("local", "http://127.0.0.1:11435") else u.rstrip("/"))
        s.record("glm-4.7-flash", "local", "ok")
        self.assertEqual(s.rate("glm-4.7-flash:latest", R)[1], 1)

    def test_snapshot_shape(self):
        s, c = fresh()
        s.record("glm", V, "ok", ts=c.t); s.note_perf("glm", V, 420, 33.0, ts=c.t)
        row = s.snapshot(lambda u: "vulcan")["pairs"][0]
        for k in ("model", "host", "success_rate", "requests", "demoted", "ttft_ms_median", "tok_s_median",
                  "next_probe_s", "factor", "last_fail_why"):
            self.assertIn(k, row)
        self.assertEqual((row["host"], row["tok_s_median"]), ("vulcan", 33.0))


class Persistence(unittest.TestCase):
    def test_rebuild_from_events_db(self):
        d = tempfile.mkdtemp(); db = os.path.join(d, "e.db")
        from event_log import EventLog
        ev = EventLog(db)
        s1 = ms.ModelStats()
        orig = ev.log
        def lg(kind, **f):
            orig(kind, **f); s1.observe_event(kind, f)
        for i in range(12):
            lg("error" if i < 6 else "request", path="/api/chat", model="glm", chosen_upstream=V,
               status=502 if i < 6 else 200)
        ev.log("model_perf", model="glm", chosen_upstream=V, why=json.dumps({"ttft_ms": 300, "tok_s": 40.0}))
        s2 = ms.ModelStats()
        self.assertEqual(s2.load_from_db(db), 12)
        self.assertEqual(s2.rate("glm", V)[1], 12)
        self.assertTrue(s2.demoted("glm", V))
        self.assertEqual(s2.snapshot()["pairs"][0]["tok_s_median"], 40.0)


class FakePeerRouting(unittest.TestCase):
    """One host fails a model for real traffic: routing shifts to the other host, then recovers."""
    def tearDown(self):
        os.unlink(self.path)

    def test_routing_shifts_and_recovers(self):
        names = [{"name": "glm"}]
        m, self.path = mk({"raider": None, "vulcan": names, "sonic": names}, {"glm": 19.0})
        s, c = fresh()
        m.model_factor = s.factor
        for h in ("raider",):
            m.state[h]["models"] = None
        first = m.pick_host(model="glm")
        self.assertEqual(first, V)
        for _ in range(12):                              # vulcan keeps failing glm (502)
            s.record("glm", V, "fail", ts=c.t)
        # factor alone makes V look slower, but sonic is secondary (overflow): placement filter
        # uses exclude_urls, which is how the front applies demotion
        ex = s.excluded_for("glm", [V, S])               # consumes the first recovery probe
        self.assertEqual(ex, set())
        ex = s.excluded_for("glm", [V, S])
        self.assertEqual(ex, {V})
        self.assertEqual(m.pick_host(model="glm", exclude_urls=ex), S)
        # yielded / circuit-open hosts stay excluded even if their score is perfect
        m.state["sonic"].update(yielded=True, yield_until=time.time() + 600)
        self.assertNotEqual(m.pick_host(model="glm", exclude_urls=ex), S)

    def test_factor_weights_between_equal_hosts(self):
        names = [{"name": "tiny"}]
        m, self.path = mk({"raider": names, "vulcan": names, "sonic": names}, {"tiny": 2.0})
        s, c = fresh()
        m.model_factor = s.factor
        for _ in range(12):
            s.record("tiny", R, "fail", ts=c.t)
        for _ in range(8):
            self.assertNotEqual(m.pick_host(model="tiny"), R)


class Capabilities(unittest.TestCase):
    def test_plans(self):
        emb = ms.kind_from_show({"capabilities": ["embedding"], "template": ""})
        self.assertEqual(ms.test_plan("embeddinggemma", emb)[0][0], "/api/embed")
        self.assertEqual(len(ms.test_plan("embeddinggemma", emb)), 1)
        comp = ms.kind_from_show({"capabilities": ["completion", "insert"], "template": ""})
        self.assertEqual([p[0] for p in ms.test_plan("codefim", comp)], ["/api/generate"])
        vis = ms.kind_from_show({"capabilities": ["completion", "vision"], "template": "{{ .Prompt }}"})
        self.assertIn("images", ms.test_plan("glm-ocr", vis)[0][1]["messages"][0])
        tools = ms.kind_from_show({"capabilities": ["completion", "tools"], "template": "x"})
        self.assertIn("tools", [p[2] for p in ms.test_plan("qwen2.5:7b", tools)])
        g3 = ms.kind_from_show({"capabilities": ["completion", "vision"], "template": "x"})
        self.assertNotIn("tools", [p[2] for p in ms.test_plan("gemma3:12b", g3)])

    def test_checks_and_errors(self):
        self.assertTrue(ms.check_reply("embed", {"embeddings": [[0.1, 0.2]]}))
        self.assertFalse(ms.check_reply("tools", {"message": {"content": "hi"}}))
        self.assertTrue(ms.is_capability_error(400, "registry.ollama.ai/library/gemma3:12b does not support tools"))
        self.assertFalse(ms.is_capability_error(502, "bad gateway"))

    def test_cache_by_digest(self):
        c = ms.CapabilityCache()
        c.put("m", {"x": 1}, "d1")
        self.assertEqual(c.get("m", "d1"), {"x": 1})
        self.assertIsNone(c.get("m", "d2"))


if __name__ == "__main__":
    unittest.main()
