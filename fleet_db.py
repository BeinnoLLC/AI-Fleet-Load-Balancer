"""Database selection and a small SQLite-compatible PostgreSQL adapter.

SQLite remains the default.  Set ``FLEET_DB_BACKEND=postgres`` or
``FLEET_DATABASE_URL`` to use PostgreSQL.  The three logical stores map to the
``events``, ``badges`` and ``quality`` schemas in one database.

PostgreSQL passwords are never stored here.  ``FLEET_DATABASE_URL`` may carry
its own credentials; otherwise libpq's ``PGPASSWORD`` is honored.  A password
file can be selected with ``FLEET_PG_PASSWORD_FILE`` and defaults to
``~/.config/openjev-fleet/postgres_password``.
"""
from __future__ import annotations

import math
import os
import re
import sqlite3
import threading
from decimal import Decimal
from pathlib import Path
from typing import Any, Iterable, Optional, Sequence

try:
    import psycopg
    from psycopg import errors as _pg_errors
except Exception:  # pragma: no cover - SQLite-only installs do not need psycopg
    psycopg = None
    _pg_errors = None


STORE_SCHEMAS = {"events": "events", "badges": "badges", "quality": "quality"}
DB_ERRORS = (sqlite3.Error,) + ((psycopg.Error,) if psycopg is not None else ())


def _file_config() -> dict[str, str]:
    """Read optional ~/.config/openjev-fleet/postgres.env for systemd units without ~/.env."""
    if os.environ.get("PYTEST_CURRENT_TEST") and not os.environ.get("FLEET_PG_CONFIG_FILE"):
        return {}
    path = os.environ.get("FLEET_PG_CONFIG_FILE") or "~/.config/openjev-fleet/postgres.env"
    cfg: dict[str, str] = {}
    try:
        for line in Path(path).expanduser().read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            cfg[k.strip()] = v.strip()
    except OSError:
        return {}
    return cfg


def _cfg(key: str, default: str = "") -> str:
    val = os.environ.get(key)
    if val is not None:
        return val
    return _file_config().get(key, default)


def postgres_enabled() -> bool:
    """True when the opt-in PostgreSQL backend is selected."""
    backend = _cfg("FLEET_DB_BACKEND", "").strip().lower()
    if backend in ("sqlite", "sqlite3", "off", "0", "false"):
        return False
    return backend == "postgres" or bool(_cfg("FLEET_DATABASE_URL", "").strip())


def _password() -> Optional[str]:
    path = _cfg("FLEET_PG_PASSWORD_FILE") or "~/.config/openjev-fleet/postgres_password"
    try:
        value = Path(path).expanduser().read_text().strip()
    except OSError:
        return None
    return value or None


def _connect_kwargs() -> dict:
    url = _cfg("FLEET_DATABASE_URL", "").strip()
    if url:
        kw: dict[str, Any] = {"conninfo": url}
    else:
        kw = {
            "host": _cfg("FLEET_PG_HOST", "127.0.0.1"),
            "port": int(_cfg("FLEET_PG_PORT", "5432")),
            "user": _cfg("FLEET_PG_USER", "app_fleet_lb"),
            "dbname": _cfg("FLEET_PG_DATABASE", "fleet_lb"),
        }
    password = _password()
    if password:
        kw["password"] = password
    return kw


def connect(store_kind: str, path: str, readonly: bool = False, timeout: float = 5.0,
            check_same_thread: bool = True):
    """Open a logical store, using SQLite unless PostgreSQL is enabled."""
    if store_kind not in STORE_SCHEMAS:
        raise ValueError("unknown fleet store kind: %s" % store_kind)
    if not postgres_enabled():
        if readonly:
            return sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=timeout,
                                   check_same_thread=check_same_thread)
        return sqlite3.connect(path, timeout=timeout, check_same_thread=check_same_thread)
    if psycopg is None:
        raise RuntimeError("PostgreSQL backend selected but psycopg is not installed")
    return PGConnection(_connect_kwargs(), STORE_SCHEMAS[store_kind], readonly,
                        connect_timeout=max(0.1, float(timeout)))


