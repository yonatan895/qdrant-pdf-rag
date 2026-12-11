"""Text documents: a UTF-8 Markdown or plain-text file read into the parsed document and
the page texts the chunker takes. No PDF is rendered and none is extracted.

This is an extraction-rules module (`rules_version._RULE_MODULES`): what a text document
stores is decided here, and only here. Bounds and name refusals are not rules and live in
`run_ingest`.

What is stored is the file's text in the order it was written. The reader changes six
things and nothing else:

- characters the PDF path also removes at extraction (`ibm_pdf.sanitize_page_text`:
  terminal escape sequences, the C0 controls other than tab, LF and CR (U+0000-0008,
  U+000B, U+000C, U+000E-001F), DEL, the bidirectional embedding, override and isolate
  controls, zero-width characters, every U+FEFF, wherever it stands, and the tag block
  U+E0000-E007F; U+FB00-FB06 ligatures are spelled out). The directional marks U+200E,
  U+200F and U+061C stay;
- every line end (CR LF, CR, NEL, LS, PS) is one LF;
- in Markdown, an ATX heading line of level 1 to 3 is stored as its words without the
  `#` marks, because those words are also the title or an element of the heading path;
- in Markdown, outside a fenced code block and front matter, one backslash that escapes a
  mark the line would otherwise be read by is removed (`markdown_lines`), so a line the
  unified Markdown form escaped is stored as its author wrote it;
- in Markdown, outside front matter, fenced code blocks and inline code spans, an HTML
  comment and a reference comment line (`[//]: # (note)`) are removed, because a rendered
  file hides them; every line keeps its place (`read_markdown`, `_Comments`);
- a page is a run of lines: a Markdown file starts a new page at each heading of level 1
  to 3 unless the page so far holds nothing but headings; a plain-text file is one page.

The chunker then treats the pages as it treats a PDF's, so a stored excerpt differs from
the page text in blanks only: a paragraph loses its leading and trailing blanks (the first
line of a column listing loses its indent), a run of blank lines is one, code lines are
grouped by statement, and a paragraph longer than a chunk is cut by length. No character
a rendered Markdown file or a plain-text file shows is added, dropped or moved. Chrome
stripping is not applied: a text file has no running header, footer or folio, and that rule
would delete a label repeated under several headings and a bare number at the edge of a page.

Every rule reads a line in a fixed number of passes, so reading a file costs time in
proportion to its length.

Header block (`header_fields`, `read_header`): a Markdown file that opens with the unified
form's title line and its three field lines stores the eight values of those lines as payload
fields on every chunk, Source also split into its three parts when it reads in the tool's
form with a migration date the tool writes, and its Version line and each English line the block holds, read from
the same sanitised lines as every other structure rule. The lines stay stored as text, and no
other file has the fields. The ingest parse worker and `text_check plan` read the block only
after the file's size, pages and line bounds and the heading-name refusal, so a file one of
them refuses is never read for its block; the retirement check and `text_check stored` read
it with no bound, at the same linear cost. Every chunk of a text document also stores
`text_kind` (`markdown` or `plain_text`), and no PDF's does.

In the header rules a space is U+0020; a blank is a space or a tab.

Identity: the document id is the file stem, always. Product and version come from the
corpus layout or the run's labels, never from the text, and never from the header block: the
block's Version line is the document's own version, stored as `header_version` only.
"""

from __future__ import annotations

import hashlib
import re
from bisect import bisect_left, bisect_right
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import date
from itertools import islice
from pathlib import Path

from mainframe_rag.ingest.classify import TABLE_ROW_START_RE
from mainframe_rag.ingest.ibm_pdf import (
    ParsedDoc,
    _bounded_title,
    _bounded_toc,
    _metadata_line,
    sanitize_page_text,
    tag_characters,
)
from mainframe_rag.ingest.walk import MARKDOWN_SUFFIX, detect_vendor, infer_from_path

# Headings of these levels enter the title or the heading path, as Word's Heading 1-3 do
# through a PDF outline. Deeper headings are text.
BOOKMARK_MAX_LEVEL = 3

