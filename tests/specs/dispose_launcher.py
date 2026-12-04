"""Executable model of the site data-disposal launcher (the fifth specs model; the
operator contract is docs/deploy.md#data-disposal-launcher and docs/ingest.md#data-disposal).

What is modelled is main's `scripts/airgap/generations.sh dispose --execute`: the reader
proof, the replica record and the stop, the drain, the held-at-0 recheck, the
create-only Job and the check after it, and the exit trap that deletes this
run's unfinished Job (by its uid) and restores the agent;
also a rerun after a kill and the dry run that prints the plan digest. A step
is one kubectl call (or one module storage step) wherever a kill between two
of them leaves a different stored state. Every launcher step can be followed
by a kill (`kill -9`, a lost bastion: nothing of the script runs again).

Actors and the code each step stands for
----------------------------------------
Launcher `L<i>` (generations.sh, `DISPOSE_EXECUTE=true`):
  start     argument checks (all before any change), then the EXIT/INT/TERM/HUP/PIPE
            traps (`dispose_finish`) are armed before the preflight.
  pre       `job_unfinished ingest` / `job_unfinished generations` refusals; the
            uid the second check judged finished is kept (`_earlier_job`, empty
            when there was no Job).
  pre_del   the preflight delete (before any stop): skipped when the check saw no
            Job; else `delete_job_by_uid` conditional on the judged uid, then
            `job_state`: a Job with another uid (created since by another run)
            is not deleted and the run refuses.
  prove     `read_agent_state` and the proof at the top of the stop loop: the agent
            container is this release's verified digest (`A` here), not paused, every
            running replica on it (`verify_running_images`); a record next to a live
            count is stale and dropped; a record held at 0 is kept.
  stop      the merge patch conditional on the resourceVersion just read: the
            record (`disposal-prior-replicas`, `disposal-agent-image`) and
            `spec.replicas: 0` in one call, read back. A refused patch goes back to
            `prove` (read and prove again) until `AGENT_PATCH_ATTEMPTS` (3)
            attempts are used, then the run dies.
  drain     `wait --for=delete pod -l app=rag-agent` (bounded, 600 s), then
            `--readers-stopped` is that observation and the Job is rendered again.
  recheck   the held-at-0 read and the pod list after the final render: held at 0
            with this run's record, the recorded and the template image the proven
            one, no agent pod.
  create    `OWN_JOB_UID=$(kubectl create -f dist/generations-suspended.yaml ...)`:
            the Job with `spec.suspend: true` (it cannot start a pod), create-only,
            refused while any `job/generations` exists (the run dies with
            `OWN_JOB_UID` empty); the uid comes from the create's own output. A
            create whose output is no usable uid (`job_delete_options` fails)
            leaves a suspended Job this run cannot claim (a fault).
  postcheck the final check after the create: the recheck's read again; else the
            run dies and the exit deletes its never-started Job.
  start     `START_UNKNOWN=true`, then the merge patch `spec.suspend: false`
            carrying this run's uid (refused for any other uid), confirmed by its
            output: `OWN_JOB_STARTED=true`, `START_UNKNOWN=false`. A patch that fails,
            is refused or is interrupted leaves `START_UNKNOWN` set (a fault, or a
            signal: the trap runs after the patch returns).
  watch     `watch_one_shot_job` in a child (bounded, 3600 s).
  f_job     `dispose_finish`: with `START_UNKNOWN` nothing is deleted and the agent
            stays held, exit 1; else with `OWN_JOB_UID` `stop_own_job` (this run's
            Job, if unfinished, is deleted by a delete conditional on its uid; an
            accepted delete marks it; a failed request holds the agent at 0 and exits 1
            once the Job was started, and is only warned about while it never
            started); then any other unfinished `job/generations` (an earlier or
            another run's, or one this run could not claim) holds the agent and
            exits 1.
  f_read    `restore_agent`'s read at the top of its loop: no record, or a record
            beside a live count (stale), changes nothing; a template image other
            than the recorded one is not restored (exit 1).
  f_patch   the restore patch (count back, record removed) conditional on the
            resourceVersion of that read, read back; a refused patch goes back to
            `f_read` until `AGENT_PATCH_ATTEMPTS` attempts are used, then the record
            stays and the run exits 1; `rollout status` is the kube rollout step.
Job (`disposal.dispose_data` in the generations Job's pod; tests/specs/publication.py
owns its storage steps): S0 takes the publish lock (`E_LOCK_REFUSED`), returns on
an already retired build, compares the plan digest (`E_PLAN_CHANGED`); S1..S5 are one
step each over the stored stage `d` (tombstone retiring, data alias, snapshots,
data collection, tombstone retired); a resume continues at `d`. S1's serving-alias
recheck (`E_LIVE`) never refuses here: the serving alias is not modelled. A pod crash fails
the Job (`backoffLimit` 0) and releases the lock. A Job marked for deletion may
keep stepping until its pod is gone (the accepted-delete window).
A suspended Job takes no step.
Kube: agent pods terminate at 0 replicas and roll out to the template image
otherwise; a marked Job's pod stops and the Job is removed.
Publisher `P` (an ingest Job, `acquire_publish_lock` .. cutover): the lock is the
only exclusion against a disposal Job (`ingest.sh` does not check
`job/generations`); a cutover changes the plan a pre-tombstone digest covers.
Operator `O`: the dry run (the digest it prints), runs and reruns of the same
command, the delete by hand of a suspended `job/generations` the preflight
refuses (its message gives the command), and the documented recoveries named
in the configurations.
Environment: hand scaling of the agent, a deploy of another release, a hand
edit of the agent template, a new snapshot of the target, a second operator,
signals (INT/TERM/HUP, a vanished stdout reader: SIGPIPE), and faults (the
drain, Job-wait and delete bounds, a restore patch refused on every attempt, a
preflight failure, a create that returns no usable uid, a start patch that
fails before or after it applies).

The contract's invariants and the properties that state them
- readers back at their prior count after every exit: `SiteCountKept` and
  `OutageOnlyWhileDocumented` (state), `DisposalFinishes` (rerun converges);
- nothing deleted without the proof and the digest: `ReadersStoppedWhileJobMayDelete`,
  `NoUnawareReaderWhileJobRuns`, `DeletesOnlyUnderAMatchingDigest`;
- the outage is bounded to the documented window: `OutageOnlyWhileDocumented`; the
  drain and the Job wait end by their bound (a refusal when the agent was
  scaled back, else a timeout fault), and deadlock is checked;
- a resume never repeats a destructive step: `ResumeKeepsTheHeldRecord`; the Job's
  own steps resume from the tombstone (owned by tests/specs/publication.py);
- a refusal leaves the system as it was: `JobsDeletedOnlyByTheirRunOrFinished`, with
  `SiteCountKept` and `OutageOnlyWhileDocumented` for the agent;
- the next ordinary operation succeeds: `DisposalFinishes` and `NextPublishSucceeds`.

Abstractions (what the model cannot express)
- one agent Deployment whose pods are one value: none, or all on one image
  (no mixed rollout); a paused Deployment, an unreadable cluster and a
  non-numeric record are not modelled (each is a refusal before any change);
- images are this release's proven agent `A` and another release's `O`, which
  does not refuse a tombstoned build;
- the resourceVersion is a per-run "written by someone else since my read"
  flag; the plan digest is "still equals what the module recomputes";
- a Job's uid is its launcher index while that run lives (create-only: a new
  Job needs the old one gone, and only the other launcher can create one in a
  run's lifetime); the uid the preflight judged is a per-run flag that a
  removal of the Job turns stale;
- the stop and restore loops count their attempts, but the modelled writes
  (one environment move, the other launcher's) never exhaust the bound: only
  the restore fault (refused on every attempt, e.g. by status writes or API
  errors) reaches the exhausted restore, and the exhausted stop is not reached;
- the exit's delete, its bounded wait for the Job to go and the check for
  another unfinished Job after it are one step; the preflight delete and its
  wait are one step;
- the watcher's delete of a quota-refused Job (conditional on this run's uid)
  is not modelled: quota is not modelled;
- a suspended Job takes no step and has no pod; a start patch that applied
  but was not confirmed is a fault (a signal during the patch leaves the Job
  suspended);
- the module's storage steps, its keep-N and seal checks and the tombstone's
  contents are abstracted to the stage `d`; a new target snapshot changes the
  digest only up to S2 (later, S4's convergence refusal is not modelled);
- the dry run is itself a `generations` Job, here one operator step;
- the watcher child, its observers and messages are one wait; a second Ctrl-C,
  the deadline of the Job (86400 s) and the dry-run warning are not modelled;
- a hand scale to 0 beside a stale record is not modelled (its count comes back
  on the next disposal; a documented residual), nor are hand edits of the
  record annotations;
- the second operator in `two-launchers` is not killed;
- a site that runs the agent at 0 replicas (`want` is 1 or 2 in every state, so
  a recorded 0 and its restore without a rollout are not explored);
- the checks before the traps are armed (`enforce_product_rules`,
  `resolve_aliases`, `require_env`, `require_kc`): a rerun over a held agent that
  fails there exits with no restore, an exit the model does not have;
- the Job's internals, the publish lock, S0's lock refusal and already-retired
  return, and the preflight's ingest refusal carry no property here
  (tests/specs/publication.py owns the Job); `DeletesOnlyUnderAMatchingDigest`
  checks the S0 compare against a digest the environment invalidates, not
  the digest's contents;
- only spec writes make a run's resourceVersion stale (status writes are not
  modelled);
- the reader proof (`prove`) carries no property of its own: without it the
  restore's recorded-image check still holds another release's agent at 0,
  so removing the proof alone changes no verdict; serving a `retiring` build
  from an agent an operator restored by hand is not modelled.

Violations on main, pinned as expected: a deploy of another release during
the Job (`deploy-during-job`; a known limit docs/deploy.md#data-disposal-launcher
states); two overlapping runs where one run's exit restore, decided on a read
after the other run's stop, lands between that run's final held-at-0 check and
its start patch (`two-launchers`; the same section says to run one disposal at a
time); a hand scale in that same window (`restore-race`): a scale after the
final held-at-0 check, which the start patch follows at once, is the same as a
scale during the Job, an existing documented limit (no Kubernetes write binds
the Job to the Deployment's version).

A change to a modelled step updates this model, its Broken flags and their
tests in the same PR (docs/testing.md, executable specs).
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from typing import Any, NamedTuple

from tests.specs.checker import CRASH, ENV, STEP, Spec, Step

A, O = "A", "O"  # this release's proven agent image; another release's (not reader-aware)
WANT = 2  # the site's agent replica count at the start
BODY = ("pre", "pre_del", "prove", "stop", "drain", "recheck", "create", "postcheck", "start", "watch")
FINISH = ("f_job", "f_read", "f_patch")
# Launcher exits that leave the agent at 0 by contract: a kill (nothing runs),
# an unfinished Job that may still delete, a template that is not the proven
# image, a refused restore patch (each prints the command to finish by hand
# or says to rerun).
HOLDS = frozenset({"killed", "job-unfinished", "job-undeletable", "image-changed", "restore-failed",
                   "start-unknown"})
AGENT_PATCH_ATTEMPTS = 3  # generations.sh: the stop and the restore patch loops


class Agent(NamedTuple):
    replicas: int
    image: str  # the template's agent image
    prior: int | None = None  # disposal-prior-replicas
    proven: str | None = None  # disposal-agent-image
    pods: str | None = None  # the image every agent pod runs; None: no pod left


class Job(NamedTuple):
    owner: int  # the launcher that created it (its uid while that run lives)
    pc: str = "pending"  # pending | del | done
    ok: bool = True  # its --plan-digest equals what the module recomputes
    marked: bool = False  # a delete was accepted (deletionTimestamp)
    suspended: bool = False  # spec.suspend: created suspended and not started (no pod)


class Run(NamedTuple):
    pc: str = "pre"
    ok: bool = True  # the operator's digest still matches
    record: int | None = None  # the count the stop writes
    dirty: bool = False  # the Deployment was written by someone else since this run's last read of it
    attempt: int = 1  # the current patch loop's attempt (stop, restore)
    earlier: str = "none"  # `_earlier_job`: none (no Job at the check), judged (a finished Job), gone (removed since)
    applied: bool = False  # OWN_JOB_UID is set
    started: bool = False  # OWN_JOB_STARTED
    start_unknown: bool = False  # START_UNKNOWN
    created: bool = False  # ghost: this run's create created the Job
    restore: int | None = None  # the count f_read decided to put back


class State(NamedTuple):
    agent: Agent
    want: int  # the count the site runs (changed only by hand scaling or a deploy)
    job: Job | None
    d: int  # stored disposal stage: 0 none, 1 retiring, 2 alias, 3 snapshots, 4 collection, 5 retired
    lock: str | None  # the publish lock: "P" or "J"
    op_ok: bool  # the operator's last dry-run digest still matches
    pub: str  # publisher: idle | locked
    pubs: int  # concurrent publications started (budget)
    pub_after: bool  # a publication cut over after the build was retired
    runs: tuple[Run | None, ...]
    exit: str | None  # how the last launcher ended (ghost)
    env: int  # environment moves used (budget)


@dataclass(frozen=True)
class Config:
    name: str
    launchers: int = 1
    crashes: bool = True
    signals: bool = True
    faults: bool = True  # bounds, a failed delete request, a refused restore patch, a preflight failure
    job_crashes: bool = True
    publisher: bool = False  # a concurrent ingest (ENV) and the next ordinary one (STEP)
    snapshots: bool = False  # an operator snapshot of the target changes the digest
    hand_scale: str = ""  # "": none; "idle": only while no launcher runs and no Job is unfinished; "outside-job";
    # "before-start": as "outside-job" but not while the launcher's Job waits suspended for its start
    template_edit: bool = False  # a hand edit of the agent template to another release while held
    restore_window_edits: bool = False  # the edit may also fall between the restore's read and its patch
    foreign_deploy: bool = False  # a deploy of another release at any time
    env_budget: int = 1
    broken: frozenset[str] = frozenset()
    skip: frozenset[str] = frozenset()
    # Known violations on main: property -> what tracks the fix (in words).
    expected: tuple[tuple[str, str], ...] = ()
    witnesses: tuple[str, ...] = ()
    max_states: int = 400_000


def initial(cfg: Config) -> State:
    """This release's agent serves at the site's count; nothing is disposed of
    yet and the operator holds a fresh dry-run digest."""
    return State(Agent(WANT, A, pods=A), WANT, None, 0, None, True, "idle", 0, False,
                 (None,) * cfg.launchers, None, 0)


def _put(items: tuple, i: int, value: object) -> tuple:
    return items[:i] + (value,) + items[i + 1:]


def _unfinished(job: Job | None) -> bool:
    """`job_state`: present and not Complete/Failed, or its pod still runs."""
    return job is not None and job.pc != "done"


def _held(a: Agent) -> bool:
    return a.replicas == 0 and a.prior is not None


def _active(s: State) -> bool:
    return any(r is not None for r in s.runs)


def _write_agent(s: State, agent: Agent, by: int | None = None) -> State:
    """A write of the Deployment: every other run's proof read is now stale."""
    runs = tuple(r if r is None or i == by else r._replace(dirty=True) for i, r in enumerate(s.runs))
    return s._replace(agent=agent, runs=runs)


