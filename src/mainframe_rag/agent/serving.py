"""Serving-generation gate: answer only from a generation whose contract was validated.

The alias resolves to its PHYSICAL generation and validation reads that physical's own
`__completions` contract (alias-derived names can hold stale metadata). Each request binds
to the physical it validated, so an alias swap never redirects an in-flight request.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass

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
from mainframe_rag.ports import AsyncQdrantReader

# `empty` is absent: readiness accepts it as bootstrap, but there is nothing to retrieve.
SERVABLE_OUTCOMES = ("compatible", "record_only_drift")


@dataclass(frozen=True)
class ServingGeneration:
    """One validated serving target; `physical` is None when nothing is published and
    `binding` is None only when not servable. `fault` marks an `unknown` caused by a store
    read that failed after the alias read, as opposed to a build the store answered for."""

    physical: str | None
    outcome: str
    details: tuple[str, ...] = ()
    binding: BuildBinding | None = None
    fault: bool = False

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
    try:
        aliases = await client.get_aliases()
        records = await client.retrieve(
            control, ids=[publication_metadata_point_id(control)], with_payload=True,
        )
    except Exception:  # noqa: BLE001 — a store read fault, not a verdict on the build
        return ServingGeneration(physical, "unknown", ("build_control",), fault=True)
    try:
        payload = (records[0].payload or {}) if records else None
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
    return ServingGeneration(physical, outcome, tuple(details), binding)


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
