#!/usr/bin/env python3
"""Home-node self-update for the fleet machines at home (sonic, vulcan), pulled from raider's hub. Stdlib only.

One pass (run by a timer every 6 h with up to 30 min jitter, plus once after boot):
  1. GET <hub>/fleet/release/latest?channel=<FLEET_CHANNEL> on the LAN (home-* channels need no token: LAN only,
     and nothing is accepted unless the Ed25519 signature verifies against the pinned FLEET_ROOT_PUBKEY).
  2. Download the bundle, check size + sha256 against the signed manifest.
  3. Work out which units the change touches (FLEET_HOME_UNITS maps unit -> file patterns). Nothing touched ->
     the new code is installed without any restart.
  4. Wait (up to FLEET_HOME_IDLE_WAIT_S) until every touched unit's host has no inflight or queued request
     (FLEET_HOME_IDLE: unit=<health url>#<host name in its "hosts">). Still busy -> nothing changes, retried next pass.
  5. Install, restart only the touched units, wait for health (FLEET_HOME_HEALTH: unit=<url> or unit=active).
     Health fails -> roll back to the previous code, restart again, remember the version as bad.

Two install modes:
  release  (sonic)   <APP_ROOT>/releases/<version>/ + atomic `current` / `previous` links, 3 releases kept.
                     The user units point at <APP_ROOT>/current/... (drop-ins written by fleet/autoupdate/install-sonic.sh).
  git      (vulcan)  the services run from a git checkout; the bundle carries a git bundle of raider's main and the
                     checkout is fast-forwarded (`git merge --ff-only`) to the signed commit. Rollback = `git reset --keep`.
                     Local uncommitted edits are kept; if the update would touch one, git refuses and nothing changes.

Every decision is one JSON line in <DATA_DIR>/update.log (and stderr, i.e. the journal).
"""
from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import os
import random
import shlex
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fleet_update as fu  # noqa: E402  (verify_manifest, safe_extract, swap_link, link_target)

HOME = os.path.expanduser("~")
DEFAULT_CONF = os.path.join(HOME, ".config", "openjev-fleet", "home.env")


# ---------------------------------------------------------------- config
def load_conf(path: str) -> dict:
    cfg: dict = {}
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                v = v.strip()
                if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
                    v = v[1:-1]
                cfg[k.strip()] = v
    except OSError:
        pass
    for k, v in os.environ.items():
        if k.startswith("FLEET_"):
            cfg[k] = v
    return cfg


def parse_map(s: str) -> dict:
    """'unit=a,b;unit2=c' -> {'unit': ['a','b'], 'unit2': ['c']}"""
    out: dict = {}
    for part in (s or "").split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        k, v = part.split("=", 1)
        out[k.strip()] = [x.strip() for x in v.split(",") if x.strip()]
    return out


def match(path: str, pat: str) -> bool:
    """A pattern without '/' matches top-level files only ('*.py' is not tests/x.py)."""
    if "/" not in pat:
        return "/" not in path and fnmatch.fnmatch(path, pat)
    return fnmatch.fnmatch(path, pat)


def units_for(changed: list, unit_map: dict) -> list:
    return [u for u, pats in unit_map.items() if any(match(p, pat) for p in changed for pat in pats)]


# ---------------------------------------------------------------- default I/O (replaced in tests)
def http_json(url: str, timeout: float = 15):
    req = urllib.request.Request(url, headers={"User-Agent": "openjev-home-update/1"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except ValueError:
            return e.code, {}


def http_download(url: str, dest: str, timeout: float = 120):
    h, n = hashlib.sha256(), 0
    os.makedirs(os.path.dirname(dest) or ".", exist_ok=True)
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "openjev-home-update/1"}), timeout=timeout) as r, open(dest, "wb") as out:
        for chunk in iter(lambda: r.read(1 << 20), b""):
            h.update(chunk)
            n += len(chunk)
            out.write(chunk)
    return h.hexdigest(), n


def run(cmd: list, cwd: str | None = None, timeout: float = 120):
    p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout)
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def uptime_s() -> float:
    try:
        with open("/proc/uptime") as fh:
            return float(fh.read().split()[0])
    except (OSError, ValueError):
        return 1e9


