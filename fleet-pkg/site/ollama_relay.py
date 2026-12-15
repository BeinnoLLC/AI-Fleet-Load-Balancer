#!/usr/bin/env python3
"""Hostname-aware localhost relay: public per-PC Ollama hostnames -> PC agents.

Cloudflare Tunnel (connector on this VM) terminates ollama1..ollama11.
medianetcafe.com and forwards to http://127.0.0.1:$OLLAMA_RELAY_PORT.
This relay is the trust boundary on the VM:

- Binds localhost only; exactly ollama<N>.medianetcafe.com Host headers map
  to PC medianet<N> (controller registry name). Unknown hosts: 404.
- Injects that PC's X-Fleet-Token from the controller state file at request
  time (never logged, never from the client). The PC agent also enforces its
  source-IP allowlist (this VM) + token, so direct-to-PC public routes would
  403/time out -- which is why the relay exists.
- Allowlist only: GET /api/version /api/tags /api/ps, POST /api/show
  /api/generate /api/chat /api/embed /api/embeddings. Everything else
  (admin/diagnostic/pull/delete/... paths, other methods): 403/405.
- No cross-PC fallback: an unreachable or tokenless PC is a 502 naming that
  PC. Responses stream through chunked, preserving streaming semantics.

Run as root (systemd unit fleet-pkg/phase2/ollama-relay.service) so it can
read the controller state file (mode 0700 root) at request time.
Env: OLLAMA_RELAY_PORT (default 11436),
     OLLAMA_RELAY_STATE (default /var/lib/openjev-fleet/site/state/fleet-state.json)
"""
from __future__ import annotations

import http.client
import json
import os
import re
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HOST_RE = re.compile(r"^ollama(\d{1,2})\.medianetcafe\.com$")
GET_PATHS = {"/api/version", "/api/tags", "/api/ps"}
POST_PATHS = {"/api/show", "/api/generate", "/api/chat", "/api/embed", "/api/embeddings"}
BLOCKED_PREFIXES = ("/gpu/", "/site/", "/pc/", "/fleet/", "/admin",
                    "/api/pull", "/api/push", "/api/create", "/api/delete",
                    "/api/copy", "/api/blobs")
GATE_URL = os.environ.get("OLLAMA_RELAY_GATE", "http://127.0.0.1:8096")
MAX_BODY = 16 * 1024 * 1024
UPSTREAM_TIMEOUT = 300

STATE_PATH = os.environ.get("OLLAMA_RELAY_STATE",
                            "/var/lib/openjev-fleet/site/state/fleet-state.json")
_state_cache = {"mtime": None, "nodes": {}}
_state_lock = threading.Lock()


def gate(action, payload):
    """Ask the controller (loopback) to book/release the PC's single slot. -> (status, dict). Fail closed on any error."""
    try:
        u = urllib.parse.urlsplit(GATE_URL)
        c = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=5)
        c.request("POST", "/relay/" + action, body=json.dumps(payload), headers={"Content-Type": "application/json"})
        r = c.getresponse()
        data = json.loads(r.read() or b"{}")
        c.close()
        return r.status, data if isinstance(data, dict) else {}
    except Exception as e:
        log(f"gate {action} error={type(e).__name__}")
        return 503, {"error": "controller_gate_unreachable"}


def log(msg):
    print(f"ollama-relay: {msg}", file=sys.stderr, flush=True)


def load_nodes():
    """Controller registry nodes, re-read when the state file changes."""
    try:
        mtime = os.path.getmtime(STATE_PATH)
    except OSError:
        return {}
    with _state_lock:
        if _state_cache["mtime"] == mtime:
            return _state_cache["nodes"]
        try:
            with open(STATE_PATH, encoding="utf-8") as fh:
                nodes = (json.load(fh) or {}).get("nodes") or {}
        except Exception as e:
            log(f"state read failed: {type(e).__name__}")
            return _state_cache["nodes"]
        _state_cache.update(mtime=mtime, nodes=nodes)
        return nodes


