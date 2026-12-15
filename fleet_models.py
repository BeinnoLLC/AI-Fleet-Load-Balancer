"""Ollama model store helpers (stdlib): pull from the public registry into a store, serve manifests/blobs to
site nodes, and fetch from the site cache into a node's store. Layout = Ollama's own:
  <store>/blobs/sha256-<hex>     <store>/manifests/registry.ollama.ai/<ns>/<name>/<tag>
Names with a registry host (Ollama's Hugging Face form, e.g. hf.co/unsloth/Qwen3-8B-GGUF:UD-Q4_K_XL) keep their
case and live under manifests/<host>/<ns>/<name>/<tag>; newer Ollama writes manifests-v2/<host>/... instead, so
lookups try both trees (v2 first, as Ollama does) and new copies are written to the legacy tree, which every Ollama
version reads.
Every blob is sha256-verified against its digest (the file name) before it becomes visible."""
from __future__ import annotations

import hashlib
import json
import os
import re
import urllib.request

REG = "https://registry.ollama.ai"
DEFAULT_HOST = "registry.ollama.ai"
V2_DEFAULT_HOST = "ollama.com"          # Ollama's manifests-v2 tree spells the public registry this way
DIGEST_RE = re.compile(r"^sha256-[0-9a-f]{64}$")
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*(/[a-z0-9][a-z0-9._-]*)?(:[A-Za-z0-9._-]+)?$")
# host/namespace/model[:tag]; the host needs a dot (hf.co, huggingface.co); no ports, no path traversal
HOST_NAME_RE = re.compile(r"^(?P<host>[a-z0-9][a-z0-9-]*(?:\.[a-z0-9][a-z0-9-]*)+)/(?P<ns>[A-Za-z0-9][A-Za-z0-9._-]*)/"
                          r"(?P<model>[A-Za-z0-9][A-Za-z0-9._-]*)(?::(?P<tag>[A-Za-z0-9][A-Za-z0-9._-]*))?$")


def parse_ref(name: str) -> tuple[str, str, str, str]:
    """-> (host, namespace, model, tag). 'qwen3:4b' -> ('registry.ollama.ai', 'library', 'qwen3', '4b');
    'hf.co/unsloth/Qwen3-8B-GGUF:UD-Q4_K_XL' -> ('hf.co', 'unsloth', 'Qwen3-8B-GGUF', 'UD-Q4_K_XL')."""
    m = HOST_NAME_RE.match(name or "")
    if m:
        host = m.group("host")
        if host in (DEFAULT_HOST, V2_DEFAULT_HOST):
            host = DEFAULT_HOST
        return host, m.group("ns"), m.group("model"), m.group("tag") or "latest"
    if not NAME_RE.match(name or ""):
        raise ValueError(f"bad model name {name!r}")
    base, _, tag = name.partition(":")
    ns, _, n = base.rpartition("/")
    return DEFAULT_HOST, ns or "library", n, tag or "latest"


def parse(name: str) -> tuple[str, str, str]:
    """-> (namespace, model, tag) for public-registry names (old API; see parse_ref for host names)."""
    _, ns, n, tag = parse_ref(name)
    return ns, n, tag


def manifest_candidates(store: str, name: str) -> list:
    """Where Ollama may keep this name's manifest, in lookup order (the legacy-tree path is the write path)."""
    host, ns, n, tag = parse_ref(name)
    legacy = os.path.join(store, "manifests", host, ns, n, tag)
    v2 = os.path.join(store, "manifests-v2", V2_DEFAULT_HOST if host == DEFAULT_HOST else host, ns, n, tag)
    return [legacy, v2] if host == DEFAULT_HOST else [v2, legacy]


def write_path(store: str, name: str) -> str:
    host, ns, n, tag = parse_ref(name)
    return os.path.join(store, "manifests", host, ns, n, tag)


def manifest_path(store: str, name: str) -> str:
    """The first manifest file that exists for this name, else the legacy-tree path (where a copy is written)."""
    cands = manifest_candidates(store, name)
    return next((p for p in cands if os.path.isfile(p)), write_path(store, name))


def have(store: str, name: str) -> bool:
    try:
        m = json.load(open(manifest_path(store, name)))
    except (OSError, ValueError):
        return False
    return all(os.path.isfile(os.path.join(store, "blobs", d.replace(":", "-"))) for d in _digests(m))


def display_name(host: str, ns: str, n: str, tag: str) -> str:
    if host in (DEFAULT_HOST, V2_DEFAULT_HOST):
        return f"{n}:{tag}" if ns == "library" else f"{ns}/{n}:{tag}"
    return f"{host}/{ns}/{n}:{tag}"


def _digests(m: dict) -> list:
    return [m["config"]["digest"]] + [l["digest"] for l in m.get("layers", [])]


def local_models(store: str) -> list:
    out, seen = [], set()
    for tree in ("manifests", "manifests-v2"):
        top = os.path.join(store, tree)
        for dp, _, files in os.walk(top):
            for f in files:
                rel = os.path.relpath(os.path.join(dp, f), top).split(os.sep)
                if len(rel) != 4 or f.endswith(".tmp"):
                    continue
                try:
                    name = display_name(*rel)
                    parse_ref(name)
                except ValueError:
                    continue
                if name in seen or not have(store, name):
                    continue
                seen.add(name)
                m = json.load(open(manifest_path(store, name)))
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


def registry_base(name: str) -> tuple[str, str]:
    """-> (base URL of the name's registry, '<ns>/<model>') for the /v2 API."""
    host, ns, n, _ = parse_ref(name)
    return (REG if host == DEFAULT_HOST else f"https://{host}"), f"{ns}/{n}"


def pull_registry(store: str, name: str, log=lambda m: None) -> None:
    base, repo = registry_base(name)
    tag = parse_ref(name)[3]
    mraw = _open(f"{base}/v2/{repo}/manifests/{tag}", {"Accept": "application/vnd.docker.distribution.manifest.v2+json"}).read()
    m = json.loads(mraw)
    os.makedirs(os.path.join(store, "blobs"), exist_ok=True)
    for d in _digests(m):
        dest = os.path.join(store, "blobs", d.replace(":", "-"))
        if not os.path.isfile(dest):
            log(f"pull {name}: {d[:19]}")
            _fetch_blob(f"{base}/v2/{repo}/blobs/{d}", {}, dest, d.replace(":", "-"), None, log)
    mp = write_path(store, name)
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
    mp = write_path(store, name)
    os.makedirs(os.path.dirname(mp), exist_ok=True)
    open(mp + ".tmp", "wb").write(mraw)
    os.replace(mp + ".tmp", mp)
