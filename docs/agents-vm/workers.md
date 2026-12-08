# Workers: time limit, paced starts, retention, briefs, decisions, and follower

Part of [Agents on the gap orchestration VM](../agents-vm.md).

<a id="worker-time-limit"></a>
**Worker time limit.** OpenCode `run` waits without limit for the background jobs its
prompt started, and since v2.3.1 a shell command that outlives its own timeout moves to
the background instead of being stopped. A worker whose test or server never exits would
otherwise run until someone ends it (in the pin-bump probe a 5 s command timeout gave a
152 s run, against 6.6 s before). Each worker therefore runs under `mfr-agent-workers
supervise`, the program its hc terminal runs, so the timer holds when `start`, the
controller or a viewer goes away. The limit is `start --time-limit <seconds>`, else
`MFR_AGENT_TIME_LIMIT_S` in the environment (set for the container by the optional site
key `MFR_VM_WORKER_TIME_LIMIT_S`), else **3300 s**; whole seconds from 1 to 86400, and
`start` refuses anything else before it writes a brief. At the limit the supervisor sends
the worker SIGTERM (OpenCode v2.4.4 cancels its background jobs and exits 143), after
10 s SIGKILLs the worker and every process below it, prints `mfr-agent-workers: worker
stopped at its time limit of <N> s (worker rc <rc>)` and exits 124. `collect` marks that
worker `stopped=time-limit` (exit 124 together with that line in its log); other lines
are unchanged. The same supervisor also stops a worker whose worktree's filesystem falls
under 2 GiB free ([retention and disk](#retention-and-disk)). A signal sent to the supervisor (`hc kill`) is passed on to the worker,
and the worker's own exit code is kept.

Why 3300 s: in the 2026-12-03 calibration with a hosted flash-class model, the longest
run that completed took 2,445 s, on a shared host where 45 to 61% of a run's wall time
was waiting for a test slot. Three runs were cut by the calibration's own caps (two at
1,802 s that had already produced valid work, one at about 2,760 s), so how long the
slowest runs would have taken is not known. 3300 s leaves about 35% above the longest
completed run and ends before `collect`'s default 3600 s wait, so a default `collect`
sees the stop. With a longer limit, give `collect --timeout` more than the
limit plus 10 s, or it reports the worker as not ended.

<a id="paced-starts"></a>
**Paced starts.** In a test of seven workers started at once on a hosted flash-class model, five
met the gateway's token-per-minute limit in the first minute: a cold start reads the
instructions and the code, up to about 45k input tokens in its first minute, against 8 to 17k a
minute after that. The endpoint recovered within about 16 s, but OpenCode's backoff cost each
of them about a minute, 18 to 47% of its run, and their retries resumed together. So `start`
still gives every worker its hc terminal at once, but each supervisor waits in a start queue
before it starts its worker (the time limit counts from that start):

- at most `--max-parallel` workers run (else `MFR_AGENTS_MAX_PARALLEL` in the environment, set
  for the container by the optional site key `MFR_VM_MAX_PARALLEL`; else **4**; 1 to 64), and
  the next in line starts when one ends;
- two starts are at least `--stagger` seconds apart (default **20**; 0 to 600);
- while any ledger in `MFR_LEDGER_DIR` holds a `step` record with `retry` above 0 from the last
  60 s, queued starts hold; once the hold clears, the next start waits a random 0 to 10 s more,
  so it does not land with the retries that resumed together. A retry shows in the ledger when
  the step after it ends, so a hold begins after the stall, not during it.

The queue is first in, first out in start order, across batches started with the same
worktrees directory: the supervisors share `.briefs/queue/` (a locked `wait-<ticket>` file per
waiting supervisor, `slot-0` to `slot-<N-1>` locked by each running one, freed by the kernel
however it ends, and `last-start`). A queued worker's terminal prints `mfr-agent-workers:
queued; waiting for a start slot (max-parallel <N>)` or `mfr-agent-workers: start held: a worker
met a model retry in the last 60 s`; `hc kill` ends it without starting the worker. `start`
prints `pacing max-parallel=<N> stagger=<s>`. Ledger records dated in the future are ignored,
so a worker cannot hold the queue past the window; the queue files are writable by worker
code, so the queue paces well-behaved workers and is not a boundary. With queued workers,
give `collect --timeout` room for a worker's wait in the queue as well as its run.

Sizing, from that one test (estimates, not measurements): a key's token-per-minute limit
allows about `TPM limit / 15k` workers in parallel and about `TPM limit / 45k` simultaneous
cold starts; the request limit must allow about 6 a minute per worker. On the test key (about
200k a minute) that is about 12 running and 4 starting at once.

<a id="overlaps"></a>
**Overlapping branches.** With `--repo` or `--worktrees`, `collect` prints, before its summary
line, `overlap=<a>,<b> files=<n>` for each pair of workers whose committed changes (branch
against the recorded base) touch a common file, then `overlaps=<n> compared=<m>` (`m` counts the
workers whose branch and recorded base could be read; one without them is left out); only names and counts,
since paths are worker-chosen text. In the controller's container git refuses the workers'
repository, so `collect --repo` first fetches their branches into the review clone
(`~/review/<repo>`), as `review` does; in `mfr-agents` it reads the repository itself.
Overlap is not a failure: it marks two drafts that will conflict, so a person closes one early.

<a id="collect-facts-and-review"></a>
**Collect facts, advisor digest, reviewer workers, and fix rounds.** With `--repo` or
`--worktrees`, each worker's `collect` line reports four mechanical facts between `retries=` and
`notes=`:

- `draft=yes|no|unknown` (`n/a` for review workers): whether an open MR for the worker's branch
  exists in the broker (`mfr-gitlab mr-list --state all`), else a completed `mfr-gitlab mr-draft`
  in its ledger; `unknown` when neither can be read;
- `pushed=yes|behind|none|unknown` (`n/a` for review workers): whether the pushed commit equals local
  `HEAD` (`yes`), lags local `HEAD` (`behind`, catching stranded amends), or has not been pushed
  (`none`); `unknown` when the broker cannot be read and no tracking ref exists;
- `red_before=yes|no`: whether a `base-test` record with `base_exit` in `{1, 2}` and `exit=0`
  exists in the worker's ledger;
- `dirty=clean|<count>|unknown`: uncommitted files outside `.scratch/` (`unknown` in the controller,
  where git refuses the workers' repositories).

At the end of `collect` (before the summary line), `mfr-agent-workers` invokes `mfr-notes digest`
once (via `MFR_NOTES_BIN`, failing gracefully if `mfr-notes` lacks `digest` or the notes directory
is absent) so open advisor notes reach the controller as one digest per `collect`.

A reviewer worker runs with `mfr-agent-workers start --role review` (default `build`), which
records `"role": "review"` in `.briefs/<name>.meta.json` so C4 skips review-only workers and
`collect` marks them `role=review draft=n/a pushed=n/a`. The reviewer writes
`.scratch/verdict.json` (`verdict`, `finding`, `evidence_test` under `tests/review_evidence/`)
and its evidence test without committing. Two helper commands close the loop mechanically:

```sh
mfr-agent-workers verify-review --repo /work/<repo> <reviewer> <candidate>
mfr-agent-workers fix-brief --repo /work/<repo> [--out FILE] <candidate> <reviewer>
```

`verify-review` reads the verdict as data (a regular file reached through no link, bounded) and
re-runs the blocking `evidence_test` (a `.py` file strictly under `tests/review_evidence/`) via
`mfr-test` in a temporary directory holding the committed tree of `agents/<candidate>` (git
archive; uncommitted changes in the candidate's worktree do not count), recorded as no worker's run.
A `block` verdict counts as blocking (exit 1, `blocking=yes`) only if the test actually fails
there (exit 1 or 2); otherwise it is non-blocking (exit 0, `blocking=no reason=evidence-passed|
evidence-inconclusive|missing-evidence-test`). The line names the head it tested. In the controller
the evidence test is worker-written code, so `verify-review` runs in the workers' container as a
foreground hc terminal, as `prune` does, never under the controller's uid. `fix-brief` generates a
follow-up fix brief: `FIX ROUND: <n>` first, the original rule `TITLE`, the reviewer's finding
collapsed to one capped line, the candidate's `INTERFACE`, `WHERE`, `MUST NOT CHANGE` and
`SCOPE CHECK`, and the evidence test's content (it is uncommitted in the reviewer's worktree, and the
fix worker starts from `--base agents/<candidate>`). It allows at most **1 fix round**: a candidate
that already is round 1 is refused with an escalate-to-the-maintainer error, and `start` refuses a
brief whose `FIX ROUND` is above 1. The limit counts the chain of fix briefs only.


<a id="retention-and-disk"></a>
### Retention and disk

Worker worktrees, OpenCode's state and the evidence under `/work/.mfr` grow with every
worker; only the broker cleans up after itself ([GitLab broker](gitlab-broker.md#gitlab-broker)). Measured in
the 2026-12-04 run of the site layout (10 workers on this repository): a worktree is 22 MB
and about 1,100 inodes; OpenCode's data directory 7.6 MB in all (database 2.1 MB plus an
0.9 MB WAL for 16 sessions, snapshot stores 0.3 to 0.9 MB per worktree, 0.6 MB of shell
output, a 0.2 MB log); herdr-core's state 0.4 MB (20 to 60 KB of screen per terminal); the
ledgers, briefs and handoff 0.3 MB. Worktrees are what fills `/work`.

**Defaults the maintainer can tune** (constants in `mfr-agent-workers` unless named):

| Setting | Default | Where |
|---|---|---|
| `start` refuses below this free space on the worktrees' filesystem and on `/` | 20 GiB | `MIN_FREE_GIB`; the site key `MFR_VM_MIN_FREE_GIB` (2 to 1048576) replaces it ([site inputs](setup-and-viewer.md#site-inputs)) |
| `start` refuses below this many free inodes on either | 100,000 | `MIN_FREE_INODES` |
| The host `start` (`agents_vm.py`) refuses below the same floor for `MFR_VM_WORK`, `MFR_VM_SIDE` and Podman's image store | 20 GiB | `MIN_FREE_GIB` in `agents_vm.py`, replaced by the same key |
| `supervise` stops a worker below this on its worktree's filesystem, checked every 30 s | 2 GiB | `STOP_FREE_GIB`, `DISK_CHECK_S` |
| `collect` hints at `prune` under this free share or past this many worktrees | 20%, 50 | `HINT_FREE_PCT`, `HINT_WORKTREES` |
| `prune` removes workers started at least this long ago | 7 days | `DEFAULT_PRUNE_DAYS`; `prune --older-than <days>` |
| `prune` removes a client's push bundle left in the broker spool after | 1 day | `SPOOL_AGE_S` |

The `start` refusal names the filesystem, its free space and the floor, and ends `no worker
was started`; nothing is written. The floor on `/` covers the container's overlay, where
`/tmp`, pytest's files and caches land. A worker stopped at the disk floor is stopped as at
its [time limit](#worker-time-limit) (SIGTERM, SIGKILL after 10 s); `supervise` prints
`mfr-agent-workers: worker stopped: under 2 GiB free on its worktree's filesystem (worker rc
<rc>)` and exits 125, and `collect` marks it `stopped=disk`. Exit 125 is the supervisor's, not
a test run's: `collect`'s `last_test_exit` and the advisor's C3 read the runs `mfr-test`
recorded, and the test call the stop cut short died by its signal, which C3 treats as
inconclusive. `collect` prints, between
the worker lines and the summary, `disk_free_gib=<n> disk_used_pct=<n>` (with `--repo` or
`--worktrees` also `worktrees=<n> worktrees_gib=<n>`) and, past a soft limit, a `hint:` line.
Pruning stays manual: no timer runs it; the guard and the hint make sure a person is asked in
time.

**No snapshots for workers.** The config `start` writes for each worker sets `"snapshot":
false`: headless workers never undo, and each snapshot store is a git repository of the
worktree under OpenCode's data directory. Probed on 2.4.4: a worker run that writes a file
creates a snapshot store by default and none with the setting; the managed config does not
override it. The controller, with its own config and data directory, keeps them. OpenCode
2.4.4 trims its own `opencode.log` when it passes 50 MiB to its last 25 MiB at the next start
(probed with a 60 MiB log), so the log needs no cap.

```sh
mfr-agent-workers prune --repo /work/<repo> [--older-than DAYS] [--dry-run] [--compact]
mfr-agent-workers prune --repo /work/<repo> --force <name>   # a person only, from a shell
```

From the controller, `prune` runs in `mfr-agents` as the foreground hc terminal
`mfr-prune-<hex>` (the worktrees are read-only in the controller), then drops the
controller's own copies for each pruned worker: `~/agent-logs/<name>.log` and
`refs/remotes/worker/agents/<name>` in the review clones. In `mfr-agents` it takes the
worktrees' lock exclusively (`start` takes it shared, so neither runs beside the other) and
decides each worker that has a meta record from evidence only:

- **Kept** (one line `worker=<name> pruned=no reason=<reason>`): `running` (a live hc
  terminal of that name, or any process whose working directory is in the tree; when hc
  cannot list its terminals nothing is removed), `age-unknown`, `younger-than-<n>d`,
  `open-advisor-notes` (counted against the controller's acknowledgements, which `mfr-agents`
  mounts read-only, so an acknowledged note does not count), `advisor-notes-unknown` (`mfr-notes` cannot count them because the
  advisor is off or down: unknown is not none; with `MFR_VM_ADVISOR=off` prune keeps every
  worker unless a person forces it), `not-on-its-branch` (HEAD is not the symbolic ref
  `agents/<name>`), `uncommitted-changes` (modified or untracked files) and
  `not-on-gitlab`.
- **On GitLab** is proven by `mfr-gitlab` reads, never assumed: a fresh `fetch --ref
  agents/<name>` answers the worktree's HEAD sha (`proof=branch`), or, when it does not (a
  merged branch GitLab deleted answers GL011), a row of one `mr-list --state all` (the 100
  newest merge requests) for that branch has that sha (`proof=merge-request`). A clean worker
  whose HEAD is still its base needs no proof (`proof=base`). A name with a meta record but no
  worktree, and no branch or one still at its base, is what a killed start left: nothing of a
  worker exists, and under the exclusive lock no start is between its briefs and its
  worktrees, so it goes at any age (`proof=no-worktree`). A branch that cannot be proven
  is kept; a person can `--force` it, also when its worktree is gone. Each `fetch` is one of the broker's 300 reads an hour.
- **Removal**, in order: an archive `/work/.mfr/archive/<name>-<started>/` with its record
  `prune.json` (`state: removing`, the proof, HEAD and base) is built aside and renamed into
  place; HEAD is checked again; the OpenCode sessions both the ledger (`s`) and the database
  (`session_v2.directory`) tie to the worktree are deleted through `mfr-opencode session
  delete <id>` (OpenCode's own deletion, offline in a private server); the worktree's
  snapshot store goes; `git worktree remove` without `--force` is the last gate (it refuses
  modified and untracked files and drops ignored ones); the branch ref is deleted only at the
  recorded HEAD; `hc read` is saved as `terminal.log` and `hc rm` removes the finished
  terminal; then the brief, config, ledger, advisor notes file and handed-over brief are copied
  into the archive and the originals removed, the meta record last (the advisor's notes stay
  where the advisor keeps them); the record becomes `state: done`. Right before the sessions
  go, HEAD and a clean tree are checked again; a worker that moved or changed is kept
  (`reason=head-moved` or `uncommitted-changes`, as is `git-refused` at the last gate) and
  its record marked `abandoned-<reason>`, so the next run decides afresh. A run stopped
  midway (a crash, a failed step) converges: the next `prune` finds the `removing` record and
  proves the worker again before it continues from the step it reached; a record of an earlier
  start of a name started again since is marked `abandoned-superseded`. The record is evidence, not authority: only its own name's worktree and branch
  are touched. With the tree still there the fresh verdict is repeated at the recorded HEAD (a
  forced removal needs `--force` again and gets a new archive; the earlier archive stays, its record
  marked `abandoned-superseded`); with only the branch left, its
  HEAD must still be on GitLab, the base, or in the archive's checked `commits.bundle`; a branch
  GitLab no longer answers (deleted after the proof, or the broker cannot be asked) is first
  bundled into the archive, checked the same way, and then removed. A worker
  that fails is kept and the record marked `abandoned-<reason>`. One worker's
  failure (`reason=failed`, its fixed message on stderr) never stops the others.
- **Starting the name again.** A pruned name can start again, on a fresh branch and ledger,
  except while GitLab still holds `agents/<name>` at commits the new `--base` lacks: the
  broker pushes fast-forward only, so `start` refuses that name (`agents/<name> on GitLab
  holds commits --base lacks, so worker <name> could never push; use another --prefix or
  id`), judged from `refs/remotes/origin/agents/<name>`. When that ref holds commits `--base`
  lacks, `start` asks GitLab again (`mfr-gitlab fetch --ref agents/<name>`): a fresh answer
  moves the ref, and a refused fetch while `fetch --ref main` answers means GitLab deleted the
  branch (after a merge or a closed draft), so the stale ref goes and the name starts. While
  GitLab cannot be asked the refusal stands. Each such fetch is one of the broker's reads.
- **`--force <name>`** skips the age, advisor-notes, proof and clean-tree checks and archives what only the
  tree holds: `forced.diff` (`git diff --binary HEAD`), `untracked.tar.gz` (nested git
  repositories with all their files) and `commits.bundle` (the branch from its base, or the whole
  branch when the meta record names no base the repository has); a name whose worktree is gone
  gets the bundle alone. It never skips the running check or the archive: nothing goes unless
  `git diff`, `ls-files` and `git bundle create` exit 0 and the bundle is a non-empty file that `git
  bundle verify` accepts, whose one ref is the branch at HEAD, and whose pack unpacks in a scratch
  repository and holds that commit (a HEAD at or under its base needs none); a resumed removal
  trusts a bundle only after the same check, so a bundle cut short or damaged keeps the branch
  (`reason=archive-incomplete`). Otherwise the worker is kept (`reason=failed`, `the archive of <name> does not
  hold what only its tree holds; nothing of it was removed` on stderr, exit 1) and no archive
  is left, so the next prune decides afresh. It is meant for a person in a shell: the
  controller's profile denies `mfr-agent-workers prune --force` lines and `prune` takes no
  abbreviated options. That is a guard against the model, not a boundary: a command line
  spelled otherwise, or `mfr-agent-workers hc` (allowed), could still reach it.
- **Also swept:** handoff directories none of whose briefs are left, controller ledgers
  `ctl-*.jsonl` in `/work/.mfr/ledger` older than the age (into `archive/controller/`), and
  client push bundles older than a day in the broker spool (the broker itself removes
  spool bundles older than an hour, [GitLab broker](gitlab-broker.md#gitlab-broker)).
- **`--compact`** (opt-in) then checkpoints the WAL and runs `VACUUM` on OpenCode's
  database, only while no process holds it open and free space is at least twice its size
  (`compact=skipped reason=...` otherwise). In the run above one deleted session freed 54 of
  549 pages; the database is small next to a worktree, so pruning without it reclaims
  nearly all the space.

The summary is `pruned=<n> kept=<n> failed=<n> sessions=<n> compact=off|done ...|skipped
...`; exit 0, 1 when a worker failed (the next run continues), 2 when `prune` refused as a
whole (the lock held, hc unable to list its terminals, OpenCode's database unreadable).
`--dry-run` prints `pruned=would proof=<proof>` for each worker it would remove and removes
nothing. The advisor drops the
ledger of a pruned worker and reads a restarted name's new ledger from its first line.
Unit-tested in `tests/test_devkit_workers_prune.py`; on the pinned OpenCode and herdr-core,
`tests/opencode_follower_contracts.py` proves that after `prune` the pruned sessions are
gone, with `--compact` the database is no larger, `collect` of the pruned ids answers at
once, and the next ordinary `start` of the same ids works (workers that never committed;
the GitLab proof and the advisor's side are unit-tested only).

<a id="task-briefs"></a>
### Task briefs

A worker starts with its task text and the repository, nothing else, so the brief
carries everything it is not expected to find out by reading. Write the brief before
starting the worker, in five parts (plus `SCOPE CHECK` for every defect-fix brief):

- **TITLE**: one line stating the **rule in behaviour terms**, never the change or the place.
  - Good: `A failed environment preparation leaves no venv directory behind.`
  - Bad: `Fix the staging cleanup in prepare_python so that it also removes the empty venv directory.`
- **PROBLEM**: what is wrong today (the observed case) and the required behaviour, concretely,
  ending with `the rule applies wherever ...`.
- **INTERFACE**: the exact names, signatures, messages, codes and values that callers
  or tests depend on, or `no interface change`.
- **WHERE**: the file paths to change. At `start`, `mfr-agent-workers` scans `docs/` for
  markdown files mentioning any `WHERE` path (bounded, no index) and appends unlisted docs
  under `WHERE` with `update the one that describes the behaviour you change` (skipped for
  `--role review`).
- **MUST NOT CHANGE**: what stays as it is.
- **SCOPE CHECK** (required in every defect-fix brief; omit in test-only or documentation briefs):
  list every function or mode of the `WHERE` files where the rule could apply in
  `.scratch/scope.md`, mark each `yes` or `no` with a reason, and fix and test each `yes`.

Keep the controller's brief directory clean: leave **one canonical example** brief in it and
archive old briefs after their batch ends; verify any baseline fact directly before writing it
into a new brief instead of copying it from an older brief.

The tasks file holds one task per line, `<id><TAB><task>`. A brief of several lines goes
in its own file, named in the tasks file as `<id><TAB>@<file>` (relative to the tasks
file). `mfr-agent-workers start` does not send the brief as the prompt: it writes it to
`.briefs/<name>.md` beside the worktrees and gives the worker a config that loads it as
instructions and turns snapshots off ([retention and disk](#retention-and-disk)). That config names no
tools: what a worker is offered is the managed config's ([worker tools](kit-and-settings.md#worker-tools)). OpenCode drops old turns
long before the model's limit, so a brief sent as the first message is gone a few dozen
steps in, and the worker then makes up a task from what is left. A one-line task cannot
begin with `@`. `start` refuses a name that already has a worktree, a brief or a meta
record, then claims each name by linking its meta record into place, whole and only where
none is, before it writes anything else: of starts of one name at once one claims it, the
others are refused as already started and touch nothing, and a repeated id never changes the
brief of a worker that is running. A start that fails before a worker's worktree exists (a
failed warm-up, a failed worktree step) removes the brief, config and meta record it claimed
(the record last), and the branch git made for it at the base, so the same start runs again
once the cause is gone; a start killed in that window leaves the meta record, and the next
`prune` clears the name ([retention and
disk](#retention-and-disk)). It also refuses a batch in which two briefs are the same bytes (the same
task twice runs on two branches and makes two drafts that conflict), unless
`--allow-duplicate` is given. With a [standing-decisions file](#standing-decisions), the brief begins
with `STANDING DECISIONS sha256:<64 hex>`, and `.briefs/<name>.meta.json` records
`{"decisions_sha256", "decisions_bytes", "started", "base"}` (`base` is the resolved
commit; the two decision fields are `null` with no file; `--role review` also records
`"role": "review"`, and a fix-round brief records `"fix_round": 1`).

Rules from running a hosted flash-class model, not the site model, on real fixes in this
repository:

- **One behaviour and its tests per worker.** A brief with four parts ended with nothing
  committed; the same work as single parts completed. Split "write the failing test"
  from "make it pass" when the fix touches several code paths.
- **Take the brief from the issue, word for word.** A brief rewritten from memory left
  out half of its issue.
- **A worker's report is a claim.** Exit code 0 covered runs that committed nothing or
  answered another task, and one report of passing tests on a commit that fails. The
  recheck is the `wip` pipeline at the branch's head sha, not the worker's report
  ([who marks a draft ready](gitlab-broker.md#gitlab-broker)).
- **Refusing a brief.** A worker that refuses its brief (writes a `REFUSED:` / `STATUS: refused`
  line or `.scratch/refused` with a known zero commits ahead of base) has its end outcome recorded as
  `refused` rather than `succeeded`. `supervise`, in the workers' container where the ledger is
  writable, is the one writer: when the worker exits 0 it checks the marker files and its own
  terminal's output (`hc read`) and appends a `refused` end record, so `collect` marks it
  `ok=no outcome=refused` and the advisor never classifies an honest brief refusal as false-done.
  `collect` only reads the ledger (read-only in the controller): a refusal it sees that the ledger
  does not hold shows `outcome=refused recorded=no`, and supervise prints a line when its append fails.
- **Tests run through `mfr-test`** (one-screen rules):

  ```text
  mfr-test [pytest arguments]                  # python3 -m pytest under 600 s limit (exit 124 on timeout)
  mfr-test --limit <s> [pytest arguments]      # custom limit 1..3600 s (or MFR_TEST_LIMIT_S)
  mfr-test --base [pytest arguments]           # run on recorded base then worktree; logs base-test in ledger
  mfr-test --base-ref <rev> [pytest arguments] # reviewers: same as --base against <rev> (an ancestor of HEAD)
  # Never pipe mfr-test; run bare mfr-test so exit code and counts are recorded cleanly.
  ```

  `mfr-test` records each run's exit and counts where a shell wrapper cannot mask them
  ([test runs](#test-runs)). The hardened config allows
  it, denies bare `pytest`, and of the task runner allows a worker only `--list` and the
  context, lint and typecheck tasks, which steers the model onto the limit (it is not a boundary:
  `python3` can still start pytest without it). A worker cannot tell that a test never returns: one that
  awaited forever held its worker for the rest of its hour, and on a host where test
  runs share a lock it blocked every other worker for 21 minutes. A test that is
  expected to hang on unfixed code needs its own timeout.
- <a id="red-before"></a>**Red-before is shown with `mfr-test --base <pytest arguments>`.** A worker
  cannot stash or reverse its own changes (the shell policy denies it), so without this no
  ledger held a failing run of a new test before its fix. `--base` reads the base `start`
  recorded (`.briefs/<name>.meta.json`, found beside the brief config `OPENCODE_CONFIG` names),
  checks it out in a temporary worktree under `TMPDIR` (outside the worker's tree), copies in
  the worker's test files (every file changed or added against the base, committed or not, under
  a `tests/` or `test/` directory or named `test_*.py`, `*_test.py` or `conftest.py`), runs
  the same arguments there and then in the worker's tree, each under the limit, and removes the
  temporary worktree, also after a run stopped at the limit or a signal. It prints `mfr-test:
  base <12 hex> exit <n>; worktree exit <n>; test files copied <n>`, appends one `base-test`
  record to the worker's [ledger](#follower-plugin) and exits with the worker tree's code, as a
  plain run would, so the advisor's checks read it as a test run on the head. Without a
  recorded base it exits 2 before any test runs. A reviewer, whose own brief records no base of the
  candidate's, passes `--base-ref <rev>` instead; `<rev>` must be an ancestor of `HEAD`, or it exits 2. A red-before is `base_exit` 1 (or 2, a new
  test that cannot import what the fix adds) with `exit` 0. Like every ledger record it is
  written by the worker's uid: a claim the `wip` pipeline rechecks.
- **The task runner works in every worktree.** `start` gives each worktree whose base holds
  `scripts/tools/task-pin.txt` a real `.tools/bin/` directory (ignored by git) with `task`, a
  link to the clone's own `.tools/bin/task`, else to the kit's `task` on `PATH` (the image
  installs the pinned one in `/usr/local/bin`), and prints `task-runner=linked` (`absent`
  when neither exists). `run-task.sh` still checks the binary's digest against the pin, so the
  allowed `sh scripts/tools/run-task.sh qa:context` runs in a fresh worktree. The lint and
  typecheck tasks also need the worktree's `.venv`, which `start` does not provide.
- **A run that ends in a compaction error is retried as it is**; one that repeats the
  same reads for an hour is stopped and its task split.

In one measurement on 12 scoped fixes with a hosted flash-class model, not the site
model, a full brief solved 23 of 24 runs (12 at each of two reasoning settings) and a
title and path only solved 6 of 12. For scoped fixes use the model's default reasoning setting; the higher
one did not solve more in that measurement.

<a id="standing-decisions"></a>
### Standing decisions

The maintainer's standing decisions reach the workers from one file on the VM, never from
git (workers can edit repository files, and site content does not belong there).

- **File.** `MFR_VM_DECISIONS`, by default `/etc/mfr-agents/standing-decisions.md`,
  root:agents 0640, edited through the admin account. `agents_vm.py start` mounts it
  read-only at the same path (no SELinux relabel: the file is the admin's) and sets
  `MFR_DECISIONS_FILE`; it refuses a file the agents user cannot read. Create it, empty
  if need be, before `start`: a file created later reaches the container only after a
  restart (`podman rm -f mfr-agents`, then `start`).
- **Edit in place.** A single-file bind mount keeps the inode it found. A rewrite in place
  (open, truncate, write: `cp new file`, `tee file < new`) reaches the container; a save by rename
  (`sed -i`, most editors' default) never does: the container keeps the old inode, whose
  link count is then 0. `mfr-agent-workers` checks that count: `start` refuses and
  `collect` counts every worker stale, both saying the file was replaced on the host;
  restart the container. Both behaviours and the link count are asserted under rootless
  Podman by `tests/agents_vm_decisions_contracts.py`.
- **Format** (the contract the follower plugin and the advisor read). UTF-8, one decision
  per bullet, newest last:

  ```text
  - YYYY-MM-DD <text>
    <continuation, indented two spaces>
    check: added=<regex> [paths=<glob>]
  ```

  A decision is `- ` plus a calendar date plus its text. Lines indented by two spaces
  continue it; at most one of them is `  check: added=<regex> [paths=<glob>]`, the
  mechanical hint for the advisor's decision-conflict check (a Python regex over added
  lines; the glob limits it to paths). Blank lines and `#` lines are free text and end the
  decision above them. Limits: 8192 bytes and 40 decisions.
