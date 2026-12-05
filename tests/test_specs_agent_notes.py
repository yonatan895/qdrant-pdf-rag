"""Executable spec of the advisor's notes, from candidate to acknowledgement.

The fixed model (main's advisor, relay and readers) must hold every property of
each configuration except the violations pinned as expected, and reach every
witness; each Broken flag reproduces a real past defect and must be caught by
exactly the property named for it. Model: tests/specs/agent_notes.py; its trace
conformance against the real code: tests/test_specs_agent_notes_conformance.py;
practice: tests/specs/__init__.py.
"""

from __future__ import annotations

from collections.abc import Callable
from functools import cache
from typing import Any

import pytest

from tests.specs import agent_notes
from tests.specs.agent_notes import (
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
    "core": (16054, 23),
    "planted": (282, 13),
    "state-lost": (1554, 16),
}
# The expected violations on main and the last step of their shortest trace.
EXPECTED_TRACES: dict[tuple[str, str], tuple[int, str]] = {
    ("state-lost", "EveryNoteReachesTheController"): (3, "E: relayed.json becomes unreadable"),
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
    assert caught <= names and {b.config for b in BROKEN.values()} <= set(CONFIGS)


def _reachable(name: str) -> list[agent_notes.State]:
    cfg = CONFIGS[name]
    seen = [agent_notes.initial(cfg)]
    index = set(seen)
    for state in seen:
        for step in agent_notes.successors(cfg, state):
            if step.target not in index:
                index.add(step.target)
                seen.append(step.target)
    return seen


def test_every_advisor_and_relay_step_can_be_killed() -> None:
    cfg = CONFIGS["core"]
    for state in _reachable("core"):
        if state.kills:
            continue
        labels = {step.label for step in agent_notes.successors(cfg, state) if step.kind == CRASH}
        assert labels == {f"{actor}: killed" for actor, busy in (("A", state.adv), ("R", state.rly))
                          if busy is not None}, state


# --- sensitivity probes (guards that are no past defect) ---------------------------

PROBES: dict[str, tuple[str, str, Callable[..., Any], str]] = {
    # The advisor appends a candidate without re-checking its evidence.
    "append-without-the-evidence-recheck": ("core", "_evidence_holds", lambda s, k: True, "OnlyValidatedNotesLeave"),
    # The relay ends a pass on a busy terminal and marks the note handled.
    "settle-a-busy-controller": ("core", "_typed_or_settled", lambda cfg, s: "typed" if s.ctl == "idle" else "settled",
                                 "EveryNoteReachesTheController"),
}


@pytest.mark.parametrize("probe", sorted(PROBES))
def test_a_removed_guard_is_caught(probe: str, monkeypatch: pytest.MonkeyPatch) -> None:
    config, attr, mutant, catches = PROBES[probe]
    fixed = _fixed(config)  # cached: compute it before the guard is removed
    monkeypatch.setattr(agent_notes, attr, mutant)
    report = check(spec(CONFIGS[config]))
    assert catches in report.violations and catches not in fixed.violations, report.summary()


def test_the_specs_stay_fast() -> None:
    reports = [_fixed(name) for name in CONFIGS] + [check(spec(broken_config(f))) for f in BROKEN]
    # The budget is the search's size, not its time: a state-space blow-up fails it on any machine,
    # and a slow CI runner does not (about twice today's transitions).
    assert sum(r.transitions for r in reports) < 450_000, [r.summary() for r in reports]
