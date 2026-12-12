"""Citation shape enforcement: keep only well-formed citations from the hit set.

Shape: `<doc id> <title>, <heading path>, p. <page>`. The doc id is an IBM doc
number or a filename stem, so shape checks also take the supplied doc ids.
"""

from __future__ import annotations

import re
from collections.abc import Set as AbstractSet

# docno, title, heading path, page (printed label or `PDF n[–m]`)
CITATION_LINE_RE = re.compile(
    r"^\s*(?P<doc_id>[A-Z]{2,4}\d{2}-\d{4}(?:-\d{2})?)\s+(?P<title>.+?),\s+"
    r"(?P<heading>.+?),\s+p\.\s+(?P<page>.+?)\s*$"
)

# ReDoS guard: horizontal whitespace only and no adjacent whitespace stars, so
# the scan stays linear on newline or space floods.
CITATIONS_HEADER_RE = re.compile(
    r"^[^\S\r\n]*(?:#{1,6}[^\S\r\n]*)?[*_`]*Citations?[*_`]*:[*_`]*[^\S\r\n]*$",
    re.IGNORECASE | re.MULTILINE,
)
_CITATION_ALIAS_HEADER_RE = re.compile(
    r"^\s*(?:#{1,6}\s*)?[*_`]*(?:Sources?|References?)[*_`]*:[*_`]*\s*$",
    re.IGNORECASE,
)

# A discrete marker prefix, not a char-set lstrip, so "- **cite**" leaves whole pairs.
_MARKER_RE = re.compile(r"^(?:[-*•]\s+|\d+[.)]\s+|\[\d+\]:?\s*)+")

_WRAP_CHARS = "`\"'*_"
_WRAP_PAIRS = {"\u201c": "\u201d", "\u2018": "\u2019"}

# Docno-led heading-path fragments the model copies from excerpts: not
# citations (no page tail) but read as one, so they are rejected too.
_DOCNO_LED_RE = re.compile(r"^[A-Z]{2,4}\d{2}-\d{4}(?:-\d{2})?\s+\S")

# An unsupplied filename-stem identity followed by the citation tail.
_GENERIC_STEM_LED_RE = re.compile(r"^[A-Za-z0-9]+(?:[-_.][A-Za-z0-9]+)+\s+")

_CITATION_TAIL_RE = re.compile(r"^\S.*?,\s+.+?,\s+p\.\s+.+?\s*$")

# The inside of a closing inline reference: a bare doc id and a page, no comma or bracket.
_INLINE_REFERENCE_RE = re.compile(r"([^,()]+),\s+p\.\s+[^,()]+")
_PAGE_TAIL_RE = re.compile(r",\s+p\.\s")


def _known_doc_led(candidate: str, doc_ids: AbstractSet[str]) -> str | None:
    """Remainder after a supplied doc id that leads `candidate`, else None."""
    for doc_id in doc_ids:
        if doc_id and candidate.startswith(doc_id + " "):
            return candidate[len(doc_id) + 1 :]
    return None


def is_citation_shaped(candidate: str, doc_ids: AbstractSet[str] = frozenset()) -> bool:
    """Citation shape led by an IBM doc number, a supplied doc id or any filename stem."""
    if CITATION_LINE_RE.match(candidate):
        return True
    rest = _known_doc_led(candidate, doc_ids)
    if rest is not None and _CITATION_TAIL_RE.match(rest):
        return True
    led = _GENERIC_STEM_LED_RE.match(candidate)
    return led is not None and bool(_CITATION_TAIL_RE.match(candidate[led.end() :]))


def _is_docno_led_fragment(candidate: str, doc_ids: AbstractSet[str]) -> bool:
    led = bool(_DOCNO_LED_RE.match(candidate)) or _known_doc_led(candidate, doc_ids) is not None
    return led and " > " in candidate and candidate[-1:] not in (".", "!", "?")


