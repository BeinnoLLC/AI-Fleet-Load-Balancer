"""Fleet model placement from the dashboard: one matrix of model x host, and install / remove per cell.

GET  /gpu/models/matrix       rows = models (union of every host's own inventory, the cafe profile stores and the
                              cafe main store); columns = home hosts (Ollama, llama-server read-only) and the cafe
                              groups (cafe-1660, cafe-3070, one per profile directory on the NAS). Each cell:
                              installed, fits (size x 1.2 + 1.5 GB vs that host's / group's VRAM, fleet_vramfit),
                              and the row carries size, quant label and the "unsloth" flag.
                              Plus one column per enrolled cafe PC (pc-<name>, from the site's state-frame nodes that
                              reach the hub): online / busy, VRAM + fit limit, the folder it really uses (models_path),
                              whether it follows its group or has its own set (profiles/pc-<name>), and "applies at
                              next restart" while the folder it runs from is not the one it should use.
POST /gpu/models/install      {"host"|"group"|"pc", "model", "force"?}: home Ollama host -> streamed /api/pull on that
                              host's Ollama; cafe group -> signed site op profile_model {action: add}. -> {"job": id}
POST /gpu/models/remove       {"host"|"group"|"pc", "model", "confirm": true, "override"?}: home host -> /api/delete;
                              cafe group -> profile_model {action: remove}. A PC (pc: medianet4) is managed only
                              when it has its own set: the op then targets profiles/pc-<name> (applies live). Refused without confirm; 409 when a Hermes
                              config names the model, unless override.
POST /gpu/models/pc-profile   {"pc", "mode": "own"}: profile_model pc_own (seeded from its group);
                              {"pc", "mode": "group", "confirm": true}: profile_model pc_group (deletes only that PC's
                              folder). The site then re-runs that PC's node once it is idle (no customer, nothing in
                              flight) so it picks the folder again.
GET  /gpu/models/jobs/{id}    progress of one job; GET /gpu/models/jobs lists recent ones.

Home machines (raider, sonic, vulcan) - the dashboard is the source of truth for what each one carries:
  * every home cell also says its policy from fleet/host-models.json (host_models.policy): enabled, disabled-exact
    (an exact "disable" entry, which is what the dashboard writes), disabled-rule (a glob), not-enabled; plus
    sync_pull (in fleet/models.txt, enabled, missing, synced machine: the next fleet-sync pulls it), routing_blocked
    (installed but disabled), the installed digest, the pin and update_available (vs the last registry check).
  * Remove on a home host writes the exact ref into that machine's "disable" list after the delete (also when the
    model was already absent), so the next sync does not pull it back. Install drops an exact "disable" entry (and adds
    the exact ref to "enable" when no enable entry matches). A glob that disables the model is never edited for you:
    Install answers 409 naming the glob; change it on the Settings tab.
  * vulcan-g0 and vulcan-g1 are one machine with one model store: their cells show the same state, and install /
    remove / update act once on the machine (through whichever of the two fronts is online) with one policy entry.
POST /gpu/models/policy       {"host", "model", "enabled": bool, "confirm": true (disable)} policy only: no download, no delete.
POST /gpu/models/pin          {"host", "model", "pin": bool} pin = freeze the installed digest on that machine (sync and
                              Update leave it alone); pin: false unpins.
POST /gpu/models/update       {"host", "model"} or {"model", "all": true}: re-pull the same tag on that machine / every
                              home machine that has it (pinned machines are skipped and listed).
POST /gpu/models/check-updates  fetch the registry digest of every model installed on a home host (on demand only, never
                              on a timer; cached in FLEET_MODEL_LATEST_FILE, default ~/.cache/openjev/model-latest.json).
Every policy change is audited: an events.db row (kind "policy": who = client address, what, when) and, on the hub,
a line in the fleet audit.log.

Write guard (write_allowed, used by every POST here and by fleet_settings): on top of the LAN rule below, a write needs
Content-Type: application/json, an Origin (or Referer) whose host:port equals the request's Host header, and the page's
CSRF token in X-Fleet-CSRF (CSRF_TOKEN: random per front process, written into the dashboard HTML; a restart means
"reload the page"). Only a loopback client that sends neither Origin nor Referer (a CLI on this machine) skips the
Origin and token checks. The /fleet/tunnel WebSocket carries hub->site requests only: a site never sends HTTP into
this app through it, so nothing on the VM can arrive here as a loopback client.

Security: the POST routes answer only direct LAN / loopback clients (FLEET_MODELS_LAN, default 192.168.1.0/24) and
refuse any request that came through Cloudflare (a cf-* header such as CF-Connecting-IP / Cf-Ray, or a public Host
name from FLEET_PUBLIC_HOSTS), so ollama.beinno.com / llm.beinno.com stay view-only. The matrix says can_manage.

How hosts are reached: this front's own Ollama is the raw upstream (127.0.0.1:11435); a peer front (vulcan-g0/g1)
gets the call on its front URL with X-Fleet-Hop: 1 (non-inference paths go straight to that front's own Ollama);
a push host with role "ollama" (sonic) is a raw Ollama proxy. A site controller (medianet-vm) is never a column:
its PCs are the cafe groups. Routing and admission are not touched by anything here.
"""

import asyncio
import glob
import ipaddress
import json
import os
import re
import secrets
import time

import fleet_models as fm
import host_models as hmod
import fleet_site_pcprofile as fpp
import fleet_site_profiles as fsp
import fleet_vramfit as vf

SITE_NODE_DEFAULT = "medianet-vm"
SITE_LIST_MAX_AGE_S = 300.0
SITE_LIST_BUSY_S = 60.0
CACHE_S = 10.0
KNOWN_GROUPS = {"1660": "medianet1-5 (GTX 1650 4 GB)", "3070": "medianet6-11 (RTX 3070 8 GB)"}
QUANT_RE = re.compile(r"(?i)(?<![A-Za-z0-9])((?:UD-)?(?:I?Q\d[A-Z0-9_]*|BF16|F16|FP16|F32|MXFP4))(?![A-Za-z0-9])")
JOBS_KEEP = 100
TOO_OLD = "site controller too old for per-PC sets: publish a fleet release to the site VM first"
# what a site without per-PC sets answers to pc_own / pc_group (fleet_site_profiles.validate_args before 2026-12-16)
OLD_SITE_ERROR = re.compile(r"profile_model needs action add, remove or list|a per-PC profile must|profile must be a profile directory")


def site_node() -> str:
    return os.environ.get("FLEET_MODELS_SITE_NODE") or SITE_NODE_DEFAULT


# ---------------------------------------------------------------- pure helpers
def norm(name: str) -> str:
    n = str(name or "").strip()
    last = n.rsplit("/", 1)[-1]
    return n if (":" in last or not n) else n + ":latest"


def quant_label(name: str, details_quant: str | None = None) -> str:
    if details_quant:
        return str(details_quant)
    tag = str(name or "").rsplit(":", 1)[-1] if ":" in str(name or "") else ""
    m = QUANT_RE.search(tag) or QUANT_RE.search(str(name or "").rsplit("/", 1)[-1])
    return m.group(1) if m else ""


def is_unsloth(name: str) -> bool:
    n = str(name or "").lower()
    return "unsloth" in n


def is_cloud(name: str) -> bool:
    return fsp.is_cloud(name)


