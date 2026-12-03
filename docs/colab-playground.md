# Bounded Colab playground

This is connected development tooling. The application, persistent Qdrant,
ingestion, real pinned LiteLLM gateway, gateway Postgres and OpenObserve stay local;
one explicitly owned Colab session supplies model HTTP endpoints. Production
serving remains platform-owned. CPU/fake lifecycle evidence does not establish
GPU fit, full-corpus quality, deployment acceptance or production parity.

<a id="reference-profiles"></a>
## Reference profiles and prerequisites

| Profile | Assignment | Purpose |
| --- | --- | --- |
| `COLAB_CPU_TRANSPORT` | CPU | Tiny health servers; no inference install or model download |
| `COLAB_G4_BF16` | RTX PRO 6000 Blackwell, 96 GB | Primary two-model reference, measured commissioning required |
| `COLAB_A100_80GB_BF16` | A100, 80 GB | Separate reduced-concurrency commissioning; never an automatic fallback |
| `COLAB_G4_RERANK_8B`, `COLAB_G4_RERANK_4B` | RTX PRO 6000 Blackwell, 96 GB | Retrieval-only reranker measurement: Qwen3-Embedding-8B plus one Qwen3-Reranker, no reasoning model; synthetic dataset only |

The BF16 reference pins `Qwen/Qwen3.8-27B` at
`1d4bf0f2ff6012fd82039f2fa52739d0dd7c60c0` and
`Qwen/Qwen3-Embedding-8B` at
`1d8ad4ca9b3dd8059ad90a75d4983776a23d44af`, with native 4096-dimensional
embeddings. Reference inference uses Python 3.12, vLLM 0.28.0, Transformers
5.15.0 and CUDA 13.0. The application keeps its existing Python 3.14 environment.
The profile owns model argv; do not add guessed vLLM flags. The reasoning
model, its window, concurrency and parser are declared
[measurement inputs](#measurement-inputs). A100 40 GB is
ineligible for this pair. FP8 requires its own approved identity and evidence.
These envelopes are estimates until actual co-residency is measured.

Prepare the repository's pinned Task runner and development environment using
[the existing setup](task-runner.md). Provision the official
`google-colab-cli` 0.8.0 (`uv tool install --force google-colab-cli==0.8.0`;
the PyPI wheel sha256 is `5e623d0b34e6efa84ea81571d0cec60099e06aebe7ea345ec62f53e810da2ec1`)
and required SSH/Docker/kubectl tools explicitly. The controller refuses any
other CLI version, and a CPU receipt proved with another version cannot admit
a GPU run. CLI 0.8.0 reads its OAuth token from the OS keyring first and falls
back to `~/.config/colab-cli/token.json`; it deletes that file only after a
successful keyring write.
The maintainer completes OAuth in their own terminal before a live run; the
controller uses explicit `--auth oauth2` and does not log in automatically.
Inspect the intended account and its available CU balance privately. Do not
place credentials in Task variables, command previews or evidence for Git.

GPU runs additionally require a supplied immutable inference requirements lock
outside Git. Every dependency must have an exact version and SHA256 wheel hash;
include the complete compatible transitive set and the reference versions above.
The remote Python 3.12 interpreter must already exist. Installation uses only
binary wheels with required hashes, no dependency resolution fallback or source
build. The prepared profile records the lock digest. No usable approved lock
means no GPU commissioning. Observed GPU identity, VRAM, available RAM, disk and
driver 580 or newer must pass admission before downloading either pinned model.
The existing preflight records OS/freedesktop metadata, architecture, glibc and
kernel Python separately from an isolated, three-second probe of preinstalled
`python3.12`. GPU preflight refuses missing, failed or incompatible CPython 3.12
evidence before inference setup and retains the measured facts in private
`preflight.json`. CPU transport records interpreter availability without requiring
it. These facts do not establish wheel/import/CUDA compatibility; the inference
stage still verifies the installed environment. Collect metadata in this native
preflight/runtime path: Colab can reject a second active SSH connection.

## Reranker measurement lane

A reranker earns its serving cost only if it beats rerank-off on the production
retrieval profile. An 8B reranker cannot co-reside with the 27B, so
`COLAB_G4_RERANK_8B` and `COLAB_G4_RERANK_4B` serve the reference
`Qwen/Qwen3-Embedding-8B` (identical argv, `:8001`) and one reranker, with no
reasoning model. Choose the arm with the profile; each arm is its own session.

| Arm | Model | Revision (Hub `main`, 2026-10-22) | Port | GPU share |
| --- | --- | --- | --- | --- |
| 8B | `Qwen/Qwen3-Reranker-8B` | `77d193c791ed757ca307ee72715aa132723da912` | 8000 | 0.30 |
| 4B | `Qwen/Qwen3-Reranker-4B` | `22e683669bc0f0bd69640a1354a6d0aebcfeede5` | 8000 | 0.30 |

The reranker takes the first model slot, the forward the other profiles give to
reasoning, so the CPU transport receipt for `:8000`/`:8001` proves this
transport unchanged and `--reasoning-port` names that slot. Window 8192, 32
sequences (the `rerank_batch_size` default). Fit is an estimate, not a
measurement: on the 90 GiB admission floor the embedder's 0.24 (21.6 GiB, 14.1
GiB of weights, as in the reference) plus the reranker's 0.30 (27.0 GiB; 15.3
GiB of weights for 8B, 7.5 GiB for 4B; KV is 0.14 MiB per token) is 0.54, inside
the 0.90 the 27B reference already uses. The first session records the measured
peak.

