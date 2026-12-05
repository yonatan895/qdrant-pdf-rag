"""Multi-process concurrency stress tests on shared agent-tool state."""

import itertools
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

from tests import helpers_devkit_kit as kit
from tests.helpers_devkit_kit import (
    ADVISOR_BIN,
    DISK_HARNESS,
    EMIT_LOOP,
    FAST_QUEUE,
    FIXTURES,
    FOLLOWER,
    NOTES_BIN,
    PAYLOADS,
    TEST_BIN,
    WORKERS_BIN,
    _git,
    _locked,
    _prune,
    _relay_world,
    _still_locked,
    _supervised,
    _wait_for,
    _whole_jsonl,
    _workers,
)

js_runtime, pruning, swarm, workers_repo, world = (
    kit.js_runtime,
    kit.pruning,
    kit.swarm,
    kit.workers_repo,
    kit.world,
)


def test_many_followers_append_whole_ledger_lines_and_lose_none(tmp_path, js_runtime, swarm):
    """24 follower processes append to one worker's ledger, every sixth record of each over 4 KiB (the
    follower writes a line-cap error for it); three are SIGKILLed while they write."""
    work = tmp_path / "work"
    repo = work / "repo"
    repo.mkdir(parents=True)
    ledgers = work / ".mfr/ledger"
    plugin = tmp_path / "mfr-follower.mjs"
    shutil.copyfile(FOLLOWER, plugin)
    after = PAYLOADS["after"][0]
    long_path = "d/" * 2100 + "f.txt"
    writers, killed = 24, {5, 13, 21}
    expected: dict[str, list[tuple]] = {}
    procs = {}
    argv, extra = js_runtime
    for p in range(writers):
        session = f"ses_p{p}"
        steps, want = [], [("start", None)]
        for i in range(600 if p in killed else 30):
            if i % 6 == 5:
                steps.append({"hook": "tool.execute.before", "payload": {
                    "tool": "read", "sessionID": session, "id": f"r{p}-{i}", "input": {"path": long_path}}})
                want.append(("error", "line-cap"))
                continue
            call = {"tool": "shell", "sessionID": session, "id": f"c{p}-{i}", "input": {"command": f"echo p{p}-{i}"}}
            steps += [{"hook": "tool.execute.before", "payload": call},
                      {"hook": "tool.execute.after", "payload": {**after, **call}}]
            want += [("before", f"c{p}-{i}"), ("after", f"c{p}-{i}")]
        want.append(("end", "failed"))
        expected[session] = want
        scenario = tmp_path / f"scenario-{p}.json"
        scenario.write_text(json.dumps({"env": {"MFR_WORKER": "w-one", "MFR_LEDGER_DIR": str(ledgers)},
                                        "work": str(work), "cwd": str(repo), "fs": "real", "steps": steps}))
        procs[p] = swarm([*argv, str(FIXTURES / "follower-harness.mjs"), str(plugin), str(scenario),
                          str(tmp_path / f"out-{p}.json")], env={**os.environ, **extra})
    ledger = ledgers / "w-one.jsonl"
    for p in sorted(killed):
        # Killed once its session has a record in the ledger: mid-run, possibly mid-write.
        _wait_for(lambda p=p: ledger.exists() and f'"ses_p{p}"'.encode() in ledger.read_bytes(), f"writer {p}")
        swarm.kill(procs[p])
    for p, proc in procs.items():
        if p not in killed:
            assert proc.wait(timeout=60) == 0, p
    assert all(len(line) <= 4096 for line in ledger.read_bytes().split(b"\n"))
    by_session: dict[str, list[dict]] = {}
    for record in _whole_jsonl(ledger):
        assert record["w"] == "w-one" and record["s"] in expected, record
        by_session.setdefault(record["s"], []).append(record)

    def shape(record):
        return ((record["k"], record["where"]) if record["k"] == "error" else
                (record["k"], record["outcome"]) if record["k"] == "end" else
                (record["phase"], record["call"]) if record["k"] == "tool" else (record["k"], None))

    for session, want in expected.items():
        got = by_session.get(session, [])
        # Each writer's own records in its own order, numbered without a gap or a repeat.
        assert [r["n"] for r in got] == list(range(len(got))), session
        if int(session[5:]) in killed:
            assert [shape(r) for r in got] == want[:len(got)], session
        else:
            assert [shape(r) for r in got] == want, session


