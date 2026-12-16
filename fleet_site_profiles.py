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

Per-PC model sets (profiles/pc-<pc>, e.g. pc-medianet4; enroll.ps1 Select-ModelsPath prefers it over the GPU group):
pc_own    create profiles/pc-<pc> seeded from its group profile (args.seed, e.g. 3070): the group's legacy manifests
          are copied and their blobs hardlinked (from the main store when it has them, else from the group profile;
          same filesystem, no extra space). Built in a hidden temp folder and renamed in one step, so a PC never sees
          a half-made set. The PC must be one the site knows (enrolled; checked against the site API on the VM).
pc_group  "back to group", in two steps so the PC never loses its models in between:
          1. this op only writes the marker profiles/pc-<pc>/.retire (everything else stays; the PC keeps serving
             from it). enroll.ps1 Select-ModelsPath skips a pc- folder with .retire, so its next start picks the
             GPU group profile;
          2. the site controller (fleet_site_pcprofile) deletes the folder with delete_pc() once the PC reports the
             group folder in models_path, or the PC is no longer enrolled / has been offline for over 24 h.
          delete_pc removes manifests, blob hardlinks, profile.json and the marker; a blob that is the only copy
          anywhere is kept and the leftover folder is renamed .pc-<pc>.retired-<ts>. It never touches the main store
          or a group profile, and refuses a folder without the marker. pc_own on a retiring folder cancels it.
add / remove with profile pc-<pc> work on an existing per-PC set (never created implicitly).
The PCs choose their folder at start, so after pc_own / pc_group the op asks the site controller (local API) to
restart that PC's node when it is idle (fleet_site_pcprofile.py).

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

ACTIONS = ("add", "remove", "list", "pc_own", "pc_group")
PROFILE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")
# per-PC sets: the site's PC slug (medianet1 .. medianet11 style: letters then a 1-2 digit number), folder pc-<slug>
PC_NAME_RE = re.compile(r"^[a-z]{1,20}[0-9]{1,2}$")
PC_PROFILE_RE = re.compile(r"^pc-[a-z]{1,20}[0-9]{1,2}$")
PC_PREFIX = "pc-"
RETIRE_MARKER = ".retire"              # profiles/pc-<pc>/.retire: returning to the group, deleted once the PC moved
GROUP_SPLIT_MB = 4500                   # enroll.ps1 Select-ModelsPath: <= 4500 MB VRAM -> 1660, else 3070
# GPU memory per known profile (MB): the card class the profile serves
PROFILE_VRAM_MB = {"1660": 4096, "3070": 8192}
FREE_RESERVE_BYTES = 6 * 1024 ** 3      # keep at least this much free on the share after a pull


def is_cloud(name: str) -> bool:
    tag = str(name or "").rsplit(":", 1)[-1].lower() if ":" in str(name or "") else ""
    return tag == "cloud" or tag.endswith("-cloud")


def is_pc_profile(profile: str) -> bool:
    return str(profile or "").startswith(PC_PREFIX)


def pc_profile_name(pc: str) -> str:
    """profiles/ folder of a PC's own model set; ValueError unless the PC name has the strict shape."""
    pc = str(pc or "")
    if not PC_NAME_RE.match(pc):
        raise ValueError(f"bad PC name {pc[:40]!r} (expected the site's PC name, like medianet4)")
    return PC_PREFIX + pc


def group_for_vram(vram_mb):
    """The GPU group profile enroll.ps1 picks for this VRAM (None when unknown)."""
    try:
        v = float(vram_mb)
    except (TypeError, ValueError):
        return None
    if v <= 0:
        return None
    return "1660" if v <= GROUP_SPLIT_MB else "3070"


