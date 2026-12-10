# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""The currency line (docs/agent.md#the-currency-line): with ANSWER_CURRENCY_LINE_ENABLED, a chat
answer that cites a document whose stored chunks carry the unified form's header ends with one
line per such document, written by code from the cited chunk's own stored header (version,
owner, status). No model writes it, no extra read is made and no review date exists, so no line
says how old a document is. A PDF, or a text document without a recognised header block, gets no
line.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Sequence

from mainframe_rag.retrieve.query import SearchHit

# The line's text: the maintainer's to approve. {doc_id} is the citation's document id; each value
# is the stored header value, shown as stored (see _shown).
CURRENCY_LINE = "Document {doc_id}: version {version}, owner {owner}, status {status}."
NOT_STATED = "not stated"
CURRENCY_VALUE_MAX_CHARS = 120
_ELLIPSIS = chr(0x2026)
# Bidi embeddings, overrides and isolates: they could reorder the rest of the line on screen.
_BIDI_CONTROLS = frozenset(chr(c) for c in (*range(0x202A, 0x202F), *range(0x2066, 0x206A)))
# Every ASCII mark that can start Markdown inline syntax (a link, an image, emphasis, a code span,
# a table cell, a heading, strikethrough, inline HTML, an entity) or a bare autolink (a scheme's
# colon, an e-mail's at sign): each is written after a backslash, which Markdown shows as the mark.
_MARKDOWN_MARKS = re.compile(r"([\\`*_\[\]()!|#~<>&:@])")
_WWW_DOT = re.compile(r"(?i)(?<![0-9a-z])(www)\.")


def _shown(value: str | None) -> str:
    """A stored value as data: shown as stored, on one line, at most CURRENCY_VALUE_MAX_CHARS
    characters (an ellipsis marks the cut), and never read as Markdown. Control characters and bidi
    controls are dropped and every run of whitespace (a line break included) is one blank; nothing
    else is removed or rewritten. Empty reads "not stated"."""
    text = " ".join((value or "").split())  # a line break or a tab is a blank
    text = " ".join("".join(ch for ch in text if unicodedata.category(ch) != "Cc" and ch not in _BIDI_CONTROLS).split())
    if not text:
        return NOT_STATED
    if len(text) > CURRENCY_VALUE_MAX_CHARS:
        text = text[: CURRENCY_VALUE_MAX_CHARS - 1].rstrip() + _ELLIPSIS
    return _WWW_DOT.sub(r"\1\\.", _MARKDOWN_MARKS.sub(r"\\\1", text))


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
            version=_shown(header.get("header_version")),
            owner=_shown(header.get("header_owner")),
            status=_shown(header.get("header_status")),
        ))
    return lines


def currency_text(lines: Sequence[str]) -> str:
    """The lines as answer text: each its own paragraph, after the answer and before the
    citations block (so the Open WebUI Pipe still recognises that block as the agent's list)."""
    return "".join(f"\n\n{line}" for line in lines)
