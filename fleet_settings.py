"""Fleet settings: the one place on the dashboard to see (and, from the LAN, change) the fleet's configuration.

GET  /gpu/settings          every setting: id, label, group, current value, source file, a short description, whether it
                            can be written here, needs_restart, needs_sudo (the command to run when it cannot), warnings.
POST /gpu/settings/{id}     write one setting (LAN / loopback only, never through Cloudflare: fleet_modelctl.manage_allowed).
                            Writes are validated, atomic (temp file + rename), never inside the git checkout (policy files go to the state
                            dir; {"reset": true, "confirm": true} goes back to the repo default) and audited (events.db kind "settings" with
                            who / what / when, plus the hub's audit.log).

Writable here
  host_models        host-models.json (state copy, see host_models.py): per-machine enable / disable lists and pins (one machine per write)
  models_txt         models.txt (state copy): the canonical model set fleet-sync pulls ({"add": [...]} / {"remove": [...]}; comments kept)
  autopublish_timer  fleet-autopublish.timer interval (the fleet's release / update check): a user-unit drop-in plus
                     `systemctl --user daemon-reload` and a timer restart; no sudo. Only 6 h, 12 h or 24 h: update checks
                     run every 6 h, never more often.
  fleet_hosts        fleet_hosts.json per host: route, slots, max_model_gb, mode, user_yield {enabled, minutes, idle_s,
                     inflight_abort_s} (validated; tokens and other keys are kept and never shown). route / slots /
                     max_model_gb apply on the monitor's next poll (mtime reload); mode and user_yield need a front restart.
  site_settings      cafe site settings (asset_canary and the other site_settings keys): queued as the signed
                     site_settings op to the site controller; applied when the VM runs it.
Read-only here (with where to change it)
  model_sync_schedule  the Hermes cron job that runs fleet/fleet-cron.sh (model downloads); warns below hourly
  hermes_fleet_sync_timer  hermes-fleet-sync.timer (Hermes bot regeneration; it does not download models)
  version_checks     node agents' FLEET_VERSION_CHECK_S and the site VM's update timer
  ollama_versions    the Ollama daemon version of every home host (GET /api/version) and every cafe PC (site state);
                     on this host also the installed client binary, flagged "restart pending" when they differ.
                     Binary upgrades are never done by fleet-sync any more (JEV_UPDATE_OLLAMA=0); the command is shown.
  fleet_versions     fleet code release per home host vs the latest published channel, "behind by N", last update check
  store_health       each home model store (FLEET_MODEL_STORES): writable, % used (>95% flagged); local stores only
  admission_knobs    admission / queue / yield environment of the front (read-only, with the file it comes from)
  strata             Strata upstream / model / tag of this front
  front_tunables     Environment= of ollama-openjev-front and its drop-ins (needs sudo; secrets masked)
"""

import asyncio
import json
import logging
import os
import re
import subprocess
import time

import host_models as hmod

log = logging.getLogger(__name__)

REPO_DIR = os.path.dirname(os.path.abspath(__file__))
SECRET_KEY_RE = re.compile(r"(?i)token|secret|passw|key|cred|auth")
AUTOPUBLISH_CHOICES = {"6h": "6h", "12h": "12h", "24h": "24h"}
INTERVAL_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(s|sec|m|min|h|hr|d|day)?\s*$", re.I)


HOST_EDIT_KEYS = ("route", "slots", "capacity_mode", "max_model_gb", "mode", "user_yield")
YIELD_EDIT_KEYS = ("enabled", "minutes", "idle_s", "inflight_abort_s")
HOST_SHOW_KEYS = ("name", "url", "mode", "role", "route", "secondary", "slots", "capacity_mode", "max_model_gb", "max_model_hard", "gpu_index", "ctx_fit", "user_yield")
ADMISSION_ENV = re.compile(r"^(JEV_QUEUE|JEV_BUSY|JEV_PROXY|FLEET_(MAX|MIN|FAIL|ADMISSION|YIELD|REQUEST|QUEUE|SLOT)|USER_YIELD|GPU_)")
OLLAMA_UPGRADE_CMD = "sudo /usr/local/sbin/ollama-update && sudo systemctl restart ollama   # only when the host is idle"


def _p(env: str, default: str) -> str:
    return os.environ.get(env) or default


def models_txt_path() -> str:
    """The active models.txt (state copy if present, else the repo default)."""
    return hmod.active_path("models.txt")


def host_models_path() -> str:
    return hmod.active_path("host-models.json")


def copy_info(name: str) -> dict:
    src = hmod.active_source(name)
    return {"active": hmod.active_path(name), "source": src, "repo_default": hmod.repo_default(name), "state_copy": hmod.state_copy(name),
            "note": {"state": "dashboard copy in the state dir (not in git); 'reset to repo default' moves it aside",
                     "repo": "repo default (tracked); the first change creates the state copy",
                     "env": "explicit file from the environment"}[src]}


def systemd_user_dir() -> str:
    return _p("FLEET_SYSTEMD_USER_DIR", os.path.expanduser("~/.config/systemd/user"))


def front_unit_dir() -> str:
    return _p("FLEET_FRONT_UNIT_DIR", "/etc/systemd/system")