# The stand-in for python3 -m pytest that mfr-test runs (MFR_TEST_PYTHON): it marks itself ready, waits
# for the go file so that every run's record is written at the same moment, prints a summary and exits
# with the code its second argument names.
BARRIER_RUNNER = """#!/bin/sh
: > "$READY/$3"
while [ ! -e "$GO" ]; do sleep 0.01; done
echo "===== 2 passed, 1 failed in 0.01s ====="
exit "$4"
"""


def test_many_mfr_test_runs_record_whole_lines_and_lose_none(tmp_path, swarm):
    """32 mfr-test runs of one worker write their records at once, each over 4 KiB before mfr-test
    shortens its arguments; four are SIGKILLed before they record and four as they do."""
    runner = tmp_path / "runner"
    runner.write_text(BARRIER_RUNNER)
    runner.chmod(0o755)
    ready, go, runs = tmp_path / "ready", tmp_path / "go", tmp_path / "tests"
    ready.mkdir()
    env = {**os.environ, "MFR_WORKER": "w-one", "MFR_TEST_RUNS_DIR": str(runs), "MFR_TEST_PYTHON": str(runner),
           "READY": str(ready), "GO": str(go)}
    survivors, before, during = range(32), range(32, 36), range(36, 40)
    procs = {i: swarm([sys.executable, str(TEST_BIN), f"tok-{i}", str(i % 3), *["x" * 500] * 12], env=env)
             for i in range(40)}
    _wait_for(lambda: len(list(ready.iterdir())) == 40, "every run at the barrier")
    for i in before:
        swarm.kill(procs[i])
    go.touch()
    for i in during:
        swarm.kill(procs[i])
    for i in survivors:
        assert procs[i].wait(timeout=60) == i % 3, i
    lines = (runs / "w-one.jsonl").read_bytes().split(b"\n")
    assert all(len(line) + 1 <= 4096 for line in lines)
    records = _whole_jsonl(runs / "w-one.jsonl")
    tokens = [r["argv"][0] for r in records]
    assert len(tokens) == len(set(tokens))  # none doubled
    assert {f"tok-{i}" for i in survivors} <= set(tokens) <= {f"tok-{i}" for i in (*survivors, *during)}
    for record in records:
        i = int(record["argv"][0][4:])
        assert {k: record[k] for k in ("v", "w", "k", "exit", "passed", "failed", "errors", "skipped", "cut")} == {
            "v": 1, "w": "w-one", "k": "run", "exit": i % 3, "passed": 2, "failed": 1, "errors": 0, "skipped": 0,
            "cut": True}
        assert record["argv"][1] == str(i % 3) and set(record["argv"][2:]) <= {"x" * 500}


def test_mfr_test_runs_that_cross_the_size_cap_together_stay_whole_and_close_the_file(tmp_path, swarm):
    """16 runs, released together, meet a run-record file 6 KiB short of its 1 MiB cap. Taking an exclusive
    lock around the size check and append guarantees the cap record is written once when the cap is crossed
    instead of concurrent writers all seeing a pre-cap size and jumping straight past FILE_MAX."""
    runner = tmp_path / "runner"
    runner.write_text(BARRIER_RUNNER)
    runner.chmod(0o755)
    ready, go, runs = tmp_path / "ready", tmp_path / "go", tmp_path / "tests"
    ready.mkdir()
    runs.mkdir()
    filler = json.dumps({"v": 1, "t": 1, "w": "w-one", "k": "run", "ms": 1, "exit": 0, "passed": 1, "failed": 0,
                         "errors": 0, "skipped": 0, "argv": ["f" * 3900]}) + "\n"
    full = runs / "w-one.jsonl"
    count = ((1 << 20) - 6 * 1024) // len(filler)
    full.write_text(filler * count)
    env = {**os.environ, "MFR_WORKER": "w-one", "MFR_TEST_RUNS_DIR": str(runs), "MFR_TEST_PYTHON": str(runner),
           "READY": str(ready), "GO": str(go)}
    procs = [swarm([sys.executable, str(TEST_BIN), f"tok-{i}", "0", *["x" * 500] * 8], env=env) for i in range(16)]
    _wait_for(lambda: len(list(ready.iterdir())) == 16, "every run at the barrier")
    go.touch()
    assert [proc.wait(timeout=60) for proc in procs] == [0] * 16  # a record that cannot be written never fails a run
    records = _whole_jsonl(full)[count:]
    kinds = [r["k"] for r in records]
    tokens = [r["argv"][0] for r in records if r["k"] == "run"]
    assert all(len(line) + 1 <= 4096 for line in full.read_bytes().split(b"\n"))
    assert kinds.count("cap") == 1 and kinds[-1] == "cap" and len(records) <= 16 and len(tokens) == len(set(tokens))
    assert full.stat().st_size <= (1 << 20) + 4096
    # The next ordinary runs, once the writers are gone, add nothing past the cap record.
    size = full.stat().st_size
    go_env = {**env, "READY": str(tmp_path)}
    for token in ("tok-next", "tok-later"):
        done = subprocess.run([sys.executable, str(TEST_BIN), token, "0"], env=go_env, capture_output=True,
                              text=True, check=False, stdin=subprocess.DEVNULL, timeout=60)
        assert done.returncode == 0
    added = _whole_jsonl(full)[count + len(records):]
    assert added == [] and full.stat().st_size == size


