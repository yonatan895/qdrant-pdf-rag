"""Trace conformance (tests/specs/conformance.py) of the real CLI against the storage double."""

from __future__ import annotations

from itertools import permutations

import pytest

from tests.specs.conformance import Disagreement, recording
from tests.test_ingest_publish import ALIAS, PublishFake, _parse_in_threads  # noqa: F401  (autouse)

STEPS = ("step_tombstone", "step_alias", "step_snapshots", "step_collection", "step_retired")


@pytest.mark.parametrize("fault", ["before", "after"])
@pytest.mark.parametrize("operations", tuple(permutations(("change", "repair", "retire"))))
def test_publication_lifecycle_traces_conform_to_the_model(tmp_path, monkeypatch, operations, fault):
    from tests.helpers_publication_lifecycle import exercise_publication_trace

    client = PublishFake()
    with recording(monkeypatch, client, ALIAS, tmp_path / "trace.jsonl") as conformance:
        exercise_publication_trace(tmp_path, monkeypatch, client, operations, fault, ALIAS)
    print("\n".join(conformance.trace))


def _first_publication(tmp_path, monkeypatch, client):
    from tests.helpers_publication_lifecycle import exercise_publication_trace

    exercise_publication_trace(tmp_path, monkeypatch, client, ("change",), "before", ALIAS)


def test_a_publish_that_skips_its_sidecar_does_not_conform(tmp_path, monkeypatch):
    from mainframe_rag.ingest import run_ingest

    client = PublishFake()
    with recording(monkeypatch, client, ALIAS, tmp_path / "trace.jsonl"):
        monkeypatch.setattr(run_ingest, "write_publish_state", lambda *a, **k: None)
        with pytest.raises(Disagreement, match=r"^create_collection: the model has no step"):
            _first_publication(tmp_path, monkeypatch, client)


def test_a_cutover_that_clears_the_sidecar_before_the_swap_does_not_conform(tmp_path, monkeypatch):
    from mainframe_rag.ingest import run_ingest

    client = PublishFake()
    with recording(monkeypatch, client, ALIAS, tmp_path / "trace.jsonl"):
        swap, clear = run_ingest.swap_alias_to, run_ingest.clear_publish_state

        def clear_first(c, settings, *args, **kwargs):
            clear(tmp_path / "trace.jsonl", settings.qdrant_collection)
            return swap(c, settings, *args, **kwargs)

        monkeypatch.setattr(run_ingest, "swap_alias_to", clear_first)
        with pytest.raises(Disagreement, match=r"^clear_publish_state: the model has no step"):
            _first_publication(tmp_path, monkeypatch, client)


def test_a_cutover_without_the_safety_snapshot_does_not_conform(tmp_path, monkeypatch):
    from mainframe_rag.ingest import qdrant_io

    client = PublishFake()
    with recording(monkeypatch, client, ALIAS, tmp_path / "trace.jsonl"):
        monkeypatch.setattr(qdrant_io, "snapshot_collection", lambda c, name: "skipped.snapshot")
        with pytest.raises(Disagreement, match=r"^update_collection_aliases: the model has no step"):
            _first_publication(tmp_path, monkeypatch, client)


def _disposal_world(tmp_path, monkeypatch):
    from tests import test_ingest_disposal as td

    store = td.world()
    return td, store, recording(monkeypatch, td.AdminPeer(store, 0), td.ALIAS, td.progress(tmp_path),
                                writers=td.AdminPeer, names=(td.P1, td.P2, td.P3))


@pytest.mark.parametrize("stop", [None, *STEPS])
def test_data_disposal_conforms_to_the_model(tmp_path, monkeypatch, stop):
    from mainframe_rag.ingest import disposal

    td, store, recorded = _disposal_world(tmp_path, monkeypatch)
    with recorded as conformance:
        digest = td.digest_of(td.dry(store, tmp_path, td.G1)[1])
        if stop is not None:
            real = getattr(disposal, stop)

            def stopped(run, _real=real):
                _real(run)
                raise KeyboardInterrupt  # the process dies right after this step

            with monkeypatch.context() as patched:
                patched.setattr(disposal, stop, stopped)
                with pytest.raises(KeyboardInterrupt):
                    td.execute(store, tmp_path, td.G1, digest)
        for _ in range(2):  # the run (or the rerun that finishes it), then a rerun of a retired build
            rc, lines = td.execute(store, tmp_path, td.G1, digest)
            assert rc == 0, lines
    print("\n".join(conformance.trace))
    (final,) = {(s.builds[0].tomb, s.builds[0].data, s.builds[0].audit) for s in conformance.candidates}
    assert final == ("retired", False, 1)


def test_a_hand_alias_move_onto_the_planned_target_before_s1_conforms(tmp_path, monkeypatch):
    # Without S1's serving-alias re-read the tombstone upsert has no model step.
    from mainframe_rag.ingest import disposal

    td, store, recorded = _disposal_world(tmp_path, monkeypatch)
    with recorded as conformance:
        digest = td.digest_of(td.dry(store, tmp_path, td.G1)[1])
        verify_kept = disposal._verify_kept

        def move_after_the_kept_scans(*args):
            verify_kept(*args)
            conformance.environment("hand alias move", lambda: store.aliases.__setitem__(td.ALIAS, td.P1))

        with monkeypatch.context() as patched:
            patched.setattr(disposal, "_verify_kept", move_after_the_kept_scans)
            assert td.execute(store, tmp_path, td.G1, digest)[0] == td.gen.EXIT_REFUSED
        assert td.tombstone(store) is None
        conformance.environment("hand alias move back", lambda: store.aliases.__setitem__(td.ALIAS, td.P3))
        rc, lines = td.execute(store, tmp_path, td.G1, digest)
        assert rc == 0, lines
    print("\n".join(conformance.trace))
    (final,) = {(s.builds[0].tomb, s.builds[0].data, s.builds[0].audit) for s in conformance.candidates}
    assert final == ("retired", False, 1)


def test_a_disposal_that_audits_before_the_retired_tombstone_does_not_conform(tmp_path, monkeypatch):
    # A reorder no product guard refuses (an S1/S2 swap is refused by delete_safe).
    from mainframe_rag.ingest import disposal

    td, store, recorded = _disposal_world(tmp_path, monkeypatch)
    with recorded:
        digest = td.digest_of(td.dry(store, tmp_path, td.G1)[1])
        retired = disposal.step_retired

        def audit_first(run):
            disposal._record_retired_once(disposal.data_disposal_record_path(run.progress, run.alias),
                                          run.target.build_id, run.target.physical)
            retired(run)

        monkeypatch.setattr(disposal, "step_retired", audit_first)
        with pytest.raises(Disagreement, match=r"^audit: the model has no step"):
            td.execute(store, tmp_path, td.G1, digest)
