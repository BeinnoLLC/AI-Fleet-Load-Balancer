#!/bin/bash
# warm-models.sh <model>... — preload models into THIS host's Ollama through THIS host's front
# (same request shape Hermes uses, so the pinned-ctx variant is the one that stays resident).
# X-Fleet-Hop pins the request to the local backend (no re-routing). Safe to run repeatedly.
# Which models: the machine's "warm" list in fleet/host-models.json (edited on the dashboard Settings tab); the
# command-line arguments (what the systemd units pass) are only the fallback when the machine has no list.
# Machine = $WARM_MACHINE, else this host's IP mapped through FLEET_HOST_MACHINES (fleet/fleet.env).
FRONT="${WARM_FRONT:-http://127.0.0.1:11434}"
HERE="$(cd "$(dirname "$0")" && pwd)"
if [ -z "${WARM_MACHINE:-}" ]; then
  # shellcheck disable=SC1091
  [ -f "$HERE/fleet.env" ] && . "$HERE/fleet.env"
  for ip in $(hostname -I 2>/dev/null); do
    for e in ${FLEET_HOST_MACHINES:-}; do [ "${e%%=*}" = "$ip" ] && WARM_MACHINE="${e#*=}"; done
    [ -n "${WARM_MACHINE:-}" ] && break
  done
fi
if [ -n "${WARM_MACHINE:-}" ]; then
  mapfile -t _warm < <(python3 "$HERE/../host_models.py" warm "$WARM_MACHINE" 2>/dev/null)
  if [ "${#_warm[@]}" -gt 0 ]; then
    echo "$(date '+%F %T') warm list for $WARM_MACHINE from host-models.json: ${_warm[*]} (unit arguments ignored)"
    set -- "${_warm[@]}"
  fi
fi
# a host with user activity never loads models for new work
if curl -s --max-time 5 "$FRONT/gpu/status" | grep -q '"yielded": *true'; then
  echo "$(date '+%F %T') host yielded to its user: warm skipped"; exit 0
fi
for m in "$@"; do
  t0=$(date +%s)
  code=$(curl -s -o /dev/null -w '%{http_code}' --max-time "${WARM_TIMEOUT:-900}" \
    -H 'X-Fleet-Hop: 1' -H 'Content-Type: application/json' \
    "$FRONT/v1/chat/completions" \
    -d "{\"model\":\"$m\",\"max_tokens\":1,\"stream\":false,\"messages\":[{\"role\":\"user\",\"content\":\"ok\"}]}")
  echo "$(date '+%F %T') warm $m -> HTTP $code in $(( $(date +%s) - t0 ))s"
done
