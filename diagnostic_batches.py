"""Server-owned, SQLite-persisted diagnostic queues, independent of browser lifetime."""
import asyncio
import time
import uuid
from device_tests import prompt_body
from fleet_diagnostic import result


class DiagnosticBatches:
    def __init__(self, store, execute, *, scheduled_execute=None):
        self.store, self.execute = store, execute
        # Scheduled executors call admit only after acquiring their locks.
        self.scheduled_execute = scheduled_execute
        self.tasks = {}
        self.states = {}
        # A process restart cannot honestly resume an in-flight inference.
        for state in store.active_batches():
            for row in state['rows']:
                if row['status'] in ('queued', 'running'):
                    row['status'] = 'interrupted'
            state.update(status='interrupted', finished=time.time())
            store.save_batch(state)

    def start(self, body, data):
        targets = body.get('targets')
        if not isinstance(targets, list) or not targets or len(targets) > 512:
            raise ValueError('targets must contain 1–512 device/model pairs')
        devices = {d['id']: d for d in data['devices'] if d.get('kind') != 'controller'}
        rows = []
        for target in targets:
            if not isinstance(target, dict) or target.get('device') not in devices:
                raise ValueError('Unknown or non-testable device')
            if not isinstance(target.get('model'), str) or not target['model']:
                raise ValueError('Exact model tag required')
            d = devices[target['device']]
            p = prompt_body({**body, **target, 'controller': (d.get('controller') or {}).get('id')})
            p.pop('targets', None)
            rows.append(dict(device=d['id'], model=p['model'], host=d.get('machine_id') or 'unknown',
                             host_label=d.get('host_label') or d['id'], status='queued', body=p, result=None))
        state = dict(batch_id=uuid.uuid4().hex, status='running', started=time.time(), finished=None, rows=rows)
        self.store.save_batch(state)
        self.states[state['batch_id']] = state
        self.tasks[state['batch_id']] = asyncio.create_task(self.run(state))
        return state

    async def run(self, state):
        queues = {}
        for row in state['rows']:
            queues.setdefault(row['host'], []).append(row)
        slots = asyncio.Semaphore(4)
        async def lane(rows):
            for row in rows:
                async with slots:
                    if state.get('stop_requested'):
                        continue
                    def admit():
                        if state.get('stop_requested'):
                            return False
                        row['status'] = 'running'
                        self.store.save_batch(state)
                        return True
                    p = {**row['body'], 'batch_id': state['batch_id']}
                    try:
                        if self.scheduled_execute:
                            out = await self.scheduled_execute(p, admit)
                        elif admit():
                            out = await self.execute(p)
                        else:
                            continue
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        out = result(p)
                        out['error'] = dict(code='controller_unreachable', message=f'{type(exc).__name__}: {exc}')
                    if row['status'] == 'cancelled':
                        continue
                    row_status = ('ok' if out.get('ok') else
                                  'skipped' if out.get('status') == 'skipped' or
                                  (out.get('error') or {}).get('code') in ('not_applicable', 'cancelled', 'interrupted', 'model_not_installed', 'reserved_for_user') else 'failed')
                    row.update(status=row_status, result=out)
                    self.store.save_batch(state)
        tasks = [asyncio.create_task(lane(rows)) for rows in queues.values()]
        try:
            await asyncio.gather(*tasks)
            state['status'] = 'cancelled' if state.get('stop_requested') else 'finished'
        except asyncio.CancelledError:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            for row in state['rows']:
                if row['status'] in ('queued', 'running'):
                    row['status'] = 'cancelled'
            state['status'] = 'cancelled'
        finally:
            state['finished'] = time.time()
            self.store.save_batch(state)
            self.tasks.pop(state['batch_id'], None)
            self.states.pop(state['batch_id'], None)

    async def stop(self, batch_id):
        # Retain running calls and their scheduler locks until the worker replies.
        state = self.states.get(batch_id)
        if state:
            state['stop_requested'] = True
            for row in state['rows']:
                if row['status'] == 'queued':
                    row['status'] = 'cancelled'
            self.store.save_batch(state)
        return self.store.get_batch(batch_id)
