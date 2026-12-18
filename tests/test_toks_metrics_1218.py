"""Fleet wide tok/s metrics: running-device average, overall average, history buckets, endpoint, UI hooks."""
import json
import re
import shutil
import sqlite3
import subprocess
import time
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

import dashboard_page
import event_log
import fleet_db
import fleet_store
import fleet_toks_metrics as M

NOW = 1_800_000_000.0


def perf(ts, url, tok_s, model="m"):
    return {"ts": ts, "chosen_upstream": url, "model": model, "why": json.dumps({"tok_s": tok_s})}


def dev(device_id, name, online=True, kind="server"):
    return {"id": device_id, "name": name, "kind": kind, "states": {"heartbeat_online": online}}


HOSTS = [
    {"name": "raider", "url": "http://192.168.1.12:11445"},
    {"name": "vulcan-g1", "url": "http://192.168.1.20:11434"},
    {"name": "offline", "url": "http://192.168.1.30:11434"},
    {"name": "medianet-vm", "url": "http://medianet-vm.tunnel.fleet:11434"},
]


# ---------- pure math ----------

def test_running_avg_vs_overall_avg_excludes_offline_and_missing():
    rows = [
        perf(NOW - 300, "http://192.168.1.12:11445", 40),
        perf(NOW - 240, "http://192.168.1.12:11445", 60),
        perf(NOW - 200, "http://192.168.1.20:11434", 20),
        perf(NOW - 180, "http://192.168.1.30:11434", 100),   # offline now
    ]
    devices = [
        dev("server:raider", "raider"),
        dev("server:vulcan-g1", "vulcan-g1"),
        dev("server:nosample", "nosample"),                    # running, no samples
        dev("server:offline", "offline", online=False),
    ]
    out = M.compute(rows, [], [], HOSTS, devices, 1, NOW)
    # raider mean 50, vulcan mean 20 -> unweighted running mean 35
    assert out["running_avg_tok_s"] == 35.0
    # sample weighted over those two devices: (50*2 + 20*1) / 3
    assert out["running_weighted_avg_tok_s"] == 40.0
    # overall is sample weighted over every valid sample, including the offline host
    assert out["overall_avg_tok_s"] == 55.0
    assert out["overall_samples"] == 4
    assert out["running_with_data"] == 2
    # online raider, vulcan and the online no-sample device; offline host excluded
    assert out["running_total"] == 3
    by_id = {d["id"]: d for d in out["running_devices"]}
    assert by_id["server:nosample"]["avg_tok_s"] is None and by_id["server:nosample"]["samples"] == 0
    assert "server:offline" not in by_id


def test_invalid_sentinel_and_uncollected_nulls_are_counted_separately():
    rows = [
        perf(NOW - 300, "http://192.168.1.12:11445", 42),
        perf(NOW - 290, "http://192.168.1.12:11445", 1_000_000.0),
        perf(NOW - 280, "http://192.168.1.12:11445", None),
        perf(NOW - 270, "http://192.168.1.12:11445", 0),
        perf(NOW - 260, "http://192.168.1.12:11445", -5),
    ]
    out = M.compute(rows, [], [], HOSTS, [dev("server:raider", "raider")], 1, NOW)
    assert out["excluded_invalid"] == 3
    assert out["uncollected_samples"] == 1
    assert out["overall_samples"] == 1
    assert out["overall_avg_tok_s"] == 42.0
    assert out["running_avg_tok_s"] == 42.0


def test_medianet_pc_not_collected_samples_go_to_controller():
    rows = [
        perf(NOW - 100, "http://medianet-vm.tunnel.fleet:11434", 30),
        perf(NOW - 90, "http://medianet-vm.tunnel.fleet:11434", 50),
    ]
    devices = [
        dev("controller:medianet-vm", "medianet-vm", kind="controller"),
        dev("244bfe5562e8", "medianet-pc-1", kind="pc"),
    ]
    out = M.compute(rows, [], [], HOSTS, devices, 1, NOW)
    assert out["running_avg_tok_s"] == 40.0
    assert out["running_total"] == 1
    assert out["running_pcs"] == 1
    by_id = {d["id"]: d for d in out["running_devices"]}
    assert by_id["244bfe5562e8"]["avg_tok_s"] is None and by_id["244bfe5562e8"]["samples"] == 0
    assert by_id["controller:medianet-vm"]["avg_tok_s"] == 40.0


# ---------- bucketing ----------

