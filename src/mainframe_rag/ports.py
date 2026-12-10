"""Layer-boundary protocols: the only types layers use for embed, Qdrant and LLM access.
Qdrant protocols mirror qdrant_client parameter names so the real client satisfies them.
"""

from __future__ import annotations

import inspect
from collections.abc import Awaitable
from typing import TYPE_CHECKING, Any, Literal, Protocol, cast, runtime_checkable
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

if TYPE_CHECKING:
    from qdrant_client import models

SparseVector = tuple[list[int], list[float]]


async def maybe_await[T](value: T | Awaitable[T]) -> T:
    """Await `value` if awaitable (production clients), else return it (sync tooling, doubles)."""
    if inspect.isawaitable(value):
        return await value
    return value


class ChatMessage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: Literal["system", "user", "assistant"]
    content: str = Field(min_length=1)


@runtime_checkable
class Embedder(Protocol):
    """Dense + sparse embedding, chosen once in build_embedder(). `dense`/`sparse` encode
    documents; retrieval uses only `dense_query`/`sparse_query`."""

    def dense(self, texts: list[str]) -> list[list[float]]: ...

    def dense_query(self, queries: list[str]) -> list[list[float]]: ...

    def sparse(self, texts: list[str]) -> list[SparseVector]: ...

    def sparse_query(self, queries: list[str]) -> list[SparseVector]: ...


@runtime_checkable
class Reranker(Protocol):
    """Relevance scores for candidate chunks."""

    def score(self, query: str, texts: list[str]) -> list[float]: ...


@runtime_checkable
class QdrantReader(Protocol):
    """Read-only Qdrant surface: serving consumers are typed against it so the type checker
    rejects writes; read-only credentials remain the runtime boundary."""

    def collection_exists(self, collection_name: str) -> bool: ...

    def get_collection(self, collection_name: str) -> models.CollectionInfo: ...

    def get_aliases(self) -> models.CollectionsAliasesResponse: ...

    def scroll(
        self,
        collection_name: str,
        *,
        scroll_filter: models.Filter | None = None,
        limit: int = 10,
        with_payload: bool | list[str],
        with_vectors: bool = False,
        offset: int | str | UUID | None = None,
    ) -> tuple[list[models.Record], int | str | UUID | None]: ...

    def retrieve(
        self,
        collection_name: str,
        ids: list[str],
        *,
        with_payload: bool | list[str],
        with_vectors: bool = False,
    ) -> list[models.Record]: ...

    def query_points(
        self,
        collection_name: str,
        *,
        query: list[float] | models.SparseVector,
        using: str,
        limit: int,
        query_filter: models.Filter | None,
        with_payload: bool | list[str],
    ) -> models.QueryResponse: ...

    def query_batch_points(
        self,
        collection_name: str,
        *,
        requests: list[models.QueryRequest],
    ) -> list[models.QueryResponse]: ...

    def collection_cluster_info(
        self, collection_name: str
    ) -> models.CollectionClusterInfo: ...

    def cluster_status(self) -> models.ClusterStatus: ...


