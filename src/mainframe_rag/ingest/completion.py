"""Document-generation completion markers, stored in `<collection>__completions`.

Chunk UUID5s permit replay, not completeness: a marker is written only after the stored points
verify (every batch acknowledged, or cloned points for a carried marker); without a valid
marker a document re-ingests, or is carried under the carry rule.
Contract: docs/ingest.md, "Completeness, publication and writer coordination"."""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import re
import time
import uuid
from collections.abc import Collection
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Any

from pydantic import BaseModel, Field, ValidationError
from qdrant_client import models

from mainframe_rag.config import Settings
from mainframe_rag.ingest.chunk import Chunk
from mainframe_rag.ingest.qdrant_io import (
    check_collection_distribution,
    collection_vector_configs,
    scroll_all_points,
    stored_doc_revisions,
)
from mainframe_rag.ingest.representation import (
    REEMBED_FIELDS,
    build_manifest,
    manifest_digest,
)
from mainframe_rag.ports import QdrantPoints, QdrantReader

_COMPLETION_SUFFIX = "__completions"

# Bump on any identity-scheme change: old markers then read as absent (one re-ingest).
REPRESENTATION_FINGERPRINT_VERSION = 2

_COMPLETION_KEYWORD_INDEXES = ("doc_id", "sha256", "rules_v", "generation_id", "target_collection")

# Text buffered by single-pass verification; documents past it verify by per-document scans.
DEFAULT_VERIFY_TEXT_BUDGET_BYTES = 64 * 1024 * 1024


@dataclass(frozen=True)
class CompletionSnapshot:
    """Single-scroll snapshot of `<collection>__completions`."""

    control_exists: bool
    raw_records: list[models.Record]
    markers_by_doc: dict[str, list[CompletionRecord]]

    def find_completion(
        self,
        doc_id: str,
        *,
        source_rev: str,
        generation_id: str,
        target_collection: str,
    ) -> CompletionRecord | None:
        for m in self.markers_by_doc.get(doc_id, ()):
            if (
                m.source_rev == source_rev
                and m.generation_id == generation_id
                and m.target_collection == target_collection
            ):
                return m
        return None


def prefetch_completions(client: QdrantReader, settings: Settings) -> CompletionSnapshot:
    """Read `<collection>__completions` once for batched skip/verification/catalog."""
    name = completion_collection_name(settings)
    if not client.collection_exists(name):
        return CompletionSnapshot(control_exists=False, raw_records=[], markers_by_doc={})
    raw = scroll_all_points(
        client,
        name,
        scroll_filter=None,
        with_payload=True,
        page_size=settings.ingest_scan_page_size,
    )
    by_doc: dict[str, list[CompletionRecord]] = {}
    for p in raw:
        try:
            marker = CompletionRecord.model_validate(p.payload or {})
        except ValidationError, ValueError:
            continue
        by_doc.setdefault(marker.doc_id, []).append(marker)
    return CompletionSnapshot(control_exists=True, raw_records=raw, markers_by_doc=by_doc)


@dataclass
class _DocPointsSummary:
    count: int = 0
    sha256s: set[Any] = field(default_factory=set)
    rules_vs: set[Any] = field(default_factory=set)
    chunks: list[tuple[str, str]] = field(default_factory=list)
    buffered_bytes: int = 0
    deferred: bool = False


@dataclass
class VerificationSnapshot:
    """Bounded-memory single-pass snapshot of the control and data collections; never
    caches the representation manifest state."""

    collection: str
    data_exists: bool
    completions: CompletionSnapshot
    pair_counts: dict[tuple[str | None, str | None], int]
    pair_samples: dict[tuple[str | None, str | None], list[str]]
    doc_points: dict[tuple[str, str], _DocPointsSummary]
    catalog_acc: dict[str, dict] | None = None
    catalog_error: str | None = None

    def has_stored_points(self, doc_id: str, source_rev: str) -> bool:
        return (doc_id, source_rev) in self.pair_counts

    def revisions_for_doc(self, doc_id: str) -> set[str | None]:
        return {rev for d, rev in self.pair_counts if d == doc_id}

    def verify_doc(
        self,
        client: QdrantReader,
        settings: Settings,
        doc_id: str,
        *,
        sha256: str,
        rules_v: str,
        source_labels: str,
        source_rev: str,
        required_manifest_digest: str | None = None,
    ) -> bool:
        expected_gen = doc_generation_id(settings, sha256, rules_v, source_labels)
        scoped = self.completions.find_completion(
            doc_id,
            source_rev=source_rev,
            generation_id=expected_gen,
            target_collection=settings.qdrant_collection,
        )
        if scoped is None:
            return False
        if required_manifest_digest is not None and scoped.manifest_digest != required_manifest_digest:
            return False
        if scoped.sha256 != sha256 or scoped.rules_v != rules_v:
            return False
        return self.verify_marker(client, settings, scoped)

    def verify_marker(self, client: QdrantReader, settings: Settings, marker: CompletionRecord) -> bool:
        """Whether this collection's points match `marker` (count, revision, digests). Never
        looks a marker up, so a carried ancestor marker verifies against THIS collection."""
        doc_id, source_rev = marker.doc_id, marker.source_rev
        sha256, rules_v = marker.sha256, marker.rules_v
        if marker.expected_chunks < 1:
            return False
        if not self.data_exists:
            return False
        summary = self.doc_points.get((doc_id, source_rev))
        if summary is None or summary.count != marker.expected_chunks:
            return False
        if summary.sha256s != {sha256} or summary.rules_vs != {rules_v}:
            return False
        if summary.deferred:
            return verify_doc_points(
                client,
                settings,
                doc_id,
                sha256=sha256,
                rules_v=rules_v,
                source_rev=source_rev,
                expected_chunks=marker.expected_chunks,
                chunk_ids_digest=marker.chunk_ids_digest,
                content_digest=marker.content_digest,
            )
        ids: list[str] = []
        texts: dict[str, str] = {}
        for pid, text in summary.chunks:
            ids.append(pid)
            texts[pid] = text
        ids.sort()
        return _match_digests(ids, texts, marker.chunk_ids_digest, marker.content_digest)


