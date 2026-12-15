"""Site service (runs on the always-on site VM): PC registry + LAN server (:8097) for the Windows nodes,
inference router across the PCs, outbound tunnel to the hub, model/asset cache.

PC-facing endpoints (LAN only):  GET /pc/enroll.ps1 /pc/node.zip /pc/assets/<f>
  POST /site/enroll (no auth, creates a PENDING record)  POST /site/sync, /site/job_result (node token)
  GET  /site/models/manifest?name=  /site/models/blob/<sha256-..>  (node token)
"""
from __future__ import annotations

import base64
import http.client
import json
import logging
import math
import os
import re
import socket
import threading
import time
import urllib.parse
import zipfile
import io
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import fleet_client as fc
import fleet_models as fm
import fleet_node as fn
import fleet_platform as fp
import fleet_site_pcmodels

log = logging.getLogger("fleet_site")
def _request_max_s() -> float:
    """Socket timeout for one relayed inference request (FLEET_REQUEST_MAX_S, default 1 h, as on the hub)."""
    try:
        return max(1.0, float(os.environ.get("FLEET_REQUEST_MAX_S", "3600")))
    except ValueError:
        return 3600.0


def _is_embedding(model) -> bool:
    m = str(model or "").lower()
    return any(k in m for k in ("embed", "bge-", "bge:", "minilm", "e5-"))


def _resident(p: dict, model) -> bool:
    if not model:
        return False
    names = {(x.get("name") if isinstance(x, dict) else str(x)) for x in (p.get("loaded") or [])}
    return model in names or f"{model}:latest" in names


DEFAULT_PROFILES = [{"min_vram_gb": 7, "models": ["qwen2.5:7b", "qwen2.5:3b"], "ctx": 8192},
                    {"min_vram_gb": 0, "models": ["qwen2.5:3b", "llama3.2:3b"], "ctx": 8192}]
FORBIDDEN = re.compile(r"^(glm|clef)", re.I)   # never on these 6-8 GB cards
NODE_FILES = ["fleet_idle.py", "fleet_nodeagent.py", "fleet_diagnostic.py", "fleet_models.py", "fleet_platform.py", "user_gpu.py", "fleet_client.py", "fleet_sign.py", "VERSION"]
ONLINE_S = 40.0
# Routing policy for model inventory (what Hermes/Open WebUI traffic may rely on):
#   verified    own-Ollama list received within ONLINE_S            -> routable, listed
#   stale_grace last verified own-Ollama list, heartbeat still online,
#               older than ONLINE_S but under ROUTE_STALE_MAX_S      -> routable, listed, status "stale"
#   blocked     unverified / unavailable / offline / older than the grace window -> never routed, never listed
# The grace window keeps Hermes' Medianet capacity through a short controller or
# agent hiccup. The list is never copied between PCs and never relabelled verified.
ROUTE_STALE_MAX_S = float(os.environ.get("FLEET_INVENTORY_ROUTE_MAX_AGE_S", "600"))
SLUG = re.compile(r"[^a-z0-9_-]+")


def pc_key(name) -> str:
    """'MEDIANET 6', 'medianet-6', 'medianet6' -> 'medianet6' (group lists are matched on this)."""
    return re.sub(r"[^a-z0-9]", "", str(name or "").lower())


def parse_warm_groups(groups) -> dict:
    """[{"pcs": [...], "models": [...]}, ...] (or {"pc": [models]}) -> {pc_key: [models]}. Bad entries are ignored;
    glm/clef never land on a PC; the first group naming a PC wins."""
    out: dict = {}
    if isinstance(groups, dict):
        groups = [{"pcs": [k], "models": v} for k, v in groups.items()]
    for g in groups if isinstance(groups, list) else []:
        if not isinstance(g, dict):
            continue
        models = g.get("models") if isinstance(g.get("models"), list) else ([g["model"]] if isinstance(g.get("model"), str) else [])
        models = [m for m in models if isinstance(m, str) and m and not FORBIDDEN.match(m)]
        for pc in g.get("pcs") or []:
            k = pc_key(pc)
            if k and models and k not in out:
                out[k] = models
    return out


def node_files_hash(base: str, files) -> tuple[str, list]:
    """Content hash of the node bundle files (same function on the PC agent): sha256 over name + sha256(bytes)."""
    import hashlib
    h, present = hashlib.sha256(), []
    for f in files:
        try:
            with open(os.path.join(base, f), "rb") as fh:
                data = fh.read()
        except OSError:
            continue
        present.append(f)
        h.update(f.encode() + b"\0" + hashlib.sha256(data).hexdigest().encode() + b"\n")
    return h.hexdigest(), present


def gz_key(name: str) -> str:
    """Gizmo names come as "MEDIANET 1" and "MEDIANET10": drop whitespace before slugging."""
    return slug(re.sub(r"\s+", "", name or ""))


def slug(s: str) -> str:
    return SLUG.sub("-", (s or "").lower()).strip("-")[:40] or "pc"


class _SiteResponse:
    """Own one reserved worker and its connection, even before iteration."""

    def __init__(self, site, name, worker):
        self.site, self.name, self.worker = site, name, worker
        self.conn = None
        self.response = None
        self.closed = False

    def __iter__(self):
        return self

    def __next__(self):
        if self.closed:
            raise StopIteration
        try:
            chunk = self.response.read(4096)
        except BaseException:
            self.close()
            raise
        if chunk:
            return chunk
        with self.site.lock:
            self.worker["fails"] = 0
        self.close()
        raise StopIteration

    def close(self):
        with self.site.lock:
            if self.closed:
                return
            self.closed = True
            self.worker["inflight"] -= 1
            self.site.conns.get(self.name, set()).discard(self.conn)
        for resource in (self.response, self.conn):
            if resource is not None:
                try:
                    resource.close()
                except Exception:
                    log.warning("worker response cleanup failed")


_PC_SAFE = re.compile(r"[^A-Za-z0-9._-]")


def _safe_pc(name) -> str:
    """A PC name that is safe to put in a response header."""
    return _PC_SAFE.sub("", str(name or ""))[:64]


