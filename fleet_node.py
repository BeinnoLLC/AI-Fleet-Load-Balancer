"""Hub side of the fleet control channel: join tokens, node registry, signed release serving, heartbeat.

Enabled in ollama_front.py only when FLEET_ROLE=hub (or site-hub) is set; state lives in
FLEET_STATE_DIR (default ./fleet-state, mode 0700, secrets 0600):
  fleet-state.json   join tokens (sha256 only), nodes (+ per-node token), config
  root.key / root.pub  Ed25519 release-signing key (private half never leaves the hub)
  releases/<channel>/<version>.zip + latest.json   signed manifests
  audit.log          JSON lines: every join / approve / revoke / publish / admin call
  dropbox/           one-way upload inbox: codes.json (one-time upload codes, sha256 only) + received files (0600).
                     PUT /fleet/dropbox/<name> with X-Fleet-Upload-Code; nothing here is listed or served over HTTP.
Admin HTTP (/fleet/admin/call) needs the admin token AND a direct private/loopback/tailnet client
(requests that came through a proxy - X-Forwarded-For / CF-Connecting-IP - are refused).
"""

import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import threading
import time

import fleet_sign as fs
import fleet_update as fu
import fleet_platform as fp
import fleet_remote as fr

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,40}$")
ONLINE_S = 150.0
SITE_DISK_LOW_MB = 1024.0   # /fleet/sites flags disk_low below this root-fs free space (env FLEET_SITE_DISK_LOW_MB)
DEFAULT_CONFIG = {"models": ["glm-4.7-flash:latest"], "auto_update": "all", "ctx": 65536,
                  # site PCs (6-8 GB GPUs): edit with `fleetctl hub config model_profiles='[...]'`; glm/clef are never allowed there
                  "model_profiles": [{"min_vram_gb": 7, "models": ["qwen2.5:7b", "qwen2.5:3b"], "ctx": 8192},
                                     {"min_vram_gb": 0, "models": ["qwen2.5:3b", "llama3.2:3b"], "ctx": 8192}],
                  # default WARM model per Medianet PC group (loaded at agent start, re-checked every minute). Never a
                  # restriction: a PC still serves any model in its own inventory. Unlisted PCs keep the profile behaviour.
                  # Edit with `fleetctl hub config pc_warm_groups='[{"pcs": [...], "models": [...]}, ...]'`.
                  "pc_warm_groups": [{"pcs": ["medianet6", "medianet7", "medianet8"], "models": ["qwen2.5:7b"]},
                                     {"pcs": ["medianet9", "medianet10", "medianet11"], "models": ["qwen3:8b"]},
                                     {"pcs": ["medianet1", "medianet2", "medianet3", "medianet4"], "models": ["gemma3:4b"]},
                                     {"pcs": ["medianet5"], "models": ["bge-m3", "nomic-embed-text"]}]}


