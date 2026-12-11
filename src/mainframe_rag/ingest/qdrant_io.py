"""Qdrant I/O: collection setup, chunk upsert, revision delete, clone and alias swap.

Layout and load policy: docs/ingest.md section 8. Payload indexes exist before load.
"""

from __future__ import annotations

import json
from concurrent.futures import Future, ThreadPoolExecutor
from typing import TYPE_CHECKING, Any, Literal
from uuid import UUID

from qdrant_client import models

from mainframe_rag.config import DenseQuantization, Settings
from mainframe_rag.ingest.chunk import Chunk
from mainframe_rag.ingest.rules_version import extraction_rules_version
from mainframe_rag.ports import QdrantPoints, QdrantReader, SparseVector

if TYPE_CHECKING:
    # Annotation-only: ibm_pdf loads PyMuPDF, which the serving agent must not import.
    from mainframe_rag.ingest.ibm_pdf import ParsedDoc

HNSW_M = 16
HNSW_EF_CONSTRUCT = 128
# Bulk-load mode raises indexing_threshold so HNSW builds do not compete with upserts.
# Never m=0: that drops existing HNSW on an existing collection.
BULK_INDEXING_THRESHOLD_KB = 1 << 30
DEFAULT_INDEXING_THRESHOLD_KB = 20000

_KEYWORD_INDEXES = ("vendor", "product", "version", "doc_id", "chunk_type", "message_ids", "members", "system_codes", "sha256", "source_rev")
# The full-text index the dotted-name phrase match reads (INGEST_TEXT_PHRASE_INDEX_ENABLED,
# docs/ingest.md section 8): word tokens, lower case, positions for phrases, held on disk.
# Built from the stored text alone: no re-embed, no point changes.
TEXT_PHRASE_FIELD = "text"
TEXT_PHRASE_INDEX = models.TextIndexParams(
    type=models.TextIndexType.TEXT,
    tokenizer=models.TokenizerType.WORD,
    lowercase=True,
    phrase_matching=True,
    memory=models.Memory.COLD,
)


def scroll_all_points(
    client: QdrantReader,
    collection: str,
    *,
    scroll_filter: models.Filter | None,
    with_payload: bool | list[str],
    page_size: int,
) -> list[models.Record]:
    """Page through scroll to exhaustion; never cap at a fixed count (a truncated scan
    would miss revisions or markers and mis-target deletes)."""
    gathered: list[models.Record] = []
    offset: int | str | UUID | None = None
    while True:
        page, offset = client.scroll(
            collection,
            scroll_filter=scroll_filter,
            limit=page_size,
            with_payload=with_payload,
            offset=offset,
        )
        gathered.extend(page)
        if offset is None or not page:
            break
    return gathered


class DimMismatchError(RuntimeError):
    """Existing collection vector size does not match DENSE_DIM."""


class CollectionPolicyMismatchError(RuntimeError):
    """Existing collection distribution does not match the selected policy."""


_POLICY_ATTRS = (
    ("shard_number", "shard_number"),
    ("replication_factor", "replication_factor"),
    ("write_consistency_factor", "write_consistency_factor"),
)


def check_collection_distribution(
    client: QdrantReader, collection: str, settings: Settings
) -> None:
    """Fail closed when an explicitly selected distribution policy differs from the live
    collection; never recreates. Unset policy and unreadable (None) live values pass."""
    policy = settings.collection_distribution_kwargs()
    if not policy:
        return
    params = client.get_collection(collection).config.params
    for kwarg, attr in _POLICY_ATTRS:
        if kwarg not in policy:
            continue
        live = getattr(params, attr, None)
        if live is None or live == policy[kwarg]:
            continue
        raise CollectionPolicyMismatchError(
            f"Collection '{collection}' {attr} is {live}, selected policy wants "
            f"{policy[kwarg]}. Refusing to run against a mismatched generation: "
            "migrate with a snapshot-gated replica operation (issue #360) or "
            "align the policy — never auto-recreate a populated collection."
        )