@pytest.mark.parametrize("hours,count,bucket_s", [(1, 30, 120), (6, 36, 600), (24, 48, 1800), (168, 56, 10800)])
def test_bucket_counts_and_null_gaps(hours, count, bucket_s):
    rows = [perf(NOW - 5, "http://192.168.1.12:11445", 44)]
    inventory = [
        {"observed_at": NOW - 5, "device_id": "server:raider",
         "states_json": json.dumps({"heartbeat_online": True})},
    ]
    out = M.compute(rows, [], inventory, HOSTS, [dev("server:raider", "raider")], hours, NOW)
    assert out["bucket_s"] == bucket_s
    series = out["series"]
    assert len(series) == count
    # every bucket start is ordered and spaced by bucket_s
    assert all(series[i + 1]["ts"] - series[i]["ts"] == bucket_s for i in range(count - 1))
    # an empty first bucket is null, never zero
    assert series[0]["overall_avg_tok_s"] is None
    assert series[0]["running_devices_avg_tok_s"] is None
    assert series[0]["samples"] == 0
    assert series[-1]["overall_avg_tok_s"] == 44.0
    assert series[-1]["samples"] == 1
    assert series[-1]["active_devices"] == 1
    assert series[-1]["running_devices_avg_tok_s"] == 44.0
    assert sum(1 for b in series if b["overall_avg_tok_s"] is None) == count - 1


def test_series_uses_current_running_set_while_online_history_stays_informational():
    inventory = [
        {"observed_at": NOW - 100, "device_id": "server:raider",
         "states_json": json.dumps({"heartbeat_online": True})},
        # stale (>120 s before the last bucket) online snapshot must not count
        {"observed_at": NOW - 260, "device_id": "server:vulcan-g1",
         "states_json": json.dumps({"heartbeat_online": True})},
        # 60 s before the last bucket starts: outside the bucket, so not counted.
        {"observed_at": NOW - 180, "device_id": "server:edge",
         "states_json": json.dumps({"heartbeat_online": True})},
        # legacy ids are ignored
        {"observed_at": NOW - 10, "device_id": "medianet1",
         "states_json": json.dumps({"heartbeat_online": True})},
    ]
    rows = [
        perf(NOW - 5, "http://192.168.1.12:11445", 40),
        perf(NOW - 4, "http://192.168.1.20:11434", 80),
    ]
    out = M.compute(rows, [], inventory, HOSTS,
                    [dev("server:raider", "raider"), dev("server:vulcan-g1", "vulcan-g1")], 1, NOW)
    last = out["series"][-1]
    # Both devices are running now, regardless of which one inventory history says
    # was online in this old bucket: the line is mean(40, 80), not raider alone.
    assert last["running_devices_avg_tok_s"] == 60.0
    assert last["overall_avg_tok_s"] == 60.0
    assert last["active_devices"] == 2
    # online_devices remains informational from inventory snapshots inside the bucket.
    assert last["online_devices"] == 1


def test_empty_inputs_are_null_not_zero():
    out = M.compute([], [], [], [], [], 24, NOW)
    assert out["running_avg_tok_s"] is None
    assert out["running_weighted_avg_tok_s"] is None
    assert out["overall_avg_tok_s"] is None
    assert out["overall_samples"] == 0
    assert out["excluded_invalid"] == 0
    assert out["uncollected_samples"] == 0
    assert out["running_devices"] == []
    assert out["running_total"] == 0
    assert out["running_pcs"] == 0
    assert len(out["series"]) == 48
    assert all(b["overall_avg_tok_s"] is None and b["running_devices_avg_tok_s"] is None
               for b in out["series"])


@pytest.mark.parametrize("hours", [0, 2, 5, 12, 48, 336, -1])
def test_invalid_hours_rejected(hours, tmp_path):
    with pytest.raises(ValueError):
        M.compute([], [], [], [], [], hours, NOW)
    with pytest.raises(ValueError):
        M.load(str(tmp_path / "missing.db"), hours=hours, now=NOW)


# ---------- SQLite loader through the real store path ----------