def resolve_pc(host):
    """(pc_name, ip, port, token) for a public hostname, or None."""
    m = HOST_RE.match((host or "").strip().lower().split(":")[0])
    if not m:
        return None
    num = int(m.group(1))
    nodes = load_nodes()
    for name in (f"medianet{num}", f"ollama{num}"):
        v = nodes.get(name)
        if not isinstance(v, dict) or v.get("status") != "approved":
            continue
        ip, port = None, 11434
        url = v.get("serve_url") or ""
        if url:
            u = urllib.parse.urlparse(url)
            ip = u.hostname
            if u.port:
                port = u.port
        ip = ip or v.get("ip")
        if v.get("port"):
            try:
                port = int(v["port"])
            except (TypeError, ValueError):
                pass
        return name, ip, port, v.get("token") or ""
    return None


class RelayHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def _json(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _reject_method(self):
        self._json(405, {"error": "method_not_allowed"})

    do_DELETE = do_PUT = do_PATCH = do_HEAD = do_OPTIONS = _reject_method

    def _handle(self):
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        host = self.headers.get("Host", "")
        if path == "/healthz" and host.split(":")[0] in ("localhost", "127.0.0.1"):
            return self._json(200, {"ok": True, "relay": "ollama-per-pc"})
        target = resolve_pc(host)
        if target is None:
            return self._json(404, {"error": "unknown_host"})
        pc, ip, port, token = target
        if path.startswith(BLOCKED_PREFIXES):
            return self._json(403, {"error": "path_not_allowed", "device": pc})
        allowed = GET_PATHS if self.command == "GET" else POST_PATHS
        if path not in allowed:
            return self._json(403, {"error": "path_not_allowed", "device": pc})
        if not token:
            return self._json(502, {"error": "pc_token_missing", "device": pc})
        if not ip:
            return self._json(502, {"error": "pc_unreachable", "device": pc})
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return self._json(400, {"error": "bad_content_length", "device": pc})
        if length < 0 or length > MAX_BODY:
            return self._json(413, {"error": "body_too_large", "device": pc})
        body = self.rfile.read(length) if length else b""
        code, g = gate("acquire", {"pc": pc})
        if code != 200 or not g.get("lease"):
            return self._json(code if code != 200 else 503, {**g, "device": pc})
        try:
            self._proxy(host, pc, path, parsed, ip, port, token, body)
        finally:
            gate("release", {"lease": g["lease"]})

    def _proxy(self, host, pc, path, parsed, ip, port, token, body):
        fwd_path = path + (("?" + parsed.query) if parsed.query else "")
        headers = {"X-Fleet-Token": token}
        for k in ("Content-Type", "Accept"):
            if self.headers.get(k):
                headers[k] = self.headers[k]
        t0 = time.monotonic()
        conn = None
        try:
            conn = http.client.HTTPConnection(ip, port, timeout=UPSTREAM_TIMEOUT)
            conn.request(self.command, fwd_path, body=body or None, headers=headers)
            r = conn.getresponse()
        except Exception as e:
            log(f"{self.command} {host} -> {pc} {path} error={type(e).__name__}")
            if conn is not None:
                conn.close()
            return self._json(502, {"error": "pc_unreachable", "device": pc})
        self.send_response(r.status)
        ctype = r.getheader("Content-Type")
        if ctype:
            self.send_header("Content-Type", ctype)
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        try:
            while True:
                chunk = r.read(4096)
                if not chunk:
                    break
                self.wfile.write(b"%x\r\n%s\r\n" % (len(chunk), chunk))
                self.wfile.flush()
            self.wfile.write(b"0\r\n\r\n")
        except (OSError, BrokenPipeError):
            pass
        finally:
            conn.close()
        log(f"{self.command} {host} -> {pc} {path} status={r.status} "
            f"latency_s={time.monotonic() - t0:.2f}")


    do_GET = _handle
    do_POST = _handle


def main():
    port = int(os.environ.get("OLLAMA_RELAY_PORT", "11436"))
    srv = ThreadingHTTPServer(("127.0.0.1", port), RelayHandler)
    log(f"listening on 127.0.0.1:{port} state={STATE_PATH}")
    srv.serve_forever()


if __name__ == "__main__":
    main()
