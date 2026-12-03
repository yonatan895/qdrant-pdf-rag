"""Document-generation completion records (issue #359).

Deterministic chunk UUID5s permit replay; they do not prove completeness.
A single surviving point (or an unbound inventory line) must never cause a
skip. Each successfully published document generation therefore carries an
explicit completion point in a separate collection derived from the target:

    <qdrant_collection>__completions

The completion is written only after every expected batch is acknowledged
and the stored points verify (count + chunk-ID/content digests). Every skip
path requires a valid completion tied to the actual target generation;
missing or mismatched completions re-ingest, never skip. Pre-revision
(sourceless) markers and points are unsupported: markers fail validation and
read as absent, and refresh planning refuses documents carrying such points.

A cloned publication staging may carry a walked document from its live
ancestor (issue #1372): `carry_marker` accepts the ancestor's marker only
when it equals the record this run would write, and the planner writes a
staging-bound marker (`carried_from`) only after the cloned points verify.

A refresh deletes before re-upserting inside the staging generation, so a
crash mid-refresh leaves no completion (safe retry); readers keep the old
generation through the alias until the verified swap (`ingest/publish.py`).
Rollback/GC are deliberate operator actions.
"""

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

# Completion/staging identity scheme version (issue #391 F2): the pre-391
# fingerprint omitted operator-revision and contextual/sparse fields, so an
# A→B revision change produced the same generation id and old markers could
# certify stale vectors. Any future format change bumps this; old markers
# then read as absent (one fail-closed re-ingest cycle).
REPRESENTATION_FINGERPRINT_VERSION = 2

_COMPLETION_KEYWORD_INDEXES = ("doc_id", "sha256", "rules_v", "generation_id", "target_collection")

# Bound buffered chunk text during single-pass verification (#1298, #374).
# Corpora under this cap verify every document in one data scroll; oversized
# corpora verify remaining documents via per-document fallback scans.
DEFAULT_VERIFY_TEXT_BUDGET_BYTES = 64 * 1024 * 1024


@dataclass(frozen=True)
class CompletionSnapshot:
    """Single-scroll snapshot of `<collection>__completions` (issue #1298)."""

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
    """Bounded-memory single-pass snapshot of control + data collections (#1298).

    Shared across migration stale-marker checks, `verify_searchable_coverage`
    (`is_doc_complete` + `audit_unmarked_residue`), `verify_all_complete`, and
    `build_source_catalog`. Never caches the representation manifest state."""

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
        """Whether this collection's stored points match one marker's
        revision, count and digests (the points half of `verify_doc`). The
        caller chose the marker; this never looks one up, so an ancestor
        marker (issue #1372 carry) verifies against THIS collection's points."""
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
    # Representation contract this generation was verified under (issue
    # #362): ties the completion to the manifest. Required: pre-manifest
    # markers fail validation and read as absent, never a pass.
    # Skip eligibility rides the generation identity (the versioned
    # REEMBED_FIELDS fingerprint, issue #391 F2), never this digest: a
    # record-only query-prefix change must keep skipping. The digest is the
    # commit-time residue proof for a representation migration.
    manifest_digest: str
    # Source revision this marker certifies (issue #361): markers are
    # per-revision, so coexisting revisions under one doc_id verify
    # independently. Required: sourceless markers read as absent.
    source_rev: str
    finished_at: float = Field(default_factory=time.time)
    # Issue #1372: the live generation this marker was carried from (its
    # cloned points verified here, nothing re-parsed or re-embedded). None
    # for a marker this run's own upsert wrote; the key is then omitted from
    # the stored payload, so ordinary markers keep their pre-#1372 bytes. A
    # forced checkpoint resume never accepts a carried marker.
    carried_from: str | None = None


# Fields a carry ancestor's marker may differ in from the record this run
# would write (issue #1372 per-document rule 4): where it lives, when, and
# its own provenance (a chained carry inherits a carried marker). Every
# other field, manifest_digest included, must be equal.
CARRY_IGNORED_FIELDS = frozenset({"target_collection", "finished_at", "carried_from"})


def completion_collection_name(settings: Settings) -> str:
    """Separate collection tied to the actual target (req 3)."""
    return completion_collection_for(settings.qdrant_collection)


def completion_collection_for(collection: str) -> str:
    """Completion collection for an arbitrary physical name (publish staging)."""
    return f"{collection}{_COMPLETION_SUFFIX}"


