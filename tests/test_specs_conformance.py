"""Trace conformance of the real publication code against the model (#1211
phase 2; tests/specs/conformance.py). The real CLI runs against the storage
double; a recorder checks every stored state it leaves is one the model allows."""

from __future__ import annotations

from itertools import permutations

import pytest

from tests.specs.conformance import Disagreement, recording
from tests.test_ingest_publish import ALIAS, PublishFake, _parse_in_threads  # noqa: F401  (autouse)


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


# Teeth: the real code with one step skipped or moved, in this test only.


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