def set_bulk_indexing(client: QdrantPoints, collection: str, *, bulk: bool) -> None:
    """bulk=True defers HNSW builds; bulk=False restores the server-default threshold.
    Off by default: on a single node it measured ~3x slower (unindexed segments slow upserts)."""
    client.update_collection(
        collection,
        optimizer_config=models.OptimizersConfigDiff(
            indexing_threshold=(
                BULK_INDEXING_THRESHOLD_KB if bulk else DEFAULT_INDEXING_THRESHOLD_KB
            )
        ),
    )


DEFAULT_DENSE_QUANTIZATION: DenseQuantization = "scalar_int8"


def _quantization_config(form: DenseQuantization) -> models.QuantizationConfig:
    if form == "turboquant_bits4":
        # Half the quantized copy of INT8; the float32 originals stay on disk for rescore.
        return models.TurboQuantization(
            turbo=models.TurboQuantQuantizationConfig(
                bits=models.TurboQuantBitSize.BITS4, always_ram=True
            )
        )
    if form != "scalar_int8":
        raise ValueError(f"unknown dense quantization {form!r}")
    return models.ScalarQuantization(
        scalar=models.ScalarQuantizationConfig(
            type=models.ScalarType.INT8, quantile=0.99, always_ram=True
        )
    )


def _dense_params(
    dim: int, quantization: DenseQuantization = DEFAULT_DENSE_QUANTIZATION
) -> models.VectorParams:
    return models.VectorParams(
        size=dim,
        distance=models.Distance.COSINE,
        on_disk=True,
        hnsw_config=models.HnswConfigDiff(m=HNSW_M, ef_construct=HNSW_EF_CONSTRUCT),
        quantization_config=_quantization_config(quantization),
    )


def dense_quantization_form(client: QdrantReader, collection: str) -> DenseQuantization | None:
    """The dense quantization the server reports for `collection`: scalar_int8, turboquant_bits4,
    or None for any other form or an unreadable config (display and drift only, never raises)."""
    try:
        params = client.get_collection(collection).config.params
        vectors = params.vectors
        dense = vectors.get("dense") if isinstance(vectors, dict) else vectors
        config = getattr(dense, "quantization_config", None)
    except Exception:  # noqa: BLE001 - an unknown form never triggers a build
        return None
    if isinstance(config, models.ScalarQuantization) and config.scalar.type == models.ScalarType.INT8:
        return "scalar_int8"
    if isinstance(config, models.TurboQuantization) and config.turbo.bits == models.TurboQuantBitSize.BITS4:
        return "turboquant_bits4"
    return None


def collection_vector_configs(
    dim: int, quantization: DenseQuantization = DEFAULT_DENSE_QUANTIZATION
) -> tuple[dict[str, models.VectorParams], dict[str, models.SparseVectorParams]]:
    """Dense + BM25 configs shared by corpus and completion collections so they cannot drift;
    only a data collection passes the selected dense quantization (controls keep INT8)."""
    return {"dense": _dense_params(dim, quantization)}, {
        "bm25": models.SparseVectorParams(
            modifier=models.Modifier.IDF, index=models.SparseIndexParams(on_disk=True)
        )
    }


def ensure_payload_indexes(client: QdrantPoints, collection: str, *, text_phrase: bool = False) -> None:
    for field in _KEYWORD_INDEXES:
        client.create_payload_index(
            collection, field_name=field, field_schema=models.PayloadSchemaType.KEYWORD
        )
    client.create_payload_index(
        collection, field_name="page_start", field_schema=models.PayloadSchemaType.INTEGER
    )
    # The answer path's reading window filters on it (docs/agent.md#reading-window).
    client.create_payload_index(
        collection, field_name="reading_position", field_schema=models.PayloadSchemaType.INTEGER
    )
    if text_phrase:
        client.create_payload_index(
            collection, field_name=TEXT_PHRASE_FIELD, field_schema=TEXT_PHRASE_INDEX
        )


TextPhraseIndexState = Literal["present", "absent", "unknown"]


