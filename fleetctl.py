#!/usr/bin/env python3
"""fleetctl - control the OpenJev fleet from the site controller VM (and the hub operator on .11).

On the VM:   fleetctl version | status | update [--check] | rollback | logs [-n N] | restart | selfcheck
             fleetctl nodes|deploy|rollout|exec   (placeholders until phase 2: Windows nodes)
On the hub:  fleetctl hub init|token|nodes|approve|revoke|publish|audit|config   (needs fleet_node.py)
Over SSH:    fleetctl gate --mode ro|rw   (use as an authorized_keys forced command; allowlist only)
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fleet_client as fc  # noqa: E402
import fleet_platform as fp  # noqa: E402

ROOT_WRAPPER = "/usr/local/sbin/openjev-fleet-root"
RO_CMDS = {"version", "status", "logs", "nodes", "selfcheck", "audit"}
RW_CMDS = RO_CMDS | {"update", "rollback", "restart"}


def out(o) -> None:
    print(o if isinstance(o, str) else json.dumps(o, indent=2, default=str))


def need_root(cmd: list) -> int:
    """update/rollback/restart act on /opt and systemd: go through the fixed sudo wrapper when not root."""
    if hasattr(os, "geteuid") and os.geteuid() != 0 and not os.environ.get("FLEET_NO_SUDO"):
        return subprocess.call(["sudo", "-n", ROOT_WRAPPER] + cmd)
    return -1


def cmd_version(a) -> int:
    rel = fc.current_release()
    from_ = fc.load_state().get("last_update")
    out({"version": rel.get("version"), "build": rel.get("build"), "channel": rel.get("channel"), "last_update": from_})
    return 0


def cmd_status(a) -> int:
    cfg = fp.load_conf()
    node = fc.load_node()
    rel = fc.current_release()
    hb = {}
    try:
        with open(os.path.join(fp.DATA_DIR, "heartbeat.json")) as fh:
            hb = json.load(fh)
    except (OSError, ValueError):
        pass
    hub = fc.hub_url(cfg, node) or hb.get("hub") or ""
    node = node or {"name": hb.get("name")}
    hub_ok = None
    if hub:
        try:
            hub_ok = fc.http_json("GET", hub + "/fleet/pubkey", timeout=5, cfg=cfg)[0] == 200
        except Exception:
            hub_ok = False
    cur = os.path.join(fp.APP_ROOT, "current")
    out({"name": node.get("name"), "joined": bool(node.get("token") or hb.get("name")), "hub": hub, "hub_reachable": hub_ok,
         "version": rel.get("version"), "current": fp.os.path.basename(os.path.realpath(cur)) if os.path.islink(cur) else None,
         "heartbeat": {"age_s": round(time.time() - hb["ts"]) if hb.get("ts") else None, "ok": hb.get("ok"), "err": hb.get("err")},
         "services": {s: fp.service_active(s) for s in ("heartbeat",)}, "timer_active": subprocess.call(["systemctl", "is-active", "--quiet", "openjev-fleet-update.timer"]) == 0,
         "stats": fp.host_stats()})
    return 0


def cmd_update(a) -> int:
    r = need_root(["update"] + (["--check"] if a.check else []) + (["--force"] if a.force else []) + (["--version", a.version] if a.version else []))
    if r >= 0:
        return r
    import fleet_update as fu
    res = fu.update(fp.load_conf(), force=a.force, version=a.version, dry_run=a.check)
    out(res)
    return 0 if res["result"] in ("up-to-date", "updated", "available") else 1


def cmd_rollback(a) -> int:
    r = need_root(["rollback"])
    if r >= 0:
        return r
    import fleet_update as fu
    res = fu.rollback("manual")
    out(res)
    return 0 if res.get("ok") else 1


def cmd_restart(a) -> int:
    r = need_root(["restart"])
    if r >= 0:
        return r
    return 0 if fp.service_restart("heartbeat") else 1


def cmd_logs(a) -> int:
    return subprocess.call(["journalctl", "--no-pager", "-n", str(max(1, min(a.n, 2000))), "-u", "openjev-fleet-*"])


def cmd_selfcheck(a) -> int:
    import fleet_sign, fleet_update  # noqa: F401  (imports are the check)
    seed = "9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60"
    ok = fleet_sign.verify(fleet_sign.public_key(seed), b"", fleet_sign.sign(seed, b""))
    out({"ok": ok, "release": fc.current_release()})
    return 0 if ok else 1


def cmd_run_heartbeat(a) -> int:
    fc.heartbeat_loop(fp.load_conf())
    return 0


def cmd_site(a) -> int:
    import logging
    import threading
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    import fleet_gizmo, fleet_site, fleet_siteapi, fleet_tunnel
    cfg = fp.load_conf()
    if a.site_cmd == "enable":
        return subprocess.call([sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "postinstall.py")])
    site = fleet_site.Site()
    import fleet_site_pcmodels
    fleet_site_pcmodels.start(site)   # per-PC model lists from each PC's own Ollama (heartbeat nodes)
    import fleet_site_pcactivity
    fleet_site_pcactivity.start(site)  # per-PC loaded models (/api/ps) and running jobs (heartbeat nodes)
    fleet_site.serve_lan(site, int(cfg.get("FLEET_SITE_PORT", "8097")))
    fleet_site.serve_relay_gate(site, int(cfg.get("FLEET_RELAY_GATE_PORT", "8096")))
    api = fleet_siteapi.Api(site, fleet_gizmo.Creds(), (cfg.get("FLEET_PC_FROM", "192.168.1.101"), cfg.get("FLEET_PC_TO", "192.168.1.111")))
    fleet_siteapi.serve_api(api, int(cfg.get("FLEET_API_PORT", "8098")), cfg.get("FLEET_API_BIND") or None, fleet_siteapi.edge_from_conf(cfg))
    node = fc.load_node()
    if node.get("token") and fc.hub_url(cfg, node):
        url = fc.hub_url(cfg, node).replace("https://", "wss://").replace("http://", "ws://") + "/fleet/tunnel"
        import ssl
        tunnel = fleet_tunnel.TunnelClient(url, {"Authorization": f"Bearer {node['token']}", **fc.cf_headers(cfg)}, site.handle, site.state_frame)
        site.on_busy_change = tunnel.kick.set   # a PC turned busy / free: the hub hears it within about a second
        tunnel.start()
    api.start_discovery(600)   # TCP sweep of the PC range at start and every 10 min
    def loop():
        tick = 0
        while True:
            try:
                tick += 1
                if tick % 5 == 1:
                    api.pcs()   # reachability probe (power / needs_rerun) for the panel and the hub dashboard
                api.refresh_gizmo()   # Gizmo lock/session state: the eligibility signal (fail closed when unreadable)
                with open(os.path.join(fp.DATA_DIR, "site-status.json"), "w") as fh:
                    json.dump(site.state_frame()["nodes"], fh)
            except Exception as e:
                logging.warning("status loop: %s", e)
            time.sleep(2)
    threading.Thread(target=loop, daemon=True).start()
    while True:
        try:
            site.provision_once()
        except Exception as e:
            logging.warning("provision: %s", e)
        time.sleep(600)


def cmd_nodes(a) -> int:
    """List the site's PCs through the local API (token file is group-readable by `fleet`)."""
    tf = os.environ.get("FLEET_API_TOKEN_FILE") or os.path.join(os.path.dirname(fp.CONF_FILE), "api.token")
    try:
        tok = open(tf).read().strip()
        import urllib.request
        req = urllib.request.Request("http://127.0.0.1:8098/v1/pcs", headers={"X-Fleet-Api": tok})
        out(json.loads(urllib.request.urlopen(req, timeout=15).read()))
        return 0
    except Exception as e:
        out({"error": f"site service not reachable or token unreadable: {e}"})
        return 1


