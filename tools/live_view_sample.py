#!/usr/bin/env python3
"""Synthetic SAMPLE data for the Live tab, for screenshots and local demos only.

Run next to a staging front:
    FLEET_STAGING=1 FRONT_PORT=11599 .venv/bin/python ollama_front.py &
    .venv/bin/python tools/live_view_sample.py --front http://127.0.0.1:11599 --port 11598
and open http://127.0.0.1:11598/gpu#live

The server proxies everything to the real front except /gpu/overview, /gpu/devices and
/fleet/live, which it answers from a small deterministic simulation. /fleet/live is built
by the real fleet_live_view.build() from a throwaway events database, so the endpoint code is
what draws the picture; only the inputs are synthetic. Every payload carries "sample": true
and the page shows a SAMPLE DATA banner. Nothing here talks to the fleet.
"""
import argparse
import json
import os
import random
import sqlite3
import tempfile
import threading
import sys
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import device_tests
import fleet_live_view
from dashboard_api import route_event
from dashboard_page import DASHBOARD_HTML
from event_log import EventLog

HOSTS = [  # name, device url, slots, GPU, loaded models, tok/s median
    ("Raider", 4, [("NVIDIA GeForce RTX 4090", 24564, 61, 38)], 58),
    ("Vulcan g0", 2, [("NVIDIA GeForce RTX 3060", 12288, 66, 71)], 47),
    ("Vulcan g1", 2, [("NVIDIA GeForce RTX 3060", 12288, 72, 64)], 44),
    ("Sonic", 2, [("NVIDIA GeForce GTX 1660 Super", 6144, 58, 52)], 31),
    ("Acasia VM", 2, [], None),
]
MODELS = ["glm-4.7-flash", "qwen3:8b", "llama3.2:3b", "gemma3:1b", "qwen3.5:9b", "nomic-embed-text"]
CLIENTS = ["hermes-root", "hermes-sp", "beinno-api", "codex-review", "10.0.0.x|python-httpx"]
T0 = time.time() - 90
STEP = 0.25


def simulate(now):
    """Deterministic request timeline: arrivals, per-host slot limits, 20 s queue timeout."""
    rng = random.Random(11)
    reqs, t, i = [], T0, 0
    while t < now:
        t += rng.uniform(0.8, 2.4)
        model = rng.choice(MODELS[:4] if rng.random() < .8 else MODELS)
        pinned = rng.choice([0, 0, 1, 1, 2, 3, 3, 4]) if rng.random() < .75 else None
        reqs.append({"id": f"sample-{i:04d}", "arr": t, "model": model, "client": rng.choice(CLIENTS),
                     "host": pinned, "dur": rng.uniform(8, 26), "prio": rng.choice(["interactive", "normal", "normal", "background"]),
                     "cold": rng.random() < .18, "rr": rng.random() < .05, "assign_after": rng.uniform(1.5, 4.5), "state": "new"})
        i += 1
    slots = [h[1] for h in HOSTS]
    running = {k: [] for k in range(len(HOSTS))}
    events = []
    clock = T0
    while clock < now:
        clock += STEP
        for r in reqs:
            if r["state"] == "run" and clock >= r["end"]:
                running[r["h"]].remove(r)
                r["state"] = "done"
                events.append((r["end"], "finished", r))
        for r in reqs:
            if r["state"] == "new" and clock >= r["arr"]:
                r["state"] = "queued"
                events.append((r["arr"], "queued", r))
        for r in sorted((x for x in reqs if x["state"] == "queued"), key=lambda x: x["arr"]):
            if r["host"] is None and clock - r["arr"] >= r["assign_after"]:   # front picks a GPU; the request now waits there
                load = lambda k: (len(running[k]) + sum(1 for x in reqs if x["state"] == "queued" and x["host"] == k)) / slots[k]
                r["host"] = min(range(len(HOSTS)), key=lambda k: (load(k), k))
            targets = [r["host"]] if r["host"] is not None else list(range(len(HOSTS)))
            free = [k for k in targets if len(running[k]) < slots[k]]
            if free and not (r["host"] is None and clock - r["arr"] < .6):
                k = min(free, key=lambda k: (len(running[k]) / slots[k], k))
                r.update(state="run", h=k, start=clock, end=clock + r["dur"])
                running[k].append(r)
                events.append((clock, "routed", r))
                events.append((clock, "started", r))
            elif clock - r["arr"] > 20:
                r["state"] = "shed"
                events.append((clock, "shed", r))
    return reqs, events, running


