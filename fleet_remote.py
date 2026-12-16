"""Hub -> site remote control: signed, allowlisted operations.

Hub: FleetState queues a command signed with the root key; it rides the heartbeat reply. Site: the heartbeat service
(sandboxed) verifies the signature against the pinned root key, then hands the command to a transient root unit
(`systemd-run`, outside the heartbeat sandbox) which re-verifies and runs exactly one allowlisted operation. Results
are written to disk and reported back to the hub. Both sides audit-log. There is no shell and no free-form command.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import time

import fleet_platform as fp
import fleet_sign as fs

ENV_KEYS = ("FLEET_CACHE_DIR", "FLEET_CACHE_MOUNT", "FLEET_API_TOKEN_READERS", "FLEET_API_BIND", "FLEET_API_ALLOW_IPS", "FLEET_API_HOSTS",
            "FLEET_ACCESS_TEAM", "FLEET_ACCESS_AUD", "FLEET_PC_FROM", "FLEET_PC_TO",
            # where signed releases come from (hub | github | github,hub); GitHub is transport only, the pinned key decides
            "FLEET_UPDATE_SOURCE", "FLEET_GITHUB_REPO",
            "FLEET_UPDATE_MIN_FREE_MB")   # fleet_update's low-disk floor (default 600)
SETTING_KEYS = ("require_gizmo", "require_locked", "settle_s", "gizmo_stale_s", "gpu_check", "minutes", "ctx", "legacy_nas_agent", "asset_canary")
ENV_VALUE = re.compile(r"^[A-Za-z0-9_.:/,@+=-]{0,200}$")
OPS = ("set_env", "site_settings", "restart", "update_now", "rollback", "postinstall", "diagnostics", "nfs_mount", "rotate_api_token", "gizmo_probe",
       "profile_model",   # cafe profile stores on the NAS (fleet_site_profiles.py)
       "disk_cleanup")    # old releases + staging leftovers + journal vacuum (2026-12-16: VM root fs 98% full)
NFS_SERVERS_DEFAULT = "192.168.1.100"
MOUNTPOINT = re.compile(r"^/mnt/[A-Za-z0-9_.-]{1,40}$")
EXPORT = re.compile(r"^/mnt/user/[A-Za-z0-9_.-]+(/[A-Za-z0-9_.-]+)*$")
ID_RE = re.compile(r"^[0-9a-f]{24}$")
MAX_TTL = 3600


def cmd_dir() -> str:
    d = os.path.join(fp.DATA_DIR, "cmd")
    os.makedirs(d, mode=0o700, exist_ok=True)
    return d


# ---------------------------------------------------------------- shared: validation + signing
def validate(op: str, args: dict, nfs_servers: str = NFS_SERVERS_DEFAULT) -> dict:
    """Return the normalised args or raise ValueError. Used by the hub at queue time and by the site before running."""
    if op not in OPS:
        raise ValueError(f"operation not allowed: {op!r} (allowed: {', '.join(OPS)})")
    a = args if isinstance(args, dict) else {}
    if op == "set_env":
        sets, unset = a.get("set") or {}, a.get("unset") or []
        if not isinstance(sets, dict) or not isinstance(unset, list) or not (sets or unset):
            raise ValueError("set_env needs set {KEY: value} and/or unset [KEY]")
        for k, v in sets.items():
            if k not in ENV_KEYS:
                raise ValueError(f"env key not allowed: {k}")
            if not isinstance(v, str) or not ENV_VALUE.match(v):
                raise ValueError(f"bad value for {k} (allowed characters: letters digits _ . : / , @ + = -; max 200)")
        for k in unset:
            if k not in ENV_KEYS:
                raise ValueError(f"env key not allowed: {k}")
        return {"set": dict(sets), "unset": list(unset)}
    if op == "site_settings":
        vals = a.get("values") or {}
        if not isinstance(vals, dict) or not vals or any(k not in SETTING_KEYS for k in vals):
            raise ValueError(f"site_settings needs values with keys from {SETTING_KEYS}")
        for k, v in vals.items():
            if k == "asset_canary":
                if not isinstance(v, str) or len(v) > 40 or not re.fullmatch(r"[A-Za-z0-9 _.-]*", v):
                    raise ValueError("asset_canary must be a PC name or empty")
            elif not isinstance(v, (bool, int, float)):
                raise ValueError(f"{k} must be a boolean or a number")
        return {"values": vals}
    if op == "restart":
        if a.get("service") not in ("site", "heartbeat"):
            raise ValueError("restart needs service site or heartbeat")
        return {"service": a["service"]}
    if op == "nfs_mount":
        srv, exp, mp = str(a.get("server", "")), str(a.get("export", "")), str(a.get("mountpoint", "/mnt/ai-models"))
        vers = str(a.get("vers", "4"))
        if srv not in [x.strip() for x in nfs_servers.split(",") if x.strip()]:
            raise ValueError(f"nfs server not allowed: {srv!r}")
        if not EXPORT.match(exp) or ".." in exp:
            raise ValueError("export must look like /mnt/user/<share>[/dir]")
        if not MOUNTPOINT.match(mp):
            raise ValueError("mountpoint must be /mnt/<name>")
        if vers not in ("3", "4", "4.1", "4.2"):
            raise ValueError("vers must be 3, 4, 4.1 or 4.2")
        return {"server": srv, "export": exp, "mountpoint": mp, "vers": vers}
    if op == "profile_model":
        import fleet_site_profiles
        return fleet_site_profiles.validate_args(a)
    return {}   # update_now, rollback, postinstall, diagnostics, rotate_api_token, gizmo_probe, disk_cleanup take no arguments


def command_message(c: dict) -> bytes:
    body = {k: c[k] for k in ("id", "node", "op", "args", "nonce", "iat", "exp")}
    return fs.canonical({"kind": "site-cmd", "v": 1, **body})


def make_command(seed_hex: str, node: str, op: str, args: dict, ttl_s: int = 600, nfs_servers: str = NFS_SERVERS_DEFAULT) -> dict:
    args = validate(op, args, nfs_servers)
    now = int(time.time())
    c = {"id": secrets.token_hex(12), "node": node, "op": op, "args": args, "nonce": secrets.token_hex(8), "iat": now, "exp": now + max(30, min(int(ttl_s), MAX_TTL))}
    return {**c, "sig": fs.sign(seed_hex, command_message(c))}


def verify_command(c: dict, pubkey: str, node: str, now: float | None = None) -> tuple[bool, str]:
    now = time.time() if now is None else now
    try:
        if not pubkey:
            return False, "no pinned root key"
        if not ID_RE.match(str(c.get("id", ""))) or c.get("node") != node:
            return False, "id/node mismatch"
        if not fs.verify(pubkey, command_message(c), c.get("sig", "")):
            return False, "bad signature"
        if now > float(c["exp"]) or float(c["iat"]) > now + 120 or float(c["exp"]) - float(c["iat"]) > MAX_TTL + 5:
            return False, "expired or not yet valid"
        validate(c["op"], c.get("args"), nfs_allowed())
        return True, ""
    except (KeyError, ValueError, TypeError) as e:
        return False, f"invalid: {e}"


def nfs_allowed() -> str:
    return fp.load_conf().get("FLEET_REMOTE_NFS_SERVERS") or NFS_SERVERS_DEFAULT


# ---------------------------------------------------------------- site side: audit + dispatch + report
def audit(event: str, **kw) -> None:
    try:
        with open(os.path.join(fp.DATA_DIR, "audit.log"), "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": round(time.time(), 3), "event": event, **kw}) + "\n")
    except OSError:
        pass


def _write_json(path: str, obj) -> None:
    fp.write_private(path, json.dumps(obj))


def pinned_key(cfg: dict, node: dict) -> str:
    return cfg.get("FLEET_ROOT_PUBKEY") or node.get("root_pubkey", "")


def _spawn_unsandboxed(args: list, unit: str) -> int:
    """The heartbeat unit is sandboxed (ProtectSystem=full); root work runs in a transient unit via systemd-run."""
    r = subprocess.run(["systemd-run", "--collect", "--no-block", "--quiet", f"--unit={unit}", *args], capture_output=True, timeout=20)
    return r.returncode


def dispatch(cfg: dict, node: dict, cmds: list) -> int:
    """Heartbeat side. New commands are verified, stored (so a replay is ignored) and handed to a root transient unit."""
    n = 0
    d = cmd_dir()
    for c in (cmds or [])[:5]:
        cid = str((c or {}).get("id", ""))
        if not ID_RE.match(cid) or os.path.exists(os.path.join(d, cid + ".json")):
            continue
        ok, why = verify_command(c, pinned_key(cfg, node), node.get("name"))
        _write_json(os.path.join(d, cid + ".json"), c)
        if not ok:
            audit("site_cmd_rejected", id=cid, op=str(c.get("op"))[:30], why=why)
            _write_json(os.path.join(d, cid + ".result.json"), {"id": cid, "ok": False, "error": f"rejected: {why}", "ts": time.time()})
            continue
        audit("site_cmd_received", id=cid, op=c["op"])
        try:
            rc = _spawn_unsandboxed([sys.executable, os.path.join(fp.APP_ROOT, "current", "fleetctl.py"), "remote-exec", cid], f"openjev-cmd-{cid[:12]}")
        except (OSError, subprocess.SubprocessError) as e:
            rc = 1
            why = str(e)
        if rc != 0:
            _write_json(os.path.join(d, cid + ".result.json"), {"id": cid, "ok": False, "error": f"could not start executor (systemd-run rc={rc}) {why if rc else ''}".strip(), "ts": time.time()})
        n += 1
    _prune(d)
    return n


def _prune(d: str) -> None:
    cut = time.time() - 7 * 86400
    try:
        for f in os.listdir(d):
            p = os.path.join(d, f)
            if os.path.getmtime(p) < cut:
                os.remove(p)
    except OSError:
        pass


def report_results(cfg: dict, node: dict, post) -> int:
    """POST every finished result the hub has not seen yet. `post(path, body) -> status`. Returns how many are still unreported."""
    d = cmd_dir()
    left = 0
    for f in sorted(os.listdir(d)):
        if not f.endswith(".result.json"):
            continue
        cid = f[:-len(".result.json")]
        marker = os.path.join(d, cid + ".reported")
        if os.path.exists(marker):
            continue
        try:
            res = json.load(open(os.path.join(d, f)))
        except (OSError, ValueError):
            continue
        try:
            code = post("/fleet/command_result", res)
        except Exception:
            code = 0
        if code in (200, 404):   # 404: the hub does not know this id (forged/expired and pruned): stop retrying
            open(marker, "w").close()
            audit("site_cmd_reported", id=cid, ok=res.get("ok"))
        else:
            left += 1
    pending = [f for f in os.listdir(d) if f.endswith(".json") and not f.endswith(".result.json")
               and not os.path.exists(os.path.join(d, f[:-5] + ".result.json"))]
    return left + len(pending)


# ---------------------------------------------------------------- executor (runs as root in a transient unit)
REDACT = [(re.compile(r"(Bearer\s+)\S+", re.I), r"\1***"), (re.compile(r"\b(fnt|fjt|fat)-[A-Za-z0-9_-]{8,}"), r"\1-***"),
          (re.compile(r"((?:secret|token|password|passwd)\S{0,12}[=:]\s*)\S+", re.I), r"\1***")]


def redact(s: str) -> str:
    for rx, rep in REDACT:
        s = rx.sub(rep, s)
    return s


def _run(args: list, timeout: int = 60, env=None) -> dict:
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=timeout, env=env)
        return {"rc": r.returncode, "out": redact((r.stdout or "")[-20000:]), "err": redact((r.stderr or "")[-4000:])}
    except (OSError, subprocess.SubprocessError) as e:
        return {"rc": -1, "out": "", "err": str(e)[:300]}


def op_set_env(a: dict, ctx: dict) -> dict:
    path = fp.CONF_FILE
    try:
        raw = open(path, encoding="utf-8").read()
        st = os.stat(path)
    except OSError:
        raw, st = "", None
    lines = raw.splitlines()
    changed = {}
    keys = list(a["set"]) + list(a["unset"])

    def key_of(line):
        m = re.match(r"^\s*(?:export\s+)?([A-Z0-9_]+)\s*=", line)
        return m.group(1) if m else None
    old = {}
    for ln in lines:
        k = key_of(ln)
        if k in keys and k not in old:
            old[k] = ln.split("=", 1)[1].strip().strip("'\"")
    out, done = [], set()
    for ln in lines:
        k = key_of(ln)
        if k in a["unset"]:
            continue
        if k in a["set"]:
            if k not in done:
                out.append(f"{k}={a['set'][k]}")
                done.add(k)
            continue
        out.append(ln)
    for k, v in a["set"].items():
        if k not in done:
            out.append(f"{k}={v}")
    new_text = "\n".join(out) + "\n"
    for k in keys:
        nv = a["set"].get(k)
        if old.get(k) != nv:
            changed[k] = {"from": old.get(k), "to": nv}
    if new_text != (raw if raw.endswith("\n") or not raw else raw + "\n"):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if raw:
            shutil.copy2(path, path + ".bak")
        tmp = f"{path}.tmp.{os.getpid()}"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, (st.st_mode & 0o777) if st else 0o640)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(new_text)
            fh.flush()
            os.fsync(fh.fileno())
        if st:
            os.chown(tmp, st.st_uid, st.st_gid)
        os.replace(tmp, path)
    res = {"changed": changed, "conf": path}
    if changed:
        res["postinstall"] = op_postinstall({}, ctx)
        res["site_restart"] = _run(["systemctl", "restart", "openjev-fleet-site.service"], 60)
        res["token_copies"] = fp.sync_token_copies()
    return res


def op_postinstall(a: dict, ctx: dict) -> dict:
    p = os.path.join(fp.APP_ROOT, "current", "postinstall.py")
    if not os.path.exists(p):
        return {"rc": -1, "err": "postinstall.py not in the current release"}
    return _run([sys.executable, p], 120)


def op_site_settings(a: dict, ctx: dict) -> dict:
    import urllib.request
    tf = os.environ.get("FLEET_API_TOKEN_FILE") or os.path.join(os.path.dirname(fp.CONF_FILE), "api.token")
    tok = open(tf).read().strip()
    port = int(fp.load_conf().get("FLEET_API_PORT", "8098"))
    rq = urllib.request.Request(f"http://127.0.0.1:{port}/v1/settings", data=json.dumps(a["values"]).encode(), method="PUT",
                                headers={"X-Fleet-Api": tok, "Content-Type": "application/json"})
    with urllib.request.urlopen(rq, timeout=15) as r:
        return {"settings": json.loads(r.read())}


def op_restart(a: dict, ctx: dict) -> dict:
    unit = f"openjev-fleet-{a['service']}.service"
    if a["service"] == "heartbeat":
        ctx["after"] = lambda: _run(["systemctl", "restart", unit], 60)   # kills the dispatcher: do it after the result is on disk
        return {"scheduled": unit}
    return {"restart": _run(["systemctl", "restart", unit], 60)}


def op_update_now(a: dict, ctx: dict) -> dict:
    ctx["after"] = lambda: _run(["systemctl", "start", "--no-block", "openjev-fleet-update.service"], 20)
    return {"scheduled": "openjev-fleet-update.service"}


def op_rollback(a: dict, ctx: dict) -> dict:
    r = _run([sys.executable, os.path.join(fp.APP_ROOT, "current", "fleetctl.py"), "rollback"], 180)
    return {"rollback": r}


def op_rotate_api_token(a: dict, ctx: dict) -> dict:
    """New 256-bit local-API token; the Swarm copies are refreshed; the site service restarts to pick it up. The token is never returned."""
    tf = os.environ.get("FLEET_API_TOKEN_FILE") or os.path.join(os.path.dirname(fp.CONF_FILE), "api.token")
    try:
        st = os.stat(tf)
        uid, gid, mode = st.st_uid, st.st_gid, st.st_mode & 0o777
    except OSError:
        uid = gid = None
        mode = 0o640
    tmp = f"{tf}.tmp.{os.getpid()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "w") as fh:
        fh.write(secrets.token_urlsafe(32))
        fh.flush()
        os.fsync(fh.fileno())
    if uid is not None and os.geteuid() == 0:
        os.chown(tmp, uid, gid)
    os.replace(tmp, tf)
    res = {"rotated": True, "token_copies": [os.path.basename(x) for x in fp.sync_token_copies()]}
    res["site_restart"] = _run(["systemctl", "restart", "openjev-fleet-site.service"], 60)
    return res


def op_gizmo_probe(a: dict, ctx: dict) -> dict:
    """Anonymous GETs against the cafe Gizmo server from the VM's LAN; status codes, field names and counts only (no usernames)."""
    import fleet_gizmo as fg
    return fg.probe_anonymous(fp.load_conf().get("FLEET_GIZMO_URL") or fg.DEFAULT_URL)


