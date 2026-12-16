import json
import sqlite3
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from fleet_store import FleetStore
from fleet_diagnostic import result
import fleet_site


@pytest.mark.parametrize('version', [1, 2, 3])
def test_migration_failure_rolls_back_and_retries(version):
    class Interrupted(sqlite3.Connection):
        fail = True
        def execute(self, sql, parameters=()):
            if self.fail and sql.startswith(f'INSERT INTO schema_version VALUES({version},'):
                raise sqlite3.OperationalError('interrupted migration')
            return super().execute(sql, parameters)
    db = sqlite3.connect(':memory:', factory=Interrupted)
    with patch('fleet_store.sqlite3.connect', return_value=db):
        with pytest.raises(sqlite3.OperationalError):
            FleetStore(':memory:')
        if version == 1:
            assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='test_runs'").fetchone()
        elif version == 2:
            assert 'actual_digest' not in {r[1] for r in db.execute('PRAGMA table_info(test_runs)')}
        else:
            assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='pc_model_lists'").fetchone()
        db.fail = False
        store = FleetStore(':memory:')
        assert len(db.execute('SELECT * FROM schema_version').fetchall()) == 3
        store.close()


def test_recover_partial_schema_without_losing_rows(tmp_path):
    path = tmp_path / 'partial.db'
    store = FleetStore(path)
    p = {'device': 'server:home', 'model': 'm'}
    store.save_test(p, result(p))
    with store.db:
        store.db.execute('DELETE FROM schema_version')
        store.db.execute('DROP TABLE telemetry_snapshots')
        store.db.execute('DROP INDEX inventory_latest')
    store.close()
    store = FleetStore(path)
    assert len(store.latest()) == 1
    assert len(store.db.execute('SELECT * FROM schema_version').fetchall()) == 3
    store.close()


@pytest.mark.parametrize('abort,raises,manual', [(True, False, False), (True, True, False), (False, False, False), (True, False, True)])
def test_controller_mid_diagnostic_yield(abort, raises, manual):
    site = fleet_site.Site.__new__(fleet_site.Site)
    site.controller_id = 'site'
    site.lock = threading.RLock()
    site.conns = {}
    site.pcs = {'pc': {'model_inventory_source': 'own_ollama', 'model_inventory_status': 'verified', 'model_inventory_age_s': 0, '_model_inventory_received_monotonic': time.monotonic(), 'ts': time.time(), 'models': [{'name': 'm'}], 'ip': 'worker.invalid'}}
    site.fst = SimpleNamespace(_read=lambda: {'nodes': {'pc': {'role': 'pc', 'node_id': 'worker', 'status': 'approved', 'token': 't'}}})
    active = False
    site.effective_yield = lambda *_: active
    body = {'device': 'worker', 'model': 'm', 'manual': manual}
    out = result(body)
    out['ok'] = True
    out['actual'].update(device='worker', confirmed=True)
    conn = Mock()
    def read():
        nonlocal active
        assert (conn in site.conns.get('pc', set())) is (not manual)
        active = True
        if abort:
            site.abort_inflight('pc')
            active = False  # cancellation must remain sticky after eligibility returns
        if raises:
            raise OSError('socket closed')
        return json.dumps(out).encode()
    conn.getresponse.return_value.read = read
    with patch.object(fleet_site.http.client, 'HTTPConnection', return_value=conn):
        response = json.loads(b''.join(site.diagnostic(body)[2]))
    assert response['ok'] is (manual and not raises)
    if not manual:
        assert response['error']['code'] == 'reserved_for_user'
    elif raises:
        assert response['error']['code'] == 'controller_unreachable'
    assert not site.conns.get('pc')
    conn.close.assert_called()


def test_legacy_history_retains_unmigrated_events(tmp_path):
    from event_log import EventLog
    from device_history import read_history
    path = str(tmp_path / 'history.db')
    events = EventLog(path)
    store = FleetStore(path)
    original = events.log('test', chosen_upstream='http://home:1', status=200)
    migrated = events.log('test', chosen_upstream='http://home:1', status=200)
    p = {'device': 'server:home', 'model': 'm'}
    out = result(p)
    out.update(ok=True, source_event_id=migrated)
    store.save_test(p, out)
    device = {'id': 'server:home', 'kind': 'server', 'host_label': 'home', 'gpus': []}
    h = read_history(path, device, '1h', {}, lambda u: 'home')
    assert original != migrated
    assert sum(v for _, v in h['series']['requests']['points']) == 2
    assert len(h['recent_events']) == 2
    store.close()
    events.close()