class Row:
    """A ``sqlite3.Row``-compatible immutable row."""

    __slots__ = ("_keys", "_values", "_index")

    def __init__(self, keys: Sequence[str], values: Sequence[Any]):
        self._keys = tuple(str(k) for k in keys)
        self._values = tuple(_normalise_value(v) for v in values)
        self._index = {k: i for i, k in enumerate(self._keys)}

    def keys(self) -> list[str]:
        return list(self._keys)

    def __len__(self) -> int:
        return len(self._values)

    def __iter__(self):
        return iter(self._values)

    def __getitem__(self, key):
        if isinstance(key, (int, slice)):
            return self._values[key]
        try:
            return self._values[self._index[key]]
        except KeyError:
            raise IndexError("no such column: %s" % key) from None

    def __contains__(self, key) -> bool:
        return key in self._index

    def __eq__(self, other) -> bool:
        if isinstance(other, Row):
            return self._keys == other._keys and self._values == other._values
        if isinstance(other, (tuple, list)):
            return self._values == tuple(other)
        return NotImplemented

    def __repr__(self) -> str:
        return "<Row %r>" % (dict(zip(self._keys, self._values)),)


def _normalise_value(value):
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, Decimal):
        return float(value)
    return value


_NAMES = ("json_extract_num", "json_extract", "json_valid", "ifnull", "instr", "max", "round", "sum")


def _skip_quoted(sql: str, i: int, end: int) -> Optional[int]:
    """Return the index after a quoted string/comment, or None when not one."""
    ch = sql[i]
    if ch in ("'", '"'):
        q = ch
        i += 1
        while i < end:
            if sql[i] == q:
                if i + 1 < end and sql[i + 1] == q:
                    i += 2
                    continue
                return i + 1
            if sql[i] == "\\" and q == "'" and i + 1 < end:
                i += 2
                continue
            i += 1
        return end
    if sql.startswith("--", i):
        j = sql.find("\n", i + 2, end)
        return end if j < 0 else j + 1
    if sql.startswith("/*", i):
        j = sql.find("*/", i + 2, end)
        return end if j < 0 else j + 2
    return None


def _matching_paren(sql: str, open_at: int) -> int:
    depth = 0
    i, end = open_at, len(sql)
    while i < end:
        skipped = _skip_quoted(sql, i, end)
        if skipped is not None:
            i = skipped
            continue
        if sql[i] == "(":
            depth += 1
        elif sql[i] == ")":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def _split_args(text: str) -> list[str]:
    out, start, depth, i = [], 0, 0, 0
    while i < len(text):
        skipped = _skip_quoted(text, i, len(text))
        if skipped is not None:
            i = skipped
            continue
        ch = text[i]
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif ch == "," and depth == 0:
            out.append(text[start:i].strip())
            start = i + 1
        i += 1
    out.append(text[start:].strip())
    return out


def _json_extract(expr: str, path: str, numeric: bool = False) -> str:
    path = path.strip()
    if len(path) >= 2 and path[0] == path[-1] and path[0] in ("'", '"'):
        path = path[1:-1]
    if path.startswith("$."):
        path = path[2:]
    keys = "{" + ",".join(path.split(".")) + "}"
    j = "((%s)::text)::jsonb" % expr
    value = "%s #>> '%s'" % (j, keys.replace("'", "''"))
    kind = "jsonb_typeof(%s #> '%s')" % (j, keys.replace("'", "''"))
    if not numeric:
        return "CASE WHEN pg_input_is_valid((%s)::text, 'jsonb') THEN %s ELSE NULL END" % (expr, value)
    number = (r"CASE WHEN %s ~ '^[+-]?(?:[0-9]+(?:\\.[0-9]*)?|\\.[0-9]+)(?:[eE][+-]?[0-9]+)?$' "
              r"THEN (%s)::numeric ELSE NULL END" % (value, value))
    return ("CASE WHEN pg_input_is_valid((%s)::text, 'jsonb') THEN "
            "CASE %s WHEN 'string' THEN %s WHEN 'number' THEN (%s)::numeric "
            "WHEN 'boolean' THEN CASE WHEN %s = 'true' THEN 1 ELSE 0 END ELSE NULL END END"
            % (expr, kind, number, value, value))