def prefetch_verification_state(
    client: QdrantReader,
    settings: Settings,
    *,
    include_catalog_fields: bool = False,
    completions: CompletionSnapshot | None = None,
    text_budget_bytes: int = DEFAULT_VERIFY_TEXT_BUDGET_BYTES,
    target_pairs: set[tuple[str, str]] | None = None,
) -> VerificationSnapshot:
    """Stream `<collection>` once (plus one `<collection>__completions` read)
    to feed stale-marker, coverage, residue, and optional catalog checks."""
    from mainframe_rag.ingest.catalog import (
        DATA_FIELDS,
        SourceCatalogError,
        accumulate_catalog_record,
    )

    comp = completions if completions is not None else prefetch_completions(client, settings)
    collection = settings.qdrant_collection
    pair_counts: dict[tuple[str | None, str | None], int] = {}
    pair_samples: dict[tuple[str | None, str | None], list[str]] = {}
    doc_points: dict[tuple[str, str], _DocPointsSummary] = {}
    catalog_acc: dict[str, dict] | None = {} if include_catalog_fields else None
    catalog_error: str | None = None

    if not client.collection_exists(collection):
        return VerificationSnapshot(
            collection=collection,
            data_exists=False,
            completions=comp,
            pair_counts=pair_counts,
            pair_samples=pair_samples,
            doc_points=doc_points,
            catalog_acc=catalog_acc,
            catalog_error=catalog_error,
        )

    fields = (
        list(dict.fromkeys((*DATA_FIELDS, "rules_v", "text")))
        if include_catalog_fields
        else ["doc_id", "source_rev", "sha256", "rules_v", "text"]
    )
    buffered_bytes = 0
    offset: int | str | uuid.UUID | None = None
    while True:
        page, offset = client.scroll(
            collection,
            scroll_filter=None,
            limit=settings.ingest_scan_page_size,
            with_payload=fields,
            offset=offset,
        )
        for p in page:
            payload = p.payload or {}
            raw_doc_id = payload.get("doc_id")
            raw_rev = payload.get("source_rev")
            pair_key = (raw_doc_id, raw_rev)
            pair_counts[pair_key] = pair_counts.get(pair_key, 0) + 1
            samples = pair_samples.setdefault(pair_key, [])
            if len(samples) < 3:
                samples.append(str(p.id))

            if isinstance(raw_doc_id, str) and raw_doc_id and isinstance(raw_rev, str) and raw_rev:
                doc_key = (raw_doc_id, raw_rev)
                if target_pairs is None or doc_key in target_pairs:
                    summary = doc_points.setdefault(doc_key, _DocPointsSummary())
                    summary.count += 1
                    if len(summary.sha256s) < 2:
                        summary.sha256s.add(payload.get("sha256"))
                    if len(summary.rules_vs) < 2:
                        summary.rules_vs.add(payload.get("rules_v"))
                    if not summary.deferred:
                        text = str(payload.get("text") or "")
                        text_len = len(text.encode("utf-8"))
                        if buffered_bytes + text_len <= text_budget_bytes:
                            summary.chunks.append((str(p.id), text))
                            summary.buffered_bytes += text_len
                            buffered_bytes += text_len
                        else:
                            buffered_bytes -= summary.buffered_bytes
                            summary.chunks.clear()
                            summary.buffered_bytes = 0
                            summary.deferred = True

            if catalog_acc is not None and catalog_error is None:
                try:
                    accumulate_catalog_record(catalog_acc, payload)
                except SourceCatalogError as exc:
                    catalog_error = str(exc)

        if offset is None or not page:
            break

    return VerificationSnapshot(
        collection=collection,
        data_exists=True,
        completions=comp,
        pair_counts=pair_counts,
        pair_samples=pair_samples,
        doc_points=doc_points,
        catalog_acc=catalog_acc,
        catalog_error=catalog_error,
    )


