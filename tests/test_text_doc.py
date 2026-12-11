"""Text documents through the reader and the unchanged chunker (docs/ingest.md sections 1, 2 and 4).

Every document here is written for the test. The expected text is built by the tests from
their own lines, never read back from the reader.
"""

from __future__ import annotations

import calendar
import itertools
import math
import random
import re
import uuid
from pathlib import Path

import pytest

from mainframe_rag.ingest import run_ingest
from mainframe_rag.ingest.chrome import strip_chrome
from mainframe_rag.ingest.chunk import SECTION_MAX_CHARS, Chunk, make_chunks
from mainframe_rag.ingest.identity import parsed_source_rev, prescan_doc_ids
from mainframe_rag.ingest.text_doc import TextDocumentNotUtf8, read_text_document
from mainframe_rag.ingest.walk import is_text_document, walk_documents, walk_pdfs

LRM = "\N{LEFT-TO-RIGHT MARK}"
RLM = "\N{RIGHT-TO-LEFT MARK}"
ALM = "\N{ARABIC LETTER MARK}"
STEM = "SITE-GIBUY-SHVUI-20261208"

TITLE = "נוהל גיבוי שבועי למאגר ההזמנות"
H_PREP = "הכנות לפני הגיבוי"
H_RUN = "שלבי הגיבוי"
H_CHECK = "בדיקה לאחר הסיום"
H_FAIL = "מה עושים כשמשהו נכשל"

PURE = [
    "לפני שמתחילים יש לוודא שאף משתמש אינו מחובר למערכת.",
    "המפעיל רושם ביומן המשמרת את שעת ההתחלה ואת שמו.",
]
MIXED = [
    "יש להריץ את העבודה WKBKUP01 מתוך הספרייה PROD.JCLLIB.WEEKLY ולחכות לסיומה.",
    "אם קוד החזרה גדול מ-4 (ראה טבלה 3.1) יש לעצור [ולא להמשיך] עד לבירור.",
    "כאשר מופיעה ההודעה IEC161I במסוף, פתח קריאה {דחיפות: גבוהה} <מיד>.",
    "הגיבוי אורך כ-40 דקות ומסתיים עד 03:15; ניצול הדיסק לא יעלה על 85%.",
]
NUMBERED = [
    "1. עצור את האזור CICSPRD1 בפקודה CEMT P SHUT.",
    "בשלב 2. מריצים את IDCAMS עם הפרמטר REPRO.",
    "הגיבוי המלא מתבצע בשלב 3.",
    "4) שחרר את התור HOLDQ ובדוק ש-RC=0.",
    "(5) סגור את הקריאה במערכת הניהול.",
]
MARKS = [
    f"הקלד את הפקודה {LRM}D A,L{LRM} ולחץ {RLM}Enter{RLM} לאישור.",
    "שִׂים לֵב: קובץ־היומן נשמר בתיקיית ה־LOG, ראה סעיף ג׳ ודו״ח הבקרה.",
]
JCL = [
    "//WKBKUP01 JOB (ACCT),'WEEKLY',CLASS=A",
    "//* גיבוי שבועי של מאגר ההזמנות",
    "//STEP1    EXEC PGM=IDCAMS",
    "//SYSPRINT DD SYSOUT=*",
]
TABLE = ["| שלב | אחראי | זמן יעד |", "|---|---|---|", "| גיבוי | מפעיל לילה | 01:00 |", "| בדיקה | ראש צוות | 03:30 |"]
HEBREW_LINES = [*PURE, *MIXED, *NUMBERED, *MARKS, *JCL, *TABLE]


@pytest.fixture(autouse=True)
def _no_pdf_library(monkeypatch):
    """No test in this file may hand a file to the PDF library: PyMuPDF opens a text file
    as a document, so a missed dispatch would pass silently through the PDF rules."""
    import pymupdf

    def refuse(*args, **kwargs):
        raise AssertionError("a text document reached the PDF library")

    monkeypatch.setattr(pymupdf, "open", refuse)


def _write(directory: Path, name: str, text: str) -> Path:
    path = directory / name
    path.write_bytes(text.encode("utf-8"))
    return path


def _chunks(path: Path, **labels) -> list[Chunk]:
    text = read_text_document(path, **labels)
    return make_chunks(text.parsed, list(text.page_texts), None)


def _hebrew_markdown() -> str:
    paragraphs = [
        f"# {TITLE}", f"## {H_PREP}", *PURE, MIXED[0], MARKS[1],
        f"## {H_RUN}", MIXED[1], "\n".join(NUMBERED), "~~~\n" + "\n".join(JCL) + "\n~~~", MARKS[0],
        f"### {H_CHECK}", MIXED[3], "\n".join(TABLE),
        f"## {H_FAIL}", MIXED[2],
    ]
    return "\n\n".join(paragraphs) + "\n"


# --------------------------------------------------------------- structure ---


def test_markdown_gives_title_outline_and_one_page_per_headed_section(tmp_path):
    source = (
        "intro before the title\n"
        "# Weekly backup\n"
        "Owner: night shift\n"
        "\n"
        "## Prepare ##\n"
        "check the queue\n"
        "#### Before you start\n"
        "   ### Verify\n"
        "    # an indented line is code, not a heading\n"
        "~~~\n"
        "## inside a fence\n"
        "~~~\n"
        "#hashtag and ## and #######\n"
        "# Second part\n"
        "tail\n"
    )
    text = read_text_document(_write(tmp_path, "SITE-WEEKLY-1.md", source))
    assert text.parsed.doc_id == "SITE-WEEKLY-1"
    assert text.parsed.title == "Weekly backup"
    assert text.parsed.toc == ((2, "Prepare", 2), (3, "Verify", 3), (1, "Second part", 4))
    assert text.page_texts == (
        "intro before the title\nWeekly backup\nOwner: night shift\n",
        "Prepare\ncheck the queue\n#### Before you start",
        (
            "Verify\n    # an indented line is code, not a heading\n~~~\n## inside a fence\n~~~\n"
            "#hashtag and ## and #######"
        ),
        "Second part\ntail",
    )
    assert text.parsed.page_count == 4
    assert [c.heading_path for c in _chunks(tmp_path / "SITE-WEEKLY-1.md")] == [
        "Weekly backup", "Prepare", "Prepare > Verify", "Second part",
    ]


def test_a_heading_with_no_text_of_its_own_shares_the_page_of_the_next_heading(tmp_path):
    source = "# T\n\n## Restart the region\n\n### Steps\n\n1. stop\n\n## Empty\n\n## Last\n\nend\n"
    text = read_text_document(_write(tmp_path, "SITE-PROC-1.md", source))
    assert text.page_texts == ("T\n\nRestart the region\n\nSteps\n\n1. stop\n", "Empty\n\nLast\n\nend")
    chunks = _chunks(tmp_path / "SITE-PROC-1.md")
    assert [(c.heading_path, c.page_start, c.text) for c in chunks] == [
        ("Restart the region > Steps", 0, "T\n\nRestart the region\n\nSteps\n\n1. stop"),
        ("Last", 1, "Empty\n\nLast\n\nend"),
    ]


@pytest.mark.parametrize(
    ("source", "title", "toc"),
    [
        ("no heading at all\n", "SITE-NOTE-1", ()),
        ("## Section first\n\n# Later\n", "SITE-NOTE-1", ((2, "Section first", 1), (1, "Later", 1))),
        ("# One\n\n# Two\n\nbody\n", "One", ((1, "Two", 1),)),
        ("# \n## ---\n### ##\nbody\n", "SITE-NOTE-1", ()),
    ],
    ids=["no-heading", "h1-after-a-heading", "second-h1", "headings-without-words"],
)
def test_the_title_is_the_leading_h1_or_else_the_document_id(tmp_path, source, title, toc):
    text = read_text_document(_write(tmp_path, "SITE-NOTE-1.md", source))
    assert (text.parsed.title, text.parsed.toc) == (title, toc)


@pytest.mark.parametrize(
    ("source", "headings"),
    [
        ("preamble line\n\n## A\n\nbody a\n", ["SITE-PRE-1", "A"]),
        ("# T\n\npreamble line\n\n## A\n\nbody a\n", ["T", "A"]),
        ("preamble line\n\n# T\n\n## A\n\nbody a\n", ["T", "A"]),
    ],
    ids=["no-title", "after-the-title", "before-the-title"],
)
def test_text_before_the_first_section_is_kept(tmp_path, source, headings):
    chunks = _chunks(_write(tmp_path, "SITE-PRE-1.md", source))
    assert [c.heading_path for c in chunks] == headings
    stored = "\n".join(c.text for c in chunks).split("\n")
    assert (stored.count("preamble line"), stored.count("body a")) == (1, 1)


def test_plain_text_has_no_structure_one_page_and_its_id_as_title(tmp_path):
    source = "# not a title\n## not a section\n\nSYS1.PROCLIB  VOL001  3390\n"
    path = _write(tmp_path, "SITE-ESTATE-DASD-1.txt", source)
    text = read_text_document(path)
    assert (text.parsed.title, text.parsed.toc, text.parsed.page_count) == ("SITE-ESTATE-DASD-1", (), 1)
    assert text.page_texts == (source.rstrip("\n"),)
    assert [(c.heading_path, c.page_start) for c in _chunks(path)] == [("SITE-ESTATE-DASD-1", 0)]


def test_identity_and_labels_never_come_from_the_text(tmp_path):
    """A PDF takes a form number and a product level from its first pages; a text document
    takes its id from the stem and its labels from the layout or the run."""
    body = "# z/OS V2R5 notes\n\nSA22-7592-05 SA22-7592-05 SA22-7592-05 is the manual. z/OS V2R5.\n"
    loose = read_text_document(_write(tmp_path, "SITE-ZOS-NOTES.md", body), corpus_root=tmp_path)
    assert (loose.parsed.doc_id, loose.parsed.vendor, loose.parsed.product, loose.parsed.version) == (
        "SITE-ZOS-NOTES", "unknown", None, None,
    )
    layout = tmp_path / "site" / "procedures" / "2026"
    layout.mkdir(parents=True)
    placed = read_text_document(_write(layout, "SITE-ZOS-NOTES.md", body), corpus_root=tmp_path)
    assert (placed.parsed.vendor, placed.parsed.product, placed.parsed.version) == ("unknown", "procedures", "2026")
    run = read_text_document(layout / "SITE-ZOS-NOTES.md", vendor="Site", product="ops", version="7", corpus_root=tmp_path)
    assert (run.parsed.vendor, run.parsed.product, run.parsed.version) == ("Site", "ops", "7")
    assert parsed_source_rev(placed.parsed) == f"unknown|procedures|2026|{placed.parsed.sha256}"
    assert prescan_doc_ids([str(layout / "SITE-ZOS-NOTES.md")]) == {str(layout / "SITE-ZOS-NOTES.md"): "SITE-ZOS-NOTES"}

# ------------------------------------------ the unified form's escapes ---

# (line the unified Markdown form writes, the author's line). The writer
# (tools/docx_unify/unified.py) puts one backslash before a body line, a sub-item line (after
# its three-space indent) or an unwrapped table cell that starts with a number sign, three
# backticks, three tildes, a greater-than sign, a vertical bar, or a backslash followed by one
# of those or by another backslash, and before every vertical bar inside a table cell. These
# are its lines for each author line, written out by hand: the tool is never imported here.
ESCAPED_LINES = [
    ("\\# הערה: הרץ את WKBKUP01 רק בלילה", "# הערה: הרץ את WKBKUP01 רק בלילה"),
    ("\\#5 בתור ההדפסה של PRT01", "#5 בתור ההדפסה של PRT01"),
    ("\\####### not a heading", "####### not a heading"),
    ("\\> ציטוט מתוך PROD.JCLLIB(BKUP) (RC=0)", "> ציטוט מתוך PROD.JCLLIB(BKUP) (RC=0)"),
    (f"\\> הקלד {RLM}D A,L{RLM} ולחץ Enter [לאישור]", f"> הקלד {RLM}D A,L{RLM} ולחץ Enter [לאישור]"),
    ("\\>>> READY", ">>> READY"),
    ("\\| שלב 1 | not a table \\| as written", "| שלב 1 | not a table \\| as written"),
    ("\\```jcl", "```jcl"),
    ("\\~~~ סוף הרשימה", "~~~ סוף הרשימה"),
    ("   \\# תת-סעיף: SYS1.PARMLIB(IEASYS00)", "   # תת-סעיף: SYS1.PARMLIB(IEASYS00)"),
    ("   \\> sub-item quote", "   > sub-item quote"),
    # A line the author starts with a backslash before one of those marks or another backslash.
    ("\\\\# a backslash the author typed first", "\\# a backslash the author typed first"),
    ("\\\\\\> two backslashes the author typed first", "\\\\> two backslashes the author typed first"),
    ("\\\\\\server\\share", "\\\\server\\share"),
]
ESCAPED_ROWS = [
    ("| קוד | משמעות |", "| קוד | משמעות |"),
    ("| REXX | say a \\|\\| b |", "| REXX | say a || b |"),
    ("| נתיב | a\\\\|b |", "| נתיב | a\\|b |"),
]
# Backslashes that escape nothing the writer escapes: stored as written.
NOT_ESCAPES = ["a \\# b in the middle", "\\*not an escape*", "\\- not an escape", "\\server\\share"]


def _unified(body: list[str]) -> str:
    return "\n\n".join(["# נוהל החלפת קלטות", "## שלב 1: הכנה", *body, "## שלב 2: גיבוי PROD.DB", "סוף", "## שפת C \\#", "x"]) + "\n"


def test_each_escape_the_unified_form_writes_is_removed_and_the_author_line_is_stored(tmp_path):
    body = [w for w, _ in ESCAPED_LINES] + ["\n".join(w for w, _ in ESCAPED_ROWS)] + NOT_ESCAPES
    path = _write(tmp_path, "SITE-KALTOT-1.md", _unified(body))
    text = read_text_document(path)
    page_lines = "\n".join(text.page_texts).split("\n")
    for written, author in [*ESCAPED_LINES, *ESCAPED_ROWS, *((line, line) for line in NOT_ESCAPES)]:
        assert page_lines.count(author) == 1, author
        assert written == author or written not in page_lines
    # Real structure is still structure: the title, both sections (the escaped fence opened
    # nothing), a heading whose words end in a number sign, the table rows' bars.
    assert text.parsed.title == "נוהל החלפת קלטות"
    assert text.parsed.toc == ((2, "שלב 1: הכנה", 1), (2, "שלב 2: גיבוי PROD.DB", 2), (2, "שפת C #", 3))
    chunks = make_chunks(text.parsed, list(text.page_texts), None)
    stored = "\n".join(c.text for c in chunks).split("\n")
    for _, author in [*ESCAPED_LINES, *ESCAPED_ROWS]:
        assert stored.count(author.lstrip(" ")) == 1, author  # a paragraph loses its indent only
    assert [c.heading_path for c in chunks] == ["שלב 1: הכנה", "שלב 2: גיבוי PROD.DB", "שפת C #"]


def test_no_escape_is_removed_inside_a_fence_or_from_plain_text(tmp_path):
    fenced = "# T\n\n" + "```\n" + "\n".join(w for w, _ in ESCAPED_LINES) + "\n```\n"
    text = read_text_document(_write(tmp_path, "SITE-FENCE-1.md", fenced))
    assert [w for w, _ in ESCAPED_LINES] == text.page_texts[0].split("\n")[3:-1]
    plain = "\n".join(w for w, _ in [*ESCAPED_LINES, *ESCAPED_ROWS])
    assert read_text_document(_write(tmp_path, "SITE-PLAIN-1.txt", plain)).page_texts == (plain,)


