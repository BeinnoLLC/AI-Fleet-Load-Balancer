#!/usr/bin/env python3
"""Which models are enabled on which machine (fleet/host-models.json).

One small, dependency-free module shared by routing (gpu_monitor, fleet_admission, ollama_front),
model syncing (fleet/fleet-sync.sh, fleet/model_hub.py) and a CLI:

  python3 host_models.py list  <machine> [--catalogue FILE]   models.txt entries enabled on the machine
  python3 host_models.py check <machine> <model>              exit 0 = enabled, 1 = disabled

Rules
  * a model is enabled on a machine when it matches any "enable" glob and no "disable" glob
  * a machine that is not listed, or a missing file, means everything is enabled (today's behaviour)
  * a malformed file fails OPEN (logged once, everything enabled): a typo must never take the fleet down
  * the file is re-read when its mtime changes, so edits apply without a restart
  * edits made from the dashboard go to fleet/host-models.local.json (untracked, same format, see .gitignore):
    when it exists and parses it is used INSTEAD of the tracked fleet/host-models.json (a bad local file is
    logged once and the tracked one is used); env FLEET_HOST_MODELS beats both. `git pull` never touches it.
  * disabling only stops routing and syncing: nothing is ever deleted from a disk
Names are compared case-insensitively after the fleet's usual normalisation: a missing tag becomes
":latest" and a "-ctx64k" variant suffix is ignored (glm-4.7-flash == glm-4.7-flash:latest).
"""
import copy
import fnmatch
import json
import os
import re
import sys
import tempfile
import threading

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_PATH = os.path.join(HERE, "fleet", "host-models.json")
LOCAL_PATH = os.path.join(HERE, "fleet", "host-models.local.json")
MAX_NAME = 200
MAX_ENTRIES = 500
_GLOB_CHARS = re.compile(r"[*?\[\]]")
_CTRL = re.compile(r"[\x00-\x1f\x7f]")
_edit_lock = threading.RLock()
_CTX_SUFFIX = re.compile(r"-ctx\d+k$")
_GLOB = re.compile(r"[*?\[]")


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
        self._source = None
        self._raw = None
        self._warned = None
        self._lock = threading.Lock()

    def _paths(self) -> list:
        """Candidate files, best first: an explicit path / env FLEET_HOST_MODELS alone, else local then tracked."""
        explicit = self.path or os.environ.get("FLEET_HOST_MODELS")
        if explicit:
            return [explicit]
        return [os.environ.get("FLEET_HOST_MODELS_LOCAL") or LOCAL_PATH, DEFAULT_PATH]

    def _path(self) -> str:
        return self._paths()[0]

    def _warn(self, path, why):
        if self._warned != (path, why):
            self._warned = (path, why)
            print(f"[host_models] {path}: {why} - treating every model as enabled", file=sys.stderr, flush=True)

    def _warn_fallback(self, path, why):
        if self._warned != (path, why):
            self._warned = (path, why)
            print(f"[host_models] {path}: {why} - using the tracked host-models.json instead", file=sys.stderr, flush=True)

    @staticmethod
    def _read(path):
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            raise ValueError("top level must be an object")
        machines = data.get("machines") or {}
        hosts = data.get("hosts") or {}
        if not isinstance(machines, dict) or not isinstance(hosts, dict):
            raise ValueError('"machines" and "hosts" must be objects')
        parsed = {}
        for name, rule in machines.items():
            if not isinstance(rule, dict):
                raise ValueError(f"machine {name!r}: expected an object")
            parsed[str(name).lower()] = {"enable": _globs(rule.get("enable", ["*"])),
                                         "disable": _globs(rule.get("disable", []))}
        return data, parsed, {str(k).lower(): str(v).lower() for k, v in hosts.items()}

    def _resolve(self):
        """-> (path or None, raw data or None, machines, hosts): the first candidate that exists and parses."""
        paths = self._paths()
        bad = None
        for i, path in enumerate(paths):
            if not os.path.exists(path):
                continue
            try:
                data, machines, hosts = self._read(path)
                self._warned = None if bad is None else self._warned
                return path, data, machines, hosts
            except Exception as exc:               # noqa: BLE001 - fail open on any bad edit
                why = f"unreadable ({type(exc).__name__}: {exc})"
                if i + 1 < len(paths):
                    bad = True
                    self._warn_fallback(path, why)
                else:
                    self._warn(path, why)
                    return None, None, {}, {}
        return None, None, {}, {}

    def _signature(self):
        sig = []
        for p in self._paths():
            try:
                st = os.stat(p)
                sig.append((p, st.st_mtime_ns, st.st_size, st.st_ino))
            except OSError:
                sig.append((p, None, None, None))  # absent file: no warning
        return tuple(sig)

    def _refresh(self):
        sig = self._signature()
        with self._lock:
            if sig != self._sig:
                self._sig = sig
                self._source, self._raw, self._machines, self._hosts = self._resolve()
            return self._machines, self._hosts

    def load(self):
        return self._refresh()

    def source(self):
        """(path of the file in effect or None, its raw JSON object or None)."""
        self._refresh()
        return self._source, self._raw

    def write_path(self) -> str:
        """Where dashboard edits are written: the explicit / env file when set, else the untracked local file."""
        explicit = self.path or os.environ.get("FLEET_HOST_MODELS")
        return explicit or os.environ.get("FLEET_HOST_MODELS_LOCAL") or LOCAL_PATH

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

    def model_enabled(self, host, model) -> bool:
        return self.machine_enabled(self.machine_of(host), model)

    def enabled_models(self, machine, catalogue) -> list:
        m = self.machine_of(machine)
        return [c for c in catalogue if self.machine_enabled(m, c)]


