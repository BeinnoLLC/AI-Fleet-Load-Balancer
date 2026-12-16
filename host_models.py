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
  * disabling only stops routing and syncing: nothing is ever deleted from a disk
Names are compared case-insensitively after the fleet's usual normalisation: a missing tag becomes
":latest" and a "-ctx64k" variant suffix is ignored (glm-4.7-flash == glm-4.7-flash:latest).
"""
import fnmatch
import json
import os
import re
import sys
import threading

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_PATH = os.path.join(HERE, "fleet", "host-models.json")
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
        self._warned = None
        self._lock = threading.Lock()

    def _path(self) -> str:
        return self.path or os.environ.get("FLEET_HOST_MODELS") or DEFAULT_PATH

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
                    parsed[str(name).lower()] = {"enable": _globs(rule.get("enable", ["*"])),
                                                 "disable": _globs(rule.get("disable", []))}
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


def enabled_models(machine, catalogue) -> list:
    try:
        return _default.enabled_models(machine, list(catalogue))
    except Exception:                              # noqa: BLE001
        return list(catalogue)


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
