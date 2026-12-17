"""In-process hub front against fake hosts on localhost (no network beyond 127.0.0.1).

The real _build_app() runs with its startup hook; the events DB is a temp file, never the
production events.db. A site controller (members) is a push-mode host whose sample is fed
with ingest_sample(..., members=...), exactly as the tunnel does.
"""
import asyncio
import inspect
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx


class FakeHost:
    """Answers GETs with a GPU/model listing and POST /api/chat with a reply naming this host.

    refuse: models answered 503 + Retry-After with the controller's "no PC available" body.
    reply: optional callable(path, body) -> bytes, the NDJSON/JSON answer instead of the default one.
    """

    def __init__(self, name, models, gpu=("NVIDIA GeForce RTX 3090", 24576), refuse=(), fail_body=None, served_by=None, served_header="x-served-by", reply=None,
                 ps_models=None, used_mb=500.0, yielded=False, response_status=200):
        self.name, self.posts, self.refuse, self.fail_body = name, [], set(refuse), fail_body
        self.reply = reply
        self.ps_models = list(ps_models or [])
        self.used_mb, self.yielded, self.response_status = float(used_mb), bool(yielded), int(response_status)
        self.temperature_c = 45.0
        self.served_by, self.served_header = served_by, served_header
        rows = [{"name": m, "size": s, "digest": "sha256:x"} for m, s in models.items()]
        outer = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _send(self, code, obj, ctype="application/json", extra=None):
                b = obj if isinstance(obj, bytes) else json.dumps(obj).encode()
                try:
                    self.send_response(code)
                    self.send_header("content-type", ctype)
                    self.send_header("content-length", str(len(b)))
                    for k, v in (extra or {}).items():
                        self.send_header(k, v)
                    self.end_headers()
                    self.wfile.write(b)
                except OSError:
                    pass

            def do_GET(self):
                if self.path.startswith("/gpu/status"):
                    return self._send(200, {"gpus": [{"index": 0, "name": gpu[0], "utilization_pct": 1.0, "memory_used_mb": outer.used_mb,
                                                      "memory_total_mb": float(gpu[1]), "temperature_c": outer.temperature_c}],
                                            "models": rows, "num_parallel": 2, "yielded": outer.yielded,
                                            "yield_until": time.time() + 600 if outer.yielded else None})
                if self.path.startswith("/api/ps"):
                    return self._send(200, {"models": outer.ps_models})
                return self._send(200, {"models": rows})

            def do_POST(self):
                n = int(self.headers.get("content-length") or 0)
                body = json.loads(self.rfile.read(n) or b"{}")
                if self.path.startswith("/api/show"):
                    return self._send(200, {"model_info": {}})
                outer.posts.append((self.path, body))
                if outer.response_status >= 400:
                    return self._send(outer.response_status, {"error": f"{outer.name} forced failure"})
                if body.get("model") in outer.refuse:
                    return self._send(503, outer.fail_body or {"error": "no PC available for this request"},
                                      extra={"retry-after": "3"})
                if outer.reply is not None:
                    return self._send(200, outer.reply(self.path, body), "application/x-ndjson")
                return self._send(200, json.dumps({"message": {"role": "assistant", "content": outer.name}, "done": True,
                                                         "eval_count": 20, "eval_duration": 400_000_000}).encode()
                                  + b"\n", "application/x-ndjson", extra={outer.served_header: outer.served_by} if outer.served_by else None)

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


def front_state(app) -> dict:
    """The _build_app() closure state (gpu monitor, health, queue) via a route endpoint."""
    for route in app.routes:
        if getattr(route, "path", None) == "/gpu/ingest":
            return inspect.getclosurevars(route.endpoint).nonlocals["state"]
    raise RuntimeError("no /gpu/ingest route")


