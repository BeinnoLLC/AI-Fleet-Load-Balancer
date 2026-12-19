#!/usr/bin/env python3
"""Which models are enabled on which machine (fleet/host-models.json).

One small, dependency-free module shared by routing (gpu_monitor, fleet_admission, ollama_front),
model syncing (fleet/fleet-sync.sh, fleet/model_hub.py) and a CLI:

  python3 host_models.py list  <machine> [--catalogue FILE]   models.txt entries enabled on the machine
  python3 host_models.py check <machine> <model>              exit 0 = enabled, 1 = disabled
  python3 host_models.py pinned <machine>                     models pinned on the machine (sync must not update them)
  python3 host_models.py warm <machine>                       models fleet/warm-models.sh preloads on the machine

Rules
  * a model is enabled on a machine when it matches any "enable" glob and no "disable" glob
  * a machine that is not listed, or a missing file, means everything is enabled (today's behaviour)
  * a malformed file fails OPEN (logged once, everything enabled): a typo must never take the fleet down
  * the file is re-read when its mtime changes, so edits apply without a restart
  * disabling only stops routing and syncing: nothing is ever deleted from a disk
Pins: machines.<name>.pin = {"model:tag": "sha256:<digest>"} freezes that model at that digest on the machine: sync
(model_hub.py, fleet-sync.sh) never updates or re-pulls it there, and the dashboard refuses Update until it is unpinned.
Warm: machines.<name>.warm = ["gemma3:12b", ...] is what fleet/warm-models.sh keeps loaded there (it falls back to
its command-line arguments when the machine has no list).
Where the files live: the dashboard never writes into the git checkout (it is fast-forwarded on every release). The
writable copies are <state dir>/host-models.json and <state dir>/models.txt (state dir = FLEET_POLICY_DIR, else
FLEET_STATE_DIR, else <repo>/fleet-state, which is git-ignored and what the front's FLEET_STATE_DIR points at). Readers
use the state copy when it exists, else the repo file (fleet/host-models.json, fleet/models.txt) as the default; the
first write seeds the state copy from the repo file; reset_to_default() moves the state copy aside (.bak-<time>).
FLEET_HOST_MODELS / FLEET_MODELS_TXT, when set, name one explicit file used for reading and writing.
`python3 host_models.py path host-models.json|models.txt` prints the active file (for shell scripts).
Writes (dashboard policy / settings) go through set_enabled / set_pin / set_machine: one lock, temp file + rename, the
"_doc" and every other key kept; nothing here ever touches a model store.
Names are compared case-insensitively after the fleet's usual normalisation: a missing tag becomes
":latest" and a "-ctx64k" variant suffix is ignored (glm-4.7-flash == glm-4.7-flash:latest).
"""
import fcntl
import fnmatch
import json
import tempfile
import os
import re
import sys
import threading

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_PATH = os.path.join(HERE, "fleet", "host-models.json")          # repo default (tracked, never written here)
POLICY_FILES = {"host-models.json": "FLEET_HOST_MODELS", "models.txt": "FLEET_MODELS_TXT"}


def state_dir() -> str:
    return os.environ.get("FLEET_POLICY_DIR") or os.environ.get("FLEET_STATE_DIR") or os.path.join(HERE, "fleet-state")


def repo_default(name: str) -> str:
    return os.path.join(HERE, "fleet", name)


def state_copy(name: str) -> str:
    return os.path.join(state_dir(), name)


def active_path(name: str) -> str:
    """The file readers use: explicit env override, else the state copy if it exists, else the repo default."""
    env = os.environ.get(POLICY_FILES[name])
    if env:
        return env
    st = state_copy(name)
    return st if os.path.isfile(st) else repo_default(name)


def active_source(name: str) -> str:
    """'env' | 'state' | 'repo' for the active copy of a policy file."""
    if os.environ.get(POLICY_FILES[name]):
        return "env"
    return "state" if os.path.isfile(state_copy(name)) else "repo"


