# ADR-0019: Retire the Colab G4 pipeline

- **Status:** accepted (maintainer, 2026-12-03), with decisions D1 to D5
  decided as recommended (see "Maintainer decisions"). One gate is open: the
  snapshot export of D3 precedes removal step 3.
  Accepting it deletes nothing: the Colab lane stays in the tree, and
  [`docs/colab-playground.md`](../colab-playground.md) describes it, until
  each removal step ships. Accepting it does end one obligation at once (D1):
  a change to a source the Colab production admission digests no longer
  carries a rebuild note or a rebuild. It amends no other ADR, changes no
  default, no identity, no chart and no root rule.
- **Context:** The Colab lane rents one GPU session and drives it from the
  development host: a controller, a remote runtime, serving profiles, a
  production admission with a corpus census, four Verifier-owned tasks and a
  707-line runbook. The maintainer's direction of 2026-12-03 is to rethink it:
  the orchestration is large, it takes test time, and it is barely used.
  - **Use.** The last full answer evaluations on the lane ran in
    mid-October. The last corpus builds were the rules `ced400a7` build of
    2026-10-22 and the later rules `6930569f` re-embed. That corpus was last
    checked live on 2026-11-19, as retained data on Kind. No measured session
    has run since.
  - **Transfer.** The lane cannot host the site's reasoning model. Its answer
    numbers come from a smaller stand-in and do not transfer to the site.
    Gold generation moved to the site pod by maintainer decision, and the dev
    golden set is saturated at document level.
  - **Size.** 17 Colab-named files, 13,332 lines: 3,705 in `scripts/`,
    1,781 in `src/mainframe_rag/serve/`, 7,139 in `tests/` and the runbook.
    Since 2026-11-01 the controller took 17 commits and its test module 26,
    with no measured session to use them.
  - **Unit lane.** In the unit shards of the green run on main of 2026-12-03
    the eight `test_colab*` modules were 543 of 11,756 tests and 214 s of
    3,355 s summed test time, 6.4%. `tests/test_colab.py` alone is 209 s, the
    third slowest module. The committed `tests/unit-durations.json`
    (2026-11-22) gives 6.3%. Both figures are summed test time across shards,
    not wall time, and exclude the simulation lane.
  - **Local lane.** `tests/test_colab.py` is one of two modules the T2
    selection leaves out as slow. Local verification probes the controller's
    host-wide assignment lock and refuses a selection that needs it while a
    session holds it, and the heavy-job rule allows one session at a time.
  - **Rebuild obligation.** At admission time the production admission
    (`serve/colab_production.py`, `_recipes`) builds two recipe digests. The
    document recipe takes the bytes of `ingest/run_ingest.py`,
    `ingest/bounds.py` and `requirements.lock.txt`, plus the syntax trees of
    selected `ingest/embed.py` functions. The query recipe takes the bytes of
    `retrieve/query.py`, `rewrite.py`, `split.py`, `filters.py`,
    `screen.py`, `regexes.py` and the acronym glossary, plus two query-method
    syntax trees and five settings. Both are compared with a binding kept
    outside git beside the retained corpus. No digest is committed, so
    nothing in the tree can be "updated": any byte change to a byte-digested
    source, including a comment, makes the next admission refuse the retained
    corpus until an explicit rebuild. Ordinary ingest and retrieval fixes
    therefore carry a rebuild note for a venue nobody measures on.
- **Decision:** Retire the Colab G4 pipeline: the controller, the remote
  runtime, the profiles, the production admission and census, the four
  `local:colab:*` tasks, their tests and the runbook. Answer quality is
  measured on the site pod. Retrieval experiments run on Kind over the
  retained 4096-dimension corpus. The existing corpus, its snapshot and every
  dated result stay as they are. Removal runs in the order under "Removal
  order"; each step is green alone.

## Measurement venues after this record

