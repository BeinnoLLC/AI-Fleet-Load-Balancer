"""Release bundles: build (hub side), check / verify / swap / health-check / rollback (node side).

Layout on a controller/node:
  <APP_ROOT>/releases/<version>/   unpacked bundles (kept: current and previous only)
  <APP_ROOT>/current -> releases/<version>     atomic symlink swap
  <APP_ROOT>/previous -> releases/<version>    what rollback restores
  <DATA_DIR>/state.json            last_update, bad_versions
A release is accepted only if: the manifest's Ed25519 signature verifies against the root key
pinned at join time, the downloaded bundle's size and sha256 match the signed manifest, and the
zip contains no path escaping the release directory.

Where the release comes from (site.env FLEET_UPDATE_SOURCE, comma list tried in order, default "hub"):
  hub     GET <hub>/fleet/release/latest?channel=<ch> (join token; the VM reaches the hub through Cloudflare)
  github  the public GitHub releases of FLEET_GITHUB_REPO (default BeinnoLLC/AI-Fleet-Load-Balancer): tag
          fleet-<channel>-<version>, assets <channel>-<version>.zip + <channel>-<version>.manifest.json
          (uploaded by fleet_github_release.py). GitHub is only a transport: the manifest must verify against the
          same pinned root key, the tag must match the signed version, the bundle must match the signed sha256/size.
          Drafts and pre-releases are skipped, so marking a release pre-release withdraws it.
Checks run from openjev-fleet-update.timer every 6 h (user rule 2026-12-14: never more often).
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
        "fleet_node.py", "fleet_remote.py", "fleet_site.py", "fleet_site_pcmodels.py", "fleet_site_pcactivity.py", "fleet_site_pcprofile.py", "fleet_siteapi.py", "fleet_access.py", "fleet_gizmo.py", "fleet_models.py", "fleet_tunnel.py", "fleet_ws.py",
        "fleet_nodeagent.py", "fleet_vramfit.py", "fleet_diagnostic.py", "fleet_idle.py", "user_gpu.py", "postinstall.py",
        "fleet-pkg/windows/enroll.ps1", "fleet-pkg/windows/enroll-gizmo.ps1", "fleet-pkg/phase2/openjev-fleet-site.service", "fleet-pkg/phase2/SWARM-TAB.md",
        "fleet-pkg/phase1/openjev-fleet-update.timer",
        "fleet_site_profiles.py", "fleet_alerts.py",
    ],
    # sonic (push host, user units): the GPU reporter + the LAN proxy its routing goes through, plus the updater itself
    "home-sonic": [
        "fleet_sign.py", "fleet_platform.py", "fleet_client.py", "fleet_remote.py", "fleet_gizmo.py", "fleet_update.py", "fleet_homeupdate.py", "VERSION",
        "fleet-agent.py", "user_gpu.py", "fleet/ollama-proxy.py",
        "fleet_site_profiles.py", "fleet_models.py", "fleet_vramfit.py",   # fleet_remote's profile_model op (lazy import)
    ],
    # vulcan (.12) runs from its git checkout: the bundle carries a git bundle of main (repo.bundle, added by the
    # publisher) and the updater fast-forwards the checkout to the signed commit. No source files listed here.
    "home-vulcan": ["VERSION"],
}
HOME_PREFIX = "home-"
KEEP_RELEASES = 2          # current + previous (2026-12-16: the site VM root fs was 98% full)
# Refuse to download/unpack a release unless the release fs has this much free (MB) + 3x the bundle size (zip in
# staging + unpacked tree + slack). Below it the updater first runs cleanup_disk() and checks again.
# site.env FLEET_UPDATE_MIN_FREE_MB overrides. Bundles are ~165 KB, so the default need is ~150.5 MB.
MIN_FREE_MB = 150
BUNDLE_FACTOR = 3
JOURNAL_MAX = "100M"
GITHUB_API = "https://api.github.com"
DEFAULT_GITHUB_REPO = "BeinnoLLC/AI-Fleet-Load-Balancer"
UPDATE_SOURCES = ("hub", "github")


def github_tag(channel: str, version: str) -> str:
    return f"fleet-{channel}-{version}"


def github_asset_names(channel: str, version: str) -> tuple[str, str]:
    """(bundle zip, signed manifest) asset names of one GitHub release."""
    return f"{channel}-{version}.zip", f"{channel}-{version}.manifest.json"


def update_sources(cfg: dict) -> list:
    """FLEET_UPDATE_SOURCE as an ordered list of known sources; unknown names are ignored, empty -> ['hub']."""
    raw = str(cfg.get("FLEET_UPDATE_SOURCE") or "hub")
    out = []
    for s in (x.strip().lower() for x in raw.split(",")):
        if s in UPDATE_SOURCES and s not in out:
            out.append(s)
    return out or ["hub"]


class GithubReleases:
    """Find a channel's newest signed release among a public repo's GitHub releases. No token and no CF Access
    headers are ever sent to GitHub (cfg is not passed to the HTTP helpers). One API call per check."""

    def __init__(self, repo: str | None = None, api: str = GITHUB_API, http_json=None, http_download=None):
        self.repo = (repo or DEFAULT_GITHUB_REPO).strip().strip("/")
        if not self.repo or self.repo.count("/") != 1:
            raise ValueError(f"bad GitHub repo {self.repo!r} (want owner/name)")
        self.api = api.rstrip("/")
        self._json = http_json or fc.http_json
        self._download = http_download or fc.http_download

    def releases(self) -> list:
        code, data = self._json("GET", f"{self.api}/repos/{self.repo}/releases?per_page=100", timeout=30)
        if code != 200 or not isinstance(data, list):
            raise RuntimeError(f"GitHub returned {code} for {self.repo} releases")
        return data

    @staticmethod
    def _assets(rel: dict) -> dict:
        return {a.get("name"): a.get("browser_download_url") for a in rel.get("assets") or [] if isinstance(a, dict)}

    def candidates(self, channel: str, version: str | None = None) -> list:
        """[(version, release)] newest first by the version's build stamp; the signed manifest decides later."""
        prefix = f"fleet-{channel}-"
        out = []
        for rel in self.releases():
            tag = str(rel.get("tag_name") or "")
            if not tag.startswith(prefix) or rel.get("draft") or rel.get("prerelease"):
                continue
            v = tag[len(prefix):]
            if version and v != version:
                continue
            out.append((v, rel))
        return sorted(out, key=lambda vr: vr[0].rsplit("-", 1)[-1], reverse=True)

    def latest(self, channel: str, pubkey: str, version: str | None = None, workdir: str | None = None) -> tuple[dict, str]:
        """-> (verified manifest, bundle download URL). Raises RuntimeError when nothing valid is published."""
        errors = []
        for v, rel in self.candidates(channel, version)[:5]:
            zname, mname = github_asset_names(channel, v)
            assets = self._assets(rel)
            if not assets.get(zname) or not assets.get(mname):
                errors.append(f"{v}: assets missing")
                continue
            m = self._fetch_manifest(assets[mname], workdir)
            if m is None:
                errors.append(f"{v}: manifest unreadable")
                continue
            if not verify_manifest(m, pubkey, channel) or m.get("version") != v:
                errors.append(f"{v}: manifest signature INVALID or version mismatch - refusing")
                continue
            return m, assets[zname]
        raise RuntimeError("no valid GitHub release for " + channel + (f" {version}" if version else "") + (": " + "; ".join(errors) if errors else ""))

    def _fetch_manifest(self, url: str, workdir: str | None):
        """Release assets redirect to a CDN with a binary content type: download to a file, cap 64 KiB, parse."""
        import tempfile
        fd, path = tempfile.mkstemp(prefix="manifest-", suffix=".json", dir=workdir)
        os.close(fd)
        try:
            _, size = self._download(url, path, None)
            if size > 65536:
                return None
            with open(path, encoding="utf-8") as fh:
                m = json.load(fh)
            return m if isinstance(m, dict) else None
        except Exception:
            return None
        finally:
            try:
                os.remove(path)
            except OSError:
                pass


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


