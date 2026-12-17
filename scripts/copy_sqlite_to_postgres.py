#!/usr/bin/env python3
"""Copy the fleet SQLite stores into one PostgreSQL database.

The three logical SQLite files map to PostgreSQL schemas:

    events.db  -> events
    badges.db  -> badges
    quality.db -> quality

Large tables are streamed with PostgreSQL ``COPY`` in chunks, so the 4 GB
events database is never loaded into memory.  Passwords are read the same way
as the runtime backend (``FLEET_PG_PASSWORD_FILE``, ``FLEET_DATABASE_URL`` or
libpq's ``PGPASSWORD``) and are never printed.

Examples:
    .venv/bin/python scripts/copy_sqlite_to_postgres.py --db fleet_lb --truncate --verify
    .venv/bin/python scripts/copy_sqlite_to_postgres.py --db fleet_lb_test --only fast
    .venv/bin/python scripts/copy_sqlite_to_postgres.py --only heavy
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import fleet_db  # noqa: E402

try:
    import psycopg
    from psycopg.conninfo import make_conninfo
except Exception as exc:  # pragma: no cover - psycopg is required for this tool
    raise SystemExit("psycopg is required: %s" % exc)

SCHEMAS = ("events", "badges", "quality")
DEFAULT_EVENTS = "events.db"
DEFAULT_BADGES = os.path.join("fleet-state", "badges.db")
DEFAULT_QUALITY = "~/.local/state/openjev-fleet/quality.db"

EVENT_HEAVY_TABLES = ("events", "health_samples", "inventory_snapshots")
EVENT_SMALL_TABLES = (
    "test_runs", "telemetry_snapshots", "pc_model_lists", "schema_version",
    "diagnostic_batches", "flood_runs", "flood_requests",
    "gpu_pins", "nas_jobs", "placement_breakers", "placement_decisions",
    "placement_not_fits", "placement_reservations", "placement_residency",
    "placement_settings", "placement_usage",
)
BADGE_TABLES = ("meta", "req_hour", "pair", "perf", "streak", "health_hour", "tests", "awards")
QUALITY_TABLES = ("requests", "feedback")

TABLE_DDL = {
    "events": (
        """CREATE TABLE IF NOT EXISTS events.events(
             id BIGSERIAL PRIMARY KEY, ts DOUBLE PRECISION NOT NULL, ts_iso TEXT NOT NULL,
             kind TEXT NOT NULL, path TEXT, model TEXT, stream INTEGER, client TEXT,
             chosen_upstream TEXT, why TEXT, route_latency_ms DOUBLE PRECISION, scores TEXT,
             status INTEGER, duration_ms DOUBLE PRECISION, prompt TEXT, reply TEXT)""",
        "CREATE INDEX IF NOT EXISTS idx_events_ts ON events.events(ts)",
        "CREATE INDEX IF NOT EXISTS idx_events_kind ON events.events(kind)",
        "CREATE INDEX IF NOT EXISTS idx_events_chosen ON events.events(chosen_upstream)",
        "CREATE INDEX IF NOT EXISTS idx_events_model ON events.events(model)",
        """CREATE TABLE IF NOT EXISTS events.test_runs(
             id BIGSERIAL PRIMARY KEY, observed_at DOUBLE PRECISION, device_id TEXT, gpu TEXT,
             model TEXT, preset TEXT, prompt TEXT, prompt_hash TEXT, actual_device TEXT,
             actual_host TEXT, actual_gpu TEXT, confirmed INTEGER, confirmation TEXT,
             actual_model TEXT, digest TEXT, ttft_ms DOUBLE PRECISION, latency_ms DOUBLE PRECISION,
             tokens INTEGER, prompt_tokens INTEGER, tokens_per_s DOUBLE PRECISION,
             answer_snippet TEXT, error_code TEXT, error_message TEXT, manual INTEGER,
             batch_id TEXT, result_json TEXT, actual_digest TEXT, selected_controller TEXT,
             actual_controller TEXT)""",
        "CREATE INDEX IF NOT EXISTS test_rows ON events.test_runs(device_id, model, id)",
        """CREATE TABLE IF NOT EXISTS events.inventory_snapshots(
             id BIGSERIAL PRIMARY KEY, observed_at DOUBLE PRECISION, device_id TEXT,
             states_json TEXT, gpus_json TEXT, models_json TEXT, device_json TEXT)""",
        "CREATE INDEX IF NOT EXISTS inventory_latest ON events.inventory_snapshots(device_id, id)",
        """CREATE TABLE IF NOT EXISTS events.health_samples(
             id BIGSERIAL PRIMARY KEY, observed_at DOUBLE PRECISION, device_id TEXT,
             gpu_index TEXT, util DOUBLE PRECISION, vram_used_mb DOUBLE PRECISION,
             vram_total_mb DOUBLE PRECISION, temp_c DOUBLE PRECISION, cpu_pct DOUBLE PRECISION,
             ram_used_mb DOUBLE PRECISION, ram_total_mb DOUBLE PRECISION, states_json TEXT)""",
        "CREATE INDEX IF NOT EXISTS health_rows ON events.health_samples(device_id, observed_at)",
        """CREATE TABLE IF NOT EXISTS events.telemetry_snapshots(
             id BIGSERIAL PRIMARY KEY, observed_at DOUBLE PRECISION, endpoint TEXT, payload_json TEXT)""",
        """CREATE TABLE IF NOT EXISTS events.pc_model_lists(
             id BIGSERIAL PRIMARY KEY, observed_at DOUBLE PRECISION, site TEXT, pc TEXT,
             collected_at DOUBLE PRECISION, source TEXT, model_count INTEGER, models_json TEXT)""",
        "CREATE INDEX IF NOT EXISTS pc_model_latest ON events.pc_model_lists(site, pc, id)",
        """CREATE TABLE IF NOT EXISTS events.schema_version(
             version INTEGER PRIMARY KEY, applied_at DOUBLE PRECISION NOT NULL)""",
        """CREATE TABLE IF NOT EXISTS events.diagnostic_batches(
             id TEXT PRIMARY KEY, status TEXT, state_json TEXT NOT NULL)""",
        """CREATE TABLE IF NOT EXISTS events.flood_runs(
             id BIGSERIAL PRIMARY KEY, run_id TEXT UNIQUE NOT NULL, started_at DOUBLE PRECISION,
             started_iso TEXT, finished_at DOUBLE PRECISION, front TEXT, api TEXT, stream INTEGER,
             n INTEGER, tool_version INTEGER, passed INTEGER, reasons_json TEXT, models_json TEXT,
             skipped_json TEXT, spread_json TEXT, false_busy_json TEXT, inventory_source TEXT,
             samples_json TEXT, summary_json TEXT)""",
        "CREATE INDEX IF NOT EXISTS flood_runs_time ON events.flood_runs(started_at)",
        """CREATE TABLE IF NOT EXISTS events.flood_requests(
             id BIGSERIAL PRIMARY KEY, run_id TEXT NOT NULL, idx INTEGER, model TEXT,
             status INTEGER, error TEXT, t_start DOUBLE PRECISION, t_end DOUBLE PRECISION,
             latency_ms DOUBLE PRECISION, ttft_ms DOUBLE PRECISION, snippet TEXT, device TEXT,
             device_source TEXT, served_by_header TEXT, shed_why TEXT, false_busy TEXT,
             inventory_verdict TEXT, inventory_detail TEXT, detail_json TEXT)""",
        "CREATE INDEX IF NOT EXISTS flood_requests_run ON events.flood_requests(run_id, idx)",
        """CREATE TABLE IF NOT EXISTS events.gpu_pins(
             id BIGSERIAL PRIMARY KEY, host TEXT, gpu INTEGER, model TEXT, kind TEXT,
             reason TEXT, created_at DOUBLE PRECISION, expires_at DOUBLE PRECISION,
             released_at DOUBLE PRECISION, released_reason TEXT, source TEXT)""",
        """CREATE TABLE IF NOT EXISTS events.nas_jobs(
             id TEXT PRIMARY KEY, kind TEXT, target TEXT, models_json TEXT, state TEXT,
             progress DOUBLE PRECISION, error TEXT, result_json TEXT,
             created_at DOUBLE PRECISION, updated_at DOUBLE PRECISION)""",
        """CREATE TABLE IF NOT EXISTS events.placement_breakers(
             host TEXT, gpu INTEGER, failures INTEGER, state TEXT, opened_at DOUBLE PRECISION,
             probe_claimed INTEGER, reason TEXT, updated_at DOUBLE PRECISION,
             PRIMARY KEY (host, gpu))""",
        """CREATE TABLE IF NOT EXISTS events.placement_decisions(
             id BIGSERIAL PRIMARY KEY, ts DOUBLE PRECISION, kind TEXT, model TEXT, host TEXT,
             gpu INTEGER, decision TEXT, reason TEXT)""",
        """CREATE TABLE IF NOT EXISTS events.placement_not_fits(
             id BIGSERIAL PRIMARY KEY, ts DOUBLE PRECISION, host TEXT, gpu INTEGER, model TEXT,
             num_ctx INTEGER, size BIGINT, size_vram BIGINT, reason TEXT)""",
        """CREATE TABLE IF NOT EXISTS events.placement_reservations(
             id BIGSERIAL PRIMARY KEY, host TEXT, gpu INTEGER, model TEXT,
             created_at DOUBLE PRECISION, expires_at DOUBLE PRECISION,
             released_at DOUBLE PRECISION, released_reason TEXT)""",
        """CREATE TABLE IF NOT EXISTS events.placement_residency(
             host TEXT, gpu INTEGER, model TEXT, loaded_at DOUBLE PRECISION,
             last_used_at DOUBLE PRECISION, PRIMARY KEY (host, gpu, model))""",
        """CREATE TABLE IF NOT EXISTS events.placement_settings(
             scope TEXT, target TEXT, key TEXT, value_json TEXT, updated_at DOUBLE PRECISION,
             PRIMARY KEY (scope, target, key))""",
        """CREATE TABLE IF NOT EXISTS events.placement_usage(
             id BIGSERIAL PRIMARY KEY, ts DOUBLE PRECISION, caller TEXT, model TEXT,
             hour INTEGER, host TEXT, duration_ms DOUBLE PRECISION, load_ms DOUBLE PRECISION)""",
    ),
    "badges": (
        "CREATE TABLE IF NOT EXISTS badges.meta(k TEXT PRIMARY KEY, v TEXT)",
        """CREATE TABLE IF NOT EXISTS badges.req_hour(
             hour INTEGER, htype TEXT, holder TEXT, ok INTEGER DEFAULT 0, fail INTEGER DEFAULT 0,
             neutral INTEGER DEFAULT 0, timeouts INTEGER DEFAULT 0, busy_ms DOUBLE PRECISION DEFAULT 0,
             max_ok_ms DOUBLE PRECISION DEFAULT 0, PRIMARY KEY(hour, htype, holder))""",
        "CREATE INDEX IF NOT EXISTS req_hour_holder ON badges.req_hour(htype, holder)",
        "CREATE TABLE IF NOT EXISTS badges.pair(model TEXT, gpu TEXT, ok INTEGER, PRIMARY KEY(model, gpu))",
        "CREATE TABLE IF NOT EXISTS badges.perf(ts DOUBLE PRECISION, model TEXT, gpu TEXT, device TEXT, metric TEXT, value DOUBLE PRECISION)",
        "CREATE INDEX IF NOT EXISTS perf_ts ON badges.perf(ts)",
        """CREATE TABLE IF NOT EXISTS badges.streak(
             htype TEXT, holder TEXT, cur_ok INTEGER, best_ok INTEGER, cur_fail INTEGER,
             comebacks INTEGER, pending INTEGER, max_comeback_fail INTEGER, PRIMARY KEY(htype, holder))""",
        """CREATE TABLE IF NOT EXISTS badges.health_hour(
             hour INTEGER, htype TEXT, holder TEXT, samples INTEGER DEFAULT 0,
             avail INTEGER DEFAULT 0, loaded INTEGER DEFAULT 0, loaded_temp_max DOUBLE PRECISION,
             loaded_temp_sum DOUBLE PRECISION DEFAULT 0, loaded_temp_n INTEGER DEFAULT 0,
             temp_max DOUBLE PRECISION, temp_n INTEGER DEFAULT 0, PRIMARY KEY(hour, htype, holder))""",
        """CREATE TABLE IF NOT EXISTS badges.tests(
             htype TEXT, holder TEXT, passed INTEGER DEFAULT 0, total INTEGER DEFAULT 0,
             best_tok_s DOUBLE PRECISION, PRIMARY KEY(htype, holder))""",
        """CREATE TABLE IF NOT EXISTS badges.awards(
             badge TEXT, htype TEXT, holder TEXT, earned_at DOUBLE PRECISION, evidence TEXT,
             PRIMARY KEY(badge, htype, holder))""",
        "CREATE INDEX IF NOT EXISTS awards_time ON badges.awards(earned_at)",
    ),
    "quality": (
        "CREATE TABLE IF NOT EXISTS quality.requests(id TEXT PRIMARY KEY, ts DOUBLE PRECISION NOT NULL, "
        "ts_iso TEXT NOT NULL, route TEXT, client_ip TEXT, user_agent TEXT, caller TEXT, "
        "client_key TEXT, public INTEGER, priority TEXT, model_requested TEXT, model_served TEXT, "
        "host TEXT, pc TEXT, host_url TEXT, task_kind TEXT, stream INTEGER, n_messages INTEGER, "
        "image_count INTEGER, tools_offered INTEGER, format_requested TEXT, prompt_hash TEXT, "
        "system_text TEXT, prompt_text TEXT, prompt_chars INTEGER, output_text TEXT, output_hash TEXT, "
        "output_chars INTEGER, thinking_chars INTEGER, tool_calls TEXT, tool_call_count INTEGER, "
        "tokens_in INTEGER, tokens_out INTEGER, ttft_ms DOUBLE PRECISION, latency_ms DOUBLE PRECISION, "
        "tok_s DOUBLE PRECISION, finish_reason TEXT, status INTEGER, error TEXT, retried INTEGER, "
        "failover_from TEXT, requeued INTEGER, client_disconnect INTEGER, signals TEXT, "
        "auto_ok INTEGER, retried_by TEXT, feedback_score DOUBLE PRECISION, feedback_n INTEGER DEFAULT 0, "
        "judge_score DOUBLE PRECISION, judge_model TEXT, judge_note TEXT, judge_ts DOUBLE PRECISION)",
        "CREATE INDEX IF NOT EXISTS idx_q_ts ON quality.requests(ts)",
        "CREATE INDEX IF NOT EXISTS idx_q_model ON quality.requests(model_requested)",
        "CREATE INDEX IF NOT EXISTS idx_q_kind ON quality.requests(task_kind)",
        "CREATE INDEX IF NOT EXISTS idx_q_hash ON quality.requests(prompt_hash, client_key, ts)",
        """CREATE TABLE IF NOT EXISTS quality.feedback(
             id BIGSERIAL PRIMARY KEY, request_id TEXT NOT NULL, ts DOUBLE PRECISION NOT NULL,
             score DOUBLE PRECISION NOT NULL, raw_score DOUBLE PRECISION, scale TEXT, note TEXT,
             source TEXT, public INTEGER)""",
        "CREATE INDEX IF NOT EXISTS idx_fb_req ON quality.feedback(request_id)",
        "CREATE INDEX IF NOT EXISTS idx_fb_ts ON quality.feedback(ts)",
    ),
}

SEQUENCES = (
    ("events", "events"),
    ("events", "test_runs"),
    ("events", "inventory_snapshots"),
    ("events", "health_samples"),
    ("events", "telemetry_snapshots"),
    ("events", "pc_model_lists"),
    ("events", "flood_runs"),
    ("events", "flood_requests"),
    ("events", "gpu_pins"),
    ("events", "placement_decisions"),
    ("events", "placement_not_fits"),
    ("events", "placement_reservations"),
    ("events", "placement_usage"),
    ("quality", "feedback"),
)

SOURCE_TABLES = {
    "events": EVENT_SMALL_TABLES + EVENT_HEAVY_TABLES,
    "badges": BADGE_TABLES,
    "quality": QUALITY_TABLES,
}


def _qi(name: str) -> str:
    return '"%s"' % name.replace('"', '""')


def _connect(db: str):
    kwargs = dict(fleet_db._connect_kwargs())
    if "conninfo" in kwargs:
        kwargs["conninfo"] = make_conninfo(kwargs["conninfo"], dbname=db)
    else:
        kwargs["dbname"] = db
    kwargs["application_name"] = "ai-fleet-copy-sqlite"
    return psycopg.connect(**kwargs, autocommit=False)


def _sqlite(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect("file:%s?mode=ro" % path, uri=True)
    conn.text_factory = str
    return conn


def _has_table(conn: sqlite3.Connection, table: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone() is not None


def _source_columns(conn: sqlite3.Connection, table: str) -> list[str]:
    return [row[1] for row in conn.execute("PRAGMA table_info(%s)" % _qi(table))]


def _target_columns(pg, schema: str, table: str) -> list[str]:
    with pg.cursor() as cur:
        cur.execute("SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema=%s AND table_name=%s ORDER BY ordinal_position", (schema, table))
        return [r[0] for r in cur.fetchall()]


def _copy_cell(value) -> str:
    if value is None:
        return "\\N"
    if isinstance(value, (bytes, bytearray, memoryview)):
        return "\\\\x" + bytes(value).hex()
    return (str(value).replace("\\", "\\\\").replace("\t", "\\t")
            .replace("\n", "\\n").replace("\r", "\\r"))


def copy_table(pg, source: sqlite3.Connection, schema: str, table: str, chunk: int = 10000) -> int:
    """Stream one SQLite table into PostgreSQL with ``COPY`` in bounded chunks."""
    if not _has_table(source, table):
        return 0
    src_cols = _source_columns(source, table)
    dst_cols = _target_columns(pg, schema, table)
    dst_set = set(dst_cols)
    missing = [c for c in src_cols if c not in dst_set]
    if missing:
        raise RuntimeError(f"Unmapped columns in {schema}.{table}: {missing}")
    columns = [c for c in src_cols if c in dst_set]
    if not columns:
        return 0
    select = "SELECT %s FROM %s" % (", ".join(_qi(c) for c in columns), _qi(table))
    cur = source.execute(select)
    copy_sql = "COPY %s.%s (%s) FROM STDIN" % (
        _qi(schema), _qi(table), ", ".join(_qi(c) for c in columns))
    total = 0
    with pg.cursor() as pcur:
        with pcur.copy(copy_sql) as copy:
            while True:
                rows = cur.fetchmany(chunk)
                if not rows:
                    break
                buf = []
                for row in rows:
                    buf.append("\t".join(_copy_cell(v) for v in row))
                copy.write("\n".join(buf) + "\n")
                total += len(rows)
    pg.commit()
    return total


def create_schemas(pg) -> None:
    with pg.cursor() as cur:
        for schema in SCHEMAS:
            cur.execute("CREATE SCHEMA IF NOT EXISTS %s" % _qi(schema))
        for schema, statements in TABLE_DDL.items():
            for stmt in statements:
                cur.execute(stmt)
    pg.commit()


def truncate_tables(pg, selected: list[tuple[str, str]]) -> None:
    with pg.cursor() as cur:
        for schema, table in selected:
            cur.execute("TRUNCATE TABLE %s.%s RESTART IDENTITY CASCADE" % (_qi(schema), _qi(table)))
    pg.commit()


def sync_sequences(pg) -> None:
    with pg.cursor() as cur:
        for schema, table in SEQUENCES:
            cur.execute("SELECT pg_get_serial_sequence(%s, 'id')", ("%s.%s" % (schema, table),))
            seq = cur.fetchone()[0]
            if not seq:
                continue
            cur.execute("SELECT MAX(id) FROM %s.%s" % (_qi(schema), _qi(table)))
            maximum = cur.fetchone()[0]
            if maximum is None:
                cur.execute("SELECT setval(%s, 1, false)", (seq,))
            else:
                cur.execute("SELECT setval(%s, %s, true)", (seq, maximum))
    pg.commit()


def verify(pg, sources: dict[str, str], selected: list[tuple[str, str]]) -> list[tuple[str, int, int]]:
    bad = []
    sqlite_conns = {schema: _sqlite(path) for schema, path in sources.items() if os.path.exists(path)}
    try:
        with pg.cursor() as cur:
            for schema, table in selected:
                src = sqlite_conns.get(schema)
                expected = 0
                if src is not None and _has_table(src, table):
                    expected = src.execute("SELECT COUNT(*) FROM %s" % _qi(table)).fetchone()[0]
                cur.execute("SELECT COUNT(*) FROM %s.%s" % (_qi(schema), _qi(table)))
                actual = cur.fetchone()[0]
                if expected != actual:
                    bad.append((f"{schema}.{table}", expected, actual))
    finally:
        for conn in sqlite_conns.values():
            conn.close()
    return bad


def selection(only: str) -> list[tuple[str, str]]:
    tables: list[tuple[str, str]] = []
    # Copy badges before events so a live run never advances the badge cursor past events.
    if only in ("all", "badges", "fast"):
        tables.extend(("badges", t) for t in BADGE_TABLES)
    if only in ("all", "quality", "fast"):
        tables.extend(("quality", t) for t in QUALITY_TABLES)
    if only in ("all", "events", "fast", "heavy"):
        if only in ("all", "events", "fast"):
            tables.extend(("events", t) for t in EVENT_SMALL_TABLES)
        if only in ("all", "events", "heavy"):
            tables.extend(("events", t) for t in EVENT_HEAVY_TABLES)
    return tables


def _source_tables(conn: sqlite3.Connection) -> list[str]:
    return [r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
    )]


def copy_database(db: str, events_db: str, badges_db: str, quality_db: str,
                  only: str = "all", truncate: bool = False, do_verify: bool = False,
                  allow_truncate_live: bool = False) -> dict:
    if truncate and not allow_truncate_live and fleet_db.postgres_enabled():
        raise RuntimeError(
            "Refusing to --truncate while FLEET_DB_BACKEND=postgres is active; "
            "stop the service and unset FLEET_DB_BACKEND or pass --allow-truncate-live."
        )
    selected = selection(only)
    sources = {
        "events": os.path.abspath(os.path.expanduser(events_db)),
        "badges": os.path.abspath(os.path.expanduser(badges_db)),
        "quality": os.path.abspath(os.path.expanduser(quality_db)),
    }
    selected_schemas = {sc for sc, _ in selected}
    conns = {schema: _sqlite(path) for schema, path in sources.items() if os.path.exists(path)}
    try:
        for schema in selected_schemas:
            src = conns.get(schema)
            if src is None:
                continue
            known = set(SOURCE_TABLES[schema])
            unknown = [t for t in _source_tables(src) if t not in known]
            if unknown:
                raise RuntimeError(f"Unmapped SQLite tables in {schema}: {unknown}")
        pg = _connect(db)
        copied: dict[str, int] = {}
        try:
            create_schemas(pg)
            if truncate:
                truncate_tables(pg, selected)
            for schema, table in selected:
                src = conns.get(schema)
                if src is None:
                    copied[f"{schema}.{table}"] = 0
                    continue
                n = copy_table(pg, src, schema, table)
                copied[f"{schema}.{table}"] = n
            sync_sequences(pg)
            mismatches = verify(pg, sources, selected) if do_verify else []
            return {"copied": copied, "mismatches": mismatches}
        finally:
            pg.close()
    finally:
        for conn in conns.values():
            conn.close()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Copy fleet SQLite stores into PostgreSQL")
    ap.add_argument("--db", default="fleet_lb", help="target database (default: fleet_lb)")
    ap.add_argument("--events-db", default=DEFAULT_EVENTS)
    ap.add_argument("--badges-db", default=DEFAULT_BADGES)
    ap.add_argument("--quality-db", default=DEFAULT_QUALITY)
    ap.add_argument("--only", choices=("all", "events", "badges", "quality", "fast", "heavy"), default="all")
    ap.add_argument("--truncate", action="store_true", help="truncate the selected tables first")
    ap.add_argument("--allow-truncate-live", action="store_true",
                    help="allow --truncate even when FLEET_DB_BACKEND=postgres is set in the environment")
    ap.add_argument("--verify", action="store_true", help="compare source and target row counts")
    args = ap.parse_args(argv)

    result = copy_database(args.db, args.events_db, args.badges_db, args.quality_db,
                           only=args.only, truncate=args.truncate, do_verify=args.verify,
                           allow_truncate_live=args.allow_truncate_live)
    for name, n in result["copied"].items():
        print("%-32s %d rows" % (name, n))
    if args.verify:
        if result["mismatches"]:
            for name, expected, actual in result["mismatches"]:
                print("MISMATCH %-28s sqlite=%d postgres=%d" % (name, expected, actual), file=sys.stderr)
            return 1
        print("row counts match")
    return 0


if __name__ == "__main__":
    sys.exit(main())
