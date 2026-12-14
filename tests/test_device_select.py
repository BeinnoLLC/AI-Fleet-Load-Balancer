import asyncio
import inspect
import json
import os

import httpx
import pytest

from device_select import select_device, slots_for, parse_hint, request_hint, infer_tier
from fleet_lb import HealthRegistry, AdmissionQueue, QueueTimeout
from model_stats import ModelStats
from tests.test_placement import mk


def device(name='weak', rank=1, **kw):
    return dict(name=name, url='http://' + name, power_rank=rank,
                vram_total_mb=24576, vram_free_mb=20000, slots=3, inflight=0,
                has_model=True, success_rate=1, error_count=0, tok_s=50,
                temp=40, util=0, **kw)


def choose(ds, **kw):
    return select_device(ds, 'tiny', 2, 'light', **kw)[0]


def test_weakest_busy_and_deterministic():
    a, b = device(), device('strong', 2)
    assert choose([b, a]) == a
    a['inflight'] = 3
    assert choose([a, b]) == b


@pytest.mark.parametrize('field,value', [('temp', 83), ('success_rate', .5), ('error_count', 3), ('tok_s', 29), ('yielded', True), ('circuit', 'open')])
def test_skip_bad(field, value):
    a, b = device(), device('strong', 2)
    a[field] = value
    assert choose([a, b]) == b


def test_unknown_probe_with_proven_devices():
    a, b = device(), device('strong', 2)
    a['success_rate'] = a['tok_s'] = None
    picks = [choose([a, b], cfg={'request_index': n}) for n in range(1, 31)]
    assert sum(p == a for p in picks) == 3
    assert picks[9] == a
    assert choose([a, b], cfg={'request_index': 3, 'probe_every': 3}) == a


@pytest.mark.parametrize('unavailable', [None, 'busy', 'failing'])
def test_no_proven_fallback(unavailable):
    a, b = device(), device('strong', 2)
    a.update(success_rate=None, tok_s=None, temp=None, health='UNKNOWN')
    if unavailable == 'busy':
        b['inflight'] = 3
    elif unavailable == 'failing':
        b['error_count'] = 3
    peers = [a, b] if unavailable else [a]
    for n in range(1, 21):
        assert choose(peers, cfg={'request_index': n}) == a
    a.update(has_model=False)
    assert choose(peers) == a
    a.update(vram_free_mb=0)
    assert choose(peers) is None


def test_unknown_band_round_robin_and_raider_last():
    peers = [device('a', 30), device('b', 31), device('strong', 80), device('raider', 100)]
    for d in peers[:3]:
        d.update(success_rate=None, tok_s=None, health='UNKNOWN')
    cursors = {}
    assert [choose(peers, cursors=cursors)['name'] for _ in range(6)] == ['a', 'b'] * 3
    peers[2].update(success_rate=1, tok_s=50, health='KNOWN')
    assert choose(peers) == peers[2]
    for d in peers[:3]:
        d['inflight'] = 3
    assert choose(peers) == peers[3]


def test_reserve_heavy_headroom_and_pins():
    a, r = device(), device('raider', 0, reserved_heavy=True)
    assert choose([r, a]) == a
    assert select_device([r, a], 'glm-4.7-flash', 2, 'light')[0] == r
    a['inflight'] = 3
    assert choose([r, a]) == r
    r['inflight'] = 2
    assert choose([r, a]) is None
    assert select_device([r, a], 'big', 9, 'heavy')[0] == r
    assert choose([r, a], pin='missing') is None
    assert choose([r, device()], pin='raider') is None
    r['inflight'] = 0
    assert choose([r, device()], pin=r['url']) == r


def test_slots_fit_cafe_and_configuration():
    assert slots_for({'vram_total_mb': 24576}, 5) == 3
    assert slots_for({'vram_total_mb': 24576}, 1) == 6
    assert slots_for({'vram_total_mb': 1024}, 20) == 1
    assert slots_for({'slots': 8}, 20) == 8
    a, b = device(secondary=True, active_user=True), device('strong', 2)
    assert choose([a, b]) == b
    a['active_user'] = False
    assert choose([a, b]) == a
    a.update(has_model=False, vram_free_mb=100)
    assert choose([a]) is None
    a.update(has_model=True, tok_s=25)
    assert choose([a], cfg={'targets': {'light': 24}}) == a