@runtime_checkable
class QdrantPoints(QdrantReader, Protocol):
    """Read surface plus collection/alias/snapshot administration and point writes; writer only."""

    def create_collection(
        self,
        collection_name: str,
        *,
        vectors_config: dict[str, models.VectorParams],
        sparse_vectors_config: dict[str, models.SparseVectorParams],
        on_disk_payload: bool,
        shard_number: int | None = None,
        replication_factor: int | None = None,
        write_consistency_factor: int | None = None,
    ) -> bool: ...

    def delete_collection(self, collection_name: str) -> bool: ...

    def update_collection_aliases(
        self,
        change_aliases_operations: list[
            models.CreateAliasOperation | models.DeleteAliasOperation
        ],
    ) -> bool: ...

    def create_snapshot(
        self, collection_name: str, *, wait: bool = True
    ) -> models.SnapshotDescription | None: ...

    def recover_snapshot(
        self,
        collection_name: str,
        location: str,
        *,
        priority: models.SnapshotPriority | None = None,
        wait: bool = True,
    ) -> bool | None: ...

    def create_payload_index(
        self,
        collection_name: str,
        *,
        field_name: str,
        field_schema: models.PayloadSchemaType | models.PayloadSchemaParams,
    ) -> models.UpdateResult: ...

    def update_collection(
        self,
        collection_name: str,
        *,
        optimizer_config: models.OptimizersConfigDiff,
    ) -> bool: ...

    def delete(
        self,
        collection_name: str,
        *,
        points_selector: models.FilterSelector | models.PointIdsList,
        wait: bool = True,
    ) -> models.UpdateResult: ...

    def upsert(
        self,
        collection_name: str,
        *,
        points: list[models.PointStruct],
        wait: bool = True,
    ) -> models.UpdateResult: ...


@runtime_checkable
class QdrantSnapshotReader(QdrantReader, Protocol):
    """Read surface plus collection and snapshot listing. Snapshot lists are node-local
    (Qdrant v1.19.2), so callers hold one client per direct peer endpoint."""

    def get_collections(self) -> models.CollectionsResponse: ...

    def list_snapshots(self, collection_name: str) -> list[models.SnapshotDescription]: ...


@runtime_checkable
class QdrantSnapshotAdmin(QdrantSnapshotReader, Protocol):
    """Listing surface plus one snapshot delete on its storing peer; writer key, no
    collection or alias deletes."""

    def delete_snapshot(
        self, collection_name: str, snapshot_name: str, *, wait: bool = True
    ) -> bool | None: ...


@runtime_checkable
class AsyncQdrantReader(Protocol):
    """Async `QdrantReader` plus close, mirroring qdrant_client.AsyncQdrantClient; serving
    never writes, so no async write surface exists."""

    async def collection_exists(self, collection_name: str) -> bool: ...

    async def get_collection(self, collection_name: str) -> models.CollectionInfo: ...

    async def get_aliases(self) -> models.CollectionsAliasesResponse: ...

    async def scroll(
        self,
        collection_name: str,
        *,
        scroll_filter: models.Filter | None = None,
        limit: int = 10,
        with_payload: bool | list[str],
        offset: int | str | UUID | None = None,
    ) -> tuple[list[models.Record], int | str | UUID | None]: ...

    async def retrieve(
        self,
        collection_name: str,
        ids: list[str],
        *,
        with_payload: bool | list[str],
        with_vectors: bool = False,
    ) -> list[models.Record]: ...

    async def query_points(
        self,
        collection_name: str,
        *,
        query: list[float] | models.SparseVector,
        using: str,
        limit: int,
        query_filter: models.Filter | None,
        with_payload: bool | list[str],
    ) -> models.QueryResponse: ...

    async def query_batch_points(
        self,
        collection_name: str,
        *,
        requests: list[models.QueryRequest],
    ) -> list[models.QueryResponse]: ...

    async def close(self) -> None: ...