class Updater:
    def __init__(self, cfg: dict, http=http_json, download=http_download, runner=run, sleep=time.sleep, now=time.time):
        self.cfg = cfg
        self.http, self.download, self.run, self.sleep, self.now = http, download, runner, sleep, now
        self.hub = (cfg.get("FLEET_HUB_URL") or "http://192.168.1.11:11434").rstrip("/")
        self.pub = cfg.get("FLEET_ROOT_PUBKEY", "")
        self.channel = cfg.get("FLEET_CHANNEL", "")
        self.mode = cfg.get("FLEET_HOME_MODE", "release")
        self.app_root = os.path.expanduser(cfg.get("FLEET_APP_ROOT") or os.path.join(HOME, ".local", "share", "openjev-fleet"))
        self.data = os.path.expanduser(cfg.get("FLEET_DATA_DIR") or os.path.join(HOME, ".local", "state", "openjev-fleet"))
        self.git_dir = os.path.expanduser(cfg.get("FLEET_GIT_DIR", ""))
        self.git_branch = cfg.get("FLEET_GIT_BRANCH", "main")
        self.systemctl = shlex.split(cfg.get("FLEET_HOME_SYSTEMCTL", "systemctl --user"))
        # queries never need root: drop a leading "sudo -n" (the sudoers rule only allows the two restarts)
        q = list(self.systemctl)
        while q and q[0] in ("sudo", "-n"):
            q.pop(0)
        self.systemctl_query = q
        self.units = parse_map(cfg.get("FLEET_HOME_UNITS", ""))
        self.idle = {u: v[0] for u, v in parse_map(cfg.get("FLEET_HOME_IDLE", "")).items() if v}
        self.health = {u: v[0] for u, v in parse_map(cfg.get("FLEET_HOME_HEALTH", "")).items() if v}
        self.keep = int(cfg.get("FLEET_HOME_KEEP", "3"))
        self.idle_wait = float(cfg.get("FLEET_HOME_IDLE_WAIT_S", "1800"))
        self.idle_poll = float(cfg.get("FLEET_HOME_IDLE_POLL_S", "20"))
        self.health_wait = float(cfg.get("FLEET_HOME_HEALTH_WAIT_S", "90"))
        self.settle = float(cfg.get("FLEET_HOME_SETTLE_S", "15"))
        os.makedirs(self.data, exist_ok=True)

    # ---- state + log ----
    @property
    def state_path(self):
        return os.path.join(self.data, "state.json")

    def load_state(self) -> dict:
        try:
            with open(self.state_path, encoding="utf-8") as fh:
                return json.load(fh)
        except (OSError, ValueError):
            return {}

    def save_state(self, st: dict) -> None:
        tmp = self.state_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(st, fh, indent=1)
        os.replace(tmp, self.state_path)

    def log(self, event: str, **kw) -> None:
        rec = {"ts": round(self.now(), 1), "channel": self.channel, "event": event, **kw}
        line = json.dumps(rec)
        print(f"home-update: {line}", file=sys.stderr, flush=True)
        try:
            with open(os.path.join(self.data, "update.log"), "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except OSError:
            pass

    # ---- current release ----
    def current(self) -> dict:
        if self.mode == "git":
            st = self.load_state().get("current") or {}
            rc, head = self.run(["git", "rev-parse", "HEAD"], cwd=self.git_dir)
            return {**st, "commit": head.strip() if rc == 0 else st.get("commit")}
        try:
            with open(os.path.join(self.app_root, "current", "RELEASE.json"), encoding="utf-8") as fh:
                return json.load(fh)
        except (OSError, ValueError):
            return {"version": None, "build": 0}

    # ---- idle gate ----
    def unit_idle(self, unit: str) -> tuple[bool, str]:
        spec = self.idle.get(unit)
        if not spec:
            return True, "no idle check configured"
        url, _, host = spec.partition("#")
        local = urllib.parse.urlparse(url).hostname in ("127.0.0.1", "localhost", "::1")
        try:
            code, body = self.http(url, timeout=5)
        except Exception as e:
            # a local front that does not answer has nothing in flight; a remote hub we cannot read proves nothing
            return (True, f"local front not answering ({type(e).__name__})") if local else (False, f"cannot read {url}: {type(e).__name__}")
        h = (body.get("hosts") or {}).get(host) if host else body
        if not isinstance(h, dict):
            return (True, f"{host} not listed") if local else (False, f"{host} not listed at {url}")
        busy = int(h.get("inflight") or 0) + int(h.get("queued") or 0)
        return busy == 0, f"{host or url}: inflight {h.get('inflight')} queued {h.get('queued')}"

    def wait_idle(self, units: list) -> tuple[bool, dict]:
        end = self.now() + self.idle_wait
        while True:
            why = {u: self.unit_idle(u) for u in units}
            if all(ok for ok, _ in why.values()):
                return True, {u: r for u, (_, r) in why.items()}
            if self.now() >= end:
                return False, {u: r for u, (_, r) in why.items()}
            self.sleep(self.idle_poll)

    # ---- restart + health ----
    def restart(self, units: list) -> dict:
        out = {}
        for u in units:
            rc, txt = self.run(self.systemctl + ["restart", u], timeout=90)
            out[u] = rc
            if rc != 0:
                self.log("restart_failed", unit=u, rc=rc, out=txt[-300:])
        return out

    def unit_healthy(self, unit: str, deadline: float) -> bool:
        spec = self.health.get(unit, "active")
        while True:
            if spec == "active":
                rc, txt = self.run(self.systemctl_query + ["is-active", unit], timeout=15)
                ok = rc == 0 and txt.strip().startswith("active")
            else:
                try:
                    code, body = self.http(spec, timeout=5)
                    ok = code == 200 or (isinstance(body, dict) and "status" in body and code < 500)
                except Exception:
                    ok = False
            if ok:
                return True
            if self.now() >= deadline:
                return False
            self.sleep(3)

    def healthy(self, units: list) -> tuple[bool, list]:
        if units:
            self.sleep(self.settle)   # crash-looping services fail here, not after we declared success
        deadline = self.now() + self.health_wait
        bad = [u for u in units if not self.unit_healthy(u, deadline)]
        return not bad, bad

    def restart_all(self) -> dict:
        """Install step: restart every configured unit once (after the idle gate) and wait for health."""
        units = list(self.units)
        ok, why = self.wait_idle(units)
        if not ok:
            self.log("restart_all", result="deferred", idle=why)
            return {"result": "deferred", "idle": why}
        self.restart(units)
        ok, bad = self.healthy(units)
        self.log("restart_all", result="ok" if ok else "unhealthy", unhealthy=bad)
        return {"result": "ok" if ok else "unhealthy", "unhealthy": bad}

    # ---- the pass ----
    def check(self, install_only: bool = False, force: bool = False) -> dict:
        st = self.load_state()
        res = self._check(st, install_only, force)
        st = self.load_state()
        st["last_check"] = {"ts": self.now(), "result": res.get("result"), "error": res.get("error"), "version": self.current().get("version")}
        self.save_state(st)
        self.log("check", **res)
        return res

    def _check(self, st: dict, install_only: bool, force: bool) -> dict:
        if not self.pub or not self.channel:
            return {"result": "error", "error": "FLEET_ROOT_PUBKEY / FLEET_CHANNEL not configured"}
        cur = self.current()
        q = urllib.parse.urlencode({"channel": self.channel, "current": cur.get("version") or "", "result": (st.get("last_check") or {}).get("result") or ""})
        try:
            code, m = self.http(f"{self.hub}/fleet/release/latest?{q}", timeout=15)
        except Exception as e:
            return {"result": "error", "error": f"hub unreachable: {type(e).__name__}"}
        if code != 200:
            return {"result": "error", "error": f"hub returned {code}"}
        if not fu.verify_manifest(m, self.pub, self.channel):
            return {"result": "error", "error": "manifest signature INVALID - refusing"}
        if m["version"] in st.get("bad_versions", []) and not force:
            return {"result": "up-to-date", "note": f"{m['version']} failed its health check before; skipped"}
        if self.mode == "release" and not force and int(m["build"]) <= int(cur.get("build") or 0):
            return {"result": "up-to-date", "version": cur.get("version")}
        if self.mode == "git" and not force and (st.get("current") or {}).get("version") == m["version"] and cur.get("commit") == (st.get("current") or {}).get("commit"):
            return {"result": "up-to-date", "version": m["version"]}
        stage = os.path.join(self.data, "staging")
        shutil.rmtree(stage, ignore_errors=True)
        os.makedirs(stage)
        zpath = os.path.join(stage, "bundle.zip")
        try:
            sha, size = self.download(f"{self.hub}/fleet/release/{self.channel}/{m['version']}/bundle", zpath)
        except Exception as e:
            return {"result": "error", "error": f"download failed: {type(e).__name__}"}
        if sha != m["sha256"] or size != int(m["size"]):
            return {"result": "error", "error": f"bundle checksum mismatch (got {sha[:12]} size {size})"}
        if self.mode == "git":
            return self._apply_git(st, m, zpath, stage, install_only)
        return self._apply_release(st, m, zpath, install_only)

    # -- release mode (sonic)
    def _rel(self):
        return os.path.join(self.app_root, "releases"), os.path.join(self.app_root, "current"), os.path.join(self.app_root, "previous")

    @staticmethod
    def _hashes(d: str | None) -> dict:
        out = {}
        if not d or not os.path.isdir(d):
            return out
        for root, _, files in os.walk(d):
            for f in files:
                if f.endswith(".pyc") or "__pycache__" in root:
                    continue
                p = os.path.join(root, f)
                with open(p, "rb") as fh:
                    out[os.path.relpath(p, d).replace(os.sep, "/")] = hashlib.sha256(fh.read()).hexdigest()
        return out

    def _apply_release(self, st: dict, m: dict, zpath: str, install_only: bool) -> dict:
        rel, curlink, prevlink = self._rel()
        os.makedirs(rel, exist_ok=True)
        final = os.path.join(rel, m["version"])
        part = final + ".partial"
        shutil.rmtree(part, ignore_errors=True)
        try:
            fu.safe_extract(zpath, part)
        except Exception as e:
            shutil.rmtree(part, ignore_errors=True)
            return {"result": "error", "error": f"unpack failed: {e}"}
        old = fu.link_target(curlink)
        olddir = os.path.join(rel, old) if old else None
        a, b = self._hashes(olddir), self._hashes(part)
        changed = sorted(k for k in set(a) | set(b) if a.get(k) != b.get(k) and k != "RELEASE.json")
        touched = [] if install_only or not old else units_for(changed, self.units)
        if touched:
            ok, why = self.wait_idle(touched)
            if not ok:
                shutil.rmtree(part, ignore_errors=True)
                return {"result": "deferred", "reason": "busy", "idle": why, "version": m["version"]}
        if os.path.isdir(final):
            shutil.rmtree(final)
        os.rename(part, final)
        old_prev = fu.link_target(prevlink)
        if old and old != m["version"]:
            fu.swap_link(prevlink, os.path.join("releases", old))
        fu.swap_link(curlink, os.path.join("releases", m["version"]))
        self.restart(touched)
        ok, bad = self.healthy(touched)
        if ok:
            st = self.load_state()
            st["last_update"] = {"ts": self.now(), "result": "updated", "from": old, "to": m["version"], "restarted": touched, "changed": changed[:50]}
            self.save_state(st)
            self.prune()
            return {"result": "updated", "from": old, "to": m["version"], "restarted": touched, "changed": len(changed)}
        if old:
            fu.swap_link(curlink, os.path.join("releases", old))
        if old_prev:
            fu.swap_link(prevlink, os.path.join("releases", old_prev))
        self.restart(touched)
        ok2, _ = self.healthy(touched)
        st = self.load_state()
        st.setdefault("bad_versions", []).append(m["version"])
        st["last_update"] = {"ts": self.now(), "result": "rolled_back", "from": m["version"], "to": old, "reason": f"health failed: {bad}", "restored_healthy": ok2}
        self.save_state(st)
        return {"result": "rolled_back", "bad": m["version"], "restored": old, "unhealthy": bad, "restored_healthy": ok2}

    def prune(self) -> None:
        rel, cur, prev = self._rel()
        keepset = {fu.link_target(cur), fu.link_target(prev)}
        try:
            dirs = sorted((d for d in os.listdir(rel) if not d.endswith(".partial")), key=lambda d: os.path.getmtime(os.path.join(rel, d)), reverse=True)
        except OSError:
            return
        for d in dirs[self.keep:]:
            if d not in keepset:
                shutil.rmtree(os.path.join(rel, d), ignore_errors=True)

    # -- git mode (vulcan)
    def git(self, *args, timeout: float = 120):
        return self.run(["git", *args], cwd=self.git_dir, timeout=timeout)

    def _apply_git(self, st: dict, m: dict, zpath: str, stage: str, install_only: bool) -> dict:
        try:
            fu.safe_extract(zpath, os.path.join(stage, "x"))
            with open(os.path.join(stage, "x", "RELEASE.json"), encoding="utf-8") as fh:
                rel = json.load(fh)
        except Exception as e:
            return {"result": "error", "error": f"unpack failed: {e}"}
        commit = rel.get("commit") or ""
        bundle = os.path.join(stage, "x", "repo.bundle")
        if len(commit) != 40 or not os.path.exists(bundle):
            return {"result": "error", "error": "release carries no commit / repo.bundle"}
        rc, branch = self.git("symbolic-ref", "--short", "HEAD")
        if rc != 0 or branch.strip() != self.git_branch:
            return {"result": "error", "error": f"checkout is not on {self.git_branch} ({branch.strip()[:60]})"}
        rc, out = self.git("fetch", "--quiet", "--no-tags", bundle, f"+refs/heads/{self.git_branch}:refs/remotes/raider/{self.git_branch}", timeout=300)
        if rc != 0:
            return {"result": "error", "error": f"git fetch from bundle failed: {out.strip()[-200:]}"}
        rc, got = self.git("rev-parse", f"refs/remotes/raider/{self.git_branch}")
        if rc != 0 or got.strip() != commit:
            return {"result": "error", "error": "bundle main does not match the signed commit"}
        rc, head = self.git("rev-parse", "HEAD")
        old = head.strip()

        def record(result):
            s2 = self.load_state()
            s2["current"] = {"version": m["version"], "build": m["build"], "commit": commit}
            if result:
                s2["last_update"] = result
            self.save_state(s2)

        if old == commit:
            record(None)
            return {"result": "up-to-date", "version": m["version"], "commit": commit[:12]}
        if self.git("merge-base", "--is-ancestor", commit, "HEAD")[0] == 0:
            record(None)
            return {"result": "up-to-date", "note": "checkout already contains the release commit (local ahead)", "commit": commit[:12]}
        if self.git("merge-base", "--is-ancestor", "HEAD", commit)[0] != 0:
            return {"result": "error", "error": "checkout has diverged from raider's main; not touching it"}
        rc, names = self.git("diff", "--name-only", old, commit)
        changed = [n for n in names.splitlines() if n.strip()]
        touched = [] if install_only else units_for(changed, self.units)
        if touched:
            ok, why = self.wait_idle(touched)
            if not ok:
                return {"result": "deferred", "reason": "busy", "idle": why, "version": m["version"]}
        rc, out = self.git("merge", "--ff-only", "--quiet", commit)
        if rc != 0:
            return {"result": "error", "error": f"fast-forward refused (local edits in the way?): {out.strip()[-300:]}"}
        self.restart(touched)
        ok, bad = self.healthy(touched)
        if ok:
            record({"ts": self.now(), "result": "updated", "from": old[:12], "to": commit[:12], "version": m["version"], "restarted": touched})
            return {"result": "updated", "from": old[:12], "to": commit[:12], "restarted": touched, "changed": len(changed)}
        rc, out = self.git("reset", "--keep", old)
        self.restart(touched)
        ok2, _ = self.healthy(touched)
        s2 = self.load_state()
        s2.setdefault("bad_versions", []).append(m["version"])
        s2["last_update"] = {"ts": self.now(), "result": "rolled_back", "from": commit[:12], "to": old[:12], "reason": f"health failed: {bad}",
                             "reset_rc": rc, "restored_healthy": ok2}
        self.save_state(s2)
        return {"result": "rolled_back", "bad": m["version"], "restored": old[:12], "unhealthy": bad, "restored_healthy": ok2}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="home-node self-update from raider's hub")
    ap.add_argument("--conf", default=os.environ.get("FLEET_HOME_CONF", DEFAULT_CONF))
    ap.add_argument("--jitter", type=float, default=0, help="sleep up to N s first (skipped in the first 15 min after boot)")
    ap.add_argument("--install-only", action="store_true", help="install the latest release without restarting anything")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--restart-units", action="store_true", help="idle gate, restart every configured unit, health check (install step)")
    a = ap.parse_args(argv)
    up = Updater(load_conf(a.conf))
    if a.status:
        print(json.dumps({"current": up.current(), **{k: v for k, v in up.load_state().items() if k != "current"}}, indent=1))
        return 0
    if a.restart_units:
        res = up.restart_all()
        print(json.dumps(res))
        return 0 if res["result"] == "ok" else 1
    if a.jitter > 0 and uptime_s() > 900:
        time.sleep(random.uniform(0, a.jitter))
    res = up.check(install_only=a.install_only, force=a.force)
    print(json.dumps(res))
    return 0 if res["result"] in ("up-to-date", "updated", "deferred") else 1


if __name__ == "__main__":
    sys.exit(main())
