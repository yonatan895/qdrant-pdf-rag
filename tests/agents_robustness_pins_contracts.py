"""The agent tools' defects the robustness inventory reproduced, each pinned as the property the docs
promise, xfail(strict=True) with the defect in words (docs/agents-vm.md: paced starts, worker time limit,
retention and disk, advisor, test runs). Host-run: the unit lane refuses any xfail, so the pins wait here,
beside the stress rows in tests/test_devkit_kit.py whose helpers they share; a fix moves its row into that
suite without the marker.

    mfr-pytest <worktree> tests/agents_robustness_pins_contracts.py
"""

import contextlib
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tests import test_devkit_kit as kit
from tests.test_devkit_kit import (
    ADVISOR_BIN,
    DISK_HARNESS,
    EMIT_LOOP,
    NOTES_BIN,
    TEST_BIN,
    WORKERS_BIN,
    _advisor_world_with_notes,
    _base_repo,
    _git,
    _mfr_test_base,
    _prune,
    _relay_world,
    _supervised,
    _wait_for,
    _whole_jsonl,
    _workers,
)

# The fixtures the pinned rows share with tests/test_devkit_kit.py.
pruning, swarm, workers_repo, world = kit.pruning, kit.swarm, kit.workers_repo, kit.world

# The git every advisor pass runs first, on the PATH the pass hands to git: it holds the pass there until
# eight passes are there too (at most 3 s), so that passes that do not take turns all check at once.
GIT_BARRIER = """#!/bin/sh
: > "{ready}/$PPID"
n=0
while [ ! -e "{go}" ] && [ "$(ls "{ready}" | wc -l)" -lt 8 ] && [ "$n" -lt 300 ]; do sleep 0.01; n=$((n + 1)); done
: > "{go}"
exec {git} "$@"
"""


GIT_HANG = """#!/bin/sh
: > "{marker}"
exec sleep 60
"""


@pytest.mark.xfail(strict=True, reason="advisor passes do not take turns: passes at once each check from their own copy "
                   "of the dedupe state, so each emits the same notes, and they replace the same staged files, so "
                   "some fail")
def test_advisor_passes_run_at_once_take_turns_and_each_note_leaves_once(world, swarm):
    """Eight mfr-advisor once at the same moment (as beside the watch loop): each pass ends cleanly, the
    three notes leave once, and the state and heartbeat stay whole. A pass SIGKILLed mid-check holds
    nothing: the next ordinary pass runs."""
    _advisor_world_with_notes(world)
    git = shutil.which("git")
    ready, go = world.tmp / "ready", world.tmp / "go"
    ready.mkdir()
    for name, text in (("barrier", GIT_BARRIER.format(ready=ready, go=go, git=git)),
                       ("hang", GIT_HANG.format(marker=world.tmp / "hanging"))):
        (world.tmp / name).mkdir()
        (world.tmp / name / "git").write_text(text)
        (world.tmp / name / "git").chmod(0o755)
    outs = [world.tmp / f"pass-{i}.out" for i in range(8)]
    procs = []
    for out in outs:
        with out.open("w") as handle:
            procs.append(swarm([sys.executable, "-I", str(ADVISOR_BIN), "once"],
                               env=world.env(PATH=f"{world.tmp / 'barrier'}:{os.environ['PATH']}"),
                               stdout=handle, stderr=subprocess.STDOUT))
    codes = [proc.wait(timeout=120) for proc in procs]
    assert codes == [0] * 8, [out.read_text()[-400:] for out in outs]
    notes = _whole_jsonl(world.notes / "notes.jsonl")
    assert sorted(n["check"] for n in notes) == ["C1", "C3", "C6"], [n["id"] for n in notes]
    assert sorted(int(out.read_text().split()[1][6:]) for out in outs) == [0] * 7 + [3]
    json.loads((world.state / "state.json").read_text())
    json.loads((world.notes / "advisor.json").read_text())
    killed = swarm([sys.executable, "-I", str(ADVISOR_BIN), "once"],
                   env=world.env(PATH=f"{world.tmp / 'hang'}:{os.environ['PATH']}"))
    _wait_for((world.tmp / "hanging").exists, "the pass in git")
    swarm.kill(killed)
    done = world.once()
    assert done.returncode == 0 and done.stdout.startswith("worker=w-1 notes=0 "), done.stdout + done.stderr


