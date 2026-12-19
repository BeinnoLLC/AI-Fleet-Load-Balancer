#!/usr/bin/env python3
"""Model hub: download and update models ONCE on a shared NAS folder, then copy them to the hosts over the network.

The hub is a plain Ollama model store (blobs/ + manifests/) on the NAS, reached over SSH. Hosts never mount the NAS.
  seed  [--from-store PATH] [ref...]   copy models from a local Ollama store into the hub (default: models in models.txt)
  pull  ref...                         inventory the hub, download only missing refs with a private staging Ollama, then seed it
  sync  HOST [--dry-run] [ref...]      hub -> HOST's own OLLAMA_MODELS: missing blobs first, manifests last
  fits HOST ref                        exit 1 when the hub proves ref is too big for HOST
  status [HOST]                        what the hub (and HOST) hold of models.txt
  collections --config hub.yaml        plain-file sets (ComfyUI checkpoints, voice models...): hub subfolder -> per-host folders
  discover [--root R] [--host H]       read-only: list likely ComfyUI / voice model folders with sizes
  requests --config hub.yaml           run the install requests queued by the dashboard (hub-install-requests.json)

Rules (tested): every blob is checked against sha256 of its digest name; data lands in <store>/.model-hub-part/ and is renamed into place only
after the check; a model's manifest is written only after all its blobs verified; nothing on a host or the hub is ever deleted (bar our own
failed .part file); a model whose size does not fit the host's VRAM (file*1.2 + 1.5 GB <= VRAM) is skipped. Transfers stream over ssh through
this machine (hub --ssh--> here --ssh--> host) and resume from the .part size, so no host needs a key to the NAS and no NFS mount is involved.

Config (environment, usually fleet/fleet.env):
  FLEET_MODEL_HUB      user@nas:/path/to/share   (or a local directory)
  FLEET_MODEL_STORES   "HOST=/path/to/OLLAMA_MODELS;HOST2=/path ..."  (';'-separated, paths may hold spaces)
  FLEET_HOST_VRAM_GB   "HOST=24 HOST2=16"        largest single GPU per host (default: no filter)
  FLEET_USER, FLEET_SSH_KEY                       ssh user/key for the hosts
"""
import argparse
import datetime
import fnmatch
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

PART = ".model-hub-part"
GB = 1e9
CHUNK = 1 << 20
LOCAL_NAMES = {"", "local", "localhost", "127.0.0.1", "::1"}
PULL_ATTEMPTS = 3
PULL_RETRY_DELAYS = (2, 8)
# A local fine-tune cannot be fetched from a public registry. An NAS update
# should still complete the rest of the catalogue and report this as manual-only.
MANUAL_ONLY_REFS = {"medianet-fleet-helper:4b"}


# ----------------------------------------------------------------------------------------------- names and manifests
def parse_ref(ref: str):
    """'qwen3:14b' -> ('registry.ollama.ai', 'library/qwen3', '14b'); 'hf.co/unsloth/X-GGUF:UD-Q4_K_XL' -> ('hf.co', 'unsloth/X-GGUF', 'UD-Q4_K_XL')."""
    ref = ref.strip()
    tag = "latest"
    if ":" in ref.rsplit("/", 1)[-1]:
        ref, tag = ref.rsplit(":", 1)
    parts = ref.split("/")
    if len(parts) >= 2 and ("." in parts[0] or ":" in parts[0]) and parts[0] != "library":
        host, rest = parts[0], parts[1:]
    else:
        host, rest = "registry.ollama.ai", parts
    if host == "registry.ollama.ai" and len(rest) == 1:
        rest = ["library"] + rest
    if not rest or not all(rest) or not tag or any(c in ref + tag for c in " \t\n\\") or ".." in ref + tag:
        raise ValueError(f"bad model reference: {ref!r}")
    return host, "/".join(rest), tag


def manifest_rel(ref: str) -> str:
    host, path, tag = parse_ref(ref)
    return f"manifests/{host}/{path}/{tag}"


def blob_name(digest: str) -> str:
    return digest.replace(":", "-")


def digest_hex(digest: str) -> str:
    algo, _, hexd = digest.partition(":")
    if algo != "sha256" or not re.fullmatch(r"[0-9a-f]{64}", hexd):
        raise ValueError(f"unsupported digest {digest!r}")
    return hexd


def manifest_blobs(text: str):
    """[(digest, size)] for the config and every layer of a manifest document."""
    doc = json.loads(text)
    out = []
    for item in [doc.get("config")] + list(doc.get("layers") or []):
        if isinstance(item, dict) and item.get("digest"):
            digest_hex(item["digest"])
            out.append((item["digest"], int(item.get("size") or 0)))
    seen, uniq = set(), []
    for d, s in out:
        if d not in seen:
            seen.add(d)
            uniq.append((d, s))
    return uniq


def model_gb(text: str) -> float:
    return sum(s for _, s in manifest_blobs(text)) / GB


def fits(size_gb: float, vram_gb) -> bool:
    """Fleet rule: file * 1.2 + 1.5 GB must fit the biggest GPU. No VRAM figure = no filter."""
    return vram_gb is None or size_gb * 1.2 + 1.5 <= float(vram_gb) + 1e-9


def read_models(path) -> list:
    out = []
    for line in Path(path).read_text().splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            out.append(line)
    return out


