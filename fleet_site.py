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
import os
import re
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

log = logging.getLogger("fleet_site")
DEFAULT_PROFILES = [{"min_vram_gb": 7, "models": ["qwen2.5:7b", "qwen2.5:3b"], "ctx": 8192},
                    {"min_vram_gb": 0, "models": ["qwen2.5:3b", "llama3.2:3b"], "ctx": 8192}]
FORBIDDEN = re.compile(r"^(glm|clef)", re.I)   # never on these 6-8 GB cards
NODE_FILES = ["fleet_idle.py", "fleet_nodeagent.py", "fleet_models.py", "fleet_platform.py", "user_gpu.py", "fleet_client.py", "fleet_sign.py", "VERSION"]
ONLINE_S = 40.0
SLUG = re.compile(r"[^a-z0-9_-]+")


def slug(s: str) -> str:
    return SLUG.sub("-", (s or "").lower()).strip("-")[:40] or "pc"


class Site:
    def __init__(self, data_dir: str | None = None):
        self.dir = data_dir or os.path.join(fp.DATA_DIR, "site")
        os.makedirs(self.dir, exist_ok=True)
        self.fst = fn.FleetState(os.path.join(self.dir, "state"))
        self.store = os.environ.get("FLEET_SITE_MODELS") or os.path.join(self.dir, "models")
        self.assets = os.path.join(self.dir, "assets")
        os.makedirs(self.assets, exist_ok=True)
        self.lock = threading.RLock()
        self.pcs: dict[str, dict] = {}       # name -> live info (ip, last sync, models, gpus, yielded, inflight, fails)
        self.meta_path = os.path.join(self.dir, "site.json")
        self.meta = self._load_meta()
        self.gizmo_users: dict[str, bool] = {}   # host name -> customer logged in (from Gizmo)
        self.prov_status: dict = {}
        self.jobs: dict[str, dict] = {}

    # ---- persistent meta: install flags, settings ----
    def _load_meta(self):
        try:
            return json.load(open(self.meta_path))
        except (OSError, ValueError):
            return {"install": {}, "install_all": False, "settings": {"yield_on_gizmo_user": True, "ctx": None}}

    def save_meta(self):
        with self.lock:
            fp.write_private(self.meta_path, json.dumps(self.meta, indent=1))

    def setting(self, k, d=None):
        return self.meta.get("settings", {}).get(k, d)

    # ---- config for nodes (profiles come from the hub config, editable there) ----
    def profiles(self):
        up = (fc.load_state().get("upstream_config") or {}).get("model_profiles")
        return sorted(up or DEFAULT_PROFILES, key=lambda p: -p["min_vram_gb"])

    def config_for(self, vram_gb: float) -> dict:
        for p in self.profiles():
            if vram_gb >= p["min_vram_gb"]:
                models = [m for m in p["models"] if not FORBIDDEN.match(m)]
                models.sort(key=self._model_size)   # smallest first: the node is useful as early as possible
                return {"models": models, "ctx": int(self.setting("ctx") or p.get("ctx", 8192)), "parallel": 1, "kv": "q8_0"}
        return {"models": [], "ctx": 8192, "parallel": 1, "kv": "q8_0"}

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
            st = (n or {}).get("status") or ("approved" if self.meta.get("install_all") else "pending")
            d["nodes"][name] = {**(n or {}), "node_id": mac or name, "token": tok, "status": st, "serve_url": f"http://{ip}:{int(body.get('serve_port') or 11434)}",
                                "role": "pc", "info": info, "joined": (n or {}).get("joined", time.time()), "last_seen": time.time(), "channel": "node"}
        self.fst._mutate(f)
        v = self.fst._read()["nodes"][name]
        with self.lock:
            p = self.pcs.setdefault(name, {})
            p.update(ip=ip, port=int(body.get("serve_port") or 11434), vram_gb=round(vram, 1), enrolled=time.time(), inflight=0, fails=0, open_until=0)
        self.fst.audit("pc_enroll", name=name, ip=ip, status=v["status"], vram_gb=round(vram, 1), persistent=body.get("persistent"))
        install = bool(self.meta["install"].get(name) or self.meta.get("install_all"))
        return {"ok": True, "name": name, "status": v["status"], "token": tok, "install": install, "config": self.config_for(vram)}

    def node_auth(self, token: str):
        n, v = self.fst.node_by_token(token)
        return (n, v) if n and v.get("role") == "pc" else (None, None)

    def sync(self, name: str, status: dict) -> dict:
        v = self.fst._read()["nodes"][name]
        with self.lock:
            p = self.pcs.setdefault(name, {"inflight": 0, "fails": 0, "open_until": 0})
            p.update(ts=time.time(), models=status.get("models") or [], gpus=status.get("gpus") or [], loaded=status.get("loaded") or [],
                     yielded=bool(status.get("yielded")), yield_reason=status.get("yield_reason"), yield_until=status.get("yield_until"), version=status.get("version"),
                     ollama_ok=status.get("ollama_ok", True), user=status.get("user"), uptime_s=status.get("uptime_s"))
            vram = max([g.get("memory_total_mb", 0) for g in p["gpus"]] + [0]) / 1024.0 or p.get("vram_gb", 0)
            p["vram_gb"] = round(vram, 1)
        jobs = [j for j in self.jobs.values() if j["node"] == name and j["status"] == "queued"]
        for j in jobs:
            j["status"] = "sent"
        return {"ok": True, "approved": v["status"] == "approved", "install": bool(self.meta["install"].get(name) or self.meta.get("install_all")),
                "config": self.config_for(vram), "jobs": [{k: j[k] for k in ("id", "type", "args")} for j in jobs],
                "gizmo_user_yield": bool(self.setting("yield_on_gizmo_user", True)), "customer_active": bool(self.gizmo_users.get(name))}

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

    def effective_yield(self, name, p) -> bool:
        return bool(p.get("yielded")) or (bool(self.setting("yield_on_gizmo_user", True)) and bool(self.gizmo_users.get(name)))

    def pc_list(self) -> list:
        nodes = self.fst._read().get("nodes", {})
        out = []
        for n, v in nodes.items():
            if v.get("role") != "pc":
                continue
            p = self.pcs.get(n, {})
            out.append({"name": n, "ip": p.get("ip") or v.get("serve_url", "").split("//")[-1].split(":")[0], "status": v["status"], "online": self.online(p),
                        "installed": bool(self.meta["install"].get(n) or self.meta.get("install_all")), "yielded": self.effective_yield(n, p) if p else None,
                        "yield_reason": p.get("yield_reason"), "yield_until": p.get("yield_until"), "vram_gb": p.get("vram_gb"), "gpu": (p.get("gpus") or [{}])[0].get("name"),
                        "models": [m.get("name") for m in p.get("models", [])], "user": (v.get("info") or {}).get("user"), "persistent": (v.get("info") or {}).get("persistent"),
                        "agent": p.get("version"), "uptime_s": p.get("uptime_s"),
                        "boot_id": int((p.get("ts", 0) - (p.get("uptime_s") or 0)) // 30) if p.get("uptime_s") else None,
                        "last_enroll_s_ago": round(time.time() - p["enrolled"]) if p.get("enrolled") else None, "last_seen_s_ago": round(time.time() - p["ts"]) if p.get("ts") else None})
        return out

    def state_frame(self) -> dict:
        gp, models, slots, nodes, ygl = [], {}, 0, [], 0
        for n, p in list(self.pcs.items()):
            on, y = self.online(p), self.effective_yield(n, p)
            nodes.append({"name": n, "online": on, "yielded": y, "vram_gb": p.get("vram_gb")})
            if not (on and p.get("ollama_ok", True)):
                continue
            if y:
                ygl += 1
                continue
            slots += 1
            for g in p.get("gpus", []):
                gp.append({**g, "name": f"{n}: {g.get('name')}", "index": len(gp)})
            for m in p.get("models", []):
                models[m["name"]] = m
        return {"gpus": gp, "models": list(models.values()), "slots": max(slots, 0), "yielded": slots == 0, "yield_reason": "no PC without user activity" if slots == 0 else None,
                "nodes": nodes, "version": fc.current_release().get("version")}

    # ---- router ----
    def pick(self, model: str | None, exclude=()):
        now, best = time.time(), None
        for n, p in self.pcs.items():
            if n in exclude or not self.online(p) or self.effective_yield(n, p) or not p.get("ollama_ok", True) or p.get("open_until", 0) > now:
                continue
            if self.fst._read()["nodes"].get(n, {}).get("status") != "approved":
                continue
            if model and not any(m.get("name") in (model, model + ":latest") for m in p.get("models", [])):
                continue
            if p.get("inflight", 0) >= 1:      # parallel 1 per PC: never queue behind a running job on a customer PC
                continue
            key = (p.get("inflight", 0), -p.get("vram_gb", 0))
            if best is None or key < best[0]:
                best = (key, n)
        return best[1] if best else None

    def handle(self, method: str, path: str, headers: dict, body: bytes):
        """Tunnel/router entry: -> (status, headers, iterator)."""
        pth = path.split("?")[0]
        if method == "GET" and pth in ("/api/tags", "/v1/models"):
            ms = {}
            for n, p in self.pcs.items():
                if self.online(p):
                    for m in p.get("models", []):
                        ms[m["name"]] = m
            payload = {"models": [{"name": k, "model": k, "size": v.get("size", 0)} for k, v in ms.items()]} if pth == "/api/tags" else \
                {"object": "list", "data": [{"id": k, "object": "model"} for k in ms]}
            return 200, {"content-type": "application/json"}, iter([json.dumps(payload).encode()])
        if method == "GET" and pth == "/api/ps":
            loaded = [m for p in self.pcs.values() if self.online(p) for m in p.get("loaded", [])]
            return 200, {"content-type": "application/json"}, iter([json.dumps({"models": loaded}).encode()])
        if method == "GET" and pth in ("/", "/api/version"):
            return 200, {"content-type": "application/json"}, iter([b'{"version":"site-router"}'])
        try:
            model = (json.loads(body or b"{}") or {}).get("model") if body else None
        except ValueError:
            model = None
        tried = set()
        for _ in range(2):
            n = self.pick(model, tried)
            if not n:
                break
            tried.add(n)
            p = self.pcs[n]
            tok = self.fst._read()["nodes"][n]["token"]
            with self.lock:
                p["inflight"] += 1
            try:
                conn = http.client.HTTPConnection(p["ip"], p.get("port", 11434), timeout=300)
                hdr = {k: v for k, v in headers.items() if k.lower() in ("content-type", "accept")}
                hdr["X-Fleet-Token"] = tok
                conn.request(method, path, body=body or None, headers=hdr)
                r = conn.getresponse()
                if r.status >= 500 and r.status != 503:
                    raise ConnectionError(f"PC answered {r.status}")
            except Exception as e:
                with self.lock:
                    p["inflight"] -= 1
                    p["fails"] = p.get("fails", 0) + 1
                    if p["fails"] >= 3:
                        p["open_until"] = time.time() + 30
                log.warning("route %s via %s failed: %s", path, n, e)
                continue

            def gen(r=r, conn=conn, p=p):
                try:
                    while True:
                        c = r.read(4096)
                        if not c:
                            break
                        yield c
                    p["fails"] = 0
                finally:
                    with self.lock:
                        p["inflight"] -= 1
                    conn.close()
            return r.status, {k: v for k, v in r.getheaders() if k.lower() in ("content-type",)}, gen()
        retry = "3" if model and any(self.online(p) for p in self.pcs.values()) else "10"
        return 503, {"content-type": "application/json", "retry-after": retry}, iter([json.dumps({"error": "no PC available for this request"}).encode()])

    # ---- node bundle ----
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

    def provision_once(self):
        import shutil
        import urllib.request
        for fnm, url in {**self.ASSETS, **(self.meta.get("assets") or {})}.items():
            dest = os.path.join(self.assets, fnm)
            if os.path.isfile(dest):
                self.prov_status[fnm] = "ready"
                continue
            if shutil.disk_usage(self.dir).free < 4 * 1024 ** 3:
                self.prov_status[fnm] = "skipped: <4 GB free on the VM"
                continue
            self.prov_status[fnm] = "downloading"
            try:
                with urllib.request.urlopen(url, timeout=120) as r, open(dest + ".part", "wb") as out:
                    shutil.copyfileobj(r, out, 1 << 20)
                os.replace(dest + ".part", dest)
                self.prov_status[fnm] = "ready"
            except Exception as e:
                self.prov_status[fnm] = f"error: {str(e)[:100]}"
        for m in self.needed_models():
            if fm.have(self.store, m):
                self.prov_status[m] = "ready"
                continue
            if shutil.disk_usage(self.dir).free < 6 * 1024 ** 3:
                self.prov_status[m] = "skipped: <6 GB free on the VM"
                continue
            self.prov_status[m] = "pulling"
            try:
                fm.pull_registry(self.store, m, log.info)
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
                    return self._json(200, {"ok": True, "approved": False, "install": bool(site.meta["install"].get(n) or site.meta.get("install_all")), "jobs": []})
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
