# Fleet accuracy checkpoint — 2026-12-13

Branch `medianet/fleet-accuracy-20261213` starts at repair checkpoint `0753a39`.
At fetch, the baseline was 9 commits ahead and 58 behind origin/main. No merge,
rebase, deployment or infrastructure change was performed. This is a partial
repair checkpoint, not all-fleet acceptance.

## Inventory and deployment

Live Raider `/gpu/devices` still reports 17 models for eleven PCs and null
`last_seen.inventory`. The inventory fix is NOT deployed end to end.
Direct management audits found PC1–PC10 each actually return 17 models from their
own Ollama `/api/tags`. Counts alone are not evidence of fabrication; live
freshness/provenance is still missing. PC11 management execution failed twice.

The NAS-preserving VM controller candidate passes its 26 patch tests again.
SHA256: `c07cfe53ed3495c6d156bd67139a670a2f53bbf7ef37c08b7bfc57d4082f27`.
Corrected agent SHA256:
`197aa9bb3b581dab08fd2e28cf5ac55bd56b4f783490aa5dd9b1b40382918034`.
PC1 has that agent; PC2–PC10 still have the old agent. PC11 is unverified.
Do not overwrite the root-owned controller wholesale with repository files:
preserve its NAS-specific behavior and enrolled identities.

Deployment blockers: fresh-session Raider SSH authentication fails; the VM
controller is root-owned and `sudo -n` is unavailable. An authenticated Raider
terminal/key and administrator-controlled VM service update are needed.
Deploy the NAS-preserving controller, shared agent asset, worker updates, Raider
inventory adapter and dashboard guard together, retaining backups and validating
one worker first. Require exact own-Ollama names/digests and populated inventory
receipt timestamps across multiple heartbeat cycles before completing rollout.

## Fresh pinned inference evidence

Requests went through Raider `/gpu/test`, model `gemma3:1b`, manual selection,
45-second requested deadline, and no device fallback.

| PC | Result | Latency |
| --- | --- | --- |
| 1 | Pass, worker-reported identity | 3.316 s |
| 2 | Pass, worker-reported identity | 3.223 s |
| 3 | RemoteDisconnected, no fallback | 1.193 s |
| 4 | RemoteDisconnected, no fallback | 2.055 s |
| 5 | Skipped: NVIDIA reports no devices | — |
| 6 | Pass, worker-reported identity | 10.413 s |
| 7 | Pass, worker-reported identity | 4.110 s |
| 8 | Pass, worker-reported identity | 35.398 s |
| 9 | Pass, worker-reported identity | 9.605 s |
| 10 | Pass, worker-reported identity | 10.525 s |
| 11 | RemoteDisconnected, no fallback | 2.156 s |

PC1–PC10 have `OLLAMA_MODELS=Z:\ollama`, Z mapped to Unraid, readable gemma3
manifests, 17 manifests and 62 blobs. These are configuration/readability checks,
not proof of the running process environment or a cold NAS load. Returned inference
digests are null. NAS inference acceptance remains incomplete. Startup scripts
can still fall back to local storage. PC5 `nvidia-smi` reports no devices.

## Ten Tests-page samples

Executed through Chrome's Tests page, not Test All:

| Device/model | Task | Observed result |
| --- | --- | --- |
| Raider/gemma3:1b | Ping | OK, 1.750 s |
| Sonic/gemma3:1b | Ping | OK, 4.131 s |
| Vulcan g0/gemma3:1b | English question | Response, 12.880 s; imprecise explanation |
| Vulcan g1/gemma3:1b | Arabic | 120-second timeout |
| Vulcan g1/gemma3:1b | One minimal ping retry | 120-second timeout |
| Raider/GLM 4.7 Flash | Translation | Dashboard pass, EMPTY visible response, 9.221 s |
| Raider/GLM 4.7 Flash | Greeting | Dashboard pass, EMPTY visible response, 8.710 s |
| Raider/gemma3:1b | Math | Correct 401 initially, then confused/truncated explanation, 1.960 s |
| Sonic/gemma3:1b | Arabic translation | Correct “صباح الخير.”, 2.069 s |
| Vulcan g0/gemma3:1b | Greeting | Useful greeting, 0.139 s |

Server results attest registered endpoints, not physical GPUs. Vulcan g1 was busy
with other work and later showed an open circuit; no unrelated work was interrupted.
Its historical pass does not supersede these fresh failures.

A separate Vulcan g0 `nomic-embed-text` probe through Raider returned vector length
zero and failed. Per-PC pinned embedding transport is not implemented; the existing
validator alone does not establish integration. Embedding acceptance remains open,
including Raider and Vulcan g1. Sonic exposes no embedding model in the inspected
inventory. Empty GLM output must not be called task success.

## Storage and reboot

Unraid remains primary. VM root is about 20 GB with 1.7 GB free; `/mnt/ai-models`
is an NFS mount of Unraid, not independent storage. The tree occupies about 38 GiB.

