#!/usr/bin/env bash
# fleet-sync.sh — converge the Ollama twins to one standard, from any one host.
#   * OpenJev-on-Ollama deployed identically (repo, venv, systemd user unit, linger)
#   * canonical model set pulled on every host
#   * Ollama binary upgraded to the latest release only when JEV_UPDATE_OLLAMA=1 (default 0: no silent upgrades)
# Safe to run repeatedly; every step is idempotent. This is what the cron job calls.
#
#   bash fleet-sync.sh            # sync the fleet
#   DRY=1 bash fleet-sync.sh      # show plan, change nothing
set -uo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "$HERE/.." && pwd)"
# shellcheck disable=SC1091
[ -f "$HERE/fleet.env" ] && . "$HERE/fleet.env"
# model_hub.py and host_models.py read these from the environment: fleet.env only sets them, so export them, or the
# per-machine policy (host-models.json: disabled models, pins) silently falls back to "everything enabled" there.
export FLEET_MODEL_HUB FLEET_MODEL_STORES FLEET_HOST_MACHINES FLEET_HOST_VRAM_GB 2>/dev/null || true

FLEET_HOSTS="${FLEET_HOSTS:-}"
FLEET_USER="${FLEET_USER:-$USER}"
SSH_KEY="${FLEET_SSH_KEY:-$HOME/.ssh/id_fleet}"
UPDATE_OLLAMA="${JEV_UPDATE_OLLAMA:-0}"
# The active model list: the dashboard's state copy (<repo>/fleet-state/models.txt, git-ignored) when it exists, else
# the repo default fleet/models.txt. host_models.py decides, so the front, the hub and this script agree.
MODELS_FILE="$(python3 "$REPO/host_models.py" path models.txt 2>/dev/null)"
[ -f "$MODELS_FILE" ] || MODELS_FILE="$HERE/models.txt"
FAIL_MEMO="${FLEET_PULL_MEMO:-$HOME/.hermes/fleet-sync-failed.tsv}"
MEMO_TTL="${FLEET_PULL_MEMO_TTL:-21600}"   # 6h: a dead tag must not be retried every cycle
# Per-model download window. The cron harness kills a script at 3600s, so one pull
# must never own the whole budget: 2700s leaves room for both host bootstraps and
# still lets an 18 GB model at ~2 MB/s make several GB of resumable progress.
PULL_TIMEOUT="${FLEET_PULL_TIMEOUT:-2700}"
# Whole-run budget, kept below the cron harness cap (3600s) so the script always
# finishes on its own terms: it stops opening new pulls and reports what is left
# instead of being killed mid-download and logged as a failure.
RUN_BUDGET="${FLEET_RUN_BUDGET:-3300}"
RUN_START=$(date +%s)
DRY="${DRY:-0}"
SSH_OPTS=(-i "$SSH_KEY" -o BatchMode=yes -o StrictHostKeyChecking=accept-new
          -o ConnectTimeout=10)
REMOTE_DIR="workspace/openjev-ollama"
LOG="$HOME/.hermes/fleet-sync.log"
mkdir -p "$(dirname "$LOG")"

ts() { date '+%Y-%m-%d %H:%M:%S'; }
log() { printf '%s %s\n' "$(ts)" "$*" | tee -a "$LOG" >&2; }
[ "${1:-}" = "--quiet" ] || log "=== fleet-sync start (host $(hostname)) ==="

# Single writer only: the job now runs hourly and a run can last ~55 min, so two
# overlaps would fight over the same partial blob and halve the scarce bandwidth.
# Fixed path: TMPDIR differs between cron and an interactive shell, which would
# give the two contexts different locks and no exclusion at all.
exec 9>"$HOME/.hermes/ollama-fleet-sync.lock"
if ! flock -n 9; then
  log "another fleet-sync is already running — skipping this cycle"
  exit 0
fi

LOCAL_IPS="$(hostname -I 2>/dev/null)"
DAEMON_DOWN=""
is_local() { for ip in $LOCAL_IPS; do [ "$1" = "$ip" ] && return 0; done; return 1; }

# rsync payload: code + units + fleet scripts, never the venv or live config
# fleet-state/ holds the hub's keys and databases: never copied. Only the dashboard's policy copies inside it travel,
# so a remote host that reads this tree sees the same host-models.json / models.txt (excluded files are also safe
# from --delete on the remote side).
RSYNC_EXCL=(--include fleet-state/ --include fleet-state/host-models.json --include fleet-state/models.txt
            --exclude 'fleet-state/*'
            --exclude .venv/ --exclude .env --exclude server.log
            --exclude '*.pyc' --exclude __pycache__/ --exclude fleet/logs/)

