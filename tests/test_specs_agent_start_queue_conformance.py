"""Trace conformance of the real start queue and start's refusals against the start-queue
model (tests/specs/agent_start_queue.py; recorder: tests/specs/agents_conformance.py).

The queue: each supervisor is a real StartQueue of mfr-agent-workers on one queue
directory, with an injected clock, run in its own thread; the test lets exactly one
thread run at a time, from one pause to the next (a pause follows each write the queue
makes, its read of last-start and each sleep), so the interleaving is the test's
choice. A worker's start and end are files the test writes where supervise would start
and reap it. A kill closes the supervisor's wait descriptor and any slot descriptor it
holds and raises past wait's finally without letting _leave unlink the wait file, as a
SIGKILL would; hc kill raises Stopped at the pause, so wait's own cleanup runs.
Projection, from stored state only: each ticket's wait file (absent, or live or dead by
a probe of its lock), the slots whose lock is held (probed), last-start against the
clock and --stagger, whether a ledger holds a recent retry (the real recent_retry), and
each worker's file; and, from the real code's own values, what each supervisor's last
read of last-start decided (the return of _since_last_start, until it writes last-start
or sleeps). A read changes nothing stored, and the recorder takes no step for an
unchanged observation, so without it a read could not be ordered against another
supervisor's write (a read before the clock moved, acted on after it).

start: the real start runs in-process (its git, hc and mfr-opencode are the fake
binaries of tests/helpers_devkit_kit.py's workers_repo; git is the real one) with
claim, write_brief, drop_brief, warm_up and run wrapped; a kill is an exception right
after a wrapped call, after which drop_brief does nothing (the failed start's cleanup is
an exception handler, which a SIGKILL skips). Its refusals and the operator's prune run
through the real script as tests/test_devkit_workers_prune.py runs it. Projection: per name, its
meta record, the brief text its brief holds, its worktree, and whether hc was asked to
run its terminal; and two facts the test owns, for the same reason as the reads above:
which start processes exist (with their prefix and lines: an operator's rerun or an
environment's start), and the fault it arranged for the next warm-up (WARM_RC) or
worktree step (a base that does not exist, for that one call), dropped (and recorded)
when that step failed.
"""

from __future__ import annotations

import fcntl
import os
import signal
import subprocess
import threading
import time
import types
from dataclasses import replace
from pathlib import Path

import pytest

from tests import helpers_devkit_kit as kit
from tests.specs import agent_start_queue as model
from tests.specs.agents_conformance import Conformance, Disagreement

STAGGER = 20
QUEUE = replace(model.CONFIGS["queue"], name="conformance", tickets=2, slots=1, env_budget=3, witnesses=())
LATE = replace(model.CONFIGS["late-entry"], name="conformance-late", witnesses=())
TEXTS = {0: "Task a", 1: "Task b", 2: "Task a, edited"}  # the model's brief texts
workers_repo = kit.workers_repo  # the fixture: a repository, fake hc and mfr-opencode, a tasks file


class Killed(BaseException):
    """The supervisor (or start) stops here, as under SIGKILL."""


