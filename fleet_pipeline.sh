#!/usr/bin/env bash
# Fleet pipeline — replaces the manual ssh/scp/cp/install/verify chain.
# Usage:
#   ./fleet_pipeline.sh deploy            # push ollama_front.py gpu_monitor.py event_log.py to .11+.12, install, verify, mirror
#   ./fleet_pipeline.sh verify            # md5 + service status + live endpoints on both hosts
#   ./fleet_pipeline.sh pull MODEL        # pull MODEL on hermes (requires .12 mounted rw)
#   ./fleet_pipeline.sh burst REQ.json N  # fire N parallel requests against the hub and tally upstreams
set -euo pipefail
cd "$(dirname "$0")"
KEY=~/.ssh/id_fleet
SSH=(ssh -o IdentitiesOnly=yes -i "$KEY" hazemhagrass@192.168.1)
FILES=(ollama_front.py gpu_monitor.py event_log.py)
HUB=http://192.168.1.11:11434
MIRROR=~/workspace/beinno/ollama-fleet

syntax() { python3 -c "import ast; ast.parse(open('ollama_front.py').read()); ast.parse(open('gpu_monitor.py').read()); print('SYNTAX_OK')"; }

deploy() {
  syntax
  for F in "${FILES[@]}"; do
    for N in 11 12; do
      scp -o IdentitiesOnly=yes -i "$KEY" "$F" "hazemhagrass@192.168.1.$N:/tmp/fleet-deploy/" >/dev/null
    done
  done
  for N in 11 12; do
    "${SSH[@]}.$N" 'set -e; cp /tmp/fleet-deploy/*.py /home/hazemhagrass/workspace/openjev-ollama/; cd /home/hazemhagrass/workspace/openjev-ollama; md5sum ollama_front.py gpu_monitor.py | cut -c1-8; sudo -n /usr/local/sbin/ollama-front-install; systemctl is-active ollama-openjev-front'
  done
  cp "${FILES[@]}" "$MIRROR/"
  echo MIRROR_OK
}

verify() {
  for N in 11 12; do
    echo "== 192.168.1.$N"
    "${SSH[@]}.$N" 'cd /home/hazemhagrass/workspace/openjev-ollama && md5sum ollama_front.py gpu_monitor.py | cut -c1-8 && systemctl is-active ollama-openjev-front'
  done
  echo "models=$(curl -s -m 6 $HUB/gpu/fleet | python3 -c 'import json,sys; d=json.load(sys.stdin); print([h.get("name") for h in (d.get("hosts") if isinstance(d,dict) else d)])')"
}

pull() {
  M=${1:?model name}
  MODEL="${M#http://}"   # allow shim URLs like http://192.168.1.11:9911/library/...
  echo "pulling $MODEL on hermes (.12)..."
  curl -s -m 600 -X POST http://192.168.1.12:11434/api/pull \
    -H 'Content-Type: application/json' \
    -d "{\"name\": \"$MODEL\", \"stream\": false}" | head -c 300 || true
  echo
  curl -s -m 8 http://192.168.1.12:11434/api/tags | python3 -c "
import json,sys
d=json.load(sys.stdin)
names=[m['name'] for m in d.get('models',[])]
print('declared:', 'YES' if any('$M' in n or '$MODEL' in n for n in names) else 'NO', '| total', len(names))"
}

burst() {
  REQ=${1:?request json} N=${2:-12}
  which jq >/dev/null || { echo 'jq required'; exit 1; }
  MODEL=$(jq -r .model "$REQ")
  echo "bursting $N x $MODEL"
  seq 1 "$N" | xargs -P "$N" -I{} curl -s -m 90 -o /dev/null -w "%{http_code} %{time_total}s\n" \
    -X POST $HUB/api/generate -H 'Content-Type: application/json' --data-binary @"$REQ"
  echo '=== upstream residency after burst ==='
  for IP in 11 12; do
    echo "== .$IP ps:"
    curl -s -m 6 "http://192.168.1.$IP:11435/api/ps" 2>/dev/null | jq -r '(.models//[])[] | "\(.name) -> \(.expires_at)"' 2>/dev/null || echo '(front :11434 host, try /11435 or /api/ps)'
    curl -s -m 6 "http://192.168.1.$IP:11434/api/ps" 2>/dev/null | jq -r '(.models//[])[] | "\(.name) -> \(.expires_at)"' 2>/dev/null || true
  done
}

case "${1:-}" in
  deploy) deploy ;;
  verify) verify ;;
  pull)   pull "${2:-}" ;;
  burst)  burst "${2:-}" "${3:-12}" ;;
  *) echo "usage: $0 {deploy|verify|pull MODEL|burst REQ.json [N]}"; exit 1 ;;
esac
