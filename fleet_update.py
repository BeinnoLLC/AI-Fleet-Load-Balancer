"""Release bundles: build (hub side), check / verify / swap / health-check / rollback (node side).

Layout on a controller/node:
  <APP_ROOT>/releases/<version>/   unpacked bundles (kept: current, previous, 1 more)
  <APP_ROOT>/current -> releases/<version>     atomic symlink swap
  <APP_ROOT>/previous -> releases/<version>    what rollback restores
  <DATA_DIR>/state.json            last_update, bad_versions
A release is accepted only if: the manifest's Ed25519 signature verifies against the root key
pinned at join time, the downloaded bundle's size and sha256 match the signed manifest, and the
zip contains no path escaping the release directory.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import time
import zipfile

import fleet_client as fc
import fleet_platform as fp
import fleet_sign as fs

CHANNELS = {
    "site-controller": [
        "fleet_sign.py", "fleet_platform.py", "fleet_client.py", "fleet_update.py", "fleetctl.py", "VERSION",
        "fleet_node.py", "fleet_remote.py", "fleet_site.py", "fleet_site_pcmodels.py", "fleet_site_pcactivity.py", "fleet_siteapi.py", "fleet_access.py", "fleet_gizmo.py", "fleet_models.py", "fleet_tunnel.py", "fleet_ws.py",
        "fleet_nodeagent.py", "fleet_vramfit.py", "fleet_diagnostic.py", "fleet_idle.py", "user_gpu.py", "postinstall.py",
        "fleet-pkg/windows/enroll.ps1", "fleet-pkg/windows/enroll-gizmo.ps1", "fleet-pkg/phase2/openjev-fleet-site.service", "fleet-pkg/phase2/SWARM-TAB.md",
        "fleet-pkg/phase1/openjev-fleet-update.timer",
    ],
    # sonic (push host, user units): the GPU reporter + the LAN proxy its routing goes through, plus the updater itself
    "home-sonic": [
        "fleet_sign.py", "fleet_platform.py", "fleet_client.py", "fleet_remote.py", "fleet_gizmo.py", "fleet_update.py", "fleet_homeupdate.py", "VERSION",
        "fleet-agent.py", "user_gpu.py", "fleet/ollama-proxy.py",
    ],
    # vulcan (.12) runs from its git checkout: the bundle carries a git bundle of main (repo.bundle, added by the
    # publisher) and the updater fast-forwards the checkout to the signed commit. No source files listed here.
    "home-vulcan": ["VERSION"],
}
HOME_PREFIX = "home-"
KEEP_RELEASES = 3


def base_version(src_dir: str) -> str:
    try:
        with open(os.path.join(src_dir, "VERSION"), encoding="utf-8") as fh:
            return fh.read().strip() or "0.0.0"
    except OSError:
        return "0.0.0"


def build_bundle(src_dir: str, channel: str, out_zip: str, build: int | None = None, files: list | None = None,
                 extra: dict | None = None, meta: dict | None = None) -> dict:
    """Zip the channel's files + RELEASE.json. Returns the manifest body (unsigned).
    extra: {name_in_zip: path} added as-is (e.g. repo.bundle); meta: extra RELEASE.json keys (e.g. commit).
    RELEASE.json sits inside the zip, so its keys are covered by the signed sha256."""
    build = int(build or time.time())
    version = f"{base_version(src_dir)}-{time.strftime('%Y%m%d%H%M%S', time.gmtime(build))}"
    names = files or CHANNELS[channel]
    os.makedirs(os.path.dirname(out_zip) or ".", exist_ok=True)
    with zipfile.ZipFile(out_zip, "w", zipfile.ZIP_DEFLATED) as z:
        for n in names:
            z.write(os.path.join(src_dir, n), n)
        for n, path in (extra or {}).items():
            z.write(path, n)
        z.writestr("RELEASE.json", json.dumps({**(meta or {}), "version": version, "build": build, "channel": channel}))
    h = hashlib.sha256()
    with open(out_zip, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return {"channel": channel, "version": version, "build": build, "sha256": h.hexdigest(), "size": os.path.getsize(out_zip)}


def manifest_message(m: dict) -> bytes:
    return fs.canonical({k: m.get(k) for k in ("channel", "version", "build", "sha256", "size")})


def sign_manifest(m: dict, seed_hex: str) -> dict:
    return {**m, "sig": fs.sign(seed_hex, manifest_message(m))}


def verify_manifest(m: dict, pubkey: str, channel: str | None = None) -> bool:
    if not pubkey or not isinstance(m, dict) or not m.get("sig"):
        return False
    if channel and m.get("channel") != channel:
        return False
    return fs.verify(pubkey, manifest_message(m), m["sig"])


def safe_extract(zip_path: str, dest: str) -> None:
    root = os.path.realpath(dest)
    with zipfile.ZipFile(zip_path) as z:
        for info in z.infolist():
            target = os.path.realpath(os.path.join(dest, info.filename))
            if not (target == root or target.startswith(root + os.sep)):
                raise ValueError(f"unsafe path in bundle: {info.filename}")
        z.extractall(dest)


def _paths():
    return (os.path.join(fp.APP_ROOT, "releases"), os.path.join(fp.APP_ROOT, "current"), os.path.join(fp.APP_ROOT, "previous"))


def swap_link(link: str, target: str) -> None:
    tmp = link + ".new"
    try:
        os.remove(tmp)
    except FileNotFoundError:
        pass
    os.symlink(target, tmp)
    os.replace(tmp, link)  # atomic: readers see old or new, never neither


def link_target(link: str) -> str | None:
    try:
        return os.path.basename(os.path.realpath(link)) if os.path.islink(link) else None
    except OSError:
        return None


def install_bundle(zip_path: str, manifest: dict) -> str:
    """Unpack into releases/<version> (atomic rename) and return the directory."""
    rel, _, _ = _paths()
    os.makedirs(rel, exist_ok=True)
    final = os.path.join(rel, manifest["version"])
    part = final + ".partial"
    shutil.rmtree(part, ignore_errors=True)
    safe_extract(zip_path, part)
    if os.path.isdir(final):
        shutil.rmtree(final)
    os.rename(part, final)
    return final


def prune(keep: int = KEEP_RELEASES) -> None:
    rel, cur, prev = _paths()
    keepset = {link_target(cur), link_target(prev)}
    try:
        dirs = sorted((d for d in os.listdir(rel) if not d.endswith(".partial")), key=lambda d: os.path.getmtime(os.path.join(rel, d)), reverse=True)
    except OSError:
        return
    for d in dirs[keep:]:
        if d not in keepset:
            shutil.rmtree(os.path.join(rel, d), ignore_errors=True)


def site_expected() -> bool:
    """True when this machine is meant to run the site service (unit enabled), even if it is crashed right now."""
    if os.name != "posix":
        return False
    try:
        import subprocess
        return subprocess.run(["systemctl", "is-enabled", "--quiet", f"{fp.SERVICE_PREFIX}site"], capture_output=True, timeout=10).returncode == 0
    except Exception:
        return False


def default_restart() -> None:
    fp.service_restart("heartbeat")
    # enabled, not just active: a site service that crashed on a bad release must come back after the rollback
    if fp.service_active("site") or site_expected():
        fp.service_restart("site")


def run_postinstall() -> None:
    """New release may ship a root-run hook (installs the site service unit). Failure never blocks the update."""
    p = os.path.join(fp.APP_ROOT, "current", "postinstall.py")
    if os.path.exists(p) and not os.environ.get("FLEET_NO_POSTINSTALL"):
        try:
            import subprocess
            subprocess.run([sys.executable, p], timeout=120, check=False)
        except Exception as e:
            fc.log(f"postinstall failed: {e}")


def ensure_site_unit(sandboxed: bool = False) -> bool:
    """Self-heal: the first update that ships postinstall.py is swapped in by the OLD updater, which never runs it.
    Root only. Runs postinstall when the site unit is missing or differs from the one in the current release."""
    try:
        if os.name != "posix" or os.geteuid() != 0 or not os.path.exists("/run/systemd/system"):
            return False
        cur = os.path.join(fp.APP_ROOT, "current")
        src = os.path.join(cur, "fleet-pkg", "phase2", "openjev-fleet-site.service")
        dst = "/etc/systemd/system/openjev-fleet-site.service"
        if not os.path.exists(src) or not os.path.exists(os.path.join(cur, "postinstall.py")):
            return False
        want = fp.site_dropin_text()
        have = open(fp.SITE_DROPIN).read() if os.path.exists(fp.SITE_DROPIN) else None
        stale = not os.path.exists(dst) or open(dst).read() != open(src).read() or want != have
        if stale:
            fc.log("site unit missing or stale: running postinstall")
            if sandboxed:   # the heartbeat unit cannot write /etc/systemd: run it as a transient root unit
                import subprocess
                subprocess.run(["systemd-run", "--collect", "--no-block", "--quiet", f"--unit=openjev-postinstall-{int(time.time())}", sys.executable, os.path.join(cur, "postinstall.py")],
                               capture_output=True, timeout=20)
            else:
                run_postinstall()
        return stale
    except Exception as e:
        fc.log(f"ensure_site_unit failed: {e}")
        return False


def default_health(since: float, timeout: float = 120.0) -> bool:
    """New release is healthy when its heartbeat service reports ok after the swap."""
    hb = os.path.join(fp.DATA_DIR, "heartbeat.json")
    end = time.time() + timeout
    while time.time() < end:
        try:
            with open(hb, encoding="utf-8") as fh:
                d = json.load(fh)
            if d.get("ts", 0) > since and d.get("ok"):
                return site_health(end)
        except (OSError, ValueError):
            pass
        time.sleep(3)
    return False


def site_health(end: float, stable_s: float = 20.0, expected=None, active=None, sleep=time.sleep) -> bool:
    """Where the site service is enabled it must also stay up: active for `stable_s` in a row before `end`.
    2026-12-14: a release missing one module left the heartbeat fine and the site controller crash-looping,
    so the update was kept and every cafe PC dropped off the fleet. Not a site machine -> healthy."""
    expected = site_expected if expected is None else expected
    active = (lambda: fp.service_active("site")) if active is None else active
    if not expected():
        return True
    up_since = None
    while True:
        if active():
            up_since = up_since or time.time()
            if time.time() - up_since >= stable_s:
                return True
        else:
            up_since = None
        if time.time() >= max(end, (up_since or 0) + stable_s):
            return False
        sleep(2)


def rollback(reason: str = "manual", restart=default_restart) -> dict:
    _, cur, prev = _paths()
    p = link_target(prev)
    c = link_target(cur)
    if not p or p == c:
        return {"ok": False, "error": "no previous release to roll back to"}
    swap_link(cur, os.path.join("releases", p))
    st = fc.load_state()
    st["last_update"] = {"ts": time.time(), "result": "rolled_back", "from": c, "to": p, "reason": reason}
    fc.save_state(st)
    restart()
    fc.log(f"rolled back {c} -> {p} ({reason})")
    return {"ok": True, "from": c, "to": p}


def update(cfg: dict, force: bool = False, version: str | None = None, restart=default_restart, health=default_health,
           dry_run: bool = False) -> dict:
    """One update pass; also records `last_check` (every attempt, incl. up-to-date and errors) in state.json."""
    if not dry_run and not os.environ.get("FLEET_NO_POSTINSTALL"):
        ensure_site_unit()
    res = _update(cfg, force, version, restart, health, dry_run)
    if not dry_run:
        try:
            st = fc.load_state()
            st["last_check"] = {"ts": time.time(), "result": res.get("result"), "error": res.get("error"), "version": fc.current_release().get("version")}
            fc.save_state(st)
        except Exception:
            pass
    return res


def _update(cfg: dict, force: bool = False, version: str | None = None, restart=default_restart, health=default_health,
            dry_run: bool = False) -> dict:
    """One update pass. Returns {'result': 'up-to-date'|'updated'|'rolled_back'|'error'|'available', ...}."""
    node = fc.load_node()
    if not node.get("token"):
        node = fc.ensure_joined(cfg)
    hub, tok, pub = fc.hub_url(cfg, node), node["token"], cfg.get("FLEET_ROOT_PUBKEY") or node.get("root_pubkey", "")
    if not pub:
        return {"result": "error", "error": "no pinned root public key"}
    channel = fc.current_release().get("channel") or cfg.get("FLEET_CHANNEL", "site-controller")
    path = f"/fleet/release/{channel}/{version}" if version else f"/fleet/release/latest?channel={channel}"
    code, m = fc.http_json("GET", hub + path, token=tok, cfg=cfg)
    if code != 200:
        return {"result": "error", "error": f"hub returned {code} for {path}"}
    if not verify_manifest(m, pub, channel):
        return {"result": "error", "error": "manifest signature INVALID - refusing"}
    st = fc.load_state()
    cur = fc.current_release()
    if m["version"] in st.get("bad_versions", []) and not force:
        return {"result": "up-to-date", "note": f"{m['version']} previously failed health check; skipped"}
    if not force and not version and int(m["build"]) <= int(cur.get("build") or 0):
        return {"result": "up-to-date", "version": cur.get("version")}
    if dry_run:
        return {"result": "available", "version": m["version"], "current": cur.get("version")}
    rel, curlink, prevlink = _paths()
    stage = os.path.join(fp.DATA_DIR, "staging")
    os.makedirs(stage, exist_ok=True)
    zpath = os.path.join(stage, f"{m['version']}.zip")
    try:
        sha, size = fc.http_download(f"{hub}/fleet/release/{channel}/{m['version']}/bundle", zpath, tok, cfg=cfg)
        if sha != m["sha256"] or size != int(m["size"]):
            return {"result": "error", "error": f"bundle checksum mismatch (got {sha[:12]} size {size})"}
        newdir = install_bundle(zpath, m)
    except Exception as e:
        return {"result": "error", "error": f"download/unpack failed: {e}"}
    finally:
        try:
            os.remove(zpath)
        except OSError:
            pass
    old = link_target(curlink)
    old_prev = link_target(prevlink)
    t0 = time.time()
    if old and old != m["version"]:
        swap_link(prevlink, os.path.join("releases", old))
    swap_link(curlink, os.path.join("releases", m["version"]))
    run_postinstall()
    restart()
    if health(t0):
        st = fc.load_state()
        st["last_update"] = {"ts": time.time(), "result": "updated", "from": old, "to": m["version"]}
        fc.save_state(st)
        prune()
        fc.log(f"updated {old} -> {m['version']}")
        return {"result": "updated", "from": old, "to": m["version"]}
    # failed: restore the old release, remember the bad version so we don't loop on it
    if old:
        swap_link(curlink, os.path.join("releases", old))
    if old_prev:
        swap_link(prevlink, os.path.join("releases", old_prev))
    restart()
    st = fc.load_state()
    st.setdefault("bad_versions", []).append(m["version"])
    st["last_update"] = {"ts": time.time(), "result": "rolled_back", "from": m["version"], "to": old, "reason": "health check failed"}
    fc.save_state(st)
    fc.log(f"health check failed after {m['version']}; rolled back to {old}")
    return {"result": "rolled_back", "bad": m["version"], "restored": old}


def main() -> int:
    cfg = fp.load_conf()
    res = update(cfg)
    print(json.dumps(res))
    return 0 if res["result"] in ("up-to-date", "updated", "available") else 1


if __name__ == "__main__":
    sys.exit(main())
