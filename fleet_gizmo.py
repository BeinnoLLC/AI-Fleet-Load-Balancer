"""Gizmo (cafe server) connector + encrypted credential store (stdlib; openssl for encryption at rest).

The only thing it does on the Gizmo server: keep ONE script task "openjev-node-enroll" and ONE client task bound to
the startup activation (plus login), enable/disable it, and read hosts/status. Enum values (script type, activation)
are resolved from the server's own /openapi/v3.json at runtime - nothing is hard-coded.
"""
from __future__ import annotations

import base64
import re
import json
import time
import os
import subprocess
import urllib.error
import urllib.request

import fleet_platform as fp

DEFAULT_URL = "http://192.168.1.1"
TASK_NAME = "openjev-node-enroll"


class GizmoError(Exception):
    pass


class GizmoAuthError(GizmoError):
    """Gizmo answered 401/403: names the exact operation that needs credentials."""
    def __init__(self, op: str, status: int):
        super().__init__(f"Gizmo answered {status} to {op}: credentials are needed for this operation")
        self.op, self.status = op, status



class Creds:
    """AES-256-CBC (openssl, PBKDF2) with a random key file; file modes 0600. Never logged, never leaves the VM."""

    def __init__(self, path=None, keyfile=None):
        self.path = path or os.path.join(fp.DATA_DIR, "site", "gizmo.enc")
        self.keyfile = keyfile or os.environ.get("FLEET_CREDS_KEY") or os.path.join(os.path.dirname(fp.CONF_FILE), "creds.key")

    def _key(self):
        if not os.path.exists(self.keyfile):
            fp.write_private(self.keyfile, base64.b64encode(os.urandom(48)).decode())
        return self.keyfile

    def _ossl(self, args, data):
        r = subprocess.run(["openssl", "enc", "-aes-256-cbc", "-pbkdf2", "-iter", "100000", "-pass", f"file:{self._key()}", "-a", "-A", *args], input=data, capture_output=True)
        if r.returncode:
            raise GizmoError("openssl failed (is it installed?)")
        return r.stdout

    def set(self, url: str, user: str, password: str) -> None:
        enc = self._ossl([], json.dumps({"url": url.rstrip("/"), "user": user, "password": password}).encode())
        fp.write_private(self.path, enc.decode())

    def get(self) -> dict | None:
        try:
            return json.loads(self._ossl(["-d"], open(self.path, "rb").read()))
        except (OSError, ValueError, GizmoError):
            return None

    def clear(self):
        try:
            os.remove(self.path)
        except OSError:
            pass


def _items(x):
    if isinstance(x, list):
        return x
    if isinstance(x, dict):
        for k in ("result", "data", "items", "values", "hosts", "tasks"):
            if k in x:
                r = _items(x[k])
                if r is not None:
                    return r
    return None


def parse_status(s: dict) -> dict:
    """Map a Gizmo host-status object to what eligibility needs: locked, session (+ user), off, out of order.
    The field names are matched by meaning (lock / user / session / inuse), so a rename in the server is logged
    (`fields`) rather than silently mis-read. `known` is False when lock or session cannot be determined: callers
    must then treat the PC as NOT eligible (fail closed)."""
    if isinstance(s, dict) and isinstance(s.get("sessions"), list) and "isLocked" in s:   # real Gizmo 3 shape
        ss = s["sessions"]
        who = next((x.get("username") for x in ss if isinstance(x, dict) and x.get("username")), None)
        conn = s.get("isConnected")
        return {"locked": bool(s["isLocked"]) if isinstance(s["isLocked"], bool) else None, "session": len(ss) > 0, "session_user": who, "session_count": len(ss),
                "connected": conn if isinstance(conn, bool) else None, "maintenance": bool(s.get("isInMaintenance")),
                "known": isinstance(s["isLocked"], bool) and isinstance(conn, bool), "off": conn is False,
                "out_of_order": bool(s.get("isOutOfOrder")), "customer_active": len(ss) > 0, "state": None,
                "fields": {"locked": "isLocked", "session": ["sessions"], "connected": "isConnected"}}
    locked, locked_key, sess_keys, who, session = None, None, [], None, False
    for k, v in (s or {}).items():
        kl = k.lower()
        if "lock" in kl:
            if locked is None and isinstance(v, (bool, int)):
                locked, locked_key = bool(v), k
            elif locked is None and isinstance(v, str) and v.lower() in ("locked", "unlocked", "true", "false"):
                locked, locked_key = v.lower() in ("locked", "true"), k
        elif any(w in kl for w in ("user", "session", "inuse", "busy")):
            sess_keys.append(k)
            if isinstance(v, (int, str, bool)) and v not in (0, "", "0", False):
                session = True
                if isinstance(v, str) and "name" in kl:
                    who = v
    state = str((s or {}).get("state", "")).lower()
    if state in ("inuse", "busy", "occupied", "active"):
        session = True
    off = (s or {}).get("isOnline") is False or state in ("off", "offline", "closed", "shutdown")
    return {"locked": locked, "session": session, "session_user": who, "known": locked is not None and bool(sess_keys or state),
            "off": off, "out_of_order": bool((s or {}).get("isOutOfOrder")), "customer_active": session, "state": (s or {}).get("state"),
            "fields": {"locked": locked_key, "session": sorted(set(sess_keys))}}