def _notes_world(tmp_path: Path, notes: int) -> tuple[dict, list[str]]:
    """A notes directory the advisor left: open notes for w-one and w-two and a fresh heartbeat."""
    directory = tmp_path / "notes"
    directory.mkdir()
    ids = [f"{n:016x}" for n in range(1, notes + 1)]
    (directory / "notes.jsonl").write_text("".join(json.dumps({
        "id": ident, "t": "2026-12-04T00:00:00Z", "worker": "w-one" if n % 2 else "w-two", "check": "C3",
        "text": f"note {n}\nbody"}, sort_keys=True) + "\n" for n, ident in enumerate(ids)))
    (directory / "advisor.json").write_text(json.dumps({"epoch": int(time.time())}) + "\n")
    env = {**os.environ, "MFR_NOTES_DIR": str(directory), "MFR_NOTES_ACKS": str(tmp_path / "acks/acks.jsonl"),
           "HOME": str(tmp_path / "home")}
    return env, ids


def test_many_acks_and_readers_of_the_notes_keep_the_acks_whole(tmp_path, swarm):
    """32 mfr-notes ack processes (some on the same note) beside 8 readers; four acks are SIGKILLed."""
    env, ids = _notes_world(tmp_path, 24)
    acks = tmp_path / "acks/acks.jsonl"
    out = tmp_path / "out"
    out.mkdir()

    def notes(name, *args):
        with (out / name).open("w") as handle:
            return swarm([sys.executable, str(NOTES_BIN), *args], env=env, stdout=handle)

    ackers = {i: notes(f"ack-{i}", "ack", ids[i % 20], "--reason", f"read by {i}") for i in range(36)}
    readers = [notes(f"count-{i}", "list", "--count") for i in range(4)]
    readers += [notes(f"all-{i}", "list", "--all") for i in range(4)]
    killed = (3, 11, 19, 27)
    for i in killed:
        swarm.kill(ackers[i])
    done = {i: proc.wait(timeout=60) for i, proc in ackers.items() if i not in killed}
    assert set(done.values()) == {0}
    assert [proc.wait(timeout=60) for proc in readers] == [0] * 8
    records = _whole_jsonl(acks)
    reasons = [r["reason"] for r in records]
    assert len(reasons) == len(set(reasons))  # none doubled
    assert {f"read by {i}" for i in done} <= set(reasons) <= {f"read by {i}" for i in ackers}
    for record in records:
        i = int(record["reason"][8:])
        assert record == {"id": ids[i % 20], "t": record["t"], "by": "ctl", "action": "acknowledged",
                          "reason": f"read by {i}"}
        assert (out / f"ack-{i}").read_text() in ("", f"note {ids[i % 20]} acked\n")
    for i in done:
        assert (out / f"ack-{i}").read_text() == f"note {ids[i % 20]} acked\n"
    # A reader sees every note, acked or not, and counts between the notes left open after the acks and all.
    for i in range(4):
        assert 4 <= int((out / f"count-{i}").read_text()) <= 24
        assert len((out / f"all-{i}").read_text().splitlines()) == 24
    acked = {r["id"] for r in records}
    final = subprocess.run([sys.executable, str(NOTES_BIN), "list", "--count"], env=env, capture_output=True,
                           text=True, check=False, stdin=subprocess.DEVNULL, timeout=60)
    assert final.returncode == 0 and int(final.stdout) == 24 - len(acked)


# The stand-in for python3 -m pytest for runs that are not held: a short run, a summary and the exit the
# second argument names.
QUICK_RUNNER = """#!/bin/sh
sleep 0.05
echo "===== 3 passed in 0.01s ====="
exit "$4"
"""