class CompletionRecord(BaseModel):
    """Verified publication marker for one document generation."""

    doc_id: str
    sha256: str
    rules_v: str
    target_collection: str
    generation_id: str
    expected_chunks: int = Field(ge=1)
    chunk_ids_digest: str
    content_digest: str
    embed_mode: str = ""
    embed_model: str | None = None
    dense_dim: int | None = None
    # Skip rides generation_id; this digest gates only a forced resume, so a query-prefix
    # change keeps skipping. Also the migration's commit-time residue proof.
    manifest_digest: str
    # Per-revision: coexisting revisions under one doc_id verify independently. Required:
    # sourceless markers fail validation and read as absent.
    source_rev: str
    finished_at: float = Field(default_factory=time.time)
    # Live generation this marker was carried from (cloned points verified, not re-embedded);
    # None, and omitted from the payload, for own writes. Forced resume never accepts it.
    carried_from: str | None = None


# The only fields a carry ancestor's marker may differ in (a chained carry inherits provenance).
CARRY_IGNORED_FIELDS = frozenset({"target_collection", "finished_at", "carried_from"})


def completion_collection_name(settings: Settings) -> str:
    return completion_collection_for(settings.qdrant_collection)


def completion_collection_for(collection: str) -> str:
    return f"{collection}{_COMPLETION_SUFFIX}"


def representation_fingerprint(settings: Settings, rules_v: str) -> str:
    """Versioned digest of the manifest's REEMBED_FIELDS projection (the tuple
    `compare_manifests` uses), so completion ids, staging names and the compatibility
    gate cannot drift; record-only fields such as the dense query prefix stay out."""
    manifest = build_manifest(settings, rules_v)
    projection = {field: getattr(manifest, field) for field in REEMBED_FIELDS}
    payload = json.dumps(projection, sort_keys=True, separators=(",", ":"))
    return (
        f"rp{REPRESENTATION_FINGERPRINT_VERSION}:"
        f"{hashlib.sha256(payload.encode('utf-8')).hexdigest()[:16]}"
    )


def doc_generation_id(settings: Settings, sha256: str, rules_v: str, source_labels: str) -> str:
    """Bind a source revision to its representation generation and CLI label triple: label
    overrides change payloads and embed headers, so one triple never satisfies another."""
    return f"{sha256}|{representation_fingerprint(settings, rules_v)}|{source_labels}"


def source_labels(vendor: str | None, product: str | None, version: str | None) -> str:
    """CLI source triple: the only ingest input that varies independently of file bytes."""
    return f"{vendor or ''}|{product or ''}|{version or ''}"


def expected_digests(chunks: list[Chunk]) -> tuple[int, str, str]:
    """(count, chunk-IDs digest, content digest), order-independent. Vectors derive from
    the text, so count, IDs and text together establish the representation."""
    ids = sorted(c.chunk_id for c in chunks)
    h_ids = hashlib.sha256()
    for cid in ids:
        h_ids.update(cid.encode("utf-8"))
        h_ids.update(b"\0")
    by_id = {c.chunk_id: c.text for c in chunks}
    h_content = hashlib.sha256()
    for cid in ids:
        h_content.update(cid.encode("utf-8"))
        h_content.update(b"\0")
        h_content.update(by_id[cid].encode("utf-8"))
        h_content.update(b"\0")
    return len(chunks), h_ids.hexdigest(), h_content.hexdigest()


def completion_point_id(
    target_collection: str, doc_id: str, source_rev: str | None, generation_id: str
) -> str:
    """Deterministic marker id, revision-scoped so revisions sharing a doc_id never collide."""
    rev = source_rev if source_rev is not None else ""
    key = f"completion|{target_collection}|{doc_id}|{rev}|{generation_id}"
    return str(uuid.uuid5(uuid.NAMESPACE_URL, key))


def ensure_completion_collection(client: QdrantPoints, settings: Settings) -> str:
    """Create the completions collection and indexes if missing (idempotent, never recreates).
    Uses the corpus distribution policy: control state must survive the node loss its data does."""
    name = completion_collection_name(settings)
    if client.collection_exists(name):
        check_collection_distribution(client, name, settings)
        for field in _COMPLETION_KEYWORD_INDEXES:
            client.create_payload_index(
                name, field_name=field, field_schema=models.PayloadSchemaType.KEYWORD
            )
        return name
    dim = settings.require_dense_dim()
    vectors_config, sparse_vectors_config = collection_vector_configs(dim)
    client.create_collection(
        name,
        vectors_config=vectors_config,
        sparse_vectors_config=sparse_vectors_config,
        on_disk_payload=True,
        **settings.collection_distribution_kwargs(),
    )
    for field in _COMPLETION_KEYWORD_INDEXES:
        client.create_payload_index(
            name, field_name=field, field_schema=models.PayloadSchemaType.KEYWORD
        )
    return name