def _probe(path: Path) -> bool:
    """Whether another descriptor holds path's lock; never unlinks, never creates."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(fd)
    return False


def _ticket(i: int) -> str:
    return f"{1000 + i:020d}-0000"


# --- the queue -------------------------------------------------------------------------


class Sup:
    """One supervisor: a real StartQueue.wait in a thread that runs only when the test steps it."""

    def __init__(self, world: QueueWorld, i: int, task: int):
        self.w, self.i, self.task, self.actor = world, i, task, f"Q{i}"
        self.q = world.module.StartQueue(world.queue, _ticket(i), world.cfg.slots, STAGGER, world.ledgers,
                                         clock=lambda: world.now, sleep=self._sleep, jitter=lambda lo, hi: 0.0,
                                         say=lambda line: None)
        for name in ("_enter", "_slot", "_since_last_start", "_mark_start", "_leave", "_alive"):
            setattr(self.q, name, self._wrap(name, getattr(self.q, name)))
        self.slot_fd: int | None = None
        self.sleeping = False
        self.read_last: str | None = None  # what its last read of last-start decided: ok | late
        self.go = threading.Semaphore(0)
        self.order: str | None = None  # kill | stop | end
        self.state = "new"  # new | waiting | running | done | killed | stopped
        self.dying = False
        self.error: BaseException | None = None
        self.writes = 0
        self.kill_after: int | None = None
        self.thread = threading.Thread(target=self._body, daemon=True)
        self.thread.start()

    def _record(self, actor: str, what: str) -> None:
        if self.w.recording:
            self.writes += 1
            self.w.c.event(actor, what)
            if self.kill_after == self.writes:
                self.order = "kill"

    def _pause(self) -> None:
        self.w.back.release()
        self.go.acquire()
        if self.order == "kill":
            self.dying = True
            self.read_last = None  # its memory goes with it
            if self.q.wait_fd is not None:
                os.close(self.q.wait_fd)
                self.q.wait_fd = None  # _leave then returns at once: the wait file stays
            if self.slot_fd is not None:
                os.close(self.slot_fd)
                self.slot_fd = None
            raise Killed
        if self.order == "stop" and self.state == "waiting":
            self.dying = True
            raise self.w.module.Stopped(signal.SIGTERM)

    def _wrap(self, name: str, fn):
        def wrapped(*args):
            if self.dying:
                return fn(*args)
            existed = name == "_alive" and args[0].exists()
            result = fn(*args)
            try:
                if name == "_enter":
                    self._record(self.actor, "enter")
                elif name == "_alive":
                    if existed and not args[0].exists():
                        self._record(self.actor, f"unlink {args[0].name}")
                    else:
                        return result  # a read: no pause
                elif name == "_slot":
                    if result is None:
                        return result
                    self.slot_fd = result
                    self._record(self.actor, "slot")
                elif name == "_since_last_start":
                    self.read_last = "late" if result is not None and result < self.q.stagger else "ok"
                    self._record(self.actor, "reads last-start")
                elif name == "_mark_start":
                    self.read_last = None
                    self._record(self.actor, name)
                elif name == "_leave":
                    self._record(self.actor, name)
            except BaseException:
                self.dying = True
                raise
            self._pause()
            if name == "_since_last_start" and result is not None and result < self.q.stagger:
                self.slot_fd = None  # wait closes it now
            return result
        return wrapped

    def _sleep(self, seconds: float) -> None:
        self.read_last = None
        self.sleeping = True
        try:
            self._record(self.actor, "sleep")
        except BaseException:
            self.dying = True
            raise
        self._pause()

    def _body(self) -> None:
        self.go.acquire()
        try:
            self.state = "waiting"
            slot = self.q.wait()
            self.slot_fd = slot
            self.state = "running"
            self.w.worker(self.i).write_text("run")  # supervise starts the worker
            self._record(self.actor, "worker starts")
            self._pause()
            self.w.worker(self.i).write_text("end")  # the worker ends; the supervisor exits
            os.close(slot)
            self.slot_fd = None
            self.state = "done"
            self._record(f"W{self.i}", "worker ends")
        except Killed:
            self.state = "killed"
        except BaseException as error:  # noqa: BLE001 - Stopped, or a Disagreement raised in this thread
            if self.slot_fd is not None:
                os.close(self.slot_fd)  # the supervisor's process exits
                self.slot_fd = None
            if isinstance(error, self.w.module.Stopped):
                self.state = "stopped"
            else:
                self.error = error
                self.state = "failed"
        finally:
            self.w.back.release()


class QueueWorld:
    def __init__(self, tmp: Path, cfg: model.Config = QUEUE, *, entered: bool | None = None):
        self.cfg = cfg
        self.module = kit._load_workers()
        self.queue, self.ledgers, self.workers = tmp / "queue", tmp / "ledger", tmp / "workers"
        self.ledgers.mkdir(parents=True)
        self.workers.mkdir()
        # The ledgers' mtimes are real, so the clock starts at the real time, in whole seconds: last-start
        # keeps three decimals, and a rounded-up time would read as one in the future (ignored).
        self.now = float(int(time.time()))
        self.back = threading.Semaphore(0)
        self.recording = False
        self.sups: list[Sup] = []
        self.restarted: set[int] = set()
        invariants, transitions, _ = model.make_properties(cfg)
        pinned = {name for name, _ in cfg.expected}
        spec = model.spec(cfg)
        self.c = Conformance(
            successors=lambda s: model.successors(cfg, s), project=self.project, read=self.read,
            initial=(model.initial(cfg),),
            invariants={k: v for k, v in invariants.items() if k in spec.invariants and k not in pinned},
            transitions={k: v for k, v in transitions.items() if k in spec.transition_invariants and k not in pinned},
            idle=lambda actor, s: actor[0] != "Q" or s.tickets[int(actor[1:])].phase in ("exit", "out"))
        for i in range(cfg.tickets):
            self.sups.append(Sup(self, i, i))
            if cfg.entered:
                self.step(i)  # into the queue before the recording starts: the model's initial state
        self.recording = True
        self.c.start()

    def worker(self, i: int) -> Path:
        return self.workers / f"w{i}"

    @staticmethod
    def project(s: model.State) -> tuple:
        held = frozenset(t.slot for t in s.tickets if t.phase in model.HOLDING)
        read = {"ok": "ok", "late": "late"}
        return tuple((t.wait, t.worker, read.get(t.phase)) for t in s.tickets), held, s.last, s.retry

    def read(self) -> tuple:
        tickets = []
        for sup in self.sups:
            path = self.queue / f"wait-{_ticket(sup.i)}"
            wait = "none" if not path.exists() else "live" if _probe(path) else "dead"
            file = self.worker(sup.i)
            tickets.append((wait, file.read_text() if file.exists() else "none", sup.read_last))
        held = frozenset(k for k in range(self.cfg.slots + 1) if _probe(self.queue / f"slot-{k}"))
        try:
            last = float((self.queue / "last-start").read_text())
            age = "recent" if self.now - last < STAGGER else "old"
        except OSError:
            age = "none"
        return tuple(tickets), held, age, self.module.recent_retry(self.ledgers, self.now)

    # --- the test's moves ------------------------------------------------------------

    def step(self, i: int) -> None:
        """Sup i runs to its next pause (or to its end)."""
        sup = self.sups[i]
        sup.sleeping = False
        sup.go.release()
        if not self.back.acquire(timeout=30):
            raise AssertionError(f"Q{i} never paused")
        if sup.error is not None:
            raise sup.error

    def run_to_worker(self, i: int) -> None:
        """Sup i runs until its worker started (or it was killed)."""
        for _ in range(20):
            if self.sups[i].state not in ("new", "waiting"):
                return
            self.step(i)
        raise AssertionError(f"Q{i} never started its worker")

    def kill(self, i: int) -> None:
        sup = self.sups[i]
        sup.order = "kill"
        self.step(i)
        self.c.crash(sup.actor)

    def stop(self, i: int) -> None:
        sup = self.sups[i]
        sup.order = "stop"
        self.step(i)
        self.c.environment(f"hc kill Q{i}")

    def end(self, i: int) -> None:
        sup = self.sups[i]
        sup.order = "end"
        self.step(i)

    def end_orphan(self, i: int) -> None:
        self.worker(i).write_text("end")
        self.c.event(f"W{i}", "orphaned worker ends")

    def tick(self, seconds: float, what: str) -> None:
        self.now += seconds
        self.c.event("T", what)

    def retry(self) -> None:
        line = f'{{"k": "step", "t": {int(self.now * 1000)}, "retry": 1}}\n'
        (self.ledgers / "w-x.jsonl").write_text(line)
        self.c.environment("a worker records a model retry")

    def restart(self, i: int) -> None:
        """A new start of ticket i's task: the youngest ticket."""
        self.restarted.add(i)
        self.sups.append(Sup(self, len(self.sups), self.sups[i].task))
        self.c.event("O", f"starts task {self.sups[i].task} again")

    def started(self, task: int) -> bool:
        return any(s.task == task and self.worker(s.i).exists() for s in self.sups)

    def drain(self) -> None:
        """Ordinary moves until every task's worker started: each waiting supervisor runs to its
        next pause; when none moves, the time passes or a running worker ends; a task whose
        supervisor ended before its worker started is started again."""
        for _ in range(200):
            for sup in list(self.sups):
                if sup.state in ("killed", "stopped") and not self.started(sup.task) and sup.i not in self.restarted \
                        and not any(o.task == sup.task and o.state in ("new", "waiting") for o in self.sups):
                    self.restart(sup.i)
            if all(self.started(task) for task in range(self.cfg.tickets)) and \
                    not any(s.state in ("new", "waiting") for s in self.sups):
                return
            before = [s.state for s in self.sups]
            for sup in self.sups:
                for _ in range(20):  # on to its next sleep, or out of the queue
                    if sup.state not in ("new", "waiting"):
                        break
                    self.step(sup.i)
                    if sup.sleeping:
                        break
            if [s.state for s in self.sups] != before:
                continue
            running = [s for s in self.sups if s.state == "running"]
            if self.read()[2] == "recent" or self.read()[3] or not running:
                self.tick(61, "time passes")
            else:
                self.end(running[0].i)
        raise AssertionError("the queue never drained:\n" + "\n".join(self.c.trace))

    def converged(self) -> bool:
        goal = model.make_properties(self.cfg)[2]["QueueDrains"]
        return all(goal(s) for s in self.c.candidates)

    def close(self) -> None:
        for sup in self.sups:
            if sup.state in ("new", "waiting", "running"):
                self.recording = False
                sup.order = "kill"
                sup.go.release()
                self.back.acquire(timeout=30)


