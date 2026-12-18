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

HARD RULE (2026-12-11, "delegate work to a GPU if and only if it has no user activity"):
  * ANY human activity makes the host ineligible: an active, unlocked graphical or
    remote-desktop session with input within idle_s (default 300 s). Input age comes from the
    compositor (GNOME Mutter IdleMonitor over the session bus; verified working on .11 and .12)
    and falls back to logind IdleHint. Session activity yields after session_sustain_s (10 s);
    GPU signals still use sustain_s. Set "session_yield": false to restore GPU-only detection.
  * The yield window is `minutes` after the LAST activity: while yielded the host is re-checked
    every few seconds and the window slides forward, so it resumes only after `minutes` of no
    activity (not `minutes` after the first detection).
An independent llama.cpp/llama-server is user work. Only Ollama's own runners are
ignored. A per-GPU front also watches GPUs occupied by its own backend descendants,
since a backend may place a runner outside its configured GPU.
Status keys (also used by fleet agents on other platforms, e.g. the Windows nodes):
  yielded (bool), yield_until (epoch s | null), yield_reason (str | null),
  user_yield_enabled (bool), user_active (bool), yield_kind ("session" | "gpu" | "forced" | null),
  backend_gpus (list | "not collected"), backend_runners (dict | "not collected").
"""
from __future__ import annotations

import os
import subprocess
import time
from urllib.parse import urlsplit
from dataclasses import dataclass, field

# Never user use: AI serving, compositor/baseline, voice, renders (they use the render lease).
DEFAULT_IGNORE = (
    "ollama", "ollama_llama_server", "xorg", "xwayland", "gnome-shell",
    "gnome-remote-de", "gnome-remote-desktop", "nvidia-persistenced", "gdm", "mutter",
    "kwin", "plasmashell", "sddm", "lightdm",
)
# cmdline fragments that mark non-human GPU work
DEFAULT_IGNORE_CMD = ("comfyui", "hermes-speech", "hermes-voice", ".hermes-voice", "hermes_voice", "voice-server",
                      "ollama", "openjev", "fleet-agent", "hex service",
                      "/.hermes/", "hermes-agent", "hermes_cli", "hermes gateway",
                      "strata")   # our own AI (Strata server on Raider :8092): never a human using the GPU
DEFAULT_DENY = ("steam", "steamwebhelper", "blender", "obs", "vlc", "mpv", "kdenlive",
                "davinci", "resolve", "premiere", "handbrake", "godot", "unity", "unrealeditor",
                "wine", "proton", "lutris", "retroarch", "minecraft", "java-game")

# Foreground / interactive applications: CPU burned by these is a human signal. Background jobs
# (builds, backups, compressors) are deliberately NOT here: they only count when combined with
# input or GPU signals.
DEFAULT_INTERACTIVE = (
    "chrome", "chromium", "firefox", "brave", "msedge", "opera", "vivaldi", "code", "cursor", "zed",
    "idea", "pycharm", "webstorm", "clion", "goland", "rider", "studio", "sublime_text", "gedit",
    "vlc", "mpv", "totem", "steam", "steamwebhelper", "obs", "blender", "gimp", "krita", "inkscape",
    "libreoffice", "soffice", "slack", "discord", "zoom", "teams", "telegram-deskto", "conduit",
    "gnome-terminal", "konsole", "xterm", "alacritty", "kitty", "wine", "lutris", "retroarch",
    "godot", "unity", "unrealeditor", "kdenlive", "davinci", "resolve", "handbrake", "claude",
)
# never a human, even when busy: AI serving, fleet, Hermes, voice, renders, system daemons
DEFAULT_CPU_IGNORE = (
    "ollama", "python", "python3", "node", "hermes", "openjev", "fleet-agent", "uvicorn",
    "comfyui", "kworker", "ksoftirqd", "systemd", "dbus", "pipewire", "pulseaudio", "gnome-shell",
    "xwayland", "xorg", "nvidia", "sshd", "rsync", "tar", "gzip", "zstd", "make", "gcc", "cc1", "rustc",
    "cargo", "ninja", "ld", "restic", "borg", "bwrap",
)

DEFAULTS = {
    "enabled": True, "minutes": 15, "util_pct": 15, "vram_mb": 1500,
    "sustain_s": 30, "idle_s": 300, "strong_util_pct": 50,
    "session_yield": True, "session_sustain_s": 10,
    # Input provenance (Linux, 2026-12-14). Mutter's idle clock is reset by ANY input: a key at the desk, a
    # remote-desktop client (the user's RDP window on another machine forwards every pointer pass), and
    # automation (ydotool / uinput). Physical devices are read from /dev/input (needs the "input" group):
    #  * local physical input counts for idle_s;
    #  * remote-desktop input counts only as a sustained burst: >= remote_min_events separate inputs within
    #    remote_idle_s, ignoring the first remote_connect_grace_s after a client connects (handshake/sync);
    #    a connected but idle client is not present;
    #  * synthetic input (virtual uinput devices, or non-physical input with no remote client) never counts.
    "evdev": True, "remote_idle_s": 120, "remote_min_events": 2, "remote_connect_grace_s": 10,
    "cpu_cores": 0.6,          # interactive apps burning >= this many cores (sum) = user signal
    "per_gpu_placement": False,  # True only if the backend can pin a request to one GPU
    "watch_signals": True,       # idle inhibitors / audio playing / NVDEC-NVENC, together with an unlocked active session
    "inhibit_ignore": ["capturing", "screen", "caffeine", "keep-awake", "keepawake", "hermes", "openjev", "fleet", "hex", "conduit", "claude"],
    "audio_ignore": ["hermes", "conduit", "hex", "speech", "voice", "kokoro", "piper", "whisper", "ollama", "comfy", "openjev", "fleet"],
    "inflight_abort_s": None,    # None: in-flight requests finish. N: abort local in-flight requests N s after the host yields
    "vm_counts_as_user": False,  # user decision 2026-12-11: VM guests never count as user activity (set true to count them)
    "vm_allow": [],              # VM names (libvirt "guest=NAME") that never count as user activity
}


class CpuSampler:
    """Per-process CPU use (in cores) between two calls, from /proc."""
    def __init__(self):
        self.prev: dict = {}
        self.t = 0.0
        self.hz = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100

    def sample(self) -> list:
        now = time.time()
        cur, out = {}, []
        try:
            pids = [d for d in os.listdir("/proc") if d.isdigit()]
        except OSError:
            return []
        for d in pids:
            try:
                with open(f"/proc/{d}/stat") as f:
                    raw = f.read()
                rp = raw.rindex(")")
                name = raw[raw.index("(") + 1:rp]
                fl = raw[rp + 2:].split()
                cur[d] = (name, int(fl[11]) + int(fl[12]))
            except (OSError, ValueError, IndexError):
                continue
        dt = now - self.t
        if self.t and dt > 0.5:
            for d, (name, ticks) in cur.items():
                pv = self.prev.get(d)
                if pv and pv[0] == name:
                    cores = (ticks - pv[1]) / self.hz / dt
                    if cores > 0.02:
                        cmd = ""
                        if cores > 0.1:
                            try:
                                with open(f"/proc/{d}/cmdline", "rb") as f:
                                    cmd = f.read().replace(b"\0", b" ").decode("utf-8", "ignore")[:300]
                            except OSError:
                                pass
                        out.append((name, cores, cmd))
        self.prev, self.t = cur, now
        return out


@dataclass
class Proc:
    pid: int
    kind: str
    sm: float
    fb_mb: float
    name: str
    cmd: str = ""
    gpu: int = 0
    dec: float = 0.0      # NVDEC %, from pmon -s u
    enc: float = 0.0      # NVENC %

    def type_is_graphics(self) -> bool:
        return "G" in (self.kind or "")


@dataclass
class Verdict:
    in_use: bool
    reason: str = ""
    procs: list = field(default_factory=list)
    kind: str = ""          # "session" | "gpu" | "cpu" | "forced" | ""
    gpus: dict = field(default_factory=dict)   # gpu index -> reason (GPUs the user is on)
    signals: list = field(default_factory=list)  # every signal that fired (for the log line)
    input_ts: float | None = None   # epoch of the last REAL input (session kind): the yield tail runs from it
    presence: dict = field(default_factory=dict)  # {signal, detail, input_ts}: evidence for the dashboard
    tail: str = ""          # supporting signals appended to the live reason


def _run(args, timeout=6) -> str:
    try:
        return subprocess.run(args, capture_output=True, text=True, timeout=timeout).stdout
    except Exception:
        return ""


def _proc_ppid(pid: int) -> int:
    with open(f"/proc/{pid}/stat") as f:
        raw = f.read()
    return int(raw[raw.rindex(")") + 2:].split()[1])


def _cmd_executable(cmd: str) -> str:
    """Return argv[0] from a sampled command line, without searching its arguments."""
    return cmd.split(None, 1)[0].lower() if cmd.strip() else ""


def _ignored_cmd(cmd: str, fragments: list[str]) -> bool:
    executable = _cmd_executable(cmd)
    return any((f in executable if f == "ollama" else f in cmd) for f in fragments)


def _ollama_runner(p: Proc) -> bool:
    if "ollama" in p.name.lower() or "ollama" in _cmd_executable(p.cmd):
        return True
    if "llama-server" not in p.name.lower() and "llama-server" not in _cmd_executable(p.cmd):
        return False
    try:
        if "ollama" in os.readlink(f"/proc/{p.pid}/exe").lower():
            return True
    except OSError:
        pass
    try:
        with open(f"/proc/{_proc_ppid(p.pid)}/comm") as f:
            return "ollama" in f.read().lower()
    except (OSError, ValueError, IndexError):
        return False


def discover_backend_gpus(procs: list[Proc], upstream: str | None = None) -> dict | None:
    """GPU -> runner (pid, MB) for this front's Ollama process tree, or None on discovery failure."""
    try:
        pid_text = os.environ.get("FLEET_BACKEND_PID")
        if pid_text:
            root = int(pid_text)
        else:
            unit = os.environ.get("FLEET_BACKEND_UNIT")
            if not unit:
                port = urlsplit(upstream or os.environ.get("OLLAMA_UPSTREAM", "http://127.0.0.1:11435")).port
                if not port:
                    return None
                listing = subprocess.run(["systemctl", "list-units", "--all", "--plain", "--no-legend", "ollama*.service"],
                                         capture_output=True, text=True, timeout=5, check=True).stdout
                for line in listing.splitlines():
                    candidate = next((part for part in line.split() if part.startswith("ollama") and part.endswith(".service")), "")
                    if not candidate.startswith("ollama") or not candidate.endswith(".service"):
                        continue
                    shown = subprocess.run(["systemctl", "show", candidate, "-p", "MainPID", "-p", "Environment"],
                                           capture_output=True, text=True, timeout=5, check=True).stdout
                    if f"OLLAMA_HOST=0.0.0.0:{port}" in shown or f"OLLAMA_HOST=127.0.0.1:{port}" in shown or f"OLLAMA_HOST=localhost:{port}" in shown:
                        unit = candidate
                        break
                if not unit:
                    return None
            shown = subprocess.run(["systemctl", "show", unit, "-p", "MainPID", "-p", "Environment"],
                                   capture_output=True, text=True, timeout=5, check=True).stdout
            root = int(next(x.partition("=")[2] for x in shown.splitlines() if x.startswith("MainPID=")))
        if root <= 0:
            return None
        parents = {}
        for name in os.listdir("/proc"):
            if name.isdigit():
                try:
                    parents[int(name)] = _proc_ppid(int(name))
                except (OSError, ValueError, IndexError):
                    continue
        if root not in parents:
            return None
        descendants = {root}
        changed = True
        while changed:
            old = len(descendants)
            descendants.update(pid for pid, parent in parents.items() if parent in descendants)
            changed = len(descendants) != old
        result = {}
        for p in procs:
            if p.pid in descendants and p.fb_mb > 0:
                result[p.gpu] = (p.pid, p.fb_mb)
        return result
    except (OSError, ValueError, StopIteration, subprocess.SubprocessError):
        return None


