#!/usr/bin/env python3
"""Fleet push agent — for out-of-LAN fleet members.

Reads GPUs locally with nvidia-smi (same shape as the hub's read_local_gpus)
and POSTs {host_name, gpus, token} to the hub's POST /gpu/ingest every
PUSH_INTERVAL seconds, then sleeps as instructed by the hub response.

Config via env or a small config file (/etc/fleet-agent.conf or next to this
script, KEY=VALUE lines):
  FLEET_HUB_URL   e.g. https://cloudbox.example.com  (or http://192.168.1.11:11434)
  FLEET_HOST_NAME this machine's registry name (must exist in hub fleet_hosts.json, mode=push)
  FLEET_TOKEN     the hft-… token issued at enrollment
  PUSH_INTERVAL   seconds between pushes (default 5)
  FLEET_CA_FILE   path to the hub's cert (PEM) for https pinning — preferred
  FLEET_TLS_INSECURE  1 to skip cert verification (self-signed hubs without CA)

Stdlib only (urllib) — no pip installs needed on fleet members.
Fails soft: any error just logs to stderr and retries next interval.
"""

import json
import os
import ssl
import sys
import time
import subprocess
import urllib.error
import urllib.parse
import urllib.request

CONFIG_CANDIDATES = ["/etc/fleet-agent.conf", os.path.join(os.path.dirname(os.path.abspath(__file__)), "fleet-agent.conf")]


def load_config() -> dict:
    cfg = dict(os.environ)
    for path in CONFIG_CANDIDATES:
        if os.path.exists(path):
            try:
                with open(path) as f:
                    for line in f:
                        line = line.strip()
                        if not line or line.startswith("#") or "=" not in line:
                            continue
                        k, v = line.split("=", 1)
                        cfg.setdefault(k.strip(), v.strip())
                break
            except OSError:
                pass
    return cfg


