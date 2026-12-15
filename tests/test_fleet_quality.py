"""Quality tracking (fleet_quality.py): capture, automatic signals, feedback, retention, privacy, summary."""
import asyncio
import json
import os
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

import fleet_quality as Q

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SECRET = "sk-test-SECRET-should-never-be-stored-123"
IMG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk-IMAGE-BYTES"


def nd(*docs):
    return b"".join(json.dumps(d).encode() + b"\n" for d in docs)


def sse(*docs):
    return b"".join(b"data: " + json.dumps(d).encode() + b"\n\n" for d in docs) + b"data: [DONE]\n\n"


def parse(chunks):
    p = Q.OutputParser()
    for i, c in enumerate(chunks):
        p.feed(c, float(i))
    p.finish()
    return p


class TestParseRequest(unittest.TestCase):
    def test_chat_shape_kinds_and_no_images(self):
        body = json.dumps({"model": "qwen3:4b", "messages": [
            {"role": "system", "content": "be brief"},
            {"role": "user", "content": [{"type": "text", "text": "what is this?"},
                                         {"type": "image_url", "image_url": {"url": "data:image/png;base64," + IMG}}]},
        ]}).encode()
        r = Q.parse_request("/v1/chat/completions", body)
        self.assertEqual(r["task_kind"], "vision")
        self.assertEqual(r["image_count"], 1)
        self.assertEqual(r["system"], "be brief")
        self.assertEqual(r["prompt"], "what is this?")
        self.assertNotIn(IMG, json.dumps(r))
        native = Q.parse_request("/api/chat", json.dumps({"model": "m", "messages": [
            {"role": "user", "content": "describe", "images": [IMG, IMG]}]}).encode())
        self.assertEqual((native["task_kind"], native["image_count"], native["stream"]), ("vision", 2, True))

    def test_kind_guess(self):
        k = lambda path, d: Q.parse_request(path, json.dumps(d).encode())["task_kind"]
        msg = [{"role": "user", "content": "hello there"}]
        self.assertEqual(k("/api/chat", {"model": "m", "messages": msg}), "chat")
        self.assertEqual(k("/api/chat", {"model": "m", "messages": msg, "tools": [{"function": {"name": "f"}}]}), "tools")
        self.assertEqual(k("/api/chat", {"model": "m", "messages": msg, "format": "json"}), "json")
        self.assertEqual(k("/v1/chat/completions", {"model": "m", "messages": msg,
                                                   "response_format": {"type": "json_object"}}), "json")
        self.assertEqual(k("/api/generate", {"model": "m", "prompt": "fix this:\n```py\ndef f(:\n```"}), "code")
        self.assertEqual(k("/api/chat", {"model": "qwen3-coder:30b", "messages": msg}), "code")
        self.assertEqual(k("/api/embed", {"model": "e", "input": ["a", "b"]}), "embedding")

    def test_hash_is_whole_conversation(self):
        a = Q.parse_request("/api/chat", json.dumps({"model": "a", "messages": [{"role": "user", "content": "x"}]}).encode())
        b = Q.parse_request("/api/chat", json.dumps({"model": "b", "stream": False,
                                                    "messages": [{"role": "user", "content": "x"}]}).encode())
        c = Q.parse_request("/api/chat", json.dumps({"model": "a", "messages": [
            {"role": "user", "content": "y"}, {"role": "assistant", "content": "z"}, {"role": "user", "content": "x"}]}).encode())
        self.assertEqual(a["prompt_hash"], b["prompt_hash"])       # model / options do not change the prompt
        self.assertNotEqual(a["prompt_hash"], c["prompt_hash"])    # a longer conversation is a new prompt