def test_collect_reads_consistent_counts_while_runs_and_acks_are_written(workers_repo, swarm):
    """collect, run again and again, while 16 processes record 128 test runs for two workers and 4 more ack
    w-one's 12 notes: each worker's run count only grows, never past the runs done, and its open-note count
    only shrinks, from all of them to none."""
    ctx = workers_repo
    tmp = ctx["tmp"]
    runner = tmp / "runner"
    runner.write_text(QUICK_RUNNER)
    runner.chmod(0o755)
    env, ids = _notes_world(tmp, 24)
    runs = tmp / "tests"
    ctx["tasks"].write_text("one\tA\ntwo\tB\n")
    ctx["env"].update(MFR_NOTES_BIN=str(NOTES_BIN), MFR_NOTES_DIR=env["MFR_NOTES_DIR"],
                      MFR_NOTES_ACKS=env["MFR_NOTES_ACKS"], MFR_TEST_RUNS_DIR=str(runs),
                      MFR_WORKERS_LEDGER_DIR=str(tmp / "ledger"))
    loop = 'for n in 1 2 3 4 5 6 7 8; do "$PY" "$BIN" "$W-$n" "$((n % 2))" || :; done'
    writers = [swarm(["sh", "-c", loop], env={**os.environ, "PY": sys.executable, "BIN": str(TEST_BIN),
                                              "MFR_WORKER": "w-one" if i % 2 else "w-two", "W": f"tok-{i}",
                                              "MFR_TEST_RUNS_DIR": str(runs), "MFR_TEST_PYTHON": str(runner)})
               for i in range(16)]
    w_one = [ident for n, ident in enumerate(ids) if n % 2]
    acks = 'for id in "$@"; do sleep 0.1; "$PY" "$BIN" ack "$id" --reason seen > /dev/null; done'
    ackers = [swarm(["sh", "-c", acks, "sh", *w_one[k::4]], env={**env, "PY": sys.executable, "BIN": str(NOTES_BIN)})
              for k in range(4)]
    readings: dict[str, list[tuple[int, int]]] = {"w-one": [], "w-two": []}
    collect = ("collect", "--tasks", str(ctx["tasks"]), "--logs", str(tmp / "logs"))
    line = re.compile(r"worker=(w-one|w-two) ended=True .* tests=(\d+) last_test_exit=([01]) "
                      r"last_test_counts=failed:0,errors:0,passed:3,skipped:0 retries=unknown notes=(\d+) ")

    def read_once():
        done = _workers(ctx, *collect)
        assert done.returncode == 0, done.stdout + done.stderr
        rows = done.stdout.splitlines()
        assert rows[-1] == "workers=2 failures=0 stale-decisions=0 advisor=present", rows
        for row in rows[:2]:
            found = line.match(row)
            assert found, row
            readings[found[1]].append((int(found[2]), int(found[4])))

    while any(proc.poll() is None for proc in writers + ackers):
        read_once()
    assert [proc.returncode for proc in writers + ackers] == [0] * 20
    read_once()
    assert len(readings["w-one"]) >= 2
    for worker, seen in readings.items():
        tests = [t for t, _ in seen]
        notes = [n for _, n in seen]
        assert tests == sorted(tests) and tests[-1] == 64, (worker, tests)
        assert notes == sorted(notes, reverse=True), (worker, notes)
        assert notes[-1] == (0 if worker == "w-one" else 12) and notes[0] <= 12, (worker, notes)
    # Each run once: eight tokens a writer, all recorded, in each worker's file.
    for worker, parity in (("w-one", 1), ("w-two", 0)):
        tokens = sorted(r["argv"][0] for r in _whole_jsonl(runs / f"{worker}.jsonl"))
        assert tokens == sorted(f"tok-{i}-{n}" for i in range(16) if i % 2 == parity for n in range(1, 9))


