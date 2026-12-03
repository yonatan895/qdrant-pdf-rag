"""Executable spec of per-document completion (the second specs model).

The fixed model (main's code) must hold every property of each configuration
except the violations pinned as expected, and reach every witness; each
Broken flag reproduces a real past defect and must be caught by exactly the
property named for it (plus the consequences it declares). Model:
tests/specs/doc_completion.py; checker: tests/specs/checker.py (its
self-tests live in tests/test_specs_publication.py); practice:
tests/specs/__init__.py.
"""

from __future__ import annotations

from dataclasses import replace
from functools import cache

import pytest

from tests.specs import doc_completion
from tests.specs.checker import CRASH, Report, check
from tests.specs.doc_completion import (
    BROKEN,
    COMPLETE,
    CONFIGS,
    INVARIANTS,
    RECOVERABLE,
    STATUSES,
    TRANSITIONS,
    VOCABULARY,
    broken_config,
    spec,
)

# Distinct states and BFS depth of each fixed configuration. A change here
# is a change of the model: say why in the PR (a collapse hides behaviour).
# edit and lost-ledger moved with the all-complete lineage: lineage() now reads
# State.recorded in every configuration, so the history splits more states.
EXPECTED = {
    "edit": (18113, 75),
    "reissue": (883, 39),
    "faults": (1156, 40),
    "empty": (1086, 53),
    "lost-ledger": (2352, 51),
    "rollback": (173, 39),
    "dry": (2639, 48),
}
# The expected violations on main and the last step of their shortest trace.
EXPECTED_TRACES: dict[tuple[str, str], tuple[int, str]] = {}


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
    # The same properties hold without the flag in the same configuration.
    assert not set(report.violations) & set(_fixed(expected.config).violations)


def test_every_property_is_checked_by_some_configuration() -> None:
    names = set(INVARIANTS) | set(TRANSITIONS) | set(RECOVERABLE)
    assert {n for cfg in CONFIGS.values() for n in names if n not in cfg.skip} == names
    caught = {b.catches for b in BROKEN.values()} | {c for b in BROKEN.values() for c in b.consequences}
    assert caught <= names and {b.config for b in BROKEN.values()} <= set(CONFIGS)


def test_every_run_step_has_a_crash_successor() -> None:
    cfg = CONFIGS["faults"]
    seen = [doc_completion.initial(cfg)]
    index = set(seen)
    pcs = set()
    for state in seen:
        for step in doc_completion.successors(cfg, state):
            if step.kind == CRASH:
                pcs.add(step.label.removeprefix("R: crash at "))
            if step.target not in index:
                index.add(step.target)
                seen.append(step.target)
    assert pcs == {"plan", "work", "parse", "u0", "u1", "u2", "u3", "u4", "u5", "append", "end"}
    carry = {step.label for state in _reachable("edit") for step in doc_completion.successors(CONFIGS["edit"], state)
             if step.kind == CRASH}
    assert {"R: crash at carry", "R: crash at carry2"} <= carry


def _reachable(name: str) -> list[doc_completion.State]:
    cfg = CONFIGS[name]
    seen = [doc_completion.initial(cfg)]
    index = set(seen)
    for state in seen:
        for step in doc_completion.successors(cfg, state):
            if step.target not in index:
                index.add(step.target)
                seen.append(step.target)
    return seen


# --- the status vocabulary against the code ------------------------------------


def _record(status: str, path: str = "a.pdf"):
    from mainframe_rag.ingest.inventory import InventoryRecord

    return InventoryRecord(path=path, sha256="s", doc_id="D", status=status, rules_version="r", source_rev="v")


def test_status_vocabulary_matches_the_code(tmp_path) -> None:
    from mainframe_rag.ingest.inventory import should_skip
    from mainframe_rag.ingest.publish import _inventory_approvals, commit_retired_inventory

    assert {s for s in STATUSES if should_skip(_record(s), "s", rules_version="r")} == VOCABULARY["should_skip"][1]
    assert {s for s in STATUSES if should_skip(_record(s), "s", allow_dry=True, rules_version="r")} == (
        VOCABULARY["should_skip"][1] | {"dry"})
    assert {s for s in STATUSES if _inventory_approvals({"a.pdf": _record(s)})} == VOCABULARY["approvals"][1]
    retired = set()
    for status in STATUSES:
        progress = tmp_path / f"{status}.jsonl"
        if commit_retired_inventory(progress, {"a.pdf": _record(status)}, {"D": {"whole": True}}):
            retired.add(status)
    assert retired == VOCABULARY["retire_commit"][1]
    # The worker-loop, coverage, residue and lineage rows are code reads
    # (run_ingest.py, publish.py); trace conformance (phase 2) owns them.


# --- sensitivity probes (not past defects) ----------------------------------------


def test_the_old_latest_record_lineage_is_caught(monkeypatch: pytest.MonkeyPatch) -> None:
    # The lineage rule before the complete history was read: only the latest
    # record's source_rev, whatever its status. A failed, empty, dry or
    # rolled-back latest record drops the old revision from lineage, and
    # NextIngestCutsOver must still detect the stuck build that follows.
    monkeypatch.setattr(doc_completion, "lineage", lambda s: (s.ledger.stamped,) if (
        s.ledger is not None and s.ledger.stamped is not None) else ())
    for name in ("faults", "empty", "rollback", "dry"):
        report = check(spec(replace(CONFIGS[name], witnesses=())))
        assert set(report.violations) == {"NextIngestCutsOver"}, (name, report.summary())


def test_a_status_filter_on_the_latest_record_does_not_remove_it(monkeypatch: pytest.MonkeyPatch) -> None:
    # load_inventory keeps one record per path: reading lineage only from a
    # complete latest record leaves no lineage after a failure, and the old
    # revision still stays as a committed sibling.
    monkeypatch.setattr(doc_completion, "lineage", lambda s: (s.ledger.stamped,) if (
        s.ledger is not None and s.ledger.status in COMPLETE and s.ledger.stamped is not None) else ())
    for name in ("faults", "empty", "rollback", "dry"):
        report = check(spec(replace(CONFIGS[name], witnesses=())))
        assert set(report.violations) == {"NextIngestCutsOver"}, (name, report.summary())


def test_the_residue_audit_is_load_bearing(monkeypatch: pytest.MonkeyPatch) -> None:
    # Without audit_unmarked_residue a lineage-less refresh after a lost
    # progress file (which keeps the committed old revision) cuts over
    # serving two revisions of one path.
    def coverage_only(s: doc_completion.State) -> bool:
        rec, b = s.ledger, s.staging
        assert b is not None
        return (rec is not None and rec.hashed == s.file and rec.status in COMPLETE and rec.stamped is not None
                and doc_completion._complete(b, rec.stamped))

    monkeypatch.setattr(doc_completion, "_gate", coverage_only)
    report = check(spec(CONFIGS["lost-ledger"]))
    assert "CutoverServesWalkedRevision" in report.violations


def test_the_specs_stay_fast() -> None:
    reports = [_fixed(name) for name in CONFIGS] + [check(spec(broken_config(f))) for f in BROKEN]
    assert sum(r.seconds for r in reports) < 5, [r.summary() for r in reports]
