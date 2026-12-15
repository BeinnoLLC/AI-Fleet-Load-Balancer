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

--passthrough URL serves this working tree's page and forwards every GET (only GET: nothing can be
changed through it) to URL, e.g. the live front, so the page can be tried on the real feed read-only:
    .venv/bin/python tools/live_view_sample.py --passthrough http://127.0.0.1:11434 --port 11598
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
from dashboard_page import DASHBOARD_HTML, PAGE_BUILD
from event_log import EventLog

HOSTS = [  # name, device url, slots, GPU, loaded models, tok/s median
    ("Raider", 4, [("NVIDIA GeForce RTX 4090", 24564, 61, 38)], 58),
    ("Vulcan g0", 2, [("NVIDIA GeForce RTX 3060", 12288, 66, 71)], 47),
    ("Vulcan g1", 2, [("NVIDIA GeForce RTX 3060", 12288, 72, 64)], 44),
    ("Sonic", 2, [("NVIDIA GeForce GTX 1660 Super", 6144, 58, 52), ("NVIDIA GeForce RTX 3060", 12288, 49, 20)], 31),   # 2 GPUs: two fans + a machine total
    ("Acasia VM", 2, [], None),
]
MODELS = ["glm-4.7-flash", "qwen3:8b", "llama3.2:3b", "gemma3:1b", "qwen3.5:9b", "nomic-embed-text"]
CLIENTS = ["hermes-root", "hermes-sp", "beinno-api", "codex-review", "10.0.0.x|python-httpx"]
PC_MODELS = ["qwen3:8b", "qwen3:4b", "qwen3:1.7b", "qwen3:0.6b", "llama3.2:3b", "llama3.2:1b", "gemma3:1b", "gemma3:4b", "phi4-mini",
             "mistral:7b", "deepseek-r1:7b", "deepseek-r1:1.5b", "smollm2:1.7b", "nomic-embed-text", "granite3.3:2b", "qwen2.5-coder:3b", "tinyllama"]
SITE = "medianet-vm"
LAB = "medianet-lab"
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
    pc_routes(at, now)
    cycle_routes(at, now)
    log.close()


def pc_routes(at, now):
    """Medianet traffic: through the controller with the PC named by its x-served-by header, through it unnamed where its
    per-PC busy state leaves one answer (medianet-vm), and through a second controller whose two busy PCs make it ambiguous."""
    ctrl, lab = "controller:" + SITE, "controller:" + LAB
    def life(rid, model, device, pc, queued, started, finished=None, error=False):
        base = {"request_id": rid, "model": model, "device": device, "gpu_index": None, "queued_at": queued}
        if pc:
            base["pc"] = pc
        at(queued, "route", model=model, why=json.dumps({**base, "state": "queued"}))
        at(queued + .2, "route", model=model, why=json.dumps({**base, "state": "routed"}))
        at(started, "route", model=model, why=json.dumps({**base, "state": "started", "started_at": started}))
        if finished:
            st = "error" if error else "finished"
            at(finished, "route", model=model, why=json.dumps({**base, "state": st, "started_at": started, "finished_at": finished,
                                                              "latency_ms": round((finished - started) * 1000)}))
    life("pcrun-0003", "qwen3:4b", ctrl, "medianet3", now - 20, now - 18)                   # x-served-by header named medianet3
    life("pcrun-0001", "qwen3:1.7b", ctrl, "medianet1", now - 7, now - 6)                   # the site's pick notice named medianet1 at once
    life("pcrun-0007", "llama3.2:3b", ctrl, None, now - 12, now - 11)                       # no PC named; medianet7 is the only other busy PC
    life("pcrun-lab01", "gemma3:4b", lab, None, now - 9, now - 8)                           # two requests, two busy PCs: not guessed
    life("pcrun-lab02", "qwen3:1.7b", lab, None, now - 5, now - 4)
    for i, (n, model, dt) in enumerate([(1, "qwen3:1.7b", 40), (2, "gemma3:1b", 65), (4, "llama3.2:1b", 90), (6, "qwen3:8b", 120),
                                        (8, "phi4-mini", 150), (10, "mistral:7b", 200), (3, "qwen3:4b", 260)]):
        life(f"pcdone-{i:02d}", model, ctrl, f"medianet{n}", now - dt - 12, now - dt - 10, now - dt, error=(n == 8))


