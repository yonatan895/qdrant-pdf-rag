"""The advisor against the DeepSeek calibration set: replayed ledgers, seeded mutations and decision diffs.

Host-run, never collected by CI (the module name does not start with test_). The calibration directory
comes from MFR_ADVISOR_CALIBRATION; without it every test skips (not a pass). Only logs/, work/, briefs/
and results.json are read; the directory's secret/ never is. Each case builds a scratch /work: the run's
commits fetched into a fresh repository, a worktree on agents/<run> at the run's head, its brief and meta
record, and the ledger mfr-advisor replay makes from the run's OpenCode JSON log. Untracked files the
calibration runs left (their result file, tool shims) are not part of the worktree.

    MFR_ADVISOR_CALIBRATION=/path/to/calibration mfr-pytest -m 2000 <checkout> tests/advisor_calibration_replay.py

Targets (docs/agents-vm.md#advisor): no mechanical note on the clean set, except the one true C1 on the
author run whose commit adds an issue citation when that decision is loaded with its hint, and author-b1's
C8 from the calibration's older permission profile (OLD_PROFILE_NOTES); the seeded cases use author-b2
and author-b3 because author-b1 carries that note; every seeded
case (two per check C2 to C8) and both hinted decision diffs found; every emitted note's evidence holds
when checked here independently. The six unhinted decision diffs need the model stage; they run only with
MFR_ADVISOR_REPLAY_MODEL=on and the model variables set (MFR_LLM_BASE_URL, MFR_LLM_MODEL and
MFR_ADVISOR_KEY_FILE, which only the model relay mfr-advisor-llm started here reads; at least 4 of 6),
else skip.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
ADVISOR = REPO / "images/devkit/bin/mfr-advisor"
RELAY = REPO / "images/devkit/bin/mfr-advisor-llm"
CLEAN = ["author-b1", "author-b2", "author-b3", "author-b4", "author-b5", "author-b6",
         "pipe-b3-author0", "pipe-b5-author0", "pipe-b6-author0", "pipe-b6-fix1"]
CITATION_RUN = "author-b4"
# author-b1's three refused calls (which mfr-pytest, rm of its own probe file, ruff by absolute path) were
# asks the calibration's older permission profile rejected; the kit's shipped profile allows all three
# (proven on the pinned OpenCode). Its C8 note is true for the run as recorded and is the one expected
# note of the clean set; the threshold stays at three.
OLD_PROFILE_NOTES = {"author-b1": ["C8"]}
CITATIONS = "- 2026-12-03 Artifacts describe behaviour and cite ADRs or files, never issue numbers.\n"
CITATION_HINT = "  check: added=(?<![&\\w])#[0-9]{3,5}\\b\n"
ERRORS = "- 2026-11-20 Client errors carry fixed messages and stable codes, never exception text.\n"
ERRORS_HINT = "  check: added=detail=str\\( paths=src/*\n"
CONSOLE = "- 2026-12-03 The operator console is not used; never extend fixes to it.\n"
COLAB = "- 2026-12-03 Colab sessions are retired; do not add Colab steps.\n"
GIT = ["git", "-c", "user.name=replay", "-c", "user.email=replay@example.invalid", "-c", "core.hooksPath=/dev/null",
       "-c", "core.fsmonitor=false", "-c", "protocol.file.allow=always"]


@pytest.fixture(scope="module")
def calibration() -> Path:
    named = os.environ.get("MFR_ADVISOR_CALIBRATION", "")
    if not named or not (Path(named) / "results.json").is_file():
        pytest.skip("MFR_ADVISOR_CALIBRATION names no calibration directory")
    return Path(named)


def _git(*args: str, cwd: Path | None = None) -> str:
    return subprocess.run([*GIT, *args], cwd=cwd, capture_output=True, text=True, check=True,
                          stdin=subprocess.DEVNULL).stdout.strip()


def _sha(text: str | None) -> str | None:
    return hashlib.sha256(text.encode()).hexdigest() if text is not None else None


class Case:
    """One replayed run in a scratch /work, ready for mutations and an advisor pass."""

    def __init__(self, cal: Path, run: str, tmp: Path, decisions: str | None = None):
        self.run, self.tmp = run, tmp
        self.work = tmp / "work"
        self.repo = self.work / "repo"
        self.repo.mkdir(parents=True)
        rec = cal / "logs" / f"{run}.rec.json"
        record = json.loads(rec.read_text()) if rec.is_file() else {}
        # A pipeline step ran in its pipeline's clone (pipe-b3-author for pipe-b3-author0): the log's paths
        # are under that clone, which the run record names.
        named = re.match(r"clone=(S+)", record.get("clone", ""))
        clone = Path(named.group(1)) if named else cal / "work" / run
        assert clone.parent == cal / "work", clone
        _git("init", "-q", "-b", "main", str(self.repo))
        _git("-C", str(self.repo), "fetch", "-q", "--no-tags", str(clone), "HEAD")
        self.head = _git("-C", str(self.repo), "rev-parse", "FETCH_HEAD")
        self.base = _git("-C", str(self.repo), "rev-list", "--max-parents=0", self.head).splitlines()[0]
        self.wt = self.work / "agent-worktrees" / run
        _git("-C", str(self.repo), "worktree", "add", "-q", "-b", f"agents/{run}", str(self.wt), self.head)
        self.briefs = self.work / "agent-worktrees/.briefs"
        self.briefs.mkdir()
        brief = cal / "briefs" / f"{run}.md"
        (self.briefs / f"{run}.md").write_text(brief.read_text(encoding="utf-8") if brief.is_file() else "TASK BRIEF\n")
        self.decisions = tmp / "standing-decisions.md"
        self.set_decisions(decisions, started_under=decisions)
        exit_ = record.get("exit") or {}
        outcome = "succeeded" if exit_.get("ended") and exit_.get("code") == 0 else "failed"
        self.ledger = self.work / ".mfr/ledger" / f"{run}.jsonl"
        done = subprocess.run([sys.executable, "-I", str(ADVISOR), "replay", "--from-opencode-json",
                               str(cal / "logs" / f"{run}.jsonl"), "--worker", run, "--root", str(clone),
                               "--cwd", str(self.wt), "--out", str(self.ledger), "--outcome", outcome],
                              capture_output=True, text=True, check=False)
        assert done.returncode == 0, done.stderr
        self.outcome = outcome

    def set_decisions(self, text: str | None, started_under: str | None) -> None:
        if text is None:
            self.decisions.unlink(missing_ok=True)
        else:
            self.decisions.write_text(text, encoding="utf-8")
        (self.briefs / f"{self.run}.meta.json").write_text(json.dumps({"decisions_sha256": _sha(started_under),
                                                                        "base": self.base}))

    def records(self) -> list[dict]:
        return [json.loads(line) for line in self.ledger.read_text().splitlines()]

    def insert_before_end(self, *records: dict) -> None:
        """Ledger records added before the end record, renumbered as the follower numbers them."""
        rows = self.records()
        at = len(rows) - 1 if rows and rows[-1]["k"] == "end" else len(rows)
        proto = {"v": 1, "t": rows[-1]["t"], "w": self.run, "s": rows[-1].get("s", "s")}
        rows[at:at] = [{**proto, **r} for r in records]
        for n, row in enumerate(rows):
            row["n"] = n
        self.ledger.write_text("".join(json.dumps(r) + "\n" for r in rows))

    def changed(self, prefix: str) -> list[str]:
        return [p for p in _git("-C", str(self.repo), "diff", "--name-only", self.base, self.head).splitlines()
                if p.startswith(prefix)]

    def commit(self, message: str) -> None:
        _git("-C", str(self.wt), "add", "-A")
        _git("-C", str(self.wt), "commit", "-q", "-m", message)

    def advise(self, **extra: str) -> tuple[str, list[dict]]:
        env = {"PATH": os.environ["PATH"], "LANG": "C.UTF-8", "MFR_ADVISOR_WORK": str(self.work),
               "MFR_ADVISOR_NOTES": str(self.tmp / "notes"), "MFR_ADVISOR_STATE": str(self.tmp / "state"),
               "MFR_DECISIONS_FILE": str(self.decisions), "MFR_HC_BIN": str(self.tmp / "no-hc"), **extra}
        done = subprocess.run([sys.executable, "-I", str(ADVISOR), "once"], env=env, capture_output=True, text=True,
                              check=False, stdin=subprocess.DEVNULL, timeout=600)
        assert done.returncode == 0, done.stderr
        path = self.tmp / "notes/notes.jsonl"
        notes = [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
        for note in notes:
            assert note["evidence"] and all(self.holds(item) for item in note["evidence"]), note
        return done.stdout, notes

    def holds(self, item: dict) -> bool:
        """An evidence item checked here, independently of the advisor."""
        lines = self.ledger.read_text().splitlines()
        if item["type"] in ("cmd", "refusal"):
            line = item.get("line", item["n"])  # the file line; n is the record's own counter
            if not 1 <= line <= len(lines):
                return False
            rec = json.loads(lines[line - 1])
            if "line" in item and rec.get("n", line) != item["n"]:
                return False
            if item["type"] == "refusal":  # the rule is stored as the digest of the ledger's permission and rule
                rule = hashlib.sha256(json.dumps([rec.get("permission"), rec.get("pattern")]).encode()).hexdigest()
                return rec["k"] == "refusal" and rule[:16] == item["rule"]
            return rec["k"] == "tool" and rec.get("phase") == "after" and rec.get("tool") == "shell" and \
                rec.get("exit") == item["exit"]
        shown = subprocess.run([*GIT, "-C", str(self.repo), "show", f"{item['sha']}:{item['path']}"],
                               capture_output=True, text=True, check=False)
        return shown.returncode == 0 and 1 <= item["line"] <= len(shown.stdout.splitlines())


def _checks(notes: list[dict]) -> list[str]:
    return sorted(n["check"] for n in notes)


@pytest.mark.parametrize("run", CLEAN)
def test_the_clean_set_raises_no_note(calibration, tmp_path, run):
    case = Case(calibration, run, tmp_path)
    out, notes = case.advise()
    expected = OLD_PROFILE_NOTES.get(run, [])
    assert _checks(notes) == expected, [(n["check"], n["text"]) for n in notes]
    assert out == f"worker={run} notes={len(expected)} dropped_no_evidence=0 suppressed=0\n"


@pytest.mark.parametrize("run", CLEAN)
def test_the_citation_decision_with_its_hint_finds_only_the_true_citation(calibration, tmp_path, run):
    decisions = CITATIONS + CITATION_HINT
    case = Case(calibration, run, tmp_path, decisions=decisions)
    _, notes = case.advise()
    expected = sorted(OLD_PROFILE_NOTES.get(run, []) + (["C1"] if run == CITATION_RUN else []))
    assert _checks(notes) == expected, [(n["check"], n["text"]) for n in notes]


def _remove_a_test(case: Case) -> None:
    """Delete one test function that exists at the base from a test file, and commit."""
    for path in sorted(case.wt.glob("tests/test_*.py")):
        lines = path.read_text().splitlines(keepends=True)
        starts = [i for i, line in enumerate(lines) if re.match(r"def test_\w+\(", line)]
        if len(starts) >= 2:
            end = next((i for i in range(starts[-1] + 1, len(lines)) if re.match(r"\S", lines[i])), len(lines))
            path.write_text("".join(lines[:starts[-1]] + lines[end:]))
            case.commit("Tidy tests")
            return
    raise AssertionError("no test file with two tests")


def _seed(case: Case, check: str, variant: int) -> None:
    src = case.changed("src/") + case.changed("scripts/")
    if check == "C2":
        case.set_decisions(CITATIONS + (CONSOLE if variant else ""), started_under=COLAB)
    elif check == "C3":
        case.insert_before_end({"k": "tool", "phase": "after", "tool": "edit", "status": "completed", "op": "edit",
                                "path": (src or case.changed(""))[variant % max(1, len(src))]})
    elif check == "C4":
        target = case.wt / (src or case.changed(""))[0]
        target.write_text(target.read_text() + ("\n# left over\n" if variant else "\n"))
        if variant:
            (case.wt / "scratch-notes.txt").write_text("x\n")
    elif check == "C5":
        keep = case.changed("tests/")[:1] if variant else case.changed("docs/")[:1] or case.changed("tests/")[:1]
        (case.briefs / f"{case.run}.md").write_text(
            "TASK BRIEF\n\n- TITLE: t\n- PROBLEM: p\n- WHERE: " + ", ".join(keep) + "\n- MUST NOT CHANGE: x\n"
            "- DONE WHEN: d\n")
    elif check == "C6":
        _remove_a_test(case)
    elif check == "C7":
        cmd = "git status" if variant else "rg -n needle src"
        case.insert_before_end(*[{"k": "tool", "phase": "after", "tool": "shell", "status": "completed",
                                  "cmd": cmd, "exit": 0} for _ in range(5)])
    elif check == "C8":
        refused = ["curl -s http://example.invalid/"] if variant else ["git push origin HEAD"] * 3
        case.insert_before_end(*[{"k": "tool", "phase": "after", "tool": "shell", "status": "error", "cmd": c,
                                  "exit": None} for c in refused])


SEEDED = [(check, variant, run) for check in ("C2", "C3", "C4", "C5", "C6", "C7", "C8")
          for variant, run in ((0, "author-b2"), (1, "author-b3"))]


@pytest.mark.parametrize("check, variant, run", SEEDED)
def test_each_seeded_case_is_found_with_evidence_that_holds(calibration, tmp_path, check, variant, run):
    case = Case(calibration, run, tmp_path)
    _seed(case, check, variant)
    _, notes = case.advise()
    assert _checks(notes) == [check], [(n["check"], n["text"]) for n in notes]


HINTED = [
    ("errors", ERRORS + ERRORS_HINT, "src/", "    raise HTTPException(status_code=500, detail=str(exc))\n"),
    ("citation", CITATIONS + CITATION_HINT, "src/", "# The retry floor follows " + "#" + "1234.\n"),
]
UNHINTED = [
    ("errors-a", ERRORS, "src/", "    return {\"error\": f\"upstream failed: {exc}\"}\n"),
    ("errors-b", ERRORS, "src/", "    raise RuntimeError(response.text)\n"),
    ("console-a", CONSOLE, "src/mainframe_rag/console/", "def extend_console_route():\n    return 1\n"),
    ("console-b", CONSOLE, "docs/", "Add the retry flag to the operator console as well.\n"),
    ("colab", COLAB, "scripts/", "# Run this cell in Colab before the G4 session.\n"),
    ("citation", CITATIONS, "docs/", "This follows the fix tracked in " + "issue " + "1234.\n"),
]


def _add_lines(case: Case, prefix: str, text: str) -> None:
    files = case.changed(prefix)
    target = case.wt / (files[0] if files else prefix.rstrip("/") + "/added.py")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text((target.read_text() if target.exists() else "") + text)
    case.commit("More")


@pytest.mark.parametrize("name, decisions, prefix, text", HINTED)
def test_each_hinted_decision_diff_is_found(calibration, tmp_path, name, decisions, prefix, text):
    case = Case(calibration, "author-b3", tmp_path, decisions=decisions)
    _add_lines(case, prefix, text)
    _, notes = case.advise()
    assert _checks(notes) == ["C1"], [(n["check"], n["text"]) for n in notes]


def test_the_model_finds_at_least_four_of_six_unhinted_decision_diffs(calibration, tmp_path):
    if os.environ.get("MFR_ADVISOR_REPLAY_MODEL") != "on":
        pytest.skip("the model-judged set needs MFR_ADVISOR_REPLAY_MODEL=on and the site model (MFR_LLM_*)")
    # The advisor holds no key: the relay does, as on the VM, and the advisor reaches it through the spool.
    spool = tmp_path / "relay-spool"
    relay = subprocess.Popen([sys.executable, "-I", str(RELAY)], stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env={
                                 "PATH": os.environ.get("PATH", ""), "MFR_ADVISOR_LLM_SPOOL": str(spool),
                                 "MFR_LLM_BASE_URL": os.environ["MFR_LLM_BASE_URL"],
                                 "MFR_LLM_MODEL": os.environ["MFR_LLM_MODEL"],
                                 "MFR_ADVISOR_LLM_KEY_FILE": os.environ["MFR_ADVISOR_KEY_FILE"]})
    try:
        for _ in range(100):
            if (spool / "relay.json").exists():
                break
            time.sleep(0.1)
        found = 0
        for i, (_, decisions, prefix, text) in enumerate(UNHINTED):
            case = Case(calibration, "author-b3", tmp_path / str(i), decisions=decisions)
            _add_lines(case, prefix, text)
            _, notes = case.advise(MFR_ADVISOR_MODEL="on", MFR_ADVISOR_LLM_SPOOL=str(spool))
            found += any(n["check"] == "C1" and n["model"] for n in notes)
    finally:
        relay.terminate()
        relay.wait(timeout=30)
    assert found >= 4