# ----------------------------------------------------------------------------------------------- nodes (local dir or ssh dir)
class Node:
    """A store location: a local directory, or user@host:/dir reached over ssh. Only the few primitives the hub needs."""

    def __init__(self, spec: str, ssh_opts=None):
        self.spec = spec
        m = re.match(r"^(?:(?P<user>[^@/\s]+)@)?(?P<host>[^:/\s]+):(?P<path>/.*)$", spec)
        if m and m.group("host") not in LOCAL_NAMES and not os.path.isdir(spec):
            self.host = (m.group("user") + "@" if m.group("user") else "") + m.group("host")
            self.root = m.group("path")
        else:
            self.host, self.root = None, spec
        self.ssh_opts = ssh_opts or []

    def __repr__(self):
        return self.spec

    def with_root(self, root: str):
        """The same machine, another directory."""
        n = Node.__new__(Node)
        n.spec, n.host, n.root, n.ssh_opts = (f"{self.host}:{root}" if self.host else root), self.host, root, self.ssh_opts
        return n

    def argv(self, cmd):
        if self.host is None:
            return list(cmd)
        return ["ssh", *self.ssh_opts, self.host, shlex.join(cmd)]

    def run(self, cmd, **kw):
        return subprocess.run(self.argv(cmd), capture_output=True, text=True, **kw)

    def p(self, rel: str) -> str:
        return self.root.rstrip("/") + "/" + rel

    def size(self, rel):
        r = self.run(["stat", "-c", "%s", "--", self.p(rel)])
        return int(r.stdout.strip()) if r.returncode == 0 and r.stdout.strip().isdigit() else None

    def read_text(self, rel):
        r = self.run(["cat", "--", self.p(rel)])
        return r.stdout if r.returncode == 0 else None

    def sha256(self, rel):
        r = self.run(["sha256sum", "--", self.p(rel)])
        return r.stdout.split()[0] if r.returncode == 0 and r.stdout.split() else None

    def mkdir(self, rel):
        r = self.run(["mkdir", "-p", "--", self.p(rel)])
        if r.returncode:
            raise RuntimeError(f"mkdir {self.p(rel)}: {r.stderr.strip()}")

    def move(self, src_rel, dst_rel):
        self.mkdir(os.path.dirname(dst_rel) or ".")
        r = self.run(["mv", "-f", "--", self.p(src_rel), self.p(dst_rel)])
        if r.returncode:
            raise RuntimeError(f"mv {src_rel}: {r.stderr.strip()}")

    def remove_part(self, rel):
        if rel.startswith(PART + "/"):                      # only ever our own temp files
            self.run(["rm", "-f", "--", self.p(rel)])

    def write_text(self, rel, text):
        self.mkdir(os.path.dirname(rel))
        p = subprocess.Popen(self.argv(["sh", "-c", 'cat > "$1"', "sh", self.p(rel)]), stdin=subprocess.PIPE)
        p.communicate(text.encode())
        if p.returncode:
            raise RuntimeError(f"write {rel} failed")

    def reader(self, rel, offset=0):
        cmd = ["tail", "-c", f"+{offset + 1}", "--", self.p(rel)] if offset else ["cat", "--", self.p(rel)]
        return subprocess.Popen(self.argv(cmd), stdout=subprocess.PIPE)

    def writer(self, rel, append=False):
        return subprocess.Popen(self.argv(["sh", "-c", 'cat >> "$1"' if append else 'cat > "$1"', "sh", self.p(rel)]), stdin=subprocess.PIPE)


def copy_blob(src: Node, dst: Node, digest: str, size: int, log=print):
    """Stream one blob src -> dst .part (resuming), verify sha256 at dst, then rename into blobs/. Returns bytes moved."""
    name = blob_name(digest)
    part = f"{PART}/{name}"
    dst.mkdir(PART)
    have = dst.size(part) or 0
    if have > size:
        dst.remove_part(part)
        have = 0
    moved = 0
    if have < size:
        rd, wr = src.reader(f"blobs/{name}", have), dst.writer(part, append=have > 0)
        while True:
            chunk = rd.stdout.read(CHUNK)
            if not chunk:
                break
            wr.stdin.write(chunk)
            moved += len(chunk)
        wr.stdin.close()
        rd.stdout.close()
        if rd.wait() or wr.wait():
            raise RuntimeError(f"transfer of {name} failed after {moved} bytes (kept as .part, will resume)")
    got = dst.sha256(part)
    if got != digest_hex(digest):
        dst.remove_part(part)
        raise RuntimeError(f"sha256 mismatch for {name}: got {got}, want {digest_hex(digest)}; part removed")
    dst.move(part, f"blobs/{name}")
    return moved


# ----------------------------------------------------------------------------------------------- planning and syncing
def blob_ok(node: Node, digest: str, size: int) -> bool:
    rel = "blobs/" + blob_name(digest)
    actual = node.size(rel)
    if actual == size:
        return True
    # Some registry manifests declare a slightly stale size for tiny config
    # blobs. The digest is authoritative when the size does not match.
    return actual is not None and node.sha256(rel) == digest_hex(digest)


def fetch_registry_manifest(ref: str, timeout=20) -> str:
    """Fetch an Ollama manifest without downloading any layers."""
    _host, path, tag = parse_ref(ref)
    url = f"https://registry.ollama.ai/v2/{path}/manifests/{tag}"
    req = urllib.request.Request(url, headers={
        "Accept": "application/vnd.docker.distribution.manifest.v2+json,application/vnd.oci.image.manifest.v1+json",
    })
    with urllib.request.urlopen(req, timeout=timeout) as response:
        text = response.read().decode("utf-8")
    manifest_blobs(text)
    return text


def hydrate_manifest(hub: Node, ref: str, text: str) -> bool:
    """Install a downloaded manifest only when every referenced blob is already present."""
    try:
        blobs = manifest_blobs(text)
    except (ValueError, TypeError, json.JSONDecodeError):
        return False
    if any(not blob_ok(hub, digest, size) for digest, size in blobs):
        return False
    hub.write_text(manifest_rel(ref), text)
    return True