def writable_path(name: str) -> str:
    """Where a write goes: the env override, else the state copy (seeded from the repo default on first write)."""
    env = os.environ.get(POLICY_FILES[name])
    if env:
        return env
    st = state_copy(name)
    if not os.path.isfile(st):
        os.makedirs(os.path.dirname(st), exist_ok=True)
        try:
            with open(repo_default(name), "r", encoding="utf-8") as fh:
                text = fh.read()
        except FileNotFoundError:
            text = "" if name.endswith(".txt") else '{"machines": {}, "hosts": {}}\n'
        with open(st + ".lock", "a") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            if not os.path.isfile(st):
                atomic_write_text(st, text)
    return st


def reset_to_default(name: str) -> str | None:
    """Drop the state copy (moved aside to <file>.bak-<time>, never deleted) so the repo default is active again.
    -> the backup path, or None when there was no state copy (or an env override is in force)."""
    if os.environ.get(POLICY_FILES[name]):
        raise ValueError(f"{POLICY_FILES[name]} is set: an explicit file is in use, nothing to reset")
    st = state_copy(name)
    if not os.path.isfile(st):
        return None
    import time as _t
    bak = f"{st}.bak-{_t.strftime('%Y%m%d-%H%M%S')}"
    os.replace(st, bak)
    return bak
_CTX_SUFFIX = re.compile(r"-ctx\d+k$")
_GLOB = re.compile(r"[*?\[]")
DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")


def norm(name) -> str:
    """glm-4.7-flash, glm-4.7-flash:latest and glm-4.7-flash:latest-ctx64k are one model (lower-cased)."""
    n = _CTX_SUFFIX.sub("", str(name or "").strip()).lower()
    return n if ":" in n else f"{n}:latest"


def _pattern(p) -> str:
    p = str(p or "").strip().lower()
    if not p:
        return ""
    return p if (":" in p or _GLOB.search(p)) else f"{p}:latest"


def _globs(v) -> list:
    if isinstance(v, str):
        v = [v]
    return [q for q in (_pattern(p) for p in (v if isinstance(v, list) else [])) if q]


