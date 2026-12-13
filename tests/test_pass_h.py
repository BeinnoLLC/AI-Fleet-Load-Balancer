import asyncio
import json

import httpx
import pytest

from device_tests import inventory, run
from diagnostic_batches import DiagnosticBatches
from fleet_diagnostic import result
from fleet_store import FleetStore


@pytest.mark.parametrize('name,port', [('sonic',11435),('vulcan-g0',11444),('vulcan-g1',11445)])
@pytest.mark.parametrize('manual', [True, False])
def test_home_direct_exact_endpoint_and_tag(name, port, manual):
    tag = 'qwen3:0.6b-ctx64k'
    hosts = [dict(name=name,url=f'http://192.168.1.68:{port}',models=[tag],user_active=True,yielded=True)]
    calls=[]
    def backend(req):
        calls.append(req)
        if req.url.path == '/api/tags':
            return httpx.Response(200,json={'models':[{'name':tag,'digest':'sha256:exact'}]})
        if req.url.path == '/gpu/test':
            return httpx.Response(404,text='old front or bare Ollama')
        assert req.url.path == '/gpu/diagnostic/generate'
        assert req.url.port == port
        assert json.loads(req.content)['model'] == tag
        assert 'x-fleet-diagnostic-token' in req.headers
        assert json.loads(req.content)['manual'] is manual
        return httpx.Response(200,text=json.dumps({'model':tag,'response':'OK','done':False})+'\n'+json.dumps({'model':tag,'done':True,'eval_count':2,'eval_duration':1000000000}))
    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(backend)) as c:
            out=await run(dict(device='server:'+name,model=tag,manual=manual),inventory(hosts,{},{}),hosts,c,'http://wrong-host')
        if not manual:
            assert out['error']['code'] == 'reserved_for_user'
            assert not calls
            return
        assert out['actual']['digest'] is None
        assert out['ok'] and out['user_active'] is True
        assert out['actual']['confirmation']=='registered-endpoint'
        assert out['actual']['device']=='server:'+name
        assert out['digest']=='sha256:exact' and out['tokens_per_s']==2 and out['ttft_ms'] is not None
    asyncio.run(scenario())
    assert [r.url.path for r in calls]==(['/api/tags','/gpu/diagnostic/generate'] if manual else [])


def test_connection_error_has_endpoint_and_exception():
    hosts=[dict(name='sonic',url='http://user:password@192.168.1.68:11435',models=['m'])]
    def backend(req):
        raise httpx.ConnectError('Connection refused',request=req)
    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(backend)) as c:
            out=await run(dict(device='server:sonic',model='m'),inventory(hosts,{},{}),hosts,c,'http://other')
        assert out['error']==dict(code='controller_unreachable',message='192.168.1.68:11435: ConnectError: Connection refused')
    asyncio.run(scenario())


def test_batch_persistence_parallel_lanes_and_stop(tmp_path):
    async def scenario():
        store=FleetStore(tmp_path/'db')
        hosts=[dict(name=n,url=u,models=['m']) for n,u in [('g0','http://v:1'),('g1','http://v:2'),('sonic','http://s:1')]]
        data=inventory(hosts,{},{});active=set();started=asyncio.Event();release=asyncio.Event()
        async def execute(p):
            host=next(d['machine_id'] for d in data['devices'] if d['id']==p['device'])
            assert host not in active
            active.add(host)
            if len(active)==2:started.set()
            try:await release.wait()
            finally:active.remove(host)
            return result(p)
        manager=DiagnosticBatches(store,execute)
        state=manager.start({'targets':[{'device':d['id'],'model':'m'} for d in data['devices']]},data)
        await asyncio.wait_for(started.wait(),1)
        reader=FleetStore(tmp_path/'db')
        saved=reader.active_batches()[0]
        assert [r['status'] for r in saved['rows']].count('running')==2
        assert [r['status'] for r in saved['rows']].count('queued')==1
        assert saved['batch_id']==state['batch_id']
        stopped=await manager.stop(state['batch_id'])
        assert stopped['status']=='running' and stopped['stop_requested']
        assert [r['status'] for r in stopped['rows']].count('running')==2
        assert [r['status'] for r in stopped['rows']].count('cancelled')==1
        assert active
        task=manager.tasks[state['batch_id']]
        release.set()
        await task
        assert not active and not reader.active_batches()
        assert reader.get_batch(state['batch_id'])['status']=='cancelled'
        reader.close();store.close()
    asyncio.run(scenario())


def test_controllers_rejected_and_interrupted_state(tmp_path):
    store=FleetStore(tmp_path/'db')
    manager=DiagnosticBatches(store,None)
    data=inventory([],{'sites':[{'name':'medianet-vm'}]}, {})
    with pytest.raises(ValueError,match='non-testable'):
        manager.start({'targets':[{'device':'controller:medianet-vm','model':'m'}]},data)
    store.save_batch(dict(batch_id='old',status='running',rows=[{'status':'running'},{'status':'queued'}]))
    DiagnosticBatches(store,None)
    assert store.get_batch('old')['status']=='interrupted'
    assert all(r['status']=='interrupted' for r in store.get_batch('old')['rows'])
    store.close()


