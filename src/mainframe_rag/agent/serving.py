"""Serving-generation gate: answer only from a generation whose contract was validated.

The alias resolves to its PHYSICAL generation and validation reads that physical's own
`__completions` contract (alias-derived names can hold stale metadata). Each request binds
to the physical it validated, so an alias swap never redirects an in-flight request.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Any

from mainframe_rag.config import Settings
from mainframe_rag.ingest.build import (
    BuildBinding,
    UnboundGenerationError,
    decode_build_binding,
    require_published_binding,
)
from mainframe_rag.ingest.publish import publication_metadata_point_id
from mainframe_rag.ingest.representation import (
    resolve_serving_generation as resolve_representation_generation,
)
from mainframe_rag.ingest.retirement import (
    decode_tombstone,
    tombstone_matches,
    tombstone_point_id,
)
from mainframe_rag.logs import json_log
from mainframe_rag.ports import AsyncQdrantReader

log = logging.getLogger("agent.serving")

# `empty` is absent: readiness accepts it as bootstrap, but there is nothing to retrieve.
SERVABLE_OUTCOMES = ("compatible", "record_only_drift")


@dataclass(frozen=True)
class ServingGeneration:
    """One validated serving target; `physical` is None when nothing is published and
    `binding` is None only when not servable. `fault` marks an `unknown` caused by a store
    read that failed after the alias read, as opposed to a build the store answered for.
    `retirement` is set when the servable build's control holds a point at the retirement
    tombstone id: its state (`retiring`/`retired`), or `invalid` when that point is not this
    build's valid tombstone. It never refuses."""

    physical: str | None
    outcome: str
    details: tuple[str, ...] = ()
    binding: BuildBinding | None = None
    fault: bool = False
    retirement: str | None = None

    @property
    def servable(self) -> bool:
        return self.physical is not None and self.outcome in SERVABLE_OUTCOMES


async def resolve_published_generation(
    client: AsyncQdrantReader, settings: Settings, rules_v: str,
) -> ServingGeneration:
    """Validate representation and immutable publication before caching a target."""
    physical, outcome, details = await resolve_representation_generation(client, settings, rules_v)
    if outcome == "unknown":
        # The representation check reports unknown only for a store read it could not complete.
        return ServingGeneration(physical, outcome, tuple(details), fault=True)
    if physical is None or outcome not in SERVABLE_OUTCOMES:
        return ServingGeneration(physical, outcome, tuple(details))
    control = physical + "__completions"
    metadata_id, tombstone_id = publication_metadata_point_id(control), tombstone_point_id(control)
    try:
        aliases = await client.get_aliases()
        # The tombstone rides on the publication read: one retrieve, records picked by id.
        records = await client.retrieve(control, ids=[metadata_id, tombstone_id], with_payload=True)
    except Exception:  # noqa: BLE001 — a store read fault, not a verdict on the build
        return ServingGeneration(physical, "unknown", ("build_control",), fault=True)
    try:
        by_id = {str(record.id): record for record in records}
        metadata = by_id.get(metadata_id)
        payload = (metadata.payload or {}) if metadata is not None else None
        if payload is not None and payload.get("record_type") != "publication-metadata":
            raise ValueError("invalid publication control record")
        if payload is None:
            # No publication control: an unbound pre-build generation, refused as legacy.
            return ServingGeneration(physical, "legacy", ("unbound_generation",))
        try:
            binding = decode_build_binding(payload, control)
        except UnboundGenerationError:
            return ServingGeneration(physical, "legacy", ("unbound_generation",))
        # Publication may advance after validation; the resolved old physical stays valid as retained.
        require_published_binding(binding, settings.qdrant_collection, physical,
                                  {a.alias_name: a.collection_name for a in aliases.aliases})
    except Exception:  # noqa: BLE001 — fixed refusal, never upstream/storage text
        return ServingGeneration(physical, "unknown", ("build_control",))
    tombstone = by_id.get(tombstone_id)
    retirement = None if tombstone is None else _retirement(tombstone.payload, control, binding)
    if retirement is not None:
        # Serve and signal (docs/agent.md, serving gate): one fixed event per validation.
        log.warning(json_log("serving", "serving_build_tombstoned", physical=physical,
                             build_id=binding.build_id, state=retirement))
    return ServingGeneration(physical, outcome, tuple(details), binding, retirement=retirement)


def _retirement(payload: Any, control: str, binding: BuildBinding) -> str:
    """The state of this build's own tombstone; `invalid` for any other point at its id."""
    try:
        tombstone = decode_tombstone(payload or {}, control)
        return str(tombstone["state"]) if tombstone_matches(tombstone, binding) else "invalid"
    except Exception:  # noqa: BLE001 — InvalidTombstone included: a damaged point signals, never refuses
        return "invalid"


class ServingGate:
    """TTL-cached alias resolution and contract validation, single-flight on a miss.

    Refusals and request-path failures are cached for the TTL too (no Qdrant round-trip per
    request). A `fresh=True` validation that raises or meets a store fault (`fault`) is
    returned to its caller but not recorded, so a probe's store blip never refuses requests."""

    def __init__(self, ttl_s: float) -> None:
        self._ttl_s = ttl_s
        self._cached: ServingGeneration | None = None
        self._checked_at = 0.0
        self._failed: Exception | None = None
        self._failed_at = 0.0
        self._lock = asyncio.Lock()

    async def generation(
        self,
        client: AsyncQdrantReader,
        settings: Settings,
        rules_v: str,
        *,
        fresh: bool = False,
    ) -> ServingGeneration:
        """Validated generation for this request/probe. `fresh=True` bypasses
        the cache and replaces it (readiness probes; startup gate)."""
        if not fresh:
            if self._result_is_fresh():
                assert self._cached is not None
                return self._cached
            if self._failure_is_fresh():
                # Reset the traceback, or the re-raised object keeps every refusal's frames.
                assert self._failed is not None
                raise self._failed.with_traceback(None)
        async with self._lock:
            if not fresh:
                if self._result_is_fresh():
                    assert self._cached is not None
                    return self._cached
                if self._failure_is_fresh():
                    assert self._failed is not None
                    raise self._failed.with_traceback(None)
            try:
                generation = await resolve_published_generation(client, settings, rules_v)
            except Exception as exc:
                # Record only request-path failures: a probe's store blip must not refuse requests for the TTL.
                if not fresh:
                    self._failed = exc
                    self._failed_at = time.monotonic()
                raise
            if fresh and generation.fault:
                # Like a raised failure above: the probe reports it; requests keep their own state.
                return generation
            self._cached = generation
            self._checked_at = time.monotonic()
            self._failed = None
            self._failed_at = 0.0
            return generation

    def invalidate(self) -> None:
        self._cached = None
        self._checked_at = 0.0
        self._failed = None
        self._failed_at = 0.0

    def _result_is_fresh(self) -> bool:
        return self._fresh(self._cached is not None, self._checked_at)

    def _failure_is_fresh(self) -> bool:
        return self._fresh(self._failed is not None, self._failed_at)

    def _fresh(self, recorded: bool, checked_at: float) -> bool:
        # One rule for results and failures, so `ttl_s=0.0` disables caching of both.
        return recorded and (time.monotonic() - checked_at) < self._ttl_s