def representation_fingerprint(settings: Settings, rules_v: str) -> str:
    """Generation identity for the stored representation (issue #391 F2).

    Versioned digest of the manifest's REEMBED_FIELDS projection — the one
    policy tuple `compare_manifests` uses — so completion ids, staging
    names, and the compatibility gate cannot drift from one another. The
    operator embedding revision rides inside the projection (the pre-391
    fingerprint omitted it, which is exactly how A vectors could be skipped
    as B after a revision-only change). Record-only fields (dense query
    prefix) and the manifest state envelope stay out. The `rp2:` prefix
    makes the identity scheme itself versioned: a future format change
    bumps it and invalidates old markers explicitly — one fail-closed
    re-ingest cycle, never a silent pass.
    """
    manifest = build_manifest(settings, rules_v)
    projection = {field: getattr(manifest, field) for field in REEMBED_FIELDS}
    payload = json.dumps(projection, sort_keys=True, separators=(",", ":"))
    return (
        f"rp{REPRESENTATION_FINGERPRINT_VERSION}:"
        f"{hashlib.sha256(payload.encode('utf-8')).hexdigest()[:16]}"
    )


def doc_generation_id(settings: Settings, sha256: str, rules_v: str, source_labels: str) -> str:
    """Bind a source revision to its representation generation.

    source_labels is the `source_labels()` CLI triple: vendor/product/version
    overrides change point payloads AND embed headers, so a generation
    certified under one triple must never satisfy a run under another.
    Pre-triple markers carry a shorter id and mismatch exactly once
    (fail-closed re-ingest, never a wrong skip)."""
    return f"{sha256}|{representation_fingerprint(settings, rules_v)}|{source_labels}"


def source_labels(vendor: str | None, product: str | None, version: str | None) -> str:
    """CLI source triple (one rule per concept): the only ingest input that
    varies independently of file bytes. Path/text-derived labels are
    deterministic functions of (path, content) and need no separate binding."""
    return f"{vendor or ''}|{product or ''}|{version or ''}"


def expected_digests(chunks: list[Chunk]) -> tuple[int, str, str]:
    """(count, chunk-IDs digest, content digest) for a chunk list.

    Sorted by chunk_id so point order never matters. Content digest covers
    chunk_id + text per chunk; vectors are derived from the same text, so
    text equality plus count plus ID equality establishes the representation
    for the verify pass.
    """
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
    """Deterministic, idempotent completion point id (chunk UUID5 untouched).

    The id scopes to the source revision (issue #361): two revisions
    sharing a doc_id must not overwrite each other's markers. Pre-361B
    markers used the shorter (target, doc_id, generation) key and are
    unreachable under the new scheme — they read as absent (one re-ingest
    cycle rewrites them), never as valid.
    """
    rev = source_rev if source_rev is not None else ""
    key = f"completion|{target_collection}|{doc_id}|{rev}|{generation_id}"
    return str(uuid.uuid5(uuid.NAMESPACE_URL, key))


