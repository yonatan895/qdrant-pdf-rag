"""Issue #361 step 2: revision-keyed selectors, locks, completions, chunk ids.

Two source revisions sharing a printed doc_id coexist; refresh replaces by
inventory lineage; crash residue is swept; revision-less (pre-revision)
points refuse the refresh. Every destructive test asserts the untouched sibling, not
just the changed revision.
"""

from __future__ import annotations

import uuid
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import pytest
from qdrant_client import models

from mainframe_rag.ingest.completion import (
    UnsupportedLegacyDataError,
    completion_collection_name,
    completion_point_id,
    doc_generation_id,
    is_doc_complete,
    is_revision_committed,
    read_completion,
)
from mainframe_rag.ingest.identity import source_rev_key
from mainframe_rag.ingest.qdrant_io import delete_by_revision, stored_doc_revisions
from mainframe_rag.ingest.rules_version import extraction_rules_version
from tests.helpers_ingest_local import PointStore, chunks, parsed_doc, settings, vectors

_settings = partial(settings, batch_size=16)
_parsed = partial(parsed_doc, doc_id="reference", vendor="vendor-a",
                  product="product-x", version="1.0")
_chunks = partial(chunks, doc_id="reference", rev="rev")
_vectors = vectors


def _rev(vendor, product, version, sha) -> str:
    return source_rev_key(vendor, product, version, sha)


class RevisionFake(PointStore):
    """Collection-keyed point store; main_ids/main_revs are the per-document
    views the revision assertions read (alias/snapshot behavior is not used
    here, so this stays a plain store)."""

    def main_ids(self, collection, doc_id):
        return {str(p.id) for p in self.points_for(collection, doc_id=doc_id)}

    def main_revs(self, collection, doc_id):
        return {
            (p.payload or {}).get("source_rev")
            for p in self.points_for(collection, doc_id=doc_id)
        }


def _upsert_one(monkeypatch, fake, parsed, chunks, settings=None,
                src_labels="||", lineage_rev=None, ancestor=None):
    from mainframe_rag.ingest import run_ingest
    from mainframe_rag.ingest.run_ingest import _DocLocks, _upsert_one

    settings = settings or _settings()
    monkeypatch.setattr(run_ingest, "_get_qdrant", lambda s: fake)
    return _upsert_one(parsed, chunks, _vectors(len(chunks)), settings, _DocLocks(),
                       None, False, src_labels=src_labels,
                       lineage_revs=frozenset({lineage_rev} if lineage_rev else ()),
                       ancestor=ancestor)


SHA_A1 = "a1" * 32
SHA_B1 = "b1" * 32
REV_A = _rev("vendor-a", "product-x", "1.0", SHA_A1)
REV_B = _rev("vendor-b", "product-y", "2.0", SHA_B1)


def _complete(settings, fake, doc_id, sha, rev, labels="||"):
    return is_doc_complete(
        fake, settings, doc_id, sha256=sha,
        rules_v=extraction_rules_version(), source_labels=labels, source_rev=rev,
    )


def fake_point_rev(fake, collection, pid):
    for p in fake._points.get(collection, []):
        if str(p.id) == pid:
            return (p.payload or {}).get("source_rev")
    raise AssertionError(f"point {pid} missing")


@pytest.mark.parametrize("first", ["a", "b"])
def test_two_vendors_coexist_either_order(monkeypatch, first):
    """Acceptance: distinct revisions never delete each other merely because
    the printed doc_id matches — in either ingest order, with no lineage
    (separate runs / fresh inventory)."""
    settings = _settings()
    fake = RevisionFake()
    order = ["a", "b"] if first == "a" else ["b", "a"]
    specs = {
        "a": _parsed(sha=SHA_A1, vendor="vendor-a", product="product-x", version="1.0"),
        "b": _parsed(sha=SHA_B1, vendor="vendor-b", product="product-y", version="2.0"),
    }
    revs = {"a": REV_A, "b": REV_B}
    for key in order:
        status, _ = _upsert_one(
            monkeypatch, fake, specs[key],
            _chunks(rev=revs[key], tag=f"edition-{key}"), settings,
        )
        assert status == "upserted"
    coll = settings.qdrant_collection
    ids_a = {p for p in fake.main_ids(coll, "reference")
             if (fake_point_rev(fake, coll, p) == REV_A)}
    ids_b = {p for p in fake.main_ids(coll, "reference")
             if (fake_point_rev(fake, coll, p) == REV_B)}
    assert len(ids_a) == 3 and len(ids_b) == 3
    assert ids_a.isdisjoint(ids_b), "revisions must mint distinct point ids"
    assert fake.main_revs(coll, "reference") == {REV_A, REV_B}
    # Same printed family key on both (citations / family search intact).
    for p in fake._points[coll]:
        assert (p.payload or {})["doc_id"] == "reference"
    # Independent verification per revision.
    assert _complete(settings, fake, "reference", SHA_A1, REV_A)
    assert _complete(settings, fake, "reference", SHA_B1, REV_B)
    # Independent markers with distinct point ids.
    name = completion_collection_name(settings)
    markers = fake._points.get(name, [])
    assert len(markers) == 2
    assert len({str(p.id) for p in markers}) == 2
    # Marker ids and reads are scoped per revision AND generation.
    id_a = completion_point_id(coll, "reference", REV_A, _gen_id(settings, SHA_A1))
    id_b = completion_point_id(coll, "reference", REV_B, _gen_id(settings, SHA_B1))
    assert id_a != id_b
    assert read_completion(fake, settings, "reference", source_rev=REV_A,
                           generation_id=_gen_id(settings, SHA_A1)) is not None
    assert read_completion(fake, settings, "reference", source_rev=REV_A,
                           generation_id=_gen_id(settings, SHA_B1)) is None


