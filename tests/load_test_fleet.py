"""Load test: the real front in front of a mock Ollama, plus a dead peer.

Run: python tests/load_test_fleet.py   (exit code 0 = pass). Prints a JSON summary.
"""
import asyncio
import json
import os
import socket
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


MOCK, FRONT = free_port(), free_port()
SLOTS = 2
DELAY = float(os.environ.get("LOAD_DELAY_S", "0.6"))
tmp = tempfile.mkdtemp(prefix="fleetlb-")
hosts = os.path.join(tmp, "fleet_hosts.json")
with open(hosts, "w") as fh:
    # Desktop activity must not yield this synthetic backend during the burst.
    json.dump([{"name": "self", "url": f"http://127.0.0.1:{FRONT}", "slots": SLOTS,
                "user_yield": {"enabled": False}},
               {"name": "deadpeer", "url": "http://192.0.2.1:11435", "slots": 2}], fh)
os.environ.update(OLLAMA_UPSTREAM=f"http://127.0.0.1:{MOCK}", ENABLE_GPU_ROUTE="1",
                  FLEET_HOSTS_FILE=hosts, JEV_EVENT_DB=os.path.join(tmp, "events.db"),
                  GPU_LEASE_FILE=os.path.join(tmp, "lease.json"),
                  JEV_QUEUE_MAX_WAIT="30", JEV_V1_MAX_WAIT="30", FLEET_PROBE_INTERVAL_S="0.5",
                  FLEET_PROBE_TIMEOUT_S="0.5", GPU_POLL_INTERVAL="1", FLEET_QUEUE_MAX="12",
                  FLEET_QUEUE_MAX_PER_CLIENT="12", JEV_PORT=str(FRONT), FLEET_LB_CONFIG=os.path.join(tmp, "none.json"))

import uvicorn  # noqa: E402
from fastapi import FastAPI, Request  # noqa: E402
from fastapi.responses import StreamingResponse  # noqa: E402

mock = FastAPI()
live = {"now": 0, "max": 0, "order": []}


@mock.get("/api/ps")
async def ps():
    return {"models": [{"name": "glm-4.7-flash:latest-ctx64k"}]}


@mock.post("/api/chat")
async def chat(request: Request):
    body = await request.json()
    tag = request.headers.get("x-test-id", "?")

    async def gen():
        live["now"] += 1
        live["max"] = max(live["max"], live["now"])
        live["order"].append(tag)
        try:
            if body.get("hang"):
                await asyncio.sleep(3600)
            for i in range(3):
                await asyncio.sleep(DELAY / 3)
                yield (json.dumps({"message": {"content": f"t{i}"}, "done": False}) + "\n").encode()
            yield (json.dumps({"done": True, "eval_count": 3, "eval_duration": 1e9}) + "\n").encode()
        finally:
            live["now"] -= 1
    return StreamingResponse(gen(), media_type="application/x-ndjson")


@mock.api_route("/{p:path}", methods=["GET", "POST"])
async def anything(p: str):
    return {"models": []}


def serve(app, port):
    cfg = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    srv = uvicorn.Server(cfg)
    threading.Thread(target=srv.run, daemon=True).start()
    for _ in range(400):
        if srv.started:
            return srv
        time.sleep(0.05)
    raise SystemExit("server did not start")


