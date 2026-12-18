import pytest
"""PostgreSQL backend coverage against the local fleet_lb_test database.

The runtime keeps SQLite as its default; this module opts in before importing
the stores, resets the three schemas between tests and exercises every module
that owns a SQLite connection.  Credentials come only from the password file
used by the runtime, never from this file.
"""
import json
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "scripts"))

@pytest.fixture(autouse=True)
def _pg_env(monkeypatch):
    monkeypatch.setenv("FLEET_DB_BACKEND", "postgres")
    monkeypatch.setenv("FLEET_PG_HOST", "127.0.0.1")
    monkeypatch.setenv("FLEET_PG_PORT", "55440")
    monkeypatch.setenv("FLEET_PG_USER", "app_fleet_lb")
    monkeypatch.setenv("FLEET_PG_DATABASE", "fleet_lb_test")
    monkeypatch.setenv("FLEET_PG_PASSWORD_FILE", os.path.expanduser("~/.config/openjev-fleet/postgres_password"))

psycopg = pytest.importorskip("psycopg", reason="PostgreSQL backend tests require the optional psycopg package")

import fleet_db
import copy_sqlite_to_postgres as copy_pg


def _admin():
    kwargs = dict(fleet_db._connect_kwargs())
    kwargs["autocommit"] = True
    return psycopg.connect(**kwargs)


@pytest.fixture(autouse=True)
def reset_schemas():
    with _admin() as conn:
        for schema in ("events", "badges", "quality"):
            conn.execute("DROP SCHEMA IF EXISTS %s CASCADE" % schema)
    yield
    with _admin() as conn:
        for schema in ("events", "badges", "quality"):
            conn.execute("DROP SCHEMA IF EXISTS %s CASCADE" % schema)


def _connections(tmp_path):
    from event_log import EventLog
    from fleet_store import FleetStore
    log = EventLog(str(tmp_path / "events.db"))
    store = FleetStore(str(tmp_path / "events.db"))
    return log, store


def _requests(log, n=5, age=10.0, model="qwen3:4b", upstream="http://10.0.0.1:11434", status=200):
    now = time.time()
    ids = []
    for i in range(n):
        ids.append(log.log("request", path="/api/chat", model=model, status=status,
                           chosen_upstream=upstream, why=json.dumps({"tok_s": 20 + i}),
                           duration_ms=1000.0 + i))
    return ids


def test_event_log_roundtrip_and_lastrowid(tmp_path):
    log, _ = _connections(tmp_path)
    try:
        ids = _requests(log, 3)
        assert all(isinstance(i, int) and i > 0 for i in ids)
        assert ids == sorted(ids)
        rows = log.recent(limit=10)
        assert len(rows) == 3
        assert [dict(r)["kind"] for r in rows] == ["request"] * 3
        first = rows[0]
        assert first["model"] == "qwen3:4b"
        assert first["ts_iso"]
    finally:
        log.close()


def test_fleet_store_inserts_and_reads(tmp_path):
    log, store = _connections(tmp_path)
    try:
        _requests(log, 2)
        store.insert("test_runs", dict(observed_at=time.time(), device_id="dev", model="m",
                                       tokens=7, result_json='{"ok": true}'))
        store.insert("inventory_snapshots", dict(observed_at=time.time(), device_id="dev",
                                                 states_json="{}", gpus_json="[]",
                                                 models_json="[]", device_json='{"id": "dev"}'))
        store.insert("health_samples", dict(observed_at=time.time(), device_id="dev", gpu_index="0",
                                            util=10.0, temp_c=42.0))
        row = store.db.execute("SELECT device_id, tokens FROM test_runs").fetchone()
        assert row["device_id"] == "dev"
        assert row["tokens"] == 7
        assert store.db.execute("SELECT COUNT(*) FROM inventory_snapshots").fetchone()[0] == 1
        assert store.latest_pc_models() == {}
    finally:
        log.close()
        store.db.close()


def test_badge_engine_runs_against_events(tmp_path):
    from badges import BadgeEngine
    log, _ = _connections(tmp_path)
    try:
        _requests(log, 6)
        engine = BadgeEngine(str(tmp_path / "events.db"), str(tmp_path / "badges.db"), lambda u: u)
        result = engine.run()
        assert result["events_rows"] >= 6
        assert result["new_awards"] >= 1
        assert engine.awards()
    finally:
        log.close()


def test_quality_tracker_open_and_summarize(tmp_path):
    from fleet_quality import QualityTracker, summarize
    tracker = QualityTracker(str(tmp_path / "quality.db"), start=False)
    conn = tracker._open()
    try:
        now = time.time()
        for i in range(3):
            conn.execute("INSERT INTO requests (id, ts, ts_iso, route, task_kind, auto_ok, signals) "
                         "VALUES (?,?,?,?,?,?,?)", ("r%d" % i, now, "now", "/api/chat", "chat", 1, "[]"))
        conn.execute("INSERT INTO feedback (request_id, ts, score) VALUES (?,?,?)", ("r0", now, 1.0))
        conn.commit()
        summary = summarize(str(tmp_path / "quality.db"))
        assert summary["total"]["n"] == 3
        assert summary["by_kind"]["chat"][0]["n"] == 3
    finally:
        conn.close()


