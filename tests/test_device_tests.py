import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx
import pytest

import device_tests as dt
import fleet_nodeagent as worker
import fleet_site
from fleet_diagnostic import result, timeout_s


def fixture_data(active=False):
    hosts = [{"name": "site", "url": "http://site.tunnel.fleet:11434"},
             {"name": "home", "url": "http://home.invalid", "is_self": True,
              "online": True, "yielded": active, "models": [{"name": "tiny", "digest": "sha256:real"}]}]
    frame = {"supports_device_targeting": True, "nodes": [
        {"name": "pc", "node_id": "enrolled-1", "online": True, "customer_active": active,
         "model_inventory_source": "own_ollama", "model_inventory_status": "verified", "model_inventory_at": time.time(), "model_inventory_age_s": 0, "_model_inventory_received_monotonic": time.monotonic(),
         "models": [{"name": "tiny", "digest": "sha256:real", "size": 123}]},
        {"name": "offline", "node_id": "enrolled-2", "online": False}]}
    data = dt.inventory(hosts, {"sites": [{"name": "site", "online": True}]}, {"site": SimpleNamespace(state_received_monotonic=time.monotonic(), state=frame)})
    return data, hosts


def run(body, handler, data=None, hosts=None, staging=False):
    if data is None:
        data, hosts = fixture_data()

    async def call():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await dt.run(body, data, hosts, client, "http://local.invalid", staging)
    return asyncio.run(call())


def body(**kwargs):
    return {"device": "enrolled-1", "controller": "site", "model": "tiny", "manual": True, **kwargs}


def test_inventory_uses_enrollment_identity_and_preserves_unknowns():
    data, _ = fixture_data()
    pc = next(d for d in data["devices"] if d["id"] == "enrolled-1")
    assert pc["states"]["installer_ok"] is None
    assert pc["states"]["inference_ready"] is None
    assert pc["models"][0]["digest"] == "sha256:real"
    assert next(d for d in data["devices"] if d["id"] == "enrolled-2")["states"]["heartbeat_online"] is False


@pytest.mark.parametrize('changes,code', [({"device": "unknown"}, "device_unknown"),
    ({"device": "enrolled-2"}, "device_offline"), ({"model": "missing"}, "model_unavailable")])
def test_preflight_never_sends(changes, code):
    send = Mock(side_effect=AssertionError("must not route"))
    assert run(body(**changes), send)["error"]["code"] == code
    send.assert_not_called()


def test_no_fallback_and_identity_mismatch():
    calls = []
    def send(request):
        calls.append(request)
        out = result(body())
        out.update(ok=True, response="wrong")
        out["actual"].update(controller="site", device="another-worker", confirmed=True)
        return httpx.Response(200, json=out)
    out = run(body(), send)
    assert out["error"]["code"] == "device_mismatch"
    assert not out["ok"]
    assert len(calls) == 1
    assert str(calls[0].url) == "http://site.tunnel.fleet:11434/gpu/test"


@pytest.mark.parametrize('raw', ['device busy (inflight>=1) - no fallback',
    {'code': 'device_busy', 'message': 'device busy'}, '', {}, [], None])
def test_controller_error_is_persistable_failure(raw, tmp_path):
    from fleet_store import FleetStore
    def send(request):
        value = result(body())
        value['error'] = raw
        value['actual'].update(controller='site', device='enrolled-1')
        return httpx.Response(409, json=value)
    out = run(body(), send)
    assert out['ok'] is False
    assert isinstance(out['error']['code'], str)
    assert isinstance(out['error']['message'], str)
    store = FleetStore(str(tmp_path / 'records.db'))
    try:
        store.save_test(body(), out)
        assert store.latest()[0]['ok'] is False
    finally:
        store.close()


def test_controller_non_object_response_fails_closed():
    out = run(body(), lambda request: httpx.Response(502, json=['failure']))
    assert out['error']['code'] == 'invalid_response'
    assert out['ok'] is False


