# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""Read whole on the answer path (docs/agent.md#read-whole): pack the whole text document or
library member a hit is from, by a token budget, with the named companions.

With READ_WHOLE_ENABLED on, after retrieval, selection, identifier lookups and neighbour
expansion: each retrieved hit's unit is identified from its stored payload (one read, no
text). A text document (`text_kind` stored) is every chunk of its `source_rev`; a library
member is every chunk of its `source_rev` under its own `heading_path` when its `doc_id`
is listed in READ_WHOLE_LIBRARIES (a converted library has one top-level bookmark per member
and nothing else); anything else, a manual among them, is left as packed today.

Units are tried in the rank order of their best hit, at most READ_WHOLE_MAX_DOCUMENTS of them.
A unit is counted first; one past READ_WHOLE_MAX_CHUNKS is too long and never fetched. It is
then fetched with the serving reader's scroll and taken only when it is whole: as many chunks
as the count, every section's ordinals unbroken from 0 (`answer_expand.reading_order`), and
its packer price inside what is left of READ_WHOLE_TOKEN_BUDGET. Taken, its chunks replace the
unit's hits and neighbours at its best hit's place, in document order, each its own entry.
After every hit's unit, when a member was read whole, the READ_WHOLE_COMPANIONS are tried the
same way from the budget left and placed after that member; a companion inside a unit already
counted is not counted or packed again.

Nothing here adds a point, changes ingest or ranking, or calls a model. The whole stage runs
within READ_WHOLE_BUDGET_S and half of what is left of the request deadline; a timeout or a
read error leaves the hits as they were. Spans get counts; logs get the error class only.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal, Protocol, cast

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
# maintainer's to approve). found = read + too_long + unread + missing, each unit once.
# too_long: over the chunk ceiling, over the budget left, past the document cap, or cut by the
# prompt's own trim; unread: not finished when the stage's time ran out, or a store error;
# missing: a companion name matching no single stored document, or a stored set that is not
# whole (fewer or more chunks than its count, or a broken ordinal run).
READ_WHOLE_LINE = (
    "Documents read whole: {read} of {found}; too long: {too_long}; "
    "not read in time: {unread}; not found or incomplete: {missing}."
)
# The identity read carries no text.
IDENTITY_FIELDS = ["source_rev", "doc_id", "heading_path", "text_kind"]

WholeMode = Literal["read", "fallback"]
WholeReason = Literal["no_reader", "no_time", "timeout", "lookup_error"]


class CountingReader(Protocol):
    """The exact point count read whole makes before it fetches (read-only)."""

    async def count(
        self, collection_name: str, *, count_filter: models.Filter | None = None, exact: bool = True,
    ) -> models.CountResult: ...


@dataclass(frozen=True)
class Unit:
    """A text document (`heading` None) or one member of a listed library."""

    source_rev: str
    heading: str | None = None


@dataclass(frozen=True)
class WholeOutcome:
    """What the stage did on one turn: counts and the chunk ids of each unit it packed whole
    (document order), never text. found = len(units) + too_long + unread + missing."""

    mode: WholeMode
    found: int = 0
    units: tuple[tuple[str, ...], ...] = ()
    too_long: int = 0
    unread: int = 0
    missing: int = 0
    # Parts of the above, for spans: too_long past the document cap; missing by cause.
    capped: int = 0
    unordered: int = 0
    incomplete: int = 0
    unresolved: int = 0
    reason: WholeReason | None = None

    def whole_units(self, entries: Sequence[EvidenceEntry]) -> list[tuple[str, ...]]:
        """The packed units every chunk of which the final prompt carries untrimmed."""
        whole = {e.chunk_id for e in entries
                 if e.start_char == 0 and e.included_chars == e.source_chars > 0}
        return [unit for unit in self.units if whole.issuperset(unit)]

    def line(self, entries: Sequence[EvidenceEntry]) -> str | None:
        """The fixed line, or None when the turn found no text document or member. A unit the
        prompt's trim cut counts as too long."""
        if self.found == 0:
            return None
        read = len(self.whole_units(entries))
        return READ_WHOLE_LINE.format(
            read=read, found=self.found, too_long=self.too_long + len(self.units) - read,
            unread=self.unread, missing=self.missing)

    def span_attributes(self) -> dict[str, str | int]:
        attributes: dict[str, str | int] = {
            "rag.read_whole_mode": self.mode,
            "rag.read_whole_found": self.found,
            "rag.read_whole_packed": len(self.units),
            "rag.read_whole_chunks": sum(len(unit) for unit in self.units),
            "rag.read_whole_too_long": self.too_long,
            "rag.read_whole_unread": self.unread,
            "rag.read_whole_missing": self.missing,
            "rag.read_whole_not_tried": self.capped,
            "rag.read_whole_unordered": self.unordered,
            "rag.read_whole_incomplete": self.incomplete,
            "rag.read_whole_unresolved": self.unresolved,
        }
        if self.reason is not None:
            attributes["rag.read_whole_reason"] = self.reason
        return attributes


