"""Exercise the real dashboard action after its menu snapshot becomes obsolete."""
import json
import shutil
import subprocess

import pytest

from dashboard_page import DASHBOARD_HTML


def test_open_menu_revalidates_inventory_before_request():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is required to execute the dashboard JavaScript")
    inventory = DASHBOARD_HTML.split("function inventoryVerified(d)", 1)[1].split("\n", 1)[0]
    action = DASHBOARD_HTML.split("async function runTestPair(", 1)[1].split(
        "\n// Reusable progress view", 1
    )[0]
    script = r"""
const assert = require('node:assert/strict');
let now = 1000, requests = [];
const performance = {now: () => now};
const elements = new Map();
const $ = key => {
  if (!elements.has(key)) elements.set(key, {value:'ping',textContent:'',append(){}});
  return elements.get(key);
};
let DEV = {devices:[]};
const TEST_PENDING = new Set(), TEST_RESULTS = new Map(), TEST_DEFERRED = new Map();
const testKey = (d,m) => JSON.stringify([d,m]);
function renderTests() {}
function mergeTestResult() {throw Error('unexpected deferred result');}
async function fetch(url, options) {
  requests.push(JSON.parse(options.body));
  return {ok:true,json:async()=>({ok:true})};
}
""" + "function inventoryVerified(d)" + inventory + "\nasync function runTestPair(" + action
    script += r"""
const fresh = () => ({id:'pc:one',kind:'pc',models_collected:true,
  models:[{name:'gemma3:1b'}],model_inventory_status:'verified',
  model_inventory_age_s:0,_receivedAt:now});
(async () => {
  for (const scenario of ['expired','removed-model','removed-device','unverified','negative-age']) {
    now=1000;
    const opened=fresh();
    DEV.devices=[structuredClone(opened)];
    if(scenario==='expired') now+=40000;
    if(scenario==='removed-model') DEV.devices[0].models=[];
    if(scenario==='removed-device') DEV.devices=[];
    if(scenario==='unverified') DEV.devices[0].model_inventory_status='unknown';
    if(scenario==='negative-age') DEV.devices[0].model_inventory_age_s=-1;
    requests=[];
    await runTestPair({d:opened,m:opened.models[0]});
    assert.equal(requests.length,0,scenario+' must not send a diagnostic');
    assert.match($('#t-single-status').textContent,/Inventory changed or expired/);
    assert.equal(TEST_PENDING.size,0);
  }
  for(const kind of ['pc','server']) {
    now=1000;
    const current=fresh();current.kind=kind;DEV.devices=[current];requests=[];
    await runTestPair({d:structuredClone(current),m:current.models[0]});
    assert.equal(requests.length,1,kind+' valid inventory should allow the action');
    assert.equal(requests[0].device,current.id);
    assert.equal(requests[0].model,'gemma3:1b');
    assert.equal(TEST_PENDING.size,0);
  }
  console.log(JSON.stringify({rejected:5,allowed:2}));
})().catch(error=>{console.error(error);process.exitCode=1;});
"""
    result = subprocess.run([node, "-e", script], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"rejected": 5, "allowed": 2}