def test_a_hand_written_backslash_before_a_mark_is_read_as_the_escape(tmp_path):
    """A file the tool did not write follows the same rules: one backslash typed before a
    mark at a line start, before a bar in a table row or before a heading's final number
    signs is removed. Any other backslash stays."""
    typed = ["# T", "\\# typed", "\\\\server\\share", "\\server\\share", "| a \\| b |", "x \\| y", "## C \\\\#", "body"]
    source = "\n\n".join(typed) + "\n"
    text = read_text_document(_write(tmp_path, "SITE-HAND-1.md", source))
    lines = "\n".join(text.page_texts).split("\n")
    assert [line for line in lines if line.strip()] == [
        "T", "# typed", "\\server\\share", "\\server\\share", "| a | b |", "x \\| y", "C \\#", "body",
    ]
    assert text.parsed.toc == ((2, "C \\#", 2),)


# The list docs/ingest.md section 2 ("Characters removed before structure is read") states;
# the tool decides its escapes on text without these characters.
REMOVED_BEFORE_STRUCTURE = (
    "U+0000-0008, U+000B, U+000C, U+000E-001F, U+007F, U+200B-200D, U+202A-202E, U+2066-2069, U+FEFF, U+E0000-E007F"
)


def _code_points(listed: str) -> set[str]:
    out: set[str] = set()
    for item in listed.split(", "):
        first, _, last = item.removeprefix("U+").partition("-")
        out |= {chr(c) for c in range(int(first, 16), int(last or first, 16) + 1)}
    return out


def test_structure_is_read_after_exactly_the_documented_characters_are_removed(tmp_path):
    """Every code point of the Basic Multilingual Plane and of the tag block and its neighbours,
    before a heading and before an escaped line: the line is structure (or loses its escape)
    exactly when the character is one the documents list as removed before structure is read."""
    doc = (Path(__file__).resolve().parents[1] / "docs" / "ingest.md").read_text(encoding="utf-8")
    assert " ".join(REMOVED_BEFORE_STRUCTURE.split()) in " ".join(doc.split())
    listed = _code_points(REMOVED_BEFORE_STRUCTURE)
    candidates = [chr(c) for c in (*range(0x10000), *range(0xE0000, 0xE0200))
                  if not 0xD800 <= c <= 0xDFFF and chr(c) not in LINE_ENDS]
    lines = [f"{ch}## h{i}\n\n{ch}\\# e{i}" for i, ch in enumerate(candidates)]
    text = read_text_document(_write(tmp_path, "SITE-STRUCT-1.md", "# T\n\n" + "\n\n".join(lines) + "\n"))
    headed = {candidates[int(words[1:])] for _, words, _ in text.parsed.toc}
    stored = "\n".join(text.page_texts).split("\n")
    unescaped = {candidates[int(line[3:])] for line in stored if line.startswith("# e")}
    # A blank is the indent a heading and an escape may have; a number sign makes a deeper heading.
    assert headed - {" ", "#"} == listed == unescaped - {" "}
    assert {"\N{RIGHT-TO-LEFT MARK}", "\N{LEFT-TO-RIGHT MARK}", "\N{NO-BREAK SPACE}", "\t"}.isdisjoint(headed)
    escape_sequence = read_text_document(_write(tmp_path, "SITE-STRUCT-2.md", "\x1b[1;31m## Red\n"))
    assert escape_sequence.parsed.toc == ((2, "Red", 1),)


def test_the_site_check_finds_an_unescaped_line_in_its_stored_form(tmp_path, monkeypatch):
    from mainframe_rag.tools import text_check

    _worker_settings(monkeypatch)
    body = [w for w, _ in ESCAPED_LINES] + ["\n".join(w for w, _ in ESCAPED_ROWS)]
    path = _write(tmp_path, "SITE-KALTOT-1.md", _unified(body))
    receipt = text_check.check_stored(path.read_bytes(), path, _stored_points(path, tmp_path))
    changed = sum(1 for w, a in [*ESCAPED_LINES, *ESCAPED_ROWS] if w != a)
    assert (receipt["result"], receipt["source_lines_not_stored"]) == ("pass", 0)
    assert receipt["source_lines_stored_in_declared_form"] == changed + 4  # and the 4 headings


# ------------------------------------------------------------ front matter ---


@pytest.mark.parametrize(
    ("source", "title", "toc"),
    [
        ("---\n# owner: comment, not a heading\nowner: ops\n---\n\n# כותרת המסמך\n\n## A\n\nbody\n",
         "כותרת המסמך", ((2, "A", 2),)),
        ("---\n# a comment\nreviewed: 2026-12-01\n---\n\nbody\n\n## A\n\nmore\n", "SITE-FM-1", ((2, "A", 2),)),
        ("---\ntitle: From The Key\n---\n\nbody\n", "SITE-FM-1", ()),
        ("# Real title\n\nbody\n", "Real title", ()),
        ("---\n# Not front matter\n\nbody\n", "Not front matter", ()),
    ],
    ids=["comments-then-h1", "comments-no-title-key-no-h1", "title-key-not-read", "absent", "not-closed"],
)
def test_a_comment_in_front_matter_is_never_the_title(tmp_path, source, title, toc):
    """The title is the first level-1 heading outside front matter when no heading precedes
    it, else the document id; no front-matter key is read. Front matter is stored as written."""
    text = read_text_document(_write(tmp_path, "SITE-FM-1.md", source))
    assert (text.parsed.title, text.parsed.toc) == (title, toc)
    if source.count("---\n") == 2:
        assert text.page_texts[0].startswith(source.split("\n---\n", 1)[0] + "\n---")


# --------------------------------------------------------------- exactness ---


def test_hebrew_lines_are_stored_codepoint_for_codepoint_under_their_headings(tmp_path):
    """Pure Hebrew, Hebrew with identifiers, brackets, list numbers at the start, middle
    and end of a line, direction marks, points and Hebrew punctuation, JCL and a table."""
    chunks = _chunks(_write(tmp_path, f"{STEM}.md", _hebrew_markdown()))
    assert [c.heading_path for c in chunks] == [H_PREP, H_RUN, f"{H_RUN} > {H_CHECK}", H_FAIL]
    stored = "\n".join(c.text for c in chunks)
    stored_lines = stored.split("\n")
    assert [line for line in HEBREW_LINES if stored_lines.count(line) != 1] == []
    assert (stored.count(LRM), stored.count(RLM)) == (2, 2)
    by_heading = {c.heading_path: c.text for c in chunks}
    assert by_heading[H_PREP] == "\n\n".join([TITLE, H_PREP, *PURE, MIXED[0], MARKS[1]])
    assert by_heading[H_FAIL] == "\n\n".join([H_FAIL, MIXED[2]])
    assert "\n".join(NUMBERED) in by_heading[H_RUN] and "\n".join(JCL) in by_heading[H_RUN]
    assert "\n".join(TABLE) in by_heading[f"{H_RUN} > {H_CHECK}"]


# Every character the reader does not store as written, and what it stores instead.
REMOVED = (
    {chr(c) for c in range(0x09)} | {"\x0b", "\x0c"} | {chr(c) for c in range(0x0E, 0x20)} | {"\x7f"}
    | {chr(c) for c in range(0x202A, 0x202F)} | {chr(c) for c in range(0x2066, 0x206A)}
    | {chr(c) for c in range(0x200B, 0x200E)} | {"\N{ZERO WIDTH NO-BREAK SPACE}"}
    | {chr(c) for c in range(0xE0000, 0xE0080)}
)
SPELLED_OUT = dict(zip((chr(c) for c in range(0xFB00, 0xFB07)), ("ff", "fi", "fl", "ffi", "ffl", "st", "st"), strict=True))
LINE_ENDS = {"\n", "\r", "\x85", "\N{LINE SEPARATOR}", "\N{PARAGRAPH SEPARATOR}"}


def test_every_character_is_stored_as_written_except_the_declared_set(tmp_path):
    """One line per code point of the Basic Multilingual Plane and a band of each higher
    plane: the reader stores the line unchanged, or does exactly what is declared."""
    points = [c for c in range(0x10000) if not 0xD800 <= c <= 0xDFFF]
    points += [c for plane in range(1, 17) for c in range(plane * 0x10000, plane * 0x10000 + 0x400)]
    lines = [f"a{chr(c)}b" for c in points if chr(c) not in LINE_ENDS]
    expected = []
    for line in lines:
        ch = line[1]
        expected.append("ab" if ch in REMOVED else f"a{SPELLED_OUT.get(ch, ch)}b")
    text = read_text_document(_write(tmp_path, "SITE-ALL-CHARS.txt", "\n".join(lines)))
    assert list(text.page_texts) == ["\n".join(expected)]
    kept = {line[1] for line, stored in zip(lines, expected, strict=True) if line == stored}
    assert {LRM, RLM, ALM, "\t", "\N{NO-BREAK SPACE}", "\N{SOFT HYPHEN}", "\N{HEBREW POINT SHIN DOT}"} <= kept
    assert len(lines) - len(kept) == len(REMOVED) + len(SPELLED_OUT)


def test_an_escape_sequence_goes_whole_and_every_line_end_is_one_newline(tmp_path):
    source = "red \x1b[31mtext\x1b[0m\r\nb\rc\x85d\N{LINE SEPARATOR}e\N{PARAGRAPH SEPARATOR}f\n\ng  \t\n"
    text = read_text_document(_write(tmp_path, "SITE-LINES-1.txt", source))
    assert text.page_texts == ("red text\nb\nc\nd\ne\nf\n\ng  \t",)


def test_a_byte_order_mark_is_not_text(tmp_path):
    path = tmp_path / "SITE-BOM-1.md"
    path.write_bytes(b"\xef\xbb\xbf# " + TITLE.encode("utf-8") + b"\n\nbody\n")
    text = read_text_document(path)
    assert (text.parsed.title, text.page_texts) == (TITLE, (f"{TITLE}\n\nbody",))


@pytest.mark.parametrize(
    "raw",
    [TITLE.encode("cp1255"), TITLE.encode("utf-16"), TITLE.encode("utf-8")[:-1], b"ok \xff\xfe"],
    ids=["windows-1255", "utf-16", "cut-sequence", "stray-bytes"],
)
def test_bytes_that_are_not_utf8_are_refused_with_one_fixed_message(tmp_path, raw):
    path = tmp_path / "SITE-ENC-1.md"
    path.write_bytes(raw)
    with pytest.raises(TextDocumentNotUtf8) as refused:
        read_text_document(path)
    assert str(refused.value) == "text_not_utf8: text document is not valid UTF-8; document refused"
    assert refused.value.__cause__ is None and refused.value.__suppress_context__


# ---- the chunker's part: nothing added, nothing lost, nothing moved ----

_HE = ["גיבוי", "מאגר", "הזמנות", "מפעיל", "משמרת", "לפני", "אחרי", "יש", "לבדוק", "את", "הקובץ", "במערכת", "הייצור", "ולאשר"]
_EN = ["check", "the", "queue", "before", "the", "weekly", "backup", "and", "confirm", "that", "region", "is", "down"]
_ID = ["IEC161I", "PROD.JCLLIB.WEEKLY", "CICSPRD1", "RC=0", "(3.1)", "[HOLDQ]", "03:15", "85%", "S0C4", "//DD1"]


def _generated_document(seed: int) -> tuple[str, list[str], list[str], list[str]]:
    """(markdown, lines as they must be stored, prose paragraphs, lines of code and tables)."""
    rnd = random.Random(seed)

    def sentence(low: int = 3, high: int = 12, *, plain: bool = False) -> str:
        """Words, list numbers, brackets and direction marks. A plain sentence holds words
        only, so no code or table rule of the chunker can claim its paragraph."""
        pools = (_HE, _HE, _EN) if plain else (_HE, _HE, _EN, _ID)
        words = [rnd.choice(rnd.choice(pools)) for _ in range(rnd.randint(low, high))]
        if rnd.random() < 0.3:
            words.insert(rnd.randrange(len(words) + 1), rnd.choice((LRM, RLM)) + rnd.choice(_EN if plain else _ID) + LRM)
        joined = words[0] + "".join(rnd.choice((" ", " ", "\t") if plain else (" ",)) + word for word in words[1:])
        return (rnd.choice(("", "", f"{rnd.randint(1, 30)}. ", "- ")) + joined
                + rnd.choice(("", ".", ":", " (" + rnd.choice(_EN if plain else _ID) + ")", f" {rnd.randint(1, 9)}.")))

    source: list[str] = ["# " + sentence(2, 5), ""]
    stored: list[str] = [source[0][2:], ""]
    prose: list[str] = []
    units: list[str] = []
    for section in range(rnd.randint(3, 7)):
        marks = rnd.choice(("##", "##", "###"))
        words = f"S{seed}-{section} " + sentence(1, 4).lstrip("- ")
        source += [f"{marks} {words}", ""]
        stored += [words, ""]
        for _ in range(rnd.randint(1, 14 if section else 30)):
            kind = rnd.random()
            if kind < 0.45:
                block = [sentence(plain=True) for _ in range(rnd.randint(1, 4))]
                block[-1] += rnd.choice(("", "", "  "))
                prose.append("\n".join(block).strip())
            elif kind < 0.70:
                # Identifiers and indented continuation lines: the chunker may read the
                # paragraph as a listing and keep it line by line.
                block = [sentence() for _ in range(rnd.randint(1, 4))]
                block = [block[0], *(rnd.choice(("", "  ", "\t")) + line for line in block[1:])]
                units += block
            elif kind < 0.80:
                block = ["#### " + sentence(2, 4, plain=True)]
                prose.append(block[0])
            elif kind < 0.90:
                block = [f"| {sentence(1, 3)} | {sentence(1, 3)} |" for _ in range(rnd.randint(2, 6))]
                units += block
            else:
                block = [f"{rnd.choice(_ID)}   {sentence(1, 2)}   {rnd.randint(0, 999)}" for _ in range(rnd.randint(3, 7))]
                units += block
            source += [*block, *[""] * rnd.randint(1, 3)]
            stored += [*block, ""]
        if rnd.random() < 0.5:
            cards = [f"//STEP{n}    EXEC PGM=IDCAMS,PARM='{rnd.choice(_EN)}'" for n in range(rnd.randint(2, 6))]
            # A continued statement: the chunker keeps the card and its continuation together.
            cards += [f"//DD{section}      DD DSN=PROD.{rnd.choice(_EN).upper()}.DATA,", "//             DISP=(NEW,CATLG),", "//             SPACE=(CYL,(5,1))"]
            source += ["~~~", *cards, "~~~", ""]
            stored += ["~~~", *cards, "~~~", ""]
            units += cards
        if rnd.random() < 0.4:
            # A REXX exec: the chunker regroups it by statement; nothing but blanks may change.
            rexx = ["/* REXX */", f"say '{rnd.choice(_EN)}'; total = {rnd.randint(1, 9)}", "do i = 1 to 3",
                    f"  say i '{rnd.choice(_HE)}'", "end", "exit 0"]
            source += [*rexx, ""]
            stored += [*rexx, ""]
    return "\n".join(source) + "\n", stored, prose, units


def _visible(text: str) -> str:
    return "".join(text.split())


