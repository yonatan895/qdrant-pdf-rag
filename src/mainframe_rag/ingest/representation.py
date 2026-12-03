"""Collection representation manifest: the stored-vector contract and its gates.

`compare_manifests` is the one compatibility rule; the manifest lives as one fixed-ID
point in `<collection>__completions` (docs/ingest.md section 9, #metadata-contract).
"""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass

from pydantic import BaseModel, field_validator
from qdrant_client import models

from mainframe_rag.config import Settings
from mainframe_rag.ingest.context import CONTEXT_PROMPT_VERSION
from mainframe_rag.ports import AsyncQdrantReader, QdrantPoints, QdrantReader

MANIFEST_SCHEMA_VERSION = 1

# Envelope state, kept outside the manifest model so it never changes the digest.
STATE_PENDING = "pending"
STATE_COMMITTED = "committed"

# Identity schema: selectors, locks and chunk keys key on source_rev (older manifests: "doc_id").
IDENTITY_SCHEMA_SOURCE_REV = "source_rev"

_MANIFEST_KEY_PREFIX = "representation-manifest"


class RepresentationManifest(BaseModel):
    """Versioned stored-representation contract. No volatile fields
    (timestamps, paths, URLs that vary by environment would break digest
    equality) — endpoint routing lives outside the contract; weight changes
    behind an endpoint ride the operator revision attestation."""

    schema_version: int = MANIFEST_SCHEMA_VERSION
    extraction_rules: str
    identity_schema: str = IDENTITY_SCHEMA_SOURCE_REV
    embed_mode: str
    embed_model: str | None = None
    embed_model_revision: str = ""
    dense_dim: int | None = None
    contextual_enabled: bool = False
    context_llm_model: str | None = None
    context_prompt_version: str = CONTEXT_PROMPT_VERSION
    context_max_chars: int = 0
    sparse_model: str = ""
    sparse_weights_revision: str = ""
    dense_query_prefix: str = ""

    @field_validator("context_llm_model", mode="before")
    @classmethod
    def _blank_context_model_is_absent(cls, value: object) -> object:
        """Blank equals unset: the ingest Job renders CONTEXT_LLM_MODEL as "" while the
        agent leaves it unset. Also heals contracts already stored with ""."""
        if isinstance(value, str) and not value.strip():
            return None
        return value


def build_manifest(settings: Settings, rules_v: str) -> RepresentationManifest:
    """Pure function of (settings, rules): identical inputs digest identically anywhere.
    Callers pass `extraction_rules_version()` as `rules_v`."""
    try:
        dim = settings.require_dense_dim()
    except RuntimeError:
        dim = None
    return RepresentationManifest(
        extraction_rules=rules_v,
        embed_mode=settings.embed_mode,
        embed_model=settings.embed_model,
        embed_model_revision=settings.embed_model_revision.strip(),
        dense_dim=dim,
        contextual_enabled=settings.contextual_embed_enabled,
        context_llm_model=settings.context_llm_model,
        context_prompt_version=CONTEXT_PROMPT_VERSION,
        context_max_chars=settings.context_max_chars,
        sparse_model=settings.bm25_model,
        sparse_weights_revision=settings.bm25_weights_revision,
        dense_query_prefix=settings.dense_query_prefix,
    )


def manifest_digest(settings: Settings, rules_v: str) -> str:
    """16-hex digest of the wanted contract (same rule as `digest_of`)."""
    return digest_of(build_manifest(settings, rules_v))