def read_local_gpus() -> list:
    try:
        out = subprocess.run(
            ["nvidia-smi",
             "--query-gpu=index,name,utilization.gpu,memory.used,memory.total,temperature.gpu",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=10,
        )
    except Exception:
        return []
    if out.returncode != 0:
        return []
    gpus = []
    for row in out.stdout.strip().splitlines():
        # match the hub's read_local_gpus schema exactly (6 fields):
        # index,name,utilization.gpu,memory.used,memory.total,temperature.gpu
        parts = [p.strip() for p in row.split(",")]
        if len(parts) >= 6:
            try:
                gpus.append({
                    "index": int(parts[0]),
                    "name": parts[1],
                    "utilization_pct": float(parts[2]),
                    "memory_used_mb": float(parts[3]),
                    "memory_total_mb": float(parts[4]),
                    "temperature_c": float(parts[5]),
                })
            except (ValueError, IndexError):
                continue
    return gpus


def push(cfg: dict, gpus: list, extra: dict | None = None) -> dict:
    hub = cfg.get("FLEET_HUB_URL", "").rstrip("/")
    name = cfg.get("FLEET_HOST_NAME", "")
    token = cfg.get("FLEET_TOKEN", "")
    if not hub or not name or not token:
        raise RuntimeError("FLEET_HUB_URL / FLEET_HOST_NAME / FLEET_TOKEN not configured")
    url = f"{hub}/gpu/ingest"
    payload = {"host_name": name, "gpus": gpus, "token": token, **(extra or {})}
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    ctx = None
    if url.startswith("https://"):
        ca = cfg.get("FLEET_CA_FILE", "")
        if ca and os.path.exists(ca):
            ctx = ssl.create_default_context(cafile=ca)
        elif cfg.get("FLEET_TLS_INSECURE") == "1":
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
    with urllib.request.urlopen(req, timeout=10, context=ctx) as resp:
        return json.loads(resp.read().decode() or "{}")


# The front adds these two to its own /api/tags; they are not installed models.
SYNTHETIC_DIGESTS = frozenset({"strata0big0model0server", "openjev0system0one0decision0engine"})
FLEET_OWN_OLLAMA = "http://127.0.0.1:11435"


def ollama_url(cfg: dict | None = None) -> str:
    """This host's OWN Ollama daemon (never the :11434 front, which load-balances and caches).

    Order: OLLAMA_URL, then OLLAMA_UPSTREAM (what the host's front proxies to),
    from the conf/env, then the fleet-standard :11435. Inventory and unload both use it.
    """
    cfg = cfg or {}
    for key in ("OLLAMA_URL", "OLLAMA_UPSTREAM"):
        value = cfg.get(key) or os.environ.get(key)
        if value:
            return value.strip().rstrip("/")
    return FLEET_OWN_OLLAMA


def safe_url(url: str) -> str:
    """URL for logs: no userinfo, query or fragment."""
    p = urllib.parse.urlsplit(url)
    host = p.hostname or ""
    return f"{p.scheme}://{host}{':' + str(p.port) if p.port else ''}{p.path}"


def parse_models(data) -> tuple:
    """(models, error) from an /api/tags body. Invalid shapes give (None, reason); synthetic entries are dropped."""
    rows = data.get("models") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        return None, "/api/tags has no models list"
    models = []
    for m in rows:
        if not isinstance(m, dict) or not isinstance(m.get("name"), str) or not m["name"].strip():
            return None, "/api/tags entry without a model name"
        if m.get("digest") in SYNTHETIC_DIGESTS:
            continue
        models.append({"name": m["name"], "digest": m.get("digest"), "size": m.get("size"),
                       "modified_at": m.get("modified_at"), "details": m.get("details") or {}})
    return models, None


def read_local_ollama_models(cfg: dict | None = None) -> tuple:
    """(models, error): this host's own /api/tags, or (None, why). Never a guessed list."""
    base = ollama_url(cfg)
    try:
        with urllib.request.urlopen(f"{base}/api/tags", timeout=5) as r:
            models, error = parse_models(json.loads(r.read().decode()))
    except Exception as e:
        models, error = None, "Ollama /api/tags failed: " + type(e).__name__
    if models is None:
        print(f"fleet-agent: model fetch from {safe_url(base)} failed: {error}", file=sys.stderr)
    else:
        print(f"fleet-agent: fetched {len(models)} local models from {safe_url(base)}", file=sys.stderr)
    return models, error


def num_parallel(cfg: dict | None = None) -> int | None:
    """OLLAMA_NUM_PARALLEL configured for this host's daemon (conf/env), else None. Never guessed."""
    cfg = cfg or {}
    for key in ("FLEET_NUM_PARALLEL", "OLLAMA_NUM_PARALLEL"):
        try:
            value = int(str(cfg.get(key) or os.environ.get(key) or "").strip())
        except ValueError:
            continue
        if value > 0:
            return value
    return None


def inventory_fields(models, error, collected_at: float, collected_mono: float, now_mono: float | None = None) -> dict:
    """Heartbeat fields for the host's inventory, with the real fetch time and its age at send time."""
    if models is None:
        return {"model_inventory_source": "own_ollama", "model_inventory_status": "unavailable",
                "model_inventory_error": error or "local /api/tags unreadable"}
    age = max(0.0, (time.monotonic() if now_mono is None else now_mono) - collected_mono)
    return {"models": models, "model_inventory_source": "own_ollama", "model_inventory_status": "verified",
            "model_inventory_at": collected_at, "model_inventory_age_s": age}


def _unload_models(cfg: dict) -> None:
    base = ollama_url(cfg)
    try:
        ps = json.loads(urllib.request.urlopen(f"{base}/api/ps", timeout=5).read().decode())
        for m in ps.get("models", []):
            req = urllib.request.Request(f"{base}/api/generate", data=json.dumps({"model": m.get("name"), "keep_alive": 0}).encode(),
                                         headers={"Content-Type": "application/json"}, method="POST")
            urllib.request.urlopen(req, timeout=15).read()
        print(f"fleet-agent: yielded, unloaded {len(ps.get('models', []))} model(s)", file=sys.stderr)
    except Exception as e:
        print(f"fleet-agent: unload failed: {e}", file=sys.stderr)


def main() -> int:
    cfg = load_config()
    ystate = None
    if cfg.get("USER_YIELD", "1") != "0":
        try:
            sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
            from user_gpu import YieldState
            ystate = YieldState({k: (float(cfg[e]) if k != "enabled" else True)
                                 for k, e in (("minutes", "YIELD_MINUTES"), ("util_pct", "YIELD_UTIL_PCT"),
                                              ("vram_mb", "YIELD_VRAM_MB"), ("sustain_s", "YIELD_SUSTAIN_S"),
                                              ("idle_s", "YIELD_IDLE_S"), ("session_sustain_s", "YIELD_SESSION_SUSTAIN_S"),
                                              ("cpu_cores", "YIELD_CPU_CORES")) if e in cfg})
        except Exception as e:
            print(f"fleet-agent: user-yield disabled ({e})", file=sys.stderr)
    interval = float(cfg.get("PUSH_INTERVAL", "5"))
    print(f"fleet-agent: pushing {cfg.get('FLEET_HOST_NAME', '?')} -> {cfg.get('FLEET_HUB_URL', '?')} every {interval}s", file=sys.stderr)
    models_ttl = 0.0  # refetch the inventory every 30s (15s after a failure)
    cached_models, models_error, models_at, models_mono = None, None, 0.0, 0.0
    while True:
        try:
            gpus = read_local_gpus()
            now = time.time()
            ystat = {}
            if ystate is not None:
                ev = ystate.tick()
                if ev in ("yield", "extend"):
                    print(f"fleet-agent: {ev}: {ystate.reason}", file=sys.stderr)
                    _unload_models(cfg)
                elif ev == "resume":
                    print("fleet-agent: resume", file=sys.stderr)
                ystat = ystate.status()
            if now >= models_ttl:
                cached_models, models_error = read_local_ollama_models(cfg)
                models_at, models_mono = now, time.monotonic()
                models_ttl = now + (30.0 if cached_models is not None else 15.0)
            # One heartbeat carries GPUs, yield state and this host's own inventory.
            extra = {**ystat, **inventory_fields(cached_models, models_error, models_at, models_mono)}
            parallel = num_parallel(cfg)
            if parallel:
                extra["num_parallel"] = parallel  # the daemon's configured slots, for front admission
            result = push(cfg, gpus, extra)
            nxt = result.get("next_s")
            if isinstance(nxt, (int, float)) and nxt > 0:
                interval = float(nxt)
        except urllib.error.HTTPError as e:
            body = ""
            try:
                body = e.read().decode()[:200]
            except Exception:
                pass
            print(f"fleet-agent: hub rejected ({e.code}) {body}", file=sys.stderr)
            if e.code in (401, 404, 403):
                print("fleet-agent: fatal config error (unknown host/token) — fix fleet-agent.conf", file=sys.stderr)
                return 2
            models_ttl = 0.0  # force refetch on error
        except Exception as e:
            print(f"fleet-agent: push failed: {e}", file=sys.stderr)
            models_ttl = 0.0  # force refetch on error
        time.sleep(interval)


if __name__ == "__main__":
    sys.exit(main())
