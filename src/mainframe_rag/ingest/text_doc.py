"""Text documents: a UTF-8 Markdown or plain-text file read into the parsed document and
the page texts the chunker takes. No PDF is rendered and none is extracted.

This is an extraction-rules module (`rules_version._RULE_MODULES`): what a text document
stores is decided here, and only here. Bounds and name refusals are not rules and live in
`run_ingest`.

What is stored is the file's text in the order it was written. The reader changes five
things and nothing else:

- characters the PDF path also removes at extraction (`ibm_pdf.sanitize_page_text`:
  terminal escape sequences, C0 controls and DEL, the bidirectional embedding, override
  and isolate controls, zero-width characters and every U+FEFF, wherever it stands;
  U+FB00-FB06 ligatures are spelled out). The directional marks U+200E, U+200F and
  U+061C stay;
- every line end (CR LF, CR, NEL, LS, PS) is one LF;
- in Markdown, an ATX heading line of level 1 to 3 is stored as its words without the
  `#` marks, because those words are also the title or an element of the heading path;
- in Markdown, outside a fenced code block and front matter, one backslash that escapes a
  mark the line would otherwise be read by is removed (`markdown_lines`), so a line the
  unified Markdown form escaped is stored as its author wrote it;
- a page is a run of lines: a Markdown file starts a new page at each heading of level 1
  to 3 unless the page so far holds nothing but headings; a plain-text file is one page.

The chunker then treats the pages as it treats a PDF's, so a stored excerpt differs from
the page text in blanks only: a paragraph loses its leading and trailing blanks (the first
line of a column listing loses its indent), a run of blank lines is one, code lines are
grouped by statement, and a paragraph longer than a chunk is cut by length. No visible
character is added, dropped or moved. Chrome stripping is not applied: a text file has no
running header, footer or folio, and that rule would delete a label repeated under several
headings and a bare number at the edge of a page.

Header block (`header_fields`): a Markdown file that opens with the unified form's title
line and its three field lines stores the eight values of those lines as payload fields on
every chunk, with each English line it holds, read from the same sanitised lines as every
other structure rule. The lines
stay stored as text, and no other file has the fields.

Identity: the document id is the file stem, always. Product and version come from the
corpus layout or the run's labels, never from the text, and never from the header block.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path

from mainframe_rag.ingest.ibm_pdf import (
    ParsedDoc,
    _bounded_title,
    _metadata_line,
    sanitize_page_text,
)
from mainframe_rag.ingest.walk import MARKDOWN_SUFFIX, detect_vendor, infer_from_path

# Headings of these levels enter the title or the heading path, as Word's Heading 1-3 do
# through a PDF outline. Deeper headings are text.
BOOKMARK_MAX_LEVEL = 3

# An ATX heading (CommonMark): at most three spaces, one to six `#`, then blank and the
# text, or the line end; an optional closing run of `#` after a blank is not text.
_HEADING_RE = re.compile(r" {0,3}(#{1,6})(?:[ \t]+(.*?))?(?:[ \t]+#+)?[ \t]*")
# A code fence opens with three or more backticks or tildes; it closes on a line holding
# only a run of the same character at least as long. No heading is read inside one.
_FENCE_RE = re.compile(r" {0,3}(`{3,}|~{3,})")
# The escapes of the unified Markdown form, the exact inverse of its writer: at most three
# spaces, then one backslash before a number sign, three backticks, three tildes, a
# greater-than sign, a vertical bar or another backslash. That one backslash goes; the
# spaces and the rest of the line stay. A backslash before anything else is text.
_LINE_ESCAPE_RE = re.compile(r"( {0,3})\\(?=[#>|\\]|```|~~~)")
# A table row starts with a vertical bar that is not escaped. In a row, a vertical bar that is
# part of a cell's text is written with one backslash before it; the backslash goes.
_TABLE_ROW_RE = re.compile(r" {0,3}\|")
# A heading whose words end in a blank, then backslashes and number signs, has one backslash
# more than the author's words, so the final run of number signs is not read as the closing
# marks; that one backslash goes.
_HEADING_END_ESCAPE_RE = re.compile(r"(?<=[ \t])\\(\\*#+)$")
# Front matter: the first line is three hyphens and a later line, three hyphens or three
# dots, closes it. Its lines are stored as written and none is a heading or an escape.
_FRONT_MATTER_OPEN = ("---",)
_FRONT_MATTER_CLOSE = ("---", "...")
# The unified form's header block, restated from the Word migration tool's documented form
# (never imported): after the title line, these three lines in this order, each label
# followed by a colon and a blank, the label-value pairs of a line joined by exactly three
# blanks. A label paired with None is required and not stored (the doc id is the file stem).
HEADER_LINES: tuple[tuple[tuple[str, str | None], ...], ...] = (
    (("Document", None), ("Kind", "header_kind"), ("Area", "header_area")),
    (("Audience", "header_audience"), ("Owner", "header_owner"), ("Status", "header_status")),
    (("Reviewed", "header_reviewed"), ("Review by", "header_review_by"), ("Source", "header_source")),
)
HEADER_VALUE_MAX_CHARS = 512
# The English lines the block may hold, each stored alone when the eight fields are: the key
# and the bound of its value. One over its bound or without a value stores no key of its own.
HEADER_ENGLISH: tuple[tuple[str, str, int], ...] = (
    ("English title: ", "header_english_title", HEADER_VALUE_MAX_CHARS),
    ("English summary: ", "header_english_summary", 2048),
)
_HEADER_SEPARATOR = "   "
_HEADER_PATTERNS = tuple(
    re.compile(_HEADER_SEPARATOR.join(
        f"{re.escape(label)}: (.+?)" if n < len(labels) - 1 else f"{re.escape(label)}: (.+)"
        for n, (label, _) in enumerate(labels)
    ))
    for labels in HEADER_LINES
)
# The lines the block may hold after its field lines, up to the first blank line: the two
# English lines once each and in this order, then carried property, header and footer lines.
_HEADER_TAIL_RE = re.compile(
    r"(?:English title: [^\n]*\n)?(?:English summary: [^\n]*\n)?"
    r"(?:(?:Property \S|Header: |Footer: )[^\n]*\n)*"
)


class TextDocumentNotUtf8(ValueError):
    """The file's bytes are not UTF-8. Fixed message and stable code; no byte, offset or
    text of the document appears in it."""

    code = "text_not_utf8"

    def __init__(self) -> None:
        super().__init__(f"{self.code}: text document is not valid UTF-8; document refused")


@dataclass(frozen=True, slots=True)
class TextDocument:
    parsed: ParsedDoc
    page_texts: tuple[str, ...]


def _heading(line: str) -> tuple[int, str] | None:
    """(level, words) for an ATX heading of level 1-3 that has words, else None."""
    match = _HEADING_RE.fullmatch(line)
    if match is None:
        return None
    level, words = len(match.group(1)), match.group(2) or ""
    # A heading without a letter or digit names nothing (the chunker skips an empty title).
    if level > BOOKMARK_MAX_LEVEL or not any(ch.isalnum() for ch in _metadata_line(words)):
        return None
    return level, _HEADING_END_ESCAPE_RE.sub(r"\1", words)


def _unescaped(line: str) -> str:
    """A Markdown line outside a fence, front matter and headings, as stored."""
    if _TABLE_ROW_RE.match(line):
        return line.replace("\\|", "|")
    escape = _LINE_ESCAPE_RE.match(line)
    return line if escape is None else escape.group(1) + line[escape.end():]


def header_fields(lines: list[str]) -> tuple[tuple[str, str], ...]:
    """The header block's (payload key, value) pairs, or () when the file does not open with it.

    `lines` are the file's lines after sanitising. The first is a level-1 heading and the next
    three fullmatch `HEADER_LINES` in order. Each value is trimmed of blanks and must be
    non-empty and at most `HEADER_VALUE_MAX_CHARS`; a value other than Source (the rest of its
    line) must not hold the separator. The lines after them up to the first blank line or the
    end of the file are `_HEADER_TAIL_RE`'s. Anything else gives (): the eight fields or
    none, and never a refusal. Then each `HEADER_ENGLISH` line held, trimmed, non-empty and
    within its bound, adds its own field. No value is parsed: dates, kinds and statuses are
    stored as written."""
    if len(lines) <= len(HEADER_LINES):
        return ()
    title = _heading(lines[0])
    if title is None or title[0] != 1:
        return ()
    fields: list[tuple[str, str]] = []
    for line, pattern, labels in zip(lines[1:], _HEADER_PATTERNS, HEADER_LINES, strict=False):
        match = pattern.fullmatch(line)
        if match is None:
            return ()
        for (label, key), raw in zip(labels, match.groups(), strict=True):
            value = raw.strip(" \t")
            if not value or len(value) > HEADER_VALUE_MAX_CHARS or (
                label != "Source" and _HEADER_SEPARATOR in value
            ):
                return ()
            if key is not None:
                fields.append((key, value))
    tail: list[str] = []
    for line in lines[1 + len(HEADER_LINES):]:
        if not line.strip(" \t"):
            break
        tail.append(line + "\n")
    if _HEADER_TAIL_RE.fullmatch("".join(tail)) is None:
        return ()
    for line in tail:
        for prefix, key, bound in HEADER_ENGLISH:
            if line.startswith(prefix):
                value = line[len(prefix):].rstrip("\n").strip(" \t")
                if value and len(value) <= bound:
                    fields.append((key, value))
    return tuple(fields)


def _front_matter_end(lines: list[str]) -> int:
    """The number of leading lines that are front matter: 0 unless the first line opens it
    and a later line closes it."""
    if not lines or lines[0].rstrip(" \t") not in _FRONT_MATTER_OPEN:
        return 0
    for number, line in enumerate(lines[1:], 2):
        if line.rstrip(" \t") in _FRONT_MATTER_CLOSE:
            return number
    return 0


def markdown_lines(lines: list[str]) -> list[tuple[str, tuple[int, str] | None]]:
    """Each line of a Markdown file as it is stored, with (level, words) when it is a
    heading of level 1 to 3. Front matter and fenced lines are stored as written; a heading
    is stored as its words; any other line loses the one escape backslash `_unescaped`
    names. The reader and `tools/text_check` both take a line's stored form from here."""
    front = _front_matter_end(lines)
    out: list[tuple[str, tuple[int, str] | None]] = [(line, None) for line in lines[:front]]
    fence: str | None = None
    for line in lines[front:]:
        if fence is not None:
            out.append((line, None))
            stripped = line.strip()
            if stripped.startswith(fence) and not stripped.strip(fence[0]):
                fence = None
            continue
        opened = _FENCE_RE.match(line)
        # A backtick fence's opening line holds no other backtick (that is inline code).
        if opened is not None and not (opened.group(1)[0] == "`" and "`" in line[opened.end():]):
            fence = opened.group(1)
            out.append((line, None))
            continue
        heading = _heading(line)
        out.append((heading[1], heading) if heading is not None else (_unescaped(line), None))
    return out


