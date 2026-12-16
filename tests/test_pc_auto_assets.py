"""Cafe PCs never need a manual update: the site VM refreshes the Ollama Windows build (GitHub releases/latest, at
most every 6 h, persisted), self-heals the pinned python embed, publishes each asset's sha256 in /pc/node-version,
the PC agent treats an asset change like a bundle change (without loops), enroll.ps1 swaps folders safely, and
the panel sees agent_hash / ollama_version / asset_sha / up_to_date per PC. No network: urllib is mocked."""
import collections
import hashlib
import io
import json
import os
import sys
import time
import zipfile
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import fleet_nodeagent as na  # noqa: E402
import fleet_site  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OLL = fleet_site.OLLAMA_ASSET
PY = "python-embed.zip"
Usage = collections.namedtuple("Usage", "total used free")


def zbytes(exe="ollama.exe", payload=b"v1"):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(exe, payload)
        z.writestr("lib/readme.txt", b"x")
    return buf.getvalue()


def sha(b):
    return hashlib.sha256(b).hexdigest()


class Resp(io.BytesIO):
    def __init__(self, data):
        super().__init__(data)
        self.headers = {"Content-Length": str(len(data))}

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


class FakeNet:
    """GitHub releases/latest + download URLs. `digest=False` drops the published digest."""

    def __init__(self):
        self.files, self.calls, self.release, self.api_error = {}, [], None, None

    def publish(self, tag, data, digest=True):
        url = f"https://github.com/ollama/ollama/releases/download/{tag}/{OLL}"
        self.files[url] = data
        a = {"name": OLL, "browser_download_url": url, "size": len(data)}
        if digest is True:
            a["digest"] = "sha256:" + sha(data)
        elif digest:
            a["digest"] = digest
        self.release = {"tag_name": tag, "assets": [{"name": "other.zip", "browser_download_url": "https://x/y"}, a]}

    def urlopen(self, req, timeout=None):
        url = req.full_url if hasattr(req, "full_url") else req
        self.calls.append(url)
        if url == fleet_site.Site.OLLAMA_RELEASE_API:
            if self.api_error:
                raise OSError(self.api_error)
            return Resp(json.dumps(self.release).encode())
        if url in self.files:
            return Resp(self.files[url])
        raise OSError("no route: " + url)


def make(tmp_path, net, assets=None):
    s = fleet_site.Site(str(tmp_path / "site"), cache_dir="")
    s.ASSETS = assets if assets is not None else {OLL: fleet_site.OLLAMA_LATEST_URL}
    s.needed_models = lambda: []
    s._retry = lambda f, tries=3, wait=5.0: f()       # no sleeps in tests
    return s


def run(s, net, free=100 * 1024 ** 3):
    with mock.patch("urllib.request.urlopen", net.urlopen), mock.patch("shutil.disk_usage", lambda p: Usage(free * 2, 0, free)):
        s.provision_once()


def age_check(s, seconds):
    p = os.path.join(s.assets, ".asset-refresh.json")
    st = json.load(open(p))
    st[OLL]["checked_at"] -= seconds
    json.dump(st, open(p, "w"))


def read(p):
    return open(p, "rb").read()


# ------------------------------------------------------------------ VM: Ollama refresh
def test_first_download_records_sha_meta_and_node_version(tmp_path):
    net = FakeNet(); v1 = zbytes(payload=b"one"); net.publish("v0.9.1", v1)
    s = make(tmp_path, net)
    run(s, net)
    dest = os.path.join(s.assets, OLL)
    assert read(dest) == v1 and s.prov_status[OLL] == "ready"
    assert fleet_site._read_sha(dest + ".sha256") == sha(v1)
    meta = json.load(open(dest + ".meta.json"))
    assert meta["tag"] == "v0.9.1" and meta["sha256"] == sha(v1) and meta["fetched_at"] > 0
    assert not os.path.exists(dest + ".part") and not os.path.exists(dest + ".prev")
    assert s.node_version()["assets"] == {OLL: sha(v1)}