def _doc_id_filter(doc_id: str) -> models.Filter:
    return models.Filter(
        must=[models.FieldCondition(key="doc_id", match=models.MatchValue(value=doc_id))]
    )


def _doc_markers(client: QdrantReader, settings: Settings, doc_id: str) -> list[CompletionRecord]:
    name = completion_collection_name(settings)
    if not client.collection_exists(name):
        return []
    points = scroll_all_points(
        client,
        name,
        scroll_filter=_doc_id_filter(doc_id),
        with_payload=True,
        page_size=settings.ingest_scan_page_size,
    )
    markers: list[CompletionRecord] = []
    for p in points:
        try:
            markers.append(CompletionRecord.model_validate(p.payload or {}))
        except ValidationError, ValueError:
            continue
    return markers


def read_completion(
    client: QdrantReader,
    settings: Settings,
    doc_id: str,
    *,
    source_rev: str,
    generation_id: str,
) -> CompletionRecord | None:
    """The marker for exactly (revision, generation, target collection), else None."""
    for m in _doc_markers(client, settings, doc_id):
        if (
            m.source_rev == source_rev
            and m.generation_id == generation_id
            and m.target_collection == settings.qdrant_collection
        ):
            return m
    return None


def completion_record(
    settings: Settings,
    *,
    doc_id: str,
    sha256: str,
    rules_v: str,
    source_labels: str,
    source_rev: str,
    expected_chunks: int,
    chunk_ids_digest: str,
    content_digest: str,
    carried_from: str | None = None,
) -> CompletionRecord:
    """The marker this run writes; shared by `write_completion` and the carry equality check."""
    try:
        dim = settings.require_dense_dim()
    except RuntimeError:
        dim = None
    return CompletionRecord(
        doc_id=doc_id,
        sha256=sha256,
        rules_v=rules_v,
        target_collection=settings.qdrant_collection,
        generation_id=doc_generation_id(settings, sha256, rules_v, source_labels),
        expected_chunks=expected_chunks,
        chunk_ids_digest=chunk_ids_digest,
        content_digest=content_digest,
        embed_mode=settings.embed_mode,
        embed_model=settings.embed_model,
        dense_dim=dim,
        manifest_digest=manifest_digest(settings, rules_v),
        source_rev=source_rev,
        carried_from=carried_from,
    )


def write_completion(
    client: QdrantPoints,
    settings: Settings,
    *,
    doc_id: str,
    sha256: str,
    rules_v: str,
    source_labels: str,
    source_rev: str,
    expected_chunks: int,
    chunk_ids_digest: str,
    content_digest: str,
    carried_from: str | None = None,
) -> CompletionRecord:
    """Persist the marker; the caller must have verified the points first."""
    name = completion_collection_name(settings)
    record = completion_record(
        settings,
        doc_id=doc_id,
        sha256=sha256,
        rules_v=rules_v,
        source_labels=source_labels,
        source_rev=source_rev,
        expected_chunks=expected_chunks,
        chunk_ids_digest=chunk_ids_digest,
        content_digest=content_digest,
        carried_from=carried_from,
    )
    dummy_dim = record.dense_dim or 1
    point = models.PointStruct(
        id=completion_point_id(settings.qdrant_collection, doc_id, source_rev, record.generation_id),
        vector={
            "dense": [0.0] * dummy_dim,
            "bm25": models.SparseVector(indices=[0], values=[1.0]),
        },
        payload=record.model_dump(exclude={"carried_from"} if carried_from is None else None),
    )
    client.upsert(name, points=[point], wait=True)
    return record


def carry_marker(
    snapshot: CompletionSnapshot,
    settings: Settings,
    *,
    doc_id: str,
    source_rev: str,
    sha256: str,
    rules_v: str,
    source_labels: str,
    ancestor: str,
    witness: tuple[str | None, str | None, str | None],
) -> CompletionRecord | None:
    """The ancestor's marker a cloned staging may carry for one document, else None. Needs no
    staging-bound marker for the revision, one ancestor marker equal to this run's record outside
    CARRY_IGNORED_FIELDS, and the inventory `witness` equal to it (no self-vouching). The
    caller must still verify the cloned points against it before writing anything."""
    markers = [m for m in snapshot.markers_by_doc.get(doc_id, ()) if m.source_rev == source_rev]
    if any(m.target_collection == settings.qdrant_collection for m in markers):
        return None
    expected_gen = doc_generation_id(settings, sha256, rules_v, source_labels)
    bound = [m for m in markers if m.target_collection == ancestor and m.generation_id == expected_gen]
    if len(bound) != 1:
        return None
    marker = bound[0]
    wanted = completion_record(
        settings,
        doc_id=doc_id,
        sha256=sha256,
        rules_v=rules_v,
        source_labels=source_labels,
        source_rev=source_rev,
        expected_chunks=marker.expected_chunks,
        chunk_ids_digest=marker.chunk_ids_digest,
        content_digest=marker.content_digest,
    )
    ignored = set(CARRY_IGNORED_FIELDS)
    if marker.model_dump(exclude=ignored) != wanted.model_dump(exclude=ignored):
        return None
    if None in witness or witness != (marker.generation_id, marker.chunk_ids_digest, marker.content_digest):
        return None
    return marker