def cmd_placeholder(a) -> int:
    out({"error": f"'{a.cmd}' arrives with phase 2 (Windows GPU nodes). Phase 1 manages this controller only."})
    return 3


def _hub_state():
    try:
        import fleet_node
    except ImportError:
        sys.exit("hub commands need fleet_node.py (hub-side file, not part of the site-controller bundle)")
    return fleet_node.FleetState()


def _ttl(s: str) -> int:
    m = re.match(r"^(\d+)([smhd]?)$", s)
    if not m:
        raise SystemExit("ttl like 3600, 90m, 24h, 7d")
    return int(m.group(1)) * {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}[m.group(2)]


def cmd_hub(a) -> int:
    st = _hub_state()
    act = a.hub_cmd
    if act == "init":
        pub = st.init_keys()
        tok = st.init_admin(rotate=a.rotate)
        out({"root_pubkey": pub, "fingerprint": __import__("fleet_sign").fingerprint(pub), "state_dir": st.dir,
             "admin_token": tok or "(already exists; use --rotate to create a new one)"})
    elif act == "token":
        if a.tok_cmd == "create":
            out({"join_token": st.create_join_token(a.label, _ttl(a.ttl), a.max_uses, a.auto_approve, a.channel), "note": "shown once; hand it to the installer, never commit it"})
        elif a.tok_cmd == "list":
            out(st.list_join_tokens())
        else:
            out({"revoked": st.revoke_join_token(a.id)})
    elif act == "nodes":
        out(st.nodes())
    elif act in ("approve", "revoke"):
        out({act: st.set_status(a.name, "approved" if act == "approve" else "revoked")})
    elif act == "publish":
        m = st.publish(a.channel, a.src or os.path.dirname(os.path.abspath(__file__)))
        out({k: m[k] for k in ("channel", "version", "build", "sha256", "size")})
    elif act == "audit":
        out(st.audit_tail(a.n))
    elif act == "bootstrap":
        import shutil
        d = os.path.join(st.dir, "bootstrap")
        os.makedirs(d, exist_ok=True)
        shutil.copy(os.path.expanduser(a.zip), os.path.join(d, "site-controller.zip"))
        key = open(os.path.expanduser(a.main_key)).read().strip()
        if "PRIVATE" in key or not key.startswith(("ssh-", "ecdsa-", "sk-")):
            sys.exit("--main-key must be a PUBLIC ssh key file")
        fp.write_private(os.path.join(d, "main-key.pub"), key + "\n")
        out({"staged": d})
    elif act == "site-cmd":
        return _site_cmd(st, a)
    elif act == "dropbox-code":
        r = st.dropbox.create_code(_ttl(a.ttl), a.name, by="fleetctl")
        out({"upload_code": r["code"], "id": r["id"], "file_name": r["name"], "expires": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(r["expires"])),
             "note": "shown once, single use; only its sha256 is stored. Send with: PUT /fleet/dropbox/<name>, header X-Fleet-Upload-Code"})
    elif act == "dropbox-list":
        out({"dir": st.dropbox.dir, "files": st.dropbox.list_files(), "codes": st.dropbox.list_codes()})
    elif act == "site-cmds":
        out(st.commands(a.node, a.id, a.n))
    elif act == "config":
        if a.kv:
            vals = {}
            for kv in a.kv:
                k, v = kv.split("=", 1)
                vals[k] = json.loads(v) if v[:1] in "[{0123456789tfn" else v
            out(st.set_config(**vals))
        else:
            out(st.config())
    return 0


