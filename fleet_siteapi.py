"""API + /ui for the Swarm Command Center.

Always on 127.0.0.1:8098 (token + Host check). Optionally also on the VM LAN address (FLEET_API_BIND) so the
medianet tunnel connector can reach it: those requests must come from an allowed connector IP
(FLEET_API_ALLOW_IPS), carry a valid Cloudflare Access JWT (FLEET_ACCESS_TEAM + FLEET_ACCESS_AUD) and a known
Host (FLEET_API_HOSTS); mutating calls also need the X-Fleet-Api token, which only the authenticated /ui page carries.
"""
from __future__ import annotations

import ipaddress
import json
import os
import socket
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import fleet_access
import fleet_gizmo as fg
import fleet_node as fn
import fleet_platform as fp
import fleet_site as fs_

PORTS = {135: "rpc", 445: "smb", 5985: "winrm", 22: "ssh", 3389: "rdp"}


def _tcp(ip, port, t=0.6):
    try:
        socket.create_connection((ip, port), timeout=t).close()
        return True
    except OSError:
        return False


SETTING_KEYS = {"require_gizmo": bool, "settle_s": (0, 3600), "gpu_check": bool, "minutes": (1, 240), "ctx": (512, 131072), "gizmo_stale_s": (5, 600)}


def _check_settings(body: dict):
    for k, v in body.items():
        rule = SETTING_KEYS.get(k)
        if rule is None:
            continue
        if rule is bool:
            if not isinstance(v, bool):
                return f"{k} must be true/false"
        elif isinstance(v, bool) or not isinstance(v, (int, float)) or not rule[0] <= v <= rule[1]:
            return f"{k} must be a number between {rule[0]} and {rule[1]}"
    return None


