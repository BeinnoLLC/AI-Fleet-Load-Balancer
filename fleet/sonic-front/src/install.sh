#!/usr/bin/env bash
# install.sh - install the v2 front as a USER service; port/upstream come from front.env (Sonic: :11436 -> 127.0.0.1:11434).
# No sudo. Touches nothing outside this folder except one file:
#   ~/.config/systemd/user/hazem-ollama-front.service
# Usage: ./install.sh [--no-unit]   (--no-unit: deps only, for testing)
set -euo pipefail
D="$(cd "$(dirname "$0")" && pwd)"; UNIT_NAME=hazem-ollama-front.service
NO_UNIT=0; [ "${1:-}" = "--no-unit" ] && NO_UNIT=1
PORT=$(sed -n "s/^JEV_PORT=//p" "$D/front.env"); UP=$(sed -n "s/^OLLAMA_UPSTREAM=//p" "$D/front.env")
command -v python3 >/dev/null || { echo "install: python3 not found"; exit 1; }
PYV=$(python3 -c 'import sys;print("%d.%d"%sys.version_info[:2])'); echo "install: python $PYV in $D"
if [ "$NO_UNIT" = 0 ]; then
  curl -s -m3 -o /dev/null "$UP/api/tags" || echo "install: WARNING Ollama not answering on $UP"
  if ss -ltn 2>/dev/null | grep -q ":$PORT " && ! systemctl --user -q is-active "$UNIT_NAME"; then
    echo "install: :$PORT already used by something else - refusing"; exit 3; fi
fi
deps_ok() { PYTHONPATH="$D/lib" "${1:-python3}" -c 'import fastapi, uvicorn, httpx' 2>/dev/null; }
if ! deps_ok "$D/venv/bin/python" && ! deps_ok python3; then
  FL=(--no-index --find-links "$D/wheels"); [ -d "$D/wheels" ] || FL=()
  if python3 -m venv "$D/venv" 2>/dev/null && "$D/venv/bin/python" -m pip -q install "${FL[@]}" -r "$D/requirements.txt" 2>/dev/null; then
    echo "install: deps in $D/venv"
  else
    rm -rf "$D/venv.failed" 2>/dev/null; [ -d "$D/venv" ] && mv "$D/venv" "$D/venv.failed"
    PIPW=$(ls "$D"/wheels/pip-*.whl 2>/dev/null | head -1)
    if [ -n "$PIPW" ]; then python3 "$PIPW/pip" -q install "${FL[@]}" --target "$D/lib" -r "$D/requirements.txt"
    else python3 -m pip -q install --target "$D/lib" -r "$D/requirements.txt"; fi
    echo "install: deps in $D/lib"
  fi
fi
chmod +x "$D/run.sh" "$D/uninstall.sh"
[ "$NO_UNIT" = 1 ] && { echo "install: deps ready (no unit)"; exit 0; }
mkdir -p "$HOME/.config/systemd/user"
cat > "$HOME/.config/systemd/user/$UNIT_NAME" <<UNIT
[Unit]
Description=Hazem Ollama fleet front v2 (:$PORT -> $UP), user-level
After=network-online.target

[Service]
Type=simple
WorkingDirectory=$D/app
ExecStart=$D/run.sh
Restart=always
RestartSec=3
Nice=10
IOSchedulingClass=idle
MemoryMax=600M

[Install]
WantedBy=default.target
UNIT
systemctl --user daemon-reload
systemctl --user enable --now "$UNIT_NAME"
for i in $(seq 1 20); do curl -s -m2 http://127.0.0.1:$PORT/health >/dev/null && break; sleep 1; done
curl -s -m3 http://127.0.0.1:$PORT/health; echo
echo "install: done. Survives logout/reboot only if lingering is on (loginctl show-user \$USER -p Linger)."
