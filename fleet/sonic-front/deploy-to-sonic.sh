#!/usr/bin/env bash
# deploy-to-sonic.sh - one command from Raider: build, copy to eslam@sonic:~/hazem-ollama-front, install, verify.
set -euo pipefail
S="$(cd "$(dirname "$0")" && pwd)"; H=eslam@192.168.1.68
O=(-o BatchMode=yes -o ConnectTimeout=5 -i "$HOME/.ssh/id_fleet")
ssh "${O[@]}" "$H" true || { echo "deploy: Sonic does not accept Raider's fleet key yet - see ~/workspace/sonic-pi-bots/authorize-raider-on-sonic.txt"; exit 2; }
"$S/build.sh"
ssh "${O[@]}" "$H" 'mkdir -p ~/hazem-ollama-front && tar xzf - -C ~/hazem-ollama-front && ~/hazem-ollama-front/install.sh' < "$S/hazem-ollama-front.tgz"
sleep 2
curl -s -m5 http://192.168.1.68:11436/health; echo
curl -s -m5 -o /dev/null -w "sonic :11436 /api/tags %{http_code}\n" http://192.168.1.68:11436/api/tags