def test_load_from_sqlite_store_and_no_bool_params(monkeypatch, tmp_path):
    db = str(tmp_path / "store.db")
    events = event_log.EventLog(db)
    store = fleet_store.FleetStore(db)
    try:
        with events._conn:
            for ts, tok in [(NOW - 120, 40.0), (NOW - 60, 60.0), (NOW - 30, 1_000_000.0)]:
                events._conn.execute(
                    "INSERT INTO events (ts,ts_iso,kind,model,chosen_upstream,why) VALUES (?,?,?,?,?,?)",
                    (ts, "x", "model_perf", "m", "http://192.168.1.12:11445", json.dumps({"tok_s": tok})),
                )
            events._conn.execute(
                "INSERT INTO events (ts,ts_iso,kind,model,chosen_upstream,why) VALUES (?,?,?,?,?,?)",
                (NOW - 10, "x", "route", "m", None,
                 json.dumps({"state": "finished", "device": "server:raider", "finished_at": NOW - 10})),
            )
        with store.db:
            store.insert("inventory_snapshots", {
                "observed_at": NOW - 20, "device_id": "server:raider",
                "states_json": json.dumps({"heartbeat_online": True}),
            })
        store.db.commit()

        real = fleet_db.connect
        recorders = []

        class RecordingConn:
            def __init__(self, conn):
                self._conn, self.calls = conn, []

            def execute(self, sql, args=()):
                self.calls.append((sql, tuple(args)))
                return self._conn.execute(sql, args)

            def close(self):
                self._conn.close()

        def connect(*a, **k):
            conn = RecordingConn(real(*a, **k))
            recorders.append(conn)
            return conn

        monkeypatch.setattr(fleet_db, "connect", connect)
        out = M.load(db, HOSTS[:1], [dev("server:raider", "raider")], hours=1, now=NOW)
    finally:
        events._conn.close()
        store.close()

    assert out["overall_avg_tok_s"] == 50.0
    assert out["running_avg_tok_s"] == 50.0
    assert out["overall_samples"] == 2
    assert out["excluded_invalid"] == 1
    assert out["source"] == "model_perf events"
    assert out["running_devices"][0]["id"] == "server:raider"
    assert out["series"][-1]["online_devices"] == 1

    calls = [call for conn in recorders for call in conn.calls]
    assert calls
    flat = [arg for _, args in calls for arg in args]
    assert flat and not any(isinstance(arg, bool) for arg in flat)
    for sql, _ in calls:
        assert "?" in sql
        for bad in ("->", " FILTER ", "strftime", "datetime("):
            assert bad not in sql
        if "inventory_snapshots" not in sql:
            assert "json_extract" not in sql
    inventory_sql = [sql for sql, _ in calls if "inventory_snapshots" in sql]
    assert inventory_sql and all("GROUP BY 1" in sql for sql in inventory_sql)
    assert not any("SELECT observed_at, device_id, states_json" in sql for sql, _ in calls)
    # Every perf upstream resolves through hosts, so the route fallback is unnecessary.
    assert not any(args and args[0] == "route" for _, args in calls)


def test_load_uses_route_fallback_for_unknown_upstream(tmp_path):
    db = str(tmp_path / "route_fallback.db")
    events = event_log.EventLog(db)
    store = fleet_store.FleetStore(db)
    try:
        with events._conn:
            events._conn.execute(
                "INSERT INTO events (ts,ts_iso,kind,model,chosen_upstream,why) VALUES (?,?,?,?,?,?)",
                (NOW - 30, "x", "model_perf", "m", "http://192.168.1.99:11434",
                 json.dumps({"tok_s": 55.0})),
            )
            events._conn.execute(
                "INSERT INTO events (ts,ts_iso,kind,model,chosen_upstream,why) VALUES (?,?,?,?,?,?)",
                (NOW - 29, "x", "route", "m", None,
                 json.dumps({"state": "finished", "device": "server:vulcan-g1",
                             "finished_at": NOW - 29})),
            )
        out = M.load(db, HOSTS, [dev("server:vulcan-g1", "vulcan-g1")], hours=1, now=NOW)
    finally:
        events._conn.close()
        store.close()

    assert out["overall_avg_tok_s"] == 55.0
    assert out["running_avg_tok_s"] == 55.0
    assert out["series"][-1]["running_devices_avg_tok_s"] == 55.0
    assert [d["id"] for d in out["running_devices"]] == ["server:vulcan-g1"]


def test_load_online_snapshot_before_bucket_start_is_not_counted(tmp_path):
    db = str(tmp_path / "online_boundary.db")
    events = event_log.EventLog(db)
    store = fleet_store.FleetStore(db)
    try:
        with store.db:
            store.insert("inventory_snapshots", {
                "observed_at": NOW - 180, "device_id": "server:raider",
                "states_json": json.dumps({"heartbeat_online": True}),
            })
        store.db.commit()
        out = M.load(db, [], [], hours=1, now=NOW)
    finally:
        events._conn.close()
        store.close()

    # The last bucket starts at NOW - 120; the snapshot 60 s earlier belongs to
    # the previous bucket, matching the SQL inside-bucket semantics.
    assert out["series"][-1]["online_devices"] is None
    assert out["series"][-2]["online_devices"] == 1