def test_refresh_only_after_six_hours_and_keeps_prev(tmp_path, monkeypatch):
    net = FakeNet(); v1, v2 = zbytes(payload=b"one"), zbytes(payload=b"two"); net.publish("v1", v1)
    s = make(tmp_path, net)
    run(s, net)
    net.publish("v2", v2); net.calls.clear()
    run(s, net)                                                   # right away: no GitHub call at all
    assert net.calls == [] and read(os.path.join(s.assets, OLL)) == v1
    monkeypatch.setenv("FLEET_ASSET_REFRESH_S", "60")             # never more often than 6 h, whatever is configured
    assert s.asset_refresh_s() == 21600
    age_check(s, 5 * 3600)
    run(s, net)
    assert net.calls == []
    s2 = make(tmp_path, net)                                      # controller restart: the timestamp is on disk
    run(s2, net)
    assert net.calls == []
    age_check(s, 3600 + 1)                                        # now 6 h + 1 s since the last check
    run(s2, net)
    dest = os.path.join(s.assets, OLL)
    assert read(dest) == v2 and read(dest + ".prev") == v1
    assert fleet_site._read_sha(dest + ".sha256") == sha(v2) and fleet_site._read_sha(dest + ".prev.sha256") == sha(v1)
    assert json.load(open(dest + ".meta.json"))["tag"] == "v2"
    assert s2.node_version()["assets"][OLL] == sha(v1)            # v2 is a canary candidate: everyone else stays on v1
    assert s2.rollout_view()[OLL]["state"] == "canary" and s2.rollout_view()[OLL]["candidate"]["sha"] == sha(v2)


def test_same_release_is_not_downloaded_again(tmp_path):
    net = FakeNet(); v1 = zbytes(); net.publish("v1", v1)
    s = make(tmp_path, net)
    run(s, net)
    age_check(s, 7 * 3600); net.calls.clear()
    run(s, net)
    assert net.calls == [fleet_site.Site.OLLAMA_RELEASE_API]      # digest matches: only the API was asked
    net.publish("v1", v1, digest=False)                           # no digest published: the tag decides
    age_check(s, 7 * 3600); net.calls.clear()
    run(s, net)
    assert net.calls == [fleet_site.Site.OLLAMA_RELEASE_API]


def test_failures_keep_the_current_asset(tmp_path):
    net = FakeNet(); v1 = zbytes(payload=b"one"); net.publish("v1", v1)
    s = make(tmp_path, net)
    run(s, net)
    dest = os.path.join(s.assets, OLL)
    cases = [
        ("bad digest", lambda: net.publish("v2", zbytes(payload=b"two"), digest="sha256:" + "0" * 64)),
        ("no ollama.exe", lambda: net.publish("v3", zbytes(exe="other.exe"))),
        ("not a zip", lambda: net.publish("v4", b"garbage-not-a-zip")),
        ("api down", lambda: setattr(net, "api_error", "github unreachable")),
    ]
    for name, prep in cases:
        prep()
        age_check(s, 7 * 3600)
        run(s, net)
        assert read(dest) == v1, name
        assert fleet_site._read_sha(dest + ".sha256") == sha(v1), name
        assert not os.path.exists(dest + ".part"), name
        assert s.prov_status[OLL].startswith("ready"), (name, s.prov_status[OLL])
    assert "github unreachable" in json.load(open(os.path.join(s.assets, ".asset-refresh.json")))[OLL]["error"]


def test_free_space_guard_skips_the_update(tmp_path):
    net = FakeNet(); v1 = zbytes(payload=b"one"); net.publish("v1", v1)
    s = make(tmp_path, net)
    run(s, net)
    net.publish("v2", zbytes(payload=b"two")); age_check(s, 7 * 3600)
    run(s, net, free=1024 ** 3)
    assert read(os.path.join(s.assets, OLL)) == v1 and "skipped" in s.prov_status[OLL]


def test_legacy_cached_ollama_without_sha_is_recorded(tmp_path):
    net = FakeNet(); old = zbytes(payload=b"legacy"); net.publish("v1", old)
    s = make(tmp_path, net)
    os.makedirs(s.assets, exist_ok=True)
    open(os.path.join(s.assets, OLL), "wb").write(old)
    # a state file says it was checked just now: the sha is still recorded so the PCs can compare
    json.dump({OLL: {"checked_at": time.time()}}, open(os.path.join(s.assets, ".asset-refresh.json"), "w"))
    run(s, net)
    assert net.calls == [] and s.node_version()["assets"] == {OLL: sha(old)}