def plan_models(src: Node, dst: Node, refs, vram_gb=None):
    """For each ref: what to do. Entries: {ref, state, size_gb, missing:[(digest,size)], reason}. Read-only."""
    plan = []
    for ref in refs:
        try:
            rel = manifest_rel(ref)
        except ValueError as e:
            plan.append({"ref": ref, "state": "invalid", "reason": str(e), "missing": [], "size_gb": None})
            continue
        text = src.read_text(rel)
        if text is None:
            plan.append({"ref": ref, "state": "not-in-source", "reason": f"no manifest at {src}", "missing": [], "size_gb": None})
            continue
        try:
            blobs = manifest_blobs(text)
        except (ValueError, TypeError) as e:
            plan.append({"ref": ref, "state": "invalid", "reason": f"bad manifest: {e}", "missing": [], "size_gb": None})
            continue
        gb = sum(s for _, s in blobs) / GB
        if not fits(gb, vram_gb):
            plan.append({"ref": ref, "state": "too-big", "reason": f"{gb:.1f} GB x1.2+1.5 > {vram_gb} GB VRAM", "missing": [], "size_gb": gb})
            continue
        missing = [(d, s) for d, s in blobs if not blob_ok(dst, d, s)]
        same = dst.read_text(rel) == text
        state = "present" if not missing and same else ("manifest-only" if not missing else "copy")
        plan.append({"ref": ref, "state": state, "missing": missing, "size_gb": gb, "manifest": text, "rel": rel, "reason": ""})
    return plan


def apply_plan(src: Node, dst: Node, plan, dry=False, log=print):
    """Blobs of every model first (smaller models first), then manifests last. Never deletes. Returns a result summary."""
    res = {"copied_blobs": 0, "bytes": 0, "manifests": [], "failed": [], "skipped": []}
    todo = sorted([p for p in plan if p["state"] in ("copy", "manifest-only")], key=lambda p: p["size_gb"])
    for p in plan:
        if p["state"] not in ("copy", "manifest-only", "present"):
            res["skipped"].append((p["ref"], p["state"], p["reason"]))
    done_blobs, bad = set(), set()
    for p in todo:
        for d, s in p["missing"]:
            if dry:
                log(f"  would copy {blob_name(d)[:23]}.. {s / GB:.2f} GB  ({p['ref']})")
                continue
            if d in done_blobs:
                continue
            try:
                t = time.time()
                moved = copy_blob(src, dst, d, s, log)
                res["copied_blobs"] += 1
                res["bytes"] += moved
                done_blobs.add(d)
                log(f"  copied {blob_name(d)[:23]}.. {s / GB:.2f} GB in {time.time() - t:.0f}s ({p['ref']})")
            except Exception as e:  # noqa: BLE001
                bad.add(p["ref"])
                res["failed"].append((p["ref"], str(e)))
                log(f"  FAILED {p['ref']}: {e}")
                break
    for p in todo:                                          # manifests last, only when every blob of the model is in place
        if p["ref"] in bad:
            continue
        if dry:
            log(f"  would write manifest {p['rel']}")
            continue
        if all(blob_ok(dst, d, s) for d, s in blob_ok_list(p)):
            tmp = f"{PART}/manifest-{hashlib.sha1(p['ref'].encode()).hexdigest()[:12]}"
            dst.write_text(tmp, p["manifest"])
            dst.move(tmp, p["rel"])
            res["manifests"].append(p["ref"])
            log(f"  manifest {p['ref']}")
        else:
            res["failed"].append((p["ref"], "a blob is still missing; manifest not written"))
    return res


def blob_ok_list(p):
    return manifest_blobs(p["manifest"])



# ----------------------------------------------------------------------------------------------- collections (plain files)
def list_files(node: Node, include=None):
    """{relpath: size} of the regular files under node.root. Read-only. Skips our .part dir, dot-files and symlinks."""
    r = node.run(["find", node.root, "-type", "f", "-not", "-path", "*/" + PART + "/*", "-printf", "%s\\t%P\\0"])
    out = {}
    if r.returncode not in (0, 1) and not r.stdout:
        return out
    for item in r.stdout.split("\0"):
        size, _, rel = item.partition("\t")
        if not rel or not size.isdigit() or ".." in rel.split("/") or any(p.startswith(".") for p in rel.split("/")):
            continue
        if include and not any(fnmatch.fnmatch(rel, g) or fnmatch.fnmatch(os.path.basename(rel), g) for g in include):
            continue
        out[rel] = int(size)
    return out


def plan_collection(src: Node, dst: Node, include=None, overwrite=False):
    """Read-only plan. Entries {rel, size, state, reason, src_sha}: state is missing | present | changed | conflict.
    'changed' (sha differs) is acted on only with overwrite; otherwise it is reported as 'conflict' and left untouched."""
    have_dst = list_files(dst)
    plan = []
    for rel, size in sorted(list_files(src, include).items()):
        if rel not in have_dst:
            plan.append({"rel": rel, "size": size, "state": "missing", "reason": ""})
            continue
        if have_dst[rel] == size:
            a, b = src.sha256(rel), dst.sha256(rel)
            if a and a == b:
                plan.append({"rel": rel, "size": size, "state": "present", "reason": ""})
                continue
        plan.append({"rel": rel, "size": size, "state": "changed" if overwrite else "conflict",
                     "reason": "differs from the hub copy" + ("" if overwrite else "; kept (overwrite is off)")})
    return plan


def copy_file(src: Node, dst: Node, rel: str, size: int, want_sha: str):
    """Stream src/rel -> dst/.model-hub-part/<flat name> (resuming), verify sha256 at dst, rename into place. Returns bytes moved."""
    part = f"{PART}/" + hashlib.sha1(rel.encode()).hexdigest()[:16] + "-" + os.path.basename(rel)[:80]
    dst.mkdir(PART)
    have = dst.size(part) or 0
    if have > size:
        dst.remove_part(part)
        have = 0
    moved = 0
    if have < size:
        rd, wr = src.reader(rel, have), dst.writer(part, append=have > 0)
        while True:
            chunk = rd.stdout.read(CHUNK)
            if not chunk:
                break
            wr.stdin.write(chunk)
            moved += len(chunk)
        wr.stdin.close()
        rd.stdout.close()
        if rd.wait() or wr.wait():
            raise RuntimeError(f"transfer of {rel} failed after {moved} bytes (kept as .part, will resume)")
    got = dst.sha256(part)
    if got != want_sha:
        dst.remove_part(part)
        raise RuntimeError(f"sha256 mismatch for {rel}: got {got}, want {want_sha}; part removed")
    dst.move(part, rel)
    return moved


