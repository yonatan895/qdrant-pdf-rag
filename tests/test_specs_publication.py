"""Executable spec of the publication lifecycle (issue #1211, specs pilot).

The fixed model (main's code) must hold every property of each configuration
and reach every witness; each Broken flag reproduces a real past defect and
must be caught by the property named for it. Model: tests/specs/publication.py;
checker: tests/specs/checker.py; practice: docs/testing.md (executable specs).
"""

from __future__ import annotations

from functools import cache
from typing import NamedTuple

import pytest

from tests.specs import publication
from tests.specs.checker import CRASH, ENV, Report, Spec, Step, check
from tests.specs.publication import (
    BROKEN,
    CONFIGS,
    INVARIANTS,
    TRANSITIONS,
    broken_config,
    recoverable,
    spec,
)

# Distinct states and BFS depth of each fixed configuration. A change here
# is a change of the model: say why in the PR (a collapse hides behaviour).
EXPECTED = {
    "publish": (102, 19),
    "first-publish": (91, 19),
    "two-publishers-one-lock": (177, 19),
    "two-progress-dirs": (5200, 20),
    "two-dirs-dispose": (29640, 34),
    "dispose-publish": (23972, 29),
    "dispose-read": (233, 12),
    "hand-alias-move": (192, 12),
}
# Trace lengths of the expected violations on main (Config.expected).
EXPECTED_TRACES = {("hand-alias-move", "ServingNeverWritten"): 3}


@cache
def _fixed(name: str) -> Report:  # one exploration per configuration and session
    return check(spec(CONFIGS[name]))


@pytest.mark.parametrize("name", sorted(CONFIGS))
def test_fixed_model_holds_every_property(name: str) -> None:
    report = _fixed(name)
    expected = dict(CONFIGS[name].expected)
    unexpected = {k: v for k, v in report.violations.items() if k not in expected}
    assert not unexpected, "\n".join(v.render() for v in unexpected.values())
    # A known violation on main stays pinned until its issue is fixed; then
    # this fails and the model and Config.expected change in the fix's PR.
    assert set(report.violations) == set(expected), f"expected violations {expected}"
    for prop in expected:
        assert len(report.violations[prop].trace) == EXPECTED_TRACES[(name, prop)]
    assert not report.missed, f"witnesses never reached: {sorted(report.missed)}"
    assert (report.states, report.depth) == EXPECTED[name], report.summary()


@pytest.mark.parametrize("flag", sorted(BROKEN))
def test_broken_flag_is_caught_by_its_named_property(flag: str) -> None:
    expected = BROKEN[flag]
    report = check(spec(broken_config(flag)))
    assert set(report.violations) == {expected.catches}, report.summary()
    assert report.violations[expected.catches].trace
    # The same property holds without the flag in the same configuration.
    assert expected.catches not in _fixed(expected.config).violations


def test_every_property_is_checked_by_some_configuration() -> None:
    names = set(INVARIANTS) | set(TRANSITIONS) | set(recoverable(CONFIGS["publish"]))
    checked = {n for cfg in CONFIGS.values() for n in names if n not in cfg.skip}
    assert checked == names
    assert {b.catches for b in BROKEN.values()} <= names
    assert {b.config for b in BROKEN.values()} <= set(CONFIGS)


def test_every_writer_step_has_a_crash_successor() -> None:
    publish = {step.label.split(" after ")[1] for state in _reachable(CONFIGS["publish"])
               for step in publication.publisher(CONFIGS["publish"], state, 0) if step.kind == CRASH}
    assert publish == {"recorded", "cloned", "staged", "checked", "sealed", "snapshotted", "swapped", "recertify"}
    cfg = CONFIGS["dispose-publish"]
    dispose = {step.label.split(" before ")[1] for state in _reachable(cfg)
               for step in publication.operator(cfg, state) if step.kind == CRASH}
    assert dispose == {"S1", "S2", "S3", "S4", "S5", "audit", "SN", "SNdone"}


def test_the_sidecar_guard_is_load_bearing_with_two_progress_directories(
        monkeypatch: pytest.MonkeyPatch) -> None:
    # Sensitivity probe, not a past defect: without the disposal's sidecar
    # checks (S0 and delete_safe) a stale sidecar's previous build is disposed.
    monkeypatch.setattr(publication, "_sidecar_names", lambda s, d, i: False)
    report = check(spec(CONFIGS["two-dirs-dispose"]))
    assert set(report.violations) == {"SidecarNamedNeverDisposed"}
    assert len(report.violations["SidecarNamedNeverDisposed"].trace) == 17