def text_phrase_index_state(client: QdrantReader, collection: str) -> TextPhraseIndexState:
    """The phrase index as the collection's server config reports it: `present` (a
    phrase-enabled full-text index on the stored text), `absent` (a readable schema that
    holds this release's keyword indexes and nothing on the text), else `unknown` (an
    unreadable config, a schema without the keyword indexes, as local mode reports, or a
    text index of other parameters). Only `absent` ever starts a build."""
    try:
        schema = client.get_collection(collection).payload_schema
    except Exception:  # noqa: BLE001 - an unreadable config never triggers a build
        return "unknown"
    return text_phrase_index_state_of(schema)


def text_phrase_index_state_of(schema: object) -> TextPhraseIndexState:
    """`text_phrase_index_state` of a payload schema already read (the agent reads it with
    its own async client for the name sweep)."""
    if not isinstance(schema, dict) or not set(_KEYWORD_INDEXES) <= set(schema):
        return "unknown"
    index = schema.get(TEXT_PHRASE_FIELD)
    if index is None:
        return "absent"
    params = getattr(index, "params", None)
    if (
        getattr(index, "data_type", None) == models.PayloadSchemaType.TEXT
        and isinstance(params, models.TextIndexParams)
        and bool(params.phrase_matching)
    ):
        return "present"
    return "unknown"


def ensure_collection(client: QdrantPoints, settings: Settings) -> None:
    """Create collection + payload indexes if missing; verify dim if present."""
    dim = settings.require_dense_dim()
    collection = settings.qdrant_collection

    if client.collection_exists(collection):
        info = client.get_collection(collection)
        dense_cfg = info.config.params.vectors
        if isinstance(dense_cfg, dict):
            actual = dense_cfg.get("dense")
            actual_size = actual.size if actual is not None else None
        else:
            actual_size = dense_cfg.size if dense_cfg is not None else None
        if actual_size != dim:
            raise DimMismatchError(
                f"Collection '{collection}' dense dim is {actual_size}, DENSE_DIM={dim}. "
                "Recreate the collection or fix DENSE_DIM."
            )
        check_collection_distribution(client, collection, settings)
        # Pre-existing collections need the indexes too: unindexed filters become scans.
        ensure_payload_indexes(client, collection, text_phrase=settings.ingest_text_phrase_index_enabled)
        return

    vectors_config, sparse_vectors_config = collection_vector_configs(dim, settings.dense_quantization)
    client.create_collection(
        collection,
        vectors_config=vectors_config,
        sparse_vectors_config=sparse_vectors_config,
        on_disk_payload=True,
        **settings.collection_distribution_kwargs(),
    )
    ensure_payload_indexes(client, collection, text_phrase=settings.ingest_text_phrase_index_enabled)


def stored_doc_revisions(
    client: QdrantReader, settings: Settings, doc_id: str
) -> set[str | None]:
    """Distinct `source_rev` values stored under doc_id (None for unstamped legacy points);
    the empty set means absent."""
    revisions: set[str | None] = set()
    for p in scroll_all_points(
        client,
        settings.qdrant_collection,
        scroll_filter=models.Filter(
            must=[models.FieldCondition(key="doc_id", match=models.MatchValue(value=doc_id))]
        ),
        with_payload=["source_rev"],
        page_size=settings.ingest_scan_page_size,
    ):
        revisions.add((p.payload or {}).get("source_rev"))
    return revisions


def stored_rules_version(client: QdrantReader, settings: Settings) -> str | None:
    """Stored `rules_v`: None for an EMPTY collection, "" for points that predate
    versioning (a mismatch, never a pass)."""
    points, _ = client.scroll(
        settings.qdrant_collection,
        limit=1,
        with_payload=["rules_v"],
    )
    if not points:
        return None
    return str((points[0].payload or {}).get("rules_v") or "")


def delete_by_revision(client: QdrantPoints, settings: Settings, source_rev: str) -> None:
    """Delete exactly one source revision's points; other revisions stay untouched."""
    client.delete(
        settings.qdrant_collection,
        points_selector=models.FilterSelector(
            filter=models.Filter(
                must=[
                    models.FieldCondition(
                        key="source_rev", match=models.MatchValue(value=source_rev)
                    )
                ]
            )
        ),
        wait=True,
    )