| Question | Venue | Notes |
| --- | --- | --- |
| Answer quality, effort and budget decisions | The site pod, against the site's own models through its gateway | Hardware-independent measures decide; timings are read at the site only ([`docs/eval.md`](../eval.md)) |
| Retrieval experiments at production dimension | Kind, over the retained 4096-dimension corpus: replay of the pools already captured | Replay-only off-site. A new query needs a 4096-dimension embedding, and no endpoint for it remains off-site; new pools are captured at the site |
| Plumbing and relative checks | The local 8 GB lane and the hash-mode simulation | Unchanged; relative signal only |
| Gates | CI simulation, the hash-venue harness baseline, acceptance lanes | Unchanged; none of them used the Colab lane |
| Real-embedding harness baseline | `benchmarks/harness-vllm.json`, recorded on the lane over the snapshot-pinned corpus | Becomes a frozen record: it cannot be run or re-recorded off-site. A successor is recorded at the site by its own baseline change (D2) |

The venue paragraph in `docs/eval.md` that names "a validated Colab G4 lane
for quality" is rewritten by step 4. Until then it describes the tree.

## What is removed

Counts are from the tree this ADR was written against. "Mixed" files keep
their other content.

| Area | Removed whole | Mixed files that lose Colab lines |
| --- | --- | --- |
| Controller and runtime | `scripts/colab.py` (2,174), `scripts/colab_runtime.py` (1,357), `scripts/colab_preflight.py` (131), `scripts/colab_hold.py` (43) | `scripts/local_verify.py`: the assignment-lock probe, the lock-sensitive selection rule and the `colab_lock_checked` receipt field; `scripts/local_selection.py`: `tests/test_colab.py` in `SLOW_MODULES`; comments in `scripts/run_local_gateway.sh` and `scripts/local_lane_budget.sh` |
| Package | `src/mainframe_rag/serve/colab_production.py` (1,103), `colab_corpus.py` (259), `colab_storage.py` (231), `colab_profiles.py` (188) | two comments in `config.py`; three module entries and one comment in `pyproject.toml` |
| Tests | `tests/test_colab.py` (3,883), `test_colab_runtime.py` (1,272), `test_colab_production.py` (882), `test_colab_profiles.py` (312), `test_colab_storage.py` (291), `test_colab_corpus.py` (279), `test_colab_tasks.py` (150), `test_colab_hold.py` (70) | `tests/conftest.py` (the private-lock fixture); `tests/test_local_verify.py` (imports the controller); `tests/test_local_selection.py`; `tests/test_integration_sim.py` (one test built on the production-admission fixtures); 219 entries in `tests/unit-durations.json`; four task names in `tests/fixtures/extension-surface.json` |
| Tasks (Verifier-owned) | none | `taskfiles/local.yml`: `colab:initialize-fresh`, `colab:prepare`, `colab:run`, `colab:stop` (lines 8 to 186 of 586); one comment in `taskfiles/quality.yml` |
| Docs | `docs/colab-playground.md` (707) | the venue and lane text in `docs/eval.md`; the lock and coverage lines in `docs/testing.md`; three input rows in `docs/task-runner.md`; `docs/live-stack.md`; `docs/local-real-corpus.md`; "one G4 session at a time" in `docs/agent-workflow.md`; pending "next G4 session" measurements in `docs/retrieval.md` and `docs/agent.md`; one line each in the `benchmark-checklist` and `principle-make-operations-idempotent` skills |
| CI | none | No workflow names the lane. The unit shards lose the tests; the shard weights are regenerated |

## What is kept, and why

- **`scripts/kube_forward.py`, the `local:qdrant:forward` task and
  `tests/test_kube_forward.py`.** The supervised port-forward is how the Kind
  venue is reached. Its tests use the retained namespace name as a fixture
  value only.
- **The simulation lane and its Qdrant fixtures.** They never depended on
  the controller. One simulation test proves a fresh binding followed by a
  native publication and the next ordinary ingest on a real server, through
  the production-admission fixtures. Step 1 maps what it proves beyond the
  neighbouring real-server publication tests to a retained owner, or keeps
  that part on native fixtures.