@pytest.mark.parametrize("seed", range(12))
def test_chunks_hold_the_document_in_order_with_nothing_added_lost_or_moved(tmp_path, seed):
    """Over generated documents (prose, lists, tables, JCL, sections longer than one chunk):
    the chunks, read in order, cover every non-blank character of the source once in source
    order (a chunk may begin by repeating the end of the one before it, the chunker's
    overlap; its tables never split, so no chunk opens with a carried header row); a
    paragraph of words is stored whole, with its inner spacing; a paragraph
    the chunker keeps line by line (a listing, a table, JCL) has each line stored whole."""
    markdown, stored_lines, prose, units = _generated_document(seed)
    chunks = _chunks(_write(tmp_path, f"SITE-GEN-{seed}.md", markdown))
    if seed == 0:
        assert len({c.heading_path for c in chunks}) < len(chunks), "one section must need several chunks"
        assert max(len(c.text) for c in chunks) > SECTION_MAX_CHARS // 2
    want = _visible("\n".join(stored_lines))
    covered = 0
    for chunk in chunks:
        part = _visible(chunk.text)
        at = want.find(part, max(0, covered - len(part)))
        assert 0 <= at <= covered, f"chunk {chunk.ordinal} under page {chunk.page_start} is not the next text"
        covered = max(covered, at + len(part))
    assert covered == len(want)
    texts = [c.text for c in chunks]
    assert [p for p in prose if not any(p in text for text in texts)] == []
    lines = {line for text in texts for line in text.split("\n")}
    assert [u for u in units if u not in lines and u.strip() not in lines] == []
    assert {c.chunk_type for c in chunks} <= {"message", "syntax", "table", "narrative"}
    revision = parsed_source_rev(read_text_document(tmp_path / f"SITE-GEN-{seed}.md").parsed)
    assert [c.chunk_id for c in chunks] == [
        str(uuid.uuid5(uuid.NAMESPACE_URL, f"{revision}|{c.heading_path}|{c.page_start}|{c.ordinal}")) for c in chunks
    ]


def test_a_paragraph_longer_than_a_chunk_is_cut_by_length_and_loses_nothing(tmp_path):
    words = " ".join(f"{_HE[i % len(_HE)]}{i}" for i in range(1500))
    assert len(words) > 2 * SECTION_MAX_CHARS
    chunks = _chunks(_write(tmp_path, "SITE-LONG-1.md", f"# T\n\n## H\n\nbefore\n\n{words}\n\nafter\n"))
    assert "".join(c.text for c in chunks[1:-1]) == words
    assert (chunks[0].text, chunks[-1].text) == ("T\n\nH\n\nbefore", "after")


# ------------------------------------------- tables the Word tool writes ---


def _tool_table_chunks(
    tmp_path: Path, *tables: list[list[str]], rtl: bool = False, between: str = ""
) -> tuple[str, list[Chunk]]:
    """A Word document of tables, `between` (raw paragraphs) parting each from the next,
    written by the tool and read and chunked as ingest does: (the tool's Markdown, the chunks)."""
    from tests.helpers_docx_gen import package, table
    from tests.helpers_docx_oracle import run_pipeline

    rpr, ppr = ("<w:rPr><w:rtl/></w:rPr>", "<w:pPr><w:bidi/></w:pPr>") if rtl else ("", "")

    def para(text: str) -> str:
        return f'<w:p>{ppr}<w:r>{rpr}<w:t xml:space="preserve">{text}</w:t></w:r></w:p>'

    heading = '<w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>Limits</w:t></w:r></w:p>'
    body = heading + between.join(table([[para(cell) for cell in row] for row in rows]) for rows in tables)
    run = run_pipeline(package(tmp_path / "in.docx", body, core_title="Runbook"), tmp_path / "out", "SITE-TABLE-1")
    assert run["codes"] == [0, 0, 0, 0]
    return run["markdown"], _chunks(tmp_path / "out" / "SITE-TABLE-1.md")


def _assert_rows_under_their_own_header(chunks: list[Chunk], *tables: list[str]) -> None:
    """Each table given as its stored lines, header first: in every chunk, a data row's nearest
    header line above it is its own table's header (expected from the generator's rows)."""
    owner = {row: table[0] for table in tables for row in table[1:]}
    headers = {table[0] for table in tables}
    seen = 0
    for chunk in chunks:
        above = None
        for line in chunk.text.split("\n"):
            if line in headers:
                above = line
            elif line in owner:
                assert above == owner[line], f"chunk {chunk.ordinal}: {line[:30]!r} under {str(above)[:30]!r}"
                seen += 1
    assert seen >= sum(len(table) - 1 for table in tables), "a row was lost"


def _assert_table_chunks(chunks: list[Chunk], rows: list[list[str]], *, carried: bool = True) -> list[Chunk]:
    """Every chunk holding a row is a table chunk and every row is stored whole (expected from
    the rows given to the generator, in the tool's documented row form); when `carried`, every
    chunk after the first that holds rows opens with the header row. Returns those chunks."""
    written = ["| " + " | ".join(row) + " |" for row in rows]
    holding = [c for c in chunks if any(line.startswith("|") for line in c.text.split("\n"))]
    assert len(holding) > 2, "the table must need several chunks or the test is vacuous"
    assert {c.chunk_type for c in holding} == {"table"}
    stored = [line for c in holding for line in c.text.split("\n") if line.startswith("|")]
    assert set(stored) == set(written), "a row was cut or changed"
    if carried:
        assert [c.text.split("\n")[0] for c in holding[1:]] == [written[0]] * (len(holding) - 1)
    return holding


def test_a_word_table_written_one_row_per_line_is_stored_as_table_rows_with_its_header(tmp_path):
    rows = [["Parameter", "Default", "Meaning"]]
    rows += [[f"PARM{i:03d}", str(10 * i), f"Meaning of parameter number {i} in plain words"] for i in range(1, 121)]
    markdown, chunks = _tool_table_chunks(tmp_path, rows)
    assert "| PARM001 | 10 |" in markdown and "|\n| PARM001" in markdown  # one paragraph of rows
    _assert_table_chunks(chunks, rows)


def test_a_word_step_table_written_one_row_per_paragraph_keeps_whole_rows_in_hebrew(tmp_path):
    """A blank line ends a table, so each row of a step table stands alone: rows are whole, the
    blank lines between them stay, and no header row is carried."""
    rows = [["שלב", "פעולה", "אחראי"]]
    rows += [[str(i), f"הרץ את העבודה J{i:03d} ובדוק שקוד החזרה הוא 0", "ראש המשמרת"] for i in range(1, 121)]
    markdown, chunks = _tool_table_chunks(tmp_path, rows, rtl=True)
    assert "|\n\n| 1 |" in markdown  # one row per paragraph
    holding = _assert_table_chunks(chunks, rows, carried=False)
    assert all("|\n|" not in c.text for c in holding)
    assert [c.text.split("\n")[0] for c in holding[1:]].count("| " + " | ".join(rows[0]) + " |") == 0


def test_two_word_tables_parted_by_an_empty_paragraph_keep_their_own_headers(tmp_path):
    """The tool parts two tables with a blank line; a blank line ends a table, so the rows of
    the second never sit under the first one's header."""
    filler = " word" * 30
    first = [["Dataset", "Owner", "Purpose"]] + [[f"A{i:03d}.DATA", "storage", f"row {i}{filler}"] for i in range(40)]
    second = [["Job", "Class"]] + [[f"JOB{i:03d}", f"class {i}{filler}"] for i in range(40)]
    markdown, chunks = _tool_table_chunks(tmp_path, first, second, between="<w:p/>")
    written = [["| " + " | ".join(row) + " |" for row in rows] for rows in (first, second)]
    assert f"{written[0][-1]}\n\n{written[1][0]}\n" in markdown
    assert len(chunks) > 3, "both tables must need several chunks or the test is vacuous"
    _assert_rows_under_their_own_header(chunks, *written)
    opening = next(c for c in chunks if written[1][1] in c.text.split("\n"))
    lines = opening.text.split("\n")
    assert lines.count(written[1][0]) == 1 and lines[lines.index(written[1][1]) - 1] == written[1][0]
    assert not any(f"{written[0][-1]}\n{written[1][0]}" in c.text for c in chunks)


def test_a_blank_line_ends_a_hand_written_table(tmp_path):
    volumes = ["| Volume | Pool |", "|---|---|"] + [f"| VOL{i:03d} | pool {i} holds the nightly archive copies of the batch window |" for i in range(60)]
    jobs = ["| Job | Class |", "|:--|:--|"] + [f"| JOB{i:03d} | class {i} runs after the archive copies of the batch window |" for i in range(60)]
    chunks = _chunks(_write(tmp_path, "SITE-TWO-1.md", "# T\n\n" + "\n".join(volumes) + "\n\n" + "\n".join(jobs) + "\n"))
    assert len(chunks) > 2
    _assert_rows_under_their_own_header(chunks, volumes, jobs)


# ------------------------------------------- PDF rules that do not apply ---


def _labelled_sections(count: int) -> str:
    parts = ["# Runbook"]
    for n in range(1, count + 1):
        parts += [f"## Procedure {n}", "Applies when: the nightly window is open", f"step text {n}", str(n)]
    return "\n\n".join(parts) + "\n"


def test_chrome_stripping_would_delete_source_lines_so_text_pages_skip_it(tmp_path):
    """A label repeated under every heading and a bare number closing a section sit at the
    edges of their pages. The PDF chrome rule reads both as running header and folio."""
    path = _write(tmp_path, "SITE-RUNBOOK-1.md", _labelled_sections(9))
    pages = list(read_text_document(path).page_texts)
    stripped = "\n".join(strip_chrome(pages))
    assert "Applies when: the nightly window is open" not in stripped and "\n9" not in stripped
    stored = "\n".join(c.text for c in _chunks(path)).split("\n")
    assert stored.count("Applies when: the nightly window is open") == 9
    assert [str(n) for n in range(1, 10) if stored.count(str(n)) != 1] == []


SKIPPED_NAMES = ["Contents", "Tables", "Figures", "Summary of changes", "Appendix A. Notices", "Index", "Copyright"]


@pytest.mark.parametrize("name", SKIPPED_NAMES)
def test_a_heading_the_outline_rules_skip_by_name_is_refused_not_dropped(tmp_path, name):
    source = f"# Runbook\n\n## {name}\n\nKEEP-THIS-LINE-1\n\n## Restart\n\nstep\n\n### {name}\n\nKEEP-THIS-LINE-2\n"
    path = _write(tmp_path, "SITE-RUNBOOK-2.md", source)
    text = read_text_document(path)
    filed = {c.heading_path: c.text for c in make_chunks(text.parsed, list(text.page_texts), None)}
    lost = "KEEP-THIS-LINE-1" not in "\n".join(filed.values())
    misfiled = "KEEP-THIS-LINE-2" in filed.get("Restart", "")
    assert lost or misfiled, "the chunker alone drops or misfiles this section"
    with pytest.raises(run_ingest.TextHeadingSkipped) as refused:
        run_ingest.require_kept_headings(text.parsed)
    assert str(refused.value) == (
        "text_heading_skipped: 2 heading(s) have a name ingest skips (ending in notices, trademarks, "
        "reader's comments, bibliography, copyright or index, or exactly contents, figures, tables or "
        "summary of changes); rename them; document refused"
    )
    run_ingest.require_kept_headings(read_text_document(_write(tmp_path, "SITE-OK-1.md", "# T\n\n## Index of jobs\n\nx\n")).parsed)


# ---------------------------------------------------------- the build path ---


def _task(path: Path, root: Path):
    import hashlib

    return (str(path), None, None, None, str(root), hashlib.sha256(path.read_bytes()).hexdigest(), True, None)


def _worker_settings(monkeypatch, **overrides):
    from mainframe_rag.config import Settings

    monkeypatch.setattr(
        run_ingest, "_load_worker_settings", lambda: Settings(embed_mode="hash", _env_file=None, **overrides)
    )


def test_the_parse_worker_stores_a_text_document_without_a_pdf_step(tmp_path, monkeypatch):
    from mainframe_rag.ingest.payload import point_payload

    _worker_settings(monkeypatch)
    monkeypatch.setattr(run_ingest, "strip_chrome", lambda pages: pytest.fail("chrome stripping ran on text"))
    layout = tmp_path / "site" / "procedures" / "2026"
    layout.mkdir(parents=True)
    path = _write(layout, f"{STEM}.md", _hebrew_markdown())
    record, parsed, chunks, vectors, _ = run_ingest._parse_one(_task(path, tmp_path))
    assert (record.status, record.error, record.doc_id, record.pages, record.chunks) == ("pending", None, STEM, 4, 4)
    assert record.source_rev == f"unknown|procedures|2026|{parsed.sha256}" and len(vectors) == 4
    assert parsed.path != path, "the reader gets the private verified copy, not the live path"
    payload = point_payload(parsed, chunks[1], "v")
    assert {k: payload[k] for k in ("doc_id", "title", "heading_path", "page_label", "page_start", "page_end", "product", "version", "vendor")} == {
        "doc_id": STEM, "title": TITLE, "heading_path": H_RUN, "page_label": "", "page_start": 1,
        "page_end": 1, "product": "procedures", "version": "2026", "vendor": "unknown",
    }
    assert "\n".join(NUMBERED) in payload["text"] and payload["message_ids"] == []
    from mainframe_rag.retrieve.query import format_citation

    assert format_citation(STEM, TITLE, H_RUN, "", 1, 1) == f"{STEM} {TITLE}, {H_RUN}, p. PDF 2"


@pytest.mark.parametrize(
    ("name", "refused"),
    [
        ("SITE-NOHAL-1.md", False), ("site_notes.v2.txt", False), ("A-1.md", False),
        ("README.md", True), ("notes.txt", True), ("נוהל-גיבוי.md", True), ("SITE-נוהל.md", True),
        ("SITE NOHAL.md", True), ("SITE--NOHAL.md", True), ("-SITE-1.md", True), ("SITE-1-.md", True),
        ("SA22-7592-05.md", True), ("SITE-SA22-7592.md", True), ("S" + "-A" * 50 + ".md", True),
        ("S" + "-A" * 49 + "B.md", False), ("SITE-café.md", True),
    ],
)
def test_a_text_document_whose_stem_cannot_be_cited_is_refused_before_it_is_read(tmp_path, monkeypatch, name, refused):
    from mainframe_rag.agent.cites import is_citation_shaped
    from mainframe_rag.tools.text_to_pdf import ConversionError, check_stem

    _worker_settings(monkeypatch)
    path = _write(tmp_path, name, "# T\n\n## H\n\nSECRET-BODY-TOKEN\n")
    if refused:
        monkeypatch.setattr(run_ingest, "read_text_document", lambda *a, **k: pytest.fail("a refused name was read"))
    record, _, chunks, vectors, _ = run_ingest._parse_one(_task(path, tmp_path))
    assert (record.status == "error") is refused
    try:
        check_stem(path.stem)
        converter_refuses = False
    except ConversionError:
        converter_refuses = True
    assert converter_refuses is refused, "the stem rule is the converter's"
    if refused:
        assert record.error_type == "TextDocIdRefused" and (chunks, vectors) == ([], [])
        assert record.error == (
            "text_doc_id_refused: text document name is not a usable document id (ASCII letters and "
            "digits joined by - _ or ., at least two parts, at most 100 characters, no IBM form "
            "number); document refused"
        )
    else:
        assert is_citation_shaped(f"{path.stem} T, H, p. PDF 1")


# One 3,997-character line: with the title page that is 2 pages and 5 chunks (the intro, the
# heading, the line cut at 3,500, its 497-character rest, the end); one chunk is over 1,000.
_BOUND_LINE = "SECRETWORD " * 363 + "last"
_BOUND_SOURCE = f"# T\n\nintro\n\n## H\n\n{_BOUND_LINE}\n\nend\n"


