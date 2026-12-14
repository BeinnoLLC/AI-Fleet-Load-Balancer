#!/usr/bin/env python3
"""Raider auto-publish: when main moved since the last published build, test a CLEAN export of that commit and,
only if the tests pass, publish every release channel from it (signed, on the hub's fleet-state).

Never publishes the working tree: the export is `git archive <commit>` into a temp dir, so other agents'
uncommitted files cannot leak into a release. The vulcan channel carries a `git bundle` of main (refs only).
Run by fleet-autopublish.timer (user unit on .11, every 6 h + at boot). Every decision is one JSON line in
<state>/autopublish.log; state in <state>/autopublish.json.

  python3 fleet_autopublish.py [--repo DIR] [--state-dir DIR] [--fleet-state DIR] [--dry-run] [--force]
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_CHANNELS = ("site-controller", "home-sonic", "home-vulcan")
TEST_CMD = ["-m", "pytest", "-q", "-p", "no:cacheprovider", "--ignore=tests/test_load_fleet.py"]


def sh(cmd, cwd=None, timeout=600, env=None):
    p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout, env=env)
    return p.returncode, (p.stdout or "") + (p.stderr or "")


class AutoPublisher:
    def __init__(self, repo: str, state_dir: str, fleet_state: str, python: str, branch: str = "main",
                 channels=DEFAULT_CHANNELS, runner=sh, now=time.time, test_timeout: float = 1800):
        self.repo, self.state_dir, self.fleet_state, self.python, self.branch = repo, state_dir, fleet_state, python, branch
        self.channels, self.run, self.now, self.test_timeout = tuple(channels), runner, now, test_timeout
        os.makedirs(state_dir, exist_ok=True)

    def log(self, event: str, **kw):
        rec = {"ts": round(self.now(), 1), "event": event, **kw}
        line = json.dumps(rec)
        print(f"autopublish: {line}", file=sys.stderr, flush=True)
        with open(os.path.join(self.state_dir, "autopublish.log"), "a", encoding="utf-8") as fh:
            fh.write(line + "\n")

    def load(self) -> dict:
        try:
            with open(os.path.join(self.state_dir, "autopublish.json"), encoding="utf-8") as fh:
                return json.load(fh)
        except (OSError, ValueError):
            return {}

    def save(self, st: dict):
        p = os.path.join(self.state_dir, "autopublish.json")
        with open(p + ".tmp", "w", encoding="utf-8") as fh:
            json.dump(st, fh, indent=1)
        os.replace(p + ".tmp", p)

    def head(self) -> str:
        rc, out = self.run(["git", "rev-parse", f"refs/heads/{self.branch}"], cwd=self.repo, timeout=30)
        if rc != 0:
            raise RuntimeError(f"git rev-parse failed: {out.strip()[-200:]}")
        return out.strip()

    def export(self, commit: str, dest: str):
        """git archive <commit> | tar -x -C dest  (tracked files of that commit only)."""
        arch = os.path.join(dest, "..", "src.tar")
        rc, out = self.run(["git", "archive", "--format=tar", "-o", arch, commit], cwd=self.repo, timeout=120)
        if rc != 0:
            raise RuntimeError(f"git archive failed: {out.strip()[-200:]}")
        rc, out = self.run(["tar", "-xf", arch, "-C", dest], timeout=120)
        os.remove(arch)
        if rc != 0:
            raise RuntimeError(f"tar failed: {out.strip()[-200:]}")
        venv = os.path.join(self.repo, ".venv")
        if os.path.isdir(venv) and not os.path.exists(os.path.join(dest, ".venv")):
            os.symlink(venv, os.path.join(dest, ".venv"))   # some tests start the front with ./.venv/bin/python

    def test(self, src: str) -> tuple[bool, str]:
        env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
        env.pop("FLEET_ROLE", None)
        try:
            rc, out = self.run([self.python, *TEST_CMD], cwd=src, timeout=self.test_timeout, env=env)
        except subprocess.TimeoutExpired:
            return False, "tests timed out"
        tail = [ln for ln in out.strip().splitlines() if ln.strip()][-1:] or [""]
        return rc == 0, tail[0][-300:]

    def publish(self, src: str, commit: str, tmp: str) -> dict:
        sys.path.insert(0, src)   # build with the exported commit's own code
        try:
            import importlib
            import fleet_update
            import fleet_node
            importlib.reload(fleet_update)
            importlib.reload(fleet_node)
            fst = fleet_node.FleetState(self.fleet_state)
            out = {}
            for ch in self.channels:
                extra = None
                if ch == "home-vulcan":
                    bundle = os.path.join(tmp, "repo.bundle")
                    rc, txt = self.run(["git", "bundle", "create", bundle, f"refs/heads/{self.branch}"], cwd=self.repo, timeout=300)
                    if rc != 0:
                        raise RuntimeError(f"git bundle failed: {txt.strip()[-200:]}")
                    extra = {"repo.bundle": bundle}
                m = fst.publish(ch, src, extra=extra, meta={"commit": commit})
                fst.prune_releases(ch, keep=10)
                out[ch] = m["version"]
            return out
        finally:
            sys.path.remove(src)

    def once(self, dry_run: bool = False, force: bool = False) -> dict:
        st = self.load()
        try:
            commit = self.head()
        except Exception as e:
            self.log("error", error=str(e))
            return {"result": "error", "error": str(e)}
        if commit == st.get("published_commit") and not force:
            self.log("skip", reason="main unchanged since the last publish", commit=commit[:12])
            return {"result": "unchanged", "commit": commit[:12]}
        if commit == st.get("failed_commit") and not force:
            self.log("skip", reason="tests already failed for this commit", commit=commit[:12], tail=st.get("failed_tail"))
            return {"result": "skipped-failed", "commit": commit[:12]}
        tmp = tempfile.mkdtemp(prefix="fleet-autopublish-")
        src = os.path.join(tmp, "src")
        os.makedirs(src)
        try:
            self.export(commit, src)
            ok, tail = self.test(src)
            if not ok:
                st.update(failed_commit=commit, failed_tail=tail, failed_ts=self.now())
                self.save(st)
                self.log("tests_failed", commit=commit[:12], tail=tail)
                return {"result": "tests-failed", "commit": commit[:12], "tail": tail}
            self.log("tests_passed", commit=commit[:12], tail=tail)
            if dry_run:
                return {"result": "would-publish", "commit": commit[:12], "channels": list(self.channels)}
            vers = self.publish(src, commit, tmp)
            st.update(published_commit=commit, published_ts=self.now(), versions=vers)
            st.pop("failed_commit", None)
            self.save(st)
            self.log("published", commit=commit[:12], versions=vers)
            return {"result": "published", "commit": commit[:12], "versions": vers}
        except Exception as e:
            self.log("error", commit=commit[:12], error=str(e)[:300])
            return {"result": "error", "commit": commit[:12], "error": str(e)[:300]}
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", default=HERE)
    ap.add_argument("--state-dir", default=os.path.expanduser("~/.local/state/openjev-fleet"))
    ap.add_argument("--fleet-state", default=os.environ.get("FLEET_STATE_DIR") or os.path.join(HERE, "fleet-state"))
    ap.add_argument("--python", default=os.path.join(HERE, ".venv", "bin", "python"))
    ap.add_argument("--branch", default="main")
    ap.add_argument("--channels", default=",".join(DEFAULT_CHANNELS))
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--force", action="store_true")
    a = ap.parse_args(argv)
    res = AutoPublisher(a.repo, a.state_dir, a.fleet_state, a.python, a.branch, [c for c in a.channels.split(",") if c]).once(a.dry_run, a.force)
    print(json.dumps(res))
    return 0 if res["result"] in ("unchanged", "published", "would-publish", "skipped-failed") else 1


if __name__ == "__main__":
    sys.exit(main())