def live_collection_from(
    alias: str, alias_target: str | None, target_exists: bool
) -> tuple[str | None, bool]:
    """Shared alias decision (sync ingest + async serving): (physical, legacy). A dangling
    alias resolves as absent so a fresh staging can be published over it."""
    if alias_target is not None:
        return (alias_target, False) if target_exists else (None, False)
    return (alias, True) if target_exists else (None, False)


def resolve_live_collection(client: QdrantReader, settings: Settings) -> tuple[str | None, bool]:
    """(physical, legacy) behind the alias: (None, False) on first publish; legacy=True
    for a physical collection squatting on the alias name, which callers refuse."""
    alias = settings.qdrant_collection
    target = next(
        (
            desc.collection_name
            for desc in client.get_aliases().aliases
            if desc.alias_name == alias
        ),
        None,
    )
    candidate = target if target is not None else alias
    return live_collection_from(alias, target, client.collection_exists(candidate))


def snapshot_collection(client: QdrantPoints, collection: str) -> str:
    """Server-side snapshot; returns its name. Ingest runs never delete one; only the operator
    disposal commands do."""
    snap = client.create_snapshot(collection, wait=True)
    if snap is None or not snap.name:
        raise RuntimeError(f"snapshot of {collection!r} returned no name — refusing to proceed.")
    return snap.name


def _point_ids(client: QdrantReader, settings: Settings, collection: str) -> set[str]:
    return {str(p.id) for p in scroll_all_points(
        client, collection, scroll_filter=None, with_payload=False,
        page_size=settings.ingest_scan_page_size)}


def _records_to_points(
    page: list[models.Record], want: set[str]
) -> list[models.PointStruct]:
    points: list[models.PointStruct] = []
    for record in page:
        want.add(str(record.id))
        vector = getattr(record, "vector", None)
        named: dict[str, Any] = dict(vector) if isinstance(vector, dict) else {}
        points.append(models.PointStruct(id=record.id, vector=named, payload=record.payload))
    return points


# Worst-case REST JSON bytes: a float64 shortest repr is at most 24 chars
# ("-2.2250738585072014e-308") + separator; a sparse u32 index at most 10 + separator.
_FLOAT_JSON_BOUND = 25
_INDEX_JSON_BOUND = 11
_POINT_JSON_OVERHEAD = 256
_REQUEST_JSON_OVERHEAD = 1024


class PointTooLargeError(RuntimeError):
    """One point's estimated request size exceeds the copy request budget."""


def _vector_json_bound(vector: Any) -> int:
    if isinstance(vector, models.SparseVector):
        return 32 + len(vector.indices) * _INDEX_JSON_BOUND + len(vector.values) * _FLOAT_JSON_BOUND
    if isinstance(vector, dict):
        return 2 + sum(
            len(json.dumps(str(name))) + 2 + _vector_json_bound(value)
            for name, value in vector.items()
        )
    if isinstance(vector, list):
        if vector and isinstance(vector[0], (list, dict)):
            return 2 + sum(_vector_json_bound(value) + 1 for value in vector)
        return 2 + len(vector) * _FLOAT_JSON_BOUND
    return _FLOAT_JSON_BOUND


def estimate_point_bytes(point: models.PointStruct) -> int:
    """Upper bound on one point's upsert JSON bytes: worst-case vector formatting plus the
    payload serialized as the REST transport does (json.dumps formats some floats shorter)."""
    payload = (
        len(point.model_dump_json(include={"payload"}, by_alias=True, exclude_none=True).encode("utf-8"))
        if point.payload
        else 4
    )
    return _POINT_JSON_OVERHEAD + _vector_json_bound(point.vector) + payload


def byte_bounded_batches(
    points: list[models.PointStruct], budget: int
) -> list[list[models.PointStruct]]:
    """Split points, in order, into batches within budget bytes; raises PointTooLargeError
    before returning when a single point cannot fit."""
    batches: list[list[models.PointStruct]] = []
    batch: list[models.PointStruct] = []
    size = _REQUEST_JSON_OVERHEAD
    for point in points:
        need = estimate_point_bytes(point)
        if _REQUEST_JSON_OVERHEAD + need > budget:
            raise PointTooLargeError(
                f"point {point.id} needs an estimated {need} request bytes, over the "
                f"{budget}-byte copy request budget (ingest_copy_request_bytes) — "
                "refusing to copy without it."
            )
        if batch and size + need > budget:
            batches.append(batch)
            batch, size = [], _REQUEST_JSON_OVERHEAD
        batch.append(point)
        size += need
    if batch:
        batches.append(batch)
    return batches