def test_update_one_revision_leaves_other_untouched(monkeypatch):
    """Acceptance: refreshing A by lineage replaces exactly A's points and
    markers; B's ids, content, and completion are byte-identical."""
    settings = _settings()
    fake = RevisionFake()
    coll = settings.qdrant_collection
    _upsert_one(monkeypatch, fake, _parsed(sha=SHA_A1, vendor="vendor-a",
                product="product-x", version="1.0"),
                _chunks(rev=REV_A, tag="A-v1"), settings)
    _upsert_one(monkeypatch, fake, _parsed(sha=SHA_B1, vendor="vendor-b",
                product="product-y", version="2.0"),
                _chunks(rev=REV_B, tag="B-v1"), settings)
    before_b = {
        str(p.id): dict(p.payload or {})
        for p in fake._points[coll]
        if (p.payload or {}).get("source_rev") == REV_B
    }
    marker_b_before = read_completion(
        fake, settings, "reference", source_rev=REV_B,
        generation_id=_gen_id(settings, SHA_B1),
    )
    assert marker_b_before is not None

    sha_a2 = "a2" * 32
    rev_a2 = _rev("vendor-a", "product-x", "1.0", sha_a2)
    status, _ = _upsert_one(
        monkeypatch, fake,
        _parsed(sha=sha_a2, vendor="vendor-a", product="product-x", version="1.0"),
        _chunks(rev=rev_a2, tag="A-v2"), settings, lineage_rev=REV_A,
    )
    assert status == "upserted"
    after_b = {
        str(p.id): dict(p.payload or {})
        for p in fake._points[coll]
        if (p.payload or {}).get("source_rev") == REV_B
    }
    assert after_b == before_b, "sibling revision must be byte-identical"
    assert _complete(settings, fake, "reference", SHA_B1, REV_B)
    assert _complete(settings, fake, "reference", sha_a2, rev_a2)
    assert read_completion(
        fake, settings, "reference", source_rev=REV_B,
        generation_id=_gen_id(settings, SHA_B1),
    ).generation_id == marker_b_before.generation_id
    assert fake.main_revs(coll, "reference") == {rev_a2, REV_B}


def test_lineage_replaces_a_revision_printed_under_another_doc_id(monkeypatch):
    """Issue #1006 (S2-6): lineage is the path's previous source revision,
    independent of the printed doc_id. A reissue that prints a new form
    number deletes exactly that revision, points and markers, and leaves a
    coexisting revision of the old document untouched."""
    settings = _settings()
    fake = RevisionFake()
    coll = settings.qdrant_collection
    _upsert_one(monkeypatch, fake, _parsed(doc_id="GX28-1234", sha=SHA_A1),
                _chunks(doc_id="GX28-1234", rev=REV_A, tag="old"), settings)
    _upsert_one(monkeypatch, fake, _parsed(doc_id="GX28-1234", sha=SHA_B1, vendor="vendor-b",
                product="product-y", version="2.0"),
                _chunks(doc_id="GX28-1234", rev=REV_B, tag="sibling"), settings)
    sha_new = "c3" * 32
    rev_new = _rev("vendor-a", "product-x", "1.0", sha_new)
    status, _ = _upsert_one(
        monkeypatch, fake, _parsed(doc_id="SC33-5678", sha=sha_new),
        _chunks(doc_id="SC33-5678", rev=rev_new, tag="reissue"), settings, lineage_rev=REV_A,
    )
    assert status == "upserted"
    assert fake.main_revs(coll, "GX28-1234") == {REV_B}
    assert fake.main_revs(coll, "SC33-5678") == {rev_new}
    markers = fake._points.get(completion_collection_name(settings), [])
    assert {p.payload["source_rev"] for p in markers} == {REV_B, rev_new}
    assert _complete(settings, fake, "GX28-1234", SHA_B1, REV_B)


def _gen_id(settings, sha, labels="||"):
    return doc_generation_id(settings, sha, extraction_rules_version(), labels)


def test_refresh_without_lineage_adds_and_leaves_committed(monkeypatch):
    """The lineage rule, documented: without inventory lineage a committed
    sibling is coexistence (left alone) — replacement needs lineage."""
    settings = _settings()
    fake = RevisionFake()
    _upsert_one(monkeypatch, fake, _parsed(sha=SHA_A1, vendor="vendor-a",
                product="product-x", version="1.0"),
                _chunks(rev=REV_A, tag="A-v1"), settings)
    sha_a2 = "a2" * 32
    rev_a2 = _rev("vendor-a", "product-x", "1.0", sha_a2)
    status, _ = _upsert_one(
        monkeypatch, fake,
        _parsed(sha=sha_a2, vendor="vendor-a", product="product-x", version="1.0"),
        _chunks(rev=rev_a2, tag="A-v2"), settings,
    )
    assert status == "upserted"
    coll = settings.qdrant_collection
    assert fake.main_revs(coll, "reference") == {REV_A, rev_a2}
    assert _complete(settings, fake, "reference", SHA_A1, REV_A)
    assert _complete(settings, fake, "reference", sha_a2, rev_a2)


