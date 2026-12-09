# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""Read whole on the answer path (docs/agent.md#read-whole): pack the whole text document or
library member a hit is from, by a token budget, with the named companions.

With READ_WHOLE_ENABLED on, after retrieval, selection, identifier lookups and neighbour
expansion: each retrieved hit's unit is identified from its stored payload (one read, no
text). A text document (`text_kind` stored) is every chunk of its `source_rev`; a library
member is every chunk of its `source_rev` under its own `heading_path` when its `doc_id`
is listed in READ_WHOLE_LIBRARIES (a converted library has one top-level bookmark per member
and nothing else); anything else, a manual among them, is left as packed today. Units go in
the rank order of their best hit. A unit is fetched with the serving reader's scroll, ordered
by the neighbour-expansion rules over the whole set (`answer_expand.reading_order`) and taken
when its packer price fits what is left of READ_WHOLE_TOKEN_BUDGET; it then replaces that
unit's hits and neighbours at its best hit's place, each chunk its own entry. A unit that does
not fit, or has more than READ_WHOLE_MAX_CHUNKS chunks, stays as packed today. The first
member read whole brings the READ_WHOLE_COMPANIONS after it, inside the same budget, each once.

Nothing here adds a point, changes ingest or ranking, or calls a model. The whole stage runs
within READ_WHOLE_BUDGET_S and half of what is left of the request deadline; a timeout or a
read error leaves the hits as they were. Spans get counts; logs get the error class only.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

from mainframe_rag.agent.answer import EvidenceEntry, priced_excerpt_tokens
from mainframe_rag.agent.answer_expand import reading_order
from mainframe_rag.agent.core_ports import StoredChunkReader
from mainframe_rag.config import Settings
from mainframe_rag.logs import error_type
from mainframe_rag.retrieve.filters import build_scope_filter
from mainframe_rag.retrieve.query import NeighbourHit, SearchHit, hit_from_payload

if TYPE_CHECKING:
    from qdrant_client import models

log = logging.getLogger(__name__)

# The one line the answer opens with when a turn found a text document or member (the
# maintainer's to approve). read: units every chunk of which the final prompt carries whole;
# found: units among the hits, and companions tried; too_long: units left out for their length
# (over the chunk ceiling, over the budget left, or cut by the prompt's own trim).
READ_WHOLE_LINE = "Documents read whole: {read} of {found} found; {too_long} too long to read whole."
# The identity read carries no text.
IDENTITY_FIELDS = ["source_rev", "doc_id", "heading_path", "text_kind"]

WholeMode = Literal["read", "fallback"]
WholeReason = Literal["no_reader", "no_time", "timeout", "lookup_error"]


@dataclass(frozen=True)
class Unit:
    """A text document (`heading` None) or one member of a listed library."""

    source_rev: str
    heading: str | None = None


@dataclass(frozen=True)
class WholeOutcome:
    """What the stage did on one turn: counts and the chunk ids of each unit it packed whole
    (document order), never text. `found` counts every unit seen; the rest of `found` past
    `packed` and `too_long` was not tried (the document cap), not orderable, or not resolved."""

    mode: WholeMode
    found: int = 0
    units: tuple[tuple[str, ...], ...] = ()
    too_long: int = 0
    not_tried: int = 0
    unordered: int = 0
    unresolved: int = 0
    reason: WholeReason | None = None

    def counts(self, entries: Sequence[EvidenceEntry]) -> tuple[int, int]:
        """(read whole, too long) against the final prompt: a unit is read whole only when every
        one of its chunks is an untrimmed entry; one the trim cut is too long."""
        whole = {e.chunk_id for e in entries
                 if e.start_char == 0 and e.included_chars == e.source_chars > 0}
        read = sum(1 for unit in self.units if whole.issuperset(unit))
        return read, self.too_long + len(self.units) - read

    def line(self, entries: Sequence[EvidenceEntry]) -> str | None:
        """The fixed line, or None when the turn found no text document or member."""
        if self.found == 0:
            return None
        read, too_long = self.counts(entries)
        return READ_WHOLE_LINE.format(read=read, found=self.found, too_long=too_long)

    def span_attributes(self) -> dict[str, str | int]:
        attributes: dict[str, str | int] = {
            "rag.read_whole_mode": self.mode,
            "rag.read_whole_found": self.found,
            "rag.read_whole_packed": len(self.units),
            "rag.read_whole_chunks": sum(len(unit) for unit in self.units),
            "rag.read_whole_too_long": self.too_long,
            "rag.read_whole_not_tried": self.not_tried,
            "rag.read_whole_unordered": self.unordered,
            "rag.read_whole_unresolved": self.unresolved,
        }
        if self.reason is not None:
            attributes["rag.read_whole_reason"] = self.reason
        return attributes


