# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""Exact identifier lookups of a long pasted message (docs/agent.md#long-messages).

With IDENTIFIER_LOOKUPS_ENABLED on, a message over `query_max_chars` whose distinct
identifiers are not all carried by its derived retrieval query gets, after the ordinary
retrieval, one exact lookup per distinct identifier in paste order: bounded in number, in
concurrency and in time, no model call. Their hits are appended after the turn's hits under
a packed cap (`answer_research.packed_room`), and a line written here, never by the model,
names the identifiers with no entry in the collection and those beyond the limits. Nothing
here logs; spans get counts only, never an identifier or any text.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, NamedTuple

from opentelemetry import trace

from mainframe_rag.agent.answer_research import packed_room
from mainframe_rag.agent.core_ports import IdentifierLookup, RetrievalResult
from mainframe_rag.agent.user_message import (
    PastedIdentifier,
    derive_retrieval_query,
    pasted_identifiers,
)
from mainframe_rag.retrieve.filters import QueryIdentifiers, parse_query
from mainframe_rag.retrieve.query import SearchHit, entry_headed

if TYPE_CHECKING:
    from mainframe_rag.config import Settings


class _LookupLine(NamedTuple):
    lead: str
    absent: str
    beyond: str
    more: str


# The one text of the line (fixed; identifiers are the user's own input, never manual text).
IDENTIFIER_LOOKUP_LINE = _LookupLine(
    lead="Identifier lookup:",
    absent="{count} identifier(s) from your message have no entry in the manuals collection: {ids}.",
    beyond=(
        "{count} identifier(s) from your message were beyond this answer's lookup limits "
        "and have no excerpt here: {ids}."
    ),
    more=", +{count} more",
)
# Identifiers named per part of the line; the rest are counted.
LINE_MAX_IDS = 40


def lookup_filter(identifier: PastedIdentifier) -> QueryIdentifiers:
    """The one-family, one-identifier filter of a lookup (a document number with its edition
    family, as the ordinary filter reads it)."""
    if identifier.family == "message_id":
        return QueryIdentifiers(message_ids=[identifier.value])
    if identifier.family == "system_code":
        return QueryIdentifiers(system_codes=[identifier.value])
    if identifier.family == "member":
        return QueryIdentifiers(members=[identifier.value])
    return QueryIdentifiers(doc_ids=parse_query(identifier.value).doc_ids)


def _named_by(query: QueryIdentifiers, identifier: PastedIdentifier) -> bool:
    if identifier.family == "message_id":
        return identifier.value in query.message_ids
    if identifier.family == "system_code":
        return identifier.value in query.system_codes
    if identifier.family == "member":
        return identifier.value in query.members
    return bool(set(lookup_filter(identifier).doc_ids) & set(query.doc_ids))


def carried_by_query(query: str) -> Callable[[PastedIdentifier], bool]:
    """Whether a retrieval query already filters on an identifier."""
    parsed = parse_query(query)
    return lambda identifier: _named_by(parsed, identifier)


def evidence_carries(hits: Sequence[SearchHit]) -> Callable[[PastedIdentifier], bool]:
    """Whether some hit is an entry for an identifier: a line of its stored text begins with
    the identifier (`entry_headed`, the ranking's rule), or, for a document number, the hit
    is from that document. A mention elsewhere (a running header, a cross-reference) is not
    an entry."""
    doc_ids = {hit.doc_id for hit in hits}

    def carries(identifier: PastedIdentifier) -> bool:
        if identifier.family == "doc_number":
            return bool(doc_ids & set(lookup_filter(identifier).doc_ids))
        return any(entry_headed(hit.text, [identifier.value]) for hit in hits)

    return carries


def _named(template: str, values: Sequence[str]) -> str:
    shown = ", ".join(values[:LINE_MAX_IDS])
    if len(values) > LINE_MAX_IDS:
        shown += IDENTIFIER_LOOKUP_LINE.more.format(count=len(values) - LINE_MAX_IDS)
    return template.format(count=len(values), ids=shown)


