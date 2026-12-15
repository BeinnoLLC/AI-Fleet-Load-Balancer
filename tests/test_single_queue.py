"""One queue for the whole system: a request waits only in the hub front's admission queue.

The cafe site controller never holds a request: it picks a free PC now or answers 503 + Retry-After
at once ("no PC available for this request", reason all_pcs_busy / ...), a PC agent serves one
inference at a time and answers a second one "busy" instead of letting it queue inside Ollama, and
the hub puts a refused request back into its own queue (no error row, nothing shed) until a PC is
free again, another machine takes it, or its normal queue time is over.
"""
import asyncio
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import fleet_admission as fa
import fleet_nodeagent as na
import fleet_site
import fleet_tunnel
from tests import inproc_front as F

MODEL = "gemma3:1b"
BIG = "qwen3:4b"
SIZES = {BIG: 2_500_000_000}


# ------------------------------------------------------------------ site controller
class FakePC:
    """A PC agent stand-in: answers POSTs with `status` after `hold` seconds."""

    def __init__(self, status=200, hold=0.0):
        outer = self
        self.status, self.hold, self.hits = status, hold, 0

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers.get("content-length") or 0))
                outer.hits += 1
                time.sleep(outer.hold)
                body = b'{"response":"ok","done":true}' if outer.status == 200 else b'{"error": "pc busy", "reason": "pc_busy"}'
                self.send_response(outer.status)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


def pc_row(port=1, **extra):
    return {"ip": "127.0.0.1", "port": port, "ts": time.time(), "models": [{"name": MODEL, "size": 1_000_000_000}], "ollama_ok": True,
            "gpus": [{"index": 0, "name": "RTX 3070", "memory_total_mb": 8192, "memory_used_mb": 500, "utilization_pct": 1, "temperature_c": 45}],
            "inflight": 0, "fails": 0, "open_until": 0, "vram_gb": 8.0, "loaded": [], **extra}


def make_site(tmp_path, pcs, monkeypatch=None):
    site = fleet_site.Site(str(tmp_path / "site"))
    site.pcs = pcs
    site.fst = SimpleNamespace(_read=lambda: {"nodes": {n: {"status": "approved", "token": "test-only", "role": "pc", "node_id": n} for n in pcs}},
                               audit=lambda *a, **k: None)
    site.inventory_routing = lambda p: "verified"
    site.eligibility = lambda n: (True, None, None)
    if monkeypatch is not None:      # the site may never sleep on the request path
        def no_sleep(s):
            raise AssertionError(f"the site slept {s}s while handling a request")
        monkeypatch.setattr(fleet_site, "time", SimpleNamespace(time=time.time, monotonic=time.monotonic, sleep=no_sleep))
    return site


def ask(site, model=MODEL, headers=None):
    t0 = time.monotonic()
    status, hdrs, body = site.handle("POST", "/api/generate", {"content-type": "application/json", **(headers or {})},
                                     json.dumps({"model": model}).encode())
    raw = b"".join(body)
    return status, hdrs, raw, time.monotonic() - t0


def test_site_refuses_at_once_when_every_pc_is_busy(tmp_path, monkeypatch):
    site = make_site(tmp_path, {"medianet1": pc_row(inflight=1), "medianet2": pc_row(inflight=1)}, monkeypatch)
    status, hdrs, raw, took = ask(site)
    doc = json.loads(raw)
    assert status == 503 and hdrs["retry-after"] == "3" and took < 0.5
    assert doc["reason"] == "all_pcs_busy" and doc["queued"] is False and (doc["pcs_free"], doc["pcs_busy"]) == (0, 2)
    assert hdrs["x-fleet-refusal"] == "all_pcs_busy"
    assert fa.is_site_refusal(status, raw.decode())          # the wording the hub requeues on
    assert [p["inflight"] for p in site.pcs.values()] == [1, 1]      # nothing was reserved or stacked on a busy PC


def test_site_refusal_says_why(tmp_path, monkeypatch):
    site = make_site(tmp_path, {"medianet1": pc_row()}, monkeypatch)
    status, _, raw, _ = ask(site, model="qwen3:4b")                    # a free PC, but not with this model
    assert status == 503 and json.loads(raw)["reason"] == "no_free_pc_for_model" and fa.is_site_refusal(status, raw.decode())
    site.eligibility = lambda n: (False, "session active", None)      # a customer sat down
    status, _, raw, _ = ask(site)
    assert status == 503 and json.loads(raw)["reason"] == "no_eligible_pc" and fa.is_site_refusal(status, raw.decode())


def test_a_busy_answer_from_the_pc_is_passed_on_as_a_refusal_not_a_failure(tmp_path, monkeypatch):
    busy, free = FakePC(status=503), FakePC()
    try:
        site = make_site(tmp_path, {"medianet1": pc_row(busy.port)}, monkeypatch)
        status, hdrs, raw, took = ask(site)
        assert status == 503 and fa.is_site_refusal(status, raw.decode()) and took < 2
        assert site.pcs["medianet1"]["fails"] == 0 and site.pcs["medianet1"]["open_until"] == 0 and site.pcs["medianet1"]["inflight"] == 0
        site = make_site(tmp_path, {"medianet1": pc_row(busy.port), "medianet2": pc_row(free.port)}, monkeypatch)
        status, hdrs, raw, _ = ask(site)                                # the other PC is free: it takes the request now
        assert status == 200 and hdrs["x-served-by"] == "medianet2" and busy.hits == 2
    finally:
        busy.close()
        free.close()