@pytest.mark.parametrize(
    ("override", "error"),
    [
        ({"ingest_max_text_bytes": 1024}, f"document exceeds ingest bound: text_bytes {len(_BOUND_SOURCE)} > 1024"),
        ({"ingest_max_text_line_chars": 256}, "document exceeds ingest bound: text_line_chars 3997 > 256"),
        ({"ingest_max_doc_pages": 1}, "document exceeds ingest bound: pages 2 > 1"),
        ({"ingest_max_doc_chunks": 4}, "document exceeds ingest bound: chunks 5 > 4"),
        ({"embed_max_input_chars": 1000}, r"embed input exceeds bound: 1 input\(s\) over 1000 chars \(largest 35\d\d\)"),
    ],
)
def test_each_bound_refuses_a_text_document_whole_with_counts_only(tmp_path, monkeypatch, override, error):
    import re

    _worker_settings(monkeypatch, **override)
    path = _write(tmp_path, "SITE-BOUND-1.md", _BOUND_SOURCE)
    record, _, chunks, vectors, _ = run_ingest._parse_one(_task(path, tmp_path))
    assert (record.status, chunks, vectors) == ("error", [], [])
    assert record.error == error or re.fullmatch(error, record.error), record.error
    assert "SECRETWORD" not in record.error and record.error_type in ("DocumentTooLarge", "EmbedInputTooLarge")
    _worker_settings(monkeypatch)
    assert run_ingest._parse_one(_task(path, tmp_path))[0].status == "pending", "inside the default bounds"


def test_the_pdf_size_bound_is_not_the_text_size_bound(tmp_path, monkeypatch):
    _worker_settings(monkeypatch, ingest_max_pdf_bytes=10)
    record = run_ingest._parse_one(_task(_write(tmp_path, "SITE-SMALL-1.md", "# T\n\nbody text\n"), tmp_path))[0]
    assert record.status == "pending"


@pytest.mark.parametrize(
    ("raw", "error_type", "error"),
    [
        (b"# T\n\nSECRET \xff\xfe\n", "TextDocumentNotUtf8", "text_not_utf8: text document is not valid UTF-8; document refused"),
        (b"# T\n\n## Notices\n\nSECRET\n", "TextHeadingSkipped", (
            "text_heading_skipped: 1 heading(s) have a name ingest skips "
            "(ending in notices, trademarks, reader's comments, bibliography, copyright or index, or exactly contents, "
            "figures, tables or summary of changes); rename them; document refused"
        )),
        (b"\xef\xbb\xbf \n\n", "", "document produced zero chunks"),
    ],
    ids=["not-utf8", "skipped-heading", "no-text"],
)
def test_a_refused_text_document_is_one_fixed_error_record_without_its_text(tmp_path, monkeypatch, raw, error_type, error):
    _worker_settings(monkeypatch)
    path = tmp_path / "SITE-REFUSED-1.md"
    path.write_bytes(raw)
    record, _, chunks, _, _ = run_ingest._parse_one(_task(path, tmp_path))
    if error_type:
        assert (record.status, record.error_type, record.error) == ("error", error_type, error)
    else:
        assert (record.status, record.chunks, chunks) == ("pending", 0, []), "an empty document is the run's empty outcome"
    assert "SECRET" not in (record.error or "")


# ------------------------------------------------------------- discovery ---


def test_the_walk_takes_text_documents_only_by_the_suffixes_it_is_given(tmp_path):
    from mainframe_rag.config import Settings
    from mainframe_rag.ingest.corpus_scan import scan_corpus, text_suffixes

    for name in ("b.pdf", "a.md", "c.txt", "D.MD", "E.TXT", "f.markdown", "g.rst", "h.docx", "i.md.bak", "md"):
        _write(tmp_path, name, "x")
    (tmp_path / ".git").mkdir()
    _write(tmp_path / ".git", "hidden.md", "x")
    (tmp_path / "sub").mkdir()
    _write(tmp_path / "sub", "z.md", "x")

    def names(**switches: bool) -> list[str]:
        settings = Settings(_env_file=None, **switches)
        return [Path(p).name for p, _ in scan_corpus(tmp_path, text=run_ingest._walked_text(settings)).entries]

    assert names(ingest_text_md_enabled=False) == ["b.pdf"] == [p.name for p in walk_pdfs(tmp_path)]
    assert names() == ["D.MD", "a.md", "b.pdf", "z.md"], "the default takes Markdown"
    assert names(ingest_text_txt_enabled=True) == ["D.MD", "E.TXT", "a.md", "b.pdf", "c.txt", "z.md"]
    assert names(ingest_text_md_enabled=False, ingest_text_txt_enabled=True) == ["E.TXT", "b.pdf", "c.txt"]
    assert text_suffixes(markdown=True, plain=True) == (".md", ".txt")
    assert walk_documents(tmp_path) == walk_pdfs(tmp_path)
    assert [is_text_document(Path(n)) for n in ("a.md", "A.TXT", "a.pdf", "a.markdown", "md")] == [True, True, False, False, False]
    with pytest.raises(ValueError, match="not a text document suffix"):
        walk_documents(tmp_path, (".rst",))


# ----------------------------------------------- the read-only site check ---


def _stored_points(path: Path, root: Path) -> list[tuple[str, dict]]:
    """What a build stores for this file: the parse worker's chunks through the payload mapping."""
    from mainframe_rag.ingest.payload import point_payload

    _, parsed, chunks, _, _ = run_ingest._parse_one(_task(path, root))
    return [(c.chunk_id, point_payload(parsed, c, "rules-at-build")) for c in chunks]


def _site_copy(tmp_path: Path, monkeypatch) -> tuple[Path, list[tuple[str, dict]]]:
    _worker_settings(monkeypatch)
    layout = tmp_path / "corpus" / "site" / "procedures" / "2026"
    layout.mkdir(parents=True)
    stored = _stored_points(_write(layout, f"{STEM}.md", _hebrew_markdown()), tmp_path / "corpus")
    # The operator checks a copy of the file from anywhere: the labels come from the store.
    return _write(tmp_path, f"{STEM}.md", _hebrew_markdown()), stored


def test_the_site_check_passes_on_what_a_build_stored_and_its_receipt_holds_no_text(tmp_path, monkeypatch):
    import json

    from mainframe_rag.tools import text_check

    copy, stored = _site_copy(tmp_path, monkeypatch)
    receipt = text_check.check_stored(copy.read_bytes(), copy, stored)
    source_lines = [line for line in _hebrew_markdown().split("\n") if line.strip()]
    headings = [line for line in source_lines if line.startswith("#")]
    hebrew = [line for line in source_lines if any("א" <= ch <= "ת" for ch in line)]
    assert receipt == {
        "check": "text_document_stored", "result": "pass", "doc_id": STEM,
        "source_sha256": stored[0][1]["sha256"],
        "rules_version": receipt["rules_version"], "stored_rules_versions": ["rules-at-build"],
        "chunks_stored": 4, "chunks_expected": 4, "chunk_ids_matching": 4, "chunk_texts_equal": 4,
        "source_rev_matching": 4,
        "source_lines": len(source_lines), "source_lines_stored": len(source_lines) - len(headings),
        "source_lines_stored_in_declared_form": len(headings), "source_lines_not_stored": 0,
        "source_lines_longer_than_a_chunk": 0,
        "right_to_left_lines": len(hebrew), "right_to_left_lines_stored": len(hebrew),
    }
    # 28 lines: 5 headings, 2 fence lines, 4 cards (one with a Hebrew comment), 4 table rows
    # (one a rule of dashes), 13 lines of prose and list.
    assert (len(source_lines), len(headings), len(hebrew)) == (28, 5, 22)
    printed = json.dumps(receipt, ensure_ascii=False)
    assert not any(line in printed for line in (*HEBREW_LINES, TITLE, H_PREP, H_RUN))


def test_the_site_check_fails_on_stored_text_that_is_not_the_source(tmp_path, monkeypatch):
    """A stored line in visual order, a dropped mark and a lost chunk are each a failure."""
    from mainframe_rag.tools import text_check

    copy, stored = _site_copy(tmp_path, monkeypatch)
    line = MIXED[1]
    reordered = [(pid, {**p, "text": p["text"].replace(line, " ".join(reversed(line.split())))}) for pid, p in stored]
    receipt = text_check.check_stored(copy.read_bytes(), copy, reordered)
    assert (receipt["result"], receipt["chunk_texts_equal"], receipt["source_lines_not_stored"]) == ("fail", 3, 1)
    assert receipt["right_to_left_lines_stored"] == receipt["right_to_left_lines"] - 1

    unmarked = [(pid, {**p, "text": p["text"].replace(LRM, "")}) for pid, p in stored]
    receipt = text_check.check_stored(copy.read_bytes(), copy, unmarked)
    assert (receipt["result"], receipt["chunk_texts_equal"], receipt["source_lines_not_stored"]) == ("fail", 3, 1)

    receipt = text_check.check_stored(copy.read_bytes(), copy, stored[:-1])
    assert (receipt["result"], receipt["chunks_stored"], receipt["chunks_expected"]) == ("fail", 3, 4)
    assert receipt["source_lines_not_stored"] == 2

    assert text_check.check_stored(copy.read_bytes(), copy, [])["result"] == "not_stored"
    edited = _write(tmp_path, f"{STEM}.md", _hebrew_markdown() + "\none more line\n")
    receipt = text_check.check_stored(edited.read_bytes(), edited, stored)
    assert (receipt["result"], receipt["source_lines_not_stored"]) == ("other_revision", 1)
    assert "chunks_expected" not in receipt


def test_the_site_check_counts_declared_changes_apart_and_skips_lines_longer_than_a_chunk(tmp_path, monkeypatch):
    from mainframe_rag.tools import text_check

    _worker_settings(monkeypatch)
    long_line = " ".join(f"word{i}" for i in range(700))
    source = f"\N{ZERO WIDTH NO-BREAK SPACE}# T\n\n## H ##\n\nkept {LRM}mark{LRM}\n\nzero\N{ZERO WIDTH SPACE}width and \N{RIGHT-TO-LEFT OVERRIDE}override\N{POP DIRECTIONAL FORMATTING}\n\n\N{ZERO WIDTH SPACE}\n\n{long_line}\n"
    path = _write(tmp_path, "SITE-DECLARED-1.md", source)
    receipt = text_check.check_stored(path.read_bytes(), path, _stored_points(path, tmp_path))
    assert {k: receipt[k] for k in receipt if k.startswith("source_lines") or k == "result"} == {
        "result": "pass", "source_lines": 6, "source_lines_stored": 1,
        "source_lines_stored_in_declared_form": 4, "source_lines_not_stored": 0,
        "source_lines_longer_than_a_chunk": 1,
    }


class _Terms:
    """Stands in for the sparse model: one index per lower-cased word."""

    def __init__(self) -> None:
        self.words: dict[str, int] = {}

    def _vector(self, text: str):
        from types import SimpleNamespace

        return SimpleNamespace(indices=[self.words.setdefault(w, len(self.words)) for w in text.lower().split()])

    def embed(self, texts):
        return [self._vector(t) for t in texts]

    def query_embed(self, texts):
        return [self._vector(t) for t in texts]


def test_the_site_check_command_reads_only_and_prints_one_receipt_line(tmp_path, monkeypatch, capsys):
    import json
    from types import SimpleNamespace

    from mainframe_rag.tools import text_check

    copy, stored = _site_copy(tmp_path, monkeypatch)
    calls: list[tuple] = []

    class ReadOnly:
        def scroll(self, collection, *, scroll_filter, limit, offset, with_vectors, with_payload):
            calls.append((collection, scroll_filter.must[0].key, scroll_filter.must[0].match.value, with_vectors, offset))
            page = stored[:2] if offset is None else stored[2:]
            return [SimpleNamespace(id=pid, payload=p) for pid, p in page], (None if offset else "next")

    settings = SimpleNamespace(qdrant_collection="mainframe_manuals")
    monkeypatch.setattr(text_check, "_client_and_settings", lambda: (ReadOnly(), settings))
    monkeypatch.setattr(text_check, "_sparse_model", lambda s: _Terms())
    questions = _write(tmp_path, "questions.txt", "WKBKUP01 מתוך איזו ספרייה\n\nשאלה אחרת לגמרי\n")
    receipt = text_check.run(copy, questions=questions)
    assert (receipt["result"], receipt["collection"], receipt["chunks_stored"]) == ("pass", "mainframe_manuals", 4)
    assert {k: receipt[k] for k in ("questions", "questions_with_no_term_in_document", "query_terms", "query_terms_in_document")} == {
        "questions": 2, "questions_with_no_term_in_document": 1, "query_terms": 7, "query_terms_in_document": 2,
    }
    assert calls == [("mainframe_manuals", "doc_id", STEM, False, None), ("mainframe_manuals", "doc_id", STEM, False, "next")]

    assert text_check.main(["stored", str(copy), "--questions", str(questions)]) == 0
    out = capsys.readouterr().out
    assert json.loads(out) == receipt and out.count("\n") == 1
    # Inside a pod the document comes over standard input: its name is given, no copy is made.
    import io

    monkeypatch.setattr("sys.stdin", SimpleNamespace(buffer=io.BytesIO(copy.read_bytes())))
    assert text_check.main(["stored", "-", "--name", f"corpus/site/{STEM}.md", "--questions", str(questions)]) == 0
    assert json.loads(capsys.readouterr().out) == receipt
    assert text_check.main(["stored", "-"]) == 2
    assert capsys.readouterr().err == "text_check: refused: standard input needs --name, the file's corpus name\n"
    stored[0][1]["text"] += " x"
    assert text_check.main(["stored", str(copy)]) == 1
    assert json.loads(capsys.readouterr().out)["result"] == "fail"


@pytest.mark.parametrize(
    ("name", "body", "connect_fails", "message"),
    [
        ("SITE-X-1.pdf", b"%PDF-", False, "the file is not a text document (.md or .txt)"),
        ("SITE-ABSENT-1.md", None, False, "the file cannot be read"),
        ("SITE-X-1.md", b"SECRET \xff", False, "text_not_utf8: text document is not valid UTF-8; document refused"),
        ("SITE-X-1.md", b"# T\n\nSECRET\n", True, "the collection could not be read"),
    ],
)
def test_the_site_check_refuses_with_fixed_messages(tmp_path, capsys, monkeypatch, name, body, connect_fails, message):
    from types import SimpleNamespace

    from mainframe_rag.tools import text_check

    path = tmp_path / name
    if body is not None:
        path.write_bytes(body)

    class Store:
        def scroll(self, *args, **kwargs):
            if connect_fails:
                raise ConnectionError("https://qdrant.internal:6333 SECRET-UPSTREAM")
            return [], None

    monkeypatch.setattr(text_check, "_client_and_settings", lambda: (Store(), SimpleNamespace(qdrant_collection="c")))
    # plan reports a file that is not UTF-8 on its own line instead (the plan check's test).
    plan_refuses = not connect_fails and not message.startswith("text_not_utf8")
    for command in (["stored", str(path)], *([["plan", str(path)]] if plan_refuses else [])):
        assert text_check.main(command) == 2
        captured = capsys.readouterr()
        assert captured.err == f"text_check: refused: {message}\n" and captured.out == ""