@pytest.mark.parametrize('raw', [None, 'bad', '[]', '{"tier": []}', {'tier': {}}, 123])
def test_bad_hints(raw):
    assert parse_hint(raw) == {}
    assert infer_tier('tiny', 2, raw) == 'light'


def test_hint_inference_and_strip():
    p = {'model': 'tiny', 'hermes_route': {'tier': 'trivial'}}
    assert request_hint(p)['tier'] == 'trivial'
    assert 'hermes_route' not in p
    assert infer_tier('tiny', 2, {'tools': True}) == 'heavy'
    assert infer_tier('tiny', 2, {'difficulty': 'review'}) == 'heavy'
    assert infer_tier('tiny', 4) == 'standard'
    assert infer_tier('tiny', 6) == 'heavy'
    assert infer_tier('tiny', 9, {'tier': 'light'}) == 'heavy'
    assert request_hint({'tools': [{}]}, '{"tier":"light"}')['tools']
    assert infer_tier('tiny', 2, request_hint({'prompt': 'Review this code'})) == 'heavy'


def test_monitor_metrics_health_and_flag(monkeypatch):
    m, path = mk({}, {'tiny': 2})
    try:
        stats = ModelStats()
        m.device_metrics = stats.device_metrics
        assert stats.device_metrics('tiny', 'http://s:11435')['success_rate'] is None
        monkeypatch.setenv('DEVICE_SELECT', 'weakest_capable')
        assert m.pick_host(model='tiny') == 'http://s:11435'
        for h in m.snapshot():
            stats.record('tiny', h['url'], 'ok')
            stats.note_perf('tiny', h['url'], tok_s=45)
        assert m.pick_host(model='tiny') == 'http://v:11434'
        m.health = HealthRegistry()
        m.health.record_failure('http://s:11435', 'test', hard=True)
        assert m.pick_host(model='tiny') == 'http://v:11434'
        monkeypatch.delenv('DEVICE_SELECT')
        monkeypatch.setattr(m, 'device_candidates', lambda _: pytest.fail('new policy called with flag off'))
        assert m.pick_host(model='tiny') is not None
    finally:
        os.unlink(path)


def test_metrics_expire():
    now = [100000.]
    stats = ModelStats(now=lambda: now[0])
    stats.record('m', 'u', 'ok')
    stats.note_perf('m', 'u', tok_s=45, ttft_ms=100)
    assert stats.device_metrics('m', 'u')['tok_s'] == 45
    now[0] += 86401
    assert stats.device_metrics('m', 'u')['success_rate'] is None
    assert stats.device_metrics('m', 'u')['tok_s'] is None
    assert HealthRegistry().device_health('u')[:2] == ('UNKNOWN', 'closed')


def test_admission_request_capacity():
    async def run():
        counts = {'u': 2}
        def begin(u):
            counts[u] += 1
            return 1
        q = AdmissionQueue(lambda: counts, lambda u: 6, begin, lambda u, t: None)
        with pytest.raises(QueueTimeout):
            await q.acquire('u', capacity=2, timeout=0)
        await q.acquire('u', capacity=3, timeout=0)
        assert counts['u'] == 3
    asyncio.run(run())


