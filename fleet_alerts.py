"""Rate-limited fleet alerts for Hermes' Donna (the hermes-fleet-utilization scan's outbox).

The Hermes utilization scan leaves a note in ~/.hermes/state/fleet-utilization/outbox.md; a no-agent cron in the
beinno-donna profile delivers that file to Donna and moves it to delivered/. Alerts here use the same file and the
same note shape ("[tag stamp] Report only - ...", then "- " lines). They APPEND, so a pending scan note is never
overwritten (the scan itself overwrites the file when it writes, which can drop an alert still waiting there; every
alert is also kept in alerts.jsonl next to the rate-limit state).

Off unless the outbox's directory exists (FLEET_ALERT_OUTBOX overrides the path, FLEET_ALERTS=0 turns it off).
At most one message per kind per 6 h (FLEET_ALERT_MIN_INTERVAL_S). Kinds:
  site_disk_low           a site controller's root fs is below the /fleet/sites low mark
  autopublish_failed      tests failed (after the flaky rerun) or the publish errored
  github_upload_failed    copying a signed release to GitHub failed
  host_down               a routed host has not been seen for 15 min (FLEET_ALERT_HOST_DOWN_S)
  front_watchdog_restart  fleet/front-watchdog.sh restarted the front (its /run stamp moved)
No tokens, keys or user data are ever written: callers pass short, plain texts built from names and numbers.
"""
from __future__ import annotations

import json
import os
import threading
import time

KINDS = ("site_disk_low", "autopublish_failed", "github_upload_failed", "host_down", "front_watchdog_restart")
MIN_INTERVAL_S = 6 * 3600.0
HOST_DOWN_S = 15 * 60.0
WATCHDOG_STAMP = "/run/ollama-front-watchdog.last"
TAG = "fleet-alert"


def default_outbox() -> str:
    return os.environ.get("FLEET_ALERT_OUTBOX") or os.path.expanduser("~/.hermes/state/fleet-utilization/outbox.md")


def default_state() -> str:
    return os.environ.get("FLEET_ALERT_STATE") or os.path.expanduser("~/.local/state/openjev-fleet/alerts.json")


