import asyncio
import json
import sqlite3
from unittest.mock import patch

import httpx

from fleet_store import FleetStore
from fleet_scheduler import HostScheduler
from device_tests import inventory, batch
from fleet_diagnostic import result
from staging_source import StagingSource, PATHS


def test_migrations_and_restart(tmp_path):
    path = tmp_path / 'app.db'
    store = FleetStore(path)
    d = inventory([{'name': 'pc', 'url': 'http://pc:1', 'models': [{'name': 'm', 'digest': 'sha256:abc'}], 'gpus': [{'index': 0, 'utilization_pct': 12, 'temperature_c': 45}]}], {}, {})
    store.inventory(d)
    p = {'device': 'server:pc', 'model': 'm', 'prompt': 'hello', 'preset': 'ping', 'batch_id': 'batch', 'manual': True}
    out = result(p)
    out.update(ok=True, response='answer', ttft_ms=2, elapsed_ms=5, eval_count=4)
    out['actual'].update(device='server:pc', confirmed=True, confirmation='worker-reported', model='m', digest='sha256:abc')
    store.save_test(p, out)
    store.close()
    for _ in range(2):
        new = FleetStore(path)
        assert new.latest() == [out]
        assert new.db.execute('SELECT actual_digest FROM test_runs').fetchone()[0] == 'sha256:abc'
        assert new.devices() == d['devices']
        assert new.db.execute('SELECT count(*) FROM schema_version').fetchone()[0] == 2
        sample = dict(new.db.execute('SELECT * FROM health_samples').fetchone())
        assert sample['temp_c'] == 45 and sample['cpu_pct'] is None
        assert new.db.execute('PRAGMA journal_mode').fetchone()[0] == 'wal'
        new.close()


def test_physical_host_overlap_and_cancel():
    async def scenario():
        scheduler = HostScheduler(4)
        active, peak, intervals = set(), 0, {}
        async def call(machine, name):
            async def execute():
                nonlocal peak
                assert machine not in active
                active.add(machine)
                peak = max(peak, len(active))
                intervals[name] = [asyncio.get_running_loop().time()]
                await asyncio.sleep(.02)
                intervals[name].append(asyncio.get_running_loop().time())
                active.remove(machine)
            await scheduler.run(machine, execute)
        await asyncio.gather(call('vulcan', 'gpu0'), call('vulcan', 'gpu1'), call('raider', 'gpu0-raider'))
        assert peak == 2
        assert intervals['gpu0'][1] <= intervals['gpu1'][0]
        assert intervals['gpu0-raider'][0] < intervals['gpu0'][1]
        started = []
        async def blocked():
            started.append(True)
            await asyncio.sleep(60)
        first = asyncio.create_task(scheduler.run('vulcan', blocked))
        second = asyncio.create_task(scheduler.run('vulcan', blocked))
        await asyncio.sleep(.01)
        second.cancel()
        first.cancel()
        await asyncio.gather(first, second, return_exceptions=True)
        assert len(started) == 1
    asyncio.run(scenario())