def test_inherited_committed_sibling_is_left_alone(monkeypatch):
    """Issue #1004 (S2-4): staging is cloned from live, so a committed sibling
    revision's marker targets the live physical. Its points still verify in
    staging; without lineage it is coexistence, never residue to sweep."""
    live = _settings(qdrant_collection="gen_live")
    staging = _settings(qdrant_collection="gen_staging")
    fake = RevisionFake()
    _upsert_one(monkeypatch, fake, _parsed(sha=SHA_A1, vendor="vendor-a",
                product="product-x", version="1.0"),
                _chunks(rev=REV_A, tag="A-v1"), live)
    # The clone: every point and marker copied verbatim into staging.
    fake._points["gen_staging"] = list(fake._points["gen_live"])
    fake._points[completion_collection_name(staging)] = list(
        fake._points[completion_collection_name(live)]
    )
    before = {str(p.id): dict(p.payload or {}) for p in fake._points["gen_staging"]}
    assert is_revision_committed(fake, staging, "reference", REV_A, ancestor="gen_live")
    assert not is_revision_committed(fake, staging, "reference", REV_A, ancestor="gen_other")
    status, _ = _upsert_one(
        monkeypatch, fake,
        _parsed(sha=SHA_B1, vendor="vendor-b", product="product-y", version="2.0"),
        _chunks(rev=REV_B, tag="B-v1"), staging, ancestor="gen_live",
    )
    assert status == "upserted"
    assert fake.main_revs("gen_staging", "reference") == {REV_A, REV_B}
    kept = {str(p.id): dict(p.payload or {}) for p in fake._points["gen_staging"]
            if (p.payload or {}).get("source_rev") == REV_A}
    assert kept == before, "the committed sibling must be byte-identical"


def test_crash_residue_without_completion_is_swept(monkeypatch):
    """Points without a marker are residue, never a revision: a later
    refresh deletes them without lineage."""
    from mainframe_rag.ingest.qdrant_io import upsert_chunks

    settings = _settings()
    fake = RevisionFake()
    parsed_old = _parsed(sha=SHA_A1, vendor="vendor-a", product="product-x", version="1.0")
    upsert_chunks(fake, settings, parsed_old, _chunks(rev=REV_A, tag="A-old"), _vectors(3))
    assert not is_revision_committed(fake, settings, "reference", REV_A)
    status, _ = _upsert_one(
        monkeypatch, fake,
        _parsed(sha=SHA_B1, vendor="vendor-b", product="product-y", version="2.0"),
        _chunks(rev=REV_B, tag="B-v1"), settings,
    )
    assert status == "upserted"
    assert fake.main_revs(settings.qdrant_collection, "reference") == {REV_B}


def test_swept_residue_revision_takes_its_markers(monkeypatch):
    """Issue #1005 (S2-5): a sibling whose marker no longer verifies (a point
    is missing) is residue and is swept. Its markers go with its points, so
    the sweep never leaves a zero-point marker behind to block a later
    representation migration."""
    settings = _settings()
    fake = RevisionFake()
    coll = settings.qdrant_collection
    _upsert_one(monkeypatch, fake, _parsed(sha=SHA_A1, vendor="vendor-a",
                product="product-x", version="1.0"),
                _chunks(rev=REV_A, tag="A-v1"), settings)
    damaged = next(p for p in fake._points[coll] if p.payload["source_rev"] == REV_A)
    fake._points[coll].remove(damaged)
    assert not is_revision_committed(fake, settings, "reference", REV_A)
    status, _ = _upsert_one(
        monkeypatch, fake,
        _parsed(sha=SHA_B1, vendor="vendor-b", product="product-y", version="2.0"),
        _chunks(rev=REV_B, tag="B-v1"), settings,
    )
    assert status == "upserted"
    assert fake.main_revs(coll, "reference") == {REV_B}
    markers = fake._points.get(completion_collection_name(settings), [])
    assert {p.payload["source_rev"] for p in markers} == {REV_B}, "orphaned marker left"


def _legacy_points(doc_id, sha, rules_v, n=3, tag="legacy"):
    return [
        models.PointStruct(
            id=f"legacy-{i}",
            vector={"dense": [0.1] * 4, "bm25": models.SparseVector(indices=[1], values=[1.0])},
            payload={"doc_id": doc_id, "sha256": sha, "rules_v": rules_v, "text": f"{tag} {i}"},
        )
        for i in range(n)
    ]


def _sourceless_marker(settings, chunks, sha):
    from mainframe_rag.ingest.completion import expected_digests

    n, ids_d, content_d = expected_digests(chunks)
    return models.PointStruct(
        id="sourceless-marker",
        vector={"dense": [0.0] * 256, "bm25": models.SparseVector(indices=[0], values=[1.0])},
        payload={
            "doc_id": "reference", "sha256": sha, "rules_v": extraction_rules_version(),
            "target_collection": settings.qdrant_collection,
            "generation_id": _gen_id(settings, sha), "expected_chunks": n,
            "chunk_ids_digest": ids_d, "content_digest": content_d, "embed_mode": "hash",
        },
    )


