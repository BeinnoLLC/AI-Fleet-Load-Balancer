import asyncio
import time
import threading
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx
import pytest

import dashboard_api
import device_tests as dt
import fleet_nodeagent as worker
import fleet_site


def pc(**changes):
    return {"name": "pc", "node_id": "pc-1", "online": True, "ollama_ok": True,
            "ts": time.time(), "model_inventory_source": "own_ollama",
            "model_inventory_status": "verified", "model_inventory_at": time.time(),
            "model_inventory_age_s": 0, "_model_inventory_received_monotonic": time.monotonic(),
            "models": [{"name": "tiny", "digest": "sha256:actual", "size": 123}], **changes}


def inventory(p, online=True, connected=True):
    sessions = {"site": SimpleNamespace(state_received_monotonic=time.monotonic(), state={"supports_device_targeting": True, "nodes": [p]})} if connected else {}
    return dt.inventory([], {"sites": [{"name": "site", "online": online, "pcs": [p]}]}, sessions)


def test_worker_tags_failure_does_not_publish_nas_models():
    agent = worker.Agent.__new__(worker.Agent)
    agent.ollama, agent.store, agent.cfg = "http://local.invalid", "/nas/models", {}
    agent.yielded, agent.yield_reason = False, None
    with patch.object(worker, "jget", side_effect=OSError("private transport details")), patch.object(worker, "smi_gpus", return_value=[]), patch.object(worker, "uptime_s", return_value=1), patch.object(worker.fm, "local_models") as nas:
        status = agent.status()
    nas.assert_not_called()
    assert status["models"] == []
    assert status["model_inventory_status"] == "unavailable"
    assert status["model_inventory_at"] is None
    assert status["model_inventory_error"] == "Ollama /api/tags failed: OSError"


@pytest.mark.parametrize("rows", [[], [{"name": "tiny", "digest": "real", "size": 123}]])
def test_worker_tags_inventory_survives_ps_failure(rows):
    agent = worker.Agent.__new__(worker.Agent)
    agent.ollama, agent.cfg = "http://local.invalid", {}
    agent.yielded, agent.yield_reason = False, None
    with patch.object(worker, "jget", side_effect=[{"models": rows}, OSError()]), patch.object(worker, "smi_gpus", return_value=[]), patch.object(worker, "uptime_s", return_value=1):
        status = agent.status()
    assert status["models"] == rows
    assert status["model_inventory_status"] == "verified"
    assert status["model_inventory_at"] <= time.time()
    assert status["ollama_ok"] is True


@pytest.mark.parametrize("changes,expected", [
    ({"model_inventory_source": None}, "unverified"),
    ({"model_inventory_source": "nas"}, "unverified"),
    ({"model_inventory_status": "unavailable"}, "unavailable"),
    ({"model_inventory_age_s": 41}, "stale"),
    ({"model_inventory_age_s": float("nan")}, "unverified"),
    ({"model_inventory_age_s": None}, "unverified"),
    ({"model_inventory_age_s": -1}, "unverified"),
    ({"models": None}, "unverified"),
    ({"models": {}}, "unverified"),
    ({"online": False, "ts": 0}, "offline"),
])
def test_controller_and_hub_fail_closed(changes, expected):
    p = pc(**changes)
    site = fleet_site.Site.__new__(fleet_site.Site)
    assert site.inventory_status(p) == expected
    device = inventory(p)["devices"][1]
    assert device["model_inventory_status"] == expected
    assert device["models"] == []
    assert device["models_collected"] is False


def test_verified_empty_is_distinct_and_controller_disconnect_invalidates():
    d = inventory(pc(models=[]))["devices"][1]
    assert d["models"] == [] and d["models_collected"] is True
    assert d["model_inventory_status"] == "verified"
    for data in (inventory(pc(), online=False), inventory(pc(), connected=False)):
        d = data["devices"][1]
        assert not d["models"] and d["model_inventory_status"] == "offline"


