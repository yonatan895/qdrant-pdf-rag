"""What the agent packed and retrieved for one answer, kept on the eval row.

Rows keep a text-free projection (ids, 1-based pages, ranges, scores, text sha256);
excerpt text only with `--keep-evidence-text`. Headings, titles, citation strings and hit
text are never copied. Absent or malformed fields are None,
never an empty list: the capture is observational and never changes a verdict."""

from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass
from functools import partial
from typing import Any

_EXCERPT_INTS = ("start_char", "end_char", "source_chars")
_EXCERPT_FLAGS = ("truncated_start", "truncated_end", "text_clipped", "duplicate_citation")


def _int(value: Any) -> bool:
    return type(value) is int and value >= 0


def _page(value: Any) -> bool:
    return value is None or (type(value) is int and value >= 1)


def _number(value: Any) -> bool:
    return value is None or (type(value) in (int, float) and math.isfinite(value))


@dataclass(frozen=True)
class RowCitations:
    """The row's citations as the judge read them."""

    lines: list[str]
    inferred: bool
    indices: list[int]

    def cites(self, item: dict[str, Any]) -> bool | None:
        """Whether the answer cited this excerpt; excerpts sharing a citation line are
        cited together. None when unknown: no citation line, or an inferred index
        the agent did not record because the line was already listed."""
        if self.inferred and item["index"] in self.indices:
            return True
        citation = item.get("citation")
        if not isinstance(citation, str):
            return None
        if citation not in self.lines:
            return False
        return None if self.inferred else True


def _excerpt_meta(item: Any, citations: RowCitations | None = None) -> dict[str, Any] | None:
    if not isinstance(item, dict):
        return None
    index, doc_id, label, text = (item.get(k) for k in ("index", "doc_id", "page_label", "text"))
    start, end = item.get("pdf_page_start"), item.get("pdf_page_end")
    if (
        type(index) is not int or not isinstance(doc_id, str) or not doc_id
        or not isinstance(label, str) or not isinstance(text, str)
        or not _page(start) or not _page(end)
        or not all(_int(item.get(k)) for k in _EXCERPT_INTS)
        or not all(type(item.get(k, False)) is bool for k in _EXCERPT_FLAGS)
    ):
        return None
    return {
        "index": index, "doc_id": doc_id, "page_label": label,
        "pdf_page_start": start, "pdf_page_end": end,
        **{k: item[k] for k in _EXCERPT_INTS},
        **{k: item.get(k, False) for k in _EXCERPT_FLAGS},
        "text_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "cited": None if citations is None else citations.cites(item),
    }


def _hit_meta(item: Any) -> dict[str, Any] | None:
    """One retrieval hit, its 0-based page span converted to 1-based."""
    if not isinstance(item, dict):
        return None
    chunk_id, doc_id, chunk_type, label = (
        item.get(k) for k in ("chunk_id", "doc_id", "chunk_type", "page_label"))
    start, end = item.get("page_start"), item.get("page_end")
    score, rerank = item.get("score"), item.get("rerank_score")
    if (
        not all(isinstance(v, str) for v in (chunk_id, doc_id, chunk_type, label))
        or not (start is None or _int(start)) or not (end is None or _int(end))
        or score is None or not _number(score) or not _number(rerank)
    ):
        return None
    return {
        "chunk_id": chunk_id, "doc_id": doc_id, "chunk_type": chunk_type, "page_label": label,
        "pdf_page_start": None if start is None else start + 1,
        "pdf_page_end": None if start is None else (start if end is None else end) + 1,
        "score": score, "rerank_score": rerank,
    }


def _all_or_none(items: Any, project: Any) -> list[dict[str, Any]] | None:
    if not isinstance(items, list):
        return None
    out = [project(item) for item in items]
    return None if any(o is None for o in out) else out


def evidence_capture(data: dict[str, Any], keep_text: bool = False,
                     citations: RowCitations | None = None) -> dict[str, Any]:
    """Row capture fields from one answer object (JSON body, SSE `final` or chat
    finish chunk); `supplied_evidence_text` only with `keep_text`. Without
    `citations` every excerpt's `cited` is None."""
    supplied = data.get("supplied_evidence")
    meta = _all_or_none(supplied, partial(_excerpt_meta, citations=citations))
    omitted = data.get("evidence_omitted")
    fields: dict[str, Any] = {
        "supplied_evidence_meta": meta,
        "evidence_omitted": omitted if _int(omitted) else None,
        "final_hits": _all_or_none(data.get("hits"), _hit_meta),
    }
    if keep_text:
        # `meta` is not None only when `supplied` is a list of valid entries.
        fields["supplied_evidence_text"] = (
            None if meta is None or not isinstance(supplied, list)
            else [{"index": item["index"], "text": item["text"]} for item in supplied])
    return fields
