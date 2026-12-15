"""Model names with a registry host (hf.co/<ns>/<repo>:<tag>, Ollama's Hugging Face form) in the site store helpers:
parsing, both manifest trees (manifests/ and manifests-v2/), local listing, the PC copy path and the site profile filter."""
import hashlib
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import fleet_models as fm  # noqa: E402

HF = "hf.co/unsloth/Qwen3-4B-Instruct-2507-GGUF:UD-Q4_K_XL"


def put_model(store, path_parts, size, tree="manifests"):
    cfg = b'{"model_format":"gguf"}'
    layer = os.urandom(size)
    digs = []
    os.makedirs(os.path.join(store, "blobs"), exist_ok=True)
    for b in (cfg, layer):
        h = hashlib.sha256(b).hexdigest()
        open(os.path.join(store, "blobs", "sha256-" + h), "wb").write(b)
        digs.append((h, len(b)))
    m = {"schemaVersion": 2, "config": {"digest": "sha256:" + digs[0][0], "size": digs[0][1]},
         "layers": [{"digest": "sha256:" + digs[1][0], "size": digs[1][1]}]}
    mp = os.path.join(store, tree, *path_parts)
    os.makedirs(os.path.dirname(mp), exist_ok=True)
    raw = json.dumps(m).encode()
    open(mp, "wb").write(raw)
    return m, raw


class Names(unittest.TestCase):
    def test_parse_ref(self):
        self.assertEqual(fm.parse_ref("qwen3:4b"), ("registry.ollama.ai", "library", "qwen3", "4b"))
        self.assertEqual(fm.parse_ref("ornith:latest"), ("registry.ollama.ai", "library", "ornith", "latest"))
        self.assertEqual(fm.parse_ref(HF), ("hf.co", "unsloth", "Qwen3-4B-Instruct-2507-GGUF", "UD-Q4_K_XL"))
        self.assertEqual(fm.parse_ref("hf.co/unsloth/gemma-3-4b-it-GGUF"), ("hf.co", "unsloth", "gemma-3-4b-it-GGUF", "latest"))
        self.assertEqual(fm.parse_ref("ollama.com/library/qwen3:4b")[0], "registry.ollama.ai")
        self.assertEqual(fm.parse("qwen3:4b"), ("library", "qwen3", "4b"))          # old 3-tuple API unchanged

    def test_rejects_unsafe(self):
        for bad in ("hf.co/../x:1", "hf.co/a/..:x", "hf.co/a/b/c:1", "hf.co:80/a/b:1", "/etc/passwd", "Qwen3:4b", "", "hf.co/a/b:../x"):
            with self.assertRaises(ValueError, msg=bad):
                fm.parse_ref(bad)


class Store(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="fm-hosts-")

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def test_v2_tree_and_legacy_tree(self):
        put_model(self.d, ["hf.co", "unsloth", "Qwen3-4B-Instruct-2507-GGUF", "UD-Q4_K_XL"], 1000, tree="manifests-v2")
        put_model(self.d, ["registry.ollama.ai", "library", "qwen3", "4b"], 500)
        put_model(self.d, ["hf.co", "unsloth", "Llama-3.2-3B-Instruct-GGUF", "UD-Q4_K_XL"], 700)
        self.assertTrue(fm.have(self.d, HF))
        self.assertTrue(fm.have(self.d, "qwen3:4b"))
        self.assertTrue(fm.have(self.d, "hf.co/unsloth/Llama-3.2-3B-Instruct-GGUF:UD-Q4_K_XL"))
        self.assertFalse(fm.have(self.d, "hf.co/unsloth/Qwen3-8B-GGUF:UD-Q4_K_XL"))
        self.assertIn("manifests-v2", fm.manifest_path(self.d, HF))
        self.assertTrue(fm.write_path(self.d, HF).endswith(os.path.join("manifests", "hf.co", "unsloth", "Qwen3-4B-Instruct-2507-GGUF", "UD-Q4_K_XL")))
        names = {m["name"]: m["size"] for m in fm.local_models(self.d)}
        self.assertEqual(set(names), {HF, "qwen3:4b", "hf.co/unsloth/Llama-3.2-3B-Instruct-GGUF:UD-Q4_K_XL"})
        self.assertGreater(names[HF], 1000)

    def test_missing_blob_is_not_have(self):
        m, _ = put_model(self.d, ["hf.co", "unsloth", "Qwen3-4B-Instruct-2507-GGUF", "UD-Q4_K_XL"], 100, tree="manifests-v2")
        os.remove(os.path.join(self.d, "blobs", m["layers"][0]["digest"].replace(":", "-")))
        self.assertFalse(fm.have(self.d, HF))

    def test_registry_base(self):
        self.assertEqual(fm.registry_base("qwen3:4b"), ("https://registry.ollama.ai", "library/qwen3"))
        self.assertEqual(fm.registry_base(HF), ("https://hf.co", "unsloth/Qwen3-4B-Instruct-2507-GGUF"))


class PcCopy(unittest.TestCase):
    """pull_site: a PC copies an hf.co model from the site (manifest served by name, blobs by digest)."""

    def test_pull_site_hf_name(self):
        site = tempfile.mkdtemp(prefix="fm-site-")
        pc = tempfile.mkdtemp(prefix="fm-pc-")
        try:
            _, raw = put_model(site, ["hf.co", "unsloth", "Qwen3-4B-Instruct-2507-GGUF", "UD-Q4_K_XL"], 4096, tree="manifests-v2")
            seen = []

            class H(BaseHTTPRequestHandler):
                def log_message(self, *a):
                    pass

                def do_GET(self):
                    u = urllib.parse.urlparse(self.path)
                    if u.path == "/site/models/manifest":
                        name = urllib.parse.parse_qs(u.query)["name"][0]
                        seen.append(name)
                        body = open(fm.manifest_path(site, name), "rb").read() if fm.have(site, name) else None
                    else:
                        p = os.path.join(site, "blobs", os.path.basename(u.path))
                        body = open(p, "rb").read() if os.path.isfile(p) else None
                    if body is None:
                        self.send_response(404); self.send_header("Content-Length", "0"); self.end_headers(); return
                    self.send_response(200); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)

            srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                fm.pull_site(pc, HF, f"http://127.0.0.1:{srv.server_address[1]}", "t")
            finally:
                srv.shutdown()
            self.assertEqual(seen, [HF])
            self.assertTrue(fm.have(pc, HF))
            self.assertEqual(open(fm.write_path(pc, HF), "rb").read(), raw)   # legacy tree on the PC: every Ollama reads it
        finally:
            shutil.rmtree(site, ignore_errors=True)
            shutil.rmtree(pc, ignore_errors=True)


class SiteProfiles(unittest.TestCase):
    """The site's profile filter sizes hf.co models from the store (VRAM-fit rule) instead of treating them as unknown."""

    def test_config_for_sizes_hf_models(self):
        import fleet_site as fsite
        s = fsite.Site.__new__(fsite.Site)
        s.store = tempfile.mkdtemp(prefix="fm-prof-")
        try:
            put_model(s.store, ["hf.co", "unsloth", "Qwen3-4B-Instruct-2507-GGUF", "UD-Q4_K_XL"], 1000, tree="manifests-v2")
            self.assertLess(s._model_size(HF), 10 ** 18)
            self.assertTrue(s._have(HF))
        finally:
            shutil.rmtree(s.store, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
