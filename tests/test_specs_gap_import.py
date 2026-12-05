"""Executable spec of the gap release import and its patch ledger (the third specs model).

The fixed model (main's script) must hold every property of each configuration
except the violations pinned as expected, and reach every witness; each Broken
flag reproduces a real past defect and must be caught by exactly the property
named for it (plus the consequences it declares). Model:
tests/specs/gap_import.py; checker: tests/specs/checker.py (its self-tests live
in tests/test_specs_publication.py); practice: tests/specs/__init__.py.
"""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import replace
from functools import cache
from pathlib import Path

import pytest

from tests.specs import gap_import
from tests.specs.checker import CRASH, Report, Step, check
from tests.specs.gap_import import (
    BROKEN,
    CONFIGS,
    EXACT,
    HIDDEN,
    INVARIANTS,
    NEAR,
    RECOVERABLE,
    TEXT,
    TRANSITIONS,
    broken_config,
    spec,
)

REPO = Path(__file__).resolve().parents[1]

# Distinct states and BFS depth of each fixed configuration. A change here
# is a change of the model: say why in the PR (a collapse hides behaviour).
EXPECTED = {
    "crash": (5426, 39),
    "operator": (3509, 34),
    "operator-stops": (5494, 39),
    "near-miss": (2371, 37),
    "stray": (2894, 31),
    "rework": (9566, 51),
    "stray-on-patch-path": (427, 31),
    "half-absorbed": (186, 30),
    "hidden-heading": (245, 35),
    "text-heading": (4181, 36),
}
# The expected violations on main and the last step of their shortest trace.
EXPECTED_TRACES = {
    ("text-heading", "NoPatchSilentlyLost"): (16, "R: summary: IMPORT READY"),
}


@cache
def _fixed(name: str) -> Report:  # one exploration per configuration and session
    return check(spec(CONFIGS[name]))


@pytest.mark.parametrize("name", sorted(CONFIGS))
def test_fixed_model_holds_every_property(name: str) -> None:
    report = _fixed(name)
    expected = dict(CONFIGS[name].expected)
    unexpected = {k: v for k, v in report.violations.items() if k not in expected}
    assert not unexpected, "\n".join(v.render() for v in unexpected.values())
    # A known violation on main stays pinned until it is fixed; then this
    # fails and the model and Config.expected change in the fix's PR.
    assert set(report.violations) == set(expected), f"expected violations {expected}"
    for prop in expected:
        trace = report.violations[prop].trace
        last = trace[-1] if trace else ""  # an unrecoverable initial state has no step
        assert (len(trace), last) == EXPECTED_TRACES[(name, prop)], report.violations[prop].render()
    assert not report.missed, f"witnesses never reached: {sorted(report.missed)}"
    assert (report.states, report.depth) == EXPECTED[name], report.summary()


@pytest.mark.parametrize("flag", sorted(BROKEN))
def test_broken_flag_is_caught_by_its_named_property(flag: str) -> None:
    expected = BROKEN[flag]
    assert not CONFIGS[expected.config].expected  # nothing else can explain a violation there
    report = check(spec(broken_config(flag)))
    assert set(report.violations) == {expected.catches, *expected.consequences}, report.summary()
    # A consequence is a step invariant violated on the same edge as the named property.
    for name in expected.consequences:
        assert name in TRANSITIONS and report.violations[name].trace == report.violations[expected.catches].trace
    # The same properties hold without the flag in the same configuration.
    assert not set(report.violations) & set(_fixed(expected.config).violations)


def test_every_property_is_checked_by_some_configuration() -> None:
    names = set(INVARIANTS) | set(TRANSITIONS) | set(RECOVERABLE)
    assert {n for cfg in CONFIGS.values() for n in names if n not in cfg.skip} == names
    caught = {b.catches for b in BROKEN.values()} | {c for b in BROKEN.values() for c in b.consequences}
    assert caught <= names and {b.config for b in BROKEN.values()} <= set(CONFIGS)


def _edges(name: str) -> list[tuple[gap_import.State, Step[gap_import.State]]]:
    cfg = CONFIGS[name]
    seen = list(gap_import.initial(cfg))
    index = set(seen)
    edges = []
    for state in seen:
        for step in gap_import.successors(cfg, state):
            edges.append((state, step))
            if step.target not in index:
                index.add(step.target)
                seen.append(step.target)
    return edges


def test_every_write_has_a_crash_successor() -> None:
    # A crash at a step: after the write before it.
    pcs = {step.label.removeprefix("R: crash at ") for _, step in _edges("crash") if step.kind == CRASH}
    assert pcs == {"s0.abort", "s0.detach", "s4.commit", "s6.commit", "s0.branch", "s0.mark", "s0.files", "s1", "s3", "s4", "s5", "s5.commit", "s6",
                   "s6.rec", "s6.abort", "s6.aside", "s6.note", "s7", "s7.mark", "s7.ready"}


def test_the_rerun_paths_after_import_ready_are_reachable() -> None:
    labels = {step.label for _, step in _edges("crash")}
    assert "R: unchanged since IMPORT READY: IMPORT READY" in labels  # the no-op
    assert "R: remove the marker" in labels  # the rebuild after origin/main moved or $R was removed


