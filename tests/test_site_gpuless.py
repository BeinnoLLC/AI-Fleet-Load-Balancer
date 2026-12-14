"""Site controller (2026-12-14): a GPU-less PC never takes generation, a resident model wins among
fitting PCs, ."""
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import fleet_site


def _site(pcs):
    site = fleet_site.Site(tempfile.mkdtemp(prefix="site-"))
    site.pcs = pcs
    for p in pcs.values():
        p["ollama_ok"] = True
    site.online = lambda p: True
    site.effective_yield = lambda n, p: False
    site.inventory_routing = lambda p: "verified"
    site.fst._read = lambda: {"nodes": {n: {"status": "approved"} for n in pcs}}
    return site


class GpulessAndResident(unittest.TestCase):
    def test_gpuless_pc_gets_embeddings_only(self):
        small = [{"name": "qwen3:0.6b", "size": 500_000_000}, {"name": "nomic-embed-text:latest", "size": 270_000_000}]
        site = _site({"medianet5": {"vram_gb": 0, "gpus": [], "models": list(small)}})
        self.assertIsNone(site.pick("qwen3:0.6b"))
        self.assertEqual(site.pick("nomic-embed-text:latest"), "medianet5")

    def test_resident_model_wins_among_fitting_pcs(self):
        m = [{"name": "qwen3:4b", "size": 2_500_000_000}]
        site = _site({"medianet6": {"vram_gb": 8.0, "models": list(m), "loaded": [{"name": "qwen3:4b"}]},
                      "medianet7": {"vram_gb": 8.0, "models": list(m), "loaded": []},
                      "medianet1": {"vram_gb": 4.0, "models": list(m), "loaded": []}})
        with mock.patch.object(site, "_need_gb", lambda gb, ctx=None: gb * 1.2 + 0.5):
            self.assertEqual(site.pick("qwen3:4b"), "medianet6")      # loaded beats the weaker 4 GB card
            site.pcs["medianet6"]["inflight"] = 1
            self.assertEqual(site.pick("qwen3:4b"), "medianet1")      # then the weakest card that fits


if __name__ == "__main__":
    unittest.main()
