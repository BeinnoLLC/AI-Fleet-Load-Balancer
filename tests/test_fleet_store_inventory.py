import copy
import os
import subprocess
import sys
import types

import pytest

import fleet_store
from fleet_store import FleetStore, inventory_fingerprint

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def make_device(dev_id='server:pc', **over):
    d = {'id': dev_id, 'name': dev_id, 'kind': 'server', 'controller': None, 'host_label': dev_id,
         'cpu_pct': 10.0, 'ram_used_mb': 4000, 'ram_total_mb': 16000, 'inflight': 0,
         'last_job': {'model': 'm', 'tokens_per_s': 30.0, 'finished_at': 100.0},
         'loaded_models': [{'name': 'm', 'size_vram': 1000, 'expires_at': '2026-12-16T10:00:00+00:00'}],
         'loaded_models_at': 100.0, 'model_inventory_at': 100.0, 'model_inventory_age_s': 1.0,
         'model_inventory_status': 'verified', 'model_inventory_source': 'own_ollama',
         '_model_inventory_received_monotonic': 5.0,
         'gpus': [{'index': 0, 'name': 'RTX', 'vram_total_mb': 24000, 'vram_used_mb': 1000, 'driver': '555',
                   'gpu_temp_c': 40, 'gpu_util_pct': 5, 'outcomes': [3, 0]}],
         'models': [{'name': 'm', 'digest': 'sha256:a', 'size': 1}],
         'states': {'heartbeat_online': True, 'inference_ready': True, 'user_active': False},
         'last_seen': {'heartbeat': '2026-12-16T10:00:00+00:00', 'inventory': None, 'gizmo': None}}
    d.update(over)
    return d


def poll(store, *devices):
    store.inventory({'devices': [copy.deepcopy(d) for d in devices], 'controllers': []})


def snapshots(store, dev_id='server:pc'):
    return store.db.execute('SELECT id FROM inventory_snapshots WHERE device_id=? ORDER BY id', (dev_id,)).fetchall()


@pytest.fixture
def clock(monkeypatch):
    now = [1_000_000.0]
    monkeypatch.setattr(fleet_store, 'time', types.SimpleNamespace(time=lambda: now[0]))
    monkeypatch.setenv('FLEET_INVENTORY_PERSIST_S', '300')
    return now


@pytest.fixture
def store(tmp_path, clock):
    s = FleetStore(str(tmp_path / 'inv.db'))
    yield s
    s.close()


def test_first_poll_stores_a_row_and_unchanged_device_adds_none(store, clock):
    poll(store, make_device())
    clock[0] += 10
    poll(store, make_device())
    clock[0] += 10
    poll(store, make_device())
    assert len(snapshots(store)) == 1
    assert store.db.execute('SELECT count(*) FROM health_samples').fetchone()[0] == 3


def test_changed_models_or_states_store_a_new_row(store, clock):
    poll(store, make_device())
    clock[0] += 10
    poll(store, make_device(models=[{'name': 'm', 'digest': 'sha256:a', 'size': 1}, {'name': 'n', 'digest': 'sha256:b', 'size': 2}]))
    assert len(snapshots(store)) == 2
    clock[0] += 10
    poll(store, make_device(states={'heartbeat_online': False, 'inference_ready': True, 'user_active': False}))
    assert len(snapshots(store)) == 3
    clock[0] += 10
    poll(store, make_device(states={'heartbeat_online': False, 'inference_ready': True, 'user_active': False}))
    assert len(snapshots(store)) == 3


def test_volatile_fields_alone_store_no_row_but_health_samples_stay_fresh(store, clock):
    poll(store, make_device())
    clock[0] += 10
    volatile = make_device(cpu_pct=99.0, ram_used_mb=9000, inflight=3,
                           last_job={'model': 'm', 'tokens_per_s': 12.0, 'finished_at': 200.0},
                           loaded_models=[{'name': 'm', 'size_vram': 1000, 'expires_at': '2026-12-16T11:00:00+00:00'}],
                           loaded_models_at=200.0, model_inventory_at=200.0, model_inventory_age_s=77.0,
                           _model_inventory_received_monotonic=6.0,
                           gpus=[{'index': 0, 'name': 'RTX', 'vram_total_mb': 24000, 'vram_used_mb': 20000, 'driver': '555',
                                  'gpu_temp_c': 80, 'gpu_util_pct': 99, 'outcomes': [9, 1]}],
                           last_seen={'heartbeat': '2026-12-16T10:05:00+00:00', 'inventory': '2026-12-16T10:05:00+00:00', 'gizmo': None})
    assert inventory_fingerprint(volatile) == inventory_fingerprint(make_device())
    poll(store, volatile)
    assert len(snapshots(store)) == 1
    rows = store.db.execute('SELECT util, temp_c, vram_used_mb, cpu_pct FROM health_samples ORDER BY id').fetchall()
    assert [tuple(r) for r in rows] == [(5, 40, 1000, 10.0), (99, 80, 20000, 99.0)]


def test_non_volatile_gpu_and_identity_changes_change_the_fingerprint():
    base = make_device()
    other_gpu = make_device(gpus=[{**base['gpus'][0], 'name': 'RTX 2'}])
    assert inventory_fingerprint(other_gpu) != inventory_fingerprint(base)
    assert inventory_fingerprint(make_device(model_inventory_status='stale')) != inventory_fingerprint(base)
    assert inventory_fingerprint(make_device(ram_total_mb=32000)) != inventory_fingerprint(base)


