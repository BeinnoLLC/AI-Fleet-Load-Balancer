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
#
# A warm-up never competes with real traffic (2026-12-16: every run sat 15 min in Ollama's queue asking GPU1
# for a 22 GB model while a busy 17 GB model held the card). Per model:
#   already resident                          -> skip ("already warm")
#   another model resident and (the GPU is busy, or too little VRAM is free for this one) -> skip
# Skips always exit 0; the unit never fails. Knobs: WARM_FRONT, WARM_TIMEOUT (default 120 s),
# WARM_GPU_INDEX (the front's GPU for the nvidia-smi free-VRAM check; with one GPU it is found by itself,
# with several and no index the VRAM check is skipped), WARM_BUSY_UTIL (GPU utilisation % that counts as busy, 25).
FRONT="${WARM_FRONT:-http://127.0.0.1:11434}"
TIMEOUT="${WARM_TIMEOUT:-120}"
BUSY_UTIL="${WARM_BUSY_UTIL:-25}"
status=$(curl -s --max-time 5 "$FRONT/gpu/status")
# a host with user activity never loads models for new work
if printf '%s' "$status" | grep -q '"yielded": *true'; then
  echo "$(date '+%F %T') host yielded to its user: warm skipped"; exit 0
fi
# A sibling front may have found user activity on a GPU where this backend can
# place a runner (including a Vulkan placement outside CUDA_VISIBLE_DEVICES).
for port in ${FLEET_LOCAL_FRONTS:-11434 11444 11445}; do
  case "$port" in ''|*[!0-9]*) continue;; esac
  local_status=$(curl -s --max-time 2 "http://127.0.0.1:$port/gpu/status")
  if printf '%s' "$local_status" | grep -q '"yielded": *true'; then
    echo "$(date '+%F %T') local front :$port yielded to its user: warm skipped"; exit 0
  fi
done

# canonical "name:tag" (an untagged name means :latest)
canon() { case "$1" in *:*) printf '%s' "$1";; *) printf '%s:latest' "$1";; esac; }

# a plain non-negative integer (at most 12 digits); '' and anything else is not a number
is_num() { case "$1" in ''|*[!0-9]*) return 1;; esac; [ "${#1}" -le 12 ]; }

# the front reports itself busy: in-flight work, an explicit busy flag, or a GPU already hard at work
front_busy() {
  printf '%s' "$status" | grep -Eq '"(inflight|in_flight|inflight_requests)": *[1-9]' && return 0
  printf '%s' "$status" | grep -Eq '"busy": *true' && return 0
  printf '%s' "$status" | grep -o '"utilization_pct": *[0-9.]*' | sed 's/.*: *//' \
    | awk -v t="$BUSY_UTIL" '$1+0 >= t {f=1} END {exit !f}' && return 0
  return 1
}

# free VRAM (MB) of the front's GPU, empty when it cannot be told
free_mb() {
  command -v nvidia-smi >/dev/null 2>&1 || return 0
  local out
  if [ -n "$WARM_GPU_INDEX" ]; then
    out=$(nvidia-smi -i "$WARM_GPU_INDEX" --query-gpu=memory.free --format=csv,noheader,nounits 2>/dev/null)
  else
    out=$(nvidia-smi --query-gpu=memory.free --format=csv,noheader,nounits 2>/dev/null)
    [ "$(printf '%s\n' "$out" | grep -c '[0-9]')" -eq 1 ] || out=""
  fi
  printf '%s\n' "$out" | grep -Eo '^[[:space:]]*[0-9]+' | head -1 | tr -d ' '
}

# size in bytes of a model from the front's /api/tags, empty when unknown
model_bytes() {
  curl -s --max-time 5 "$FRONT/api/tags" | sed 's/": */":/g' | grep -o '"name":"[^"]*"\|"size":[0-9]*' \
    | awk -v want="$1" -F: '/^"name"/ {n=$0; sub(/^"name":"/, "", n); sub(/"$/, "", n); cur=(n==want)} cur && /^"size"/ {print $2; exit}'
}

for m in "$@"; do
  # only plain model names ever reach the request body or a regex; the rejected name is never echoed
  case "$m" in
    ''|*[!A-Za-z0-9._:/@-]*) echo "$(date '+%F %T') warm: skipped: invalid model name"; continue;;
  esac
  want=$(canon "$m")
  ps=$(curl -s --max-time 5 "$FRONT/api/ps")
  resident=$(printf '%s' "$ps" | sed 's/": */":/g' | grep -o '"name":"[^"]*"' | sed 's/^"name":"//; s/"$//')
  # an exact match, or the pinned-context variant of it (glm-4.7-flash:latest-ctx64k)
  if printf '%s\n' "$resident" | grep -Fxq "$want" || printf '%s\n' "$resident" | grep -q "^$(printf '%s' "$want" | sed 's/[][\.*^$/]/\\&/g')-ctx"; then
    echo "$(date '+%F %T') warm $m: already warm (resident)"; continue
  fi
  other=$(printf '%s\n' "$resident" | grep -v '^$' | head -1)
  if [ -n "$other" ]; then
    why=""
    if front_busy; then
      why="GPU busy"
    else
      bytes=$(model_bytes "$want"); free=$(free_mb)
      if is_num "$bytes" && is_num "$free"; then
        # needs size x 1.15 + 1 GB free next to what is loaded
        need=$(awk -v b="$bytes" 'BEGIN {printf "%d", b / 1048576 * 1.15 + 1024}' 2>/dev/null)
        if is_num "$need" && [ "$free" -lt "$need" ]; then why="${free} MB free < ${need} MB needed"; fi
      fi
    fi
    if [ -n "$why" ]; then
      echo "$(date '+%F %T') warm $m: busy with $other: warm skipped ($why)"; continue
    fi
  fi
  t0=$(date +%s)
  body=$(printf '{"model":"%s","max_tokens":1,"stream":false,"messages":[{"role":"user","content":"ok"}]}' "$m")
  code=$(curl -s -o /dev/null -w '%{http_code}' --max-time "$TIMEOUT" \
    -H 'X-Fleet-Hop: 1' -H 'X-Fleet-Priority: background' -H 'Content-Type: application/json' \
    "$FRONT/v1/chat/completions" -d "$body")
  echo "$(date '+%F %T') warm $m -> HTTP $code in $(( $(date +%s) - t0 ))s"
done
exit 0