The original Qwen3-Reranker loads in vLLM 0.28.0 only with the classifier
overrides (`--hf-overrides`: `Qwen3ForSequenceClassification`, tokens
`["no","yes"]`, `is_original_qwen3_reranker`), and vLLM applies a score template
only when `--chat-template` is passed; without it the pair is scored as bare
concatenated text. The profile therefore passes the snapshot's own pinned
`chat_template.jinja` (the model owner's reference prompt; vLLM's example
`qwen3_reranker.jinja` is the same text except it ends one newline shorter after
`</think>`). The runtime refuses weakened argv, refuses a snapshot without the
template, and its readiness check scores a relevant and an unrelated document
through `/v1/score`: both scores must be finite and the relevant one must win.
Verified from the vLLM 0.28.0 docs and sources, not yet on a GPU.

Prepare and run as in the sandbox lane with `COLAB_PROFILE=COLAB_G4_RERANK_8B`
(or `_4B`), `COLAB_DATASET=synthetic` and a CPU receipt for the same candidate;
`production` is refused (no reasoning model, no answer lane). The hold's
`sandbox.env` routes only the embed and rerank legs: `GATEWAY_REASONING=off`
makes `run_local_gateway.sh` serve no reasoning route, `/tokenize` pass-through
or LLM key, and its leg env (`gateway.env`) carries `EMBED_*` and `RERANK_*`
with per-leg keys only. Start the gateway alone, not `local:stack`, which needs
the reasoning leg, and not `probe_gateway.py`, which probes it:

```sh
. "$COLAB_STATE/sandbox.env"
sh scripts/tools/run-task.sh local:gateway:up     # terminal 2; writes $COLAB_STATE/gateway.env
```

Then, per arm, against the retained current-rules collection over the
supervised read-only Qdrant forward, with `. "$COLAB_STATE/gateway.env"` and the
frozen representation settings of that build. The real-corpus collection needs
`VENUE=rc` on these commands. Never read the frozen holdout.

```sh
# 1. Pools with cross-encoder scores, dev and section probes (one capture each).
#    RERANK_TIMEOUT_S=30 is the maximum: 50 passages of up to 3000 characters
#    through an 8B model may exceed the 5 s default. Record that separately.
VENUE=rc RERANK_ENABLED=true RERANK_TIMEOUT_S=30 RERANK_CANDIDATES=50 \
  .venv/bin/python scripts/capture_pool.py --golden evals/golden.jsonl --depth 50 --out "$OUT/pools-dev-8b.jsonl"
VENUE=rc RERANK_ENABLED=true RERANK_TIMEOUT_S=30 RERANK_CANDIDATES=50 \
  .venv/bin/python scripts/capture_pool.py --golden evals/sections.jsonl --depth 50 --out "$OUT/pools-sections-8b.jsonl"
# 2. Offline replay (no GPU): rrf_k x candidate depth x fusion alpha, per arm.
VENUE=rc .venv/bin/python scripts/replay_sweep.py --grid rerank --pools "$OUT/pools-dev-8b.jsonl" \
  --golden evals/golden.jsonl --headings-from "$COLLECTION" --json "$OUT/sweep-dev-8b.json"
VENUE=rc .venv/bin/python scripts/replay_sweep.py --grid rerank --pools "$OUT/pools-sections-8b.jsonl" \
  --golden evals/sections.jsonl --headings-from "$COLLECTION" --json "$OUT/sweep-sections-8b.json"
```

`--grid rerank` replays `rrf_k` in {2, 60}, depth in {20, 30, 50} and
`rerank_fusion_alpha` in {0, 0.25, 0.5, 0.75, 1}, plus a rerank-off row per
`rrf_k`. Latency is live: run two agents from the same checkout against the
gateway (`RERANK_ENABLED` true and false, no LLM settings needed for `/v1/search`)
and drive each with `scripts/loadtest.py --endpoint search` over natural-language
dev queries at concurrency 1 and 4; its `rerank` stage is the added cost. The
measurement is a record: it changes no default, and `rerank_enabled` stays false.

## Keep the existing host resource owner

Use the already deployed `guarded.sh` through an absolute `LOCAL_RESOURCE_GUARD`
path. Reuse the shared host serialization lock at
`$HOME/.cache/agent-tmp/mainframe-rag-heavy.lock`; do not create another general
resource runner. The caller holds this lock around the entire heavy controller
workload. The controller's Colab ownership lock has a different purpose and must
not reacquire the host lock; a busy ownership lock is refused naming the holder's PID. A busy host lock is a refusal, not permission to
run another lane. Keep unrelated heavy work stopped.

The following CPU example uses the existing 2048 MiB guard envelope, a private
TMPDIR, and a finite outer timeout with cleanup allowance. A full local stack
needs a separately admitted host memory/disk envelope; this CPU envelope is not
a claim that the stack fits. Preserve the existing guard's cgroup and admission
checks. No command below installs or replaces it.

## CPU transport before paid GPU

Choose a fresh private run directory outside every checkout, and the gateway
owner's existing digest pin. Preparation writes local private files only; it does not allocate a runtime.

```sh
export COLAB_STATE="$HOME/.cache/mainframe-rag/colab/cpu-run-unique"
export COLAB_GATEWAY_IMAGE='registry.example/gateway@sha256:REPLACE_WITH_EXISTING_DIGEST'
sh scripts/tools/run-task.sh local:colab:prepare \
  COLAB_PROFILE=COLAB_CPU_TRANSPORT COLAB_DATASET=synthetic \
  COLAB_DEADLINE_SECONDS=180 COLAB_CU_CAP=1 COLAB_CU_FLOOR=10
```