_default = HostModels()


def model_enabled(host_name, model) -> bool:
    """True unless host-models.json disables `model` on the machine behind fleet host `host_name`."""
    try:
        return _default.model_enabled(host_name, model)
    except Exception:                              # noqa: BLE001 - never let routing break on this
        return True


def machine_of_host(host) -> str:
    try:
        return _default.machine_of(host)
    except Exception:                              # noqa: BLE001
        return str(host or "").lower()


def enabled_models(machine, catalogue) -> list:
    try:
        return _default.enabled_models(machine, list(catalogue))
    except Exception:                              # noqa: BLE001
        return list(catalogue)


# ---------------------------------------------------------------- editing (dashboard)
def _clean_entry(v, what) -> str:
    s = str(v).strip() if isinstance(v, str) else ""
    if not s or len(s) > MAX_NAME or _CTRL.search(s):
        raise ValueError(f"{what}: expected a non-empty string up to {MAX_NAME} characters without control characters")
    return s


def validate_model(model) -> str:
    """A model name for a single enable/disable toggle: exact (no glob characters)."""
    s = _clean_entry(model, "model")
    if _GLOB_CHARS.search(s):
        raise ValueError("model: wildcard characters are not allowed here (edit the whole config for patterns)")
    return s


def validate_config(cfg) -> dict:
    """Return a normalised copy of a whole config or raise ValueError. Keys other than machines / hosts must start
    with an underscore (documentation)."""
    if not isinstance(cfg, dict):
        raise ValueError("config must be a JSON object")
    out = {}
    for k, v in cfg.items():
        if k in ("machines", "hosts"):
            continue
        if not (isinstance(k, str) and k.startswith("_")):
            raise ValueError(f"unknown key {k!r}")
        out[k] = copy.deepcopy(v)
    machines, hosts = cfg.get("machines", {}), cfg.get("hosts", {})
    if not isinstance(machines, dict) or not isinstance(hosts, dict):
        raise ValueError('"machines" and "hosts" must be objects')
    if len(machines) > 64 or len(hosts) > 64:
        raise ValueError("too many machines or hosts")
    om, oh = {}, {}
    for name, rule in machines.items():
        n = _clean_entry(name, "machine name").lower()
        if not isinstance(rule, dict) or set(rule) - {"enable", "disable"}:
            raise ValueError(f"machine {n!r}: expected an object with enable / disable lists")
        lists = {}
        for key, default in (("enable", ["*"]), ("disable", [])):
            v = rule.get(key, default)
            if not isinstance(v, list) or len(v) > MAX_ENTRIES:
                raise ValueError(f"machine {n!r}: {key} must be a list of up to {MAX_ENTRIES} strings")
            lists[key] = [_clean_entry(x, f"machine {n!r} {key} entry") for x in v]
        om[n] = lists
    for h, m in hosts.items():
        oh[_clean_entry(h, "host name").lower()] = _clean_entry(m, "host's machine").lower()
    out["machines"], out["hosts"] = om, oh
    return out


def _entry_matches(entry, n) -> bool:
    p = _pattern(entry)
    return bool(p) and fnmatch.fnmatchcase(n, p)


def _is_exact(entry, n) -> bool:
    return _pattern(entry) == n


def known_machines(raw) -> list:
    raw = raw or {}
    out = set(str(k).lower() for k in (raw.get("machines") or {}))
    out |= set(str(v).lower() for v in (raw.get("hosts") or {}).values())
    return sorted(out)


