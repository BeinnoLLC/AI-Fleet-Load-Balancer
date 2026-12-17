"""2026-12-16 incident: transient blockers (yielded / busy with another model / leased ...) were answered
"No GPU in the fleet can run X" after 3 s. A request whose capable hosts are only TEMPORARILY blocked is now
held in the fleet-wide admission queue and served the moment a host frees; the "no GPU can run it" wording is
for requests nothing could ever run. Also covers fleet/warm-models.sh (no warm-up fight with real traffic).
"""
import asyncio
import gc
import json
import os
import shutil
import stat
import subprocess
import threading
import time
import types
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import fleet_admission as fa
import ollama_front
from tests import inproc_front as F
from tests.test_fleet_admission import GLM, K, fleet, host, url

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HEAVY_GB = 10.0   # needs 10 x 1.2 + 1.5 GB on one card


# --------------------------------------------------------------------------------------------------
# plan(): PERMANENT vs TRANSIENT
# --------------------------------------------------------------------------------------------------
def gpus(total_gb=24, used_gb=1, temp=45):
    return [{"name": "RTX 3090", "memory_total_mb": total_gb * 1024, "memory_used_mb": used_gb * 1024,
             "temperature_c": temp, "utilization_pct": 5.0}]


def plan(rows, model, primary, counts, size, tier=None, hermes=False, remaining=20.0, excluded=None, **kw):
    tier = tier or ("heavy" if "glm" in model else "light")
    return fa.plan(rows, model=model, primary=url(primary, rows), tier=tier, size_gb=size, counts=counts, loaded=set(),
                   excluded=excluded or {}, remaining_s=remaining, hermes=hermes, k=K, **kw)


def only(name, **extra):
    """The fleet with every host unusable except `name`, which carries `extra`: its blocker decides the verdict."""
    out = []
    for r in fleet():
        if r["name"] != name:
            r["route"] = False
        else:
            r.update(extra)
        out.append(r)
    return out


def verdict(rows, name, size=19.0, **kw):
    p = plan(rows, GLM, name, kw.pop("counts", {}), size, **kw)
    return p, p.report[url(name, rows)]


@pytest.mark.parametrize("extra,reason", [
    ({"yielded": True}, "yielded to its user"),
    ({"active_user": True}, "yielded to its user"),
    ({"leased": True}, "GPU leased for a render"),
    ({"temp": 90.0}, "hot 90C"),
])
def test_row_blockers_are_transient(extra, reason):
    rows = only("sonic", **extra)
    p, row = verdict(rows, "sonic")
    assert row["reason"] == reason and row["transient"] is True
    assert p.candidates == [] and p.transient == [url("sonic", rows)]
    assert p.permanent_only is False


@pytest.mark.parametrize("excl", [
    "circuit open (recent failures)",
    "failing this model recently",
    "cooling down after an upstream error",
    "site refused this model recently",
    "GPU leased for a render",
    "serving port unreachable",
    "yielded to its user (user active)",
])
def test_excluded_health_reasons_are_transient(excl):
    rows = only("sonic")
    p = plan(rows, GLM, "sonic", {}, 19.0, excluded={url("sonic", rows): excl})
    assert p.report[url("sonic", rows)]["transient"] is True
    assert url("sonic", rows) in (p.candidates or p.transient)   # soft health reasons may also be offered as a trial
    assert p.permanent_only is False


def test_failed_this_request_never_comes_back():
    rows = only("sonic")
    p = plan(rows, GLM, "sonic", {}, 19.0, excluded={url("sonic", rows): "already failed this request"})
    assert p.report[url("sonic", rows)]["transient"] is False
    assert p.permanent_only is True


def test_busy_with_another_model_is_transient():
    rows = only("vulcan-g1", gpus=gpus(16, 12))
    u = url("vulcan-g1", rows)
    p = plan(rows, GLM, "vulcan-g1", {u: 1}, HEAVY_GB, resident={u: {"qwen3:14b"}})
    row = p.report[u]
    assert row["reason"].startswith("busy with another model; loading") and "would evict it" in row["reason"]
    assert row["transient"] is True and p.transient == [u] and p.candidates == []
    assert p.permanent_only is False


def test_second_variant_does_not_fit_while_busy_is_transient():
    rows = only("vulcan-g1", gpus=gpus(16, 12))
    u = url("vulcan-g1", rows)
    p = plan(rows, GLM, "vulcan-g1", {u: 1}, HEAVY_GB, other_variant={u})
    assert "another variant" in p.report[u]["reason"] and p.report[u]["transient"] is True
    assert p.transient == [u]


@pytest.mark.parametrize("extra,reason", [
    ({"max_model_gb": 8}, "too small for 19 GB"),
    ({"online": False}, "offline"),
    ({"models": [{"name": "other:1b", "digest": "d", "size": 1}]}, "model not on its verified inventory"),
    ({"backend": "llama_server"}, "llama-server backend serves only"),
])
def test_permanent_reasons(extra, reason):
    rows = only("sonic", **extra)
    p = plan(rows, GLM, "sonic", {}, 19.0, path="/api/chat")
    row = p.report[url("sonic", rows)]
    assert row["reason"].startswith(reason) and row["transient"] is False
    assert p.candidates == [] and p.transient == [] and p.permanent_only is True


def test_routing_disabled_is_permanent():
    rows = [dict(r, route=False) for r in fleet()]
    p = plan(rows, GLM, "sonic", {}, 19.0)
    assert p.report[url("sonic", rows)]["reason"] == "routing disabled"
    assert p.permanent_only and not any(r["transient"] for r in p.report.values())


def test_yielded_host_without_the_model_stays_permanent():
    rows = only("sonic", yielded=True, models=[{"name": "other:1b", "digest": "d", "size": 1}])
    p, row = verdict(rows, "sonic")
    assert row["reason"] == "yielded to its user" and row["transient"] is False
    assert p.permanent_only is True


def test_permanent_only_needs_no_candidates_and_no_transient():
    p = plan(only("sonic"), GLM, "sonic", {}, 19.0)
    assert p.candidates and not p.permanent_only                        # a free capable host
    rows = only("sonic", yielded=True)
    p = plan(rows, GLM, "sonic", {}, 19.0)
    assert not p.candidates and p.transient and not p.permanent_only    # waiting is possible
    p = plan([dict(r, route=False) for r in rows], GLM, "sonic", {}, 19.0)
    assert not p.candidates and not p.transient and p.permanent_only    # nothing could ever run it
    assert fa.Plan().permanent_only is True