def _rewrite_functions(sql: str) -> str:
    """Rewrite the handful of SQLite scalar/aggregate forms the stores use."""
    pattern = re.compile(r"\b(" + "|".join(_NAMES) + r")\s*\(", re.I)
    pos = 0
    while True:
        m = pattern.search(sql, pos)
        if not m:
            return sql
        name = m.group(1).lower()
        open_at = sql.find("(", m.start())
        close_at = _matching_paren(sql, open_at)
        if close_at < 0:
            return sql
        inner = _rewrite_functions(sql[open_at + 1:close_at])
        args = _split_args(inner)
        replacement = None
        if name in ("json_extract", "json_extract_num") and len(args) == 2:
            replacement = _json_extract(args[0], args[1], numeric=(name == "json_extract_num"))
        elif name == "json_valid" and len(args) == 1:
            replacement = "pg_input_is_valid((%s)::text, 'jsonb')" % args[0]
        elif name == "ifnull" and len(args) == 2:
            replacement = "COALESCE(%s, %s)" % tuple(args)
        elif name == "instr" and len(args) == 2:
            replacement = "strpos(%s, %s)" % tuple(args)
        elif name == "max" and len(args) == 2:
            replacement = "GREATEST(%s, %s)" % tuple(args)
        elif name == "round" and len(args) == 2:
            replacement = "ROUND((%s)::numeric, %s)" % tuple(args)
        elif name == "sum" and len(args) == 1:
            expr = args[0]
            if (not re.match(r"\s*CASE\b", expr, re.I)
                    and re.search(r"(?:>=|<=|<>|!=|(?<![<>=!])=(?!=)|(?<!<)>|<(?!=)|\bIS\b|\bAND\b|\bOR\b|\bNOT\b)",
                                  expr, re.I)):
                replacement = "SUM(CASE WHEN %s THEN 1 ELSE 0 END)" % expr
        if replacement is None:
            pos = close_at + 1
            continue
        sql = sql[:m.start()] + replacement + sql[close_at + 1:]
        pos = m.start() + len(replacement)


def _translate_placeholders(sql: str) -> str:
    out, i, end = [], 0, len(sql)
    while i < end:
        skipped = _skip_quoted(sql, i, end)
        if skipped is not None:
            out.append(sql[i:skipped].replace("%", "%%"))
            i = skipped
            continue
        ch = sql[i]
        if ch == "?":
            out.append("%s")
        elif ch == "%":
            out.append("%%")
        else:
            out.append(ch)
        i += 1
    return "".join(out)


_TABLE_IN_CREATE = re.compile(r"^\s*CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?([\w.\"]+)", re.I)
_TABLE_IN_INSERT = re.compile(r"^\s*INSERT\s+INTO\s+([\w.\"]+)", re.I)


def _bare_table(name: str) -> str:
    return name.strip().strip('"').split(".")[-1].strip('"')


def _qualified(schema: str, name: str) -> str:
    return '"%s"."%s"' % (schema.replace('"', '""'), name.replace('"', '""'))


