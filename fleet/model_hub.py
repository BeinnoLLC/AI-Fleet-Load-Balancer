#!/usr/bin/env python3
"""Model hub: download and update models ONCE on a shared NAS folder, then copy them to the hosts over the network.

The hub is a plain Ollama model store (blobs/ + manifests/) on the NAS, reached over SSH. Hosts never mount the NAS.
  seed  [--from-store PATH] [ref...]   copy models from a local Ollama store into the hub (default: models in models.txt)
  pull  ref...                         download with a private staging Ollama (OLLAMA_MODELS=staging), then seed the hub
  sync  HOST [--dry-run] [ref...]      hub -> HOST's own OLLAMA_MODELS: missing blobs first, manifests last
  fits HOST ref                        exit 1 when the hub proves ref is too big for HOST
  status [HOST]                        what the hub (and HOST) hold of models.txt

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
    return node.size("blobs/" + blob_name(digest)) == size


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


# ----------------------------------------------------------------------------------------------- config helpers
def kv_map(raw: str, sep=None):
    out = {}
    for item in (raw.split(";") if sep == ";" else raw.split()):
        if "=" in item:
            k, v = item.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def ssh_opts():
    key = os.environ.get("FLEET_SSH_KEY") or os.path.expanduser("~/.ssh/id_fleet")
    o = ["-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new", "-o", "ConnectTimeout=10"]
    return (["-i", key] if os.path.exists(key) else []) + o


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
    return Node(spec, ssh_opts())


def default_models():
    return read_models(Path(__file__).resolve().parent / "models.txt")


# ----------------------------------------------------------------------------------------------- commands
def cmd_seed(a, log=print):
    hub = hub_node()
    store = Node(a.from_store, [])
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
    refs = a.refs or default_models()
    plan = plan_models(hub, host, refs, float(vram) if vram else None)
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


def cmd_pull(a, log=print):
    """Download into a private staging store with its own short-lived `ollama serve` (never the production daemons), then seed the hub."""
    stage = os.path.expanduser(a.staging)
    os.makedirs(stage, exist_ok=True)
    port = "127.0.0.1:11499"
    env = dict(os.environ, OLLAMA_MODELS=stage, OLLAMA_HOST=port)
    srv = subprocess.Popen(["ollama", "serve"], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(60):
            try:
                urllib.request.urlopen(f"http://{port}/api/tags", timeout=2).read()
                break
            except Exception:  # noqa: BLE001
                time.sleep(1)
        for ref in a.refs:
            parse_ref(ref)
            rc = subprocess.run(["ollama", "pull", ref], env=env).returncode
            if rc:
                log(f"pull failed: {ref}")
                return rc
    finally:
        srv.terminate()                                    # only the process we started
        try:
            srv.wait(timeout=20)
        except subprocess.TimeoutExpired:
            srv.kill()
    return cmd_seed(argparse.Namespace(from_store=stage, refs=a.refs, dry_run=False), log)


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
            "logs": (raw.get("hub") or {}).get("logs")}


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
        refs = cfg["models"] if h["models"] == "all-that-fit" else list(h["models"] or [])
        if not refs:
            log(f"[{name}] no models listed")
            continue
        host = Node(h["spec"], ssh_opts())
        ip = h["spec"].split("@")[-1].split(":")[0]
        busy = host_busy_models(ip, h["ports"])
        plan = plan_models(hub, host, refs, float(h["vram_gb"]) if h.get("vram_gb") else None)
        for p in plan:
            if p["state"] in ("copy", "manifest-only") and any(p["ref"] == b or p["ref"].split("/")[-1] == b for b in busy):
                p["state"], p["reason"] = "deferred", "loaded on the host right now: next run"
            log(f"[{name}] {p['ref']}: {p['state']}" + (f" - {p['reason']}" if p.get("reason") else ""))
        res = apply_plan(hub, host, [p for p in plan if p["state"] != "deferred"], dry=a.dry_run, log=lambda s, n=name: log(f"[{n}]{s}"))
        rc |= 1 if res["failed"] else 0
    return rc


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("seed")
    s.add_argument("--from-store", required=True)
    s.add_argument("--dry-run", action="store_true")
    s.add_argument("refs", nargs="*")
    pl = sub.add_parser("pull")
    pl.add_argument("--staging", default="~/.cache/model-hub-staging")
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
    st = sub.add_parser("status")
    st.add_argument("host", nargs="?")
    a, rest = ap.parse_known_args(argv)
    if rest:                                            # model refs given after an option ("sync HOST --dry-run ref")
        if not hasattr(a, "refs") or any(r.startswith("-") for r in rest):
            ap.error("unrecognized arguments: " + " ".join(rest))
        a.refs = list(a.refs) + rest
    return {"seed": cmd_seed, "pull": cmd_pull, "sync": cmd_sync, "status": cmd_status, "fits": cmd_fits, "run": cmd_run}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