def test_mixed_transient_and_permanent_hosts_list_only_the_transient_one():
    rows = fleet()
    for r in rows:
        if r["name"] == "sonic":
            r["yielded"] = True
        elif r["name"] == "vulcan-g0":
            r["models"] = []
        else:
            r["route"] = False
    p = plan(rows, GLM, "sonic", {}, 19.0)
    assert p.transient == [url("sonic", rows)] and not p.permanent_only
    assert p.report[url("vulcan-g0", rows)]["transient"] is False


def test_transient_order_weakest_band_first_reserved_last():
    rows = fleet()
    for r in rows:
        r["yielded"] = True
    p = plan(rows, GLM, "sonic", {}, 19.0)
    names = [p.report[u]["name"] for u in p.transient]
    assert p.candidates == [] and sorted(names) == sorted(r["name"] for r in rows)
    assert names[-1] == "raider"
    keys = [(p.report[u]["reserved"], p.report[u]["band"]) for u in p.transient]
    assert keys == sorted(keys)


def test_transient_excludes_hosts_that_are_candidates():
    rows = fleet()
    rows[0]["yielded"] = True
    p = plan(rows, GLM, "vulcan-g0", {}, 19.0)
    assert url("sonic", rows) in p.transient and p.candidates
    assert not set(p.transient) & set(p.candidates)


def test_report_keys_and_scores_stay_compatible():
    rows = only("sonic", yielded=True)
    p = plan(rows, GLM, "sonic", {}, 19.0)
    row = p.report[url("sonic", rows)]
    assert {"name", "url", "inflight", "cap", "eff_cap", "est_wait_s", "band", "warm", "reserved", "reason", "trial",
            "offload", "transient"} <= set(row)
    assert set(fa.scores(p)["sonic"]) == {"inflight", "cap", "est_wait_s", "band", "warm", "reason"}
    assert "sonic: yielded to its user" in p.why()


def pc(i, models=("qwen3:4b",), **extra):
    return {**F.site_pc(i, list(models)), **extra}


def site_plan(members, size=2.5):
    rows = [host("medianet-vm", 11500, "RTX 3070", 8, 0, models=["qwen3:4b"], members=members)]
    p = fa.plan(rows, model="qwen3:4b", primary=rows[0]["url"], tier="light", size_gb=size, counts={}, loaded=set(),
                excluded={}, remaining_s=20.0, hermes=False, k=K)
    return p, p.report[rows[0]["url"]]


def test_controller_with_only_yielded_leased_offline_pcs_that_have_the_model_is_transient():
    p, row = site_plan([pc(3, yielded=True), pc(4, online=False), pc(5, leased=True), pc(6, ollama_ok=False)])
    assert row["reason"].startswith("no Medianet PC can take it") and row["transient"] is True
    assert p.transient == [row["url"]] and not p.permanent_only


def test_controller_whose_pcs_lack_the_model_or_are_too_small_is_permanent():
    p, row = site_plan([pc(3, models=("other:1b",), yielded=True), pc(4, models=("other:1b",)),
                        pc(5, online=False, models=("other:1b",))])
    assert row["transient"] is False and p.permanent_only
    p, row = site_plan([pc(3), pc(4)], size=40.0)    # no 8 GB PC can ever hold 40 GB
    assert row["reason"].startswith("no Medianet PC") and row["transient"] is False and p.permanent_only


def test_controller_one_yielded_pc_with_the_model_among_pcs_without_it_is_transient():
    p, row = site_plan([pc(3, models=("other:1b",)), pc(4, yielded=True), pc(5, models=("other:1b",), online=False)])
    assert row["transient"] is True and p.transient == [row["url"]]


def test_controller_busy_card_is_transient_card_too_small_is_not():
    members = [pc(3)]
    members[0]["gpus"][0]["memory_used_mb"] = 7800       # 8 GB card nearly full: it frees up later
    assert site_plan(members, size=4.5)[1]["transient"] is True
    assert site_plan(members, size=12.0)[1]["transient"] is False


def test_controller_whose_only_model_pcs_are_offline_yielded_leased_or_busy_is_transient():
    busy = pc(6)
    busy["gpus"][0]["memory_used_mb"] = 7800            # 8 GB card nearly full: frees up later
    members = [pc(3, online=False), pc(4, yielded=True), pc(5, leased=True), busy, pc(7, online=None)]
    p, row = site_plan(members, size=4.5)
    assert row["reason"].startswith("no Medianet PC can take it") and row["transient"] is True
    assert p.transient == [row["url"]] and not p.candidates and not p.permanent_only
    _, _, skipped = fa.controller_members(members, "qwen3:4b", 4.5, K)
    assert {n: bool(getattr(w, "transient", False)) for n, w in skipped.items()} == {
        "medianet3": True, "medianet4": True, "medianet5": True, "medianet6": True, "medianet7": True}
    assert skipped["medianet3"] == "offline" and skipped["medianet7"] == "heartbeat not reported online"
    for one in (pc(3, online=False), pc(4, yielded=True), pc(5, leased=True), pc(7, online=None)):
        p, row = site_plan([one], size=4.5)
        assert row["transient"] is True and p.transient == [row["url"]] and not p.permanent_only, one["name"]


def test_controller_whose_pcs_lack_the_model_are_not_approved_or_too_small_is_permanent():
    for members, size in (
            ([pc(3, models=("other:1b",)), pc(4, models=("other:1b",), online=False)], 4.5),   # no PC carries the model
            ([pc(3, status="pending"), pc(4, status="rejected")], 4.5),                        # carry it, not approved
            ([pc(3), pc(4)], 40.0),                                                            # too small for it
            ([pc(3, status="pending"), pc(4, models=("other:1b",), yielded=True)], 4.5)):      # mixed, none can ever run it
        p, row = site_plan(members, size=size)
        assert row["transient"] is False and p.permanent_only and not p.transient, (members, row["reason"])
        _, _, skipped = fa.controller_members(members, "qwen3:4b", size, K)
        assert not any(getattr(w, "transient", False) for w in skipped.values()), skipped