class Api:
    def __init__(self, site: fs_.Site, creds: fg.Creds, pc_range=("192.168.1.101", "192.168.1.111")):
        self.site, self.creds, self.pc_range = site, creds, pc_range
        self.token = self._token()
        self.enroll_script = lambda: open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "fleet-pkg", "windows", "enroll-gizmo.ps1")).read()

    def _token(self):
        p = os.environ.get("FLEET_API_TOKEN_FILE") or os.path.join(os.path.dirname(fp.CONF_FILE), "api.token")
        if not os.path.exists(p):
            fp.write_private(p, fn.secrets.token_urlsafe(24))
            try:
                import grp
                os.chown(p, 0, grp.getgrnam("fleet").gr_gid); os.chmod(p, 0o640)
            except (KeyError, OSError, ImportError):
                pass
        return open(p).read().strip()

    def gizmo(self):
        c = self.creds.get()
        if not c:
            raise fg.GizmoError("Gizmo credentials not set (PUT /v1/gizmo/credentials)")
        return fg.Gizmo(c["url"], c["user"], c["password"])

    def range_ips(self):
        a, b = (int(ipaddress.ip_address(x)) for x in self.pc_range)
        return [str(ipaddress.ip_address(i)) for i in range(a, b + 1)]

    def discover(self):
        ips = self.range_ips()
        with ThreadPoolExecutor(16) as ex:
            res = list(ex.map(lambda ip: (ip, {p: _tcp(ip, p) for p in PORTS}), ips))
        known = {p["ip"]: p["name"] for p in self.site.pc_list()}
        out = []
        for ip, ports in res:
            try:
                nm = socket.gethostbyaddr(ip)[0].split(".")[0]
            except OSError:
                nm = None
            out.append({"ip": ip, "name": known.get(ip) or nm, "up": any(ports.values()), "ports": {PORTS[p]: v for p, v in ports.items()}, "enrolled": ip in known})
        return out

    def refresh_gizmo(self):
        """One poll of Gizmo host status (runs every 2 s from the service loop). Unreachable/unset => PCs not eligible."""
        if not self.creds.get():
            return self.site.gizmo_failed("credentials not set", configured=False)
        try:
            self.site.update_gizmo(self.gizmo().hosts())
        except fg.GizmoError as e:
            self.site.gizmo_failed(str(e)[:200])

    def pcs(self):
        rows = {p["name"]: p for p in self.site.pc_list()}
        for n, h in list(self.site.gizmo.items()):
            r = rows.setdefault(n, {"name": n, "ip": h.get("ip"), "status": "not-enrolled", "online": False, "installed": False})
            r["gizmo"] = {"locked": h.get("locked"), "session": h.get("session"), "user": h.get("session_user"), "known": h.get("known"),
                          "state": h.get("state"), "off": h.get("off"), "fields": h.get("fields")}
        for r in rows.values():
            gzh = r.get("gizmo") or {}
            if r.get("installed") and not r.get("online") and r.get("ip"):
                up = (not gzh.get("off")) and (_tcp(r["ip"], 445, 0.4) or _tcp(r["ip"], 135, 0.4))
                r["power"] = "on" if up else "off"
                # Shadow Defender wiped the node at reboot and it has not re-joined yet
                r["needs_rerun"] = bool(up)
            else:
                r["power"] = "on" if r.get("online") else r.get("power")
                r["needs_rerun"] = False
        for r in rows.values():
            self.site.row_extra[r["name"]] = {"power": r.get("power"), "needs_rerun": r.get("needs_rerun")}
        return sorted(rows.values(), key=lambda r: r.get("ip") or "")

    def rerun(self, name=None, all_=False):
        """Re-apply now. Agent alive -> signed job (no Gizmo needed). Agent gone (fresh boot / wiped) -> the Gizmo task."""
        s, res = self.site, []
        rows = [r for r in self.pcs() if (all_ or r["name"] == name)]
        for r in rows:
            if r.get("online"):
                res.append({"name": r["name"], "method": "job", "job": s.add_job(r["name"], "update_agent")["id"]})
            else:
                res.append({"name": r["name"], "method": "gizmo", "note": "the Gizmo enrollment task runs at this PC's next startup or customer login; "
                            "to run it NOW use Gizmo Manager > Tasks > select the PC > Execute 'openjev-node-enroll'"})
        try:
            if any(x["method"] == "gizmo" for x in res):
                self.enable_enrollment(True)
        except fg.GizmoError as e:
            res.append({"error": str(e)})
        return {"ok": True, "results": res}

    def preflight(self, name):
        pcs = {p["name"]: p for p in self.pcs()}
        p = pcs.get(name)
        if not p:
            raise fn.FleetError("unknown PC (run discovery / Gizmo host list first)", 404)
        ip = p.get("ip")
        ports = {PORTS[k]: _tcp(ip, k) for k in PORTS} if ip else {}
        checks = [{"check": "reachable", "ok": any(ports.values()), "detail": ports}]
        gz_ok = True
        try:
            self.gizmo(); gz_ok = True
        except fg.GizmoError as e:
            gz_ok = False
            checks.append({"check": "gizmo-credentials", "ok": False, "detail": str(e)})
        checks.append({"check": "enrolled", "ok": p.get("status") in ("approved", "pending"), "detail": p.get("status")})
        checks.append({"check": "agent-online", "ok": bool(p.get("online")), "detail": {"gpu": p.get("gpu"), "vram_gb": p.get("vram_gb"), "user": p.get("user"), "models": p.get("models")}})
        checks.append({"check": "eligible-now", "ok": p.get("yielded") is False, "detail": p.get("yield_reason") or ("no user activity" if p.get("yielded") is False else "unknown")})
        net = not ports.get("winrm") and not ports.get("ssh")
        advice = []
        if ports.get("smb") and net:
            advice.append("Network push (SMB/WMI/WinRM) is not available: WinRM and SSH are off, and these PCs use blank-password auto-login, which Windows refuses for network logons (LimitBlankPasswordUse). Use the Gizmo enrollment task (Install button enables it).")
        if p.get("status") == "not-enrolled":
            advice.append("The PC has not run the enrollment task yet: it runs at its next boot/login once the Gizmo task is enabled (Install).")
        return {"name": name, "ip": ip, "checks": checks, "advice": advice, "verdict": "ready" if p.get("online") else ("waiting-for-enrollment" if gz_ok else "needs-gizmo-credentials")}

    def enable_enrollment(self, enabled=True):
        script = self.enroll_script().replace("__SITE_URL__", os.environ.get("FLEET_SITE_PUBLIC", "http://192.168.1.211:8097"))
        return self.gizmo().ensure_enroll_task(script, enabled)

    def install(self, name=None, all_=False):
        s = self.site
        if all_:
            s.meta["install_all"] = True
        else:
            s.meta["install"][name] = True
            if s.fst._read()["nodes"].get(name):
                s.fst.set_status(name, "approved")
        s.save_meta()
        res = {"ok": True, "install_flag": True}
        try:
            res["gizmo_task"] = self.enable_enrollment(True)
        except fg.GizmoError as e:
            res["gizmo_task"] = {"error": str(e), "note": "flag is set; PCs that already run the enrollment will pick it up"}
        if all_:
            for n, v in s.fst._read()["nodes"].items():
                if v.get("role") == "pc":
                    s.fst.set_status(n, "approved")
        return res

    def remove(self, name=None, all_=False):
        s = self.site
        names = [p["name"] for p in s.pc_list()] if all_ else [name]
        if all_:
            s.meta["install_all"] = False
        jobs = []
        for n in names:
            s.meta["install"][n] = False
            jobs.append(s.add_job(n, "remove")["id"])
        s.save_meta()
        res = {"ok": True, "jobs": jobs}
        if all_:
            try:
                self.gizmo().set_enabled(False); res["gizmo_task"] = "disabled"
            except fg.GizmoError as e:
                res["gizmo_task"] = str(e)
        return res