@pytest.fixture
def queue_world(tmp_path):
    worlds: list[QueueWorld] = []

    def make(cfg: model.Config = QUEUE, sub: str = "q") -> QueueWorld:
        world = QueueWorld(tmp_path / sub, cfg)
        worlds.append(world)
        return world

    yield make
    for world in worlds:
        world.close()


def test_the_queue_holds_staggers_and_drains_as_the_model_allows(queue_world):
    r = queue_world()
    r.retry()
    r.step(0)  # held: a sleep, nothing written
    r.tick(61, "60 s pass since the retry")
    r.run_to_worker(0)  # the jitter, slot-0, last-start, its wait file, the worker
    assert r.c.last[0][0][:2] == ("none", "run") and r.c.last[1] == frozenset({0})
    r.step(1)  # queued behind the running worker: no slot
    r.end(0)
    r.step(1)  # slot-0
    r.step(1)  # reads last-start: the stagger is not over
    r.step(1)  # the slot is closed, a sleep
    assert r.c.last[1] == frozenset() and r.c.last[2] == "recent"
    r.tick(STAGGER, "the stagger passes")
    r.drain()
    assert r.converged(), "\n".join(r.c.trace)


def test_a_dead_waiters_ticket_is_removed_and_its_task_starts_again(queue_world):
    r = queue_world()
    r.kill(0)  # waiting: its wait file stays, unlocked
    assert r.c.last[0][0][:2] == ("dead", "none")
    r.step(1)  # removes the dead ticket
    assert r.c.last[0][0][:2] == ("none", "none")
    r.drain()
    assert r.converged(), "\n".join(r.c.trace)