def test_already_failed_text_is_shared_with_the_front():
    assert fa.ALREADY_FAILED == "already failed this request"
    rows = only("sonic")
    p = plan(rows, GLM, "sonic", {}, 19.0, excluded={url("sonic", rows): fa.ALREADY_FAILED})
    assert p.report[url("sonic", rows)]["transient"] is False and p.permanent_only


def test_pc_blockers_still_compare_and_serialise_as_plain_text():
    _, _, skipped = fa.controller_members([pc(3, yielded=True)], "qwen3:4b", 2.5, K)
    assert skipped == {"medianet3": "yielded to its user"}
    assert json.dumps(skipped) == '{"medianet3": "yielded to its user"}'
    assert skipped["medianet3"].transient is True


# --------------------------------------------------------------------------------------------------
# end to end: the real hub front + fake peers
# --------------------------------------------------------------------------------------------------
MODEL, OTHER = "glm-test:latest", "qwen3:14b"
SIZES = {MODEL: 10_000_000_000, OTHER: 9_000_000_000}
MSG = {"messages": [{"role": "user", "content": "hi"}], "stream": False}
ABSENT = f"No GPU in the fleet can run {MODEL} right now; retry in 3 s or use another provider"


class Peer:
    """A pull-mode peer: /gpu/status carries the yield state, /api/ps what is resident, chat answers with its name."""

    def __init__(self, name, models=SIZES, used_mb=500, total_mb=16384, resident=()):
        self.name, self.posts, self.resident = name, [], list(resident)
        self.yielded, self.yield_until = False, None
        self.used_mb, self.total_mb = used_mb, total_mb
        rows = [{"name": m, "size": s, "digest": "sha256:x"} for m, s in models.items()]
        outer = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _send(self, code, obj):
                b = json.dumps(obj).encode()
                try:
                    self.send_response(code)
                    self.send_header("content-type", "application/json")
                    self.send_header("content-length", str(len(b)))
                    self.end_headers()
                    self.wfile.write(b)
                except OSError:
                    pass

            def do_GET(self):
                if self.path.startswith("/gpu/status"):
                    return self._send(200, {"gpus": [{"index": 0, "name": "NVIDIA GeForce RTX 3090", "utilization_pct": 1.0,
                                                      "memory_used_mb": float(outer.used_mb), "memory_total_mb": float(outer.total_mb),
                                                      "temperature_c": 45.0}],
                                            "models": rows, "num_parallel": 2, "yielded": outer.yielded,
                                            "yield_until": outer.yield_until, "yield_reason": "user at the keyboard"})
                if self.path.startswith("/api/ps"):
                    return self._send(200, {"models": [{"name": m, "size": models[m], "size_vram": models[m]}
                                                       for m in outer.resident]})
                return self._send(200, {"models": rows})

            def do_POST(self):
                n = int(self.headers.get("content-length") or 0)
                body = json.loads(self.rfile.read(n) or b"{}")
                if self.path.startswith("/api/show"):
                    return self._send(200, {"model_info": {}})
                outer.posts.append((self.path, body))
                return self._send(200, {"message": {"role": "assistant", "content": outer.name}, "done": True})

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


class Rig:
    """'sonic-y' (a user may sit at it) and 'vulcan-b' (carries the model; can be made busy with another one)."""

    def __init__(self, monkeypatch, tmp_path, env=None, b_models=SIZES, max_model_gb=None):
        self.y = Peer("sonic-y")
        self.b = Peer("vulcan-b", models=b_models, used_mb=12000, resident=[OTHER])   # 4 GB free of 16: MODEL would evict
        extra = {"max_model_gb": max_model_gb} if max_model_gb else {}
        hosts = [{"name": p.name, "url": p.url, "slots": 1, **extra} for p in (self.y, self.b)]
        env = {"JEV_QUEUE_MAX_WAIT": "6", "FLEET_PROBE_INTERVAL_S": "1", "FLEET_KEEPALIVE_INTERACTIVE": "0", **(env or {})}
        env.setdefault("FLEET_INTERACTIVE_MAX_WAIT", env["JEV_QUEUE_MAX_WAIT"])   # editors wait as long as everyone else
        self.app, self.state, self.db = F.build(monkeypatch, tmp_path, hosts, env=env)
        hf = tmp_path / "fleet_hosts.json"        # the hub's own row must not yield to whoever uses this machine
        rows = json.loads(hf.read_text())
        rows[0]["user_yield"] = {"enabled": False}
        hf.write_text(json.dumps(rows))

    async def start(self):
        await F.start(self.app, self.state, wait_for=(self.y.name, self.b.name))
        for _ in range(40):          # wait for the hub's /api/ps view: the busy-with-another-model guard reads it
            h = self.state["health"].hosts.get(self.b.url)
            if h is not None and getattr(h, "loaded", None):
                return
            await asyncio.sleep(0.25)

    def busy_b(self):
        """A request for another model is running on vulcan-b: its only slot is taken and the card is nearly full."""
        return self.state["gpu"].begin_request(self.b.url)

    def free_b(self, token):
        self.state["gpu"].end_request(self.b.url, token)

    def held_events(self):
        return [w for (_k, up, _m, _s, w) in F.events(self.db, "routing") if up == "held"]

    def close(self):
        self.y.close()
        self.b.close()


@pytest.fixture
def rig(monkeypatch, tmp_path):
    made = []

    def make(**kw):
        r = Rig(monkeypatch, tmp_path, **kw)
        made.append(r)
        return r
    yield make
    for r in made:
        r.close()


def run(r, scenario):
    async def go():
        await r.start()
        try:
            async with F.client(r.app) as c:
                return await scenario(c)
        finally:
            await F.stop(r.state)
    return asyncio.run(go())


ZED = {"user-agent": "Zed/1.32.0+stable.402.53049128656d3c46bf"}   # an editor: gets the one-line body


def chat(c, model=MODEL, **headers):
    return c.post("/api/chat", json={"model": model, **MSG}, headers=headers)


def yield_y(r, seconds=600):
    r.y.yielded, r.y.yield_until = True, time.time() + seconds