@pytest.mark.parametrize("history", ["sole", "with-marker", "beside-named"])
def test_sourceless_points_refuse_refresh_without_mutation(monkeypatch, history):
    """Pre-revision points are unsupported: whether they are the sole history,
    carry a matching sourceless marker (no lazy skip) or sit beside a named
    revision, the refresh refuses before any delete or upsert. The report
    names the document only — no point text or filesystem detail."""
    settings = _settings()
    fake = RevisionFake()
    coll = settings.qdrant_collection
    rules_v = extraction_rules_version()
    if history == "beside-named":
        _upsert_one(monkeypatch, fake, _parsed(sha=SHA_B1, vendor="vendor-b",
                    product="product-y", version="2.0"),
                    _chunks(rev=REV_B, tag="B-v1"), settings)
    fake.upsert(coll, points=_legacy_points("reference", SHA_A1, rules_v, tag="stray"))
    if history == "with-marker":
        fake.upsert(completion_collection_name(settings),
                    points=[_sourceless_marker(settings, _chunks(rev=REV_A, n=3, tag="A-v1"), SHA_A1)])
    deletes_before, upserts_before = fake.deletes, fake.upserts
    with pytest.raises(UnsupportedLegacyDataError) as excinfo:
        _upsert_one(
            monkeypatch, fake,
            _parsed(sha=SHA_A1, vendor="vendor-a", product="product-x", version="1.0"),
            _chunks(rev=REV_A, n=3, tag="A-v1"), settings,
        )
    assert fake.deletes == deletes_before and fake.upserts == upserts_before
    message = str(excinfo.value)
    assert "reference" in message and "new collection" in message
    assert "/tmp" not in message and "stray 0" not in message
    assert {"legacy-0", "legacy-1", "legacy-2"} <= fake.main_ids(coll, "reference")


def test_stored_doc_revisions_and_delete_by_revision(monkeypatch):
    settings = _settings()
    fake = RevisionFake()
    coll = settings.qdrant_collection
    assert stored_doc_revisions(fake, settings, "reference") == set()
    _upsert_one(monkeypatch, fake, _parsed(sha=SHA_A1, vendor="vendor-a",
                product="product-x", version="1.0"),
                _chunks(rev=REV_A, tag="A"), settings)
    fake.upsert(coll, points=_legacy_points("reference", "ff" * 32,
                                            extraction_rules_version(), tag="stray"))
    assert stored_doc_revisions(fake, settings, "reference") == {REV_A, None}
    delete_by_revision(fake, settings, REV_A)
    remaining = fake.main_ids(coll, "reference")
    assert remaining == {"legacy-0", "legacy-1", "legacy-2"}
    assert _complete(settings, fake, "reference", SHA_A1, REV_A) is False


def test_plan_refresh_deletes_matrix(monkeypatch):
    from mainframe_rag.ingest.completion import plan_refresh_deletes

    settings = _settings()
    fake = RevisionFake()
    # Empty store: nothing to delete.
    assert plan_refresh_deletes(fake, settings, "reference", REV_A, frozenset()) == set()
    _upsert_one(monkeypatch, fake, _parsed(sha=SHA_A1, vendor="vendor-a",
                product="product-x", version="1.0"),
                _chunks(rev=REV_A, tag="A"), settings)
    # Stale current revision always replaced, even without lineage.
    assert plan_refresh_deletes(fake, settings, "reference", REV_A, frozenset()) == {REV_A}
    # Lineage replaces precisely.
    rev_a2 = _rev("vendor-a", "product-x", "1.0", "a2" * 32)
    assert plan_refresh_deletes(fake, settings, "reference", rev_a2, {REV_A}) == {REV_A}


def test_plan_refresh_deletes_replaces_every_stored_lineage_revision(monkeypatch):
    """Lineage is a set. Every stored lineage revision other than
    the walked one is replaced; a lineage revision stored nowhere is not."""
    from mainframe_rag.ingest.completion import plan_refresh_deletes

    settings = _settings()
    fake = RevisionFake()
    rev_a2 = _rev("vendor-a", "product-x", "1.0", "a2" * 32)
    rev_a3 = _rev("vendor-a", "product-x", "1.0", "a3" * 32)
    gone = _rev("vendor-a", "product-x", "1.0", "a4" * 32)
    _upsert_one(monkeypatch, fake, _parsed(sha=SHA_A1), _chunks(rev=REV_A, tag="A1"), settings)
    _upsert_one(monkeypatch, fake, _parsed(sha="a2" * 32), _chunks(rev=rev_a2, tag="A2"), settings)
    lineage = {REV_A, rev_a2, rev_a3, gone}
    assert plan_refresh_deletes(fake, settings, "reference", rev_a3, lineage) == {REV_A, rev_a2}
    # The walked revision alone is still lineage: committed others stay.
    assert plan_refresh_deletes(fake, settings, "reference", rev_a3, {rev_a3}) == set()


def _record(path, sha, status, source_rev=None, doc_id="DOC"):
    from mainframe_rag.ingest.inventory import InventoryRecord

    return InventoryRecord(path=path, sha256=sha, doc_id=doc_id, status=status,
                           source_rev=source_rev)