def _parse_scalar(v: str):
    if v.lower() in ("true", "false"):
        return v.lower() == "true"
    try:
        return int(v)
    except ValueError:
        try:
            return float(v)
        except ValueError:
            return v


def _site_cmd(st, a) -> int:
    """fleetctl hub site-cmd NODE OP [ARGS...]: queue a signed command and (by default) wait for the result."""
    op = a.op.replace("-", "_")
    toks = list(a.args)
    args: dict = {}
    if op == "set_env":
        args = {"set": {}, "unset": []}
        for t in toks:
            if "=" not in t:
                raise SystemExit("set-env takes KEY=VALUE (set) and unset=KEY1,KEY2 (remove)")
            k, v = t.split("=", 1)
            if k == "unset":
                args["unset"] += [x for x in v.split(",") if x]
            else:
                args["set"][k] = v
    elif op == "site_settings":
        args = {"values": {k: _parse_scalar(v) for k, v in (t.split("=", 1) for t in toks)}}
    elif op == "restart":
        args = {"service": toks[0] if toks else ""}
    elif op == "nfs_mount":
        args = dict(t.split("=", 1) for t in toks)
    elif op == "profile_model":   # profile-model action=add profile=3070 model=qwen3:4b [force=true]
        args = {k: _parse_scalar(v) if k == "force" else v for k, v in (t.split("=", 1) for t in toks)}
    elif toks:
        raise SystemExit(f"{op} takes no arguments")
    try:
        q = st.queue_command(a.node, op, args, _ttl(a.ttl), by="fleetctl")
    except Exception as e:
        sys.exit(f"refused: {e}")
    out({"queued": q, "note": "delivered on the site's next heartbeat (about 45 s), result via: fleetctl hub site-cmds --id " + q["id"]})
    if a.no_wait:
        return 0
    end = time.time() + a.wait
    while time.time() < end:
        time.sleep(3)
        r = st.commands(cid=q["id"])
        if r and r[0]["status"] in ("done", "failed"):
            out(r[0])
            return 0 if r[0]["status"] == "done" else 1
    print("no result yet; check later with: fleetctl hub site-cmds --id " + q["id"], file=sys.stderr)
    return 3


def cmd_remote_exec(a) -> int:
    import fleet_remote
    return fleet_remote.execute(a.id)


