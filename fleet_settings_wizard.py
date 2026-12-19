"""Settings wizard routes and persistence.

All probes are read-only.  Mutating routes are mounted with the caller's
existing LAN/same-origin/CSRF guard.
"""
from __future__ import annotations

import json
import os
import queue
import re
import shutil
import sqlite3
import subprocess
import tempfile
import time
import sys
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import Request
from starlette.concurrency import run_in_threadpool

import host_models
import fleet_pins
import fleet_nas_jobs
import fleet_gpu_defaults

NOT_COLLECTED = "not collected"
DEFAULT_ROOTS = ("/media", "/mnt", "/home", "/")
DENIED_ROOTS = ("/proc", "/sys", "/dev")
USER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]{0,63}$")
HOST_RE = re.compile(r"^(?:[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?|(?:[0-9]{1,3}\.){3}[0-9]{1,3})$")
NAS_AUTOUPDATE_INTERVALS = {"6h": 21600, "12h": 43200, "24h": 86400, "7d": 604800}
MODEL_STORE_PATH_RE = re.compile(r"^/[A-Za-z0-9._ /:@+,-]+$")
_HUB_MODEL_CACHE = {}
_HUB_MODEL_CACHE_TTL = 30.0


def hub_ref_from_manifest_path(root: str, path: str) -> str | None:
    """Translate a model-hub manifest filename into an Ollama model reference."""
    root = str(root or "").rstrip("/") + "/"
    value = str(path or "")
    if not value.startswith(root):
        return None
    rel = value[len(root):].strip("/")
    parts = rel.split("/")
    if len(parts) < 4 or any(not x for x in parts):
        return None
    registry, repo, tag = parts[0], parts[1:-1], parts[-1]
    if registry == "registry.ollama.ai":
        if repo and repo[0] == "library":
            repo = repo[1:]
        if not repo:
            return None
        return "/".join(repo) + ":" + tag
    return registry + "/" + "/".join(repo) + ":" + tag


def list_hub_models(spec: str) -> list[str]:
    """Read model refs from the NAS hub manifest tree without downloading blobs."""
    cached = _HUB_MODEL_CACHE.get(spec)
    if cached and time.time() - cached[0] < _HUB_MODEL_CACHE_TTL:
        return list(cached[1])
    from fleet import model_hub
    hub = model_hub.Node(spec, getattr(model_hub, "hub_ssh_opts", model_hub.ssh_opts)())
    root = hub.p("manifests").rstrip("/")
    proc = hub.run(["find", root, "-type", "f"], timeout=15)
    if proc.returncode:
        raise ValueError(fleet_nas_jobs.scrub_text((proc.stderr or "cannot read NAS manifest tree").strip()[-300:]))
    refs = sorted({ref for line in proc.stdout.splitlines() if (ref := hub_ref_from_manifest_path(root, line))}, key=str.casefold)
    _HUB_MODEL_CACHE[spec] = (time.time(), tuple(refs))
    return refs


def classify_model_source(name: str, strata_tag: str | None = None) -> dict:
    lower = str(name or "").lower()
    strata = str(strata_tag or os.environ.get("STRATA_OLLAMA_TAG", "strata:latest")).lower()
    if lower == "strata" or lower.startswith("strata:") or lower.startswith("strata/") or lower == strata:
        return {"source_kind": "strata", "source_label": "Strata", "is_cloud": False}
    if "unsloth" in lower:
        return {"source_kind": "unsloth", "source_label": "Unsloth", "is_cloud": False}
    return {"source_kind": "ollama", "source_label": "Ollama", "is_cloud": ":cloud" in lower}


def state_dir():
    return host_models.state_dir()


def settings_path():
    return os.path.join(state_dir(), "settings_wizard.json")


def credentials_path():
    return os.path.join(state_dir(), "credentials.json")


def allowed_roots():
    raw = os.environ.get("FLEET_SETTINGS_ALLOWED_ROOTS")
    return tuple(x.strip() for x in raw.split(",") if x.strip()) if raw else DEFAULT_ROOTS


def _inside(path, root):
    try:
        return os.path.commonpath((path, root)) == root
    except ValueError:
        return False


def validate_directory(path, roots=None):
    if not isinstance(path, str) or "\0" in path or not os.path.isabs(path):
        raise ValueError("path must be an absolute directory without NUL bytes")
    # Resolving the complete path also rejects traversal and symlink escapes
    # when a deployment narrows the configurable roots.
    real = os.path.realpath(path)
    roots = tuple(os.path.realpath(r) for r in (roots or allowed_roots()))
    if not any(_inside(real, r) for r in roots):
        raise ValueError("path is outside the allowed roots")
    if any(_inside(real, d) for d in DENIED_ROOTS):
        raise ValueError("path is under a denied system directory")
    if not os.path.exists(real):
        raise ValueError("path does not exist")
    if not os.path.isdir(real):
        raise ValueError("path is not a directory")
    return real


def list_directories(path, roots=None, limit=500):
    real = validate_directory(path, roots)
    rows = []
    try:
        entries = os.scandir(real)
    except OSError as e:
        raise ValueError(f"directory is not readable: {type(e).__name__}") from e
    with entries:
        for ent in entries:
            try:
                if not ent.is_dir(follow_symlinks=False) and not ent.is_symlink():
                    continue
                target = os.path.realpath(ent.path)
                # Do not present a link that cannot itself be browsed safely.
                try:
                    validate_directory(ent.path, roots)
                except ValueError:
                    continue
                rows.append({"name": ent.name, "path": target, "is_symlink": ent.is_symlink(),
                             "readable": os.access(target, os.R_OK | os.X_OK)})
            except OSError:
                continue
    rows.sort(key=lambda x: x["name"].casefold())
    parent = os.path.dirname(real)
    try:
        parent = validate_directory(parent, roots)
    except ValueError:
        parent = None
    return {"path": real, "parent": parent, "directories": rows[:limit], "truncated": len(rows) > limit}


def parse_disks(lsblk_doc, findmnt_doc):
    mounts = {}

    def walk_mount(rows):
        for r in rows or []:
            if isinstance(r, dict):
                src = r.get("source")
                if src:
                    mounts[src] = {k: r.get(k) for k in ("target", "source", "fstype", "size", "avail", "use%")}
                walk_mount(r.get("children"))
    walk_mount((findmnt_doc or {}).get("filesystems"))
    out = []

    def walk(rows, parent=None):
        for r in rows or []:
            if not isinstance(r, dict):
                continue
            row = {k: r.get(k) for k in ("name", "path", "size", "type", "fstype", "label", "uuid", "mountpoints", "model")}
            row["parent"] = parent
            row["mount"] = mounts.get(r.get("path"))
            out.append(row)
            walk(r.get("children"), r.get("path"))
    walk((lsblk_doc or {}).get("blockdevices"))
    return out


def probe_disks(runner=subprocess.run):
    try:
        a = runner(["lsblk", "--json", "-b", "-o", "NAME,PATH,SIZE,TYPE,FSTYPE,LABEL,UUID,MOUNTPOINTS,MODEL"],
                   capture_output=True, text=True, timeout=5, check=True)
        b = runner(["findmnt", "--json", "-o", "TARGET,SOURCE,FSTYPE,SIZE,AVAIL,USE%"],
                   capture_output=True, text=True, timeout=5, check=True)
        return {"disks": parse_disks(json.loads(a.stdout), json.loads(b.stdout))}
    except Exception as e:  # noqa: BLE001
        return {"error": f"{type(e).__name__}: disk probe failed", "disks": []}


def _read_json(path, default):
    try:
        data = json.load(open(path, encoding="utf-8"))
        return data if isinstance(data, dict) else default
    except (OSError, ValueError):
        return default


