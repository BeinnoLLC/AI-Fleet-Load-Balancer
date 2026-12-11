#!/bin/sh
# Run ON .12 as root:  sudo sh ~/workspace/openjev-ollama/fleet/vulcan-split/rollback.sh
# Back to the single two-GPU ollama (:11435) + front (:11434). Then on .11 restore fleet_hosts.json (single "vulcan" entry).
set -e
systemctl disable --now ollama-front-g0.service ollama-front-g1.service ollama-g0.service ollama-g1.service || true
rm -f /etc/systemd/system/ollama-warm.service.d/zz-split.conf
systemctl unmask ollama.service ollama-openjev-front.service
P=/etc/systemd/system/.pre-split
for u in ollama.service ollama-openjev-front.service; do
  [ -f "$P/$u" ] && mv "$P/$u" /etc/systemd/system/$u
done
systemctl daemon-reload
systemctl enable --now ollama.service            # Conflicts: also guarantees the per-GPU ones are stopped
systemctl enable --now ollama-openjev-front.service
sleep 6
curl -s -m 5 127.0.0.1:11435/api/version; echo; curl -s -m 8 127.0.0.1:11434/gpu/status | head -c 200; echo
