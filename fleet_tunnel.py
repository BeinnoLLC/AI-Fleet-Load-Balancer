"""Reverse tunnel: a site controller dials OUT to the hub over one WebSocket; the hub then routes inference
requests down it exactly like to any peer host (httpx transport mounted for *.tunnel.fleet).

Frames (JSON text):  hub->site  req{id,m,p,h,b64} | cancel{id} | ping
                     site->hub  head{id,status,h} | chunk{id,b64} | end{id} | err{id,msg} | state{gpus,models,slots,yielded,nodes}
                                | pick{id,pc}   the PC chosen for request id, sent before that PC answers (optional;
                                                a hub that does not know the frame ignores it)
"""

import asyncio
import base64
import inspect
import json
import logging
import re
import threading
import time
import uuid

log = logging.getLogger("fleet_tunnel")
SUFFIX = ".tunnel.fleet"
SITE_ROLES = ("site-controller", "site-hub")
PICK_EXTENSION = "fleet_on_pick"      # httpx request extension: callable(pc_name) run when the site names its PC
_PICK_SAFE = re.compile(r"[^A-Za-z0-9._-]")


# ============================== hub side ==============================
class Session:
    def __init__(self, name, ws):
        self.name, self.ws = name, ws
        self.pending: dict[str, asyncio.Queue] = {}
        self.on_pick: dict = {}
        self.last_rx = time.time()
        self.state: dict = {}
        self.state_received_monotonic = None
        self.lock = asyncio.Lock()

    async def send(self, obj) -> None:
        async with self.lock:
            await self.ws.send_text(json.dumps(obj))

    def fail_all(self, msg="tunnel closed"):
        for q in self.pending.values():
            q.put_nowait({"t": "err", "msg": msg})


class Registry:
    def __init__(self):
        self.sessions: dict[str, Session] = {}

    def up_by_url(self, url: str) -> bool:
        host = url.split("//", 1)[-1].split(":")[0].split("/")[0]
        return host.endswith(SUFFIX) and host[: -len(SUFFIX)] in self.sessions


def _request_max_s() -> float:
    """Longest a tunnelled request may wait for its response head (FLEET_REQUEST_MAX_S, default 1 h)."""
    import os
    try:
        return max(1.0, float(os.environ.get("FLEET_REQUEST_MAX_S", "3600")))
    except ValueError:
        return 3600.0


def _httpx():
    import httpx
    return httpx


def make_transport(reg: Registry):
    httpx = _httpx()

    class _Body(httpx.AsyncByteStream):
        def __init__(self, sess, rid, q):
            self.sess, self.rid, self.q, self.done = sess, rid, q, False

        async def __aiter__(self):
            while True:
                m = await self.q.get()
                if m["t"] == "chunk":
                    yield base64.b64decode(m["b64"])
                elif m["t"] == "end":
                    self.done = True
                    return
                else:
                    self.done = True
                    raise httpx.ReadError(m.get("msg", "tunnel error"))

        async def aclose(self):
            self.sess.pending.pop(self.rid, None)
            if not self.done:
                try:
                    await self.sess.send({"t": "cancel", "id": self.rid})
                except Exception:
                    pass

    class WSTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            host = request.url.host
            sess = reg.sessions.get(host[: -len(SUFFIX)]) if host.endswith(SUFFIX) else None
            if sess is None:
                raise httpx.ConnectError(f"no tunnel for {host}")
            body = b"".join([c async for c in request.stream])
            rid = uuid.uuid4().hex[:12]
            q: asyncio.Queue = asyncio.Queue()
            sess.pending[rid] = q
            on_pick = request.extensions.get(PICK_EXTENSION)
            if callable(on_pick):
                sess.on_pick[rid] = on_pick
            hdrs = {k: v for k, v in request.headers.items() if k.lower() not in ("host", "content-length", "connection", "transfer-encoding", "x-fleet-pc", "x-fleet-target-pc", "x-fleet-controller")}   # a client never pins a PC through the hub
            try:
                await sess.send({"t": "req", "id": rid, "m": request.method, "p": request.url.raw_path.decode(), "h": hdrs,
                                 "b64": base64.b64encode(body).decode()})
                rt = (request.extensions.get("timeout") or {}).get("read") or _request_max_s()
                try:
                    head = await asyncio.wait_for(q.get(), timeout=rt)
                finally:
                    sess.on_pick.pop(rid, None)     # the reply head names the PC itself from here on
            except asyncio.TimeoutError:
                sess.pending.pop(rid, None)
                await sess.send({"t": "cancel", "id": rid})
                raise httpx.ReadTimeout("tunnel head timeout")
            except Exception as e:
                sess.pending.pop(rid, None)
                raise httpx.ConnectError(f"tunnel send failed: {e}")
            if head["t"] != "head":
                sess.pending.pop(rid, None)
                raise httpx.ConnectError(head.get("msg", "tunnel error"))
            return httpx.Response(head["status"], headers=head.get("h") or {}, stream=_Body(sess, rid, q))

    return WSTransport()