def read_whole_names(value: str) -> tuple[str, ...]:
    """A validated names Setting as its names, in order (empty: none)."""
    return tuple(value.split(",")) if value else ()


def companion_names(value: str) -> tuple[tuple[str, str | None], ...]:
    """READ_WHOLE_COMPANIONS as (doc id, member or None): whole documents first, then members,
    each group in the order written."""
    out: list[tuple[str, str | None]] = []
    for name in read_whole_names(value):
        doc_id, _, member = name.partition("(")
        out.append((doc_id, member[:-1] if member else None))
    return tuple(sorted(out, key=lambda name: name[1] is not None))


@dataclass
class _State:
    """The stage's counts so far, kept when a timeout or an error ends it."""

    found: int = 0
    too_long: int = 0
    missing: int = 0
    capped: int = 0
    unordered: int = 0
    incomplete: int = 0
    unresolved: int = 0
    seen: set[Unit] = field(default_factory=set)
    # (doc id, member or None) of every hit's unit: a companion naming one is not tried.
    seen_names: set[tuple[str, str | None]] = field(default_factory=set)
    # Tokens of READ_WHOLE_TOKEN_BUDGET not yet taken, by the packer's estimate.
    budget: int = 0
    # Packed units in packing order, each with its records in document order.
    packed: list[tuple[Unit, list[models.Record], str]] = field(default_factory=list)
    packed_ids: set[str] = field(default_factory=set)
    # The member a packed companion follows.
    after: dict[Unit, Unit] = field(default_factory=dict)


class _Reader:
    def __init__(self, reader: StoredChunkReader, counter: CountingReader, settings: Settings) -> None:
        self._reader = reader
        self._counter = counter
        self._settings = settings

    async def identities(self, ids: list[str]) -> list[models.Record]:
        return await self._reader.retrieve(
            self._settings.qdrant_collection, ids, with_payload=IDENTITY_FIELDS)

    async def count(self, must: list[Any]) -> int:
        from qdrant_client import models

        result = await self._counter.count(
            self._settings.qdrant_collection, count_filter=models.Filter(must=must), exact=True)
        return int(result.count)

    async def fetch(self, must: list[Any], expected: int) -> list[models.Record]:
        """The points the conditions match, a page at a time, stopping one past `expected`."""
        from qdrant_client import models

        found: list[models.Record] = []
        offset: Any = None
        while len(found) <= expected:
            page, offset = await self._reader.scroll(
                self._settings.qdrant_collection, scroll_filter=models.Filter(must=must),
                limit=min(self._settings.read_whole_page_size, expected + 1 - len(found)),
                with_payload=True, offset=offset)
            found.extend(page)
            if offset is None or not page:
                break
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


async def _fetch_whole(
    reader: _Reader, settings: Settings, state: _State, must: list[Any],
) -> list[models.Record] | None:
    """Count, then fetch, a stored set; None (counted) when it is empty, too long or not the
    counted size. An empty set counts as missing."""
    expected = await reader.count(must)
    if expected == 0:
        state.missing += 1
        state.unresolved += 1
        return None
    if expected > settings.read_whole_max_chunks:
        state.too_long += 1
        return None
    records = await reader.fetch(must, expected)
    if len(records) != expected or len({str(r.id) for r in records}) != expected:
        state.missing += 1
        state.incomplete += 1
        return None
    return records


def _take(state: _State, unit: Unit, records: list[models.Record], best: str) -> bool:
    """Order and price one whole set; pack it when it fits what is left of the budget."""
    if unit.heading is not None and any(
            (r.payload or {}).get("heading_path") != unit.heading for r in records):
        # A store that returned a point outside its own member filter.
        state.missing += 1
        state.incomplete += 1
        return False
    ordered = reading_order(unit.source_rev, records)
    if ordered is None:
        state.missing += 1
        state.unordered += 1
        return False
    price = sum(priced_excerpt_tokens(hit_from_payload(str(r.id), r.payload or {}, 0.0))
                for r in ordered)
    if price > state.budget:
        state.too_long += 1
        return False
    state.budget -= price
    state.packed.append((unit, ordered, best))
    state.packed_ids.update(str(r.id) for r in ordered)
    return True


async def _companions(
    reader: _Reader, settings: Settings, state: _State, member: Unit, best: str,
    product: str | None, version: str | None,
) -> None:
    """Each named companion once: one stored revision in the request's scope, a text document
    when no member is named, a member only of a document that is not one. A companion inside a
    unit already counted (a hit's unit, or an earlier companion) is skipped uncounted."""
    scope = build_scope_filter(product=product, version=version)
    scope_must = list(scope.must) if scope is not None and isinstance(scope.must, list) else []
    for doc_id, member_name in companion_names(settings.read_whole_companions):
        if {(doc_id, None), (doc_id, member_name)} & state.seen_names:
            continue
        must = [_match("doc_id", doc_id), *scope_must]
        if member_name is not None:
            must.append(_match("heading_path", member_name))
        before = (state.missing, state.too_long)
        records = await _fetch_whole(reader, settings, state, must)
        if records is None:
            if (state.missing, state.too_long) != before:
                state.found += 1
            continue
        revisions = {(r.payload or {}).get("source_rev") for r in records}
        text = all(isinstance((r.payload or {}).get("text_kind"), str) for r in records)
        ids = {str(r.id) for r in records}
        source_rev = str(next(iter(revisions))) if len(revisions) == 1 else None
        unit = Unit(source_rev or "", member_name)
        if source_rev is not None and (
                unit in state.seen or Unit(source_rev) in state.seen or ids <= state.packed_ids):
            continue
        state.found += 1
        if source_rev is None or text == (member_name is not None) or ids & state.packed_ids:
            state.missing += 1
            state.unresolved += 1
            continue
        state.seen.add(unit)
        state.seen_names.add((doc_id, member_name))
        if _take(state, unit, records, best):
            state.after[unit] = member