def test_lineage_covers_every_complete_revision_plus_the_latest(tmp_path):
    """A failed, empty or dry latest record does not erase the
    revisions the path's complete records stamped. Older ledger lines (no
    source_rev field) and a torn line are read as they are."""
    from mainframe_rag.ingest.inventory import (
        append_record,
        complete_revision_history,
        load_inventory,
        refresh_lineage,
    )

    progress = tmp_path / "inv.jsonl"
    progress.write_text('{"path": "/c/p.pdf", "sha256": "' + "0" * 64 + '", "status": "upserted"}\n')
    rev_b = _rev("v", "p", "1", "b" * 64)
    rev_c = _rev("v", "p", "1", "c" * 64)
    for rec in (
        _record("/c/p.pdf", SHA_A1, "upserted", REV_A),
        _record("/c/p.pdf", SHA_A1, "skipped", REV_A),
        _record("/c/p.pdf", "b" * 64, "error", rev_b),
        _record("/c/p.pdf", "b" * 64, "empty", rev_b),
        _record("/c/p.pdf", "c" * 64, "error"),
        _record("/c/p.pdf", "c" * 64, "dry", rev_c),
    ):
        append_record(progress, rec)
    with open(progress, "a", encoding="utf-8") as f:
        f.write('{"path": "/c/p.pdf", "sha')  # torn final line
    history = complete_revision_history(progress)
    assert history == {"/c/p.pdf": {REV_A: SHA_A1}}
    lineage = refresh_lineage(load_inventory(progress), history, [("/c/p.pdf", "c" * 64)])
    assert lineage == {"/c/p.pdf": frozenset({REV_A, rev_c})}


@pytest.mark.parametrize("latest", [
    {"status": "error"},
    {"status": "error", "source_rev": "x"},
    {"status": "empty", "source_rev": "x"},
    {"status": "dry", "source_rev": "x"},
])
def test_a_path_without_a_complete_record_keeps_its_previous_lineage(tmp_path, latest):
    """With no complete record the lineage is exactly the older
    latest-record-only value, the latest record's source_rev (or none)."""
    from mainframe_rag.ingest.inventory import (
        append_record,
        complete_revision_history,
        load_inventory,
        refresh_lineage,
    )

    progress = tmp_path / "inv.jsonl"
    rev = {"x": _rev("v", "p", "1", "d" * 64)}.get(latest.get("source_rev"))
    append_record(progress, _record("/c/q.pdf", "e" * 64, "error"))
    append_record(progress, _record("/c/q.pdf", "d" * 64, latest["status"], rev))
    inventory = load_inventory(progress)
    lineage = refresh_lineage(inventory, complete_revision_history(progress), [("/c/q.pdf", "d" * 64)])
    previous = {path: rec.source_rev for path, rec in inventory.items()}  # latest-record-only rule
    assert lineage == {"/c/q.pdf": frozenset({previous["/c/q.pdf"]} - {None})}


@pytest.mark.parametrize("claim", ["other_latest", "other_history", "walked_bytes"])
def test_history_lineage_never_names_a_revision_another_path_claims(tmp_path, claim):
    """Cross-path guard: one path's history never replaces a
    revision another path names or walks the same bytes for. The latest
    record's own revision keeps its latest-record-only meaning."""
    from mainframe_rag.ingest.inventory import (
        append_record,
        complete_revision_history,
        load_inventory,
        refresh_lineage,
    )

    progress = tmp_path / "inv.jsonl"
    rev_b = _rev("v", "p", "1", "b" * 64)
    append_record(progress, _record("/c/p.pdf", SHA_A1, "upserted", REV_A))
    append_record(progress, _record("/c/p.pdf", "b" * 64, "upserted", rev_b))
    append_record(progress, _record("/c/p.pdf", "c" * 64, "error"))
    walked = [("/c/p.pdf", "c" * 64)]
    if claim == "other_latest":
        append_record(progress, _record("/c/q.pdf", SHA_A1, "upserted", REV_A, doc_id="Q"))
    elif claim == "other_history":
        append_record(progress, _record("/c/q.pdf", SHA_A1, "skipped", REV_A, doc_id="Q"))
        append_record(progress, _record("/c/q.pdf", "f" * 64, "error", doc_id="Q"))
    else:
        walked.append(("/c/q.pdf", SHA_A1))
    lineage = refresh_lineage(load_inventory(progress), complete_revision_history(progress), walked)
    assert lineage["/c/p.pdf"] == frozenset({rev_b})


def test_foreign_target_marker_never_certifies_a_revision(monkeypatch):
    """#1039: a marker whose target_collection is another collection must not
    certify this target's points; refresh still plans the delete."""
    from mainframe_rag.ingest.completion import plan_refresh_deletes

    settings = _settings()
    fake = RevisionFake()
    _upsert_one(monkeypatch, fake, _parsed(sha=SHA_A1, vendor="vendor-a",
                product="product-x", version="1.0"),
                _chunks(rev=REV_A, tag="A"), settings)
    # Control: its own committed marker makes the revision coexistence-safe.
    assert is_revision_committed(fake, settings, "reference", REV_A)
    assert plan_refresh_deletes(fake, settings, "reference", REV_B, frozenset()) == set()
    markers = fake._points[completion_collection_name(settings)]
    doc_markers = [p for p in markers if (p.payload or {}).get("doc_id") == "reference"]
    assert len(doc_markers) == 1
    doc_markers[0].payload["target_collection"] = "some_other_collection"
    assert not is_revision_committed(fake, settings, "reference", REV_A)
    assert plan_refresh_deletes(fake, settings, "reference", REV_B, frozenset()) == {REV_A}