def test_hc_kill_of_a_queued_supervisor_leaves_no_ticket(queue_world):
    r = queue_world()
    r.step(1)  # behind ticket 0: a sleep
    r.stop(1)
    assert r.c.last[0][1][:2] == ("none", "none")
    r.drain()
    assert r.converged(), "\n".join(r.c.trace)


@pytest.mark.parametrize("n", [1, 2, 3, 4, 5, 6])
def test_a_kill_after_every_event_then_ordinary_moves_conform(queue_world, n):
    """Ticket 0 is killed right after its n-th recorded event (slot, its read of last-start,
    last-start, its wait file, its worker's start); then ordinary moves until every task's
    worker started. n = 6 is never reached. Killed after its worker started (n = 5), its
    worker runs on and its slot is free, so with one slot two workers run (the pinned
    AtMostMaxParallelRun); then the orphaned worker ends."""
    r = queue_world()
    r.sups[0].kill_after = n
    r.run_to_worker(0)
    if r.sups[0].state == "running" and r.sups[0].order == "kill":
        r.step(0)  # killed at its next pause, right after its worker started
    if r.sups[0].state == "killed":
        r.c.crash("Q0")
    assert (r.sups[0].state == "killed") == (n <= 5)
    r.drain()
    assert r.converged(), "\n".join(r.c.trace)
    if n == 5:
        assert [t[1] for t in r.read()[0]] == ["run", "run"] and r.cfg.slots == 1
        r.end_orphan(0)
        assert r.c.trace[-1] == "W0 orphaned worker ends ~ W0: orphaned worker ends"