UI = """<!doctype html><meta charset=utf-8><title>OpenJev PCs</title><style>
body{font:14px system-ui;margin:16px}table{border-collapse:collapse;width:100%}td,th{border-bottom:1px solid #ddd;padding:5px 8px;text-align:left}
button{margin:0 2px}.ok{color:#080}.warn{color:#b60}.bad{color:#b00}pre{background:#f6f6f6;padding:8px;max-height:220px;overflow:auto}</style>
<h3>Ollama nodes (medianet PCs) <button onclick=act('/v1/pcs/install-all')>Install all</button> <button onclick=act('/v1/pcs/rerun-all')>Re-run all now</button> <button onclick=act('/v1/pcs/remove-all')>Remove all</button> <button onclick=load()>Refresh</button></h3>
<table id=t></table><pre id=out></pre><script>
const TOKEN="__TOKEN__";const H={'X-Fleet-Api':TOKEN,'Content-Type':'application/json'};
async function api(m,p,b){const r=await fetch(p,{method:m,headers:H,body:b?JSON.stringify(b):undefined});return r.json()}
async function act(p){const j=await api('POST',p,{});out.textContent=JSON.stringify(j,null,1);poll(j);load()}
async function poll(j){const ids=(j.jobs||[]).concat(j.job?[j.job]:[]);for(const id of ids){for(let i=0;i<60;i++){const r=await api('GET','/v1/jobs/'+id);out.textContent=JSON.stringify(r,null,1);if(r.status=='done'||r.status=='failed')break;await new Promise(x=>setTimeout(x,2000))}}}
async function load(){const r=await api('GET','/v1/pcs');t.innerHTML='<tr><th>PC<th>IP<th>State / reason<th>Gizmo<th>GPU<th>Models<th>User<th>Last enroll / uptime<th>Actions</tr>'+r.pcs.map(p=>{const s=p.yielded?`<span class=warn>not eligible</span> ${p.yield_reason||''}`:(p.online?'<span class=ok>online</span>':`<span class=bad>${p.status}</span>`);
return `<tr><td>${p.name}<td>${p.ip||''}<td>${s}<td>${p.gizmo?(p.gizmo.known?((p.gizmo.locked?'locked':'<b>unlocked</b>')+', '+(p.gizmo.session?('session '+(p.gizmo.user||'')):'no session')):'<span class=bad>unknown</span>'):'-'}<td>${p.gpu||''} ${p.vram_gb||''}<td>${(p.models||[]).join(', ')}<td>${p.user||''}<td>${p.needs_rerun?'<b class=bad>needs re-run</b> ':''}${p.last_enroll_s_ago==null?'-':Math.round(p.last_enroll_s_ago/60)+' min ago'} / ${p.uptime_s==null?'-':Math.round(p.uptime_s/60)+' min'}<td>
<button onclick="act('/v1/pcs/${p.name}/preflight')">Preflight</button><button onclick="act('/v1/pcs/${p.name}/install')">Install</button><button onclick="act('/v1/pcs/${p.name}/update')">Update</button><button onclick="act('/v1/pcs/${p.name}/rerun')">Re-run now</button><button onclick="act('/v1/pcs/${p.name}/remove')">Remove</button><button onclick="act('/v1/pcs/${p.name}/logs')">Logs</button></tr>`}).join('')}
load();setInterval(load,10000)</script>"""