def _sha(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


class FleetError(Exception):
    def __init__(self, msg, code=400):
        super().__init__(msg)
        self.code = code


class FleetState:
    def __init__(self, state_dir: str | None = None):
        self.dir = state_dir or os.environ.get("FLEET_STATE_DIR") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "fleet-state")
        os.makedirs(self.dir, mode=0o700, exist_ok=True)
        self.path = os.path.join(self.dir, "fleet-state.json")
        self._lk = threading.RLock()
        self._cache = (None, None)
        self.live: dict[str, dict] = {}  # name -> last heartbeat (memory only)
        self.home_checks = self._load_home_checks()   # last update check per home channel (survives restarts)
        self.dropbox = Dropbox(self.dir, self.audit)

    # ---- storage ----
    def _read(self) -> dict:
        try:
            mt = os.path.getmtime(self.path)
        except OSError:
            return {"join_tokens": {}, "nodes": {}, "config": {}, "admin_hash": None}
        if self._cache[0] == mt:
            return self._cache[1]
        with open(self.path, encoding="utf-8") as fh:
            d = json.load(fh)
        self._cache = (mt, d)
        return d

    def _mutate(self, fn):
        with self._lk:
            d = json.loads(json.dumps(self._read()))
            d.setdefault("join_tokens", {}); d.setdefault("nodes", {}); d.setdefault("config", {})
            out = fn(d)
            fp.write_private(self.path, json.dumps(d, indent=1))
            self._cache = (None, None)
            return out

    def audit(self, event: str, **kw) -> None:
        rec = {"ts": round(time.time(), 3), "event": event, **kw}
        try:
            with open(os.path.join(self.dir, "audit.log"), "a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec) + "\n")
        except OSError:
            pass

    # ---- keys / admin ----
    def init_keys(self) -> str:
        kf = os.path.join(self.dir, "root.key")
        if not os.path.exists(kf):
            seed, pub = fs.generate_keypair()
            fp.write_private(kf, seed)
            fp.write_private(os.path.join(self.dir, "root.pub"), pub)
        return self.root_pubkey()

    def root_pubkey(self) -> str:
        try:
            with open(os.path.join(self.dir, "root.pub"), encoding="utf-8") as fh:
                return fh.read().strip()
        except OSError:
            return ""

    def _seed(self) -> str:
        with open(os.path.join(self.dir, "root.key"), encoding="utf-8") as fh:
            return fh.read().strip()

    def init_admin(self, rotate: bool = False) -> str | None:
        """Create the admin token; returns the plaintext ONCE (None if one already exists)."""
        if self._read().get("admin_hash") and not rotate:
            return None
        tok = "fat-" + secrets.token_urlsafe(24)
        self._mutate(lambda d: d.__setitem__("admin_hash", _sha(tok)))
        self.audit("admin_token_created")
        return tok

    def check_admin(self, tok: str) -> bool:
        h = self._read().get("admin_hash")
        return bool(h and tok and hmac.compare_digest(h, _sha(tok)))

    # ---- join tokens ----
    def create_join_token(self, label: str = "", ttl_s: int = 86400, max_uses: int = 1, auto_approve: bool = False, channel: str = "site-controller") -> str:
        tok = "fjt-" + secrets.token_urlsafe(20)
        tid = secrets.token_hex(4)

        def f(d):
            d["join_tokens"][tid] = {"hash": _sha(tok), "label": label, "created": time.time(), "expires": time.time() + ttl_s if ttl_s else 0,
                                     "max_uses": max_uses, "uses": 0, "auto_approve": bool(auto_approve), "channel": channel}
        self._mutate(f)
        self.audit("join_token_created", id=tid, label=label, ttl_s=ttl_s, max_uses=max_uses, auto_approve=auto_approve)
        return tok

    def list_join_tokens(self) -> list:
        return [{"id": k, **{x: v[x] for x in ("label", "created", "expires", "max_uses", "uses", "auto_approve")}} for k, v in self._read().get("join_tokens", {}).items()]

    def revoke_join_token(self, tid: str) -> bool:
        def f(d):
            return d["join_tokens"].pop(tid, None) is not None
        ok = self._mutate(f)
        self.audit("join_token_revoked", id=tid, found=ok)
        return ok

    def _find_join(self, d, tok):
        h = _sha(tok or "")
        for tid, t in d.get("join_tokens", {}).items():
            if hmac.compare_digest(t["hash"], h):
                return tid, t
        return None, None

    def valid_join_token(self, tok: str) -> bool:
        tid, t = self._find_join(self._read(), tok)
        return bool(t and (not t["expires"] or t["expires"] > time.time()))

    # ---- nodes ----
    def join(self, join_token: str, name: str, node_id: str, serve_url: str = "", role: str = "node", info=None, static_names=()) -> dict:
        if not NAME_RE.match(name or ""):
            raise FleetError("bad node name (a-z 0-9 _ -, 2-41 chars)")
        if name in static_names:
            raise FleetError("name belongs to a statically configured host", 409)
        if serve_url and not re.match(r"^https?://[^/\s]+", serve_url):
            raise FleetError("bad serve_url")

        def f(d):
            tid, t = self._find_join(d, join_token)
            if not t or (t["expires"] and t["expires"] < time.time()):
                raise FleetError("invalid or expired join token", 401)
            ex = d["nodes"].get(name)
            if ex:
                if ex.get("node_id") != node_id:
                    raise FleetError("name already registered by another machine", 409)
                return {"status": ex["status"], "node_token": ex["token"]}
            if t["max_uses"] and t["uses"] >= t["max_uses"]:
                raise FleetError("join token already used up", 401)
            t["uses"] += 1
            tok = "fnt-" + secrets.token_urlsafe(24)
            d["nodes"][name] = {"node_id": node_id, "token": tok, "status": "approved" if t["auto_approve"] else "pending",
                                "serve_url": serve_url, "role": role, "info": info or {}, "joined": time.time(), "last_seen": 0,
                                "channel": t.get("channel", "site-controller"), "join_token_id": tid}
            return {"status": d["nodes"][name]["status"], "node_token": tok}
        res = self._mutate(f)
        self.audit("join", name=name, status=res["status"], role=role)
        return res

    def node_by_token(self, tok: str):
        if not tok:
            return None, None
        for n, v in self._read().get("nodes", {}).items():
            if hmac.compare_digest(v["token"], tok):
                return n, v
        return None, None

    def set_status(self, name: str, status: str) -> bool:
        def f(d):
            if name not in d["nodes"]:
                return False
            d["nodes"][name]["status"] = status
            return True
        ok = self._mutate(f)
        self.audit("node_" + status, name=name, found=ok)
        return ok

    def delete_node(self, name: str) -> bool:
        ok = self._mutate(lambda d: d["nodes"].pop(name, None) is not None)
        self.live.pop(name, None)
        self.audit("node_deleted", name=name, found=ok)
        return ok

    def heartbeat(self, name: str, payload: dict) -> None:
        prev = self.live.get(name, {})
        self.live[name] = {"ts": time.time(), "payload": payload, "first": prev.get("first", time.time())}
        if time.time() - self._read()["nodes"].get(name, {}).get("last_seen", 0) > 300:
            def f(d):
                if name in d["nodes"]:
                    d["nodes"][name]["last_seen"] = time.time()
                    d["nodes"][name]["version"] = payload.get("version")
            self._mutate(f)

    def nodes(self) -> list:
        now, out = time.time(), []
        for n, v in self._read().get("nodes", {}).items():
            lv = self.live.get(n)
            seen = lv["ts"] if lv else v.get("last_seen", 0)
            p = (lv or {}).get("payload", {})
            out.append({"name": n, "status": v["status"], "role": v.get("role"), "online": bool(seen and now - seen < ONLINE_S and v["status"] == "approved"),
                        "last_seen_s_ago": round(now - seen) if seen else None, "version": p.get("version") or v.get("version"),
                        "channel": v.get("channel"), "serve_url": v.get("serve_url"), "last_update": p.get("last_update"),
                        "last_check": p.get("last_check"), "previous": p.get("previous"), "bad_versions": p.get("bad_versions"),
                        "stats": p.get("stats"), "reachable_nodes": p.get("reachable_nodes")})
        return out

    @staticmethod
    def root_free_mb(stats: dict | None) -> int | None:
        """Root fs free MB from a heartbeat's stats: exact `root_free_mb` (new agents) or disk['/'].free_gb (older)."""
        st = stats or {}
        if isinstance(st.get("root_free_mb"), (int, float)):
            return int(st["root_free_mb"])
        gb = ((st.get("disk") or {}).get("/") or {}).get("free_gb")
        return int(float(gb) * 1000) if isinstance(gb, (int, float)) else None

    def sites_public(self) -> list:
        try:
            low_mb = float(os.environ.get("FLEET_SITE_DISK_LOW_MB") or SITE_DISK_LOW_MB)
        except ValueError:
            low_mb = SITE_DISK_LOW_MB
        out = []
        for n in self.nodes():
            if n["status"] != "approved":
                continue
            free = self.root_free_mb(n.get("stats"))
            out.append(self._site_row(n) | {"root_free_mb": free, "disk_low": free is not None and free < low_mb, "disk_low_mb": low_mb})
        return out

    @staticmethod
    def _site_row(n: dict) -> dict:
        return {k: n[k] for k in ("name", "role", "online", "last_seen_s_ago", "version", "status", "last_update", "last_check", "previous", "bad_versions")} | {"load": (n.get("stats") or {}).get("load"),
                "uptime_s": (n.get("stats") or {}).get("uptime_s"),
                "disk_free_gb": ((n.get("stats") or {}).get("disk", {}).get("/") or {}).get("free_gb"),
                "mem_available_mb": ((n.get("stats") or {}).get("mem_mb") or {}).get("available"), "mem_total_mb": ((n.get("stats") or {}).get("mem_mb") or {}).get("total"),
                "asset_rollout": (n.get("stats") or {}).get("asset_rollout")}

    def hosts(self) -> list:
        """Approved nodes that serve inference, as fleet_hosts.json-style push entries (phase 2 routing)."""
        return [{"name": n, "url": v["serve_url"], "mode": "push", "token": v["token"], "route": True, "slots": v.get("slots", 2), "dynamic": True}
                for n, v in self._read().get("nodes", {}).items() if v["status"] == "approved" and v.get("serve_url") and v.get("role") in ("node", "site-hub")]

    # ---- config ----
    def config(self) -> dict:
        return {**DEFAULT_CONFIG, **self._read().get("config", {})}

    def set_config(self, **kw) -> dict:
        self._mutate(lambda d: d["config"].update(kw))
        self.audit("config_set", **kw)
        return self.config()

    # ---- releases ----
    def rel_dir(self, channel: str) -> str:
        if not re.match(r"^[a-z0-9-]+$", channel):
            raise FleetError("bad channel")
        return os.path.join(self.dir, "releases", channel)

    def publish(self, channel: str, src_dir: str, build: int | None = None, extra: dict | None = None, meta: dict | None = None) -> dict:
        self.init_keys()
        rd = self.rel_dir(channel)
        os.makedirs(rd, exist_ok=True)
        tmp = os.path.join(rd, "_build.zip")
        m = fu.build_bundle(src_dir, channel, tmp, build=build, extra=extra, meta=meta)
        os.replace(tmp, os.path.join(rd, m["version"] + ".zip"))
        m = fu.sign_manifest(m, self._seed())
        if meta and meta.get("commit"):
            m["commit"] = meta["commit"]   # informational (not signed); the signed copy is RELEASE.json inside the zip
        fp.write_private(os.path.join(rd, m["version"] + ".json"), json.dumps(m))
        fp.write_private(os.path.join(rd, "latest.json"), json.dumps(m))
        self.audit("release_published", channel=channel, version=m["version"], sha256=m["sha256"], **({"commit": meta["commit"]} if meta and meta.get("commit") else {}))
        return m

    def prune_releases(self, channel: str, keep: int = 10) -> list:
        """Drop all but the newest `keep` published versions of a channel (latest.json's version is always kept)."""
        rd = self.rel_dir(channel)
        latest = (self.manifest(channel) or {}).get("version")
        try:
            vers = sorted({f[:-5] for f in os.listdir(rd) if f.endswith(".json") and f != "latest.json"},
                          key=lambda v: os.path.getmtime(os.path.join(rd, v + ".json")), reverse=True)
        except OSError:
            return []
        gone = [v for v in vers[keep:] if v != latest]
        for v in gone:
            for ext in (".json", ".zip"):
                try:
                    os.remove(os.path.join(rd, v + ext))
                except OSError:
                    pass
        return gone

    # ---- home nodes (sonic, vulcan): last update check per channel, for the dashboard; kept in home-checks.json ----
    def _home_checks_path(self) -> str:
        return os.path.join(self.dir, "home-checks.json")

    def _load_home_checks(self) -> dict:
        try:
            with open(self._home_checks_path(), encoding="utf-8") as fh:
                d = json.load(fh)
        except (OSError, ValueError):
            return {}
        if not isinstance(d, dict):
            return {}
        return {ch: v for ch, v in d.items() if isinstance(ch, str) and ch.startswith(fu.HOME_PREFIX) and isinstance(v, dict)}

    def note_home_check(self, channel: str, client: str, current: str | None, result: str | None = None) -> None:
        self.home_checks = getattr(self, "home_checks", {})
        prev = self.home_checks.get(channel) or {}
        self.home_checks[channel] = {"ts": time.time(), "client": client, "current": (current or prev.get("current") or "")[:80] or None,
                                     "result": (result or prev.get("result") or "")[:40] or None}
        try:
            fp.write_private(self._home_checks_path(), json.dumps(self.home_checks))
        except OSError as e:   # never breaks the release request that noted it
            self.audit("home_checks_write_failed", error=str(e)[:200])

    def manifest(self, channel: str, version: str | None = None) -> dict | None:
        rd = self.rel_dir(channel)
        if version is not None and not re.match(r"^[A-Za-z0-9._+-]+$", version):
            raise FleetError("bad version")
        try:
            with open(os.path.join(rd, (version + ".json") if version else "latest.json"), encoding="utf-8") as fh:
                return json.load(fh)
        except (OSError, ValueError):
            return None

    def bundle_path(self, channel: str, version: str) -> str | None:
        if not re.match(r"^[A-Za-z0-9._+-]+$", version):
            return None
        p = os.path.join(self.rel_dir(channel), version + ".zip")
        return p if os.path.isfile(p) else None

    # ---- remote control of site controllers: signed, allowlisted commands (see fleet_remote.py) ----
    def queue_command(self, node: str, op: str, args: dict | None = None, ttl_s: int = 600, by: str = "admin") -> dict:
        v = self._read()["nodes"].get(node)
        if not v or v.get("status") != "approved":
            raise FleetError("unknown or unapproved node", 404)
        try:
            c = fr.make_command(self._seed(), node, op, args or {}, ttl_s, fr.nfs_allowed())
        except ValueError as e:
            raise FleetError(str(e), 400)

        def f(d):
            cm = d.setdefault("commands", {})
            cm[c["id"]] = {"cmd": c, "status": "queued", "queued": time.time(), "by": by}
            for k in sorted(cm, key=lambda x: cm[x]["queued"])[:-200]:   # keep the last 200
                del cm[k]
        self._mutate(f)
        self.audit("site_cmd_queued", id=c["id"], node=node, op=op, args=c["args"], exp=c["exp"], by=by)
        return {"id": c["id"], "node": node, "op": op, "args": c["args"], "expires": c["exp"]}

    def pending_commands(self, node: str) -> list:
        now = time.time()
        out, ids = [], []
        for cid, rec in (self._read().get("commands") or {}).items():
            c = rec["cmd"]
            if c["node"] == node and rec["status"] in ("queued", "delivered") and c["exp"] > now:
                out.append(c)
                if rec["status"] == "queued":
                    ids.append(cid)
        if ids:
            def f(d):
                for cid in ids:
                    d["commands"][cid]["status"], d["commands"][cid]["delivered"] = "delivered", time.time()
            self._mutate(f)
            for cid in ids:
                self.audit("site_cmd_delivered", id=cid, node=node)
        return out

    def command_result(self, node: str, body: dict) -> bool:
        cid = str(body.get("id", ""))
        rec = (self._read().get("commands") or {}).get(cid)
        if not rec or rec["cmd"]["node"] != node:
            return False
        res = {k: body.get(k) for k in ("ok", "result", "error", "op", "ts")}
        if len(json.dumps(res)) > 150000:
            res = {"ok": body.get("ok"), "error": "result too large", "truncated": True}

        def f(d):
            d["commands"][cid].update(status="done" if body.get("ok") else "failed", result=res, finished=time.time())
        self._mutate(f)
        self.audit("site_cmd_result", id=cid, node=node, ok=bool(body.get("ok")), error=str(body.get("error") or "")[:200])
        return True

    def commands(self, node: str | None = None, cid: str | None = None, n: int = 20) -> list:
        rows = []
        for k, rec in (self._read().get("commands") or {}).items():
            if (node and rec["cmd"]["node"] != node) or (cid and k != cid):
                continue
            exp = rec["cmd"]["exp"]
            st = "expired" if rec["status"] in ("queued", "delivered") and exp < time.time() else rec["status"]
            rows.append({"id": k, "node": rec["cmd"]["node"], "op": rec["cmd"]["op"], "args": rec["cmd"]["args"], "status": st, "queued": rec["queued"],
                         "delivered": rec.get("delivered"), "finished": rec.get("finished"), "result": rec.get("result")})
        return sorted(rows, key=lambda r: r["queued"])[-n:]

    # ---- admin dispatch (HTTP /fleet/admin/call and fleetctl hub ...) ----
    def admin_call(self, op: str, **a):
        ops = {
            "status": lambda: {"nodes": self.nodes(), "config": self.config(), "root_pubkey": self.root_pubkey(), "tokens": self.list_join_tokens()},
            "nodes": self.nodes,
            "approve": lambda: self.set_status(a["name"], "approved"),
            "revoke": lambda: self.set_status(a["name"], "revoked"),
            "delete_node": lambda: self.delete_node(a["name"]),
            "token_list": self.list_join_tokens,
            "token_create": lambda: self.create_join_token(a.get("label", ""), int(a.get("ttl_s", 86400)), int(a.get("max_uses", 1)), bool(a.get("auto_approve")), a.get("channel", "site-controller")),
            "token_revoke": lambda: self.revoke_join_token(a["id"]),
            "set_config": lambda: self.set_config(**a.get("values", {})),
            "audit_tail": lambda: self.audit_tail(int(a.get("n", 50))),
            "site_cmd": lambda: self.queue_command(a["node"], a["op"], a.get("args"), int(a.get("ttl_s", 600)), by="admin-api"),
            "site_cmds": lambda: self.commands(a.get("node"), a.get("id"), int(a.get("n", 20))),
        }
        if op not in ops:
            raise FleetError(f"unknown op {op}")
        res = ops[op]()
        if op not in ("status", "nodes", "token_list", "audit_tail", "site_cmds"):
            self.audit("admin_call", op=op, args={k: v for k, v in a.items() if k != "token"})
        return res

    def audit_tail(self, n: int = 50) -> list:
        try:
            with open(os.path.join(self.dir, "audit.log"), encoding="utf-8") as fh:
                return [json.loads(x) for x in fh.readlines()[-n:] if x.strip()]
        except OSError:
            return []


DROPBOX_MAX_BYTES = 8 * 1024 * 1024
DROPBOX_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,80}$")
DROPBOX_CODE_RE = re.compile(r"^fdc-([0-9a-f]{12})-[A-Za-z0-9_-]{20,80}$")
DROPBOX_MAX_FAILS = 5          # wrong secrets for one code id -> that code is locked for good
DROPBOX_UNKNOWN_MAX = 20       # codes with no matching id inside DROPBOX_UNKNOWN_WINDOW_S -> 429 for such codes
DROPBOX_UNKNOWN_WINDOW_S = 600.0


