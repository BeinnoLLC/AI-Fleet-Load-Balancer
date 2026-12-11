"""Gizmo (cafe server) connector + encrypted credential store (stdlib; openssl for encryption at rest).

The only thing it does on the Gizmo server: keep ONE script task "openjev-node-enroll" and ONE client task bound to
the startup activation (plus login), enable/disable it, and read hosts/status. Enum values (script type, activation)
are resolved from the server's own /openapi/v3.json at runtime - nothing is hard-coded.
"""
from __future__ import annotations

import base64
import json
import time
import os
import subprocess
import urllib.error
import urllib.request

import fleet_platform as fp

TASK_NAME = "openjev-node-enroll"


class GizmoError(Exception):
    pass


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


class Gizmo:
    def __init__(self, url, user, password, timeout=15):
        self.url, self.timeout = url.rstrip("/"), timeout
        self.auth = "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()
        self._spec = None

    def req(self, method, path, body=None):
        r = urllib.request.Request(self.url + path, data=json.dumps(body).encode() if body is not None else None, method=method,
                                   headers={"Authorization": self.auth, "Content-Type": "application/json", "Accept": "application/json"})
        try:
            with urllib.request.urlopen(r, timeout=self.timeout) as resp:
                raw = resp.read()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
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
        for t in _items(self.req("GET", "/api/v3/tasks")) or []:
            if t.get("name") == TASK_NAME:
                return t
        return None

    def ensure_enroll_task(self, script: str, enabled: bool = True) -> dict:
        t = self.find_task()
        body = {"name": TASK_NAME, "type": self._pick("ScriptTypes", "powershell"), "script": script, "wait": False, "hide": True}
        if t:
            self.req("PUT", f"/api/v3/tasks/{t['id']}/script", body)
            tid = t["id"]
        else:
            r = self.req("POST", "/api/v3/tasks/script", body)
            tid = (r.get("result") if isinstance(r.get("result"), dict) else r).get("id")
        existing = [c for c in (_items(self.req("GET", "/api/v3/clienttasks")) or []) if c.get("taskId") == tid]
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
        for c in _items(self.req("GET", "/api/v3/clienttasks")) or []:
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
        now = time.time()
        if not getattr(self, "_hosts_at", 0) or now - self._hosts_at > 60:
            self._hosts, self._hosts_at = _items(self.req("GET", "/api/v3/hosts")) or [], now
        hs = self._hosts
        try:
            st = {s.get("hostId", s.get("id")): s for s in (_items(self.req("GET", "/api/v3/hosts/status")) or [])}
        except GizmoError:
            st = {}
        out = []
        for h in hs:
            s = st.get(h.get("id"))
            if s is None:   # not in the list view: ask the single-host endpoint
                try:
                    r = self.req("GET", f"/api/v3/hosts/{h.get('id')}/status")
                    s = (r.get("result") if isinstance(r, dict) and isinstance(r.get("result"), dict) else r) or {}
                except GizmoError:
                    s = {}
            e = parse_status(s)
            e.update(id=h.get("id"), name=h.get("name") or h.get("hostName"), ip=h.get("ipAddress") or h.get("ip"), raw_status=s)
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