def cmd_gate(a) -> int:
    """SSH forced-command filter: only allowlisted fleetctl subcommands, no shell."""
    raw = os.environ.get("SSH_ORIGINAL_COMMAND", "")
    try:
        t = shlex.split(raw)
    except ValueError:
        t = []
    if t and os.path.basename(t[0]) == "fleetctl":
        t = t[1:]
    allowed = RW_CMDS if a.mode == "rw" else RO_CMDS
    if not t or t[0] not in allowed:
        print(f"fleetctl gate ({a.mode}): command not allowed: {raw!r}. allowed: {sorted(allowed)}", file=sys.stderr)
        return 126
    return main(t)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="fleetctl", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    s = p.add_subparsers(dest="cmd", required=True)
    s.add_parser("version").set_defaults(fn=cmd_version)
    s.add_parser("status").set_defaults(fn=cmd_status)
    u = s.add_parser("update"); u.add_argument("--check", action="store_true"); u.add_argument("--force", action="store_true"); u.add_argument("--version")
    u.set_defaults(fn=cmd_update)
    s.add_parser("rollback").set_defaults(fn=cmd_rollback)
    s.add_parser("restart").set_defaults(fn=cmd_restart)
    rx = s.add_parser("remote-exec", help="(internal) run one verified hub command; started by the heartbeat via systemd-run"); rx.add_argument("id"); rx.set_defaults(fn=cmd_remote_exec)
    lg = s.add_parser("logs"); lg.add_argument("-n", type=int, default=100); lg.set_defaults(fn=cmd_logs)
    s.add_parser("selfcheck").set_defaults(fn=cmd_selfcheck)
    s.add_parser("run-heartbeat", help="service entry point (systemd)").set_defaults(fn=cmd_run_heartbeat)
    st = s.add_parser("site", help="site service (PC registry, router, tunnel, local API)"); sp = st.add_subparsers(dest="site_cmd", required=True)
    sp.add_parser("run"); sp.add_parser("enable"); st.set_defaults(fn=cmd_site)
    s.add_parser("nodes").set_defaults(fn=cmd_nodes)
    for n in ("deploy", "rollout", "exec"):
        pp = s.add_parser(n); pp.add_argument("rest", nargs="*"); pp.set_defaults(fn=cmd_placeholder)
    g = s.add_parser("gate"); g.add_argument("--mode", choices=("ro", "rw"), default="ro"); g.set_defaults(fn=cmd_gate)
    h = s.add_parser("hub"); hs = h.add_subparsers(dest="hub_cmd", required=True); h.set_defaults(fn=cmd_hub)
    i = hs.add_parser("init"); i.add_argument("--rotate", action="store_true")
    t = hs.add_parser("token"); ts = t.add_subparsers(dest="tok_cmd", required=True)
    tc = ts.add_parser("create"); tc.add_argument("--label", default=""); tc.add_argument("--ttl", default="24h"); tc.add_argument("--max-uses", type=int, default=1)
    tc.add_argument("--auto-approve", action="store_true"); tc.add_argument("--channel", default="site-controller")
    ts.add_parser("list"); tr = ts.add_parser("revoke"); tr.add_argument("id")
    hs.add_parser("nodes")
    for n in ("approve", "revoke"):
        hs.add_parser(n).add_argument("name")
    pb = hs.add_parser("publish"); pb.add_argument("--channel", default="site-controller"); pb.add_argument("--src")
    bs = hs.add_parser("bootstrap"); bs.add_argument("--zip", default="~/.hermes/backups/ollama-20261211/site-controller-phase1.zip"); bs.add_argument("--main-key", default="~/.ssh/id_fleet.pub")
    au = hs.add_parser("audit"); au.add_argument("-n", type=int, default=50)
    cf = hs.add_parser("config"); cf.add_argument("kv", nargs="*")
    sc = hs.add_parser("site-cmd", help="signed remote operation on a site controller (see fleet_remote.py)")
    sc.add_argument("node"); sc.add_argument("op"); sc.add_argument("args", nargs="*")
    sc.add_argument("--ttl", default="10m"); sc.add_argument("--wait", type=int, default=120, help="seconds to wait for the result"); sc.add_argument("--no-wait", action="store_true")
    dc = hs.add_parser("dropbox-code", help="print a fresh one-time upload code for PUT /fleet/dropbox/<name>"); dc.add_argument("--ttl", default="24h"); dc.add_argument("--name", default="", help="accept only this file name")
    hs.add_parser("dropbox-list", help="files received in fleet-state/dropbox (size, sha256) and the state of the codes")
    sl = hs.add_parser("site-cmds", help="list queued/finished site commands and their results"); sl.add_argument("--node"); sl.add_argument("--id"); sl.add_argument("-n", type=int, default=20)
    return p


def main(argv=None) -> int:
    a = build_parser().parse_args(argv)
    return a.fn(a)


if __name__ == "__main__":
    sys.exit(main())
