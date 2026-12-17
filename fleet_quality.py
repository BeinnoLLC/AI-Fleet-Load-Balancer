"""Prompt / answer quality tracking for the fleet front (quality.db, SQLite WAL).

One row per inference request (/api/chat, /api/generate, /v1/chat/completions, /v1/completions and,
optionally, the embedding routes) with who asked, which model and host served it, what was asked
(system + last user message, size-capped) and what came back, plus accuracy signals:

* automatic: error, client disconnect, empty output, truncation (finish_reason "length"), stream
  that never finished, invalid JSON when JSON / a JSON schema was requested, tool call required
  but missing, tool arguments that are not JSON or name an unknown tool, and an implicit retry
  (the same client sent the same conversation again within FLEET_QUALITY_RETRY_WINDOW_S);
* explicit: POST /fleet/feedback {request_id, score, scale?, note?}; every tracked response
  carries the id in the X-Fleet-Request-Id header;
* optional LLM judge: a sampled share (FLEET_QUALITY_JUDGE_SAMPLE, default 0 = off) is scored
  1-5 by FLEET_QUALITY_JUDGE_MODEL through the front at background priority.

Nothing here runs on the request path beyond appending response chunks to a list: the ASGI
middleware hands the raw request body and the captured chunks to one writer thread, which parses
them, scores the signals and writes the row. A full writer queue drops rows (counted), it never
blocks serving. Authorization headers and images are never stored (image COUNT only); requests
that came through Cloudflare store hashes only unless FLEET_QUALITY_STORE_PUBLIC_TEXT=1.

Settings (environment):
  FLEET_QUALITY_TRACK=1               master switch
  FLEET_QUALITY_DB                    default: ~/.local/state/openjev-fleet/quality.db (outside the synced repo)
  FLEET_QUALITY_STORE_TEXT=1          store prompt/answer text (0 = hashes and sizes only)
  FLEET_QUALITY_STORE_PUBLIC_TEXT=0   also store text for Cloudflare (public) clients
  FLEET_QUALITY_MAX_TEXT=8192         cap per stored text field (system, prompt, output), bytes
  FLEET_QUALITY_RETENTION_DAYS=30     rows older than this are pruned once a day
  FLEET_QUALITY_RETRY_WINDOW_S=120    implicit-retry window
  FLEET_QUALITY_EMBEDDINGS=1          also track /api/embed, /api/embeddings, /v1/embeddings (no text)
  FLEET_QUALITY_TRACK_HOPS=0          also track requests forwarded by a peer front (X-Fleet-Hop)
  FLEET_QUALITY_FEEDBACK_PUBLIC=0     accept /fleet/feedback from Cloudflare (public) clients
  FLEET_QUALITY_JUDGE_SAMPLE=0.0      share of successful text answers sent to the LLM judge
  FLEET_QUALITY_JUDGE_MODEL=qwen3:4b  judge model
  FLEET_QUALITY_JUDGE_URL=http://127.0.0.1:11434   front the judge calls (background priority)
"""
from __future__ import annotations

import hashlib
import json
import os
import queue
import random
import re
import sqlite3
import threading
import time
import urllib.request
import uuid
from datetime import datetime, timezone

import fleet_db

try:  # the route signatures below need Request resolvable at module level (postponed annotations)
    from fastapi import Request
except Exception:  # the site controller and CLI import this module without FastAPI
    Request = None

CHAT_PATHS = ("/api/chat", "/api/generate", "/v1/chat/completions", "/v1/completions")
EMBED_PATHS = ("/api/embed", "/api/embeddings", "/v1/embeddings")
REQUEST_ID_HEADER = "x-fleet-request-id"
SKIP_HEADER = "x-fleet-quality"          # "off": never tracked (the judge's own calls)
JUDGE_CLIENT = "fleet-quality-judge"
_CAPTURE_MAX = 4 * 1024 * 1024           # response bytes kept for parsing; beyond that the tail is not seen
_RID_RE = re.compile(r"^[0-9a-f]{32}$")

