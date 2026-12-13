import asyncio
import json
import threading
import time
from unittest.mock import Mock, patch

import httpx
import pytest

import device_tests as dt
import fleet_nodeagent as worker
from fleet_diagnostic import result
from test_device_tests import fixture_data, body, run


def test_presets_deterministic_and_long_context():
    presets = dt.presets()
    assert presets == dt.presets()
    assert {p['id'] for p in presets} == {'ping', 'qa_en', 'arabic', 'code', 'math', 'json', 'tool_call', 'long_context'}
    assert presets[0]['prompt'] == 'Reply with OK'
    assert 1300 < len(presets[-1]['prompt'].split()) < 2500
    with pytest.raises(ValueError):
        dt.prompt_body({'preset': 'missing'})


@pytest.mark.parametrize('model', [None, 'wrong'])
def test_local_and_remote_model_mismatch(model):
    def local(req):
        return httpx.Response(200, json={'model': model, 'response': 'OK', 'done': True})
    out = run(body(device='server:home', controller=None), local)
    assert out['error']['code'] == 'model_mismatch'
    assert not out['actual']['confirmed']
    assert out['actual']['confirmation'] == 'registered-endpoint'
    def remote(req):
        out = result(body())
        out.update(ok=True, model='tiny')  # echoed selection cannot prove execution
        out['actual'].update(device='enrolled-1', confirmed=True, confirmation='worker-reported', model=model)
        return httpx.Response(200, json=out)
    assert run(body(), remote)['error']['code'] == 'model_mismatch'


def test_home_stream_ttft_and_site_requires_worker_report():
    out = run(body(device='server:home', controller=None), lambda r: httpx.Response(200, content=b'{"model":"tiny","response":"O"}\n{"model":"tiny","response":"K","done":true}\n'))
    assert out['ok'] and out['response'] == 'OK' and out['ttft_ms'] is not None
    assert not out['actual']['confirmed']
    def remote(req):
        out = result(body())
        out.update(ok=True)
        out['actual'].update(device='enrolled-1', confirmation='registered-endpoint', model='tiny')
        return httpx.Response(200, json=out)
    assert run(body(), remote)['error']['code'] == 'targeting_unsupported'


@pytest.mark.parametrize('concurrency,expected', [(None, 4), (99, 4), (2, 2), (0, 1)])
def test_batch_bounded_targeting_and_missing_model(concurrency, expected):
    async def scenario():
        data, hosts = fixture_data()
        d = next(d for d in data['devices'] if d['kind']=='pc')
        # Eight distinct stable IDs; installation is per device.
        data['devices'] = [{**d, 'id': f'pc:{i}', 'machine_id': f'physical:{i}', 'models': [{'name': 'tiny'}]} for i in range(8)] + [{**d, 'id': 'no-model', 'models': []}]
        active = peak = 0
        seen = []
        async def execute(p):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            seen.append(p['device'])
            await asyncio.sleep(.005)
            active -= 1
            out = result(p)
            out['ok'] = True
            return out
        p = {'model': 'tiny', 'manual': True}
        if concurrency is not None:
            p['concurrency'] = concurrency
        out = await dt.batch(p, data, execute)
        assert peak == expected
        assert set(seen) == {f'pc:{i}' for i in range(8)}
        assert out['results'][-1]['status'] == 'model_not_installed'
        assert out['started'] and out['finished']
    asyncio.run(scenario())


def test_nonmanual_diagnostic_cancels_midstream_yield():
    agent = worker.Agent.__new__(worker.Agent)
    agent.node_id, agent.name, agent.ollama = 'enrolled-1', 'pc', 'http://local.invalid'
    agent.approved, agent.yielded, agent.gizmo_yield = True, False, False
    agent.inflight, agent.inflight_lock = set(), threading.Lock()
    conn = Mock()
    conn.getresponse.return_value.status = 200
    conn.getresponse.return_value.readline.side_effect = [b'{"model":"tiny","response":"OK","done":true}']
    def request(*args):
        assert conn in agent.inflight
        assert agent.abort_inflight() == 1
        agent.yielded = True
    conn.request.side_effect = request
    with patch.object(worker, 'jget', return_value={'models': [{'name': 'tiny'}]}), patch.object(worker.http.client, 'HTTPConnection', return_value=conn):
        out = agent.diagnostic(body(manual=False))
    assert out['error']['code'] == 'reserved_for_user'
    assert not agent.inflight
    conn.close.assert_called()
    conn.reset_mock()
    agent.yielded = False
    def tags(*args, **kwargs):
        agent.yielded = True
        return {'models': [{'name': 'tiny'}]}
    with patch.object(worker, 'jget', side_effect=tags), patch.object(worker.http.client, 'HTTPConnection', return_value=conn):
        conn.getresponse.return_value.readline.side_effect = [b'{"model":"tiny","done":true}']
        assert agent.diagnostic(body(manual=False))['error']['code'] == 'reserved_for_user'
    conn.request.assert_not_called()