def test_many_supervisors_share_one_start_queue_and_a_killed_one_holds_no_lock(tmp_path, swarm):
    """20 supervisors wait in one queue of three slots; three are SIGKILLed while they wait, and one later
    while its worker runs. The queue never runs more than three, runs every other worker once, and no
    queue file stays locked by a dead supervisor."""
    queue, ledgers, log = tmp_path / "queue", tmp_path / "ledger", tmp_path / "runs.log"
    ledgers.mkdir()

    def supervisor(ticket, command, slots):
        return swarm([sys.executable, "-c", FAST_QUEUE, str(WORKERS_BIN), "supervise", "--limit", "60",
                      "--queue", str(queue), "--ticket", f"{ticket:020d}-0000", "--max-parallel", str(slots),
                      "--stagger", "0", "--ledgers", str(ledgers), "--", "sh", "-c", command])

    # The test holds every slot until the killed waiters are gone, so none of them has started.
    held = [_locked(queue / f"slot-{n}") for n in range(3)]
    procs = {i: supervisor(1000 + i, f'echo "S {i}" >> {log}; sleep 0.05; echo "E {i}" >> {log}', 3)
             for i in range(20)}
    killed = (4, 9, 17)
    _wait_for(lambda: len(list(queue.glob("wait-*"))) == 20, "every supervisor in the queue")
    for i in killed:
        swarm.kill(procs[i])
    for fd in held:
        os.close(fd)
    for i, proc in procs.items():
        if i not in killed:
            assert proc.wait(timeout=60) == 0, i
    events = log.read_text().split("\n")[:-1]
    running = peak = 0
    for event in events:
        running += 1 if event.startswith("S ") else -1
        peak = max(peak, running)
    assert peak <= 3 and running == 0
    assert sorted(events) == sorted(f"{kind} {i}" for i in range(20) if i not in killed for kind in "SE")
    # A supervisor SIGKILLed while its worker runs: its slot is free, and the next ordinary start goes on.
    log.unlink()
    long = supervisor(2000, f'echo "S long" >> {log}; sleep 60', 1)
    _wait_for(lambda: log.exists(), "the long worker's start")
    swarm.kill(long)
    assert _still_locked(sorted(queue.iterdir())) == []
    done = subprocess.run([sys.executable, "-c", FAST_QUEUE, str(WORKERS_BIN), "supervise", "--limit", "60",
                           "--queue", str(queue), "--ticket", f"{3000:020d}-0000", "--max-parallel", "1",
                           "--stagger", "0", "--ledgers", str(ledgers), "--", "sh", "-c", "exit 3"],
                          capture_output=True, text=True, check=False, stdin=subprocess.DEVNULL, timeout=30)
    assert (done.returncode, done.stderr) == (3, "")
    assert not list(queue.glob("wait-*3000-0000"))