def validate_args(a: dict) -> dict:
    """Shape-only validation (runs on the hub at queue time and on the site before executing)."""
    a = a if isinstance(a, dict) else {}
    action = a.get("action")
    if action not in ACTIONS:
        raise ValueError(f"profile_model needs action {', '.join(ACTIONS)} (got {action!r})")
    if action == "list":
        return {"action": "list"}
    if action in ("pc_own", "pc_group"):
        pc = str(a.get("pc") or "")
        pc_profile_name(pc)
        if action == "pc_group":
            return {"action": "pc_group", "pc": pc}
        seed = str(a.get("seed") or "")
        if not PROFILE_RE.match(seed) or is_pc_profile(seed):
            raise ValueError("seed must be a group profile like 1660 or 3070")
        out = {"action": "pc_own", "pc": pc, "seed": seed}
        v = a.get("vram_mb")
        if v is not None:
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not 512 <= v <= 262144:
                raise ValueError("vram_mb must be a number of MB between 512 and 262144")
            out["vram_mb"] = int(v)
        return out
    profile, model = str(a.get("profile") or ""), str(a.get("model") or "")
    if not PROFILE_RE.match(profile):
        raise ValueError("profile must be a profile directory name like 1660 or 3070")
    if is_pc_profile(profile) and not PC_PROFILE_RE.match(profile):
        raise ValueError("a per-PC profile must look like pc-medianet4")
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
                              "retiring": is_retiring(store, p) if is_pc_profile(p) else False,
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


# ---------------------------------------------------------------- per-PC model sets
def _inside(path: str, root: str) -> bool:
    return os.path.realpath(path).startswith(os.path.realpath(root) + os.sep)


def create_pc(store: str, pc: str, seed: str, vram_mb=None) -> dict:
    """pc_own: profiles/pc-<pc> seeded from group profile `seed` (legacy manifests copied, blobs hardlinked)."""
    name = pc_profile_name(pc)
    if is_pc_profile(seed):
        raise ValueError("seed must be a group profile, not another PC's set")
    root = profiles_root(store)
    dst = os.path.join(root, name)
    res = {"action": "pc_own", "pc": pc, "profile": name, "seed": seed, "changed": False, "manifests": 0, "linked": 0,
           "skipped": []}
    if os.path.lexists(dst):
        if os.path.islink(dst) or not os.path.isdir(dst):
            raise RuntimeError(f"profiles/{name} exists but is not a plain folder: refusing")
        mk = os.path.join(dst, RETIRE_MARKER)
        if os.path.lexists(mk):
            os.remove(mk)                       # it was returning to the group: cancelled, the set stays as it is
            res.update(changed=True, note="return to group cancelled: keeps its own model set")
            return res
        res["note"] = "already has its own model set"
        return res
    src = profile_dir(store, seed)              # must exist (never created here)
    tmp = os.path.join(root, f".{name}.tmp-{os.getpid()}")
    if os.path.lexists(tmp):
        shutil.rmtree(tmp)                      # our own leftover from a crashed run (hidden name, inside profiles/)
    os.makedirs(os.path.join(tmp, "blobs"))
    os.makedirs(os.path.join(tmp, "manifests"))
    try:
        msrc = os.path.join(src, "manifests")
        for dp, _, files in os.walk(msrc):
            for f in sorted(files):
                if f.endswith(".tmp"):
                    continue
                mp = os.path.join(dp, f)
                rel = os.path.relpath(mp, msrc)
                try:
                    raw = open(mp, "rb").read()
                    digests = _digests(json.loads(raw))
                except (OSError, ValueError, KeyError, TypeError):
                    res["skipped"].append(rel)
                    continue
                links = []
                for d in digests:
                    cand = [b for b in (_blob(store, d), _blob(src, d)) if os.path.isfile(b) and _inside(b, store)]
                    if not cand:
                        links = None
                        break
                    links.append((cand[0], _blob(tmp, d)))
                if links is None:
                    res["skipped"].append(rel)  # a blob is missing everywhere: that model is left out
                    continue
                for a, b in links:
                    if not os.path.exists(b):
                        os.link(a, b)
                        res["linked"] += 1
                _atomic_write(os.path.join(tmp, "manifests", rel), raw)
                res["manifests"] += 1
        vram = vram_mb or profile_vram_mb(store, seed)
        _atomic_write(os.path.join(tmp, "profile.json"), json.dumps(
            {"vram_mb": vram, "pc": pc, "seeded_from": seed, "created": round(time.time())}).encode())
        os.rename(tmp, dst)                     # one step: the PC sees the whole set or nothing
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    res["changed"] = True
    return res


