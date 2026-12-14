#!/usr/bin/env bash
# Raider (.11): install the auto-publish user timer. No sudo. Run from the live checkout after the merge:
#   bash ~/workspace/beinno/AI-Fleet-Load-Balancer/fleet/autoupdate/install-raider.sh [--rollback]
set -euo pipefail
D="$(cd "$(dirname "$0")" && pwd)"
U="$HOME/.config/systemd/user"
if [ "${1:-}" = "--rollback" ]; then
  systemctl --user disable --now fleet-autopublish.timer 2>/dev/null || true
  rm -f "$U/fleet-autopublish.service" "$U/fleet-autopublish.timer"
  systemctl --user daemon-reload; echo "auto-publish timer removed (published releases kept)"; exit 0
fi
mkdir -p "$U"
install -m 644 "$D/fleet-autopublish.service" "$D/fleet-autopublish.timer" "$U/"
systemctl --user daemon-reload
systemctl --user enable --now fleet-autopublish.timer
systemctl --user list-timers fleet-autopublish.timer --no-pager
echo "first run: systemctl --user start fleet-autopublish.service; log: ~/.local/state/openjev-fleet/autopublish.log"