def sync_collection(src: Node, dst: Node, include=None, overwrite=False, dry=False, log=print, today=None):
    """Copy missing/changed files hub -> host. Never deletes. A differing file is replaced only with overwrite=True, and the old
    one is first MOVED to <name>.bak-<date> (kept). Returns {copied, bytes, backed_up, conflicts, failed, present}."""
    today = today or datetime.date.today().isoformat()
    res = {"copied": [], "bytes": 0, "backed_up": [], "conflicts": [], "failed": [], "present": 0}
    for p in plan_collection(src, dst, include, overwrite):
        rel = p["rel"]
        if p["state"] == "present":
            res["present"] += 1
            continue
        if p["state"] == "conflict":
            res["conflicts"].append(rel)
            log(f"  conflict {rel}: {p['reason']}")
            continue
        if dry:
            log(f"  would {'replace' if p['state'] == 'changed' else 'copy'} {rel} ({p['size'] / GB:.3f} GB)")
            continue
        try:
            want = src.sha256(rel)
            if not want:
                raise RuntimeError(f"cannot read {rel} on the hub")
            if p["state"] == "changed":
                bak = f"{rel}.bak-{today}"
                n = 1
                while dst.size(bak) is not None:               # never clobber an older backup either
                    n += 1
                    bak = f"{rel}.bak-{today}-{n}"
                dst.move(rel, bak)
                res["backed_up"].append(bak)
                log(f"  kept old file as {bak}")
            res["bytes"] += copy_file(src, dst, rel, p["size"], want)
            res["copied"].append(rel)
            log(f"  copied {rel} ({p['size'] / GB:.3f} GB)")
        except Exception as e:  # noqa: BLE001
            res["failed"].append((rel, str(e)))
            log(f"  FAILED {rel}: {e}")
    return res


# ----------------------------------------------------------------------------------------------- discover (read-only)
# Folders worth syncing, relative to a root (also tried one level down, e.g. root=/home -> /home/<user>/ComfyUI).
DISCOVER_DIRS = {
    "comfyui": ["ComfyUI/models", "comfyui/models"],
    "voice": ["piper/voices", "piper", "piper-voices", "xtts", "XTTS", "tts", "coqui", "TTS", "kokoro", "bark", "whisper", "voices",
              ".local/share/tts", ".local/share/piper"],
}
DISCOVER_MAX_FILES = 200000


def _dir_size(path: str, cap=DISCOVER_MAX_FILES):
    """(bytes, files, truncated): read-only walk, symlinks not followed, capped."""
    total = files = 0
    for dp, dn, fn in os.walk(path, followlinks=False):
        for f in fn:
            try:
                st = os.lstat(os.path.join(dp, f))
            except OSError:
                continue
            if os.path.islink(os.path.join(dp, f)):
                continue
            total += st.st_size
            files += 1
            if files >= cap:
                return total, files, True
    return total, files, False


def discover(root: str):
    """Likely ComfyUI / voice model folders under `root`. Only reads (listdir/lstat). Returns [{kind, path, size_bytes, files, truncated}].
    ComfyUI/models is expanded to its subfolders (checkpoints, loras, vae...), each listed with its own size."""
    root = os.path.abspath(root)
    bases = [root]
    try:
        for e in sorted(os.scandir(root), key=lambda e: e.name):
            if e.is_dir(follow_symlinks=False) and not e.name.startswith("."):
                bases.append(e.path)
    except OSError:
        pass
    found, seen = [], set()
    for base in bases:
        for kind, rels in DISCOVER_DIRS.items():
            for rel in rels:
                path = os.path.normpath(os.path.join(base, rel))
                if path in seen or not os.path.isdir(path):
                    continue
                seen.add(path)
                subs = []
                if kind == "comfyui":
                    try:
                        subs = sorted(e.path for e in os.scandir(path) if e.is_dir(follow_symlinks=False))
                    except OSError:
                        subs = []
                for p in (subs or [path]):
                    if p in seen and p != path:
                        continue
                    seen.add(p)
                    size, files, trunc = _dir_size(p)
                    found.append({"kind": kind, "path": p, "size_bytes": size, "files": files, "truncated": trunc})
    return found


def format_discovery(rows) -> str:
    if not rows:
        return "nothing found"
    return "\n".join(f"{r['kind']:8} {r['size_bytes'] / GB:8.2f} GB {r['files']:6} files{'+' if r['truncated'] else ' '} {r['path']}" for r in rows)


# ----------------------------------------------------------------------------------------------- install requests (dashboard -> runner)
REQUEST_STATES = ("queued", "running", "done", "failed")


def _requests_lock(path):
    import fcntl
    os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
    fh = open(str(path) + ".lock", "w")
    fcntl.flock(fh, fcntl.LOCK_EX)
    return fh


def read_requests(path):
    try:
        doc = json.loads(Path(path).read_text())
        return doc if isinstance(doc, list) else []
    except (OSError, ValueError):
        return []


def _write_requests(path, rows):
    tmp = f"{path}.tmp{os.getpid()}"
    Path(tmp).write_text(json.dumps(rows, indent=1))
    os.replace(tmp, path)


def queue_request(path, ref: str, host: str, by: str = "admin"):
    """Append an install request (state=queued) unless the same ref+host is already queued/running. Returns (request, created)."""
    parse_ref(ref)
    path = str(path)
    fh = _requests_lock(path)
    try:
        rows = read_requests(path)
        for r in rows:
            if r.get("model") == ref and r.get("host") == host and r.get("state") in ("queued", "running"):
                return r, False
        req = {"id": hashlib.sha1(f"{ref}|{host}|{time.time()}".encode()).hexdigest()[:12], "model": ref, "host": host,
               "state": "queued", "by": by, "queued_at": time.time()}
        rows.append(req)
        _write_requests(path, rows[-500:])
        return req, True
    finally:
        fh.close()


def update_request(path, rid: str, **fields):
    path = str(path)
    fh = _requests_lock(path)
    try:
        rows = read_requests(path)
        for r in rows:
            if r.get("id") == rid:
                r.update(fields)
        _write_requests(path, rows)
    finally:
        fh.close()


