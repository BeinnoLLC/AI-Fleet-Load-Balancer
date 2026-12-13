"""Table-first theme, row contracts and persisted diagnostic timestamps."""
import importlib.util
import shutil
import subprocess
import time

import pytest

from dashboard_page import DASHBOARD_HTML
from fleet_store import FleetStore


def test_last_tested_uses_persisted_attempts(tmp_path, monkeypatch):
    db = tmp_path / 'fleet.db'
    store = FleetStore(db)
    assert store.last_tested() == {}
    monkeypatch.setattr(time, 'time', lambda: 100)
    store.save_test({'device': 'a', 'model': 'old'}, {'ok': True})
    monkeypatch.setattr(time, 'time', lambda: 200)
    store.save_test({'device': 'a', 'model': 'new'}, {'ok': False, 'error': {'code': 'offline'}})
    store.save_test({'device': 'b', 'model': 'm'}, {'ok': True})
    store.close()
    reopened = FleetStore(db)
    assert reopened.last_tested() == {'a': 200, 'b': 200}
    reopened.close()


def test_table_rows_thresholds_links_and_defaults(tmp_path):
    node = shutil.which('node')
    if not node:
        pytest.skip('Node unavailable')
    script = DASHBOARD_HTML.split('<script>')[-1].split('</script>')[0]
    helpers = script[script.index('const stateLabels='):script.index('async function refreshDevices()')]
    helpers += script[script.index('function measuredUtil('):script.index('function workerGpus(')]
    helpers += script[script.index('function enrolledDevice('):script.index('/* ---------- queue + charts')]
    helpers += script[script.index('function reasonOf('):script.index("$('#nt tbody').addEventListener")]
    harness = r'''
const assert=require('node:assert/strict');
const esc=s=>String(s??'').replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('"','&quot;');
const AGO=t=>`<span data-ago="${t}"></span>`,UNTIL=()=>'',gpuName=s=>s;
const rendered={}; const $=s=>s,setHTML=(s,v)=>rendered[s]=v;
const element={setAttribute:()=>{},addEventListener:()=>{}};
const localStorage={getItem:()=>null},document={querySelectorAll:()=>[],createElement:()=>element,body:{append:()=>{}},addEventListener:()=>{}};
const window={addEventListener:()=>{}};
const fmtMs=()=> '—',fmtPct=()=> '—',errCls=()=>'',workerGpus=h=>h.gpus||[];
const workerState=()=>({key:'available',cls:'p-ok',txt:'Available'});
const h={name:'worker <one>',online:true,gpus:[{index:0,name:'GPU',memory_used_mb:1024,memory_total_mb:8192,utilization_pct:null}]};
const d={id:'server:a/b',name:h.name,kind:'server',site:'home',states:{inference_ready:true},models:[{name:'m'}],last_tested_at:123,gpus:[{index:0,name:'GPU',outcomes:{samples:4,success_rate:95}}]};
const DEV={devices:[d]},OV={hosts:[h]},NODES={ts:150};
const gpuPanels=()=>[{h,g:h.gpus[0],key:'k'}],groupServers=()=>[],fleetVramHTML=()=>'',WCOL={},HIST={};
'''
    harness += helpers + r'''
for(const [rate,level] of [[100,'g'],[95,'g'],[94.9,'a'],[80,'a'],[79.9,'r'],[0,'r']]){
 assert(successCell({outcomes:{samples:1,success_rate:rate}}).includes(`sr ${level}`));
}
for(const outcomes of [undefined,{samples:0,success_rate:100},{samples:1,success_rate:null}]){
 assert(successCell({outcomes}).includes('sr n'));assert(successCell({outcomes}).includes('no data'));
}
renderHostList();
const host=rendered['#ht tbody'];
assert(host.includes('class="models-chip" href="#device/server%3Aa%2Fb"'));
assert(host.includes('data-ago="123"'));assert(host.includes('status-dot available'));
assert(host.includes('data-label="Models / tests"'));assert(host.includes('data-level="none"'));
assert(host.includes('gpu-chip'));assert(host.includes('vram-chip'));assert(host.includes('sr g'));
renderNodeList([{key:'s',name:'Host',workers:[h],meta:[],status:{cls:'p-ok',txt:'Online'}}],()=>true,()=>true,'');
assert(rendered['#nt tbody'].includes('data-ago="123"'));
assert(rendered['#nt tbody'].includes('models-chip'));
const card=deviceCard(d);assert(card.includes('status-dot available'));assert(card.includes('data-ago="123"'));
assert(!card.includes('stats3'));assert(!card.includes('last-error'));
'''
    path = tmp_path / 'rows.cjs'
    path.write_text(harness)
    subprocess.run([node, '--check'], input=script, text=True, check=True, capture_output=True)
    subprocess.run([node, str(path)], check=True, text=True, capture_output=True)
    assert "overview:'list',nodes:'list'" in script
    assert "gpus:'list'" in script
    assert "localStorage.setItem('fleetView:'+v,VIEW[v])" in script


