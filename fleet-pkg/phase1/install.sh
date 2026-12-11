#!/usr/bin/env bash
# OpenJev site controller - phase 1 installer (Ubuntu/Debian, systemd). Run as root on the always-on VM.
#   sudo ./install.sh --hub URL --name NAME --main-key FILE|"ssh-ed25519 AAAA..." [options]
# Secrets are never in this zip: the join token is typed (or read from a file) at install time and
# stored in /etc/openjev/site.env (mode 600). Nothing here listens on a network port.
set -euo pipefail

HUB="https://fleet.beinno.com" NAME="" MAINKEY="" ROOTPUB="" SSH_FROM=any
JOIN_FILE="" DRY=0 TRUST_KEY=0 RECONF=0
SRC="$(cd "$(dirname "$0")" && pwd)"

usage() { sed -n '2,6p' "$0"; cat <<U
Options:
  --hub URL              main hub (default https://fleet.beinno.com, behind a Cloudflare Access service token)
  --name NAME            this controller's name on the hub (a-z 0-9 _ -), default: hostname
  --main-key FILE|STRING public SSH key of the main machine (e.g. ~/.ssh/id_fleet.pub copied here)
  --ssh-from CIDRS       only accept that key from these source networks (default: any; SSH arrives from localhost via cloudflared)
  --join-token-file F    read the join token from F instead of prompting
  --root-pubkey HEX      pin the hub's release-signing key (otherwise fetched and shown for confirmation)
  --trust-hub-key        non-interactive: accept the fetched hub key without asking
  --reconfigure          overwrite an existing /etc/openjev/site.env
  --dry-run              print what would be done, change nothing
U
}
while [ $# -gt 0 ]; do case "$1" in
  --hub) HUB="${2%/}"; shift 2;; --name) NAME="$2"; shift 2;; --main-key) MAINKEY="$2"; shift 2;;
  --ssh-from) SSH_FROM="$2"; shift 2;; --join-token-file) JOIN_FILE="$2"; shift 2;;
  --root-pubkey) ROOTPUB="$2"; shift 2;; --trust-hub-key) TRUST_KEY=1; shift;;
  --reconfigure) RECONF=1; shift;; --dry-run) DRY=1; shift;; -h|--help) usage; exit 0;;
  *) echo "unknown option $1" >&2; usage >&2; exit 2;; esac; done

say() { printf '\n== %s\n' "$*"; }
run() { if [ "$DRY" = 1 ]; then printf '[dry-run] %s\n' "$*"; else "$@"; fi; }
die() { echo "install: $*" >&2; exit 1; }

[ "$DRY" = 1 ] || [ "$(id -u)" = 0 ] || die "run as root (sudo ./install.sh ...)"
command -v systemctl >/dev/null || die "systemd required"
command -v python3 >/dev/null || die "python3 required (apt install python3)"
python3 -c 'import sys; sys.exit(sys.version_info < (3, 9))' || die "python3 >= 3.9 required"
[ -n "$MAINKEY" ] || die "--main-key is required (public key only)"
NAME="${NAME:-$(hostname | tr 'A-Z.' 'a-z-')}"
[[ "$NAME" =~ ^[a-z0-9][a-z0-9_-]{1,40}$ ]] || die "bad --name '$NAME'"
[ -d "$SRC/app" ] || die "app/ missing next to install.sh (unzip the whole package)"

# ---- main key -------------------------------------------------------------
if [ -f "$MAINKEY" ]; then KEYLINE="$(head -n1 "$MAINKEY")"; else KEYLINE="$MAINKEY"; fi
KEYLINE="$(echo "$KEYLINE" | sed 's/[[:space:]]*$//')"
case "$KEYLINE" in ssh-ed25519\ *|ssh-rsa\ *|ecdsa-sha2-*\ *|sk-ssh-ed25519@openssh.com\ *) ;; *) die "--main-key does not look like a PUBLIC ssh key";; esac
case "$KEYLINE" in *PRIVATE*) die "that is a private key - pass the .pub file";; esac
KEYBLOB="$(echo "$KEYLINE" | awk '{print $2}')"