def prune(keep: int = KEEP_RELEASES, partial_age_s: float = 3600.0) -> list:
    """Keep the releases current and previous point at, nothing else. Without those links (fresh box) the newest
    `keep` directories stay. `.partial` leftovers of a crashed unpack older than `partial_age_s` go too.
    Returns the removed directory names."""
    rel, cur, prev = _paths()
    keepset = {x for x in (link_target(cur), link_target(prev)) if x}
    try:
        names = os.listdir(rel)
    except OSError:
        return []
    removed = []
    now = time.time()
    for d in names:
        p = os.path.join(rel, d)
        if d.endswith(".partial"):
            try:
                if now - os.path.getmtime(p) > partial_age_s:
                    shutil.rmtree(p, ignore_errors=True)
                    removed.append(d)
            except OSError:
                pass
    dirs = sorted((d for d in names if not d.endswith(".partial") and os.path.isdir(os.path.join(rel, d))),
                  key=lambda d: os.path.getmtime(os.path.join(rel, d)), reverse=True)
    if keepset:
        drop = [d for d in dirs if d not in keepset]
    else:
        drop = dirs[keep:]
    for d in drop:
        shutil.rmtree(os.path.join(rel, d), ignore_errors=True)
        removed.append(d)
    return removed


def free_mb(path: str) -> float | None:
    """Free MB on the filesystem holding `path` (walks up to the nearest existing parent); None if unknown."""
    p = os.path.abspath(path)
    while p and not os.path.exists(p):
        parent = os.path.dirname(p)
        if parent == p:
            break
        p = parent
    try:
        return shutil.disk_usage(p).free / (1024 * 1024)
    except OSError:
        return None