@pytest.mark.parametrize('path', ['/api/chat', '/api/generate', '/v1/chat/completions'])
@pytest.mark.parametrize('enabled', [False, True])
@pytest.mark.parametrize('stream', [False, True])
@pytest.mark.parametrize('peer_hop', [False, True])
def test_front_forwarding(monkeypatch, path, enabled, stream, peer_hop):
    import ollama_front as front
    import event_log
    real_log = event_log.EventLog
    monkeypatch.setattr(event_log, 'EventLog', lambda *a, **kw: real_log(':memory:'))
    monkeypatch.delenv('FLEET_STAGING', raising=False)
    monkeypatch.setenv('DEVICE_SELECT', 'weakest_capable' if enabled else '')
    monkeypatch.setattr(front, '_read_lease', lambda: None)
    app = front._build_app()
    endpoint = next(r.endpoint for r in app.routes if r.path == path)
    proxy = inspect.getclosurevars(endpoint).nonlocals['_proxy']
    once = inspect.getclosurevars(proxy).nonlocals['_proxy_once']
    closure = inspect.getclosurevars(once).nonlocals
    state = closure['state']
    picker = closure['_pick_upstream']
    assert picker('tiny') is None if enabled else picker('tiny') == front.UPSTREAM
    # Exercise local peer hops and actual routing using only mocked backends.
    monitor_path = None
    if enabled and not peer_hop:
        monitor, monitor_path = mk({}, {'tiny': 2})
        state['gpu'] = monitor
        state['queue'] = AdmissionQueue(monitor.inflight_counts, lambda _: 3,
                                        monitor.begin_request, monitor.end_request)
    seen = []
    chunks = [b'data: {"response":"ok"}\n\n', b'data: [DONE]\n\n'] if stream and path.startswith('/v1') else ([b'{"response":"ok"}\n', b'{"done":true}\n'] if stream else [b'{"response":"ok","done":true}'])
    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            for chunk in chunks:
                yield chunk
    def handler(req):
        seen.append(json.loads(req.content))
        return httpx.Response(200, stream=Body())
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as backend:
            state['client'] = backend
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url='http://test') as client:
                r = await client.post(path, json={'model': 'tiny', 'hermes_route': 'malformed', 'stream': stream},
                                      headers={front.HOP_HEADER: '1'} if peer_hop else {})
                assert r.status_code == 200
                assert r.content == b''.join(chunks)
                if enabled:
                    assert r.headers['x-served-by'] == ((front.FLEET_SELF_NAME or front.socket.gethostname()) if peer_hop else 'sonic')
                    assert r.headers['x-route-reason'] == ('peer hop' if peer_hop else 'UNKNOWN fallback')
                else:
                    assert 'x-served-by' not in r.headers
                    assert 'x-route-reason' not in r.headers
    try:
        asyncio.run(run())
    finally:
        if monitor_path:
            os.unlink(monitor_path)
    assert seen and all('hermes_route' not in p for p in seen)


@pytest.mark.parametrize('hint,header,tools,tier', [
    ({'tier': 'trivial'}, None, None, 'trivial'),
    ({'tier': 'trivial'}, '{"tier":"standard"}', None, 'standard'),
    ('bad', 'malformed', None, 'light'),
    ({'tier': 'light'}, None, [{'type': 'function'}], 'heavy'),
])
def test_front_hint_and_shed(monkeypatch, hint, header, tools, tier):
    import event_log
    import ollama_front as front
    from types import SimpleNamespace
    real_log = event_log.EventLog
    monkeypatch.setattr(event_log, 'EventLog', lambda *a, **kw: real_log(':memory:'))
    monkeypatch.delenv('FLEET_STAGING', raising=False)
    monkeypatch.setenv('DEVICE_SELECT', 'weakest_capable')
    monkeypatch.setattr(front, '_read_lease', lambda: None)
    app = front._build_app()
    endpoint = next(r.endpoint for r in app.routes if r.path == '/api/chat')
    proxy = inspect.getclosurevars(endpoint).nonlocals['_proxy']
    once = inspect.getclosurevars(proxy).nonlocals['_proxy_once']
    state = inspect.getclosurevars(once).nonlocals['state']
    seen = []
    def pick(**kw):
        seen.append(kw)
        return None
    state['gpu'] = SimpleNamespace(model_sizes={'tiny': 2}, pick_host=pick, _last_note='no capable device')
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url='http://test') as client:
            payload = {'model': 'tiny', 'hermes_route': hint}
            if tools:
                payload['tools'] = tools
            r = await client.post('/api/chat', json=payload,
                                  headers={'X-Hermes-Route': header} if header else {})
            assert r.status_code == 503
    asyncio.run(run())
    assert seen[0]['tier'] == tier


