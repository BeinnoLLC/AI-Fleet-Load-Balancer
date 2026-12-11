#!/usr/bin/env python3
"""Run as root by the updater after a release is swapped in (and by `fleetctl site enable`): installs/refreshes the
site-service unit. Idempotent. Does nothing off Linux/systemd."""
import os
import shutil
import subprocess
import sys

here = os.path.dirname(os.path.abspath(__file__))
unit_src = os.path.join(here, "fleet-pkg", "phase2", "openjev-fleet-site.service")
dst = "/etc/systemd/system/openjev-fleet-site.service"
if os.name != "posix" or os.geteuid() != 0 or os.environ.get("FLEET_NO_POSTINSTALL") or not os.path.exists("/run/systemd/system") or not os.path.exists(unit_src):
    sys.exit(0)
changed = not os.path.exists(dst) or open(dst).read() != open(unit_src).read()
if changed:
    shutil.copy(unit_src, dst)
    os.chmod(dst, 0o644)
    subprocess.run(["systemctl", "daemon-reload"], check=False)
subprocess.run(["systemctl", "enable", "--now", "openjev-fleet-site.service"], check=False)
if changed:
    subprocess.run(["systemctl", "restart", "openjev-fleet-site.service"], check=False)