# ------------------------------------------------------------------ VM: python embed pinned + self-heal
def test_python_embed_self_heals(tmp_path):
    good = zbytes(exe="python.exe", payload=b"py")
    net = FakeNet(); url = "https://www.python.org/ftp/python/3.12.8/python-3.12.8-embed-amd64.zip"; net.files[url] = good
    s = make(tmp_path, net, assets={PY: url})
    run(s, net)
    dest = os.path.join(s.assets, PY)
    assert read(dest) == good and fleet_site._read_sha(dest + ".sha256") == sha(good)
    net.calls.clear(); run(s, net)
    assert net.calls == []                                        # healthy: no network
    open(dest, "wb").write(b"corrupted")                          # fails its .sha256
    run(s, net)
    assert read(dest) == good and net.calls == [url]
    os.remove(dest); net.calls.clear()                            # missing
    run(s, net)
    assert read(dest) == good and net.calls == [url]
    open(dest, "wb").write(b"corrupted"); net.files[url] = b"still-bad"   # heal fails: what is there stays, status says so
    run(s, net)
    assert read(dest) == b"corrupted" and "kept" in s.prov_status[PY]
    assert s.node_version()["assets"] == {PY: sha(good)}


def test_zip_validation():
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, "a.zip")
        open(p, "wb").write(zbytes())
        assert fleet_site._zip_has(p, "ollama.exe") and fleet_site._zip_has(p, "OLLAMA.EXE")
        assert not fleet_site._zip_has(p, "python.exe")
        open(p, "wb").write(b"nope")
        assert not fleet_site._zip_has(p, "ollama.exe")
        open(p + ".sha256", "w").write("zz\n")
        assert fleet_site._read_sha(p + ".sha256") is None


def test_node_version_without_cached_assets_is_empty(tmp_path):
    s = make(tmp_path, FakeNet())
    nv = s.node_version()
    assert nv["assets"] == {} and nv["node"] and "enroll" in nv


# ------------------------------------------------------------------ PC agent: asset change detection
def agent(tmp_path, vm_assets=None, local=None):
    work = tmp_path / "work"
    (work / "node").mkdir(parents=True, exist_ok=True)
    a = na.Agent({"FLEET_SITE_URL": "http://vm:8097", "FLEET_NODE_DIR": str(work / "node"), "FLEET_FAKE_GPUS": "[]", "OLLAMA_URL": "http://o"})
    for name, value in (local or {}).items():
        d = work / na.ASSET_DIRS[name]
        d.mkdir(exist_ok=True)
        (d / ".asset-sha256").write_text(value + "\r\n")
    here = os.path.dirname(os.path.abspath(na.__file__))
    files = list(fleet_site.NODE_FILES)
    v = {"node": na.files_hash(here, files), "files": files, "enroll": "e1"}
    if vm_assets is not None:
        v["assets"] = vm_assets
    return a, v


def test_agent_detects_an_asset_change(tmp_path):
    A, B = "a" * 64, "b" * 64
    a, v = agent(tmp_path, {OLL: B, PY: A}, {OLL: A, PY: A})
    with mock.patch.object(na, "jget", lambda u, timeout=10: v):
        assert a.check_version() is True
        assert a.node_version["assets_changed"] == [OLL]
    a2, v2 = agent(tmp_path / "x", {OLL: A}, {OLL: A})
    with mock.patch.object(na, "jget", lambda u, timeout=10: v2):
        assert a2.check_version() is False


def test_agent_does_not_loop_without_vm_assets_or_local_record(tmp_path):
    A, B = "a" * 64, "b" * 64
    a, v = agent(tmp_path, None, {OLL: A})                        # older VM: no "assets" key
    with mock.patch.object(na, "jget", lambda u, timeout=10: v):
        assert a.check_version() is False
    a, v = agent(tmp_path / "x", {OLL: B}, {})                    # sha not recorded on this PC: unreadable, never a loop
    with mock.patch.object(na, "jget", lambda u, timeout=10: v):
        assert a.check_version() is False
    a, v = agent(tmp_path / "y", {OLL: "not-a-sha"}, {OLL: A})
    with mock.patch.object(na, "jget", lambda u, timeout=10: v):
        assert a.check_version() is False