def _site_max_model_gb(cfg: dict, frame: dict) -> float:
    """Largest model (GB) the site (a group of cafe PCs) may be sent: min(PC ceiling, largest PC card's VRAM fit),
    by the shared rule in fleet_vramfit. site_max_model_gb, when configured, is a further hard ceiling."""
    import fleet_vramfit as vf
    limit, _ = vf.max_model_bytes(vf.largest_vram_mb((frame or {}).get("gpus")), pc=True)
    if cfg.get("site_max_model_gb"):
        limit = min(limit, int(float(cfg["site_max_model_gb"]) * 1e9))
    return limit / 1e9


def mount_tunnel(app, fst, state: dict | None):
    from fastapi import WebSocket
    from starlette.websockets import WebSocketDisconnect

    reg = Registry()
    app.state.tunnels = reg

    def tunnel_hosts():
        cfg = fst.config()
        out = []
        for n, sess in reg.sessions.items():
            v = fst._read().get("nodes", {}).get(n)
            if not v or v["status"] != "approved":
                continue
            out.append({"name": n, "url": f"http://{n}{SUFFIX}:11434", "mode": "push", "token": v["token"], "route": True,
                        "slots": max(1, int(sess.state.get("slots") or 1)), "secondary": True, "dynamic": True, "tunnel": True,
                        "max_model_gb": _site_max_model_gb(cfg, sess.state)})
        return out

    @app.on_event("startup")
    async def _tunnel_startup():
        try:
            await _tunnel_startup_inner()
        except Exception as e:  # the tunnel is optional: it must never keep the front from starting
            print(f"fleet_tunnel: NOT active: {e}", flush=True)

    async def _tunnel_startup_inner():
        gpu = (state or {}).get("gpu")
        client = (state or {}).get("client")
        if gpu is None or client is None:
            return
        orig = gpu.hosts.load

        def load():
            base = orig()
            have = {h.get("name") for h in base}
            return base + [h for h in tunnel_hosts() if h["name"] not in have]
        gpu.hosts.load = load

        class _SP(dict):
            def __setitem__(self, k, v):
                if SUFFIX in str(k):
                    v = (v[0], reg.up_by_url(str(k)))
                super().__setitem__(k, v)
        gpu.serve_probe = _SP(gpu.serve_probe)
        import httpx
        from httpx._utils import URLPattern
        client._mounts[URLPattern("all://*" + SUFFIX)] = make_transport(reg)
        client._mounts = dict(sorted(client._mounts.items()))

    @app.websocket("/fleet/tunnel")
    async def tunnel(ws: WebSocket):
        a = ws.headers.get("authorization", "")
        name, v = fst.node_by_token(a[7:].strip() if a.lower().startswith("bearer ") else "")
        if not name or v["status"] != "approved" or v.get("role") not in SITE_ROLES:
            await ws.close(code=4401)
            return
        await ws.accept()
        sess = Session(name, ws)
        old = reg.sessions.get(name)
        reg.sessions[name] = sess
        if old:
            old.fail_all("replaced by a new tunnel")
            try:
                await old.ws.close()
            except Exception:
                pass
        fst.audit("tunnel_up", name=name)

        async def pinger():
            while True:
                await asyncio.sleep(20)
                if time.time() - sess.last_rx > 75:
                    await ws.close(code=1011)
                    return
                await sess.send({"t": "ping"})
        pt = asyncio.create_task(pinger())
        try:
            while True:
                d = json.loads(await ws.receive_text())
                sess.last_rx = time.time()
                t = d.get("t")
                if t == "state":
                    book = (state or {}).get("pc_models")
                    if book is not None and isinstance(d.get("nodes"), list):
                        # per-PC model lists: stored, aged and never replaced by the controller list
                        # once a PC has sent its own (site_pc_models.PcModelBook)
                        try:
                            d = {**d, "nodes": book.apply(name, d["nodes"])}
                        except Exception as exc:
                            log.warning("per-PC model lists for %s: %s", name, exc)
                    sess.state = d
                    sess.state_received_monotonic = time.monotonic()
                    gpu = (state or {}).get("gpu")
                    if gpu is not None:
                        gpu.ingest_sample(name, d.get("gpus") or [], d.get("models"), members=d.get("nodes"),
                                          yielded={"yielded": d.get("yielded"), "yield_until": d.get("yield_until"), "yield_reason": d.get("yield_reason")})
                    # merge into the node's real heartbeat payload: a state frame must not wipe disk/mem/last_update
                    prev = (fst.live.get(name) or {}).get("payload") or {}
                    stats = {**(prev.get("stats") or {}), "nodes": d.get("nodes")}
                    if isinstance(d.get("asset_rollout"), dict):
                        stats["asset_rollout"] = d["asset_rollout"]     # canary rollout of PC runtime assets (dashboard)
                    fst.heartbeat(name, {**prev, "version": d.get("version") or prev.get("version"),
                                         "stats": stats, "reachable_nodes": d.get("nodes")})
                elif t == "pick":
                    # the site picked a PC for this request (sent before the PC answers); never fatal to the tunnel
                    cb = sess.on_pick.get(d.get("id"))
                    pc = _PICK_SAFE.sub("", str(d.get("pc") or ""))[:64]
                    if cb is not None and pc:
                        try:
                            cb(pc)
                        except Exception as exc:
                            log.warning("pick notice from %s: %s", name, exc)
                elif t in ("head", "chunk", "end", "err") and d.get("id") in sess.pending:
                    sess.pending[d["id"]].put_nowait(d)
        except (WebSocketDisconnect, Exception):
            pass
        finally:
            pt.cancel()
            if reg.sessions.get(name) is sess:
                del reg.sessions[name]
            sess.fail_all()
            fst.audit("tunnel_down", name=name)
    return reg