Provisioning request, NOT executed: one dedicated **100 GiB virtual data disk**
backed by storage independent of Unraid and its failure domain, with at least
80 GiB usable after formatting. This accommodates two current 38 GiB copies during
replacement plus headroom. Increase capacity as the model catalog grows. Use a
persistent filesystem mount and explicit read-only serving path after copy and
checksum verification. This sizing covers the current snapshot, not future growth.
No resize or disk attachment was performed.

`/etc/fstab` contains the NFS mount with `_netdev,nofail,hard,timeo=600`. That is
configuration evidence only. No reboot was attempted without privileged recovery
access. VM and Windows remount-after-reboot verification remains pending.

## Code, checks and evidence

The P2 stale-menu action guard already exists in inherited commit `40c7760`, but is
absent from live HTML. Added an executable regression test of the real dashboard
JavaScript: five invalid/stale cases send zero requests; fresh PC and server
selections each send one. It passes.

Local checks this session: 208 passed, 1 skipped across inventory, embedding,
diagnostic, transport, review and tunnel tests; 20 warnings in the latter suite.
The remote NAS-preserving patch suite separately passed 26 tests. These checks do
not prove deployment or resolve live failures.

Ignored local raw evidence: `.scratchpad/accuracy-evidence/` contains per-PC JSON,
Tests-page snapshots, final devices snapshot and embedding result. Remote logs:
existing VM swarm project `.scratchpad/accuracy-audit.log` and
`.scratchpad/storage-proof.log`. Do not publish remote environment files or secrets.
Queue-drop recovery remains unverified.


## Model inventory provenance and routing policy (2026-12-13, follow-up to 05919a4)

Every model list in the API says where it came from and when it was collected.
Nothing is copied between devices; a missing or stale list shows as such.

Home servers (Raider, Vulcan, Sonic, push-mode hosts):
- Source of the list: the host's own Ollama daemon. fleet-agent.py reads `OLLAMA_URL`,
  else `OLLAMA_UPSTREAM`, else the fleet-standard `http://127.0.0.1:11435`. It never reads
  the :11434 front, whose /api/tags is cached up to 120 s and adds synthetic openjev/strata
  entries (also dropped defensively, by digest, in the agent and on the hub).
- The agent sends `model_inventory_source/_status/_age_s/_at`; the hub converts the age into a
  hub-clock collection time (never in the future). Pull and self hosts are stamped at poll time.
- Status shown by `/gpu/devices`: verified, stale (older than SERVER_INVENTORY_MAX_AGE_S, 180 s),
  offline, unavailable, unverified, not_collected. Anything but verified shows no models, is not
  testable and is refused by the test runner with `model_inventory_<status>`.
- `pick_host` only treats a verified list younger than SERVER_INVENTORY_MAX_AGE_S as "declared".
  A stale or unverified list is handled like no list: push hosts get no model-specific traffic,
  pull hosts stay eligible as assumed pull-capable.

Medianet PCs (controller fleet_site.py), what Hermes can rely on (`model_inventory_routing`):
- verified: own-Ollama list received within 40 s. Routable, listed.
- stale_grace: heartbeat online and the last verified own-Ollama list is older than 40 s but under
  FLEET_INVENTORY_ROUTE_MAX_AGE_S (default 600 s). Still routable and listed by /api/tags with
  `inventory_status: "stale"`; `model_inventory_status` stays "stale" and dashboards show no models.
- blocked: unverified (old agent, wrong source), unavailable, offline or older than the grace window.
  Never routed, never listed. An offline PC reports `ollama_ok` null, not true.
So Hermes keeps Medianet capacity through a short controller/agent gap but loses a PC that has no
verified own-Ollama list. PCs on the old agent stay blocked until they are updated.

---

<!-- Earlier checkpoint notes from fix/restore-fleet-diagnostics (d4b7cc4), kept verbatim -->

# Fleet diagnostic repair checkpoint

This branch imports the current Raider fleet modules into the older repository baseline and includes the diagnostic transport repair and dashboard theme work. It is a development checkpoint, not an approved update for every controller or Windows PC.

## Verified behavior

- Selected Raider and both Vulcan endpoints completed a gemma3:1b inference through the main fleet.
- Sonic uses an explicitly configured plain-Ollama diagnostic transport. Manual gemma3:1b inference passed through the main fleet; nonmanual requests are refused for that transport.
- Diagnostic redirects and silent device fallback are refused. HTTP, malformed-stream and model errors have distinct results. Registered-endpoint results remain unconfirmed rather than claiming physical GPU attestation.
- The dashboard theme has desktop and phone previews in both color modes. Populated live visual verification remains pending.

## Medianet deployment is pending

The deployed cafe controller and agents lack the pinned diagnostic endpoint. All eleven PCs have reported fresh heartbeats, but no selected-PC inference from the NAS has been verified in this repair session.

Do not replace the cafe release with these files wholesale: the deployed version has NAS-specific changes that must be preserved. Before rollout, preserve existing enrolled device IDs, adopt controller-issued identity on workers, retain read-only NAS access and test one worker before the others. Never silently fall back to another PC or local model downloads.

One-hour diagnostic deadlines and automatic update-on-startup verification remain pending. A Git push alone does not activate services or update Windows agents. Keep machine credentials and deployment configuration outside this repository.