sync_host() {
  local h="$1"
  if is_local "$h"; then
    log "[$h] local host (this machine)"
    if [ "$DRY" = "1" ]; then return 0; fi
    ( cd "$REPO" && SUDO_ASKPASS="$HOME/.hermes/askpass.sh" bash "$HERE/fleet-agent-bootstrap.sh" "$HERE" ) 2>&1 | sed "s/^/  [$h] /" | tee -a "$LOG" >&2
  else
    log "[$h] remote: rsync code -> bootstrap"
    if [ "$DRY" = "1" ]; then return 0; fi
    # A twin that sleeps, reboots or drops Wi-Fi for a minute must not fail the
    # whole run: retry a few times, and capture the real error text (the old code
    # logged only "rsync failed", which made the exit-1 untraceable).
    local try ok=0 err
    for try in 1 2 3; do
      # NB: `ssh ... | tee` would report tee's status, hiding an unreachable host.
      if err="$(ssh "${SSH_OPTS[@]}" "$FLEET_USER@$h" "mkdir -p ~/$REMOTE_DIR ~/.hermes && chmod 700 ~/.hermes" 2>&1)"; then
        ok=1; break
      fi
      log "[$h] ssh attempt $try/3 failed: $(printf '%s' "$err" | tail -1)"
      [ "$try" -lt 3 ] && sleep 20
    done
    if [ "$ok" -ne 1 ]; then log "[$h] ERROR: ssh unreachable"; return 1; fi
    ok=0
    for try in 1 2 3; do
      if err="$(rsync -az --delete "${RSYNC_EXCL[@]}" \
           -e "ssh ${SSH_OPTS[*]}" "$REPO/" "$FLEET_USER@$h:$REMOTE_DIR/" 2>&1)"; then
        ok=1; break
      fi
      log "[$h] rsync attempt $try/3 failed: $(printf '%s' "$err" | tail -2 | tr '\n' ' ')"
      [ "$try" -lt 3 ] && sleep 20
    done
    if [ "$ok" -ne 1 ]; then log "[$h] ERROR: rsync failed"; return 1; fi
    # deliver the privilege helpers so the remote bootstrap can run root steps
    # unattended (password file 600 + askpass helper), never via the transcript.
    if [ -f "$HOME/.hermes/fleet_pass" ]; then
      scp -q "${SSH_OPTS[@]}" "$HOME/.hermes/fleet_pass" "$FLEET_USER@$h:.hermes/fleet_pass" \
        && ssh "${SSH_OPTS[@]}" "$FLEET_USER@$h" "chmod 600 ~/.hermes/fleet_pass" 2>/dev/null || true
    fi
    if [ -f "$HOME/.hermes/askpass.sh" ]; then
      scp -q "${SSH_OPTS[@]}" "$HOME/.hermes/askpass.sh" "$FLEET_USER@$h:.hermes/askpass.sh" \
        && ssh "${SSH_OPTS[@]}" "$FLEET_USER@$h" "chmod 700 ~/.hermes/askpass.sh" 2>/dev/null || true
    fi
    ssh "${SSH_OPTS[@]}" "$FLEET_USER@$h" \
      "SUDO_ASKPASS=\$HOME/.hermes/askpass.sh bash ~/$REMOTE_DIR/fleet/fleet-agent-bootstrap.sh ~/$REMOTE_DIR/fleet" 2>&1 \
      | sed "s/^/  [$h] /" | tee -a "$LOG" >&2
  fi
}

_memo_skip() { # host model -> true when this pair failed inside MEMO_TTL
  local host="$1" model="$2" now ts
  [ -f "$FAIL_MEMO" ] || return 1
  now="$(date +%s)"
  ts="$(awk -F'\t' -v h="$host" -v m="$model" '$2==h && $3==m {print $1}' "$FAIL_MEMO" | tail -1)"
  [ -n "$ts" ] || return 1
  [ $(( now - ts )) -lt "$MEMO_TTL" ]
}

_memo_set() { # host model — remember a failure, keep the file bounded
  printf '%s\t%s\t%s\n' "$(date +%s)" "$1" "$2" >> "$FAIL_MEMO"
  tail -400 "$FAIL_MEMO" > "$FAIL_MEMO.tmp" && mv "$FAIL_MEMO.tmp" "$FAIL_MEMO"
}