def test_agent_does_not_reflag_an_asset_enroll_could_not_fetch(tmp_path):
    A, B = "a" * 64, "b" * 64
    a, v = agent(tmp_path, {OLL: B}, {OLL: A})
    a.busy_for_customer = lambda: False
    with mock.patch.object(na, "jget", lambda u, timeout=10: v):
        assert a.check_version() is True
        a.update_pending = True
        assert a.flag_update_when_idle(poll=0.01)
        a._note_asset_tries(*a._pending_assets)
        assert os.path.exists(os.path.join(a.work, "update.flag"))
        a2 = na.Agent(dict(a.cfg))                                # restarted agent, enroll kept the old binary
        assert a2.check_version() is False
        p = os.path.join(a.work, "asset-update.json")
        st = json.load(open(p)); st[OLL]["at"] -= 7 * 3600; json.dump(st, open(p, "w"))
        assert a2.check_version() is True                         # next 6-h window: tried again


def test_agent_status_reports_what_it_runs(tmp_path):
    A = "c" * 64
    a, v = agent(tmp_path, None, {PY: A})

    def jget(url, headers=None, timeout=8):
        if url.endswith("/api/version"):
            jget.n += 1
            return {"version": "0.13.5"}
        if url.endswith("/api/tags"):
            return {"models": []}
        if url.endswith("/api/ps"):
            return {"models": []}
        raise OSError(url)
    jget.n = 0
    with mock.patch.object(na, "jget", jget), mock.patch.object(na, "smi_gpus", lambda: []):
        st = a.status()
        a.status()
    here = os.path.dirname(os.path.abspath(na.__file__))
    assert st["agent_hash"] == na.files_hash(here, list(na.NODE_FILES)) == v["node"]
    assert st["ollama_version"] == "0.13.5" and jget.n == 1      # cached
    assert st["asset_sha"] == {PY: A}
    assert "token" not in json.dumps(st).lower()


def test_agent_and_site_list_the_same_node_files():
    assert list(na.NODE_FILES) == list(fleet_site.NODE_FILES)


# ------------------------------------------------------------------ panel: pc_list up_to_date
def test_pc_list_up_to_date(tmp_path):
    s = fleet_site.Site(str(tmp_path / "site"), cache_dir="")
    os.makedirs(s.assets, exist_ok=True)
    open(os.path.join(s.assets, OLL + ".sha256"), "w").write("d" * 64 + "\n")
    s.enroll({"hostname": "medianet2", "mac": "aa11", "gpus": [{"index": 0, "name": "RTX 3060", "memory_total_mb": 6144}]}, "127.0.0.1")
    s.fst._mutate(lambda d: d["nodes"]["medianet2"].update(status="approved"))
    s.eligibility = lambda n: (True, None, None)
    node = s.node_version()["node"]
    base = {"models": [], "gpus": [], "version": "node-2", "ollama_ok": True, "token": "secret-x"}
    s.sync("medianet2", {**base, "agent_hash": node, "ollama_version": "0.13.5", "asset_sha": {OLL: "d" * 64, "evil": "e" * 64}})
    row = s.pc_list()[0]
    assert row["up_to_date"] is True and row["ollama_version"] == "0.13.5" and row["asset_sha"] == {OLL: "d" * 64}
    assert row["agent_hash"] == node
    extra = s._node_extra("medianet2")
    assert {"agent_hash", "ollama_version", "asset_sha", "up_to_date"} <= set(extra) and "secret-x" not in json.dumps(extra)
    s.sync("medianet2", {**base, "agent_hash": node, "asset_sha": {OLL: "f" * 64}})
    assert s.pc_list()[0]["up_to_date"] is False                 # old Ollama build
    s.sync("medianet2", {**base, "agent_hash": "0" * 64, "asset_sha": {OLL: "d" * 64}})
    assert s.pc_list()[0]["up_to_date"] is False                 # old agent code
    s.sync("medianet2", {**base, "agent_hash": node})
    assert s.pc_list()[0]["up_to_date"] is False                 # asset sha unknown on the PC
    s.sync("medianet2", dict(base))                               # an older agent reports nothing: unknown, not "outdated"
    row = s.pc_list()[0]
    assert row["up_to_date"] is None and row["agent_hash"] is None and row["asset_sha"] == {}
    s.pcs["medianet2"]["ts"] = 0
    s.pcs["medianet2"].update(agent_hash=node, asset_sha={OLL: "d" * 64})
    assert s.pc_list()[0]["up_to_date"] is None


