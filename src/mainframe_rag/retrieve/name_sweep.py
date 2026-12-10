"""Where-used by exact name: every stored chunk that holds one name (docs/retrieval.md#name-sweep).

A sweep, not a search: no model, embedding, rerank or score. The full-text phrase index that
INGEST_TEXT_PHRASE_INDEX_ENABLED builds on the stored text (ingest/qdrant_io.py) picks the
candidate chunks through a scroll with a phrase filter; this module keeps a candidate only
when its stored text holds the name whole (`name_pattern`), and groups what it keeps by
document and member (or section). Nothing is extracted at ingest and no graph is built.

The caller confirms the index first and refuses without it: on a field with no text index
the server checks each point's payload in turn, and one scroll page of a rare name would
read the whole collection, so no page ceiling would bound it.

The index's word tokenizer keeps letters and digits of any script together, so a Hebrew prefix
written straight onto the name (`בPROD.PAY.MASTER`) makes one token with its first part: the
filter also asks for the name with each configured prefix in front (the same scroll, the
same ceilings). The check only narrows what the index returns; it cannot restore a chunk the
index left out.

What it cannot find, stated by `coverage_line` in fixed words: a name built from symbols
(`&HLQ..PAY.MASTER`), a name split across a continuation line, a name split by a chunk
boundary, and a name written against a letter or digit outside A-Z and 0-9 other than a
listed prefix before it (`PROD.PAY.MASTERים`). A match is a mention (a comment, a PARM
string, a manual's example), not proof of use; `NAME.&SFX` counts as a mention of NAME.
"""

from __future__ import annotations

import asyncio
import re
import string
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from qdrant_client import models

from mainframe_rag.ports import maybe_await
from mainframe_rag.retrieve.query import hit_from_payload
from mainframe_rag.zos_names import MVS_DSN_MAX, MVS_MEMBER, MVS_NAME_RE

if TYPE_CHECKING:
    from mainframe_rag.ports import AsyncQdrantReader, QdrantReader

# The payload field the phrase index is built on (ingest/qdrant_io.py TEXT_PHRASE_FIELD).
PHRASE_FIELD = "text"
# Points one scroll page asks for; the registered ceilings bound the pages and the points.
SCROLL_PAGE = 128
# What a sweep reads of each candidate: the text it checks and the fields a hit shows.
PAYLOAD_FIELDS = [
    "text", "doc_id", "title", "heading_path", "page_label", "page_start", "page_end",
    "chunk_type", "product", "version",
]

Cut = Literal["none", "chunks", "pages", "time"]

# The coverage line (client text: the maintainer approves its words). One template, filled by
# code; `searched` is one of SEARCHED.
COVERAGE_LINE = (
    "Name sweep for {name}: chunks holding it {chunks}, members or sections {groups}, "
    "documents {documents}; {searched}. Not found by this sweep: a name built from symbols, "
    "a name split across a continuation line, a name split by a chunk boundary, a name "
    "written against a letter or digit outside A to Z and 0 to 9 (a listed Hebrew prefix "
    "before it is found). A match is a mention, not proof of use."
)
SEARCHED: dict[Cut, str] = {
    "none": "every stored chunk in scope was searched",
    "chunks": "not all searched, the sweep stopped at its chunk limit",
    "pages": "not all searched, the sweep stopped at its page limit",
    "time": "not all searched, the sweep stopped at its time limit",
}

_ASCII_UPPER = str.maketrans(string.ascii_lowercase, string.ascii_uppercase)
_MEMBER_RE = re.compile(MVS_MEMBER)
# The index makes no token of a name without a letter or a digit (`$$$$`).
_TOKEN_CHAR = re.compile(r"[A-Z0-9]")


def sweep_name(raw: str) -> str | None:
    """The one exact name a sweep takes, ASCII letters upper-cased (no other character is
    folded), else None: a data set name of two or more qualifiers, at most 44 characters,
    with no member (ADR-0012 grammar, mainframe_rag/zos_names.py), or a member, procedure
    or program name of one to eight characters. Nothing is trimmed. A name with no letter or
    digit is refused: the index holds no token of it, so no sweep could find it."""
    name = raw.translate(_ASCII_UPPER)
    if not _TOKEN_CHAR.search(name):
        return None
    if "." in name:
        match = MVS_NAME_RE.fullmatch(name)
        if match is None or match.group(2) is not None or len(name) > MVS_DSN_MAX:
            return None
        return name
    return name if _MEMBER_RE.fullmatch(name) else None


def name_pattern(name: str) -> re.Pattern[str]:
    """Where an upper-cased text holds `name` whole. Neither form touches a name character
    or `&` (a symbol) on either side; only ASCII characters are name characters, so a
    Hebrew letter beside the name does not lengthen it. A data set name also has no dot before
    it, no name character and hyphen before it, and no hyphen or dot followed by a name
    character after it, so a longer name (`X.NAME`, `X-NAME`, `NAME.OLD`, `NAME-X`) and a
    symbol-built one (`&HLQ..NAME`, `NAME&SFX`) are not it, while `NAME(MEMBER)`,
    `NAME(+1)` and a Hebrew prefix with a hyphen (`ה-NAME`) are. A dot or a hyphen beside a
    member name ends it."""
    if "." in name:
        return re.compile(
            r"(?<![A-Z0-9#$@&.])(?<![A-Z0-9#$@]-)" + re.escape(name)
            + r"(?![A-Z0-9#$@&]|[-.][A-Z0-9#$@])"
        )
    return re.compile(r"(?<![A-Z0-9#$@&])" + re.escape(name) + r"(?![A-Z0-9#$@&])")


def mentions(pattern: re.Pattern[str], text: str) -> int:
    """How many times `text` holds the name whole, ASCII case folded."""
    return len(pattern.findall(text.translate(_ASCII_UPPER)))


