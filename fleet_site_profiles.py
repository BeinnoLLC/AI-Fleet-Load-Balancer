"""Site op "profile_model": add / remove / list models in the cafe PCs' per-GPU profile stores on the NAS.

The cafe PCs run Ollama in NAS mode, each reading the profile store for its GPU class:
  <store>/profiles/1660   GTX 1650 4 GB  (medianet1-5)
  <store>/profiles/3070   RTX 3070 8 GB  (medianet6-11)
where <store> = $FLEET_CACHE_DIR/ollama is the main model store on the NFS share (blobs/, manifests/, manifests-v2/).

add     pull the model into the MAIN store if it is missing (fleet_models.pull_registry; refused when the share is
        not mounted or the free space is short), then hardlink its blobs from <store>/blobs into
        profiles/<p>/blobs and write the manifest, atomically, in the LEGACY layout
        profiles/<p>/manifests/<host>/<ns>/<repo>/<tag> (the PCs' Ollama reads legacy; never manifests-v2).
        Blobs are linked first, the manifest last, so a PC never sees a manifest whose blobs are missing.
        Refused when the model does not fit the profile's VRAM (fleet_vramfit rule) unless args.force.
remove  delete the profile's manifest for that model and the profile blob links that no remaining profile
        manifest references. Never deletes anything in the main store (a profile blob is removed only when it is
        a hardlink, or a copy of a blob the main store still has).
list    the inventory: main-store models and each profile's models with its VRAM.

Every action is idempotent and returns what it did plus the fresh inventory (the hub caches it for the dashboard).
Standard library only; wired into fleet_remote.OPS / EXEC with a lazy import.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import time

import fleet_models as fm
import fleet_vramfit as vf

ACTIONS = ("add", "remove", "list")
PROFILE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")
# GPU memory per known profile (MB): the card class the profile serves
PROFILE_VRAM_MB = {"1660": 4096, "3070": 8192}
FREE_RESERVE_BYTES = 6 * 1024 ** 3      # keep at least this much free on the share after a pull


def is_cloud(name: str) -> bool:
    tag = str(name or "").rsplit(":", 1)[-1].lower() if ":" in str(name or "") else ""
    return tag == "cloud" or tag.endswith("-cloud")


def validate_args(a: dict) -> dict:
    """Shape-only validation (runs on the hub at queue time and on the site before executing)."""
    a = a if isinstance(a, dict) else {}
    action = a.get("action")
    if action not in ACTIONS:
        raise ValueError(f"profile_model needs action add, remove or list (got {action!r})")
    if action == "list":
        return {"action": "list"}
    profile, model = str(a.get("profile") or ""), str(a.get("model") or "")
    if not PROFILE_RE.match(profile):
        raise ValueError("profile must be a profile directory name like 1660 or 3070")
    fm.parse_ref(model)                     # raises ValueError for a bad name
    if is_cloud(model):
        raise ValueError("cloud models are never installed on the cafe PCs")
    return {"action": action, "profile": profile, "model": model, "force": bool(a.get("force"))}


# ---------------------------------------------------------------- store helpers
def site_store() -> str:
    """The main store on the NAS share; refuses (RuntimeError) whenever the share is not the mounted target."""
    import fleet_platform as fp
    conf = fp.load_conf()
    cache = (conf.get("FLEET_CACHE_DIR") or "").rstrip("/")
    if not cache:
        raise RuntimeError("FLEET_CACHE_DIR is not set: refusing (models never go to the VM root disk)")
    mp = (conf.get("FLEET_CACHE_MOUNT") or cache).rstrip("/")
    if not os.path.ismount(mp):
        raise RuntimeError(f"{mp} is not mounted: refusing (models never go to the VM root disk)")
    store = os.path.join(cache, "ollama")
    if not os.path.isdir(store):
        raise RuntimeError(f"main store {store} does not exist")
    return store


def check_not_root_disk(store: str) -> None:
    if os.stat(store).st_dev == os.stat("/").st_dev:
        raise RuntimeError(f"{store} is on the root filesystem: refusing")


def profiles_root(store: str) -> str:
    return os.path.join(store, "profiles")


def profile_dir(store: str, profile: str, create_known: bool = False) -> str:
    if not PROFILE_RE.match(profile or ""):
        raise ValueError(f"bad profile {profile!r}")
    root = profiles_root(store)
    p = os.path.join(root, profile)
    if not os.path.isdir(p):
        if create_known and profile in PROFILE_VRAM_MB:
            os.makedirs(os.path.join(p, "blobs"), exist_ok=True)
            os.makedirs(os.path.join(p, "manifests"), exist_ok=True)
        else:
            known = sorted(list_profiles(store))
            raise ValueError(f"unknown profile {profile!r} (existing: {', '.join(known) or 'none'})")
    real_root, real_p = os.path.realpath(root), os.path.realpath(p)
    if not real_p.startswith(real_root + os.sep):
        raise ValueError(f"profile {profile!r} resolves outside {root}")
    return p


def list_profiles(store: str) -> list:
    root = profiles_root(store)
    try:
        return sorted(d for d in os.listdir(root) if PROFILE_RE.match(d) and os.path.isdir(os.path.join(root, d)))
    except OSError:
        return []


def profile_vram_mb(store: str, profile: str):
    """VRAM (MB) of a profile: profiles/<p>/profile.json {"vram_mb": N} wins, else the known table, else None."""
    try:
        v = json.load(open(os.path.join(profiles_root(store), profile, "profile.json"))).get("vram_mb")
        if isinstance(v, (int, float)) and v > 0:
            return float(v)
    except (OSError, ValueError, AttributeError):
        pass
    v = PROFILE_VRAM_MB.get(profile)
    return float(v) if v else None


def _digests(m: dict) -> list:
    return [m["config"]["digest"]] + [l["digest"] for l in m.get("layers", [])]


def _msize(m: dict) -> int:
    return int(m["config"].get("size") or 0) + sum(int(l.get("size") or 0) for l in m.get("layers", []))


def _blob(store: str, digest: str) -> str:
    return os.path.join(store, "blobs", digest.replace(":", "-"))


def _registry_manifest(name: str) -> dict:
    base, repo = fm.registry_base(name)
    tag = fm.parse_ref(name)[3]
    return json.loads(fm._open(f"{base}/v2/{repo}/manifests/{tag}",
                               {"Accept": "application/vnd.docker.distribution.manifest.v2+json"}).read())


def _all_manifest_digests(pdir: str) -> set:
    out = set()
    for tree in ("manifests", "manifests-v2"):
        for dp, _, files in os.walk(os.path.join(pdir, tree)):
            for f in files:
                if f.endswith(".tmp"):
                    continue
                try:
                    out.update(_digests(json.load(open(os.path.join(dp, f)))))
                except (OSError, ValueError, KeyError, TypeError):
                    continue
    return out


def _atomic_write(path: str, data: bytes) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def _prune_empty(path: str, stop: str) -> None:
    d = os.path.dirname(path)
    while d.startswith(stop + os.sep) and d != stop:
        try:
            os.rmdir(d)
        except OSError:
            return
        d = os.path.dirname(d)


def inventory(store: str) -> dict:
    out = {"at": time.time(), "store": store, "main": [], "profiles": {}}
    try:
        out["free_gb"] = round(shutil.disk_usage(store).free / 1024 ** 3, 1)
    except OSError:
        out["free_gb"] = None
    out["main"] = fm.local_models(store)
    for p in list_profiles(store):
        vram = profile_vram_mb(store, p)
        limit, why = vf.max_model_bytes(vram, pc=True) if vram else (None, "VRAM unknown (add profile.json)")
        out["profiles"][p] = {"vram_mb": vram, "limit_bytes": limit, "limit_reason": why,
                              "models": fm.local_models(os.path.join(profiles_root(store), p))}
    return out


# ---------------------------------------------------------------- actions
def add(store: str, profile: str, name: str, force: bool = False, pull=None, fetch_manifest=None, log=lambda m: None,
        free_bytes=None) -> dict:
    pull = pull or fm.pull_registry
    fetch_manifest = fetch_manifest or _registry_manifest
    pdir = profile_dir(store, profile, create_known=True)
    res = {"action": "add", "profile": profile, "model": name, "pulled": False, "linked": 0, "already_linked": 0, "changed": False}
    in_main = fm.have(store, name)
    m = json.load(open(fm.manifest_path(store, name))) if in_main else fetch_manifest(name)
    size = _msize(m)
    res["size"] = size
    vram = profile_vram_mb(store, profile)
    if vram is None:
        if not force:
            raise ValueError(f"profile {profile} has no known VRAM (add profiles/{profile}/profile.json or use force)")
        res["fit"] = "unknown VRAM, forced"
    else:
        ok, why = vf.model_fits(size, vram, pc=True)
        res["fit"] = why
        if not ok and not force:
            raise ValueError(f"does not fit profile {profile}: {why} (use force to override)")
    if not in_main:
        free = free_bytes(store) if free_bytes else shutil.disk_usage(store).free
        if free < size + FREE_RESERVE_BYTES:
            raise RuntimeError(f"not enough free space on the share: {free / 1e9:.1f} GB free, need {size / 1e9:.1f} GB + "
                               f"{FREE_RESERVE_BYTES / 1024 ** 3:.0f} GiB reserve")
        log(f"profile_model: pulling {name} into the main store")
        pull(store, name, log)
        if not fm.have(store, name):
            raise RuntimeError(f"pull of {name} finished but the main store does not have it complete")
        res["pulled"] = True
        m = json.load(open(fm.manifest_path(store, name)))
    mraw = open(fm.manifest_path(store, name), "rb").read()
    os.makedirs(os.path.join(pdir, "blobs"), exist_ok=True)
    for d in _digests(m):
        src, dst = _blob(store, d), _blob(pdir, d)
        if not os.path.isfile(src):
            raise RuntimeError(f"main store blob missing: {os.path.basename(src)[:19]}")
        if os.path.exists(dst):
            if os.path.samefile(src, dst) or os.path.getsize(src) == os.path.getsize(dst):
                res["already_linked"] += 1
                continue
            raise RuntimeError(f"profile blob {os.path.basename(dst)[:19]} differs from the main store copy")
        try:
            os.link(src, dst)
        except OSError as e:
            raise RuntimeError(f"cannot hardlink {os.path.basename(src)[:19]} into profile {profile}: {e}") from e
        res["linked"] += 1
        res["changed"] = True
    mp = fm.write_path(pdir, name)           # legacy layout only
    if not (os.path.isfile(mp) and open(mp, "rb").read() == mraw):
        _atomic_write(mp, mraw)
        res["changed"] = True
    res["manifest"] = os.path.relpath(mp, store)
    return res


def remove(store: str, profile: str, name: str) -> dict:
    pdir = profile_dir(store, profile)
    real_main_blobs = os.path.realpath(os.path.join(store, "blobs"))
    res = {"action": "remove", "profile": profile, "model": name, "manifests_removed": [], "blobs_removed": 0,
           "blobs_kept": 0, "changed": False}
    gone = set()
    for p in fm.manifest_candidates(pdir, name):
        if not os.path.isfile(p):
            continue
        try:
            gone.update(_digests(json.load(open(p))))
        except (OSError, ValueError, KeyError, TypeError):
            pass
        os.remove(p)
        tree = os.path.relpath(p, pdir).split(os.sep)[0]
        _prune_empty(p, os.path.join(pdir, tree))     # keep the manifests/ roots themselves
        res["manifests_removed"].append(os.path.relpath(p, store))
        res["changed"] = True
    if not res["manifests_removed"]:
        res["note"] = "not in this profile"
        return res
    still = _all_manifest_digests(pdir)
    for d in sorted(gone - still):
        b = _blob(pdir, d)
        if not os.path.isfile(b):
            continue
        rb = os.path.realpath(b)
        if os.path.dirname(rb) == real_main_blobs or not rb.startswith(os.path.realpath(pdir) + os.sep):
            res["blobs_kept"] += 1          # never touch the main store, even through a symlink
            continue
        main = _blob(store, d)
        linked = os.stat(b).st_nlink > 1
        main_has = os.path.isfile(main) and os.path.getsize(main) == os.path.getsize(b)
        if linked or main_has:
            os.remove(b)
            res["blobs_removed"] += 1
        else:
            res["blobs_kept"] += 1          # the only copy of this blob: leave it
    return res


def run(a: dict, store: str, **kw) -> dict:
    a = validate_args(a)
    if a["action"] == "add":
        out = add(store, a["profile"], a["model"], a["force"], **kw)
    elif a["action"] == "remove":
        out = remove(store, a["profile"], a["model"])
    else:
        out = {"action": "list"}
    out["inventory"] = inventory(store)
    return out


def op_profile_model(a: dict, ctx: dict) -> dict:
    """fleet_remote EXEC entry: runs as root on the site controller."""
    store = site_store()
    check_not_root_disk(store)
    return run(a, store)
