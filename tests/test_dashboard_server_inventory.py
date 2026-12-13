"""Home-server inventory must not be shown or offered as confirmed unless verified and recent."""
import json
import shutil
import subprocess

import pytest

from dashboard_page import DASHBOARD_HTML


def test_server_inventory_is_only_confirmed_when_verified_and_recent():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is required to execute the dashboard JavaScript")
    line = DASHBOARD_HTML.split("function inventoryVerified(d)", 1)[1].split("\n", 2)
    script = "let now=1000;const performance={now:()=>now};\nfunction inventoryVerified(d)" + line[0] + "\nfunction " + line[1].split("function ", 1)[1] + r"""
const base = {kind:'server',models_collected:true,models:[{name:'m'}],model_inventory_status:'verified',model_inventory_age_s:10,_receivedAt:1000};
const out = {
  fresh: inventoryVerified(base),
  stale: inventoryVerified({...base, model_inventory_age_s:200}),
  aged_in_page: (now = 1000 + 175000, inventoryVerified(base)),
  unverified: inventoryVerified({...base, model_inventory_status:'unverified'}),
  offline: inventoryVerified({...base, models_collected:false, models:[], model_inventory_status:'offline'}),
  no_age: inventoryVerified({...base, model_inventory_age_s:null}),
  pc_still_40s: (now = 1000, inventoryVerified({...base, kind:'pc', model_inventory_age_s:50})),
  label_offline: inventoryLabel({model_inventory_status:'offline'}),
  label_not_collected: inventoryLabel({model_inventory_status:'not_collected'}),
};
console.log(JSON.stringify(out));
"""
    result = subprocess.run([node, "-e", script], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {
        "fresh": True, "stale": False, "aged_in_page": False, "unverified": False, "offline": False, "no_age": False,
        "pc_still_40s": False, "label_offline": "Inventory offline", "label_not_collected": "Inventory not collected"}