def delete_carried_completions(client: QdrantPoints, settings: Settings) -> int:
    """Remove carried markers bound to this staging; returns the count. A forced build must
    re-embed what an earlier unforced attempt carried."""
    name = completion_collection_name(settings)
    if not client.collection_exists(name):
        return 0
    points = scroll_all_points(
        client,
        name,
        scroll_filter=None,
        with_payload=["doc_id", "target_collection", "carried_from"],
        page_size=settings.ingest_scan_page_size,
    )
    ids: list[int | str | uuid.UUID] = [
        p.id
        for p in points
        if (p.payload or {}).get("doc_id")
        and (p.payload or {}).get("target_collection") == settings.qdrant_collection
        and (p.payload or {}).get("carried_from")
    ]
    if ids:
        client.delete(name, points_selector=models.PointIdsList(points=ids), wait=True)
    return len(ids)


def delete_superseded_completions(
    client: QdrantPoints, settings: Settings, doc_id: str, source_rev: str, keep_id: str
) -> None:
    """After a carried marker is written, delete the pair's other markers by id; the ancestor's
    would otherwise accumulate one copy per generation."""
    name = completion_collection_name(settings)
    if not client.collection_exists(name):
        return
    points = scroll_all_points(
        client,
        name,
        scroll_filter=_doc_id_filter(doc_id),
        with_payload=["doc_id", "source_rev"],
        page_size=settings.ingest_scan_page_size,
    )
    ids: list[int | str | uuid.UUID] = [
        p.id
        for p in points
        if str(p.id) != keep_id
        and (p.payload or {}).get("doc_id") == doc_id
        and (p.payload or {}).get("source_rev") == source_rev
    ]
    if ids:
        client.delete(name, points_selector=models.PointIdsList(points=ids), wait=True)


def delete_completion(
    client: QdrantPoints,
    settings: Settings,
    doc_id: str,
    *,
    source_rev: str,
) -> None:
    """Invalidate a revision's markers before its refresh touches points, so a failed refresh
    leaves no stale marker. By point id, never doc_id-wide (coexisting revisions keep theirs)."""
    name = completion_collection_name(settings)
    if not client.collection_exists(name):
        return
    points = scroll_all_points(
        client,
        name,
        scroll_filter=_doc_id_filter(doc_id),
        with_payload=["source_rev"],
        page_size=settings.ingest_scan_page_size,
    )
    ids: list[int | str | uuid.UUID] = []
    for p in points:
        if (p.payload or {}).get("source_rev") == source_rev:
            ids.append(p.id)
    if ids:
        client.delete(
            name,
            points_selector=models.PointIdsList(points=ids),
            wait=True,
        )


def delete_revision_completions(client: QdrantPoints, settings: Settings, source_rev: str) -> None:
    """Invalidate every marker of one source revision under any doc_id, the companion of
    `delete_by_revision`, so no zero-point marker is left behind."""
    name = completion_collection_name(settings)
    if not client.collection_exists(name):
        return
    points = scroll_all_points(
        client,
        name,
        scroll_filter=models.Filter(
            must=[models.FieldCondition(key="source_rev", match=models.MatchValue(value=source_rev))]
        ),
        with_payload=["source_rev", "doc_id"],
        page_size=settings.ingest_scan_page_size,
    )
    ids: list[int | str | uuid.UUID] = [
        p.id for p in points if (p.payload or {}).get("doc_id") and (p.payload or {}).get("source_rev") == source_rev
    ]
    if ids:
        client.delete(name, points_selector=models.PointIdsList(points=ids), wait=True)


def _rev_filter(doc_id: str, source_rev: str) -> models.Filter:
    return models.Filter(
        must=[
            models.FieldCondition(key="doc_id", match=models.MatchValue(value=doc_id)),
            models.FieldCondition(key="source_rev", match=models.MatchValue(value=source_rev)),
        ]
    )


