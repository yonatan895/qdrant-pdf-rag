# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""Neighbour expansion on the answer path: append each hit's reading-order neighbours.

Ordinals come from matching point ids against ingest.chunk.make_chunk_id; order
is claimed only where stored fields prove it (fail closed), and any lookup
failure leaves the hits unchanged.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from mainframe_rag.agent.answer import names_identifier
from mainframe_rag.agent.core_ports import StoredChunkReader
from mainframe_rag.config import Settings
from mainframe_rag.ingest.chunk import make_chunk_id
from mainframe_rag.logs import error_type
from mainframe_rag.retrieve.filters import QueryIdentifiers, build_scope_filter, parse_query
from mainframe_rag.retrieve.query import NeighbourHit, SearchHit, hit_from_payload

if TYPE_CHECKING:
    from qdrant_client import models

log = logging.getLogger(__name__)

# A neighbour starts at most this many pages before or after its hit.
PAGE_WINDOW = 2
# One window scroll's limit; a fuller window is truncated and its hit not expanded.
WINDOW_SCROLL_LIMIT = 65
# Ordinals tried per section; chunks past it make the section unorderable.
ORDINAL_SCAN_MAX = 1024
# The identity read carries no text.
IDENTITY_FIELDS = ["source_rev", "heading_path", "page_start", "page_end"]
_SCOPE_FIELDS = ("product", "version")
# filters.build_filter's identifier fields less doc_id, which a neighbour shares with its hit.
_IDENTIFIER_FIELDS = ("message_ids", "members", "system_codes")

ExpandMode = Literal["expanded", "skipped", "fallback"]
ExpandReason = Literal["no_hits", "no_budget", "no_reader", "timeout", "lookup_error"]


@dataclass(frozen=True)
class ExpandOutcome:
    """What the stage did on one turn: fixed labels and counts, no text.
    'identifier_skipped' is None when the identifier rule was not in force."""

    mode: ExpandMode
    added: int = 0
    expanded: int = 0
    stopped: int = 0
    budget_cut: int = 0
    reason: ExpandReason | None = None
    identifier_skipped: int | None = None

    def span_attributes(self) -> dict[str, str | int]:
        attributes: dict[str, str | int] = {
            "rag.expand_mode": self.mode,
            "rag.expand_added": self.added,
            "rag.expand_hits": self.expanded,
            "rag.expand_stopped": self.stopped,
            "rag.expand_budget_cut": self.budget_cut,
        }
        if self.reason is not None:
            attributes["rag.expand_reason"] = self.reason
        if self.identifier_skipped is not None:
            attributes["rag.expand_identifier_skipped"] = self.identifier_skipped
        return attributes


def named_identifiers(query: str, anchor: str | None) -> QueryIdentifiers | None:
    """The identifiers the searched texts name, or None (rule off) when they name none.

    An empty result keeps the rule on, so no neighbour qualifies."""
    parsed = [parse_query(text) for text in (query, anchor)
              if text is not None and names_identifier(text)]
    if not parsed:
        return None
    return QueryIdentifiers(**{
        field: sorted({value for ids in parsed for value in getattr(ids, field)})
        for field in _IDENTIFIER_FIELDS
    })


def _carries(payload: dict[str, Any], named: QueryIdentifiers) -> bool:
    """Whether a stored chunk carries any named identifier in its own field (MatchAny)."""
    for field in _IDENTIFIER_FIELDS:
        stored, wanted = payload.get(field), getattr(named, field)
        if isinstance(stored, list) and any(value in wanted for value in stored):
            return True
    return False


def _page(raw: object) -> int | None:
    return raw if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0 else None


@dataclass(frozen=True)
class _Stored:
    chunk_id: str
    heading: str  # the raw stored heading_path: the chunk key's segment
    page_start: int
    page_end: int | None
    payload: dict[str, Any]


