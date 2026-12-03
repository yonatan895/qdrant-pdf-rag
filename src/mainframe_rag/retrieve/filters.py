"""Identifier-aware filters. Filters go in prefetch, never after ANN.

Extracted identifiers (doc numbers, message IDs, members) plus product/version
from agent context become must-clauses on both dense and bm25 prefetches
(docs/retrieval.md section 2).
"""

from __future__ import annotations

import re

from pydantic import BaseModel, Field
from qdrant_client import models

from mainframe_rag.regexes import DOCNO_RE, find_members, find_message_ids, find_system_codes

# Case-insensitive query-side twin of MEMBER_RE, kept out of regexes.py so
# ingest extraction (and extraction_rules_version) is untouched. Ingest must
# stay precise (payload pollution persists until re-ingest); the query side
# may over-match (a filter miss falls back to unfiltered). Matches are folded
# to payload-canonical case by _fold_member_case.
MEMBER_QUERY_RE = re.compile(r"\b([A-Za-z]{3,8}(?:[xX]{2}|\d{2}))\b")


class QueryIdentifiers(BaseModel):
    doc_ids: list[str] = Field(default_factory=list)
    message_ids: list[str] = Field(default_factory=list)
    members: list[str] = Field(default_factory=list)
    system_codes: list[str] = Field(default_factory=list)

    @property
    def has_identifiers(self) -> bool:
        return bool(
            self.doc_ids or self.message_ids or self.members or self.system_codes
        )


# Edition space of a form number. IBM doc ids carry a two-digit edition
# suffix (`SC23-6858-01`); a suffix-less or wildcard query means any edition,
# a partial tail (`-0`) one leading digit. Enumerating the family keeps the
# filter an exact keyword MatchAny without touching the shared DOCNO_RE
# (changing it would bump rules_version and force a re-ingest).
_WILDCARD_TAIL_RE = re.compile(r"^-[xX]{1,2}(?![\w-])")
_PARTIAL_TAIL_RE = re.compile(r"^-(\d)(?![\d-])")


def _doc_family(stem: str, prefix: str = "") -> list[str]:
    """The stem plus every edition id it resolves to. The stem stays in
    the list so an edition-less `doc_id` still matches."""
    width = 2 - len(prefix)
    return [stem] + [f"{stem}-{prefix}{n:0{width}d}" for n in range(10**width)]


def _find_doc_filter_ids(text: str) -> set[str]:
    """Doc ids usable as exact `doc_id` filters, edition-aware.

    `DOCNO_RE` yields either a full id (`SC23-6858-01` — kept exactly
    unless a further dash makes it a compound reference) or a stem
    (`SC23-6858`). A stem with a wildcard (`-xx`) or partial (`-0`) tail
    expands to that part of the edition space; a bare stem expands to the
    full family (it may be edition-less, or any edition of the form
    number). An over-long tail (`SA22-7592-05-03`) maps to no `doc_id` and
    stays dropped."""
    out: set[str] = set()
    for m in DOCNO_RE.finditer(text):
        token = m.group(1)
        end = m.end()
        if token.count("-") == 1:  # stem: no edition in the match
            if end < len(text) and text[end] == "-":
                tail = text[end:]
                if _WILDCARD_TAIL_RE.match(tail):
                    out.update(_doc_family(token))
                else:
                    partial = _PARTIAL_TAIL_RE.match(tail)
                    if partial:
                        out.update(_doc_family(token, partial.group(1)))
                continue
            out.update(_doc_family(token))
        elif not (end < len(text) and text[end] == "-"):
            out.add(token)
    return out


def _fold_member_case(token: str) -> str:
    """Map a query-typed member to payload-canonical case.

    Ingest's case-sensitive MEMBER_RE only yields UPPERCASE stems with a
    lowercase `xx` suffix (`IEASYSxx`) or digit endings (`EYUPLX01`), and a
    real-corpus scan found no case variance, so the query side folds instead
    of ingest normalizing: uppercase, then restore the lowercase `xx`."""
    up = token.upper()
    if up.endswith("XX"):
        up = up[:-2] + "xx"
    return up


def find_members_folded(query: str) -> list[str]:
    """Exact members plus MEMBER_QUERY_RE matches folded to payload case
    (`ieasysxx` -> `IEASYSxx`); folding only adds recall."""
    exact = set(find_members(query))
    folded = {_fold_member_case(m) for m in MEMBER_QUERY_RE.findall(query)}
    return sorted(exact | folded)


def parse_query(query: str) -> QueryIdentifiers:
    # Operators type lowercase, but message codes and doc numbers are
    # uppercase in the corpus, so also extract from an uppercased copy and
    # union. Upper-casing preserves word-char class and match spans, so it
    # only adds matches and the doc-id tail check sees the same `-` boundary.
    upper = query.upper()
    return QueryIdentifiers(
        doc_ids=sorted(_find_doc_filter_ids(query) | _find_doc_filter_ids(upper)),
        message_ids=sorted(set(find_message_ids(query)) | set(find_message_ids(upper))),
        members=find_members_folded(query),
        system_codes=find_system_codes(query),
    )


def query_kind(identifiers: QueryIdentifiers) -> str:
    return "identifier" if identifiers.has_identifiers else "nl"


def build_filter(
    identifiers: QueryIdentifiers,
    product: str | None = None,
    version: str | None = None,
) -> models.Filter | None:
    must: list[models.Condition] = []
    if product:
        must.append(models.FieldCondition(key="product", match=models.MatchValue(value=product)))
    if version:
        must.append(models.FieldCondition(key="version", match=models.MatchValue(value=version)))
    if identifiers.doc_ids:
        must.append(
            models.FieldCondition(key="doc_id", match=models.MatchAny(any=identifiers.doc_ids))
        )
    if identifiers.message_ids:
        must.append(
            models.FieldCondition(
                key="message_ids", match=models.MatchAny(any=identifiers.message_ids)
            )
        )
    if identifiers.members:
        must.append(
            models.FieldCondition(key="members", match=models.MatchAny(any=identifiers.members))
        )
    if identifiers.system_codes:
        must.append(
            models.FieldCondition(
                key="system_codes", match=models.MatchAny(any=identifiers.system_codes)
            )
        )
    return models.Filter(must=must) if must else None


def build_scope_filter(
    product: str | None = None,
    version: str | None = None,
) -> models.Filter | None:
    """Scope-only filter (product, version) without identifier clauses.

    Keeps the caller's scope when fallback relaxes identifier clauses;
    None when both are None.
    """
    return build_filter(QueryIdentifiers(), product=product, version=version)


def build_fallback_filter(
    identifiers: QueryIdentifiers,
    *,
    scope: models.Filter | None = None,
) -> models.Filter | None:
    """Relax missing anchors without admitting annotated wrong-code siblings.

    Unannotated context remains eligible, as do chunks carrying any requested
    code within a field. Doc/member predicates are dropped; caller scope and
    message/system-code compatibility stay in both prefetch legs.
    """
    if not (identifiers.message_ids or identifiers.system_codes):
        return scope
    must: list[models.Condition] = [scope] if scope else []
    for field, values in (
        ("message_ids", identifiers.message_ids),
        ("system_codes", identifiers.system_codes),
    ):
        if values:
            must.append(models.Filter(should=[
                models.IsEmptyCondition(is_empty=models.PayloadField(key=field)),
                models.FieldCondition(key=field, match=models.MatchAny(any=values)),
            ]))
    return models.Filter(must=must) if must else None
