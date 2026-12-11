import json, os, tempfile, time, unittest
from gpu_monitor import FleetMonitor

GPU24 = [{"name": "NVIDIA GeForce RTX 3090", "memory_total_mb": 24576, "memory_used_mb": 1000, "utilization_pct": 0, "temperature_c": 40}]
GPU16 = [{"name": "NVIDIA GeForce RTX 4090 Laptop GPU", "memory_total_mb": 16376, "memory_used_mb": 1000, "utilization_pct": 0, "temperature_c": 40}]
HOSTS = [
    {"name": "raider", "url": "http://r:11434", "slots": 3, "max_model_gb": 10},
    {"name": "vulcan", "url": "http://v:11434", "slots": 4},
    {"name": "sonic", "url": "http://s:11435", "mode": "push", "secondary": True, "slots": 2},
]


def mk(models_by_host, sizes):
    tmp = tempfile.NamedTemporaryFile("w", delete=False, suffix=".json")
    json.dump(HOSTS, tmp); tmp.close()
    m = FleetMonitor(hosts_file=tmp.name, self_name="raider")
    now = time.time()
    for h in HOSTS:
        gpus = GPU16 if h["name"] == "raider" else GPU24
        m.state[h["name"]] = {"url": h["url"], "gpus": gpus, "ts": now, "reachable": True,
                              "is_self": h["name"] == "raider", "mode": h.get("mode", "pull"),
                              "models": models_by_host.get(h["name"])}
        m.serve_probe[h["url"]] = (now, True)
    m.model_sizes.update(sizes)
    return m, tmp.name


class Placement(unittest.TestCase):
    def tearDown(self):
        os.unlink(self.path)

    def test_big_model_never_on_small_gpu(self):
        names = [{"name": "glm"}, {"name": "tiny"}]
        m, self.path = mk({"raider": names, "vulcan": names, "sonic": names}, {"glm": 19.0, "tiny": 2.0})
        for _ in range(5):
            self.assertNotEqual(m.pick_host(model="glm"), "http://r:11434")

    def test_secondary_is_overflow_only(self):
        names = [{"name": "glm"}]
        m, self.path = mk({"raider": names, "vulcan": names, "sonic": names}, {"glm": 19.0})
        self.assertEqual(m.pick_host(model="glm"), "http://v:11434")
        for _ in range(4):
            m.begin_request("http://v:11434")
        self.assertEqual(m.pick_host(model="glm"), "http://s:11435")

    def test_exclude_urls_failover(self):
        names = [{"name": "glm"}]
        m, self.path = mk({"raider": names, "vulcan": names, "sonic": names}, {"glm": 19.0})
        self.assertEqual(m.pick_host(model="glm", exclude_urls={"http://v:11434"}), "http://s:11435")

    def test_push_host_without_model_list_is_skipped(self):
        names = [{"name": "tiny"}]
        m, self.path = mk({"raider": names, "vulcan": names, "sonic": None}, {"tiny": 2.0})
        for _ in range(5):
            self.assertNotEqual(m.pick_host(model="tiny"), "http://s:11435")

    def test_degraded_when_only_small_host_left(self):
        names = [{"name": "glm"}]
        m, self.path = mk({"raider": names, "vulcan": names, "sonic": names}, {"glm": 19.0})
        got = m.pick_host(model="glm", exclude_urls={"http://v:11434", "http://s:11435"})
        self.assertEqual(got, "http://r:11434")


if __name__ == "__main__":
    unittest.main()
