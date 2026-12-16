"""Fleet settings: the one place on the dashboard to see (and, from the LAN, change) the fleet's configuration.

GET  /gpu/settings          every setting: id, label, group, current value, source file, a short description, whether it
                            can be written here, needs_restart, needs_sudo (the command to run when it cannot), warnings.
POST /gpu/settings/{id}     write one setting (LAN / loopback only, never through Cloudflare: fleet_modelctl.manage_allowed).
                            Writes are validated, atomic (temp file + rename) and audited (events.db kind "settings" with
                            who / what / when, plus the hub's audit.log).

Writable here
  host_models        fleet/host-models.json: per-machine enable / disable lists and pins (one machine per write)
  models_txt         fleet/models.txt: the canonical model set fleet-sync pulls ({"add": [...]} / {"remove": [...]}; comments kept)
  autopublish_timer  fleet-autopublish.timer interval (the fleet's release / update check): a user-unit drop-in plus
                     `systemctl --user daemon-reload` and a timer restart; no sudo. Only 6 h, 12 h or 24 h: update checks
                     run every 6 h, never more often.
  site_settings      cafe site settings (asset_canary and the other site_settings keys): queued as the signed
                     site_settings op to the site controller; applied when the VM runs it.
Read-only here (with where to change it)
  model_sync_schedule  the Hermes cron job that runs fleet/fleet-cron.sh (model downloads); warns below hourly
  hermes_fleet_sync_timer  hermes-fleet-sync.timer (Hermes bot regeneration; it does not download models)
  version_checks     node agents' FLEET_VERSION_CHECK_S and the site VM's update timer
  ollama_versions    the Ollama version of every home host (GET /api/version) and every cafe PC (site state)
  strata             Strata upstream / model / tag of this front
  front_tunables     Environment= of ollama-openjev-front and its drop-ins (needs sudo; secrets masked)
"""

import asyncio
import json
import os
import re
import subprocess
import time

import host_models as hmod

REPO_DIR = os.path.dirname(os.path.abspath(__file__))
SECRET_KEY_RE = re.compile(r"(?i)token|secret|passw|key|cred|auth")
AUTOPUBLISH_CHOICES = {"6h": "6h", "12h": "12h", "24h": "24h"}
INTERVAL_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(s|sec|m|min|h|hr|d|day)?\s*$", re.I)


def _p(env: str, default: str) -> str:
    return os.environ.get(env) or default


def models_txt_path() -> str:
    return _p("FLEET_MODELS_TXT", os.path.join(REPO_DIR, "fleet", "models.txt"))


def host_models_path() -> str:
    return _p("FLEET_HOST_MODELS", hmod.DEFAULT_PATH)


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
    """Append new refs at the end / drop exact lines (case-insensitive, ':latest' normalised); comments and order kept."""
    import fleet_models as fm
    path = path or models_txt_path()
    add = [str(x).strip() for x in (add or []) if str(x).strip()]
    remove = [str(x).strip() for x in (remove or []) if str(x).strip()]
    if not add and not remove:
        raise ValueError("give add: [...] and/or remove: [...]")
    for x in add:
        fm.parse_ref(x)                      # raises ValueError on a bad name
        if hmod._GLOB.search(x) or ":cloud" in x.lower() or x.lower().endswith("-cloud"):
            raise ValueError(f"{x!r}: a concrete local model ref is needed (no globs, no cloud models)")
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


# ---------------------------------------------------------------- routes
def register(app, state: dict, events=None, fleet_state_fn=None, matrix_fn=None, refuse=None, who=None, mk_client=None,
             site_node_fn=None):
    """Mounted by fleet_modelctl.register (shares its LAN guard, matrix and HTTP client)."""
    from fastapi import Request
    from fastapi.responses import JSONResponse
    import fleet_remote as fr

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
              warnings=None, schema=None):
        return {"id": sid, "label": label, "group": group, "source": source, "description": description, "value": value,
                "writable": writable, "needs_restart": needs_restart, "needs_sudo": needs_sudo, "warnings": warnings or [],
                "schema": schema}

    async def read_all():
        out = []
        hm = host_models_path()
        try:
            raw = hmod._read_raw(hm)
            hv = {"machines": {k: {"enable": v.get("enable", ["*"]), "disable": v.get("disable", []), "pin": v.get("pin") or {}}
                               for k, v in raw["machines"].items() if isinstance(v, dict)}, "hosts": raw["hosts"]}
            herr = None
        except Exception as e:  # noqa: BLE001
            hv, herr = None, f"unreadable: {e}"[:200]
        out.append(entry("host_models", "Per-machine model policy", "Models", hm,
                         "Which models each home machine may carry and serve (fnmatch globs; disable wins) and pinned digests. "
                         "Routing re-reads it on change; fleet-sync and model_hub honour it on every run. Never deletes from disk.",
                         hv, writable=True, warnings=[herr] if herr else [],
                         schema={"write": {"machine": "name", "enable": ["glob"], "disable": ["glob"], "pin": {"model:tag": "sha256:..."}}}))
        cat = read_models_txt()
        out.append(entry("models_txt", "Canonical model set", "Models", models_txt_path(),
                         "fleet/models.txt: what fleet-sync pulls onto every synced home machine (where host-models.json enables it).",
                         cat, writable=True, schema={"write": {"add": ["model:tag"], "remove": ["model:tag"]}}))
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
            if sid == "host_models":
                machine = body.get("machine")
                changed, detail = hmod.set_machine(machine, body.get("enable"), body.get("disable"), body.get("pin"), path=host_models_path())
                if changed:
                    audit(request, sid, f"machine {machine}: {json.dumps(detail['old'])} -> {json.dumps(detail['new'])}")
                return {"ok": True, "changed": changed, "value": detail["new"]}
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
                            {"model_sync_schedule", "hermes_fleet_sync_timer", "version_checks", "ollama_versions", "strata", "front_tunables"} else 405)