def test_the_site_check_finds_a_line_the_chunker_cut_a_long_paragraph_through(tmp_path, monkeypatch):
    """A list longer than one chunk, written without blank lines, is cut by length: a line
    may end one chunk and begin the next. The check still finds every line."""
    from mainframe_rag.tools import text_check

    _worker_settings(monkeypatch)
    listing = [f"{n}. {_HE[n % len(_HE)]} {_EN[n % len(_EN)]} step {n} of the long procedure {_HE[(n * 3) % len(_HE)]}" for n in range(1, 161)]
    assert len("\n".join(listing)) > 2 * SECTION_MAX_CHARS
    path = _write(tmp_path, "SITE-LONG-LIST-1.md", "# T\n\n## Steps\n\n" + "\n".join(listing) + "\n\nend\n")
    stored = _stored_points(path, tmp_path)
    assert len(stored) >= 3 and any(not body["text"].endswith(tuple(listing)) for _, body in stored)
    receipt = text_check.check_stored(path.read_bytes(), path, stored)
    assert (receipt["result"], receipt["source_lines"], receipt["source_lines_not_stored"]) == ("pass", 163, 0)
    assert text_check.check_stored(path.read_bytes(), path, [stored[0], *stored[2:]])["source_lines_not_stored"] > 0


def test_the_plan_check_reports_what_ingest_would_store_or_refuse_without_the_text(tmp_path, monkeypatch, capsys):
    import json

    from mainframe_rag.tools import text_check

    monkeypatch.setenv("INGEST_MAX_TEXT_LINE_CHARS", "300")
    good = _write(tmp_path, f"{STEM}.md", _hebrew_markdown())
    listing = _write(tmp_path, "SITE-LISTING-2.txt", "SYS1.PROCLIB  VOL001  3390\n")
    secret = _write(tmp_path, "SITE-LOGON-1.md", "# Logon\n\n## Batch\n\nline\n//S1 EXEC PGM=X,PARM='PASSWORD=HUNTER22'\nPASSWORD=&PW is a variable\n\napi_key: ABCDEF123456\n")
    refused = {
        "README.md": ("# T\n\nbody\n", "text_doc_id_refused"),
        "SITE-SKIP-1.md": ("# T\n\n## Index\n\nbody\n", "text_heading_skipped"),
        "SITE-LONG-1.md": ("# T\n\n" + "x" * 301 + "\n", "over_bound_text_line_chars"),
        "SITE-EMPTY-1.md": ("\n \n", "no_text"),
    }
    legacy = tmp_path / "SITE-CP1255-1.md"
    legacy.write_bytes("# T\n\nשלום\n".encode("cp1255"))
    refused["SITE-CP1255-1.md"] = ("", "text_not_utf8")
    paths = [good, listing, secret, legacy, *(_write(tmp_path, name, body) for name, (body, _) in refused.items() if body)]
    assert text_check.main(["plan", *map(str, paths)]) == 1
    out = capsys.readouterr().out
    receipts = {r["doc_id"]: r for r in map(json.loads, out.splitlines())}
    assert len(out.splitlines()) == len(paths), "one line per file, a file that is not UTF-8 included"
    assert len(receipts) == 8 and not any(line in out for line in (*HEBREW_LINES, TITLE, "HUNTER22", "ABCDEF123456", "PROCLIB"))
    assert {k: receipts[STEM][k] for k in ("result", "pages", "outline_entries", "chunks", "secret_like_lines", "title_is_doc_id")} == {
        "result": "ok", "pages": 4, "outline_entries": 4, "chunks": 4, "secret_like_lines": [], "title_is_doc_id": False,
    }
    assert (receipts["SITE-LISTING-2"]["result"], receipts["SITE-LISTING-2"]["title_is_doc_id"]) == ("ok", True)
    assert (receipts["SITE-LOGON-1"]["result"], receipts["SITE-LOGON-1"]["secret_like_lines"]) == ("review_secret_like_lines", [6, 9])
    assert {r["doc_id"]: r.get("refusal") for r in receipts.values() if r["result"] == "refused"} == {
        Path(name).stem: code for name, (_, code) in refused.items()
    }
    assert text_check.main(["plan", str(good), str(listing)]) == 0


# ------------------------------------------------------------ citations ---


def _cites(path: Path) -> list[str]:
    from mainframe_rag.ingest.payload import point_payload
    from mainframe_rag.retrieve.query import format_citation

    text = read_text_document(path)
    payloads = [point_payload(text.parsed, c, "v") for c in make_chunks(text.parsed, list(text.page_texts), None)]
    return [
        format_citation(p["doc_id"], p["title"], p["heading_path"], p["page_label"], p["page_start"], p["page_end"])
        for p in payloads
    ]


def test_a_hebrew_document_is_cited_in_the_contract_shape_and_the_cite_is_accepted(tmp_path):
    from mainframe_rag.agent.cites import extract_body_and_citations, is_citation_shaped

    cites = _cites(_write(tmp_path, f"{STEM}.md", _hebrew_markdown()))
    assert cites == [
        f"{STEM} {TITLE}, {H_PREP}, p. PDF 1",
        f"{STEM} {TITLE}, {H_RUN}, p. PDF 2",
        f"{STEM} {TITLE}, {H_RUN} > {H_CHECK}, p. PDF 3",
        f"{STEM} {TITLE}, {H_FAIL}, p. PDF 4",
    ]
    for cite in cites:
        assert is_citation_shaped(cite) and is_citation_shaped(cite, {STEM})
    answer = "תשובה קצרה.\n\nCitations:\n" + "\n".join(f"- {cite}" for cite in cites)
    body, found = extract_body_and_citations(answer, {STEM}, set(cites))
    assert (body.strip(), found) == ("תשובה קצרה.", cites)


@pytest.mark.parametrize(
    ("title", "heading", "cite"),
    [
        ("גיבוי, שחזור ובדיקה", "שלבים, לפי הסדר", "SITE-CITE-1 גיבוי, שחזור ובדיקה, שלבים, לפי הסדר, p. PDF 2"),
        ("נוהל גיבוי p. 12", "ראה pp. 3-4 בנספח", "SITE-CITE-1 נוהל גיבוי, ראה בנספח, p. PDF 2"),
        ("נוהל לפי SA22-7592-05", "ראה GC28-1234", "SITE-CITE-1 נוהל לפי, ראה, p. PDF 2"),
        (f"פקודת {LRM}D A,L{LRM} במסוף", f"שלב {RLM}1{RLM}", "SITE-CITE-1 פקודת D A,L במסוף, שלב 1, p. PDF 2"),
    ],
    ids=["commas", "page-marks", "form-numbers", "direction-marks"],
)
def test_a_title_or_heading_the_cite_cannot_carry_is_cleaned_at_serving_as_for_a_pdf(tmp_path, title, heading, cite):
    """Stored title and heading are the author's words. The serving rule that bounds a
    PDF's metadata gives one line, one document id and one page designation here too."""
    from mainframe_rag.agent.cites import is_citation_shaped

    path = _write(tmp_path, "SITE-CITE-1.md", f"# {title}\n\nintro\n\n## {heading}\n\nbody\n")
    text = read_text_document(path)
    assert (text.parsed.title, text.parsed.toc) == (title, ((2, heading, 2),))
    assert "\n".join(text.page_texts) == f"{title}\n\nintro\n\n{heading}\n\nbody"
    cites = _cites(path)
    assert cites[1] == cite and all(is_citation_shaped(c) for c in cites)


# ------------------------------------------------------ header block fields ---
#
# The unified form's header block, as the Word migration tool documents it (its install and
# operations section, "The unified form"), written here from that text and never imported:
#
#   # <title>
#   Document: <doc id>   Kind: <kind>   Area: <area>
#   Audience: <who>   Owner: <named person or team>   Status: <status>
#   Reviewed: <date>   Review by: <date>   Source: <file name>, sha256 <hex>, migrated <date>
#   English title: <one line>
#   English summary: <one line>
#
# The values stored are those of Kind, Area, Audience, Owner, Status, Reviewed, Review by and
# Source, all or none, and of each English line the block holds (docs/ingest.md section 2,
# "Header block fields").

HDR_STEM = "SITE-HDR-GIBUY-20261208"
HDR_TITLE = "Weekly backup of the orders database"
SOURCE_SHA = "0123456789abcdef" * 4
HDR_FIELDS = ("header_kind", "header_area", "header_audience", "header_owner", "header_status",
              "header_reviewed", "header_review_by", "header_source")
HDR_DEFAULTS = {
    "kind": "procedure", "area": "storage", "audience": "operators", "owner": "night shift",
    "status": "current", "reviewed": "2026-11-30", "review_by": "2027-05-30",
    "source": f"gibuy-shvui.docx, sha256 {SOURCE_SHA}, migrated 2026-12-08",
}
HDR_BODY = [
    "English title: Weekly backup of the orders database",
    "English summary: Stop the region, run the backup job, check the return code.",
    "Property subject: backup",
    "Header: Operations procedures",
    "",
    "## Preparation",
    "",
    "Check that no user is logged on to the system before the backup starts.",
    "",
    "## Backup steps",
    "",
    "1. Stop the region CICSPRD1 with CEMT P SHUT.",
    "",
    "2. Run the job WKBKUP01 from PROD.JCLLIB.WEEKLY and wait for it to end.",
    "",
    "### After the run",
    "",
    "Check that the return code is 0 and record the end time in the shift log.",
]
HDR_ENGLISH = ("header_english_title", "header_english_summary")
# The default Source value, read from the right as the tool documents it.
SOURCE_SPLIT = {"header_source_file": "gibuy-shvui.docx", "header_source_sha256": SOURCE_SHA,
                "header_migrated": "2026-12-08"}
HDR_SPLIT = tuple(SOURCE_SPLIT)
ENGLISH_VALUES = dict(zip(HDR_ENGLISH, (HDR_BODY[0].removeprefix("English title: "),
                                        HDR_BODY[1].removeprefix("English summary: ")), strict=True))
ZWSP = "\N{ZERO WIDTH SPACE}"
BOM = "\N{ZERO WIDTH NO-BREAK SPACE}"
NBSP = "\N{NO-BREAK SPACE}"


def _field_lines(doc_id: str = HDR_STEM, **values: str) -> list[str]:
    v = {**HDR_DEFAULTS, **values}
    return [
        f"Document: {doc_id}   Kind: {v['kind']}   Area: {v['area']}",
        f"Audience: {v['audience']}   Owner: {v['owner']}   Status: {v['status']}",
        f"Reviewed: {v['reviewed']}   Review by: {v['review_by']}   Source: {v['source']}",
    ]


def _expected_fields(**values: str) -> dict[str, str]:
    v = {**HDR_DEFAULTS, **values}
    return dict(zip(HDR_FIELDS, (v["kind"], v["area"], v["audience"], v["owner"], v["status"],
                                 v["reviewed"], v["review_by"], v["source"]), strict=True))


def _unified_text(head: list[str] | None = None, **values: str) -> str:
    """A document in the tool's form; `head` replaces the title line and the field lines."""
    lines = head if head is not None else [f"# {HDR_TITLE}", *_field_lines(**values)]
    return "\n".join([*lines, *HDR_BODY]) + "\n"


def _payloads(path: Path) -> list[dict]:
    from mainframe_rag.ingest.payload import point_payload

    text = read_text_document(path)
    return [point_payload(text.parsed, c, "v") for c in make_chunks(text.parsed, list(text.page_texts), None)]


def _header_keys(payloads: list[dict]) -> set[str]:
    return {key for payload in payloads for key in payload if key.startswith("header_")}


def test_a_header_block_in_the_tool_form_is_stored_on_every_chunk_as_its_fields(tmp_path):
    path = _write(tmp_path, f"{HDR_STEM}.md", _unified_text())
    payloads = _payloads(path)
    assert len(payloads) >= 3, "several chunks, each carries the fields"
    for payload in payloads:
        assert {k: payload[k] for k in HDR_FIELDS} == _expected_fields()
        assert {k: payload[k] for k in HDR_ENGLISH} == ENGLISH_VALUES
        assert {k: payload[k] for k in HDR_SPLIT} == SOURCE_SPLIT
        assert _header_keys([payload]) == {*HDR_FIELDS, *HDR_SPLIT, *HDR_ENGLISH}
        assert payload["text_kind"] == "markdown"
    # The header lines stay stored as text, as written: no line disappears from a chunk.
    stored_lines = {line for payload in payloads for line in payload["text"].split("\n")}
    assert set(_field_lines()) <= stored_lines
    assert set(HDR_BODY[:4]) <= stored_lines


# The chunk ids of `_unified_text()` and the sha256 of its chunk texts joined by NUL, as
# the reader stored them before header fields existed (computed once on that reader). Header
# recognition must not move a key or a stored character.
BASE_CHUNK_IDS = [
    "433dfc6c-0991-5cf2-8c12-8281ca5c4ccf",
    "4b246b6b-5b62-5b7f-8e9a-9cc67156a8dc",
    "82eb8150-fc55-56b9-9284-4093b911e7b6",
    "57e53db5-263c-5ded-92e8-1decab413ca1",
]
BASE_TEXTS_SHA256 = "72a1566e840c51b387f1467b0c5de874b842b1d96347fe703be38f9dc3c8cd92"


def test_header_fields_never_move_a_chunk_key_a_stored_character_or_the_revision(tmp_path, monkeypatch):
    import hashlib

    from mainframe_rag.ingest import text_doc

    path = _write(tmp_path, f"{HDR_STEM}.md", _unified_text())
    text = read_text_document(path)
    assert dict(text.parsed.header_fields) == {**_expected_fields(), **SOURCE_SPLIT, **ENGLISH_VALUES}
    chunks = make_chunks(text.parsed, list(text.page_texts), None)
    assert [c.chunk_id for c in chunks] == BASE_CHUNK_IDS
    assert hashlib.sha256("\0".join(c.text for c in chunks).encode("utf-8")).hexdigest() == BASE_TEXTS_SHA256
    monkeypatch.setattr(text_doc, "header_fields", lambda lines: ())
    unread = read_text_document(path)
    assert unread.parsed.header_fields == ()
    assert parsed_source_rev(unread.parsed) == parsed_source_rev(text.parsed)
    assert unread.page_texts == text.page_texts and unread.parsed.toc == text.parsed.toc
    assert [c.chunk_id for c in make_chunks(unread.parsed, list(unread.page_texts), None)] == BASE_CHUNK_IDS


@pytest.mark.parametrize(
    ("values", "stored"),
    [
        pytest.param({}, {}, id="latin"),
        pytest.param({"area": "אחסון", "audience": "מפעילי לילה", "owner": "צוות תפעול מרכזי"},
                     {}, id="hebrew"),
        pytest.param({"area": "אחסון DASD", "owner": "צוות z/OS לילה", "audience": "מפעילים ו-SYSPROG"},
                     {}, id="mixed-direction"),
        pytest.param({"kind": "not stated", "area": "not stated", "audience": "not stated", "owner": "not stated",
                      "status": "not stated", "reviewed": "not stated", "review_by": "not stated"},
                     {}, id="not-stated-as-written"),
        pytest.param({"area": "#ops"}, {}, id="number-sign"),
        pytest.param({"area": "```jcl"}, {}, id="three-backticks"),
        pytest.param({"area": "~~~ end"}, {}, id="three-tildes"),
        pytest.param({"area": "> quote"}, {}, id="greater-than"),
        pytest.param({"area": "| a \\| b"}, {}, id="vertical-bar"),
        pytest.param({"area": "\\# x", "owner": "\\\\server\\share"}, {}, id="backslash"),
        pytest.param({"owner": "ops: night shift", "audience": "a:b"}, {}, id="colon"),
        pytest.param({"status": "current  "}, {"header_status": "current"}, id="blanks-at-the-line-end-ignored"),
        pytest.param({"area": "storage \t"}, {"header_area": "storage"}, id="blank-and-tab-at-the-line-end-ignored"),
        pytest.param({"owner": f"{NBSP}night shift"}, {}, id="no-break-space-kept-as-written"),
        pytest.param({"kind": "נוהל", "status": "superseded since 2026-11"}, {}, id="kind-and-status-free-strings"),
        pytest.param({"kind": "Runbook", "status": "draft"}, {}, id="kind-and-status-outside-the-tool-lists"),
        pytest.param({"doc_id": "SITE-ANOTHER-DOC-1"}, {}, id="document-value-not-compared-with-the-file-name"),
        pytest.param({"owner": f"night{ZWSP}shift"}, {"header_owner": "nightshift"}, id="sanitised-like-any-line"),
        pytest.param({"owner": f"{RLM}צוות{RLM} A"}, {}, id="direction-mark-kept"),
        pytest.param({"source": "a   b.docx, sha256 x, migrated not stated"}, {}, id="source-is-the-rest-of-its-line"),
        pytest.param({"area": "x" * 512, "source": "y" * 512}, {}, id="at-the-length-bound"),
        pytest.param({"reviewed": "r" * 512, "review_by": "b" * 512, "source": "s" * 512}, {}, id="longest-field-line"),
    ],
)
def test_the_tool_form_contract_literals_are_stored_as_written(tmp_path, values, stored):
    path = _write(tmp_path, f"{HDR_STEM}.md", _unified_text(**values))
    expected = {**_expected_fields(**values), **stored}
    payloads = _payloads(path)
    assert payloads and all({k: p[k] for k in HDR_FIELDS} == expected for p in payloads)