def translate_sql(sql: str) -> str:
    """Translate SQLite SQL into the PostgreSQL subset used by fleet stores."""
    body = sql.strip()
    if not body:
        return body
    if re.match(r"^BEGIN\s+IMMEDIATE\b", body, re.I):
        return ""
    body = re.sub(r"\bINTEGER\s+PRIMARY\s+KEY\s+AUTOINCREMENT\b", "BIGSERIAL PRIMARY KEY", body, flags=re.I)
    body = re.sub(r"\bINTEGER\s+PRIMARY\s+KEY\b", "BIGINT PRIMARY KEY", body, flags=re.I)
    body = re.sub(r"\bAUTOINCREMENT\b", "", body, flags=re.I)
    body = re.sub(r"\bREAL\b", "DOUBLE PRECISION", body, flags=re.I)
    body = re.sub(r"\bBLOB\b", "BYTEA", body, flags=re.I)
    body = re.sub(r"\bIFNULL\s*\(", "COALESCE(", body, flags=re.I)
    body = re.sub(r"\binstr\s*\(", "strpos(", body, flags=re.I)
    body = re.sub(r"json_extract(\s*\([^)]*\)\s*=\s*)(-?\d+(?:\.\d+)?|[A-Za-z_]\w*\.[A-Za-z_]\w*)",
                  r"json_extract_num\1\2", body, flags=re.I)
    body = re.sub(r"(COALESCE\(\s*)json_extract(\s*\([^)]*\)\s*,\s*-?\d+(?:\.\d+)?\s*\))",
                  r"\1json_extract_num\2", body, flags=re.I)
    body = body.replace("sqlite_master", "(SELECT table_name AS name FROM information_schema.tables "
                                        "WHERE table_schema=current_schema() AND table_type='BASE TABLE')")
    body = re.sub(r"(?<![\w.])\+(?=kind\b)", "", body, flags=re.I)
    body = _rewrite_functions(body)
    body = re.sub(r"CAST\(\s*\(([^()]+?)\)\s*/\s*(\d+)\s+AS\s+INTEGER\s*\)",
                  r"FLOOR((\1)::double precision / \2)::BIGINT", body, flags=re.I)
    body = re.sub(r"CAST\(\s*([^()]+?)\s*/\s*(\d+)\s+AS\s+INTEGER\s*\)",
                  r"FLOOR((\1)::double precision / \2)::BIGINT", body, flags=re.I)
    body = re.sub(r"\bLIKE\b", "ILIKE", body, flags=re.I)
    return _translate_placeholders(body)