def _markdown_pages(lines: list[str]) -> tuple[str | None, list[list[str]], list[tuple[int, str, int]]]:
    """Title, pages and outline of a Markdown file.

    The first level-1 heading is the title when no other heading precedes it; it is not an
    outline entry. Front matter is never a heading, so a comment line in it is never the
    title; no front-matter key is read. Every other heading of level 1 to 3 is an outline entry at its own
    level and starts a new page, unless the page so far holds only heading lines and
    blank lines: a heading with no text of its own shares the page of the next one, so
    the chunker files that page under the deeper or later heading, as it does for a PDF.
    """
    title: str | None = None
    pages: list[list[str]] = [[]]
    toc: list[tuple[int, str, int]] = []
    only_headings = True
    seen_heading = False
    for line, heading in markdown_lines(lines):
        if heading is None:
            pages[-1].append(line)
            only_headings = only_headings and not line.strip()
            continue
        level, words = heading
        if level == 1 and title is None and not seen_heading:
            title = _bounded_title(_metadata_line(words))
        else:
            if not only_headings:
                pages.append([])
                only_headings = True
            toc.append((level, _bounded_title(_metadata_line(words)), len(pages)))
        seen_heading = True
        pages[-1].append(words)
    return title, pages, toc


def read_text_document(
    path: Path,
    vendor: str | None = None,
    product: str | None = None,
    version: str | None = None,
    corpus_root: Path | None = None,
    sha256: str | None = None,
) -> TextDocument:
    """Read one text document. Raises TextDocumentNotUtf8 for bytes that are not UTF-8.
    sha256: the caller's digest of the file, else the digest of the bytes read here."""
    path = Path(path)
    return text_document(
        path.read_bytes(), path, vendor=vendor, product=product, version=version,
        corpus_root=corpus_root, sha256=sha256,
    )


