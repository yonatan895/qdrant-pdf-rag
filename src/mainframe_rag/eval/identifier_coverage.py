"""Identifier coverage of a pasted message: a text-free count (docs/eval.md).

For one message and the excerpts supplied to the model: how many distinct identifiers the
message holds (the derived retrieval query's patterns, paste order, dump lines skipped), how
many of them an excerpt is an entry for (`identifier_lookups.evidence_carries`: a line of
its stored text begins with the identifier, or it is from the named document), and how many
the collection holds no entry for. Only
the three counts leave this module; never an identifier, the message or excerpt text.
"""

from __future__ import annotations

import asyncio
from collections.abc import Collection, Sequence
from dataclasses import asdict, dataclass

from mainframe_rag.agent.core_ports import IdentifierLookup
from mainframe_rag.agent.identifier_lookups import evidence_carries, lookup_filter
from mainframe_rag.agent.user_message import PastedIdentifier, pasted_identifiers
from mainframe_rag.config import Settings
from mainframe_rag.retrieve.query import SearchHit


@dataclass(frozen=True)
class IdentifierCoverage:
    identifiers: int
    in_evidence: int
    absent_from_collection: int

    def as_dict(self) -> dict[str, int]:
        return asdict(self)


def identifier_coverage(
    message: str, evidence: Sequence[SearchHit], absent: Collection[PastedIdentifier],
) -> IdentifierCoverage:
    """The counts for `message` given the supplied excerpts and the identifiers the
    collection holds no entry for (`absent_from_collection`)."""
    identifiers = pasted_identifiers(message)
    carries = evidence_carries(evidence)
    return IdentifierCoverage(
        identifiers=len(identifiers),
        in_evidence=sum(1 for identifier in identifiers if carries(identifier)),
        absent_from_collection=sum(1 for identifier in identifiers if identifier in absent),
    )


async def absent_from_collection(
    message: str,
    lookup: IdentifierLookup,
    *,
    settings: Settings,
    product: str | None = None,
    version: str | None = None,
) -> frozenset[PastedIdentifier]:
    """The message's identifiers an exact lookup finds no entry for, one lookup each."""
    identifiers = pasted_identifiers(message)
    found = await asyncio.gather(*(
        lookup(lookup_filter(identifier), identifier.value,
               product=product, version=version, settings=settings)
        for identifier in identifiers
    ))
    return frozenset(i for i, hits in zip(identifiers, found, strict=True) if not hits)