def _reachable(cfg: publication.Config) -> list[publication.State]:
    seen: list[publication.State] = [publication.initial(cfg)]
    index = {seen[0]}
    for state in seen:
        for step in publication.successors(cfg, state):
            if step.target not in index:
                index.add(step.target)
                seen.append(step.target)
    return seen


# --- the checker itself -------------------------------------------------------


class Counter(NamedTuple):
    value: int
    busy: bool = False


def _counter(**overrides: object) -> Spec[Counter]:
    def successors(s: Counter) -> list[Step[Counter]]:
        steps: list[Step[Counter]] = []
        if s.value < 3 and not s.busy:
            steps.append(Step(f"inc {s.value}", Counter(s.value + 1)))
        if s.value == 3 and not s.busy:
            steps.append(Step("start", Counter(s.value, busy=True)))
        return steps

    fields: dict = {
        "name": "counter", "initial": (Counter(0),), "successors": successors,
        "invariants": {"BelowThree": lambda s: s.value < 3}, "quiescent": lambda s: not s.busy,
    }
    fields.update(overrides)
    return Spec(**fields)


def test_checker_reports_the_shortest_trace_per_invariant() -> None:
    report = check(_counter())
    assert report.violations["BelowThree"].trace == ("inc 0", "inc 1", "inc 2")
    assert report.states == 5 and report.depth == 4


def test_checker_finds_deadlock_but_not_quiescent_ends() -> None:
    report = check(_counter(invariants={}))
    assert set(report.violations) == {"deadlock"}
    assert report.violations["deadlock"].trace[-1] == "start"


def test_checker_recoverability_uses_ordinary_steps_only() -> None:
    def successors(s: Counter) -> list[Step[Counter]]:
        if s.value == 0:
            return [Step("go", Counter(1)), Step("fault", Counter(2), CRASH)]
        if s.value == 2:
            return [Step("repair by hand", Counter(0), "env")]
        return []

    report = check(Spec("goal", (Counter(0),), successors, {}, lambda s: True,
                        recoverable={"BackToOne": lambda s: s.value == 1}))
    assert report.violations["BackToOne"].trace == ("fault",)


def test_checker_reports_transition_invariants_and_missed_witnesses() -> None:
    report = check(_counter(invariants={}, quiescent=lambda s: True,
                            transition_invariants={"NoStart": lambda s, st: st.label != "start"},
                            witnesses={"busy": lambda s: s.busy, "ten": lambda s: s.value == 10}))
    assert report.violations["NoStart"].trace == ("inc 0", "inc 1", "inc 2", "start")
    assert report.reached == {"busy"} and report.missed == {"ten"}


def test_checker_recoverability_ignores_crash_edges() -> None:
    def successors(s: Counter) -> list[Step[Counter]]:
        if s.value == 0:
            return [Step("go", Counter(1)), Step("fault", Counter(2), CRASH)]
        if s.value == 2:
            return [Step("restart", Counter(1), CRASH)]
        return []

    report = check(Spec("crash-goal", (Counter(0),), successors, {}, lambda s: True,
                        recoverable={"BackToOne": lambda s: s.value == 1}))
    assert report.violations["BackToOne"].trace == ("fault",)


def test_checker_judges_transitions_into_visited_states_and_of_every_kind() -> None:
    def successors(s: Counter) -> list[Step[Counter]]:
        if s.value == 0:
            return [Step("up", Counter(1))]
        if s.value == 1:
            return [Step("back", Counter(0)), Step("boom", Counter(2), CRASH), Step("poke", Counter(3), ENV)]
        return []

    report = check(Spec("edges", (Counter(0),), successors, {}, lambda s: True, transition_invariants={
        "NoBack": lambda s, st: st.label != "back",
        "NoBoom": lambda s, st: st.label != "boom",
        "NoPoke": lambda s, st: st.label != "poke",
    }))
    assert report.violations["NoBack"].trace == ("up", "back")
    assert report.violations["NoBoom"].trace == ("up", "boom")
    assert report.violations["NoPoke"].trace == ("up", "poke")


def test_checker_judges_the_initial_state() -> None:
    report = check(_counter(invariants={"Positive": lambda s: s.value > 0}))
    assert report.violations["Positive"].trace == ()


def test_checker_deadlock_ignores_crash_and_env_successors() -> None:
    def successors(s: Counter) -> list[Step[Counter]]:
        if s.value == 0:
            return [Step("start", Counter(1, busy=True))]
        if s.value == 1:
            return [Step("die", Counter(0), CRASH), Step("nudge", Counter(1, busy=True), ENV)]
        return []

    report = check(Spec("stuck", (Counter(0),), successors, {}, lambda s: not s.busy))
    assert report.violations["deadlock"].trace == ("start",)