class Edge:
    """Who may reach the LAN-bound listener."""

    def __init__(self, allow_ips, hosts, verifier):
        self.allow_ips, self.hosts, self.verifier = set(allow_ips), {h.lower() for h in hosts}, verifier


def edge_from_conf(cfg: dict):
    team, aud = cfg.get("FLEET_ACCESS_TEAM", ""), cfg.get("FLEET_ACCESS_AUD", "")
    if not cfg.get("FLEET_API_BIND") or not team or not aud:
        return None
    csv = lambda k, d: [x.strip() for x in cfg.get(k, d).split(",") if x.strip()]
    return Edge(csv("FLEET_API_ALLOW_IPS", "192.168.1.82"), csv("FLEET_API_HOSTS", "nodes.medianetcafe.com"),
                fleet_access.AccessVerifier(team, aud))


def make_handler(api: Api, edge: Edge | None = None, lan=False):
    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _send(self, code, obj, ctype="application/json"):
            b = obj.encode() if isinstance(obj, str) else json.dumps(obj, default=str).encode()
            self.send_response(code); self.send_header("Content-Type", ctype); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)

        def _ok(self):
            host = (self.headers.get("Host") or "").split(":")[0].lower()
            return host in ("127.0.0.1", "localhost") and self.client_address[0] in ("127.0.0.1", "::1")

        def _remote_ok(self):
            """LAN listener: connector IP + Access JWT + known Host. Loopback callers keep the plain path."""
            if self.client_address[0] in ("127.0.0.1", "::1") and self._ok():
                return True
            if not (lan and edge):
                return False
            host = (self.headers.get("Host") or "").split(":")[0].lower()
            if self.client_address[0] not in edge.allow_ips or host not in edge.hosts:
                return False
            return bool(edge.verifier.verify(self.headers.get("Cf-Access-Jwt-Assertion") or ""))

        def route(self, method):
            if not self._remote_ok():
                return self._send(403, {"error": "forbidden"})
            u = urllib.parse.urlparse(self.path)
            if method == "GET" and u.path in ("/ui", "/"):
                return self._send(200, UI.replace("__TOKEN__", api.token), "text/html; charset=utf-8")
            if self.headers.get("X-Fleet-Api") != api.token:
                return self._send(401, {"error": "bad or missing X-Fleet-Api token"})
            body = {}
            if method in ("POST", "PUT"):
                try:
                    body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                except ValueError:
                    return self._send(400, {"error": "bad json"})
            p = [x for x in u.path.split("/") if x]
            s = api.site
            try:
                if p[:2] == ["v1", "pcs"] and method == "GET" and len(p) == 2:
                    return self._send(200, {"pcs": api.pcs(), "models_cached": s.prov_status, "site_range": api.pc_range})
                if p[:2] == ["v1", "pcs"] and method == "POST" and len(p) == 3 and p[2] == "install-all":
                    return self._send(200, api.install(all_=True))
                if p[:2] == ["v1", "pcs"] and method == "POST" and len(p) == 3 and p[2] == "rerun-all":
                    return self._send(200, api.rerun(all_=True))
                if p == ["v1", "gizmo", "exec-candidates"]:
                    return self._send(200, {"candidates": api.gizmo().exec_candidates()})
                if p[:2] == ["v1", "pcs"] and method == "POST" and len(p) == 3 and p[2] == "remove-all":
                    return self._send(200, api.remove(all_=True))
                if p[:2] == ["v1", "pcs"] and method == "POST" and len(p) == 4:
                    n, act = p[2], p[3]
                    if act == "preflight":
                        return self._send(200, api.preflight(n))
                    if act == "install":
                        return self._send(200, api.install(n))
                    if act == "remove":
                        return self._send(200, api.remove(n))
                    if act == "rerun":
                        return self._send(200, api.rerun(n))
                    if act in ("update", "logs"):
                        j = s.add_job(n, "update_agent" if act == "update" else "collect_logs")
                        return self._send(200, {"ok": True, "job": j["id"]})
                if p[:2] == ["v1", "jobs"] and len(p) == 3:
                    j = s.jobs.get(p[2])
                    return self._send(200 if j else 404, j or {"error": "unknown job"})
                if p == ["v1", "discover"]:
                    return self._send(200, {"hosts": api.discover()})
                if p == ["v1", "gizmo", "credentials"] and method == "PUT":
                    api.creds.set(body["url"], body["user"], body["password"])
                    return self._send(200, {"ok": True, "stored": "encrypted, VM only"})
                if p == ["v1", "gizmo", "status"]:
                    c = api.creds.get()
                    try:
                        hs = api.gizmo().hosts() if c else None
                    except fg.GizmoError as e:
                        return self._send(200, {"configured": bool(c), "error": str(e)})
                    return self._send(200, {"configured": bool(c), "url": (c or {}).get("url"), "hosts": len(hs or [])})
                if p == ["v1", "settings"]:
                    if method == "PUT":
                        bad = _check_settings(body)
                        if bad:
                            return self._send(400, {"error": bad})
                        s.meta.setdefault("settings", {}).update({k: body[k] for k in SETTING_KEYS if k in body}); s.save_meta()
                    return self._send(200, {k: s.setting(k) for k in SETTING_KEYS} | {"gizmo": {"configured": s.gizmo_configured, "error": s.gizmo_err, "age_s": round(time.time() - s.gizmo_ok_ts) if s.gizmo_ok_ts else None}})
            except fn.FleetError as e:
                return self._send(e.code, {"error": str(e)})
            except fg.GizmoError as e:
                return self._send(502, {"error": str(e)})
            except KeyError as e:
                return self._send(400, {"error": f"missing {e}"})
            self._send(404, {"error": "not found"})

        def do_GET(self): self.route("GET")
        def do_POST(self): self.route("POST")
        def do_PUT(self): self.route("PUT")
    return H


def serve_api(api: Api, port=8098, bind=None, edge: Edge | None = None):
    """Loopback listener always; a second listener on `bind` (the VM LAN IP) only when an Access edge is configured."""
    srv = ThreadingHTTPServer(("127.0.0.1", port), make_handler(api))
    threading.Thread(target=srv.serve_forever, daemon=True, name="api").start()
    if bind and edge and bind not in ("127.0.0.1", "localhost"):
        lan = ThreadingHTTPServer((bind, port), make_handler(api, edge, lan=True))
        threading.Thread(target=lan.serve_forever, daemon=True, name="api-lan").start()
        srv.lan = lan
    return srv