IS_WIN = os.name == "nt"
DEFAULT_IGNORE += ("dwm", "csrss", "system", "explorer", "searchhost", "textinputhost", "widgets", "startmenuexperiencehost",
                   "shellexperiencehost", "applicationframehost", "lockapp", "logonui", "fontdrvhost", "winlogon", "ollama app")
DEFAULT_DENY += ("epicgameslauncher", "valorant", "cs2", "dota2", "fortniteclient-win64-shipping", "gta5", "photoshop", "afterfx", "obs64", "chrome_gpu")


def _win_gpu_procs() -> list:
    """Windows has no pmon: sum '\\GPU Engine(*)\\Utilization Percentage' per pid (any engine) and name the pids."""
    import re
    ps = "(Get-Counter '\\GPU Engine(*)\\Utilization Percentage' -ErrorAction SilentlyContinue).CounterSamples | Where-Object {$_.CookedValue -gt 0} | ForEach-Object { '{0}|{1}' -f $_.InstanceName,$_.CookedValue }"
    agg: dict = {}
    for line in _run(["powershell", "-NoProfile", "-Command", ps], timeout=25).splitlines():
        inst, _, val = line.partition("|")
        m = re.search(r"pid_(\d+)_", inst)
        if m:
            try:
                agg[int(m.group(1))] = agg.get(int(m.group(1)), 0.0) + float(val)
            except ValueError:
                pass
    names = {}
    for row in _run(["tasklist", "/FO", "CSV", "/NH"]).splitlines():
        p = [x.strip('"') for x in row.split('","')]
        if len(p) > 1 and p[1].isdigit():
            names[int(p[1])] = p[0].lower().removesuffix(".exe")
    return [Proc(pid, "G", sm, 0.0, names.get(pid, "?"), "") for pid, sm in agg.items()]