def test_worker_disconnect_closes_inference_connection():
    import fleet_nodeagent
    agent = fleet_nodeagent.Agent.__new__(fleet_nodeagent.Agent)
    agent.ollama = 'http://localhost:11435'
    agent.approved = True
    agent.yielded = agent.gizmo_yield = False
    agent.inflight = set()
    agent.inflight_lock = threading.Lock()
    closed = threading.Event()
    conn = Mock()
    conn.sock.shutdown.side_effect = lambda *_: closed.set()
    def read():
        assert closed.wait(2), 'disconnect did not propagate to inference socket'
        return b'{"done":true,"model":"m"}\n'
    conn.getresponse.return_value.status = 200
    conn.getresponse.return_value.readline = read
    peer = Mock(recv=lambda *_: b'')
    body = {'device': 'worker', 'model': 'm', 'manual': False}
    with patch.object(fleet_nodeagent.http.client, 'HTTPConnection', return_value=conn), patch.object(fleet_nodeagent.select, 'select', return_value=([peer], [], [])):
        with pytest.raises(ConnectionAbortedError):
            agent._diagnostic_generate(body, result(body), time.monotonic(), time.monotonic()+5, peer)
    assert not agent.inflight
    conn.close.assert_called()


def test_legacy_url_logging_resolves_device(tmp_path):
    import ast
    from pathlib import Path
    import device_tests
    from event_log import EventLog
    store = FleetStore(str(tmp_path / 'legacy.db'))
    store.inventory(device_tests.inventory([{'name': 'home', 'url': 'http://home:1'}], {}, {}))
    events = EventLog(store.path)
    source = ast.parse(Path('ollama_front.py').read_text())
    fn = next(n for n in ast.walk(source) if isinstance(n, ast.FunctionDef) and n.name == '_log_and_track')
    scope = dict(_orig_log=events.log, json=json, store=store, device_tests=device_tests,
                 _dash_name_of=lambda: lambda url: 'home' if url == 'http://home:1' else url,
                 mstats=Mock())
    exec(compile(ast.Module(body=[fn], type_ignores=[]), 'ollama_front.py', 'exec'), scope)
    event_id = scope['_log_and_track']('test', chosen_upstream='http://home:1', model='m', status=200)
    row = store.db.execute('SELECT device_id,result_json FROM test_runs').fetchone()
    assert row['device_id'] == 'server:home'
    assert json.loads(row['result_json'])['source_event_id'] == event_id
    store.close()
    events.close()


@pytest.mark.parametrize('manual', [None, False, 'true', 1, True])
def test_pinned_front_auth_and_manual_scope(monkeypatch, manual):
    import ast
    import asyncio
    import os
    from pathlib import Path
    from fastapi import Request
    from fastapi.responses import JSONResponse
    from unittest.mock import AsyncMock
    tree = ast.parse(Path('ollama_front.py').read_text())
    fn = next(n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name == 'pinned_diagnostic')
    fn.decorator_list = []
    proxy = AsyncMock(return_value='pinned')
    scope = dict(os=os, Request=Request, JSONResponse=JSONResponse, _proxy_once=proxy)
    exec(compile(ast.Module(body=[fn], type_ignores=[]), 'ollama_front.py', 'exec'), scope)
    async def scenario():
        for configured, supplied, allowed in [('', '', False), ('secret', '', False), ('secret', 'wrong', False), ('secret', 'secret', True)]:
            monkeypatch.setenv('FLEET_DIAGNOSTIC_TOKEN', configured)
            req = SimpleNamespace(headers={'x-fleet-diagnostic-token': supplied}, state=SimpleNamespace(),
                                  json=AsyncMock(return_value={'manual': manual, 'model': 'openjev:latest'}))
            reply = await scope['pinned_diagnostic'](req)
            if allowed:
                assert reply == 'pinned'
                assert req.state.pinned_diagnostic
                assert req.state.manual_diagnostic is (manual is True)
            else:
                assert reply.status_code == 403
                assert not hasattr(req.state, 'pinned_diagnostic')
        assert proxy.await_count == 1
    asyncio.run(scenario())