def _remove_job(s: State) -> State:
    """The Job is gone (its pods first): a run's judged uid no longer names a Job."""
    runs = tuple(r._replace(earlier="gone") if r is not None and r.earlier == "judged" else r for r in s.runs)
    return s._replace(job=None, lock=None if s.lock == "J" else s.lock, runs=runs)


def _stale_digest(s: State) -> State:
    """The plan the module recomputes changed (a cutover before the tombstone,
    a new snapshot of the target): the operator's digest, every run's and a
    Job's not yet past S0 no longer match."""
    job = s.job._replace(ok=False) if s.job is not None and s.job.pc == "pending" else s.job
    runs = tuple(None if r is None else r._replace(ok=False) for r in s.runs)
    return s._replace(op_ok=False, job=job, runs=runs)


# --- the launcher ---------------------------------------------------------------
# The guards are functions so that a sensitivity probe can remove one
# (tests/test_specs_dispose_launcher.py); a Broken flag is a Config field.


def _earlier_job_refuses(job: Job | None) -> bool:
    """The preflight's `job_unfinished generations` refusal."""
    return _unfinished(job)


def _record_to_write(cfg: Config, a: Agent) -> int:
    """A record held at 0 is kept (a resume); beside a live count it is stale
    and the live count is recorded."""
    honoured = a.prior is not None and (a.replicas == 0 or "stale_record_honoured" in cfg.broken)
    return a.prior if honoured and a.prior is not None else a.replicas


