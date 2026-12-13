import importlib.util
import json
from pathlib import Path
import shutil
import subprocess

import pytest

from dashboard_page import DASHBOARD_HTML


def test_shared_device_rendering_and_gpu_links(tmp_path):
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js is not installed')
    script = DASHBOARD_HTML.split('<script>')[-1].split('</script>')[0]
    inventory_helpers = script[script.index('function inventoryVerified('):script.index('function modelChip(')]
    helpers = inventory_helpers + script[script.index('const stateLabels='):script.index('async function refreshDevices()')]
    environment = r'''
const element={setAttribute:()=>{},addEventListener:()=>{}};
const document={createElement:()=>element,body:{append:()=>{}},addEventListener:()=>{}};
const window={addEventListener:()=>{}};
'''
    checks = r'''
const assert=require('node:assert/strict');
const esc=s=>String(s??'').replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('"','&quot;');
let rendered=''; const setHTML=(el,html)=>rendered=html;
const d={id:'worker/a b',name:'PC <one>',kind:'pc',site:'cafe',states:{gizmo_available:true,installer_ok:false,heartbeat_online:false,inference_ready:null,user_active:true},gpus:[{index:1,name:'GPU',outcomes:{samples:4,success_rate:75,window:'24h'}}],models:[]};
const card=deviceCard(d);
assert(card.includes('#device/worker%2Fa%20b'));
assert(card.includes('#gpu/worker%2Fa%20b/1'));
assert(card.includes('75%')&&card.includes('4 samples · 24h'));
assert(card.includes('PC &lt;one>'));
assert(card.includes('title="heartbeat online: no" aria-label="heartbeat online: no"'));
assert(card.includes('state-ico warn'));
assert(card.includes('state-ico bad'));
assert(card.includes('state-ico muted'));
assert.equal((card.match(/class="state-ico /g)||[]).length,5);
assert(successCell({}).includes('no data'));
assert(!successCell({}).includes('100%'));
renderDeviceGrid(null,[d,{...d,id:'offline',name:'offline'}]);
assert.equal((rendered.match(/class="card device-card"/g)||[]).length,2);
assert(rendered.includes('state-legend'));
assert.equal(deviceState(d),'user');
'''
    target = tmp_path / 'dashboard-check.cjs'
    target.write_text(environment + helpers + checks)
    subprocess.run([node, '--check'], input=script, text=True, check=True, capture_output=True)
    subprocess.run([node, str(target)], check=True, capture_output=True, text=True)