# An ATX heading (CommonMark), read by `_atx_heading` in a fixed number of passes: at most
# three spaces, one to six `#`, then a blank and the text, or the line end; a closing run of
# `#` after a blank, and blanks at the end, are not text.
ATX_MAX_LEVEL = 6
_BLANKS = " \t"
# A code fence opens with three or more backticks or tildes; it closes on a line holding
# only a run of the same character at least as long. No heading is read inside one.
_FENCE_RE = re.compile(r" {0,3}(`{3,}|~{3,})")
# The escapes of the unified Markdown form, the exact inverse of its writer: at most three
# spaces, then one backslash before a number sign, three backticks, three tildes, a
# greater-than sign, a vertical bar or another backslash. That one backslash goes; the
# spaces and the rest of the line stay. A backslash before anything else is text.
_LINE_ESCAPE_RE = re.compile(r"( {0,3})\\(?=[#>|\\]|```|~~~)")
# A table row starts with a vertical bar that is not escaped (classify.TABLE_ROW_START_RE). In a
# row, a vertical bar that is part of a cell's text is written with one backslash before it; the
# backslash goes.
# A heading whose words end in a blank, then backslashes and number signs, has one backslash
# more than the author's words, so the final run of number signs is not read as the closing
# marks; that one backslash goes.
_HEADING_END_ESCAPE_RE = re.compile(r"(?<=[ \t])\\(\\*#+)$")
# Front matter: the first line is three hyphens and a later line, three hyphens or three
# dots, closes it. Its lines are stored as written and none is a heading or an escape.
_FRONT_MATTER_OPEN = ("---",)
_FRONT_MATTER_CLOSE = ("---", "...")
# The unified form's header block, restated from the Word migration tool's documented form
# (never imported): after the title line, these three lines in this order. A field is its
# label, a colon, one space and its value, and a value has no blank at either end; the fields
# of a line are joined by exactly three spaces, and only Source may hold three spaces in a
# row (a tab inside a value is kept as written); blanks at the end of the line are ignored. A
# label paired with None must hold a value and is not stored: the doc id is the file stem,
# and the Document value is never compared with it.
HEADER_LINES: tuple[tuple[tuple[str, str | None], ...], ...] = (
    (("Document", None), ("Kind", "header_kind"), ("Area", "header_area")),
    (("Audience", "header_audience"), ("Owner", "header_owner"), ("Status", "header_status")),
    (("Reviewed", "header_reviewed"), ("Review by", "header_review_by"), ("Source", "header_source")),
)
HEADER_VALUE_MAX_CHARS = 512
HEADER_SEPARATOR = "   "
# The longest field line of the form: its labels with their colons and blanks, three values at
# the bound and the separators. A longer line (blanks at its end not counted) is not the form,
# and nothing in it but the blanks at its end is read, so a header costs at most one pass over
# lines this long.
FIELD_LINE_MAX_CHARS = max(
    sum(len(label) + 2 + HEADER_VALUE_MAX_CHARS for label, _ in labels)
    + len(HEADER_SEPARATOR) * (len(labels) - 1)
    for labels in HEADER_LINES
)
# A value made only of these is empty: blanks, the no-break spaces U+00A0, U+2007 and U+202F,
# and the direction marks U+200E, U+200F and U+061C. A value is stored as written otherwise.
_EMPTY_VALUE_CHARS = " \t\u00a0\u2007\u202f\u200e\u200f\u061c"
# Source is also stored split, read from the right as the tool documents it: `, migrated `
# and the date, then `, sha256 ` and 64 lowercase hex digits; the file name is what is left.
# Each part is stored as written. It splits only when the date is one the tool writes:
# YYYY-MM-DD in ASCII digits naming a real calendar date, or `not stated`. A value that does
# not split that way keeps Source whole and stores no split key; nothing else is lost.
SOURCE_SPLIT_KEYS = ("header_source_file", "header_source_sha256", "header_migrated")
_SOURCE_MIGRATED = ", migrated "
_SOURCE_SHA256 = ", sha256 "
_SHA256_DIGITS = frozenset("0123456789abcdef")
_DATE_DIGITS = frozenset("0123456789")
_NOT_STATED = "not stated"
# The optional lines the block may hold, once each and in this order: the version, then the
# English lines. Each is the label, the key and the
# bound of the value, which is the rest of the line after the label (with or without a blank
# after the colon), trimmed of blanks. Each is
# stored only with the eight fields; one empty or over its bound stores no key of its own, and
# the other fields are still stored (one of the eight over its bound stores no field at all).
# A block without a Version line (written before the line existed) is read as before.
HEADER_VERSION: tuple[str, str, int] = ("Version:", "header_version", HEADER_VALUE_MAX_CHARS)
HEADER_ENGLISH: tuple[tuple[str, str, int], ...] = (
    ("English title:", "header_english_title", HEADER_VALUE_MAX_CHARS),
    ("English summary:", "header_english_summary", 2048),
)
HEADER_OPTIONAL: tuple[tuple[str, str, int], ...] = (HEADER_VERSION, *HEADER_ENGLISH)
# The carried lines the block may hold after the English lines, stored as text only: a running
# head or foot (its label and colon, with or without a blank after it, as the English lines),
# and a document property whose name starts with a character that is not white space.
_HEADER_CARRIED = ("Header:", "Footer:")
_HEADER_PROPERTY = "Property "