class TestOutputParser(unittest.TestCase):
    def test_native_stream(self):
        p = parse([nd({"model": "glm-ctx64k", "message": {"content": ""}, "done": False}),   # keepalive beat
                   nd({"model": "glm-ctx64k", "message": {"content": "Hel"}, "done": False}),
                   nd({"message": {"content": "lo"}, "done": True, "done_reason": "stop", "prompt_eval_count": 12,
                       "eval_count": 30, "eval_duration": 1_000_000_000})])
        self.assertEqual((p.output, p.model, p.finish_reason, p.tokens_in, p.tokens_out), ("Hello", "glm-ctx64k", "stop", 12, 30))
        self.assertEqual(p.first_content_at, 1.0)
        self.assertTrue(p.done)

    def test_split_lines_and_generate(self):
        raw = nd({"response": "a", "done": False}, {"response": "b", "done": True, "done_reason": "length"})
        p = parse([raw[:7], raw[7:20], raw[20:]])
        self.assertEqual((p.output, p.finish_reason), ("ab", "length"))

    def test_openai_sse_tool_call_deltas(self):
        p = parse([b": keepalive\n\n", sse(
            {"model": "m", "choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"name": "get_weather", "arguments": '{"ci'}}]}}]},
            {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": 'ty": "Cairo"}'}}]}}]},
            {"choices": [{"delta": {}, "finish_reason": "tool_calls"}], "usage": {"prompt_tokens": 5, "completion_tokens": 9}})])
        self.assertEqual(p.tool_calls[0], {"name": "get_weather", "args": '{"city": "Cairo"}'})
        self.assertEqual((p.finish_reason, p.tokens_in, p.tokens_out), ("tool_calls", 5, 9))

    def test_non_stream_openai_and_error(self):
        p = parse([json.dumps({"model": "m", "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]}).encode()])
        self.assertEqual(p.output, "ok")
        e = parse([b'{"error": {"message": "model not found"}}'])
        self.assertEqual(e.error, "model not found")


class TestSignals(unittest.TestCase):
    def sig(self, req, docs, status=200, disc=False, path="/api/chat"):
        r = Q.parse_request(path, json.dumps(req).encode())
        return Q.score_signals(r, parse([nd(*docs)]), status, disc, path in Q.EMBED_PATHS)

    M = [{"role": "user", "content": "hi"}]

    def test_ok(self):
        self.assertEqual(self.sig({"model": "m", "messages": self.M}, [{"message": {"content": "hey"}, "done": True}]), [])

    def test_empty_truncated_incomplete_error_disconnect(self):
        base = {"model": "m", "messages": self.M}
        self.assertIn("empty_output", self.sig(base, [{"message": {"content": ""}, "done": True}]))
        self.assertIn("truncated", self.sig(base, [{"message": {"content": "x"}, "done": True, "done_reason": "length"}]))
        self.assertIn("incomplete", self.sig(base, [{"message": {"content": "x"}, "done": False}]))
        self.assertEqual(self.sig(base, [{"error": "boom"}], status=500), ["error"])
        self.assertEqual(self.sig(base, [], status=499), ["client_disconnect"])
        self.assertIn("client_disconnect", self.sig(base, [{"message": {"content": "x"}, "done": False}], disc=True))

    def test_json_checks(self):
        base = {"model": "m", "messages": self.M, "format": "json"}
        self.assertIn("invalid_json", self.sig(base, [{"message": {"content": "sure! {a:1"}, "done": True}]))
        self.assertEqual(self.sig(base, [{"message": {"content": "```json\n{\"a\": 1}\n```"}, "done": True}]), [])
        schema = {**base, "format": {"type": "object", "required": ["name", "age"]}}
        self.assertIn("json_schema_mismatch", self.sig(schema, [{"message": {"content": '{"name": "x"}'}, "done": True}]))

    def test_tool_checks(self):
        tools = [{"type": "function", "function": {"name": "get_weather"}}]
        req = {"model": "m", "messages": self.M, "tools": tools, "tool_choice": "required"}
        self.assertIn("tool_call_missing", self.sig(req, [{"message": {"content": "it is sunny"}, "done": True}]))
        bad = [{"message": {"content": "", "tool_calls": [{"function": {"name": "get_weather", "arguments": "{city"}}]}, "done": True}]
        self.assertIn("tool_args_invalid", self.sig(req, bad))
        unk = [{"message": {"content": "", "tool_calls": [{"function": {"name": "rm_rf", "arguments": {}}}]}, "done": True}]
        self.assertIn("unknown_tool", self.sig(req, unk))
        good = [{"message": {"content": "", "tool_calls": [{"function": {"name": "get_weather", "arguments": {"city": "x"}}}]}, "done": True}]
        self.assertEqual(self.sig(req, good), [])

    def test_score_normalisation(self):
        n = Q.normalise_score
        self.assertEqual((n(1), n(-1), n(0), n(0.5)), (1.0, -1.0, 0.0, 0.5))
        self.assertEqual((n(5), n(3), n(1, "1-5"), n(4, "1-5")), (1.0, 0.0, -1.0, 0.5))
        self.assertIsNone(n(7))
        self.assertIsNone(n(-2))
        self.assertIsNone(n("x"))
        self.assertIsNone(n(0, "1-5"))


def mini_app(tracker, reply=None, status=200, media="application/x-ndjson"):
    """A stand-in front: the real middleware and routes around a handler that streams a canned answer."""
    app = FastAPI()
    Q.register_routes(app, tracker)
    app.add_middleware(Q.QualityMiddleware, tracker=tracker)
    calls = []

    async def handler(request: Request):
        body = await request.json()
        calls.append(body)
        request.state.route_device = "server:raider"
        request.state.tried = {"http://192.168.1.68:11435"}
        data = reply(body) if callable(reply) else (reply or nd({"model": body.get("model"), "message": {"content": "hi!"},
                                                               "done": True, "eval_count": 10, "eval_duration": 500_000_000}))
        if status >= 400:
            return JSONResponse(json.loads(data), status_code=status)

        async def gen():
            for i in range(0, len(data), 16):
                yield data[i:i + 16]
        return StreamingResponse(gen(), media_type=media)

    for p in Q.CHAT_PATHS + Q.EMBED_PATHS:
        app.post(p)(handler)
    app.state.calls = calls
    return app


def rows(db, where="1=1", args=()):
    with sqlite3.connect(db) as c:
        c.row_factory = sqlite3.Row
        return [dict(r) for r in c.execute(f"SELECT * FROM requests WHERE {where} ORDER BY ts", args)]


class TrackerCase(unittest.TestCase):
    env = {}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.tmp.name, "quality.db")
        self.patch = mock.patch.dict(os.environ, {"FLEET_QUALITY_TRACK": "1", **self.env})
        self.patch.start()
        self.t = Q.QualityTracker(self.db)

    def tearDown(self):
        self.t.stop()
        self.patch.stop()
        self.tmp.cleanup()

    def call(self, app, path, body, headers=None):
        async def go():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://front") as c:
                return await c.post(path, json=body, headers=headers or {})
        r = asyncio.run(go())
        self.assertTrue(self.t.flush())
        return r


class TestCapture(TrackerCase):
    def test_row_header_and_no_secrets(self):
        app = mini_app(self.t)
        body = {"model": "qwen3:4b", "messages": [{"role": "system", "content": "sys prompt"},
                                                  {"role": "user", "content": "hello", "images": [IMG]}]}
        r = self.call(app, "/api/chat", body, {"Authorization": "Bearer " + SECRET, "X-Fleet-Client": "hermes-donna",
                                               "User-Agent": "hermes/1.0", "X-Api-Key": SECRET})
        self.assertEqual(r.status_code, 200)
        rid = r.headers["x-fleet-request-id"]
        self.assertRegex(rid, r"^[0-9a-f]{32}$")
        self.assertEqual(app.state.calls[0], body)                     # the handler saw the exact body
        (row,) = rows(self.db)
        self.assertEqual(row["id"], rid)
        self.assertEqual((row["route"], row["model_requested"], row["caller"], row["host"], row["task_kind"]),
                         ("/api/chat", "qwen3:4b", "hermes-donna", "server:raider", "vision"))
        self.assertEqual((row["system_text"], row["prompt_text"], row["output_text"]), ("sys prompt", "hello", "hi!"))
        self.assertEqual((row["image_count"], row["retried"], row["auto_ok"], row["status"]), (1, 1, 1, 200))
        self.assertEqual(row["tok_s"], 20.0)
        self.assertIsNotNone(row["ttft_ms"])
        self.assertEqual(stat.S_IMODE(os.stat(self.db).st_mode), 0o600)
        self.t.stop()
        for suffix in ("", "-wal", "-shm"):
            if os.path.exists(self.db + suffix):
                blob = open(self.db + suffix, "rb").read()
                self.assertNotIn(SECRET.encode(), blob)
                self.assertNotIn(IMG.encode(), blob)
                self.assertNotIn(b"Bearer", blob)

    def test_text_capped(self):
        with mock.patch.dict(os.environ, {"FLEET_QUALITY_MAX_TEXT": "100"}):
            t2 = Q.QualityTracker(os.path.join(self.tmp.name, "cap.db"))
        try:
            app = mini_app(t2, reply=nd({"message": {"content": "y" * 5000}, "done": True}))

            async def go():
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://f") as c:
                    await c.post("/api/chat", json={"model": "m", "messages": [{"role": "user", "content": "x" * 5000}]})
            asyncio.run(go())
            t2.flush()
            (row,) = rows(t2.db_path)
            self.assertLess(len(row["prompt_text"]), 130)
            self.assertLess(len(row["output_text"]), 130)
            self.assertEqual((row["prompt_chars"], row["output_chars"]), (5000, 5000))
        finally:
            t2.stop()

    def test_public_client_hash_only(self):
        app = mini_app(self.t)
        self.call(app, "/api/chat", {"model": "m", "messages": [{"role": "user", "content": "private question"}]},
                  {"cf-connecting-ip": "203.0.113.9", "cf-ray": "abc"})
        (row,) = rows(self.db)
        self.assertEqual(row["public"], 1)
        self.assertIsNone(row["prompt_text"])
        self.assertIsNone(row["output_text"])
        self.assertTrue(row["prompt_hash"] and row["output_hash"])
        self.assertTrue(row["client_ip"].startswith("cf:"))
        self.assertNotIn("203.0.113.9", json.dumps(row))

    def test_openai_stream_and_error_rows(self):
        app = mini_app(self.t, reply=sse({"model": "m", "choices": [{"delta": {"content": "ok"}}]},
                                         {"choices": [{"delta": {}, "finish_reason": "length"}]}), media="text/event-stream")
        self.call(app, "/v1/chat/completions", {"model": "m", "stream": True, "messages": [{"role": "user", "content": "a"}]})
        bad = mini_app(self.t, reply=json.dumps({"error": "model not found"}).encode(), status=404)
        r = self.call(bad, "/api/generate", {"model": "nope", "prompt": "b"})
        self.assertIn("x-fleet-request-id", r.headers)
        a, b = rows(self.db)
        self.assertEqual((a["finish_reason"], json.loads(a["signals"]), a["auto_ok"]), ("length", ["truncated"], 0))
        self.assertEqual((b["status"], b["error"], json.loads(b["signals"])), (404, "model not found", ["error"]))

    def test_embeddings_tracked_without_text(self):
        app = mini_app(self.t, reply=json.dumps({"embeddings": [[0.1, 0.2]]}).encode())
        self.call(app, "/api/embed", {"model": "e", "input": ["secret document text"]})
        (row,) = rows(self.db)
        self.assertEqual((row["task_kind"], row["auto_ok"]), ("embedding", 1))
        self.assertIsNone(row["prompt_text"])

    def test_skip_hops_and_judge(self):
        app = mini_app(self.t)
        r1 = self.call(app, "/api/chat", {"model": "m", "messages": []}, {"x-fleet-hop": "1"})
        r2 = self.call(app, "/api/chat", {"model": "m", "messages": []}, {"x-fleet-quality": "off"})
        self.assertNotIn("x-fleet-request-id", r1.headers)
        self.assertNotIn("x-fleet-request-id", r2.headers)
        self.assertFalse(os.path.exists(self.db))   # nothing tracked yet: the DB file is created on the first row

    def test_implicit_retry(self):
        app = mini_app(self.t, reply=nd({"message": {"content": ""}, "done": True}))
        body = {"model": "m", "messages": [{"role": "user", "content": "same question"}]}
        first = self.call(app, "/api/chat", body, {"X-Fleet-Client": "bot"}).headers["x-fleet-request-id"]
        other = self.call(app, "/api/chat", body, {"X-Fleet-Client": "someone-else"}).headers["x-fleet-request-id"]
        second = self.call(app, "/api/chat", body, {"X-Fleet-Client": "bot"}).headers["x-fleet-request-id"]
        by = {r["id"]: r for r in rows(self.db)}
        self.assertEqual(by[first]["retried_by"], second)
        self.assertIn("implicit_retry", json.loads(by[first]["signals"]))
        self.assertIsNone(by[other]["retried_by"])
        self.assertIsNone(by[second]["retried_by"])

    def test_abandoned_request_written_after_its_resend(self):
        """Rows are written when they end: the abandoned first try can land after the re-send that replaced it."""
        body = json.dumps({"model": "m", "messages": [{"role": "user", "content": "slow one"}]}).encode()
        now, mono = time.time(), time.monotonic()

        def cap(rid, ts, chunks):
            return {"id": rid, "ts": ts, "t0": mono, "path": "/api/chat", "body": body, "headers": {"x-fleet-client": "bot"},
                    "client_ip": "1.2.3.4", "chunks": chunks, "status": 200, "end_at": mono + 1, "state": {}}
        resend = "b" * 32
        first = "a" * 32
        self.t.submit(cap(resend, now, [(mono, nd({"message": {"content": "ok"}, "done": True}))]))
        self.t.submit(cap(first, now - 30, [(mono, nd({"message": {"content": "par"}, "done": False}))]))
        self.assertTrue(self.t.flush())
        by = {r["id"]: r for r in rows(self.db)}
        self.assertEqual(by[first]["retried_by"], resend)
        self.assertIn("implicit_retry", json.loads(by[first]["signals"]))
        self.assertEqual(by[resend]["auto_ok"], 1)

    def test_retry_window(self):
        app = mini_app(self.t)
        body = {"model": "m", "messages": [{"role": "user", "content": "q"}]}
        first = self.call(app, "/api/chat", body).headers["x-fleet-request-id"]
        with sqlite3.connect(self.db) as c:
            c.execute("UPDATE requests SET ts=ts-500 WHERE id=?", (first,))
        self.call(app, "/api/chat", body)
        self.assertIsNone(rows(self.db, "id=?", (first,))[0]["retried_by"])


class TestFeedback(TrackerCase):
    def test_feedback_roundtrip(self):
        app = mini_app(self.t)
        rid = self.call(app, "/api/chat", {"model": "m", "messages": [{"role": "user", "content": "q"}]}).headers["x-fleet-request-id"]
        r = self.call(app, "/fleet/feedback", {"request_id": rid, "score": 5, "note": "great"})
        self.assertEqual(r.json(), {"ok": True, "request_id": rid, "score": 1.0})
        self.call(app, "/fleet/feedback", {"request_id": rid, "score": 2, "scale": "1-5"})
        row = rows(self.db)[0]
        self.assertEqual((row["feedback_n"], row["feedback_score"]), (2, 0.25))
        self.assertEqual(self.call(app, "/fleet/feedback", {"request_id": "nope", "score": 1}).status_code, 400)
        self.assertEqual(self.call(app, "/fleet/feedback", {"request_id": rid, "score": 9}).status_code, 400)
        pub = self.call(app, "/fleet/feedback", {"request_id": rid, "score": 1}, {"cf-ray": "x"})
        self.assertEqual(pub.status_code, 403)
        with sqlite3.connect(self.db) as c:
            self.assertEqual(c.execute("SELECT note FROM feedback ORDER BY id").fetchall(), [("great",), (None,)])

    def test_summary_endpoint_and_cli(self):
        ok = mini_app(self.t)
        empty = mini_app(self.t, reply=nd({"message": {"content": ""}, "done": True}))
        for i in range(3):
            self.call(ok, "/api/chat", {"model": "good", "messages": [{"role": "user", "content": f"q{i}"}]})
            self.call(empty, "/api/chat", {"model": "bad", "messages": [{"role": "user", "content": f"z{i}"}]})
        async def get():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=ok), base_url="http://f") as c:
                return await c.get("/fleet/quality/summary?days=1")
        s = asyncio.run(get()).json()
        self.assertEqual(s["total"]["n"], 6)
        self.assertEqual(s["best_by_kind"]["chat"]["model"], "good")
        self.assertEqual(s["failures"][0], {"signal": "empty_output", "n": 3})
        self.assertEqual(s["by_host"][0]["host"], "server:raider")
        self.t.flush()
        out = subprocess.run([sys.executable, os.path.join(ROOT, "tools", "quality_report.py"), "--db", self.db, "--days", "1"],
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("good", out.stdout)
        self.assertIn("empty_output", out.stdout)
        js = subprocess.run([sys.executable, os.path.join(ROOT, "tools", "quality_report.py"), "--db", self.db, "--json"],
                            capture_output=True, text=True, timeout=60)
        self.assertEqual(json.loads(js.stdout)["total"]["n"], 6)


class TestRetention(TrackerCase):
    def test_prune(self):
        app = mini_app(self.t)
        old = self.call(app, "/api/chat", {"model": "m", "messages": [{"role": "user", "content": "old"}]}).headers["x-fleet-request-id"]
        self.call(app, "/fleet/feedback", {"request_id": old, "score": 1})
        new = self.call(app, "/api/chat", {"model": "m", "messages": [{"role": "user", "content": "new"}]}).headers["x-fleet-request-id"]
        with sqlite3.connect(self.db) as c:
            c.execute("UPDATE requests SET ts=ts-31*86400 WHERE id=?", (old,))
            c.execute("UPDATE feedback SET ts=ts-31*86400")
        self.t.prune_now()
        self.t.flush()
        self.assertEqual([r["id"] for r in rows(self.db)], [new])
        with sqlite3.connect(self.db) as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM feedback").fetchone()[0], 0)


class TestOffSwitches(unittest.TestCase):
    def test_track_off_and_text_off(self):
        with tempfile.TemporaryDirectory() as d:
            with mock.patch.dict(os.environ, {"FLEET_QUALITY_TRACK": "0"}):
                t = Q.QualityTracker(os.path.join(d, "off.db"))
            app = mini_app(t)

            async def go(app):
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://f") as c:
                    return await c.post("/api/chat", json={"model": "m", "messages": [{"role": "user", "content": "q"}]})
            self.assertNotIn("x-fleet-request-id", asyncio.run(go(app)).headers)
            self.assertFalse(os.path.exists(os.path.join(d, "off.db")))
            with mock.patch.dict(os.environ, {"FLEET_QUALITY_STORE_TEXT": "0"}):
                t2 = Q.QualityTracker(os.path.join(d, "notext.db"))
            try:
                asyncio.run(go(mini_app(t2)))
                t2.flush()
                (row,) = rows(t2.db_path)
                self.assertIsNone(row["prompt_text"])
                self.assertIsNone(row["output_text"])
                self.assertTrue(row["prompt_hash"])
            finally:
                t2.stop()

    def test_judge(self):
        with tempfile.TemporaryDirectory() as d:
            with mock.patch.dict(os.environ, {"FLEET_QUALITY_JUDGE_SAMPLE": "1.0"}):
                t = Q.QualityTracker(os.path.join(d, "j.db"))
            try:
                with mock.patch.object(Q.QualityTracker, "judge_once", return_value=(4, "fine")):
                    app = mini_app(t)

                    async def go():
                        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://f") as c:
                            return await c.post("/api/chat", json={"model": "m", "messages": [{"role": "user", "content": "q"}]})
                    asyncio.run(go())
                    for _ in range(50):
                        t.flush()
                        r = rows(t.db_path)
                        if r and r[0]["judge_score"] is not None:
                            break
                        time.sleep(0.05)
                self.assertEqual((r[0]["judge_score"], r[0]["judge_note"]), (4.0, "fine"))
            finally:
                t.stop()

    def test_judge_default_off(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("FLEET_QUALITY_JUDGE_SAMPLE", None)
            with tempfile.TemporaryDirectory() as d:
                t = Q.QualityTracker(os.path.join(d, "x.db"))
                try:
                    self.assertEqual(t.judge_sample, 0.0)
                    self.assertEqual([th.name for th in t._threads], ["fleet-quality-writer"])
                finally:
                    t.stop()


# ------------------------------------------------------------------ the real front (pytest fixtures)

def test_front_records_quality_rows(monkeypatch, tmp_path):
    from tests import inproc_front as F
    peer = F.FakeHost("vulcan-g1", {"qwen3:0.6b": 500_000_000})
    app, state, db = F.build(monkeypatch, tmp_path, [{"name": "vulcan-g1", "url": peer.url, "slots": 2}])

    async def go():
        await F.start(app, state, wait_for=("vulcan-g1",))
        try:
            async with F.client(app) as c:
                r = await c.post("/api/chat", json={"model": "qwen3:0.6b", "stream": False,
                                                    "messages": [{"role": "user", "content": "who are you?"}]},
                                 headers={"Authorization": "Bearer " + SECRET, "X-Fleet-Client": "test-bot"})
                fb = await c.post("/fleet/feedback", json={"request_id": r.headers.get("x-fleet-request-id"), "score": -1})
                return r, fb
        finally:
            await F.stop(state)

    try:
        r, fb = asyncio.run(go())
    finally:
        peer.close()
    assert r.status_code == 200, r.text
    assert fb.status_code == 200, fb.text
    q = state["quality"]
    assert q.flush()
    assert q.db_path == str(tmp_path / "quality.db")
    (row,) = rows(q.db_path)
    assert row["id"] == r.headers["x-fleet-request-id"]
    assert row["output_text"] == "vulcan-g1" and row["prompt_text"] == "who are you?"
    assert row["host"] == "server:vulcan-g1" and row["caller"] == "test-bot" and row["auto_ok"] == 1
    assert row["feedback_score"] == -1.0
    q.stop()
    for suffix in ("", "-wal"):
        p = q.db_path + suffix
        if os.path.exists(p):
            assert SECRET.encode() not in open(p, "rb").read()


if __name__ == "__main__":
    unittest.main()