def scope_filter(
    product: str | None = None, version: str | None = None, doc_id: str | None = None
) -> models.Filter | None:
    """Exact keyword scope on the indexed payload fields; None for no scope."""
    must: list[models.Condition] = [
        models.FieldCondition(key=key, match=models.MatchValue(value=value))
        for key, value in (("product", product), ("version", version), ("doc_id", doc_id))
        if value
    ]
    return models.Filter(must=must) if must else None


def sweep_filter(
    name: str, scope: models.Filter | None = None, prefixes: tuple[str, ...] = ()
) -> models.Filter:
    """The scroll filter, within the scope: the name as a phrase on the stored text, or the
    name with one of `prefixes` written straight before it (one token with its first part)."""
    phrases: list[models.Condition] = [
        models.FieldCondition(key=PHRASE_FIELD, match=models.MatchPhrase(phrase=prefix + name))
        for prefix in ("", *prefixes)
    ]
    held = phrases[0] if len(phrases) == 1 else models.Filter(should=phrases)
    return models.Filter(must=[held] if scope is None else [scope, held])


@dataclass(frozen=True, slots=True)
class SweepLimits:
    """The registered ceilings of one sweep: candidate chunks read, scroll pages, seconds."""

    max_chunks: int
    max_pages: int
    timeout_s: float


@dataclass(frozen=True, slots=True)
class SweepMatch:
    """One kept chunk, without its text: what a sweep holds and returns stays bounded by the
    served fields' own limits (retrieve/query.py hit_from_payload), whatever the chunk size."""

    chunk_id: str
    doc_id: str
    title: str
    heading: str
    page_label: str
    page_start: int | None
    page_end: int | None
    chunk_type: str
    mentions: int


@dataclass(frozen=True, slots=True)
class SweepGroup:
    """The matched chunks of one member (a converted library's bookmark), text document or
    section: one document id and one heading."""

    doc_id: str
    title: str
    heading: str
    matches: tuple[SweepMatch, ...]

    @property
    def mentions(self) -> int:
        return sum(m.mentions for m in self.matches)


@dataclass(frozen=True, slots=True)
class SweepResult:
    name: str
    groups: tuple[SweepGroup, ...]
    candidates: int  # chunks the phrase filter returned and the boundary check read
    pages: int
    cut: Cut
    seconds: float

    @property
    def chunks(self) -> int:
        return sum(len(g.matches) for g in self.groups)

    @property
    def documents(self) -> int:
        return len({g.doc_id for g in self.groups})

    @property
    def mentions(self) -> int:
        return sum(g.mentions for g in self.groups)


def coverage_line(result: SweepResult) -> str:
    """The code-written coverage line of one sweep."""
    return COVERAGE_LINE.format(
        name=result.name, chunks=result.chunks, groups=len(result.groups),
        documents=result.documents, searched=SEARCHED[result.cut],
    )


def _group(matches: list[SweepMatch]) -> tuple[SweepGroup, ...]:
    """Groups in (document id, heading) order; chunks in page then point-id order."""
    by_key: dict[tuple[str, str], list[SweepMatch]] = {}
    for match in matches:
        by_key.setdefault((match.doc_id, match.heading), []).append(match)
    groups = []
    for (doc_id, heading), found in sorted(by_key.items()):
        found.sort(key=lambda m: (m.page_start if m.page_start is not None else -1, m.chunk_id))
        groups.append(SweepGroup(doc_id, found[0].title, heading, tuple(found)))
    return tuple(groups)


async def sweep(
    client: AsyncQdrantReader | QdrantReader,
    collection: str,
    name: str,
    limits: SweepLimits,
    *,
    scope: models.Filter | None = None,
    prefixes: tuple[str, ...] = (),
    clock: Callable[[], float] = time.monotonic,
) -> SweepResult:
    """Every chunk of `collection` whose stored text holds `name` (a `sweep_name` result)
    whole, by scrolling with the phrase filter in the server's point order (stable for a
    generation). Stops at the first ceiling reached while more candidates remain: candidate
    chunks read (`chunks`), scroll pages (`pages`), or the time limit (`time`, also
    applied to the scroll in flight). `prefixes` ride in the same filter, so they add no
    scroll. Client errors propagate."""
    pattern = name_pattern(name)
    flt = sweep_filter(name, scope, prefixes)
    started = clock()
    deadline = started + limits.timeout_s
    offset: Any = None
    pages = candidates = 0
    cut: Cut = "none"
    kept: list[SweepMatch] = []
    while True:
        room = limits.max_chunks - candidates
        if room <= 0:
            cut = "chunks"
            break
        if pages >= limits.max_pages:
            cut = "pages"
            break
        remaining = deadline - clock()
        if remaining <= 0:
            cut = "time"
            break
        try:
            records, offset = await asyncio.wait_for(
                maybe_await(client.scroll(
                    collection, scroll_filter=flt, limit=min(SCROLL_PAGE, room),
                    with_payload=PAYLOAD_FIELDS, offset=offset,
                )),
                remaining,
            )
        except TimeoutError:
            cut = "time"
            break
        pages += 1
        candidates += len(records)
        for record in records:
            payload = record.payload or {}
            found = mentions(pattern, str(payload.get("text") or ""))
            if found:
                hit = hit_from_payload(str(record.id), payload, 0.0)
                kept.append(SweepMatch(
                    hit.chunk_id, hit.doc_id, hit.title, hit.heading, hit.page_label,
                    hit.page_start, hit.page_end, hit.chunk_type, found,
                ))
        if offset is None:
            break
    return SweepResult(name, _group(kept), candidates, pages, cut, round(clock() - started, 3))