class PGCursor:
    def __init__(self, conn: "PGConnection"):
        self.connection = conn
        self._cursor = None
        self._rows: list[Row] = []
        self._pos = 0
        self._lastrowid = None
        self._rowcount = -1
        self.arraysize = 1

    @property
    def lastrowid(self):
        return self._lastrowid

    @property
    def rowcount(self):
        return self._rowcount

    @property
    def description(self):
        return getattr(self._cursor, "description", None)

    def _ensure(self):
        if self._cursor is None or self._cursor.connection is not self.connection._conn:
            self._cursor = self.connection._conn.cursor()
        return self._cursor

    def execute(self, sql: str, params: Sequence[Any] = ()):
        return self._execute(sql, params, returning=True)

    def _execute(self, sql: str, params: Sequence[Any] = (), returning: bool = True):
        with self.connection._lock:
            self._rows, self._pos, self._lastrowid, self._rowcount = [], 0, None, -1
            text = sql.strip()
            pragma = re.match(r"^PRAGMA\s+table_info\s*\(\s*([^)]+?)\s*\)\s*;?\s*$", text, re.I)
            if pragma:
                self._rows = self.connection._pragma_table_info(_bare_table(pragma.group(1)))
                self._rowcount = len(self._rows)
                return self
            if re.match(r"^PRAGMA\b", text, re.I):
                self._rowcount = 0
                return self
            translated = translate_sql(text)
            if not translated:
                self._rowcount = 0
                return self
            if re.match(r"^INSERT\s+OR\s+REPLACE\s+INTO\b", translated, re.I):
                translated = self.connection._replace_sql(translated)
            if re.match(r"^INSERT\s+OR\s+IGNORE\s+INTO\b", translated, re.I):
                translated = self.connection._ignore_sql(translated)
            if re.search(r"\bDO\s+UPDATE\s+SET\b", translated, re.I):
                translated = _qualify_conflict_update(translated)
            if re.match(r"^INSERT\s+INTO\b", translated, re.I):
                if returning and not re.search(r"\bRETURNING\b", translated, re.I):
                    match = _TABLE_IN_INSERT.match(translated)
                    if match and self.connection._integer_id_default(_bare_table(match.group(1))):
                        translated = translated.rstrip().rstrip(";") + " RETURNING id"
            is_read = bool(re.match(r"^(?:SELECT|WITH|EXPLAIN|SHOW)\b", translated, re.I)) and not (re.match(r"^WITH\b", translated, re.I) and re.search(r"\b(?:INSERT|UPDATE|DELETE)\b", translated, re.I))
            is_write = not is_read
            for attempt in (0, 1):
                try:
                    if self.connection._conn.closed:
                        if self.connection._dirty:
                            raise psycopg.OperationalError("connection closed mid-transaction")
                        self.connection._reconnect()
                        self._cursor = None
                    cur = self._ensure()
                    if self.connection._dirty:
                        with self.connection._conn.transaction():
                            cur.execute(translated, tuple(params or ()))
                    else:
                        cur.execute(translated, tuple(params or ()))
                    if cur.description is not None:
                        keys = [d.name for d in cur.description]
                        raw = cur.fetchall()
                        self._rows = [Row(keys, vals) for vals in raw]
                        if (re.match(r"^INSERT\s+INTO\b", translated, re.I)
                                and re.search(r"\bRETURNING\s+id\s*$", translated, re.I)):
                            try:
                                pos = [k.lower() for k in keys].index("id")
                                self._lastrowid = raw[0][pos] if raw else None
                            except Exception:
                                self._lastrowid = None
                    self._rowcount = cur.rowcount
                    if is_write:
                        self.connection._dirty = True
                    elif not self.connection._dirty:
                        self.connection._safe_rollback()
                    create = _TABLE_IN_CREATE.match(translated)
                    if create and not self.connection.readonly:
                        self.connection._ensure_id_default(_bare_table(create.group(1)))
                    return self
                except (psycopg.OperationalError, psycopg.InterfaceError):
                    if attempt == 0 and not self.connection._dirty:
                        self._cursor = None
                        self.connection._reconnect()
                        continue
                    if not self.connection._dirty:
                        self.connection._safe_rollback()
                    raise
                except Exception:
                    if not self.connection._dirty:
                        self.connection._safe_rollback()
                    raise

    def executemany(self, sql: str, seq_of_params: Iterable[Sequence[Any]]):
        with self.connection._lock:
            translated = translate_sql(sql)
            if re.match(r"^INSERT\s+OR\s+REPLACE\s+INTO\b", translated, re.I):
                translated = self.connection._replace_sql(translated)
            if re.match(r"^INSERT\s+OR\s+IGNORE\s+INTO\b", translated, re.I):
                translated = self.connection._ignore_sql(translated)
            if re.search(r"\bDO\s+UPDATE\s+SET\b", translated, re.I):
                translated = _qualify_conflict_update(translated)
            rows_params = [tuple(p or ()) for p in seq_of_params]
            for attempt in (0, 1):
                try:
                    if self.connection._conn.closed:
                        if self.connection._dirty:
                            raise psycopg.OperationalError("connection closed mid-transaction")
                        self.connection._reconnect()
                        self._cursor = None
                    cur = self._ensure()
                    if self.connection._dirty:
                        with self.connection._conn.transaction():
                            cur.executemany(translated, rows_params)
                    else:
                        cur.executemany(translated, rows_params)
                    self._rowcount = cur.rowcount
                    self._lastrowid = None
                    self.connection._dirty = True
                    return self
                except (psycopg.OperationalError, psycopg.InterfaceError):
                    if attempt == 0 and not self.connection._dirty:
                        self._cursor = None
                        self.connection._reconnect()
                        continue
                    if not self.connection._dirty:
                        self.connection._safe_rollback()
                    raise
                except Exception:
                    if not self.connection._dirty:
                        self.connection._safe_rollback()
                    raise

    def _take(self, n: int) -> list[Row]:
        out = self._rows[self._pos:self._pos + n]
        self._pos += len(out)
        return out

    def fetchone(self):
        rows = self._take(1)
        return rows[0] if rows else None

    def fetchmany(self, size: Optional[int] = None):
        return self._take(self.arraysize if size is None else size)

    def fetchall(self):
        return self._take(len(self._rows) - self._pos)

    def __iter__(self):
        while True:
            row = self.fetchone()
            if row is None:
                return
            yield row

    def close(self):
        if self._cursor is not None:
            self._cursor.close()
            self._cursor = None