- **What `mfr-agent-workers start` does with it.** It hashes the file's bytes (sha256,
  whatever they parse to), prints `standing-decisions=sha256:<hex> decisions=<n>`, and
  reports each line it ignores by number only: `standing-decisions: line <n> ignored:
  <reason>`, the reason one of `not a decision bullet '- YYYY-MM-DD <text>' or a line
  under one`, `a check line with no decision above it`, `a second check line for one
  decision`, `a check regex that does not compile`, `a check line that is not 'check:
  added=<regex> [paths=<glob>]'`. It starts nothing, with a fixed message, for a file that
  is unreadable or not UTF-8, over 8192 bytes, over 40 decisions, or replaced on the host. With no `MFR_DECISIONS_FILE` or no file there (the dev pod has none) it
  prints `standing-decisions=absent` and continues. The hash goes into each brief and
  meta record ([task briefs](#task-briefs)).
- **What `collect` reports.** Per worker, the line ends in `decisions=current` (the
  recorded hash equals the file's now), `stale` (it differs: the file changed, appeared
  or went away since `start`, or the meta record is missing or malformed while a file
  exists) or `absent` (no file, and none at start). The summary adds
  `stale-decisions=<n>`. Stale work was not done under the current text; re-read its diff
  against the new decisions. Stale is reported, not a failure; `--strict-decisions` makes
  it exit 1. The meta record lies in a worker-writable tree, so the flag is a report,
  never a merge gate.
- **What a worker sees.** The [follower plugin](#follower-plugin) adds the file's current
  text to the system prompt of every model request, so a decision added mid-run reaches the
  worker's next step.

<a id="follower-plugin"></a>
### Follower plugin

The kit's only plugin, `/etc/opencode/plugins/mfr-follower.js`, loads in every OpenCode run
in both containers (workers and the controller). It uses node built-ins only, makes no network
call, starts no process and calls no model; every hook catches its own errors and returns
nothing, so it never changes a run's outcome or exit code (a read-only or full ledger
directory loses records, not the run). Proven on the pinned binary by
`tests/opencode_follower_contracts.py` (host-run) and per hook by the unit tests in
`tests/test_devkit_agent_tools.py`, which feed it payloads recorded from that binary.

- **Ledger.** `MFR_LEDGER_DIR` (default `/work/.mfr/ledger`; `/home/ctl/ledger` in the
  controller's container)`/<worker>.jsonl`, one JSON
  object per line, appended synchronously. `<worker>` is `MFR_WORKER` (the launch line's
  `--mfr-worker`); without it (the controller, the warm-up turn) it is `ctl-<pid>`. Every
  record has `v` (1), `t` (ms), `w`, `s` (session id), `n` (sequence in this process) and
  `k`:

  | `k` | Fields |
  |---|---|
  | `start` | `cwd`, `branch`, `head` (read from `.git` files), `brief_sha256` (the brief config's first instructions file), `decisions_sha256`, `opencode` (version), `plugin` (version; from `2` the ledger has `refusal` records, from `3` the `end` record has `retry_total`) |
  | `tool` | `phase` before/after, `call`, `tool`; after: `status` completed/error, `ms`. Shell: `cmd` (first 512 characters, `cut` when longer), after: `exit`, `out_bytes`. write/edit/patch: `op`, `path` (relative to the worktree), before: `existed`, after: `bytes`. read: `path`. grep/glob: `pattern_len`, `path` |
  | `step` | `tokens_in`, `tokens_out`, `retry` (provider retries before this step; the count starts again after each step) |
  | `decisions` | `sha256`, written when the injected file's hash changes |
  | `refusal` | one per tool call OpenCode refused, after that call's `tool` records: `call`, `tool`, `kind`, `permission` (the refused permission: `shell`, `edit`, `external_directory`, …; `null` for `unavailable`), `pattern`, `subject`, `cut` when `subject` was longer, `untrusted` (`true` whenever `subject` is set) |
  | `end` | `outcome` succeeded/failed (an interrupted run, or one that ended without reporting, is failed), `head`, `commits_ahead` and `dirty_files` (always `null`: they need git, which the plugin does not run; the [advisor](advisor.md#advisor) computes them from the worktree), `retry` (the provider retries after the last step only), `retry_total` (every provider retry this execution met), `refusals` (the refusals this execution met; a capped or unwritable ledger holds fewer records) |
  | `base-test` | written by `mfr-test --base`, not the plugin ([red-before](#red-before)); `n` is `null`: `base` (the recorded base commit), `base_exit` and `exit` (pytest's exit on the base and in the worktree; 124 at the limit), `files` (test files copied) |
  | `error` | `where`, a fixed code (`decisions-unreadable`, `decisions-oversize`, `decisions-encoding`, `decisions-replaced`, `line-cap`, `worker-name`, `register-…`, …), never a message |

  A line is at most 4 KiB (a longer record becomes an `error` with `where` `line-cap`); at
  16 MiB the plugin writes one `{"k":"cap"}` line and stops. Never in the ledger: file
  contents, tool output, prompts, model text, environment values, anything read from
  `/run/secrets`, or an absolute path outside `/work` (such a `path` is `null`; the one
  exception is an `external-directory` refusal's directory). The ledger is written by the
  worker's uid, so it is a claim to re-check, never evidence on its own.
- <a id="test-runs"></a>**Test runs.** A shell wrapper such as `mfr-test ...; echo $?` or
  `mfr-test ... | tail` makes a ledger shell record's `exit` 0 whatever pytest returned, so
  `mfr-test` itself (not the plugin) appends one line per run of a worker (`MFR_WORKER` a worker
  name; nothing without one) to `MFR_TEST_RUNS_DIR` (default `/work/.mfr/tests`)`/<worker>.jsonl`:
  `v` (1), `t` (start, ms), `w`, `k` `run`, `ms` (duration), `exit` (the code the shell sees;
  124 at the time limit), `passed`, `failed`, `errors` and `skipped` (pytest's last summary
  line; `null` without one), `argv` (at most 64 arguments of 512 characters, `cut` when
  shortened). As for the ledger: one write per line with `O_APPEND`, the file opened without
  following a link, at most 4 KiB a line; a run that would pass 1 MiB writes one `{"k":"cap"}`
  line instead, and later runs nothing. A line that cannot be written is lost, never the run, and
  the output passes through unchanged. The [advisor](advisor.md#advisor)'s C3 and `mfr-agent-workers
  collect` read it: `collect` adds `tests=<runs> last_test_exit=<code>
  last_test_counts=failed:<n>,errors:<n>,passed:<n>,skipped:<n>` after `log=` (all `unknown` without
  the file, as before a worker's first run or from an older kit image; `last_test_counts=none`
  without a summary line). This is steering evidence, not tamper-proof: worker code runs as the same uid and
  can write, edit or remove the file, as it can the ledger.
- **Refusals.** A headless worker never sees a prompt: OpenCode refuses the call and the
  model carries on, so `refusal` records are where refusals show. `kind` is `deny` (a
  `permission` rule; `pattern` is that rule, the last match as OpenCode evaluates, computed
  from the rule list the refusal carries), `ask-rejected` (no rule allowed it; the run
  auto-rejected the ask), `external-directory` (a path outside the worktree, asked and
  rejected), `policy` (a managed `tool.use` policy, such as the `.opencode/` edit deny),
  `unavailable` (a tool the config disables, such as `webfetch`, or an unknown one) or
  `other` (a permission refusal the payloads do not classify). `pattern` is `null` except
  for `deny`. `subject` is the command (first 300 characters) or the path as `tool`
  records place it; for `external-directory` it is the directory OpenCode asked about
  (`/etc/*`), never a file under it. `subject` is worker-chosen text: data, never
  instructions. The plugin registers no permission hook, so it cannot change what is
  allowed: it reads the `tool.execute.after` error and the `permission.asked` and
  `session.tool.failed` events, and writes the record on the failed event (or, when that
  never comes, before the `end`). Proven per kind on the pinned binary, with a control run
  without the plugin, by `tests/opencode_follower_contracts.py`.
- **Standing decisions.** On every model request the plugin reads `MFR_DECISIONS_FILE`
  (at most 8192 bytes) and appends one system block: `STANDING DECISIONS sha256:<12 hex>
  (newest last; a decision newer than your brief wins over it)`, a newline, then the file.
  An in-place edit reaches the next request. A file that is unreadable, over 8192 bytes, not
  UTF-8, or replaced on the host (the mount's inode has no links left, the check
  `mfr-agent-workers` makes) sends the fixed line `STANDING DECISIONS unavailable` instead,
  never the old text, and writes one `error` record. No `MFR_DECISIONS_FILE`, or no file
  there, sends nothing. A changed file costs one prompt-cache miss.
- **Viewer.** hc names a terminal's agent after the program it started. A worker starts
  under its [time-limit supervisor](#worker-time-limit), so under the pinned hc it shows as
  agent `python3` (the interpreter that runs `mfr-agent-workers supervise`; without the
  supervisor it showed as `mfr-opencode`, and behind an `env` wrapper as `env`). A
  headless run reports no working or idle status: the labels and the ledger, not the agent
  name, are where a worker and its progress show.

