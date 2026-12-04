"""Executable spec of prune beside live workers and start's free-space guard.

The fixed model (main's prune, start and their guards) must hold every property of each
configuration except the violations pinned as expected, and reach every witness; each
Broken flag reproduces a real past defect and must be caught by exactly the property named
for it. Model: tests/specs/agent_prune.py; its trace conformance against the real code:
tests/test_specs_agent_prune_conformance.py; practice: tests/specs/__init__.py.
"""

from __future__ import annotations

from collections.abc import Callable
from functools import cache
from typing import Any

import pytest

from tests.specs import agent_prune
from tests.specs.agent_prune import (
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
    "core": (10187, 33),
    "intruder": (202, 23),
    "forced": (1885, 37),
    "start": (6489, 63),
    "two": (455, 36),
    "planted": (413, 36),
}
# The expected violations on main and the last step of their shortest trace.
EXPECTED_TRACES: dict[tuple[str, str], tuple[int, str]] = {
    ("core", "ArchivesPlaced"): (5, "P: killed"),
    ("intruder", "LiveWorkerKept"): (9, "P: delete the sessions of w0"),
    ("intruder", "SessionsGoWithTheirTree"): (10, "P: delete the sessions of w0"),
    ("forced", "NoCommitsLost"): (14, "P: delete agents/w0 at the recorded head"),
    ("forced", "NoEditsLost"): (16, "P: git worktree remove w0's tree"),
    ("forced", "SessionsGoWithTheirTree"): (14, "P: delete the sessions of w0"),
    ("forced", "ArchivesPlaced"): (5, "P: killed"),
    ("start", "NameReusable"): (4, "E: fault: worktree"),
    ("start", "Converges"): (28, "E: fault: worktree"),
    ("start", "ArchivesPlaced"): (13, "P: killed"),
    ("planted", "LiveWorkerKept"): (9, "P: git worktree remove w0's tree"),
    ("planted", "GatesCheckedForTheRemovedTree"): (9, "P: git worktree remove w0's tree"),
    ("planted", "NameReusable"): (4, "P: hc ls"),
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
    # Every property is held, on main, by at least one configuration that checks it.
    held = set()
    for name, cfg in CONFIGS.items():
        s = spec(cfg)
        held |= (set(s.invariants) | set(s.transition_invariants) | set(s.recoverable)) - set(_fixed(name).violations)
    assert held == names


def _reachable(name: str) -> list[agent_prune.State]:
    cfg = CONFIGS[name]
    seen = [agent_prune.initial(cfg)]
    index = set(seen)
    for state in seen:
        for step in agent_prune.successors(cfg, state):
            if step.target not in index:
                index.add(step.target)
                seen.append(step.target)
    return seen


@pytest.mark.parametrize("name", ["core", "start"])
def test_every_prune_and_start_step_can_be_killed(name: str) -> None:
    cfg = CONFIGS[name]
    for state in _reachable(name):
        if state.kills:
            continue
        labels = {step.label for step in agent_prune.successors(cfg, state) if step.kind == CRASH}
        assert labels == {f"{actor}: killed" for actor, busy in (("P", state.pr), ("S", state.st))
                          if busy is not None}, state


# --- sensitivity probes (guards that are no past defect) ---------------------------

PROBES: dict[str, tuple[str, str, Callable[..., Any], str]] = {
    # The verdict ignores hc's live terminals (only a process in the tree keeps a worker).
    "ignore-live-terminals": ("start", "_live", lambda cfg, s, k, pr: s.ws[k].tree and s.ws[k].proc,
                              "LiveWorkerKept"),
    # remove() rechecks the clean tree but not HEAD.
    "no-head-recheck": ("core", "_recheck_keeps",
                        lambda cfg, s, r: "uncommitted-changes" if s.ws[r.tree_of].tree and r.proof != "forced"
                        and s.ws[r.tree_of].edits else None, "SessionsGoWithTheirTree"),
    # git worktree remove with --force for every worker.
    "git-removes-a-dirty-tree": ("intruder", "_git_removes", lambda cfg, s, r: True, "NoDirtyRemovalWithoutForce"),
    # start reads an unreadable filesystem as enough free space.
    "fail-open-disk-guard": ("start", "_guard_passes", lambda cfg, read: read != "low", "StartGuardFailClosed"),
    # start takes no lock.
    "start-without-the-lock": ("start", "_lock_free_for_start", lambda cfg, s: True, "StartAndPruneExclusive"),
}


@pytest.mark.parametrize("probe", sorted(PROBES))
def test_a_removed_guard_is_caught(probe: str, monkeypatch: pytest.MonkeyPatch) -> None:
    config, attr, mutant, catches = PROBES[probe]
    fixed = _fixed(config)  # cached: compute it before the guard is removed
    monkeypatch.setattr(agent_prune, attr, mutant)
    report = check(spec(CONFIGS[config]))
    assert catches in report.violations and catches not in fixed.violations, report.summary()


def test_the_specs_stay_fast() -> None:
    reports = [_fixed(name) for name in CONFIGS] + [check(spec(broken_config(f))) for f in BROKEN]
    assert sum(r.seconds for r in reports) < 2, [r.summary() for r in reports]