def write_db(path, reqs, events, now):
    if os.path.exists(path):
        os.remove(path)
    log = EventLog(path)
    conn = log._conn
    def at(ts, kind, **f):
        cur = log.log(kind, **f)
        conn.execute("UPDATE events SET ts=?, ts_iso=? WHERE id=?", (ts, "sample", cur))
        conn.commit()
    for ts, what, r in sorted(events, key=lambda e: e[0]):
        host = HOSTS[r["h"]][0] if "h" in r else None
        dev = "server:" + host if host else None
        if what == "shed":
            at(ts, "route", model=r["model"], why=json.dumps({"request_id": r["id"], "state": "error", "queued_at": r["arr"], "model": r["model"]}))
            at(ts + .01, "routing", chosen_upstream="shed", model=r["model"], client=r["client"],
               why="all capable GPUs stayed full for 20s (queue wait limit); sample decision")
            continue
        prev = "server:" + HOSTS[(r["h"] + 1) % len(HOSTS)][0] if r["rr"] and "h" in r else None
        if what == "routed" and prev:
            at(ts - .05, "route", model=r["model"], why=json.dumps({"request_id": r["id"], "state": "error", "device": prev,
                                                                   "queued_at": r["arr"], "model": r["model"]}))
            at(ts - .04, "routing", chosen_upstream="failover", client=r["client"],
               why=prev.split(":")[1] + " could not serve (peer error before first byte); retrying on another host")
        data = {"request_id": r["id"], "model": r["model"], "state": what, "device": dev, "gpu_index": 0 if dev else None,
                "fallback_from": prev, "queued_at": r["arr"], "started_at": r.get("start") if what in ("started", "finished") else None,
                "finished_at": r.get("end") if what == "finished" else None}
        if what == "finished":
            data["latency_ms"] = round((r["end"] - r["start"]) * 1000)
        at(ts, "route", model=r["model"], why=json.dumps(data))
        if what == "routed":
            why = ("model already loaded there (/api/ps) with a free slot" if not r["cold"] else
                   "cold load: model not resident, " + host + " had the most free VRAM")
            at(ts - .02, "routing", chosen_upstream="http://sample-%d:11434" % r["h"], model=r["model"], client=r["client"], why=why)
    # Modelled on a real production case: queued/routed/started all logged with device null and never finished.
    ghost = "b50e642e38c24697ac2b6b650c94fc00"
    for i, st in enumerate(("queued", "routed", "started")):
        at(now - 70 + i, "route", model="qwen3:0.6b", why=json.dumps({"request_id": ghost, "model": "qwen3:0.6b", "state": st, "device": None,
                                                                    "queued_at": now - 70, "started_at": now - 68 if st == "started" else None}))
    for i, st in enumerate(("queued", "routed", "started")):   # same shape, but 15 minutes old: expired
        at(now - 900 + i, "route", model="llama3.2:3b", why=json.dumps({"request_id": "old-" + "ab" * 14, "model": "llama3.2:3b", "state": st, "device": None,
                                                                      "queued_at": now - 900, "started_at": now - 898 if st == "started" else None}))
    log.close()


