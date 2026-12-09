# Testing reference

Normative test-design rules. [Live-stack](live-stack.md#verification-minimums)
owns required verification; [agent workflow](agent-workflow.md#conflicts) owns
conflict handling. Distinguish policy, implementation, acceptance and history.

Jump list: [hermetic](#unit-tests-are-hermetic) ·
[claimed-path](#tests-must-lock-the-claimed-path) ·
[shared-doubles](#shared-doubles-share-builders-pin-behavior) ·
[airgap-tier](#airgap-tier) ·
[golden](#golden-corpus-devholdout) · [sim](#simulation-tier) ·
[load](#load-tier) ·
[eval](#evaluation) · [paraphrase](#paraphrase-instrument) ·
[answers](#answer-tier) ·
[bench](#benchmarks) ·
[harness](#harness-invariants-all-harness-tiers-l1l2l3l4) · [reports](#reports)

`pytest` is the gate. `sh scripts/tools/run-task.sh qa:check` runs CI's lint scope (`ruff check` and both
`mypy` passes, listed under CI claims below) and the unit suite. Ruff runs its default rule set plus the B, SIM and RET families (`extend-select` in `pyproject.toml`).
Modules listed in the `[[tool.mypy.overrides]]` block of `pyproject.toml` are held `--strict` clean; add a module there when it goes clean.
Tests generate original PDFs at runtime
(`scripts/make_synthetic_pdf.py`). No binary fixtures in git.
CI must fail if `git ls-files` matches `.pdf` / `.pdx` / `.idx`.
Cover IBM-shaped synthetics (form number, message id, outline) **and**
generic PDFs (no outline, no form number, unknown vendor).
`test_strip_chrome_keeps_entry_lines_and_strips_only_chrome` must keep a **long** page list (≥8 pages; it uses 12). Chrome is
disabled on short docs on purpose.

## Unit tests are hermetic

GitHub CI splits the unit suite across the `unit` job matrix in
`.github/workflows/ci.yml`, which owns the shard count. The opt-in
`tests.ci_shard` pytest plugin partitions the node IDs left after ordinary
`-m`/`-k` filtering. Their
disjoint union is the original selected suite, including parametrized cases;
new tests join automatically. Every shard must pass the aggregate `test`
status, and one failure does not cancel the others. Each runner prints
its slowest 20 durations for checking balance. Equal test counts do not
guarantee equal duration; measure every shard job before claiming a speedup.

Reproduce CI shard N with that job's three `--unit-*` flags:
`sh scripts/tools/run-task.sh qa:unit -- -p tests.ci_shard --unit-shards=8 --unit-shard=N --unit-durations=tests/unit-durations.json`.
Invalid shard numbers and empty selections fail through pytest.
Without the option, local and air-gapped GitLab runs retain the full suite.

GitHub CI balances shards by recorded duration (`--unit-durations
tests/unit-durations.json`, rule in [unit-coverage](#unit-coverage)) so the
slowest shard tracks the average. Refresh the file when shard times drift
apart by more than about 15% or after large test changes; stale or missing
entries only cost balance:
`gh run download <green ci run id> -p 'evidence-unit-*' -D "$DIR"` then
`python scripts/unit_durations.py "$DIR" > tests/unit-durations.json`. After a
CI re-run the download holds several `evidence-unit-N-attempt-M` artifacts per
shard; the generator keeps only the latest attempt of each shard. Malformed
input exits 1 with one fixed message. Unlisted
(fast or new) tests weigh `default_ms` and still land in exactly one shard.
No extra pytest dependency or runtime model/service is needed.
Request-counter assertions compare the scrape before and after each request:
the metrics provider persists across lifespans, so an absolute total of one
would depend on which earlier tests ran. The metrics suite repeats requests
and requires an exact increment of one, retaining label/privacy assertions.

Do not call live Qdrant, vLLM, or the internet. Fake the client. Parse-only ingest
tests can use `--dry-run`; persistence/publication regressions must exercise the
real non-dry control path against faithful fakes so the claimed behavior runs.

- Patch `httpx2.get` / `httpx2.post` in every unit test that can reach them. Hostnames like `embed-host:9000` are live network. A test that “works because connect failed” is invalid. For scripts that also stream, patch `httpx2.stream` too — or swap the whole `httpx2` module attribute for a URL-keyed fake (the `FakeGateway` pattern in `tests/test_probe_gateway.py`: first-match-wins routes, a `(method, url, headers)` call log, canned-server failures only).
- Requesting the `monkeypatch` fixture does nothing by itself. Register every mutated env key with `monkeypatch.setenv` / `monkeypatch.delenv` **before** the code under test runs, or snapshot with `monkeypatch.setattr(os, "environ", dict(os.environ))`. Autouse fixtures must call `monkeypatch`.
- Do not mutate module-global state (routes on the global app, leftover `os.environ`) that later tests inherit.
- Remove unused fixtures and parameters when touching a test.

## Shared doubles: share builders, pin behavior

Pure builders live in `tests/fakes.py` (`make_hit`, `make_point`,
`TokenizerPostFake`, `HttpxStreamFake` + `PostResp`/`StreamResp`,
`QdrantFake`, `LegacyQdrantFake`, `EmbedderFake`, `RerankerFake`,
`PromotingRerankerFake`, `settings_kw`, `iter_golden_queries`,
`vllm_models_mock`, `embedding_mock`) and `tests/helpers_airgap.py` (`make_bin_tree`,
`run_sh`, `sign_sums`, `skopeo_stub`, `assert_pull_secret_wired`, and `system_path`, the
narrowed PATH that keeps the product's `python3` in the dev kit image).
`tests/conftest.py` re-exports the retrieval doubles as
backwards-compatible aliases — import from either, define in neither.

Behavior pins stay explicit via arguments, never subclasses. Serving
awaits only async readers: wrap a sync Qdrant double in
`ports.AsyncReaderAdapter` where a test calls async serving code directly
(`tests.fakes.batch_via_query_points` gives a double its batch call); `str` vs `ChatResult`
LLM returns lock different coercion paths (do not normalize to one);
limit-slicing, dim-16 recording, and per-file cite shapes stay local
with a comment saying why. A shared-helper change must never silently
flip a fallback pin into a success pin.

Double fidelity includes client-side defaults the production call relies
on: a Qdrant `retrieve` double returns vectors only when `with_vectors=True`
(a double that always returned them hid a missing vector
projection against every real server, and only the disposable-Qdrant lane
caught it). A double for a store that upserts must overwrite same-id points
(a duplicated manifest point reads back as the stale first,
so a pending contract looked committed in unit tests but not against a
server). Alias resolution is part of that fidelity:
`AliasQdrant` scripts `get_aliases` plus per-physical
`<physical>__completions` payloads so the gate's resolution and its metadata
read are pinned to the same generation, and `servable_representation_gate`
in `tests/conftest.py` is an explicit fixture requested by the endpoint
client fixtures — endpoint tests that monkeypatch the
retrieval/LLM seams get a servable generation while gate/refusal tests
install the real `ServingGate` with a scripted Qdrant double, and
integration-marked tests keep the real gate against the real server.
The simulation `_agent` helper models a fresh process for each client lifespan:
it constructs a real gate from that invocation's settings and restores any
caller-owned gate afterward. A preceding lifespan's TTL must not determine a
later fixture's warm-generation behavior. The HTTP reader regression seeds an
expired prior gate to prove change, repair and retirement stay bound until the
current fixture explicitly refreshes readiness.
Pure/tool tests request nothing and never import the serving application.

## Tests must lock the claimed path

If the PR claims “CLI override”, “auto-detect”, “unwrap fence”, “sandbox env”, “IPC isolation”, or “dimension recreate”, the test must still pass when the **success** path is forced with mocks.

Do not assert an outcome the fallback would also produce.

Auth-header changes pin both directions on the success leg: header sent when the key is set, header absent (not empty) when unset — the fakes capture `headers` (`TokenizerPostFake`, `HttpxStreamFake`, `FakeGateway` call log) for exactly this.

Minimum matrix for any auto-detect / resolve helper:

1. Explicit value matches a served id or basename.
2. Explicit value + multiple nonmatching ids → keep the explicit value **or** fail closed with a message. Never silently keep `load_settings()` leftovers.
3. No explicit value + exactly one served id → auto-select.
4. Connection refused / timeout → documented fallback only; hash mode requires `allow_hash_mode=True`.
5. HTTP 200 with non-JSON or missing `data` → must not raise out of the helper.

Parser / citation / fence / grounding changes need the cases that broke last time:

- Top-placed `Citations:` with no blank line after the last cite.
- `CITATIONS:` case folding.
- Parentheses noise must not become excerpt indexes (`z/OS (3.1)`).
- Unlabeled vs language-tagged fences; do not use `len > N` as a script signal.
- Out-of-bounds `[99]`.
- Retrieved-but-omitted cites are rejected: assert the actual outgoing prompt so the fixture cannot accidentally pack every hit; the tail's example cite is not evidence, and `[n]` inside a dropped thinking/extracted script fence is not promoted.
- e2e `/v1/answer` fails on zero citations or “no supporting excerpts”.
- Queried identifiers (`IEA500I`, `LFAREA`, …) must exist in the synthetic `build()` fixture, otherwise the gate cannot fail for the right reason.

IPC / worker changes: round-trip the error record through `pickle.dumps`.
Collection-dimension logic: missing, matching, and mismatched (named `dense` dict **and** single-vector schemas), including `--skip-ingest`.

## Tiers

<a id="local-verification"></a>
### Local verification (`sh scripts/tools/run-task.sh qa:local`)

With no arguments it selects from the diff against `origin/main` plus dirty
paths (`scripts/local_selection.py`), prints the selection, runs T0 (ruff and
mypy on changed files within CI's lint scope), then the tests:

- **T1:** test modules whose imports reach a changed module, tests whose string
  literals name a changed file (path, module name, or script/asset basename),
  and the context map's evidence suites for a changed boundary.
- **T2:** all unit modules except `test_ingest_publish` and the harness
  self-test (see below; the former runs only when selected),
  required when a shared test input, dependency lock or Task file changes, or
  forced with `--t2`.
- **Unmapped:** a changed `src/` or `scripts/` file with no selected test refuses
  until `--select tests/<file>` covers it; the receipt records the override.
- **Explicit:** `qa:local -- tests/<file>[::node]` runs exactly those tests.
- **Harness self-test:** `tests/test_local_verify.py` is never auto-selected
  (T1 or T2) and an explicit request is refused because it spawns nested
  `qa:local`/pytest runs with shared state; run that file with plain `pytest`
  or CI, where those invocations are isolated.

It refuses (exit 2) when the interpreter imports another tree's `src`, the run
directory is inside the repository or RAM-backed, or pytest already runs from
this tree. The environment comes from an
allowlist; `--pass-env` adds a named variable and is recorded. The receipt
(`$XDG_STATE_HOME/mainframe-rag/local-verify/<run>/receipt.json`, also home of
`TMPDIR` and basetemp) covers the selection only. A skip is incomplete, a dirty
tree is "uncommitted, not evidence", and the CI `unit_tests` lane remains the
authority for the full suite. Dynamic dispatch the static rules cannot see is
the known gap.

<a id="advisory-coverage"></a>
### Advisory branch coverage (`sh scripts/tools/run-task.sh qa:coverage`, `.github/workflows/coverage.yml`)

Runs the unit selection under `coverage` with `branch = true` over the
`mainframe_rag` package (`[tool.coverage.*]` in `pyproject.toml`; no `omit`, no
`fail_under`, modules no test imports report at 0%). It writes a terminal
summary, `coverage.json`, `coverage.xml` and the data file to `OUT`, which
defaults to `${XDG_STATE_HOME:-$HOME/.local/state}/mainframe-rag/coverage`
and is refused inside the repository. `-- tests/test_x.py -q` replaces the
default `tests -q` selection exactly as in `qa:unit`; `PYTEST_ADDOPTS` stays
unset. The workflow runs nightly, on dispatch and on changes to its own file,
uploads the reports as the `coverage-report` artifact, is not a required
status and is not an acceptance producer. It measures and does not verify: a
failing test never fails the task. Failures are listed from `junit.xml` with a
`tests failed under coverage tracing: N` line, because timing-sensitive tests
can fail under tracing overhead; the task exits non-zero only when the
measurement itself failed (no tests collected, interruption, usage or internal
error, a missing report).

What it measures: which branches of `src/mainframe_rag` executed in-process
during the unit selection. What it does not: that any behavior is correct. A
branch can run without an assertion about its outcome, and a covered branch is
not a verified one. Python subprocesses the tests spawn are traced
(`patch = ["subprocess"]`; per-process data files are written next to the
data file in `OUT` and combined before reporting), but only when the child
keeps the `COVERAGE_PROCESS_*` environment; `scripts/`, `tests/`, non-Python
processes and integration tiers are not measured. A partial selection (the `qa:coverage -- ...` form)
reports low percentages by construction. The CI `unit_tests` lane and
acceptance remain the verification authority; a percentage never substitutes
for a behavior-discriminating test or a required check. Per-package ratchets
or deltas are a maintainer decision after reviewing the baseline below.

Per-package branch coverage from `coverage.json` (package = first directory
under `src/mainframe_rag/`, top-level modules grouped as `(top level)`):

```sh
python3 -I - "$OUT/coverage.json" <<'PY'
import json, sys, collections
files = json.load(open(sys.argv[1]))["files"]
tot = collections.defaultdict(lambda: [0, 0])
for path, f in files.items():
    parts = path.split("/")[2:]  # drop src/mainframe_rag
    pkg = parts[0] if len(parts) > 1 else "(top level)"
    s = f["summary"]
    tot[pkg][0] += s["covered_branches"]
    tot[pkg][1] += s["num_branches"]
for pkg, (c, n) in sorted(tot.items(), key=lambda kv: kv[1][0] / max(kv[1][1], 1)):
    print(f"{pkg:16} {c:6}/{n:6}  {100 * c / max(n, 1):5.1f}%")
PY
```

#### Branch-coverage baseline (2026-10-17)

Run [39058640133](https://github.com/yonatan895/qdrant-pdf-rag/actions/runs/39058640133)
(`coverage.yml`) at `cb0b3f5098bb8970b885a59e7006d809fe2d9d87`;
full unit selection on one `ubuntu-latest` runner, 37 minutes, subprocesses
traced. **Overall: 4168 of 4844 branches, 86.0%** (statements 93.0%) over the
90 files of `src/mainframe_rag`. Three timing-sensitive tests failed under
tracing and passed in the unit lane, so `serve/colab_*` and `ops` figures are
slightly understated:
`tests/test_colab.py::test_fresh_http_progress_cannot_extend_absolute_deadline[slow-chunk]`,
`::test_slow_stop_upload_still_exports_artifacts_and_issues_cpu_receipt_then_next_run_works[COLAB_CPU_TRANSPORT]`
and `::test_probe_ownership_survives_timeout_or_interrupt_before_transport_ok[timeout]`.
That run also counted 53 temporary copies of `snapshot_probe.py` made by Colab
tests (0 branches); the table excludes them and `[tool.coverage.report] include`
now does too.

| Package | Files | Branches covered | Branch % | Statement % |
|---|---|---|---|---|
| `mcp` | 6 | 161 / 258 | 62.4% | 72.4% |
| `serve` | 9 | 373 / 452 | 82.5% | 92.3% |
| `feedback` | 4 | 38 / 46 | 82.6% | 94.0% |
| `eval` | 14 | 903 / 1076 | 83.9% | 89.6% |
| `retrieve` | 7 | 298 / 348 | 85.6% | 95.0% |
| `ops` | 3 | 165 / 190 | 86.8% | 94.5% |
| `ingest` | 21 | 1248 / 1400 | 89.1% | 94.6% |
| `(top level)` | 7 | 90 / 100 | 90.0% | 94.9% |
| `agent` | 17 | 803 / 880 | 91.2% | 97.4% |
| `webui` | 2 | 89 / 94 | 94.7% | 98.8% |

Ten lowest-covered modules by branch % (files with at least 10 branches), as
triage candidates only, not a target list; a low figure may mean an untested
mock or an entry point, not a defect:

| # | Module | Branches covered | Branch % | Missing |
|---|---|---|---|---|
| 1 | `mcp/mock.py` | 0 / 56 | 0.0% | 56 |
| 2 | `eval/chat.py` | 10 / 20 | 50.0% | 10 |
| 3 | `manifest.py` | 9 / 16 | 56.2% | 7 |
| 4 | `eval/load.py` | 22 / 32 | 68.8% | 10 |
| 5 | `feedback/service.py` | 7 / 10 | 70.0% | 3 |
| 6 | `serve/cli.py` | 14 / 20 | 70.0% | 6 |
| 7 | `retrieve/split.py` | 88 / 120 | 73.3% | 32 |
| 8 | `eval/statistics.py` | 9 / 12 | 75.0% | 3 |
| 9 | `mcp/knowledge.py` | 77 / 100 | 77.0% | 23 |
| 10 | `serve/colab_production.py` | 202 / 260 | 77.7% | 58 |

A per-package ratchet or delta check is deliberately not part of this baseline;
it follows the maintainer's review of these numbers.

<a id="reference-build"></a>
### Reference build (`sh scripts/build_reference.sh <site-root>/reference`, `.github/workflows/pages.yml` job `reference-build`)

The script builds the whole project site into `<site-root>`: the hand-written pages and assets of `site/`, the pages `scripts/site_build.py` generates from the repository's own files (decision index from `docs/adr/`, operator settings from `scripts/airgap/operator_keys.py`, HTTP API read as source from `src/mainframe_rag/agent/app.py` and checked against `tests/fixtures/openapi-chat-body.json`, release notes from `docs/release-notes.md`; never committed, listed in `.gitignore`), and the warnings-as-errors Sphinx reference. A missing source fails the build with a fixed message and writes no page. It ends with `site_build.py check`: every internal link, anchor and asset resolves, nothing is loaded from another origin, the site's own pages are well-formed, and each page's weight is printed. Locally, build into a scratch directory with a scratch virtual environment from the docs lock (`--require-hashes`); CI passes `site/reference` and publishes `site/`. `tests/test_site_build.py` holds the generators' rules (deterministic output, fixed failures, no environment value or issue reference on a page, the shared header and footer of the hand-written pages).

Pull requests touching `src/`, `site-src/`, the script or the workflow run the build (docs-only hash lock, about a minute; GitHub-only, not an acceptance producer). Modules are imported with third-party dependencies mocked, so module import must not read attributes of a mocked class (for example `Settings.model_fields`).

<a id="airgap-tier"></a>
### Air-gap deployment tier (`sh scripts/tools/run-task.sh airgap:dryrun`, `tests/test_airgap_*.py`, local Kind)

The canonical 5-stage deployment pipeline (`airgap:validate` -> `airgap:load` -> `airgap:deploy` -> `airgap:ingest` -> `airgap:smoke`; `airgap:pack` is the connected-host pre-step) is verified across three complementary tiers:
1. **Hermetic Test Suite (`pytest tests/test_airgap_*.py`):** Fast unit tests running without a cluster or Docker daemon. Exercises `scripts/airgap/*.sh` using real Helm for rendering and stubs for cluster mutations, `kubectl`, `oc`, and `skopeo`. Verifies pre-flight environment validation (`validate.sh`), sneakernet extraction and bootstrap (`bootstrap.sh`), pipeline orchestration (`pipeline.sh`), manifest rendering, string quoting of integers and booleans (`DENSE_DIM`, `INGEST_WORKERS`, `RERANK_ENABLED`), storage class checks (refusing NFS), OpenObserve wiring, conditional gateway Secret-reference rendering plus plaintext-key refusal and Secret verification, and fail-closed behavior on `/healthz` probe failures.
2. **CI Pre-Flight Dry-Run (`sh scripts/tools/run-task.sh airgap:dryrun`):** runs in GitHub Actions only when the `packaging` lane is selected — renders production Helm templates using test parameters, verifying that all placeholders are substituted and zero leftover `__[A-Z0-9_]+__` patterns remain.
3. **Local Cluster & E2E Rehearsal:** In local development, operators test the complete pipeline against a single-node Kind cluster and local registry container on port 5000 (`localhost:5000`). In CI, `airgap-rehearsal` runs on `main` against an ephemeral namespace in the lab OpenShift cluster, validating the real sneakernet tarball unpack, image push, StatefulSet rollout, and smoke queries.

### Golden corpus (dev/holdout)

`evals/golden.jsonl` is the dev set; `evals/holdout.jsonl` is **frozen** (sha256-pinned at `evals/holdout.jsonl.sha256`). Tune against dev only; `sh scripts/tools/run-task.sh eval:holdout` runs on release candidates only. Every eval/harness entry point defaults to the dev venue (`evals/golden.jsonl` only); the frozen holdout and the `real_manuals` collection fail closed with exit code 2 across all 8 eval and harness entry points (`scripts/eval_retrieval.py`, `mainframe_rag.eval.answers`, `mainframe_rag.eval.chat`, `scripts/harness.py`, `scripts/harness_l2.py`, `scripts/harness_l3.py`, `scripts/harness_l4.py`, `scripts/capture_pool.py`) unless `VENUE=rc` is declared in the environment (`mainframe_rag.eval.datasets`). Missing `VENUE=rc` prints `FAIL: ...` to stderr and terminates with exit 2 (`sh scripts/tools/run-task.sh eval:holdout` declares itself, harness tiers require `VENUE=rc` from the operator). Both files are mechanically verified by `sh scripts/tools/run-task.sh eval:verify-golden` (0 FAIL required; rebuild via `scripts/build_golden_corpus.py` from `evals/expert_golden_seed.jsonl` + payload mining). Entries carry `query_class` (message_id/doc_number/syntax/diagnostic/comparative/version/negative/table), `expected_behavior` (answer/abstain), `must_not_retrieve`/`must_not_message_ids` (gated hard-zero within top-5; a chunk co-carrying the query's own message id is the same documented page, not a violation — same sibling-allowance as the builder's trap assertion), `expected_page` (diagnostic), and answer-tier gold fields for the answer eval. Abstain entries carry no `expected_doc_ids` and stay out of recall/MRR denominators. Loading new vendor books (new domains/editions) triggers a re-bind: re-run `scripts/build_golden_corpus.py` (domain entries flip abstain→answer automatically when their identifiers bind), re-author for the new domains, `sh scripts/tools/run-task.sh eval:verify-golden` 0 FAIL, then re-freeze the holdout (new sha) and re-record baselines in one dedicated commit.

<a id="simulation-tier"></a>
### Simulation tier (marker `integration`, `sh scripts/tools/run-task.sh qa:sim`)

Real PDFs → real ingest into a docker Qdrant (`images.txt` pin, or `QDRANT_SIM_URL`) → agent endpoints over the real app. `scripts/mock_vllm.py` is the only stand-in. No retrieval/LLM code is monkeypatched. Docker-only, loopback-only, corpus generated at runtime. Plain `pytest` deselects it (`-m 'not integration'`). The sim lane excludes both `tests/test_load_tier.py` and `tests/test_ha_cluster.py` (`--ignore` in the Task command and the CI `sim` job); those files run only in the load lane and the `qa:ha` lane respectively, so the three lanes cover every `integration`-marked node with no overlap. The review selector adds the `simulation` lane when `tests/helpers_ingest_crash_worker.py`, `tests/helpers_publication_lifecycle.py` or `tests/helpers_builder.py` change (`SIMULATION_TEST_INPUTS`), because the sim tier is a consumer the unit suites do not fully cover. The unit tier never pulls an image: the real-nginx proxy battery `tests/test_openwebui_proxy_nginx.py` is sim-tier, the CI `sim` job prepares the `images.txt` nginx digest explicitly, the fixture starts it with `--pull=never` and fails without it, and that file and `proxy.nginx.conf` are also `SIMULATION_TEST_INPUTS`. CI `sim` job is **fail-closed**: missing docker, any skipped test, or zero passes fails the job. Fetched BM25 weights verify against `bm25-weights.sha256`. Synthetic documents must differ in **body text**, not just metadata. Never pin top-1 across potentially equal-text chunks; assert scoping + presence + within-run determinism.

<a id="load-tier"></a>
### Load tier (marker `integration`, `sh scripts/tools/run-task.sh qa:load`, PR-gated by `.github/workflows/load.yml` on agent/retrieve/ingest/mock paths; nightly on main, not per push)

The sim composition plus a real uvicorn agent (`LLM_STREAM=true`) asserting **absolute** contracts under threaded load — zero errors, zero missing `Server-Timing`, per-stream SSE integrity (tokens → exactly one `final`, no `error`), citation parity stream/search/JSON, fixed error envelopes with no leaked internals, determinism after load, abort-storm survival (complete XOR aborted per stream, one `stream_truncated` alert per abort), and a TTFT floor under a paced mock. Never cross-environment comparisons. Fail-closed like sim (no skips; agent stdout goes to a file, never a pipe — an unread pipe wedges every request under load). This lane selects only `tests/test_load_tier.py`; it is the single owner of those nodes.

A streaming chat turn (`/v1/chat`, `/v1/chat/completions`) is read by one reader in that file, which `tests/live_agent_probes.py` uses too. `: keepalive` lines and progress frames from the agent's closed vocabulary before the final chunk change no verdict. An error frame under HTTP 200 fails the test and names its code; any other line or frame fails it as malformed. A turn with no answer chunk within the request's own read timeout (the `timeout=` of each call: 30 s in the load tier; 30 s and 10 s in the probes) fails with a fixed line, whether its headers never come or its stream only sends keepalives: a keepalive resets the transport's timeout, so the reader counts the time itself. `tests/test_chat_stream_reader.py` proves this in the unit tier on streams recorded from two agents (`tests/fixtures/chat-streams-recorded.json`): one that fails before the answer with an HTTP status, and one whose streams carry keepalives, progress frames and an error frame under 200. Neither lane runs against the second agent here.

<a id="evaluation"></a>
### Eval (`sh scripts/tools/run-task.sh eval:retrieval`)

Dev golden set vs the mode-keyed baseline (auto-selected by `EMBED_MODE`; collection mismatch skips the gate with a loud warning). Golden hits are doc-level. Sim runs `test_eval_retrieval_on_synthetic_corpus`.

<a id="paraphrase-instrument"></a>
### Paraphrase instrument (`evals/paraphrase.jsonl`, `sh scripts/tools/run-task.sh eval:paraphrase`)

Operator-phrased queries whose answers exist in the synthetic corpus WITHOUT the query text near-verbatim (no-echo contract pinned hermetically in `tests/test_paraphrase.py`), over lexical-competitor docs. Separate golden set + mode-keyed baselines (`evals/baseline-paraphrase[-vllm].json`) so the main gate is untouched; corpus generated at runtime via `gate_l1.generate_synthetic_golden_corpus`, ingested into a dedicated collection. For semantic A/B work (contextual prefixes, reranker on/off, dense-prefix tuning) where the main set saturates. Not wired into CI.

<a id="answer-tier"></a>
### Answer tier (`sh scripts/tools/run-task.sh eval:answers`, live GPU stack, in-process TestClient)

/v1/answer` grounding honesty — answer entries must produce ≥1 explicit (non-inferred) validated citation and must not abstain (the agent's shared marker + shape predicate); abstain/trap entries must not be answered (zero validated citations). Gold substrings judge model phrasing and are suppressed on the canned zero-hits path. The judge never re-parses citations (the agent's validator is the single source of truth). No retries, no finish_reason checks (not in the response contract; the app alerts non-stop per request). Deterministic stratified round-robin sample (`N=24` default, `N=all` full run); reasoning sampling is not run-deterministic — structural FAILs gate, rates are trend data in the manifest.

<a id="benchmarks"></a>
### Bench (`sh scripts/tools/run-task.sh eval:bench`; `.github/workflows/bench.yml`; GitHub-only; never a PR gate)

Ingest wall/docs/s/RSS, Qdrant RAM/CPU/disk, agent latency against the pinned image. `/v1/answer` uses the mock LLM — say so in every report. `--check benchmarks/baseline.json` (RSS/disk ×1.5, latency p95 ×3; improvements never fail). Re-baseline is a dedicated PR. GitLab has no bench.

The CI workflow explicitly prepares the approved image with
`python scripts/qdrant_pin.py --prepare` before either benchmark branch. For a
local run, first use `sh scripts/tools/run-task.sh artifacts:qdrant` during
preparation. Benchmark verification consumes that prepared digest and never
pulls an image implicitly; failed preparation prevents measurement.

Bench baselines must be captured in the gate's own environment (CI runners) via the `update_baseline` dispatch with repeats ≥3 (noise floor: `--repeats N` aggregates min latency/footprint, max errors/throughput) — never a dev machine: a 24-core-local baseline gating 4-vCPU CI runs at ×3 left near-zero p95 headroom and failed on runner contention (2026-09-02). `scripts/qdrant_sim.py` and `scripts/qdrant_pin.py` have exactly one owner each — do not fork them; `sh scripts/tools/run-task.sh local:qdrant:up` is a fixed-port wrapper.

### Harness invariants (all harness tiers L1/L2/L3/L4)

1. *One gate, one baseline file, one environment*: Bench ≠ L1 ≠ L2 ≠ L3 ≠ L4. Never merge GPU numbers into the GitHub-runner bench JSON. Capture in the gate's own environment; env mismatch fails closed with a distinct error, not `p95 > ×3` — the CI bench gate checks (`cpu_count`, `qdrant_image`); the L3 harness gate checks (`cpu_count`, `embed_mode`, `qdrant_image`, `gpu_name`, `concurrency`); the L4 gate checks the reference's (`venue`, `embed_mode`, `llm_model_reasoning`).
2. *Harness PRs touching src/ are production PRs*: Justify runtime changes. Default-off for new transport/settings (`llm_stream: bool = False`). Fail-loud on fallback. Hermetic tests of the new production path, not only script helpers.
3. *Do not change response body contracts to measure*: Headers (`Server-Timing`) and logs are the probe surface; JSON schemas stay frozen.
4. *Fail-closed is the default*: Missing baseline, missing pin, missing header, unmatched join, unparseable judge, empty stream — refuse to score. Never `except: pass` then continue as success. Gate helpers must not drop earlier reasons when baseline is missing.
5. *Task dispatch is part of the contract*: Tasks must pass declared inputs to their script owner as exact argv/environment values (`--gate`, `--baseline`, `--url`); use runner-boundary evidence.
6. *Standing-red live runs are labeled as RC debt, not broken targets*.
7. *Read the last harness review before writing the next layer*.

### Layered harness (`sh scripts/tools/run-task.sh eval:harness:gate` / `eval:harness:baseline`; RC-only, GPU stack; never a PR gate, never GitLab)

L1 retrieval per class — recall@1/@5/@8 (recall@1 enters the per-class regression check only where the baseline records it; a baseline without the key reads as missing, never 0, and recall@1 is not a paired-CI primary metric), MRR@8, doc-level nDCG@8 (per-doc deduped, gains: doc +1/heading +1/page +1; never aggregate-only), trap precision absolute (one must_not violation fails; sibling allowance shared with the retrieval eval via `must_not_violations`). Gate verdict: zero P0 trap failures AND no per-class recall@1/recall@5/MRR regression beyond the baseline's `class_regression_floor` (0.05 default) AND ≥1 primary metric (recall@5, MRR) improving with a paired-bootstrap 95% CI excluding zero. Determinism is pinned: mode-keyed baselines store PER-QUERY values (retrieval is deterministic against the snapshot-pinned index — proven byte-stable), bootstrap is seeded (stdlib `random.Random`), Qdrant pin = exactly one snapshot whose server-assigned name + points count live in the baseline `_meta` (recover ≈30s per 840k points; drift-only restore by default, always by the RECORDED name; gate runs fail closed when the baseline or pin is missing — never pin live state; a drifted record run creates a NEW snapshot of the current state and prunes the old pin (re-adoption happens only under the skip path's exact fingerprint match). L2 (`sh scripts/tools/run-task.sh eval:harness:l2`; answer tier, live GPU stack, same venue rules): reuses the answer-tier eval's runner (one judging path) and adds citation precision/recall vs `expected_doc_ids` (doc-level, citations mapped to hits by exact cite-string match — the sibling `/v1/search` pool asks for the answer's `answer_hit_limit` hits (recorded as `pool_depth`), so no regex guessing; L2 must run on the L1-pinned collection — unenforced in code, operator discipline, and any citation that does not map back to the fetched pool FAILS the row — P/R over a silently-wrong join is worse than no measurement; precision averages rows with ≥1 citation while recall includes zero-cite rows at 0), a temp-0 NLI faithfulness judge over the cited excerpts (unparseable judge output is a structural FAIL; label distribution is trend data; the judge never sees citation markers), truncation rate joined from the app's `answer_alert` log lines by request_id (a missing request_id fails the row — a silent false would undercount), and `syntax_pattern` gold (authored per syntax entry in `build_golden_corpus.py`; keyword-presence by design — echo-able, so a pass means the construct was NAMED, not that valid syntax was produced; a miss is a structural FAIL). Structural fails gate the exit code; all rates are trend data (sampling is not run-deterministic). The L2 gate is standing red on known product debt (4096-window truncation, the MQ trap) until those are fixed — an RC debt signal, not a broken target; the suffix-less doc-number filter gap closed at retrieval (L2 re-run pending). L3 (`sh scripts/tools/run-task.sh eval:harness:l3` / `eval:harness:l3-baseline`; performance & latency tier, live GPU stack, same venue rules): per-stage p50/p95 latency (`embed_ms`, `qdrant_ms`, `llm_ms`, `ttft_ms`) captured from `Server-Timing` headers, Time To First Token (TTFT) via reasoning-model SSE chunk streaming on first content token (agent server must be started with `LLM_STREAM=true`, e.g. via `sh scripts/tools/run-task.sh local:agent`; default production `llm_stream=False`), and VRAM footprint via `nvidia-smi` under concurrent load (`loadtest.py`) reported as trend data. Uses dedicated mode-keyed baselines (`benchmarks/harness-l3-vllm.json` / `benchmarks/harness-l3.json`), NEVER the CI bench file `benchmarks/baseline.json`. `benchmarks/harness-l3-vllm.json` was recorded 2026-09-11 on the RC stand-in host (RTX 5060 Laptop, 24 vCPU, 8 GB); `_meta.env` pins the exact tier. The hash file `benchmarks/harness-l3.json` was recorded 2026-09-12 against `real_manuals_hash` (see `docs/eval.md`); recording a replacement is a dedicated baseline PR, never a drive-by in a random PR. Gating fails closed on env mismatch (`cpu_count`, `embed_mode`, `qdrant_image`, `gpu_name`, `concurrency`), requires 0 request errors, 0 missing `Server-Timing` headers, all baseline stages present, and p95 stage latencies within baseline limit (×3). `CONCURRENCY`/`DURATION`/`REQUEST_TIMEOUT` are Task inputs (recorded in `_meta.env`; concurrency is gated) — a slow reasoning model under load needs `REQUEST_TIMEOUT` above the 30s client default. Baselines refuse to record from broken runs (errors > 0 or missing_timings > 0).

L4 (`sh scripts/tools/run-task.sh eval:harness:l4`; same venue rules, `VENUE=rc` for the holdout/corpus)
repeats the L2 sample K times and adds the answer-relevance judge.
Structural fails, request errors, and judge-infra errors gate
unconditionally; per-metric means are gated against
`evals/harness-l4-thresholds.json` with `_meta.tolerance` (default 0.15,
calibrated to the 3-repeat sampling noise at N=24) — at/better than
the reference passes, inside the band holds and writes a human-review
queue, outside fails; the reference refuses cross-tier use (exit 2) and
records venue/embed mode/reasoning model. Recording refuses broken
measurement (request/judge errors) but records through product structural
debt — that count is stored and still gates every run. The deterministic
gate-l1/L1 checks stay the PR gate.

### Reports

`python -m mainframe_rag.eval.reports` (`sh scripts/tools/run-task.sh eval:report` / `eval:html` / `eval:compare` / `eval:bench-report` / `eval:bench-html` / `eval:bench-compare`). `scripts/query_demo.py` (`sh scripts/tools/run-task.sh local:query`, `sh scripts/tools/run-task.sh local:ask`) is inspection, not a substitute for eval.

<a id="evidence-design"></a>
## Counterexamples, evidence and consolidation

**Policy authority:** required commands and merge evidence are in
[live-stack](live-stack.md#verification-minimums).

**CI claims discipline:** A documented merge obligation is not automatically
enforced CI: do not claim checks are automated in CI unless implemented.
PR CI enforces deterministic lint and type checking (`ci.yml` `lint` job running
`ruff check src tests` plus the `CI_LINT_SCRIPTS` list in `taskfiles/quality.yml`, `mypy src`, and `mypy --follow-imports=silent` over the same scripts), safe PR concurrency cancellation, and profile-selected
review environments with runtime manifests (`candidate-manifest.json`). The reviewer job gates its
machine-readable result with `scripts/review_tooling.py validate-review --require-payload
--check-git`: a missing, malformed, or mis-attributed payload fails the job, while a valid
`changes_required` verdict remains a successful review execution. Candidate acceptance summaries
(`scripts/review_tooling.py summarize-acceptance`) are implemented and unit-tested but are not yet
wired as a required check or an always-scheduled PR workflow; that gating must not be claimed
as enforcement until the maintainer configures the check.

**Review profile selection:** `scripts/review_tooling.py profile` is the executable projection of
[verification minimums](live-stack.md#verification-minimums), not a second policy language. It maps
changed paths to the categories `prose`, `tooling`, `tests`, `deploy`, `storage`, `http`, and
`tracing`; cross-layer unions select `full`. `deploy` covers the packaging/deployment/defaults
surfaces (Containerfiles, first-party Helm templates, `pyproject.toml`, lockfiles,
`scripts/airgap/`, air-gap shell tests) without heavy services. Unmapped paths and unreadable or
empty diffs fail
closed to `full`, so an ambiguous executable change is never reviewed as docs-only. The profile
selects the reviewer environment and the acceptance lanes; it does not waive any required evidence.
Without a PR (for example in the offline GitLab mirror), preview it with
`python3 scripts/review_tooling.py profile --files <changed paths> --out <file outside the repo>`:
it prints the profile, and the manifest lists `required_lanes`.

**Resource boundaries & invariant protection:** Prose/docs and test/tooling PRs
must respect their resource boundary and avoid starting heavy services (GPU, Qdrant,
model gateways, OpenObserve). Documentation or tooling changes cannot silently waive,
alter, or bypass core data invariants (UUID5 chunk keys, 4-type vocabulary, residue
audit, fail-closed contracts).

For a claimed invariant, retain an independent expected outcome. Ask what wrong
implementation could pass the local assertion, then test that boundary. Metadata
counts/digests can prove only the membership and semantics their assertions
actually cover. Apply missing/corrupt data, interruption, retry, concurrent
readers/writers, warm caches, rollback and configuration cases where relevant;
record why exclusions do not affect the contract.

### A. Producer-to-consumer round trips

For a transported identifier or configuration value, use the actual producer and inspect the actual consumer artifact:

```text
source_rev_key(... multi-word product ...)
  -> documented operator input
  -> actual launcher/render path
  -> parsed YAML args
  -> backend selector against synthetic approved inventory
```

Assert exact value and argument count, not substring presence or YAML parseability alone. Keep an independent expected result; do not call the changed serializer on both sides of the assertion. Include a domain boundary that differs from the comfortable happy-path fixture, such as internal whitespace or an actual delimiter. No real private source is needed.

A reviewer cannot narrow the supported domain to the current sample corpus merely because the producer's broader inputs expose a defect. Either preserve the contract or obtain an explicit authorized compatibility decision with truthful documentation.

### B. One action after successful cleanup

For a lifecycle change, add or identify a retained sequence test such as:

```text
publish -> force repair -> successful swap -> sidecar cleanup
        -> ordinary identical run -> another identical run
```

Assert stable logical identity, exact retained membership, and the absence of unnecessary mutations/embedding/allocation. Do not turn this into a timing benchmark when counters/read-only assertions answer the question. A crash-before-cleanup test is separate evidence, not a substitute. Preserve meaningful existing crash/retry/rollback tests without multiplying them across unrelated transports/models.

The bounded publication traces in `test_ingest_publish.py` use a small,
independent document-content model shared with representative real-server
traces in `test_integration_sim.py`. They enumerate all six orderings of
changed-source publication, forced repair and whole-document retirement,
with interruption immediately before or after the second cutover. Each trace
checks literal live text/membership, completion targets, exact retained
IDs/payloads/vectors/controls, identical retry after interruption, two ordinary
runs after each successful operation, and explicit retained rollback/roll-forward
followed by an ordinary run. The model changes expected published membership
only at cutover; it does not call product fingerprints or coverage helpers.

The real-server warm-reader test in `test_integration_sim.py` pauses the actual
async Qdrant query after HTTP generation admission. While it waits, ordinary
source replacement, forced repair or explicit document retirement publishes a
successor. The released request and the warm cache must return the old literal
text; fresh readiness revalidation must refuse missing successor controls,
recover after exact control restoration and read the successor. Reader revalidation after
rollback returns the retained text without restarting the agent. Actual
payload/vector/control equality and recorded physical query targets complement
the HTTP assertions; the alias itself must never reach the query method.

This is bounded current-format, single-writer lifecycle evidence. Pinned
physical reads establish retained content, not shared reader leases or global
drain. These traces do not qualify automatic GC, unknown legacy formats,
distributed snapshot restore, entitlement/revocation, real-model quality or
production failure domains; those retain their separate acceptance owners.

The process-death matrix in `test_integration_sim.py` runs a separate publisher
against pinned Qdrant and terminates it after acknowledged sidecar, corpus/control
clone, re-key, pending/committed manifest, completion invalidation, revision delete,
point upsert, completion, progress, removal, receipt,
cutover, partial retirement-inventory and cleanup boundaries. Test-only wrappers
call the real operation before `os._exit`; no product fault switches or replacement
storage results are used. Retry must publish the recorded build, preserve the
retained corpus/control pair, match independently specified literal membership,
and leave two subsequent ordinary runs stable. A stopped live publisher also
holds the actual target lock while a second process is refused; killing the owner
must allow recovery. Tests own and clean up their process groups, including pool
workers. This qualifies publisher process death on one host with a shared progress
directory, not power-loss durability, multi-host exclusion or distributed restore.

The canonical-launcher cases in `test_ha_cluster.py` render through the real
`airgap:ingest` Task, operator script and Helm chart, then execute the ingest
image's module entrypoint with the emitted Job arguments and environment. An owned
three-peer pinned Qdrant cluster exercises a fresh 6/3/2 publication, missing and
duplicate direct-peer refusal, recovery of the recorded candidate, and two ordinary
reruns. Each peer must expose exact literal corpus membership, paired committed
controls, the same physical alias target and the actual 6/3/2 collection policy.
Only lab service/mount addresses and explicit deterministic hash computation are
adapted for local execution; rendered production configuration contains no hash
mode. This closes the launcher/CLI/storage handoff, not image packaging, Kubernetes
scheduling, Secret delivery, real-model quality or physical-worker qualification.

### C. Equivalent validation; explicit emission/commit boundaries

Use a compact table for buffered/streaming or sync/async paths that implement the same validation rule. Include an error that coexists with a success-shaped field, wrong field types, and a healthy control. Expected verdicts must be independently specified.

Track distinctions that drive recovery or publication:

```text
received != validated != emitted
built != verified != published
source identity != stored-content verification
```

For streaming recovery, assert yielded events and fallback-call counts through the actual iterator. For storage, inspect actual records and protected operations. A flag saying `complete` or a test named `parity` is not itself proof of the corresponding behavior.

<a id="test-admission"></a>
### D. Admitting, changing and removing tests

A test earns its place:

1. **Owner first.** Extend the test that owns the guarantee (owner contract;
   the live contract-to-owner index is the [context map](agent-workflow.md#context-map)
   plus the owner docs). The
   [2026-10-16 ledger](records/2026-10-16-test-justification-ledger.md) is a
   historical snapshot recoverable from git, not an index of the current suite.
   Add a test or file only when none exists, and say so. Exploratory and
   review-round cases keep only distinct behavior, in the owning suite, never
   in files named after an agent or round.
2. **Prove it.** Name the line it protects and show it fails when that line is
   mutated; a test that survives, or names no line, protects nothing. Note
   equivalent mutants.
3. **Contract at the public boundary.** Derive cases from the owner section;
   assert what callers see (stable codes, not message text; exit codes; stored
   content). One parametrized case per equivalence class plus real boundaries,
   never looped; every new handler, branch and error shape gets a
   reachable case. Parser inputs cover empty, multi-digit, wrapped (quotes,
   blockquotes, backticks, parentheses, bold, links, angle brackets), inline,
   top-placed, missing-blank-line and case-folded forms where meaningful.
4. **Deletion is a coverage event.** Map `old case → retained behavior and
   owner` or justify retiring an implementation-only pin, and re-cover or
   justify each newly uncovered line (advisory). Never delete or weaken a
   failing product test to get green; removing a forbidden-behavior pin needs contract
   authority.
5. **No suites for test tools.** Mocks and simulators are proven by the lanes
   using them; check one directly only when a gate verdict depends on it
   unnoticed. Fakes keep real projection, capability, overwrite, filtering and
   alias semantics (absent batch capability differs from raising), without
   normalized return shapes or a universal fake framework ([shared doubles](#shared-doubles-share-builders-pin-behavior)).
6. **Findings name the owning test to extend.**
7. **Property tests** (Hypothesis, dev profile only) sit in the parser's own suite
   with `derandomize=True, database=None`, a stated example budget and a
   justified `deadline`; a found counterexample is kept as an `@example`.

Homes: completion/publication/representation/serving suites own those
boundaries; API/chat/stream suites own adapters; air-gap shell suites own
configuration precedence and both render paths. Read-only contracts assert no
writes. Context-tool tests use temporary trees and mocked subprocesses. Evidence
follows [review and handoff](agent-workflow.md#review-handoff); historical
green runs are not current evidence.

<a id="executable-specs"></a>
### E. Executable specs

`tests/specs/` holds explicit-state models of hidden state machines, checked
exhaustively and against real-code traces; its `__init__.py` owns the practice. A change
to a modelled machine updates its model, Broken flags and tests in the same PR;
a violation the model finds on main is reported, not fixed in the model. Broken
flags and expected violations describe the defect and its fix in words; issue,
PR and commit references go in the PR body only.

<a id="helm-coverage"></a>
## Helm deployment coverage

`tests/test_helm_chart_contracts.py` uses real Helm and independent expected
values. `tests/helpers_helm.py` supplies only synthetic inputs and rendering
helpers; it does not derive expectations from chart source. The retired
migration oracle is not a supported deployment path. Historical signed
releases continue to use their own bundled scripts.

| Retired comparison or implementation pin | Retained behavior owner |
|---|---|
| Agent inventory and base parity | `test_base_contract_with_independent_controls`: inventory, complete typed environment, credentials, image, probes, ports, resources and defaults |
| Gateway keys, pull Secret, service name, nondefault namespace/registry/rerank | Corresponding chart contract cases plus `test_map_values.py` and deploy/ingest producer round trips |
| Gateway CA patch structure and old/new parity | `test_gateway_ca.py`: rendered app-only mounts, excluded OAuth/OpenObserve containers, bad/absent names, API/key preflight and operator precedence |
| OAuth overlay and Route parity | `test_route_oauth_contract`: redirect reference, sidecar args, Secret volumes, ports, certificate annotation, reencrypt policy, timeout and off state |
| OpenObserve backend | `test_openobserve_backend_contract`: image, probes, ports, resource limits, volume mounts, storage and egress policy; identity checks in `test_openshift_identities.py` |
| ServiceMonitor parity | `test_servicemonitor_contract`: selector, HTTP port/path, interval, timeout and disabled state |
| Ingest and maintenance parity | `test_ingest_job_contract_normal`, `test_ingest_job_contract_maintenance_with_tricky_revision`: complete typed environment, writer key, resources, read-only corpus, scratch, exact argument arrays and per-leg Secret references |
| Feedback service | `test_helm_chart_contracts.py::test_feedback_*`: default-off byte identity, exact pod env/command/probes/resources, kept claim, agent-only policy semantics, monitor, schema and NetworkPolicy refusals; the hardening and read-only-roots tests cover every workload kind including the StatefulSet. Operator path: `test_map_values.py`, `test_airgap_validate_sh.py`, `test_airgap_deploy_sh.py` (next ordinary deploy, disable then re-enable, protected Route, rollout and image identity), `test_check_pod_images.py` |
| Feedback export/import | `test_feedback_exchange.py`: records via the real service; byte-identical export-import-export and sha256; next ordinary operations and purge after import; conflict refusal leaves the target unchanged, `--keep-existing`, rating newest-wins/tie; tamper matrix with no sentinel text in output; 0600/`O_EXCL`/git/tty refusals; `mode=ro` URI, failing writes, an unblocked concurrent writer, store released before output and a truncating purge afterwards; `import` refused while a subprocess holds the store |
| Feedback report | `test_feedback_report.py`: hand-keyed counts from a generated export; a sentinel in every text field and in a non-allow-listed telemetry key never reaches md/json/stdout; determinism and 0600; closed vocabularies pinned to their owners, capped identity labels; empty/unrated/stale/queue bound; the import tamper codes; input/output path refusals (permissions, `O_EXCL`, symlink, git work tree); stdin subprocess. Task: `test_taskfile_contracts.py::test_feedback_report_task_*` |
| z/OS FTP bridge and the docs Pipe's audit-tag inputs | `test_helm_chart_contracts.py` `test_zos_*`: default-off identity, exact workload, Secret references, kubelet expansion of the allowlist, the bridge policy, Open WebUI's `RAG_ZOS_AUDIT_*`, the ADR-0012 refusals. Operator path: `test_map_values.py` `test_zos_*` (with the mapper-to-helm-to-bridge round trip and the rule pins against `mcp/bridge.py`), `test_airgap_operator_config.py`, `test_airgap_validate_sh.py`, `test_airgap_deploy_sh.py`, `test_check_pod_images.py`. Kind: `test_openwebui_acceptance.py` zos-read phase ([lane](openwebui-dev.md#zos-read-lane)) |
| Splunk gateway and Open WebUI team-tool registration | `test_helm_chart_contracts.py` `test_team_tools_*`, `test_splunk_gateway_*`, `test_open_webui_*`, `test_oidc_mode_*`, `test_tool_server_*`, `test_the_shipped_example_configuration_fits_the_chart`: default-off identity, exact workload, Secret references, the bearer key's kubelet expansion into `TOOL_SERVER_CONNECTIONS`, grants, policies, refusals. Operator path: `test_map_values.py`, `test_airgap_operator_config.py`, `test_airgap_validate_sh.py`, `test_airgap_deploy_sh.py`, `test_check_pod_images.py` |
| Schema, no hooks/Qdrant ownership, numeric SHA, retained PVC, positive operator ranges | Retained chart contract tests; source/template inventory assertions accompany successful real renders |
| Four deploy overlay-source pins (Qdrant key, revision token, gateway comment block, endpoint-order token) | Rendered chart contracts and launcher's mutation/refusal/round-trip tests; token spellings and comment layout have no runtime contract |
| Three ingest overlay-source pins (Qdrant key, policy placeholders, gateway comment block) | Explicit Job contracts and `test_airgap_ingest_sh.py` policy, key-refusal and model/key rendering cases |
| Direct hash-only `openshift-e2e` workflow | Existing published-bundle `airgap-rehearsal`: same two original synthetic PDFs, outline-message and generic widget expected-substring searches, Qdrant/agent readiness and explicit ingestion; HTTP mock computation replaces the redundant hash-only lane |
| Deploy's per-feature foreign-object refusals (OpenObserve, Splunk and GitLab gateways, z/OS bridge) | `test_foreign_feedback_objects_are_refused_before_any_mutation`: one release-name refusal for every object |
| Deploy's per-feature adoption and unlisted-name runs (OpenObserve, Splunk, feedback) | `test_next_deploy_adopts_every_object_the_full_render_created`, `test_next_ordinary_deploy_adopts_every_owned_gitlab_gateway_object`, `test_ownership_refusal_names_only_a_valid_identity_and_never_values` |
| Deploy runs of one-line switches and chat follow-up inputs, an external collector, condense with anchor, OIDC mode without roles | `test_map_values.py` and `test_helm_chart_contracts.py` per key (`*_oidc_mode_*_without_approved_roles_or_a_group`); env beats file: `test_model_budget_operator_precedence_reaches_rendered_pod`; collector: `test_tracing_on_deploys_openobserve_and_off_removes_it` |
| Mapper refusals repeated through deploy.sh and validate.sh (deadline, research budget, sizing, feedback, network-policy list, gateway and Open WebUI selections) | `test_map_values.py` refusal tables; each stage keeps one wiring case; refusal then the next ordinary deploy: `test_invalid_tool_research_selection_fails_before_any_mutation` |
| Validate/deploy parity for three missing Secret keys | Parity `[app-ownership]`, `[gateway-leg-key]` (same stage); the deploy missing-key tests |
| Repeated spellings or sources of one parser arm (dry-run values, retired keys, console switch, sizing source, accepted deadlines, budgets and trace endpoints) | Kept cases; `test_validate_refuses_a_d53595e_shaped_env_listing_exactly_the_retired_keys`, `test_validate_clean_exits_zero`, `test_validate_tracing_off_deploys_no_trace_backend_and_explicit_collector_passes_through` |
| Deploy repeats of one branch (manuals-search deadlines, no team gateway, Team-model key without a shared key, budget and request-argument sources) | Kept cases; `test_the_operator_lanes_tool_research_airgap_env_deploys_reads_and_both_switches`, `test_missing_gitlab_gateway_secret_key_blocks_before_mutation`, `test_airgap_operator_config.py` |
| prove: rollout in progress, failed or superseded revision, volume-source change, two listing forms | Kept cases with the same refusal lines and branches |
| pack: off-pin ingest base, external mount and digest forms, unstaged change, licence digest or dependency change, removed package; load: a docker-archive value; ingest: success-path log stream, lower-case `true` | `test_dependency_lock.py`, `test_devkit_key.py`, `test_license_inventory.py`, `test_load_refuses_a_signed_manifest_the_release_reader_refuses`, `test_ingest_replacement_waits_for_prior_writer`; kept cases |
| pack oauth-proxy member pin (retired console, ADR-0018) | `test_pack_success_builds_verified_tarball`, `test_pack_refuses_a_re_added_oauth_proxy_pin_before_any_copy` |

The byte-for-byte parsed backend config comparison is narrowed to its storage,
receiver, exporter and pipeline contracts. Log verbosity and mapping layout
are implementation details; their current values are unchanged. Lifecycle
scripts separately exercise live adoption, upgrade/failure/rollback, readiness
and retained storage. Render tests cannot establish OpenShift admission or
internal GitLab/Quay/site qualification; missing runs stay explicit in PR evidence.

### Critical historical hazard sensitivity

`tests/hazards/critical.json` maps ten existing historical regressions to concrete
wrong implementations: omitted vector projection, append-only same-ID fake
upsert, unmarked residue, destructive repair of a serving target, scope-losing
fallback, invented terminal finish, counting the wrong final prompt order,
using a later non-user turn, dropping an explicit operator false, and executing
a new bundle through an old workspace. The same-ID mutation changes the faithful
boundary fake, preserving the independent lifecycle assertions. The other
mutations change source only inside the isolated copy. Exact-reference and
revocation cases stay out of the catalogue until their product contract is implemented.

After explicit environment/tool preparation, run:

```sh
sh scripts/tools/run-task.sh qa:hazards OUT=/tmp/critical-hazards-candidate
```

The runner requires committed tracked changes and the prepared doctor gate,
extracts that exact HEAD independently for each baseline and mutant, and runs
both against pristine candidate bytes (only the mutant gets the approved edit).
Each invocation has private temporary, XDG cache and Python bytecode directories;
inherited `PYTEST_ADDOPTS` cannot narrow the selected witness. Changes to any
snapshot file present at launch invalidate the result and are recorded by path.
The runner is a hermetic-test harness, not a sandbox for hostile tests writing
arbitrary external paths or escaping their process session.

On supported Linux runners, each pytest invocation owns a new session/process
group. The runner temporarily adopts orphan descendants as a child subreaper,
terminates only its owned group (one-second TERM grace, then up to two seconds
after KILL), and reaps/drains it before advancing. The existing 90-second test
deadline is unchanged; timeout, surviving descendants or unproved cleanup never
count as a kill. Partial output is retained even on timeout. Failed cleanup
aborts the runner and preserves scratch inputs; a later ordinary test is not
started against potentially live writers. The baseline must
pass; an unapplied mutation, compile/import/setup error, timeout, skipped/zero
tests, wrong test or unrelated assertion is not a kill. Only the selected
behavioral assertion failing counts. Mutations never edit the working source,
install dependencies, launch services or rewrite expected results.

The output directory must be new. It contains the candidate SHA, runner/catalogue
hashes, expected tests/assertions, exit codes, observed classification, XML and
logs. `--hazard ID` supports focused diagnosis but marks the report as a partial
catalogue; it cannot prove the complete catalogue gate. Every selected hazard must be
killed by its intended assertion. A surviving non-equivalent mutation blocks
that claim; fix the owning regression or implementation in its existing suite
instead of weakening the catalogue. An interrupted/incomplete report is not a
pass. This narrow catalogue establishes sensitivity to the named historical
counterexamples, not immunity to all faults or a global coverage percentage.

Offline GitLab runs the unit suite as four `parallel` jobs: tests/ci_shard.py
splits the eligible collection with the same duration-balanced layout GitHub
uses for its eight shards, and `tests/test_ci_gitlab_parity.py` proves on a
real collection that the four shards are disjoint and complete and load only
GitHub's producer plugins. Its probe names a module installed in the
interpreter's site-packages and reports any other module under the checkout by
path, so the proof holds with a worktree's own `.venv` and still reports a
plugin that loads only from the checkout. It runs the sim tier against the mirrored Qdrant
service. Every shard and sim reject skipped and xfailed tests
through their JUnit report, and sim omits only `tests/test_qdrant_auth.py` and
`tests/test_openwebui_proxy_nginx.py`, which need a local Docker daemon. Its
`load` job runs `qa:load` against the same mirrored Qdrant service
(`QDRANT_SIM_URL`), and its `agent-probes` job runs
`tests/live_agent_probes.py` with a mirrored OpenObserve as a second service
(`OPENOBSERVE_PROBE_URL`; the suite reads the service's root user from the
`ZO_ROOT_USER_*` job variables and never falls back to Docker or skips). Both
reject skipped and xfailed tests through their JUnit report, refuse an ambient
`PYTEST_ADDOPTS` or `PYTEST_PLUGINS` as the unit lane does, and pass only when
the report holds exactly the tests their selection collects:
`check_junit_clean.py --selection` collects it in a fresh pytest that inherits
neither variable. The probe gate also requires the named witnesses of
GitHub's acceptance (`--witnesses=agent_probes`, the same
`require_witnesses` in `scripts/acceptance_evidence.py`). The
kit image has no dash, so the dash cases of the job-step shell proofs are
collected only where dash exists and always on GitHub
(`tests/helpers_posix_shells.py`). Merge
request and tag pipelines run every lane; branch pipelines run the lanes the
`scripts/review_tooling.py` classifier selects, as a child pipeline
(`scripts/gitlab_lanes.py`).

The GitHub `hazards` job and offline GitLab `hazards` job run the full catalogue
and retain its synthetic evidence. The scheduled acceptance consumer requires it
when selected.

<a id="native-ci-execution-evidence"></a>
## Native CI execution evidence

PR CI runs on the merge ref, not the PR head. GitHub builds that ref on the
base tip it last merged, which can differ from the payload's `base.sha`.
`ci_evidence.py` `identity()` requires two parents with the event head second,
else it fails with `checkout does not bind the event head`. It records the first
parent as `base_sha` and the payload base as `event_base_sha`. Acceptance alone
judges currentness: a merge on any base other than the live default-branch tip is stale.

Jobs pin `ubuntu-26.04` and CPython 3.14.8, the patch of the `python-314-minimal`
image in `images.txt`. Only `runner-canary` (ci.yml) follows `ubuntu-latest`;
it is `continue-on-error` and must never be a required check.

The existing review-tooling suite owns candidate selection, CI invocation and
native receipt regression cases. It exercises real temporary Git merge histories,
child processes, and independently specified native API records and ZIP bytes. It rejects wrong producer/run/attempt/candidate identities, empty, skipped or
xfail test reports, changed raw results, unsafe ZIP entries, and incomplete
pagination. These local cases establish parser and attribution behavior, not a deployed
acceptance check, human review, or merge-rule enforcement; real PR trials do.

The consumer cases also execute file pagination with both rename paths. Legacy
review-parser tests retain optional diagnostic compatibility; native technical
verification ignores human comments and draft state. Publication tests
require pending before collection and failure after a failed currentness recheck.
A controlled curl stub executes the GitLab report shell and verifies literal-body
POST behavior. The posted GitHub report belongs to the native PR trial: compare the posted
check with read-only `python -m scripts.acceptance --repository OWNER/REPO --pr N`;
source inspection alone does not prove it.

The publisher's independent API reads compare candidate producer/policy bytes
with approved base bytes, rather than believing receipt hashes. Tests also
exercise a candidate producer that claims the original digest. This establishes
that particular refusal, not immunity to arbitrary malicious candidate code or
proof that candidate-authored tests are sufficient independent review.

The acceptance normalizer additionally checks the contents of the critical
hazard report against the approved catalogue: complete membership, candidate and
runner identity, exact mutation/test/assertion, successful baselines and intended
behavioral kills. Hash-valid empty/partial/duplicate/surviving reports are negative
cases. The consumer independently reads candidate Task dispatch and challenge
policy bytes; a candidate cannot replace those inputs and merely claim their
approved hashes. Changes to verifier implementation inputs require the maintainer's
[exact-candidate decision](acceptance.md#verifier-update-decision).
Tests must cover actual producer-to-consumer decision artifacts, exact SHA/hash
binding, native workflow/job/attempt/actor provenance, revocation and newer failed
or pending decisions, plus a second currentness check before publication. An
approved verifier with missing, failing, cancelled or skipped required native
jobs still fails acceptance. Selector updates additionally exercise the actual
decision-artifact to native-receipt round-trip: approved candidate selector
digests are accepted as provenance, old or unapproved digests are rejected, and
candidate selector code is never executed by the consumer. The acceptance lane
set still comes from the approved base, including missing semantic requirements
that the candidate might remove. Missing/stale/revoked decisions fail closed.
Hazard-catalogue changes remain excluded. A successful decision records trust
in bytes, not passing tests, adoption of proposed selection rules or permission
to merge.


<a id="unit-coverage"></a>
### Required unit collection and shard union

Native unit receipts use `ci_evidence.py` with the `unit` job's shard flags, not an arbitrary
pytest command. `unit_evidence.run_shard` starts an independent collect-only
pytest process over `tests`, then a fresh execution process. Both explicitly
load pinned pytest/AnyIO plus `tests.ci_shard`; ambient `PYTEST_ADDOPTS` and
`PYTEST_PLUGINS` are refused and plugin auto-loading is disabled. Other plugin
registrations are rejected. Local opt-in sharding without evidence keeps its
existing selection behavior and does not qualify as native coverage evidence.

The producer and approved-main consumer support the layouts that
`unit_producers` in `scripts/acceptance_evidence.py` accepts. The consumer
derives the expected job names and total from the independently approved
`ci.yml` bytes, never a receipt-supplied count. Only a literal, complete
matrix qualifies; missing, duplicated, mixed or partial shards cannot. Local
opt-in sharding defaults to two shards; ordinary unsharded local/GitLab
execution is unchanged.

Shard assignment has two rules, both accepted by the consumer. The original
rule is `sorted(eligible)[shard - 1::shards]` (a proof without a `rule` key).
The balanced rule (`--unit-durations FILE`, `lpt-durations-v1`) sorts nodes by
recorded milliseconds descending, ties by node id, and gives each to the
lightest shard, ties by lowest shard; unknown nodes weigh the file's
`default_ms`. The proof embeds the durations text and its sha256, and
`validate` recomputes the assignment from that text; `validate_union` requires
one rule across shards and the exact partition of the eligible nodes. Durations
only choose where a test runs, never whether it runs, so they are not a trusted
input: a wrong file costs balance, not coverage.

The critical-hazard runner keeps a baseline and its mutation sequential, but
GitHub selects four independent processes for separate pairs (`qa:hazards
WORKERS=4`). Each process owns pristine source copies, private temporary/cache
paths and its Linux subreaper/process group; workers are not threads and are
not reused across pairs. The ordinary default stays serial. The complete
catalogue, intended behavioral-kill requirement and native receipt schema stay
unchanged; failed baselines, surviving mutations, drift or leaked descendants
still fail the lane. Results retain catalogue order regardless of completion
order. Active workers finish before the parent releases scratch state.

The trusted collection wrapper observes all parametrized node IDs before
filtering, refuses hook-driven removal/duplication/marker changes, and derives
the eligible set by excluding only `integration` markers. Execution takes the
sorted eligible IDs at indexes `shard - 1::shards`. The final collection and actual
call reports must agree with that selection. Passing subtests belong to their
parent case; failure/skip/error checks still inspect the actual JUnit records.
Each JUnit case carries one base64-encoded UTF-8 node ID property, preserving
literal whitespace and delimiters without ambiguous name reconstruction.

The data-only consumer compares each execution against its independently
collected eligible set and raw JUnit, then checks that all required shards report the
same collection and have a disjoint, complete union. It does not hardcode a
historical test count. Added tests join the collection automatically. It also
reads actual candidate bytes for the selector, pytest configuration, root
conftest, lock/preparation inputs and coverage producer against approved main or
an exact-candidate verifier decision; receipt-supplied hashes alone cannot
establish those inputs. Verifier approval does not waive coverage validation. Effective discovery
settings, loaded plugin classes and locked pytest/pluggy/AnyIO versions are
recorded. Configuration changes, new conftest/plugin hooks, or selector changes
need explicit review before approved-main consumers trust them. The publisher
never executes candidate collection code itself.

Regressions retain the eight-case canary counterexample (six failing cases must
remain visible across ordinary shards), reject config/environment narrowing and
collection-hook drops/duplicates, and prove newly added tests, intentional
integration exclusion, cross-shard duplication rejection and literal node-ID
round trips. Hash-valid, same-count XML substitutions are rejected. This proves
collection/execution coverage under the approved producer, not the adequacy of
test assertions or isolation from arbitrary malicious candidate code.
