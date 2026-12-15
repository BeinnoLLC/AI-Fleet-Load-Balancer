#!/usr/bin/env bash
# Model hub front end: download models once into the shared NAS folder, then copy them to hosts over the network (no NFS mounts on hosts).
#   model-hub.sh seed --from-store PATH [--dry-run] [model...]   local Ollama store -> hub
#   model-hub.sh pull MODEL...                                   internet -> staging -> hub   (hf.co/unsloth/...:TAG works)
#   model-hub.sh sync HOST [--dry-run] [model...]                hub -> HOST's OLLAMA_MODELS (blobs first, manifests last, sha256 checked)
#   model-hub.sh status [HOST]
# Configuration: FLEET_MODEL_HUB, FLEET_MODEL_STORES, FLEET_HOST_VRAM_GB (see fleet.env and fleet/model_hub.py).
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
# shellcheck disable=SC1091
set -a
[ -f "$HERE/fleet.env" ] && . "$HERE/fleet.env"
set +a
exec python3 "$HERE/model_hub.py" "$@"