def normalize_citation_line(line: str) -> str:
    """Peel markers, quotes, markup, links and brackets to the bare citation candidate.

    Shared by both citation paths so a wrapped cite cannot pass one and leak via the other."""
    candidate = line.strip()
    # Fixed point (a fixed depth lets deep wrapping escape); each pass shrinks the line.
    for _ in range(len(candidate) + 1):
        before = candidate
        candidate = _MARKER_RE.sub("", candidate)
        if candidate.startswith(">"):
            candidate = candidate.lstrip(">").strip()
        if len(candidate) >= 2 and candidate[0] == candidate[-1] and candidate[0] in _WRAP_CHARS:
            candidate = candidate[1:-1].strip()
        if len(candidate) >= 2 and _WRAP_PAIRS.get(candidate[0]) == candidate[-1]:
            candidate = candidate[1:-1].strip()
        if candidate.startswith("[") and candidate.endswith(")"):
            idx = candidate.find("](")
            if idx != -1:
                candidate = candidate[1:idx]
        if candidate.startswith("<") and candidate.endswith(">"):
            candidate = candidate[1:-1].strip()
        if candidate.startswith("(") and candidate.endswith(")"):
            candidate = candidate[1:-1].strip()
        if candidate == before:
            break
    return candidate


_normalize_citation_line = normalize_citation_line


def extract_body_and_citations(
    text: str,
    doc_ids: AbstractSet[str] = frozenset(),
    allowed: AbstractSet[str] = frozenset(),
) -> tuple[str, list[str]]:
    """Separate prose from citations after Citations:, Sources: or References:.

    Citations: also takes bulleted lines; alias headers only citation-shaped ones.
    """
    body_lines: list[str] = []
    raw_citation_lines: list[str] = []
    in_citations = False
    allow_bullets = False
    pending_header: str | None = None
    block_has_cites = False

    for line in text.splitlines():
        canonical = bool(CITATIONS_HEADER_RE.match(line))
        if canonical or _CITATION_ALIAS_HEADER_RE.match(line):
            in_citations = True
            allow_bullets = canonical
            pending_header = None if canonical else line
            block_has_cites = False
            continue
        if in_citations:
            raw = line.strip()
            if not raw:
                if block_has_cites:
                    in_citations = False
                continue
            is_bullet = bool(_MARKER_RE.match(raw))
            stripped = _normalize_citation_line(raw)
            is_cite = stripped in allowed or is_citation_shaped(stripped, doc_ids)

            if is_cite or (allow_bullets and is_bullet):
                raw_citation_lines.append(stripped)
                pending_header = None
                block_has_cites = True
                continue
            in_citations = False
            if pending_header is not None:
                body_lines.append(pending_header)
                pending_header = None
            body_lines.append(line)
            continue
        body_lines.append(line)

    return "\n".join(body_lines), raw_citation_lines


def extract_citation_lines(
    text: str, doc_ids: AbstractSet[str] = frozenset(), allowed: AbstractSet[str] = frozenset()
) -> list[str]:
    """Citation-shaped lines from the model output (after the Citations: header)."""
    _, lines = extract_body_and_citations(text, doc_ids, allowed)
    return lines


def extract_trailing_citations(
    text: str, allowed: AbstractSet[str], doc_ids: AbstractSet[str] = frozenset()
) -> tuple[str, list[str]]:
    """Separate a standalone bibliography tail, unmapped attempts included, in order.

    The caller validates each; an ordinary prose line ends the scan.
    """
    lines = text.splitlines()
    attempts: list[str] = []
    while lines:
        if not lines[-1].strip():
            lines.pop()
            continue
        candidate = normalize_citation_line(lines[-1])
        if candidate not in allowed and not is_citation_shaped(candidate, doc_ids):
            break
        attempts.append(candidate)
        lines.pop()
    return "\n".join(lines), list(reversed(attempts))


