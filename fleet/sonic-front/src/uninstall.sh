#!/usr/bin/env bash
# uninstall.sh - stop and remove the user unit. Leaves this folder in place (delete it by hand if wanted).
set -euo pipefail
U=hazem-ollama-front.service
systemctl --user disable --now "$U" 2>/dev/null || true
rm -f "$HOME/.config/systemd/user/$U"
systemctl --user daemon-reload
echo "uninstall: unit removed; folder $(cd "$(dirname "$0")" && pwd) left as-is"