# ----------------------------------------------------------------------------------------------- config helpers
def kv_map(raw: str, sep=None):
    out = {}
    for item in (raw.split(";") if sep == ";" else raw.split()):
        if "=" in item:
            k, v = item.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def ssh_opts(fallback=False):
    configured = os.environ.get("FLEET_SSH_KEY")
    if configured:
        keys = [configured]
    elif fallback:
        keys = [x.strip() for x in os.environ.get(
            "FLEET_SSH_KEY_FALLBACK", "~/.ssh/id_fleet,~/.ssh/id_rsa,~/.ssh/id_ed25519"
        ).split(",") if x.strip()]
        keys = [os.path.expanduser(x) for x in keys]
    else:
        keys = [os.path.expanduser("~/.ssh/id_fleet")]
    o = ["-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new",
         "-o", "IdentitiesOnly=yes", "-o", "ConnectTimeout=10"]
    ident = [arg for key in keys if key and os.path.exists(key) for arg in ("-i", key)]
    return ident + o


def hub_ssh_opts():
    return ssh_opts(fallback=True)


def host_node(host: str) -> Node:
    stores = kv_map(os.environ.get("FLEET_MODEL_STORES", ""), ";")
    if host not in stores:
        raise SystemExit(f"no store path for {host}: set FLEET_MODEL_STORES=\"{host}=/path/to/OLLAMA_MODELS\"")
    local = host in LOCAL_NAMES or host in (subprocess.run(["hostname", "-I"], capture_output=True, text=True).stdout.split())
    user = os.environ.get("FLEET_USER") or os.environ.get("USER", "")
    return Node(stores[host] if local else f"{user}@{host}:{stores[host]}", ssh_opts())


def hub_node() -> Node:
    spec = os.environ.get("FLEET_MODEL_HUB")
    if not spec:
        raise SystemExit("FLEET_MODEL_HUB is not set (user@nas:/path/to/share)")
    return Node(spec, hub_ssh_opts())


def default_models():
    """The active models.txt: the dashboard's state copy when it exists, else fleet/models.txt (host_models.active_path)."""
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
        import host_models
        return read_models(host_models.active_path("models.txt"))
    except ImportError:
        return read_models(Path(__file__).resolve().parent / "models.txt")


def enabled_for(machine, refs):
    """refs minus the models fleet/host-models.json disables on `machine` (a machine name, or a host IP from FLEET_HOST_MACHINES).

    Fails open: if host_models cannot be imported or read, every ref stays. Only narrows what is copied; nothing is ever deleted."""
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
        import host_models
        return host_models.enabled_models(machine, refs)
    except Exception:  # noqa: BLE001
        return list(refs)


def pins_for(machine) -> dict:
    """{normalised ref: digest} pinned on `machine` in fleet/host-models.json; {} when unknown (fails open)."""
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
        import host_models
        return host_models.pins_for(machine)
    except Exception:  # noqa: BLE001
        return {}


def apply_pins(machine, plan, pins=None):
    """A pinned model is never updated on that machine: copy / manifest-only becomes "pinned" unless the source's
    manifest IS the pinned digest. Plan entries are changed in place and returned. Nothing is deleted."""
    pins = pins_for(machine) if pins is None else pins
    if not pins:
        return plan
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
        from host_models import norm as hm_norm
    except Exception:  # noqa: BLE001
        hm_norm = lambda r: r.lower() if ":" in r.rsplit("/", 1)[-1] else r.lower() + ":latest"   # noqa: E731
    for p in plan:
        pin = pins.get(hm_norm(p["ref"]))
        if not pin or p["state"] not in ("copy", "manifest-only"):
            continue
        src = "sha256:" + hashlib.sha256(p["manifest"].encode("utf-8")).hexdigest() if p.get("manifest") else None
        if src != pin:
            p["state"], p["reason"] = "pinned", f"pinned at {pin[:19]} on this machine (source is {str(src)[:19]}): not updated"
    return plan


# ----------------------------------------------------------------------------------------------- commands
def cmd_seed(a, log=print):
    hub = hub_node()
    store = Node(a.from_store, ssh_opts())
    refs = a.refs or default_models()
    plan = plan_models(store, hub, refs)
    for p in plan:
        log(f"{p['ref']}: {p['state']}" + (f" ({p['size_gb']:.1f} GB)" if p.get("size_gb") else "") + (f" {p['reason']}" if p["reason"] else ""))
    res = apply_plan(store, hub, plan, dry=a.dry_run, log=log)
    log(json.dumps({k: (v if not isinstance(v, list) else len(v)) for k, v in res.items()}))
    return 1 if res["failed"] else 0


def cmd_sync(a, log=print):
    hub, host = hub_node(), host_node(a.host)
    vram = kv_map(os.environ.get("FLEET_HOST_VRAM_GB", "")).get(a.host)
    refs = a.refs or enabled_for(a.host, default_models())     # explicit refs are an operator's choice; the default set honours host-models.json
    plan = apply_pins(a.host, plan_models(hub, host, refs, float(vram) if vram else None))
    for p in plan:
        log(f"[{a.host}] {p['ref']}: {p['state']}" + (f" ({p['size_gb']:.1f} GB)" if p.get("size_gb") else "") + (f" - {p['reason']}" if p["reason"] else ""))
    res = apply_plan(hub, host, plan, dry=a.dry_run, log=lambda s: log(f"[{a.host}]{s}"))
    log(f"[{a.host}] " + json.dumps({"copied_blobs": res["copied_blobs"], "gb": round(res["bytes"] / GB, 2), "manifests": len(res["manifests"]),
                                    "failed": len(res["failed"]), "skipped": len(res["skipped"])}))
    return 1 if res["failed"] else 0