_LINES = _field_lines()
_ABSENT = [
    pytest.param("md", "\n".join([f"# {HDR_TITLE}", *HDR_BODY]) + "\n", id="no-block"),
    pytest.param("md", _unified_text([f"# {HDR_TITLE}", _LINES[0], _LINES[2]]), id="partial-block"),
    pytest.param("md", _unified_text([f"# {HDR_TITLE}", _LINES[0]]), id="one-line-only"),
    pytest.param("md", _unified_text([f"# {HDR_TITLE}", _LINES[0], "Classification: internal", *_LINES[1:]]),
                 id="unknown-line-inside"),
    pytest.param("md", _unified_text([f"# {HDR_TITLE}", _LINES[0] + "   Team: z", *_LINES[1:]]),
                 id="unknown-label-in-a-line"),
    pytest.param("md", _unified_text([f"# {HDR_TITLE}", _LINES[0], _LINES[0], *_LINES[1:]]), id="duplicated-line"),
    pytest.param("md", _unified_text([f"# {HDR_TITLE}", _LINES[1], _LINES[0], _LINES[2]]), id="lines-out-of-order"),
    pytest.param("md", _unified_text([f"# {HDR_TITLE}", f"Kind: procedure   Document: {HDR_STEM}   Area: storage",
                                      *_LINES[1:]]), id="labels-out-of-order"),
    pytest.param("md", _unified_text(owner=""), id="empty-value"),
    pytest.param("md", _unified_text(owner="   "), id="blank-value"),
    pytest.param("md", _unified_text(owner="  night shift"), id="blank-at-the-start-of-a-value"),
    pytest.param("md", _unified_text(owner="night shift  "), id="blank-at-the-end-of-a-value"),
    pytest.param("md", _unified_text(owner="night shift\t"), id="tab-at-the-end-of-a-value"),
    pytest.param("md", _unified_text(owner=NBSP), id="no-break-space-value"),
    pytest.param("md", _unified_text(owner=f"{NBSP}\N{NARROW NO-BREAK SPACE}\N{FIGURE SPACE} "),
                 id="no-break-spaces-value"),
    pytest.param("md", _unified_text(owner=RLM), id="direction-mark-only-value"),
    pytest.param("md", _unified_text(doc_id=""), id="empty-document-value"),
    pytest.param("md", _unified_text(owner="night   shift"), id="three-blanks-inside-a-value"),
    pytest.param("md", _unified_text([f"# {HDR_TITLE}", *(line.replace("   ", "  ") for line in _LINES)]),
                 id="two-blank-separator"),
    pytest.param("md", _unified_text([f"# {HDR_TITLE}", *(line.replace("   ", "\t") for line in _LINES)]),
                 id="tab-separator"),
    pytest.param("md", _unified_text([f"# {HDR_TITLE}", *(line.replace("   ", "    ") for line in _LINES)]),
                 id="four-blank-separator"),
    pytest.param("md", _unified_text([f"# {HDR_TITLE}", _LINES[0].replace("   Kind", "    Kind"), *_LINES[1:]]),
                 id="four-blanks-once"),
    pytest.param("md", _unified_text([f"# {HDR_TITLE}", *(line.replace(": ", ":  ", 1) for line in _LINES)]),
                 id="two-blanks-after-a-colon"),
    pytest.param("md", _unified_text([f"# {HDR_TITLE}", *(line.replace(": ", ":", 1) for line in _LINES)]),
                 id="no-blank-after-a-colon"),
    pytest.param("md", _unified_text([f"# {HDR_TITLE}", *(line.lower() for line in _LINES)]), id="lower-case-labels"),
    pytest.param("md", _unified_text([f"# {HDR_TITLE}", *(line.replace(": ", " - ") for line in _LINES)]),
                 id="hand-written-near-form"),
    pytest.param("md", _unified_text([f"# {HDR_TITLE}", "", *_LINES]), id="blank-line-after-the-title"),
    pytest.param("md", _unified_text([f"# {HDR_TITLE}", "Intro paragraph.", *_LINES]), id="text-before-the-block"),
    pytest.param("md", _unified_text([*_LINES, f"# {HDR_TITLE}"]), id="block-before-the-title"),
    pytest.param("md", _unified_text(list(_LINES)), id="no-title-line"),
    pytest.param("md", _unified_text([f"## {HDR_TITLE}", *_LINES]), id="level-2-title"),
    pytest.param("md", _unified_text(["---", "owner: x", "---", f"# {HDR_TITLE}", *_LINES]), id="front-matter-first"),
    pytest.param("md", _unified_text([f"# {HDR_TITLE}", RLM + _LINES[0], *_LINES[1:]]), id="direction-mark-first"),
    pytest.param("md", _unified_text(area="x" * 513), id="value-over-the-bound"),
    pytest.param("md", _unified_text(source="y" * 513), id="source-over-the-bound"),
    pytest.param("md", _unified_text([f"# {HDR_TITLE}", *_LINES, "Classification: internal"]),
                 id="unknown-line-under-the-field-lines"),
    pytest.param("md", _unified_text([f"# {HDR_TITLE}", *_LINES, _field_lines(status="superseded")[1]]),
                 id="field-line-repeated-under-the-field-lines"),
    pytest.param("md", _unified_text([f"# {HDR_TITLE}", *_LINES, HDR_BODY[1]]), id="english-lines-out-of-order"),
    pytest.param("md", _unified_text([f"# {HDR_TITLE}", *_LINES, HDR_BODY[0]]), id="english-title-twice"),
    pytest.param("txt", _unified_text(), id="plain-text-file"),
]


@pytest.mark.parametrize(("suffix", "text"), _ABSENT)
def test_any_other_head_stores_no_header_field_and_the_document_as_before(tmp_path, monkeypatch, suffix, text):
    """The fields are absent, never empty or null, and the document is read and stored exactly
    as it is with no recognition at all."""
    from mainframe_rag.ingest import text_doc

    path = _write(tmp_path, f"{HDR_STEM}.{suffix}", text)
    payloads = _payloads(path)
    assert payloads, "the document is stored"
    assert _header_keys(payloads) == set()
    assert {p["text_kind"] for p in payloads} == {"markdown" if suffix == "md" else "plain_text"}
    assert read_text_document(path).parsed.header_fields == ()
    monkeypatch.setattr(text_doc, "header_fields", lambda lines: ())
    assert _payloads(path) == payloads


@pytest.mark.parametrize(
    ("tail", "english"),
    [
        pytest.param(["", "## Preparation", "", "Body text."], {}, id="no-english-or-carried-lines"),
        pytest.param([], {}, id="the-block-ends-the-file"),
        pytest.param(["English summary: x", "Footer: page", "Property title: y", "Header: z", "", "Body."],
                     {"header_english_summary": "x"}, id="optional-lines-in-the-tool-order"),
        pytest.param(["English title: Backup", "", "Body."], {"header_english_title": "Backup"}, id="title-only"),
        pytest.param(["Version: 3.2 גרסה", "English title: Backup", "", "Body."],
                     {"header_version": "3.2 גרסה", "header_english_title": "Backup"}, id="version-before-english"),
    ],
)
def test_the_lines_under_the_field_lines_are_optional(tmp_path, tail, english):
    text = "\n".join([f"# {HDR_TITLE}", *_LINES, *tail]) + "\n"
    parsed = read_text_document(_write(tmp_path, f"{HDR_STEM}.md", text)).parsed
    assert dict(parsed.header_fields) == {**_expected_fields(), **SOURCE_SPLIT, **english}


@pytest.mark.parametrize(
    ("title", "summary", "english"),
    [
        pytest.param("Weekly backup (CICSPRD1)", "Stop the region: run WKBKUP01.", None, id="latin-with-colon"),
        pytest.param("Backup גיבוי שבועי", "Run WKBKUP01   then check RC=0", None, id="mixed-and-three-blanks"),
        pytest.param("#5 > | ```", "\\# ~~~ x", None, id="marks-as-written"),
        pytest.param("t" * 512, "s" * 2048, None, id="at-the-bounds"),
        pytest.param("t" * 513, "s", {"header_english_summary": "s"}, id="title-over-its-bound"),
        pytest.param("t", "s" * 2049, {"header_english_title": "t"}, id="summary-over-its-bound"),
        pytest.param("  ", "s", {"header_english_summary": "s"}, id="blank-title"),
        pytest.param("  t  ", "  s  ", {"header_english_title": "t", "header_english_summary": "s"}, id="trimmed"),
    ],
)
def test_each_english_line_is_stored_alone_and_never_costs_the_other_fields(tmp_path, title, summary, english):
    """An English line over its bound or without a value stores no key of its own; the eight
    fields and the other English line are still stored, and the document is never refused."""
    text = "\n".join([f"# {HDR_TITLE}", *_LINES, f"English title: {title}", f"English summary: {summary}",
                      "", "## Steps", "", "Body text."]) + "\n"
    payloads = _payloads(_write(tmp_path, f"{HDR_STEM}.md", text))
    expected = {**_expected_fields(), **SOURCE_SPLIT,
                **(english if english is not None else {"header_english_title": title,
                                                         "header_english_summary": summary})}
    assert payloads and all({k: p[k] for k in p if k.startswith("header_")} == expected for p in payloads)


def test_the_english_lines_are_stored_only_with_the_eight_fields(tmp_path):
    text = _unified_text([f"# {HDR_TITLE}", _LINES[0], _LINES[1]])
    assert "English title: " in text and not _header_keys(_payloads(_write(tmp_path, f"{HDR_STEM}.md", text)))


def test_a_character_removed_before_structure_does_not_hide_the_block(tmp_path):
    """Recognition reads the lines the sanitiser leaves, as every other structure rule does: a
    zero-width space or a byte-order mark before a line is gone before the line is read."""
    head = [f"{BOM}# {HDR_TITLE}", ZWSP + _LINES[0], *_LINES[1:]]
    payloads = _payloads(_write(tmp_path, f"{HDR_STEM}.md", _unified_text(head)))
    assert payloads and all({k: p[k] for k in HDR_FIELDS} == _expected_fields() for p in payloads)


def test_a_pdf_payload_never_carries_a_header_field():
    from mainframe_rag.ingest.ibm_pdf import ParsedDoc
    from mainframe_rag.ingest.payload import point_payload

    parsed = ParsedDoc(path=Path("SA22-0001-00.pdf"), sha256="a" * 64, doc_id="SA22-0001-00", title="T")
    assert parsed.header_fields == () and parsed.text_kind == ""
    chunks = make_chunks(parsed, ["Some body text of a manual page."], None)
    payloads = [point_payload(parsed, c, "v") for c in chunks]
    assert chunks and not _header_keys(payloads) and not [p for p in payloads if "text_kind" in p]


def test_the_checks_receipts_hold_no_header_value(tmp_path, monkeypatch, capsys):
    import json

    from mainframe_rag.tools import text_check

    marker = "MARKER-OWNER-Q7ZK"
    _worker_settings(monkeypatch)
    root = tmp_path / "corpus"
    root.mkdir()
    text = _unified_text(owner=marker, area=marker + "-AREA",
                         source=f"{marker}.docx, sha256 {SOURCE_SHA}, migrated 2026-12-08").replace(
        HDR_BODY[1], f"English summary: {marker} summary")
    path = _write(root, f"{HDR_STEM}.md", text)
    stored = _stored_points(path, root)
    assert stored and all(p["header_owner"] == marker for _, p in stored)
    assert all(p["header_english_summary"] == f"{marker} summary" for _, p in stored)
    assert all(p["header_source_file"] == f"{marker}.docx" for _, p in stored)
    receipt = text_check.check_stored(path.read_bytes(), path, stored)
    assert receipt["result"] == "pass" and marker not in json.dumps(receipt, ensure_ascii=False)
    # The plan line says, per file, whether the block was recognised and how many fields
    # would be stored: a closed word and a count, never a value.
    out_of_form = _write(root, "SITE-HDR-NEAR-1.md", text.replace("   Kind: ", "  Kind: "))
    whole = _write(root, "SITE-HDR-WHOLE-1.md", text.replace("migrated 2026-12-08", "migrated 2026-12-08, extra"))
    plain = _write(root, "SITE-HDR-PLAIN-1.txt", text)
    without = _write(root, "SITE-HDR-NONE-1.md", "# T\n\n## S\n\nbody\n")
    assert text_check.main(["plan", str(path), str(whole), str(out_of_form), str(plain), str(without)]) == 0
    captured = capsys.readouterr()
    receipts = {r["doc_id"]: r for r in map(json.loads, captured.out.splitlines())}
    assert {d: (r["result"], r["header_block"], r["header_fields"], r["header_source_form"])
            for d, r in receipts.items()} == {
        HDR_STEM: ("ok", "recognised", 13, "split"),
        "SITE-HDR-WHOLE-1": ("ok", "recognised", 10, "whole"),
        "SITE-HDR-NEAR-1": ("ok", "near_form", 0, "none"),
        "SITE-HDR-PLAIN-1": ("ok", "plain_text", 0, "none"),
        "SITE-HDR-NONE-1": ("ok", "not_recognised", 0, "none"),
    }
    assert marker not in captured.out + captured.err


# ------------------------------------- header block: Source split, English forms, cost ---