def test_prunes_and_starts_run_at_once_take_turns_and_a_killed_one_holds_no_lock(pruning, swarm):
    """16 prunes at once, the one that gets furthest SIGKILLed midway; then 4 starts of new workers beside
    8 prunes while another start holds the worktrees. Each prune runs whole or refuses with the fixed
    message, the starts run beside each other, nothing is pruned twice, and the next ordinary prune and
    start run."""
    import fcntl
    ctx = pruning
    tmp = ctx["tmp"]
    out = tmp / "out"
    out.mkdir()
    refusal = "mfr-agent-workers: a prune or start is running on these worktrees; try again when it ends\n"
    # The first prune to ask GitLab is SIGKILLed there, holding the lock, midway through its run.
    gitlab = Path(ctx["env"]["MFR_GITLAB_BIN"])
    killer = tmp / "mfr-gitlab-killer"
    killer.write_text(f'#!/bin/sh\nif mkdir {tmp / "killed"} 2>/dev/null; then kill -9 "$PPID"; exit 1; fi\n'
                      f'exec {gitlab} "$@"\n')
    killer.chmod(0o755)

    def run(name, *args, env=None):
        with (out / f"{name}.out").open("w") as stdout, (out / f"{name}.err").open("w") as stderr:
            return swarm([sys.executable, "-c", DISK_HARNESS, str(WORKERS_BIN), *args], env=env or ctx["env"],
                         cwd=tmp, stdout=stdout, stderr=stderr)

    def outcomes(procs):
        codes = {name: proc.wait(timeout=120) for name, proc in procs.items()}
        for name, code in codes.items():
            err = (out / f"{name}.err").read_text()
            assert code == -signal.SIGKILL or (code, err) in ((0, ""), (2, refusal)), (name, code, err)
        return codes

    prune = ("prune", "--repo", str(ctx["repo"]))
    first = outcomes({f"prune-{i}": run(f"prune-{i}", *prune, env={**ctx["env"], "MFR_GITLAB_BIN": str(killer)})
                      for i in range(16)})
    assert list(first.values()).count(-signal.SIGKILL) == 1, first
    assert _still_locked([ctx["worktrees"] / ".lock"]) == []
    with open(ctx["worktrees"] / ".lock", "a") as held:
        fcntl.flock(held, fcntl.LOCK_SH)  # a start in progress
        procs = {}
        for i in range(4):
            tasks = tmp / f"tasks-{i}.txt"
            tasks.write_text(f"new{i}\tTask new{i}\n")
            procs[f"start-{i}"] = run(f"start-{i}", "start", "--repo", str(ctx["repo"]), "--tasks", str(tasks))
        for i in range(8):
            procs[f"later-{i}"] = run(f"later-{i}", *prune)
        second = outcomes(procs)
    assert {name: code for name, code in second.items() if name.startswith("later-")} == {
        f"later-{i}": 2 for i in range(8)}
    assert {name: code for name, code in second.items() if name.startswith("start-")} == {
        f"start-{i}": 0 for i in range(4)}
    for i in range(4):
        name = f"w-new{i}"
        assert (ctx["worktrees"] / name).is_dir() and (ctx["briefs"] / f"{name}.md").is_file()
        assert json.loads((ctx["briefs"] / f"{name}.meta.json").read_text())["base"]
        assert f"agents/{name}" in _git(ctx["repo"], "branch", "--list")
    assert _still_locked([ctx["worktrees"] / ".lock"]) == []
    # The next ordinary prune converges (the killed one's removal resumes); nothing was pruned twice.
    final = _prune(ctx)
    assert final.returncode == 0, final.stdout + final.stderr
    for name in ("w-done", "w-idle"):
        archives = sorted((ctx["state"] / "archive").glob(f"{name}-2*"))
        assert len(archives) == 1 and json.loads((archives[0] / "prune.json").read_text())["state"] == "done"
        assert not (ctx["worktrees"] / name).exists()
    for kept in ("w-ahead", "w-dirty", "w-young", "w-new0", "w-new3"):
        assert (ctx["worktrees"] / kept).is_dir()
    pruned = [line.split()[0] for name in first for line in (out / f"{name}.out").read_text().splitlines()
              if " pruned=yes " in line]
    pruned += [line.split()[0] for line in final.stdout.splitlines() if " pruned=yes " in line]
    assert sorted(pruned) == ["worker=w-done", "worker=w-idle"]
    ctx["tasks"].write_text("after\tTask after\n")
    started = _workers(ctx, "start", "--repo", str(ctx["repo"]), "--tasks", str(ctx["tasks"]))
    assert started.returncode == 0, started.stdout + started.stderr


def _advisor_world_with_notes(world) -> None:
    """A finished run that gives three notes: a decision conflict, a weakened test and a verify gap."""
    world.decisions.write_text("- 2026-12-01 Client errors stay fixed.\n  check: added=HTTPException\n")
    world.edit("src/a.py", "def f():\n    raise HTTPException(400)\n")
    world.edit("tests/test_a.py", "def test_one():\n    pass\n")
    world.commit()
    world.record("end", outcome="succeeded")