def _never(predicate, what: str, seconds: float = 1.5) -> None:
    """Fails if predicate becomes true within seconds: for a "never happens" property."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        assert not predicate(), what
        time.sleep(0.01)


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    with contextlib.suppress(OSError):  # a zombie of ours is gone for this purpose
        if Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] == "Z":
            return False
    return True


def _kill_pid_file(path: Path) -> None:
    with contextlib.suppress(OSError, ValueError):
        os.kill(int(path.read_text().strip()), signal.SIGKILL)


@pytest.mark.xfail(strict=True, reason="a SIGKILLed supervisor frees its slot while its worker runs on, so the queue "
                                       "starts another worker beside it past max-parallel")
def test_a_worker_whose_supervisor_is_killed_still_holds_its_slot(tmp_path, swarm):
    queue, ledgers, log = tmp_path / "queue", tmp_path / "ledger", tmp_path / "runs.log"
    ledgers.mkdir()
    flags = ("--limit", "60", "--queue", str(queue), "--max-parallel", "1", "--stagger", "0", "--ledgers", str(ledgers))
    first = _supervised(swarm, tmp_path, f'echo "S first" >> {log}; exec sleep 30', *flags,
                       "--ticket", f"{1:020d}-0000")
    _wait_for(lambda: log.exists(), "the first worker's start")
    second = _supervised(swarm, tmp_path, f'echo "S second" >> {log}', *flags, "--ticket", f"{2:020d}-0000")
    _wait_for(lambda: len(list(queue.glob("wait-*"))) == 1, "the second supervisor in the queue")
    os.kill(first.pid, signal.SIGKILL)  # the supervisor only: an OOM kill, not hc kill
    first.wait(timeout=30)
    os.killpg(first.pid, 0)  # its worker runs on
    _never(lambda: "S second" in log.read_text(), "a second worker started beside the first")
    assert second.poll() is None


@pytest.mark.xfail(strict=True, reason="a SIGKILLed supervisor leaves its worker running with no time limit: nothing "
                                       "ties the worker's life to the supervisor's")
def test_a_worker_does_not_outlive_its_killed_supervisor(tmp_path, swarm):
    pid = tmp_path / "worker.pid"
    proc = _supervised(swarm, tmp_path, f'echo $$ > {pid}; exec sleep 30', "--limit", "60")
    _wait_for(lambda: pid.exists() and pid.read_text().strip(), "the worker")
    os.kill(proc.pid, signal.SIGKILL)
    proc.wait(timeout=30)
    worker = int(pid.read_text())
    _wait_for(lambda: not _alive(worker), "the worker to end with its supervisor", seconds=1)


@pytest.mark.xfail(strict=True, reason="a SIGTERM the supervisor passes on is never escalated: a worker that ignores "
                                       "it runs on after the grace")
def test_a_worker_that_ignores_sigterm_is_killed_after_the_grace(tmp_path, swarm):
    pid = tmp_path / "worker.pid"
    proc = _supervised(swarm, tmp_path, f"trap '' TERM; echo $$ > {pid}; while :; do sleep 0.05; done",
                      "--limit", "60", "--grace", "1")
    _wait_for(lambda: pid.exists() and pid.read_text().strip(), "the worker")
    proc.send_signal(signal.SIGTERM)  # hc kill
    worker = int(pid.read_text())
    _wait_for(lambda: not _alive(worker), "the worker to end after the grace", seconds=2)


@pytest.mark.xfail(strict=True, reason="a worker that exits normally leaves its detached children running: only the "
                                       "time-limit and disk paths kill what was adopted")
def test_nothing_a_worker_detached_outlives_its_supervisor(tmp_path, swarm):
    child = tmp_path / "child.pid"
    detach = ("import os, sys, time; os.setsid(); open(sys.argv[1], 'w').write(str(os.getpid())); time.sleep(30)")
    proc = _supervised(swarm, tmp_path, f'"$PY" -c "{detach}" {child} & while [ ! -s {child} ]; do sleep 0.01; done; '
                      "exit 0", "--limit", "60")
    try:
        assert proc.wait(timeout=30) == 0
        _wait_for(lambda: not _alive(int(child.read_text())), "the detached child to end", seconds=1)
    finally:
        _kill_pid_file(child)


# git as start runs it, holding each start at its exclude step until six are there (at most 3 s): every
# start has passed its "already started" check by then.
START_BARRIER = """#!/bin/sh
case "$*" in *--git-common-dir*)
  : > "{ready}/$PPID"
  n=0
  while [ ! -e "{go}" ] && [ "$(ls "{ready}" | wc -l)" -lt 6 ] && [ "$n" -lt 300 ]; do sleep 0.01; n=$((n + 1)); done
  : > "{go}";;