def test_two_requests_never_share_a_pc(tmp_path, monkeypatch):
    slow = FakePC(hold=0.6)
    try:
        site = make_site(tmp_path, {"medianet1": pc_row(slow.port)})
        out = []
        t = threading.Thread(target=lambda: out.append(ask(site)))
        t.start()
        for _ in range(100):
            if site.pcs["medianet1"]["inflight"]:
                break
            time.sleep(0.01)
        status, _, raw, took = ask(site)                                # the PC is serving: refused now, not parked behind it
        t.join()
        assert status == 503 and json.loads(raw)["reason"] == "all_pcs_busy" and took < 0.3
        assert out[0][0] == 200 and slow.hits == 1
        assert site.pcs["medianet1"]["inflight"] == 0
    finally:
        slow.close()


def test_a_pinned_request_is_refused_at_once_when_its_pc_is_busy(tmp_path, monkeypatch):
    site = make_site(tmp_path, {"medianet1": pc_row(inflight=1), "medianet2": pc_row()}, monkeypatch)
    status, hdrs, raw, took = ask(site, headers={"X-Fleet-PC": "medianet1"})
    doc = json.loads(raw)
    assert status == 503 and hdrs["retry-after"] == "3" and doc["error"] == "pinned_pc_busy" and took < 0.5
    assert site.pcs["medianet2"]["inflight"] == 0                      # never another PC
    assert not fa.is_site_refusal(status, raw.decode())               # not the capacity wording: a pin is the caller's choice


def test_frame_reports_spare_capacity_and_busy_pcs(tmp_path):
    site = make_site(tmp_path, {"medianet1": pc_row(inflight=1), "medianet2": pc_row(), "medianet3": pc_row()})
    site.eligibility = lambda n: (n != "medianet3", None if n != "medianet3" else "session active", None)
    frame = site.state_frame()
    assert (frame["slots_free"], frame["slots_busy"], frame["site_queue"]) == (1, 1, False)
    busy = {r["name"]: r.get("busy") for r in frame["nodes"]}
    assert busy["medianet1"] is True and busy["medianet2"] is False
    assert frame["slots"] == 2                                          # unchanged: PCs that may take work, busy or not


def test_site_asks_for_a_frame_when_a_pc_turns_busy_or_free(tmp_path):
    pc = FakePC()
    try:
        site = make_site(tmp_path, {"medianet1": pc_row(pc.port)})
        kicks = []
        site.on_busy_change = lambda: kicks.append(site.pcs["medianet1"]["inflight"])
        status, _, body = site.handle("POST", "/api/generate", {}, json.dumps({"model": MODEL}).encode())
        assert status == 200 and kicks == [1]
        b"".join(body)
        assert kicks == [1, 0]
    finally:
        pc.close()


def test_tunnel_sends_a_frame_soon_after_a_kick():
    sent = []

    class WS:
        closed = False

        def send_text(self, t):
            sent.append(time.monotonic())

        def recv(self):
            time.sleep(2.6)
            raise ConnectionError("done")

        def close(self):
            WS.closed = True

    c = fleet_tunnel.TunnelClient("ws://x", {}, lambda *a: None, lambda: {}, state_every=30.0)
    threading.Timer(0.3, c.kick.set).start()
    try:
        c._serve(WS())
    except ConnectionError:
        pass
    WS.closed = True
    assert len(sent) == 2 and 0.9 <= sent[1] - sent[0] <= 1.8            # not 30 s later, and not a burst either