def test_confirmed_worker_success_and_manual_policy():
    data, hosts = fixture_data(active=True)
    def send(request):
        assert json.loads(request.content)["manual"] in (True, False)
        out = result(body())
        out.update(ok=True, response="OK", eval_count=2)
        out["actual"].update(controller="site", device="enrolled-1", confirmed=True, confirmation="worker-reported", model="tiny")
        return httpx.Response(200, json=out)
    assert run(body(), send, data, hosts)["ok"]
    assert run(body(manual=False), send, data, hosts)["error"]["code"] == "reserved_for_user"


def test_unsupported_controller_and_staging_tunnel_fail_closed():
    data, hosts = fixture_data()
    data["controllers"][0]["supports_device_targeting"] = False
    send = Mock(side_effect=AssertionError("must not route"))
    assert run(body(), send, data, hosts)["error"]["code"] == "targeting_unsupported"
    assert run(body(), send, data, hosts, True)["error"]["code"] == "tunnel_error"
    send.assert_not_called()


@pytest.mark.parametrize('exc,code', [(httpx.ReadTimeout("x"), "timeout"), (httpx.ConnectError("x"), "tunnel_error")])
def test_transport_errors(exc, code):
    send = Mock(side_effect=exc)
    assert run(body(), send)["error"]["code"] == code
    assert send.call_count == 1


def test_home_manual_uses_only_local_backend_and_maps_oom():
    data, hosts = fixture_data(active=True)
    calls = []
    def send(request):
        calls.append(str(request.url))
        return httpx.Response(500, json={"error": "CUDA out of memory"})
    out = run(body(device="server:home", controller=None), send, data, hosts)
    assert out["error"]["code"] == "insufficient_memory"
    assert calls == ["http://home.invalid/api/tags", "http://home.invalid/gpu/diagnostic/generate"]
    assert out["actual"]["device"] == "server:home"


def _caps_send(caps, calls, embed_vec=(0.1, 0.2, 0.3)):
    def send(request):
        u = str(request.url)
        calls.append(u)
        if u.endswith("/api/show"):
            return httpx.Response(200, json={"capabilities": caps})
        if u.endswith("/api/embed"):
            return httpx.Response(200, json={"embeddings": [list(embed_vec)]})
        if u.endswith("/api/tags"):
            return httpx.Response(200, json={"models": []})
        return httpx.Response(400, json={"error": "\"m\" does not support generate"})
    return send


def test_embedding_model_is_tested_with_embed_not_generate():
    dt._KIND_CACHE.clear()
    data, hosts = fixture_data(active=True)
    calls = []
    out = run(body(device="server:home", controller=None), _caps_send(["embedding"], calls), data, hosts)
    assert out["ok"] is True and "vector length 3" in out["response"]
    assert [c.rsplit("/", 1)[-1] for c in calls if not c.endswith("/api/tags")] == ["generate", "show", "embed"]


def test_non_completion_model_is_skipped_not_failed():
    dt._KIND_CACHE.clear()
    data, hosts = fixture_data(active=True)
    calls = []
    out = run(body(device="server:home", controller=None), _caps_send(["decision"], calls), data, hosts)
    assert out["error"]["code"] == "not_applicable"
    assert all("home.invalid" in c for c in calls)   # only the selected endpoint is ever contacted


def test_cloud_model_is_skipped_without_contacting_the_device():
    dt._KIND_CACHE.clear()
    data, hosts = fixture_data(active=True)
    for d in data["devices"]:
        d["models"] = list(d.get("models") or []) + [{"name": "glm-5.3:cloud-ctx64k"}]
    calls = []
    out = run(body(device="server:home", controller=None, model="glm-5.3:cloud-ctx64k"), _caps_send(["completion"], calls), data, hosts)
    assert out["error"]["code"] == "not_applicable"
    assert calls == []


def test_timeout_clamps_and_unknown_telemetry():
    assert [timeout_s(x) for x in (None, -4, 999, "nan", "bad")] == [120, 5, 300, 120, 120]
    history, rows = dt.history([], "pc", "1h")
    assert not rows
    assert all(not s["collected"] and not s["points"] for s in history["series"].values())