def hermes_home() -> str:
    return _p("FLEET_HERMES_HOME", os.path.expanduser("~/.hermes"))


def seconds(v) -> float | None:
    """'6h' / '15min' / '360m' / '3600' -> seconds (systemd-ish, one unit)."""
    m = INTERVAL_RE.match(str(v or ""))
    if not m:
        return None
    n, u = float(m.group(1)), (m.group(2) or "s").lower()
    return n * {"s": 1, "sec": 1, "m": 60, "min": 60, "h": 3600, "hr": 3600, "d": 86400, "day": 86400}[u]


def human(sec) -> str:
    if sec is None:
        return "unknown"
    if sec % 86400 == 0:
        return f"{int(sec // 86400)} d"
    if sec % 3600 == 0:
        return f"{int(sec // 3600)} h"
    if sec % 60 == 0:
        return f"{int(sec // 60)} min"
    return f"{int(sec)} s"


# ---------------------------------------------------------------- models.txt
def read_models_txt(path=None) -> list:
    path = path or models_txt_path()
    try:
        return hmod.read_catalogue(path)
    except OSError:
        return []


def edit_models_txt(add=None, remove=None, path=None) -> dict:
    """Append new refs at the end / drop exact lines (case-insensitive, ':latest' normalised); comments and order kept.
    Written to the state copy (seeded from the repo default on first write), never into the git checkout."""
    import fleet_models as fm
    add = [str(x).strip() for x in (add or []) if str(x).strip()]
    remove = [str(x).strip() for x in (remove or []) if str(x).strip()]
    if not add and not remove:
        raise ValueError("give add: [...] and/or remove: [...]")
    for x in add:
        fm.parse_ref(x)                      # raises ValueError on a bad name
        if hmod._GLOB.search(x) or ":cloud" in x.lower() or x.lower().endswith("-cloud"):
            raise ValueError(f"{x!r}: a concrete local model ref is needed (no globs, no cloud models)")
    path = path or hmod.writable_path("models.txt")
    with open(path + ".lock", "a") as lk:
        import fcntl
        fcntl.flock(lk, fcntl.LOCK_EX)
        try:
            lines = open(path, encoding="utf-8").read().splitlines()
        except FileNotFoundError:
            lines = []
        rm = {hmod.norm(x) for x in remove}
        kept, removed = [], []
        for ln in lines:
            ref = ln.split("#", 1)[0].strip()
            if ref and hmod.norm(ref) in rm:
                removed.append(ref)
                continue
            kept.append(ln)
        have = {hmod.norm(ln.split("#", 1)[0].strip()) for ln in kept if ln.split("#", 1)[0].strip()}
        added = []
        for x in add:
            if hmod.norm(x) not in have:
                kept.append(x)
                have.add(hmod.norm(x))
                added.append(x)
        missing = sorted(rm - {hmod.norm(r) for r in removed})
        if added or removed:
            hmod.atomic_write_text(path, "\n".join(kept) + "\n")
    return {"added": added, "removed": removed, "not_found": missing}


# ---------------------------------------------------------------- systemd user timers (read; drop-in write)
def timer_interval(name: str, unit_dir=None) -> dict:
    """OnUnitActiveSec / OnCalendar of a user timer from its unit file and drop-ins (last assignment wins)."""
    unit_dir = unit_dir or systemd_user_dir()
    files = [os.path.join(unit_dir, name)]
    dd = os.path.join(unit_dir, name + ".d")
    if os.path.isdir(dd):
        files += [os.path.join(dd, f) for f in sorted(os.listdir(dd)) if f.endswith(".conf")]
    out = {"unit": name, "files": [], "OnUnitActiveSec": None, "OnCalendar": None, "installed": os.path.isfile(files[0])}
    for f in files:
        try:
            txt = open(f, encoding="utf-8").read()
        except OSError:
            continue
        out["files"].append(f)
        for k in ("OnUnitActiveSec", "OnCalendar"):
            for m in re.finditer(r"(?m)^[ \t]*" + k + r"[ \t]*=[ \t]*(.*?)[ \t]*$", txt):
                out[k] = m.group(1) or None          # an empty assignment resets
    out["seconds"] = seconds(out["OnUnitActiveSec"]) if out["OnUnitActiveSec"] else None
    return out


def _user_env() -> dict:
    uid = os.getuid()
    env = dict(os.environ)
    env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{uid}")
    env.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path=/run/user/{uid}/bus")
    return env


def run_systemctl_user(*args) -> tuple[int, str]:
    try:
        p = subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True, timeout=30, env=_user_env())
        return p.returncode, (p.stdout + p.stderr).strip()[:300]
    except Exception as e:  # noqa: BLE001
        return 1, f"{type(e).__name__}: {e}"[:300]