def test_triple_variant_refresh_retires_old_marker(monkeypatch):
    """Same bytes+labels under another CLI triple: the same revision
    re-certifies (points overwritten idempotently — same chunk ids), and
    the refresh retires the previous triple's marker, so exactly one
    marker certifies the revision at any time."""
    from mainframe_rag.ingest.completion import source_labels

    settings = _settings()
    fake = RevisionFake()
    coll = settings.qdrant_collection
    parsed = _parsed(doc_id="DOC1")
    rev = _rev("v", "p", "1", "a" * 64)
    assert _upsert_one(monkeypatch, fake, parsed, _chunks(doc_id="DOC1", rev=rev, tag="t1"),
                       settings, src_labels=source_labels(None, None, None))[0] == "upserted"
    assert _upsert_one(monkeypatch, fake, parsed, _chunks(doc_id="DOC1", rev=rev, tag="t1"),
                       settings, src_labels=source_labels(None, "Solaris", None))[0] == "upserted"
    name = completion_collection_name(settings)
    markers = [p for p in fake._points.get(name, [])]
    assert len(markers) == 1, "refresh retires the previous triple's marker"
    assert len(fake.main_ids(coll, "DOC1")) == 3, "same chunk ids overwritten, never duplicated"
    assert _upsert_one(monkeypatch, fake, parsed, _chunks(doc_id="DOC1", rev=rev, tag="t1"),
                       settings, src_labels=source_labels("IBM", None, None),
                       lineage_rev=rev)[0] == "upserted"
    markers = [p for p in fake._points.get(name, [])]
    assert len(markers) == 1
    assert markers[0].payload["generation_id"].endswith(source_labels("IBM", None, None))


def test_marker_listing_paginates_past_old_cap():
    """Review fix: marker reads paginate to exhaustion — 150 markers under
    one doc_id are all visible with a 100-point page, and a revision delete
    removes exactly its own marker (a fixed 100-cap silently dropped both
    reads and invalidations)."""
    from mainframe_rag.ingest.completion import (
        _doc_markers,
        delete_completion,
        write_completion,
    )

    settings = _settings(ingest_scan_page_size=100)
    fake = RevisionFake()
    revs = [_rev("v", "p", "1", f"{i:064x}") for i in range(150)]
    for i, rev in enumerate(revs):
        write_completion(
            fake, settings, doc_id="D", sha256=f"{i:064x}",
            rules_v="r" * 16, source_labels="cli", source_rev=rev,
            expected_chunks=1, chunk_ids_digest="c" * 16, content_digest="d" * 16,
        )
    assert len(_doc_markers(fake, settings, "D")) == 150
    delete_completion(fake, settings, "D", source_rev=revs[0])
    remaining = _doc_markers(fake, settings, "D")
    assert len(remaining) == 149
    assert {m.source_rev for m in remaining} == set(revs[1:])


def _keyword_matches(payload: dict, flt) -> bool:
    """Qdrant keyword-filter semantics over one stored payload (issue #361
    closure): MatchValue needs equality, MatchAny needs membership (or any
    overlap for list payloads). The retrieval doubles return canned points
    without applying filters, so the revision-partition assertion below
    evaluates the real built filter against the real stored payloads."""
    for cond in flt.must:
        assert isinstance(cond, models.FieldCondition), type(cond)
        value = (payload or {}).get(cond.key)
        match = cond.match
        if isinstance(match, models.MatchValue):
            if value != match.value:
                return False
        elif isinstance(match, models.MatchAny):
            options = set(match.any)
            if isinstance(value, list):
                if options.isdisjoint(value):
                    return False
            elif value not in options:
                return False
        else:  # pragma: no cover
            raise TypeError(f"unsupported match shape: {type(match)}")
    return True


def test_coexisting_revisions_filter_by_exact_product_version(monkeypatch):
    """Acceptance (#361 req 1 + proposed version-filter test): two editions
    sharing one printed form identifier stay independently retrievable with
    exact product/version filters, while the family filter still sees both
    — and a stored point's payload formats to a valid family citation."""
    from mainframe_rag.agent.cites import CITATION_LINE_RE
    from mainframe_rag.retrieve.filters import build_filter, parse_query
    from mainframe_rag.retrieve.query import format_citation

    family = "SA22-7592-05"
    settings = _settings()
    fake = RevisionFake()
    coll = settings.qdrant_collection
    _upsert_one(monkeypatch, fake, _parsed(doc_id=family, sha=SHA_A1, vendor="vendor-a",
                product="product-x", version="1.0"),
                _chunks(doc_id=family, rev=REV_A, tag="A"), settings)
    _upsert_one(monkeypatch, fake, _parsed(doc_id=family, sha=SHA_B1, vendor="vendor-b",
                product="product-y", version="2.0"),
                _chunks(doc_id=family, rev=REV_B, tag="B"), settings)
    points = [p for p in fake._points[coll]
              if (p.payload or {}).get("doc_id") == family]
    assert len(points) == 6

    ids = parse_query(family)
    assert ids.doc_ids == [family]
    flt_a = build_filter(ids, product="product-x", version="1.0")
    flt_b = build_filter(ids, product="product-y", version="2.0")
    flt_family = build_filter(ids)
    assert {c.key for c in flt_a.must} == {"doc_id", "product", "version"}

    hits_a = {str(p.id) for p in points if _keyword_matches(p.payload, flt_a)}
    hits_b = {str(p.id) for p in points if _keyword_matches(p.payload, flt_b)}
    hits_all = {str(p.id) for p in points if _keyword_matches(p.payload, flt_family)}
    rev_of = {str(p.id): (p.payload or {}).get("source_rev") for p in points}
    assert {rev_of[i] for i in hits_a} == {REV_A} and len(hits_a) == 3
    assert {rev_of[i] for i in hits_b} == {REV_B} and len(hits_b) == 3
    assert hits_a.isdisjoint(hits_b) and hits_all == hits_a | hits_b

    # Human-readable citation still keys on the printed family number.
    first_a = next(p for p in points if (p.payload or {}).get("source_rev") == REV_A)
    pl = first_a.payload or {}
    cite = format_citation(pl["doc_id"], pl["title"], pl["heading_path"], pl["page_label"])
    assert cite.startswith(family + " ")
    m = CITATION_LINE_RE.match(cite)
    assert m is not None and m.group("doc_id") == family