def cmd_status(a, log=print):
    hub = hub_node()
    host = host_node(a.host) if a.host else None
    vram = kv_map(os.environ.get("FLEET_HOST_VRAM_GB", "")).get(a.host or "")
    for ref in default_models():
        t = hub.read_text(manifest_rel(ref))
        row = f"{ref}: hub={'yes' if t else 'NO'}"
        if t and host:
            gb = model_gb(t)
            row += f" ({gb:.1f} GB) host={'yes' if host.read_text(manifest_rel(ref)) == t else 'no'} fits={'yes' if fits(gb, float(vram) if vram else None) else 'no'}"
        log(row)
    return 0


def cmd_fits(a, log=print):
    """Exit 1 only when the hub's manifest proves the model is too big for HOST (used by fleet-sync to skip the internet fallback); unknown = fits."""
    vram = kv_map(os.environ.get("FLEET_HOST_VRAM_GB", "")).get(a.host)
    if not vram or not os.environ.get("FLEET_MODEL_HUB"):
        return 0
    try:
        t = hub_node().read_text(manifest_rel(a.ref))
        return 0 if t is None or fits(model_gb(t), float(vram)) else 1
    except Exception:  # noqa: BLE001
        return 0


def pull_ref(ref: str, env, log=print, run=subprocess.run, sleep=time.sleep,
             attempts=PULL_ATTEMPTS, timeout=None):
    """Pull one ref with bounded retries. ``run`` and ``sleep`` are injectable for tests."""
    attempts = max(1, int(attempts))
    for attempt in range(1, attempts + 1):
        if attempt > 1:
            delay = PULL_RETRY_DELAYS[min(attempt - 2, len(PULL_RETRY_DELAYS) - 1)]
            log(f"retry {attempt}/{attempts} for {ref} after {delay}s")
            sleep(delay)
        try:
            rc = int(run(["ollama", "pull", ref], env=env, timeout=timeout).returncode)
        except subprocess.TimeoutExpired:
            rc = 124
        except OSError as e:
            rc = 127
            log(f"cannot start ollama pull: {e}")
        if rc == 0:
            return 0
        log(f"attempt {attempt}/{attempts} failed for {ref} (exit {rc})")
    return rc


