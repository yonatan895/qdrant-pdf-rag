"""Executable spec of the paced start queue, duplicate detection and start's name refusal.

The fixed model (main's StartQueue, supervise's queue part and start) must hold every
property of each configuration except the violations pinned as expected, and reach
every witness; each Broken flag reproduces a real past defect and must be caught by
exactly the property named for it. Model: tests/specs/agent_start_queue.py; its trace
conformance against the real code: tests/test_specs_agent_start_queue_conformance.py;
practice: tests/specs/__init__.py.
"""

from __future__ import annotations

from collections.abc import Callable
from functools import cache
from typing import Any

import pytest

from tests.specs import agent_start_queue
from tests.specs.agent_start_queue import (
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
    "queue": (11313, 31),
    "late-entry": (178, 15),
    "start": (1288, 32),
    "restart": (254, 21),
    "batches": (27, 23),
    "interleaved": (76, 13),
    "pruned": (40, 14),
    "pruned-deleted": (13, 12),
}
# The expected violations on main and the last step of their shortest trace.
EXPECTED_TRACES: dict[tuple[str, str], tuple[int, str]] = {
    ("queue", "AtMostMaxParallelRun"): (18, "Q2: starts its worker"),
    ("late-entry", "OldestLiveTicketStartsFirst"): (5, "Q1: writes last-start"),
    ("late-entry", "StartsAreStaggered"): (8, "Q1: writes last-start"),
    ("batches", "NoTaskRunsTwice"): (20, "S0: hc run --bg x-a"),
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


def _reachable(name: str) -> list[agent_start_queue.State]:
    cfg = CONFIGS[name]
    seen = [agent_start_queue.initial(cfg)]
    index = set(seen)
    for state in seen:
        for step in agent_start_queue.successors(cfg, state):
            if step.target not in index:
                index.add(step.target)
                seen.append(step.target)
    return seen


def test_every_supervisor_and_start_step_can_be_killed() -> None:
    """A supervisor can be killed in every phase from its entry to its worker's run; a start
    between any two of its steps after the check (before it, a kill writes nothing)."""
    for name in ("queue", "start"):
        cfg = CONFIGS[name]
        for state in _reachable(name):
            if state.kills:
                continue
            labels = {step.label for step in agent_start_queue.successors(cfg, state) if step.kind == CRASH}
            want = {f"Q{i}: killed" for i, t in enumerate(state.tickets) if t.phase in ("in", *agent_start_queue.HOLDING)}
            want |= {f"S{j}: killed" for j, run in enumerate(state.runs) if run is not None and run.pc != "check"}
            assert labels == want, state


# --- sensitivity probes (guards that are no past defect) ---------------------------

PROBES: dict[str, tuple[str, str, Callable[..., Any], str]] = {
    # _slot tries one slot too many (range(self.slots + 1)).
    "one-slot-too-many": ("queue", "_free_slot",
                          lambda cfg, s: next((k for k in range(cfg.slots + 1)
                                               if k not in {t.slot for t in s.tickets
                                                            if t.phase in agent_start_queue.HOLDING}), None),
                          "AtMostMaxParallelPastTheQueue"),
    # _head ignores a live older ticket.
    "head-ignores-older-tickets": ("queue", "_head", lambda cfg, s, i: ("pass", -1), "OldestLiveTicketStartsFirst"),
    # _alive never takes the lock of a dead waiter: its file blocks every younger one for good.
    "a-dead-ticket-blocks": ("queue", "_head",
                             lambda cfg, s, i: next((("wait", j) for j in range(i) if s.tickets[j].wait != "none"),
                                                    ("pass", -1)), "QueueDrains"),
    # The stagger is never waited for.
    "no-stagger": ("queue", "_stagger_running", lambda cfg, s: False, "StartsAreStaggered"),
    # refuse_duplicates compares nothing.
    "duplicates-allowed": ("batches", "_duplicate", lambda cfg, lines: False, "ADuplicateBatchIsRefused"),
}


@pytest.mark.parametrize("probe", sorted(PROBES))
def test_a_removed_guard_is_caught(probe: str, monkeypatch: pytest.MonkeyPatch) -> None:
    config, attr, mutant, catches = PROBES[probe]
    fixed = _fixed(config)  # cached: compute it before the guard is removed
    monkeypatch.setattr(agent_start_queue, attr, mutant)
    report = check(spec(CONFIGS[config]))
    assert catches in report.violations and catches not in fixed.violations, report.summary()


def test_the_specs_stay_fast() -> None:
    reports = [_fixed(name) for name in CONFIGS] + [check(spec(broken_config(f))) for f in BROKEN]
    # The budget is the search's size, not its time: a state-space blow-up fails it on any machine,
    # and a slow CI runner does not (about twice today's transitions).
    assert sum(r.transitions for r in reports) < 80_000, [r.summary() for r in reports]
