"""Persistent NAS model job state and safe copy validation."""
from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
import uuid

SCHEMA = """
CREATE TABLE IF NOT EXISTS nas_jobs(
 id TEXT PRIMARY KEY, kind TEXT NOT NULL, target TEXT, models_json TEXT,
 state TEXT NOT NULL, progress REAL NOT NULL DEFAULT 0, error TEXT,
 result_json TEXT, created_at REAL NOT NULL, updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS nas_jobs_updated ON nas_jobs(updated_at);
CREATE TABLE IF NOT EXISTS nas_job_logs(
 id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT NOT NULL, ts REAL NOT NULL, line TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS nas_job_logs_job_id_id ON nas_job_logs(job_id, id);
"""
TRANSITIONS = {"queued": {"running", "failed"}, "running": {"done", "failed"}, "done": set(), "failed": set()}
ACTIVE_STATES = ("queued", "running")
TARGET_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,62}(?::g(?:0|[1-9][0-9]{0,2}))?$")
IP_RE = re.compile(r"^(?:[0-9]{1,3}\.){3}[0-9]{1,3}(?::g[0-9]+)?$")
ANSI_CSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
ANSI_OSC_RE = re.compile(r"\x1b\][^\x07]*(?:\x07|\x1b\\)")
TERMINAL_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def scrub_text(value, limit=500):
    """Remove common credential forms before text reaches storage or an API."""
    text = str(value or "")
    # Ollama renders a terminal dashboard with ANSI control sequences and
    # carriage-return redraws. Persist the useful text instead of storing that
    # noise in the job database and sending it back to the browser forever.
    text = ANSI_OSC_RE.sub("", text)
    text = re.sub(r"\x1b\[(?:[0-9;]*)?[AGHF]", "\n", text)
    text = ANSI_CSI_RE.sub("", text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = TERMINAL_CONTROL_RE.sub("", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    text = re.sub(r"(?i)\b[A-Za-z0-9._-]+:[^@\s]+@", "[hidden]@", text)
    text = re.sub(r"(?i)\b(bearer\s+)[A-Za-z0-9._~+/=-]+", r"\1[hidden]", text)
    text = re.sub(
        r"(?i)\b(password|passwd|token|access_token|refresh_token|api[_-]?key|secret|authorization)"
        r"(\s*[:=]\s*)(?:\"[^\"]*\"|'[^']*'|[^\s,;&]+)",
        r"\1\2[hidden]", text,
    )
    return text[:limit]


def scrub_value(value):
    if isinstance(value, str):
        return scrub_text(value)
    if isinstance(value, list):
        return [scrub_value(item) for item in value]
    if isinstance(value, tuple):
        return [scrub_value(item) for item in value]
    if isinstance(value, dict):
        return {scrub_text(key) if isinstance(key, str) else key: scrub_value(item) for key, item in value.items()}
    return value


def validate_model_ref(ref):
    """Validate the conservative Ollama/OCI reference subset accepted by this UI."""
    if not isinstance(ref, str) or not 1 <= len(ref) <= 255:
        raise ValueError("invalid model reference")
    component = r"[A-Za-z0-9](?:[A-Za-z0-9._-]{0,126}[A-Za-z0-9])?"
    if not re.fullmatch(rf"{component}(?:/{component})*(?::{component})?", ref):
        raise ValueError(f"invalid model reference: {ref!r}")
    return ref


def _connect(db):
    c = sqlite3.connect(str(db), check_same_thread=False)
    c.row_factory = sqlite3.Row
    return c


def init(db):
    with _connect(db) as c:
        c.executescript(SCHEMA)


def validate_target(target, known_targets):
    target = str(target or "").strip()
    if not TARGET_RE.fullmatch(target) or IP_RE.fullmatch(target):
        raise ValueError("target format is forbidden")
    if target not in known_targets:
        raise ValueError("unknown target")
    meta = known_targets[target]
    if meta.get("kind") == "medianet_pc":
        raise ValueError("Medianet PCs use shared model profiles and cannot be NAS push targets")
    return meta


class ActiveJobExists(RuntimeError):
    def __init__(self, job):
        super().__init__(f"active {job.get('kind') or 'job'} already exists")
        self.job = job


class Jobs:
    def __init__(self, db, events=None, runner=None):
        self.db, self.events, self.runner = str(db), events, runner
        self.lock = threading.RLock()
        init(self.db)

    def _log(self, job, detail):
        if self.events:
            self.events.log("nas_job", path="/gpu/settings/nas", model=None,
                            why=scrub_text(f"{job['id']} {job['state']}: {detail}"))

    def append_log(self, jid, line):
        """Append a scrubbed log line for a job. Never prunes rows."""
        now = time.time()
        clean = scrub_text(line, limit=2000)
        with _connect(self.db) as c:
            c.execute("INSERT INTO nas_job_logs(job_id, ts, line) VALUES(?,?,?)", (jid, now, clean))
            c.execute("UPDATE nas_jobs SET updated_at=? WHERE id=?", (now, jid))
        return {"job_id": jid, "ts": now, "line": clean}

    def get_logs(self, jid, limit=50):
        """Return the last N real log lines as [{"ts": float, "line": str}]."""
        n = max(0, int(limit))
        with _connect(self.db) as c:
            rows = c.execute(
                "SELECT ts, line FROM nas_job_logs WHERE job_id=? ORDER BY id DESC LIMIT ?",
                (jid, n),
            ).fetchall()
        out = [{"ts": float(r["ts"]), "line": r["line"]} for r in rows]
        out.reverse()
        return out

    def active(self, kind=None):
        """Return queued/running jobs, newest first."""
        with self.lock:
            with _connect(self.db) as c:
                if kind is None:
                    rows = c.execute(
                        "SELECT * FROM nas_jobs WHERE state IN ('queued','running') ORDER BY created_at DESC"
                    ).fetchall()
                else:
                    rows = c.execute(
                        "SELECT * FROM nas_jobs WHERE state IN ('queued','running') AND kind=? ORDER BY created_at DESC",
                        (kind,),
                    ).fetchall()
            return [_view(r, log_tail=self.get_logs(r["id"], limit=10)) for r in rows]

    def create_unique(self, kind, target=None, models=None, runner=None):
        """Create a job unless the same kind is already queued/running."""
        with self.lock:
            active = self.active(kind)
            if active:
                raise ActiveJobExists(active[0])
            return self.create(kind, target, models, runner)

    def fail_interrupted(self, reason="service restarted before the job reached a terminal state"):
        """Fail old active rows once their owning server process has gone away."""
        changed = []
        with self.lock:
            rows = self.active()
            for job in rows:
                now = time.time()
                clean = scrub_text(reason)
                with _connect(self.db) as c:
                    c.execute(
                        "UPDATE nas_jobs SET state='failed', error=?, updated_at=? WHERE id=? AND state IN ('queued','running')",
                        (clean, now, job["id"]),
                    )
                updated = self.get(job["id"])
                self._log(updated, clean)
                self.append_log(job["id"], f"failed: {clean}")
                changed.append(job["id"])
        return changed

    def create(self, kind, target=None, models=None, runner=None):
        now, jid = time.time(), uuid.uuid4().hex
        with _connect(self.db) as c:
            c.execute("INSERT INTO nas_jobs VALUES(?,?,?,?,?,?,?,?,?,?)",
                      (jid, kind, target, json.dumps(models or []), "queued", 0.0, None, None, now, now))
        job = self.get(jid)
        self._log(job, "queued")
        run = runner or self.runner
        if run:
            threading.Thread(target=self._run, args=(jid, run), daemon=True, name=f"nas-job-{jid[:8]}").start()
        return job

    def transition(self, jid, state, progress=None, error=None, result=None):
        with self.lock:
            old = self.get(jid)
            if state not in TRANSITIONS.get(old["state"], set()):
                raise ValueError(f"invalid transition {old['state']} -> {state}")
            p = old["progress"] if progress is None else max(0.0, min(100.0, float(progress)))
            if state == "done":
                p = 100.0
            error = scrub_text(error) if error is not None else None
            result = scrub_value(result)
            with _connect(self.db) as c:
                c.execute("UPDATE nas_jobs SET state=?,progress=?,error=?,result_json=?,updated_at=? WHERE id=?",
                          (state, p, error, json.dumps(result) if result is not None else None, time.time(), jid))
            job = self.get(jid)
            self._log(job, error or state)
            return job

    def progress(self, jid, percent):
        old = self.get(jid)
        if old["state"] != "running":
            raise ValueError("progress requires a running job")
        with _connect(self.db) as c:
            c.execute("UPDATE nas_jobs SET progress=?,updated_at=? WHERE id=?",
                      (max(0.0, min(99.9, float(percent))), time.time(), jid))

    def _run(self, jid, runner):
        try:
            self.transition(jid, "running", 0)
            result = runner(self.get(jid), lambda p: self.progress(jid, p))
            self.transition(jid, "done", result=result or {})
        except Exception as e:  # noqa: BLE001
            try:
                self.transition(jid, "failed", error=f"{type(e).__name__}: {e}")
            except ValueError:
                pass

    def get(self, jid):
        with _connect(self.db) as c:
            r = c.execute("SELECT * FROM nas_jobs WHERE id=?", (jid,)).fetchone()
        if not r:
            raise KeyError(jid)
        return _view(r, log_tail=self.get_logs(jid, limit=30))

    def list(self):
        with _connect(self.db) as c:
            rows = c.execute("SELECT * FROM nas_jobs ORDER BY created_at DESC").fetchall()
        return [_view(r, log_tail=self.get_logs(r["id"], limit=10)) for r in rows]


def _view(row, log_tail=None):
    d = dict(row)
    d["error"] = scrub_text(d["error"]) if d.get("error") else d.get("error")
    d["models"] = json.loads(d.pop("models_json") or "[]")
    d["result"] = scrub_value(json.loads(d.pop("result_json"))) if d.get("result_json") else None
    d.pop("result_json", None)
    now = time.time()
    state = d.get("state")
    created = float(d.get("created_at") or now)
    updated = float(d.get("updated_at") or created)
    elapsed = (now - created) if state in ("queued", "running") else max(0.0, updated - created)
    d["elapsed_s"] = round(float(elapsed), 1)
    progress = float(d.get("progress") or 0.0)
    # Only real reported numbers: > 0 when reported, or done (complete). Never fabricate.
    d["progress_reported"] = bool(state == "done" or progress > 0.0)
    d["log_tail"] = list(log_tail or [])
    return d


def validate_copy_plan(plan, free_bytes):
    """Refuse unsafe plans before a byte is copied; never performs a delete."""
    for p in plan:
        if p.get("digest_mismatch"):
            raise ValueError("existing blob digest mismatch; refusing overwrite")
    try:
        free = int(free_bytes)
    except (TypeError, ValueError):
        raise ValueError("cannot determine free space on target; refusing copy")
    if isinstance(free_bytes, bool) or free < 0:
        raise ValueError("cannot determine free space on target; refusing copy")
    missing = sum(int(s) for p in plan for _, s in p.get("missing", []))
    if missing * 1.05 > free:
        raise ValueError("insufficient target disk space (missing blobs plus 5% margin)")
    return missing
