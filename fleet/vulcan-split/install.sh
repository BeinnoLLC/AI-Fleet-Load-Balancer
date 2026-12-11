#!/bin/sh
# Run ON .12 as root:  sudo sh ~/workspace/openjev-ollama/fleet/vulcan-split/install.sh
# Replaces the single two-GPU ollama (:11435) + front (:11434) by two per-GPU instances.
# Models stay on disk; loaded models are dropped (KEEP_ALIVE=-1 reloads on first request).
set -e
D=/home/hazemhagrass/workspace/openjev-ollama/fleet/vulcan-split
mkdir -p /home/hazemhagrass/.cache/openjev && chown hazemhagrass: /home/hazemhagrass/.cache/openjev
for u in ollama-g0 ollama-g1 ollama-front-g0 ollama-front-g1; do install -m 644 "$D/$u.service" /etc/systemd/system/$u.service; done
systemctl daemon-reload
# anything that Wants/Requires the old units would start them again and Conflicts= would stop the split (ollama-warm did)
mkdir -p /etc/systemd/system/ollama-warm.service.d
install -m 644 "$D/ollama-warm-split.conf" /etc/systemd/system/ollama-warm.service.d/zz-split.conf
systemctl daemon-reload
systemctl stop ollama-openjev-front.service ollama.service || true
systemctl disable ollama-openjev-front.service ollama.service || true
# `mask` refuses while a real unit file sits in /etc/systemd/system: park the originals (rollback.sh restores them)
P=/etc/systemd/system/.pre-split
mkdir -p "$P"
for u in ollama-openjev-front.service ollama.service; do
  f=/etc/systemd/system/$u
  if [ -f "$f" ] && [ ! -L "$f" ]; then mv "$f" "$P/$u"; fi
done
systemctl daemon-reload
systemctl mask ollama-openjev-front.service ollama.service
for u in ollama.service ollama-openjev-front.service; do
  echo "reverse deps of $u:"; systemctl list-dependencies --reverse --plain "$u" | sed 1d
  grep -ls "$u" /etc/systemd/system/*.service /etc/systemd/system/*.timer /etc/systemd/system/*/*.conf 2>/dev/null | grep -v "ollama-g[01]\|ollama-front-g[01]\|zz-split" || true
done
systemctl enable --now ollama-g1.service     # Conflicts=ollama.service: stops the old two-GPU ollama
systemctl enable --now ollama-g0.service
systemctl enable --now ollama-front-g1.service ollama-front-g0.service
sleep 8
for p in 11436 11437; do curl -s -m 5 127.0.0.1:$p/api/version; echo; done
for p in 11444 11445; do curl -s -m 8 127.0.0.1:$p/gpu/status | head -c 300; echo; done
echo "now on .11: cp $D/fleet_hosts.split.example.json -> fleet_hosts.json (keep the sonic token) - hot-reloaded"
