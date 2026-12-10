"""mfr-agent-workers: start, queue, pacing, standing decisions, time limits, disk guard, collect, prune."""

import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import time
from pathlib import Path

import pytest

from tests import helpers_devkit_kit as kit
from tests.helpers_airgap import REPO
from tests.helpers_devkit_kit import (
    DISK_HARNESS,
    FAKE_MFR_OPENCODE,
    _archive,
    _commit,
    _git,
    _gone,
    _load_workers,
    _locked,
    _prune,
    _session_ids,
    _workers,
)

pruning, workers_repo = kit.pruning, kit.workers_repo


def test_start_keeps_each_workers_scratch_directory_out_of_git_once(workers_repo):
    ctx = workers_repo
    exclude = ctx["repo"] / ".git/info/exclude"
    exclude.write_text("# the repository's own line, kept\nrefdocs-cache/")  # no final newline
    for prefix in ("w", "v"):
        done = _workers(ctx, "start", "--repo", str(ctx["repo"]), "--tasks", str(ctx["tasks"]), "--prefix", prefix)
        assert done.returncode == 0, done.stdout + done.stderr
    assert exclude.read_text() == "# the repository's own line, kept\nrefdocs-cache/\n/.scratch/\n"
    tree = ctx["tmp"] / "agent-worktrees/w-one"
    (tree / ".scratch").mkdir()
    (tree / ".scratch/notes.txt").write_text("x\n")
    (tree / "kept.txt").write_text("x\n")
    assert _git(tree, "status", "--porcelain", "--untracked-files=all").splitlines() == ["?? kept.txt"]


def test_workers_get_their_own_worktrees_and_run_mfr_opencode_under_hc(workers_repo):
    ctx = workers_repo
    done = _workers(ctx, "start", "--repo", str(ctx["repo"]), "--tasks", str(ctx["tasks"]))
    assert done.returncode == 0, done.stdout + done.stderr
    worktrees = ctx["tmp"] / "agent-worktrees"
    calls = ctx["log"].read_text().splitlines()
    # One serial warm-up turn on the fresh HOME before any worker starts.
    assert calls[0] == "mfr-opencode run Reply with the single word OK. Do not use any tool."
    briefs = worktrees / ".briefs"
    start_line = ("Carry out the task in your instructions under the heading TASK BRIEF. It is the only task. "
                  "If you lose track, re-read that block and continue. Start now.")
    # The brief travels as instructions (sent on every step), never as the prompt; hc run passes no
    # environment, so the wrapper takes the config and the ledger's worker name as flags, and no env
    # wrapper stands in front of it. The labels put each worker in herdr-app's view. Each worker runs
    # under the supervisor that holds its wall-clock limit (default 3300 s) and waits in the start queue
    # (default 4 at once, 20 s apart); hc run passes no environment, so the queue's settings are flags.
    supervisor = f"{sys.executable} {REPO / 'images/devkit/bin/mfr-agent-workers'} supervise --limit 3300"
    tickets = [re.search(r" --ticket ([0-9]{20}-[0-9]{4}) ", call).group(1) for call in calls[1:]]
    assert [t[-4:] for t in tickets] == ["0000", "0001"] and tickets[0][:20] == tickets[1][:20]
    assert calls[1:] == [f"run --bg --name w-{i} --cwd {worktrees / f'w-{i}'} --no-parent "
                         f"--label herdr.space=mfr --label herdr.tab=w-{i} -- {supervisor} --queue {briefs / 'queue'} "
                         f"--ticket {ticket} --max-parallel 4 --stagger 20 --ledgers /work/.mfr/ledger -- "
                         f"mfr-opencode run --mfr-config {briefs / f'w-{i}.json'} --mfr-worker w-{i} {start_line}"
                         for i, ticket in zip(("one", "bad"), tickets, strict=True)]
    assert "pacing max-parallel=4 stagger=20" in done.stdout.splitlines()
    assert (briefs / "w-one.md").read_text() == "TASK BRIEF\n\nWrite RESULT.txt\n"
    # Headless workers never undo, so their config turns OpenCode's snapshots off.
    assert json.loads((briefs / "w-one.json").read_text()) == {
        "instructions": [str(briefs / "w-one.md")], "snapshot": False,
        "tools": {"execute": False, "question": False, "subagent": False, "task": False}}
    # The briefs live outside every worktree, so a worker cannot commit one.
    assert _git(worktrees / "w-one", "status", "--porcelain") == ""
    branches = _git(ctx["repo"], "worktree", "list", "--porcelain")
    assert "branch refs/heads/agents/w-one" in branches and "branch refs/heads/agents/w-bad" in branches
    collected = _workers(ctx, "collect", "--tasks", str(ctx["tasks"]), "--logs", str(ctx["tmp"] / "logs"))
    assert collected.returncode == 1
    assert "worker=w-one ended=True reason=exit exit_code=0 ok=yes" in collected.stdout
    assert "worker=w-bad ended=True reason=exit exit_code=3 ok=no" in collected.stdout
    assert collected.stdout.splitlines()[-1] == "workers=2 failures=1 stale-decisions=0 advisor=absent"
    assert (ctx["tmp"] / "logs/w-one.log").read_text() == "DONE w-one\n"
    # The state database now exists: a second batch starts without another warm-up.
    ctx["log"].unlink()
    ctx["tasks"].write_text("two\tAnother task\n")
    assert _workers(ctx, "start", "--repo", str(ctx["repo"]), "--tasks", str(ctx["tasks"])).returncode == 0
    assert [c.split(" --cwd")[0] for c in ctx["log"].read_text().splitlines()] == ["run --bg --name w-two"]


def test_a_second_start_with_the_same_name_leaves_the_first_workers_brief_alone(workers_repo):
    ctx = workers_repo
    assert _workers(ctx, "start", "--repo", str(ctx["repo"]), "--tasks", str(ctx["tasks"])).returncode == 0
    brief = ctx["tmp"] / "agent-worktrees/.briefs/w-one.md"
    meta = ctx["tmp"] / "agent-worktrees/.briefs/w-one.meta.json"
    before, meta_before = brief.read_bytes(), meta.read_bytes()
    ctx["log"].unlink()
    ctx["tasks"].write_text("one\tA different task\nnew\tAnother\n")
    again = _workers(ctx, "start", "--repo", str(ctx["repo"]), "--tasks", str(ctx["tasks"]))
    assert again.returncode == 2
    assert again.stderr == "mfr-agent-workers: worker w-one was already started here; use another --prefix or id\n"
    # Nothing was written or started for any line of the refused batch.
    assert brief.read_bytes() == before and meta.read_bytes() == meta_before
    assert not (ctx["tmp"] / "agent-worktrees/.briefs/w-new.md").exists()
    assert not ctx["log"].exists() and "agents/w-new" not in _git(ctx["repo"], "branch", "--list")
    # The next ordinary operation: another prefix starts both.
    ok = _workers(ctx, "start", "--repo", str(ctx["repo"]), "--tasks", str(ctx["tasks"]), "--prefix", "x")
    assert ok.returncode == 0, ok.stdout + ok.stderr


# git as start runs it, holding each start at the resolution of its base, after its "already started" check,
# until six starts are there (at most 10 s): every start has passed that check before any writes.
SAME_NAME_BARRIER = """#!/bin/sh
case "$*" in *"^{{commit}}"*)
  : > "{ready}/$PPID"
  n=0
  while [ ! -e "{go}" ] && [ "$(ls "{ready}" | wc -l)" -lt 6 ] && [ "$n" -lt 1000 ]; do sleep 0.01; n=$((n + 1)); done
  : > "{go}";;
esac
exec {git} "$@"
"""


def test_starts_of_one_name_at_once_start_it_once_and_the_others_touch_nothing(workers_repo):
    ctx = workers_repo
    tmp = ctx["tmp"]
    ready, go, shim = tmp / "ready", tmp / "go", tmp / "barrier"
    ready.mkdir()
    shim.mkdir()
    (shim / "git").write_text(SAME_NAME_BARRIER.format(ready=ready, go=go, git=shutil.which("git")))
    (shim / "git").chmod(0o755)
    env = {**ctx["env"], "PATH": f"{shim}:{ctx['env']['PATH']}"}
    procs = []
    try:
        for k in range(6):
            tasks = tmp / f"tasks-{k}.txt"
            tasks.write_text(f"same\tvariant {k}\n")
            with (tmp / f"start-{k}.err").open("w") as err:
                procs.append(subprocess.Popen(
                    [sys.executable, "-c", DISK_HARNESS, str(REPO / "images/devkit/bin/mfr-agent-workers"), "start",
                     "--repo", str(ctx["repo"]), "--tasks", str(tasks)],
                    env=env, cwd=tmp, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=err))
        codes = [proc.wait(timeout=60) for proc in procs]
    finally:
        for proc in procs:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
    assert len(list(ready.iterdir())) == 6  # every start passed its check before any went on
    refusal = "mfr-agent-workers: worker w-same was already started here; use another --prefix or id\n"
    assert sorted(codes) == [0] + [2] * 5, codes
    winner = codes.index(0)
    assert [(tmp / f"start-{k}.err").read_text() for k, code in enumerate(codes) if code] == [refusal] * 5
    # The one started worker keeps everything its start wrote: the losers removed nothing of it.
    briefs = tmp / "agent-worktrees/.briefs"
    assert sorted(p.name for p in briefs.iterdir() if p.name != "queue") == ["w-same.json", "w-same.md",
                                                                             "w-same.meta.json"]
    assert (briefs / "w-same.md").read_text() == f"TASK BRIEF\n\nvariant {winner}\n"
    assert json.loads((briefs / "w-same.json").read_text())["instructions"] == [str(briefs / "w-same.md")]
    base = _git(ctx["repo"], "rev-parse", "HEAD").strip()
    assert json.loads((briefs / "w-same.meta.json").read_text())["base"] == base
    assert (tmp / "agent-worktrees/w-same").is_dir()
    assert _git(ctx["repo"], "rev-parse", "--verify", "agents/w-same").strip() == base
    assert len([line for line in ctx["log"].read_text().splitlines() if line.startswith("run ")]) == 1
    # The next ordinary starts: the name stays refused, and another name starts.
    again = _workers(ctx, "start", "--repo", str(ctx["repo"]), "--tasks", str(tmp / "tasks-0.txt"))
    assert (again.returncode, again.stderr) == (2, refusal)
    ctx["tasks"].write_text("other\tAnother\n")
    other = _workers(ctx, "start", "--repo", str(ctx["repo"]), "--tasks", str(ctx["tasks"]))
    assert other.returncode == 0, other.stdout + other.stderr
    assert (tmp / "agent-worktrees/w-other").is_dir()


# git as start runs it, holding a start given HOLD_READY at the resolution of its base (after its "already
# started" check) until HOLD_GO exists: another start runs whole in between.
HOLD_AT_BASE = """#!/bin/sh
case "$*" in *"^{{commit}}"*)
  if [ -n "$HOLD_READY" ]; then
    : > "$HOLD_READY"
    n=0
    while [ ! -e "$HOLD_GO" ] && [ "$n" -lt 3000 ]; do sleep 0.01; n=$((n + 1)); done
  fi;;
esac
exec {git} "$@"
"""