# Signals that make a request count as failed (auto_ok = 0).
FAIL_SIGNALS = ("error", "client_disconnect", "empty_output", "truncated", "incomplete", "invalid_json",
                "json_schema_mismatch", "tool_call_missing", "tool_args_invalid", "unknown_tool", "implicit_retry")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS requests (
    id TEXT PRIMARY KEY,               -- request id, also sent as X-Fleet-Request-Id
    ts REAL NOT NULL,                  -- epoch seconds, request start
    ts_iso TEXT NOT NULL,
    route TEXT,                        -- /api/chat, /v1/chat/completions, ...
    client_ip TEXT,                    -- LAN address; Cloudflare clients: 'cf:' + hash of their IP
    user_agent TEXT,
    caller TEXT,                       -- X-Fleet-Client / X-Hermes-Profile / X-Hermes-Route / hermes_route
    client_key TEXT,                   -- caller or ip|ua product (implicit-retry grouping)
    public INTEGER,                    -- 1 = came through Cloudflare
    priority TEXT,                     -- interactive | normal | background
    model_requested TEXT,
    model_served TEXT,                 -- model / variant the answer names
    host TEXT,                         -- fleet device id (server:raider, controller:medianet, ...)
    pc TEXT,                           -- cafe PC that served it, when a site named it
    host_url TEXT,
    task_kind TEXT,                    -- chat | code | tools | vision | json | embedding
    stream INTEGER,
    n_messages INTEGER,
    image_count INTEGER,
    tools_offered INTEGER,
    format_requested TEXT,             -- json | schema | NULL
    prompt_hash TEXT,                  -- sha256 of the whole conversation (text + image count), 32 hex
    system_text TEXT,                  -- capped (FLEET_QUALITY_MAX_TEXT); NULL when text is not stored
    prompt_text TEXT,                  -- last user message / prompt, capped
    prompt_chars INTEGER,              -- size of the whole conversation text
    output_text TEXT,                  -- capped
    output_hash TEXT,
    output_chars INTEGER,
    thinking_chars INTEGER,
    tool_calls TEXT,                   -- JSON list of called tool names
    tool_call_count INTEGER,
    tokens_in INTEGER,
    tokens_out INTEGER,
    ttft_ms REAL,                      -- first content (or first byte) after request start
    latency_ms REAL,
    tok_s REAL,
    finish_reason TEXT,
    status INTEGER,
    error TEXT,
    retried INTEGER,                   -- hosts that failed and were retried (front failover)
    failover_from TEXT,                -- JSON list of failed host urls
    requeued INTEGER,
    client_disconnect INTEGER,
    signals TEXT,                      -- JSON list of automatic signals
    auto_ok INTEGER,                   -- 1 = no failure signal
    retried_by TEXT,                   -- id of the request that re-sent this prompt (implicit retry)
    feedback_score REAL,               -- mean explicit feedback, normalised to -1..1
    feedback_n INTEGER DEFAULT 0,
    judge_score REAL,                  -- 1..5
    judge_model TEXT,
    judge_note TEXT,
    judge_ts REAL
);
CREATE INDEX IF NOT EXISTS idx_q_ts ON requests(ts);
CREATE INDEX IF NOT EXISTS idx_q_model ON requests(model_requested);
CREATE INDEX IF NOT EXISTS idx_q_kind ON requests(task_kind);
CREATE INDEX IF NOT EXISTS idx_q_hash ON requests(prompt_hash, client_key, ts);
CREATE TABLE IF NOT EXISTS feedback (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    request_id TEXT NOT NULL,
    ts REAL NOT NULL,
    score REAL NOT NULL,               -- normalised -1..1
    raw_score REAL,
    scale TEXT,                        -- '-1..1' | '1-5'
    note TEXT,
    source TEXT,                       -- caller / client address of the rater
    public INTEGER
);
CREATE INDEX IF NOT EXISTS idx_fb_req ON feedback(request_id);
CREATE INDEX IF NOT EXISTS idx_fb_ts ON feedback(ts);
"""

_COLS = ("id ts ts_iso route client_ip user_agent caller client_key public priority model_requested model_served "
         "host pc host_url task_kind stream n_messages image_count tools_offered format_requested prompt_hash "
         "system_text prompt_text prompt_chars output_text output_hash output_chars thinking_chars tool_calls "
         "tool_call_count tokens_in tokens_out ttft_ms latency_ms tok_s finish_reason status error retried "
         "failover_from requeued client_disconnect signals auto_ok").split()


def _env(name: str, default: str) -> str:
    v = os.environ.get(name)
    return default if v is None or v.strip() == "" else v.strip()


def _flag(name: str, default: str) -> bool:
    return _env(name, default).lower() in ("1", "true", "yes", "on")


def _num(name: str, default: float) -> float:
    try:
        return float(_env(name, str(default)))
    except ValueError:
        return default


def default_db_path() -> str:
    """FLEET_QUALITY_DB, else ~/.local/state/openjev-fleet/quality.db: OUTSIDE the repo, because fleet-sync
    rsyncs the whole working tree to the other hosts (prompt text must not travel, and a live WAL database
    must never be overwritten under the running front)."""
    explicit = os.environ.get("FLEET_QUALITY_DB")
    if explicit:
        return explicit
    return os.path.join(os.path.expanduser("~"), ".local", "state", "openjev-fleet", "quality.db")


def _cap(s, n: int):
    if s is None:
        return None
    b = s.encode("utf-8", "replace")
    if len(b) <= n:
        return s
    return b[:n].decode("utf-8", "ignore") + "…[truncated]"


def _h(s) -> str:
    return hashlib.sha256(s.encode("utf-8", "replace") if isinstance(s, str) else s).hexdigest()[:32]


# ------------------------------------------------------------------------------------- request side
def _text_of(content) -> tuple[str, int]:
    """(text, image count) of a message content: string, OpenAI parts list or None."""
    if content is None:
        return "", 0
    if isinstance(content, str):
        return content, 0
    if isinstance(content, list):
        texts, imgs = [], 0
        for p in content:
            if isinstance(p, str):
                texts.append(p)
            elif isinstance(p, dict):
                t = p.get("type")
                if t in ("image_url", "input_image", "image"):
                    imgs += 1
                elif isinstance(p.get("text"), str):
                    texts.append(p["text"])
        return "\n".join(texts), imgs
    return "", 0


_CODE_RE = re.compile(r"```|\bdef \w+\(|\bfunction\s*\w*\(|\bclass \w+[:({]|#include\b|\bimport \w+|=>\s*\{|"
                      r"\b(?:refactor|stack ?trace|traceback|compile error|unit tests?|regex|sql query|bug)\b|"
                      r"\.(?:py|js|ts|tsx|go|rs|java|cpp|rb|php|sh)\b", re.I)


def parse_request(path: str, body: bytes) -> dict:
    """Everything the row needs from the request body. Never keeps images or unknown keys."""
    out = {"n_messages": None, "image_count": 0, "tools_offered": 0, "format_requested": None, "stream": None,
           "model_requested": None, "system": None, "prompt": None, "prompt_chars": 0, "prompt_hash": None,
           "tool_names": [], "tool_required": False, "schema_required": [], "hermes_route": None}
    try:
        doc = json.loads(body or b"{}")
    except (ValueError, UnicodeDecodeError):
        doc = None
    if not isinstance(doc, dict):
        out["prompt_hash"] = _h(body or b"")
        out["task_kind"] = "embedding" if path in EMBED_PATHS else "chat"
        return out
    if isinstance(doc.get("model"), str):
        out["model_requested"] = doc["model"][:200]
    if isinstance(doc.get("hermes_route"), str):
        out["hermes_route"] = doc["hermes_route"][:80]
    st = doc.get("stream")
    out["stream"] = (st is not False) if path in ("/api/chat", "/api/generate") else bool(st)
    canon = []
    system_parts, last_user, imgs, total = [], None, 0, 0
    if path in EMBED_PATHS:
        inp = doc.get("input", doc.get("prompt"))
        items = inp if isinstance(inp, list) else [inp]
        for it in items:
            t = it if isinstance(it, str) else json.dumps(it, sort_keys=True, default=str)
            canon.append(t)
            total += len(t)
        out["n_messages"] = len(items)
    elif isinstance(doc.get("messages"), list):
        msgs = [m for m in doc["messages"] if isinstance(m, dict)]
        out["n_messages"] = len(msgs)
        for m in msgs:
            role = str(m.get("role") or "")
            text, n_img = _text_of(m.get("content"))
            if isinstance(m.get("images"), list):
                n_img += len(m["images"])
            imgs += n_img
            total += len(text)
            tc = m.get("tool_calls")
            canon.append([role, text, n_img, json.dumps(tc, sort_keys=True, default=str) if tc else None])
            if role in ("system", "developer"):
                system_parts.append(text)
            elif role == "user":
                last_user = text
    else:
        p = doc.get("prompt")
        if isinstance(p, list):
            p = "\n".join(x for x in p if isinstance(x, str))
        last_user = p if isinstance(p, str) else None
        if isinstance(doc.get("system"), str):
            system_parts.append(doc["system"])
        if isinstance(doc.get("images"), list):
            imgs += len(doc["images"])
        total = len(last_user or "") + sum(len(s) for s in system_parts)
        canon = [system_parts, last_user, imgs]
        out["n_messages"] = 1
    out["image_count"] = imgs
    out["prompt_chars"] = total
    out["system"] = "\n\n".join(system_parts) if system_parts else None
    out["prompt"] = last_user
    out["prompt_hash"] = _h(json.dumps(canon, sort_keys=True, default=str))
    tools = doc.get("tools") if isinstance(doc.get("tools"), list) else []
    out["tools_offered"] = len(tools)
    names = []
    for t in tools:
        if isinstance(t, dict):
            f = t.get("function") if isinstance(t.get("function"), dict) else t
            if isinstance(f.get("name"), str):
                names.append(f["name"])
    out["tool_names"] = names
    tc = doc.get("tool_choice")
    out["tool_required"] = bool(tools) and (tc == "required" or tc == "any" or (isinstance(tc, dict) and tc.get("type") in ("function", "tool")))
    fmt = doc.get("format")
    rf = doc.get("response_format") if isinstance(doc.get("response_format"), dict) else {}
    schema = None
    if fmt == "json" or rf.get("type") == "json_object":
        out["format_requested"] = "json"
    elif isinstance(fmt, dict):
        out["format_requested"], schema = "schema", fmt
    elif rf.get("type") == "json_schema":
        out["format_requested"] = "schema"
        js = rf.get("json_schema") if isinstance(rf.get("json_schema"), dict) else {}
        schema = js.get("schema") if isinstance(js.get("schema"), dict) else js
    if isinstance(schema, dict) and isinstance(schema.get("required"), list):
        out["schema_required"] = [k for k in schema["required"] if isinstance(k, str)]
    # task kind, most specific first
    if path in EMBED_PATHS:
        kind = "embedding"
    elif imgs:
        kind = "vision"
    elif tools:
        kind = "tools"
    elif out["format_requested"]:
        kind = "json"
    elif _CODE_RE.search((last_user or "")[:20000]) or re.search(r"code|coder|devstral", out["model_requested"] or "", re.I):
        kind = "code"
    else:
        kind = "chat"
    out["task_kind"] = kind
    return out


# ------------------------------------------------------------------------------------ response side
class OutputParser:
    """Reads Ollama NDJSON, OpenAI SSE or one JSON document (streamed or not) and collects the answer."""

    def __init__(self):
        self.text: list[str] = []
        self.thinking = 0
        self.tool_calls: dict = {}          # index -> {"name", "args" (str or dict)}
        self.finish_reason = None
        self.done = False
        self.model = None
        self.tokens_in = self.tokens_out = None
        self.eval_ns = None
        self.error = None
        self.parsed = 0
        self.first_content_at = None
        self._buf = b""
        self._raw = bytearray()

    def feed(self, chunk: bytes, at: float | None = None):
        if len(self._raw) < _CAPTURE_MAX:
            self._raw += chunk[: _CAPTURE_MAX - len(self._raw)]
        self._buf += chunk
        while b"\n" in self._buf:
            line, self._buf = self._buf.split(b"\n", 1)
            self._line(line, at)

    def finish(self):
        if self._buf.strip():
            self._line(self._buf, None)
            self._buf = b""
        if not self.parsed and self._raw.strip():
            try:  # pretty-printed single document
                d = json.loads(bytes(self._raw))
                if isinstance(d, dict):
                    self._doc(d, None)
            except ValueError:
                pass

    def _line(self, line: bytes, at):
        s = line.strip()
        if not s or s.startswith(b":") or s.startswith(b"event:"):
            return
        if s.startswith(b"data:"):
            s = s[5:].strip()
            if s == b"[DONE]":
                self.done = True
                return
        try:
            d = json.loads(s)
        except ValueError:
            return
        if isinstance(d, dict):
            self._doc(d, at)

    def _content(self, text, at):
        if text:
            self.text.append(text)
            if self.first_content_at is None:
                self.first_content_at = at

    def _doc(self, d: dict, at):
        self.parsed += 1
        if isinstance(d.get("model"), str) and d["model"]:
            self.model = d["model"]
        if d.get("error"):
            e = d["error"]
            self.error = (e.get("message") if isinstance(e, dict) else str(e))[:500]
        # Ollama native
        msg = d.get("message")
        if isinstance(msg, dict):
            self._content(msg.get("content") if isinstance(msg.get("content"), str) else "", at)
            th = msg.get("thinking")
            if isinstance(th, str) and th:
                self.thinking += len(th)
                if self.first_content_at is None:
                    self.first_content_at = at
            for tc in msg.get("tool_calls") or []:
                if isinstance(tc, dict):
                    self._tool(tc.get("index", len(self.tool_calls)), tc, True, at)
        if isinstance(d.get("response"), str):
            self._content(d["response"], at)
        if isinstance(d.get("thinking"), str) and d["thinking"]:
            self.thinking += len(d["thinking"])
        if d.get("done") is True:
            self.done = True
            self.finish_reason = d.get("done_reason") or self.finish_reason or "stop"
            if isinstance(d.get("prompt_eval_count"), int):
                self.tokens_in = d["prompt_eval_count"]
            if isinstance(d.get("eval_count"), int):
                self.tokens_out = d["eval_count"]
            if isinstance(d.get("eval_duration"), (int, float)) and d["eval_duration"] > 0:
                self.eval_ns = d["eval_duration"]
        # OpenAI
        ch = d.get("choices")
        if isinstance(ch, list) and ch and isinstance(ch[0], dict):
            c = ch[0]
            part = c.get("delta") if isinstance(c.get("delta"), dict) else c.get("message")
            if isinstance(part, dict):
                self._content(part.get("content") if isinstance(part.get("content"), str) else "", at)
                rc = part.get("reasoning_content") or part.get("reasoning")
                if isinstance(rc, str) and rc:
                    self.thinking += len(rc)
                    if self.first_content_at is None:
                        self.first_content_at = at
                for tc in part.get("tool_calls") or []:
                    if isinstance(tc, dict):
                        self._tool(tc.get("index", len(self.tool_calls)), tc, "delta" not in c, at)
            if isinstance(c.get("text"), str):
                self._content(c["text"], at)
            if c.get("finish_reason"):
                self.finish_reason = c["finish_reason"]
                self.done = True
        u = d.get("usage")
        if isinstance(u, dict):
            if isinstance(u.get("prompt_tokens"), int):
                self.tokens_in = u["prompt_tokens"]
            if isinstance(u.get("completion_tokens"), int):
                self.tokens_out = u["completion_tokens"]
        if isinstance(d.get("data"), list) or isinstance(d.get("embeddings"), list) or isinstance(d.get("embedding"), list):
            self.done = True        # embedding answer
            self.finish_reason = self.finish_reason or "stop"

    def _tool(self, idx, tc: dict, replace: bool, at):
        if self.first_content_at is None:
            self.first_content_at = at
        f = tc.get("function") if isinstance(tc.get("function"), dict) else {}
        slot = self.tool_calls.setdefault(idx, {"name": "", "args": ""})
        if f.get("name"):
            slot["name"] = f["name"] if replace or not slot["name"] else slot["name"] + f["name"]
        a = f.get("arguments")
        if isinstance(a, dict):
            slot["args"] = a
        elif isinstance(a, str):
            slot["args"] = a if replace or not isinstance(slot["args"], str) else slot["args"] + a

    @property
    def output(self) -> str:
        return "".join(self.text)


def _strip_fences(s: str) -> str:
    s = s.strip()
    m = re.match(r"^```(?:json)?\s*(.*?)\s*```$", s, re.S)
    return m.group(1) if m else s


def score_signals(req: dict, out: OutputParser, status: int | None, disconnected: bool, embedding: bool) -> list[str]:
    sig = []
    ok_status = status is not None and 200 <= status < 300
    if (not ok_status and status != 499) or out.error:
        sig.append("error")
    if disconnected or status == 499:
        sig.append("client_disconnect")
    if embedding:
        return sig
    if ok_status and not out.error and not disconnected:
        if not out.output.strip() and not out.tool_calls:
            sig.append("empty_output")
        if (out.finish_reason or "").lower() in ("length", "max_tokens"):
            sig.append("truncated")
        if not out.done:
            sig.append("incomplete")
        text = out.output
        if req.get("format_requested") and text.strip() and not out.tool_calls and len(text) < _CAPTURE_MAX:
            try:
                doc = json.loads(_strip_fences(text))
                need = req.get("schema_required") or []
                if need and (not isinstance(doc, dict) or any(k not in doc for k in need)):
                    sig.append("json_schema_mismatch")
            except ValueError:
                sig.append("invalid_json")
        if req.get("tool_required") and not out.tool_calls:
            sig.append("tool_call_missing")
        names = set(req.get("tool_names") or [])
        for tc in out.tool_calls.values():
            a = tc.get("args")
            if isinstance(a, str) and a.strip():
                try:
                    json.loads(a)
                except ValueError:
                    sig.append("tool_args_invalid")
            if names and tc.get("name") and tc["name"] not in names:
                sig.append("unknown_tool")
    return sorted(set(sig))


def normalise_score(score, scale=None) -> float | None:
    """-1..1 as is; 1-5 (scale '1-5', or any value above 1) -> (s - 3) / 2. A bare 1 is a thumbs-up (+1)."""
    try:
        s = float(score)
    except (TypeError, ValueError):
        return None
    if s != s:
        return None
    sc = str(scale or "").replace(" ", "")
    if sc in ("1-5", "5", "1..5") or s > 1:
        if not 1 <= s <= 5:
            return None
        return round((s - 3) / 2, 4)
    if not -1 <= s <= 1:
        return None
    return round(s, 4)


# --------------------------------------------------------------------------------------- the store
class QualityTracker:
    def __init__(self, db_path: str | None = None, start: bool = True):
        self.enabled = _flag("FLEET_QUALITY_TRACK", "1")
        self.db_path = db_path or default_db_path()
        self.store_text = _flag("FLEET_QUALITY_STORE_TEXT", "1")
        self.store_public_text = _flag("FLEET_QUALITY_STORE_PUBLIC_TEXT", "0")
        self.max_text = int(_num("FLEET_QUALITY_MAX_TEXT", 8192))
        self.retention_days = _num("FLEET_QUALITY_RETENTION_DAYS", 30)
        self.retry_window = _num("FLEET_QUALITY_RETRY_WINDOW_S", 120)
        self.track_embeddings = _flag("FLEET_QUALITY_EMBEDDINGS", "1")
        self.track_hops = _flag("FLEET_QUALITY_TRACK_HOPS", "0")
        self.feedback_public = _flag("FLEET_QUALITY_FEEDBACK_PUBLIC", "0")
        self.judge_sample = max(0.0, min(1.0, _num("FLEET_QUALITY_JUDGE_SAMPLE", 0.0)))
        self.judge_model = _env("FLEET_QUALITY_JUDGE_MODEL", "qwen3:4b")
        self.judge_url = _env("FLEET_QUALITY_JUDGE_URL", "http://127.0.0.1:11434").rstrip("/")
        self.dropped = 0
        self.written = 0
        self._q: queue.Queue = queue.Queue(maxsize=int(_num("FLEET_QUALITY_QUEUE_MAX", 5000)))
        self._jq: queue.Queue = queue.Queue(maxsize=100)
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._last_prune = 0.0
        self._judge_ids: list = []
        self._conn = None
        if self.enabled and start:
            self.start()

    # ---- lifecycle
    def _open(self):
        if not fleet_db.postgres_enabled():
            d = os.path.dirname(os.path.abspath(self.db_path))
            os.makedirs(d, mode=0o700, exist_ok=True)
            fd = os.open(self.db_path, os.O_CREAT | os.O_RDWR, 0o600)
            os.close(fd)
        conn = fleet_db.connect("quality", self.db_path, check_same_thread=False, timeout=10)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.executescript(_SCHEMA)
        conn.commit()
        self._chmod()
        return conn

    def _chmod(self):
        if fleet_db.postgres_enabled():
            return
        for suffix in ("", "-wal", "-shm"):
            try:
                os.chmod(self.db_path + suffix, 0o600)
            except OSError:
                pass

    def start(self):
        if self._threads:
            return
        if fleet_db.postgres_enabled() or os.path.exists(self.db_path):   # else opened on the first row: a front that never serves leaves no file
            self._conn = self._open()
        t = threading.Thread(target=self._writer, name="fleet-quality-writer", daemon=True)
        t.start()
        self._threads.append(t)
        if self.judge_sample > 0:
            j = threading.Thread(target=self._judge_loop, name="fleet-quality-judge", daemon=True)
            j.start()
            self._threads.append(j)

    def stop(self, timeout: float = 3.0):
        self._stop.set()
        try:
            self._q.put_nowait(None)
        except queue.Full:
            pass
        try:
            self._jq.put_nowait(None)
        except queue.Full:
            pass
        for t in self._threads:
            t.join(timeout)
        self._threads = []
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None

    def flush(self, timeout: float = 5.0) -> bool:
        """Wait until everything queued so far is written (tests, CLI)."""
        ev = threading.Event()
        try:
            self._q.put(("barrier", ev), timeout=timeout)
        except queue.Full:
            return False
        return ev.wait(timeout)

    def _put(self, op) -> bool:
        if not self.enabled:
            return False
        try:
            self._q.put_nowait(op)
            return True
        except queue.Full:
            self.dropped += 1
            return False

    # ---- public API (request path: cheap, never blocks)
    def submit(self, capture: dict) -> bool:
        return self._put(("capture", capture))

    def feedback(self, request_id: str, score: float, raw, scale, note, source, public: bool) -> bool:
        return self._put(("feedback", request_id, score, raw, scale, note, source, public, time.time()))

    def judged(self, request_id: str, score, note, model) -> bool:
        return self._put(("judge", request_id, score, note, model, time.time()))

    # ---- writer thread
    def _writer(self):
        conn = self._conn
        if conn is not None:
            self._prune(conn)
        while not self._stop.is_set():
            try:
                op = self._q.get(timeout=1.0)
            except queue.Empty:
                op = ()
            batch = [op] if op else []
            while len(batch) < 200:
                try:
                    batch.append(self._q.get_nowait())
                except queue.Empty:
                    break
            barriers = []
            self._judge_ids = []
            if conn is None and any(op and op[0] != "barrier" for op in batch):
                try:
                    conn = self._conn = self._open()
                    self._prune(conn)
                except Exception:
                    conn = None
            if conn is None:
                for ev in (op[1] for op in batch if op and op[0] == "barrier"):
                    ev.set()
                if None in batch:
                    break
                continue
            try:
                with conn:
                    for op in batch:
                        if op is None:
                            continue
                        if op[0] == "barrier":
                            barriers.append(op[1])
                            continue
                        try:
                            self._apply(conn, op)
                        except Exception:
                            pass  # one bad row never stops the writer
            except Exception:
                pass
            for rid in self._judge_ids:   # after commit: the judge thread reads the row with its own connection
                try:
                    self._jq.put_nowait(rid)
                except queue.Full:
                    pass
            for ev in barriers:
                ev.set()
            if time.time() - self._last_prune > 86400:
                self._prune(conn)
            if None in batch:
                break

    def _prune(self, conn):
        self._last_prune = time.time()
        if self.retention_days <= 0:
            return
        cut = time.time() - self.retention_days * 86400
        try:
            with conn:
                conn.execute("DELETE FROM requests WHERE ts < ?", (cut,))
                conn.execute("DELETE FROM feedback WHERE ts < ?", (cut,))
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except Exception:
            pass
        self._chmod()

    def prune_now(self):
        self._put(("prune",))

    def _apply(self, conn, op):
        kind = op[0]
        if kind == "capture":
            row = self.build_row(op[1])
            if row is None:
                return
            conn.execute(f"INSERT OR REPLACE INTO requests ({','.join(_COLS)}) VALUES ({','.join('?' * len(_COLS))})",
                         [row.get(c) for c in _COLS])
            self.written += 1
            if row.get("prompt_hash") and row.get("client_key") and row["task_kind"] != "embedding" and self.retry_window > 0:
                prev = conn.execute(
                    "SELECT id, signals FROM requests WHERE prompt_hash=? AND client_key=? AND id<>? AND ts>=? AND ts<=? "
                    "AND retried_by IS NULL ORDER BY ts DESC LIMIT 1",
                    (row["prompt_hash"], row["client_key"], row["id"], row["ts"] - self.retry_window, row["ts"])).fetchone()
                if prev:
                    sig = sorted(set(json.loads(prev[1] or "[]")) | {"implicit_retry"})
                    conn.execute("UPDATE requests SET retried_by=?, signals=?, auto_ok=0 WHERE id=?",
                                 (row["id"], json.dumps(sig), prev[0]))
                # rows are written when they END: a re-send that finished before this (abandoned) one is newer
                later = conn.execute(
                    "SELECT id FROM requests WHERE prompt_hash=? AND client_key=? AND id<>? AND ts>? AND ts<=? "
                    "ORDER BY ts LIMIT 1",
                    (row["prompt_hash"], row["client_key"], row["id"], row["ts"], row["ts"] + self.retry_window)).fetchone()
                if later:
                    sig = sorted(set(json.loads(row["signals"])) | {"implicit_retry"})
                    conn.execute("UPDATE requests SET retried_by=?, signals=?, auto_ok=0 WHERE id=?",
                                 (later[0], json.dumps(sig), row["id"]))
                    row["auto_ok"] = 0
            if (self.judge_sample > 0 and row.get("auto_ok") and row.get("output_text") and row.get("prompt_text")
                    and row.get("caller") != JUDGE_CLIENT and random.random() < self.judge_sample):
                self._judge_ids.append(row["id"])
        elif kind == "feedback":
            _, rid, score, raw, scale, note, source, public, ts = op
            conn.execute("INSERT INTO feedback (request_id, ts, score, raw_score, scale, note, source, public) "
                         "VALUES (?,?,?,?,?,?,?,?)", (rid, ts, score, raw, scale, note, source, 1 if public else 0))
            conn.execute("UPDATE requests SET feedback_score=(SELECT AVG(score) FROM feedback WHERE request_id=?), "
                         "feedback_n=(SELECT COUNT(*) FROM feedback WHERE request_id=?) WHERE id=?", (rid, rid, rid))
        elif kind == "judge":
            _, rid, score, note, model, ts = op
            conn.execute("UPDATE requests SET judge_score=?, judge_note=?, judge_model=?, judge_ts=? WHERE id=?",
                         (score, note, model, ts, rid))
        elif kind == "prune":
            self._prune(conn)

    # ---- row building (writer thread)
    def build_row(self, cap: dict) -> dict | None:
        path = cap["path"]
        embedding = path in EMBED_PATHS
        req = parse_request(path, cap.get("body") or b"")
        out = OutputParser()
        for at, chunk in cap.get("chunks") or ():
            out.feed(chunk, at)
        out.finish()
        hdr = cap.get("headers") or {}
        public = bool(hdr.get("cf-ray") or hdr.get("cf-connecting-ip"))
        ip = cap.get("client_ip")
        if public:
            ip = "cf:" + _h(hdr.get("cf-connecting-ip") or ip or "")[:12]
        ua = (hdr.get("user-agent") or "")[:200] or None
        caller = (hdr.get("x-fleet-client") or hdr.get("x-hermes-profile") or hdr.get("x-hermes-route")
                  or req.get("hermes_route") or "").strip()[:80] or None
        client_key = caller or f"{ip}|{(ua or '-').split(' ')[0][:40]}"
        keep_text = self.store_text and (not public or self.store_public_text) and not embedding
        status = cap.get("status")
        disconnected = bool(cap.get("disconnected"))
        sig = score_signals(req, out, status, disconnected, embedding)
        st = cap.get("state") or {}
        t0 = cap["t0"]
        first = out.first_content_at or cap.get("first_byte_at")
        ttft = round((first - t0) * 1000, 1) if first else None
        end = cap.get("end_at") or t0
        latency = round((end - t0) * 1000, 1)
        tok_s = None
        if out.tokens_out and out.eval_ns:
            tok_s = round(out.tokens_out / (out.eval_ns / 1e9), 1)
        elif out.tokens_out and first and end > first:
            tok_s = round(out.tokens_out / (end - first), 1)
        tried = sorted(str(u) for u in (st.get("tried") or ()))
        host = st.get("route_device")
        served_by = (cap.get("resp_headers") or {}).get("x-served-by") or (cap.get("resp_headers") or {}).get("x-fleet-pc")
        output = out.output
        names = [tc.get("name") or "" for _, tc in sorted(out.tool_calls.items(), key=lambda kv: str(kv[0]))]
        err = out.error or st.get("quality_error")
        if not err and status and status >= 400:
            err = f"HTTP {status}"
        mt = self.max_text
        ts = cap["ts"]
        return {
            "id": cap["id"], "ts": ts,
            "ts_iso": datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds"),
            "route": path, "client_ip": ip, "user_agent": ua, "caller": caller, "client_key": client_key,
            "public": 1 if public else 0, "priority": cap.get("priority"),
            "model_requested": req.get("model_requested"), "model_served": out.model or req.get("model_requested"),
            "host": host, "pc": st.get("route_pc") or (served_by[:64] if served_by else None),
            "host_url": st.get("chosen_url"), "task_kind": req.get("task_kind"),
            "stream": None if req.get("stream") is None else int(bool(req["stream"])),
            "n_messages": req.get("n_messages"), "image_count": req.get("image_count") or 0,
            "tools_offered": req.get("tools_offered") or 0, "format_requested": req.get("format_requested"),
            "prompt_hash": req.get("prompt_hash"),
            "system_text": _cap(req.get("system"), mt) if keep_text else None,
            "prompt_text": _cap(req.get("prompt"), mt) if keep_text else None,
            "prompt_chars": req.get("prompt_chars"),
            "output_text": _cap(output, mt) if keep_text and output else None,
            "output_hash": _h(output) if output else None,
            "output_chars": len(output), "thinking_chars": out.thinking,
            "tool_calls": json.dumps(names) if names else None, "tool_call_count": len(names),
            "tokens_in": out.tokens_in, "tokens_out": out.tokens_out,
            "ttft_ms": ttft, "latency_ms": latency, "tok_s": tok_s,
            "finish_reason": out.finish_reason, "status": status, "error": (err or None) and str(err)[:500],
            "retried": len(tried), "failover_from": json.dumps(tried) if tried else None,
            "requeued": 1 if st.get("requeued") else 0, "client_disconnect": 1 if "client_disconnect" in sig else 0,
            "signals": json.dumps(sig), "auto_ok": 0 if any(s in FAIL_SIGNALS for s in sig) else 1,
        }

    # ---- judge thread
    def _judge_loop(self):
        conn = fleet_db.connect("quality", self.db_path, timeout=10)
        try:
            while not self._stop.is_set():
                try:
                    rid = self._jq.get(timeout=1.0)
                except queue.Empty:
                    continue
                if rid is None:
                    break
                row = conn.execute("SELECT system_text, prompt_text, output_text, task_kind FROM requests WHERE id=?",
                                   (rid,)).fetchone()
                if not row:
                    continue
                res = self.judge_once(*row)
                if res:
                    self.judged(rid, res[0], res[1], self.judge_model)
        finally:
            conn.close()

    def judge_once(self, system, prompt, output, kind):
        instr = ("You grade an AI assistant's answer. Reply with JSON only: "
                 '{"score": <1-5 integer>, "reason": "<one short sentence>"}. '
                 "5 = correct, complete and helpful; 3 = partly right or vague; 1 = wrong, off-topic or refuses without reason.")
        user = (f"Task kind: {kind}\n\nSystem prompt (may be cut):\n{(system or '')[:2000]}\n\n"
                f"User message (may be cut):\n{(prompt or '')[:4000]}\n\nAssistant answer (may be cut):\n{(output or '')[:4000]}")
        body = json.dumps({"model": self.judge_model, "stream": False, "format": "json",
                           "options": {"temperature": 0, "num_predict": 300},
                           "messages": [{"role": "system", "content": instr}, {"role": "user", "content": user}]}).encode()
        rq = urllib.request.Request(self.judge_url + "/api/chat", data=body, method="POST", headers={
            "content-type": "application/json", "x-fleet-priority": "background", "x-fleet-client": JUDGE_CLIENT,
            SKIP_HEADER: "off", "user-agent": "fleet-quality-judge"})
        try:
            with urllib.request.urlopen(rq, timeout=300) as r:
                d = json.loads(r.read())
            text = ((d.get("message") or {}).get("content") or "")
            text = re.sub(r"<think>.*?</think>", "", text, flags=re.S)
            m = re.search(r"\{.*\}", text, re.S)
            j = json.loads(m.group(0)) if m else {}
            s = int(round(float(j.get("score"))))
            if 1 <= s <= 5:
                return s, str(j.get("reason") or "")[:300]
        except Exception:
            return None
        return None

    # ---- analysis (read side; own connection, safe from any thread)
    def summary(self, days: float = 7.0, min_n: int = 3) -> dict:
        return summarize(self.db_path, days=days, min_n=min_n, extra={"dropped": self.dropped, "written": self.written,
                                                                       "enabled": self.enabled,
                                                                       "store_text": self.store_text,
                                                                       "judge_sample": self.judge_sample,
                                                                       "retention_days": self.retention_days})


def _ro(db_path: str):
    return fleet_db.connect("quality", db_path, readonly=True, timeout=5)


_AGG = ("COUNT(*) AS n, ROUND(AVG(auto_ok), 4) AS success_rate, ROUND(AVG(feedback_score), 3) AS avg_feedback, "
        "SUM(feedback_n) AS feedback_n, ROUND(AVG(judge_score), 2) AS avg_judge, COUNT(judge_score) AS judged, "
        "ROUND(AVG(latency_ms)) AS avg_latency_ms, ROUND(AVG(ttft_ms)) AS avg_ttft_ms, ROUND(AVG(tok_s), 1) AS avg_tok_s")


def _rank_key(r: dict):
    # success first, then explicit feedback, then judge, then speed
    return (-(r.get("success_rate") or 0), -(r.get("avg_feedback") if r.get("avg_feedback") is not None else 0),
            -(r.get("avg_judge") or 0), r.get("avg_latency_ms") or 1e12)


def summarize(db_path: str, days: float = 7.0, min_n: int = 3, extra: dict | None = None) -> dict:
    out = {"db": os.path.basename(db_path), "window_days": days, "min_n": min_n, **(extra or {})}
    if not fleet_db.postgres_enabled() and not os.path.exists(db_path):
        return {**out, "total": 0, "by_kind": {}, "best_by_kind": {}, "by_host": [], "failures": []}
    since = time.time() - days * 86400
    conn = _ro(db_path)
    conn.row_factory = sqlite3.Row
    try:
        tot = dict(conn.execute(f"SELECT {_AGG} FROM requests WHERE ts>=?", (since,)).fetchone())
        rows = [dict(r) for r in conn.execute(
            f"SELECT task_kind, COALESCE(model_requested, '?') AS model, {_AGG} FROM requests WHERE ts>=? "
            "GROUP BY task_kind, model_requested", (since,))]
        by_kind: dict = {}
        for r in rows:
            by_kind.setdefault(r.pop("task_kind") or "?", []).append(r)
        best = {}
        for k, lst in by_kind.items():
            lst.sort(key=_rank_key)
            ok = [r for r in lst if r["n"] >= min_n]
            if ok:
                best[k] = ok[0]
        hosts = [dict(r) for r in conn.execute(
            f"SELECT COALESCE(host, '?') AS host, COALESCE(model_requested, '?') AS model, {_AGG} FROM requests "
            "WHERE ts>=? GROUP BY host, model_requested ORDER BY n DESC LIMIT 200", (since,))]
        sig_counts: dict = {}
        for (s,) in conn.execute("SELECT signals FROM requests WHERE ts>=? AND auto_ok=0", (since,)):
            for x in json.loads(s or "[]"):
                sig_counts[x] = sig_counts.get(x, 0) + 1
        failures = [{"signal": k, "n": v} for k, v in sorted(sig_counts.items(), key=lambda kv: -kv[1])]
        errors = [dict(r) for r in conn.execute(
            "SELECT COALESCE(model_requested, '?') AS model, COALESCE(host, '?') AS host, "
            "SUBSTR(COALESCE(error, ''), 1, 160) AS error, COUNT(*) AS n FROM requests WHERE ts>=? AND error IS NOT NULL "
            "GROUP BY 1, 2, 3 ORDER BY n DESC LIMIT 20", (since,))]
    finally:
        conn.close()
    return {**out, "total": tot, "by_kind": by_kind, "best_by_kind": best, "by_host": hosts,
            "failures": failures, "top_errors": errors}


# --------------------------------------------------------------------------------- ASGI middleware
def _priority_name(headers: dict, path: str) -> str | None:
    try:
        import fleet_lb
        return fleet_lb.PRIORITY_NAMES.get(fleet_lb.classify_priority(headers, path))
    except Exception:
        return None


class QualityMiddleware:
    """Pure ASGI: buffers the request body once (the front reads it whole anyway), replays it, tags the
    response with X-Fleet-Request-Id and records the chunks it sends. All parsing happens in the writer."""

    def __init__(self, app, tracker: QualityTracker):
        self.app = app
        self.tracker = tracker

    def _tracked(self, scope) -> bool:
        t = self.tracker
        if not t.enabled or scope.get("type") != "http" or scope.get("method") != "POST":
            return False
        p = scope.get("path") or ""
        return p in CHAT_PATHS or (t.track_embeddings and p in EMBED_PATHS)

    async def __call__(self, scope, receive, send):
        if not self._tracked(scope):
            return await self.app(scope, receive, send)
        headers = {}
        for k, v in scope.get("headers") or ():
            k = k.decode("latin-1").lower()
            if k in ("user-agent", "x-fleet-client", "x-hermes-profile", "x-hermes-route", "x-fleet-hop", SKIP_HEADER,
                     "cf-ray", "cf-connecting-ip", "x-fleet-priority"):
                headers[k] = v.decode("latin-1")[:300]
        if headers.get(SKIP_HEADER, "").lower() in ("off", "0", "no") or (
                headers.get("x-fleet-hop") and not self.tracker.track_hops):
            return await self.app(scope, receive, send)
        chunks_in = []
        more = True
        while more:
            msg = await receive()
            if msg["type"] == "http.disconnect":
                return  # client left before the body arrived: nothing to serve, nothing to record
            chunks_in.append(msg.get("body", b""))
            more = msg.get("more_body", False)
        body = b"".join(chunks_in)
        rid = uuid.uuid4().hex
        st = scope.setdefault("state", {})
        st["fleet_request_id"] = rid
        cap = {"id": rid, "ts": time.time(), "t0": time.monotonic(), "path": scope["path"], "body": body,
               "headers": headers, "client_ip": (scope.get("client") or (None,))[0],
               "priority": _priority_name(headers, scope["path"]), "chunks": [], "status": None,
               "first_byte_at": None, "end_at": None, "disconnected": False, "resp_headers": {}}
        replayed = False
        done = {"v": False}
        captured = {"n": 0}

        async def rcv():
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": body, "more_body": False}
            m = await receive()
            if m.get("type") == "http.disconnect" and not done["v"]:
                cap["disconnected"] = True
            return m

        async def snd(m):
            t = m.get("type")
            if t == "http.response.start":
                cap["status"] = m.get("status")
                hs = list(m.get("headers") or [])
                for k, v in hs:
                    kl = k.decode("latin-1").lower() if isinstance(k, bytes) else str(k).lower()
                    if kl in ("x-served-by", "x-fleet-pc"):
                        cap["resp_headers"][kl] = (v.decode("latin-1") if isinstance(v, bytes) else str(v))[:80]
                hs.append((b"x-fleet-request-id", rid.encode()))
                m = {**m, "headers": hs}
            elif t == "http.response.body":
                b = m.get("body") or b""
                if b:
                    now = time.monotonic()
                    if cap["first_byte_at"] is None and b.strip():
                        cap["first_byte_at"] = now
                    if captured["n"] < _CAPTURE_MAX:
                        cap["chunks"].append((now, b[: _CAPTURE_MAX - captured["n"]]))
                        captured["n"] += len(b)
                if not m.get("more_body", False):
                    done["v"] = True
            try:
                await send(m)
            except BaseException:
                if not done["v"]:
                    cap["disconnected"] = True
                raise

        try:
            await self.app(scope, rcv, snd)
        except BaseException as exc:
            if cap["status"] is None:
                cap["status"] = 500
                st.setdefault("quality_error", f"{type(exc).__name__}: {exc}"[:300])
            raise
        finally:
            cap["end_at"] = time.monotonic()
            cap["state"] = {k: st.get(k) for k in ("tried", "chosen_url", "requeued", "route_device", "route_pc",
                                                   "quality_error")}
            self.tracker.submit(cap)


# ------------------------------------------------------------------------------------ HTTP routes
def register_routes(app, tracker: QualityTracker):
    """POST /fleet/feedback and GET /fleet/quality/summary. Call before the front's catch-all route."""
    from fastapi.responses import JSONResponse

    @app.post("/fleet/feedback")
    async def fleet_feedback(request: Request):
        if not tracker.enabled:
            return JSONResponse({"error": "quality tracking is off (FLEET_QUALITY_TRACK=0)"}, status_code=503)
        public = bool(request.headers.get("cf-ray") or request.headers.get("cf-connecting-ip"))
        if public and not tracker.feedback_public:
            return JSONResponse({"error": "feedback is accepted on the LAN only"}, status_code=403)
        try:
            doc = await request.json()
        except Exception:
            return JSONResponse({"error": "JSON body required"}, status_code=400)
        if not isinstance(doc, dict):
            return JSONResponse({"error": "JSON object required"}, status_code=400)
        rid = str(doc.get("request_id") or request.headers.get(REQUEST_ID_HEADER) or "").strip().lower()
        if not _RID_RE.match(rid):
            return JSONResponse({"error": "request_id must be the 32-hex X-Fleet-Request-Id value"}, status_code=400)
        score = normalise_score(doc.get("score"), doc.get("scale"))
        if score is None:
            return JSONResponse({"error": "score must be -1..1 (thumbs: -1/0/1) or 1-5 with \"scale\": \"1-5\""},
                                status_code=400)
        note = doc.get("note")
        note = _cap(note, 2000) if isinstance(note, str) else None
        src = (request.headers.get("x-fleet-client") or request.headers.get("x-hermes-profile") or "").strip()[:80]
        if not src:
            src = "cf" if public else (request.client.host if request.client else "?")
        raw = doc.get("score")
        ok = tracker.feedback(rid, score, raw if isinstance(raw, (int, float)) else None,
                              "1-5" if (str(doc.get("scale") or "").replace(" ", "") in ("1-5", "5", "1..5")
                                        or (isinstance(raw, (int, float)) and raw > 1)) else "-1..1",
                              note, src, public)
        if not ok:
            return JSONResponse({"error": "quality writer queue is full; try again"}, status_code=503,
                                headers={"Retry-After": "5"})
        return JSONResponse({"ok": True, "request_id": rid, "score": score})

    @app.get("/fleet/quality/summary")
    async def fleet_quality_summary(days: float = 7.0, min_n: int = 3):
        import asyncio
        days = max(0.01, min(float(days), 365.0))
        try:
            data = await asyncio.to_thread(tracker.summary, days, max(1, int(min_n)))
        except Exception as exc:
            return JSONResponse({"error": f"summary failed: {type(exc).__name__}"}, status_code=500)
        return JSONResponse(data, headers={"Cache-Control": "no-store"})