@pytest.mark.parametrize('pinned,manual', [(False, False), (True, False), (True, True)])
def test_front_spoofed_header_cannot_bypass_lease_or_pin_elsewhere(pinned, manual):
    import ast
    import asyncio
    from pathlib import Path
    from fastapi.responses import JSONResponse, Response, StreamingResponse
    from fastapi import Request
    from unittest.mock import AsyncMock
    tree = ast.parse(Path('ollama_front.py').read_text())
    fn = next(n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name == '_proxy_once')
    captured = []
    class ReachedBackend(Exception):
        pass
    def build_request(method, url, **kwargs):
        captured.append((url, kwargs))
        raise ReachedBackend()
    scope = dict(Request=Request, StreamingResponse=StreamingResponse, Response=Response, JSONResponse=JSONResponse,
                 time=time, json=json, HOP=set(), HOP_HEADER='x-fleet-hop', YIELD_EXEMPT_HEADER='x-fleet-yield-exempt', UPSTREAM='http://local',
                 state={'gpu': None, 'client': SimpleNamespace(build_request=build_request)},
                 _read_lease=lambda: {'holder': 'user'}, events=Mock(), _proxy_lease_retry_after=lambda: 10,
                 _proxy_read_timeout=lambda: 120, _request_max_s=lambda: 3600, _host_cfg_for=lambda _: {},
                 _num_ctx_variant=AsyncMock(return_value=None), httpx=__import__('httpx'), device_select=__import__('device_select'), os=__import__('os'),
                 fleet_admission=__import__('fleet_admission'), _site_ctx=lambda path, body: None,
                 _send_variants=lambda path, body: None)
    exec(compile(ast.Module(body=[fn], type_ignores=[]), 'ollama_front.py', 'exec'), scope)
    req = SimpleNamespace(url=SimpleNamespace(path='/gpu/diagnostic/generate' if pinned else '/api/generate'),
        state=SimpleNamespace(pinned_diagnostic=pinned, manual_diagnostic=manual),
        headers={'x-fleet-hop': '1', 'x-fleet-diagnostic': '1', 'x-fleet-diagnostic-token': 'secret'},
        client=None, method='POST', query_params={}, body=AsyncMock(return_value=b'{"model":"openjev:latest"}'))
    async def scenario():
        if manual:
            with pytest.raises(ReachedBackend):
                await scope['_proxy_once'](req)
            assert captured[0][0] == 'http://local/api/generate'
            assert json.loads(captured[0][1]['content'])['model'] == 'openjev:latest'
            assert 'x-fleet-diagnostic-token' not in captured[0][1]['headers']
        else:
            assert (await scope['_proxy_once'](req)).status_code == 503
            assert not captured
    asyncio.run(scenario())


def test_stop_keeps_host_lock_across_batches(tmp_path):
    import asyncio
    from device_tests import inventory
    from diagnostic_batches import DiagnosticBatches
    from fleet_scheduler import HostScheduler
    async def scenario():
        store = FleetStore(tmp_path / 'stop.db')
        scheduler = HostScheduler()
        entered, release = asyncio.Event(), asyncio.Event()
        starts = []
        async def execute(p, admit):
            async def worker():
                if not admit():
                    return None
                starts.append(p['batch_id'])
                entered.set()
                await release.wait()
                return result(p)
            return await scheduler.run('same-host', worker)
        data = inventory([{'name': 'home', 'url': 'http://home', 'models': ['m']}], {}, {})
        manager = DiagnosticBatches(store, execute, scheduled_execute=execute)
        payload = {'targets': [{'device': 'server:home', 'model': 'm'}]}
        first = manager.start(payload, data)
        await entered.wait()
        first_task = manager.tasks[first['batch_id']]
        await manager.stop(first['batch_id'])
        assert scheduler.hosts['same-host'].locked()
        second = manager.start(payload, data)
        second_task = manager.tasks[second['batch_id']]
        await asyncio.sleep(.01)
        assert starts == [first['batch_id']]
        release.set()
        await asyncio.gather(first_task, second_task)
        assert starts == [first['batch_id'], second['batch_id']]
        store.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('manual', [None, False, 'true', 1])
def test_nonmanual_worker_and_hub_fail_before_inference(manual):
    from test_device_tests import body, fixture_data, run
    import fleet_nodeagent
    p = body(manual=manual)
    if manual is None:
        p.pop('manual')
    data, hosts = fixture_data(active=True)
    send = Mock(side_effect=AssertionError('must not infer'))
    assert run(p, send, data, hosts)['error']['code'] == 'reserved_for_user'
    worker = fleet_nodeagent.Agent.__new__(fleet_nodeagent.Agent)
    worker.node_id, worker.name = p['device'], 'pc'
    worker.approved = worker.yielded = worker.gizmo_yield = True
    assert worker.diagnostic(p)['error']['code'] == 'reserved_for_user'
    send.assert_not_called()