@pytest.mark.parametrize('tier', ['trivial', 'light', 'standard'])
def test_band_round_robin(tier):
    from collections import Counter
    peers = [device('a', 30), device('b', 33), device('c', 37.5)]
    cursors = {}
    picks = [select_device(list(reversed(peers)), 'tiny', 2, tier, cursors=cursors)[0]['name']
             for _ in range(30)]
    assert picks == ['a', 'b', 'c'] * 10
    assert Counter(picks) == {'a': 10, 'b': 10, 'c': 10}


def test_band_escalation_and_recovery():
    peers = [device('a', 30), device('b', 35), device('c', 40)]
    cursors = {}
    assert choose(peers, cursors=cursors) == peers[0]
    peers[0]['inflight'] = 3
    assert choose(peers, cursors=cursors) == peers[1]
    peers[1]['inflight'] = 3
    assert choose(peers, cursors=cursors) == peers[2]
    peers[0]['inflight'] = 0
    assert choose(peers, cursors=cursors) == peers[0]


@pytest.mark.parametrize('tier', ['light', 'standard'])
def test_raider_separate_last_band(tier):
    peers = [device('raider', 1, reserved_heavy=False), device('a', 30), device('b', 90)]
    for expected in [peers[1], peers[2], peers[0]]:
        assert select_device(peers, 'tiny', 2, tier)[0] == expected
        expected['inflight'] = 3


def test_controller_free_slot_weighting():
    from collections import Counter
    peers = [device('medianet-vm', 30, controller=True), device('sonic', 32)]
    peers[0].update(slots=11)
    cursors = {}
    assert Counter(choose(peers, cursors=cursors)['name'] for _ in range(36)) == {
        'medianet-vm': 33, 'sonic': 3}
    peers[0]['inflight'] = 9
    cursors = {}
    assert Counter(choose(peers, cursors=cursors)['name'] for _ in range(30)) == {
        'medianet-vm': 20, 'sonic': 10}


def test_configurable_bands_and_model_cursors():
    peers = [device('a', 30), device('b', 40)]
    cursors = {}
    cfg = {'band_boundaries': [40, 80]}
    assert choose(peers, cfg=cfg, cursors=cursors) == peers[0]
    assert select_device(peers, 'other', 2, 'light', cfg=cfg, cursors=cursors)[0] == peers[0]
    assert choose(peers, cfg=cfg, cursors=cursors) == peers[1]
    cursors = {}
    assert choose(peers, cfg={'band_tolerance': .5}, cursors=cursors) == peers[0]
    assert choose(peers, cfg={'band_tolerance': .5}, cursors=cursors) == peers[1]


def test_least_inflight_initial_tie_and_strict_pin():
    peers = [device('a', 30), device('b', 31)]
    peers[0]['inflight'] = 1
    cursors = {}
    assert choose(peers, cursors=cursors) == peers[1]
    assert choose(peers, cursors=cursors) == peers[0]
    assert choose(peers, pin='b', cursors=cursors) == peers[1]
    peers[1]['inflight'] = 3
    assert choose(peers, pin='b', cursors=cursors) is None