_memo_clear() { # host model — installed, forget any past failure
  [ -f "$FAIL_MEMO" ] || return 0
  grep -qF "$1	$2" "$FAIL_MEMO" 2>/dev/null || return 0
  awk -F'\t' -v h="$1" -v m="$2" '!($2==h && $3==m)' "$FAIL_MEMO" > "$FAIL_MEMO.tmp" && mv "$FAIL_MEMO.tmp" "$FAIL_MEMO"
}

# Daemon ports to try for a host, first answering one wins. A host with one daemon uses
# :11435; Vulcan runs one per GPU (g0 :11436, g1 :11437) sharing one OLLAMA_MODELS store, so
# either port sees and fills the same models. Configure in fleet.env / the environment:
#   FLEET_DAEMON_PORTS="192.168.1.12=11436,11437"      (space-separated host=port,port entries)
daemon_ports() { # host -> space-separated candidate ports
  local h="$1" e
  for e in ${FLEET_DAEMON_PORTS:-}; do
    if [ "${e%%=*}" = "$h" ]; then printf '%s\n' "${e#*=}" | tr ',' ' '; return 0; fi
  done
  printf '11435\n'
}

converge_models() {
  local h="$1" want have line skipped=0 pull_rc DPORT
  _sh() { # run a shell snippet either locally or over ssh
    if is_local "$h"; then bash -c "$1"; else ssh "${SSH_OPTS[@]}" "$FLEET_USER@$h" "$1"; fi
  }
  # Pulls must talk to the host's OWN daemon (:11435 unless FLEET_DAEMON_PORTS says otherwise), never the :11434 balancer:
  # the balancer routes a pull to whichever twin it likes and its request timeout
  # kills long downloads, which is how big models used to restart from zero forever.
  # Each pull also gets a bounded slice so one slow model cannot eat the whole
  # cron budget; a killed pull keeps its partial blob and the next run resumes it.
  _pull() { # model slice-seconds
    if is_local "$h"; then
      OLLAMA_HOST=127.0.0.1:$DPORT timeout --signal=TERM "$2" ollama pull "$1"
    else
      ssh "${SSH_OPTS[@]}" "$FLEET_USER@$h" \
        "OLLAMA_HOST=127.0.0.1:$DPORT timeout --signal=TERM $2 ollama pull '$1'"
    fi
  }
  _partial_mb() { # best-effort downloaded size of the model's biggest blob
    _sh "du -sm /media/hazemhagrass/*/llm-models/blobs/*-partial 2>/dev/null | awk '{s+=\$1}END{print s+0}'" 2>/dev/null | tr -d '[:space:]'
  }
  _tags() { # tag list as the host itself sees it
    _sh "curl -s --max-time 10 http://127.0.0.1:$DPORT/api/tags"' | grep -oE "\"name\"[[:space:]]*:[[:space:]]*\"[^\"]+\"" | sed "s/.*\"\([^\"]*\)\"$/\1/"'
  }
  # Preflight: a daemon that is down or wedged answers nothing, which made every
  # model look "missing" — the run then burned its whole budget on pulls that hang
  # at "pulling manifest" with 0 MB, and memoized healthy tags as dead. Probe first
  # (generous timeout: NTFS-backed /api/tags is slow under load) and skip cleanly.
  # Model hub: when FLEET_MODEL_HUB is set, copy what the hub holds (blobs first, manifests last, sha256 checked, nothing deleted) before any
  # internet pull. The pull loop below stays as the fallback for models the hub does not have yet; the tag probe afterwards sees the new manifests.
  if [ -n "${FLEET_MODEL_HUB:-}" ] && [ -f "$HERE/model_hub.py" ]; then
    log "[$h] model hub: copying from $FLEET_MODEL_HUB"
    if [ "$DRY" = "1" ]; then
      python3 "$HERE/model_hub.py" sync "$h" --dry-run 2>&1 | sed 's/^/  /' | tee -a "$LOG" >&2
    else
      python3 "$HERE/model_hub.py" sync "$h" 2>&1 | sed 's/^/  /' | tee -a "$LOG" >&2 \
        || log "[$h] WARN: model hub sync reported problems; the internet pull covers what is still missing"
    fi
  fi
  have=""
  for DPORT in $(daemon_ports "$h"); do
    have="$( _sh "curl -sf --max-time 60 http://127.0.0.1:$DPORT/api/tags"' | grep -oE "\"name\"[[:space:]]*:[[:space:]]*\"[^\"]+\"" | sed "s/.*\"\([^\"]*\)\"$/\1/"' 2>/dev/null )"
    [ -n "$have" ] && break
  done
  if [ -z "$have" ]; then
    log "[$h] WARN: ollama daemon on :$(daemon_ports "$h" | tr ' ' '/') is down or not answering /api/tags — skipping model sync for this host (needs a daemon restart)"
    DAEMON_DOWN="$DAEMON_DOWN $h"
    return 0
  fi
  # Store health: a read-only model store gets no pulls this run; a >95% full one is flagged (nothing deleted).
  local store; store="$(printf '%s' "${FLEET_MODEL_STORES:-}" | tr ';' '\n' | awk -F= -v h="$h" '$1==h {sub(/^[^=]*=/, ""); print; exit}')"
  if [ -n "$store" ]; then
    local sh_out pct
    sh_out="$(_sh "df -P '$store' 2>/dev/null | awk 'NR==2 {print \$5}'; test -w '$store/blobs' && echo rw || echo ro" 2>/dev/null)"
    pct="$(printf '%s\n' "$sh_out" | head -1 | tr -dc '0-9')"
    if printf '%s\n' "$sh_out" | grep -qx ro; then
      log "[$h] WARN: model store $store is read-only — skipping model pulls for this host"
      return 0
    fi
    if [ -n "$pct" ] && [ "$pct" -gt 95 ]; then
      log "[$h] WARN: model store $store is ${pct}% full — pulls may fail; free space or disable models for this machine"
    elif [ -n "$pct" ]; then
      log "[$h] model store $store: ${pct}% used, writable"
    fi
  fi
  # Only the models host-models.json enables for THIS machine are synced. Disabling never deletes anything on disk.
  # If the helper is missing or fails, fall back to the whole catalogue (today's behaviour).
  local want_file; want_file="$(mktemp)"
  if ! FLEET_HOST_MACHINES="${FLEET_HOST_MACHINES:-}" python3 "$REPO/host_models.py" list "$h" --catalogue "$MODELS_FILE" > "$want_file" 2>/dev/null; then
    cp "$MODELS_FILE" "$want_file"
  fi
  log "[$h] host-models.json: $(grep -c . "$want_file") of $(grep -cv '^[[:space:]]*\(#\|$\)' "$MODELS_FILE") catalogue model(s) enabled for this machine"
  # Pinned models (host-models.json machines.<m>.pin) are frozen on this machine: a missing pinned model is not pulled,
  # because an internet pull fetches the newest digest, not the pinned one. Installed models are never re-pulled here.
  local pinned_file; pinned_file="$(mktemp)"
  python3 "$REPO/host_models.py" pinned "$h" 2>/dev/null | cut -f1 > "$pinned_file" || true
  while IFS= read -r line; do
    line="${line%%#*}"; line="$(printf '%s' "$line" | tr -d '[:space:]')"
    [ -z "$line" ] && continue
    if printf '%s\n' "$have" | grep -qxF "$line"; then
      _memo_clear "$h" "$line"
      continue
    fi
    if _memo_skip "$h" "$line"; then
      skipped=$((skipped + 1))
      continue
    fi
    if grep -qixF "$line" "$pinned_file" || { [ "${line##*:}" = "$line" ] && grep -qixF "$line:latest" "$pinned_file"; }; then
      log "[$h] skipping $line: pinned on this machine (a pull would fetch the newest digest, not the pinned one)"
      continue
    fi
    if [ -n "${FLEET_MODEL_HUB:-}" ] && ! python3 "$HERE/model_hub.py" fits "$h" "$line" 2>/dev/null; then
      log "[$h] skipping $line: too big for this host's VRAM (hub manifest, file*1.2+1.5 GB rule)"
      continue
    fi
    local rem slice
    rem=$(( RUN_BUDGET - ( $(date +%s) - RUN_START ) ))
    if [ "$rem" -lt 180 ]; then
      log "[$h] run budget (${RUN_BUDGET}s) spent — deferring $line and the rest to the next run"
      break
    fi
    slice=$PULL_TIMEOUT; [ "$slice" -gt "$rem" ] && slice=$rem
    log "[$h] pulling missing model: $line (window ${slice}s, $(_partial_mb)MB of partial blobs on disk)"
    [ "$DRY" = "1" ] && continue
    local _out; _out="$(mktemp)"
    # ollama redraws a progress bar with cursor escapes: split frames, strip escapes, keep only real lines
    _pull "$line" "$slice" >"$_out" 2>&1
    pull_rc=$?
    perl -pe 's/\e\[1G/\n/g; s/\e\[[0-9;?]*[A-Za-z]//g; s/\r/\n/g' <"$_out" \
      | { grep -avE '[0-9]+%|pulling manifest|^[[:space:]]*$' || true; } \
      | sed "s/^/  [$h] /" | tee -a "$LOG" >&2
    rm -f "$_out"
    if [ "$pull_rc" -eq 124 ] || [ "$pull_rc" -eq 143 ]; then
      log "[$h] pull window (${slice}s) expired for $line — partial blobs kept ($(_partial_mb)MB on disk), resuming next run"
      continue
    fi
    if [ "$pull_rc" -ne 0 ]; then
      if [ "$pull_rc" -eq 255 ]; then
        # rc=255 = ssh/connectivity (host down or mid-run outage). An outage is not a
        # dead model: memoizing it froze every pull for 6h after the host came back.
        log "[$h] WARN: pull failed for $line rc=255 (ssh/connectivity — will retry next run)"
      else
        log "[$h] WARN: pull failed for $line rc=$pull_rc (not retrying for ${MEMO_TTL}s)"
        _memo_set "$h" "$line"
      fi
    fi
  done < "$want_file"
  [ "$skipped" -gt 0 ] && log "[$h] $skipped model(s) skipped — recent pull failure (memo: $FAIL_MEMO)"
  local now_have missing_n=0
  now_have="$(_tags)"
  while IFS= read -r line; do
    line="${line%%#*}"; line="$(printf '%s' "$line" | tr -d '[:space:]')"
    [ -z "$line" ] && continue
    printf '%s\n' "$now_have" | grep -qxF "$line" || missing_n=$((missing_n + 1))
  done < "$want_file"
  log "[$h] still missing after this run: $missing_n model(s)"
  rm -f "$want_file" "$pinned_file"
  return 0
}