def test_e2e_held_then_served_when_a_host_frees_never_the_yielded_one(rig):
    r = rig()
    yield_y(r)

    async def scenario(c):
        await asyncio.sleep(1.5)                       # the hub has seen the yield
        tok = r.busy_b()
        t0 = time.monotonic()
        task = asyncio.ensure_future(chat(c))
        await asyncio.sleep(2.5)
        assert not task.done(), "a request blocked only transiently must be held, not answered 503"
        r.free_b(tok)                                   # vulcan-b finishes its other-model job
        resp = await asyncio.wait_for(task, 5)
        return resp, time.monotonic() - t0

    resp, took = run(r, scenario)
    assert resp.status_code == 200 and "vulcan-b" in resp.text, resp.text
    assert 2.0 < took < 6.0
    assert r.y.posts == [] and len(r.b.posts) == 1       # HARD STOP: never the yielded host
    held = r.held_events()
    assert held and held[0].startswith("held: only temporary blockers (") and "waiting up to 150s" in held[0]
    assert "sonic-y: yielded to its user" in held[0]
    assert "vulcan-b: not-fitting:" in held[0] and "measured free" in held[0]
    assert not [1 for (_k, up, _m, _s, _w) in F.events(r.db, "routing") if up == "refused"]


def test_e2e_yielded_host_is_never_used_even_when_it_is_the_only_free_one(rig):
    r = rig(env={"JEV_QUEUE_MAX_WAIT": "3"})
    yield_y(r)

    async def scenario(c):
        await asyncio.sleep(1.5)
        r.busy_b()                                      # vulcan-b never frees; sonic-y is free but yielded
        t0 = time.monotonic()
        resp = await chat(c, **{**ZED, "X-Client-Max-Wait": "3"})
        return resp, time.monotonic() - t0

    resp, took = run(r, scenario)
    assert resp.status_code == 503 and r.y.posts == [] and r.b.posts == []
    assert 2.5 < took < 5.5                              # held for the whole wait, then shed
    err = resp.json()["error"]
    assert err == f"All GPUs that can run {MODEL} are busy or reserved; retry in {resp.headers['retry-after']} s", err
    assert "No GPU in the fleet" not in err
    assert 1 <= int(resp.headers["retry-after"]) <= 30


def test_e2e_retry_after_follows_the_earliest_yield_expiry(rig):
    # vulcan-b does not carry the model (permanent): the only temporary blocker is sonic-y's yield, ending in ~12 s
    r = rig(env={"JEV_QUEUE_MAX_WAIT": "2"}, b_models={OTHER: 9_000_000_000})
    yield_y(r, 12)

    async def scenario(c):
        await asyncio.sleep(1.5)
        return await chat(c, **{**ZED, "X-Client-Max-Wait": "2"})

    resp = run(r, scenario)
    assert resp.status_code == 503, resp.text
    assert 8 <= int(resp.headers["retry-after"]) <= 12, resp.headers          # ~12 s minus the 1.5 s already gone
    assert "No GPU in the fleet" not in resp.text and "are busy or reserved" in resp.text
    assert r.y.posts == []


def test_e2e_retry_after_is_capped_at_30(rig):
    r = rig(env={"JEV_QUEUE_MAX_WAIT": "2"}, b_models={OTHER: 9_000_000_000})
    yield_y(r, 900)

    async def scenario(c):
        await asyncio.sleep(1.5)
        return await chat(c, **{**ZED, "X-Client-Max-Wait": "2"})

    resp = run(r, scenario)
    assert resp.status_code == 503 and resp.headers["retry-after"] == "30", resp.headers


def test_e2e_non_interactive_client_keeps_the_detailed_fleet_busy_body(rig):
    r = rig(env={"JEV_QUEUE_MAX_WAIT": "2"})
    yield_y(r)

    async def scenario(c):
        await asyncio.sleep(1.5)
        r.busy_b()
        return await chat(c, **{"X-Client-Max-Wait": "2"})

    resp = run(r, scenario)
    body = resp.json()
    assert resp.status_code == 503 and body["error"].startswith("fleet busy: no capable host had a free slot for 2s")
    assert "sonic-y: yielded to its user" in body["error"] and body["retry_after"] == int(resp.headers["retry-after"])


def test_e2e_model_on_no_host_is_answered_at_once(rig, monkeypatch):
    r = rig()
    monkeypatch.setitem(ollama_front._TAGS_CACHE, "models", [{"name": MODEL}])   # the fleet's name list is loaded
    monkeypatch.setitem(ollama_front._TAGS_CACHE, "ts", 1e18)

    async def scenario(c):
        await asyncio.sleep(0.5)
        t0 = time.monotonic()
        resp = await chat(c, "nobody-has-this:7b")
        return resp, time.monotonic() - t0

    resp, took = run(r, scenario)
    assert resp.status_code == 404 and took < 3.0, resp.text           # model_not_found, exactly as before
    assert not r.held_events()


def test_e2e_model_on_no_host_without_a_name_list_is_the_immediate_absent_503(rig):
    r = rig()

    async def scenario(c):
        await asyncio.sleep(0.5)
        t0 = time.monotonic()
        resp = await chat(c, "nobody-has-this:7b")
        return resp, time.monotonic() - t0

    resp, took = run(r, scenario)
    assert resp.status_code == 503 and took < 3.0, resp.text
    assert resp.json()["error"] == "No GPU in the fleet can run nobody-has-this:7b right now; retry in 3 s or use another provider"
    assert not r.held_events()


def test_e2e_nothing_could_ever_run_it_gets_the_absent_wording_at_once(rig):
    # both hosts list the model but are too small for it (max_model_gb): permanent, never held
    r = rig(max_model_gb=4)

    async def scenario(c):
        await asyncio.sleep(0.5)
        t0 = time.monotonic()
        resp = await chat(c)
        return resp, time.monotonic() - t0

    resp, took = run(r, scenario)
    assert resp.status_code == 503 and took < 3.0, resp.text
    assert resp.json()["error"] == ABSENT and resp.headers["retry-after"] == "3"
    assert not r.held_events()


