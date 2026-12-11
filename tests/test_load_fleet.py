import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))


def test_load_against_mock_backend():
    r = subprocess.run([sys.executable, os.path.join(HERE, "load_test_fleet.py")],
                       capture_output=True, text=True, timeout=180)
    assert r.returncode == 0, r.stdout[-3000:] + r.stderr[-3000:]