# Comments (docs/ingest.md section 2, "Comments"): in Markdown, outside front matter, fenced code
# blocks and inline code spans, an HTML comment and a reference comment line are hidden when the
# file is rendered, so neither is stored. Each line keeps its place: a comment that runs over
# several lines leaves its line ends, so every line of the file is still one stored line.
_COMMENT_OPEN = "<!--"
_COMMENT_CLOSE = "-->"
# A comment that opens a line (at most three spaces before it) may run over several lines, up to
# the first `-->` after it unless that one is in a fenced code block as the file is written; one
# that opens elsewhere in a line must close on that line.
_BLOCK_COMMENT_RE = re.compile(r" {0,3}<!--")
# A link reference definition whose label is `//` and whose target is `#`, with or without a
# title in double quotes, single quotes or parentheses, alone on its line.
_REFERENCE_COMMENT_RE = re.compile(
    r" {0,3}\[//\]:[ \t]*#(?:[ \t]+(?:\"(?:[^\"\\]|\\.)*\"|'(?:[^'\\]|\\.)*'|\((?:[^()\\]|\\.)*\)))?[ \t]*"
)
_BACKTICKS_RE = re.compile(r"`+")
_CLOSE_RE = re.compile(r"(?=-->)")


def _fence_opening(line: str) -> str | None:
    """The run of backticks or tildes a line opens a fenced code block with, else None."""
    opened = _FENCE_RE.match(line)
    # A backtick fence's opening line holds no other backtick (that is inline code).
    if opened is None or (opened.group(1)[0] == "`" and "`" in line[opened.end():]):
        return None
    return opened.group(1)


def _escaped(line: str, at: int) -> bool:
    """Whether the character at `at` follows an odd run of backslashes."""
    start = at
    while start and line[start - 1] == "\\":
        start -= 1
    return (at - start) % 2 == 1


def _may_hold_comment(line: str) -> bool:
    return _COMMENT_OPEN in line or "[//]:" in line