def test_e2e_hold_knob_off_restores_the_old_immediate_refusal(rig):
    r = rig(env={"FLEET_HOLD_TRANSIENT": "0"})
    yield_y(r)

    async def scenario(c):
        await asyncio.sleep(1.5)
        r.busy_b()
        t0 = time.monotonic()
        resp = await chat(c)
        return resp, time.monotonic() - t0

    resp, took = run(r, scenario)
    assert resp.status_code == 503 and took < 3.0, (resp.text, took)
    assert resp.json()["error"] == ABSENT
    assert r.y.posts == [] and r.b.posts == [] and not r.held_events()


def test_e2e_held_request_is_served_when_the_yield_lifts(rig):
    r = rig(env={"JEV_QUEUE_MAX_WAIT": "8"}, b_models={OTHER: 9_000_000_000})
    yield_y(r)

    async def scenario(c):
        await asyncio.sleep(1.5)
        task = asyncio.ensure_future(chat(c))
        await asyncio.sleep(2.0)
        assert not task.done()
        r.y.yielded, r.y.yield_until = False, None        # the user is gone
        return await asyncio.wait_for(task, 6)

    resp = run(r, scenario)
    assert resp.status_code == 200 and "sonic-y" in resp.text, resp.text
    assert r.b.posts == []


def test_held_request_is_never_granted_a_yielded_host_without_the_explicit_exemption():
    rows = only("sonic", yielded=True)
    u = url("sonic", rows)
    p = plan(rows, GLM, "sonic", {}, 19.0)                       # what a held request re-plans on every dispatch
    assert p.choices == [] and p.candidates == [] and p.transient == [u]
    assert p.report[u]["reason"] == "yielded to its user"
    token = fa.YIELD_EXEMPT.set(frozenset({"vulcan-g0"}))        # an exemption for ANOTHER host changes nothing
    try:
        p = plan(rows, GLM, "sonic", {}, 19.0)
        assert p.choices == [] and p.candidates == [] and p.transient == [u]
    finally:
        fa.YIELD_EXEMPT.reset(token)
    token = fa.YIELD_EXEMPT.set(frozenset({"sonic"}))            # only the explicit per-host exemption lifts it
    try:
        p = plan(rows, GLM, "sonic", {}, 19.0)
        assert [c[0] for c in p.choices] == [u] and p.candidates == [u] and p.transient == []
    finally:
        fa.YIELD_EXEMPT.reset(token)


# --------------------------------------------------------------------------------------------------
# the front's hold helpers tolerate a missing GPU monitor / plan report and pick the wording from the plan
# --------------------------------------------------------------------------------------------------
def hold_helpers(monkeypatch, tmp_path):
    _, state, _ = F.build(monkeypatch, tmp_path, [])
    return state, state["hold_helpers"]


def stub_gpu():
    return types.SimpleNamespace(snapshot=lambda: [], hold_estimate=lambda u, d: d, oldest_booking_age=lambda u: 0.0)


def test_hold_helpers_survive_no_gpu_and_no_report(monkeypatch, tmp_path):
    state, h = hold_helpers(monkeypatch, tmp_path)
    for gpu in (None, stub_gpu()):
        state["gpu"] = gpu
        plan = types.SimpleNamespace(candidates=[], transient=["http://a:1"], report=None, permanent_only=False)
        assert h["held_urls"](plan) == ["http://a:1"]
        assert h["held_urls"](None) == [] and h["held_urls"](types.SimpleNamespace(candidates=["x"], transient=["y"])) == []
        assert h["hold_target"](["http://a:1"]) == "http://a:1"
        assert h["hold_retry_after"](plan, ["http://a:1"]) is None
        assert h["hold_retry_after"](None, ["http://a:1"]) is None
        assert h["hold_retry_after"](types.SimpleNamespace(transient=["u"]), ["u"]) is None        # no report attribute at all


def test_refusal_503_wording_follows_the_plan(monkeypatch, tmp_path):
    state, h = hold_helpers(monkeypatch, tmp_path)
    state["gpu"] = None

    def body(plan):
        r = h["refusal_503"](MODEL, plan)
        return r.status_code, json.loads(r.body)["error"], r.headers["retry-after"]
    busy = (503, f"All GPUs that can run {MODEL} are busy or reserved; retry in 3 s", "3")
    absent = (503, f"No GPU in the fleet can run {MODEL} right now; retry in 3 s or use another provider", "3")
    assert body(types.SimpleNamespace(transient=["http://a:1"], permanent_only=False, report=None, candidates=[])) == busy
    assert body(None) == absent                                                           # no plan: never claims "busy"
    assert body(fa.Plan()) == absent                                                      # permanent_only
    assert body(types.SimpleNamespace(transient=[], permanent_only=False)) == absent      # the plan does not say transient
    assert body(types.SimpleNamespace(transient=["http://a:1"], permanent_only=True)) == absent
    monkeypatch.setenv("FLEET_HOLD_TRANSIENT", "0")
    assert body(types.SimpleNamespace(transient=["http://a:1"], permanent_only=False, report=None)) == absent


# --------------------------------------------------------------------------------------------------
# a peer front that answers with keepalive bytes only must not hold a hub slot for the whole budget
# --------------------------------------------------------------------------------------------------
import cf_keepalive


@pytest.mark.parametrize("chunk,expect", [
    (b" ", True), (b"   \n", True), (b": keepalive\n\n", True),
    (cf_keepalive.heartbeat(cf_keepalive.Kind("ollama", "ndjson", True, "m")), True),
    (cf_keepalive.heartbeat(cf_keepalive.Kind("ollama", "ndjson", False, "m")), True),
    (cf_keepalive.heartbeat(cf_keepalive.Kind("ollama", "ndjson", True, "m")) * 3, True),
    (b'{"model":"m","message":{"role":"assistant","content":"hi"},"done":false}\n', False),
    (b'{"model":"m","message":{"role":"assistant","content":"","thinking":"hm"},"done":false}\n', False),
    (b'{"model":"m","response":"","done":true}\n', False),
    (b'{"error":"boom"}\n', False),
    (b'data: {"choices":[{"delta":{"content":"x"}}]}\n\n', False),
    (b'{"model":"m","message":{"role":"as', False),
])
def test_heartbeat_only_detection(chunk, expect):
    assert cf_keepalive.is_heartbeat_only(chunk) is expect


