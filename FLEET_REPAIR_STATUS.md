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
