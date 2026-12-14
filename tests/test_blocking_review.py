"""Regressions for activity guards, detached diagnostics, and populated models."""
import ast
import asyncio
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
import json
from pathlib import Path
import shutil
import subprocess
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest


@pytest.mark.parametrize('manual', [None, False, 'true', 1, True])
@pytest.mark.parametrize('local', [False, True])
def test_legacy_activity_guard(manual, local):
    from fastapi import Request
    from fastapi.responses import JSONResponse
    tree = ast.parse(Path('ollama_front.py').read_text())
    fn = next(n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name == 'gpu_test')
    fn.decorator_list = []
    client = SimpleNamespace(post=AsyncMock(return_value=SimpleNamespace(
        status_code=200, json=lambda: {'embeddings': [[1]]})))
    host = {'url': 'http://raw', 'yielded': True}
    scope = dict(Request=Request, JSONResponse=JSONResponse, time=time, staging=False,
                 state={'gpu': None if local else SimpleNamespace(snapshot=lambda: [host]),
                        'client': client, 'caps': {'m': {'embedding': True}}},
                 UPSTREAM='http://raw', _yield_status=lambda: {'yielded': local}, events=Mock())
    exec(compile(ast.Module(body=[fn], type_ignores=[]), 'ollama_front.py', 'exec'), scope)
    body = {'host': 'http://raw/', 'model': 'm'}
    if manual is not None:
        body['manual'] = manual
    reply = asyncio.run(scope['gpu_test'](SimpleNamespace(json=AsyncMock(return_value=body))))
    assert reply.status_code == (200 if manual is True else 409)
    assert client.post.await_count == (1 if manual is True else 0)


@pytest.mark.parametrize('kind', ['controller', 'worker'])
def test_diagnostic_serializes_after_caller_timeout(kind):
    from fleet_site import Site
    from fleet_nodeagent import Agent
    obj = (Site if kind == 'controller' else Agent).__new__(Site if kind == 'controller' else Agent)
    entered = threading.Event()
    release = threading.Event()
    second_started = threading.Event()
    calls = []

    def execute(body, *args):
        calls.append(body['model'])
        if body['model'] == 'first':
            entered.set()
            assert release.wait(3)
        return 'finished'

    obj._diagnostic_locked = execute
    def second():
        second_started.set()
        return obj.diagnostic({'device': 'pc', 'model': 'second'})

    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(obj.diagnostic, {'device': 'pc', 'model': 'first'})
        try:
            assert entered.wait(1)
            with pytest.raises(FutureTimeout):
                first.result(timeout=.02)  # caller deadline does not terminate inference
            next_call = pool.submit(second)
            assert second_started.wait(1)
            with pytest.raises(FutureTimeout):
                next_call.result(timeout=.1)
            assert calls == ['first']
        finally:
            release.set()
        assert first.result(timeout=1) == next_call.result(timeout=1) == 'finished'
        assert calls == ['first', 'second']


def test_populated_models_renderer(tmp_path):
    from dashboard_page import DASHBOARD_HTML
    node = shutil.which('node')
    if not node:
        pytest.skip('Node unavailable')
    script = DASHBOARD_HTML.split('<script>')[-1].split('</script>')[0]
    renderer = script[script.index('function renderModels()'):script.index("document.querySelectorAll('#mt th.sortable').forEach(th=>th.onclick")]
    harness = r'''
const assert=require('node:assert/strict');
const nodes={}; const $=s=>nodes[s]??=( {value:'',innerHTML:''} );
const document={querySelectorAll:()=>[]},OV={},RS=null,msort={k:'model',asc:true};
const esc=s=>String(s).replaceAll('<','&lt;'),fillSelect=()=>{},setHTML=(n,s)=>n.innerHTML=s,setText=()=>{};
const fmtPct=()=>'',fmtN=()=>'',fmtMs=()=>'',AGO=()=>'',errCls=()=>'';
const hostTested=h=>{assert(h);return 'tested '+h.name};
const base={known:true,worker:'worker',server:'server',site:'home',state:{key:'available',cls:'',txt:'Available'},samples:0,sr:null,codes:{},rpm:0};
let fixture=[{...base,model:'<model>',h:{name:'host'}}];const pairRows=()=>fixture;
const DEV={devices:[]},kpi=()=>'',inventoryVerified=()=>false;function mk(n){return String(n)}
'''
    harness += script[script.index('function modelPc('):script.index('function renderModels()')]
    harness += script[script.index('const MODEL_BADGE_HUES'):script.index('/* One shared action')]
    harness += script[script.index('function stateCell('):script.index('function workerStatusCell(')]
    harness += renderer + r'''
renderModels();assert($('#mt tbody').innerHTML.includes('&lt;model>'));assert($('#mt tbody').innerHTML.includes('tested host'));
$('#fst').value='gone';fixture=[{...base,known:false,model:'gone-model',h:null}];
renderModels();assert($('#mt tbody').innerHTML.includes('gone-model'));
'''
    path = tmp_path / 'models.cjs'
    path.write_text(harness)
    subprocess.run([node, str(path)], check=True, capture_output=True, text=True)
