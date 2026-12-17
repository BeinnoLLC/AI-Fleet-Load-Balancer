"""Append-only dashboard records, sharing the app event database."""
import hashlib
import os
import json
import sqlite3
import threading
import time
from datetime import datetime, timezone
import uuid

import fleet_db

# Keys dropped (at any depth) from a device before it is fingerprinted for inventory_snapshots.
# Each one changes on (nearly) every poll without the device itself changing; everything else in the
# device dict (identity, kind, controller, models, GPU names/VRAM totals, states, model_inventory_*
# status/source/label/error, loaded model names, last_tested_at, tokens_per_s, last_error) is content.
# Evidence: device_tests.inventory() row() plus ollama_front.device_inventory().
INVENTORY_VOLATILE_KEYS = frozenset({
    'last_seen',                            # heartbeat/inventory/gizmo ISO times
    'cpu_pct', 'ram_used_mb',               # live CPU/RAM usage (ram_total_mb is static, kept)
    'inflight',                             # live request count
    'last_job',                             # last finished job: finished_at/tokens_per_s change per job
    'loaded_models_at',                     # timestamp of the controller's /api/ps read
    'expires_at',                           # loaded_models[].expires_at, pushed forward by every request
    'model_inventory_at',                   # collection timestamp
    'model_inventory_age_s',                # age, grows every second
    '_model_inventory_received_monotonic',  # time.monotonic() stamped on every row() call
    'vram_used_mb', 'gpu_temp_c', 'gpu_util_pct',   # gpus[] per-poll metrics
    'outcomes',                             # gpus[].outcomes: rolling 24 h request counts
})


def _strip_volatile(value):
    if isinstance(value, dict):
        return {k: _strip_volatile(v) for k, v in value.items() if k not in INVENTORY_VOLATILE_KEYS}
    if isinstance(value, list):
        return [_strip_volatile(v) for v in value]
    return value


def inventory_fingerprint(device):
    """sha256 of the device's content with INVENTORY_VOLATILE_KEYS removed."""
    return hashlib.sha256(json.dumps(_strip_volatile(device), sort_keys=True, default=str).encode()).hexdigest()


def _env_float(name, default):
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return default


def _env_int(name, default):
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


