"""Executable model of a worker's processes under its supervisor: supervise, adopt and reap
(the agents VM; the contract is docs/agents-vm.md#worker-time-limit, the disk stop of
#retention-and-disk and required setting 5, the container's `--init`).

What is modelled is one worker's process tree in the workers' container: the supervisor
`S` (`mfr-agent-workers supervise`, the program its hc terminal runs, session
leader of that terminal), the worker `W` it starts, one `mfr-test` run `T` of the
worker with its pytest group `P`, an orphan `O` (a server that left its group: a double
fork of the worker, or a test's child in its own session) and the container's PID 1 `R`.

Actors and the code each step stands for
----------------------------------------
Supervisor `S` (its worker is already started: `subreaper()` then `Popen`; the start queue
is not modelled, its slot is held exactly while S lives):
  wait     `child.wait(timeout=...)` in the deadline loop: a worker that ended is reaped and
           supervise returns its code at once, WITHOUT `kill_below`; the deadline or the disk
           check (under 2 GiB free) sends the worker SIGTERM (`child.send_signal`).
  term     `child.wait(timeout=grace)`: the worker ended (reaped), or the grace ends:
           `descendants(child.pid)` is read and `child.kill()` SIGKILLs the worker.
  kill     one `os.kill(pid, SIGKILL)` for each process read below the worker, then
           `child.wait()` reaps the worker.
  below    `kill_below(os.getpid())`: SIGKILL of every live process below S, reaping none;
           then the line is printed and supervise returns 124 (limit) or 125 (disk) and exits.
  An exit (or a kill) of S reparents its children, running or zombie, to R. S reaps
  only the worker (`child.wait`): an adopted process that ends stays a zombie until S exits.
Worker `W`: ends on a signal it got (SIGTERM at the limit or the disk floor, a forwarded
signal, the terminal's hangup) or, where the configuration says so, on its own (an
ordinary end, or the OOM killer: the same for S); double-forks a server; runs mfr-test;
reaps mfr-test.
`T` (`mfr-test` `run_limited` and `run`; not a subreaper): its pytest group started with
`start_new_session`; at its own limit `os.killpg` SIGTERM (then SIGKILL) of that group,
`child.wait` reaps pytest, exit 124; or pytest ends and T exits with its code.
`P` (pytest): a test starts a server in its own session (out of the group `killpg`
reaches); the tests end.
`R` (the container's `--init` PID 1): reaps every zombie whose parent it is.
Kernel effects are part of the step that causes them: a process that dies becomes a
zombie and its children (running or zombie) are reparented to the nearest subreaper
above, S while S lives (`PR_SET_CHILD_SUBREAPER`), else R.
`clock`: ghost steps for time that passes while no code acts: the worker's limit after
S is gone (or when S arms no limit), and the grace after a forwarded signal.
Crash moves: S is killed (SIGKILL, the OOM killer): as session leader of its terminal its
death makes the kernel hang up the terminal's foreground group (SIGHUP to the worker,
not to a process in another session); T is killed (and an OpenCode that cancels a
job with SIGTERM kills it the same way: mfr-test has no SIGTERM handler outside
`--base`).
Environment `E`: the worktree's filesystem falls under 2 GiB free; `hc kill` (a signal to S,
which `forward` passes on to the worker); the server exits on its own (or never: a hung
server).

The contract's properties and the names that state them
- no process of the worker outlives its supervisor: `NothingOutlivesTheSupervisor` (the start
  slot is an flock S holds, so this is also "the slot is held while a process of the
  worker runs");
- once the limit has passed, a live supervisor is stopping the worker or nothing of
  it runs: `StoppedAtTheLimit`; a test run ends at its own limit: `TestRunEndsAtItsLimit`;
- a signal passed on to the worker ends it within the grace: `ForwardedSignalEndsTheWorker`;
- an orphan S adopted is eventually reaped, neither running nor a zombie:
  `AdoptedOrphansAreReaped` (recoverable);
- no zombie is left once S is gone: `ZombiesAreReapedAfterTheSupervisor` (recoverable; needs R).

Abstractions (what the model cannot express)
- one worker, one mfr-test run, one orphan; P stands for its whole process group; a
  server under P that exits before P is not modelled; the worker's other children and
  OpenCode's own job handling are not modelled (a job OpenCode cancels is the T crash);
- `kill_below`'s three reads are taken to catch every fork (a process forking faster
  than three reads is not modelled); a SIGKILL takes effect before the next step;
- the start queue, its stagger and its retry hold are not modelled (S starts the worker
  in the initial state); the slot is held exactly while S lives;
- the terminal's hangup reaches the worker only (mfr-test is not run in the configuration
  where S is killed); a process in another session gets none;
- time is the ghost `late` (the worker's limit passed) and `fwd` (the grace after a
  forwarded signal); a test's limit passing with no mfr-test left to act is not modelled;
- at most one crash and two environment moves in a run.

Violations on main, pinned as `Config.expected` (the conformance runs them on the real code):
a worker that ends on its own leaves a detached server running (normal-end); a forwarded
signal is never escalated (signals); a SIGKILLed supervisor leaves a worker that
ignores the hangup and every process in another session running, with no limit and its
slot free (supervisor-killed). A change to a modelled step updates this model, its
Broken flags and their tests in the same PR (docs/testing.md, executable specs).
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from typing import NamedTuple

from tests.specs.checker import CRASH, ENV, Spec, Step

PROCS = ("W", "T", "P", "O")  # the worker, mfr-test, its pytest group, the orphan
IX = {name: i for i, name in enumerate(PROCS)}
ALIVE = ("wait", "term", "kill", "below")  # the supervisor's phases while it runs
GONE = ("exit", "dead")  # returned and exited; killed
RC = {"limit": 124, "disk": 125}


class State(NamedTuple):
    s: str  # the supervisor: wait | term | kill | below | exit | dead
    why: str  # why it stops or what it returned: "" | limit | disk | worker
    below: frozenset[str]  # read below the worker when the grace ended, not yet SIGKILLed
    st: tuple[str, ...]  # per PROCS: "-" not started | run | Z (zombie) | x (reaped)
    par: tuple[str, ...]  # per PROCS: the parent, S | W | T | P | R ("-" before it starts)
    wsig: bool  # the worker got a signal (SIGTERM, a forwarded one, the terminal's hangup)
    disk: bool  # the worktree's filesystem is under 2 GiB free
    late: bool  # ghost: the worker's limit has passed
    fwd: int  # ghost: 0 no forwarded signal | 1 forwarded | 2 its grace has passed
    tlate: bool  # ghost: the test run's limit has passed
    adopted: frozenset[str]  # ghost: processes S adopted
    env: int  # environment moves used (budget)
    kills: int  # crashes used (budget)


@dataclass(frozen=True)
class Config:
    name: str
    worker_ends: bool = False  # the worker can end on its own (else only on a signal or a kill)
    tests: bool = False  # the worker runs mfr-test
    tests_end: bool = True  # the tests can end (else they hang until a limit)
    orphan: str | None = None  # where the orphan comes from: W (double fork) | P (a test's server)
    test_crash: bool = False  # mfr-test can be killed
    supervisor_crash: bool = False  # the supervisor can be killed
    terminal: bool = True  # S is the session leader of its terminal (hc): its death hangs up the worker
    signals: bool = False  # hc kill: a signal to the supervisor
    disk_moves: bool = False  # the worktree's filesystem can fall under 2 GiB free
    init: bool = True  # the container runs with --init: R reaps
    env_budget: int = 2
    crash_budget: int = 1
    broken: frozenset[str] = frozenset()
    skip: frozenset[str] = frozenset()
    expected: tuple[tuple[str, str], ...] = ()
    witnesses: tuple[str, ...] = ()
    max_states: int = 200_000


def initial(cfg: Config) -> State:
    """The supervisor has started the worker and waits on it; nothing else runs."""
    return State("wait", "", frozenset(), ("run", "-", "-", "-"), ("S", "-", "-", "-"), False, False, False, 0,
                 False, frozenset(), 0, 0)


# --- the code's decisions (functions, so that a sensitivity probe can replace one) ----


def _subreaper(cfg: Config) -> bool:
    """`subreaper()`: S is PR_SET_CHILD_SUBREAPER, so an orphan below it is reparented to it."""
    return True


def _kill_below_at_the_end(cfg: Config) -> bool:
    """`kill_below(os.getpid())` after the worker is reaped on the limit and disk paths."""
    return True


def _reaps(cfg: Config) -> bool:
    """R reaps its zombies: `--init` (required setting 5)."""
    return cfg.init


def _limit_armed(cfg: Config) -> bool:
    """S stops the worker at its limit."""
    return "no_time_limit" not in cfg.broken


def _test_limit_armed(cfg: Config) -> bool:
    """mfr-test stops its run at its limit."""
    return "no_test_limit" not in cfg.broken


# --- process table helpers ---------------------------------------------------------


def _with(s: State, name: str, st: str | None = None, par: str | None = None) -> State:
    i = IX[name]
    sts = s.st if st is None else s.st[:i] + (st,) + s.st[i + 1:]
    pars = s.par if par is None else s.par[:i] + (par,) + s.par[i + 1:]
    return s._replace(st=sts, par=pars)


def _live(s: State, name: str) -> bool:
    return s.st[IX[name]] in ("run", "Z")


def _adopter(cfg: Config, s: State) -> str:
    return "S" if s.s in ALIVE and _subreaper(cfg) else "R"


def _reparent(cfg: Config, s: State, parent: str) -> State:
    """The kernel reparents the live children of a process that died."""
    to = _adopter(cfg, s)
    for name in PROCS:
        if s.par[IX[name]] == parent and _live(s, name):
            s = _with(s, name, par=to)
            if to == "S":
                s = s._replace(adopted=s.adopted | {name})
    return s


def _die(cfg: Config, s: State, name: str) -> State:
    """name stops (exits or is killed): a zombie until its parent waits; its children are reparented."""
    if s.st[IX[name]] != "run":
        return s
    return _reparent(cfg, _with(s, name, st="Z"), name)


def _below(s: State, root: str) -> list[str]:
    """`descendants(root)`: every live process below root (zombies included)."""
    found: list[str] = []
    queue = [root]
    while queue:
        top = queue.pop()
        for name in PROCS:
            if s.par[IX[name]] == top and _live(s, name) and name not in found:
                found.append(name)
                queue.append(name)
    return found


def _supervisor_gone(s: State, phase: str, why: str = "") -> State:
    """S exits or is killed: its children, running or zombie, are reparented to R."""
    s = s._replace(s=phase, why=why or s.why, below=frozenset())
    for name in PROCS:
        if s.par[IX[name]] == "S" and _live(s, name):
            s = _with(s, name, par="R")
    return s


def running(s: State) -> list[str]:
    return [name for name in PROCS if s.st[IX[name]] == "run"]


# --- actors -------------------------------------------------------------------------


def supervisor(cfg: Config, s: State) -> Iterator[Step[State]]:
    w = s.st[IX["W"]]
    if s.s == "wait":
        if w == "Z":
            yield Step("S: child.wait reaps the worker; supervise returns its code",
                       _supervisor_gone(_with(s, "W", st="x"), "exit", "worker"))
        elif w == "run":
            if _limit_armed(cfg) and not s.late:
                yield Step("S: the limit is reached; SIGTERM the worker",
                           s._replace(s="term", why="limit", wsig=True, late=True))
            if s.disk:
                yield Step("S: under 2 GiB free; SIGTERM the worker", s._replace(s="term", why="disk", wsig=True))
    elif s.s == "term":
        if w == "Z":
            yield Step("S: child.wait reaps the worker within the grace", _with(s, "W", st="x")._replace(s="below"))
        elif w == "run":
            read = frozenset(_below(s, "W"))
            yield Step("S: the grace ends; SIGKILL the worker", _die(cfg, s, "W")._replace(s="kill", below=read))
    elif s.s == "kill":
        for name in sorted(s.below):
            yield Step(f"S: SIGKILL {name} (read below the worker)",
                       _die(cfg, s, name)._replace(below=s.below - {name}))
        if not s.below:
            yield Step("S: child.wait reaps the worker", _with(s, "W", st="x")._replace(s="below"))
    elif s.s == "below":
        left = [name for name in _below(s, "S") if s.st[IX[name]] == "run"] if _kill_below_at_the_end(cfg) else []
        for name in left:
            yield Step(f"S: kill_below SIGKILLs {name}", _die(cfg, s, name))
        if not left:
            yield Step(f"S: returns {RC[s.why]} and exits", _supervisor_gone(s, "exit"))
    if cfg.supervisor_crash and s.s in ALIVE and s.kills < cfg.crash_budget:
        hung_up = cfg.terminal and w == "run"
        yield Step("S: killed" + ("; the terminal hangs up the worker" if hung_up else ""),
                   _supervisor_gone(s, "dead")._replace(wsig=s.wsig or hung_up, kills=s.kills + 1), CRASH)


def worker(cfg: Config, s: State) -> Iterator[Step[State]]:
    if s.st[IX["W"]] == "run":
        if s.wsig:
            yield Step("W: ends on the signal", _die(cfg, s, "W"))
        if cfg.worker_ends:
            yield Step("W: ends on its own", _die(cfg, s, "W"))
        if cfg.orphan == "W" and s.st[IX["O"]] == "-":
            to = _adopter(cfg, s)
            target = _with(s, "O", st="run", par=to)
            yield Step("W: double-forks a server", target._replace(adopted=s.adopted | {"O"}) if to == "S" else target)
        if cfg.tests and s.st[IX["T"]] == "-":
            yield Step("W: runs mfr-test", _with(_with(s, "T", st="run", par="W"), "P", st="run", par="T"))
        if s.st[IX["T"]] == "Z" and s.par[IX["T"]] == "W":
            yield Step("W: reaps mfr-test", _with(s, "T", st="x"))


def mfr_test(cfg: Config, s: State) -> Iterator[Step[State]]:
    if s.st[IX["T"]] != "run":
        return
    p = s.st[IX["P"]]
    if p == "run" and _test_limit_armed(cfg):
        ended = _with(_die(cfg, s, "P"), "P", st="x")
        yield Step("T: the test limit: SIGTERM to the run's group; reaps it; exits 124",
                   _die(cfg, ended, "T")._replace(tlate=True))
    if p == "Z" and s.par[IX["P"]] == "T":
        yield Step("T: reaps the run; exits with its code", _die(cfg, _with(s, "P", st="x"), "T"))
    if cfg.test_crash and s.kills < cfg.crash_budget:
        yield Step("T: killed", _die(cfg, s, "T")._replace(kills=s.kills + 1), CRASH)


def pytest_group(cfg: Config, s: State) -> Iterator[Step[State]]:
    if s.st[IX["P"]] != "run":
        return
    if cfg.orphan == "P" and s.st[IX["O"]] == "-":
        yield Step("P: a test starts a server in its own session", _with(s, "O", st="run", par="P"))
    if cfg.tests_end:
        yield Step("P: the tests end", _die(cfg, s, "P"))


def reaper(cfg: Config, s: State) -> Iterator[Step[State]]:
    if _reaps(cfg):
        for name in PROCS:
            if s.st[IX[name]] == "Z" and s.par[IX[name]] == "R":
                yield Step(f"R: reaps {name}", _with(s, name, st="x"))


def clock(cfg: Config, s: State) -> Iterator[Step[State]]:
    if not s.late and (s.s in GONE or not _limit_armed(cfg)) and running(s):
        yield Step("clock: the worker's limit passes", s._replace(late=True))
    if s.fwd == 1 and s.st[IX["W"]] == "run":
        yield Step("clock: the grace after the forwarded signal passes", s._replace(fwd=2))
    if not _test_limit_armed(cfg) and not s.tlate and s.st[IX["T"]] == "run" and s.st[IX["P"]] == "run":
        yield Step("clock: the test limit passes", s._replace(tlate=True))


def environment(cfg: Config, s: State) -> Iterator[Step[State]]:
    if s.env >= cfg.env_budget:
        return
    spent = s.env + 1
    if cfg.disk_moves and not s.disk and s.s in ALIVE:
        yield Step("E: the worktree's filesystem falls under 2 GiB free", s._replace(disk=True, env=spent), ENV)
    if cfg.signals and s.s in ALIVE and s.st[IX["W"]] == "run" and s.fwd == 0:
        yield Step("E: hc kill: a signal to the supervisor, forwarded to the worker",
                   s._replace(wsig=True, fwd=1, env=spent), ENV)
    if s.st[IX["O"]] == "run":
        yield Step("E: the server exits", _die(cfg, s, "O")._replace(env=spent), ENV)


def successors(cfg: Config, s: State) -> Iterator[Step[State]]:
    yield from supervisor(cfg, s)
    yield from worker(cfg, s)
    yield from mfr_test(cfg, s)
    yield from pytest_group(cfg, s)
    yield from reaper(cfg, s)
    yield from clock(cfg, s)
    yield from environment(cfg, s)


def quiescent(s: State) -> bool:
    return s.s in GONE


# --- properties ------------------------------------------------------------------------


def make_properties(cfg: Config):
    invariants = {
        "NothingOutlivesTheSupervisor": lambda s: s.s not in GONE or not running(s),
        "StoppedAtTheLimit": lambda s: not (s.late and s.s == "wait" and running(s)),
        "TestRunEndsAtItsLimit": lambda s: not (s.tlate and s.st[IX["P"]] == "run"),
        "ForwardedSignalEndsTheWorker": lambda s: not (s.fwd == 2 and s.st[IX["W"]] == "run"),
    }
    transitions: dict = {}
    recoverable = {
        "AdoptedOrphansAreReaped": lambda s: all(s.st[IX[name]] == "x" for name in s.adopted),
        "ZombiesAreReapedAfterTheSupervisor": lambda s: s.s in ALIVE or "Z" not in s.st,
    }
    return invariants, transitions, recoverable


INVARIANTS, TRANSITIONS, RECOVERABLE = make_properties(Config("names"))


def _o(s: State) -> tuple[str, str]:
    return s.st[IX["O"]], s.par[IX["O"]]


WITNESSES = {
    "orphan-killed-at-the-limit": lambda s: s.s == "exit" and s.why == "limit" and "O" in s.adopted
    and _o(s)[0] == "x",
    "zombie-under-the-supervisor": lambda s: s.s in ALIVE and any(
        s.st[IX[n]] == "Z" and s.par[IX[n]] == "S" for n in ("T", "P", "O")),
    "grace-kill": lambda s: s.s == "kill",
    "disk-stop": lambda s: s.s == "exit" and s.why == "disk" and not running(s),
    "test-run-adopted": lambda s: "P" in s.adopted,
    "test-limit": lambda s: s.tlate and s.st[IX["T"]] != "run",
    "orphan-under-pid-1": lambda s: _o(s) == ("run", "R"),
    "forwarded-and-ended": lambda s: s.fwd > 0 and s.s == "exit" and s.why == "worker",
    "hung-up-worker-ended": lambda s: s.s == "dead" and s.st[IX["W"]] == "x",
}

CONFIGS = {
    # The limit and disk paths: a worker that ends only on a signal, its mfr-test whose
    # test leaves a server in its own session, mfr-test killed; no pin.
    "stop": Config("stop", tests=True, orphan="P", test_crash=True, disk_moves=True,
                   witnesses=("orphan-killed-at-the-limit", "zombie-under-the-supervisor", "grace-kill", "disk-stop",
                              "test-run-adopted", "test-limit")),
    # A worker that ends on its own after a double fork.
    "normal-end": Config(
        "normal-end", worker_ends=True, orphan="W",
        expected=(
            ("NothingOutlivesTheSupervisor",
             ("supervise returns the worker's code as soon as child.wait reaps it, without kill_below: a server "
              "the worker detached (adopted by the supervisor) is reparented to PID 1 and runs on, with no limit, "
              "and the start slot is free while it runs")),
            ("AdoptedOrphansAreReaped",
             "the same normal return: an adopted server that never exits is never stopped or reaped"),
        ),
        witnesses=("orphan-under-pid-1",)),
    # hc kill: the supervisor passes a signal on to the worker.
    "signals": Config(
        "signals", signals=True,
        expected=(("ForwardedSignalEndsTheWorker",
                   ("forward only passes the signal on: a worker that ignores it runs on until the limit; no "
                    "grace and no SIGKILL follow a forwarded signal")),),
        witnesses=("forwarded-and-ended",)),
    # The supervisor is SIGKILLed (OOM killer, kill -9) as session leader of its terminal.
    "supervisor-killed": Config(
        "supervisor-killed", supervisor_crash=True, orphan="W",
        expected=(
            ("NothingOutlivesTheSupervisor",
             ("a SIGKILLed supervisor stops nothing: the kernel's hangup of its terminal reaches only the "
              "worker's foreground group, so a worker that ignores SIGHUP, and every process in another session "
              "(a detached server, a test run), run on under PID 1 with no limit, and the start slot is free; the "
              "worker has no parent-death signal")),
            ("AdoptedOrphansAreReaped",
             "the same kill: the adopted server is reparented to PID 1 and nothing ever stops it"),
        ),
        witnesses=("hung-up-worker-ended", "orphan-under-pid-1")),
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
    "no_time_limit": Broken(
        "stop", "StoppedAtTheLimit",
        "escaped to the agents VM: OpenCode waits without limit for its background jobs and, since v2.3.1, moves "
        "a shell command past its timeout to the background, so a hung test kept a worker alive for good",
        "each worker runs under supervise, which at its wall-clock limit sends SIGTERM, then SIGKILLs the "
        "worker and every process below it",
        # With no limit a worker that ends only on a signal never ends (no step is left), and the
        # server it adopted is never killed.
        consequences=("AdoptedOrphansAreReaped", "deadlock")),
    "no_test_limit": Broken(
        "stop", "TestRunEndsAtItsLimit",
        "escaped to the agents VM: a test that awaited forever held its worker until the stage limit and, where "
        "test runs share a lock, every other worker",
        "workers run tests through mfr-test, which starts pytest in its own process group and ends that group at "
        "its limit"),
}


def spec(cfg: Config) -> Spec[State]:
    invariants, transitions, recoverable = make_properties(cfg)
    skip = set(cfg.skip)
    return Spec(
        name=cfg.name + ("" if not cfg.broken else " +" + ",".join(sorted(cfg.broken))),
        initial=(initial(cfg),),
        successors=lambda s: successors(cfg, s),
        invariants={k: v for k, v in invariants.items() if k not in skip},
        quiescent=quiescent,
        transition_invariants={k: v for k, v in transitions.items() if k not in skip},
        recoverable={k: v for k, v in recoverable.items() if k not in skip},
        witnesses={k: WITNESSES[k] for k in cfg.witnesses},
        max_states=cfg.max_states,
    )


def broken_config(flag: str) -> Config:
    b = BROKEN[flag]
    return replace(CONFIGS[b.config], broken=frozenset({flag}) | b.extra)