def manage_allowed(client_host: str, headers, public_hosts: str | None = None, lan: str | None = None) -> tuple[bool, str]:
    """(allowed, reason): may this request change models? Direct LAN/loopback only, never via Cloudflare."""
    names = [str(k).lower() for k in (headers.keys() if hasattr(headers, "keys") else headers)]
    if any(k.startswith("cf-") for k in names):
        return False, "came through Cloudflare: the public dashboard is view-only"
    pub = [x.strip().lower() for x in (public_hosts if public_hosts is not None
                                        else os.environ.get("FLEET_PUBLIC_HOSTS", "ollama.beinno.com,llm.beinno.com")).split(",") if x.strip()]
    host = ""
    try:
        host = str(headers.get("host") or "").lower().rsplit(":", 1)[0] if not str(headers.get("host") or "").startswith("[") else ""
    except Exception:  # noqa: BLE001
        host = ""
    if host and host in pub:
        return False, f"public host {host}: view-only"
    try:
        ip = ipaddress.ip_address((client_host or "").split("%")[0])
    except ValueError:
        return False, "unknown client address"
    if ip.is_loopback:
        return True, ""
    nets = [x.strip() for x in (lan if lan is not None else os.environ.get("FLEET_MODELS_LAN", "192.168.1.0/24")).split(",") if x.strip()]
    for n in nets:
        try:
            if ip in ipaddress.ip_network(n, strict=False):
                return True, ""
        except ValueError:
            continue
    return False, "model changes are allowed from the home LAN only"


CSRF_TOKEN = os.environ.get("FLEET_CSRF_TOKEN") or secrets.token_urlsafe(24)
CSRF_HEADER = "x-fleet-csrf"


def write_allowed(client_host: str, headers, public_hosts: str | None = None, lan: str | None = None,
                  token: str | None = None) -> tuple[bool, str]:
    """(allowed, reason) for a state-changing request: manage_allowed + JSON content type + same-origin + CSRF token."""
    ok, why = manage_allowed(client_host, headers, public_hosts, lan)
    if not ok:
        return ok, why
    get = (lambda k: headers.get(k)) if hasattr(headers, "get") else (lambda k: None)
    ct = str(get("content-type") or "").split(";", 1)[0].strip().lower()
    if ct != "application/json":
        return False, "write requests need Content-Type: application/json"
    origin, referer = get("origin"), get("referer")
    try:
        loop = ipaddress.ip_address((client_host or "").split("%")[0]).is_loopback
    except ValueError:
        loop = False
    if not origin and not referer:
        return (True, "") if loop else (False, "write requests from a browser need an Origin or Referer header")
    from urllib.parse import urlsplit
    src = origin if origin else referer
    try:
        netloc = urlsplit(str(src)).netloc.lower() if str(src) != "null" else ""
    except ValueError:
        netloc = ""
    host = str(get("host") or "").lower()
    if not netloc or not host or netloc != host:
        return False, "cross-origin write refused (Origin/Referer does not match Host)"
    import hmac
    if not hmac.compare_digest(str(get(CSRF_HEADER) or ""), token or CSRF_TOKEN):
        return False, "missing or stale page token: reload the dashboard"
    return True, ""


def hermes_home() -> str:
    return os.environ.get("FLEET_HERMES_HOME") or os.path.expanduser("~/.hermes")


def hermes_refs(model: str, home: str | None = None) -> list:
    """Hermes config files whose text names this model (read-only). Paths relative to the Hermes home."""
    home = home or hermes_home()
    names = {str(model)}
    if str(model).endswith(":latest"):
        names.add(str(model)[: -len(":latest")])
    pats = [re.compile(r"(?<![\w.:/-])" + re.escape(n) + r"(?![\w.:]|-(?!ctx\d+k))") for n in names]
    out = []
    for p in [os.path.join(home, "config.yaml")] + sorted(glob.glob(os.path.join(home, "profiles", "*", "config.yaml"))):
        try:
            txt = open(p, encoding="utf-8", errors="replace").read()
        except OSError:
            continue
        if any(rx.search(txt) for rx in pats):
            out.append(os.path.relpath(p, home))
    return out


def host_vram_mb(h: dict, cfg: dict):
    gpus = h.get("gpus") or []
    gi = cfg.get("gpu_index")
    if isinstance(gi, int) and not isinstance(gi, bool):
        sel = [g for g in gpus if isinstance(g, dict) and g.get("index") == gi]
        if sel:
            return vf.largest_vram_mb(sel)
    return vf.largest_vram_mb(gpus)


def classify_host(h: dict, cfg: dict, entry: dict, upstream: str) -> dict:
    """Column descriptor for one snapshot host, or None for a site controller (its PCs are the cafe groups)."""
    if isinstance((entry or {}).get("members"), list):
        return None
    col = {"id": h.get("name"), "label": h.get("name"), "online": bool(h.get("online")), "vram_mb": host_vram_mb(h, cfg),
           "manageable": False, "note": "", "base": None, "hop": False}
    if h.get("backend") == "llama_server" or cfg.get("backend") == "llama_server":
        col.update(kind="llama_server", note="llama-server (Unsloth): read-only, models come from its files")
    elif h.get("is_self"):
        col.update(kind="ollama", manageable=True, base=upstream.rstrip("/"))
    elif (h.get("mode") or cfg.get("mode")) == "push":
        if cfg.get("role") == "ollama" and h.get("url"):
            col.update(kind="ollama", manageable=True, base=str(h["url"]).rstrip("/"))
        else:
            col.update(kind="push", note="push host without an Ollama API: read-only")
    elif h.get("url"):
        col.update(kind="ollama", manageable=True, base=str(h["url"]).rstrip("/"), hop=True)
    else:
        col.update(kind="unknown", note="no address")
    limit, why = vf.max_model_bytes(col["vram_mb"], pc=False)
    col["limit_bytes"], col["limit_reason"] = limit, why
    return col


def latest_site_inventory(commands: list) -> dict | None:
    """Newest profile_model result that carries an inventory (list, add and remove all do)."""
    best = None
    for c in commands or []:
        if c.get("op") != "profile_model" or c.get("status") != "done":
            continue
        inv = ((c.get("result") or {}).get("result") or {}).get("inventory")
        if isinstance(inv, dict) and (best is None or (inv.get("at") or 0) > (best.get("at") or 0)):
            best = inv
    return best


def pending_site_list(commands: list) -> bool:
    return any(c.get("op") == "profile_model" and (c.get("args") or {}).get("action") == "list"
               and c.get("status") in ("queued", "delivered") for c in commands or [])


_PC_VRAM_SEEN: dict = {}           # last VRAM (MB) each cafe PC reported in this process: an offline PC keeps its group
PC_NAME_GROUP = re.compile(r"^medianet(\d+)$", re.I)


def name_group(name: str) -> str | None:
    """Fallback group by the cafe's naming: medianet1-5 -> 1660, medianet6-11 -> 3070."""
    m = PC_NAME_GROUP.match(str(name or ""))
    if not m:
        return None
    n = int(m.group(1))
    return "1660" if 1 <= n <= 5 else "3070" if 6 <= n <= 11 else None