class _Comments:
    """Comment removal over the lines of one Markdown file, a line at a time and in order, in a
    fixed number of passes: every closer and code-span end is found from positions computed once
    over the whole file. Positions are offsets into the file's lines joined by line ends."""

    def __init__(self, lines: Sequence[str], front: int) -> None:
        self.starts: list[int] = []
        offset = 0
        for line in lines:
            self.starts.append(offset)
            offset += len(line) + 1
        text = "\n".join(lines)
        # Every `-->` (overlapping ones too), and the lines inside a fence as the file is written,
        # comments not read: a line-start comment whose first closer lies in such a line is text.
        self.closers = [found.start() for found in _CLOSE_RE.finditer(text)]
        self.fenced = [False] * len(lines)
        fence: str | None = None
        for n in range(front, len(lines)):
            if fence is not None:
                self.fenced[n] = True
                stripped = lines[n].strip()
                if stripped.startswith(fence) and not stripped.strip(fence[0]):
                    fence = None
                continue
            fence = _fence_opening(lines[n])
            self.fenced[n] = fence is not None
        # Start offsets of every maximal run of backticks, by run length.
        self.runs: dict[int, list[int]] = {}
        for run in _BACKTICKS_RE.finditer(text):
            self.runs.setdefault(run.end() - run.start(), []).append(run.start())
        # A code span ends within its paragraph: before the next blank line, line that opens a
        # fence, or line that opens with a comment.
        self.paragraph_end = [len(text)] * len(lines)
        end = len(text)
        for n in range(len(lines) - 1, -1, -1):
            self.paragraph_end[n] = end
            line = lines[n]
            if not line.strip(_BLANKS) or _fence_opening(line) is not None or _BLOCK_COMMENT_RE.match(line):
                end = self.starts[n]
        self.in_block = False
        self.code_until = 0
        self.dropped = 0

    def _span_end(self, n: int, opened: int, length: int) -> int | None:
        """End offset of the code span a run of `length` backticks opens at `opened` on line
        `n`: the next run of exactly that length in the paragraph, else None."""
        runs = self.runs.get(length, [])
        k = bisect_left(runs, opened + length)
        if k < len(runs) and runs[k] < self.paragraph_end[n]:
            return runs[k] + length
        return None

    def strip(self, n: int, line: str, reference_allowed: bool) -> str:
        """Line `n` without the comments it holds."""
        base = self.starts[n]
        if self.in_block:
            close = line.find(_COMMENT_CLOSE)
            if close < 0:
                return ""
            self.in_block = False
            return self._inline(n, line, close + len(_COMMENT_CLOSE), "")
        if self.code_until > base:  # a code span runs on from the line before
            span = min(self.code_until - base, len(line))
            return self._inline(n, line, span, line[:span])
        if reference_allowed and _REFERENCE_COMMENT_RE.fullmatch(line):
            self.dropped += 1
            return ""
        if line.startswith(("    ", "\t")):  # may be indented code: kept as written
            return line
        block = _BLOCK_COMMENT_RE.match(line)
        if block is not None:
            opened = block.end() - len(_COMMENT_OPEN)
            # Closed by the first `-->` after it (`<!-->` and `<!--->` are whole comments), unless
            # there is none or it lies inside a fence as written: then the opener is text.
            k = bisect_left(self.closers, base + opened + 2)
            if k < len(self.closers) and not self.fenced[bisect_right(self.starts, self.closers[k]) - 1]:
                self.dropped += 1
                close = line.find(_COMMENT_CLOSE, opened + 2)
                if close < 0:
                    self.in_block = True
                    return line[:opened]
                return self._inline(n, line, close + len(_COMMENT_CLOSE), line[:opened])
        return self._inline(n, line, 0, "")

    def _inline(self, n: int, line: str, pos: int, kept: str) -> str:
        """`kept`, then line `n` from `pos` without its comments that close on the line; code
        spans are kept as written."""
        base = self.starts[n]
        out = [kept]
        comments = True  # false once an opener on this line has no closer on it
        tick = line.find("`", pos)
        opener = line.find(_COMMENT_OPEN, pos)
        while True:
            if tick >= 0 and tick < pos:
                tick = line.find("`", pos)
            if comments and 0 <= opener < pos:
                opener = line.find(_COMMENT_OPEN, pos)
            at_opener = comments and opener >= 0 and (tick < 0 or opener < tick)
            if not at_opener and tick < 0:
                break
            if at_opener:
                if _escaped(line, opener):
                    out.append(line[pos:opener + 1])
                    pos = opener + 1
                    continue
                close = line.find(_COMMENT_CLOSE, opener + 2)
                if close < 0:
                    comments = False
                    continue
                out.append(line[pos:opener])
                self.dropped += 1
                pos = close + len(_COMMENT_CLOSE)
                continue
            run_end = _BACKTICKS_RE.match(line, tick).end()  # type: ignore[union-attr]
            opened = tick + 1 if _escaped(line, tick) else tick
            end = self._span_end(n, base + opened, run_end - opened) if run_end > opened else None
            if end is None:
                out.append(line[pos:run_end])
                pos = run_end
                continue
            if end > base + len(line):
                self.code_until = end
                out.append(line[pos:])
                return "".join(out)
            out.append(line[pos:end - base])
            pos = end - base
        out.append(line[pos:])
        return "".join(out)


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
    # The lines a header block can occupy (a Markdown file's lines before its first blank line),
    # kept until `read_header` reads them; empty once read and for a plain-text file.
    head: tuple[str, ...] = ()