def _upsert_each(client: QdrantPoints, dst: str, batches: list[list[models.PointStruct]]) -> None:
    for batch in batches:
        client.upsert(dst, points=batch, wait=True)


def clone_collection(
    client: QdrantPoints,
    settings: Settings,
    src: str,
    dst: str,
    *,
    quantization: DenseQuantization = DEFAULT_DENSE_QUANTIZATION,
) -> None:
    """Copy src -> dst (dst must not exist) via scroll/upsert, covering every shard, in
    byte-bounded requests (a page of 4096-dim points can exceed the server request limit);
    raises unless dst then holds exactly src's point ids. dst is created with
    `quantization`, whatever src's form; the stored float32 vectors copy unchanged."""
    if client.collection_exists(dst):
        raise RuntimeError(f"copy target {dst!r} already exists — refusing to copy into it.")
    info = client.get_collection(src)
    vectors = info.config.params.vectors
    dense = vectors.get("dense") if isinstance(vectors, dict) else None
    if dense is None:
        raise RuntimeError(f"copy source {src!r} has no named dense vector — refusing to copy it.")
    vectors_config, sparse_vectors_config = collection_vector_configs(dense.size, quantization)
    client.create_collection(
        dst,
        vectors_config=vectors_config,
        sparse_vectors_config=sparse_vectors_config,
        on_disk_payload=True,
        **settings.collection_distribution_kwargs(),
    )
    for field, index in sorted((getattr(info, "payload_schema", None) or {}).items()):
        # A full-text index keeps its tokenizer and phrase setting; any other index is
        # recreated from its type, as before.
        schema = (
            index.params
            if index.data_type == models.PayloadSchemaType.TEXT and index.params is not None
            else index.data_type
        )
        client.create_payload_index(dst, field_name=field, field_schema=schema)
    offset: int | str | UUID | None = None
    want: set[str] = set()
    # wait=False pipelining only on an explicit 1/1/1 policy: errors of wait=False batches go
    # unseen and a final wait=True syncs only its own shard, so other targets wait per batch.
    single_shard_unreplicated = (
        settings.qdrant_shard_number,
        settings.qdrant_replication_factor,
        settings.qdrant_write_consistency_factor,
    ) == (1, 1, 1)
    budget = settings.ingest_copy_request_bytes
    if single_shard_unreplicated:
        pending_async = False
        last_point: models.PointStruct | None = None
        while True:
            page, offset = client.scroll(
                src,
                limit=settings.ingest_scan_page_size,
                with_payload=True,
                with_vectors=True,
                offset=offset,
            )
            if page:
                batches = byte_bounded_batches(_records_to_points(page, want), budget)
                for index, batch in enumerate(batches):
                    is_last = offset is None and index == len(batches) - 1
                    client.upsert(dst, points=batch, wait=is_last)
                    pending_async = not is_last
                    last_point = batch[-1]
            if offset is None or not page:
                break
        if pending_async and last_point is not None:
            client.upsert(dst, points=[last_point], wait=True)
    else:
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending: Future[Any] | None = None
            while True:
                page, offset = client.scroll(
                    src,
                    limit=settings.ingest_scan_page_size,
                    with_payload=True,
                    with_vectors=True,
                    offset=offset,
                )
                if pending is not None:
                    pending.result()
                    pending = None
                if page:
                    batches = byte_bounded_batches(_records_to_points(page, want), budget)
                    pending = pool.submit(_upsert_each, client, dst, batches)
                if offset is None or not page:
                    break
            if pending is not None:
                pending.result()
    got = _point_ids(client, settings, dst)
    if got != want:
        raise RuntimeError(
            f"copy {src!r} -> {dst!r} unverified: {len(got)} of {len(want)} point ids match "
            "the source — refusing to publish from it."
        )