- **Native identities.** The extraction rules version, the build binding,
  the publication records and the serving gate are production contracts.
  The admission only read them. Nothing here changes an identity, a default
  or a baseline.
- **Collection and alias names with the `colab_` prefix,** in the retained
  corpus, `benchmarks/harness-vllm.json` and `site/data/results.json`. A
  name is an identity; renaming is a publication, not a cleanup.
- **Dated results.** The rows in `docs/eval.md`, the files under
  `docs/records/` and the published site results stay as measured, with
  their venue named. They are records, not instructions.
- **`Settings` values the lane selected** (the declared model window, the
  embedding request bounds). They are application settings with their own
  owners.

## Corpus and snapshots

- The retained 4096-dimension corpus on Kind, with both aliases (rules
  `ced400a7`, 234,610 points; rules `6930569f`, 235,086 points), and the
  writer snapshot of 2026-10-23 named in `benchmarks/harness-vllm.json` stay
  exactly as they are. No step of this record touches the cluster.
- **The corpus becomes frozen.** After the removal the repository has no
  path that rebuilds a 4096-dimension corpus off-site: the embedding model
  does not fit the development host. The serving gate and the retrieval
  evaluation validate a generation against the running code's extraction
  rules version, which is `6930569f` on the tree this record was written
  against. The next rule-module edit makes current code refuse the frozen
  corpus. From then on a retrieval experiment on Kind runs the code at a
  commit whose rules version matches, or replays captured pools, and a
  question that needs the new rules is measured at the site, where a rule
  change forces a re-embed anyway (D2). The refusal is read from the gate's
  contract, not reproduced for this record.
- **A copy outside the cluster is a gate for step 3** (D3). Whether the
  current `6930569f` generation exists anywhere but the Kind volume was not
  established while writing this record. Once the lane is gone, losing that
  volume loses the venue.
- **Queries.** The retained corpus answers only vectors from the same
  embedding model at 4096 dimensions. With the lane gone no off-site
  endpoint serves it, so Kind work is replay of captured pools.
- Run records, census files and bindings kept outside git are not deleted by
  any step. Pruning them is the maintainer's separate call.

## Optional GPU smoke

Not adopted by this record (D4). If a GPU check is wanted later, it is a
short manual checklist in `docs/live-stack.md` for a hand-started session:
serve the pinned embedding model, run the existing embedding probe, record
ids and counts. It adds no controller, no task, no test module and no CI
lane, and nothing gates on it.

## Root rules and agent instructions

- **AGENTS.md needs no change.** It does not name Colab or the lane. The
  hard boundaries on models, hash mode, Qdrant Cloud inference and runtime
  downloads are unchanged, and none of them is weakened by having one fewer
  venue.
- `docs/agent-workflow.md` loses "one G4 session at a time" from the shared
  limits of parallel work. The host-memory floor and the heavy lock stay.
- No review-tooling path rule, hazard-catalogue entry or acceptance lane
  names the lane; the only tooling coupling is the local-verify lock probe
  and the slow-module list in the table above.
- A hygiene allow-list entry that keeps a line's bytes only because the file
  is a Colab recipe source or a Colab producer body leaves with step 3; the
  line it protected is then free to change.

## Maintainer decisions (2026-12-03)

All five were decided as recommended. The alternatives stay recorded.

- **D1. The rebuild obligation ends when this record is accepted.** No
  admission will run again, so a change to a digested source needs no
  rebuild note. Nothing can be unpinned by an edit, because no digest is
  committed: trimming the digested list would itself change the digest.
  *Alternative:* keep the obligation until the admission code is deleted,
  which keeps blocking fixes for a venue with no planned session.