def test_model_rows_and_provenance_survive_sanitization_without_global_union():
    p = pc()
    sanitized = dashboard_api._pc_row(p, "site", time.monotonic())
    d = inventory(sanitized)["devices"][1]
    assert d["models"] == p["models"]
    assert d["model_inventory_source"] == "own_ollama"
    assert d["model_inventory_at"] == p["model_inventory_at"]


def test_single_dispatch_rechecks_age_without_network():
    data = inventory(pc())
    data["devices"][1]["_model_inventory_received_monotonic"] = time.monotonic() - 41
    send = Mock(side_effect=AssertionError("must not dispatch"))
    async def call():
        async with httpx.AsyncClient(transport=httpx.MockTransport(send)) as client:
            return await dt.run({"device": "pc-1", "controller": "site", "model": "tiny", "manual": True}, data, [], client, "")
    out = asyncio.run(call())
    assert out["error"]["code"] == "model_inventory_stale"
    send.assert_not_called()


def test_controller_union_does_not_fill_other_pc_inventory():
    a, b = pc(), pc(node_id="pc-2", name="pc2", models=[{"name": "other", "digest": "other"}])
    frame = {"models": [{"name": "nas-only"}], "nodes": [a, b]}
    data = dt.inventory([], {"sites": [{"name": "site", "online": True}]}, {"site": SimpleNamespace(state_received_monotonic=time.monotonic(), state=frame)})
    assert [[m["name"] for m in d["models"]] for d in data["devices"]] == [[], ["tiny"], ["other"]]


def test_controller_rejects_unverified_before_contacting_pc():
    site = fleet_site.Site.__new__(fleet_site.Site)
    site.controller_id = "site"
    site.pcs = {"pc": pc(model_inventory_source="nas")}
    site.fst = SimpleNamespace(_read=lambda: {"nodes": {"pc": {"role": "pc", "node_id": "pc-1", "status": "approved"}}})
    with patch.object(fleet_site.http.client, "HTTPConnection") as connect:
        _, _, chunks = site._diagnostic_locked({"device": "pc-1", "controller": "site", "model": "tiny", "manual": True})
    import json
    assert json.loads(b"".join(chunks))["error"]["code"] == "model_inventory_unverified"
    connect.assert_not_called()


@pytest.mark.parametrize("stamp", [1, time.time() + 86400, None])
def test_wall_clock_skew_does_not_change_freshness(stamp):
    p = pc(model_inventory_at=stamp)
    site = fleet_site.Site.__new__(fleet_site.Site)
    assert site.inventory_status(p) == "verified"
    assert inventory(p)["devices"][1]["model_inventory_status"] == "verified"


def test_hub_ages_retained_state_and_requires_receive_time():
    p = pc(model_inventory_age_s=3)
    session = SimpleNamespace(state={"nodes": [p]}, state_received_monotonic=100)
    nodes = {"sites": [{"name": "site", "online": True}]}
    with patch.object(dt.time, "monotonic", return_value=110):
        d = dt.inventory([], nodes, {"site": session})["devices"][1]
        assert d["model_inventory_age_s"] == 13
        assert d["model_inventory_status"] == "verified"
    with patch.object(dt.time, "monotonic", return_value=140):
        assert dt.inventory([], nodes, {"site": session})["devices"][1]["model_inventory_status"] == "stale"
    session.state_received_monotonic = None
    assert dt.inventory([], nodes, {"site": session})["devices"][1]["model_inventory_status"] == "unverified"
    assert dashboard_api._pc_row(p, "site")["model_inventory_age_s"] is None


@pytest.mark.parametrize("models", [None, {}, "tiny", []])
def test_sync_requires_explicit_valid_models(models):
    site = fleet_site.Site.__new__(fleet_site.Site)
    site.fst = SimpleNamespace(_read=lambda: {"nodes": {"pc": {"status": "approved"}}})
    site.lock, site.pcs, site.jobs, site.meta = threading.Lock(), {}, {}, {"install": {}}
    site.config_for = lambda vram: {}
    site.eligibility = lambda name: (True, None)
    site.setting = lambda key, default: default
    status = pc(models=models)
    if models is None:
        status.pop("models")
    site.sync("pc", status)
    assert site.inventory_status(site.pcs["pc"]) == ("verified" if models == [] else "unverified")
    assert site.pcs["pc"]["models"] == models


