"""Every release channel must carry every repo module its files import.

2026-12-14: the site-controller bundle shipped without fleet_site_pcmodels.py, so the cafe controller
crashed on start after an auto-published release. This walks the imports of every bundled .py file
(transitively) and fails when a module that lives in the repo is not in the channel's file list.
"""
import ast
import os
import subprocess
import sys
import tempfile
import zipfile

import pytest

import fleet_update as fu

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _local_imports(path):
    tree = ast.parse(open(path, encoding="utf-8").read(), path)
    out = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            out.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            out.add(node.module.split(".")[0])
    return {m for m in out if os.path.isfile(os.path.join(ROOT, m + ".py"))}


@pytest.mark.parametrize("channel", sorted(fu.CHANNELS))
def test_bundle_carries_every_local_import(channel):
    files = set(fu.CHANNELS[channel])
    missing = {}
    for f in sorted(files):
        if not f.endswith(".py") or "/" in f:
            continue
        for mod in _local_imports(os.path.join(ROOT, f)):
            if mod + ".py" not in files:
                missing.setdefault(mod + ".py", []).append(f)
    assert not missing, f"{channel} bundle lacks modules its files import: {missing}"


@pytest.mark.parametrize("channel", sorted(fu.CHANNELS))
def test_bundle_files_exist(channel):
    for f in fu.CHANNELS[channel]:
        if f == "VERSION":
            continue
        assert os.path.isfile(os.path.join(ROOT, f)), f"{channel}: {f} is listed but missing from the repo"


def test_site_controller_bundle_imports_in_isolation():
    """Copy only the bundled files to an empty dir and import the entry modules with a bare interpreter."""
    files = [f for f in fu.CHANNELS["site-controller"] if f != "VERSION"]
    with tempfile.TemporaryDirectory() as d:
        for f in files:
            dst = os.path.join(d, f)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            with open(os.path.join(ROOT, f), "rb") as src, open(dst, "wb") as out:
                out.write(src.read())
        mods = [f[:-3] for f in files if f.endswith(".py") and "/" not in f]
        code = "import sys; sys.path.insert(0, '.')\n" + "\n".join(f"import {m}" for m in mods)
        r = subprocess.run([sys.executable, "-I", "-c", code], cwd=d, capture_output=True, text=True, timeout=60)
        assert r.returncode == 0, r.stderr[-800:]


def test_site_health_requires_a_stable_site_service():
    import time as _t
    end = _t.time() + 0.3
    assert fu.site_health(end, expected=lambda: False, active=lambda: False) is True        # not a site machine
    assert fu.site_health(end, stable_s=0.05, expected=lambda: True, active=lambda: True, sleep=lambda s: _t.sleep(0.02)) is True
    assert fu.site_health(_t.time() + 0.2, stable_s=0.05, expected=lambda: True, active=lambda: False, sleep=lambda s: _t.sleep(0.02)) is False
    flips = iter([True, False] * 50)                                                          # crash loop: never stable
    assert fu.site_health(_t.time() + 0.3, stable_s=0.2, expected=lambda: True, active=lambda: next(flips), sleep=lambda s: _t.sleep(0.02)) is False