def test_monitor_counters_and_read_only_metrics(monkeypatch):
    import event_log
    import ollama_front as front
    real_log = event_log.EventLog
    monkeypatch.setattr(event_log, 'EventLog', lambda *a, **kw: real_log(':memory:'))
    monkeypatch.delenv('FLEET_STAGING', raising=False)
    monkeypatch.setenv('DEVICE_SELECT', 'weakest_capable')
    m, path = mk({}, {'tiny': 2})
    peers = [device('a', 30), device('b', 31), device('c', 32)]
    monkeypatch.setattr(m, 'device_candidates', lambda _: peers)
    try:
        for _ in range(30):
            m.pick_host(model='tiny')
        assert m.selection_counts == {'a': 10, 'b': 10, 'c': 10}
        app = front._build_app()
        endpoint = next(r.endpoint for r in app.routes if r.path == '/gpu/fleet')
        state = inspect.getclosurevars(endpoint).nonlocals['state']
        state['gpu'] = m
        async def run():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url='http://test') as client:
                for route in ['/gpu/fleet', '/metrics', '/gpu/fleet']:
                    response = await client.get(route)
                    assert response.status_code == 200
                    assert response.json()['selection_counts'] == {'a': 10, 'b': 10, 'c': 10}
        before = dict(m._device_cursors)
        before_diagnostics = (m._last_note, m._device_scores, m._device_cap)
        asyncio.run(run())
        assert m._device_cursors == before
        assert (m._last_note, m._device_scores, m._device_cap) == before_diagnostics
        assert m._device_request_index == 30
        assert m.pick_host(model='tiny') == peers[0]['url']
        assert m.selection_counts['a'] == 11
        assert m.pick_host(model='tiny', pin='missing') is None
        assert sum(m.selection_counts.values()) == 31
    finally:
        os.unlink(path)


def test_provisional_health_windows_and_speed():
    now = [100000.]
    stats = ModelStats(now=lambda: now[0])
    a = device('cafe', 1, cafe=True)
    a.update(temp=None, health='UNKNOWN')
    stats.record('other', a['url'], 'ok')
    def refresh():
        a.update(stats.device_metrics('tiny', a['url']))
    refresh()
    assert choose([a]) == a
    stats.note_perf('tiny', a['url'], tok_s=5)
    stats.note_perf('tiny', a['url'], tok_s=5)
    refresh()
    assert choose([a]) == a
    stats.note_perf('tiny', a['url'], tok_s=5)
    refresh()
    assert choose([a]) is None
    assert select_device([a], 'big', 4, 'standard')[0] is None
    stats.observe_event('error', dict(path='/api/chat', model='other', chosen_upstream=a['url'],
                                    status=503, why='tunnel closed'))
    refresh()
    assert a['error_count_15m'] == 1
    assert choose([a]) is None
    now[0] += 901
    refresh()
    assert a['error_count_15m'] == 0
    now[0] += 86400
    refresh()
    assert a['success_count_24h'] == 0
    assert choose([a]) == a


@pytest.mark.parametrize('why', ['tunnel closed', 'tunnel_closed', 'controller_unreachable', 'host unreachable'])
def test_transport_errors_are_not_neutral(why):
    from model_stats import classify
    assert classify('error', 503, why) == 'fail'


def test_controller_member_capacity(monkeypatch):
    from device_select import power_rank
    m, path = mk({}, {'tiny': 2, 'large': 9})
    try:
        members = [dict(name=f'medianet{i}', online=True, ollama_ok=True, status='approved',
                        models=[{'name': 'tiny'}, {'name': 'large'}],
                        gpus=[dict(name='RTX 3060', memory_total_mb=6144, temperature_c=40)])
                   for i in range(1, 12)]
        # A controller is identified from its state-frame nodes, independently of its name.
        assert m.ingest_sample('sonic', [], [{'name': 'tiny'}], members=members)
        row = next(d for d in m.device_candidates('tiny') if d['name'] == 'sonic')
        assert row['controller'] and row['slots'] == 11
        assert slots_for(row, 2) == 11
        # A site controller is the bottom band while any PC can take the request (FLEET_SITE_RANK=bottom);
        # FLEET_SITE_RANK=weakest ranks it by its weakest eligible PC instead.
        assert row['power_rank'] == 0
        monkeypatch.setenv('FLEET_SITE_RANK', 'weakest')
        assert next(d for d in m.device_candidates('tiny') if d['name'] == 'sonic')['power_rank'] == power_rank({'gpu_name': 'RTX 3060'})
        monkeypatch.delenv('FLEET_SITE_RANK')
        stats = ModelStats()
        stats.record('tiny', row['url'], 'ok')
        m.device_metrics = stats.device_metrics
        monkeypatch.setenv('DEVICE_SELECT', 'weakest_capable')
        assert m.pick_host(model='tiny') == row['url']
        assert m._device_cap == 11
        members[0]['yielded'] = True
        members[1]['customer_active'] = True
        members[2]['online'] = False
        members[3]['ollama_ok'] = False
        members[4]['gpus'][0]['memory_total_mb'] = 1024
        members[5]['models'] = []
        members[6]['gpus'][0]['temperature_c'] = 90
        row = next(d for d in m.device_candidates('tiny') if d['name'] == 'sonic')
        assert row['slots'] == 4
        assert row['temp'] == 40
        assert next(d for d in m.device_candidates('large') if d['name'] == 'sonic')['slots'] == 0
        assert m.ingest_sample('sonic', [], [], members=[])
        assert next(d for d in m.device_candidates('tiny') if d['name'] == 'sonic')['slots'] == 0
    finally:
        os.unlink(path)