def test_advisor_passes_read_whole_records_while_followers_runs_and_readers_work(world, js_runtime, swarm):
    """Advisor passes, one after another, while 16 follower processes append to the worker's ledger, 8
    mfr-test runs record, and 4 mfr-notes readers count the notes: every pass ends cleanly, each note
    leaves once, and a reader never meets a torn heartbeat."""
    _advisor_world_with_notes(world)
    assert world.once().returncode == 0
    plugin = world.tmp / "mfr-follower.mjs"
    shutil.copyfile(FOLLOWER, plugin)
    after = PAYLOADS["after"][0]
    argv, extra = js_runtime
    writers = []
    for p in range(16):
        steps = []
        for i in range(40):
            call = {"tool": "shell", "sessionID": f"ses_p{p}", "id": f"c{p}-{i}", "input": {"command": f"ls p{p}-{i}"}}
            steps += [{"hook": "tool.execute.before", "payload": call},
                      {"hook": "tool.execute.after", "payload": {**after, **call}}]
        scenario = world.tmp / f"scenario-{p}.json"
        scenario.write_text(json.dumps({"env": {"MFR_WORKER": "w-1", "MFR_LEDGER_DIR": str(world.ledger_dir)},
                                        "work": str(world.work), "cwd": str(world.wt), "fs": "real", "steps": steps}))
        writers.append(swarm([*argv, str(FIXTURES / "follower-harness.mjs"), str(plugin), str(scenario),
                              str(world.tmp / f"out-{p}.json")], env={**os.environ, **extra}))
    runner = world.tmp / "runner"
    runner.write_text(QUICK_RUNNER)
    runner.chmod(0o755)
    runs_env = {**os.environ, "MFR_WORKER": "w-1", "MFR_TEST_RUNS_DIR": str(world.work / ".mfr/tests"),
                "MFR_TEST_PYTHON": str(runner)}
    writers += [swarm([sys.executable, str(TEST_BIN), f"tok-{i}", "0"], env=runs_env) for i in range(8)]
    counts = world.tmp / "counts"
    reader = ('while [ ! -e "$STOP" ]; do "$PY" "$BIN" list --count >> "$OUT" 2>&1 || echo "exit $?" >> "$OUT"; '
              "done")
    readers = [swarm(["sh", "-c", reader], env={**os.environ, "PY": sys.executable, "BIN": str(NOTES_BIN),
                                               "STOP": str(world.tmp / "stop"), "OUT": f"{counts}-{k}",
                                               "MFR_NOTES_DIR": str(world.notes),
                                               "MFR_NOTES_ACKS": str(world.tmp / "acks.jsonl")})
               for k in range(4)]
    passes = []
    while any(proc.poll() is None for proc in writers) or len(passes) < 3:
        passes.append(world.once())
    (world.tmp / "stop").touch()
    assert [proc.wait(timeout=60) for proc in writers + readers] == [0] * 28
    for done in passes:
        assert done.returncode == 0, done.stderr
        assert re.fullmatch(r"worker=w-1 notes=\d+ dropped_no_evidence=\d+ suppressed=\d+\n", done.stdout), done.stdout
    _whole_jsonl(world.ledger)
    _whole_jsonl(world.work / ".mfr/tests/w-1.jsonl")
    notes = _whole_jsonl(world.notes / "notes.jsonl")
    ids = [n["id"] for n in notes]
    assert len(ids) == len(set(ids)) and [n["check"] for n in notes][:3] == ["C1", "C6", "C3"]
    expected_keys = {
        "id", "t", "worker", "check", "type", "class", "validated", "prompt", "review", "sentence", "args",
        "decision_date", "decisions_sha256", "evidence", "model", "head", "repo", "branch", "worker_state",
        "trigger", "text",
    }
    assert all(set(n) == expected_keys for n in notes)
    assert isinstance(json.loads((world.state / "state.json").read_text())["emitted"], dict)
    seen = [line for k in range(4) for line in Path(f"{counts}-{k}").read_text().splitlines()]
    assert seen and all(line.isdecimal() for line in seen), seen


def test_queued_starts_keep_the_stagger_apart(tmp_path, swarm):
    """Three supervisors queued together start their workers at least the stagger apart. All three are in
    the queue before any may start: one that looks for older tickets before an older one has entered can
    start beside it (the stagger is read, then written, without a lock), which this row does not pin."""
    queue, ledgers, log = tmp_path / "queue", tmp_path / "ledger", tmp_path / "runs.log"
    ledgers.mkdir()
    held = [_locked(queue / f"slot-{n}") for n in range(3)]
    procs = [_supervised(swarm, tmp_path, f'echo "$("$PY" -c "import time; print(time.time())")" >> {log}',
                         "--limit", "60", "--queue", str(queue), "--ticket", f"{1000 + i:020d}-0000",
                         "--max-parallel", "3", "--stagger", "1", "--ledgers", str(ledgers)) for i in range(3)]
    _wait_for(lambda: len(list(queue.glob("wait-*"))) == 3, "every supervisor in the queue")
    for fd in held:
        os.close(fd)
    assert [proc.wait(timeout=60) for proc in procs] == [0] * 3
    starts = sorted(float(line) for line in log.read_text().split())
    # Each worker logs its start a moment after its supervisor marks it; a skipped stagger shows as a gap
    # near 0, so half the stagger tells the two apart whatever that lag.
    assert len(starts) == 3 and all(b - a >= 0.5 for a, b in itertools.pairwise(starts)), starts


