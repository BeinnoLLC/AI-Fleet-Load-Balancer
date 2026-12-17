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
import sqlite3
import re
import socket
import threading
import uuid
import time
import urllib.parse
import zipfile
import io
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import fleet_client as fc
import fleet_models as fm
import fleet_node as fn
import fleet_platform as fp
import fleet_vramfit as vf
import fleet_site_pcactivity
import fleet_site_pcmodels
import fleet_site_pcprofile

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
NODE_FILES = ["fleet_idle.py", "fleet_nodeagent.py", "fleet_vramfit.py", "fleet_diagnostic.py", "fleet_models.py", "fleet_platform.py", "user_gpu.py", "fleet_client.py", "fleet_sign.py", "VERSION"]
ONLINE_S = 40.0
# Cards under 7 GB (the cafe's 6 GB PCs): the tiny model is added (cafe tuning). Which profile models a card gets
# is the shared VRAM-fit rule (fleet_vramfit), by the model's size in the store: no flat name list.
SMALL_CARD_EXTRA = "qwen3:0.6b"
# Routing policy for model inventory (what Hermes/Open WebUI traffic may rely on):
#   verified    own-Ollama list received within ONLINE_S            -> routable, listed
#   stale_grace last verified own-Ollama list, heartbeat still online,
#               older than ONLINE_S but under ROUTE_STALE_MAX_S      -> routable, listed, status "stale"
#   blocked     unverified / unavailable / offline / older than the grace window -> never routed, never listed
# The grace window keeps Hermes' Medianet capacity through a short controller or
# agent hiccup. The list is never copied between PCs and never relabelled verified.
ROUTE_STALE_MAX_S = float(os.environ.get("FLEET_INVENTORY_ROUTE_MAX_AGE_S", "600"))
SLUG = re.compile(r"[^a-z0-9_-]+")
# Runtime assets the PCs unpack (enroll.ps1): their sha256 is part of /pc/node-version, so a PC whose work folder
# survives a reboot still picks up a new Ollama. Python embed stays pinned; Ollama follows GitHub releases/latest,
# checked by the VM at most every 6 h.
OLLAMA_ASSET = "ollama-windows-amd64.zip"
OLLAMA_LATEST_URL = "https://github.com/ollama/ollama/releases/latest/download/ollama-windows-amd64.zip"
PC_ASSETS = ("python-embed.zip", OLLAMA_ASSET)
ASSET_EXE = {"python-embed.zip": "python.exe", OLLAMA_ASSET: "ollama.exe"}
ASSET_REFRESH_MIN_S = 21600.0
# Canary rollout of a new asset build: one PC (setting asset_canary, else the smallest-VRAM approved PC that runs a
# current agent) gets the candidate; every other PC keeps the stable build until the canary has been healthy this
# long. Unhealthy that long after taking it = rejected, never offered again.
CANARY_HOLD_S = 1800.0
CANARY_STALL_S = 86400.0
SHA_RE = re.compile(r"[0-9a-f]{64}")


def _sha_file(path: str) -> str:
    import hashlib
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for c in iter(lambda: fh.read(1 << 20), b""):
            h.update(c)
    return h.hexdigest()


def _read_sha(path: str):
    """The hex sha256 in a .sha256 file (first token), or None when missing / malformed."""
    try:
        tok = (open(path).read().split() or [""])[0].strip().lower()
    except OSError:
        return None
    return tok if SHA_RE.fullmatch(tok) else None


def _zip_has(path: str, exe: str, full: bool = True) -> bool:
    """A readable zip with `exe` at its root (case-insensitive); full=True also CRC-checks every member."""
    try:
        with zipfile.ZipFile(path) as z:
            if exe.lower() not in {n.lower() for n in z.namelist()}:
                return False
            return z.testzip() is None if full else True
    except (OSError, zipfile.BadZipFile, ValueError):
        return False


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


def _pc_build_fields(status: dict) -> dict:
    """What code and runtime a PC reports (agent files hash, Ollama version, asset sha256 per runtime zip), sanitised:
    hex hashes only, known asset names only, a short version string. Older agents send none of it (all None)."""
    ah = str(status.get("agent_hash") or "").lower()
    ov = status.get("ollama_version")
    raw = status.get("asset_sha") if isinstance(status.get("asset_sha"), dict) else {}
    assets = {n: str(raw[n]).lower() for n in PC_ASSETS if isinstance(raw.get(n), str) and SHA_RE.fullmatch(str(raw[n]).lower())}
    return {"agent_hash": ah if SHA_RE.fullmatch(ah) else None,
            "ollama_version": re.sub(r"[^0-9A-Za-z.+_-]", "", ov)[:40] or None if isinstance(ov, str) else None,
            "asset_sha": assets if "asset_sha" in status else None,
            "models_path": (re.sub(r"[^0-9A-Za-z :\\/._-]", "", mp)[:120] or None) if isinstance((mp := status.get("models_path")), str) else None}


def _pc_gpu_fields(status: dict) -> dict:
    """Per-process GPU memory and OLLAMA_MAX_LOADED_MODELS from the agent, sanitised (admission's reclaimable VRAM).
    Older agents send neither: gpu_procs None, max_loaded_models None (admission then counts /api/ps only)."""
    procs = None
    if isinstance(status.get("gpu_procs"), list):
        procs = []
        for x in status["gpu_procs"][:32]:
            if not isinstance(x, dict):
                continue
            mb = x.get("used_mb")
            procs.append({"pid": x["pid"] if isinstance(x.get("pid"), int) and not isinstance(x.get("pid"), bool) else None,
                          "name": re.sub(r"[^0-9A-Za-z ._+-]", "", str(x.get("name") or ""))[:60],
                          "used_mb": float(mb) if isinstance(mb, (int, float)) and not isinstance(mb, bool) and mb >= 0 else None})
    ml = status.get("max_loaded_models")
    return {"gpu_procs": procs, "max_loaded_models": ml if isinstance(ml, int) and not isinstance(ml, bool) and 0 <= ml <= 64 else None}


def gz_key(name: str) -> str:
    """Gizmo names come as "MEDIANET 1" and "MEDIANET10": drop whitespace before slugging."""
    return slug(re.sub(r"\s+", "", name or ""))


def slug(s: str) -> str:
    return SLUG.sub("-", (s or "").lower()).strip("-")[:40] or "pc"


class _PcBusy(Exception):
    """The picked PC answered 503: it cannot take the request now. Never waited for, never counted as a failure."""