# ------------------------------------------------------------------ enroll.ps1 (static)
def test_enroll_script_compares_sha_and_swaps_folders():
    ps = open(os.path.join(ROOT, "fleet-pkg", "windows", "enroll.ps1"), encoding="utf-8").read()
    fn = ps[ps.index("function Update-Asset"):ps.index("Update-Asset 'python-embed.zip'")]
    assert '"$Site/pc/node-version"' in ps and "$SiteAssets[$_.Name]" in ps
    assert "'.asset-sha256'" in fn and "($want -eq $mine)" in fn                       # sha-compare branch
    assert "Get-FileHash -Algorithm SHA256" in fn and "($got -ne $want)" in fn          # download checked against the VM
    assert '$tmp = Join-Path $Work "$dir.new"' in fn and "-DestinationPath $tmp" in fn  # unpack to a temp folder
    assert "Test-Path -LiteralPath (Join-Path $tmp $exe)" in fn                        # exe verified before the swap
    i_old, i_new = fn.index("Rename-Item -LiteralPath $dest -NewName $old"), fn.index("Rename-Item -LiteralPath $tmp -NewName $dir")
    assert i_old < i_new and "previous folder restored" in fn                          # swap, with rollback
    assert "current one kept" in fn
    assert "Update-Asset 'ollama-windows-amd64.zip' 'ollama' 'ollama.exe'" in ps
    assert "Global\\OpenJevNodeEnroll" in ps                                          # single instance kept
    # the old "only when missing" lines are gone
    assert "if (-not (Test-Path \"$Work\\ollama\\ollama.exe\")) { if (Fetch" not in ps


# ------------------------------------------------------------------ canary rollout of asset builds
def canary_site(tmp_path, pcs=(("medianet1", 8192), ("medianet2", 6144), ("medianet3", 6144))):
    """v1 stable, v2 installed as candidate; three approved PCs on v1 with current agents."""
    net = FakeNet(); v1, v2 = zbytes(payload=b"one"), zbytes(payload=b"two"); net.publish("v1", v1)
    s = make(tmp_path, net)
    run(s, net)
    s.eligibility = lambda n: (True, None, None)
    node = s.node_version()["node"]
    for i, (name, mb) in enumerate(pcs):
        s.enroll({"hostname": name, "mac": f"aa{i:02d}", "gpus": [{"index": 0, "name": "RTX", "memory_total_mb": mb}]}, "127.0.0.1")
        s.fst._mutate(lambda d, name=name: d["nodes"][name].update(status="approved"))
        sync(s, name, node, sha(v1), mb)
    net.publish("v2", v2); age_check(s, 7 * 3600)
    run(s, net)
    return s, net, node, v1, v2


def sync(s, name, node, oll_sha, mb=6144, ok=True, models=True, ver="0.13.5"):
    s.sync(name, {"models": [{"name": "qwen3:4b", "size": 2_600_000_000}] if models else [], "model_inventory_source": "own_ollama",
                  "model_inventory_status": "verified" if ok else "unavailable", "model_inventory_at": time.time(), "model_inventory_age_s": 0.1,
                  "gpus": [{"index": 0, "name": "RTX", "memory_total_mb": mb}], "version": "node-2", "ollama_ok": ok,
                  "agent_hash": node, "ollama_version": ver if ok else None, "asset_sha": {OLL: oll_sha}})