def _atomic_json(path, value, mode=0o600):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if os.path.isfile(path):
        shutil.copy2(path, path + ".bak")
    fd, tmp = tempfile.mkstemp(prefix=".settings-", dir=os.path.dirname(path))
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(value, f, indent=2, sort_keys=True)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        os.chmod(path, mode)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def save_settings(changes):
    doc = _read_json(settings_path(), {})
    if "models_root" in changes:
        doc["models_root"] = validate_directory(changes["models_root"])
    if "mount_disks" in changes:
        if not isinstance(changes["mount_disks"], list) or not all(isinstance(x, str) for x in changes["mount_disks"]):
            raise ValueError("mount_disks must be a list of device paths")
        doc["mount_disks"] = sorted(set(changes["mount_disks"]))
    if "host_model_roots" in changes:
        roots = changes["host_model_roots"]
        if not isinstance(roots, dict) or len(roots) > 256:
            raise ValueError("host_model_roots must be a machine-to-path object")
        clean = {}
        for host, path in roots.items():
            if not isinstance(host, str) or not fleet_nas_jobs.TARGET_RE.fullmatch(host):
                raise ValueError(f"invalid host in host_model_roots: {host!r}")
            if (not isinstance(path, str) or len(path) > 512 or ".." in path
                    or not MODEL_STORE_PATH_RE.fullmatch(path)
                    or any(path == denied or path.startswith(denied + "/") for denied in DENIED_ROOTS)):
                raise ValueError(f"invalid model-store path for {host}: {path!r}")
            clean[host] = path.rstrip("/") or "/"
        doc["host_model_roots"] = clean
    if "breaker_cooldown" in changes and (isinstance(changes["breaker_cooldown"], bool)
            or not isinstance(changes["breaker_cooldown"], (int, float))
            or not 1 <= changes["breaker_cooldown"] <= 86400):
        raise ValueError("breaker_cooldown must be between 1 and 86400 seconds")
    if "usage_preload" in changes and not isinstance(changes["usage_preload"], bool):
        raise ValueError("usage_preload must be boolean")
    if "preload_lead_time" in changes and (isinstance(changes["preload_lead_time"], bool)
            or not isinstance(changes["preload_lead_time"], int)
            or not 0 <= changes["preload_lead_time"] <= 1440):
        raise ValueError("preload_lead_time must be an integer between 0 and 1440 minutes")
    if "machine_drain" in changes:
        drain = changes["machine_drain"]
        if not isinstance(drain, bool) and not (isinstance(drain, dict)
                and all(isinstance(k, str) and k and isinstance(v, bool) for k, v in drain.items())):
            raise ValueError("machine_drain must be boolean or a machine-to-boolean map")
    if "memory_guard_percent" in changes:
        guard = changes["memory_guard_percent"]
        values = guard.values() if isinstance(guard, dict) else (guard,)
        if (not isinstance(guard, (int, float, dict)) or isinstance(guard, bool)
                or any(isinstance(v, bool) or not isinstance(v, (int, float)) or not 50 <= v <= 90 for v in values)):
            raise ValueError("memory_guard_percent must be between 50 and 90")
    for key in ("breaker_cooldown", "usage_preload", "preload_lead_time", "machine_drain", "memory_guard_percent", "nas_hub"):
        if key in changes:
            doc[key] = changes[key]
    _atomic_json(settings_path(), doc)
    return doc


_MACHINE_SUFFIX_RE = re.compile(r"[-_:]?(?:gpu|g)[-_]?\d+$", re.IGNORECASE)


def _machine_name(name):
    value = str(name or "").strip()
    return _MACHINE_SUFFIX_RE.sub("", value) or value


def _fleet_host_rows():
    import fleet_settings
    try:
        return [dict(row) for row in fleet_settings.read_fleet_hosts() if isinstance(row, dict) and row.get("name")]
    except Exception:  # noqa: BLE001
        return []


def _machine_members():
    members = {}
    for row in _fleet_host_rows():
        machine = _machine_name(row.get("name"))
        members.setdefault(machine, []).append(row)
    return members


def credential_targets():
    """One credential target per physical machine, not one per GPU/process."""
    return ["nas"] + sorted(_machine_members())


def storage_targets():
    """Actual fleet host ids used by model-store mappings."""
    return sorted({row["name"] for row in _fleet_host_rows()})


def _credential_member_names(target):
    if target == "nas":
        return []
    rows = _machine_members().get(target) or []
    return [str(row["name"]) for row in rows]


def _credential_record(raw, target):
    if not isinstance(raw, dict):
        return None
    for key in [target] + _credential_member_names(target):
        value = raw.get(key)
        if isinstance(value, dict):
            return value
    return None


def _connection_host(target):
    if target == "nas":
        try:
            hub = configured_hub_spec()
        except ValueError:
            return target
        return hub.split(":", 1)[0].split("@")[-1] if ":" in hub else target
    for row in _machine_members().get(target) or []:
        url = str(row.get("url") or "").strip()
        if url:
            parsed = urlsplit(url)
            if parsed.scheme not in ("http", "https"):
                raise ValueError(f"invalid fleet URL for {target}")
            if parsed.hostname:
                return parsed.hostname
        for key in ("host", "address", "ip"):
            value = str(row.get(key) or "").strip()
            if value:
                return value.split("@")[-1]
    return target


def credential_hosts():
    out = {}
    for target in credential_targets():
        try:
            out[target] = _connection_host(target)
        except ValueError:
            out[target] = NOT_COLLECTED
    return out


def public_credentials():
    raw = _read_json(credentials_path(), {})
    out = {}
    for target in credential_targets():
        value = _credential_record(raw, target)
        if isinstance(value, dict):
            out[target] = {"username": str(value.get("username") or ""), "has_password": bool(value.get("password")),
                           "method": value.get("method") or "ssh"}
    return out


def save_credential(target, username, password, method="ssh"):
    if target not in credential_targets():
        raise ValueError("unknown target")
    if not USER_RE.fullmatch(str(username or "")):
        raise ValueError("invalid username")
    if method not in ("ssh", "smb"):
        raise ValueError("method must be ssh or smb")
    doc = _read_json(credentials_path(), {})
    old = _credential_record(doc, target) or {}
    doc[target] = {"username": str(username or ""), "password": str(password) if password is not None else old.get("password", ""),
                   "method": method}
    for legacy in _credential_member_names(target):
        if legacy != target:
            doc.pop(legacy, None)
    _atomic_json(credentials_path(), doc, 0o600)
    return public_credentials().get(target)


def _validate_connection_name(username, host):
    if not USER_RE.fullmatch(str(username or "")):
        raise ValueError("invalid username")
    if not HOST_RE.fullmatch(str(host or "")) or ".." in str(host):
        raise ValueError("invalid host")


def configured_hub_spec():
    spec = str(os.environ.get("FLEET_MODEL_HUB") or _read_json(settings_path(), {}).get("nas_hub") or "").strip()
    if not spec:
        raise ValueError("NAS not configured")
    if os.path.isabs(spec) and "\0" not in spec:
        return spec
    match = re.fullmatch(r"(?:(?P<user>[A-Za-z_][A-Za-z0-9_.-]{0,63})@)?"
                         r"(?P<host>[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?|(?:[0-9]{1,3}\.){3}[0-9]{1,3})"
                         r":(?P<path>/[^\0\r\n]*)", spec)
    if not match or ".." in match.group("host"):
        raise ValueError("invalid NAS hub target")
    return spec


def configured_model_stores() -> dict:
    """Environment mappings with explicit dashboard paths layered on top."""
    from fleet import model_hub
    stores = model_hub.kv_map(os.environ.get("FLEET_MODEL_STORES", ""), ";")
    for host, path in (_read_json(settings_path(), {}).get("host_model_roots") or {}).items():
        if isinstance(host, str) and isinstance(path, str) and path.startswith("/"):
            stores[host] = path
    return stores


