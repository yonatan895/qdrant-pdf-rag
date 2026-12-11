"""Classification and chrome-stripping tests (synthetic strings only)."""

import random
import re
import time

import pytest

from mainframe_rag.ingest.chrome import chrome_lines, strip_page
from mainframe_rag.ingest.classify import classify


def test_message_families_beyond_classic():
    text = "IEA500I BEFORE IOS IOSCMDS COMMAND REJECTED, REASON=yy\n\nExplanation: fixture text."
    assert classify(text) == "message"
    assert classify("DFHAC2006 CICS TRANSACTION FAILED") == "message"
    assert classify("DFHSI1579 CICS INITIALIZATION") == "message"
    assert classify("DFS058 IMS DATABASE ERROR") == "message"
    assert classify("DFS058I IMS DATABASE ERROR") == "message"
    assert classify("DSNA670I DB2 OBJECT UNAVAILABLE") == "message"
    assert classify("TSSC001E SECURITY VIOLATION") == "message"


def test_message_buried_after_explanation():
    buried = (
        "This message appears during initialization.\n"
        "Check the operator console for details.\n"
        "DFHAC2006 CICS TRANSACTION FAILED"
    )
    assert classify(buried) == "message"
    assert classify("The manual mentions IEA500I in passing among words.") == "narrative"
    # Precision over recall: only the first MESSAGE_SCAN_LINES lines are scanned.
    from mainframe_rag.ingest.classify import MESSAGE_SCAN_LINES

    deep = "\n".join(f"Filler prose line {i}." for i in range(MESSAGE_SCAN_LINES + 1))
    deep += "\nIEA500I BURIED TOO DEEP"
    assert classify(deep) == "narrative"


def test_syntax_table_and_narrative():
    assert classify(">>-IOSCMDS--+-APPLY-+--parm---><\n            +-LIST--+") == "syntax"
    assert classify("expr ::= term | factor") == "syntax"
    assert classify("┌─────────┐\n│ operand │\n└─────────┘") == "syntax"
    table = "Parameter   Meaning\nLFAREA      Size\nPROGxx      Auth"
    assert classify(table) == "table"
    assert classify("The lookaside facility stores invented entries for tests.") == "narrative"


def test_a_bar_row_is_a_table_line_only_with_a_bar_at_each_end():
    assert classify("| Step | Owner |\n| 1 | שלב ראשון |\n| 2 | shift lead |") == "table"
    # The stored form of a paragraph the Word tool escaped because it opens with a bar.
    assert classify("| a note that opens with a bar \\| and ends in words") == "narrative"


def test_bare_angle_bracket_parameter_alone_classifies_as_syntax():
    sample = "Issue the command with the <volume> operand to select the target."
    assert "::=" not in sample
    assert classify(sample) == "syntax"
    assert classify("Issue the command with the volume operand to select the target.") == "narrative"


@pytest.mark.parametrize("page_count", [128, 384, 200])
def test_chrome_lines_find_alternating_footers_at_any_page_count(page_count):
    """At 128 and 384 pages a fixed 64-page-step sample would see only even pages."""
    pages = [
        f"Entry {i} heading\nbody line {i}\n" + ("Synthetic Guide: Data Areas" if i % 2 else f"Chapter {i // 40 + 1}. Part")
        for i in range(page_count)
    ]
    chrome = chrome_lines(pages)
    assert "synthetic guide: data areas" in chrome
    assert strip_page(pages[1], chrome) == "Entry 1 heading\nbody line 1"


def test_chrome_lines_skip_labels_that_also_repeat_in_page_bodies():
    def page(i: int) -> str:
        filler = [f"Detail line {i}.{j} of the entry text." for j in range(5)]
        top = ["Explanation:"] if i % 2 else []
        return "\n".join([*top, f"Entry {i}", *filler, "Explanation:", *filler, "Synthetic Messages Guide"])

    pages = [page(i) for i in range(40)]
    chrome = chrome_lines(pages)
    assert "synthetic messages guide" in chrome
    assert "explanation:" not in chrome
    assert strip_page(pages[1], chrome).startswith("Explanation:\nEntry 1")


def test_strip_page_drops_copyright_notices_at_page_edges():
    """Notices print on chapter-opening pages only, under the frequency threshold, so a
    notice-shaped line with a year is chrome at a page edge; in the body or yearless it stays."""
    body = "\n".join(f"Generated body line {i}." for i in range(6))
    for notice in ("© Copyright IBM Corp. 1990, 2017", "(C) Copyright Synthetic Corp 2026",
                   " Copyright Example Corporation 1988, 2015", "Copyright Synthetic Corp. 2001"):
        assert strip_page(f"{body}\n{notice}", set()) == body
        assert strip_page(f"{notice}\n{body}", set()) == body
    middle = "a.\nb.\nc.\nd.\n© Copyright IBM Corp. 1990, 2017\ne.\nf.\ng.\nh."
    assert "© Copyright IBM Corp. 1990, 2017" in strip_page(middle, set())
    for kept in ("Copyright notices are listed in Appendix B", "The COPYRIGHT keyword sets the owner"):
        assert strip_page(f"{body}\n{kept}", set()) == f"{body}\n{kept}"