Set `LOCAL_RESOURCE_GUARD` to the existing guard, create a private verification
TMPDIR outside Git, then approve only this run's prepared cap. Do not persistently
export `COLAB_APPROVE_CU` in a shell profile or automation.

```sh
flock -n -E 75 "$HOME/.cache/agent-tmp/mainframe-rag-heavy.lock" \
  sh "$LOCAL_RESOURCE_GUARD" 2048 -- \
  timeout --signal=TERM --kill-after=5 240 \
  env TMPDIR="$HOME/.cache/agent-tmp/issue706-verification/colab-cpu" \
  sh scripts/tools/run-task.sh local:colab:run COLAB_APPROVE_CU=1
```

The controller first verifies an exact owned session endpoint, then one SSH
connection with four model-port forwards: host loopback and the selected local
Docker-to-host address. Native Docker uses its bridge gateway by default.
Docker Desktop's bridge can belong to a separate VM and be unavailable to the
WSL host. In that case, explicitly pass `COLAB_DOCKER_GATEWAY` during preparation
with a numeric RFC1918 IPv4 address on the controller host, after proving that
the pinned gateway container can reach that specific listener. The address is
frozen in the run configuration; later environment changes cannot redirect it.
There is no automatic discovery or fallback. Wildcard, loopback, public,
link-local addresses and hostnames are refused as explicit overrides. Existing
preallocation bind checks and actual gateway-network probes remain required;
the successful CPU receipt binds this effective address for GPU admission.
Fresh known-hosts state and a private SSH key belong to this run.
Every CLI operation uses the run's private `colab-sessions.json` store, including
runtime execution, SSH and the printed recovery command. SSH uses unnamed proxy
mode: CLI 0.8.0 resolves the sole live record in that isolated store and refuses
an empty, pruned or ambiguous store. Its named proxy mode can create a missing
session and is therefore unsuitable here. A fresh run refuses a pre-existing
private store; global CLI sessions are neither imported nor adopted.
Do not use an unreviewed public tunnel or call an SSH operation that could
silently allocate a replacement session. Both host probes and probes from the
actual digest-pinned gateway container network path must pass. The gateway
owner creates its network on a fixed private /24 holding no backend address and,
before any probe or serve, refuses a created or pre-existing network whose
subnet holds one (`gateway network subnet <cidr> contains backend address <ip>;
refusing`). A failed probe names the request's error class
(`gateway network transport probe failed: No route to host`, for example).
Both lines are in the run's private command log. A pre-existing network is
never changed or removed: remove or recreate it on another subnet yourself.
The remote runtime
waits for explicit `/content/colab-transport-ok` before inference installation or
model downloads. A CPU run never enters those GPU steps.

Retain the successful private transport receipt and exact cleanup evidence.
GPU preparation's `COLAB_TRANSPORT_RECEIPT` must identify that successful CPU
rehearsal for the same controller/transport identity, rather than an arbitrary
existing JSON file. A fake receipt or an unverified session release is not this
gate. Receipt production/validation and its identity contract must be verified
before declaring Slice A complete.

Preflight records preinstalled kernel pip; GPU setup requires its `--python`
support (22.3 or newer). Setup creates a fresh environment using preinstalled
Python 3.12 and `--without-pip`, proves its interpreter/prefix and tests kernel pip against
that target before downloads. The same target owns hash-locked binary installation
and dependency checking. Inherited pip recursion/destination/configuration
overrides are removed. No apt, get-pip, installer upgrade or Python download runs.
After installation, dependency and software checks pass, inference children put
that verified environment's `bin` first on `PATH`, retaining the provider's
system-tool path (or `os.defpath` when absent/empty). Nested tools such as
FlashInfer's pinned `ninja` then resolve from the qualified environment without
changing the host or CPU transport environment.

GPU startup measures offline pooling/tokenizer behavior after the qualified
install and pinned snapshots, before either server starts. It uses one existing
supervised child, bounded by120seconds and the remaining runtime deadline, and
adds no connection. The frozen candidate SHA comes from the host manifest; the
producer digest hashes the exact executed UTF-8 `-c` program, including its
leading/trailing newlines. Native ModelConfig, embedding-request tokenization and
fast-tokenizer probes supply the facts; tensors and manual text are not read.
The existing private diagnostics/archive retain `pooling_observation` through
later failures, labelled `trust: unreviewed` and `acceptance_certified: false`.
This generates evidence for separate producer review/adoption; it cannot approve
itself or replace the production admission manifest. First commissioning can use
the explicitly selected synthetic lane while production prerequisites remain
unmet. CPU skips this stage. Actual target-library execution and GPU fit still
require the separately approved live run; unit packets prove integration only.

<a id="measurement-inputs"></a>
## Measurement inputs