def _scrub(text, password):
    s = str(text or "")
    if password:
        s = s.replace(str(password), "[hidden]")
    # Defensive: tools should not emit credentials, but do not forward a
    # token-shaped diagnostic even if a third-party client does.
    return fleet_nas_jobs.scrub_text(s)


def test_credential(target, username, password, method="ssh", runner=subprocess.run, which=shutil.which, use_stored=False):
    if target not in credential_targets():
        raise ValueError("unknown target")
    if use_stored and not password:
        stored = _credential_record(_read_json(credentials_path(), {}), target) or {}
        password = stored.get("password")
        if not password:
            return {"ok": False, "target": target, "method": method, "detail": "no saved password"}
    host = _connection_host(target)
    if target == "nas" and host == target:
        return {"ok": False, "target": target, "method": method, "detail": "NAS SSH target not configured"}
    _validate_connection_name(username, host)
    try:
        if method == "ssh" and which("sshpass"):
            env = dict(os.environ, SSHPASS=str(password))
            p = runner(["sshpass", "-e", "ssh", "-o", "BatchMode=no", "-o", "StrictHostKeyChecking=yes",
                        "-o", "ConnectTimeout=6", f"{username}@{host}", "true"], capture_output=True, text=True,
                       timeout=8, env=env)
            detail = _scrub(p.stderr, password) or "connection failed"
            if "host key verification failed" in str(p.stderr).lower() or "known_hosts" in str(p.stderr).lower():
                detail = "unknown host key"
            return {"ok": p.returncode == 0, "target": target, "method": "sshpass",
                    "detail": "connected" if p.returncode == 0 else detail}
        if method == "ssh":
            try:
                import paramiko
            except ImportError:
                return {"ok": False, "target": target, "method": "ssh", "detail": "no SSH password test tool available"}
            c = paramiko.SSHClient()
            c.load_system_host_keys()
            c.set_missing_host_key_policy(paramiko.RejectPolicy())
            try:
                c.connect(host, username=username, password=password, timeout=6, auth_timeout=6, banner_timeout=6)
                return {"ok": True, "target": target, "method": "paramiko", "detail": "connected"}
            except paramiko.ssh_exception.SSHException as e:
                if "not found in known_hosts" in str(e).lower():
                    return {"ok": False, "target": target, "method": "paramiko", "detail": "unknown host key"}
                raise
            finally:
                c.close()
        if method == "smb" and which("smbclient"):
            fd, auth = tempfile.mkstemp(prefix="fleet-smb-auth-")
            try:
                os.fchmod(fd, 0o600)
                with os.fdopen(fd, "w") as f:
                    f.write(f"username = {username}\npassword = {password}\n")
                p = runner(["smbclient", "-L", host, "-A", auth], capture_output=True, text=True, timeout=8)
                return {"ok": p.returncode == 0, "target": target, "method": "smbclient",
                        "detail": "connected" if p.returncode == 0 else _scrub(p.stderr, password) or "connection failed"}
            finally:
                try:
                    os.unlink(auth)
                except OSError:
                    pass
        return {"ok": False, "target": target, "method": method, "detail": "no SMB password test tool available"}
    except subprocess.TimeoutExpired:
        return {"ok": False, "target": target, "method": method, "detail": "connection timed out"}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "target": target, "method": method, "detail": _scrub(f"{type(e).__name__}: {e}", password)}


def build_models_overview(devices=None, strata=None):
    out = []
    seen_models = {}
    for d in devices or []:
        device = d.get("id") or d.get("name") or NOT_COLLECTED
        gpus = d.get("gpus") or []
        if not gpus:
            gpus = [{"index": 0, "_not_collected": True}]
        installed = d.get("models") if isinstance(d.get("models"), list) else NOT_COLLECTED
        if isinstance(installed, list):
            installed = [dict(x) if isinstance(x, dict) else {"name": str(x), "size": None} for x in installed]
        loaded = d.get("loaded_models") if isinstance(d.get("loaded_models"), list) else NOT_COLLECTED
        if isinstance(loaded, list):
            loaded = [x if isinstance(x, dict) else {"name": str(x), "size": NOT_COLLECTED,
                                                     "size_vram": NOT_COLLECTED} for x in loaded]
        for g in gpus:
            total = g.get("vram_total_mb", g.get("memory_total_mb", NOT_COLLECTED))
            used = g.get("memory_used_mb", g.get("vram_used_mb", NOT_COLLECTED))
            card_models = installed
            if isinstance(installed, list):
                card_models = []
                for model in installed:
                    row = dict(model)
                    name = str(row.get("name") or row.get("model") or "")
                    row.update(classify_model_source(name))
                    row["installed"] = True
                    size = row.get("size") or row.get("size_bytes")
                    allowed, reason = fleet_pins.validate_pin(size, total, 0)
                    row["fit"] = allowed if isinstance(size, (int, float)) and not isinstance(size, bool) and size > 0 \
                        and isinstance(total, (int, float)) and not isinstance(total, bool) and total > 0 else None
                    row["fit_reason"] = reason
                    row["enabled"] = host_models.model_enabled(device, name)
                    card_models.append(row)
                    if name and name not in seen_models:
                        seen_models[name] = {"name": name, **classify_model_source(name)}
            out.append({"device": device, "gpu_index": g.get("index", 0), "gpu_collected": not g.get("_not_collected", False), "gpu_name": g.get("name", NOT_COLLECTED),
                        "vram_total_mb": total if total is not None else NOT_COLLECTED,
                        "vram_used_mb": used if used is not None else NOT_COLLECTED,
                        "installed_models": card_models, "loaded_models": loaded,
                        "strata_assignments": d.get("strata_assignments", NOT_COLLECTED),
                        "source": d.get("model_inventory_source") or d.get("source") or NOT_COLLECTED,
                        "observed_at": d.get("model_inventory_at") or d.get("observed_at") or NOT_COLLECTED})
    source_counts = {"strata": 0, "ollama": 0, "unsloth": 0}
    for row in seen_models.values():
        kind = row.get("source_kind")
        if kind in source_counts:
            source_counts[kind] += 1
    catalog_models = sorted(seen_models.values(), key=lambda x: (x.get("source_kind", ""), x.get("name", "").lower()))
    return {"devices": out, "source": "fleet telemetry" if out else NOT_COLLECTED,
            "observed_at": time.time() if out else NOT_COLLECTED,
            "strata_front": strata if isinstance(strata, dict) and strata else NOT_COLLECTED,
            "source_counts": source_counts, "catalog_models": catalog_models}


def init_gpu_toggles(db_path):
    with sqlite3.connect(str(db_path)) as c:
        c.execute("""CREATE TABLE IF NOT EXISTS gpu_model_toggles(
            host TEXT NOT NULL, gpu INTEGER NOT NULL, model TEXT NOT NULL,
            enabled INTEGER NOT NULL, updated_at REAL NOT NULL,
            PRIMARY KEY(host, gpu, model)
        )""")


def list_gpu_toggles(db_path):
    with sqlite3.connect(str(db_path)) as c:
        c.row_factory = sqlite3.Row
        rows = c.execute("SELECT host, gpu, model, enabled, updated_at FROM gpu_model_toggles ORDER BY host, gpu, model").fetchall()
    return [{"host": r["host"], "gpu": int(r["gpu"]), "model": r["model"], "enabled": bool(r["enabled"]), "updated_at": r["updated_at"]} for r in rows]