async def main():
    import httpx
    serve(mock, MOCK)
    import ollama_front
    serve(ollama_front.app, FRONT)
    await asyncio.sleep(2.5)  # let probes mark the dead peer down
    base = f"http://127.0.0.1:{FRONT}"
    out, ok = {}, True
    async with httpx.AsyncClient(timeout=60) as c:
        # 1) 10 concurrent requests against 2 slots: all must queue and finish, never 503
        async def one(i, prio="normal", client=None):
            hdr = {"x-test-id": f"r{i}", "x-fleet-priority": prio}
            if client:
                hdr["x-fleet-client"] = client
            t = time.monotonic()
            r = await c.post(f"{base}/api/chat", headers=hdr,
                             json={"model": "glm-4.7-flash", "stream": True, "messages": [{"role": "user", "content": "hi"}]})
            return r.status_code, round(time.monotonic() - t, 2), r.text.count("\n")
        res = await asyncio.gather(*(one(i, client=f"c{i % 3}") for i in range(10)))
        codes = [r[0] for r in res]
        out["burst_10_over_2_slots"] = {"codes": codes, "max_backend_concurrency": live["max"],
                                        "latencies_s": sorted(r[1] for r in res)}
        ok &= codes == [200] * 10 and live["max"] <= SLOTS and all(r[2] >= 4 for r in res)

        # 2) priority: occupy both slots, queue background then interactive; interactive must go first
        live["order"].clear()
        hold = [asyncio.ensure_future(one(100 + i)) for i in range(SLOTS)]
        await asyncio.sleep(0.15)
        bg = asyncio.ensure_future(one("bg", "background", "cron"))
        await asyncio.sleep(0.05)
        ia = asyncio.ensure_future(one("ia", "interactive", "voice"))
        await asyncio.gather(*hold, bg, ia)
        order = [t for t in live["order"] if t in ("rbg", "ria")]
        out["priority_order"] = order
        ok &= order == ["ria", "rbg"]

        # 3) honest health/status with the dead peer
        h = (await c.get(f"{base}/health")).json()
        st = (await c.get(f"{base}/status")).json()
        out["health"] = h
        states = {x["name"]: x["state"] for x in st["hosts"]}
        out["status_hosts"] = states
        out["status_detail"] = st["hosts"]
        out["queue_counters"] = st["queue"]["counters"]
        ok &= h["status"] == "degraded" and states.get("deadpeer") == "down" and states.get("self") == "up"

        # 4) queue full -> 503 with Retry-After (12 queue + 2 slots, send 20 slow ones)
        res = await asyncio.gather(*(one(200 + i, client=f"q{i}") for i in range(20)))
        shed = [r for r in res if r[0] == 503]
        out["overflow_20"] = {"ok": sum(1 for r in res if r[0] == 200), "shed_503": len(shed)}
        ok &= len(shed) >= 1 and sum(1 for r in res if r[0] == 200) >= 14

        # 5) wedge: backend accepts but never sends a byte -> slot freed at the first-byte timeout, host flagged
        os.environ["JEV_PROXY_READ_TIMEOUT"] = "1.5"
        t = time.monotonic()
        try:
            await c.post(f"{base}/api/chat", headers={"x-test-id": "hang"},
                         json={"model": "glm-4.7-flash", "stream": True, "hang": True, "messages": []})
        except Exception:
            pass
        wedge_s = round(time.monotonic() - t, 2)
        st = (await c.get(f"{base}/status")).json()
        me = next(x for x in st["hosts"] if x["name"] == "self")
        out["wedge"] = {"released_after_s": wedge_s, "self_state": me["state"],
                        "reached_backend": "hang" in live["order"],
                        "opened_by_timeout": me["opened_by_timeout"], "inflight": me["inflight"]}
        ok &= "hang" in live["order"] and wedge_s < 5 and me["state"] == "down" and me["inflight"] == 0
        os.environ["JEV_PROXY_READ_TIMEOUT"] = "300"

        r = await c.post(f"{base}/api/chat", headers={"x-test-id": "ra"},
                         json={"model": "glm-4.7-flash", "stream": True, "messages": []})
        ok &= r.status_code == 200
        st = (await c.get(f"{base}/status")).json()
        out["after_wedge_request"] = {"code": r.status_code,
                                      "self_state": next(x for x in st["hosts"] if x["name"] == "self")["state"]}
    print(json.dumps(out, indent=1))
    return ok


if __name__ == "__main__":
    good = asyncio.run(main())
    print("PASS" if good else "FAIL")
    sys.exit(0 if good else 1)
