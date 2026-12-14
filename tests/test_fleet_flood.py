"""Flood-test tool tests: no network. The front is faked with httpx.MockTransport."""
import asyncio
import json
import sqlite3
import time

import httpx
import pytest

import fleet_flood as ff
from event_log import EventLog

REAL_WHY = ("no capable host had a free slot for 20s (queue wait limit; tier=light): medianet-vm: circuit open "
            "(recent failures) [PCs usable: none; skipped medianet1: offline]; raider: yielded to its user; "
            "sonic: full 2/2, est wait 1s; vulcan-g0: full 2/2, est wait 5s; vulcan-g1: circuit half_open; "
            "1 still queued; Retry-After 15s")


def live_payload(hosts):
    rows = [{"name": n, "device_id": "server:" + n, "state": st, "slots": slots, "inflight_count": inflight,
             "queue_depth": 0, "route": True, "booked_at": [], "inflight": [], "inflight_unmatched": 0}
            for n, st, slots, inflight in hosts]
    return {"ts": time.time(), "sample": False, "collected": {}, "queue": {"depth": 0, "entries": []}, "hosts": rows,
            "unattributed_inflight": [], "routes": [], "not_reported": [], "decisions": [], "not_collected": {}}


STUCK_HOSTS = [("medianet-vm", "down", 4, 0), ("raider", "up", 3, 0), ("sonic", "up", 2, 2),
               ("vulcan-g0", "up", 2, 2), ("vulcan-g1", "half_open", 3, 0)]


def device(name, models, status="verified", kind="server", label=None, controller=None):
    d = {"id": "server:" + name if kind == "server" else name, "name": name, "kind": kind,
         "models": [{"name": m, "digest": None, "size": None} for m in models],
         "model_inventory_status": status, "model_inventory_label": label, "model_inventory_source": "own_ollama",
         "states": {"heartbeat_online": True}}
    if controller:
        d["controller"] = {"id": controller, "name": controller}
    return d


class FakeFront:
    """Records concurrency and writes route events the way the real front does when a request ends."""

    def __init__(self, db=None, models=("qwen3:0.6b", "gemma3:1b", "qwen3:4b", "glm-4.7-flash"), delay=0.15,
                 serve=None, header=False, live_hosts=None, devices=None, shed=None, first_chunk_delay=0.0):
        self.db, self.models, self.delay, self.header = db, list(models), delay, header
        self.serve = serve or {}
        self.live_hosts = live_hosts or [("sonic", "up", 2, 0)]
        self.devices = devices
        self.shed = shed or {}
        self.first_chunk_delay = first_chunk_delay
        self.active = self.peak = 0
        self.live_calls = 0
        self.start_times = []

    def route_event(self, model, device_id, request_id):
        if not self.db:
            return
        con = sqlite3.connect(self.db)
        with con:
            con.execute("INSERT INTO events(ts,ts_iso,kind,model,why) VALUES(?,?,?,?,?)",
                        (time.time(), "x", "route", model, json.dumps({"request_id": request_id, "model": model,
                                                                      "state": "finished", "device": device_id})))
        con.close()

    async def handler(self, request):
        path = request.url.path
        if path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": m} for m in self.models]})
        if path == "/fleet/live":
            self.live_calls += 1
            return httpx.Response(200, json=live_payload(self.live_hosts))
        if path == "/gpu/devices":
            return httpx.Response(200, json={"devices": self.devices or []})
        body = json.loads(request.content)
        model = body["model"]
        self.start_times.append(time.time())
        self.active += 1
        self.peak = max(self.peak, self.active)
        try:
            await asyncio.sleep(self.delay)
        finally:
            self.active -= 1
        if model in self.shed:
            return httpx.Response(503, json={"error": "fleet busy: %s; retry in 15s" % self.shed[model]},
                                  headers={"Retry-After": "15"})
        dev = self.serve.get(model, "sonic")
        headers = {"x-served-by": dev} if self.header else {}
        front = self

        async def stream():
            await asyncio.sleep(front.first_chunk_delay)
            yield b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\n'
            await asyncio.sleep(0.05)
            yield b"data: [DONE]\n\n"
            front.route_event(model, "server:" + dev, "rid-%s-%s" % (model, id(body)))
        return httpx.Response(200, headers=headers, content=stream())

    def transport(self):
        return httpx.MockTransport(self.handler)