@pytest.mark.skipif(importlib.util.find_spec('playwright') is None, reason='Playwright unavailable')
def test_fixture_viewports_without_local_recon():
    """No private recon files or live fleet needed for responsive regressions."""
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        browser = p.chromium.launch()
        try:
            for width in (390, 1024, 1280, 1440):
                for theme in ('light', 'dark'):
                    context = browser.new_context(viewport={'width': width, 'height': 900}, color_scheme=theme)
                    page = context.new_page()
                    errors = []
                    page.on('pageerror', lambda error: errors.append(str(error)))
                    page.route('**/*', lambda route: route.fulfill(content_type='text/html', body=DASHBOARD_HTML)
                               if route.request.url.endswith('/dashboard') else route.fulfill(json={'devices': [], 'controllers': [], 'hosts': [], 'home': [], 'sites': []}))
                    page.goto('http://fleet.invalid/dashboard')
                    page.wait_for_function("location.hash === '#overview'")
                    page.evaluate("localStorage.setItem('fleetTheme', " + repr(theme) + ");applyTheme()")
                    page.evaluate('''() => {
                      clearTimeout(timer);
                      const h={name:'fixture',online:true,url:'http://fixture:11434',models:[{name:'model-'+ 'x'.repeat(70)}],gpus:[{index:0,name:'GPU',memory_used_mb:1024,memory_total_mb:8192,utilization_pct:20}]};
                      const d={id:'server:fixture',name:'fixture',site:'home',kind:'server',host_label:'fixture',states:{inference_ready:true,heartbeat_online:true},models:h.models,gpus:[{index:0,name:'GPU',vram_used_mb:1024,vram_total_mb:8192,gpu_util_pct:20,outcomes:{samples:1,success_rate:95}}],last_tested_at:123};
                      DEV={devices:[d],controllers:[]};OV={hosts:[h],ts:150};NODES={home:[h],sites:[],ts:150};
                      renderHosts();renderNodes();renderTests();
                    }''')
                    for tab, table in [('overview', '#ht'), ('nodes', '#nt')]:
                        page.evaluate("tab=" + repr(tab) + ";document.querySelectorAll('main>section').forEach(s=>s.classList.toggle('hide',s.id!=='tab-'+tab))")
                        assert page.locator(table).is_visible()
                        for mode in ('cards', 'list'):
                            page.locator(f'[data-view-target="{tab}"]').click()
                            assert page.evaluate(f'localStorage.getItem("fleetView:{tab}")') == mode
                            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                        if width == 390:
                            assert page.locator(table+' .c-mod').first.is_visible()
                            assert page.locator(table+' .c-mod').first.evaluate("e=>getComputedStyle(e,'::before').content") == '"Models / tests"'
                    page.evaluate("document.querySelectorAll('main>section').forEach(s=>s.classList.toggle('hide',s.id!=='tab-tests'))")
                    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                    page.evaluate("renderDeviceDetail(DEV.devices[0],null,'device');document.querySelector('#device-detail').classList.remove('hide')")
                    assert page.locator('#d-gpus .gpu-table').is_visible()
                    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                    assert page.locator('#theme-toggle').inner_text() == ''
                    # data-model also identifies rows/actions/particles. Only badges
                    # have badge backgrounds; comparing all data-model nodes is invalid.
                    styles = page.locator('.model-badge[data-model]').evaluate_all('''badges =>
                      badges.map(e => ({model:e.dataset.model, color:getComputedStyle(e).color,
                        background:getComputedStyle(e).backgroundColor,
                        border:getComputedStyle(e).borderTopColor}))''')
                    assert len(styles) >= 2
                    by_model = {}
                    for style in styles:
                        model = style.pop('model')
                        assert style == by_model.setdefault(model, style)
                    assert not errors
                    context.close()
        finally:
            browser.close()