def _proof_holds(a: Agent) -> bool:
    """The agent container is this release's verified digest."""
    return a.image == A


def _stop_refused(run: Run) -> bool:
    """The stop patch carries the resourceVersion of the proof read."""
    return run.dirty


def _still_held(a: Agent, run: Run) -> bool:
    """The recheck after the final render."""
    return a.replicas == 0 and a.prior == run.record and a.pods is None and a.proven == A and a.image == A


def _unchanged_after_create(a: Agent, run: Run) -> bool:
    """The final check after the create (the same read as the recheck)."""
    return a.replicas == 0 and a.prior == run.record and a.pods is None and a.proven == A and a.image == A


def _stops_own_job() -> bool:
    """`stop_own_job` runs before the restore."""
    return True


def _earlier_job_holds() -> bool:
    """An unfinished Job this run did not create holds the agent."""
    return True


def _restore_refused(cfg: Config, run: Run) -> bool:
    """The restore patch carries the resourceVersion of the restore's read."""
    return run.dirty and "restore_patch_unconditional" not in cfg.broken


def _restorable(a: Agent) -> bool:
    """Only the recorded proven image is restored."""
    return a.image == a.proven


def _digest_matches(job: Job) -> bool:
    """The module's E_PLAN_CHANGED compare under the lock."""
    return job.ok