def set_enabled(raw, machine, model, enabled, known=()) -> tuple:
    """Pure minimal edit of a raw config: (new raw, changed). Adds or removes exact entries only; a pattern in
    `disable` that covers the model is replaced by exact entries for the other `known` models it covered, so no
    other model changes state. Never touches model files."""
    cfg = copy.deepcopy(raw) if isinstance(raw, dict) else {}
    machines = cfg.setdefault("machines", {})
    if not isinstance(machines, dict):
        raise ValueError('"machines" must be an object')
    key = next((k for k in machines if str(k).lower() == machine), machine)
    rule = machines.get(key)
    if not isinstance(rule, dict):
        rule = machines[key] = {"enable": ["*"], "disable": []}
    en, dis = rule.setdefault("enable", ["*"]), rule.setdefault("disable", [])
    if isinstance(en, str):
        en = rule["enable"] = [en]
    if isinstance(dis, str):
        dis = rule["disable"] = [dis]
    n = norm(model)
    before = (list(en), list(dis))

    def on():
        return any(_entry_matches(e, n) for e in en) and not any(_entry_matches(e, n) for e in dis)

    if enabled:
        for e in [e for e in dis if _entry_matches(e, n)]:
            dis.remove(e)
            if not _is_exact(e, n):
                for k in known:
                    kn = norm(k)
                    if kn != n and _entry_matches(e, kn) and not any(_entry_matches(d, kn) for d in dis):
                        dis.append(str(k))
        if not any(_entry_matches(e, n) for e in en):
            en.append(model)
    else:
        for e in [e for e in en if _is_exact(e, n)]:
            en.remove(e)
        if on():                                   # still allowed by an enable pattern: add an exact disable
            dis.append(model)
    return cfg, (en, dis) != before


def raw_config() -> dict:
    """The effective raw config (file in effect, else an empty skeleton) as a deep copy."""
    _, raw = _default.source()
    if isinstance(raw, dict):
        return copy.deepcopy(raw)
    return {"machines": {}, "hosts": {"vulcan-g0": "vulcan", "vulcan-g1": "vulcan"}}


def effective() -> dict:
    """{"config": raw, "source": path or None, "kind": env|local|tracked|none, "write_path", "machines": [...]}."""
    path, raw = _default.source()
    if path is None:
        kind = "none"
    elif os.environ.get("FLEET_HOST_MODELS"):
        kind = "env"
    else:
        kind = "local" if os.path.abspath(path) == os.path.abspath(_default.write_path()) else "tracked"
    cfg = raw if isinstance(raw, dict) else {"machines": {}, "hosts": {}}
    return {"config": copy.deepcopy(cfg), "source": path, "kind": kind, "write_path": _default.write_path(),
            "machines": known_machines(cfg)}


def write_config(cfg) -> str:
    """Validate and atomically write `cfg` (tmp file + rename) to the local override. Returns the path."""
    cfg = validate_config(cfg)
    path = _default.write_path()
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".host-models.", suffix=".tmp", dir=os.path.dirname(path) or ".")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(cfg, fh, indent=1, sort_keys=False)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return path


def apply_enable(machine, model, enabled, known=()) -> dict:
    """Validated read-modify-write of one machine / model toggle. Raises ValueError on bad input."""
    if not isinstance(enabled, bool):
        raise ValueError("enabled must be true or false")
    model = validate_model(model)
    with _edit_lock:
        raw = raw_config()
        m = str(machine or "").strip().lower()
        if m not in known_machines(raw):
            raise ValueError(f"unknown machine {machine!r}: known machines are {', '.join(known_machines(raw)) or 'none'}")
        known = [str(k) for k in (known or ()) if isinstance(k, str) and 0 < len(k) <= MAX_NAME and not _CTRL.search(k)][:2000]
        new, changed = set_enabled(raw, m, model, enabled, known)
        path = write_config(new) if changed else _default.write_path()
        return {"changed": changed, "path": path}


def replace_config(cfg) -> dict:
    with _edit_lock:
        return {"path": write_config(cfg)}


def read_catalogue(path=None) -> list:
    path = path or os.path.join(HERE, "fleet", "models.txt")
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
    a = ap.parse_args(argv)
    if a.cmd == "list":
        for m in enabled_models(a.machine, read_catalogue(a.catalogue)):
            print(m)
        return 0
    return 0 if model_enabled(a.machine, a.model) else 1


if __name__ == "__main__":
    sys.exit(main())
