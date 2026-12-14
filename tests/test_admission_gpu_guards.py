"""Admission guards (2026-12-14): one heavy request per GPU, and no cold load onto a GPU that is busy
serving another model when the new model does not fit beside it."""
import os
import sys
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import fleet_admission as fa

GLM, MID = "glm-4.7-flash:latest", "gemma3:12b"
K = {"enabled": True, "cold_s_per_gb": 2.0, "hot_c": 83.0, "self_reserve": 1, "default_hold_s": 30.0, "pc_slots": 1,
     "heavy_one_gb": 12.0}


def host(name, cap, used_mb, total_mb=24576):
    return {"name": name, "url": f"http://{name}:1", "online": True, "gpu_name": "RTX 3090", "vram_total_mb": total_mb,
            "cap": cap, "gpus": [{"name": "RTX 3090", "memory_total_mb": total_mb, "memory_used_mb": used_mb}],
            "models": [{"name": m, "digest": "d", "size": 1} for m in (GLM, MID, "qwen3:4b")],
            "model_inventory_status": "verified", "model_inventory_at": time.time(), "model_inventory_source": "own_ollama"}


def plan(rows, model, size, counts, loaded=(), primary=None, resident=None):
    return fa.plan(rows, model=model, primary=primary, tier="heavy", size_gb=size, counts=counts, loaded=set(loaded),
                   excluded={}, remaining_s=20.0, hermes=False, k=K, resident=resident)


class Guards(unittest.TestCase):
    def test_heavy_model_gets_one_slot_per_gpu(self):
        g1, sonic = host("vulcan-g1", 2, 22800), host("sonic", 2, 23400)
        p = plan([g1, sonic], GLM, 19.0, {g1["url"]: 1}, loaded={g1["url"], sonic["url"]})
        self.assertEqual(p.choices[0], (sonic["url"], 1))                      # g1 already runs one glm
        self.assertIn((g1["url"], 1), p.choices)                              # listed only to queue for its one slot
        self.assertIn("full 1/1", p.report[g1["url"]]["reason"])

    def test_light_model_keeps_parallel_slots(self):
        g1 = host("vulcan-g1", 2, 4000)
        p = plan([g1], "qwen3:4b", 2.5, {g1["url"]: 1}, loaded={g1["url"]})
        self.assertEqual(p.choices, [(g1["url"], 2)])

    def test_no_cold_load_onto_a_gpu_busy_with_another_model(self):
        g1, g0 = host("vulcan-g1", 2, 22800), host("vulcan-g0", 2, 2000, total_mb=23028)
        p = plan([g1, g0], MID, 8.1, {g1["url"]: 1}, resident={g1["url"]: {GLM}})
        self.assertNotIn(g1["url"], [u for u, _ in p.choices])
        self.assertIn("would evict", p.report[g1["url"]]["reason"])
        self.assertIn(g0["url"], [u for u, _ in p.choices])

    def test_unknown_residency_is_never_guessed_busy(self):
        g1 = host("vulcan-g1", 2, 22800)
        p = plan([g1], MID, 8.1, {g1["url"]: 1})
        self.assertIn(g1["url"], [u for u, _ in p.choices])

    def test_idle_gpu_may_swap_models(self):
        g1 = host("vulcan-g1", 2, 22800)
        p = plan([g1], MID, 8.1, {})
        self.assertEqual([u for u, _ in p.choices], [g1["url"]])

    def test_switch_off(self):
        g1 = host("vulcan-g1", 2, 22800)
        k = {**K, "heavy_one_gb": 0}
        p = fa.plan([g1], model=GLM, primary=None, tier="heavy", size_gb=19.0, counts={g1["url"]: 1}, loaded={g1["url"]},
                    excluded={}, remaining_s=20.0, hermes=False, k=k)
        self.assertEqual(p.choices, [(g1["url"], 2)])


if __name__ == "__main__":
    unittest.main()
