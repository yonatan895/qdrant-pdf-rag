# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""Application-scoped resources, passed explicitly to request code.

The app lifespan owns (creates and closes) the clients. `AgentResources` is a read-only
per-request view: it closes nothing, keeps its clients if names are republished mid-flight,
and carries no Qdrant write/admin surface.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from mainframe_rag.agent.answer_core import AnswerCoreDeps
from mainframe_rag.agent.core_ports import RetrievalResult
from mainframe_rag.agent.model_adapter import ModelAdapter
from mainframe_rag.config import Settings
from mainframe_rag.ports import (
    AsyncQdrantReader,
    Embedder,
    LLMClient,
    Reranker,
    Tokenizer,
    maybe_await,
)
from mainframe_rag.retrieve.filters import QueryIdentifiers
from mainframe_rag.retrieve.query import SearchHit, identifier_lookup, retrieve_payload_fields

type SearchOutcome = tuple[list[SearchHit], str, dict[str, int]]
# Sync doubles resolve inline; the pooled production retriever is awaited.
type SearchFn = Callable[..., SearchOutcome | Awaitable[SearchOutcome]]


@dataclass(frozen=True)
class AgentResources:
    settings: Settings
    qdrant: AsyncQdrantReader
    embedder: Embedder
    reranker: Reranker | None
    llm: LLMClient
    tokenizer: Tokenizer | None
    search: SearchFn

    async def retrieve(
        self, query: str, *, product: str | None, version: str | None,
        settings: Settings, limit: int | None = None,
    ) -> RetrievalResult:
        """The one retrieval wiring for every route. `settings` carries the validated physical
        collection; without `limit` the hit count is `answer_hit_limit`."""
        hits, kind, timings = await maybe_await(self.search(
            self.qdrant, self.embedder, settings.qdrant_collection, query,
            product=product, version=version,
            limit=settings.answer_hit_limit if limit is None else limit, settings=settings,
            reranker=self.reranker,
        ))
        return RetrievalResult(hits, kind, timings)

    async def lookup(
        self, identifiers: QueryIdentifiers, text: str, *, product: str | None,
        version: str | None, settings: Settings,
    ) -> list[SearchHit]:
        """One exact identifier lookup in the validated physical collection (`settings`)."""
        # The currency fields are asked for only with the currency line on: off, the call is as before.
        if settings.answer_currency_line_enabled:
            return await identifier_lookup(
                self.qdrant, self.embedder, settings.qdrant_collection, identifiers, text,
                product=product, version=version, payload_fields=retrieve_payload_fields(settings),
            )
        return await identifier_lookup(
            self.qdrant, self.embedder, settings.qdrant_collection, identifiers, text,
            product=product, version=version,
        )

    def core_deps(self, settings: Settings | None = None) -> AnswerCoreDeps:
        """Answer-use-case dependencies over THIS view; the model adapter
        borrows `llm` and never closes it."""
        return AnswerCoreDeps(
            settings=settings or self.settings,
            llm=ModelAdapter(self.llm),
            retrieve=self.retrieve,
            tokenizer=self.tokenizer,
            neighbours=self.qdrant,
            lookup=self.lookup,
        )