def test_load_excludes_medianet_inventory_rows_from_online_devices(tmp_path):
    db = str(tmp_path / "medianet_inventory.db")
    events = event_log.EventLog(db)
    store = fleet_store.FleetStore(db)
    try:
        with store.db:
            for device_id in ("medianet1", "server:raider"):
                store.insert("inventory_snapshots", {
                    "observed_at": NOW - 20, "device_id": device_id,
                    "states_json": json.dumps({"heartbeat_online": True}),
                })
        store.db.commit()
        out = M.load(db, [], [], hours=1, now=NOW)
    finally:
        events._conn.close()
        store.close()

    assert out["series"][-1]["online_devices"] == 1


def test_load_missing_sqlite_file_returns_empty(tmp_path):
    out = M.load(str(tmp_path / "nope.db"), hours=6, now=NOW)
    assert out["overall_avg_tok_s"] is None
    assert len(out["series"]) == 36


def test_inventory_bucket_sql_floors_on_sqlite_and_translates_for_postgres():
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("CREATE TABLE inventory_snapshots(observed_at REAL, device_id TEXT, states_json TEXT)")
        conn.executemany(
            "INSERT INTO inventory_snapshots VALUES (?,?,?)",
            [
                (100.0, "server:a", json.dumps({"heartbeat_online": True})),
                (219.9, "server:a", json.dumps({"heartbeat_online": True})),
                (220.0, "server:b", json.dumps({"heartbeat_online": False})),
                (339.0, "server:b", json.dumps({"heartbeat_online": True})),
            ],
        )
        assert M._inventory_online_counts(conn, 100.0, 340.0, 120, 2) == {0: 1, 1: 1}
    finally:
        conn.close()

    translated = fleet_db.translate_sql(
        "SELECT CAST((observed_at - ?) / 120 AS INTEGER) AS bucket_idx FROM inventory_snapshots"
    )
    assert translated == (
        "SELECT FLOOR((observed_at - %s)::double precision / 120)::BIGINT AS bucket_idx "
        "FROM inventory_snapshots"
    )


def test_inventory_sql_groups_by_positional_column():
    """PostgreSQL needs GROUP BY 1 for the placeholder-derived bucket expression."""
    seen = []

    class EmptyConn:
        def execute(self, sql, args=()):
            seen.append((sql, tuple(args)))
            return self

        def fetchall(self):
            return []

        @property
        def description(self):
            return []

    assert M._inventory_online_counts(EmptyConn(), 100.0, 340.0, 120, 2) == {}
    assert seen
    sql, args = seen[0]
    assert "GROUP BY 1" in sql
    assert "GROUP BY CAST(" not in sql
    # The bucket window-start placeholder appears only in SELECT/WHERE, never in GROUP BY.
    assert sql.count("observed_at - ?") == 1
    assert len(args) == 3
    translated = fleet_db.translate_sql(sql)
    assert "states_json LIKE" not in sql and "heartbeat_online" in sql
    assert "json_extract(states_json, '$.heartbeat_online') = 1" in sql
    # Top-level JSON extraction becomes the boolean-aware numeric helper on PG;
    # no serialization-dependent LIKE text matching survives translation.
    assert "pg_input_is_valid" in translated and "WHEN 'boolean' THEN" in translated
    assert "= 'true' THEN 1 ELSE 0" in translated
    assert "states_json ILIKE" not in translated
    # Literal percent signs are doubled for psycopg so they survive placeholder
    # translation instead of being consumed as format markers.
    assert "NOT ILIKE 'medianet%%'" in translated


