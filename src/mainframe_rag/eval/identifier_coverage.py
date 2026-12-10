"""Identifier coverage of a pasted message: a text-free count (docs/eval.md).

For one message and the excerpts supplied to the model: how many distinct identifiers the
message holds (the derived retrieval query's patterns, paste order, dump lines skipped), how
many of them an excerpt begins with (`identifier_lookups.begun_by`: a line of the excerpt
begins with the identifier, or it is from the named document), and how many an exact lookup
finds nothing for as written. The last is an upper bound on what the collection lacks: an
entry stored under its family form (`IEASYSxx` for `IEASYS00`, `DFS058` for `DFS058I`)
counts there too. Only the three counts leave this module; never an identifier, the message
or excerpt text.
"""

from __future__ import annotations

import asyncio
from collections.abc import Collection, Sequence
from dataclasses import asdict, dataclass

from mainframe_rag.agent.core_ports import IdentifierLookup
from mainframe_rag.agent.identifier_lookups import begun_by, lookup_filter
from mainframe_rag.agent.user_message import PastedIdentifier, pasted_identifiers
from mainframe_rag.config import Settings
from mainframe_rag.retrieve.query import SearchHit


@dataclass(frozen=True)
class IdentifierCoverage:
    identifiers: int
    in_evidence: int
    not_found_as_written: int

    def as_dict(self) -> dict[str, int]:
        return asdict(self)


def identifier_coverage(
    message: str, evidence: Sequence[SearchHit], not_found: Collection[PastedIdentifier],
) -> IdentifierCoverage:
    """The counts for `message` given the supplied excerpts and the identifiers an exact
    lookup finds nothing for as written (`not_found_as_written`)."""
    identifiers = pasted_identifiers(message)
    begun = begun_by([(hit.text, hit.doc_id) for hit in evidence])
    return IdentifierCoverage(
        identifiers=len(identifiers),
        in_evidence=sum(1 for identifier in identifiers if begun(identifier)),
        not_found_as_written=sum(1 for identifier in identifiers if identifier in not_found),
    )


async def not_found_as_written(
    message: str,
    lookup: IdentifierLookup,
    *,
    settings: Settings,
    product: str | None = None,
    version: str | None = None,
) -> frozenset[PastedIdentifier]:
    """The message's identifiers an exact lookup finds nothing for as written, one each."""
    identifiers = pasted_identifiers(message)
    found = await asyncio.gather(*(
        lookup(lookup_filter(identifier), identifier.value,
               product=product, version=version, settings=settings)
        for identifier in identifiers
    ))
    return frozenset(i for i, hits in zip(identifiers, found, strict=True) if not hits)
