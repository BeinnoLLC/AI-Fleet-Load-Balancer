"""Ollama model store helpers (stdlib): pull from the public registry into a store, serve manifests/blobs to
site nodes, and fetch from the site cache into a node's store. Layout = Ollama's own:
  <store>/blobs/sha256-<hex>     <store>/manifests/registry.ollama.ai/<ns>/<name>/<tag>
Every blob is sha256-verified against its digest (the file name) before it becomes visible."""
from __future__ import annotations

import hashlib
import json
import os
import re
import urllib.request

REG = "https://registry.ollama.ai"
DIGEST_RE = re.compile(r"^sha256-[0-9a-f]{64}$")
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*(/[a-z0-9][a-z0-9._-]*)?(:[A-Za-z0-9._-]+)?$")


def parse(name: str) -> tuple[str, str, str]:
    if not NAME_RE.match(name or ""):
        raise ValueError(f"bad model name {name!r}")
    base, _, tag = name.partition(":")
    ns, _, n = base.rpartition("/")
    return ns or "library", n, tag or "latest"


def manifest_path(store: str, name: str) -> str:
    ns, n, tag = parse(name)
    return os.path.join(store, "manifests", "registry.ollama.ai", ns, n, tag)


def have(store: str, name: str) -> bool:
    try:
        m = json.load(open(manifest_path(store, name)))
    except (OSError, ValueError):
        return False
    return all(os.path.isfile(os.path.join(store, "blobs", d.replace(":", "-"))) for d in _digests(m))


def _digests(m: dict) -> list:
    return [m["config"]["digest"]] + [l["digest"] for l in m.get("layers", [])]


def local_models(store: str) -> list:
    out = []
    root = os.path.join(store, "manifests", "registry.ollama.ai")
    for dp, _, files in os.walk(root):
        for f in files:
            rel = os.path.relpath(os.path.join(dp, f), root).split(os.sep)
            if len(rel) != 3:
                continue
            ns, n, tag = rel
            name = f"{n}:{tag}" if ns == "library" else f"{ns}/{n}:{tag}"
            if have(store, name):
                m = json.load(open(os.path.join(dp, f)))
                out.append({"name": name, "size": sum(l["size"] for l in m.get("layers", [])) + m["config"]["size"]})
    return out


def _open(url, headers, timeout=60):
    return urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=timeout)


def _fetch_blob(src_url: str, headers: dict, dest: str, digest: str, size: int | None, log=lambda m: None, pace=None):
    part = dest + ".part"
    done = os.path.getsize(part) if os.path.exists(part) else 0
    h = hashlib.sha256()
    if done:  # resume: re-hash what we already have
        with open(part, "rb") as fh:
            for c in iter(lambda: fh.read(1 << 20), b""):
                h.update(c)
    hdrs = dict(headers)
    if done:
        hdrs["Range"] = f"bytes={done}-"
    with _open(src_url, hdrs, 120) as r, open(part, "ab" if done else "wb") as out:
        if done and r.status != 206:  # server ignored Range: restart
            out.close(); os.remove(part); return _fetch_blob(src_url, headers, dest, digest, size, log, pace)
        for c in iter(lambda: r.read(256 << 10 if pace else 1 << 20), b""):
            h.update(c); out.write(c)
            if pace:
                pace(len(c))
    if "sha256-" + h.hexdigest() != digest:
        os.remove(part)
        raise ValueError(f"checksum mismatch for {digest[:19]}")
    os.replace(part, dest)


def pull_registry(store: str, name: str, log=lambda m: None) -> None:
    ns, n, tag = parse(name)
    mraw = _open(f"{REG}/v2/{ns}/{n}/manifests/{tag}", {"Accept": "application/vnd.docker.distribution.manifest.v2+json"}).read()
    m = json.loads(mraw)
    os.makedirs(os.path.join(store, "blobs"), exist_ok=True)
    for d in _digests(m):
        dest = os.path.join(store, "blobs", d.replace(":", "-"))
        if not os.path.isfile(dest):
            log(f"pull {name}: {d[:19]}")
            _fetch_blob(f"{REG}/v2/{ns}/{n}/blobs/{d}", {}, dest, d.replace(":", "-"), None, log)
    mp = manifest_path(store, name)
    os.makedirs(os.path.dirname(mp), exist_ok=True)
    tmp = mp + ".tmp"
    open(tmp, "wb").write(mraw)
    os.replace(tmp, mp)


def pull_site(store: str, name: str, site_url: str, token: str, log=lambda m: None, pace=None) -> None:
    """Node side: copy a model from the site cache (LAN) - never from the internet."""
    hdr = {"Authorization": f"Bearer {token}"}
    mraw = _open(f"{site_url}/site/models/manifest?name={urllib.request.quote(name)}", hdr).read()
    m = json.loads(mraw)
    os.makedirs(os.path.join(store, "blobs"), exist_ok=True)
    for d in _digests(m):
        fn = d.replace(":", "-")
        dest = os.path.join(store, "blobs", fn)
        if not os.path.isfile(dest):
            log(f"fetch {name}: {fn[:19]}")
            _fetch_blob(f"{site_url}/site/models/blob/{fn}", hdr, dest, fn, None, log, pace)
    mp = manifest_path(store, name)
    os.makedirs(os.path.dirname(mp), exist_ok=True)
    open(mp + ".tmp", "wb").write(mraw)
    os.replace(mp + ".tmp", mp)