def op_diagnostics(a: dict, ctx: dict) -> dict:
    conf = fp.load_conf()
    cache = conf.get("FLEET_CACHE_DIR") or ""
    out = {"time": time.strftime("%Y-%m-%d %H:%M:%S %z"), "host": os.uname().nodename if hasattr(os, "uname") else ""}
    out["df"] = _run(["df", "-h", "/", fp.DATA_DIR, *([cache] if cache else [])])["out"]
    out["mounts"] = _run(["findmnt", "-t", "nfs,nfs4,ext4,xfs,btrfs", "-o", "TARGET,SOURCE,FSTYPE,OPTIONS"])["out"]
    if cache:
        out["cache_mount"] = _run(["findmnt", "-T", cache, "-o", "TARGET,SOURCE,FSTYPE,OPTIONS"])["out"]
        out["cache_ls"] = _run(["ls", "-la", cache])["out"]
    out["services"] = {u: _run(["systemctl", "is-active", u])["out"].strip() for u in ("openjev-fleet-heartbeat", "openjev-fleet-site", "openjev-fleet-update.timer")}
    out["mount_units"] = _run(["systemctl", "list-units", "--type=mount", "--no-legend", "--plain", "mnt-*"])["out"]
    out["etc_openjev"] = _run(["ls", "-la", os.path.dirname(fp.CONF_FILE)])["out"]
    out["conf_allowlisted"] = {k: conf.get(k) for k in ENV_KEYS if k in conf}
    import fleet_client as fc
    st = fc.load_state()
    out["release"] = fc.current_release()
    out["last_update"], out["last_check"] = st.get("last_update"), st.get("last_check")
    for svc in ("site", "heartbeat"):
        out[f"log_{svc}"] = _run(["journalctl", "-u", f"openjev-fleet-{svc}.service", "-n", "200", "--no-pager", "-o", "short-iso"], 30)["out"]
    return out


