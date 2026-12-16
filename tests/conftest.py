"""Keep the test run away from production data.

event_log.py, fleet_flood.py and ollama_front.py read JEV_EVENT_DB / FLEET_STAGING_EVENT_DB /
FLEET_BADGES_DB at import time and fleet_node.py reads FLEET_STATE_DIR, falling back to
~/workspace/openjev-ollama/events.db and ~/.local/state/openjev-fleet. The variables are therefore
set here, at conftest import and before any project module is imported, to a throw-away directory
that is removed when the session ends. Tests that need their own paths still override them.
"""
import atexit
import os
import shutil
import tempfile

import pytest

_ENV_KEYS = ("JEV_EVENT_DB", "FLEET_STATE_DIR", "FLEET_STAGING_EVENT_DB", "FLEET_BADGES_DB", "FLEET_ALERT_OUTBOX", "FLEET_ALERT_STATE",
             "FLEET_HOST_MODELS", "FLEET_MODEL_LATEST_FILE")
_saved = {k: os.environ.get(k) for k in _ENV_KEYS}
_tmp = tempfile.mkdtemp(prefix="ojl-tests-")
os.environ["JEV_EVENT_DB"] = os.path.join(_tmp, "events.db")
os.environ["FLEET_STATE_DIR"] = os.path.join(_tmp, "fleet-state")
os.environ["FLEET_STAGING_EVENT_DB"] = os.path.join(_tmp, "staging-events.db")
os.environ["FLEET_BADGES_DB"] = os.path.join(_tmp, "badges.db")
os.makedirs(os.environ["FLEET_STATE_DIR"], exist_ok=True)
# fleet_alerts: never Donna's real outbox from a test (a missing outbox directory keeps the notifier off)
os.environ["FLEET_ALERT_OUTBOX"] = os.path.join(_tmp, "no-outbox", "outbox.md")
os.environ["FLEET_ALERT_STATE"] = os.path.join(_tmp, "alerts.json")
# dashboard policy writes (fleet_modelctl / fleet_settings) go to host-models.json: a throw-away copy, never the repo's
os.environ["FLEET_HOST_MODELS"] = os.path.join(_tmp, "host-models.json")
# Neutral policy (everything enabled), so tests never depend on the live per-machine choices in fleet/host-models.json;
# _doc and the host->machine map are copied from the repo file.
import json as _json
with open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "fleet", "host-models.json")) as _f:
    _repo_hm = _json.load(_f)
with open(os.environ["FLEET_HOST_MODELS"], "w") as _f:
    _json.dump({"_doc": _repo_hm.get("_doc", []), "machines": {m: {"enable": ["*"], "disable": []} for m in _repo_hm.get("machines", {})},
                "hosts": _repo_hm.get("hosts", {})}, _f, indent=2)
os.environ["FLEET_MODEL_LATEST_FILE"] = os.path.join(_tmp, "model-latest.json")


def _cleanup():
    for k, v in _saved.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v
    shutil.rmtree(_tmp, ignore_errors=True)


atexit.register(_cleanup)   # also covers a run that dies before the session fixture finalizes


@pytest.fixture(scope="session", autouse=True)
def _isolated_state_dirs():
    yield _tmp
    _cleanup()
