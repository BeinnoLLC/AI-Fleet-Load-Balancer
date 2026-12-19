"""Measured per-GPU default models and their append-only change history."""
from __future__ import annotations

import json
import math
import sqlite3
import time

import fleet_pins
import fleet_vramfit
from fastapi import Request


def init(db_path):
    with sqlite3.connect(str(db_path)) as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS gpu_default_models(
                host TEXT NOT NULL, gpu INTEGER NOT NULL, model TEXT NOT NULL,
                updated_at REAL NOT NULL, PRIMARY KEY(host, gpu, model));
            CREATE TABLE IF NOT EXISTS gpu_default_history(
                id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL,
                host TEXT NOT NULL, gpu INTEGER NOT NULL, action TEXT NOT NULL,
                models_json TEXT NOT NULL, source TEXT NOT NULL);
        """)


def get_defaults(db_path, host=None, gpu=None):
    query = "SELECT host, gpu, model, updated_at FROM gpu_default_models WHERE 1=1"
    args = []
    if host is not None:
        query += " AND host=?"
        args.append(host)
    if gpu is not None:
        query += " AND gpu=?"
        args.append(gpu)
    with sqlite3.connect(str(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        return [dict(row) for row in conn.execute(query + " ORDER BY host, gpu, model", args)]


def get_defaults_map(db_path):
    result = {}
    for row in get_defaults(db_path):
        result.setdefault((row["host"], row["gpu"]), []).append(row["model"])
    return result


def set_defaults(db_path, host, gpu, models, source="manual"):
    if not isinstance(host, str) or not host.strip():
        raise ValueError("host must be a non-empty string")
    if isinstance(gpu, bool) or not isinstance(gpu, int) or gpu < 0:
        raise ValueError("gpu must be a non-negative integer")
    if (not isinstance(models, list) or len(models) > 2 or
            any(not isinstance(m, str) or not m.strip() for m in models) or len(set(models)) != len(models)):
        raise ValueError("models must contain at most two distinct model names")
    if not isinstance(source, str) or not source:
        raise ValueError("source must be a non-empty string")
    models = sorted(models)
    now = time.time()
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        old = [r[0] for r in conn.execute("SELECT model FROM gpu_default_models WHERE host=? AND gpu=? ORDER BY model", (host, gpu))]
        if old != models:
            conn.execute("DELETE FROM gpu_default_models WHERE host=? AND gpu=?", (host, gpu))
            conn.executemany("INSERT INTO gpu_default_models VALUES(?,?,?,?)", [(host, gpu, m, now) for m in models])
            conn.execute("INSERT INTO gpu_default_history(ts,host,gpu,action,models_json,source) VALUES(?,?,?,?,?,?)",
                         (now, host, gpu, "set" if models else "clear", json.dumps(models), source))
    return models


def last_change(db_path, host, gpu):
    with sqlite3.connect(str(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT ts, action, source FROM gpu_default_history WHERE host=? AND gpu=? ORDER BY id DESC LIMIT 1", (host, gpu)).fetchone()
    return dict(row) if row else "never"


def _positive(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value > 0


def measured_models(installed_models):
    sizes = {}
    for row in installed_models if isinstance(installed_models, list) else []:
        if not isinstance(row, dict):
            continue
        name = row.get("name") or row.get("model")
        size = row.get("size") if _positive(row.get("size")) else row.get("size_bytes")
        if isinstance(name, str) and name and _positive(size) and ':cloud' not in name.lower():
            # Duplicate inventory entries must not make ordering affect the result.
            sizes[name] = max(size, sizes.get(name, 0))
    return sizes


def fitting_options(gpu_card, installed_models):
    total = gpu_card.get("vram_total_mb")
    if not _positive(total):
        return []
    return sorted(name for name, size in measured_models(installed_models).items()
                  if fleet_pins.validate_pin(size, total)[0])


def recommend(host, gpu_card, installed_models):
    total = gpu_card.get("vram_total_mb")
    host = str(host or "").lower()
    if "raider" in host:
        return {"models": [], "reason": "Raider is reserved for heavy work and Hermes headroom.", "band": "raider_reserved"}
    if "medianet" in host or "cafe" in host or host.startswith("pc-"):
        band = "medianet_4gb" if not _positive(total) or total <= 6144 else "medianet_8gb"
        fraction = .55
    elif _positive(total) and total >= 20000:
        band, fraction = "mid_heavy_24gb", .70
    else:
        band, fraction = "standard", .60
    if not _positive(total):
        return {"models": [], "reason": f"VRAM not collected ({band})", "band": band}
    sizes = measured_models(installed_models)
    candidates = sorted(((name, size) for name, size in sizes.items() if "embed" not in name.lower()
                         and fleet_vramfit.need_mb(size / 1e9) <= fraction * total),
                        key=lambda item: (-item[1], item[0]))
    if not candidates:
        return {"models": [], "reason": f"no installed model fits; measured VRAM {total:g} MB ({band})", "band": band}
    name, size = candidates[0]
    return {"models": [name], "reason": f"Measured VRAM {total:g} MB; model size {size / 1e9:.2f} GB ({band}).", "band": band}


def register(app, db_path, refuse, audit, overview, body, bad_json, read_refuse=None):
    init(db_path)

    async def cards():
        defaults = get_defaults_map(db_path)
        result = []
        for card in (await overview())["devices"]:
            host, gpu = card.get("device"), card.get("gpu_index")
            if card.get("gpu_collected") is False:
                continue
            if not isinstance(host, str) or not host or isinstance(gpu, bool) or not isinstance(gpu, int) or gpu < 0:
                continue
            installed = card.get("installed_models")
            rec = recommend(host, card, installed)
            installed_refs = sorted(measured_models(installed), key=str.casefold)
            result.append({"host": host, "gpu": gpu, "gpu_name": card.get("gpu_name"),
                           "vram_total_mb": card.get("vram_total_mb"), "band": rec["band"],
                           "current": defaults.get((host, gpu), []), "recommended": rec,
                           "options": fitting_options(card, installed), "installed": installed_refs,
                           "last_change": last_change(db_path, host, gpu)})
        return result

    async def target(data):
        if not isinstance(data, dict) or not isinstance(data.get("host"), str) or not data["host"].strip() or isinstance(data.get("gpu"), bool) or not isinstance(data.get("gpu"), int) or data["gpu"] < 0:
            raise ValueError("valid host and GPU required")
        return next((c for c in await cards() if c["host"] == data["host"] and c["gpu"] == data["gpu"]), None)

    @app.get("/gpu/settings/gpu-defaults")
    async def defaults_get(request: Request):
        denied = (read_refuse or refuse)(request)
        if denied is not None:
            return denied
        result = await cards()
        audit(request, "GPU defaults viewed")
        return {"cards": result}

    @app.post("/gpu/settings/gpu-defaults/set")
    async def defaults_set(request: Request):
        denied = refuse(request)
        if denied is not None:
            return denied
        data = await body(request)
        try:
            card = await target(data)
            if card is None:
                return bad_json("host/GPU not found", 409)
            models = data.get("models")
            installed = set(card.get("installed") or [])
            allowed = set(card.get("options") or [])
            if not isinstance(models, list) or len(models) > 2 or any(not isinstance(m, str) or m not in installed for m in models):
                raise ValueError("models must be installed non-cloud options (maximum two)")
            if any(m not in allowed for m in models) and data.get("force") is not True:
                raise ValueError("model does not fully fit this GPU; set force=true for an operator override")
            source = "manual" if all(m in allowed for m in models) else "manual-override"
            saved = set_defaults(db_path, card["host"], card["gpu"], models, source)
        except ValueError as exc:
            return bad_json(str(exc))
        audit(request, f"GPU defaults set {card['host']}:{card['gpu']}")
        return {"ok": True, "models": saved}

    @app.post("/gpu/settings/gpu-defaults/apply")
    async def defaults_apply(request: Request):
        denied = refuse(request)
        if denied is not None:
            return denied
        try:
            card = await target(await body(request))
        except ValueError as exc:
            return bad_json(str(exc))
        if card is None:
            return bad_json("host/GPU not found", 409)
        saved = set_defaults(db_path, card["host"], card["gpu"], card["recommended"]["models"], "recommended")
        audit(request, f"GPU defaults recommended {card['host']}:{card['gpu']}")
        return {"ok": True, "models": saved}

    @app.post("/gpu/settings/gpu-defaults/apply-all")
    async def defaults_apply_all(request: Request):
        denied = refuse(request)
        if denied is not None:
            return denied
        if await body(request) is None:
            return bad_json("JSON body required")
        all_cards = await cards()
        for card in all_cards:
            set_defaults(db_path, card["host"], card["gpu"], card["recommended"]["models"], "recommended")
        audit(request, f"GPU defaults recommended for {len(all_cards)} GPUs")
        return {"ok": True, "updated": len(all_cards)}