def text_document(
    raw: bytes,
    path: Path,
    *,
    vendor: str | None = None,
    product: str | None = None,
    version: str | None = None,
    corpus_root: Path | None = None,
    sha256: str | None = None,
) -> TextDocument:
    """The document these bytes are under this path. The path gives the id, the suffix and
    the layout labels; it is not opened."""
    try:
        decoded = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise TextDocumentNotUtf8 from None
    lines = sanitize_page_text(decoded).splitlines()
    doc_id = path.stem
    title: str | None = None
    pages: list[list[str]] = [lines]
    toc: list[tuple[int, str, int]] = []
    header: tuple[tuple[str, str], ...] = ()
    if path.suffix.lower() == MARKDOWN_SUFFIX:
        title, pages, toc = _markdown_pages(lines)
        header = header_fields(lines)
    layout_product, layout_version = "unknown", ""
    if corpus_root is not None:
        _, layout_product, layout_version = infer_from_path(path, corpus_root)
    parsed = ParsedDoc(
        path=path,
        sha256=sha256 or hashlib.sha256(raw).hexdigest(),
        doc_id=doc_id,
        title=title or doc_id,
        product=product or (layout_product if layout_product != "unknown" else None),
        version=version or layout_version or None,
        vendor=vendor or detect_vendor(path, corpus_root) or "unknown",
        toc=tuple(toc),
        page_count=len(pages),
        header_fields=header,
    )
    return TextDocument(parsed, tuple("\n".join(page) for page in pages))