class PGConnection:
    """Thread-safe connection wrapper exposing the sqlite3 connection API used here."""

    def __init__(self, kwargs: dict, schema: str, readonly: bool, connect_timeout: float):
        self.schema = schema
        self.readonly = readonly
        self._lock = threading.RLock()
        self._dirty = False
        kw = dict(kwargs)
        kw["connect_timeout"] = max(1, int(math.ceil(connect_timeout)))
        kw["application_name"] = "ai-fleet-load-balancer"
        self._connect_kw = kw
        self.row_factory = None
        self._conn = self._open()

    def _open(self):
        conn = psycopg.connect(**self._connect_kw, autocommit=True)
        try:
            with conn.cursor() as c:
                c.execute("SET search_path TO %s, public" % self.schema)
                if self.readonly:
                    c.execute("SET default_transaction_read_only = on")
                else:
                    c.execute("CREATE SCHEMA IF NOT EXISTS %s" % self.schema)
            conn.autocommit = False
            return conn
        except Exception:
            conn.close()
            raise

    def _reconnect(self):
        try:
            self._conn.close()
        except Exception:
            pass
        self._dirty = False
        self._conn = self._open()

    def _safe_rollback(self):
        try:
            self._conn.rollback()
        except Exception:
            pass

    def cursor(self) -> PGCursor:
        return PGCursor(self)

    def execute(self, sql: str, params: Sequence[Any] = ()) -> PGCursor:
        return self.cursor().execute(sql, params)

    def executemany(self, sql: str, seq_of_params: Iterable[Sequence[Any]]) -> PGCursor:
        return self.cursor().executemany(sql, seq_of_params)

    def executescript(self, script: str):
        with self._lock:
            for stmt in _split_script(script):
                self.execute(stmt)
            self.commit()

    def commit(self):
        with self._lock:
            try:
                self._conn.commit()
            finally:
                self._dirty = False

    def rollback(self):
        with self._lock:
            try:
                if not self._conn.closed:
                    self._conn.rollback()
            finally:
                self._dirty = False

    def close(self):
        with self._lock:
            self._conn.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is None:
            self.commit()
        else:
            self.rollback()
        return False

    def _pragma_table_info(self, table: str) -> list[Row]:
        q = """
            SELECT c.ordinal_position - 1 AS cid, c.column_name AS name,
                   CASE c.data_type
                     WHEN 'bigint' THEN 'INTEGER' WHEN 'integer' THEN 'INTEGER'
                     WHEN 'smallint' THEN 'INTEGER' WHEN 'double precision' THEN 'REAL'
                     WHEN 'real' THEN 'REAL' WHEN 'numeric' THEN 'REAL'
                     WHEN 'character varying' THEN 'TEXT' WHEN 'text' THEN 'TEXT'
                     WHEN 'boolean' THEN 'INTEGER' WHEN 'bytea' THEN 'BLOB'
                     ELSE upper(c.data_type) END AS type,
                   CASE WHEN c.is_nullable = 'NO' THEN 1 ELSE 0 END AS notnull,
                   c.column_default AS dflt_value,
                   COALESCE(pk.ord, 0) AS pk
              FROM information_schema.columns c
              LEFT JOIN (
                    SELECT kcu.column_name, kcu.ordinal_position AS ord
                      FROM information_schema.table_constraints tc
                      JOIN information_schema.key_column_usage kcu
                        ON kcu.constraint_name = tc.constraint_name
                       AND kcu.constraint_schema = tc.constraint_schema
                     WHERE tc.constraint_type = 'PRIMARY KEY'
                       AND tc.table_schema = current_schema() AND tc.table_name = %s
              ) pk ON pk.column_name = c.column_name
             WHERE c.table_schema = current_schema() AND c.table_name = %s
             ORDER BY c.ordinal_position
        """
        try:
            with self._conn.cursor() as c:
                c.execute(q, (table, table))
                rows = [Row([d.name for d in c.description], vals) for vals in c.fetchall()]
            if not self._dirty:
                self._safe_rollback()
            return rows
        except Exception:
            self._safe_rollback()
            raise

    def _columns(self, table: str) -> list[tuple[str, bool]]:
        q = """
            SELECT c.column_name,
                   CASE WHEN c.data_type IN ('bigint','integer','smallint')
                         AND (c.is_identity = 'YES' OR c.column_default LIKE 'nextval(%%')
                        THEN true ELSE false END AS auto_int
              FROM information_schema.columns c
             WHERE c.table_schema = current_schema() AND c.table_name = %s
             ORDER BY c.ordinal_position
        """
        with self._conn.cursor() as c:
            c.execute(q, (table,))
            return [(r[0], bool(r[1])) for r in c.fetchall()]

    def _primary_key(self, table: str) -> list[str]:
        q = """
            SELECT kcu.column_name
              FROM information_schema.table_constraints tc
              JOIN information_schema.key_column_usage kcu
                ON kcu.constraint_name = tc.constraint_name
               AND kcu.constraint_schema = tc.constraint_schema
             WHERE tc.constraint_type = 'PRIMARY KEY'
               AND tc.table_schema = current_schema() AND tc.table_name = %s
             ORDER BY kcu.ordinal_position
        """
        with self._conn.cursor() as c:
            c.execute(q, (table,))
            return [r[0] for r in c.fetchall()]

    def _integer_id_default(self, table: str) -> bool:
        try:
            cols = dict(self._columns(table))
            return bool(cols.get("id"))
        except Exception:
            self._safe_rollback()
            return False

    def _ensure_id_default(self, table: str):
        """Give a plain ``BIGINT PRIMARY KEY`` table SQLite's rowid behaviour."""
        try:
            with self._conn.cursor() as c:
                c.execute("""
                    SELECT c.data_type, c.is_identity, c.column_default
                      FROM information_schema.columns c
                     WHERE c.table_schema=current_schema() AND c.table_name=%s AND c.column_name='id'
                """, (table,))
                row = c.fetchone()
                if not row or row[0] not in ("bigint", "integer", "smallint"):
                    return
                if row[1] == "YES" or row[2]:
                    return
                seq = _qualified(self.schema, table + "_id_seq")
                c.execute("CREATE SEQUENCE IF NOT EXISTS %s" % seq)
                c.execute("ALTER TABLE %s ALTER COLUMN id SET DEFAULT nextval('%s'::regclass)"
                          % (_qualified(self.schema, table), seq.replace("'", "''")))
                c.execute("ALTER SEQUENCE %s OWNED BY %s.id"
                          % (seq, _qualified(self.schema, table)))
            self._conn.commit()
        except Exception:
            self._safe_rollback()
            raise

    def _replace_sql(self, sql: str) -> str:
        m = re.match(r"^(\s*)INSERT\s+OR\s+REPLACE\s+INTO\s+([\w.\"]+)\s*(?:\(([^)]*)\))?\s+VALUES\b",
                     sql, re.I)
        if not m:
            return re.sub(r"^INSERT\s+OR\s+REPLACE\s+INTO\b", "INSERT INTO", sql, flags=re.I)
        indent, table, cols_text = m.group(1), _bare_table(m.group(2)), m.group(3)
        pk = self._primary_key(table)
        cols = [x.strip().strip('"') for x in cols_text.split(",")] if cols_text else [x for x, _ in self._columns(table)]
        update = [x for x in cols if x not in pk]
        if pk and update:
            conflict = "ON CONFLICT (%s) DO UPDATE SET %s" % (
                ", ".join('"%s"' % x for x in pk),
                ", ".join('"%s"=EXCLUDED."%s"' % (x, x) for x in update))
        else:
            conflict = "ON CONFLICT DO NOTHING"
        rest = sql[m.end():].rstrip().rstrip(";")
        return "%sINSERT INTO %s%s VALUES %s %s" % (
            indent, m.group(2), " (%s)" % cols_text if cols_text else "", rest, conflict)

    def _ignore_sql(self, sql: str) -> str:
        sql = re.sub(r"^INSERT\s+OR\s+IGNORE\s+INTO\b", "INSERT INTO", sql, flags=re.I)
        if re.search(r"\bON\s+CONFLICT\b", sql, re.I):
            return sql
        return sql.rstrip().rstrip(";") + " ON CONFLICT DO NOTHING"