def pc_column(mem: dict, node: str, site_inv: dict | None) -> dict | None:
    """Column for one cafe PC (a state-frame node of the site controller), or None for a row that is not an
    enrolled PC (a Gizmo-only entry). Its folder: profiles/pc-<name> when the site inventory has it, else the GPU
    group enroll.ps1 picks by VRAM; models_path is the folder the PC actually runs from."""
    if not isinstance(mem, dict) or not isinstance(mem.get("name"), str):
        return None
    name = mem["name"]
    if str(mem.get("node_id") or "").startswith("gizmo:"):
        return None
    valid = bool(fsp.PC_NAME_RE.match(name))
    profs = (site_inv or {}).get("profiles") or {}
    own_prof = fsp.PC_PREFIX + name
    exists = own_prof in profs
    retiring = bool(exists and (profs.get(own_prof) or {}).get("retiring"))
    own = (exists and not retiring) if site_inv else None
    supported = isinstance(mem.get("pc_sets"), int) and not isinstance(mem.get("pc_sets"), bool) and mem["pc_sets"] >= 1
    vg = mem.get("vram_gb")
    vram = round(float(vg) * 1024) if isinstance(vg, (int, float)) and not isinstance(vg, bool) and vg > 0 else None
    mp = mem.get("models_path") if isinstance(mem.get("models_path"), str) else None
    folder = fpp.folder_of(mp)
    if exists and (profs.get(own_prof) or {}).get("vram_mb"):
        vram = vram or profs[own_prof]["vram_mb"]
    group_src = "vram" if vram else None
    if vram:
        _PC_VRAM_SEEN[name] = vram
    elif _PC_VRAM_SEEN.get(name):
        vram, group_src = _PC_VRAM_SEEN[name], "last seen VRAM"
    group = fsp.group_for_vram(vram)
    if not group and (folder in KNOWN_GROUPS or folder in profs and not fsp.is_pc_profile(folder)):
        group, group_src = folder, "folder"
    if not group and name_group(name):
        group, group_src = name_group(name), "last seen (by name)"
    profile = own_prof if own else group
    limit, why = vf.max_model_bytes(vram, pc=True) if vram else (None, "VRAM unknown")
    inflight = mem.get("inflight") if isinstance(mem.get("inflight"), int) else 0
    customer = bool(mem.get("customer_active")) or bool((mem.get("gizmo") or {}).get("session"))
    busy_reason = ("customer session" if customer else "request in flight" if inflight >= 1
                   else (mem.get("yield_reason") or "yielded") if mem.get("yielded") else "")
    pending = bool(site_inv is not None and folder and profile and folder != profile.lower())
    rs = mem.get("profile_restart") if isinstance(mem.get("profile_restart"), dict) else None
    note = ""
    if not valid:
        note = "PC name not supported for per-PC sets"
    elif not supported:
        note = TOO_OLD
    elif site_inv is None:
        note = "no inventory from the site yet"
    elif retiring:
        note = (f"returning to group cafe-{group} (applies at next restart)" if pending
                else f"back on cafe-{group}: its old folder is being deleted")
    elif not own:
        note = f"follows group cafe-{group}" if group else "group unknown (no VRAM reported)"
    return {"id": f"pc-{name}", "label": name, "kind": "cafe_pc", "pc": name, "node": node,
            "online": bool(mem.get("online")), "busy": bool(busy_reason) and bool(mem.get("online")), "busy_reason": busy_reason,
            "vram_mb": vram, "limit_bytes": limit, "limit_reason": why, "gpu": mem.get("gpu"),
            "models_path": mp, "folder": folder or None, "group": group, "group_source": group_src, "own": own, "retiring": retiring, "profile": profile,
            "follows": None if own is None else ("own" if own else "returning" if retiring else "group"),
            "applies_at_restart": pending, "restart": rs, "site_supports": supported,
            "manageable": bool(valid and supported and own),
            "can_own": bool(valid and supported and (retiring or (own is False and group and group in profs))),
            "can_group": bool(valid and supported and own), "note": note}


def build_matrix(hosts: list, host_cfg, state_entries: dict, upstream: str, site_inv: dict | None,
                 local_details: dict | None = None) -> dict:
    """hosts = GpuMonitor.snapshot(); host_cfg(url) -> fleet_hosts entry; state_entries = GpuMonitor.state;
    site_inv = the site's profile inventory (or None); local_details = {name: quantization_level}."""
    local_details = local_details or {}
    cols, rows = [], {}

    def row(name, size=None):
        r = rows.get(name)
        if r is None:
            r = rows[name] = {"model": name, "size": None, "quant": quant_label(name, local_details.get(name)),
                              "unsloth": is_unsloth(name), "in_main_store": False, "cells": {}}
        if size and not r["size"]:
            r["size"] = int(size)
        return r

    have = {}
    for h in hosts or []:
        cfg = host_cfg(h.get("url") or "") or {}
        col = classify_host(h, cfg, (state_entries or {}).get(h.get("name")) or {}, upstream)
        if col is None:
            continue
        cols.append(col)
        names = set()
        for m in h.get("models") or []:
            n = m.get("name") if isinstance(m, dict) else m
            if not isinstance(n, str) or not n or is_cloud(n):
                continue
            n = n if col["kind"] == "llama_server" else norm(n)
            names.add(n)
            row(n, m.get("size") if isinstance(m, dict) else None)
        have[col["id"]] = names
    node = site_node()
    profs = (site_inv or {}).get("profiles") or {}
    for p in sorted(set(profs) | (set() if site_inv else set(KNOWN_GROUPS))):
        if fsp.is_pc_profile(p):
            continue                        # a PC's own set is that PC's column
        info = profs.get(p) or {}
        vram = info.get("vram_mb") or fsp.PROFILE_VRAM_MB.get(p)
        limit, why = vf.max_model_bytes(vram, pc=True) if vram else (None, "VRAM unknown")
        cid = f"cafe-{p}"
        cols.append({"id": cid, "label": cid, "kind": "cafe", "profile": p, "node": node, "pcs": KNOWN_GROUPS.get(p, ""),
                     "vram_mb": vram, "limit_bytes": limit, "limit_reason": why, "online": site_inv is not None,
                     "manageable": True, "note": "" if site_inv else "no inventory from the site yet"})
        names = set()
        for m in info.get("models") or []:
            n = norm(m.get("name"))
            if n and not is_cloud(n):
                names.add(n)
                row(n, m.get("size"))
        have[cid] = names
    for m in (site_inv or {}).get("main") or []:
        n = norm(m.get("name"))
        if n and not is_cloud(n):
            row(n, m.get("size"))["in_main_store"] = True
    live = {}
    for mem in ((state_entries or {}).get(node) or {}).get("members") or []:
        col = pc_column(mem, node, site_inv)
        if col is None:
            continue
        cols.append(col)
        names = set()
        for m in ((profs.get(col["profile"]) or {}).get("models") or []) if col.get("profile") else []:
            n = norm(m.get("name"))
            if n and not is_cloud(n):
                names.add(n)
                row(n, m.get("size"))
        have[col["id"]] = names
        lv = set()
        for m in (mem.get("pc_models") if isinstance(mem.get("pc_models"), list) else mem.get("models")) or []:
            n = m.get("name") if isinstance(m, dict) else m
            if isinstance(n, str) and n and not is_cloud(n):
                lv.add(norm(n))
                row(norm(n), m.get("size") if isinstance(m, dict) else None)
        live[col["id"]] = lv
    for r in rows.values():
        for c in cols:
            inst = r["model"] in have.get(c["id"], set())
            if c["kind"] in ("cafe", "cafe_pc"):
                ok, why = vf.model_fits(r["size"], c["vram_mb"], pc=True) if c["vram_mb"] else (None, "VRAM unknown")
            else:
                ok, why = vf.model_fits(r["size"], c["vram_mb"], pc=False) if c["vram_mb"] else (None, "VRAM unknown")
            if r["size"] is None:
                ok, why = None, "size unknown"
            r["cells"][c["id"]] = {"installed": inst, "fits": ok, "fit_reason": why}
            if c["kind"] == "cafe_pc":
                r["cells"][c["id"]]["live"] = r["model"] in live.get(c["id"], set())
        r["size_gb"] = round(r["size"] / 1e9, 2) if r["size"] else None
    out_cols = [{k: v for k, v in c.items() if k not in ("base", "hop")} for c in cols]
    return {"columns": out_cols, "rows": sorted(rows.values(), key=lambda r: r["model"].lower()),
            "_cols": cols, "site": {"node": node, "inventory_at": (site_inv or {}).get("at"), "free_gb": (site_inv or {}).get("free_gb")}}