esac
exec {git} "$@"
"""


@pytest.mark.xfail(strict=True, reason="the already-started check and the brief write are not one step: starts of the "
                                       "same name at once all pass the check and each rewrites the brief")
def test_starts_of_one_name_at_once_start_it_once_and_refuse_the_rest(workers_repo, swarm):
    ctx = workers_repo
    tmp = ctx["tmp"]
    ready, go, shim = tmp / "ready", tmp / "go", tmp / "barrier"
    ready.mkdir()
    shim.mkdir()
    (shim / "git").write_text(START_BARRIER.format(ready=ready, go=go, git=shutil.which("git")))
    (shim / "git").chmod(0o755)
    env = {**ctx["env"], "PATH": f"{shim}:{ctx['env']['PATH']}"}
    procs = []
    for k in range(6):
        tasks = tmp / f"tasks-{k}.txt"
        tasks.write_text(f"same\tvariant {k}\n")
        with (tmp / f"start-{k}.err").open("w") as err:
            procs.append(swarm([sys.executable, "-c", DISK_HARNESS, str(WORKERS_BIN), "start", "--repo",
                                str(ctx["repo"]), "--tasks", str(tasks)], env=env, cwd=tmp, stderr=err))
    codes = [proc.wait(timeout=120) for proc in procs]
    refusal = "mfr-agent-workers: worker w-same was already started here; use another --prefix or id\n"
    assert sorted(codes) == [0] + [2] * 5, codes
    winner = codes.index(0)
    for k, code in enumerate(codes):
        if code:
            assert (tmp / f"start-{k}.err").read_text() == refusal
    assert (tmp / "agent-worktrees/.briefs/w-same.md").read_text().endswith(f"variant {winner}\n")
    assert len([line for line in ctx["log"].read_text().splitlines() if line.startswith("run ")]) == 1


@pytest.mark.xfail(strict=True, reason="a failed warm-up leaves the briefs it wrote, so the same start is refused as "
                                       "already started")
def test_the_same_start_runs_after_a_failed_warm_up(workers_repo):
    ctx = workers_repo
    ctx["tasks"].write_text("one\tWrite RESULT.txt\n")
    ctx["env"]["WARM_RC"] = "1"
    assert _workers(ctx, "start", "--repo", str(ctx["repo"]), "--tasks", str(ctx["tasks"])).returncode == 2
    del ctx["env"]["WARM_RC"]
    again = _workers(ctx, "start", "--repo", str(ctx["repo"]), "--tasks", str(ctx["tasks"]))
    assert again.returncode == 0, again.stderr


@pytest.mark.xfail(strict=True, reason="a line whose worktree step failed keeps its briefs, so once the cause is gone "
                                       "the same start of that line is refused as already started")
def test_a_line_that_failed_its_worktree_step_starts_on_the_next_start(workers_repo):
    ctx = workers_repo
    _git(ctx["repo"], "branch", "agents/w-two")  # the worktree step fails for w-two
    ctx["tasks"].write_text("one\tA\ntwo\tB\n")
    done = _workers(ctx, "start", "--repo", str(ctx["repo"]), "--tasks", str(ctx["tasks"]))
    assert done.returncode == 1 and "worker=w-two start=failed step=worktree" in done.stdout
    _git(ctx["repo"], "branch", "-D", "agents/w-two")
    ctx["tasks"].write_text("two\tB\n")
    again = _workers(ctx, "start", "--repo", str(ctx["repo"]), "--tasks", str(ctx["tasks"]))
    assert again.returncode == 0, again.stderr


# mfr-gitlab as prune runs it, but the read of w-done's branch first starts a process in w-done's tree: a
# worker's tool, a person's shell, entering after prune's liveness verdict and before the removal.
ENTER_TREE = """#!/bin/sh
if [ "$*" = "fetch --ref agents/w-done" ]; then
  (cd "{tree}" && exec sleep 60) > /dev/null 2>&1 &
  echo $! > "{pid}"