def test_api_batch_logs_each_execution_and_staging_ready(monkeypatch, tmp_path):
    monkeypatch.setenv('FLEET_STAGING', '1')
    monkeypatch.setenv('FLEET_STAGING_EVENT_DB', str(tmp_path / 'events.db'))
    import ollama_front
    data, hosts = fixture_data()
    async def scenario():
        app = ollama_front._build_app()
        def upstream(req):
            if req.url.path == '/gpu/devices':
                return httpx.Response(200, json=data)
            if req.url.path == '/gpu/nodes':
                return httpx.Response(200, json={'home': hosts, 'sites': [{'name': 'site', 'online': True, 'tunnel': True, 'pcs': [{'node_id': 'enrolled-1', 'name': 'pc', 'online': True, 'model_inventory_source': 'own_ollama', 'model_inventory_status': 'verified', 'model_inventory_at': time.time(), 'model_inventory_age_s': 0, 'models': [{'name': 'tiny', 'digest': 'sha256:real', 'size': 123}]}, {'node_id': 'enrolled-2', 'name': 'offline', 'online': False}]}]})
            if req.url.host == 'home.invalid' and req.url.path == '/gpu/diagnostic/generate':
                return httpx.Response(200,json={'model':'tiny','done':True,'response':'OK'})
            raise httpx.ConnectError('production unavailable')
        backend = httpx.AsyncClient(transport=httpx.MockTransport(upstream))
        with patch.object(httpx, 'AsyncClient', return_value=backend):
            await app.router._startup()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url='http://stage') as client:
            assert len((await client.get('/gpu/test/presets')).json()['presets']) == 8
            for path in ('dashboard', 'devices', 'overview'):
                assert (await asyncio.wait_for(client.get('/gpu/'+path), 10)).status_code == 200
            r = await client.post('/gpu/test/batch', json={'model': 'tiny', 'devices': ['enrolled-1', 'enrolled-2', 'server:home'], 'presets': ['ping', 'math'], 'manual': True})
            assert r.status_code == 200
            rows = r.json()['results']
            assert [x['status'] for x in rows] == ['tunnel_error', 'tunnel_error', 'model_inventory_offline', 'model_inventory_offline', 'ok', 'ok']
        with patch('threading.Timer'):
            await app.router._shutdown()
    asyncio.run(scenario())
    import sqlite3
    with sqlite3.connect(tmp_path / 'events.db') as conn:
        events = conn.execute("select why from events where kind='test'").fetchall()
    assert len(events) == 4
    assert {json.loads(x[0])['selected']['device'] for x in events} == {'enrolled-1', 'server:home'}


def test_ui_table_progress_details_and_usage():
    from dashboard_page import DASHBOARD_HTML
    for value in ['t-table', 't-detail', 'usage-bar', 't-modal', 't-modal-stop', 't-modal-min', 't-pill', 't-spinner']:
        assert value in DASHBOARD_HTML
    assert 'TestProgress.attach' in DASHBOARD_HTML


def test_batch_deadline_cancels_active_and_does_not_start_queued(monkeypatch):
    monkeypatch.setattr(dt, 'BATCH_TIMEOUT_S', .02)
    async def scenario():
        data, _ = fixture_data()
        started = []
        cancelled = []
        async def execute(p):
            started.append(p['device'])
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                cancelled.append(p['device'])
                raise
        out = await dt.batch({'model': 'tiny', 'devices': ['server:home', 'enrolled-1'], 'manual': True}, data, execute)
        assert set(started) == set(cancelled) == {'server:home', 'enrolled-1'}
        assert all(r['status'] == 'timeout' for r in out['results'])
    asyncio.run(scenario())


