import sqlite3
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

import fleet_pins as pins


def test_add_remove_history_and_unique(tmp_path):
    db = tmp_path / "pins.db"
    pins.init(db)
    row = pins.add_pin(db, "raider", 0, "qwen:latest", size_bytes=1_000_000_000, vram_mb=8192)
    with pytest.raises(ValueError, match="already pinned"):
        pins.add_pin(db, "raider", 0, "qwen:latest", size_bytes=1_000_000_000, vram_mb=8192)
    pins.release_pin(db, pin_id=row["id"], released_reason="operator request")
    assert pins.active_pins(db) == []
    hist = pins.list_pins(db, active_only=False)
    assert len(hist) == 1 and hist[0]["released_at"] and hist[0]["released_reason"] == "operator request"
    pins.add_pin(db, "raider", 0, "qwen:latest", size_bytes=1_000_000_000, vram_mb=8192)
    assert pins.pinned_models_for_host(db, "raider") == ["qwen:latest"]


def test_exact_shared_schema_and_daily_expiry(tmp_path):
    db = tmp_path / "pins.db"
    pins.init(db)
    with sqlite3.connect(db) as c:
        columns = [r[1] for r in c.execute("PRAGMA table_info(gpu_pins)")]
    assert columns == ["id", "host", "gpu", "model", "kind", "reason", "created_at", "expires_at",
                       "released_at", "released_reason", "source"]
    now = datetime(2026, 7, 1, 12, tzinfo=ZoneInfo("Africa/Cairo")).timestamp()
    row = pins.add_pin(db, "raider", 0, "small", kind="daily", size_bytes=1_000_000_000,
                       vram_mb=8192, now=now)
    expiry = datetime.fromtimestamp(row["expires_at"], ZoneInfo("Africa/Cairo"))
    assert (expiry.hour, expiry.minute, expiry.day) == (0, 0, 2)
    assert pins.active_pins(db, "raider", 0, now=now)
    assert pins.active_pins(db, "raider", 0, now=row["expires_at"]) == []
    assert row["source"] == "settings"


def test_fit_validation_and_sum():
    assert pins.validate_pin(1_000_000_000, 8192, 0)[0]
    assert pins.validate_pin(8_000_000_000, 8192, 0) == (False, "model spills to CPU")
    assert pins.validate_pin(1_000_000_000, None, 0) == (False, "VRAM not collected")
    assert pins.validate_pin(None, 8192, 0) == (False, "size not collected")
    assert pins.validate_pin(2_000_000_000, 8192, 4_000_000_000) == (False, "sum of active pins exceeds measured VRAM")
    # One fixed runtime overhead applies to the combined weights, not once per pin.
    assert pins.validate_pin(2_000_000_000, 7000, 2_000_000_000)[0]


def test_init_refuses_an_incompatible_existing_schema(tmp_path):
    db = tmp_path / "pins.db"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE gpu_pins(id INTEGER PRIMARY KEY, host TEXT)")
    with pytest.raises(RuntimeError, match="gpu_pins schema mismatch"):
        pins.init(db)


def test_suggestions_labelled_fit():
    rows = pins.suggestions({"vram_total_mb": 8192}, [{"name": "small", "size": 1_000_000_000},
                                                          {"name": "huge", "size": 20_000_000_000}])
    assert [x["model"] for x in rows] == ["small"]
    assert rows[0]["source"] == "suggested by fit"
