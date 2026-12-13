import asyncio
import ast
from pathlib import Path

import httpx
import pytest
import device_tests as dt


def run_case(handler, transport=None, manual=True, **body):
    host = {'name': 'sonic', 'url': 'http://selected.invalid:11435', 'online': True, 'models': [{'name': 'tiny', 'digest': 'sha'}]}
    if transport is not None:
        host['diagnostic_transport'] = transport
    calls = []
    def dispatch(request):
        calls.append(request)
        if request.url.path == '/api/tags':
            return httpx.Response(200, json={'models': host['models']})
        return handler(request)
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(dispatch)) as client:
            return await dt.run({'device': 'server:sonic', 'model': 'tiny', 'manual': manual, **body}, dt.inventory([host], {}, {}), [host], client, 'http://other.invalid')
    return asyncio.run(go()), calls


def success(_):
    return httpx.Response(200, text='{"model":"tiny","response":"five","done":true,"eval_count":1,"eval_duration":1000000000}\n')


def test_explicit_ollama_pinned_without_token(monkeypatch):
    monkeypatch.setenv('FLEET_DIAGNOSTIC_TOKEN', 'test-secret')
    out, calls = run_case(success, 'ollama')
    assert out['ok'] and out['response'] == 'five'
    assert out['actual']['device'] == 'server:sonic'
    assert out['actual']['confirmed'] is False and out['actual']['gpu'] is None
    assert [r.url.path for r in calls] == ['/api/tags', '/api/generate']
    assert all(r.url.host == 'selected.invalid' for r in calls)
    assert all('x-fleet-diagnostic-token' not in r.headers for r in calls)


def test_default_transport_and_body_cannot_override(monkeypatch):
    monkeypatch.setenv('FLEET_DIAGNOSTIC_TOKEN', 'test-secret')
    out, calls = run_case(success, diagnostic_transport='ollama')
    assert out['ok']
    assert calls[-1].url.path == '/gpu/diagnostic/generate'
    assert calls[-1].headers['x-fleet-diagnostic-token'] == 'test-secret'


@pytest.mark.parametrize('status,content,code', [
    (404, '404 page not found', 'diagnostic_endpoint_missing'),
    (401, 'private credentials here', 'diagnostic_unauthorized'),
    (403, 'private credentials here', 'diagnostic_unauthorized'),
    (500, '{"error":"CUDA out of memory"}', 'insufficient_memory'),
    (404, '{"error":"model not found"}', 'model_unavailable'),
    (502, '<html>private credentials here</html>', 'diagnostic_http_error'),
    (200, 'not json', 'invalid_response'),
    (200, '[]', 'invalid_response'),
    (200, '{"model":"tiny","response":"partial"}', 'incomplete_stream'),
    (200, '{"model":"wrong","done":true}', 'model_mismatch'),
])
def test_errors_no_fallback(status, content, code):
    out, calls = run_case(lambda _: httpx.Response(status, text=content))
    assert not out['ok'] and out['error']['code'] == code
    assert 'private' not in out['error']['message']
    assert len(calls) == 2
    assert calls[-1].url.path == '/gpu/diagnostic/generate'


@pytest.mark.parametrize('transport,manual,code', [('bad', True, 'diagnostic_configuration'), ('ollama', False, 'manual_required')])
def test_configuration_fails_before_network(transport, manual, code):
    out, calls = run_case(success, transport, manual)
    assert out['error']['code'] == code and calls == []


def test_front_uses_host_config_not_request():
    tree = ast.parse((Path(__file__).parents[1] / 'ollama_front.py').read_text())
    outer = next(n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name == 'targeted_test')
    inner = next(n for n in outer.body if isinstance(n, ast.AsyncFunctionDef) and n.name == 'targeted')
    captured = {}
    class GPU:
        def snapshot(self):
            return [{'name': 'sonic', 'url': 'http://selected.invalid', 'diagnostic_transport': 'untrusted'}]
        def host_cfg(self, url):
            assert url == 'http://selected.invalid'
            return {'diagnostic_transport': 'ollama'}
    async def inventory():
        return {'devices': []}
    async def capture(p, data, hosts, *args, **kwargs):
        captured.update(hosts[0])
    from types import SimpleNamespace
    enclosing = ast.parse('''
async def enclosing():
    route_started = None
    route_queued = 0
''').body[0]
    enclosing.body.extend([inner, ast.parse('return await targeted()').body[0]])
    ns = dict(device_inventory=inventory, state={'gpu': GPU(), 'client': None}, staging=False, admit=None,
              device_tests=SimpleNamespace(run=capture), p={'diagnostic_transport': 'bad', 'run_id': 'test'},
              UPSTREAM='', _yield_status=None, time=SimpleNamespace(time=lambda: 0), events=None,
              route_event=lambda *args, **kwargs: None)
    exec(compile(ast.fix_missing_locations(ast.Module(body=[enclosing], type_ignores=[])), '<targeted>', 'exec'), ns)
    asyncio.run(ns['enclosing']())
    assert captured['diagnostic_transport'] == 'ollama'


def test_redirect_not_followed():
    out, calls = run_case(lambda _: httpx.Response(307, headers={'location': 'http://other.invalid/api/generate'}))
    assert out['error']['code'] == 'diagnostic_redirect'
    assert len(calls) == 2


def test_missing_endpoint_json_and_method_not_allowed():
    for status in (404, 405):
        out, calls = run_case(lambda _: httpx.Response(status, json={'detail': 'Not Found'}))
        assert out['error']['code'] == 'diagnostic_endpoint_missing'
        assert len(calls) == 2


def test_error_frame_does_not_echo_body():
    out, _ = run_case(lambda _: httpx.Response(200, text='{"error":"private credentials here"}\n'))
    assert not out['ok'] and 'private' not in out['error']['message']