@pytest.mark.parametrize("models", [None, {}, "tiny"])
def test_dashboard_sanitization_does_not_verify_invalid_models(models):
    sanitized = dashboard_api._pc_row(pc(models=models), "site", time.monotonic())
    assert inventory(sanitized)["devices"][1]["model_inventory_status"] == "unverified"


@pytest.mark.parametrize("value", [True, False, "1", None, -1, 10**1000, float("nan"), float("inf"), -float("inf")])
@pytest.mark.parametrize("field", ["model_inventory_age_s", "_model_inventory_received_monotonic"])
def test_hub_invalid_numeric_inventory_is_unverified(field, value):
    p = pc(**{field: value})
    assert dt.pc_inventory_age(p) is None
    assert dt.pc_inventory_status(p) == "unverified"
    sanitized = dashboard_api._pc_row(p, "site", p["_model_inventory_received_monotonic"])
    assert sanitized["model_inventory_age_s"] is None


def test_hub_rejects_future_receipt_and_overflowed_elapsed_age():
    assert dt.pc_inventory_age(pc(_model_inventory_received_monotonic=101), now=100) is None
    assert dt.pc_inventory_age(pc(model_inventory_age_s=1e308, _model_inventory_received_monotonic=0), now=1e308) is None
    assert dt.pc_inventory_age(pc(model_inventory_age_s=3, _model_inventory_received_monotonic=100), now=110) == 13
    assert dt.pc_inventory_age(pc(), now=float("nan")) is None


@pytest.mark.parametrize("stamp", [True, -1, 10**1000, 1e100, float("nan"), float("inf")])
def test_hub_invalid_display_timestamp_does_not_break_inventory(stamp):
    d = inventory(pc(model_inventory_at=stamp))["devices"][1]
    assert d["model_inventory_status"] == "verified"
    assert d["model_inventory_at"] is None


@pytest.mark.parametrize("name", ["", " ", "\t\n", "\u00a0"])
def test_hub_blank_model_names_are_unverified(name):
    d = inventory(pc(models=[{"name": name}]))["devices"][1]
    assert d["model_inventory_status"] == "unverified"
    assert d["models"] == []


@pytest.mark.parametrize("value", [True, False, "1", None, -1, 10**1000, float("nan"), float("inf"), -float("inf")])
@pytest.mark.parametrize("field", ["model_inventory_age_s", "_model_inventory_received_monotonic"])
def test_controller_invalid_numeric_inventory_is_unverified(field, value):
    site = fleet_site.Site.__new__(fleet_site.Site)
    p = pc(**{field: value})
    assert site.inventory_age(p) is None
    assert site.inventory_status(p) == "unverified"


@pytest.mark.parametrize("age,received,now,expected", [
    (0, 101, 100, None),
    (1e308, 0, 1e308, None),
    (3, 100, 110, 13),
    (0, 100, 100, 0),
    (0, 0, float("nan"), None),
    (0, 0, 10**1000, None),
])
def test_controller_receipt_age_is_finite_and_never_future(age, received, now, expected):
    site = fleet_site.Site.__new__(fleet_site.Site)
    with patch.object(fleet_site.time, "monotonic", return_value=now):
        assert site.inventory_age(pc(model_inventory_age_s=age, _model_inventory_received_monotonic=received)) == expected


@pytest.mark.parametrize("name", ["", " ", "\t\n", "\u00a0"])
def test_controller_blank_model_names_are_unverified(name):
    site = fleet_site.Site.__new__(fleet_site.Site)
    assert site.inventory_status(pc(models=[{"name": name}])) == "unverified"