def test_achievements_compute(tmp_path):
    import achievements
    log, _ = _connections(tmp_path)
    try:
        for _ in range(25):
            log.log("request", path="/api/chat", model="big:latest", status=200,
                    chosen_upstream="http://10.0.0.1:11434")
        result = achievements.compute(str(tmp_path / "events.db"), "7d")
        assert result["available"] is True
        assert [a["id"] for a in result["awards"]] == achievements.AWARD_IDS
        winner = next(a["winner"] for a in result["awards"] if a["id"] == "zeus")
        assert winner["name"] == "big"
    finally:
        log.close()


def test_device_history_reads_events(tmp_path):
    from device_history import read_history
    log, _ = _connections(tmp_path)
    try:
        for _ in range(4):
            log.log("request", path="/api/generate", model="m", status=200,
                    chosen_upstream="home", why=json.dumps({"tok_s": 12.0}))
        now = time.time()
        device = dict(id="server:home", kind="server", host_label="home", gpus=[{"index": 0}])
        history = read_history(str(tmp_path / "events.db"), device, "1h", {}, lambda h: h, now=now)
        assert history["events_available"] is True
        assert sum(p[1] for p in history["series"]["requests"]["points"]) == 4
        assert history["recent_events"]
    finally:
        log.close()


def test_dashboard_api_stats(tmp_path):
    from dashboard_api import DashboardData
    log, store = _connections(tmp_path)
    try:
        _requests(log, 4)
        store.insert("test_runs", dict(observed_at=time.time(), device_id="dev", model="m"))
        stats = DashboardData(str(tmp_path / "events.db")).stats(lambda u: u or "local")
        assert "error" not in stats
        assert stats["fleet"]["requests_24h"] >= 4
    finally:
        log.close()
        store.db.close()


def test_fleet_live_view_completed_counts(tmp_path):
    import fleet_live_view
    log, _ = _connections(tmp_path)
    try:
        now = time.time()
        for state in ("finished", "finished", "error"):
            log.log("route", path="/api/chat", model="m", status=200,
                    chosen_upstream="dev",
                    why=json.dumps({"device": "server:home", "state": state}))
        counts = fleet_live_view.completed_counts(str(tmp_path / "events.db"), now)
        assert counts is not None
        assert counts["devices"]["server:home"]["today"] == 2
        assert counts["devices"]["server:home"]["failed_today"] == 1
    finally:
        log.close()


def test_model_stats_loads_events(tmp_path):
    from model_stats import ModelStats
    log, _ = _connections(tmp_path)
    try:
        _requests(log, 3, upstream="http://10.0.0.2:11434")
        log.log("model_perf", path="/api/chat", model="qwen3:4b",
                chosen_upstream="http://10.0.0.2:11434", why=json.dumps({"tok_s": 33.0}))
        stats = ModelStats()
        assert stats.load_from_db(str(tmp_path / "events.db")) >= 3
        snap = stats.snapshot()
        assert snap["pairs"]
        assert snap["pairs"][0]["requests"] >= 1
        assert snap["pairs"][0]["tok_s_median"] == 33.0
    finally:
        log.close()


def test_fleet_flood_reads_inventory_snapshots(tmp_path):
    import fleet_flood
    log, store = _connections(tmp_path)
    try:
        store.insert("inventory_snapshots", dict(observed_at=time.time(), device_id="dev",
                                                 states_json="{}", gpus_json="[]",
                                                 models_json="[]",
                                                 device_json=json.dumps({"id": "dev", "models": ["m"]})))
        store.db.commit()
        conn = fleet_db.connect("events", str(tmp_path / "events.db"), readonly=True)
        try:
            rows = fleet_flood.inventory_from_snapshots(conn)
        finally:
            conn.close()
        assert rows and rows[0]["id"] == "dev"
    finally:
        log.close()
        store.db.close()


