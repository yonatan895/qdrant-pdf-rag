"""Executable spec of a worker's processes under its supervisor: supervise, adopt and reap.

The fixed model (main's supervise, mfr-test and the container's --init) must hold every
property of each configuration except the violations pinned as expected, and reach every
witness; each Broken flag reproduces a real past defect and must be caught by exactly the
property named for it (plus its declared consequences). Model:
tests/specs/agent_supervise.py; its trace conformance against the real code:
tests/test_specs_agent_supervise_conformance.py; practice: tests/specs/__init__.py.
"""

from __future__ import annotations

from collections.abc import Callable
from functools import cache
from typing import Any

import pytest

from tests.specs import agent_supervise
from tests.specs.agent_supervise import (
    ALIVE,
    BROKEN,
    CONFIGS,
    INVARIANTS,
    RECOVERABLE,
    TRANSITIONS,
    broken_config,
    spec,
)
from tests.specs.checker import CRASH, Report, check

# Distinct states and BFS depth of each fixed configuration. A change here
# is a change of the model: say why in the PR (a collapse hides behaviour).
EXPECTED = {
    "stop": (1055, 13),
    "normal-end": (31, 7),
    "signals": (22, 6),
    "supervisor-killed": (90, 7),
}
# The expected violations on main and the last step of their shortest trace.
EXPECTED_TRACES: dict[tuple[str, str], tuple[int, str]] = {
    ("normal-end", "NothingOutlivesTheSupervisor"): (3, "S: child.wait reaps the worker; supervise returns its code"),
    ("normal-end", "AdoptedOrphansAreReaped"): (2, "W: ends on its own"),
    ("signals", "ForwardedSignalEndsTheWorker"): (2, "clock: the grace after the forwarded signal passes"),
    ("supervisor-killed", "NothingOutlivesTheSupervisor"): (1, "S: killed; the terminal hangs up the worker"),
    ("supervisor-killed", "AdoptedOrphansAreReaped"): (2, "S: killed; the terminal hangs up the worker"),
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


def test_one_configuration_holds_every_property_with_no_pin() -> None:
    """The pins live in their own configurations; the limit and disk paths prove every property."""
    assert not CONFIGS["stop"].expected and _fixed("stop").ok


@pytest.mark.parametrize("flag", sorted(BROKEN))
def test_broken_flag_is_caught_by_its_named_property(flag: str) -> None:
    expected = BROKEN[flag]
    pinned = set(dict(CONFIGS[expected.config].expected))
    report = check(spec(broken_config(flag)))
    # A violation pinned on main stays; the flag adds exactly its own.
    assert set(report.violations) - pinned == {expected.catches, *expected.consequences}, report.summary()
    assert expected.catches not in pinned and expected.catches not in _fixed(expected.config).violations


def test_every_property_is_checked_by_some_configuration() -> None:
    names = set(INVARIANTS) | set(TRANSITIONS) | set(RECOVERABLE)
    checked = set()
    for cfg in CONFIGS.values():
        s = spec(cfg)
        checked |= set(s.invariants) | set(s.transition_invariants) | set(s.recoverable)
    assert checked == names
    caught = {b.catches for b in BROKEN.values()} | {c for b in BROKEN.values() for c in b.consequences}
    assert caught <= names | {"deadlock"} and {b.config for b in BROKEN.values()} <= set(CONFIGS)
    pinned = {prop for cfg in CONFIGS.values() for prop, _ in cfg.expected}
    assert pinned <= names


def _reachable(name: str) -> list[agent_supervise.State]:
    cfg = CONFIGS[name]
    seen = [agent_supervise.initial(cfg)]
    index = set(seen)
    for state in seen:
        for step in agent_supervise.successors(cfg, state):
            if step.target not in index:
                index.add(step.target)
                seen.append(step.target)
    return seen


def test_the_supervisor_can_be_killed_in_every_phase() -> None:
    cfg = CONFIGS["supervisor-killed"]
    phases = set()
    for state in _reachable("supervisor-killed"):
        crashes = [step for step in agent_supervise.successors(cfg, state) if step.kind == CRASH]
        if state.s in ALIVE and not state.kills:
            phases.add(state.s)
            assert [step.label.split(";")[0] for step in crashes] == ["S: killed"], state
            assert all(step.target.par[0] in ("R", "-") or step.target.st[0] != "run" for step in crashes)
        else:
            assert not crashes, state
    assert phases == set(ALIVE)


def test_mfr_test_can_be_killed_while_it_runs() -> None:
    cfg = CONFIGS["stop"]
    for state in _reachable("stop"):
        crashes = {step.label for step in agent_supervise.successors(cfg, state) if step.kind == CRASH}
        assert crashes == ({"T: killed"} if state.st[1] == "run" and not state.kills else set()), state


# --- sensitivity probes (guards that are no past defect) ---------------------------

PROBES: dict[str, tuple[str, str, Callable[..., Any], str]] = {
    # The limit and disk paths return without kill_below: the adopted server runs on.
    "no-kill-below-at-the-end": ("stop", "_kill_below_at_the_end", lambda cfg: False, "NothingOutlivesTheSupervisor"),
    # The supervisor is no child subreaper: an orphan goes straight to PID 1, out of kill_below's reach.
    "no-subreaper": ("stop", "_subreaper", lambda cfg: False, "NothingOutlivesTheSupervisor"),
    # The container runs without --init (a sleep as PID 1): what the supervisor left is never reaped.
    "no-reaper-as-pid-1": ("stop", "_reaps", lambda cfg: False, "ZombiesAreReapedAfterTheSupervisor"),
}


@pytest.mark.parametrize("probe", sorted(PROBES))
def test_a_removed_guard_is_caught(probe: str, monkeypatch: pytest.MonkeyPatch) -> None:
    config, attr, mutant, catches = PROBES[probe]
    fixed = _fixed(config)  # cached: compute it before the guard is removed
    monkeypatch.setattr(agent_supervise, attr, mutant)
    report = check(spec(CONFIGS[config]))
    assert catches in report.violations and catches not in fixed.violations, report.summary()


def test_the_specs_stay_fast() -> None:
    reports = [_fixed(name) for name in CONFIGS] + [check(spec(broken_config(f))) for f in BROKEN]
    # The budget is the search's size, not its time: a state-space blow-up fails it on any machine,
    # and a slow CI runner does not (about twice today's transitions).
    assert sum(r.transitions for r in reports) < 18_000, [r.summary() for r in reports]
