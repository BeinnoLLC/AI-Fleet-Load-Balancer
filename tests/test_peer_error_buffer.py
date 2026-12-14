"""A peer's 429/503 body is read to spot a site refusal, then handed on intact (no 500, no hang).

Real httpx responses (MockTransport streams), plus a real front in front of a fake peer.
"""
import asyncio
import gzip
import json

import httpx
import pytest

import ollama_front
from tests import inproc_front as F


class TrackedStream(httpx.AsyncByteStream):
    def __init__(self, chunks, fail_after=None):
        self.chunks, self.fail_after, self.closed = chunks, fail_after, False

    async def __aiter__(self):
        for i, c in enumerate(self.chunks):
            if self.fail_after is not None and i >= self.fail_after:
                raise httpx.ReadError("peer hung up")
            yield c

    async def aclose(self):
        self.closed = True


async def stream_response(status, headers, chunks, **kw):
    stream = TrackedStream(chunks, **kw)

    def handler(request):
        return httpx.Response(status, headers=headers, stream=stream)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        resp = await c.send(c.build_request("POST", "http://peer/api/chat"), stream=True)
        return resp, stream


def test_ordinary_503_passes_through_with_its_body_and_headers():
    body = json.dumps({"error": "model runner crashed"}).encode()

    async def go():
        resp, stream = await stream_response(503, {"content-length": str(len(body)), "retry-after": "3", "x-peer": "a"},
                                             [body[:10], body[10:]])
        out, raw = await ollama_front._buffer_peer_error(resp)
        return out, raw, stream
    out, raw, stream = asyncio.run(go())
    assert raw == body and out.content == body and out.status_code == 503
    assert out.headers["retry-after"] == "3" and out.headers["x-peer"] == "a"
    assert out.headers["content-length"] == str(len(body))
    assert stream.closed


def test_body_larger_than_the_cap_is_capped_with_a_consistent_length():
    big = b"x" * 200_000

    async def go():
        resp, stream = await stream_response(503, {"content-length": str(len(big))}, [big[i:i + 8192] for i in range(0, len(big), 8192)])
        return (*await ollama_front._buffer_peer_error(resp), stream)
    out, raw, stream = asyncio.run(go())
    cap = ollama_front.PEER_ERROR_DRAIN_CAP
    assert len(raw) == cap == len(out.content)
    assert out.headers["content-length"] == str(cap)            # never the original 200000
    assert "transfer-encoding" not in out.headers
    assert stream.closed


def test_encoded_body_is_decoded_and_the_encoding_headers_dropped():
    plain = json.dumps({"error": "no PC available for this request"}).encode()
    z = gzip.compress(plain)

    async def go():
        resp, stream = await stream_response(503, {"content-encoding": "gzip", "content-length": str(len(z)), "x-k": "v"}, [z])
        return await ollama_front._buffer_peer_error(resp)
    out, raw = asyncio.run(go())
    assert raw == plain and out.content == plain                # decoded, so the refusal wording is readable
    assert "content-encoding" not in out.headers and out.headers["content-length"] == str(len(plain))
    assert out.headers["x-k"] == "v"


def test_upstream_is_closed_even_when_the_read_fails():
    async def go():
        resp, stream = await stream_response(503, {}, [b"abc", b"def"], fail_after=1)
        with pytest.raises(httpx.ReadError):
            await ollama_front._buffer_peer_error(resp)
        return stream
    assert asyncio.run(go()).closed


def _hub(monkeypatch, tmp_path, fail_body):
    peer = F.FakeHost("vulcan-g1", {"qwen3:0.6b": 500_000_000}, refuse={"qwen3:0.6b"}, fail_body=fail_body)
    app, state, db = F.build(monkeypatch, tmp_path, [{"name": "vulcan-g1", "url": peer.url, "slots": 2}])
    return app, state, peer


def test_front_passes_an_ordinary_503_through_not_a_500(monkeypatch, tmp_path):
    app, state, peer = _hub(monkeypatch, tmp_path, {"error": "model runner crashed"})

    async def go():
        await F.start(app, state, wait_for=("vulcan-g1",))
        try:
            async with F.client(app) as c:
                return await c.post("/api/chat", json={"model": "qwen3:0.6b", "messages": [{"role": "user", "content": "hi"}]})
        finally:
            await F.stop(state)
    try:
        r = asyncio.run(go())
    finally:
        peer.close()
    assert r.status_code == 503 and r.json() == {"error": "model runner crashed"}
    assert r.headers["retry-after"] == "3"


def test_front_does_not_truncate_with_a_full_length_header_on_a_big_503(monkeypatch, tmp_path):
    app, state, peer = _hub(monkeypatch, tmp_path, {"error": "y" * 200_000})

    async def go():
        await F.start(app, state, wait_for=("vulcan-g1",))
        try:
            async with F.client(app) as c:
                return await asyncio.wait_for(
                    c.post("/api/chat", json={"model": "qwen3:0.6b", "messages": [{"role": "user", "content": "hi"}]}), 20)
        finally:
            await F.stop(state)
    try:
        r = asyncio.run(go())
    finally:
        peer.close()
    assert r.status_code == 503                                  # no TypeError -> 500, no client hang
    assert 0 < len(r.content) <= ollama_front.PEER_ERROR_DRAIN_CAP
    assert "content-length" not in r.headers or int(r.headers["content-length"]) == len(r.content)