def ensure_completion_collection(client: QdrantPoints, settings: Settings) -> str:
    """Create the completions collection + indexes if missing (idempotent).

    Shares the corpus distribution policy (issue #360): control state must
    survive the same node loss as the data it gates, so the selected policy
    applies here verbatim and the existing-collection examination is the
    same read-only check — never recreation."""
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
    """All parseable markers under a doc_id, paginated to exhaustion.
    Corrupt or pre-revision payloads read as absent, not a crash."""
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
    """Scoped marker for one revision generation, else None. Exact match on
    (revision, generation, target) — coexisting revisions never cross-read,
    and a generation certified under another CLI triple never satisfies."""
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
    """The marker this run writes for one verified document generation under
    `settings` (one rule shared by `write_completion` and the carry
    equality check, issue #1372)."""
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
    """Persist the completion only after verification (caller verifies first).
    `carried_from` names the live ancestor of a carried marker (issue #1372)."""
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
    """The live ancestor's marker a cloned staging may carry for one walked
    document (issue #1372 per-document rules 2-5), else None. Read-only and
    decided on markers only; the caller still verifies the cloned points
    against the returned marker (rule 6) before writing anything.

    - no marker bound to this staging exists for (doc_id, source_rev): such
      a marker failed the ordinary skip, so the document re-ingests;
    - exactly one marker bound to `ancestor`, for this revision and this
      run's generation id (sha, rules, label triple, REEMBED fingerprint);
    - that marker equals the record this run would write, every field but
      CARRY_IGNORED_FIELDS (embed mode/model, dimension, manifest digest);
    - `witness`, the inventory binding (generation id, chunk-ids digest,
      content digest) written when the document was last embedded, equals
      the marker's: an edited marker cannot vouch for itself."""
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
    """Remove every carried marker bound to this staging (issue #1372) and
    return how many. A build that any attempt ran forced must re-embed what
    an earlier unforced attempt carried: once removed, those documents have
    no staging-bound marker, so neither the ordinary skip nor a checkpoint
    resume can keep their inherited points. Staging controls only."""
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
    """After a carried marker is written (issue #1372), remove every other
    marker of the same (doc_id, source_rev) from this staging's control
    collection, by point id: the ancestor's inherited marker would otherwise
    accumulate one copy per generation. Exact pair only, so a coexisting
    revision under the same doc_id keeps its marker (#1004)."""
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
    """Invalidate a revision's markers before its refresh deletes/replaces
    points. Markers are selected client-side and deleted by point id —
    precise, never doc_id-wide (a doc_id-wide delete would wipe coexisting
    revisions' markers).

    A failed refresh must leave NO valid completion (safe retry), never a
    stale marker over partial data.
    """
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
    """Invalidate every marker of one source revision, under whichever doc_id
    it was recorded (issues #1005/#1006): the companion of `delete_by_revision`
    for a revision this refresh deletes that is not the document being
    written (swept residue, or a lineage revision printed under another form
    number). Selected client-side by exact `source_rev`, deleted by point id;
    a revision's points and markers leave together, so no zero-point marker
    is left behind."""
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
    """ID/content digest check shared by both verify paths (one rule)."""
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
    """True only when the stored points exactly match the expected revision
    generation.

    A revision-keyed scroll (limit = expected + 1, so any surplus is
    observed, not paged past) — coexisting sibling revisions under the same
    doc_id never disturb the count. Sourceless points never verify.
    """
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
    """Per-point sha/rules/revision checks plus the shared digest match."""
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
    """Skip gate: valid completion + verified points, same revision generation.

    The generation binding is the versioned REEMBED_FIELDS fingerprint
    (issue #391 F2): a revision-only change alters `expected_gen`, so an A
    marker can never satisfy a B run. `m.manifest_digest` deliberately does
    NOT gate here — it covers record-only fields, and query-prefix drift
    must keep skipping. Only the revision's own marker for the expected
    generation certifies a skip.

    A forced-build resume supplies required_manifest_digest: only a scoped
    checkpoint written under that exact contract can save migration work.
    Ordinary compatible/record-only drift retains the existing policy.
    """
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
    """Self-consistent completeness of one revision under its OWN committed
    generation (no current-run inputs needed): a marker for the revision,
    bound to this collection or to `ancestor`, whose points verify in this
    collection. Crash residue never passes — refresh wipes markers before
    points, so partial data has no marker to validate. A marker bound to any
    other collection never certifies (#1039).

    `ancestor` is the live generation a publication staging was cloned from
    (issue #1004): the clone carries the marker a committed sibling's own
    publication wrote for that physical, and its points are the committed
    bytes (count, ids and content digests verify). Sweeping them as residue
    would drop a published revision without a retirement. Skip eligibility
    (`is_doc_complete`) still requires a marker for this target."""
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
    """Check whether a completion marker is excused under an approved removal plan (issue #391 R-REV)."""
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
    """Completion markers NOT certified under `wanted_digest` — the
    commit-time scope proof for a representation migration (issue #391 F2).

    After a migration re-embeds the walked corpus, every remaining marker
    whose `manifest_digest` differs (or is missing) certifies vectors under another contract: those docs were not re-embedded
    by this run (corpus deletions, retained sibling revisions, `--limit`
    holes) and their vectors may still be searchable. The caller refuses to
    commit while any remain. `exclude_doc_ids` and `retire_plan` name documents
    and revisions under a lock-validated removal plan that applies before the
    swap audit: their markers are about to be deleted explicitly, and the
    post-removal audit refuses any remnant the plan did not actually remove.
    Read-only, paginated; the manifest point has no `doc_id` and never counts.
    `require_stored_points` (the migration commit, issue #1005) counts a
    marker only while its (doc_id, source_rev) still holds a point in this
    collection: a zero-point marker certifies no searchable vector, and the
    coverage proof that follows independently attributes every point. A
    marker without a source revision is unsupported data and always counts.
    Returns (count, sample labels)."""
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
    """Whether any point of one source revision exists, whatever its doc_id."""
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
    """Fail-closed refresh abort: a document has stored points without a
    source revision. Pre-revision (pre-361B) data is no longer supported, so
    nothing deletes, migrates or certifies it. The report carries the doc_id
    and the stray content ids only — never manual text or filesystem
    details. Defined here, not in a rule module: rule-module bytes are the
    extraction-rules version (rules_version.py)."""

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
    """Delete plan for a refresh (issue #361). Returns the revisions to
    delete. Raises BEFORE any delete — callers delete only after this
    returns:

    - a stale current revision is always replaced (a valid one would have
      skipped already, except under --reingest);
    - inventory lineage replaces precisely (each stored lineage revision
      other than the walked one) — under this doc_id or any other: lineage
      is the path's previous source revisions (`inventory.refresh_lineage`),
      and a reissue may print a new form number (issue #1006);
    - committed coexisting revisions are left alone — replacing one needs
      its lineage (replacement without lineage would be the overwrite bug);
      a sibling the staging inherited from `ancestor` (the live generation
      it was cloned from) counts as committed (issue #1004);
    - completion-less residue is deleted (crash-safe retry);
    - sourceless points under the document raise UnsupportedLegacyDataError
      (pre-revision data is unsupported; nothing is deleted or migrated).
    """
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
    # No lineage: committed others are coexistence (leave); residue goes.
    for other in sorted(named - {source_rev}):
        if not is_revision_committed(client, settings, doc_id, other, ancestor=ancestor):
            dels.add(other)
    return dels