update_ollama() {
  local h="$1" rem
  if [ "$UPDATE_OLLAMA" != "1" ]; then
    log "[$h] ollama-update skipped: JEV_UPDATE_OLLAMA=$UPDATE_OLLAMA (upgrades are done from the dashboard Settings tab when the host is idle)"
    return 0
  fi
  # The binary download is ~1.4 GB: never start it when the run budget is spent,
  # or the harness kills the script and reports a failure.
  rem=$(( RUN_BUDGET - ( $(date +%s) - RUN_START ) ))
  if [ "$rem" -lt 600 ]; then
    log "[$h] ollama-update deferred — run budget spent (models take priority)"
    return 0
  fi
  local out
  if is_local "$h"; then
    out="$(sudo -n /usr/local/sbin/ollama-update 2>&1)"
  else
    out="$(ssh "${SSH_OPTS[@]}" "$FLEET_USER@$h" 'sudo -n /usr/local/sbin/ollama-update' 2>&1)"
  fi
  log "[$h] ollama-update: $(printf '%s' "$out" | tail -1)"
}

rc=0
SYNC_FAILED=""
for h in $FLEET_HOSTS; do
  sync_host "$h" || SYNC_FAILED="$SYNC_FAILED $h"
done
for h in $FLEET_HOSTS; do
  case " $SYNC_FAILED " in *" $h "*) log "[$h] WARN: host not synced this run — skipping model sync and ollama-update"; continue;; esac
  converge_models "$h"
