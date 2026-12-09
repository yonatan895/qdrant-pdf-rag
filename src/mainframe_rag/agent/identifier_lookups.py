# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""Exact identifier lookups of a long pasted message (docs/agent.md#long-messages).

With IDENTIFIER_LOOKUPS_ENABLED on, a message over `query_max_chars` whose distinct
identifiers are not all carried by its derived retrieval query gets, after the ordinary
retrieval, one exact lookup per distinct identifier in paste order: bounded in number, in
concurrency and in time, no model call. Their hits are appended after the turn's hits under
a packed cap (`answer_research.packed_room`). A line written here, never by the model, says
only what the code knows about this answer's evidence: which looked-up identifiers no
supplied excerpt has an entry for, and how many were not checked. It claims nothing about the
collection. Nothing here logs; spans get counts only, never an identifier or any text.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable, Iterable, Sequence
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
from mainframe_rag.regexes import find_system_codes
from mainframe_rag.retrieve.filters import QueryIdentifiers, parse_query
from mainframe_rag.retrieve.query import SearchHit

if TYPE_CHECKING:
    from mainframe_rag.config import Settings


class _LookupLine(NamedTuple):
    unheaded: str
    not_looked_up: str
    more: str


# The one text of the line (fixed; identifiers are the user's own input, never manual text).
IDENTIFIER_LOOKUP_LINE = _LookupLine(
    unheaded="No supplied excerpt has an entry for: {ids}.",
    not_looked_up="Not checked (too many identifiers or out of time): {count}.",
    more=", +{count} more",
)
# Identifiers named in the first part; the rest are counted there.
LINE_MAX_IDS = 40
# A line's leading word, after leading non-word characters (`entry_headed`'s rule).
_LINE_HEAD = re.compile(r"[^\w\n]*([\w-]+)")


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


def excerpt_heads(texts: Iterable[str]) -> frozenset[str]:
    """Every identifier some line of `texts` begins with, upper-cased, in one pass over the text.

    `entry_headed`'s rule: after leading non-word characters, the line's leading word, and
    each part of it that ends before a hyphen (`GC99-1234-01` heads `GC99-1234-01` and
    `GC99-1234`), plus the canonical completion code a leading token spells (`S0C4` heads
    `0C4`, as the paste side reads it). An identifier heads a line when its upper-cased form
    is in the set."""
    heads: set[str] = set()
    for text in texts:
        for line in text.split("\n"):
            match = _LINE_HEAD.match(line)
            if match is None:
                continue
            token = match.group(1).upper()
            heads.add(token)
            heads.update(find_system_codes(token))
            cut = token.find("-")
            while cut > 0:
                heads.add(token[:cut])
                cut = token.find("-", cut + 1)
    return frozenset(heads)


def begun_by(supplied: Sequence[tuple[str, str]]) -> Callable[[PastedIdentifier], bool]:
    """Whether an excerpt, given as (retained text, doc_id), begins with an identifier: a line
    of its text begins with it, or, for a document number, the excerpt is from that document.
    A completion code also counts under the spelling the paste side canonicalised (`S0C4` for
    `0C4`, a bare `064` for `W064`); being lenient here only shortens the line. A mention
    elsewhere (a running header, a cross-reference) does not count. One pass over
    the text; each question after that is a set lookup."""
    heads = excerpt_heads(text for text, _ in supplied)
    doc_ids = {doc_id for _, doc_id in supplied}

    def begun(identifier: PastedIdentifier) -> bool:
        value = identifier.value.upper()
        if value in heads:
            return True
        if identifier.family == "system_code" and value.startswith("W"):
            return value[1:] in heads  # a wait-state entry is headed by its bare code
        return identifier.family == "doc_number" and bool(
            doc_ids & set(lookup_filter(identifier).doc_ids)
        )

    return begun


def _named(template: str, values: Sequence[str]) -> str:
    shown = ", ".join(values[:LINE_MAX_IDS])
    if len(values) > LINE_MAX_IDS:
        shown += IDENTIFIER_LOOKUP_LINE.more.format(count=len(values) - LINE_MAX_IDS)
    return template.format(ids=shown)


@dataclass(frozen=True)
class LookupOutcome:
    """A message's lookups: the identifiers whose lookup finished (paste order, at most the
    lookup bound), and counts. Failed, cancelled and unlaunched lookups are only counted."""

    identifiers: int
    looked_up: tuple[PastedIdentifier, ...]
    absent: int
    failed: int
    added: int

    @property
    def not_looked_up(self) -> int:
        return self.identifiers - len(self.looked_up)

    def line(self, supplied: Sequence[tuple[str, str]]) -> str | None:
        """The fixed line for the excerpts the prompt carries, as (retained text, doc_id) pairs,
        or None when it has nothing to say. True by construction: the first part names only
        looked-up identifiers no retained line begins with (a document number is left out when
        an excerpt is from that document); the second is a count. One pass over the evidence,
        then a set lookup per looked-up identifier."""
        begun = begun_by(supplied)
        unheaded = list(dict.fromkeys(i.value for i in self.looked_up if not begun(i)))
        parts = []
        if unheaded:
            parts.append(_named(IDENTIFIER_LOOKUP_LINE.unheaded, unheaded))
        if self.not_looked_up:
            parts.append(IDENTIFIER_LOOKUP_LINE.not_looked_up.format(count=self.not_looked_up))
        return " ".join(parts) if parts else None

    def span_attributes(self) -> dict[str, int]:
        return {
            "rag.identifier_lookup_identifiers": self.identifiers,
            "rag.identifier_lookup_searches": len(self.looked_up),
            "rag.identifier_lookup_absent": self.absent,
            "rag.identifier_lookup_failed": self.failed,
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
    those still running after `identifier_lookups_budget_s` are cancelled. A failed lookup
    never fails the turn: like a cancelled one it counts as not looked up, with no error text
    kept. Each found identifier's top hit is appended in paste order, unless the turn holds it
    already, while `packed_room` under `identifier_lookups_packed_excerpts` leaves room."""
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
            await asyncio.gather(*tasks, return_exceptions=True)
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
    looked_up: list[PastedIdentifier] = []
    absent = failed = 0
    for identifier, task in zip(todo, tasks, strict=True):
        if task.cancelled():
            continue
        if task.exception() is not None:
            failed += 1
            continue
        ranked = task.result()
        looked_up.append(identifier)
        if not ranked:
            absent += 1
            continue
        top = ranked[0]
        room = packed_room(settings.identifier_lookups_packed_excerpts, first, len(hits) - first)
        if top.chunk_id not in held and room > 0:
            hits.append(top)
            held.add(top.chunk_id)
    outcome = LookupOutcome(
        identifiers=len(identifiers),
        looked_up=tuple(looked_up),
        absent=absent,
        failed=failed,
        added=len(hits) - first,
    )
    if parent_span is not None:
        parent_span.set_attributes(outcome.span_attributes())
    return replace(found, hits=hits, identifier_lookups=outcome)