def test_history_only_real_device_events():
    rows = [{"ts": time.time(), "status": 200, "why": json.dumps({"selected": {"device": "pc"}, "tokens_per_s": 4})},
            {"ts": time.time(), "status": 500, "why": json.dumps({"selected": {"device": "other"}})}]
    hist, found = dt.history(rows, "pc", "1h")
    assert len(found) == 1
    assert hist["series"]["tokens_per_s"]["points"][0][1] == 4
    assert hist["series"]["gpu_temp_c"]["collected"] is False


def test_worker_manual_bypass_keeps_identity_and_installed_model_checks():
    agent = worker.Agent.__new__(worker.Agent)
    agent.node_id, agent.name, agent.ollama = "enrolled-1", "pc", "http://local.invalid"
    agent.approved = agent.yielded = agent.gizmo_yield = True
    with patch.object(worker, "jget", return_value={"models": [{"name": "tiny", "digest": "real"}]}), patch.object(worker.Agent, "_diagnostic_generate", return_value={"response": "OK", "model": "tiny", "done": True}) as infer:
        assert agent.diagnostic(body(manual=False))["error"]["code"] == "reserved_for_user"
        out = agent.diagnostic(body())
        assert out["ok"] and out["actual"]["device"] == "enrolled-1" and out["actual"]["confirmed"]
        assert infer.call_count == 1
        assert agent.diagnostic(body(model="missing"))["error"]["code"] == "model_unavailable"
        assert agent.diagnostic(body(device="other"))["error"]["code"] == "device_mismatch"
        assert infer.call_count == 1


def test_controller_manual_bypass_does_not_change_scheduler():
    site = fleet_site.Site.__new__(fleet_site.Site)
    site.controller_id = "site"
    site.pcs = {"pc": {"ts": time.time(), "model_inventory_source": "own_ollama", "model_inventory_status": "verified", "model_inventory_at": time.time(), "model_inventory_age_s": 0, "_model_inventory_received_monotonic": time.monotonic(), "models": [{"name": "tiny"}], "ip": "worker.invalid"}}
    site.fst = SimpleNamespace(_read=lambda: {"nodes": {"pc": {"role": "pc", "node_id": "enrolled-1", "status": "approved", "token": "test-token"}}})
    site.effective_yield = lambda n, p: True
    assert site.pick("tiny") is None
    out = result(body())
    out["actual"].update(device="enrolled-1", confirmed=True, confirmation="worker-reported", model="tiny")
    out.update(ok=True, response="OK")
    response = Mock(read=lambda: json.dumps(out).encode())
    connection = Mock(getresponse=lambda: response)
    with patch.object(fleet_site.http.client, "HTTPConnection", return_value=connection) as connect:
        def call(b):
            return json.loads(b''.join(site.diagnostic(b)[2]))
        assert call(body(manual=False))["error"]["code"] == "reserved_for_user"
        assert call(body())["ok"]
        assert connect.call_count == 2
        assert site.pick("tiny") is None
        out["actual"]["device"] = "other"
        assert call(body())["error"]["code"] == "device_mismatch"


def test_deployed_recon_shape():
    from pathlib import Path
    path = Path('/home/hazemhagrass/fleet-tests-tab/logs/recon/gpu_nodes.json')
    if not path.exists():
        pytest.skip('local recon not available')
    nodes = json.loads(path.read_text())
    data = dt.inventory(nodes['home'], nodes, {})
    pcs = [d for d in data['devices'] if d['kind'] == 'pc']
    assert len(pcs) == 11
    assert all(not c['supports_device_targeting'] for c in data['controllers'])
    assert all(d['id'] != p.get('ip') for d in pcs for s in nodes['sites'] for p in s['pcs'])