class HostModels:
    """Hot-reloading reader of host-models.json."""

    def __init__(self, path=None):
        self.path = path
        self._sig = None
        self._machines = {}
        self._hosts = {}
        self._warned = None
        self._lock = threading.Lock()

    def _path(self) -> str:
        return self.path or active_path("host-models.json")

    def _warn(self, path, why):
        if self._warned != (path, why):
            self._warned = (path, why)
            print(f"[host_models] {path}: {why} - treating every model as enabled", file=sys.stderr, flush=True)

    def load(self):
        path = self._path()
        try:
            st = os.stat(path)
            sig = (path, st.st_mtime_ns, st.st_size)
        except OSError:
            sig = (path, None, None)               # absent file: everything enabled (no warning)
        with self._lock:
            if sig == self._sig:
                return self._machines, self._hosts
            self._sig = sig
            self._machines, self._hosts = {}, {}
            if sig[1] is None:
                return self._machines, self._hosts
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    data = json.load(fh)
                machines = data.get("machines") or {}
                hosts = data.get("hosts") or {}
                if not isinstance(machines, dict) or not isinstance(hosts, dict):
                    raise ValueError('"machines" and "hosts" must be objects')
                parsed = {}
                for name, rule in machines.items():
                    if not isinstance(rule, dict):
                        raise ValueError(f"machine {name!r}: expected an object")
                    pins = rule.get("pin") or {}
                    if not isinstance(pins, dict):
                        raise ValueError(f"machine {name!r}: pin must be an object")
                    parsed[str(name).lower()] = {"enable": _globs(rule.get("enable", ["*"])),
                                                 "disable": _globs(rule.get("disable", [])),
                                                 "pin": {norm(k): str(v).lower() for k, v in pins.items()},
                                                 "warm": [str(x) for x in (rule.get("warm") or []) if isinstance(x, str) and x.strip()]}
                self._machines = parsed
                self._hosts = {str(k).lower(): str(v).lower() for k, v in hosts.items()}
                self._warned = None
            except Exception as exc:               # noqa: BLE001 - fail open on any bad edit
                self._machines, self._hosts = {}, {}
                self._warn(path, f"unreadable ({type(exc).__name__}: {exc})")
            return self._machines, self._hosts

    def machine_of(self, host) -> str:
        """Fleet host name (or an IP from FLEET_HOST_MACHINES) -> machine name."""
        _, hosts = self.load()
        h = str(host or "").strip().lower()
        for item in os.environ.get("FLEET_HOST_MACHINES", "").split():
            k, _, v = item.partition("=")
            if v and k.strip().lower() == h:
                return v.strip().lower()
        return hosts.get(h, h)

    def machine_enabled(self, machine, model) -> bool:
        machines, _ = self.load()
        rule = machines.get(str(machine or "").lower())
        if rule is None or not model:
            return True
        n = norm(model)
        if any(fnmatch.fnmatchcase(n, p) for p in rule["disable"]):
            return False
        return any(fnmatch.fnmatchcase(n, p) for p in rule["enable"])

    def pins(self, machine) -> dict:
        """{normalised model: digest} pinned on the machine (or the machine behind a host name)."""
        machines, _ = self.load()
        return dict((machines.get(self.machine_of(machine)) or {}).get("pin") or {})

    def warm(self, machine) -> list:
        machines, _ = self.load()
        return list((machines.get(self.machine_of(machine)) or {}).get("warm") or [])

    def policy(self, machine, model) -> dict:
        """Why a model is (not) enabled on a machine: {enabled, state, rule, pin}.
        state: enabled | disabled-exact (an exact "disable" entry, what the dashboard writes) | disabled-rule (a glob
        "disable" entry) | not-enabled (no "enable" entry matches) | unlisted (machine not in the file: all enabled)."""
        machines, _ = self.load()
        m = str(machine or "").lower()
        rule = machines.get(m)
        n = norm(model)
        if rule is None:
            return {"enabled": True, "state": "unlisted", "rule": None, "pin": None}
        pin = rule.get("pin", {}).get(n)
        exact = [p for p in rule["disable"] if p == n]
        if exact:
            return {"enabled": False, "state": "disabled-exact", "rule": exact[0], "pin": pin}
        globs = [p for p in rule["disable"] if fnmatch.fnmatchcase(n, p)]
        if globs:
            return {"enabled": False, "state": "disabled-rule", "rule": globs[0], "pin": pin}
        en = [p for p in rule["enable"] if fnmatch.fnmatchcase(n, p)]
        if not en:
            return {"enabled": False, "state": "not-enabled", "rule": None, "pin": pin}
        return {"enabled": True, "state": "enabled", "rule": en[0], "pin": pin}

    def model_enabled(self, host, model) -> bool:
        return self.machine_enabled(self.machine_of(host), model)

    def enabled_models(self, machine, catalogue) -> list:
        m = self.machine_of(machine)
        return [c for c in catalogue if self.machine_enabled(m, c)]


_default = HostModels()


# ---------------------------------------------------------------- writes (dashboard policy and settings)
class PolicyConflict(Exception):
    """Enabling would need a glob entry changed: refused, the user edits the glob in Settings."""

    def __init__(self, msg, rule=None):
        super().__init__(msg)
        self.rule = rule


def _write_path(path=None) -> str:
    return path or writable_path("host-models.json")


def _read_raw(path) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        data = {}
    if not isinstance(data, dict):
        raise ValueError(f"{path}: top level must be an object")
    data.setdefault("machines", {})
    data.setdefault("hosts", {})
    if not isinstance(data["machines"], dict) or not isinstance(data["hosts"], dict):
        raise ValueError(f"{path}: machines and hosts must be objects")
    return data


def dumps(data: dict) -> str:
    """Readable layout like the hand-written file: _doc one line per item, one line per machine and for hosts."""
    j = lambda v: json.dumps(v, ensure_ascii=False)   # noqa: E731
    parts = []
    for k, v in data.items():
        if k == "_doc" and isinstance(v, list):
            parts.append('  "_doc": [\n' + ",\n".join("    " + j(x) for x in v) + "\n  ]")
        elif k == "machines" and isinstance(v, dict):
            inner = ",\n".join(f"    {j(mk)}: {j(mv)}" for mk, mv in v.items())
            parts.append('  "machines": {\n' + inner + "\n  }" if inner else '  "machines": {}')
        else:
            parts.append(f"  {j(k)}: {j(v)}")
    return "{\n" + ",\n".join(parts) + "\n}\n"