class Dropbox:
    """One-way upload inbox under <state>/dropbox. A sender holds a one-time code `fdc-<id>-<secret>`; only
    sha256(code) is stored. The id (not secret) selects the record so wrong secrets can be counted per code; the
    whole code is then compared in constant time. Authentication never looks at the client address, so it works
    the same through Cloudflare. codes.json is shared by the front (uploads) and fleetctl (new codes): every
    read-modify-write holds an exclusive flock."""

    def __init__(self, state_dir: str, audit=None):
        self.dir = os.path.join(state_dir, "dropbox")
        self.codes_path = os.path.join(self.dir, "codes.json")
        self._audit = audit or (lambda *a, **k: None)
        self._lk = threading.RLock()
        self._busy: set[str] = set()      # code ids with an upload in progress (this process)
        self._unknown: list[float] = []   # times of recent attempts with an unknown code id

    # ---- storage ----
    def _mkdir(self) -> None:
        os.makedirs(self.dir, mode=0o700, exist_ok=True)
        try:
            os.chmod(self.dir, 0o700)
        except OSError:
            pass

    def _load(self) -> dict:
        try:
            with open(self.codes_path, encoding="utf-8") as fh:
                d = json.load(fh)
            return d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            return {}

    def _mutate(self, fn):
        self._mkdir()
        with self._lk:
            lf = os.open(os.path.join(self.dir, ".lock"), os.O_WRONLY | os.O_CREAT, 0o600)
            try:
                try:
                    import fcntl
                    fcntl.flock(lf, fcntl.LOCK_EX)
                except ImportError:  # the hub is Linux; keep the module importable elsewhere
                    pass
                d = self._load()
                out = fn(d)
                fp.write_private(self.codes_path, json.dumps(d, indent=1))
                return out
            finally:
                os.close(lf)

    @staticmethod
    def name_ok(name: str) -> bool:
        # no leading dot (., .., temp/lock files) and never the code store or its temp files
        return bool(isinstance(name, str) and DROPBOX_NAME_RE.match(name)) and not name.startswith(".") and not name.lower().startswith("codes.json")

    # ---- codes ----
    def create_code(self, ttl_s: int = 86400, name: str = "", by: str = "local") -> dict:
        if name and not self.name_ok(name):
            raise FleetError("bad file name (letters, digits, . _ - ; 1-80 chars; no leading dot)")
        ttl_s = max(60, min(int(ttl_s), 30 * 86400))
        cid = secrets.token_hex(6)
        code = f"fdc-{cid}-{secrets.token_urlsafe(32)}"
        rec = {"hash": _sha(code), "created": time.time(), "expires": time.time() + ttl_s, "name": name or "", "fails": 0, "used": None, "locked": False}

        def fn(d):
            now = time.time()
            for k in [k for k, v in d.items() if v.get("expires", 0) < now - 30 * 86400]:  # drop long-dead records
                del d[k]
            d[cid] = rec
        self._mutate(fn)
        self._audit("dropbox_code_created", id=cid, name=name or "", expires=rec["expires"], by=by)
        return {"code": code, "id": cid, "name": name or "(any)", "expires": rec["expires"]}

    def list_codes(self) -> list:
        now = time.time()
        return [{"id": k, "name": v.get("name") or "(any)", "expires": v.get("expires"), "fails": v.get("fails", 0),
                 "state": "used" if v.get("used") else "locked" if v.get("locked") else "expired" if v.get("expires", 0) < now else "active"}
                for k, v in sorted(self._load().items(), key=lambda kv: kv[1].get("created", 0))]

    def begin(self, code: str, name: str) -> str:
        """Authorise one upload of `name`. Returns the code id (reserved until finish/abort) or raises FleetError.
        Every refusal for a bad / expired / used / locked code is the same 401, so nothing about a code leaks."""
        code = code if isinstance(code, str) else ""
        m = DROPBOX_CODE_RE.match(code)
        cid = m.group(1) if m else ""
        now = time.time()
        if not cid or cid not in self._load():
            with self._lk:
                self._unknown = [t for t in self._unknown if now - t < DROPBOX_UNKNOWN_WINDOW_S]
                if len(self._unknown) >= DROPBOX_UNKNOWN_MAX:
                    raise FleetError("too many bad upload codes; try again later", 429)
                self._unknown.append(now)
            hmac.compare_digest(_sha(code), _sha(""))  # same work as a real check
            self._audit("dropbox_denied", reason="unknown code")
            raise FleetError("bad upload code", 401)

        def fn(d):
            rec = d.get(cid)
            if not rec:
                return "unknown", 401
            if rec.get("locked"):
                return "locked", 429
            good = hmac.compare_digest(_sha(code), str(rec.get("hash", "")))
            if not good:
                rec["fails"] = int(rec.get("fails", 0)) + 1
                if rec["fails"] >= DROPBOX_MAX_FAILS:
                    rec["locked"] = True
                    return "locked", 429
                return "wrong code", 401
            if rec.get("used"):
                return "already used", 401
            if rec.get("expires", 0) < now:
                return "expired", 401
            if rec.get("name") and rec["name"] != name:
                return "code is for another file name", 403
            if cid in self._busy:
                return "upload in progress", 409
            self._busy.add(cid)
            return "", 0
        reason, status = self._mutate(fn)
        if status:
            self._audit("dropbox_denied", id=cid, reason=reason)
            if status == 429:
                raise FleetError("upload code locked after too many bad attempts", 429)
            if status in (403, 409):
                raise FleetError(reason, status)
            raise FleetError("bad upload code", 401)
        return cid

    def abort(self, cid: str) -> None:
        with self._lk:
            self._busy.discard(cid)

    def part_path(self, cid: str) -> str:
        self._mkdir()
        return os.path.join(self.dir, f".part-{cid}-{secrets.token_hex(4)}")

    def finish(self, cid: str, name: str, part: str, size: int, sha256: str, ip: str = "") -> dict:
        """Move a fully received temp file into place (never over an existing file) and burn the code."""
        dst = os.path.join(self.dir, name)
        try:
            with self._lk:
                os.chmod(part, 0o600)
                try:
                    os.link(part, dst)  # atomic, fails if the name exists
                except FileExistsError:
                    raise FleetError("a file with this name was already received; use another name", 409)
                os.unlink(part)

                def fn(d):
                    if cid in d:
                        d[cid]["used"] = time.time()
                        d[cid]["file"] = name
                self._mutate(fn)
        finally:
            self.abort(cid)
            try:
                os.unlink(part)
            except OSError:
                pass
        # the address is recorded for the log only; it is never part of any access decision
        self._audit("dropbox_put", name=name, size=size, sha256=sha256, ip=(ip or "")[:64], code_id=cid)
        return {"ok": True, "size": size, "sha256": sha256}

    def list_files(self) -> list:
        out = []
        try:
            names = sorted(os.listdir(self.dir))
        except OSError:
            return out
        for n in names:
            p = os.path.join(self.dir, n)
            if not self.name_ok(n) or not os.path.isfile(p) or os.path.islink(p):
                continue
            h = hashlib.sha256()
            with open(p, "rb") as fh:
                for chunk in iter(lambda: fh.read(1 << 20), b""):
                    h.update(chunk)
            st = os.stat(p)
            out.append({"name": n, "size": st.st_size, "sha256": h.hexdigest(), "received": round(st.st_mtime, 3), "path": p})
        return out