def test_revision_locks_serialize_same_revision_only():
    """#361 closure: same-revision writers share one lock (mutual exclusion,
    including across threads); coexisting revisions under one doc_id take
    different locks and never block each other. Event-ordered — no sleeps."""
    import threading

    from mainframe_rag.ingest.run_ingest import _DocLocks

    locks = _DocLocks()
    held = threading.Event()
    release = threading.Event()
    seen: dict = {}

    def worker():
        lk = locks.get(REV_A)
        seen["lk"] = lk
        lk.acquire()
        held.set()
        assert release.wait(timeout=10)
        lk.release()

    t = threading.Thread(target=worker)
    t.start()
    try:
        assert held.wait(timeout=10)
        assert seen["lk"] is locks.get(REV_A)
        # Same revision: exclusive while held.
        assert locks.get(REV_A).acquire(blocking=False) is False
        # Coexisting revision: a different, unblocked lock.
        other = locks.get(REV_B)
        assert other is not locks.get(REV_A)
        assert other.acquire(blocking=False) is True
        other.release()
    finally:
        release.set()
        t.join(timeout=10)
    assert not t.is_alive()
    assert locks.get(REV_A).acquire(blocking=False) is True
    locks.get(REV_A).release()


def _isolate_worker_state(monkeypatch, run_ingest) -> None:
    """_parse_one caches per-worker state in module globals; isolate them so an
    in-process call cannot leak a Settings/embedder into later tests."""
    for name in ("_worker_settings", "_worker_embedder", "_worker_context_client",
                 "_worker_context_cache", "_worker_context_cache_path", "_worker_qdrant"):
        monkeypatch.setattr(run_ingest, name, None)


def _planned_and_published_revs(
    monkeypatch, root: Path, pdf: Path, progress: Path, *, labels=(None, None, None),
):
    """Issues #839/#986: the source revision the build path stores for `pdf`,
    taken from its real producers (the planned task through `_parse_one`'s
    inventory record and the stored point payload, never recomputed here), and
    proof that publication derives the same key: retiring exactly that revision
    while the file is still walked is a conflict. `labels` are the CLI
    vendor/product/version overrides, passed to both paths."""
    from mainframe_rag.ingest import run_ingest
    from mainframe_rag.ingest.inventory import append_record
    from mainframe_rag.ingest.payload import point_payload

    vendor, product, version = labels
    settings = _settings()
    rules_v = extraction_rules_version()
    plan = run_ingest._plan(
        root, progress, settings, client=None, prewalked=None, limit=None, dry_run=True,
        rules_v=rules_v, src_labels="||", force_reingest=False, resume_checkpoints=False,
        vendor=vendor, product=product, version=version, cache_path=None,
    )
    [task] = plan.tasks
    _isolate_worker_state(monkeypatch, run_ingest)
    record, parsed, chunks, _vectors, _contexts = run_ingest._parse_one(task)
    assert record.status != "error", record.error_type
    assert chunks, "the synthetic document must produce stored points"
    stored = {point_payload(parsed, chunk, rules_v)["source_rev"] for chunk in chunks}
    assert stored == {record.source_rev}, "inventory and stored payload disagree"
    # Issue #990: chunk ids and payloads share identity.parsed_source_rev
    # since the rules bump folded the copies; each id must still be the
    # documented key (docs/ingest.md §4) over the inventory's revision.
    for chunk in chunks:
        key = f"{record.source_rev}|{chunk.heading_path}|{chunk.page_start}|{chunk.ordinal}"
        assert chunk.chunk_id == str(uuid.uuid5(uuid.NAMESPACE_URL, key)), "point id drifted"
    built = record.source_rev
    append_record(progress, record.model_copy(update={"status": "upserted"}))

    def missed(*args, **kwargs):
        raise AssertionError("publication did not recognize the walked file's revision")

    monkeypatch.setattr(run_ingest, "resolve_publish_staging", missed)
    reader = SimpleNamespace(
        get_aliases=lambda: SimpleNamespace(aliases=[]),
        collection_exists=lambda name: False,
    )
    with pytest.raises(RuntimeError, match="still present in the walked corpus"):
        run_ingest._resolve_publication(
            reader, root, progress, settings, vendor=vendor, product=product, version=version,
            force_reingest=False, prewalked=[(task.path, task.sha256)],
            retire_docs=(f"{record.doc_id}@{built}",), rules_v=rules_v,
        )
    return record.doc_id, built