def atomic_write_text(path: str, text: str) -> None:
    d = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(prefix=".tmp-" + os.path.basename(path) + "-", dir=d)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        try:
            os.chmod(tmp, os.stat(path).st_mode & 0o777)
        except OSError:
            os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _modify(fn, path=None):
    """Read-modify-write under an exclusive lock. fn(data) mutates data and returns a result; written only if changed."""
    path = _write_path(path)
    with open(path + ".lock", "a") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        data = _read_raw(path)
        before = json.dumps(data, sort_keys=True)
        res = fn(data)
        changed = json.dumps(data, sort_keys=True) != before
        if changed:
            atomic_write_text(path, dumps(data))
        return changed, res


def _machine_rule(data, machine) -> dict:
    m = str(machine or "").strip().lower()
    if not re.fullmatch(r"[a-z0-9][a-z0-9_.-]{0,40}", m):
        raise ValueError(f"bad machine name {machine!r}")
    for k in list(data["machines"]):
        if str(k).lower() == m:
            r = data["machines"][k]
            if not isinstance(r, dict):
                raise ValueError(f"machine {k!r}: expected an object")
            r.setdefault("enable", ["*"])
            r.setdefault("disable", [])
            for f in ("enable", "disable"):
                if isinstance(r[f], str):
                    r[f] = [r[f]]
            return r
    r = data["machines"][m] = {"enable": ["*"], "disable": []}
    return r


def set_enabled(machine, model, enabled: bool, path=None) -> tuple[bool, dict]:
    """Policy only (nothing is downloaded or deleted). Disable: add the exact ref to "disable". Enable: drop exact
    "disable" entries for the ref and, when no "enable" entry matches, add the exact ref to "enable". A glob "disable"
    entry is never edited here: PolicyConflict names it. -> (changed, {"added": [...], "removed": [...]})."""
    n = norm(model)
    if not n or _GLOB.search(n):
        raise ValueError(f"bad model name {model!r}")

    def f(data):
        r = _machine_rule(data, machine)
        out = {"added": [], "removed": []}
        if not enabled:
            if not any(_pattern(p) == n for p in r["disable"]):
                r["disable"].append(n)
                out["added"].append(("disable", n))
            return out
        keep = [p for p in r["disable"] if _pattern(p) != n]
        for p in r["disable"]:
            if _pattern(p) == n:
                out["removed"].append(("disable", p))
        globs = [p for p in keep if fnmatch.fnmatchcase(n, _pattern(p))]
        if globs:
            raise PolicyConflict(f"{n} is disabled on {str(machine).lower()} by the rule {globs[0]!r}: change that rule in Settings "
                                 "(the dashboard never edits a glob for you)", globs[0])
        r["disable"] = keep
        if not any(fnmatch.fnmatchcase(n, _pattern(p)) for p in r["enable"]):
            r["enable"].append(n)
            out["added"].append(("enable", n))
        return out
    return _modify(f, path)