def test_canary_gets_the_candidate_and_everyone_else_stable(tmp_path):
    s, net, node, v1, v2 = canary_site(tmp_path)
    rv = s.rollout_view()[OLL]
    assert rv["state"] == "canary" and rv["canary"] == "medianet2"     # smallest VRAM class, then name
    assert rv["stable"]["sha"] == sha(v1) and rv["candidate"] == {**rv["candidate"], "sha": sha(v2), "tag": "v2"}
    assert s.node_version("medianet2")["assets"][OLL] == sha(v2)
    assert s.node_version("MEDIANET 2")["assets"][OLL] == sha(v2)       # same name matching as the site uses
    assert s.node_version("medianet3")["assets"][OLL] == sha(v1)
    assert s.node_version()["assets"][OLL] == sha(v1)                   # no ?pc (older agent / enroll): stable
    s.meta.setdefault("settings", {})["asset_canary"] = "medianet1"     # fixed canary wins
    s.rollout_tick()
    assert s.node_version("medianet1")["assets"][OLL] == sha(v2) and s.node_version("medianet2")["assets"][OLL] == sha(v1)
    # up_to_date follows what each PC is offered
    assert {r["name"]: r["up_to_date"] for r in s.pc_list()} == {"medianet1": False, "medianet2": True, "medianet3": True}


def test_files_are_served_by_sha(tmp_path):
    s, net, node, v1, v2 = canary_site(tmp_path)
    assert read(s.asset_file(OLL, sha(v2))) == v2
    assert read(s.asset_file(OLL, sha(v1))) == v1                       # the stable build stays available (.prev)
    assert read(s.asset_file(OLL)) == v1                                # no sha: the stable build
    assert s.asset_file(OLL, "0" * 64) is None and s.asset_file(OLL, "../etc") is None
    # over HTTP, as enroll.ps1 asks
    import threading
    import urllib.request
    from http.server import ThreadingHTTPServer
    srv = ThreadingHTTPServer(("127.0.0.1", 0), fleet_site.make_lan_handler(s))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        assert urllib.request.urlopen(f"{base}/pc/assets/{OLL}?sha={sha(v2)}", timeout=5).read() == v2
        assert urllib.request.urlopen(f"{base}/pc/assets/{OLL}?sha={sha(v1)}", timeout=5).read() == v1
        assert urllib.request.urlopen(f"{base}/pc/assets/{OLL}", timeout=5).read() == v1
        try:
            urllib.request.urlopen(f"{base}/pc/assets/{OLL}?sha={'0' * 64}", timeout=5)
            raise AssertionError("unknown sha served")
        except urllib.error.HTTPError as e:
            assert e.code == 404
        nv = json.loads(urllib.request.urlopen(f"{base}/pc/node-version?pc=medianet2", timeout=5).read())
        assert nv["assets"][OLL] == sha(v2)
        nv = json.loads(urllib.request.urlopen(f"{base}/pc/node-version", timeout=5).read())
        assert nv["assets"][OLL] == sha(v1)
    finally:
        srv.shutdown()


def test_promotion_after_30_min_healthy(tmp_path):
    s, net, node, v1, v2 = canary_site(tmp_path)
    t0 = time.time()
    sync(s, "medianet2", node, sha(v2))
    s.rollout_tick(t0)
    s.rollout_tick(t0 + 29 * 60)
    assert s.rollout_view()[OLL]["state"] == "canary" and s.node_version("medianet3")["assets"][OLL] == sha(v1)
    s2 = make(tmp_path, net)                                            # timestamps persist across a restart
    s2.pcs = s.pcs; s2.eligibility = s.eligibility
    s2.rollout_tick(t0 + 30 * 60 + 1)
    rv = s2.rollout_view()[OLL]
    assert rv["state"] == "promoted" and rv["stable"]["sha"] == sha(v2) and rv["candidate"] is None
    assert s2.node_version("medianet3")["assets"][OLL] == sha(v2) and s2.node_version()["assets"][OLL] == sha(v2)
    assert read(s2.asset_file(OLL)) == v2 and read(s2.asset_file(OLL, sha(v1))) == v1    # v1 kept as the rollback copy


def test_healthy_hold_restarts_when_the_canary_drops_out(tmp_path):
    s, net, node, v1, v2 = canary_site(tmp_path)
    t0 = time.time()
    sync(s, "medianet2", node, sha(v2))
    s.rollout_tick(t0)
    sync(s, "medianet2", node, sha(v2), models=False)                  # no model listed: not healthy, timer resets
    s.rollout_tick(t0 + 20 * 60)
    sync(s, "medianet2", node, sha(v2))
    s.rollout_tick(t0 + 31 * 60)
    assert s.rollout_view()[OLL]["state"] == "canary"