fi
exec {gitlab} "$@"
"""


@pytest.mark.xfail(strict=True, reason="prune checks liveness at its verdict only: a process that enters the tree "
                                       "after it is removed with the tree")
def test_prune_keeps_a_tree_a_process_entered_after_the_verdict(pruning):
    ctx = pruning
    tmp = ctx["tmp"]
    pid = tmp / "entered.pid"
    wrapper = tmp / "mfr-gitlab-enter"
    wrapper.write_text(ENTER_TREE.format(tree=ctx["worktrees"] / "w-done", pid=pid, gitlab=ctx["env"]["MFR_GITLAB_BIN"]))
    wrapper.chmod(0o755)
    ctx["env"]["MFR_GITLAB_BIN"] = str(wrapper)
    try:
        done = _prune(ctx)
        assert done.returncode == 0, done.stdout + done.stderr
        assert _alive(int(pid.read_text()))
        assert (ctx["worktrees"] / "w-done").is_dir(), done.stdout
    finally:
        _kill_pid_file(pid)


@pytest.mark.xfail(strict=True, reason="a forced prune ignores a failed git bundle and removes the tree and branch "
                                       "whose commits only the bundle would have kept")
def test_a_forced_prune_whose_archive_step_fails_keeps_the_worker(pruning):
    ctx = pruning
    shim = ctx["tmp"] / "no-space"
    shim.mkdir()
    (shim / "git").write_text(f'#!/bin/sh\ncase " $* " in *" bundle "*) echo "fatal: No space left on device" >&2; '
                              f'exit 128;; esac\nexec {shutil.which("git")} "$@"\n')
    (shim / "git").chmod(0o755)
    ctx["env"]["PATH"] = f"{shim}:{ctx['env']['PATH']}"
    head = _git(ctx["worktrees"] / "w-ahead", "rev-parse", "HEAD").strip()
    _prune(ctx, "--force", "w-ahead")
    assert (ctx["worktrees"] / "w-ahead").is_dir()
    assert _git(ctx["repo"], "rev-parse", "refs/heads/agents/w-ahead").strip() == head


@pytest.mark.xfail(strict=True, reason="relay reads an unreadable relayed.json as its first pass and marks every "
                                       "pending note seen without typing it")
def test_relay_types_a_new_note_after_its_state_file_is_torn(tmp_path):
    env = _relay_world(tmp_path)
    notes = Path(env["MFR_NOTES_DIR"]) / "notes.jsonl"
    (tmp_path / "idle").touch()
    notes.write_text(json.dumps({"id": "1" * 16, "worker": "w-1", "check": "C3", "text": "one"}) + "\n")
    assert subprocess.run([sys.executable, str(NOTES_BIN), "relay"], env=env, check=False).returncode == 0
    with notes.open("a") as stream:
        stream.write(json.dumps({"id": "2" * 16, "worker": "w-1", "check": "C3", "text": "two"}) + "\n")
    state = tmp_path / "home/.local/state/mfr-notes/relayed.json"
    state.write_text(state.read_text()[:5])  # torn: a full disk, a crash of the writer
    assert subprocess.run([sys.executable, str(NOTES_BIN), "relay"], env=env, check=False).returncode == 0
    typed = (tmp_path / "typed.log").read_text().splitlines() if (tmp_path / "typed.log").exists() else []
    assert typed == [f"[mfr-advisor] note {'2' * 16} for w-1: /work/.mfr/notes/w-1.md"]


@pytest.mark.xfail(strict=True, reason="a note appended after a torn line (a short write) is glued to it, and both "
                                       "vanish from every reader")
def test_a_note_emitted_after_a_torn_line_still_lists(tmp_path):
    env = _relay_world(tmp_path)
    (tmp_path / "work").mkdir()
    notes = Path(env["MFR_NOTES_DIR"]) / "notes.jsonl"
    whole = json.dumps({"id": "1" * 16, "worker": "w-1", "check": "C3", "text": "one"}) + "\n"
    notes.write_text(whole + whole[:30])  # the advisor's last append stopped short
    emitted = subprocess.run([sys.executable, "-c", EMIT_LOOP, str(ADVISOR_BIN), str(0x2222), "1"], env=env,
                             check=False)
    assert emitted.returncode == 0
    listed = subprocess.run([sys.executable, str(NOTES_BIN), "list", "--all"], env=env, capture_output=True,
                            text=True, check=False)
    assert f"{0x2222:016x} w-1 C3 open " in listed.stdout, listed.stdout


@pytest.mark.xfail(strict=True, reason="a plain mfr-test run has no SIGTERM handler: its pytest, in a session of its "
                                       "own, runs on after mfr-test is stopped")
def test_a_stopped_mfr_test_run_stops_its_pytest(tmp_path, swarm):
    runner, pid = tmp_path / "runner", tmp_path / "pytest.pid"
    runner.write_text(f"#!/bin/sh\necho $$ > {pid}\nexec sleep 30\n")
    runner.chmod(0o755)
    proc = swarm([sys.executable, str(TEST_BIN), "-q"], env={**os.environ, "MFR_TEST_PYTHON": str(runner)})
    try:
        _wait_for(lambda: pid.exists() and pid.read_text().strip(), "pytest")
        proc.send_signal(signal.SIGTERM)  # a cancelled tool call
        proc.wait(timeout=30)
        _wait_for(lambda: not _alive(int(pid.read_text())), "pytest to stop with mfr-test", seconds=1)
    finally:
        _kill_pid_file(pid)


@pytest.mark.xfail(strict=True, reason="a SIGKILLed mfr-test --base leaves its temporary base worktree, and no later "
                                       "run sweeps it")
def test_the_next_base_run_leaves_no_tree_a_killed_one_left(tmp_path, swarm):
    repo, _base, briefs = _base_repo(tmp_path)
    hang, pid = tmp_path / "hang-python", tmp_path / "pytest.pid"
    hang.write_text(f"#!/bin/sh\necho $$ > {pid}\nexec sleep 30\n")
    hang.chmod(0o755)
    (tmp_path / "ledger").mkdir()
    (tmp_path / "tmp").mkdir()
    proc = swarm([sys.executable, str(TEST_BIN), "--base", "tests/test_new.py"], cwd=repo,
                 env={"PATH": os.environ["PATH"], "MFR_TEST_PYTHON": str(hang), "OPENCODE_CONFIG": str(briefs / "w-one.json"),
                      "MFR_WORKER": "w-one", "MFR_LEDGER_DIR": str(tmp_path / "ledger"), "TMPDIR": str(tmp_path / "tmp")})
    try:
        _wait_for(lambda: pid.exists() and pid.read_text().strip(), "the base run")
        os.kill(proc.pid, signal.SIGKILL)
        proc.wait(timeout=30)
    finally:
        _kill_pid_file(pid)
    done = _mfr_test_base(tmp_path, repo, briefs, "tests/test_new.py")
    assert done.returncode == 0, done.stderr
    assert list((tmp_path / "tmp").iterdir()) == []
    assert _git(repo, "worktree", "list", "--porcelain").count("worktree ") == 1