def cmd_pull(a, log=print):
    """Download only refs missing from the hub, then seed the successfully downloaded refs.

    Present manifests are skipped before the staging server is started. This keeps
    repeated dashboard updates idempotent and avoids re-downloading the catalogue.
    """
    refs = list(dict.fromkeys(a.refs))
    total = len(refs)
    hub = hub_node()
    missing, present, manual, seeded = [], [], [], []
    completed = 0
    for ref in refs:
        parse_ref(ref)
        if ref in MANUAL_ONLY_REFS:
            completed += 1
            manual.append(ref)
            log(f"progress {completed}/{total} manual-only {ref}")
        elif hub.read_text(manifest_rel(ref)) is not None:
            completed += 1
            present.append(ref)
            log(f"progress {completed}/{total} present {ref}")
        else:
            missing.append(ref)
    log(f"NAS inventory: {len(present)} present, {len(missing)} missing, {len(manual)} manual-only")
    sources = list(getattr(a, "from_store", None) or [])
    sources.extend(x.strip() for x in os.environ.get("FLEET_MODEL_SEED_STORES", "").split(";") if x.strip())
    for source in dict.fromkeys(sources):
        store = Node(source, ssh_opts())
        available = [ref for ref in missing if store.read_text(manifest_rel(ref)) is not None]
        if not available:
            continue
        log(f"seeding {len(available)} model(s) from fleet store {source}")
        cmd_seed(argparse.Namespace(from_store=source, refs=available, dry_run=False), log)
        for ref in available:
            if hub.read_text(manifest_rel(ref)) is not None:
                completed += 1
                seeded.append(ref)
                log(f"progress {completed}/{total} seeded {ref}")
        missing = [ref for ref in missing if ref not in seeded]
    if seeded:
        log(f"seeded {len(seeded)} model(s) from existing fleet stores before any download")
    manifest_only = []
    for ref in list(missing):
        try:
            text = fetch_registry_manifest(ref)
        except Exception as e:  # noqa: BLE001 - a normal full pull remains available
            log(f"manifest check skipped for {ref}: {e}")
            continue
        if hydrate_manifest(hub, ref, text):
            completed += 1
            manifest_only.append(ref)
            missing.remove(ref)
            log(f"progress {completed}/{total} manifest-only {ref}")
        else:
            log(f"manifest checked for {ref}; one or more layers are still missing")
    if manifest_only:
        log(f"installed {len(manifest_only)} manifest(s) over existing NAS blobs; no model download was needed")
    if not missing:
        log("NAS hub update complete; no downloads were needed")
        return 0

    stage = os.path.expanduser(a.staging)
    os.makedirs(stage, exist_ok=True)
    port = "127.0.0.1:11499"
    env = dict(os.environ, OLLAMA_MODELS=stage, OLLAMA_HOST=port)
    srv = subprocess.Popen(["ollama", "serve"], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    downloaded, failed = [], []
    try:
        ready = False
        for _ in range(60):
            try:
                urllib.request.urlopen(f"http://{port}/api/tags", timeout=2).read()
                ready = True
                break
            except Exception:  # noqa: BLE001
                time.sleep(1)
        if not ready:
            raise RuntimeError("private Ollama staging server did not become ready")
        try:
            timeout = max(60, int(os.environ.get("FLEET_MODEL_PULL_TIMEOUT_SECONDS", "21600")))
        except ValueError:
            timeout = 21600
        for ref in missing:
            log(f"pulling {ref}")
            rc = pull_ref(ref, env, log=log, timeout=timeout)
            if rc:
                failed.append(ref)
                log(f"pull failed after retries: {ref}")
                continue
            downloaded.append(ref)
            completed += 1
            log(f"progress {completed}/{total} pulled {ref}")
    finally:
        srv.terminate()                                    # only the process we started
        try:
            srv.wait(timeout=20)
        except subprocess.TimeoutExpired:
            srv.kill()

    seed_rc = 0
    if downloaded:
        seed_rc = cmd_seed(argparse.Namespace(from_store=stage, refs=downloaded, dry_run=False), log)
    log("NAS update summary: " + json.dumps({
        "present": len(present), "seeded": len(seeded), "manifest_only": len(manifest_only),
        "downloaded": len(downloaded), "manual_only": len(manual),
        "failed": len(failed), "seed_failed": bool(seed_rc),
    }, sort_keys=True))
    if failed:
        log("NAS update final failures: " + ", ".join(failed))
    return 1 if failed or seed_rc else 0


# ----------------------------------------------------------------------------------------------- config file + nightly run
def load_config(path):
    """hub.yaml -> {"models": [...], "hosts": {name: {node, vram_gb, models, ports}}, "hub": ..., "logs": ...}. Needs PyYAML."""
    try:
        import yaml
    except ImportError:
        raise SystemExit("hub.yaml needs PyYAML (python3 -m pip install pyyaml)")
    raw = yaml.safe_load(Path(path).read_text()) or {}
    d = raw.get("defaults") or {}
    if d.get("delete"):
        raise SystemExit("defaults.delete must be false: the hub never deletes on a host")
    hosts = {}
    for name, h in (raw.get("hosts") or {}).items():
        mp = h.get("models_path") or d.get("models_path")
        if not mp or not h.get("ssh"):
            continue                                        # incomplete host (e.g. sonic without a path): skipped, reported by the run
        if h.get("delete"):
            raise SystemExit(f"host {name}: delete must be false")
        models = h.get("models", "all-that-fit")
        hosts[name] = {"spec": f"{h['ssh']}:{mp}", "vram_gb": h.get("vram_gb"), "models": models, "ports": h.get("ports") or [11434]}
    for name, h in (raw.get("hosts") or {}).items():
        hosts.setdefault(name, None)
    return {"models": list(raw.get("models") or []), "hosts": hosts, "hub": (raw.get("hub") or {}).get("store"),
            "logs": (raw.get("hub") or {}).get("logs"), "root": (raw.get("hub") or {}).get("root"),
            "collections": load_collections(raw, hosts)}


def load_collections(raw, hosts):
    """collections: {name: {hub, include, overwrite, hosts: {host: path|None}}}. Hosts without a path or ssh are kept as None (skipped)."""
    out = {}
    ssh = {n: (h or {}).get("ssh") for n, h in (raw.get("hosts") or {}).items()}
    for name, c in (raw.get("collections") or {}).items():
        c = c or {}
        if not c.get("hub"):
            raise SystemExit(f"collection {name}: 'hub' (subfolder) is required")
        if c.get("delete"):
            raise SystemExit(f"collection {name}: delete must be false")
        paths = {}
        for h, path in (c.get("hosts") or {}).items():
            paths[h] = f"{ssh[h]}:{path}" if path and ssh.get(h) else None
        out[name] = {"hub": str(c["hub"]), "include": list(c.get("include") or []), "overwrite": bool(c.get("overwrite")), "hosts": paths}
    return out


def host_busy_models(host_ip, ports):
    """Model names currently loaded on a host's daemons (/api/ps): replacing a loaded model is deferred."""
    busy = set()
    for port in ports:
        try:
            with urllib.request.urlopen(f"http://{host_ip}:{port}/api/ps", timeout=4) as r:
                busy |= {m.get("name") for m in json.load(r).get("models", [])}
        except Exception:  # noqa: BLE001
            pass
    return busy


def cmd_run(a, log=print):
    """Nightly: pull listed models into the hub (staging download, only changed blobs are new), then deploy per host."""
    cfg = load_config(a.config)
    hub = Node(cfg["hub"] if (":" in str(cfg["hub"]) or not os.environ.get("FLEET_MODEL_HUB")) else os.environ["FLEET_MODEL_HUB"], ssh_opts()) \
        if not os.environ.get("FLEET_MODEL_HUB") else hub_node()
    rc = 0
    if not a.no_download and cfg["models"]:
        rc |= cmd_pull(argparse.Namespace(staging=a.staging, refs=cfg["models"]), log) if not a.dry_run else 0
    for name, h in cfg["hosts"].items():
        if h is None:
            log(f"[{name}] skipped: no ssh/models_path in hub.yaml")
            continue
        refs = enabled_for(name, cfg["models"]) if h["models"] == "all-that-fit" else list(h["models"] or [])   # all-that-fit also honours host-models.json
        if not refs:
            log(f"[{name}] no models listed")
            continue
        host = Node(h["spec"], ssh_opts())
        ip = h["spec"].split("@")[-1].split(":")[0]
        busy = host_busy_models(ip, h["ports"])
        plan = apply_pins(name, plan_models(hub, host, refs, float(h["vram_gb"]) if h.get("vram_gb") else None))
        for p in plan:
            if p["state"] in ("copy", "manifest-only") and any(p["ref"] == b or p["ref"].split("/")[-1] == b for b in busy):
                p["state"], p["reason"] = "deferred", "loaded on the host right now: next run"
            log(f"[{name}] {p['ref']}: {p['state']}" + (f" - {p['reason']}" if p.get("reason") else ""))
        res = apply_plan(hub, host, [p for p in plan if p["state"] != "deferred"], dry=a.dry_run, log=lambda s, n=name: log(f"[{n}]{s}"))
        rc |= 1 if res["failed"] else 0
    if cfg.get("collections"):
        rc |= cmd_collections(argparse.Namespace(config=a.config, dry_run=a.dry_run, host=None, name=None), log)
    return rc


def collection_hub_node(cfg, hub: Node, sub: str) -> Node:
    """Hub-side folder of a collection: absolute path as given, else under hub.root (default: the folder above the Ollama store)."""
    if sub.startswith("/"):
        return hub.with_root(sub)
    base = cfg.get("root") or os.path.dirname(hub.root.rstrip("/"))
    return hub.with_root(base.rstrip("/") + "/" + sub.strip("/"))


def cmd_collections(a, log=print):
    cfg = load_config(a.config)
    hub = _config_hub(cfg)
    rc = 0
    for name, c in cfg["collections"].items():
        if a.name and name != a.name:
            continue
        src = collection_hub_node(cfg, hub, c["hub"])
        for host, spec in c["hosts"].items():
            if a.host and host != a.host:
                continue
            if not spec:
                log(f"[{name}/{host}] skipped: no path (or no ssh) for this host")
                continue
            res = sync_collection(src, Node(spec, ssh_opts()), c["include"], c["overwrite"], dry=a.dry_run, log=lambda s, n=name, h=host: log(f"[{n}/{h}]{s}"))
            log(f"[{name}/{host}] copied={len(res['copied'])} gb={res['bytes'] / GB:.2f} backed_up={len(res['backed_up'])} "
                f"conflicts={len(res['conflicts'])} failed={len(res['failed'])} present={res['present']}")
            rc |= 1 if res["failed"] else 0
    return rc


def cmd_discover(a, log=print):
    if a.host:                                      # read-only: this very file is piped to the host's python3, which only lists
        cmd = ["ssh", *ssh_opts(), a.host, "python3", "-", "discover", *sum((["--root", r] for r in (a.root or ["~"])), [])]
        with open(os.path.abspath(__file__), "rb") as fh:
            return subprocess.run(cmd, stdin=fh).returncode
    for root in a.root or [os.path.expanduser("~")]:
        log(f"# {os.path.expanduser(root)}")
        log(format_discovery(discover(os.path.expanduser(root))))
    return 0


def cmd_requests(a, log=print):
    """Pick up install requests queued by the dashboard (state=queued) and sync that one model to that host. Only models listed in hub.yaml."""
    cfg = load_config(a.config)
    hub = _config_hub(cfg)
    path = a.file or os.environ.get("FLEET_HUB_REQUESTS_FILE")
    if not path:
        raise SystemExit("--file or FLEET_HUB_REQUESTS_FILE is required")
    rc = 0
    for r in [r for r in read_requests(path) if r.get("state") == "queued"]:
        ref, name = r.get("model"), r.get("host")
        h = cfg["hosts"].get(name)
        if ref not in cfg["models"] or not h:
            update_request(path, r["id"], state="failed", finished_at=time.time(), result="model or host not in hub.yaml")
            continue
        if a.dry_run:
            log(f"[{name}] would install {ref}")
            continue
        update_request(path, r["id"], state="running", started_at=time.time())
        try:
            host = Node(h["spec"], ssh_opts())
            plan = plan_models(hub, host, [ref], float(h["vram_gb"]) if h.get("vram_gb") else None)
            if plan[0]["state"] == "copy" or plan[0]["state"] == "manifest-only":
                busy = host_busy_models(h["spec"].split("@")[-1].split(":")[0], h["ports"])
                if any(ref == b or ref.split("/")[-1] == b for b in busy):
                    update_request(path, r["id"], state="queued", result="deferred: loaded on the host right now")
                    continue
            res = apply_plan(hub, host, plan, log=lambda s, n=name: log(f"[{n}]{s}"))
            ok = not res["failed"] and plan[0]["state"] in ("copy", "manifest-only", "present")
            update_request(path, r["id"], state="done" if ok else "failed", finished_at=time.time(),
                           result=plan[0]["state"] if ok else (res["failed"][0][1] if res["failed"] else f"{plan[0]['state']}: {plan[0]['reason']}"))
            rc |= 0 if ok else 1
        except Exception as e:  # noqa: BLE001
            update_request(path, r["id"], state="failed", finished_at=time.time(), result=str(e)[:300])
            rc = 1
    return rc


def _config_hub(cfg) -> Node:
    if os.environ.get("FLEET_MODEL_HUB"):
        return hub_node()
    return Node(cfg["hub"], ssh_opts())


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("seed")
    s.add_argument("--from-store", required=True)
    s.add_argument("--dry-run", action="store_true")
    s.add_argument("refs", nargs="*")
    pl = sub.add_parser("pull")
    pl.add_argument("--staging", default="~/.cache/model-hub-staging")
    pl.add_argument("--from-store", action="append", default=[])
    pl.add_argument("refs", nargs="+")
    sy = sub.add_parser("sync")
    sy.add_argument("host")
    sy.add_argument("--dry-run", action="store_true")
    sy.add_argument("refs", nargs="*")
    ft = sub.add_parser("fits")
    ft.add_argument("host")
    ft.add_argument("ref")
    rn = sub.add_parser("run", help="nightly: download changes into the hub, deploy to hosts per hub.yaml")
    rn.add_argument("--config", required=True)
    rn.add_argument("--dry-run", action="store_true")
    rn.add_argument("--no-download", action="store_true")
    rn.add_argument("--staging", default="~/.cache/model-hub-staging")
    co = sub.add_parser("collections", help="sync the plain-file collections of hub.yaml to the hosts")
    co.add_argument("--config", required=True)
    co.add_argument("--dry-run", action="store_true")
    co.add_argument("--host")
    co.add_argument("name", nargs="?")
    dc = sub.add_parser("discover", help="read-only: likely ComfyUI / voice model folders")
    dc.add_argument("--root", action="append")
    dc.add_argument("--host", help="user@host: run the same read-only listing there over ssh")
    rq = sub.add_parser("requests", help="run install requests queued from the dashboard")
    rq.add_argument("--config", required=True)
    rq.add_argument("--file")
    rq.add_argument("--dry-run", action="store_true")
    st = sub.add_parser("status")
    st.add_argument("host", nargs="?")
    a, rest = ap.parse_known_args(argv)
    if rest:                                            # model refs given after an option ("sync HOST --dry-run ref")
        if not hasattr(a, "refs") or any(r.startswith("-") for r in rest):
            ap.error("unrecognized arguments: " + " ".join(rest))
        a.refs = list(a.refs) + rest
    return {"seed": cmd_seed, "pull": cmd_pull, "sync": cmd_sync, "status": cmd_status, "fits": cmd_fits, "run": cmd_run,
            "collections": cmd_collections, "discover": cmd_discover, "requests": cmd_requests}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