def test_copy_sqlite_to_postgres(tmp_path, monkeypatch):
    monkeypatch.delenv("FLEET_DB_BACKEND", raising=False)
    monkeypatch.delenv("FLEET_DATABASE_URL", raising=False)
    from event_log import EventLog
    from badges import BadgeEngine
    from fleet_quality import QualityTracker

    events_db = str(tmp_path / "events.db")
    badges_db = str(tmp_path / "badges.db")
    quality_db = str(tmp_path / "quality.db")
    log = EventLog(events_db)
    try:
        for _ in range(5):
            log.log("request", path="/api/chat", model="m", status=200, chosen_upstream="u")
    finally:
        log.close()
    BadgeEngine(events_db, badges_db, lambda u: u).run()
    quality = QualityTracker(quality_db, start=False)
    conn = quality._open()
    try:
        now = time.time()
        for i in range(2):
            conn.execute("INSERT INTO requests (id, ts, ts_iso, route, task_kind, auto_ok, signals) "
                         "VALUES (?,?,?,?,?,?,?)", ("r%d" % i, now, "now", "/api/chat", "chat", 1, "[]"))
        conn.commit()
    finally:
        conn.close()

    monkeypatch.setenv("FLEET_DB_BACKEND", "postgres")
    assert ("events", "events") in copy_pg.selection("heavy")
    assert ("events", "events") not in copy_pg.selection("fast")
    assert ("badges", "awards") in copy_pg.selection("fast")
    assert ("quality", "requests") in copy_pg.selection("fast")

    result = copy_pg.copy_database("fleet_lb_test", events_db, badges_db, quality_db,
                                   only="all", truncate=True, do_verify=True, allow_truncate_live=True)
    assert result["mismatches"] == []
    assert result["copied"]["events.events"] == 5
    assert result["copied"]["quality.requests"] == 2
    assert result["copied"]["badges.awards"] >= 1

    pg = fleet_db.connect("events", events_db)
    try:
        assert pg.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 5
    finally:
        pg.close()
    log2 = EventLog(events_db)
    try:
        new_id = log2.log("request", path="/api/chat", model="m", status=200, chosen_upstream="u")
        assert new_id == 6
    finally:
        log2.close()


def test_literal_percent_in_like_and_modulo():
    import fleet_db
    conn = fleet_db.connect("events", "events.db")
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS _test_pct (id INTEGER PRIMARY KEY, name TEXT)")
        conn.execute("DELETE FROM _test_pct")
        conn.execute("INSERT INTO _test_pct (id, name) VALUES (?, ?)", (1, "alpha_one"))
        conn.execute("INSERT INTO _test_pct (id, name) VALUES (?, ?)", (2, "beta_two"))
        conn.commit()
        rows = conn.execute("SELECT name FROM _test_pct WHERE name LIKE 'alpha%'").fetchall()
        assert [r[0] for r in rows] == ["alpha_one"]
        rows2 = conn.execute("SELECT id FROM _test_pct WHERE id % 2 = ?", (0,)).fetchall()
        assert [r[0] for r in rows2] == [2]
        conn.execute("DROP TABLE _test_pct")
        conn.commit()
    finally:
        conn.close()


def test_plain_select_does_not_leave_idle_in_transaction():
    import fleet_db
    import psycopg
    conn = fleet_db.connect("events", "events.db")
    try:
        conn.execute("SELECT 1").fetchone()
        assert conn._conn.info.transaction_status == psycopg.pq.TransactionStatus.IDLE
    finally:
        conn.close()


def test_failed_statement_preserves_prior_writes_in_transaction():
    import fleet_db
    conn = fleet_db.connect("events", "events.db")
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS _test_sp (id INTEGER PRIMARY KEY, v TEXT)")
        conn.execute("DELETE FROM _test_sp")
        conn.commit()
        conn.execute("INSERT INTO _test_sp (id, v) VALUES (?, ?)", (1, "ok"))
        with pytest.raises(fleet_db.DB_ERRORS):
            conn.execute("INSERT INTO _test_sp (id, v) VALUES (?, ?)", (1, "dup"))
        conn.commit()
        rows = conn.execute("SELECT id, v FROM _test_sp").fetchall()
        assert [(r[0], r[1]) for r in rows] == [(1, "ok")]
        conn.execute("DROP TABLE _test_sp")
        conn.commit()
    finally:
        conn.close()


def test_reconnect_after_closed_connection():
    import fleet_db
    conn = fleet_db.connect("events", "events.db")
    try:
        assert conn.execute("SELECT 42").fetchone()[0] == 42
        conn._conn.close()
        assert conn.execute("SELECT 43").fetchone()[0] == 43
    finally:
        conn.close()


def test_copier_guards_and_ordering(tmp_path, monkeypatch):
    import sqlite3
    from scripts import copy_sqlite_to_postgres as copier

    # Badges must come before events
    sel = copier.selection("all")
    first_badge = next(i for i, (sc, _) in enumerate(sel) if sc == "badges")
    first_event = next(i for i, (sc, _) in enumerate(sel) if sc == "events")
    assert first_badge < first_event

    # Bytea escaping uses double backslash
    assert copier._copy_cell(b"\xde\xad") == "\\\\xdead"

    # --truncate refused while FLEET_DB_BACKEND=postgres is set
    with pytest.raises(RuntimeError, match="Refusing to --truncate"):
        copier.copy_database("fleet_lb_test", str(tmp_path / "e.db"), str(tmp_path / "b.db"),
                             str(tmp_path / "q.db"), truncate=True)

    # Unknown table in source SQLite fails closed
    monkeypatch.delenv("FLEET_DB_BACKEND", raising=False)
    bad_ev = tmp_path / "events.db"
    c = sqlite3.connect(bad_ev)
    c.execute("CREATE TABLE mystery_table (id INTEGER PRIMARY KEY)")
    c.commit()
    c.close()
    with pytest.raises(RuntimeError, match="Unmapped SQLite tables"):
        copier.copy_database("fleet_lb_test", str(bad_ev), str(tmp_path / "b.db"),
                             str(tmp_path / "q.db"), only="events")