@pytest.mark.skipif(importlib.util.find_spec('playwright') is None, reason='Playwright not installed')
def test_dashboard_viewports_and_themes():
    from playwright.sync_api import sync_playwright
    from device_tests import inventory
    recon = Path('/home/hazemhagrass/fleet-tests-tab/logs/recon')
    if not recon.exists():
        pytest.skip('Local redacted recon is unavailable')
    data = {p.stem.removeprefix('gpu_'): json.loads(p.read_text()) for p in recon.glob('gpu_*.json')}
    data['devices'] = inventory(data['overview']['hosts'], data['nodes'], {})
    with sync_playwright() as p:
        browser = p.chromium.launch()
        try:
            for width, height in [(1440, 900), (390, 844)]:
                for theme in ('light', 'dark'):
                    context = browser.new_context(viewport={'width': width, 'height': height}, color_scheme=theme)
                    page = context.new_page()
                    errors = []
                    page.on('pageerror', lambda e: errors.append(str(e)))
                    def respond(route):
                        path = route.request.url.split('/gpu/')[-1].split('?')[0]
                        if path == 'dashboard':
                            route.fulfill(content_type='text/html', body=DASHBOARD_HTML)
                        elif path.startswith('devices/'):
                            d = data['devices']['devices'][0]
                            if path.endswith('/history'):
                                route.fulfill(json={'range': '1h', 'since': '2026-12-13T00:00:00Z', 'until': '2026-12-13T01:00:00Z',
                                    'bucket_s': 60, 'gpu_retention_s': 600, 'series': {k: {'unit': u, 'collected': k == 'requests',
                                        'points': [['2026-12-13T00:30:00Z', 3]] if k == 'requests' else []}
                                        for k, u in __import__('device_history').UNITS.items()}, 'recent_events': [], 'recent_errors': []})
                            else:
                                route.fulfill(json={**d, 'recent_events': [], 'recent_errors': []})
                        elif path in data:
                            route.fulfill(json=data[path])
                        else:
                            route.abort()
                    page.route('**/*', respond)
                    page.goto('http://dashboard.invalid/gpu/dashboard')
                    page.wait_for_function("location.hash==='#overview'")
                    assert page.locator('html').get_attribute('data-theme') == theme
                    for tab in ('overview', 'nodes', 'models', 'tests', 'events'):
                        page.locator('[data-tab='+tab+']').click()
                        page.wait_for_timeout(100)
                        assert page.evaluate('document.documentElement.scrollWidth <= window.innerWidth'), (theme, width, tab)
                        if tab in ('overview', 'nodes'):
                            panel = page.locator('#tab-'+tab)
                            assert panel.locator('#hlistwrap' if tab=='overview' else '#ntwrap').is_visible()
                            assert panel.locator('.state-legend').count() == 1
                            toggle = panel.locator('button.view-toggle').first
                            for mode in range(2):
                                toggle.click()
                                assert page.evaluate('document.documentElement.scrollWidth <= window.innerWidth'), (theme, width, tab, mode)
                                assert page.evaluate('localStorage.getItem("fleetView:' + tab + '")') in ('list', 'cards')
                            assert page.locator('#theme-toggle').inner_text() == ''
                            assert panel.locator('a[href^="#device/"]').count() > 0
                    page.locator('[data-tab=overview]').click()
                    page.wait_for_selector('#traffic-plot svg')
                    assert page.locator('#overview-charts').is_hidden()
                    assert page.locator('#hlistwrap').is_visible()
                    # Reusable progress view remains responsive in both themes.
                    page.evaluate("TestProgress.render({batch_id:'fixture',status:'finished',started:Date.now()/1000-2,finished:Date.now()/1000,rows:[{host:'vulcan',host_label:'Vulcan',device:'server:vulcan',model:'qwen3:0.6b-ctx64k',status:'ok',result:{ok:true}}]})")
                    assert page.locator('#t-modal').is_visible()
                    assert page.evaluate('document.documentElement.scrollWidth <= window.innerWidth')
                    page.locator('#t-modal-min').click()
                    assert page.locator('#t-pill').is_visible()
                    page.locator('#t-pill').click()
                    assert page.locator('#t-modal').is_visible()
                    page.locator('#t-modal-min').click()
                    page.locator('[data-tab=events]').click()
                    page.wait_for_function("document.querySelector('#evdevice').options.length > 1")
                    page.locator('#evdevice').select_option(data['devices']['devices'][0]['id'])
                    assert 'matching /' in page.locator('#evnote').inner_text()
                    for route in ('device', 'gpu'):
                        from urllib.parse import quote
                        d = data['devices']['devices'][0]
                        page.evaluate('location.hash = '+json.dumps('#'+route+'/'+quote(d['id'], safe='')+('/0' if route == 'gpu' else '')))
                        page.wait_for_selector('#d-charts .detail-chart')
                        assert page.locator('#device-detail').is_visible()
                        assert page.locator('#d-charts svg').count() == 1
                        assert 'Not collected' in page.locator('#d-charts').inner_text()
                        assert page.evaluate('document.documentElement.scrollWidth <= window.innerWidth'), (theme, width, route)
                        page.locator('#d-range').select_option('7d')
                        page.wait_for_selector('#d-charts .detail-chart')
                    page.locator('#theme-toggle').click()
                    other = 'dark' if theme == 'light' else 'light'
                    assert page.evaluate('localStorage.fleetTheme') == other
                    page.reload()
                    page.wait_for_function('document.documentElement.dataset.theme === '+json.dumps(other))
                    assert not errors
                    context.close()
        finally:
            browser.close()