class _Window:
    """Every stored chunk of one source revision starting within PAGE_WINDOW
    pages of a hit's page, and the reading order those chunks prove."""

    def __init__(
        self, source_rev: str, last_page: int, records: Sequence[models.Record], truncated: bool,
    ) -> None:
        self.source_rev = source_rev
        self.last_page = last_page
        # Truncated or missing identity fields: nothing is ordered from it.
        self.whole = not truncated
        self.by_id: dict[str, _Stored] = {}
        self._pages: dict[int, list[_Stored]] = {}
        self._sections: dict[str, list[_Stored]] = {}
        self._ordinals: dict[str, dict[str, int] | None] = {}
        self._orders: dict[int, list[_Stored] | None] = {}
        # Headings run_ordinals found in more than one occurrence, and the position of each
        # chunk-bearing page (whole sets only; built once, on first use).
        self._repeated: set[str] = set()
        self._page_at: dict[int, int] | None = None
        for record in records:
            payload = record.payload or {}
            heading, start = payload.get("heading_path"), _page(payload.get("page_start"))
            if not isinstance(heading, str) or start is None or payload.get("source_rev") != source_rev:
                self.whole = False
                continue
            chunk = _Stored(str(record.id), heading, start, _page(payload.get("page_end")), payload)
            self.by_id[chunk.chunk_id] = chunk
            self._pages.setdefault(start, []).append(chunk)
            self._sections.setdefault(heading, []).append(chunk)
        self.pages = sorted(self._pages)

    def sections(self) -> list[str]:
        return list(self._sections)

    def prove_ordinals(self, heading: str, ordinals: dict[str, int]) -> None:
        self._ordinals[heading] = ordinals

    def ordinals(self, heading: str) -> dict[str, int] | None:
        """Chunk id to ordinal for the section; None when a chunk has no ordinal or two share one."""
        if heading not in self._ordinals:
            self._ordinals[heading] = self._match_ordinals(heading)
        return self._ordinals[heading]

    def _match_ordinals(self, heading: str) -> dict[str, int] | None:
        chunks = self._sections[heading]
        wanted = {chunk.chunk_id for chunk in chunks}
        starts = sorted({chunk.page_start for chunk in chunks})
        found: dict[str, int] = {}
        for ordinal in range(ORDINAL_SCAN_MAX):
            matched = [
                chunk_id for start in starts
                if (chunk_id := make_chunk_id(self.source_rev, heading, start, ordinal)) in wanted
                and self.by_id[chunk_id].page_start == start
            ]
            if len(matched) > 1:
                return None
            for chunk_id in matched:
                found[chunk_id] = ordinal
            if len(found) == len(wanted):
                return found
        return None

    def run_ordinals(self, heading: str) -> dict[str, int] | None:
        """Chunk id to ordinal for a heading path whose stored set is known to be complete, as
        ingest.chunk.make_chunks numbers it: each occurrence of the path (a section) numbers its
        chunks 0..n-1 in page order, so the path's chunks form one or more runs. On each start
        page, in page order, they must be exactly the next numbers of the current run, which
        runs on only from the chunk-bearing page of this set just before (sections never
        interleave, so in a whole document another section's page ends a run; a member's set
        holds no other section, so there any two of its pages are adjacent), or a new run's
        0..k-1. Linear in the set; None on a gap, a repeated number, a run not starting at 0,
        or a run continued past another section's page."""
        by_start: dict[int, set[str]] = {}
        for chunk in self._sections[heading]:
            by_start.setdefault(chunk.page_start, set()).add(chunk.chunk_id)
        if self._page_at is None:
            self._page_at = {page: at for at, page in enumerate(self.pages)}
        index = self._page_at
        found: dict[str, int] = {}
        runs, following, last = 0, 0, -1
        for start in sorted(by_start):
            ids = by_start[start]
            fresh = make_chunk_id(self.source_rev, heading, start, 0) in ids
            if not fresh and (not runs or index[start] != last + 1):
                return None
            first = 0 if fresh else following
            for ordinal in range(first, first + len(ids)):
                chunk_id = make_chunk_id(self.source_rev, heading, start, ordinal)
                if chunk_id not in ids:
                    return None
                found[chunk_id] = ordinal
            runs += fresh
            following, last = first + len(ids), index[start]
        if runs > 1:
            self._repeated.add(heading)
        return found

    def ordinal(self, chunk: _Stored) -> int | None:
        ordinals = self.ordinals(chunk.heading)
        return None if ordinals is None else ordinals[chunk.chunk_id]

    def page_order(self, page: int) -> list[_Stored] | None:
        """The chunks starting on 'page' in proven reading order, else None."""
        if page not in self._orders:
            self._orders[page] = self._order_page(page)
        return self._orders[page]

    def _order_page(self, page: int) -> list[_Stored] | None:
        """Ordinal order within a section; across sections at most one continuing,
        one confined, then one running on. Anything else is not orderable."""
        by_section: dict[str, list[_Stored]] = {}
        for chunk in self._pages[page]:
            by_section.setdefault(chunk.heading, []).append(chunk)
        continuing: list[str] = []
        starting: list[str] = []
        for heading, chunks in by_section.items():
            ordinals = self.ordinals(heading)
            if ordinals is None:
                return None
            chunks.sort(key=lambda chunk: ordinals[chunk.chunk_id])
            (starting if ordinals[chunks[0].chunk_id] == 0 else continuing).append(heading)
        if len(continuing) > 1 or len(starting) > 2:
            return None
        if len(starting) == 2 and self._repeated.intersection(starting):
            # Whether a repeated path runs on is not provable from its other occurrences.
            return None
        if len(starting) == 2:
            # Two sections start here: one must provably end here and the
            # other provably run on.
            starting.sort(key=lambda heading: self._runs_past(heading, page))
            first, second = starting
            if (self._runs_past(first, page) or not self._ends_on(first, page)
                    or not self._runs_past(second, page)):
                return None
        return [chunk for heading in (*continuing, *starting) for chunk in by_section[heading]]

    def _runs_past(self, heading: str, page: int) -> bool:
        return any(
            chunk.page_start > page or (chunk.page_end is not None and chunk.page_end > page)
            for chunk in self._sections[heading]
        )

    def _ends_on(self, heading: str, page: int) -> bool:
        return page < self.last_page and all(
            chunk.page_end is not None and chunk.page_end <= page
            for chunk in self._sections[heading]
        )

    def run(
        self, hit: _Stored, step: Literal[1, -1], cap: int, in_scope: _ScopeCheck,
    ) -> tuple[list[_Stored], bool]:
        """Up to 'cap' chunks after (step 1) or before (step -1) the hit, nearest
        first, and whether a rule stopped the walk."""
        order = self.page_order(hit.page_start)
        if order is None:
            return [], True
        position, page_at = order.index(hit), self.pages.index(hit.page_start)
        run: list[_Stored] = []
        current = hit
        while len(run) < cap:
            position += step
            if not 0 <= position < len(order):
                page_at += step
                if not 0 <= page_at < len(self.pages):
                    return run, False
                next_order = self.page_order(self.pages[page_at])
                if next_order is None:
                    return run, True
                order, position = next_order, (0 if step == 1 else len(next_order) - 1)
            candidate = order[position]
            earlier, later = (current, candidate) if step == 1 else (candidate, current)
            before, after = self.ordinal(earlier), self.ordinal(later)
            if before is None or after is None:
                return run, True
            # Same section: the next ordinal, nothing missing between. Another
            # section: only into, or back out of, that section's first chunk.
            if after != (before + 1 if earlier.heading == later.heading else 0):
                return run, True
            if not in_scope(candidate.payload):
                return run, True
            run.append(candidate)
            current = candidate
        return run, False


