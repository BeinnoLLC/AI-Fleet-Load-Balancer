"""Human-GPU-use detection ("yield to the user").

A host that a person is actively using (game, Blender, video editor, browser with GPU
load, ...) must stay responsive, so the fleet stops routing to it for N minutes, lets
in-flight requests finish, and unloads its Ollama models. This module only DETECTS; the
front / fleet-agent own routing and unloading.

Config lives in fleet_hosts.json, per host entry, key "user_yield":
  {"enabled": true, "minutes": 15, "util_pct": 15, "vram_mb": 1500, "sustain_s": 30,
   "idle_s": 300, "strong_util_pct": 50,
   "ignore": ["extra-process-name", ...], "deny": ["steam", "blender", ...]}
Rules (a process counts as USER use unless ignored):
  * deny-listed process with any real GPU footprint (>=150 MB or sm>=2%)  -> user use
  * sum(sm%) of user processes >= strong_util_pct                          -> user use
  * (sum(sm%) >= util_pct OR sum(fb MB) >= vram_mb) AND a human session
    with recent input (logind IdleHint=no, unlocked, graphical)            -> user use
Any of those must hold continuously for sustain_s before the host yields.
"""
from __future__ import annotations

import os
import subprocess
import time
from dataclasses import dataclass, field

# Never user use: AI serving, compositor/baseline, voice, renders (they use the render lease).
DEFAULT_IGNORE = (
    "ollama", "llama-server", "ollama_llama_server", "xorg", "xwayland", "gnome-shell",
    "gnome-remote-de", "gnome-remote-desktop", "nvidia-persistenced", "gdm", "mutter",
    "kwin", "plasmashell", "sddm", "lightdm",
)
# cmdline fragments that mark non-human GPU work
DEFAULT_IGNORE_CMD = ("comfyui", "hermes-speech", "hermes-voice", "voice-server", "ollama",
                      "llama-server", "openjev", "fleet-agent")
DEFAULT_DENY = ("steam", "steamwebhelper", "blender", "obs", "vlc", "mpv", "kdenlive",
                "davinci", "resolve", "premiere", "handbrake", "godot", "unity", "unrealeditor",
                "wine", "proton", "lutris", "retroarch", "minecraft", "java-game")

DEFAULTS = {
    "enabled": True, "minutes": 15, "util_pct": 15, "vram_mb": 1500,
    "sustain_s": 30, "idle_s": 300, "strong_util_pct": 50,
}


@dataclass
class Proc:
    pid: int
    kind: str
    sm: float
    fb_mb: float
    name: str
    cmd: str = ""


@dataclass
class Verdict:
    in_use: bool
    reason: str = ""
    procs: list = field(default_factory=list)


def _run(args, timeout=6) -> str:
    try:
        return subprocess.run(args, capture_output=True, text=True, timeout=timeout).stdout
    except Exception:
        return ""


def read_gpu_procs() -> list[Proc]:
    """`nvidia-smi pmon` lists compute AND graphics processes with sm% and framebuffer MB."""
    out = _run(["nvidia-smi", "pmon", "-c", "1", "-s", "um"])
    cols: list[str] = []
    procs: list[Proc] = []
    for line in out.splitlines():
        if line.startswith("# gpu"):
            cols = line.lstrip("# ").split()
            continue
        if line.startswith("#") or not line.strip() or not cols:
            continue
        parts = line.split(None, len(cols) - 1)
        if len(parts) < len(cols):
            continue
        row = dict(zip(cols, parts))
        try:
            pid = int(row["pid"])
        except (KeyError, ValueError):
            continue

        def num(k):
            try:
                return float(row.get(k, "-"))
            except ValueError:
                return 0.0
        cmd = ""
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                cmd = f.read().replace(b"\0", b" ").decode("utf-8", "ignore")[:400]
        except OSError:
            pass
        name = row.get("command", "?").strip()
        try:
            with open(f"/proc/{pid}/comm") as f:
                name = f.read().strip() or name
        except OSError:
            pass
        procs.append(Proc(pid, row.get("type", ""), num("sm"), num("fb"), name, cmd))
    return procs


def human_session_active(idle_s: int = 300) -> bool:
    """A graphical (or remote-desktop) user session that is active, unlocked and not idle."""
    for line in _run(["loginctl", "list-sessions", "--no-legend"]).splitlines():
        sid = line.split()[0] if line.split() else ""
        if not sid:
            continue
        info = {}
        for kv in _run(["loginctl", "show-session", sid, "-p", "Active", "-p", "Type", "-p", "Class",
                        "-p", "IdleHint", "-p", "LockedHint"]).splitlines():
            if "=" in kv:
                k, v = kv.split("=", 1)
                info[k] = v
        if (info.get("Class") == "user" and info.get("Type") in ("wayland", "x11", "mir")
                and info.get("Active") == "yes" and info.get("IdleHint") == "no"
                and info.get("LockedHint") != "yes"):
            return True
    return False