def write_timer_dropin(name: str, interval: str, unit_dir=None, runner=None) -> dict:
    unit_dir = unit_dir or systemd_user_dir()
    dd = os.path.join(unit_dir, name + ".d")
    os.makedirs(dd, exist_ok=True)
    path = os.path.join(dd, "50-fleet-dashboard.conf")
    hmod.atomic_write_text(path, "# written by the fleet dashboard Settings tab (fleet_settings.py); delete this file to go back to the unit's value\n"
                                 f"[Timer]\nOnUnitActiveSec=\nOnUnitActiveSec={interval}\n")
    runner = runner or run_systemctl_user
    rc1, out1 = runner("daemon-reload")
    rc2, out2 = runner("restart", name) if rc1 == 0 else (1, "skipped: daemon-reload failed")
    return {"dropin": path, "daemon_reload": {"rc": rc1, "out": out1}, "restart": {"rc": rc2, "out": out2}}


# ---------------------------------------------------------------- Hermes cron (read-only)
def hermes_cron_job(name="ollama-fleet-sync", home=None) -> dict | None:
    p = os.path.join(home or hermes_home(), "cron", "jobs.json")
    try:
        d = json.load(open(p, encoding="utf-8"))
    except (OSError, ValueError):
        return None
    jobs = d if isinstance(d, list) else (d.get("jobs") if isinstance(d, dict) else None)
    if isinstance(jobs, dict):
        jobs = list(jobs.values())
    for j in jobs or []:
        if isinstance(j, dict) and (j.get("name") == name or j.get("script") == name + ".sh"):
            sch = j.get("schedule") or {}
            mins = sch.get("minutes") if isinstance(sch, dict) else None
            return {"source": p, "id": j.get("id"), "enabled": j.get("enabled"), "display": j.get("schedule_display") or (sch.get("display") if isinstance(sch, dict) else None),
                    "seconds": float(mins) * 60 if isinstance(mins, (int, float)) else None, "next_run_at": j.get("next_run_at"), "script": j.get("script")}
    return None


# ---------------------------------------------------------------- front unit (read-only, secrets masked)
def front_env(unit="ollama-openjev-front.service", unit_dir=None) -> dict:
    unit_dir = unit_dir or front_unit_dir()
    files = [os.path.join(unit_dir, unit)]
    dd = os.path.join(unit_dir, unit + ".d")
    if os.path.isdir(dd):
        files += [os.path.join(dd, f) for f in sorted(os.listdir(dd)) if f.endswith(".conf")]
    env, src, envfiles = {}, {}, []
    for f in files:
        try:
            txt = open(f, encoding="utf-8").read()
        except OSError:
            continue
        for m in re.finditer(r"(?m)^[ \t]*Environment[ \t]*=[ \t]*(.*?)[ \t]*$", txt):
            for item in re.findall(r'"[^"]*"|\S+', m.group(1)):
                item = item.strip('"')
                k, _, v = item.partition("=")
                if not k:
                    continue
                env[k] = "(set, hidden)" if SECRET_KEY_RE.search(k) and v else v
                src[k] = f
        for m in re.finditer(r"(?m)^[ \t]*EnvironmentFile[ \t]*=[ \t]*(.*?)[ \t]*$", txt):
            envfiles.append(m.group(1))
    return {"env": env, "source": src, "environment_files": envfiles, "files": [f for f in files if os.path.isfile(f)]}


# ---------------------------------------------------------------- strata (read-only)
def strata_info() -> dict:
    up = os.environ.get("STRATA_UPSTREAM")
    srcf = os.path.join(REPO_DIR, "strata_upstream.txt")
    if not up:
        try:
            up = open(srcf, encoding="utf-8").read().strip() or None
        except OSError:
            up = None
    return {"upstream": up or "http://127.0.0.1:8090 (default)", "model": os.environ.get("STRATA_MODEL", "qwen3.8-flash-next"),
            "tag": os.environ.get("STRATA_OLLAMA_TAG", "strata:latest"),
            "prompt_cap": None, "idle_unload": None,
            "note": "prompt cap and idle unload live in the Strata server's own config, not in this front: not shown yet"}


# ---------------------------------------------------------------- site settings (signed op)
def site_settings_known(commands: list) -> dict:
    """Newest settings the site reported back (a done site_settings op returns them)."""
    best = None
    for c in commands or []:
        if c.get("op") == "site_settings" and c.get("status") == "done":
            st = ((c.get("result") or {}).get("result") or {}).get("settings")
            if isinstance(st, dict) and (best is None or (c.get("queued") or 0) > (best["at"] or 0)):
                best = {"values": st, "at": c.get("queued"), "cmd": c.get("id")}
    return best or {"values": None, "at": None, "cmd": None}


# ---------------------------------------------------------------- fleet_hosts.json (per-host keys)
def fleet_hosts_path() -> str:
    return _p("FLEET_HOSTS_FILE", os.path.join(REPO_DIR, "fleet_hosts.json"))


def _hosts_list(raw):
    return raw.get("hosts", []) if isinstance(raw, dict) else raw


def read_fleet_hosts(path=None) -> list:
    """Per host only the keys the Settings tab shows (never a token, ssh target or other secret)."""
    raw = json.load(open(path or fleet_hosts_path(), encoding="utf-8"))
    out = []
    for h in _hosts_list(raw) or []:
        if isinstance(h, dict):
            out.append({k: h[k] for k in HOST_SHOW_KEYS if k in h})
    return out