def mount_dropbox(app, fst) -> Dropbox:
    """PUT /fleet/dropbox/<name>: the only HTTP surface of the dropbox (no GET, no listing, no delete)."""
    from fastapi import Request
    from fastapi.responses import JSONResponse

    dbx = fst.dropbox

    def err(msg, code):
        return JSONResponse({"ok": False, "error": msg}, status_code=code)

    @app.put("/fleet/dropbox/{name}")
    async def f_dropbox_put(req: Request, name: str):
        if not dbx.name_ok(name):
            return err("bad file name", 400)
        try:
            declared = int(req.headers.get("content-length") or -1)
        except ValueError:
            return err("bad content-length", 400)
        try:
            cid = dbx.begin(req.headers.get("x-fleet-upload-code", ""), name)
        except FleetError as e:
            return err(str(e), e.code)
        if declared > DROPBOX_MAX_BYTES:
            dbx.abort(cid)
            return err(f"too large (limit {DROPBOX_MAX_BYTES} bytes)", 413)
        if os.path.lexists(os.path.join(dbx.dir, name)):
            dbx.abort(cid)
            return err("a file with this name was already received; use another name", 409)
        part, size, h, fh = dbx.part_path(cid), 0, hashlib.sha256(), None
        try:
            fh = os.fdopen(os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb")
            async for chunk in req.stream():
                size += len(chunk)
                if size > DROPBOX_MAX_BYTES:
                    raise FleetError(f"too large (limit {DROPBOX_MAX_BYTES} bytes)", 413)
                h.update(chunk)
                fh.write(chunk)
            fh.flush(); os.fsync(fh.fileno()); fh.close(); fh = None
            if size == 0:
                raise FleetError("empty body", 400)
            if 0 <= declared != size:
                raise FleetError("body shorter than content-length", 400)
            ip = req.headers.get("cf-connecting-ip") or req.headers.get("x-forwarded-for") or (req.client.host if req.client else "")
            return dbx.finish(cid, name, part, size, h.hexdigest(), ip)
        except FleetError as e:
            return err(str(e), e.code)
        except Exception:  # client went away mid-upload, disk error: the code stays usable
            return err("upload failed", 400)
        finally:
            if fh:
                fh.close()
            dbx.abort(cid)
            try:
                os.unlink(part)
            except OSError:
                pass

    return dbx


_PRIV_NETS = [ipaddress.ip_network(n) for n in ("127.0.0.0/8", "::1/128", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10", "fd7a:115c:a1e0::/48")]


def admin_network_ok(client_host: str, headers) -> bool:
    if headers.get("x-forwarded-for") or headers.get("cf-connecting-ip") or headers.get("x-real-ip"):
        return False  # came through a reverse proxy / Cloudflare: never allow admin from there
    try:
        ip = ipaddress.ip_address(client_host)
    except ValueError:
        return False
    return any(ip in n for n in _PRIV_NETS)


BOOTSTRAP_SH = r"""#!/bin/sh
# OpenJev site controller bootstrap. Needs CF_ACCESS_CLIENT_ID / CF_ACCESS_CLIENT_SECRET in the environment
# (or CF_ENV_FILE=<0600 file with both lines); run via `sudo env ... sh` - sudo-rs ignores -E. Downloads the package from the hub, unpacks it, runs install.sh.
set -eu
HUB="${FLEET_HUB_URL:-__HUB__}"
if [ -z "${CF_ACCESS_CLIENT_ID:-}" ] && [ -n "${CF_ENV_FILE:-}" ] && [ -r "$CF_ENV_FILE" ]; then  # secrets arrive via a 0600 file, never argv
  while IFS='=' read -r k v; do case "$k" in CF_ACCESS_CLIENT_ID|CF_ACCESS_CLIENT_SECRET) export "$k=$v";; esac; done < "$CF_ENV_FILE"
fi
[ -n "${CF_ACCESS_CLIENT_ID:-}" ] && [ -n "${CF_ACCESS_CLIENT_SECRET:-}" ] || { echo "CF_ACCESS_CLIENT_ID / CF_ACCESS_CLIENT_SECRET not set" >&2; exit 1; }
[ "$(id -u)" = 0 ] || { echo "run as root: sudo env CF_ENV_FILE=<file> sh $0" >&2; exit 1; }
D="$(mktemp -d)"; trap 'rm -rf "$D"' EXIT
get() { printf 'header = "CF-Access-Client-Id: %s"
header = "CF-Access-Client-Secret: %s"
' "$CF_ACCESS_CLIENT_ID" "$CF_ACCESS_CLIENT_SECRET" | curl -fsS -K - -o "$1" "$2"; }
get "$D/pkg.zip" "$HUB/fleet/bootstrap/site-controller.zip"
get "$D/main-key.pub" "$HUB/fleet/bootstrap/main-key.pub"
python3 -m zipfile -e "$D/pkg.zip" "$D"
chmod +x "$D"/openjev-site-controller/install.sh
cd "$D/openjev-site-controller"
./install.sh --hub "$HUB" --main-key "$D/main-key.pub" "$@"
"""


def enabled() -> bool:
    return os.environ.get("FLEET_ROLE", "").lower() in ("hub", "site-hub")


def mount_alerts(app, fst, state=None, interval_s: float = 60.0):
    """Every minute: site disk low / host down / watchdog restart -> Donna's outbox (fleet_alerts; off unless the
    outbox directory exists, one message per kind per 6 h). Never raises into the front."""
    import asyncio
    import fleet_alerts

    notifier = fleet_alerts.Notifier()
    app.state.fleet_alerts = notifier

    async def loop():
        while True:
            await asyncio.sleep(interval_s)
            if notifier.enabled:
                gpu = (state or {}).get("gpu") if isinstance(state, dict) else None
                await asyncio.to_thread(fleet_alerts.hub_tick, notifier, fst, gpu)

    @app.on_event("startup")
    async def _alerts_start():
        app.state.fleet_alerts_task = asyncio.create_task(loop())

    @app.on_event("shutdown")
    async def _alerts_stop():
        t = getattr(app.state, "fleet_alerts_task", None)
        if t:
            t.cancel()
            await asyncio.gather(t, return_exceptions=True)
    return notifier


def mount(app, static_names_fn=lambda: (), state=None):
    """Register /fleet/* routes on the FastAPI app (call BEFORE the catch-all proxy route)."""
    from fastapi import Request
    from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse

    fst = FleetState()
    fst.init_keys()
    app.state.fleet = fst

    def err(msg, code):
        return JSONResponse({"ok": False, "error": msg}, status_code=code)

    def bearer(req):
        a = req.headers.get("authorization", "")
        return a[7:].strip() if a.lower().startswith("bearer ") else ""

    def home_lan(req, channel):
        """Home-node channels (home-*) are served without a token to direct LAN clients only: the bundles hold no
        secrets and are accepted by the node only when the Ed25519 signature verifies. Anything that came through
        Cloudflare / a reverse proxy is refused, like the admin API."""
        return channel.startswith(fu.HOME_PREFIX) and admin_network_ok(req.client.host if req.client else "", req.headers)

    def node_or_join(req):
        t = bearer(req)
        n, v = fst.node_by_token(t)
        if n and v["status"] == "approved":
            return n
        return "join-token" if fst.valid_join_token(t) else None

    @app.get("/fleet/pubkey")
    async def f_pub():
        pk = fst.root_pubkey()
        return {"pubkey": pk, "fingerprint": fs.fingerprint(pk)}

    @app.post("/fleet/join")
    async def f_join(req: Request):
        try:
            b = await req.json()
            res = fst.join(b.get("join_token", ""), (b.get("name") or "").strip().lower(), b.get("node_id") or "", b.get("serve_url", ""),
                           b.get("role", "node"), b.get("info"), static_names=set(static_names_fn()))
        except FleetError as e:
            return err(str(e), e.code)
        except Exception:
            return err("bad request", 400)
        # forwarded headers are trusted for LOGGING ONLY (never for any access decision)
        fst.audit("join_from", name=(b.get("name") or "")[:41], ip=(req.headers.get("cf-connecting-ip") or req.headers.get("x-forwarded-for") or (req.client.host if req.client else ""))[:64])
        return {"ok": True, **res, "root_pubkey": fst.root_pubkey()}

    @app.post("/fleet/heartbeat")
    async def f_hb(req: Request):
        n, v = fst.node_by_token(bearer(req))
        if not n:
            return err("unknown token", 401)
        if v["status"] != "approved":
            return err(f"node is {v['status']}", 403)
        try:
            fst.heartbeat(n, await req.json())
        except Exception:
            return err("bad request", 400)
        m = fst.manifest(v.get("channel", "site-controller"))
        return {"ok": True, "status": v["status"], "server_time": time.time(), "config": fst.config(),
                "latest": {"version": m["version"], "build": m["build"]} if m else None, "commands": fst.pending_commands(n)}

    @app.post("/fleet/command_result")
    async def f_cmd_result(req: Request):
        n, v = fst.node_by_token(bearer(req))
        if not n or v["status"] != "approved":
            return err("unknown token", 401)
        try:
            ok = fst.command_result(n, await req.json())
        except Exception:
            return err("bad request", 400)
        return {"ok": True} if ok else err("unknown command", 404)

    @app.get("/fleet/release/latest")
    async def f_latest(req: Request, channel: str = "site-controller", current: str = "", result: str = ""):
        if not (home_lan(req, channel) or node_or_join(req)):
            return err("unauthorized", 401)
        try:
            m = fst.manifest(channel)
        except FleetError as e:
            return err(str(e), e.code)
        if channel.startswith(fu.HOME_PREFIX):
            fst.note_home_check(channel, req.client.host if req.client else "", current, result)
        return m if m else err("no release published", 404)

    @app.get("/fleet/release/{channel}/{version}")
    async def f_manifest(req: Request, channel: str, version: str):
        if not (home_lan(req, channel) or node_or_join(req)):
            return err("unauthorized", 401)
        try:
            m = fst.manifest(channel, version)
        except FleetError as e:
            return err(str(e), e.code)
        return m if m else err("unknown version", 404)

    @app.get("/fleet/release/{channel}/{version}/bundle")
    async def f_bundle(req: Request, channel: str, version: str):
        if not (home_lan(req, channel) or node_or_join(req)):
            return err("unauthorized", 401)
        try:
            p = fst.bundle_path(channel, version)
        except FleetError as e:
            return err(str(e), e.code)
        return FileResponse(p, media_type="application/zip") if p else err("unknown version", 404)

    # ---- bootstrap package (no secrets inside; the edge's Cloudflare Access service token is the gate) ----
    bdir = os.path.join(fst.dir, "bootstrap")

    @app.get("/fleet/bootstrap/site-controller.zip")
    async def f_boot_zip():
        p = os.path.join(bdir, "site-controller.zip")
        return FileResponse(p, media_type="application/zip") if os.path.isfile(p) else err("no bootstrap package staged (fleetctl hub bootstrap)", 404)

    @app.get("/fleet/bootstrap/main-key.pub")
    async def f_boot_key():
        p = os.path.join(bdir, "main-key.pub")
        return PlainTextResponse(open(p).read()) if os.path.isfile(p) else err("no main key staged", 404)

    @app.get("/fleet/bootstrap/install")
    async def f_boot_install(req: Request):
        pub = os.environ.get("FLEET_PUBLIC_URL", "").rstrip("/")
        if not pub:
            via_cf = "https" in req.headers.get("cf-visitor", "") or bool(req.headers.get("cf-connecting-ip"))
            proto = "https" if (via_cf or req.headers.get("x-forwarded-proto") == "https") else req.headers.get("x-forwarded-proto", req.url.scheme)
            pub = f"{proto}://{req.headers.get('x-forwarded-host') or req.headers.get('host', '')}"
        return PlainTextResponse(BOOTSTRAP_SH.replace("__HUB__", pub))

    @app.get("/fleet/home-releases")
    async def f_home_releases():
        """Per home channel: latest published version/commit and the last update check a home node made (no secrets)."""
        out = {}
        for ch in fu.CHANNELS:
            if not ch.startswith(fu.HOME_PREFIX):
                continue
            try:
                m = fst.manifest(ch) or {}
            except FleetError:
                m = {}
            out[ch] = {"latest": m.get("version"), "commit": m.get("commit"), "last_check": getattr(fst, "home_checks", {}).get(ch)}
        return {"channels": out, "ts": time.time()}

    @app.get("/fleet/sites")
    async def f_sites():
        return {"sites": fst.sites_public(), "ts": time.time()}

    @app.post("/fleet/admin/call")
    async def f_admin(req: Request):
        client = req.client.host if req.client else ""
        if not admin_network_ok(client, req.headers):
            return err("admin API not reachable from this network path", 403)
        if not fst.check_admin(req.headers.get("x-fleet-admin", "")):
            fst.audit("admin_denied", client=client)
            return err("bad admin token", 401)
        try:
            b = await req.json()
            res = fst.admin_call(b.get("op", ""), **(b.get("args") or {}))
        except FleetError as e:
            return err(str(e), e.code)
        except (KeyError, TypeError):
            return err("bad args", 400)
        return {"ok": True, "result": res}

    mount_dropbox(app, fst)
    mount_alerts(app, fst, state)

    import fleet_tunnel
    fleet_tunnel.mount_tunnel(app, fst, state)
    return fst
