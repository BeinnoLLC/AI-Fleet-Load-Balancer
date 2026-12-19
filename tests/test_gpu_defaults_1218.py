import json
import sqlite3
import time

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
import pytest

import dashboard_page
import fleet_gpu_defaults as defaults
import fleet_settings_wizard
from fleet_placement import PlacementEngine


GB = 1_000_000_000
MODELS = [
    {"name": "tiny", "size": .4 * GB},
    {"name": "small", "size_bytes": 1 * GB},
    {"name": "medium", "size": 2.5 * GB},
    {"name": "large", "size": 5 * GB},
    {"name": "giant", "size": 12 * GB},
    {"name": "bad:cloud", "size": 10 * GB},
    {"name": "Embed-model", "size": 10 * GB},
    {"name": "unknown"},
]


@pytest.mark.parametrize("host,vram,band,model", [
    ("medianet-pc", 4096, "medianet_4gb", "tiny"),
    ("pc-1", 8192, "medianet_8gb", "small"),
    ("cafe", 8192, "medianet_8gb", "small"),
    ("sonic", 24576, "mid_heavy_24gb", "giant"),
    ("vulcan", 24576, "mid_heavy_24gb", "giant"),
    ("other", 8192, "standard", "medium"),
])
def test_recommend_bands(host, vram, band, model):
    r = defaults.recommend(host, {"vram_total_mb": vram}, MODELS)
    assert r["band"] == band and r["models"] == [model]
    assert str(vram) in r["reason"] and "GB" in r["reason"] and band in r["reason"]


def test_recommend_edges():
    assert defaults.recommend("raider", {"vram_total_mb": 24576}, MODELS)["models"] == []
    assert "Hermes" in defaults.recommend("raider", {}, MODELS)["reason"]
    assert "VRAM not collected" in defaults.recommend("sonic", {}, MODELS)["reason"]
    assert "no installed model fits" in defaults.recommend("pc-a", {"vram_total_mb": 1024}, MODELS)["reason"]
    same = [{"name": "z", "size": GB}, {"name": "a", "size": GB}]
    assert defaults.recommend("vulcan", {"vram_total_mb": 24576}, same)["models"] == ["a"]
    assert defaults.recommend("vulcan", {"vram_total_mb": 24576}, same[::-1]) == defaults.recommend("vulcan", {"vram_total_mb": 24576}, same)
    assert defaults.recommend("vulcan", {"vram_total_mb": 24576}, MODELS[-3:])["models"] == []


class GPU:
    def snapshot(self):
        return [
            {"name": "sonic", "gpus": [{"index": 0, "name": "GPU", "memory_total_mb": 24576},
                                       {"index": 1, "name": "GPU2", "memory_total_mb": 8192}], "models": MODELS},
            {"name": "raider", "gpus": [{"index": 0, "memory_total_mb": 24576}], "models": MODELS},
            {"name": "unknown-gpu", "gpus": [], "models": MODELS},
        ]


class Events:
    def __init__(self):
        self.rows = []

    def log(self, *args, **kwargs):
        self.rows.append((args, kwargs))


@pytest.fixture
def api(tmp_path):
    path = tmp_path / "state.db"
    events = Events()
    def refuse(request):
        if request.headers.get("x-lan") != "yes":
            return JSONResponse({"error": "LAN only"}, status_code=403)
    app = FastAPI()
    fleet_settings_wizard.register(app, {"gpu": GPU()}, events, path, refuse)
    return TestClient(app), path, events


