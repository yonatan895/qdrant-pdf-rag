"""Real-code pins of the defects the agents VM's specs pin on main (tests/specs/agent_start_queue.py
and tests/specs/agent_prune.py, Config.expected), each asserting the property docs/agents-vm.md
promises, xfail(strict=True) with the defect in words. Host-run, never collected by CI (the unit lane
refuses any xfail); a fix moves its row into the unit lane without the marker and flips its model's
pin. Rows another suite already pins on real code are not repeated here.

    mfr-pytest <worktree> tests/agents_specs_pins_contracts.py
"""

from __future__ import annotations

import pytest

from tests import test_devkit_kit as kit
from tests.test_specs_agent_prune_conformance import CORE, FORCED, INTRUDER, PLANTED, START, World
from tests.test_specs_agent_start_queue_conformance import LATE, QueueWorld, _probe, _ticket

workers_repo = kit.workers_repo  # the fixture the start row shares with tests/test_devkit_kit.py


# --- start queue and start ----------------------------------------------------------------

@pytest.mark.xfail(strict=True, reason=(
    "start-queue late entry: tickets are numbered by start but enter the queue when each supervisor gets "
    "there, and the head check, the slot, the read of last-start and its write are separate steps, so a "
    "younger ticket that locked a slot before the older one entered starts ahead of it, and both start "
    "at the same instant despite --stagger"))
def test_the_queue_starts_in_ticket_order_and_staggered_when_an_older_ticket_enters_late(tmp_path):
    r = QueueWorld(tmp_path, LATE)
    try:
        for i in (1, 1, 0, 0, 0, 1):  # 1 enters, locks slot-0; 0 enters, locks slot-1; both read last-start
            r.step(i)
        older_waits = _probe(r.queue / f"wait-{_ticket(0)}")
        r.step(1)  # ticket 1 writes last-start
        r.step(0)  # ticket 0 writes last-start
        for _ in range(2):
            r.step(0)
            r.step(1)
        both = [t[1] for t in r.read()[0]] == ["run", "run"]
        assert not older_waits, "ticket 1 started while the older ticket 0 waited"
        assert not both, "two workers started 0 s apart under --stagger 20"
    finally:
        r.close()


@pytest.mark.xfail(strict=True, reason=(
    "a line whose worktree step failed keeps its brief and meta record, and prune --force keeps that "
    "name as not-on-its-branch (it has no worktree), so nothing ever frees the name for start"))
def test_prune_force_frees_a_name_whose_worktree_step_failed(workers_repo):
    ctx = workers_repo
    failed = kit._workers(ctx, "start", "--repo", str(ctx["repo"]), "--tasks", str(ctx["tasks"]), "--base", "nope")
    assert failed.returncode == 1 and "worker=w-one start=failed step=worktree" in failed.stdout
    hc = kit.Path(ctx["env"]["MFR_HC_BIN"])
    hc.write_text(hc.read_text().replace('case "$1" in\n', 'case "$1" in\n  ls) echo "[]";;\n', 1))
    ctx["env"]["MFR_STATE_DIR"] = str(ctx["tmp"] / "state")
    pruned = kit._workers(ctx, "prune", "--repo", str(ctx["repo"]), "--force", "w-one")
    assert "worker=w-one pruned=no reason=not-on-its-branch" not in pruned.stdout.splitlines()
    again = kit._workers(ctx, "start", "--repo", str(ctx["repo"]), "--tasks", str(ctx["tasks"]))
    assert again.returncode == 0, again.stderr


# --- prune ----------------------------------------------------------------------------------

# Fix: unfinished() skips entries whose name starts with "."; sweep() (under the exclusive lock, so no begin()
# is in flight) removes hidden staging directories: nothing was removed before the rename.
@pytest.mark.xfail(strict=True, reason="a prune killed inside begin() leaves its hidden staging directory: without a "
                   "record it is never removed; with its prune.json (removing) the next prune resumes into it, and the "
                   "finished archive is never renamed to archive/<name>-<started>")
def test_a_prune_killed_inside_begin_leaves_no_hidden_archive(tmp_path):
    w = World(tmp_path, CORE)
    for point in (("mkdir .w-a-", 1), ("replace .prune.json", 1)):
        w.reset()
        assert w.prune(kill_on=point).returncode == -9
        assert w.prune().returncode == 0
        entries = [a["entry"] for a in w.archives()]
        assert entries and not any(e.startswith(".") for e in entries), entries


# Fix: begin() records a digest of `git status --porcelain --untracked-files=all` and `git diff --binary HEAD`;
# remove() recomputes it for a forced record and keeps the worker (abandoned-uncommitted-changes) on a mismatch.
@pytest.mark.xfail(strict=True, reason="a forced removal resumed after a kill skips the clean-tree recheck and removes "
                   "the tree with --force --force: an edit made after forced.diff and untracked.tar.gz were written is in "
                   "no archive, also when the resuming prune had no --force")
def test_a_resumed_forced_prune_keeps_or_archives_an_edit_made_after_its_archive(tmp_path):
    w = World(tmp_path, FORCED)
    assert w.prune("--force", "w-a", kill_on=("rename .w-a-", 1)).returncode == -9
    late = w.root / "worktrees/w-a/edit-late.txt"
    late.write_text("a person's edit\n")
    w._observe("E", "a file is written in the tree")
    w.prune()
    assert late.exists() or any("edit-late" in f for a in w.archives() for f in a["files"]) or \
        any(a["edits"] == 2 for a in w.archives())


# Fix: delete the sessions (and the snapshot store) after `git worktree remove` succeeded; session_ids() keys on
# the path, so a resumed run still finds them. (Same window as the other branch's liveness-at-verdict pin.)
@pytest.mark.xfail(strict=True, reason="the clean-tree recheck is not atomic with the session deletion: a file written "
                   "in the tree right after it loses the worker's sessions, and git then refuses to remove the tree")
def test_a_kept_worker_keeps_its_sessions(tmp_path):
    w = World(tmp_path, INTRUDER)
    done = w.prune(inject=(("git status", 2, "process", "w-a"), ("git status", 2, "write", "w-a")))
    assert "worker=w-a pruned=no reason=git-refused" in done.stdout.splitlines()
    assert w.raw()["workers"]["w-a"]["sessions"]


# Fix: unfinished() accepts a record only when record["worktree"] == worktrees/<name> and record["branch"] ==
# agents/<name>, and verdict() checks liveness for that tree; better, keep the archive out of worker-writable /work.
@pytest.mark.xfail(strict=True, reason="worker code can write /work/.mfr/archive: a planted prune.json (removing) for a "
                   "name never started, naming a live worker's worktree and branch, makes prune remove that tree and "
                   "branch with no gate run for it")
def test_a_planted_record_never_removes_a_live_workers_tree(tmp_path):
    w = World(tmp_path, PLANTED, ("w-a", "w-b"))
    w.plant("w-b", "w-a")
    w.prune()
    raw = w.raw()["workers"]["w-a"]
    assert raw["tree"] and raw["branch"] is not None


# Fix: prune lists names with a brief or a meta record, and removes the evidence of a name with no worktree,
# no branch and no live terminal (nothing GitLab could lack).
@pytest.mark.xfail(strict=True, reason="a start killed between the brief and the meta record leaves a brief prune "
                   "never lists, and start refuses the name for good")
def test_a_start_killed_after_its_brief_leaves_a_name_that_can_start_again(tmp_path):
    w = World(tmp_path, START)
    assert w.start(kill_on=("write_text w-a.md", 1)).returncode == -9
    w.prune()
    assert w.start().returncode == 0