def test_staging_routes_and_no_background_jobs(monkeypatch, tmp_path):
    monkeypatch.setenv('FLEET_STAGING', '1')
    monkeypatch.setenv('FLEET_STAGING_EVENT_DB', str(tmp_path / 'stage.db'))
    monkeypatch.setenv('FLEET_ROLE', 'hub')
    import ollama_front
    data, hosts = fixture_data()
    app = ollama_front._build_app()
    calls = []
    def production(request):
        calls.append(request.url.path)
        if request.url.path == '/gpu/devices':
            return httpx.Response(200, json=data)
        if request.url.path == '/gpu/nodes':
            return httpx.Response(200, json={'home': hosts, 'sites': [{'name': 'site', 'online': True, 'pcs': [{'node_id': 'enrolled-1', 'name': 'pc', 'online': True, 'models': [{'name': 'tiny', 'digest': 'sha256:real', 'size': 123}]}, {'node_id': 'enrolled-2', 'name': 'offline', 'online': False}]}]})
        return httpx.Response(200, json={})

    async def scenario():
        backend = httpx.AsyncClient(transport=httpx.MockTransport(production))
        with patch.object(ollama_front, 'FleetMonitor', side_effect=AssertionError('staging monitor started')), patch.object(httpx, 'AsyncClient', return_value=backend):
            await app.router._startup()
        assert not hasattr(app.state, 'tunnels')
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://stage') as client:
            assert {d['id'] for d in (await client.get('/gpu/devices')).json()['devices']} == {d['id'] for d in data['devices']}
            detail = (await client.get('/gpu/devices/enrolled-1')).json()
            assert detail['recent_events'] == []
            assert (await client.get('/gpu/devices/missing')).status_code == 404
            out = (await client.post('/gpu/test', json=body())).json()
            assert out['error']['code'] == 'tunnel_error'
            detail = (await client.get('/gpu/devices/enrolled-1')).json()
            assert len(detail['recent_errors']) == 1
            history = (await client.get('/gpu/devices/enrolled-1/history?range=1h')).json()
            assert history['series']['errors']['points'][0][1] == 1
            assert not history['series']['gpu_temp_c']['collected']
            assert (await client.post('/api/generate', json={})).status_code == 403
        with patch('threading.Timer'):
            await app.router._shutdown()
    asyncio.run(scenario())
    assert set(calls) == set(__import__('staging_source').PATHS)
    assert (tmp_path / 'stage.db').exists()


def test_worker_http_auth_and_manual_scope():
    import io
    agent = worker.Agent.__new__(worker.Agent)
    agent.node_id, agent.name, agent.ollama = 'enrolled-1', 'pc', 'http://local.invalid'
    agent.approved = agent.yielded = agent.gizmo_yield = True
    agent.allow, agent.token, agent.port = {'127.0.0.1'}, 'test-token', 11434
    with patch.object(worker, 'ThreadingHTTPServer') as server, patch.object(worker.threading, 'Thread'):
        agent.serve()
        handler = server.call_args.args[1]
    def request(path, token):
        payload = json.dumps(body()).encode()
        h = handler.__new__(handler)
        h.connection = Mock()
        h.client_address, h.command, h.path = ('127.0.0.1', 1), 'POST', path
        h.headers = {'X-Fleet-Token': token, 'Content-Length': str(len(payload))}
        h.rfile, h.wfile = io.BytesIO(payload), io.BytesIO()
        h.send_response, h.send_header, h.end_headers = Mock(), Mock(), Mock()
        h.handle_any()
        return h.send_response.call_args.args[0], h.wfile.getvalue()
    with patch.object(worker, 'jget', return_value={'models': [{'name': 'tiny'}]}), patch.object(worker.Agent, '_diagnostic_generate', return_value={'response': 'OK', 'model': 'tiny', 'done': True}) as infer:
        assert request('/gpu/test', 'wrong')[0] == 403
        assert request('/api/generate', 'test-token')[0] == 503
        infer.assert_not_called()
        status, payload = request('/gpu/test', 'test-token')
        assert status == 200 and json.loads(payload)['ok']
        assert infer.call_count == 1
