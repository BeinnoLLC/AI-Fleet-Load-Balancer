"""A subprocess-local nvidia-smi fake for front integration tests."""

import os
import pathlib
import sys


def install(directory, env, *, used_mb=500, total_mb=16384, name="NVIDIA GeForce RTX 3090"):
    bindir = pathlib.Path(directory) / "fake-gpu-bin"
    bindir.mkdir(exist_ok=True)
    script = bindir / "nvidia-smi"
    script.write_text(f"#!{sys.executable}\nprint('0, {name}, 1, {used_mb}, {total_mb}, 45, 80, 350')\n")
    script.chmod(0o755)
    env["PATH"] = str(bindir) + os.pathsep + env.get("PATH", "")
    return env