def read_gpu_procs() -> list[Proc]:
    """`nvidia-smi pmon` lists compute AND graphics processes with sm% and framebuffer MB (Windows: perf counters)."""
    if IS_WIN:
        return _win_gpu_procs()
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
        try:
            gidx = int(row.get("gpu", 0))
        except ValueError:
            gidx = 0
        procs.append(Proc(pid, row.get("type", ""), num("sm"), num("fb"), name, cmd, gidx, num("dec"), num("enc")))
    return procs


def win_idle_info(max_age: float = 20.0) -> dict | None:
    """Written every 5 s by fleet_idle.py inside the user's session: {ts, idle_s, fullscreen}."""
    import json
    path = os.environ.get("FLEET_IDLE_FILE") or os.path.join(os.environ.get("ProgramData", r"C:\ProgramData"), "OpenJevFleet", "idle", "idle.json")
    try:
        d = json.load(open(path))
        return d if time.time() - d.get("ts", 0) <= max_age else None
    except (OSError, ValueError):
        return None


VM_PREFIXES = ("qemu", "kvm", "virt", "libvirt", "vboxheadless", "virtualbox", "vmware", "crosvm", "cloud-hypervisor")


def _vm_name(cmd: str) -> str:
    import re
    m = re.search(r"-name\s+(?:guest=)?([^,\s]+)", cmd or "")
    return m.group(1) if m else ""


def _mutter_idle_s(uid: int | None = None) -> float | None:
    """Seconds since the last keyboard/mouse input according to GNOME Mutter (None if unavailable)."""
    uid = os.getuid() if uid is None else uid
    if uid != os.getuid():
        return None
    env = {**os.environ, "DBUS_SESSION_BUS_ADDRESS": f"unix:path=/run/user/{uid}/bus"}
    try:
        out = subprocess.run(
            ["gdbus", "call", "--session", "--dest", "org.gnome.Mutter.IdleMonitor",
             "--object-path", "/org/gnome/Mutter/IdleMonitor/Core",
             "--method", "org.gnome.Mutter.IdleMonitor.GetIdletime"],
            capture_output=True, text=True, timeout=4, env=env).stdout
        import re
        m = re.search(r"uint64\s+(\d+)", out)
        return int(m.group(1)) / 1000.0 if m else None
    except Exception:
        return None