class StreamPeer(Peer):
    """Streams cf_keepalive no-op chunks every 0.2 s for `quiet_s`, then (optionally) one real chunk and done."""

    def __init__(self, name, quiet_s, real=False, **kw):
        super().__init__(name, **kw)
        self.quiet_s, self.real, self.aborted = quiet_s, real, False
        outer = self
        base = self.srv.RequestHandlerClass
        noop = cf_keepalive.heartbeat(cf_keepalive.Kind("ollama", "ndjson", True, MODEL))

        class H(base):
            def do_POST(self):
                if not self.path.startswith("/api/chat"):
                    return super().do_POST()
                n = int(self.headers.get("content-length") or 0)
                self.rfile.read(n)
                outer.posts.append((self.path, {}))
                self.send_response(200)
                self.send_header("content-type", "application/x-ndjson")
                self.send_header("transfer-encoding", "chunked")
                self.end_headers()

                def write(b):
                    self.wfile.write(f"{len(b):x}\r\n".encode() + b + b"\r\n")
                    self.wfile.flush()
                try:
                    end = time.monotonic() + outer.quiet_s
                    while time.monotonic() < end:
                        write(noop)
                        time.sleep(0.2)
                    if outer.real:
                        write(json.dumps({"model": MODEL, "message": {"role": "assistant", "content": outer.name}, "done": True}).encode() + b"\n")
                        write(b"")
                except OSError:
                    outer.aborted = True

        self.srv.RequestHandlerClass = H


def stream_rig(monkeypatch, tmp_path, peer, env):
    hosts = [{"name": peer.name, "url": peer.url, "slots": 1}]
    app, state, db = F.build(monkeypatch, tmp_path, hosts, env={"FLEET_KEEPALIVE_INTERACTIVE": "0", **env})
    return app, state, db


def test_peer_keepalive_only_stream_is_abandoned_after_the_no_content_limit(monkeypatch, tmp_path):
    peer = StreamPeer("vulcan-s", quiet_s=30)
    app, state, db = stream_rig(monkeypatch, tmp_path, peer, {"FLEET_PEER_NOCONTENT_MAX_S": "2", "FLEET_REQUEST_MAX_S": "3600"})

    async def go():
        await F.start(app, state, wait_for=("vulcan-s",))
        try:
            async with F.client(app) as c:
                t0 = time.monotonic()
                resp = await c.post("/api/chat", json={"model": MODEL, **{**MSG, "stream": True}})
                took = time.monotonic() - t0
            await asyncio.sleep(0.3)
            return resp, took, dict(state["gpu"].inflight_counts()), state["gpu"].upstream_err.copy()
        finally:
            await F.stop(state)

    try:
        resp, took, inflight, cooled = asyncio.run(go())
    finally:
        peer.close()
    assert 1.8 < took < 6.0, took                      # cut at ~2 s, not held for the 3600 s budget
    assert inflight == {}                              # slot released
    assert peer.url in cooled or peer.url.rstrip("/") in cooled   # failure recorded for the host
    errs = [w for (k, up, _m, _s, w) in F.events(db) if k == "error" and "keepalive" in (w or "")]
    assert errs and "FLEET_PEER_NOCONTENT_MAX_S=2s" in errs[0]


def test_peer_stream_with_real_content_after_keepalives_completes(monkeypatch, tmp_path):
    peer = StreamPeer("vulcan-s", quiet_s=1.0, real=True)
    app, state, db = stream_rig(monkeypatch, tmp_path, peer, {"FLEET_PEER_NOCONTENT_MAX_S": "5"})

    async def go():
        await F.start(app, state, wait_for=("vulcan-s",))
        try:
            async with F.client(app) as c:
                return await c.post("/api/chat", json={"model": MODEL, **{**MSG, "stream": True}})
        finally:
            await F.stop(state)

    try:
        resp = asyncio.run(go())
    finally:
        peer.close()
    assert resp.status_code == 200 and "vulcan-s" in resp.text
    assert not [1 for (k, _u, _m, _s, w) in F.events(db) if k == "error" and "keepalive" in (w or "")]


def test_no_content_guard_can_be_switched_off(monkeypatch, tmp_path):
    peer = StreamPeer("vulcan-s", quiet_s=3.0, real=True)
    app, state, db = stream_rig(monkeypatch, tmp_path, peer, {"FLEET_PEER_NOCONTENT_MAX_S": "0"})

    async def go():
        await F.start(app, state, wait_for=("vulcan-s",))
        try:
            async with F.client(app) as c:
                return await c.post("/api/chat", json={"model": MODEL, **{**MSG, "stream": True}})
        finally:
            await F.stop(state)

    try:
        resp = asyncio.run(go())
    finally:
        peer.close()
    assert resp.status_code == 200 and "vulcan-s" in resp.text


class ScriptPeer(StreamPeer):
    """Streams `script` = [(seconds to wait first, chunk bytes), ...] and then ends the response."""

    def __init__(self, name, script, **kw):
        super().__init__(name, quiet_s=0, **kw)
        base = self.srv.RequestHandlerClass
        outer = self

        class H(base):
            def do_POST(self):
                if not self.path.startswith("/api/chat"):
                    return super().do_POST()
                n = int(self.headers.get("content-length") or 0)
                self.rfile.read(n)
                outer.posts.append((self.path, {}))
                self.send_response(200)
                self.send_header("content-type", "application/x-ndjson")
                self.send_header("transfer-encoding", "chunked")
                self.end_headers()
                try:
                    for wait, b in script:
                        time.sleep(wait)
                        self.wfile.write(f"{len(b):x}\r\n".encode() + b + b"\r\n")
                        self.wfile.flush()
                    self.wfile.write(b"0\r\n\r\n")
                    self.wfile.flush()
                except OSError:
                    outer.aborted = True

        self.srv.RequestHandlerClass = H


def line(content, done=False):
    return json.dumps({"model": MODEL, "message": {"role": "assistant", "content": content}, "done": done}).encode() + b"\n"