def _root_free_mb() -> int | None:
    try:
        return int(shutil.disk_usage("/").free // (1024 * 1024))
    except OSError:
        return None


def _vacuum_journal() -> dict:
    """journalctl --vacuum-size=100M, as root only (the update and site-cmd executors run as root)."""
    if os.name != "posix" or not hasattr(os, "geteuid") or os.geteuid() != 0 or not shutil.which("journalctl"):
        return {"rc": None, "skipped": "not root or no journalctl"}
    import subprocess
    try:
        r = subprocess.run(["journalctl", f"--vacuum-size={JOURNAL_MAX}"], capture_output=True, text=True, timeout=120)
        return {"rc": r.returncode, "out": (r.stdout or "")[-2000:], "err": (r.stderr or "")[-1000:]}
    except (OSError, subprocess.SubprocessError) as e:
        return {"rc": -1, "err": str(e)[:300]}


def cleanup_disk(vacuum=None) -> dict:
    """Free space on a site box: releases other than current/previous, staging zips and stray manifest temp files,
    then the journal vacuum. Shared by the updater (when below the floor) and the disk_cleanup site op."""
    out = {"root_free_mb_before": _root_free_mb(), "releases_removed": prune(partial_age_s=0)}
    gone = []
    stage = os.path.join(fp.DATA_DIR, "staging")
    try:
        for f in os.listdir(stage):
            p = os.path.join(stage, f)
            if os.path.isfile(p) and (f.endswith(".zip") or f.endswith(".part")):
                os.remove(p)
                gone.append("staging/" + f)
    except OSError:
        pass
    try:
        for f in os.listdir(fp.DATA_DIR):   # GithubReleases._fetch_manifest temp files left by a killed check
            p = os.path.join(fp.DATA_DIR, f)
            if f.startswith("manifest-") and f.endswith(".json") and os.path.isfile(p):
                os.remove(p)
                gone.append(f)
    except OSError:
        pass
    out["staging_removed"] = gone
    out["journal_vacuum"] = (vacuum or _vacuum_journal)()
    out["root_free_mb_after"] = _root_free_mb()
    return out


def disk_guard(cfg: dict, bundle_size: int) -> str | None:
    """None when there is room to download + unpack a bundle of `bundle_size` bytes, else a 'low disk: ...' reason.
    Checks the release fs and the staging fs (they may differ)."""
    try:
        floor = float(cfg.get("FLEET_UPDATE_MIN_FREE_MB") or MIN_FREE_MB)
    except (TypeError, ValueError):
        floor = MIN_FREE_MB
    need = floor + BUNDLE_FACTOR * max(0, int(bundle_size or 0)) / (1024 * 1024)
    rel, _, _ = _paths()
    for label, path in (("release", rel), ("staging", os.path.join(fp.DATA_DIR, "staging"))):
        free = free_mb(path)
        if free is not None and free < need:
            return f"low disk: {label} fs has {free:.0f} MB free, need {need:.0f} MB (floor {floor:.0f} MB + {BUNDLE_FACTOR}x bundle)"
    return None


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
    sources = update_sources(cfg)
    node = fc.load_node()
    if not node.get("token") and ("hub" in sources or not (cfg.get("FLEET_ROOT_PUBKEY") or node.get("root_pubkey"))):
        if sources == ["hub"]:
            node = fc.ensure_joined(cfg)        # unchanged hub-only behaviour: a join failure is raised
        else:
            try:
                node = fc.ensure_joined(cfg)
            except Exception as e:              # GitHub can still serve when the hub join fails
                fc.log(f"hub join skipped: {e}")
    pub = cfg.get("FLEET_ROOT_PUBKEY") or node.get("root_pubkey", "")
    if not pub:
        return {"result": "error", "error": "no pinned root public key"}
    channel = fc.current_release().get("channel") or cfg.get("FLEET_CHANNEL", "site-controller")
    found, errors = None, []
    for src in sources:
        r = _find_release(src, cfg, node, channel, pub, version)
        if "error" in r:
            errors.append(f"{src}: {r['error']}")
            continue
        found = r
        break
    if not found:
        return {"result": "error", "error": "; ".join(errors)}
    m, bundle_url, dl_token, dl_cfg, source = found["manifest"], found["url"], found["token"], found["cfg"], found["source"]
    st = fc.load_state()
    cur = fc.current_release()
    if m["version"] in st.get("bad_versions", []) and not force:
        return {"result": "up-to-date", "note": f"{m['version']} previously failed health check; skipped"}
    if not force and not version and int(m["build"]) <= int(cur.get("build") or 0):
        return {"result": "up-to-date", "version": cur.get("version")}
    if dry_run:
        return {"result": "available", "version": m["version"], "current": cur.get("version"), "source": source}
    rel, curlink, prevlink = _paths()
    low = disk_guard(cfg, int(m.get("size") or 0))
    if low:
        try:
            cr = cleanup_disk()                    # same cleanup as the disk_cleanup site op, then check again
            fc.log(f"low disk before update: cleanup removed {len(cr['releases_removed'])} release(s), "
                   f"{len(cr['staging_removed'])} staging file(s); root free {cr['root_free_mb_before']} -> {cr['root_free_mb_after']} MB")
        except Exception as e:
            fc.log(f"low disk cleanup failed: {e}")
        low = disk_guard(cfg, int(m.get("size") or 0))
    if low:
        st = fc.load_state()
        st["last_update"] = {"ts": time.time(), "result": "skipped", "reason": low, "to": m["version"], "from": cur.get("version")}
        fc.save_state(st)
        fc.log(f"update to {m['version']} skipped: {low}")
        return {"result": "error", "error": low, "low_disk": True}
    stage = os.path.join(fp.DATA_DIR, "staging")
    os.makedirs(stage, exist_ok=True)
    zpath = os.path.join(stage, f"{m['version']}.zip")
    try:
        sha, size = fc.http_download(bundle_url, zpath, dl_token, cfg=dl_cfg)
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
        st["last_update"] = {"ts": time.time(), "result": "updated", "from": old, "to": m["version"], "source": source}
        fc.save_state(st)
        prune()
        fc.log(f"updated {old} -> {m['version']} (from {source})")
        return {"result": "updated", "from": old, "to": m["version"], "source": source}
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


def _find_release(source: str, cfg: dict, node: dict, channel: str, pub: str, version: str | None) -> dict:
    """-> {manifest, url, token, cfg, source} with a manifest already verified against `pub`, or {error}."""
    if source == "github":
        try:
            gh = GithubReleases(cfg.get("FLEET_GITHUB_REPO") or DEFAULT_GITHUB_REPO, api=cfg.get("FLEET_GITHUB_API") or GITHUB_API)
            os.makedirs(fp.DATA_DIR, exist_ok=True)
            m, url = gh.latest(channel, pub, version, workdir=fp.DATA_DIR)
        except Exception as e:
            return {"error": str(e)[:300]}
        # no join token and no CF Access headers to GitHub's CDN
        return {"manifest": m, "url": url, "token": None, "cfg": None, "source": "github"}
    if not node.get("token"):
        return {"error": "not joined to the hub"}
    hub, tok = fc.hub_url(cfg, node), node["token"]
    path = f"/fleet/release/{channel}/{version}" if version else f"/fleet/release/latest?channel={channel}"
    try:
        code, m = fc.http_json("GET", hub + path, token=tok, cfg=cfg)
    except Exception as e:
        return {"error": f"hub unreachable: {e}"[:300]}
    if code != 200:
        return {"error": f"hub returned {code} for {path}"}
    if not verify_manifest(m, pub, channel):
        return {"error": "manifest signature INVALID - refusing"}
    return {"manifest": m, "url": f"{hub}/fleet/release/{channel}/{m['version']}/bundle", "token": tok, "cfg": cfg, "source": "hub"}


def main() -> int:
    cfg = fp.load_conf()
    res = update(cfg)
    print(json.dumps(res))
    return 0 if res["result"] in ("up-to-date", "updated", "available") else 1


if __name__ == "__main__":
    sys.exit(main())