# ---------------------------------------------------------------- home machines: policy, versions, catalogue
HOME_KINDS = ("ollama", "push", "llama_server", "unknown")
REPO_DIR = os.path.dirname(os.path.abspath(__file__))


def catalogue_path() -> str:
    return hmod.active_path("models.txt")


def read_catalogue() -> list:
    try:
        return [norm(x) for x in hmod.read_catalogue(catalogue_path())]
    except OSError:
        return []


def fleet_env_value(key: str, path: str | None = None) -> str:
    """A variable's value from fleet/fleet.env: KEY="${KEY:-default}" -> default, KEY="v" -> v (environment wins)."""
    if os.environ.get(key):
        return os.environ[key]
    path = path or os.environ.get("FLEET_ENV_FILE") or os.path.join(REPO_DIR, "fleet", "fleet.env")
    try:
        txt = open(path, encoding="utf-8").read()
    except OSError:
        return ""
    m = re.search(r'(?m)^[ \t]*' + re.escape(key) + r'=(["\']?)(.*?)\1[ \t]*(?:#.*)?$', txt)
    if not m:
        return ""
    v = m.group(2)
    d = re.fullmatch(r"\$\{" + re.escape(key) + r":-(.*)\}", v)
    return d.group(1) if d else v


def synced_machines() -> set:
    """Machines fleet-sync.sh converges (FLEET_HOSTS mapped through FLEET_HOST_MACHINES)."""
    mp = {}
    for item in fleet_env_value("FLEET_HOST_MACHINES").split():
        k, _, v = item.partition("=")
        if v:
            mp[k.strip()] = v.strip().lower()
    return {mp.get(h, h).lower() for h in fleet_env_value("FLEET_HOSTS").split()}


def short_digest(d) -> str | None:
    d = str(d or "")
    d = d.split(":", 1)[1] if d.startswith("sha256:") else d
    return d[:12] if d else None


def full_digest(d) -> str | None:
    d = str(d or "").lower()
    if not d:
        return None
    return d if d.startswith("sha256:") else "sha256:" + d


def annotate_home(m: dict, hosts: list, hm=None, catalogue=None, synced=None, latest=None) -> dict:
    """Add machine grouping, policy, sync and version state to the home columns of a build_matrix result (in place).
    hm = host_models.HostModels; catalogue = fleet/models.txt refs; synced = machines fleet-sync converges;
    latest = {model: {"digest", "checked_at", "error"}} from the last registry check."""
    hm = hm or hmod._default
    catalogue = read_catalogue() if catalogue is None else [norm(x) for x in catalogue]
    synced = synced_machines() if synced is None else {x.lower() for x in synced}
    latest = latest or {}
    cols = m.get("_cols") or m["columns"]
    home = [c for c in cols if c.get("kind") in HOME_KINDS]
    digests = {}
    for h in hosts or []:
        d = {}
        for x in h.get("models") or []:
            if isinstance(x, dict) and isinstance(x.get("name"), str) and x.get("digest"):
                d[norm(x["name"])] = full_digest(x["digest"])
        digests[h.get("name")] = d
    groups = {}
    for c in home:
        c["machine"] = hm.machine_of(c["id"])
        groups.setdefault(c["machine"], []).append(c["id"])
    for c in home:
        peers = [x for x in groups[c["machine"]] if x != c["id"]]
        c["shared_with"] = peers
        c["synced"] = c["machine"] in synced
        if peers:
            c["note"] = ((c.get("note") or "") + ("; " if c.get("note") else "") +
                         f"one model store with {', '.join(peers)} (machine {c['machine']}): install / remove / update act once on the machine")
    rows = {r["model"]: r for r in m["rows"]}
    for name in catalogue:
        if name not in rows and not is_cloud(name):
            r = rows[name] = {"model": name, "size": None, "size_gb": None, "quant": quant_label(name), "unsloth": is_unsloth(name),
                              "in_main_store": False, "cells": {}}
            for c in cols:
                r["cells"][c["id"]] = {"installed": False, "fits": None, "fit_reason": "size unknown"}
                if c.get("kind") == "cafe_pc":
                    r["cells"][c["id"]]["live"] = False
            m["rows"].append(r)
    cat = set(catalogue)
    for r in rows.values():
        r["in_catalogue"] = r["model"] in cat
        lt = latest.get(r["model"]) or {}
        r["latest"] = {"digest": short_digest(lt.get("digest")), "checked_at": lt.get("checked_at"), "error": lt.get("error")} if lt else None
        for mach, ids in groups.items():
            inst = any((r["cells"].get(i) or {}).get("installed") for i in ids)
            dg = next((digests.get(i, {}).get(r["model"]) for i in ids if digests.get(i, {}).get(r["model"])), None)
            try:
                pol = hm.policy(mach, r["model"])
            except Exception:  # noqa: BLE001
                pol = {"enabled": True, "state": "unknown", "rule": None, "pin": None}
            for i in ids:
                cell = r["cells"].setdefault(i, {"installed": False, "fits": None, "fit_reason": "size unknown"})
                col = next(c for c in home if c["id"] == i)
                cell["installed"] = inst
                cell["policy"] = pol["state"]
                cell["enabled"] = bool(pol["enabled"])
                cell["policy_rule"] = pol.get("rule")
                cell["pin"] = short_digest(pol.get("pin"))
                cell["digest"] = short_digest(dg)
                cell["routing_blocked"] = bool(inst and not pol["enabled"])
                cell["sync_pull"] = bool(not inst and pol["enabled"] and r["in_catalogue"] and col["synced"]
                                         and cell.get("fits") is not False and not pol.get("pin"))
                ld = full_digest(lt.get("digest"))
                cell["update_available"] = bool(inst and dg and ld and dg != ld)
                cell["pinned_behind"] = bool(cell["update_available"] and pol.get("pin"))
    m["rows"] = sorted(rows.values(), key=lambda r: r["model"].lower())
    m["catalogue_count"] = len(catalogue)
    return m


async def registry_digest(client, model: str) -> tuple[str | None, str | None]:
    """(digest, error) of the tag's manifest on its registry: Ollama's digest is the sha256 of the manifest bytes."""
    try:
        base, repo = fm.registry_base(model)
        tag = fm.parse_ref(model)[3]
        r = await client.get(f"{base}/v2/{repo}/manifests/{tag}",
                             headers={"Accept": "application/vnd.docker.distribution.manifest.v2+json"})
    except Exception as e:  # noqa: BLE001
        return None, f"{type(e).__name__}: {e}"[:200]
    if r.status_code != 200:
        return None, f"HTTP {r.status_code}"
    import hashlib
    return "sha256:" + hashlib.sha256(r.content).hexdigest(), None


def latest_file() -> str:
    return os.environ.get("FLEET_MODEL_LATEST_FILE") or os.path.expanduser("~/.cache/openjev/model-latest.json")


