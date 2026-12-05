"""Real-code pins of the defects the agents VM's specs pin on main (tests/specs/agent_start_queue.py
and tests/specs/agent_prune.py, Config.expected), each asserting the property docs/agents-vm.md
promises, xfail(strict=True, raises=AssertionError) with the defect in words: a stale model's
Disagreement or a broken set-up fails the pin instead of hiding behind it. Host-run, never collected by
CI (the unit lane refuses any xfail); a fix deletes its row (or moves it into the unit lane without the
marker) and flips its model's pin, and the fix's PR runs this file. Rows another suite already pins on
real code are not repeated here.

    mfr-pytest <worktree> tests/agents_specs_pins_contracts.py
"""

from __future__ import annotations

import shutil

import pytest

from tests.test_specs_agent_prune_conformance import CORE, INTRUDER, World
from tests.test_specs_agent_start_queue_conformance import LATE, QueueWorld, _probe, _ticket

# --- start queue ------------------------------------------------------------------------------

@pytest.mark.xfail(strict=True, raises=AssertionError, reason=(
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


# --- prune ----------------------------------------------------------------------------------

# Fix: unfinished() skips entries whose name starts with "."; sweep() (under the exclusive lock, so no begin()
# is in flight) removes hidden staging directories: nothing was removed before the rename.
@pytest.mark.xfail(strict=True, raises=AssertionError, reason=(
    "a prune killed inside begin() leaves its hidden staging directory: without a record it is never removed; "
    "with its prune.json (removing) the next prune resumes into it, and the finished archive is never renamed "
    "to archive/<name>-<started>"))
def test_a_prune_killed_inside_begin_leaves_no_hidden_archive(tmp_path):
    w = World(tmp_path, CORE)
    for point in (("mkdir .w-a-", 1), ("replace .prune.json", 1)):
        w.reset()
        assert w.prune(kill_on=point).returncode == -9
        assert w.prune().returncode == 0
        entries = [a["entry"] for a in w.archives()]
        assert entries and not any(e.startswith(".") for e in entries), entries


# Fix: delete the sessions (and the snapshot store) after `git worktree remove` succeeded; session_ids() keys on
# the path, so a resumed run still finds them.
@pytest.mark.xfail(strict=True, raises=AssertionError, reason=(
    "the clean-tree recheck is not atomic with the session deletion: a file written in the tree right after it "
    "loses the worker's sessions, and git then refuses to remove the tree"))
def test_a_kept_worker_keeps_its_sessions(tmp_path):
    w = World(tmp_path, INTRUDER)
    done = w.prune(inject=(("git status", 2, "process", "w-a"), ("git status", 2, "write", "w-a")))
    assert "worker=w-a pruned=no reason=git-refused" in done.stdout.splitlines()
    assert w.raw()["workers"]["w-a"]["sessions"]


# Fix: a resumed removal whose tree is gone deletes the branch at its recorded HEAD when GitLab held it at the
# proof (the record says so), or prune lets --force archive a branch with no worktree (a bundle) and remove it.
@pytest.mark.xfail(strict=True, raises=AssertionError, reason=(
    "a prune killed between git worktree remove and the branch deletion, then GitLab deleting the branch, "
    "abandons the resumed removal (not-on-gitlab); the name keeps a meta record and a branch beyond its base "
    "with no worktree: prune keeps it as not-on-its-branch even under --force, and start refuses it for good"))
def test_a_prune_killed_between_the_tree_and_the_branch_leaves_a_name_that_starts_again(tmp_path):
    w = World(tmp_path, CORE)
    assert w.prune(kill_on=("git worktree remove", 1)).returncode == -9
    shutil.rmtree(w.root / "gitlab.git/refs/heads/agents")
    w._observe("E", "GitLab no longer answers")
    w.prune()
    w.prune()
    assert w.raw()["workers"]["w-a"]["started"] is None, "prune never clears the name"
    assert w.start().returncode == 0
