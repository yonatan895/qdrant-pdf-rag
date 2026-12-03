"""Trace conformance of the real ingest run against the per-document
completion model (tests/specs/completion_conformance.py). The real CLI runs
against the storage double; a recorder checks that every stored state of one
tracked document is one the model allows, and the reruns after a fault end
where the model predicts. The mutants at the end change one real step each,
in that test only, and must fail on a named event."""

from __future__ import annotations

import fitz
import pytest

from tests.helpers_publication_lifecycle import TEXTS, _write_source
from tests.specs.completion_conformance import Conformance, Disagreement, recording
from tests.test_ingest_publish import ALIAS, PublishFake, _parse_in_threads  # noqa: F401  (autouse)

TRACKED = "alpha.pdf"
WORDS = ("amber", "reactor", "cooling", "channel", "valve", "pressure", "turbine", "coolant", "pump", "sensor")


def write_tracked(corpus, revision: int, pages: int = 40) -> None:
    """An original document of about 20 chunks: they need two
    upsert batches at BATCH_SIZE=16, so the model's u3 and u4 are distinct
    events."""
    with fitz.open() as pdf:
        for p in range(pages):
            words = " ".join(f"{WORDS[(revision + p + i) % len(WORDS)]}{p}x{i}" for i in range(120))
            pdf.new_page().insert_textbox(fitz.Rect(72, 72, 520, 760), f"Part {p}, edition {revision}. {words}",
                                          fontsize=9)
        pdf.save(corpus / TRACKED)


class World:
    c: Conformance  # set by the fixture once recording starts

    def __init__(self, tmp_path, monkeypatch, client=None, alias: str = ALIAS):
        from mainframe_rag.ingest import run_ingest

        self.client = client if client is not None else PublishFake()
        self.alias = alias
        self.corpus = tmp_path / "corpus"
        self.corpus.mkdir()
        self.progress = tmp_path / "inventory.jsonl"
        self.monkeypatch = monkeypatch
        for key, value in (("EMBED_MODE", "hash"), ("ALLOW_HASH_MODE", "true"), ("INGEST_ALIAS_PUBLISH", "true"),
                           ("QDRANT_COLLECTION", alias), ("DENSE_DIM", "256"), ("EMBED_MODEL_REVISION", ""),
                           ("BATCH_SIZE", "16")):
            monkeypatch.setenv(key, value)
        if client is None:
            monkeypatch.setattr(run_ingest, "_get_qdrant", lambda settings: self.client)
        write_tracked(self.corpus, 0)
        _write_source(self.corpus, "beta", TEXTS["beta"])

    def run(self, *extra: str):
        from mainframe_rag.ingest import run_ingest

        try:
            return run_ingest.main(["--src", str(self.corpus), "--progress", str(self.progress), "--workers", "1",
                                    *extra])
        except RuntimeError as exc:
            return "refused: residue" if "unmarked residue" in str(exc) else f"raised: {exc}"[:200]

    def edit(self, revision: int) -> None:
        write_tracked(self.corpus, revision)
        self.c.environment("edit")

    def restore(self, data: bytes) -> None:
        (self.corpus / TRACKED).write_bytes(data)
        self.c.environment("revert")

    def change_other(self, text: str, name: str = "beta") -> None:
        _write_source(self.corpus, name, text)
        self.c.environment("another document changes")

    def serving(self) -> set[int]:
        """The tracked revisions the alias serves (independent of the projection's slot levels)."""
        shas = self.c.storage.shas
        return {shas.index(p["sha256"]) for p in self.c.storage._scroll(self.target()) if p.get("sha256") in shas}

    def target(self) -> str:
        return {a.alias_name: a.collection_name for a in self.client.get_aliases().aliases}[self.alias]