def set_gpu_toggle(db_path, host, gpu, model, enabled):
    if not isinstance(host, str) or not host.strip():
        raise ValueError("host must be a non-empty string")
    if isinstance(gpu, bool) or not isinstance(gpu, int) or gpu < 0:
        raise ValueError("gpu must be an integer >= 0")
    model = fleet_nas_jobs.validate_model_ref(model)
    if not isinstance(enabled, bool):
        raise ValueError("enabled must be boolean")
    now = time.time()
    with sqlite3.connect(str(db_path)) as c:
        c.execute("""INSERT INTO gpu_model_toggles(host, gpu, model, enabled, updated_at)
                     VALUES(?,?,?,?,?)
                     ON CONFLICT(host, gpu, model) DO UPDATE SET enabled=excluded.enabled, updated_at=excluded.updated_at""",
                  (host.strip(), int(gpu), model, 1 if enabled else 0, now))
    return {"host": host.strip(), "gpu": int(gpu), "model": model, "enabled": bool(enabled), "updated_at": now}


def init_nas_autoupdate(db_path):
    with sqlite3.connect(str(db_path)) as c:
        c.execute("""CREATE TABLE IF NOT EXISTS nas_autoupdate_config(
            id INTEGER PRIMARY KEY CHECK(id=1),
            enabled INTEGER NOT NULL DEFAULT 0,
            interval TEXT NOT NULL DEFAULT '24h',
            auto_push INTEGER NOT NULL DEFAULT 0,
            last_run_at REAL,
            last_status TEXT,
            last_error TEXT,
            next_run_at REAL,
            updated_at REAL NOT NULL
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS nas_autoupdate_runs(
            id TEXT PRIMARY KEY,
            started_at REAL NOT NULL,
            finished_at REAL,
            status TEXT NOT NULL,
            error TEXT,
            job_id TEXT
        )""")


def get_nas_autoupdate(db_path):
    init_nas_autoupdate(db_path)
    with sqlite3.connect(str(db_path)) as c:
        c.row_factory = sqlite3.Row
        row = c.execute("SELECT * FROM nas_autoupdate_config WHERE id=1").fetchone()
        runs = c.execute("SELECT * FROM nas_autoupdate_runs ORDER BY started_at DESC LIMIT 20").fetchall()
    recent_runs = [dict(r) for r in runs]
    if row is None:
        return {"enabled": False, "interval": "24h", "auto_push": False,
                "last_run_at": "never", "last_status": "not collected",
                "last_error": None, "next_run_at": None, "recent_runs": recent_runs}
    last_run_at = row["last_run_at"] if row["last_run_at"] is not None else "never"
    last_status = row["last_status"] if row["last_status"] else "not collected"
    return {"enabled": bool(row["enabled"]), "interval": row["interval"], "auto_push": bool(row["auto_push"]),
            "last_run_at": last_run_at, "last_status": last_status,
            "last_error": row["last_error"], "next_run_at": row["next_run_at"], "recent_runs": recent_runs}


def save_nas_autoupdate(db_path, enabled, interval, auto_push):
    if not isinstance(enabled, bool):
        raise ValueError("enabled must be boolean")
    if not isinstance(auto_push, bool):
        raise ValueError("auto_push must be boolean")
    if interval not in NAS_AUTOUPDATE_INTERVALS:
        raise ValueError("interval must be one of: " + ", ".join(NAS_AUTOUPDATE_INTERVALS))
    now = time.time()
    next_run_at = (now + NAS_AUTOUPDATE_INTERVALS[interval]) if enabled else None
    init_nas_autoupdate(db_path)
    with sqlite3.connect(str(db_path)) as c:
        c.execute("""INSERT INTO nas_autoupdate_config(id, enabled, interval, auto_push, last_run_at, last_status, last_error, next_run_at, updated_at)
                     VALUES(1,?,?,?,NULL,NULL,NULL,?,?)
                     ON CONFLICT(id) DO UPDATE SET
                       enabled=excluded.enabled, interval=excluded.interval, auto_push=excluded.auto_push,
                       next_run_at=excluded.next_run_at, updated_at=excluded.updated_at""",
                  (1 if enabled else 0, interval, 1 if auto_push else 0, next_run_at, now))
    return get_nas_autoupdate(db_path)


def run_due_nas_autoupdate(db_path, jobs, runner, now=None):
    now = time.time() if now is None else float(now)
    cfg = get_nas_autoupdate(db_path)
    if not cfg["enabled"]:
        return None
    next_run_at = cfg.get("next_run_at")
    if next_run_at is None or float(next_run_at) > now:
        return None
    run_id = str(int(now * 1000)) + "-" + str(abs(hash((now, cfg["interval"]))) % 100000)
    with sqlite3.connect(str(db_path)) as c:
        c.execute("INSERT INTO nas_autoupdate_runs(id, started_at, status) VALUES(?,?,?)", (run_id, now, "running"))
        c.execute("""UPDATE nas_autoupdate_config SET last_run_at=?, last_status=?, last_error=NULL, next_run_at=?, updated_at=? WHERE id=1""",
                  (now, "running", now + NAS_AUTOUPDATE_INTERVALS.get(cfg["interval"], 86400), now))
    try:
        job = jobs.create("update", runner=runner)
        with sqlite3.connect(str(db_path)) as c:
            c.execute("UPDATE nas_autoupdate_runs SET status=?, job_id=? WHERE id=?", ("queued", job["id"], run_id))
            c.execute("UPDATE nas_autoupdate_config SET last_status=?, last_error=NULL WHERE id=1", ("queued",))
        return job
    except Exception as e:  # noqa: BLE001
        err = fleet_nas_jobs.scrub_text(f"{type(e).__name__}: {e}")
        with sqlite3.connect(str(db_path)) as c:
            c.execute("UPDATE nas_autoupdate_runs SET finished_at=?, status=?, error=? WHERE id=?",
                      (time.time(), "failed", err, run_id))
            c.execute("UPDATE nas_autoupdate_config SET last_status=?, last_error=?, next_run_at=?, updated_at=? WHERE id=1",
                      ("failed", err, now + NAS_AUTOUPDATE_INTERVALS.get(cfg["interval"], 86400), time.time()))
        return None


def copy_models_from_hub(model_hub, hub_spec, store_target, refs, known_targets, progress=lambda _: None):
    """Plan, digest-gate and space-gate a hub copy before applying anything."""
    refs = [fleet_nas_jobs.validate_model_ref(ref) for ref in refs]
    fleet_nas_jobs.validate_target(store_target, known_targets)
    src = model_hub.Node(hub_spec, getattr(model_hub, "hub_ssh_opts", model_hub.ssh_opts)())
    dst = model_hub.host_node(store_target)
    plan = model_hub.plan_models(src, dst, refs)
    for item in plan:
        manifest = item.get("manifest")
        if not manifest:
            continue
        for digest, _size in model_hub.manifest_blobs(manifest):
            rel = "blobs/" + model_hub.blob_name(digest)
            if dst.size(rel) is not None and dst.sha256(rel) != model_hub.digest_hex(digest):
                item["digest_mismatch"] = True
    df = dst.run(["df", "-PB1", "--output=avail", dst.root], timeout=8)
    free = None
    if df.returncode == 0:
        try:
            free = int(df.stdout.splitlines()[-1].strip())
        except (ValueError, IndexError):
            pass
    fleet_nas_jobs.validate_copy_plan(plan, free)
    progress(10)
    result = model_hub.apply_plan(src, dst, plan, log=lambda _: None)
    if result.get("failed"):
        raise RuntimeError(str(result["failed"][0][1])[:300])
    result["outcomes"] = [{"ref": p["ref"], "state": p["state"], "reason": p.get("reason") or ""}
                          for p in plan]
    progress(100)
    return result