def launcher_steps(cfg: Config, s: State, i: int) -> Iterator[Step[State]]:
    run = s.runs[i]
    tag = f"L{i}" if cfg.launchers > 1 else "L"
    if run is None:
        return
    a = s.agent

    def go(state: State, pc: str, **change: Any) -> State:
        return state._replace(runs=_put(state.runs, i, run._replace(pc=pc, **change)))

    def end(state: State, why: str) -> State:
        return state._replace(runs=_put(state.runs, i, None), exit=why)

    def refuse(why: str) -> Step[State]:
        return Step(f"{tag}: refuse ({why})", go(s, "f_job"))

    pc = run.pc
    by_name = "jobs_deleted_by_name" in cfg.broken
    if pc == "pre":
        if s.pub != "idle":
            yield refuse("job/ingest unfinished")
        elif _earlier_job_refuses(s.job):
            assert s.job is not None
            yield refuse("an earlier job/generations suspended" if s.job.suspended else
                         "an earlier job/generations unfinished")
        else:
            earlier = "none" if s.job is None else "judged"
            yield Step(f"{tag}: no unfinished job/generations", go(s, "pre_del", earlier=earlier))
        if cfg.faults:
            yield Step(f"fault: {tag} preflight fails (registry, render)", go(s, "f_job"), ENV)
    elif pc == "pre_del":
        if by_name and s.job is not None:
            # The defect: the delete is by name, so it removes whatever job/generations exists now.
            if s.job.pc == "done":
                yield Step(f"{tag}: earlier finished job/generations deleted", go(_remove_job(s), "prove",
                                                                                  earlier="none"))
            else:
                yield Step(f"{tag}: job/generations deleted (unfinished)",
                           go(s._replace(job=s.job._replace(marked=True)), "prove", earlier="none"))
        elif run.earlier == "none" or by_name:
            yield Step(f"{tag}: no earlier job/generations was judged; no delete", go(s, "prove"))
        elif run.earlier == "gone":
            # The uid-bound delete finds no Job of that uid; `job_state` judges what is there.
            if s.job is None:
                yield Step(f"{tag}: the judged job/generations is gone", go(s, "prove", earlier="none"))
            else:
                yield refuse("another job/generations was created after the check")
        elif s.job is not None and s.job.pc == "done":
            yield Step(f"{tag}: earlier finished job/generations deleted by its uid",
                       go(_remove_job(s), "prove", earlier="none"))
        elif s.job is not None:  # reachable only when the check's refusal is removed (a probe)
            yield Step(f"{tag}: job/generations deleted by its uid (unfinished)",
                       go(s._replace(job=s.job._replace(marked=True)), "prove", earlier="none"))
    elif pc == "prove":
        if not _proof_holds(a):
            yield refuse("the agent is not this release's proven image")
        elif a.replicas > 0 and a.pods != A:
            yield refuse("a running replica is not on the proven image")
        else:
            record = _record_to_write(cfg, a)
            yield Step(f"{tag}: agent proven; record {record}", go(s, "stop", record=record, dirty=False))
    elif pc == "stop":
        if _stop_refused(run):
            if run.attempt < AGENT_PATCH_ATTEMPTS:
                yield Step(f"{tag}: stop patch refused; read and prove again", go(s, "prove", attempt=run.attempt + 1))
            else:
                yield refuse("the stop patch was refused on every attempt")
        else:
            agent = a._replace(replicas=0, prior=run.record, proven=A)
            yield Step(f"{tag}: record {run.record} and scale to 0", go(_write_agent(s, agent, i), "drain", attempt=1))
    elif pc == "drain":
        if a.pods is None:
            yield Step(f"{tag}: no agent pod left; readers stopped; render", go(s, "recheck"))
        elif a.replicas > 0:  # scaled back meanwhile: the bounded wait ends the run
            yield refuse("agent pods still present after the bound")
        elif cfg.faults:
            yield Step(f"fault: {tag} agent pods still present after the bound", go(s, "f_job"), ENV)
    elif pc == "recheck":
        if _still_held(a, run):
            yield Step(f"{tag}: still held at 0 with no pod", go(s, "create"))
        else:
            yield refuse("no longer held at 0")
    elif pc == "create":
        if s.job is None:
            job = Job(owner=i, ok=run.ok, suspended="job_created_running" not in cfg.broken)
            yield Step(f"{tag}: Job created", go(s._replace(job=job), "postcheck", applied=True, created=True))
            if cfg.faults:
                yield Step(f"fault: {tag} the create returns no usable uid",
                           go(s._replace(job=job), "f_job", created=True), ENV)
        else:
            # The defect also set the run's Job flag before a create another Job refused.
            yield Step(f"{tag}: create refused (a job/generations exists)", go(s, "f_job", applied=by_name))
    elif pc == "postcheck":
        if _unchanged_after_create(a, run):
            yield Step(f"{tag}: still held at 0 on the proven image after the create", go(s, "start"))
        else:
            yield refuse("the agent changed after the held-at-0 recheck")
    elif pc == "start":
        if s.job is None or s.job.owner != i:  # reachable only under jobs_deleted_by_name
            yield Step(f"{tag}: start patch refused (no Job of this uid)", go(s, "f_job", start_unknown=True))
            return
        started = s._replace(job=s.job._replace(suspended=False))
        yield Step(f"{tag}: Job started (patch conditional on its uid)", go(started, "watch", started=True))
        if cfg.faults:
            yield Step(f"fault: {tag} start patch fails; not applied", go(s, "f_job", start_unknown=True), ENV)
            yield Step(f"fault: {tag} start patch applied; not confirmed", go(started, "f_job", start_unknown=True),
                       ENV)
    elif pc == "watch":
        if s.job is None or s.job.owner != i or s.job.pc == "done":
            yield Step(f"{tag}: Job ended", go(s, "f_job"))
        elif cfg.faults:
            yield Step(f"fault: {tag} Job wait times out", go(s, "f_job"), ENV)
    elif pc == "f_job":
        # Own: the Job of the uid this run's create returned (by name under the defect).
        own = run.applied and s.job is not None and (s.job.owner == i or by_name)
        if run.start_unknown:
            yield Step(f"{tag}: start not confirmed; nothing deleted; agent held; exit 1", end(s, "start-unknown"))
        elif own and _unfinished(s.job) and _stops_own_job():
            assert s.job is not None
            yield Step(f"{tag}: unfinished Job delete accepted", go(s._replace(job=s.job._replace(marked=True)),
                                                                     "f_read", attempt=1))
            if cfg.faults:
                if "restore_after_failed_job_delete" in cfg.broken:
                    yield Step(f"fault: {tag} Job delete request fails; restore anyway", go(s, "f_read", attempt=1),
                               ENV)
                elif run.started:
                    yield Step(f"fault: {tag} Job delete request fails; agent held", end(s, "job-undeletable"), ENV)
                else:
                    yield Step(f"fault: {tag} never-started Job's delete request fails; restore",
                               go(s, "f_read", attempt=1), ENV)
        elif not own and _unfinished(s.job) and _earlier_job_holds():
            yield Step(f"{tag}: a job/generations this run did not create is unfinished; agent held; exit 1",
                       end(s, "job-unfinished"))
        else:
            yield Step(f"{tag}: no Job running", go(s, "f_read", attempt=1))
    elif pc == "f_read":
        if a.prior is None:
            yield Step(f"{tag}: no record; exit", end(s, "ok"))
        elif a.replicas != 0 and "stale_record_honoured" not in cfg.broken:
            yield Step(f"{tag}: stale record beside {a.replicas} replica(s) left; exit", end(s, "ok"))
        elif not _restorable(a):
            yield Step(f"{tag}: template is not the proven image; agent held; exit 1", end(s, "image-changed"))
        else:
            yield Step(f"{tag}: restore {a.prior} decided", go(s, "f_patch", restore=a.prior, dirty=False))
    elif pc == "f_patch":
        assert run.restore is not None
        if _restore_refused(cfg, run):
            if run.attempt < AGENT_PATCH_ATTEMPTS:
                yield Step(f"{tag}: restore patch refused; read again", go(s, "f_read", attempt=run.attempt + 1))
            else:
                yield Step(f"{tag}: restore patch refused on every attempt; agent held", end(s, "restore-failed"))
        else:
            agent = a._replace(replicas=run.restore, prior=None, proven=None)
            yield Step(f"{tag}: agent restored to {run.restore}; record removed; exit",
                       end(_write_agent(s, agent, i), "ok"))
        if cfg.faults:
            yield Step(f"fault: {tag} restore patch refused on every attempt; agent held", end(s, "restore-failed"),
                       ENV)
    # Signals: a trapped exit takes the restore path; inside it they are ignored.
    if cfg.signals and pc in BODY:
        # At `start` START_UNKNOWN is set: the trap runs once the patch returns.
        yield Step(f"{tag}: INT/TERM/HUP", go(s, "f_job", start_unknown=pc == "start"), ENV)
        if "pipe_not_trapped" in cfg.broken:
            yield Step(f"{tag}: stdout reader gone: SIGPIPE kills the script", end(s, "pipe"), ENV)
        else:
            yield Step(f"{tag}: stdout reader gone: SIGPIPE", go(s, "f_job", start_unknown=pc == "start"), ENV)
    if cfg.signals and pc in FINISH and "restore_killed_by_pipe" in cfg.broken:
        yield Step(f"{tag}: session gone: SIGPIPE kills the restore", end(s, "pipe"), ENV)
    if cfg.crashes and (i == 0 or cfg.launchers == 1):
        yield Step(f"{tag}: killed at {pc}", end(s, "killed"), CRASH)


