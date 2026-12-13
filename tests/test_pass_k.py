import asyncio
import json
import re
import sqlite3
import subprocess
import time

import httpx

from dashboard_page import DASHBOARD_HTML, MODEL_BADGE_HUES, model_badge_hue
from dashboard_api import DashboardData, route_event
from event_log import _SCHEMA
from fleet_store import FleetStore


def test_latest_api_survives_fresh_app_and_store(tmp_path, monkeypatch):
    path = tmp_path / 'staging.db'
    monkeypatch.setenv('FLEET_STAGING', '1')
    monkeypatch.setenv('FLEET_STAGING_EVENT_DB', str(path))
    import ollama_front
    store = FleetStore(path)
    store.save_test({'device': 'server:sonic', 'model': 'llama3.2:3b', 'preset': 'ping', 'manual': True},
                    {'ok': True, 'elapsed_ms': 412, 'actual': {'device': 'server:sonic', 'confirmed': True}})
    store.close()
    async def read():
        rows = []
        for _ in range(2):
            app = ollama_front._build_app()
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url='http://fixture') as c:
                response = await c.get('/gpu/tests/latest')
                assert response.status_code == 200
                rows.append(response.json()['results'][0])
                history = (await c.get('/gpu/tests/history', params={'device': 'server:sonic', 'model': 'llama3.2:3b'})).json()
                assert len(history['results']) == 1
        assert rows[0] == rows[1]
        assert rows[0]['finished_at'] > 0 and rows[0]['finished_at_iso'].endswith('+00:00')
        assert rows[0]['status'] == 'pass' and rows[0]['latency_ms'] == 412
        assert rows[0]['confirmed_device'] == 'server:sonic' and rows[0]['source'] == 'manual'
    asyncio.run(read())


def test_route_feed_fields_and_transitions(tmp_path):
    path = tmp_path / 'events.db'
    conn = sqlite3.connect(path)
    conn.executescript(_SCHEMA)
    class Events:
        def log(self, kind, **fields):
            conn.execute('INSERT INTO events(ts,ts_iso,kind,model,why,duration_ms) VALUES(?,?,?,?,?,?)',
                         (time.time(), 'now', kind, fields['model'], fields['why'], fields['duration_ms']))
            conn.commit()
    for state in ('queued', 'routed', 'started', 'finished'):
        route_event(Events(), 'real-1', 'qwen3:0.6b', state, device='server:a', gpu_index=2,
                    started_at=123, latency_ms=412 if state == 'finished' else None, fallback_from='server:b')
    rows = DashboardData(str(path)).feed(['route'], 1, 20, '', lambda x: x)['events']
    assert [r['state'] for r in rows] == ['finished', 'started', 'routed', 'queued']
    assert all(r['request_id'] == 'real-1' and r['device'] == 'server:a' and r['gpu_index'] == 2 and r['fallback_from'] == 'server:b' for r in rows)
    assert rows[0]['latency_ms'] == 412 and rows[0]['finished_at']
    conn.close()


def test_markup_and_badge_contracts():
    for id_ in ('live-routing', 'rt-queued', 'rt-active', 'rt-completed', 'rt-pause'):
        assert f'id="{id_}"' in DASHBOARD_HTML
    assert 'id="lb-queue"' in DASHBOARD_HTML and 'id="lb-workers"' in DASHBOARD_HTML
    assert "card.className='lb-request'" in DASHBOARD_HTML
    assert not re.search(r'(?:src|href)=["\']https?://', DASHBOARD_HTML)
    assert 'role="menuitem"' in DASHBOARD_HTML and "rowPopover.role='menu'" in DASHBOARD_HTML
    assert 'aria-haspopup="menu"' in DASHBOARD_HTML and "cell.className='row-actions'" in DASHBOARD_HTML
    assert 'circle cx="10" cy="4"' in DASHBOARD_HTML
    script = DASHBOARD_HTML.split('<script>')[-1].split('</script>')[0]
    subprocess.run(['node', '--check'], input=script, text=True, check=True, capture_output=True)
    helpers = script[script.index('const MODEL_BADGE_HUES'):script.index('/* One shared action')]
    names = list(MODEL_BADGE_HUES) + ['qwen3:1.7b-ctx64k:latest', 'unknown-model', '😀']
    code = "const esc=s=>String(s);\n" + helpers + '\nconsole.log(JSON.stringify(' + json.dumps(names) + '.map(modelHue)))'
    result = subprocess.run(['node', '-e', code], text=True, capture_output=True, check=True)
    assert json.loads(result.stdout) == [model_badge_hue(n) for n in names]


def test_cancelled_rows_are_durable_without_invented_execution(tmp_path):
    path = tmp_path / 'db'
    store = FleetStore(path)
    state = {'batch_id': 'batch', 'status': 'cancelled', 'rows': [
        {'device': 'server:a', 'model': 'm', 'status': 'cancelled', 'result': None}]}
    store.save_batch(state)
    store.save_batch(state)
    assert store.db.execute('SELECT count(*) FROM test_runs').fetchone()[0] == 1
    row = store.latest()[0]
    assert row['status'] == 'skipped' and row['latency_ms'] is None
    assert row['confirmed_device'] is None and row['finished_at']
    store.close()
    reopened = FleetStore(path)
    assert reopened.latest()[0] == row
    reopened.close()


def test_row_templates_and_dark_default():
    script = DASHBOARD_HTML.split('<script>')[-1].split('</script>')[0]
    rows = script[script.index('function renderTests()'):script.index('async function loadDevices()')]
    assert '<button' not in rows
    assert 'prepareRows(testPairs()' in rows
    assert 'class="row-menu"' in script and "cell.className='row-actions'" in script
    theme = script[script.index('function applyTheme('):script.index('applyTheme();')]
    assert 'prefers-color-scheme' not in theme
    assert "get('theme')" in theme and "||'dark'" in theme