def test_strip_page_keeps_roman_letter_words():
    chrome: set[str] = set()
    page = "XML samples\nxml\ncivil\ndim\nmid\nlid\nxiv\nXII\n12\n12-34"
    out = strip_page(page, chrome)
    for kept in ("XML samples", "xml", "civil", "dim", "mid", "lid"):
        assert kept in out, kept
    for dropped in ("xiv", "XII", "12", "12-34"):
        assert dropped not in out, dropped


def test_strip_page_drops_bare_page_numbers_at_page_edges():
    """A page has one folio, so a header-edge number beside a footer folio is content."""
    page = "body\n1234\niv.\nxii.\nXIV-"
    assert strip_page(page, set()) == "body"
    interior = "intro\n7\ntext a\ntext b\ntext c\ntext d\ntext e"
    assert strip_page(interior + "\nxii.", set()) == interior
    body = "body a\nbody b\nbody c\nbody d"
    assert strip_page(f"7\n{body}", set()) == body
    assert strip_page(f"7\n{body}\n8", set()) == f"7\n{body}"


def test_strip_page_drops_entry_range_headers_above_a_footer_folio():
    """An entry-range header ("ICH408I • ICH409I") is never body text, so unlike a header
    folio it goes even beside a footer folio, at either edge."""
    body = "\n".join(f"Generated entry text line {i}." for i in range(8))
    for header in ("ICH408I \u2022 ICH409I", "IRRA001I \u2022 IRRA009I", "U901 \u2022 U902"):
        assert strip_page(f"{header}\n{body}\n17", set()) == body
    # Code families with a lowercase placeholder and all-letter hex codes.
    for footer in ("0BB \u2022 0Cx", "EC7 \u2022 FFx", "AC8 \u2022 AFB", "805 \u2022 806"):
        assert strip_page(f"{body}\n{footer}\n17", set()) == body

    # Bullet pairs that are not entry ranges stay content.
    for line in ("Yes \u2022 No", "TSO \u2022 ISPF", "Return Code=4 \u2022 Return Code=8"):
        assert strip_page(f"{line}\n{body}\n17", set()) == f"{line}\n{body}"
    # An entry range in the page body is left alone, like a bare number.
    page = "a.\nb.\nc.\nd.\nICH408I \u2022 ICH409I\ne.\nf.\ng.\nh."
    assert "ICH408I \u2022 ICH409I" in strip_page(page, set())


def test_strip_page_keeps_blank_lines_and_inner_dot_numbers():
    """A standalone "1.2" is a section number; "12-34" is still a page range."""
    assert strip_page("body\n\n   \n\t\n7", set()) == "body\n\n   \n\t"
    out = strip_page("intro\n1.2\n2.10\n12-34", set())
    assert "1.2" in out and "2.10" in out
    assert "12-34" not in out


def test_chunk_type_vocabulary_is_frozen():
    """No new chunk_type values (AGENTS.md hard boundary)."""
    from typing import get_args

    from mainframe_rag.ingest.classify import ChunkType, classify

    assert set(get_args(ChunkType)) == {"message", "syntax", "table", "narrative"}
    samples = [
        ("IEA500I Message text here.", "message"),
        ("Syntax: ::= with a parm <name>", "syntax"),
        ("NAME     TYPE    LEN\nALPHA    CHAR    10\nBETA     NUM     4", "table"),
        ("This is a plain narrative paragraph about system concepts.", "narrative"),
    ]
    for text, expected in samples:
        assert classify(text) == expected
        assert classify(text) in get_args(ChunkType)


# The column pattern the classifier used before it found a column gap in linear time (its cost
# grew with the square of a line's length when the line held no gap). The classifier must
# decide every line exactly as this pattern did.
_PATTERN_COLUMN = re.compile(r"\S(?:.*\S)?(?:\s{2,}\S)+")


def test_the_column_decision_reads_every_line_as_the_pattern_it_replaces():
    from itertools import product

    from mainframe_rag.ingest.classify import _COLUMN_RE

    blanks = (" ", "\t", "\N{NO-BREAK SPACE}", "\N{IDEOGRAPHIC SPACE}")
    alphabet = (*blanks, "a", "|")
    checked = 0
    for length in range(8):
        for chars in product(alphabet, repeat=length):
            line = "".join(chars)
            assert bool(_COLUMN_RE.search(line)) == bool(_PATTERN_COLUMN.search(line)), repr(line)
            checked += 1
    assert checked == sum(len(alphabet) ** n for n in range(8))
    unicode_blanks = [chr(c) for c in range(0x3001) if chr(c).isspace()]
    pool = (*unicode_blanks, "a", "-", "#", ".", "\N{ZERO WIDTH SPACE}", "\N{ZERO WIDTH NO-BREAK SPACE}", "x y", "  ")
    rng = random.Random(20261209)
    for _ in range(20_000):
        line = "".join(rng.choice(pool) for _ in range(rng.randint(0, 40)))
        assert bool(_COLUMN_RE.search(line)) == bool(_PATTERN_COLUMN.search(line)), repr(line)


def test_a_long_line_without_a_column_gap_is_decided_in_linear_time():
    """The replaced pattern took about ten seconds on these lines; the decision now takes well
    under a millisecond, so the bound leaves a wide margin for a slow or shared host."""
    from mainframe_rag.ingest.classify import is_table_block

    lines = [("a " * 16_384)[:32_768], "-" * 32_768, "x" + " " * 32_766]
    started = time.perf_counter()
    assert [is_table_block(line) for line in lines] == [False, False, False]
    assert time.perf_counter() - started < 2.0