def register(app, state, events, db_path, refuse, who=None, matrix_fn=None, fleet_state_fn=None, site_node_fn=None,
             read_refuse=None):
    from fastapi.responses import JSONResponse
    import fleet_settings

    fleet_pins.init(db_path)
    init_gpu_toggles(db_path)
    init_nas_autoupdate(db_path)
    jobs = fleet_nas_jobs.Jobs(db_path, events=events)
    jobs.fail_interrupted("Fleet service restarted before the NAS job reached a terminal state")

    def bad_json(message, status=400):
        return JSONResponse({"ok": False, "error": fleet_nas_jobs.scrub_text(message)}, status_code=status)

    async def body(req):
        try:
            x = await req.json()
            return x if isinstance(x, dict) else None
        except Exception:  # noqa: BLE001
            return None

    def audit(req, detail):
        if events:
            events.log("settings", path=str(req.url.path), client=who(req) if who else None,
                       why=fleet_nas_jobs.scrub_text(detail))

    @app.get("/gpu/settings/wizard")
    async def wizard_get(request: Request):
        denied = (read_refuse or refuse)(request)
        if denied is not None:
            return denied
        cfg = _read_json(settings_path(), {})
        placement = state.get("placement")
        routing_live = placement.live_status() if placement is not None else {
            "breaker_states": NOT_COLLECTED, "drained_machines": NOT_COLLECTED,
            "reservations": NOT_COLLECTED, "active_pins": NOT_COLLECTED,
            "last_rebalance_decision": NOT_COLLECTED,
        }
        return {"settings": cfg, "credentials": public_credentials(), "credential_targets": credential_targets(),
                "storage_targets": storage_targets(), "model_stores": configured_model_stores(),
                "credential_hosts": credential_hosts(),
                "nas_configured": bool(os.environ.get("FLEET_MODEL_HUB") or cfg.get("nas_hub")),
                "routing_live": routing_live}

    @app.post("/gpu/settings/wizard")
    async def wizard_save(request: Request):
        denied = refuse(request)
        if denied is not None:
            return denied
        data = await body(request)
        if data is None:
            return bad_json("JSON body required")
        try:
            saved = save_settings(data)
        except (ValueError, OSError) as e:
            return bad_json(str(e))
        audit(request, "wizard settings saved")
        return {"ok": True, "settings": saved}

    @app.get("/gpu/settings/fs/list")
    async def fs_list(request: Request, path: str):
        denied = (read_refuse or refuse)(request)
        if denied is not None:
            return denied
        try:
            return list_directories(path)
        except ValueError as e:
            return bad_json(str(e))

    @app.get("/gpu/settings/fs/disks")
    async def fs_disks(request: Request):
        denied = (read_refuse or refuse)(request)
        if denied is not None:
            return denied
        return probe_disks()

    @app.get("/gpu/settings/creds")
    async def creds_get(request: Request):
        denied = (read_refuse or refuse)(request)
        if denied is not None:
            return denied
        return {"credentials": public_credentials(), "targets": credential_targets()}

    @app.post("/gpu/settings/creds/test")
    async def creds_test(request: Request):
        denied = refuse(request)
        if denied is not None:
            return denied
        data = await body(request)
        if data is None:
            return bad_json("JSON body required")
        try:
            return test_credential(data.get("target"), data.get("username"), data.get("password"), data.get("method", "ssh"),
                                   use_stored=data.get("use_stored") is True)
        except ValueError as e:
            return bad_json(str(e))

    @app.post("/gpu/settings/creds/save")
    async def creds_save(request: Request):
        denied = refuse(request)
        if denied is not None:
            return denied
        data = await body(request)
        if data is None:
            return bad_json("JSON body required")
        try:
            pub = save_credential(data.get("target"), data.get("username"), data.get("password"), data.get("method", "ssh"))
        except (ValueError, OSError) as e:
            return bad_json(str(e))
        audit(request, f"credentials saved for {data.get('target')}")
        return {"ok": True, "credential": pub}

    async def overview():
        gpu = state.get("gpu")
        devices = gpu.snapshot() if gpu else []
        data = build_models_overview(devices, fleet_settings.strata_info())
        # A PC detected by the site remains configurable after it goes offline or
        # moves networks. The controller's matrix carries the last known group and
        # VRAM; use its shared-group inventory as the model card until telemetry
        # returns. No per-PC store is created or assumed.
        if matrix_fn is not None:
            try:
                matrix = await matrix_fn()
                cols = matrix.get("_cols") or matrix.get("columns") or []
                present = {str(row.get("gpu_name") or "").split(":", 1)[0].strip() for row in data["devices"]}
                by_device = {}
                for row in data["devices"]:
                    by_device.setdefault(row.get("device"), []).append(row)
                groups = {row.get("group"): row for row in cols if row.get("kind") == "cafe"}
                for col in cols:
                    if col.get("kind") != "cafe_pc" or not col.get("pc") or col.get("pc") in present:
                        continue
                    node = str(col.get("node") or (site_node_fn() if site_node_fn else "medianet-vm"))
                    group = groups.get(col.get("group")) or {}
                    template = next((row for row in data["devices"]
                                     if row.get("device") == node and str(row.get("gpu_name") or "").startswith(
                                         str(group.get("pcs") or "").split("-", 1)[0] + ":")), None)
                    used_indices = [int(row.get("gpu_index")) for row in by_device.get(node, [])
                                    if isinstance(row.get("gpu_index"), int) and not isinstance(row.get("gpu_index"), bool)]
                    index = max(used_indices, default=-1) + 1
                    base = dict(template or {})
                    base.update({
                        "device": node,
                        "gpu_index": index,
                        "gpu_collected": col.get("vram_mb") is not None,
                        "gpu_name": f"{col['pc']}: {col.get('gpu') or 'GPU details not collected'}",
                        "vram_total_mb": col.get("vram_mb") if col.get("vram_mb") is not None else NOT_COLLECTED,
                        "vram_used_mb": NOT_COLLECTED,
                        "installed_models": base.get("installed_models") or [],
                        "loaded_models": [],
                        "source": "shared Medianet group (last detected PC)",
                        "observed_at": col.get("restart") or NOT_COLLECTED,
                    })
                    data["devices"].append(base)
                    by_device.setdefault(node, []).append(base)
                    present.add(col["pc"])
            except Exception:
                # Persistence is an enhancement; a temporary matrix failure must not hide live telemetry.
                pass
        for card in data["devices"]:
            installed = card["installed_models"] if isinstance(card["installed_models"], list) else []
            card["suggestions"] = fleet_pins.suggestions(
                {"vram_total_mb": card["vram_total_mb"]}, installed)
        return data

    def find_card(ov, host, gpu):
        card = next((row for row in (ov.get("devices") or [])
                     if row.get("device") == host and row.get("gpu_index") == gpu), None)
        if card is None:
            raise ValueError("host/GPU not found")
        return card

    async def medianet_shared_target(card):
        """Map a controller GPU card to the shared cafe group that actually stores its models."""
        name = str(card.get("gpu_name") or "")
        pc = name.split(":", 1)[0].strip()
        if not pc:
            raise ValueError("Medianet PC name not reported for this GPU")
        if matrix_fn is None:
            raise ValueError("Medianet model matrix unavailable")
        matrix = await matrix_fn()
        cols = matrix.get("_cols") or matrix.get("columns") or []
        col = next((row for row in cols if row.get("kind") == "cafe_pc" and row.get("pc") == pc), None)
        if col is None:
            raise ValueError(f"unknown Medianet PC {pc!r}")
        if col.get("own"):
            raise ValueError(f"{pc} has its own model set; return it to its shared group before applying fit models")
        group = str(col.get("group") or "")
        if not group:
            raise ValueError(f"shared model group not reported for {pc}")
        return pc, str(col.get("node") or (site_node_fn() if site_node_fn else "medianet-vm")), group

    def queue_shared_profile(node, group, add, remove):
        f = fleet_state_fn() if fleet_state_fn else None
        if f is None:
            raise ValueError("Medianet controller unavailable")
        commands = []
        for action, refs in (("add", add), ("remove", remove)):
            for ref in refs:
                command = f.queue_command(node, "profile_model",
                                          {"action": action, "profile": group, "model": ref},
                                          3600, by="settings-fit")
                commands.append(command)
        return commands

    def record_toggles(host, gpu, enabled_refs, disabled_refs):
        for ref in enabled_refs:
            set_gpu_toggle(db_path, host, gpu, ref, True)
        for ref in disabled_refs:
            set_gpu_toggle(db_path, host, gpu, ref, False)

    async def apply_model_action(host, gpu, action, requested_models=None):
        if not isinstance(host, str) or not host.strip():
            raise ValueError("host must be a non-empty string")
        if isinstance(gpu, bool) or not isinstance(gpu, int) or gpu < 0:
            raise ValueError("gpu must be an integer >= 0")
        if action not in ("enable_fitting", "disable_all", "apply_fitting"):
            raise ValueError("action must be enable_fitting, disable_all or apply_fitting")
        ov = await overview()
        try:
            card = find_card(ov, host.strip(), gpu)
        except ValueError:
            # Older callers may post an explicit list before telemetry is available.
            # Preserve that API without making the toggle table authoritative: the
            # requested refs still update the real host policy.
            refs = requested_models if isinstance(requested_models, list) else []
            try:
                refs = [fleet_nas_jobs.validate_model_ref(ref) for ref in refs]
            except ValueError as exc:
                raise ValueError("host/GPU not found and no valid models[] fallback was supplied") from exc
            if not refs:
                raise ValueError("host/GPU not found")
            if action == "apply_fitting":
                raise ValueError("live GPU fit telemetry is required for apply_fitting")
            machine = host_models.machine_of(host.strip())
            changed, detail = host_models.set_enabled_many(machine, refs, action == "enable_fitting")
            record_toggles(host.strip(), gpu, refs if action == "enable_fitting" else [], refs if action == "disable_all" else [])
            return {"scope": "machine_policy", "machine": machine, "changed": changed, **detail,
                    "updated": len(refs)}
        installed = [str(row.get("name") or row.get("model") or "") for row in card.get("installed_models") or []
                     if isinstance(row, dict) and (row.get("name") or row.get("model"))]
        fitting = [str(row.get("name") or row.get("model") or "") for row in card.get("installed_models") or []
                   if isinstance(row, dict) and row.get("fit") is True and (row.get("name") or row.get("model"))]
        if not installed:
            raise ValueError("no installed models reported for this GPU")
        enable = fitting if action in ("enable_fitting", "apply_fitting") else []
        disable = installed if action == "disable_all" else (sorted(set(installed) - set(fitting)) if action == "apply_fitting" else [])

        gpu_state = state.get("gpu")
        controller = site_node_fn() if site_node_fn else "medianet-vm"
        is_medianet = host.strip() == controller or isinstance((getattr(gpu_state, "state", {}) or {}).get(host.strip()), dict) and \
            isinstance(((getattr(gpu_state, "state", {}) or {}).get(host.strip()) or {}).get("members"), list)
        if is_medianet:
            pc, node, group = await medianet_shared_target(card)
            # The shared group already contains these installed models. Applying
            # fit removes what is too large without queueing dozens of redundant
            # add operations; individual switches can add a NAS model later.
            commands = queue_shared_profile(node, group, enable if action != "apply_fitting" else [], disable)
            record_toggles(host.strip(), gpu, enable, disable)
            return {"scope": "shared_group", "pc": pc, "group": group,
                    "queued": len(commands), "commands": commands}

        machine = host_models.machine_of(host.strip())
        if action == "apply_fitting":
            # A split GPU host (Vulcan g0/g1) shares one model store and one
            # machine policy. Use the union of what fits any card in that machine
            # so applying on one card never disables a model the other can serve.
            machine_cards = [row for row in ov.get("devices") or []
                             if isinstance(row.get("device"), str) and host_models.machine_of(row["device"]) == machine]
            installed = sorted({str(row.get("name") or row.get("model") or "")
                                for group_card in machine_cards
                                for row in group_card.get("installed_models") or []
                                if isinstance(row, dict) and (row.get("name") or row.get("model"))})
            fitting = sorted({str(row.get("name") or row.get("model") or "")
                              for group_card in machine_cards
                              for row in group_card.get("installed_models") or []
                              if isinstance(row, dict) and row.get("fit") is True and (row.get("name") or row.get("model"))})
            changed, detail = host_models.apply_enabled_set(machine, fitting, installed)
            scope = "machine_policy"
        else:
            refs = enable if action == "enable_fitting" else disable
            changed, detail = host_models.set_enabled_many(machine, refs, action == "enable_fitting")
            scope = "machine_policy"
        record_toggles(host.strip(), gpu, enable, disable)
        return {"scope": scope, "machine": machine, "changed": changed, **detail,
                "updated": len(enable) + len(disable)}

    fleet_gpu_defaults.register(app, db_path, refuse, audit, overview, body, bad_json, read_refuse=read_refuse)

    @app.get("/gpu/settings/models/overview")
    async def models_overview(request: Request):
        denied = (read_refuse or refuse)(request)
        if denied is not None:
            return denied
        return await overview()

    @app.get("/gpu/settings/pins")
    async def pins_get(request: Request, active_only: bool = True):
        denied = (read_refuse or refuse)(request)
        if denied is not None:
            return denied
        return {"pins": fleet_pins.list_pins(db_path, active_only)}

    @app.post("/gpu/settings/pins")
    async def pins_add(request: Request):
        denied = refuse(request)
        if denied is not None:
            return denied
        data = await body(request)
        if data is None:
            return bad_json("JSON body required")
        ov = await overview()
        try:
            requested_gpu = int(data.get("gpu"))
        except (TypeError, ValueError):
            return bad_json("gpu must be an integer")
        card = None
        for candidate in ov["devices"]:
            if candidate["device"] != data.get("host"):
                continue
            try:
                candidate_gpu = int(candidate["gpu_index"])
            except (KeyError, TypeError, ValueError):
                return bad_json("GPU not collected")
            if candidate_gpu == requested_gpu:
                card = candidate
                break
        if not card:
            return bad_json("host/GPU not found", 404)
        models = card["installed_models"] if isinstance(card["installed_models"], list) else []
        mr = next((x for x in models if isinstance(x, dict) and (x.get("name") or x.get("model")) == data.get("model")), None)
        size = (mr or {}).get("size") or (mr or {}).get("size_bytes")
        try:
            sizes = {(x.get("name") or x.get("model")): (x.get("size") or x.get("size_bytes"))
                     for x in models if isinstance(x, dict)}
            existing_sizes = [sizes.get(x["model"]) for x in fleet_pins.active_pins(
                db_path, host=data.get("host"), gpu=requested_gpu)]
            if any(not isinstance(x, (int, float)) or isinstance(x, bool) or x <= 0 for x in existing_sizes):
                raise ValueError("size not collected for an active pin")
            pin = fleet_pins.add_pin(
                db_path, data.get("host"), requested_gpu, data.get("model"),
                kind=data.get("kind", "always"), reason=data.get("reason"), source="settings",
                size_bytes=size, vram_mb=card["vram_total_mb"],
                existing_pins_bytes=sum(existing_sizes),
            )
        except (ValueError, TypeError) as e:
            return bad_json(str(e), 409)
        audit(request, f"GPU pin added {pin['id']} {pin['host']}:{pin['gpu']} {pin['model']} ({pin['kind']})")
        return {"ok": True, "pin": pin}

    @app.post("/gpu/settings/pins/remove")
    async def pins_remove(request: Request):
        denied = refuse(request)
        if denied is not None:
            return denied
        data = await body(request)
        if data is None:
            return bad_json("JSON body required")
        try:
            fleet_pins.release_pin(
                db_path, data.get("id"), data.get("host"), data.get("gpu"), data.get("model"),
                data.get("released_reason") or "released from settings",
            )
        except (ValueError, TypeError) as e:
            return bad_json(str(e), 404)
        audit(request, "GPU pin removed (history retained)")
        return {"ok": True}

    def known_nas_targets():
        targets = {}
        def allowed_name(name):
            return isinstance(name, str) and fleet_nas_jobs.TARGET_RE.fullmatch(name) \
                and not fleet_nas_jobs.IP_RE.fullmatch(name)

        try:
            for host in fleet_settings.read_fleet_hosts():
                name = host.get("name")
                if allowed_name(name):
                    targets[name] = {"kind": "host", "store_target": name}
        except (OSError, ValueError, TypeError):
            pass
        gpu = state.get("gpu")
        snapshots = gpu.snapshot() if gpu else []
        controller = site_node_fn() if site_node_fn else "medianet-vm"
        for device in snapshots:
            name = device.get("name") or device.get("id")
            if not allowed_name(name) or isinstance(device.get("members"), list):
                continue
            targets[name] = {"kind": "host", "store_target": name}
            for card in device.get("gpus") or []:
                index = card.get("index") if isinstance(card, dict) else None
                if isinstance(index, int) and not isinstance(index, bool) and index >= 0:
                    targets[f"{name}:g{index}"] = {"kind": "host", "store_target": name, "gpu_index": index}
        # Medianet PCs consume the shared cafe group profiles. They are valid
        # routing and fit-application targets, but never NAS push destinations:
        # copying a model into a per-PC store would duplicate shared data and
        # contradict the site's shared-model design.
        targets.pop(controller, None)
        return targets

    @app.get("/gpu/settings/nas/catalog")
    async def nas_catalog(request: Request):
        denied = (read_refuse or refuse)(request)
        if denied is not None:
            return denied
        try:
            spec = configured_hub_spec()
        except ValueError as e:
            return {"configured": False, "hub": "", "models": [], "error": str(e)}
        try:
            models = await run_in_threadpool(list_hub_models, spec)
        except (OSError, ValueError, subprocess.SubprocessError) as e:
            return {"configured": True, "hub": spec, "models": [], "error": str(e)}
        return {"configured": True, "hub": spec, "models": models, "error": None}

    @app.get("/gpu/settings/nas/targets")
    async def nas_targets(request: Request):
        denied = (read_refuse or refuse)(request)
        if denied is not None:
            return denied
        targets = known_nas_targets()
        return {"targets": [{"id": name, **meta} for name, meta in sorted(targets.items())]}

    def runner(job, progress):
        # Home copies reuse model_hub's digest-aware planner.  Medianet never
        # receives a direct connection: queue only the signed controller op.
        target = job.get("target")
        jid = job.get("id")

        def log(line):
            if jid:
                try:
                    jobs.append_log(jid, line)
                except Exception:
                    pass

        if job["kind"] == "update":
            log("starting NAS hub update")
            from fleet import model_hub
            fleet_refs = fleet_settings.read_models_txt()
            medianet_path = Path(__file__).resolve().parent / "fleet" / "medianet-models.txt"
            medianet_refs = model_hub.read_models(medianet_path) if medianet_path.exists() else []
            # Shared Medianet PC models go first so the machines get their
            # required set before a large home-fleet model download.
            refs = list(dict.fromkeys(medianet_refs + fleet_refs))
            if not refs:
                raise RuntimeError("no models configured in models.txt")
            refs = [fleet_nas_jobs.validate_model_ref(ref) for ref in refs]
            log(f"updating {len(refs)} model(s) on NAS hub ({len(fleet_refs)} fleet, {len(medianet_refs)} Medianet PC)")
            hub_spec = configured_hub_spec()
            env = dict(os.environ)
            env["FLEET_MODEL_HUB"] = hub_spec
            env["PYTHONUNBUFFERED"] = "1"
            seed_sources = []
            local_addresses = set(subprocess.run(["hostname", "-I"], capture_output=True, text=True, timeout=5).stdout.split())
            ssh_user = os.environ.get("FLEET_USER") or os.environ.get("USER", "")
            for host, path in configured_model_stores().items():
                try:
                    # Store keys are dashboard machine names (raider,
                    # vulcan-g0, ...). Resolve those to their fleet IP first;
                    # SSHing to the display name can wait for DNS on every
                    # update even though the fleet already knows the address.
                    address = _connection_host(_machine_name(host))
                    source = path if address in local_addresses or address in model_hub.LOCAL_NAMES else f"{ssh_user}@{address}:{path}"
                    if source not in seed_sources:
                        seed_sources.append(source)
                except Exception:  # noqa: BLE001 - an unavailable source is not fatal
                    continue
            env["FLEET_MODEL_SEED_STORES"] = ";".join(seed_sources)
            proc = subprocess.Popen(
                [sys.executable, "-u", os.path.join(os.path.dirname(__file__), "fleet", "model_hub.py"), "pull", *refs],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1, env=env,
                start_new_session=True,
            )
            messages = queue.Queue()

            def read_output():
                buffer = ""

                def emit(value):
                    clean = fleet_nas_jobs.scrub_text(value, limit=1000).strip()
                    if clean:
                        messages.put(clean)

                try:
                    while True:
                        chunk = proc.stdout.read(4096)
                        if not chunk:
                            break
                        buffer += chunk
                        # Ollama redraws progress with CR and ANSI controls. Split
                        # both forms so the dashboard receives current output
                        # instead of one enormous line when the process exits.
                        parts = re.split(r"[\r\n]+", buffer)
                        buffer = parts.pop()
                        for part in parts:
                            emit(part)
                    emit(buffer)
                finally:
                    messages.put(None)

            import threading
            threading.Thread(target=read_output, daemon=True, name="nas-update-output").start()
            try:
                deadline_seconds = max(60, int(os.environ.get("FLEET_NAS_UPDATE_TIMEOUT_SECONDS", "43200")))
            except ValueError:
                deadline_seconds = 43200
            started_at = time.monotonic()
            deadline = started_at + deadline_seconds
            last_ollama_log = started_at
            completed = 0
            last_line = "starting model download"
            while True:
                try:
                    line = messages.get(timeout=20)
                except queue.Empty:
                    if time.monotonic() >= deadline:
                        try:
                            os.killpg(proc.pid, 15)
                        except OSError:
                            proc.terminate()
                        raise subprocess.TimeoutExpired(proc.args, deadline_seconds)
                    elapsed = int(time.monotonic() - started_at)
                    log(f"NAS update still running: {completed}/{len(refs)} models completed, {elapsed}s elapsed")
                    continue
                if line is None:
                    break
                line = str(line).strip()
                if not line:
                    continue
                last_line = line[-500:]
                if re.search(r"pulling\s+[0-9a-f]+:\s+\d+%", line, re.IGNORECASE):
                    now = time.monotonic()
                    if now - last_ollama_log < 15:
                        continue
                    last_ollama_log = now
                log(line)
                match = re.match(r"progress\s+(\d+)/(\d+)", line, re.IGNORECASE)
                if match:
                    completed = min(len(refs), int(match.group(1)))
                    progress(round(100.0 * completed / max(1, len(refs)), 1))
                if time.monotonic() >= deadline:
                    try:
                        os.killpg(proc.pid, 15)
                    except OSError:
                        proc.terminate()
                    raise subprocess.TimeoutExpired(proc.args, deadline_seconds)
            returncode = proc.wait(timeout=10)
            if returncode:
                raise RuntimeError("model_hub update failed: " + last_line)
            hub = model_hub.Node(hub_spec, getattr(model_hub, "hub_ssh_opts", model_hub.ssh_opts)())
            outcomes = []
            for ref in refs:
                if hub.read_text(model_hub.manifest_rel(ref)):
                    state = "available"
                elif ref in model_hub.MANUAL_ONLY_REFS:
                    state = "manual-required"
                else:
                    state = "missing"
                outcomes.append({"ref": ref, "state": state})
            missing = [row["ref"] for row in outcomes if row["state"] == "missing"]
            if missing:
                raise RuntimeError("update completed without hub manifests for: " + ", ".join(missing))
            log("NAS hub update complete")
            progress(100)
            return {"outcomes": outcomes, "work": "model_hub pull completed"}
        meta = fleet_nas_jobs.validate_target(target, known_nas_targets()) if target else None
        from fleet import model_hub
        stores = configured_model_stores()
        store_target = meta.get("store_target") or target
        if store_target not in stores:
            raise RuntimeError("target has no FLEET_MODEL_STORES mapping")
        models = [fleet_nas_jobs.validate_model_ref(model) for model in (job.get("models") or [])]
        log(f"starting model push to {store_target} ({len(models)} model(s))")
        result = copy_models_from_hub(
            model_hub, configured_hub_spec(), store_target, models, known_nas_targets(),
            lambda p: (log(f"progress {int(p)}%"), progress(p))[-1]
        )
        for outcome in (result or {}).get("outcomes") or []:
            log(f"{outcome.get('ref')}: {outcome.get('state')} {outcome.get('reason') or ''}".strip())
        log("model push complete")
        return result

    @app.post("/gpu/settings/nas/update")
    async def nas_update(request: Request):
        denied = refuse(request)
        if denied is not None:
            return denied
        try:
            configured_hub_spec()
        except ValueError:
            return bad_json("NAS not configured", 409)
        try:
            j = jobs.create_unique("update", runner=runner)
        except fleet_nas_jobs.ActiveJobExists as e:
            return JSONResponse({"ok": False, "error": "NAS update is already running", "job": e.job}, status_code=409)
        return JSONResponse({"ok": True, "job": j}, status_code=202)

    @app.post("/gpu/settings/nas/push")
    async def nas_push(request: Request):
        denied = refuse(request)
        if denied is not None:
            return denied
        data = await body(request)
        if data is None or not isinstance(data.get("models"), list) or not data["models"]:
            return bad_json("target and non-empty models[] required")
        try:
            fleet_nas_jobs.validate_target(data.get("target"), known_nas_targets())
            models = [fleet_nas_jobs.validate_model_ref(ref) for ref in data["models"]]
        except ValueError as e:
            return bad_json(str(e))
        j = jobs.create("push", data.get("target"), models, runner=runner)
        return JSONResponse({"ok": True, "job": j}, status_code=202)

    @app.get("/gpu/settings/nas/jobs")
    async def nas_jobs(request: Request):
        denied = (read_refuse or refuse)(request)
        if denied is not None:
            return denied
        return {"jobs": jobs.list()}

    @app.get("/gpu/settings/nas/jobs/{jid}")
    async def nas_job(jid: str, request: Request):
        denied = (read_refuse or refuse)(request)
        if denied is not None:
            return denied
        try:
            return jobs.get(jid)
        except KeyError:
            return bad_json("unknown job", 404)

    @app.get("/gpu/settings/jobs/live")
    async def jobs_live(request: Request):
        denied = (read_refuse or refuse)(request)
        if denied is not None:
            return denied
        rows = jobs.list()
        return {"jobs": rows, "active_count": sum(1 for j in rows if j.get("state") in ("queued", "running"))}

    @app.get("/gpu/settings/gpu-models")
    async def gpu_models_get(request: Request):
        denied = (read_refuse or refuse)(request)
        if denied is not None:
            return denied
        return {"toggles": list_gpu_toggles(db_path)}

    @app.post("/gpu/settings/gpu-models/toggle")
    async def gpu_models_toggle(request: Request):
        denied = refuse(request)
        if denied is not None:
            return denied
        data = await body(request)
        if data is None:
            return bad_json("JSON body required")
        enabled = data.get("enabled")
        if not isinstance(enabled, bool):
            return bad_json("enabled must be boolean")
        try:
            ref = fleet_nas_jobs.validate_model_ref(data.get("model"))
            action = "enable_fitting" if enabled else "disable_all"
            ov = await overview()
            host = str(data.get("host") or "").strip()
            gpu_state = state.get("gpu")
            controller = site_node_fn() if site_node_fn else "medianet-vm"
            entry = (getattr(gpu_state, "state", {}) or {}).get(host) if gpu_state else None
            is_medianet = host == controller or isinstance(entry, dict) and isinstance(entry.get("members"), list)
            try:
                card = find_card(ov, host, data.get("gpu"))
            except ValueError:
                if is_medianet:
                    raise
                card = None
            if is_medianet:
                if card is None:
                    raise ValueError("Medianet PC card not found")
                pc, node, group = await medianet_shared_target(card)
                commands = queue_shared_profile(node, group, [ref] if enabled else [], [] if enabled else [ref])
                record_toggles(host, int(data["gpu"]), [ref] if enabled else [], [] if enabled else [ref])
                result = {"scope": "shared_group", "pc": pc, "group": group,
                          "queued": len(commands), "commands": commands}
            else:
                machine = host_models.machine_of(host)
                changed, detail = host_models.set_enabled_many(machine, [ref], enabled)
                record_toggles(host, int(data["gpu"]), [ref] if enabled else [], [] if enabled else [ref])
                result = {"scope": "machine_policy", "machine": machine, "changed": changed, **detail}
        except (ValueError, TypeError, host_models.PolicyConflict) as e:
            return bad_json(str(e), 409 if isinstance(e, host_models.PolicyConflict) else 400)
        audit(request, f"gpu model toggle {host}:{data['gpu']} {ref} enabled={enabled} scope={result['scope']}")
        return {"ok": True, "toggle": set_gpu_toggle(db_path, host, int(data["gpu"]), ref, enabled), **result}

    @app.post("/gpu/settings/gpu-models/bulk")
    async def gpu_models_bulk(request: Request):
        denied = refuse(request)
        if denied is not None:
            return denied
        data = await body(request)
        if data is None:
            return bad_json("JSON body required")
        try:
            result = await apply_model_action(data.get("host"), data.get("gpu"), data.get("action"), data.get("models"))
        except (ValueError, TypeError, host_models.PolicyConflict) as e:
            return bad_json(str(e), 409 if isinstance(e, host_models.PolicyConflict) else 400)
        audit(request, f"gpu model bulk {data.get('action')} {data.get('host')}:{data.get('gpu')} scope={result['scope']}")
        return {"ok": True, **result, "toggles": list_gpu_toggles(db_path)}

    @app.get("/gpu/settings/nas/autoupdate")
    async def nas_autoupdate_get(request: Request):
        denied = (read_refuse or refuse)(request)
        if denied is not None:
            return denied
        return get_nas_autoupdate(db_path)

    @app.post("/gpu/settings/nas/autoupdate")
    async def nas_autoupdate_save(request: Request):
        denied = refuse(request)
        if denied is not None:
            return denied
        data = await body(request)
        if data is None:
            return bad_json("JSON body required")
        try:
            cfg = save_nas_autoupdate(db_path, data.get("enabled"), data.get("interval"), data.get("auto_push"))
        except (ValueError, TypeError) as e:
            return bad_json(str(e))
        audit(request, f"nas autoupdate saved enabled={cfg['enabled']} interval={cfg['interval']} auto_push={cfg['auto_push']}")
        return {"ok": True, "autoupdate": cfg}