def test_detail_charts_unknowns_units_and_escaping(tmp_path):
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js is not installed')
    script = DASHBOARD_HTML.split('<script>')[-1].split('</script>')[0]
    helpers = script[script.index('const detailMetrics='):script.index('async function detailHistory(')]
    checks = r'''
const assert=require('node:assert/strict');
const esc=s=>String(s??'').replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('"','&quot;');
const h={range:'7d',since:'2026-12-01T00:00:00Z',until:'2026-12-08T00:00:00Z'};
assert(detailChart('requests',{collected:false,unit:'count',points:[]},h).includes('Not collected'));
assert(detailChart('requests',{collected:true,unit:'count',points:[]},h).includes('No data in this time range'));
const chart=detailChart('vram_used_mb',{collected:true,unit:'MB',points:[['2026-12-07T00:00:00Z',0]]},h,'GPU 1');
assert(chart.includes('GPU 1 · VRAM used')&&chart.includes('MB · 7d'));
assert(chart.includes('<circle')&&!chart.includes('NaN'));
assert(chart.includes('class="chart-value">0<small> MB</small>'));
const event=detailEvents([{ts:1,kind:'error',why:'<script>bad</script>'}]);
assert(!event.includes('<script>')&&event.includes('&lt;script>'));
'''
    target = tmp_path / 'detail-check.cjs'
    target.write_text(helpers + checks)
    subprocess.run([node, str(target)], check=True, capture_output=True, text=True)


def test_overview_periods_and_event_identity(tmp_path):
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js is not installed')
    script = DASHBOARD_HTML.split('<script>')[-1].split('</script>')[0]
    helpers = script[script.index('function trafficWindow('):script.index('function renderTraffic(')]
    helpers += script[script.index('function overviewSamples('):script.index('function renderOverviewGpu(')]
    helpers += script[script.index('function eventIdentity('):script.index('function eventFilters(')]
    checks = r'''
const assert=require('node:assert/strict');
const DEV={devices:[{id:'server:a',host_label:'a',kind:'server'},{id:'pc:1',host_label:'pc',kind:'pc'}]};
const d={stats:{generated_at:100000,trend_30m_24h:{requests:[1,2,3,4],errors:[0,1,1,0],sheds:[0,0,0,0]}}};
const w=trafficWindow(d,1);
assert.deepEqual(w.rows.map(r=>r.requests),[3,4]);
assert.deepEqual(w.previous.map(r=>r.requests),[1,2]);
assert.equal(w.rows[0].t,100000000-3600000);
assert(periodDelta(w.rows,w.previous,'requests').includes('133.3%'));
assert.equal(periodDelta(w.rows,[],'requests'),'');
assert.equal(periodDelta([{requests:null}],[{requests:2}],'requests'),'');
assert.equal(trafficWindow(d,24).previous.length,0);
assert(eventMatches({host:'a'},'server:a',''));
assert(!eventMatches({host:'pc'},'pc:1',''));
assert(!eventMatches({host:'a'},'server:a','0'));
const e={host:'controller',why:JSON.stringify({selected:{device:'pc:2'},actual:{device:'pc:1',gpu:0}})};
assert(eventMatches(e,'pc:1','0'));
assert(!eventMatches(e,'pc:2','0'));
assert(!eventMatches(e,'pc:1','1'));
assert(eventMatches({device_id:'pc:1',gpu_index:0},'pc:1','0'));
assert.equal(eventIdentity({why:'null'}).device,null);
assert.deepEqual(overviewSamples({t:[1,2,3],c:[null,25]},'c',0,4,1),[[new Date(3).toISOString(),25]]);
assert.deepEqual(overviewSamples({t:[1],u:[0]},'u',0,4,1),[]);
assert.deepEqual(overviewSamples({t:[1],u:[0],measured:true},'u',0,4,1),[[new Date(1).toISOString(),0]]);
assert.deepEqual(overviewSamples({t:[1],v:[2]},'v',0,4,1024),[[new Date(1).toISOString(),2048]]);
'''
    target = tmp_path / 'overview-check.cjs'
    target.write_text(helpers + checks)
    subprocess.run([node, str(target)], check=True, capture_output=True, text=True)