def is_retiring(store: str, profile: str) -> bool:
    return os.path.lexists(os.path.join(profiles_root(store), profile, RETIRE_MARKER))


def retire_pc(store: str, pc: str) -> dict:
    """pc_group step 1: mark profiles/pc-<pc> as returning to its group (.retire); nothing else changes."""
    name = pc_profile_name(pc)
    root = profiles_root(store)
    pdir = os.path.join(root, name)
    res = {"action": "pc_group", "pc": pc, "profile": name, "changed": False, "retiring": False}
    if not os.path.lexists(pdir):
        res["note"] = "no own model set: already follows its group"
        return res
    if os.path.islink(pdir) or not os.path.isdir(pdir) or not _inside(pdir, root):
        raise RuntimeError(f"profiles/{name} is not a plain folder inside profiles/: refusing")
    res["retiring"] = True
    mk = os.path.join(pdir, RETIRE_MARKER)
    if os.path.lexists(mk):
        res["note"] = "already returning to its group"
        return res
    _atomic_write(mk, json.dumps({"at": round(time.time())}).encode())
    res.update(changed=True, note="returning to group: applies at the PC's next restart, the folder is deleted after that")
    return res


def delete_pc(store: str, pc: str) -> dict:
    """pc_group step 2 (site controller, after the PC moved to its group folder): delete profiles/pc-<pc>
    (manifests, blob hardlinks, profile.json, the marker); never the main store's blobs. Refuses a folder that
    is not marked .retire (a return that was cancelled must never lose its set)."""
    name = pc_profile_name(pc)
    root = profiles_root(store)
    pdir = os.path.join(root, name)
    res = {"action": "pc_delete", "pc": pc, "profile": name, "changed": False, "manifests_removed": 0,
           "blobs_removed": 0, "blobs_kept": 0}
    if not os.path.lexists(pdir):
        res["note"] = "no own model set: already follows its group"
        return res
    if os.path.islink(pdir) or not os.path.isdir(pdir) or not _inside(pdir, root):
        raise RuntimeError(f"profiles/{name} is not a plain folder inside profiles/: refusing")
    if not os.path.lexists(os.path.join(pdir, RETIRE_MARKER)):
        res["note"] = "not marked .retire: kept"
        return res
    real_main_blobs = os.path.realpath(os.path.join(store, "blobs"))
    for tree in ("manifests", "manifests-v2"):
        t = os.path.join(pdir, tree)
        if os.path.islink(t):
            os.remove(t)                        # a link: remove the link only, never what it points at
            continue
        for dp, dirs, files in os.walk(t, topdown=False):
            for f in files:
                os.remove(os.path.join(dp, f))
                res["manifests_removed"] += 1
            for d in dirs:
                q = os.path.join(dp, d)
                if os.path.islink(q):
                    os.remove(q)
                else:
                    os.rmdir(q)
        if os.path.isdir(t):
            os.rmdir(t)
    bdir = os.path.join(pdir, "blobs")
    if os.path.islink(bdir):
        os.remove(bdir)                         # a link (maybe to the main store): the link only
    elif os.path.isdir(bdir) and os.path.realpath(bdir) != real_main_blobs:
        for f in sorted(os.listdir(bdir)):
            b = os.path.join(bdir, f)
            if os.path.islink(b):
                os.remove(b)
                res["blobs_removed"] += 1
                continue
            if not os.path.isfile(b):
                res["blobs_kept"] += 1
                continue
            main = os.path.join(store, "blobs", f)
            st = os.lstat(b)
            if st.st_nlink > 1 or (os.path.isfile(main) and not os.path.samefile(main, b) and os.path.getsize(main) == st.st_size):
                os.remove(b)                    # a hardlink (the data lives on elsewhere) or a copy the main store has
                res["blobs_removed"] += 1
            else:
                res["blobs_kept"] += 1          # the only copy anywhere: kept
        try:
            os.rmdir(bdir)
        except OSError:
            pass
    for f in ("profile.json", RETIRE_MARKER):
        pj = os.path.join(pdir, f)
        if os.path.lexists(pj) and (os.path.islink(pj) or os.path.isfile(pj)):
            os.remove(pj)
    res["changed"] = True
    try:
        os.rmdir(pdir)
    except OSError:
        left = os.path.join(root, f".{name}.retired-{int(time.time())}")
        os.rename(pdir, left)                   # hidden: no longer a profile, and no manifests/ for the PC to pick
        res["left_in"] = os.path.relpath(left, store)
    return res


