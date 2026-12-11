"""Per-GPU hosts on one machine (vulcan-g0 / vulcan-g1): self detection by name, GPU filter, display GPU by bus id."""
import asyncio, json, os, stat, sys, tempfile, unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import gpu_monitor, user_gpu


class SelfByName(unittest.TestCase):
    def test_only_the_named_entry_is_self_when_entries_share_the_machine_ip(self):
        hosts = [{"name": n, "url": f"http://192.168.1.12:{p}"} for n, p in (("vulcan-g0", 11444), ("vulcan-g1", 11445))]
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump(hosts, f)
        m = gpu_monitor.FleetMonitor(f.name, self_name="vulcan-g0")
        m._local_ips = {"192.168.1.12"}
        self.assertTrue(m._is_self(hosts[0])); self.assertFalse(m._is_self(hosts[1]))
        m2 = gpu_monitor.FleetMonitor(f.name, self_name=None)       # unchanged behaviour without a name
        m2._local_ips = {"192.168.1.12"}
        self.assertTrue(m2._is_self(hosts[0])); self.assertTrue(m2._is_self(hosts[1]))
        os.unlink(f.name)


class GpuFilter(unittest.TestCase):
    def test_fleet_gpu_indexes_keeps_only_that_gpu(self):
        d = tempfile.mkdtemp()
        sh = os.path.join(d, "nvidia-smi")
        open(sh, "w").write("#!/bin/sh\necho '0, RTX 3090 Ti, 30, 100, 23028, 50'\necho '1, RTX 3090, 60, 200, 24576, 55'\n")
        os.chmod(sh, 0o755)
        old = os.environ.get("PATH"); os.environ["PATH"] = d + ":" + old
        try:
            os.environ["FLEET_GPU_INDEXES"] = "1"
            self.assertEqual([g["index"] for g in asyncio.run(gpu_monitor.read_local_gpus())], [1])
            os.environ["FLEET_GPU_INDEXES"] = ""
            self.assertEqual([g["index"] for g in asyncio.run(gpu_monitor.read_local_gpus())], [0, 1])
        finally:
            os.environ.pop("FLEET_GPU_INDEXES", None); os.environ["PATH"] = old


class DisplayGpuByBusId(unittest.TestCase):
    def test_resolves_to_the_nvidia_index_whose_bus_id_drives_the_connector(self):
        # live .12 layout: card2 = 0000:01:00.0 (connected) -> GPU0 (3090 Ti); card3 = 0000:0a:00.0 -> GPU1
        real_run, real_glob = user_gpu._run, None
        import glob as g, builtins
        user_gpu._DISPLAY_CACHE.update(t=0.0, v=set())
        user_gpu._run = lambda a, *k, **kw: "0, 00000000:01:00.0\n1, 00000000:0A:00.0\n"
        orig_glob, orig_real, orig_open = g.glob, os.path.realpath, builtins.open
        g.glob = lambda pat: ["/sys/class/drm/card2-DP-2/status", "/sys/class/drm/card3-DP-5/status"]
        os.path.realpath = lambda p: {"/sys/class/drm/card2/device": "/sys/devices/pci0000:00/0000:01:00.0",
                                      "/sys/class/drm/card3/device": "/sys/devices/pci0000:00/0000:0a:00.0"}.get(p, p)
        builtins.open = lambda p, *a, **k: __import__("io").StringIO("connected\n" if "card2" in str(p) else "disconnected\n") \
            if str(p).startswith("/sys/class/drm") else orig_open(p, *a, **k)
        try:
            self.assertEqual(user_gpu.display_gpu_indexes(max_age=0), {0})
        finally:
            user_gpu._run = real_run; g.glob = orig_glob; os.path.realpath = orig_real; builtins.open = orig_open
            user_gpu._DISPLAY_CACHE.update(t=0.0, v=set())


if __name__ == "__main__":
    unittest.main()