def digest_of(manifest: RepresentationManifest) -> str:
    """16-hex sha256 over the manifest's canonical JSON (sorted keys, compact)."""
    canonical = json.dumps(
        manifest.model_dump(mode="json"),
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def manifest_point_id(completions_collection: str) -> str:
    """Deterministic manifest point id (chunk UUID5s untouched)."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"{_MANIFEST_KEY_PREFIX}|{completions_collection}"))


@dataclass(frozen=True)
class StoredManifest:
    """Stored contract plus its envelope state."""

    manifest: RepresentationManifest
    state: str = STATE_COMMITTED


def write_manifest(
    client: QdrantPoints,
    completions_collection: str,
    settings: Settings,
    rules_v: str,
    *,
    state: str = STATE_COMMITTED,
) -> str:
    """Upsert the manifest point; returns its digest. The state never enters the digest."""
    manifest = build_manifest(settings, rules_v)
    digest = manifest_digest(settings, rules_v)
    try:
        dim = settings.require_dense_dim()
    except RuntimeError:
        dim = None
    dummy_dim = dim or 1
    client.upsert(
        completions_collection,
        points=[
            models.PointStruct(
                id=manifest_point_id(completions_collection),
                vector={
                    "dense": [0.0] * dummy_dim,
                    "bm25": models.SparseVector(indices=[0], values=[1.0]),
                },
                payload={
                    "record_type": _MANIFEST_KEY_PREFIX,
                    "target_collection": completions_collection,
                    "manifest_digest": digest,
                    "manifest": manifest.model_dump(mode="json"),
                    "state": state,
                },
            )
        ],
        wait=True,
    )
    return digest


def _record_from_payload(payload: dict) -> StoredManifest | None:
    """Parse a stored payload. A missing state reads as committed (pre-state manifests);
    a non-string state or corrupt model is None (legacy); unknown states are not committed."""
    if payload.get("record_type") != _MANIFEST_KEY_PREFIX:
        return None
    manifest = payload.get("manifest")
    if not isinstance(manifest, dict):
        return None
    state = payload.get("state", STATE_COMMITTED)
    if not isinstance(state, str):
        return None
    try:
        return StoredManifest(RepresentationManifest.model_validate(manifest), state)
    except Exception:  # noqa: BLE001 — corrupt stored contract reads as legacy
        return None


def read_manifest_record(
    client: QdrantReader, completions_collection: str, *, validate_envelope: bool = False
) -> StoredManifest | None:
    """Stored contract + state, or None when absent/legacy/unparseable; never raises on
    stored data. `validate_envelope` (repair) also checks the target and digest."""
    if not client.collection_exists(completions_collection):
        return None
    try:
        points = client.retrieve(
            completions_collection,
            ids=[manifest_point_id(completions_collection)],
            with_payload=True,
        )
    except Exception:  # noqa: BLE001 — unreachable store reads as absent here
        return None
    if not points:
        return None
    payload = points[0].payload or {}
    record = _record_from_payload(payload)
    if (validate_envelope and record is not None
            and (payload.get("target_collection") != completions_collection
                 or payload.get("manifest_digest") != digest_of(record.manifest))):
        return None
    return record


def read_manifest(
    client: QdrantReader, completions_collection: str
) -> RepresentationManifest | None:
    """Model-only `read_manifest_record`; None when absent/legacy/unparseable."""
    record = read_manifest_record(client, completions_collection)
    return record.manifest if record is not None else None


def begin_manifest(
    client: QdrantPoints, completions_collection: str, settings: Settings, rules_v: str
) -> tuple[str, str]:
    """Open this run's contract; returns (digest, already_current|committed|pending).
    Re-embed drift or an absent/unfinished contract is written `pending` BEFORE anything is
    deleted or re-embedded; only `commit_manifest` commits it. Record-only drift commits now."""
    wanted = build_manifest(settings, rules_v)
    stored = read_manifest_record(client, completions_collection)
    if stored is not None and stored.state == STATE_COMMITTED:
        if stored.manifest == wanted:
            return digest_of(wanted), "already_current"
        outcome, _ = compare_manifests(stored.manifest, wanted)
        if outcome == RECORD_ONLY_DRIFT:
            return write_manifest(client, completions_collection, settings, rules_v), "committed"
    return (
        write_manifest(client, completions_collection, settings, rules_v, state=STATE_PENDING),
        "pending",
    )


def commit_manifest(
    client: QdrantPoints, completions_collection: str, settings: Settings, rules_v: str
) -> str:
    """Flip this run's contract to committed. Checks nothing: the caller has already
    proved that no marker under an older contract remains."""
    return write_manifest(
        client, completions_collection, settings, rules_v, state=STATE_COMMITTED
    )


# A change makes stored vectors stale; schema_version too (unknown contract = migration).
REEMBED_FIELDS = (
    "schema_version",
    "extraction_rules",
    "identity_schema",
    "embed_mode",
    "embed_model",
    "embed_model_revision",
    "dense_dim",
    "contextual_enabled",
    "context_llm_model",
    "context_prompt_version",
    "context_max_chars",
    "sparse_model",
    "sparse_weights_revision",
)

# Audit and evaluation attribution only, never a re-embed trigger.
RECORD_ONLY_FIELDS = ("dense_query_prefix",)

COMPATIBLE = "compatible"
RECORD_ONLY_DRIFT = "record_only_drift"
REEMBED_REQUIRED = "reembed_required"


def compare_manifests(
    stored: RepresentationManifest, wanted: RepresentationManifest
) -> tuple[str, list[str]]:
    """(outcome, changed_fields); absent manifests are decided by the caller."""
    reembed = [f for f in REEMBED_FIELDS if getattr(stored, f) != getattr(wanted, f)]
    if reembed:
        return REEMBED_REQUIRED, reembed
    record = [f for f in RECORD_ONLY_FIELDS if getattr(stored, f) != getattr(wanted, f)]
    if record:
        return RECORD_ONLY_DRIFT, record
    return COMPATIBLE, []


def require_attested_revision(settings: Settings) -> None:
    """Raise unless vllm mode has a non-blank EMBED_MODEL_REVISION: a gateway alias or a
    dimension is not an immutable model identity. Hash mode (CI/dev only) is exempt."""
    if settings.embed_mode != "vllm":
        return
    if not settings.embed_model_revision.strip():
        raise RuntimeError(
            "ingest/serving refuses an unattested vllm embedding revision: set "
            "EMBED_MODEL_REVISION to the platform team's immutable model/config "
            f"revision for {settings.embed_model!r} (a gateway alias is mutable "
            "and a dimension is not an identity). Without it, a same-dimension "
            "model swap would silently mix stored and query vectors."
        )


def reject_unversioned_target(
    client: QdrantReader, settings: Settings, completions_collection: str
) -> None:
    """Raise when the target holds points but no contract: that data predates the
    manifest and is never migrated, even under `--reingest`."""
    if read_manifest_record(client, completions_collection) is not None:
        return
    points, _ = client.scroll(settings.qdrant_collection, limit=1, with_payload=False)
    if points:
        raise RuntimeError(
            f"collection {settings.qdrant_collection!r} predates the representation "
            "manifest (stored points but no contract): this data is no longer "
            "supported — build the corpus into a new collection."
        )


def check_ingest_compatible(
    client: QdrantReader,
    settings: Settings,
    completions_collection: str,
    rules_v: str,
) -> tuple[str, list[str]]:
    """Ingest preflight before any parse, delete or upsert; returns (wanted_digest,
    record_drift_fields). Raises RuntimeError on an unattested revision, an unversioned or
    pending target, or re-embed drift; callers skip the drift checks under `--reingest`."""
    require_attested_revision(settings)
    wanted = build_manifest(settings, rules_v)
    digest = digest_of(wanted)
    reject_unversioned_target(client, settings, completions_collection)
    stored = read_manifest_record(client, completions_collection)
    if stored is None:
        return digest, []  # empty target: the run commits its manifest
    if stored.state != STATE_COMMITTED:
        raise RuntimeError(
            f"collection {settings.qdrant_collection!r} has an unfinished representation "
            f"migration (stored contract state {stored.state!r}): re-run with --reingest "
            "to resume the re-embed (never skip or serve against a contract that was "
            "not fully verified)."
        )
    outcome, fields = compare_manifests(stored.manifest, wanted)
    if outcome == REEMBED_REQUIRED:
        raise RuntimeError(
            f"representation drift on {', '.join(fields)}: collection "
            f"{settings.qdrant_collection!r} was embedded under a different "
            "contract (stored manifest digest "
            f"{digest_of(stored.manifest)!r}, this run wants {digest!r}). "
            "Re-ingest required: re-run with --reingest to re-embed every doc "
            "(never skip against incompatible vectors)."
        )
    return digest, fields if outcome == RECORD_ONLY_DRIFT else []


def rekey_manifest(
    client: QdrantPoints, src_completions: str, dst_completions: str
) -> bool:
    """Copy the source manifest point VERBATIM (model, vector, state) to dst's id; never
    recompute from settings, or a drifted run would pass its own preflight. False when the
    source has no manifest or vector (`retrieve` omits vectors unless asked)."""
    if not client.collection_exists(src_completions):
        return False
    points = client.retrieve(
        src_completions,
        ids=[manifest_point_id(src_completions)],
        with_payload=True,
        with_vectors=True,
    )
    if not points:
        return False
    stored = _record_from_payload(points[0].payload or {})
    if stored is None:
        return False
    vector = getattr(points[0], "vector", None)
    if vector is None:
        return False
    client.upsert(
        dst_completions,
        points=[
            models.PointStruct(
                id=manifest_point_id(dst_completions),
                vector=vector,
                payload={
                    "record_type": _MANIFEST_KEY_PREFIX,
                    "target_collection": dst_completions,
                    "manifest_digest": digest_of(stored.manifest),
                    "manifest": stored.manifest.model_dump(mode="json"),
                    "state": stored.state,
                },
            )
        ],
        wait=True,
    )
    return True


async def read_manifest_record_async(
    async_client: AsyncQdrantReader, completions_collection: str
) -> StoredManifest | None:
    """Async `read_manifest_record` for serving. Never raises on stored content;
    transport errors propagate so the caller reports `unknown`."""
    exists = await async_client.collection_exists(completions_collection)
    if not exists:
        return None
    points = await async_client.retrieve(
            completions_collection,
            ids=[manifest_point_id(completions_collection)],
            with_payload=True,
        )
    if not points:
        return None
    return _record_from_payload(points[0].payload or {})


async def serving_outcome(
    async_client: AsyncQdrantReader,
    settings: Settings,
    completions_collection: str,
    rules_v: str,
) -> tuple[str, list[str]]:
    """Serving readiness (lifespan + `/healthz`): (outcome, details), outcome one of
    compatible, record_only_drift, reembed_required, legacy, empty, pending, or unknown
    (store unreadable: never a pass). Raises on a missing attestation, before contact."""
    require_attested_revision(settings)
    try:
        stored = await read_manifest_record_async(async_client, completions_collection)
        if stored is None:
            points, _ = await async_client.scroll(
                    settings.qdrant_collection, limit=1, with_payload=False
                )
            return ("empty", []) if not points else ("legacy", [])
        if stored.state != STATE_COMMITTED:
            return "pending", []
        return compare_manifests(stored.manifest, build_manifest(settings, rules_v))
    except Exception:  # noqa: BLE001 — an unreadable store is unknown, not incompatible
        return "unknown", []


async def resolve_serving_generation(
    async_client: AsyncQdrantReader,
    settings: Settings,
    rules_v: str,
) -> tuple[str | None, str, list[str]]:
    """Resolve the alias to its physical generation and validate that generation's own
    contract, never the alias-derived name's. Returns (physical, outcome, details)."""
    from mainframe_rag.ingest.completion import completion_collection_for
    from mainframe_rag.ingest.qdrant_io import live_collection_from

    alias = settings.qdrant_collection
    aliases = await async_client.get_aliases()
    target = next(
        (
            desc.collection_name
            for desc in aliases.aliases
            if desc.alias_name == alias
        ),
        None,
    )
    candidate = target if target is not None else alias
    exists = bool(await async_client.collection_exists(candidate))
    physical, _layout = live_collection_from(alias, target, exists)
    if physical is None:
        return None, "empty", []
    bound = settings.model_copy(update={"qdrant_collection": physical})
    outcome, details = await serving_outcome(
        async_client, bound, completion_collection_for(physical), rules_v
    )
    return physical, outcome, details