def build(monkeypatch, tmp_path, hosts, env=None):
    """(app, state, events db path) for a hub front over hosts (fleet_hosts.json entries)."""
    import event_log
    import ollama_front
    import gpu_monitor
    import user_gpu
    db = str(tmp_path / "events.db")

    class TmpEventLog(event_log.EventLog):
        def __init__(self, db_path: str = db):
            super().__init__(db_path)

    monkeypatch.setattr(event_log, "EventLog", TmpEventLog)
    async def fake_local_gpus():
        return [{"index": 0, "name": "NVIDIA GeForce RTX 3090", "memory_total_mb": 16384,
                 "memory_used_mb": 500, "memory_free_mb": 15884, "temperature_c": 45,
                 "utilization_pct": 1.0}]
    monkeypatch.setattr(gpu_monitor, "read_local_gpus", fake_local_gpus)
    monkeypatch.setattr(user_gpu, "read_gpu_procs", lambda: [])
    monkeypatch.setattr(user_gpu, "display_gpu_indexes", lambda *a, **k: set())
    hf = tmp_path / "fleet_hosts.json"
    hf.write_text(json.dumps([{"name": "home", "url": "http://127.0.0.1:9", "route": False}] + hosts))
    monkeypatch.delenv("FLEET_STAGING", raising=False)
    for k, v in {"DEVICE_SELECT": "weakest_capable", "JEV_QUEUE_MAX_WAIT": "5", "JEV_PROXY_CONCURRENCY": "2",
                 "FLEET_STATE_DIR": str(tmp_path / "state"), **(env or {})}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(ollama_front, "ENABLE_GPU_ROUTE", True)
    monkeypatch.setattr(ollama_front, "FLEET_HOSTS_FILE", str(hf))
    monkeypatch.setattr(ollama_front, "FLEET_SELF_NAME", "home")
    monkeypatch.setattr(ollama_front, "UPSTREAM", "http://127.0.0.1:9")
    monkeypatch.setattr(ollama_front, "GPU_POLL_INTERVAL", 1.0)
    monkeypatch.setattr(ollama_front, "GPU_LEASE_FILE", tmp_path / "lease.json")
    app = ollama_front._build_app()
    return app, front_state(app), db


async def start(app, state, wait_for=()):
    for h in app.router.on_startup:
        await h()
    gpu = state["gpu"]
    for _ in range(60):
        online = {h["name"] for h in gpu.snapshot() if h.get("online")}
        if set(wait_for) <= online:
            return
        await asyncio.sleep(0.25)
    raise RuntimeError(f"hosts never came online: {wait_for}")


async def stop(state):
    # Not the app's shutdown hook: it arms a hard os._exit timer for the service.
    for key in ("yield_task", "placement_task"):
        t = state.get(key)
        if t is not None:
            t.cancel()
    for key in ("gpu", "health", "queue"):
        if state.get(key) is not None:
            await state[key].stop()
    await state["client"].aclose()


def client(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://front", timeout=30)


def site_pc(i, models, total_mb=8192, used_mb=500, name=None):
    return {"name": name or f"medianet{i}", "online": True, "ollama_ok": True, "status": "approved",
            "models": [{"name": m} for m in models],
            "gpus": [{"name": "NVIDIA GeForce RTX 3070", "memory_total_mb": total_mb, "memory_used_mb": used_mb, "temperature_c": 45, "utilization_pct": 1.0}]}


def feed_site(state, name, members, models):
    """One controller heartbeat: GPUs and models of its member PCs, as the tunnel ingests them."""
    gpus = [dict(g, name=f"{m['name']}: {g['name']}", index=i) for i, m in enumerate(members) for g in m["gpus"]]
    rows = [{"name": m, "size": s, "digest": "sha256:x"} for m, s in models.items()]
    assert state["gpu"].ingest_sample(name, gpus, rows, members=members)


def events(db, kind=None):
    import sqlite3
    q = "SELECT kind, chosen_upstream, model, status, why FROM events" + (" WHERE kind=?" if kind else "") + " ORDER BY id"
    with sqlite3.connect(db) as c:
        return c.execute(q, (kind,) if kind else ()).fetchall()