def _loaded_view(loaded) -> list:
    """Sanitized Ollama /api/ps rows for the hub: name, VRAM bytes and expiry only (max 20 rows)."""
    out = []
    for m in loaded if isinstance(loaded, list) else []:
        if not isinstance(m, dict) or not isinstance(m.get("name"), str) or not m["name"]:
            continue
        sv = m.get("size_vram")
        exp = m.get("expires_at")
        out.append({"name": m["name"][:60],
                    "size_vram": sv if isinstance(sv, (int, float)) and not isinstance(sv, bool) and sv >= 0 else None,
                    "expires_at": exp[:40] if isinstance(exp, str) else None})
        if len(out) >= 20:
            break
    return out


class Site:
    def __init__(self, data_dir: str | None = None, cache_dir: str | None = None):
        self.dir = data_dir or os.path.join(fp.DATA_DIR, "site")
        os.makedirs(self.dir, exist_ok=True)
        self.fst = fn.FleetState(os.path.join(self.dir, "state"))
        # Downloaded assets/models may live on a share (FLEET_CACHE_DIR, e.g. an NFS mount); registry, creds and state stay in self.dir.
        self.cache_dir = (cache_dir if cache_dir is not None else fp.load_conf().get("FLEET_CACHE_DIR", "")).rstrip("/") or None
        if self.cache_dir:
            self.store, self.assets = os.path.join(self.cache_dir, "ollama"), os.path.join(self.cache_dir, "assets")
        else:
            self.store = os.environ.get("FLEET_SITE_MODELS") or os.path.join(self.dir, "models")
            self.assets = os.path.join(self.dir, "assets")
            os.makedirs(self.assets, exist_ok=True)
        self.controller_id = fp.load_conf().get("FLEET_NODE_NAME") or socket.gethostname().lower()
        self.lock = threading.RLock()
        self.pcs: dict[str, dict] = {}       # name -> live info (ip, last sync, models, gpus, yielded, inflight, fails)
        self.meta_path = os.path.join(self.dir, "site.json")
        self.meta = self._load_meta()
        # Gizmo is THE activity signal for the cafe PCs: eligible only when Gizmo says locked AND no session (fail closed)
        self.gizmo: dict[str, dict] = {}         # slug(host name) -> parsed status (fleet_gizmo.parse_status)
        self.gizmo_by_ip: dict[str, dict] = {}
        self.gizmo_configured = False
        self.gizmo_ok_ts = 0.0
        self.gizmo_err = "no status received yet"
        self.elig_since: dict[str, float] = {}
        self.row_extra: dict[str, dict] = {}     # name -> {power, needs_rerun} from the panel's reachability probe
        self.conns: dict[str, set] = {}          # in-flight upstream connections per PC (cut when the PC stops being eligible)
        self.prov_status: dict = {}
        self.jobs: dict[str, dict] = {}

    # ---- persistent meta: install flags, settings ----
    def _load_meta(self):
        try:
            return json.load(open(self.meta_path))
        except (OSError, ValueError):
            return {"install": {}, "install_all": False, "settings": {}}

    def save_meta(self):
        with self.lock:
            fp.write_private(self.meta_path, json.dumps(self.meta, indent=1))

    SETTING_DEFAULTS = {"require_gizmo": True, "settle_s": 60, "gpu_check": False, "require_locked": False, "minutes": 15, "ctx": None, "gizmo_stale_s": 15}

    def setting(self, k, d=None):
        v = self.meta.get("settings", {}).get(k)
        return v if v is not None else self.SETTING_DEFAULTS.get(k, d)

    # ---- Gizmo eligibility: locked + no session, settled; unknown/unreachable = NOT eligible ----
    def update_gizmo(self, hosts: list, configured=True):
        with self.lock:
            first = not self.gizmo
            self.gizmo = {gz_key(h.get("name")): h for h in hosts}
            self.gizmo_by_ip = {h["ip"]: h for h in hosts if h.get("ip")}
            self.gizmo_configured, self.gizmo_ok_ts, self.gizmo_err = configured, time.time(), None
            if first and hosts:
                h = hosts[0]
                log.info("gizmo status fields in use: %s (state=%r, raw keys %s)", h.get("fields"), h.get("state"), sorted((h.get("raw_status") or {}).keys()))
            if any(not h.get("known") for h in hosts):
                log.warning("gizmo status could not be read for: %s", [h.get("name") for h in hosts if not h.get("known")])
        self.reconcile()

    def gizmo_failed(self, err: str, configured=True):
        with self.lock:
            self.gizmo_configured, self.gizmo_err = configured, err
        self.reconcile()

    def _gz(self, name):
        p = self.pcs.get(name) or {}
        return self.gizmo.get(name) or self.gizmo_by_ip.get(p.get("ip"))

    def _raw_eligible(self, name):
        """(ok, reason) before the settle delay."""
        if not self.setting("require_gizmo", True):
            return True, ""
        if not self.gizmo_configured:
            return False, "Gizmo status not read yet (PCs stay off: fail closed)"
        if time.time() - self.gizmo_ok_ts > float(self.setting("gizmo_stale_s", 15)):
            return False, f"Gizmo unreachable ({self.gizmo_err or 'stale'}): fail closed"
        g = self._gz(name)
        if not g:
            return False, "not known to Gizmo"
        if g.get("off"):
            return False, "PC off / not connected to Gizmo"
        if g.get("maintenance"):
            return False, "PC in maintenance in Gizmo"
        if g.get("out_of_order"):
            return False, "PC out of order in Gizmo"
        if not g.get("known"):
            return False, f"Gizmo status unknown (lock/session fields not found: {g.get('fields')})"
        if g.get("session"):
            return False, f"Gizmo session: {g.get('session_user') or 'customer logged in'}"
        if self.setting("require_locked", False) and not g.get("locked"):
            return False, "Gizmo: PC not locked"
        return True, ""

    def eligibility(self, name):
        """-> (eligible, reason, until). Eligible only after the lock state held for settle_s."""
        ok, why = self._raw_eligible(name)
        if not ok:
            return False, why, None
        if not self.setting("require_gizmo", True):
            return True, "", None
        since = self.elig_since.get(name) or time.time()
        left = float(self.setting("settle_s", 60)) - (time.time() - since)
        if left > 0:
            return False, f"Gizmo locked, no session: settling ({left:.0f}s left)", since + float(self.setting("settle_s", 60))
        return True, "", None

    def reconcile(self):
        """Track when each PC became raw-eligible; cut in-flight work the moment one stops being eligible."""
        with self.lock:
            for n in list(self.pcs):
                ok, _ = self._raw_eligible(n)
                if ok and n not in self.elig_since:
                    self.elig_since[n] = time.time()
                elif not ok and n in self.elig_since:
                    del self.elig_since[n]
                    self.abort_inflight(n)
                elif not ok:
                    self.abort_inflight(n)

    def abort_inflight(self, name):
        for c in list(self.conns.get(name, ())):
            c.fleet_cancelled = True
            try:
                if c.sock:
                    c.sock.shutdown(2)
                c.close()
            except OSError:
                pass

    # ---- config for nodes (profiles come from the hub config, editable there) ----
    def profiles(self):
        up = (fc.load_state().get("upstream_config") or {}).get("model_profiles")
        return sorted(up or DEFAULT_PROFILES, key=lambda p: -p["min_vram_gb"])

    def warm_groups(self) -> dict:
        """Default warm model per PC (hub config pc_warm_groups; the built-in default until the hub sends one)."""
        up = fc.load_state().get("upstream_config") or {}
        return parse_warm_groups(up["pc_warm_groups"] if "pc_warm_groups" in up else fn.DEFAULT_CONFIG.get("pc_warm_groups"))

    def warm_for(self, name) -> list:
        return list(self.warm_groups().get(pc_key(name), []))

    def config_for(self, vram_gb: float) -> dict:
        for p in self.profiles():
            if vram_gb >= p["min_vram_gb"]:
                models = [m for m in p["models"] if not FORBIDDEN.match(m)]
                models.sort(key=self._model_size)   # smallest first: the node is useful as early as possible
                return {"models": models, "ctx": int(self.setting("ctx") or p.get("ctx", 8192)), "parallel": 1, "kv": "q8_0"}
        return {"models": [], "ctx": 8192, "parallel": 1, "kv": "q8_0"}

    def node_config(self, vram_gb: float, name: str | None) -> dict:
        """Profile by VRAM; a PC in a warm group also copies its group's models and gets them as `warm` (the default
        model its agent keeps loaded while the PC is free - never a restriction on what else it may serve)."""
        cfg = dict(self.config_for(vram_gb))
        warm = self.warm_for(name) if name else []
        models = list(cfg.get("models") or [])
        if warm:
            models += [m for m in warm if m not in models]
            models.sort(key=self._model_size)
        return {**cfg, "models": models, "warm": warm}

    def _model_size(self, name):
        try:
            m = json.load(open(fm.manifest_path(self.store, name)))
            return sum(l["size"] for l in m.get("layers", []))
        except (OSError, ValueError):
            return 10 ** 18

    def needed_models(self) -> list:
        s = []
        for p in self.profiles():
            for m in p["models"]:
                if not FORBIDDEN.match(m) and m not in s:
                    s.append(m)
        for ms in self.warm_groups().values():
            for m in ms:
                if m not in s:
                    s.append(m)
        return s

    # ---- enrollment / registry ----
    def enroll(self, body: dict, ip: str) -> dict:
        name = slug(body.get("hostname", ""))
        mac = (body.get("mac") or "").lower()
        info = {k: body.get(k) for k in ("hostname", "mac", "user", "os", "edition", "gpus", "persistent", "agent_version", "elevated")}
        vram = max([g.get("memory_total_mb", 0) for g in (body.get("gpus") or [])] + [0]) / 1024.0
        tok = ""
        def f(d):
            nonlocal tok
            n = d["nodes"].get(name)
            if n and n.get("info", {}).get("mac") not in (None, "", mac) and mac:
                raise fn.FleetError("hostname already enrolled from another MAC", 409)
            tok = "fnt-" + fn.secrets.token_urlsafe(24)   # new token every boot (Shadow Defender wipes the old one)
            st = (n or {}).get("status") or ("approved" if self.install_wanted(name, ip) else "pending")
            if st == "pending" and self.install_wanted(name, ip):
                st = "approved"   # flagged in the panel (possibly under its Gizmo name): approve on first contact
            d["nodes"][name] = {**(n or {}), "node_id": mac or name, "token": tok, "status": st, "serve_url": f"http://{ip}:{int(body.get('serve_port') or 11434)}",
                                "role": "pc", "info": info, "joined": (n or {}).get("joined", time.time()), "last_seen": time.time(), "channel": "node"}
        self.fst._mutate(f)
        v = self.fst._read()["nodes"][name]
        with self.lock:
            p = self.pcs.setdefault(name, {})
            p.update(ip=ip, port=int(body.get("serve_port") or 11434), vram_gb=round(vram, 1), enrolled=time.time(), inflight=0, fails=0, open_until=0)
        self.fst.audit("pc_enroll", name=name, ip=ip, status=v["status"], vram_gb=round(vram, 1), persistent=body.get("persistent"))
        install = self.install_wanted(name, ip)
        return {"ok": True, "name": name, "node_id": v["node_id"], "status": v["status"], "token": tok, "install": install, "config": self.node_config(vram, name)}

    def node_auth(self, token: str):
        n, v = self.fst.node_by_token(token)
        return (n, v) if n and v.get("role") == "pc" else (None, None)

    def sync(self, name: str, status: dict) -> dict:
        v = self.fst._read()["nodes"][name]
        with self.lock:
            p = self.pcs.setdefault(name, {"inflight": 0, "fails": 0, "open_until": 0})
            p.update(ts=time.time(), models=status.get("models"), gpus=status.get("gpus") or [], loaded=status.get("loaded") or [],
                     yielded=bool(status.get("yielded")), yield_reason=status.get("yield_reason"), yield_until=status.get("yield_until"), version=status.get("version"),
                     ollama_ok=status.get("ollama_ok") is True, user=status.get("user"), uptime_s=status.get("uptime_s"),
                     warm=status.get("warm") if isinstance(status.get("warm"), dict) else None)
            p.update({key: status.get(key) for key in ("model_inventory_source", "model_inventory_status", "model_inventory_at", "model_inventory_age_s", "model_inventory_error")})
            p["_model_inventory_received_monotonic"] = time.monotonic()
            vram = max([g.get("memory_total_mb", 0) for g in p["gpus"]] + [0]) / 1024.0 or p.get("vram_gb", 0)
            p["vram_gb"] = round(vram, 1)
        fleet_site_pcmodels.note_sync(self, name, status)   # outside the lock: it takes site.lock itself
        jobs = [j for j in self.jobs.values() if j["node"] == name and j["status"] == "queued"]
        for j in jobs:
            j["status"] = "sent"
        return {"ok": True, "approved": v["status"] == "approved", "install": bool(self.meta["install"].get(name) or self.meta.get("install_all")),
                "config": self.node_config(vram, name), "jobs": [{k: j[k] for k in ("id", "type", "args")} for j in jobs],
                "eligible": self.eligibility(name)[0], "customer_active": not self.eligibility(name)[0],
                "settings": {"gpu_check": bool(self.setting("gpu_check", False)),
                             "minutes": float(self.setting("minutes", 15))}}

    def add_job(self, node: str, typ: str, args=None, by="api") -> dict:
        if typ not in ("restart_services", "collect_logs", "diagnostic", "sync_models", "update_agent", "remove"):
            raise fn.FleetError("job type not allowed")
        j = {"id": fn.secrets.token_hex(5), "node": node, "type": typ, "args": args or {}, "status": "queued", "created": time.time(), "result": None, "by": by}
        self.jobs[j["id"]] = j
        self.fst.audit("job_created", id=j["id"], node=node, type=typ, by=by)
        return j

    def job_result(self, name: str, jid: str, result: dict):
        j = self.jobs.get(jid)
        if j and j["node"] == name:
            j["status"], j["result"], j["done"] = ("done" if result.get("ok") else "failed"), result, time.time()
            self.fst.audit("job_result", id=jid, node=name, ok=bool(result.get("ok")))

    # ---- views ----
    def online(self, p):
        return time.time() - p.get("ts", 0) < ONLINE_S

    def inventory_age(self, p):
        age, received = p.get("model_inventory_age_s"), p.get("_model_inventory_received_monotonic")
        now = time.monotonic()
        if any(not isinstance(x, (int, float)) or isinstance(x, bool) for x in (age, received, now)):
            return None
        try:
            age, received, now = float(age), float(received), float(now)
        except (ValueError, OverflowError):
            return None
        if any(not math.isfinite(x) or x < 0 for x in (age, received, now)) or received > now:
            return None
        total = age + (now - received)
        return total if math.isfinite(total) else None

    def inventory_status(self, p):
        if not self.online(p):
            return "offline"
        if p.get("model_inventory_source") != "own_ollama":
            return "unverified"
        if p.get("model_inventory_status") != "verified":
            return p["model_inventory_status"] if p.get("model_inventory_status") in ("unavailable", "stale", "offline") else "unverified"
        age = self.inventory_age(p)
        if age is None:
            return "unverified"
        if age >= ONLINE_S:
            return "stale"
        rows = p.get("models")
        if not isinstance(rows, list) or any(not isinstance(m, dict) or not isinstance(m.get("name"), str) or not m["name"].strip() for m in rows):
            return "unverified"
        return "verified"

    def inventory_routing(self, p) -> str:
        """'verified' | 'stale_grace' | 'blocked' (see ROUTE_STALE_MAX_S)."""
        status = self.inventory_status(p)
        if status == "verified":
            return "verified"
        rows = p.get("models")
        if status == "stale" and p.get("model_inventory_status") == "verified" and isinstance(rows, list) \
                and all(isinstance(m, dict) and isinstance(m.get("name"), str) and m["name"].strip() for m in rows):
            age = self.inventory_age(p)
            if age is not None and age < ROUTE_STALE_MAX_S:
                return "stale_grace"
        return "blocked"

    def effective_yield(self, name, p) -> bool:
        return bool(p.get("yielded")) or not self.eligibility(name)[0]

    def _gizmo_view(self, n):
        g = self._gz(n)
        if not g:
            return None
        return {"locked": g.get("locked"), "session": g.get("session"), "user": g.get("session_user"), "known": g.get("known"), "state": g.get("state"),
                "off": g.get("off"), "connected": g.get("connected"), "maintenance": g.get("maintenance"), "out_of_order": g.get("out_of_order"),
                "sessions": g.get("session_count"), "fields": g.get("fields"), "mapped_ip": g.get("ip"), "ip_source": g.get("ip_source"), "mapping_warning": g.get("mapping_warning")}

    def install_wanted(self, name: str, ip: str = "") -> bool:
        """Install flag for a PC: by its enrolled name, or by IP via the Gizmo name -> IP map (Windows hostname may
        differ from the Gizmo host name the panel shows)."""
        inst = self.meta.get("install") or {}
        if self.meta.get("install_all") or inst.get(name):
            return True
        if ip:
            for gn, g in (self.gizmo or {}).items():
                if inst.get(gn) and (g or {}).get("ip") == ip:
                    return True
        return False

    def pc_list(self) -> list:
        nodes = self.fst._read().get("nodes", {})
        out = []
        for n, v in nodes.items():
            if v.get("role") != "pc":
                continue
            p = self.pcs.get(n, {})
            out.append({"name": n, "node_id": v.get("node_id") or n, "heartbeat_at": p.get("ts"), "inventory_at": p.get("model_inventory_at"),
                        "model_inventory_source": p.get("model_inventory_source"), "model_inventory_status": self.inventory_status(p),
                        "model_inventory_at": p.get("model_inventory_at"), "model_inventory_age_s": self.inventory_age(p), "model_inventory_error": p.get("model_inventory_error"),
                        "model_inventory_routing": self.inventory_routing(p),
                        "routable_models": (p.get("models") or []) if self.inventory_routing(p) != "blocked" else [],
                        "gizmo_at": self.gizmo_ok_ts or None, "gpus": p.get("gpus") or [], "ollama_ok": p.get("ollama_ok") if self.online(p) else None,
                        "model_inventory": (p.get("models") or []) if self.inventory_status(p) == "verified" else [], "ip": p.get("ip") or v.get("serve_url", "").split("//")[-1].split(":")[0], "status": v["status"], "online": self.online(p),
                        "installed": self.install_wanted(n, p.get("ip") or v.get("serve_url", "").split("//")[-1].split(":")[0]), "yielded": self.effective_yield(n, p) if p else None,
                        "yield_reason": self.eligibility(n)[1] or p.get("yield_reason"), "yield_until": self.eligibility(n)[2] or p.get("yield_until"),
                        "gizmo": self._gizmo_view(n), "inflight": max(0, int(p.get("inflight") or 0)) if self.online(p) else None,
                        "loaded": _loaded_view(p.get("loaded")) if self.online(p) else None, "loaded_at": p.get("ts") if self.online(p) else None, "vram_gb": p.get("vram_gb"), "gpu": (p.get("gpus") or [{}])[0].get("name"),
                        "models": [m.get("name") for m in p.get("models", [])] if self.inventory_status(p) == "verified" else [], "user": (v.get("info") or {}).get("user"), "persistent": (v.get("info") or {}).get("persistent"),
                        "agent": p.get("version"), "uptime_s": p.get("uptime_s"),
                        "warm_assigned": self.warm_for(n), "warm_model": ((p.get("warm") or {}).get("model") if self.online(p) else None),
                        "warm_state": ((p.get("warm") or {}).get("state") if self.online(p) else None),
                        "warm_reason": ((p.get("warm") or {}).get("reason") if self.online(p) else None),
                        "boot_id": int((p.get("ts", 0) - (p.get("uptime_s") or 0)) // 30) if p.get("uptime_s") else None,
                        "last_enroll_s_ago": round(time.time() - p["enrolled"]) if p.get("enrolled") else None, "last_seen_s_ago": round(time.time() - p["ts"]) if p.get("ts") else None})
        return out

    NODE_FIELDS = ("routable_models", "model_inventory_routing", "model_inventory_age_s", "model_inventory_source", "model_inventory_status", "model_inventory_at", "model_inventory_error", "node_id", "heartbeat_at", "inventory_at", "gizmo_at", "gpus", "ollama_ok", "model_inventory", "ip", "gpu", "models", "yield_reason", "yield_until", "gizmo", "agent", "last_enroll_s_ago", "last_seen_s_ago", "uptime_s", "status", "installed", "inflight", "loaded", "loaded_at", "warm_assigned", "warm_model", "warm_state", "warm_reason")

    def _node_extra(self, n) -> dict:
        """Display fields for the hub dashboard (no tokens/secrets): what pc_list() shows plus the panel's power/needs_rerun probe."""
        row = next((r for r in self.pc_list() if r["name"] == n), {})
        out = {k: row.get(k) for k in self.NODE_FIELDS}
        g = row.get("gizmo") or {}
        out.update(locked=g.get("locked"), session_user=g.get("user"), customer_active=g.get("session"))
        out.update(self.row_extra.get(n, {}))
        return out

    def state_frame(self) -> dict:
        gp, models, slots, nodes, ygl = [], {}, 0, [], 0
        for n, p in list(self.pcs.items()):
            on, y = self.online(p), self.effective_yield(n, p)
            nodes.append({"name": n, "online": on, "yielded": y, "vram_gb": p.get("vram_gb")} | self._node_extra(n)
                         | fleet_site_pcmodels.node_fields(self, n))
            if not (on and p.get("ollama_ok") is True and self.inventory_routing(p) != "blocked"):
                continue
            if y:
                ygl += 1
                continue
            slots += 1
            for g in p.get("gpus", []):
                gp.append({**g, "name": f"{n}: {g.get('name')}", "index": len(gp)})
            for m in p.get("models", []):
                models[m["name"]] = m
        present = {r["name"] for r in nodes}
        for row in self.pc_list():
            if row["name"] not in present:
                nodes.append(row)
                present.add(row["name"])
        for name, g in self.gizmo.items():
            if name not in present and not any(self._gz(n) is g for n in present):
                nodes.append({"name": name, "node_id": "gizmo:" + name, "gizmo": self._gizmo_view(name),
                              "gizmo_at": self.gizmo_ok_ts or None, "online": None, "models": []})
        for row in nodes:
            row["models"] = row.pop("model_inventory", row.get("models", []))
        return {"supports_device_targeting": True, "gpus": gp, "models": list(models.values()), "slots": max(slots, 0), "yielded": slots == 0, "yield_reason": "no PC is locked and free in Gizmo" if slots == 0 else None,
                "nodes": nodes, "version": fc.current_release().get("version")}

    # ---- router ----
    @staticmethod
    def _model_gb(p: dict, model: str | None):
        for m in (p.get("pc_models") if isinstance(p.get("pc_models"), list) else p.get("models", [])) or []:
            if model and m.get("name") in (model, model + ":latest") and isinstance(m.get("size"), (int, float)) and m["size"] > 0:
                return m["size"] / 1e9
        return None

    @staticmethod
    def _need_gb(gb: float, num_ctx: int | None) -> float:
        """Weights + compute buffers + the fp16 KV cache of the window, as the hub's fit
        (fleet_admission._ctx_base_mb + num_ctx x FLEET_SITE_KV_BYTES_PER_TOKEN)."""
        try:
            kv = max(1.0, float(os.environ.get("FLEET_SITE_KV_BYTES_PER_TOKEN", "131072")))
            window = int(num_ctx) if num_ctx else max(512, int(float(os.environ.get("FLEET_SITE_NUM_CTX_MIN", "4096"))))
        except (TypeError, ValueError):
            kv, window = 131072.0, 4096
        return (gb * 1.1 + 0.5) + window * kv / 1073741824

    def pick(self, model: str | None, exclude=(), num_ctx: int | None = None):
        """The WEAKEST free PC that can hold the model (smallest card whose VRAM fits the weights plus the
        KV cache of num_ctx, the daemon floor when unknown), so the bigger cards stay free for bigger models.
        When no card is known to fit (size or VRAM not reported), the largest card is taken, as before."""
        now, best = time.time(), None
        for n, p in self.pcs.items():
            if n in exclude or not self.online(p) or self.effective_yield(n, p) or (p.get("ollama_ok") is not True or self.inventory_routing(p) == "blocked") or p.get("open_until", 0) > now:
                continue
            if self.fst._read()["nodes"].get(n, {}).get("status") != "approved":
                continue
            own = p.get("pc_models") if isinstance(p.get("pc_models"), list) else p.get("models", [])   # the PC's own list first
            if model and not any(m.get("name") in (model, model + ":latest") for m in own or []):
                continue
            if p.get("inflight", 0) >= 1:      # parallel 1 per PC: never queue behind a running job on a customer PC
                continue
            gb, vram = self._model_gb(p, model), p.get("vram_gb") or 0
            if not vram and not p.get("gpus") and not _is_embedding(model):
                continue   # no GPU detected (e.g. medianet5): embeddings only, never generation on its CPU
            fits = bool(gb and vram and vram >= self._need_gb(gb, num_ctx))
            # the model already resident first (no load), then a card with nothing else loaded (no eviction of an
            # idle model, e.g. another PC's warm default), then the weakest card that fits
            res = _resident(p, model)
            evict = 0 if res or not (p.get("loaded") or []) else 1
            key = (p.get("inflight", 0), 0 if fits else 1, 0 if res else 1, evict, vram if fits else -vram, n)
            if best is None or key < best[0]:
                best = (key, n)
        return best[1] if best else None

    def handle(self, method: str, path: str, headers: dict, body: bytes, notify=None):
        """Tunnel/router entry: -> (status, headers, iterator).

        notify, when given, is called with {"pc": name} the moment a PC is picked, before that PC has answered:
        the hub then shows the running request on that PC at once instead of only when the reply head arrives."""
        pth = path.split("?")[0]
        if method == "POST" and pth == "/gpu/test":
            return self.diagnostic(json.loads(body or b"{}"))
        if method == "GET" and pth in ("/api/tags", "/v1/models"):
            ms = {}
            for n, p in self.pcs.items():
                if self.online(p) and self.inventory_routing(p) != "blocked":
                    for m in p.get("models", []):
                        # a model any PC has only on a stale list is reported "stale"
                        if ms.get(m["name"], {}).get("inventory_status") != "verified":
                            ms[m["name"]] = {**m, "inventory_status": "verified" if self.inventory_routing(p) == "verified" else "stale"}
            payload = {"models": [{"name": k, "model": k, "size": v.get("size", 0), "digest": v.get("digest"), "inventory_status": v["inventory_status"]} for k, v in ms.items()]} if pth == "/api/tags" else \
                {"object": "list", "data": [{"id": k, "object": "model"} for k in ms]}
            return 200, {"content-type": "application/json"}, iter([json.dumps(payload).encode()])
        if method == "GET" and pth == "/api/ps":
            loaded = [m for p in self.pcs.values() if self.online(p) for m in p.get("loaded", [])]
            return 200, {"content-type": "application/json"}, iter([json.dumps({"models": loaded}).encode()])
        if method == "GET" and pth in ("/", "/api/version"):
            return 200, {"content-type": "application/json"}, iter([b'{"version":"site-router"}'])
        num_ctx = None
        try:
            doc = (json.loads(body or b"{}") or {}) if body else {}
            model = doc.get("model")
            opts = doc.get("options") if isinstance(doc.get("options"), dict) else {}
            num_ctx = opts.get("num_ctx") if isinstance(opts.get("num_ctx"), int) and not isinstance(opts.get("num_ctx"), bool) else None
        except (ValueError, AttributeError):
            model = None
        tried = set()
        for _ in range(2):
            n = self.pick(model, tried, num_ctx) if num_ctx else self.pick(model, tried)
            if not n:
                break
            tried.add(n)
            p = self.pcs[n]
            tok = self.fst._read()["nodes"][n]["token"]
            with self.lock:
                p["inflight"] += 1
            if notify is not None:
                try:
                    notify({"pc": _safe_pc(n)})
                except Exception:      # a lost notice only delays the hub's picture; the request goes on
                    log.debug("pick notice for %s not sent", n)
            owner = _SiteResponse(self, n, p)
            try:
                conn = http.client.HTTPConnection(p["ip"], p.get("port", 11434), timeout=_request_max_s())
                owner.conn = conn
                with self.lock:
                    self.conns.setdefault(n, set()).add(conn)
                hdr = {k: v for k, v in headers.items() if k.lower() in ("content-type", "accept")}
                hdr["X-Fleet-Token"] = tok
                conn.request(method, path, body=body or None, headers=hdr)
                r = conn.getresponse()
                owner.response = r
                if r.status >= 500 and r.status != 503:
                    raise ConnectionError(f"PC answered {r.status}")
                response_headers = {k: v for k, v in r.getheaders() if k.lower() in ("content-type",)}
                response_headers["x-served-by"] = response_headers["x-fleet-pc"] = _safe_pc(n)   # which PC answered, for the hub's Live cards
            except BaseException as e:
                owner.close()
                if not isinstance(e, Exception):
                    raise
                with self.lock:
                    p["fails"] = p.get("fails", 0) + 1
                    if p["fails"] >= 3:
                        p["open_until"] = time.time() + 30
                log.warning("route %s via %s failed: %s", path, n, e)
                continue

            return r.status, response_headers, owner

        retry = "3" if model and any(self.online(p) for p in self.pcs.values()) else "10"
        return 503, {"content-type": "application/json", "retry-after": retry}, iter([json.dumps({"error": "no PC available for this request"}).encode()])

    def diagnostic(self, body):
        # Tunnel cancellation can arrive while the handler is blocked in a worker
        # response. Keep serialization here, independently of the hub's lock.
        from fleet_diagnostic import result, timeout_s
        locks = self.__dict__.setdefault("_diagnostic_locks", {})
        lock = locks.setdefault(str(body.get("device")), threading.Lock())
        if not lock.acquire(timeout=timeout_s(body.get("timeout_s"))):
            out = result(body)
            out["error"] = {"code": "timeout", "message": "Worker diagnostic is still running"}
            return 200, {"content-type": "application/json"}, iter([json.dumps(out).encode()])
        try:
            return self._diagnostic_locked(body)
        finally:
            lock.release()

    def _diagnostic_locked(self, body):
        from fleet_diagnostic import result, timeout_s
        out = result(body)
        start = time.monotonic()

        def finish(code=None, message=None):
            if code:
                out["ok"] = False
                out["error"] = {"code": code, "message": message}
            out["elapsed_ms"] = round((time.monotonic() - start) * 1000, 1)
            return 200, {"content-type": "application/json"}, iter([json.dumps(out).encode()])

        if body.get("controller") not in (None, self.controller_id):
            return finish("device_mismatch", "Selected controller differs from this controller")
        nodes = self.fst._read().get("nodes", {})
        found = [(n, v) for n, v in nodes.items() if v.get("role") == "pc" and (v.get("node_id") or n) == body.get("device")]
        if len(found) != 1:
            return finish("device_unknown", "No enrolled worker with that identity")
        n, v = found[0]
        p = self.pcs.get(n, {})
        if v.get("status") != "approved" or not self.online(p):
            return finish("device_offline", "Worker is not approved and online")
        inventory_status = self.inventory_status(p)
        if inventory_status != "verified":
            return finish("model_inventory_" + inventory_status, "Selected PC model inventory is " + inventory_status)
        if not any(m.get("name") == body.get("model") for m in p.get("models", [])):
            return finish("model_unavailable", "Model is not installed on selected worker")
        conn = http.client.HTTPConnection(p["ip"], p.get("port", 11434), timeout=timeout_s(body.get("timeout_s")))
        out["user_active"] = bool(self.effective_yield(n, p))

        manual = body.get("manual") is True
        conn.fleet_cancelled = False
        if not manual and out["user_active"]:
            conn.close()
            return finish("reserved_for_user", "Worker is reserved for its user")

        def check_eligible():
            if not manual and (conn.fleet_cancelled or self.effective_yield(n, p)):
                raise PermissionError("Worker is reserved for its user")
            current = self.fst._read().get("nodes", {}).get(n, {})
            if current.get("status") != "approved" or not self.online(p):
                raise ConnectionError("Worker is no longer approved and online")

        try:
            if not manual:
                with self.lock:
                    self.conns.setdefault(n, set()).add(conn)
            check_eligible()
            conn.request("POST", "/gpu/test", body=json.dumps(body), headers={"Content-Type": "application/json", "X-Fleet-Token": v["token"]})
            response = conn.getresponse()
            worker = json.loads(response.read())
            check_eligible()
            actual = worker.get("actual") or {}
            if not actual:
                return finish("targeting_unsupported", "Worker does not support pinned diagnostics")
            if actual.get("device") != body["device"]:
                out["actual"].update(actual)
                return finish("device_mismatch", "Worker did not return the selected enrolled identity")
            if actual.get("confirmed") is not True:
                return finish("targeting_unsupported", "Worker cannot confirm identity")
            out.update(worker)
            out["actual"]["controller"] = self.controller_id
            return finish()
        except PermissionError as exc:
            return finish("reserved_for_user", str(exc))
        except TimeoutError:
            return finish("timeout", "Worker timed out")
        except Exception as exc:
            if not manual and (conn.fleet_cancelled or self.effective_yield(n, p)):
                return finish("reserved_for_user", "Worker is reserved for its user")
            return finish("controller_unreachable", f"{p['ip']}:{p.get('port', 11434)}: {type(exc).__name__}: {exc}")
        finally:
            if not manual:
                with self.lock:
                    self.conns.get(n, set()).discard(conn)
            conn.close()

    # ---- node bundle ----
    def node_version(self) -> dict:
        """What a running PC agent compares against (every 6 h): its own files' hash and the enroll script's."""
        here = os.path.dirname(os.path.abspath(__file__))
        node, files = node_files_hash(here, NODE_FILES)
        enroll, _ = node_files_hash(here, ["fleet-pkg/windows/enroll.ps1"])
        return {"node": node, "files": files, "enroll": enroll}

    def node_bundle(self) -> bytes:
        here = os.path.dirname(os.path.abspath(__file__))
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            for f in NODE_FILES:
                p = os.path.join(here, f)
                if os.path.exists(p):
                    z.write(p, f)
        return buf.getvalue()

    ASSETS = {"python-embed.zip": "https://www.python.org/ftp/python/3.12.8/python-3.12.8-embed-amd64.zip",
              "ollama-windows-amd64.zip": "https://github.com/ollama/ollama/releases/latest/download/ollama-windows-amd64.zip"}

    # ---- cache share ----
    def cache_mounted(self) -> bool:
        """True when no share is configured, or the configured dir sits on a mounted filesystem (not an empty mountpoint on the root fs)."""
        if not self.cache_dir:
            return True
        if os.environ.get("FLEET_CACHE_NO_MOUNT_CHECK"):
            return os.path.isdir(self.cache_dir)
        mp = (fp.load_conf().get("FLEET_CACHE_MOUNT") or self.cache_dir).rstrip("/")   # the share's mountpoint (default: the cache dir itself)
        try:
            return os.path.ismount(mp)
        except OSError:
            pass
        return False

    def cache_state(self) -> dict:
        import shutil
        base = self.cache_dir or self.dir
        mounted = self.cache_mounted()
        out = {"configured": bool(self.cache_dir), "path": base, "mounted": mounted, "free_gb": None, "writable": None,
               "layout": {"models": self.store, "assets": self.assets}}
        if mounted:
            try:
                out["free_gb"] = round(shutil.disk_usage(base).free / 1024 ** 3, 1)
                probe = os.path.join(base, f".probe-{os.getpid()}")
                with open(probe, "w") as fh:
                    fh.write("x")
                os.remove(probe)
                out["writable"] = True
            except OSError as e:
                out["writable"], out["error"] = False, str(e)[:120]
        else:
            out["error"] = "cache share not mounted"
        return out

    @staticmethod
    def _retry(fn_, tries=3, wait=5.0):
        """A dropped NFS mount raises OSError (ESTALE/EIO/timeouts): retry, then report instead of crashing the service."""
        for i in range(tries):
            try:
                return fn_()
            except OSError:
                if i == tries - 1:
                    raise
                time.sleep(wait * (i + 1))

    def provision_once(self):
        import hashlib
        import shutil
        import urllib.request
        cs = self.cache_state()
        names = list({**self.ASSETS, **(self.meta.get("assets") or {})}) + list(self.needed_models())
        if not cs["mounted"]:
            for n in names:
                self.prov_status[n] = "cache share not mounted"
            return
        if cs["writable"] is False:
            for n in names:
                self.prov_status[n] = f"cache not writable: {cs.get('error')}"
            return
        base = self.cache_dir or self.dir
        for d in (self.assets, self.store):
            os.makedirs(d, exist_ok=True)
        for fnm, url in {**self.ASSETS, **(self.meta.get("assets") or {})}.items():
            dest = os.path.join(self.assets, fnm)
            if os.path.isfile(dest):
                self.prov_status[fnm] = "ready"
                continue
            if shutil.disk_usage(base).free < 4 * 1024 ** 3:
                self.prov_status[fnm] = "skipped: <4 GB free on the VM" + (" cache" if self.cache_dir else "")
                continue
            self.prov_status[fnm] = "downloading"
            try:
                def get(url=url, dest=dest):
                    h, n = hashlib.sha256(), 0
                    with urllib.request.urlopen(url, timeout=120) as r, open(dest + ".part", "wb") as out:
                        want = int(r.headers.get("Content-Length") or 0)
                        for c in iter(lambda: r.read(1 << 20), b""):
                            h.update(c); out.write(c); n += len(c)
                        out.flush(); os.fsync(out.fileno())
                    if want and n != want:
                        raise OSError(f"short download {n}/{want}")
                    h2 = hashlib.sha256()          # re-read from the share: what was written is what was downloaded
                    with open(dest + ".part", "rb") as fh:
                        for c in iter(lambda: fh.read(1 << 20), b""):
                            h2.update(c)
                    if h2.hexdigest() != h.hexdigest():
                        os.remove(dest + ".part")
                        raise OSError("checksum mismatch after writing to the cache")
                    os.replace(dest + ".part", dest)
                    with open(dest + ".sha256", "w") as fh:
                        fh.write(h.hexdigest() + "\n")
                self._retry(get)
                self.prov_status[fnm] = "ready"
            except Exception as e:
                self.prov_status[fnm] = f"error: {str(e)[:100]}"
        for m in self.needed_models():
            if fm.have(self.store, m):
                self.prov_status[m] = "ready"
                continue
            if shutil.disk_usage(base).free < 6 * 1024 ** 3:
                self.prov_status[m] = "skipped: <6 GB free on the VM" + (" cache" if self.cache_dir else "")
                continue
            self.prov_status[m] = "pulling"
            try:
                self._retry(lambda m=m: fm.pull_registry(self.store, m, log.info))
                self.prov_status[m] = "ready"
            except Exception as e:
                self.prov_status[m] = f"error: {str(e)[:100]}"
                log.warning("pull %s: %s", m, e)


def make_lan_handler(site: Site):
    here = os.path.dirname(os.path.abspath(__file__))

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _send(self, code, body=b"", ctype="application/json", extra=None):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code, obj):
            self._send(code, json.dumps(obj).encode())

        def _auth(self):
            a = self.headers.get("Authorization", "")
            return site.node_auth(a[7:].strip() if a.lower().startswith("bearer ") else "")

        def _body(self):
            return self.rfile.read(int(self.headers.get("Content-Length") or 0))

        def do_GET(self):
            u = urllib.parse.urlparse(self.path)
            if u.path == "/pc/enroll.ps1":
                p = os.path.join(here, "fleet-pkg", "windows", "enroll.ps1")
                if not os.path.exists(p):
                    p = os.path.join(here, "windows", "enroll.ps1")
                host = self.headers.get("Host", "")
                try:
                    txt = open(p, encoding="utf-8").read().replace("__SITE_URL__", f"http://{host}")
                except OSError:
                    return self._json(404, {"error": "enroll.ps1 not packaged"})
                return self._send(200, txt.encode(), "text/plain; charset=utf-8")
            if u.path == "/pc/node-version":
                return self._json(200, site.node_version())
            if u.path == "/pc/node.zip":
                return self._send(200, site.node_bundle(), "application/zip")
            if u.path.startswith("/pc/assets/"):
                fnm = os.path.basename(u.path)
                fpth = os.path.join(site.assets, fnm)
                return self._file(fpth) if os.path.isfile(fpth) else self._json(404, {"error": "asset not cached yet"})
            if u.path.startswith("/site/models/"):
                n, _ = self._auth()
                if not n:
                    return self._json(401, {"error": "unauthorized"})
                if u.path == "/site/models/manifest":
                    name = urllib.parse.parse_qs(u.query).get("name", [""])[0]
                    try:
                        if name not in site.needed_models() or not fm.have(site.store, name):
                            return self._json(404, {"error": "model not cached on the site"})
                        return self._send(200, open(fm.manifest_path(site.store, name), "rb").read())
                    except ValueError:
                        return self._json(400, {"error": "bad name"})
                fnm = os.path.basename(u.path)
                if fm.DIGEST_RE.match(fnm):
                    p = os.path.join(site.store, "blobs", fnm)
                    return self._file(p) if os.path.isfile(p) else self._json(404, {"error": "no such blob"})
            self._json(404, {"error": "not found"})

        def _file(self, path):
            size = os.path.getsize(path)
            start, code = 0, 200
            rng = self.headers.get("Range", "")
            m = re.match(r"bytes=(\d+)-", rng)
            if m and int(m.group(1)) < size:
                start, code = int(m.group(1)), 206
            self.send_response(code)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(size - start))
            if code == 206:
                self.send_header("Content-Range", f"bytes {start}-{size - 1}/{size}")
            self.end_headers()
            with open(path, "rb") as fh:
                fh.seek(start)
                while True:
                    c = fh.read(1 << 20)
                    if not c:
                        break
                    self.wfile.write(c)

        def do_POST(self):
            u = urllib.parse.urlparse(self.path)
            try:
                body = json.loads(self._body() or b"{}")
            except ValueError:
                return self._json(400, {"error": "bad json"})
            if u.path == "/site/enroll":
                try:
                    return self._json(200, site.enroll(body, self.client_address[0]))
                except fn.FleetError as e:
                    return self._json(e.code, {"error": str(e)})
            n, v = self._auth()
            if not n:
                return self._json(401, {"error": "unauthorized"})
            if u.path == "/site/sync":
                if v["status"] != "approved":
                    return self._json(200, {"ok": True, "approved": False, "install": site.install_wanted(n, self.client_address[0]), "jobs": []})
                return self._json(200, site.sync(n, body.get("status") or {}))
            if u.path == "/site/job_result":
                site.job_result(n, body.get("id", ""), body.get("result") or {})
                return self._json(200, {"ok": True})
            self._json(404, {"error": "not found"})

    return H


def serve_lan(site: Site, port: int = 8097, host: str = "0.0.0.0"):
    srv = ThreadingHTTPServer((host, port), make_lan_handler(site))
    threading.Thread(target=srv.serve_forever, daemon=True, name="lan").start()
    return srv
