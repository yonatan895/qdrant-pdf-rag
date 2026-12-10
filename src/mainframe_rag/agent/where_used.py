"""POST /v1/where-used: the name sweep as a read-only agent route (docs/agent.md section 1).

The route exists only while NAME_SWEEP_ENABLED is on: `app.lifespan` adds it and removes it,
so with the key unset every request, response and the OpenAPI document are those of a
deployment without it. It is left out of the OpenAPI document either way. No model, embed
or rerank call; read-only storage access with the serving credentials, on the physical
generation the serving gate validated.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator
from qdrant_client import models

from mainframe_rag.agent.request_text import BoundedRequestText
from mainframe_rag.ingest.qdrant_io import (
    TEXT_PHRASE_FIELD,
    TEXT_PHRASE_INDEX,
    text_phrase_index_state_of,
)
from mainframe_rag.retrieve.hebrew import parse_prefixes
from mainframe_rag.retrieve.name_sweep import (
    Cut,
    SweepLimits,
    SweepResult,
    coverage_line,
    sweep_name,
)

if TYPE_CHECKING:
    from mainframe_rag.config import Settings
    from mainframe_rag.ports import AsyncQdrantReader

PATH = "/v1/where-used"
# The refusals before any scroll (client text: the maintainer approves it): the served
# generation has no phrase index as ingest builds it, or its config could not be read.
NO_INDEX_CODE = "name_sweep_index_missing"
NO_INDEX_MESSAGE = (
    "the name sweep needs the full-text phrase index as ingest builds it: publish an ingest "
    "run with INGEST_TEXT_PHRASE_INDEX_ENABLED=true"
)
UNREADABLE_INDEX_CODE = "name_sweep_index_unreadable"
UNREADABLE_INDEX_MESSAGE = "the name sweep could not read the index state; retry later"

# `present`: the phrase index as ingest builds it; `absent`: none; `other`: an index of other
# parameters or a schema not as ingest writes it; `unreadable`: the config read failed.
SweepIndex = Literal["present", "absent", "other", "unreadable"]


class WhereUsedRequest(BoundedRequestText):
    model_config = ConfigDict(extra="forbid")

    # One exact name (retrieve/name_sweep.sweep_name); anything else is the fixed 422.
    name: str = Field(min_length=1, max_length=44)
    product: str | None = None
    version: str | None = None
    doc_id: str | None = Field(default=None, min_length=1, max_length=255)

    @field_validator("name")
    @classmethod
    def _one_exact_name(cls, value: str) -> str:
        name = sweep_name(value)
        if name is None:
            raise ValueError("not one exact name")
        return name


class WhereUsedChunk(BaseModel):
    """One matched chunk's location, without its text (docs/agent.md section 1)."""

    chunk_id: str
    page_label: str
    page_start: int | None
    page_end: int | None
    chunk_type: str
    mentions: int


class WhereUsedGroup(BaseModel):
    doc_id: str
    title: str
    heading: str
    chunks: int
    mentions: int
    hits: list[WhereUsedChunk]


class WhereUsedResponse(BaseModel):
    request_id: str
    name: str
    coverage: str
    complete: bool
    cut: Cut
    chunks: int
    groups_count: int
    documents: int
    groups: list[WhereUsedGroup]


def sweep_limits(settings: Settings) -> SweepLimits:
    return SweepLimits(
        settings.name_sweep_max_chunks, settings.name_sweep_max_pages, settings.name_sweep_timeout_s
    )


def sweep_prefixes(settings: Settings) -> tuple[str, ...]:
    """The Hebrew prefixes a sweep also asks for written straight before the name: the
    QUERY_HEBREW_PREFIXES list search's prefix variants use (retrieve/hebrew.py)."""
    return parse_prefixes(settings.query_hebrew_prefixes)


def _as_ingest_builds(params: object) -> bool:
    """The text index splits and folds as ingest's TEXT_PHRASE_INDEX does: word tokenizer,
    lower case, no stemming, stop words or token-length bounds. Another tokenizer or case
    would leave out chunks the whole-name check accepts."""
    want = TEXT_PHRASE_INDEX
    return (
        isinstance(params, models.TextIndexParams)
        and params.tokenizer == want.tokenizer
        and params.lowercase is not False
        and bool(params.phrase_matching)
        and params.stemmer is None
        and params.stopwords is None
        and params.min_token_len is None
        and params.max_token_len is None
    )


async def phrase_index_state(qdrant: AsyncQdrantReader, collection: str) -> SweepIndex:
    """The phrase index of the physical collection as its server config reports it. Only
    `present` lets a sweep run."""
    try:
        info = await qdrant.get_collection(collection)
    except Exception:  # noqa: BLE001 - an unreadable config refuses, never scans
        return "unreadable"
    schema = getattr(info, "payload_schema", None)
    state = text_phrase_index_state_of(schema)
    if state == "absent":
        return "absent"
    index = schema.get(TEXT_PHRASE_FIELD) if isinstance(schema, dict) else None
    if state == "present" and _as_ingest_builds(getattr(index, "params", None)):
        return "present"
    return "other"


def response(request_id: str, result: SweepResult) -> WhereUsedResponse:
    return WhereUsedResponse(
        request_id=request_id,
        name=result.name,
        coverage=coverage_line(result),
        complete=result.cut == "none",
        cut=result.cut,
        chunks=result.chunks,
        groups_count=len(result.groups),
        documents=result.documents,
        groups=[
            WhereUsedGroup(
                doc_id=group.doc_id, title=group.title, heading=group.heading,
                chunks=len(group.matches), mentions=group.mentions,
                hits=[
                    WhereUsedChunk(
                        chunk_id=m.chunk_id, page_label=m.page_label, page_start=m.page_start,
                        page_end=m.page_end, chunk_type=m.chunk_type, mentions=m.mentions,
                    )
                    for m in group.matches
                ],
            )
            for group in result.groups
        ],
    )