def test_provisional_health_replayed_from_events(tmp_path):
    import sqlite3
    now = 100000.
    path = tmp_path / 'events.db'
    with sqlite3.connect(path) as conn:
        conn.execute('CREATE TABLE events (ts, kind, path, model, chosen_upstream, status, why, duration_ms)')
        conn.executemany('INSERT INTO events VALUES (?,?,?,?,?,?,?,?)', [
            (now - 3600, 'request', '/api/chat', 'tiny', 'u', 200, '', 10),
            (now - 100, 'error', '/api/chat', 'other', 'u', 503, 'tunnel closed', 10),
        ])
    stats = ModelStats(now=lambda: now)
    assert stats.load_from_db(str(path)) == 2
    metrics = stats.device_metrics('tiny', 'u')
    assert metrics['success_count_24h'] == 1
    assert metrics['error_count_15m'] == 1


@pytest.mark.parametrize('field,value', [('temp', 83), ('tok_s', 29), ('error_count', 3)])
def test_band_peers_must_all_be_unavailable_to_escalate(field, value):
    peers = [device('a', 30), device('b', 35), device('c', 40)]
    peers[0][field] = value
    assert choose(peers) == peers[1]
    peers[1][field] = value
    assert choose(peers) == peers[2]


def test_provisional_health_does_not_override_failure():
    peer = device(success_count_24h=1, error_count_15m=0)
    peer['error_count'] = 3
    assert choose([peer]) is None


def test_front_rejection_reason_list(monkeypatch):
    import event_log
    import ollama_front as front
    log = event_log.EventLog(':memory:')
    monkeypatch.setattr(event_log, 'EventLog', lambda *a, **kw: log)
    monkeypatch.delenv('FLEET_STAGING', raising=False)
    monkeypatch.setenv('DEVICE_SELECT', 'weakest_capable')
    monkeypatch.setattr(front, '_read_lease', lambda: None)
    app = front._build_app()
    endpoint = next(r.endpoint for r in app.routes if r.path == '/api/chat')
    proxy = inspect.getclosurevars(endpoint).nonlocals['_proxy']
    once = inspect.getclosurevars(proxy).nonlocals['_proxy_once']
    state = inspect.getclosurevars(once).nonlocals['state']
    m, path = mk({}, {'tiny': 2})
    peers = [device(name) for name in ['raider', 'vulcan-g0', 'sonic', 'medianet-vm', 'vulcan-g1']]
    peers[0]['yielded'] = peers[1]['yielded'] = True
    peers[2].update(slots=2, inflight=2)
    peers[3]['circuit'] = 'half_open'
    peers[4]['inflight'] = 3
    monkeypatch.setattr(m, 'device_candidates', lambda _: peers)
    state['gpu'] = m
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url='http://test') as client:
            r = await client.post('/api/chat', json={'model': 'tiny'})
            assert r.status_code == 503
            assert r.json() == {'error': 'no capable device available'}
    try:
        asyncio.run(run())
        why = log.recent(kind='routing')[0]['why']
        for reason in ['raider:yielded', 'vulcan-g0:yielded', 'sonic:full 2/2',
                       'medianet-vm:half_open', 'vulcan-g1:full 3/3']:
            assert reason in why
    finally:
        os.unlink(path)