@dataclass(frozen=True)
class LookupOutcome:
    """What a message's lookups found: identifiers in paste order, those with no entry in the
    collection, and the chunk each found identifier's entry is held as."""

    identifiers: tuple[PastedIdentifier, ...]
    absent: frozenset[PastedIdentifier]
    entries: tuple[tuple[PastedIdentifier, str], ...]
    searched: int
    added: int

    def line(self, supplied: Sequence[SearchHit]) -> str | None:
        """The fixed line for the excerpts the model was given, or None when every identifier
        has an excerpt there. An identifier an excerpt carries is never named."""
        held = {hit.chunk_id for hit in supplied}
        entries = dict(self.entries)
        carries = evidence_carries(supplied)
        open_ids = [i for i in self.identifiers if entries.get(i) not in held and not carries(i)]
        absent = list(dict.fromkeys(i.value for i in open_ids if i in self.absent))
        beyond = list(dict.fromkeys(i.value for i in open_ids if i not in self.absent))
        parts = [
            _named(template, values)
            for template, values in (
                (IDENTIFIER_LOOKUP_LINE.absent, absent), (IDENTIFIER_LOOKUP_LINE.beyond, beyond),
            )
            if values
        ]
        return " ".join([IDENTIFIER_LOOKUP_LINE.lead, *parts]) if parts else None

    def span_attributes(self) -> dict[str, int]:
        return {
            "rag.identifier_lookup_identifiers": len(self.identifiers),
            "rag.identifier_lookup_searches": self.searched,
            "rag.identifier_lookup_absent": len(self.absent),
            "rag.identifier_lookup_added": self.added,
        }


async def _cancel(tasks: Sequence[asyncio.Task[list[SearchHit]]]) -> None:
    for task in tasks:
        if not task.done():
            task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


async def run_identifier_lookups(
    message: str,
    found: RetrievalResult,
    *,
    lookup: IdentifierLookup,
    product: str | None,
    version: str | None,
    settings: Settings,
    parent_span: trace.Span | None = None,
) -> RetrievalResult:
    """`found` plus the lookups' hits and outcome; `found` itself when the message is within
    `query_max_chars` or its derived query carries every identifier.

    At most `identifier_lookups_max` lookups, `identifier_lookups_concurrency` at a time;
    those still running after `identifier_lookups_budget_s` are cancelled and their identifiers
    count as beyond the limits. A lookup failure propagates (the turn's fixed retrieval
    failure). Each found identifier's top hit is appended in paste order, unless the turn holds
    it already, while `packed_room` under `identifier_lookups_packed_excerpts` leaves room."""
    if len(message) <= settings.query_max_chars:
        return found
    identifiers = pasted_identifiers(message)
    carried = carried_by_query(derive_retrieval_query(message, settings))
    if all(carried(identifier) for identifier in identifiers):
        return found
    todo = identifiers[: settings.identifier_lookups_max]
    gate = asyncio.Semaphore(settings.identifier_lookups_concurrency)

    async def _one(identifier: PastedIdentifier) -> list[SearchHit]:
        async with gate:
            return await lookup(
                lookup_filter(identifier), identifier.value,
                product=product, version=version, settings=settings,
            )

    tasks = [asyncio.create_task(_one(identifier)) for identifier in todo]
    try:
        async with asyncio.timeout(settings.identifier_lookups_budget_s) as budget:
            await asyncio.gather(*tasks)
    except TimeoutError:
        if not budget.expired():
            await _cancel(tasks)
            raise
    except BaseException:
        await _cancel(tasks)
        raise
    await _cancel(tasks)

    hits = list(found.hits)
    held = {hit.chunk_id for hit in hits}
    first = len(hits)
    absent: set[PastedIdentifier] = set()
    entries: list[tuple[PastedIdentifier, str]] = []
    searched = 0
    for identifier, task in zip(todo, tasks, strict=True):
        if task.cancelled():
            continue
        ranked = task.result()
        searched += 1
        if not ranked:
            absent.add(identifier)
            continue
        top = ranked[0]
        room = packed_room(settings.identifier_lookups_packed_excerpts, first, len(hits) - first)
        if top.chunk_id not in held and room > 0:
            hits.append(top)
            held.add(top.chunk_id)
        entry = next((hit.chunk_id for hit in ranked if hit.chunk_id in held), None)
        if entry is not None:
            entries.append((identifier, entry))
    outcome = LookupOutcome(
        identifiers=tuple(identifiers),
        absent=frozenset(absent),
        entries=tuple(entries),
        searched=searched,
        added=len(hits) - first,
    )
    if parent_span is not None:
        parent_span.set_attributes(outcome.span_attributes())
    return replace(found, hits=hits, identifier_lookups=outcome)