def _atx_heading(line: str) -> tuple[int, str] | None:
    """(level, text) of an ATX heading line of any level, else None, in a fixed number of passes
    over the line. The text is what follows the marks and their blanks, less blanks at the end
    and less a closing run of `#` that follows a blank."""
    marks = line.lstrip(" ")
    if len(line) - len(marks) > 3:
        return None
    after = marks.lstrip("#")
    level = len(marks) - len(after)
    if not 1 <= level <= ATX_MAX_LEVEL or after[:1] not in ("", " ", "\t"):
        return None
    text = after.strip(_BLANKS)
    unclosed = text.rstrip("#")
    if unclosed != text and unclosed[-1:] in (" ", "\t"):
        text = unclosed.rstrip(_BLANKS)
    return level, text


def _heading(line: str) -> tuple[int, str] | None:
    """(level, words) for an ATX heading of level 1-3 that has words, else None."""
    atx = _atx_heading(line)
    if atx is None:
        return None
    level, words = atx
    # A heading without a letter or digit names nothing (the chunker skips an empty title).
    if level > BOOKMARK_MAX_LEVEL or not any(ch.isalnum() for ch in _metadata_line(words)):
        return None
    return level, _HEADING_END_ESCAPE_RE.sub(r"\1", words)


def _unescaped(line: str) -> str:
    """A Markdown line outside a fence, front matter and headings, as stored."""
    if TABLE_ROW_START_RE.match(line):
        return line.replace("\\|", "|")
    escape = _LINE_ESCAPE_RE.match(line)
    return line if escape is None else escape.group(1) + line[escape.end():]


def _empty(value: str) -> bool:
    return not value.strip(_EMPTY_VALUE_CHARS)


def _field_values(line: str, labels: tuple[tuple[str, str | None], ...]) -> list[str] | None:
    """The values of one field line in the form, else None. Blanks at the end of the line are
    ignored; a line longer than `FIELD_LINE_MAX_CHARS` after that is measured and not read."""
    line = line.rstrip(_BLANKS)
    if len(line) > FIELD_LINE_MAX_CHARS:
        return None
    parts = line.split(HEADER_SEPARATOR, len(labels) - 1)
    if len(parts) != len(labels):
        return None
    values: list[str] = []
    for part, (label, _) in zip(parts, labels, strict=True):
        name = f"{label}: "
        value = part[len(name):]
        # Only the last value of a line can hold three spaces in a row; only Source may.
        if (not part.startswith(name) or _empty(value) or value[0] in _BLANKS or value[-1] in _BLANKS
                or len(value) > HEADER_VALUE_MAX_CHARS or (label != "Source" and HEADER_SEPARATOR in value)):
            return None
        values.append(value)
    return values


def _tool_date(value: str) -> bool:
    """Whether `value` is a date as the tool writes one: `not stated`, or YYYY-MM-DD in ASCII
    digits naming a real calendar date."""
    if value == _NOT_STATED:
        return True
    if len(value) != 10 or value[4] != "-" or value[7] != "-":
        return False
    digits = value[:4] + value[5:7] + value[8:]
    if not _DATE_DIGITS.issuperset(digits):
        return False
    try:
        date(int(value[:4]), int(value[5:7]), int(value[8:]))
    except ValueError:
        return False
    return True


def _source_parts(source: str) -> tuple[tuple[str, str], ...]:
    """Source's file name, digest and migration date, read from the right, or ()."""
    rest, migrated_sep, migrated = source.rpartition(_SOURCE_MIGRATED)
    name, digest_sep, digest = rest.rpartition(_SOURCE_SHA256)
    if (not migrated_sep or not digest_sep or _empty(name) or not _tool_date(migrated) or len(digest) != 64
            or not _SHA256_DIGITS.issuperset(digest)):
        return ()
    return tuple(zip(SOURCE_SPLIT_KEYS, (name, digest, migrated), strict=True))