def test_no_content_timer_stops_at_the_first_real_byte_not_at_stream_open(monkeypatch, tmp_path):
    noop = cf_keepalive.heartbeat(cf_keepalive.Kind("ollama", "ndjson", True, MODEL))
    # 0.5 s of no-ops, ONE real chunk, then only no-ops until ~3.2 s (past the 1.5 s limit counted from stream open)
    script = [(0.0, noop), (0.25, noop), (0.25, line("tok-a"))] + [(0.4, noop)] * 6 + [(0.2, line("tok-b", done=True))]
    peer = ScriptPeer("vulcan-s", script)
    app, state, db = stream_rig(monkeypatch, tmp_path, peer, {"FLEET_PEER_NOCONTENT_MAX_S": "1.5"})

    async def go():
        await F.start(app, state, wait_for=("vulcan-s",))
        try:
            async with F.client(app) as c:
                t0 = time.monotonic()
                resp = await c.post("/api/chat", json={"model": MODEL, **{**MSG, "stream": True}})
                return resp, time.monotonic() - t0
        finally:
            await F.stop(state)

    try:
        resp, took = asyncio.run(go())
    finally:
        peer.close()
    assert took > 2.8, took                                        # it really ran past the 1.5 s limit
    assert resp.status_code == 200 and "tok-a" in resp.text and "tok-b" in resp.text
    assert not [1 for (k, _u, _m, _s, w) in F.events(db) if k == "error" and "keepalive" in (w or "")]
    assert not peer.aborted


def test_abandoned_peer_stream_leaves_no_pending_chunk_or_watcher_task(monkeypatch, tmp_path, caplog):
    peer = StreamPeer("vulcan-s", quiet_s=30)
    app, state, db = stream_rig(monkeypatch, tmp_path, peer, {"FLEET_PEER_NOCONTENT_MAX_S": "1", "FLEET_REQUEST_MAX_S": "3600"})

    def request_tasks():
        out = []
        for t in asyncio.all_tasks():
            if t is asyncio.current_task() or t.done():
                continue
            r = repr(t.get_coro())
            if "async_generator_asend" in r or "_poll_client_disconnect" in r:
                out.append(r)
        return out

    async def go():
        await F.start(app, state, wait_for=("vulcan-s",))
        try:
            async with F.client(app) as c:
                resp = await c.post("/api/chat", json={"model": MODEL, **{**MSG, "stream": True}})
            leftovers = request_tasks()
            for _ in range(40):                       # a cancelled watcher needs a loop turn to finish; a leak never does
                if not leftovers:
                    break
                await asyncio.sleep(0.05)
                leftovers = request_tasks()
            gc.collect()
            return resp, leftovers
        finally:
            await F.stop(state)

    try:
        with caplog.at_level("ERROR"):
            resp, leftovers = asyncio.run(go())
            gc.collect()
    finally:
        peer.close()
    assert leftovers == [], leftovers
    assert not [r for r in caplog.records if "Task was destroyed" in r.getMessage() or "never retrieved" in r.getMessage()]
    assert [1 for (k, _u, _m, _s, w) in F.events(db) if k == "error" and "keepalive" in (w or "")]


# --------------------------------------------------------------------------------------------------
# fleet/warm-models.sh with a PATH-shimmed curl and nvidia-smi
# --------------------------------------------------------------------------------------------------
SCRIPT = os.path.join(ROOT, "fleet", "warm-models.sh")

CURL_SHIM = r'''#!/bin/bash
echo "$*" >> "$SHIM_DIR/curl.log"
url=""; fmt=""
while [ $# -gt 0 ]; do
  case "$1" in
    -w) fmt="$2"; shift 2;;
    -o|--max-time|-H|-d) shift 2;;
    http*) url="$1"; shift;;
    *) shift;;
  esac
done
case "$url" in
  */gpu/status) cat "$SHIM_DIR/gpu_status.json";;
  */api/ps)     cat "$SHIM_DIR/api_ps.json";;
  */api/tags)   cat "$SHIM_DIR/api_tags.json";;
  */v1/chat/completions) [ -n "$fmt" ] && cat "$SHIM_DIR/code";;
esac
exit 0
'''

SMI_SHIM = '''#!/bin/bash
echo "$*" >> "$SHIM_DIR/smi.log"
[ -f "$SHIM_DIR/free_mb" ] && cat "$SHIM_DIR/free_mb" || exit 9
'''

GLM_WARM = "glm-4.7-flash"


def warm(tmp_path, ps=(), status=None, free_mb=None, env=None, smi=True, models=(GLM_WARM,), argv=None):
    shim, d = tmp_path / "shim", tmp_path / "state"
    for p in (shim, d):
        shutil.rmtree(p, ignore_errors=True)
        p.mkdir()
    # smi=False: nvidia-smi is unusable (fails, prints nothing); the host's real one must never be seen
    for name, body in (("curl", CURL_SHIM), ("nvidia-smi", SMI_SHIM)):
        (shim / name).write_text(body)
        (shim / name).chmod(0o755)
    (d / "gpu_status.json").write_text(json.dumps(status or {"yielded": False, "gpus": [{"utilization_pct": 3.0}]}, indent=1))
    (d / "api_ps.json").write_text(json.dumps({"models": [{"name": n, "model": n, "size_vram": 1} for n in ps]}))
    (d / "api_tags.json").write_text(json.dumps({"models": [
        {"name": f"{m}:latest", "model": f"{m}:latest", "size": 22_000_000_000, "details": {"parameter_size": "30B"}} for m in models]}))
    (d / "code").write_text("200")
    if free_mb is not None:
        (d / "free_mb").write_text(f"{free_mb}\n")
    e = {k: v for k, v in os.environ.items() if not k.startswith("WARM_")}
    e.update({"PATH": f"{shim}:{os.environ['PATH']}", "SHIM_DIR": str(d), "WARM_FRONT": "http://127.0.0.1:11445", **(env or {})})
    r = subprocess.run(["bash", SCRIPT, *(models if argv is None else argv)], env=e, capture_output=True, text=True, timeout=60)
    log = (d / "curl.log").read_text() if (d / "curl.log").exists() else ""
    return r, [l for l in log.splitlines() if "/v1/chat/completions" in l]


def test_warm_already_resident_is_skipped(tmp_path):
    r, posts = warm(tmp_path, ps=[f"{GLM_WARM}:latest"])
    assert r.returncode == 0 and posts == [] and "already warm" in r.stdout


def test_warm_pinned_ctx_variant_resident_counts_as_warm(tmp_path):
    r, posts = warm(tmp_path, ps=[f"{GLM_WARM}:latest-ctx64k"])
    assert r.returncode == 0 and posts == [] and "already warm" in r.stdout


