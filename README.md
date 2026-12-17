# OpenJev-on-Ollama

Use your local [Ollama](https://ollama.com) models as an
[OpenJev](https://github.com/razorback16/openjev) "System One" decision server.

OpenJev answers small, structured questions about a piece of state — yes/no
(`noul`), pick-one (`choice`), rate-on-a-scale (`score`) — and returns calibrated
*probabilities*, not free text. Its own backends are vLLM (DiffusionGemma 26B,
needs ~24 GB+ VRAM) and Apple-silicon MLX. **There is no Ollama backend upstream.**

This project adds one. It is a small FastAPI server that speaks OpenJev's exact
wire contract (`POST /v1/systemone`, `GET /v1/models`) but answers each question
with a local Ollama model, reading the per-token `logprobs` Ollama returns on
`/api/chat` to turn "what would the model say" into a probability distribution.

Result: the official `typesafe-sdk` (and anything else that speaks the OpenJev
API) runs against your Ollama box, with no GPU upgrade and no model download.

## Why logprobs, not generated text

The contract asks for calibrated probabilities (`noul` -> a float in `[0,1]`,
`choice`/`score` -> a probability per label plus an expected score). Parsing
model prose ("I think it's probably billing") gives you none of that. Ollama's
`logprobs` on the first generated token give the answer-label mass directly, so
one forward pass per question yields a proper distribution. Verified working on
Ollama `0.12.x`+ on both `/api/chat` and `/v1/chat/completions`.

## Install

```bash
cd openjev-ollama
python3.12 -m venv .venv
.venv/bin/pip install fastapi httpx "uvicorn[standard]" typesafe-sdk
cp .env.example .env      # then edit if you want a different model/port
./run.sh                  # or: .venv/bin/python ollama_jev.py
```

Make sure Ollama is running and you have a model pulled:

```bash
ollama serve           # if not already running
ollama pull qwen2.5:7b
```

## Installed state on this machine

- Runs as a **systemd user service** (`openjev-ollama.service`, enabled, and
  lingering is on — it starts at boot and survives logouts).
- The **`jev` CLI** is installed at `~/.local/bin/jev`.
- Config lives in `~/workspace/openjev-ollama/.env`.

```bash
systemctl --user status openjev-ollama     # is it running?
systemctl --user restart openjev-ollama    # after editing .env
journalctl --user -u openjev-ollama -f     # logs
```

## The `jev` CLI (fastest way to use it)

```bash
jev health                                  # is the facade up?
jev models                                  # what the server advertises

jev ask "<text>"                            # billing? outage? tone?
jev ask "<text>" --urgency                  # + urgency score 0..4

# custom questions: any noul / choice / score block per question
jev custom "<text>" '{"refund": {"type": "noul",
  "instructions": "Does the customer want a refund?"}}'

jev chat                                    # interactive: paste context, then
                                            # ask yes/no questions about it
```

`jev ask` prints one line per question, e.g.:

```
billing: yes  (p=0.99997)
outage: no  (p=0.000003)
tone: angry  (conf 0.904493)
urgency: 3.999372 / 4  (conf 0.999372)
```

## Use it

Point the TypeSafe SDK at the facade and call it exactly as you would OpenJev:

```python
import os
os.environ["TYPESAFE_BASE_URL"] = "http://127.0.0.1:8080"
os.environ["TYPESAFE_API_KEY"] = "local-no-auth"   # SDK needs a key; facade ignores it

from typesafe_sdk import Choice, Noul, Score, TypeSafeClient

with TypeSafeClient() as client:
    r = client.system_one(
        state="I was charged twice and I'm cancelling my subscription.",
        questions={
            "billing": Noul(instructions="Is this a billing problem?"),
            "tone": Choice(instructions="Tone?", criteria={
                "calm": "...", "angry": "...", "threatening": "..."}),
            "urgency": Score(instructions="How urgent?",
                             criteria=["none", "low", "moderate", "high", "critical"]),
        },
    )
    print(r.nouls["billing"].noul)          # 1.0
    print(r.choices["tone"].choice)         # 'threatening'
    print(r.scores["urgency"].score)        # 4.0
```

`demo_sdk.py` in this repo is that exact script, runnable:

```bash
.venv/bin/python demo_sdk.py
```

Raw HTTP works too:

```bash
curl -s http://127.0.0.1:8080/v1/systemone -H 'Content-Type: application/json' -d '{
  "state": "The server is down for everyone.",
  "model": "openjev-latest",
  "questions": {"outage": {"type": "noul", "instructions": "Is this a service outage?"}}
}'
```

## Configuration (`.env`)

| Variable | Default | Meaning |
|---|---|---|
| `OLLAMA_URL` | `http://127.0.0.1:11434` | Your Ollama server |
| `JEV_OLLAMA_MODEL` | `qwen2.5:7b` | Which local model answers |
| `JEV_HOST` / `JEV_PORT` | `127.0.0.1` / `8080` | Where the facade listens |
| `JEV_OLLAMA_CONCURRENCY` | `4` | Questions answered in parallel |
| `JEV_OLLAMA_TIMEOUT` | `180` | First-token read timeout (s) |
| `JEV_OLLAMA_TOP_LOGPROBS` | `20` | Candidate tokens read per question |
| `JEV_PROXY_CONCURRENCY` | VRAM-derived (2–4) | Max concurrent proxied inferences (0 disables admission control) |
| `JEV_QUEUE_MAX_WAIT` | `20` | Max seconds a request may wait for a free proxy slot before shedding (0 = shed immediately) |
| `FLEET_HOLD_TRANSIENT` | `1` | A request whose capable hosts are only temporarily blocked (yielded to a user, busy with another model, leased, hot, cooling down) is held in the fleet-wide queue for the normal wait and served the moment one frees; `0` restores the old immediate refusal. "No GPU in the fleet can run X" is answered only when nothing could ever run it |
| `FLEET_PEER_NOCONTENT_MAX_S` | `900` | A peer front that answers a hub-forwarded request with only keepalive bytes (no response content) for this long is abandoned: slot released, failure recorded for that host/model (0 = off) |
| `JEV_BUSY_RETRY_AFTER` | Dynamic queue wait | `Retry-After` seconds advertised when shedding due to full concurrency |
| `JEV_LEASE_RETRY_AFTER` | `60` | `Retry-After` seconds advertised when GPU is reserved for a render lease |

Advertised model names (all answer via `JEV_OLLAMA_MODEL`): `openjev-latest`,
`openjev-0.1`, `jev-latest`, `jev-preview`. `jev-latest` is the SDK's default, so
a bare `TypeSafeClient()` works.

## Request Headers & Fast-Fail Recipes

### `X-Client-Max-Wait` Request Header
Clients can override or bound the maximum time they are willing to wait in the admission queue for a free proxy slot by passing the `X-Client-Max-Wait` header (in seconds).
- **Semantics**: Effective wait = `min(header value, JEV_QUEUE_MAX_WAIT)`.
- If the header is absent, invalid, or negative, the server falls back to `JEV_QUEUE_MAX_WAIT`.

### Fast-Fail Under 15 Seconds Recipe
To ensure your client fails fast if the proxy is heavily loaded or congested (e.g. failing within 15 seconds instead of waiting the default 20 seconds), pass `X-Client-Max-Wait: 15` with your request:

```bash
curl -s http://127.0.0.1:8080/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -H 'X-Client-Max-Wait: 15' \
  -d '{
    "model": "qwen2.5:7b",
    "messages": [{"role": "user", "content": "Hello"}]
  }'
```

## Run as a service

Already installed on this machine (see "Installed state" above). To do it by hand:

```bash
cp openjev-ollama.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now openjev-ollama
journalctl --user -u openjev-ollama -f
```

## Model choice

Any Ollama chat model works. Small instruction-tuned models are enough for
label picking and are fastest; larger ones are better calibrated on subtle
rubrics. On a 16 GB card this box runs `qwen2.5:7b` comfortably; `gemma3:4b` /
`llama3.2:3b` are snappier, `qwen3:14b` sharper if you have the room.

## Scope and caveats

- This is OpenJev's **System One API contract**, faithfully implemented, not
  OpenJev's DiffusionGemma/MLX models. You get the interface and calibrated
  label probabilities from a standard LLM — not the diffusion decoder's outputs.
- The facade ignores the `Authorization` header; it is meant for localhost or a
  trusted LAN. Do not expose it publicly without putting auth in front.
- Calibration quality is the underlying model's, not DiffusionGemma's; treat the
  numbers as model beliefs, and sanity-check on your own data.

### Device diagnostics: presets and batches

`GET /gpu/test/presets` lists deterministic prompts (including Arabic, JSON,
function-call selection, and a roughly 2k-token warehouse journal). Send a stable
`device` id and installed `model` to `POST /gpu/test`, with either `preset` or
`prompt`. The Tests table lists every installed device/model pair, including
offline devices. **Test all** runs different physical hosts in parallel, with one in-flight row
per host and a global cap of four. **Stop** clears every pending browser queue;
already-started requests finish and are saved. There is no routing fallback.

`POST /gpu/test/batch` accepts `model`, optional `devices`, `preset` or `presets`
(or a custom `prompt`), `manual`, `timeout_s` (5–300; default 120), and
`concurrency` (1–4; default **4**). It accepts up to 512 rows and has a five-minute
whole-batch deadline. Missing installations return `model_not_installed` without
inference. Every executed test uses the single-test event logger. TTFT is measured
from the first streamed response/thinking content; unsupported paths return null.

`actual.confirmation` distinguishes `worker-reported`, `registered-endpoint`, and
`none`. Site PCs require their enrolled worker id reported independently by the
node agent. Home fronts currently expose a hostname in `/gpu/status`, not a stable
enrolled identity: local tests may succeed via their registered endpoint, but
`actual.confirmed` stays false. Both paths reject missing or different executed
model names with `model_mismatch`. Inventory digests are separate from actual
worker digests, which stay null when not reported.

Staging skips fleet startup and binds loopback. Dashboard telemetry reads from
production have short deadlines; if production is unavailable, staging returns
HTTP 200 with `telemetry_available: false` and empty inventory rather than blocking
readiness. These are unavailable data, never synthetic telemetry.

Overview and Nodes share five-second GPU/VRAM usage bars. Missing CPU/RAM values
show “not collected”. To populate them, home `/gpu/status` reporters and PC agent
heartbeats must collect and emit `cpu_pct`, `ram_used_mb`, and `ram_total_mb`; these
fields are passed through the device inventory when supplied.


### Pass G storage and staging

Production uses `JEV_EVENT_DB` (default
`/home/hazemhagrass/workspace/openjev-ollama/events.db`). Staging uses
`FLEET_STAGING_EVENT_DB` (default `/tmp/openjev-staging-events.db`); the app refuses
its production DB path. WAL is enabled. Forward-only `schema_version` migrations
are idempotent. Originals are never pruned; the monitor's short in-memory/JSON
window is only a compatibility cache. Poll/push observations, dashboard inventory
snapshots, discoveries and test records are appended to SQLite.

Tables (JSON suffixes contain the full original nested structures):

- `schema_version`: `version`, `applied_at`.
- `test_runs`: `id`, `observed_at`, `device_id`, `gpu`, `model`, `preset`, `prompt`,
  `prompt_hash`, `actual_device`, `actual_host`, `actual_gpu`, `confirmed`,
  `confirmation`, `actual_model`, `digest`, `ttft_ms`, `latency_ms`, `tokens`,
  `prompt_tokens`, `tokens_per_s`, `answer_snippet`, `error_code`, `error_message`,
  `manual`, `batch_id`, `result_json`, `actual_digest`, `selected_controller`,
  `actual_controller`. `digest` is inventory/selection metadata; `actual_digest`
  is NULL unless the answering worker reported it.
- `inventory_snapshots`: `id`, `observed_at`, `device_id`, `states_json`,
  `gpus_json`, `models_json`, `device_json`. A device row is stored when it is the
  first of the process, its content changed (volatile keys such as util/temp/cpu/ages
  ignored, see `INVENTORY_VOLATILE_KEYS`), or `FLEET_INVENTORY_PERSIST_S` (default 300)
  passed. Never pruned unless `FLEET_INVENTORY_KEEP_S` > 0 is set (default 0).
- `health_samples`: `id`, `observed_at`, `device_id`, `gpu_index`, `util`,
  `vram_used_mb`, `vram_total_mb`, `temp_c`, `cpu_pct`, `ram_used_mb`,
  `ram_total_mb`, `states_json`.
- `telemetry_snapshots`: `id`, `observed_at`, `endpoint`, `payload_json`.
- Existing `events` remains compatible and supplies routing/request history.

`GET /gpu/test/results` reads the latest saved result for each device/model row.
Device details and histories read saved tests and health samples. CPU/RAM and GPU
temperature remain NULL where agents did not collect them; no zeros or inferred
measurements are substituted. Legacy production JSON may lack model digests,
CPU/RAM or worker identities; staging preserves those unknowns.

`FLEET_STAGING_SOURCE` defaults to `http://127.0.0.1:11434`. Staging reads only
`/gpu/nodes`, `/gpu/overview`, `/gpu/models`, `/gpu/history`, `/gpu/stats/models`,
and `/gpu/feed`, with two-second deadlines. It maps inventory through the same
`device_tests.inventory` function as production. Home inference goes only to the
registered front URL at `/gpu/diagnostic/generate`, bypassing virtual-model aliases.
Set the same secret `FLEET_DIAGNOSTIC_TOKEN` on the testing hub/staging process
and each home front; missing or invalid credentials fail closed. Only JSON
`manual: true` exempts these authenticated requests from user-activity policy.
Stop cancels queued tests; running tests retain their host locks until completion.
Inventory digests remain in `digest`; `actual.digest` is populated only from inference.
Site-PC tests return `tunnel_error` without inference.

Start staging (with the shared token already set in your shell): `FLEET_DIAGNOSTIC_TOKEN="${FLEET_DIAGNOSTIC_TOKEN:?Set the shared diagnostic token}" FLEET_STAGING=1 FLEET_STAGING_SOURCE=http://127.0.0.1:11434 FRONT_PORT=11436 .venv/bin/python ollama_front.py`.
