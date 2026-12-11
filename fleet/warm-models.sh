#!/bin/bash
# warm-models.sh <model>... — preload models into THIS host's Ollama through THIS host's front
# (same request shape Hermes uses, so the pinned-ctx variant is the one that stays resident).
# X-Fleet-Hop pins the request to the local backend (no re-routing). Safe to run repeatedly.
FRONT="${WARM_FRONT:-http://127.0.0.1:11434}"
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
