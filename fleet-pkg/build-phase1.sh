#!/usr/bin/env bash
# Build ~/.hermes/backups/ollama-20261211/site-controller-phase1.zip from the repo (no secrets, no state).
set -euo pipefail
REPO="$(cd "$(dirname "$0")/.." && pwd)"
OUT="${1:-$HOME/.hermes/backups/ollama-20261211/site-controller-phase1.zip}"
W="$(mktemp -d "$HOME/.cache/fleet-build.XXXXXX")"; trap 'rm -rf "$W"' EXIT
P="$W/openjev-site-controller"; mkdir -p "$P/app"
python3 - "$REPO" "$P/app" <<'PY'
import sys, json, time, shutil, os
repo, dst = sys.argv[1:3]
sys.path.insert(0, repo)
import fleet_update as fu
build = int(time.time())
for f in fu.CHANNELS["site-controller"]:
    shutil.copy(os.path.join(repo, f), dst)
ver = f"{fu.base_version(repo)}-{time.strftime('%Y%m%d%H%M%S', time.gmtime(build))}"
json.dump({"version": ver, "build": build, "channel": "site-controller"}, open(os.path.join(dst, "RELEASE.json"), "w"))
PY
cp "$REPO"/fleet-pkg/phase1/{install.sh,uninstall.sh,openjev-fleet-root,sudoers.openjev-fleet,openjev-fleet-heartbeat.service,openjev-fleet-update.service,openjev-fleet-update.timer,DEPLOY-PHASE1.md} "$P/"
chmod +x "$P"/install.sh "$P"/uninstall.sh "$P"/openjev-fleet-root
# guard: refuse to ship anything that looks like a secret
if grep -rEl '(fjt-|fnt-|fat-)[A-Za-z0-9_-]{16,}|PRIVATE KEY|hft-' "$P"; then echo "secret-looking string in package" >&2; exit 1; fi
mkdir -p "$(dirname "$OUT")"; rm -f "$OUT"
(cd "$W" && zip -qr "$OUT" openjev-site-controller)
ls -l "$OUT"; unzip -l "$OUT" | tail -n +4