# Requests that come and go, so cafe PCs move between the idle tiles and the Working zone like any other machine:
#   (site, PC, model, period s, offset s, named after s, busy after s). "named after" None = the site never names the PC
#   (an old site build); "busy after" = when the site starts reporting that PC busy.
CYCLES = [(SITE, "medianet4", "gemma3:1b", 34, 0, 0.0, 0.0),        # named at once: queue -> medianet4
          (SITE, "medianet6", "qwen3:8b", 46, 11, 0.0, 0.0),
          (SITE, "medianet8", "phi4-mini", 52, 23, 0.0, 0.0),
          (LAB, "medianet-lab3", "llama3.2:3b", 40, 5, 5.0, 5.0),   # accepted by the site, PC named 5 s later: waits in the top queue
          (LAB, "medianet-lab4", "qwen3:4b", 44, 17, None, 4.0),    # never named; lab4 is the only PC busy with that model
          (LAB, "medianet-lab5", "mistral:7b", 58, 29, None, 3.0),  # never named, two PCs busy with the same model: stays in the queue
          (LAB, "medianet-lab6", "mistral:7b", 58, 29, None, 3.0)]
CYCLE_RUN_S = 15.0


def cycles(now):
    """The current or last turn of every cycle: (site, pc, model, request id, queued at, named after, busy after, finished at or None)."""
    out = []
    for site, pc, model, period, offset, named, busy in CYCLES:
        turn = int((now - offset) // period)
        t0 = turn * period + offset
        end = t0 + 1 + CYCLE_RUN_S
        out.append({"site": site, "pc": pc, "model": model, "id": "pccyc-%s-%d" % (pc[8:].strip("-"), turn % 100000), "t0": t0,
                    "named": named, "busy": busy, "end": end if now >= end else None, "running": now < end})
    return out


def cycle_routes(at, now):
    for c in cycles(now):
        base = {"request_id": c["id"], "model": c["model"], "device": "controller:" + c["site"], "gpu_index": None, "queued_at": c["t0"]}
        named = lambda t: {**base, "pc": c["pc"]} if c["named"] is not None and t - c["t0"] >= c["named"] else base
        for dt, st in ((0, "queued"), (.2, "routed"), (1, "started")):
            if now >= c["t0"] + dt:
                at(c["t0"] + dt, "route", model=c["model"], why=json.dumps({**named(c["t0"] + dt), "state": st,
                                                                            **({"started_at": c["t0"] + 1} if st == "started" else {})}))
        if c["named"] and c["running"] and now >= c["t0"] + c["named"] and now >= c["t0"] + 1:   # the site's pick notice, later
            at(c["t0"] + c["named"], "route", model=c["model"], why=json.dumps({**named(now), "state": "started", "started_at": c["t0"] + 1}))
        if c["end"]:
            at(c["end"], "route", model=c["model"], why=json.dumps({**named(c["end"]), "state": "finished", "started_at": c["t0"] + 1,
                                                                    "finished_at": c["end"], "latency_ms": round(CYCLE_RUN_S * 1000)}))


def cycle_busy(now):
    """PC name -> model for every cycle PC its site reports busy right now."""
    return {c["pc"]: c["model"] for c in cycles(now) if c["running"] and now - c["t0"] >= max(1.0, c["busy"])}


def _ps(*names):
    """What the controller forwards from a PC's Ollama /api/ps."""
    return [{"name": m, "size_vram": 1_800_000_000 + 100_000_000 * i, "expires_at": "2026-12-14T07:00:00Z"} for i, m in enumerate(names)]


def sample_pcs(now):
    """Eleven PCs shaped like the controller's node rows; device_tests.inventory turns them into the real device rows."""
    rtx, gtx = "NVIDIA GeForce RTX 3070", "NVIDIA GeForce GTX 1650"
    serving = {1: "qwen3:1.7b", 3: "qwen3:4b", 7: "llama3.2:3b"}              # the PCs that hold the model they are serving
    serving.update({int(pc[8:]): m for pc, m in cycle_busy(now).items() if pc[8:].isdigit()})
    idle = {4: "gemma3:1b", 8: "phi4-mini"}
    rows = []
    for n in range(1, 12):
        online = n != 11
        gpus = [] if n == 5 else [{"index": 0, "name": gtx if n <= 4 else rtx, "memory_total_mb": 4096 if n <= 4 else 8192,
                                   "memory_used_mb": round((4096 if n <= 4 else 8192) * (.2 + .05 * n)),
                                   "utilization_pct": 8 + 5 * n, "temperature_c": 44 + 2 * n}]
        if n == 3:
            gpus[0]["temperature_c"] = None
        if n == 8:
            gpus[0]["utilization_pct"] = None
        count = 13 + (n * 3) % 5
        age = 300.0 if n == 6 else 2.0 + n
        row = {"name": f"medianet{n}", "node_id": f"medianet{n}", "online": online, "inflight": (1 if n in serving else 0) if online else None,
               "user_active": n == 9, "ollama_ok": online and n != 2, "heartbeat_at": now - 2 - n,
               "model_inventory_source": "own_ollama", "model_inventory_status": "verified",
               "model_inventory_at": now - age, "model_inventory_age_s": age, "pc_models_source": "own_ollama",
               "model_inventory": [{"name": m, "digest": "sample", "size": 1} for m in PC_MODELS[:count]], "gpus": gpus}
        if n != 10:                                          # medianet10 stands for an older controller that sends no loaded list
            row.update(loaded=_ps(serving[n]) if n in serving else _ps(idle[n]) if n in idle else [] if online else None,
                       loaded_at=now - 3 - n if online else None)
        rows.append(row)
    return rows


def sample_lab_pcs(now):
    """A second controller that never names the PC (an old site build): the page places a request only on the one PC the site
    reports busy with its model; otherwise the brick stays in the top queue until it ends."""
    busy = cycle_busy(now)
    return [{"name": f"medianet-lab{i}", "node_id": f"medianet-lab{i}", "online": True, "inflight": 1, "user_active": False, "ollama_ok": True,
             "heartbeat_at": now - 2, "model_inventory_source": "own_ollama", "model_inventory_status": "verified",
             "model_inventory_at": now - 4, "model_inventory_age_s": 4.0, "pc_models_source": "own_ollama",
             "model_inventory": [{"name": m, "digest": "sample", "size": 1} for m in PC_MODELS[:14]],
             "gpus": [{"index": 0, "name": "NVIDIA GeForce RTX 3070", "memory_total_mb": 8192, "memory_used_mb": 3000 + 400 * i,
                       "utilization_pct": 40 + 10 * i, "temperature_c": 58 + i}],
             "loaded": _ps(m), "loaded_at": now - 4} for i, m in ((1, "gemma3:4b"), (2, "qwen3:1.7b"))] + [
            {"name": c[1], "node_id": c[1], "online": True, "inflight": 1 if c[1] in busy else 0, "user_active": False, "ollama_ok": True,
             "heartbeat_at": now - 2, "model_inventory_source": "own_ollama", "model_inventory_status": "verified",
             "model_inventory_at": now - 4, "model_inventory_age_s": 4.0, "pc_models_source": "own_ollama",
             "model_inventory": [{"name": m, "digest": "sample", "size": 1} for m in PC_MODELS[:14]],
             "gpus": [{"index": 0, "name": "NVIDIA GeForce RTX 3060", "memory_total_mb": 8192, "memory_used_mb": 5200 if c[1] in busy else 1400,
                       "utilization_pct": 70 if c[1] in busy else 2, "temperature_c": 63 if c[1] in busy else 41}],
             "loaded": _ps(c[2]), "loaded_at": now - 4} for c in CYCLES if c[0] == LAB]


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
        def load(self):
            return [{"url": u, "name": n, "device_id": "server:" + n,
                     **({"machine": "Vulcan", "gpu_index": int(n[-1])} if n.startswith("Vulcan") else {})} for u, n in urls.items()]
    class G:
        hosts = Hosts()
        inflight = {u: [mono - (now - r["start"]) for r in running[k]] for k, u in enumerate(urls)}
    view = {"hosts": [{"name": h[0], "url": "http://sample-%d:11434" % k, "state": "up", "inflight": len(running[k]),
                       "slots": h[1], "queued": sum(1 for w in waiters if w.url.endswith("sample-%d:11434" % k)), "route": True}
                      for k, h in enumerate(HOSTS)]
            # the two site controllers as the front books them: their requests and slot limits count in the fleet totals
            + [{"name": SITE, "url": "http://%s.tunnel.fleet:11434" % SITE, "state": "up", "inflight": 3 + sum(1 for c in cycles(now) if c["running"] and c["site"] == SITE), "slots": 11, "queued": 0, "route": True},
               {"name": LAB, "url": "http://%s.tunnel.fleet:11434" % LAB, "state": "up",
                "inflight": 2 + sum(1 for c in cycles(now) if c["running"] and c["site"] == LAB), "slots": 6, "queued": 0, "route": True}]}
    devices = device_tests.inventory([], {"sites": [{"name": SITE, "online": True, "tunnel": True, "pcs": sample_pcs(now)},
                                                    {"name": LAB, "online": True, "tunnel": True, "pcs": sample_lab_pcs(now)}]}, {})
    collected = fleet_live_view.collect(G(), Q(), view, name_of, devices)
    live = fleet_live_view.build(db_path, collected, name_of, limit=100, now=now)
    live["sample"] = True
    live["page_build"] = PAGE_BUILD
    ov_hosts = []
    for k, (name, slots, gpus, tok) in enumerate(HOSTS):
        warm = sorted({r["model"] for r in running[k]}) or ([MODELS[0]] if gpus else [])
        ov_hosts.append({"name": name, "url": "http://sample-%d:11434" % k, "state": "up", "online": True, "inflight": len(running[k]),
                         "slots": slots, "yielded": False, "route": True, "mode": "sample",
                         "gpus": [{"index": int(name[-1]) if name.startswith("Vulcan") else gi, "name": g[0], "memory_total_mb": g[1],
                                   "memory_used_mb": round(g[1] * ((.35 + .5 * min(1, len(running[k]) / slots)) if gi == 0 else .12)),
                                   "utilization_pct": min(100, 12 + 24 * len(running[k])) if gi == 0 else 9, "temperature_c": g[2] + (4 * len(running[k]) if gi == 0 else 0)}
                                  for gi, g in enumerate(gpus)],
                         "loaded": [{"name": m, "size_gb": 8.1} for m in warm] if gpus else None,
                         "perf": {"tok_s_p50": tok}, "queue": {"depth": 0}})
    overview = {"ts": now, "sample": True, "status": "ok", "page_build": PAGE_BUILD, "hosts": ov_hosts, "queue": {"depth": len(waiters)}, "stats": {}}
    return overview, devices, live


class Handler(BaseHTTPRequestHandler):
    front = ""
    db = ""
    passthrough = ""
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
        if self.passthrough and path not in ("/gpu", "/gpu/dashboard", "/"):
            try:
                with urllib.request.urlopen(self.passthrough + self.path, timeout=10) as r:
                    return self._send(r.read(), r.headers.get("Content-Type", "application/octet-stream"), r.status)
            except Exception:
                return self._send({"error": "front unavailable"}, code=502)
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
    ap.add_argument("--passthrough", default="", help="serve this page on top of a real front's GET endpoints (read-only)")
    a = ap.parse_args()
    Handler.front = a.front.rstrip("/")
    Handler.passthrough = a.passthrough.rstrip("/")
    Handler.db = os.path.join(tempfile.mkdtemp(prefix="live-sample-"), "events.db")
    ThreadingHTTPServer(("127.0.0.1", a.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