class FleetStore:
    def __init__(self, path):
        self.path = path
        self.lock = threading.RLock()
        self._inventory_stored = {}   # device_id -> (fingerprint, stored_at) of the last inventory_snapshots row of this process
        self.db = fleet_db.connect("events", path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute('PRAGMA journal_mode=WAL')
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            self.db.execute('CREATE TABLE IF NOT EXISTS schema_version(version INTEGER PRIMARY KEY, applied_at REAL NOT NULL)')
            if not self.db.execute('SELECT 1 FROM schema_version WHERE version=1').fetchone():
                self.db.execute('CREATE TABLE IF NOT EXISTS test_runs(id INTEGER PRIMARY KEY, observed_at REAL, device_id TEXT, gpu TEXT, model TEXT, preset TEXT, prompt TEXT, prompt_hash TEXT, actual_device TEXT, actual_host TEXT, actual_gpu TEXT, confirmed INTEGER, confirmation TEXT, actual_model TEXT, digest TEXT, ttft_ms REAL, latency_ms REAL, tokens INTEGER, prompt_tokens INTEGER, tokens_per_s REAL, answer_snippet TEXT, error_code TEXT, error_message TEXT, manual INTEGER, batch_id TEXT, result_json TEXT)')
                self.db.execute('CREATE TABLE IF NOT EXISTS inventory_snapshots(id INTEGER PRIMARY KEY, observed_at REAL, device_id TEXT, states_json TEXT, gpus_json TEXT, models_json TEXT, device_json TEXT)')
                self.db.execute('CREATE TABLE IF NOT EXISTS health_samples(id INTEGER PRIMARY KEY, observed_at REAL, device_id TEXT, gpu_index TEXT, util REAL, vram_used_mb REAL, vram_total_mb REAL, temp_c REAL, cpu_pct REAL, ram_used_mb REAL, ram_total_mb REAL, states_json TEXT)')
                self.db.execute('CREATE TABLE IF NOT EXISTS telemetry_snapshots(id INTEGER PRIMARY KEY, observed_at REAL, endpoint TEXT, payload_json TEXT)')
                self.db.execute('CREATE INDEX IF NOT EXISTS test_rows ON test_runs(device_id,model,id)')
                self.db.execute('CREATE INDEX IF NOT EXISTS health_rows ON health_samples(device_id,observed_at)')
                self.db.execute('INSERT INTO schema_version VALUES(1,?)', (time.time(),))
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            if not self.db.execute('SELECT 1 FROM schema_version WHERE version=2').fetchone():
                for name in ('actual_digest', 'selected_controller', 'actual_controller'):
                    if name not in {r[1] for r in self.db.execute('PRAGMA table_info(test_runs)')}:
                        self.db.execute(f'ALTER TABLE test_runs ADD COLUMN {name} TEXT')
                self.db.execute('CREATE INDEX IF NOT EXISTS inventory_latest ON inventory_snapshots(device_id,id)')
                self.db.execute('INSERT INTO schema_version VALUES(2,?)', (time.time(),))
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            if not self.db.execute('SELECT 1 FROM schema_version WHERE version=3').fetchone():
                # Per-PC model lists from each Medianet PC's own Ollama (site_pc_models.py). Append-only,
                # never pruned: one row per change of a PC's list (or every FLEET_PC_MODELS_PERSIST_S).
                self.db.execute('CREATE TABLE IF NOT EXISTS pc_model_lists(id INTEGER PRIMARY KEY, observed_at REAL, '
                                'site TEXT, pc TEXT, collected_at REAL, source TEXT, model_count INTEGER, models_json TEXT)')
                self.db.execute('CREATE INDEX IF NOT EXISTS pc_model_latest ON pc_model_lists(site,pc,id)')
                self.db.execute('INSERT INTO schema_version VALUES(3,?)', (time.time(),))

    def save_pc_models(self, site, pc, collected_at, source, rows, observed_at=None):
        with self.lock, self.db:
            self.insert('pc_model_lists', {'observed_at': time.time() if observed_at is None else observed_at, 'site': site,
                                           'pc': pc, 'collected_at': collected_at, 'source': source,
                                           'model_count': len(rows), 'models_json': json.dumps(rows)})

    def latest_pc_models(self):
        """{(site, pc): (collected_at, source, rows)} from the newest stored row of every PC."""
        with self.lock:
            cur = self.db.execute('SELECT p.site, p.pc, p.collected_at, p.source, p.models_json FROM pc_model_lists p '
                                  'JOIN (SELECT site, pc, MAX(id) id FROM pc_model_lists GROUP BY site, pc) m ON p.id = m.id')
            out = {}
            for site, pc, at, source, rows in cur.fetchall():
                try:
                    out[(site, pc)] = (at, source, json.loads(rows))
                except ValueError:
                    continue
            return out

    def pc_model_history(self, site, pc, limit=50):
        with self.lock:
            return [dict(r) for r in self.db.execute('SELECT observed_at, collected_at, source, model_count, models_json FROM '
                                                     'pc_model_lists WHERE site=? AND pc=? ORDER BY id DESC LIMIT ?',
                                                     (site, pc, limit)).fetchall()]

    def insert(self, table, values):
        self.db.execute(f'INSERT INTO {table} ({",".join(values)}) VALUES ({",".join("?" for _ in values)})', tuple(values.values()))

    def save_test(self, p, out):
        a, e = out.get('actual') or {}, out.get('error') or {}
        now = time.time()
        code = e.get('code', '')
        status = ('pass' if out.get('ok') else 'timeout' if code == 'timeout' else
                  'skipped' if code in ('not_applicable', 'cancelled', 'interrupted', 'model_not_installed', 'reserved_for_user') else 'fail')
        out.update(run_id=out.get('run_id') or p.get('run_id') or uuid.uuid4().hex,
                   device_id=p.get('device'), model=p.get('model'), preset=p.get('preset', 'ping'),
                   finished_at=now, finished_at_iso=datetime.fromtimestamp(now, timezone.utc).isoformat(),
                   status=status, latency_ms=out.get('elapsed_ms'), error_text=e.get('message'),
                   source=p.get('source') or ('batch' if p.get('batch_id') else 'manual'),
                   confirmed_device=a.get('device') if a.get('confirmed') is True else None)
        out.setdefault('selected', {'device': p.get('device')})
        prompt = p.get('prompt', '')
        values = dict(observed_at=time.time(), device_id=p.get('device'), gpu=json.dumps(p.get('gpu')), model=p.get('model'), preset=p.get('preset'), prompt=prompt, prompt_hash=hashlib.sha256(prompt.encode()).hexdigest(), actual_device=a.get('device'), actual_host=a.get('host'), actual_gpu=json.dumps(a.get('gpu')), confirmed=int(a.get('confirmed') is True), confirmation=a.get('confirmation'), actual_model=a.get('model'), digest=out.get('digest'), actual_digest=a.get('digest'), selected_controller=out.get('selected', {}).get('controller'), actual_controller=a.get('controller'), ttft_ms=out.get('ttft_ms'), latency_ms=out.get('elapsed_ms'), tokens=out.get('eval_count'), prompt_tokens=out.get('prompt_eval_count'), tokens_per_s=out.get('tokens_per_s'), answer_snippet=(out.get('response') or '')[:2000], error_code=e.get('code'), error_message=e.get('message'), manual=int(p.get('manual') is True), batch_id=p.get('batch_id'), result_json=json.dumps(out))
        with self.lock, self.db:
            self.insert('test_runs', values)

    # inventory_snapshots is only ever read as "latest row per device", but a full copy of every
    # device was appended every few seconds: 33 GB in 3 days on Vulcan, until events.db corrupted
    # (2026-12-16). History is never pruned by default; the fix is store-on-change (inventory()
    # below writes a row only when the device content changes or every FLEET_INVENTORY_PERSIST_S).
    # FLEET_INVENTORY_KEEP_S > 0 re-enables an explicit prune (window + each device's latest row).
    INVENTORY_KEEP_S = _env_float('FLEET_INVENTORY_KEEP_S', 0.0)
    INVENTORY_PRUNE_EVERY_S = 300
    _inventory_pruned_at = 0.0

    INVENTORY_PRUNE_BATCH = _env_int('FLEET_INVENTORY_PRUNE_BATCH', 2000)

    @staticmethod
    def inventory_persist_s():
        try:
            return max(0.0, float(os.environ.get('FLEET_INVENTORY_PERSIST_S', '300')))
        except ValueError:
            return 300.0

    def prune_inventory(self, now=None, batch=None):
        """Delete at most `batch` of the oldest expired rows, keeping each device's latest row.
        Only when FLEET_INVENTORY_KEEP_S > 0 was set explicitly; 0 (the default) never prunes.
        Bounded on purpose: one unbounded DELETE over a 30 GB backlog held the lock for minutes,
        grew the WAL to 9.6 GB (disk full) and the front never answered (2026-12-16).
        Returns the number of rows deleted; a full batch means more backlog remains."""
        if self.INVENTORY_KEEP_S <= 0:
            return 0
        now = time.time() if now is None else now
        batch = self.INVENTORY_PRUNE_BATCH if batch is None else batch
        with self.lock, self.db:
            return self.db.execute(
                'DELETE FROM inventory_snapshots WHERE id IN (SELECT id FROM inventory_snapshots '
                'WHERE observed_at < ? AND id NOT IN (SELECT max(id) FROM inventory_snapshots GROUP BY device_id) '
                'ORDER BY id LIMIT ?)',
                (now - self.INVENTORY_KEEP_S, batch)).rowcount

    def inventory(self, data):
        """Record one poll. health_samples gets a row per GPU every poll. inventory_snapshots gets a
        device row only when it has none yet in this process, its content fingerprint (volatile keys
        removed, see INVENTORY_VOLATILE_KEYS) changed, or FLEET_INVENTORY_PERSIST_S passed since its
        last row, so devices() / "latest row per device" readers see content at most that old for the
        volatile fields: they only read identity, models, model_inventory_* status and states (all in
        the fingerprint); live values come from /gpu/devices or health_samples."""
        now = time.time()
        if self.INVENTORY_KEEP_S > 0 and now - self._inventory_pruned_at >= self.INVENTORY_PRUNE_EVERY_S:
            self._inventory_pruned_at = now
            try:
                if self.prune_inventory(now) >= self.INVENTORY_PRUNE_BATCH:
                    self._inventory_pruned_at = now - self.INVENTORY_PRUNE_EVERY_S + 2   # backlog: next batch in ~2 s
            except fleet_db.DB_ERRORS as e:
                print(f'fleet_store: inventory prune failed: {e}', flush=True)
        persist_s = self.inventory_persist_s()
        with self.lock, self.db:
            for d in data['devices']:
                fingerprint = inventory_fingerprint(d)
                last = self._inventory_stored.get(d['id'])
                if last is None or last[0] != fingerprint or now - last[1] >= persist_s:
                    self.insert('inventory_snapshots', dict(observed_at=now, device_id=d['id'], states_json=json.dumps(d['states']), gpus_json=json.dumps(d['gpus']), models_json=json.dumps(d['models']), device_json=json.dumps(d)))
                    self._inventory_stored[d['id']] = (fingerprint, now)
                for g in d['gpus'] or [{}]:
                    # Stale inventory is retained above, but is not a fresh reading.
                    if d['states'].get('heartbeat_online') is False:
                        g = {'index': g.get('index')}
                    health_time = now
                    heartbeat = d.get('last_seen', {}).get('heartbeat')
                    if heartbeat:
                        try:
                            health_time = datetime.fromisoformat(heartbeat).timestamp()
                        except (TypeError, ValueError):
                            pass
                    self.insert('health_samples', dict(observed_at=health_time, device_id=d['id'], gpu_index=None if g.get('index') is None else str(g['index']), util=g.get('gpu_util_pct'), vram_used_mb=g.get('vram_used_mb'), vram_total_mb=g.get('vram_total_mb'), temp_c=g.get('gpu_temp_c'), cpu_pct=d.get('cpu_pct') if d['states'].get('heartbeat_online') is not False else None, ram_used_mb=d.get('ram_used_mb') if d['states'].get('heartbeat_online') is not False else None, ram_total_mb=d.get('ram_total_mb') if d['states'].get('heartbeat_online') is not False else None, states_json=json.dumps(d['states'])))

    def telemetry(self, endpoint, payload):
        with self.lock, self.db:
            self.insert('telemetry_snapshots', dict(observed_at=time.time(), endpoint=endpoint, payload_json=json.dumps(payload)))

    def latest_telemetry(self, endpoint):
        with self.lock:
            row = self.db.execute('SELECT payload_json FROM telemetry_snapshots WHERE endpoint=? ORDER BY id DESC LIMIT 1', (endpoint,)).fetchone()
            return json.loads(row[0]) if row else None

    def latest(self):
        with self.lock:
            return [self.test_record(r) for r in self.db.execute('SELECT * FROM test_runs WHERE id IN (SELECT max(id) FROM test_runs GROUP BY device_id,model) ORDER BY id DESC')]

    @staticmethod
    def test_record(row):
        out = json.loads(row['result_json'])
        out.setdefault('run_id', str(row['id']))
        out.setdefault('selected', {'device': row['device_id']})
        out.setdefault('device_id', row['device_id'])
        out.setdefault('model', row['model'])
        out.setdefault('preset', row['preset'] or 'ping')
        out.setdefault('finished_at', row['observed_at'])
        out.setdefault('finished_at_iso', datetime.fromtimestamp(row['observed_at'], timezone.utc).isoformat())
        out.setdefault('latency_ms', row['latency_ms'])
        out.setdefault('status', 'pass' if out.get('ok') else 'timeout' if row['error_code'] == 'timeout' else 'fail')
        return out

    def test_history(self, device, model):
        with self.lock:
            return [self.test_record(r) for r in self.db.execute(
                'SELECT * FROM test_runs WHERE device_id=? AND model=? ORDER BY id DESC LIMIT 20', (device, model))]

    def last_tested(self):
        """Latest persisted diagnostic attempt per selected device, including failures."""
        with self.lock:
            return {r[0]: r[1] for r in self.db.execute(
                'SELECT device_id, max(observed_at) FROM test_runs GROUP BY device_id')}

    def devices(self):
        with self.lock:
            return [json.loads(r[0]) for r in self.db.execute('SELECT device_json FROM inventory_snapshots WHERE id IN (SELECT max(id) FROM inventory_snapshots GROUP BY device_id)')]

    def close(self):
        self.db.close()

    def history(self, seconds=600):
        series = {}
        with self.lock:
            names = {d['id']: d['host_label'] for d in self.devices()}
            for r in self.db.execute('SELECT * FROM health_samples WHERE observed_at>=? ORDER BY observed_at', (time.time()-seconds,)):
                if r['gpu_index'] is None:
                    continue
                key = names.get(r['device_id'], r['device_id']) + '·GPU' + r['gpu_index']
                s = series.setdefault(key, dict(t=[], v=[], u=[], c=[], measured=True))
                s['t'].append(r['observed_at'] * 1000)
                s['v'].append(r['vram_used_mb'] / 1024 if r['vram_used_mb'] is not None else None)
                s['u'].append(r['util'])
                s['c'].append(r['temp_c'])
        return {'window_s': seconds * 1000, 'series': series}

    def import_history(self, payload, devices):
        """Retain source observations, including samples older than our first poll."""
        by_name = {d['host_label']: d for d in devices}
        with self.lock, self.db:
            for key, sample in payload.get('series', {}).items():
                name, sep, index = key.rpartition('·GPU')
                d = by_name.get(name)
                if not sep or not d:
                    continue
                times = sample.get('t', [])
                for n, ts in enumerate(times):
                    observed = ts / 1000
                    if self.db.execute('SELECT 1 FROM health_samples WHERE device_id=? AND gpu_index=? AND observed_at=?', (d['id'], index, observed)).fetchone():
                        continue
                    def value(field, scale=1):
                        vals = sample.get(field, [])
                        pos = n - (len(times)-len(vals))
                        v = vals[pos] if 0 <= pos < len(vals) else None
                        if sample.get('measured') is not True and v == 0:
                            return None
                        return v * scale if isinstance(v, (int, float)) else None
                    self.insert('health_samples', dict(observed_at=observed, device_id=d['id'], gpu_index=index, util=value('u'), vram_used_mb=value('v', 1024), vram_total_mb=None, temp_c=value('c'), cpu_pct=None, ram_used_mb=None, ram_total_mb=None, states_json=None))

    def save_batch(self, state):
        with self.lock, self.db:
            # Cancelled/unstarted rows are outcomes too; retain exactly one record.
            for row in state.get('rows', []):
                if row.get('status') not in ('cancelled', 'interrupted') or row.get('result') or not row.get('device'):
                    continue
                run_id = state['batch_id'] + ':' + row['device'] + ':' + row.get('model', '')
                if self.db.execute('SELECT 1 FROM test_runs WHERE batch_id=? AND device_id=? AND model=?',
                                   (state['batch_id'], row['device'], row.get('model'))).fetchone():
                    continue
                out = dict(ok=False, run_id=run_id, actual={}, error={'code': row['status'], 'message': 'Test ' + row['status']})
                self.save_test({**row.get('body', {}), 'device': row['device'], 'model': row.get('model'),
                                'batch_id': state['batch_id'], 'source': row.get('body', {}).get('source', 'test_all')}, out)
            self.db.execute('CREATE TABLE IF NOT EXISTS diagnostic_batches (id TEXT PRIMARY KEY, status TEXT, state_json TEXT NOT NULL)')
            self.db.execute('INSERT OR REPLACE INTO diagnostic_batches VALUES (?,?,?)',
                            (state['batch_id'], state['status'], json.dumps(state)))

    def get_batch(self, batch_id):
        with self.lock:
            self.db.execute('CREATE TABLE IF NOT EXISTS diagnostic_batches (id TEXT PRIMARY KEY, status TEXT, state_json TEXT NOT NULL)')
            row = self.db.execute('SELECT state_json FROM diagnostic_batches WHERE id=?', (batch_id,)).fetchone()
            return json.loads(row[0]) if row else None

    def active_batches(self):
        with self.lock:
            self.db.execute('CREATE TABLE IF NOT EXISTS diagnostic_batches (id TEXT PRIMARY KEY, status TEXT, state_json TEXT NOT NULL)')
            return [json.loads(r[0]) for r in self.db.execute("SELECT state_json FROM diagnostic_batches WHERE status='running'")]