def _stray_sha16s(client: QdrantReader, settings: Settings, doc_id: str) -> list[str]:
    """Distinct content ids of sourceless points under a doc_id (refusal
    report only): paginated to exhaustion like the revision scan, deterministic
    order."""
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
    """Cross-process single-writer guard (req 6): fcntl LOCK_EX|LOCK_NB.

    Held for the whole run; a second process sharing the progress directory
    fails closed instead of interleaving check-delete-upsert sequences.
    Distributed Jobs on disjoint filesystems must still run serially
    (operator discipline; documented in docs/ingest.md).
    """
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
    """Release the run lock (idempotent, never raises), including a legacy-named
    publish lock riding on it (issue #1028)."""
    legacy = getattr(handle, "legacy_lock", None)
    if legacy is not None:
        release_run_lock(legacy)
    with contextlib.suppress(Exception):
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    with contextlib.suppress(Exception):
        handle.close()


def publish_lock_path(progress_path: Path, alias: str) -> Path:
    """Target-identified lock file (issue #405 R2): publishers for the same
    alias serialize on one path regardless of which progress file names the
    run. Same-alias runs must therefore share the progress directory (already
    required for refresh lineage); different directories are operator error
    and remain guarded only by the pre-swap live recheck. The sanitisation
    maps the alias charset onto the lock filename. An alias the mapping
    changes gets a short digest of the full alias appended (issue #1028), so
    two distinct aliases that sanitize alike never share a lock or the build
    sidecar derived from it; an alias already in the charset keeps its
    historical file name."""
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
    """The pre-#1028 lock name (sanitized alias only), or None when the alias
    is already in the charset and its lock name never changed."""
    safe = _legacy_lock_stem(alias)
    return None if safe == alias else progress_path.parent / f"publish-{safe}.lock"


def acquire_publish_lock(progress_path: Path, alias: str) -> IO[Any]:
    """Publication writer ownership (issue #405 R2): fcntl LOCK_EX|LOCK_NB
    held from staging resolution through alias cutover. A second live
    publisher for the same target fails closed here — locks are never
    stolen, and fcntl releases on process death so a held lock always
    means a live holder on this host. Multi-host concurrent publication
    is unsupported (operator discipline, as with the progress lock)."""
    lock_path = publish_lock_path(progress_path, alias)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    # Upgrade compatibility (issue #1028): an alias whose lock name changed
    # also takes the legacy-named lock, always after the new one (fixed order,
    # no deadlock), so an older release's publisher still excludes this one.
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
    # The caller holds one handle; the legacy lock rides on it and is
    # released with it by release_run_lock.
    if len(handles) == 2:
        handles[0].legacy_lock = handles[1]
    return handles[0]


def plan_retire_deletes(
    approved_revs: dict[str, set[str | None]],
    requested: dict[str, set[str | None]],
) -> dict[str, dict[str, set[str] | bool]]:
    """Retirement delete plan for explicitly approved removals (issue #405
    R1). `approved_revs` maps doc_id to the revisions in the last approved
    inventory; `requested` maps doc_id to the revisions named by
    --retire-doc (None in the set means the whole document). Returns
    {doc_id: {"revs": named revisions to delete, "whole": whole-document
    retirement}}. Raises BEFORE any delete — callers apply only after this
    returns:

    - retiring an unknown document or a revision with no approved history
      fails closed (typo guard), never a silent success;
    - named revisions delete precisely, coexisting retained revisions are
      never selected;
    - approved history without a source revision is unsupported pre-revision
      data and refuses the plan; it is never deleted by guess.
    """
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