def test_batch_api_refresh_and_results(monkeypatch, tmp_path):
    from unittest.mock import patch
    import ollama_front
    monkeypatch.setenv('FLEET_STAGING','1')
    monkeypatch.setenv('FLEET_STAGING_EVENT_DB',str(tmp_path/'api.db'))
    host=dict(name='sonic',url='http://sonic:11435',online=True,models=[{'name':'m-ctx64k'}],user_active=True)
    async def scenario():
        gate=asyncio.Event()
        async def upstream(req):
            if req.url.path=='/gpu/nodes':return httpx.Response(200,json={'home':[host],'sites':[]})
            if req.url.path=='/gpu/overview':return httpx.Response(200,json={'hosts':[host]})
            if req.url.path in ('/gpu/models','/api/tags'):return httpx.Response(200,json={'hosts':[host],'models':host['models']})
            if req.url.path=='/gpu/diagnostic/generate':
                await gate.wait()
                return httpx.Response(200,json={'model':'m-ctx64k','done':True,'response':'OK'})
            return httpx.Response(200,json={})
        app=ollama_front._build_app()
        backend=httpx.AsyncClient(transport=httpx.MockTransport(upstream))
        with patch.object(httpx,'AsyncClient',return_value=backend):await app.router._startup()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app),base_url='http://stage') as client:
            response=await client.post('/gpu/test/batches',json={'targets':[{'device':'server:sonic','model':'m-ctx64k'}],'manual':True})
            assert response.status_code==200
            batch_id=response.json()['batch_id']
            # A new browser client reattaches from API state, no localStorage needed.
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app),base_url='http://stage') as refreshed:
                active=(await refreshed.get('/gpu/test/batches/active')).json()['batches']
                assert active[0]['batch_id']==batch_id
                assert (await refreshed.get('/gpu/test/batches/'+batch_id)).json()['rows'][0]['model']=='m-ctx64k'
            gate.set()
            for _ in range(100):
                state=(await client.get('/gpu/test/batches/'+batch_id)).json()
                if state['status']=='finished':break
                await asyncio.sleep(.01)
            assert state['status']=='finished' and state['rows'][0]['result']['ok']
            assert (await client.get('/gpu/test/results')).json()['results'][0]['user_active'] is True
            assert (await client.get('/gpu/test/batches/active')).json()=={'batches':[]}
            devices = (await client.get('/gpu/devices')).json()['devices']
            assert next(d for d in devices if d['id']=='server:sonic')['last_tested_at'] > 0
            assert (await client.get('/gpu/test/batches/missing')).status_code==404
        with patch('threading.Timer'):await app.router._shutdown()
    asyncio.run(scenario())


def test_modal_component_progress_minimize_restore_and_stop(tmp_path):
    import shutil
    import subprocess
    from dashboard_page import DASHBOARD_HTML
    node=shutil.which('node')
    if not node:pytest.skip('Node unavailable')
    script=DASHBOARD_HTML.split('<script>')[-1].split('</script>')[0]
    component=script[script.index('function testProgressSegments('):script.index('async function runTestRows(')]
    harness=r'''
const assert=require('node:assert/strict');
const elements=new Map();const $=key=>{if(!elements.has(key))elements.set(key,{classList:{toggle(){},add(){},remove(){}},open:false,showModal(){this.open=true},close(){this.open=false}});return elements.get(key)};
let TEST_BUSY=false;const TEST_RESULTS=new Map(),testKey=(d,m)=>JSON.stringify([d,m]);
const mergeTestResult=(key,result)=>TEST_RESULTS.set(key,result);
const esc=x=>String(x??'').replaceAll('<','&lt;').replaceAll('"','&quot;');const renderTests=()=>{};
let stopped='';const fetch=async url=>{stopped=url;return {ok:true,json:async()=>({...state,status:'cancelled'})}};
const state={batch_id:'b',status:'running',started:Date.now()/1000,rows:[{host:'vulcan',host_label:'Vulcan',device:'g0',model:'m-ctx64k',status:'running'},{host:'vulcan',host_label:'Vulcan',device:'g1',model:'m',status:'queued'},{host:'sonic',host_label:'Sonic',device:'s',model:'m',status:'failed',result:{ok:false}}]};
''' + script[script.index('const MODEL_BADGE_HUES'):script.index('/* One shared action')] + component + r'''
(async()=>{
TestProgress.render(state);assert($('#t-modal-progress').innerHTML.includes('1 failed'));assert($('#t-modal-progress').innerHTML.includes('1 queued'));assert($('#t-modal').open);
assert.equal(($('#t-lanes').innerHTML.match(/class="t-lane"/g)||[]).length,3);assert($('#t-lanes').innerHTML.includes('m-ctx64k'));assert($('#t-lanes').innerHTML.includes('data-device="g1"'));
$('#t-modal-min').onclick();assert(!$('#t-modal').open);$('#t-pill').onclick();assert($('#t-modal').open);
await TestProgress.stop();assert.equal(stopped,'/gpu/test/batches/b/stop');assert.equal(TEST_BUSY,false);
})().catch(e=>{console.error(e);process.exit(1)});
'''
    path=tmp_path/'modal.cjs';path.write_text(harness)
    subprocess.run([node,str(path)],check=True,capture_output=True,text=True)