# ---- Cloudflare Access service token (hidden input or env; never echoed, never in argv) ----
if [ -z "${CF_ACCESS_CLIENT_ID:-}" ] && [ -n "${CF_ENV_FILE:-}" ] && [ -r "$CF_ENV_FILE" ]; then
  while IFS='=' read -r k v; do case "$k" in CF_ACCESS_CLIENT_ID|CF_ACCESS_CLIENT_SECRET) export "$k=$v";; esac; done < "$CF_ENV_FILE"
fi
CFID="${CF_ACCESS_CLIENT_ID:-}"; CFSEC="${CF_ACCESS_CLIENT_SECRET:-}"
if [ -z "$CFID" ] && [ "$DRY" != 1 ] && [[ "$HUB" == https://* ]]; then
  read -r -s -p "Cloudflare Access client id (input hidden, empty = none): " CFID < /dev/tty; echo
  [ -z "$CFID" ] || { read -r -s -p "Cloudflare Access client secret (hidden): " CFSEC < /dev/tty; echo; }
fi
cfget() { # cfget URL  -> stdout; headers passed through curl -K on stdin so they never appear in `ps`
  if [ -n "$CFID" ]; then printf 'header = "CF-Access-Client-Id: %s"\nheader = "CF-Access-Client-Secret: %s"\n' "$CFID" "$CFSEC" | curl -fsS -m 15 -K - "$1"
  else curl -fsS -m 15 "$1"; fi
}

# ---- fleet user + ssh key ---------------------------------------------------
say "User 'fleet' and SSH key"
id fleet >/dev/null 2>&1 || run useradd --create-home --shell /bin/bash fleet
run passwd -l fleet >/dev/null 2>&1 || true
getent group systemd-journal >/dev/null && run usermod -aG systemd-journal fleet || true
if [ "$SSH_FROM" = any ]; then OPTS='restrict,pty'; else OPTS="from=\"$SSH_FROM\",restrict,pty"; fi
if [ "$DRY" = 1 ]; then echo "[dry-run] authorized_keys for fleet: $OPTS ${KEYLINE%% *} ...${KEYBLOB: -8}"; else
  install -d -m 700 -o fleet -g fleet /home/fleet/.ssh
  AK=/home/fleet/.ssh/authorized_keys; touch "$AK"; chmod 600 "$AK"; chown fleet:fleet "$AK"
  grep -vF "$KEYBLOB" "$AK" > "$AK.new" || true
  echo "$OPTS $KEYLINE" >> "$AK.new"; mv "$AK.new" "$AK"; chmod 600 "$AK"; chown fleet:fleet "$AK"
fi

# ---- application ----------------------------------------------------------
say "Application"
VER="$(python3 -c "import json;print(json.load(open('$SRC/app/RELEASE.json'))['version'])")"
run install -d -m 755 /opt/openjev-fleet/releases /var/lib/openjev-fleet /etc/openjev
chmod 755 /var/lib/openjev-fleet 2>/dev/null || true  # secrets inside are 0600 individually
if [ ! -d "/opt/openjev-fleet/releases/$VER" ]; then run cp -a "$SRC/app" "/opt/openjev-fleet/releases/$VER"; fi
run chown -R root:root /opt/openjev-fleet
run ln -sfn "releases/$VER" /opt/openjev-fleet/current.new
run mv -T /opt/openjev-fleet/current.new /opt/openjev-fleet/current
if [ "$DRY" = 1 ]; then echo "[dry-run] write /usr/local/bin/fleetctl"; else
  printf '#!/bin/sh\nexec python3 /opt/openjev-fleet/current/fleetctl.py "$@"\n' > /usr/local/bin/fleetctl; chmod 755 /usr/local/bin/fleetctl
fi
run install -m 755 -o root -g root "$SRC/openjev-fleet-root" /usr/local/sbin/openjev-fleet-root

# ---- sudoers (validated before install) -----------------------------------
say "sudoers drop-in"
if [ "$DRY" = 1 ]; then echo "[dry-run] /etc/sudoers.d/openjev-fleet:"; cat "$SRC/sudoers.openjev-fleet"; else
  visudo -cf "$SRC/sudoers.openjev-fleet" >/dev/null || die "sudoers drop-in failed validation"
  install -m 440 -o root -g root "$SRC/sudoers.openjev-fleet" /etc/sudoers.d/openjev-fleet
fi

# ---- config (secrets: mode 600) ---------------------------------------------
say "Configuration /etc/openjev/site.env"
if [ -f /etc/openjev/site.env ] && [ "$RECONF" = 0 ]; then
  echo "exists - kept (use --reconfigure to rewrite)"
else
  JT=""
  if [ -n "$JOIN_FILE" ]; then JT="$(head -n1 "$JOIN_FILE" | tr -d '[:space:]')"
  elif [ "$DRY" = 1 ]; then JT="(prompted)"
  else read -r -s -p "Join token from the hub operator (input hidden): " JT < /dev/tty; echo; fi
  [ -n "$JT" ] || die "join token required"
  if [ -z "$ROOTPUB" ] && [ "$DRY" != 1 ]; then
    J="$(cfget "$HUB/fleet/pubkey" 2>/dev/null || true)"
    ROOTPUB="$(printf '%s' "$J" | python3 -c 'import sys,json
try: print(json.load(sys.stdin)["pubkey"])
except Exception: pass')"
    FP="$(printf '%s' "$J" | python3 -c 'import sys,json
try: print(json.load(sys.stdin)["fingerprint"])
except Exception: pass')"
    [ -n "$ROOTPUB" ] || die "could not fetch the hub release key from $HUB/fleet/pubkey (is the hub reachable and the Cloudflare Access token right?). Re-run with --root-pubkey HEX"
    echo "Hub release-signing key fingerprint: $FP   (compare with 'fleetctl hub init' output on the main machine)"
    if [ "$TRUST_KEY" != 1 ]; then read -r -p "Pin this key? [y/N] " a < /dev/tty; [[ "$a" =~ ^[Yy] ]] || die "aborted - key not trusted"; fi
  fi
  if [ "$DRY" = 1 ]; then echo "[dry-run] would write site.env (mode 600): hub=$HUB name=$NAME role=site-controller"; else
    umask 077
    cat > /etc/openjev/site.env <<ENV
# OpenJev site controller - mode 600, root only. The join token is deleted automatically after the first join.
FLEET_HUB_URL=$HUB
FLEET_NODE_NAME=$NAME
FLEET_ROLE=site-controller
FLEET_HEARTBEAT_S=45
FLEET_ROOT_PUBKEY=$ROOTPUB
FLEET_JOIN_TOKEN=$JT
CF_ACCESS_CLIENT_ID=$CFID
CF_ACCESS_CLIENT_SECRET=$CFSEC
ENV
    chmod 600 /etc/openjev/site.env; chown root:root /etc/openjev/site.env
  fi
fi

# ---- systemd -----------------------------------------------------------------
say "systemd units"
for u in openjev-fleet-heartbeat.service openjev-fleet-update.service openjev-fleet-update.timer; do run install -m 644 "$SRC/$u" "/etc/systemd/system/$u"; done
run systemctl daemon-reload
run systemctl enable --now openjev-fleet-heartbeat.service openjev-fleet-update.timer

say "Done"
cat <<MSG
Controller '$NAME' installed (release $VER). Check:   fleetctl status        (as root or fleet)
Next steps:
  1. The hub shows this controller as 'pending' until approved:  fleetctl hub approve $NAME   (on the main machine; skip if the token auto-approves)
  2. Check:  fleetctl status      Logs:  fleetctl logs      Update now:  fleetctl update      Roll back:  fleetctl rollback
  3. Remote shell for the main machine comes later via cloudflared (see DEPLOY-PHASE1.md); nothing listens publicly.
MSG