def _match_digests(
    ids: list[str],
    texts: dict[str, str],
    chunk_ids_digest: str,
    content_digest: str,
) -> bool:
    h_ids = hashlib.sha256()
    for cid in ids:
        h_ids.update(cid.encode("utf-8"))
        h_ids.update(b"\0")
    if h_ids.hexdigest() != chunk_ids_digest:
        return False
    h_content = hashlib.sha256()
    for cid in ids:
        h_content.update(cid.encode("utf-8"))
        h_content.update(b"\0")
        h_content.update(texts[cid].encode("utf-8"))
        h_content.update(b"\0")
    return h_content.hexdigest() == content_digest


def verify_doc_points(
    client: QdrantReader,
    settings: Settings,
    doc_id: str,
    *,
    sha256: str,
    rules_v: str,
    source_rev: str,
    expected_chunks: int,
    chunk_ids_digest: str,
    content_digest: str,
) -> bool:
    """True only when the revision's stored points exactly match. Scrolls expected + 1 so a
    surplus is seen, not paged past."""
    if expected_chunks < 1:
        return False
    scoped, _ = client.scroll(
        settings.qdrant_collection,
        scroll_filter=_rev_filter(doc_id, source_rev),
        limit=expected_chunks + 1,
        with_payload=["sha256", "rules_v", "source_rev", "text"],
    )
    if len(scoped) != expected_chunks:
        return False
    return _verify_batch(scoped, sha256, rules_v, source_rev, chunk_ids_digest, content_digest)


def _verify_batch(
    points: list,
    sha256: str,
    rules_v: str,
    source_rev: str,
    chunk_ids_digest: str,
    content_digest: str,
) -> bool:
    ids: list[str] = []
    texts: dict[str, str] = {}
    for p in points:
        payload = p.payload or {}
        if payload.get("sha256") != sha256 or payload.get("rules_v") != rules_v:
            return False
        if payload.get("source_rev") != source_rev:
            return False
        pid = str(p.id)
        ids.append(pid)
        texts[pid] = str(payload.get("text") or "")
    ids.sort()
    return _match_digests(ids, texts, chunk_ids_digest, content_digest)


def is_doc_complete(
    client: QdrantReader,
    settings: Settings,
    doc_id: str,
    *,
    sha256: str,
    rules_v: str,
    source_labels: str,
    source_rev: str,
    required_manifest_digest: str | None = None,
) -> bool:
    """Skip gate: the revision's marker for the expected generation plus verified points.
    manifest_digest gates only when a forced resume requires one (query-prefix drift skips)."""
    expected_gen = doc_generation_id(settings, sha256, rules_v, source_labels)
    scoped = read_completion(
        client, settings, doc_id, source_rev=source_rev, generation_id=expected_gen
    )
    if scoped is None:
        return False
    if required_manifest_digest is not None and scoped.manifest_digest != required_manifest_digest:
        return False
    if scoped.sha256 != sha256 or scoped.rules_v != rules_v:
        return False
    return verify_doc_points(
        client,
        settings,
        doc_id,
        sha256=sha256,
        rules_v=rules_v,
        source_rev=source_rev,
        expected_chunks=scoped.expected_chunks,
        chunk_ids_digest=scoped.chunk_ids_digest,
        content_digest=scoped.content_digest,
    )


def is_revision_committed(
    client: QdrantReader,
    settings: Settings,
    doc_id: str,
    source_rev: str,
    *,
    ancestor: str | None = None,
) -> bool:
    """Whether a marker for the revision, bound here or to `ancestor` (the clone's live source),
    has points that verify here. Crash residue never passes: refresh drops markers before points;
    a sibling's ancestor-bound marker, cloned from live, keeps it from being swept as residue.
    Not a skip gate: skipping needs a marker bound to this target (`is_doc_complete`)."""
    targets = {settings.qdrant_collection} | ({ancestor} if ancestor else set())
    for m in _doc_markers(client, settings, doc_id):
        if m.source_rev != source_rev or m.target_collection not in targets:
            continue
        if verify_doc_points(
            client,
            settings,
            doc_id,
            sha256=m.sha256,
            rules_v=m.rules_v,
            source_rev=source_rev,
            expected_chunks=m.expected_chunks,
            chunk_ids_digest=m.chunk_ids_digest,
            content_digest=m.content_digest,
        ):
            return True
    return False


def _is_marker_excluded(
    doc_id: str,
    source_rev: str | None,
    exclude_doc_ids: frozenset[str],
    retire_plan: dict[str, dict[str, set[str] | bool]] | None,
) -> bool:
    if doc_id not in exclude_doc_ids:
        return False
    if not retire_plan or doc_id not in retire_plan:
        return True
    entry = retire_plan[doc_id]
    if entry.get("whole"):
        return True
    revs = entry.get("revs")
    return source_rev is not None and isinstance(revs, (set, frozenset)) and source_rev in revs


