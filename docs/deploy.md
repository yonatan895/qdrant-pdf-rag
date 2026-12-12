# Air-gap deployment internals reference

Owner: this file. Operator runbook: `docs/install_and_ops.md` §4. CI job
reference: this file §7. Design overview: `docs/architecture.md` §3.

> One fact, one owner — this file owns deploy internals. Code is named by
> module and script, never by line number.

## 1. Pipeline stages

`pipeline.sh` orchestrates five stages in order — validate → load → deploy
→ ingest → smoke — with `set -eu`, so a stage failure stops the run with
no rollback:

- `--skip-load` / `--skip-ingest` skip their stage; `--dry-run` exports
  `AIRGAP_DRYRUN=1` (every script prints instead of executing).
  `common.sh` normalizes the flag once: `1`/`true`/`yes` (any case) preview,
  `0`/`false`/`no`/unset run live, and any other value (`on`, ` 1`, `1<newline>`)
  is refused before any stage;
  `--help` usage; unknown arguments fail before any pipeline stage runs.
- Ingest runs only when `CORPUS_PVC` is non-empty and `--skip-ingest` is
  absent; otherwise the stage reports skipped.
- After deployment, the pipeline runs `scripts/probe_gateway.py` inside the
  agent pod before ingestion. Embeddings are required; reasoning and rerank
  are checked when configured. A failed leg stops the pipeline. This uses
  the pod's actual endpoints and Secret-backed keys, not bastion connectivity.
- `GATEWAY_PROBE_MAX_TOKENS` sets only the readiness completion budget:
  decimal 1–4096, default 16. The pipeline
  passes it as `--max-tokens` into the pod and rejects invalid values before
  any stage. Task CLI values override ambient/file values as usual. A larger
  budget still requires non-empty final content, `finish_reason=stop`, and
  (with `--stream`) a successful terminal SSE event; reasoning-only and
  length-finished output fail.
- The final banner differs: `PIPELINE STAGES COMPLETE: deployment, ingest and smoke passed`
  when ingestion ran, `PIPELINE STAGES COMPLETE: deployment and smoke passed; ingest NOT RUN`
  when it did not.

Standalone `sh scripts/tools/run-task.sh airgap:deploy` only waits for workload readiness. The agent
`/healthz` check covers Qdrant and embedding connectivity, the served
generation's representation contract, **and** the rerank leg when
`RERANK_ENABLED=true` (HTTP 503 for any non-servable state);
`/livez` is the process-only liveness probe. Kubelet probes reach the pod port
directly. No Route reaches the agent (ADR-0018), so no anonymous external caller
can trigger the `/healthz` Qdrant, embedding or serving-gate evaluation.
No agent, ingest, OpenObserve or otelcol pod automounts a
ServiceAccount token (`automountServiceAccountToken: false`).
It does not prove that reasoning
works. Run the gateway probe before ingesting when using the
modular commands. `sh scripts/tools/run-task.sh airgap:smoke` checks retrieval and tracing; use the
answer checks in the operator runbook to verify the user experience.

<a id="prove"></a>
**After a deploy: `sh scripts/airgap/prove.sh`.** One read-only command answers whether the
release that was applied is the release that is serving. It runs from the verified checkout
(the [executing-checkout guard](#4-signing-and-provenance) first) and takes its settings from
`airgap.env` alone. It writes nothing to the cluster, the registry or the checkout: no
bytecode beside the programs it runs, and nothing left in the temporary directory.

Credential: the namespace login that ran the deploy. prove reads Deployments, StatefulSets,
ReplicaSets and Pods; it starts processes in the agent pods (`pods/exec`, which a view-only
role does not have); and it reads Secrets, for one reason: Helm keeps its record of the release
in Secrets of the namespace. `helm get metadata` lists the release's Secrets (labels
`owner=helm,name=mainframe-rag`) and `helm get manifest --revision` gets the deployed revision's
by name, so the login needs `list` and `get` on Secrets. Kubernetes cannot limit a `list` grant
to named Secrets, so this login can read every Secret of the namespace, as the login that
deploys already can. prove takes the agent Deployment out of that record and prints none of it. With bundled tracing and no `TRACE_QUERY_*` set, the
unchanged smoke also reads Secret `openobserve-credentials`, as `airgap:smoke` does. The
registry is read with the credential in `SKOPEO_ARGS` (inspect only). `helm` and Python's
`yaml` module are needed on the bastion, as for deploy.

Five checks run in this order and the first failure stops the run:

| Check | What must hold | Owner |
|---|---|---|
| a. registry images | every role the release renders, and the ingest image, has the signed config digest at its registry tag | `image_identity.sh`, as deploy |
| b. running images | every current replica of every enabled workload reports those digests; the agent's rollout is complete, and its pods are named | `check_pod_images.py`, as deploy; `check_agent_rollout.py` |
| c. served code | in each named agent pod, `/app` holds exactly the signed commit's code and a process starts in the image's working directory with its `PYTHONPATH`; the agent pod template is the one Helm recorded | `code_tree.py`; `check_agent_rollout.py` |
| d. gateway probe | `probe_gateway.py` from the first named agent pod, with `GATEWAY_PROBE_MAX_TOKENS` | as the pipeline |
| e. smoke | `smoke.sh` unchanged, and it must have searched; the agent pods are then still the pods named at b | `smoke.sh`; `check_agent_rollout.py` |

- **Which pods answer (b, e).** Deploy's check reads the pods of each current ReplicaSet that
  are Running. prove asks more of the agent before it names a pod: the Deployment's generation
  is observed, its desired, updated, ready and total replica counts are equal and not 0, and
  every pod its selector matches belongs to the current ReplicaSet, is not being deleted and is
  Ready. A rollout in progress, an agent scaled to 0 (deploy's check refuses it), a pod of an
  earlier revision (terminating or not) and a current pod that is not Ready each stop the run
  at check b. Checks c and d then run in those pods by name,
  never in a pod the client picks. The smoke asks `deploy/rag-agent`, so after it the pods are
  read again: they must be the same pods (name and uid), still the only agent pods and Ready,
  or the run stops at check e. PROVED therefore speaks for the time between those two reads.
  The other workloads are held to deploy's rule: image digest and Running.
- **Served code (c).** `code_tree.py` is sent on stdin into the agent container of each named
  pod. It reports the working directory and `PYTHONPATH` its process starts with, then lists
  `/app` and every entry under it as path, kind (`dir`, `file`, `link`, `other`),
  owner-execute bit and the sha256 of its bytes: no times, no owners, nothing followed. The
  agent starts as `python3 -m` in `/app` with `PYTHONPATH=/app/src`, so those two directories
  come first on its import path; the bastion requires them, and compares the listing with
  `/app` holding exactly the commit's git objects after the code layers' own file selection
  (`scripts/gap/image_layers.py`, by the commit's `.dockerignore`), read with replace refs
  ignored. One changed byte, one extra entry anywhere under `/app` (a package beside `src`,
  bytecode), one missing entry or a changed execute bit fails with the counts and the first
  three paths of each kind, escaped and cut; no file content is printed. Every replica must
  pass. The ingest role runs as a Job, so no ingest pod exists at this point: its image is
  covered by check a only, and the output says `ingest: image id only`. The reference is the
  layer tool's model of the image, so a commit that tool refuses to model (an image path over
  100 bytes or not plain ASCII, a link or submodule under `src/` or `scripts/`, a
  `.dockerignore` form it does not read) fails this check as unreadable, never as equal.
- **Pod template (c).** Helm's latest revision of release `mainframe-rag` must be `deployed`.
  The live `rag-agent` Deployment's pod template is compared with that revision's recorded
  manifest in these fields: for each container and init container (the same set of names) the
  `image`, `command`, `args`, `workingDir`, `env` (names, values, and the references of
  values taken from a Secret or ConfigMap, never such a value), `envFrom` and `volumeMounts`;
  and the pod's `volumes`. A difference stops the run with the field's path, such as
  `containers[agent].env[PYTHONPATH]` or `spec.volumes[extra]`; no value is printed. Only
  what the API server adds is ignored, each only at the value it adds: `defaultMode: 420` on a
  ConfigMap, Secret, projected or downward-API volume (the file mode when none is given),
  `apiVersion: v1` in a `fieldRef` (the version when none is given) and `expirationSeconds:
  3600` on a projected service-account token (the lifetime when none is given); and an empty
  value (`""`, `false`, `[]`) equals an absent one, since the API server does not store it.
  The list is `CLUSTER_ADDED` in `check_agent_rollout.py`.
- **A check that cannot run fails.** No packed MANIFEST, no agent pod, a listing that is cut
  short, a Helm record that cannot be read and a smoke that skipped its search (nothing
  ingested yet) each end the run non-zero.
- **Output.** The last line is the verdict. On success it is `PROVED <commit> <release
  identity> code=<tree hash>`, and the receipt lines to copy out stand above it: commit,
  release identity and origin, the registry manifest digest of each role, the count of roles
  bound, the agent pods, the code tree hash and file count, the Helm revision the pod template
  equals, the seconds of each check, then `receipt: not checked: ...` and `receipt: left to a
  person: ...`. They hold hashes, counts and durations only. The tree hash is the sha256 of
  the lines `path<TAB>kind<TAB>exec<TAB>sha256<LF>` sorted by path, `app` included. On any
  failure the last line is `NOT PROVED: stopped at <check>` on stderr, after that check's own
  message, and an interrupted run ends the same way. `AIRGAP_DRYRUN=1` prints what would run,
  reads nothing and proves nothing.
- **Not checked**, and named in the receipt so that PROVED is not read for more than it says:
  that Helm's record is this checkout's render of `airgap.env` (a release applied by hand with
  another chart or setting is proved as applied); pod template fields other than those above
  (security context, probes, resources, service account, labels); the content of the Secrets
  and ConfigMaps the template names; changes an admission controller makes to a pod after the
  template; the interpreter and the installed packages, which the image id of checks a and b
  covers; and the pods of every other workload beyond image id and Running.
- **Left to a person**, each with its command:

  - Unexpected workloads: `oc -n "$NAMESPACE" get deployments,statefulsets,daemonsets,jobs,cronjobs -o name`, against the workloads this release renders.
  - The Open WebUI pod identity: before the deploy and again after it, `oc -n "$NAMESPACE" get pods -l app=rag-openwebui -o jsonpath='{range .items[*]}{.metadata.name} {.metadata.uid}{"\n"}{end}'`.
  - Sign-in: in a browser, at the Open WebUI Route (no command).
  - A saved chat: in the same browser session (no command).
  - A rating: in the same browser session (no command).
  - The eval session: the commands of [the site eval](eval.md#at-a-site).

Evidence: `tests/test_airgap_prove_sh.py` runs the real listing program over a stand-in
tree behind a stand-in client, registry and Helm, and the rollout and pod-template rules over
workload listings and a recorded manifest written by hand. In a running pod and against a
real API server, the checks are evidence only where a cluster lane or a site has run
`prove.sh`.

Production transfer additionally requires [the manual release gate](release-verification.md)
and its [completed evidence record](release-record.md). The existing scripts
do not enforce that record; their success banner is pipeline acceptance only.
Missing or failed gate checks block transfer of the candidate bundle. OpenShift
SCC, Route, Service CA and isolation checks have no pre-transfer lane; they
block go-live under [site OpenShift acceptance](install_and_ops.md#site-openshift-acceptance).

## 2. Environment precedence

`common.sh` is sourced by every air-gap script and implements one rule:
**explicit non-empty environment wins over the env file.** It snapshots all
documented operator keys (`OPERATOR_ENV_KEYS`) before sourcing, then
restores the snapshot over whatever the file assigned; empty stays unset
(matching the `${VAR:-default}` idiom everywhere).

- File selection: exported `AIRGAP_ENV` path wins, else local
  `./airgap.env` when present, else no file. An explicitly selected
  `AIRGAP_ENV` must be a readable regular file or the launcher fails
  closed before any mutation — a missing selection never
  silently becomes an environment/default-only run. Relative selections
  resolve from the repository root; paths with spaces load as data.
- Defaults: `NAMESPACE` defaults to `mainframe-rag`, `QDRANT_RELEASE` to
  `qdrant`, and an empty `IMAGE_SHA` resolves from `git rev-parse HEAD`.
  Explicit model-operation URLs win over `GATEWAY_BASE_URL`, a shared API
  base including `/v1`. The removed `REGISTRY_INTERNAL`, `OPENSHIFT_NAMESPACE`,
  `VLLM_BASE_URL`, `JAEGER_ENABLED` and `JAEGER_QUERY_URL` are refused when
  non-empty (from the file, environment or Task CLI), before any cluster change, with a fixed migration message
  (`model_config.RETIRED_KEYS`; values are never printed): set
  `INTERNAL_REGISTRY`, `NAMESPACE` and `EMBED_BASE_URL` (or `GATEWAY_BASE_URL`),
  and remove the Jaeger keys (`OTEL_EXPORTER_OTLP_ENDPOINT`/`TRACE_QUERY_URL`
  replace them). `UI_ENABLED` is refused the same way: remove it (the operator
  console is removed; [release notes](release-notes.md)).
- `require_env` collects **all** missing keys before failing, so one run
  tells the operator everything to fill in. `EMBED_MODEL_REVISION` is a
  required key on every air-gap launch path (vllm mode refuses a blank
  attestation); `validate.sh` additionally rejects whitespace-only values.
- Product rules: `EMBED_MODE=hash` dies (case-sensitive match on that exact
  string); storage classes containing `nfs` (any case) die — both
  `STORAGE_CLASS` and `SNAPSHOT_STORAGE_CLASS` are checked (the latter
  defaults to the former); the corpus PVC is not.
- Operator booleans `CONTEXTUAL_EMBED_ENABLED`,
  `INGEST_ALIAS_PUBLISH`, `INGEST_REINGEST`, `INGEST_AUTHORIZE_FROM_CATALOG`,
  `CHAT_CONDENSE_ENABLED`, `CHAT_FOLLOWUP_ANCHOR_ENABLED`, `LLM_STREAM`
  `FEEDBACK_ENABLED`, `OPENWEBUI_ENABLED`, `ANSWER_CODING_MODE_ENABLED` (unset keeps the pod's **true** default), `ANSWER_SELECT_ENABLED` and `ANSWER_EXPAND_ENABLED` (unset keeps the pod's **true** default), `ANSWER_SPL_MODE_ENABLED` (unset keeps the pod's **false** default), `CHAT_IMAGES_ENABLED` and `AGENT_NETWORK_POLICY` (default **true**, unlike the others)
  accept only `true/1/yes` or `false/0/no` (any case; unset keeps the
  default). `INGEST_ALIAS_PUBLISH` may only be unset or true: in-place ingest
  was retired and an explicit false fails closed.
  `validate.sh` rejects any other value before the pipeline pushes
  images; the diagnostic names the key, never the value. One parser
  (`tunables.parse_strict_bool`, re-exported by `model_config`) serves preflight,
  `map_values.py` and the paced-check record's lifted deadline range.
- `validate.sh` and `deploy.sh` need only a namespace-admin identity.
  The validate reachability probe is
  API discovery (`get --raw /api`): an anonymous or invalid identity fails, and
  a namespace-scoped one passes. It does not use `cluster-info` (kube-system
  Services) or `/version` (anonymous).
- `validate.sh` probes each distinct data/snapshot StorageClass; unset/empty
  snapshots share the data class. `Forbidden` means existence unverified;
  `NotFound` means absent and fails; other client errors fail. A denied
  Namespace read still checks its Secret; denied Secret reads fail.
  SCC read success means OpenShift, a missing resource type means standard
  Kubernetes; denied/failed reads leave cluster type undetermined.
  Successful class reads prove existence only; NFS-name rejection cannot
  prove backend semantics. The platform owner qualifies RWO block data
  and snapshot suitability at the site.
- `scripts/airgap/model_config.py` owns pure validation of the resolved model
  inputs for both preflight and the values mapper. A reasoning alias requires
  a resolved reasoning/shared URL; enabled contextual embedding requires its
  URL and model. Invalid endpoint schemes or required model/URL pairs fail
  before the pipeline reaches image loading. Diagnostics name the field, not
  its value. Python 3 is required on the bastion for this check as well as
  mapping. URL resolution and caller/file precedence remain `common.sh`-owned;
  rerank's existing embedding-URL/model fallback is unchanged.
- Total request deadline: the chart value
  `requestDeadlineSeconds` defaults to 270 and renders `REQUEST_DEADLINE_S=270`
  on the agent pod, so every air-gap render carries it (the mapper emits no
  override). `Settings` keeps 0 for local/CI. 270 s is strictly below the route
  `timeoutSeconds`, client and `answer_timeout_s` (300 each); a test pins this. Probes are never admitted or limited.
  Operator keys `REQUEST_DEADLINE_S` (0..3600; nonzero must be below the route
  timeout, 300 s unless `ROUTE_TIMEOUT_S` sets it), `REQUEST_MAX_CONCURRENT`, `REQUEST_QUEUE_MAX` (0..1000) and
  `REQUEST_QUEUE_WAIT_S` (0..300) override or select the chart values
  `requestDeadlineSeconds`, `requestMaxConcurrent`, `requestQueueMax` and
  `requestQueueWaitSeconds` via `model_config.request_overrides` (preflight and
  mapper share it; diagnostics name the key, not the value). Empty means no
  override: the deadline stays 270 and admission ships ON at 4/4/30;
  `0` is an explicit selection (queue wait must stay above 0 while concurrency
  is above 0; the chart schema refuses it). Limits are per agent replica, so the
  default 3 replicas admit up to 12 concurrent upstream requests (plus 12 queued).
  Sizing rule: `REQUEST_MAX_CONCURRENT` = 2 x the engine's concurrent sequence
  slots; the site sets it from its own engine numbers.
  Request-body bounds, per agent replica:
  `REQUEST_MAX_BODY_BYTES` (chart `requestMaxBodyBytes`, default 25165824 =
  24 MiB, 1048576..268435456) is the largest body the agent accepts (larger is a
  fixed 413 before parsing); `REQUEST_BODY_BUDGET_BYTES` (chart
  `requestBodyBudgetBytes`, default 134217728 = 128 MiB, 1048576..4294967296) is
  the sum of bodies in flight (a request waits unread for at most
  `REQUEST_QUEUE_WAIT_S`, then gets 503 overloaded). Same empty-keeps-default
  path through `model_config.request_overrides`; the budget must be at least the
  cap (an empty side counts as its chart default): preflight, the mapper, the
  chart render and `Settings` each refuse a smaller budget. Both chart keys
  are required by the schema (a null override is refused, never a silent
  `Settings` fallback), and every `REQUEST_*` integer key now accepts up to
  10 digits (was 5) under its unchanged range check. A chunked body charges
  the full cap and bytes stay charged until the response ends, so with
  admission off the budget limits concurrent large uploads (about five at
  the defaults). A stalled upload is bounded by `REQUEST_DEADLINE_S` (chart
  270 s), after which it gets the fixed 504 and frees its bytes. **Warning:**
  `REQUEST_DEADLINE_S=0` leaves stalled uploads unbounded: each holds its body
  bytes (and on `/v1/chat*` its admission slot) until the client disconnects,
  so a few stalled clients can refuse every other body with 503.
- <a id="route-timeout"></a>Route timeout: `ROUTE_TIMEOUT_S` (1..3600, unset 300, the
  chart's `route.timeoutSeconds`) is the HAProxy timeout annotation of the Open WebUI
  Route, the outermost wait on an answer that this repository sets. Unset, every render is
  byte-identical to a deployment without the key. Validate and the mapper keep every wait
  inside it below it, each refusal a fixed message naming keys: a nonzero
  `REQUEST_DEADLINE_S` at least 1 s below it; with `REQUEST_DEADLINE_S` unset, the
  chart's 270 s below it (so the key is refused at 270 or less); `TOOL_RESEARCH_DEADLINE_S`
  below it; `REQUEST_QUEUE_WAIT_S` (30 s unset) not above it, since a body waiting for
  budget bytes outside `/v1/chat*` waits the whole queue wait, uncapped by the deadline,
  before its 503; and each mode's start-up rule against the deadline it then allows. Above
  600 s the allow-list proxy's read and send idle limits (600 s,
  `files/openwebui/proxy.nginx.conf`) render at the same value, so the proxy never cuts a
  wait the Route allows; at 600 s or less the proxy config is unchanged. The ceiling is the
  request deadline's own (3600 s): a longer Route only holds a silent connection that no
  agent deadline ends. Until the paced check is recorded, a tool-research turn keeps its
  operation deadline below 300 s whatever the Route allows (ADR-0017 D6's interim rule): with
  `TOOL_RESEARCH_DEADLINE_S` unset, `TOOL_RESEARCH_ENABLED=true` is refused with a
  `REQUEST_DEADLINE_S` of 300 or more; set `TOOL_RESEARCH_DEADLINE_S` (at most 299) to run it
  beside a longer request deadline. With `TOOL_RESEARCH_SPLUNK_PACED_CHECK=true` the interim
  rule is lifted and the Route is the bound: `TOOL_RESEARCH_DEADLINE_S` takes 1 to 3599, below
  `ROUTE_TIMEOUT_S` (300 s unset), and with it unset a `REQUEST_DEADLINE_S` below the Route
  is accepted with the mode on ([paced lift](agent.md#tool-research-paced-lift)). To raise the chain, set the keys together in one `airgap.env` change and one
  deploy: `ROUTE_TIMEOUT_S` first, then `REQUEST_DEADLINE_S` below it, then the stage
  budget below the deadline ([rounds that fit](agent.md#rounds-that-fit)). Before raising
  it above 300 s, check what this repository cannot see, read-only: the ingress
  controller's own timeouts, which a namespace admin may not be able to read
  (`oc get ingresscontroller default -n openshift-ingress-operator -o jsonpath='{.spec.tuningOptions}'`;
  otherwise ask the platform team), whether a load balancer in front of the router has an
  idle timeout of its own (the platform team), and the annotations the Route carries
  after the deploy (`oc -n <ns> get route rag-openwebui -o jsonpath='{.metadata.annotations}'`).
  The paced slow-model check over the whole path is what shows a long wait survives them.
- Model request arguments: `LLM_EXTRA_BODY` (one JSON object; single-quote
  it in the operator file) and `LLM_EFFORT_TRANSPORT` (`top_level`,
  `chat_template`, `none`) follow the same precedence/export path into
  `models.reasoning.extraBody` and `effortTransport` and the rendered agent pod.
  `model_config.model_argument_overrides` mirrors the application's refusals
  ([rules](agent.md#model-request-arguments)) so a refused selection stops at
  preflight, and the chart schema refuses the same keys for direct Helm callers.
  The mapper writes the object as one JSON flow mapping, never as block keys
  built from operator text, and refuses integers beyond 2^53 because Helm reads
  numbers as 64-bit floats. Unset renders neither variable.
- `LLM_TOKEN_COUNT_SOURCE` (`tokenize`, `completion_usage`, `auto`,
  `estimate`; [semantics](agent.md#token-count-sources)) follows the same path
  into `models.reasoning.tokenCountSource`; `model_config.reasoning_overrides`
  and the chart schema refuse other values. Unset renders no variable and keeps
  the application default `auto` (`tokenize` before the
  [default changes](#default-changes-1274)).
- Optional application budgets (`LLM_MAX_MODEL_LEN`, `LLM_RESERVED_OUTPUT_TOKENS`,
  `LLM_THINKING_RESERVE_TOKENS_SIMPLE` / `COMPLEX`), reasoning efforts
  (`LLM_REASONING_EFFORT_SIMPLE` / `COMPLEX`), `LLM_STREAM` and the chat history
  caps (`CHAT_MAX_TURNS` 1..200, `CHAT_MAX_PRIOR_TURN_CHARS` 200..200000)
  and the retrieval depth (`ANSWER_HIT_LIMIT` 1..100, `RETRIEVE_MAX_CHUNKS_PER_DOC`
  1..10), and the agent's pasted-image limits (`CHAT_IMAGE_MAX_BYTES`
  1024..20971520, `CHAT_IMAGE_MAX_COUNT` 1..8, `CHAT_IMAGE_MAX_PIXELS`
  4096..33554432) follow that same precedence/export path into
  `models.reasoning` and the rendered agent pod.
  The embed-input bound `EMBED_MAX_INPUT_CHARS` (1000..1000000; unset keeps
  the Settings 0 = unbounded) takes the same path through `model_config.embedding_overrides` into
  `models.embedding.maxInputChars`. That one value renders into the agent
  Deployment and the ingest Job alike, because it decides which inputs are
  refused, and it is never scoped to one pod. After changing it, run
  `airgap:deploy` and then `airgap:ingest`: an ingest run alone leaves the
  deployed agent on its previous value.
  The agent checks the dense query text, which is the default 92-character
  `dense_query_prefix` plus the query. At 1000, a query of 909 to 2000
  characters (`query_max_chars`) therefore gets the explicit embed-bound
  refusal instead of being embedded.
  `model_config.reasoning_overrides` enforces the existing Settings integer bounds,
  the `low/medium/high/xhigh` effort domain, `LLM_REASONING_EFFORTS` membership
  of both efforts (explicit or default) and strict streaming booleans; chart
  schema also enforces these types and ranges for direct Helm callers, whose pod
  then refuses non-member efforts at Settings startup. The shipped effort is
  `medium` on both routes: it is the
  `Settings` default, the `model_config` mirror and the explicit chart values
  `reasoningEffortSimple/Complex`, so a rendered pod always carries it unless the
  operator selects another. `xhigh`
  needs an application build that supports it. Unset/empty operator values omit
  the new pod env entries, preserving application defaults; explicit zero
  thinking reserves and streaming false remain present. These are application
  settings, not an inference-server reconfiguration: the operator must align
  them with the served model window. Existing UI, condensation and rerank
  selections keep their previous defaults and interpretation. Render/precedence
  evidence lives in `test_map_values.py`, `test_helm_chart_contracts.py` and
  `test_airgap_deploy_sh.py`; live model/deployment acceptance stays separate.
- **Maintenance rule:** `scripts/airgap/operator_keys.py` (stdlib-only,
  `python3 -I`-safe) is the single key registry for all operator keys. Every
  key entry declares its name, section, type, default, bounds/allowed values,
  one-line description, and surfaces. `OPERATOR_ENV_KEYS` in
  `scripts/airgap/common.sh`, the `TASK_OP_KEYS`/`TASK_*` bridge in
  `taskfiles/airgap.yml`, `airgap.env.example` key lines/sections, and
  `tests/fixtures/extension-surface.json` are sync-tested against the registry
  (`python3 -I scripts/airgap/operator_keys.py --check` and
  `tests/test_airgap_operator_config.py`). The extension-surface check builds its chart values
  from the mapper's output, so a value removed from `values.yaml` alone is caught by the chart
  contract test that pins the defaults (`tests/test_helm_chart_contracts.py`), not by that check. `common.sh`'s `export_operator_env`
  exports every non-empty `OPERATOR_ENV_KEYS` entry before invoking
  `model_config.py` or `map_values.py`, so file-only `airgap.env` assignments
  cannot be dropped by a hand-maintained export list.
- **Inspecting and checking operator config (`airgap:config`):**
  - `sh scripts/tools/run-task.sh airgap:config -- show` prints the effective
    configuration (same CLI/env > file > preset > default precedence as every
    stage), grouped by registry section and marking each key as `[default]`,
    `[set (file)]`, or `[set (env)]`. Secret-reference keys print the Secret
    name only (`(secret-ref)`); sensitive credentials (such as
    `TRACE_QUERY_PASSWORD`) print `<redacted>`, so the output is safe to paste
    into a receipt.
  - `sh scripts/tools/run-task.sh airgap:config -- check` checks for unknown
    keys in `airgap.env` (with "did you mean" suggestions), type and bound
    violations, mutually exclusive settings (such as `CHAT_CONDENSE_ENABLED`
    with `CHAT_FOLLOWUP_ANCHOR_ENABLED`), deprecated/retired keys, forbidden
    plaintext gateway keys, and process-env-only overrides set in the file. It
    emits fixed messages only (receipt-safe) and exits nonzero on errors.
    `airgap:validate` runs `config check` as a non-fatal warning first; run
    `airgap:config -- check` explicitly before `airgap:validate` when editing
    `airgap.env`.
- The plaintext gateway-key guard (`LLM_API_KEY`, `EMBED_API_KEY`,
  `RERANK_API_KEY`, `CONTEXT_LLM_API_KEY`) scans the operator file text before it
  is sourced (any `export`/`readonly`/`declare`/chained form) and rejects any
  such variable whose sourced value differs from the caller's environment, so
  no shell syntax can smuggle a key in. Process-environment keys for
  `local:ask` stay allowed.
- Task discovery never loads private env files. Air-gap tasks bridge only
  caller-set operator values to `common.sh`; CLI assignments win over the
  caller environment before that script applies its precedence rule.
  `sh scripts/tools/run-task.sh airgap:dryrun` executes the pipeline with
  fixed stand-ins for its declared dry-run inputs, including the fake Open WebUI
  site inputs (`charts/mainframe-rag/ci/`), so Open WebUI renders on. Other operator keys still
  follow `common.sh`; inspect that owner before supplying private config.
  Task `--dry` only previews commands and is not rendering evidence. Render
  custom values through `airgap:pipeline AIRGAP_DRYRUN=1` or the scripts with
  explicit environment.

## 3. Render pipeline

Qdrant deploys separately from `charts/qdrant-1.19.2.tgz`; the first-party
application chart uses the verified checkout. Both render offline with
checksum-pinned Helm 4.3.0. The packaging-selected PR job in
[the workflow](../.github/workflows/e2e.yml) executes `artifacts:helm-lint` and
`artifacts:helm-render` with `charts/qdrant-openshift.values.yaml`, the same
production-values owner deploy uses. Generated Secret data stays in
runner-temporary render output, outside logs/artifacts. First-party render
checks remain separate; Qdrant dry-run only prints upgrade argv.
Deploy reads every deployed registry image before mutation, including
`--skip-load` and standalone paths (see [image identity](#image-identity-across-archive-and-registry-formats)).
Deploy and pack require exactly one `charts/qdrant-*.tgz`. For live deploy
with a reachable packed `MANIFEST.txt`, its archive sha256 must match
`chart_sha256`; mismatch/missing fields fail closed before release commands.
Dry-run, and a no-MANIFEST run under the connected opt-out (see the
executing-checkout guard below), report "not release-verified".
`airgap.env` remains the only operator configuration owner. After `common.sh`
resolves precedence and validates inputs, `map_app_values` exports the declared
non-secret inputs to the deterministic serializer in `map_values.py`.

`airgap:deploy` writes `dist/mainframe-rag-release-values.yaml`, runs Helm
schema/lint/template checks, checks the rendered read-only serving credential,
and verifies selected Secret keys and resource ownership before either release
is mutated. It then upgrades Qdrant and the application separately. The app
release never owns an ingest Job, corpus PVC or Qdrant resource. Generated
values/manifests are ignored evidence, not a manually editable configuration
surface. All Kubernetes env scalar values are strings, including all-digit
SHAs and revisions containing YAML-significant characters. The schema preserves
positive operator dimensions and worker counts without introducing the shadow
chart's former 4096-dimension or 32-worker ceilings.

`airgap:ingest` writes `dist/mainframe-rag-ingest-values.yaml` and explicitly
renders the Job and external ingest-work PVC using `--show-only`. The scratch
claim is created only if absent; failed reads stop the operation. The existing
Job is deliberately deleted/replaced, waited for, and diagnosed by shell.
Ingest has no Helm hook and no automatic upgrade execution. Existing worker,
publication, retirement validation and `/work/inventory.jsonl` lock semantics
remain unchanged. Route configuration is not needed to render an ingest Job.

Compatibility and lifecycle decisions:

- Retired console Route (ADR-0018). No Route reaches the agent: the chart
  renders no `rag-agent` Route or ServiceAccount, no oauth-proxy sidecar and
  no Service port 8443 or serving-cert annotation. `AGENT_ROUTE` is a retired
  `airgap.env` key: any non-empty value makes validate and deploy refuse before
  any cluster call. The chart schema refuses `route.enabled` and
  `images.oauthProxy`, and `map_values.py` refuses release values that set
  them. `validate.sh` and `deploy.sh` share one preflight (`common.sh`,
  `check_route_exposure.py`). Every Route in the namespace is listed before
  mutation (a deployer that cannot list Routes fails closed): any Route other
  than the owned `rag-openwebui` Route whose backend or `alternateBackends` is
  the agent, a Qdrant or the feedback Service is refused, and so is a
  `rag-agent` Route the release does not own. A chart-owned `rag-agent` Route
  is deleted before the first release mutation, so a failed rollout keeps no
  known path to the agent. After a successful rollout deploy deletes the
  service-CA serving Secret `rag-agent-tls` only when its
  `service.beta.openshift.io/originating-service-name` annotation is
  `rag-agent` and the Service no longer requests it; another Secret of that
  name stays with a notice, and a Service still requesting it fails the deploy
  with the command to run. Deploy never deletes the operator's cookie Secret
  `rag-agent-oauth-cookie`: while the live `rag-agent` Deployment or a pod mounts it
  (the first upgrade, or a retry after it failed) validate and deploy pass and deploy prints the delete
  command after the rollout, since a rollback to the previous bundle needs it.
  Once no release mounts it, validate and deploy refuse until it is deleted;
  an unreadable check refuses too. Procedure:
  [upgrading from a release with the agent Route](install_and_ops.md#442-upgrading-from-a-release-with-the-agent-route).
  Not covered here (site evidence): whether the agent ingress NetworkPolicy
  below is enforced for the unauthenticated 8080 port and not widened by site
  policies.

<a id="agent-networkpolicy"></a>
- Agent ingress NetworkPolicy (**default on**, a maintainer-approved
  default change). The chart renders `NetworkPolicy/rag-agent-ingress` unless
  `AGENT_NETWORK_POLICY=false` (strict boolean; `networkPolicy.enabled`). It
  selects only `app: rag-agent` pods and only `Ingress` (Qdrant, OpenObserve, the
  ingest Job and all egress are untouched; the OpenObserve egress-deny policy
  is a separate object that this toggle does not disable). Rules: pods of the release
  namespace reach 8080; no router rule exists (no Route reaches the agent);
  with `METRICS_ENABLED=true` the monitoring namespaces
  (`policy-group: monitoring` or namespace
  `openshift-user-workload-monitoring`) reach 8080, whether or not the chart
  ServiceMonitor is deployed, except while z/OS dataset reads are on
  ([D3(c) amendment](#zos-read-deploy)); each namespace in
  `AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES` (comma-separated DNS-1123 labels,
  no spaces or repeats, empty by default, matched by
  `kubernetes.io/metadata.name`) reaches 8080 only. Anything else, including
  another namespace calling `rag-agent:8080` such as an out-of-namespace MCP
  server, is denied until listed or the policy is disabled. A malformed
  selection, or a list with the policy disabled, fails before any mutation.
  Kubelet probes are expected to be unaffected
  (pod readiness after the policy is site acceptance). Missing platform labels
  show as failed scrapes while pods stay Ready;
  `AGENT_NETWORK_POLICY=false` is the opt-out. The policy is
  a member of the fixed ownership inventory (`check_app_ownership.py`), so the
  next ordinary deploy adopts its own policy; disabling it makes Helm remove the
  owned object with the release upgrade (no extra cleanup entry). Not proven by
  this repository, and site-gated: CNI enforcement, the platform
  label on the monitoring namespaces, denial from another namespace
  (service and pod IP), and coexistence with site policies. NetworkPolicies
  are additive, so a site allow-all or broad allow policy that also selects the
  agent pods voids the restriction; a site default-deny is not satisfied by
  this policy for Qdrant or OpenObserve.

- Open WebUI docs front end (ADR-0007, ADR-0008, **default on**): `OPENWEBUI_*`
  keys, validated by `model_config.openwebui_config` before any mutation, render the
  objects, Route checks and Pipe install described in
  [Docs front end](#docs-front-end). Unset means on and, while a required site input is
  missing, the deploy and the chart render refuse; `OPENWEBUI_ENABLED=false` opts out and
  renders nothing.

- Splunk team-tool gateway (ADR-0015, **default off**): `SPLUNK_GATEWAY_*`,
  `TEAM_TOOLS_GROUP_ID` and `TEAM_MODEL_EGRESS_*` keys render the gateway objects and the
  Open WebUI registration described in [Team tools: Splunk gateway](#splunk-gateway-deploy).
- GitLab team-tool gateway (ADR-0014, **default off**): `GITLAB_GATEWAY_*` keys, with the
  same `TEAM_*` keys, render the gateway objects and a second Open WebUI tool server
  described in [Team tools: GitLab gateway](#gitlab-gateway-deploy).

<a id="feedback-service"></a>
- Answer-feedback service (ADR-0005, **default off**). With
  `FEEDBACK_ENABLED=true` the application release renders `StatefulSet/rag-feedback`
  (one replica, the agent image started as
  `python3 -m uvicorn --factory mainframe_rag.feedback.service:app_from_env`, one
  worker; no Qdrant, model, gateway or OTLP settings and no ServiceAccount token),
  the standalone claim `PersistentVolumeClaim/rag-feedback-data`
  (`FEEDBACK_STORAGE_SIZE`, default 10Gi, RWO on `STORAGE_CLASS`, never NFS,
  `helm.sh/resource-policy: keep`), a ClusterIP `Service/rag-feedback` (never a
  Route: the Route exposure preflight treats it as protected whether or not the
  feature is on) and `NetworkPolicy/rag-feedback-ingress`. The agent Deployment
  then gains `FEEDBACK_ENABLED=true`, `FEEDBACK_URL=http://rag-feedback:8080` and
  `FEEDBACK_API_KEY`. When off, nothing is rendered and the default render is
  unchanged byte for byte.
  - **Secret.** `FEEDBACK_SECRET` names an operator-created Secret with data key
    `service-token`, the bearer token the service reads as
    `FEEDBACK_SERVICE_TOKEN` and each agent pod as `FEEDBACK_API_KEY` (never a
    chart value; the chart renders no Secret). `validate.sh` and `deploy.sh` check
    that the key exists, without reading it, before any mutation. Rotation:
    replace the Secret value, then restart the StatefulSet and the agent
    Deployment; a mismatch shows as agent `feedback_record status=401` warnings
    and `rag.feedback.records{outcome="failed"}`, never as an answer failure.
  - **Network.** Policies are additive and a pod selected by none is open to the
    namespace network, so the content store has its own policy. Data peer: pods
    labelled `app: rag-agent` of this namespace on 8080 only (not the ingest Job,
    debug pods or `AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES`). With
    `METRICS_ENABLED=true` the monitoring namespaces (same two selectors as the
    agent policy) may also reach 8080; `/metrics` and every data route still
    require the bearer token, and the chart ServiceMonitor `rag-feedback`
    (same decision as the agent's) scrapes with that token. Because the bearer
    token would otherwise be the only control, `FEEDBACK_ENABLED=true` with
    `AGENT_NETWORK_POLICY=false` is refused before any mutation (and by the chart
    at render). Egress is untouched: a site that default-denies egress must allow
    agent to `rag-feedback:8080`.
  - **Purge.** The service purges its own retention window
    (`FEEDBACK_RETENTION_DAYS`, default 180, 1..3650): 30 s after start, then
    every 24 h, with `wal_truncated: false` and errors retried at 60/300/900 s
    then hourly ([agent.md](agent.md#answer-feedback)). Outcomes are on the
    bearer-protected `/metrics`; the suggested alert
    (`time() - rag_feedback_purge_last_success_timestamp_seconds > 2 * 86400`)
    is platform-owned and not shipped.
  - **Lifecycle.** The pod runs the same image as the agent, so every release
    restarts it; records sent meanwhile are dropped and counted and ratings
    return `feedback_unavailable` (ADR-0005). The deploy waits for
    `statefulset/rag-feedback` and, on the release path, binds that StatefulSet
    to the verified agent digest after rollout. All five objects
    (`StatefulSet`, `Service`, `PersistentVolumeClaim`, `NetworkPolicy`,
    `ServiceMonitor`) are in `check_app_ownership.ALLOWED`, so the next ordinary
    deploy adopts its own objects. **Disabling** removes the workload, Service,
    policy and monitor with the release upgrade (no cleanup entry) but keeps the
    claim: **nothing purges while the service is off, so question and answer
    text stays on the volume past the retention window until the operator
    deletes the claim** (`oc delete pvc rag-feedback-data`, an explicit action;
    no deploy path ever deletes it, and retiring the feature for good means
    deleting it). **Re-enabling** adopts the retained claim and the first
    scheduled purge, 30 s after start, removes whatever aged out meanwhile.
  - **Backups.** A CSI snapshot of the claim, or SQLite's online backup API run
    inside the pod and copied out, contains question and answer text: store it
    with the claim's protection and expire it no later than the retention
    window, otherwise purged text survives in the backup. A restore can bring
    back records and ratings made after the backup; the startup purge re-expires
    anything past the window. Portable export/import:
    [install and operations](install_and_ops.md#exporting-and-importing-feedback-records-adr-0005).
  - Sizing is unmeasured: 10Gi, 50m/64Mi requests and 250m/256Mi limits are the
    maintainer's accepted starting defaults; measure real bytes per
    record before relying on them. Not proven by this repository, and site-gated:
    CNI enforcement of the feedback policy and denial from another
    pod, RWO claim binding and restricted-v2 group write on the site storage
    class, expansion and reclaim policy, snapshots, the bearer-authenticated
    scrape and monitoring-namespace labels, and the site egress policy.
  - Rater attribution is deferred (D5): ratings are stored anonymously.

- `check_app_ownership.py` accepts only the fixed first-party resource inventory
  in the selected namespace. Existing unmanaged Kustomize resources can be
  adopted with Helm's `--take-ownership`; another release, namespace, deployment
  manager or controller owner fails preflight. The refusal names the object it
  judged (apiVersion, kind, name; never values), for example
  `refused (application resource belongs to another Helm release: v1 ConfigMap/rag-openwebui-proxy)`.
  Every object the chart renders must be in that inventory, or the deploy after
  the one that created it is refused; a test feeds the full render back as the
  live inventory. Operators must serialize
  deployment operations in that namespace; this read-before-write check is
  not a distributed lock. Adoption changes management metadata, not authorization.
  Application installs/upgrades explicitly use `--server-side=false` to preserve
  client-side apply during migration. Helm 4's default server-side apply can
  adopt unchanged legacy objects but then conflict with `kubectl-client-side-apply`
  on the next image update. Use the same flag for application rollbacks; do not
  force conflicts or replace resources to bypass ownership checks.
- The first adoption also inventories disabled legacy optional objects using
  cluster API discovery. Discovery/read/ownership failures stop before either
  release changes. Once selected workloads are ready, deployment deletes only
  the checked legacy Jaeger leftovers (Jaeger is retired), the retired console Route/ServiceAccount
  (always inventoried, ADR-0018) and ServiceMonitor. This covers objects absent from the first Helm release's
  history. The cleanup inventory never permits a PVC.
- The one exception is a disabled ServiceMonitor read that returns
  `Forbidden`. OpenShift's namespace admin role has no `monitoring.coreos.com`
  rights, so this read is a notice: a leftover ServiceMonitor is not checked or
  removed, and deploy continues. A ServiceMonitor is metrics-only and never an
  exposure path, and that identity could not remove one anyway. Any other read
  failure, and every Route, Jaeger and ServiceAccount read failure, still stops
  before mutation.
- Disabled optional workloads, Routes and monitors are removed on upgrades of
  the Helm release. The OpenObserve PVC has `helm.sh/resource-policy: keep`: disabling
  tracing or removing the app release retains its data. Re-enabling tracing
  reuses that claim; moving to an external collector sets the destination in
  the same release that removes the backend, and the backend objects are
  deleted only after the rollout; neither application rollback nor uninstall rolls back data.
- `PULL_SECRET` and `GATEWAY_API_KEY_SECRET` remain DNS-subdomain names and
  Secret references. An absent pull Secret renders `imagePullSecrets: []` for
  first-party pods and `imagePullSecrets=null` for Qdrant. An absent gateway
  Secret omits key env entries. Selected refs require nonempty keys before
  mutation: by default agent `llm/embed/rerank-api-key`, ingest
  `embed/context-llm-api-key`, pull `.dockerconfigjson`.
  With `GATEWAY_API_KEY_SECRET_KEY` set, every model leg references that one
  data-key name instead, and deploy/ingest check that selected key. It requires
  `GATEWAY_API_KEY_SECRET`; neither setting contains credential material.
  No key values enter generated files or logs. Plaintext gateway key settings
  remain rejected by `enforce_product_rules`.
- `GATEWAY_CA_CONFIGMAP` remains a reference to `ca-bundle.crt`, mounted only
  in application containers. With Open WebUI on, deploy reads the public namespace
  Service CA into generated values and Helm reconciles the `rag-openwebui`
  reencrypt Route, including an existing Route's CA/timeout
  (`route.destinationCA`, `route.timeoutSeconds`); its namespace and
  operator Secrets must exist first. Dry-run uses an explicit `ROUTE_DESTINATION_CA_FILE`.
- Qdrant's tag still strips `-unprivileged` before the upstream chart appends it.
  Snapshot class falls back to `STORAGE_CLASS`. Rehearsal-only sizing inputs
  (`QDRANT_STORAGE_SIZE`, `QDRANT_EXTRA_VALUES`, `QDRANT_TAG`, `INGEST_WORK_SIZE`,
  `INGEST_EXTRA_PATCH`) retain their existing precedence and never change the
  production defaults. The last remains a client-side CI-only Job patch.
  `QDRANT_EXTRA_VALUES` and `INGEST_EXTRA_PATCH` are CI-rehearsal overrides:
  the scripts refuse them unless `CI_REHEARSAL=1` is in the caller's process
  environment (an `airgap.env` assignment never counts; never set it in the
  air gap). Even then the patched ingest Job may differ from the render only in
  container `resources` (no image, env/hash mode, security context, volume,
  sidecar or identity change), and the Qdrant release is rendered with
  `helm template` and refused unless it is private and hardened (no
  Ingress/Route, ClusterIP Services only, API-key Secret present, no host
  namespaces or hostPath, non-privileged read-only-root containers, the verified
  registry image) before any `helm upgrade`. The container check is an
  allowlist: no added capabilities and `drop: [ALL]`, `runAsNonRoot` with no UID 0,
  no `hostPort`, host namespaces or RBAC objects, and only the chart's own
  ServiceAccount. `CI_REHEARSAL` is captured read-only before the operator file
  is sourced, so the file cannot forge it.
- **Site sizing keys.** A quota-bound site fits the release with these
  `airgap.env` keys, not with the CI-only overlays. Unset keeps the shipped
  default, so the default render is unchanged. Qdrant:
  `QDRANT_DATA_SIZE` (`persistence.size`), `QDRANT_SNAPSHOT_SIZE`
  (`snapshotPersistence.size`), `QDRANT_CPU_REQUEST`, `QDRANT_MEMORY_REQUEST`,
  `QDRANT_CPU_LIMIT`, `QDRANT_MEMORY_LIMIT` (`resources.{requests,limits}`).
  Ingest Job (`ingest.resources`): `INGEST_CPU_REQUEST`, `INGEST_MEMORY_REQUEST`,
  `INGEST_CPU_LIMIT`, `INGEST_MEMORY_LIMIT`. Agent container
  (`resources.agent`):
  `AGENT_CPU_REQUEST`, `AGENT_MEMORY_REQUEST`, `AGENT_CPU_LIMIT`,
  `AGENT_MEMORY_LIMIT`. The agent defaults (requests 250m/512Mi, limits
  2 CPU/2Gi) come from a load measurement: concurrent image chats
  hold about 45 MiB each, and 512Mi was OOM-killed at 16 of them. A site
  whose quota cannot take the larger limits sets these keys. Agent memory is
  sized per replica (one pod: 512Mi request, 2Gi limit). The namespace needs
  `replicaCount` x that, plus one surge pod during a rolling update: the agent
  Deployment sets no `strategy`, so the Kubernetes default applies
  (RollingUpdate, 25% max surge rounded up, 25% max unavailable rounded down),
  which at 3 replicas adds one pod and removes none. At the defaults that is
  3 x 2Gi = 6Gi of memory limits (8Gi during a rollout) and 3 x 512Mi = 1.5Gi
  of requests (2Gi during a rollout). Splunk gateway
  (`teamTools.splunk.resources`, [Splunk gateway](#splunk-gateway-deploy)):
  `SPLUNK_GATEWAY_CPU_REQUEST`, `SPLUNK_GATEWAY_MEMORY_REQUEST`,
  `SPLUNK_GATEWAY_CPU_LIMIT`, `SPLUNK_GATEWAY_MEMORY_LIMIT`, validated like the
  agent keys. The defaults (requests 50m/128Mi, limits 500m/512Mi) are not
  measured yet. Enabling the gateway adds one such pod to the namespace quota,
  with no surge pod: its Deployment uses `Recreate`. GitLab gateway
  (`teamTools.gitlab.resources`, [GitLab gateway](#gitlab-gateway-deploy)): the
  `GITLAB_GATEWAY_*` twins of those four keys, the same unmeasured defaults and the
  same one pod without a surge. z/OS FTP bridge
  (`zosRead.resources`, [z/OS reads](#zos-read-deploy)): `ZOS_BRIDGE_CPU_REQUEST`,
  `ZOS_BRIDGE_MEMORY_REQUEST`, `ZOS_BRIDGE_CPU_LIMIT`,
  `ZOS_BRIDGE_MEMORY_LIMIT`, validated like the agent keys; the defaults
  (requests 50m/128Mi, limits 500m/512Mi) are not measured yet.
  `ZOS_READ_ENABLED=true` adds one such pod (`rag-mcp-ftp`, 1 replica) to
  the namespace quota, with no surge pod: its Deployment uses `Recreate`.
  The ingest Job adds one pod (`INGEST_*` keys above; defaults requests
  4 CPU/8Gi, limits 16 CPU/32Gi) while `airgap:ingest` runs: corpus
  additions and maintenance runs (re-ingest, retirement), never during the
  upgrade's rollout: `airgap:deploy` renders the release without the Job,
  and the pipeline's optional ingest stage (`CORPUS_PVC` set) starts only
  after `airgap:deploy` has waited for the rollout. A quota fit
  sized only for the release and its rollout surge therefore refuses the
  Job: the quota must also take the running release plus the ingest pod
  (run an ingest outside a rollout, or size the quota for both). Where the
  quota cannot take the defaults, lower the four resource keys; a lower CPU
  limit slows the ingest, and `INGEST_WORKERS` is used as given. A refused
  Job stops `airgap:ingest` early with a fixed message
  (see [ingest wait](#ingest-quota-refusal)).
  Worker count and scratch size are
  `INGEST_WORKERS` and `INGEST_WORK_SIZE`. `EMBED_REQUEST_MAX_CHARS` (48000)
  and `EMBED_REQUEST_MAX_INPUTS` (16) bound each dense embed request the Job
  sends: lower them when the gateway's backend timeout cuts embed
  requests (a 504), since more workers share the same embedder.
  `EMBED_REQUEST_STREAMS` (1, 1..16, a [site tunable](#site-tunables) of the
  Job) is how many dense embed requests each worker keeps in flight; the
  endpoint then sees up to `INGEST_WORKERS` times that many. At 1 (the
  default, and unset) each worker sends one at a time, as before. It changes
  no vector, chunk identity or rules version, so it needs no re-embed; raise
  it only as far as the embedding endpoint and the gateway take the load.
  `EMBED_TIMEOUT_S` (60, 10..600 s, up to three decimals) and
  `QDRANT_INGEST_TIMEOUT_S` (120, 30..600 s) set the Job's embed read timeout
  and Qdrant client timeout; the agent's embed timeout is not keyed.
  The generations Job (list, dispose-snapshots) also takes
  `QDRANT_INGEST_TIMEOUT_S`. It never embeds, so the `EMBED_*` ingest keys
  do not render there.
  These are operator bounds inside the unbounded Settings fields, enforced by
  preflight, the mapper and the chart schema; unset renders nothing. CPU is whole/decimal cores or
  millicores (`500m`); memory and sizes need a Ki/Mi/Gi/Ti unit. Each value is
  validated before any change; a limit below its request (or below the default
  request when only the limit is set) is refused, and diagnostics never echo the
  value. The specific size keys win over `QDRANT_STORAGE_SIZE`. A StatefulSet's
  volume claim templates are immutable: before any change `deploy.sh` reads the
  existing Qdrant StatefulSet (read-only) and refuses when the rendered
  data/snapshot sizes differ from it, so keep the creation-time sizes in the
  file and grow a volume with `oc patch pvc` (`check_qdrant_volumes.py`).
  `QDRANT_EXTRA_VALUES` and `INGEST_EXTRA_PATCH` set outside `CI_REHEARSAL=1`
  refuse with a message naming these keys. These keys follow the
  [precedence rule](#2-environment-precedence) and the Task bridge like every operator key.
- **Agent runtime defaults.** The
  chart runs 3 agent replicas (`replicaCount`; no operator key) and sets
  three glibc allocator variables on the agent container (measured: peaks
  about 25% lower, idle memory back near startup after bursts):
  - `MALLOC_ARENA_MAX=2` caps the per-thread malloc arenas at two, so idle
    arenas do not each hold freed memory.
  - `MALLOC_TRIM_THRESHOLD_=131072` returns free heap top memory to the OS
    once more than 128 KiB is free, instead of keeping it.
  - `MALLOC_MMAP_THRESHOLD_=131072` serves allocations of 128 KiB and more
    (base64 image payloads) with `mmap`, released to the OS on free.

  The agent livenessProbe (`/livez`, period 20 s, 3 failures) has a 3 s
  timeout: a CPU-throttled agent answered in up to about 1 s, the Kubernetes
  1 s default.
- `deploy.sh` validates every operator string that becomes a Helm value before
  rendering (`STORAGE_CLASS`/`SNAPSHOT_STORAGE_CLASS`: DNS-1123 name,
  `QDRANT_RELEASE`: DNS-1123 label, `QDRANT_TAG`: image tag,
  `QDRANT_STORAGE_SIZE`: positive quantity with a Ki/Mi/Gi/Ti unit, `INTERNAL_REGISTRY`:
  `host[:port][/path]`) and passes them with `--set-string`, so a comma or `=`
  can never become a second chart value.
- Rollout waits remain Qdrant 600s, agent 300s and, with the bundled backend, OpenObserve and otelcol 120s each
  (the Splunk gateway, when enabled, 330s: its startup probe allows 300s for the start-up backend check), with bounded
  diagnostics on failure. Explicit ingest keeps its existing wait/diagnostics.

- The Qdrant service URL is derived as plaintext
  `http://<QDRANT_RELEASE>:6333` (in-cluster DNS). The `<release>-apikey`
  secret name follows `QDRANT_RELEASE` — renaming the release without a
  reinstall orphans the agent/ingest key references (and reinstalls
  rotate the key: roll the agent afterward).
- Qdrant credential separation: the chart stores two keys in
  `<release>-apikey` — full-access `api-key` and read-only
  `read-only-api-key`. The serving agent wires `QDRANT_API_KEY` to the
  read-only data key; ingest keeps the full-access one. Serving reads
  (query/search, collection info/exists, snapshot listing, `/readyz`)
  all succeed under the read-only key; mutations 403 and unknown keys
  401 (pinned by `tests/test_qdrant_auth.py` against the vendored image).
  Deploy and ingest preflight fail closed when the rendered manifests
  reference the wrong key (`check_agent_qdrant_key` /
  `check_ingest_qdrant_key` in `common.sh`); `sh scripts/tools/run-task.sh airgap:validate`
  pins the same contract on the chart template sources. Key values never appear
  in manifests, logs, or test output — only Secret names and data keys.
- Qdrant key rotation (chart-native): the chart generates both keys with
  `randAlphaNum 32` and reuses the existing Secret across `helm upgrade`
  while it exists. To rotate: `kubectl -n $NAMESPACE delete secret
  <release>-apikey`, re-run the Helm release step (`sh scripts/tools/run-task.sh airgap:deploy`
  regenerates both keys on upgrade), then `rollout restart` the agent
  Deployment and re-run ingest consumers so every pod picks up the new
  Secret revision. Verify with a real search (smoke) plus a revoked-key
  probe: the old key must 401 while the corpus (PVC-backed points) is
  untouched. Do not render with `helm template --dry-run` and apply the
  result: without cluster access the chart's Secret lookup misses and
  every render mints fresh random keys. In a namespace under Argo CD
  ([ADR-0016](adr/0016-argo-cd-pinned-to-signed-release.md) D4, proposed)
  the chart renders no key Secret: a bastion task creates and rotates it,
  followed by an explicit restart.
The published-bundle Kind lifecycle lane uses the same chart and values
mapper for A/A/B/failed rollout/recovery A/B/redeploy A. It checks admitted
fault injection, serving smoke and PVC identities. Independent rendered behavior
is checked by `tests/test_helm_chart_contracts.py`; producer round trips and
preflight/lifecycle behavior remain in the mapper and air-gap suites. The
retired parity oracle's coverage mapping is in [testing](testing.md#helm-coverage).
Helm rendering and Kind do not prove OpenShift or actual internal-site
qualification. Record unexecuted checks as not run in the candidate review;
they do not authorize production promotion.

## 4. Signing and provenance

The connected host packs one tarball: git bundle, Qdrant + OpenObserve
+ otelcol-contrib + ingest + agent image archives ([image format](#bundle-image-format)), vendored chart, bootstrap script,
`MANIFEST.txt`, `PACKING_RECORD.txt`, digest enumeration, `THIRD-PARTY-NOTICES.txt`
([licensing](licensing.md); pack fails closed on an unrecorded dependency, image
digest or notice change, and bootstrap requires the member), the
[reference docs](#reference-docs) member `reference-docs.tar.gz`, offline signature,
and member checksums. Verify the tarball digest **before** unpacking, member
checksums **after**.

- Pack pulls (never builds) the app images from the registry tags of the
  checked-out SHA and fails closed on missing tags — pack only works on a
  green `main` SHA whose CI images exist. The owner is inferred lowercase
  from the git remote (GHCR 404s on uppercase). The git bundle pins HEAD
  explicitly so the air-gap clone lands on the packed SHA.
- `MANIFEST *_digest` lines are the archives' platform manifest digests (the
  manifest *list* pin resolves to one arch manifest when written, by
  construction) — the ref line carries the requested pin, the digest line
  carries the bundled bytes that load re-verifies. Confusing the two is the
  classic digest-mismatch false alarm.
- **One reader.** `scripts/airgap/release_facts.py` reads the two formats for every stage.
  `MANIFEST.txt` holds `key: value` lines: a line ends at a newline, and a fact is a key that
  occurs once. `SHA256SUMS` holds `<64 lowercase hex><two spaces><member name>` lines, each
  member once. A control character (U+0000 to U+001F, U+007F to U+009F), U+2028 or U+2029 in a
  MANIFEST line that is not blank, or anywhere in `SHA256SUMS`, refuses the file: another
  reader of the same bytes would end a line or a field there, or drop the character.
  Validate, load, deploy, ingest, the checkout guard and the release import ask the reader
  through `release_fact` in `common.sh` (it needs `python3`; the import says so when the host
  has none), and `scripts/gap/release.py` imports it; each prints its own fixed line, and a
  reader failure is a refusal, never a second parser. Readers left: `bootstrap.sh`, which runs
  before a checkout exists (`tests/test_airgap_release_facts.py` gives it and the reader the
  same files and requires the same verdict); `task_check_manifest` in
  `scripts/tools/task-artifact.sh`, which bootstrap and load source to compare the six
  `task_*` lines with the approved pin and whose bytes are a dev kit key input;
  `scripts/release_archive.py`, which runs on the connected side only, checks a whole signed
  bundle before it stores or after it fetches one and hands no fact to a stage; and the
  packed-bundle checks of `.github/workflows/e2e.yml`. `pack.sh` writes both files.
- <a id="bundle-image-format"></a>**Image format.** Image members are
  `oci-archive` tars under the unchanged member names (`qdrant-image.tar`,
  `app-<role>-<SHA>.tar`, ...), and the signed MANIFEST declares
  `image_format: oci-archive`. Pack copies with `skopeo copy --preserve-digests`,
  so each archive holds the registry's platform manifest, config and compressed
  layer blobs byte-for-byte: no conversion, no recompression (third-party layers
  keep their upstream gzip; app layers keep the gzip the factory pushed). Each
  `*_digest` therefore equals the upstream platform manifest digest (for a
  manifest-list pin, the amd64 entry of that list), and `*_config_digest` the
  upstream config. Pack, load and the SBOM inventory read each archive through
  `image_manifest.py` (`oci-layout` version, an `index.json` naming exactly one
  single-image manifest, and every manifest, config and layer blob present once
  with its descriptor's size and sha256); a missing, shadowed or altered blob,
  a second image, or another format fails closed with a fixed message before
  signing (pack) or before any push (load). Load refuses any `image_format`
  other than `oci-archive` before its `IMAGE_SHA` check, so a bundle never
  mixes formats.
- Rollback across the format change: a bundle packed before the `oci-archive` format (for
  example release `d53595e`) has docker-archive members and no
  `image_format` line. This release's `load.sh` refuses it with the fixed
  message "bundle image format is not oci-archive ..."; load it as before with
  that release's own `bootstrap.sh` and `load.sh` in a separate workspace
  ([rollback](install_and_ops.md#42-transfer--automated-bootstrap)). Its
  checkout-identity guard would refuse mixing it with this checkout anyway.
- Bastion prerequisites for `oci-archive`: skopeo ignores `TMPDIR` when it
  unpacks an `oci-archive` and uses `/var/tmp` unless the global `--tmpdir`
  flag is given. Where only a work directory is writable, put
  `--tmpdir /work/tmp` in `SKOPEO_ARGS` (for example
  `SKOPEO_ARGS="--authfile /work/auth.json --tmpdir /work/tmp"`); `load.sh`
  refuses before the first push unless that directory exists, is writable and
  has room for the largest member (at least 0.3 GB).
- Bastion load, as run at the site on 2026-11-03 (release 2cd8f67d):
  - Create every registry repository a release adds (compare its
    `images.txt` with the registry) and give the push robot Write on it
    before `airgap:load`; the push of a missing repository fails.
  - Set `SKOPEO_ARGS` uncommented in `airgap.env`, for example
    `SKOPEO_ARGS="--dest-cert-dir /work/registry-ca --dest-authfile /run/mfr-session/private/auth.json --tmpdir /work/tmp"`
    (registry CA, session credential, work tmpdir).
  - In every new bastion shell, run `. /run/mfr-session/private/env` first.
  - The bastion and dev kit images have no text editor: prepare
    `airgap.env` and notes outside and copy them in.
- A site
  `containers-policy.json` passed with `--policy` that admits only the
  `docker-archive` transport must also admit `oci-archive` (same
  `insecureAcceptAnything` scope: bundle trust is the signed checksum list,
  not registry signatures). The internal registry must accept OCI image
  manifests (Qdrant's platform manifest is OCI; Docker registry 2.x and
  current Quay do). A registry that rejects OCI manifests makes skopeo convert
  the push to Docker v2s2: the manifest digest changes but the config blob
  does not (observed with skopeo 1.22.2 on the Qdrant member), so load's
  config read-back passes and prints the registry digest, which deploy pins;
  it differs from the MANIFEST digest. Load refuses the tag only if the
  config itself changed.
- Release-signing custody: CI holds the key only as an **environment**
  secret `SNEAKERNET_SIGNING_KEY` of the GitHub environment `release-signing`
  (maintainer setup: Settings > Environments > New; Deployment branches =
  selected branches `main`; Required reviewers = the maintainer; move the secret
  there and delete any repository-level copy, since a same-repo PR workflow can
  read repository secrets). `airgap-package` selects that environment only for a
  manual `workflow_dispatch` on `refs/heads/main` (the required reviewer
  approves it); only that run produces a signed, promotable bundle. Every
  other run, including the nightly `schedule` (so it needs no daily
  approval), uses the secret-free `branch-unsigned` environment, packs with an
  ephemeral key and records `signed: ephemeral`; such bundles are not
  promotable. `SNEAKERNET_KEY_TRUSTED=true` is exported only for that
  dispatch on `refs/heads/main`. `tests/test_airgap_pack_sh.py` pins this.
- `signed: true` appears only with a custodied key (`SNEAKERNET_KEY_TRUSTED`);
  rehearsal keys record `ephemeral`. The label is honesty, never a trust
  root. Trust roots, strongest first: a `SNEAKERNET_TRUSTED_PUB` obtained
  out of band (load/bootstrap refuse mismatches byte-for-byte), the
  published key fingerprint in `PACKING_RECORD.txt`, HTTPS download of the
  tarball. Without a pinned pubkey, verification is TOFU: it binds members
  together but proves nothing about *which* key signed. The executing-checkout
  guard below therefore requires `SNEAKERNET_TRUSTED_PUB` outside dry-run,
  so load, deploy, ingest, validate and retire-legacy never run
  on TOFU alone outside the connected opt-out described there.
- Load re-verifies the signature, then checksums, then the `IMAGE_SHA`
  against the manifest, then all six base image digests — and pushes under fixed
  names: `qdrant/qdrant:v1.19.2-unprivileged`,
  `openobserve/openobserve:v1.1.2`,
  `otel/opentelemetry-collector-contrib:0.160.0`,
  `qdrant-pdf-rag-ingest:<SHA>`, and `qdrant-pdf-rag-agent:<SHA>`; an older bundle's
  `oauth-proxy-image.tar` is never pushed. Full SHA only, never
  `latest` or short SHAs. `INSECURE_REGISTRY=true` disables TLS
  verify on the pack-pull side *or* the load-push side depending on which
  script reads it.
- Load then reads every pushed tag back from the registry (`skopeo inspect
  --raw`, reusing the registry-access options of `SKOPEO_ARGS`/`INSECURE_REGISTRY`)
  and refuses unless the stored manifest is a single image whose config digest
  and layer count equal the packed archive's, whose own manifest hashes to the
  MANIFEST `*_digest`. A tag that resolves to anything else (swapped, mirrored,
  not overwritten, unreadable) fails closed with a fixed message and no
  `Loaded N images` line. Each verified image prints
  `==> verified <ref>@<registry manifest digest>`; that digest is the immutable
  pin. With the registry's manifest bytes kept in the archive it normally equals
  the MANIFEST archive digest, but a registry may re-serialize, so identity is
  the config digest, never digest equality (see
  [image identity](#image-identity-across-archive-and-registry-formats)).
  Dry-run reads no registry and says so ("not release-verified").
  Load also requires each `<image>_config_digest` in the MANIFEST to equal its
  archive's image config before any push. Deploy and ingest repeat the registry
  read-back and render by digest (see the image identity section below).
- Executing-checkout guard (`common.sh::check_checkout_sha`, run by load,
  deploy, ingest, validate, `prove.sh` and `retire_legacy.sh`, before any cluster or
  Qdrant contact). Outside dry-run the checkout must be a
  verified signed release (ADR-0009 §1): a packed MANIFEST must be
  reachable, and:
  1. *MANIFEST authenticity.* The guard never reads a bare file. `SHA256SUMS`,
     `SHA256SUMS.sig` and `sneakernet-signing.pub` must sit next to it, and
     `SHA256SUMS` must list `MANIFEST.txt` exactly once with the file's real
     sha256 (checked first, so an edited `origin:` line is reported as an
     edit). The MANIFEST must declare exactly one release origin, byte for
     byte `origin: upstream` (written by `pack.sh`) or `origin: gap` (the gap
     pack, ADR-0009 §5); a missing, repeated or unknown origin is refused.
     The bundled key must then equal **the anchor for that origin**
     byte-for-byte, and the signature over `SHA256SUMS` must verify with it,
     which authenticates the origin line itself. The anchors are
     origin-tagged in `RELEASE_TRUST_ANCHOR_VARS`: `SNEAKERNET_TRUSTED_PUB`
     for `upstream` (required for an upstream bundle) and
     `SNEAKERNET_GAP_TRUSTED_PUB` for `gap`. So a gap-signed bundle that says
     `upstream`, an upstream-signed one that says `gap`, and a third key are
     each refused, and the origin printed in records is never a false label
     (like `signed:`, it is not a trust root on its own). Every configured
     anchor must be a readable plain file (not a link) outside the executing
     checkout and outside the bundle directory it verifies (an anchor is never
     supplied by the artifact it vouches for, so never a tracked
     `gap/records/*.pub`), and the two anchors must hold different keys
     (compared as keys, not bytes). Operators keep them in `/work/anchors/`
     on the bastion ([install and ops](install_and_ops.md#42-transfer--automated-bootstrap)).
     Nothing is cached: each live-stage run re-checks the files. Image
     archives stay load.sh's `sha256sum -c`; only this MANIFEST link is
     rechecked.
  2. *Identity.* HEAD must equal the packed SHA and no tracked file may differ
     from it, staged or unstaged (scripts, charts, Taskfile — the whole
     tracked tree).
  3. *No hidden edits.* `git diff` trusts the index, so any tracked file
     flagged assume-unchanged or skip-worktree (`git ls-files -v` tag other
     than `H`; sparse checkout sets skip-worktree) is refused, with or
     without an edit. An unreadable index is refused. Clear the flags with
     `git update-index --no-assume-unchanged/--no-skip-worktree`. The guard's
     git reads are pinned to the executing checkout and ignore replace refs
     and the caller's `GIT_DIR`, `GIT_WORK_TREE`, `GIT_INDEX_FILE`, object
     store, namespace and config variables; the rest of the stage
     keeps its environment.
  Refusals are fixed messages naming neither files nor contents; `git diff
  HEAD` lists edits. Untracked files (`airgap.env`, `dist/`, generated
  output) stay allowed, so site values belong in the untracked `airgap.env`.
  Nothing is reset or overwritten; after the cause is fixed the next run
  passes. A claimed release also fails closed when its identity cannot be
  established: an unverifiable MANIFEST or one without a `sha:`, a checkout
  git cannot resolve (a copied tree without `.git`), or bundle evidence with
  no readable `MANIFEST.txt` — so launching load/deploy/ingest/validate
  directly, setting `IMAGE_SHA` to the packed SHA, or deleting/forging
  `MANIFEST.txt` never bypasses checkout identity; rerun `bootstrap.sh` to
  restore it. *Bundle evidence* is `dist/SHA256SUMS`, or a `../SHA256SUMS`
  that names `MANIFEST.txt` (the documented unpack-next-to-the-clone layout
  that `find_manifest` and load.sh search; every packed bundle's list names
  it). An unrelated `../SHA256SUMS` that does not name `MANIFEST.txt` is not
  evidence, so connected development (under the opt-out below) in a directory
  beside such a file is not refused. Counting evidence can only make the guard refuse, never pass.
  A missing MANIFEST and a missing anchor are refused too, each with a
  fixed message naming the fix. Only dry-run still runs,
  printing "not release-verified" on stderr — never a release-verified
  result.
  *Connected opt-out.* `AIRGAP_UNVERIFIED_CHECKOUT=1` restores the pre-F1
  rules for connected developers and the connected CI and Kind lanes: no
  MANIFEST runs with the "not release-verified" notice, and without an anchor
  the signature check is TOFU (a configured anchor still pins the key for the
  declared origin); a reachable MANIFEST is still checked against HEAD and the
  tree, and one without an `origin:` line (packed before origin tagging) is read as
  `upstream` with a notice. It is read
  from the process environment only (an `airgap.env` assignment is ignored)
  and is refused with a fixed message unless `CI_REHEARSAL=1` is in the
  process environment too; any value other than `1` or unset is refused.
  Never use it in the air gap: gap rehearsals use signed gap releases.
  `bootstrap.sh` applies the same tracked-change and
  index-flag refusals to an existing workspace before copying artifacts into
  `dist/`. Not covered: edits to files the checkout does not track
  (`airgap.env` is operator config by design), and an anchor file that is
  itself replaced on the bastion. The guard runs from the bundle's own
  checkout, so a malicious bundle could carry its own lying guard. Upstream
  bundles are checked before anything runs by the Windows anchor bootstrap.
  A gap bundle is verified by the installed release's code before promotion
  (`scripts/gap/release.sh verify`, ADR-0009 §5, F6), and no candidate code
  runs while it is packed, signed or verified: there is no build step, so
  nothing from the candidate can write the anchor files, `airgap.env` or an
  operator workspace on `/work`
  ([gap release runbook](runbooks/gap-release.md)).
- *Gap release stage.* After the guard above, load, deploy, ingest
  and retire_legacy run a bundle whose authenticated origin is `gap` (in
  dry-run: whose MANIFEST says so, read with the same origin rules) only in a
  stage the process environment declares (`check_gap_release_stage`;
  `airgap.env` values, exported too, are ignored on every entry point,
  `pipeline.sh` included; a `readonly` one is refused):
  a rehearsal (`GAP_REHEARSAL_INSTALLED_WORKSPACE` and
  `GAP_REHEARSAL_KUBE_CONTEXT`), whose target `release.py rehearse-guard`
  resolves and judges with `rehearse-check`'s refusals before any registry
  or cluster write, or a promoted release (`GAP_PROMOTE_IDENTITY`, the sha256
  of the bundle's signed `SHA256SUMS`). `deploy.sh` records a declared
  promotion in the workspace's untracked `dist/gap-promotion.txt`
  only after its rollout completes; a failed or dry-run deploy and every
  other stage never write or refresh it. With nothing declared, a later stage
  from that workspace runs as that promotion only while the file is byte for
  byte what the promotion would write there now: the identity of the bundle
  whose signature the guard above has just verified, the workspace's
  physical path and directory inode, and the stage's `NAMESPACE` and
  `INTERNAL_REGISTRY`. A workspace copied or moved to another path, an
  edited file, another bundle or another target is refused with the first
  field that differs, and a declaration always wins over the file. The
  inode is only a best-effort check (a filesystem may reuse it when a
  workspace is removed and restored at the same path): what holds is that
  only the bundle and target recorded at that path can pass.
  *Explicit exception, approved by the maintainer.*
  The file stands in for the export, and nothing in it is secret: a file
  written by hand with the right bytes declares a promotion too, so it is not
  an attestation. Basis: write access to the bastion `/work` volume is held
  by exactly the people with live-namespace rights, who can export
  `GAP_PROMOTE_IDENTITY` anyway. Residual: persistence. The file covers every
  later undeclared run by anyone in that workspace, not only the run of the
  person who typed an export, until it is removed (runbook step 10 removes it
  from an abandoned or superseded workspace). Voiding condition: if `/work`
  ever becomes writable by anyone without live-namespace rights (for example
  backups or restores by another team, or another pod mounting the volume),
  the exception lapses and this design must be revisited. A workspace copied
  to another path, a rehearsal workspace, another bundle or another target
  still cannot declare a promotion. `airgap:config check` reports
  any of the three variables set in `airgap.env` as honoured from the
  process environment only. Upstream and unpacked runs are unchanged
  ([gap release runbook](runbooks/gap-release.md) steps 7 to 10).
- `bootstrap.sh` cannot source `common.sh` (no clone exists yet), so it
  carries an inline twin of the trust check (bundle signature, then the
  anchors, then `SHA256SUMS`, then the `gap_*` MANIFEST fields: all four
  exactly once on `origin: gap`, none on `origin: upstream`, as the
  shared chain check requires too). There the anchors stay optional for an
  upstream bundle, since bootstrap only creates the workspace; an
  `origin: gap` bundle is refused without `SNEAKERNET_GAP_TRUSTED_PUB`; every later live stage requires the
  one for the bundle's origin (guard above). When either anchor is set, it
  checks `MANIFEST.txt` against its signed `SHA256SUMS` entry, then reads
  its `origin:` and requires the bundled key to equal that origin's anchor;
  an anchor inside the bundle directory, a link, or two anchors holding the
  same key are refused. With no anchor its output is unchanged. It clones into
  `AIRGAP_WORKSPACE` (default `qdrant-pdf-rag`), skips the clone when a
  repo already exists, copies (not links) the archives into `dist/`, and
  seeds `airgap.env` from the example only when absent — never overwriting
  operator edits. Artifact discovery searches `dist/` then the parent dir.
  Artifacts are staged in `dist/.bootstrap-staging`, verified there (signature
  and every member checksum), and only then moved into `dist/`, with
  `SHA256SUMS.sig`, `SHA256SUMS` and `MANIFEST.txt` last, so a failed copy or
  a failed verification leaves `dist/` and `airgap.env` byte-identical and
  an interruption never yields a mixed bundle that verifies. `dist/` is never
  swapped wholesale: operator files and earlier releases' archives stay. If
  the process was killed uncleanly the staging directory remains. A failure
  before promotion preserves existing `dist/` bytes; interrupted promotion
  may have replaced members before the acceptance metadata moved. The next run
  refuses the stage and warns that `dist/` may be partial. Do not use it: remove
  only `dist/.bootstrap-staging`, rerun the complete verified bundle and require
  signature/member verification before load. Bootstrap never deletes a leftover
  stage on its own initiative; operator files remain through recovery.
  A bundle packed before ADR-0018 still lists the retired
  `oauth-proxy-image.tar`; it is not this release's: bootstrap and the gap
  release tool refuse its member set (one list, `release_facts.py`), and
  `airgap:load` never pushes the member.
- <a id="reference-docs"></a>**Reference docs.** `reference-docs.tar.gz`
  is a required signed member: the project's own docs from the packed commit
  (`README.md`, `AGENTS.md`, `LICENSE`, `docs/` with the ADRs and
  `docs/architecture.md`, the vendored Qdrant skills) plus every upstream doc set
  pinned in `scripts/airgap/reference-docs.json` (version-matched docs of the
  shipped and called components and the main Python libraries; the OpenShift
  subset is the path list `scripts/airgap/reference-docs-openshift.paths`). Each
  row pins an archive URL, its sha256, kept-path globs and the licence files.
  Pack reads each archive from `AIRGAP_REFDOCS_CACHE` (a directory of archives
  named by their sha256; when set, pack never downloads, like
  `AIRGAP_TASK_ARCHIVE`) or `.tools/cache/reference-docs`, else downloads it from
  the pinned URL (about 1.4 GB in all, deleted after use), and fails closed on a
  sha256 mismatch. Archives are untrusted: an absolute member name, an empty, `.`
  or `..` component, a second top-level directory or a duplicate refuses the
  archive, kept or not; a kept path (licence files included) outside the bundle
  name rule (printable ASCII without backslash, what bootstrap step 5 accepts), a
  link or special file inside the kept subset, a missing licence file or an
  include that matches nothing refuses the set. A member that is not kept is
  never written, so its characters do not matter. Only regular files of
  the kept subset and their licence files are copied; nothing upstream is built,
  rendered or executed (raw Markdown, MDX, AsciiDoc, reST, Hugo/Docusaurus
  sources; the CPython set is python.org's own rendered HTML and text). The
  member holds `reference-docs/INDEX.md` (set, component, version, source@sha,
  licence, path), `reference-docs/FILES.sha256` (every file) and is
  deterministic for a given commit. MANIFEST binds it (`reference_docs_sha256`,
  `reference_docs_sets`), the SBOM lists every set, and every set has a
  license record ([licensing](licensing.md#reference-docs)); a set without an
  upstream licence cannot be expressed in the manifest. Bootstrap step 5 lists
  the member (regular files under `reference-docs/` only, no `..`), unpacks it
  into `dist/.reference-docs-staging`, requires every file to match
  `FILES.sha256` and no unlisted file, then replaces `dist/reference-docs/`;
  a refusal leaves the previous release's docs in place. The vLLM
  `--help=all` capture (generated engine-args and metrics pages) is a follow-up.

<a id="release-archive"></a>
### Release archive

The 3 newest site releases are kept as **private** GHCR OCI artifacts at
`ghcr.io/yonatan895/qdrant-pdf-rag-release-archive:<release-sha>`, as input
for the previous-release to new-release upgrade lane. Each artifact holds the
loose signed bundle members that the site received, one layer per member.
[`release-archive.txt`](../release-archive.txt) is the only record. It holds
one row per release: SHA, manifest digest, SHA-256 of the signing public key
file, and the packed MANIFEST `date:`. Consumers pull by that digest, never by
tag. `scripts/release_archive.py` writes the record. It uses ORAS
([pin](../scripts/tools/oras-pin.txt), installed offline by
`scripts/tools/install-oras.sh --archive`, binary checksum verified before
every run) and `gh` for the Packages API:

- `verify`/`push --bundle DIR --release-sha SHA --trusted-pub PUB` fails
  closed before any registry call in these cases: the bundled key differs from
  the out-of-band key, the `SHA256SUMS.sig` signature does not verify, a file
  is unsigned or missing, a member checksum does not match, or MANIFEST does
  not name `SHA`. Push refuses when the package is not private, both before and
  after the push; that state is fixed in the package settings and never by the
  tool. Push never overwrites an existing tag. A tag that already exists with
  identical layers is adopted, which recovers a push that was never recorded.
- Privacy boundary: push only with the maintainer's own `gh` credentials. Never
  push this package from a workflow with `GITHUB_TOKEN`, and never add an
  `org.opencontainers.image.source` annotation. Either one links the package to
  the public repository, so it needs a visibility decision first.
- `pull --digest D --out DIR --trusted-pub PUB` accepts only a recorded
  digest and the recorded key. It refuses a manifest that does not hash to `D`.
  It downloads each layer blob over the registry API with HTTP Range, using the
  registry bearer token, which is kept in memory and never printed. The registry
  is pinned to `https://ghcr.io` (loopback only for tests), and the `gh` token is
  sent only to a token realm on exactly that origin; a challenge naming any other
  realm is refused before credentials are sent. A dropped connection resumes from
  the partial file `.DIR.partial/<layer digest>.partial` beside `DIR`, also
  across reruns; partials of other artifacts are left in place and reported. A server that ignores Range restarts the blob from byte 0.
  The registry's redirect to blob storage is followed without the
  `Authorization` header. `--attempts` bounds consecutive tries without
  progress, with exponential backoff (`--backoff`). The whole file is then
  re-hashed against its layer digest; on a mismatch the partial is deleted and
  pull refuses. `DIR` may hold only this artifact's members, and a member that
  already matches is kept. Finally pull re-runs the full bundle verification.
- `list [--remote]` prints the rows newest first and marks which ones prune
  removes. `prune` keeps the 3 newest by packed date, and refuses `--keep`
  below 3. It deletes a dropped digest's package version, then its row. A rerun
  converges. `prune` needs the `delete:packages` gh scope.
- SIGTERM exits through cleanup, so the temporary registry config holding the
  `gh` token is removed. SIGKILL cannot be handled and may leave it in `TMPDIR`.

## 5. Sizing and security

Model servers (reasoning, dense embed, reranker) live in a
platform-team-owned pool with its own resources — this repo neither
deploys nor sizes them, so model VRAM/RAM/CPU is out of scope here.
Everything below sizes this repo's workloads only (Qdrant, agent,
ingest, OpenObserve, otelcol). Where this guide says prod has ≥10× local, that means
CPU/RAM/disk for those workloads, not model GPU/VRAM.

Prod values assume a real OpenShift cluster; the single-node Kind path
shrinks them via overrides that must never reach prod (a 3×16Gi Qdrant
cannot schedule on one node — proven).

- Prod Qdrant: 3 replicas, 500Gi data + 500Gi snapshots on RWO block,
  4 CPU/16Gi requests, 8 CPU/32Gi limits, project-assigned UID/GID and
  volume group from `restricted-v2`. Project-range
  admission and volume writes must pass site OpenShift acceptance; fix demonstrated
  incompatibilities in this production configuration, never by granting
  `anyuid` or hiding security changes in a local sizing override.
  `readOnlyApiKey`, PDB maxUnavailable 1,
  hostname spread. Inter-node gossip is plaintext on the CNI
  (`enable_tls: false`) — mounting no cert avoids startup crashloops.
  No public Route, ever.
- Qdrant RAM estimate. The per-component formulas are kept here because the vendored
  `qdrant-sizing` skill dropped them at pin `e80a4d52`. Let `n` be points × replication
  factor on a node.
  - Resident in RAM:
    - the quantized dense copy, `n × DENSE_DIM × 1 B` for INT8 and `n × DENSE_DIM × 0.5 B`
      for TurboQuant 4-bit ([dense quantization](#dense-quantization));
    - HNSW links, about `n × m × 2 × 4 B × 1.2` (`m` = 16);
    - the ID tracker, about `n × 52 B`;
    - payload indexes, roughly twice the bytes of the indexed fields.
  - On disk, read through the page cache:
    - the float32 originals, `n × DENSE_DIM × 4 B`, which rescoring reads;
    - sparse vectors plus their inverted index, about 1.5× the stored non-zeros;
    - payload, about 1.5× its raw size.
  - Add about 50% for point metadata and the optimizer's temporary segments, and leave page cache
    for the rescore reads. These are estimates; the real figures come from
    `GET /collections/{name}/memory`.

<a id="dense-quantization"></a>
- Dense quantization (site tunable `DENSE_QUANTIZATION`, ingest Job, class measured).
  `scalar_int8` is the default and creates exactly today's INT8 scalar quantization
  (`quantile=0.99`, `always_ram`). `turboquant_bits4` creates Qdrant's TurboQuant
  quantization at 4 bits (`always_ram`) and halves the quantized copy. Cosine distance,
  the embedding model, chunk identity, the stored float32 originals and the search
  parameters (`hnsw_ef` 128, rescore, oversampling 2.0) are the same for both. The key is
  not part of the representation manifest: changing it costs no model time.
  - Measured locally on a retired 234,723-point, 4096-dimension corpus with 1,000 synthetic
    queries made from corpus vectors (not real questions), against exact float32 search,
    re-quantizing one collection in place on the pinned server: blend recall@8 0.9925
    (INT8) and 0.9930 (4-bit) at the serving search parameters, 0.965 and 0.971 without
    rescore; quantized copy 962 MB and 483 MB. Fresh builds on a newer server differed by
    less than INT8's own spread between builds. Not measured: real questions, fused or
    reranked results, rescore reads from a cold disk.
  - Before any serving namespace sets the key, a generation built with it in a test
    namespace is compared with a `scalar_int8` one on real questions (never the holdout).
  - What a change costs. Every change of the key, setting it back included, builds one more
    full-size data generation, a copy of live; a change made while a candidate is held costs
    two (the held candidate switches in its own form, then the next run builds the key's).
    Each stays in Qdrant until it is disposed of (`generations.sh dispose`), so check the
    data claim has room for one more full copy before changing the key. With the key unset
    a publish run reads the collection configuration up to three more times than before the
    key existed (once on a recheck, twice on a fresh publish, three times on a publish that
    clones): reads only, plus one or two `dense_quantization` log lines.
  - What a run does. The key is read only when a data generation is created: a first
    build, and the clone that starts every distinct staging generation. A live generation
    is never re-quantized in place. Every publish run logs
    `action: dense_quantization` with the live generation's form as the server reports
    it (`scalar_int8`, `turboquant_bits4` or `unknown`) and the selected one, and again
    after a cutover with the form of the generation it published. When the corpus is
    unchanged but the live form is known and differs from the key, the run builds a
    distinct generation in the selected form: a clone of live that carries every
    unchanged document, then the ordinary verification and cutover. That costs no model
    calls only when carry applies (a sealed live whose clone matches its seal, the same
    contract, no `--reingest` attempt; see
    [ingest](ingest.md#9-orchestration-run_ingestpy-inventorypy)); when it does not, the
    build the key starts re-embeds every document, so check the `carry` line of a
    test-namespace run first. An `unknown` live form never starts a build. A build
    already recorded when the key changes finishes in the form it was created with; the
    next run then builds the selected form. Going back is the same: set the key back and
    run once more. A hand re-point of the alias to a retained generation of the other
    form does not change the key: set `DENSE_QUANTIZATION` to that generation's form
    before the next ingest run of the same release, or that run builds and publishes the
    key's form again (`generations.sh list` shows each generation's form). With
    `INGEST_REINGEST` still set after its re-embed published, a key change builds by clone
    and carry and embeds nothing; a held candidate of the other form switches in its own
    form and the next run builds the key's ([what a publish run builds](ingest.md#what-a-publish-run-builds)). Control collections (`__completions`) stay INT8 whatever the key.
    `generations.sh list` prints each generation's form (`DENSE_QUANTIZATION` line,
    `dense_quantization` in JSON).
  - Server support: TurboQuant quantization arrived in Qdrant 1.18.0; the pinned
    1.19.2 server's API schema lists it with `bits4` as a collection's quantization, and
    the pinned client has the matching models. An older server would refuse the create
    request, which is the first write of a staging build, before any point is copied or
    embedded. TurboQuant at 8 bits and the `turbo8`/`turbo16` datatypes need Qdrant 1.20
    on both server and client (absent from the pinned 1.19.2 schema and client 1.19.0
    models), so an 8-bit value arrives with a later Qdrant pin.
- <a id="dense-reuse"></a>Dense reuse report (site tunable `INGEST_DENSE_REUSE`, ingest Job,
  class operational). `fresh` (the default) is today's behaviour: a `--reingest` build
  across an extraction-rules change embeds every chunk and reads nothing more. `report`
  embeds and stores every chunk exactly as `fresh` does and, in a `--reingest` attempt,
  also measures what taking live's stored dense vectors would save: it checks that live is
  eligible, samples live to check that the embedding endpoint still reproduces its stored
  vectors, looks each written chunk up in live by point id and input digest, and logs the
  hit rate and figures (`action: dense_reuse`, `dense_reuse_doc` and `dense_reuse_done`;
  [ingest](ingest.md#dense-reuse) holds the rules and fields). It costs one scan of live and
  one embedding request of up to 200 inputs per attempt, and one read of live per document;
  a failed read is logged and changes nothing else. Use it in a test namespace or the lab;
  it is not part of the manifest, the rules version or the generation's name, so setting or
  unsetting it never starts a build. `reuse` (taking the stored vectors) is not in this
  release: validate refuses it with the registry's text and the ingest pod, given it
  directly, refuses to start with
  `INGEST_DENSE_REUSE=reuse is not available in this release: set fresh or report`.
- The agent runs 3 replicas (production patch changes only replica
  count, env, and pull secrets — FastAPI needs no GPU). The ingest Job is
  one-shot with a 24h deadline: caller corpus PVC read-only plus an
  auto-created `ingest-work` RWO scratch PVC (sized by `INGEST_WORK_SIZE`,
  default 100Gi, never deleted). Parse workers also put their private
  per-document PDF copies under `/work/parse-tmp` (`INGEST_PARSE_TMP_DIR`):
  size `INGEST_WORK_SIZE` for the existing scratch plus about
  `ingest.workers` x the largest PDF at peak (`ingest_max_pdf_bytes` defaults
  to 0, unbounded). A full volume fails only the affected document with
  `ParseScratchError`; previous runs are deleted before re-apply
  (Jobs are immutable); completion waits up to `INGEST_TIMEOUT` (default
  1h) while a background tailer streams pod logs, dumping logs and events
  on timeout. A Job that has failed for good (its retry spent or its
  deadline passed: the `Failed` condition) ends the wait at once with exit 1,
  so `airgap:ingest && airgap:deploy` skips the deploy.
  <a id="ingest-quota-refusal"></a>While it waits, `airgap:ingest` also
  reads the new Job's `FailedCreate` events, selected by the Job's
  UID because the Job name is reused and older events outlive a deleted Job.
  When the namespace ResourceQuota refused the pod (`exceeded quota`, or
  `failed quota` for a resource the Job does not set) and the Job has never
  had a pod (none listed for its UID and none counted in its status), it stops the wait and exits 1 with a fixed
  message naming the refused resources (CPU or memory, requests or limits)
  and the `INGEST_*` keys to lower, or a quota resource those keys do not
  set. The event text, with its quota name and figures, is never echoed;
  `oc get events --field-selector involvedObject.kind=Job,involvedObject.name=ingest`
  shows it to the operator (the events outlive the Job). It then deletes the
  refused Job (foreground cascade, by a delete conditional on that UID, so
  another Job of the same name is never removed), because a Job
  left behind could start by itself when quota frees and ingest and publish
  with nobody watching; a pod created after the check goes with it, and the
  run still exits 1. Each delete request is bounded (`--request-timeout`)
  and Ctrl-C or TERM still ends the run; if the delete fails or is
  interrupted, a fixed line names the `delete job ingest` command to run. When the UID or the events cannot be
  read, the check stays off and the wait alone decides, as before. A quota
  refusal of a retry pod, after a first pod failed, is not caught: that run
  waits for the Job's own failure or `INGEST_TIMEOUT`.
- <a id="generations-job"></a>**Retained generations at the site:**
  `sh scripts/airgap/generations.sh list [--keep N] [--format text|json]`
  prints every publication generation with each peer's snapshots and sizes;
  `sh scripts/airgap/generations.sh dispose-snapshots --build-id <uuid>...
  [--keep N] [--allow-below-keep] [--execute] [--recovery-ref <ticket>]`
  deletes the data-collection snapshots of named retained builds (a
  dry-run plan unless `--execute`; control-collection snapshots are
  listed as retained and never deleted; rules in
  [retained generations](ingest.md#retained-generations));
  `sh scripts/airgap/generations.sh dispose --build-id <uuid> [--keep N]
  [--allow-below-keep] [--execute --plan-digest <digest> --recovery-ref <ticket>]`
  disposes of one superseded build's data ([data disposal](ingest.md#data-disposal);
  without `--execute` the module's dry run, which prints the plan and its
  `PLAN DIGEST`; with `--execute` a short serving outage,
  [below](#data-disposal-launcher)).
  It runs the ingest Job's template as Job `generations` (chart value
  `ingest.generations.args`, rendered by `map_values.py --generations-arg`):
  the same packed image by digest, Qdrant writer key by Secret reference,
  `QDRANT_PEER_URLS` and collection policy, pod hardening, and the
  `ingest-work` volume with `--progress /work/inventory.jsonl` fixed; no
  corpus volume and `backoffLimit: 0`. The read-only `list` runs with the
  writer key too: both commands are one Job shape, the ingest Job's, and
  there is no read-only variant of it. Each value is checked whole against
  a fixed character set before anything renders and reaches the Job as one
  argument; a value with a newline or any other character outside its set
  refuses the run. Before applying, it refuses while
  `job/ingest` has not finished (no `Complete` or `Failed` condition) or an
  ingest pod is still running or terminating, while an earlier
  `job/generations` has not finished, when `ingest-work` does not exist (it
  never creates it), and on any read failure; a finished earlier
  `job/generations` is deleted with bounded requests first, by a delete
  conditional on the uid of the Job that read judged finished (a Job
  another run created since keeps running and this run refuses). The Job is
  created with a create-only call (`kubectl create`), which is refused while
  any `job/generations` exists: a launcher never adopts, replaces or deletes
  another run's Job, and deletes only the Job whose uid its own create
  returned. It waits with the
  ingest launcher's watcher (`scripts/airgap/one_shot_job.sh`: the quota
  fail-fast and the bounded, interruptible removal of a refused Job above,
  with `sh scripts/airgap/generations.sh` as the rerun command in the
  messages), ends the wait as soon as the
  Job fails (a refusal is a normal outcome), and prints the Job's log, which
  is the listing or plan, once at the end. With `--execute` it passes the
  bastion login name as `--operator` for the audit record; a login name
  with a control character refuses the run, any other unusable name is left
  out with a warning and the record names the pod's uid. `list` and
  `dispose-snapshots` need no reader stop: snapshots are never served.
  `AIRGAP_DRYRUN=1` only renders and prints the cluster calls; without it,
  the module's own dry run still runs as a Job. The Job requests the ingest
  Job's `INGEST_*` resources. There is no task entry for it; run the
  script. The chart template and `map_values.py` accept only `list`,
  `dispose-snapshots` or `dispose` as the first argument.
  - <a id="data-disposal-launcher"></a>**Data disposal (`dispose --execute`)
    is the reader-stop path.** `dispose` takes exactly one `--build-id`;
    `--execute` needs `--plan-digest` (the dry run's `PLAN DIGEST`) and
    `--recovery-ref`, each once, also when it resumes an interrupted
    disposal; `--readers-stopped` and `--progress` are never the
    operator's. It refuses while the scheduled site evaluation's CronJob
    exists or one of its pods has not ended
    ([scheduled site evaluation](#site-eval-disposal)). Before anything changes it needs this release's packed
    MANIFEST (without one it refuses: nothing would be proven), verifies the
    ingest and agent images in the registry, and refuses unless the agent
    container of `deployment/rag-agent` is exactly
    `<registry>/qdrant-pdf-rag-agent@<the verified digest>`, the Deployment is
    not paused and, when it has replicas, every current replica runs that
    digest (`check_pod_images.py`). That digest is the agent of the same
    signed release as the Job's image, whose module refuses `--execute`
    unless its readers refuse a tombstoned build, so the agent that comes
    back refuses a `retiring` build if the disposal stops half-way. The
    launcher must therefore come from the release the agent runs: an agent of
    any other release, older or newer, refuses (run the disposal with the
    deployed release's launcher; never downgrade the agent for it). Then,
    in one patch conditional on the version that read returned, it records the replica
    count and the proven image as the annotations
    `mainframe-rag/disposal-prior-replicas` and
    `mainframe-rag/disposal-agent-image` on `deployment/rag-agent` and
    scales it to 0, waits up to 600 s until no `app=rag-agent` pod is left
    (terminating ones included), renders the Job again with
    `--readers-stopped <UTC time of that observation>`, checks the agent is
    still held at 0 on the proven image, and creates the Job suspended
    (`spec.suspend: true`, so it has no pod). It then checks the Deployment
    once more: an agent scaled or changed since the recheck ends the run, and
    the Job it created is deleted before it ever started. Only after that
    final check does it start the Job, with a merge patch `spec.suspend: false`
    that carries the Job's uid (the server refuses it for any other Job of
    that name). When the start patch is refused or not confirmed, the Job
    may run: nothing is deleted, the agent stays held with its record and
    the script exits 1 naming the check to make; a Job left suspended makes
    the next run refuse and name it until it is deleted. A suspended Job of
    this run whose delete fails never started, so the restore still runs,
    with a warning. Afterwards it
    always deletes the Job this run created if it has not finished (by a
    delete conditional on its uid; bounded; the next run resumes from the
    tombstone) and then puts the recorded count back and removes the record
    in one patch, waits for the rollout and checks the running digest. Every
    stop and restore patch carries the `resourceVersion` of the read it was
    decided on, so a hand scale or a template edit made after that read is
    never overwritten: a refused patch reads again and repeats every check
    (the proof before the stop; the record, held at 0 and the recorded image
    before the restore), at most 3 attempts in all, because a status write
    also changes the version. A restore that finds a live count beside the
    record leaves it (the record is stale); one that finds another image
    keeps the hold and the record. While a `job/generations` this run did
    not create (or could not confirm as its own) has not finished, the exit
    leaves the agent held with its record and exits 1, as a rerun does: a
    second launcher started beside a running one refuses its create, deletes
    nothing and leaves the first run's hold in place. This
    runs on success, on a refusal, on the 3600 s wait timing out, on any
    failure after the trap is armed and on INT, TERM, HUP or PIPE (a stdout
    reader that went away) of the script; a second Ctrl-C does not cut the
    restore short. When that delete is accepted (the Job is gone or marked
    for deletion) but its pod is not seen to stop within the bound, the agent
    is restored with a warning: it is the proven reader-aware image. When the
    delete request itself fails (the Job is still present and unmarked, or
    unreadable), the agent stays at 0 with its record and the script exits 1
    with the delete command, as a rerun does while that Job is unfinished. A failed restore exits
    non-zero with the exact patch to run and keeps the record. A killed
    script (`kill -9`, a lost bastion) leaves the agent at 0 and the record
    in the cluster: a rerun of the same command refuses while that
    `job/generations` is unfinished and leaves the agent down (the Job may
    still delete), and after it has ended finishes the disposal and restores
    the recorded count; a recorded count is never overwritten by the 0 it
    finds. A rerun that refuses for another reason (an ingest running, a
    registry read failing) restores the agent when its template is still
    the recorded image; a changed template is not restored by the script
    (rerun the disposal with the launcher of the release now deployed, which
    proves it again). The record is honoured only while the agent is held at
    0: next to a live replica count it is stale and never applied (a run
    that refuses leaves the live count; the next stop records the live count
    over it). The dry run warns when the agent is held by an interrupted
    disposal. **Expected outage:** the agent serves nothing from the scale
    to 0 until the restored replicas are ready again, so schedule
    `dispose --execute` as a short serving outage. In the Kind
    release-verification lane (three agent replicas, a kept build of a few
    points) a run was about 18 s from the scale to 0 to every replica ready,
    mostly the restored agent's readiness; the Job itself took a few
    seconds, and a run the Job refused held the agent down as long. That is a lane observation, not a site figure: at the site the
    outage also covers draining the agent pods, the Job pod start, the seal
    check of each kept build (one full scan with vectors, which grows with
    its points), the deletes and the rollout at the site's replica count.
    Known limits: something else that scales the agent during the
    Job (a deploy, a GitOps controller with self-heal) is not prevented,
    only detected before the Job starts. A scale after the final check, which
    the start patch follows at once, is the same case: a scale during the
    Job (no Kubernetes write binds the Job to the Deployment's version). Two overlapping launchers are not
    excluded, even after the first run's Job has ended: a run still in its exit
    restore, deciding on a read taken after the second run's stop, can put the
    agent back between the second run's final held-at-0 check and its start
    patch, so the second run's Job runs beside readers. Run one disposal at a
    time: start the next only after the previous run has exited. Only the launcher's own restore is
    bound to the proven image: `deploy.sh` does not check the record or an
    unfinished `job/generations`, so a deploy of another release during the
    Job brings back whatever agent it deploys, at its own replica count. An older agent (before the
    reader-aware release) keeps serving a build that is being retired and
    reports a retired one as 503, which is why the launcher refuses it.
- First-party pods (agent, the ingest Job, OpenObserve, otelcol)
  declare their own hardening so it does not depend on `restricted-v2`
  alone: pod `runAsNonRoot: true` and
  `seccompProfile: RuntimeDefault`; every container
  `allowPrivilegeEscalation: false` and `capabilities.drop: [ALL]`. The chart
  never sets `runAsUser`, `runAsGroup` or `fsGroup`; OpenShift assigns them.
  The agent and ingest images declare numeric `USER 1000`.
  Agent and ingest containers additionally set `readOnlyRootFilesystem: true`.
  Each mounts a disk-backed `emptyDir` at `/tmp`; ingest reuses its existing
  `/work` PVC for inventory, writer locks, publication state and the default
  contextual cache. Image `PYTHONDONTWRITEBYTECODE=1` prevents import cache
  writes. Baked `/opt/bm25` and `HF_HOME=/opt/bm25/hf` remain read-only: the
  pinned `Qdrant/bm25` implementation reads its existing snapshot and uses
  text stopwords/stemming, without an ONNX model/session. No writable source,
  weight or home overlay is provided. The snapshot-maintenance Job inherits
  ingest's security settings and has its own `/tmp` emptyDir, without corpus
  or work PVC attachments. Render tests check these declarations;
  current-candidate image/pipeline/lifecycle execution must establish write-path
  coverage.
- OpenObserve is the bundled trace backend (see [Trace and metrics backend](#trace-backend)):
  1 replica, project-assigned UID and volume group from `restricted-v2`, 10Gi RWO volume, OTLP/HTTP
  on 5080 only, UI on port-forward only. Tracing off disables it.
- Validate is read-only pre-flight: required keys, non-blank
  `EMBED_MODEL_REVISION` (the vllm attestation ingest/serving refuse when
  blank), `DENSE_DIM` positive
  integer, `http(s)` vLLM URL, `http(s)` scheme on any set optional model
  URL (`EMBED/LLM/RERANK/CONTEXT_LLM_BASE_URL`), `RERANK_ENDPOINT_ORDER`
  limited to `score_first`/`rerank_first`, `GATEWAY_API_KEY_SECRET`
  charset gate, plaintext `*_API_KEY` refusal in the env file (pack, load,
  deploy, ingest, and validate — not smoke), `IMAGE_SHA` not empty/`HEAD`, tool presence
  (even for dry-run), manifest cross-check (missing manifest is a notice,
  not a failure), storage-class existence, gateway key Secret existence,
  and OpenShift-detected SCC advice. It then runs `airgap:deploy`'s read-only
  preflight through deploy's own `preflight.sh` functions, so it refuses
  what deploy would refuse before its first change, with the same message:
  exactly one vendored chart (and its packed `chart_sha256`), Helm input
  syntax, the release values (`map_values.py`: full 40-hex `IMAGE_SHA`,
  `OPENWEBUI_IDP_CA_FILE` PEM, every selection rule), `helm lint` and the
  render checks, every referenced Secret key (gateway legs, `PULL_SECRET`,
  `OPENWEBUI_SECRET`, feedback, Splunk, z/OS), the retired console cookie Secret, the
  `openobserve-credentials` keys and root-password rule, the namespace service
  CA when Open WebUI is on, object ownership (rendered and
  disabled inventories), Route exposure, the stored Qdrant layout and the
  Qdrant volume sizes. A missing namespace is refused wherever validate reads a
  Secret there, since deploy reads those Secrets before it creates anything. The preflight writes only to a
  temporary directory removed on exit, never `dist/`. Dry-run runs the static
  part and renders a selected Route with `ROUTE_DESTINATION_CA_FILE` or the
  dry-run stand-in `charts/mainframe-rag/ci/openwebui-route-ca.pem`.
  Deploy-only checks, which validate does not run: the registry image read-back
  (`airgap:load` runs after validate), the gap release stage guard (writing
  stages only), and deploy's `IMAGE_SHA`/MANIFEST check (validate runs its own,
  stricter comparison, in dry-run too). It probes no inference
  endpoint — a bad vLLM URL passes validation and fails later.
  The current validator still contains legacy `anyuid` advice in its
  no-extra-values branch. Do not follow that advice: the owning production
  values remove fixed IDs and actual `restricted-v2` admission is required.
- Smoke needs only a namespace: it execs into the agent pod (no Route or
  port-forward required), fails closed on degraded `/healthz`, treats empty
  search results as SKIP (infrastructure ready, corpus not ingested) rather
  than failure, and never touches `/v1/answer` (needs a reasoning model).
  With tracing on (the default) it also fails closed unless a `v1.search`
  span lands in OpenObserve (`TRACE_QUERY_URL`, default the in-cluster service; credentials from the
  `openobserve-credentials` Secret or `TRACE_QUERY_USER`/`TRACE_QUERY_PASSWORD`) within `TRACE_TIMEOUT` (default 60s); the `off`
  sentinel skips that assertion. With an external `OTEL_EXPORTER_OTLP_ENDPOINT` there is no bundled
  OpenObserve: `TRACE_QUERY_URL` (and user/password) must be given explicitly, otherwise smoke
  refuses with a fixed message.

<a id="collection-policy"></a>
### Capacity arithmetic

Provisioned claims by default (`charts/qdrant-openshift.values.yaml`, chart
values; the three Qdrant peers each get their own claims):

| Claim | Per unit | Units | Total |
|---|---|---|---|
| Qdrant data (RWO block) | 500Gi | 3 peers | 1500Gi |
| Qdrant snapshots (RWO block, node-local) | 500Gi | 3 peers | 1500Gi |
| Ingest scratch `ingest-work` (`INGEST_WORK_SIZE`) | 100Gi | 1 | 100Gi |
| OpenObserve data (when tracing is on) | 10Gi | 1 | 10Gi |
| **Provisioned PVC capacity** | | | **3110Gi = 3.04TiB** |

The optional feedback claim (`FEEDBACK_STORAGE_SIZE`, default 10Gi, unmeasured,
only with `FEEDBACK_ENABLED`) is not in this total.

Qdrant alone is `3 * (500Gi + 500Gi) = 3000Gi = 2.93TiB`, not 500Gi. The
read-only corpus PVC is caller-owned and not counted. This is provisioned
capacity, not usable logical capacity:

- With 6 shards, replication factor 3 on 3 peers, every peer stores one copy of
  every shard. The logical corpus (corpus plus `__completions` collection) is
  therefore bounded by **one** peer's data claim (500Gi), not by 1500Gi.
  Let `S` be one generation's on-disk size on a single peer.
- Alias publication keeps the retired generation until the operator removes it,
  so a refresh peaks at `S_old + S_new` plus WAL and optimizer scratch on the
  same claim: the data claim must hold at least `2 * S` with headroom, i.e. `S`
  stays well below 250Gi at the default size.
- Each node-local snapshot of a generation is about `S` on that peer's snapshot
  claim: the retained snapshots (pre-change, pre-upgrade, safety) satisfy
  `retained * S` below 500Gi. Off-cluster copies do not free the claim until the
  snapshot is deleted. `python -m mainframe_rag.ingest.generations list` shows
  every peer's snapshots with exact sizes; snapshots of retained generations
  are deleted only by its guarded snapshot-only disposal
  ([retained generations](ingest.md#retained-generations)), which frees the
  snapshot claim and never the data claim.
- Sizing math, not measurement: measured per-point footprint, headroom, RPO/RTO
  and replica policy are site decisions. Do not provision at exactly the
  estimate (`.agents/skills/qdrant-sizing`).
- Claim expansion needs a StorageClass with `allowVolumeExpansion: true`. The
  StatefulSet's `volumeClaimTemplates` are immutable, so a larger value in the
  chart does not resize existing claims; the procedure is in the
  [upgrade and recovery runbook](install_and_ops.md#upgrade-and-recovery-runbook).

### Collection distribution and placement

**Production default (checked in, non-secret):** 6 logical shards,
replication factor 3, write consistency 2, across the three Qdrant peers,
applied to both the corpus collection and its paired completion/control
collection. `scripts/airgap/collection-policy.env` carries the tuple;
`scripts/airgap/common.sh` loads it with explicit caller > operator file >
preset precedence, and `airgap.env.example` documents concrete values. This
is the **production default**, distinct from the verifier's stricter
`--production` claim. The loader validates the complete *effective* tuple
after merging: all three keys present, positive integers, W <= RF. It does
not force every caller to exactly 6/3/2 — a partial override inherits the
remaining preset values, and local, CI and one-node lanes select 1/1/1
explicitly (the explicit operator environment in `.github/workflows/e2e.yml`) as
a deliberate non-HA profile, never inferred from the available node count.
Generic `QDRANT_*` Settings stay optional for local compatibility, but
unset values cannot qualify the production path.

**Failure contract:** one unavailable peer at a time (planned or
unplanned). RF=3/W=2 keeps acknowledged writes available with one peer
gone; two surviving copies are *degraded*, not healthy, and a new
generation must not cut over until every shard has three ACTIVE copies
again. Do not change RF/W automatically during failure. RF=3 is not
tolerance of simultaneous failures, shared-storage loss, or loss of the
platform model/gateway tier. Capacity follows: RF=3 stores three physical
copies of the logical generation plus snapshots and staging, so a peer is
never sized as one third of the corpus.

The deploy launcher refuses a missing or unreadable
`charts/qdrant-openshift.values.yaml` before running Helm or cluster commands.

**Placement is a hard requirement:** `charts/qdrant-openshift.values.yaml` sets
required pod anti-affinity across `kubernetes.io/hostname`. A capacity
squeeze leaves a peer Pending with a diagnostic instead of silently
colocating. The PDB (`maxUnavailable: 1`) limits voluntary disruption only
and is not a copy count; maintenance waits for full shard recovery before
the next eviction/restart. The chart's selector is release-independent
(`app.kubernetes.io/name: qdrant`), so **one Qdrant Helm release per
namespace** is the architecture: generations are collections inside that
one release, never a second release deployed as a "repair generation". A
release rename or blue/green release replacement needs a deliberate
maintenance plan; it does not behave like a rolling StatefulSet update.
Hostname separation is not yet proof of independent hypervisor/rack/storage.

**Verified state:** `scripts/verify_placement.py` is read-only and checks
actual placement for every durable collection of the active generation —
the alias-resolved physical corpus collection plus its paired control
collection — not pod count or configured values. `QDRANT_URL` is the
**entry endpoint** (often a load-balanced Service): it supplies inventory,
the alias binding and configured-policy reads, and is never counted as a
peer identity. Every `--peer-url` is an authoritative **direct peer**
endpoint; each one must report its own peer id, the same cluster
membership and a working consensus thread, and only those endpoints'
local-shard reports count as copies. The entry endpoint's own cluster view
must agree with the peers as well, so a Service routed to a different
cluster cannot certify it. An alternating Service therefore cannot become
an extra replica, and three addresses that all reach one peer cannot
satisfy RF3. The alias -> physical-generation binding is captured
with the inventory and re-read across every reachable endpoint after
observation; a generation that moves mid-inspection is retried and then
refused, never certified stale.

```sh
# Production qualification: owner decision, every expected peer direct.
QDRANT_URL=http://qdrant:6333 QDRANT_SHARD_NUMBER=6 \
QDRANT_REPLICATION_FACTOR=3 QDRANT_WRITE_CONSISTENCY_FACTOR=2 \
python3 scripts/verify_placement.py --production \
    --peer-url http://qdrant-0.qdrant-headless:6333 \
    --peer-url http://qdrant-1.qdrant-headless:6333 \
    --peer-url http://qdrant-2.qdrant-headless:6333

# Explicit single-node profile (1/1/1, labeled non-HA).
QDRANT_URL=http://127.0.0.1:6333 \
python3 scripts/verify_placement.py --expect-single-node
```

Run it from the cluster network (an agent/ingest pod or the bastion with
access to each peer). In the ingest image the script ships at
`/app/scripts/verify_placement.py` while the image entrypoint runs
ingestion, so a read-only diagnostic Job must override the command
explicitly (run that image's `python3 /app/scripts/verify_placement.py
--production --peer-url ...` with the same `QDRANT_*` environment instead
of the ingest entrypoint); do not assume the agent image or a bastion has
the same script/dependency layout. The operator runbook for inspection,
mutation, abort, retry, and recovery ownership is
[install and operations](install_and_ops.md#5-day-2-operations--maintenance).

It examines cluster membership/consensus on every direct peer, the
configured S/RF/W per required collection on every reachable peer, every
logical shard's distinct ACTIVE copies, transfers/recovery states, and
refuses to count a replica merely because another peer reports it.
Observations deduplicate by `(collection, shard_id, peer_id)`; observed
peer ids outside the reported member set, contradictory identities and
shard ids outside the declared shard set are refusals, not ignored data.
Unknown/unreadable metadata is unverifiable, never green. Outcomes:
healthy, degraded (a positively established loss of exactly one known
member), recovering, unverifiable, unservable, and the explicit non-HA
profile. Exit 0 verifies healthy or the declared non-HA profile; exit 1
refuses everything else. `--allow-degraded` (never combined with
`--production`) turns only that single-member-loss state into exit 0 for
operational continuation; missing membership, stopped/unknown consensus,
duplicate/anonymous identities, missing collections and incomplete
observations stay nonzero. The verifier observes placement only — it
performs no read or write request, so `healthy` is not read availability,
write acknowledgement, or RPO/RTO evidence. Exit 2 is a usage or
contradictory/incomplete claim. The final `VERDICT:` line is the
machine-readable outcome. Moving replicas is the later migration slice;
this command never mutates. Publication eligibility is enforced in process
as well as by this command: the cutover gate requires RF ACTIVE copies per
shard on the staging pair through direct peer endpoints (`QDRANT_PEER_URLS`,
[publication contract](ingest.md#publication-contract)) and refuses while
degraded. `QDRANT_PEER_URLS` flows operator -> mapper -> chart
`ingest.peerUrls` -> ingest Job environment.

**Disposable local proof:** `scripts/qdrant_cluster.py` starts the pinned
image as three loopback peers and `tests/test_ha_cluster.py`
(`sh scripts/tools/run-task.sh qa:ha`) asserts real 6/3/2 placement, a
false-HA (RF1) corpus+control refusal, degraded reads and healthy rejoin
after stopping one peer, exact corpus **and seeded control-record**
ids/payloads through survivors and again on every peer after rejoin, and
the publication cutover gate over real staging pairs (healthy 6/3/2
passes; RF1 and control-only-mismatched staging refused) and the in-process
ACTIVE-copy gate (refuses while one peer is down, passes again after
rejoin). Each
scenario creates its own corpus+control pair, so it runs alone or in any
order. Rejoin requires ACTIVE placement on three distinct peers, then exact
corpus/control reads within the existing 60-second convergence waits before
re-qualifying; ACTIVE placement alone is not data catch-up. Three
containers on one host prove distributed software behavior, not
independent-worker or site tolerance. Existing one-node Kind lanes and
the three-worker lifecycle lane are not distributed acceptance. The lane
further demonstrates W=2 acknowledged writes under one-peer loss (exact
corpus/control read-back via survivors and on every peer after rejoin),
identical-ID retry convergence, and 2+1 partition behavior (minority writes
never acknowledge; majority writes stay exact; healed peers converge to one
exact state, so retries must reuse identical IDs and identical content).

<a id="distributed-recovery"></a>
#### Distributed recovery boundary

Qdrant collection snapshots are node-specific and do not carry aliases, so
a snapshot recipe cannot prove that every shard of a 6/3/2 collection was
captured or restored. Update publications therefore never use snapshots to
prepare staging: `qdrant_io.clone_collection` copies every point (id, named
vectors, payload) and completion marker through the points API into a new
collection created with the selected policy, and refuses unless the copy
holds exactly the source's point ids; the cutover gates then verify the
staging pair's distribution and placement. A physical collection squatting
on the alias name (the pre-publication layout) is unsupported and refused,
never migrated; deploy and validate refuse it before any change. Its
migration stages are retired ([ADR-0021](adr/0021-retire-flat-collection-migration.md)):
the refusal names 5bdf0ece as the last release with them, and a direct upgrade
is supported from release 2cd8f67d or later
([install and operations](install_and_ops.md#upgrade-from-a-legacy-flat-collection)). Supported recovery from lost distributed storage is
still a fresh complete generation rebuilt from the protected originals
(accepted downtime). Node-addressed restore, replacement-peer
join and replica repair stay unqualified until site evidence exists. The
safety snapshot taken at alias swap is node-local on a distributed source:
it is not a restore point; the retained superseded physical collection is
the rollback.

<a id="site-qualification"></a>
#### Site qualification procedure (external, not run by CI)

Run by the authorized site operator against the exact bundle/configuration
that will serve users. Evidence goes to the approved venue (never git:
credentials, hostnames, private corpus content stay out of the repository);
record the exact image digests, chart values, `QDRANT_*`/`QDRANT_PEER_URLS`
values, and the commit SHA of this repository. Any FAIL blocks a production-HA
claim; do not lower RF/W, colocate peers, or relabel a one-node setup to pass.

| Step | Action | Evidence to capture | Pass / fail |
|---|---|---|---|
| 1 Placement map | `kubectl get pods -o wide -l app.kubernetes.io/name=qdrant` and `kubectl get nodes -L topology.kubernetes.io/zone,kubernetes.io/hostname`; map peer id (from `/cluster`) -> pod -> worker -> storage volume/backing device | Table peer/pod/worker/zone/PV/storage class | PASS: 3 distinct workers; the site names the independent failure domain (hypervisor/rack/storage array) each worker sits in. FAIL: any two peers share a worker or an undeclared domain; hostname separation alone is recorded as "distinct hosts, domain unproven" |
| 2 Storage | `df`/PVC capacity and used per peer for data and snapshots; storage class access mode and semantics (RWO block, not shared NFS) | Capacity/used/headroom per peer; storage class YAML | PASS: RWO block on each peer, headroom >= sizing below with margin for staging plus retained generation. FAIL: shared storage between peers, or headroom below one extra generation |
| 3 Policy and placement | `scripts/verify_placement.py --production` with `QDRANT_URL` the Service and three direct `--peer-url`s, for the live alias and for each staging pair before cutover | Full verifier output including the `VERDICT:` line and exit code | PASS: exit 0, VERDICT healthy, 6/3/2 on corpus and control. FAIL: any other verdict (degraded/recovering/unverifiable/unservable) |
| 4 Fresh and update generations | Canonical Task/launcher ingest from the protected originals into an empty alias; re-run it unchanged (steady-state re-verify) and restart the ingest Job; then change one source document and run it again (update publication) | Job logs (`action: publish`, `staging_mode`), points count, second-run no-op log, update-run alias target | PASS: first publication succeeds, repeat re-verifies read-only, restart is a no-op, the update publishes a new 6/3/2 generation (`staging_mode: cloned`) while the superseded one is retained, counts equal across all three peers. FAIL: any snapshot/recover path reached, the update refuses, or counts differ |
| 5 Exact data | Per peer (direct URL) scroll the corpus and control collections and compare point ids, payload hashes and vector checksums against the first peer; run the golden/real-corpus retrieval check through the alias | Per-peer id/payload/vector digests, retrieval report | PASS: digests identical on all peers, retrieval within the accepted baseline. FAIL: any divergence |
| 6 Write acknowledgement | Through the entry Service, upsert a marker batch with `wait=true` (W=2), record the acknowledgement; repeat while exactly one peer is stopped by the site | Ack responses, marker ids, read-back from every peer after rejoin | PASS: acknowledged writes succeed with one peer down and every acknowledged id is present exactly on all three peers after rejoin (RPO 0 target). Unacknowledged/ambiguous writes are retried with identical ids and converge without duplicates. FAIL: any acknowledged write missing |
| 7 Peer loss | One authorized peer loss at a time (pod delete or node cordon+drain; never storage destruction): measure time to first successful search through the entry Service, then verifier with `--allow-degraded` | Timestamps, search results, degraded verdict output | PASS (targets, not SLAs until measured here): reads recover within the recorded bound (target 60 s); verdict `degraded` not `unverifiable`. FAIL: reads unavailable beyond the bound, or any verdict besides degraded |
| 8 Rejoin | Restore the peer; poll the verifier (strict) until healthy, then repeat step 5 exact-data comparison and one ordinary read plus one ordinary publication re-run | Time to healthy (target 180 s on the small fixture; record the site-sized value), step 5 digests | PASS: healthy and digests identical. ACTIVE alone is not convergence (step 5 is required). FAIL: not healthy within the agreed window, or digests differ |
| 9 Sequential maintenance | Evict peers one by one, waiting for step 8 before the next | Per-eviction verifier output | PASS: no shard ever has fewer than 2 ACTIVE copies; never two peers down. FAIL: PDB-only reliance without recovery wait |
| 10 Replacement and restore | Only if the site wants to qualify it: replacement of a peer with empty storage through the supported remove-shards/join procedure, and node-addressed restore, each with step 5 digests plus control/alias/inventory reconciliation | Procedure transcript, digests | Not required for the frozen-generation POC. Until recorded PASS, the supported recovery is a fresh rebuild with accepted downtime |
| 11 Report | Fill the venue record: topology, storage/headroom, read/write behavior, measured recovery times, objectives accepted or waived | Signed site record | A missing step is recorded as not run, never as pass |

Steps 6-9 are destructive-adjacent and need explicit site authorization; this
repository performs none of them.

<a id="sizing-note"></a>
#### Sizing note and HA-scope decision

Measured input: the 2026-10-02 full re-ingest (`manuals_b5c1756`, 452 docs)
holds 190,440 points of 1024-d dense vectors. The dense vector is
190,440 x 1024 x 4 B = 0.78 GB float32 (0.73 GiB) and about 0.20 GB as int8
scalar quantization (the collection's configured quantization). Dense and
sparse vectors are `on_disk`. Payload text, the BM25 sparse vector and the
HNSW graph are **not yet measured**: record the real per-peer
`data` usage from step 2 above before relying on any total.

| Quantity | Value |
|---|---|
| Logical dense vectors, float32 / int8 | 0.78 GB / 0.20 GB |
| Points per shard at 6 shards | about 31,700 |
| Copies at RF3 on 3 peers | every peer stores every shard: one full copy per peer; cluster total 3 x logical (dense 2.3 GB float32) |
| During an update publication | live plus staging coexist (about 2 x per peer) plus retained superseded generations until the operator removes them |
| Configured per peer | 500 Gi data, 500 Gi snapshots, 16 Gi RAM request / 32 Gi limit |

Even with 3 retained generations the dense vectors are a few GB per peer,
under 1 % of the configured data volume and well under the RAM request, so
the current 6/3/2 topology is not capacity constrained; the sizing margin is
large and a smaller request/limit is possible but is a site capacity decision
after real per-peer usage is measured, not a change made here.

**Maintainer decision requested (HA scope; no change is made in code).**
Replicas buy availability; shards buy scale. With 3 peers and RF3, every
peer already holds every shard, so the 6 shards add no availability and no
storage spreading today: they only fix the maximum spread for a future
peer-count increase (shards can move to up to 6 distinct peers) and give
about 31,700-point units for transfer/recovery. At the measured size one
shard per peer would suffice. Options:

1. Keep 6/3/2 (current decision). Shard-count headroom is kept; a later
   change from any other shard count needs a rebuilt generation.
2. Move to fewer shards (for example 3/3/2) at the next full rebuild: smaller
   per-collection overhead and fewer recovery units, loses headroom beyond
   3 peers. A shard-layout change is a distinct physical generation, never an
   in-place edit, and never an embedding-model change.
3. Keep availability scope explicit: RF3/W2 tolerates one peer at a time;
   it does not tolerate simultaneous failures, shared-storage loss or loss of the
   platform model/gateway tier.

Recommendation: option 1 unless the corpus is expected to stay near its
present size for the lifetime of the deployment and the maintainer prefers
fewer recovery units; either way site steps 1-9 apply unchanged. No
topology default changes until the maintainer records the decision.

## 6. Images and pins

`images.txt` is the digest contract: the cluster must run exactly these
bytes. Combined tag+digest refs are invalid — digest-only form is the pin.

- Base is UBI 9 `python-314-minimal` (CPython 3.14 GIL, digest-pinned);
  builds use `--no-index` from the baked wheelhouse (never PyPI) with BM25
  weights baked to `/opt/bm25`; `mock_vllm.py` is excluded via
  `.dockerignore` so the CI mock never ships; images run as UID 1000
  (non-root), agent serving uvicorn on 8080, ingest entrypointing
  `run_ingest`. Amendment 2026-12-08 (maintainer's decision): builds use
  `--no-index` from the wheelhouse mounted for the install step only; the
  image holds no copy of it.
- `qdrant-client` in the lockfile must track the 1.19 server and chart.
  `sh scripts/tools/run-task.sh artifacts:chart-fetch` pulls latest unpinned — a drift risk if re-run without
  a `--version` pin; the committed tgz is the contract.
- New runtime deps require a connected-host wheelhouse refresh before an
  air-gap cut: a `requirements.lock.txt` bump (e.g. `jinja2` +
  `python-multipart` for ADR-0004) means `sh scripts/tools/run-task.sh artifacts:wheelhouse artifacts:bm25` plus
  a connected image rebuild/push and a fresh pack. The air-gap images
  install only from the baked wheelhouse (`--no-index`). Amendment 2026-12-08
  (maintainer's decision): the air-gap images install only from the wheelhouse
  mounted for the install step (`--no-index`); the image holds no copy of it.
- The console sidecar (`ose-oauth-proxy`) is retired (ADR-0018): `images.txt`
  no longer pins it and pack refuses a re-added pin, so bundles carry no
  `oauth-proxy-image.tar` and no `oauth_proxy`, `oauth_proxy_digest` or
  `oauth_proxy_config_digest` MANIFEST fields, and `pack.sh` pulls nothing
  from `registry.redhat.io`. `load.sh` no longer pushes
  `openshift4/ose-oauth-proxy`; a copy already in Quay is the site's to prune.
- OpenObserve OSS and otelcol-contrib are pinned and bundled by
  [ADR-0006](adr/0006-openobserve-traces-metrics-backend.md). Their
  digests live in [`images.txt`](../images.txt), the deployment constant owner;
  never copy them into prose. A bump of either changes `images.txt`, the
  `licenses/inventory.json` bind, `load.sh` and `image_identity.sh` together.
  OpenObserve is AGPL-3.0, otelcol-contrib Apache-2.0
  ([licensing](licensing.md)).
- `METRICS_ENABLED=true` additionally renders/applies
  the first-party chart ServiceMonitor so the OpenShift UWM stack scrapes
  `/metrics` (prerequisite and sizing in `docs/install_and_ops.md`), except
  while z/OS dataset reads are on ([D3(c) amendment](#zos-read-deploy)).
- Application transfer uses the signed bundle and verified `skopeo` loading
  path above; this repository ships no alternate mirroring configuration.

<a id="quay-image-roles"></a>
### Quay image roles and platform compatibility

Application images are built once in the connected factory and promoted as the
tested bytes through the signed bundle. The air-gapped GitLab never builds,
rebuilds or tags an application image; it only runs the gates. A gap release
(ADR-0009 §5) builds nothing either: it reuses the base upstream release's
image layers and is packed in the bastion, never by a GitLab job. Every path below
is relative to an operator registry path and contains no hostname; operators set
the real values in `airgap.env` (`INTERNAL_REGISTRY`, written by `load.sh`) and in
protected GitLab CI/CD variables (`CI_APPROVED_REGISTRY`, read only by
`.gitlab-ci.yml`). The two may name different Quay organizations: runtime images
and CI tooling have different owners and pull credentials.

| Role | Path under the registry | Identity | Written by | Read by |
|---|---|---|---|---|
| Agent | `qdrant-pdf-rag-agent:<IMAGE_SHA>` | packed config digest, then deployed by registry manifest digest | `load.sh` | cluster pods |
| Ingest | `qdrant-pdf-rag-ingest:<IMAGE_SHA>` | as the agent | `load.sh` | ingest Job |
| Qdrant | `qdrant/qdrant:v1.19.2-unprivileged` | tag (the vendored chart cannot render a digest); running `imageID` compared | `load.sh` | cluster pods |
| OpenObserve OSS (ADR-0006) | `openobserve/openobserve:v1.1.2` | as the agent; the chart references it by digest only (`images.openobserve.digest`) | `load.sh` | cluster pods when tracing is on with an empty `tracing.endpoint` |
| otelcol-contrib (ADR-0006) | `otel/opentelemetry-collector-contrib:0.160.0` | as the agent | `load.sh` | cluster pod (`Deployment/otelcol`, container `otelcol`) beside OpenObserve |
| Open WebUI front end (default on, ADR-0007/ADR-0008) | `qdrant-pdf-rag-openwebui:v0.13.4-slim` | as the agent; absent while `images.txt` says `sha256:PENDING` (the factory records the pushed manifest digest of the image built from `images/openwebui/Containerfile`, the recipe the `scripts/openwebui/` dev environment and acceptance lane also build); the upstream `open-webui/open-webui:v0.13.4-slim` line is factory build provenance, never pushed | `load.sh` | cluster pod (`Deployment/rag-openwebui`, container `openwebui`) when `openwebui.enabled` |
| Open WebUI allow-list proxy (ADR-0007 E1, **Verifier-owned** where the workflow builds or mirrors images) | `nginxinc/nginx-unprivileged:1.30.6-alpine` | pinned by digest in `images.txt`; bundled as `openwebui-proxy-image.tar` exactly when the Open WebUI member is | `load.sh` | cluster pod (`Deployment/rag-openwebui`, container `proxy`) when `openwebui.enabled` |
| CI job image | `qdrant-pdf-rag-devkit@<kit pin digest>`: the dev workspace image (next row) | the default `CI_PYTHON_IMAGE` names the digest in `scripts/tools/devkit-pin.txt` (a unit test keeps them equal); leave the project variable unset | `scripts/devkit/install.sh`, as the next row | GitLab runner: every job. The former `ci/python:3.14` role is retired |
| Dev workspace image (ADR-0009 §8) | `qdrant-pdf-rag-devkit:<kit key>` | manifest digest in `scripts/tools/devkit-pin.txt`, recorded with its key in one pin PR after the factory pushes the image for that key (a kit-input change merges with the pin untouched; kit packing and the release gate refuse a stale pin; `sha256:PENDING` is refused); built from `images/Containerfile.devkit` by `.github/workflows/devkit.yml`; carried by the separate dev kit, never a release-bundle member or an `images.txt` line | the first push from Windows ([`docs/runbooks/devkit-windows.md`](runbooks/devkit-windows.md)), then `scripts/devkit/install.sh` in the bastion | bastion, dev pod and runner jobs, from the templates and runner configurations in `deploy/workspace/` (contract: `deploy/workspace/contract.json`); the coding agents on the gap orchestration VM under rootless Podman ([agents VM](agents-vm.md)) |
| Dev workspace RPM image (ADR-0009 §8) | `qdrant-pdf-rag-devkit-rpms:<RPM key>` | its reference by digest in `images/devkit-rpms-pin.txt` and in the `FROM` of `images/Containerfile.devkit`, both recorded in one pin PR after the factory pushes the image for that key; the key tag is set once, and main builds nothing while it exists | `.github/workflows/devkit-rpm-image.yml` from `images/Containerfile.devkit-rpms`, on the connected side only | the dev workspace image build; never transferred on its own, since the kit image contains its layers |
| CI job services | `qdrant/qdrant@sha256:<images.txt digest>` and `openobserve/openobserve@sha256:<images.txt digest>` | the `images.txt` manifest digest, so a tag is never enough | registry-to-registry copy that preserves the digest | GitLab runner: Qdrant for `sim`, `gate-l1`, `load` and `agent-probes`; OpenObserve for `agent-probes` |

The CI job services are a different role from the runtime Qdrant and OpenObserve
images. `load.sh` pushes the single platform image of each from an OCI archive,
by tag: its registry manifest digest is the platform digest, never the
`images.txt` manifest-list pin (see above), so a digest reference to the pin
only resolves for a copy made registry to registry. The load procedure does not
put these digests in the registry; the CI services come from the mirror step.
For each of the two images, before the first pipeline that names it (OpenObserve
arrives with `agent-probes`) and whenever its pin changes: mirror the
`images.txt` digest by a registry-to-registry copy that preserves it into the
CI path (`CI_APPROVED_REGISTRY`), where the CI pull-only robot can read it and
the runner's `allowed_services` covers it. Prove it with `skopeo inspect`
against the `images.txt` digest before relying on it; a repository shared by
both roles must satisfy both forms. `tests/test_ci_gitlab_parity.py` keeps
every service reference equal to its `images.txt` pin in that form and refuses
a tag. [ADR-0009 §4](adr/0009-gap-fork.md#4-release-import-procedure), step 1
("Job services"), says when this step is due before an import is pushed and
what fails without it; its step 2 is the order that proves the jobs before
they gate.
Registry-side tag immutability, retention and scanning remain Quay policy,
not repository behavior.

Release pipelines run from a protected tag: the tag pipeline runs the same jobs as
a merge-request pipeline, and `hygiene` fails a tag pipeline whose ref is not
protected. Protect the release tag pattern and limit creation to release owners in
GitLab; the repository cannot enforce that setting. `CI_APPROVED_REGISTRY` has no
default, so with it unset the job images do not resolve and every job fails to
start. The tag name pattern is an operator choice.

Platform compatibility profile. These are requirements to verify, not recorded
site facts. The site records the installed value, the person who supplied it and
the date in its protected release record; unknown rows block only their dependent
lane, and an unknown executor is never assumed to provide Docker, privileged
containers, a writable host or cluster access.

| Area | Requirement | Used by |
|---|---|---|
| GitLab | 17.0 or later, with every feature in the [17.0 feature audit](#gitlab-170-feature-audit); the site does not disclose its minor version and nothing here depends on it | all pipelines |
| Runner | Tags `gate` (ready merge request and tag pipelines) and `wip` (branch and draft merge request pipelines), or one tag for all from the project variable `CI_RUNNER_TAG`; linux-amd64; an executor that starts job and service images from the approved registry with a service alias; reads `CI_TASK_ARCHIVE` and `CI_BM25_CACHE_DIR` from the runner; maximum job timeout at least 40 minutes; no route to PyPI, Docker Hub or GitHub | all GitLab jobs |
| Python packages | none acquired: the dev kit job image holds the dev lock installed, and `prepare_python.py --kit` installs only the checkout, with no index | `.py-base` |
| Quay | Release version recorded; Docker v2 API reachable by `skopeo`; a push identity for the five runtime paths; pull access for cluster and runner; organization layout may differ from upstream paths | `load.sh`, runner |
| OpenShift | Namespace-scoped deployer; `restricted-v2` SCC with no `anyuid`; RWO block storage for Qdrant (NFS only for the read-only corpus); ClusterIP-only Qdrant; no Route to the agent or Qdrant | deploy, ingest |
| Models | Platform-owned HTTP gateway and per-leg Secret references; no models hosted here | agent, ingest |

Site qualification of the actual versions and permissions is separate site work and
is not claimed by this table.

<a id="gitlab-170-feature-audit"></a>
#### GitLab 17.0 feature audit

Every GitLab feature the repository depends on, checked against the GitLab
docs at tag `v17.0.0-ee` (`gitlab-org/gitlab`, `doc/`). Nothing reads a feature
introduced after 17.0. `tests/test_ci_gitlab_parity.py` refuses
`CI_MERGE_REQUEST_DRAFT` (17.10), and `.gitlab/CODEOWNERS` uses no `!` exclusion
(17.10 behind a flag, 17.11 GA).

| Feature | Used by | Version note in the 17.0 docs | 17.0 doc (`doc/` path) |
|---|---|---|---|
| `workflow:rules` with `variables`; `rules:if` with `==`, `!=`, `== null`, `=~ /re/i` and `&&` | `.gitlab-ci.yml` | documented, no later note | `ci/yaml/index.md#workflowrules`, `ci/jobs/job_rules.md#compare-a-variable-to-a-regular-expression` |
| `workflow:auto_cancel:on_new_commit`, `workflow:rules:auto_cancel` | `.gitlab-ci.yml` | GA in 16.10 | `ci/yaml/index.md#workflowauto_cancelon_new_commit` |
| `interruptible`, also on trigger jobs | every job, `lanes` | trigger jobs from 16.8 | `ci/yaml/index.md#interruptible` |
| `default` (`image`, `interruptible`, `tags`), `extends`, `stages`, `variables`, `GIT_DEPTH` | `.gitlab-ci.yml` | documented, no later note | `ci/yaml/index.md#default` |
| `tags`, `image` and `services:name` with CI/CD variables; a literal `services:alias`; two services in one job | all jobs, `sim`, `gate-l1`, `load`, `agent-probes` | documented, no later note | `ci/yaml/index.md#tags`, `#services` |
| Job `variables` passed to the job's service containers; a variable value that references `CI_COMMIT_SHA` (no persisted variable) | `agent-probes` (OpenObserve settings; no `services:variables`, `command` or `entrypoint`) | documented, no later note | `ci/services/index.md#passing-cicd-variables-to-services`, `ci/variables/index.md#use-cicd-variables-in-other-variables` |
| `parallel: N`, `needs`, `timeout`, `artifacts` (`paths`, `when`, `reports:junit`) | `test`, `lanes`, every job | documented, no later note | `ci/yaml/index.md#parallel`, `#timeout`, `#artifactsreportsjunit` |
| `trigger:include:artifact`, `trigger:strategy: depend`, `trigger:forward:yaml_variables` | `lanes` | `forward` GA in 15.1 | `ci/yaml/index.md#triggerforward`, `ci/pipelines/downstream_pipelines.md` |
| Draft detection by title (`Draft:`, `[Draft]`, `(Draft)`, any case) through `CI_MERGE_REQUEST_TITLE` | `workflow:rules` | documented, no later note | `user/project/merge_requests/drafts.md`; `lib/gitlab/regex/merge_requests.rb` (`merge_request_draft`), read by `MergeRequest#draft?` in `app/models/merge_request.rb` |
| Predefined variables: `CI_PIPELINE_SOURCE`, `CI_COMMIT_TAG`, `CI_COMMIT_BRANCH`, `CI_COMMIT_SHA`, `CI_COMMIT_REF_PROTECTED`, `CI_DEFAULT_BRANCH`, `CI_OPEN_MERGE_REQUESTS`, `CI_MERGE_REQUEST_TITLE`, `CI_MERGE_REQUEST_IID`, `CI_MERGE_REQUEST_SOURCE_BRANCH_SHA`, `CI_MERGE_REQUEST_TARGET_BRANCH_SHA`, `CI_MERGE_REQUEST_DIFF_BASE_SHA`, `CI_NODE_INDEX`, `CI_NODE_TOTAL`, `CI_PROJECT_DIR`, `CI_PROJECT_ID`, `CI_PROJECT_PATH`, `CI_PIPELINE_ID`, `CI_JOB_URL`, `CI_API_V4_URL`, `CI_SERVER_URL` | `.gitlab-ci.yml`, `scripts/gap/ci_status.py` | documented, no later note | `ci/variables/predefined_variables.md` |
| CODEOWNERS: sections, optional `^[Section]`, `[Section][N]`, default section owners, `*` and path entries, user and group owners | `.gitlab/CODEOWNERS` | documented, no later note | `user/project/codeowners/reference.md` |
| REST: `GET /projects/:id`, `/pipelines` (`sha`, `order_by`, `sort`), `/pipelines/:id`, `/pipelines/:id/jobs`, `/pipelines/:id/bridges`, `/repository/commits/:sha`, `/repository/commits/:sha/merge_requests`, `/merge_requests/:iid` (`head_pipeline`), `/jobs/:id/artifacts`, `/jobs/:id/artifacts/*path` | `scripts/gap/ci_status.py` (`read_api`) | documented, no later note | `api/projects.md`, `api/pipelines.md`, `api/jobs.md`, `api/commits.md`, `api/merge_requests.md`, `api/job_artifacts.md` |
| REST: `POST /projects/:id/merge_requests/:iid/notes` | `gate-l1` (optional `GITLAB_TOKEN`) | documented, no later note | `api/notes.md` |
| Settings: protected branch with **Require approval from code owners** and approval rules (Premium); merge method **Merge commit**; squash **Do not allow**; **Pipelines must succeed**; protected tags with **Allowed to create**; **Auto-cancel redundant pipelines**; project access token scope `read_api` | ADR-0009 §6, this section | documented, no later note | `user/project/protected_branches.md`, `user/project/merge_requests/methods/index.md`, `user/project/merge_requests/squash_and_merge.md`, `user/project/protected_tags.md`, `ci/pipelines/settings.md`, `user/project/settings/project_access_tokens.md` |

### Shared LiteLLM configuration

`GATEWAY_BASE_URL=https://sample-api/v1` illustrates the shared API-base
convention; replace the example URL with the platform endpoint. The operator
loader resolves unset `EMBED_BASE_URL`, `LLM_BASE_URL`, `RERANK_BASE_URL` and
`CONTEXT_LLM_BASE_URL` to it before rendering. Explicit operation-specific
URLs take precedence. A caller value beats the operator file for the same
setting. With no shared setting, the explicit per-operation URLs apply
(`EMBED_BASE_URL` is required). Clients append operation
paths without adding another `/v1`.

Model settings are opaque gateway aliases: for example `EMBED_MODEL=embedding-v1`
and `LLM_MODEL_REASONING=code`. No upstream-name lookup or intent-based routing
is performed. Reranking and contextual embedding remain opt-in and require
their own configured model aliases when used. Embedding dimension and immutable
revision remain explicit; switching an alias's underlying representation still
requires the existing deliberate migration.

`GATEWAY_API_KEY_SECRET_KEY=api-key` selects one data key in the Secret named by
`GATEWAY_API_KEY_SECRET`. Helm exposes that same Secret reference through the
existing per-operation runtime variables, including contextual ingestion.
Direct Helm users set `gateway.apiKeySecretKey`; an empty value keeps the
default per-leg data keys. The API key value never enters Helm values or `airgap.env`.

## 7. CI inventory

GitHub runs unit, sim, gates, bench, load, the path-filtered multi-peer HA
lane (three-peer placement/peer-loss fixture), connected E2E,
and the dry-run gate; air-gap GitLab runs hygiene, lint/types, the unit suite
in four shards, hazards, the sim tier, gate-l1, the load tier and the agent
probes only (no e2e, deploy, multi-peer docker, GHCR, or
PDFs/tokens/hostnames in file). `load` runs GitHub's `qa:load` Task and
`agent-probes` GitHub's `tests/live_agent_probes.py` selection, each under
GitHub's timeout, with Qdrant, and for the probes OpenObserve, as job services
at the `images.txt` digests in place of local Docker containers; the site
registry paths are `qdrant/qdrant` and `openobserve/openobserve`, which the
CI pull robot and the runner's `allowed_services` must cover
([image roles](#quay-image-roles) has the mirror step). Job variables reach
every container of a job pod: the Qdrant service receives the `ZO_*` settings,
and the OpenObserve service every project or group variable the job gets.
Each of the two jobs takes about two minutes on GitHub's hosted runners; their
time on one CPU of the `gate` slot is not measured here: the branch pipeline
of an import runs both on `wip`, and their durations from it are written in
the release record
([ADR-0009 §4](adr/0009-gap-fork.md#4-release-import-procedure), step 2).
`scripts/gitlab_lanes.py` is the one map from classifier lane to GitLab job:
`eval_retrieval` is produced by `gate-l1`, as on GitHub, and `ha` and
`packaging` are NOT RUN. Merge request and
tag pipelines run every GitLab lane on the `gate` runner tag, a draft merge
request (by its title) every lane on `wip`; branch pipelines
run on `wip` and select lanes with the fail-closed classifier through a child
pipeline (`agent-probes` also for the inputs GitHub's own selector names in
`agent-probes.yml`, read from that file); a newer commit cancels the older
pipeline on the same ref, never a tag pipeline (ADR-0009 section 2). GitLab
unit, sim, load and probe
reports reject any skipped or xfailed test (`scripts/check_junit_clean.py`).
`test`, `load` and `agent-probes` refuse an ambient `PYTEST_ADDOPTS` or
`PYTEST_PLUGINS`, no job sets a pytest option as a variable, and no job
retries. The `load` and `agent-probes` reports must also hold exactly the
tests that an independent collection of the job's selection yields, and the
probe report the named witnesses GitHub's acceptance requires of that lane
(`LANE_WITNESSES` in `scripts/acceptance_evidence.py` owns the names);
`tests/test_ci_gitlab_parity.py` pins the correspondence and failure propagation. Job meaning stays aligned across the two files; only e2e-scale jobs
live in `.github/workflows/e2e.yml`.

- `ci.yml`/`load.yml`/`ha.yml`/`agent-probes.yml` run on
  `pull_request` and nightly (`schedule`, staggered UTC) plus
  `workflow_dispatch`, never on push to `main`;
  candidate acceptance reads only `pull_request`-event runs. Triggers, path
  allow-lists, sharding and job wiring are owned by the workflow files.
  `agent-context.yml` has no path filter (root-only AGENTS changes still run
  `qa:context`); `bench.yml` is the only docs-path-ignore lane.
- `e2e.yml` builds images on PRs but pushes only on main push/schedule/dispatch;
  its `build` job is an all-success join, and packaging/acceptance/rehearsal
  consume only verified bundle artifacts. Heavy jobs (`airgap-package`,
  `airgap-acceptance`, `kind-live-rehearsal`, `airgap-rehearsal`) are
  nightly/dispatch only; PRs never touch the lab cluster. The lab OpenShift
  rehearsal stays secret-gated, and a skipped lab job supplies no OpenShift
  verification.
- Policy: least-privilege permissions, timeouts, a top-level concurrency group
  (cancel-in-progress on PRs; main runs share `ci-main` and never cancel) and
  SHA-pinned third-party actions. `load.yml`/`ha.yml` fail closed
  on skips (`qa:ha` requires at least one pass). `coverage.yml` is advisory and never a
  required check. `bench.yml` is never a PR gate and keeps its measurement
  phases sequential. No GPU work is added, and neither the runner nor path
  classification authorizes new network access or cluster operations.
- CI installs the pinned host Task into `.tools/bin` and dispatches through
  `run-task.sh`, checksum-verified, with no public download; offline GitLab
  links the dev kit image's Task and Helm after checking them against their
  pins, and mounts the approved Task archive for the artifact tests. See
  [tool preparation](task-runner.md#installation).
- Pinned third-party versions live in-repo (kubectl + sha256, helm, kind, node
  image); the local-path provisioner manifest is pinned to a source commit and
  sha256-verified.
- The local vLLM launcher resolves (never probes) flags from the `serve` Budget
  profile; values are owned by `install_and_ops.md` §3.6 and
  `src/mainframe_rag/serve/`.

### Release rehearsal lanes and fixes

All acceptance lanes consume `sneakernet-bundle-<full-sha>` from the same factory
run, verify its outer checksum, extract into a fresh directory and bootstrap its
repository. Each Kind lane has its own runner and disposable cluster. Diagnostics
include actual runner CPU, RAM and disk capacity; cleanup runs even after failure.

| Job / lane | Real services and assertions |
|---|---|
| `airgap-acceptance` | Static dry-run (no cluster, no egress block): fresh bundle integrity/bootstrap, manifest SHA, explicit shared-reasoning and embedding-only configurations, and both pull-secret render branches |
| `kind-pipeline` | Authenticated registry, real product containers, real LiteLLM/PostgreSQL, synthetic ingest, search and application streams |
| `kind-gateway-chat-{upstream,malformed,truncated}` | Three isolated clusters, one reasoning fault each through real LiteLLM, application failure contracts and healthy recovery |
| `kind-gateway-embed-{upstream,malformed,dimension}` | Three isolated clusters, one embedding fault each through real LiteLLM and healthy recovery |
| `kind-gateway-auth` | Wrong/missing credentials, untrusted CA, hostname mismatch and reasoning deadline, followed by healthy gateway/application recovery |
| `kind-lifecycle-chart` | Three-worker Kind; first-party chart fresh/repeat/update/failure/rollback/redeploy sequence with PVC guards, then the next ordinary pipeline, all behind the egress boundary |
| `kind-lifecycle` | Independent three-worker Kind; synthetic snapshot recovery, PVC identity, Qdrant/agent/OpenObserve replacement, old trace persistence and repeat pipeline |
| `kind-shared-gateway` | Same live pipeline/probe/contracts/smoke but through the shared `GATEWAY_BASE_URL` fallback and the single `api-key` Secret data-key; explicit per-operation URLs stay unset so fallback is exercised |
| `kind-rerank` | Same live pipeline behind the egress boundary with `RERANK_ENABLED=true` through the test gateway: the minted per-leg `rerank-api-key` reaches the pod through its Secret reference, the gateway refuses a wrong, absent or other-leg key on both rerank routes, one scoped search is one stand-in call, the score route being unavailable is served by the rerank route, a scoped search with rerank on differs from rerank off only by the stand-in's scores (gateway call count the causal check), and with every rerank route down non-identifier search fails closed with the fixed `retrieval failed` message while `/healthz` is 503 with the rerank leg unready, then recovers |
| `kind-gap-rehearsal` | Not gating until its first green run on `main`; a green run on the commit a release is cut from is required before a gap release that replaces a layer is promoted. Same live pipeline, then a gap release of the same bundle with one visible `src/` change: packed, signed with a key generated in the job, verified, bootstrapped into a second workspace and rehearsed (`airgap:load`, `airgap:deploy`) in a second namespace while the first keeps serving; the change is read from the running agent; three refusals; then the same release is promoted into the first namespace from a third workspace, rolled back to the base release from the base's own workspace (base image ids, base version, `airgap:smoke`) and deployed again; and each layer-replaced image is compared with a factory build of the same commit. Steps, the meaning of "equal" and the limits: [gap release runbook](runbooks/gap-release.md#kind-rehearsal-lane-and-factory-differential) |
| Manual release Kind lane | Both real models through the authenticated TLS gateway on the same signed bundle ([release gate](release-verification.md)); SCC, Service CA, Routes, node pulls and egress are verified on the site |

<a id="kind-rerank-lane"></a>
#### Rerank rehearsal (`kind-rerank`)

Owners: `scripts/ci/test-gateway.yaml` (the `mock-rerank` model and the
`/v1/score` pass-through, shaped like `scripts/run_local_gateway.sh`),
`scripts/ci/mint_gateway_keys.py` (a real key scoped to `mock-rerank`),
`scripts/mock_vllm.py` (the stand-in and its request counters) and
`scripts/ci/rerank_rehearsal.sh`. Only this lane sets `RERANK_ENABLED=true`
(per-leg keys, `RERANK_BASE_URL` the test gateway, `RERANK_MODEL=mock-rerank`);
every other lane keeps rerank off and its expected results.

The stand-in scores candidate *i* of *n* as *(i+1)/n*, so reranking exactly
reverses the order the agent hands over.

What the lane proves: the Deployment carries a distinct per-leg rerank key from
its Secret reference; the real gateway accepts it on `/v1/score` and
`/v1/rerank` and refuses a wrong, absent or other-leg key before the stand-in
sees a request; with `score_first` one scoped search is one `/v1/score` call and
a score route that is unavailable is served by `/v1/rerank` with the same
scores; a scoped `/v1/search` with rerank on is the exact reversal of the same
search with rerank off (same candidates, fusion scores unchanged, stand-in call
count 1 versus 0); with every rerank route unavailable, non-identifier search
returns the fixed `502 upstream_error "retrieval failed"`, identifier lookups
still serve (they bypass rerank), and `/healthz` is `503` with `rerank: false`;
the leg and the next search recover when the routes return. Both endpoint
orders and their fallbacks are pinned in `tests/test_rerank.py`.

What stays site-only: the real rerank endpoint, its key and TLS, its model and
latency, and ranking quality (golden-set evaluation owns that; the stand-in
carries no relevance signal). Fail-closed on exhaustion is the current contract
([serving contract](agent.md#serving-contract)); the lane asserts it and does not
change it. The lane's assertions run only in a `workflow_dispatch` or `main`
Kind run; the same scripts' logic is covered hermetically by
`tests/test_ci_gateway.py`.

<a id="kind-egress-boundary"></a>
#### Egress boundary in the Kind lanes

Every Kind lane bootstraps the signed bundle and runs the operator flow (image
import, validate, deploy, ingest, smoke, application contracts, fault and
lifecycle sequences) with public egress blocked by the kernel packet filter,
not by mocking. `scripts/ci/egress_gate.sh` owns the rules and
`scripts/ci/egress_probe.py` owns the probe.

- **Before the boundary** (public network allowed): tool installs, the Kind
  node image, the registry image, the provisioner and the platform stand-ins'
  third-party images (real LiteLLM and PostgreSQL; the provisioner's helper
  image is pre-pulled on every node). These stand in for what the platform
  already provides in the gap. The helper scripts come from a separate
  checkout, never from the operator workspace.
- **Behind the boundary**: bundle verification, extraction and `bootstrap.sh`
  (a fresh workspace from the bundle only), every later operator step, and all
  pods. Host processes run with a dedicated primary group whose `iptables`
  OUTPUT owner-match accepts only loopback and the Kind network and REJECTs
  everything else, DNS included. A `DOCKER-USER` rule REJECTs traffic leaving
  the Kind network, which covers node image pulls and pod egress. Only bundle
  images, loaded into the lane's authenticated TLS registry, can be pulled.
- **Not blocked**: the GitHub runner agent, the Docker daemon and its embedded
  resolver (a pod can resolve a public name but cannot connect), the setup
  steps, and the post-mortem and teardown steps. IPv6 is gated only when
  `ip6tables` exists (a warning otherwise). This is a rehearsal boundary, not a
  security control; gated commands run with `no_new_privs` so they cannot lift it.
- **Proof in each run**: a public-reachability control before the gate; a probe
  that must fail for public addresses and names, and a failed public download,
  behind it; the registry and API controls that must still succeed; the same
  blocked probe from the mock-vLLM pod and the application pod, with an
  in-cluster control; and non-zero REJECT packet counters for both rule
  classes. `egress_gate.sh run` refuses to start when the rules are absent.
  Pod egress is also denied in the cluster: the boundary step applies a default-deny
  egress NetworkPolicy (kindnet, the Kind CNI, enforces egress) to the lane namespace
  allowing only cluster DNS, pods of that namespace and the API server (a
  CI-only manifest; the product chart has no egress option). The host rules alone
  were seen to miss a pod connect to a public address.
  Because that policy stops pod connects before the host, a probe from each Kind
  node's own network namespace (outside NetworkPolicy) exercises the host rule, so
  `require-hits nodes` proves the host and node-forward rules; the pod-level
  NetworkPolicy is proven by the pod probes only (no counter). The
  `kind-lifecycle-chart` lane's `$NS-chart` namespace has no egress policy and
  relies on the host rules alone.
  The counters and rules are retained as `diagnostics/egress-gate-*.txt`.
- **Maintenance**: a step added after the boundary must use the gated `shell:`
  or be listed as post-mortem in `tests/test_egress_gate.py`. A new public
  dependency of the operator flow fails the lane by design; supply it from the
  bundle or the platform stand-ins, never by loosening the rules.

The `kind-lifecycle-chart` lane behind the boundary is the single A to repeat A
to B to failed B to rollback sequence: the injected failed B fails at the image
pull against the internal registry, rollback restores A, B is redeployed, A is
redeployed explicitly, and the next ordinary `pipeline.sh` deploy then succeeds.
A and B differ by one rollout mark on the same signed images and chart;
two separately signed releases and the hotfix import loop remain open site work.

Only computation behind LiteLLM is deterministic in the Kind lanes. The existing
`mock_vllm.py` uses explicit model IDs, 1024-dimensional embeddings, an explicit
`EMBED_MODEL_REVISION` stand-in (`mock-embed@ci`), synthetic
citation output and controlled faults. Mock citations establish interface
behavior, not answer quality. The mock, CI deployment helpers and gateway module
are excluded from application images and production manifests.

The rehearsal now configures **both** embedding and reasoning URLs through the
real test gateway. The `pipeline`, gateway fault and lifecycle lanes keep
explicit per-operation URLs and per-leg Secret keys; the `shared-gateway` lane
instead sets only `GATEWAY_BASE_URL` and `GATEWAY_API_KEY_SECRET_KEY=api-key`
(one virtual key for both mock models) so `common.sh` fallback and the shared
Secret reference are exercised live. Service existence is awaited before readiness checks. Fault
transitions wait for the requested mock state through the actual upstream Service,
so a rollout's success cannot leave a test hitting the old backend state.
The gateway's configuration and strict-finish module share a projected volume;
there is no nested read-only `subPath` mount to fail during container creation.

`scripts/ci/check_gateway_rendering.py` checks the selected source mode and
parses the final rendered Kubernetes YAML through `kubectl patch --local`
with an empty merge patch. It matches each resource/container/env identity:
agent LLM/embed/rerank and ingest embed/context URLs and mandatory Secret
name/data-key references, including dormant legs. Quote formatting is not
an invariant: the rehearsal's local ingest resource patch can remove quotes
without changing a reference. Missing/duplicate consumers, wrong precedence,
wrong model aliases, optional or plaintext keys, and unresolved placeholders
fail with an attributable nonsecret message. The gate's required
`--context-model` expectation compares both the operator source and ingest
`CONTEXT_LLM_MODEL`, independently of the reasoning alias. The shared-gateway
lane explicitly expects an empty dormant context alias; configured aliases
must round-trip exactly, including delimiters and whitespace. Its retained JSON
projects only five consumer identities, sanitized endpoint locations, Secret reference
names/keys, and fixed errors; no Secret data or unrestricted env/YAML dump.
Local decoding has a 30-second timeout; diagnostic reference/host strings are
bounded to 253 characters, with credential/query/fragment and nonstandard path
data omitted from endpoint projections. These are CI diagnostic controls, not
new model-operation timeouts or production defaults.
The following reasoning/complete-stream and application-contract steps still
must run successfully on the same final candidate bundle. Local rendering or
synthetic signed-handoff tests do not supply that final-tree Kind evidence.

`probe_gateway.py --require-reasoning --stream` fails when reasoning is absent,
the stream reports an error, no successful finish arrives, or `[DONE]` is missing.
The local/CI `strict_openai` provider rejects missing provider finish state before
LiteLLM can turn it into a successful finish. This is the approved gateway-only
LiteLLM import exception. Served model IDs and application contracts remain the
same; production's platform gateway must provide equivalent protection.

The production SCC fixes remove fixed Qdrant/OpenObserve identities and make the
application's required work paths group-0 writable. OpenObserve uses `Recreate`
for its single RWO volume, avoiding concurrent-writer locks during redeployment.

### Image identity across archive and registry formats

Record the requested upstream pin, platform/archive manifest digest, image config
digest, loaded registry manifest digest and actual pod `imageID`. The bundle's
OCI archives keep the registry's manifest bytes, but a manifest-list pin is not
the platform digest, and a registry may re-serialize a pushed manifest, so
those manifest digests can differ. Verify the archive signature/checksums and
its manifest against the bundle first, then verify identical image config/rootfs
diffIDs across the load, and the running digest against the loaded registry.
Do not compare an archive digest blindly to a registry digest or accept a tag
alone. Capture all five images.
Implemented, as one chain bound to the signed MANIFEST:

1. `pack.sh` records `<image>_config_digest` for all five images next to the
   archive `<image>_digest`, both read from the verified OCI layout. `load.sh`
   re-reads every archive the same way and refuses one whose blobs, digest or
   config differ (before any push), then reads each pushed tag back and requires
   the packed config digest and layer count; it prints `ref@registry-manifest-digest`.
2. `deploy.sh` (every entry path: after `load`, `pipeline.sh --skip-load`,
   standalone `airgap:deploy`) and `ingest.sh` read the registry tag back
   **before any cluster change** and require a single-image manifest with the
   packed config digest. Missing tag, swapped tag, manifest list, or a MANIFEST
   without `<image>_config_digest` (older bundle: repack) stop with a fixed
   message and no mutation. The check shares `load.sh`'s read-back options
   (`SKOPEO_ARGS` access options, `INSECURE_REGISTRY`) and needs `skopeo` and
   `python3`. `image_manifest.py` owns config-digest and layer structure parsing
   for pack/load/deploy/ingest; load additionally binds the archive manifest
   checksum and compares layer counts across serialization.
3. The first-party images (agent, ingest, OpenObserve, otelcol) are then rendered
   as `repository@sha256:<registry manifest digest>` (`IMAGE_DIGEST_<ROLE>` →
   `map_values.py` → `images.<name>.digest`; the chart keeps the SHA tag only as
   the informational release identity). The digest only ever comes from this
   verification, never from the caller's environment.
4. The vendored Qdrant chart cannot render a digest (it appends
   `-unprivileged` to the tag and semver-compares the tag), and vendored-tree
   edits are not allowed. It stays tag-referenced; its verified digest is
   compared with the running pods instead. After rollout, `check_pod_images.py`
   binds each role to the named release Deployment/StatefulSet and container,
   using controller UIDs, selectors, the current Deployment ReplicaSet revision
   or StatefulSet update revision. It requires every desired replica's regular
   and applicable init-container repository and `imageID`, including completed
   init containers; unrelated Jobs and terminating old Pods cannot supply or
   invalidate this evidence. The deployer needs namespace-scoped list access to
   Deployments, StatefulSets, ReplicaSets and Pods. Missing workload/controller/status, a wrong
   repository, digest or replica count fails the deploy
   before the legacy-resource cleanup. Residual: between the read-back and the
   Qdrant pod pull, a tag could still move; the post-rollout check detects it
   after pods started, it cannot prevent it.
5. Dry-run and runs without a reachable packed MANIFEST (connected
   development) keep tag-only references and print a notice; they are not
   release-verified.
6. `prove.sh` repeats steps 2 and 4 after the deploy, read-only, for every enabled
   role and the ingest image, and refuses to run them without a packed MANIFEST
   ([prove](#prove)).

Not covered: signature/provenance of images beyond the signed MANIFEST, and any
registry-side tag immutability (a platform control).

<a id="deployment-policy"></a>
## Deployment maintenance policy

Hard boundaries from the root guide remain binding. CPython is 3.14 GIL;
Qdrant server and chart track 1.19.2 (client 1.19.0; server and client agree on major.minor, the chart matches the server; maintainer, 2026-10-23) and the unprivileged image. The connected
main factory is the only product image builder. App references use one exact
`ghcr.io/<owner-lowercase>/qdrant-pdf-rag-{ingest,agent}:<full-git-sha>` across tag,
push, render, pack and load (retag local `mainframe-rag/*` images before push).
Never short SHAs, latest product tags, `helm repo add` or builds in the gap.
Tests explicitly supply pending/recorded Open WebUI pins; do not assume the
production pin is pending. Lockfile/pin bumps are dedicated changes; refresh wheelhouse/BM25 on CPython 3.14
and rebuild connected images. Do not add unused dependencies or unpublished
extras such as `types-httpx2`; LiteLLM remains outside product dependencies.

The platform owns production models/gateway/Splunk/GPU operators. Local model
and gateway launchers stay out of product images/Helm/air-gap paths. The sole
LiteLLM import exception is `scripts/gateway/strict_finish.py` inside the pinned
local/CI gateway image: observe upstream finish, close the stream, fail closed
when state is unavailable, retain clean-EOF fault checks on pin bumps. Production
protection remains the platform's responsibility.

Preserve separate CI/prod Qdrant values and sizing. CI synthetic hash jobs never become
prod ingest; production has no EMBED_MODE key, RWO block data/work storage,
read-only caller corpus and three agent replicas. Qdrant chart IDs are explicitly
null; OpenObserve uses project-assigned IDs and `Recreate` for its single local-mode writer.
Agent and ingest image roots (source and baked BM25 snapshot included) are
read-only; only `/tmp` and ingest's existing `/work` mount accept writes.
The embedding runtime's usage telemetry is forced off: importing `mainframe_rag`
sets `ORT_DISABLE_TELEMETRY=1` (`src/mainframe_rag/__init__.py`) before onnxruntime
can load, whatever the environment says, so no agent, ingest or tool process writes
its device id or usage-event queue and none is sent. That holds for every process
that imports the package first (`python -m`, the console script, the scripts that
import it); a package module started by its file path is not covered, and nothing
in the repository starts one that way.
Never repair admission with `anyuid`. Verify an old trace survives replacement.

The agent's unauthenticated HTTP port is namespace-scoped by default through
the chart's ingress NetworkPolicy (rules, escape hatches and site-gated proof:
[compatibility decisions](#agent-networkpolicy)).
Never replace it with a Qdrant or agent Route, `anyuid` or a cluster-scoped
grant; a site that cannot use it sets `AGENT_NETWORK_POLICY=false` and records
its own restriction.

Keep placeholders in git, render fails closed on leftover tokens, quote scalar
environment values, and wire PULL_SECRET to Qdrant **and** agent/ingest. Deploy
and ingest arguments reject unknown flags before operations. Snapshot administration
runs in a temporary maintenance Job using the ingest image and write-key Secret;
serving remains read-only. The Argo CD pilot restore
([ADR-0016](adr/0016-argo-cd-pinned-to-signed-release.md) D10,
proposed) uploads from the bastion through a port-forward instead, with
this Job as the fallback. Jobs are deleted before re-apply because they are
immutable. TLS bundles retain every required trust root and mount only into the
application containers; missing ConfigMap/key fails closed. Gateway secrets use
per-leg Secret references, never plaintext keys in airgap.env.

Install/bootstrap, pipeline, migration and recovery recipes stay in their existing
owners: [install](install_and_ops.md), [ingest](ingest.md#publication-contract),
[local recovery](local-real-corpus.md), [release gate](release-verification.md).
Qdrant 1.19 snapshot file URIs must be under the configured snapshot directory;
require completed recovery, provenance/count/dimension and vector compatibility
before an alias. Never mix synthetic cleanup with preserved real-corpus resources.
Transfer the identical tested bundle; missing/failed release-gate checks block
promotion. Sizing-only overrides do not establish SCC, residency or distributed HA.

The air-gapped GitLab is a downstream fork ([ADR-0009](adr/0009-gap-fork.md)).
Production deploys only a verified signed release: outside dry-run, validate,
load, deploy and ingest refuse any other checkout (the
[executing-checkout guard](#4-signing-and-provenance), F1). Its connected
opt-out (`AIRGAP_UNVERIFIED_CHECKOUT=1`, accepted only with `CI_REHEARSAL=1`)
is never used in the air gap. The dev
workspace image is built only by the connected factory and reaches the site in
the separate signed dev kit, never in the release bundle
([image role](#quay-image-roles); kit licence check:
[licensing: dev kit](licensing.md#dev-kit)).
The bastion, dev and runner-job pods run that image from
[`deploy/workspace/`](../deploy/workspace/contract.json), and the
[isolation proof](#workspace-isolation-proof) records their
isolation. Gap releases follow the
[gap release runbook](runbooks/gap-release.md) and build nothing: every base
image layer is reused byte for byte, except that `scripts/gap/image_layers.py`
rewrites whichever of the `src/` and image-bound `scripts/` layers the tagged
commit changed, from that commit's git objects, after rebuilding the base
release's two layers byte for byte
([layer replacement](runbooks/gap-release.md#layer-replacement), ADR-0009 §5).

<a id="trace-backend"></a>
## Trace and metrics backend: OpenObserve (ADR-0006)

OpenObserve OSS is the only bundled backend; Jaeger is gone from the chart (an approved
default change). With `tracing.enabled=true` and an empty `tracing.endpoint` the chart
renders a single-node Deployment (local mode, replicas 1, `Recreate`, RWO PVC
`openobserve-data`, `openobserve.storage.size` default 10Gi, kept on uninstall), a ClusterIP
Service on 5080 (no Route or Ingress) and an egress-deny NetworkPolicy. The pod is restricted-v2
(non-root, no fixed IDs, drop ALL, seccomp RuntimeDefault, read-only root) and sets
`ZO_TELEMETRY=false`, `ZO_MODEL_PRICING_ENABLED=false`, `ZO_MMDB_DISABLE_DOWNLOAD=true`.
Egress is denied (DNS included) by the policy as well as by those settings; the policy needs an
enforcing CNI. The console is reached by port-forward only.

Settings (tracing off needs none of them):

- `images.openobserve` (`v1.1.2`) and `images.otelcol` (`0.160.0`): repository plus tag, like the
  other images; the digest pin lives in `images.txt` and is enforced at pack/load.
- `openobserve.runAsId` (operator key `OPENOBSERVE_RUN_AS_ID`, default unset): on plain Kubernetes such as the Kind lanes the image runs as root, so set one non-root id used as runAsUser/runAsGroup/fsGroup; leave unset on OpenShift, where restricted-v2 assigns the identity.
- `openobserve.credentialsSecretName` (default `openobserve-credentials`; an emptied name fails the
  render): the Secret must exist at deploy time (`deploy.sh` checks it) with keys
  `root-user-email`, `root-user-password`, `otlp-headers` (`Authorization=Basic <b64>`, read by the
  agent and ingest Job as `OTEL_EXPORTER_OTLP_HEADERS`) and `metrics-auth` (`Basic <b64>`, read by
  the collector). No credential value is in values or the ConfigMap. `deploy.sh` refuses a weak password before any mutation (`E_OPENOBSERVE_WEAK_PASSWORD`, value never printed). OpenObserve v1.1.2 refuses to start with a weak root password: `root-user-password` must be 8-128 characters with a lowercase letter, an uppercase letter, a digit and a special character.

`tracing.endpoint` set is the generic OTLP/HTTP escape hatch: the agent exports there, and no
OpenObserve or collector renders. Export stays fail-open.

**Metrics collector.** With `metrics.enabled=true` (and the bundled OpenObserve) the chart adds a
stateless `otelcol-contrib` Deployment (no PVC, no Service, same hardening). It scrapes
`rag-agent:8080/metrics` every 15s and forwards over OTLP/HTTP to
`http://openobserve:5080/api/default` with `Authorization` from `metrics-auth`.
`NetworkPolicy/otelcol-egress` allows only OpenObserve 5080, the agent 8080 and cluster DNS
(`openshift-dns`, `kube-system`), never the internet. `metrics.collector.enabled=false` skips it
(platform forwarding); `true` without metrics and the bundled backend fails the render.

**Disk-full headroom and the required site alert (S7).** A full `openobserve-data` volume makes
OpenObserve acknowledge writes (HTTP 200) while silently dropping records (400 acknowledged, 159
stored on v1.1.2). The product has no in-app signal for it: `zo_node_disk_usage` measures the
node root filesystem, not the data volume, and `ZO_DISK_CIRCUIT_BREAKER_ENABLED` refused nothing in
the v1.1.2 test (ADR-0006). Two controls are therefore required, and the chart ships no
PrometheusRule (it would depend on user-workload monitoring, which ADR-0006 replaces).
- **Headroom.** The retention budget is about 90 bytes per span: 14 days at the ADR-0002 bound is
  about 0.6 GB (6% of the 10Gi default; 30% with a 5x margin for less repetitive real spans).
  Keep `openobserve.storage.size` so the budget stays at or below 30% of the volume; re-measure on
  the site and grow the PVC before the budget passes that.
- **Alert (site-owned).** Alert on the platform's kubelet volume metrics for PVC `openobserve-data`:
  `kubelet_volume_stats_used_bytes / kubelet_volume_stats_capacity_bytes` above 0.70 (the margin
  between the 30% budget and a full volume), routed to the site's on-call destination. This is a
  required item on the site-check list below the ADR-0006 open checks.

<a id="docs-front-end"></a>
## Docs front end: Open WebUI (ADR-0007)

**Naming.** *Rosetta* is the site-facing name of the docs
assistant: the Open WebUI model users pick, the Route host (suggested example
`rosetta.apps.<cluster-domain>`, a placeholder), the AD FS client name and the user docs. Code
identifiers stay `mainframe_rag`, `mainframe-rag` and the Pipe (Function) ID `mainframe_rag_docs`; Open
WebUI's own branding stays unmodified (ADR-0007 L1).

Open WebUI is the main docs platform and is **on by default**
(ADR-0008), the only front end: there is no UI fallback (ADR-0018). It is a front end for the docs corpus and a
client of the agent: its only models are the repository docs Pipe's answer-depth entries
over `/v1/chat` ([answer depth](#owui-answer-depth)). It
holds no gateway key and no model connection (unless a team tool is enabled:
[Splunk gateway](#splunk-gateway-deploy), [GitLab gateway](#gitlab-gateway-deploy)), and it does no retrieval of its own. The image pin
is recorded in `images.txt`; the 2026-10-24 Kind trials are interim and partial
(runs 1-2 of the Kind qualification, not a clean pass; open residuals are listed
in the trial records), and every pin import re-runs the ADR-0007 conditions
(ADR-0008 item 2). The environment variable
names, uvicorn TLS arguments, Functions API used by the Pipe installer and chat table layout
used by the purge are those of the pinned v0.13.4 build (re-read for that pin; the tables the purge
reads did not change from v0.12.3). The `openwebui` container also sets `ORT_DISABLE_TELEMETRY=1`,
unconditionally: it is onnxruntime's opt-out from usage telemetry, set because the image carries its
own Python packages and whether its onnxruntime loads, and at which version, has not been inspected
(the init container and the purge sidecar on that image run repository scripts that import neither).

**Enabling it at a site (default).** A site that does nothing gets Open WebUI, so the deploy
refuses until the site supplies every required input. Both layers refuse before any cluster change:

- `airgap.env` layer (`validate.sh`, `map_values.py`): refuses with one fixed message that names the
  missing keys (never values), from `OPENWEBUI_SECRET`, `OPENWEBUI_HOST`,
  `OPENWEBUI_OIDC_PROVIDER_URL`, `OPENWEBUI_OIDC_CLIENT_ID`, `OPENWEBUI_OIDC_ALLOWED_ROLES`,
  `OPENWEBUI_OIDC_ADMIN_ROLES`, `OPENWEBUI_IDP_EGRESS_CIDRS`, and
  names the opt-out `OPENWEBUI_ENABLED=false`. `ROUTE_DESTINATION_CA_FILE` is not an operator input on
  the live path (deploy fetches the service CA); only a dry-run render of the Route needs it.
- Chart layer (direct `helm template/upgrade`): the same eight inputs as chart values
  (`openwebui.secretName`, `host`, `oidc.providerUrl`, `oidc.clientId`, `oidc.allowedRoles`,
  `oidc.adminRoles`, `idpEgress.cidrs`, `route.destinationCA`); the render fails with a fixed message
  naming the missing values and `--set openwebui.enabled=false`. The schema also refuses an absent or null `oidc.groupClaim`, `oidc.rolesClaim` and `idpEgress.port`
  (a null port would otherwise render an egress rule open to all TCP ports). A half-configured Open WebUI is
  never rendered, and there is no placeholder host or local-login fallback.
- Opt out: `OPENWEBUI_ENABLED=false` in `airgap.env` (the mapper writes `openwebui.enabled: false`)
  or `--set openwebui.enabled=false`. The opt-out render is byte-identical to a chart without Open
  WebUI (tested).
- Test inputs: `charts/mainframe-rag/ci/openwebui-site-values.yaml` holds obviously fake values
  (`example.invalid`, TEST-NET CIDR) for lint and render tests, `artifacts:app-helm-*` and the
  `airgap:dryrun` stand-ins (with `openwebui-route-ca.pem` as the route CA). Never use them at a site.

**Upgrade consequence for existing sites.** A site upgrading from a release that predates this
default and whose `airgap.env` has no `OPENWEBUI_*` keys fails validation at the next
`airgap:validate`/`airgap:deploy`, before any cluster change, and keeps running the previous
release. Either supply the inputs and the Secret (procedure below) or set `OPENWEBUI_ENABLED=false`
to keep today's render unchanged. Scripts and CI that call `map_values.py` or `helm template`
directly need the same choice. The image pin must also be recorded and bundled (step 1 below) before
an enabled deploy can pass.

**What `OPENWEBUI_ENABLED=true` (`openwebui.enabled`) renders.** With it off, the render is
byte-identical to a release without it (tested). The chart owns the objects and their
hardening (`Deployment/rag-openwebui` with the chat-purge sidecar, `Service`, reencrypt
`Route`, `NetworkPolicy/rag-openwebui`, the Pipe ConfigMap, the optional IdP CA
ConfigMap); [ADR-0007](adr/0007-open-webui-docs-front-end.md) owns every condition those
objects must satisfy, and [openwebui-dev.md#gate-map](openwebui-dev.md#gate-map) maps each
gate to its proof. Two site-facing consequences: the ingress NetworkPolicy is the
zero-egress control (it needs an enforcing CNI, and the site provides that evidence), and
the Route-exposure preflight refuses any other Route in front of `rag-openwebui` whether
the front end is on or off.

IdP CA (optional, `OPENWEBUI_IDP_CA_FILE` / `openwebui.oidc.caBundle`): when the IdP's
TLS certificate comes from an enterprise CA (usual for AD FS), the PEM becomes
`ConfigMap/rag-openwebui-idp-ca` and a `ca-trust` init step mounts one combined bundle via
`SSL_CERT_FILE` / `REQUESTS_CA_BUNDLE` for sign-in and token refresh; a changed CA rolls
the pod. Without it, sign-in fails at the server-side discovery call; a public-CA IdP needs
nothing. Mapping, the chart render and the init step each refuse an unreadable, blank,
non-certificate or corrupted bundle with fixed text without printing the value, so a bad
bundle cannot yield a Ready pod whose sign-ins fail. Token exchange stays disabled
(`ENABLE_OAUTH_TOKEN_EXCHANGE=false`), and so does the ID-token cookie
(`ENABLE_OAUTH_ID_TOKEN_COOKIE=false`, [below](#adfs-ldap-only-rule-form)).

**What the identity team registers.** One confidential OIDC client on the organisation's IdP
(AD FS, or Keycloak in front of it):
- Redirect URI: `https://<OPENWEBUI_HOST>/oauth/oidc/callback`. Scopes: `OPENWEBUI_OIDC_SCOPES`,
  default `openid email profile groups offline_access` (the IdP must permit every scope; for
  `offline_access` or its refresh-token equivalent: without a refresh token Open WebUI deletes the
  session near token expiry and can fall back to an older session's token, per the Kind trial).
  Client authentication by client secret.
- The **ID token** must carry the e-mail claim (`OPENWEBUI_OIDC_EMAIL_CLAIM`, default `email`),
  the group claim (`OPENWEBUI_OIDC_GROUP_CLAIM`, default `groups`) and the roles claim
  (`OPENWEBUI_OIDC_ROLES_CLAIM`, default `roles`). Open WebUI v0.13.4 reads them from the ID
  token. It calls userinfo only when the e-mail or username claim (`OPENWEBUI_OIDC_USERNAME_CLAIM`,
  default `name`) is missing there, and userinfo wins on a conflict. AD FS userinfo returns only
  `sub`, so AD FS issues these claims through issuance rules (below).
- Group values must be **names, not SIDs** (AD FS "Token-Groups - Unqualified Names"; in Keycloak,
  a group-membership mapper with full group path off). Groups are re-synced on every login.
- Roles claim values: `OPENWEBUI_OIDC_ALLOWED_ROLES` lists the roles whose holders become Open
  WebUI users (all employees in the pilot). `OPENWEBUI_OIDC_ADMIN_ROLES` lists the roles of the
  named owners who are Open WebUI admins. Admins can still read chats through the database or a
  Function (ADR-0007 S3), so keep that group small.
- The roles claim must be in **every** ID token. The IdP issues the baseline value `signed-in`
  to every user it authenticates, plus the group roles. Open WebUI v0.13.4 recomputes the role
  at every sign-in only when the claim is present: if the claim is missing, an existing user
  keeps the stored role, so a removed admin stays admin. Neither role list may contain
  `signed-in` or `*`; validate and the chart refuse both. An IdP that cannot issue a constant
  value uses the group claim as the roles claim instead (AD FS variant
  [below](#adfs-ldap-only-rule-form)).
- The team hands over: the discovery URL (`https://<idp>/.well-known/openid-configuration`), the
  client id, the client secret (it goes into the Secret, never `airgap.env`), and the IdP's IPv4
  CIDRs and port for the egress policy. If an enterprise CA issued the IdP's TLS certificate, they
  also hand over that CA's PEM certificate(s) for `OPENWEBUI_IDP_CA_FILE`.

**Register Open WebUI with AD FS.** AD FS 2016 or later. Placeholders: `<adfs-host>` is the
federation service host and `<host>` is `OPENWEBUI_HOST`. Statements marked *(confirm on the test
client)* are AD FS behaviour that could not be checked from a source here. The Open WebUI
statements come from the v0.13.4 source in the pinned image.
1. **Client.** Create an application group with a server application, which is a confidential
   client authenticated by a generated shared secret. Add a Web API whose identifier is the
   client id, so it can carry the scopes and rules below *(confirm on the test client)*. A
   suggested names are `rosetta` (production) and `rosetta-test` (test client); they are only suggestions. The redirect URI is exactly
   `https://<host>/oauth/oidc/callback`. The client id goes into `OPENWEBUI_OIDC_CLIENT_ID`, and
   the secret goes into the Secret as `oidc-client-secret`.
2. **Scopes.** Permit `openid`, `profile`, `email` and `allatclaims`, and set
   `OPENWEBUI_OIDC_SCOPES=openid profile email allatclaims`. AD FS puts the claims from
   issuance rules into the access token. They reach the ID token, which Open WebUI reads, only
   when `allatclaims` is requested *(confirm on the test client)*. Leave out `groups`, which is
   not an AD FS scope. Add `offline_access` only if AD FS accepts it for this client and returns a
   refresh token (see above) *(confirm on the test client)*.
3. **Claim rules** on the Web API. Each outgoing claim type is the plain name Open WebUI reads.
   AD FS then emits that name as the JWT claim name *(confirm on the test client)*.
   - E-mail: Open WebUI refuses a sign-in without the e-mail claim (HTTP 400). It reads one
     top-level claim, lowercases it and does not check its format. AD FS emits no `email` claim
     without a rule *(confirm on the test client)*. The usual choice is the UPN: map the LDAP
     attribute User-Principal-Name to `upn` and set `OPENWEBUI_OIDC_EMAIL_CLAIM=upn`.
   - Name: map Display-Name to `name`, the default `OPENWEBUI_OIDC_USERNAME_CLAIM`. When the name
     is missing, Open WebUI uses the e-mail as the display name and also calls userinfo.
   - Groups: map Token-Groups - Unqualified Names to the claim named in
     `OPENWEBUI_OIDC_GROUP_CLAIM` (`groups`). These are names, not SIDs. Several values arrive as
     a list. A single string value is split on `;`.
   - Roles, baseline first. Add a custom rule that issues the baseline to every authenticated
     user: `=> issue(Type = "roles", Value = "signed-in");`. Its `Type` is the
     `OPENWEBUI_OIDC_ROLES_CLAIM` name. Then add one "Send Group Membership as a Claim" rule per
     AD group, with the same outgoing type and a value listed in `OPENWEBUI_OIDC_ALLOWED_ROLES`
     (for example `docs-user`) or in `OPENWEBUI_OIDC_ADMIN_ROLES` (for example `docs-admin`).
     Several values arrive as a list. A single string is split on `,`. *(Confirm on the test
     client that the custom rule's type is emitted as `roles` in the ID token.)*
   - **What happens at each sign-in.** Open WebUI v0.13.4 recomputes the role from the claim at
     every sign-in (`utils/oauth.py` `get_user_role`, called from the callback for an existing
     user). The cases are pinned by a test in the pinned image:
     - An admin role is present: the user becomes `admin`.
     - Otherwise an allowed role is present: the user becomes `user`, so a removed admin is
       demoted.
     - Only `signed-in` is present: sign-in is refused. Open WebUI raises 403 internally and the
       callback answers with a redirect to `/auth?error=...` and no session cookie
       (`utils/oauth.py` `handle_callback`), so the browser shows an error on the sign-in page.
     - No claim at all: an existing user keeps the stored role, and a new user is `pending`.
       The baseline rule exists to prevent this case.
   - **Revocation window.** The IdP change takes effect at the next sign-in. A session that is
     already open stays valid until it expires (`JWT_EXPIRES_IN`, 8 hours). v0.13.x also has
     renewable refresh-token sessions (`/api/v1/auths/sessions`, 90 days by default) that the IdP
     never re-checks; the proxy refuses that API and the chart pins `SESSION_EXPIRES_IN=8h`,
     so the 8-hour bound holds. An admin can end every session of an account at once
     (Admin > Users, edit the user, "Sign out all devices": `POST /api/v1/users/{id}/sessions/revoke`;
     the user's API keys stay active); v0.13.4 stores that revocation in the database
     (`auth.session_stamp`, checked on every session token), so it works without Redis
     *(source reading at v0.13.4, not yet exercised live)*. A refused sign-in
     does not change the stored role. That user's API keys therefore keep their old role until
     the next successful sign-in, or with no time limit for someone who never signs in again.
     To remove an admin at once, also demote or delete the account in the Open WebUI admin UI.
     That takes effect on the next request, because the role is read from the database on each
     request. If the account owns the installer's admin API key, rotate the key.
<a id="adfs-ldap-only-rule-form"></a>
**Variant: a self-service rule form that offers only LDAP-attribute rules.** Some AD FS
deployments give the application owner a form with fixed LDAP attribute queries only: no custom
rules and no group-to-constant-value rules. The `signed-in` baseline and the role-value rules of
step 3 then cannot be issued. Steps 1, 2 and 4 to 6 are unchanged; step 3 becomes:
- **Rules.** User-Principal-Name to `upn` and Display-Name to `name`, as in step 3. For groups,
  use the **domain-qualified** group-membership query (`tokenGroups(domainQualifiedName)`,
  values `DOMAIN\group`).
- **Settings.** `OPENWEBUI_OIDC_ROLES_CLAIM` equals `OPENWEBUI_OIDC_GROUP_CLAIM`: the group claim
  is the roles claim. `OPENWEBUI_OIDC_ALLOWED_ROLES` and `OPENWEBUI_OIDC_ADMIN_ROLES` are
  domain-qualified AD group names. Single-quote each list in `airgap.env`, for example
  `OPENWEBUI_OIDC_ADMIN_ROLES='DOMAIN\docs-admins'`. The file is sourced by `sh`, which removes an
  unquoted backslash, so validate and deploy refuse a role line whose backslash is outside single
  quotes (fixed message, value not shown). Names are comma-separated with no spaces. Open WebUI
  v0.13.4 compares them exactly and case-sensitively with the claim values (`utils/oauth.py`
  `get_user_role`; the configured names are trimmed, the claim values are not), so copy the case
  the token carries.
- **Why domain-qualified.** Group membership spans the forest and its trusts. A bare name such as
  `docs-admins` also matches a same-named group in any other domain whose users can sign in
  through this AD FS: that fails open, as a silent admin grant, and admins can read chats. A
  lost backslash fails closed: `DOMAIN\docs-admins` becomes `DOMAINdocs-admins`, which matches
  nobody. Bare names (the unqualified query) are an exception for a forest with one domain and
  no trusts, which the identity team must confirm in writing.
- **Revocation.** Token-Groups always includes the user's primary group (Domain Users), so the
  claim is present in every token. A user in neither docs group carries only values that match
  no configured role and is refused (redirected to `/auth?error=...` without a session), so the
  guarantee above still holds without a
  baseline. The chart's refusal of `*` and `signed-in` stays. A group literally named `*` cannot
  be configured, and a claim value `*` matches nothing (only a configured `*` is a wildcard).
- **Token size.** Every group of the user is in the ID token. By default Open WebUI v0.13.4
  also sets the raw ID token as the `oauth_id_token` browser cookie on the sign-in callback
  (`utils/oauth.py` `handle_callback`). The pod's allow-list proxy reads that response header into
  nginx's default `proxy_buffer_size` of one 4 KiB page, so a large token failed the sign-in with
  HTTP 502 (measured on the pinned nginx image and the chart's config). Nothing reads the cookie
  back, so the chart sets `ENABLE_OAUTH_ID_TOKEN_COOKIE=false`. The callback
  headers are then about 800 bytes whatever the token size, and Open WebUI keeps the token in its
  database (`models/oauth_sessions.py`). One step still carries the whole token: sign-out (below)
  puts it in the IdP logout URL. AD FS runs on Windows http.sys, which by default limits the
  request line and headers to 16384 bytes (Microsoft's http.sys registry documentation; not
  verified here). The claims check warns above 8000 bytes; above that, confirm sign-out on the
  test client. No size remedy is needed for sign-in. If sign-out to the IdP fails for a very
  large token, the Rosetta session is already gone: the sign-out response deletes its cookies
  before the redirect. Do not shrink the group claim: in this form the shorter queries either
  give bare names (fail open, above) or drop the primary group, and so lose the claim that
  revocation relies on.
- **Sign-out.** Open WebUI v0.13.4 (`routers/auths.py` `signout`) deletes its session cookies and,
  for an OIDC session, sends the browser to the IdP's `end_session_endpoint` from discovery with
  `id_token_hint` taken from the server-side OAuth session (not from a cookie). Whether AD FS then
  ends its own SSO session is AD FS behaviour *(confirm on the test client)*. The chart has no
  Redis, and v0.13.4 revokes a single session token only through Redis (`utils/auth.py`
  `invalidate_token`); its database revocation covers only refresh-token sessions, which the
  browser sign-in does not create and the proxy refuses. Sign-out therefore removes the browser's
  Rosetta session, but a copied session token stays valid until it expires (8 hours) unless an
  admin revokes the account's sessions (Revocation window, above).
- **Logs.** A refused sign-in makes Open WebUI log a warning that lists the user's roles claim
  values, that is, all their group names (v0.13.4 `get_user_role`). This is identity metadata in
  the pod log, not chat content.
- **Check.** Run the [claims check](#adfs-claims-check) in role-list mode before deploying. In
  step 6, the refusal of the account in no docs group shows that the group claim arrives.

4. **CA.** If the enterprise CA issued the AD FS TLS certificate, export that CA (root and any
   intermediate) as PEM and set `OPENWEBUI_IDP_CA_FILE`. Without it, Open WebUI cannot reach the
   discovery URL.
5. **Egress.** Set `OPENWEBUI_IDP_EGRESS_CIDRS` to the IPv4 addresses that `<adfs-host>` resolves
   to from the cluster, and `OPENWEBUI_IDP_EGRESS_PORT` (443). Open WebUI calls discovery, token,
   JWKS and, when needed, userinfo there.
6. **Verify.** First fetch
   `https://<adfs-host>/adfs/.well-known/openid-configuration` from the bastion (with
   `--cacert` set to the CA file). It must return JSON whose `scopes_supported` includes
   `allatclaims`. This URL is `OPENWEBUI_OIDC_PROVIDER_URL`. After deploy, sign in once with a
   test account that is in an allowed-role group and in one docs group. The account must appear
   in the Open WebUI admin user list with its UPN and the `user` role, not `pending`. It must also
   be a member of that group; the chart does not create groups from the claim, so create the
   group first. This shows that the ID token carried the e-mail, role and group claims. Then
   prove revocation: sign in with a test account that is in no role group. It must be refused
   (a redirect to `/auth?error=...` with no session cookie, shown as an error on the sign-in
   page). That shows the baseline claim arrives. Next, remove
   a test admin from the admin group, keeping it in the user group. At its next sign-in it must
   show the `user` role.

**Site procedure.**
1. On the connected side, build the derived image from `images/openwebui/Containerfile` (upstream
   slim digest plus one ownership layer), push it, and record its manifest digest in `images.txt`. Then pack and load: the bundle carries `openwebui-image.tar` only once the pin is
   recorded, and validate/deploy refuse `OPENWEBUI_ENABLED=true` while the pin is
   `sha256:PENDING` or does not match the chart and the bundle.
2. Create the Secret (`OPENWEBUI_SECRET`) with `webui-secret-key` (`openssl rand -hex 32`) and
   `oidc-client-secret`. Deploy checks that both keys are present before any mutation.
3. Set the `OPENWEBUI_*` keys in `airgap.env` (see `airgap.env.example`) and run
   `sh scripts/tools/run-task.sh airgap:deploy`. Deploy verifies the registry image
   and then the running pod's digest (`check_pod_images`, role `openwebui`), waits for the
   rollout (schema migrations at first start), and verifies the Route.
4. First admin: a member of an admin role signs in once, creates an API key in Open WebUI, and
   adds it to the Secret as `admin-api-key`. Re-run `airgap:deploy`. The pod does not roll when
   the Pipe ConfigMap changes, and the kubelet refreshes the mounted files about once a minute,
   so deploy first waits up to 180 s until the mounted Pipe, shared prompts (`prompts.json`) and
   both installers hash to this release's files. If they still differ, it installs nothing and fails: wait a minute, then
   re-run. If the files cannot be read in the pod at all (exec refused, pod not running), it
   fails with kubectl's error instead. A rollback to a release without this wait (2cd8f67d)
   can still end with the installer's `mounted docs Pipe does not match the repository file`
   refusal; re-run deploy after a minute. The installer then runs inside the pod with the key on stdin. It refuses a mounted Pipe whose sha256 differs from the
   repository file, sends the key only to the pod's own serving certificate, proves it is an
   admin key on the admin-only Function listing (a refused key, including a non-admin one,
   fails there and nothing is written), creates the Function when the listing lacks it (v0.13.4
   answers an absent Function with 401, so a 401 on the Function itself never decides) or
   updates it, reads it back by hash and activates it. Until the key exists, deploy prints
   `docs Pipe NOT installed` and the front end offers no model.
   With ratings on (`openwebui.ratings.enabled`, which follows `feedback.enabled`
   when unset since the [default changes](#default-changes-1274); `airgap.env` `OPENWEBUI_RATINGS_ENABLED`) the same
   run also installs the hash-checked rating Action, active and global, and prints
   `rating Action installed`. Turned off again, the next run deletes it and prints `rating
   Action removed`. Explicit true requires the feedback store.
   Contract: [Open WebUI ratings](agent.md#openwebui-ratings).
5. Give all signed-in users read access to each Rosetta model (one per answer depth, below) in
   the Open WebUI admin UI (the default visibility is an open Kind-trial item). Then sign in as an ordinary user and ask one
   question: citations show as source chips.

<a id="owui-answer-depth"></a>
**Answer depth.** The docs Pipe is an Open WebUI manifold: one Function whose entries
v0.13.4 lists as the models `mainframe_rag_docs.standard` "Rosetta", `mainframe_rag_docs.quick`
"Rosetta – quick" and `mainframe_rag_docs.thorough` "Rosetta – thorough".
Each sends the agent its symbolic depth, and the agent resolves it from its
own `LLM_REASONING_EFFORTS` ([Pipe contract](agent.md#openwebui-docs-pipe)): quick is the lowest
offered effort, thorough the highest (`high` with `low,medium,high`, `xhigh` once the platform
offers it, with no repackage), and the default entry the configured simple/complex effort, so it
answers exactly as the single model did. The Pipe and the agent ship together: an agent without
symbolic depth support refuses a depth as `invalid_request` (the Pipe's fixed text), so upgrade both in one
deploy. `DEFAULT_MODELS` (chart, fixed) selects the default entry for new
chats. Upgrading from the single model:

- The model id `mainframe_rag_docs` is gone; its grant row stays in the database unused. Open
  WebUI shows a model only with its own read grant, so ordinary users see **no** Rosetta model
  until an admin grants each entry (step 5). Grant all three entries right after the deploy,
  whatever `LLM_REASONING_EFFORTS` offers, a site without `xhigh` included: every
  entry answers at an offered effort.
- A chat started before the upgrade still names `mainframe_rag_docs`. Once the user is granted
  the entries (previous item), v0.13.4 drops on opening it a model id it does not list and
  selects `DEFAULT_MODELS` (`Chat.svelte` `loadChat`; source reading, not yet observed live), so
  the next message, or a regenerated answer, goes through the default entry. With no model
  granted the old id stays selected and the chat cannot send. "Continue response" on an
  answer saved before the upgrade looks up that answer's own model id, finds none and does
  nothing; send a new message instead. API callers must use the new ids: the old one is "Model
  not found". The dev acceptance check `legacy-chat-answers` covers the server side
  ([checks](openwebui-dev.md)); the browser's switch is part of the pilot browser trace.
- Every entry shares the Pipe's `TIMEOUT_S` and the agent's request deadline (270 s, sized at
  medium effort). A thorough answer (the highest offered effort) may end as the fixed deadline text. Thorough is
  granted and visible from the upgrade on; the site eval measures how often it hits the deadline
  afterwards.

**Retention (ADR-0007 S2).** The window is `OPENWEBUI_RETENTION_DAYS` (`openwebui.retentionDays`),
default **30 days**. An explicit null fails the render.
- The chat-purge sidecar runs hourly. In one transaction it deletes the chats last updated before
  the window, their share-link snapshots and every snapshot older than the window (a chat that
  lives on is left unshared: its link stops working and its share grants go), every row that
  references a deleted chat by `chat_id`, and file records with their uploads. Deletion runs with `secure_delete`;
  the sidecar then truncates the WAL and runs `VACUUM`, so the text is gone from the claim's
  files. Users may also delete their own chats.
- An unexpected table layout or a timestamp that is not epoch seconds refuses to delete
  anything. A busy database or a failed vacuum is a failed run. Each run logs one line of counts.
  Failures are retried after 5 minutes and counted in `rag-openwebui-data/.mainframe-rag-purge.json`
  (`consecutive_failures`, `total_failures`, `last_success`). The sidecar reloads the file on
  start, so a pod restart does not reset the counters; the next successful run sets
  `consecutive_failures` back to 0. Alert on `consecutive_failures` above 0 for more than a day.
- Backups of `rag-openwebui-data` hold chat text. They are protected records that never leave
  the enterprise, and their retention follows the same window: at most 30 days plus one backup
  cycle.
- Stale chat folders go in the same transaction: a folder last updated before the window
  that, after the run's chat deletions, no chat or other row (an automation, for example) names in
  `folder_id` and no folder names as its parent. A folder of unknown age (NULL `updated_at`) is
  never purged, as the chat and file age rules never select a row of unknown age (maintainer
  decision 2026-11-16). Nested stale folders go in the same run, leaves
  first, counted as `folders`. Renaming, moving, expanding or collapsing a folder refreshes its
  age; filing a chat in it does not. A folder in use, and its ancestors, keep their name, system
  prompt text, icon and background image (ADR-0007 S2).

**Share links and temporary chats (ADR-0007 S2).** Chart values under `openwebui.chats`,
all off by default; there is no `airgap.env` key for them yet.
- These values set the default user permissions. An admin can still change a group's permissions
  in the Open WebUI admin UI, and v0.13.4 combines them most-permissive over the defaults.
- `share` (`USER_PERMISSIONS_CHAT_SHARE`): users may share a chat as a link `/s/<token>`. The link
  is a snapshot copy of the chat, opens only after sign-in, and only for its owner and the users or
  groups the owner grants in the share dialog. In v0.13.4's "continue" mode, the owner instead lets
  grantees read and write the live chat. `shareWithAllUsers`
  (`USER_PERMISSIONS_CHAT_ALLOW_PUBLIC_SHARING`) also lets the owner open it to every signed-in
  user. The no-auth "anyone" grant (`USER_PERMISSIONS_CHAT_ALLOW_OPEN_SHARING`) is pinned off in
  the defaults; an admin can still grant it, or enable it for a group (ADR-0007 R3 residual).
  Community sharing stays off. A snapshot is purged with its chat, or on its own once it is older
  than the window.
- Temporary chats (`USER_PERMISSIONS_CHAT_TEMPORARY`, pinned on) are never saved: the server
  writes no chat row for a `temporary:` chat id. Since v0.13.x an answer in a temporary chat also
  needs the browser's live socket registration, which the pod holds in memory (the chart has no
  Redis). A pod restart (deploy, rollout, eviction) therefore loses every open temporary chat: the
  conversation cannot continue and its text is gone; the user starts a new one (source
  reading at v0.13.4). `temporaryEnforced`
  (`USER_PERMISSIONS_CHAT_TEMPORARY_ENFORCED`) stops non-admins from starting a saved chat: the
  server refuses to create or import one. Admins are exempt, and a chat saved earlier can still be
  continued and stays until the purge. To enforce for one group only, leave this off and set the group's permission in the
  Open WebUI admin UI; v0.13.4 combines group permissions most-permissive, so any one group that
  enforces it enforces it for its members.

<a id="owui-chat-images"></a>
**Pasted images (ADR-0007 amendment 2026-11-17).** Off by default. A screenshot pasted
in a **temporary chat** travels inline as a data URL. The reasoning model reads it once to feed
retrieval and sees it again with the answer call ([agent contract](agent.md#chat-images)).
Nothing is uploaded or stored, and E1 adds no route. A paste in a saved chat still gets Open WebUI's "no permission to upload" toast.
- **Off (the default).** The default render's one pasted-image change is a single Open WebUI variable,
  `DEFAULT_MODEL_METADATA={"capabilities":{"vision":false}}`. Every model, the Rosetta entries
  included, is declared not image-capable, so the browser refuses a paste up front. Without it,
  the paste was silently dropped. The Pipe's fixed "images are not read" notice is the
  backstop. The proxy config is unchanged byte for byte.
- **Step 0, from the agent pod (required before turning it on):**

  ```sh
  oc -n "$NAMESPACE" exec deploy/rag-agent -c agent -- \
    python3 /app/scripts/probe_gateway.py --probe-image
  ```

  It draws a per-run 6-digit nonce into a synthetic 400x130 PNG (800x260 for the 2x call). It
  makes up to five requests, each bounded by `CHAT_IMAGE_READ_TIMEOUT_S` (`--timeout`
  overrides). It prints one JSON row of numbers and flags, then `PASS` or
  `FAIL not-configured|unreachable|refused <status>|no-reply|accepted-but-not-read`. It exits 0
  only when the model returned the drawn digits. `accepted-but-not-read` means the gateway
  answered without the image. `no-reply` with `finish_reason` `length` means raise
  `--max-tokens` (default 1024). The `/tokenize` columns never change the exit code.
  `image_tokens` is what one image costs. The agent prices each image at
  `LLM_IMAGE_TOKEN_RESERVE` (default 6144, an estimate; 256..65536). If `image_tokens` exceeds
  it, set `LLM_IMAGE_TOKEN_RESERVE` in `airgap.env` to the measured figure, rounded up
  (`models.reasoning.imageTokenReserve`; unset renders no variable), before turning images on.
- **Turning it on.** Add one `airgap.env` line, `CHAT_IMAGES_ENABLED=true`
  (`models.reasoning.chatImagesEnabled`), and re-run `airgap:deploy`. It sets the agent's
  `CHAT_IMAGES_ENABLED`. In Open WebUI it sets the Pipe switch `RAG_CHAT_IMAGES`, the browser
  caps and one dismissible banner (`WEBUI_BANNERS`; the wording is a draft for the maintainer to
  approve). Turning it off reverses each of these.
- **Caps chain** (each hop admits what the next accepts):

  | Hop | Per image | Per message | Pixels |
  |---|---|---|---|
  | Browser (`RAG_FILE_MAX_SIZE`, `RAG_FILE_MAX_COUNT`, `FILE_IMAGE_COMPRESSION_*`), checked before the paste | 5 MB (MiB) | 3 | downscaled to 2048 px, aspect kept |
  | Agent (`CHAT_IMAGE_MAX_BYTES`, `_COUNT`, `_PIXELS`), latest user message only | 5242880 bytes | 3 | 4194304 |

  The agent row is the only one an operator sets (`airgap.env` keys,
  chart `models.reasoning.chatImageMaxBytes`/`chatImageMaxCount`/`chatImageMaxPixels`;
  unset renders no variable). The browser caps, the docs Pipe valves
  (`MAX_IMAGE_BYTES`, `MAX_IMAGES`) and the proxy body cap stay at the
  defaults: a lower agent value refuses a larger image with the fixed
  `unsupported_image` text, and a higher one has no effect on Open WebUI
  chats (a direct `/v1/chat*` API caller does get it).

  The proxy adds an exact `location = /api/chat/completions` with `client_max_body_size 55m`,
  only while images are on. Every other path keeps 1m. The browser resends every earlier image
  of a temporary chat each turn, so 55m holds the 1 MiB text cap plus 8 images base64-encoded
  (53.3 MiB). Past it the user sees Open WebUI's generic error. The location repeats the
  allow-list check and every directive of `location /`. nginx spools such a body to the proxy's
  `/tmp` emptyDir (no size limit, node ephemeral storage) until the streamed answer ends, about
  55 MiB per in-flight image turn at most. The maintainer accepted this buffering on 2026-11-17
  (no `proxy_request_buffering off`).
- **Admin edits.** With `ENABLE_PERSISTENT_CONFIG=false` these settings are not stored. The
  environment applies at every start, and an admin-UI edit lasts only until the next restart
  (ADR-0007 C1).

<a id="owui-research-mode"></a>
**Research mode (ADR-0013 D5).** Off by default. One `airgap.env` line,
`RESEARCH_MODE_ENABLED=true` (chart `models.reasoning.researchModeEnabled`), sets both sides:
the agent's `RESEARCH_MODE_ENABLED` (its bounded follow-up searches, [agent
contract](agent.md#research-mode)) and, with Open WebUI on, `RAG_RESEARCH_MODE=true` on the
Open WebUI pod, which makes the docs Pipe list one more entry, `mainframe_rag_docs.research`
"Rosetta – research", after the answer depths. Unset (the default) renders no variable on either
side, so manifests and every Pipe request are unchanged; an explicit `false` renders the agent
variable as `"false"` and leaves the Open WebUI objects exactly as unset does.
- **Before turning it on.** A site pilot is opt-in use, not measurement: it needs the stand-in
  run that shows the bounds hold and trap and abstain behaviour are unchanged (ADR-0013 point 9).
  The agent refuses to start unless `REQUEST_DEADLINE_S` is above zero and its stage budget plus
  one search's per-leg timeouts stays below it; the chart's 270 s passes with the defaults.
  Validate, and deploy before any change, refuse a selection outside that bound with a fixed
  message that shows the seconds in effect, so the rollout is never started with it. The
  stage budget is the [site tunable](#site-tunables) `RESEARCH_STAGE_BUDGET_S` as the agent
  pod will hold it (30 s unset). One search's timeouts are the agent's own 60 s embed and
  30 s Qdrant timeouts, and its 5 s rerank timeout with `RERANK_ENABLED` on; none has a key
  for the agent pod (`EMBED_TIMEOUT_S` is the ingest Job's). So the default budget needs a
  `REQUEST_DEADLINE_S` above 120 (125 with rerank), and the 900 s ceiling one above 990
  (995 with rerank), which needs [`ROUTE_TIMEOUT_S`](#route-timeout) raised above that
  deadline. Under the default 300 s route the largest budget that starts is 208 s (203 s
  with rerank), and every budget below 180 s (175 s with rerank) starts at the chart's 270 s.
- <a id="research-select"></a>**Keeping candidate selection.** The measured site tunable
  `RESEARCH_SELECT_ENABLED` (`true`/`false`, unset false) lets a research turn keep
  candidate selection while `ANSWER_SELECT_ENABLED` is on: the first search is the
  selected list, and the follow-up hits append after it. Off, research turns bypass
  selection as before and nothing changes. The selection call spends the stage budget
  (`RESEARCH_STAGE_BUDGET_S`), whose clock then starts before it, so the start-up bound
  above is unchanged and a slow call leaves less time for planning, never a longer turn
  ([agent contract](agent.md#research-mode)). A nightly evaluation counts the extra call.
- **Grant the entry.** Open WebUI shows a model only with its own read grant: after the deploy an
  admin grants `mainframe_rag_docs.research` to the docs group, as for the depth entries
  ([answer depth](#owui-answer-depth)). Model settings as for the other entries: no tools, no
  knowledge, `citations` on.
- **What users see.** The entry answers at the standard depth. The final status adds "Research
  mode: N searches" (the agent's count, first search included); the follow-up queries are never
  shown. If the agent's switch is off while the entry is listed (rollout skew, a hand-set
  environment), the user gets the fixed "Research mode is not available in this deployment" text,
  never an ordinary answer. The wording is pending maintainer approval.
- **Turning it off.** Remove the line (or set `false`) and re-run `airgap:deploy`. The entry
  disappears. A chat that names it falls back to `DEFAULT_MODELS` on opening (v0.13.4
  `Chat.svelte` `loadChat`; source reading, not yet observed live), so its next message is an
  ordinary answer under the default entry (ADR-0013 point 13 accepts this fallback). The grant row
  stays unused.

<a id="state-of-play"></a>
**State of play.** Off by default. One site tunable, `STATE_OF_PLAY_ENABLED=true` in
`airgap.env` (chart `tunables.agent.STATE_OF_PLAY_ENABLED`, [site tunables](#site-tunables)),
sets both sides: the agent's switch for the `state_of_play` field ([agent
contract](agent.md#state-of-play)) and, with Open WebUI on, `RAG_STATE_OF_PLAY=true` on the Open
WebUI pod, which makes the docs Pipe list one more entry, `mainframe_rag_docs.state_of_play`
"State of play", last. Unset or `false` renders no Open WebUI variable, so the Open WebUI objects
and every Pipe request are unchanged; `false` renders the agent variable as `"false"`.
- **Grant the entry.** As for the other entries, an admin grants
  `mainframe_rag_docs.state_of_play` to the docs group after the deploy.
- **Answer length.** `STATE_OF_PLAY_MAX_TOKENS` (200..4000, unset 900, the rehearsed value)
  caps the draft's text; the thinking reserve is added to it. It stops a runaway draft; the
  draft's length is the prompt's job.
- **z/OS readings.** `STATE_OF_PLAY_ZOS_STRIP_ENABLED` (unset: off). Off, a chat that holds a
  z/OS observation gets the fixed refusal and no draft; a chat that holds a Splunk or GitLab
  observation gets it with the key on or off. On, each answer that read from z/OS is
  replaced, before the model call, by a line naming what was read and when; what a later answer
  quoted from a reading is not taken out and can reach the draft, and a person may commit the
  draft to the team's repository. Turn it on only while every reader of that repository may read
  every allowlisted library ([ADR-0012](adr/0012-zos-dataset-read-pilot.md), amendment of
  2026-12-10). The lines it writes are proposed, pending the maintainer.
- **Sharing a draft.** The entry does not share anything. Sharing a chat, the draft included, is
  the separate chart value `openwebui.chats.share` ("Share links and temporary chats" above),
  off by default.

<a id="research-packed-cap"></a>
**Packed-excerpt cap of research mode and tool research (ADR-0013 D4; ADR-0017 D2).** One
optional `airgap.env` key, `RESEARCH_MAX_PACKED_EXCERPTS` (an integer from 1 to 64; a
measured [site tunable](#site-tunables) of the agent), sets the agent's
`research_max_packed_excerpts`: the most retrieved excerpts a turn holds once research mode's
follow-up searches, or tool research's manuals searches, have added theirs. Both modes read
the one Setting, whichever switch is on ([agent contract](agent.md#research-mode)). The
agent's default is 24, set from a measurement on the stand-in model; the key exists so a site
can try another value on its own model without a new image. Unset (the default) renders no
variable, so the agent keeps 24 and manifests, release values and the output of validate and
deploy are unchanged.
- **What the number does.** The first search's excerpts are never dropped or reordered, so a
  turn holds at most the larger of the cap and the first search's own count. A value at or
  below that count adds nothing. With `ANSWER_HIT_LIMIT` (16 by default) at or above the cap,
  a first search that returns its full count leaves a follow-up search, and a listed
  `manuals_search`, nothing to add: research mode then makes no planning call and the turn
  answers from the first search alone. Keep
  the cap above `ANSWER_HIT_LIMIT` for the follow-up searches to matter (24 beside 16 leaves
  them 8). Neighbour-expansion excerpts are not counted, and the prompt budget still trims
  from the tail.
- **Trying a value at a site.** With research mode on, set for example
  `RESEARCH_MAX_PACKED_EXCERPTS=32` in `airgap.env`, run `airgap:validate` (the summary names
  the key and its value under "Site tunables set", and names it again as a measured key away
  from its default) and `airgap:deploy`, which rolls the agent out.
  `oc -n "$NAMESPACE" set env deploy/rag-agent --list | grep RESEARCH_MAX_PACKED_EXCERPTS`
  shows the value the pod runs with. Ask the same questions before and after.
- **What to watch.**
  - *How many excerpts the searches added.* A tool-research answer states it per search: its
    ledger line ends `(excerpts found: N, added: M, in the answer: K)`, and `K` below `M` means
    the prompt budget trimmed some. A research-mode answer shows only "Research mode: N
    searches"; its trace has `rag.research_new_hits` per round and
    `rag.research_stop_reason` (`packed_cap` when the cap ended the loop).
  - *Prompt size against the model window.* Each excerpt is at most 4,000 characters, so the
    retrieved excerpts of a turn reach 4,000 times the cap (256,000 characters at 64) before
    neighbour expansion adds its own. What does not fit `LLM_MAX_MODEL_LEN` is trimmed from
    the tail, later searches first: the response's `evidence_omitted` counts it, and in the
    trace `rag.hits` minus `rag.evidence` is the same number. A cap whose added excerpts are
    mostly trimmed buys nothing.
  - *Time.* A larger prompt takes the model longer to read; the request deadline is unchanged.
- **Going back.** Remove the line and re-run `airgap:deploy`. The variable is no longer
  rendered and the agent starts with 24 again; nothing else changes.
- **Tool research.** The key bounds tool research only through `manuals_search`
  ([below](#owui-tool-research)). Where that tool is not listed, the site observes the key
  through research mode alone, and the ledger's "in the answer" count is out of reach there.

<a id="identifier-lookups"></a>
**Identifier lookups of a long pasted message.** Off by default. Five optional `airgap.env`
keys, all [site tunables](#site-tunables) of the agent: `IDENTIFIER_LOOKUPS_ENABLED`
(`true`/`false`), `IDENTIFIER_LOOKUPS_MAX` (1 to 64, default 24),
`IDENTIFIER_LOOKUPS_CONCURRENCY` (1 to 16, default 4), `IDENTIFIER_LOOKUPS_BUDGET_S` (1 to
60, default 10) and `IDENTIFIER_LOOKUPS_PACKED_EXCERPTS` (1 to 64, default 32). Unset (the
default) renders no variable: manifests, release values, the output of validate and deploy,
and every answer are unchanged.
- **What it does.** A Docs message longer than the query length (2,000 characters) that
  holds more identifiers than its retrieval query carries (a pasted job log) gets one exact
  lookup per identifier, in the order they appear, and the answer opens with a line such as
  `No supplied excerpt has an entry for: IEASYS00, DFS058I. Not checked (too many
  identifiers or out of time): 12.` ([agent contract](agent.md#long-messages)). The line
  claims nothing about the collection: an entry stored under a family form (`IEASYSxx` for
  `IEASYS00`) is not an entry for the pasted identifier, so that identifier is named. No model call is added.
- **What the numbers do.** `IDENTIFIER_LOOKUPS_MAX` lookups per message at most, later
  identifiers counted as not checked; `IDENTIFIER_LOOKUPS_CONCURRENCY` Qdrant reads at
  a time; after `IDENTIFIER_LOOKUPS_BUDGET_S` the lookups still running are dropped and the
  answer goes on. A failed lookup is counted the same way and never fails the answer. `IDENTIFIER_LOOKUPS_PACKED_EXCERPTS` bounds the retrieved excerpts a turn
  holds once the lookups have added theirs, by research mode's rule
  ([packed cap](#research-packed-cap)): 32 beside 16 ordinary hits leaves 16 for entries.
- **Time.** The budget adds at most its own seconds before the answer starts. Nothing
  compares it with `REQUEST_DEADLINE_S` (270 s in the chart; the budget's maximum is 60 s):
  keep it well below a deadline you lower, or a long paste can end in `deadline_exceeded`.
- **Trying it at a site.** Set `IDENTIFIER_LOOKUPS_ENABLED=true`, run `airgap:validate`
  (it names the key under "Site tunables set" and as a measured key away from its default)
  and `airgap:deploy`. Paste a real job log in a Docs chat and compare the answer with the
  key unset.
- **What to watch.** The trace of a turn that looked up carries
  `rag.identifier_lookup_identifiers`, `_searches`, `_absent`, `_failed` and `_added` (counts
  only; no log line or metric changes). A larger prompt takes the model longer to read, and
  `evidence_omitted` in the response counts excerpts the prompt budget trimmed.
- **Going back.** Remove the lines and re-run `airgap:deploy`.

<a id="currency-line"></a>
**The currency line.** Off by default. One optional `airgap.env` key, a
[site tunable](#site-tunables) of the agent: `ANSWER_CURRENCY_LINE_ENABLED`
(`true`/`false`). Unset renders no variable: manifests, release values, the
output of validate and deploy, and every answer are unchanged. With it on, a
chat answer that cites a document whose stored chunks carry the unified
form's header ends with one line per such document, such as ``Document
SITE-PROC-BACKUP-2026: version `3.2`, owner `Storage team`, status `current`.``
(each value an inline code span)
([agent contract](agent.md#the-currency-line)). The values come from the
cited chunks' own stored header; no model call or other read is added. The
line is only as good as the header: run the book check before ingest
([install and ops](install_and_ops.md), "The site book check"). Going back:
remove the line and re-run `airgap:deploy`.

<a id="read-whole"></a>
**Read whole.** Off by default. Eight optional `airgap.env` keys, all [site
tunables](#site-tunables) of the agent. Unset (the default) renders no variable: manifests,
release values, the output of validate and deploy, and every answer are unchanged.
- **What it does.** With `READ_WHOLE_ENABLED=true`, an answer whose hits come from a text
  document (a migrated Markdown or plain-text procedure) or from a member of a converted
  library packs every chunk of that document or member, in document order, instead of the
  hit and its near neighbours, and opens with a line such as `Documents read whole: 1 of 3;
  too long: 1; not read in time: 0; not found or incomplete: 1.`
  ([agent contract](agent.md#read-whole)). A document counts as read whole only when the
  store's count of its chunks equals what was fetched and every section's chunk numbers run
  unbroken (each occurrence of a repeated heading starts again at 0, as ingest writes it). A
  Markdown file whose title is followed directly by a heading with no text and then by one of
  the same or a higher level is not read whole: the agent contract says why. Manual sections are not read whole. Nothing changes at ingest; the stage needs no
  re-embed, but text documents are recognised only in a generation built by a release with
  text-document ingest (an older one offers library members only).
- **The keys, with their ranges and why the ceilings are there.**
  - `READ_WHOLE_TOKEN_BUDGET` (1024 to 786432, default 65536): prompt tokens all documents read
    whole may take, by the packer's estimate. The ceiling is three quarters of the largest
    window the answer path accepts (1,048,576), so the question, the other excerpts, the
    history and the output reserves keep room; set it below the site's own
    `LLM_MAX_MODEL_LEN` less those reserves, or the prompt's trim cuts the documents again
    (the line then counts them as too long).
  - `READ_WHOLE_MAX_DOCUMENTS` (1 to 16, default 4): documents among an answer's hits it tries,
    companions apart; the rest count as too long and are never read (their length is not
    measured). Each tried document is
    counted and then fetched only when its count is within `READ_WHOLE_MAX_CHUNKS`, so this
    bounds the store's load per answer; 16 documents at the chunk ceiling would be far past
    any window.
  - `READ_WHOLE_MAX_CHUNKS` (1 to 1024, default 256): chunks of one document; a longer one is
    packed as before. 1024 chunks of about 1,000 tokens fill the largest window, and the
    order proof reads at most 1,024 chunks per section.
  - `READ_WHOLE_PAGE_SIZE` (8 to 256, default 64): points per Qdrant read. 256 points of
    stored text are about 1 MB in one response; smaller pages mean more round trips.
  - `READ_WHOLE_BUDGET_S` (1 to 60, default 10): seconds the stage may take before the
    answer starts (latency the user waits through); see the arithmetic below.
  - `READ_WHOLE_LIBRARIES` (up to 64 document ids, comma-separated): the `--name` values of
    libraries converted with `text_to_pdf library` (each id at most 128 characters).
    Nothing stored marks a converted library, so a library not listed is read as a manual (not
    whole); a manual listed here is read by top-level section.
  - `READ_WHOLE_COMPANIONS` (up to 16 names, comma-separated; `DOC_ID` for a text document,
    `LIBRARY(MEMBER)` for a member, for example the members that define system symbols):
    read after the hits' own documents when an answer read a member whole, from the budget left,
    each once; one already read with a hit is not read or counted again. Unset: none.
- **Store requests per answer, worst case.** One identity read, then for each document tried
  (at most `READ_WHOLE_MAX_DOCUMENTS` among the hits plus one per companion) one count and at
  most `ceil((READ_WHOLE_MAX_CHUNKS + 1) / READ_WHOLE_PAGE_SIZE)` scrolls: `1 + (D + C) x (1 +
  ceil((K + 1) / P))`. At the defaults with no companions that is 1 + 4 x (1 + 5) = 25; at
  every ceiling (16 documents, 16 companions, 1024 chunks, pages of 8) 1 + 32 x 130 = 4161, and
  `READ_WHOLE_BUDGET_S` ends the stage first. Each fetched document holds at most
  `READ_WHOLE_MAX_CHUNKS + 1` payloads.
- **Time, against the request deadline.** The stage starts after retrieval, selection,
  identifier lookups and expansion, at `t` seconds into the request, and ends by
  `t + min(READ_WHOLE_BUDGET_S, (REQUEST_DEADLINE_S - t) / 2)`: the prompt build and the model
  keep at least half of what was left, and at least `REQUEST_DEADLINE_S - t - 60` s at the
  ceiling. At the chart's 270 s (under the 300 s route), with the default 10 s and a `t` of a
  few seconds, the answer keeps about 250 s, and the stage can never run past the deadline.
  With no request deadline set (`REQUEST_DEADLINE_S` unset or 0), `READ_WHOLE_BUDGET_S` alone
  bounds the stage. The order proof is linear in a document's chunks (about 4 ms for 1,024 on
  the build host), so the bound holds. What the stage cannot shorten is the model's own
  reading of a longer prompt, which the probe below measures. A slow model still ends in
  `deadline_exceeded` as before.
- **What this host could not show.** Answer quality, and the time to the first token, with a
  prompt of several hundred thousand tokens on the site model; and Qdrant's own speed on the
  unindexed `heading_path` filter inside one `source_rev` (the local store has no index
  behaviour to measure). The tests prove the packing, the order, the bounds and the line on
  generated documents with a scripted model.
- **The site probe (one document, read-only).** In the agent pod:
  `python -m mainframe_rag.eval.read_whole_probe --document <doc id> [--member <MEMBER>]`;
  from the operator host, `DOCUMENT=<doc id> [MEMBER=<MEMBER>] sh scripts/airgap/read_whole_probe.sh`
  runs that once through `exec` (Task entry: `sh scripts/tools/run-task.sh airgap:read-whole-probe
  DOCUMENT=<doc id> [MEMBER=<MEMBER>]`). It reads the serving generation with the pod's read-only key,
  reads that one document (or member) whole with the pod's other `READ_WHOLE_*` values, asks
  one fixed question and prints one JSON line: `chunks_stored` (the store's count),
  `chunks_packed` and `read_whole` (of the named document or member alone),
  `companions_read` and `companion_chunks` (what the pod's `READ_WHOLE_COMPANIONS` brought,
  reported apart), `prompt_tokens`, `stage_ms`, `first_token_ms`, `total_ms`, `finish`, and
  12-hex digests of the document name, the release (`IMAGE_SHA`) and the model id; then a
  summary line. No question, answer or document text. Exit 0 when read whole and finished
  `stop`, 1 otherwise, 2 for a refused name, 3 for a probe error.
- **Trying it at a site.** The probe reads the pod's own `READ_WHOLE_*` values (only the
  switch is forced on), and with the switch off no answer reads them. So first set the
  budget, chunk ceiling and library list with `READ_WHOLE_ENABLED` unset, run
  `airgap:validate` (it names them as measured keys away from their default) and
  `airgap:deploy`: answers do not change. Then probe one long procedure, and only then set
  `READ_WHOLE_ENABLED=true`, deploy again and ask questions whose answer sits far apart in
  one procedure. Turning it on by default is a later decision, made
  on site measurements of the probe and of answers.
- **What to watch.** Spans carry `rag.read_whole_*` counts; `evidence_omitted` counts
  excerpts the prompt trimmed. **Going back.** Remove the lines and re-run `airgap:deploy`.

<a id="reading-window"></a>
**Reading window.** Off by default. Four optional `airgap.env` keys, all [site
tunables](#site-tunables) of the agent. Unset (the default) renders no variable: manifests,
release values, the output of validate and deploy, and every answer are unchanged.
- **What it does.** With `ANSWER_WINDOW_ENABLED=true` (and neighbour expansion on, its
  default), each retrieved hit whose document stores a reading position on every point gets
  the chunks just before and after it in the document's reading order, across pages and
  sections, instead of the near neighbours the two-page walk can prove
  ([agent contract](agent.md#reading-window)). A hit in a document without the position keeps
  the walk. **It needs a generation built by a release that stores the position**
  ([ingest](ingest.md#reading-position)): that release changes the rules version, so the
  site rebuilds its generation once (an ordinary ingest of the old one is refused until it
  is rebuilt with `--reingest`); on an older generation the key changes nothing.
- **The keys, with their ranges and why the ceilings are there.**
  - `ANSWER_WINDOW_PER_SIDE` (1 to 32, default 8): chunks read before and after each hit. One
    read per hit returns at most 2N+1 payloads, so 32 keeps a read within 65 points, the
    walk's own read limit.
  - `ANSWER_WINDOW_BUDGET` (0 to 1024, default 256): window chunks one answer adds, nearest
    first and then by hit rank; 0 adds none. 1,024 chunks of about 1,000 tokens fill the
    largest window. The prompt budget bounds them again: packing gives the retrieved hits
    and every other entry their room first and drops the farthest window chunks first, so a
    small `LLM_MAX_MODEL_LEN` gets a smaller window, never fewer retrieved hits.
  - `ANSWER_WINDOW_HITS` (1 to 100, default 8): how many of the best-ranked hits, in the order
    the answer packs them, get a window; the rest keep the walk, and a retrieved hit is still
    never displaced. 100 is the hit limit's own ceiling; at or above the number of hits, every
    hit gets one. In the lab replay at 8 a side and a cap of 256, windows around the best 8
    hits reached about as many fact pages as windows around every hit at half the added tokens.
- **Store requests per answer, worst case.** One identity read, one probe per distinct
  document of a windowed hit and one range read per windowed hit: `1 + D + H` with `D <= H`, so
  33 at the default 16 hits and 201 at 100 hits; the range reads return at most
  `H x (2N + 1)` payloads (272 at the defaults, 6,500 at every ceiling). All run under
  the Setting `evidence_timeout_s` (10 s, no operator key) as the walk's reads do; a timeout
  packs the hits as found.
- **Prompt size.** Measured in a lab on public manuals, 8 a side with a cap of 256 moved the
  median prompt from about 18k to about 109k tokens: set it for a site that serves a large
  window, and expect the model's reading of the longer prompt to lengthen the answer's time.
- **What this host could not show.** Answer quality and time to the first token on the site
  model, and Qdrant's speed on the new integer index at the site's size. The tests prove the
  reads, the order, the cap and the prompt budget on generated documents and on the pinned
  Qdrant server. Going back: unset the key and re-run `airgap:deploy`.

<a id="owui-tool-research"></a>
**Tool-directed research (ADR-0017 D10).** Off by default, with no tier configured.
`airgap.env` keys: `TOOL_RESEARCH_ENABLED=true` (chart `toolResearch.enabled`) is the mode
switch, and `TOOL_RESEARCH_TOOLS` (chart `toolResearch.tools`) holds one name per tool switched
on, comma-separated. The catalogue is the agent's: `dataset_read`, `manuals_search`,
`splunk_search`, `read_file` and `read_job_log` (`config.TOOL_RESEARCH_TOOL_NAMES`; the
operator scripts and the chart each keep a copy, and tests fail when the three differ). A tool
with no scenarios in the site qualification command (ADR-0017 D8, D10;
`config.TOOL_RESEARCH_QUALIFIED_TOOLS`, copied in the operator scripts) cannot be listed:
validate, deploy and the agent's start-up refuse it. One chart block
sets both sides: the agent's `TOOL_RESEARCH_ENABLED` and `TOOL_RESEARCH_TOOLS` ([agent
contract](agent.md#tool-directed-research)) and, with Open WebUI on, `RAG_TOOL_RESEARCH=true` on
the Open WebUI pod, which makes the docs Pipe list one more entry, last:
`mainframe_rag_docs.tool_research` "Rosetta – tool research". With the mode off no manifest,
release value or script output changes, whatever the keys below hold.
- **The mode's own secret.** The agent takes a tool-research request only with the mode's
  secret and one audit tag, and that secret is not the z/OS read's: `TOOL_RESEARCH_PIPE_SECRET`
  (chart `toolResearch.pipeSecret.secretName`) names an operator-created Secret with data key
  `pipe-secret`, at least 32 of A-Z a-z 0-9 _ - with no newline, required whenever a tool is
  listed. The agent pod reads it as `TOOL_RESEARCH_ENTRY_SECRET` while the mode is on, and the
  Open WebUI pod as `RAG_TOOL_RESEARCH_ENTRY_SECRET` only while the entry is listed. The docs
  Pipe sends it in the header pair the z/OS read uses (`X-Zos-Pipe-Secret` beside the audit
  tag), on this entry's calls only and in the read secret's place; the agent compares a
  tool-research request with this secret alone, so the read's secret on such a request is
  refused as a wrong one is (that this also holds for an explicit `false` is the build's rule, pending the maintainer's approval, ADR-0017 D4). So `manuals_search` needs nothing of the z/OS read: no bridge,
  no z/OS service user, `ZOS_READ_ENABLED` as it is. `dataset_read` still needs z/OS reads
  on with every guard, and those guards and the tool list are all a read in the mode needs:
  the mode's secret admits the request, and a z/OS read inside the turn asks for no second
  secret.
- **What stops a tool-research read.** Revoking the z/OS Pipe secret no longer stops a
  tool-research read. Switching z/OS reads off, or removing `dataset_read` from the tool
  list, does. In keys: changing or deleting the value of `ZOS_READ_PIPE_SECRET` stops the
  ordinary Docs read only; `ZOS_READ_ENABLED=false` (validate accepts it only once
  `dataset_read` is off `TOOL_RESEARCH_TOOLS`) or `dataset_read` removed from
  `TOOL_RESEARCH_TOOLS`, each followed by `airgap:deploy`, stops every z/OS read of the
  mode. Revoking the mode's own secret stops the whole entry, its searches included.
- **The audit-tag key.** Every tool call's audit line carries one tag. With z/OS reads on the
  key is the read's (`ZOS_READ_AUDIT_SECRET`), so a user has the same tag on both paths:
  leave `TOOL_RESEARCH_AUDIT_SECRET` empty (naming the read's Secret and data key again is
  accepted; any other is refused). With z/OS reads off and Open WebUI on,
  `TOOL_RESEARCH_AUDIT_SECRET` (chart `toolResearch.auditKey.secretName`; data key
  `TOOL_RESEARCH_AUDIT_SECRET_KEY`, default `audit-key`) is required: printable ASCII from at
  least 32 random bytes, as for the read's key. The Open WebUI pod reads it as
  `RAG_TOOL_RESEARCH_AUDIT_KEY`, only for this entry's calls; the other entries still send no
  header.
- **The Splunk search (`splunk_search`, ADR-0017 D4).** The agent becomes the Splunk gateway's
  second caller, `service:rag-agent`, and runs the gateway's four fixed SMF templates
  ([team tools](team-tools.md#splunk-agent-caller)) and, when the site marks any, the site's
  own templates marked `offer_to_agent` in the gateway configuration (step 5 of the
  [gateway steps](#splunk-gateway-deploy); none by default). Keys: `TOOL_RESEARCH_SPLUNK_SECRET` (chart
  `toolResearch.splunk.secretName`) names an operator-created Secret with data key
  `agent-secret` (at least 32 of A-Z a-z 0-9 _ -), the agent's own bearer at the gateway, read
  by the agent and the gateway pods; it is never `SPLUNK_GATEWAY_SECRET`, the mode's or a z/OS
  read's Secret. `TOOL_RESEARCH_SPLUNK_SMF30`, `TOOL_RESEARCH_SPLUNK_SMF14_15` and
  `TOOL_RESEARCH_SPLUNK_SMF62_64` (chart `toolResearch.splunk.smf.*`) are the site's names for
  each SMF source, comma-separated `name=value`: `index` (one of the gateway's
  `backend.allowed_indexes`), `sourcetype`, `retention_days` (1 to 366), `job`, and for SMF 30
  `step`, `procstep`, `program`, `completion`, `abend`, `subtype`, for the others `dataset`
  and `record_type`. There is no default: a source left unset offers none of its templates, and
  at least one is required. While `splunk_search` is listed (and only then) the chart renders
  the agent's `TOOL_RESEARCH_SPLUNK_URL` and secret, the gateway's `SPLUNK_GATEWAY_AGENT_SECRET`,
  its `smf.json` names file, and an ingress rule for agent pods on the gateway's
  NetworkPolicy. Validate, deploy and the chart refuse `splunk_search` without the Splunk gateway
  (`SPLUNK_GATEWAY_ENABLED=true`), without the Secret or an SMF block, with a block whose keys
  or values fall outside those rules or an index the gateway may not search, or unless every
  Open WebUI sign-in and admin role is in `SPLUNK_GATEWAY_APPROVED_ROLES` (either gateway mode:
  the agent sees no group on the Docs path), or with `AGENT_NETWORK_POLICY=false` or
  `AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES` set: the caller paths of ADR-0012 D3 guard (c)
  are closed for this tool as for z/OS reads, so with it listed no agent ServiceMonitor is
  deployed and no monitoring namespace reaches the agent port (metrics stay on in-namespace).
  Whenever `TOOL_RESEARCH_SPLUNK_SECRET` is set, listed or not, validate and deploy
  also refuse a missing Secret or key, an `agent-secret` outside the shape (`E_TOOL_RESEARCH_SPLUNK_SECRET`) and, in bearer
  mode, one equal to Open WebUI's bearer (`E_TOOL_RESEARCH_SPLUNK_SECRET_REUSED`); no value or
  site name is shown. The call ceiling and timeout are site tunables
  (`TOOL_RESEARCH_MAX_SPLUNK_CALLS`, `TOOL_RESEARCH_SPLUNK_TIMEOUT_S`). The gateway-wide caps now
  count both callers: size them for both. ADR-0017 D6 offers no Splunk tool before the paced
  check and an approved operation deadline, and validate, deploy, the chart and the agent's
  start-up refuse `splunk_search` until both hold: `TOOL_RESEARCH_SPLUNK_PACED_CHECK=true` (chart
  `toolResearch.splunk.pacedCheck`, the operator's record that the paced check passed at the site)
  and an operation deadline above 300 s. The recorded check lifts D6's interim rule, so the
  operation deadline's bound is the Route's ([paced lift](agent.md#tool-research-paced-lift)).
  To switch the tool on, in order: pass the paced check at the site; set
  `TOOL_RESEARCH_SPLUNK_PACED_CHECK=true`, `ROUTE_TIMEOUT_S` of 302 or more and
  `TOOL_RESEARCH_DEADLINE_S` above 300 and below it (the mode's own deadline, so no other
  request's deadline changes), with the keys above, and deploy; run the
  [qualification](eval.md#tool-research-qualification) with the tool; then add
  `splunk_search` to `TOOL_RESEARCH_TOOLS`, validate and deploy. Without the record the keys
  above can be set and are written, and render nothing. Field names in the SMF keys follow the gateway's one rule
  (`site_field_names` in `src/mainframe_rag/gateways/smf_templates.json`): validate and deploy
  refuse exactly the names the gateway refuses (search keywords, index and time modifiers, the
  templates' own names except a field's own output name); the chart checks the shape only, so on a
  helm-direct install a refused name renders and the gateway then refuses to start. The agent reads the
  gateway's template list once at start-up: restart the agent after the gateway is Ready (as for
  the z/OS bridge), or the mode starts with an empty catalogue and is refused. Rotation: change
  the Secret, then restart the agent and the gateway.
- **The GitLab reads (`read_file`, `read_job_log`, ADR-0017 D4; ADR-0014 D4 as amended).** The
  agent becomes the GitLab gateway's second caller, `service:rag-agent`, served only these two
  tools: one text file of a project by its exact path, or the end of one CI job's log. Keys:
  `TOOL_RESEARCH_GITLAB_SECRET` (chart `toolResearch.gitlab.secretName`) names an
  operator-created Secret with data key `agent-secret` (at least 32 of A-Z a-z 0-9 _ -), the
  agent's own bearer at the gateway, read by the agent and the gateway pods; it is never
  `GITLAB_GATEWAY_SECRET`, `TOOL_RESEARCH_SPLUNK_SECRET`, the mode's or a z/OS read's Secret.
  While `read_file` or `read_job_log` is listed (and only then) the chart renders the agent's
  `TOOL_RESEARCH_GITLAB_URL` and secret, the gateway's `GITLAB_GATEWAY_AGENT_SECRET`, and an
  ingress rule for agent pods on the gateway's NetworkPolicy. Validate, deploy and the chart
  refuse either tool without the GitLab gateway (`GITLAB_GATEWAY_ENABLED=true`), with
  `AGENT_NETWORK_POLICY=false` or `AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES` set (the caller
  paths of ADR-0012 D3 guard (c) are closed as for z/OS reads, so with a GitLab read listed no
  agent ServiceMonitor is deployed and no monitoring namespace reaches the agent port), without
  the Secret, with the Secret named as another of those Secrets, without
  `OPENWEBUI_OIDC_ALLOWED_ROLES`, or unless every Open WebUI sign-in and admin role is in
  `GITLAB_GATEWAY_APPROVED_ROLES` (either gateway mode, no group waiver: the agent sees no group
  on the Docs path). No name or value is shown. The call ceiling and timeout are site tunables
  (`TOOL_RESEARCH_MAX_GITLAB_CALLS`, `TOOL_RESEARCH_GITLAB_TIMEOUT_S`). The gateway-wide caps
  count both callers: size them for both. Whenever `TOOL_RESEARCH_GITLAB_SECRET` is set,
  listed or not, validate and deploy read the Secret before any change and refuse a missing
  Secret or key, an `agent-secret` outside the shape (`E_TOOL_RESEARCH_GITLAB_SECRET`), in bearer
  mode one equal to Open WebUI's bearer, and in either mode one equal to the gateway's
  `gitlab-token` (`E_TOOL_RESEARCH_GITLAB_SECRET_REUSED`): the agent holds a caller credential for
  the gateway, never a GitLab token. No value is shown. The agent checks the shape again when it
  starts and the gateway the difference from Open WebUI's bearer. A helm-direct install skips
  validate: there a Secret that does not exist, or has no `agent-secret` key, leaves the one
  gateway pod unable to start, which takes the Team model's GitLab tools down too: create it
  before deploying. The agent reads the tools the gateway lists for it once at
  start-up: restart the agent after the gateway is Ready, or the mode's GitLab reads stay
  refused until it restarts. Rotation: change the Secret, then restart the agent and the gateway.
- **Refused by validate, deploy and the chart render**, with fixed messages and before any change:
  a tool without the mode switch; a name outside the catalogue (also while the mode is off);
  `dataset_read` without `ZOS_READ_ENABLED=true`; a tool without `TOOL_RESEARCH_PIPE_SECRET`;
  that Secret named as any z/OS read Secret or as the audit-key Secret; with z/OS reads on,
  a `TOOL_RESEARCH_AUDIT_SECRET` that is not the read's; with z/OS reads off and Open WebUI
  on, a tool without `TOOL_RESEARCH_AUDIT_SECRET`. Validate and deploy also read the Secrets
  before any change: a missing or empty key, a `pipe-secret` value outside the shape
  (`E_TOOL_RESEARCH_PIPE_SECRET`), and the value of the z/OS read's Pipe secret
  (`E_TOOL_RESEARCH_PIPE_SECRET_REUSED`) are refused; no value is shown. The two values are
  compared on live runs with the mode on (`TOOL_RESEARCH_ENABLED=true`; not in a dry run), whenever both
  `TOOL_RESEARCH_PIPE_SECRET` and `ZOS_READ_PIPE_SECRET` are set,
  with z/OS reads on or off, because both travel in one header: two named Secrets that hold
  one value are refused with reads off too, not only once reads are switched on. While
  `ZOS_READ_PIPE_SECRET` is unset, or names a Secret that does not exist yet, there is no
  value to compare, and the first run that has both values is the one that refuses an equal
  pair. The mode alone, with
  no tool, is accepted without any Secret and lists no entry. The z/OS tool's guards are the
  z/OS read's own, so
  every refusal of [z/OS reads](#zos-read-deploy) applies unchanged: each sign-in and admin role in
  `ZOS_READ_APPROVED_ROLES`, no Route to the agent (the chart renders none and the Route exposure
  check refuses one, ADR-0018), the agent NetworkPolicy on with no extra namespace,
  the Pipe secret and the audit key.
- **When the entry is listed.** Only while the agent can run the mode: the mode on, a tool
  listed, and every listed z/OS tool registered by the bridge (`dataset_read` in
  `ZOS_READ_ENABLED_TOOLS`). `manuals_search` is the agent's own retrieval and needs no
  registration. The mode alone, or a list with a tool the bridge does not register, is accepted
  and lists no entry: the agent then offers nothing (it offers the whole list or none of it)
  and refuses every tool-research turn.
- **Before turning it on.** Each tool is switched on only after its qualification receipt
  (ADR-0017 D8): `sh scripts/airgap/qualify_tools.sh --tools <the tools to be listed>` (Task entry:
  `sh scripts/tools/run-task.sh airgap:qualify-tools -- --tools <the tools to be listed>`), read-only,
  works with the mode still off, and exits 0 only when every row meets the thresholds
  ([tool-research qualification](eval.md#tool-research-qualification)). Exit 0 is necessary,
  not sufficient. Still owed before the switch: the maintainer's approval of the thresholds
  (until then every receipt says `thresholds` `proposed`, and an exit 0 qualifies nothing);
  D8's paced-stream check at the site (a stream with keepalives outlives the router's idle
  limit), recorded with the receipt; and, before the run, the agent container's memory
  headroom, because the run loads a second agent app in that container (about 165 MB measured
  in process with a mock model; a container that runs out of memory restarts, serving
  included). The run calls the site's model about 20 times per pass on the pod's own gateway
  key. For `dataset_read` only: z/OS reads are deployed and their probes
  pass ([z/OS reads](#zos-read-deploy)). The manuals search needs none of that. The agent
  refuses to start unless `REQUEST_DEADLINE_S` is above zero and its stage budget (20 s) and
  the answer reserve (232 s) together stay strictly below it, whatever tools are listed.
  Validate, and deploy before any change, refuse a selection outside that bound with a fixed
  message that names the keys, so the rollout is never started with it. A
  `REQUEST_DEADLINE_S` from 253 to 299 passes, the chart's 270 s (the key unset) included,
  with `dataset_read`, `manuals_search`, both, or no tool. Those figures are the defaults:
  the stage budget, the reserve and the mode's own deadline are [site tunables](#site-tunables)
  (`TOOL_RESEARCH_STAGE_BUDGET_S`, `TOOL_RESEARCH_ANSWER_RESERVE_S`,
  `TOOL_RESEARCH_DEADLINE_S`), and the check reads each as the agent pod will hold it, the
  operator's value when the key is set and the agent's default otherwise
  (`tunables.effective`; tests drive this rule and the agent's own with one table). Its
  refusal shows the seconds in effect. With `TOOL_RESEARCH_DEADLINE_S` set, the sum must stay
  strictly below that deadline instead, and the refusal names that key. A sum that reaches
  the highest deadline that can be set (299 s, or one second below `ROUTE_TIMEOUT_S` with
  `TOOL_RESEARCH_SPLUNK_PACED_CHECK=true`) fits under none, so its refusal names the two keys
  of the sum and advises no deadline. With `TOOL_RESEARCH_DEADLINE_S` set and `REQUEST_DEADLINE_S=0`
  (no request deadline), the refusal asks for a request deadline above 0; when
  `TOOL_RESEARCH_DEADLINE_S` is itself at or below the sum, the next run refuses again and
  names that key.
  The rule is ADR-0017 D2's, decided 2026-12-08.
- **How long a turn investigates.** No tool timeout is counted at start-up, because a call
  still running when the answer's reserved time begins is no longer awaited: the answer
  lists it as not finished and is written from what is held. The investigation therefore has
  `REQUEST_DEADLINE_S` less 233 s (the default reserve and its 1 s guard) from the start of
  the request, the first retrieval included: 37 s at 270, 66 s at 299, 20 s at 253. A read may take the bridge timeout (15 s). A
  search may take its embed and Qdrant timeouts (60 + 30 s, and 5 s more with rerank on),
  longer than the investigation at any accepted deadline, so a search that slow is always
  cut. A search whose embed or Qdrant call fails or times out before that point still ends
  the turn with the fixed retrieval failure, as a failed first search does
  ([agent contract](agent.md#tool-directed-research)).
- **Turning it on.** Create the entry's Secret, without the trailing newline that the
  preflight refuses:
  `openssl rand -hex 32 | tr -d '\n' | oc -n <ns> create secret generic tools-pipe --from-file=pipe-secret=/dev/stdin`,
  and set `TOOL_RESEARCH_PIPE_SECRET=tools-pipe`. With z/OS reads off, also create the
  audit-tag key
  (`openssl rand -hex 32 | oc -n <ns> create secret generic tools-audit --from-file=audit-key=/dev/stdin`)
  and set `TOOL_RESEARCH_AUDIT_SECRET=tools-audit`. Set `TOOL_RESEARCH_ENABLED=true` and
  `TOOL_RESEARCH_TOOLS` to `dataset_read`, `manuals_search` or both, comma-separated
  (`TOOL_RESEARCH_TOOLS=dataset_read,manuals_search`), run `airgap:validate` (the summary
  gains a "Tool research" line with the tool list) and `airgap:deploy`.
- **A deployment that already lists a tool.** It must add one thing: the mode's
  Secret (the first command above) and `TOOL_RESEARCH_PIPE_SECRET`. Until then validate and
  deploy stop before any change with "TOOL_RESEARCH_TOOLS lists a tool without
  TOOL_RESEARCH_PIPE_SECRET: ... Create the Secret (key pipe-secret) and set it, or clear
  TOOL_RESEARCH_TOOLS". The guards and the tag stay as they were; what stops a
  tool-research read changes (above), and with `manuals_search` alone listed a
  tool-research turn no longer makes the read the ordinary entry makes: it reads a dataset
  only while `dataset_read` is listed. This rule is the build's, pending the maintainer's approval (ADR-0017 D4). During that deploy, between the agent's
  rollout and the install of the new docs Pipe, the entry answers its fixed text ("Tool
  research is not available in this deployment. Choose another Rosetta model and retry."):
  the stored Pipe still sends the z/OS read's secret, which the agent now refuses on a
  tool-research request. Every other entry is unaffected.
- **Check after.** In this order:
  1. The agent rollout finishes (`oc -n "$NAMESPACE" rollout status deploy/rag-agent`). A pod
     that does not start names the refused Setting in its log.
  2. Both sides carry the switch:
     `oc -n "$NAMESPACE" set env deploy/rag-agent --list | grep TOOL_RESEARCH` shows the mode,
     the tool list and `TOOL_RESEARCH_ENTRY_SECRET` as a reference to the Secret (never its
     value), and the same command on `deploy/rag-openwebui` shows `RAG_TOOL_RESEARCH=true`
     and `RAG_TOOL_RESEARCH_ENTRY_SECRET` as the same reference.
  3. The agent's start-up log line `tool_research_catalogue` has `tools` equal to `listed`.
     With a z/OS tool listed, `tools=0` means the bridge's tool list could not be read when
     the agent started, or does not register a listed tool; the mode stays refused until the
     agent restarts (`oc -n "$NAMESPACE" rollout restart deploy/rag-agent` once `rag-mcp-ftp`
     is Ready). With `manuals_search` alone no bridge is asked.
  4. Grant the entry. Open WebUI shows a model only with its own read grant: an admin grants
     `mainframe_rag_docs.tool_research` to the docs group, as for the depth entries
     ([answer depth](#owui-answer-depth)); no tools, no knowledge, `citations` on.
  5. A signed-in user picks the entry and asks about an allowlisted dataset. The answer starts
     with the agent's list of calls, and the final status carries the z/OS observation part.
     With `manuals_search` alone, a question the first search answers only in part: the
     answer starts with the list when the model asked for a follow-up search, and the agent
     logs one `live_fetch` line per search with `source: manuals` and an `audit_tag`.
     The fixed text "Tool research is not available in this deployment" means the agent refused
     the mode, or the Open WebUI pod has no usable entry secret or audit-tag key: repeat checks
     1 to 3. The wording is pending maintainer approval.
- **Rotating the entry's secret.** Both pods read it from their environment at start. Replace
  the value (same shape, no newline; never the z/OS read's value):
  `openssl rand -hex 32 | tr -d '\n' | oc -n <ns> create secret generic tools-pipe --from-file=pipe-secret=/dev/stdin --dry-run=client -o yaml | oc -n <ns> apply -f -`,
  then `oc -n <ns> rollout restart deploy/rag-agent deploy/rag-openwebui` and wait for both.
  Between the two restarts the values differ: the entry returns the fixed "not available"
  text after one call and makes no tool call; every other entry, and the ordinary z/OS read,
  is untouched, because neither uses this secret. Run `airgap:validate` after replacing the
  value: it refuses the z/OS read's value here. Rotating the z/OS read's Pipe secret
  ([z/OS reads](#zos-read-deploy)) does not touch this entry: a tool-research turn does not
  use that secret, so it keeps reading z/OS through that window (above).
  Rotating the entry's audit-tag key (z/OS reads off) breaks the link to earlier tags; restart
  `deploy/rag-openwebui` only.
- **Turning it off.** Remove both keys (or set `TOOL_RESEARCH_ENABLED=false` and clear
  `TOOL_RESEARCH_TOOLS`) and re-run `airgap:deploy`. The entry disappears and the agent refuses
  the field. A chat that names the entry falls back to `DEFAULT_MODELS` on opening, as for
  research mode above. The grant row stays unused. Turning z/OS reads off needs
  `dataset_read` removed from `TOOL_RESEARCH_TOOLS` first, and, when `manuals_search` stays
  listed, `TOOL_RESEARCH_AUDIT_SECRET` set; validate refuses otherwise. Naming the read's
  former audit Secret and data key there keeps each user's tag; a new key starts new tags.

**Patch policy and advisory switch-off (ADR-0007 P1).** The maintainer owns patching. Agents
prepare a monthly import of the latest upstream release as a dedicated pin-bump PR, carrying the
base and derived digests, the licence record, the re-run of every ADR-0007 condition, and an
upgrade of a PVC copy. Upstream fixes land only on its latest release. If a published High or
Critical advisory affects the running pin and stays unpatched for **14 days**, switch the front end
off with the rollback flag below until a qualified import is deployed.

**Rollback (K1).** Set `OPENWEBUI_ENABLED=false` and re-run `airgap:deploy`. Helm removes the
Deployment, Service, Route, NetworkPolicy and ConfigMap. The claim `rag-openwebui-data` is kept
(`helm.sh/resource-policy: keep`), and nothing purges it while the front end is off. The agent
is unchanged. A database that a
newer pin has migrated rolls back only through the copy of the volume taken before the upgrade.
Open WebUI runs its database migrations at start (`ENABLE_DB_MIGRATIONS`, default on): the
first v0.13.4 start adds tables (comments, notifications, refresh-token sessions, chat view
state) and columns, and the older image cannot open the result. Before the first start of a new
pin, take that copy with [copy-out](#owui-copy-out); roll back with
[restore](#owui-restore). To retire the front end
for good, delete the claim explicitly (`oc delete pvc rag-openwebui-data`); no deploy path does
that.

<a id="owui-copy-restore"></a>
**Copy-out and restore across a database migration.** K1 keeps the claim but cannot undo
a migration. To roll back across an upgrade that migrates the database, restore a copy of the
volume taken before the upgrade. The procedure needs only namespace-admin `oc` rights, the Open
WebUI image the Deployment already runs (it is in the registry), and the bastion's disk. Release
A is the running release and B the upgrade. Run both blocks on the bastion with `NAMESPACE`
set as in A's `airgap.env` and `A_WORKSPACE` naming A's workspace, the one the
[upgrade runbook](install_and_ops.md#upgrade-and-recovery-runbook) keeps for rollback.

- **Data handling.** The copy holds chat text. Keep it on the bastion in A's workspace, mode 0600
  (the blocks set `umask 077`), and never move it out of the enterprise. Delete it when the
  upgrade is signed off and no rollback is planned, or after `OPENWEBUI_RETENTION_DAYS` (see
  Retention above) at the latest.
- **Why not a VolumeSnapshot.** It needs a VolumeSnapshotClass that namespace-admin may use, and a
  site may not have one. The copy works on any RWO claim.

<a id="owui-copy-out"></a>
**Copy out** (upgrade runbook step 3, right before B's `airgap:deploy`; Open WebUI stays down
until B's deploy starts it):

```sh
umask 077
cd "$A_WORKSPACE"
OW_IMG=$(oc -n "$NAMESPACE" get deploy rag-openwebui -o jsonpath='{.spec.template.spec.containers[?(@.name=="openwebui")].image}')
OW_PULL=$(oc -n "$NAMESPACE" get deploy rag-openwebui -o jsonpath='{.spec.template.spec.imagePullSecrets[0].name}')
echo "image=$OW_IMG pull=$OW_PULL"          # the image must be non-empty; pull is empty only if the deploy uses no pull secret
OW_PULL_ITEM=
[ -z "$OW_PULL" ] || OW_PULL_ITEM="{name: \"$OW_PULL\"}"
oc -n "$NAMESPACE" scale deploy/rag-openwebui --replicas=0
oc -n "$NAMESPACE" wait --for=delete pod -l app=rag-openwebui --timeout=180s
cat > owui-copy-pod.yaml <<EOF
apiVersion: v1
kind: Pod
metadata:
  name: rag-openwebui-copy
spec:
  restartPolicy: Never
  automountServiceAccountToken: false
  enableServiceLinks: false
  imagePullSecrets: [$OW_PULL_ITEM]
  securityContext: {runAsNonRoot: true, seccompProfile: {type: RuntimeDefault}}
  containers:
    - name: copy
      image: "$OW_IMG"
      command: ["sleep", "3600"]
      securityContext: {allowPrivilegeEscalation: false, readOnlyRootFilesystem: true, capabilities: {drop: [ALL]}}
      resources: {requests: {cpu: 50m, memory: 64Mi}, limits: {cpu: 500m, memory: 256Mi}}
      volumeMounts: [{name: data, mountPath: /data}]
  volumes:
    - name: data
      persistentVolumeClaim: {claimName: rag-openwebui-data}
EOF
oc -n "$NAMESPACE" apply -f owui-copy-pod.yaml
oc -n "$NAMESPACE" wait --for=condition=Ready pod/rag-openwebui-copy --timeout=180s
oc -n "$NAMESPACE" exec rag-openwebui-copy -- tar -C /data --exclude=./lost+found -cf - . > owui-data-A.tar   # block volumes have a root-only lost+found the pod cannot read
oc -n "$NAMESPACE" exec rag-openwebui-copy -- sh -c 'cd /data && sha256sum webui.db' > owui-db-A.sha256.pod
tar -xOf owui-data-A.tar ./webui.db | sha256sum
cat owui-db-A.sha256.pod                     # the two hashes must be equal
oc -n "$NAMESPACE" delete pod rag-openwebui-copy --wait=true
```

- If anything above fails, **stop and resume A**:
  `oc -n "$NAMESPACE" delete pod rag-openwebui-copy --ignore-not-found`, then
  `oc -n "$NAMESPACE" scale deploy/rag-openwebui --replicas=1`.
- B's `airgap:deploy` starts Open WebUI again, with 1 replica. If `rag-openwebui` still shows
  0/0 after the deploy, run `oc -n "$NAMESPACE" scale deploy/rag-openwebui --replicas=1`. The
  scale command is only a fallback: in the rehearsals the deploy brought it back to 1/1 by itself.

<a id="owui-restore"></a>
**Restore** (rollback, upgrade runbook step 4, before A's `airgap:deploy`):

```sh
umask 077
cd "$A_WORKSPACE"
oc -n "$NAMESPACE" scale deploy/rag-openwebui --replicas=0
oc -n "$NAMESPACE" wait --for=delete pod -l app=rag-openwebui --timeout=180s
# Reuse owui-copy-pod.yaml from the copy-out (A's image; it has tar).
oc -n "$NAMESPACE" apply -f owui-copy-pod.yaml
oc -n "$NAMESPACE" wait --for=condition=Ready pod/rag-openwebui-copy --timeout=180s
oc -n "$NAMESPACE" exec rag-openwebui-copy -- sh -c 'find /data -mindepth 1 -maxdepth 1 ! -name lost+found -exec rm -rf {} +'
oc -n "$NAMESPACE" exec -i rag-openwebui-copy -- tar -C /data --strip-components=1 -xf - < owui-data-A.tar   # strip the "./" root entry: the pod cannot change the mount root's mode
oc -n "$NAMESPACE" exec rag-openwebui-copy -- sh -c 'cd /data && sha256sum webui.db'   # must equal owui-db-A.sha256.pod
oc -n "$NAMESPACE" delete pod rag-openwebui-copy --wait=true
```

- **If any step of the restore fails, stop. Do not deploy A**, because A cannot start on a
  partly restored or migrated database. Repeat the restore from the start; it empties the volume
  first. Open WebUI stays down meanwhile, and the agent is unaffected.

Then run A's `airgap:deploy` from A's workspace (upgrade runbook step 4). A's Open WebUI must
start cleanly. A "Can't locate revision" exit means the restore is incomplete: repeat the
restore.

**What the rehearsal covers.** `kind-openwebui-operator` runs both blocks as written, under
`set -eu` (it stops at the first failing command, as the stop rules require of the operator),
with a restricted-v2 UID stand-in for the helper pod as for Open WebUI
([acceptance lane](openwebui-dev.md#acceptance-lane)). A chat written after the copy-out is gone
after the restore, and every chat recorded before it is back. On Kind a plain `-xf` fails on the
mount root's mode as at a site (2026-11-24 rehearsal), so `--strip-components=1` is exercised.
Kind's volumes have no `lost+found`
(`--exclude=./lost+found` is covered only by a stub test with an unreadable `lost+found`).
B is the same release there, so the lane does not exercise a migration.

**Allow-list proxy (ADR-0007 E1).** Open WebUI disables some features in its UI
only: `/api/v1/files` stores uploads with uploads off (found in a Kind trial of ADR-0007 V1), the
`/api/v1/retrieval/process/*` routes check no feature flag, and knowledge and audio rest on
permissions that admins bypass. The server also decodes percent-encoding before routing, so a
raw-path Route cannot block `/api/v1/%66iles/` or `/api/v1%2Ffiles/`. The pod therefore runs
an `nginx-unprivileged` sidecar (`proxy`, pinned in `images.txt`, bundled with the Open WebUI
image as `openwebui-proxy-image.tar`) as its only listener. Open WebUI listens on
`127.0.0.1:8080`. The Service, Route and probes target the proxy on 8443; the config is
`charts/mainframe-rag/files/openwebui/proxy.nginx.conf`, shipped verbatim in
`ConfigMap/rag-openwebui-proxy`. It decides on nginx's decoded, normalised `$uri`
(`merge_slashes on`), forwards the original request line, and answers `403 denied` for
everything outside the allow-list. Access logs are off.

Chat folders (`ENABLE_FOLDERS=true`) pass: the folder page `/folders/<id>`, and the folder
API by id (hex and hyphens; v0.13.4 ids are uuid4) for list and create, read, delete, rename and
settings, move, expand, mark read, the owner's chat list (`/{id}/shared/chats`, which the
folder page uses) and, since v0.13.x, the folder page's filters (`/{id}/tags`,
`/{id}/users`) and a chat's status on the folder board (`/{id}/chats/{chat id}/status`), all
behind the folder's own read check. Folder sharing stays off. The proxy refuses
the grant route `/api/v1/folders/{id}/access/update` (gated on the sharing permission since
v0.13.x, refused here regardless), the shared-folder list `/api/v1/folders/shared`
(the sidebar treats that refusal as an empty list) and a folder's automations.

v0.13.x routes the proxy refuses: the refresh-token session API
`/api/v1/auths/sessions*` (an explicit deny ahead of the allowed `auths` prefix; nginx takes the
first matching entry), Tether (`/api/v1/tether`, which has no admin switch), comments
(`/api/v1/comments`), video generation (`/api/v1/videos`) and the notifications inbox
(`/api/v1/notifications`). The chart also pins `ENABLE_COMMENTS`, `ENABLE_NOTIFICATIONS`,
`ENABLE_VIDEO_GENERATION`, `ENABLE_TOOL_PERMISSIONS_AUTO` and `ENABLE_TOOL_SEARCH` to `false`
(the last two call an external endpoint by default); comment and notification rows would sit
outside the chat purge. v0.13.4 also adds routes under prefixes the proxy already admits, each
access-checked by the server (the v0.13.4 re-audit lists them): a chat's view state, parameters,
tag colour and search snippet for its owner or reader, resuming one's own temporary chat, and
admin-only rotation or deletion of another user's API key. An admin can therefore mint a key in
another admin's name; the key still works only on the installer's endpoints (below). A folder's system prompt reaches the docs
Pipe as a system turn, and the Pipe drops it. Its knowledge entries resolve to nothing, because
no file, knowledge collection or note can exist (ADR-0007 V1).

Site acceptance, with `$C` a signed-in user's session cookie and `$H` the Route host. Every
request must return `403` (or `400` for the null byte) and must store nothing:

```sh
for p in /api/v1/files/ /api/v1/files /API/v1/files/ //api/v1/files/ /api/v1/./files/ \
         /api/v1/%66iles/ /api/v1%2Ffiles/ /api/v1/files%2F /%61pi/v1/files/ \
         /api/v1/chats/%2e%2e/files/ /api/v1/%2566iles/ /api/v1/files%00 \
         /api/v1/retrieval/process/text /api/v1/knowledge/ /api/v1/audio/transcriptions \
         /openai/chat/completions /ollama/api/chat /api/v1/utils/code/execute \
         /api/v1/prompts/create /api/v1/prompts/list \
         /api/v1/prompts/id/00000000-0000-4000-8000-000000000000/access/update \
         /api/v1/auths/sessions /api/v1/auths/sessions/refresh /api/v1/tether/connect \
         /api/v1/comments/ /api/v1/notifications/inbox/count \
         /api/v1/folders/shared \
         /api/v1/folders/00000000-0000-4000-8000-000000000000/access/update; do
  printf '%s ' "$p"; curl -sk -o /dev/null -w '%{http_code}\n' -X POST -b "$C" "https://$H$p"
done
```

Then sign in and open a chat: a conversation must answer through each Rosetta model.

**Re-audit the allow-list on every Open WebUI import (ADR-0007 P1).** Each import PR must (1) list
the router prefixes and handlers of the new release (`main.py` `include_router`, each
router's feature and permission checks) and sort them into server-enforced and UI-only; (2) record
the table in the PR; (3) add nothing to the allow-list that is UI-only for a disabled feature;
(4) re-run the nginx config test (`tests/test_openwebui_proxy_nginx.py`, pinned image) and the
curl checks above; and (5) re-run a browser trace of the pilot flows (sign-in, chat, admin
pages, Pipe install) to catch a path the UI newly needs. A UI error on a denied path is the
signal to decide, not to widen the list by default.

**Admin API key (installer).** The Pipe and shared-prompt installers need one admin key. The
chart sets `ENABLE_API_KEYS=true`, `USER_PERMISSIONS_FEATURES_API_KEYS=false` (users cannot
create keys; admins bypass the permission) and `ENABLE_API_KEYS_ENDPOINT_RESTRICTIONS=true` with
`API_KEYS_ALLOWED_ENDPOINTS=/api/v1/functions,/api/v1/prompts`, so a key works only on the
Functions and Prompts APIs. Rotate or delete the key after an install if you prefer: `deploy.sh`
prints the explicit not-done notices without it. The settings are pending run-2 of the Kind
qualification.

**Shared prompts.** The chat `/` commands are repository-owned templates in
`charts/mainframe-rag/files/openwebui/prompts.json` (`{"prompts": [{"command", "name",
"content"}]}`; commands are lowercase words joined by hyphens, plain text only). To change them,
edit the file and re-run `airgap:deploy`; an empty list removes them all. After the docs Pipe,
deploy runs `provision_prompts.py` in the pod with the admin key on stdin and the repository
hashes of the file and of itself. It refuses a mounted copy that is not this release's (the
ConfigMap mount can trail the release by a minute: wait, then re-run) and an invalid file, proves
the key on the admin-only Function listing, and then converges: it creates, updates and removes
the prompts it manages (marked in their metadata) and never writes any other prompt. A
repository command held by a prompt it does not manage fails the deploy before any write. Every
signed-in user gets read access only; since v0.12.4 the update route ignores sharing, so the
installer restores that read grant through `/api/v1/prompts/id/{id}/access/update`. Users cannot create or import prompts
(`USER_PERMISSIONS_WORKSPACE_PROMPTS_ACCESS` and `_IMPORT` are pinned to `false`; stored XSS
through prompts was CVE-2025-64495). The proxy admits the installer's prompt calls only from the
pod's loopback (ADR-0007 E1), so the Route reaches no prompt write and the admin workspace
cannot edit them either. The listing shows users the installing admin as the owner. Without the
admin key deploy prints `shared prompts NOT provisioned`.

**Requirements.** The Route API (OpenShift; deploy refuses the front end without it) and an
enforcing CNI. The Kind lanes do not enable the front end yet: an e2e run with it enabled needs
a test IdP and the docs Pipe.

<a id="splunk-gateway-deploy"></a>
## Team tools: Splunk gateway (ADR-0015)

The [Splunk gateway](team-tools.md#splunk-gateway) is a read-only team tool
offered by default through its own Team model on the Open WebUI instance
([ADR-0010](adr/0010-team-tools-on-open-webui.md) TD1; the Docs models stay
tool-free; [a default, not a lock](#team-models-both-gateways)). It is **off by
default**: `SPLUNK_GATEWAY_ENABLED` in `airgap.env`
(strict boolean, `teamTools.splunk.enabled`). With it off, none of the objects
or settings below render, and every other object is byte-identical to a render
without them.

**What `SPLUNK_GATEWAY_ENABLED=true` renders.**
- `ConfigMap/rag-splunk-gateway` with `config.json` (the site's gateway
  configuration, step 5) and `ca-bundle.crt` (step 2), mounted read-only at
  `/etc/mainframe-rag/splunk-gateway`. A change to either rolls the pod.
- `Deployment/rag-splunk-gateway`: `python3 -m mainframe_rag.gateways.splunk` on the
  agent image (TD2), port 8080, `/healthz` probes, hardened like the agent
  (`restricted-v2`, read-only root, no service-account token, `/tmp` emptyDir).
  Environment: `GATEWAY_CONFIG_FILE`, `SPLUNK_AUTH_MODE`, `SPLUNK_MCP_TOKEN` (Secret
  key `splunk-mcp-token`), and `SPLUNK_GATEWAY_BEARER_SECRET` (`bearer-secret`,
  bearer mode) or the optional `SPLUNK_GATEWAY_TOKEN_EXCHANGE_SECRET`
  (`token-exchange-client-secret`, oidc mode). Replicas are fixed at 1 with the
  `Recreate` strategy: the gateway-wide caps of ADR-0015 D10
  (`max_concurrent_total` 3, `rate_per_minute_total` 60) and the per-caller limits
  live in process memory, so a second pod, or a surge pod during a rollout, would
  double them.
- `Service/rag-splunk-gateway`: ClusterIP on 8080. No Route.
- `NetworkPolicy/rag-splunk-gateway`, rendered with the gateway whatever
  `AGENT_NETWORK_POLICY` says. Ingress only from the Open WebUI pods
  (`app: rag-openwebui`) on 8080: ADR-0014 D4 guard (a), which ADR-0015 D7 applies
  to bearer mode B2. Egress only to cluster DNS, `SPLUNK_EGRESS_CIDRS` on
  `SPLUNK_EGRESS_PORT` (default 8089) and, in oidc mode,
  `SPLUNK_GATEWAY_IDP_EGRESS_CIDRS` on `SPLUNK_GATEWAY_IDP_EGRESS_PORT` (default
  443). It needs an enforcing CNI, which the site shows, as for the agent policy.
- Open WebUI side. This is the only case in which Open WebUI holds a model
  connection and a tool server (ADR-0010's amendments to ADR-0007 V2):
  - `ENABLE_OPENAI_API=true` with one LiteLLM connection, `models.reasoning.baseUrl`
    (`LLM_BASE_URL`, or `GATEWAY_BASE_URL`), limited to `LLM_MODEL_REASONING` with the
    prefix `team`: the one model id `team.<LLM_MODEL_REASONING>`. With the GitLab
    gateway on as well, each gateway has its own connection entry and model id instead
    ([both gateways on](#team-models-both-gateways)). A connection model
    without a database row is visible to admins only (step 9). Its key is Open WebUI's
    own per-leg key, data key `openwebui-llm-api-key` in the Secret
    `GATEWAY_API_KEY_SECRET` (TD3), always: the shared key `GATEWAY_API_KEY_SECRET_KEY`
    is never used for the Team model, even when it is set, and `teamTools.model.apiKeySecretKey` naming the shared key or
    another model leg's key is refused at render. When LiteLLM's
    certificate comes from the site CA (`GATEWAY_CA_CONFIGMAP`), Open WebUI trusts that
    complete bundle (`SSL_CERT_FILE`, as the agent does). `OPENWEBUI_IDP_CA_FILE` is
    then refused when the chart renders (in `airgap:validate` and `airgap:deploy`, before
    any cluster change), and the IdP CA goes into the same bundle.
  - `ENABLE_TOOL_SERVERS=true` and `TOOL_SERVER_CONNECTIONS` with one MCP entry,
    `http://rag-splunk-gateway:8080/mcp`, id `splunk` (tool id `server:mcp:splunk`).
    In bearer mode it sends the bearer secret, which the chart fills in from the
    Secret through a dependent environment variable (`$(MFR_SPLUNK_GATEWAY_KEY)`), so
    the rendered manifest holds no secret. In oidc mode it is `system_oauth`: the
    signed-in user's access token. The entry grants read to the group
    `TEAM_TOOLS_GROUP_ID` (step 6); empty means admin-only. `ENABLE_TOOLS`
    (workspace Python tools) stays `false`. In v0.13.4 `ENABLE_TOOL_SERVERS` also
    turns on Tether; the proxy already refuses `/api/v1/tether`.
  - `TASK_MODEL` and `TASK_MODEL_EXTERNAL` stay empty and every `ENABLE_*_GENERATION`
    setting `false` (TD8).
  - `NetworkPolicy/rag-openwebui` adds egress to the gateway pods on 8080 and to
    `TEAM_MODEL_EGRESS_CIDRS` on `TEAM_MODEL_EGRESS_PORT` (default 443).
  - With `ENABLE_PERSISTENT_CONFIG=false`, an admin-UI edit of the connection or the
    tool server lasts only until the next restart. Model rows (step 9) are kept in
    the database.
  - Open WebUI's MCP client first asks for `server/discover`; the gateway answers
    "method not found" and the client falls back to `initialize` *(source reading of
    v0.13.4, not yet exercised live)*.

**Refused combinations.** Both layers refuse before any cluster change, with a fixed
message that names keys and never values:
- `airgap.env` layer (`validate.sh`, `map_values.py`): `SPLUNK_GATEWAY_ENABLED=true`
  without `OPENWEBUI_ENABLED=true`, `LLM_BASE_URL` (or `GATEWAY_BASE_URL`),
  `LLM_MODEL_REASONING`, `GATEWAY_API_KEY_SECRET`, `SPLUNK_GATEWAY_SECRET`,
  `SPLUNK_GATEWAY_CONFIG_FILE`, `SPLUNK_GATEWAY_CA_FILE`, `SPLUNK_EGRESS_CIDRS` or
  `TEAM_MODEL_EGRESS_CIDRS`, or in oidc mode without
  `SPLUNK_GATEWAY_IDP_EGRESS_CIDRS`; an auth mode other than `oidc` or `bearer`; a CA
  file holding anything but PEM certificates; a configuration file that is not one
  JSON object, whose `gateway` is not `splunk`, whose `backend.ca_file` is not
  `/etc/mainframe-rag/splunk-gateway/ca-bundle.crt`, whose `backend.timeout_s` is
  not in (0, 60) and below `limits.tool_timeout_s`, that has no `auth` section in
  oidc mode, or whose `token_exchange.client_secret_env` is not
  `SPLUNK_GATEWAY_TOKEN_EXCHANGE_SECRET`. Before any mutation `deploy.sh` also
  requires the Secret keys `splunk-mcp-token` (and `bearer-secret` in bearer mode,
  matching `[A-Za-z0-9_-]{32,}`, never printed). `airgap:validate` and `airgap:deploy`
  require `openwebui-llm-api-key` in `GATEWAY_API_KEY_SECRET` whatever
  `GATEWAY_API_KEY_SECRET_KEY` says, and refuse with `E_TEAM_MODEL_KEY` without it.
- Chart layer (direct `helm template/upgrade`): the same checks on the
  `teamTools.*` values, `openwebui.enabled`, `models.reasoning.baseUrl`,
  `models.reasoning.model` and `gateway.apiKeySecretName`, except the timeout rule;
  an empty or null port or `teamTools.model.apiKeySecretKey` is refused too. The
  missing-inputs message also names the off switch. The gateway checks the rest of
  its configuration at start (exit 2, step 7).
- Both layers, bearer mode only: a configuration that does not meet guard (b) as
  enforced here (caller mode, below): an admin role that is not approved, or neither
  form established. `airgap:validate`, `airgap:config check`, `map_values.py` and so
  `airgap:deploy` refuse it before any cluster change
  (`model_config.team_tools_config`); the chart repeats the refusal for a direct
  `helm` render (`mainframe-rag.teamBearerGuard`). The message names the keys, never a
  role or the group id.

**Caller mode (`SPLUNK_GATEWAY_AUTH_MODE`, default `oidc`).** The default stays `oidc`;
the pilot sets `SPLUNK_GATEWAY_AUTH_MODE=bearer`
explicitly in `airgap.env` (step 7).
- `bearer` (named exception B2, the pilot posture): Open WebUI presents one shared
  secret ([bearer mode](team-tools.md#service-bearer)). The gateway sees one caller,
  `service:openwebui`: its limits cover the whole instance, and per-person
  attribution is only Open WebUI's chat history. In this mode the gateway knows no
  user, so the two guards of ADR-0014 D4, which ADR-0015 D7 applies to this gateway,
  decide who reaches the Splunk token; validate, deploy and render enforce both.
  - Guard (a) is the NetworkPolicy above, rendered whenever the gateway is.
  - Guard (b): bearer mode is refused unless every admin role is an approved team role
    and one of the guard's two forms holds. The rule is the
    [GitLab gateway's](#gitlab-gateway-deploy); the approved list is this gateway's own.
    - *Every admin role is a team role, in both forms.* Every value of
      `OPENWEBUI_OIDC_ADMIN_ROLES` is listed in `SPLUNK_GATEWAY_APPROVED_ROLES`
      (`teamTools.splunk.approvedRoles`; comma-separated, exact names). An Open WebUI
      admin reaches a tool server and the Team model whatever is granted, so an admin
      role held outside the team would search Splunk through the team's token.
    - *First form: only team members sign in.* `TEAM_TOOLS_GROUP_ID` is empty, and
      every value of `OPENWEBUI_OIDC_ALLOWED_ROLES` is listed in
      `SPLUNK_GATEWAY_APPROVED_ROLES` as well. The tool server stays admin-only.
    - *Second form: other people sign in for Docs.* `TEAM_TOOLS_GROUP_ID`
      (`teamTools.groupId`) is set, so the only grant on the tool-server entry is that
      one group, never everyone; the sign-in roles may then be wider than the team and
      need not be listed. A site satisfies it with steps 6 and 9: the id is the team
      group's, and the Team model is granted to the same group only. This form is
      weaker: Open WebUI is then the only control in front of Splunk, and an admin can
      widen either grant. It is the pilot posture.

    A site lists a role in `SPLUNK_GATEWAY_APPROVED_ROLES` after the E1 premise review
    (ADR-0015's open site check 5) has confirmed that every holder is a team member who
    can search the same indexes with their own account. A role approved for the GitLab
    gateway (`GITLAB_GATEWAY_APPROVED_ROLES`) or for z/OS reads
    (`ZOS_READ_APPROVED_ROLES`) does not count: each approval rests on another premise.
    A site with both gateways writes its role names in both lists, because each list
    attests a different premise.

    Refused: bearer mode with an admin role that is not in
    `SPLUNK_GATEWAY_APPROVED_ROLES` (an empty list approves nothing), whether or not
    `TEAM_TOOLS_GROUP_ID` is set; and, with `TEAM_TOOLS_GROUP_ID` empty, a sign-in role
    that is not in the list. What the refusal cannot see stays a site record: that the
    listed roles are team roles, that the group id is the team group's and who is in
    it, and the Team model's own grant, which is set in Open WebUI (step 9) and not
    rendered. oidc mode and a gateway that is off are not subject to guard (b).

    *A site that already runs this gateway in bearer mode* must add
    `SPLUNK_GATEWAY_APPROVED_ROLES` to `airgap.env` before its next
    `airgap:validate` or `airgap:deploy`: every `OPENWEBUI_OIDC_ADMIN_ROLES` value,
    and every `OPENWEBUI_OIDC_ALLOWED_ROLES` value too when `TEAM_TOOLS_GROUP_ID` is
    empty. Until then both refuse before any cluster change, with a message that names
    the key; the running release is not touched. An admin role held outside the team
    cannot be approved: narrow `OPENWEBUI_OIDC_ADMIN_ROLES` to team roles, or run the
    gateway in oidc mode.
- `oidc`: the gateway verifies each user's own token
  ([caller verification](team-tools.md#caller-verification)). It needs these
  identity inputs: single-audience gateway tokens (ADR-0010 TD6) through RFC 8693
  token exchange (AD FS on-behalf-of would need a `TokenExchanger` addition first),
  the configuration's `auth` section and the IdP egress. The token-exchange client secret is optional: Secret key
  `token-exchange-client-secret`, read as `SPLUNK_GATEWAY_TOKEN_EXCHANGE_SECRET`.
  The IdP CA is not wired for the gateway: its JWKS and token-endpoint calls trust
  only the agent image's trust store (`OPENWEBUI_IDP_CA_FILE` reaches Open WebUI
  only). An IdP whose certificate an enterprise CA issued therefore cannot serve
  oidc mode yet.

**Site procedure.** Steps 1 to 3 need the Splunk owner and the platform team; this
is the site procedure for the service-account role.
1. **Splunk side (Splunk owner).**
   - Create a dedicated token user for the gateway.
   - Give it one role that holds exactly the team's indexes, for search only, with
     no write capabilities, plus the capability `mcp_tool_execute`.
   - Issue an encrypted MCP token for that user in the Splunk MCP Server app, with an
     expiry. Rotation: issue a new token, update `splunk-mcp-token` in the Secret
     (step 4) and restart the gateway (`oc rollout restart deploy/rag-splunk-gateway`).
     The token is read only at start, and a Secret change does not roll the pod.
   - Search quota: the role's `srchJobsQuota` (Splunk's default 3) covers every
     caller together, because every search runs as this one user. The gateway-wide
     cap `limits.max_concurrent_total` defaults to the same 3. To raise one, raise
     both together. The cap is per pod, and the chart runs one.
   - E1 premise: the Splunk owner confirms that every team-group member can search the
     same indexes with their own account. Record it at the site and re-check it when
     the team or the indexes change. If it fails, stop: per-user tokens need a new
     decision (ADR-0015, E1).
2. **CA bundle.** The PEM certificate(s) of the CA that issued the management port's
   certificate, as a file named by `SPLUNK_GATEWAY_CA_FILE`. The chart mounts it as
   `ca-bundle.crt`; verification is always on.
3. **Egress.** The management port's IPv4 CIDRs and port (8089 by default) go into
   `SPLUNK_EGRESS_CIDRS` and `SPLUNK_EGRESS_PORT`. LiteLLM's CIDRs and port go into
   `TEAM_MODEL_EGRESS_CIDRS` and `TEAM_MODEL_EGRESS_PORT`. In oidc mode, the IdP's
   go into `SPLUNK_GATEWAY_IDP_EGRESS_CIDRS` and `SPLUNK_GATEWAY_IDP_EGRESS_PORT`.
   NetworkPolicy matches the address and port after Service translation: when LiteLLM
   (or Splunk) is an in-cluster Service, list its pods' CIDRs and target port, not the
   ClusterIP and Service port.
4. **Secrets.** Create the Secret named by `SPLUNK_GATEWAY_SECRET` with
   `splunk-mcp-token` (step 1) and, in bearer mode, `bearer-secret` from
   `openssl rand -hex 32` (it must match `[A-Za-z0-9_-]{32,}`; it is placed inside a
   JSON string). To rotate the bearer secret, update it and restart both
   `deploy/rag-splunk-gateway` and `deploy/rag-openwebui`. The platform issues Open
   WebUI's own LiteLLM per-leg key (ADR-0010 go-live input 2); add it as
   `openwebui-llm-api-key` to the Secret named by `GATEWAY_API_KEY_SECRET`, also when
   `GATEWAY_API_KEY_SECRET_KEY` names a shared key: the Team model never uses that one.
   No value goes into `airgap.env`.
5. **Gateway configuration.** Start from
   [deploy/gateways/splunk-gateway.example.json](../deploy/gateways/splunk-gateway.example.json)
   and set every section ([backend keys](team-tools.md#splunk-gateway)):
   - `gateway`: `splunk`.
   - `auth`: oidc mode only (issuer, audience, JWKS URL, the team group); leave it out
     in bearer mode. `token_exchange`, when used, names
     `SPLUNK_GATEWAY_TOKEN_EXCHANGE_SECRET` in `client_secret_env`.
   - `limits`: a key set here wins over the gateway's defaults. The example's
     `rate_per_minute` 30 and `max_concurrent_per_user` 1 would apply to the whole
     instance in bearer mode; leave them out to keep the bearer defaults (3 in
     flight, 60 a minute), or set them deliberately. `max_concurrent_total` and
     `rate_per_minute_total` follow step 1.
   - `backend`: `base_url` (the management port); `ca_file` exactly
     `/etc/mainframe-rag/splunk-gateway/ca-bundle.crt`, where the chart mounts the CA
     (any other path is refused); `timeout_s` below `limits.tool_timeout_s`;
     `tool_name`, `query_argument`, `extra_arguments`, `result_source`,
     `result_path`, `search_prefix` and `attribution_comment` from the site probe
     (step 8); `allowed_indexes`; `allowed_macros`, `allow_unverified_macros` and
     `macro_source`; and the `templates`, each with `indexes`, `index_param` or
     `index_from_macro`.

   <a id="splunk-agent-site-template"></a>
   **A site template for tool research (optional).** With `splunk_search` listed for tool
   research, a template marked `"offer_to_agent": true` is offered to the agent beside the SMF
   templates, after a gateway and an agent restart; unmarked templates stay the Team model's
   only ([bounds](team-tools.md#splunk-agent-templates)). Mark only a template whose every result
   all tool-research users may read. A worked example, with invented index and field names
   (add `app_batch` and `app_online` to `allowed_indexes`):

   ```json
   {
     "name": "abends_by_feed",
     "description": "Abend counts of one job and one transaction, one row per feed.",
     "indexes": ["app_batch", "app_online"],
     "search": "(sourcetype=\"batch:end\" JOBNAME=\"{job}\") OR (sourcetype=\"online:abend\" TRANID=\"{tran}\") | eval feed=if(sourcetype=\"online:abend\", \"online\", \"batch\") | stats count AS abends BY feed",
     "params": {
       "job": {"type": "identifier", "description": "The batch job name."},
       "tran": {"type": "identifier", "description": "The transaction id."}
     },
     "max_window_s": 86400,
     "offer_to_agent": true,
     "lag_s": 600,
     "example": {"job": "PAYJOB1", "tran": "TX01", "earliest": "-4h", "latest": "now"}
   }
   ```

   The model then chooses `abends_by_feed` and gives `job`, `tran`, `earliest` and `latest`;
   the gateway composes the search. A marked template outside the bounds stops the gateway at
   start (exit 2, `config_error`); the agent's start-up line
   `tool_research_splunk_site_templates` counts the templates it offered and any it could not
   (a warning). The site probe's `splunk.agent_templates` check runs each example once.

   The file is site configuration: keep it at the site and never commit it to this
   repository. Set `SPLUNK_GATEWAY_CONFIG_FILE` to its path.
6. **Open WebUI group.** In Admin > Users > Groups, create the team group with the
   same name as the IdP group claim value, so that OAuth group sync fills it at each
   sign-in. Copy its id into `TEAM_TOOLS_GROUP_ID`: v0.13.4 matches grants by group
   id, never by name. Empty leaves the tool server admin-only, which bearer mode
   accepts only when every sign-in and admin role is in `SPLUNK_GATEWAY_APPROVED_ROLES`;
   with the group set, bearer mode still needs every admin role there (guard (b), caller
   mode above).
7. **Enable.** Set `SPLUNK_GATEWAY_ENABLED=true` and `SPLUNK_GATEWAY_AUTH_MODE=bearer`
   (B2, the pilot; unset means `oidc`) or `oidc`; in bearer mode also set
   `SPLUNK_GATEWAY_APPROVED_ROLES` (guard (b), caller mode above). Then run `sh scripts/tools/run-task.sh airgap:validate` and
   `sh scripts/tools/run-task.sh airgap:deploy`. The gateway serves only after its
   start-up backend check passes. Exit 2 (configuration) or 3 (backend refused) makes
   the pod restart (`CrashLoopBackOff`), and it never becomes Ready. Read the reason
   in the one log line `{"action": "splunk_gateway_start", "decision": ...}`
   (`oc logs deploy/rag-splunk-gateway`): exit 2 logs `config_error` with a detail
   that names keys and template positions, exit 3 a reason from the
   [start-up check](team-tools.md#splunk-gateway) table. `airgap:deploy` waits for the
   gateway last, after the docs Pipe and shared prompts are installed: a gateway that
   is not Ready within 330 s fails the deploy with a fixed message, the docs front end
   already deployed, and a later `airgap:deploy` after the fix (or with
   `SPLUNK_GATEWAY_ENABLED=false`) completes it.
8. **Site probe.** In a running pod:

   ```sh
   oc exec deploy/rag-splunk-gateway -- python3 -m mainframe_rag.gateways.splunk \
     --site-probe --receipt /tmp/splunk-probe.json
   ```

   When the pod crash-loops, run it in a debug copy instead. `--keep-labels=true`
   keeps the pod label, so the gateway NetworkPolicy admits its egress *(not yet run
   at a site)*:

   ```sh
   oc debug deploy/rag-splunk-gateway --keep-labels=true -- \
     python3 -m mainframe_rag.gateways.splunk --site-probe
   ```

   Each check prints `pass`, `fail` or `inconclusive` with a reason
   ([site probe](team-tools.md#splunk-gateway)). What to change:
   - `splunk.initialize` fail: the URL, CA, egress or token (`upstream_*`), or a
     server outside 2025-06-18 and 2025-03-26 (`protocol_unsupported`; needs a client
     change).
   - `splunk.startup_check` fail: `tool_missing` sets `tool_name`,
     `query_argument_missing` sets `query_argument`, and `extra_argument_missing` or
     `required_argument_unset` sets `extra_arguments`. The site-private line shows
     the tool's input schema.
   - `splunk.macros` fail: fix or drop the named macro, or adjust `macro_source`
     from the knowledge-object tool's schema on the site-private line.
     `inconclusive unverified` means the definitions were unreadable and
     `allow_unverified_macros` is set: the role is then the only bound on macros.
   - `splunk.result_shape` fail `rows_not_found`: set `result_source` and
     `result_path` from the result's key shape on the site-private line.
   - `splunk.comment` fail: the guardrail refused the TD5 comment; set
     `attribution_comment` to false (attribution is then only the decision log).
   - `splunk.search_prefix` fail `prefix_mismatch`: flip `search_prefix`.
     `inconclusive no_events` means the first allowed index had no event in 24 hours;
     re-run when it has one.
   - `splunk.composed_search` fail: a composed tool search does not run or its rows
     are not found; fix the items above first.

   Exit codes: 0 when no check failed (an `inconclusive` check still exits 0, so read
   every line), 1 when one failed, 2 on a configuration error, 3 on an unexpected
   error. The last line, `site_private_detail`, can carry site names in schema text:
   it stays at the site. Repeat steps 5, 7 and 8 until the probe passes.
9. **Team model (admin UI).** Open WebUI cannot create a model from the environment
   or a file, so an admin does this once. In Admin > Settings > Models, edit the
   connection model `team.<LLM_MODEL_REASONING>` itself, which stores an override row
   (with the GitLab gateway on as well the model is `team-splunk.<LLM_MODEL_REASONING>`:
   [both gateways on](#team-models-both-gateways)):
   - name, for example "Team – Splunk", and a description;
   - tools: Splunk (`server:mcp:splunk`) and no other tool server, because each tool
     set has its own Team model (ADR-0010 TD1, ADR-0011 D4);
   - Advanced Params, Function Calling: Native (TD8);
   - Features: Builtin Tools off (stored as `capabilities.builtin_tools: false`; the
     labels are those of v0.13.4's English interface, a source reading);
   - access: the team group only.

   Do not build a separate custom model on top of it: that would need a read grant
   on the base model, which lets team users chat with the bare model id.

   <a id="team-model-builtin-tools"></a>
   Builtin Tools off removes Open WebUI's own tools from a Team model's browser turns.
   With the switch on, which is Open WebUI's default, v0.13.4 adds its own tools to every
   browser turn of a native-mode model (`utils/tools.py`, `get_builtin_tools`; a
   source reading, and no lane runs a browser turn). With this chart's settings they
   are: `search_chats` and `view_chat`, which read the titles, questions and answers
   of the user's other chats, the other Team model's included (not the raw tool
   output); `search_users` (names and e-mail addresses of this instance's users); the
   knowledge-base readers; the clock tools; `ask_user`; the task tools, which write the
   chat's own row; the calendar tools, which create, change and delete the user's Open
   WebUI calendar events (the chart does not turn the calendar off); and, for an admin,
   skill and automation tools. Turned off, the gateway's tools are unaffected (they come
   from the chat's tool ids, not from this switch), and a Team model no longer knows the
   current time unless the user gives it; Splunk time ranges are relative to now, so the
   templates do not need it. A file attached to a Team chat no longer reaches the model
   (read for files that are not images; only an admin can attach one: upload is off for
   users). It is an admin step because no environment setting does it
   for Team models only: `DEFAULT_MODEL_METADATA` applies to every model, the Docs
   entries included, and a stored row's own value wins over it.

   Native function calling is the model's default, not a lock (accepted by the
   maintainer, 2026-11-25): in v0.13.4 a request's `params.function_calling` wins over
   the model's (`main.py`), and the chat's own advanced parameters can send it (the
   exact menu is a site check). With `legacy` Open WebUI selects tools by prompt
   instead: one more
   completion to the Team model for each message (the task model falls back to the
   chat model, `TASK_MODEL_EXTERNAL` being empty), which carries the tool
   descriptions and the conversation, and a tool call parsed from text. What Splunk
   runs stays bounded by the gateway (templates only, checked parameters, caps), and
   the extra call goes to the same model through the same key; the cost is that
   call and TD8's "no task calls" holding only for chats that keep the default. The
   allow-list proxy cannot see request bodies, so nothing refuses it.

   **Verify who sees the tool** (ADR-0010 T4). Use two accounts that are not
   admins (an admin sees every model and tool server): one in the team group, one
   outside it. Signed in as each, open `https://<OPENWEBUI_HOST>/api/models` and
   `https://<OPENWEBUI_HOST>/api/v1/tools/` in the same browser (the session cookie
   authenticates; the proxy admits both paths), and the chat's model menu:
   - team user: `team.<LLM_MODEL_REASONING>` is listed, its `info.meta.toolIds` is
     `["server:mcp:splunk"]`, and `/api/v1/tools/` lists `server:mcp:splunk`. In a
     chat with the Team model, one template question gives a tool call with rows
     (whether the chat preselects the tool is a site check; otherwise enable it in
     the chat's tool menu);
   - non-team user: neither the Team model nor `server:mcp:splunk` is listed;
   - both: every Docs model entry has no `toolIds`; for the non-team user a Docs
     chat's tool menu is empty. A team user can still pick the Splunk tool in a Docs
     chat's tool menu (v0.13.4 lists tools by grant, not by model, and does not refuse
     a tool for the Pipe): what that chat does is a site check.

   Any other result means a grant is wrong: fix the group id (step 6) or the
   model's access, and check again. Then, signed in as an admin, whose `/api/models`
   lists every model, check that the Team model's `info.meta.capabilities.builtin_tools`
   is `false`. The Kind `openwebui` lane runs the same checks
   with this step done through the admin API ([team tools](openwebui-dev.md#team-tools-lane)).
   The lane's checks never run at a site: there, these listings are the check.
   Guard (b) in bearer mode (caller mode above): validate, deploy and the chart have
   already refused an admin role that is not approved, and a configuration with
   neither form. With `TEAM_TOOLS_GROUP_ID` set, this step completes the second form:
   grant the Team model to that group only, never to everyone, and check the
   tool-server entry as above. With the group empty, only approved team roles sign
   in. Record which form holds.
10. **Rollback.** Set `SPLUNK_GATEWAY_ENABLED=false` and re-run `airgap:deploy`. Helm
    removes the gateway objects, and Open WebUI loses the connection and the tool
    server. The Team model row stays in the database but cannot answer (no
    connection); delete it in the admin UI if wanted. The Docs models are unaffected.
    With the GitLab gateway still on, the model ids change as well
    ([both gateways on](#team-models-both-gateways)).
11. **Go-live checklist.** Before team members use it:
    - ADR-0010 go-live inputs 1 (identity, oidc mode only), 2 (Open WebUI's LiteLLM
      key and tool-call parsing), 3 as amended by ADR-0015 (steps 1 to 5 and 8), 5
      (quota and CIDRs, [sizing](#3-render-pipeline)) and 6 (below);
    - ADR-0015's open site checks 1 to 8, with the probe receipt;
    - TD8 acceptance: the task settings read back off, the Team model reads back
      `function_calling: native`, and `/api/v1/tasks/...` gets the proxy's 403;
    - the security or data owner's confirmation that ADR-0007 S3 covers tool output
      in chats (go-live item 6).

<a id="gitlab-gateway-deploy"></a>
## Team tools: GitLab gateway (ADR-0014)

The [GitLab gateway](team-tools.md#gitlab-gateway) reads the site GitLab's REST v4 API
with one read-only team token ([ADR-0014](adr/0014-gitlab-team-token-gateway.md) E4). It is
offered the way the [Splunk gateway](#splunk-gateway-deploy) is: by default through its own
Team model on Open WebUI, and no Docs model has a tool attached
([a default, not a lock](#team-models-both-gateways)). It is **off by default**:
`GITLAB_GATEWAY_ENABLED` in `airgap.env` (strict boolean, `teamTools.gitlab.enabled`).
With it off, none of the objects or settings below render, and every other object is
byte-identical to a render without them. Either gateway can be on alone, or both.

**What `GITLAB_GATEWAY_ENABLED=true` renders.** The Splunk gateway's objects and rules,
for this gateway:
- `ConfigMap/rag-gitlab-gateway` with `config.json` (step 5) and `ca-bundle.crt`
  (step 2), mounted read-only at `/etc/mainframe-rag/gitlab-gateway`. A change to either
  rolls the pod.
- `Deployment/rag-gitlab-gateway`: `python3 -m mainframe_rag.gateways.gitlab` on the agent
  image, port 8080, `/healthz` probes, `restricted-v2` hardening, one replica with
  `Recreate` (its per-caller limits live in process memory). Environment:
  `GATEWAY_CONFIG_FILE`, `GITLAB_AUTH_MODE`, `GITLAB_TOKEN` (Secret key `gitlab-token`),
  and `GITLAB_GATEWAY_BEARER_SECRET` (`bearer-secret`, bearer mode) or the optional
  `GITLAB_GATEWAY_TOKEN_EXCHANGE_SECRET` (`token-exchange-client-secret`, oidc mode).
- `Service/rag-gitlab-gateway`: ClusterIP on 8080. No Route.
- `NetworkPolicy/rag-gitlab-gateway`, rendered whatever `AGENT_NETWORK_POLICY` says.
  Ingress only from the Open WebUI pods on 8080 (ADR-0014 D4 guard (a)). Egress only to
  cluster DNS, `GITLAB_GATEWAY_EGRESS_CIDRS` on `GITLAB_GATEWAY_EGRESS_PORT` (default 443)
  and, in oidc mode, `GITLAB_GATEWAY_IDP_EGRESS_CIDRS` on `GITLAB_GATEWAY_IDP_EGRESS_PORT`
  (default 443). No Vault egress (ADR-0014 D5).
- Open WebUI side: the LiteLLM connection, model id `team.<LLM_MODEL_REASONING>`, key and
  settings that the Splunk gateway has alone ([above](#splunk-gateway-deploy)), and this
  gateway's `TOOL_SERVER_CONNECTIONS` entry,
  `http://rag-gitlab-gateway:8080/mcp`, id `gitlab` (tool id `server:mcp:gitlab`). In bearer
  mode its key is `$(MFR_GITLAB_GATEWAY_KEY)`, filled from the Secret by the kubelet; in
  oidc mode it is `system_oauth`. `NetworkPolicy/rag-openwebui` adds egress to the gateway
  pods on 8080.

<a id="team-models-both-gateways"></a>
**Both gateways on: one Team model per tool set.** Each tool set has its own Team model
(ADR-0010 TD1), and step 9 attaches one tool server to each. ADR-0011 D4 gives the reason
for separate models: tool output is untrusted. A new chat with a Team model then starts
with that model's tools only, which is a default and not a lock (below).
- *What renders.* Open WebUI lists two tool servers, Splunk first, and one connection
  entry per gateway instead of the single one. Both entries go to the same LiteLLM
  endpoint (`OPENAI_API_BASE_URLS` names it twice) with the same own key
  `openwebui-llm-api-key`, each limited to `LLM_MODEL_REASONING`. v0.13.4 pairs keys with
  URLs by position and gives a missing key the empty string, so the one Secret key is
  repeated through the dependent variable `MFR_TEAM_MODEL_KEY`; a key that held `;`
  would be split and LiteLLM would refuse it. The model ids are
  `team-splunk.<LLM_MODEL_REASONING>` (the Splunk Team model) and
  `team-gitlab.<LLM_MODEL_REASONING>` (the GitLab Team model);
  `team.<LLM_MODEL_REASONING>` exists only while exactly one gateway is on. Each
  gateway's objects are those it renders alone. *(The two entries are a source reading of
  v0.13.4, `routers/openai.py`, pinned by the chart's tests; not yet exercised live.)*
- *Grants.* Both tool-server entries carry the same grant, `TEAM_TOOLS_GROUP_ID`, and
  step 9 grants each Team model to that same group only, so the two models have the same
  users, and each of them holds both grants. ADR-0015 E1 (Splunk) and ADR-0014 E4
  (GitLab) must therefore hold for the same group: every member of it can read the Splunk indexes and the allowlisted GitLab
  projects with their own accounts. In bearer mode each gateway's guard (b) is its own
  (the caller mode of each section).
- *A default, not a lock (accepted by the maintainer, 2026-12-08).*
  Two Team models separate the tool sets by default: a new chat with one Team model starts
  with that model's tools only. The server enforces only the grant on each tool server, and
  every team user holds both grants, so a team user can bring the two sets together. They
  meet in one chat in at least four ways: the chat's tool menu (ticking the other tool server); both
  Team models selected for one chat; a prefilled link that pre-ticks tool servers and fills
  the prompt (the user still sends it); and changing the model, or `@`-mentioning the other
  one, in a chat whose history holds the other tool's output (the tools are swapped, the
  stored output is replayed to the new model). Nothing refuses these, and text injected
  through one tool's output can then steer the other tool set, within what its gateway
  allows. This is accepted because both tool sets are read-only, bounded by their gateways,
  and return only what that user may already read (ADR-0015 E1 and ADR-0014 E4, which the
  site attests for the team group). A lock is to be revisited before any tool that writes.
- *Why nothing refuses them.* In v0.13.4 the browser chooses a chat's tool ids, the server
  takes them from the request and checks each tool server's grant, and tools are listed by
  grant, not by model (`Chat.svelte`, `utils/middleware.py`; a source reading). The chart
  does not set `USER_PERMISSIONS_CHAT_MULTIPLE_MODELS` (on by default), and the allow-list
  proxy does not inspect request bodies. With Builtin Tools off
  ([step 9](#team-model-builtin-tools)) a Team model does not, by default, read the user's
  other chats itself. Tell team members to keep each tool set in its own chat, with one Team model;
  that is advice, and nothing enforces it.
- *Going from one gateway to two, or back.* The model ids change at that deploy, so
  repeat step 9 for the new ids. With both gateways on, `airgap:deploy` prints one fixed
  line that names the two ids and this section; it prints at every such deploy, because
  deploy does not see model rows. A row stored under an id that is no longer a connection
  model stays in the database and v0.13.4 does not list it (`utils/models.py` applies an
  override row only to a connection model of the same id); it is applied again, tools and
  grant as stored, when that id returns, so check it then. A chat stored under an old id
  no longer finds its model: it opens on the user's default model (the pinned default is
  a Docs entry) and keeps its stored tool output, which is replayed to whichever Team
  model the user picks next (the fourth way above). A chat on the earlier single Team
  model with both tool servers holds both tools' output. Tell team members to start new
  chats.

**Refused combinations.** As for Splunk, both layers refuse before any cluster change with
fixed messages that name keys, never values:
- `airgap.env` layer (`validate.sh`, `map_values.py`): `GITLAB_GATEWAY_ENABLED=true`
  without `OPENWEBUI_ENABLED=true`, `LLM_BASE_URL` (or `GATEWAY_BASE_URL`),
  `LLM_MODEL_REASONING`, `GATEWAY_API_KEY_SECRET`, `GITLAB_GATEWAY_SECRET`,
  `GITLAB_GATEWAY_CONFIG_FILE`, `GITLAB_GATEWAY_CA_FILE`, `GITLAB_GATEWAY_EGRESS_CIDRS` or
  `TEAM_MODEL_EGRESS_CIDRS`, or in oidc mode without `GITLAB_GATEWAY_IDP_EGRESS_CIDRS`; an
  auth mode other than `oidc` or `bearer`; a CA file holding anything but PEM
  certificates; a configuration file that is not one JSON object, whose `gateway` is not
  `gitlab`, whose `backend.ca_file` is not `/etc/mainframe-rag/gitlab-gateway/ca-bundle.crt`
  (the gateway alone would fall back to the system trust store; the chart always mounts the
  site CA), whose `backend.max_job_log_read_s` is not in (0, 120] and below
  `limits.tool_timeout_s` (defaults 20 and 30: the gateway's own start-up rule), that has
  no `auth` section in oidc mode, or whose `token_exchange.client_secret_env` is not
  `GITLAB_GATEWAY_TOKEN_EXCHANGE_SECRET`. Before any mutation `deploy.sh` requires the
  Secret keys `gitlab-token` (and `bearer-secret` in bearer mode, matching
  `[A-Za-z0-9_-]{32,}`, never printed; `E_GITLAB_GATEWAY_BEARER_SECRET`), and
  `openwebui-llm-api-key` in `GATEWAY_API_KEY_SECRET` (`E_TEAM_MODEL_KEY`).
- Chart layer (direct `helm template/upgrade`): the same checks on `teamTools.gitlab.*` and
  the shared Team model values, except the job-log rule; an empty or null port is refused.
- Both layers, bearer mode only: a configuration that does not meet ADR-0014 D4 guard (b)
  as enforced here (caller mode, below): an admin role that is not approved, or neither
  form established. `airgap:validate`, `airgap:config check`,
  `map_values.py` and so `airgap:deploy` refuse it before any cluster change
  (`model_config.team_tools_config`); the chart repeats the refusal for a direct `helm`
  render (`mainframe-rag.gitlabGatewayEnabled`). The message names the keys, never a
  role or the group id.

**Caller mode (`GITLAB_GATEWAY_AUTH_MODE`, default `oidc`).** The modes are Splunk's.
`bearer` is ADR-0014 exception B1, the pilot posture: the gateway sees one caller,
`service:openwebui`, and its default limits become 4 calls in flight and 120 a minute for
the whole instance. `oidc` needs the same identity inputs as Splunk's oidc mode, with the
configuration's `auth` audience naming this gateway. In bearer mode the gateway knows no
user, so ADR-0014 D4's two guards decide who reaches the team token, and this gateway's
validate, deploy and render enforce both:
- Guard (a) is the NetworkPolicy above, rendered whenever the gateway is.
- Guard (b): bearer mode is refused unless every admin role is an approved team role and
  one of the guard's two forms holds.
  - *Every admin role is a team role, in both forms.* Every value of
    `OPENWEBUI_OIDC_ADMIN_ROLES` is listed in `GITLAB_GATEWAY_APPROVED_ROLES`
    (`teamTools.gitlab.approvedRoles`; comma-separated, exact names). An Open WebUI admin
    reaches a tool server and the Team model whatever is granted: an entry with no grant
    is admin-only, and a grant to the team group adds the group without removing admins.
    An admin role held outside the team would therefore read GitLab through the team
    token. Under the second form this is stricter than ADR-0014 D4's own words
    (maintainer, 2026-12-07).
  - *First form: only team members sign in.* `TEAM_TOOLS_GROUP_ID` is empty, and every
    value of `OPENWEBUI_OIDC_ALLOWED_ROLES` is listed in `GITLAB_GATEWAY_APPROVED_ROLES`
    as well. The tool servers stay admin-only.
  - *Second form: other people sign in for Docs.* `TEAM_TOOLS_GROUP_ID`
    (`teamTools.groupId`) is set, so the only grant on each tool-server entry is that one
    group, never everyone; the sign-in roles may then be wider than the team and need not
    be listed. A site satisfies it with steps 6 and 9: the id is the team group's, and
    the Team model is granted to the same group only. This form is weaker: Open WebUI is
    then the only control in front of GitLab, and an admin can widen either grant. It is
    the pilot posture.

  A site lists a role in `GITLAB_GATEWAY_APPROVED_ROLES` after the E4 premise review
  (step 1) has confirmed that every holder is a team member. A role approved for z/OS
  reads (`ZOS_READ_APPROVED_ROLES`) or for the Splunk gateway
  (`SPLUNK_GATEWAY_APPROVED_ROLES`) does not count: each approval rests on another
  premise.

  Refused: bearer mode with an admin role that is not in `GITLAB_GATEWAY_APPROVED_ROLES`
  (an empty list approves nothing), whether or not `TEAM_TOOLS_GROUP_ID` is set; and,
  with `TEAM_TOOLS_GROUP_ID` empty, a sign-in role that is not in the list. What the
  refusal cannot see stays a site record: that the listed roles are team roles (every
  holder a team member), that the group id is the team group's and who is in it, and the
  Team model's own grant, which is set in Open WebUI (step 9) and not rendered. oidc mode
  and a gateway that is off are not subject to guard (b).

**Site procedure.** Step 1 needs the GitLab group owner, steps 2 and 3 the platform team.
1. **GitLab side (group owner).**
   - Create a group access token on the team's group: role Reporter, scope `read_api`
     only, with an expiry. The gateway refuses to start with any scope outside
     `read_api` and `read_repository`, without `read_api`, or with an inactive or revoked
     token (exit 3, [team token](team-tools.md#gitlab-gateway)).
   - Rotation: issue a new token, update `gitlab-token` in the Secret (step 4) and run
     `oc rollout restart deploy/rag-gitlab-gateway`. The token is read and its scopes
     checked only at start.
   - E4 premise: every team-group member can read every allowlisted project (step 5)
     with their own GitLab account. Record it at the site and re-check it when the team
     or the allowlists change. If it fails, stop: per-user tokens need a new decision
     (ADR-0014 D1).
2. **CA bundle.** The PEM certificate(s) of the CA that issued GitLab's HTTPS certificate,
   as a file named by `GITLAB_GATEWAY_CA_FILE`. The chart mounts it as `ca-bundle.crt`.
3. **Egress.** GitLab's IPv4 CIDRs and HTTPS port go into `GITLAB_GATEWAY_EGRESS_CIDRS` and
   `GITLAB_GATEWAY_EGRESS_PORT`; in oidc mode the IdP's into
   `GITLAB_GATEWAY_IDP_EGRESS_CIDRS` and `GITLAB_GATEWAY_IDP_EGRESS_PORT`. The team model's
   `TEAM_MODEL_EGRESS_*` are shared with Splunk. Policies match the address after Service
   translation, as in Splunk's step 3.
4. **Secrets.** Create the Secret named by `GITLAB_GATEWAY_SECRET` with `gitlab-token`
   (step 1) and, in bearer mode, `bearer-secret` from `openssl rand -hex 32`. To rotate
   the bearer secret, update it and restart both `deploy/rag-gitlab-gateway` and
   `deploy/rag-openwebui`. Open WebUI's own LiteLLM key `openwebui-llm-api-key` goes into
   the Secret named by `GATEWAY_API_KEY_SECRET`, as in Splunk's step 4. No value goes into
   `airgap.env`.
5. **Gateway configuration.** Start from
   [deploy/gateways/gitlab-gateway.example.json](../deploy/gateways/gitlab-gateway.example.json)
   ([backend keys](team-tools.md#gitlab-gateway)):
   - `gateway`: `gitlab`.
   - `auth`: oidc mode only; leave it out in bearer mode.
   - `limits`: leave out `rate_per_minute` and `max_concurrent_per_user` to keep the
     bearer defaults, or set them deliberately; `tool_timeout_s` must stay above
     `backend.max_job_log_read_s`.
   - `backend`: `base_url` (GitLab's https origin), `ca_file` exactly
     `/etc/mainframe-rag/gitlab-gateway/ca-bundle.crt`, and `allowed_groups` and
     `allowed_projects` cut so that the E4 premise holds (step 1). GitLab holds the
     team's tooling, configuration and CI repositories; source code stays on z/OS.

   Keep the file at the site, never in this repository, and set
   `GITLAB_GATEWAY_CONFIG_FILE` to its path.
6. **Open WebUI group.** The team group of Splunk's step 6; `TEAM_TOOLS_GROUP_ID` is
   shared by both gateways. Empty leaves the tool servers admin-only, which bearer mode
   accepts only when every sign-in and admin role is in `GITLAB_GATEWAY_APPROVED_ROLES`;
   with the group set, bearer mode still needs every admin role there (guard (b), caller
   mode above).
7. **Enable.** Set `GITLAB_GATEWAY_ENABLED=true` and `GITLAB_GATEWAY_AUTH_MODE=bearer`
   (B1, the pilot; unset means `oidc`) or `oidc`, then run
   `sh scripts/tools/run-task.sh airgap:validate` and
   `sh scripts/tools/run-task.sh airgap:deploy`. The gateway serves only after its
   start-up token check passes; exit 2 (configuration) or 3 (token refused) restarts the
   pod, and it never becomes Ready. Read the reason in the one log line
   `{"action": "gitlab_gateway_start", "decision": ...}`
   (`oc logs deploy/rag-gitlab-gateway`). `airgap:deploy` waits for it after the docs
   Pipe, prompts and the Splunk gateway: not Ready within 330 s fails the deploy with a
   fixed message, the docs front end already deployed.
8. **Site probe.** In the running pod, with the gateway's own configuration and token:

   ```sh
   oc exec deploy/rag-gitlab-gateway -- python3 -m mainframe_rag.gateways.gitlab \
     --site-probe --job <allowlisted project>:<job id with a long log> \
     --issue <allowlisted project>:<iid with label or state changes> \
     --receipt /tmp/gitlab-probe.json
   ```

   When the pod crash-loops, run it in a debug copy that keeps the pod label, so the
   gateway NetworkPolicy admits its egress *(not yet run at a site)*:
   `oc debug deploy/rag-gitlab-gateway --keep-labels=true -- python3 -m
   mainframe_rag.gateways.gitlab --site-probe`. The receipt holds one line per check with
   counts and fixed reasons, never paths, ids, text or the token. What to change
   ([ADR-0014 open site checks](adr/0014-gitlab-team-token-gateway.md#open-site-checks-before-go-live)):
   - `gitlab.token_scopes` fail: issue the token again with `read_api` only (step 1).
   - `gitlab.version` `inconclusive`: a GitLab major other than 17; a human decides.
   - `gitlab.job_trace_stream` fail: raise `max_job_log_read_bytes` or
     `max_job_log_read_s` (below `limits.tool_timeout_s`), or check the egress.
   - `gitlab.issue_notes_filter` `filter_refused`: the site GitLab refuses the notes
     filter, and `list_issue_notes` without `include_system` fails there until the gateway
     stops sending it (a code change; ADR-0014 site check 5). Record it.

   Exit codes: 0 when no check failed (read every `inconclusive` line), 1 when one failed,
   2 on a configuration or target error, 3 on an unexpected error. Repeat steps 5, 7
   and 8 until the probe passes.
9. **Team model (admin UI).** One Team model per tool set
   ([both gateways on](#team-models-both-gateways)); never attach both tool servers to
   one model.
   - *This gateway alone.* Edit the connection model `team.<LLM_MODEL_REASONING>` as in
     Splunk's step 9, with the name "Team – GitLab" and the tool GitLab
     (`server:mcp:gitlab`) and no other tool server.
   - *Both gateways on.* Do Splunk's step 9 once for each connection model:
     `team-splunk.<LLM_MODEL_REASONING>` is "Team – Splunk" with the tool Splunk
     (`server:mcp:splunk`) only, and `team-gitlab.<LLM_MODEL_REASONING>` is
     "Team – GitLab" with the tool GitLab (`server:mcp:gitlab`) only. Each has native
     function calling, Builtin Tools off and access for the team group only.

   Verify who sees the tools as in Splunk's step 9. The team user lists each Team model,
   and its `info.meta.toolIds` is exactly that model's one tool server
   (`["server:mcp:splunk"]` or `["server:mcp:gitlab"]`). The non-team user lists no
   Team model and no tool server. Signed in as an admin, whose `/api/models` lists every
   model, check that no entry lists both tool servers and that each Team model's
   `info.meta.capabilities.builtin_tools` is `false`. At a site this look is the whole
   check, and nothing refuses an admin who attaches both tool servers to one model. The
   Kind `openwebui` lane's `team-model-one-tool-set` and `team-model-builtin-tools-off`
   checks run in the lane only, on the lane's own one-gateway row: they fail a listing in
   which any model carries more than one tool server, or a Team model has Builtin Tools on
   ([team tools](openwebui-dev.md#team-tools-lane)).
   ADR-0014 D4 guard (b) in bearer mode (caller mode above): validate, deploy and the
   chart have already refused an admin role that is not approved, and a configuration
   with neither form. With `TEAM_TOOLS_GROUP_ID` set, this step completes the second
   form: grant each Team model to that group only, never to everyone, and check both
   tool-server entries as above. With the group empty, only approved team roles sign in.
   Record which form holds.
10. **Rollback.** Set `GITLAB_GATEWAY_ENABLED=false` and re-run `airgap:deploy`. Helm
    removes the four gateway objects and Open WebUI loses the GitLab tool server; the
    Splunk gateway's objects, when on, and the Docs models are unaffected. With Splunk
    still on, its Team model id returns to `team.<LLM_MODEL_REASONING>`: do Splunk's step 9
    for that id ([both gateways on](#team-models-both-gateways)). With Splunk off too, Open
    WebUI also loses the LiteLLM connection, as in Splunk's step 10.
11. **Go-live checklist.** ADR-0014's open site checks 1 to 5 with the probe receipt;
    the E4 premise record (step 1); guard (b)'s form (step 9); and the Splunk procedure's
    TD8 acceptance and go-live item 6, which apply to each Team model.

<a id="configuration-contract"></a>
<a id="zos-read-deploy"></a>
## Read-only z/OS dataset reads: the FTP bridge (ADR-0012)

The read-only FTP bridge serves the Docs-path z/OS reads that
[ADR-0012](adr/0012-zos-dataset-read-pilot.md) approves for the pilot. The
agent plans those reads and the Docs models stay tool-free
([agent: source observations](agent.md#source-observations)). It is **off by
default**: `ZOS_READ_ENABLED` in `airgap.env` (strict boolean,
`zosRead.enabled`). With it off, none of the objects or settings below
render, and every other object is byte-identical to a render without them.
One owner validates the keys and refusals for `validate.sh`, `airgap:config
check` and `map_values.py`: `model_config.zos_read_config`. The chart
repeats the refusals for a direct `helm` render in
`mainframe-rag.zosReadEnabled` (`_helpers.tpl`).

**What `ZOS_READ_ENABLED=true` renders** (`templates/zos-bridge.yaml`).
- `Deployment/rag-mcp-ftp` (label `app: rag-mcp-ftp`, container `bridge`). It runs
  `python3 -m mainframe_rag.mcp --transport http --host 0.0.0.0 --port 8081`
  on the **agent image**, so it adds no image and no pin, and `deploy.sh` checks
  that its pod runs the verified agent digest (role `zos_bridge`). It has
  `/healthz` probes and is hardened like the agent (`restricted-v2`, read-only
  root, no service-account token, `/tmp` emptyDir). Replicas are fixed at 1
  with `Recreate`, because the logon-failure breaker (D9) is per process and
  the site's security product permits the ID from the bridge's source address
  ([below](#zos-source-address)). Environment: `MCP_FTP_HOST`,
  `MCP_FTP_PORT`, `MCP_FTP_TRANSPORT_MODE`, `MCP_FTP_PLAIN_ACCEPTED` (plain
  only) or `MCP_FTP_CA_FILE` (ftps only), `MCP_FTP_ENCODING`,
  `MCP_DATASET_ALLOWLIST`, `MCP_LIBRARY_ALLOWLIST` (only when
  `ZOS_READ_LIBRARY_ALLOWLIST` is set), `MCP_ENABLED_TOOLS`, the optional JES prefix
  lists and `MCP_NODE_IP` (the node's address, from the downward API's
  `status.hostIP`, which the probes print). With `ZOS_BRIDGE_NODES` set
  (`zosRead.nodeNames`) the pod also gets a required node affinity on
  `kubernetes.io/hostname` for exactly those names; empty (the default), no
  affinity renders and the scheduler places the pod as before. The credentials are Secret references only: `MCP_FTP_USER` and
  `MCP_FTP_PASSWORD` (keys `ftp-user` and `ftp-password`, the dedicated
  READ-only ID, Secret `ZOS_READ_SECRET`) and `MCP_BRIDGE_AUTH_TOKEN` (key
  `bridge-token` of its own Secret, `ZOS_BRIDGE_TOKEN_SECRET`). The chart
  never renders `--mock` or `MCP_MOCK_DIR`.
- `ConfigMap/rag-mcp-ftp` (ftps only): the site CA (`ZOS_FTP_CA_FILE`'s
  content), mounted read-only at `/etc/mainframe-rag/mcp-ftp`. A change rolls the pod.
- `Service/rag-mcp-ftp`: ClusterIP on 8081. There is no Route.
- `NetworkPolicy/rag-mcp-ftp`, rendered whenever the bridge is. Ingress comes
  only from agent pods (`app: rag-agent`) on 8081, and callers also present the
  bearer (D4). Egress goes only to cluster DNS and `ZOS_FTP_HOST_IP`/32 on
  `ZOS_FTP_PORT` (default 21) and `ZOS_FTP_PASSIVE_PORTS`. It needs an
  enforcing CNI.
- Open WebUI (when on) gets `RAG_ZOS_AUDIT_TAG=true` and `RAG_ZOS_AUDIT_KEY`
  from `ZOS_READ_AUDIT_SECRET` / `ZOS_READ_AUDIT_SECRET_KEY` (default `audit-key`)
  by Secret reference. This holds exactly when the agent's reads are on, dry
  run included. The docs Pipe then adds a keyed, non-authorizing audit tag of
  the Open WebUI user id to every agent call (ADR-0012 D3(d); the Pipe side is
  `files/openwebui/docs_pipe.py`). The key is
  printable ASCII only, hex or base64 of at least 32 random bytes (site
  procedure, step 2). The Pipe refuses a shorter key and then answers nothing;
  so do raw binary bytes. `RAG_ZOS_AUDIT_TAG` is always the exact string `true`;
  no value or setting renders it otherwise.
  **Reads need a release whose docs Pipe carries the audit tag.** With
  Open WebUI on, the chart refuses reads unless the Pipe it ships
  (`files/openwebui/docs_pipe.py`) contains the string literal
  `"RAG_ZOS_AUDIT_TAG"` that the audit tag code defines; without that code the Pipe would
  ignore both variables and the reads would be unattributed.
- The Pipe secret, in a Secret of its own (`ZOS_READ_PIPE_SECRET`,
  `zosRead.pipeSecret.secretName`, data key `pipe-secret`): Open WebUI (when
  on) gets it as `RAG_ZOS_PIPE_SECRET` and the agent as
  `ZOWE_MCP_PIPE_SECRET`, both by Secret reference to the same key. The Pipe
  sends it on each agent call; the agent plans a read (live or dry run) only
  for a request that carries it, and any other request is answered exactly
  as with reads off. The value is at least 32 characters, each
  `A-Z a-z 0-9 _ -`, like the bridge bearer. Its readers are the two pods, the
  readers of the Secret and Open WebUI admins (Functions run code).
- The agent gets `ZOWE_MCP_ENABLED=true`,
  `ZOWE_MCP_BASE_URL=http://rag-mcp-ftp:8081`, `ZOWE_MCP_AUTH_TOKEN` (the same
  `bridge-token` reference, from `ZOS_BRIDGE_TOKEN_SECRET`), `ZOWE_MCP_PIPE_SECRET`
  (above) and `ZOWE_MCP_DRY_RUN` (`ZOS_READ_DRY_RUN`). It
  never references the Secret that holds the z/OS ID.
- The chart does **not** render the `EgressIP` (`k8s.ovn.org/v1`, cluster
  scoped). Cluster-admin creates exactly one, with its `podSelector` scoped to
  `app: rag-mcp-ftp`, and the site binds the ID to that address in its
  security product (D4, D8(b); RACF example: a terminal alias). The label is
  part of that site contract.

<a id="zos-source-address"></a>
**The source address the z/OS side sees: two topologies.** The site's security
product (RACF, ACF2 or Top Secret) permits the read-only ID's logon from the
bridge's source address, and the site firewall admits that address to the LPAR.
Topology A is ADR-0012 D4 as accepted. Topology B is
[ADR-0012's amendment (proposed 2026-12-11)](adr/0012-zos-dataset-read-pilot.md#amendment-proposed-2026-12-11-worker-node-addresses-as-a-second-source-address-topology):
it is not in effect until the maintainer accepts it.

| | A: dedicated egress address (recommended) | B: worker-node addresses |
|---|---|---|
| Source address | The one `EgressIP` scoped to `app: rag-mcp-ftp` | Normally the address of the node the pod runs on (OVN-Kubernetes translates pod traffic to it); on a node with several interfaces it may differ from `status.hostIP`, so the site confirms it at the first logon |
| Platform prerequisite | Cluster-admin creates the `EgressIP` | None |
| What the site permits | That one address | The address of every worker the bridge may run on: every schedulable worker, or only the nodes in `ZOS_BRIDGE_NODES` |
| Where a captured password can be used from | Only the bridge's one address | Any workload, in any namespace, on a permitted worker node |
| What reaches the z/OS FTP ports (TCP 21, `PASSIVEPORTRANGE`) | Only the bridge | Every workload on a permitted node, for a logon with any user ID; the chart's NetworkPolicy limits only this release's pods |
| A node added later | Not admitted: it has another address | Admitted without any record in this repository when its address falls in a permitted range; the acceptance names the range and who reviews additions |
| Transport | Plain FTP sends the password and the read text in clear text in both topologies. Plain transport is its own recorded acceptance (`ZOS_FTP_PLAIN_ACCEPTED`, D5), independent of the topology; verified FTPS (`ZOS_FTP_TRANSPORT_MODE=ftps`, pinned, no fallback) protects both in transit | Same as A |
| Who accepts it | The security owner (D4, D5) | The security owner, in writing, with the permitted addresses, range or pinned nodes, recorded at the site before the first live read; the platform owner re-records them when a node is added, replaced or re-addressed |
| Cost | A cluster-scoped object from the platform team | With `ZOS_BRIDGE_NODES` set and every named node drained, tainted or removed, the pod stays Pending and reads are unavailable until a named node returns or the key changes |

Without `ZOS_BRIDGE_NODES` a permitted set narrower than every schedulable
worker fails the first time the pod lands elsewhere. **Symptom of a node missing
from the permitted set:** the z/OS side refuses the logon (FTP 530), the
bridge's logon breaker (D9) opens for its cool-down (`MCP_FTP_LOGON_COOLDOWN_S`,
900 s by default), and every read until then reports the logon failure
instead of trying again. Compare the node address the probes print (step 4)
with the permitted set, and fix the set or the pin before the cool-down ends;
each further refused logon counts towards the ID's revocation threshold.

**What the bridge may read (D2, as amended 2026-12-09).** Two lists, both empty
by default; reads on need at least one.
- `ZOS_READ_DATASET_ALLOWLIST` (`zosRead.datasetAllowlist`): exact
  sequential dataset or `DSN(MEMBER)` names. A request is read only when its
  name equals an entry.
- `ZOS_READ_LIBRARY_ALLOWLIST` (`zosRead.libraryAllowlist`): exact library
  (partitioned dataset) names, such as a PROCLIB or a PARMLIB, with no member.
  A request for `LIB(MEMBER)` is read when `LIB` equals an entry, for any
  member name that passes the bridge's name rule. The entry is a whole name,
  never a prefix: `SYS1.PROC` does not admit `SYS1.PROCLIB(X)`, and a name
  one qualifier longer or shorter is a different dataset. A request for the
  bare library is refused (no `NLST` listing), and an entry with a member,
  wildcard, quote or relative generation is refused at validate and render.

In `airgap.env`, write each of the two lists and the two JES prefix lists
once, on one line (optionally `export` and leading blanks), as one literal:
unquoted text without blanks, one single-quoted string or one double-quoted
string, followed by the line end or by blanks and an optional `#` comment
(a `#` right after a closing quote is not a comment, so that line is refused).
Single-quote a value that holds `$`, for example
`ZOS_READ_LIBRARY_ALLOWLIST='TEAM.A$#B.LIB'`. The file is sourced by `sh`,
which would turn `$#` or `$$`, a backslash or a continued line into another
name, so after sourcing, validate and deploy compare each of the four values
the file set with its literal (quotes removed, nothing else interpreted) and
refuse the file unless they are byte-identical. A value set by `eval`,
`read`, `${KEY:=...}`, another sourced file, a second assignment line or a
quoted value spread over lines (even single-quoted) is refused the same way.
A value that comes only from the process environment, not from the file, has
no literal to compare with and is not checked.

Either way each read is one `RETR` of one named member or dataset, with the
same size, decoding, screening, breaker and audit rules, and the same fixed
messages and codes. Names are upper-cased, so case is not a different dataset.
Every member of a listed library, including one added later, is readable by
every sign-in holder: list a library only when every holder may read all of
it with their own ID (the D3(a) premise review covers both lists).

**Refused combinations.** Both layers refuse before any cluster change, with a
fixed message that names keys and never values (roles, dataset names,
addresses and paths are never shown):
- D3 guard (b): a value of `OPENWEBUI_OIDC_ALLOWED_ROLES` or
  `OPENWEBUI_OIDC_ADMIN_ROLES` that is missing from `ZOS_READ_APPROVED_ROLES`.
  Matching is exact and case-sensitive. An admin role alone signs a user in, so
  admin roles are checked too.
- Open WebUI off: `OPENWEBUI_ENABLED=false` with reads on is accepted only
  with `ZOS_READ_DRY_RUN=true`. Without the Pipe there is no sign-in role list
  and no audit tag, so live reads would have neither.
- D3 guard (c): `AGENT_NETWORK_POLICY=false` or any
  `AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES`. No Route reaches the agent
  (ADR-0018): the retired-key refusal of `AGENT_ROUTE`, on or off, replaces
  the former Route condition.
- D3(c) amendment (ADR-0012), not a refusal:
  with `METRICS_ENABLED=true` and reads on, `rag-agent-ingress` admits no
  monitoring namespace to the agent port and the agent `ServiceMonitor` is not
  rendered (a leftover one is cleaned up like any disabled monitor), so no
  object points at a port it cannot reach. validate and deploy print the
  notice "the platform (UWM) scrape of the agent is disabled while z/OS reads
  are on". `/metrics` stays on for in-namespace scrapes: the bundled
  collector keeps working. With reads off, both renders are unchanged.
- D3(d): no `ZOS_READ_AUDIT_SECRET` while Open WebUI is on, because the Pipe
  would fail closed for every Docs answer. The chart (so `airgap:deploy` too)
  also refuses while its shipped Pipe lacks the audit-tag code (above). `ZOS_READ_AUDIT_SECRET` equal to
  `ZOS_READ_SECRET` is also refused: the Open WebUI pod never references the
  Secret that holds the z/OS ID. validate and deploy check that the key is
  present; the Pipe checks its length.
- D4: no `ZOS_READ_SECRET` or no `ZOS_BRIDGE_TOKEN_SECRET`, or a bearer
  Secret equal to `ZOS_READ_SECRET` or `ZOS_READ_AUDIT_SECRET` (the bearer
  has its own Secret, rotation and readers). The bridge's NetworkPolicy has no
  off switch. `validate.sh` and `deploy.sh` also check that
  `ZOS_READ_SECRET` has `ftp-user` and `ftp-password`, that
  `ZOS_BRIDGE_TOKEN_SECRET` has `bridge-token`, and that `bridge-token` is
  at least 32 characters of `A-Z a-z 0-9 _ -` (`E_ZOS_BRIDGE_TOKEN`).
- Pipe secret: no `ZOS_READ_PIPE_SECRET` whenever reads are on (Open WebUI off and
  dry runs included: a dry run without Open WebUI then needs a direct caller
  that holds the secret), or one equal to `ZOS_READ_SECRET`,
  `ZOS_BRIDGE_TOKEN_SECRET` or `ZOS_READ_AUDIT_SECRET` (each pod references
  only what it needs, and the secret has its own rotation and readers).
  `validate.sh` and `deploy.sh` check that it has `pipe-secret` and that
  the value is at least 32 characters of `A-Z a-z 0-9 _ -` with no newline
  (`E_ZOS_PIPE_SECRET`); the value is never shown.
- `ZOS_BRIDGE_NODES`: a name that is not a `kubernetes.io/hostname` label
  value (1 to 63 letters, digits, `-`, `_` or `.`, beginning and ending with
  a letter or digit); checked reads on or off, and the message never shows the
  name.
- A `ZOS_*` name in `airgap.env` or the environment that is not one of the
  keys in `airgap.env.example` (`E_ZOS_UNKNOWN_KEY`, validate and deploy):
  a misspelt `ZOS_READ_DRY_RUN` must not leave a planned dry run live.
- D5: `ZOS_FTP_TRANSPORT_MODE` unset or other than `ftps`/`plain`, so there is
  no default and no fallback. `plain` without `ZOS_FTP_PLAIN_ACCEPTED=true`
  (the site security owner's written acceptance) is refused, and so is `ftps`
  without a `ZOS_FTP_CA_FILE` that holds only loadable PEM certificates.
- D2 and D7: a dataset name that is not exact (wildcard, quote, relative
  generation), a library entry that names a member, `ZOS_READ_ENABLED_TOOLS`
  outside `dataset_read`, `job_status` and `jes_spool_read` (`uss_read`
  stays unapproved), and JES tools without a jobname or owner prefix. The name, prefix and tool rules are the bridge's
  own, pinned against `mainframe_rag.mcp.bridge` in `tests/test_map_values.py`.
- Missing both `ZOS_READ_DATASET_ALLOWLIST` and `ZOS_READ_LIBRARY_ALLOWLIST`
  (the message names `ZOS_READ_DATASET_ALLOWLIST`, as it did before the library
  list), or missing `ZOS_FTP_HOST`, `ZOS_FTP_HOST_IP` (it defaults to an
  IPv4 `ZOS_FTP_HOST`) or `ZOS_FTP_PASSIVE_PORTS`. An IPv4 host
  that differs from `ZOS_FTP_HOST_IP` is refused: the bridge reaches one host.
- A `ZOS_READ_DATASET_ALLOWLIST`, `ZOS_READ_LIBRARY_ALLOWLIST`,
  `ZOS_READ_JES_JOBNAME_PREFIXES` or `ZOS_READ_JES_OWNER_PREFIXES` value the
  env file set that is not byte-identical to its one one-line literal, reads
  on or off: `sh` changed it when sourcing the file, or the file set it
  without such a line, so the bridge would get a name the operator did not
  write. The message names the key and the file, asks for the value written
  once on one line, single-quoted when it holds `$`, and never shows it.
- `FEEDBACK_ENABLED=true` is **not** refused (D6, Option 7A): the agent
  suppresses the answer record on observation-bearing turns instead.

Shapes are checked even while the switch is off, so a typo does not wait for
the day reads are enabled. The ingest and generations renders force
`ZOS_READ_ENABLED=false`, as they do for Open WebUI and the Splunk gateway,
and turn tool research off with its tool list cleared.

**Site procedure** (ADR-0012 D8). Steps 1 to 3 do not contact z/OS. Step 4's
probes do: `--probe` connects without a logon, `--site-probe` logs on once.
1. Get the written approvals from the source owner and the security owner,
   and record which transport is accepted. Record the premise review (D3(a)):
   every sign-in and admin role holder is on the mainframe team and can read
   every allowlisted dataset with their own ID. Repeat it whenever the sign-in
   groups, the allowlists or the team change. JES tools stay out of
   `ZOS_READ_ENABLED_TOOLS` until the site has recorded D4's JES guardrails.
   Record the [source-address topology](#zos-source-address). A: cluster-admin
   creates the `EgressIP` scoped to `app: rag-mcp-ftp`, and the site binds
   the READ-only ID to that address in its security product (RACF example:
   registering a terminal alias and binding the ID to it). B (proposed, needs
   the maintainer's acceptance of the amendment first): the security owner's
   written acceptance names the permitted node addresses; set
   `ZOS_BRIDGE_NODES` to pin the bridge to those nodes, or permit every
   schedulable worker. Either way the site opens the firewall from the
   permitted addresses to the LPAR on TCP 21 and `PASSIVEPORTRANGE`.
2. Create the Secrets (never in `airgap.env` or git):
   `oc -n <ns> create secret generic zos-read --from-literal=ftp-user=... --from-literal=ftp-password=...`;
   the bridge bearer in its own Secret:
   `openssl rand -hex 32 | oc -n <ns> create secret generic zos-bridge --from-file=bridge-token=/dev/stdin`;
   and, for the docs Pipe's audit tag, a key of printable ASCII only (hex or base64 of at least
   32 random bytes; raw random bytes make the Pipe fail closed for every Docs answer), created so
   the value never appears in git, argv or shell history:
   `openssl rand -hex 32 | oc -n <ns> create secret generic zos-audit --from-file=audit-key=/dev/stdin`;
   and the Pipe secret in a third Secret, without the trailing newline that the
   preflight refuses:
   `openssl rand -hex 32 | tr -d '\n' | oc -n <ns> create secret generic zos-pipe --from-file=pipe-secret=/dev/stdin`.
3. Set the `ZOS_*` keys (see `airgap.env.example`), with
   `ZOS_READ_DRY_RUN=true` first. Then run `airgap:validate` and `airgap:deploy`.
   `deploy.sh` waits up to 180 s for `deploy/rag-mcp-ftp`. The bridge connects
   to z/OS per call, never at start, so a bridge that is not Ready is a pod or
   setting fault (its `mcp bridge:` log line names the setting).
4. In the bridge pod, run the logon-free transport probe
   (`python -m mainframe_rag.mcp --probe`), then the read-only site probe
   (`--site-probe --dataset <allowlisted member> --receipt /tmp/receipt.jsonl`).
   The site probe makes one logon per run. Record the receipt (ids, codes and
   counts only) and set `ZOS_FTP_ENCODING` from `zos.stat_sbdataconn`.
   Before it connects, each probe prints the pod's node address to stderr, for
   example `mcp bridge probe: node address 192.0.2.17: the source address the
   z/OS side normally sees when the bridge has no dedicated egress address`
   (nothing when `MCP_NODE_IP` is unset). Under topology B check it against
   the permitted set before the site probe's one logon; under A the z/OS side
   sees the `EgressIP` instead. Neither the `--probe` JSON line nor the
   receipt carries it.
5. With the dry run still on, ask one Docs question that names the member in
   Open WebUI (through the docs Pipe), and check that the agent logs a planned
   read (a `live_fetch` line with `degraded: dry_run` and an `audit_tag`). A
   question sent to the agent directly, without the Pipe secret and an audit
   tag, plans nothing and logs no `live_fetch` line: use that as the
   check that the gate is on. Without Open WebUI (a dry run only), the caller
   sends both `X-Zos-Pipe-Secret` (read from the Secret inside the
   namespace, never typed or put in argv) and a 64-hex `X-Zos-Audit-Tag`. Then set `ZOS_READ_DRY_RUN=false`,
   redeploy, and make the first live read of an allowlisted member **on a test
   LPAR** (D8(c)). Record ids, the outcome and bytes only.
6. Runbook rule (D3(c)): Open WebUI admins do not share chats that carry z/OS
   observations. Reads stay with signed-in team members.

**Rotating the Pipe secret**. Both pods read it from their
environment at start, so a new value takes effect only after a restart:
1. Replace the value (same shape, no newline), for example
   `openssl rand -hex 32 | tr -d '\n' | oc -n <ns> create secret generic zos-pipe --from-file=pipe-secret=/dev/stdin --dry-run=client -o yaml | oc -n <ns> apply -f -`.
2. `oc -n <ns> rollout restart deploy/rag-agent deploy/rag-openwebui`, then wait
   for both (`oc -n <ns> rollout status deploy/rag-agent` and
   `oc -n <ns> rollout status deploy/rag-openwebui`).

Run `airgap:validate` after replacing the value: with tool research on it refuses
the [tool-research entry](#owui-tool-research)'s value here
(`E_TOOL_RESEARCH_PIPE_SECRET_REUSED`); the pods themselves start with one value
in both.

Between the two restarts the values differ, so no ordinary read is planned: Docs
answers continue as with reads off, and nothing is refused or logged. The
[tool-research entry](#owui-tool-research) does not use this secret: with
`dataset_read` listed its turns read through the window. In that
window a follow-up in a chat that already carries a z/OS observation also
gets the reads-off answer, without the observation marker line; such a turn
is still kept out of the feedback store while its history holds the marker,
but if later trimming drops the marked turns, a following turn can be
recorded, as with reads off. The order does not matter; keep the gap short.

**Upgrade.** With reads on, the bridge pod rolls once on the upgrade that
adds its `MCP_NODE_IP` variable (the node address the probes print), whether
`ZOS_BRIDGE_NODES` is set or not; with reads off nothing about the bridge renders.

**Rollback.** `ZOS_READ_ENABLED=false` and `airgap:deploy`: the release
prunes the bridge objects (four with ftps, three with plain; none holds data), the agent's `ZOWE_MCP_*`
settings and Open WebUI's `RAG_ZOS_AUDIT_*` and `RAG_ZOS_PIPE_SECRET` settings. `ZOS_READ_DRY_RUN=true` stops live calls but keeps the bridge running
for the probes.

**Evidence.** Render and refusal tests are in
`tests/test_helm_chart_contracts.py` (`test_zos_*`) and
`tests/test_map_values.py` (`test_zos_*`, including the mapper-to-helm-to-bridge
round trip). Stage-script tests are in `tests/test_airgap_deploy_sh.py` and
`tests/test_airgap_validate_sh.py`. The Kind lane runs the bridge in `--mock`
mode, injected lane-side and never by the chart.

## Operator configuration propagation contract

**Status:** implemented paths with shell/runtime test evidence; live deployment
acceptance remains separately required. **Authority:** the current model-ownership agreement. **Decision owners:** `common.sh`
override/require/normalization helpers, `validate.sh`, deploy/ingest renderers and
`config.Settings` / `representation.require_attested_revision`.

**Producer → state → consumers:** operator setting → `scripts/airgap/operator_keys.py`
registry → `airgap.env.example` and explicit environment → `OPERATOR_ENV_KEYS`
snapshot/restore and `export_operator_env` around file loading → `require_env`
plus blank/preflight validation → generated Helm values → schema validation and
chart rendering → both agent and ingest environments → Settings and
operation-specific interpretation. Trace every step for a newly required input;
an example alone or agent-only render is insufficient.

**Adding an operator key:**
1. Add one `OperatorKey` entry in `scripts/airgap/operator_keys.py` with its
   section, type (`bool`/`int`/`float`/`enum`/`str`/`path`/`secret-ref`),
   default, bounds or allowed values, one-line description, and
   surfaces (`shell_snapshot`, `task_bridge`, `example`, `preflight`, `mapper`
   + `helm_path`, `chart_env`, `qdrant_helm`).
2. Add the runtime `Settings` field (when applicable), mapper/validation logic
   (`scripts/airgap/model_config.py` / `scripts/airgap/map_values.py`), and
   chart values/schema/template wiring.
3. Sync the derived surfaces:
   - Replace `OPERATOR_ENV_KEYS` in `scripts/airgap/common.sh` with the output
     of `python3 -I scripts/airgap/operator_keys.py --operator-env-keys` (no
     manual `export` list edits are needed; `export_operator_env` loops over
     `OPERATOR_ENV_KEYS`).
   - Add the commented or active example line under the matching `# --- ... ---`
     section in `airgap.env.example` (preserving hand-written prose).
   - Refresh `tests/fixtures/extension-surface.json` via
     `.venv/bin/python scripts/extension_surface.py --write`.
   - For the Verifier-owned `taskfiles/airgap.yml`, apply the exact output of
     `python3 -I scripts/airgap/operator_keys.py --taskfile-bridge` and include
     that diff in the PR body for the maintainer's Verifier decision.
4. Run `python3 -I scripts/airgap/operator_keys.py --check` and
   `tests/test_airgap_operator_config.py` — any missing or unregistered surface
   fails closed.

<a id="site-tunables"></a>
**Site tunables.** `scripts/airgap/operator_keys.py` stays the one registry of operator keys; `scripts/airgap/tunables.py` is where a new tunable is declared, and each declaration becomes an entry of that one registry.
A tunable is a bounded application Setting that a site may change without a new release. Its
key is the Setting's environment name. Its entry holds the type, the operator range or
choices, the default, the pods that read it, its class and one line of description. Two
things are written by hand beside the entry, both named under "Adding one" below: the
Setting's row in the Settings catalogue of [agent.md](agent.md), and the Setting's name in
the not-yet-keyed list of `tests/test_tunables_registry.py`, which it leaves. Everything
else follows from the entry.
- **What one entry gives.** `airgap:validate`, `airgap:config -- check` and the values mapper
  refuse a value outside the entry, before any change, with one fixed message that shows no
  value: `KEY must be an integer from A to B`, `KEY must be a number from A to B`,
  `KEY must be true/false`, `KEY must be one of a, b` or, for a text key, `KEY must be`
  followed by the shape it takes (`QUERY_HEBREW_PREFIXES must be one to 40 prefixes of one
  or two Hebrew letters, separated by commas`). The mapper writes
  `tunables.<pod>.<KEY>` only for a key that is set, and one block shared by the pod templates
  (`mainframe-rag.tunablesEnv`) renders the variable into each pod the entry lists: the agent
  Deployment, the ingest Job, or both. A generations Job gets none. With no tunable set, no
  values file, no manifest and no output of validate, deploy, ingest or the dry run differs;
  `airgap:config -- show` gains one row per key with its default, and prints a set value as
  typed.
- **One spelling.** An integer is plain decimal digits with an optional leading minus, a
  number is a plain decimal with an optional fraction, a boolean is exactly `true` or
  `false`, a text key's value matches its entry's pattern whole (the chart schema holds the
  same pattern), and `KEY=` is unset. Digits are the ASCII ones; leading zeros are taken and
  rendered plainly (`0024` renders 24). `+24`, `24.0` for an integer, `1_0`, an exponent
  and a value with a blank or a line end are refused. The scripts are stricter than the
  application's own parser and never looser: every value they accept is the value the pod
  starts with, and every value the application would refuse for that key alone they refuse
  first. Two start-up rules of the application compare a tunable with other keys: research
  mode's stage budget against the request deadline ([research mode](#owui-research-mode)),
  and tool research's stage budget and answer reserve against its deadline
  ([tool research](#owui-tool-research)). Validate and the mapper refuse those combinations
  too, before any change.
- **A direct Helm caller.** Validate and the mapper refuse the text form; the chart sees a
  YAML value and refuses one of the wrong type or outside the range, a key the registry does
  not declare and a pod the entry does not list, and its refusal shows the number. So a
  values file may spell an integer `24.0`, `1e1`, `0x18` or `+24`, and `0024` there is
  octal 20; `--set` takes `24` and `+24` and refuses the other forms as text. Whatever the
  chart accepts is in range and is rendered as a plain number, which the pod starts with.
- **Where to set one.** In the operator file (`airgap.env`) or the caller's environment, like
  any operator key. The task command line does not carry a tunable: Task bridges only the
  keys declared by hand in `operator_keys.py`. Given there
  (`sh scripts/tools/run-task.sh airgap:deploy KEY=value`), a tunable is refused, never
  dropped: pack, load, validate, deploy, ingest, generations, pipeline, smoke and the legacy
  retirement refuse it in the check that refuses retired keys, before any change, and
  `airgap:config` before it prints anything, each once, with
  `KEY is a site tunable, which the task command line does not carry: set it in the operator file (airgap.env) or the environment`.
- **Operator range.** It lies inside the Setting's own range and is listed beside the key in
  the generated block of `airgap.env.example`. No value in it switches a guard off or means
  "no limit" (one exception, by the maintainer's decision of 2026-12-10:
  `STATE_OF_PLAY_ZOS_STRIP_ENABLED`, under its premise, [state of play](#state-of-play)); where the Setting's default does (`TOOL_RESEARCH_DEADLINE_S`, whose 0 keeps the
  request deadline), the key has no spelling for it and unset keeps it.
- **What validate and deploy print.** With any tunable set, one line
  `Site tunables set: KEY=value, ...`. An entry's class is `operational` (a timeout, retry
  count or switch a site sets for its own infrastructure) or `measured` (a limit or planning
  size whose default was chosen by measurement). With a measured key away from its default a
  second line follows:
  `Measured site tunables away from their default: KEY, ... (not the configuration the release was evaluated with)`.
  With none set, nothing is printed. A set key is listed whether or not the current
  configuration reads it (a research-mode key while the mode is off, for one).
- **Adding one.** Add one `Tunable` entry in `scripts/airgap/tunables.py`, then run
  `python3 -I scripts/airgap/operator_keys.py --write`, which regenerates the
  `OPERATOR_ENV_KEYS` line, the example block and the chart schema's `tunables` subtree
  (`--check` fails when any of them drifts; the generated regions are never edited by hand),
  and `.venv/bin/python scripts/extension_surface.py --write` (a `--check` drift line names
  the generator to run). `tests/test_tunables_registry.py` proves every entry from the
  registry, so a tunable adds no test, template line or shell function of its own. The two
  hand edits: delete the Setting's name from that file's `UNKEYED` list when it is listed
  there as not yet keyed (the completeness test fails with the name until then), and name
  the key in the Setting's row of the Settings catalogue in [agent.md](agent.md).

<a id="search-fixes-rollout"></a>
**Hebrew prefix variants and dotted-name phrases (default off).** Two query-side search
fixes, each a measured agent key with no model call ([retrieval](retrieval.md#hebrew-prefix-variants)
§§7b, 7c, with the numbers measured on generated documents on a dev host).
`QUERY_HEBREW_PREFIX_VARIANTS_ENABLED=true` needs nothing else; `QUERY_HEBREW_PREFIXES` and
`QUERY_HEBREW_VARIANT_MAX_TERMS` tune it. The phrase match needs the index first: set
`INGEST_TEXT_PHRASE_INDEX_ENABLED=true`, deploy, run an ordinary ingest (a live generation
without the index gets a carried generation: no re-embed, no model calls when carry
applies, a second generation's storage until the superseded one is disposed of, and again
after each hand re-point to a generation without the index), and confirm that a later
ingest run logged `action: text_phrase_index` with `index: present`. Then set
`RETRIEVE_NAME_PHRASE_ENABLED=true` and deploy. If the generation being served has no index
(the order skipped, or a hand re-point), a phrase request the server refuses makes the
search the ordinary one and each such search logs a `name_phrase_fallback` warning (error
type only); a server that scans instead answers more slowly, and past
`RETRIEVE_NAME_PHRASE_TIMEOUT_MS` (2000 by default) the search is again the ordinary one with
that warning (expected from the client, proved by the sim lane, not observed on the dev
host). A crash while a carried generation
is being copied makes the next run re-embed every document, as for any clone; remove the
partial generation, its control collection and the publish state file before the rerun
and it carries instead ([ingest](ingest.md#dotted-name-phrase-index)). Turning a key off is
the rollback; the index stays and search does not read it while the agent key is off (its
memory and build time on a production-size collection are not measured).

<a id="name-sweep-rollout"></a>
**Where-used by exact name (default off).** `POST /v1/where-used` reads the same index
([retrieval](retrieval.md#name-sweep) §7d): publish an ingest run with
`INGEST_TEXT_PHRASE_INDEX_ENABLED=true` as above; without the index the route refuses with
`name_sweep_index_missing` and scans nothing. Before turning the route on, compare counts in
the agent pod with `python -m mainframe_rag.tools.name_sweep_count NAME --doc-id <the
converted library>` against the operator's own ISPF search of that library (counts and states
only; it needs no route key; exit codes in retrieval §7d). The sweep also finds each
`QUERY_HEBREW_PREFIXES` prefix written straight onto the name. Then set `NAME_SWEEP_ENABLED=true` and deploy;
`NAME_SWEEP_MAX_CHUNKS`, `NAME_SWEEP_MAX_PAGES` and `NAME_SWEEP_TIMEOUT_S` bound one sweep.
Unsetting the key removes the route.

Maintenance modes follow the same path:
`INGEST_REINGEST`, `INGEST_RETIRE_DOCS` and `INGEST_AUTHORIZE_FROM_CATALOG` are `OPERATOR_ENV_KEYS` validated by
`scripts/airgap/ingest.sh` and rendered into the ingest Job args (`INGEST_RETIRE_DOCS` accepts comma- or newline-separated
`DOCID[@SOURCEREV]` entries and preserves interior whitespace in product/version labels;
`INGEST_AUTHORIZE_FROM_CATALOG=true` maps to `ingest.authorizeFromCatalog` and renders
`--authorize-from-catalog`, which lets a retirement name a revision the live build published and
committed after the local inventory was lost. It is valid only with `INGEST_RETIRE_DOCS`: the values
mapper refuses it alone with `INGEST_AUTHORIZE_FROM_CATALOG requires INGEST_RETIRE_DOCS`, and the
chart schema and template refuse it too. See
[ingest refresh lineage](ingest.md#9-orchestration-run_ingestpy-inventorypy));
alias publication is the only ingest mode (the Job carries no mode switch, the
chart schema refuses `ingest.aliasPublish`, and the values mapper refuses
`INGEST_ALIAS_PUBLISH=false`), and the shared ingest-work progress path is fixed so one authorized
publisher at a time is enforceable (host-local target lock, no distributed
lock claim). Replacing the immutable Job waits for foreground deletion of its
prior pods before applying the replacement; a deletion failure aborts the
launcher. The scratch PVC and its durable progress remain intact. The log
overlay follows successive retry pods and stops its owned stream when the Job
wait returns; Job completion, not log activity, determines success. SIGTERM or
SIGINT to the launcher terminates and reaps its local wait, poll and log children
and exits with status 143 or 130. Cancellation does not delete the cluster Job:
`job/ingest` in the selected namespace may still be running. Inspect/reconcile
that Job explicitly; the supported replacement launcher still waits for its
foreground deletion before starting another writer. CI uses
explicit synthetic values, never an attestation bypass. No
real registry, URL, token or private environment file enters git or the transfer
artifact.

**Collection distribution policy:** `QDRANT_SHARD_NUMBER`,
`QDRANT_REPLICATION_FACTOR` and `QDRANT_WRITE_CONSISTENCY_FACTOR` follow the
same operator path — concrete example values, `OPERATOR_ENV_KEYS`
snapshot/restore, Task `TASK_*` bridges (pinned equal by
`test_bridge_set_matches_operator_keys`), effective-tuple validation in
`validate.sh`/`ingest.sh`, rendered only into the ingest Job (the agent
never creates collections, so the agent render deliberately excludes them).
Precedence is explicit caller > operator file > checked-in production default
(`scripts/airgap/collection-policy.env`, 6/3/2); partial overrides
inherit the remaining preset values (explicit 1/1/1 is the supported
one-node profile, never inferred). Values reach
`Settings` and both collection constructors verbatim; shard defaults are not
reconstructed from pod count or an assumed server default. Live placement
verification exists (`scripts/verify_placement.py`,
[collection policy](#collection-policy)) and the cutover gate enforces
ACTIVE copies in process (`publish.verify_staging_placement`, fed by the
`QDRANT_PEER_URLS` operator setting);
snapshot-gated migration of existing collections and the recorded
node-loss/site qualification remain later slices.

Set `QDRANT_PEER_URLS` to a comma-separated list of non-secret direct REST
endpoints reachable from the ingest Job. The shell and Task launchers preserve
caller-over-file precedence and the exact string through mapper
`ingest.peerUrls` to the Job environment. The runtime parser trims each entry;
the existing placement gate requires distinct, reachable peers with the
required ACTIVE copies on both collections. No peer endpoints are inferred
from the Service or replica count. An unset list remains unconfigured and
cannot certify RF>1 placement. Peer clients use the existing ingest credential;
the serving Deployment does not receive this writer-side setting.

**Agent ingress policy:** `AGENT_NETWORK_POLICY` (default true) and
`AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES` (default empty) follow the same path:
`airgap.env.example`, `OPERATOR_ENV_KEYS` snapshot/restore and the Task
`TASK_*` bridge, validation by the one owner (`model_config.network_policy`,
used by `validate.sh` and `map_values.py`), generated `networkPolicy.enabled` /
`networkPolicy.allowedNamespaces`, schema validation, and the chart template.
It renders only into the application release (the ingest Job render does not
depend on it). The default-on change is documented under the agent ingress
NetworkPolicy bullet in the compatibility decisions above, which owns the rules.

**Feedback service:** `FEEDBACK_ENABLED` (default false),
`FEEDBACK_SECRET`, `FEEDBACK_STORAGE_SIZE` (default 10Gi) and
`FEEDBACK_RETENTION_DAYS` (default 180) follow the same path:
`airgap.env.example`, `OPERATOR_ENV_KEYS` and the Task `TASK_*` bridge (pinned
equal by `test_bridge_set_matches_operator_keys`), the one validation owner
(`model_config.feedback_config`, used by `validate.sh` and `map_values.py`),
generated `feedback.*` values (emitted only when enabled, with the protected
`resources.feedback`), schema validation and the chart templates. Storage class
reuses `STORAGE_CLASS`; the purge cadence and retry ladder are protected defaults
in the service, not keys. Rules and lifecycle:
[feedback service](#feedback-service).

**Absent/blank semantics:** `common.sh` currently gives non-empty explicit env
precedence and otherwise permits file/default resolution; required attestation
rejects whitespace. Runtime bearer auth intentionally omits a header for an
absent/empty/whitespace key. These are different owners/meanings: do not globally
normalize blanks without tracing both consumers. `map_values.py observability()`
is the one owner of the observability decisions across stages: the
unset=bundled-OpenObserve, http(s)=external collector and off/none/false/0=disabled tracing policy,
whether the bundled OpenObserve and otelcol deploy (`OTEL_BUNDLED`: tracing on and an empty endpoint)
and whether the ServiceMonitor deploys (explicit flag, else the parent leg;
a backend for a disabled leg fails closed). The shell stages `eval` its
`--bundle-decisions` (`common.sh resolve_observability`) and the release renders
the same booleans, so deploy/smoke/validate gates and the chart cannot disagree.
Any explicit `http(s)` URL is an intentional platform-owned collector: the chart renders
neither OpenObserve nor otelcol then, and deploy skips their Secret, identity, render and
rollout steps.

**Preconditions/failures/lifetime:** platform-supplied model/dimension/revision and
per-leg credentials must match the deployment. Gateway aliases are mutable and
cannot attest weights. Secrets reach pods via Secret refs; rotations require the
runbook's restart/verification. Local `GATEWAY_ENV_FILE` is launcher-owned and
provides gateway URLs/model IDs/keys plus `EMBED_MODEL_REVISION`. The local gateway
accepts `GATEWAY_EMBED_MODEL_REVISION` as an opaque, caller-attested immutable
weight identity and shell-quotes it in that private handoff. The local stack
sources the exported value unchanged for both ingest and serving. Unset or empty
input retains the existing `local:<model-id>` simulation label; that label does
not attest immutable weights. Set the matching `DENSE_DIM` explicitly for another
embedding model; the gateway does not infer dimensions or alter collections.
Explicit CLI/Task/env model or endpoint overrides must apply or fail; ambiguous
model discovery fails closed. No new production value is invented here.

**Evidence:** `tests/test_airgap_validate_sh.py`, `test_airgap_deploy_sh.py`,
`test_airgap_ingest_sh.py`, `test_airgap_pipeline_sh.py`, `test_config.py` and
`test_representation_gate.py`. `test_local_gateway_sh.py` also exercises the real
gateway handoff through local-stack ingest and serving process launches, including
exact opaque revision round-trips across shell-significant text and whitespace.
Render tests prove wiring under their fixtures;
real trust/identity/model readiness still needs the application-pod gateway probe
and release acceptance. `/healthz` plus search does not prove reasoning readiness.
Known metadata/publication gaps and broader CI enforcement remain open.

<a id="scheduled-site-evaluation"></a>
### Scheduled site evaluation (default OFF)

The chart can run the evaluation of [docs/eval.md](eval.md#scheduled-evaluation-at-a-site)
on a schedule ([ADR-0020](adr/0020-scheduled-site-evaluation.md), proposed). Decided by the
maintainer on 2026-12-08, and only these: unreviewed generated questions are asked and
scored for ranking only; a result is only a candidate recommendation for a site key he
applies by hand; he reviews the sealed check set at his next visit; and the load defaults,
each a site key in the table: one call at a time, a 2-second pause, 600 model calls a night,
a 4-hour window from 01:30, stop after three failed calls in a row. Each limit holds at
whatever value its key is set to. Everything else in this section (the bounds, the row
count, the ceiling's floor of 102, the pod, the commands, the records, the gate's rules
below) is as built and awaits his decision; the evidence a recommendation needs and the
release list of arms are built with the design study's values and are proposed, pending
the maintainer ([eval](eval.md#scheduled-evaluation-at-a-site)). Nine operator keys on the classic registry
path (`scripts/airgap/operator_keys.py`); an unset key renders nothing, and validate refuses
a value outside its range with a fixed message that does not show the value. Chart values:
`siteEval.{enabled,start,windowMinutes,maxCalls,pauseSeconds,rows,concurrency,stopAfterFailures,arms}`.

| Key | Type, range | Default | Meaning |
|---|---|---|---|
| `SITE_EVAL_ENABLED` | bool | false | renders the CronJob and its claim, both `rag-site-eval` |
| `SITE_EVAL_START` | HH:MM | 01:30 | daily start, on the cluster's CronJob clock |
| `SITE_EVAL_WINDOW_MINUTES` | int 30..720 | 240 | no generator call or answer starts after the end of the scheduled window, and the night's agent process is killed there |
| `SITE_EVAL_MAX_CALLS` | int 102..20000 | 600 | model calls per night (question generation, answers at their upper bound when the prompt fits, agent starts), charged before they start, over every pod of the night; a prompt the agent must trim adds one uncounted 1-token count request per trim round, up to the agent's own round limit |
| `SITE_EVAL_PAUSE_S` | number 0..60 | 2 | pause after every generator call and every answer |
| `SITE_EVAL_ROWS` | int 48..400 | 200 | rows per comparison; a change closes the open comparison |
| `SITE_EVAL_CONCURRENCY` | int 1..4 | 1 | answers in flight at once, never more than the stop allows; question generation stays one call at a time; above `REQUEST_MAX_CONCURRENT` (when that is set) validate refuses it |
| `SITE_EVAL_STOP_AFTER_FAILURES` | int 1..10 | 3 | failed calls in a row (generator calls and answers, every step) that end the night as `endpoint_pressure`; no more are started |
| `SITE_EVAL_ARMS` | arm list, at most 12 arms of 1..4 `KEY:value`; `default`; `none` | unset: no arm (as `none`) | arms compared with the serving configuration, one per comparison, in order: `+` between the `KEY:value` pairs of one arm, `,` between arms (`SITE_EVAL_ARMS=ANSWER_HIT_LIMIT:32,ANSWER_SELECT_ENABLED:false`); an arm may set depth, chunks per manual, selection, `ANSWER_SELECT_CANDIDATES` and `ANSWER_SELECT_TIMEOUT_S` (whole seconds), neighbour expansion, the reading window (`ANSWER_WINDOW_ENABLED`, `_PER_SIDE`, `_HITS`, `_BUDGET`), `READ_WHOLE_ENABLED`, the efforts and thinking reserves, rerank, research mode, its limits and `RESEARCH_SELECT_ENABLED` (the list is `ARM_KEYS`; what shows each in the rows, and when an arm closes as not applicable: [eval](eval.md#scheduled-evaluation-at-a-site)); `default` for the release list (proposed, pending the maintainer); `none` for no arm. The value is letters, digits and `_ : + ,` only (`PATTERN` in `src/mainframe_rag/eval/site_arms.py`), so it cannot act as shell text when `airgap.env` is sourced, bare or quoted: it sets this key and nothing else. `airgap.env` is still a shell file the operator owns: a space followed by another `KEY=value` on the arms line itself (a second assignment typed after the value) is an assignment of its own, as on any line of a shell file, and a broken line elsewhere in it (an unclosed quote, `eval`) is outside what any one key can guard. Validate and deploy refuse before anything is rendered (`scripts/airgap/site_eval_arms.py`, the first step of the shared preflight render; `airgap:config check` reports the same), naming the arm by position and never the value: the grammar (the old `KEY=value;…` form included), a key that is not an operator key or not on the allow-list (`src/mainframe_rag/eval/site_arms.py`), a value outside its key's range, a value equal to the serving one, `RERANK_ENABLED=true` without `RERANK_BASE_URL`, a research-mode key (a limit, or `RESEARCH_SELECT_ENABLED`, which acts on research turns only) while research mode stays off, research mode on without `REQUEST_DEADLINE_S` above 0, an effort `LLM_REASONING_EFFORTS` does not list. The value reaches the CronJob as typed: the night reads a padded integer or pairs in any order as the same arm, with the same ledger name, so a canonical rewrite would protect nothing that refusal before the render does not. Ingest and generations neither check it nor carry it in their values: neither renders the CronJob, and a step that does not use a key does not fail on it. Nothing is ever applied |

**The pod.** One CronJob (`concurrencyPolicy: Forbid`) whose Job runs
`python -m mainframe_rag.eval.site_night --root /lab` in the agent image, container
`site-eval`, with the agent Deployment's environment (one shared template), the
`SITE_EVAL_*` entries and no API token, the ingest Job's
restricted security context and read-only root, `/tmp` as emptyDir and the agent's
resources. A Job deadline of the window plus 20 minutes bounds it (below); exit 3 fails the
Job without a second pod (`podFailurePolicy`), and a night whose pods started five times
ends `failed` / `interrupted` (disruptions do not count toward the Job's back-off). A Job the CronJob created is named
`rag-site-eval-<minutes since the Unix epoch of its scheduled time>`; any other name is a
Job started by hand, and such a Job only rehearses. A Job created by hand under a
scheduled-form name (`kubectl create job --from=cronjob/rag-site-eval
rag-site-eval-<minutes>`) is read as scheduled and runs a full night; only the rehearse
command below is the supported way to start a run. The deploy starts no run.

**Credentials.** Of the agent environment's Secret references the pod keeps an
allow-list only: `QDRANT_API_KEY` (the read-only key) and, when
`GATEWAY_API_KEY_SECRET` is set, `LLM_API_KEY`, `EMBED_API_KEY` and `RERANK_API_KEY`.
The feedback token, the z/OS bridge token and Pipe secret, the tool-research entry secret,
the trace-export headers and any reference added to the agent's list later are not rendered
into it. Plain values stay:
they are the serving settings the night compares.

**Check (read-only).** `sh scripts/airgap/site_eval.sh status` prints the schedule, the
claim, every kept Job's state, each pod's exit code and receipt, the cluster's reason
for a night that got no pod, and the page from the newest pod. It needs view on the
namespace and creates nothing. Its output is text-free. With the key off it prints one
line and exits 0.

**Switch-on.** Set `SITE_EVAL_ENABLED=true` and deploy. Then
`sh scripts/airgap/site_eval.sh rehearse`: it creates one Job from the CronJob under a
name that is not a scheduled one (`rag-site-eval-rehearse-<UTC time>`), prints the name
and returns. That run only rehearses (up to 20 passages sampled, 2 questions, each asked
in both runs). Read it with the check above: `ran` / `rehearsed`, or `failed` with its
reason, or the cluster's reason for no pod. Rehearse again after a fix. It is the only
command that starts a run by hand; no command starts a full night by hand.

<a id="site-eval-disposal"></a>
**Load (as built; awaits the maintainer's decision, the defaults excepted).** Every
generator call and every answer of every step (the rehearsal, question generation, answers)
passes one gate before it starts, which refuses it when the failed calls in a row have reached
`SITE_EVAL_STOP_AFTER_FAILURES`, when the window has ended, or when its upper-bound cost
would pass `SITE_EVAL_MAX_CALLS`. A generator call is one completion; an answer is one
request to the night's own agent process, charged at the calls it can make when its prompt
fits (the selection call when selection is on, one prompt count when the agent can count
through a completion, the streamed answer and its one permitted recovery request: 4, or 5
with `LLM_STREAM`); the pause follows each generator call and each answer, not each
request inside an answer. Each run of an arm's comparison is charged at what its own
process can send, and each process start at its own count: with s = 2 under `LLM_STREAM`
(else 1) and c = 1 when the agent can count through a completion (else 0), an answer is
2 + c, plus s when selection is on (an arm that turns selection off is charged 2 + c); a
research turn (a research-mode arm's run whose process has the mode on, asked over
`/v1/chat`) runs no selection and is 2 + c + `RESEARCH_MAX_ROUNDS` × (c + s), one prompt
count and one planning call per round, plus s when selection is on and
[`RESEARCH_SELECT_ENABLED`](#research-select) keeps it on research turns. An arm of depth, chunks per manual, expansion,
effort or thinking reserve sends the same requests as the serving configuration (a deeper
pack makes trim rounds likelier, which stay uncounted, below). With `LLM_STREAM`,
selection and counts through completions on: 5 per answer, 3 with selection off, 9 with
research mode at 2 rounds, 6 at 1. The agent counts through a completion under
`LLM_TOKEN_COUNT_SOURCE=completion_usage`, and under `auto` once `/tokenize` is found not
served; the night cannot know which beforehand, so under `auto` it charges the count even
where the gateway serves `/tokenize`. Under `auto` each agent process start is charged one
call (its start-up count), through the same gate, with no pause after it; a start that
returns leaves the failed calls in a row as they were. A `/tokenize` request, the start-up
probe included, is not a completion and is not charged. A prompt the agent
must trim adds one uncounted 1-token count request per trim round, up to the agent's own
round limit (4 + 2 per packed excerpt): the ceiling is exact in model requests when prompts
fit, and not otherwise. The model calls inside an answer (selection, the agent's prompt
counts, the answer and its recovery) are the agent's: the night kills its agent process
(SIGKILL to its process group, start-up included) at the window's end, so none of them
starts after it; an answer cut there is not asked (no unit, not a failed call, its charge
stays) and a later night asks it. A failed answer counts one toward the stop however many
of its calls failed. Failures in a
row count across generation, both runs and the
boundary between them. With `SITE_EVAL_CONCURRENCY` above 1 the night asks answers in
batches: with f failed calls in a row, at most `SITE_EVAL_STOP_AFTER_FAILURES` − f are in
flight, and no more than the ceiling allows, so neither limit is passed at any width (at a
stop of 1, answers go one at a time). Each slot pauses after its call; answers that started
together may end in any order, so a batch with a success leaves its failures as the count
in a row. Generation stays one call at a time at every value.

The admitted calls are charged in `nights/<job>/calls.jsonl` before they start and settled
when they end, so the calls of a night over all its pods never pass the ceiling when prompts
fit (trimmed prompts: above): a killed
pod can lose a charged call, never make an uncharged one. The cost of a kill is at most one
part of question generation (10 passages, 20 calls at the defaults) or one batch of
answers (4 calls at the defaults, 16 at four in flight) or one agent start (1 call), and a charge never settled counts
as that many failed calls in a row: an unsettled batch of w answers adds w, so a kill during a
batch that reaches the stop (any batch or agent start at a stop of 1) ends that night as `endpoint_pressure`. The agent's embedding and rerank requests, its start-up checks other
than the prompt count, the model listing and the store reads are not completions and are not
counted; the listing and the store are read only while the window is open, and an agent
process starts only when the gate would admit its start and its first answer. No request is sent twice by a transport: the
reasoning-model clients have no transport retries, and the agent's embedding, rerank and
store clients retry only a connection that was never made (`HTTP_CONNECT_RETRIES`). A
failed call is never made again by the night (a failed answer is a unit on file; a passage
whose call failed is asked again, as a new gated call, only once the sample order is spent).

A generator call admitted before the window's end may finish after it (answers are cut at
the end). A generated question is read within `ANSWER_TIMEOUT_S` per frame with no total
the night enforces, and with `LLM_STREAM` its one recovery request can start after the end
(one request at most), so the Job's deadline, the window plus 20 minutes, is the hard
bound: a call still in flight then is killed with the pod, its charge is on file, and
the next night records the night `interrupted`. Validate refuses a ceiling below 102: the
rehearsal's upper bound with `LLM_STREAM`, selection and prompt counts through completions
on is 102 calls (20 passages × 4, 4 answers × 5, 2 agent starts × 1, computed by the night's
code), and a smaller ceiling could never pass it. The window binds before the ceiling once a call takes more than
about 22 seconds (240 minutes over 600 calls, less the pause). The pod uses the agent's
gateway key; a separate key with its own limits is the platform's to issue.

**How many nights a comparison takes (as built; awaits the maintainer's decision).** At the
defaults (`LLM_STREAM` off, selection on, calls under about 22 seconds), 4 nights after the
rehearsal at a usable-question rate of 0.5, 6 at 0.25 and 9 at 0.10 (the floor the passage
budget is sized for: 12 answered passages per row); with `LLM_STREAM` on, 6, 9 and 16. The
receipt's `rate` is the measured rate. A night of an idle plan, or one waiting after two
comparisons (or two rehearsals) ended too small, is `idle`, exits 0 and makes no model
call; after six waiting nights one probe comparison opens, bounded at 20 passages' worth
of calls until it keeps a row (or the rehearsal is tried again)
([eval](eval.md#scheduled-evaluation-at-a-site)).

**Disposal.** `generations.sh dispose --execute` refuses while the CronJob exists, or a
Job or pod labelled `app=rag-site-eval` has not ended, or it cannot read them: the
evaluation is a reader of the corpus that the agent selector does not see. Set `SITE_EVAL_ENABLED=false`, deploy, wait for a running night to
end, dispose, then turn the key on again and deploy. Nothing runs until the next
scheduled start.

**Claim.** `rag-site-eval`, 1 Gi, RWO, mounted at `/lab`,
`helm.sh/resource-policy: keep` like the chart's other data claims. Turning the key off
removes the CronJob and keeps the claim; deleting the claim by hand deletes the ledger and
the generated questions. It holds `ledger.jsonl`, `nights/<job>/calls.jsonl`,
`nights/<job>/units.jsonl` and the generated-question parts under `gold/` (mode 0600, the
only files with question text). No answer, excerpt or prompt text is written anywhere.

<a id="ci-policy"></a>
## CI and reviewer maintenance policy

Keep root `.gitlab-ci.yml` and GitHub `ci.yml`; shared product hygiene/test meaning
changes together. GitLab merge-request and protected-tag pipelines run every lane;
branch pipelines run the lanes `scripts/review_tooling.py` selects, as a
child pipeline. GitLab uses images from the operator-set CI_APPROVED_REGISTRY (never the
GitLab registry), the `gate`/`wip` runner tags (CI_RUNNER_TAG overrides both)
and no package source. No public network, GHCR or deploy/pack/image-build in
GitLab.
GitLab CI runs in its own CI namespace through the site's GitLab Runner Operator,
never in the production namespace, and holds no production deploy authority or
signing key ([ADR-0009 §2](adr/0009-gap-fork.md#2-isolation-of-development-from-the-live-release)).
Its runner configurations are `deploy/workspace/runner-{gate,wip}.example.toml`.
The job image is this repository's dev workspace image (ADR-0009 §8): the
default `CI_PYTHON_IMAGE` is `$CI_APPROVED_REGISTRY/qdrant-pdf-rag-devkit` by the
digest in `scripts/tools/devkit-pin.txt`, which
`tests/test_ci_gitlab_parity.py` keeps equal to the pin. Leave the project
variable unset, so each branch runs on the kit for its own dev lock. Jobs use the
image's installed environment (`prepare_python.py --kit`) and its Task and Helm
(`scripts/devkit/link-tools.sh`, which checks each binary against its pin), and
the Python jobs fail closed on any other image. `CI_TASK_ARCHIVE` stays: the artifact tests and
the doctor read the Task archive, which the image does not hold. `CI_HELM_ARCHIVE`
is retired and refused by hygiene; `PIP_FIND_LINKS` and `PIP_INDEX_URL` are no
longer read ([release notes](release-notes.md)).
The offline context check runs in hygiene and in a small GitHub context
workflow; GitLab/GitHub gate parity and the lint ruleset are separate concerns.
Coverage ratchets and a real internal-runner pipeline run are not part of it.

Third-party actions use full SHA pins; document runtime downloads outside that
pin. Runtime artifacts need pinned versions and in-repo SHA256 verification;
never unpinned curl-to-shell in secret/id-token jobs. Invoke pinned tools by
absolute path. Policy requires every job to declare least-privilege permissions,
bounded timeouts, concurrency with a run-ID fallback, secret/fork guards where relevant,
and third-party sharing off. Existing enforcement gaps are not permission to
claim compliance.

Rehearsal lanes bootstrap the same downloaded bundle in fresh directories behind the
[egress boundary](#kind-egress-boundary); never
repack. Bracket every injected fault with healthy control/recovery. Retire the
old mock pod and verify requested state through its Service from the gateway pod;
readiness alone cannot prove which fault is served. Project gateway config/modules
through one volume, without nested read-only subPath mounts. Wait for an
authenticated certificate-verified Service read before key creation; only transient
connection startup is retried within the setup deadline, never key/model requests.
Streams need content, successful finish and DONE; faults/truncation fail.

Connected E2E stays in `e2e.yml`, with ephemeral namespaces and always-run cleanup.


<a id="default-changes-1274"></a>
### Default changes: answer-quality features on

The answer-quality features ship on by
default. Each stays an operator setting, so a site that measures harm
switches it off in `airgap.env` and redeploys; no new release is needed.
Unset keeps the new default; the line in the last column restores the
behaviour before this change.

| Setting | Before | Now | Old behaviour |
|---|---|---|---|
| `CHAT_FOLLOWUP_ANCHOR_ENABLED` | false | true | `CHAT_FOLLOWUP_ANCHOR_ENABLED=false` |
| `CHAT_MAX_PRIOR_TURN_CHARS` | 1000 | 4000 | `CHAT_MAX_PRIOR_TURN_CHARS=1000` |
| `LLM_TOKEN_COUNT_SOURCE` | `tokenize` | `auto` | `LLM_TOKEN_COUNT_SOURCE=tokenize` |
| `OPENWEBUI_RATINGS_ENABLED` (chart `openwebui.ratings.enabled`) | off (no `airgap.env` key) | follows `FEEDBACK_ENABLED` | `OPENWEBUI_RATINGS_ENABLED=false` |
| `LLM_MAX_MODEL_LEN` (ceiling 131072 -> 262144) | 32768 | 262144 | the served window, e.g. `LLM_MAX_MODEL_LEN=32768` |
| `ANSWER_HIT_LIMIT` | 8 | 16 | `ANSWER_HIT_LIMIT=8` |
| `RETRIEVE_MAX_CHUNKS_PER_DOC` (also `/v1/search`) | 3 | 5 | `RETRIEVE_MAX_CHUNKS_PER_DOC=3` |

- **Window.** 32768 was the Colab stand-in's window. The 262144 default
  assumes a served window of at least 256k: a
  site whose model serves less sets `LLM_MAX_MODEL_LEN` to it. Excerpt
  caps, reserves and the request-size guard are unchanged, so prompts do
  not grow with the window except a long pasted message, which is kept
  whole up to the request-size guard instead of being shortened, and
  `max_tokens` stays the reserve cap (never window minus prompt).
- **Condensation.** `CHAT_CONDENSE_ENABLED=true` with
  `CHAT_FOLLOWUP_ANCHOR_ENABLED` unset turns the anchoring default off, in the
  pod's Settings; preflight, the mapper and the chart schema write no anchor
  value for it. A deployment that condensed before this change keeps starting and
  condensing. Both set true explicitly is still refused everywhere.
- **Count calls.** Where the gateway serves `/tokenize`, `auto` counts with it
  exactly as `tokenize` did. Where it does not, each answer's verified count
  is one 1-token completion (about one short gateway call per answer,
  [cost](agent.md#token-count-sources)). Confirm the reasoning key's rate
  limit and quota first.
- **Ratings.** Unset `OPENWEBUI_RATINGS_ENABLED` renders no chart value, and
  the chart turns ratings on exactly when the feedback store is on.
  `OPENWEBUI_RATINGS_ENABLED=true` without `FEEDBACK_ENABLED=true` is refused
  (mapper and chart). Ratings have not yet run on a live Open WebUI
  ([status](agent.md#openwebui-ratings)).

<a id="default-changes-1368"></a>
### Default changes: candidate selection and neighbour expansion on

Every new
answer-quality feature ships on. Candidate selection and neighbour
expansion become on by default and get an operator key each, so the
site runs one ablation arm per feature ([eval.md](eval.md#select-arm)) and
switches off one that hurts in `airgap.env`, with no new release. Unset keeps
the new default; the last column restores the behaviour before this change.

| Setting (chart `models.reasoning.*`) | Before | Now | Old behaviour |
|---|---|---|---|
| `ANSWER_SELECT_ENABLED` (`answerSelectEnabled`) | off (no key) | on | `ANSWER_SELECT_ENABLED=false` |
| `ANSWER_EXPAND_ENABLED` (`answerExpandEnabled`) | off (no key) | on | `ANSWER_EXPAND_ENABLED=false` |

- **Selection cost.** One extra lowest-effort reasoning call per answer or chat
  turn whose question names no identifier and is not a trap, over
  a 40-hit retrieval (`answer_select_candidates`, about 1,000 characters per
  candidate in that prompt). Confirm the reasoning key's rate limit and
  quota first. A failed, timed-out or unusable selection packs the retrieval
  order instead and never fails the turn by itself; the call counts against
  the request deadline, which still ends the whole turn on a slow model
  ([candidate selection](agent.md#candidate-selection)).
- <a id="select-timeout"></a>**Bounding the selection call.** The operational site tunable
  `ANSWER_SELECT_TIMEOUT_S` (whole seconds, 1 to 299; unset: no bound of its own, as
  before) caps an ordinary turn's selection call. A call still running then is cancelled,
  its connection to the model endpoint is closed, and the turn packs the retrieval order,
  as a failed selection does, logging `candidate selection failed (TimeoutError); packing
  the retrieval order`. With the key set, the terminal response of a turn whose selection
  fell back carries `select_fallback` (`timeout`, `model_error`, `invalid_output` or
  `stage_budget`), and the trace's `rag.select_reason` is `timeout` for a cut call. A
  research turn that keeps selection uses the smaller of this key and
  `RESEARCH_STAGE_BUDGET_S` for the call and keeps its whole stage budget. The request
  deadline still bounds the turn; a key at or above what is left of it never fires. No
  default is proposed: choose a value from the site's own selection-call times.
- **Expansion cost.** No model call: one Qdrant read of the hit ids and up to
  one scroll per distinct page among the hits, with the serving key. At most
  16 neighbours join a turn's prompt (`answer_expand_budget`), so prompts
  grow ([neighbour expansion](agent.md#neighbour-expansion)).
- **Image limits.** `CHAT_IMAGE_MAX_BYTES` (5242880), `CHAT_IMAGE_MAX_COUNT`
  (3) and `CHAT_IMAGE_MAX_PIXELS` (4194304) become operator keys
  (`chatImageMaxBytes`, `chatImageMaxCount`, `chatImageMaxPixels`) with
  their values unchanged. They set the agent hop only
  ([caps chain](#owui-chat-images)).
- **Unchanged.** `CHAT_IMAGES_ENABLED` and `FEEDBACK_ENABLED` stay off;
  rerank stays off.

### Local follow-up and tokenizer acceptance

`CHAT_CONDENSE_ENABLED` is an explicit boolean operator input mapped to Helm
`models.reasoning.condenseEnabled` and the agent environment. It preserves the
application's false default. The chat history caps `CHAT_MAX_TURNS` and
`CHAT_MAX_PRIOR_TURN_CHARS` map to `models.reasoning.chatMaxTurns` and
`chatMaxPriorTurnChars`; unset renders neither variable, so the pod keeps the
application defaults (10 and 4000; 1000 before the [default changes](#default-changes-1274)). `CHAT_FOLLOWUP_ANCHOR_ENABLED` maps to
`models.reasoning.followupAnchorEnabled` and renders only when set; unset keeps
the application default, on since the [default changes](#default-changes-1274). It is exclusive with
`CHAT_CONDENSE_ENABLED`: preflight, the mapper and the chart schema refuse both
set true, and so would the pod's Settings. An explicit
`CHAT_CONDENSE_ENABLED=true` with the anchor unset turns the anchor default off,
so a deployment that condensed before then keeps condensing. Site ablation
arms: [docs/eval.md](eval.md#at-a-site). The retrieval depth
inputs `ANSWER_HIT_LIMIT` (hits per answer and chat
retrieval; `/v1/search` keeps its caller's limit) and
`RETRIEVE_MAX_CHUNKS_PER_DOC` (chunks kept per manual, `/v1/search` included)
map to `models.reasoning.answerHitLimit` and `retrieveMaxChunksPerDoc`; unset
renders neither, so the pod keeps the defaults, 16 and 5 since the [default changes](#default-changes-1274) (8 and 3 before). `ANSWER_CODING_MODE_ENABLED`
maps to `models.reasoning.codingModeEnabled` and renders only when set;
unset keeps the pod's on default, and `ANSWER_CODING_MODE_ENABLED=false` in
`airgap.env` is the one-line per-site revert of the coding prompts and the
coding route to the complex path (the `coding-off` arm). It does not revert the
coding-mode code-fence tags (`c`, `metalc`, `asm`, `hlasm`, `assembler`, `clist` kept
as `script`), which apply to every answer. `ANSWER_SPL_MODE_ENABLED`
maps to `models.reasoning.splModeEnabled` and renders only when set; unset
keeps the pod's off default, and `ANSWER_SPL_MODE_ENABLED=true` in `airgap.env`
enables SPL mode (taking precedence over coding mode when both match; the `spl`
code-fence tag applies to every answer regardless of the setting). `ANSWER_SELECT_ENABLED` and
`ANSWER_EXPAND_ENABLED` map to `models.reasoning.answerSelectEnabled` and
`answerExpandEnabled` and render only when set; unset keeps the pod's on default
([default changes](#default-changes-1368)). `CHAT_IMAGES_ENABLED` maps to
`models.reasoning.chatImagesEnabled` and renders only when set; unset keeps the pod's off
default and the Open WebUI render's images off ([pasted images](#owui-chat-images)). Enable condensation deliberately when qualifying pronoun-only
chat follow-ups; require a grounded answer after the extra reasoning call.
The local gateway's authenticated `/tokenize` passthrough enforces the per-leg
key's model allowlist. Use `probe_gateway.py --require-tokenizer --stream
--require-reasoning` and the [strict local check](local-real-corpus.md#4-verify-and-retain-the-complete-live-stack)
for local full-stack acceptance. Platform-owned gateways may instead support
the documented estimator fallback; that is not exact prompt-budget evidence.

The pipeline's final banner reports only the stages it executed. Dry runs say
live acceptance **NOT RUN**; a skipped ingest stays **NOT RUN**. Successful
smoke stages do not certify grounded answers, chat follow-ups or an exact
production release. Complete the applicable live-stack acceptance separately.

<a id="adfs-claims-check"></a>
## AD FS claims check (bastion, before any Open WebUI deploy)

`scripts/openwebui/adfs_claims_check.py` proves, from the air-gapped bastion, that the AD FS
client for Open WebUI issues the claims the chart reads. It is stdlib-only (`python3 -I`),
talks only to the AD FS host, and checks `iss`, `aud`, `nonce`, `exp` and the claim
expectations. It prints claim **names**, the roles claim's JSON type and value **count**, the ID
token size in bytes, yes/no answers and, in role-list mode, the **configured** roles that
matched. It never prints tokens, the secret, other claim values or identity, and
every failure is one fixed line with a distinct exit code (3 TLS, 5 callback, 6 token, 7 ID
token, 8 claims, 10 access token). The ID token signature is **not** verified; this is a diagnostic only.

Claim names are flags with the chart defaults: `--email-claim` (`email`), `--username-claim`
(`name`), `--group-claim` (`groups`) and `--roles-claim` (`roles`). When a configured claim is
absent, the script names the closest claim name the token carries (a rule form may emit its rule
names or URIs as claim types). It always ends with the `OPENWEBUI_OIDC_*` lines for
`airgap.env` that match what it found, with any value holding a backslash single-quoted.

```sh
python3 -I scripts/openwebui/adfs_claims_check.py \
  --issuer https://<adfs-host>/adfs --client-id <client-id> \
  --client-secret-file <file> --ca-bundle <ca.pem> \
  --roles-claim roles --email-claim upn --username-claim name \
  --baseline-role signed-in
```

Flags also read `ADFS_ISSUER`, `ADFS_CLIENT_ID`, `ADFS_CLIENT_SECRET_FILE`, `ADFS_CA_BUNDLE`,
`ADFS_ROLES_CLAIM`, `ADFS_GROUP_CLAIM`, `ADFS_EMAIL_CLAIM`, `ADFS_USERNAME_CLAIM`,
`ADFS_BASELINE_ROLE`, `ADFS_ALLOWED_ROLES`, `ADFS_ADMIN_ROLES`,
`ADFS_SCOPES` (default `openid profile email allatclaims`) and `ADFS_CALLBACK_PORT` (8400).
The secret is never an argument: without `--client-secret-file` it is prompted for. The
script prints an authorize URL; open it in a browser that can reach AD FS and the bastion's
loopback (for example through an SSH port forward of the callback port), sign in, and the
script listens once on `http://127.0.0.1:<port>/callback` (180 s). Run it with a test account
in a role group (expect exit 0), then with `--expect-baseline-only` and an account in no role
group (the baseline must be the only value). `--decode-only <file>` analyses a saved ID token
offline with the same output rules.

**Role-list mode** ([LDAP-attribute-only rule form](#adfs-ldap-only-rule-form)). Pass the role
lists as configured; they are checked like validate and the chart check them:

```sh
python3 -I scripts/openwebui/adfs_claims_check.py --paste \
  --redirect-uri https://<openwebui-host>/oauth/oidc/callback \
  --issuer https://<adfs-host>/adfs --client-id <client-id> \
  --client-secret-file <file> --ca-bundle <ca.pem> \
  --email-claim upn --username-claim name --group-claim groups --roles-claim groups \
  --allowed-roles 'DOMAIN\docs-users' --admin-roles 'DOMAIN\docs-admins'
```

It reports whether the claim is a list or a string (split on `,`), which configured roles
matched, and the predicted Open WebUI v0.13.4 outcome: `admin`, `user` or refused (a redirect
to `/auth?error=...` with no session cookie). Run it
with a docs-group account (expect exit 0), then with `--expect-refused` and an account in
neither docs group: it passes only if the claim is present and the prediction is a refusal.
It fails when a configured role differs from a claim value only by letter case, a domain
prefix or a removed backslash, or when the configured names are bare and the token's are
domain-qualified (or the reverse); it names only the configured role. It warns on bare
configured names, and when a bare name occurs in the token under more than one domain prefix
(the count only). It warns when the ID token is above 8000 bytes (see "Token size" above).

**Paste mode (the default recommendation when the localhost redirect is not registered).**
It needs only the real redirect URI and works before Open WebUI exists:

```sh
python3 -I scripts/openwebui/adfs_claims_check.py --paste \
  --redirect-uri https://<openwebui-host>/oauth/oidc/callback  # plus the flags above
```

It prints the authorize URL and starts no listener. Sign in; AD FS then redirects to the
not-yet-deployed host and the router shows an error page. That is expected: copy the full
address from the address bar (it holds `?code=...&state=...`) and paste it at the hidden
prompt. Paste immediately: the code expires in minutes, and the whole run is bounded by
`--total-timeout` (300 s). The script requires the scheme, host and path to equal
`--redirect-uri`, checks the state, exchanges with the same URI, and never echoes the pasted
URL or code.

**Listener mode.** Without `--paste` the script sends `http://localhost:8400/callback`.
Register that second redirect URI on the **test** client only, next to
`https://<host>/oauth/oidc/callback`, and remove it when the check is done; the production
client keeps only the HTTPS callback.

**Access-token mode (team tools).** `--access-token` runs the same flow
(or `--decode-only` on a saved access token) and reports on the **access token** in the token
response: the token Open WebUI forwards to the team-tool gateways, never the ID token. AD FS
issues it for `urn:microsoft:userinfo` when the client requests no other resource, and every
gateway refuses that token. Run it before any gateway work at the site:

```sh
python3 -I scripts/openwebui/adfs_claims_check.py --paste --access-token \
  --redirect-uri https://<openwebui-host>/oauth/oidc/callback \
  --issuer https://<adfs-host>/adfs --client-id <client-id> \
  --client-secret-file <file> --ca-bundle <ca.pem> \
  --group-claim groups --team-group 'DOMAIN\team-group' [--gateway-audience <gateway-aud>]
```

It prints claim names, the JWT `alg` and whether it has a key id, the `aud` count with yes/no
for `urn:microsoft:userinfo` and for the client ID, which of the discovery `access_token_issuer`
or `issuer` (or `--expect-iss`) the token's `iss` equals (set the gateway issuer to that one;
AD FS access tokens usually carry `.../adfs/services/trust`), whether `sub` is present, the lifetime in seconds, whether
a refresh token was issued, and the group claim's type, count and form. Token values (`aud`,
`iss`, `sub`, groups) are never printed; only the **configured** team group and gateway
audiences are named, with present/absent. It then prints one fixed line,
`access token verdict: <code>`, most severe first, and exits 0 for `ok` and 10 otherwise:

| Verdict | Meaning |
|---|---|
| `absent` | the token response carries no access token |
| `opaque` | not a JWT; no gateway can verify it |
| `too_large` | above the gateways' 32 KiB token limit (many groups) |
| `userinfo_audience` | issued for `urn:microsoft:userinfo`; every gateway refuses it |
| `unsupported_alg` | not RS256 (the gateway default), or no key id |
| `claims_missing` | no usable `sub`, `iss`, `aud` or `exp`, a non-string `aud` member, or a non-numeric `iat` or `nbf` |
| `issuer_mismatch` | `iss` equals neither discovery issuer field (or `--expect-iss`) |
| `expired` | `exp` is at least 30 s past (the gateways' clock leeway) |
| `not_yet_valid` | `nbf` or `iat` is more than 30 s ahead: clock skew between AD FS and the cluster |
| `no_groups` | the group claim (`--group-claim`, default `groups`) holds no non-empty string |
| `team_group_missing` | `--team-group` is not among the groups (a case or domain near miss is hinted) |
| `gateway_audience_missing` | `aud` names none of the `--gateway-audience` values |
| `issuer_unchecked` | everything else passed, but `--decode-only` had no `--expect-iss` |
| `team_group_unchecked` | everything else passed, but no `--team-group` was given |
| `audience_unchecked` | everything else passed, but no `--gateway-audience` was given |
| `ok` | a gateway configured with this issuer, audience and group can verify it |

`ok` needs every gateway check to have run: a check without its input gives the matching
`*_unchecked` code (exit 10), never `ok`. Time checks follow the gateways' verifier (PyJWT,
the 30 s `leeway_s` default of `tool_auth.GatewayAuthConfig`), in the live flow and offline
alike, with this host's clock standing in for the gateway's: a saved token that has expired
since gives `expired`, so analyse a fresh one.

`audience_unchecked` (exit 10) means the token can serve only as the subject token of a
token exchange, for example when its `aud` is the client ID; extra audiences
on the token need `--gateway-audience` and `ok`. It warns
when the lifetime is under 600 s (Open WebUI refreshes 300 s before expiry) and when no
refresh token is issued. `--team-group` also reads `ADFS_TEAM_GROUP` in this mode
only. The ID-token role flags, `--expect-refused` and `--expect-baseline-only` are refused with
`--access-token`; `--expect-iss` is taken with `--decode-only` only (the live flow compares the
discovery issuer fields). Record the verdict code and counts in the site packet, never the token.

Tests: `tests/test_adfs_claims_check.py` (a fake TLS AD FS, canary leak assertions).

<a id="workspace-isolation-proof"></a>
## Workspace isolation proof (bastion, ADR-0009 §2)

`scripts/devkit/isolation_proof.py` proves the F9 isolation of the production and CI
namespaces. It is standard library only, runs on the bastion as the operator (namespace
admin in both namespaces) and reaches the cluster only through `oc` (`--kubectl` picks
another client). Roles, ServiceAccounts, allowed Secrets and egress classes come from
`deploy/workspace/contract.json`; site values come from a parameter file (`KEY=VALUE`
lines, `--param` overrides): the two templates' parameters plus the runner configuration's
`PULL_SECRET` and `REGISTRY_PATH`, and `RUNNER_TOKEN_SECRET`. Probe pods run
`DEVKIT_REPOSITORY@DEVKIT_DIGEST`.

```sh
python3 -I scripts/devkit/isolation_proof.py \
  --contract deploy/workspace/contract.json --param-file <workspace.params> \
  --runner-config <gate config.toml> --runner-config <wip config.toml> \
  --probe --output <record.json>
```

The JSON record goes with the dated `gap/records/` entry for the proof.

It records:

- each F9 ServiceAccount's `can-i --list` in both namespaces against a fixed, versioned
  baseline in the script (`BASELINE_VERSION`: the Kubernetes and OpenShift self-review,
  discovery and default `system:authenticated` rules, and the `get` on the four OIDC
  issuer discovery URLs that `system:service-account-issuer-discovery` grants every
  ServiceAccount). Any other rule is a violation,
  whichever binding or group granted it; a site whose defaults differ fails closed until
  a reviewed PR changes the baseline;
- a negative matrix asked outright of each F9 ServiceAccount in both namespaces: secret
  read and write, configmap writes, pod create, patch, update, delete, exec, attach,
  port-forward, proxy and ephemeral containers, service proxy, workload creates
  (deployments, statefulsets, jobs, cronjobs, replica and daemon sets, replication
  controllers, DeploymentConfigs), NetworkPolicy writes, `runners.apps.gitlab.com`, token
  requests, impersonation, and Role and RoleBinding writes. The operator's own
  `get secrets` is the positive control;
- every pod's class, and the workspace and manager pods' Secret references, mounted and
  image-pull checked separately: an injected `<serviceaccount>-dockercfg-<suffix>` only as
  the pod's own pull Secret, and GitLab Runner's own labels and per-job pull Secrets
  (`runner-<token>-project-<id>-concurrent-<n>...`, same prefix as the pod, image pull
  only) on runner job pods only; the manager label selector must match no workspace pod
  and no runner `pod_labels`;
- the runner configuration against an allow-list: every key of the file, of each
  `[[runners]]` entry and of `[runners.kubernetes]` (with `pod_security_context`) must be
  listed and hold an allowed value, so volumes, `pod_spec` patches, annotations, node
  selectors, `*_overwrite_*` and any unknown key are refused;
- the egress policies: in the CI namespace exactly the contract's policies, each equal to
  its rendered form, and nothing else; in the production namespace every policy that
  selects the bastion (its contract labels or a live bastion pod's) must be one of its
  contract policies;
- on every egress rule that selects a workspace or manager pod: no empty `to`, no
  `0.0.0.0/0` or `::/0`, no empty `namespaceSelector`, and no ipBlock over the pod or
  Service network. The networks come from `network.config.openshift.io/cluster`; when the
  operator cannot read it, pass them with `--cluster-network CIDR`, or the check stays
  `unchecked` and the result inconclusive;
- the agent ingress policies;
- with `--probe`, TCP and DNS outcomes from probe pods carrying the labels of a live pod
  of each role (for runner jobs without a live job: the role label, the runner
  configuration's `pod_labels` and GitLab Runner's default labels), minus the keys a
  workload controller owns (`pod-template-hash`, `controller-revision-hash`,
  `statefulset.kubernetes.io/pod-name`, `apps.kubernetes.io/pod-index`, `job-name`,
  `controller-uid`, `batch.kubernetes.io/*`). Each probe pod's controller reference
  (`blockOwnerDeletion: false`) is the run's `mfr-proof-owner-<run>` ConfigMap in its
  namespace, so no ReplicaSet, StatefulSet or Job adopts it and then deletes it or the
  real pod; the operator therefore needs configmap create and delete in both namespaces.
  The run is marked by an annotation, never a label. A probe
  pod in the production namespace that no policy selects is the negative control: a
  blocked result counts only for a target the control reached. A DNS probe that comes back
  `unresolved` is looked up once more after `DNS_RETRY_DELAY_S` (2 s) and the result is
  marked `retried`; no other outcome is retried. A CIDR wider than one
  address is not probed; give such a class a `--probe-host CLASS=HOST`.

The record holds verbs, resources, object names and outcomes, never a Secret value, token
or env value.

Exit 0 means proven, 1 a violation, 2 a usage or environment error, an inconclusive
result, or a run without `--probe` (verdict `static-only`, never the full proof). Run one
proof at a time: each run first deletes probe objects (`mfr-proof-*` pods and
`mfr-proof-owner-*` ConfigMaps with the annotation `isolation-proof.mainframe-rag.io/run`)
that an earlier run left, and removes its own on every exit, SIGTERM and SIGHUP included;
only a SIGKILL leaves them for the next run, and deleting a leftover owner ConfigMap also
garbage-collects its probe pods.
Tests: `tests/test_isolation_proof.py` (a stub `oc`, canary leak assertions).

**Kind lane** (`kind-workspace-isolation`, [workflow](../.github/workflows/workspace-isolation.yml),
`scripts/ci/workspace_isolation_kind.sh`, task `local:workspace:isolation-kind`). It runs
the proof with `--probe` against real NetworkPolicies: Kind's default CNI (kindnetd, pinned
kind v0.32.0) enforces them. The lane renders both templates with the pinned `oc process
--local` and applies them, with stand-ins for what the site provides: a real Qdrant and an
agent HTTP stand-in behind the chart's default agent ingress policy, registry, GitLab and
LiteLLM listeners at their own /32 addresses outside the cluster, CoreDNS moved to an
`openshift-dns` namespace behind the kube-dns Service, a runner-manager pod and a runner
job pod named and labelled as GitLab Runner makes them. The
UBI Python base from `images.txt` stands in for the dev kit image. The proof must report
`proven`; with `mfr-dev-egress` deleted, and with an extra CI allow policy to production
Qdrant, it must fail on both the static policy check and the live probe; restored, it must
report `proven` again. It runs on pull requests that change the proof, the templates, the
contract or the lane, nightly on main, and on dispatch.
A green lane does not prove what only the site can:
- OVN-Kubernetes semantics (post-DNAT matching, cross-node paths, a shared VIP for GitLab
  and the registry);
- OpenShift DNS (the 5353 path) and `restricted-v2` admission;
- the real GitLab Runner Operator, its manager labels, and TLS to the real endpoints;
- drift between the hand-copied agent ingress policy and the chart.

A stand-in that is down answers "refused", which counts as a reach. Those are proven only
by the recorded site run of `isolation_proof.py --probe` (ADR-0009 §2).
