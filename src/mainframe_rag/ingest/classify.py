"""Chunk classification: message | syntax | table | narrative.

Message sections start with an MVS-style message ID (XXXnnnY), possibly after a
short heading. Syntax sections use diagrams (>>-, box drawing, ::=, <parm>).
"""

from __future__ import annotations

import re
from typing import Literal

# Frozen `chunk_type` vocabulary (AGENTS.md: no new values). The Literal
# annotation makes mypy reject a new return value; the vocabulary test pins
# the exact set.
ChunkType = Literal["message", "syntax", "table", "narrative"]

_BOX_CHARS = set("\u2500\u2502\u250c\u2510\u2514\u2518\u251c\u2524\u252c\u2534\u253c\u2501\u2503\u250f\u2513\u2517\u251b")
_SYNTAX_RE = re.compile(r"(::=|>>-|>>\+|<--|--\+|-\+-|--\\-)")
_PARM_RE = re.compile(r"<[a-zA-Z][\w-]*>")
# A column gap: a non-blank, a run of two or more blanks, a non-blank. Searched, this decides
# every string exactly as the longer form `\S(?:.*\S)?(?:\s{2,}\S)+` did: a match of the longer
# form contains this one where its first blank run starts, and this one is a match of the longer
# form with the optional middle left out. It runs in time linear in the line's length; the
# longer form cost the square of it.
_COLUMN_RE = re.compile(r"\S\s{2,}\S")
# A table row of bars, as the Word migration tool writes one and as hand-written Markdown has
# one: after at most three spaces, a vertical bar. The text reader reads a source line's escapes
# by this start (text_doc); a stored line is a bar row when it also ends with a bar
# (`is_bar_row`).
TABLE_ROW_START_RE = re.compile(r" {0,3}\|")
# Column headings a table's first row names. The PDF extractor admits a column-major table only
# under a row naming two of them (ibm_pdf._table_rows); the chunker carries such a row onto the
# continuation chunks of a split column table (`is_heading_row`).
TABLE_HEADINGS = frozenset({
    "parameter", "operand", "default", "meaning", "description", "name", "value", "values",
    "key", "val", "note", "notes", "code", "condition", "conditions", "type", "setting",
    "mnemonic", "instruction", "format", "operation", "parameter name", "default value",
    "return code", "reason code", "operand number",
})
_CELL_GAP_RE = re.compile(r"\s{2,}")

# Deliberately narrower than regexes.MSG_RE: chunk_type is a precision label
# (line-anchored classic form only), while MSG_RE is the broad extractor.
# Widening this changes chunk_type distribution — needs eval, not a cleanup.
#
# Issue #216 widens the anchored families toward MSG_RE (CICS DFH cards,
# IMS DFS codes with optional severity, 4-letter-prefix codes) so
# table/syntax-embedded diagnostics classify as message. Still
# line-anchored: a bare mention mid-line never flips a chunk. No new
# chunk_type values (fixed vocabulary: message/syntax/table/narrative).
MESSAGE_LINE_RE = re.compile(
    r"^\s*(?:[A-Z]{3}\d{2,5}[A-Z]|DFH[A-Z]{0,2}\d{4,5}|DFS\d{3,4}[A-Z]?|[A-Z]{4}\d{2,5}[A-Z])"
)

# How many leading non-blank lines may carry explanation before the
# anchored message id (issue #216 "buried-after-explanation"). Six, not
# four: message docs open with 1-2 explanation lines above the id card.
MESSAGE_SCAN_LINES = 6


def is_bar_row(line: str) -> bool:
    """A stored line that is a table row of bars: it opens as `TABLE_ROW_START_RE` says and its
    last non-blank character is another bar. The closing bar keeps out the stored form of a
    paragraph the tool escaped because it opens with a bar (`| text \\| more`); a paragraph an
    author typed as `| a | b |` reads as a row, as it reads in Markdown."""
    body = line.rstrip()
    return bool(TABLE_ROW_START_RE.match(body)) and body.endswith("|") and len(body.lstrip(" ")) > 1


def is_heading_row(line: str) -> bool:
    """A column table's row that names two or more `TABLE_HEADINGS` as cells, the cells parted
    by runs of two or more blanks."""
    cells = _CELL_GAP_RE.split(line.strip())
    return sum(1 for cell in cells if cell.casefold() in TABLE_HEADINGS) >= 2


def is_bar_block(text: str) -> bool:
    """≥0.6 of the non-blank lines are bar rows (`is_bar_row`): a table of bars, read as rows
    before any code rule, since a cell may hold a JCL comment card or a semicolon. Empty text is
    never one."""
    lines = [ln for ln in text.splitlines() if ln.strip()]
    return bool(lines) and sum(1 for ln in lines if is_bar_row(ln)) / len(lines) >= 0.6


def is_table_block(text: str, *, bar_rows: bool = True) -> bool:
    """Column-block test shared by classify() and chunk splitting (one rule
    per concept, issue #216): ≥0.6 of the non-blank lines carry 2+-spaced
    columns or, unless `bar_rows` is False, are bar rows (`is_bar_row`).
    Empty text is never a table."""
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if not lines:
        return False
    columnish = sum(1 for ln in lines if _COLUMN_RE.search(ln) or (bar_rows and is_bar_row(ln)))
    return columnish / len(lines) >= 0.6


def classify(text: str) -> ChunkType:
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if not lines:
        return "narrative"

    for line in lines[:MESSAGE_SCAN_LINES]:
        if MESSAGE_LINE_RE.match(line.strip()):
            return "message"

    box_lines = sum(1 for ln in lines if set(ln) & _BOX_CHARS)
    syntax_lines = sum(1 for ln in lines if _SYNTAX_RE.search(ln))
    if "::=" in text or box_lines >= 2 or syntax_lines >= 2 or _PARM_RE.search(text):
        return "syntax"

    if is_table_block(text):
        return "table"

    return "narrative"