_RUN = ff.run_flood


def flood(front, **kw):
    kw.setdefault("settle", 0)
    kw.setdefault("sample_interval", 0.05)
    return asyncio.run(_RUN("http://front.test", transport=front.transport(), **kw))


@pytest.fixture
def db(tmp_path):
    path = str(tmp_path / "events.db")
    EventLog(path)
    return path


# ------------------------------------------------------------------ firing
def test_requests_are_truly_parallel(db):
    front = FakeFront(db, delay=0.3)
    res = flood(front, n=10, db=db)
    assert front.peak == 10                                    # all ten were inside the front at once
    assert res["spread"]["peak_concurrent_total"] == 10
    assert res["spread"]["launch_spread_ms"] < 150             # fired at the same instant, not in a loop of awaits
    assert [r["status"] for r in res["requests"]] == [200] * 10
    assert len(res["plan"]) == 10 and set(res["plan"]) == {"qwen3:0.6b", "gemma3:1b", "qwen3:4b", "glm-4.7-flash"}


def test_request_shape_and_tiny_reply(db):
    seen = []

    def handler(request):
        if request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "gemma3:1b"}]})
        if request.url.path in ("/fleet/live", "/gpu/devices"):
            return httpx.Response(404)
        seen.append((request.url.path, json.loads(request.content)))
        return httpx.Response(200, content=b'{"message":{"content":"ok"},"done":true}\n' if "chat" in request.url.path and "v1" not in request.url.path else b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\n')
    for api in ("v1", "native"):
        asyncio.run(ff.run_flood("http://f.test", n=1, models=["gemma3:1b"], api=api, db=db, settle=0,
                                 transport=httpx.MockTransport(handler)))
    assert seen[0][0] == "/v1/chat/completions" and seen[0][1]["max_tokens"] == 8 and seen[0][1]["stream"] is True
    assert seen[1][0] == "/api/chat" and seen[1][1]["options"]["num_predict"] == 8


def test_missing_models_skipped_with_reason_and_never_invented(db):
    front = FakeFront(db, models=("gemma3:1b",))
    res = flood(front, n=4, db=db, models=["gemma3:1b", "qwen3:4b", "glm-4.7-flash"])
    assert res["plan"] == ["gemma3:1b"] * 4
    assert {s["model"] for s in res["models_skipped"]} == {"qwen3:4b", "glm-4.7-flash"}
    assert all("/api/tags" in s["reason"] for s in res["models_skipped"])
    with pytest.raises(LookupError):
        flood(FakeFront(db, models=("other:1b",)), n=2, db=db)


def test_latest_tag_matches_bare_name(db):
    res = flood(FakeFront(db, models=("gemma3:1b:latest".replace(":1b:latest", ":latest"), "glm-4.7-flash:latest")), n=1,
                db=db, models=["glm-4.7-flash"])
    assert res["plan"] == ["glm-4.7-flash"]


def test_unreachable_front_is_an_error_not_a_pass():
    def boom(request):
        raise httpx.ConnectError("down")
    with pytest.raises(ConnectionError):
        asyncio.run(ff.run_flood("http://f.test", n=2, transport=httpx.MockTransport(boom), settle=0))


def test_ttft_is_measured_from_the_first_streamed_chunk(db):
    res = flood(FakeFront(db, delay=0.0, first_chunk_delay=0.2), n=1, db=db, models=["gemma3:1b"])
    r = res["requests"][0]
    assert r["ttft_ms"] >= 190 and r["latency_ms"] > r["ttft_ms"] and r["snippet"] == "ok"


def test_live_is_sampled_before_and_during_the_burst(db):
    front = FakeFront(db, delay=0.4)
    res = flood(front, n=3, db=db)
    assert len(res["samples"]) >= 3 and front.live_calls >= 3


# ------------------------------------------------------------------ device attribution
def test_device_from_route_events_by_time_window_and_model(db):
    front = FakeFront(db, serve={"qwen3:0.6b": "medianet1", "gemma3:1b": "vulcan-g1", "qwen3:4b": "sonic", "glm-4.7-flash": "raider"})
    res = flood(front, n=4, db=db)
    got = {r["model"]: (r["device"], r["device_source"]) for r in res["requests"]}
    assert got["qwen3:0.6b"] == ("medianet1", "route events")
    assert got["glm-4.7-flash"] == ("raider", "route events")
    assert res["spread"]["devices"] == {"medianet1": 1, "vulcan-g1": 1, "sonic": 1, "raider": 1}


def test_no_route_event_means_not_collected_never_a_guess(db):
    res = flood(FakeFront(None), n=2, db=db, models=["gemma3:1b", "qwen3:4b"])
    assert [r["device"] for r in res["requests"]] == ["not collected", "not collected"]
    assert all(r["device_source"] is None for r in res["requests"])
    assert all(r["inventory"]["verdict"] == "not_checked" for r in res["requests"])


def test_ambiguous_same_model_with_different_devices_is_not_collected(db):
    class Two(FakeFront):
        n = 0

        def route_event(self, model, device_id, request_id):
            Two.n += 1
            super().route_event(model, "server:sonic" if Two.n % 2 else "server:vulcan-g0", request_id)
    res = flood(Two(db, delay=0.1), n=2, db=db, models=["gemma3:1b"])
    assert [r["device"] for r in res["requests"]] == ["not collected", "not collected"]
    assert "ambiguous" in res["requests"][0]["device_note"]


def test_address_only_device_is_not_collected_and_not_printed(db):
    front = FakeFront(db)
    front.route_event = lambda model, device_id, rid: FakeFront.route_event(front, model, "url:http://10.1.2.3:11434", rid)
    res = flood(front, n=1, db=db, models=["gemma3:1b"])
    assert res["requests"][0]["device"] == "not collected"
    assert "10.1.2.3" not in json.dumps(res)


def test_served_by_header_is_used_when_present_and_addresses_are_dropped(db):
    res = flood(FakeFront(None, header=True, serve={"gemma3:1b": "sonic"}), n=1, db=db, models=["gemma3:1b"])
    assert (res["requests"][0]["device"], res["requests"][0]["device_source"]) == ("sonic", "x-served-by header")
    res = flood(FakeFront(None, header=True, serve={"gemma3:1b": "http://10.9.9.9:11434"}), n=1, db=db, models=["gemma3:1b"])
    assert res["requests"][0]["device"] == "not collected" and "10.9.9.9" not in json.dumps(res)


def test_falls_back_to_fleet_live_routes_when_events_db_is_unreadable():
    now = time.time()

    class Live(FakeFront):
        async def handler(self, request):
            if request.url.path == "/fleet/live":
                p = live_payload(self.live_hosts)
                p["routes"] = [{"request_id": "r1", "model": "gemma3:1b", "state": "finished", "device": "server:sonic",
                                "device_name": "sonic", "started_at": time.time() - 0.2, "finished_at": time.time(), "ts": time.time()}]
                return httpx.Response(200, json=p)
            return await super().handler(request)
    res = asyncio.run(ff.run_flood("http://f.test", n=1, models=["gemma3:1b"], db="/nonexistent/events.db", settle=0.0,
                                   sample_interval=0.05, transport=Live(None, delay=0.05).transport()))
    assert res["requests"][0]["device"] == "sonic" and res["requests"][0]["device_source"] == "/fleet/live routes"


# ------------------------------------------------------------------ false busy
def test_parse_shed_why_handles_nested_semicolons_and_brackets():
    p = ff.parse_shed_why("fleet busy: " + REAL_WHY + "; retry in 15s")
    assert p["parsed"]
    assert list(p["hosts"]) == ["medianet-vm", "raider", "sonic", "vulcan-g0", "vulcan-g1"]
    assert p["hosts"]["sonic"] == "full 2/2, est wait 1s"
    assert p["hosts"]["medianet-vm"].startswith("circuit open (recent failures) [PCs usable: none; skipped")
    assert p["tail"] == ["1 still queued", "Retry-After 15s"]
    assert ff.parse_shed_why("host at capacity 3 for 20s (queue wait limit); 1 still queued")["parsed"] is False


@pytest.mark.parametrize("reason,kind", [
    ("full 2/2, est wait 1s", "full"), ("full 3/3 (+1 kept for Hermes), est wait 2s", "full"),
    ("circuit half_open", "half_open"), ("circuit open (recent failures)", "circuit_open"),
    ("yielded to its user", "structural"), ("free 0/3 (warm)", "free"), ("free but cold: warm wait 1s <= cold-load 5s", "free_cold"),
    ("model not on its verified inventory", "structural"), ("no Medianet PC can take it (a: hot)", "structural")])
def test_classify_reason(reason, kind):
    assert ff.classify_reason(reason) == kind


def test_real_why_with_idle_half_open_vulcan_g1_is_false_busy(db):
    front = FakeFront(db, shed={"qwen3:4b": REAL_WHY}, live_hosts=STUCK_HOSTS, delay=0.2)
    res = flood(front, n=4, db=db)
    shed = next(r for r in res["requests"] if r["status"] == 503)
    assert shed["false_busy"]["verdict"] == "FALSE_BUSY"
    flagged = {f["host"] for f in shed["false_busy"]["findings"] if f["flag"] == "FALSE_BUSY"}
    assert flagged == {"vulcan-g1"}                                  # sonic / vulcan-g0 really are full 2/2
    assert res["verdict"]["pass"] is False and "false busy" in res["verdict"]["reasons"][0]
    assert "FAIL" in ff.render(res) and "FALSE_BUSY" in ff.render(res)


def test_same_why_is_real_busy_when_every_host_is_really_full_or_excluded(db):
    hosts = [("medianet-vm", "down", 4, 0), ("raider", "up", 3, 0), ("sonic", "up", 2, 2),
             ("vulcan-g0", "up", 2, 2), ("vulcan-g1", "half_open", 3, 3)]
    res = flood(FakeFront(db, shed={"qwen3:4b": REAL_WHY}, live_hosts=hosts), n=4, db=db)
    shed = next(r for r in res["requests"] if r["status"] == 503)
    assert shed["false_busy"]["verdict"] == "real_busy"
    assert not [f for f in shed["false_busy"]["findings"] if f["flag"] == "FALSE_BUSY"]
    assert res["verdict"]["pass"] is True


def test_circuit_open_with_free_slots_is_only_a_suspect_not_a_failure():
    rec = {"t_end": 100.0, "model": "qwen3:4b", "shed_why": REAL_WHY}
    samples = [{"t": 100.0, "sample_data": False, "hosts": {"medianet-vm": {"state": "down", "slots": 4, "inflight": 0, "route": True},
                                                            "vulcan-g1": {"state": "half_open", "slots": 3, "inflight": 3, "route": True}}}]
    out = ff.false_busy(rec, samples, {})
    assert out["verdict"] == "real_busy"
    assert [f["flag"] for f in out["findings"]] == ["SUSPECT"]


def test_capable_host_missing_from_the_why_is_false_busy_only_if_inventory_says_capable():
    why = "no capable host had a free slot for 20s (queue wait limit; tier=light): sonic: full 2/2, est wait 1s; 0 still queued; Retry-After 3s"
    rec = {"t_end": 50.0, "model": "gemma3:1b", "shed_why": why}
    samples = [{"t": 50.0, "sample_data": False, "hosts": {"sonic": {"state": "up", "slots": 2, "inflight": 2, "route": True},
                                                           "medianet-vm": {"state": "up", "slots": 4, "inflight": 1, "route": True}}}]
    capable = ff.normalize_inventory([device("medianet-vm", ["gemma3:1b"])])
    assert ff.false_busy(rec, samples, capable)["verdict"] == "FALSE_BUSY"
    assert ff.false_busy(rec, samples, ff.normalize_inventory([device("medianet-vm", ["qwen3:4b"])]))["verdict"] == "real_busy"
    assert ff.false_busy(rec, samples, {})["verdict"] == "real_busy"     # inventory not collected: can't claim capable


def test_free_listed_host_and_missing_slot_data():
    why = "no capable host had a free slot for 20s (queue wait limit; tier=light): sonic: free 0/2 (warm); 0 still queued; Retry-After 3s"
    rec = {"t_end": 5.0, "model": "m", "shed_why": why}
    assert ff.false_busy(rec, [{"t": 5.0, "sample_data": False, "hosts": {}}], {})["verdict"] == "FALSE_BUSY"
    why2 = why.replace("free 0/2 (warm)", "circuit half_open")
    out = ff.false_busy({**rec, "shed_why": why2}, [{"t": 5.0, "sample_data": False, "hosts": {"sonic": {"state": "half_open", "slots": None, "inflight": None}}}], {})
    assert out["verdict"] == "unverified"                                  # slots not collected: never asserted
    assert ff.false_busy({**rec, "shed_why": why2}, [], {})["verdict"] == "unverified"


def test_unparseable_shed_is_unverified_not_pass_by_default():
    out = ff.false_busy({"t_end": 1.0, "model": "m", "shed_why": "sonic at capacity 2 for 20s (queue wait limit)"}, [], {})
    assert out["verdict"] == "unverified"


def test_sample_data_flag_is_not_trusted():
    rec = {"t_end": 5.0, "model": "m", "shed_why": REAL_WHY}
    fake = [{"t": 5.0, "sample_data": True, "hosts": {"vulcan-g1": {"state": "up", "slots": 3, "inflight": 0}}}]
    assert ff.false_busy(rec, fake, {})["verdict"] == "unverified"


# ------------------------------------------------------------------ inventory
def test_inventory_mismatch_flagged_and_reported_lists_labelled(db):
    devices = [device("sonic", ["qwen3:0.6b", "glm-4.7-flash:latest-ctx64k"]),          # no gemma3:1b, ctx64k tag == glm-4.7-flash
               device("vulcan-g1", ["gemma3:1b"], status="reported", label="reported by controller (unverified)"),
               device("raider", [], status="stale")]
    serve = {"qwen3:0.6b": "sonic", "gemma3:1b": "sonic", "glm-4.7-flash": "sonic", "qwen3:4b": "vulcan-g1"}
    res = flood(FakeFront(db, serve=serve, devices=devices), n=4, db=db)
    inv = {r["model"]: r["inventory"] for r in res["requests"]}
    assert inv["qwen3:0.6b"]["verdict"] == "ok" and inv["glm-4.7-flash"]["verdict"] == "ok"
    assert inv["gemma3:1b"]["verdict"] == "mismatch" and "NOT on" in inv["gemma3:1b"]["detail"]
    assert inv["qwen3:4b"]["verdict"] == "mismatch" and inv["qwen3:4b"]["basis"] == "reported"
    assert res["verdict"]["pass"] is False and res["verdict"]["inventory_mismatch"] == 2
    assert res["inventory_source"] == "/gpu/devices"


def test_reported_list_hit_is_ok_but_never_called_verified():
    inv = ff.normalize_inventory([device("vulcan-g1", ["gemma3:1b"], status="reported", label="reported by controller (unverified)")])
    out = ff.check_inventory("vulcan-g1", "gemma3:1b", inv)
    assert out["verdict"] == "ok_unverified" and "unverified" in out["detail"]


def test_unverified_or_unknown_inventory_is_not_a_mismatch():
    inv = ff.normalize_inventory([device("sonic", [], status="stale"), device("pcx", [], status="unverified", kind="pc", controller="medianet-vm")])
    assert ff.check_inventory("sonic", "gemma3:1b", inv)["verdict"] == "not_checked"
    assert ff.check_inventory("pcx", "gemma3:1b", inv)["verdict"] == "not_checked"
    assert ff.check_inventory("nobody", "gemma3:1b", inv)["verdict"] == "not_checked"
    assert ff.check_inventory("not collected", "gemma3:1b", inv)["verdict"] == "not_checked"


def test_controller_inventory_is_the_union_of_its_pcs():
    devs = [device("medianet1", ["gemma3:1b"], kind="pc", controller="medianet-vm"),
            device("medianet2", ["qwen3:0.6b"], kind="pc", controller="medianet-vm"),
            device("medianet3", ["llama3.2:3b"], status="unverified", kind="pc", controller="medianet-vm")]
    inv = ff.normalize_inventory(devs)
    c = inv["medianet-vm"]
    assert c["status"] == "verified" and set(c["models"]) == {"gemma3:1b", "qwen3:0.6b"}
    assert ff.check_inventory("medianet-vm", "llama3.2:3b", inv)["verdict"] == "mismatch"


def test_inventory_falls_back_to_stored_snapshots(db):
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE inventory_snapshots(id INTEGER PRIMARY KEY, observed_at REAL, device_id TEXT, states_json TEXT, gpus_json TEXT, models_json TEXT, device_json TEXT)")
    d = device("sonic", ["qwen3:0.6b"])
    con.execute("INSERT INTO inventory_snapshots(observed_at,device_id,device_json) VALUES(1,'server:sonic',?)", (json.dumps(d),))
    con.commit(); con.close()
    res = flood(FakeFront(db, serve={"gemma3:1b": "sonic"}, devices=None), n=1, db=db, models=["gemma3:1b"])
    assert res["inventory_source"] == "inventory_snapshots"
    assert res["requests"][0]["inventory"]["verdict"] == "mismatch"


# ------------------------------------------------------------------ spread
def test_spread_counts_devices_and_overlap():
    t = [dict(status=200, device="a", t_start=0, t_end=2), dict(status=200, device="a", t_start=1, t_end=3),
         dict(status=200, device="b", t_start=1.5, t_end=4), dict(status=503, device="not collected", t_start=1.2, t_end=1.8)]
    s = ff.spread_verdict(t)
    assert s["devices"] == {"a": 2, "b": 1} and s["peak_concurrent_per_device"] == {"a": 2, "b": 1}
    assert s["peak_concurrent_total"] == 4 and s["peak_concurrent_served"] == 3
    assert ff.spread_verdict([dict(status=200, device="a", t_start=0, t_end=1)] * 4)["notes"][0].startswith("WARN single_device")


# ------------------------------------------------------------------ persistence
def _count(path, table):
    c = sqlite3.connect(path)
    n = c.execute("SELECT count(*) FROM %s" % table).fetchone()[0]
    c.close()
    return n


def test_runs_are_appended_and_nothing_is_pruned(db):
    for i in range(3):
        res = flood(FakeFront(db, shed={"qwen3:4b": REAL_WHY}, live_hosts=STUCK_HOSTS), n=4, db=db)
        assert ff.save_run(db, res) == 4
        if i == 0:
            first = res
    assert _count(db, "flood_runs") == 3 and _count(db, "flood_requests") == 12
    c = sqlite3.connect(db)
    row = c.execute("SELECT passed, reasons_json, spread_json FROM flood_runs WHERE run_id=?", (first["run_id"],)).fetchone()
    reqs = c.execute("SELECT model,status,device,false_busy,inventory_verdict,detail_json FROM flood_requests WHERE run_id=? ORDER BY idx", (first["run_id"],)).fetchall()
    c.close()
    assert row[0] == 0 and "false busy" in row[1] and json.loads(row[2])["peak_concurrent_total"] == 4
    assert [r[0] for r in reqs] == first["plan"] and any(r[3] == "FALSE_BUSY" for r in reqs)
    assert json.loads(reqs[0][5])["model"] == first["plan"][0]


def test_save_never_touches_existing_events_or_test_runs(db):
    import fleet_store
    store = fleet_store.FleetStore(db)
    store.save_test({"device": "server:sonic", "model": "gemma3:1b", "preset": "ping"}, {"ok": True, "response": "hi"})
    store.db.close()
    EventLog(db).log("request", model="x", path="/v1/chat/completions", status=200)
    res = flood(FakeFront(db), n=2, db=db)
    before = (_count(db, "events"), _count(db, "test_runs"))
    ff.save_run(db, res)
    assert (_count(db, "events"), _count(db, "test_runs")) == before
    ff.save_run(db, {**res, "run_id": "second"}, mirror_test_runs=True)
    assert _count(db, "test_runs") == before[1] + 2                     # mirror only appends
    c = sqlite3.connect(db)
    assert c.execute("SELECT count(*) FROM test_runs WHERE preset='flood' AND batch_id='second'").fetchone()[0] == 2
    c.close()


def test_stored_text_has_no_addresses(db):
    why = REAL_WHY.replace("raider: yielded to its user", "raider: yielded to its user (10.0.0.5:11434)")
    res = flood(FakeFront(db, shed={"qwen3:4b": why}, live_hosts=STUCK_HOSTS), n=4, db=db)
    ff.save_run(db, res)
    c = sqlite3.connect(db)
    blob = " ".join(str(v) for row in c.execute("SELECT * FROM flood_requests") for v in row)
    c.close()
    assert "10.0.0.5" not in blob and "x.x.x.x" in blob


# ------------------------------------------------------------------ CLI
def test_cli_exit_codes_and_table(monkeypatch, capsys, db):
    monkeypatch.setattr(ff, "run_flood", lambda *a, **k: asyncio.sleep(0, result=flood(FakeFront(db), n=3, db=db)))
    assert ff.main(["--front", "http://x", "--db", db, "--no-store"]) == 0
    out = capsys.readouterr().out
    assert "PASS" in out and "model" in out and "SPREAD" in out and "INVENTORY" in out
    bad = flood(FakeFront(db, shed={"qwen3:4b": REAL_WHY}, live_hosts=STUCK_HOSTS), n=4, db=db)
    monkeypatch.setattr(ff, "run_flood", lambda *a, **k: asyncio.sleep(0, result=bad))
    assert ff.main(["--front", "http://x", "--db", db]) == 1
    assert _count(db, "flood_runs") == 1                                # the failing run was stored too
    bad2 = flood(FakeFront(db, serve={"gemma3:1b": "sonic"}, devices=[device("sonic", ["qwen3:0.6b"])]), n=1, db=db, models=["gemma3:1b"])
    monkeypatch.setattr(ff, "run_flood", lambda *a, **k: asyncio.sleep(0, result=bad2))
    assert ff.main(["--no-store"]) == 1


def test_cli_returns_2_when_front_is_unreachable(monkeypatch, capsys):
    async def boom(*a, **k):
        raise ConnectionError("front /api/tags not reachable")
    monkeypatch.setattr(ff, "run_flood", boom)
    assert ff.main(["--no-store"]) == 2
    assert "not reachable" in capsys.readouterr().err


def test_default_db_is_the_front_event_log_path():
    import event_log
    assert ff.default_db() == event_log.DB_PATH
