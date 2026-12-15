# Model hub (home fleet only)

The home NAS (Unraid share `AIModels`) is a store: download a model once, copy it later to Raider, Vulcan and Sonic over SSH.
No NFS mounts on the hosts. This is separate from the Medianet cafe, whose PCs mount their own NAS: the hub never touches it.

- Config: `hub.yaml` in the share (example: `hub.example.yaml`): hub store, schedule, default and per-host model paths, VRAM per card, model list.
- Nightly: `fleet/model-hub.sh run --config /mnt/user/AIModels/hub.yaml` (cron or the Unraid User Scripts plugin).
  Downloads listed models once, then per host copies missing blobs (sha256-checked, .part then rename), manifests last, never deletes,
  skips models that do not fit the host's VRAM, and defers a model that is loaded on the host right now.
- Needs PyYAML where it runs, and a dedicated SSH key (`FLEET_SSH_KEY`, default `~/.ssh/id_fleet`) authorised on the hub and the three hosts.
- Check first with `--dry-run`.