# --- the Job, kube, the publisher -------------------------------------------------


def job_steps(cfg: Config, s: State) -> Iterator[Step[State]]:
    job = s.job
    if job is None or job.pc == "done" or job.suspended:
        return
    done = s._replace(job=job._replace(pc="done"))
    if job.pc == "pending":
        if s.lock is not None:
            yield Step("J: S0 E_LOCK_REFUSED", done)
        elif s.d == 5:
            yield Step("J: S0 already retired", done)
        elif not _digest_matches(job):
            yield Step("J: S0 E_PLAN_CHANGED", done)
        else:
            yield Step("J: S0 lock taken; plan digest matches", s._replace(job=job._replace(pc="del"), lock="J"))
    elif job.pc == "del":
        names = ("S1 tombstone retiring", "S2 data alias deleted", "S3 snapshots deleted",
                 "S4 data collection deleted", "S5 tombstone retired")
        if s.d < 4:
            yield Step(f"J: {names[s.d]}", s._replace(d=s.d + 1))
        else:
            yield Step(f"J: {names[4]}; unlock", s._replace(d=5, lock=None, job=job._replace(pc="done")))
        if cfg.job_crashes:
            yield Step("J: pod crashes; Job failed", s._replace(lock=None, job=job._replace(pc="done")), CRASH)


def kube_steps(s: State) -> Iterator[Step[State]]:
    a = s.agent
    if a.replicas == 0 and a.pods is not None:
        yield Step("kube: agent pods terminate", s._replace(agent=a._replace(pods=None)))
    if a.replicas > 0 and a.pods != a.image:
        yield Step(f"kube: agent rolls out on {a.image}", s._replace(agent=a._replace(pods=a.image)))
    if s.job is not None and s.job.marked:
        yield Step("kube: the deleted Job's pod stops; Job removed", _remove_job(s))


