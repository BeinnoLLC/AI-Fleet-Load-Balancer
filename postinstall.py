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
sys.path.insert(0, here)
import fleet_platform as fp  # noqa: E402
want = fp.site_dropin_text()
have = open(fp.SITE_DROPIN).read() if os.path.exists(fp.SITE_DROPIN) else None
changed = not os.path.exists(dst) or open(dst).read() != open(unit_src).read() or want != have
if want != have:   # cache drop-in follows FLEET_CACHE_DIR in the conf; removed again when unset
    if want is None:
        os.remove(fp.SITE_DROPIN)
    else:
        os.makedirs(os.path.dirname(fp.SITE_DROPIN), exist_ok=True)
        open(fp.SITE_DROPIN, "w").write(want)
if changed:
    if not os.path.exists(dst) or open(dst).read() != open(unit_src).read():
        shutil.copy(unit_src, dst)
        os.chmod(dst, 0o644)
    subprocess.run(["systemctl", "daemon-reload"], check=False)
subprocess.run(["systemctl", "enable", "--now", "openjev-fleet-site.service"], check=False)
try:
    fp.sync_token_copies()
except Exception:
    pass
if changed:
    subprocess.run(["systemctl", "restart", "openjev-fleet-site.service"], check=False)
# the self-update timer ships with the release too (2026-12-14: every 6 h instead of 15 min, still 3 min after boot)
timer_src = os.path.join(here, "fleet-pkg", "phase1", "openjev-fleet-update.timer")
timer_dst = "/etc/systemd/system/openjev-fleet-update.timer"
try:
    if os.path.exists(timer_src) and os.path.exists(timer_dst) and open(timer_dst).read() != open(timer_src).read():
        shutil.copy(timer_src, timer_dst)
        os.chmod(timer_dst, 0o644)
        subprocess.run(["systemctl", "daemon-reload"], check=False)
        # restart re-arms the timer with the new interval; the running update (our parent) is a separate unit
        subprocess.run(["systemctl", "restart", "openjev-fleet-update.timer"], check=False)
except OSError:
    pass