# --- start -------------------------------------------------------------------------------


class StartWorld:
    def __init__(self, ctx: dict, monkeypatch: pytest.MonkeyPatch, cfg: model.Config):
        self.ctx, self.cfg = ctx, cfg
        self.module = kit._load_workers()
        self.repo, self.worktrees = ctx["repo"], ctx["tmp"] / "agent-worktrees"
        self.briefs = self.worktrees / ".briefs"
        ctx["env"]["OPENCODE_DB"] = str(ctx["tmp"] / "no-db/opencode.db")  # every start runs its warm-up
        for key in ("MFR_WORKERS_HC_SOCKET", "MFR_DECISIONS_FILE", "WARM_RC"):
            monkeypatch.delenv(key, raising=False)
        for key, value in ctx["env"].items():
            monkeypatch.setenv(key, value)
        monkeypatch.chdir(ctx["tmp"])
        big = os.statvfs_result((4096, 4096, 1 << 30, 1 << 28, 1 << 28, 0, 0, 0, 0, 255))
        monkeypatch.setattr(self.module, "statvfs", lambda path: big)
        self.events = 0
        self.kill_after: int | None = None
        self.actor = "S0"
        self.active: list[tuple | None] = [("w", model.LINES), None]  # the start processes, by argument
        self.faults: set[str] = set()  # a fault the test arranged for the next warm-up or worktree step
        self.dying = False  # killed: the failed start's cleanup does not run
        self.monkeypatch = monkeypatch
        claim, write_brief, drop_brief = self.module.claim, self.module.write_brief, self.module.drop_brief
        run, warm_up = self.module.run, self.module.warm_up

        def wrapped_claim(briefs, name, meta):
            claim(briefs, name, meta)
            self._after(f"claim {name}")

        def wrapped_brief(briefs, name, task, meta):
            result = write_brief(briefs, name, task, meta)
            self._after(f"brief {name}")
            return result

        def wrapped_drop(briefs, name):
            if not self.dying:
                drop_brief(briefs, name)
                self._after(f"drop {name}")

        def wrapped_run(argv, **kwargs):
            add = argv[:1] == ["git"] and argv[3:5] == ["worktree", "add"]
            faulty = add and "wt" in self.faults
            if faulty:
                argv = [*argv[:-1], "refs/heads/no-such-base"]  # the arranged fault: this add fails
            done = run(argv, **kwargs)
            if faulty:
                self.faults.discard("wt")
            if add or argv[1:3] == ["run", "--bg"]:
                self._after(" ".join(argv[1:5]))
            return done

        def wrapped_warm_up(cwd):
            try:
                warm_up(cwd)
            finally:
                if "warm" in self.faults:
                    self.faults.discard("warm")
                    monkeypatch.delenv("WARM_RC")
                    self._after("warm-up failed")

        monkeypatch.setattr(self.module, "claim", wrapped_claim)
        monkeypatch.setattr(self.module, "write_brief", wrapped_brief)
        monkeypatch.setattr(self.module, "drop_brief", wrapped_drop)
        monkeypatch.setattr(self.module, "run", wrapped_run)
        monkeypatch.setattr(self.module, "warm_up", wrapped_warm_up)
        invariants, transitions, _ = model.make_properties(cfg)
        pinned = {name for name, _ in cfg.expected}
        spec = model.spec(cfg)
        self.c = Conformance(
            successors=lambda s: model.successors(cfg, s), project=self.project, read=self.read,
            initial=(model.initial(cfg),),
            invariants={k: v for k, v in invariants.items() if k in spec.invariants and k not in pinned},
            transitions={k: v for k, v in transitions.items() if k in spec.transition_invariants and k not in pinned},
            idle=lambda actor, s: actor[0] != "S" or s.runs[int(actor[1:])] is None)
        self.c.start()

    def _after(self, what: str) -> None:
        self.events += 1
        self.c.event(self.actor, what)
        if self.kill_after == self.events:
            self.dying = True
            raise Killed

    @staticmethod
    def project(s: model.State) -> tuple:
        return (tuple(tuple(n) for n in s.names),
                tuple(None if r is None else (r.prefix, r.lines) for r in s.runs), s.faults)

    def read(self) -> tuple:
        log = self.ctx["log"].read_text().splitlines() if self.ctx["log"].exists() else []
        out = []
        for name in model.NAMES:
            brief = self.briefs / f"{name}.md"
            rec: int | str | None = None
            if brief.exists():
                text = brief.read_text().removeprefix("TASK BRIEF\n\n").rstrip("\n")
                rec = next((k for k, v in TEXTS.items() if v == text), text)
            term = any(line.startswith(f"run --bg --name {name} ") for line in log)
            out.append(((self.briefs / f"{name}.meta.json").exists(), rec, (self.worktrees / name).is_dir(), term))
        return tuple(out), tuple(self.active), frozenset(self.faults)

    def tasks(self, lines: tuple[tuple[str, int], ...]) -> Path:
        path = self.ctx["tmp"] / "tasks.txt"
        path.write_text("".join(f"{ident}\t{TEXTS[text]}\n" for ident, text in lines))
        return path

    def _begin(self, prefix: str, lines: tuple[tuple[str, int], ...], by: str | None) -> Path:
        """A start process with these arguments exists: the first one is the model's initial
        state; a later one is an operator's rerun (O) or an environment move (E)."""
        if by is not None:
            self.active[0] = (prefix, lines)
            if by == "E":
                self.c.environment(f"a start of prefix {prefix}")
            else:
                self.c.event(by, f"reruns under prefix {prefix}")
        return self.tasks(lines)

    def _returned(self) -> None:
        self.active[0] = None
        self.c.event(self.actor, "start returned")
        self.c.end(self.actor)

    def start(self, prefix: str, lines: tuple[tuple[str, int], ...], *, by: str | None = "O",
              kill_after: int | None = None) -> int | None:
        """One real start in-process; None when it was killed."""
        tasks = self._begin(prefix, lines, by)
        self.events, self.kill_after, self.dying = 0, kill_after, False
        try:
            rc = self.module.main(["start", "--repo", str(self.repo), "--tasks", str(tasks), "--prefix", prefix])
        except Killed:
            self.active[0] = None
            self.c.crash(self.actor)
            return None
        self._returned()
        return rc

    def script(self, prefix: str, lines: tuple[tuple[str, int], ...], *, by: str = "E") -> subprocess.CompletedProcess:
        """The real script, as tests/test_devkit_workers_prune.py runs it (no fault arranged)."""
        tasks = self._begin(prefix, lines, by)
        done = kit._workers(self.ctx, "start", "--repo", str(self.repo), "--tasks", str(tasks), "--prefix", prefix)
        self._returned()
        return done

    def prune(self, *forced: str) -> subprocess.CompletedProcess:
        """The operator's ordinary prune (its default age keeps every worktree a start just made), with
        --force for names whose worktree exists and whose worker never ran."""
        assert all(run is None for run in self.active)
        hc = Path(self.ctx["env"]["MFR_HC_BIN"])
        if "  ls)" not in hc.read_text():  # no terminal is live
            hc.write_text(hc.read_text().replace('case "$1" in\n', 'case "$1" in\n  ls) echo "[]";;\n', 1))
        self.ctx["env"]["MFR_STATE_DIR"] = str(self.ctx["tmp"] / "state")
        done = kit._workers(self.ctx, "prune", "--repo", str(self.repo), *(f"--force={name}" for name in forced))
        assert done.returncode == 0, done.stdout + done.stderr
        self.c.event("O", "prune" + "".join(f" --force {name}" for name in forced))
        return done

    def fail_next_worktree(self) -> None:
        self.faults.add("wt")
        self.c.environment("the next worktree step will fail")

    def fail_next_warm_up(self) -> None:
        self.faults.add("warm")
        self.monkeypatch.setenv("WARM_RC", "1")
        self.c.environment("the next warm-up will fail")

    def converged(self, goal: str) -> bool:
        return all(model.RECOVERABLE[goal](s) for s in self.c.candidates)