def test_load_counts_top_level_heartbeat_online_variants_on_sqlite(tmp_path):
    db = str(tmp_path / "inventory.db")
    events = event_log.EventLog(db)
    store = fleet_store.FleetStore(db)
    try:
        rows = [
            ("server:compact", NOW - 20, '{"heartbeat_online":true,"x":1}'),
            ("server:spaces", NOW - 21, '{ "heartbeat_online" : true , "x" : 1 }'),
            ("server:reordered", NOW - 22, '{"x":1,"heartbeat_online":true}'),
            ("server:nested", NOW - 23, '{"x":{"heartbeat_online":true}}'),
            ("server:false", NOW - 24, '{"heartbeat_online":false}'),
            ("server:missing", NOW - 25, '{"x":1}'),
            ("server:null", NOW - 26, None),
            ("server:bad", NOW - 27, "not json"),
        ]
        with store.db:
            for device_id, observed_at, states_json in rows:
                store.insert("inventory_snapshots", {
                    "observed_at": observed_at, "device_id": device_id,
                    "states_json": states_json,
                })
        store.db.commit()
        out = M.load(db, [], [], hours=1, now=NOW)
    finally:
        events._conn.close()
        store.close()
    assert out["series"][-1]["online_devices"] == 3


def test_decimal_timestamps_are_accepted(tmp_path):
    rows = [{"ts": Decimal(str(NOW - 30)), "chosen_upstream": "http://192.168.1.12:11445",
             "model": "m", "why": json.dumps({"tok_s": 42.5})}]
    out = M.compute(rows, [], [], HOSTS, [dev("server:raider", "raider")], 1, Decimal(str(NOW)))
    assert out["overall_avg_tok_s"] == 42.5
    assert out["series"][-1]["overall_avg_tok_s"] == 42.5
    loaded = M.load(str(tmp_path / "missing.db"), hours=1, now=Decimal(str(NOW)))
    assert loaded["generated_at"] == NOW and loaded["overall_avg_tok_s"] is None


def test_event_queries_translate_for_psycopg_placeholders():
    for sql in (M._PERF_SQL, M._ROUTE_SQL):
        translated = fleet_db.translate_sql(sql)
        assert translated.count("%s") == sql.count("?") == 3
        # Every remaining percent must belong to a %s placeholder or an escaped %%.
        assert "%" not in translated.replace("%s", "").replace("%%", "")
        assert not re.search(r"%(?!s|%)", translated)


# ---------- endpoint ----------

def test_endpoint_returns_json_and_rejects_bad_hours(monkeypatch, tmp_path):
    from tests import inproc_front as F

    app, _state, db = F.build(monkeypatch, tmp_path, [])
    with sqlite3.connect(db) as conn:
        conn.execute(
            "INSERT INTO events (ts,ts_iso,kind,model,chosen_upstream,why) VALUES (?,?,?,?,?,?)",
            (time.time() - 20, "x", "model_perf", "m", "http://192.168.1.12:11445",
             json.dumps({"tok_s": 33.0})),
        )
    client = TestClient(app)
    ok = client.get("/gpu/metrics/toks?hours=1")
    assert ok.status_code == 200
    body = ok.json()
    for key in ("hours", "generated_at", "window_start", "running_devices", "running_avg_tok_s",
                "running_weighted_avg_tok_s", "running_with_data", "running_total", "running_pcs",
                "overall_avg_tok_s", "overall_samples", "excluded_invalid", "uncollected_samples",
                "series", "bucket_s", "source"):
        assert key in body
    assert body["hours"] == 1 and body["bucket_s"] == 120 and len(body["series"]) == 30
    assert body["overall_samples"] == 1
    assert body["source"] == "model_perf events"

    bad = client.get("/gpu/metrics/toks?hours=5")
    assert bad.status_code == 400
    assert bad.json() == {"error": "hours must be one of 1, 6, 24, 168"}
    for raw in ("abc", "1.5", "", "nan"):
        bad = client.get("/gpu/metrics/toks", params={"hours": raw})
        assert bad.status_code == 400
        assert bad.json() == {"error": "hours must be one of 1, 6, 24, 168"}


def test_endpoint_does_not_leak_internal_error_text(monkeypatch, tmp_path):
    from tests import inproc_front as F

    app, _state, _db = F.build(monkeypatch, tmp_path, [])

    def boom(*_a, **_k):
        raise RuntimeError("secret /private/path and credentials")

    monkeypatch.setattr(M, "load", boom)
    response = TestClient(app).get("/gpu/metrics/toks?hours=1")
    assert response.status_code == 500
    assert response.json() == {"error": "RuntimeError"}


# ---------- rendered dashboard hooks ----------