def read_whole_names(value: str) -> tuple[str, ...]:
    """A validated names Setting as its names, in order (empty: none)."""
    return tuple(value.split(",")) if value else ()


def companion_names(value: str) -> tuple[tuple[str, str | None], ...]:
    """READ_WHOLE_COMPANIONS as (doc id, member or None), in order."""
    out: list[tuple[str, str | None]] = []
    for name in read_whole_names(value):
        doc_id, _, member = name.partition("(")
        out.append((doc_id, member[:-1] if member else None))
    return tuple(out)


class _TooLong(Exception):
    """A unit with more chunks than the ceiling: stop fetching it."""


@dataclass
class _State:
    """The stage's counts so far, kept when a timeout or an error ends it."""

    found: int = 0
    too_long: int = 0
    not_tried: int = 0
    unordered: int = 0
    unresolved: int = 0
    seen: set[Unit] = field(default_factory=set)
    # Tokens of READ_WHOLE_TOKEN_BUDGET not yet taken, by the packer's estimate.
    budget: int = 0
    # Packed units in packing order, each with its records in document order.
    packed: list[tuple[Unit, list[models.Record], str]] = field(default_factory=list)
    # The member a packed companion follows.
    after: dict[Unit, Unit] = field(default_factory=dict)


class _Reader:
    def __init__(self, reader: StoredChunkReader, settings: Settings) -> None:
        self._reader = reader
        self._settings = settings

    async def identities(self, ids: list[str]) -> list[models.Record]:
        return await self._reader.retrieve(
            self._settings.qdrant_collection, ids, with_payload=IDENTITY_FIELDS)

    async def fetch(self, must: list[Any]) -> list[models.Record]:
        """Every point the conditions match, a page at a time; _TooLong past the chunk ceiling."""
        from qdrant_client import models

        found: list[models.Record] = []
        offset: Any = None
        while True:
            page, offset = await self._reader.scroll(
                self._settings.qdrant_collection, scroll_filter=models.Filter(must=must),
                limit=self._settings.read_whole_page_size, with_payload=True, offset=offset)
            found.extend(page)
            if len(found) > self._settings.read_whole_max_chunks:
                raise _TooLong
            if offset is None:
                return found


def _match(key: str, value: str) -> Any:
    from qdrant_client import models

    return models.FieldCondition(key=key, match=models.MatchValue(value=value))


def _unit_conditions(unit: Unit) -> list[Any]:
    """The source revision (indexed), then the member's heading (not indexed; read only inside
    the revision)."""
    must = [_match("source_rev", unit.source_rev)]
    return must if unit.heading is None else [*must, _match("heading_path", unit.heading)]


def _unit_of(payload: dict[str, Any], libraries: frozenset[str]) -> Unit | None:
    source_rev = payload.get("source_rev")
    if not isinstance(source_rev, str) or not source_rev:
        return None
    if isinstance(payload.get("text_kind"), str):
        return Unit(source_rev)
    heading = payload.get("heading_path")
    if payload.get("doc_id") in libraries and isinstance(heading, str) and heading:
        return Unit(source_rev, heading)
    return None


def _take(state: _State, unit: Unit, records: list[models.Record], best: str) -> bool:
    """Order and price one fetched unit; pack it when it fits what is left of the budget."""
    ordered = reading_order(unit.source_rev, records)
    if ordered is None:
        state.unordered += 1
        return False
    price = sum(priced_excerpt_tokens(hit_from_payload(str(r.id), r.payload or {}, 0.0))
                for r in ordered)
    if price > state.budget:
        state.too_long += 1
        return False
    state.budget -= price
    state.packed.append((unit, ordered, best))
    return True


async def _companions(
    reader: _Reader, settings: Settings, state: _State, member: Unit, best: str,
    product: str | None, version: str | None,
) -> None:
    """Each named companion once, after the first member read whole: one stored revision in
    the request's scope, a text document when no member is named."""
    scope = build_scope_filter(product=product, version=version)
    scope_must = list(scope.must) if scope is not None and isinstance(scope.must, list) else []
    for doc_id, member_name in companion_names(settings.read_whole_companions):
        must = [_match("doc_id", doc_id), *scope_must]
        if member_name is not None:
            must.append(_match("heading_path", member_name))
        try:
            records = await reader.fetch(must)
        except _TooLong:
            state.found += 1
            state.too_long += 1
            continue
        revisions = {(r.payload or {}).get("source_rev") for r in records}
        text = all(isinstance((r.payload or {}).get("text_kind"), str) for r in records)
        if len(revisions) != 1 or not (member_name is not None or text):
            state.found += 1
            state.unresolved += 1
            continue
        [source_rev] = revisions
        unit = Unit(str(source_rev), member_name)
        if unit in state.seen:
            continue
        state.seen.add(unit)
        state.found += 1
        if _take(state, unit, records, best):
            state.after[unit] = member