def derive_ip(name, number=None):
    """MEDIANETn is PC number n at 192.168.1.(100+n)."""
    m = re.search(r"(\d+)$", name or "")
    n = int(m.group(1)) if m else (number if isinstance(number, int) else None)
    return f"192.168.1.{100 + n}" if n and 1 <= n <= 99 else None


def rule_eligible(e: dict, require_locked: bool = False) -> bool:
    """The cafe rule, before the settle delay: connected, no session, not out of order, not in maintenance (and locked, if required)."""
    return bool(e.get("known") and e.get("connected") and (e.get("locked") or not require_locked) and not e.get("session") and not e.get("out_of_order") and not e.get("maintenance"))


def probe_anonymous(url=None, timeout=8) -> dict:
    """What can be done WITHOUT credentials from this machine. Returns status codes, field names and counts only (no usernames)."""
    base = (url or DEFAULT_URL).rstrip("/")

    def call(method, path, data=None):
        rq = urllib.request.Request(base + path, data=data, method=method, headers={"Content-Type": "application/json", "Accept": "application/json"})
        try:
            with urllib.request.urlopen(rq, timeout=timeout) as r:
                raw = r.read()
                try:
                    return r.status, json.loads(raw) if raw else None, dict(r.headers)
                except ValueError:
                    return r.status, None, dict(r.headers)
        except urllib.error.HTTPError as e:
            return e.code, None, dict(e.headers or {})
        except OSError as ex:
            return 0, {"error": str(ex)[:120]}, {}
    out = {"url": base, "checks": {}}
    for name, path in (("hosts", "/api/v3/hosts"), ("hosts_status", "/api/v3/hosts/status"), ("clienttasks", "/api/v3/clienttasks")):
        code, body, _ = call("GET", path)
        items = _items(body) if body is not None else None
        c = {"status": code, "count": len(items) if items is not None else None}
        if items:
            c["fields"] = sorted(items[0].keys()) if isinstance(items[0], dict) else None
            sess = [x for it in items if isinstance(it, dict) for x in (it.get("sessions") or []) if isinstance(x, dict)]
            if sess:
                c["session_fields"] = sorted(sess[0].keys())
        if name == "hosts_status" and items:
            ps = [parse_status(it) for it in items if isinstance(it, dict)]
            c["summary"] = {"hosts": len(ps), "connected": sum(1 for p in ps if p.get("connected")), "locked": sum(1 for p in ps if p.get("locked")),
                            "with_session": sum(1 for p in ps if p.get("session")), "out_of_order": sum(1 for p in ps if p.get("out_of_order")),
                            "maintenance": sum(1 for p in ps if p.get("maintenance")), "eligible_by_rule": sum(1 for p in ps if rule_eligible(p)), "eligible_if_locked_required": sum(1 for p in ps if rule_eligible(p, True)),
                            "unreadable": sum(1 for p in ps if not p.get("known"))}
            c["names"] = sorted(str(it.get("name")) for it in items if isinstance(it, dict) and it.get("name"))
        out["checks"][name] = c
    code, _, hdr = call("OPTIONS", "/api/v3/tasks/script")
    out["checks"]["options_tasks_script"] = {"status": code, "allow": hdr.get("Allow") or hdr.get("allow")}
    code, _, _ = call("POST", "/api/v3/tasks/script", b"{")      # malformed body: cannot create anything; 401/403 = needs auth, 400/415/422 = reached validation
    out["checks"]["post_tasks_script_malformed"] = {"status": code}
    out["conclusion"] = {"reads_need_auth": any(out["checks"][k]["status"] in (401, 403) for k in ("hosts", "hosts_status", "clienttasks")),
                         "task_create_needs_auth": True if code in (401, 403) else (False if code in (400, 415, 422) else "unknown")}
    return out


