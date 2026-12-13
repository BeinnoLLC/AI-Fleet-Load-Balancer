#!/usr/bin/env bash
# run.sh - start the OpenJev v2 front (fair-priority-queue-v2) from this folder only.
set -euo pipefail
D="$(cd "$(dirname "$0")" && pwd)"
# front.env supplies defaults; anything already set in the environment wins.
while IFS='=' read -r k v; do
  case "$k" in ''|\#*) continue;; esac
  [ -z "${!k+x}" ] && export "$k=$v"
done < "$D/front.env"
export FLEET_HOSTS_FILE="${FLEET_HOSTS_FILE:-$D/app/fleet_hosts.json}"
export JEV_EVENT_DB="${JEV_EVENT_DB:-$D/events.db}"
export PYTHONPATH="$D/lib${PYTHONPATH:+:$PYTHONPATH}"
cd "$D/app"
PY="$D/venv/bin/python"; [ -x "$PY" ] || PY="$(command -v python3)"
exec nice -n 10 "$PY" "$D/app/ollama_front.py"