def sample_payloads(db_path):
    now = time.time()
    reqs, events, running = simulate(now)
    write_db(db_path, reqs, events, now)
    urls = {"http://sample-%d:11434" % k: h[0] for k, h in enumerate(HOSTS)}
    name_of = lambda u: urls.get(u.rstrip("/"), "host")
    mono = time.monotonic()

    class Fut:
        def done(self): return False
    class W:
        pass
    waiters = []
    for r in sorted((x for x in reqs if x["state"] == "queued"), key=lambda x: x["arr"]):
        w = W()
        w.url = "http://sample-%d:11434" % r["host"] if r["host"] is not None else ""
        w.priority = {"interactive": 0, "normal": 1, "background": 2}[r["prio"]]
        w.client, w.enq, w.fut = r["client"], r["arr"] - fleet_live_view.WALL_OFFSET, Fut()
        waiters.append(w)
    class Q:
        _waiters = waiters
        def snapshot(self): return {"limits": {"max_total": 64, "max_per_client": 16}, "counters": {}, "wait_s_last_500": {}}
    class Hosts:
        def load(self): return [{"url": u, "name": n, "device_id": "server:" + n} for u, n in urls.items()]
    class G:
        hosts = Hosts()
        inflight = {u: [mono - (now - r["start"]) for r in running[k]] for k, u in enumerate(urls)}
    view = {"hosts": [{"name": h[0], "url": "http://sample-%d:11434" % k, "state": "up", "inflight": len(running[k]),
                       "slots": h[1], "queued": sum(1 for w in waiters if w.url.endswith("sample-%d:11434" % k)), "route": True}
                      for k, h in enumerate(HOSTS)]}
    collected = fleet_live_view.collect(G(), Q(), view, name_of)
    live = fleet_live_view.build(db_path, collected, name_of, limit=100, now=now)
    live["sample"] = True
    ov_hosts = []
    for k, (name, slots, gpus, tok) in enumerate(HOSTS):
        warm = sorted({r["model"] for r in running[k]}) or ([MODELS[0]] if gpus else [])
        ov_hosts.append({"name": name, "url": "http://sample-%d:11434" % k, "state": "up", "online": True, "inflight": len(running[k]),
                         "slots": slots, "yielded": False, "route": True, "mode": "sample",
                         "gpus": [{"index": 0, "name": g[0], "memory_total_mb": g[1], "memory_used_mb": round(g[1] * (.35 + .5 * min(1, len(running[k]) / slots))),
                                   "utilization_pct": min(100, 12 + 24 * len(running[k])), "temperature_c": g[2] + 4 * len(running[k])} for g in gpus],
                         "loaded": [{"name": m, "size_gb": 8.1} for m in warm] if gpus else None,
                         "perf": {"tok_s_p50": tok}, "queue": {"depth": 0}})
    overview = {"ts": now, "sample": True, "status": "ok", "hosts": ov_hosts, "queue": {"depth": len(waiters)}, "stats": {}}
    pcs = []
    for n in range(1, 12):
        online = n != 11
        pcs.append({"name": f"medianet{n}", "node_id": f"medianet{n}", "online": online, "inflight": 1 if n in (3, 7) else 0,
                    "user_active": n in (5, 9), "ollama_ok": online and n not in (2,), "model_inventory_status": "unverified", "gpus": []})
    devices = device_tests.inventory([], {"sites": [{"name": "medianet-vm", "online": True, "tunnel": True, "pcs": pcs}]}, {})
    return overview, devices, live


class Handler(BaseHTTPRequestHandler):
    front = ""
    db = ""
    lock = threading.Lock()

    def log_message(self, *a): pass

    def _send(self, body, ctype="application/json", code=200):
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path in ("/gpu/overview", "/gpu/devices", "/fleet/live"):
            with self.lock:
                overview, devices, live = sample_payloads(self.db)
            return self._send({"/gpu/overview": overview, "/gpu/devices": devices, "/fleet/live": live}[path])
        if path in ("/gpu", "/gpu/dashboard", "/"):
            return self._send(DASHBOARD_HTML.encode(), "text/html; charset=utf-8")
        try:
            with urllib.request.urlopen(self.front + self.path, timeout=5) as r:
                return self._send(r.read(), r.headers.get("Content-Type", "application/octet-stream"), r.status)
        except Exception:
            return self._send({"error": "front unavailable"}, code=502)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--front", default="http://127.0.0.1:11599")
    ap.add_argument("--port", type=int, default=11598)
    a = ap.parse_args()
    Handler.front = a.front.rstrip("/")
    Handler.db = os.path.join(tempfile.mkdtemp(prefix="live-sample-"), "events.db")
    ThreadingHTTPServer(("127.0.0.1", a.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