class Notifier:
    def __init__(self, outbox: str | None = None, state_path: str | None = None, min_interval_s: float | None = None,
                 now=time.time):
        self.outbox = outbox or default_outbox()
        self.state_path = state_path or default_state()
        try:
            self.min_interval_s = float(min_interval_s if min_interval_s is not None else os.environ.get("FLEET_ALERT_MIN_INTERVAL_S") or MIN_INTERVAL_S)
        except ValueError:
            self.min_interval_s = MIN_INTERVAL_S
        self.now = now
        self._lk = threading.Lock()

    @property
    def enabled(self) -> bool:
        if (os.environ.get("FLEET_ALERTS") or "").strip().lower() in ("0", "off", "false", "no"):
            return False
        return os.path.isdir(os.path.dirname(self.outbox) or ".")

    def _load(self) -> dict:
        try:
            with open(self.state_path, encoding="utf-8") as fh:
                d = json.load(fh)
            return d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save(self, d: dict) -> None:
        os.makedirs(os.path.dirname(self.state_path) or ".", exist_ok=True)
        tmp = f"{self.state_path}.tmp.{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(d, fh, indent=1)
        os.replace(tmp, self.state_path)

    def state(self) -> dict:
        return self._load()

    def notify(self, kind: str, text: str, lines=()) -> bool:
        """Append one note for `kind` unless one went out in the last min_interval_s. True when written."""
        if kind not in KINDS:
            raise ValueError(f"unknown alert kind {kind!r}")
        if not self.enabled:
            return False
        with self._lk:
            st = self._load()
            sent = st.setdefault("sent", {})
            now = self.now()
            last = sent.get(kind)
            if isinstance(last, (int, float)) and now - last < self.min_interval_s:
                return False
            stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(now))
            body = [f"[{TAG} {stamp}] {kind}: Report only - mention it to Hazem in your next update; "
                    f"do not restart, remove or change anything from this note. {str(text)[:400]}"]
            body += [f"- {str(x)[:300]}" for x in list(lines)[:8]]
            note = "\n".join(body) + "\n"
            try:
                fd = os.open(self.outbox, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o664)
                with os.fdopen(fd, "a", encoding="utf-8") as fh:
                    fh.write(note)
            except OSError:
                return False
            sent[kind] = now
            self._save(st)
            try:
                with open(os.path.join(os.path.dirname(self.state_path) or ".", "alerts.jsonl"), "a", encoding="utf-8") as fh:
                    fh.write(json.dumps({"ts": round(now, 1), "kind": kind, "text": str(text)[:400], "lines": [str(x)[:300] for x in list(lines)[:8]]}) + "\n")
            except OSError:
                pass
            return True

    # ---- checks the hub runs every minute ----
    def check_sites(self, sites: list) -> bool:
        low = [s for s in sites or [] if isinstance(s, dict) and s.get("disk_low")]
        if not low:
            return False
        return self.notify("site_disk_low", f"{len(low)} site controller(s) low on root disk",
                           [f"{s.get('name')}: {s.get('root_free_mb')} MB free on / (low mark {s.get('disk_low_mb'):.0f} MB); "
                            f"fix: fleetctl hub site-cmd {s.get('name')} disk-cleanup" for s in low])

    def check_hosts(self, rows: list, down_s: float | None = None) -> bool:
        """rows: gpu_monitor snapshot rows ({name, online, last_seen_s_ago}). A host counts as down from the first
        check that saw it offline (or its last_seen age, whichever is older); notified once it passes down_s."""
        try:
            down_s = float(down_s if down_s is not None else os.environ.get("FLEET_ALERT_HOST_DOWN_S") or HOST_DOWN_S)
        except ValueError:
            down_s = HOST_DOWN_S
        now = self.now()
        with self._lk:
            st = self._load()
            since = st.setdefault("down_since", {})
            seen = set()
            for r in rows or []:
                if not isinstance(r, dict) or not r.get("name"):
                    continue
                n = str(r["name"])
                seen.add(n)
                if r.get("online"):
                    since.pop(n, None)
                    continue
                age = r.get("last_seen_s_ago")
                start = now - float(age) if isinstance(age, (int, float)) else now
                since[n] = min(float(since.get(n) or start), start)
            for n in [n for n in since if n not in seen]:
                since.pop(n)
            self._save(st)
            long_down = sorted((n, now - t) for n, t in since.items() if now - t >= down_s)
        if not long_down:
            return False
        return self.notify("host_down", f"{len(long_down)} fleet host(s) down for more than {down_s / 60:.0f} min",
                           [f"{n}: not seen for {d / 60:.0f} min" for n, d in long_down])

    def check_watchdog(self, stamp_path: str | None = None) -> bool:
        """front-watchdog.sh writes the restart time (epoch s) to its /run stamp; a value newer than the last one we
        saw means it restarted the front. The first value ever seen is only recorded unless it is under 1 h old."""
        try:
            with open(stamp_path or WATCHDOG_STAMP, encoding="utf-8") as fh:
                ts = float(fh.read().strip() or 0)
        except (OSError, ValueError):
            return False
        if ts <= 0:
            return False
        with self._lk:
            st = self._load()
            prev = st.get("watchdog_seen")
            st["watchdog_seen"] = ts
            self._save(st)
        fresh = prev is None and self.now() - ts < 3600
        if (isinstance(prev, (int, float)) and ts > prev) or fresh:
            return self.notify("front_watchdog_restart", "the front watchdog restarted ollama-openjev-front "
                               f"at {time.strftime('%Y-%m-%d %H:%M', time.localtime(ts))} (:11434 stopped answering /health)")
        return False


def hub_tick(notifier: Notifier, fst=None, gpu=None) -> dict:
    """One round of hub checks; each check is isolated so one failure never stops the others."""
    out = {}
    for name, fn in (("sites", lambda: notifier.check_sites(fst.sites_public()) if fst is not None else False),
                     ("hosts", lambda: notifier.check_hosts([r for r in gpu.snapshot() if not r.get("is_self")]) if gpu is not None else False),
                     ("watchdog", notifier.check_watchdog)):
        try:
            out[name] = fn()
        except Exception as e:   # alerts must never hurt the front
            out[name] = f"error: {type(e).__name__}"
    return out