def swap_alias_to(
    client: QdrantPoints, settings: Settings, new_physical: str, old_physical: str | None,
    *, build_id: str | None = None,
) -> dict[str, str | None]:
    """Point the alias at new_physical in one atomic call; the old one is kept plus a safety
    snapshot. Alias updates are not compare-and-swap, so the alias is re-read just before
    the call and the swap refuses unless it still resolves to `old_physical`. The re-read only
    narrows the race; the publish target lock is the primary control."""
    alias = settings.qdrant_collection
    from mainframe_rag.ingest.build import build_aliases

    observed = {item.alias_name: item.collection_name for item in client.get_aliases().aliases}
    immutable = build_aliases(alias, build_id) if build_id is not None else ()
    if any(name in observed for name in immutable):
        raise RuntimeError("immutable build alias already exists; refusing to rebind it")
    safety_snapshot: str | None = None
    if old_physical is not None:
        safety_snapshot = snapshot_collection(client, old_physical)
    # Re-read: a dangling alias still occupies the name and needs the delete half.
    current = next(
        (d.collection_name for d in client.get_aliases().aliases if d.alias_name == alias), None
    )
    alias_exists = current is not None
    resolved, _ = live_collection_from(
        alias, current, client.collection_exists(current if current is not None else alias)
    )
    if current is None and resolved is not None:
        resolved = None  # a squatting physical is refused upstream; not a predecessor
    if resolved != old_physical:
        raise RuntimeError(
            f"live target moved during publication ({old_physical!r} -> {resolved!r}): "
            "another publisher cut over first — alias untouched, retry against the "
            "current live generation."
        )
    ops: list[models.CreateAliasOperation | models.DeleteAliasOperation] = []
    if alias_exists:
        ops.append(models.DeleteAliasOperation(delete_alias=models.DeleteAlias(alias_name=alias)))
    ops.append(
        models.CreateAliasOperation(
            create_alias=models.CreateAlias(collection_name=new_physical, alias_name=alias)
        )
    )
    if immutable:
        for name, target in zip(immutable, (new_physical, new_physical + "__completions"), strict=True):
            ops.append(models.CreateAliasOperation(
                create_alias=models.CreateAlias(collection_name=target, alias_name=name)
            ))
    if not client.update_collection_aliases(ops):
        raise RuntimeError(
            f"alias swap {alias!r} -> {new_physical!r} rejected — previous generation still live."
        )
    return {
        "alias": alias,
        "physical": new_physical,
        "previous": old_physical,
        "safety_snapshot": safety_snapshot,
    }


def upsert_chunks(
    client: QdrantPoints,
    settings: Settings,
    parsed: ParsedDoc,
    chunks: list[Chunk],
    vectors: list[tuple[list[float], SparseVector]],
    contexts: dict[str, str] | None = None,
) -> int:
    """Upsert chunk points in settings.batch_size batches; returns the count. Ids are UUID5
    chunk keys, so a replayed batch is idempotent. Raises ValueError on a length mismatch."""
    # Deferred: payload imports ibm_pdf (PyMuPDF); only the ingest writer reaches here.
    from mainframe_rag.ingest.payload import point_payload

    collection = settings.qdrant_collection
    rules_v = extraction_rules_version()
    if len(chunks) != len(vectors):
        raise ValueError(
            f"chunks/vectors length mismatch: {len(chunks)} chunks vs "
            f"{len(vectors)} vectors — refusing to truncate."
        )
    points: list[models.PointStruct] = []
    for chunk, (dense, (sparse_idx, sparse_val)) in zip(chunks, vectors, strict=True):
        context = contexts.get(chunk.chunk_id) if contexts else None
        payload = point_payload(parsed, chunk, rules_v, context)
        points.append(
            models.PointStruct(
                id=chunk.chunk_id,
                vector={
                    "dense": dense,
                    "bm25": models.SparseVector(indices=sparse_idx, values=sparse_val),
                },
                payload=payload,
            )
        )

    batch = settings.batch_size
    for i in range(0, len(points), batch):
        client.upsert(collection, points=points[i : i + batch], wait=True)
    return len(points)
