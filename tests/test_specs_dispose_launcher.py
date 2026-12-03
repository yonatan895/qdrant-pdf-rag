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
    "core": (2981, 36),
    "publish": (25022, 43),
    "hand-scale": (5926, 40),
    "template-edit": (8370, 47),
    "restore-race": (16459, 47),
    "restore-window": (8941, 41),
    "deploy-during-job": (10021, 41),
    "two-launchers": (4396, 47),
    "two-launchers-jobs": (4396, 47),
}
# The expected violations on main and the last step of their shortest trace.
EXPECTED_TRACES: dict[tuple[str, str], tuple[int, str]] = {
    ("restore-race", "ReadersStoppedWhileJobMayDelete"): (10, "L: Job created"),
    ("deploy-during-job", "ReadersStoppedWhileJobMayDelete"): (10, "E: deploy.sh of another release"),
    ("deploy-during-job", "NoUnawareReaderWhileJobRuns"): (11, "kube: agent rolls out on O"),
    ("two-launchers", "ReadersStoppedWhileJobMayDelete"): (28, "L1: Job created"),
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


def test_the_recheck_is_load_bearing(monkeypatch: pytest.MonkeyPatch) -> None:
    # With no write between the recheck and the create (the window restore-race
    # pins), a scale earlier in the run is refused by the recheck alone; the
    # check after the create comes too late (the Job exists by then).
    assert "ReadersStoppedWhileJobMayDelete" not in _fixed("restore-window").violations
    monkeypatch.setattr(dispose_launcher, "_still_held", lambda a, run: True)
    assert "ReadersStoppedWhileJobMayDelete" in check(spec(CONFIGS["restore-window"])).violations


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
    cfg = replace(CONFIGS["restore-window"], hand_scale="", template_edit=True, restore_window_edits=True,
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
             "L: a job/generations this run did not create is unfinished; agent held; exit 1"),
}


@pytest.mark.parametrize("name", sorted(NEW_PATHS))
def test_the_retries_and_refusals_are_reached(name: str) -> None:
    cfg = CONFIGS[name]
    labels = {st.label for state in _reachable(name) for st in dispose_launcher.successors(cfg, state)}
    assert set(NEW_PATHS[name]) <= labels, sorted(set(NEW_PATHS[name]) - labels)


def test_the_specs_stay_fast() -> None:
    reports = [_fixed(name) for name in CONFIGS] + [check(spec(broken_config(f))) for f in BROKEN]
    assert sum(r.seconds for r in reports) < 5, [r.summary() for r in reports]