def reading_order(source_rev: str, records: Sequence[models.Record]) -> list[models.Record] | None:
    """Every record of a complete stored set of one source revision (all of a document, or all
    of one section) in the reading order the rules above prove, else None: a section whose
    ordinals do not run unbroken from 0, a page they cannot order, a record without the
    identity fields, or a record of another revision. With the
    whole set known, no later page holds more of a section, so its last page proves an ending
    as any other page does."""
    if not records:
        return []
    last = 0
    for record in records:
        payload = record.payload or {}
        end = _page(payload.get("page_end"))
        last = max(last, end if end is not None else _page(payload.get("page_start")) or 0)
    window = _Window(source_rev, last + 1, records, truncated=False)
    if not window.whole:
        return None
    # The set is the whole section or document, so every section's ordinals must run
    # unbroken from 0: a missing first or middle chunk is refused here (a missing last chunk
    # is not visible in ordinals). Proven once per section, linearly.
    for heading in window.sections():
        ordinals = window.run_ordinals(heading)
        if ordinals is None:
            return None
        window.prove_ordinals(heading, ordinals)
    ordered: list[_Stored] = []
    for page in window.pages:
        order = window.page_order(page)
        if order is None:
            return None
        ordered.extend(order)
    by_id = {str(record.id): record for record in records}
    if len(ordered) != len(by_id) or len(by_id) != len(records):
        return None
    return [by_id[chunk.chunk_id] for chunk in ordered]