@pytest.fixture
def world(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    with recording(monkeypatch, w.client, ALIAS, w.progress, w.corpus, TRACKED) as conformance:
        w.c = conformance
        assert w.run() == 0  # the first publication is the model's initial state
        conformance.start()
        yield w
    print("\n".join(conformance.trace))


def test_edits_carries_and_reverts_conform(world):
    original = (world.corpus / TRACKED).read_bytes()
    world.edit(1)
    assert world.run() == 0
    assert world.c.converged() and world.serving() == {1}
    world.change_other("The blue reactor now uses the eastern cooling channel during regular operation.")
    assert world.run() == 0  # the tracked document is carried
    assert world.c.converged() and world.serving() == {1}
    world.restore(original)
    assert world.run() == 0
    assert world.c.converged() and world.serving() == {0}
    assert world.run() == 0  # the steady rerun writes nothing the model sees


# --- a crash right after each real step, then ordinary reruns ---------------------


def _tracked_batch(world, nth: int):
    """True on the nth upsert of tracked points into a data collection."""
    calls = []

    def when(collection, *args, points=(), **kwargs):
        if collection.endswith("__completions"):
            return False
        if any((p.payload or {}).get("sha256") == world.c.storage.shas[-1] for p in points):
            calls.append(collection)
            return len(calls) == nth
        return False
    return when


def _alpha_marker(*args, **kwargs):
    return kwargs.get("doc_id") == "alpha" and kwargs.get("carried_from") is None


def _carried(*args, **kwargs):
    return kwargs.get("carried_from") is not None


def _alpha_record(progress, record, *args, **kwargs):
    return record.path.endswith(TRACKED)


def _point(world, step: str):
    """Where step lives: (owner, attribute, predicate on the call)."""
    from mainframe_rag.ingest import run_ingest

    return {
        "clone": (run_ingest, "ensure_staging", None),
        "u1": (run_ingest, "delete_revision_completions", None),
        "u2": (run_ingest, "delete_by_revision", None),
        "u3": (world.client, "upsert", _tracked_batch(world, 1)),
        "u4": (world.client, "upsert", _tracked_batch(world, 2)),
        "u5": (run_ingest, "write_completion", _alpha_marker),
        "append": (run_ingest, "append_record", _alpha_record),
        "cutover": (run_ingest, "clear_publish_state", None),
        "carry": (run_ingest, "write_completion", _carried),
        "carry2": (run_ingest, "delete_superseded_completions", None),
    }[step]


def _crash_after(patched, owner, name, when):
    real = getattr(owner, name)

    def crashed(*args, **kwargs):
        result = real(*args, **kwargs)
        if when is None or when(*args, **kwargs):
            raise KeyboardInterrupt  # the process dies right after this step
        return result
    patched.setattr(owner, name, crashed)


def _fail_at(patched, world, pc: str, owner, name, when):
    real = getattr(owner, name)

    def failing(*args, **kwargs):
        if when is None or when(*args, **kwargs):
            world.c.inject(pc)
            raise RuntimeError(f"injected failure at {pc}")
        return real(*args, **kwargs)
    patched.setattr(owner, name, failing)


@pytest.mark.parametrize("step", ["clone", "u1", "u2", "u3", "u4", "u5", "append", "cutover"])
def test_a_crash_after_each_refresh_step_conforms_and_recovers(world, monkeypatch, step):
    world.edit(1)
    with monkeypatch.context() as patched:
        _crash_after(patched, *_point(world, step))
        with pytest.raises(KeyboardInterrupt):
            world.run()
    assert world.run() == 0
    assert world.c.converged() and world.serving() == {1}
    assert world.run() == 0


@pytest.mark.parametrize("step", ["carry", "carry2"])
def test_a_crash_inside_the_carry_conforms_and_recovers(world, monkeypatch, step):
    world.edit(1)
    assert world.run() == 0
    world.change_other("The blue reactor now uses the eastern cooling channel during regular operation.")
    with monkeypatch.context() as patched:
        _crash_after(patched, *_point(world, step))
        with pytest.raises(KeyboardInterrupt):
            world.run()
    assert world.run() == 0
    assert world.c.converged() and world.serving() == {1}


# --- an injected fault at each storage or worker call, then two reruns -----------

# On main a failure before the lineage delete leaves the old revision as a
# committed sibling, which the residue audit refuses on every rerun: the
# model's pinned violation (doc_completion: lineage read from the latest
# record of any status). A failure after it recovers.
STUCK = {"parse": True, "u0": True, "u1": True, "u2": True, "u3": False, "u4": False, "u5": False}


def _fault_point(world, pc: str):
    from mainframe_rag.ingest import run_ingest

    return {
        "parse": (run_ingest, "embed_batch", None),
        "u0": (run_ingest, "is_doc_complete", None),
        "u1": (run_ingest, "delete_completion", None),
        "u2": (run_ingest, "delete_by_revision", None),
        "u3": (world.client, "upsert", _tracked_batch(world, 1)),
        "u4": (world.client, "upsert", _tracked_batch(world, 2)),
        "u5": (run_ingest, "write_completion", _alpha_marker),
    }[pc]


@pytest.mark.parametrize("pc", sorted(STUCK))
def test_a_fault_at_each_step_conforms_and_the_model_predicts_the_rerun(world, monkeypatch, pc):
    world.edit(1)
    with monkeypatch.context() as patched:
        _fail_at(patched, world, pc, *_fault_point(world, pc))
        assert world.run() == 1
    outcomes = [world.run(), world.run()]
    if STUCK[pc]:
        assert outcomes == ["refused: residue"] * 2 and world.serving() == {0}
        assert world.c.stuck()
    else:
        assert outcomes == [0, 0] and world.serving() == {1}
        assert world.c.converged()


def test_another_documents_lost_lineage_is_outside_the_model(world, monkeypatch):
    # A changed other document whose failure record erases its own lineage
    # keeps the shared build refused as residue (the same defect, on another
    # path). The model's abstract other actor cannot block the gate, so
    # conformance reports the refusal as a run that ends without the step the
    # model requires (doc_completion header, "cannot express").
    from mainframe_rag.ingest import run_ingest

    world.edit(1)
    world.change_other("The blue reactor now uses the eastern cooling channel during regular operation.")
    with monkeypatch.context() as patched:
        _fail_at(patched, world, "other", run_ingest, "embed_batch",
                 lambda chunks, *a, **k: any("blue reactor" in c.text for c in chunks))
        assert world.run() == 1
    with pytest.raises(Disagreement, match="^run ended where the model cannot finish silently"):
        world.run()


def _other_failure(world, monkeypatch):
    # A new document fails once beside the edit: it has no lineage to lose, so
    # its failure is the model's other-document fault and nothing more.
    from mainframe_rag.ingest import run_ingest

    world.edit(1)
    world.change_other("The green reactor uses the upper cooling channel during regular operation.", "gamma")
    with monkeypatch.context() as patched:
        _fail_at(patched, world, "other", run_ingest, "embed_batch",
                 lambda chunks, *a, **k: any("green reactor" in c.text for c in chunks))
        assert world.run() == 1


def test_another_documents_failure_then_the_planner_skip_conforms(world, monkeypatch):
    _other_failure(world, monkeypatch)
    assert world.run() == 0  # resumes: the tracked document is skipped by the planner
    assert all(any(step.startswith("R: plan: record and marker of 1 verify: skip") for step in path)
               for path in world.c.candidates.values())
    assert world.c.converged() and world.serving() == {1}


# --- the expected violation's other triggers, as real refusals the model reaches -----


def test_a_dry_run_then_ordinary_runs_conform_and_stay_refused(world):
    world.edit(1)
    assert world.run("--dry-run") == 0
    assert [world.run(), world.run()] == ["refused: residue"] * 2
    assert world.c.stuck() and world.serving() == {0}


def test_a_hand_rollback_then_ordinary_runs_conform_and_stay_refused(world):
    from mainframe_rag.config import Settings
    from mainframe_rag.ingest.qdrant_io import swap_alias_to

    first = world.target()
    world.edit(1)
    assert world.run() == 0
    swap_alias_to(world.client, Settings(_env_file=None, qdrant_collection=ALIAS), first, world.target())
    assert world.serving() == {0}
    assert [world.run(), world.run()] == ["refused: residue"] * 2
    assert world.c.stuck()


def test_an_empty_revision_then_a_fixed_file_conforms_and_stays_refused(world):
    from mainframe_rag.ingest.publish import publish_state_path

    with fitz.open() as pdf:
        pdf.new_page()
        pdf.save(world.corpus / TRACKED)
    world.c.environment("edit to an empty document")
    assert world.run() == 1
    publish_state_path(world.progress, ALIAS).unlink()
    world.c.environment("operator removes the sidecar")
    world.edit(2)
    assert [world.run(), world.run()] == ["refused: residue"] * 2
    assert world.c.stuck() and world.serving() == {0}


def test_a_lost_progress_file_conforms(world):
    world.edit(1)
    assert world.run() == 0
    world.progress.unlink()
    world.c.environment("operator loses the progress file")
    world.edit(2)
    # Without lineage the refresh keeps the committed revision 1 beside 2
    # (it never overwrites a committed sibling): refused, and the model agrees
    # no ordinary run recovers (its lost-ledger configuration skips the goal:
    # the recovery is the operator's, docs/ingest.md).
    assert world.run() == "refused: residue"
    assert world.c.stuck() and world.serving() == {1}


# The event each mutant must fail on (the real step it changes in brackets).
NO_STEP = "the model has no step to the observed state"
MUTANT = {
    "clone": f"^delete: {NO_STEP}",  # the completions copy loses the tracked marker
    "plan": f"^append_record: {NO_STEP}",  # should_skip never skips: the re-parse records `skipped`
    "carry": f"^delete: {NO_STEP}",  # _write_carries drops the ancestor marker first
    "u0": f"^delete: {NO_STEP}",  # is_doc_complete never true: the refresh drops a valid marker
    "u1": f"^delete: {NO_STEP}",  # no delete_revision_completions: lineage points go under a marker
    "u2": f"^upsert: {NO_STEP}",  # no delete_by_revision: the new revision lands beside the old
    "u3": f"^upsert: {NO_STEP}",  # a lost batch, verification bypassed: a marker over partial points
    "u5": f"^append_record: {NO_STEP}",  # no write_completion: `upserted` recorded with no marker
    "append": "^run ended where the model cannot finish silently",  # no append_record
    "gate": f"^update_collection_aliases: {NO_STEP}",  # cutover over unmarked residue
}


# --- teeth: the real code with one step changed, in this test only ------------------


def test_a_clone_that_loses_the_tracked_marker_does_not_conform(world, monkeypatch):
    from qdrant_client import models

    from mainframe_rag.ingest import publish

    transfer = publish._transfer_staging_metadata

    def lossy(client, settings, staging_settings, live):
        transfer(client, settings, staging_settings, live)
        control = staging_settings.qdrant_collection + "__completions"
        ids = [p.id for p in client.scroll(control, limit=256, with_payload=True)[0]
               if (p.payload or {}).get("doc_id") == "alpha"]
        client.delete(control, points_selector=models.PointIdsList(points=ids), wait=True)

    # Only another document changes: the tracked one must be carried. (Were it
    # edited, the lost marker would be indistinguishable from its refresh.)
    world.change_other("The blue reactor now uses the eastern cooling channel during regular operation.")
    monkeypatch.setattr(publish, "_transfer_staging_metadata", lossy)
    with pytest.raises(Disagreement, match=MUTANT["clone"]):
        world.run()


def test_a_planner_that_never_skips_does_not_conform(world, monkeypatch):
    from mainframe_rag.ingest import run_ingest

    _other_failure(world, monkeypatch)
    monkeypatch.setattr(run_ingest, "should_skip", lambda *a, **k: False)
    with pytest.raises(Disagreement, match=MUTANT["plan"]):
        world.run()


def test_a_carry_that_drops_the_ancestor_marker_first_does_not_conform(world, monkeypatch):
    from mainframe_rag.ingest import run_ingest

    def reversed_carries(client, settings, carries, *, ancestor, rules_v, src_labels, stats):
        for carry in carries:
            m = carry.marker
            generation = run_ingest.doc_generation_id(settings, m.sha256, rules_v, src_labels)
            run_ingest.delete_superseded_completions(client, settings, m.doc_id, m.source_rev, keep_id=(
                run_ingest.completion_point_id(settings.qdrant_collection, m.doc_id, m.source_rev, generation)))
            run_ingest.write_completion(
                client, settings, doc_id=m.doc_id, sha256=m.sha256, rules_v=rules_v, source_labels=src_labels,
                source_rev=m.source_rev, expected_chunks=m.expected_chunks, chunk_ids_digest=m.chunk_ids_digest,
                content_digest=m.content_digest, carried_from=ancestor)
            stats.files_ok += 1
            stats.carried += 1

    world.edit(1)
    assert world.run() == 0
    world.change_other("The blue reactor now uses the eastern cooling channel during regular operation.")
    monkeypatch.setattr(run_ingest, "_write_carries", reversed_carries)
    with pytest.raises(Disagreement, match=MUTANT["carry"]):
        world.run()


def test_an_upsert_stage_that_never_skips_does_not_conform(world, monkeypatch):
    from mainframe_rag.ingest import run_ingest

    world.edit(1)
    with monkeypatch.context() as patched:
        _crash_after(patched, *_point(world, "u5"))  # marker written, no record
        with pytest.raises(KeyboardInterrupt):
            world.run()
    monkeypatch.setattr(run_ingest, "is_doc_complete", lambda *a, **k: False)
    with pytest.raises(Disagreement, match=MUTANT["u0"]):
        world.run()


def test_a_refresh_that_keeps_the_lineage_markers_does_not_conform(world, monkeypatch):
    from mainframe_rag.ingest import run_ingest

    world.edit(1)
    monkeypatch.setattr(run_ingest, "delete_revision_completions", lambda *a, **k: None)
    with pytest.raises(Disagreement, match=MUTANT["u1"]):
        world.run()


def test_a_refresh_that_keeps_the_lineage_points_does_not_conform(world, monkeypatch):
    from mainframe_rag.ingest import run_ingest

    world.edit(1)
    monkeypatch.setattr(run_ingest, "delete_by_revision", lambda *a, **k: None)
    with pytest.raises(Disagreement, match=MUTANT["u2"]):
        world.run()


def test_an_upsert_that_loses_its_last_batch_unverified_does_not_conform(world, monkeypatch):
    from mainframe_rag.ingest import run_ingest

    real = run_ingest.upsert_chunks

    def first_batch_only(client, settings, parsed, chunks, vectors, *args, **kwargs):
        real(client, settings, parsed, chunks[:16], vectors[:16], *args, **kwargs)
        return len(chunks)

    world.edit(1)
    monkeypatch.setattr(run_ingest, "upsert_chunks", first_batch_only)
    monkeypatch.setattr(run_ingest, "verify_doc_points", lambda *a, **k: True)
    with pytest.raises(Disagreement, match=MUTANT["u3"]):
        world.run()


def test_a_refresh_without_its_marker_does_not_conform(world, monkeypatch):
    from mainframe_rag.ingest import run_ingest

    real = run_ingest.write_completion
    world.edit(1)
    monkeypatch.setattr(run_ingest, "write_completion",
                        lambda *a, **k: None if _alpha_marker(*a, **k) else real(*a, **k))
    with pytest.raises(Disagreement, match=MUTANT["u5"]):
        world.run()


def test_a_run_that_does_not_record_the_document_does_not_conform(world, monkeypatch):
    from mainframe_rag.ingest import run_ingest

    real = run_ingest.append_record
    world.edit(1)
    monkeypatch.setattr(run_ingest, "append_record",
                        lambda progress, record: None if record.path.endswith(TRACKED) else real(progress, record))
    with pytest.raises(Disagreement, match=MUTANT["append"]):
        world.run()


def test_a_gate_without_its_residue_guards_does_not_conform(world, monkeypatch):
    # Two guards refuse unmarked points at the cutover: the residue audit of
    # the coverage gate and the source catalog's revision-to-marker match.
    from mainframe_rag.ingest import catalog, publish

    world.edit(1)
    assert world.run("--dry-run") == 0
    finalize = catalog._finalize_source_catalog
    monkeypatch.setattr(publish, "audit_unmarked_residue", lambda *a, **k: [])
    monkeypatch.setattr(catalog, "_finalize_source_catalog",
                        lambda markers, acc: finalize(markers, {r: a for r, a in acc.items() if r in markers}))
    with pytest.raises(Disagreement, match=MUTANT["gate"]):
        world.run()