class Gizmo:
    def __init__(self, url=None, user=None, password=None, timeout=15):
        self.url, self.timeout = (url or DEFAULT_URL).rstrip("/"), timeout
        self.auth = ("Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()) if user else None   # None = anonymous
        self._spec = None

    def req(self, method, path, body=None):
        r = urllib.request.Request(self.url + path, data=json.dumps(body).encode() if body is not None else None, method=method,
                                   headers={**({"Authorization": self.auth} if self.auth else {}), "Content-Type": "application/json", "Accept": "application/json"})
        try:
            with urllib.request.urlopen(r, timeout=self.timeout) as resp:
                raw = resp.read()
                try:
                    return json.loads(raw) if raw else {}
                except ValueError:
                    raise GizmoError(f"Gizmo {method} {path}: answer is not JSON (wrong address?)")
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                raise GizmoAuthError(f"{method} {path}", e.code)
            raise GizmoError(f"Gizmo {method} {path} -> HTTP {e.code} {e.read()[:150].decode('utf-8', 'replace')}")
        except OSError as e:
            raise GizmoError(f"Gizmo unreachable: {e}")

    def spec(self):
        if self._spec is None:
            self._spec = self.req("GET", "/openapi/v3.json")
        return self._spec

    def enum(self, schema_name):
        sc = (self.spec().get("components", {}).get("schemas", {}) or {}).get(schema_name)
        if not sc:
            raise GizmoError(f"schema {schema_name} not in the server's OpenAPI spec")
        vals = sc.get("enum") or []
        names = sc.get("x-enum-varnames") or sc.get("x-enumNames") or sc.get("x-enum-names") or []
        if not vals:
            # Gizmo v3 documents integer enums only in prose: "Values: 0 = Batch, 1 = VbScript, ..."
            for num, nm in re.findall(r"(-?\d+)\s*=\s*([A-Za-z][\w ]*?)\s*(?:,|$)", sc.get("description") or ""):
                vals.append(int(num)); names.append(nm.strip())
        if len(names) != len(vals):
            raise GizmoError(f"cannot map names for {schema_name}: {sc}")
        return dict(zip([str(n).lower() for n in names], vals))

    def _pick(self, schema, *words):
        m = self.enum(schema)
        for w in words:
            for n, v in m.items():
                if w in n:
                    return v
        raise GizmoError(f"{schema}: none of {words} in {sorted(m)}")

    def find_task(self):
        # Gizmo v3 lists tasks as {"Type": n, "Model": {"Id":.., "Name":..}} (PascalCase); accept flat camelCase too.
        for t in _items(self.req("GET", "/api/v3/tasks?Pagination.Limit=500")) or []:
            m = t.get("Model") if isinstance(t.get("Model"), dict) else t
            name = m.get("name", m.get("Name"))
            if name == TASK_NAME:
                return {"id": m.get("id", m.get("Id")), "name": name}
        return None

    def ensure_enroll_task(self, script: str, enabled: bool = True) -> dict:
        t = self.find_task()
        try:
            stype = self._pick("ScriptTypes", "powershell")
        except GizmoError:
            # No PowerShell script type on this Gizmo (only Batch/VbScript/AutoIt/Registry): wrap it in a Batch line.
            stype = self._pick("ScriptTypes", "batch")
            script = ps_to_batch(script)
        body = {"name": TASK_NAME, "type": stype, "script": script, "wait": False, "hide": True}
        if t:
            self.req("PUT", f"/api/v3/tasks/{t['id']}/script", body)
            tid = t["id"]
        else:
            r = self.req("POST", "/api/v3/tasks/script", body)
            tid = (r.get("result") if isinstance(r.get("result"), dict) else r).get("id")
        existing = [c for c in (_items(self.req("GET", "/api/v3/clienttasks?Pagination.Limit=500")) or []) if c.get("taskId") == tid]
        have = {c.get("activation"): c for c in existing}
        want = [("startup", self._pick("ClientTaskActivationType", "startup", "clientstart", "boot")),
                ("login", self._pick("ClientTaskActivationType", "login", "logon"))]
        for _, act in want:
            c = have.get(act)
            if c is None:
                c = self.req("POST", "/api/v3/clienttasks", {"taskId": tid, "activation": act, "useOrder": 0, "isEnabled": enabled})
                c = c.get("result") if isinstance(c.get("result"), dict) else c
            cid = c.get("id")
            if cid is not None and bool(c.get("isEnabled", enabled)) != enabled:
                self.req("PUT", f"/api/v3/clienttasks/{cid}/{'enable' if enabled else 'disable'}")
        return {"taskId": tid, "enabled": enabled, "activations": [a for _, a in want]}

    def set_enabled(self, enabled: bool):
        t = self.find_task()
        if not t:
            return False
        for c in _items(self.req("GET", "/api/v3/clienttasks?Pagination.Limit=500")) or []:
            if c.get("taskId") == t["id"]:
                self.req("PUT", f"/api/v3/clienttasks/{c['id']}/{'enable' if enabled else 'disable'}")
        return True

    def status_fields(self) -> list:
        """Property names of the server's own host-status schema (for the log / panel; never assumed)."""
        for name, sc in (self.spec().get("components", {}).get("schemas", {}) or {}).items():
            if "host" in name.lower() and "status" in name.lower() and isinstance(sc, dict) and sc.get("properties"):
                return sorted(sc["properties"])
        return []

    def hosts(self) -> list:
        """Anonymous-capable: hosts/status alone carries name, lock, connection and sessions. /hosts (cached 60 s) only adds IPs when it answers."""
        rows = _items(self.req("GET", "/api/v3/hosts/status")) or []
        now = time.time()
        if not getattr(self, "_hosts_at", 0) or now - self._hosts_at > 60:
            try:
                self._hosts = _items(self.req("GET", "/api/v3/hosts")) or []
            except GizmoError:
                self._hosts = getattr(self, "_hosts", [])
            self._hosts_at = now
        ip_by_id = {h.get("id"): (h.get("ipAddress") or h.get("ip")) for h in self._hosts}
        out = []
        for s in rows:
            e = parse_status(s)
            hid = s.get("hostId", s.get("id"))
            ip, src = ip_by_id.get(hid), "gizmo"
            if not ip:
                ip, src = derive_ip(s.get("name"), s.get("number")), "name-number"
            e.update(id=hid, name=s.get("name") or s.get("hostName"), ip=ip, ip_source=src, raw_status={k: v for k, v in s.items() if k != "sessions"})
            out.append(e)
        return out

    def exec_candidates(self) -> list:
        """Every operation in the server's own OpenAPI spec that could run something on a host now (to be reviewed by a human)."""
        words = ("execute", "run", "launch", "command", "shell", "deploy", "notify", "script")
        out = []
        for path, ops in (self.spec().get("paths") or {}).items():
            for method, op in ops.items():
                if not isinstance(op, dict):
                    continue
                text = f"{path} {op.get('operationId', '')} {op.get('summary', '')} {op.get('description', '')}".lower()
                if any(w in text for w in words) and ("host" in text or "client" in text):
                    out.append({"method": method.upper(), "path": path, "operationId": op.get("operationId"), "summary": op.get("summary")})
        return out


def ps_to_batch(ps: str) -> str:
    """Run a PowerShell script from a Gizmo Batch task: base64 UTF-16LE via -EncodedCommand, so no quoting issues."""
    import base64
    body = "\n".join(l for l in ps.splitlines() if l.strip() and not l.lstrip().startswith("#"))
    enc = base64.b64encode(body.encode("utf-16-le")).decode()
    return ("@echo off\r\n"
            "powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -WindowStyle Hidden -EncodedCommand " + enc + "\r\n")
