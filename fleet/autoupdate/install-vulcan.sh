#!/usr/bin/env bash
# Vulcan (.12) one-time install, run by the user with sudo ON .12 (after this file reached .12's checkout):
#   sudo bash ~/workspace/beinno/AI-Fleet-Load-Balancer/fleet/autoupdate/install-vulcan.sh ae2bde2a7bd476da
# (the argument is the fingerprint of raider's release key; the key itself is fetched from the hub and must match)
#   sudo bash .../install-vulcan.sh --rollback
# Installs:
#   /etc/sudoers.d/openjev-home-update  - hazemhagrass may run ONLY `systemctl restart ollama-front-g0.service` and
#                                          `systemctl restart ollama-front-g1.service` without a password
#   ~hazemhagrass/.config/openjev-fleet/home.env + user units fleet-home-update.{service,timer} (every 6 h + jitter)
# The updater fast-forwards ~/workspace/beinno/AI-Fleet-Load-Balancer to raider's signed main, restarts a front only
# when its GPU has no inflight/queued request, checks /health, and `git reset --keep`s back if a front is unhealthy.
# Not touched: ollama-g0/g1, the model store, the front unit files, the per-GPU split.
set -euo pipefail
USR="${SUDO_USER:-hazemhagrass}"
HOMED="$(getent passwd "$USR" | cut -d: -f6)"
UID_="$(id -u "$USR")"
SUD=/etc/sudoers.d/openjev-home-update
as_user() { runuser -u "$USR" -- env XDG_RUNTIME_DIR="/run/user/$UID_" DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$UID_/bus" "$@"; }
[ "$(id -u)" = 0 ] || { echo "run with sudo" >&2; exit 1; }
if [ "${1:-}" = "--rollback" ]; then
  as_user systemctl --user disable --now fleet-home-update.timer 2>/dev/null || true
  rm -f "$HOMED/.config/systemd/user/fleet-home-update.service" "$HOMED/.config/systemd/user/fleet-home-update.timer" "$SUD"
  as_user systemctl --user daemon-reload
  echo "home-update timer and sudoers rule removed (the checkout stays at its current commit)"; exit 0
fi
FP="${1:?usage: install-vulcan.sh <release-key fingerprint>|--rollback}"
REPO="$HOMED/workspace/beinno/AI-Fleet-Load-Balancer"
PY="$REPO/.venv/bin/python"
PUB="$(curl -fsS -m 5 http://192.168.1.11:11434/fleet/pubkey | "$PY" -c 'import json,sys;print(json.load(sys.stdin)["pubkey"])')"
GOT="$("$PY" -c 'import hashlib,sys;print(hashlib.sha256(bytes.fromhex(sys.argv[1])).hexdigest()[:16])' "$PUB")"
[ "$GOT" = "$FP" ] || { echo "release key fingerprint $GOT does not match $FP - refusing" >&2; exit 1; }
TMP="$(mktemp)"
printf '%s\n' "# openjev home-update (fleet/autoupdate/install-vulcan.sh): restart the two vulcan fronts, nothing else" \
  "$USR ALL=(root) NOPASSWD: /usr/bin/systemctl restart ollama-front-g0.service, /usr/bin/systemctl restart ollama-front-g1.service" > "$TMP"
visudo -cf "$TMP" >/dev/null
install -m 440 -o root -g root "$TMP" "$SUD"; rm -f "$TMP"
C="$HOMED/.config/openjev-fleet"; U="$HOMED/.config/systemd/user"
as_user mkdir -p "$C" "$U"
as_user tee "$C/home.env" >/dev/null <<ENV
FLEET_HUB_URL=http://192.168.1.11:11434
FLEET_ROOT_PUBKEY=$PUB
FLEET_CHANNEL=home-vulcan
FLEET_HOME_MODE=git
FLEET_GIT_DIR=$REPO
FLEET_GIT_BRANCH=main
FLEET_HOME_SYSTEMCTL=sudo -n /usr/bin/systemctl
FLEET_HOME_UNITS=ollama-front-g0.service=*.py,fleet/vulcan-split/hosts-g0.json;ollama-front-g1.service=*.py,fleet/vulcan-split/hosts-g1.json
FLEET_HOME_IDLE=ollama-front-g0.service=http://127.0.0.1:11444/health#vulcan-g0;ollama-front-g1.service=http://127.0.0.1:11445/health#vulcan-g1
FLEET_HOME_HEALTH=ollama-front-g0.service=http://127.0.0.1:11444/health;ollama-front-g1.service=http://127.0.0.1:11445/health
ENV
as_user tee "$U/fleet-home-update.service" >/dev/null <<UNIT
[Unit]
Description=Fleet home-node update from raider (signed home-vulcan release: git fast-forward, idle gate, health, rollback)
After=network-online.target

[Service]
Type=oneshot
ExecStart=$PY $REPO/fleet_homeupdate.py --jitter 1800
TimeoutStartSec=4h
UNIT
as_user install -m 644 "$REPO/fleet/autoupdate/fleet-home-update.timer" "$U/fleet-home-update.timer"
as_user systemctl --user daemon-reload
as_user systemctl --user enable --now fleet-home-update.timer
as_user sudo -n -l /usr/bin/systemctl restart ollama-front-g0.service >/dev/null && echo "sudoers rule OK"
as_user "$PY" "$REPO/fleet_homeupdate.py" --status || true
echo "installed; first check runs 5 min after boot / within 6 h. Run one now: systemctl --user start fleet-home-update.service"