def publisher_steps(cfg: Config, s: State) -> Iterator[Step[State]]:
    if not cfg.publisher:
        return
    if s.pub == "idle" and s.lock is None:
        if s.d == 5 and not s.pub_after and not _active(s):
            yield Step("P: the next ordinary ingest takes the publish lock", s._replace(pub="locked", lock="P"))
        elif s.d < 5 and s.pubs < 1:
            yield Step("P: a concurrent ingest takes the publish lock",
                       s._replace(pub="locked", lock="P", pubs=s.pubs + 1), ENV)
    elif s.pub == "locked":
        state = s._replace(pub="idle", lock=None)
        if s.d == 0:
            state = _stale_digest(state)
        if s.d == 5:
            state = state._replace(pub_after=True)
        yield Step("P: cut over; unlock", state)
        yield Step("P: crashes; unlock", s._replace(pub="idle", lock=None), CRASH)


# --- the operator and the environment ----------------------------------------------


def operator_steps(cfg: Config, s: State) -> Iterator[Step[State]]:
    if _active(s):
        if cfg.launchers > 1 and s.runs[1] is None and s.env < cfg.env_budget:
            yield Step("E: a second operator runs the same command",
                       s._replace(runs=_put(s.runs, 1, Run(ok=s.op_ok)), env=s.env + 1), ENV)
        return
    if not s.op_ok and not _unfinished(s.job):
        yield Step("O: dry run prints the current digest", s._replace(op_ok=True))
    quiet = s.pub == "idle" and not _unfinished(s.job)
    pending = s.d < 5 or _held(s.agent) or s.agent.replicas != s.want
    if quiet and pending:
        yield Step("O: dispose --execute", s._replace(runs=_put(s.runs, 0, Run(ok=s.op_ok))))
    elif not quiet:
        # The documented rerun while an ingest or the earlier Job is unfinished: it refuses.
        yield Step("O: rerun while a Job is unfinished", s._replace(runs=_put(s.runs, 0, Run(ok=s.op_ok))), ENV)
    if s.job is not None and s.job.suspended:
        # The preflight's refusal names it: a suspended Job never ran; delete it by hand.
        yield Step("O: delete the suspended job/generations by hand", _remove_job(s))
    if cfg.template_edit and s.agent.image != A and not _unfinished(s.job):
        # The documented recovery: the release's agent is deployed again at the site's count.
        yield Step("O: deploy this release's agent again", s._replace(agent=s.agent._replace(image=A, replicas=s.want)))


def environment(cfg: Config, s: State) -> Iterator[Step[State]]:
    a = s.agent
    budget = s.env < cfg.env_budget
    if cfg.hand_scale and budget:
        # "outside-job": also inside a launcher run while no Job may run: the
        # recheck-to-create window and, while the Job is suspended, the
        # check-to-start window included; "before-start" leaves the second out.
        inside = cfg.hand_scale in ("outside-job", "before-start")
        no_job = not _unfinished(s.job) or cfg.hand_scale == "outside-job" and s.job is not None and s.job.suspended
        free = no_job and (not _active(s) or inside)
        if free and (a.replicas != 1 or s.want != 1):
            yield Step("E: the agent is scaled to 1 by hand",
                       _write_agent(s, a._replace(replicas=1), None)._replace(want=1, env=s.env + 1), ENV)
    restoring = any(r is not None and r.pc in ("f_read", "f_patch") for r in s.runs)
    if cfg.template_edit and budget and _held(a) and a.image == A and (cfg.restore_window_edits or not restoring):
        yield Step("E: the agent template is edited to another release",
                   _write_agent(s, a._replace(image=O))._replace(env=s.env + 1), ENV)
    if cfg.foreign_deploy and budget and a.image == A:
        yield Step("E: deploy.sh of another release",
                   _write_agent(s, a._replace(image=O, replicas=s.want))._replace(env=s.env + 1), ENV)
    if cfg.snapshots and s.d <= 2 and s.op_ok:
        yield Step("E: a new snapshot of the target", _stale_digest(s), ENV)


def successors(cfg: Config, s: State) -> Iterator[Step[State]]:
    for i in range(cfg.launchers):
        yield from launcher_steps(cfg, s, i)
    yield from job_steps(cfg, s)
    yield from kube_steps(s)
    yield from publisher_steps(cfg, s)
    yield from operator_steps(cfg, s)
    yield from environment(cfg, s)


# --- properties --------------------------------------------------------------------


def quiescent(s: State) -> bool:
    return not _active(s) and not _unfinished(s.job) and s.pub == "idle"


def _restored(s: State) -> bool:
    """Not held, running when the site runs it, every pod on the template.
    The count itself is SiteCountKept's; a record beside a live count is
    stale and harmless (the next stop replaces it)."""
    a = s.agent
    return not _held(a) and (a.replicas > 0) == (s.want > 0) and a.pods == (a.image if a.replicas else None)


INVARIANTS = {
    # While a Job that may delete (started, not yet told to stop) exists, no
    # agent is scheduled or running (the reader stop the attestation claims).
    # A suspended Job cannot start a pod.
    "ReadersStoppedWhileJobMayDelete": lambda s: not (_unfinished(s.job) and not s.job.marked
                                                      and not s.job.suspended) or (
        s.agent.replicas == 0 and s.agent.pods is None),
    # No pod of an agent that does not refuse a tombstoned build runs beside
    # a Job, marked or not.
    "NoUnawareReaderWhileJobRuns": lambda s: not _unfinished(s.job) or s.agent.pods != O,
    # The agent runs the site's count, or is held at 0 by a record of that count.
    "SiteCountKept": lambda s: s.agent.replicas == s.want or (s.agent.replicas == 0 and s.agent.prior == s.want),
    # The agent is down only inside a launcher run or a documented hold.
    "OutageOnlyWhileDocumented": lambda s: not (s.agent.replicas == 0 and s.want > 0) or _active(s)
    or s.exit in HOLDS,
    # The Job's destructive steps run only under the digest the operator reviewed.
    "DeletesOnlyUnderAMatchingDigest": lambda s: s.job is None or s.job.pc != "del" or s.job.ok,
}


