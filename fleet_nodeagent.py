"""Windows (or Linux) PC node agent - stdlib only. Everything here is rebuilt on every boot (the PCs revert their
drives on reboot): enroll with the site VM, serve a locked-down proxy in front of local Ollama, report state,
copy the model files from the VM's LAN cache (smallest first, throttled, paused while a customer is active),
obey signed-by-the-VM jobs, and give the GPU back to humans (15 min yield).
"""
from __future__ import annotations

import http.client
import json
import os
import socket
import select
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import fleet_models as fm
import fleet_platform as fp
import fleet_vramfit as vf

# Must list the same files as fleet_site.NODE_FILES (the agent's own hash when the VM has not told it the list yet).
NODE_FILES = ("fleet_idle.py", "fleet_nodeagent.py", "fleet_vramfit.py", "fleet_diagnostic.py", "fleet_models.py", "fleet_platform.py", "user_gpu.py", "fleet_client.py", "fleet_sign.py", "VERSION")
# Runtime zips enroll.ps1 unpacks into <work root>\<folder>; it records the zip's sha256 in <folder>\.asset-sha256.
ASSET_DIRS = {"python-embed.zip": "python", "ollama-windows-amd64.zip": "ollama"}
BLOCKED = ("/api/pull", "/api/push", "/api/create", "/api/delete", "/api/copy", "/api/blobs")
VERSION = "node-2"
WARM_IDLE_S = 600.0          # another model served: re-warm the group default only after this long without requests
KV_BYTES_PER_TOKEN = 131072  # same fit as the site router (fleet_site.Site._need_gb)
TRACKED = ("/api/chat", "/api/generate", "/api/embed", "/api/embeddings", "/v1/chat/completions", "/v1/completions", "/v1/embeddings")


def is_embedding(model) -> bool:
    m = str(model or "").lower()
    return any(k in m for k in ("embed", "bge-", "bge:", "bge", "minilm", "e5-"))


def need_gb(size_bytes: float, num_ctx: int) -> float:
    return (size_bytes / 1e9) * 1.1 + 0.5 + int(num_ctx) * KV_BYTES_PER_TOKEN / 1073741824


def files_hash(base: str, files) -> str:
    """Must equal fleet_site.node_files_hash: sha256 over name + sha256(bytes) of the files present."""
    import hashlib
    h = hashlib.sha256()
    for f in files:
        try:
            with open(os.path.join(base, f), "rb") as fh:
                data = fh.read()
        except OSError:
            continue
        h.update(f.encode() + b"\0" + hashlib.sha256(data).hexdigest().encode() + b"\n")
    return h.hexdigest()


def _hex64(v) -> str:
    v = str(v or "").strip().lower()
    return v if len(v) == 64 and all(c in "0123456789abcdef" for c in v) else ""


def same_model(a, b) -> bool:
    a, b = str(a or ""), str(b or "")
    return a == b or a == b + ":latest" or b == a + ":latest"


def _request_max_s() -> float:
    """Socket timeout for one relayed inference request (FLEET_REQUEST_MAX_S, default 1 h, as on the hub)."""
    try:
        return max(1.0, float(os.environ.get("FLEET_REQUEST_MAX_S", "3600")))
    except ValueError:
        return 3600.0


def log(m):
    print(f"nodeagent: {m}", file=sys.stderr, flush=True)


def _smi_exe() -> str:
    exe = "nvidia-smi"
    if fp.IS_WIN:
        for p in (r"C:\Windows\System32\nvidia-smi.exe", r"C:\Program Files\NVIDIA Corporation\NVSMI\nvidia-smi.exe"):
            if os.path.exists(p):
                exe = p
                break
    return exe


def parse_compute_apps(text: str) -> list:
    """nvidia-smi --query-compute-apps=pid,process_name,used_memory (csv,noheader,nounits) -> [{pid, name, used_mb}].
    name is the executable's base name only (no user paths); used_mb is None where the driver says [N/A] (WDDM)."""
    out = []
    for row in (text or "").strip().splitlines():
        p = [x.strip() for x in row.split(",")]
        if len(p) < 3:
            continue
        try:
            pid = int(p[0])
        except ValueError:
            continue
        name = ",".join(p[1:-1]).replace("\\", "/").rsplit("/", 1)[-1][:60]
        try:
            used = float(p[-1])
        except ValueError:
            used = None
        out.append({"pid": pid, "name": name, "used_mb": used})
    return out[:32]


def smi_compute_procs() -> list:
    """Per-process GPU memory (admission counts idle Ollama runners as reclaimable on MAX_LOADED_MODELS=1 PCs)."""
    try:
        o = subprocess.run([_smi_exe(), "--query-compute-apps=pid,process_name,used_memory", "--format=csv,noheader,nounits"],
                           capture_output=True, text=True, timeout=10).stdout
    except Exception:
        return []
    return parse_compute_apps(o)


def max_loaded_models(cfg: dict | None = None):
    """OLLAMA_MAX_LOADED_MODELS the PC's Ollama runs with (enroll.ps1 sets it in the env both are started from)."""
    raw = os.environ.get("OLLAMA_MAX_LOADED_MODELS") or (cfg or {}).get("OLLAMA_MAX_LOADED_MODELS")
    try:
        n = int(str(raw).strip())
    except (TypeError, ValueError):
        return None
    return n if n >= 0 else None


def smi_gpus() -> list:
    exe = _smi_exe()
    try:
        o = subprocess.run([exe, "--query-gpu=index,name,utilization.gpu,memory.used,memory.total,temperature.gpu", "--format=csv,noheader,nounits"],
                           capture_output=True, text=True, timeout=10).stdout
    except Exception:
        return []
    g = []
    for row in o.strip().splitlines():
        p = [x.strip() for x in row.split(",")]
        try:
            g.append({"index": int(p[0]), "name": p[1], "utilization_pct": float(p[2]), "memory_used_mb": float(p[3]), "memory_total_mb": float(p[4]), "temperature_c": float(p[5])})
        except (ValueError, IndexError):
            pass
    return g


def uptime_s() -> float:
    try:
        if fp.IS_WIN:
            import ctypes
            return ctypes.windll.kernel32.GetTickCount64() / 1000.0
        return float(open("/proc/uptime").read().split()[0])
    except Exception:
        return 0.0


