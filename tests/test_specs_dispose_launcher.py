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
    "core": (2297, 36),
    "publish": (18886, 42),
    "hand-scale": (5246, 39),
    "template-edit": (7334, 46),
    "restore-race": (16765, 46),
    "deploy-during-job": (8202, 39),
    "two-launchers": (6437, 43),
}
# The expected violations on main and the last step of their shortest trace.
EXPECTED_TRACES: dict[tuple[str, str], tuple[int, str]] = {
    ("restore-race", "SiteCountKept"): (10, "L: agent restored to 2; record removed; exit"),
    ("restore-race", "NoUnawareReaderWhileJobRuns"): (15, "kube: agent rolls out on O"),
    ("restore-race", "ReadersStoppedWhileJobMayDelete"): (10, "L: Job applied"),
    ("deploy-during-job", "ReadersStoppedWhileJobMayDelete"): (10, "E: deploy.sh of another release"),
    ("deploy-during-job", "NoUnawareReaderWhileJobRuns"): (11, "kube: agent rolls out on O"),
    ("two-launchers", "ReadersStoppedWhileJobMayDelete"): (17, "L1: agent restored to 2; record removed; exit"),
    ("two-launchers", "JobsDeletedOnlyByTheirRunOrFinished"): (12, "L1: job/generations deleted (unfinished)"),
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
    # With no write between the recheck and the apply (the window restore-race
    # pins), a scale earlier in the run is refused by the recheck alone.
    cfg = replace(CONFIGS["restore-race"], hand_scale="outside-apply", template_edit=False, expected=(),
                  witnesses=())
    assert "ReadersStoppedWhileJobMayDelete" not in check(spec(cfg)).violations
    monkeypatch.setattr(dispose_launcher, "_still_held", lambda a, run: True)
    assert "ReadersStoppedWhileJobMayDelete" in check(spec(cfg)).violations


def test_the_stop_patch_condition_is_load_bearing(monkeypatch: pytest.MonkeyPatch) -> None:
    # Without the resourceVersion on the stop patch a scale between the proof
    # read and the stop is overwritten by the count read before it: a shorter
    # SiteCountKept trace than the restore race pinned in restore-race.
    monkeypatch.setattr(dispose_launcher, "_stop_refused", lambda run: False)
    trace = check(spec(CONFIGS["restore-race"])).violations["SiteCountKept"].trace
    assert trace[-1] == "L: record 2 and scale to 0" and len(trace) < EXPECTED_TRACES[
        ("restore-race", "SiteCountKept")][0]


def test_the_specs_stay_fast() -> None:
    reports = [_fixed(name) for name in CONFIGS] + [check(spec(broken_config(f))) for f in BROKEN]
    assert sum(r.seconds for r in reports) < 5, [r.summary() for r in reports]