def test_rejection_after_30_min_unhealthy(tmp_path):
    s, net, node, v1, v2 = canary_site(tmp_path)
    t0 = time.time()
    sync(s, "medianet2", node, sha(v2), ok=False)
    s.rollout_tick(t0)
    s.rollout_tick(t0 + 31 * 60)
    rv = s.rollout_view()[OLL]
    assert rv["state"] == "rejected" and rv["stable"]["sha"] == sha(v1) and rv["bad"][0]["sha"] == sha(v2)
    assert s.node_version("medianet2")["assets"][OLL] == sha(v1)        # the canary goes back to stable too
    assert read(os.path.join(s.assets, OLL)) == v1 and read(s.asset_file(OLL)) == v1
    age_check(s, 7 * 3600); net.calls.clear()
    run(s, net)                                                         # GitHub still says v2: never offered again
    assert net.calls == [fleet_site.Site.OLLAMA_RELEASE_API] and "rejected" in s.prov_status[OLL]
    assert s.rollout_view()[OLL]["state"] == "rejected"


def test_no_canary_online_means_no_promotion(tmp_path):
    s, net, node, v1, v2 = canary_site(tmp_path)
    for p in s.pcs.values():
        p["ts"] = 0                                                     # every PC offline
    t0 = time.time()
    for h in range(0, 26):
        s.rollout_tick(t0 + h * 3600)
    rv = s.rollout_view()[OLL]
    assert rv["state"] == "canary" and rv["stable"]["sha"] == sha(v1)
    assert s.node_version("medianet3")["assets"][OLL] == sha(v1)
    assert s.rollout_view(time.time() + 25 * 3600)[OLL]["no_canary_24h"] is True
    assert s.rollout_view()[OLL]["no_canary_24h"] is False


def test_rollout_reaches_the_hub_site_row(tmp_path):
    s, net, node, v1, v2 = canary_site(tmp_path)
    frame = s.state_frame()
    assert frame["asset_rollout"][OLL]["state"] == "canary" and frame["asset_rollout"][OLL]["canary"] == "medianet2"
    import fleet_node as fnode
    st = fnode.FleetState(str(tmp_path / "hub"))
    st._mutate(lambda d: d["nodes"].update({"site-a": {"status": "approved", "role": "site-hub", "token": "t"}}))
    st.heartbeat("site-a", {"version": "v1", "stats": {"asset_rollout": frame["asset_rollout"]}})
    row = [r for r in st.sites_public() if r["name"] == "site-a"][0]
    assert row["asset_rollout"][OLL]["candidate"]["sha"] == sha(v2)


def test_agent_and_enroll_pass_the_pc_name():
    src = open(os.path.join(ROOT, "fleet_nodeagent.py")).read()
    assert '"/pc/node-version" + q' in src and '"?pc=" + urllib.parse.quote' in src
    ps = open(os.path.join(ROOT, "fleet-pkg", "windows", "enroll.ps1"), encoding="utf-8").read()
    assert "'?pc=' + [Uri]::EscapeDataString([string]$r.name)" in ps
    assert "'?sha=' + $sha" in ps and "Fetch $name $zip $want" in ps


def test_agent_asks_with_its_name(tmp_path):
    a, v = agent(tmp_path, {OLL: "b" * 64}, {OLL: "a" * 64})
    a.name = "medianet 2"
    seen = []
    with mock.patch.object(na, "jget", lambda u, timeout=10: seen.append(u) or v):
        a.check_version()
    assert seen == ["http://vm:8097/pc/node-version?pc=medianet%202"]


def test_python_url_bump_is_rolled_out_by_canary(tmp_path):
    old, new = zbytes(exe="python.exe", payload=b"py1"), zbytes(exe="python.exe", payload=b"py2")
    net = FakeNet(); u1, u2 = "https://www.python.org/ftp/a.zip", "https://www.python.org/ftp/b.zip"
    net.files.update({u1: old, u2: new})
    s = make(tmp_path, net, assets={PY: u1})
    run(s, net)
    s.ASSETS = {PY: u2}
    run(s, net)
    rv = s.rollout_view()[PY]
    assert rv["state"] == "canary" and rv["stable"]["sha"] == sha(old) and rv["candidate"]["sha"] == sha(new)
    assert s.node_version()["assets"][PY] == sha(old) and read(s.asset_file(PY)) == old