async def _read(
    reader: _Reader, settings: Settings, hits: Sequence[SearchHit], state: _State,
    product: str | None, version: str | None,
) -> None:
    retrieved = list(dict.fromkeys(h.chunk_id for h in hits if not isinstance(h, NeighbourHit)))
    records = await reader.identities(retrieved)
    libraries = frozenset(read_whole_names(settings.read_whole_libraries))
    payloads = {str(r.id): r.payload or {} for r in records}
    units: dict[Unit, str] = {}
    for chunk_id in retrieved:
        payload = payloads.get(chunk_id)
        if payload is None:
            continue
        unit = _unit_of(payload, libraries)
        if unit is not None and unit not in units:
            units[unit] = chunk_id
            state.seen_names.add((str(payload.get("doc_id")), unit.heading))
    state.found = len(units)
    state.seen.update(units)
    state.budget = settings.read_whole_token_budget
    tried = 0
    for unit, best in units.items():
        if tried >= settings.read_whole_max_documents:
            state.too_long += 1
            state.capped += 1
            continue
        tried += 1
        fetched = await _fetch_whole(reader, settings, state, _unit_conditions(unit))
        if fetched is not None:
            _take(state, unit, fetched, best)
    first = next(((unit, best) for unit, _, best in state.packed if unit.heading is not None), None)
    if first is not None and settings.read_whole_companions:
        await _companions(reader, settings, state, first[0], first[1], product, version)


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
    """A held hit keeps its object, except that a reading-window chunk gives up its slot: it
    is packed as part of the unit, in the unit's place. Any other chunk is a separate hit built
    from its stored payload, carrying the best hit's score and its id as `neighbour_of`."""
    score = held[best].score
    out: list[SearchHit] = []
    for record in records:
        chunk_id = str(record.id)
        if chunk_id in held:
            hit = held[chunk_id]
            if isinstance(hit, NeighbourHit) and hit.window_slot() is not None:
                hit = hit.out_of_window()
            out.append(hit)
        else:
            out.append(NeighbourHit(
                **hit_from_payload(chunk_id, record.payload or {}, score).model_dump(),
                neighbour_of=best))
    return out


def _outcome(state: _State, mode: WholeMode, reason: WholeReason | None = None) -> WholeOutcome:
    """Read: the packed units. Fallback: nothing packed; every unit without an outcome of its
    own (packed ones included) was not read in time."""
    units = () if mode == "fallback" else tuple(
        tuple(str(r.id) for r in records) for _, records, _ in state.packed)
    return WholeOutcome(
        mode, found=state.found, units=units, too_long=state.too_long,
        unread=state.found - len(units) - state.too_long - state.missing, missing=state.missing,
        capped=state.capped, unordered=state.unordered, incomplete=state.incomplete,
        unresolved=state.unresolved, reason=reason)


async def read_whole(
    reader: StoredChunkReader | None, settings: Settings, hits: list[SearchHit], *,
    product: str | None, version: str | None,
    deadline_left: Callable[[], float | None] | None = None,
) -> tuple[list[SearchHit], WholeOutcome | None]:
    """The hits with each text document or member read whole; None when there were no hits.

    Bounded by `read_whole_budget_s` and half of `deadline_left()` at the start. A timeout or
    any read error returns `hits` itself; cancellation propagates. A reader without `count`
    reads nothing."""
    if not hits:
        return hits, None
    if reader is None or not callable(getattr(reader, "count", None)):
        return hits, WholeOutcome("fallback", reason="no_reader")
    counter = cast(CountingReader, reader)
    bound = settings.read_whole_budget_s
    left = deadline_left() if deadline_left is not None else None
    if left is not None:
        bound = min(bound, left / 2)
    if bound <= 0:
        return hits, WholeOutcome("fallback", reason="no_time")
    state = _State()
    try:
        async with asyncio.timeout(bound):
            await _read(_Reader(reader, counter, settings), settings, hits, state, product, version)
    except TimeoutError:
        log.warning("read whole timed out; packing the hits as found")
        return hits, _outcome(state, "fallback", "timeout")
    except Exception as exc:  # noqa: BLE001 — an optional stage must not fail the answer
        log.warning("read whole failed (%s); packing the hits as found", error_type(exc))
        return hits, _outcome(state, "fallback", "lookup_error")
    return _assemble(hits, state), _outcome(state, "read")