@pytest.mark.parametrize('blocked_by', ['host', 'slots'])
def test_stop_cancels_scheduler_waiters_before_inference(tmp_path, blocked_by):
    import ast
    import asyncio
    from pathlib import Path
    from unittest.mock import AsyncMock
    import device_tests
    from diagnostic_batches import DiagnosticBatches
    from fleet_scheduler import HostScheduler

    async def scenario():
        store = FleetStore(tmp_path / 'admission.db')
        scheduler = HostScheduler(concurrency=1)
        entered, release, waiting = asyncio.Event(), asyncio.Event(), asyncio.Event()
        hosts = [{'name': 'home', 'url': 'http://home', 'models': ['m']}]
        data = device_tests.inventory(hosts, {}, {})
        machine = data['devices'][0]['machine_id']
        async def running():
            entered.set()
            await release.wait()
        blocker = asyncio.create_task(scheduler.run(machine if blocked_by == 'host' else 'other', running))
        await entered.wait()
        async def inventory():
            waiting.set()
            return data
        infer = AsyncMock(side_effect=AssertionError('stopped waiter must not infer'))
        fn = next(n for n in ast.walk(ast.parse(Path('ollama_front.py').read_text()))
                  if isinstance(n, ast.AsyncFunctionDef) and n.name == 'targeted_test')
        scope = dict(asyncio=asyncio, time=time, json=json, httpx=__import__('httpx'),
                     device_inventory=inventory, scheduler=scheduler, store=store, events=Mock(),
                     state={'client': None}, staging=False, UPSTREAM='http://unused',
                     _yield_status=lambda: {}, device_tests=SimpleNamespace(
                         run=infer, result=result, timeout_s=device_tests.timeout_s))
        exec(compile(ast.Module(body=[fn], type_ignores=[]), 'ollama_front.py', 'exec'), scope)
        execute = scope['targeted_test']
        manager = DiagnosticBatches(store, execute, scheduled_execute=execute)
        state = manager.start({'targets': [{'device': 'server:home', 'model': 'm'}]}, data)
        task = manager.tasks[state['batch_id']]
        await waiting.wait()
        assert store.get_batch(state['batch_id'])['rows'][0]['status'] == 'queued'
        stopped = await manager.stop(state['batch_id'])
        assert stopped['rows'][0]['status'] == 'cancelled'
        assert not blocker.done()
        release.set()
        await asyncio.wait_for(asyncio.gather(blocker, task), 2)
        saved = store.get_batch(state['batch_id'])
        assert saved['status'] == 'cancelled'
        assert saved['rows'][0]['result'] is None
        infer.assert_not_awaited()
        assert all(c.args[0] == 'route' and json.loads(c.kwargs['why'])['state'] == 'queued' for c in scope['events'].log.call_args_list)
        assert store.latest()[0]['status'] == 'skipped'
        store.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('reported,yielded,expected', [(None, True, True), (None, False, False),
                                                      (False, True, False), (True, False, True)])
def test_inventory_preserves_remote_activity(reported, yielded, expected):
    import ast
    import asyncio
    from pathlib import Path
    from unittest.mock import AsyncMock
    import device_tests
    fn = next(n for n in ast.walk(ast.parse(Path('ollama_front.py').read_text()))
              if isinstance(n, ast.AsyncFunctionDef) and n.name == 'device_inventory')
    host = {'name': 'remote', 'url': 'http://remote', 'yielded': yielded}
    gpu = SimpleNamespace(snapshot=lambda: [dict(host)], hosts=SimpleNamespace(load=lambda: [host]),
                          state={'remote': {'user_active': reported, 'yielded': yielded}})
    store = Mock(latest=lambda: [], last_tested=lambda: {})
    scope = dict(staging=False, state={'gpu': gpu}, store=store, device_tests=device_tests,
                 gpu_nodes=AsyncMock(return_value={}), app=SimpleNamespace(state=SimpleNamespace()),
                 asyncio=SimpleNamespace(to_thread=AsyncMock(return_value={})),
                 dash=Mock(gpu_outcomes=lambda *_: {}), _dash_name_of=lambda: {})
    exec(compile(ast.Module(body=[fn], type_ignores=[]), 'ollama_front.py', 'exec'), scope)
    data = asyncio.run(scope['device_inventory']())
    assert data['devices'][0]['states']['user_active'] is expected
