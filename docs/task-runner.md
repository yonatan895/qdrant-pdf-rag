# Repository Task runner

This file owns command discovery, installation and input handling.
[Live-stack](live-stack.md#verification-minimums) alone owns
required verification; [testing](testing.md#evidence-design) owns test design.

<a id="scope"></a>
## Scope and entry point

`Taskfile.yml` and the local `taskfiles/` modules own all command dispatch:
quality, setup, artifacts, evaluation, local simulation and air-gap stages.
Scripts retain validation, process lifetime, rendering and deployment ordering.
Use the controlled entry from the checkout root:

```sh
sh scripts/tools/run-task.sh --list
sh scripts/tools/run-task.sh qa:unit --summary
sh scripts/tools/run-task.sh qa:unit -- tests/test_agent_context.py -q
```

The entry resolves the repository's verified `.tools/bin/task`, fixes the root
Taskfile and working directory, and disables remote Taskfile access. From a
subdirectory, invoke the entry by its relative or absolute script path; task
inputs still resolve from the repository root. Paths with spaces are supported.
No task name prints the list. Discovery and summaries install nothing, read no
private operator configuration and launch no service.

The launcher refuses inherited/local `.taskrc.yml` / `.taskrc.yaml` and XDG Task
configuration before executing Task, without reading or editing it; the refusal
names the file (as `$HOME/…`, `$XDG_CONFIG_HOME/…` or checkout-relative) and the
`mv` that sets it aside. It clears Task runner controls/experiments that could
change dispatch. It accepts discovery/summary/JSON/help/version,
`--exit-code`, command preview (`--dry`) and focused arguments after `--`;
path/global/remote/parallel/force runner options are unsupported and fail closed.
Raw `task` can be used for development after explicitly adding the pinned
`.tools/bin` directory to the session PATH; CI and offline runbooks use the
controlled entry. Bare `task` examples in summaries denote that pinned runner,
not an arbitrary system binary.

<a id="installation"></a>
## Connected installation and offline handoff

- `scripts/tools/task-pin.txt` owns go-task **v3.53.1**, its archive and executable
  hashes, source and MIT license. The approved artifact is
  `task_linux_amd64.tar.gz`; Linux/WSL2 **x86_64 only**. Other platforms fail
  closed until a separately reviewed pin is added.
- On a connected host, explicitly run `sh scripts/tools/install-task.sh`.
  The default destination is `.tools/bin`; `--bin-dir DIR` supports an explicit
  alternate destination. The controlled entry always uses the workspace copy.
  Installation verifies archive/executable identity and version. No sudo,
  global PATH/profile edits, `latest`, or `curl | sh`.
- New signed bundles carry `task_linux_amd64.tar.gz`, `task-pin.txt` and
  `task-LICENSE` under the existing member checksum/signature contract. The
  binary is a host operator tool, never a product-image dependency.
- In the air gap, run the transferred `sh bootstrap.sh` as documented in
  [installation](install_and_ops.md). Bootstrap requires Linux x86_64,
  POSIX shell/core utilities, git, tar/gzip and OpenSSL. It needs no Make,
  preinstalled Task, Go, application Python packages, curl or network.
  It verifies signatures/member hashes, the full manifest/bundle/workspace SHA,
  pin agreement and tracked installer integrity before installing Task from
  the verified archive into `<workspace>/.tools/bin/task`.
- The installer's explicit offline form is
  `sh scripts/tools/install-task.sh --archive /absolute/path/task_linux_amd64.tar.gz`.
  Archive/hash/platform failures stop before executing the candidate. Bootstrap
  supplies this path only after bundle verification; never download in the gap.
- Existing workspaces at a different SHA are refused. Select a fresh
  `AIRGAP_WORKSPACE`, or deliberately check out the approved bundle SHA before
  rerunning bootstrap. Reruns preserve operator `airgap.env` and retained
  artifacts. Old approved bundles use their own bundled bootstrap and Make
  contract in a separate workspace; do not mix old assets with a new checkout.
- Gap development uses no hand-built container. The workstation is the
  `mfr-dev` pod on the dev workspace image
  ([ADR-0009 §8](adr/0009-gap-fork.md#8-dev-workspace-image-and-dev-kit-d3)),
  from `deploy/workspace/ci-namespace.template.yaml`. The image holds CPython
  3.14 GIL with the dev lock installed and verified (no wheelhouse ships), and
  the pinned Task, Helm and `oc` in `/usr/local/bin`. The checkout's source
  runs in place (`PYTHONPATH=<checkout>/src`); nothing is installed or built in
  the gap. A separate venv layers on the image's installed environment
  ([`prepare_python.py --kit`](dependencies.md)). `agent_doctor` refuses a
  checkout whose locks differ from the image's and names the kit to request.
  `sh scripts/devkit/link-tools.sh` gives the checkout the `.tools/bin/task`
  and `.tools/bin/helm` that `run-task.sh` and the doctor read: it links the
  image's binaries after checking each one's sha256 against the
  `binary-sha256` of its pin, refuses a mismatch with a fixed message, and a
  rerun changes nothing. The image holds no Task archive, so for the artifact
  tests and the doctor add `--task-archive <the bundle's
  task_linux_amd64.tar.gz>`, which it checks against the pin and caches in
  `.tools/cache/`.
- <a id="gap-ci-status"></a>Gap agents read CI with
  `python3 scripts/gap/ci_status.py --wait` after a push, the GitLab
  counterpart of `gh run watch`. While a merge request is open on the
  commit, only its merge request pipeline (every lane) answers; until GitLab
  creates it the result is pending, never the branch pipeline. With no open
  merge request it uses the branch pipeline, follows the `lanes` bridge into
  the child pipeline, and prints each job and, for a failed test job, the
  failing test ids from its JUnit report, never log text. Export
  `MFR_GITLAB_URL` (`https://<gitlab host>`) and `MFR_GITLAB_PROJECT`
  (`<group>/<name>`); inside a GitLab job `CI_SERVER_URL` and
  `CI_PROJECT_PATH` win. The `read_api` token comes from
  `/etc/mfr/dev-gitlab/token` (Secret `mfr-dev-gitlab`), never argv. Exit 0
  passed (every required lane ran and passed), 1 failed, 2 pending (no
  pipeline yet, or still running at `--timeout`, default 3600 s), 3 usage,
  network or auth error, 4 `PASSED-UNVERIFIED`: every job that ran passed,
  but a selected lane has no GitLab job (printed as NOT RUN), so GitLab
  cannot verify it. A failure wins over exit 4. `--json` prints one object.

Deployment render tests require the existing Helm **4.3.0 linux-amd64** bytes
recorded in [the Helm pin](../scripts/tools/helm-pin.txt). Prepare them explicitly:

```sh
# Connected preparation; installs only under this checkout's .tools/bin.
sh scripts/tools/install-helm.sh
# Disconnected preparation; fails on missing/corrupt archive, never downloads.
sh scripts/tools/install-helm.sh --archive /approved/tools/helm-v4.3.0-linux-amd64.tar.gz
```

The installer verifies archive and binary hashes before execution and atomically
replaces the destination only after verification. The controlled Task entry
selects `.tools/bin` on PATH. For direct commands select that same directory on
PATH explicitly; the doctor hashes the actual PATH-selected Helm without running
it. Rendering uses the local chart and needs no cluster or chart repository.

A shell that runs the venv Python outside the repository's entry points (code that
imports `qdrant_client` or `fastembed` before importing `mainframe_rag`, outside
pytest) should `export ORT_DISABLE_TELEMETRY=1`: onnxruntime otherwise writes and
sends usage events that hold the interpreter's path.

New worktree: symlink `.tools` from main and set `SIM_BM25_CACHE_DIR` (the
default `bundles/` is untracked). `qa:local` supports two interpreter recipes;
both must pass the focused `tests/test_render_report.py` selection and the
runner self-test with plain `pytest`:

- the shared main `.venv` with `PYTHONPATH=<worktree>/src` (the venv is an
  editable install of main's `src`, so child processes need the worktree
  source first). Pass it through to the isolated `qa:local` environment:
  `PYTHONPATH=<worktree>/src sh scripts/tools/run-task.sh qa:local --
  --python <main>/.venv/bin/python --pass-env PYTHONPATH -- tests/...`; or
- a per-worktree `.venv` from `sh scripts/tools/run-task.sh dev:setup` (default
  `PY=python3`; the host CPython and qualified wheelhouse must be available).
  The environment then sits inside the checkout; the GitLab parity tests still
  name its installed plugins as CI does. The wheelhouse is
  `.tools/python-wheels/dev`, shared with main through the `.tools` symlink,
  so it can hold wheels the current dev lock does not select. `dev:setup`
  alone accepts them (`prepare_python.py --allow-extra-wheels`): it names them,
  installs only the selected, hash-verified wheels from a staging directory
  inside `.venv`, and never modifies that mixed wheelhouse, so a selected wheel
  it lacks is downloaded for that run only. Every other wheelhouse consumer
  refuses any wheel the current lock does not select.

`scripts/tools/check-worktree-qa.sh` runs the focused report selection under
both available recipes. Keep every run's evidence outside the worktree:
`qa:local` refuses an `--out-dir` inside it and defaults to
`$XDG_STATE_HOME/mainframe-rag/local-verify`. The ignored default `bundles/`
does not dirty the checkout; generated non-ignored variants such as
`bundles-foo/` are dirty paths, so the receipt becomes "uncommitted, not
evidence". `qa:local` never auto-selects `tests/test_local_verify.py` and
refuses it explicitly; run that file with plain `pytest` or CI.

`qa:prerequisites` runs the read-only doctor before `qa:unit` and before any
`qa:check` tools. Missing/foreign Helm fails before pytest collection. Python
must be **CPython 3.14 GIL with experimental JIT disabled**; a later minor is not
implicitly qualified. Prepared CI interpreters use
`python scripts/agent_doctor.py --python "$(command -v python)"` without creating
a local venv. Symlinks preserve virtualenv identity. GitHub unit shards run this
gate after explicit preparation; GitLab jobs run on the dev kit image and run
`scripts/devkit/link-tools.sh --task-archive "$CI_TASK_ARCHIVE"` before the
same gate.

The complete runtime/dev/build wheel profiles, offline preparation, actual
installed inventory checks and release SBOM reconciliation are owned by
[the dependency contract](dependencies.md). The unit doctor verifies the full
dev profile and editable source tree, plus Task/Helm bytes and the cached Task
archive used by artifact tests. `qa:sim`, `qa:load` and `qa:ha` run the same
inventory/tool gate plus their selected simulation prerequisites before collection.
The explicit simulation profiles read the selected Docker daemon; the default
unit profile still makes no daemon call. Prepare the approved Qdrant digest with
`sh scripts/tools/run-task.sh artifacts:qdrant` on a connected host. The image
checker resolves the approved repository digest, verifies its daemon record,
and launchers use the resulting immutable image ID with `--pull=never`. A tag
alone or an archive loaded without digest identity is insufficient. No missing
image is pulled by a verification task or a simulation fixture.

`sim` additionally verifies the exact selected `SIM_BM25_CACHE_DIR` (default
`bundles/bm25-weights`) against `bm25-weights.sha256`. An explicit empty/missing
cache never falls back. The cache must contain one Qdrant/bm25 snapshot selected
by `refs/main`, with exactly the approved files and hashes. Prepare it separately
with `artifacts:bm25`; the integration test forces FastEmbed's offline mode.
Offline GitLab names that cache with `CI_BM25_CACHE_DIR` and only verifies it.
`load` and `ha` use explicit dev hash fixtures and need no BM25 cache. An explicit
`QDRANT_SIM_URL` retains the external-server load mode; its image identity is
reported as unattested. The full sim tier still needs the local approved image
for authorization/rotation tests even with an external main server.

These checks establish prerequisites, not application acceptance or an untested
internal registry/runner's identity. GitLab's service provisioning stays runner
owned; its internal mirror must serve the approved repository digest used by each job service reference
(Qdrant for sim, gate-L1, load and the agent probes; OpenObserve for the agent probes).

Discovery, doctor and verification never provision tools. Every refusal of the
controlled entry and every non-ready doctor finding names its fix command, run
from the checkout root, with separate connected and air-gap forms where they
differ; tests assert each one and that its task, script and flags exist.

<a id="inputs"></a>
## Variables, arguments, cwd and exit codes

`local:llm`, `local:embed` and `local:rerank` forward `SERVED_NAME` to
the model launcher. Set it explicitly when `MODEL` is an immutable local
directory: the served HTTP model ID must match the gateway configuration,
not the directory basename. Nonempty CLI values override the ambient environment;
without a CLI value the existing environment and launcher default apply.


In this table, invoke each task with `sh scripts/tools/run-task.sh <task>`.
CLI `NAME=value` wins over the caller environment. Per-task environment bridges
preserve script ownership; there is no root `dotenv:` or global mode/venue.
Air-gap operator stages share one YAML environment map, resolved for each
invoked task. `common.sh` remains the input-policy owner; `airgap:dryrun`
keeps its separate fixed rehearsal inputs.

| Input | Task/example | Semantics |
|---|---|---|
| `PY` | `qa:context PY=python3.14`, `dev:*` | Default `python3`. Empty is preserved and fails; false/zero-like strings are not replaced. Explicit interpreter selection keeps preinstalled offline CI environments offline. |
| `PROFILE` | `dev:doctor PROFILE=sim` | `unit` default, `sim`, `load`, `ha` or `deploy`; `agent_doctor.py` owns diagnosis. Same empty/false/zero rule as `PY`. |
| Focused argv | `qa:unit -- tests/test_agent_context.py -q` | Replaces default `pytest tests -v` once. Empty selection retains default integration exclusion. Shell word splitting applies to this trusted developer argument tail; never use it for untrusted text. |
| `TASK_BIN` | runner tests' environment | Selects the actual pinned runner under test; default workspace binary then PATH. This test input does not override the controlled production entry. |
| `EMBED_MODE` | `eval:retrieval EMBED_MODE=vllm` | Eval-family default `hash`; script-read and scoped to the selected task. Explicit empty is preserved and fails validation. Baselines derive from effective mode; mismatch/skipped gates are not passes. |
| `VENUE` | `eval:retrieval VENUE=rc` | Eval-family default `dev`; `eval:holdout` forces `rc`. Hash/dev settings never become air-gap defaults. |
| `N`, `RESTORE`, `REPEATS`, `GOLDEN`, `OUT`, `REPORT`, `BASELINE`, `BASE`, `CURRENT`, `BENCH_REPEATS` | `eval:answers N=5` | Empty uses the documented task fallback; nonempty values pass through exactly. This preserves the former Make `$(or)` behavior. |
| `AGENT_URL` | `eval:answers AGENT_URL=http://127.0.0.1:8087` | Optional deployed HTTP target; unset/empty keeps TestClient. Nonempty CLI selection overrides ambient and passes as one exact argument. |
| `AGENT_URL`, `CONCURRENCY`, `DURATION`, `REQUEST_TIMEOUT`, `HARNESS_L3_BASELINE` | `eval:harness:l3 AGENT_URL=…` | Declared defaults (including `:8080`, `8`/`30`/`30` and mode-keyed baseline); explicit empty is preserved. |
| Optional flags (`QUERY`, `LIMIT`, …) | `local:query QUERY="text" LIMIT=5` | Unset/empty flags are omitted. Quoted positional arguments preserve spaces, Unicode and shell metacharacters as literal data. |
| Optional environment (`CORPUS_DIR`, `LOCAL_AGENT_PORT`, …) | `local:stack CORPUS_DIR=/data` | Only set, nonempty values are exported for that operation; otherwise the script default applies. |
| Secrets (`GATEWAY_MASTER_KEY`, per-leg keys) | caller environment only | Never CLI assignments or Task variables. Script-owned private handoff paths and per-start key handling are unchanged. |
| `BUDGET_PYTHON` | fixed by local launch tasks | Always the repository's `.venv/bin/python`; not caller-overridable or globally exported. |
| `WHEELHOUSE`, `PROFILE`, `PY` | `qa:deps WHEELHOUSE=/approved/dev-wheels` | On-demand refreshed-lock check. `PROFILE` must be `dev` (the only profile with the focused test runner). `WHEELHOUSE` defaults to the prepared `.tools/python-wheels/dev`; `PY` defaults to `.venv/bin/python` and is only the base interpreter for a disposable temporary venv. See [dependencies](dependencies.md). |
| Operator keys (`INTERNAL_REGISTRY`, `NAMESPACE`, …) | `airgap:deploy INTERNAL_REGISTRY=x` | No Task-side defaults. `common.sh` owns the full `OPERATOR_ENV_KEYS` list and env/file/default precedence: explicit nonempty values win, explicit empty stays unset. Every key declared by hand in `operator_keys.py` and the retired keys (refused) are bridged; a test derives them from the registry. [Site tunables](deploy.md#site-tunables) are not bridged: set them in the operator file or the environment; one given as `KEY=value` to an `airgap:*` task is refused by that task's script, never dropped (the wrapper passes the names of the variables it saw, `RUN_TASK_VARIABLE_NAMES`, and no value). See [configuration](deploy.md#configuration-contract). |

Values use environment bridges and quoted expansion, never templates reparsed
as shell commands. Included modules run at the checkout root; module evaluation
Tasks bind `PYTHONPATH=src` there. Focused test paths resolve there too.
Use `sh scripts/tools/run-task.sh --exit-code dev:doctor` when the script's
exact 0/1/2 result is required; ordinary Task failures are nonzero Task codes.
Cancellation remains a failure; existing foreground owners perform cleanup.

`qa:check` runs lint → typecheck → unit sequentially, stopping at the first
failure. Required verification has no result cache. `dev:setup` alone skips a
completed installation only when `.venv/bin/python`, `.venv/.setup-complete`
and a fresh full inventory/source check agree; failed preparation cannot create
the completion marker. Separate
concurrent setup/build processes must not share one environment/output directory.

<a id="safety"></a>
## Safety boundaries

Verification diagnoses missing dependencies; it never creates `.venv` or
installs packages. The on-demand `qa:deps` refreshed-lock check is the bounded
exception: it installs the verified dev profile only into a temporary
environment that it removes on exit, and never into `.venv` (see
[dependencies](dependencies.md)). `dev:setup` is explicit connected-host
preparation, while CI selects its prepared interpreter. Services, model calls,
baseline recording, cleanup and deployment remain explicit commands with their
existing permissions. `dev:clean` retains `*.tar*`, `.tools/` and external paths.

`airgap:dryrun` executes the existing pipeline's validation/rendering path with
fixed stand-ins for its declared inputs, including the fake Open WebUI site
inputs in `charts/mainframe-rag/ci/`, so the default-on front end renders. The
operator path keeps refusing without real site inputs. It is an executed verification;
Task `--dry` merely previews commands and cannot establish a passing gate.
Other operator inputs remain owned by `common.sh`, `deploy.sh` and `ingest.sh`.

<a id="freshness"></a>
## Artifact freshness

`artifacts:image` builds one explicit `ROLE=ingest` or `ROLE=agent` from an
already prepared `BUNDLE_DIR`. `IMAGE_NAME` and `IMAGE_TAG` are required, and
`PY` selects the CPython 3.14 GIL interpreter (default `python3`). It verifies
the target, every runtime wheel and the pinned BM25 snapshot before Docker;
missing/corrupt inputs fail without repair or download. It needs no development
venv. GitHub uses separate runner/daemon workspaces for the two roles, and
transfers verified build-input artifacts scoped to the same workflow run and
full SHA. Their names omit the attempt so a failed-image retry can reuse a
successful producer's inputs; producer retries overwrite the same name. Every
image invocation still verifies the transferred bytes, including on reruns.
`artifacts:images` retains its existing sequential preparation and local builds;
neither task authorizes building in the air gap.

`artifacts:wheelhouse` delegates to `dependency_lock.py prepare`. That owner
checks the target, interpreter, platform, lock, requirements and preparation
recipe identity, then verifies every approved wheel on every invocation.
Missing or stale identity triggers revalidation and staged preparation;
identical verified bytes are reused without downloading them again. Acquisition
and staged verification finish before existing wheel members are replaced.
Download/checksum failure preserves the previous cache and completion record.
The owner refuses symlink paths and mixed/unselected members instead of deleting
an arbitrary directory; use a new destination for a different wheel-name set.

Cooperative preparers serialize on a sibling lock. Preparation requires exclusive
operator use of the destination: wheel members are replaced individually, not
as an atomic directory snapshot for active readers. Interruption during member
publication leaves no new completion marker; retry verifies and repairs actual
content. The marker publishes last. Ordinary `wheelhouse` verification remains
read-only, ignores markers, and never acquires content. No cache marker can
substitute for complete wheel verification.

`artifacts:bm25` delegates preparation to `scripts/fetch_bm25_weights.py`.
The direct CLI uses the repository's `bm25-weights.sha256` unless a manifest
is explicitly supplied. This pin supports `Qdrant/bm25`; a different model
is refused before acquisition or destination mutation. Every preparation
verifies selected snapshot bytes independently of its completion record.
Valid bytes are reused when the record is missing or the manifest/recipe
identity changes; mtime-only changes do not invalidate them. The record is
published only after successful verification; a cache that verifies but whose
permissions forbid writing the record, with its lock file present, keeps the
record it has, and the preparation still succeeds (a read-only filesystem or a
missing lock file still ends with exit code 1). `--verify-only` remains
read-only and never imports FastEmbed or acquires files. It also checks the
optional FastEmbed metadata sidecar: malformed entries or file-size mismatches
fail verification instead of certifying a cache the offline loader cannot use.

For invalid caches, acquisition and checksum verification happen in an owned
sibling staging directory before publication touches the old cache. Download
or staged-verification failure preserves previous bytes. Preparation accepts
the selected model's Hugging Face cache layout, including internal snapshot
links to blobs, metadata and lock files. Foreign root/model members, unexpected
snapshot files, special files and external/directory symlinks are refused;
use a separate destination for a different inventory. It removes only the
selected model and its cache locks, never the caller's entire directory.
Cooperative preparers serialize through a sibling advisory lock.

Stop cache readers during explicit preparation. Publication replaces cache
members and writes the completion record last; it is not an atomic directory
swap. Interruption can leave missing members, which the next explicit
preparation revalidates and repairs. A partial directory or old stamp cannot
pass byte verification. Image builds continue to consume the same cache layout after explicit
preparation verifies the pin; this does not change model weights or inference.

Verification never uses preparation stamps. No `sources:`/`method:` fingerprints
run during discovery, and there are no remote or optional includes.

<a id="inventory"></a>
<a id="shim"></a>
<a id="shim-exit"></a>
## Older command names

Task is the canonical documented interface: no runtime Make dependency or
Task → Make delegation remains in supported workflows. The old Make → Task map
is retired and was not one-for-one: `local-jaeger`, `query-demo`, `run-agent`,
`chart` and `loadtest` changed shape or name (for example `local:openobserve:*`,
`local:query`/`local:agent`, `artifacts:chart-*`, `eval:load`). Use `--list` and
`<task> --summary`, not a copied table. Dated evidence and old signed bundles
retain their original command spelling and their own bundled interface.
Tasks added since the map are `airgap:retire-legacy`,
`artifacts:openwebui-image` and `local:openwebui:{dev-up,dev-dry-run,dev-down,acceptance}`;
they wrap `retire_legacy.sh`, `images/openwebui/Containerfile` and
`scripts/openwebui/dev.sh`/`acceptance.sh`, and take script flags after `--`.
`airgap:config` joins them: `show`/`check` over the operator-key
registry's surfaces, wrapped by `scripts/airgap/config.sh`. `airgap:qualify-tools` wraps
`scripts/airgap/qualify_tools.sh` (read-only; [tool-research qualification](eval.md#tool-research-qualification))
and takes its flags after `--`. `airgap:read-whole-probe` wraps `scripts/airgap/read_whole_probe.sh`
(read-only; [read whole](deploy.md#read-whole)) and takes `DOCUMENT=` and an optional `MEMBER=`
as Task variables.

### Retained local Helm acceptance and maintenance

`local:check -- --agent URL --trace-url URL --query '...' --followup '...'
--report /private/new-report.json` checks existing listeners with real model
requests (OpenObserve credentials from TRACE_QUERY_USER and TRACE_QUERY_PASSWORD in the
environment) and fails on non-grounded answers or incomplete streams. It neither
starts services nor proves an exact release identity. It accepts trusted
operator shell arguments, like `qa:unit`; never feed untrusted text into Task
CLI_ARGS. See [the owner runbook](local-real-corpus.md) for prerequisites,
durable evidence and the required next ordinary ingest. It is never an implicit
startup/cleanup operation.

Local model tasks (`local:llm`, `local:embed`, `local:rerank`) accept optional
`CONTAINER_NAME` as a Task argument or environment variable. The launcher passes
it as one runtime `--name` argument; a name collision fails instead of replacing
a container. Omitting it retains the existing anonymous container behavior.

### Historical hazard proof

`qa:hazards OUT=/new/evidence/directory` runs the committed candidate through
[the critical catalogue](testing.md#critical-historical-hazard-sensitivity).
Its `PY` default is `.venv/bin/python`; an explicit path selects a prepared CI
interpreter. `OUT` is required and must not exist. Both values pass as literal
arguments, including spaces. The runner performs the prerequisite check and
never installs dependencies or tools. Full and focused runs are distinguished
in the report; CI runs the full catalogue.
