"""Generated documents for the ingest differentials: a converted member library and a message
manual (PDF, read by `parse_pdf`), a Markdown procedure in Hebrew and a plain-text member (read by
the text reader), each chunked by `make_chunks` as ingest chunks it. Every text is original,
written for these tests; nothing is taken from a vendor manual or a site document."""

from __future__ import annotations

from pathlib import Path

import pymupdf

from mainframe_rag.ingest.chrome import strip_chrome
from mainframe_rag.ingest.chunk import Chunk, make_chunks
from mainframe_rag.ingest.ibm_pdf import ParsedDoc, _extract_page_texts, parse_pdf
from mainframe_rag.ingest.text_doc import read_text_document
from mainframe_rag.tools import text_to_pdf as t2p

# Members of the converted library. None of them writes its own name.
LIBRARY_MEMBERS = {
    "IEASYS00": "CLOCK=00,\nCMD=(01,02),\nLNK=(00,L),\nMAXUSER=250,\nPROG=(00,01)\n",
    "PROG00": "APF FORMAT(DYNAMIC)\nAPF ADD DSNAME(TEST.ZZ.LOADLIB) VOLUME(ZZVOL1)\n",
    "COMMND00": "COM='S ZZVLF,SUB=MSTR'\nCOM='SETSMF ZZTEST'\n",
}
LIBRARY_STEM = "SITE-PARMLIB-ZZSYS1-20261209"
LIBRARY_TITLE = "Site export - TEST.PARMLIB members (not IBM documentation)"

MANUAL_ID = "ZZ99-0001-00"
MANUAL_MESSAGES = ("ZZA500I", "ZZA501E")
# The manual's own chunk that names a library member in its text: an identifier query for it
# has a non-empty filter even when no member chunk carries the name.
MANUAL_MENTION = "IEASYS00"
_FILLER = (
    "The invented valve controller compares the requested setting with the stored one and keeps "
    "the stored setting when the two differ. An operator who changed the setting by hand should "
    "repeat the change after the next restart of the controller."
)


def _message_pages(message_id: str) -> list[str]:
    """One message entry over six pages, longer than a chunk; only the first page names the id,
    as an entry card does, so the entry's later chunks do not repeat it."""
    first = f"{message_id} VALVE SETTING REJECTED\n\nExplanation: " + " ".join([_FILLER] * 5)
    labels = ("System action", "Operator response", "System programmer response", "Module", "Source")
    return [first, *(f"{label}: " + " ".join([_FILLER] * 5) for label in labels)]


def _write_pdf(path: Path, pages: list[str], toc: list[list]) -> Path:
    doc = pymupdf.open()
    for text in pages:
        page = doc.new_page()
        w, h = page.rect.width, page.rect.height
        page.insert_textbox(pymupdf.Rect(60, 60, w - 60, h - 60), text, fontsize=9)
    doc.set_toc(toc)
    path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(path)
    doc.close()
    return path


def message_manual(directory: Path) -> Path:
    """An IBM-shaped manual: a parameters chapter whose leaf has no identifier but whose text
    names a member, a sub-entry whose parent heading names one, and two message entries."""
    pages = [
        f"Invented Valve Controller Messages\n{MANUAL_ID}\n\nGenerated for tests only.",
        f"Choosing a parameter list\n\nSpecify SYSP=00 at IPL to select {MANUAL_MENTION} for the "
        "invented controller. " + _FILLER,
        "Coding rules\n\nEach statement starts in column one. " + _FILLER,
    ]
    toc: list[list] = [
        [1, "Parameters", 2],
        [2, "Choosing a parameter list", 2],
        [2, "IEASYSxx statements", 3],
        [3, "Coding rules", 3],
        [1, "Messages", 4],
    ]
    for message_id in MANUAL_MESSAGES:
        toc.append([2, message_id, len(pages) + 1])
        pages.extend(_message_pages(message_id))
    return _write_pdf(directory / f"{MANUAL_ID}_messages.pdf", pages, toc)


def member_library(directory: Path) -> Path:
    src = directory / "export"
    src.mkdir(parents=True)
    for name, text in LIBRARY_MEMBERS.items():
        (src / name).write_text(text, encoding="utf-8")
    plan = t2p.plan_library(src, LIBRARY_STEM, LIBRARY_TITLE)
    return t2p.write_pdf(plan, directory / "corpus" / "site" / "parmlib" / "test").path


# A procedure in Hebrew as the site writes one: no points, revisions written as IEASYS01/02/03,
# identifiers both apart from a Hebrew word and written straight after a one-letter prefix.
HEBREW_STEM = "SITE-PARMLIB-NOHAL-20261209"
HEBREW_GLUED = ("IEASYS00", "IEA500I", "ZZM04")
HEBREW_HEADED = "IEASYS02"
HEBREW_MARKDOWN = "\n\n".join([
    "# נוהל עדכון רשימת הפרמטרים",
    "## הכנות",
    "לפני העדכון בודקים את IEASYS01/02/03 ואת הגרסה הקודמת ב-ZZPRM01.",
    "משנים את הערך בIEASYS00 ושומרים. אם מופיעה הודעה הIEA500I במסוף, עוצרים.",
    "הספרייה הZZM04 נשמרת אחרי כל שינוי; אם העבודה נכשלה בהS0C4 פותחים קריאה.",
    f"## עדכון {HEBREW_HEADED}",
    # Longer than a chunk, so the section's later chunks do not repeat the heading's name.
    *["מעדכנים את השורה CLOCK ובודקים שהמערכת עלתה אחרי ההפעלה מחדש. " * 6] * 12,
]) + "\n"