def _session_bus_env() -> dict:
    return {**os.environ, "DBUS_SESSION_BUS_ADDRESS": f"unix:path=/run/user/{os.getuid()}/bus",
            "XDG_RUNTIME_DIR": os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"}


def _gdbus(path: str, method: str, *args, timeout=4) -> str:
    try:
        return subprocess.run(["gdbus", "call", "--session", "--dest", "org.gnome.SessionManager",
                               "--object-path", path, "--method", method, *args],
                              capture_output=True, text=True, timeout=timeout, env=_session_bus_env()).stdout
    except Exception:
        return ""


def idle_inhibitors() -> list:
    """Active idle inhibitors (GNOME SessionManager flag 8): [(app_id, reason)]. On GNOME Wayland an app that
    uses the idle-inhibit protocol (fullscreen/playing video in a browser or player) shows up as app 'mutter'."""
    import re
    out = []
    for path in re.findall(r"/org/gnome/SessionManager/Inhibitor\d+", _gdbus("/org/gnome/SessionManager", "org.gnome.SessionManager.GetInhibitors")):
        flags = re.search(r"uint32\s+(\d+)", _gdbus(path, "org.gnome.SessionManager.Inhibitor.GetFlags"))
        if not flags or not (int(flags.group(1)) & 8):
            continue
        app = re.search(r"'([^']*)'", _gdbus(path, "org.gnome.SessionManager.Inhibitor.GetAppId"))
        why = re.search(r"'([^']*)'", _gdbus(path, "org.gnome.SessionManager.Inhibitor.GetReason"))
        out.append((app.group(1) if app else "", why.group(1) if why else ""))
    return out


def audio_playing() -> list:
    """Running (not corked, not muted) PipeWire/Pulse playback streams: [application name/binary]."""
    try:
        txt = subprocess.run(["pactl", "list", "sink-inputs"], capture_output=True, text=True, timeout=5,
                             env=_session_bus_env()).stdout
    except Exception:
        return []
    out = []
    for blk in txt.split("Sink Input #")[1:]:
        if "Corked: no" not in blk or "Mute: yes" in blk:
            continue
        import re
        name = re.search(r'application.name = "([^"]*)"', blk)
        binary = re.search(r'application.process.binary = "([^"]*)"', blk)
        out.append(((name.group(1) if name else "") + "|" + (binary.group(1) if binary else "")).strip("|"))
    return out


def audio_peak(seconds: float = 0.6) -> int | None:
    """Peak sample (0..32767) of what the running output sink is playing right now, or None if it cannot be measured.
    A browser or desktop app keeps an un-corked playback stream open all day while silent; only sound counts.
    The samples are measured and dropped, nothing is stored."""
    import struct
    env = _session_bus_env()
    try:
        sinks = subprocess.run(["pactl", "list", "short", "sinks"], capture_output=True, text=True, timeout=4, env=env).stdout
        names = [ln.split("\t")[1] for ln in sinks.splitlines() if ln.split("\t")[-1:] == ["RUNNING"] and len(ln.split("\t")) > 1]
        if not names:
            return 0
        peak = 0
        for n in names[:2]:
            r = subprocess.run(["timeout", str(seconds), "parec", "-d", n + ".monitor", "--raw", "--format=s16le",
                                "--rate=8000", "--channels=1", "--latency-msec=100"],
                               capture_output=True, timeout=seconds + 3, env=env)
            d = r.stdout[: len(r.stdout) // 2 * 2]
            if d:
                peak = max(peak, max(abs(x) for x in struct.unpack("<%dh" % (len(d) // 2), d)))
        return peak
    except Exception:
        return None


def watching_signals(cfg: dict | None = None) -> dict:
    """Someone may be watching or listening without touching input. Returns {"inhibitors": [...], "audio": [...]}
    after removing our own / configured background apps. Only meaningful together with an unlocked active session."""
    c = {**DEFAULTS, **(cfg or {})}
    if not c.get("watch_signals", True):
        return {}
    ig_i = [x.lower() for x in c.get("inhibit_ignore") or []]
    ig_a = [x.lower() for x in c.get("audio_ignore") or []]
    inh = [f"{a or '?'}: {r}" for a, r in idle_inhibitors() if not any(i in (a + " " + r).lower() for i in ig_i)]
    aud = [n for n in audio_playing() if not any(i in n.lower() for i in ig_a)]
    if aud:
        pk = audio_peak()
        if pk is None or pk < int(c.get("audio_min_peak", 150)):
            aud = []   # open but silent stream (or unmeasurable): not listening
    return {"inhibitors": inh, "audio": aud}


def remote_clients() -> list:
    """Peers connected to this host's remote desktop (GNOME Remote Desktop RDP 3389 / VNC 5900-5909)."""
    out = []
    try:
        txt = _run(["ss", "-Htn", "state", "established", "( sport = :3389 or ( sport >= :5900 and sport <= :5909 ) )"])
    except Exception:
        return []
    for ln in txt.splitlines():
        f = ln.split()
        if len(f) >= 4:
            out.append(f[3].rsplit(":", 1)[0].strip("[]").replace("::ffff:", ""))
    return sorted(set(out))


_EVDEV_SKIP = ("power button", "sleep button", "lid switch", "video bus", "hotkeys", "wmi", "gpio-keys",
               "intel hid", "hda ", "sof-hda", "pc speaker", "hdmi", "headphone", "mic", "accelerometer")


def _input_devices(text: str) -> list:
    """[(event node, name, "physical" | "virtual")] for keyboards / pointers / joysticks in /proc/bus/input/devices."""
    import re
    out = []
    for blk in (text or "").strip().split("\n\n"):
        n = re.search(r'N: Name="([^"]*)"', blk)
        h = re.search(r"H: Handlers=([^\n]*)", blk)
        sysfs = re.search(r"S: Sysfs=(\S+)", blk)
        if not (n and h):
            continue
        handlers = h.group(1).split()
        ev = next((x for x in handlers if x.startswith("event")), None)
        if not ev or not any(x.startswith(("kbd", "mouse", "js")) for x in handlers):
            continue
        name = n.group(1)
        if any(k in name.lower() for k in _EVDEV_SKIP):
            continue
        virtual = bool(sysfs and sysfs.group(1).startswith("/devices/virtual"))
        out.append((ev, name, "virtual" if virtual else "physical"))
    return out


class InputWatch:
    """Last input time per class from /dev/input: "physical" (USB/i2c/PS2 keyboards, mice, touchpads) and
    "virtual" (uinput devices such as ydotoold). Remote-desktop input injected by the compositor (GNOME Remote
    Desktop) appears in neither, so Mutter's idle clock moving without a /dev/input event means remote or
    automated input. Runs one daemon thread; only event timestamps are kept, never key codes."""

    def __init__(self, devices_file: str = "/proc/bus/input/devices", rescan_s: float = 30.0):
        self.devices_file, self.rescan_s = devices_file, rescan_s
        self.last = {"physical": 0.0, "virtual": 0.0}
        self.last_name = {"physical": "", "virtual": ""}
        self.fds: dict = {}
        self.ok = False
        self._thread = None

    def _scan(self):
        try:
            with open(self.devices_file) as f:
                text = f.read()
        except OSError:
            return
        want = {ev: (name, cls) for ev, name, cls in _input_devices(text)}
        have = {v[0]: fd for fd, v in self.fds.items()}
        for ev, fd in list(have.items()):
            if ev not in want:
                try:
                    os.close(fd)
                except OSError:
                    pass
                self.fds.pop(fd, None)
        for ev, (name, cls) in want.items():
            if ev in have:
                continue
            try:
                fd = os.open("/dev/input/" + ev, os.O_RDONLY | os.O_NONBLOCK)
            except OSError:
                continue
            self.fds[fd] = (ev, name, cls)
        self.ok = any(v[2] == "physical" for v in self.fds.values())

    def start(self) -> bool:
        if self._thread is not None:
            return self.ok
        self._scan()
        if not self.fds:
            self._thread = False
            return False
        import threading
        self._thread = threading.Thread(target=self._loop, name="input-watch", daemon=True)
        self._thread.start()
        return self.ok

    def _loop(self):
        import select
        import struct
        size = struct.calcsize("llHHi")
        next_scan = time.time() + self.rescan_s
        while True:
            try:
                r, _, _ = select.select(list(self.fds), [], [], 2.0)
            except (OSError, ValueError):
                r = []
                self._scan()
            now = time.time()
            for fd in r:
                try:
                    data = os.read(fd, size * 64)
                except OSError:
                    continue
                meta = self.fds.get(fd)
                if not meta:
                    continue
                for i in range(0, len(data) - size + 1, size):
                    typ = struct.unpack("llHHi", data[i:i + size])[2]
                    if typ in (1, 2, 3):   # EV_KEY, EV_REL, EV_ABS
                        self.last[meta[2]] = now
                        self.last_name[meta[2]] = meta[1]
                        break
            if now >= next_scan:
                next_scan = now + self.rescan_s
                self._scan()


_INPUT_WATCH: dict = {"w": None}


def input_watch(cfg: dict | None = None):
    """The process-wide InputWatch when /dev/input is readable and has a physical device, else None
    (then Mutter's idle clock is used as before, with the remote-desktop rules)."""
    c = {**DEFAULTS, **(cfg or {})}
    if not c.get("evdev", True) or os.environ.get("FLEET_EVDEV", "1") == "0" or not os.path.exists("/proc/bus/input/devices"):
        return None
    w = _INPUT_WATCH["w"]
    if w is None:
        w = _INPUT_WATCH["w"] = InputWatch()
        w.start()
    return w if w.ok else None


class RemoteInput:
    """Distinct remote-desktop input moments (Mutter idle resets with no /dev/input event) per poll, and when
    each remote peer was first seen (inputs right after a client connects are handshake/sync, not a person)."""

    def __init__(self):
        self.moments: list = []
        self.peers: dict = {}

    def note(self, peers: list, input_ts: float | None, now: float, cfg: dict) -> dict:
        for p in list(self.peers):
            if p not in peers:
                self.peers.pop(p)
        for p in peers:
            self.peers.setdefault(p, now)
        window = float(cfg.get("remote_idle_s", 120))
        grace = float(cfg.get("remote_connect_grace_s", 10))
        connected_at = max(self.peers.values()) if self.peers else None
        if (input_ts is not None and peers and not (connected_at is not None and input_ts <= connected_at + grace)
                and (not self.moments or input_ts - self.moments[-1] > 1.5)):
            self.moments.append(input_ts)
        self.moments = [m for m in self.moments if now - m <= window]
        n = len(self.moments)
        need = max(1, int(cfg.get("remote_min_events", 2)))
        last = self.moments[-1] if self.moments else None
        return {"events": n, "active": bool(peers) and n >= need and last is not None and now - last < window,
                "last": last, "window_s": window, "need": need}


_REMOTE = RemoteInput()


def classify_input(idle: float, remote: list, cfg: dict | None = None, now: float | None = None,
                   watch=None, tracker: RemoteInput | None = None) -> dict:
    """Which kind of input last reset the compositor's idle clock, and does it mean a person is present?
    Returns {active, signal: local|remote|synthetic|input, age_s, input_ts, detail}."""
    c = {**DEFAULTS, **(cfg or {})}
    now = time.time() if now is None else now
    tracker = _REMOTE if tracker is None else tracker
    idle_s = float(c.get("idle_s", 300))
    last_in = now - idle
    peers = ", ".join(remote or [])
    if watch is None:
        # No /dev/input view: Mutter only. Remote-desktop clients still need a sustained burst.
        if remote:
            r = tracker.note(remote, last_in, now, c)
            return {"active": r["active"], "signal": "remote", "age_s": idle, "input_ts": r["last"] or last_in,
                    "detail": f"remote desktop input from {peers} ({r['events']} input(s) in {r['window_s']:.0f} s, "
                              f"needs {r['need']})"}
        return {"active": idle < idle_s, "signal": "input", "age_s": idle, "input_ts": last_in,
                "detail": "keyboard/mouse input (compositor idle clock)"}
    phys = watch.last.get("physical") or 0.0
    phys_age = now - phys if phys else None
    local = None
    if phys_age is not None and phys_age < idle_s:
        local = {"active": True, "signal": "local", "age_s": phys_age, "input_ts": phys,
                 "detail": f"keyboard/mouse at the machine ({watch.last_name.get('physical') or 'physical device'})"}
    if phys_age is not None and phys_age <= idle + 2.5:
        tracker.note(remote or [], None, now, c)
        return local or {"active": False, "signal": "local", "age_s": phys_age, "input_ts": phys,
                         "detail": "keyboard/mouse at the machine"}
    virt = watch.last.get("virtual") or 0.0
    if virt and abs((now - virt) - idle) <= 2.5:
        tracker.note(remote or [], None, now, c)
        res = {"active": False, "signal": "synthetic", "age_s": idle, "input_ts": last_in,
               "detail": f"synthetic input ignored ({watch.last_name.get('virtual') or 'virtual input device'})"}
    elif remote:
        r = tracker.note(remote, last_in, now, c)
        res = {"active": r["active"], "signal": "remote", "age_s": idle, "input_ts": r["last"] or last_in,
               "detail": f"remote desktop input from {peers} ({r['events']} input(s) in {r['window_s']:.0f} s, "
                         f"needs {r['need']})" + ("" if r["active"] else ": connected but idle, not present")}
    else:
        tracker.note([], None, now, c)
        res = {"active": False, "signal": "synthetic", "age_s": idle, "input_ts": last_in,
               "detail": "non-physical input with no remote desktop connected ignored (automation)"}
    if local and not res["active"]:
        return local
    return res


def session_activity(idle_s: int = 300, cfg: dict | None = None) -> dict:
    """Is a person at this machine? Active, unlocked graphical/remote-desktop user session whose
    last input is younger than idle_s. Returns {active, idle_s, session, user, source}."""
    c = {**DEFAULTS, **(cfg or {}), "idle_s": idle_s}
    best = {"active": False, "idle_s": None, "session": None, "user": None, "source": None, "present": False}
    remote = remote_clients()
    for line in _run(["loginctl", "list-sessions", "--no-legend"]).splitlines():
        sid = line.split()[0] if line.split() else ""
        if not sid:
            continue
        info = {}
        for kv in _run(["loginctl", "show-session", sid, "-p", "Active", "-p", "Type", "-p", "Class",
                        "-p", "IdleHint", "-p", "LockedHint", "-p", "Name", "-p", "User"]).splitlines():
            if "=" in kv:
                k, v = kv.split("=", 1)
                info[k] = v
        if not (info.get("Class") == "user" and info.get("Type") in ("wayland", "x11", "mir")
                and info.get("Active") == "yes" and info.get("LockedHint") != "yes"):
            continue
        try:
            uid = int(info.get("User", ""))
        except ValueError:
            uid = None
        idle = _mutter_idle_s(uid)
        prov = None
        if idle is not None:
            active, src = idle < idle_s, "mutter"
            if c.get("input_provenance", True):
                prov = classify_input(idle, remote, c, watch=input_watch(c))
                active, idle = prov["active"], prov["age_s"]
        else:
            active, src = info.get("IdleHint") == "no", "logind"
            idle = 0.0 if active else None
        cand = {"active": active, "idle_s": idle, "session": sid, "user": info.get("Name"), "source": src, "present": True}
        if prov:
            cand.update(signal=prov["signal"], input_ts=prov["input_ts"], detail=prov["detail"])
        if cand["present"]:
            best["present"] = True
        if active and (not best["active"] or (idle or 0) < (best["idle_s"] or 1e9)):
            best = cand
        elif not best["active"] and best["session"] is None:
            best = {**cand, "present": True}
    if remote:
        best["remote"] = remote   # input typed in a remote desktop client reaches mutter's idle monitor like local input
    return best


def human_session_active(idle_s: int = 300) -> bool:
    """Back-compat: True when a person is at the machine (see session_activity)."""
    return bool(session_activity(idle_s)["active"])


def _ago(ago) -> str:
    return "just now" if not ago or ago < 1 else (f"{ago:.0f} s ago" if ago < 120 else f"{ago / 60:.0f} min ago")


def presence_text(p: dict, now: float | None = None) -> str:
    """'remote desktop input from 192.168.1.12 (3 input(s) in 120 s, needs 2), last input 14 s ago'."""
    if not p:
        return ""
    now = time.time() if now is None else now
    ts = p.get("input_ts")
    return (p.get("detail") or p.get("signal") or "input") + (f", last input {_ago(now - ts)}" if ts else "")


def _session_text(sa) -> str:
    if not isinstance(sa, dict):
        return ""
    ago = sa.get("idle_s")
    if sa.get("detail"):
        return f"{sa['detail']}, last input {_ago(ago)}, session {sa.get('session')} ({sa.get('user')})"
    when = _ago(ago)
    rem = f", remote desktop from {', '.join(sa['remote'])}" if sa.get("remote") else ""
    return f"input {when}, session {sa.get('session')} ({sa.get('user')}, via {sa.get('source')}{rem})"


SOFT_GPU_APPS = ("chrome", "chromium", "firefox", "brave", "msedge", "gnome-shell", "xwayland", "xorg", "kwin",
                 "plasmashell", "electron", "claude", "code", "slack", "discord", "teams", "zoom")


def _idx_set(v):
    if v is None or v == "":
        return None
    if isinstance(v, (list, tuple, set)):
        return {int(x) for x in v}
    return {int(v)}


_DISPLAY_CACHE: dict = {"t": 0.0, "v": set()}


def display_gpu_indexes(max_age: float = 60.0) -> set:
    """NVIDIA GPU indexes that drive a connected monitor: DRM connector status -> card PCI address ->
    nvidia-smi PCI bus id. (gnome-shell appears on every GPU of a multi-GPU host, so process lists cannot tell.)"""
    now = time.time()
    if now - _DISPLAY_CACHE["t"] < max_age:
        return set(_DISPLAY_CACHE["v"])
    out: set = set()
    try:
        import glob
        bus = {}
        for line in _run(["nvidia-smi", "--query-gpu=index,pci.bus_id", "--format=csv,noheader"]).splitlines():
            parts = [x.strip() for x in line.split(",")]
            if len(parts) == 2:
                bus[parts[1].lower().split(":", 1)[-1]] = int(parts[0])   # 00000000:01:00.0 -> 01:00.0
        for st in glob.glob("/sys/class/drm/card*-*/status"):
            try:
                if open(st).read().strip() != "connected":
                    continue
            except OSError:
                continue
            card = os.path.basename(os.path.dirname(st)).split("-", 1)[0]
            pci = os.path.basename(os.path.realpath(f"/sys/class/drm/{card}/device")).lower()   # 0000:01:00.0
            short = pci.split(":", 1)[-1]
            if short in bus:
                out.add(bus[short])
    except Exception:
        out = set()
    _DISPLAY_CACHE.update(t=now, v=set(out))
    return out


def evaluate(procs: list[Proc], cfg: dict, session_active, session_detail: str = "", cpu_procs=None, watch=None,
             display=None, backend_gpus=None) -> Verdict:
    """Is a person using this host (or, with cfg["gpu_index"], those GPUs)?

    Only real presence decides: input within idle_s (local or via a remote desktop session), watching media
    (audio playing together with video decode or an idle inhibitor), or a game/editor/heavy non-browser app on the GPU.
    These never decide alone, they are only supporting evidence in the reason: an unlocked session, the compositor
    using the display GPU, interactive CPU (browser automation, agents), an idle inhibitor, audio by itself.
    """
    c = {**DEFAULTS, **(cfg or {})}
    present = bool(session_active)
    session_dict = session_active if isinstance(session_active, dict) else None
    if isinstance(session_active, dict):
        session_detail = session_detail or _session_text(session_active)
        present = bool(session_active.get("present", session_active.get("active")))
        session_active = bool(session_active.get("active"))
    configured = _idx_set(c.get("gpu_index"))
    scope = (configured | set(backend_gpus)) if configured is not None and backend_gpus is not None else configured
    leaks = {g: info for g, info in (backend_gpus or {}).items() if configured is not None and g not in configured}
    ign = {x.lower() for x in DEFAULT_IGNORE} | {x.lower() for x in (c.get("ignore") or [])}
    ign_cmd = [x.lower() for x in DEFAULT_IGNORE_CMD] + [x.lower() for x in (c.get("ignore_cmd") or [])]
    deny = {x.lower() for x in DEFAULT_DENY} | {x.lower() for x in (c.get("deny") or [])}
    soft_apps = SOFT_GPU_APPS + tuple(x.lower() for x in (c.get("soft_apps") or []))
    if display is not None:
        disp_all = set(display)
    elif c.get("display_gpus") is not None:
        disp_all = _idx_set(c.get("display_gpus")) or set()
    elif scope is None:
        disp_all = {p.gpu for p in procs if p.type_is_graphics() and p.name.lower() in (
            "gnome-shell", "xorg", "xwayland", "kwin_wayland", "kwin_x11", "plasmashell")} if session_active else set()
    else:
        disp_all = display_gpu_indexes() if session_active else set()
    disp_in = disp_all if scope is None else (disp_all & scope)
    user = []
    for p in procs:
        n = p.name.lower()
        cmd = p.cmd.lower()
        if scope is not None and p.gpu not in scope:
            continue
        if any(n.startswith(i) for i in ign) or _ignored_cmd(cmd, ign_cmd) or _ollama_runner(p):
            continue
        if n.startswith(VM_PREFIXES):
            vm = _vm_name(p.cmd)
            if not c.get("vm_counts_as_user", False) or (vm and vm.lower() in {x.lower() for x in (c.get("vm_allow") or [])}):
                continue  # VM guests are not a human at the desk (default); set vm_counts_as_user to count them
        user.append(p)
    sig: list = []
    by_gpu: dict = {}
    for p in user:
        by_gpu.setdefault(p.gpu, []).append(p)
    dec_hits = [(gi, p) for gi, ps in sorted(by_gpu.items()) for p in ps if p.dec > 0 or p.enc > 0]
    hard: dict = {}   # decisive on their own: a game/editor, or a heavy non-browser non-AI app
    soft: dict = {}   # GPU use that only counts together with recent input
    for gi, ps in sorted(by_gpu.items()):
        d = next((p for p in ps if (p.name.lower() in deny or any(p.name.lower().startswith(x) for x in deny))
                  and (p.fb_mb >= 150 or p.sm >= 2)), None)
        if d:
            hard[gi] = f"deny-listed {d.name} (pid {d.pid}, {d.fb_mb:.0f} MB, sm {d.sm:.0f}%)"
            continue
        gsm, gfb = sum(p.sm for p in ps), sum(p.fb_mb for p in ps)
        top = max(ps, key=lambda p: (p.sm, p.fb_mb))
        heavy = [p for p in ps if not any(p.name.lower().startswith(x) for x in soft_apps)]
        hsm = sum(p.sm for p in heavy)
        if hsm >= c["strong_util_pct"]:
            hard[gi] = f"non-AI GPU util {hsm:.0f}% (top {max(heavy, key=lambda p: p.sm).name})"
        elif gsm >= c["util_pct"] or gfb >= c["vram_mb"]:
            soft[gi] = f"non-AI GPU util {gsm:.0f}% / {gfb:.0f} MB (top {top.name})"
    for gi, why in {**soft, **hard}.items():
        sig.append(f"GPU{gi}: {why}")
    for gi in sorted(disp_in):
        sig.append(f"GPU{gi}: display GPU")
    leak_reason = {}
    for gi, (pid, mb) in sorted(leaks.items()):
        msg = f"GPU{gi}: backend ollama runner placed outside FLEET_GPU_INDEXES={','.join(map(str, sorted(configured)))} (pid {pid}, {mb:.0f} MB)"
        leak_reason[gi] = msg
        sig.append(msg)
    cpu_hit = ""
    if cpu_procs:
        inter = {x.lower() for x in DEFAULT_INTERACTIVE} | {x.lower() for x in (c.get("interactive") or [])}
        cign = {x.lower() for x in DEFAULT_CPU_IGNORE} | {x.lower() for x in (c.get("ignore") or [])}
        tot, who = 0.0, {}
        for item in cpu_procs:
            name, cores = item[0], item[1]
            cmdl = (item[2] if len(item) > 2 else "").lower()
            n = name.lower()
            if cmdl and _ignored_cmd(cmdl, ign_cmd):
                continue  # python/node/etc. classified by command line: AI service, fleet, voice, ComfyUI ...
            if any(n.startswith(i) for i in cign) and not any(n.startswith(i) for i in inter):
                continue
            if any(n.startswith(i) for i in inter):
                tot += cores
                who[name] = who.get(name, 0.0) + cores
        if tot >= c["cpu_cores"]:
            cpu_hit = f"interactive CPU {tot:.1f} cores (top {max(who, key=who.get)})"
            sig.append(cpu_hit)
    w = watch or {}
    # --- 1. recent input. Whole host: any input. One GPU (gpu_index): only if that GPU is the display GPU or
    #        the user has apps on it; otherwise the user is on another GPU and this one stays usable. ---
    if session_active and c.get("session_yield", True):
        gpus = {g: "display GPU, user at the keyboard" for g in disp_in}
        gpus.update({g: f"user at the keyboard + {why}" for g, why in soft.items()})
        for g, why in leak_reason.items():
            if g in gpus:
                gpus[g] = why + " + " + gpus[g]
            else:
                gpus[g] = why + " (treated as display GPU while the session is active)"
        if scope is None or gpus:
            extra = "; " + "; ".join(sig) if sig else ""
            pres = {}
            if isinstance(session_dict, dict):
                pres = {"signal": session_dict.get("signal") or "input", "input_ts": session_dict.get("input_ts"),
                        "detail": session_dict.get("detail") or ("keyboard/mouse input, session "
                                                                  f"{session_dict.get('session')} via {session_dict.get('source')}")}
            return Verdict(True, f"USER ACTIVE: {session_detail or 'input recently'}{extra}", user, "session", gpus, sig,
                           input_ts=pres.get("input_ts"), presence=pres, tail=extra)
    # --- 2. watching / listening without input: audio AND (video decode or an idle inhibitor), unlocked session ---
    if present and c.get("watch_signals", True):
        aud, inh = w.get("audio"), w.get("inhibitors")
        screen_here = scope is None or bool(disp_in) or bool(dec_hits)
        if screen_here and ((aud and (dec_hits or inh)) or (dec_hits and inh)):
            parts = []
            if inh:
                parts.append("idle inhibited by " + ", ".join(inh[:3]))
            if aud:
                parts.append("audio playing: " + ", ".join(aud[:3]))
            gpus = {}
            for gi, p in dec_hits:
                parts.append(f"video decode/encode on GPU{gi} ({p.name}, dec {p.dec:.0f}% enc {p.enc:.0f}%)")
                gpus.setdefault(gi, f"video decode/encode by {p.name}")
            for g in disp_in:
                gpus.setdefault(g, "display GPU, media playing")
            return Verdict(True, "USER ACTIVE: watching/listening - " + "; ".join(parts), user, "watching", gpus, sig + parts)
    # --- 3. a game / editor / heavy app on the GPU ---
    if hard:
        return Verdict(True, "USER ACTIVE: " + "; ".join(f"GPU{g}: {x}" for g, x in hard.items()), user, "gpu", dict(hard), sig)
    return Verdict(False, "", user, "", {}, sig)


class YieldState:
    """Debounce + sliding yield window. `now` is injectable for tests.

    The window is `minutes` after the LAST activity: while yielded the host is re-checked every
    `recheck_s` and the window slides forward, so it resumes only after `minutes` without activity.
    """

    def __init__(self, cfg: dict | None = None, sampler=None, session_fn=None, now=time.time, cpu_fn=None, watch_fn=None):
        self.cfg = {**DEFAULTS, **(cfg or {})}
        self.sampler = sampler or read_gpu_procs
        self._cpu = cpu_fn if cpu_fn is not None else (CpuSampler().sample if sampler is None else (lambda: []))
        self.gpus: dict = {}
        self.backend_gpus: dict | None = None
        self._backend_checked = 0.0
        self._last_leak = ()
        self._watch = watch_fn if watch_fn is not None else ((lambda: watching_signals(self.cfg)) if sampler is None else (lambda: {}))
        self.yield_started = 0.0
        self.session_fn = session_fn or (lambda: session_activity(self.cfg["idle_s"], cfg=self.cfg))
        self.presence: dict = {}
        self.tail = ""
        self.now = now
        self.hot_since: float | None = None
        self.until = 0.0
        self.reason = ""
        self.kind = ""
        self.last_activity = 0.0
        self._last_check = 0.0
        self._last_extend_ev = 0.0
        self.recheck_s = float(self.cfg.get("recheck_s", 5))
        self.events: list[tuple] = []   # (ts, kind, reason) for logging/tests

    @property
    def yielded(self) -> bool:
        return self.cfg["enabled"] and self.now() < self.until

    def _live_reason(self) -> str:
        """The reason with the evidence's age computed now (a stored 'input 10 s ago' goes stale)."""
        if self.kind == "session" and self.presence:
            return "USER ACTIVE: " + presence_text(self.presence, self.now()) + (self.tail or "")
        return self.reason

    def _tail_from(self, v, t: float, minutes: float) -> float:
        """Input-based yields end `minutes` after the last real input, not `minutes` after it was last
        seen (which added idle_s to every window); other kinds slide from now."""
        if v.kind == "session" and isinstance(v.input_ts, (int, float)) and v.input_ts <= t:
            return v.input_ts + minutes
        return t + minutes

    def _adopt(self, v):
        self.reason, self.kind = v.reason, v.kind
        self.presence, self.tail = dict(v.presence or {}), v.tail or ""

    def status(self) -> dict:
        y = bool(self.yielded)
        return {"yielded": y, "yield_until": self.until if y else None,
                "yield_reason": self._live_reason() if y else None,
                "presence": ({**self.presence, "age_s": (round(self.now() - self.presence["input_ts"], 1)
                                                         if isinstance(self.presence.get("input_ts"), (int, float)) else None)}
                             if y and self.presence else None),
                "user_yield_enabled": bool(self.cfg["enabled"]),
                "user_active": y, "yield_kind": (self.kind or None) if y else None,
                "last_activity": self.last_activity or None,
                # per-GPU view: which GPUs the user is on right now (index -> reason). A host whose backend
                # cannot pin work to one GPU (per_gpu_placement false) yields as a whole when any is set.
                "user_gpus": {str(k): v for k, v in self.gpus.items()} if y else {},
                "backend_gpus": sorted(self.backend_gpus) if self.backend_gpus is not None else "not collected",
                "backend_runners": ({str(g): {"pid": pid, "mb": mb} for g, (pid, mb) in sorted(self.backend_gpus.items())}
                                    if self.backend_gpus is not None else "not collected"),
                "yield_started": self.yield_started or None,
                "inflight_abort_s": self.cfg.get("inflight_abort_s"),
                "per_gpu_placement": bool(self.cfg.get("per_gpu_placement"))}

    def _eval(self) -> Verdict:
        """Manual switch: touch ~/.cache/openjev/force-yield to make this host yield (rm to release)."""
        ff = self.cfg.get("force_file") or os.path.expanduser("~/.cache/openjev/force-yield")
        if os.path.exists(ff):
            return Verdict(True, f"forced by {ff}", kind="forced")
        sa = self.session_fn()
        procs = self.sampler()
        if _idx_set(self.cfg.get("gpu_index")) is not None and (not self._backend_checked or self.now() - self._backend_checked >= 45):
            self.backend_gpus = discover_backend_gpus(procs)
            self._backend_checked = self.now()
            configured = _idx_set(self.cfg.get("gpu_index")) or set()
            leak = tuple(sorted((g, pid, mb) for g, (pid, mb) in (self.backend_gpus or {}).items() if g not in configured))
            if leak != self._last_leak:
                if leak:
                    print(f"[yield] placement leak: {leak}", flush=True)
                self._last_leak = leak
        v = evaluate(procs, self.cfg, sa, cpu_procs=self._cpu(), backend_gpus=self.backend_gpus,
                     watch=self._watch() if (isinstance(sa, dict) and sa.get("present", sa.get("active"))) or sa is True else {})
        self.gpus = dict(v.gpus)
        return v

    def tick(self) -> str | None:
        """Advance the state machine; returns 'yield' | 'extend' | 'resume' on a transition.
        'extend' is reported at most once a minute while activity keeps sliding the window."""
        if not self.cfg["enabled"]:
            return None
        t = self.now()
        minutes = self.cfg["minutes"] * 60
        if self.yielded and self.kind == "forced":
            ff = self.cfg.get("force_file") or os.path.expanduser("~/.cache/openjev/force-yield")
            if not os.path.exists(ff):  # manual switch released: no 15 min tail
                self.until, self.reason, self.kind, self.gpus, self.yield_started = 0.0, "", "", {}, 0.0
                self.events.append((t, "resume", "force file removed"))
                return "resume"
        if self.yielded:
            if t - self._last_check < self.recheck_s:
                return None
            self._last_check = t
            v = self._eval()
            if not v.in_use:
                return None
            self.last_activity = t
            self.until = max(self.until, self._tail_from(v, t, minutes))
            self._adopt(v)
            if t - self._last_extend_ev >= 60:
                self._last_extend_ev = t
                self.events.append((t, "extend", v.reason))
                return "extend"
            return None
        if self.until and t >= self.until:
            # window over: re-check right now
            v = self._eval()
            if v.in_use and self._tail_from(v, t, minutes) > t:
                self.until = self._tail_from(v, t, minutes)
                self._adopt(v)
                self.last_activity = t
                self.yield_started = self.yield_started or t
                self.events.append((t, "extend", v.reason))
                return "extend"
            self.until = 0.0
            self.hot_since = None
            self.events.append((t, "resume", self.reason))
            r, self.reason, self.kind = self.reason, "", ""
            self.yield_started = 0.0
            return "resume"
        v = self._eval()
        if not v.in_use:
            self.hot_since = None
            return None
        if self.hot_since is None:
            self.hot_since = t
        need = 0 if v.kind == "forced" else (self.cfg["session_sustain_s"] if v.kind in ("session", "watching") else self.cfg["sustain_s"])
        if t - self.hot_since >= need and self._tail_from(v, t, minutes) > t:
            self.until = self._tail_from(v, t, minutes)
            self._adopt(v)
            self.last_activity = t
            self.yield_started = t
            self._last_check = t
            self._last_extend_ev = t
            self.hot_since = None
            self.events.append((t, "yield", v.reason))
            return "yield"
        return None