def header_fields(lines: Sequence[str]) -> tuple[tuple[str, str], ...]:
    """The header block's (payload key, value) pairs, or () when the file does not open with it.

    `lines` are the file's lines after sanitising. The first is a level-1 heading and the next
    three are `HEADER_LINES` in the form (`_field_values`), every value non-empty and at most
    `HEADER_VALUE_MAX_CHARS`. The lines after them, up to the first blank line or the end of
    the file, are only the `HEADER_OPTIONAL` lines, once each and in that order, then carried
    lines. Anything else gives (): the eight fields or none, and never a refusal. Source adds
    its three parts when it splits (`_source_parts`, which reads the migration date only to
    decide that), and the Version line and each English line with a value within its bound add
    their own field. Every
    value is stored as written: no date, kind or status is checked or changed. Each line is
    read in a fixed number of passes."""
    if len(lines) <= len(HEADER_LINES):
        return ()
    title = _heading(lines[0])
    if title is None or title[0] != 1:
        return ()
    fields: list[tuple[str, str]] = []
    source = ""
    for line, labels in zip(islice(lines, 1, None), HEADER_LINES, strict=False):
        values = _field_values(line, labels)
        if values is None:
            return ()
        for (label, key), value in zip(labels, values, strict=True):
            if key is not None:
                fields.append((key, value))
            if label == "Source":
                source = value
    fields.extend(_source_parts(source))
    allowed = 0  # the first HEADER_OPTIONAL line still allowed; past the last, carried lines only
    for line in islice(lines, 1 + len(HEADER_LINES), None):
        if not line.strip(_BLANKS):
            break
        for n, (label, key, bound) in enumerate(HEADER_OPTIONAL):
            if n >= allowed and line.startswith(label):
                allowed = n + 1
                value = line[len(label):].strip(_BLANKS)
                if not _empty(value) and len(value) <= bound:
                    fields.append((key, value))
                break
        else:
            if not (line.startswith(_HEADER_CARRIED) or (
                    line.startswith(_HEADER_PROPERTY) and line[len(_HEADER_PROPERTY):len(_HEADER_PROPERTY) + 1].strip())):
                return ()
            allowed = len(HEADER_OPTIONAL)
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


@dataclass(frozen=True, slots=True)
class MarkdownLines:
    """A Markdown file's lines as the reader reads them (`read_markdown`), one entry per line of
    the file in each list."""

    # Each line as stored, with (level, words) when it is a heading of level 1 to 3.
    rows: list[tuple[str, tuple[int, str] | None]]
    # Each line without the comments it held, its marks and escapes still as written: the lines
    # the header block is read from.
    lines: list[str]
    # How many comments were dropped: a count for the log and reports, never the text.
    comments: int


def read_markdown(lines: list[str]) -> MarkdownLines:
    """The lines of a Markdown file as the reader reads them. Front matter and fenced lines are
    stored as written. Elsewhere comments are dropped first (`_Comments`); then a line that is an
    ATX heading as written is stored as its words when it has words, and any other line loses the
    one escape backslash `_unescaped` names. Front matter, fences and headings are decided on the
    line as written; escapes and a heading's words on the line without its comments."""
    front = _front_matter_end(lines)
    rows: list[tuple[str, tuple[int, str] | None]] = [(line, None) for line in lines[:front]]
    kept_lines = list(lines[:front])
    comments = _Comments(lines, front) if any(_may_hold_comment(line) for line in islice(lines, front, None)) else None
    fence: str | None = None
    # Whether the line before ends a block, or there is none: only then is a reference comment
    # line a link reference definition (one cannot continue a paragraph).
    block_before = True
    for n in range(front, len(lines)):
        line = lines[n]
        if fence is not None:
            rows.append((line, None))
            kept_lines.append(line)
            stripped = line.strip()
            if stripped.startswith(fence) and not stripped.strip(fence[0]):
                fence = None
                block_before = True
            continue
        # Inside a comment, a line that looks like a fence is comment text.
        opened = _fence_opening(line) if comments is None or not comments.in_block else None
        if opened is not None:
            fence = opened
            rows.append((line, None))
            kept_lines.append(line)
            block_before = False
            continue
        kept = line if comments is None else comments.strip(n, line, block_before)
        kept_lines.append(kept)
        atx = _atx_heading(line)
        heading = _heading(kept) if atx is not None else None
        rows.append((heading[1], heading) if heading is not None else (_unescaped(kept), None))
        block_before = atx is not None or not kept.strip(_BLANKS)
    return MarkdownLines(rows, kept_lines, comments.dropped if comments is not None else 0)