def validate_host_set(vals) -> dict:
    if not isinstance(vals, dict) or not vals:
        raise ValueError("set needs {key: value} with keys from " + ", ".join(HOST_EDIT_KEYS))
    out = {}
    for k, v in vals.items():
        if k not in HOST_EDIT_KEYS:
            raise ValueError(f"{k} cannot be changed here (allowed: {', '.join(HOST_EDIT_KEYS)})")
        if k == "route":
            if not isinstance(v, bool):
                raise ValueError("route must be true or false")
        elif k == "slots":
            if isinstance(v, bool) or not isinstance(v, int) or not 1 <= v <= 32:
                raise ValueError("slots must be an integer 1..32")
        elif k == "capacity_mode":
            if v not in ("auto", "fixed"):
                raise ValueError("capacity_mode must be auto or fixed")
        elif k == "max_model_gb":
            if v is not None and (isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 < v <= 200):
                raise ValueError("max_model_gb must be a number of GB (0..200] or null")
        elif k == "mode":
            if v not in ("pull", "push"):
                raise ValueError("mode must be pull or push")
        elif k == "user_yield":
            if not isinstance(v, dict) or any(x not in YIELD_EDIT_KEYS for x in v):
                raise ValueError("user_yield accepts " + ", ".join(YIELD_EDIT_KEYS))
            if "enabled" in v and not isinstance(v["enabled"], bool):
                raise ValueError("user_yield.enabled must be true or false")
            for x, lo, hi in (("minutes", 1, 240), ("idle_s", 10, 3600)):
                if x in v and (isinstance(v[x], bool) or not isinstance(v[x], (int, float)) or not lo <= v[x] <= hi):
                    raise ValueError(f"user_yield.{x} must be {lo}..{hi}")
            if "inflight_abort_s" in v and v["inflight_abort_s"] is not None and (
                    isinstance(v["inflight_abort_s"], bool) or not isinstance(v["inflight_abort_s"], (int, float)) or not 0 <= v["inflight_abort_s"] <= 600):
                raise ValueError("user_yield.inflight_abort_s must be null or 0..600")
        out[k] = v
    return out


def set_fleet_host(name, vals, path=None) -> tuple[bool, dict]:
    """Change validated keys of one host entry; every other key (tokens included) is kept. Atomic + locked."""
    import fcntl
    vals = validate_host_set(vals)
    path = path or fleet_hosts_path()
    with open(path + ".lock", "a") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        raw = json.load(open(path, encoding="utf-8"))
        h = next((x for x in _hosts_list(raw) or [] if isinstance(x, dict) and x.get("name") == name), None)
        if h is None:
            raise ValueError(f"unknown host {name!r}")
        old = {k: h.get(k) for k in vals}
        for k, v in vals.items():
            if k == "user_yield":
                uy = dict(h.get("user_yield") or {})
                uy.update(v)
                h["user_yield"] = uy
            elif v is None:
                h.pop(k, None)
            else:
                h[k] = v
        new = {k: h.get(k) for k in vals}
        changed = old != new
        if changed:
            import shutil
            shutil.copy2(path, path + ".bak")        # previous version kept next to it (untracked file, key order preserved)
            hmod.atomic_write_text(path, json.dumps(raw, indent=2, ensure_ascii=False) + "\n")
    restart = sorted(k for k in vals if k in ("mode", "user_yield"))
    return changed, {"old": old, "new": new, "needs_restart": restart}


# ---------------------------------------------------------------- store health / ollama client / git
def store_health(stores_raw: str | None = None, local_ips=None) -> list:
    import socket
    raw = stores_raw if stores_raw is not None else __import__("fleet_modelctl").fleet_env_value("FLEET_MODEL_STORES")
    try:
        ips = set(local_ips) if local_ips is not None else set(subprocess.run(["hostname", "-I"], capture_output=True, text=True, timeout=5).stdout.split())
    except Exception:  # noqa: BLE001
        ips = set()
    ips |= {"127.0.0.1", socket.gethostname()}
    out = []
    for item in [x for x in (raw or "").split(";") if x.strip()]:
        host, _, path = item.partition("=")
        host, path = host.strip(), path.strip()
        row = {"host": host, "store": path, "local": host in ips, "used_pct": None, "free_gb": None, "writable": None, "flags": []}
        if row["local"]:
            try:
                st = os.statvfs(path)
                total = st.f_blocks * st.f_frsize
                row["free_gb"] = round(st.f_bavail * st.f_frsize / 1e9, 1)
                row["used_pct"] = round(100.0 * (1 - st.f_bavail / st.f_blocks), 1) if st.f_blocks else None
                row["writable"] = os.access(os.path.join(path, "blobs"), os.W_OK) and not (st.f_flag & os.ST_RDONLY)
                if total and row["used_pct"] is not None and row["used_pct"] > 95:
                    row["flags"].append(f"{row['used_pct']}% full")
                if not row["writable"]:
                    row["flags"].append("read-only")
            except OSError as e:
                row["flags"].append(f"unreadable: {e.strerror}")
        else:
            row["flags"].append("remote: checked by fleet-sync each run (see ~/.hermes/fleet-sync.log)")
        out.append(row)
    return out


