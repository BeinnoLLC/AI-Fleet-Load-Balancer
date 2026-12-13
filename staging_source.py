"""Read production telemetry only; never forward inference or mutations."""
import asyncio
import os
import time
import device_tests

PATHS = ('/gpu/nodes', '/gpu/overview', '/gpu/models', '/gpu/history', '/gpu/stats/models', '/gpu/feed')
class StagingSource:
    def __init__(self, store):
        self.base = os.environ.get('FLEET_STAGING_SOURCE', 'http://127.0.0.1:11434').rstrip('/')
        self.store, self.payloads, self.hosts = store, {}, []
        self.at = 0
        self.lock = asyncio.Lock()

    async def refresh(self, client):
        async with self.lock:
            if time.monotonic() - self.at < 2:
                return
            async def get(path):
                try:
                    r = await asyncio.wait_for(client.get(self.base + path, timeout=2), 2)
                    r.raise_for_status()
                    data = r.json()
                    self.store.telemetry(path, data)
                    return path, data
                except Exception:
                    return path, {}
            self.payloads = dict(await asyncio.gather(*(get(p) for p in PATHS)))
            self.at = time.monotonic()
            nodes = self.payloads['/gpu/nodes']
            overview = {h['name']: h for h in self.payloads['/gpu/overview'].get('hosts', [])}
            catalog = {h['name']: h for h in self.payloads['/gpu/models'].get('hosts', [])}
            names = set(overview) | {h['name'] for h in nodes.get('home', [])}
            home = {h['name']: h for h in nodes.get('home', [])}
            probed_at = time.time()
            def provenance(n):
                # /gpu/models is a direct /api/tags probe made by production just now; the
                # /gpu/nodes fallback keeps whatever provenance production stamped on it.
                if catalog.get(n, {}).get('models') is not None:
                    return {'model_inventory_source': 'gpu_models_probe', 'model_inventory_status': 'verified', 'model_inventory_at': probed_at}
                return {}
            self.hosts = [{**home.get(n, {}), **overview.get(n, {}), 'models': catalog.get(n, {}).get('models', home.get(n, {}).get('models')), **provenance(n)} for n in sorted(names)]

    async def inventory(self, client):
        await self.refresh(client)
        data = device_tests.inventory(self.hosts, self.payloads.get('/gpu/nodes', {}), {})
        self.store.import_history(self.payloads.get('/gpu/history', {}), data['devices'])
        for d in data['devices']:
            h = next((h for h in self.hosts if h.get('name') == d['host_label']), {})
            d['tokens_per_s'] = (h.get('perf') or {}).get('tok_s_p50')
            # Host stats cannot prove a particular GPU on a multi-GPU worker.
            # Leave per-GPU outcomes unknown unless the source reports them.
        if not data['devices']:
            data['telemetry_available'] = False
        return data