def set_enabled_many(machine, models, enabled: bool, path=None) -> tuple[bool, dict]:
    """Atomically enable or disable several concrete model refs on one machine.

    This is the policy operation behind Settings' GPU bulk controls. A fitting
    model disabled by an operator glob is reported before any change is made;
    this helper never edits or bypasses a glob.
    """
    if not isinstance(models, (list, tuple)):
        raise ValueError("models must be a list")
    names = []
    seen = set()
    for model in models:
        n = norm(model)
        if not n or _GLOB.search(n):
            raise ValueError(f"bad model name {model!r}")
        if n not in seen:
            seen.add(n)
            names.append(n)

    def f(data):
        r = _machine_rule(data, machine)
        out = {"added": [], "removed": []}
        if enabled:
            blocked = []
            for n in names:
                keep = [p for p in r["disable"] if _pattern(p) != n]
                globs = [p for p in keep if fnmatch.fnmatchcase(n, _pattern(p))]
                if globs:
                    blocked.append((n, globs[0]))
            if blocked:
                n, rule = blocked[0]
                raise PolicyConflict(
                    f"{n} is disabled on {str(machine).lower()} by the rule {rule!r}: change that rule in Settings "
                    "(the dashboard never edits a glob for you)",
                    rule,
                )
            for n in names:
                old = list(r["disable"])
                r["disable"] = [p for p in r["disable"] if _pattern(p) != n]
                for p in old:
                    if _pattern(p) == n:
                        out["removed"].append(("disable", p))
                if not any(fnmatch.fnmatchcase(n, _pattern(p)) for p in r["enable"]):
                    r["enable"].append(n)
                    out["added"].append(("enable", n))
        else:
            existing = {_pattern(p) for p in r["disable"]}
            for n in names:
                if n not in existing:
                    r["disable"].append(n)
                    existing.add(n)
                    out["added"].append(("disable", n))
        return out
    return _modify(f, path)


def apply_enabled_set(machine, enabled_models, catalogue, path=None) -> tuple[bool, dict]:
    """Atomically make ``catalogue`` follow ``enabled_models`` for one machine.

    Installed models that do not fit are disabled by exact rule; fitting models
    are enabled by removing an exact disable. Operator globs remain authoritative.
    """
    if not isinstance(enabled_models, (list, tuple)) or not isinstance(catalogue, (list, tuple)):
        raise ValueError("enabled_models and catalogue must be lists")
    desired = {norm(m) for m in enabled_models if norm(m)}
    known = {norm(m) for m in catalogue if norm(m)}
    disabled = known - desired

    def f(data):
        r = _machine_rule(data, machine)
        out = {"enabled": [], "disabled": [], "kept_disabled_by_rule": []}
        blocked = []
        for n in sorted(desired):
            keep = [p for p in r["disable"] if _pattern(p) != n]
            globs = [p for p in keep if fnmatch.fnmatchcase(n, _pattern(p))]
            if globs:
                blocked.append((n, globs[0]))
        if blocked:
            n, rule = blocked[0]
            raise PolicyConflict(
                f"{n} is disabled on {str(machine).lower()} by the rule {rule!r}: change that rule in Settings "
                "(the dashboard never edits a glob for you)",
                rule,
            )
        for n in sorted(desired):
            r["disable"] = [p for p in r["disable"] if _pattern(p) != n]
            if not any(fnmatch.fnmatchcase(n, _pattern(p)) for p in r["enable"]):
                r["enable"].append(n)
            out["enabled"].append(n)
        exact = {_pattern(p) for p in r["disable"]}
        for n in sorted(disabled):
            globs = [p for p in r["disable"] if fnmatch.fnmatchcase(n, _pattern(p))]
            if globs:
                out["kept_disabled_by_rule"].append({"model": n, "rule": globs[0]})
            elif n not in exact:
                r["disable"].append(n)
                exact.add(n)
            out["disabled"].append(n)
        return out
    return _modify(f, path)


def set_pin(machine, model, digest, path=None) -> tuple[bool, dict]:
    """Pin a model to a digest on a machine (digest None/"" = unpin)."""
    n = norm(model)
    if not n or _GLOB.search(n):
        raise ValueError(f"bad model name {model!r}")
    if digest:
        digest = str(digest).lower()
        if not digest.startswith("sha256:"):
            digest = "sha256:" + digest
        if not DIGEST_RE.match(digest):
            raise ValueError("pin needs a full sha256 digest")

    def f(data):
        r = _machine_rule(data, machine)
        pins = r.get("pin") if isinstance(r.get("pin"), dict) else {}
        old = {k: v for k, v in pins.items() if norm(k) == n}
        for k in old:
            del pins[k]
        if digest:
            pins[n] = digest
        if pins:
            r["pin"] = pins
        else:
            r.pop("pin", None)
        return {"old": next(iter(old.values()), None), "new": digest or None}
    return _modify(f, path)