class _ScopeCheck:
    """A neighbour must be in the request's scope and carry its hit's product and version."""

    def __init__(self, product: str | None, version: str | None, hit_payload: dict[str, Any]):
        scope = build_scope_filter(product=product, version=version)
        must = [] if scope is None or not isinstance(scope.must, list) else scope.must
        self._required: dict[str, object] = {}
        # A scope condition this check cannot read admits nothing.
        self._readable = True
        for cond in must:
            key = getattr(cond, "key", None)
            value = getattr(getattr(cond, "match", None), "value", None)
            if isinstance(key, str) and value is not None:
                self._required[key] = value
            else:
                self._readable = False
        self._hit = hit_payload

    def __call__(self, payload: dict[str, Any]) -> bool:
        if any(payload.get(key) != self._hit.get(key) for key in _SCOPE_FIELDS):
            return False
        return self._readable and all(
            payload.get(key) == value for key, value in self._required.items())


async def _lookup(
    reader: StoredChunkReader, collection: str, hits: Sequence[SearchHit],
) -> tuple[dict[str, tuple[str, int]], dict[tuple[str, int], _Window]]:
    """The hits' identity fields, then one concurrent scroll per distinct
    (source_rev, page): at most 1 + len(hits) reads."""
    from qdrant_client import models

    records = await reader.retrieve(
        collection, [hit.chunk_id for hit in hits], with_payload=IDENTITY_FIELDS)
    identities: dict[str, tuple[str, int]] = {}
    for record in records:
        payload = record.payload or {}
        source_rev, start = payload.get("source_rev"), _page(payload.get("page_start"))
        if isinstance(source_rev, str) and source_rev and start is not None:
            identities[str(record.id)] = (source_rev, start)

    async def window(source_rev: str, page: int) -> _Window:
        found, more = await reader.scroll(
            collection,
            scroll_filter=models.Filter(must=[
                models.FieldCondition(key="source_rev", match=models.MatchValue(value=source_rev)),
                models.FieldCondition(key="page_start", range=models.Range(
                    gte=max(page - PAGE_WINDOW, 0), lte=page + PAGE_WINDOW)),
            ]),
            limit=WINDOW_SCROLL_LIMIT, with_payload=True,
        )
        return _Window(source_rev, page + PAGE_WINDOW, found, truncated=more is not None)

    keys = list(dict.fromkeys(
        identities[hit.chunk_id] for hit in hits if hit.chunk_id in identities))
    async with asyncio.TaskGroup() as group:
        tasks = [group.create_task(window(*key)) for key in keys]
    return identities, {key: task.result() for key, task in zip(keys, tasks, strict=True)}


def _nearest_first(forward: list[_Stored], backward: list[_Stored], cap: int) -> list[tuple[int, _Stored]]:
    """One hit's (offset, chunk) neighbours, nearest first, after before before, capped."""
    out: list[tuple[int, _Stored]] = []
    for distance in range(max(len(forward), len(backward))):
        if distance < len(forward):
            out.append((distance + 1, forward[distance]))
        if distance < len(backward):
            out.append((-(distance + 1), backward[distance]))
    return out[:cap]


