"""Paths, config and host facts shared by the controller / node tools (stdlib only)."""
from __future__ import annotations

import os
import shutil
import socket
import subprocess
import time

IS_WIN = os.name == "nt"
APP_ROOT = os.environ.get("FLEET_APP_ROOT") or (r"C:\ProgramData\OpenJevFleet" if IS_WIN else "/opt/openjev-fleet")
DATA_DIR = os.environ.get("FLEET_DATA_DIR") or (os.path.join(APP_ROOT, "data") if IS_WIN else "/var/lib/openjev-fleet")
CONF_FILE = os.environ.get("FLEET_CONF") or (os.path.join(APP_ROOT, "site.env") if IS_WIN else "/etc/openjev/site.env")
SERVICE_PREFIX = "openjev-fleet-"


def load_conf(path: str | None = None) -> dict:
    """KEY=VALUE file (optionally `export KEY=...`, quotes stripped) overlaid by the environment for FLEET_* keys."""
    cfg: dict = {}
    path = path or CONF_FILE
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                if line.startswith("export "):
                    line = line[7:]
                k, v = line.split("=", 1)
                v = v.strip()
                if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
                    v = v[1:-1]
                cfg[k.strip()] = v
    except OSError:
        pass
    for k, v in os.environ.items():
        if k.startswith("FLEET_") or k in ("CF_ACCESS_CLIENT_ID", "CF_ACCESS_CLIENT_SECRET"):
            cfg[k] = v
    return cfg


def write_private(path: str, text: str) -> None:
    """Atomic write, mode 0600 (no secrets ever world-readable, even briefly)."""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = f"{path}.tmp.{os.getpid()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def _run(args, timeout=4) -> str:
    try:
        return subprocess.run(args, capture_output=True, text=True, timeout=timeout).stdout.strip()
    except Exception:
        return ""


def tailscale_ip() -> str | None:
    out = _run(["tailscale", "ip", "-4"])
    return out.splitlines()[0] if out else None


def host_stats(extra_paths=()) -> dict:
    st: dict = {"hostname": socket.gethostname(), "ts": time.time()}
    try:
        with open("/proc/uptime") as fh:
            st["uptime_s"] = int(float(fh.read().split()[0]))
    except OSError:
        pass
    try:
        st["load"] = [round(x, 2) for x in os.getloadavg()]
    except (OSError, AttributeError):
        pass
    disks = {}
    for p in ("/", DATA_DIR, APP_ROOT, *extra_paths):
        try:
            u = shutil.disk_usage(p)
            disks[p] = {"total_gb": round(u.total / 1e9, 1), "free_gb": round(u.free / 1e9, 1)}
        except OSError:
            pass
    st["disk"] = disks
    try:
        st["root_free_mb"] = int(shutil.disk_usage("/").free // (1024 * 1024))   # exact; disk[...] is rounded to 0.1 GB
    except OSError:
        pass
    try:
        mem = {}
        with open("/proc/meminfo") as fh:
            for line in fh:
                k, v = line.split(":", 1)
                if k in ("MemTotal", "MemAvailable"):
                    mem[k] = int(v.split()[0]) // 1024
        st["mem_mb"] = {"total": mem.get("MemTotal"), "available": mem.get("MemAvailable")}
    except (OSError, ValueError):
        pass
    return st


def service_restart(name: str) -> bool:
    """Restart openjev-fleet-<name> (systemd) - callers run as root."""
    if IS_WIN:
        return False
    return subprocess.run(["systemctl", "restart", f"{SERVICE_PREFIX}{name}"], capture_output=True).returncode == 0


def service_active(name: str) -> bool:
    if IS_WIN:
        return False
    return subprocess.run(["systemctl", "is-active", "--quiet", f"{SERVICE_PREFIX}{name}"]).returncode == 0


SITE_DROPIN = "/etc/systemd/system/openjev-fleet-site.service.d/cache.conf"


def site_dropin_text(cfg: dict | None = None) -> str | None:
    """systemd drop-in for the site unit when FLEET_CACHE_DIR is set (mount ordering + write access); None otherwise."""
    d = (cfg if cfg is not None else load_conf()).get("FLEET_CACHE_DIR", "").strip()
    if not d or not d.startswith("/") or any(c in d for c in " \t\n\"'"):
        return None
    return f"[Unit]\nRequiresMountsFor={d}\n\n[Service]\nReadWritePaths={d}\n"


def sync_token_copies(cfg: dict | None = None) -> list:
    """FLEET_API_TOKEN_READERS=user[,user2]: keep a 0400 copy of the local-API token, owned by each user, so a service
    running as that user (the Swarm app) can read it without sudo. First user -> api.token.swarm, others -> api.token.swarm.<user>.
    Runs as root (or for the caller's own uid). Returns the files written."""
    import pwd
    import re
    cfg = cfg if cfg is not None else load_conf()
    src = os.environ.get("FLEET_API_TOKEN_FILE") or os.path.join(os.path.dirname(CONF_FILE), "api.token")
    users = [u for u in re.split(r"[,\s]+", cfg.get("FLEET_API_TOKEN_READERS", "")) if re.fullmatch(r"[a-z_][a-z0-9_.-]*", u)]
    out = []
    if IS_WIN or not users or not os.path.isfile(src):
        return out
    token = open(src).read()
    for i, u in enumerate(users):
        try:
            pw = pwd.getpwnam(u)
        except KeyError:
            continue
        if os.geteuid() != 0 and pw.pw_uid != os.geteuid():
            continue
        dst = os.path.join(os.path.dirname(src), "api.token.swarm" + ("" if i == 0 else "." + u))
        try:
            st = os.stat(dst)
            if st.st_uid == pw.pw_uid and (st.st_mode & 0o777) == 0o400 and open(dst).read() == token:
                out.append(dst)
                continue
        except OSError:
            pass
        tmp = f"{dst}.tmp.{os.getpid()}"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o400)
        with os.fdopen(fd, "w") as fh:
            fh.write(token)
        if os.geteuid() == 0:
            os.chown(tmp, pw.pw_uid, pw.pw_gid)
        os.replace(tmp, dst)
        out.append(dst)
    return out