class _SiteResponse:
    """Own one reserved worker and its connection, even before iteration."""

    def __init__(self, site, name, worker):
        self.site, self.name, self.worker = site, name, worker
        self.conn = None
        self.response = None
        self.closed = False
        self.outcome = None          # "finished" | "error"; None when closed before the reply ended ("closed")
        self.started_at = time.monotonic()

    def __iter__(self):
        return self

    def __next__(self):
        if self.closed:
            raise StopIteration
        try:
            chunk = self.response.read(4096)
        except BaseException:
            self.outcome = "error"
            self.close()
            raise
        if chunk:
            return chunk
        with self.site.lock:
            self.worker["fails"] = 0
        self.outcome = "finished"
        self.close()
        raise StopIteration

    def close(self):
        with self.site.lock:
            if self.closed:
                return
            self.closed = True
            self.worker["inflight"] = max(0, int(self.worker.get("inflight") or 1) - 1)
            self.site.conns.get(self.name, set()).discard(self.conn)
        fleet_site_pcactivity.on_end(self.site, self.name, self, self.outcome or "closed")   # outside the lock; never raises
        if self.outcome in ("finished", "error"):
            self.site._record_performance(self.name, self.outcome == "finished",
                                          (time.monotonic() - self.started_at) * 1000)
        self.site.busy_changed()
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
        self.performance_db = sqlite3.connect(os.path.join(self.dir, "performance.db"), check_same_thread=False)
        self.performance_db.execute("CREATE TABLE IF NOT EXISTS pc_performance (ts REAL NOT NULL, name TEXT NOT NULL, ok INTEGER NOT NULL, duration_ms REAL)")
        self.performance_db.execute("CREATE INDEX IF NOT EXISTS pc_performance_name_ts ON pc_performance(name,ts)")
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
        self.relay_leases: dict[str, tuple] = {}  # lease id -> (pc, expiry): relay-booked slots on the shared `inflight`
        self.conns: dict[str, set] = {}          # in-flight upstream connections per PC (cut when the PC stops being eligible)
        self.prov_status: dict = {}
        self._prov_lock = threading.Lock()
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

    SETTING_DEFAULTS = {"require_gizmo": True, "settle_s": 60, "gpu_check": False, "require_locked": False, "minutes": 15, "ctx": None, "gizmo_stale_s": 15, "legacy_nas_agent": False, "asset_canary": ""}
    LEGACY_NAS_AGENT_ASSET = "fleet_nodeagent-nas.py"   # in the assets folder; used only while setting legacy_nas_agent is on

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
                vram_mb = vram_gb * 1024 if vram_gb else None
                # models whose size is known and does not fit this card are left out (unknown size: kept, fits again on resize)
                models = [m for m in models if self._model_size(m) >= 10 ** 18 or vf.model_fits(self._model_size(m), vram_mb, pc=True)[0]]
                if vram_gb < 7:
                    if SMALL_CARD_EXTRA not in models and self._have(SMALL_CARD_EXTRA):   # only when the site's store holds it
                        models.append(SMALL_CARD_EXTRA)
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

    def _have(self, name) -> bool:
        try:
            return bool(fm.have(self.store, name))
        except (OSError, ValueError):
            return False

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
        info["mac"] = mac  # normalized lowercase; body mac may be uppercase
        vram = max([g.get("memory_total_mb", 0) for g in (body.get("gpus") or [])] + [0]) / 1024.0
        tok = ""
        def f(d):
            nonlocal tok
            n = d["nodes"].get(name)
            stored_mac = ((n or {}).get("info", {}).get("mac") or "").lower()
            if n and stored_mac not in ("", mac) and mac:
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
            p.update(ip=ip, port=int(body.get("serve_port") or 11434), vram_gb=round(vram, 1), enrolled=time.time(), inflight=0, fails=0, open_until=0,
                     # the agent restarted: its previous model list is not evidence any more (the first sync brings the new one)
                     models=None, model_inventory_source=None, model_inventory_status=None, model_inventory_at=None,
                     model_inventory_age_s=None, model_inventory_error=None, _model_inventory_received_monotonic=None)
        self.fst.audit("pc_enroll", name=name, ip=ip, status=v["status"], vram_gb=round(vram, 1), persistent=body.get("persistent"))
        install = self.install_wanted(name, ip)
        return {"ok": True, "name": name, "node_id": v["node_id"], "status": v["status"], "token": tok, "install": install, "config": self.node_config(vram, name)}

    def node_auth(self, token: str):
        n, v = self.fst.node_by_token(token)
        return (n, v) if n and v.get("role") == "pc" else (None, None)

    def _record_performance(self, name: str, ok: bool, duration_ms):
        if not hasattr(self, "performance_db"):
            return
        with self.lock, self.performance_db:
            self.performance_db.execute("INSERT INTO pc_performance(ts,name,ok,duration_ms) VALUES(?,?,?,?)",
                                        (time.time(), name, int(ok), duration_ms))
            self.pcs.setdefault(name, {}).update(self._performance_flags(name))

    def _performance_flags(self, name: str) -> dict:
        if not hasattr(self, "performance_db"):
            return {"failing": False, "slow": False, "latency_ms": None,
                    "performance_status": "not collected"}
        rows = self.performance_db.execute(
            "SELECT ok,duration_ms FROM pc_performance WHERE name=? AND ts>=? ORDER BY rowid DESC LIMIT 20",
            (name, time.time() - 3600)).fetchall()
        errors = 0
        for ok, _ in rows:
            if not ok:
                errors += 1
            else:
                break
        durations = [float(ms) for ok, ms in rows if ok and ms is not None]
        try:
            limit = float(os.environ.get("FLEET_SLOW_LATENCY_MS", "30000"))
        except ValueError:
            limit = 30000.0
        p = self.pcs.get(name, {})
        breaker_open = (p.get("open_until") or 0) > time.time()
        return {"failing": breaker_open or errors >= 3 or (p.get("fails") or 0) >= 3,
                "slow": len(durations) >= 3 and sum(durations) / len(durations) >= limit,
                "latency_ms": sum(durations) / len(durations) if durations else None,
                "performance_status": "measured" if rows else "not collected"}

    def sync(self, name: str, status: dict) -> dict:
        v = self.fst._read()["nodes"][name]
        with self.lock:
            p = self.pcs.setdefault(name, {"inflight": 0, "fails": 0, "open_until": 0})
            p.update(ts=time.time(), models=status.get("models"), gpus=status.get("gpus") or [], loaded=status.get("loaded") or [],
                     yielded=bool(status.get("yielded")), yield_reason=status.get("yield_reason"), yield_until=status.get("yield_until"), version=status.get("version"),
                     ollama_ok=status.get("ollama_ok") is True, user=status.get("user"), uptime_s=status.get("uptime_s"),
                     warm=status.get("warm") if isinstance(status.get("warm"), dict) else None)
            p.update({key: status.get(key) for key in ("model_inventory_source", "model_inventory_status", "model_inventory_at", "model_inventory_age_s", "model_inventory_error")})
            p.update(_pc_build_fields(status))
            p.update(_pc_gpu_fields(status))
            p.update(self._performance_flags(name))
            p["_model_inventory_received_monotonic"] = time.monotonic()
            vram = max([g.get("memory_total_mb", 0) for g in p["gpus"]] + [0]) / 1024.0 or p.get("vram_gb", 0)
            p["vram_gb"] = round(vram, 1)
            if not p.get("ip"):
                # entries created here (sync after a controller restart) have no ip until the agent enrolls again:
                # take it from the enrolled serve_url so routing and probes can connect
                ip, port = self._serve_addr(v)
                if ip:
                    p["ip"] = ip
                    p.setdefault("port", port)
        fleet_site_pcmodels.note_sync(self, name, status)   # outside the lock: it takes site.lock itself
        fleet_site_pcprofile.tick(self, name)   # per-PC model folder: re-run when idle (its job rides this reply)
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

    @staticmethod
    def _serve_addr(node: dict) -> tuple:
        """(ip, port) from a node's enrolled serve_url, ("", 11434) when it has none."""
        try:
            u = urllib.parse.urlparse((node or {}).get("serve_url") or "")
            return u.hostname or "", u.port or 11434
        except ValueError:
            return "", 11434

    def _pc_addr(self, name: str, p: dict) -> tuple:
        if p.get("ip"):
            return p["ip"], int(p.get("port") or 11434)
        return self._serve_addr(self.fst._read().get("nodes", {}).get(name))

    @staticmethod
    def _finite_num(x):
        """float(x) for a real finite number, else None (bool, str, NaN, inf and huge ints never reach arithmetic)."""
        if isinstance(x, bool) or not isinstance(x, (int, float)):
            return None
        try:
            f = float(x)
        except (OverflowError, ValueError, TypeError):
            return None
        return f if math.isfinite(f) else None

    @staticmethod
    def _gpu_alias(g):
        """A GPU row with the short key names the Swarm panel reads next to the agent's own (*_mb, *_pct, *_c)."""
        if not isinstance(g, dict):
            return g
        e = dict(g)
        e["utilization"] = g.get("utilization_pct"); e["memory_used"] = g.get("memory_used_mb")
        e["memory_total"] = g.get("memory_total_mb"); e["temperature"] = g.get("temperature_c")
        e["driver"] = g.get("driver")
        return e

    def _inventory_provenance(self, p: dict) -> dict:
        """The Swarm panel's view of one PC's model list (it shows a PC as verified only when this says so).
        Same verdicts as inventory_status / inventory_routing; nothing is decided here."""
        status, routing = self.inventory_status(p), self.inventory_routing(p)
        rows = p.get("models")
        well_formed = isinstance(rows, list) and all(isinstance(m, dict) and isinstance(m.get("name"), str) and m["name"].strip() for m in rows)
        agent_age = self._finite_num(p.get("model_inventory_age_s"))
        received = self._finite_num(p.get("_model_inventory_received_monotonic"))
        since = time.monotonic() - received if received is not None else None
        own = p.get("model_inventory_source") == "own_ollama" and p.get("model_inventory_status") == "verified"
        if rows is not None and not well_formed:
            state = "malformed_models"
        elif status == "verified":
            state = "available" if rows else "empty"
        elif status in ("stale", "unavailable", "offline"):
            state = status
        elif own and self.inventory_age(p) is None:
            state = "invalid_age"
        else:
            state = "unverified"
        return {"agent_age_s": agent_age if agent_age is not None and agent_age >= 0 else None,
                "since_receipt_s": round(since, 3) if since is not None and since >= 0 else None,
                "receipt_valid": bool(since is not None and since >= 0),
                "invalid_age": bool(own and self.inventory_age(p) is None),
                "malformed_models": bool(rows is not None and not well_formed),
                "state": state, "verified": status == "verified", "stale": status == "stale", "routing": routing,
                "max_age_s": ONLINE_S, "route_max_age_s": ROUTE_STALE_MAX_S, "required": True,
                "last_seen": [m["name"] for m in rows] if well_formed else []}

    def pc_list(self) -> list:
        nodes = self.fst._read().get("nodes", {})
        out = []
        for n, v in nodes.items():
            if v.get("role") != "pc":
                continue
            p = self.pcs.get(n, {})
            prov = self._inventory_provenance(p)
            out.append({"name": n, "node_id": v.get("node_id") or n, "heartbeat_at": p.get("ts"), "inventory_at": p.get("model_inventory_at"),
                        "model_inventory_source": p.get("model_inventory_source"), "model_inventory_status": self.inventory_status(p),
                        "model_inventory_at": p.get("model_inventory_at"), "model_inventory_age_s": self.inventory_age(p), "model_inventory_error": p.get("model_inventory_error"),
                        "model_inventory_routing": self.inventory_routing(p),
                        "routable_models": (p.get("models") or []) if self.inventory_routing(p) != "blocked" else [],
                        "gizmo_at": self.gizmo_ok_ts or None, "gpus": [self._gpu_alias(g) for g in (p.get("gpus") or []) if isinstance(g, dict)],
                        "ts": p.get("ts"), "enrolled_id": v.get("node_id"), "inventory_provenance": prov, "models_last_seen": prov["last_seen"], "ollama_ok": p.get("ollama_ok") if self.online(p) else None,
                        "model_inventory": (p.get("models") or []) if self.inventory_status(p) == "verified" else [], "ip": p.get("ip") or v.get("serve_url", "").split("//")[-1].split(":")[0], "status": v["status"], "online": self.online(p),
                        "installed": self.install_wanted(n, p.get("ip") or v.get("serve_url", "").split("//")[-1].split(":")[0]), "yielded": self.effective_yield(n, p) if p else None,
                        "yield_reason": self.eligibility(n)[1] or p.get("yield_reason"), "yield_until": self.eligibility(n)[2] or p.get("yield_until"),
                        "gizmo": self._gizmo_view(n), "inflight": max(0, int(p.get("inflight") or 0)) if self.online(p) else None,
                        "slow": bool(p.get("slow")), "failing": bool(p.get("failing")),
                        "latency_ms": p.get("latency_ms"), "performance_status": p.get("performance_status", "not collected"),
                        "open_until": p.get("open_until") if isinstance(p.get("open_until"), (int, float)) else None,
                        "loaded": _loaded_view(p.get("loaded")) if self.online(p) else None, "loaded_at": p.get("ts") if self.online(p) else None, "vram_gb": p.get("vram_gb"), "gpu": (p.get("gpus") or [{}])[0].get("name"),
                        "models": [m.get("name") for m in p.get("models", [])] if self.inventory_status(p) == "verified" else [], "user": (v.get("info") or {}).get("user"), "persistent": (v.get("info") or {}).get("persistent"),
                        "agent": p.get("version"), "uptime_s": p.get("uptime_s"),
                        "agent_hash": p.get("agent_hash"), "ollama_version": p.get("ollama_version"), "asset_sha": dict(p.get("asset_sha") or {}), "models_path": p.get("models_path"),
                        "up_to_date": self.up_to_date(p, n),
                        "gpu_procs": p.get("gpu_procs") if self.online(p) else None, "max_loaded_models": p.get("max_loaded_models"),
                        "warm_assigned": self.warm_for(n), "warm_model": ((p.get("warm") or {}).get("model") if self.online(p) else None),
                        "warm_state": ((p.get("warm") or {}).get("state") if self.online(p) else None),
                        "warm_reason": ((p.get("warm") or {}).get("reason") if self.online(p) else None),
                        "boot_id": int((p.get("ts", 0) - (p.get("uptime_s") or 0)) // 30) if p.get("uptime_s") else None,
                        "last_enroll_s_ago": round(time.time() - p["enrolled"]) if p.get("enrolled") else None, "last_seen_s_ago": round(time.time() - p["ts"]) if p.get("ts") else None})
        return out

    NODE_FIELDS = ("routable_models", "model_inventory_routing", "model_inventory_age_s", "model_inventory_source", "model_inventory_status", "model_inventory_at", "model_inventory_error", "node_id", "heartbeat_at", "inventory_at", "gizmo_at", "gpus", "ollama_ok", "model_inventory", "ip", "gpu", "models", "yield_reason", "yield_until", "gizmo", "agent", "last_enroll_s_ago", "last_seen_s_ago", "uptime_s", "status", "installed", "inflight", "slow", "failing", "latency_ms", "performance_status", "open_until", "loaded", "loaded_at", "warm_assigned", "warm_model", "warm_state", "warm_reason",
                   "ts", "enrolled_id", "models_last_seen", "inventory_provenance", "agent_hash", "ollama_version", "asset_sha", "up_to_date", "models_path",
                   "gpu_procs", "max_loaded_models")
    PROTECTED_NODE_KEYS = frozenset(NODE_FIELDS) | {"name", "online", "yielded", "vram_gb", "locked", "session_user", "customer_active"}

    def _node_extra(self, n) -> dict:
        """Display fields for the hub dashboard (no tokens/secrets): what pc_list() shows plus the panel's power/needs_rerun probe."""
        row = next((r for r in self.pc_list() if r["name"] == n), {})
        out = {k: row.get(k) for k in self.NODE_FIELDS}
        g = row.get("gizmo") or {}
        out.update(locked=g.get("locked"), session_user=g.get("user"), customer_active=g.get("session"))
        # the panel's reachability probe (power, needs_rerun, ...) adds display hints only, it never overwrites a field above
        out.update({k: v for k, v in (self.row_extra.get(n) or {}).items() if k not in self.PROTECTED_NODE_KEYS})
        return out

    def state_frame(self) -> dict:
        rollout = None
        try:
            if time.monotonic() - self.__dict__.get("_rollout_tick_at", -1e9) >= 60:
                self._rollout_tick_at = time.monotonic()
                self.rollout_tick()
            rollout = self.rollout_view()
        except Exception as e:
            log.warning("asset rollout: %s", e)
        fleet_site_pcprofile.sweep(self)   # back-to-group folders of PCs that stopped syncing (throttled)
        gp, models, slots, nodes, ygl = [], {}, 0, [], 0
        for n, p in list(self.pcs.items()):
            on, y = self.online(p), self.effective_yield(n, p)
            nodes.append({"name": n, "online": on, "yielded": y, "vram_gb": p.get("vram_gb")} | self._node_extra(n)
                         | fleet_site_pcmodels.node_fields(self, n) | fleet_site_pcactivity.node_fields(self, n)
                         | fleet_site_pcprofile.node_fields(self, n))
            if not (on and p.get("ollama_ok") is True and self.inventory_routing(p) != "blocked"):
                continue
            if y:
                ygl += 1
                continue
            slots += 1
            for g in p.get("gpus", []):
                gp.append({**self._gpu_alias(g), "name": f"{n}: {g.get('name')}", "index": len(gp)})
            for m in p.get("models", []):
                models[m["name"]] = m
        present = {r["name"] for r in nodes}
        for row in self.pc_list():
            if row["name"] not in present:
                nodes.append(row | fleet_site_pcprofile.node_fields(self, row["name"]))
                present.add(row["name"])
        for name, g in self.gizmo.items():
            if name not in present and not any(self._gz(n) is g for n in present):
                nodes.append({"name": name, "node_id": "gizmo:" + name, "gizmo": self._gizmo_view(name),
                              "gizmo_at": self.gizmo_ok_ts or None, "online": None, "models": []})
        for row in nodes:
            row["models"] = row.pop("model_inventory", row.get("models", []))
        free, busy = self.free_now()
        for row in nodes:
            if isinstance(row.get("inflight"), int):
                row["busy"] = row["inflight"] >= 1
        return {"supports_device_targeting": True, "ts": time.time(), "slots_free": free, "slots_busy": busy, "site_queue": False, "gpus": gp, "models": list(models.values()), "slots": max(slots, 0), "yielded": slots == 0, "yield_reason": "no PC is locked and free in Gizmo" if slots == 0 else None,
                "nodes": nodes, "version": fc.current_release().get("version"), "asset_rollout": rollout}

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

    def _pc_load(self, p: dict) -> tuple:
        """How busy a free PC is, lowest first: requests the controller still tracks on it, its GPU utilisation
        (quarters, so noise does not decide) and when it was last given work (least recently used first)."""
        util = max([self._finite_num(g.get("utilization_pct")) or 0.0 for g in (p.get("gpus") or []) if isinstance(g, dict)] + [0.0])
        return (len(p.get("_pc_jobs") or {}), int(max(0.0, min(util, 100.0)) // 25), self._finite_num(p.get("_last_pick")) or 0.0)

    def pick(self, model: str | None, exclude=(), num_ctx: int | None = None, hot_c: float | None = None):
        """The WEAKEST free PC that can hold the model (smallest card whose VRAM fits the weights plus the
        KV cache of num_ctx, the daemon floor when unknown), so the bigger cards stay free for bigger models.
        When no card is known to fit (size or VRAM not reported), the largest card is taken, as before."""
        now, best = time.time(), None
        if hot_c is None:
            db_path = os.environ.get("FLEET_PLACEMENT_DB") or os.environ.get("JEV_EVENT_DB")
            hot_c = None
            if db_path and os.path.exists(db_path):
                try:
                    with sqlite3.connect(db_path) as db:
                        row = db.execute("SELECT value_json FROM placement_settings WHERE scope='global' AND target='' AND key='hot_temp_c'").fetchone()
                    if row:
                        hot_c = float(json.loads(row[0]))
                except (sqlite3.Error, TypeError, ValueError):
                    pass
            if hot_c is None:
                try:
                    hot_c = float(os.environ.get("FLEET_HOT_TEMP_C", "83"))
                except ValueError:
                    hot_c = 83.0
        ties = []
        for n, p in self.pcs.items():
            if (n in exclude or not self.online(p) or self.effective_yield(n, p)
                    or p.get("slow") or p.get("failing")
                    or (p.get("ollama_ok") is not True or self.inventory_routing(p) == "blocked")
                    or p.get("open_until", 0) > now
                    or any(isinstance(g.get("temperature_c"), (int, float)) and
                           g["temperature_c"] >= hot_c
                           for g in p.get("gpus") or [])):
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
            # Node agents clamp requested context to their configured window.
            # Fit the window they can actually serve, including direct site calls.
            configured_ctx = self.config_for(vram).get("ctx") if vram and p.get("version") else None
            served_ctx = min(num_ctx, configured_ctx) if num_ctx and configured_ctx else num_ctx
            fits = bool(gb and vram and vram >= self._need_gb(gb, served_ctx))
            if gb and vram and not fits:
                continue
            # the model already resident first (no load), then a card with nothing else loaded (no eviction of an
            # idle model, e.g. another PC's warm default), then the weakest card that fits
            res = _resident(p, model)
            evict = 0 if res or not (p.get("loaded") or []) else 1
            # equally good PCs (same card class): the least loaded one, so the same PC is not taken every time
            key = (p.get("inflight", 0), 0 if res else 1, 0 if fits else 1, evict, vram if fits else -vram, self._pc_load(p))
            if best is None or key < best:
                best, ties = key, [n]
            elif key == best:
                ties.append(n)
        if not ties:
            return None
        # The route handler records _last_pick after reserving the PC. That
        # yields a stable least-recently-used rotation within equal card bands.
        return min(ties)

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
        num_ctx, doc = None, {}
        try:
            doc = (json.loads(body or b"{}") or {}) if body else {}
            model = doc.get("model")
            opts = doc.get("options") if isinstance(doc.get("options"), dict) else {}
            num_ctx = opts.get("num_ctx") if isinstance(opts.get("num_ctx"), int) and not isinstance(opts.get("num_ctx"), bool) else None
        except (ValueError, AttributeError):
            model = None
        pinned = next((v.strip() for k, v in (headers or {}).items() if str(k).lower() == "x-fleet-pc" and isinstance(v, str) and v.strip()), None)
        hot_header = next((v for k, v in (headers or {}).items() if str(k).lower() == "x-fleet-hot-temp-c"), None)
        try:
            hot_c = float(hot_header) if hot_header is not None else None
            if hot_c is not None and (not math.isfinite(hot_c) or not 30 <= hot_c <= 120):
                hot_c = None
        except (TypeError, ValueError):
            hot_c = None
        if pinned:      # the caller named the PC: that PC or a concrete refusal, never another one
            refusal = self._pinned_reserve(pinned, model)
            if refusal:
                return refusal
        tried = set()
        for _ in range(1 if pinned else 2):
            if pinned:
                n = pinned              # _pinned_reserve already took its slot
                p = self.pcs[n]
            else:
                with self.lock:      # pick and take the slot in one step: two requests never land on one PC
                    if hot_c is None:
                        n = self.pick(model, tried, num_ctx) if num_ctx is not None else self.pick(model, tried)
                    else:
                        n = self.pick(model, tried, num_ctx, hot_c=hot_c)
                    if not n:
                        break
                    p = self.pcs[n]
                    p["inflight"] = int(p.get("inflight") or 0) + 1
            tried.add(n)
            p["_last_pick"] = time.time()
            self.busy_changed()
            tok = self.fst._read()["nodes"][n]["token"]
            if notify is not None:
                try:
                    notify({"pc": _safe_pc(n)})
                except Exception:      # a lost notice only delays the hub's picture; the request goes on
                    log.debug("pick notice for %s not sent", n)
            owner = _SiteResponse(self, n, p)
            try:
                ip, port = self._pc_addr(n, p)
                if not ip:
                    raise ConnectionError("PC ip unknown")
                conn = http.client.HTTPConnection(ip, port, timeout=_request_max_s())
                owner.conn = conn
                with self.lock:
                    self.conns.setdefault(n, set()).add(conn)
                hdr = {k: v for k, v in headers.items() if k.lower() in ("content-type", "accept")}
                hdr["X-Fleet-Token"] = tok
                conn.request(method, path, body=body or None, headers=hdr)
                r = conn.getresponse()
                owner.response = r
                if r.status == 503:      # the PC cannot take it now (busy, or its customer just sat down): not a fault
                    raise _PcBusy(n)
                if r.status >= 500:
                    raise ConnectionError(f"PC answered {r.status}")
                response_headers = {k: v for k, v in r.getheaders() if k.lower() in ("content-type",)}
                response_headers["x-served-by"] = response_headers["x-fleet-pc"] = _safe_pc(n)   # which PC answered, for the hub's Live cards
                fleet_site_pcactivity.on_start(self, n, owner, headers, doc, response_headers, path=pth)   # never raises
            except BaseException as e:
                owner.close()
                if not isinstance(e, Exception):
                    raise
                if isinstance(e, _PcBusy):
                    log.info("route %s: %s answered busy, not waiting for it", path, n)
                    if pinned:
                        return self._pinned_error(503, "pinned_pc_busy", n, "pinned PC busy (no fallback)", retry_after="3")
                    continue
                with self.lock:
                    p["fails"] = p.get("fails", 0) + 1
                    if p["fails"] >= 3:
                        p["open_until"] = time.time() + 30
                self._record_performance(n, False, None)
                log.warning("route %s via %s failed: %s", path, n, e)
                if pinned:
                    return self._pinned_error(502, "pinned_pc_unreachable", n, f"pinned PC unreachable ({type(e).__name__}) - no fallback")
                continue

            return r.status, response_headers, owner

        # Nothing can take it NOW: answer at once. The request waits in the hub's queue (the only queue), never here.
        return self._refusal(model)

    def free_now(self) -> tuple:
        """(free, busy) among the PCs that may take work right now (online, approved, not in use, Ollama up, model
        list usable, circuit closed): the site's real spare capacity, one request per PC."""
        now, free, busy = time.time(), 0, 0
        nodes = self.fst._read().get("nodes", {})
        for n, p in list(self.pcs.items()):
            if (not self.online(p) or self.effective_yield(n, p) or p.get("ollama_ok") is not True or self.inventory_routing(p) == "blocked"
                    or p.get("open_until", 0) > now or nodes.get(n, {}).get("status") != "approved"):
                continue
            if int(p.get("inflight") or 0) >= 1:
                busy += 1
            else:
                free += 1
        return free, busy

    def _refusal(self, model):
        """503 + Retry-After, sent immediately. The wording of "error" is what the hub recognises as a capacity
        answer (fleet_admission.SITE_REFUSAL): it keeps the request in its own queue and sends it elsewhere or
        back here later. "reason" says why in one word; "queued": false states that nothing is held here."""
        free, busy = self.free_now()
        reason = "all_pcs_busy" if busy and not free else ("no_free_pc_for_model" if free else "no_eligible_pc")
        retry = "3" if model and any(self.online(p) for p in self.pcs.values()) else "10"
        doc = {"error": "no PC available for this request", "reason": reason, "pcs_free": free, "pcs_busy": busy, "queued": False}
        return 503, {"content-type": "application/json", "retry-after": retry, "x-fleet-refusal": reason}, iter([json.dumps(doc).encode()])

    RELAY_LEASE_S = 330

    def relay_acquire(self, name):
        """Book the PC's single slot for a relay (public per-PC hostname) request through the SAME gate and the SAME
        `inflight` count as pinned/routed traffic. -> (code, body). Leases expire so a dead relay cannot wedge a PC."""
        with self.lock:
            self._relay_purge()
        refusal = self._pinned_reserve(name, None)
        if refusal is not None:
            try:
                doc = json.loads(b"".join(refusal[2]) or b"{}")
            except ValueError:
                doc = {"error": "refused"}
            return refusal[0], doc
        lid = uuid.uuid4().hex
        with self.lock:
            self.relay_leases[lid] = (name, time.time() + self.RELAY_LEASE_S)
        fleet_site_pcactivity.note_relay_start(self, name, lid)
        self.busy_changed()
        return 200, {"lease": lid, "device": _safe_pc(name)}

    def relay_release(self, lid):
        with self.lock:
            ent = self.relay_leases.pop(lid, None)
            if ent and ent[0] in self.pcs:
                self.pcs[ent[0]]["inflight"] = max(0, int(self.pcs[ent[0]].get("inflight") or 0) - 1)
        if ent:
            fleet_site_pcactivity.note_relay_end(self, ent[0], lid, "finished")
            self.busy_changed()
        return 200, {"released": bool(ent)}

    def _relay_purge(self):
        """Caller holds self.lock."""
        now = time.time()
        for lid, (name, exp) in list(self.relay_leases.items()):
            if exp <= now:
                self.relay_leases.pop(lid, None)
                if name in self.pcs:
                    self.pcs[name]["inflight"] = max(0, int(self.pcs[name].get("inflight") or 0) - 1)
                fleet_site_pcactivity.note_relay_end(self, name, lid, "abandoned")

    def busy_changed(self):
        """A PC became busy or free: ask the tunnel for a state frame now instead of at the next 10 s tick."""
        cb = getattr(self, "on_busy_change", None)
        if cb is not None:
            try:
                cb()
            except Exception:
                log.debug("busy-change notice not delivered")

    def _pinned_error(self, code: int, error: str, name: str, message: str, **extra):
        hdrs = {"content-type": "application/json"}
        if self.fst._read()["nodes"].get(name, {}).get("role") == "pc" and _safe_pc(name):
            hdrs["x-served-by"] = hdrs["x-fleet-pc"] = _safe_pc(name)
        hdrs.update({k.replace("_", "-"): v for k, v in extra.items() if k == "retry_after"})
        doc = {"error": error, "device": _safe_pc(name), "message": message} | {k: v for k, v in extra.items() if k != "retry_after"}
        return code, hdrs, iter([json.dumps(doc).encode()])

    def _pinned_reserve(self, n: str, model):
        """Request header X-Fleet-PC: check the named PC and take its one slot NOW. Returns None when reserved, else
        the refusal to send: 409 for a PC that cannot serve this at all, 503 + Retry-After when it is only busy or
        in use (the caller's queue holds the request; nothing ever waits here and no other PC is tried)."""
        node = self.fst._read()["nodes"].get(n)
        p = self.pcs.get(n)
        if not node or node.get("role") != "pc":
            return self._pinned_error(409, "pinned_pc_unknown", n, "pinned PC is unknown (no fallback)")
        if not p or not self.online(p):
            return self._pinned_error(409, "pinned_pc_offline", n, "pinned PC is offline (no fallback)")
        if node.get("status") != "approved":
            return self._pinned_error(409, "pinned_pc_not_approved", n, "pinned PC is not approved (no fallback)")
        if self.effective_yield(n, p):
            return self._pinned_error(503, "pinned_pc_yielded", n, "pinned PC is in use or not free in Gizmo (no fallback)", retry_after="30")
        if p.get("ollama_ok") is not True or self.inventory_routing(p) == "blocked":
            return self._pinned_error(409, "pinned_pc_not_available", n, "pinned PC inventory/ollama not available (no fallback)")
        own = p.get("pc_models") if isinstance(p.get("pc_models"), list) else p.get("models")
        if model and not any(isinstance(m, dict) and m.get("name") in (model, f"{model}:latest") for m in own or []):
            return self._pinned_error(409, "pinned_pc_model_missing", n, "pinned PC does not have the requested model (no fallback)", model=model)
        with self.lock:
            if int(p.get("inflight") or 0) < 1:
                p["inflight"] = int(p.get("inflight") or 0) + 1
                return None
        return self._pinned_error(503, "pinned_pc_busy", n, "pinned PC busy (no fallback)", retry_after="3")

    @staticmethod
    def _legacy_gpu_test(worker: dict, body: dict, name: str) -> dict:
        """The reply of a PC agent from before fleet_diagnostic ({"pc", "gpu", "ollama_ok", "inference": {...}}, the
        cafe's NAS agent and the panel's exact-PC test) in the hub's diagnostic shape. Identity is the agent's own
        name, which must be the enrolled name the controller dialled."""
        inf = worker.get("inference") if isinstance(worker.get("inference"), dict) else {}
        same = str(worker.get("pc") or "").lower() == str(name).lower()
        gpus = worker.get("gpu") if isinstance(worker.get("gpu"), list) else []
        out = {"actual": {"device": body.get("device") if same else None, "host": worker.get("pc"),
                          "gpu": (gpus[0].get("name") if gpus and isinstance(gpus[0], dict) else None),
                          "confirmed": bool(same and worker.get("ollama_ok")), "confirmation": "worker-reported" if same else "none",
                          "model": inf.get("model"), "digest": None},
               "ok": bool(inf.get("ok")), "response": inf.get("prefix"), "eval_count": inf.get("eval_count"),
               "tokens_per_s": inf.get("tokens_per_s", inf.get("tok_s")), "legacy_agent": True}
        if not inf.get("ok"):
            out["error"] = {"code": "model_unavailable" if inf.get("error") == "model_not_in_store" else "worker_inference_failed",
                            "message": str(inf.get("error") or "inference not ok")[:200]}
        return out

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
        ip, port = self._pc_addr(n, p)
        if not ip:
            return finish("controller_unreachable", "Worker address is not known yet")
        conn = http.client.HTTPConnection(ip, port, timeout=timeout_s(body.get("timeout_s")))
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
            if isinstance(worker, dict) and not worker.get("actual") and "pc" in worker and isinstance(worker.get("inference"), dict):
                worker = self._legacy_gpu_test(worker, body, n)      # agent older than fleet_diagnostic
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
            return finish("controller_unreachable", f"{ip}:{port}: {type(exc).__name__}: {exc}")
        finally:
            if not manual:
                with self.lock:
                    self.conns.get(n, set()).discard(conn)
            conn.close()

    # ---- node bundle ----
    def _node_base(self) -> dict:
        here = os.path.dirname(os.path.abspath(__file__))
        node, files = node_files_hash(here, NODE_FILES)
        enroll, _ = node_files_hash(here, ["fleet-pkg/windows/enroll.ps1"])
        return {"node": node, "files": files, "enroll": enroll}

    def node_version(self, pc: str | None = None) -> dict:
        """What a running PC agent compares against (every 6 h): its own files' hash, the enroll script's, and the
        sha256 of each runtime asset the PCs unpack (python-embed.zip, ollama-windows-amd64.zip). `pc` is the
        asking PC's site name: the canary PC is offered a candidate build, every other PC (and no `pc`) the stable one."""
        base = self._node_base()
        self._nv_cache = (time.monotonic(), base)
        self._sha_cache = None
        return {**base, "assets": self.offered_assets(pc)}

    def node_version_cached(self, pc: str | None = None, max_age: float = 30.0) -> dict:
        """node_version() for the views (pc_list runs every couple of seconds): file hashes recomputed at most every max_age s."""
        c = getattr(self, "_nv_cache", None)
        if not (c and time.monotonic() - c[0] < max_age):
            try:
                c = (time.monotonic(), self._node_base())
                self._nv_cache = c
            except Exception:
                if not c:
                    return {}
        try:
            return {**c[1], "assets": self.offered_assets(pc, cached=True)}
        except Exception:
            return dict(c[1])

    def up_to_date(self, p: dict, name: str | None = None):
        """True when the PC runs the current node bundle AND the runtime assets offered to it; None when unknown
        (offline, or an older agent that does not report its hash)."""
        if not p or not self.online(p) or not p.get("agent_hash"):
            return None
        nv = self.node_version_cached(name)
        if not nv.get("node"):
            return None
        if p["agent_hash"] != nv["node"]:
            return False
        mine = p.get("asset_sha") or {}
        return all(mine.get(n) == sha for n, sha in (nv.get("assets") or {}).items())

    # ---- asset rollout (canary) ----
    def _rollout_lock(self):
        return self.__dict__.setdefault("_rollout_lk", threading.RLock())

    def _rollout_path(self) -> str:
        return os.path.join(self.assets, ".asset-rollout.json")

    def _rollout_load(self) -> dict:
        d = self.__dict__.get("_rollout")
        if d is None:
            try:
                d = json.load(open(self._rollout_path()))
                d = d if isinstance(d, dict) else {}
            except (OSError, ValueError):
                d = {}
            d = {k: v for k, v in d.items() if k in PC_ASSETS and isinstance(v, dict)}
            self._rollout = d
        return d

    def _rollout_save(self) -> None:
        self._save_json(self._rollout_path(), self._rollout_load())
        self._sha_cache = None

    def _rollout_entry(self, fnm: str) -> dict:
        """The asset's rollout record; created from the file that is there now (it is the stable build)."""
        d = self._rollout_load()
        r = d.get(fnm)
        if r is None:
            dest = os.path.join(self.assets, fnm)
            cur = _read_sha(dest + ".sha256")
            try:
                tag = (json.load(open(dest + ".meta.json")) or {}).get("tag")
            except (OSError, ValueError, AttributeError):
                tag = None
            r = {"stable": {"sha": cur, "tag": tag} if cur else None, "candidate": None, "state": "promoted", "since": time.time(), "bad": []}
            d[fnm] = r
        return r

    def _current_shas(self, cached: bool = False) -> dict:
        c = self.__dict__.get("_sha_cache")
        if cached and c and time.monotonic() - c[0] < 30:
            return c[1]
        out = {}
        for n in PC_ASSETS:
            sha = _read_sha(os.path.join(self.assets, n + ".sha256"))
            if sha:
                out[n] = sha
        self._sha_cache = (time.monotonic(), out)
        return out

    def offered_assets(self, pc: str | None = None, cached: bool = False) -> dict:
        """{asset: sha256} this PC should run: the candidate for the canary while a rollout is on, else the stable
        build; assets without a rollout record (or a recorded stable sha) report the cached file's sha."""
        cur = self._current_shas(cached)
        with self._rollout_lock():
            d = self._rollout_load()
            out = {}
            for n in PC_ASSETS:
                r = d.get(n) or {}
                cand, stable = (r.get("candidate") or {}).get("sha"), (r.get("stable") or {}).get("sha")
                if r.get("state") == "canary" and cand and pc and r.get("canary") and pc_key(pc) == pc_key(r["canary"]):
                    out[n] = cand
                elif stable:
                    out[n] = stable
                elif n in cur:
                    out[n] = cur[n]
            return out

    def asset_file(self, fnm: str, sha: str | None = None):
        """Path of the cached file for `fnm`: the one with that sha256 (current or .prev), or with no sha the build
        offered to PCs by default (stable). None when there is no such file."""
        dest = os.path.join(self.assets, os.path.basename(fnm))
        if sha is not None:
            want = str(sha).lower()
            if not SHA_RE.fullmatch(want):
                return None
        else:
            want = self.offered_assets(None).get(fnm) if fnm in PC_ASSETS else None
            if not want:
                return dest if os.path.isfile(dest) else None
        for path in (dest, dest + ".prev"):
            if os.path.isfile(path) and _read_sha(path + ".sha256") == want:
                return path
        return None if sha is not None else (dest if os.path.isfile(dest) else None)

    def pick_canary(self):
        """Auto canary: online, approved, with a GPU, running an agent that reports what it runs; smallest VRAM class
        (whole GB) first, then name."""
        try:
            nodes = self.fst._read().get("nodes", {})
        except Exception:
            nodes = {}
        best = None
        for n, p in list(self.pcs.items()):
            v = nodes.get(n) or {}
            vram = float(p.get("vram_gb") or 0)
            if v.get("role") != "pc" or v.get("status") != "approved" or not self.online(p) or vram <= 0 or not p.get("gpus") or not p.get("agent_hash"):
                continue
            k = (round(vram), n)
            if best is None or k < best:
                best = k
        return best[1] if best else None

    def _canary_for(self, r: dict):
        fixed = self.setting("asset_canary")
        if isinstance(fixed, str) and fixed.strip():
            k = pc_key(fixed)
            return next((n for n in list(self.pcs) if pc_key(n) == k), fixed.strip())
        if r.get("taken_at") and r.get("canary"):
            return r["canary"]
        return self.pick_canary() or r.get("canary")

    def _rollout_installed(self, fnm: str, sha: str, tag, prev_ok: bool) -> None:
        """A new file was installed. Same sha as stable, no stable build, or no stable file kept: it is stable.
        Otherwise it becomes the candidate (a pending candidate is replaced; the stable file stays as .prev)."""
        with self._rollout_lock():
            r = self._rollout_entry(fnm)
            st = (r.get("stable") or {}).get("sha")
            now = time.time()
            if not st or st == sha or not prev_ok:
                r.update(stable={"sha": sha, "tag": tag}, candidate=None, state="promoted", since=now)
            else:
                r.update(candidate={"sha": sha, "tag": tag, "since": now}, state="canary", since=now, taken_at=None,
                         healthy_since=None, unhealthy_since=None, canary_seen_at=now)
                r["canary"] = self._canary_for(r)
                log.info("asset %s: candidate %s on canary %s (stable %s)", fnm, sha[:12], r["canary"], st[:12])
            self._rollout_save()

    def is_bad(self, fnm: str, sha=None, tag=None) -> bool:
        with self._rollout_lock():
            bad = (self._rollout_load().get(fnm) or {}).get("bad") or []
        return any(isinstance(b, dict) and ((sha and b.get("sha") == sha) or (not sha and tag and b.get("tag") == tag)) for b in bad)

    def _restore_stable(self, fnm: str, stable: dict) -> None:
        """Put the stable build (.prev) back as the current file, so nothing serves the rejected candidate."""
        import shutil
        dest = os.path.join(self.assets, fnm)
        prev = dest + ".prev"
        if not (os.path.isfile(prev) and _read_sha(prev + ".sha256") == stable.get("sha")):
            return
        tmp = dest + ".restore.tmp"
        if os.path.exists(tmp):
            os.remove(tmp)
        try:
            os.link(prev, tmp)
        except OSError:
            shutil.copyfile(prev, tmp)
        with open(dest + ".sha256.tmp", "w") as fh:
            fh.write(stable["sha"] + "\n")
        os.replace(tmp, dest)
        os.replace(dest + ".sha256.tmp", dest + ".sha256")
        try:
            meta = json.load(open(dest + ".meta.json"))
        except (OSError, ValueError):
            meta = {}
        self._save_json(dest + ".meta.json", {**(meta if isinstance(meta, dict) else {}), "tag": stable.get("tag"), "sha256": stable["sha"], "restored_at": time.time()})

    def rollout_tick(self, now: float | None = None) -> None:
        """Advance every canary rollout: promote after CANARY_HOLD_S healthy on the canary, reject after CANARY_HOLD_S
        unhealthy once it took the candidate; with no canary online nothing is promoted (others stay on stable)."""
        now = time.time() if now is None else now
        with self._rollout_lock():
            d = self._rollout_load()
            changed = False
            for fnm, r in d.items():
                cand = (r.get("candidate") or {}).get("sha")
                if r.get("state") != "canary" or not cand:
                    continue
                name = self._canary_for(r)
                if name != r.get("canary"):
                    r["canary"], changed = name, True
                p = self.pcs.get(name) if name else None
                online = bool(p) and self.online(p)
                if online:
                    r["canary_seen_at"], changed = now, True
                took = online and (p.get("asset_sha") or {}).get(fnm) == cand
                if took and not r.get("taken_at"):
                    r["taken_at"], changed = now, True
                healthy = took and bool(p.get("ollama_version")) and self.inventory_status(p) == "verified" and len(p.get("models") or []) >= 1
                unhealthy = took and (p.get("ollama_ok") is not True or p.get("model_inventory_status") == "unavailable"
                                      or self.inventory_status(p) == "unavailable")
                if healthy:
                    hs = r.get("healthy_since") or now
                    r.update(healthy_since=hs, unhealthy_since=None)
                    if now - hs >= CANARY_HOLD_S:
                        log.info("asset %s: candidate %s promoted (canary %s healthy)", fnm, cand[:12], name)
                        r.update(stable={"sha": cand, "tag": r["candidate"].get("tag")}, candidate=None, state="promoted", since=now, promoted_at=now)
                elif unhealthy:
                    us = r.get("unhealthy_since") or now
                    r.update(unhealthy_since=us, healthy_since=None)
                    if now - us >= CANARY_HOLD_S:
                        log.warning("asset %s: candidate %s rejected (canary %s unhealthy)", fnm, cand[:12], name)
                        r.setdefault("bad", []).append({"sha": cand, "tag": r["candidate"].get("tag"), "at": now})
                        r.update(candidate=None, state="rejected", since=now)
                        try:
                            self._restore_stable(fnm, r.get("stable") or {})
                        except OSError as e:
                            log.warning("asset %s: stable restore failed (stable still served by sha): %s", fnm, e)
                else:
                    r.update(healthy_since=None, unhealthy_since=None)
                changed = True
            if changed:
                self._rollout_save()

    def rollout_view(self, now: float | None = None) -> dict:
        """Rollout state per asset for the panel / hub (no secrets): stable + candidate (sha, tag), canary, state."""
        now = time.time() if now is None else now
        with self._rollout_lock():
            d = self._rollout_load()
            out = {}
            for fnm, r in d.items():
                seen = r.get("canary_seen_at") or (r.get("candidate") or {}).get("since")
                out[fnm] = {"state": r.get("state"), "stable": r.get("stable"), "candidate": r.get("candidate"),
                            "canary": r.get("canary") if r.get("state") == "canary" else None, "since": r.get("since"),
                            "taken_at": r.get("taken_at"), "healthy_since": r.get("healthy_since"), "unhealthy_since": r.get("unhealthy_since"),
                            "no_canary_24h": bool(r.get("state") == "canary" and seen and now - seen >= CANARY_STALL_S),
                            "bad": [{"sha": b.get("sha"), "tag": b.get("tag")} for b in r.get("bad") or [] if isinstance(b, dict)]}
            return out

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
              OLLAMA_ASSET: OLLAMA_LATEST_URL}
    OLLAMA_RELEASE_API = "https://api.github.com/repos/ollama/ollama/releases/latest"

    # ---- runtime assets (python embed pinned + self-healing, Ollama refreshed from GitHub at most every 6 h) ----
    @staticmethod
    def asset_refresh_s() -> float:
        """Seconds between Ollama release checks: FLEET_ASSET_REFRESH_S, never below 6 h."""
        try:
            v = float(os.environ.get("FLEET_ASSET_REFRESH_S", str(ASSET_REFRESH_MIN_S)))
        except ValueError:
            v = ASSET_REFRESH_MIN_S
        return max(ASSET_REFRESH_MIN_S, v)

    def _refresh_state_path(self) -> str:
        return os.path.join(self.assets, ".asset-refresh.json")

    def _refresh_state(self) -> dict:
        try:
            st = json.load(open(self._refresh_state_path()))
            return st if isinstance(st, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save_json(self, path: str, obj: dict) -> None:
        tmp = path + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(obj, fh)
        os.replace(tmp, path)

    def _latest_ollama_release(self) -> dict:
        """{tag, url, sha256 (None when GitHub publishes no digest), size} of ollama-windows-amd64.zip in releases/latest."""
        import urllib.request
        req = urllib.request.Request(self.OLLAMA_RELEASE_API, headers={"Accept": "application/vnd.github+json", "User-Agent": "openjev-fleet-site"})
        with urllib.request.urlopen(req, timeout=20) as r:
            rel = json.loads(r.read() or b"{}")
        tag = str(rel.get("tag_name") or "")
        for a in rel.get("assets") or []:
            if isinstance(a, dict) and a.get("name") == OLLAMA_ASSET:
                url = str(a.get("browser_download_url") or "")
                if not url.startswith("https://"):
                    break
                dg = str(a.get("digest") or "")
                sha = dg[7:].lower() if dg.lower().startswith("sha256:") else None
                return {"tag": tag, "url": url, "sha256": sha if sha and SHA_RE.fullmatch(sha) else None,
                        "size": a.get("size") if isinstance(a.get("size"), int) else None}
        raise OSError(f"release {tag or '?'} has no {OLLAMA_ASSET}")

    @staticmethod
    def _fetch_part(url: str, dest: str, want_sha: str | None = None) -> str:
        """Download url to dest.part; length check, re-read checksum from the share, and the published sha256 when
        given. Returns the sha256. The .part is removed on any failure."""
        import hashlib
        import urllib.request
        part = dest + ".part"
        try:
            h, n = hashlib.sha256(), 0
            req = urllib.request.Request(url, headers={"User-Agent": "openjev-fleet-site"})
            with urllib.request.urlopen(req, timeout=120) as r, open(part, "wb") as out:
                want = int(r.headers.get("Content-Length") or 0)
                for c in iter(lambda: r.read(1 << 20), b""):
                    h.update(c); out.write(c); n += len(c)
                out.flush(); os.fsync(out.fileno())
            if want and n != want:
                raise OSError(f"short download {n}/{want}")
            if _sha_file(part) != h.hexdigest():   # re-read from the share: what was written is what was downloaded
                raise OSError("checksum mismatch after writing to the cache")
            if want_sha and h.hexdigest() != want_sha:
                raise OSError("sha256 differs from the published digest")
            return h.hexdigest()
        except BaseException:
            try:
                os.remove(part)
            except OSError:
                pass
            raise

    def _install_asset(self, dest: str, sha: str, meta: dict, keep_prev: bool) -> None:
        """dest.part -> dest. The previous file stays as dest.prev (one rollback copy); dest is never missing when
        the share supports hard links. Writes dest.sha256 and dest.meta.json."""
        part = dest + ".part"
        fnm = os.path.basename(dest)
        stable = None
        if fnm in PC_ASSETS:
            with self._rollout_lock():
                stable = ((self._rollout_entry(fnm).get("stable") or {}).get("sha"))
        # a pending candidate is never rotated into .prev: .prev keeps the stable build the other PCs run
        if keep_prev and os.path.isfile(dest) and (not stable or _read_sha(dest + ".sha256") == stable):
            try:
                if os.path.exists(dest + ".prev.tmp"):
                    os.remove(dest + ".prev.tmp")
                os.link(dest, dest + ".prev.tmp")
                os.replace(dest + ".prev.tmp", dest + ".prev")
            except OSError:
                os.replace(dest, dest + ".prev")      # no hard links on this share: a short gap, PCs retry their fetch
            old = _read_sha(dest + ".sha256")
            if old:
                with open(dest + ".prev.sha256", "w") as fh:
                    fh.write(old + "\n")
        with open(dest + ".sha256.tmp", "w") as fh:
            fh.write(sha + "\n")
        os.replace(part, dest)
        os.replace(dest + ".sha256.tmp", dest + ".sha256")
        self._save_json(dest + ".meta.json", {**meta, "sha256": sha, "fetched_at": time.time()})
        self._sha_cache = None
        if fnm in PC_ASSETS:
            prev_ok = bool(stable) and os.path.isfile(dest + ".prev") and _read_sha(dest + ".prev.sha256") == stable
            self._rollout_installed(fnm, sha, meta.get("tag"), prev_ok)

    def _provision_pinned(self, fnm: str, dest: str, url: str, base: str) -> str:
        """Fixed-URL asset: download when missing; re-download when the file fails its .sha256 (self-heal); a legacy
        file without .sha256 is checked (zip assets) and recorded. Failure keeps whatever is there."""
        import shutil
        healing = upgrade = False
        if os.path.isfile(dest):
            rec = _read_sha(dest + ".sha256")
            if rec is None:
                if fnm not in ASSET_EXE or _zip_has(dest, ASSET_EXE[fnm], full=False):
                    with open(dest + ".sha256", "w") as fh:
                        fh.write(_sha_file(dest) + "\n")
                    return "ready"
                healing = True
            elif _sha_file(dest) == rec:
                try:
                    murl = (json.load(open(dest + ".meta.json")) or {}).get("url")
                except (OSError, ValueError, AttributeError):
                    murl = None
                if murl == url:
                    return "ready"
                if not murl:                       # cached before meta files existed: assume it came from this URL
                    self._save_json(dest + ".meta.json", {"url": url, "sha256": rec, "fetched_at": time.time()})
                    return "ready"
                upgrade = True                     # the pinned URL changed in code: new build, rolled out by canary
            else:
                healing = True
            if healing:
                log.warning("asset %s fails its check: re-downloading", fnm)
        if shutil.disk_usage(base).free < 4 * 1024 ** 3:
            return "skipped: <4 GB free on the VM" + (" cache" if self.cache_dir else "")
        self.prov_status[fnm] = "re-downloading (failed check)" if healing else "downloading"
        sha = self._retry(lambda: self._fetch_part(url, dest))
        if fnm in ASSET_EXE and not _zip_has(dest + ".part", ASSET_EXE[fnm]):
            os.remove(dest + ".part")
            raise OSError(f"download is not a valid zip with {ASSET_EXE[fnm]}")
        if self.is_bad(fnm, sha):
            os.remove(dest + ".part")
            return "ready (new build was rejected by the canary)"
        self._install_asset(dest, sha, {"url": url}, keep_prev=upgrade)
        return "ready"

    def _provision_ollama(self, dest: str, base: str) -> str:
        """Ollama for the PCs: at most every asset_refresh_s() (timestamp persisted on the share) ask GitHub for
        releases/latest; a new build is downloaded, checked (published digest or re-read checksum, valid zip with
        ollama.exe) and swapped in, the old one kept as .prev. A missing file is fetched at once. Any failure keeps
        the current file."""
        import shutil
        have = os.path.isfile(dest)
        cur = _read_sha(dest + ".sha256") if have else None
        if have and cur is None:                       # cached before .sha256 existed: record it once
            if _zip_has(dest, "ollama.exe", full=False):
                cur = _sha_file(dest)
                with open(dest + ".sha256", "w") as fh:
                    fh.write(cur + "\n")
        st = self._refresh_state()
        ent = st.get(OLLAMA_ASSET) if isinstance(st.get(OLLAMA_ASSET), dict) else {}
        now = time.time()
        try:
            last = float(ent.get("checked_at") or 0)
        except (TypeError, ValueError):
            last = 0.0
        if have and 0 <= now - last < self.asset_refresh_s():
            return "ready"
        ent = {**ent, "checked_at": now}
        st[OLLAMA_ASSET] = ent
        self._save_json(self._refresh_state_path(), st)     # before the network: the cadence holds even when it fails
        try:
            meta = json.load(open(dest + ".meta.json")) if have else {}
        except (OSError, ValueError):
            meta = {}
        try:
            rel = self._latest_ollama_release()
        except Exception as e:
            if have:
                ent["error"] = f"release check: {str(e)[:100]}"
                self._save_json(self._refresh_state_path(), st)
                return "ready"
            rel = {"tag": "", "url": OLLAMA_LATEST_URL, "sha256": None, "size": None}
        if have and self.is_bad(OLLAMA_ASSET, rel["sha256"], rel["tag"]):
            ent.pop("error", None)
            self._save_json(self._refresh_state_path(), st)
            return f"ready (latest {rel['tag'] or 'build'} was rejected by the canary)"
        if have and cur:
            if rel["sha256"] and rel["sha256"] == cur or not rel["sha256"] and rel["tag"] and meta.get("tag") == rel["tag"]:
                if meta.get("tag") != rel["tag"] and rel["tag"]:
                    self._save_json(dest + ".meta.json", {**meta, "tag": rel["tag"], "sha256": cur})
                ent.pop("error", None)
                self._save_json(self._refresh_state_path(), st)
                return "ready"
        need = max(4 * 1024 ** 3, int(rel.get("size") or 0) + 1024 ** 3)
        if shutil.disk_usage(base).free < need:
            return ("ready (update skipped: <4 GB free)" if have else "skipped: <4 GB free on the VM" + (" cache" if self.cache_dir else ""))
        self.prov_status[OLLAMA_ASSET] = "downloading" + (f" {rel['tag']}" if rel["tag"] else "")
        try:
            sha = self._retry(lambda: self._fetch_part(rel["url"], dest, rel["sha256"]))
            if have and self.is_bad(OLLAMA_ASSET, sha):
                os.remove(dest + ".part")
                return f"ready (latest {rel['tag'] or 'build'} was rejected by the canary)"
            if have and sha == cur:                    # same build (no digest published): just remember the tag
                os.remove(dest + ".part")
                self._save_json(dest + ".meta.json", {**meta, "tag": rel["tag"], "sha256": cur})
            else:
                if not _zip_has(dest + ".part", "ollama.exe"):
                    os.remove(dest + ".part")
                    raise OSError("download is not a valid zip with ollama.exe")
                self._install_asset(dest, sha, {"tag": rel["tag"], "url": rel["url"]}, keep_prev=have)
                log.info("ollama asset updated to %s (%s)", rel["tag"] or "latest", sha[:12])
            ent.pop("error", None)
        except Exception as e:
            ent["error"] = str(e)[:120]
            self._save_json(self._refresh_state_path(), st)
            if have:
                return f"ready (update failed: {str(e)[:80]})"
            raise
        self._save_json(self._refresh_state_path(), st)
        return "ready"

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
        """Cache the PC runtime assets and the models the PCs need. The 10-min loop and the panel's re-run never overlap."""
        lock = self.__dict__.setdefault("_prov_lock", threading.Lock())
        if not lock.acquire(blocking=False):
            return
        try:
            self._provision_locked()
        finally:
            lock.release()

    def _provision_locked(self):
        import shutil
        try:
            self.rollout_tick()
        except Exception as e:
            log.warning("asset rollout: %s", e)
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
            try:
                if fnm == OLLAMA_ASSET and url == OLLAMA_LATEST_URL:
                    self.prov_status[fnm] = self._provision_ollama(dest, base)
                else:
                    self.prov_status[fnm] = self._provision_pinned(fnm, dest, url, base)
            except Exception as e:     # any failure keeps the asset that is there
                self.prov_status[fnm] = ("ready (kept: " + str(e)[:80] + ")") if os.path.isfile(dest) else f"error: {str(e)[:100]}"
                log.warning("asset %s: %s", fnm, e)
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
                    txt = txt.replace("__AGENT_ASSET__", site.LEGACY_NAS_AGENT_ASSET if site.setting("legacy_nas_agent") is True else "")
                except OSError:
                    return self._json(404, {"error": "enroll.ps1 not packaged"})
                return self._send(200, txt.encode(), "text/plain; charset=utf-8")
            if u.path == "/pc/node-version":
                pc = urllib.parse.parse_qs(u.query).get("pc", [""])[0][:64] or None
                return self._json(200, site.node_version(pc))
            if u.path == "/pc/node.zip":
                return self._send(200, site.node_bundle(), "application/zip")
            if u.path.startswith("/pc/assets/"):
                fnm = os.path.basename(u.path)
                if fnm in PC_ASSETS:
                    # ?sha=<hex>: exactly that build (current or .prev); none: the stable build every PC runs by default
                    sha = urllib.parse.parse_qs(u.query).get("sha", [None])[0]
                    fpth = site.asset_file(fnm, sha)
                    if not fpth:
                        return self._json(404, {"error": "no cached asset with that sha256" if sha else "asset not cached yet"})
                    return self._file(fpth)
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


def make_relay_gate_handler(site):
    class G(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _send(self, code, obj):
            b = json.dumps(obj).encode()
            self.send_response(code); self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)

        def do_POST(self):
            if self.client_address[0] not in ("127.0.0.1", "::1"):
                return self._send(403, {"error": "loopback only"})
            try:
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
            except ValueError:
                return self._send(400, {"error": "bad json"})
            if not isinstance(body, dict):
                return self._send(400, {"error": "bad json"})
            if self.path == "/relay/acquire" and isinstance(body.get("pc"), str):
                return self._send(*site.relay_acquire(body["pc"]))
            if self.path == "/relay/release" and isinstance(body.get("lease"), str):
                return self._send(*site.relay_release(body["lease"]))
            self._send(404, {"error": "not found"})
    return G


def serve_relay_gate(site: Site, port: int = 8096):
    srv = ThreadingHTTPServer(("127.0.0.1", port), make_relay_gate_handler(site))
    threading.Thread(target=srv.serve_forever, daemon=True, name="relay-gate").start()
    return srv


def serve_lan(site: Site, port: int = 8097, host: str = "0.0.0.0"):
    srv = ThreadingHTTPServer((host, port), make_lan_handler(site))
    threading.Thread(target=srv.serve_forever, daemon=True, name="lan").start()
    return srv