def test_warm_other_model_resident_with_too_little_free_vram_is_skipped(tmp_path):
    # a 17 GB 27B resident on the card: 6 GB free < 22 GB x 1.15 + 1 GB
    r, posts = warm(tmp_path, ps=["qwen3.5:27b"], free_mb=6000)
    assert r.returncode == 0 and posts == []
    assert "busy with qwen3.5:27b: warm skipped" in r.stdout


def test_warm_other_model_resident_and_gpu_busy_is_skipped(tmp_path):
    r, posts = warm(tmp_path, ps=["qwen3.5:27b"], free_mb=40000, status={"yielded": False, "inflight": 2})
    assert r.returncode == 0 and posts == [] and "busy with qwen3.5:27b: warm skipped" in r.stdout
    r, posts = warm(tmp_path, ps=["qwen3.5:27b"], free_mb=40000, status={"yielded": False, "busy": True})
    assert posts == [] and "warm skipped" in r.stdout
    r, posts = warm(tmp_path, ps=["qwen3.5:27b"], free_mb=40000, status={"yielded": False, "gpus": [{"utilization_pct": 87.0}]})
    assert posts == [] and "warm skipped" in r.stdout


def test_warm_without_nvidia_smi_only_a_busy_front_skips(tmp_path):
    r, posts = warm(tmp_path, ps=["qwen3.5:27b"], smi=False)
    assert r.returncode == 0 and len(posts) == 1              # nothing says no
    r, posts = warm(tmp_path, ps=["qwen3.5:27b"], smi=False, status={"yielded": False, "inflight": 1})
    assert r.returncode == 0 and posts == [] and "warm skipped" in r.stdout


def test_warm_other_model_resident_but_idle_with_enough_free_vram_loads(tmp_path):
    r, posts = warm(tmp_path, ps=["qwen3:0.6b"], free_mb=40000)
    assert r.returncode == 0 and len(posts) == 1 and "HTTP 200" in r.stdout


def test_warm_idle_host_sends_the_request_in_background_priority_with_a_short_timeout(tmp_path):
    r, posts = warm(tmp_path, ps=[], free_mb=2000)           # nothing resident: VRAM is not even looked at
    assert r.returncode == 0 and len(posts) == 1
    assert "X-Fleet-Priority: background" in posts[0] and "X-Fleet-Hop: 1" in posts[0]
    assert "--max-time 120" in posts[0]
    assert f"warm {GLM_WARM} -> HTTP 200" in r.stdout


def test_warm_timeout_override_is_honoured(tmp_path):
    _, posts = warm(tmp_path, ps=[], env={"WARM_TIMEOUT": "900"})
    assert "--max-time 900" in posts[0]


def test_warm_yielded_host_is_skipped(tmp_path):
    r, posts = warm(tmp_path, ps=[], status={"yielded": True, "yield_until": 1})
    assert r.returncode == 0 and posts == [] and "host yielded to its user: warm skipped" in r.stdout


def test_warm_gpu_index_is_passed_to_nvidia_smi(tmp_path):
    warm(tmp_path, ps=["qwen3.5:27b"], free_mb=6000, env={"WARM_GPU_INDEX": "1"})
    assert "-i 1" in (tmp_path / "state" / "smi.log").read_text()


def test_warm_never_fails_the_unit(tmp_path):
    (tmp_path / "x").mkdir(exist_ok=True)
    r, _ = warm(tmp_path, ps=[])
    (tmp_path / "state" / "code").write_text("000")           # the front timed out
    e = {"PATH": f"{tmp_path / 'shim'}:{os.environ['PATH']}", "SHIM_DIR": str(tmp_path / "state"), "WARM_FRONT": "http://x"}
    r = subprocess.run(["bash", SCRIPT, GLM_WARM], env=e, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0 and "HTTP 000" in r.stdout


@pytest.mark.parametrize("bad", ['x"y', "a b", "m;rm -rf /", "$(touch /tmp/opencode/pwned-warm)", "`id`", 'q","stream":true,"x":"', "m\nn",
                                 "ünï", "a*", "a'b", "", "a\\b"])
def test_warm_invalid_model_names_are_skipped_not_sent(tmp_path, bad):
    r, posts = warm(tmp_path, ps=[], argv=[bad, GLM_WARM], models=(GLM_WARM,))
    assert r.returncode == 0 and r.stderr == ""
    assert "warm: skipped: invalid model name" in r.stdout
    assert not bad or bad not in r.stdout                                  # the rejected text is never echoed
    assert len(posts) == 1 and f'"model":"{GLM_WARM}"' in posts[0]       # the loop went on with the valid name
    assert not os.path.exists("/tmp/opencode/pwned-warm")


def test_warm_valid_name_characters_are_accepted_and_the_body_is_valid_json(tmp_path):
    name = "hf.co/org/Model-7B_x:Q4_K_M@v1.2"
    r, posts = warm(tmp_path, ps=[], argv=[name])
    assert r.returncode == 0 and len(posts) == 1
    body = json.loads(posts[0].split(" -d ", 1)[1])
    assert body["model"] == name and body["max_tokens"] == 1 and body["stream"] is False


@pytest.mark.parametrize("free", ["N/A", "[N/A]", "abc", ""])
def test_warm_non_numeric_free_vram_skips_the_check_quietly(tmp_path, free):
    r, posts = warm(tmp_path, ps=["qwen3:0.6b"], free_mb=free)
    assert r.returncode == 0 and r.stderr == "" and len(posts) == 1 and "HTTP 200" in r.stdout


def test_warm_non_numeric_model_size_skips_the_check_quietly(tmp_path):
    shim = tmp_path / "state"
    r, _ = warm(tmp_path, ps=["qwen3:0.6b"], free_mb=40000)
    assert r.stderr == ""
    (shim / "api_tags.json").write_text('{"models": [{"name": "glm-4.7-flash:latest", "size": "huge"}]}')
    e = {"PATH": f"{tmp_path / 'shim'}:{os.environ['PATH']}", "SHIM_DIR": str(shim), "WARM_FRONT": "http://x"}
    r = subprocess.run(["bash", SCRIPT, GLM_WARM], env=e, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0 and r.stderr == "" and "HTTP 200" in r.stdout
