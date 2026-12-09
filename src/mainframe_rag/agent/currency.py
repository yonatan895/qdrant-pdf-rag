# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""The currency line (docs/agent.md#the-currency-line): with ANSWER_CURRENCY_LINE_ENABLED, a chat
answer that cites a document whose stored chunks carry the unified form's header ends with one
line per such document, written by code from the cited chunk's own stored header (version,
owner, status). No model writes it, no extra read is made and no review date exists, so no line
says how old a document is. A PDF, or a text document without a recognised header block, gets no
line.
"""

from __future__ import annotations

from collections.abc import Sequence

from mainframe_rag.retrieve.query import SearchHit, _cite_part, clean_cite_field

# The line's text: the maintainer's to approve. {doc_id} is the citation's document id; each value
# is the stored header value shown as a citation shows a title (one line, bounded, no page mark).
CURRENCY_LINE = "Document {doc_id}: version {version}, owner {owner}, status {status}."
NOT_STATED = "not stated"
CURRENCY_VALUE_MAX_CHARS = 120


def _shown(value: str | None, doc_id: str) -> str:
    text = _cite_part(clean_cite_field(value or "", CURRENCY_VALUE_MAX_CHARS), doc_id)
    # Answer text is rendered as Markdown with inline HTML: a stored angle bracket is shown, never
    # parsed (the Open WebUI Pipe escapes its own blocks the same way).
    for raw, escaped in (("&", "&amp;"), ("<", "&lt;"), (">", "&gt;")):
        text = text.replace(raw, escaped)
    return text or NOT_STATED


def currency_lines(citations: Sequence[str], hits: Sequence[SearchHit]) -> list[str]:
    """One line per cited document whose hits carry a stored header, in citation order."""
    docs = list(dict.fromkeys(hit.doc_id for citation in citations for hit in hits if hit.cite == citation))
    lines: list[str] = []
    for doc_id in docs:
        header = next((h for hit in hits if hit.doc_id == doc_id and (h := hit.stored_header())), None)
        if header is None:
            continue
        lines.append(CURRENCY_LINE.format(
            doc_id=doc_id,
            version=_shown(header.get("header_version"), doc_id),
            owner=_shown(header.get("header_owner"), doc_id),
            status=_shown(header.get("header_status"), doc_id),
        ))
    return lines


def currency_text(lines: Sequence[str]) -> str:
    """The lines as answer text: each its own paragraph, after the answer and before the
    citations block (so the Open WebUI Pipe still recognises that block as the agent's list)."""
    return "".join(f"\n\n{line}" for line in lines)