def ollama_client_version() -> str | None:
    """Installed ollama binary on this host (client-only call: no daemon is contacted)."""
    try:
        p = subprocess.run(["ollama", "-v"], capture_output=True, text=True, timeout=10,
                           env=dict(os.environ, OLLAMA_HOST="127.0.0.1:9"))
    except Exception:  # noqa: BLE001
        return None
    m = re.search(r"client version is\s+(\S+)", p.stdout + p.stderr) or re.search(r"ollama version is\s+(\S+)", p.stdout + p.stderr)
    return m.group(1) if m else None


def git_behind(commit: str | None, latest: str | None, repo=None) -> int | None:
    if not commit or not latest or not re.fullmatch(r"[0-9a-f]{7,40}", str(commit)) or not re.fullmatch(r"[0-9a-f]{7,40}", str(latest)):
        return None
    try:
        p = subprocess.run(["git", "-C", repo or REPO_DIR, "rev-list", "--count", f"{commit}..{latest}"], capture_output=True, text=True, timeout=10)
        return int(p.stdout.strip()) if p.returncode == 0 else None
    except Exception:  # noqa: BLE001
        return None


# ---------------------------------------------------------------- routes
def register(app, state: dict, events=None, fleet_state_fn=None, matrix_fn=None, refuse=None, who=None, mk_client=None,
             site_node_fn=None, read_refuse=None):
    """Mounted by fleet_modelctl.register (shares its LAN guard, matrix and HTTP client)."""
    from fastapi import Request
    from fastapi.responses import JSONResponse
    import fleet_remote as fr

    # The wizard owns only its new routes/tables. Existing setting handlers
    # below remain the source of truth for legacy settings.
    try:
        import fleet_settings_wizard
        db_path = getattr(events, "db_path", os.path.join(hmod.state_dir(), "events.db"))
        fleet_settings_wizard.register(app, state, events, db_path, refuse, who, matrix_fn, fleet_state_fn, site_node_fn,
                                       read_refuse=read_refuse)
    except Exception as e:  # noqa: BLE001
        try:
            from fleet_nas_jobs import scrub_text
            detail = scrub_text(f"{type(e).__name__}: {e}")
        except Exception:  # noqa: BLE001
            detail = type(e).__name__
        log.error("fleet_settings_wizard not mounted: %s", detail)

    def fst():
        return fleet_state_fn() if fleet_state_fn else getattr(app.state, "fleet", None)

    def site_node():
        return site_node_fn() if site_node_fn else "medianet-vm"

    def audit(req, sid, what):
        txt = f"setting {sid}: {what}"[:500]
        if events is not None:
            try:
                events.log("settings", path=str(req.url.path), client=who(req) if who else None, why=txt)
            except Exception:  # noqa: BLE001
                pass
        f = fst()
        if f is not None and hasattr(f, "audit"):
            try:
                f.audit("fleet_setting", setting=sid, by=who(req) if who else None, detail=str(what)[:300])
            except Exception:  # noqa: BLE001
                pass

    async def ollama_versions():
        out = []
        m = await matrix_fn() if matrix_fn else {"_cols": []}
        cols = [c for c in m.get("_cols") or [] if c.get("kind") == "ollama" and c.get("base")]

        async def one(c, client):
            hdr = {"x-fleet-hop": "1"} if c.get("hop") else {}
            try:
                r = await asyncio.wait_for(client.get(f"{c['base']}/api/version", headers=hdr), 4)
                v = (r.json() or {}).get("version") if r.status_code == 200 else None
                return {"host": c["id"], "machine": c.get("machine"), "version": v, "error": None if v else f"HTTP {r.status_code}"}
            except Exception as e:  # noqa: BLE001
                return {"host": c["id"], "machine": c.get("machine"), "version": None, "error": type(e).__name__}
        if mk_client and cols:
            async with mk_client() as client:
                out = list(await asyncio.gather(*(one(c, client) for c in cols)))
        client_v = await asyncio.to_thread(ollama_client_version)
        for row, c in zip(out, cols):
            row["self"] = bool(c.get("is_self")) or c.get("base", "").startswith(("http://127.0.0.1", "http://localhost"))
            row["client"] = client_v if row["self"] else None
            row["restart_pending"] = bool(row["self"] and client_v and row["version"] and client_v != row["version"])
            row["upgrade"] = OLLAMA_UPGRADE_CMD if row["self"] else "run on that host: " + OLLAMA_UPGRADE_CMD
        gpu = state.get("gpu")
        for mem in (((getattr(gpu, "state", None) or {}).get(site_node()) or {}).get("members") or []):
            if isinstance(mem, dict) and isinstance(mem.get("name"), str) and not str(mem.get("node_id") or "").startswith("gizmo:"):
                out.append({"host": mem["name"], "machine": "cafe PC", "version": mem.get("ollama_version"),
                            "error": None if mem.get("ollama_version") else "not reported"})
        return out

    def site_cmds():
        f = fst()
        if f is None:
            return None
        try:
            return f.commands(node=site_node(), n=200)
        except Exception:  # noqa: BLE001
            return None

    def entry(sid, label, group, source, description, value, writable=False, needs_restart=False, needs_sudo=None,
              warnings=None, schema=None, copy=None):
        return {"id": sid, "label": label, "group": group, "source": source, "description": description, "value": value,
                "writable": writable, "needs_restart": needs_restart, "needs_sudo": needs_sudo, "warnings": warnings or [],
                "schema": schema, "copy": copy}

    async def fleet_versions():
        rows = []
        try:
            import dashboard_api as da
        except Exception:  # noqa: BLE001
            return [{"host": "?", "error": "dashboard_api not importable"}]
        m = await matrix_fn() if matrix_fn else {"_cols": []}
        seen = set()
        for c in m.get("_cols") or []:
            if c.get("kind") not in ("ollama", "push", "llama_server"):
                continue
            mach = c.get("machine") or c["id"]
            if mach in seen:
                continue
            seen.add(mach)
            try:
                rel = da.home_release({"name": c["id"], "machine": mach, "is_self": c.get("base", "").startswith("http://127.0.0.1")}, fst())
            except Exception as e:  # noqa: BLE001
                rel = {"error": type(e).__name__}
            r = {"host": c["id"], "machine": mach, **{k: rel.get(k) for k in ("role", "channel", "installed", "commit", "latest", "latest_commit", "last_check")}}
            r["behind"] = await asyncio.to_thread(git_behind, rel.get("commit"), rel.get("latest_commit"))
            if rel.get("channel") and not rel.get("last_check"):
                r["note"] = ("no auto-update installed: run fleet/autoupdate/install-vulcan.sh with sudo" if mach == "vulcan"
                             else "no update check seen since the hub started")
            rows.append(r)
        return rows

    async def read_all():
        out = []
        hm = host_models_path()
        try:
            raw = hmod._read_raw(hm)
            hv = {"machines": {k: {"enable": v.get("enable", ["*"]), "disable": v.get("disable", []), "pin": v.get("pin") or {},
                                   "warm": v.get("warm") or []}
                               for k, v in raw["machines"].items() if isinstance(v, dict)}, "hosts": raw["hosts"]}
            herr = None
        except Exception as e:  # noqa: BLE001
            hv, herr = None, f"unreadable: {e}"[:200]
        out.append(entry("host_models", "Per-machine model policy", "Models", hm,
                         "Which models each home machine may carry and serve (fnmatch globs; disable wins) and pinned digests. "
                         "Routing re-reads it on change; fleet-sync and model_hub honour it on every run. Never deletes from disk.",
                         hv, writable=True, warnings=[herr] if herr else [], copy=copy_info("host-models.json"),
                         schema={"write": {"machine": "name", "enable": ["glob"], "disable": ["glob"], "pin": {"model:tag": "sha256:..."}}}))
        cat = read_models_txt()
        out.append(entry("models_txt", "Canonical model set", "Models", models_txt_path(),
                         "fleet/models.txt: what fleet-sync pulls onto every synced home machine (where host-models.json enables it).",
                         cat, writable=True, schema={"write": {"add": ["model:tag"], "remove": ["model:tag"]}, "reset": True},
                         copy=copy_info("models.txt")))
        job = hermes_cron_job()
        w = []
        if job and job.get("seconds") is not None and job["seconds"] < 3600:
            w.append(f"model downloads run every {human(job['seconds'])}: more often than hourly")
        if job is None:
            w.append("Hermes cron job ollama-fleet-sync not found")
        out.append(entry("model_sync_schedule", "Model sync (downloads) schedule", "Schedules",
                         (job or {}).get("source") or os.path.join(hermes_home(), "cron", "jobs.json"),
                         "The Hermes cron job ollama-fleet-sync runs fleet/fleet-cron.sh -> fleet-sync.sh (pulls missing models). "
                         "Hermes owns jobs.json, so change it with Hermes cron, not here.",
                         {**(job or {}), "interval": human((job or {}).get("seconds"))}, warnings=w))
        t = timer_interval("hermes-fleet-sync.timer")
        out.append(entry("hermes_fleet_sync_timer", "hermes-fleet-sync.timer", "Schedules", (t["files"] or [t["unit"]])[0],
                         "Regenerates Hermes bots from their parent model routers. It downloads no models (that is the cron job above). Hermes-owned: read-only here.",
                         {**t, "interval": human(t["seconds"]) if t["seconds"] else (t["OnCalendar"] or "unknown")}))
        a = timer_interval("fleet-autopublish.timer")
        w = []
        if a["seconds"] is not None and a["seconds"] < 21600:
            w.append(f"update checks every {human(a['seconds'])}: the rule is every 6 h, never more often")
        out.append(entry("autopublish_timer", "Fleet release / update check interval", "Schedules", (a["files"] or [a["unit"]])[0],
                         "fleet-autopublish.timer: tests a clean export of main and publishes signed releases when main moved. "
                         "Written as a user drop-in (no sudo), then daemon-reload and a timer restart.",
                         {**a, "interval": human(a["seconds"]) if a["seconds"] else (a["OnCalendar"] or "unknown")},
                         writable=True, warnings=w, schema={"write": {"interval": list(AUTOPUBLISH_CHOICES)}}))
        vc = seconds(os.environ.get("FLEET_VERSION_CHECK_S", "21600"))
        site_t = timer_interval("openjev-fleet-update.timer", os.path.join(REPO_DIR, "fleet-pkg", "phase1"))
        w = [f"node version check every {human(vc)}: more often than hourly"] if vc is not None and vc < 3600 else []
        out.append(entry("version_checks", "Node / site update checks", "Schedules", "fleet_nodeagent.py (FLEET_VERSION_CHECK_S), fleet-pkg/phase1/openjev-fleet-update.timer",
                         "How often node agents and the site VM look for a new signed release. Shipped with releases: change in the repo and publish.",
                         {"node_agent_check": human(vc), "site_vm_timer": human(site_t["seconds"]) if site_t["seconds"] else "unknown"}, warnings=w))
        out.append(entry("ollama_versions", "Ollama version per host", "Hosts", "GET /api/version on each host; cafe PCs from the site state",
                         "Read-only. fleet-sync upgrades home binaries when JEV_UPDATE_OLLAMA=1 (fleet/fleet.env).", await ollama_versions()))
        cmds = site_cmds()
        known = site_settings_known(cmds or [])
        gpu = state.get("gpu")
        ent = ((getattr(gpu, "state", None) or {}).get(site_node()) or {})
        out.append(entry("site_settings", "Cafe site settings", "Cafe site", f"site controller {site_node()} (signed site_settings op)",
                         "Site controller settings incl. the asset rollout canary (asset_canary: one PC that gets a new asset build first). "
                         "Writes are queued as the signed site_settings op and apply when the VM runs it.",
                         {"known": known["values"], "known_at": known["at"], "from_cmd": known["cmd"], "asset_rollout": ent.get("asset_rollout"),
                          "keys": list(fr.SETTING_KEYS), "hub": cmds is not None},
                         writable=cmds is not None, warnings=[] if cmds is not None else ["this front is not the fleet hub"],
                         schema={"write": {"values": {k: "..." for k in fr.SETTING_KEYS}}}))
        try:
            fh = read_fleet_hosts()
            fherr = []
        except Exception as e:  # noqa: BLE001
            fh, fherr = None, [f"unreadable: {type(e).__name__}"]
        out.append(entry("fleet_hosts", "Hosts (fleet_hosts.json)", "Hosts", fleet_hosts_path(),
                         "Per host: route (take traffic), slots, capacity_mode (auto/fixed), max_model_gb (placement limit), mode, user_yield. Tokens and ssh "
                         "targets are kept and never shown. route / slots / max_model_gb apply on the next poll; mode and user_yield need a front restart.",
                         fh, writable=True, warnings=fherr, needs_restart=False,
                         schema={"write": {"name": "host", "set": {k: "..." for k in HOST_EDIT_KEYS}}, "user_yield": list(YIELD_EDIT_KEYS)}))
        fe_all = front_env()
        adm = {k: {"value": v, "source": fe_all["source"].get(k)} for k, v in fe_all["env"].items() if ADMISSION_ENV.match(k)}
        for k in sorted(os.environ):
            if ADMISSION_ENV.match(k) and k not in adm and not SECRET_KEY_RE.search(k):
                adm[k] = {"value": os.environ[k], "source": "process environment"}
        out.append(entry("admission_knobs", "Admission, queue and yield knobs", "Front", "systemd Environment= / process environment",
                         "Read-only: queue wait, busy retry, proxy timeouts, ctx caps, fail cooldown. Defaults apply where a knob is not set.",
                         adm, needs_restart=True, needs_sudo="sudo systemctl edit ollama-openjev-front && sudo systemctl restart ollama-openjev-front"))
        sh = await asyncio.to_thread(store_health)
        out.append(entry("store_health", "Model store health", "Hosts", "fleet/fleet.env FLEET_MODEL_STORES",
                         "Each home model store: writable and % used. fleet-sync skips pulls onto a read-only store and flags one above 95%.",
                         sh, warnings=[f"{r['host']}: {', '.join(x for x in r['flags'] if not x.startswith('remote'))}" for r in sh
                                       if any(not x.startswith("remote") for x in r["flags"])]))
        out.append(entry("fleet_versions", "Fleet code version per host", "Hosts", "signed release channels (fleet_update.py) + this checkout",
                         "What each home host runs vs the latest published release of its channel, and its last update check.",
                         await fleet_versions()))
        upd = __import__("fleet_modelctl").fleet_env_value("JEV_UPDATE_OLLAMA") or "0"
        out.append(entry("ollama_auto_upgrade", "Ollama binary upgrades by fleet-sync", "Hosts", "fleet/fleet.env JEV_UPDATE_OLLAMA",
                         "0 = fleet-sync never upgrades Ollama; upgrades are done by hand when the host is idle (command on the Ollama version item).",
                         upd, warnings=["fleet-sync upgrades Ollama silently (JEV_UPDATE_OLLAMA=1)"] if upd == "1" else []))
        out.append(entry("strata", "Strata", "Engines", "env STRATA_* / strata_upstream.txt", "Read-only for now.", strata_info()))
        fe = front_env()
        out.append(entry("front_tunables", "Front tunables (systemd)", "Front", ", ".join(fe["files"]) or front_unit_dir(),
                         "Environment of the ollama-openjev-front system service and its drop-ins. Secrets are masked; EnvironmentFile contents are not read.",
                         fe, needs_restart=True,
                         needs_sudo="sudo systemctl edit ollama-openjev-front && sudo systemctl restart ollama-openjev-front"))
        return out

    @app.get("/gpu/settings")
    async def settings_get(request: Request):
        import fleet_modelctl as mc
        ok, why = mc.manage_allowed(request.client.host if request.client else "", request.headers)
        items = await read_all()
        for it in items:
            if not ok:
                it["writable"] = False
        return {"settings": items, "can_manage": ok, "manage_note": why, "generated_at": time.time()}

    @app.post("/gpu/settings/{sid}")
    async def settings_post(sid: str, request: Request):
        bad = refuse(request) if refuse else None
        if bad is not None:
            return bad
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            body = None
        if not isinstance(body, dict):
            return JSONResponse({"ok": False, "error": "JSON body required"}, status_code=400)
        try:
            if sid in ("host_models", "models_txt") and body.get("reset") is True:
                name = "host-models.json" if sid == "host_models" else "models.txt"
                if body.get("confirm") is not True:
                    return JSONResponse({"ok": False, "error": "reset to repo default needs confirm: true"}, status_code=400)
                bak = hmod.reset_to_default(name)
                if bak:
                    audit(request, sid, f"reset to repo default; previous state copy kept as {bak}")
                hmod._default._sig = None
                return {"ok": True, "changed": bool(bak), "backup": bak, "copy": copy_info(name)}
            if sid == "host_models":
                machine = body.get("machine")
                changed, detail = hmod.set_machine(machine, body.get("enable"), body.get("disable"), body.get("pin"),
                                                   warm=body.get("warm"))
                if changed:
                    audit(request, sid, f"machine {machine}: {json.dumps(detail['old'])} -> {json.dumps(detail['new'])}")
                return {"ok": True, "changed": changed, "value": detail["new"]}
            if sid == "fleet_hosts":
                changed, detail = set_fleet_host(body.get("name"), body.get("set"))
                if changed:
                    audit(request, sid, f"host {body.get('name')}: {json.dumps(detail['old'])} -> {json.dumps(detail['new'])}")
                return {"ok": True, "changed": changed, **detail}
            if sid == "models_txt":
                res = edit_models_txt(body.get("add"), body.get("remove"))
                if res["added"] or res["removed"]:
                    audit(request, sid, f"added {res['added']} removed {res['removed']}")
                return {"ok": True, **res}
            if sid == "autopublish_timer":
                iv = body.get("interval")
                if iv not in AUTOPUBLISH_CHOICES:
                    return JSONResponse({"ok": False, "error": f"interval must be one of {', '.join(AUTOPUBLISH_CHOICES)} (update checks run every 6 h, never more often)"},
                                        status_code=400)
                before = timer_interval("fleet-autopublish.timer")
                res = write_timer_dropin("fleet-autopublish.timer", AUTOPUBLISH_CHOICES[iv])
                audit(request, sid, f"interval {before.get('OnUnitActiveSec')} -> {iv}; daemon-reload rc={res['daemon_reload']['rc']}")
                ok = res["daemon_reload"]["rc"] == 0 and res["restart"]["rc"] == 0
                return JSONResponse({"ok": ok, **res, **({} if ok else {"error": "drop-in written, but systemctl --user failed: "
                                                                        + (res["daemon_reload"]["out"] or res["restart"]["out"])})},
                                    status_code=200 if ok else 500)
            if sid == "site_settings":
                f = fst()
                if f is None:
                    return JSONResponse({"ok": False, "error": "this front is not the fleet hub"}, status_code=503)
                args = fr.validate("site_settings", {"values": body.get("values")})
                q = f.queue_command(site_node(), "site_settings", args, 600, by="dashboard-settings")
                audit(request, sid, f"queued {json.dumps(args['values'])} as {q['id']}")
                return JSONResponse({"ok": True, "queued": q["id"], "note": "applies when the site controller runs the signed op"}, status_code=202)
        except hmod.PolicyConflict as e:
            return JSONResponse({"ok": False, "error": str(e)}, status_code=409)
        except ValueError as e:
            return JSONResponse({"ok": False, "error": str(e)[:300]}, status_code=400)
        except OSError as e:
            return JSONResponse({"ok": False, "error": f"not written: {e}"[:300]}, status_code=500)
        except Exception as e:  # noqa: BLE001 - FleetError from queue_command carries a code
            code = getattr(e, "code", None)
            if isinstance(code, int) and 400 <= code < 600:
                return JSONResponse({"ok": False, "error": str(e)[:300]}, status_code=code)
            raise
        return JSONResponse({"ok": False, "error": f"{sid} cannot be changed here"}, status_code=404 if sid not in
                            {"model_sync_schedule", "hermes_fleet_sync_timer", "version_checks", "ollama_versions", "strata", "front_tunables",
                             "admission_knobs", "store_health", "fleet_versions", "ollama_auto_upgrade"} else 405)