def markdown_lines(lines: list[str]) -> list[tuple[str, tuple[int, str] | None]]:
    """Each line of a Markdown file as it is stored, with (level, words) when it is a
    heading of level 1 to 3 (`read_markdown`). The reader and `tools/text_check` both take a
    line's stored form from here."""
    return read_markdown(lines).rows


def _markdown_pages(
    rows: list[tuple[str, tuple[int, str] | None]],
) -> tuple[str | None, list[list[str]], tuple[tuple[int, str, int], ...], frozenset[int]]:
    """Title, pages and outline of a Markdown file from its rows (`read_markdown`), and the
    outline entries whose title was cut.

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
    for line, heading in rows:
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
            toc.append((level, words, len(pages)))
        seen_heading = True
        pages[-1].append(words)
    bounded, cut = _bounded_toc(toc)
    return title, pages, bounded, cut


def read_text_document(
    path: Path,
    vendor: str | None = None,
    product: str | None = None,
    version: str | None = None,
    corpus_root: Path | None = None,
    sha256: str | None = None,
    *,
    header: bool = True,
) -> TextDocument:
    """Read one text document. Raises TextDocumentNotUtf8 for bytes that are not UTF-8.
    sha256: the caller's digest of the file, else the digest of the bytes read here.
    header: as for `text_document`."""
    path = Path(path)
    return text_document(
        path.read_bytes(), path, vendor=vendor, product=product, version=version,
        corpus_root=corpus_root, sha256=sha256, header=header,
    )


def read_header(text: TextDocument) -> TextDocument:
    """The document with its header-block fields (`header_fields` of its head lines). A
    document whose head is already read, or a plain-text file, is returned as it is."""
    if not text.head:
        return text
    return replace(text, parsed=replace(text.parsed, header_fields=header_fields(text.head)), head=())


def text_document(
    raw: bytes,
    path: Path,
    *,
    vendor: str | None = None,
    product: str | None = None,
    version: str | None = None,
    corpus_root: Path | None = None,
    sha256: str | None = None,
    header: bool = True,
) -> TextDocument:
    """The document these bytes are under this path. The path gives the id, the suffix and
    the layout labels; it is not opened. header=False leaves the header block unread: ingest
    and `text_check plan` apply the file's bounds to the pages first, then call `read_header`."""
    try:
        decoded = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise TextDocumentNotUtf8 from None
    lines = sanitize_page_text(decoded).splitlines()
    comments = 0
    doc_id = path.stem
    title: str | None = None
    pages: list[list[str]] = [lines]
    toc: tuple[tuple[int, str, int], ...] = ()
    toc_cut: frozenset[int] = frozenset()
    head: tuple[str, ...] = ()
    markdown = path.suffix.lower() == MARKDOWN_SUFFIX
    if markdown:
        read = read_markdown(lines)
        title, pages, toc, toc_cut = _markdown_pages(read.rows)
        # The header block is read from the lines without their comments.
        blank = next((n for n, line in enumerate(read.lines) if not line.strip(_BLANKS)), len(read.lines))
        head = tuple(read.lines[:blank])
        comments = read.comments
    layout_product, layout_version = "unknown", ""
    if corpus_root is not None:
        _, layout_product, layout_version = infer_from_path(path, corpus_root)
    parsed = ParsedDoc(
        path=path,
        sha256=sha256 or hashlib.sha256(raw).hexdigest(),
        doc_id=doc_id,
        title=title or doc_id,
        title_from_name=title is None,
        product=product or (layout_product if layout_product != "unknown" else None),
        version=version or layout_version or None,
        vendor=vendor or detect_vendor(path, corpus_root) or "unknown",
        toc=toc,
        toc_cut=toc_cut,
        page_count=len(pages),
        text_kind="markdown" if markdown else "plain_text",
        tag_characters_dropped=tag_characters(decoded),
        comments_dropped=comments,
    )
    text = TextDocument(parsed, tuple("\n".join(page) for page in pages), head)
    return read_header(text) if header else text