def test_row_is_stored_again_after_persist_interval(store, clock):
    poll(store, make_device())
    clock[0] += 299
    poll(store, make_device())
    assert len(snapshots(store)) == 1
    clock[0] += 1
    poll(store, make_device())
    assert len(snapshots(store)) == 2
    clock[0] += 299
    poll(store, make_device())
    assert len(snapshots(store)) == 2   # the interval restarts from the last stored row


def test_persist_interval_is_read_from_env(store, clock, monkeypatch):
    monkeypatch.setenv('FLEET_INVENTORY_PERSIST_S', '30')
    poll(store, make_device())
    clock[0] += 31
    poll(store, make_device())
    assert len(snapshots(store)) == 2


def test_new_process_stores_a_first_row_even_if_unchanged(tmp_path, clock):
    path = str(tmp_path / 'restart.db')
    first = FleetStore(path)
    poll(first, make_device())
    first.close()
    clock[0] += 5
    second = FleetStore(path)
    poll(second, make_device())
    clock[0] += 5
    poll(second, make_device())
    assert len(snapshots(second)) == 2
    second.close()


def test_devices_returns_newest_row_per_device(store, clock):
    a, b = make_device('server:a'), make_device('server:b')
    poll(store, a, b)
    clock[0] += 10
    poll(store, make_device('server:a', models=[{'name': 'new', 'digest': None, 'size': None}]), b)
    clock[0] += 10
    poll(store, make_device('server:a', models=[{'name': 'newer', 'digest': None, 'size': None}]), b)
    latest = {d['id']: d for d in store.devices()}
    assert set(latest) == {'server:a', 'server:b'}
    assert [m['name'] for m in latest['server:a']['models']] == ['newer']
    assert [m['name'] for m in latest['server:b']['models']] == ['m']
    assert len(snapshots(store, 'server:a')) == 3 and len(snapshots(store, 'server:b')) == 1


def test_keep_s_default_is_zero_and_prune_does_nothing(store, clock, tmp_path):
    env = {k: v for k, v in os.environ.items() if k != 'FLEET_INVENTORY_KEEP_S'}
    out = subprocess.run([sys.executable, '-c', 'import fleet_store; print(fleet_store.FleetStore.INVENTORY_KEEP_S)'],
                         cwd=ROOT, env=env, capture_output=True, text=True, check=True).stdout
    assert float(out) == 0.0
    store.INVENTORY_KEEP_S = 0.0
    for n in range(3):
        store.insert('inventory_snapshots', dict(observed_at=1.0 + n, device_id='server:pc', device_json='{}'))
    store.db.commit()
    assert store.prune_inventory(now=clock[0] + 10 ** 9) == 0
    assert len(snapshots(store)) == 3
    clock[0] += 10 ** 6
    poll(store, make_device())
    assert len(snapshots(store)) == 4


def test_prune_still_works_when_keep_s_is_set(store, clock, monkeypatch):
    monkeypatch.setattr(FleetStore, 'INVENTORY_KEEP_S', 100.0)
    now = clock[0]
    for dev in ('server:a', 'server:b'):
        for age in (1000, 500, 50, 0):
            store.insert('inventory_snapshots', dict(observed_at=now - age, device_id=dev, device_json='{}'))
    store.db.commit()
    assert store.prune_inventory(now) == 4
    for dev in ('server:a', 'server:b'):
        assert len(snapshots(store, dev)) == 2
    # a device whose every row is old keeps its latest one
    store.insert('inventory_snapshots', dict(observed_at=now - 5000, device_id='server:old', device_json='{}'))
    store.insert('inventory_snapshots', dict(observed_at=now - 4000, device_id='server:old', device_json='{}'))
    store.db.commit()
    assert store.prune_inventory(now) == 1
    assert len(snapshots(store, 'server:old')) == 1


def test_prune_is_bounded_by_batch(store, clock, monkeypatch):
    monkeypatch.setattr(FleetStore, 'INVENTORY_KEEP_S', 100.0)
    for n in range(10):
        store.insert('inventory_snapshots', dict(observed_at=clock[0] - 1000 + n, device_id='server:pc', device_json='{}'))
    store.db.commit()
    assert store.prune_inventory(clock[0], batch=4) == 4
    assert len(snapshots(store)) == 6


def test_malformed_env_falls_back_to_defaults_at_import():
    env = {**os.environ, 'FLEET_INVENTORY_KEEP_S': 'abc', 'FLEET_INVENTORY_PRUNE_BATCH': '1.5x'}
    out = subprocess.run([sys.executable, '-c',
                          'import fleet_store as f; print(f.FleetStore.INVENTORY_KEEP_S, f.FleetStore.INVENTORY_PRUNE_BATCH)'],
                         cwd=ROOT, env=env, capture_output=True, text=True, check=True).stdout
    assert out.split() == ['0.0', '2000']


def test_concurrent_inventory_calls_insert_one_row_per_device(store, clock):
    import threading
    devices = [make_device(f'server:{n}') for n in range(5)]
    barrier = threading.Barrier(2)

    def run():
        barrier.wait()
        for _ in range(20):
            poll(store, *devices)

    threads = [threading.Thread(target=run) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    for d in devices:
        assert len(snapshots(store, d['id'])) == 1