# --- the ledger heading forms against the code -------------------------------------

SHA = "a" * 40
OTHER = "b" * 40
HEADINGS = {
    f"## GL#7 {SHA}": EXACT,
    f"##GL#7 {SHA}": NEAR,
    f" ## GL#7 {SHA}": NEAR,
    f"\t## GL#7 {SHA}": NEAR,
    f"\xa0## GL#7 {SHA}": NEAR,
    f"\x1c## GL#7 {SHA}": NEAR,
    f"### GL#7 {SHA}": NEAR,
    f"##\tGL#7 {SHA}": NEAR,
    f"## GL#7 {SHA}\r": NEAR,
    f"## gl#7 {SHA}": NEAR,
    f"# GL#7 {SHA}": HIDDEN,
    f"#GL#7 {SHA}": HIDDEN,
    f"GL#7 {SHA}": TEXT,
}


def _ledgers(line: str, sha: str, other: str) -> list[tuple[bytes, int]]:
    """The line as the first heading, and after an exact one: each ledger
    with the number of the line under test."""
    line = line.replace(SHA, sha)
    first = f"# Gap patches\n\n{line}\n- path: a.txt\n"
    second = f"# Gap patches\n\n## GL#1 {other}\n- path: b.txt\n{line}\n- path: a.txt\n"
    return [(first.encode(), 3), (second.encode(), 5)]


def _step_3(form: str, lineno: int) -> str | None:
    """What the model's step 3 refuses for the form at that line (the line
    and the rule), or None: EXACT is a heading, TEXT after an exact heading
    is text."""
    if form in (NEAR, HIDDEN):
        return f"{lineno} heading"
    if form == TEXT and lineno == 3:  # its path line comes before any heading
        return f"{lineno + 1} path"
    return None


def _script_awk(pattern: str) -> str:
    text = (REPO / "scripts/gap/import_release.sh").read_text(encoding="utf-8")
    found = re.search(pattern, text, re.DOTALL)
    assert found, pattern
    return found.group("prog")


def test_ledger_heading_forms_match_the_import(tmp_path: Path) -> None:
    check_prog = _script_awk(r"bad=\$\(awk '(?P<prog>.*?)' \"\$WORK/patches\.before\"\)")
    list_prog = _script_awk(r"awk '(?P<prog>/\^## / \{ print \$2, \$3 \})' \"\$WORK/patches\.before\"")
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LC_ALL": "C"}
    for line, form in HEADINGS.items():
        for text, lineno in _ledgers(line, SHA, OTHER):
            ledger = tmp_path / "patches.md"
            ledger.write_bytes(text)
            refused = subprocess.run(["awk", check_prog, str(ledger)], env=env, capture_output=True,
                                     check=True).stdout.decode("latin-1").strip()
            listed = subprocess.run(["awk", list_prog, str(ledger)], env=env, capture_output=True,
                                    check=True).stdout.decode("latin-1").split()
            assert (refused or None) == _step_3(form, lineno), (repr(line), lineno, refused)
            if not refused:
                assert (listed[-2:] == ["GL#7", SHA]) == (form == EXACT), (repr(line), lineno, listed)


def _git(repo: Path, *args: str) -> str:
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(repo), "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@example.invalid"}
    return subprocess.run(["git", *args], cwd=repo, env=env, capture_output=True, text=True, check=True).stdout