# A manual whose outline leaves name two identifiers or more: a chapter over a range of entries,
# a pair, a "through" range and a cross-reference; and one entry headed by its own id alone.
RANGES_ID = "ZZ98-0002-00"
RANGE_CHAPTER = "Chapter 6. XYZ messages (XYZ400I - XYZ699I)"
RANGE_ENTRIES = ("XYZ400I", "XYZ401E", "XYZ402I")
MULTI_LEAVES = ("XYZ502I and XYZ503I", "Messages XYZ510I through XYZ519I", "XYZ520I (see XYZ521I)")
# Longer than the 200 characters kept of a title: the kept part names one id, the whole two.
CUT_LEAF = "XYZ530I " + "and the invented valve condition reported on the console " * 4 + "XYZ539I"
SINGLE_ENTRY = "XYZ700I"
_LINE = (_FILLER * 2)[:150]


def _lines_pdf(path: Path, pages: list[list[str]], toc: list[list] | None) -> Path:
    """One text line per insert, so a long line stays one line (a lead line is read as written)."""
    doc = pymupdf.open()
    for lines in pages:
        page = doc.new_page(width=612, height=1400)
        for row, line in enumerate(lines):
            page.insert_text((20, 30 + 9 * row), line, fontsize=7, fontname="cour")
    if toc:
        doc.set_toc(toc)
    path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(path)
    doc.close()
    return path


def _body(count: int) -> list[str]:
    lines: list[str] = []
    for i in range(count):
        lines.append(_LINE)
        if i % 7 == 3:
            lines.append("")
    return lines


def range_manual(directory: Path) -> Path:
    pages = [["Invented range manual", RANGES_ID, "", *_body(5)]]
    toc: list[list] = [[1, RANGE_CHAPTER, 2]]
    for entry in RANGE_ENTRIES:
        pages.append([f"{entry} THE INVENTED VALVE STOPPED", "", *_body(60)])
    toc.append([1, "Other messages", len(pages) + 1])
    for leaf in (*MULTI_LEAVES, CUT_LEAF, SINGLE_ENTRY):
        pages.append([leaf, "", *_body(60)])
        pages.append(_body(60))
        toc.append([2, leaf, len(pages) - 1])
    return _lines_pdf(directory / f"{RANGES_ID}_ranges.pdf", pages, toc)


# A manual without an outline: each section is headed by a page's lead line. One lead line is
# longer than the 100 characters kept of it, with an identifier across the cut; another names
# a range.
NO_OUTLINE_ID = "ZZ97-0003-00"
LONG_LEAD = (
    "Chapter 2. Messages XYZ600I to XYZ699I and the operator response for each of the "
    "conditions ab IGD17040I x"
)
RANGE_LEAD = "Section 3 XYZ800I through XYZ899I"


def outline_less_manual(directory: Path) -> Path:
    pages = [["Invented messages without an outline", NO_OUTLINE_ID, "", *_body(30)],
             [LONG_LEAD, "", *_body(60)], *[_body(60) for _ in range(3)],
             [RANGE_LEAD, "", *_body(60)], ["XYZ800I THE INVENTED OPERATOR ENTERED A COMMAND", *_body(50)]]
    return _lines_pdf(directory / f"{NO_OUTLINE_ID}_nooutline.pdf", pages, None)


TEXT_MEMBER_STEM = "SITE-PARMLIB-IEASYS03"
# Longer than a chunk, so the member's later chunks hold none of its own name either.
TEXT_MEMBER = "\n\n".join(["CLOCK=00,\nCMD=(01,02),\nLNK=(00,L),\nMAXUSER=250"] * 100) + "\n"


def _pdf_chunks(path: Path, corpus_root: Path | None = None) -> tuple[ParsedDoc, list[Chunk]]:
    parsed = parse_pdf(path, corpus_root=corpus_root)
    doc = pymupdf.open(path)
    try:
        texts, labels = _extract_page_texts(doc)
    finally:
        doc.close()
    return parsed, make_chunks(parsed, strip_chrome(texts), labels)


def _text_chunks(path: Path) -> tuple[ParsedDoc, list[Chunk]]:
    text = read_text_document(path)
    return text.parsed, make_chunks(text.parsed, list(text.page_texts), None)


def generated_documents(directory: Path) -> dict[str, tuple[ParsedDoc, list[Chunk]]]:
    """Each generated document by kind, as ingest parses and chunks it."""
    library = member_library(directory / "library")
    markdown = directory / "text" / f"{HEBREW_STEM}.md"
    markdown.parent.mkdir(parents=True)
    markdown.write_bytes(HEBREW_MARKDOWN.encode("utf-8"))
    member = directory / "text" / f"{TEXT_MEMBER_STEM}.txt"
    member.write_bytes(TEXT_MEMBER.encode("utf-8"))
    return {
        "library": _pdf_chunks(library, corpus_root=directory / "library" / "corpus"),
        "manual": _pdf_chunks(message_manual(directory / "manual")),
        "ranges": _pdf_chunks(range_manual(directory / "ranges")),
        "no_outline": _pdf_chunks(outline_less_manual(directory / "no_outline")),
        "markdown": _text_chunks(markdown),
        "member": _text_chunks(member),
    }