async def _read(
    reader: _Reader, settings: Settings, hits: Sequence[SearchHit], state: _State,
    product: str | None, version: str | None,
) -> None:
    retrieved = list(dict.fromkeys(h.chunk_id for h in hits if not isinstance(h, NeighbourHit)))
    records = await reader.identities(retrieved)
    libraries = frozenset(read_whole_names(settings.read_whole_libraries))
    identity = {str(r.id): _unit_of(r.payload or {}, libraries) for r in records}
    units: dict[Unit, str] = {}
    for chunk_id in retrieved:
        unit = identity.get(chunk_id)
        if unit is not None and unit not in units:
            units[unit] = chunk_id
    state.budget = settings.read_whole_token_budget
    read = 0
    companions_done = False
    for unit, best in units.items():
        if unit in state.seen:
            continue
        state.seen.add(unit)
        state.found += 1
        if read >= settings.read_whole_max_documents:
            state.not_tried += 1
            continue
        try:
            fetched = await reader.fetch(_unit_conditions(unit))
        except _TooLong:
            state.too_long += 1
            continue
        if not _take(state, unit, fetched, best):
            continue
        read += 1
        if unit.heading is not None and not companions_done:
            companions_done = True
            await _companions(reader, settings, state, unit, best, product, version)


def _assemble(hits: Sequence[SearchHit], state: _State) -> list[SearchHit]:
    """The hits with each packed unit, and the companions after the member that brought them,
    at the place of the unit's first chunk in the list (its best hit); a chunk once."""
    held = {h.chunk_id: h for h in hits}
    block_of: dict[str, int] = {}
    blocks: list[list[SearchHit]] = []
    for unit, _, _ in state.packed:
        if unit in state.after:
            continue
        block: list[SearchHit] = []
        for packed_unit, packed_records, packed_best in state.packed:
            if packed_unit is unit or state.after.get(packed_unit) == unit:
                block.extend(_as_hits(packed_records, packed_best, held))
        for hit in block:
            block_of[hit.chunk_id] = len(blocks)
        blocks.append(block)
    out: list[SearchHit] = []
    placed: set[int] = set()
    for hit in hits:
        index = block_of.get(hit.chunk_id)
        if index is None:
            out.append(hit)
        elif index not in placed:
            placed.add(index)
            out.extend(blocks[index])
    return out


def _as_hits(
    records: Sequence[models.Record], best: str, held: dict[str, SearchHit],
) -> list[SearchHit]:
    """A held hit keeps its object; any other chunk is a separate hit built from its stored
    payload, carrying the best hit's score and its id as `neighbour_of`."""
    score = held[best].score
    out: list[SearchHit] = []
    for record in records:
        chunk_id = str(record.id)
        if chunk_id in held:
            out.append(held[chunk_id])
        else:
            out.append(NeighbourHit(
                **hit_from_payload(chunk_id, record.payload or {}, score).model_dump(),
                neighbour_of=best))
    return out


def _outcome(state: _State, mode: WholeMode, reason: WholeReason | None = None) -> WholeOutcome:
    units = () if mode == "fallback" else tuple(
        tuple(str(r.id) for r in records) for _, records, _ in state.packed)
    return WholeOutcome(
        mode, found=state.found, units=units, too_long=state.too_long, not_tried=state.not_tried,
        unordered=state.unordered, unresolved=state.unresolved, reason=reason)


async def read_whole(
    reader: StoredChunkReader | None, settings: Settings, hits: list[SearchHit], *,
    product: str | None, version: str | None,
    deadline_left: Callable[[], float | None] | None = None,
) -> tuple[list[SearchHit], WholeOutcome | None]:
    """The hits with each text document or member read whole; None when there were no hits.

    Bounded by `read_whole_budget_s` and half of `deadline_left()` at the start. A timeout or
    any read error returns `hits` itself; cancellation propagates."""
    if not hits:
        return hits, None
    if reader is None:
        return hits, WholeOutcome("fallback", reason="no_reader")
    bound = settings.read_whole_budget_s
    left = deadline_left() if deadline_left is not None else None
    if left is not None:
        bound = min(bound, left / 2)
    if bound <= 0:
        return hits, WholeOutcome("fallback", reason="no_time")
    state = _State()
    try:
        async with asyncio.timeout(bound):
            await _read(_Reader(reader, settings), settings, hits, state, product, version)
    except TimeoutError:
        log.warning("read whole timed out; packing the hits as found")
        return hits, _outcome(state, "fallback", "timeout")
    except Exception as exc:  # noqa: BLE001 — an optional stage must not fail the answer
        log.warning("read whole failed (%s); packing the hits as found", error_type(exc))
        return hits, _outcome(state, "fallback", "lookup_error")
    return _assemble(hits, state), _outcome(state, "read")