def validate_globs(v, field) -> list:
    if not isinstance(v, list) or any(not isinstance(x, str) for x in v):
        raise ValueError(f"{field} must be a list of strings")
    out = []
    for x in v:
        x = x.strip()
        if not x:
            continue
        if len(x) > 200 or not re.fullmatch(r"[A-Za-z0-9_.:/*?\[\]!+@-]+", x):
            raise ValueError(f"{field}: bad entry {x!r}")
        out.append(x)
    return out


def set_machine(machine, enable=None, disable=None, pin=None, path=None, warm=None) -> tuple[bool, dict]:
    """Settings page: replace a machine's enable / disable lists, pins and/or warm list (validated)."""
    en = validate_globs(enable, "enable") if enable is not None else None
    dis = validate_globs(disable, "disable") if disable is not None else None
    pins = None
    if pin is not None:
        if not isinstance(pin, dict):
            raise ValueError("pin must be an object {model: digest}")
        pins = {}
        for k, v in pin.items():
            n = norm(k)
            if _GLOB.search(n) or not DIGEST_RE.match(str(v).lower()):
                raise ValueError(f"bad pin {k!r}: {v!r}")
            pins[n] = str(v).lower()
    wl = None
    if warm is not None:
        wl = validate_globs(warm, "warm")
        if any(_GLOB.search(x) for x in wl):
            raise ValueError("warm: concrete model refs only (no globs)")

    def f(data):
        r = _machine_rule(data, machine)
        old = {"enable": list(r["enable"]), "disable": list(r["disable"]), "pin": dict(r.get("pin") or {}), "warm": list(r.get("warm") or [])}
        if en is not None:
            r["enable"] = en
        if dis is not None:
            r["disable"] = dis
        if pins is not None:
            if pins:
                r["pin"] = pins
            else:
                r.pop("pin", None)
        if wl is not None:
            if wl:
                r["warm"] = wl
            else:
                r.pop("warm", None)
        return {"old": old, "new": {"enable": r["enable"], "disable": r["disable"], "pin": dict(r.get("pin") or {}),
                                    "warm": list(r.get("warm") or [])}}
    return _modify(f, path)


def pins_for(machine) -> dict:
    try:
        return _default.pins(machine)
    except Exception:                              # noqa: BLE001
        return {}


def model_enabled(host_name, model) -> bool:
    """True unless host-models.json disables `model` on the machine behind fleet host `host_name`."""
    try:
        return _default.model_enabled(host_name, model)
    except Exception:                              # noqa: BLE001 - never let routing break on this
        return True


def machine_of(host) -> str:
    """Public host-to-machine mapping used by Settings policy writes."""
    return _default.machine_of(host)


def enabled_models(machine, catalogue) -> list:
    try:
        return _default.enabled_models(machine, list(catalogue))
    except Exception:                              # noqa: BLE001
        return list(catalogue)


def read_catalogue(path=None) -> list:
    path = path or active_path("models.txt")
    out = []
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.split("#", 1)[0].strip()
            if line:
                out.append(line)
    return out


def main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    ls = sub.add_parser("list")
    ls.add_argument("machine")
    ls.add_argument("--catalogue")
    ck = sub.add_parser("check")
    ck.add_argument("machine")
    ck.add_argument("model")
    pn = sub.add_parser("pinned")
    pn.add_argument("machine")
    wm = sub.add_parser("warm")
    wm.add_argument("machine")
    pa = sub.add_parser("path")
    pa.add_argument("name", choices=sorted(POLICY_FILES))
    a = ap.parse_args(argv)
    if a.cmd == "path":
        print(active_path(a.name))
        return 0
    if a.cmd == "warm":
        try:
            for m in _default.warm(a.machine):
                print(m)
        except Exception:                          # noqa: BLE001 - warm-models.sh falls back to its arguments
            pass
        return 0
    if a.cmd == "pinned":
        for m, d in sorted(pins_for(a.machine).items()):
            print(f"{m}\t{d}")
        return 0
    if a.cmd == "list":
        for m in enabled_models(a.machine, read_catalogue(a.catalogue)):
            print(m)
        return 0
    return 0 if model_enabled(a.machine, a.model) else 1


if __name__ == "__main__":
    sys.exit(main())