@pytest.mark.parametrize(
    ("source", "split"),
    [
        pytest.param(f"gibuy-shvui.docx, sha256 {SOURCE_SHA}, migrated 2026-12-08", SOURCE_SPLIT, id="tool-form"),
        pytest.param(f"a, b.docx, sha256 {SOURCE_SHA}, migrated 2026-12-08",
                     {**SOURCE_SPLIT, "header_source_file": "a, b.docx"}, id="comma-in-the-file-name"),
        pytest.param(f"גיבוי שבועי.docx, sha256 {SOURCE_SHA}, migrated not stated",
                     {**SOURCE_SPLIT, "header_source_file": "גיבוי שבועי.docx", "header_migrated": "not stated"},
                     id="hebrew-file-name-and-not-stated"),
        pytest.param(f"a, sha256 b.docx, sha256 {SOURCE_SHA}, migrated 2026-12-08",
                     {**SOURCE_SPLIT, "header_source_file": "a, sha256 b.docx"}, id="read-from-the-right"),
        pytest.param(f"x.docx, sha256 {SOURCE_SHA}, migrated 2026-02-30", None, id="not-a-calendar-date"),
        pytest.param(f"x.docx, sha256 {SOURCE_SHA}, migrated soon, maybe", None, id="not-a-date"),
        pytest.param(f"x.docx, sha256 {SOURCE_SHA}, migrated 2026-12-08   ",
                     {**SOURCE_SPLIT, "header_source_file": "x.docx"}, id="blanks-at-the-line-end"),
        pytest.param(f"x.docx, migrated 2026-12-08, sha256 {SOURCE_SHA}", None, id="parts-out-of-order"),
        pytest.param(f"x.docx, sha256 {SOURCE_SHA.upper()}, migrated 2026-12-08", None, id="upper-case-digest"),
        pytest.param(f"x.docx, sha256 {SOURCE_SHA[:-1]}, migrated 2026-12-08", None, id="short-digest"),
        pytest.param(f"x.docx, sha256 {SOURCE_SHA}0, migrated 2026-12-08", None, id="long-digest"),
        pytest.param(f", sha256 {SOURCE_SHA}, migrated 2026-12-08", None, id="no-file-name"),
        pytest.param(f"x.docx, sha256 {SOURCE_SHA}, migrated {NBSP}", None, id="no-migration-date"),
        pytest.param(f"x.docx,sha256 {SOURCE_SHA},migrated 2026-12-08", None, id="near-form"),
        pytest.param("x.docx", None, id="file-name-only"),
        pytest.param("not stated", None, id="not-stated"),
    ],
)
def test_source_is_stored_whole_and_also_split_when_it_reads_in_the_tool_form(tmp_path, source, split):
    """Source is read from the right as the tool documents it: `, migrated <date>`, then
    `, sha256 <64 lowercase hex digits>`; the file name is what is left. A value that does not
    split that way stores Source whole and no split key, and the document is never refused."""
    payloads = _payloads(_write(tmp_path, f"{HDR_STEM}.md", _unified_text(source=source)))
    expected = {**_expected_fields(source=source.rstrip(" ")), **(split or {})}
    assert payloads
    for payload in payloads:
        assert {k: payload[k] for k in payload if k.startswith("header_") and k not in HDR_ENGLISH} == expected


@pytest.mark.parametrize(
    ("lines", "english"),
    [
        pytest.param(["English title:", "English summary: s"], {"header_english_summary": "s"},
                     id="title-label-alone"),
        pytest.param(["English title: ", "English summary:"], {}, id="both-without-a-value"),
        pytest.param(["English title:   t  ", "English summary:\ts"],
                     {"header_english_title": "t", "header_english_summary": "s"}, id="blanks-around-the-value"),
        pytest.param([f"English title: {NBSP}", f"English summary: {RLM}"], {}, id="no-visible-value"),
        pytest.param(["English title: not stated", "English summary: not stated"],
                     {"header_english_title": "not stated", "header_english_summary": "not stated"},
                     id="not-stated-as-written"),
        pytest.param(["English summary:"], {}, id="summary-label-alone"),
    ],
)
def test_an_english_line_in_any_documented_form_never_drops_the_other_fields(tmp_path, lines, english):
    """The tool writes each English line as its label, a blank and a value; an editor that trims
    the blank of an emptied line leaves the label alone. Either way only that line's own key is
    at stake."""
    text = "\n".join([f"# {HDR_TITLE}", *_LINES, *lines, "", "## Steps", "", "Body text."]) + "\n"
    parsed = read_text_document(_write(tmp_path, f"{HDR_STEM}.md", text)).parsed
    assert dict(parsed.header_fields) == {**_expected_fields(), **SOURCE_SPLIT, **english}


def test_many_carried_lines_under_the_block_are_each_read_once(tmp_path):
    tail = [f"Property p{n}: value {n}" for n in range(20_000)] + ["Header: h" * 2_000, "Footer: f"]
    text = "\n".join([f"# {HDR_TITLE}", *_LINES, *tail, "", "## Steps", "", "Body text."]) + "\n"
    parsed = read_text_document(_write(tmp_path, f"{HDR_STEM}.md", text)).parsed
    assert dict(parsed.header_fields) == {**_expected_fields(), **SOURCE_SPLIT}


# ------------- header block: running lines, the migration date, plan's words for a block ---

_RUNNING = ("Header", "Footer")


def _running_line(label: str, value: str, blank: bool) -> str:
    """A running head or foot line as the tool writes it (a blank after the colon), or as an
    editor leaves it (the blank gone)."""
    return f"{label}: {value}" if blank else f"{label}:{value}"


def _as_written_by_the_tool(text: str) -> str:
    """A chunk's text with each running line in the tool's form: one blank after the colon,
    none at the end of the line."""
    out = []
    for line in text.split("\n"):
        label, colon, rest = line.partition(":")
        out.append(f"{label}: {rest.lstrip(' ')}".rstrip(" ") if colon and label in _RUNNING else line)
    return "\n".join(out)


def _tails():
    """Every tail under the field lines: no English line, either or both, then up to three lines
    in any order from a property, a running head and a running foot, each running line with a
    value or empty."""
    for english in ([], [HDR_BODY[0]], [HDR_BODY[1]], list(HDR_BODY[:2])):
        for size in range(4):
            for kinds in itertools.product(("Property", *_RUNNING), repeat=size):
                running = sum(kind in _RUNNING for kind in kinds)
                for values in itertools.product(("Ops", ""), repeat=running):
                    yield english, kinds, values


def test_a_running_line_with_or_without_its_blank_stores_the_same_payload(tmp_path):
    """Header: and Footer: lines are read with or without the blank after the colon, as the
    English lines are: across every tail the block can have, every mix of the two forms stores
    the same fields, and every other stored key is the same but the file's own digest and the
    chunk text, which keeps each line as written (with the offsets of its units and the digest of
    the embedded string that holds it)."""
    english_keys = dict(zip(HDR_BODY[:2], HDR_ENGLISH, strict=True))
    pairs = 0
    for english, kinds, values in _tails():
        expected = {**_expected_fields(), **SOURCE_SPLIT,
                    **{english_keys[line]: ENGLISH_VALUES[english_keys[line]] for line in english}}
        seen = None
        running = sum(kind in _RUNNING for kind in kinds)
        for blanks in itertools.product((True, False), repeat=running):
            value, blank, lines = iter(values), iter(blanks), []
            for kind in kinds:
                lines.append("Property subject: backup" if kind == "Property"
                             else _running_line(kind, next(value), next(blank)))
            text = "\n".join([f"# {HDR_TITLE}", *_LINES, *english, *lines, "", "## Steps", "", "Body."]) + "\n"
            payloads = _payloads(_write(tmp_path, f"{HDR_STEM}.md", text))
            assert payloads and all({k: p[k] for k in p if k.startswith("header_")} == expected for p in payloads)
            shape = [({k: v for k, v in p.items()
                       if k not in ("sha256", "source_rev", "text", "units", "dense_input_sha256")},
                      _as_written_by_the_tool(p["text"]), [unit[2] for unit in p.get("units") or ()])
                     for p in payloads]
            if seen is None:
                seen = shape
            else:
                assert shape == seen, (english, kinds, values, blanks)
                pairs += 1
    assert pairs > 1000, "the forms were compared"


@pytest.mark.parametrize(
    ("line", "recognised"),
    [
        pytest.param("Header:Operations", True, id="header-value-without-the-blank"),
        pytest.param("Footer:", True, id="empty-footer-without-the-blank"),
        pytest.param("Footer: ", True, id="empty-footer-with-the-blank"),
        pytest.param("Footer:\tpage 1", True, id="tab-after-the-colon"),
        pytest.param("Header:   Operations", True, id="blanks-after-the-colon"),
        pytest.param("Header : Operations", False, id="blank-before-the-colon"),
        pytest.param("header: Operations", False, id="lower-case-label"),
        pytest.param("Headers: Operations", False, id="other-label"),
        pytest.param("Header Operations", False, id="no-colon"),
    ],
)
def test_a_running_line_is_its_label_and_a_colon_then_anything(tmp_path, line, recognised):
    text = "\n".join([f"# {HDR_TITLE}", *_LINES, line, "", "## Steps", "", "Body."]) + "\n"
    parsed = read_text_document(_write(tmp_path, f"{HDR_STEM}.md", text)).parsed
    assert dict(parsed.header_fields) == ({**_expected_fields(), **SOURCE_SPLIT} if recognised else {})


def _migration_dates() -> tuple[list[str], list[str]]:
    """The dates the tool writes (YYYY-MM-DD, a real calendar date, or not stated) and the
    near misses around them."""
    valid = ["not stated", "2026-12-08", "2024-02-29", "2000-02-29", "0001-01-01", "9999-12-31"]
    valid += [f"2026-{m:02d}-{d:02d}" for m in range(1, 13) for d in (1, 28, calendar.monthrange(2026, m)[1])]
    near = ["26-12-08", "026-12-08", "02026-12-08", "2026-1-08", "2026-12-8", "20261208", "2026-12",
            "2026-13-08", "2026-00-08", "2026-12-00", "2026-12-32", "2026-04-31", "2026-02-29", "1900-02-29",
            "0000-01-01", "Not stated", "NOT STATED", "not  stated", "not_stated", "not stated.", "unknown",
            "soon, maybe", "תשפ״ו-י״ב-ח׳", "-2026-12-08", "+2026-12-08", "x2026-12-08"]
    near += ["2026" + sep + "12" + sep + "08" for sep in " /._:\u2010\u2011\u2013\u2014\u2212"]
    near += ["2026-12-08" + tail for tail in (", extra", ", migrated 2026-12-08x", " x", "T00:00", "Z", ".", RLM)]
    near += [RLM + "2026-12-08", "2026-12-08 00:00"]
    # Digits of other scripts are digits to str.isdigit and to \d, never to the tool.
    for zero in (0x660, 0x6F0, 0x966, 0xFF10, 0x1D7CE):
        near.append("2026-12-08".translate({ord(str(d)): chr(zero + d) for d in range(10)}))
    return valid, near


_VALID_DATES, _NEAR_DATES = _migration_dates()


@pytest.mark.parametrize("migrated", _VALID_DATES + _NEAR_DATES)
def test_source_splits_only_on_a_migration_date_the_tool_writes(tmp_path, migrated):
    """Source splits only when its date is YYYY-MM-DD (ASCII digits, a real calendar date) or
    `not stated`. Any other text after `, migrated ` keeps Source whole in header_source, with
    no split key, and the rest of the block is stored: nothing is lost and nothing refused."""
    source = f"x.docx, sha256 {SOURCE_SHA}, migrated {migrated}"
    payloads = _payloads(_write(tmp_path, f"{HDR_STEM}.md", _unified_text(source=source)))
    split = ({"header_source_file": "x.docx", "header_source_sha256": SOURCE_SHA, "header_migrated": migrated}
             if migrated in _VALID_DATES else {})
    assert payloads
    for payload in payloads:
        assert {k: payload[k] for k in payload if k.startswith("header_")} == {
            **_expected_fields(source=source), **ENGLISH_VALUES, **split}


@pytest.mark.parametrize("migrated", ["2026-12-08", "not stated", "2026-13-08", "٢٠٢٦-١٢-٠٨", "2026-12-08, extra"])
def test_the_worker_stores_the_split_only_for_a_tool_date(tmp_path, monkeypatch, migrated):
    _worker_settings(monkeypatch)
    root = tmp_path / "corpus"
    root.mkdir()
    source = f"x.docx, sha256 {SOURCE_SHA}, migrated {migrated}"
    stored = _stored_points(_write(root, f"{HDR_STEM}.md", _unified_text(source=source)), root)
    assert stored
    for _, payload in stored:
        assert payload["header_source"] == source
        assert ("header_migrated" in payload) is (migrated in _VALID_DATES)
        assert payload.get("header_migrated", migrated) == migrated
        assert set(SOURCE_SPLIT) & set(payload) == (set(SOURCE_SPLIT) if migrated in _VALID_DATES else set())


def _block_word(lines) -> str:
    from mainframe_rag.ingest.text_doc import header_fields
    from mainframe_rag.tools.text_check import header_block

    head = tuple(lines)
    return header_block(head, header_fields(head))


_HEADS = [
    pytest.param([f"# {HDR_TITLE}", *_LINES], id="field-lines-only"),
    pytest.param([f"# {HDR_TITLE}", *_LINES, *HDR_BODY[:4], "Footer: page"], id="english-and-running-lines"),
]


@pytest.mark.parametrize("head", _HEADS)
def test_one_stray_blank_anywhere_in_a_block_reads_near_form_never_no_block(head):
    """plan tells a block one blank away from the form from a file without one: a space or a
    tab added at any position of any line, or any one space or tab removed, reads `recognised`
    (the edit is inside a value or at a line end) or `near_form`, never `not_recognised`."""
    assert _block_word(head) == "recognised"
    words: dict[str, int] = {}
    for n, line in enumerate(head):
        for p in range(len(line) + 1):
            edits = [line[:p] + " " + line[p:], line[:p] + "\t" + line[p:]]
            if p < len(line) and line[p] in " \t":
                edits.append(line[:p] + line[p + 1:])
            for edited in edits:
                word = _block_word([*head[:n], edited, *head[n + 1:]])
                assert word in ("recognised", "near_form"), (n, p, edited)
                words[word] = words.get(word, 0) + 1
    assert words["near_form"] > 100 and words["recognised"] > 100


def test_more_than_one_blank_away_or_no_block_reads_not_recognised():
    head = [f"# {HDR_TITLE}", *_LINES]

    def wider(line: str, by: int = 1) -> str:
        return line.replace("   ", "   " + " " * by, 1)

    for i, j in itertools.combinations(range(1, 4), 2):
        two = list(head)
        two[i], two[j] = wider(two[i]), wider(two[j])
        assert _block_word(two) == "not_recognised", (i, j)
    assert _block_word([head[0], wider(head[1], 2), *head[2:]]) == "not_recognised"
    assert _block_word([*head[:3], wider(head[3]), "Property  subject: x"]) == "not_recognised"
    assert _block_word([*head, "Header: x", HDR_BODY[0]]) == "not_recognised", "an English line after a running one"
    assert _block_word([f"# {HDR_TITLE}", "Some text."]) == "not_recognised"
    assert _block_word([f"# {HDR_TITLE}"]) == "not_recognised"
    assert _block_word([]) == "not_recognised"