# ------------------------------------------------------------------ PC agent
def test_pc_agent_serves_one_inference_and_answers_busy_to_a_second(tmp_path):
    release = threading.Event()

    class Ollama(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _send(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            if self.path == "/api/generate":
                release.wait(5)
            b = b'{"models": [], "response": "ok", "done": true}'
            self.send_response(200); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
        do_GET = do_POST = _send

    oll = ThreadingHTTPServer(("127.0.0.1", 0), Ollama)
    threading.Thread(target=oll.serve_forever, daemon=True).start()
    import socket
    s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
    a = na.Agent({"FLEET_SITE_URL": "http://127.0.0.1:9", "FLEET_NODE_DIR": str(tmp_path), "OLLAMA_URL": f"http://127.0.0.1:{oll.server_address[1]}",
                  "FLEET_SERVE_PORT": str(port), "FLEET_ALLOW_FROM": "127.0.0.1"})
    a.token = "test-only"
    srv = a.serve()
    import urllib.error
    import urllib.request

    def post(path):
        rq = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=b'{"model": "gemma3:1b"}', method="POST",
                                    headers={"X-Fleet-Token": "test-only", "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(rq, timeout=10) as r:
                return r.status, r.read(), dict(r.headers)
        except urllib.error.HTTPError as e:
            return e.code, e.read(), dict(e.headers)
    try:
        first = []
        t = threading.Thread(target=lambda: first.append(post("/api/generate")))
        t.start()
        for _ in range(200):
            if a.infer_active:
                break
            time.sleep(0.01)
        t0 = time.monotonic()
        code, body, hdrs = post("/api/chat")                              # second inference while the first runs
        assert code == 503 and json.loads(body)["reason"] == "pc_busy" and hdrs.get("Retry-After") == "1" and time.monotonic() - t0 < 1
        assert post("/api/ps")[0] == 200                                   # status reads are not inference: still answered
        release.set()
        t.join()
        assert first[0][0] == 200 and a.infer_active == 0
        assert post("/api/chat")[0] == 200                                 # free again
        assert a.infer_active == 0
    finally:
        release.set()
        srv.shutdown(); srv.server_close()
        oll.shutdown(); oll.server_close()


# ------------------------------------------------------------------ hub
def route_states(db):
    return [json.loads(r[4])["state"] for r in F.events(db, "route")]


def run_hub(monkeypatch, tmp_path, with_home_gpu, free_after=None, env=None):
    site = F.FakeHost("medianet-vm", SIZES, refuse={BIG})
    vulcan = F.FakeHost("vulcan-g1", SIZES) if with_home_gpu else None
    hosts = [{"name": "medianet-vm", "url": site.url, "mode": "push", "token": "test-only"}]
    if vulcan:
        hosts.append({"name": "vulcan-g1", "url": vulcan.url, "slots": 2})
    app, state, db = F.build(monkeypatch, tmp_path, hosts, env={"FLEET_SITE_MODEL_REFUSAL_TTL_S": "1", "JEV_QUEUE_MAX_WAIT": "15", **(env or {})})
    out = {}

    async def go():
        await F.start(app, state, wait_for=("vulcan-g1",) if vulcan else ())
        try:
            F.feed_site(state, "medianet-vm", [F.site_pc(1, [BIG]), F.site_pc(2, [BIG])], SIZES)
            if free_after is not None:
                asyncio.get_running_loop().call_later(free_after, site.refuse.clear)      # a PC becomes free
            async with F.client(app) as c:
                t0 = time.monotonic()
                r = await c.post("/api/chat", json={"model": BIG, "messages": [{"role": "user", "content": "hi"}], "stream": False})
                out.update(r=r, took=time.monotonic() - t0)
        finally:
            q, gpu, health = state["queue"], state["gpu"], state["health"]
            out.update(shed=q.stats.shed_timeout + q.stats.shed_full, depth=q.depth(), cooldown=site.url in gpu.upstream_err,
                       circuit=health.device_health(site.url)[1], inflight=dict(gpu.inflight_counts()) if hasattr(gpu, "inflight_counts") else None)
            await F.stop(state)
    try:
        asyncio.run(go())
    finally:
        site.close()
        if vulcan:
            vulcan.close()
    out.update(site=site, db=db)
    return out


def test_hub_keeps_a_refused_request_queued_and_sends_it_when_a_pc_frees(monkeypatch, tmp_path):
    """Only the cafe has the model and every PC is busy: the request waits in the hub's queue and is served by the
    site once it has a free PC. Before: 503 "no capable device" on the first refusal."""
    o = run_hub(monkeypatch, tmp_path, with_home_gpu=False, free_after=1.2)
    assert o["r"].status_code == 200 and "medianet-vm" in o["r"].text, o["r"].text
    assert 1.0 <= o["took"] < 10
    assert len([p for p in o["site"].posts if p[1].get("model") == BIG]) >= 2      # refused, then served
    states = route_states(o["db"])
    assert "error" not in states and states[-1] == "finished"                         # no error row for the busy answer
    assert states.count("queued") >= 2 and states.index("started") < len(states) - 1 - states[::-1].index("queued")   # back to queued after the refusal
    assert o["shed"] == 0 and o["depth"] == 0 and not o["cooldown"] and o["circuit"] == "closed"
    assert [r for r in F.events(o["db"], "error")] == []


def test_hub_sends_a_refused_request_to_a_home_gpu(monkeypatch, tmp_path):
    o = run_hub(monkeypatch, tmp_path, with_home_gpu=True)
    assert o["r"].status_code == 200 and "vulcan-g1" in o["r"].text, o["r"].text
    assert o["took"] < 5
    states = route_states(o["db"])
    assert "error" not in states and states[-1] == "finished"
    assert o["shed"] == 0 and not o["cooldown"] and o["circuit"] == "closed"


def test_hub_gives_up_after_its_normal_queue_time_not_later(monkeypatch, tmp_path):
    """Every PC stays busy and nothing else has the model: the caller gets 503 + Retry-After when the ONE queue
    budget is spent (not budget x retries), and the site is still healthy."""
    o = run_hub(monkeypatch, tmp_path, with_home_gpu=False, env={"JEV_QUEUE_MAX_WAIT": "3"})
    assert o["r"].status_code == 503 and o["r"].headers.get("retry-after")
    assert 2.5 <= o["took"] < 7
    assert not o["cooldown"] and o["circuit"] == "closed" and o["depth"] == 0