# ------------------------------------------------------------------ NAS profile stores (ported from the cafe's enroll-nas.ps1)
def test_enroll_selects_the_nas_profile_store():
    ps = open(os.path.join(ROOT, "fleet-pkg", "windows", "enroll.ps1"), encoding="utf-8").read()
    fn = ps[ps.index("function Select-ModelsPath"):ps.index("function Mount-Nas")]
    assert "'Z:\\ollama\\profiles\\pc-' + $pcName" in fn and "$r.name" in fn                 # per-PC override first
    # a pc- folder marked .retire (returning to its group) is skipped before its manifests are looked at
    assert "(Join-Path $own '.retire')" in fn and fn.index("(Join-Path $own '.retire')") < fn.index("(Join-Path $own 'manifests')")
    assert "elseif (Test-Path -LiteralPath (Join-Path $own 'manifests'))" in fn
    assert "--query-gpu=memory.total" in fn and "($vram -le 4500) { $prof = '1660' }" in fn and "$prof = '3070'" in fn
    assert "'Z:\\ollama\\profiles\\' + $prof" in fn and "(Join-Path $pp 'manifests')" in fn
    assert '"nas profile={0} vram_mb={1} path={2}"' in fn and '"nas profile missing {0}, fallback Z:\\ollama"' in fn
    assert "'nas profile select failed: '" in fn and "return 'Z:\\ollama'" in fn                     # fallback
    assert "Get-Command 'nvidia-smi.exe'" in ps                                               # smi found off the fixed paths
    assert "$ModelsPath = Select-ModelsPath" in ps
    # supervisor: NAS retried every 60 s, switch only when no request is in flight, verified, rolled back on failure
    sup = ps[ps.index("$cycle = 0; $nasRetryAt"):]
    assert "AddSeconds(60)" in sup and "Get-NetTCPConnection -LocalPort 11434 -State Established" in sup
    assert "http://127.0.0.1:11435/api/tags" in sup and "Set-Content -LiteralPath $envFile -Value $envBak" in sup
    assert "($cycle % 20 -eq 0)" in sup and "nas lost" in sup
    assert "$script:" not in ps                                                               # runs through Invoke-Expression too
    # not ported: static API key, extra firewall addresses, unconditional NAS agent download
    assert "FLEET_API_KEY" not in ps and "FleetApiKey" not in ps
    assert "fleet_nodeagent-nas.py" not in ps and "192.168.1.93" not in ps
    assert "-RemoteAddress $vmHost" in ps and "$AgentAsset -notlike '__*'" in ps
    assert "$env:OLLAMA_KEEP_ALIVE = '10m'" in ps


def test_pc_list_exposes_models_path(tmp_path):
    s = fleet_site.Site(str(tmp_path / "site"), cache_dir="")
    s.enroll({"hostname": "medianet4", "mac": "aa44", "gpus": [{"index": 0, "name": "GTX 1660", "memory_total_mb": 6144}]}, "127.0.0.1")
    s.fst._mutate(lambda d: d["nodes"]["medianet4"].update(status="approved"))
    s.eligibility = lambda n: (True, None, None)
    s.sync("medianet4", {"models": [], "gpus": [], "ollama_ok": True, "models_path": "Z:\\ollama\\profiles\\1660<script>"})
    row = s.pc_list()[0]
    assert row["models_path"] == "Z:\\ollama\\profiles\\1660script"
    assert s._node_extra("medianet4")["models_path"] == row["models_path"]
    s.sync("medianet4", {"models": [], "gpus": [], "ollama_ok": True})
    assert s.pc_list()[0]["models_path"] is None


def test_agent_reports_models_path(tmp_path):
    a = na.Agent({"FLEET_SITE_URL": "http://vm:8097", "FLEET_NODE_DIR": str(tmp_path), "OLLAMA_MODELS": "Z:\\ollama\\profiles\\3070",
                  "FLEET_NAS_MODELS": "Z:\\ollama\\profiles\\3070", "FLEET_WORK_ROOT": str(tmp_path)})
    assert a.build_fields(alive=False)["models_path"] == "Z:\\ollama\\profiles\\3070"