def _split_script(script: str) -> list[str]:
    out, start, i, end = [], 0, 0, len(script)
    while i < end:
        skipped = _skip_quoted(script, i, end)
        if skipped is not None:
            i = skipped
            continue
        if script[i] == ";":
            stmt = script[start:i].strip()
            if stmt and not re.fullmatch(r"(?:--[^\n]*\s*|/\*.*?\*/\s*)*", stmt, re.S):
                out.append(stmt)
            start = i + 1
        i += 1
    tail = script[start:].strip()
    if tail and not re.fullmatch(r"(?:--[^\n]*\s*|/\*.*?\*/\s*)*", tail, re.S):
        out.append(tail)
    return out


def _map_unquoted(text: str, fn) -> str:
    """Apply ``fn`` to the parts of ``text`` outside SQL string/identifier quotes."""
    out, i, end, start = [], 0, len(text), 0
    while i < end:
        skipped = _skip_quoted(text, i, end)
        if skipped is None:
            i += 1
            continue
        if start < i:
            out.append(fn(text[start:i]))
        out.append(text[i:skipped])
        i = start = skipped
    if start < end:
        out.append(fn(text[start:]))
    return "".join(out)


def _qualify_conflict_update(sql: str) -> str:
    """Make ``INSERT ... ON CONFLICT ... DO UPDATE SET`` unambiguous on PostgreSQL.

    SQLite resolves bare column names in the UPDATE expression to the target
    row, while PostgreSQL rejects them when the same name also exists in
    ``excluded``.  Alias the target table and qualify references to columns
    assigned by the SET clause.
    """
    m = re.match(r"^(\s*INSERT\s+INTO\s+)([\w.\"]+)(.*?)(\bON\s+CONFLICT\b.*?\bDO\s+UPDATE\s+SET\s+)(.*)$",
                 sql, re.I | re.S)
    if not m:
        return sql
    prefix, table, middle, do_clause, set_body = m.groups()
    assignments = _split_args(set_body)
    names = []
    for item in assignments:
        lhs = item.split("=", 1)[0].strip().strip('"')
        if lhs:
            names.append(lhs.split(".")[-1].strip('"'))
    if not names:
        return sql
    pattern = re.compile(r"(?<![\w.\"])(%s)(?![\w\"])" % "|".join(re.escape(n) for n in names), re.I)
    rebuilt = []
    for item in assignments:
        if "=" not in item:
            rebuilt.append(item)
            continue
        lhs, rhs = item.split("=", 1)
        rhs = _map_unquoted(rhs, lambda part: pattern.sub(r"_fleet_target.\1", part))
        rebuilt.append(lhs + "=" + rhs)
    return "%s%s AS _fleet_target%s%s%s" % (
        prefix, table, middle, do_clause, ",".join(rebuilt))
