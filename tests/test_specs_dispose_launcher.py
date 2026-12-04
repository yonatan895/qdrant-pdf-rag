"""Executable spec of the site data-disposal launcher (the fifth specs model).

The fixed model (main's launcher) must hold every property of each
configuration except the violations pinned as expected, and reach every
witness; each Broken flag reproduces a real past defect and must be caught by
exactly the property named for it. Model: tests/specs/dispose_launcher.py;
checker: tests/specs/checker.py (its self-tests live in
tests/test_specs_publication.py); practice: tests/specs/__init__.py.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from functools import cache
from typing import Any

import pytest

from tests.specs import dispose_launcher
from tests.specs.checker import CRASH, ENV, STEP, Report, check
from tests.specs.dispose_launcher import (
    BODY,
    BROKEN,
    CONFIGS,
    FINISH,
    INVARIANTS,
    RECOVERABLE,
    TRANSITIONS,
    broken_config,
    spec,
)

# Distinct states and BFS depth of each fixed configuration. A change here
# is a change of the model: say why in the PR (a collapse hides behaviour).
EXPECTED = {
    "core": (3841, 38),
    "publish": (30951, 47),
    "hand-scale": (6634, 41),
    "template-edit": (9724, 48),
    "restore-race": (19460, 48),
    "scale-before-start": (10524, 42),
    "deploy-during-job": (11570, 42),
    "two-launchers": (4377, 49),
    "two-launchers-jobs": (4377, 49),
}
# The expected violations on main and the last step of their shortest trace.
EXPECTED_TRACES: dict[tuple[str, str], tuple[int, str]] = {
    ("restore-race", "ReadersStoppedWhileJobMayDelete"): (12, "L: Job started (patch conditional on its uid)"),
    ("deploy-during-job", "ReadersStoppedWhileJobMayDelete"): (12, "E: deploy.sh of another release"),
    ("deploy-during-job", "NoUnawareReaderWhileJobRuns"): (11, "kube: agent rolls out on O"),
    ("two-launchers", "ReadersStoppedWhileJobMayDelete"): (31, "L1: Job started (patch conditional on its uid)"),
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
        assert (len(trace), trace[-1]) == EXPECTED_TRACES[(name, prop)], report.violations[prop].render()
    assert not report.missed, f"witnesses never reached: {sorted(report.missed)}"
    assert (report.states, report.depth) == EXPECTED[name], report.summary()


@pytest.mark.parametrize("flag", sorted(BROKEN))
def test_broken_flag_is_caught_by_its_named_property(flag: str) -> None:
    expected = BROKEN[flag]
    assert not CONFIGS[expected.config].expected  # nothing else can explain a violation there
    report = check(spec(broken_config(flag)))
    assert set(report.violations) == {expected.catches, *expected.consequences}, report.summary()
    assert not set(report.violations) & set(_fixed(expected.config).violations)


def test_every_property_is_checked_by_some_configuration() -> None:
    names = set(INVARIANTS) | set(TRANSITIONS) | set(RECOVERABLE)
    checked = set()
    for cfg in CONFIGS.values():
        s = spec(cfg)
        checked |= set(s.invariants) | set(s.transition_invariants) | set(s.recoverable)
    assert checked == names
    caught = {b.catches for b in BROKEN.values()} | {c for b in BROKEN.values() for c in b.consequences}
    assert caught <= names and {b.config for b in BROKEN.values()} <= set(CONFIGS)


def _reachable(name: str) -> list[dispose_launcher.State]:
    cfg = CONFIGS[name]
    seen = [dispose_launcher.initial(cfg)]
    index = set(seen)
    for state in seen:
        for step in dispose_launcher.successors(cfg, state):
            if step.target not in index:
                index.add(step.target)
                seen.append(step.target)
    return seen


BOUNDS = {"drain": "fault: L agent pods still present after the bound", "watch": "fault: L Job wait times out"}


def test_every_launcher_step_can_be_killed_and_every_wait_is_bounded() -> None:
    cfg = CONFIGS["core"]
    killed, pcs, waited = set(), set(), set()
    for state in _reachable("core"):
        run = state.runs[0]
        if run is None:
            continue
        pcs.add(run.pc)
        steps = list(dispose_launcher.successors(cfg, state))
        killed |= {st.label.removeprefix("L: killed at ") for st in steps if st.kind == CRASH and
                   st.label.startswith("L: killed at ")}
        if not any(st.kind == STEP and st.label.startswith("L: ") for st in steps):
            # Only the drain and the Job wait block on others; each ends by its bound.
            assert run.pc in BOUNDS and BOUNDS[run.pc] in {st.label for st in steps}, (run.pc, state)
            waited.add(run.pc)
    assert killed == pcs == set(BODY) | set(FINISH)
    assert waited == set(BOUNDS)


def test_signals_take_the_restore_path_and_are_ignored_inside_it() -> None:
    cfg = CONFIGS["core"]
    for state in _reachable("core"):
        run = state.runs[0]
        if run is None:
            continue
        signals = [st for st in dispose_launcher.successors(cfg, state)
                   if st.kind == ENV and ("SIGPIPE" in st.label or "INT/TERM/HUP" in st.label)]
        if run.pc in BODY:
            assert len(signals) == 2
            for st in signals:
                after = st.target.runs[0]
                assert after is not None and after.pc == "f_job"
        else:
            assert not signals


# --- sensitivity probes (guards that are no past defect) ---------------------------

PROBES: dict[str, tuple[str, str, Callable[..., Any], str]] = {
    # A rerun records the live 0 over the count a killed run held.
    "record-the-live-count": ("core", "_record_to_write", lambda cfg, a: a.replicas, "ResumeKeepsTheHeldRecord"),
    # A rerun that refuses restores beside an earlier run's unfinished Job.
    "restore-beside-an-earlier-job": ("core", "_earlier_job_holds", lambda: False,
                                      "ReadersStoppedWhileJobMayDelete"),
    # The run's own unfinished Job is not deleted before the restore.
    "no-delete-of-the-own-job": ("core", "_stops_own_job", lambda: False, "ReadersStoppedWhileJobMayDelete"),
    # The preflight does not refuse an unfinished earlier Job: its delete
    # interrupts another run's disposal.
    "delete-an-unfinished-earlier-job": ("core", "_earlier_job_refuses", lambda job: False,
                                         "JobsDeletedOnlyByTheirRunOrFinished"),
    # A changed template is restored: another release's agent beside a Job
    # whose delete was accepted.
    "restore-any-image": ("template-edit", "_restorable", lambda a: True, "NoUnawareReaderWhileJobRuns"),
    # The module does not compare the plan digest.
    "no-digest-compare": ("publish", "_digest_matches", lambda job: True, "DeletesOnlyUnderAMatchingDigest"),
}


@pytest.mark.parametrize("probe", sorted(PROBES))
def test_a_removed_guard_is_caught(probe: str, monkeypatch: pytest.MonkeyPatch) -> None:
    config, attr, mutant, catches = PROBES[probe]
    fixed = _fixed(config)  # cached: compute it before the guard is removed
    monkeypatch.setattr(dispose_launcher, attr, mutant)
    report = check(spec(CONFIGS[config]))
    assert catches in report.violations and catches not in fixed.violations, report.summary()


def test_the_final_check_before_the_start_is_load_bearing(monkeypatch: pytest.MonkeyPatch) -> None:
    # With no write between the final check and the start (the window
    # restore-race pins), a scale in the run is refused before the Job starts.
    # The final check repeats the recheck's read, so it alone covers a scale
    # before the recheck too; without it a scale between the recheck and the
    # create starts the Job beside readers.
    assert "ReadersStoppedWhileJobMayDelete" not in _fixed("scale-before-start").violations
    with monkeypatch.context() as m:
        m.setattr(dispose_launcher, "_still_held", lambda a, run: True)
        assert "ReadersStoppedWhileJobMayDelete" not in check(spec(CONFIGS["scale-before-start"])).violations
    monkeypatch.setattr(dispose_launcher, "_unchanged_after_create", lambda a, run: True)
    trace = check(spec(CONFIGS["scale-before-start"])).violations["ReadersStoppedWhileJobMayDelete"].trace
    assert trace[-1] == "L: Job started (patch conditional on its uid)"


def test_the_stop_patch_condition_is_load_bearing(monkeypatch: pytest.MonkeyPatch) -> None:
    # Without the resourceVersion on the stop patch a scale between the proof
    # read and the stop is overwritten by the count read before it: a shorter
    # SiteCountKept trace than the restore race the unconditional restore
    # patch reaches (its Broken flag).
    assert "SiteCountKept" not in _fixed("restore-race").violations
    restore_race = check(spec(broken_config("restore_patch_unconditional"))).violations["SiteCountKept"].trace
    monkeypatch.setattr(dispose_launcher, "_stop_refused", lambda run: False)
    trace = check(spec(CONFIGS["restore-race"])).violations["SiteCountKept"].trace
    assert trace[-1] == "L: record 2 and scale to 0" and len(trace) < len(restore_race)


def test_the_unconditional_restore_patch_also_restores_an_edited_template() -> None:
    # The same defect as restore_patch_unconditional, reached by a template edit
    # between the restore's read and its patch instead of a scale: another
    # release's agent beside a Job whose delete was accepted.
    cfg = replace(CONFIGS["scale-before-start"], hand_scale="", template_edit=True, restore_window_edits=True,
                  witnesses=())
    assert not check(spec(cfg)).violations
    broken = replace(cfg, broken=frozenset({"restore_patch_unconditional"}))
    assert set(check(spec(broken)).violations) == {"NoUnawareReaderWhileJobRuns"}


def test_two_launchers_jobs_skips_only_the_pinned_reader_property() -> None:
    # two-launchers-jobs hosts jobs_deleted_by_name without the reader property
    # two-launchers pins; on two-launchers itself the flag adds exactly its own.
    assert CONFIGS["two-launchers-jobs"] == replace(
        CONFIGS["two-launchers"], name="two-launchers-jobs", expected=(),
        skip=frozenset({"ReadersStoppedWhileJobMayDelete"}))
    broken = replace(CONFIGS["two-launchers"], broken=frozenset({"jobs_deleted_by_name"}))
    assert set(check(spec(broken)).violations) == {"ReadersStoppedWhileJobMayDelete",
                                                   "JobsDeletedOnlyByTheirRunOrFinished"}


# The merged code's paths a refusal or a retry takes, each reached in the
# configuration that exercises it (a vacuous guard would leave one unreached).
NEW_PATHS = {
    "restore-race": ("L: stop patch refused; read and prove again", "L: restore patch refused; read again",
                     "L: refuse (the agent changed after the held-at-0 recheck)"),
    "two-launchers": ("L0: create refused (a job/generations exists)",
                      "L1: create refused (a job/generations exists)",
                      "L0: a job/generations this run did not create is unfinished; agent held; exit 1",
                      "L1: refuse (another job/generations was created after the check)"),
    "core": ("fault: L the create returns no usable uid",
             "L: a job/generations this run did not create is unfinished; agent held; exit 1",
             "fault: L start patch fails; not applied", "fault: L start patch applied; not confirmed",
             "L: start not confirmed; nothing deleted; agent held; exit 1",
             "fault: L never-started Job's delete request fails; restore",
             "L: refuse (an earlier job/generations suspended)",
             "O: delete the suspended job/generations by hand"),
}


@pytest.mark.parametrize("name", sorted(NEW_PATHS))
def test_the_retries_and_refusals_are_reached(name: str) -> None:
    cfg = CONFIGS[name]
    labels = {st.label for state in _reachable(name) for st in dispose_launcher.successors(cfg, state)}
    assert set(NEW_PATHS[name]) <= labels, sorted(set(NEW_PATHS[name]) - labels)


def test_the_specs_stay_fast() -> None:
    reports = [_fixed(name) for name in CONFIGS] + [check(spec(broken_config(f))) for f in BROKEN]
    # The budget is the search's size, not its time: a state-space blow-up fails it on any machine,
    # and a slow CI runner does not (about twice today's transitions).
    assert sum(r.transitions for r in reports) < 1_200_000, [r.summary() for r in reports]
