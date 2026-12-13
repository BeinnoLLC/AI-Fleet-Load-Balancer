import json
import sqlite3
import time
from types import SimpleNamespace

from dashboard_api import DashboardData, build_nodes
from device_tests import inventory
from event_log import _SCHEMA


def test_overview_inventory_retains_offline_controller_workers():
    pcs = [dict(name='offline', node_id='enrolled:offline', online=False,
                gizmo={'known': True, 'connected': True}, installer_ok=False,
                ollama_ok=False, customer_active=True,
                gpus=[{'index': 2, 'name': 'GPU', 'memory_total_mb': 4096}]),
           dict(name='unknown', node_id='enrolled:unknown')]
    sessions = {'cafe': SimpleNamespace(state={'nodes': pcs})}
    nodes = build_nodes([], tunnels=SimpleNamespace(sessions=sessions))
    data = inventory([], nodes, sessions)
    assert len(data['devices']) == 3
    d = next(d for d in data['devices'] if d['id'] == 'enrolled:offline')
    assert d['states'] == dict(gizmo_available=True, installer_ok=False,
                              heartbeat_online=False, inference_ready=False, user_active=True)
    assert d['gpus'][0]['index'] == 2
    assert all(v is None for v in data['devices'][-1]['states'].values())


def test_gpu_inventory_preserves_unknown_index_and_telemetry():
    data = inventory([], {'sites': [{'name': 'site', 'pcs': [
        {'node_id': 'pc', 'name': 'pc', 'gpu': 'GTX 1650', 'vram_gb': 4, 'installed': True}]}]}, {})
    pc = data['devices'][-1]
    assert pc['gpus'][0]['index'] is None
    assert pc['gpus'][0]['vram_total_mb'] == 4096
    assert pc['gpus'][0]['vram_used_mb'] is None
    assert pc['states']['installer_ok'] is None


def test_gpu_outcomes_are_attributed_only_with_evidence(tmp_path):
    db = tmp_path / 'events.db'
    c = sqlite3.connect(db)
    c.executescript(_SCHEMA)
    def event(kind='request', up='gpu0', status=200, why=None, age=0, path='/api/generate'):
        c.execute('INSERT INTO events(ts,ts_iso,kind,chosen_upstream,status,why,path) VALUES(?,?,?,?,?,?,?)',
                  (time.time()-age, 'now', kind, up, status, json.dumps(why), path))
    event()
    event(kind='error', status=200)
    event(status=503)
    event(status=None)
    event(age=90000)
    event(path='/api/tags')
    event(up='gpu1')
    event(up='multi')
    event(up='controller')
    event(kind='test', why={'selected': {'device': 'pc'}, 'actual': {'device': 'other', 'gpu': 0, 'confirmed': True}})
    event(kind='test', why={'actual': {'device': 'pc', 'gpu': 0, 'confirmed': False}})
    event(kind='test', why={'actual': {'device': 'pc', 'gpu': 0, 'confirmed': True}})
    event(kind='test', status=502, why={'actual': {'device': 'pc', 'gpu': 0, 'confirmed': True}})
    c.commit()
    c.close()
    devices = [{'id': n, 'host_label': n, 'kind': 'server', 'controller': None,
                'gpus': [{'index': i} for i in indices]} for n, indices in
               [('gpu0', [0]), ('gpu1', [1]), ('multi', [0, 1]), ('empty', [0])]]
    devices.append({'id': 'pc', 'host_label': 'pc', 'kind': 'pc', 'controller': {'id': 'controller'}, 'gpus': [{'index': 0}]})
    data = DashboardData(str(db)).gpu_outcomes(devices, [], lambda u: u)
    assert data['gpu0']['0']['samples'] == 3
    assert data['gpu0']['0']['success_rate'] == 33.3
    assert data['gpu1']['1']['success_rate'] == 100
    assert data['pc']['0']['samples'] == 2
    assert data['pc']['0']['success_rate'] == 50
    for name in ('multi', 'empty'):
        assert all(g['success_rate'] is None and g['samples'] == 0 for g in data[name].values())
    assert data['pc']['0']['window'] == '24h'
    assert data['pc']['0']['until'] - data['pc']['0']['since'] == 86400