def stale_completion_markers(
    client: QdrantReader,
    settings: Settings,
    wanted_digest: str,
    *,
    sample: int = 3,
    exclude_doc_ids: frozenset[str] = frozenset(),
    retire_plan: dict[str, dict[str, set[str] | bool]] | None = None,
    require_stored_points: bool = False,
    snapshot: VerificationSnapshot | None = None,
) -> tuple[int, list[str]]:
    """(count, sample labels) of markers not certified under `wanted_digest`: a migration's
    commit-time proof. Plan-excluded markers are skipped; with `require_stored_points` a marker
    with a revision counts only while it still has points (zero-point markers certify nothing);
    a sourceless marker always counts."""
    if snapshot is not None:
        if not snapshot.completions.control_exists:
            return 0, []
        records = snapshot.completions.raw_records
    else:
        name = completion_collection_name(settings)
        if not client.collection_exists(name):
            return 0, []
        records = scroll_all_points(
            client,
            name,
            scroll_filter=None,
            with_payload=["doc_id", "source_rev", "manifest_digest"],
            page_size=settings.ingest_scan_page_size,
        )
    count = 0
    labels: list[str] = []
    for p in records:
        payload = p.payload or {}
        doc_id = payload.get("doc_id")
        if not doc_id:
            continue  # the manifest point itself
        if _is_marker_excluded(doc_id, payload.get("source_rev"), exclude_doc_ids, retire_plan):
            continue
        if payload.get("manifest_digest") == wanted_digest:
            continue
        source_rev = payload.get("source_rev")
        if require_stored_points and source_rev:
            has_points = (
                snapshot.has_stored_points(str(doc_id), str(source_rev))
                if snapshot is not None
                else _revision_has_points(client, settings, str(doc_id), str(source_rev))
            )
            if not has_points:
                continue
        count += 1
        if len(labels) < sample:
            labels.append(f"{doc_id}@{payload.get('source_rev') or 'unknown'}")
    return count, labels


def _revision_has_points(
    client: QdrantReader, settings: Settings, doc_id: str, source_rev: str
) -> bool:
    points, _ = client.scroll(
        settings.qdrant_collection,
        scroll_filter=_rev_filter(doc_id, source_rev),
        limit=1,
        with_payload=False,
    )
    return bool(points)


def _revision_stored(client: QdrantReader, settings: Settings, source_rev: str) -> bool:
    points, _ = client.scroll(
        settings.qdrant_collection,
        scroll_filter=models.Filter(
            must=[models.FieldCondition(key="source_rev", match=models.MatchValue(value=source_rev))]
        ),
        limit=1,
        with_payload=False,
    )
    return bool(points)


class UnsupportedLegacyDataError(RuntimeError):
    """Fail-closed refresh abort: stored points without a source revision. Defined here, not
    in a rule module, because rule-module bytes are the extraction-rules version."""

    def __init__(self, doc_id: str, stray_sha16s: list[str]) -> None:
        self.doc_id = doc_id
        super().__init__(
            f"unsupported stored data under doc_id {doc_id!r}: points without a source "
            f"revision (content {', '.join(stray_sha16s) or 'unknown'}). Pre-revision data "
            "is no longer supported; build the corpus into a new collection."
        )


def plan_refresh_deletes(
    client: QdrantReader,
    settings: Settings,
    doc_id: str,
    source_rev: str,
    lineage_revs: Collection[str],
    *,
    ancestor: str | None = None,
) -> set[str]:
    """Revisions a refresh deletes: the current one, then every stored lineage revision other than
    the walked one (under any doc_id) or, with no lineage, uncommitted residue; committed coexisting
    revisions (incl. `ancestor`'s) stay. Raises before any delete (UnsupportedLegacyDataError on
    sourceless points)."""
    present = stored_doc_revisions(client, settings, doc_id)
    if None in present:
        raise UnsupportedLegacyDataError(doc_id, _stray_sha16s(client, settings, doc_id))
    named = {r for r in present if r is not None}
    dels = {source_rev} if source_rev in named else set()
    if lineage_revs:
        for rev in sorted(set(lineage_revs) - {source_rev}):
            if rev in named or _revision_stored(client, settings, rev):
                dels.add(rev)
        return dels
    for other in sorted(named - {source_rev}):
        if not is_revision_committed(client, settings, doc_id, other, ancestor=ancestor):
            dels.add(other)
    return dels


def _stray_sha16s(client: QdrantReader, settings: Settings, doc_id: str) -> list[str]:
    shas: set[str] = set()
    points = scroll_all_points(
        client,
        settings.qdrant_collection,
        scroll_filter=_doc_id_filter(doc_id),
        with_payload=["source_rev", "sha256"],
        page_size=settings.ingest_scan_page_size,
    )
    for p in points:
        payload = p.payload or {}
        if payload.get("source_rev") is None and payload.get("sha256"):
            shas.add(str(payload["sha256"])[:16])
    return sorted(shas)