def test_the_near_form_check_reads_the_head_a_bounded_number_of_times(monkeypatch):
    """The check edits only the first line out of the form, a field line only when one blank
    can bring it within the form's length, and any other line only near its start; the line is
    found by halving. So it reads the head a bounded number of times, each read linear."""
    from mainframe_rag.ingest.text_doc import FIELD_LINE_MAX_CHARS
    from mainframe_rag.tools import text_check

    real = text_check.header_fields
    reads: list[int] = []
    chars: list[int] = []

    def counted(lines):
        reads.append(len(lines))
        chars.append(sum(map(len, lines)))
        return real(lines)

    monkeypatch.setattr(text_check, "header_fields", counted)
    window = text_check.NEAR_FORM_WINDOW
    edits_near_start = 2 * (window + 1)
    edits_of_field_lines = 3 * 2 * (FIELD_LINE_MAX_CHARS + 2)

    over = (f"# {HDR_TITLE}", "Document: " + "x" * 1_000_000, *_LINES[1:])
    assert text_check.header_block(over, ()) == "not_recognised"
    assert len(reads) <= edits_near_start + edits_of_field_lines

    many = (f"# {HDR_TITLE}", *_LINES, *(f"Property p{n}: v" for n in range(40_000)), "Property  x: y")
    reads.clear()
    assert text_check.header_block(many, ()) == "near_form"
    halving = math.ceil(math.log2(len(many))) + 1
    assert len(reads) <= 1 + halving + 2 * edits_near_start
    assert sum(1 for n in reads if n > 4) <= halving + 2 * edits_near_start

    stray = (f"# {HDR_TITLE}", _LINES[0].replace("   ", "    ", 1), *_LINES[1:],
             *(f"Property p{n}: v" for n in range(40_000)))
    reads.clear()
    assert text_check.header_block(stray, ()) == "near_form"
    assert sum(1 for n in reads if n > 4) == 1, "the whole head is read once, for the edit that fixes the field lines"
    assert len(reads) <= 1 + edits_near_start + edits_of_field_lines

    long_tail = (f"# {HDR_TITLE}", *_LINES, "Header : " + "h" * 1_000_000)
    reads.clear()
    assert text_check.header_block(long_tail, ()) == "near_form"
    assert len(reads) <= 1 + 2 + 2 * edits_near_start

    # A field line with a stray blank and a long run of blanks at its end, under a long title:
    # each edit is judged alone, so neither long line is read once per edit.
    for long_head in ((f"# {HDR_TITLE}", _LINES[0].replace("   ", "    ", 1) + " " * 1_000_000, *_LINES[1:]),
                      (f"# {HDR_TITLE} " + "t" * 1_000_000, _LINES[0].replace("   ", "    ", 1), *_LINES[1:])):
        reads.clear()
        chars.clear()
        assert text_check.header_block(long_head, ()) == "near_form"
        one_line_edits = 4 + 2 * (FIELD_LINE_MAX_CHARS + 2)
        assert sum(chars) <= 4 * sum(map(len, long_head)) + one_line_edits * (FIELD_LINE_MAX_CHARS + 200)


class _MeasuredOnly:
    """A field line that can only be measured: it has no blank at its end, and reading any of
    its characters fails. A reader that scans an over-long field line before measuring it fails
    here, which is what made the cost of a long line grow with its square."""

    def __init__(self, length: int) -> None:
        self.length = length

    def __len__(self) -> int:
        return self.length

    def rstrip(self, chars: str | None = None) -> _MeasuredOnly:
        assert chars is not None and not chars.strip(" \t"), "only blanks are trimmed from a field line's end"
        return self


@pytest.mark.parametrize("length", [131_072, 262_144, 1_000_000, 8 * 1024 * 1024])
@pytest.mark.parametrize("position", [1, 2, 3])
def test_a_field_line_longer_than_the_form_is_measured_and_never_scanned(position, length):
    from mainframe_rag.ingest.text_doc import header_fields

    lines: list = [f"# {HDR_TITLE}", *_LINES, *HDR_BODY]
    assert dict(header_fields(lines)), "the block is read when every line is in the form"
    lines[position] = _MeasuredOnly(length)
    assert header_fields(lines) == ()


def test_the_bounds_refuse_before_the_header_block_is_read(tmp_path, monkeypatch):
    """On the ingest path and in text_check plan, a refusal by the file's bounds comes before any
    header line is read, with the same refusal and count as before; within the bounds the block
    is read once."""
    from mainframe_rag.ingest import text_doc
    from mainframe_rag.tools import text_check

    read: list[int] = []
    real = text_doc.header_fields

    def counted(lines):
        read.append(len(lines))
        return real(lines)

    monkeypatch.setattr(text_doc, "header_fields", counted)
    long_line = "Check the return code " * 20
    path = _write(tmp_path, f"{HDR_STEM}.md", _unified_text().replace(HDR_BODY[-1], long_line))
    _worker_settings(monkeypatch, ingest_max_text_line_chars=256)
    record = run_ingest._parse_one(_task(path, tmp_path))[0]
    assert (record.status, record.error) == ("error", f"document exceeds ingest bound: text_line_chars {len(long_line)} > 256")
    _worker_settings(monkeypatch, ingest_max_text_line_chars=256, ingest_max_doc_pages=1)
    record = run_ingest._parse_one(_task(path, tmp_path))[0]
    assert record.error.startswith("document exceeds ingest bound: pages "), "the pages bound is still read first"
    monkeypatch.setenv("INGEST_MAX_TEXT_LINE_CHARS", "256")
    assert text_check.plan(path)["refusal"] == "over_bound_text_line_chars"
    assert read == [], "no header line was read before a refusal"
    _worker_settings(monkeypatch)
    monkeypatch.delenv("INGEST_MAX_TEXT_LINE_CHARS")
    assert run_ingest._parse_one(_task(path, tmp_path))[0].status == "pending"
    assert text_check.plan(path)["header_fields"] == 13
    assert len(read) == 2, "read once on each path within the bounds"


# A heading is stored as its words; an escaped line keeps its `#` and loses its backslash.
@pytest.mark.parametrize(("mark", "words", "kept"), [("## ", "h", 0), ("\\#", "e", 1)])
def test_the_line_bound_measures_the_line_as_stored(tmp_path, monkeypatch, mark, words, kept):
    """A heading is measured by its words and an escaped line without its backslash, as before."""
    _worker_settings(monkeypatch, ingest_max_text_line_chars=256)
    stored_256 = _write(tmp_path, "SITE-STORED-LINE-1.md", f"# T\n\nintro\n\n{mark}{words * (256 - kept)}\n\nend\n")
    assert run_ingest._parse_one(_task(stored_256, tmp_path))[0].status == "pending"
    stored_257 = _write(tmp_path, "SITE-STORED-LINE-2.md", f"# T\n\nintro\n\n{mark}{words * (257 - kept)}\n\nend\n")
    assert run_ingest._parse_one(_task(stored_257, tmp_path))[0].error == (
        "document exceeds ingest bound: text_line_chars 257 > 256")


# The ATX heading pattern the reader used before it read headings without backtracking (its
# cost grew with the square of a run of blanks inside a heading line). The reader must read
# every line exactly as this pattern did.
_PATTERN_READER = re.compile(r" {0,3}(#{1,6})(?:[ \t]+(.*?))?(?:[ \t]+#+)?[ \t]*")


def _pattern_heading(line: str) -> tuple[int, str] | None:
    match = _PATTERN_READER.fullmatch(line)
    return None if match is None else (len(match.group(1)), match.group(2) or "")


def test_the_heading_reader_reads_every_short_line_as_the_pattern_it_replaces():
    from itertools import product

    from mainframe_rag.ingest.text_doc import _atx_heading

    alphabet = (" ", "\t", "#", "\\", "a", NBSP)
    checked = 0
    for length in range(8):
        for chars in product(alphabet, repeat=length):
            line = "".join(chars)
            assert _atx_heading(line) == _pattern_heading(line), repr(line)
            checked += 1
    rng = random.Random(20261209)
    for _ in range(20_000):
        line = (" " * rng.randint(0, 4) + "#" * rng.randint(0, 8)
                + "".join(rng.choice((*alphabet, "b", "x y", "\\#")) for _ in range(rng.randint(0, 30))))
        assert _atx_heading(line) == _pattern_heading(line), repr(line)
    assert checked == sum(len(alphabet) ** n for n in range(8))


# ---------------------------------------------------------------- comments ---
# docs/ingest.md section 2, "Comments". The expected documents are written by hand: each is the
# source with every comment deleted and its line ends kept.

COMMENTED = "".join(f"{line}\n" for line in [
    "# Weekly check <!-- draft title -->",
    "<!-- reviewers: do not publish -->",
    "",
    "## Prepare",
    "Check the queue <!-- ask Dana --> before you start.",
    "שלב א: הרץ את JOB1 <!-- הערה נסתרת --> ובדוק.",
    "<!-- lead --> Tail text.",
    "",
    "<!--",
    "## Hidden section",
    "~~~",
    "hidden code",
    "~~~",
    "-->",
    "Visible after the comment.",
    "",
    "[//]: # (internal note)",
    '[//]: # "another"',
    "[//]: #",
    "",
    "## Only a comment here",
    "<!-- nothing visible -->",
    "",
    "## Run",
    "Use `<!-- not a comment -->` in the template.<!---->",
])
RENDERED = "".join(f"{line}\n" for line in [
    "# Weekly check ",
    "",
    "",
    "## Prepare",
    "Check the queue  before you start.",
    "שלב א: הרץ את JOB1  ובדוק.",
    " Tail text.",
    "",
    "",
    "",
    "",
    "",
    "",
    "",
    "Visible after the comment.",
    "",
    "",
    "",
    "",
    "",
    "## Only a comment here",
    "",
    "",
    "## Run",
    "Use `<!-- not a comment -->` in the template.",
])
HIDDEN = ("draft", "reviewers", "Dana", "הערה נסתרת", "lead", "Hidden section", "hidden code",
          "internal note", "another", "nothing visible")


def _shape(path: Path) -> tuple:
    text = read_text_document(path)
    chunks = make_chunks(text.parsed, list(text.page_texts), None)
    return (text.parsed.title, text.parsed.toc, text.page_texts,
            [(c.text, c.heading_path, c.page_start, c.page_end, c.chunk_type) for c in chunks])


def test_markdown_comments_are_not_stored_and_every_other_line_keeps_its_place(tmp_path):
    """Title, outline, pages and chunks are those of the document with its comments deleted by
    hand: a heading inside a comment is no heading, and a section that held only a comment shares
    the page of the next one, as a section with no text does. Each line of the file stays one line
    of the reader's, so nothing after a comment moves up."""
    from mainframe_rag.ingest.text_doc import read_markdown

    commented = read_text_document(_write(tmp_path, "SITE-COMMENTS-1.md", COMMENTED))
    assert _shape(tmp_path / "SITE-COMMENTS-1.md") == _shape(_write(tmp_path, "SITE-COMMENTS-2.md", RENDERED))
    assert commented.parsed.title == "Weekly check"
    # The title page holds only the title, so Prepare shares it; Run shares the page of the
    # section that held only a comment.
    assert commented.parsed.toc == ((2, "Prepare", 1), (2, "Only a comment here", 2), (2, "Run", 2))
    stored = "\n".join(commented.page_texts)
    assert not any(word in stored for word in HIDDEN) and "<!-- not a comment -->" in stored
    assert (commented.parsed.comments_dropped, commented.parsed.tag_characters_dropped) == (11, 0)
    assert read_markdown(COMMENTED.split("\n")).lines == RENDERED.split("\n")


CODE_AND_TEXT = "".join(f"{line}\n" for line in [
    "---",
    "note: <!-- front matter is shown -->",
    "---",
    "# Code",
    "```sh",
    'echo "<!-- in a fence -->"',
    "[//]: # (in a fence)",
    "```",
    "~~~",
    "<!--",
    "~~~",
    "Use ``a ` <!-- in a span --> `` and `x",
    "y <!-- in a span over two lines --> z` here.",
    "    <!-- indented four spaces -->",
    "\t<!-- after a tab -->",
    r"\<!-- escaped opener -->",
    "a <!-- opened here",
    "closed on the next line --> b",
    "paragraph",
    "[//]: # (continues the paragraph)",
    "",
    "<!-- never closed: no closer follows it in the file",
    "",
    "## Still a heading",
    "after",
])


def test_comments_in_code_front_matter_and_plain_text_and_unclosed_ones_are_text(tmp_path):
    """Inside a fence, an inline code span (one line or two), front matter, an indented line, after
    a backslash, without a closer (a line-start opener with none after it in the file or whose
    first closer is in a fence, an opener elsewhere with none on its line), as a reference line that
    continues a paragraph, and in a plain-text file: stored as written. Only the heading marks go."""
    expected = CODE_AND_TEXT.replace("# Code\n", "Code\n").replace("## Still a heading", "Still a heading").rstrip("\n")
    markdown = read_text_document(_write(tmp_path, "SITE-CODE-1.md", CODE_AND_TEXT))
    assert "\n".join(markdown.page_texts) == expected
    assert markdown.parsed.toc == ((2, "Still a heading", 2),)
    assert markdown.parsed.comments_dropped == 0
    # A line-start opener whose first closer is inside a fence as written is text: the fence and
    # the headings after it stay what they are.
    fence = "```"
    closed_in_code = read_text_document(_write(tmp_path, "SITE-CODE-2.md", "".join(
        f"{line}\n" for line in ["<!-- TODO", "## Steps", fence + "xml", "a --> b", fence, "## Next", "text"])))
    assert closed_in_code.page_texts == ("<!-- TODO", f"Steps\n{fence}xml\na --> b\n{fence}", "Next\ntext")
    assert (closed_in_code.parsed.toc, closed_in_code.parsed.comments_dropped) == (((2, "Steps", 2), (2, "Next", 3)), 0)
    plain = read_text_document(_write(tmp_path, "SITE-CODE-1.txt", COMMENTED))
    assert plain.page_texts == (COMMENTED.rstrip("\n"),) and plain.parsed.comments_dropped == 0


def test_a_comment_in_the_header_block_is_never_a_field_value(tmp_path):
    """The block is read from the lines without their comments: a comment after a value is not
    part of it, and a comment line under the block ends the block as a blank line would."""
    head = [f"# {HDR_TITLE} <!-- old title -->", *_LINES[:2], _LINES[2] + " <!-- was: other.docx -->",
            "<!-- the English lines follow -->"]
    payloads = _payloads(_write(tmp_path, f"{HDR_STEM}.md", _unified_text(head)))
    assert payloads and all({k: p[k] for k in HDR_FIELDS} == _expected_fields() for p in payloads)
    assert not any("old title" in str(p) or "other.docx" in str(p) for p in payloads)


def test_a_document_full_of_unclosed_openers_and_backtick_runs_is_read_in_linear_time(tmp_path):
    """Every closer and code-span end is found from positions computed once: openers with no
    closer and backtick runs of many lengths cost one pass each, not a search to the file's end
    (about 20 MB of searching each, which a search per opener would make minutes)."""
    import time

    lines = []
    for n in range(1, 3001):
        lines += ["<!-- open " + "x" * 40, "a <!-- b " + "`" * n + " c", "`" * (n + 3000) + " d", ""]
    source = "# T\n\n" + "\n".join(lines) + "\n"
    started = time.monotonic()
    text = read_text_document(_write(tmp_path, "SITE-LINEAR-1.md", source))
    assert time.monotonic() - started < 5.0
    assert "\n".join(text.page_texts) == "\n".join(source.replace("# T\n", "T\n", 1).splitlines())


def test_the_site_check_and_plan_count_dropped_comments_and_tag_characters_never_their_text(tmp_path, monkeypatch, capsys):
    import json

    from mainframe_rag.tools import text_check

    _worker_settings(monkeypatch)
    source = COMMENTED.replace("before you start", "before you" + chr(0xE0041) + chr(0xE0042) + " start")
    path = _write(tmp_path, "SITE-COMMENTS-3.md", source)
    record, parsed, _, _, _ = run_ingest._parse_one(_task(path, tmp_path))
    assert (record.status, parsed.comments_dropped, parsed.tag_characters_dropped) == ("pending", 11, 2)
    receipt = text_check.check_stored(path.read_bytes(), path, _stored_points(path, tmp_path))
    assert (receipt["result"], receipt["source_lines_not_stored"]) == ("pass", 0)
    assert text_check.main(["plan", str(path)]) == 0
    out = capsys.readouterr().out
    planned = json.loads(out)
    assert (planned["comments_dropped"], planned["tag_characters_dropped"]) == (11, 2)
    assert not any(word in out for word in HIDDEN)
