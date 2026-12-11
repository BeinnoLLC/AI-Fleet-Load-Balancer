"""Controller/node side of the fleet control channel: join, heartbeat (stdlib only)."""
from __future__ import annotations

import hashlib
import json
import os
import ssl
import sys
import time
import urllib.error
import urllib.request
import uuid

import fleet_platform as fp


def log(msg: str) -> None:
    print(f"fleet: {msg}", file=sys.stderr, flush=True)


def _ctx(cfg: dict):
    ca = cfg.get("FLEET_CA_FILE")
    if ca and os.path.exists(ca):
        return ssl.create_default_context(cafile=ca)
    return None


def cf_headers(cfg: dict | None) -> dict:
    """Cloudflare Access service-token headers (site.env: CF_ACCESS_CLIENT_ID / CF_ACCESS_CLIENT_SECRET)."""
    cfg = cfg or {}
    i, sec = cfg.get("CF_ACCESS_CLIENT_ID"), cfg.get("CF_ACCESS_CLIENT_SECRET")
    return {"CF-Access-Client-Id": i, "CF-Access-Client-Secret": sec} if i and sec else {}


def http_json(method: str, url: str, body=None, token: str | None = None, timeout: float = 15, cfg: dict | None = None):
    """-> (status, parsed-json-or-{}); HTTP errors come back as a status, network errors raise."""
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Content-Type": "application/json", "User-Agent": "openjev-fleet/1", **cf_headers(cfg)}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=_ctx(cfg or {}) if url.startswith("https") else None) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except ValueError:
            return e.code, {}


def http_download(url: str, dest: str, token: str | None, timeout: float = 60, cfg: dict | None = None):
    """Stream to dest; returns (sha256_hex, size). Caller verifies against the signed manifest."""
    headers = {"User-Agent": "openjev-fleet/1", **cf_headers(cfg)}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    h, n = hashlib.sha256(), 0
    os.makedirs(os.path.dirname(dest) or ".", exist_ok=True)
    with urllib.request.urlopen(req, timeout=timeout, context=_ctx(cfg or {}) if url.startswith("https") else None) as r, open(dest, "wb") as out:
        for chunk in iter(lambda: r.read(1 << 20), b""):
            h.update(chunk)
            n += len(chunk)
            out.write(chunk)
    return h.hexdigest(), n


def node_file() -> str:
    return os.path.join(fp.DATA_DIR, "node.json")