# ============================== site (VM) side ==============================
class TunnelClient(threading.Thread):
    """Keeps the outbound tunnel up and serves requests with `handler(method, path, headers, body)`
    -> (status, headers, iterable_of_bytes). `state_fn()` returns the aggregate state frame."""

    def __init__(self, url, headers, handler, state_fn, ctx=None, state_every=10.0):
        super().__init__(daemon=True, name="tunnel")
        self.url, self.headers, self.handler, self.state_fn, self.ctx, self.state_every = url, headers, handler, state_fn, ctx, state_every
        try:    # a handler that takes notify= is told to announce the PC it picks ("pick" frame); older ones are called as before
            self.handler_notifies = "notify" in inspect.signature(handler).parameters
        except (TypeError, ValueError):
            self.handler_notifies = False
        self.connected = False
        self.stop = threading.Event()
        self.cancelled: set = set()
        self.kick = threading.Event()      # set() asks for a state frame now (the site sets it when a PC turns busy / free)

    def run(self):
        import fleet_ws
        delay = 2.0
        while not self.stop.is_set():
            try:
                ws = fleet_ws.WSClient.connect(self.url, self.headers, ctx=self.ctx)
                self.connected, delay = True, 2.0
                self._serve(ws)
            except Exception as e:
                log.warning("tunnel: %s", e)
            self.connected = False
            self.stop.wait(delay)
            delay = min(30.0, delay * 2)

    def _serve(self, ws):
        alive = threading.Event()

        def pusher():
            while not alive.is_set() and not ws.closed:
                self.kick.clear()
                try:
                    ws.send_text(json.dumps({"t": "state", **self.state_fn()}))
                except Exception:
                    return
                # next frame at the usual tick, or about 1 s after kick() (a PC became busy / free), whichever is first
                if not alive.wait(1.0):
                    end = time.monotonic() + max(0.0, self.state_every - 1.0)
                    while not alive.is_set() and not self.kick.is_set() and time.monotonic() < end:
                        self.kick.wait(min(1.0, max(0.01, end - time.monotonic())))
        threading.Thread(target=pusher, daemon=True).start()
        try:
            while True:
                m = ws.recv()
                if m is None:
                    return
                d = json.loads(m)
                if d.get("t") == "req":
                    threading.Thread(target=self._one, args=(ws, d), daemon=True).start()
                elif d.get("t") == "cancel":
                    self.cancelled.add(d.get("id"))
        finally:
            alive.set()
            ws.close()

    def _one(self, ws, d):
        rid = d["id"]
        body_iter = None
        try:
            if rid in self.cancelled:
                return
            args = (d["m"], d["p"], d.get("h") or {}, base64.b64decode(d.get("b64") or ""))
            if self.handler_notifies:
                def notify(info, rid=rid):
                    if rid not in self.cancelled and isinstance(info, dict) and info.get("pc"):
                        ws.send_text(json.dumps({"t": "pick", "id": rid, "pc": str(info["pc"])[:64]}))
                status, hdrs, body_iter = self.handler(*args, notify=notify)
            else:
                status, hdrs, body_iter = self.handler(*args)
            if rid in self.cancelled:
                return
            ws.send_text(json.dumps({"t": "head", "id": rid, "status": status, "h": hdrs}))
            chunks = iter(body_iter)
            while rid not in self.cancelled:
                try:
                    chunk = next(chunks)
                except StopIteration:
                    if rid not in self.cancelled:
                        ws.send_text(json.dumps({"t": "end", "id": rid}))
                    return
                if rid in self.cancelled:
                    return
                if chunk:
                    ws.send_text(json.dumps({"t": "chunk", "id": rid, "b64": base64.b64encode(chunk).decode()}))
        except Exception as e:
            try:
                ws.send_text(json.dumps({"t": "err", "id": rid, "msg": str(e)[:200]}))
            except Exception:
                pass
        finally:
            try:
                close = getattr(body_iter, "close", None)
                if close:
                    close()
            except Exception:
                log.warning("tunnel response cleanup failed")
            finally:
                self.cancelled.discard(rid)
