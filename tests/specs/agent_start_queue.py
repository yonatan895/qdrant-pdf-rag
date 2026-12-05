"""Executable model of the agents VM's paced start queue, its duplicate detection and
start's name refusal (docs/agents-vm.md#paced-starts, #task-briefs and
#retention-and-disk; the code is images/devkit/bin/mfr-agent-workers).

Two machines share one state type; each configuration runs one of them.

The queue (configurations "queue" and "late-entry")
---------------------------------------------------
Ticket i stands for one worker's supervisor (`supervise --queue`), tickets in start
order (older first; a ticket an operator adds later is the youngest).
  Q<i>: enters        `StartQueue._enter`: the staging file is locked, then renamed to
                      wait-<ticket>; before it, the supervisor has no file (phase out: hc
                      launched it and it is still starting up).
  Q<i>: removes the dead wait file of ticket <j>
                      `_head` via `_alive`: an older wait file whose lock can be taken
                      belongs to a dead supervisor and is unlinked; a live older one makes
                      the pass sleep (no step).
  Q<i>: oldest live ticket; locks slot-<k>
                      `_head` found no older wait file and `_slot` locked the first free
                      slot (one step: the head scan and the lock are one window).
  Q<i>: reads last-start: the stagger is (not) over
                      `_since_last_start` (a read: changes nothing stored).
  Q<i>: closes slot-<k> and sleeps              below --stagger: `os.close(slot)`, sleep, and
                      the next pass (the decision is the earlier read's).
  Q<i>: writes last-start                       `_mark_start`.
  Q<i>: removes its wait file                   `wait`'s `finally: _leave()`.
  Q<i>: starts its worker                       `supervise`: `subprocess.Popen(command)`; the
                      slot's descriptor stays open in the supervisor, the worker does not
                      inherit it.
  W<i>: worker ends; supervisor exits           the supervisor returns the worker's code and
                      exits: the kernel frees its slot.
  W<i>: orphaned worker ends                    a worker whose supervisor was killed.
Clock T (ordinary steps: time always passes): the stagger passes; 60 s pass since the
last model retry (`recent_retry` stops holding).
Operator O: a task whose supervisor ended before its worker started is started again
(a new `start`, so a new, youngest ticket) while no other ticket of that task waits or
ran, once an earlier restart entered the queue (two restarts racing to enter are the late
entry of "late-entry").
Environment E: a worker records a model retry (`recent_retry` then holds every pass at
its top); `hc kill` of a queued supervisor (SIGTERM: `Stopped` inside `wait`, whose
`finally` removes the wait file; after `wait` returned and before the worker started,
`Stopped` leaves `supervise` uncaught: the process ends, no worker).
Crash Q<i>: killed (SIGKILL, an OOM kill): the wait file stays, unlocked (dead), the
slot's lock is freed by the kernel, and a worker already started runs on: `supervise`
sets no parent-death signal, and `subprocess.Popen` keeps it in the supervisor's
process group, so nothing in the code ends it (reproduced with a real supervisor and
SIGKILL, without hc; under hc's terminal the kernel's hangup to the terminal's
foreground group may still end it: not reproduced, no hc in the unit lane).

start (configurations "start", "restart", "batches", "interleaved", "pruned", "pruned-deleted")
-----------------------------------------------------------------------------------------------
A tasks file of two lines, a and b; names are <prefix>-<id> with prefix w (the
default), x or y (other prefixes). Run S<j> is one `start` process (`start()`):
  S<j>: names and briefs checked   `refuse_duplicates` (unless --allow-duplicate), then
                      for every line: a worktree, brief or meta record of that name refuses
                      the whole batch, and so does `gitlab_allows`: when
                      `refs/remotes/origin/agents/<name>` holds a commit --base lacks, GitLab is
                      asked again (a fresh fetch); the branch still there refuses, a branch
                      GitLab deleted removes the stale ref (its own step) and the check goes on
                      (`disk_guard`, `work_lock(shared)`, `exclude_scratch` and
                      `standing_decisions` are not modelled).
  S<j>: refused (...)              `Refused`: exit 2, nothing written.
  S<j>: claims <name>              `claim`: the meta record, linked into place only where
                      none is, for every line in order, before any brief: of starts of one
                      name at once exactly one claims it; the loser refuses and drops only
                      what it claimed itself.
  S<j>: writes the brief of <name>             `write_brief` (brief and config together).
  S<j>: warm-up done / the warm-up fails       `warm_up`: a failure is `Refused`, and every
                      name this start claimed goes (`drop_brief`, one step per name).
  S<j>: adds the worktree of <name>            `git worktree add -b agents/<name>`.
  S<j>: worktree of <name> fails               a failed git step: `start=failed
                      step=worktree`; then that name's brief, config and meta record go (and
                      a branch git made at the base), next line; a path that exists drops
                      nothing.
  S<j>: hc run --bg <name>                     the worker's terminal: its supervisor and
                      worker (the queue above, abstracted to "the worker runs").
  S<j>: exits                                  after its last line (exit 0, or 1 when a line
                      failed).
Crash S<j>: killed between two of those steps (the shared lock is freed by the kernel; the
cleanup of a failed start is an exception handler, which a kill skips).
Operator O (ordinary steps, while no start runs): rerun the lines that never started (what
`start` printed as started is left out) under prefix w, or ("start", "batches",
"interleaved", "pruned") under the first other prefix none of those names used; prune: a
name a stopped start left with a meta record and no worktree goes at any age (its
no-worktree proof), and a name whose worktree exists but whose worker never ran goes under
`--force` (or once its age passed).
Environment E: the next warm-up or worktree step fails; an operator reruns the file
with an edited brief for a under the same prefix, after the first start ended
("batches") or while it runs ("interleaved"); a second batch with the same briefs
under prefix x; a batch whose two lines carry the same brief; GitLab deletes a branch it
held ("pruned").

The contract's properties and the names that state them
- at most --max-parallel workers run: AtMostMaxParallelRun; the supervisors past the
  queue hold distinct slots, at most --max-parallel: AtMostMaxParallelPastTheQueue;
- the oldest live ticket starts first: OldestLiveTicketStartsFirst (no older live wait
  file when a supervisor writes last-start); two starts are --stagger apart:
  StartsAreStaggered;
- no task runs twice: NoTaskRunsTwice (two terminals never carry one brief),
  ADuplicateBatchIsRefused (a batch with one brief twice writes nothing),
  ABriefNeverChanges (a name's brief, once written, is never rewritten with other text;
  it goes only with a worker that never ran);
- a restarted pruned name can push: EveryStartedWorkerCanPush;
- a restart is never blocked forever (recoverable goals): QueueDrains (every task's
  worker starts and no supervisor stays queued), EveryLineStartsUnderSomePrefix (a
  stopped or failed start can be redone with another prefix), and the stronger
  EveryLineStartsWithoutANewPrefix (the same start can be run again once prune cleared
  what a stopped start left; checked where the operator keeps the prefix).

Abstractions (what the model cannot express)
- three queue tickets (plus their restarts) and two slots, or two and two with late entry; time is "the stagger passes"
  and "60 s pass since the retry"; a last-start in the future (a clock step back) and
  the jitter after a hold (a sleep, nothing stored) are not modelled; the hold is read
  at the top of each pass (polling), so a retry recorded after that read does not stop
  that pass's start, and no property claims it does; retries are bounded (a worker
  that records one every minute holds the queue as long: the queue is not a boundary);
- one --max-parallel for every supervisor (batches with different values share the slot
  files: not modelled); the queue directory is worker-writable and not a boundary, so
  no worker plants or locks queue files;
- a signal between `Popen` and the forwarding handler (a window of microseconds) is not
  modelled; a signal to a running supervisor is its worker's end;
- `write_brief`'s two files are one step, and so are `drop_brief`'s three unlinks (a kill
  between them leaves the meta record, as a kill after the claim does); the claim's
  staging file and a kill between its link and its unlink are not modelled;
  `disk_guard`, the standing decisions and the warm-up's skip are not modelled; prune is
  one operator step (its own model is tests/specs/agent_prune.py);
- at most one crash and one environment move per run.

Violations on main, pinned as expected (CROSS_BATCH is a documented limit, the others
defects; their real-code reproductions are host-run pins, not unit-lane tests):
ORPHAN, LATE_ENTRY_FIFO, LATE_ENTRY_STAGGER and CROSS_BATCH below. A change to a modelled step updates this model, its Broken flags
and their tests in the same PR (docs/testing.md, executable specs).
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from typing import NamedTuple

from tests.specs.checker import CRASH, ENV, Spec, Step

LINES = (("a", 0), ("b", 1))  # the tasks file: (id, brief text); text 2 is a's brief edited
EDITED = (("a", 2), ("b", 1))
SAME_TWICE = (("a", 0), ("b", 0))
PREFIXES = ("w", "x", "y")
NAMES = tuple(f"{p}-{ident}" for p in PREFIXES for ident, _ in LINES)
HOLDING = ("go", "late", "ok", "marked", "left", "run")  # phases of a supervisor that holds a slot
QUEUED = ("out", "in", "go", "late", "ok", "marked", "left")  # phases before the worker started


class Ticket(NamedTuple):
    phase: str  # out | in | go | late | ok | marked | left | run | exit
    slot: int  # the slot it holds, -1 for none
    wait: str  # its wait file: none | live (locked) | dead (unlocked)
    worker: str  # none | run | end
    task: int


class Name(NamedTuple):
    meta: bool  # its meta record: the name is claimed
    rec: int | None  # the brief text its brief holds, None without one
    wt: bool  # its worktree (and branch)
    term: bool  # its hc terminal: the worker was launched


UNUSED = Name(False, None, False, False)


class Run(NamedTuple):
    prefix: str
    lines: tuple[tuple[str, int], ...]
    pc: str  # check | claim | brief | warm | wt | wtdrop | hc | drop | done
    i: int
    claimed: int = 0  # the names this start claimed, its first lines


class State(NamedTuple):
    tickets: tuple[Ticket, ...]
    last: str  # last-start: none | recent (within --stagger) | old
    retry: bool  # a ledger holds a model retry from the last 60 s
    redone: frozenset[int]  # tickets whose task an operator started again
    names: tuple[Name, ...]  # by NAMES
    runs: tuple[Run | None, ...]  # start processes S0, S1
    remote: frozenset[str]  # names whose remote-tracking ref holds commits --base lacks
    gitlab: frozenset[str]  # names whose branch GitLab still holds (at those commits)
    faults: frozenset[str]  # warm | wt: the next such step fails
    env: int  # environment moves used (budget)
    kills: int  # crashes used (budget)


@dataclass(frozen=True)
class Config:
    name: str
    machine: str  # queue | start
    tickets: int = 2
    slots: int = 1
    stagger: bool = True
    entered: bool = True  # the supervisors are in the queue (False: each enters when it gets to it)
    crashes: bool = True
    signals: bool = False  # hc kill of a queued supervisor
    retries: bool = False  # a worker records a model retry
    faults: bool = False  # the warm-up or a worktree step fails
    rerun: bool = False  # the file with an edited brief, same prefix, after the first start
    concurrent: bool = False  # the same, while the first start runs
    batches: bool = False  # a second batch of the same briefs; a batch with one brief twice
    new_prefix: bool = True  # the operator may rerun the lines that never started under another prefix
    remote: frozenset[str] = frozenset()
    gitlab: frozenset[str] = frozenset()
    env_budget: int = 1
    crash_budget: int = 1
    broken: frozenset[str] = frozenset()
    skip: frozenset[str] = frozenset()
    expected: tuple[tuple[str, str], ...] = ()
    witnesses: tuple[str, ...] = ()
    max_states: int = 100_000


def initial(cfg: Config) -> State:
    """Queue: every ticket's terminal is launched (in the queue already, or still starting
    up). Start: the first start of the file under prefix w begins; nothing is written."""
    if cfg.machine == "queue":
        tickets = tuple(Ticket("in", -1, "live", "none", i) if cfg.entered else Ticket("out", -1, "none", "none", i)
                        for i in range(cfg.tickets))
        runs: tuple[Run | None, ...] = (None, None)
    else:
        tickets = ()
        runs = (Run("w", LINES, "check", 0), None)
    return State(tickets, "none", False, frozenset(), tuple(UNUSED for _ in NAMES), runs, cfg.remote, cfg.gitlab,
                 frozenset(), 0, 0)


def _set(items: tuple, i: int, value) -> tuple:
    return items[:i] + (value,) + items[i + 1:]


# --- the code's decisions (functions, so that a sensitivity probe can replace one) ----


def _head(cfg: Config, s: State, i: int) -> tuple[str, int]:
    """`_head`: ("remove", j) for the oldest older wait file when its lock can be taken (dead),
    ("wait", j) when it is live, ("pass", -1) with no older wait file."""
    for j in range(i):
        if s.tickets[j].wait == "dead":
            return "remove", j
        if s.tickets[j].wait == "live":
            return "wait", j
    return "pass", -1


def _free_slot(cfg: Config, s: State) -> int | None:
    """`_slot`: the first of slot-0 .. slot-<N-1> whose lock can be taken."""
    held = {t.slot for t in s.tickets if t.phase in HOLDING}
    return next((k for k in range(cfg.slots) if k not in held), None)


def _stagger_running(cfg: Config, s: State) -> bool:
    """`_since_last_start` below --stagger (a missing last-start is no wait)."""
    return cfg.stagger and s.last == "recent"


def _duplicate(cfg: Config, lines: tuple[tuple[str, int], ...]) -> bool:
    """`refuse_duplicates`: two lines whose briefs hash the same."""
    texts = [text for _, text in lines]
    return len(set(texts)) < len(texts)


def _refusal(cfg: Config, s: State, run: Run) -> tuple[str | None, str | None]:
    """(the refusal, or None; else a name whose stale tracking ref the check removes first, or None)."""
    if _duplicate(cfg, run.lines):
        return "two lines have the same brief", None
    for ident, _ in run.lines:
        name = f"{run.prefix}-{ident}"
        n = s.names[NAMES.index(name)]
        if "brief_before_name_check" not in cfg.broken and (n.meta or n.rec is not None or n.wt):
            return f"worker {name} was already started here", None
        if "pruned_name_allowed" not in cfg.broken and name in s.remote:
            # `gitlab_allows`: the tracking ref says no, so GitLab is asked again.
            if name in s.gitlab or "stale_ref_trusted" in cfg.broken:
                return f"agents/{name} on GitLab holds commits --base lacks", None
            return None, name
    return None, None


# --- the queue -------------------------------------------------------------------------


def supervisor(cfg: Config, s: State, i: int) -> Iterator[Step[State]]:
    t = s.tickets[i]

    def put(**kw) -> tuple[Ticket, ...]:
        return _set(s.tickets, i, t._replace(**kw))

    if t.phase == "out":
        yield Step(f"Q{i}: enters the queue", s._replace(tickets=put(phase="in", wait="live")))
    elif t.phase == "in" and not s.retry:
        verdict, j = _head(cfg, s, i)
        if verdict == "remove":
            yield Step(f"Q{i}: removes the dead wait file of ticket {j}",
                       s._replace(tickets=_set(s.tickets, j, s.tickets[j]._replace(wait="none"))))
        elif verdict == "pass" and (k := _free_slot(cfg, s)) is not None:
            yield Step(f"Q{i}: oldest live ticket; locks slot-{k}", s._replace(tickets=put(phase="go", slot=k)))
    elif t.phase == "go":
        if _stagger_running(cfg, s):
            yield Step(f"Q{i}: reads last-start: the stagger is not over", s._replace(tickets=put(phase="late")))
        else:
            yield Step(f"Q{i}: reads last-start: the stagger is over", s._replace(tickets=put(phase="ok")))
    elif t.phase == "late":
        yield Step(f"Q{i}: closes slot-{t.slot} and sleeps", s._replace(tickets=put(phase="in", slot=-1)))
    elif t.phase == "ok":
        yield Step(f"Q{i}: writes last-start", s._replace(tickets=put(phase="marked"),
                                                          last="recent" if cfg.stagger else "old"))
    elif t.phase == "marked":
        yield Step(f"Q{i}: removes its wait file", s._replace(tickets=put(phase="left", wait="none")))
    elif t.phase == "left":
        yield Step(f"Q{i}: starts its worker", s._replace(tickets=put(phase="run", worker="run")))
    if cfg.crashes and s.kills < cfg.crash_budget and t.phase in ("in", *HOLDING):
        yield Step(f"Q{i}: killed", s._replace(tickets=put(phase="exit", slot=-1, wait="dead" if t.wait == "live"
                                                            else t.wait), kills=s.kills + 1), CRASH)


def worker(cfg: Config, s: State, i: int) -> Iterator[Step[State]]:
    t = s.tickets[i]
    if t.worker != "run":
        return
    if t.phase == "run":
        yield Step(f"W{i}: worker ends; supervisor exits", s._replace(
            tickets=_set(s.tickets, i, t._replace(phase="exit", slot=-1, worker="end"))))
    else:
        yield Step(f"W{i}: orphaned worker ends", s._replace(tickets=_set(s.tickets, i, t._replace(worker="end"))))


def queue_moves(cfg: Config, s: State) -> Iterator[Step[State]]:
    for i in range(len(s.tickets)):
        yield from supervisor(cfg, s, i)
        yield from worker(cfg, s, i)
    if s.last == "recent":
        yield Step("T: the stagger passes", s._replace(last="old"))
    if s.retry:
        yield Step("T: 60 s pass since the retry", s._replace(retry=False, last="old" if s.last == "recent" else s.last))
    for i, t in enumerate(s.tickets):
        if (t.phase == "exit" and t.worker == "none" and i not in s.redone
                and not any(u.phase == "out" or (u.task == t.task and (u.phase in QUEUED or u.worker != "none"))
                            for u in s.tickets)):
            yield Step(f"O: starts task {t.task} again", s._replace(
                tickets=(*s.tickets, Ticket("out", -1, "none", "none", t.task)), redone=s.redone | {i}))
    if s.env >= cfg.env_budget:
        return
    spent = s.env + 1
    if cfg.retries and not s.retry:
        yield Step("E: a worker records a model retry", s._replace(retry=True, env=spent), ENV)
    if cfg.signals:
        for i, t in enumerate(s.tickets):
            if t.phase in ("in", "go", "ok", "marked", "left"):
                yield Step(f"E: hc kill Q{i} while it is queued", s._replace(
                    tickets=_set(s.tickets, i, t._replace(phase="exit", slot=-1, wait="none")), env=spent), ENV)


# --- start -------------------------------------------------------------------------------


def _name(run: Run, i: int) -> tuple[int, str]:
    name = f"{run.prefix}-{run.lines[i][0]}"
    return NAMES.index(name), name


def _put(s: State, k: int, **kw) -> tuple[Name, ...]:
    return _set(s.names, k, s.names[k]._replace(**kw))


def start_run(cfg: Config, s: State, j: int) -> Iterator[Step[State]]:
    run = s.runs[j]
    if run is None:
        return
    gone = _set(s.runs, j, None)

    def nxt(pc: str, i: int, **kw) -> tuple[Run | None, ...]:
        return _set(s.runs, j, run._replace(pc=pc, i=i, **kw))

    def after(i: int) -> tuple[Run | None, ...]:
        return nxt("wt", i + 1) if i + 1 < len(run.lines) else nxt("done", 0)

    def dropping() -> tuple[Run | None, ...]:
        """What this start claimed goes, first claimed first; nothing claimed: it exits refused."""
        return nxt("drop", 0) if run.claimed else gone

    if run.pc == "check":
        reason, stale = _refusal(cfg, s, run)
        if reason:
            yield Step(f"S{j}: refused ({reason}); nothing written", s._replace(runs=gone))
        elif stale is not None:
            yield Step(f"S{j}: GitLab no longer holds agents/{stale}: its stale tracking ref goes",
                       s._replace(remote=s.remote - {stale}))
        else:
            yield Step(f"S{j}: names and briefs checked", s._replace(runs=nxt("claim", 0)))
    elif run.pc == "claim":
        k, name = _name(run, run.i)
        if s.names[k].meta and "no_claim" not in cfg.broken:
            yield Step(f"S{j}: another start claimed {name}; refused", s._replace(runs=dropping()))
        else:
            runs = nxt("claim", run.i + 1, claimed=run.claimed + 1) if run.i + 1 < len(run.lines) \
                else nxt("brief", 0, claimed=run.claimed + 1)
            yield Step(f"S{j}: claims {name} (its meta record)", s._replace(names=_put(s, k, meta=True), runs=runs))
    elif run.pc == "brief":
        k, name = _name(run, run.i)
        runs = nxt("brief", run.i + 1) if run.i + 1 < len(run.lines) else nxt("warm", 0)
        yield Step(f"S{j}: writes the brief of {name}", s._replace(names=_put(s, k, rec=run.lines[run.i][1]),
                                                                   runs=runs))
    elif run.pc == "warm":
        if "warm" in s.faults:
            yield Step(f"S{j}: the warm-up fails; refused", s._replace(runs=dropping(), faults=s.faults - {"warm"}))
        else:
            yield Step(f"S{j}: warm-up done", s._replace(runs=nxt("wt", 0)))
    elif run.pc == "wt":
        k, name = _name(run, run.i)
        if s.names[k].wt:
            yield Step(f"S{j}: worktree of {name} fails, its path exists; next line",
                       s._replace(runs=after(run.i)))
        elif "wt" in s.faults:
            yield Step(f"S{j}: worktree of {name} fails", s._replace(runs=nxt("wtdrop", run.i),
                                                                     faults=s.faults - {"wt"}))
        else:
            yield Step(f"S{j}: adds the worktree of {name}", s._replace(names=_put(s, k, wt=True),
                                                                        runs=nxt("hc", run.i)))
    elif run.pc == "wtdrop":
        k, name = _name(run, run.i)
        if "burned_names" in cfg.broken:
            yield Step(f"S{j}: keeps the brief and meta record of {name}; next line", s._replace(runs=after(run.i)))
        else:
            yield Step(f"S{j}: drops the brief and meta record of {name}; next line", s._replace(
                names=_put(s, k, meta=False, rec=None), runs=after(run.i)))
    elif run.pc == "hc":
        k, name = _name(run, run.i)
        yield Step(f"S{j}: hc run --bg {name}", s._replace(names=_put(s, k, term=True), runs=after(run.i)))
    elif run.pc == "drop":
        k, name = _name(run, run.i)
        names = s.names if "burned_names" in cfg.broken else _put(s, k, meta=False, rec=None)
        runs = nxt("drop", run.i + 1) if run.i + 1 < run.claimed else nxt("done", 0)
        yield Step(f"S{j}: drops the brief and meta record of {name}", s._replace(names=names, runs=runs))
    elif run.pc == "done":
        yield Step(f"S{j}: exits", s._replace(runs=gone))
    if cfg.crashes and s.kills < cfg.crash_budget and run.pc != "check":
        yield Step(f"S{j}: killed", s._replace(runs=gone, kills=s.kills + 1), CRASH)


def _started(s: State, ident: str, prefixes: tuple[str, ...] = PREFIXES) -> bool:
    return any(s.names[NAMES.index(f"{p}-{ident}")].term for p in prefixes)


def _pruned(s: State, forced: int | None = None) -> tuple[Name, ...]:
    """prune's run beside no start: a name whose start stopped before its worktree (a meta record, no
    tree) goes at any age (its no-worktree proof); a name with a tree that never ran goes when it is
    forced (or once its age passed: the tree is at the base)."""
    return tuple(Name(False, None, False, False) if not n.term and (n.meta and not n.wt or k == forced) else n
                 for k, n in enumerate(s.names))


def start_moves(cfg: Config, s: State) -> Iterator[Step[State]]:
    for j in range(len(s.runs)):
        yield from start_run(cfg, s, j)
    idle = all(run is None for run in s.runs)
    left = tuple(line for line in LINES if not _started(s, line[0]))
    if idle and left:
        # A careful operator: only the lines that never started, under the same prefix, or under the
        # first other prefix whose names those lines have not used.
        yield Step("O: reruns the lines that never started", s._replace(runs=(Run("w", left, "check", 0), None)))
        fresh = next((p for p in PREFIXES[1:] if all(s.names[NAMES.index(f"{p}-{ident}")] == UNUSED
                                                     for ident, _ in left)), None)
        if fresh is not None and cfg.new_prefix:
            yield Step(f"O: reruns the lines that never started with prefix {fresh}",
                       s._replace(runs=(Run(fresh, left, "check", 0), None)))
    if idle and "burned_names" not in cfg.broken:
        if (cleared := _pruned(s)) != s.names:
            yield Step("O: prune clears the names a stopped start left without a worktree",
                       s._replace(names=cleared))
        for k, n in enumerate(s.names):
            if n.wt and not n.term:
                yield Step(f"O: prune --force {NAMES[k]}, which never ran", s._replace(names=_pruned(s, k)))
    if s.env >= cfg.env_budget:
        return
    spent = s.env + 1
    if cfg.faults:
        for fault in sorted({"warm", "wt"} - s.faults):
            yield Step(f"E: the next {'warm-up' if fault == 'warm' else 'worktree step'} will fail",
                       s._replace(faults=s.faults | {fault}, env=spent), ENV)
    if cfg.rerun and idle:
        yield Step("E: an operator reruns the file with a's brief edited", s._replace(
            runs=(Run("w", EDITED, "check", 0), None), env=spent), ENV)
    if cfg.concurrent and s.runs[0] is not None and s.runs[1] is None:
        yield Step("E: a second start of the file with a's brief edited begins", s._replace(
            runs=(s.runs[0], Run("w", EDITED, "check", 0)), env=spent), ENV)
    if cfg.batches and idle:
        yield Step("E: a second batch of the same briefs, prefix x", s._replace(
            runs=(Run("x", LINES, "check", 0), None), env=spent), ENV)
        yield Step("E: a batch with one brief on both lines, prefix x", s._replace(
            runs=(Run("x", SAME_TWICE, "check", 0), None), env=spent), ENV)
    for name in sorted(s.gitlab):
        yield Step(f"E: GitLab deletes agents/{name} (merged or closed)", s._replace(gitlab=s.gitlab - {name},
                                                                                     env=spent), ENV)


def successors(cfg: Config, s: State) -> Iterator[Step[State]]:
    if cfg.machine == "queue":
        yield from queue_moves(cfg, s)
    else:
        yield from start_moves(cfg, s)


def quiescent(s: State) -> bool:
    return all(run is None for run in s.runs) and not any(t.phase in QUEUED for t in s.tickets)


# --- properties ------------------------------------------------------------------------


def _marked(s: State, step: Step[State]) -> int | None:
    """The ticket whose supervisor writes last-start on this step (its start decision)."""
    for i, (a, b) in enumerate(zip(s.tickets, step.target.tickets, strict=False)):
        if a.phase == "ok" and b.phase == "marked":
            return i
    return None


def _acting_run(s: State, step: Step[State]) -> Run | None:
    actor = step.label.split(":", 1)[0]
    return s.runs[int(actor[1:])] if actor[:1] == "S" else None


def _past_the_queue(s: State) -> list[int]:
    return [t.slot for t in s.tickets if t.phase in HOLDING]


def make_properties(cfg: Config):
    invariants = {
        "AtMostMaxParallelRun": lambda s: sum(t.worker == "run" for t in s.tickets) <= cfg.slots,
        "AtMostMaxParallelPastTheQueue": lambda s: len(_past_the_queue(s)) <= cfg.slots
        and len(set(_past_the_queue(s))) == len(_past_the_queue(s)),
        "NoTaskRunsTwice": lambda s: all(sum(n.term and n.rec == text for n in s.names) <= 1 for text in range(3)),
        "EveryStartedWorkerCanPush": lambda s: not any(n.term and name in s.gitlab
                                                       for name, n in zip(NAMES, s.names, strict=True)),
    }
    transitions = {
        "OldestLiveTicketStartsFirst": lambda s, step: (i := _marked(s, step)) is None
        or not any(s.tickets[j].wait == "live" for j in range(i)),
        "StartsAreStaggered": lambda s, step: _marked(s, step) is None or not cfg.stagger or s.last != "recent",
        "ADuplicateBatchIsRefused": lambda s, step: s.names == step.target.names
        or (run := _acting_run(s, step)) is None or len({text for _, text in run.lines}) == len(run.lines),
        "ABriefNeverChanges": lambda s, step: all(a.rec is None or b.rec == a.rec or (b.rec is None and not a.term)
                                                  for a, b in zip(s.names, step.target.names, strict=True)),
    }
    recoverable = {
        "QueueDrains": lambda s: quiescent(s) and all(
            any(t.task == task and t.worker != "none" for t in s.tickets) for task in range(cfg.tickets)),
        "EveryLineStartsUnderSomePrefix": lambda s: quiescent(s) and all(_started(s, ident) for ident, _ in LINES),
        "EveryLineStartsWithoutANewPrefix": lambda s: quiescent(s) and all(_started(s, ident, ("w",))
                                                                           for ident, _ in LINES),
    }
    return invariants, transitions, recoverable


INVARIANTS, TRANSITIONS, RECOVERABLE = make_properties(Config("names", "queue"))
QUEUE_PROPERTIES = frozenset({"AtMostMaxParallelRun", "AtMostMaxParallelPastTheQueue", "OldestLiveTicketStartsFirst",
                              "StartsAreStaggered", "QueueDrains"})

WITNESSES = {
    "dead-ticket-removed": lambda s: any(t.phase == "exit" and t.worker == "none" and t.wait == "none"
                                         for t in s.tickets) and s.env == 0,
    "orphan-runs": lambda s: any(t.phase == "exit" and t.worker == "run" for t in s.tickets),
    "restarted-task-ran": lambda s: bool(s.redone) and s.tickets[-1].worker != "none",
    "drained-after-a-retry": lambda s: s.env > 0 and not s.retry and all(t.worker != "none" for t in s.tickets),
    "stagger-wait": lambda s: s.last == "recent" and any(t.phase == "in" for t in s.tickets),
    "both-running": lambda s: sum(t.worker == "run" for t in s.tickets) == 2,
    "both-started": lambda s: all(_started(s, ident, ("w",)) for ident, _ in LINES),
    "redone-with-x": lambda s: _started(s, "a", ("x",)) and _started(s, "b"),
    "left-by-a-stopped-start": lambda s: any(n.meta and not n.term for n in s.names) and quiescent(s),
    "same-batch-refused": lambda s: s.env > 0 and quiescent(s) and not _started(s, "a", ("x",))
    and _started(s, "a", ("w",)),
}

ORPHAN = ("a supervisor killed (SIGKILL, an OOM kill) while its worker runs frees its slot, and its worker "
          "runs on (no parent-death signal, and with no supervisor no time limit either), so the queue starts "
          "another worker: more than --max-parallel workers run")
LATE_ENTRY_FIFO = ("tickets are numbered by start but enter the queue when each supervisor gets there: a younger "
                   "ticket that passed the head check before an older one entered writes last-start while the "
                   "older ticket's wait file is live, so the queue is not first in, first out in start order")
LATE_ENTRY_STAGGER = ("the head check, the slot, the read of last-start and its write are separate steps: an older "
                      "ticket that enters while a younger one holds a slot passes its own head check, and when both "
                      "read last-start before either writes it, two workers start at once despite --stagger")
CROSS_BATCH = ("duplicate briefs are refused within one batch only, as documented ('a batch in which two briefs "
               "are the same bytes'): a second batch of the same briefs under another prefix runs every task "
               "twice")

CONFIGS = {
    # Three queued supervisors and two slots: a kill of a waiter or of a running supervisor, hc kill of a
    # queued one, a model retry, the stagger, an operator starting a task again.
    "queue": Config("queue", "queue", tickets=3, slots=2, signals=True, retries=True,
                    expected=(("AtMostMaxParallelRun", ORPHAN),),
                    witnesses=("dead-ticket-removed", "orphan-runs", "restarted-task-ran", "drained-after-a-retry",
                               "stagger-wait")),
    # Two supervisors of one batch, two slots, each entering the queue when its process gets there.
    "late-entry": Config("late-entry", "queue", slots=2, entered=False, crashes=False,
                         expected=(("OldestLiveTicketStartsFirst", LATE_ENTRY_FIFO),
                                   ("StartsAreStaggered", LATE_ENTRY_STAGGER)),
                         witnesses=("both-running", "stagger-wait")),
    # One start of a two-line file: killed between any two steps, a failed warm-up or worktree step;
    # the operator reruns the file, or the lines that never started under another prefix.
    "start": Config("start", "start", faults=True, skip=frozenset({"EveryLineStartsWithoutANewPrefix"}),
                    witnesses=("both-started", "redone-with-x", "left-by-a-stopped-start")),
    # The same, and the operator reruns under the same prefix only, with prune between starts.
    "restart": Config("restart", "start", faults=True, new_prefix=False,
                      witnesses=("both-started", "left-by-a-stopped-start")),
    # After the first start: the file again with a's brief edited (same prefix), a second batch of the
    # same briefs (prefix x), a batch with one brief on both lines.
    "batches": Config("batches", "start", crashes=False, rerun=True, batches=True,
                      expected=(("NoTaskRunsTwice", CROSS_BATCH),),
                      witnesses=("both-started", "same-batch-refused")),
    # The file with a's brief edited, same prefix, started while the first start runs.
    "interleaved": Config("interleaved", "start", crashes=False, concurrent=True, witnesses=("both-started",)),
    # w-a was pruned while GitLab still holds agents/w-a at a commit the new base lacks (until GitLab
    # deletes it, an environment move: so the same start is not always possible).
    "pruned": Config("pruned", "start", crashes=False, remote=frozenset({"w-a"}), gitlab=frozenset({"w-a"}),
                     skip=frozenset({"EveryLineStartsWithoutANewPrefix"}), witnesses=("redone-with-x",)),
    # w-a was pruned and GitLab deleted agents/w-a afterwards (merged, or a closed draft); the
    # remote-tracking ref the last fetch left still holds it.
    "pruned-deleted": Config("pruned-deleted", "start", crashes=False, remote=frozenset({"w-a"}), new_prefix=False,
                             witnesses=("both-started",)),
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
    "brief_before_name_check": Broken(
        "batches", "ABriefNeverChanges",
        "found in review: start wrote every brief before the worktree step, so a second start with the same "
        "prefix and id overwrote the brief of a worker that may still be running and only then failed on the "
        "existing worktree",
        "start refuses a name that already has a worktree, a brief or a meta record before it writes anything "
        "(and, since, claims each name before writing its brief)",
        extra=frozenset({"no_claim"})),
    "pruned_name_allowed": Broken(
        "pruned", "EveryStartedWorkerCanPush",
        "start allowed a pruned name whose GitLab branch still holds commits the new --base lacks; the broker "
        "pushes fast-forward only, so that worker could never push",
        "start refuses such a name: refs/remotes/origin/agents/<name> holds such commits, and a fresh fetch of "
        "that branch from GitLab still does"),
    "no_claim": Broken(
        "interleaved", "ABriefNeverChanges",
        "start checked the names and then wrote the briefs, both under the worktrees' lock held shared: a second "
        "start of the same names that checked before the first wrote rewrote the brief of a worker the first "
        "start launched (its instructions changed mid-run)",
        "each start claims each name by linking its meta record into place only where none is, before it writes "
        "any brief; a start that loses a claim refuses, drops only what it claimed and touches nothing else"),
    "burned_names": Broken(
        "restart", "EveryLineStartsWithoutANewPrefix",
        "start wrote every brief and meta record before the warm-up and the worktrees and kept them when a step "
        "failed, and prune kept a name without a worktree as not-on-its-branch even under --force: after a "
        "failed warm-up, a failed worktree step or a killed start, the same start was refused for those names "
        "forever",
        "a failed start drops what it claimed (a failed worktree step drops that name's), and prune removes a "
        "name with a meta record and no worktree (its branch at most at the base) at any age",
        consequences=("EveryLineStartsUnderSomePrefix",)),  # no other prefix in this configuration
    "stale_ref_trusted": Broken(
        "pruned-deleted", "EveryLineStartsWithoutANewPrefix",
        "start judged a pruned name from refs/remotes/origin/agents/<name> as the last fetch left it, so after "
        "GitLab deleted the branch (a merge, a closed draft) the stale ref refused the name forever",
        "when the tracking ref says no, start asks GitLab again: a fresh fetch moves the ref, and a branch GitLab "
        "no longer has (while it answers for main) removes the stale ref",
        consequences=("EveryLineStartsUnderSomePrefix",)),  # no other prefix in this configuration
}


def spec(cfg: Config) -> Spec[State]:
    invariants, transitions, recoverable = make_properties(cfg)
    queue = cfg.machine == "queue"

    def keep(name: str) -> bool:
        return name not in cfg.skip and (name in QUEUE_PROPERTIES) == queue

    return Spec(
        name=cfg.name + ("" if not cfg.broken else " +" + ",".join(sorted(cfg.broken))),
        initial=(initial(cfg),),
        successors=lambda s: successors(cfg, s),
        invariants={k: v for k, v in invariants.items() if keep(k)},
        quiescent=quiescent,
        transition_invariants={k: v for k, v in transitions.items() if keep(k)},
        recoverable={k: v for k, v in recoverable.items() if keep(k)},
        witnesses={k: WITNESSES[k] for k in cfg.witnesses},
        max_states=cfg.max_states,
    )


def broken_config(flag: str) -> Config:
    b = BROKEN[flag]
    return replace(CONFIGS[b.config], broken=frozenset({flag}) | b.extra)