JOURNAL_MAX = "100M"


def _free_mb(path: str = "/") -> int | None:
    try:
        return int(shutil.disk_usage(path).free // (1024 * 1024))
    except OSError:
        return None


def op_disk_cleanup(a: dict, ctx: dict) -> dict:
    """Free space on the site box: releases other than current/previous, staging zips and stray manifest temp files,
    then `journalctl --vacuum-size=100M`. No arguments: nothing outside these fixed places is touched."""
    import fleet_update as fu
    out = {"root_free_mb_before": _free_mb("/")}
    out["releases_removed"] = fu.prune(partial_age_s=0)
    gone = []
    stage = os.path.join(fp.DATA_DIR, "staging")
    try:
        for f in os.listdir(stage):
            p = os.path.join(stage, f)
            if os.path.isfile(p) and (f.endswith(".zip") or f.endswith(".part")):
                os.remove(p)
                gone.append("staging/" + f)
    except OSError:
        pass
    try:
        for f in os.listdir(fp.DATA_DIR):   # GithubReleases._fetch_manifest temp files left by a killed check
            p = os.path.join(fp.DATA_DIR, f)
            if f.startswith("manifest-") and f.endswith(".json") and os.path.isfile(p):
                os.remove(p)
                gone.append(f)
    except OSError:
        pass
    out["staging_removed"] = gone
    out["journal_vacuum"] = _run(["journalctl", f"--vacuum-size={JOURNAL_MAX}"], 120)
    out["root_free_mb_after"] = _free_mb("/")
    return out


def unit_name_for_path(p: str) -> str:
    s = p.strip("/")
    out = ""
    for i, ch in enumerate(s):
        if ch == "/":
            out += "-"
        elif (ch.isascii() and ch.isalnum()) or ch in ":_" or (ch == "." and i > 0):
            out += ch
        else:
            out += "\\x%02x" % ord(ch)
    return out + ".mount"


def op_nfs_mount(a: dict, ctx: dict) -> dict:
    res = {}
    if not shutil.which("mount.nfs"):
        res["install"] = _run(["apt-get", "install", "-y", "nfs-common"], 400, env={**os.environ, "DEBIAN_FRONTEND": "noninteractive"})
        if res["install"]["rc"] != 0:
            raise RuntimeError("could not install nfs-common: " + res["install"]["err"][-200:])
    src = f"{a['server']}:{a['export']}"
    cur = _run(["findmnt", "-n", "-o", "SOURCE", a["mountpoint"]])["out"].strip()
    if cur and cur != src:
        raise RuntimeError(f"{a['mountpoint']} is already mounted from {cur}, not {src}; refusing to replace it")
    unit = unit_name_for_path(a["mountpoint"])
    text = ("[Unit]\nDescription=AI model cache (NFS)\nAfter=network-online.target\nWants=network-online.target\n\n"
            f"[Mount]\nWhat={src}\nWhere={a['mountpoint']}\nType=nfs\nOptions=nfsvers={a['vers']},hard,noatime,_netdev,timeo=600,retrans=3\nTimeoutSec=30\n\n"
            "[Install]\nWantedBy=multi-user.target\n")
    os.makedirs(a["mountpoint"], exist_ok=True)
    path = f"/etc/systemd/system/{unit}"
    if not os.path.exists(path) or open(path).read() != text:
        fp.write_private(path, text)
        os.chmod(path, 0o644)
        _run(["systemctl", "daemon-reload"], 30)
    res["unit"] = unit
    res["enable"] = _run(["systemctl", "enable", "--now", unit], 90)
    res["findmnt"] = _run(["findmnt", "-n", "-o", "TARGET,SOURCE,FSTYPE,OPTIONS", a["mountpoint"]])["out"]
    res["df"] = _run(["df", "-h", a["mountpoint"]])["out"]
    res["mounted"] = bool(res["findmnt"].strip())
    if not res["mounted"]:
        raise RuntimeError("mount did not come up: " + (res["enable"]["err"] or res["enable"]["out"])[-300:])
    return res


EXEC = {"set_env": op_set_env, "site_settings": op_site_settings, "restart": op_restart, "update_now": op_update_now, "rollback": op_rollback,
        "postinstall": op_postinstall, "diagnostics": op_diagnostics, "nfs_mount": op_nfs_mount, "rotate_api_token": op_rotate_api_token, "gizmo_probe": op_gizmo_probe,
        "profile_model": lambda a, ctx: __import__("fleet_site_profiles").op_profile_model(a, ctx),
        "disk_cleanup": op_disk_cleanup}


def execute(cid: str, cfg: dict | None = None) -> int:
    """fleetctl remote-exec <id>: runs as root, re-verifies, runs one allowlisted op, writes the result file."""
    import fleet_client as fc
    cfg = cfg if cfg is not None else fp.load_conf()
    d = cmd_dir()
    if not ID_RE.match(cid):
        return 2
    rp = os.path.join(d, cid + ".result.json")
    if os.path.exists(rp):
        return 0                       # idempotent: already ran (or was rejected)
    c = json.load(open(os.path.join(d, cid + ".json")))
    node = fc.load_node()
    ok, why = verify_command(c, pinned_key(cfg, node), node.get("name"), now=min(time.time(), float(c.get("exp", 0))))   # exp was enforced at dispatch
    if not ok or (hasattr(os, "geteuid") and os.geteuid() != 0):
        res = {"id": cid, "ok": False, "error": "rejected: " + (why or "executor is not root"), "ts": time.time()}
        audit("site_cmd_rejected", id=cid, why=res["error"])
        _write_json(rp, res)
        return 1
    audit("site_cmd_start", id=cid, op=c["op"])
    ctx: dict = {}
    try:
        result = EXEC[c["op"]](validate(c["op"], c.get("args"), nfs_allowed()), ctx)
        res = {"id": cid, "ok": True, "op": c["op"], "result": result, "ts": time.time()}
    except Exception as e:
        res = {"id": cid, "ok": False, "op": c["op"], "error": redact(f"{type(e).__name__}: {e}")[:500], "ts": time.time()}
    if len(json.dumps(res)) > 120000:
        res["result"] = {"truncated": True}
    _write_json(rp, res)
    audit("site_cmd_done", id=cid, op=c["op"], ok=res["ok"], error=res.get("error"))
    if ctx.get("after"):
        ctx["after"]()
    return 0 if res["ok"] else 1