def _deleted_job(s: State, t: State) -> Job | None:
    """The Job a step removed or marked, if any."""
    if s.job is None or (t.job is not None and t.job.owner == s.job.owner and t.job.marked == s.job.marked):
        return None
    return s.job


def _launcher_of(st: Step[State]) -> int | None:
    label = st.label.removeprefix("fault: ")
    if label.startswith("L: "):
        return 0
    if label.startswith(("L0: ", "L1: ")):
        return int(label[1])
    return None


def _no_foreign_job_deleted(s: State, st: Step[State]) -> bool:
    i = _launcher_of(st)
    gone = _deleted_job(s, st.target)
    if i is None or gone is None or st.kind != STEP:
        return True
    run = s.runs[i]
    return not _unfinished(gone) or (run is not None and run.created and gone.owner == i)


def _record_kept(s: State, st: Step[State]) -> bool:
    a, b = s.agent, st.target.agent
    return not (_held(a) and b.prior is not None and b.replicas == 0) or b.prior == a.prior


TRANSITIONS = {
    # A launcher deletes only a finished Job or the one its own create created.
    "JobsDeletedOnlyByTheirRunOrFinished": _no_foreign_job_deleted,
    # A rerun never writes a new count over a record the agent is held by.
    "ResumeKeepsTheHeldRecord": _record_kept,
}


def disposal_finished(s: State) -> bool:
    return quiescent(s) and s.d == 5 and _restored(s)


RECOVERABLE = {
    # Reruns of the same command (and a dry run) retire the build and bring
    # the agent back; in template-edit the operator's documented redeploy is
    # one of the ordinary steps.
    "DisposalFinishes": disposal_finished,
    # Then the next ordinary publication cuts over.
    "NextPublishSucceeds": lambda s: disposal_finished(s) and s.pub_after,
}


def _at(s: State, pc: str) -> bool:
    return any(r is not None and r.pc == pc for r in s.runs)


WITNESSES = {
    "retired-and-restored": disposal_finished,
    "published-after": lambda s: s.pub_after,
    "resume-keeps-record": lambda s: _at(s, "stop") and _held(s.agent) and s.exit == "killed",
    "held-by-kill": lambda s: not _active(s) and _held(s.agent) and s.exit == "killed",
    "held-by-unfinished-job": lambda s: s.exit == "job-unfinished" and _held(s.agent),
    "held-by-undeletable-job": lambda s: s.exit == "job-undeletable" and _unfinished(s.job),
    "restore-failed": lambda s: s.exit == "restore-failed",
    "marked-job-steps": lambda s: s.job is not None and s.job.marked and s.job.pc == "del",
    "restored-beside-marked-job": lambda s: s.job is not None and s.job.marked and s.agent.replicas > 0,
    "resumed-disposal": lambda s: s.job is not None and s.job.pc == "del" and 0 < s.d < 5 and s.exit is not None,
    "refused-after-stop": lambda s: _at(s, "f_job") and _held(s.agent) and s.job is None,
    "plan-changed": lambda s: s.job is not None and s.job.pc == "done" and not s.job.ok and s.d == 0,
    "lock-refused": lambda s: s.job is not None and s.job.pc == "pending" and s.lock == "P",
    "stale-record": lambda s: s.agent.prior is not None and s.agent.replicas > 0,
    "stale-record-replaced": lambda s: _at(s, "drain") and s.want == 1 and s.agent.prior == 1,
    "image-changed-hold": lambda s: s.exit == "image-changed" and _held(s.agent),
    "second-launcher": lambda s: all(r is not None for r in s.runs) and len(s.runs) > 1,
    "foreign-agent": lambda s: s.agent.pods == O,
}

_CORE_WITNESSES = ("retired-and-restored", "resume-keeps-record", "held-by-kill", "held-by-unfinished-job",
                   "held-by-undeletable-job", "restore-failed", "marked-job-steps", "restored-beside-marked-job",
                   "resumed-disposal", "refused-after-stop")