def test_staging_sources_routes_and_app_restart(monkeypatch, tmp_path):
    monkeypatch.setenv('FLEET_STAGING', '1')
    monkeypatch.setenv('FLEET_STAGING_SOURCE', 'http://prod.invalid:9999')
    monkeypatch.setenv('FLEET_STAGING_EVENT_DB', str(tmp_path / 'staging.db'))
    import ollama_front
    seen = []
    host = {'name': 'Vulcan', 'url': 'http://192.168.1.12:11444', 'online': True, 'gpus': [{'index': 0, 'temperature_c': 50, 'utilization_pct': 10}]}
    def serve(req):
        seen.append((req.method, str(req.url)))
        if req.url.host == '192.168.1.12':
            if req.url.path == '/api/tags':
                return httpx.Response(200,json={'models':[{'name':'m','digest':'sha256:abc'}]})
            assert req.url.path == '/gpu/diagnostic/generate'
            p = json.loads(req.content)
            return httpx.Response(200,json={'model':p['model'],'response':'OK','done':True})
        assert req.method == 'GET' and req.url.host == 'prod.invalid'
        values = {'/gpu/nodes': {'home': [host], 'sites': [{'name': 'cafe', 'pcs': [{'node_id': 'pc-1', 'models': ['m']}]}]}, '/gpu/overview': {'hosts': [host]}, '/gpu/models': {'hosts': [{'name': 'Vulcan', 'models': [{'name': 'm', 'digest': 'sha256:abc'}]}]}}
        return httpx.Response(200, json=values.get(req.url.path, {}))
    async def scenario():
        for restart in (False, True):
            app = ollama_front._build_app()
            backend = httpx.AsyncClient(transport=httpx.MockTransport(serve))
            with patch.object(httpx, 'AsyncClient', return_value=backend):
                await app.router._startup()
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url='http://stage') as c:
                devices = (await c.get('/gpu/devices')).json()['devices']
                assert len(devices) == 3
                home = next(d for d in devices if d['id'] == 'server:Vulcan')
                assert home['machine_id'] == 'home:192.168.1.12'
                assert home['models'][0]['digest'] == 'sha256:abc'
                if not restart:
                    assert (await c.post('/gpu/test', json={'device': home['id'], 'model': 'm', 'manual': True})).json()['ok']
                    denied = (await c.post('/gpu/test', json={'device': 'pc-1', 'model': 'm', 'manual': True})).json()
                    assert denied['error'] == {'code': 'tunnel_error', 'message': "site PCs are only reachable through the production instance's tunnel"}
                else:
                    assert len((await c.get('/gpu/test/results')).json()['results']) == 2
                    h = (await c.get('/gpu/devices/server:Vulcan/history')).json()
                    assert h['series']['gpu_temp_c']['points']
                for name, content in [('icon.svg', 'image/svg+xml'), ('favicon.ico', 'image/x-icon'), ('icon-192.png', 'image/png'), ('manifest.webmanifest', 'application/manifest+json')]:
                    r = await c.get('/icons/' + name)
                    assert r.status_code == 200 and r.headers['content-type'].startswith(content)
                assert (await c.get('/manifest.webmanifest')).status_code == 200
                assert (await c.get('/icons/nope.py')).status_code == 404
            with patch('threading.Timer'):
                await app.router._shutdown()
    asyncio.run(scenario())
    assert {url.split(':9999')[-1] for method, url in seen if 'prod.invalid' in url} == set(PATHS)
    with sqlite3.connect(tmp_path / 'staging.db') as db:
        assert db.execute('SELECT count(*) FROM test_runs').fetchone()[0] == 2


def test_vulcan_fronts_share_machine_and_batch_queues():
    async def scenario():
        hosts = [{'name': name, 'url': url, 'models': ['m']} for name, url in [
            ('vulcan-0', 'http://192.168.1.12:11444'), ('vulcan-1', 'http://192.168.1.12:11445'), ('raider', 'http://192.168.1.11:11435')]]
        data = inventory(hosts, {}, {})
        assert data['devices'][0]['machine_id'] == data['devices'][1]['machine_id']
        running = set()
        peak = 0
        async def execute(p):
            nonlocal peak
            host = next(d['machine_id'] for d in data['devices'] if d['id'] == p['device'])
            assert host not in running
            running.add(host)
            peak = max(peak, len(running))
            await asyncio.sleep(.01)
            running.remove(host)
            out = result(p)
            out['ok'] = True
            return out
        out = await batch({'model': 'm'}, data, execute)
        assert peak == 2 and len(out['results']) == 3
        assert out['batch_id']
    asyncio.run(scenario())


def test_browser_uses_server_owned_queues():
    from dashboard_page import DASHBOARD_HTML
    assert "fetch('/gpu/test/batches'" in DASHBOARD_HTML
    assert "fetch('/gpu/test/batches/active'" in DASHBOARD_HTML
    assert 'id="t-modal"' in DASHBOARD_HTML and 'data-device=' in DASHBOARD_HTML
    assert 'id="t-pill"' in DASHBOARD_HTML
    assert "'/stop'" in DASHBOARD_HTML