def jget(url, headers=None, timeout=8):
    return json.loads(urllib.request.urlopen(urllib.request.Request(url, headers=headers or {}), timeout=timeout).read() or b"{}")


def jpost(url, body, headers=None, timeout=15):
    h = {"Content-Type": "application/json", **(headers or {})}
    return json.loads(urllib.request.urlopen(urllib.request.Request(url, data=json.dumps(body).encode(), headers=h, method="POST"), timeout=timeout).read() or b"{}")


class Agent:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.site = cfg["FLEET_SITE_URL"].rstrip("/")
        self.work = cfg.get("FLEET_NODE_DIR") or os.path.join(os.environ.get("TEMP", "/tmp"), "openjev-node")
        self.store = cfg.get("OLLAMA_MODELS") or os.path.join(self.work, "models")
        self.nas_mode = bool(cfg.get("FLEET_NAS_MODELS"))
        self.ollama = cfg.get("OLLAMA_URL", "http://127.0.0.1:11435").rstrip("/")
        self.port = int(cfg.get("FLEET_SERVE_PORT", "11434"))
        self.allow = {x for x in (cfg.get("FLEET_ALLOW_FROM", "") or "").split(",") if x} | {"127.0.0.1", "::1"}
        self.token = ""
        # optional second key the cafe's NAS build accepted (FLEET_API_KEY in node.env), sent as X-Fleet-Token or Bearer
        self.api_key = str((cfg or {}).get("FLEET_API_KEY") or "").strip() if isinstance(cfg, dict) else ""
        self.config: dict = {"models": [], "ctx": 8192}
        self.yielded = False
        self.yield_reason = None
        self.approved = False
        self.gizmo_yield = False            # site says: not eligible (Gizmo session / unlocked / unknown / settling)
        self.inflight: set = set()
        self.infer_active = 0               # inference requests in the proxy right now: one per PC, a second one is refused
        self.inflight_lock = threading.Lock()
        self.stop = threading.Event()
        self.kbps = int(cfg.get("FLEET_COPY_KBPS", "0") or 0)    # 0 = unlimited; set on the VM via config for slow LANs
        self.booted = time.time()
        self.first_model_at = None
        self.removed = False
        self.last_request = 0.0              # last proxied inference request (any model), start or end
        self.eligible_at = 0.0               # last site sync that said "free" (no session, not maintenance)
        self.warm_status: dict = {}           # what the dashboard shows: assigned / model / state / reason
        self.node_version: dict = {}
        self.update_pending = False
        os.makedirs(self.work, exist_ok=True)
        self.ystate = None
        try:
            import user_gpu
            self.ystate = user_gpu.YieldState({"force_file": os.path.join(self.work, "force-yield"), "forced_only": True, **({"minutes": float(cfg["YIELD_MINUTES"])} if "YIELD_MINUTES" in cfg else {})})
        except Exception as e:
            log(f"yield disabled: {e}")

    # ---- site API ----

    def token_ok(self, headers) -> bool:
        """X-Fleet-Token, or Authorization: Bearer, must equal the enrolled token or the optional FLEET_API_KEY."""
        import hmac
        tok = (headers.get("X-Fleet-Token") or "").strip()
        if not tok:
            authz = headers.get("Authorization") or ""
            if authz.lower().startswith("bearer "):
                tok = authz[7:].strip()
        if not tok:
            return False
        token, api_key = getattr(self, "token", "") or "", getattr(self, "api_key", "") or ""
        return bool((token and hmac.compare_digest(tok, token)) or (api_key and hmac.compare_digest(tok, api_key)))
    def enroll(self):
        mac = "%012x" % uuid.getnode()
        body = {"hostname": socket.gethostname(), "mac": mac, "user": os.environ.get("FLEET_FAKE_USER") or os.environ.get("USERNAME") or os.environ.get("USER"),
                "os": sys.platform, "gpus": json.loads(self.cfg.get("FLEET_FAKE_GPUS", "[]")) or smi_gpus(), "serve_port": self.port, "persistent": False, "agent_version": VERSION}
        r = jpost(self.site + "/site/enroll", body)
        self.token, self.config, self.name = r["token"], r.get("config") or self.config, r["name"]
        self.node_id = r.get("node_id") or mac
        self.approved = r["status"] == "approved"
        return r

    def auth(self):
        return {"Authorization": f"Bearer {self.token}"}

    def status(self) -> dict:
        collected_at, collected_mono, inventory_error = None, None, None
        try:
            # NAS model store: listing can take well over 8 s while a model loads over the network
            tags = jget(self.ollama + "/api/tags", timeout=float(self.cfg.get("FLEET_TAGS_TIMEOUT_S", "20")))["models"]
            if not isinstance(tags, list) or any(not isinstance(m, dict) or not isinstance(m.get("name"), str) or not m["name"] for m in tags):
                raise ValueError("Invalid Ollama model inventory")
            collected_at = time.time()
            collected_mono = time.monotonic()
            ok = True
            self._last_inventory = (tags, collected_at, collected_mono)
        except Exception as exc:
            tags, ok = [], False
            inventory_error = "Ollama /api/tags failed: " + type(exc).__name__
        try:
            loaded = jget(self.ollama + "/api/ps").get("models", [])
            alive = True
        except Exception:
            loaded, alive = [], False
        last = getattr(self, "_last_inventory", None)
        if not ok and alive and last and time.monotonic() - last[2] <= float(self.cfg.get("FLEET_TAGS_GRACE_S", "300")):
            # Ollama answers but the listing timed out: keep the last good list, with its real age
            tags, collected_at, collected_mono = last
            ok = True
        local = [{"name": m["name"], "size": m.get("size"), "digest": m.get("digest")} for m in tags]
        gpus = json.loads(self.cfg.get("FLEET_FAKE_GPUS", "[]")) or smi_gpus()
        procs = json.loads(self.cfg["FLEET_FAKE_GPU_PROCS"]) if self.cfg.get("FLEET_FAKE_GPU_PROCS") else (smi_compute_procs() if gpus else [])
        return {"models": local, "model_inventory_source": "own_ollama", "model_inventory_status": "verified" if ok else "unavailable",
                "model_inventory_at": collected_at, "model_inventory_age_s": time.monotonic() - collected_mono if collected_mono is not None else None, "model_inventory_error": inventory_error,
                "loaded": loaded, "gpus": gpus, "gpu_procs": procs, "max_loaded_models": max_loaded_models(self.cfg), "yielded": self.yielded,
                "yield_reason": self.yield_reason, "yield_until": getattr(self, "yield_until", None), "version": VERSION, "uptime_s": uptime_s(), "ollama_ok": ok, "user": os.environ.get("USERNAME") or os.environ.get("USER"),
                "warm": dict(getattr(self, "warm_status", {}) or {}), "node_version": dict(getattr(self, "node_version", {}) or {}),
                "nas_mode": bool(getattr(self, "nas_mode", False)),
                **self.build_fields(alive)}

    def build_fields(self, alive: bool = True) -> dict:
        """agent_hash / ollama_version / asset_sha for the panel; never breaks the status sync."""
        out = {}
        for key, fn_ in (("agent_hash", self.agent_hash), ("ollama_version", lambda: self.ollama_version(alive)), ("asset_sha", self.local_asset_sha),
                         ("models_path", self.models_path)):
            try:
                out[key] = fn_()
            except Exception:
                out[key] = None
        return out

    # ---- what this PC runs (shown on the panel; compared with /pc/node-version) ----
    def agent_hash(self) -> str:
        """The agent's own files hash, as check_version computes it (the VM's file list once known)."""
        files = tuple((getattr(self, "node_version", {}) or {}).get("files") or ()) or NODE_FILES
        c = getattr(self, "_agent_hash", None)
        if c and c[0] == files:
            return c[1]
        h = files_hash(os.path.dirname(os.path.abspath(__file__)), files)
        self._agent_hash = (files, h)
        return h

    def ollama_version(self, alive: bool = True):
        """GET /api/version of the local Ollama (2 s timeout), cached 10 min (1 min after a failure)."""
        c = getattr(self, "_ollama_ver", None)
        now = time.monotonic()
        if c and now < c[1]:
            return c[0]
        ver = c[0] if c else None
        if alive:
            try:
                v = jget(self.ollama + "/api/version", timeout=2).get("version")
                if isinstance(v, str) and v:
                    self._ollama_ver = (v[:40], now + 600)
                    return v[:40]
            except Exception:
                pass
        self._ollama_ver = (ver, now + 60)
        return ver

    def models_path(self):
        """The OLLAMA_MODELS this PC's Ollama runs with (node.env: FLEET_NAS_MODELS when on the NAS profile store)."""
        cfg = getattr(self, "cfg", None) or {}
        return str(cfg.get("FLEET_NAS_MODELS") or cfg.get("OLLAMA_MODELS") or "")[:160] or None

    def work_root(self) -> str:
        """C:\\ProgramData\\OpenJevFleet: the parent of the node folder (FLEET_WORK_ROOT overrides)."""
        cfg = getattr(self, "cfg", None) or {}
        return cfg.get("FLEET_WORK_ROOT") or os.path.dirname(os.path.abspath(self.work))

    def local_asset_sha(self) -> dict:
        """{asset zip: sha256} enroll.ps1 recorded after unpacking it; unreadable / malformed entries are left out."""
        out = {}
        for name, sub in ASSET_DIRS.items():
            try:
                with open(os.path.join(self.work_root(), sub, ".asset-sha256"), encoding="utf-8-sig") as fh:
                    sha = _hex64((fh.read().split() or [""])[0])
            except OSError:
                sha = ""
            if sha:
                out[name] = sha
        return out

    def _asset_tries_path(self) -> str:
        return os.path.join(self.work, "asset-update.json")

    def assets_changed(self, v: dict) -> list:
        """Asset zips the VM serves in a different build than this PC unpacked. A VM without "assets", an asset
        without a valid sha on either side, and an asset this PC already tried to update to that same sha within
        the last check interval (enroll could not fetch it) never count: no update loops."""
        site = v.get("assets") if isinstance(v, dict) else None
        if not isinstance(site, dict):
            return []
        mine = self.local_asset_sha()
        try:
            tried = json.load(open(self._asset_tries_path()))
            tried = tried if isinstance(tried, dict) else {}
        except (OSError, ValueError):
            tried = {}
        every = float(self.cfg.get("FLEET_VERSION_CHECK_S", "21600"))
        out = []
        for name in ASSET_DIRS:
            want, have = _hex64(site.get(name)), mine.get(name)
            if not want or not have or want == have:
                continue
            t = tried.get(name) if isinstance(tried.get(name), dict) else {}
            try:
                recent = t.get("sha") == want and 0 <= time.time() - float(t.get("at") or 0) < every
            except (TypeError, ValueError):
                recent = False
            if not recent:
                out.append(name)
        return out

    def _note_asset_tries(self, names: list, site_assets: dict) -> None:
        try:
            tried = json.load(open(self._asset_tries_path()))
            tried = tried if isinstance(tried, dict) else {}
        except (OSError, ValueError):
            tried = {}
        for n in names:
            tried[n] = {"sha": _hex64(site_assets.get(n)), "at": time.time()}
        try:
            with open(self._asset_tries_path(), "w") as fh:
                json.dump(tried, fh)
        except OSError as e:
            log(f"asset update note not written: {e}")

    def tick_yield(self):
        if not self.ystate:
            return
        ev = self.ystate.tick()
        st = self.ystate.status()
        self.yielded, self.yield_reason, self.yield_until = bool(st["yielded"]), st.get("yield_reason"), st.get("yield_until")
        if ev in ("yield", "extend"):
            log(f"yield: {self.yield_reason}")
            self.stop_work(self.yield_reason)

    def abort_inflight(self):
        """Cut every running proxied request now (the upstream socket closes, Ollama cancels the generation)."""
        with self.inflight_lock:
            conns = list(self.inflight)
        for c in conns:
            c.fleet_cancelled = True
            try:
                if c.sock:
                    c.sock.shutdown(2)
                c.close()
            except OSError:
                pass
        return len(conns)

    def stop_work(self, why):
        """Customer activity: abort in-flight AI work and unload the models right away."""
        n = self.abort_inflight()
        self.unload_all()
        log(f"stopped for customer ({why}); aborted {n} request(s), models unloaded")

    def unload_all(self):
        try:
            for m in jget(self.ollama + "/api/ps").get("models", []):
                jpost(self.ollama + "/api/generate", {"model": m.get("name"), "keep_alive": 0})
        except Exception as e:
            log(f"unload failed: {e}")

    # ---- model copy: smallest first, throttled, paused while a customer is active ----
    def pace(self, n):
        while (self.yielded or self.gizmo_yield) and not self.stop.is_set():
            time.sleep(2)
        if self.kbps:
            time.sleep(n / (self.kbps * 1024.0))

    def copier(self):
        if self.nas_mode:   # NAS-first: Ollama reads the shared store (FLEET_NAS_MODELS), nothing is copied to the PC
            log("nas models mode: serving from NFS store, copier disabled")
            while not self.stop.wait(60):
                pass
            return
        while not self.stop.is_set():
            want = list(self.config.get("models") or [])
            todo = [m for m in want if not fm.have(self.store, m)]
            for m in todo:
                if self.stop.is_set():
                    break
                try:
                    fm.pull_site(self.store, m, self.site, self.token, log, self.pace)
                    if self.first_model_at is None:
                        self.first_model_at = time.time() - self.booted
                        log(f"first model ready after {self.first_model_at:.1f}s")
                except Exception as e:
                    log(f"copy {m} failed: {e}")
                    time.sleep(10)
            self.stop.wait(15)

    def busy_for_customer(self) -> bool:
        """Customer on the PC, maintenance, or no fresh word from the site that the PC is free (fail closed)."""
        return bool(self.yielded or self.gizmo_yield or self.removed or time.time() - self.eligible_at > 30)

    def vram_gb(self) -> float:
        gpus = json.loads(self.cfg.get("FLEET_FAKE_GPUS", "[]")) or smi_gpus()
        procs = json.loads(self.cfg["FLEET_FAKE_GPU_PROCS"]) if self.cfg.get("FLEET_FAKE_GPU_PROCS") else (smi_compute_procs() if gpus else [])
        return max([float(g.get("memory_total_mb") or 0) for g in gpus] + [0.0]) / 1024.0

    def pick_warm(self, inventory: list, vram: float) -> tuple[str | None, str]:
        """The model to keep warm and why. Group default first (in order); if it does not fit this card (weights +
        KV at the forwarded ctx) or is not here yet, the next smaller model of the PC's own inventory that fits."""
        ctx = int(self.config.get("ctx", 8192))
        sizes = {m["name"]: float(m.get("size") or 0) for m in inventory if isinstance(m, dict) and m.get("name")}
        def size_of(name):
            return next((v for k, v in sizes.items() if same_model(k, name)), None)
        def fits(name):
            sz = size_of(name)
            if sz is None:
                return False
            if not vram:
                return is_embedding(name)          # no GPU (medianet5): embeddings on the CPU only
            return vram >= need_gb(sz, ctx)
        want = list(self.config.get("warm") or [])
        notes = []
        for m in want:
            if fits(m):
                return next(k for k in sizes if same_model(k, m)), "group default"
            sz = size_of(m)
            notes.append(f"{m} not in this PC's inventory yet" if sz is None else
                         (f"{m} needs a GPU" if not vram else f"{m} needs {need_gb(sz, ctx):.1f} GB at ctx {ctx}, card has {vram:.1f} GB"))
        if want:
            emb = all(is_embedding(m) for m in want)
            cap = max([size_of(m) or 0 for m in want] + [0])
            # default size unknown (not copied yet): only the models the VM assigned to this PC qualify
            pool = sizes if cap else {k: v for k, v in sizes.items() if any(same_model(k, x) for x in self.config.get("models") or [])}
            cands = sorted(((sz, k) for k, sz in pool.items() if is_embedding(k) == emb and (not cap or sz <= cap) and fits(k)), reverse=True)
            if cands:
                return cands[0][1], "fallback: " + "; ".join(notes)
            return None, "; ".join(notes) or "nothing fits"
        # PC not in any group: the old behaviour, smallest profile model present
        ms = [m for m in (self.config.get("models") or []) if size_of(m) is not None]
        return (next(k for k in sizes if same_model(k, ms[0])), "profile default") if ms else (None, "no profile model here yet")

    def _load(self, model: str) -> None:
        if is_embedding(model):
            jpost(self.ollama + "/api/embed", {"model": model, "input": "warm", "keep_alive": -1}, timeout=300)
        else:
            jpost(self.ollama + "/api/generate", {"model": model, "keep_alive": -1, "options": {"num_ctx": int(self.config.get("ctx", 8192))}}, timeout=300)

    def run_gpu_test(self, req=None):
        """Manual exact-PC diagnostic (authenticated, site-forwarded only).
        Bypasses yield/activity gating by design; normal scheduling untouched.
        Read-only wrt enrollment/models: loads one model for a tiny generate."""
        req = req if isinstance(req, dict) else {}
        out = {"pc": getattr(self, "name", "") or socket.gethostname(), "gpu": [], "ollama_ok": False,
               "nas_mode": bool(getattr(self, "nas_mode", False)), "store_exists": False, "manifests": -1,
               "models": [], "store_writable_access": None, "model_size_bytes": None,
               "operation": "generate", "capabilities": [], "inference": {"ok": False}}
        try:
            out["gpu"] = smi_gpus()
        except Exception:
            pass
        try:
            mp = os.path.join(self.store, "manifests")
            out["store_exists"] = os.path.isdir(self.store)
            out["store_writable_access"] = os.access(self.store, os.W_OK)
            if os.path.isdir(mp):
                cnt = 0
                for _r, _d, _f in os.walk(mp):
                    cnt += len(_f)
                out["manifests"] = cnt
        except Exception:
            pass
        try:
            tags = jget(self.ollama + "/api/tags", timeout=15).get("models", [])
            out["ollama_ok"] = True
            out["models"] = [m.get("name") for m in tags if m.get("name")]
        except Exception as e:
            out["inference"] = {"ok": False, "error": type(e).__name__}
            return out
        want = req.get("model") or None
        if want is not None and want not in out["models"] and (want + ":latest") in out["models"]:
            want = want + ":latest"
        if want is not None and want not in out["models"]:
            out["inference"] = {"ok": False, "error": "model_not_in_store", "requested": want}
            return out
        model = want or next((m for m in (self.config.get("models") or []) if m in out["models"]), None)             or (min(tags, key=lambda m: m.get("size", 1 << 62)).get("name") if tags else None)
        if not model:
            out["inference"] = {"ok": False, "error": "no_models"}
            return out
        try:
            _repo, _, _tag = model.partition(":")
            _mp = os.path.join(self.store, "manifests", "registry.ollama.ai", "library", _repo, _tag or "latest")
            if os.path.isfile(_mp):
                _mj = json.loads(open(_mp).read())
                out["model_size_bytes"] = int(_mj.get("config", {}).get("size", 0)) + sum(int(x.get("size", 0)) for x in (_mj.get("layers") or []))
        except Exception:
            pass
        if out["model_size_bytes"] is not None:
            _vram_mb = vf.largest_vram_mb(out.get("gpu"))
            _ok, _why = vf.model_fits(out["model_size_bytes"], _vram_mb, pc=True)
            if not _ok:   # same rule as the hub (fleet_vramfit), with this PC's own largest GPU
                out["inference"] = {"ok": False, "model": model, "error": "model_over_vram_limit", "size_bytes": out["model_size_bytes"],
                                    "vram_mb": _vram_mb, "limit_bytes": vf.max_model_bytes(_vram_mb, pc=True)[0], "reason": _why}
                return out
        try:
            timeout_s = int(req.get("timeout_s") or 180)
        except (TypeError, ValueError):
            timeout_s = 180
        timeout_s = max(5, min(timeout_s, 300))
        operation = req.get("operation") or "generate"
        if operation not in ("generate", "embed"):
            out["inference"] = {"ok": False, "model": model, "error": "unsupported_operation", "operation": str(operation)[:40]}
            return out
        out["operation"] = operation
        embed_input = req.get("input") if isinstance(req.get("input"), str) else None
        gen_prompt = req.get("prompt") if isinstance(req.get("prompt"), str) else None
        if operation == "embed":
            if not embed_input:
                embed_input = gen_prompt
            if not embed_input or len(embed_input) > 2000:
                out["inference"] = {"ok": False, "model": model, "error": "input_required"}
                return out
        if not gen_prompt:
            gen_prompt = "Reply with exactly: OK"
        # capability evidence from /api/show (bounded, best-effort)
        try:
            show = jpost(self.ollama + "/api/show", {"name": model}, timeout=15)
            caps = show.get("capabilities") or []
            if isinstance(caps, list):
                out["capabilities"] = [str(c) for c in caps]
            det = show.get("details") or {}
            if isinstance(det, dict):
                md = {k: det.get(k) for k in ("parameter_size", "quantization_level", "family", "format") if det.get(k) is not None}
                if md:
                    out["model_details"] = md
        except Exception:
            pass
        if operation == "embed" and out["capabilities"] and "embedding" not in out["capabilities"]:
            out["inference"] = {"ok": False, "model": model, "error": "model_lacks_embedding_capability", "capabilities": out["capabilities"]}
            return out
        t0 = time.time()
        if operation == "embed":
            try:
                try:
                    er = jpost(self.ollama + "/api/embed", {"model": model, "input": embed_input}, timeout=timeout_s)
                except Exception:
                    er = jpost(self.ollama + "/api/embeddings", {"model": model, "prompt": embed_input}, timeout=timeout_s)
                vec = ((er.get("embeddings") or [None])[0] or er.get("embedding") or [])
                ok = bool(vec)
                out["inference"] = {"ok": ok, "operation": "embed", "model": model,
                                    "embedding_count": 1 if ok else 0,
                                    "embedding_dimensions": len(vec) if ok else 0,
                                    "embedding_l2_norm": round(sum(float(x) * float(x) for x in vec) ** 0.5, 4) if ok else None,
                                    "embedding_prefix": [round(float(x), 6) for x in vec[:5]] if ok else [],
                                    "total_s": round(time.time() - t0, 2),
                                    "error": None if ok else "empty_embedding"}
            except Exception as e:
                out["inference"] = {"ok": False, "operation": "embed", "model": model, "error": type(e).__name__, "total_s": round(time.time() - t0, 2)}
            return out
        try:
            r = jpost(self.ollama + "/api/generate",
                      {"model": model, "prompt": gen_prompt, "stream": False,
                       "options": {"num_predict": 16, "temperature": 0}}, timeout=timeout_s)
            txt = str(r.get("response") or "")
            ed = float(r.get("eval_duration") or 0) / 1e9
            _tps = round(float(r.get("eval_count") or 0) / ed, 1) if ed > 0 else None
            out["inference"] = {"ok": True, "operation": "generate", "model": model, "prefix": txt[:40],
                                "eval_count": r.get("eval_count"), "eval_duration_s": round(ed, 3) if ed > 0 else None,
                                "tok_s": _tps, "tokens_per_s": _tps,
                                "total_s": round(time.time() - t0, 2)}
        except Exception as e:
            out["inference"] = {"ok": False, "model": model, "error": type(e).__name__, "total_s": round(time.time() - t0, 2)}
        return out

    def warm(self):
        """Every minute while the PC is free: keep the group default loaded (keep_alive -1). Never pinned against other
        work: a request for another model may evict it; once nothing asked for anything for WARM_IDLE_S the other model
        is unloaded and the default comes back. Never loads while a customer is on the PC."""
        assigned = list(self.config.get("warm") or [])
        if self.busy_for_customer():
            self.warm_status = {"assigned": assigned, "model": None, "state": "yielded", "reason": self.yield_reason or "customer / not eligible", "ts": time.time()}
            return
        try:
            inventory = jget(self.ollama + "/api/tags").get("models") or []
            loaded = [m.get("name") for m in jget(self.ollama + "/api/ps").get("models", [])]
        except Exception as e:
            self.warm_status = {"assigned": assigned, "model": None, "state": "error", "reason": f"ollama not answering: {type(e).__name__}", "ts": time.time()}
            return
        model, why = self.pick_warm(inventory, self.vram_gb())
        st = {"assigned": assigned, "model": model, "ts": time.time()}
        if not model:
            self.warm_status = {**st, "state": "not_loaded", "reason": why}
            return
        if any(same_model(x, model) for x in loaded):
            self.warm_status = {**st, "state": "loaded", "reason": why}
            return
        if not assigned and loaded:
            self.warm_status = {**st, "state": "other_loaded", "reason": "profile PC: something is loaded already"}
            return
        with self.inflight_lock:
            busy = bool(self.inflight)
        if busy:
            self.warm_status = {**st, "state": "busy", "reason": "serving a request"}
            return
        idle = time.time() - self.last_request
        if loaded and idle < WARM_IDLE_S:
            self.warm_status = {**st, "state": "other_loaded", "reason": f"{', '.join(loaded)} served {idle:.0f}s ago; default returns after {WARM_IDLE_S:.0f}s idle"}
            return
        try:
            for other in loaded:     # free the card for the default (the other model's caller has been idle)
                jpost(self.ollama + "/api/generate", {"model": other, "keep_alive": 0})
            if self.busy_for_customer():
                return
            self._load(model)
            if self.busy_for_customer():     # a customer arrived during the load: give the GPU back right away
                self.unload_all()
                self.warm_status = {**st, "state": "yielded", "reason": "customer arrived during warm-up"}
                return
            log(f"warm: {model} loaded ({why})")
            self.warm_status = {**st, "state": "loaded", "reason": why}
        except Exception as e:
            log(f"warm failed: {e}")
            self.warm_status = {**st, "state": "error", "reason": f"load failed: {str(e)[:120]}"}

    # ---- self-update: compare our files with the VM's node bundle (at start, then every 6 h + jitter) ----
    def check_version(self) -> bool:
        """True when the VM serves a different node bundle / enroll script; then raise update.flag (the enroll
        supervisor re-runs enroll.ps1, which fetches the new bundle) as soon as no request is in flight."""
        try:
            # ?pc=<site name>: the canary PC is offered a candidate asset build, every other PC the stable one
            name = getattr(self, "name", None)
            q = "?pc=" + urllib.parse.quote(str(name), safe="") if name else ""
            v = jget(self.site + "/pc/node-version" + q, timeout=10)
        except Exception as e:
            self.node_version = {**self.node_version, "error": type(e).__name__, "checked": time.time()}
            return False
        here = os.path.dirname(os.path.abspath(__file__))
        files = [f for f in (v.get("files") or []) if isinstance(f, str)]
        mine = files_hash(here, files)
        base = self.node_version.get("enroll_at_start") or v.get("enroll")
        assets = self.assets_changed(v) if v.get("node") else []
        self.node_version = {"local": mine[:12], "site": str(v.get("node", ""))[:12], "enroll_at_start": base, "checked": time.time(),
                             "files": files, "assets_changed": assets}
        self._pending_assets = (assets, dict(v.get("assets") or {})) if assets else None
        return bool(v.get("node")) and (mine != v.get("node") or bool(v.get("enroll") and v.get("enroll") != base) or bool(assets))

    def flag_update_when_idle(self, poll: float = 10.0) -> bool:
        """Write update.flag (the supervisor then restarts the agent) only when no request is in flight AND no
        customer is on the PC (busy_for_customer fails closed). Polls every `poll` s; logs the wait once."""
        logged = False
        while not self.stop.is_set():
            with self.inflight_lock:
                idle = not self.inflight
            if idle and not self.busy_for_customer():
                open(os.path.join(self.work, "update.flag"), "w").write("1")
                return True
            if idle and not logged:
                log("update waiting: customer on PC")
                logged = True
            self.stop.wait(poll)
        return False

    def version_loop(self):
        import random
        every = float(self.cfg.get("FLEET_VERSION_CHECK_S", "21600"))
        jitter = float(self.cfg.get("FLEET_VERSION_JITTER_S", "1800"))
        first = True
        while not self.stop.is_set():
            if self.check_version():
                self.update_pending = True
                pend = getattr(self, "_pending_assets", None)
                log("node bundle or runtime assets changed on the site VM: refreshing when idle" + (f" ({', '.join(pend[0])})" if pend else ""))
                if self.flag_update_when_idle():
                    if pend:
                        self._note_asset_tries(*pend)
                    return
            self.stop.wait(30 if first and not self.node_version.get("site") else every + random.uniform(0, jitter))
            first = False

    # ---- jobs ----
    def run_job(self, j):
        t, res = j["type"], {"ok": True}
        try:
            if t == "diagnostic":
                res["status"] = self.status()
            elif t == "collect_logs":
                res["log"] = open(os.path.join(self.work, "agent.log"), errors="replace").read()[-20000:] if os.path.exists(os.path.join(self.work, "agent.log")) else ""
            elif t == "sync_models":
                res["missing"] = [m for m in self.config.get("models", []) if not fm.have(self.store, m)]
            elif t == "restart_services":
                open(os.path.join(self.work, "restart.flag"), "w").write("1")
            elif t == "update_agent":
                open(os.path.join(self.work, "update.flag"), "w").write("1")
            elif t == "remove":
                self.removed = True
                open(os.path.join(self.work, "remove.flag"), "w").write("1")
                self.stop.set()
            else:
                res = {"ok": False, "error": "unknown job"}
        except Exception as e:
            res = {"ok": False, "error": str(e)[:300]}
        try:
            jpost(self.site + "/site/job_result", {"id": j["id"], "result": res}, self.auth())
        except Exception as e:
            log(f"job result not delivered: {e}")

    # ---- loops ----
    def sync_loop(self):
        interval = float(self.cfg.get("FLEET_SYNC_S", "3"))
        while not self.stop.is_set():
            try:
                self.tick_yield()
                r = jpost(self.site + "/site/sync", {"status": self.status()}, self.auth())
                self.approved = bool(r.get("approved"))
                if r.get("config"):
                    self.config = r["config"]
                was = self.gizmo_yield
                st = r.get("settings") or {}
                if self.ystate:
                    self.ystate.cfg["forced_only"] = not st.get("gpu_check", False)
                    if "minutes" in st:
                        self.ystate.cfg["minutes"] = float(st["minutes"])
                self.gizmo_yield = (not r["eligible"]) if "eligible" in r else bool(r.get("customer_active"))
                if self.gizmo_yield and not was:
                    self.stop_work("Gizmo: not eligible")
                if not self.gizmo_yield:
                    self.eligible_at = time.time()
                if r.get("install") is False and getattr(self, "was_installed", False):
                    self.removed = True
                    self.stop.set()
                self.was_installed = bool(r.get("install"))
                for j in r.get("jobs", []):
                    threading.Thread(target=self.run_job, args=(j,), daemon=True).start()
            except urllib.error.HTTPError as e:
                if e.code == 401:   # token rotated (site restarted) -> enroll again
                    try:
                        self.enroll()
                    except Exception as e2:
                        log(f"re-enroll failed: {e2}")
            except Exception as e:
                log(f"sync failed: {e}")
            self.stop.wait(interval)

    def warm_loop(self):
        if self.approved and not self.stop.wait(5):
            self.warm()             # first warm right after start (Ollama is up by then on a normal boot)
        while not self.stop.wait(60):
            if self.approved:
                self.warm()

    def _diagnostic_generate(self, body, out, start, deadline, peer=None):
        """Only explicitly manual diagnostics are exempt from activity cancellation."""
        u = urllib.parse.urlparse(self.ollama)
        conn = http.client.HTTPConnection(u.hostname, u.port, timeout=max(.01, deadline - time.monotonic()))
        payload = {"model": body["model"], "prompt": str(body.get("prompt") or "Reply with OK")[:32000],
                   "stream": True, "options": {"num_predict": 128}}
        j = {}
        manual = body.get("manual") is True
        conn.fleet_cancelled = False
        finished = threading.Event()
        disconnected = threading.Event()

        def watch_peer():
            while not finished.wait(.05):
                try:
                    if not select.select([peer], [], [], 0)[0] or peer.recv(1, socket.MSG_PEEK):
                        continue
                except OSError:
                    pass
                disconnected.set()
                try:
                    if conn.sock:
                        conn.sock.shutdown(socket.SHUT_RDWR)
                    conn.close()
                except OSError:
                    pass
                return

        try:
            if time.monotonic() >= deadline:
                raise TimeoutError()
            conn.connect()
            conn.auto_open = 0
            if not manual:
                with self.inflight_lock:
                    self.inflight.add(conn)
                if self.yielded or self.gizmo_yield:
                    raise ConnectionAbortedError("reserved for user")
            if peer is not None:
                threading.Thread(target=watch_peer, daemon=True).start()
            conn.request("POST", u.path.rstrip("/") + "/api/generate", json.dumps(payload), {"Content-Type": "application/json"})
            response = conn.getresponse()
            if response.status >= 400:
                message = response.read().decode(errors="replace")[:2000]
                return {"error": message or "Local Ollama unavailable"}
            while True:
                if time.monotonic() >= deadline:
                    raise TimeoutError()
                if conn.sock:
                    conn.sock.settimeout(max(.01, deadline - time.monotonic()))
                line = response.readline()
                if not line:
                    break
                part = json.loads(line)
                if (part.get("response") or part.get("thinking")) and out["ttft_ms"] is None:
                    out["ttft_ms"] = round((time.monotonic() - start) * 1000, 1)
                text = j.get("response", "") + part.get("response", "")
                j.update(part)
                j["response"] = text
                if part.get("done") is True or part.get("error"):
                    break
            if not manual and (conn.fleet_cancelled or self.yielded or self.gizmo_yield):
                raise ConnectionAbortedError("reserved for user")
            if disconnected.is_set():
                raise ConnectionAbortedError("Diagnostic client disconnected")
            return j
        finally:
            finished.set()
            if not manual:
                with self.inflight_lock:
                    self.inflight.discard(conn)
            conn.close()

    def diagnostic(self, body, peer=None):
        # A controller timeout may close its socket before this handler finishes
        # cancelling local inference. Serialize through that cleanup as well.
        from fleet_diagnostic import result, timeout_s
        lock = self.__dict__.setdefault("_diagnostic_lock", threading.Lock())
        if not lock.acquire(timeout=timeout_s(body.get("timeout_s"))):
            out = result(body)
            out["error"] = {"code": "timeout", "message": "Previous diagnostic is still running"}
            return out
        try:
            return self._diagnostic_locked(body, peer)
        finally:
            lock.release()

    def _diagnostic_locked(self, body, peer=None):
        from fleet_diagnostic import result, timeout_s, error_code
        out = result(body)
        start = time.monotonic()
        out["user_active"] = bool(self.yielded or self.gizmo_yield)

        def fail(code, message):
            out["error"] = {"code": code, "message": message}
            return out

        out["actual"].update(device=getattr(self, "node_id", None), host=getattr(self, "name", None), confirmed=bool(getattr(self, "node_id", None)), confirmation="worker-reported" if getattr(self, "node_id", None) else "none")
        if body.get("device") != getattr(self, "node_id", None):
            return fail("device_mismatch", "Selected identity differs from this worker")
        if not self.approved:
            return fail("device_offline", "Worker is not approved")
        if body.get("manual") is not True and out["user_active"]:
            return fail("reserved_for_user", "Worker is reserved for its user")
        deadline = start + timeout_s(body.get("timeout_s"))
        try:
            tags = jget(self.ollama + "/api/tags", timeout=max(.01, deadline - time.monotonic()))
            model = next((m for m in tags.get("models", []) if m.get("name") == body.get("model")), None)
            if model is None:
                return fail("model_unavailable", "Model is not installed on this worker")
            out["digest"] = model.get("digest")
            j = self._diagnostic_generate(body, out, start, deadline, peer=peer) if peer is not None else self._diagnostic_generate(body, out, start, deadline)
            out["actual"]["model"] = j.get("model")
            out["actual"]["digest"] = j.get("digest")
            if j.get("error"):
                return fail(error_code(j["error"]), str(j["error"]))
            if j.get("done") is not True:
                return fail("incomplete_stream", "Inference stream ended before done: true")
            if j.get("model") != body.get("model"):
                return fail("model_mismatch", "Executed model is missing or differs from selection")
            out.update(ok=True, response=j.get("response"), eval_count=j.get("eval_count"), prompt_eval_count=j.get("prompt_eval_count"))
            if j.get("eval_duration") and j.get("eval_count") is not None:
                out["tokens_per_s"] = j["eval_count"] * 1e9 / j["eval_duration"]
        except ConnectionAbortedError as exc:
            fail("reserved_for_user" if "reserved" in str(exc) else "controller_unreachable", str(exc))
        except TimeoutError:
            fail("timeout", "Local inference timed out")
        except urllib.error.HTTPError as exc:
            message = exc.read().decode(errors="replace")[:2000]
            fail(error_code(message, exc.code), message)
        except Exception as exc:
            fail("controller_unreachable", f"{urllib.parse.urlsplit(self.ollama).hostname}: {type(exc).__name__}: {exc}")
        finally:
            out["elapsed_ms"] = round((time.monotonic() - start) * 1000, 1)
        return out

    # ---- locked-down proxy in front of local Ollama ----
    def serve(self):
        agent = self

        class P(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def handle_any(self):
                ip = self.client_address[0]
                if ip not in agent.allow or not agent.token_ok(self.headers):
                    self.send_response(403); self.send_header("Content-Length", "0"); self.end_headers(); return
                path = self.path.split("?")[0]
                if self.command == "POST" and path == "/gpu/test":
                    # Two callers, two wire formats: the hub's pinned diagnostic (fleet_diagnostic, names a "device")
                    # and the Swarm panel's exact-PC test (site API gpu-test: model/operation only, NAS store facts).
                    try:
                        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                    except (ValueError, TypeError):
                        self.send_response(400); self.send_header("Content-Length", "0"); self.end_headers(); return
                    if isinstance(body, dict) and "device" in body:
                        try:
                            payload = json.dumps(agent.diagnostic(body, peer=self.connection)).encode()
                        except (ValueError, TypeError):
                            self.send_response(400); self.send_header("Content-Length", "0"); self.end_headers(); return
                    else:
                        try:
                            payload = json.dumps(agent.run_gpu_test(body if isinstance(body, dict) else {})).encode()
                        except Exception as e:
                            payload = json.dumps({"ok": False, "inference": {"ok": False, "error": type(e).__name__}}).encode()
                    self.send_response(200); self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload))); self.end_headers(); self.wfile.write(payload); return
                if path.startswith(BLOCKED) or agent.yielded or agent.gizmo_yield:
                    code = 503 if (agent.yielded or agent.gizmo_yield) else 403
                    self.send_response(code); self.send_header("Retry-After", "30"); self.send_header("Content-Length", "0"); self.end_headers(); return
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                tracked = path in TRACKED
                if tracked:
                    # One inference at a time per PC and no waiting here: a second request is answered "busy" at once
                    # (it would otherwise queue inside Ollama, a hidden second queue). The caller's queue holds it.
                    with agent.inflight_lock:
                        refuse = agent.infer_active >= 1
                        if not refuse:
                            agent.infer_active += 1
                    if refuse:
                        data = b'{"error": "pc busy", "reason": "pc_busy", "queued": false}'
                        self.send_response(503); self.send_header("Retry-After", "1"); self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data); return
                    agent.last_request = time.time()
                if body and path in ("/api/chat", "/api/generate"):
                    try:
                        d = json.loads(body)
                        cap = int(agent.config.get("ctx", 8192))
                        o = d.setdefault("options", {})
                        o["num_ctx"] = min(int(o.get("num_ctx") or cap), cap)
                        body = json.dumps(d).encode()
                    except (ValueError, TypeError):
                        pass
                u = urllib.parse.urlparse(agent.ollama)
                conn = http.client.HTTPConnection(u.hostname, u.port, timeout=_request_max_s())
                try:
                    with agent.inflight_lock:
                        agent.inflight.add(conn)
                    conn.request(self.command, self.path, body=body or None, headers={"Content-Type": self.headers.get("Content-Type", "application/json")})
                    r = conn.getresponse()
                except Exception:
                    with agent.inflight_lock:
                        agent.inflight.discard(conn)
                        if tracked:
                            agent.infer_active = max(0, agent.infer_active - 1)
                    self.send_response(502); self.send_header("Content-Length", "0"); self.end_headers(); return
                freed = []

                def release():
                    with agent.inflight_lock:
                        if freed:
                            return
                        freed.append(1)
                        agent.inflight.discard(conn)
                        if tracked:
                            agent.infer_active = max(0, agent.infer_active - 1)
                try:      # the reply head is sent inside the try: a caller that already left must still free the slot
                    self.send_response(r.status)
                    self.send_header("Content-Type", r.getheader("Content-Type", "application/json"))
                    self.send_header("Transfer-Encoding", "chunked")
                    self.end_headers()
                    while True:
                        c = r.read(4096)
                        if not c:
                            break
                        self.wfile.write(b"%x\r\n%s\r\n" % (len(c), c))
                    release()      # Ollama is done: free the slot before the caller sees the end of the reply
                    self.wfile.write(b"0\r\n\r\n")
                except OSError:
                    pass
                finally:
                    release()
                    conn.close()
                    if tracked:
                        agent.last_request = time.time()

            do_GET = do_POST = handle_any

        srv = ThreadingHTTPServer(("0.0.0.0", self.port), P)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        return srv

    def run(self):
        import urllib.parse  # noqa: F401
        for _ in range(60):
            try:
                self.enroll()
                break
            except Exception as e:
                log(f"enroll failed: {e}")
                time.sleep(5)
        self.serve()
        for t in (self.sync_loop, self.copier, self.warm_loop, self.version_loop):
            threading.Thread(target=t, daemon=True).start()
        while not self.stop.is_set():
            time.sleep(1)
        return 90 if self.removed else 0


import urllib.parse  # noqa: E402
import urllib.error  # noqa: E402


def main() -> int:
    cfg = fp.load_conf(os.environ.get("FLEET_NODE_CONF") or os.path.join(os.environ.get("TEMP", "/tmp"), "openjev-node", "node.env"))
    cfg.update({k: v for k, v in os.environ.items() if k.startswith(("FLEET_", "OLLAMA_", "YIELD_"))})
    if not cfg.get("FLEET_SITE_URL"):
        print("FLEET_SITE_URL missing", file=sys.stderr)
        return 2
    return Agent(cfg).run()


if __name__ == "__main__":
    sys.exit(main())