def valid_citations(
    text: str, allowed: AbstractSet[str], doc_ids: AbstractSet[str] = frozenset()
) -> list[str]:
    """Keep only well-formed citations that map to retrieved chunks."""
    result: list[str] = []
    for line in extract_citation_lines(text, doc_ids, allowed):
        if line in allowed and line not in result:
            result.append(line)
    return result


def is_inline_reference_prose(candidate: str, doc_ids: AbstractSet[str]) -> bool:
    """Prose led by a hyphenated word that reads as a stem citation only because it ends in an
    inline reference to a supplied document: `... before the next run (SA22-0000-00, p. 4).`

    Linear in the line: one look at the final parenthetical, no pattern that rescans."""
    if len(candidate) < 2 or candidate[-1] not in ".!?" or candidate[-2] != ")":
        return False
    if (
        _DOCNO_LED_RE.match(candidate)
        or _known_doc_led(candidate, doc_ids) is not None
        or not _GENERIC_STEM_LED_RE.match(candidate)
    ):
        return False
    close = len(candidate) - 2
    opened = candidate.rfind("(", 0, close)
    if opened < 0 or _PAGE_TAIL_RE.search(candidate, 0, opened):
        return False
    inner = _INLINE_REFERENCE_RE.fullmatch(candidate, opened + 1, close)
    return inner is not None and inner.group(1).strip() in doc_ids


def lines_before_citation_header(text: str) -> int:
    """How many lines precede the first Citations:/Sources:/References: header (all, if none)."""
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if CITATIONS_HEADER_RE.match(line) or _CITATION_ALIAS_HEADER_RE.match(line):
            return index
    return len(lines)


def sweep_body_citations(
    text: str,
    allowed: AbstractSet[str],
    doc_ids: AbstractSet[str] = frozenset(),
    prose_lines: int = 0,
) -> tuple[list[str], list[str], set[int]]:
    """(kept lines, rejected, indices of kept inline-reference prose lines).

    Standalone citation lines not in the hit set and fragments are rejected; within the first
    `prose_lines` lines, inline-reference prose naming a supplied doc id is kept instead."""
    kept: list[str] = []
    rejected: list[str] = []
    prose_kept: set[int] = set()
    for index, line in enumerate(text.splitlines()):
        candidate = _normalize_citation_line(line)
        if candidate in allowed:
            kept.append(line)
            continue
        if is_citation_shaped(candidate, doc_ids):
            if index < prose_lines and is_inline_reference_prose(candidate, doc_ids):
                prose_kept.add(len(kept))
                kept.append(line)
                continue
            rejected.append(candidate)
            continue
        if _is_docno_led_fragment(candidate, doc_ids):
            rejected.append(candidate)
            continue
        kept.append(line)
    return kept, rejected, prose_kept


def split_unauthorized_citations(
    text: str, allowed: AbstractSet[str], doc_ids: AbstractSet[str] = frozenset()
) -> tuple[str, list[str]]:
    """(kept_text, rejected): standalone citation lines not in the hit set, and fragments.

    Mid-sentence mentions are left alone: stripping inside prose would corrupt the answer."""
    kept, rejected, _ = sweep_body_citations(text, allowed, doc_ids)
    return "\n".join(kept), rejected


def strip_unauthorized_citations(
    text: str, allowed: AbstractSet[str], doc_ids: AbstractSet[str] = frozenset()
) -> str:
    """Remove standalone citation-shaped lines not in the retrieved hit set."""
    return split_unauthorized_citations(text, allowed, doc_ids)[0]


__all__ = [
    "CITATION_LINE_RE",
    "extract_body_and_citations",
    "extract_citation_lines",
    "extract_trailing_citations",
    "is_citation_shaped",
    "is_inline_reference_prose",
    "lines_before_citation_header",
    "normalize_citation_line",
    "split_unauthorized_citations",
    "strip_unauthorized_citations",
    "sweep_body_citations",
    "valid_citations",
]