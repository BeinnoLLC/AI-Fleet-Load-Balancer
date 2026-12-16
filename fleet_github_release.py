#!/usr/bin/env python3
"""Copy a signed hub release to GitHub, so site controllers with FLEET_UPDATE_SOURCE=github pull it from there.

One GitHub release per channel version:
  tag     fleet-<channel>-<version>            (fleet_update.github_tag)
  assets  <channel>-<version>.zip              the exact bundle the hub serves (sha256/size are in the manifest)
          <channel>-<version>.manifest.json    the Ed25519-signed manifest (latest.json / <version>.json)
The root PRIVATE key never leaves fleet-state: only the public bundle and its signature are uploaded. The release is
created with --latest=false so the repo's "Latest release" badge is not taken over by fleet channels, and with
--target <commit> (from the manifest), so GitHub refuses a release whose commit was never pushed.

Withdraw a bad release on GitHub by marking it pre-release (or deleting it): updaters skip drafts and pre-releases.
A held channel is simply not uploaded (fleet_autopublish only uploads channels it published in that run).

GitHub account: env FLEET_GH_USER picks one of the accounts `gh` is logged in to. Its token comes from
`gh auth token -u $FLEET_GH_USER` and is handed to the `gh release` subprocesses only, as GH_TOKEN in their
environment; the global `gh` active account is never switched (other families use other accounts on this machine)
and the token is never logged or returned. Unset -> gh's active account, as before.

  python3 fleet_github_release.py --channel site-controller [--version V] [--repo owner/name] [--dry-run]
"""
from __future__ import annotations

import argparse
import json
import re
import os
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import fleet_update as fu  # noqa: E402


def sh(cmd, cwd=None, timeout=600, env=None):
    p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout, env=env)
    return p.returncode, (p.stdout or "") + (p.stderr or "")


GH_USER_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")


def gh_token_for(user: str, run=subprocess.run) -> str:
    """Token of one logged-in gh account (`gh auth token -u USER`, stdout only). Raises RuntimeError without the token."""
    if not GH_USER_RE.match(user or ""):
        raise RuntimeError("FLEET_GH_USER is not a valid GitHub user name")
    try:
        p = run(["gh", "auth", "token", "-u", user], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as e:
        raise RuntimeError(f"gh auth token -u {user} failed: {type(e).__name__}") from None
    tok = (p.stdout or "").strip()
    if p.returncode != 0 or not tok or any(c.isspace() for c in tok):
        raise RuntimeError(f"gh is not logged in as {user} (gh auth token -u {user} rc={p.returncode})")
    return tok


def gh_env(user: str | None = None, token_fn=gh_token_for) -> dict | None:
    """Subprocess env carrying GH_TOKEN for FLEET_GH_USER, or None (use gh's active account)."""
    user = (os.environ.get("FLEET_GH_USER") or "").strip() if user is None else user.strip()
    if not user:
        return None
    env = {**os.environ, "GH_TOKEN": token_fn(user)}
    env.pop("GITHUB_TOKEN", None)   # GH_TOKEN wins anyway; drop the other so nothing ambiguous reaches gh
    return env


def _scrub(text: str, env: dict | None) -> str:
    tok = (env or {}).get("GH_TOKEN")
    return text.replace(tok, "***") if tok else text


def load_release(fleet_state: str, channel: str, version: str | None = None) -> tuple[dict, str]:
    """-> (signed manifest, bundle path) from <fleet_state>/releases/<channel>/; verified against root.pub."""
    rd = os.path.join(fleet_state, "releases", channel)
    with open(os.path.join(rd, (version + ".json") if version else "latest.json"), encoding="utf-8") as fh:
        m = json.load(fh)
    with open(os.path.join(fleet_state, "root.pub"), encoding="utf-8") as fh:
        pub = fh.read().strip()
    if not fu.verify_manifest(m, pub, channel):
        raise RuntimeError(f"{channel} {m.get('version')}: manifest does not verify against root.pub - refusing to upload")
    zpath = os.path.join(rd, m["version"] + ".zip")
    import hashlib
    h = hashlib.sha256()
    with open(zpath, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    if h.hexdigest() != m["sha256"] or os.path.getsize(zpath) != int(m["size"]):
        raise RuntimeError(f"{channel} {m['version']}: bundle does not match its signed sha256/size - refusing to upload")
    return m, zpath


def upload(fleet_state: str, channel: str, version: str | None = None, repo: str = fu.DEFAULT_GITHUB_REPO,
           runner=sh, dry_run: bool = False, gh_user: str | None = None, token_fn=gh_token_for) -> dict:
    """Create the GitHub release for one hub release. Idempotent: an existing tag is left alone ('exists').
    gh_user (default env FLEET_GH_USER): run gh as that logged-in account via GH_TOKEN in the subprocess env only."""
    m, zpath = load_release(fleet_state, channel, version)
    tag = fu.github_tag(channel, m["version"])
    zname, mname = fu.github_asset_names(channel, m["version"])
    env = gh_env(gh_user, token_fn)
    kw = {"env": env} if env is not None else {}
    rc, _ = runner(["gh", "release", "view", tag, "--repo", repo, "--json", "tagName"], timeout=60, **kw)
    if rc == 0:
        return {"result": "exists", "tag": tag}
    cmd_tail = ["--repo", repo, "--title", f"{channel} {m['version']}", "--latest=false",
                "--notes", f"Signed fleet release for channel {channel}. sha256 {m['sha256']}, {m['size']} bytes. "
                           f"Updaters verify the manifest against the pinned root key before applying."]
    if m.get("commit"):
        cmd_tail += ["--target", str(m["commit"])]
    if dry_run:
        return {"result": "would-upload", "tag": tag, "assets": [zname, mname], "commit": m.get("commit")}
    tmp = tempfile.mkdtemp(prefix="fleet-gh-release-")
    try:
        za, ma = os.path.join(tmp, zname), os.path.join(tmp, mname)
        shutil.copyfile(zpath, za)
        with open(ma, "w", encoding="utf-8") as fh:
            json.dump(m, fh)
        rc, out = runner(["gh", "release", "create", tag, za, ma, *cmd_tail], timeout=600, **kw)
        if rc != 0:
            return {"result": "error", "tag": tag, "error": _scrub(out, env).strip()[-300:]}
        return {"result": "uploaded", "tag": tag, "assets": [zname, mname]}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--channel", required=True)
    ap.add_argument("--version")
    ap.add_argument("--repo", default=fu.DEFAULT_GITHUB_REPO)
    ap.add_argument("--fleet-state", default=os.environ.get("FLEET_STATE_DIR") or os.path.join(HERE, "fleet-state"))
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--gh-user", default=None, help="logged-in gh account to upload as (default env FLEET_GH_USER)")
    a = ap.parse_args(argv)
    try:
        res = upload(a.fleet_state, a.channel, a.version, a.repo, dry_run=a.dry_run, gh_user=a.gh_user)
    except Exception as e:
        res = {"result": "error", "error": str(e)[:300]}
    print(json.dumps(res))
    return 0 if res["result"] in ("uploaded", "exists", "would-upload") else 1


if __name__ == "__main__":
    sys.exit(main())