def test_routes_persistence_history_guard(api):
    client, db, events = api
    headers = {"x-lan": "yes"}
    root = "/gpu/settings/gpu-defaults"
    for suffix, method in [("", "get"), ("/set", "post"), ("/apply", "post"), ("/apply-all", "post")]:
        response = client.get(root + suffix) if method == "get" else client.post(root + suffix, json={})
        assert response.status_code == 403
    cards = client.get(root, headers=headers).json()["cards"]
    card = next(c for c in cards if c["host"] == "sonic" and c["gpu"] == 0)
    assert card["current"] == [] and card["last_change"] == "never"
    assert all(c["host"] != "unknown-gpu" for c in cards)
    assert "bad:cloud" not in card["options"] and "unknown" not in card["options"]
    assert card["recommended"]["models"] == ["giant"]
    for payload in [
        {"host": "sonic", "gpu": 7, "models": []},
        {"host": "unknown-gpu", "gpu": 0, "models": []},
        {"host": "sonic", "gpu": 0, "models": ["unknown"]},
        {"host": "sonic", "gpu": 0, "models": ["small", "medium", "large"]},
        {"host": "sonic", "gpu": True, "models": []},
        {"host": "sonic", "gpu": 0, "models": ["small", "small"]},
    ]:
        assert client.post(root + "/set", headers=headers, json=payload).status_code in (400, 409)
    assert client.post(root + "/apply", headers=headers, json={"host": "none", "gpu": 0}).status_code in (400, 409)
    assert client.post(root + "/set", headers=headers, json={"host": "sonic", "gpu": 0, "models": ["small", "medium"]}).status_code == 200
    assert defaults.get_defaults_map(db)[("sonic", 0)] == ["medium", "small"]
    assert defaults.last_change(db, "sonic", 0)["source"] == "manual"
    assert client.post(root + "/apply", headers=headers, json={"host": "sonic", "gpu": 0}).json()["models"] == ["giant"]
    assert defaults.last_change(db, "sonic", 0)["source"] == "recommended"
    assert client.post(root + "/set", headers=headers, json={"host": "raider", "gpu": 0, "models": ["small"]}).status_code == 200
    assert client.post(root + "/apply-all", headers=headers, json={}).status_code == 200
    assert ("raider", 0) not in defaults.get_defaults_map(db)
    assert defaults.get_defaults_map(db)[("sonic", 1)] == ["medium"]
    assert client.post(root + "/set", headers=headers, json={"host": "sonic", "gpu": 0, "models": []}).status_code == 200
    with sqlite3.connect(db) as c:
        rows = c.execute("SELECT host,gpu,action,models_json,source FROM gpu_default_history ORDER BY id").fetchall()
    assert len(rows) == 6
    assert rows[-1][2:] == ("clear", "[]", "manual")
    assert json.loads(rows[0][3]) == ["medium", "small"]
    assert defaults.last_change(db, "sonic", 0)["action"] == "clear"
    assert events.rows and all(row[0] == ("settings",) for row in events.rows)


def test_explicit_defaults_preload_with_usage_disabled(tmp_path):
    engine = PlacementEngine(str(tmp_path / "placement.db"))
    try:
        engine.set_setting("preload_enabled", False)
        engine.defaults_provider = lambda: {("sonic", 0): ["loaded", "small", "large", "unknown"], ("missing", 0): ["small"]}
        device = {"host": "sonic", "gpu": 0, "vram_total_mb": 8192, "vram_used_mb": 4000, "online": True,
                  "inventory": [{"name": "small", "size_bytes": GB}, {"name": "large", "size": 7 * GB}, {"name": "unknown"}],
                  "loaded": [{"name": "loaded", "size": GB, "size_vram": GB}]}
        warm = engine.expected_preloads([device], now=time.time())
        assert [(x["model"], x["reason"]) for x in warm] == [("small", "settings default")]
        assert warm[0]["device"]["gpu"] == 0
        assert engine.expected_preloads([{**device, "vram_used_mb": None}]) == []
    finally:
        engine.close()


def test_dashboard_settings_controls():
    html = dashboard_page.DASHBOARD_HTML
    tab = html[html.index('<section id="tab-settings"'):html.index('</section>', html.index('<section id="tab-settings"'))]
    start = html.index('/* ---------- six-step settings wizard ---------- */')
    end = html.index('/* ---------- nodes: servers -> workers ---------- */', start)
    settings = (tab + html[start:end]).lower()
    for bad in ('<input type="text"', "<input type='text'", '<input type="number"', "<input type='number'", '<textarea'):
        assert bad not in settings
    for control in ('gpu-default-apply', 'gpu-default-apply-all', 'gpu-default-pick'):
        assert control in settings


def test_preload_plans_cumulative_fit_without_reclaiming_pins(tmp_path):
    engine = PlacementEngine(str(tmp_path / "placement.db"))
    try:
        engine.set_setting("preload_enabled", False)
        engine.defaults_provider = lambda: {("sonic", 1): ["a", "b"]}
        device = {"host": "sonic", "gpu": 1, "vram_total_mb": 4096, "vram_used_mb": 1000,
                  "reclaimable_mb": 4000, "online": True,
                  "inventory": [{"name": "a", "size": 1.5 * GB}, {"name": "b", "size": 1.5 * GB}],
                  "loaded": []}
        planned = engine.expected_preloads([device])
        assert [(x["model"], x["reason"]) for x in planned] == [("a", "settings default")]
        assert planned[0]["device"]["gpu"] == 1
        assert engine.expected_preloads([{**device, "vram_used_mb": 3800}]) == []
    finally:
        engine.close()
def test_explicit_nonfitting_default_requires_force(api):
    client, db, _ = api
    headers = {"x-lan": "yes"}
    root = "/gpu/settings/gpu-defaults"
    payload = {"host": "sonic", "gpu": 1, "models": ["giant"]}
    assert client.post(root + "/set", headers=headers, json=payload).status_code == 400
    forced = {**payload, "force": True}
    response = client.post(root + "/set", headers=headers, json=forced)
    assert response.status_code == 200, response.text
    assert response.json()["models"] == ["giant"]
    assert defaults.last_change(db, "sonic", 1)["source"] == "manual-override"