@pytest.mark.parametrize("case", ["cli_override", "path_layout", "unknown_vendor"])
def test_retirement_check_derives_the_revision_the_build_path_stores(
    monkeypatch, tmp_path, plain_pdf, case
):
    """Issue #986: for the same walked file, the retirement-conflict check
    derives the exact source revision the build path stored, under a CLI
    label override, the four-level path layout (#849) and the unknown-vendor
    fallback (no marker, outside the layout). Expected keys come from the
    labelling rules, not from the code under test."""
    import shutil

    from mainframe_rag.ingest.ibm_pdf import sha256_file

    rel, labels = {
        "cli_override": ("manuals/guide.pdf", ("Acme", "Widget", "1.0")),
        "path_layout": ("IBM/zOS/2.5/guide.pdf", (None, None, None)),
        "unknown_vendor": ("notes/guide.pdf", (None, None, None)),
    }[case]
    root = tmp_path / "corpus"
    pdf = root / rel
    pdf.parent.mkdir(parents=True)
    shutil.copy(plain_pdf, pdf)
    sha = sha256_file(pdf)
    doc_id, built = _planned_and_published_revs(
        monkeypatch, root, pdf, tmp_path / "inventory.jsonl", labels=labels
    )
    assert doc_id == "guide", "filename-stem identity"
    if case == "cli_override":
        assert built == source_rev_key("Acme", "Widget", "1.0", sha)
    elif case == "path_layout":
        assert built == source_rev_key("IBM", "zOS", "2.5", sha)
    else:
        vendor, _product, _version, digest = built.split("|")
        assert (vendor, digest) == ("unknown", sha)


def test_vendor_is_resolved_below_the_corpus_root_on_both_ingest_paths(monkeypatch, tmp_path, plain_pdf):
    """Issue #839: one file under the same corpus-relative path gets one
    source revision whatever the mount is called, and publication computes
    the revision the build path stored. Before the fix the build path
    matched vendor markers against the absolute path ("precisely" in the
    mount gave Precisely) while publication took the layout's IBM, so a
    retirement of the walked revision went unnoticed."""
    import shutil

    revs = {}
    for mount in ("precisely", "plain"):
        root = tmp_path / mount
        pdf = root / "IBM" / "zOS" / "2.5" / "guide.pdf"
        pdf.parent.mkdir(parents=True)
        shutil.copy(plain_pdf, pdf)
        _doc_id, revs[mount] = _planned_and_published_revs(
            monkeypatch, root, pdf, tmp_path / f"{mount}.jsonl"
        )
    sha = revs["plain"].rsplit("|", 1)[1]
    assert revs["precisely"] == revs["plain"] == source_rev_key("IBM", "zOS", "2.5", sha)


def test_retirement_check_keys_a_pipe_labelled_walked_file_by_its_escaped_revision(monkeypatch, tmp_path, plain_pdf):
    """#990 item 1 (supersedes the #878 refusal): a published document whose
    file moved under a directory containing `|` now ingests under an escaped
    key. Retiring the old revision by name is not blocked by the moved file
    (its key differs), the old inventory record stays untouched, and the
    worker stores the moved file under the escaped key."""
    import shutil

    from mainframe_rag.ingest import run_ingest
    from mainframe_rag.ingest.ibm_pdf import sha256_file
    from mainframe_rag.ingest.inventory import InventoryRecord, append_record, load_inventory

    root = tmp_path / "corpus"
    pdf = root / "IBM" / "zOS|x" / "2.5" / "guide.pdf"
    pdf.parent.mkdir(parents=True)
    shutil.copy(plain_pdf, pdf)
    sha = sha256_file(pdf)
    doc_id = run_ingest.parse_pdf(
        pdf, vendor=None, product=None, version=None, corpus_root=root, sha256=sha
    ).doc_id
    progress = tmp_path / "inventory.jsonl"
    old = InventoryRecord(
        path=str(root / "IBM" / "zOS" / "2.5" / "guide.pdf"), sha256=sha, doc_id=doc_id,
        status="upserted", source_rev=source_rev_key("IBM", "zOS", "2.5", sha),
    )
    append_record(progress, old)

    # _parse_one caches per-worker state in module globals; isolate them so the
    # in-process call cannot leak a Settings/embedder into later tests.
    for name in ("_worker_settings", "_worker_embedder", "_worker_context_client",
                 "_worker_context_cache", "_worker_context_cache_path", "_worker_qdrant"):
        monkeypatch.setattr(run_ingest, name, None)
    reached = []
    monkeypatch.setattr(
        run_ingest, "resolve_publish_staging", lambda *a, **k: reached.append(1) or ("staging", False)
    )
    reader = SimpleNamespace(
        get_aliases=lambda: SimpleNamespace(aliases=[]),
        collection_exists=lambda name: False,
    )
    res = run_ingest._resolve_publication(
        reader, root, progress, _settings(), vendor=None, product=None, version=None,
        force_reingest=False, prewalked=[(str(pdf), sha)],
        retire_docs=(f"{doc_id}@{old.source_rev}",),
        rules_v=extraction_rules_version(),
    )
    assert reached == [1] and doc_id in res.retire_plan
    assert load_inventory(progress)[old.path].source_rev == old.source_rev

    record, *_ = run_ingest._parse_one((str(pdf), None, None, None, str(root), sha, False, None))
    assert record.status != "error" and record.error_type is None
    assert record.source_rev == f"ibm|zos\\|x|2.5|{sha}" != old.source_rev
    assert (record.doc_id, record.pages > 0) == (doc_id, True)