The [measurement protocol](eval.md#measurement-protocol) varies the reasoning
server, the agent's settings and the gateway shape. All three are `prepare`
inputs. They are written into the prepared manifest (`profile` and `config`),
whose digests the run approval binds. At run time the workload inherits only
documented caller inputs: the Qdrant role keys and other private secrets,
`COLAB_*` and executable overrides, and the local-stack/ingest inputs (for
example `UI_ENABLED`, `INGEST_WORKERS`); the gateway handoff supplies the model
legs and their URLs. Ambient answer-path settings are cleared before the lane's
own values are applied: every `LLM_*` name plus `PROMPT_*`, `RRF_*`,
`RETRIEVE_MAX_*`, `CHAT_*`, `ZOWE_MCP_*` and the explicit answer/retrieval/
request names in `scripts/colab.py` (`AMBIENT_AGENT_NAMES`). Those names are
never read from the caller at run time; a value changed after `prepare` refuses
the run, and a prepared `--agent-env` value or the lane's own value wins. The
gateway render switches `GATEWAY_SHAPE`, `GATEWAY_TOKENIZE` and
`GATEWAY_REASONING` are likewise never inherited: the prepared shape and the
lane's own values apply. A `prepare` without these flags
writes the manifest it always wrote (the tests pin the default profile and
gateway configuration to their digests at `c5259460`).

| `prepare` flag | Default | Bounds |
|---|---|---|
| `--reasoning-model` | `Qwen/Qwen3.8-27B` | A Hugging Face `owner/name` id |
| `--reasoning-revision` | the reference pin | 40-hex commit. Required with any other model: the reference pin is never reused |
| `--reasoning-max-model-len` | `32768` | 4096–131072 (the ceiling of `serve.budget`, within `LLM_MAX_MODEL_LEN`'s 262144) |
| `--reasoning-max-num-seqs` | `2` (`1` on the A100 profile) | 1–64 (above 16 for a small chat model's many short sequences, e.g. contextual gists; fit stays vLLM's admission) |
| `--reasoning-parser` | `qwen3` | A vLLM parser name, or `none` to serve without `--reasoning-parser` |
| `--agent-env NAME=VALUE` (repeatable) | none | Any agent setting: effort defaults (`LLM_REASONING_EFFORT_SIMPLE`, `LLM_REASONING_EFFORT_COMPLEX`, `LLM_REASONING_EFFORTS`), reserves, an agent window below the served one, a request-body extra. At most 32; lane-owned names are refused (gateway legs and routing, any `*_URL` or `*_ENDPOINT`, `QDRANT_*`, `EMBED_*`, `RERANK_*`, credentials, `ALLOW_HASH_MODE`, interpreter paths, and the test-only `COLAB_TEST_*` time-scale prefix). Names that are agent settings are validated against the settings model at `prepare` |
| `--gateway-shape` | `local` | `site`: no `/tokenize` pass-through and no argument allow-list (below) |

Only a reasoning profile (`COLAB_G4_BF16`, `COLAB_A100_80GB_BF16`) takes them.
The agent's `LLM_MAX_MODEL_LEN` follows the served window unless `--agent-env`
sets a smaller one; a larger one is refused. Non-reference inputs are recorded
as `profile.reasoning_inputs`; production admission and the remote runtime
rebuild the profile from them and refuse any argv their owner does not
produce. These are the only inputs: allocation fractions, eager mode and every
other flag stay the profile's.

Fit is not proven by `prepare`. As for the reference
([profiles](#reference-profiles)), admission and measured
co-residency decide: the allocation fractions do not change, and vLLM refuses
at startup a window its KV pool cannot hold or a model that does not load,
which ends the run as failed and released. A new model, window or concurrency
is an estimate until one session has started it.

The Task entry does not carry these flags yet; call the controller directly
with the same inputs the Task passes:

```sh
.venv/bin/python scripts/colab.py prepare --state "$COLAB_STATE" \
  --gateway-image "$COLAB_GATEWAY_IMAGE" --profile COLAB_G4_BF16 --dataset synthetic \
  --inference-lock "$COLAB_INFERENCE_LOCK" --transport-receipt "$COLAB_TRANSPORT_RECEIPT" \
  --gateway-shape site --reasoning-max-model-len 65536 \
  --agent-env LLM_REASONING_EFFORT_SIMPLE=low
```

**Site-shaped gateway.** `GATEWAY_SHAPE=site` on `scripts/run_local_gateway.sh`
(default `local`, unchanged) renders the reasoning route without the
`/tokenize` pass-through and without `allowed_openai_params`. The agent then
cannot verify prompt counts against the served tokenizer, and the gateway
forwards `reasoning_effort` only if its own adapter accepts it. **This is a
candidate venue for plumbing, not a validated quality venue.** On the pinned
adapter the likely answer is a rejection, so `run_local_stack.sh` runs its
existing startup probe and, if it fails, stops with a fixed message before
ingest or the agent: a quality run cannot silently proceed through a gateway
that rejects the agent's request.

A quality run requires a probe that reaches `/v1/answer` with a judged row.
The argument probe (`probe_gateway.py --probe-args`) records whether the actual site's gateway forwards,
drops or rejects `reasoning_effort`; that record is a prerequisite before any
arm is used as a baseline. Keys, routing, `/v1/score` and the strict-finish
handler are the same in both shapes.

Once that probe is recorded, run the sandbox lane as below, point the answer
eval at the agent with `--agent-url ... --stream --subset 24 --repeats 3`, and
keep each arm's manifest digest beside its report. Follow the protocol's sweep
order: one `prepare` per served configuration (window, concurrency, model,
gateway shape); arms that differ only in agent settings also need their own
`prepare`, because those settings are part of the approved manifest.

## Sandbox lane (daily iteration)

The sandbox keeps both models up for one owned G4 session while you start,
stop and restart the local stack from your own checkout. A stack crash costs one
rerun, not the session. Sandbox results are iteration evidence, not acceptance;
the production lane below is unchanged.

Prepare a synthetic GPU run as for commissioning (`COLAB_PROFILE=COLAB_G4_BF16`,
`COLAB_DATASET=synthetic`, the approved inference lock and a CPU receipt for the
same candidate). Keep `COLAB_STATE` and progress under a durable private
directory such as `~/.local/share/mainframe-rag/colab-runs/`, never under a
pruned temporary directory. After its approval, terminal 1 runs the hold
workload inside the existing guard and host lock:

```sh
sh scripts/tools/run-task.sh local:colab:run COLAB_STATE="$COLAB_STATE" \
  COLAB_APPROVE_CU=20 COLAB_WORKLOAD=scripts/colab_hold.py
```

When the models are ready, the controller writes `$COLAB_STATE/sandbox.env`.
This is the private run's model routing, bounded gateway settings and ownership
labels, without the snapshot interpreter or import path. Terminal 2, in your
checkout, starts a persistent Qdrant once and then runs the stack as often as
needed. The host lock is already held by terminal 1; keep the memory guard.

```sh
SIM_QDRANT_VOLUME=rag-sandbox-qdrant sh scripts/tools/run-task.sh local:qdrant:up
. "$COLAB_STATE/sandbox.env"
CORPUS_DIR="$PRODUCTION_CORPUS_DIR" INGEST_WORKERS=3 \
  LOCAL_INGEST_PROGRESS="$SANDBOX_DATA/inventory.jsonl" \
  sh scripts/tools/run-task.sh local:stack
```

Ctrl-C stops the stack; its traps remove the gateway it started. After a hard
kill, `sh scripts/tools/run-task.sh local:gateway:down` removes leftovers before
the next start. Resume an interrupted build with `LOCAL_INGEST_REINGEST=1`.
Keep the same Qdrant volume and progress path across sessions, and leave the
option unset afterwards. `SIM_QDRANT_VOLUME` is opt-in; the default simulator
stays ephemeral. Remove its data deliberately with `docker volume rm`.

A full 4096-dimensional index needs several GiB, and the simulator container has
no memory cap. To reuse the retained, memory-capped Kind Qdrant instead, run the
supervised forward in its own terminal. Then point the stack at it with
`QDRANT_URL=http://127.0.0.1:16333`, the role keys from the namespace Secret and
the frozen representation settings of its build:

```sh
sh scripts/tools/run-task.sh local:qdrant:forward \
  QDRANT_FORWARD_NAMESPACE=rag-colab-706-4096 \
  QDRANT_FORWARD_KUBECONFIG="$KIND_KUBECONFIG" QDRANT_FORWARD_CONTEXT=kind-rag-kind
```

It binds `127.0.0.1` only, so the Service stays ClusterIP. It restarts
`kubectl port-forward` with bounded backoff when the forward exits or `/readyz`
keeps failing. The agent then recovers within seconds instead of staying
`qdrant_unready`. Clients reach kubectl through a loopback relay. Qdrant
closes idle keep-alive connections after 5 s, and through a forward the client
never sees that close, so reusing the connection near 5 s would fail the request.
The relay keeps the client connection but drops its forwarded stream once it
has been idle 4 s (`--idle-close`) after Qdrant's last response; the next request
opens a fresh stream. A stream still awaiting its response is never dropped.
An ingest interrupted by a drop retries the affected documents on the next
resume.

End the session with `touch "$COLAB_STATE/sandbox-stop"`. The hold also ends
itself 15 seconds before the work deadline. Either way the run completes
normally, and the controller exports diagnostics, stops and verifies release,
and removes the gateway resources it owns. Ctrl-C in terminal 1 remains an
interruption (status 130) with the same cleanup. The controller's tunnel and
budget checks still end the session on transport loss or CU limits.
A running CU poll that fails or times out (for example, a WSL DNS blip) is
counted in `cu_poll_failures` and does not end the session. This applies
only while the last successful observation includes the owned assignment and is
under two minutes old. That observation's rate already bounds the work deadline
by the CU cap and floor. Output that cannot be parsed, a stale observation, or a
failure right after allocation still end the run.
A failed run (status 1) records `failure_type` in the private `manifest.json`,
plus `failure_reason` when the controller raised its own fixed message; OS and
upstream exception text is never recorded.

## Prepare the full-corpus GPU run

Use originals already present on the host. Qdrant snapshots alone do not provide
the original PDFs or an independently grounded evaluation set. Keep all manuals,
questions, answers, vectors, snapshots, private paths and raw logs outside Git.
The retained data directory is stable across runs; the controller state directory
is new for each run.

Authenticated runs inherit the local stack's environment-only role inputs:
`QDRANT_API_KEY` is the read-only key, and `QDRANT_INGEST_API_KEY` is the distinct
writer used only by ingest. Supply them privately in the caller environment,
never as Task variables or in the controller/gateway handoff files. The native
supervisor owns case-insensitive alias cleanup and the ingest-only writer
handoff; see [the local credential contract](live-stack.md#full-local-simulation).

| Task input | Controller input / meaning |
| --- | --- |
| `COLAB_STATE`, `COLAB_GATEWAY_IMAGE` | Required fresh private state and existing gateway digest |
| `COLAB_DOCKER_GATEWAY` | Optional `--docker-gateway`; frozen numeric RFC1918 host listener instead of native bridge discovery |
| `PRODUCTION_CORPUS_DIR`, `PRODUCTION_GOLDEN_PATH` | `--corpus`, `--golden`; originals and grounded JSONL |
| `COLAB_INVENTORY`, `COLAB_DATA_STATE` | `--inventory`, `--data-state`; census and retained ingest progress |
| `COLAB_SOURCE_INVENTORY` | `--source-inventory`; independently discovered complete source membership and hashes |
| `COLAB_EMBEDDING_EVIDENCE` | `--embedding-evidence`; complete pinned tokenizer/model metadata and approved pooling observations |
| `COLAB_PRODUCTION_APPROVAL` | `--production-approval`; independently reviewed census/pooling producer identities and explicit scan ceilings |
| `COLAB_KUBECONFIG`, `COLAB_KUBE_CONTEXT` | Explicit existing cluster identity |
| `COLAB_NAMESPACE`, `COLAB_QDRANT_SERVICE` | Retained PVC-backed Qdrant service, not an ephemeral container |
| `COLAB_INFERENCE_LOCK`, `COLAB_TRANSPORT_RECEIPT` | Approved wheel lock and prior CPU transport proof |
| `COLAB_PROFILE`, `COLAB_DATASET` | Named profile and explicit `production`/`synthetic` selection |
| `COLAB_EMBEDDING_MAX_LEN` | Measured supported input window; default 8192 matches the production embedding server. A changed window needs renewed census admission; document checkpoints are unchanged |
| `COLAB_DEADLINE_SECONDS`, `COLAB_CU_CAP`, `COLAB_CU_FLOOR` | Defaults 7200 seconds, 20 CU, 10 CU retained floor |
| `COLAB_INGEST_REINGEST` | Optional `--ingest-reingest`; production only, `1` freezes an explicit ingest `--reingest` for this run |

Unset/empty optional inputs preserve controller defaults. Optional ports are
`COLAB_REASONING_PORT`, `COLAB_EMBEDDING_PORT`, `COLAB_QDRANT_PORT`; polling uses
`COLAB_POLL_SECONDS`. Explicit executable overrides are `COLAB_BIN`,
`COLAB_SSH_BIN`, `COLAB_SSH_KEYGEN_BIN`, `COLAB_DOCKER_BIN`, `COLAB_KUBECTL_BIN`.
Task bridges values as individual quoted argv entries, including whitespace and
delimiters. Trailing shell arguments are rejected. `COLAB_WORKLOAD` on synthetic
runs may name one private executable wrapper; its arguments belong inside that
wrapper. Production requires the native `local:stack` invocation, with its
prepared interpreter, source root and frozen environment.

The corpus inventory must bind every source hash, document/page/chunk count,
failure and exclusion; the golden file identity; exact 8B tokenizer revision
and artifact hashes; extraction/document recipe and query prefix; and measured
maximum document/query token lengths. Count actual recipe outputs with the
pinned tokenizer. Do not truncate, drop difficult inputs, change recipes or use
a convenient subset to make a 4096-token window pass. Historical corpus counts
describe their own backup and are not an independent acceptance oracle.

Production preparation reconciles that complete census against independently
discovered source membership, streamed original bytes, native document/query
recipes and approved pooling observations. Source discovery and streaming have
explicit entry, byte and time ceilings supplied in the private approval file.
No parsing, tokenizer/model loading or corpus copy happens during preparation.
The selected profile supplies the exact embedding model, revision and dimension;
conflicting explicit model environment values are refused. Other resolved native
settings are frozen for the child, including unset optional values. Private
`.env` dependencies are unsupported; supply settings and credentials through the
caller environment. Hashes establish identity, while separate review establishes
which evidence producers are trusted.

The pinned embedding snapshot publishes no `sentence_*_config.json` encoder
file. vLLM 0.28 preserves `encoder_config: null` in this case: the independently
observed plain-string request must retain special tokens, disable lowercasing
and truncation, and use the explicit model window without an encoder length
override. Admission checks the model's position bound. Do not fabricate the
missing file or derive encoder settings/query prefixes from
`config_sentence_transformers.json`; its prompt metadata is separate. A present
supported `sentence_bert_config.json` retains strict length/lowercasing checks;
other encoder filenames without it require explicit support. Actual runtime
observation and separate producer approval remain required. See the pinned
[vLLM encoder lookup](https://github.com/vllm-project/vllm/blob/2cf0a6915ce544dc493a0990f2ea38d81601128a/vllm/transformers_utils/config.py#L843).

The private approval file has exact schema version 1 and fields
`pooling_producer`, `census_producer`, and `source_scan`. Each producer identity
has `development_sha` (40 hexadecimal characters) and `source_sha256` (64).
`source_scan` supplies positive integer `max_entries`, `max_bytes`, and
`deadline_seconds`; the last cannot exceed the selected run deadline. These are
independently reviewed identities and explicit operator ceilings, never values
copied from the census to approve itself. The complete hash-locked inference
requirements supply runtime pins, including `tokenizers`; missing pins refuse
preparation. The approval file contains no credentials.

The stable private data directory must already contain the approved
`retained-index-binding.json` ledger. It binds compatible document/index identity
to the actual namespace, PVC UID, PV UID, storage path and logical collection.
An empty directory cannot establish retained-vector compatibility. Missing or
incompatible bindings require an explicit fresh-index or rebuild decision;
preparation never creates a compatibility assertion from unknown stored data.
Changes confined to golden queries or controller code do not by themselves
invalidate document compatibility. Changed document recipes, corpus roots,
sources, tokenizer semantics or embedding geometry do.

For a first build, explicitly select a new logical collection with both native
`QDRANT_COLLECTION` and `COLAB_INITIALIZE_COLLECTION`. Create an empty private
`COLAB_DATA_STATE` directory outside Git, supply the complete production inputs
above, and use a fresh `COLAB_STATE` for this local operation:

```sh
sh scripts/tools/run-task.sh local:colab:initialize-fresh \
  COLAB_INITIALIZE_COLLECTION="$QDRANT_COLLECTION" COLAB_INITIALIZE_SECONDS=180
```

Run inside the existing host guard and shared lock. This command uses only the
selected kubectl and read-only Qdrant requests through its owned loopback forward;
it never allocates Colab or installs/downloads models. It proves the responding
pod/container/PVC/PV identity, admits the complete census, and refuses any existing
logical target, dangling alias, staging/build/completion state or retained local
bookkeeping. Complete inventories have 4096-entry, 64-KiB response and 4-MiB total
read ceilings; exceeding them refuses initialization. The private ledger is
installed atomically without replacement. It records intended build identity,
not ingestion completion or serving acceptance. Ordinary preparation still
requires its own fresh state, CPU receipt and all GPU prerequisites.

Serialize every target writer/admin operation from initialization through the
first native publication. The native target lock is held during initialization;
after release, it provides no continuing remote reservation. Existing multi-host
concurrent publication remains unsupported. A failed operation releases its
owned forward and can be retried with fresh operation state after inspecting the
data directory. A committed ledger proceeds through ordinary preparation; it is
never overwritten by initialization. After a hard process/host kill, inspect any
occupied local port or `.retained-index-binding-*.tmp` residue explicitly; no
unidentified process or residue is adopted or deleted automatically. Preserve
pre-contract collections and snapshots for rollback; they are never adopted or
migrated: build the corpus into a new collection.

```sh
sh scripts/tools/run-task.sh local:colab:prepare \
  COLAB_PROFILE=COLAB_G4_BF16 COLAB_DATASET=production \
  COLAB_DEADLINE_SECONDS=7200 COLAB_CU_CAP=20 COLAB_CU_FLOOR=10
```

This command assumes the required private inputs in the table are supplied in
the caller's environment or as named Task variables. Run only after a fresh
explicit approval matching that prepared cap, inside the same existing guard
and host lock with an admitted full-stack budget and finite cleanup allowance.
The two-hour absolute deadline includes downloads and warmup. CU accounting is
best effort polling of an external account, not a billing guarantee; reserve
time and CU for cleanup. Reject insufficient remaining balance, unknown usage,
an unsuitable assignment or a missing prerequisite. Do not autoallocate a
fallback shape, precision, account or second session.

Each pinned snapshot downloads through the locked hub's Xet transfer
(`hf-xet` in the inference lock), with 8 file workers, high-performance
concurrency, no chunk cache and Xet telemetry off. Each model's private
diagnostics record `transfer` (`xet`, or `http` if the hub fell back) and
`download_seconds` within the existing 1,200-second fetch bound. Compare these
per session before adding a cross-session weight cache. On 2026-10-14, the HTTP
path with 2 workers took about 5.5 minutes for both models (70.7 GB).

Reasoning must become ready and finish a strict low-effort, 512-token warmup
with nonempty final content and `finish_reason=stop` before embedding starts.
Embedding must produce finite, normalized native 4096-dimensional vectors.
Each model shares its existing 1,200-second startup window across health/alias
readiness and first inference, bounded by the absolute run deadline. Warmup
receives the remaining window to allow cold kernel compilation; a late response
cannot certify readiness. A diagnostics poll that exceeds its 10-second command
bound counts as not ready, still within that readiness bound.
HTTP socket timeouts still rely on the independent
controller and outer guard for the absolute run deadline.
Production startup also checks the actually installed tokenizer/runtime versions,
downloaded metadata hashes and the exact embedding server argv passed to spawn
against the approved pooling evidence before starting its workload.
Record observed software, driver/device and sampled peak resources; a successful
warmup alone does not prove the corpus workload fits.

## Persistence, acceptance and recovery

The controller verifies retained Qdrant PVC/service ownership and owns a local
loopback port-forward. Its private `handoff.env` carries the resulting
`QDRANT_URL` and progress path to local consumers. Never hand-edit an unrelated
Qdrant URL into the run or delete retained PVCs/progress during model shutdown.
Production handoff clears case variants of its frozen settings and routing in
the sourcing terminal before exporting canonical values. The native gateway
then generates fresh model-leg URLs and credentials before its consumers start.
Ingest must reconcile every source hash and chunk outcome, resume only compatible
same-build progress, and publish no partial collection. After cleanup and a new
session, prove the next ordinary operation uses that retained state.

An interrupted first build leaves its staging contract `pending`; an ordinary
retry refuses at ingest preflight, after allocation and model warmup. Resuming is
the contract's explicit `--reingest` (`docs/ingest.md` §9): prepare that run with
`COLAB_INGEST_REINGEST=1`. The choice is frozen in the prepared manifest, so its
approval covers it, and the native workload receives `LOCAL_INGEST_REINGEST=1`;
otherwise it receives `0` and ambient values are ignored. The ingest publisher
alone decides whether verified document checkpoints are reused. A non-resumable
state becomes a fresh forced build that re-embeds everything. Confirm the outcome
from the retained workload log (`publish_resume`, skip counts) and the progress
inventory. Prepare the next run after a completed publication without the option.

Full acceptance follows [live-stack verification](live-stack.md) and the
[real-corpus runbook](local-real-corpus.md): actual stored content, all golden
cases in the denominator, completed simple/complex HTTP and SSE answers,
console follow-up, fresh traces, exact model/tokenizer identity, actual gateway
transport, full corpus reconciliation, and concurrency 1 then 2. Keep full
evidence private; publish only sanitized opaque identifiers and aggregates.
The separate fresh published signed-bundle/Kind lane uses the existing
[release procedure](release-verification.md#kind-cluster)
with explicit native-4096 model overrides and per-leg Secret/TLS wiring proven
in the resulting pods. Historical small-model defaults are not Colab overrides.

Remote diagnostic production is separately bounded: 64 KiB per owned log,
64 KiB diagnostic JSON, and at most 1 MiB for the explicit diagnostic archive.
The archive excludes weights and the private corpus. These remote output caps
close a producer/write gap; they do not replace the existing host memory,
disk-admission or serialization guard. The controller drains stdout and stderr
separately, retaining at most 64 KiB per stream. Persistent raw-write allowances
are 4 MiB for work, 256 KiB for export and 512 KiB reserved for release commands.
Truncated structured output cannot establish session or resource identity.
Exhausted diagnostic capture still permits bounded stop and absence checks.
At the post-exit grace boundary, a bounded nonblocking probe checks pending EOF
before classifying incomplete pipes; it adds no wait or output allowance.
A drain thread scheduled late on a loaded host gets up to one extra second to
finish, plus one second after a forced stop. Past that bound, during the run's
work phase the controller counts it in `output_drain_timeouts` and fails the
run at its next checkpoint, so a failure the same poll observes (a stopping
runtime, say) stays `failure_reason`; with no other failure the drain timeout
is the reason. Identity-shaped output from a drain that never finished is
refused at once, and cleanup keeps the immediate failure.

These stream limits do not constrain arbitrary workload files, CLI downloads
or Docker daemon writes. Colab freezes an explicit native gateway envelope at
preparation: 2048MiB LiteLLM and 512MiB Postgres, each without swap; an 8MiB
gateway host-log cap and Docker rotation at 8MiB×2 files per container. Later
ambient settings cannot remove those selected limits. Saturated host capture
drains excess output, records truncation, and preserves Docker failure/cleanup.
These limits need measured fit; they do not cap images, volumes, historical logs
or cumulative daemon writes. Retain OpenObserve's existing memory/trace caps and admit
every full-stack memory/disk destination separately: the controller cgroup does
not contain Docker descendants. Retain final CU/session evidence on export failure.

Export uses one bounded window: at most 20 seconds, ending at least 30 seconds
(or two thirds of the remaining cleanup window) before the run deadline. The
stop-marker upload gets at most half of what remains; the artifact download gets
the rest. An upload timeout or failure (`artifact_stop_signal_failed`) never
skips the download. Without the stop signal the runtime packages nothing, so the
download fails, cleanup stays incomplete and no CPU receipt is issued.

After export, cleanup/recovery gives final account usage a command timeout of at
most five seconds and a quarter of the remaining cleanup window, followed by the
existing bounded process-reaping grace. Its output uses the export allowance,
preserving the separate release allowance. The manifest records available balance/rate/assignments
and account balance change, or an explicit unavailable observation. Unavailable
usage makes cleanup incomplete and prevents a CPU transport receipt; exact
session stop and absence verification still execute. Account observations do not
prove per-run billing.

Preparation creates one private source snapshot: at most 32 MiB of execution
source and one separately bounded 64 MiB pinned Task executable. It reuses the
prepared interpreter and copies no environment, corpus or weights. Fresh host
imports, remote uploads, gateway commands and the native workload use that
verified snapshot. This bounds snapshot writes to 96 MiB once per prepared run;
it is not a limit on later workload or daemon writes. External interpreter
dependencies and system tools remain their existing owners' responsibility.

On an interrupted controller, first interrupt its owning process, then use the
same private state for bounded recovery:

```sh
sh scripts/tools/run-task.sh local:colab:stop COLAB_STATE="$COLAB_STATE"
```

The native gateway labels its Postgres and gateway with the fresh private run
identity, after refusing pre-existing names or matching owner labels. Cleanup is
armed before Postgres readiness. Recovery discovers at most those two full
container IDs, rechecks their labels, and removes only those IDs before releasing
the exact created network. This works after the local process group is killed;
pre-existing containers/networks and the key-store volume remain untouched.
Gateway recovery retains its separate five-second window after VM release.

Stop only the exact recorded session. A failed `stop` or session listing, or a
session still listed after `stop`, repeats stop plus the absence check every five
seconds until the hard deadline (`release_retries`). Ownership refusals
are not retried. Follow the session-specific recovery
command printed by the controller if automatic cleanup cannot confirm release;
verify that exact session is absent from the explicit OAuth session listing.
Release also requires absence of the bound endpoint under every listed name,
including the CLI's `?` label for server assignments missing local state. An
allocation with no bound endpoint remains `cleanup_required`, even after an
empty listing: a timed-out allocation is not proof that no runtime was created.
`colab new` has a 180 s controller bound. CLI 0.8.0 retries an assignment POST
that returns 502/503/504 or times out, and re-reads its assignment before each
retry so an uncertain POST is not repeated. The controller passes only `new`
`COLAB_CLI_REQUEST_TIMEOUT=150`, `COLAB_CLI_ASSIGN_RETRIES=2` and
`COLAB_CLI_RETRY_BACKOFF=10`, which override ambient values. Repeated 503s
after about 31 s, the 2026-11-22 G4 pattern, then end in about 130 s. A single
request that waits the full 150 s and is then retried can still reach the
180 s bound and becomes such an unknown allocation. Runtime `exec --timeout`
is an idle limit in 0.8.0, not a whole-run deadline; the controller's own work
deadline and session stop end the runtime execution.
Inspect unresolved assignments in the Colab UI; never invent a name or adopt an
unattributed endpoint to stop it automatically.
Preserve the final account usage observation, stop result and absence proof.
An archive export error must not prevent the stop attempt. A dead host cannot
run local traps: the maintainer must stop the owned session from another terminal
or the Colab UI. Unconfirmed release remains a failure, never a successful run.

Before claiming completion, record the exact tested source SHA, commands, exit
codes, expected/observed counts and private evidence locations. Live transport,
GPU co-residency, full corpus/golden acceptance and release restart remain separate
required checks. Production model revisions, precision, effort mapping and
reranker parity still need platform-owner inputs; this public reference does not
establish OpenShift SCC/OAuth, HA, air-gap or site-latency acceptance.