def load_node() -> dict:
    try:
        with open(node_file(), encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def save_node(d: dict) -> None:
    fp.write_private(node_file(), json.dumps(d, indent=1))


def hub_url(cfg: dict, node: dict | None = None) -> str:
    return (cfg.get("FLEET_HUB_URL") or (node or {}).get("hub_url") or "").rstrip("/")


def ensure_joined(cfg: dict) -> dict:
    """Return node.json, joining the hub with FLEET_JOIN_TOKEN first if needed. Pins the hub's root pubkey."""
    node = load_node()
    if node.get("token"):
        return node
    hub, jt = hub_url(cfg), cfg.get("FLEET_JOIN_TOKEN", "")
    if not hub or not jt:
        raise RuntimeError("not joined and FLEET_HUB_URL / FLEET_JOIN_TOKEN missing in " + fp.CONF_FILE)
    node_id = node.get("node_id") or uuid.uuid4().hex
    name = cfg.get("FLEET_NODE_NAME") or fp.host_stats()["hostname"].lower()
    code, resp = http_json("POST", f"{hub}/fleet/join", {
        "join_token": jt, "name": name, "node_id": node_id, "role": cfg.get("FLEET_ROLE", "site-controller"),
        "serve_url": cfg.get("FLEET_SERVE_URL", ""), "info": {"hostname": fp.host_stats()["hostname"]},
    }, cfg=cfg)
    if code != 200 or not resp.get("node_token"):
        raise RuntimeError(f"join refused by hub ({code}): {resp.get('error', resp)}")
    pin = cfg.get("FLEET_ROOT_PUBKEY") or resp.get("root_pubkey", "")
    if cfg.get("FLEET_ROOT_PUBKEY") and resp.get("root_pubkey") and resp["root_pubkey"] != cfg["FLEET_ROOT_PUBKEY"]:
        raise RuntimeError("hub root key does not match the pinned FLEET_ROOT_PUBKEY - refusing to join")
    node = {"name": name, "node_id": node_id, "hub_url": hub, "token": resp["node_token"],
            "root_pubkey": pin, "status": resp.get("status"), "joined_at": time.time()}
    save_node(node)
    scrub_conf_key(fp.CONF_FILE, "FLEET_JOIN_TOKEN")  # the one-time join token is not needed any more
    log(f"joined hub {hub} as {name} (status {resp.get('status')})")
    return node


def scrub_conf_key(path: str, key: str) -> None:
    try:
        with open(path, encoding="utf-8") as fh:
            lines = fh.readlines()
        kept = [ln for ln in lines if not ln.strip().replace("export ", "", 1).startswith(key + "=")]
        if len(kept) != len(lines):
            fp.write_private(path, "".join(kept))
    except OSError:
        pass


def state_file() -> str:
    return os.path.join(fp.DATA_DIR, "state.json")


def load_state() -> dict:
    try:
        with open(state_file(), encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def save_state(d: dict) -> None:
    fp.write_private(state_file(), json.dumps(d, indent=1))


def current_release() -> dict:
    """RELEASE.json of the running release (version/build/channel)."""
    here = os.path.dirname(os.path.abspath(__file__))
    for base in (os.path.join(fp.APP_ROOT, "current"), here):
        try:
            with open(os.path.join(base, "RELEASE.json"), encoding="utf-8") as fh:
                return json.load(fh)
        except (OSError, ValueError):
            continue
    return {"version": "dev", "build": 0, "channel": "site-controller"}


def _site_nodes() -> list:
    try:
        with open(os.path.join(fp.DATA_DIR, "site-status.json"), encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return []


def _release_facts() -> dict:
    """Update facts that survive a missing/old state.json: current + previous release and when current was installed."""
    base = fp.APP_ROOT
    out = {}
    try:
        cur = os.path.join(base, "current")
        if os.path.islink(cur):
            out["installed_ts"] = os.lstat(cur).st_mtime
        prev = os.path.join(base, "previous")
        if os.path.islink(prev):
            out["previous"] = os.path.basename(os.path.realpath(prev))
    except OSError:
        pass
    return out


def build_heartbeat(cfg: dict, node: dict) -> dict:
    rel = current_release()
    st = load_state()
    facts = _release_facts()
    lu = st.get("last_update")
    if not lu and facts.get("installed_ts"):   # state.json lost/unreadable: say what we can prove from the symlinks
        lu = {"ts": facts["installed_ts"], "result": "updated", "from": facts.get("previous"), "to": rel.get("version"), "inferred": True}
    return {"name": node.get("name"), "role": cfg.get("FLEET_ROLE", "site-controller"),
            "version": rel.get("version"), "build": rel.get("build"), "channel": rel.get("channel"),
            "stats": fp.host_stats(), "reachable_nodes": _site_nodes(), "last_update": lu, "last_check": st.get("last_check"), "previous": facts.get("previous"),
            "bad_versions": st.get("bad_versions", [])}


def heartbeat_once(cfg: dict, node: dict) -> tuple[int, dict]:
    return http_json("POST", f"{hub_url(cfg, node)}/fleet/heartbeat", build_heartbeat(cfg, node), token=node["token"], cfg=cfg)


def heartbeat_loop(cfg: dict) -> None:
    interval = max(10.0, float(cfg.get("FLEET_HEARTBEAT_S", "45")))
    hb_file = os.path.join(fp.DATA_DIR, "heartbeat.json")
    last_heal = 0.0
    fast, fast_until = False, 0.0
    while True:
        ok, err = False, ""
        fast = False
        if cfg.get("FLEET_ROLE", "site-controller") == "site-controller" and time.time() - last_heal > 300 and not os.environ.get("FLEET_NO_POSTINSTALL"):   # runs as root: make sure the site unit exists
            last_heal = time.time()
            try:
                import fleet_update
                fleet_update.ensure_site_unit(sandboxed=True)
                fp.sync_token_copies()    # keeps /etc/openjev/api.token.swarm in step (conf line FLEET_API_TOKEN_READERS)
            except Exception as e:
                log(f"self-heal: {e}")
        try:
            node = ensure_joined(cfg)
            code, resp = heartbeat_once(cfg, node)
            ok = code == 200
            err = "" if ok else f"hub {code} {resp.get('error', '')}"
            if ok and cfg.get("FLEET_ROLE", "site-controller") == "site-controller":
                try:   # signed remote commands from the hub (fleet_remote.py); results go back on their own endpoint
                    import fleet_remote
                    if resp.get("commands") and fleet_remote.dispatch(cfg, node, resp["commands"]):
                        fast_until = time.time() + 120
                    left = fleet_remote.report_results(cfg, node, lambda path, body: http_json("POST", hub_url(cfg, node) + path, body, token=node["token"], cfg=cfg)[0])
                    fast = left > 0 and time.time() < fast_until   # poll quickly only right after a command arrived
                except Exception as e:
                    log(f"remote commands: {e}")
            if ok and resp.get("config") is not None:   # hub-managed settings (model profiles ...) for the site service
                st = load_state()
                if st.get("upstream_config") != resp["config"]:
                    st["upstream_config"] = resp["config"]
                    save_state(st)
        except Exception as e:  # network down, hub restarting: keep trying
            err = str(e)[:200]
        try:  # world-readable on purpose (no secrets): lets the unprivileged `fleet` user run `fleetctl status`
            tmp = hb_file + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump({"ts": time.time(), "ok": ok, "err": err, "name": load_node().get("name"), "hub": hub_url(cfg, load_node())}, fh)
            os.chmod(tmp, 0o644)
            os.replace(tmp, hb_file)
        except OSError:
            pass
        if not ok:
            log(f"heartbeat failed: {err}")
        time.sleep(3 if fast else interval)
