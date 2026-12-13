import json
import sqlite3

import pytest

from device_history import read_history
from event_log import _SCHEMA
from gpu_monitor import FleetMonitor

NOW = 1800000000


@pytest.fixture
def recorded(tmp_path):
    path = tmp_path / 'events.db'
    db = sqlite3.connect(path)
    db.executescript(_SCHEMA)

    def write(kind='request', host='home', age=10, status=200, trace=None, path='/api/generate'):
        db.execute('INSERT INTO events(ts,ts_iso,kind,chosen_upstream,status,why,path) VALUES(?,?,?,?,?,?,?)',
                   (NOW-age, 'recorded', kind, host, status, json.dumps(trace), path))
        db.commit()
    yield str(path), write
    db.close()


def device(site=False, indices=(0,)):
    return dict(id='worker' if site else 'server:home', kind='pc' if site else 'server',
                controller={'id': 'cafe'} if site else None, host_label='home',
                gpus=[{'index': i} for i in indices])


def read(path, site=False, range_='1h', samples=None, **kwargs):
    return read_history(path, device(site), range_, samples or {}, lambda h: h, now=NOW, **kwargs)


def test_full_window_not_latest_500_and_model_perf(recorded):
    path, write = recorded
    write(age=7200)
    for _ in range(510):
        write()
    write(kind='error', status=500)
    write(kind='request', status=None)
    write(kind='routing')
    write(path='/api/tags')
    write(host='cafe')
    write(kind='model_perf', trace={'tok_s': 23.5})
    h = read(path, range_='6h')
    assert sum(p[1] for p in h['series']['requests']['points']) == 513
    assert sum(p[1] for p in h['series']['errors']['points']) == 1
    assert h['series']['tokens_per_s']['points'][0][1] == 23.5
    assert h['series']['success_rate']['points'][-1][1] == round(510 / 511 * 100, 2)
    assert len(h['recent_events']) == 100
    assert len(h['recent_errors']) == 1
    assert sum(p[1] for p in read(path)['series']['requests']['points']) == 512


def test_pc_never_inherits_controller_or_name_based_telemetry(recorded):
    path, write = recorded
    write(host='home')
    write(host='cafe')
    write(kind='model_perf', trace={'tok_s': 12})
    samples = {'series': {'home·GPU0': {'t': [(NOW-1)*1000], 'v': [3], 'u': [20]}}}
    h = read(path, site=True, samples=samples)
    assert all(not s['collected'] and not s['points'] for s in h['series'].values())
    assert h['recent_events'] == []
    write(kind='test', status=502, trace={'selected': {'device': 'worker'},
          'actual': {'device': 'different', 'confirmed': True, 'gpu': 0}, 'tokens_per_s': 90})
    write(kind='test', trace={'selected': {'device': 'worker'},
          'actual': {'device': 'worker', 'confirmed': True, 'gpu': 0}, 'tokens_per_s': 18})
    h = read(path, site=True)
    assert sum(p[1] for p in h['series']['requests']['points']) == 2
    assert h['series']['success_rate']['points'][0][1] == 50
    assert [p[1] for p in h['series']['tokens_per_s']['points']] == [18]
    assert sum(p[1] for p in h['gpus']['0']['requests']['points']) == 1
    assert len(read(path, site=True, gpu_index='0')['recent_events']) == 1


def test_gpu_samples_units_nulls_ranges_and_no_cross_gpu(recorded):
    path, write = recorded
    samples = {'window_s': 600000, 'series': {'home·GPU0': {
        't': [(NOW-4000)*1000, (NOW-20)*1000, (NOW-10)*1000],
        'v': [2, None, 0], 'u': [30, 0, None], 'c': [50, None, 42], 'measured': True}}}
    h = read(path, samples=samples)
    assert h['series']['vram_used_mb']['points'][0][1] == 0
    assert h['series']['gpu_util_pct']['points'][0][1] == 0
    assert h['series']['gpu_temp_c']['points'][0][1] == 42
    assert h['gpu_retention_s'] == 600
    assert len(read(path, samples=samples, range_='6h')['series']['vram_used_mb']['points']) == 2
    assert not read(path, samples=samples, gpu_index='1')['series']['vram_used_mb']['collected']
    samples['series']['home·GPU0'].pop('measured')
    assert not read(path, samples=samples)['series']['vram_used_mb']['collected']


def test_multiple_gpus_do_not_get_guessed_traffic(recorded):
    path, write = recorded
    write()
    h = read_history(path, device(indices=(0, 1)), '1h', {}, lambda h: h, now=NOW)
    assert h['series']['requests']['collected']
    assert all(not g['requests']['collected'] for g in h['gpus'].values())


def test_missing_db_is_not_empty_collected_data(tmp_path):
    h = read(str(tmp_path / 'missing.db'))
    assert not h['events_available']
    assert all(not s['collected'] for s in h['series'].values())
    assert not (tmp_path / 'missing.db').exists()


def test_monitor_records_missing_as_null_and_temperature(tmp_path):
    monitor = FleetMonitor.__new__(FleetMonitor)
    monitor.state = {'home': {'reachable': True, 'gpus': [{'index': 0, 'temperature_c': 42}]}}
    monitor.history = {}
    monitor.hist_path = str(tmp_path / 'history.json')
    monitor._hist_flush_at = float('inf')
    monitor._record_history()
    s = monitor.history['home·GPU0']
    assert s['v'] == [None] and s['u'] == [None] and s['c'] == [42]
    monitor.state['home']['gpus'][0].update(memory_used_mb=0, utilization_pct=0)
    monitor._record_history()
    assert s['v'] == [None, 0] and s['u'] == [None, 0]


def test_history_endpoint_validation_and_gpu_filter(recorded, monkeypatch):
    import ast
    import asyncio
    from pathlib import Path
    from types import SimpleNamespace
    from fastapi.responses import JSONResponse
    import device_history

    path, write = recorded
    write()
    source = ast.parse(Path('ollama_front.py').read_text())
    handler = next(n for n in ast.walk(source) if isinstance(n, ast.AsyncFunctionDef) and n.name == 'gpu_device_history')
    handler.decorator_list = []

    async def inventory():
        return {'devices': [device()]}

    async def thread(fn, *args, **kwargs):
        return fn(*args, **kwargs, now=NOW)

    scope = dict(store=SimpleNamespace(history=lambda *_: {}, devices=lambda: [device()]), device_inventory=inventory, state={}, events=SimpleNamespace(db_path=path),
                 asyncio=SimpleNamespace(to_thread=thread), device_history=device_history,
                 _dash_name_of=lambda: lambda h: h, JSONResponse=JSONResponse)
    exec(compile(ast.Module(body=[handler], type_ignores=[]), 'ollama_front.py', 'exec'), scope)
    call = scope['gpu_device_history']
    assert asyncio.run(call('missing')).status_code == 404
    assert asyncio.run(call('server:home', 'bad')).status_code == 400
    for range_ in ('1h', '6h', '24h', '7d'):
        h = asyncio.run(call('server:home', range_, '0'))
        assert h['range'] == range_
        assert h['series']['requests']['points'][0][1] == 1
