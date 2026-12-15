# Model hub (home fleet only)

The home NAS (Unraid share `AIModels`) is a store: download a model once, copy it later to Raider, Vulcan and Sonic over SSH.
No NFS mounts on the hosts. This is separate from the Medianet cafe, whose PCs mount their own NAS: the hub never touches it.

- Config: `hub.yaml` in the share (example: `hub.example.yaml`): hub store, schedule, default and per-host model paths, VRAM per card, model list.
- Nightly: `fleet/model-hub.sh run --config /mnt/user/AIModels/hub.yaml` (cron or the Unraid User Scripts plugin).
  Downloads listed models once, then per host copies missing blobs (sha256-checked, .part then rename), manifests last, never deletes,
  skips models that do not fit the host's VRAM, and defers a model that is loaded on the host right now.
- Needs PyYAML where it runs, and a dedicated SSH key (`FLEET_SSH_KEY`, default `~/.ssh/id_fleet`) authorised on the hub and the three hosts.
- Check first with `--dry-run`.

## Collections (ComfyUI models, voice models)
`collections:` in `hub.yaml` are named sets of plain files: a hub subfolder plus a destination folder per host. `run` syncs them after the
models (or alone: `fleet/model-hub.sh collections --config hub.yaml [--dry-run] [--host H] [name]`). A file is copied when missing, through a
`.model-hub-part` file with a sha256 check. Nothing is ever deleted. A file whose sha differs is left alone and reported as a conflict, unless
the collection has `overwrite: true`: then the old file is moved to `<name>.bak-<date>` first. A host without a path is skipped.

`fleet/model-hub.sh discover [--root DIR ...]` (read-only) lists likely ComfyUI (`ComfyUI/models/*`) and voice (`piper/voices`, `xtts`, `whisper`...)
folders with sizes, under DIR and its direct subfolders. `discover --host user@ip --root DIR` runs the same listing on a host over ssh (this file is
piped to its python3; nothing is written there).

## Models page on the dashboard
Models tab, "Model hub: wanted vs installed": the hub.yaml list against each host's own inventory, with fit (VRAM, or RAM offload) per host.
Needs `FLEET_HUB_CONFIG=/path/to/hub.yaml` on the front. "Install on host" only queues a request: `POST /gpu/hub/install` is off unless
`FLEET_HUB_CONTROL=1`, needs the fleet admin token (`x-fleet-admin`) from a direct private/loopback/tailnet client, logs a `hub` event, and
appends to `hub-install-requests.json` next to the events db (or `FLEET_HUB_REQUESTS_FILE`). The web request runs nothing. The runner picks the
queue up: `fleet/model-hub.sh requests --config hub.yaml --file <that json>` (cron every few minutes on the hub).