def evaluate(procs: list[Proc], cfg: dict, session_active: bool) -> Verdict:
    c = {**DEFAULTS, **(cfg or {})}
    ign = {x.lower() for x in DEFAULT_IGNORE} | {x.lower() for x in (c.get("ignore") or [])}
    ign_cmd = [x.lower() for x in DEFAULT_IGNORE_CMD] + [x.lower() for x in (c.get("ignore_cmd") or [])]
    deny = {x.lower() for x in DEFAULT_DENY} | {x.lower() for x in (c.get("deny") or [])}
    user = []
    for p in procs:
        n = p.name.lower()
        cmd = p.cmd.lower()
        if any(n.startswith(i) for i in ign) or any(f in cmd for f in ign_cmd):
            continue
        user.append(p)
    # deny-listed: strong signal on its own
    for p in user:
        if (p.name.lower() in deny or any(p.name.lower().startswith(d) for d in deny)) and (p.fb_mb >= 150 or p.sm >= 2):
            return Verdict(True, f"deny-listed {p.name} (pid {p.pid}, {p.fb_mb:.0f} MB, sm {p.sm:.0f}%)", user)
    sm = sum(p.sm for p in user)
    fb = sum(p.fb_mb for p in user)
    top = max(user, key=lambda p: (p.sm, p.fb_mb), default=None)
    who = f"{top.name} (pid {top.pid})" if top else "?"
    if sm >= c["strong_util_pct"]:
        return Verdict(True, f"non-AI GPU util {sm:.0f}% (top {who})", user)
    if session_active and (sm >= c["util_pct"] or fb >= c["vram_mb"]):
        return Verdict(True, f"user session active + non-AI GPU util {sm:.0f}% / {fb:.0f} MB (top {who})", user)
    return Verdict(False, "", user)


class YieldState:
    """Debounce + 15 minute yield timer. `now` is injectable for tests."""

    def __init__(self, cfg: dict | None = None, sampler=None, session_fn=None, now=time.time):
        self.cfg = {**DEFAULTS, **(cfg or {})}
        self.sampler = sampler or read_gpu_procs
        self.session_fn = session_fn or (lambda: human_session_active(self.cfg["idle_s"]))
        self.now = now
        self.hot_since: float | None = None
        self.until = 0.0
        self.reason = ""
        self.events: list[tuple] = []   # (ts, kind, reason) for logging/tests

    @property
    def yielded(self) -> bool:
        return self.cfg["enabled"] and self.now() < self.until

    def status(self) -> dict:
        return {"yielded": bool(self.yielded), "yield_until": self.until if self.yielded else None,
                "yield_reason": self.reason if self.yielded else None,
                "user_yield_enabled": bool(self.cfg["enabled"])}

    def _eval(self) -> Verdict:
        """Manual switch: touch ~/.cache/openjev/force-yield to make this host yield (rm to release)."""
        ff = self.cfg.get("force_file") or os.path.expanduser("~/.cache/openjev/force-yield")
        if os.path.exists(ff):
            return Verdict(True, f"forced by {ff}")
        return evaluate(self.sampler(), self.cfg, self.session_fn())

    def tick(self) -> str | None:
        """Advance the state machine; returns 'yield' | 'extend' | 'resume' on a transition."""
        if not self.cfg["enabled"]:
            return None
        t = self.now()
        if self.yielded:
            return None  # re-check only when the window ends
        if self.until and t >= self.until:
            # window over: re-check right now
            v = self._eval()
            if v.in_use:
                self.until = t + self.cfg["minutes"] * 60
                self.reason = v.reason
                self.events.append((t, "extend", v.reason))
                return "extend"
            self.until = 0.0
            self.hot_since = None
            self.events.append((t, "resume", self.reason))
            r, self.reason = self.reason, ""
            return "resume"
        v = self._eval()
        if not v.in_use:
            self.hot_since = None
            return None
        if self.hot_since is None:
            self.hot_since = t
        if t - self.hot_since >= self.cfg["sustain_s"]:
            self.until = t + self.cfg["minutes"] * 60
            self.reason = v.reason
            self.hot_since = None
            self.events.append((t, "yield", v.reason))
            return "yield"
        return None
