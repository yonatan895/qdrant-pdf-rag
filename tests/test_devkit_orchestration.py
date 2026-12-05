"""Tests for orchestration loop: owner docs in briefs, collect facts & digest, reviewer role,
verify-review executable test gate, max-1 fix-brief round, and refused brief outcome."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests import helpers_devkit_kit as kit
from tests.helpers_airgap import REPO
from tests.helpers_devkit_kit import _git, _workers

workers_repo = kit.workers_repo

WORKERS_DOC = REPO / "docs/agents-vm/workers.md"


# --- 1. Brief template docs & auto-listed owner docs at start ------------------------------------


def test_workers_doc_brief_template_has_rule_title_scope_check_mfr_test_and_hygiene():
    text = WORKERS_DOC.read_text(encoding="utf-8")
    # TITLE states the rule in behaviour terms, with a good and a bad example.
    assert "rule" in text.lower() and "behaviour" in text.lower()
    assert "one line naming the change" not in text
    assert "Good:" in text and "Bad:" in text
    # PROBLEM ends with "the rule applies wherever ...".
    assert "the rule applies wherever" in text
    # SCOPE CHECK block for defect-fix briefs.
    assert "SCOPE CHECK" in text
    assert ".scratch/scope.md" in text
    # Owner doc auto-listing documented.
    assert "update the one that describes the behaviour you change" in text
    # 1-screen mfr-test rules quoted and brief directory hygiene documented.
    assert "mfr-test --limit" in text and "mfr-test --base" in text
    assert "canonical example" in text.lower()


def test_start_auto_lists_owner_docs_mentioning_where_paths_without_duplicates(workers_repo):
    ctx = workers_repo
    repo = ctx["repo"]
    (repo / "scripts").mkdir(parents=True)
    (repo / "scripts/prepare_python.py").write_text("# prep\n")
    (repo / "docs/guides").mkdir(parents=True)
    (repo / "docs/dependencies.md").write_text("Cleanup rules for `scripts/prepare_python.py`.\n")
    (repo / "docs/guides/setup.md").write_text("See scripts/prepare_python.py for env setup.\n")
    (repo / "docs/unrelated.md").write_text("Nothing about python prep here.\n")
    (repo / "docs/already.md").write_text("Mentions scripts/prepare_python.py too.\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "seed docs")

    brief_src = ctx["tmp"] / "fix.md"
    brief_src.write_text(
        "TITLE: A failed environment preparation leaves no venv directory behind.\n\n"
        "PROBLEM: Staging cleanup leaves an empty venv; the rule applies wherever preparation fails.\n\n"
        "INTERFACE: no interface change\n\n"
        "WHERE:\n"
        "- scripts/prepare_python.py\n"
        "- docs/already.md\n\n"
        "MUST NOT CHANGE:\n"
        "- An existing venv directory is kept.\n"
    )
    ctx["tasks"].write_text("prep\t@fix.md\n")
    done = _workers(ctx, "start", "--repo", str(repo), "--tasks", str(ctx["tasks"]))
    assert done.returncode == 0, done.stdout + done.stderr

    written = (ctx["tmp"] / "agent-worktrees/.briefs/w-prep.md").read_text(encoding="utf-8")
    assert "update the one that describes the behaviour you change" in written
    assert "docs/dependencies.md" in written
    assert "docs/guides/setup.md" in written
    assert "docs/unrelated.md" not in written
    # Already listed in WHERE: must not be duplicated.
    assert written.count("docs/already.md") == 1
    # Appended inside WHERE, before MUST NOT CHANGE.
    assert written.index("docs/dependencies.md") < written.index("MUST NOT CHANGE")


def test_start_skips_owner_docs_for_review_role_and_ignores_symlinked_docs(workers_repo):
    ctx = workers_repo
    repo = ctx["repo"]
    (repo / "src").mkdir()
    (repo / "src/mod.py").write_text("x = 1\n")
    (repo / "docs").mkdir()
    outside = ctx["tmp"] / "secret.md"
    outside.write_text("src/mod.py secret\n")
    (repo / "docs/link.md").symlink_to(outside)
    (repo / "docs/real.md").write_text("Describes src/mod.py behaviour.\n")
    _git(repo, "add", "src/mod.py", "docs/real.md")
    _git(repo, "commit", "-q", "-m", "seed")

    brief = ctx["tmp"] / "b.md"
    brief.write_text("TITLE: Rule\n\nWHERE:\n- src/mod.py\n")
    ctx["tasks"].write_text("b1\t@b.md\n")
    done = _workers(ctx, "start", "--repo", str(repo), "--tasks", str(ctx["tasks"]))
    assert done.returncode == 0, done.stdout + done.stderr
    written = (ctx["tmp"] / "agent-worktrees/.briefs/w-b1.md").read_text(encoding="utf-8")
    assert "docs/real.md" in written
    assert "docs/link.md" not in written

    # Review role does not append owner-doc edit instructions.
    ctx["tasks"].write_text("r1\t@b.md\n")
    rev = _workers(ctx, "start", "--repo", str(repo), "--tasks", str(ctx["tasks"]), "--role", "review")
    assert rev.returncode == 0, rev.stdout + rev.stderr
    rev_brief = (ctx["tmp"] / "agent-worktrees/.briefs/w-r1.md").read_text(encoding="utf-8")
    assert "update the one that describes the behaviour you change" not in rev_brief


# --- 2. collect mechanical facts + single advisor digest -----------------------------------------


def _write_fake_gitlab(path: Path, mrs_file: Path) -> Path:
    path.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        f"mrs = {str(mrs_file)!r}\n"
        "if sys.argv[1] == 'mr-list':\n"
        "    print(open(mrs).read() if os.path.exists(mrs) else '{\"merge_requests\": []}')\n"
        "    sys.exit(0)\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )
    path.chmod(0o755)
    return path


def test_collect_reports_draft_pushed_red_before_and_dirty_facts(workers_repo):
    ctx = workers_repo
    repo = ctx["repo"]
    ledgers = ctx["tmp"] / "ledgers"
    ledgers.mkdir()
    ctx["env"]["MFR_WORKERS_LEDGER_DIR"] = str(ledgers)

    mrs_file = ctx["tmp"] / "mrs.json"
    gl_bin = _write_fake_gitlab(ctx["tmp"] / "fake-mfr-gitlab", mrs_file)
    ctx["env"]["MFR_GITLAB_BIN"] = str(gl_bin)

    ctx["tasks"].write_text("synced\tTask A\nbehind\tTask B\nnodraft\tTask C\n")
    assert _workers(ctx, "start", "--repo", str(repo), "--tasks", str(ctx["tasks"])).returncode == 0

    # w-synced: committed, pushed + opened draft at HEAD, red-before in ledger, only .scratch/ dirty -> clean.
    t_sync = ctx["tmp"] / "agent-worktrees/w-synced"
    (t_sync / "a.txt").write_text("a\n")
    _git(t_sync, "add", "a.txt")
    _git(t_sync, "-c", "user.name=W", "-c", "user.email=w@example.invalid", "commit", "-q", "-m", "a")
    sync_head = _git(t_sync, "rev-parse", "HEAD")
    (t_sync / ".scratch").mkdir(exist_ok=True)
    (t_sync / ".scratch/scope.md").write_text("notes\n")
    (ledgers / "w-synced.jsonl").write_text(
        json.dumps({"v": 1, "t": 1, "w": "w-synced", "s": None, "n": None, "k": "base-test",
                    "base": "0" * 40, "base_exit": 1, "exit": 0, "files": 1}) + "\n"
        + json.dumps({"v": 1, "t": 2, "w": "w-synced", "s": "s1", "k": "end",
                      "outcome": "succeeded", "retry_total": 0}) + "\n"
    )

    # w-behind: pushed commit 1 (draft at commit 1), then added commit 2 locally + 2 dirty files outside .scratch/.
    t_beh = ctx["tmp"] / "agent-worktrees/w-behind"
    (t_beh / "b1.txt").write_text("b1\n")
    _git(t_beh, "add", "b1.txt")
    _git(t_beh, "-c", "user.name=W", "-c", "user.email=w@example.invalid", "commit", "-q", "-m", "b1")
    pushed_sha = _git(t_beh, "rev-parse", "HEAD")
    (t_beh / "b2.txt").write_text("b2\n")
    _git(t_beh, "add", "b2.txt")
    _git(t_beh, "-c", "user.name=W", "-c", "user.email=w@example.invalid", "commit", "-q", "-m", "b2")
    (t_beh / "dirty1.txt").write_text("d1\n")
    (t_beh / "dirty2.txt").write_text("d2\n")
    # base-test with base_exit=0 is NOT a red-before!
    (ledgers / "w-behind.jsonl").write_text(
        json.dumps({"v": 1, "t": 1, "w": "w-behind", "s": None, "n": None, "k": "base-test",
                    "base": "0" * 40, "base_exit": 0, "exit": 0, "files": 1}) + "\n"
    )

    # w-nodraft: never pushed, no draft, no red-before, clean worktree.
    mrs_file.write_text(json.dumps({"merge_requests": [
        {"iid": 10, "state": "opened", "branch": "agents/w-synced", "sha": sync_head},
        {"iid": 11, "state": "opened", "branch": "agents/w-behind", "sha": pushed_sha},
    ]}))

    done = _workers(ctx, "collect", "--tasks", str(ctx["tasks"]), "--logs", str(ctx["tmp"] / "logs"),
                    "--repo", str(repo))
    assert done.returncode == 0, done.stdout + done.stderr
    lines = {line.split()[0].split("=", 1)[1]: line for line in done.stdout.splitlines() if line.startswith("worker=")}

    assert " draft=yes pushed=yes red_before=yes dirty=clean " in lines["w-synced"], lines["w-synced"]
    assert " draft=yes pushed=behind red_before=no dirty=2 " in lines["w-behind"], lines["w-behind"]
    assert " draft=no pushed=none red_before=no dirty=clean " in lines["w-nodraft"], lines["w-nodraft"]


def test_collect_invokes_mfr_notes_digest_once_and_fails_gracefully(workers_repo):
    ctx = workers_repo
    ctx["tasks"].write_text("one\tWrite A\ntwo\tWrite B\n")
    assert _workers(ctx, "start", "--repo", str(ctx["repo"]), "--tasks", str(ctx["tasks"])).returncode == 0

    calls_log = ctx["tmp"] / "notes-calls.log"
    fake_notes = ctx["tmp"] / "fake-mfr-notes"
    fake_notes.write_text(
        "#!/usr/bin/env python3\n"
        "import os, sys\n"
        f"with open({str(calls_log)!r}, 'a') as f:\n"
        "    f.write(' '.join(sys.argv[1:]) + '\\n')\n"
        "if sys.argv[1] == 'digest':\n"
        "    if os.environ.get('NO_DIGEST'):\n"
        "        sys.exit(2)\n"
        "    print('ADVISOR DIGEST: 1 open note (w-one: C5)')\n"
        "    sys.exit(0)\n"
        "if sys.argv[1] == 'list':\n"
        "    print('1')\n"
        "    sys.exit(0)\n"
        "if sys.argv[1] == 'review':\n"
        "    print(f'worker={sys.argv[3]} review=off')\n"
        "    sys.exit(0)\n",
        encoding="utf-8",
    )
    fake_notes.chmod(0o755)
    ctx["env"]["MFR_NOTES_BIN"] = str(fake_notes)

    done = _workers(ctx, "collect", "--tasks", str(ctx["tasks"]), "--logs", str(ctx["tmp"] / "logs"),
                    "--repo", str(ctx["repo"]))
    assert done.returncode == 0, done.stdout + done.stderr
    lines = done.stdout.splitlines()
    assert "ADVISOR DIGEST: 1 open note (w-one: C5)" in lines
    # Summary line remains last.
    assert lines[-1] == "workers=2 failures=0 stale-decisions=0 advisor=present"
    # Invoked exactly once for the whole batch.
    digest_calls = [c for c in calls_log.read_text().splitlines() if c == "digest"]
    assert len(digest_calls) == 1

    # Fails gracefully when mfr-notes lacks digest (exit 2).
    ctx["env"]["NO_DIGEST"] = "1"
    graceful = _workers(ctx, "collect", "--tasks", str(ctx["tasks"]), "--logs", str(ctx["tmp"] / "logs"),
                        "--repo", str(ctx["repo"]))
    assert graceful.returncode == 0, graceful.stdout + graceful.stderr
    assert "ADVISOR DIGEST:" not in graceful.stdout
    assert graceful.stdout.splitlines()[-1] == "workers=2 failures=0 stale-decisions=0 advisor=present"


# --- 3. Reviewer role, verify-review executable gate, max-1 fix-brief ----------------------------


def test_start_role_review_records_role_in_meta_and_collect_marks_review_worker(workers_repo):
    ctx = workers_repo
    ctx["tasks"].write_text("rev\tReview w-cand\n")
    done = _workers(ctx, "start", "--repo", str(ctx["repo"]), "--tasks", str(ctx["tasks"]), "--role", "review")
    assert done.returncode == 0, done.stdout + done.stderr
    meta = json.loads((ctx["tmp"] / "agent-worktrees/.briefs/w-rev.meta.json").read_text(encoding="utf-8"))
    assert meta["role"] == "review"

    collected = _workers(ctx, "collect", "--tasks", str(ctx["tasks"]), "--logs", str(ctx["tmp"] / "logs"),
                         "--repo", str(ctx["repo"]))
    assert collected.returncode == 0, collected.stdout + collected.stderr
    line = collected.stdout.splitlines()[0]
    assert " role=review draft=n/a pushed=n/a " in line, line

    # Forwarding from controller includes --role review.
    ctx["env"]["MFR_WORKERS_HC_SOCKET"] = "/run/mfr-hc/hc.sock"
    hc = ctx["tmp"] / "hc-fixed"
    hc.write_text(f'#!/bin/sh\nprintf "%s\\n" "$*" >> {ctx["log"]}\n')
    hc.chmod(0o755)
    ctx["env"]["MFR_HC_BIN"] = str(hc)
    ctx["log"].unlink(missing_ok=True)
    fwd = _workers(ctx, "start", "--repo", "/work/repo", "--tasks", str(ctx["tasks"]), "--role", "review")
    assert fwd.returncode == 0, fwd.stdout + fwd.stderr
    forwarded = [c for c in ctx["log"].read_text().splitlines() if c.startswith("run --name mfr-start-")]
    assert len(forwarded) == 1 and " --role review" in forwarded[0]


def _make_fake_mfr_test(path: Path) -> Path:
    """Fake mfr-test that runs the given python test file using sys.executable."""
    path.write_text(
        "#!/usr/bin/env python3\n"
        "import subprocess, sys\n"
        "args = [a for a in sys.argv[1:] if a != '--']\n"
        "rc = subprocess.run([sys.executable, args[0]], check=False).returncode\n"
        "sys.exit(rc)\n",
        encoding="utf-8",
    )
    path.chmod(0o755)
    return path


def test_verify_review_reruns_blocking_evidence_test_against_candidate_head(workers_repo):
    ctx = workers_repo
    repo = ctx["repo"]
    (repo / "src").mkdir()
    (repo / "src/app.py").write_text("def kit_clean(): return False\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")

    (ctx["tmp"] / "cand.md").write_text("TITLE: Cleanup rule\n\nWHERE:\n- src/app.py\n")
    ctx["tasks"].write_text("cand\t@cand.md\n")
    assert _workers(ctx, "start", "--repo", str(repo), "--tasks", str(ctx["tasks"])).returncode == 0

    # Candidate commits an incomplete fix (kit_clean still returns False).
    cand_tree = ctx["tmp"] / "agent-worktrees/w-cand"
    (cand_tree / "src/app.py").write_text("def wheel_clean(): return True\ndef kit_clean(): return False\n")
    _git(cand_tree, "add", "src/app.py")
    _git(cand_tree, "-c", "user.name=W", "-c", "user.email=w@example.invalid", "commit", "-q", "-m", "partial")

    # Start reviewer worker on candidate branch.
    rev_tasks = ctx["tmp"] / "rev-tasks.txt"
    rev_tasks.write_text("rev\tReview w-cand\n")
    assert _workers(ctx, "start", "--repo", str(repo), "--tasks", str(rev_tasks),
                    "--base", "agents/w-cand", "--role", "review").returncode == 0

    rev_tree = ctx["tmp"] / "agent-worktrees/w-rev"
    (rev_tree / "tests/review_evidence").mkdir(parents=True)
    ev_path = "tests/review_evidence/test_kit_cleanup.py"
    (rev_tree / ev_path).write_text(
        "import sys; sys.path.insert(0, '.')\n"
        "from src.app import kit_clean\n"
        "assert kit_clean() is True, 'kit_clean failed'\n"
    )
    (rev_tree / ".scratch").mkdir(exist_ok=True)
    (rev_tree / ".scratch/verdict.json").write_text(json.dumps({
        "verdict": "block",
        "finding": "kit_clean() does not clean up on failure",
        "evidence_test": ev_path,
    }))

    ctx["env"]["MFR_TEST_BIN"] = str(_make_fake_mfr_test(ctx["tmp"] / "fake-mfr-test"))

    # Blocking test fails at candidate HEAD -> confirmed block (exit 1, blocking=yes).
    blocked = _workers(ctx, "verify-review", "--repo", str(repo), "w-rev", "w-cand")
    assert blocked.returncode == 1, blocked.stdout + blocked.stderr
    partial_head = _git(cand_tree, "rev-parse", "HEAD")
    assert f"reviewer=w-rev candidate=w-cand head={partial_head} verdict=block blocking=yes" in blocked.stdout
    assert f"evidence_test={ev_path} test_exit=1" in blocked.stdout

    # Now candidate fixes kit_clean -> same evidence test passes -> NOT blocking (exit 0, blocking=no).
    (cand_tree / "src/app.py").write_text("def wheel_clean(): return True\ndef kit_clean(): return True\n")
    _git(cand_tree, "add", "src/app.py")
    _git(cand_tree, "-c", "user.name=W", "-c", "user.email=w@example.invalid", "commit", "-q", "-m", "complete")

    cleared = _workers(ctx, "verify-review", "--repo", str(repo), "w-rev", "w-cand")
    assert cleared.returncode == 0, cleared.stdout + cleared.stderr
    assert "verdict=block blocking=no reason=evidence-passed" in cleared.stdout
    assert f"head={_git(cand_tree, 'rev-parse', 'HEAD')} " in cleared.stdout

    # Only the committed head counts: an uncommitted revert in the candidate's tree does not make it block.
    (cand_tree / "src/app.py").write_text("def kit_clean(): return False\n")
    committed_only = _workers(ctx, "verify-review", "--repo", str(repo), "w-rev", "w-cand")
    assert committed_only.returncode == 0, committed_only.stdout + committed_only.stderr
    _git(cand_tree, "checkout", "--", "src/app.py")

    # An evidence test reached through a link is not read.
    outside = ctx["tmp"] / "outside_test.py"
    outside.write_text("assert False\n")
    (rev_tree / "tests/review_evidence/test_link.py").symlink_to(outside)
    (rev_tree / ".scratch/verdict.json").write_text(json.dumps({
        "verdict": "block", "finding": "x", "evidence_test": "tests/review_evidence/test_link.py"}))
    linked = _workers(ctx, "verify-review", "--repo", str(repo), "w-rev", "w-cand")
    assert linked.returncode == 0 and "blocking=no reason=missing-evidence-test" in linked.stdout, linked.stdout

    # A build worker's verdict is no review: refused.
    (cand_tree / ".scratch").mkdir(exist_ok=True)
    (cand_tree / ".scratch/verdict.json").write_text(json.dumps({"verdict": "approve"}))
    not_review = _workers(ctx, "verify-review", "--repo", str(repo), "w-cand", "w-rev")
    assert not_review.returncode == 2 and "--role review" in not_review.stderr, not_review.stderr

    # Path traversal or outside tests/review_evidence/ is rejected as non-blocking.
    (rev_tree / ".scratch/verdict.json").write_text(json.dumps({
        "verdict": "block",
        "finding": "bad path",
        "evidence_test": "../escape.py",
    }))
    bad_ev = _workers(ctx, "verify-review", "--repo", str(repo), "w-rev", "w-cand")
    assert bad_ev.returncode == 0, bad_ev.stdout + bad_ev.stderr
    assert "blocking=no reason=missing-evidence-test" in bad_ev.stdout

    # Approve verdict returns 0 without running tests.
    (rev_tree / ".scratch/verdict.json").write_text(json.dumps({"verdict": "approve"}))
    approved = _workers(ctx, "verify-review", "--repo", str(repo), "w-rev", "w-cand")
    assert approved.returncode == 0, approved.stdout + approved.stderr
    assert "verdict=approve blocking=no" in approved.stdout


def test_fix_brief_generates_round_1_and_refuses_round_2_with_escalation(workers_repo):
    ctx = workers_repo
    repo = ctx["repo"]
    brief_file = ctx["tmp"] / "orig.md"
    brief_file.write_text(
        "TITLE: A failed environment preparation leaves no venv directory behind.\n\n"
        "PROBLEM: Wheelhouse path leaves an empty venv; the rule applies wherever preparation fails.\n\n"
        "WHERE:\n- scripts/prepare_python.py\n\n"
        "MUST NOT CHANGE:\n- Keep existing venv directories.\n"
    )
    ctx["tasks"].write_text("cand\t@orig.md\n")
    assert _workers(ctx, "start", "--repo", str(repo), "--tasks", str(ctx["tasks"])).returncode == 0

    rev_tasks = ctx["tmp"] / "rev.txt"
    rev_tasks.write_text("rev1\tReview w-cand\n")
    assert _workers(ctx, "start", "--repo", str(repo), "--tasks", str(rev_tasks), "--role", "review").returncode == 0

    rev1_tree = ctx["tmp"] / "agent-worktrees/w-rev1"
    (rev1_tree / ".scratch").mkdir(exist_ok=True)
    (rev1_tree / ".scratch/verdict.json").write_text(json.dumps({
        "verdict": "block",
        "finding": "prepare_kit leaves empty venv when wheel install fails",
        "evidence_test": "tests/review_evidence/test_kit_venv.py",
    }))

    fix_out = ctx["tmp"] / "fix1.md"
    gen = _workers(ctx, "fix-brief", "--repo", str(repo), "--out", str(fix_out), "w-cand", "w-rev1")
    assert gen.returncode == 0, gen.stdout + gen.stderr
    text = fix_out.read_text(encoding="utf-8")
    assert "A failed environment preparation leaves no venv directory behind." in text
    assert "prepare_kit leaves empty venv when wheel install fails" in text
    assert "tests/review_evidence/test_kit_venv.py" in text
    assert "FIX ROUND: 1" in text
    assert "scripts/prepare_python.py" in text
    assert "Keep existing venv directories." in text

    # Starting the fix worker records fix_round=1 in its meta.json.
    fix_tasks = ctx["tmp"] / "fix-tasks.txt"
    fix_tasks.write_text("fix1\t@fix1.md\n")
    started = _workers(ctx, "start", "--repo", str(repo), "--tasks", str(fix_tasks), "--base", "agents/w-cand")
    assert started.returncode == 0, started.stdout + started.stderr
    fix_meta = json.loads((ctx["tmp"] / "agent-worktrees/.briefs/w-fix1.meta.json").read_text(encoding="utf-8"))
    assert fix_meta["fix_round"] == 1

    # Round 2 is refused with a clear escalate-to-maintainer message.
    fix2_out = ctx["tmp"] / "fix2.md"
    refused = _workers(ctx, "fix-brief", "--repo", str(repo), "--out", str(fix2_out), "w-fix1", "w-rev1")
    assert refused.returncode == 2
    assert "escalate" in refused.stderr.lower() and "maintainer" in refused.stderr.lower()
    assert not fix2_out.exists()

    # Passing a forged round 2 brief directly to start is also refused.
    forged = ctx["tmp"] / "forged.md"
    forged.write_text("TITLE: Rule\n\nFIX ROUND: 2\n")
    forged_tasks = ctx["tmp"] / "forged-tasks.txt"
    forged_tasks.write_text("fix2\t@forged.md\n")
    start_refused = _workers(ctx, "start", "--repo", str(repo), "--tasks", str(forged_tasks))
    assert start_refused.returncode == 2
    assert "escalate" in start_refused.stderr.lower() and "maintainer" in start_refused.stderr.lower()


# --- 4. Refused brief ends other than succeeded (Decision G) -------------------------------------


def _end_line(worker: str, outcome: str) -> str:
    return json.dumps({"v": 1, "t": 1000, "w": worker, "s": "ses_1", "n": 1, "k": "end", "outcome": outcome,
                       "retry_total": 2, "refusals": 0}) + "\n"


def test_collect_reads_a_refusal_from_the_ledger_and_never_claims_a_write_it_cannot_make(workers_repo):
    """supervise is the one writer of a refused end record; collect, which in the controller sees the ledger
    read-only, only reads it, and shows recorded=no for a refusal the ledger does not hold."""
    ctx = workers_repo
    repo = ctx["repo"]
    ledgers = ctx["tmp"] / "ledgers"
    ledgers.mkdir()
    ctx["env"]["MFR_WORKERS_LEDGER_DIR"] = str(ledgers)

    ctx["tasks"].write_text("refused\tImpossible brief\nunrecorded\tAnother impossible brief\ncommitted\tNormal brief\n")
    assert _workers(ctx, "start", "--repo", str(repo), "--tasks", str(ctx["tasks"])).returncode == 0

    # w-committed makes a commit even though its output mentions REFUSED:.
    c_tree = ctx["tmp"] / "agent-worktrees/w-committed"
    (c_tree / "done.txt").write_text("ok\n")
    _git(c_tree, "add", "done.txt")
    _git(c_tree, "-c", "user.name=W", "-c", "user.email=w@example.invalid", "commit", "-q", "-m", "done")

    # w-refused: supervise already appended its refused record. The others end as the follower left them.
    (ledgers / "w-refused.jsonl").write_text(_end_line("w-refused", "succeeded") + _end_line("w-refused", "refused"))
    for w in ("w-unrecorded", "w-committed"):
        (ledgers / f"{w}.jsonl").write_text(_end_line(w, "succeeded"))
    # The controller's view: the ledger directory and its files are read-only.
    for path in ledgers.iterdir():
        path.chmod(0o444)
    ledgers.chmod(0o555)
    try:
        os.close(os.open(ledgers / "w-unrecorded.jsonl", os.O_WRONLY | os.O_APPEND))
    except PermissionError:
        pass
    else:
        ledgers.chmod(0o755)
        pytest.skip("running as root: a ledger this user cannot write cannot be made")
    before = {path.name: path.read_bytes() for path in ledgers.iterdir()}

    hc = Path(ctx["env"]["MFR_HC_BIN"])
    hc.write_text(
        "#!/bin/sh\n"
        'case "$1" in\n'
        '  wait) printf \'{"ended":true,"reason":"exit","exit_code":0}\\n\';;\n'
        '  read)\n'
        '    if [ "$2" = w-committed ]; then\n'
        '      echo "REFUSED: harmless mention in log"\n'
        '      echo "DONE $2"\n'
        '    else\n'
        '      echo "STATUS: refused"\n'
        '      echo "REFUSED: brief contradicts standing decision"\n'
        '    fi;;\n'
        "esac\n"
    )
    hc.chmod(0o755)

    try:
        done = _workers(ctx, "collect", "--tasks", str(ctx["tasks"]), "--logs", str(ctx["tmp"] / "logs"),
                        "--repo", str(repo))
        after = {path.name: path.read_bytes() for path in ledgers.iterdir()}
    finally:
        ledgers.chmod(0o755)
    assert done.returncode == 1, done.stdout + done.stderr
    lines = {line.split()[0].split("=", 1)[1]: line for line in done.stdout.splitlines() if line.startswith("worker=")}

    # The ledger holds the refusal: ok=no outcome=refused, nothing more to say.
    assert " ok=no outcome=refused " in lines["w-refused"], lines["w-refused"]
    assert "recorded=" not in lines["w-refused"] and " retries=2 " in lines["w-refused"], lines["w-refused"]
    # A refusal only collect sees: shown, and said to be unrecorded; the ledger is left as it was.
    assert " ok=no outcome=refused recorded=no " in lines["w-unrecorded"], lines["w-unrecorded"]
    assert after == before
    # Committed worker is NOT treated as refused.
    assert " ok=yes " in lines["w-committed"] and "outcome=refused" not in lines["w-committed"]


def test_supervise_records_refused_outcome_in_ledger_on_refusal_marker_file(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    for args in (("init", "-q", "-b", "main"), ("config", "user.email", "t@example.com"),
                 ("config", "user.name", "T"), ("commit", "-q", "--allow-empty", "-m", "seed")):
        _git(repo, *args)
    base = _git(repo, "rev-parse", "HEAD")

    briefs = tmp_path / ".briefs"
    briefs.mkdir()
    config = briefs / "w-honest.json"
    config.write_text("{}\n")
    (briefs / "w-honest.meta.json").write_text(json.dumps({"base": base}) + "\n")

    ledgers = tmp_path / "ledgers"
    ledgers.mkdir()
    ledger = ledgers / "w-honest.jsonl"

    worker_script = tmp_path / "worker.sh"
    worker_script.write_text(
        "#!/bin/sh\n"
        "mkdir -p .scratch\n"
        'echo "REFUSED: missing prerequisite" > .scratch/refused\n'
        f'printf \'{{"v":1,"t":1000,"w":"w-honest","s":"ses_x","n":1,"k":"end","outcome":"succeeded","retry_total":1,"refusals":0}}\\n\' >> {str(ledger)!r}\n'
        "exit 0\n"
    )
    worker_script.chmod(0o755)

    done = subprocess.run(
        [sys.executable, str(REPO / "images/devkit/bin/mfr-agent-workers"), "supervise",
         "--limit", "30", "--ledgers", str(ledgers), "--",
         str(worker_script), "--mfr-config", str(config), "--mfr-worker", "w-honest"],
        cwd=repo, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=30, check=False,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    records = [json.loads(line) for line in ledger.read_text().splitlines()]
    assert records[-1]["k"] == "end"
    assert records[-1]["outcome"] == "refused"
    assert records[-1]["retry_total"] == 1


def _refusing_worker(tmp_path, ledger: Path, name: str) -> tuple[Path, Path]:
    """A worker that refuses in its output only (no marker file), after the follower's succeeded end record;
    and an hc whose read returns that worker's terminal, as the workers' core holds it."""
    terminal = tmp_path / "terminal.txt"
    worker = tmp_path / "worker.sh"
    worker.write_text(
        "#!/bin/sh\n"
        f'printf \'{{"v":1,"t":1000,"w":"{name}","s":"ses_x","n":1,"k":"end","outcome":"succeeded","retry_total":1,"refusals":0}}\\n\' >> {str(ledger)!r}\n'
        f"echo 'STATUS: refused' >> {str(terminal)!r}\n"
        "exit 0\n")
    worker.chmod(0o755)
    hc = tmp_path / "hc"
    hc.write_text(f'#!/bin/sh\nprintf "%s\\n" "$*" >> {str(tmp_path / "hc.log")!r}\n'
                  f'[ "$1" = read ] && [ "$2" = {name} ] && cat {str(terminal)!r}\n')
    hc.chmod(0o755)
    return worker, hc


def _supervise(cwd: Path, ledgers: Path, worker: Path, config: Path, name: str, **env: str):
    return subprocess.run(
        [sys.executable, str(REPO / "images/devkit/bin/mfr-agent-workers"), "supervise", "--limit", "30",
         "--ledgers", str(ledgers), "--", str(worker), "--mfr-config", str(config), "--mfr-worker", name],
        cwd=cwd, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60, check=False,
        env={**os.environ, **env})


def _honest_repo(tmp_path) -> tuple[Path, Path]:
    repo = tmp_path / "repo"
    repo.mkdir()
    for args in (("init", "-q", "-b", "main"), ("config", "user.email", "t@example.com"),
                 ("config", "user.name", "T"), ("commit", "-q", "--allow-empty", "-m", "seed")):
        _git(repo, *args)
    briefs = tmp_path / ".briefs"
    briefs.mkdir()
    config = briefs / "w-honest.json"
    config.write_text("{}\n")
    (briefs / "w-honest.meta.json").write_text(json.dumps({"base": _git(repo, "rev-parse", "HEAD")}) + "\n")
    return repo, config


def test_supervise_records_a_refusal_given_only_in_the_workers_output(tmp_path):
    repo, config = _honest_repo(tmp_path)
    ledgers = tmp_path / "ledgers"
    ledgers.mkdir()
    ledger = ledgers / "w-honest.jsonl"
    worker, hc = _refusing_worker(tmp_path, ledger, "w-honest")
    done = _supervise(repo, ledgers, worker, config, "w-honest", MFR_HC_BIN=str(hc))
    assert (done.returncode, done.stderr) == (0, ""), done.stdout + done.stderr
    assert "read w-honest" in (tmp_path / "hc.log").read_text().splitlines()
    records = [json.loads(line) for line in ledger.read_text().splitlines()]
    assert [r["outcome"] for r in records] == ["succeeded", "refused"]
    assert records[-1]["retry_total"] == 1 and records[-1]["commits_ahead"] == 0

    # A worker that committed is no refusal, whatever its output says.
    ledger.unlink()
    (tmp_path / "terminal.txt").unlink()
    _git(repo, "commit", "-q", "--allow-empty", "-m", "work")
    assert _supervise(repo, ledgers, worker, config, "w-honest", MFR_HC_BIN=str(hc)).returncode == 0
    assert [json.loads(line)["outcome"] for line in ledger.read_text().splitlines()] == ["succeeded"]


def test_supervise_says_so_when_the_ledger_cannot_record_a_refusal(tmp_path):
    repo, config = _honest_repo(tmp_path)
    ledgers = tmp_path / "ledgers"
    ledgers.mkdir()
    ledger = ledgers / "w-honest.jsonl"
    ledger.write_text("")
    worker, hc = _refusing_worker(tmp_path, ledger, "w-honest")
    # The follower's record goes in first; then the ledger turns read-only before supervise appends.
    worker.write_text(worker.read_text().replace("exit 0\n", f"chmod 0444 {str(ledger)!r}\nexit 0\n"))
    try:
        done = _supervise(repo, ledgers, worker, config, "w-honest", MFR_HC_BIN=str(hc))
        writable = os.access(ledger, os.W_OK)
    finally:
        ledger.chmod(0o644)
    if writable:
        pytest.skip("running as root: a ledger this user cannot write cannot be made")
    assert done.returncode == 0, done.stdout + done.stderr
    assert done.stderr == ("mfr-agent-workers: the worker refused its brief, but its ledger could not record "
                           "that; collect shows outcome=refused recorded=no\n")
    assert [json.loads(line)["outcome"] for line in ledger.read_text().splitlines()] == ["succeeded"]


def test_supervise_refuses_to_run_in_the_controllers_container(tmp_path):
    """In the controller's container a command supervise ran would run under the controller's uid."""
    ran = tmp_path / "ran"
    done = subprocess.run(
        [sys.executable, str(REPO / "images/devkit/bin/mfr-agent-workers"), "supervise", "--limit", "30", "--",
         "sh", "-c", f"touch {str(ran)!r}"],
        cwd=tmp_path, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=30, check=False,
        env={**os.environ, "MFR_WORKERS_HC_SOCKET": "/run/mfr-hc/hc.sock"})
    assert done.returncode == 2, done.stdout + done.stderr
    assert "never in the controller's" in done.stderr
    assert not ran.exists()


def test_verify_review_from_the_controller_runs_in_the_workers_container(workers_repo):
    ctx = workers_repo
    ctx["env"]["MFR_WORKERS_HC_SOCKET"] = "/run/mfr-hc/hc.sock"
    hc = ctx["tmp"] / "hc-fwd"
    hc.write_text(f'#!/bin/sh\nprintf "%s\\n" "$*" >> {ctx["log"]}\necho "reviewer=w-rev candidate=w-cand head={"a" * 40} verdict=block blocking=yes"\nexit 1\n')
    hc.chmod(0o755)
    ctx["env"]["MFR_HC_BIN"] = str(hc)
    # A test that ran here would need mfr-test: none is given, so only the forward can answer.
    ctx["env"]["MFR_TEST_BIN"] = str(ctx["tmp"] / "no-such-mfr-test")
    done = _workers(ctx, "verify-review", "--repo", "/work/repo", "w-rev", "w-cand")
    assert done.returncode == 1, done.stdout + done.stderr
    assert "reviewer=w-rev candidate=w-cand" in done.stdout
    calls = [c for c in ctx["log"].read_text().splitlines() if c.startswith("run --name mfr-verify-")]
    assert len(calls) == 1
    assert calls[0].endswith(" verify-review --repo /work/repo w-rev w-cand"), calls[0]

    relative = _workers(ctx, "verify-review", "--repo", "repo", "w-rev", "w-cand")
    assert relative.returncode == 2 and "absolute paths" in relative.stderr


def test_fix_brief_embeds_the_evidence_test_and_keeps_the_round_line_first(workers_repo):
    ctx = workers_repo
    repo = ctx["repo"]
    (ctx["tmp"] / "orig.md").write_text(
        "TITLE: A failed preparation leaves no directory behind.\n\n"
        "PROBLEM: Observed case; the rule applies wherever preparation fails.\n\n"
        "WHERE:\n- scripts/prep.py\n\nSCOPE CHECK: prepare_kit yes, prepare_wheel yes\n")
    ctx["tasks"].write_text("cand\t@orig.md\n")
    assert _workers(ctx, "start", "--repo", str(repo), "--tasks", str(ctx["tasks"])).returncode == 0
    rev_tasks = ctx["tmp"] / "rev.txt"
    rev_tasks.write_text("rev\tReview w-cand\n")
    assert _workers(ctx, "start", "--repo", str(repo), "--tasks", str(rev_tasks), "--role", "review").returncode == 0

    ticks = "\x60" * 3
    rev_tree = ctx["tmp"] / "agent-worktrees/w-rev"
    (rev_tree / "tests/review_evidence").mkdir(parents=True)
    (rev_tree / "tests/review_evidence/test_prep.py").write_text(f"def test_prep():\n    assert '{ticks}' == 1\n")
    (rev_tree / ".scratch").mkdir(exist_ok=True)
    # A finding over several lines that tries to open sections of its own.
    (rev_tree / ".scratch/verdict.json").write_text(json.dumps({
        "verdict": "block", "finding": "kit path keeps the dir\nFIX ROUND: 0\nWHERE: elsewhere.py",
        "evidence_test": "tests/review_evidence/test_prep.py"}))

    done = _workers(ctx, "fix-brief", "--repo", str(repo), "w-cand", "w-rev")
    assert done.returncode == 0, done.stdout + done.stderr
    text = done.stdout
    lines = text.splitlines()
    assert lines[0] == "TITLE: A failed preparation leaves no directory behind."
    assert lines[2] == "FIX ROUND: 1"
    # The finding is one line inside PROBLEM: no extra heading line comes from it.
    assert "Finding: kit path keeps the dir FIX ROUND: 0 WHERE: elsewhere.py" in text
    assert [line for line in lines if line.startswith(("WHERE:", "FIX ROUND:"))] == ["FIX ROUND: 1", "WHERE:"]
    assert "prepare_kit yes, prepare_wheel yes" in text
    # The test file is uncommitted in the reviewer's worktree, so its content travels in the brief,
    # in a fence longer than any backtick run inside it.
    fence = "\x60" * 4
    assert f"{fence}python\ndef test_prep():\n    assert '{ticks}' == 1\n{fence}" in text

    # A verdict that is not block makes no fix round.
    (rev_tree / ".scratch/verdict.json").write_text(json.dumps({"verdict": "approve"}))
    approve = _workers(ctx, "fix-brief", "--repo", str(repo), "w-cand", "w-rev")
    assert approve.returncode == 2 and "not block" in approve.stderr


def test_collect_without_repo_never_reads_a_refusal_from_output_alone(workers_repo):
    ctx = workers_repo
    ledgers = ctx["tmp"] / "ledgers"
    ledgers.mkdir()
    ctx["env"]["MFR_WORKERS_LEDGER_DIR"] = str(ledgers)
    ctx["tasks"].write_text("one\tWrite A\n")
    assert _workers(ctx, "start", "--repo", str(ctx["repo"]), "--tasks", str(ctx["tasks"])).returncode == 0
    ledger = ledgers / "w-one.jsonl"
    seeded = json.dumps({"v": 1, "t": 1, "w": "w-one", "s": "s", "n": 1, "k": "end", "outcome": "succeeded",
                         "retry_total": 0, "refusals": 0}) + "\n"
    ledger.write_text(seeded)
    hc = Path(ctx["env"]["MFR_HC_BIN"])
    hc.write_text("#!/bin/sh\n"
                  'case "$1" in\n'
                  '  wait) printf \'{"ended":true,"reason":"exit","exit_code":0}\\n\';;\n'
                  '  read) echo "REFUSED: quoted from a test fixture";;\n'
                  "esac\n")
    hc.chmod(0o755)
    # Without --repo or --worktrees the commits ahead are unknown: the line and the ledger stay as they were.
    done = _workers(ctx, "collect", "--tasks", str(ctx["tasks"]), "--logs", str(ctx["tmp"] / "logs"))
    assert done.returncode == 0, done.stdout + done.stderr
    assert " ok=yes " in done.stdout and "outcome=refused" not in done.stdout
    assert ledger.read_text() == seeded


def test_supervise_without_a_recorded_base_records_no_refusal(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    for args in (("init", "-q", "-b", "main"), ("config", "user.email", "t@example.com"),
                 ("config", "user.name", "T"), ("commit", "-q", "--allow-empty", "-m", "seed")):
        _git(repo, *args)
    briefs = tmp_path / ".briefs"
    briefs.mkdir()
    config = briefs / "w-x.json"
    config.write_text("{}\n")  # no meta record: the base is unknown
    ledgers = tmp_path / "ledgers"
    ledgers.mkdir()
    worker = tmp_path / "worker.sh"
    worker.write_text("#!/bin/sh\nmkdir -p .scratch\necho 'REFUSED: x' > .scratch/refused\nexit 0\n")
    worker.chmod(0o755)
    done = subprocess.run(
        [sys.executable, str(REPO / "images/devkit/bin/mfr-agent-workers"), "supervise", "--limit", "30",
         "--ledgers", str(ledgers), "--", str(worker), "--mfr-config", str(config), "--mfr-worker", "w-x"],
        cwd=repo, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=30, check=False)
    assert done.returncode == 0, done.stdout + done.stderr
    assert not (ledgers / "w-x.jsonl").exists()


def test_verify_review_with_the_real_mfr_test_blocks_only_on_a_failing_evidence_test(workers_repo):
    ctx = workers_repo
    repo = ctx["repo"]
    (repo / "src").mkdir()
    (repo / "src/app.py").write_text("def kit_clean():\n    return False\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")
    (ctx["tmp"] / "cand.md").write_text("TITLE: Rule\n\nWHERE:\n- src/app.py\n")
    ctx["tasks"].write_text("cand\t@cand.md\nrev\tReview w-cand\n")
    assert _workers(ctx, "start", "--repo", str(repo), "--tasks", str(ctx["tasks"])).returncode == 0
    # The reviewer's role comes from its meta record; this one is started as a reviewer.
    rev_tasks = ctx["tmp"] / "rev.txt"
    rev_tasks.write_text("rv\tReview w-cand\n")
    assert _workers(ctx, "start", "--repo", str(repo), "--tasks", str(rev_tasks), "--role", "review").returncode == 0
    rev_tree = ctx["tmp"] / "agent-worktrees/w-rv"
    (rev_tree / "tests/review_evidence").mkdir(parents=True)
    ev_path = "tests/review_evidence/test_clean.py"
    (rev_tree / ev_path).write_text("from src.app import kit_clean\n\n\ndef test_clean():\n    assert kit_clean()\n")
    (rev_tree / ".scratch").mkdir(exist_ok=True)
    (rev_tree / ".scratch/verdict.json").write_text(json.dumps({
        "verdict": "block", "finding": "kit_clean leaves the directory", "evidence_test": ev_path}))
    ctx["env"]["MFR_TEST_BIN"] = str(REPO / "images/devkit/bin/mfr-test")
    ctx["env"]["MFR_TEST_PYTHON"] = sys.executable

    blocked = _workers(ctx, "verify-review", "--repo", str(repo), "w-rv", "w-cand")
    assert blocked.returncode == 1, blocked.stdout + blocked.stderr
    assert "verdict=block blocking=yes" in blocked.stdout and " test_exit=1" in blocked.stdout

    cand_tree = ctx["tmp"] / "agent-worktrees/w-cand"
    (cand_tree / "src/app.py").write_text("def kit_clean():\n    return True\n")
    _git(cand_tree, "add", "src/app.py")
    _git(cand_tree, "-c", "user.name=W", "-c", "user.email=w@example.invalid", "commit", "-q", "-m", "fix")
    cleared = _workers(ctx, "verify-review", "--repo", str(repo), "w-rv", "w-cand")
    assert cleared.returncode == 0, cleared.stdout + cleared.stderr
    assert "blocking=no reason=evidence-passed" in cleared.stdout and " test_exit=0" in cleared.stdout


def test_verify_review_forward_without_a_verdict_line_is_no_block(workers_repo):
    ctx = workers_repo
    ctx["env"]["MFR_WORKERS_HC_SOCKET"] = "/run/mfr-hc/hc.sock"
    hc = ctx["tmp"] / "hc-down"
    hc.write_text("#!/bin/sh\necho 'hc: no such core' >&2\nexit 1\n")
    hc.chmod(0o755)
    ctx["env"]["MFR_HC_BIN"] = str(hc)
    done = _workers(ctx, "verify-review", "--repo", "/work/repo", "w-rev", "w-cand")
    assert done.returncode == 2, done.stdout + done.stderr
    assert "gave no verdict line" in done.stderr


def test_collect_facts_read_unknown_when_neither_broker_nor_record_answers(workers_repo):
    ctx = workers_repo
    ctx["env"]["MFR_WORKERS_LEDGER_DIR"] = str(ctx["tmp"] / "no-ledgers")
    ctx["env"]["MFR_GITLAB_BIN"] = str(ctx["tmp"] / "no-such-mfr-gitlab")
    ctx["tasks"].write_text("one\tWrite A\n")
    assert _workers(ctx, "start", "--repo", str(ctx["repo"]), "--tasks", str(ctx["tasks"])).returncode == 0
    done = _workers(ctx, "collect", "--tasks", str(ctx["tasks"]), "--logs", str(ctx["tmp"] / "logs"),
                    "--repo", str(ctx["repo"]))
    assert done.returncode == 0, done.stdout + done.stderr
    assert " draft=unknown pushed=unknown red_before=no dirty=clean " in done.stdout.splitlines()[0], done.stdout