def test_prunes_at_once_never_remove_a_tree_a_worker_runs_in(pruning, swarm):
    """8 prunes at once while w-done's terminal is live and a process works in w-idle's tree: every prune
    keeps both; once they end, the next ordinary prune removes both."""
    ctx = pruning
    tmp = ctx["tmp"]
    (tmp / "live.json").write_text(json.dumps([{"name": "w-done"}]))
    sleeper = swarm(["sleep", "60"], cwd=ctx["worktrees"] / "w-idle")
    outs = [tmp / f"prune-{i}.out" for i in range(8)]
    procs = []
    for out in outs:
        with out.open("w") as handle:
            procs.append(swarm([sys.executable, "-c", DISK_HARNESS, str(WORKERS_BIN), "prune", "--repo",
                                str(ctx["repo"])], env=ctx["env"], cwd=tmp, stdout=handle))
    codes = [proc.wait(timeout=120) for proc in procs]
    assert 0 in codes and set(codes) <= {0, 2}, codes
    for out, code in zip(outs, codes, strict=True):
        if code == 0:
            lines = out.read_text().splitlines()
            assert {"worker=w-done pruned=no reason=running", "worker=w-idle pruned=no reason=running"} <= set(lines)
    assert (ctx["worktrees"] / "w-done").is_dir() and (ctx["worktrees"] / "w-idle").is_dir()
    swarm.kill(sleeper)
    (tmp / "live.json").unlink()
    lines = _prune(ctx).stdout.splitlines()
    assert any(line.startswith("worker=w-done pruned=yes ") for line in lines)
    assert any(line.startswith("worker=w-idle pruned=yes ") for line in lines)


def test_notes_emitted_relayed_acked_and_listed_at_once_are_each_typed_once(tmp_path, swarm):
    """Two emit loops (the real Advisor.emit), a relay loop against a controller busy one time in three, an
    ack loop and two list loops: no reader sees a half line, no note is typed twice, and every note is typed once
    unless the controller acknowledged it before the relay reached it (typing it then would waste a turn)."""
    env = _relay_world(tmp_path)
    (tmp_path / "work").mkdir()
    assert subprocess.run([sys.executable, str(NOTES_BIN), "relay"], env=env, check=False).returncode == 0
    ids = [f"{n:016x}" for n in (*range(1, 41), *range(1001, 1041))]
    emitters = [swarm([sys.executable, "-c", EMIT_LOOP, str(ADVISOR_BIN), str(first), "40"], env=env)
                for first in (1, 1001)]
    stop = tmp_path / "stop"
    loop = 'while [ ! -e "$STOP" ]; do {}; done'
    relay = swarm(["sh", "-c", loop.format('"$PY" "$BIN" relay || echo "relay $?" >> "$ERR"')],
                  env={**env, "STOP": str(stop), "ERR": str(tmp_path / "relay.err")})
    listers = [swarm(["sh", "-c", loop.format('"$PY" "$BIN" list --all >> "$OUT" 2>/dev/null')],
                     env={**env, "STOP": str(stop), "OUT": str(tmp_path / f"list-{k}.out")}) for k in range(2)]
    acks = 'for id in "$@"; do until "$PY" "$BIN" ack "$id" --reason seen >/dev/null 2>&1; do sleep 0.01; done; done'
    acker = swarm(["sh", "-c", acks, "sh", *ids[::4]], env=env)
    assert [proc.wait(timeout=60) for proc in (*emitters, acker)] == [0, 0, 0]
    stop.touch()
    assert [proc.wait(timeout=60) for proc in (relay, *listers)] == [0, 0, 0]
    assert not (tmp_path / "relay.err").exists()
    # Then one more relay pass, the controller now idle: it types whatever is still pending.
    (tmp_path / "idle").touch()
    assert subprocess.run([sys.executable, str(NOTES_BIN), "relay"], env=env, check=False).returncode == 0
    typed = (tmp_path / "typed.log").read_text().splitlines()
    line = "[mfr-advisor] note {0} for w-1: run mfr-notes show {0}".format
    assert len(typed) == len(set(typed))
    assert {line(i) for i in ids if i not in ids[::4]} <= set(typed) <= {line(i) for i in ids}
    shown = re.compile(r"[0-9a-f]{16} w-1 C3 (open|acked) validated No test ran although files under src/ or tests/ changed\.")
    for k in range(2):
        rows = (tmp_path / f"list-{k}.out").read_text().splitlines()
        assert rows and all(shown.fullmatch(row) for row in rows), [r for r in rows if not shown.fullmatch(r)][:3]
    notes = _whole_jsonl(Path(env["MFR_NOTES_DIR"]) / "notes.jsonl")
    assert sorted(n["id"] for n in notes) == sorted(ids)
    assert {r["id"] for r in _whole_jsonl(tmp_path / "acks/acks.jsonl")} == set(ids[::4])