def _place(
    hits: Sequence[SearchHit], found: list[list[tuple[int, _Stored]]], budget: int,
    named: QueryIdentifiers | None, *, keep_header: bool = False,
) -> tuple[list[SearchHit], int, int, int]:
    """The budget rule: slots by distance then hit rank; held chunks take none.

    Returns (hits, hits expanded, neighbours cut, identifier-skipped)."""
    held = {hit.chunk_id for hit in hits}
    kept: list[tuple[int, int, _Stored]] = []
    cut = skipped = 0
    for distance in range(max((len(run) for run in found), default=0)):
        for rank, run in enumerate(found):
            if distance >= len(run) or run[distance][1].chunk_id in held:
                continue
            if named is not None and not _carries(run[distance][1].payload, named):
                skipped += 1
                continue
            if len(kept) >= budget:
                cut += 1
                continue
            offset, chunk = run[distance]
            held.add(chunk.chunk_id)
            kept.append((rank, offset, chunk))
    kept.sort(key=lambda entry: entry[:2])
    neighbours: list[SearchHit] = []
    for rank, _, chunk in kept:
        stored = hit_from_payload(chunk.chunk_id, chunk.payload, hits[rank].score)
        neighbour = NeighbourHit(**stored.model_dump(), neighbour_of=hits[rank].chunk_id)
        # the stored header the currency line reads, only when it is on
        neighbours.append(neighbour.with_header_of(stored) if keep_header else neighbour)
    return [*hits, *neighbours], len({rank for rank, _, _ in kept}), cut, skipped


async def expand_hits(
    reader: StoredChunkReader | None, settings: Settings, hits: list[SearchHit], *,
    product: str | None, version: str | None, query: str, anchor: str | None = None,
) -> tuple[list[SearchHit], ExpandOutcome]:
    """The hits with neighbours appended, under 'evidence_timeout_s'.

    Any failure returns 'hits' itself; cancellation propagates."""
    if not hits:
        return hits, ExpandOutcome("skipped", reason="no_hits")
    if settings.answer_expand_budget == 0:
        return hits, ExpandOutcome("skipped", reason="no_budget")
    if reader is None:
        return hits, ExpandOutcome("fallback", reason="no_reader")
    try:
        async with asyncio.timeout(settings.evidence_timeout_s):
            identities, windows = await _lookup(reader, settings.qdrant_collection, hits)
        cap = settings.answer_expand_per_hit
        found: list[list[tuple[int, _Stored]]] = []
        stopped = 0
        for hit in hits:
            window = windows.get(identities[hit.chunk_id]) if hit.chunk_id in identities else None
            stored = None if window is None or not window.whole else window.by_id.get(hit.chunk_id)
            if window is None or stored is None:
                found.append([])
                stopped += 2
                continue
            in_scope = _ScopeCheck(product, version, stored.payload)
            forward, forward_stopped = window.run(stored, 1, cap, in_scope)
            backward, backward_stopped = window.run(stored, -1, cap, in_scope)
            found.append(_nearest_first(forward, backward, cap))
            stopped += forward_stopped + backward_stopped
        named = named_identifiers(query, anchor)
        packed, expanded, cut, skipped = _place(
            hits, found, settings.answer_expand_budget, named,
            keep_header=settings.answer_currency_line_enabled)
    except TimeoutError:
        log.warning("neighbour expansion timed out; packing the hits unchanged")
        return hits, ExpandOutcome("fallback", reason="timeout")
    except Exception as exc:  # noqa: BLE001 — an optional stage must not fail the answer
        cause = exc.exceptions[0] if isinstance(exc, ExceptionGroup) else exc
        log.warning("neighbour expansion failed (%s); packing the hits unchanged", error_type(cause))
        return hits, ExpandOutcome("fallback", reason="lookup_error")
    return packed, ExpandOutcome(
        "expanded", added=len(packed) - len(hits), expanded=expanded, stopped=stopped, budget_cut=cut,
        identifier_skipped=None if named is None else skipped)