def test_dashboard_has_toks_card_and_controls():
    html = dashboard_page.DASHBOARD_HTML
    card_at = html.index('id="toks-card"')
    # the card sits immediately after the KPI row on the Overview tab
    assert html.index('<div class="kpis" id="kpis"></div>') < card_at
    overview = html[html.index('<section id="tab-overview"'):html.index('</section>', html.index('<section id="tab-overview"'))]
    assert 'id="toks-card"' in overview
    for needle in ('data-toks-hours="1"', 'data-toks-hours="6"', 'data-toks-hours="24"',
                   'data-toks-hours="168"', 'id="toks-chart"', 'id="toks-pills"',
                   'id="toks-running"', 'id="toks-overall"', 'id="toks-devices"'):
        assert needle in overview
    assert "markers('running_devices_avg_tok_s'" in html
    assert 'return `<circle cx=' in html
    assert "No tok/s samples in this range" in html
    assert "!S.some(b=>keys.some(k=>Number.isFinite(b[k])))" in html


def _dashboard_script():
    return dashboard_page.DASHBOARD_HTML.split("<script>")[-1].split("</script>")[0]


def test_average_speed_is_the_second_overview_kpi_and_updates_with_toks_data():
    script = _dashboard_script()
    render = _js_function(script, "renderKPIs", "gpuBlock")
    app = render.index("kpi('Requests · '")
    average = render.index("kpi('Average speed'")
    success = render.index("kpi('Success rate'")
    assert app < average < success
    assert 'id="toks-kpi-value"' in render and 'id="toks-kpi-sub"' in render
    updater = _js_function(script, "toksKPI", "toksNote")
    assert "$('#toks-kpi-value')" in updater and "$('#toks-kpi-sub')" in updater


def _js_function(script, name, next_name):
    start = script.index("function " + name + "(")
    return script[start:script.index("function " + next_name + "(", start)]


def test_toks_dashboard_js_escapes_untrusted_device_text():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required to execute the dashboard JavaScript")
    script = _dashboard_script()
    esc_line = next(line for line in script.splitlines() if line.startswith("const esc="))
    funcs = "\n".join([
        _js_function(script, "toksFmt", "toksStep"),
        _js_function(script, "toksDevices", "toksTipHTML"),
        _js_function(script, "toksTipHTML", "toksChart"),
    ])
    js = r"""
const assert=require('node:assert/strict');
const TOKS={data:{running_devices:[
  {id:'<script>alert(2)</script>',name:'<img src=x onerror=alert(1)>',avg_tok_s:12.3,yielded:false}
],series:[{ts:0,running_devices_avg_tok_s:null,overall_avg_tok_s:null,samples:0}]}};
const box={};
const $=s=>s==='#toks-devices'?box:{};
const setHTML=(el,html)=>{el.innerHTML=html};
/*ESC*/
/*FUNCS*/
toksDevices();
assert(!box.innerHTML.includes('<img'),box.innerHTML);
assert(!box.innerHTML.includes('<script'),box.innerHTML);
assert(box.innerHTML.includes('&lt;img'),box.innerHTML);
assert(box.innerHTML.includes('&lt;script&gt;'),box.innerHTML);
const tip=toksTipHTML(0);
assert(!tip.includes('<img')&&!tip.includes('<script'),tip);
assert(tip.includes('not collected'),tip);
assert(!tip.includes('not collected tok/s'),tip);
assert.equal(toksFmt(Infinity),'not collected');
assert.equal(toksFmt(NaN),'not collected');
assert.equal(toksFmt(null),'not collected');
assert.equal(toksFmt('oops'),'not collected');
console.log('toks xss ok');
""".replace("/*ESC*/", esc_line).replace("/*FUNCS*/", funcs)
    result = subprocess.run([node, "-e", js], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr + result.stdout
    assert "toks xss ok" in result.stdout


def test_toks_controls_are_buttons_not_form_fields():
    html = dashboard_page.DASHBOARD_HTML
    start = html.index('id="toks-card"')
    block = html[start:html.index('id="toks-devices"', start)]
    assert "<input" not in block.lower() and "<textarea" not in block.lower()
    assert "<select" not in block.lower()
    assert block.count("data-toks-hours=") == 4


def test_settings_tab_still_has_no_native_form_controls():
    html = dashboard_page.DASHBOARD_HTML
    tab = html[html.index('<section id="tab-settings"'):html.index('</section>', html.index('<section id="tab-settings"'))]
    start = html.index('/* ---------- six-step settings wizard ---------- */')
    end = html.index('/* ---------- nodes: servers -> workers ---------- */', start)
    settings = (tab + html[start:end]).lower()
    for bad in ('<input type="text"', "<input type='text'", '<input type="number"',
                "<input type='number'", "<textarea"):
        assert bad not in settings