class AsyncReaderAdapter:
    """`AsyncQdrantReader` view over a sync `QdrantReader` for sync tooling. Calls block
    inline, so never use it in the agent; `close` leaves the wrapped client to its owner."""

    def __init__(self, reader: QdrantReader) -> None:
        self._reader = reader

    async def collection_exists(self, collection_name: str) -> bool:
        return self._reader.collection_exists(collection_name)

    async def get_collection(self, collection_name: str) -> models.CollectionInfo:
        return self._reader.get_collection(collection_name)

    async def get_aliases(self) -> models.CollectionsAliasesResponse:
        return self._reader.get_aliases()

    async def scroll(
        self,
        collection_name: str,
        *,
        scroll_filter: models.Filter | None = None,
        limit: int = 10,
        with_payload: bool | list[str],
        offset: int | str | UUID | None = None,
    ) -> tuple[list[models.Record], int | str | UUID | None]:
        return self._reader.scroll(
            collection_name, scroll_filter=scroll_filter, limit=limit,
            with_payload=with_payload, offset=offset,
        )

    async def count(
        self, collection_name: str, *, count_filter: models.Filter | None = None, exact: bool = True,
    ) -> models.CountResult:
        """The exact point count read whole makes; the wrapped client's own `count`."""
        counter = cast(Any, self._reader)
        return cast("models.CountResult", counter.count(
            collection_name, count_filter=count_filter, exact=exact))

    async def retrieve(
        self,
        collection_name: str,
        ids: list[str],
        *,
        with_payload: bool | list[str],
        with_vectors: bool = False,
    ) -> list[models.Record]:
        return self._reader.retrieve(
            collection_name, ids, with_payload=with_payload, with_vectors=with_vectors
        )

    async def query_points(
        self,
        collection_name: str,
        *,
        query: list[float] | models.SparseVector,
        using: str,
        limit: int,
        query_filter: models.Filter | None,
        with_payload: bool | list[str],
    ) -> models.QueryResponse:
        return self._reader.query_points(
            collection_name, query=query, using=using, limit=limit,
            query_filter=query_filter, with_payload=with_payload,
        )

    async def query_batch_points(
        self, collection_name: str, *, requests: list[models.QueryRequest]
    ) -> list[models.QueryResponse]:
        return self._reader.query_batch_points(collection_name, requests=requests)

    async def close(self) -> None:
        return None


class TokenUsage(BaseModel):
    model_config = ConfigDict(frozen=True)
    prompt_tokens: int = 0
    completion_tokens: int = 0
    reasoning_tokens: int = 0
    total_tokens: int = 0


class ChatResult(BaseModel):
    model_config = ConfigDict(frozen=True)
    content: str
    finish_reason: str = "stop"
    usage: TokenUsage = Field(default_factory=TokenUsage)
    ttft_ms: int | None = None


@runtime_checkable
class Tokenizer(Protocol):
    """Token counting for context budgeting; server-backed counts cost one RPC per call, so
    use them for whole prompts, never per chunk (docs/agent.md#token-count-sources)."""

    def count_tokens(self, text: str) -> int: ...

    def count_messages(
        self, messages: list[ChatMessage], *, reasoning_effort: str | None = None
    ) -> int: ...


@runtime_checkable
class ZoweMCP(Protocol):
    """Read-only live z/OS state over MCP (ADR-0003); sync, so callers use asyncio.to_thread.
    Tool results are untrusted; the call site screens them."""

    def call_tool(
        self, name: str, arguments: dict[str, str], timeout_s: float | None = None
    ) -> dict: ...

    def close(self) -> None: ...


@runtime_checkable
class LLMClient(Protocol):
    """Reasoning-model chat returning ChatResult or an awaitable of it. An optional
    `chat_stream` (token items, then a terminal "done") is duck-typed via hasattr;
    without it streaming falls back to chat()."""

    def chat(
        self,
        messages: list[ChatMessage],
        reasoning_effort: str | None = None,
        temperature: float | None = None,
    ) -> ChatResult | Awaitable[ChatResult]: ...


@runtime_checkable
class QdrantGenerationAdmin(QdrantSnapshotAdmin, Protocol):
    """Generation disposal: tombstone upsert, build-alias delete and collection delete.
    Writer key only; every call is made under the publish lock."""

    def upsert(
        self,
        collection_name: str,
        *,
        points: list[models.PointStruct],
        wait: bool = True,
    ) -> models.UpdateResult: ...

    def update_collection_aliases(
        self,
        change_aliases_operations: list[
            models.CreateAliasOperation | models.DeleteAliasOperation
        ],
    ) -> bool: ...

    def delete_collection(self, collection_name: str) -> bool: ...