def test_a_start_that_loses_a_later_name_of_its_batch_frees_the_names_it_claimed(workers_repo):
    ctx = workers_repo
    tmp = ctx["tmp"]
    shim = tmp / "hold"
    shim.mkdir()
    (shim / "git").write_text(HOLD_AT_BASE.format(git=shutil.which("git")))
    (shim / "git").chmod(0o755)
    ctx["env"]["PATH"] = f"{shim}:{ctx['env']['PATH']}"
    ready, go = tmp / "held", tmp / "go"
    late_tasks, first_tasks = tmp / "late.txt", tmp / "first.txt"
    late_tasks.write_text("x\tX\nsame\tLate\n")
    first_tasks.write_text("same\tFirst\n")
    late = subprocess.Popen([sys.executable, "-c", DISK_HARNESS, str(REPO / "images/devkit/bin/mfr-agent-workers"),
                             "start", "--repo", str(ctx["repo"]), "--tasks", str(late_tasks)],
                            env={**ctx["env"], "HOLD_READY": str(ready), "HOLD_GO": str(go)}, cwd=tmp,
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        deadline = time.monotonic() + 30
        while not ready.exists():  # the late start passed its check for both names
            assert time.monotonic() < deadline and late.poll() is None
            time.sleep(0.02)
        first = _workers(ctx, "start", "--repo", str(ctx["repo"]), "--tasks", str(first_tasks))
        assert first.returncode == 0, first.stdout + first.stderr
        go.touch()
        _, err = late.communicate(timeout=60)
    finally:
        if late.poll() is None:
            late.kill()
            late.communicate()
    assert (late.returncode, err) == (
        2, "mfr-agent-workers: worker w-same was already started here; use another --prefix or id\n")
    # The late start removed what it had claimed for w-x and nothing of w-same.
    briefs = tmp / "agent-worktrees/.briefs"
    assert sorted(p.name for p in briefs.iterdir() if p.name != "queue") == ["w-same.json", "w-same.md",
                                                                             "w-same.meta.json"]
    assert (briefs / "w-same.md").read_text() == "TASK BRIEF\n\nFirst\n"
    assert not (tmp / "agent-worktrees/w-x").exists() and "agents/w-x" not in _git(ctx["repo"], "branch", "--list")
    assert [line.split(" --cwd")[0] for line in ctx["log"].read_text().splitlines() if line.startswith("run ")] == [
        "run --bg --name w-same"]
    # The next ordinary start: the freed name starts.
    late_tasks.write_text("x\tX\n")
    again = _workers(ctx, "start", "--repo", str(ctx["repo"]), "--tasks", str(late_tasks))
    assert again.returncode == 0, again.stdout + again.stderr
    assert (tmp / "agent-worktrees/w-x").is_dir()


def test_a_failed_warm_up_starts_no_worker(workers_repo):
    ctx = workers_repo
    ctx["env"]["WARM_RC"] = "1"
    done = _workers(ctx, "start", "--repo", str(ctx["repo"]), "--tasks", str(ctx["tasks"]))
    assert done.returncode == 2
    assert done.stderr == "mfr-agent-workers: the warm-up turn failed (rc 1); no worker was started\n"
    assert [c for c in ctx["log"].read_text().splitlines() if c.startswith("run ")] == []


# git whose worktree step fails after it created the branch, as git does when the checkout fails.
FAILING_WORKTREE_ADD = """#!/bin/sh
if [ -n "$WT_FAIL" ] && [ "$3" = worktree ] && [ "$4" = add ]; then
  "$REAL_GIT" -C "$2" branch "$7" "$9"
  exit 128
fi
exec "$REAL_GIT" "$@"
"""


def test_a_failed_start_leaves_nothing_that_refuses_the_same_start_again(workers_repo):
    ctx = workers_repo
    briefs = ctx["tmp"] / "agent-worktrees/.briefs"
    start = ("start", "--repo", str(ctx["repo"]), "--tasks", str(ctx["tasks"]))
    ctx["env"]["WARM_RC"] = "1"
    warm = _workers(ctx, *start)
    assert (warm.returncode, warm.stderr) == (
        2, "mfr-agent-workers: the warm-up turn failed (rc 1); no worker was started\n")
    assert sorted(p.name for p in briefs.iterdir() if p.name.startswith("w-")) == []
    del ctx["env"]["WARM_RC"]
    retried = _workers(ctx, *start)
    assert retried.returncode == 0, retried.stdout + retried.stderr
    # A worktree step that fails: the branch git made goes with the briefs; a branch that was there before stays.
    shim = ctx["tmp"] / "git"
    shim.write_text(FAILING_WORKTREE_ADD)
    shim.chmod(0o755)
    ctx["env"].update(WT_FAIL="1", REAL_GIT=shutil.which("git"))
    held = _git(ctx["repo"], "commit-tree", "-m", "held", _git(ctx["repo"], "rev-parse", "HEAD^{tree}"))
    _git(ctx["repo"], "branch", "agents/w-held", held)
    ctx["tasks"].write_text("late\tLater\nheld\tHeld\n")
    failed = _workers(ctx, *start)
    assert failed.returncode == 1
    assert [line for line in failed.stdout.splitlines() if line.startswith("worker=")] == [
        "worker=w-late start=failed step=worktree rc=128", "worker=w-held start=failed step=worktree rc=128"]
    assert sorted(p.name for p in briefs.iterdir() if p.name.startswith(("w-late", "w-held"))) == []
    assert _git(ctx["repo"], "branch", "--list", "agents/w-late") == ""
    assert _git(ctx["repo"], "rev-parse", "agents/w-held") == held
    # The cause gone (and the old branch moved aside by a person), the same start starts both.
    del ctx["env"]["WT_FAIL"]
    _git(ctx["repo"], "branch", "-m", "agents/w-held", "kept/w-held")
    again = _workers(ctx, *start)
    assert again.returncode == 0, again.stdout + again.stderr
    assert (ctx["tmp"] / "agent-worktrees/w-late").is_dir() and (ctx["tmp"] / "agent-worktrees/w-held").is_dir()


def test_a_task_can_name_a_brief_file_with_several_lines(workers_repo):
    ctx = workers_repo
    (ctx["tmp"] / "fix.md").write_text("TITLE: one\n\nPROBLEM: two\nlines\n")
    ctx["tasks"].write_text("fix\t@fix.md\n")
    done = _workers(ctx, "start", "--repo", str(ctx["repo"]), "--tasks", str(ctx["tasks"]))
    assert done.returncode == 0, done.stdout + done.stderr
    assert (ctx["tmp"] / "agent-worktrees/.briefs/w-fix.md").read_text() == (
        "TASK BRIEF\n\nTITLE: one\n\nPROBLEM: two\nlines\n")
    # The next ordinary operation: collect needs only the ids, so it still works after the
    # brief's source file is gone.
    (ctx["tmp"] / "fix.md").unlink()
    collected = _workers(ctx, "collect", "--tasks", str(ctx["tasks"]), "--logs", str(ctx["tmp"] / "logs"))
    assert collected.returncode == 0, collected.stdout + collected.stderr
    assert collected.stdout.splitlines()[-1] == "workers=1 failures=0 stale-decisions=0 advisor=absent"
    # A brief that cannot be written starts nothing: no worktree, no branch, no worker.
    ctx["log"].unlink()
    (ctx["tmp"] / "fix.md").write_text("TITLE: again\n")
    ctx["tasks"].write_text("late\t@fix.md\n")
    blocked = ctx["tmp"] / "agent-worktrees/.briefs/w-late.json"  # the config cannot be written
    blocked.mkdir()
    refused = _workers(ctx, "start", "--repo", str(ctx["repo"]), "--tasks", str(ctx["tasks"]))
    assert refused.returncode == 2
    assert refused.stderr == "mfr-agent-workers: a worker brief could not be written; no worker was started\n"
    assert not ctx["log"].exists() and "agents/w-late" not in _git(ctx["repo"], "branch", "--list")
    blocked.rmdir()
    # The refusal left no brief behind, so the same name starts once the cause is gone.
    assert not (ctx["tmp"] / "agent-worktrees/.briefs/w-late.md").exists()
    retried = _workers(ctx, "start", "--repo", str(ctx["repo"]), "--tasks", str(ctx["tasks"]))
    assert retried.returncode == 0, retried.stdout + retried.stderr
    for missing in ("gone\t@nope.md\n", "empty\t@empty.md\n"):
        (ctx["tmp"] / "empty.md").write_text("\n")
        ctx["tasks"].write_text(missing)
        ctx["log"].unlink(missing_ok=True)
        refused = _workers(ctx, "start", "--repo", str(ctx["repo"]), "--tasks", str(ctx["tasks"]))
        assert refused.returncode == 2 and refused.stderr.startswith("mfr-agent-workers: tasks line 1 names ")
        assert not ctx["log"].exists()


@pytest.mark.parametrize("tasks", ["one Write it\n", "One\tx\n", "a\tx\na\ty\n", "# nothing\n"])
def test_workers_refuse_a_malformed_tasks_file_before_any_start(workers_repo, tasks):
    ctx = workers_repo
    ctx["tasks"].write_text(tasks)
    done = _workers(ctx, "start", "--repo", str(ctx["repo"]), "--tasks", str(ctx["tasks"]))
    assert done.returncode == 2 and done.stderr.startswith("mfr-agent-workers: ")
    assert not ctx["log"].exists()


def test_start_refuses_two_lines_with_the_same_brief_unless_allowed(workers_repo):
    ctx = workers_repo
    (ctx["tmp"] / "same.md").write_text("Fix the quick action\n")
    # The same brief inline and through a file: compared after the file is read.
    ctx["tasks"].write_text("a\tFix the quick action\nb\tOther\nc\t@same.md\n")
    hc = ctx["tmp"] / "hc-fixed"  # the controller drops HC_* before it calls hc: log to a fixed path
    hc.write_text(f'#!/bin/sh\nprintf "%s\\n" "$*" >> {ctx["log"]}\n')
    hc.chmod(0o755)
    controller = {"MFR_WORKERS_HC_SOCKET": "/run/mfr-hc/hc.sock", "MFR_HC_BIN": str(hc)}
    for env in ({}, controller):  # in mfr-agents, then from the controller (before any handoff file)
        refused = _workers({**ctx, "env": {**ctx["env"], **env}}, "start", "--repo", str(ctx["repo"]),
                           "--tasks", str(ctx["tasks"]))
        assert refused.returncode == 2
        assert refused.stderr == ("mfr-agent-workers: workers a and c have the same brief; no worker was started "
                                  "(--allow-duplicate starts both)\n")
        assert not ctx["log"].exists() and not (ctx["tmp"] / "agent-worktrees/.briefs/w-a.md").exists()
    allowed = _workers(ctx, "start", "--repo", str(ctx["repo"]), "--tasks", str(ctx["tasks"]), "--allow-duplicate")
    assert allowed.returncode == 0, allowed.stdout + allowed.stderr
    assert [c.split(" --cwd")[0] for c in ctx["log"].read_text().splitlines() if c.startswith("run ")] == [
        "run --bg --name w-a", "run --bg --name w-b", "run --bg --name w-c"]


def test_start_forwards_the_pacing_flags_from_the_controller(workers_repo):
    ctx = workers_repo
    ctx["env"]["MFR_WORKERS_HC_SOCKET"] = "/run/mfr-hc/hc.sock"
    # The controller drops every HC_* variable before it calls hc, so this hc logs to a fixed path.
    hc = ctx["tmp"] / "hc-fixed"
    hc.write_text(f'#!/bin/sh\nprintf "%s\\n" "$*" >> {ctx["log"]}\n')
    hc.chmod(0o755)
    ctx["env"]["MFR_HC_BIN"] = str(hc)
    done = _workers(ctx, "start", "--repo", "/work/repo", "--tasks", str(ctx["tasks"]), "--max-parallel", "2",
                    "--stagger", "5", "--allow-duplicate")
    assert done.returncode == 0, done.stdout + done.stderr
    forwarded = [c for c in ctx["log"].read_text().splitlines() if c.startswith("run --name mfr-start-")]
    assert len(forwarded) == 1 and forwarded[0].endswith(" --max-parallel 2 --stagger 5 --allow-duplicate")
    for flag, value in (("--max-parallel", "0"), ("--stagger", "601")):
        ctx["log"].unlink(missing_ok=True)
        refused = _workers(ctx, "start", "--repo", "/work/repo", "--tasks", str(ctx["tasks"]), flag, value)
        assert refused.returncode == 2 and not ctx["log"].exists()


def test_the_pacing_comes_from_the_flags_then_the_environment(workers_repo):
    ctx = workers_repo
    ctx["tasks"].write_text("one\tx\n")
    ctx["env"]["MFR_AGENTS_MAX_PARALLEL"] = "7"
    ctx["env"]["MFR_LEDGER_DIR"] = str(ctx["tmp"] / "ledger")
    done = _workers(ctx, "start", "--repo", str(ctx["repo"]), "--tasks", str(ctx["tasks"]), "--stagger", "0")
    assert done.returncode == 0, done.stdout + done.stderr
    assert "pacing max-parallel=7 stagger=0" in done.stdout.splitlines()
    call = ctx["log"].read_text().splitlines()[-1]
    assert " --max-parallel 7 --stagger 0 --ledgers " + str(ctx["tmp"] / "ledger") + " -- " in call
    ctx["log"].unlink()
    ctx["tasks"].write_text("two\tx\n")
    assert _workers(ctx, "start", "--repo", str(ctx["repo"]), "--tasks", str(ctx["tasks"]),
                    "--max-parallel", "2").returncode == 0
    assert " --max-parallel 2 --stagger 20 " in ctx["log"].read_text().splitlines()[-1]
    for flag, value, message in (
            ("--max-parallel", "0", "--max-parallel (or MFR_AGENTS_MAX_PARALLEL) must be a whole number from 1 to 64"),
            ("--max-parallel", "65", "--max-parallel (or MFR_AGENTS_MAX_PARALLEL) must be a whole number from 1 to 64"),
            ("--stagger", "601", "--stagger must be a whole number of seconds from 0 to 600"),
            ("--stagger", "-1", "--stagger must be a whole number of seconds from 0 to 600")):
        ctx["log"].unlink(missing_ok=True)
        ctx["tasks"].write_text("three\tx\n")
        refused = _workers(ctx, "start", "--repo", str(ctx["repo"]), "--tasks", str(ctx["tasks"]), f"{flag}={value}")
        assert (refused.returncode, refused.stderr) == (2, f"mfr-agent-workers: {message}\n")
        assert not ctx["log"].exists() and not (ctx["tmp"] / "agent-worktrees/.briefs/w-three.md").exists()


def test_start_links_the_pinned_task_runner_into_each_worktree(workers_repo):
    ctx = workers_repo
    repo = ctx["repo"]
    (repo / "scripts/tools").mkdir(parents=True)
    (repo / "scripts/tools/task-pin.txt").write_text("binary-sha256: " + "0" * 64 + "\n")
    (repo / ".gitignore").write_text(".tools/\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "pin")
    runner = repo / ".tools/bin/task"  # the clone's own pinned runner, ignored by git
    runner.parent.mkdir(parents=True)
    runner.write_text("#!/bin/sh\n")
    runner.chmod(0o755)
    done = _workers(ctx, "start", "--repo", str(repo), "--tasks", str(ctx["tasks"]))
    assert done.returncode == 0, done.stdout + done.stderr
    assert "task-runner=linked" in done.stdout.splitlines()
    for name in ("w-one", "w-bad"):
        tree = ctx["tmp"] / "agent-worktrees" / name
        linked = tree / ".tools/bin/task"
        assert linked.is_symlink() and linked.resolve() == runner.resolve()
        # A real ignored directory, so nothing shows for a worker to commit.
        assert not (tree / ".tools").is_symlink() and _git(tree, "status", "--porcelain") == ""


@pytest.fixture
def start_queue(tmp_path):
    """The start queue with a fake clock: sleep advances it, and a hook runs on each sleep."""
    module = _load_workers()
    state = {"now": 1_000_000.0, "slept": [], "said": [], "hooks": []}

    def sleep(seconds):
        state["slept"].append(seconds)
        state["now"] += seconds
        for hook in list(state["hooks"]):
            hook(state)
        if len(state["slept"]) > 500:
            raise AssertionError("the queue never started")

    def make(ticket="00000000000000000002-0000", slots=2, stagger_s=0):
        return module.StartQueue(tmp_path / "queue", ticket, slots, stagger_s, tmp_path / "ledger",
                                 clock=lambda: state["now"], sleep=sleep, jitter=lambda lo, hi: (lo + hi) / 2,
                                 say=state["said"].append)

    (tmp_path / "ledger").mkdir()
    return module, make, state, tmp_path


def test_the_start_queue_starts_the_oldest_live_ticket_first(start_queue):
    module, make, state, tmp = start_queue
    queue = tmp / "queue"
    # A dead earlier ticket (its supervisor died, its lock with it) is removed, never waited for.
    queue.mkdir()
    (queue / "wait-00000000000000000001-0000").write_text("")
    slot = make().wait()
    assert state["slept"] == [] and not list(queue.glob("wait-*"))
    os.close(slot)
    # A live earlier ticket goes first: this one waits until it is gone.
    earlier = _locked(queue / "wait-00000000000000000001-0001")

    def leave(s):
        if len(s["slept"]) == 3:
            os.unlink(queue / "wait-00000000000000000001-0001")
            os.close(earlier)

    state["hooks"].append(leave)
    slot = make().wait()
    assert len(state["slept"]) == 3 and state["said"] == [module.QUEUED_LINE.format(slots=2)]
    assert not (queue / "wait-00000000000000000002-0000").exists()
    os.close(slot)


def test_the_start_queue_runs_at_most_max_parallel_and_holds_the_slot(start_queue):
    _, make, state, tmp = start_queue
    queue = tmp / "queue"
    running = [_locked(queue / "slot-0"), _locked(queue / "slot-1")]

    def end_one(s):
        if len(s["slept"]) == 4 and running:
            os.close(running.pop())  # a worker ends; the kernel frees its slot

    state["hooks"].append(end_one)
    slot = make(slots=2).wait()
    assert len(state["slept"]) == 4 and state["said"] == [
        "mfr-agent-workers: queued; waiting for a start slot (max-parallel 2)"]
    # The slot stays locked while the worker runs: a third start waits.
    third = make(ticket="00000000000000000003-0000", slots=2)
    state["hooks"] = [lambda s: (_ for _ in ()).throw(TimeoutError) if len(s["slept"]) > 6 else None]
    with pytest.raises(TimeoutError):
        third.wait()
    assert not (queue / "wait-00000000000000000003-0000").exists()  # an ended waiter leaves no ticket
    os.close(slot)
    os.close(running[0])


def test_the_start_queue_staggers_two_starts(start_queue):
    _, make, state, tmp = start_queue
    queue = tmp / "queue"
    queue.mkdir()
    (queue / "last-start").write_text(f"{state['now'] - 5:.3f}\n")
    os.close(make(stagger_s=20).wait())
    assert sum(state["slept"]) == pytest.approx(15)
    assert float((queue / "last-start").read_text()) == pytest.approx(state["now"])
    # A last start dated in the future (a bad clock, a worker's write) does not hold the queue.
    state["slept"].clear()
    (queue / "last-start").write_text(f"{state['now'] + 3600:.3f}\n")
    os.close(make(ticket="00000000000000000003-0000", stagger_s=20).wait())
    assert state["slept"] == []


def test_the_start_queue_holds_after_a_model_retry_then_jitters(start_queue):
    module, make, state, tmp = start_queue
    ledger = tmp / "ledger/w-a.jsonl"
    now_ms = int(state["now"] * 1000)
    ledger.write_text(json.dumps({"v": 1, "k": "step", "t": now_ms - 10_000, "retry": 2}) + "\n")
    slot = make().wait()
    # Held until the retry is over 60 s old (52 s more, in 2 s polls), then the jitter (0 to 10 s; 5 here).
    assert state["said"] == [module.HELD_LINE]
    assert sum(state["slept"][:-1]) == pytest.approx(52) and state["slept"][-1] == 5
    os.close(slot)
    # No hold: a retry of 0, an old one, one dated in the future, another record kind, garbage.
    state["said"].clear()
    state["slept"].clear()
    now_ms = int(state["now"] * 1000)
    lines = [{"k": "step", "t": now_ms - 1000, "retry": 0}, {"k": "step", "t": now_ms - 61_000, "retry": 3},
             {"k": "step", "t": now_ms + 3_600_000, "retry": 1}, {"k": "end", "t": now_ms, "retry": 4}]
    ledger.write_text("".join(json.dumps(line) + "\n" for line in lines) + "{not json step\n")
    os.mkfifo(tmp / "ledger/fifo.jsonl")  # a worker-made FIFO must not block the reader
    os.close(make(ticket="00000000000000000003-0000").wait())
    assert state["said"] == [] and state["slept"] == []
    assert module.recent_retry(tmp / "missing", state["now"]) is False


def test_every_waiter_held_by_a_retry_draws_its_own_jitter(start_queue):
    module, make, state, tmp = start_queue
    queue = tmp / "queue"
    earlier = _locked(queue / "wait-00000000000000000001-0000")  # a waiter ahead of this one, still live
    now_ms = int(state["now"] * 1000)
    (tmp / "ledger/w-a.jsonl").write_text(json.dumps({"k": "step", "t": now_ms - 59_000, "retry": 1}) + "\n")
    draws = []

    def jitter(lo, hi):
        draws.append((lo, hi))
        return 3

    def leave(s):
        if len(s["slept"]) == 4:
            os.unlink(queue / "wait-00000000000000000001-0000")
            os.close(earlier)

    state["hooks"].append(leave)
    waiter = make()
    waiter.jitter = jitter
    os.close(waiter.wait())
    # Held although another was ahead of it, then its own 0 to 10 s draw, then its turn.
    assert state["said"][0] == module.HELD_LINE and draws == [(0, 10)] and 3 in state["slept"]


def test_a_queued_supervisor_ends_on_a_signal_without_starting_the_worker(tmp_path):
    queue = tmp_path / "queue"
    held = [_locked(queue / "slot-0")]
    ran = tmp_path / "ran"
    proc = subprocess.Popen([sys.executable, str(REPO / "images/devkit/bin/mfr-agent-workers"), "supervise",
                             "--limit", "60", "--queue", str(queue), "--ticket", "00000000000000000001-0000",
                             "--max-parallel", "1", "--stagger", "0", "--ledgers", str(tmp_path), "--",
                             "sh", "-c", f": > {ran}"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True)
    import select
    ready, _, _ = select.select([proc.stderr], [], [], 20)  # the queued line: it is waiting, with handlers set
    assert ready, "the supervisor never reported that it is queued"
    assert proc.stderr.readline() == "mfr-agent-workers: queued; waiting for a start slot (max-parallel 1)\n"
    proc.send_signal(signal.SIGTERM)
    _, err = proc.communicate(timeout=20)
    assert proc.returncode == 143 and not ran.exists() and err == ""
    assert not list(queue.glob("wait-*"))
    # The next ordinary start: once the slot is free, the worker runs and its exit passes through.
    os.close(held.pop())
    done = subprocess.run([sys.executable, str(REPO / "images/devkit/bin/mfr-agent-workers"), "supervise",
                           "--limit", "60", "--queue", str(queue), "--ticket", "00000000000000000002-0000",
                           "--max-parallel", "1", "--stagger", "0", "--ledgers", str(tmp_path), "--",
                           "sh", "-c", f": > {ran}; exit 3"], capture_output=True, text=True, timeout=30,
                          stdin=subprocess.DEVNULL, check=False)
    assert done.returncode == 3 and ran.exists()


def test_collect_lists_workers_whose_branches_change_the_same_file(workers_repo, tmp_path):
    ctx = workers_repo
    ctx["tasks"].write_text("a\tone\nb\ttwo\nc\tthree\n")
    assert _workers(ctx, "start", "--repo", str(ctx["repo"]), "--tasks", str(ctx["tasks"])).returncode == 0
    for name, files in (("w-a", ("src/x.py", "tests/test_x.py")), ("w-b", ("src/x.py", "tests/test_x.py")),
                        ("w-c", ("docs/y.md",))):
        tree = ctx["tmp"] / "agent-worktrees" / name
        for path in files:
            (tree / path).parent.mkdir(parents=True, exist_ok=True)
            (tree / path).write_text(name)
        _git(tree, "add", ".")
        _git(tree, "-c", "user.name=w", "-c", "user.email=w@example.invalid", "commit", "-q", "-m", name)
    expected = ["overlap=w-a,w-b files=2", "overlaps=1 compared=3",
                "workers=3 failures=0 stale-decisions=0 advisor=absent"]
    here = _workers(ctx, "collect", "--tasks", str(ctx["tasks"]), "--logs", str(tmp_path / "logs"),
                    "--repo", str(ctx["repo"]))

    def listed(out):  # the disk report (its own test) sits between the overlaps and the summary
        return [line for line in out.splitlines() if not line.startswith(("disk", "hint:"))]

    assert listed(here.stdout)[-3:] == expected, here.stdout + here.stderr
    # From the controller: through the review clone, never git in the workers' repository.
    ctx["env"]["MFR_WORKERS_HC_SOCKET"] = "/run/mfr-hc/hc.sock"
    controller = _workers(ctx, "collect", "--tasks", str(ctx["tasks"]), "--logs", str(tmp_path / "logs"),
                          "--repo", str(ctx["repo"]))
    assert listed(controller.stdout)[-3:] == expected, controller.stdout + controller.stderr
    clone = ctx["tmp"] / "home/review/repo"
    assert "refs/remotes/worker/agents/w-a" in _git(clone, "for-each-ref", "--format=%(refname)")
    # A worker whose base is not recorded is left out of the comparison, and the count says so.
    meta = ctx["tmp"] / "agent-worktrees/.briefs/w-b.meta.json"
    meta.write_text(json.dumps({**json.loads(meta.read_text()), "base": None}))
    ctx["env"].pop("MFR_WORKERS_HC_SOCKET")
    partial = _workers(ctx, "collect", "--tasks", str(ctx["tasks"]), "--logs", str(tmp_path / "logs"),
                       "--worktrees", str(ctx["tmp"] / "agent-worktrees"))
    assert listed(partial.stdout)[-2] == "overlaps=0 compared=2", partial.stdout + partial.stderr
    # Without --repo or --worktrees nothing is listed, and the summary stays last.
    bare = _workers(ctx, "collect", "--tasks", str(ctx["tasks"]), "--logs", str(tmp_path / "logs"))
    assert not [line for line in bare.stdout.splitlines() if line.startswith("overlap")]

DECISIONS = (b"# Standing decisions, newest last\n"
             b"- 2026-12-01 Client error messages stay byte-identical.\n"
             b"  check: added=raise HTTPException paths=src/**/*.py\n"
             b"- 2026-12-03 The operator console is not used:\n"
             b"  no fixes extend to it.\n")


def _decided(ctx, data: bytes):
    path = ctx["tmp"] / "standing-decisions.md"
    path.write_bytes(data)
    ctx["env"]["MFR_DECISIONS_FILE"] = str(path)
    return path


def test_start_records_the_decisions_hash_and_collect_flags_a_later_change(workers_repo):
    ctx = workers_repo
    ctx["tasks"].write_text("one\tWrite RESULT.txt\ntwo\tAnother\n")
    path = _decided(ctx, DECISIONS)
    sha = hashlib.sha256(DECISIONS).hexdigest()
    done = _workers(ctx, "start", "--repo", str(ctx["repo"]), "--tasks", str(ctx["tasks"]))
    assert done.returncode == 0, done.stdout + done.stderr
    assert done.stdout.splitlines()[0] == f"standing-decisions=sha256:{sha} decisions=2"
    briefs = ctx["tmp"] / "agent-worktrees/.briefs"
    assert (briefs / "w-one.md").read_text() == f"STANDING DECISIONS sha256:{sha}\n\nTASK BRIEF\n\nWrite RESULT.txt\n"
    meta = json.loads((briefs / "w-one.meta.json").read_text())
    assert set(meta) == {"decisions_sha256", "decisions_bytes", "started", "base"}
    assert (meta["decisions_sha256"], meta["decisions_bytes"]) == (sha, len(DECISIONS))
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", meta["started"])
    head = _git(ctx["repo"], "rev-parse", "HEAD").strip()
    assert meta["base"] == head == _git(ctx["tmp"] / "agent-worktrees/w-one", "rev-parse", "HEAD").strip()
    # The meta record stays outside every worktree, like the brief.
    assert _git(ctx["tmp"] / "agent-worktrees/w-one", "status", "--porcelain") == ""

    def collect(*extra):
        return _workers(ctx, "collect", "--tasks", str(ctx["tasks"]), "--logs", str(ctx["tmp"] / "logs"), *extra)

    current = collect("--repo", str(ctx["repo"]), "--strict-decisions")
    assert current.returncode == 0, current.stdout + current.stderr
    # Neither worker committed anything, so no two changed the same file.
    assert "overlaps=0 compared=2" in current.stdout.splitlines()
    assert [line.rsplit(" ", 1)[1] for line in current.stdout.splitlines() if line.startswith("worker=")] == [
        "decisions=current"] * 2
    assert current.stdout.splitlines()[-1] == "workers=2 failures=0 stale-decisions=0 advisor=absent"
    # The maintainer adds a decision (in place): work done before it was not under it.
    with path.open("ab") as handle:
        handle.write(b"- 2026-12-04 Colab is retired.\n")
    changed = collect("--worktrees", str(ctx["tmp"] / "agent-worktrees"))
    assert changed.returncode == 0  # stale is reported, not a failure, unless asked
    assert "worker=w-one ended=True reason=exit exit_code=0 ok=yes log=" in changed.stdout
    assert changed.stdout.splitlines()[0].endswith(" decisions=stale")
    assert changed.stdout.splitlines()[-1] == "workers=2 failures=0 stale-decisions=2 advisor=absent"
    assert collect("--repo", str(ctx["repo"]), "--strict-decisions").returncode == 1
    # The file was removed: the workers started under decisions that no longer stand.
    changed_bytes = path.read_bytes()
    path.unlink()
    removed = collect("--repo", str(ctx["repo"]), "--strict-decisions")
    assert removed.returncode == 1 and removed.stdout.splitlines()[-1].endswith("stale-decisions=2 advisor=absent")
    path.write_bytes(changed_bytes)
    # Without --repo or --worktrees collect cannot see what the workers started under.
    assert collect().stdout.splitlines()[-1] == "workers=2 failures=0 stale-decisions=2 advisor=absent"
    # A worker can write its own meta record; one that claims the new hash in any other
    # shape, or a missing record, never reads as current. A well-formed claim does: the
    # record is worker-writable, so the flag is a report, never a gate.
    new = hashlib.sha256(changed_bytes).hexdigest()
    (briefs / "w-one.meta.json").write_text(json.dumps({"decisions_sha256": new.upper()}))
    (briefs / "w-two.meta.json").unlink()
    forged = collect("--repo", str(ctx["repo"]))
    assert forged.stdout.splitlines()[-1] == "workers=2 failures=0 stale-decisions=2 advisor=absent"
    (briefs / "w-two.meta.json").write_text(json.dumps({"decisions_sha256": new}))
    assert collect("--repo", str(ctx["repo"])).stdout.splitlines()[-1] == "workers=2 failures=0 stale-decisions=1 advisor=absent"


def test_without_a_decisions_file_start_says_absent_and_writes_the_brief_as_before(workers_repo):
    ctx = workers_repo
    ctx["env"]["MFR_DECISIONS_FILE"] = str(ctx["tmp"] / "no-such-file.md")
    done = _workers(ctx, "start", "--repo", str(ctx["repo"]), "--tasks", str(ctx["tasks"]))
    assert done.returncode == 0, done.stdout + done.stderr
    assert done.stdout.splitlines()[0] == "standing-decisions=absent"
    briefs = ctx["tmp"] / "agent-worktrees/.briefs"
    assert (briefs / "w-one.md").read_text() == "TASK BRIEF\n\nWrite RESULT.txt\n"
    meta = json.loads((briefs / "w-one.meta.json").read_text())
    assert (meta["decisions_sha256"], meta["decisions_bytes"]) == (None, None)
    collected = _workers(ctx, "collect", "--tasks", str(ctx["tasks"]), "--logs", str(ctx["tmp"] / "logs"),
                         "--repo", str(ctx["repo"]), "--strict-decisions")
    assert collected.returncode == 1  # w-bad exited 3; nothing is stale
    assert collected.stdout.splitlines()[0].endswith(" decisions=absent")
    assert collected.stdout.splitlines()[-1] == "workers=2 failures=1 stale-decisions=0 advisor=absent"
    # A decisions file that appears later makes both workers stale.
    _decided(ctx, DECISIONS)
    later = _workers(ctx, "collect", "--tasks", str(ctx["tasks"]), "--logs", str(ctx["tmp"] / "logs"),
                     "--repo", str(ctx["repo"]))
    assert later.stdout.splitlines()[-1] == "workers=2 failures=1 stale-decisions=2 advisor=absent"


def test_malformed_decision_lines_are_reported_by_number_and_ignored(workers_repo):
    ctx = workers_repo
    data = (b"- 2026-12-01 kept\n"
            b"-2026-12-02 no space\n"
            b"  check: added=x\n"
            b"- 2026-13-01 not a date\n"
            b"- 2026-12-02 kept too\n"
            b"  check: added=( paths=*.py\n"
            b"- 2026-12-03 third\n"
            b"  check: added=a\n"
            b"  check: added=b\n"
            b"- 2026-12-04 fourth\n"
            b"  check: paths=*.py\n"
            b"  check:added=x\n"
            b"free text with a secret word\n")
    _decided(ctx, data)
    done = _workers(ctx, "start", "--repo", str(ctx["repo"]), "--tasks", str(ctx["tasks"]))
    assert done.returncode == 0, done.stdout + done.stderr
    bullet = "not a decision bullet '- YYYY-MM-DD <text>' or a line under one"
    shape = "a check line that is not 'check: added=<regex> [paths=<glob>]'"
    assert done.stdout.splitlines()[:9] == [
        f"standing-decisions: line 2 ignored: {bullet}",
        "standing-decisions: line 3 ignored: a check line with no decision above it",
        f"standing-decisions: line 4 ignored: {bullet}",
        "standing-decisions: line 6 ignored: a check regex that does not compile",
        "standing-decisions: line 9 ignored: a second check line for one decision",
        f"standing-decisions: line 11 ignored: {shape}",
        f"standing-decisions: line 12 ignored: {shape}",
        f"standing-decisions: line 13 ignored: {bullet}",
        f"standing-decisions=sha256:{hashlib.sha256(data).hexdigest()} decisions=4",
    ]
    # Line numbers only: the decision text never reaches the output.
    assert "secret" not in done.stdout + done.stderr


def _workers_with_a_replaced_file(ctx, *args):
    """Runs the script as if the decisions file had been saved by rename on the host: the
    bind mount still shows the old inode, whose link count is 0 (the Podman contract shows it)."""
    wrapper = ("import os, runpy, sys\n"
               "real = os.fstat\n"
               "def fstat(fd):\n"
               "    st = real(fd)\n"
               "    if os.readlink(f'/proc/self/fd/{fd}') == os.environ['MFR_DECISIONS_FILE']:\n"
               "        return os.stat_result(tuple(st)[:3] + (0,) + tuple(st)[4:10])\n"
               "    return st\n"
               "os.fstat = fstat\n"
               "sys.argv = sys.argv[1:]\n"
               "runpy.run_path(sys.argv[0], run_name='__main__')\n")
    return subprocess.run([sys.executable, "-c", wrapper, str(REPO / "images/devkit/bin/mfr-agent-workers"), *args],
                          capture_output=True, text=True, env=ctx["env"], cwd=ctx["tmp"], check=False,
                          stdin=subprocess.DEVNULL)


def test_a_decisions_file_saved_by_rename_on_the_host_is_never_read_as_current(workers_repo):
    ctx = workers_repo
    _decided(ctx, DECISIONS)
    start = ("start", "--repo", str(ctx["repo"]), "--tasks", str(ctx["tasks"]))
    refused = _workers_with_a_replaced_file(ctx, *start)
    assert refused.returncode == 2 and not ctx["log"].exists()
    assert refused.stderr == ("mfr-agent-workers: the standing-decisions file was replaced on the host after the "
                              "container started; restart the container; no worker was started\n")
    assert _workers(ctx, *start).returncode == 0
    collect = ("collect", "--tasks", str(ctx["tasks"]), "--logs", str(ctx["tmp"] / "logs"),
               "--repo", str(ctx["repo"]), "--worktrees", str(ctx["tmp"] / "agent-worktrees"))
    assert _workers(ctx, *collect).stdout.splitlines()[-1] == "workers=2 failures=1 stale-decisions=0 advisor=absent"
    replaced = _workers_with_a_replaced_file(ctx, *collect, "--strict-decisions")
    assert replaced.returncode == 1 and replaced.stdout.splitlines()[-1] == "workers=2 failures=1 stale-decisions=2 advisor=absent"
    assert replaced.stderr == ("mfr-agent-workers: the standing-decisions file was replaced on the host after the "
                               "container started; restart the container; its workers count as stale\n")


@pytest.mark.parametrize("data, message", [
    (b"- 2026-12-01 " + b"x" * 8192 + b"\n", "the standing-decisions file is over 8192 bytes"),
    (b"".join(b"- 2026-12-01 d%d\n" % i for i in range(41)), "the standing-decisions file holds more than 40 decisions"),
    (b"- 2026-12-01 \xff\n", "the standing-decisions file is unreadable or not UTF-8 text"),
    (None, "the standing-decisions file is unreadable or not UTF-8 text"),
])
def test_a_decisions_file_no_worker_could_be_held_to_starts_nothing(workers_repo, data, message):
    ctx = workers_repo
    if data is None:  # a directory where the file should be
        (ctx["tmp"] / "standing-decisions.md").mkdir()
        ctx["env"]["MFR_DECISIONS_FILE"] = str(ctx["tmp"] / "standing-decisions.md")
    else:
        _decided(ctx, data)
    done = _workers(ctx, "start", "--repo", str(ctx["repo"]), "--tasks", str(ctx["tasks"]))
    assert done.returncode == 2
    assert done.stderr == f"mfr-agent-workers: {message}; no worker was started\n"
    assert not ctx["log"].exists() and not (ctx["tmp"] / "agent-worktrees/.briefs/w-one.md").exists()
    # Exactly at the limits it starts.
    if data is None:
        (ctx["tmp"] / "standing-decisions.md").rmdir()
    _decided(ctx, b"".join(b"- 2026-12-01 d%d\n" % i for i in range(40)))
    assert _workers(ctx, "start", "--repo", str(ctx["repo"]), "--tasks", str(ctx["tasks"])).returncode == 0


def _limits(ctx):
    return [c.split(" supervise ")[1].split(" --queue ")[0] for c in ctx["log"].read_text().splitlines()
            if c.startswith("run --bg")]


def test_the_worker_time_limit_comes_from_the_flag_then_the_environment(workers_repo):
    ctx = workers_repo
    ctx["tasks"].write_text("one\tx\n")
    ctx["env"]["MFR_AGENT_TIME_LIMIT_S"] = "1200"
    assert _workers(ctx, "start", "--repo", str(ctx["repo"]), "--tasks", str(ctx["tasks"])).returncode == 0
    assert _limits(ctx) == ["--limit 1200"]
    ctx["log"].unlink()
    flagged = _workers(ctx, "start", "--repo", str(ctx["repo"]), "--tasks", str(ctx["tasks"]),
                       "--prefix", "x", "--time-limit", "90")
    assert flagged.returncode == 0, flagged.stdout + flagged.stderr
    assert _limits(ctx) == ["--limit 90"]


@pytest.mark.parametrize("flag, env", [("0", None), ("86401", None), ("ten", None), (None, "-5"), (None, "1.5")])
def test_workers_refuse_a_time_limit_outside_its_range_before_any_start(workers_repo, flag, env):
    ctx = workers_repo
    if env is not None:
        ctx["env"]["MFR_AGENT_TIME_LIMIT_S"] = env
    done = _workers(ctx, "start", "--repo", str(ctx["repo"]), "--tasks", str(ctx["tasks"]),
                    *(["--time-limit", flag] if flag is not None else []))
    assert done.returncode == 2
    assert done.stderr == ("mfr-agent-workers: the worker time limit (--time-limit or MFR_AGENT_TIME_LIMIT_S) "
                           "must be a whole number of seconds from 1 to 86400\n")
    assert not ctx["log"].exists() and not (ctx["tmp"] / "agent-worktrees/.briefs/w-one.md").exists()


def _supervise(tmp_path, script, *limit):
    worker = tmp_path / "worker.sh"
    worker.write_text("#!/bin/sh\n" + script)
    worker.chmod(0o755)
    return subprocess.Popen([sys.executable, str(REPO / "images/devkit/bin/mfr-agent-workers"), "supervise",
                             *limit, "--", str(worker)], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True)


@pytest.mark.parametrize("code", [0, 3])
def test_a_worker_that_ends_within_its_time_limit_keeps_its_exit_code(tmp_path, code):
    proc = _supervise(tmp_path, f"echo working\nexit {code}\n", "--limit", "30")
    out, err = proc.communicate(timeout=30)
    assert (proc.returncode, out, err) == (code, "working\n", "")


def test_a_worker_past_its_time_limit_gets_sigterm_and_the_supervisor_exits_124(tmp_path):
    began = time.monotonic()
    proc = _supervise(tmp_path, "exec sleep 60\n", "--limit", "1")
    _, err = proc.communicate(timeout=30)
    assert proc.returncode == 124 and time.monotonic() - began < 10  # SIGTERM ended it, not the grace
    assert err == "mfr-agent-workers: worker stopped at its time limit of 1 s (worker rc 143)\n"


def test_a_worker_that_ignores_sigterm_is_killed_with_what_it_started_after_the_grace(tmp_path):
    pids = tmp_path / "pids"
    # The worker and its background child ignore SIGTERM, as a hung job might.
    proc = _supervise(tmp_path, f"trap '' TERM\nsleep 300 &\necho $$ $! > {pids}\nsleep 300\n",
                      "--limit", "1", "--grace", "1")
    _, err = proc.communicate(timeout=30)
    assert proc.returncode == 124
    assert err.splitlines()[-1] == "mfr-agent-workers: worker stopped at its time limit of 1 s (worker rc 137)"
    worker, background = map(int, pids.read_text().split())
    assert _gone(worker) and _gone(background), "a process of the stopped worker survived the limit"


def test_a_signal_to_the_supervisor_reaches_the_worker_and_is_not_a_time_limit(tmp_path):
    ready = tmp_path / "ready"
    proc = _supervise(tmp_path, f"trap 'echo got-term; exit 143' TERM\n: > {ready}\nwhile :; do sleep 0.1; done\n",
                      "--limit", "60")
    for _ in range(100):
        if ready.exists():
            break
        time.sleep(0.05)
    proc.send_signal(signal.SIGTERM)  # what hc kill sends the terminal's program
    out, err = proc.communicate(timeout=30)
    assert (proc.returncode, out, err) == (143, "got-term\n", "")


def test_collect_reports_a_worker_stopped_at_its_time_limit_apart_from_a_failure(workers_repo):
    ctx = workers_repo
    hc = Path(ctx["env"]["MFR_HC_BIN"])
    hc.write_text(
        "#!/bin/sh\n"
        'case "$1:$2" in\n'
        '  wait:w-slow|wait:w-own) code=124;; wait:w-bad) code=3;; wait:w-full) code=125;; *) code=0;;\n'
        "esac\n"
        'case "$1" in\n'
        '  wait) printf \'{"ended":true,"reason":"exit","exit_code":%s}\\n\' "$code";;\n'
        '  read) echo "DONE $2"\n'
        '        [ "$2" = w-slow ] && echo "mfr-agent-workers: worker stopped at its time limit of 3300 s (worker rc 143)"\n'
        '        [ "$2" = w-full ] && echo "mfr-agent-workers: worker stopped: under 2 GiB free on its worktree\'s '
        'filesystem (worker rc 143)";;\n'
        "esac\n")
    ctx["tasks"].write_text("one\tx\nbad\tx\nslow\tx\nown\tx\nfull\tx\n")
    done = _workers(ctx, "collect", "--tasks", str(ctx["tasks"]), "--logs", str(ctx["tmp"] / "logs"))
    lines = done.stdout.splitlines()
    assert done.returncode == 1
    assert lines[0].startswith("worker=w-one ended=True reason=exit exit_code=0 ok=yes log=")
    assert lines[1].startswith("worker=w-bad ended=True reason=exit exit_code=3 ok=no log=")
    assert lines[2].startswith("worker=w-slow ended=True reason=exit exit_code=124 ok=no stopped=time-limit log=")
    # Exit 124 without the supervisor's line is the worker's own failure, not the limit.
    assert lines[3].startswith("worker=w-own ended=True reason=exit exit_code=124 ok=no log=")
    # Exit 125 with the supervisor's disk line: stopped at the disk floor, not a test failure.
    assert lines[4].startswith("worker=w-full ended=True reason=exit exit_code=125 ok=no stopped=disk log=")
    # Without --repo or --worktrees the disk line reports /work where it exists (a worker's container).
    assert lines[-1] == "workers=5 failures=4 stale-decisions=0 advisor=absent"


@pytest.mark.parametrize(("disk", "floor_env", "refused"), [
    ("19,100", None, "has 19.0 GiB free, below its floor of 20.0 GiB"),
    ("21,100", None, None),
    ("21,5000", None, None),                                      # no share of the size: 20 GiB is the floor
    ("29,100", "30", "has 29.0 GiB free, below its floor of 30.0 GiB"),   # the site raises the 20 GiB
    # (a pass above a raised floor is left out: 31 GiB also passes the default 20 GiB floor)
    ("3,100", "2", None),                                         # the site may lower it, to 2 GiB at least
    ("1,100", "2", "has 1.0 GiB free, below its floor of 2.0 GiB"),
    ("500,1000,99999", None, "has 99999 inodes free, below its floor of 100000"),
    ("500,1000,100000", None, None),
])
def test_start_refuses_below_the_free_space_floor_before_it_writes_anything(workers_repo, disk, floor_env, refused):
    ctx = workers_repo
    ctx["env"]["TEST_DISK_GIB"] = disk
    if floor_env:
        ctx["env"]["MFR_AGENT_MIN_FREE_GIB"] = floor_env
    done = _workers(ctx, "start", "--repo", str(ctx["repo"]), "--tasks", str(ctx["tasks"]))
    if refused is None:
        assert done.returncode == 0, done.stdout + done.stderr
        return
    assert done.returncode == 2
    # The worktrees' filesystem is checked first; the harness gives / the same answer.
    assert done.stderr == (f"mfr-agent-workers: the worktrees' filesystem {refused}; prune finished workers "
                           "(mfr-agent-workers prune) or free space; no worker was started\n")
    assert not (ctx["tmp"] / "agent-worktrees").exists() and not ctx["log"].exists()
    # The next ordinary operation: with the space back, the same batch starts.
    ctx["env"]["TEST_DISK_GIB"] = "1000,2000"
    again = _workers(ctx, "start", "--repo", str(ctx["repo"]), "--tasks", str(ctx["tasks"]))
    assert again.returncode == 0, again.stdout + again.stderr


def test_start_checks_the_containers_own_filesystem_too(workers_repo):
    ctx = workers_repo
    # Plenty under the worktrees, little at / (the overlay, where /tmp and caches land).
    ctx["env"]["TEST_DISK_ROOT_GIB"] = "5,100"
    done = _workers(ctx, "start", "--repo", str(ctx["repo"]), "--tasks", str(ctx["tasks"]))
    assert done.returncode == 2
    assert done.stderr == ("mfr-agent-workers: the container's filesystem (/) has 5.0 GiB free, below its floor of "
                           "20.0 GiB; prune finished workers (mfr-agent-workers prune) or free space; no worker "
                           "was started\n")
    assert not ctx["log"].exists()


@pytest.mark.parametrize("value", ["1", "0", "1048577", "lots"])
def test_start_refuses_a_free_space_floor_under_the_stop_floor_or_not_a_number(workers_repo, value):
    ctx = workers_repo
    ctx["env"]["MFR_AGENT_MIN_FREE_GIB"] = value
    done = _workers(ctx, "start", "--repo", str(ctx["repo"]), "--tasks", str(ctx["tasks"]))
    assert done.returncode == 2
    assert done.stderr == ("mfr-agent-workers: MFR_AGENT_MIN_FREE_GIB must be a whole number of GiB from 2 to "
                           "1048576; no worker was started\n")
    assert not ctx["log"].exists()


def test_collect_reports_the_worktrees_disk_use_and_hints_at_prune_past_its_soft_limit(workers_repo):
    ctx = workers_repo
    assert _workers(ctx, "start", "--repo", str(ctx["repo"]), "--tasks", str(ctx["tasks"])).returncode == 0
    collect = ("collect", "--tasks", str(ctx["tasks"]), "--logs", str(ctx["tmp"] / "logs"), "--repo", str(ctx["repo"]))
    ctx["env"]["TEST_DISK_GIB"] = "300,400"
    lines = _workers(ctx, *collect).stdout.splitlines()
    # The worker lines, the overlaps and the summary are as before; the disk line comes before the summary.
    assert lines[2:] == ["overlaps=0 compared=2", "disk_free_gib=300.0 disk_used_pct=25 worktrees=2 worktrees_gib=0.0",
                         "workers=2 failures=1 stale-decisions=0 advisor=absent"]
    hint = ("hint: under 20% free or over 50 worktrees; mfr-agent-workers prune removes finished workers whose "
            "work GitLab holds")
    ctx["env"]["TEST_DISK_GIB"] = "79,400"  # under 20% free
    assert _workers(ctx, *collect).stdout.splitlines()[3:5] == [
        "disk_free_gib=79.0 disk_used_pct=80 worktrees=2 worktrees_gib=0.0", hint]
    del ctx["env"]["TEST_DISK_GIB"]
    for n in range(49):  # 51 worktrees in all: past the soft limit of 50
        (ctx["tmp"] / "agent-worktrees" / f"w-extra-{n}").mkdir()
    lines = _workers(ctx, *collect).stdout.splitlines()
    assert lines[2:] == ["overlaps=0 compared=2", "disk_free_gib=1000.0 disk_used_pct=50 worktrees=51 worktrees_gib=0.0", hint,
                         "workers=2 failures=1 stale-decisions=0 advisor=absent"]


def test_a_worker_is_stopped_like_at_its_time_limit_when_its_filesystem_runs_out(tmp_path):
    script = tmp_path / "w.sh"
    script.write_text('trap "echo got-term; exit 143" TERM\nwhile :; do sleep 0.1; done\n')
    argv = [sys.executable, "-c", DISK_HARNESS, str(REPO / "images/devkit/bin/mfr-agent-workers"), "supervise",
            "--limit", "60", "--check-every", "0.2", "--", "sh", str(script)]
    env = {**os.environ, "TEST_DISK_GIB": "1,100"}  # under the 2 GiB floor
    done = subprocess.run(argv, capture_output=True, text=True, env=env, timeout=30, check=False,
                          stdin=subprocess.DEVNULL, cwd=tmp_path)
    assert (done.returncode, done.stdout) == (125, "got-term\n")
    assert done.stderr == ("mfr-agent-workers: worker stopped: under 2 GiB free on its worktree's filesystem "
                           "(worker rc 143)\n")
    # Above the floor the worker keeps its own exit code.
    ok = subprocess.run([*argv[:-2], "sh", "-c", "exit 3"], capture_output=True, text=True,
                        env={**env, "TEST_DISK_GIB": "3,100"}, timeout=30, check=False, stdin=subprocess.DEVNULL)
    assert ok.returncode == 3


def test_prune_removes_only_workers_whose_work_gitlab_holds_and_keeps_their_evidence(pruning):
    ctx = pruning
    briefs = ctx["briefs"]
    originals = {path: path.read_bytes() for path in (
        briefs / "w-done.md", briefs / "w-done.json", briefs / "w-done.meta.json",
        ctx["state"] / "ledger/w-done.jsonl", ctx["handoff"] / "done.md", ctx["notes"] / "w-done.md")}
    done = _prune(ctx)
    assert done.returncode == 0, done.stdout + done.stderr
    archive, idle = _archive(ctx, "w-done"), _archive(ctx, "w-idle")
    assert done.stdout.splitlines() == [
        "worker=w-ahead pruned=no reason=not-on-gitlab",
        "worker=w-dirty pruned=no reason=uncommitted-changes",
        f"worker=w-done pruned=yes proof=branch sessions=1 archive={archive}",
        # A worker that never committed has nothing GitLab could lack.
        f"worker=w-idle pruned=yes proof=base sessions=1 archive={idle}",
        "worker=w-young pruned=no reason=younger-than-7d",
        "pruned=2 kept=3 failed=0 sessions=2 compact=off"]
    # The evidence, byte for byte, in the archive with the terminal's log; the originals gone, the
    # advisor's notes left where the advisor keeps them.
    for path, data in originals.items():
        kind = "handoff" if path.parent == ctx["handoff"] else path.parent.name
        assert (archive / kind / path.name).read_bytes() == data
        assert path.exists() == (path.parent == ctx["notes"])
    assert (archive / "terminal.log").read_text() == "DONE w-done\n"
    record = json.loads((archive / "prune.json").read_text())
    head = _git(ctx["bare"], "rev-parse", "refs/heads/agents/w-done").strip()
    assert {k: record[k] for k in ("name", "branch", "head", "proof", "state", "sessions")} == {
        "name": "w-done", "branch": "agents/w-done", "head": head, "proof": "branch", "state": "done", "sessions": 1}
    # The proof was a read of the remote branch; the kept workers were read too, never assumed.
    reads = (ctx["tmp"] / "gl.log").read_text().splitlines()
    assert {"fetch --ref agents/w-done", "fetch --ref agents/w-ahead", "mr-list --state all"} <= set(reads)
    # Worktree, branch, sessions both sides name, snapshot store and terminal gone; nothing of the others.
    for name in ("w-done", "w-idle"):
        assert not (ctx["worktrees"] / name).exists()
        assert f"agents/{name}" not in _git(ctx["repo"], "branch", "--list")
    assert _session_ids(ctx) == ["ses_ahead1", "ses_dirty2", "ses_other", "ses_young3"]
    assert len(list((ctx["data"] / "snapshot/project").iterdir())) == 3
    calls = ctx["log"].read_text().splitlines()
    assert {"rm w-done", "rm w-idle", "mfr-opencode session delete ses_done0"} <= set(calls)
    for kept in ("ahead", "dirty", "young"):
        assert (ctx["worktrees"] / f"w-{kept}").is_dir() and (briefs / f"w-{kept}.md").is_file()
    # The handoff directory stays while a brief in it belongs to a kept worker.
    assert (ctx["handoff"] / "tasks.txt").is_file()
    # The next ordinary operations. GitLab still holds agents/w-done at a commit main lacks, and the broker
    # pushes fast-forward only, so start refuses that name from main; w-idle (never pushed) starts again on
    # a fresh branch and ledger, collect reads it, and a second prune leaves it (young) and the archive alone.
    ctx["tasks"].write_text("done\tAgain\n")
    refused = _workers(ctx, "start", "--repo", str(ctx["repo"]), "--tasks", str(ctx["tasks"]))
    assert refused.returncode == 2
    assert refused.stderr == ("mfr-agent-workers: agents/w-done on GitLab holds commits --base lacks, so worker "
                              "w-done could never push; use another --prefix or id\n")
    ctx["tasks"].write_text("idle\tAgain\n")
    again = _workers(ctx, "start", "--repo", str(ctx["repo"]), "--tasks", str(ctx["tasks"]))
    assert again.returncode == 0, again.stdout + again.stderr
    assert (ctx["worktrees"] / "w-idle").is_dir() and not (ctx["state"] / "ledger/w-idle.jsonl").exists()
    collected = _workers(ctx, "collect", "--tasks", str(ctx["tasks"]), "--logs", str(ctx["tmp"] / "logs"),
                         "--repo", str(ctx["repo"]))
    assert collected.returncode == 0 and collected.stdout.startswith("worker=w-idle ended=True"), collected.stdout
    rerun = _prune(ctx)
    assert "worker=w-idle pruned=no reason=younger-than-7d" in rerun.stdout.splitlines()
    assert json.loads((archive / "prune.json").read_text())["state"] == "done"


def test_prune_takes_a_merge_request_at_the_same_head_as_proof_and_nothing_less(pruning):
    ctx = pruning
    head = _git(ctx["worktrees"] / "w-done", "rev-parse", "HEAD").strip()
    _git(ctx["bare"], "update-ref", "-d", "refs/heads/agents/w-done")  # merged, and the branch deleted
    rows = [{"iid": 1, "state": "merged", "branch": "agents/w-done", "sha": head},
            {"iid": 2, "state": "merged", "branch": "agents/w-ahead",
             "sha": _git(ctx["bare"], "rev-parse", "refs/heads/agents/w-ahead").strip()}]  # not its HEAD
    (ctx["tmp"] / "mrs.json").write_text(json.dumps({"merge_requests": rows}))
    lines = _prune(ctx).stdout.splitlines()
    assert any(line.startswith("worker=w-done pruned=yes proof=merge-request ") for line in lines)
    assert "worker=w-ahead pruned=no reason=not-on-gitlab" in lines
    assert (ctx["tmp"] / "gl.log").read_text().splitlines().count("mr-list --state all") == 1


def test_prune_keeps_a_running_worker_and_refuses_while_hc_cannot_say(pruning):
    ctx = pruning
    (ctx["tmp"] / "live.json").write_text(json.dumps([{"name": "w-done"}]))
    sleeper = subprocess.Popen(["sleep", "60"], cwd=ctx["worktrees"] / "w-idle")
    try:
        lines = _prune(ctx).stdout.splitlines()
    finally:
        sleeper.kill()
        sleeper.wait()
    # A live terminal, or any process working in the tree, keeps it.
    assert "worker=w-done pruned=no reason=running" in lines
    assert "worker=w-idle pruned=no reason=running" in lines
    assert (ctx["worktrees"] / "w-done").is_dir() and (ctx["worktrees"] / "w-idle").is_dir()
    ctx["env"]["HC_LS_FAIL"] = "1"
    refused = _prune(ctx)
    assert refused.returncode == 2
    assert refused.stderr == ("mfr-agent-workers: hc could not list the workers' terminals, so no worker is known "
                              "to have ended; nothing was removed\n")
    del ctx["env"]["HC_LS_FAIL"]
    (ctx["tmp"] / "live.json").unlink()
    assert "worker=w-done pruned=yes" in _prune(ctx).stdout


def test_prune_keeps_a_worker_with_open_advisor_notes(pruning):
    ctx = pruning
    notes = ctx["tmp"] / "mfr-notes"
    notes.write_text('#!/bin/sh\n[ "$3" = w-done ] && echo 1 || echo 0\n')  # list --worker <name> --count
    notes.chmod(0o755)
    lines = _prune(ctx).stdout.splitlines()
    assert "worker=w-done pruned=no reason=open-advisor-notes" in lines
    assert any(line.startswith("worker=w-idle pruned=yes ") for line in lines)


def test_prune_keeps_every_worker_while_the_advisor_cannot_count_its_notes(pruning):
    ctx = pruning
    # Advisor off or down: mfr-notes answers unknown, which is no evidence of no open notes.
    (ctx["tmp"] / "mfr-notes").write_text("#!/bin/sh\necho unknown\nexit 3\n")
    done = _prune(ctx)
    assert done.returncode == 0, done.stdout + done.stderr
    lines = done.stdout.splitlines()
    for name in ("w-done", "w-idle"):
        assert f"worker={name} pruned=no reason=advisor-notes-unknown" in lines
        assert (ctx["worktrees"] / name).is_dir()
    assert lines[-1].startswith("pruned=0 kept=5 failed=0 ")
    # A person's --force overrides it for the named worker only.
    forced = _prune(ctx, "--force", "w-done").stdout.splitlines()
    assert any(line.startswith("worker=w-done pruned=yes proof=forced ") for line in forced), forced
    assert "worker=w-idle pruned=no reason=advisor-notes-unknown" in forced


def test_a_forced_prune_archives_what_only_the_tree_holds(pruning):
    ctx = pruning
    (ctx["worktrees"] / "w-ahead" / "ahead.txt").write_text("changed\n")
    done = _prune(ctx, "--force", "w-dirty", "--force", "w-ahead")
    assert done.returncode == 0, done.stdout + done.stderr
    lines = done.stdout.splitlines()
    for name in ("w-ahead", "w-dirty"):
        assert any(line.startswith(f"worker={name} pruned=yes proof=forced ") for line in lines), lines
        assert not (ctx["worktrees"] / name).exists()
    dirty, ahead = _archive(ctx, "w-dirty"), _archive(ctx, "w-ahead")
    with tarfile.open(dirty / "untracked.tar.gz") as tar:
        assert [(m.name, tar.extractfile(m).read()) for m in tar.getmembers()] == [("scratch.txt", b"unsaved\n")]
    assert "+changed" in (ahead / "forced.diff").read_text()
    # The commits GitLab lacks travel in a bundle from the worker's base.
    check = _git(ctx["repo"], "bundle", "list-heads", str(ahead / "commits.bundle"))
    assert check.split()[1] == "refs/heads/agents/w-ahead"


# git as the forced prune's archive steps see it: the step GIT_FAIL names fails one way, every other call is the
# real git (REAL_GIT). A bundle the step leaves behind is empty, garbage, absent, or there is none at all.
ARCHIVE_GIT = """#!/bin/sh
case " $* " in
  *" bundle create "*)
    file= take=
    for arg in "$@"; do
      if [ -n "$take" ]; then file=$arg; break; fi
      [ "$arg" = create ] && take=1
    done
    case "$GIT_FAIL" in
      bundle-exit) exit 1;;
      bundle-missing) exit 0;;
      bundle-empty) : > "$file"; exit 0;;
      bundle-garbage) echo garbage > "$file"; exit 0;;
    esac;;
  *" diff --binary "*) [ "$GIT_FAIL" = diff-exit ] && exit 1;;
  *" ls-files "*) [ "$GIT_FAIL" = ls-files-exit ] && exit 1;;
esac
exec "$REAL_GIT" "$@"
"""


@pytest.mark.parametrize("fail", ["bundle-exit", "bundle-missing", "bundle-empty", "bundle-garbage", "diff-exit",
                                  "ls-files-exit"])
def test_a_forced_prune_removes_nothing_its_archive_does_not_hold(pruning, fail):
    ctx = pruning
    tree, briefs = ctx["worktrees"] / "w-ahead", ctx["briefs"]
    head = _git(tree, "rev-parse", "HEAD")
    shim = ctx["tmp"] / "git"
    shim.write_text(ARCHIVE_GIT)
    shim.chmod(0o755)
    ctx["env"].update(GIT_FAIL=fail, REAL_GIT=shutil.which("git"))
    evidence = {path: path.read_bytes() for path in sorted(briefs.glob("w-ahead.*"))}
    refused = _prune(ctx, "--force", "w-ahead")
    assert refused.returncode == 1, refused.stdout + refused.stderr
    assert "worker=w-ahead pruned=no reason=failed" in refused.stdout.splitlines()
    assert refused.stderr == ("mfr-agent-workers: the archive of w-ahead does not hold what only its tree holds; "
                              "nothing of it was removed\n")
    # Everything is in place: the tree with its commit, the branch at it, the evidence, and no archive or record.
    assert tree.is_dir() and _git(tree, "rev-parse", "HEAD") == head
    assert _git(ctx["repo"], "rev-parse", "--verify", "refs/heads/agents/w-ahead") == head
    assert {path: path.read_bytes() for path in sorted(briefs.glob("w-ahead.*"))} == evidence
    assert [p.name for p in (ctx["state"] / "archive").iterdir() if "w-ahead" in p.name] == []
    # The cause gone, the next ordinary forced prune archives the commit and removes the worker.
    del ctx["env"]["GIT_FAIL"]
    done = _prune(ctx, "--force", "w-ahead")
    assert done.returncode == 0, done.stdout + done.stderr
    assert any(line.startswith("worker=w-ahead pruned=yes proof=forced ") for line in done.stdout.splitlines())
    bundle = _archive(ctx, "w-ahead") / "commits.bundle"
    assert _git(ctx["repo"], "bundle", "list-heads", str(bundle)) == f"{head} refs/heads/agents/w-ahead"
    assert not tree.exists()
    # And the name starts again.
    ctx["tasks"].write_text("ahead\tAgain\n")
    again = _workers(ctx, "start", "--repo", str(ctx["repo"]), "--tasks", str(ctx["tasks"]))
    assert again.returncode == 0, again.stdout + again.stderr


def test_a_forced_prune_of_a_worker_without_a_recorded_base_bundles_its_whole_branch(pruning, tmp_path_factory):
    ctx = pruning
    tree = ctx["worktrees"] / "w-ahead"
    head = _git(tree, "rev-parse", "HEAD")
    meta = ctx["briefs"] / "w-ahead.meta.json"
    record = json.loads(meta.read_text())
    del record["base"]  # a record written before start recorded the base
    meta.write_text(json.dumps(record, sort_keys=True) + "\n")
    done = _prune(ctx, "--force", "w-ahead")
    assert done.returncode == 0, done.stdout + done.stderr
    assert not tree.exists()
    # The bundle needs nothing the repository holds: an empty repository takes the commit from it alone.
    empty = tmp_path_factory.mktemp("empty")
    _git(empty, "init", "-q")
    bundle = _archive(ctx, "w-ahead") / "commits.bundle"
    _git(empty, "bundle", "verify", str(bundle))
    _git(empty, "fetch", "-q", str(bundle), "refs/heads/agents/w-ahead:refs/heads/kept")
    assert _git(empty, "rev-parse", "refs/heads/kept") == head


def test_a_prune_stopped_midway_converges_on_the_next_run(pruning):
    ctx = pruning
    ctx["env"]["OC_FAIL"] = "1"  # OpenCode fails the session deletion: w-done stops after its archive
    stopped = _prune(ctx)
    assert stopped.returncode == 1
    # One worker's failure stops no other: w-idle is tried too and fails the same way; the sweep and the
    # summary still run.
    assert stopped.stderr == "".join(f"mfr-agent-workers: OpenCode could not delete a session of {name} (rc 1); the "
                                     "next prune continues\n" for name in ("w-done", "w-idle"))
    lines = stopped.stdout.splitlines()
    assert "worker=w-done pruned=no reason=failed" in lines and lines[-1].startswith("pruned=0 kept=3 failed=2 ")
    archive = _archive(ctx, "w-done")
    assert json.loads((archive / "prune.json").read_text())["state"] == "removing"
    assert (ctx["worktrees"] / "w-done").is_dir() and (ctx["briefs"] / "w-done.meta.json").is_file()
    del ctx["env"]["OC_FAIL"]
    resumed = _prune(ctx)
    assert resumed.returncode == 0, resumed.stdout + resumed.stderr
    assert f"worker=w-done pruned=yes proof=branch sessions=1 archive={archive}" in resumed.stdout.splitlines()
    assert json.loads((archive / "prune.json").read_text())["state"] == "done"
    assert not (ctx["worktrees"] / "w-done").exists() and not (ctx["briefs"] / "w-done.meta.json").exists()
    assert len(list((ctx["state"] / "archive").glob("w-done-*"))) == 1
    # A third run has nothing left to do for it.
    assert "w-done" not in _prune(ctx).stdout


def test_a_stopped_removal_decides_afresh_when_the_tree_changed_since(pruning):
    ctx = pruning
    ctx["env"]["OC_FAIL"] = "1"
    assert _prune(ctx).returncode == 1
    del ctx["env"]["OC_FAIL"]
    (ctx["worktrees"] / "w-done" / "new.txt").write_text("new\n")  # after the verdict, before the removal
    kept = _prune(ctx)
    assert kept.returncode == 0, kept.stdout + kept.stderr
    lines = kept.stdout.splitlines()
    assert "worker=w-done pruned=no reason=uncommitted-changes" in lines
    assert any(line.startswith("worker=w-idle pruned=yes ") for line in lines)  # the others go on
    assert (ctx["worktrees"] / "w-done/new.txt").is_file() and "ses_done0" in _session_ids(ctx)
    first = _archive(ctx, "w-done")
    assert json.loads((first / "prune.json").read_text())["state"] == "abandoned-uncommitted-changes"
    # Decided afresh: kept while the file is there, pruned (into a new archive) once it is gone.
    assert "worker=w-done pruned=no reason=uncommitted-changes" in _prune(ctx).stdout.splitlines()
    (ctx["worktrees"] / "w-done" / "new.txt").unlink()
    done = _prune(ctx)
    assert any(line.startswith("worker=w-done pruned=yes proof=branch ") for line in done.stdout.splitlines())
    assert json.loads((_archive(ctx, "w-done") / "prune.json").read_text())["state"] == "done"
    assert _archive(ctx, "w-done") != first


def test_a_worker_that_moves_its_head_during_prune_is_kept(pruning):
    ctx = pruning
    ctx["env"]["OC_FAIL"] = "1"
    assert _prune(ctx).returncode == 1
    del ctx["env"]["OC_FAIL"]
    _commit(ctx["worktrees"] / "w-done", "late")  # after the verdict, before the removal
    moved = _prune(ctx)
    assert moved.returncode == 0
    assert "worker=w-done pruned=no reason=head-moved" in moved.stdout.splitlines()
    assert (ctx["worktrees"] / "w-done").is_dir() and "ses_done0" in _session_ids(ctx)
    # Decided afresh next time: the new commit is not on GitLab.
    assert "worker=w-done pruned=no reason=not-on-gitlab" in _prune(ctx).stdout.splitlines()


def test_a_dry_run_leaves_a_stopped_removal_as_it_was(pruning):
    ctx = pruning
    ctx["env"]["OC_FAIL"] = "1"
    assert _prune(ctx).returncode == 1
    del ctx["env"]["OC_FAIL"]
    archive = _archive(ctx, "w-done")
    (ctx["worktrees"] / "w-done" / "new.txt").write_text("new\n")
    dry = _prune(ctx, "--dry-run")
    assert "worker=w-done pruned=no reason=uncommitted-changes" in dry.stdout.splitlines()
    assert json.loads((archive / "prune.json").read_text())["state"] == "removing"
    # The real run decides as the dry run said, and marks it.
    assert "worker=w-done pruned=no reason=uncommitted-changes" in _prune(ctx).stdout.splitlines()
    assert json.loads((archive / "prune.json").read_text())["state"] == "abandoned-uncommitted-changes"


def test_a_removal_record_touches_only_its_own_names_tree_and_branch(pruning):
    ctx = pruning
    tree = ctx["worktrees"] / "w-ahead"
    head = _git(tree, "rev-parse", "HEAD")
    planted = ctx["state"] / "archive" / "w-zz-20261124T000000Z"
    planted.mkdir(parents=True)
    (planted / "prune.json").write_text(json.dumps({
        "name": "w-zz", "state": "removing", "proof": "forced", "worktree": str(tree), "head": head,
        "branch": "agents/w-ahead", "base": None, "started": "2026-11-24T00:00:00Z"}) + "\n")
    done = _prune(ctx)
    assert done.returncode == 0, done.stdout + done.stderr
    assert "worker=w-ahead pruned=no reason=not-on-gitlab" in done.stdout.splitlines()
    assert tree.is_dir() and _git(tree, "rev-parse", "HEAD") == head
    assert _git(ctx["repo"], "rev-parse", "--verify", "refs/heads/agents/w-ahead") == head


def test_a_resumed_prune_proves_the_worker_again_as_a_fresh_one_would(pruning):
    ctx = pruning
    done_tree, ahead_tree = ctx["worktrees"] / "w-done", ctx["worktrees"] / "w-ahead"
    ctx["env"]["OC_FAIL"] = "1"  # each removal stops after its archive, with its record "removing"
    assert _prune(ctx, "--force", "w-ahead").returncode == 1
    del ctx["env"]["OC_FAIL"]
    first_done, first_ahead = _archive(ctx, "w-done"), _archive(ctx, "w-ahead")
    # Meanwhile GitLab lost w-done's branch, and nobody forces w-ahead again.
    _git(ctx["bare"], "update-ref", "-d", "refs/heads/agents/w-done")
    resumed = _prune(ctx)
    assert resumed.returncode == 0, resumed.stdout + resumed.stderr
    lines = resumed.stdout.splitlines()
    assert "worker=w-done pruned=no reason=not-on-gitlab" in lines
    assert "worker=w-ahead pruned=no reason=not-on-gitlab" in lines
    assert done_tree.is_dir() and ahead_tree.is_dir() and "ses_done0" in _session_ids(ctx)
    for archive in (first_done, first_ahead):
        assert json.loads((archive / "prune.json").read_text())["state"] == "abandoned-not-on-gitlab"
    # Proven again, each goes, into a new archive: w-done once GitLab holds its HEAD, w-ahead when forced.
    _git(done_tree, "push", "-q", str(ctx["bare"]), "agents/w-done")
    again = _prune(ctx, "--force", "w-ahead")
    assert again.returncode == 0, again.stdout + again.stderr
    lines = again.stdout.splitlines()
    assert any(line.startswith("worker=w-done pruned=yes proof=branch ") for line in lines), lines
    assert any(line.startswith("worker=w-ahead pruned=yes proof=forced ") for line in lines), lines
    assert not done_tree.exists() and not ahead_tree.exists()
    assert _archive(ctx, "w-done") != first_done and _archive(ctx, "w-ahead") != first_ahead
    assert (_archive(ctx, "w-ahead") / "commits.bundle").is_file()


# git that kills the prune calling it at the branch deletion, after the worktree went.
KILL_AT_BRANCH_DELETE = """#!/bin/sh
case " $* " in
  *" update-ref -d refs/heads/agents/"*) [ -n "$KILL_PRUNE" ] && { kill -9 "$PPID"; exit 1; };;
esac
exec "$REAL_GIT" "$@"
"""


@pytest.mark.parametrize(("name", "extra", "proof"), [("w-done", (), "branch"), ("w-ahead", ("--force", "w-ahead"),
                                                                                   "forced")])
def test_a_prune_killed_after_the_worktree_went_finishes_on_the_next_run(pruning, name, extra, proof):
    ctx = pruning
    head = _git(ctx["worktrees"] / name, "rev-parse", "HEAD")
    shim = ctx["tmp"] / "git"
    shim.write_text(KILL_AT_BRANCH_DELETE)
    shim.chmod(0o755)
    ctx["env"].update(KILL_PRUNE="1", REAL_GIT=shutil.which("git"))
    killed = _prune(ctx, *extra)
    assert killed.returncode == -signal.SIGKILL
    assert not (ctx["worktrees"] / name).exists()
    assert _git(ctx["repo"], "rev-parse", "--verify", f"refs/heads/agents/{name}") == head
    del ctx["env"]["KILL_PRUNE"]
    resumed = _prune(ctx)  # an ordinary prune, --force not given again
    assert resumed.returncode == 0, resumed.stdout + resumed.stderr
    assert any(line.startswith(f"worker={name} pruned=yes proof={proof} ") for line in resumed.stdout.splitlines())
    assert _git(ctx["repo"], "branch", "--list", f"agents/{name}") == ""
    assert json.loads((_archive(ctx, name) / "prune.json").read_text())["state"] == "done"
    assert not (ctx["briefs"] / f"{name}.meta.json").exists()


@pytest.mark.parametrize("damage", ["truncated", "corrupt", "wrong-pack"])
def test_a_resumed_forced_prune_keeps_the_branch_when_its_bundle_is_truncated_or_corrupt(pruning, damage):
    ctx = pruning
    repo = ctx["repo"]
    head = _git(ctx["worktrees"] / "w-ahead", "rev-parse", "HEAD")
    other_bundle = ctx["tmp"] / "other.bundle"
    if damage == "wrong-pack":
        _git(repo, "bundle", "create", "-q", str(other_bundle), "refs/heads/agents/w-done",
             f"^{json.loads((ctx['briefs'] / 'w-done.meta.json').read_text())['base']}")
    shim = ctx["tmp"] / "git"
    shim.write_text(KILL_AT_BRANCH_DELETE)
    shim.chmod(0o755)
    ctx["env"].update(KILL_PRUNE="1", REAL_GIT=shutil.which("git"))
    killed = _prune(ctx, "--force", "w-ahead")
    assert killed.returncode == -signal.SIGKILL
    del ctx["env"]["KILL_PRUNE"]
    first = _archive(ctx, "w-ahead")
    bundle = first / "commits.bundle"
    data = bundle.read_bytes()
    if damage == "truncated":
        bundle.write_bytes(data[:-40])
    elif damage == "corrupt":
        buf = bytearray(data)
        buf[-10] ^= 0xFF
        bundle.write_bytes(bytes(buf))
    else:
        header, _, _ = data.partition(b"\n\n")
        _, _, other_pack = other_bundle.read_bytes().partition(b"\n\n")
        bundle.write_bytes(header + b"\n\n" + other_pack)
    resumed = _prune(ctx)
    assert resumed.returncode == 0, resumed.stdout + resumed.stderr
    assert "worker=w-ahead pruned=no reason=archive-incomplete" in resumed.stdout.splitlines()
    assert json.loads((first / "prune.json").read_text())["state"] == "abandoned-archive-incomplete"
    assert _git(repo, "rev-parse", "--verify", "refs/heads/agents/w-ahead") == head
    # Once a person forces the tree-less branch, a fresh complete bundle archives the commits and frees the name.
    forced = _prune(ctx, "--force", "w-ahead")
    assert forced.returncode == 0, forced.stdout + forced.stderr
    assert any(line.startswith("worker=w-ahead pruned=yes proof=forced ") for line in forced.stdout.splitlines())
    second = _archive(ctx, "w-ahead")
    assert second != first
    _git(repo, "bundle", "verify", str(second / "commits.bundle"))
    assert _git(repo, "branch", "--list", "agents/w-ahead") == ""
    assert not (ctx["briefs"] / "w-ahead.meta.json").exists()
    ctx["tasks"].write_text("ahead\tAgain\n")
    again = _workers(ctx, "start", "--repo", str(repo), "--tasks", str(ctx["tasks"]))
    assert again.returncode == 0, again.stdout + again.stderr


def test_a_forced_prune_archives_a_nested_git_repositorys_files(pruning):
    ctx = pruning
    tree = ctx["worktrees"] / "w-ahead"
    sub = tree / "sub"
    sub.mkdir()
    _git(sub, "init", "-q")
    (sub / "committed.txt").write_text("nested-committed\n")
    _git(sub, "add", "committed.txt")
    _git(sub, "-c", "user.name=w", "-c", "user.email=w@example.invalid", "commit", "-q", "-m", "nested")
    (sub / "unsaved.txt").write_text("nested-unsaved\n")
    linked = tree / "linked"
    linked.mkdir()
    _git(linked, "init", "-q")
    (linked / "inner.txt").write_text("gitlink-inner\n")
    _git(linked, "add", "inner.txt")
    _git(linked, "-c", "user.name=w", "-c", "user.email=w@example.invalid", "commit", "-q", "-m", "linked")
    _git(tree, "add", "linked")
    done = _prune(ctx, "--force", "w-ahead")
    assert done.returncode == 0, done.stdout + done.stderr
    assert any(line.startswith("worker=w-ahead pruned=yes proof=forced ") for line in done.stdout.splitlines())
    assert not tree.exists()
    archive = _archive(ctx, "w-ahead")
    with tarfile.open(archive / "untracked.tar.gz") as tar:
        files = {m.name: tar.extractfile(m).read() for m in tar.getmembers() if m.isfile()}
    assert files.get("sub/committed.txt") == b"nested-committed\n"
    assert files.get("sub/unsaved.txt") == b"nested-unsaved\n"
    assert "sub/.git/HEAD" in files
    assert files.get("linked/inner.txt") == b"gitlink-inner\n"
    ctx["tasks"].write_text("ahead\tAgain\n")
    again = _workers(ctx, "start", "--repo", str(ctx["repo"]), "--tasks", str(ctx["tasks"]))
    assert again.returncode == 0, again.stdout + again.stderr


def test_a_prune_killed_before_branch_delete_bundles_and_clears_when_gitlab_drops_the_branch(pruning):
    ctx = pruning
    repo, bare = ctx["repo"], ctx["bare"]
    _git(repo, "push", "-q", str(bare), "main")
    head = _git(ctx["worktrees"] / "w-done", "rev-parse", "HEAD")
    shim = ctx["tmp"] / "git"
    shim.write_text(KILL_AT_BRANCH_DELETE)
    shim.chmod(0o755)
    ctx["env"].update(KILL_PRUNE="1", REAL_GIT=shutil.which("git"))
    killed = _prune(ctx)
    assert killed.returncode == -signal.SIGKILL
    del ctx["env"]["KILL_PRUNE"]
    assert not (ctx["worktrees"] / "w-done").exists()
    assert _git(repo, "rev-parse", "--verify", "refs/heads/agents/w-done") == head
    _git(bare, "update-ref", "-d", "refs/heads/agents/w-done")
    resumed = _prune(ctx)
    assert resumed.returncode == 0, resumed.stdout + resumed.stderr
    assert any(line.startswith("worker=w-done pruned=yes proof=branch ") for line in resumed.stdout.splitlines())
    archive = _archive(ctx, "w-done")
    assert json.loads((archive / "prune.json").read_text())["state"] == "done"
    bundle = archive / "commits.bundle"
    assert bundle.is_file()
    _git(repo, "bundle", "verify", str(bundle))
    assert _git(repo, "bundle", "list-heads", str(bundle)) == f"{head} refs/heads/agents/w-done"
    assert _git(repo, "branch", "--list", "agents/w-done") == ""
    assert not (ctx["briefs"] / "w-done.meta.json").exists()
    ctx["tasks"].write_text("done\tAgain\n")
    again = _workers(ctx, "start", "--repo", str(repo), "--tasks", str(ctx["tasks"]))
    assert again.returncode == 0, again.stdout + again.stderr
    assert (ctx["worktrees"] / "w-done").is_dir()


def test_a_forced_prune_clears_a_branch_whose_worktree_is_already_gone(pruning):
    ctx = pruning
    repo = ctx["repo"]
    tree = ctx["worktrees"] / "w-ahead"
    head = _git(tree, "rev-parse", "HEAD")
    shutil.rmtree(tree)
    _git(repo, "worktree", "prune")
    kept = _prune(ctx)
    assert kept.returncode == 0, kept.stdout + kept.stderr
    assert "worker=w-ahead pruned=no reason=not-on-its-branch" in kept.stdout.splitlines()
    assert _git(repo, "rev-parse", "--verify", "refs/heads/agents/w-ahead") == head
    forced = _prune(ctx, "--force", "w-ahead")
    assert forced.returncode == 0, forced.stdout + forced.stderr
    assert any(line.startswith("worker=w-ahead pruned=yes proof=forced ") for line in forced.stdout.splitlines())
    archive = _archive(ctx, "w-ahead")
    assert json.loads((archive / "prune.json").read_text())["state"] == "done"
    bundle = archive / "commits.bundle"
    assert bundle.is_file()
    assert not (archive / "forced.diff").exists() and not (archive / "untracked.tar.gz").exists()
    _git(repo, "bundle", "verify", str(bundle))
    assert _git(repo, "bundle", "list-heads", str(bundle)) == f"{head} refs/heads/agents/w-ahead"
    assert _git(repo, "branch", "--list", "agents/w-ahead") == ""
    assert not (ctx["briefs"] / "w-ahead.meta.json").exists()
    ctx["tasks"].write_text("ahead\tAgain\n")
    again = _workers(ctx, "start", "--repo", str(repo), "--tasks", str(ctx["tasks"]))
    assert again.returncode == 0, again.stdout + again.stderr
    assert (ctx["worktrees"] / "w-ahead").is_dir()


def test_prune_abandons_a_stale_removing_record_after_the_name_starts_again(pruning):
    ctx = pruning
    repo = ctx["repo"]
    # Prune w-idle, then simulate a kill right after w-idle.meta.json was unlinked before state became done.
    first_run = _prune(ctx)
    assert first_run.returncode == 0, first_run.stdout + first_run.stderr
    old_archive = _archive(ctx, "w-idle")
    old_record = json.loads((old_archive / "prune.json").read_text())
    old_record["state"] = "removing"
    (old_archive / "prune.json").write_text(json.dumps(old_record, sort_keys=True) + "\n")
    # The name starts again and has uncommitted edits so later prunes keep the new worker.
    ctx["tasks"].write_text("idle\tRestarted\n")
    restarted = _workers(ctx, "start", "--repo", str(repo), "--tasks", str(ctx["tasks"]))
    assert restarted.returncode == 0, restarted.stdout + restarted.stderr
    (ctx["worktrees"] / "w-idle/edit.txt").write_text("unsaved\n")
    # A dry run leaves the stale removing record untouched.
    dry = _prune(ctx, "--dry-run")
    assert dry.returncode == 0, dry.stdout + dry.stderr
    assert json.loads((old_archive / "prune.json").read_text())["state"] == "removing"
    # A real prune keeps the new worker and abandons the stale removing record from the earlier start.
    kept = _prune(ctx)
    assert kept.returncode == 0, kept.stdout + kept.stderr
    assert "worker=w-idle pruned=no reason=younger-than-7d" in kept.stdout.splitlines()
    assert json.loads((old_archive / "prune.json").read_text())["state"] == "abandoned-superseded"
    # The next ordinary forced prune removes the restarted worker cleanly into a new archive.
    forced = _prune(ctx, "--force", "w-idle")
    assert forced.returncode == 0, forced.stdout + forced.stderr
    assert any(line.startswith("worker=w-idle pruned=yes proof=forced ") for line in forced.stdout.splitlines())
    assert json.loads((old_archive / "prune.json").read_text())["state"] == "abandoned-superseded"
    assert json.loads((_archive(ctx, "w-idle") / "prune.json").read_text())["state"] == "done"


def test_a_pruned_name_starts_again_once_gitlab_no_longer_holds_its_branch(pruning):
    ctx = pruning
    repo, bare = ctx["repo"], ctx["bare"]
    _git(repo, "push", "-q", str(bare), "main")  # GitLab answers for its main branch
    # w-ahead's draft was closed unmerged and GitLab deleted its branch; its push had set the tracking ref.
    ahead = _git(ctx["worktrees"] / "w-ahead", "rev-parse", "HEAD")
    _git(repo, "update-ref", "refs/remotes/origin/agents/w-ahead", ahead)
    (ctx["tmp"] / "mrs.json").write_text(json.dumps({"merge_requests": [
        {"branch": "agents/w-ahead", "sha": ahead, "state": "closed"}]}))
    _git(bare, "update-ref", "-d", "refs/heads/agents/w-ahead")
    pruned = _prune(ctx)
    lines = pruned.stdout.splitlines()
    assert any(line.startswith("worker=w-ahead pruned=yes proof=merge-request ") for line in lines), lines
    assert any(line.startswith("worker=w-done pruned=yes proof=branch ") for line in lines), lines
    refusal = ("mfr-agent-workers: agents/w-done on GitLab holds commits --base lacks, so worker w-done could never "
               "push; use another --prefix or id\n")
    start = ("start", "--repo", str(repo), "--tasks", str(ctx["tasks"]))
    ctx["tasks"].write_text("done\tAgain\n")
    # GitLab still holds agents/w-done at a commit main lacks: refused, as before.
    held = _workers(ctx, *start)
    assert (held.returncode, held.stderr) == (2, refusal)
    # GitLab deletes it; while GitLab cannot be asked, start still refuses.
    _git(bare, "update-ref", "-d", "refs/heads/agents/w-done")
    down = ctx["tmp"] / "gitlab-down"
    down.write_text("#!/bin/sh\necho 'mfr-gitlab: GL020 the broker is not reachable' >&2\nexit 3\n")
    down.chmod(0o755)
    unasked = _workers({**ctx, "env": {**ctx["env"], "MFR_GITLAB_BIN": str(down)}}, *start)
    assert (unasked.returncode, unasked.stderr) == (2, refusal)
    # Asked, GitLab answers for main and not for the branch: both names start, and the stale refs are gone.
    for ident in ("done", "ahead"):
        ctx["tasks"].write_text(f"{ident}\tAgain\n")
        again = _workers(ctx, *start)
        assert again.returncode == 0, again.stdout + again.stderr
        assert (ctx["worktrees"] / f"w-{ident}").is_dir()
    assert _git(repo, "for-each-ref", "refs/remotes/origin/agents/") == ""


def test_a_dry_run_names_what_prune_would_remove_and_removes_nothing(pruning):
    ctx = pruning
    before = sorted(p.name for p in ctx["worktrees"].iterdir())
    done = _prune(ctx, "--dry-run")
    assert done.returncode == 0
    assert done.stdout.splitlines() == [
        "worker=w-ahead pruned=no reason=not-on-gitlab", "worker=w-dirty pruned=no reason=uncommitted-changes",
        "worker=w-done pruned=would proof=branch", "worker=w-idle pruned=would proof=base",
        "worker=w-young pruned=no reason=younger-than-7d", "pruned=0 kept=3 failed=0 sessions=0 compact=off"]
    assert sorted(p.name for p in ctx["worktrees"].iterdir()) == before
    assert not (ctx["state"] / "archive").exists() and len(_session_ids(ctx)) == 6


def test_start_and_prune_never_run_beside_each_other(pruning):
    import fcntl
    ctx = pruning
    with open(ctx["worktrees"] / ".lock", "a") as held:
        fcntl.flock(held, fcntl.LOCK_SH)  # a start in progress
        refused = _prune(ctx)
        assert refused.returncode == 2
        assert refused.stderr == ("mfr-agent-workers: a prune or start is running on these worktrees; try again "
                                  "when it ends\n")
        ctx["tasks"].write_text("beside\tx\n")
        assert _workers(ctx, "start", "--repo", str(ctx["repo"]), "--tasks", str(ctx["tasks"])).returncode == 0
        fcntl.flock(held, fcntl.LOCK_EX)  # a prune in progress
        ctx["tasks"].write_text("later\tx\n")
        blocked = _workers(ctx, "start", "--repo", str(ctx["repo"]), "--tasks", str(ctx["tasks"]))
        assert blocked.returncode == 2 and "a prune or start is running" in blocked.stderr
        assert not (ctx["worktrees"] / "w-later").exists()


def test_prune_clears_what_a_killed_start_left_and_the_name_starts_again(pruning):
    ctx = pruning
    fake = ctx["tmp"] / "mfr-opencode"
    ctx["db"].rename(ctx["db"].with_name("aside.db"))  # no state database: start runs its warm-up turn
    fake.write_text('#!/bin/sh\n: > "$WARM_STARTED"\nexec sleep 30\n')
    marker = ctx["tmp"] / "warm-started"
    ctx["tasks"].write_text("ghost\tGhost\n")
    start = ("start", "--repo", str(ctx["repo"]), "--tasks", str(ctx["tasks"]))
    proc = subprocess.Popen([sys.executable, "-c", DISK_HARNESS, str(REPO / "images/devkit/bin/mfr-agent-workers"),
                             *start], env={**ctx["env"], "WARM_STARTED": str(marker)}, cwd=ctx["tmp"],
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            start_new_session=True)
    deadline = time.monotonic() + 30
    while not marker.exists():
        assert time.monotonic() < deadline and proc.poll() is None
        time.sleep(0.05)
    os.killpg(proc.pid, signal.SIGKILL)  # killed in its warm-up: briefs written, no worktree, no branch
    proc.wait()
    fake.write_text(FAKE_MFR_OPENCODE)
    ctx["db"].with_name("aside.db").rename(ctx["db"])
    brief = (ctx["briefs"] / "w-ghost.md").read_bytes()
    assert not (ctx["worktrees"] / "w-ghost").exists()
    refused = _workers(ctx, *start)
    assert refused.returncode == 2 and "worker w-ghost was already started here" in refused.stderr
    done = _prune(ctx)
    assert done.returncode == 0, done.stdout + done.stderr
    assert any(line.startswith("worker=w-ghost pruned=yes proof=no-worktree ") for line in done.stdout.splitlines())
    assert (_archive(ctx, "w-ghost") / ".briefs/w-ghost.md").read_bytes() == brief
    assert not list(ctx["briefs"].glob("w-ghost.*"))
    again = _workers(ctx, *start)
    assert again.returncode == 0, again.stdout + again.stderr
    assert (ctx["worktrees"] / "w-ghost").is_dir()


# The script as _workers runs it, SIGKILLed as it begins to write the file named KILL_AT.
KILLED_AT_WRITE = (
    "import os, pathlib, signal\n"
    "_write = pathlib.Path.write_text\n"
    "def _write_or_die(self, *args, **kwargs):\n"
    "    if self.name == os.environ['KILL_AT']:\n"
    "        os.kill(os.getpid(), signal.SIGKILL)\n"
    "    return _write(self, *args, **kwargs)\n"
    "pathlib.Path.write_text = _write_or_die\n") + DISK_HARNESS


@pytest.mark.parametrize("step", ["w-ghost.md", "w-ghost.json"])
def test_a_start_killed_while_it_writes_a_brief_leaves_a_name_the_next_prune_frees(pruning, step):
    ctx = pruning
    ctx["tasks"].write_text("ghost\tGhost\n")
    start = ("start", "--repo", str(ctx["repo"]), "--tasks", str(ctx["tasks"]))
    killed = subprocess.run([sys.executable, "-c", KILLED_AT_WRITE, str(REPO / "images/devkit/bin/mfr-agent-workers"),
                             *start], env={**ctx["env"], "KILL_AT": step}, cwd=ctx["tmp"], capture_output=True,
                            stdin=subprocess.DEVNULL, check=False)
    assert killed.returncode == -signal.SIGKILL
    assert not (ctx["worktrees"] / "w-ghost").exists()
    done = _prune(ctx)
    assert done.returncode == 0, done.stdout + done.stderr
    assert not [line for line in done.stdout.splitlines() if line.startswith("worker=w-ghost ")
                and not line.startswith("worker=w-ghost pruned=yes proof=no-worktree ")]
    assert not list(ctx["briefs"].glob("w-ghost.*"))
    again = _workers(ctx, *start)
    assert again.returncode == 0, again.stdout + again.stderr
    assert (ctx["worktrees"] / "w-ghost").is_dir()
    assert (ctx["briefs"] / "w-ghost.md").read_text().endswith("TASK BRIEF\n\nGhost\n")


def test_compact_shrinks_the_database_only_when_asked(pruning):
    ctx = pruning
    before = ctx["db"].stat().st_size
    plain = _prune(ctx)
    assert plain.stdout.splitlines()[-1].endswith(" compact=off") and ctx["db"].stat().st_size == before
    for name in ("w-ahead", "w-dirty"):
        assert _prune(ctx, "--force", name).returncode == 0
    compacted = _prune(ctx, "--compact")
    found = re.fullmatch(r"pruned=0 kept=1 failed=0 sessions=0 compact=done db_bytes_before=(\d+) db_bytes_after=(\d+)",
                         compacted.stdout.splitlines()[-1])
    assert found and int(found[2]) < int(found[1]) <= before, compacted.stdout
    assert ctx["db"].stat().st_size == int(found[2])


def test_prune_sweeps_what_the_workers_side_left_behind(pruning):
    ctx = pruning
    old = time.time() - 30 * 86400
    ctl = ctx["state"] / "ledger/ctl-51.jsonl"
    ctl.write_text('{"k":"start"}\n')
    os.utime(ctl, (old, old))
    fresh = ctx["state"] / "ledger/ctl-52.jsonl"
    fresh.write_text('{"k":"start"}\n')
    spool = ctx["tmp"] / "run/spool"
    spool.mkdir(parents=True)
    stale, recent, broker = spool / ("a" * 32 + ".bundle"), spool / ("b" * 32 + ".bundle"), spool / "out-x.bundle"
    for path in (stale, recent, broker):
        path.write_text("x")
    os.utime(stale, (old, old))
    os.utime(broker, (old, old))
    empty = ctx["state"] / "handoff/w-20261101T000000Z-89abcdef"
    empty.mkdir()
    (empty / "tasks.txt").write_text("gone\t@gone.md\n")
    assert _prune(ctx).returncode == 0
    assert (ctx["state"] / "archive/controller/ctl-51.jsonl").read_text() == '{"k":"start"}\n'
    assert not ctl.exists() and fresh.exists()
    # Only a client's own stale push bundle; the broker sweeps its outgoing ones itself.
    assert not stale.exists() and recent.exists() and broker.exists()
    assert not empty.exists() and ctx["handoff"].is_dir()


def test_prune_from_the_controller_runs_in_the_workers_container_and_drops_its_own_copies(workers_repo, tmp_path):
    ctx = workers_repo
    hc = Path(ctx["env"]["MFR_HC_BIN"])
    # hc runs without the HC_* variables in the controller, so the log path is written in.
    hc.write_text(f'#!/bin/sh\nprintf "%s\\n" "$*" >> {ctx["log"]}\n'
                  'echo "worker=w-a pruned=yes proof=branch sessions=1 archive=/work/.mfr/archive/w-a-x"\n'
                  'echo "pruned=1 kept=0 failed=0 sessions=1 compact=off"\n')
    home = Path(ctx["env"]["HOME"])
    (home / "agent-logs").mkdir()
    (home / "agent-logs/w-a.log").write_text("log\n")
    (home / "agent-logs/w-b.log").write_text("log\n")
    clone = home / "review/repo"
    _git(home, "init", "-q", str(clone))
    _git(clone, "-c", "user.name=R", "-c", "user.email=r@example.invalid", "commit", "-q", "--allow-empty", "-m", "r")
    for name in ("w-a", "w-b"):
        _git(clone, "update-ref", f"refs/remotes/worker/agents/{name}", "HEAD")
    ctx["env"]["MFR_WORKERS_HC_SOCKET"] = "/run/mfr-hc/hc.sock"
    done = _workers(ctx, "prune", "--repo", "/work/repo", "--force", "w-a", "--compact")
    assert done.returncode == 0, done.stderr
    assert done.stdout.splitlines()[-1] == "pruned=1 kept=0 failed=0 sessions=1 compact=off"
    call = ctx["log"].read_text().splitlines()[0]
    assert re.fullmatch(r"run --name mfr-prune-[0-9a-f]{8} --no-parent --cwd /work/\.mfr --timeout 3600 -- \S+ -I "
                        r"\S+/mfr-agent-workers prune --repo /work/repo --force w-a --compact", call), call
    assert not (home / "agent-logs/w-a.log").exists() and (home / "agent-logs/w-b.log").exists()
    refs = _git(clone, "for-each-ref", "--format=%(refname)", "refs/remotes/worker/")
    assert refs.split() == ["refs/remotes/worker/agents/w-b"]


def test_collect_reports_each_workers_provider_retries_from_its_ledgers_end_record(workers_repo):
    """retries=<n> is the end record's retry_total; the ledger is the worker's own file, so a link, a FIFO,
    an end without the field (a follower before version 3) or another worker's end give unknown."""
    ctx = workers_repo
    ledgers = ctx["tmp"] / "ledgers"
    ledgers.mkdir()
    ctx["env"]["MFR_WORKERS_LEDGER_DIR"] = str(ledgers)
    end = lambda w, **f: json.dumps({"v": 1, "w": w, "s": "s", "k": "end", "outcome": "succeeded", **f}) + "\n"
    step = json.dumps({"v": 1, "w": "w-one", "k": "step", "retry": 2}) + "\n"
    (ledgers / "w-one.jsonl").write_text(end("w-one", retry=0, retry_total=9) + step * 2000
                                         + end("w-one", retry=0, retry_total=3) + '{"k": "end", "w": "w-o')
    (ledgers / "w-old.jsonl").write_text(end("w-old", retry=0))
    (ledgers / "w-other.jsonl").write_text(end("w-one", retry=0, retry_total=5))
    (ledgers / "w-link.jsonl").symlink_to(ledgers / "w-one.jsonl")
    os.mkfifo(ledgers / "w-fifo.jsonl")
    ctx["tasks"].write_text("".join(f"{i}\tx\n" for i in ("one", "old", "other", "link", "fifo", "none")))
    assert (ledgers / "w-one.jsonl").stat().st_size > 64 * 1024  # only the tail is read
    done = _workers(ctx, "collect", "--tasks", str(ctx["tasks"]), "--logs", str(ctx["tmp"] / "logs"))
    lines = done.stdout.splitlines()
    assert [line.split(" retries=", 1)[1].split()[0] for line in lines[:6]] == ["3"] + ["unknown"] * 5
    assert lines[0].endswith(" decisions=absent")  # the line still ends in decisions=
    assert lines[-1].startswith("workers=6 failures=")  # after the disk line where /work exists