def test_ledger_heading_forms_match_the_gap_release_proof(tmp_path: Path) -> None:
    # The gap release pack and verify read the same ledger (verify_ledger_proof):
    # step 3's refusals stop them too, and a text line after an exact heading
    # leaves its patch's change to the content proof, as at step 7.
    from scripts.gap import release

    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    for name in ("a.txt", "b.txt"):
        (repo / name).write_text("upstream\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "release")
    base = _git(repo, "rev-parse", "HEAD").strip()
    tips = []
    for name in ("a.txt", "b.txt"):  # the patch under test, then the one ledgered before it
        (repo / name).write_text("gap\n")
        _git(repo, "commit", "-q", "-am", f"gap patch to {name}")
        tips.append(_git(repo, "rev-parse", "HEAD").strip())
    for line, form in HEADINGS.items():
        for (text, lineno), tip in zip(_ledgers(line, tips[0], tips[1]), tips, strict=True):
            _git(repo, "checkout", "-q", "--detach", tip)
            (repo / "gap").mkdir(exist_ok=True)
            (repo / "gap/patches.md").write_bytes(text)
            _git(repo, "add", "-A")
            _git(repo, "commit", "-q", "-m", "ledger")
            target = _git(repo, "rev-parse", "HEAD").strip()
            refused = _step_3(form, lineno)
            expected = (None if form == EXACT
                        else "upstream-owned content differs" if refused is None
                        else f"line {refused.split()[0]} is not a ledger heading" if refused.endswith("heading")
                        else f"line {refused.split()[0]} lists a path before the first ledger heading")
            try:
                release.verify_ledger_proof(repo, base, target)
            except release.ReleaseStop as stop:
                assert expected is not None and expected in str(stop), (repr(line), lineno, stop)
            else:
                assert expected is None, (repr(line), lineno)


# --- sensitivity probes (not past defects) ---------------------------------------------


def _without_witnesses(name: str) -> gap_import.Config:
    return replace(CONFIGS[name], witnesses=())


def _rewrite(monkeypatch: pytest.MonkeyPatch, change) -> None:
    original = gap_import.run_steps

    def steps(cfg, s):
        for step in original(cfg, s):
            yield change(s, step)

    monkeypatch.setattr(gap_import, "run_steps", steps)


def test_step_7_is_load_bearing(monkeypatch: pytest.MonkeyPatch) -> None:
    # Without the path proof, the content proof still stops an unledgered
    # change on its own path; without both, it reaches IMPORT READY.
    monkeypatch.setattr(gap_import, "drift", lambda s, t: gap_import.ledger_paths(s, s.branch.ledger))
    report = check(spec(_without_witnesses("stray")))
    assert not report.violations, report.summary()
    monkeypatch.setattr(gap_import, "replays_to_tree", lambda s, b: True)
    report = check(spec(_without_witnesses("stray")))
    assert set(report.violations) == {"ReadyTreeIsUpstreamPlusReapplied"}, report.summary()


def test_a_set_aside_patch_recorded_as_reapplied_is_caught(monkeypatch: pytest.MonkeyPatch) -> None:
    def misrecord(s, step):
        if "set aside" in step.label and step.target.files is not None:
            files = step.target.files
            lines = files.lines[:-1] + (("reapplied", files.lines[-1][1]),)
            return Step(step.label, step.target._replace(files=files._replace(lines=lines)), step.kind)
        return step

    _rewrite(monkeypatch, misrecord)
    report = check(spec(_without_witnesses("crash")))
    # Step 7 then stops on the re-appended section: the import never converges.
    assert set(report.violations) == {"SetAsideNeverReportedApplied", "ImportConverges"}, report.summary()


def test_a_missing_issue_note_is_caught(monkeypatch: pytest.MonkeyPatch) -> None:
    # The note is what a merged import keeps of a set-aside patch.
    def drop_note(s, step):
        if step.label.startswith("R: write the issue note"):
            return Step(step.label, step.target._replace(files=s.files), step.kind)
        return step

    _rewrite(monkeypatch, drop_note)
    assert set(check(spec(_without_witnesses("crash"))).violations) == {"NoPatchSilentlyLost"}
    rework = check(spec(replace(_without_witnesses("rework"), skip=frozenset({"NoPatchSilentlyLost"}))))
    assert set(rework.violations) == {"MainAccountsForEveryPatch"}, rework.summary()


def test_the_no_op_test_is_load_bearing(monkeypatch: pytest.MonkeyPatch) -> None:
    # Never a no-op: a rerun on a standing IMPORT READY rebuilds it.
    monkeypatch.setattr(gap_import, "unchanged_since_ready", lambda s: False)
    assert set(check(spec(_without_witnesses("crash"))).violations) == {"RerunAfterReadyChangesNothing"}
    # A no-op that ignores origin/main: a moved main keeps a stale IMPORT READY forever.
    monkeypatch.setattr(gap_import, "unchanged_since_ready", lambda s: s.files is not None and s.files.done)
    report = check(spec(_without_witnesses("crash")))
    assert set(report.violations) == {"ImportConverges"}, report.summary()


def test_resuming_instead_of_resetting_breaks_the_order(monkeypatch: pytest.MonkeyPatch) -> None:
    # Step 0 deletes the script's own branch; a rerun that kept it and went
    # on from step 3 would set patches aside on top of the merge.
    def resume(s, step):
        if s.branch is not None and len(s.branch.commits) > 6:  # bound the probe
            return step
        if step.label == "R: delete the script's branch":
            return Step(step.label, step.target._replace(branch=s.branch), step.kind)
        if step.label.startswith("R: parse the ledger") and s.branch is not None:
            return Step(step.label, step.target._replace(branch=s.branch), step.kind)
        return step

    _rewrite(monkeypatch, resume)
    small = replace(_without_witnesses("crash"), patches=1, fates=(gap_import.APPLIES,), main_moves=0,
                    drop_files=False, leave=False)
    report = check(spec(small))
    assert set(report.violations) == {"GapPatchesFollowTheMerge"}, report.summary()


def test_the_specs_stay_fast() -> None:
    reports = [_fixed(name) for name in CONFIGS] + [check(spec(broken_config(f))) for f in BROKEN]
    # The budget is the search's size, not its time: a state-space blow-up fails it on any machine,
    # and a slow CI runner does not (about twice today's transitions).
    assert sum(r.transitions for r in reports) < 200_000, [r.summary() for r in reports]


def test_a_wide_patch_converges_with_every_other_fate():
    """Control for the half-absorbed configuration: the same wide patch with
    every other fate converges too, so the second path's bookkeeping holds
    whatever the fate."""
    report = check(spec(gap_import.Config("wide-control", patches=1, wide=frozenset({0}))))
    assert not report.violations and not report.missed, report.summary()