A_B = model.LINES


def test_start_and_its_refusals_conform(workers_repo, monkeypatch):
    r = StartWorld(workers_repo, monkeypatch, replace(model.CONFIGS["batches"], env_budget=2))
    assert r.start("w", A_B, by=None) == 0
    assert r.c.last[0] == ((True, 0, True, True), (True, 1, True, True)) + (tuple(model.UNUSED),) * 4
    assert r.converged("EveryLineStartsWithoutANewPrefix")
    # The same names again, a's brief edited: refused before anything is written.
    refused = r.script("w", model.EDITED)
    assert (refused.returncode, refused.stderr) == (
        2, "mfr-agent-workers: worker w-a was already started here; use another --prefix or id\n")
    # One brief on both lines: refused, nothing written.
    refused = r.script("x", model.SAME_TWICE)
    assert refused.returncode == 2 and "have the same brief" in refused.stderr
    assert r.c.last[0][2:] == (tuple(model.UNUSED),) * 4, "\n".join(r.c.trace)


@pytest.mark.parametrize("n", range(1, 10))
def test_a_start_killed_after_every_write_starts_again_after_a_prune(workers_repo, monkeypatch, n):
    """start killed right after its n-th write (two claims, two briefs, then per line a worktree
    and an hc run); the same start of the lines that never started is refused, and runs once the
    operator's prune cleared what the kill left (with --force for a worktree whose worker never
    ran). n = 9 is never reached."""
    r = StartWorld(workers_repo, monkeypatch, model.CONFIGS["restart"])
    rc = r.start("w", A_B, by=None, kill_after=n)
    assert (rc is None) == (n <= 8)
    names = r.c.last[0]
    left = tuple(line for line in A_B if not names[model.NAMES.index(f"w-{line[0]}")][3])
    claimed = [f"w-{ident}" for ident, _ in left if names[model.NAMES.index(f"w-{ident}")][0]]
    if claimed:
        assert r.start("w", left) == 2  # a claimed name is refused until prune clears it
        r.prune(*(name for name in claimed if names[model.NAMES.index(name)][2]))
    if left:
        assert r.start("w", left) == 0
    assert r.converged("EveryLineStartsWithoutANewPrefix"), "\n".join(r.c.trace)
    assert all(t for *_, t in r.c.last[0][:2])


