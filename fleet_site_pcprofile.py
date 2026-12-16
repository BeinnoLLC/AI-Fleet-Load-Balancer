"""Restart a cafe PC's node when it is idle so it picks its model folder again (per-PC model sets).

enroll.ps1 Select-ModelsPath chooses OLLAMA_MODELS once, at enroll: Z:\\ollama\\profiles\\pc-<pc> when that folder has
manifests\\, else the GPU group profile. After the site op profile_model creates (pc_own) or deletes (pc_group) a
PC's own set, the op calls POST /v1/pcs/<pc>/restart-when-idle {"want": "own"|"group"} on the local site API, which
lands in schedule() here. Every sync of that PC runs tick():

  - the PC already reports a models_path that matches the wish -> the entry is done and dropped;
  - else, only when the PC is idle (online, eligible by Gizmo / no customer session, not yielded for local user
    activity, no request in flight on it) -> the existing "re-run" job update_agent is queued: the supervisor
    re-runs enroll.ps1, which picks the folder again. The job rides this same sync reply.
  - not idle -> it waits (state "waiting", with the reason); a sent job is re-sent at most MAX_TRIES times, RETRY_S
    apart, if the folder still does not match.

Model add/remove inside the folder a PC already uses needs none of this (Ollama reads the manifests live).
State lives in site.meta[META_KEY] (persisted with save_meta) and shows on the PC's state-frame node as
"profile_restart", so the hub dashboard can say "applies at next restart".
"""
from __future__ import annotations

import logging
import re
import time

log = logging.getLogger("fleet.site.pcprofile")

META_KEY = "pc_profile_restart"
WANTS = ("own", "group")
RETRY_S = 600.0
MAX_TRIES = 3
EXPIRE_S = 7 * 86400.0


def folder_of(models_path) -> str:
    """Last path element of the PC's OLLAMA_MODELS (Windows or POSIX separators), lower case; '' when unknown."""
    if not isinstance(models_path, str) or not models_path.strip():
        return ""
    return re.split(r"[\\/]", models_path.strip().rstrip("\\/"))[-1].lower()


def applied(models_path, pc: str, want: str):
    """True when the PC runs from the folder the wish asks for, False when not, None when it reports no path."""
    f = folder_of(models_path)
    if not f:
        return None
    own = f == ("pc-" + str(pc)).lower()
    return own if want == "own" else not own


def _entries(site) -> dict:
    m = site.meta.get(META_KEY)
    if not isinstance(m, dict):
        m = site.meta[META_KEY] = {}
    return m


def is_pc(site, name: str) -> bool:
    try:
        return (site.fst._read().get("nodes", {}).get(name) or {}).get("role") == "pc"
    except Exception:  # noqa: BLE001
        return False


def known(site) -> list:
    try:
        return sorted(n for n, v in site.fst._read().get("nodes", {}).items() if (v or {}).get("role") == "pc")
    except Exception:  # noqa: BLE001
        return []


def schedule(site, name: str, want: str, by: str = "site_cmd") -> dict:
    if want not in WANTS:
        raise ValueError("want must be own or group")
    if not is_pc(site, name):
        raise KeyError(name)
    ent = {"want": want, "since": time.time(), "sent_at": None, "tries": 0, "job": None, "state": "waiting",
           "reason": "waiting for the next sync", "by": by}
    with site.lock:
        _entries(site)[name] = ent
    site.save_meta()
    try:
        site.fst.audit("pc_profile_restart_scheduled", node=name, want=want, by=by)
    except Exception:  # noqa: BLE001
        pass
    return {"ok": True, "pc": name, **view(ent)}


def idle(site, name: str, p: dict) -> tuple[bool, str]:
    """The same signals routing uses: online, Gizmo-eligible, not yielded, nothing in flight."""
    if not p or not site.online(p):
        return False, "PC offline"
    ok, why, _ = site.eligibility(name)
    if not ok:
        return False, why or "customer on the PC"
    if p.get("yielded"):
        return False, p.get("yield_reason") or "user activity on the PC"
    if int(p.get("inflight") or 0) > 0 or (p.get("_pc_jobs") or {}):
        return False, "a request is in flight"
    return True, ""


def tick(site, name: str) -> dict | None:
    """Called on every sync of this PC (outside site.lock). Returns the queued job, if any."""
    try:
        ents = _entries(site)
        ent = ents.get(name)
        if not isinstance(ent, dict):
            return None
        p = site.pcs.get(name) or {}
        now = time.time()
        if applied(p.get("models_path"), name, ent.get("want")):
            with site.lock:
                ents.pop(name, None)
            site.save_meta()
            try:
                site.fst.audit("pc_profile_restart_applied", node=name, want=ent.get("want"), path=p.get("models_path"))
            except Exception:  # noqa: BLE001
                pass
            return None
        if now - float(ent.get("since") or now) > EXPIRE_S:
            with site.lock:
                ents.pop(name, None)
            site.save_meta()
            return None
        if ent.get("sent_at") and now - float(ent["sent_at"]) < RETRY_S:
            ent.update(state="restarting", reason="re-run sent, waiting for the PC to report its folder")
            return None
        if int(ent.get("tries") or 0) >= MAX_TRIES:
            ent.update(state="gave_up", reason=f"folder still does not match after {MAX_TRIES} re-runs: check the PC's agent log")
            return None
        ok, why = idle(site, name, p)
        if not ok:
            ent.update(state="waiting", reason=why)
            return None
        j = site.add_job(name, "update_agent", by="pc_profile")
        ent.update(sent_at=now, tries=int(ent.get("tries") or 0) + 1, job=j["id"], state="restarting", reason="re-run sent (PC idle)")
        site.save_meta()
        return j
    except Exception as exc:  # noqa: BLE001  never break a PC's sync
        log.warning("pc profile restart tick %s: %s", name, exc)
        return None


def view(ent: dict) -> dict:
    return {k: ent.get(k) for k in ("want", "state", "reason", "since", "sent_at", "tries")}


def node_fields(site, name: str) -> dict:
    ent = (site.meta.get(META_KEY) or {}).get(name) if isinstance(site.meta.get(META_KEY), dict) else None
    return {"profile_restart": view(ent)} if isinstance(ent, dict) else {}