done
for h in $FLEET_HOSTS; do
  case " $SYNC_FAILED$DAEMON_DOWN " in *" $h "*) continue;; esac
  update_ollama "$h"
done

# Exit status: a twin that is off/asleep/offline is a degraded fleet (already
# surfaced as ERROR/WARN lines, which the cron wrapper prints), not a failed job.
# Fail (exit 1) only when NO host could be synced, i.e. the sync itself is broken.
n_hosts=$(printf '%s\n' $FLEET_HOSTS | grep -c .)
n_failed=$(printf '%s\n' $SYNC_FAILED | grep -c .)
if [ "$n_failed" -gt 0 ]; then
  log "WARN: fleet degraded — ${n_failed}/${n_hosts} host(s) not synced:${SYNC_FAILED}"
fi
[ "$n_hosts" -gt 0 ] && [ "$n_failed" -ge "$n_hosts" ] && rc=1
[ -n "$DAEMON_DOWN" ] && log "WARN: ollama daemon not answering on:${DAEMON_DOWN}"

[ "${1:-}" = "--quiet" ] || {
  log "=== fleet-sync done (rc=$rc) — model counts ==="
  for h in $FLEET_HOSTS; do
    n=$( { is_local "$h" && curl -s --max-time 5 http://127.0.0.1:11434/api/tags; } \
         || ssh "${SSH_OPTS[@]}" "$FLEET_USER@$h" 'curl -s --max-time 5 http://127.0.0.1:11434/api/tags' 2>/dev/null )
    c=$(printf '%s' "$n" | grep -oE '"name":' | wc -l)
    log "[$h] models present: $c"
  done
}
exit $rc