@pytest.mark.parametrize('model', [None, 'wrong'])
def test_worker_rejects_missing_or_wrong_executed_model(model):
    agent = worker.Agent.__new__(worker.Agent)
    agent.node_id, agent.name, agent.ollama = 'enrolled-1', 'pc', 'http://local.invalid'
    agent.approved, agent.yielded, agent.gizmo_yield = True, False, False
    with patch.object(worker, 'jget', return_value={'models': [{'name': 'tiny'}]}), patch.object(agent, '_diagnostic_generate', return_value={'model': model, 'response': 'OK', 'done': True}):
        out = agent.diagnostic(body())
    assert not out['ok'] and out['error']['code'] == 'model_mismatch'


def test_worker_stream_manual_exempt_and_measures_ttft():
    agent = worker.Agent.__new__(worker.Agent)
    agent.node_id, agent.name, agent.ollama = 'enrolled-1', 'pc', 'http://local.invalid'
    agent.approved = agent.yielded = agent.gizmo_yield = True
    conn = Mock()
    conn.getresponse.return_value.status = 200
    conn.getresponse.return_value.readline.side_effect = [b'{"model":"tiny","response":"O"}', b'{"model":"tiny","response":"K","done":true}']
    with patch.object(worker, 'jget', return_value={'models': [{'name': 'tiny'}]}), patch.object(worker.http.client, 'HTTPConnection', return_value=conn):
        out = agent.diagnostic(body())
    assert out['ok'] and out['response'] == 'OK' and out['ttft_ms'] is not None
    assert out['actual']['confirmation'] == 'worker-reported'
    assert json.loads(conn.request.call_args.args[2])['stream'] is True
    conn.close.assert_called_once()


@pytest.mark.parametrize('done', [None, False, 'true', True])
def test_diagnostic_stream_requires_terminal_completion(done):
    frame = {'model': 'tiny', 'response': 'partial'}
    if done is not None:
        frame['done'] = done
    line = json.dumps(frame).encode() + b'\n'
    home = run(body(device='server:home', controller=None), lambda r: httpx.Response(200, content=line))
    agent = worker.Agent.__new__(worker.Agent)
    agent.node_id, agent.name, agent.ollama = 'enrolled-1', 'pc', 'http://local.invalid'
    agent.approved, agent.yielded, agent.gizmo_yield = True, False, False
    conn = Mock()
    conn.getresponse.return_value.status = 200
    conn.getresponse.return_value.readline.side_effect = [line, b'']
    with patch.object(worker, 'jget', return_value={'models': [{'name': 'tiny'}]}), patch.object(worker.http.client, 'HTTPConnection', return_value=conn):
        remote = agent.diagnostic(body())
    for out in (home, remote):
        assert out['ok'] is (done is True)
        if done is not True:
            assert out['error']['code'] == 'incomplete_stream'
    conn.close.assert_called_once()


@pytest.mark.parametrize('manual', [False, True, 'true'])
@pytest.mark.parametrize('when', ['before', 'headers', 'during', 'eof', 'error'])
def test_home_diagnostic_live_yield_and_response_cleanup(manual, when):
    async def scenario():
        data, hosts = fixture_data()
        live = set()
        yielded = when == 'before'
        closed = False
        class Stream(httpx.AsyncByteStream):
            async def __aiter__(self):
                nonlocal yielded
                assert bool(live) is (manual is not True)
                yield b'{"model":"tiny","response":"partial"}\n'
                yielded = True
                if when == 'error':
                    raise httpx.ReadError('closed by watcher')
                if when == 'eof':
                    return
                if manual is not True:
                    for response in list(live):
                        await response.aclose()
                yield b'{"model":"tiny","done":true}\n'
            async def aclose(self):
                nonlocal closed
                closed = True
        def send(request):
            nonlocal yielded
            if request.url.path == '/api/tags':
                return httpx.Response(200,json={'models':[]})
            if when == 'headers':
                yielded = True
            return httpx.Response(200, stream=Stream())
        async with httpx.AsyncClient(transport=httpx.MockTransport(send)) as client:
            out = await dt.run(body(device='server:home', controller=None, manual=manual), data, hosts, client,
                               'http://local.invalid', local_resps=live, yield_status=lambda: {'yielded': yielded})
        assert not live
        if manual is not True:
            assert not out['ok']
        elif when == 'eof':
            assert out['error']['code'] == 'incomplete_stream'
        elif when == 'error':
            assert not out['ok']
        else:
            assert out['ok']
        if when != 'before' or manual is True:
            assert closed
    asyncio.run(scenario())
