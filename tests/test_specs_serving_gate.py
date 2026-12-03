"""Executable spec of the serving gate under the publication lifecycle (model: tests/specs/serving_gate.py)."""

from __future__ import annotations

from functools import cache

import pytest

from mainframe_rag.agent.serving import SERVABLE_OUTCOMES
from tests.specs import publication, serving_gate
from tests.specs.checker import ENV, Report, check
from tests.specs.serving_gate import (
    BROKEN,
    CONFIGS,
    INVARIANTS,
    RECOVERABLE,
    broken_config,
    spec,
)

# Distinct states and BFS depth per configuration: a change here changes the model
# (a collapse hides behaviour).
EXPECTED = {
    "bootstrap": (1862, 24),
    "cutover": (2772, 24),
    "control-faults": (2576, 19),
    "two-pods": (36196, 24),
    "slow-resolution": (1794, 19),
    "disposal": (272, 17),
    "online-disposal": (23394, 42),
    "hand-alias-move": (51398, 36),
    "hand-alias-move-allowed": (17932, 35),
}
EXPECTED_TRACES = {
    ("control-faults", "FreshValidationNeverRefusesRequests"): 3,
    ("slow-resolution", "ConvergesWithinTTL"): 11,
    ("online-disposal", "NoLateAnswerFromBadBuild"): 24,
    ("hand-alias-move-allowed", "NoLateAnswerFromBadBuild"): 12,
}


@cache
def _fixed(name: str) -> Report:
    return check(spec(CONFIGS[name]))


@pytest.mark.parametrize("name", sorted(CONFIGS))
def test_fixed_model_holds_every_property(name: str) -> None:
    report = _fixed(name)
    expected = dict(CONFIGS[name].expected)
    unexpected = {k: v for k, v in report.violations.items() if k not in expected}
    assert not unexpected, "\n".join(v.render() for v in unexpected.values())
    assert set(report.violations) == set(expected), f"expected violations {expected}"
    for prop in expected:
        assert len(report.violations[prop].trace) == EXPECTED_TRACES[(name, prop)]
    assert not report.missed, f"witnesses never reached: {sorted(report.missed)}"
    assert (report.states, report.depth) == EXPECTED[name], report.summary()


@pytest.mark.parametrize("flag", sorted(BROKEN))
def test_broken_flag_is_caught_by_its_named_property(flag: str) -> None:
    expected = BROKEN[flag]
    report = check(spec(broken_config(flag)))
    known = dict(CONFIGS[expected.config].expected)
    assert set(report.violations) - set(known) == {expected.catches}, report.summary()
    assert expected.catches not in _fixed(expected.config).violations


def test_every_property_is_checked_by_some_configuration() -> None:
    names = set(INVARIANTS) | set(RECOVERABLE)
    checked = {n for cfg in CONFIGS.values() for n in names if n not in cfg.skip}
    assert checked == names
    assert {b.catches for b in BROKEN.values()} <= names
    assert {b.config for b in BROKEN.values()} <= set(CONFIGS)


def test_the_lifecycle_is_model_ones_own_successors() -> None:
    # Composition: with the readers running, every model 1 step is an environment step here.
    cfg = CONFIGS["online-disposal"]
    for state in _reachable("online-disposal")[:500]:
        ours = [st.label.removeprefix("lifecycle ") for st in serving_gate.store_steps(cfg, state)]
        assert ours == [st.label for st in publication.successors(cfg.lifecycle, state.store)]
        assert all(st.kind == ENV for st in serving_gate.store_steps(cfg, state))


def test_the_request_gate_list_is_the_codes() -> None:
    # Model verdict "servable" stands for exactly these outcomes; readiness adds "empty".
    assert SERVABLE_OUTCOMES == ("compatible", "record_only_drift")
    assert serving_gate.READY == (serving_gate.SERVABLE, serving_gate.EMPTY)


def test_a_raising_probe_leaves_a_servable_result_serving() -> None:
    # The stated harmless difference: unready by the probe, still served from the cache for one TTL.
    cfg = CONFIGS["cutover"]
    for state in _reachable("cutover"):
        for k, pod in enumerate(state.pods):
            if pod.phase != "up" or pod.res is not None or pod.result is None:
                continue
            if pod.result.verdict != serving_gate.SERVABLE:
                continue
            raised = [st for st in serving_gate.pod_steps(cfg, state, k) if "probe alias read raises" in st.label]
            assert raised and raised[0].target.pods[k].result == pod.result
            return
    pytest.fail("no pod with a servable cached result was reached")


def test_a_retired_build_is_never_answered() -> None:
    # The retired disjunct is unreachable: S4 deletes the data before S5 stores "retired".
    for state in _reachable("online-disposal"):
        assert all(not (b.tomb == publication.RETIRED and b.data) for b in state.store.builds)


def test_results_that_never_expire_break_convergence(monkeypatch: pytest.MonkeyPatch) -> None:
    # Sensitivity probe, not a past defect: the TTL is what bounds a stale entry.
    original = serving_gate._aged

    def aged(pod: serving_gate.Pod) -> serving_gate.Pod:
        kept = pod.result
        if kept is not None and kept.wrong is not None:
            kept = kept._replace(wrong=min(kept.wrong + 1, serving_gate.LATE))
        return original(pod._replace(result=None))._replace(result=kept)

    monkeypatch.setattr(serving_gate, "_aged", aged)
    report = check(spec(CONFIGS["cutover"]))
    assert set(report.violations) == {"ConvergesWithinTTL"}


def test_a_failure_ends_at_its_ttl_or_the_next_successful_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    # Sensitivity probe: two exits leave a recorded failure; only removing both pins the pod.
    original = serving_gate._aged

    def aged(pod: serving_gate.Pod) -> serving_gate.Pod:
        return original(pod._replace(failed=None))._replace(failed=pod.failed)

    monkeypatch.setattr(serving_gate, "_aged", aged)
    assert not check(spec(CONFIGS["cutover"])).violations
    monkeypatch.setattr(serving_gate, "_stamped",
                        lambda pod, entry: pod._replace(result=entry, res=None))
    report = check(spec(CONFIGS["cutover"]))
    assert set(report.violations) == {"PodsConverge"}


def test_a_gate_that_reads_the_tombstone_closes_the_late_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    # Sensitivity probe for the pinned violation: the refusal the exact reader already makes.
    validate = serving_gate._validate

    def reads_tombstone(p: publication.State, i: int | None) -> str:
        if i is not None and p.builds[i].tomb is not None:
            return serving_gate.REFUSED
        return validate(p, i)

    monkeypatch.setattr(serving_gate, "_validate", reads_tombstone)
    report = check(spec(CONFIGS["hand-alias-move-allowed"]))
    assert "NoLateAnswerFromBadBuild" not in report.violations


@cache
def _reachable(name: str) -> list[serving_gate.State]:
    cfg = CONFIGS[name]
    seen = [serving_gate.initial(cfg)]
    index = {seen[0]}
    for state in seen:
        for step in serving_gate.successors(cfg, state):
            if step.target not in index:
                index.add(step.target)
                seen.append(step.target)
    return seen