def test_a_killed_start_is_redone_under_another_prefix(workers_repo, monkeypatch):
    r = StartWorld(workers_repo, monkeypatch, model.CONFIGS["start"])
    assert r.start("w", A_B, by=None, kill_after=3) is None  # after w-a's brief
    assert r.c.last[0][:2] == ((True, 0, False, False), (True, None, False, False))
    assert r.start("w", A_B) == 2
    assert r.start("x", A_B) == 0
    assert r.converged("EveryLineStartsUnderSomePrefix"), "\n".join(r.c.trace)


def test_failed_warm_up_and_worktree_steps_conform(workers_repo, monkeypatch):
    r = StartWorld(workers_repo, monkeypatch, replace(model.CONFIGS["restart"], env_budget=2))
    r.fail_next_warm_up()
    assert r.start("w", A_B, by=None) == 2
    assert r.c.last[0][:2] == (tuple(model.UNUSED),) * 2  # what the start claimed went
    r.fail_next_worktree()
    assert r.start("w", A_B) == 1  # w-a fails and its claim goes, w-b starts
    assert r.c.last[0][:2] == (tuple(model.UNUSED), (True, 1, True, True))
    assert not r.converged("EveryLineStartsWithoutANewPrefix")
    assert r.start("w", (A_B[0],)) == 0  # the same line, the same prefix
    assert r.converged("EveryLineStartsWithoutANewPrefix"), "\n".join(r.c.trace)