CONFIGS = {
    # One launcher killed after any step, signals, Job pod crashes and the
    # bounds; reruns converge.
    "core": Config("core", witnesses=_CORE_WITNESSES),
    # A concurrent ingest and new snapshots of the target change the digest
    # or take the lock; the next ordinary ingest after the disposal.
    "publish": Config("publish", publisher=True, snapshots=True,
                      witnesses=("plan-changed", "lock-refused", "published-after", "retired-and-restored")),
    # The agent scaled by hand between runs (also after a kill): a record
    # beside a live count is stale.
    "hand-scale": Config("hand-scale", signals=False, hand_scale="idle",
                         witnesses=("stale-record", "stale-record-replaced", "retired-and-restored")),
    # The template edited to another release while the agent is held; the
    # documented recovery deploys this release's agent again.
    "template-edit": Config("template-edit", signals=False, template_edit=True,
                            witnesses=("image-changed-hold", "retired-and-restored")),
    # Known limits on main (docs/deploy.md#data-disposal-launcher), kept out
    # of the flag configurations. A hand scale and a template edit at any time
    # no Job may run: the recheck-to-create, check-to-start and restore
    # read-to-patch windows included.
    "restore-race": Config("restore-race", signals=False, hand_scale="outside-job", template_edit=True,
                           restore_window_edits=True,
                           expected=(("ReadersStoppedWhileJobMayDelete", ("a hand scale after the final "
                                                                          "held-at-0 check, which the start "
                                                                          "patch follows at once, is the same "
                                                                          "as a scale during the Job, an "
                                                                          "existing documented limit: no "
                                                                          "Kubernetes write binds the Job to "
                                                                          "the Deployment's version")),),
                           witnesses=("stale-record", "retired-and-restored")),
    # The same hand scale except between the final held-at-0 check and the start
    # (the window restore-race pins): the recheck-to-create window and the
    # restore's read-to-patch window included.
    "scale-before-start": Config("scale-before-start", signals=False, hand_scale="before-start",
                                 witnesses=("stale-record", "retired-and-restored")),
    # deploy.sh of another release at any time, also during the Job.
    "deploy-during-job": Config("deploy-during-job", signals=False, foreign_deploy=True,
                                skip=frozenset({"DisposalFinishes"}),
                                expected=(("ReadersStoppedWhileJobMayDelete", ("deploy.sh checks neither the "
                                                                              "record nor an unfinished "
                                                                              "job/generations (known limit)")),
                                          ("NoUnawareReaderWhileJobRuns", ("the same: it brings back the agent "
                                                                          "it deploys (known limit)"))),
                                witnesses=("foreign-agent",)),
    # A second operator runs the same command while the first one runs.
    "two-launchers": Config("two-launchers", launchers=2, signals=False, faults=False, job_crashes=False,
                            expected=(("ReadersStoppedWhileJobMayDelete", ("two overlapping runs: one run's "
                                                                          "exit restore, decided on a read "
                                                                          "after the other run's stop, lands "
                                                                          "between that run's final held-at-0 "
                                                                          "check and its start patch (not "
                                                                          "bound to the Deployment's version): "
                                                                          "its Job runs beside readers (the "
                                                                          "docs say to run one disposal at a "
                                                                          "time)")),),
                            witnesses=("second-launcher", "retired-and-restored")),
    # The same without the reader property two overlapping runs break
    # (pinned in two-launchers): which Job a run deletes.
    "two-launchers-jobs": Config("two-launchers-jobs", launchers=2, signals=False, faults=False,
                                 job_crashes=False, skip=frozenset({"ReadersStoppedWhileJobMayDelete"}),
                                 witnesses=("second-launcher", "retired-and-restored")),
}


@dataclass(frozen=True)
class Broken:
    """A reproduction of a real past defect: the change it undoes, the
    configuration that reaches it, the property that must catch it, how it
    was found and what fixed it."""

    config: str
    catches: str
    source: str
    fix: str
    consequences: tuple[str, ...] = ()
    extra: frozenset[str] = field(default_factory=frozenset)


BROKEN = {
    "restore_killed_by_pipe": Broken(
        "core", "OutageOnlyWhileDocumented",
        "found before merge: a dropped bastion session (HUP with the terminal gone) entered the restore, "
        "whose first message raised SIGPIPE and killed it, leaving the agent at 0 with its record",
        "the restore ignores SIGPIPE and output errors"),
    "pipe_not_trapped": Broken(
        "core", "OutageOnlyWhileDocumented",
        "found in review: under dash a stdout reader that went away after the reader stop made the next "
        "message raise SIGPIPE in the script body, which had no trap for it: no restore ran",
        "PIPE is trapped where INT, TERM and HUP are"),
    "stale_record_honoured": Broken(
        "hand-scale", "SiteCountKept",
        "found in review: a replica record left by a killed run was honoured beside the count the agent "
        "was brought back to by hand: kept by the next stop and applied by a run that only refused",
        "the record is honoured only while the agent is held at 0"),
    "restore_after_failed_job_delete": Broken(
        "core", "ReadersStoppedWhileJobMayDelete",
        "found in review: when the delete request for the run's own unfinished Job failed, the exit path "
        "restored the agent while that Job could still delete",
        "a failed or unreadable delete request keeps the agent at 0 with its record"),
    "restore_patch_unconditional": Broken(
        "scale-before-start", "SiteCountKept",
        "escaped to main, found by this model: the restore patch was not conditional on the version its "
        "read saw, so a hand scale between the read and the patch was overwritten (and a template edited "
        "there was restored beside a Job whose delete was accepted)",
        "the restore patch carries the read's resourceVersion; a refused patch reads again and repeats "
        "every check, within the attempt bound, and the record stays when it is not restored"),
    "jobs_deleted_by_name": Broken(
        "two-launchers-jobs", "JobsDeletedOnlyByTheirRunOrFinished",
        "escaped to main, found by this model and its review: a run deleted another run's unfinished Job: "
        "the run's Job flag was set before an apply another Job refused, the exit deleted by name, and the "
        "preflight check and delete were two calls, so the delete removed whatever Job existed by then",
        "the Job is created, never applied, and its uid comes from the create's output; the exit and the "
        "preflight delete only by a delete conditional on a uid (this run's, the one judged finished); "
        "another unfinished Job holds the agent"),
    "job_created_running": Broken(
        "scale-before-start", "ReadersStoppedWhileJobMayDelete",
        "found by this model and its review: nothing bound the create to the held-at-0 recheck's read, so a "
        "hand scale between them ran the Job beside readers until the check after the create deleted it",
        "the Job is created suspended and started, by a patch conditional on its uid, only after the final "
        "held-at-0 check"),
}


def spec(cfg: Config) -> Spec[State]:
    skip = set(cfg.skip) | (set() if cfg.publisher else {"NextPublishSucceeds"})
    return Spec(
        name=cfg.name + ("" if not cfg.broken else " +" + ",".join(sorted(cfg.broken))),
        initial=(initial(cfg),),
        successors=lambda s: successors(cfg, s),
        invariants={k: v for k, v in INVARIANTS.items() if k not in skip},
        quiescent=quiescent,
        transition_invariants={k: v for k, v in TRANSITIONS.items() if k not in skip},
        recoverable={k: v for k, v in RECOVERABLE.items() if k not in skip},
        witnesses={k: WITNESSES[k] for k in cfg.witnesses},
        max_states=cfg.max_states,
    )


def broken_config(flag: str) -> Config:
    b = BROKEN[flag]
    return replace(CONFIGS[b.config], broken=frozenset({flag}) | b.extra)