def run(a: dict, store: str, known_pcs=None, **kw) -> dict:
    """known_pcs: the site's PC names (pc_own refuses any other); None skips the check (tests, hub-side dry use)."""
    a = validate_args(a)
    if a["action"] == "pc_own":
        if known_pcs is not None and a["pc"] not in set(known_pcs):
            raise ValueError(f"{a['pc']} is not a PC this site knows")
        out = create_pc(store, a["pc"], a["seed"], a.get("vram_mb"))
    elif a["action"] == "pc_group":
        out = retire_pc(store, a["pc"])
    elif a["action"] in ("add", "remove"):
        if is_pc_profile(a["profile"]):
            if not os.path.isdir(os.path.join(profiles_root(store), a["profile"])):
                raise ValueError(f"{a['profile']} has no own model set yet (create it first)")
            if is_retiring(store, a["profile"]):
                raise ValueError(f"{a['profile']} is returning to its group: its set is not changed any more")
        out = add(store, a["profile"], a["model"], a["force"], **kw) if a["action"] == "add" else remove(store, a["profile"], a["model"])
    else:
        out = {"action": "list"}
    out["inventory"] = inventory(store)
    return out


def _site_api(method: str, path: str, body=None, timeout: float = 15):
    """The site controller's local API (127.0.0.1:FLEET_API_PORT) with its token; the token is never logged."""
    import urllib.request
    import fleet_platform as fp
    tf = os.environ.get("FLEET_API_TOKEN_FILE") or os.path.join(os.path.dirname(fp.CONF_FILE), "api.token")
    tok = open(tf).read().strip()
    port = int(fp.load_conf().get("FLEET_API_PORT", "8098"))
    data = json.dumps(body).encode() if body is not None else None
    rq = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, method=method,
                                headers={"X-Fleet-Api": tok, "Content-Type": "application/json"})
    with urllib.request.urlopen(rq, timeout=timeout) as r:
        return json.loads(r.read() or b"{}")


def known_pcs(api=None) -> list:
    """Enrolled PC names from the site controller (fails closed: an error refuses pc_own)."""
    r = (api or _site_api)("GET", "/v1/pcs/known")
    return [n for n in (r.get("pcs") or []) if isinstance(n, str)]


def schedule_restart(pc: str, want: str, api=None) -> dict:
    """Ask the site controller to restart this PC's node when it is idle, so it picks its folder again."""
    try:
        r = (api or _site_api)("POST", f"/v1/pcs/{pc}/restart-when-idle", {"want": want})
        return {"scheduled": True, **{k: v for k, v in (r or {}).items() if k in ("state", "want", "reason")}}
    except Exception as e:  # noqa: BLE001  the folder change stands; the PC picks it up at its next restart anyway
        return {"scheduled": False, "error": f"{type(e).__name__}: {e}"[:200]}


def op_profile_model(a: dict, ctx: dict, api=None) -> dict:
    """fleet_remote EXEC entry: runs as root on the site controller."""
    a = validate_args(a)
    store = site_store()
    check_not_root_disk(store)
    known = known_pcs(api) if a["action"] == "pc_own" else None
    out = run(a, store, known_pcs=known)
    if a["action"] in ("pc_own", "pc_group"):
        out["restart"] = schedule_restart(a["pc"], "own" if a["action"] == "pc_own" else "group", api)
    return out