# --- teeth: the real code with one step changed must fail on a named event -----------


def test_a_queue_that_never_removes_a_dead_ticket_does_not_conform(queue_world, monkeypatch):
    r = queue_world()

    def alive(self, path):  # the lock is probed, the dead file left in place
        return _probe(path)

    for sup in r.sups:
        sup.q._alive = sup._wrap("_alive", types.MethodType(alive, sup.q))
    r.kill(0)
    with pytest.raises(Disagreement, match="^slot: "):
        r.step(1)


def test_a_queue_that_keeps_its_slot_during_the_stagger_does_not_conform(queue_world, monkeypatch):
    r = queue_world()
    real_close = os.close
    r.run_to_worker(0)
    r.end(0)
    proxy = types.SimpleNamespace(**{k: getattr(os, k) for k in dir(os) if not k.startswith("__")})

    def close(fd: int) -> None:  # the queue's own close of a slot descriptor does nothing
        if not os.readlink(f"/proc/self/fd/{fd}").endswith("/slot-0"):
            real_close(fd)

    proxy.close = close
    monkeypatch.setattr(r.module, "os", proxy)
    r.step(1)  # slot-0
    r.step(1)  # the stagger is not over: the slot should be closed before the sleep
    with pytest.raises(Disagreement, match="^sleep: "):
        r.step(1)


def test_a_queue_with_one_slot_too_many_does_not_conform(queue_world, monkeypatch):
    r = queue_world()
    slot = r.module.StartQueue._slot
    for sup in r.sups:
        sup.q._slot = sup._wrap("_slot", lambda q=sup.q: slot(types.SimpleNamespace(dir=q.dir, slots=q.slots + 1)))
    r.run_to_worker(0)
    with pytest.raises(Disagreement, match="^slot: "):
        r.step(1)


def test_a_start_without_the_duplicate_check_does_not_conform(workers_repo, monkeypatch):
    r = StartWorld(workers_repo, monkeypatch, model.CONFIGS["batches"])
    assert r.start("w", A_B, by=None) == 0
    monkeypatch.setattr(r.module, "refuse_duplicates", lambda work: None)
    with pytest.raises(Disagreement, match="^claim x-a: "):
        r.start("x", model.SAME_TWICE, by="E")


# --- the late-entry interleaving ------------------------------------------------------


def test_a_late_older_ticket_conforms(queue_world):
    """The late-entry configuration on the real queue: ticket 1 enters and locks a slot
    before ticket 0 enters, and both read last-start before either writes it. The model
    allows this interleaving only because its OldestLiveTicketStartsFirst and
    StartsAreStaggered violations are pinned there (see the model's LATE_ENTRY_* texts)."""
    r = queue_world(LATE)
    r.step(1)  # ticket 1 enters first
    r.step(1)  # its head check passes and it locks slot-0
    r.step(0)  # ticket 0 enters
    r.step(0)  # it is the oldest: slot-1
    r.step(0)  # reads last-start: none
    r.step(1)  # reads last-start: none
    assert _probe(r.queue / f"wait-{_ticket(0)}")
    r.step(1)  # ticket 1 writes last-start while the older ticket 0 waits, live
    r.step(0)  # ticket 0 writes last-start too, at the same instant
    for _ in range(2):
        r.step(0)
        r.step(1)
    assert [t[:2] for t in r.read()[0]] == [("none", "run"), ("none", "run")]
    assert "Q1 _mark_start ~ Q1: writes last-start" in r.c.trace