def load_latest() -> dict:
    try:
        d = json.load(open(latest_file(), encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def save_latest(d: dict) -> None:
    p = latest_file()
    try:
        os.makedirs(os.path.dirname(p), exist_ok=True)
        hmod.atomic_write_text(p, json.dumps(d, indent=1, sort_keys=True))
    except OSError:
        pass


# ---------------------------------------------------------------- jobs
class Jobs:
    def __init__(self):
        self.d: dict = {}

    def new(self, **kw) -> dict:
        jid = secrets.token_hex(8)
        j = {"id": jid, "state": "running", "started": time.time(), "finished": None, "status": "starting",
             "completed": None, "total": None, "error": None, **kw}
        self.d[jid] = j
        for k in sorted(self.d, key=lambda x: self.d[x]["started"])[:-JOBS_KEEP]:
            del self.d[k]
        return j

    def finish(self, j: dict, ok: bool, status: str = "", error: str | None = None, **kw) -> None:
        j.update(state="done" if ok else "failed", finished=time.time(), status=status or j.get("status"), error=error, **kw)


async def ollama_pull(client, j: dict, base: str, model: str, hop: bool) -> None:
    hdr = {"x-fleet-hop": "1"} if hop else {}
    try:
        async with client.stream("POST", f"{base}/api/pull", json={"model": model, "stream": True}, headers=hdr) as r:
            if r.status_code != 200:
                body = (await r.aread()).decode("utf-8", "replace")[:300]
                return j.update(state="failed", finished=time.time(), error=f"HTTP {r.status_code}: {body}")
            async for line in r.aiter_lines():
                if not line.strip():
                    continue
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if ev.get("error"):
                    return j.update(state="failed", finished=time.time(), error=str(ev["error"])[:300])
                j["status"] = str(ev.get("status") or j["status"])[:120]
                if ev.get("total"):
                    j["total"], j["completed"] = ev.get("total"), ev.get("completed") or 0
        if j["status"] == "success":
            j.update(state="done", finished=time.time())
        else:
            j.update(state="failed", finished=time.time(), error=f"pull ended without success (last status: {j['status']})")
    except Exception as e:  # noqa: BLE001
        j.update(state="failed", finished=time.time(), error=f"{type(e).__name__}: {e}"[:300])


async def ollama_delete(client, base: str, model: str, hop: bool) -> tuple[bool, str]:
    hdr = {"x-fleet-hop": "1"} if hop else {}
    try:
        r = await client.request("DELETE", f"{base}/api/delete", json={"model": model}, headers=hdr)
    except Exception as e:  # noqa: BLE001
        return False, f"{type(e).__name__}: {e}"[:300]
    if r.status_code == 200:
        return True, "deleted"
    return False, f"HTTP {r.status_code}: {r.text[:300]}"


# ---------------------------------------------------------------- routes
def register(app, state: dict, upstream: str, events=None, client_factory=None, fleet_state_fn=None):
    """Mount the routes. state = the front's state dict (state["gpu"] = GpuMonitor). fleet_state_fn() -> FleetState
    (default: app.state.fleet, mounted by fleet_node when this front is the hub). client_factory() -> httpx.AsyncClient."""
    import httpx
    from fastapi import Request
    from fastapi.responses import JSONResponse

    jobs = Jobs()
    app.state.model_jobs = jobs
    latest = load_latest()
    cache = {"ts": 0.0, "m": None}
    last_list = {"ts": 0.0}
    tasks: set = set()

    def mk_client():
        if client_factory:
            return client_factory()
        return httpx.AsyncClient(timeout=httpx.Timeout(30.0, read=900.0))

    def fst():
        if fleet_state_fn:
            return fleet_state_fn()
        return getattr(app.state, "fleet", None)

    def site_cmds():
        f = fst()
        if f is None:
            return None
        try:
            return f.commands(node=site_node(), n=200)
        except Exception:  # noqa: BLE001
            return None

    def log(**kw):
        if events is not None:
            try:
                events.log("models", **kw)
            except Exception:  # noqa: BLE001
                pass

    def who(req) -> str:
        ip = req.client.host if req.client else "?"
        ua = str(req.headers.get("user-agent") or "")[:60]
        return f"{ip}" + (f" ({ua})" if ua else "")

    def audit(req, action: str, host: str, machine: str, model: str, detail) -> None:
        """One line per policy change: events.db (kind policy) + the hub's audit.log."""
        txt = f"{action} {model} on machine {machine} (via {host}): {detail}"
        if events is not None:
            try:
                events.log("policy", path=str(req.url.path), model=model, client=who(req), why=txt[:500])
            except Exception:  # noqa: BLE001
                pass
        f = fst()
        if f is not None and hasattr(f, "audit"):
            try:
                f.audit("model_policy", action=action, model=model, machine=machine, host=host, by=who(req), detail=str(detail)[:300])
            except Exception:  # noqa: BLE001
                pass

    def policy_write(req, col, model, enabled: bool):
        """-> (changed, detail) or raises hmod.PolicyConflict / ValueError."""
        machine = col.get("machine") or hmod._default.machine_of(col["id"])
        changed, detail = hmod.set_enabled(machine, model, enabled)
        if changed:
            audit(req, "enable" if enabled else "disable", col["id"], machine, model, detail)
        return changed, detail

    def acting(m, col):
        """The column that carries out a home-machine action: the requested one, or an online peer on the same machine."""
        if col.get("online") or not col.get("shared_with"):
            return col
        for c in m["_cols"]:
            if c["id"] in col.get("shared_with") and c.get("online") and c.get("manageable"):
                return c
        return col

    async def local_details():
        out = {}
        try:
            async with mk_client() as c:
                r = await asyncio.wait_for(c.get(f"{upstream}/api/tags"), 4)
                for m in (r.json() or {}).get("models") or []:
                    q = (m.get("details") or {}).get("quantization_level")
                    if m.get("name") and q:
                        out[norm(m["name"])] = q
        except Exception:  # noqa: BLE001
            pass
        return out

    async def matrix(fresh=False):
        if not fresh and cache["m"] is not None and time.time() - cache["ts"] < CACHE_S:
            return cache["m"]
        gpu = state.get("gpu")
        hosts = gpu.snapshot() if gpu else []
        cmds = site_cmds()
        inv = latest_site_inventory(cmds or [])
        m = build_matrix(hosts, (gpu.host_cfg if gpu else (lambda u: {})), (getattr(gpu, "state", None) or {}),
                         upstream, inv, await local_details())
        try:
            annotate_home(m, hosts, latest=latest)
        except Exception as e:  # noqa: BLE001 - the matrix must still render
            m["policy_error"] = f"{type(e).__name__}: {e}"[:200]
        m["columns"] = [{k: v for k, v in c.items() if k not in ("base", "hop")} for c in m["_cols"]]
        m["latest_checked_at"] = latest.get("_checked_at")
        m["site"]["hub"] = cmds is not None
        m["site"]["pending_list"] = pending_site_list(cmds or [])
        cache.update(ts=time.time(), m=m)
        return m

    def maybe_refresh_site(m):
        if not m["site"].get("hub") or m["site"].get("pending_list"):
            return
        at = m["site"].get("inventory_at") or 0
        busy = any(c.get("kind") == "cafe_pc" and (c.get("retiring") or c.get("applies_at_restart")) for c in m.get("_cols") or [])
        age = SITE_LIST_BUSY_S if busy else SITE_LIST_MAX_AGE_S     # a PC moving folders: see the site's deletion sooner
        if time.time() - at > age and time.time() - last_list["ts"] > age:
            try:
                fst().queue_command(site_node(), "profile_model", {"action": "list"}, 300, by="dashboard")
                last_list["ts"] = time.time()
                m["site"]["pending_list"] = True
            except Exception as e:  # noqa: BLE001
                m["site"]["error"] = str(e)[:200]

    def refuse(req):
        ok, why = write_allowed(req.client.host if req.client else "", req.headers)
        return None if ok else JSONResponse({"ok": False, "error": why}, status_code=403)

    def read_refuse(req):
        ok, why = manage_allowed(req.client.host if req.client else "", req.headers)
        return None if ok else JSONResponse({"ok": False, "error": why}, status_code=403)

    def view(j):
        cid = j.get("_site_cmd")
        if cid and j["state"] == "running":
            f = fst()
            rows = f.commands(cid=cid) if f is not None else []
            if rows:
                r = rows[0]
                if r["status"] == "done":
                    res = (r.get("result") or {}).get("result") or {}
                    jobs.finish(j, True, "done", result={k: v for k, v in res.items() if k != "inventory"})
                    cache["ts"] = 0.0
                elif r["status"] in ("failed", "expired"):
                    err = str((r.get("result") or {}).get("error") or r["status"])
                    if j.get("kind") == "cafe_pc" and OLD_SITE_ERROR.search(err):
                        err = TOO_OLD               # the VM rejected the per-PC args: it runs an older release
                    jobs.finish(j, False, r["status"], error=err[:500])
                else:
                    j["status"] = r["status"]      # queued -> delivered (the site is working on it)
        return {k: v for k, v in j.items() if not k.startswith("_")}

    async def target(body):
        """-> (column, matrix, error response)."""
        host, group, pc, model = body.get("host"), body.get("group"), body.get("pc"), str(body.get("model") or "").strip()
        if sum(bool(x) for x in (host, group, pc)) != 1:
            return None, None, JSONResponse({"ok": False, "error": "give exactly one of host, group or pc"}, status_code=400)
        try:
            fm.parse_ref(model)
        except ValueError as e:
            return None, None, JSONResponse({"ok": False, "error": str(e)}, status_code=400)
        if is_cloud(model):
            return None, None, JSONResponse({"ok": False, "error": "cloud models are not managed here"}, status_code=400)
        m = await matrix(fresh=True)
        if pc:
            col, err = pc_col(m, pc)
            if err is not None:
                return None, None, err
            if col.get("retiring"):
                return None, None, JSONResponse({"ok": False, "error": f"{pc} is returning to its group: its own set is not changed any more "
                                                 "(use Own model set to cancel)", "can_own": col.get("can_own")}, status_code=409)
            if not col.get("own"):
                return None, None, JSONResponse({"ok": False, "error": f"{pc} follows its group" + (f" cafe-{col['group']}" if col.get("group") else "")
                                                 + ": make it an own model set first, or change the group", "can_own": col.get("can_own")}, status_code=409)
            return col, m, None
        cid = host or group
        col = next((c for c in m["_cols"] if c["id"] == cid), None)
        if col is None or (group and col["kind"] != "cafe") or (host and col["kind"] in ("cafe", "cafe_pc")):
            return None, None, JSONResponse({"ok": False, "error": f"unknown {'group' if group else 'host'} {cid!r}"}, status_code=404)
        if not col.get("manageable"):
            return None, None, JSONResponse({"ok": False, "error": f"{cid} is read-only: {col.get('note')}"}, status_code=409)
        return col, m, None

    def pc_col(m, pc):
        """-> (column, error response) for a cafe PC named in a request (strict name, must be a column)."""
        pc = str(pc or "")
        if not fsp.PC_NAME_RE.match(pc):
            return None, JSONResponse({"ok": False, "error": "bad PC name"}, status_code=400)
        col = next((c for c in m["_cols"] if c["kind"] == "cafe_pc" and c["pc"] == pc), None)
        if col is None:
            return None, JSONResponse({"ok": False, "error": f"unknown PC {pc!r} (not in the site's PC list)"}, status_code=404)
        if not col.get("site_supports"):
            return None, JSONResponse({"ok": False, "error": TOO_OLD, "site_too_old": True}, status_code=409)
        if col.get("own") is None:
            return None, JSONResponse({"ok": False, "error": "no inventory from the site yet: try again in a minute"}, status_code=409)
        return col, None

    def queue_site(col, args, ttl, **job):
        f = fst()
        if f is None:
            return None, JSONResponse({"ok": False, "error": "this front is not the fleet hub: cafe PCs and groups cannot be changed here"}, status_code=503)
        try:
            q = f.queue_command(col["node"], "profile_model", args, ttl, by="dashboard")
        except Exception as e:  # noqa: BLE001
            return None, JSONResponse({"ok": False, "error": str(e)[:300]}, status_code=getattr(e, "code", 400) or 400)
        return jobs.new(target=col["id"], kind=col["kind"], status="queued", _site_cmd=q["id"], site_cmd=q["id"], **job), None

    @app.get("/gpu/models/matrix")
    async def models_matrix(request: Request):
        m = dict(await matrix())
        ok, why = manage_allowed(request.client.host if request.client else "", request.headers)
        if ok:
            maybe_refresh_site(m)
        m.pop("_cols", None)
        m["can_manage"], m["manage_note"] = ok, why
        m["jobs"] = [view(j) for j in sorted(jobs.d.values(), key=lambda j: j["started"])[-20:]]
        m["generated_at"] = time.time()
        return m

    @app.get("/gpu/models/jobs")
    async def models_jobs():
        return {"jobs": [view(j) for j in sorted(jobs.d.values(), key=lambda j: j["started"])[-50:]]}

    @app.get("/gpu/models/jobs/{jid}")
    async def models_job(jid: str):
        j = jobs.d.get(jid)
        if not j:
            return JSONResponse({"ok": False, "error": "unknown job"}, status_code=404)
        return view(j)

    @app.post("/gpu/models/install")
    async def models_install(request: Request):
        bad = refuse(request)
        if bad is not None:
            return bad
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            body = None
        if not isinstance(body, dict):
            return JSONResponse({"ok": False, "error": "JSON body required"}, status_code=400)
        col, m, err = await target(body)
        if err is not None:
            return err
        model = norm(str(body["model"]).strip())
        force = bool(body.get("force"))
        r = next((x for x in m["rows"] if x["model"] == model), None)
        cell = (r or {}).get("cells", {}).get(col["id"]) or {}
        if cell.get("installed"):
            return JSONResponse({"ok": True, "already": True, "note": f"{model} is already on {col['id']}"}, status_code=200)
        if cell.get("fits") is False and not force:
            return JSONResponse({"ok": False, "error": f"{model} does not fit {col['id']}: {cell.get('fit_reason')}", "can_force": True}, status_code=409)
        policy = None
        if col["kind"] not in ("cafe", "cafe_pc"):
            try:
                changed, detail = policy_write(request, col, model, True)
                policy = {"changed": changed, **detail}
            except hmod.PolicyConflict as e:
                return JSONResponse({"ok": False, "error": str(e), "policy_conflict": True, "rule": e.rule}, status_code=409)
            except (OSError, ValueError) as e:
                return JSONResponse({"ok": False, "error": f"host-models.json not updated: {e}"[:300]}, status_code=500)
        if col["kind"] in ("cafe", "cafe_pc"):
            j, err = queue_site(col, {"action": "add", "profile": col["profile"], "model": model, "force": force}, 3600,
                                action="install", model=model)
            if err is not None:
                return err
        else:
            act = acting(m, col)
            j = jobs.new(action="install", target=col.get("machine") or col["id"], model=model, kind="ollama", status="pulling")

            async def run(j=j, base=act["base"], hop=act["hop"]):
                async with mk_client() as c:
                    await ollama_pull(c, j, base, model, hop)
                cache["ts"] = 0.0
                log(path="/gpu/models/install", model=model, why=f"pull on {j['target']}: {j['state']} {j.get('error') or ''}".strip())
            t = asyncio.create_task(run())
            tasks.add(t)
            t.add_done_callback(tasks.discard)
        log(path="/gpu/models/install", model=model, why=f"install queued on {col['id']}" + (" (forced)" if force else ""))
        return JSONResponse({"ok": True, "job": j["id"], "job_view": view(j), "policy": policy}, status_code=202)

    @app.post("/gpu/models/remove")
    async def models_remove(request: Request):
        bad = refuse(request)
        if bad is not None:
            return bad
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            body = None
        if not isinstance(body, dict):
            return JSONResponse({"ok": False, "error": "JSON body required"}, status_code=400)
        if body.get("confirm") is not True:
            return JSONResponse({"ok": False, "error": "removal needs confirm: true (it cannot be undone)"}, status_code=400)
        col, m, err = await target(body)
        if err is not None:
            return err
        model = norm(str(body["model"]).strip())
        refs = hermes_refs(model)
        if refs and not body.get("override"):
            r = next((x for x in m["rows"] if x["model"] == model), None)
            same = {col["id"], *(col.get("shared_with") or [])}
            elsewhere = [cid for cid, c in ((r or {}).get("cells") or {}).items() if c.get("installed") and cid not in same]
            return JSONResponse({"ok": False, "error": f"{model} is referenced by Hermes configs", "hermes_refs": refs[:20], "hermes_ref_count": len(refs),
                                 "still_installed_on": elsewhere, "can_override": True}, status_code=409)
        if col["kind"] in ("cafe", "cafe_pc"):
            j, err = queue_site(col, {"action": "remove", "profile": col["profile"], "model": model}, 900, action="remove", model=model)
            if err is not None:
                return err
        policy = None
        if col["kind"] not in ("cafe", "cafe_pc"):
            act = acting(m, col)
            j = jobs.new(action="remove", target=col.get("machine") or col["id"], model=model, kind="ollama", status="deleting")
            async with mk_client() as c:
                ok, msg = await ollama_delete(c, act["base"], model, act["hop"])
            absent = (not ok) and msg.startswith("HTTP 404")
            if absent:
                ok, msg = True, "was not installed"
            jobs.finish(j, ok, msg if ok else "failed", None if ok else msg)
            cache["ts"] = 0.0
            if ok:                       # deleted or absent: keep it off this machine (sync would pull it back otherwise)
                try:
                    changed, detail = policy_write(request, col, model, False)
                    policy = {"changed": changed, **detail}
                except (OSError, ValueError) as e:
                    policy = {"error": f"deleted, but host-models.json not updated: {e}"[:300]}
        log(path="/gpu/models/remove", model=model, why=f"remove on {col['id']}" + (" (Hermes refs overridden)" if refs else ""))
        return JSONResponse({"ok": True, "job": j["id"], "job_view": view(j), "policy": policy}, status_code=202)

    async def body_of(request):
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            body = None
        return body if isinstance(body, dict) else None

    async def home_target(body, need_manage=False):
        """-> (column, row, matrix, error) for {"host", "model"} on a home machine."""
        host, model = body.get("host"), str(body.get("model") or "").strip()
        try:
            fm.parse_ref(model)
        except ValueError as e:
            return None, None, None, JSONResponse({"ok": False, "error": str(e)}, status_code=400)
        m = await matrix(fresh=True)
        col = next((c for c in m["_cols"] if c["id"] == host and c.get("kind") in HOME_KINDS), None)
        if col is None:
            return None, None, None, JSONResponse({"ok": False, "error": f"unknown home host {host!r} (cafe groups and PCs have their own sets)"}, status_code=404)
        if need_manage and not col.get("manageable"):
            return None, None, None, JSONResponse({"ok": False, "error": f"{host} is read-only: {col.get('note')}"}, status_code=409)
        model = norm(model)
        r = next((x for x in m["rows"] if x["model"] == model), None)
        return col, r, m, None

    @app.post("/gpu/models/policy")
    async def models_policy(request: Request):
        """Enable / disable a model on a home machine: host-models.json only (no download, no delete)."""
        bad = refuse(request)
        if bad is not None:
            return bad
        body = await body_of(request)
        if body is None or not isinstance(body.get("enabled"), bool):
            return JSONResponse({"ok": False, "error": "JSON body with host, model and enabled (true/false) required"}, status_code=400)
        if body["enabled"] is False and body.get("confirm") is not True:
            return JSONResponse({"ok": False, "error": "disabling stops routing and syncing of this model on the machine: it needs confirm: true"}, status_code=400)
        col, r, m, err = await home_target(body)
        if err is not None:
            return err
        model = norm(str(body["model"]).strip())
        try:
            changed, detail = policy_write(request, col, model, body["enabled"])
        except hmod.PolicyConflict as e:
            return JSONResponse({"ok": False, "error": str(e), "policy_conflict": True, "rule": e.rule}, status_code=409)
        except (OSError, ValueError) as e:
            return JSONResponse({"ok": False, "error": f"host-models.json not updated: {e}"[:300]}, status_code=400)
        cache["ts"] = 0.0
        inst = bool(((r or {}).get("cells") or {}).get(col["id"], {}).get("installed"))
        note = ("enabled: routing may use it" + ("" if inst else "; fleet-sync pulls it if it is in models.txt")) if body["enabled"] \
            else ("disabled: routing stops using it here" + ("; it stays on disk (Remove deletes it)" if inst else ""))
        return {"ok": True, "changed": changed, "machine": col.get("machine"), "detail": detail, "note": note}

    @app.post("/gpu/models/pin")
    async def models_pin(request: Request):
        bad = refuse(request)
        if bad is not None:
            return bad
        body = await body_of(request)
        if body is None or not isinstance(body.get("pin"), bool):
            return JSONResponse({"ok": False, "error": "JSON body with host, model and pin (true/false) required"}, status_code=400)
        col, r, m, err = await home_target(body)
        if err is not None:
            return err
        model = norm(str(body["model"]).strip())
        machine = col.get("machine") or col["id"]
        digest = None
        if body["pin"]:
            ids = [col["id"], *(col.get("shared_with") or [])]
            gpu = state.get("gpu")
            for h in (gpu.snapshot() if gpu else []):
                if h.get("name") in ids:
                    for x in h.get("models") or []:
                        if isinstance(x, dict) and isinstance(x.get("name"), str) and norm(x["name"]) == model and x.get("digest"):
                            digest = full_digest(x["digest"])
            if not digest:
                return JSONResponse({"ok": False, "error": f"{model} is not installed on {machine}, or its digest is not reported: nothing to pin"}, status_code=409)
        try:
            changed, detail = hmod.set_pin(machine, model, digest)
        except (OSError, ValueError) as e:
            return JSONResponse({"ok": False, "error": f"host-models.json not updated: {e}"[:300]}, status_code=400)
        if changed:
            audit(request, "pin" if digest else "unpin", col["id"], machine, model, detail)
        cache["ts"] = 0.0
        return {"ok": True, "changed": changed, "machine": machine, "pin": short_digest(digest)}

    @app.post("/gpu/models/update")
    async def models_update(request: Request):
        """Re-pull the same tag: on one home machine, or (all: true) on every home machine that has it. Pinned machines are skipped."""
        bad = refuse(request)
        if bad is not None:
            return bad
        body = await body_of(request)
        if body is None:
            return JSONResponse({"ok": False, "error": "JSON body required"}, status_code=400)
        if bool(body.get("host")) == bool(body.get("all")):
            return JSONResponse({"ok": False, "error": "give host, or all: true"}, status_code=400)
        model = str(body.get("model") or "").strip()
        try:
            fm.parse_ref(model)
        except ValueError as e:
            return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
        model = norm(model)
        m = await matrix(fresh=True)
        r = next((x for x in m["rows"] if x["model"] == model), None)
        if r is None:
            return JSONResponse({"ok": False, "error": f"{model} is not on any machine"}, status_code=404)
        home = [c for c in m["_cols"] if c.get("kind") in HOME_KINDS]
        if body.get("host"):
            cand = [c for c in home if c["id"] == body["host"]]
            if not cand:
                return JSONResponse({"ok": False, "error": f"unknown home host {body['host']!r}"}, status_code=404)
        else:
            cand = home
        started, skipped, seen = [], [], set()
        for col in cand:
            mach = col.get("machine") or col["id"]
            if mach in seen:
                continue
            cell = r["cells"].get(col["id"]) or {}
            if not cell.get("installed"):
                if body.get("host"):
                    return JSONResponse({"ok": False, "error": f"{model} is not installed on {mach}: use Install"}, status_code=409)
                continue
            seen.add(mach)
            if cell.get("pin"):
                skipped.append({"machine": mach, "why": f"pinned at {cell['pin']}"})
                continue
            if not col.get("manageable"):
                skipped.append({"machine": mach, "why": f"read-only: {col.get('note')}"})
                continue
            if not cell.get("enabled", True):
                skipped.append({"machine": mach, "why": "disabled on this machine"})
                continue
            act = acting(m, col)
            j = jobs.new(action="update", target=mach, model=model, kind="ollama", status="pulling")

            async def run(j=j, base=act["base"], hop=act["hop"]):
                async with mk_client() as c:
                    await ollama_pull(c, j, base, model, hop)
                cache["ts"] = 0.0
                log(path="/gpu/models/update", model=model, why=f"update on {j['target']}: {j['state']} {j.get('error') or ''}".strip())
            t = asyncio.create_task(run())
            tasks.add(t)
            t.add_done_callback(tasks.discard)
            started.append(j["id"])
        if body.get("host") and not started:
            return JSONResponse({"ok": False, "error": "not updated: " + "; ".join(f"{x['machine']}: {x['why']}" for x in skipped)}, status_code=409)
        log(path="/gpu/models/update", model=model, why=f"update queued on {len(started)} machine(s), skipped {len(skipped)}")
        return JSONResponse({"ok": True, "jobs": started, "skipped": skipped}, status_code=202)

    @app.post("/gpu/models/check-updates")
    async def models_check_updates(request: Request):
        """On demand: the registry digest of every model installed on a home machine (never on a timer)."""
        bad = refuse(request)
        if bad is not None:
            return bad
        m = await matrix(fresh=True)
        home = {c["id"] for c in m["_cols"] if c.get("kind") in ("ollama", "push")}
        names = [r["model"] for r in m["rows"] if any((r["cells"].get(i) or {}).get("installed") for i in home)]
        names = [n for n in names if not is_cloud(n)]
        j = jobs.new(action="check-updates", target="home machines", model=f"{len(names)} model(s)", kind="registry", status="checking",
                     total=len(names), completed=0)

        async def run(j=j):
            sem = asyncio.Semaphore(4)
            async with mk_client() as c:
                async def one(n):
                    async with sem:
                        d, e = await registry_digest(c, n)
                    latest[n] = {"digest": d, "error": e, "checked_at": time.time()}
                    j["completed"] = (j.get("completed") or 0) + 1
                await asyncio.gather(*(one(n) for n in names))
            latest["_checked_at"] = time.time()
            save_latest(latest)
            cache["ts"] = 0.0
            errs = sum(1 for n in names if (latest.get(n) or {}).get("error"))
            jobs.finish(j, True, f"checked {len(names)}, {errs} without an answer")
        t = asyncio.create_task(run())
        tasks.add(t)
        t.add_done_callback(tasks.discard)
        return JSONResponse({"ok": True, "job": j["id"]}, status_code=202)

    @app.post("/gpu/models/pc-profile")
    async def models_pc_profile(request: Request):
        """A cafe PC gets its own model set (seeded from its group) or goes back to its group."""
        bad = refuse(request)
        if bad is not None:
            return bad
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            body = None
        if not isinstance(body, dict):
            return JSONResponse({"ok": False, "error": "JSON body required"}, status_code=400)
        mode = body.get("mode")
        if mode not in ("own", "group"):
            return JSONResponse({"ok": False, "error": "mode must be own or group"}, status_code=400)
        if mode == "group" and body.get("confirm") is not True:
            return JSONResponse({"ok": False, "error": "back to group deletes this PC's own folder: it needs confirm: true"}, status_code=400)
        m = await matrix(fresh=True)
        col, err = pc_col(m, body.get("pc"))
        if err is not None:
            return err
        pc = col["pc"]
        if mode == "own" and col.get("retiring"):
            j, err = queue_site(col, {"action": "pc_own", "pc": pc, "seed": col["group"] or "3070"}, 1800, action="own_set",   # seed unused: only removes .retire
                                model="cancel return to group")
        elif mode == "own":
            if col["own"]:
                return JSONResponse({"ok": True, "already": True, "note": f"{pc} already has its own model set"}, status_code=200)
            if not col.get("can_own"):
                return JSONResponse({"ok": False, "error": f"{pc}: its group profile is not known on the site ({col.get('note') or 'no VRAM'})"}, status_code=409)
            args = {"action": "pc_own", "pc": pc, "seed": col["group"]}
            if col.get("vram_mb"):
                args["vram_mb"] = int(col["vram_mb"])
            j, err = queue_site(col, args, 1800, action="own_set", model=f"seeded from cafe-{col['group']}")
        else:
            if col.get("retiring"):
                return JSONResponse({"ok": True, "already": True, "note": f"{pc} is already returning to its group"}, status_code=200)
            if not col["own"]:
                return JSONResponse({"ok": True, "already": True, "note": f"{pc} already follows its group"}, status_code=200)
            j, err = queue_site(col, {"action": "pc_group", "pc": pc}, 900, action="back_to_group", model=f"profiles/pc-{pc}")
        if err is not None:
            return err
        log(path="/gpu/models/pc-profile", model=None, why=f"{pc}: {'own model set' if mode == 'own' else 'back to group'} queued; "
                                                              "node re-run when idle")
        return JSONResponse({"ok": True, "job": j["id"], "job_view": view(j),
                             "note": "applies at the PC's next restart; the site re-runs it when it is idle"}, status_code=202)

    try:  # Settings tab: GET /gpu/settings, POST /gpu/settings/{id} (same LAN guard, matrix and client)
        import fleet_settings
        fleet_settings.register(app, state, events, fleet_state_fn=fst, matrix_fn=matrix, refuse=refuse, who=who,
                                mk_client=mk_client, site_node_fn=site_node, read_refuse=read_refuse)
    except Exception as e:  # noqa: BLE001
        print(f"fleet_settings: NOT mounted: {e}", flush=True)
    return jobs