def acquire_run_lock(progress_path: Path) -> IO[Any]:
    """Cross-process single-writer guard (fcntl LOCK_EX|LOCK_NB) held for the whole run. Jobs on
    disjoint filesystems are not covered and must run serially (docs/ingest.md)."""
    lock_path = progress_path.with_name(progress_path.name + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(lock_path, "w", encoding="utf-8")  # noqa: SIM115 — handle outlives the call
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        handle.close()
        raise RuntimeError(
            f"another ingest run holds {lock_path} — concurrent ingest Jobs "
            "for the same collection are rejected; run serially."
        ) from exc
    return handle


def release_run_lock(handle: IO[Any]) -> None:
    """Release a run or publish lock handle and any legacy lock riding on it; never raises."""
    legacy = getattr(handle, "legacy_lock", None)
    if legacy is not None:
        release_run_lock(legacy)
    with contextlib.suppress(Exception):
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    with contextlib.suppress(Exception):
        handle.close()


def publish_lock_path(progress_path: Path, alias: str) -> Path:
    """Per-alias lock file (same-alias runs must share the progress directory). An alias that
    sanitizing changes gets a digest suffix, so distinct aliases get distinct lock and sidecar
    paths (its legacy lock may still equal another alias's lock)."""
    safe = _legacy_lock_stem(alias)
    if safe != alias:
        safe = f"{safe}-{hashlib.sha256(alias.encode()).hexdigest()[:12]}"
    return progress_path.parent / f"publish-{safe}.lock"


def _legacy_lock_stem(alias: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", alias).strip("._")
    if not safe:
        raise RuntimeError(f"cannot derive a publish lock for empty alias {alias!r}.")
    return safe


def legacy_publish_lock_path(progress_path: Path, alias: str) -> Path | None:
    """The pre-digest lock name, or None when the alias's lock name never changed."""
    safe = _legacy_lock_stem(alias)
    return None if safe == alias else progress_path.parent / f"publish-{safe}.lock"


def acquire_publish_lock(progress_path: Path, alias: str) -> IO[Any]:
    """Publication writer ownership (fcntl LOCK_EX|LOCK_NB) from staging resolution to alias
    cutover. Never stolen: fcntl releases on process death, so a held lock is a live holder
    on this host (multi-host publication is unsupported)."""
    lock_path = publish_lock_path(progress_path, alias)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    # The legacy-named lock too, always second (fixed order, no deadlock), so an older
    # release's publisher still excludes this one.
    legacy = legacy_publish_lock_path(progress_path, alias)
    handles: list[Any] = []
    try:
        for path in (lock_path, legacy):
            if path is None:
                continue
            handle = open(path, "w", encoding="utf-8")  # noqa: SIM115 — handle outlives the call
            handles.append(handle)
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise RuntimeError(
                    f"another publish for target {alias!r} holds {path} — "
                    "concurrent publishers for the same target are rejected; run serially."
                ) from exc
        if legacy is not None and legacy.with_suffix(".json").exists():
            raise RuntimeError(
                f"a legacy publish state {legacy.with_suffix('.json')} exists for target "
                f"{alias!r}: resume that build with the previous release, or remove the "
                "legacy state file explicitly to abandon it, then rerun."
            )
    except BaseException:
        for handle in handles:
            handle.close()
        raise
    # The legacy lock rides on the returned handle; release_run_lock releases both.
    if len(handles) == 2:
        handles[0].legacy_lock = handles[1]
    return handles[0]


def plan_retire_deletes(
    approved_revs: dict[str, set[str | None]],
    requested: dict[str, set[str | None]],
) -> dict[str, dict[str, set[str] | bool]]:
    """{doc_id: {"revs", "whole"}} for --retire-doc requests (None = whole document) checked
    against approved history. Raises before any delete on an unknown document or revision
    (typo guard) or revision-less approved history."""
    plan: dict[str, dict[str, set[str] | bool]] = {}
    for doc_id in sorted(requested):
        if doc_id not in approved_revs:
            raise RuntimeError(
                f"--retire-doc {doc_id!r} has no approved history: only documents "
                "in the last approved inventory may be retired explicitly."
            )
        approved = approved_revs[doc_id]
        if None in approved:
            raise RuntimeError(
                f"--retire-doc {doc_id!r}: approved history includes a revision-less "
                "inventory record; pre-revision data is unsupported — build the corpus "
                "into a new collection."
            )
        named_approved = {r for r in approved if r is not None}
        want = requested[doc_id]
        if None in want:
            revs = set(named_approved)
            whole = True
        else:
            unknown = set(want) - named_approved
            if unknown:
                raise RuntimeError(
                    f"--retire-doc {doc_id!r} names unapproved revision(s) "
                    f"{sorted(str(r) for r in unknown)}: approved revisions are "
                    f"{sorted(named_approved)}."
                )
            revs = {str(r) for r in want}
            whole = False
        plan[doc_id] = {"revs": revs, "whole": whole}
    return plan
