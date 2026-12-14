#!/usr/bin/env bash
# Sonic (eslam@192.168.1.68, user units, no sudo). Run ON RAIDER from the live checkout, after the first
# home-sonic release is published:   bash fleet/autoupdate/deploy-sonic.sh [--rollback]
# 1. copies the updater (5 stdlib files) to sonic and pins raider's release public key,
# 2. installs the latest signed home-sonic release into ~/.local/share/openjev-fleet/releases + `current`,
# 3. backs up the unit files, points fleet-agent + ollama-fleet-proxy at current/ with drop-ins,
# 4. restarts them when sonic has no inflight request on the hub, checks health, undoes the drop-ins if unhealthy,
# 5. enables the user timer fleet-home-update.timer (every 6 h + jitter).
# Touches only: ~/.local/share/openjev-fleet, ~/.local/state/openjev-fleet, ~/.config/openjev-fleet,
# ~/.config/systemd/user/{fleet-agent,ollama-fleet-proxy}.service.d/50-release.conf, fleet-home-update.{service,timer}.
# Not touched: openjev-ollama, hazem-ollama-front, ollama-proxy-watchdog, Ollama, its models, fleet-agent.conf (token).
set -euo pipefail
R="$(cd "$(dirname "$0")/../.." && pwd)"
SONIC="${SONIC:-eslam@192.168.1.68}"
SSH=(ssh -o BatchMode=yes -o ConnectTimeout=8 -i "$HOME/.ssh/id_fleet" "$SONIC")
if [ "${1:-}" = "--rollback" ]; then
  "${SSH[@]}" 'set -e; U=~/.config/systemd/user
    systemctl --user disable --now fleet-home-update.timer 2>/dev/null || true
    rm -f $U/fleet-home-update.service $U/fleet-home-update.timer $U/fleet-agent.service.d/50-release.conf $U/ollama-fleet-proxy.service.d/50-release.conf
    rmdir $U/fleet-agent.service.d $U/ollama-fleet-proxy.service.d 2>/dev/null || true
    systemctl --user daemon-reload
    systemctl --user restart fleet-agent.service ollama-fleet-proxy.service
    sleep 5; systemctl --user is-active fleet-agent.service ollama-fleet-proxy.service
    echo "sonic back on ~/workspace/openjev-ollama (releases kept in ~/.local/share/openjev-fleet)"'
  exit 0
fi
PUB="$(tr -d ' \n' < "$R/fleet-state/root.pub")"   # public half only
[ ${#PUB} -eq 64 ] || { echo "no release public key in $R/fleet-state/root.pub" >&2; exit 1; }
curl -fsS -m 5 "http://127.0.0.1:11434/fleet/release/latest?channel=home-sonic" >/dev/null || { echo "no home-sonic release published yet (run fleet_autopublish.py first)" >&2; exit 1; }
( cd "$R" && tar cf - fleet_homeupdate.py fleet_update.py fleet_sign.py fleet_client.py fleet_platform.py fleet/autoupdate/fleet-home-update.timer ) |
  "${SSH[@]}" 'set -e; B=~/.local/share/openjev-fleet/bootstrap; rm -rf $B; mkdir -p $B; tar xf - -C $B'
"${SSH[@]}" PUB="$PUB" bash -s <<'REMOTE'
set -euo pipefail
A=~/.local/share/openjev-fleet; U=~/.config/systemd/user; C=~/.config/openjev-fleet
TS=$(date +%Y%m%d-%H%M%S); BK=~/.config/systemd/user/backup-openjev-$TS
mkdir -p "$C" "$BK"
umask 077
cat > "$C/home.env" <<ENV
FLEET_HUB_URL=http://192.168.1.11:11434
FLEET_ROOT_PUBKEY=$PUB
FLEET_CHANNEL=home-sonic
FLEET_HOME_MODE=release
FLEET_HOME_SYSTEMCTL=systemctl --user
FLEET_HOME_UNITS=fleet-agent.service=fleet-agent.py,user_gpu.py;ollama-fleet-proxy.service=fleet/ollama-proxy.py
FLEET_HOME_IDLE=ollama-fleet-proxy.service=http://192.168.1.11:11434/health#sonic
FLEET_HOME_HEALTH=ollama-fleet-proxy.service=http://127.0.0.1:11435/api/version;fleet-agent.service=active
ENV
umask 022
python3 $A/bootstrap/fleet_homeupdate.py --install-only
test -f $A/current/fleet-agent.py && test -f $A/current/fleet/ollama-proxy.py
cp -a $U/fleet-agent.service $U/ollama-fleet-proxy.service "$BK/"
[ -d $U/fleet-agent.service.d ] && cp -a $U/fleet-agent.service.d "$BK/" || true
[ -d $U/ollama-fleet-proxy.service.d ] && cp -a $U/ollama-fleet-proxy.service.d "$BK/" || true
mkdir -p $U/fleet-agent.service.d $U/ollama-fleet-proxy.service.d
cat > $U/fleet-agent.service.d/50-release.conf <<'UNIT'
# openjev home-update: run the signed release (~/.local/share/openjev-fleet/current); config/token stay in the old file
[Service]
WorkingDirectory=%h/.local/share/openjev-fleet/current
EnvironmentFile=%h/workspace/openjev-ollama/fleet-agent.conf
ExecStart=
ExecStart=/usr/bin/python3 %h/.local/share/openjev-fleet/current/fleet-agent.py
UNIT
cat > $U/ollama-fleet-proxy.service.d/50-release.conf <<'UNIT'
# openjev home-update: run the signed release (~/.local/share/openjev-fleet/current)
[Service]
ExecStart=
ExecStart=%h/workspace/openjev-ollama/.venv/bin/python %h/.local/share/openjev-fleet/current/fleet/ollama-proxy.py
UNIT
systemctl --user daemon-reload
if ! python3 $A/current/fleet_homeupdate.py --restart-units; then
  echo "unhealthy or busy: undoing the drop-ins" >&2
  rm -f $U/fleet-agent.service.d/50-release.conf $U/ollama-fleet-proxy.service.d/50-release.conf
  systemctl --user daemon-reload
  systemctl --user restart fleet-agent.service ollama-fleet-proxy.service
  exit 1
fi
cat > $U/fleet-home-update.service <<'UNIT'
[Unit]
Description=Fleet home-node update from raider (signed home-sonic release, idle gate, health check, rollback)
After=network-online.target

[Service]
Type=oneshot
ExecStart=/usr/bin/python3 %h/.local/share/openjev-fleet/current/fleet_homeupdate.py --jitter 1800
TimeoutStartSec=4h
UNIT
install -m 644 $A/bootstrap/fleet/autoupdate/fleet-home-update.timer $U/fleet-home-update.timer
systemctl --user daemon-reload
systemctl --user enable --now fleet-home-update.timer
python3 $A/current/fleet_homeupdate.py --status
echo "unit backups: $BK"
REMOTE