- **D2. Accept a frozen corpus, a replay-only Kind venue and a frozen
  real-embedding harness baseline.** New pools, rule-change
  measurements and the baseline's successor come from the site.
  *Alternative:* keep a reduced rebuild and query path (the runtime and
  admission without the controller). It keeps most of the tests and all of
  the digests for a rebuild nobody has scheduled.
- **D3. Export the current generation's snapshot to host storage, and
  record its name, size and point count, before step 3 ships.**
  *Alternative:* rely on the Kind volume alone.
- **D4. No GPU smoke now.** Nothing gates on one, and it
  would not restore pool capture without the corpus session around it.
  *Alternative:* the manual checklist above, added by its own change.
- **D5. Delete the runbook, keep the results.** `docs/colab-playground.md`
  goes with the code it describes; git history keeps it. *Alternative:* keep
  a shortened page as a dated record under `docs/records/`.

## Removal order

One concern each; tests leave with the code they test. Open changes that
touch the controller, its tests, the runbook or `scripts/local_verify.py`
land or are withdrawn before the step that deletes their target.

1. **The simulation lane stops importing lane fixtures.** The one
   simulation test built on production-admission fixtures is mapped to a
   retained owner or moved to native fixtures. Nothing is deleted from the
   lane. Its guards (the conftest lock fixture, the slow-module entry, the
   local-verify lock probe) stay while its tests and controller exist.
2. **Task surface.** The four `local:colab:*` tasks, their extension-surface
   entries, `tests/test_colab_tasks.py` and the `docs/task-runner.md` rows.
   The Taskfile diff is proposed to the Verifier, not made by the removal
   change; the fixture and test leave in the same change as the tasks.
3. **Code, tests and their guards.** The four scripts, the four package
   modules, the remaining seven test modules, and in the same change the
   guards that exist only for them: the conftest lock fixture, the
   slow-module entry, the local-verify lock probe and receipt field with
   their cases in `tests/test_local_verify.py` and
   `tests/test_local_selection.py`. Also the `pyproject.toml` entries,
   regenerated `tests/unit-durations.json`, the `docs/testing.md` lines and
   the runbook (D5). Gated on D3.
4. **Owner docs name the new venues.** `docs/eval.md` venue and lane text,
   `docs/live-stack.md`, `docs/local-real-corpus.md`,
   `docs/agent-workflow.md`, the two skill lines, and the pending
   "next G4 session" measurements in `docs/retrieval.md` and `docs/agent.md`,
   each restated as a site measurement or closed as not measured.
5. **Not planned.** The manual GPU checklist, only if D4 is reopened.

## Considered options

- **Keep the lane frozen.** It keeps the unit-lane share, the lock coupling
  and the rebuild obligation for no planned session.
- **Keep the sandbox lane, drop production admission.** It removes the
  digests but keeps the controller and its 3,883-line test module, the
  largest cost, for answer numbers that do not transfer.
- **Move the tests out of CI, keep the code.** Untested orchestration that
  spends rented compute and writes a retained corpus is worse than none.
- **One removal change.** It mixes a tooling decoupling, a Verifier-owned
  task change and a 13,000-line deletion, and cannot be reviewed or reverted
  in parts.

## Consequences

- No off-site GPU venue. Answer-quality numbers exist only for the site's
  models, measured at the site; the development host gives plumbing and
  relative signal.
- The 4096-dimension corpus is a fixed artefact. Off-site retrieval work on
  it is replay of captured pools at a matching rules version, and the
  real-embedding harness baseline is a record, not a runnable gate (D2).
- About 13,300 lines and 543 unit tests leave; the unit lane loses about
  6% of its summed test time and local verification loses its lock coupling.
- Ingest and retrieval fixes no longer carry a rebuild note.
- Dated Colab results stay valid as records of their venue and are not
  comparable with later site measurements.
- Verification of each removal step follows the rows of
  [live-stack](../live-stack.md#verification-minimums) that match its diff;
  no step changes product behaviour, a default or an identity.
