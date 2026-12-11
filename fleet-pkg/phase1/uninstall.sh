#!/usr/bin/env bash
# Remove the OpenJev site controller. Leaves Tailscale and the OS alone. --purge also deletes data, config and the fleet user.
set -euo pipefail
[ "$(id -u)" = 0 ] || { echo "run as root" >&2; exit 1; }
systemctl disable --now openjev-fleet-update.timer openjev-fleet-heartbeat.service 2>/dev/null || true
rm -f /etc/systemd/system/openjev-fleet-{heartbeat,update}.service /etc/systemd/system/openjev-fleet-update.timer
rm -f /etc/sudoers.d/openjev-fleet /usr/local/sbin/openjev-fleet-root /usr/local/bin/fleetctl
systemctl daemon-reload
if [ "${1:-}" = --purge ]; then
  rm -rf /opt/openjev-fleet /var/lib/openjev-fleet /etc/openjev
  id fleet >/dev/null 2>&1 && userdel -r fleet || true
  echo "purged"
else echo "removed services and sudo rights; kept /opt/openjev-fleet, /var/lib/openjev-fleet, /etc/openjev and user 'fleet' (use --purge)"; fi
