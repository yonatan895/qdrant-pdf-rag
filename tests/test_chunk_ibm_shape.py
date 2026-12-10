"""Chunk contract tests: outline sections, chunk_id stability, classification."""

import re
from pathlib import Path

import pytest

from mainframe_rag.ingest.chrome import strip_chrome
from mainframe_rag.ingest.chunk import make_chunks, outline_sections
from mainframe_rag.ingest.ibm_pdf import parse_pdf


def _chunks_for(synthetic_pdf):
    import pymupdf

    parsed = parse_pdf(synthetic_pdf)
    doc = pymupdf.open(synthetic_pdf)
    try:
        page_texts = [p.get_text() for p in doc]
        labels = [p.get_label() for p in doc]
    finally:
        doc.close()
    stripped = strip_chrome(page_texts)
    return parsed, make_chunks(parsed, stripped, labels)


def test_outline_maps_sections(synthetic_pdf):
    parsed = parse_pdf(synthetic_pdf)
    sections = outline_sections(parsed)
    paths = [s.heading_path for s in sections]
    assert not any(p.startswith("Contents") for p in paths)
    assert any("Chapter 1 System parameters" in p for p in paths)
    assert any("Chapter 1 System parameters > IEASYSxx parameters" in p for p in paths)
    assert not any("Notices" in p for p in paths)


def test_chunk_id_stable_across_runs(synthetic_pdf):
    _, first = _chunks_for(synthetic_pdf)
    _, second = _chunks_for(synthetic_pdf)
    assert [c.chunk_id for c in first] == [c.chunk_id for c in second]


def test_message_chunk_ids_members_and_page_label(synthetic_pdf):
    _, chunks = _chunks_for(synthetic_pdf)
    msg_chunks = [c for c in chunks if "IEA500I" in c.text]
    assert msg_chunks, "synthetic IEA500I section must be chunked"
    assert any("IEA500I" in c.message_ids for c in msg_chunks)
    assert any(c.chunk_type == "message" for c in chunks)
    assert any("IEASYSxx" in c.members for c in chunks if "IEASYSxx" in c.text)
    msg = msg_chunks[0]
    assert msg.page_start == 5
    # Chunked once under the deepest entry; it covers index page 5 only, so the label is single.
    assert msg.heading_path == "Chapter 2 Operator messages > IEA500I"
    assert msg.page_label == "1-6"


def test_long_section_split_with_overlap():
    from mainframe_rag.ingest.ibm_pdf import ParsedDoc

    parsed = ParsedDoc(
        path=__import__("pathlib").Path("synthetic.pdf"),
        sha256="0" * 64,
        doc_id="SA22-0000-00",
        title="Synthetic",
        product="z/OS",
        version="9.9",
        vendor="IBM",
        toc=[[1, "Long section", 1]],
        page_count=1,
    )
    long_text = "\n\n".join(f"Paragraph {i} " + "x" * 120 for i in range(120))
    chunks = make_chunks(parsed, [long_text], ["1-1"])
    assert len(chunks) > 1
    # 400-char overlap: the head of chunk N-1's tail appears in chunk N.
    body0, body1 = chunks[0].text, chunks[1].text
    assert body1[:50] == body0[-450:-400] or body1[:400] in body0
    assert [c.ordinal for c in chunks] == list(range(len(chunks)))


# Code-atomic chunking: JCL, REXX and console blocks split only at statement boundaries.


def test_detect_code_region_matrix():
    from mainframe_rag.ingest.chunk import detect_code_region

    assert detect_code_region("//STEP1 EXEC PGM=IEFBR14\n//DD1 DD DSN=X,DISP=SHR") == "jcl"
    assert detect_code_region("//* comment\n//A B\n//  continuation") == "jcl"
    assert detect_code_region("/* REXX */\nSAY hello;") == "rexx"
    assert detect_code_region("/* opens here\nstill comment\n*/ done\nX = 1;") == "rexx"
    assert detect_code_region("  READY\n  IKJ56250I JOB DONE\n  SHOW DSN") == "console"
    assert detect_code_region("") is None
    assert detect_code_region("Plain narrative prose about system parameters.") is None
    # URL-heavy prose and complete /* */ mentions must not trip the detector.
    assert detect_code_region("See https://example.com/docs for details\non the layout.") is None
    assert detect_code_region("Use /*comment*/ style sparingly in prose.") is None
    # Headerless samples detect via keyword + code signal; lone lead words stay prose.
    assert detect_code_region("X = 1\nSAY X\nDO I = 1 TO 5\nSAY I\nEND") == "rexx"
    assert detect_code_region("count = count + 1;\nSAY count;\nSAY done;") == "rexx"
    assert detect_code_region("Do not restart the system now.\nContact support.") is None
    assert detect_code_region("If the job fails, check the log.\nThen resubmit.") is None
    # Console rule: 2/3 indented lines are console; 1/3 is prose.
    assert detect_code_region("  READY\n  SHOW DSN\nHeader line") == "console"
    assert detect_code_region("Header line\n  one indented\nAnother header") is None


def test_jcl_statement_grouping():
    from mainframe_rag.ingest.chunk import _split_jcl_statements, detect_code_region

    text = (
        "//STEP1 EXEC PGM=IEFBR14\n"
        "//DD1 DD DSN=X,DISP=(NEW,CATLG,DELETE),\n"
        "//            UNIT=SYSDA,SPACE=(CYL,(1,1),RLSE)\n"
        "//* a comment\n"
        "//STEP2 EXEC PGM=SORT"
    )
    assert _split_jcl_statements(text) == [
        "//STEP1 EXEC PGM=IEFBR14",
        "//DD1 DD DSN=X,DISP=(NEW,CATLG,DELETE),\n//            UNIT=SYSDA,SPACE=(CYL,(1,1),RLSE)",
        "//* a comment",
        "//STEP2 EXEC PGM=SORT",
    ]
    # Indented examples: continuations stay glued across the indent; the unnamed op stands alone.
    indented = (
        "    //EXJOB JOB (ACCT),'EXAMPLE',CLASS=A\n"
        "    //OUTDATA DD DSN=EXAMPLE.OUTPUT,DISP=(NEW,CATLG,DELETE),\n"
        "    //            UNIT=SYSDA,SPACE=(CYL,(2,1),RLSE)\n"
        "    // EXEC PGM=IKJEFT01"
    )
    assert detect_code_region(indented) == "jcl"
    assert _split_jcl_statements(indented) == [
        "    //EXJOB JOB (ACCT),'EXAMPLE',CLASS=A",
        (
            "    //OUTDATA DD DSN=EXAMPLE.OUTPUT,DISP=(NEW,CATLG,DELETE),\n"
            "    //            UNIT=SYSDA,SPACE=(CYL,(2,1),RLSE)"
        ),
        "    // EXEC PGM=IKJEFT01",
    ]
    assert _split_jcl_statements("// EXEC PGM=X\n// DD DSN=Y") == ["// EXEC PGM=X", "// DD DSN=Y"]
    # Real manuals wrap `//LABEL=params` as `//` + newline + params: the pair
    # rejoins into the true card.
    assert _split_jcl_statements("//\nASMBLR=ASMA90,") == ["//ASMBLR=ASMA90,"]
    assert _split_jcl_statements("//JOB JOB (A),\n//\nINDEX=X,") == ["//JOB JOB (A),", "//INDEX=X,"]
    # `=` guard: after a bare `//`, only wrapped parameter cards rejoin.
    assert _split_jcl_statements("//\nSome prose here") == ["//", "Some prose here"]
    assert _split_jcl_statements("//\n//NEXT JOB") == ["//", "//NEXT JOB"]
    assert _split_jcl_statements("//\n/*") == ["//", "/*"]
    assert _split_jcl_statements("//X DD *\nENTRY prog") == ["//X DD *", "ENTRY prog"]
    assert _split_jcl_statements("trailing\n//") == ["trailing", "//"]


def test_rexx_comment_quote_and_continuation():
    from mainframe_rag.ingest.chunk import _split_rexx_statements

    text = (
        "/* REXX */\n"
        "/* multi-line\n"
        "   block comment; with semicolon */\n"
        'SAY "Open failed, RC="rc"; aborting.";\n'
        "total = a + b + ,\n"
        "  c + d;\n"
        "EXIT 0;"
    )
    statements = _split_rexx_statements(text)
    assert statements[0] == "/* REXX */"
    assert "/* multi-line\n   block comment; with semicolon */" in statements
    assert 'SAY "Open failed, RC="rc"; aborting.";' in statements
    assert "total = a + b + ,\n  c + d;" in statements
    assert statements[-1] == "EXIT 0;"
    # An unterminated comment swallows to the end; nested comments don't split.
    assert _split_rexx_statements("X = 1;\n/* never closed\nY = 2;\nZ = 3;") == [
        "X = 1;", "/* never closed\nY = 2;\nZ = 3;",
    ]
    assert _split_rexx_statements("/* outer /* inner ; */ still comment ; */\nX = 1;") == [
        "/* outer /* inner ; */ still comment ; */", "X = 1;",
    ]


def _jcl_source_statements():
    from scripts.make_synthetic_pdf import JCL_BASE_LINES

    from mainframe_rag.ingest.chunk import _split_jcl_statements

    return _split_jcl_statements("\n".join(JCL_BASE_LINES))


def test_jcl_fixture_statements_never_split(jcl_pdf):
    from mainframe_rag.ingest.chunk import detect_code_region

    _, chunks = _chunks_for(jcl_pdf)
    assert len(chunks) > 1, "the generated region must force splits or the test is vacuous"
    texts = [c.text for c in chunks]
    full = "\n".join(texts)
    for statement in _jcl_source_statements():
        assert statement in full, f"statement split across chunks: {statement[:60]!r}"
    # The first JCL line of a chunk (left pad stripped) is never a col-16 continuation.
    cont_re = re.compile(r"^//\s{2,}")
    for chunk in chunks:
        first_jcl = next(
            (ln.lstrip() for ln in chunk.text.splitlines() if ln.lstrip().startswith("//")),
            None,
        )
        if first_jcl is not None:
            assert not cont_re.match(first_jcl), f"chunk opens mid-statement: {first_jcl[:40]!r}"
    assert "    //OUTDATA DD DSN=EXAMPLE.OUTPUT,DISP=(NEW,CATLG,DELETE),\n    //            UNIT=SYSDA" in full
    assert "    // EXEC PGM=IKJEFT01" in full
    # Line starts survive the PDF round-trip, so the detector fires on real extraction.
    assert any(
        detect_code_region("\n".join(ln for ln in c.text.splitlines() if ln.startswith("//")))
        == "jcl"
        for c in chunks
        if any(ln.startswith("//") for ln in c.text.splitlines())
    )


def _chunked_pages(*pages: str):
    from mainframe_rag.ingest.ibm_pdf import ParsedDoc

    parsed = ParsedDoc(
        path=Path("synthetic.pdf"), sha256="0" * 64, doc_id="SA22-0000-00",
        title="Synthetic", product="z/OS", version="9.9", vendor="IBM",
        toc=[], page_count=len(pages),
    )
    return make_chunks(parsed, list(pages), [str(i + 1) for i in range(len(pages))])


def test_oversize_atomic_regions_split_between_whole_units():
    from mainframe_rag.ingest.chunk import SECTION_MAX_CHARS, detect_table_region

    data = [f"RECORD-{i:04d} PAYLOAD-DATA-LINE" for i in range(200)]
    chunks = _chunked_pages("//SYSIN DD *", "\n".join(data))
    assert len(chunks) > 1, "the generated region must force splits or the test is vacuous"
    for chunk in chunks:
        assert len(chunk.text) <= SECTION_MAX_CHARS + 100
    assert chunks[0].text.startswith("//SYSIN DD *")
    joined = "\n".join(c.text for c in chunks)
    for line in data:
        assert line in joined, f"record split: {line!r}"
    # SYSIN data splits between records, even across the page boundary.
    assert _chunked_pages("//SYSIN DD *", "REC1 DATA\nREC2 DATA", "See the manual.")[
        -1
    ].text.endswith("See the manual.")

    statements = [f"//S{i:02d} EXEC PGM=IEFBR14,PARM='PHASE-{i:02d}'" for i in range(120)]
    chunks = _chunked_pages("\n".join(statements))
    assert len(chunks) > 1
    for chunk in chunks:
        # lstrip: overlap seeds may carry a leading separator.
        assert chunk.text.lstrip().startswith(("//S", "//*")), "chunk opens mid-statement"
    joined = "\n".join(c.text for c in chunks)
    for statement in statements:
        assert statement in joined
    giant = "//LONG EXEC PGM=X,PARM='" + "Y" * (SECTION_MAX_CHARS + 500) + "'"
    [whole] = _chunked_pages(giant)
    assert whole.text == giant, "an oversize single statement is never sliced"

    from mainframe_rag.ingest.chunk import _split_blocks

    table = _table_para(120)
    chunks = _chunked_pages(table)
    assert len(chunks) > 1
    # The compatibility projection still yields the stored block text.
    assert [t for _, _, t in _split_blocks([(0, table)])] == [c.text for c in chunks]
    for chunk in chunks:
        assert len(chunk.text) <= SECTION_MAX_CHARS + 100
    joined = "\n".join(c.text for c in chunks)
    for line in table.splitlines():
        assert line in joined, f"row split: {line!r}"

    # Overlap backoff, constructed arithmetic: 2000-char prose + six 300-char
    # units. The 400-char tail starts inside item 3, so the next block opens
    # with all of item 3 — never a fragment — after the table's heading row.
    code_units = [f"//S{i:02d}  " + "X" * (300 - 7) for i in range(1, 7)]
    row_units = [(f"PARM{i:02d}      ") + "X" * 288 for i in range(1, 7)]
    assert all(len(unit) == 300 for unit in [*code_units, *row_units])
    for units, lead in [(code_units, ""), (row_units, "Parameter   Meaning\n")]:
        first, second = _chunked_pages("y" * 2000, lead + "\n".join(units))
        assert first.text.endswith(units[3])
        assert second.text.startswith(lead + units[3] + "\n" + units[4])
        for unit in units:
            assert unit in first.text or unit in second.text

    # Code wins over columns: JCL continuations carry wide indents that read as columns.
    jcl = "//DD1 DD DSN=X,DISP=(NEW,CATLG,DELETE),\n//            UNIT=SYSDA,SPACE=(CYL,(1,1))"
    assert detect_table_region(_table_para(4)) is True
    assert detect_table_region(jcl) is False
    assert detect_table_region("Plain narrative prose about system parameters.") is False
    assert detect_table_region("") is False


def test_rexx_fixture_statements_never_split(rexx_pdf):
    from scripts.make_synthetic_pdf import REXX_LINES

    from mainframe_rag.ingest.chunk import _split_rexx_statements

    _, chunks = _chunks_for(rexx_pdf)
    assert chunks, "REXX fixture must produce chunks"
    full = "\n".join(c.text for c in chunks)
    for statement in _split_rexx_statements("\n".join(REXX_LINES)):
        assert statement in full, f"statement split across chunks: {statement[:60]!r}"
    # The block comment is whole in every chunk the overlap duplicates it into.
    comment = "/* Open and validate; RC must be 0\n   before the summary step runs. */"
    assert comment in full
    _, again = _chunks_for(rexx_pdf)
    assert [c.chunk_id for c in chunks] == [c.chunk_id for c in again]


# Table rows are atomic like code statements; the 0.6 column rule is shared with
# classify.is_table_block, never redefined here.


def _table_para(n_rows: int = 120) -> str:
    header = "Parameter   Meaning              Default"
    rows = [f"PARM{i:03d}      Description text {i:03d}      VALUE{i:03d}" for i in range(n_rows)]
    return "\n".join([header, *rows])


def test_mixed_prose_jcl_extracts_cards():
    from mainframe_rag.ingest.chunk import _mixed_jcl_items

    para = (
        "To allocate the dataset use this job.\n"
        "Submit it after IPL completes.\n"
        "//STEP1 EXEC PGM=IEFBR14\n"
        "//DD1 DD DSN=X,DISP=SHR\n"
        "The job ends with condition code zero."
    )
    items = _mixed_jcl_items(para)
    assert items[0] == (
        "To allocate the dataset use this job.\nSubmit it after IPL completes.",
        False,
    )
    assert ("//STEP1 EXEC PGM=IEFBR14", True) in items
    assert ("//DD1 DD DSN=X,DISP=SHR", True) in items
    assert items[-1] == ("The job ends with condition code zero.", False)
    lone = "See //see the manual for details.\nMore prose here."
    assert _mixed_jcl_items(lone) == [(lone, False)]
    # Prose/code boundaries keep the double newline; a cross-page accumulation spans both pages.
    [block] = _chunked_pages(para)
    assert block.text == (
        "To allocate the dataset use this job.\n"
        "Submit it after IPL completes.\n\n"
        "//STEP1 EXEC PGM=IEFBR14\n"
        "//DD1 DD DSN=X,DISP=SHR\n\n"
        "The job ends with condition code zero."
    )
    [across] = _chunked_pages("//A X\n//B Y", "prose tail")
    assert (across.page_start, across.page_end) == (0, 1)
    assert across.text == "//A X\n//B Y\n\nprose tail"


def test_chunk_id_pins_uuid5_namespace_and_key():
    """A literal value catches a namespace or key-format change; the first segment is the source
    revision, never the retired doc_id."""
    import uuid

    from mainframe_rag.ingest.chunk import make_chunk_id

    rev = "ibm|z/os|9.9|" + "1" * 64
    key = rev + "|Only chapter|0|0"
    assert make_chunk_id(rev, "Only chapter", 0, 0) == str(
        uuid.uuid5(uuid.NAMESPACE_URL, key)
    )
    assert make_chunk_id(rev, "Only chapter", 0, 0) == (
        "a1b5c7d0-d365-53d3-a4c2-34fbb3df953e"
    )
    assert make_chunk_id(rev, "Only chapter", 0, 0) != (
        "88bf0502-bc81-5dc1-8165-99b55e6a7835"
    ), "doc-keyed ids are retired: chunk ids are keyed by the source revision"


def test_fallback_sections_split_no_toc_book():
    """No TOC: heading leads open sections; long headingless runs window every 10 pages."""
    from mainframe_rag.ingest.chunk import FALLBACK_MAX_PAGES, fallback_sections

    pages = ["Cover page words."] + [f"1.{i} Subsection topic words here." for i in range(1, 4)]
    first = fallback_sections(pages, "Guide")
    assert [s.heading_path for s in first] == [
        "Guide",
        "Guide > 1.1 Subsection topic words here.",
        "Guide > 1.2 Subsection topic words here.",
        "Guide > 1.3 Subsection topic words here.",
    ]
    assert fallback_sections(pages, "Guide") == first
    plain = [f"Body prose page {i} with enough words." for i in range(25)]
    windowed = fallback_sections(plain, "Guide")
    assert len(windowed) == 3
    assert [(s.page_start, s.page_end) for s in windowed] == [
        (0, FALLBACK_MAX_PAGES),
        (FALLBACK_MAX_PAGES, 2 * FALLBACK_MAX_PAGES),
        (2 * FALLBACK_MAX_PAGES, 25),
    ]
    assert fallback_sections(["Only one page."], "Guide")[0].heading_path == "Guide"


def test_nested_outline_chunks_deepest_once_no_duplicates():
    from mainframe_rag.ingest.chunk import make_chunks, outline_sections
    from mainframe_rag.ingest.ibm_pdf import ParsedDoc

    parsed = ParsedDoc(
        path=__import__("pathlib").Path("nested.pdf"),
        sha256="3" * 64,
        doc_id="SA22-0000-00",
        title="Nested",
        product="z/OS",
        version="9.9",
        vendor="IBM",
        toc=[
            [1, "Chapter 1", 1],
            [2, "Section 1.1", 2],
            [3, "Sub 1.1.1", 3],
            [2, "Section 1.2", 4],
            [1, "Chapter 2", 5],
        ],
        page_count=5,
    )
    sections = outline_sections(parsed)
    assert [(s.heading_path, s.page_start, s.page_end) for s in sections] == [
        ("Chapter 1", 0, 1),
        ("Chapter 1 > Section 1.1", 1, 2),
        ("Chapter 1 > Section 1.1 > Sub 1.1.1", 2, 3),
        ("Chapter 1 > Section 1.2", 3, 4),
        ("Chapter 2", 4, 5),
    ]
    covered = [i for s in sections for i in range(s.page_start, s.page_end)]
    assert sorted(covered) == [0, 1, 2, 3, 4]

    pages = [f"Page {i} unique body text for nesting check." for i in range(5)]
    chunks = make_chunks(parsed, pages, [str(i) for i in range(5)])
    texts = [c.text for c in chunks]
    assert len(texts) == len(set(texts))
    assert any(c.heading_path.endswith("Sub 1.1.1") for c in chunks)

    # Parent and first child on one page: the intro moves to the child, no text dropped.
    same = ParsedDoc(
        path=__import__("pathlib").Path("samepage.pdf"),
        sha256="4" * 64,
        doc_id="SA22-0000-00",
        title="SamePage",
        product="z/OS",
        version="9.9",
        vendor="IBM",
        toc=[[1, "Chapter 3", 3], [2, "Section 1", 3], [3, "Functions", 3], [1, "Chapter 4", 6]],
        page_count=6,
    )
    # Pages 1-2 precede the first bookmark: body under the title.
    assert [(s.heading_path, s.page_start, s.page_end) for s in outline_sections(same)] == [
        ("SamePage", 0, 2),
        ("Chapter 3 > Section 1 > Functions", 2, 5),
        ("Chapter 4", 5, 6),
    ]
    same_pages = [f"Page {i} shared intro text." for i in range(6)]
    same_chunks = make_chunks(same, same_pages, [str(i) for i in range(6)])
    joined = "\n".join(c.text for c in same_chunks)
    for i in (2, 3, 4):
        assert f"Page {i} shared intro text." in joined
    assert len({c.text for c in same_chunks}) == len(same_chunks)


def test_skipped_child_heading_does_not_cut_parent():
    from mainframe_rag.ingest.chunk import make_chunks, outline_sections
    from mainframe_rag.ingest.ibm_pdf import ParsedDoc

    def _parsed(toc, page_count):
        return ParsedDoc(
            path=__import__("pathlib").Path("skipped.pdf"),
            sha256="5" * 64,
            doc_id="SA22-0000-00",
            title="Skipped",
            product="z/OS",
            version="9.9",
            vendor="IBM",
            toc=toc,
            page_count=page_count,
        )

    # 1. Titles ending in "index" match SKIP_ALWAYS_RE; Ch 6 still covers pages 82-87.
    p1 = _parsed(
        [
            [1, "Ch 6 Alternate indexes", 80],
            [2, "Defining an Alternate Index", 82],
            [2, "Building an Alternate Index", 85],
            [2, "Maintaining data", 88],
            [1, "Ch 7", 95],
        ],
        100,
    )
    s1 = outline_sections(p1)
    assert [(s.heading_path, s.page_start, s.page_end) for s in s1] == [
        ("Skipped", 0, 79),  # pages before the first bookmark
        ("Ch 6 Alternate indexes", 79, 87),
        ("Ch 6 Alternate indexes > Maintaining data", 87, 94),
        ("Ch 7", 94, 100),
    ]
    assert sorted({i for s in s1 for i in range(s.page_start, s.page_end)}) == list(range(100))
    pages1 = [f"Marker page {i} unique." for i in range(100)]
    joined1 = "\n".join(c.text for c in make_chunks(p1, pages1, [str(i) for i in range(100)]))
    for i in (81, 82, 83, 84, 85, 86):
        assert f"Marker page {i} unique." in joined1

    # 2. Empty title after cleaning is skipped: Chapter 1 runs to Real child.
    p2 = _parsed(
        [[1, "Chapter 1", 10], [2, "   ", 12], [2, "Real child", 15], [1, "Chapter 2", 20]],
        25,
    )
    s2 = outline_sections(p2)
    assert [(s.heading_path, s.page_start, s.page_end) for s in s2] == [
        ("Skipped", 0, 9),  # pages before the first bookmark
        ("Chapter 1", 9, 14),
        ("Chapter 1 > Real child", 14, 19),
        ("Chapter 2", 19, 25),
    ]
    assert sorted({i for s in s2 for i in range(s.page_start, s.page_end)}) == list(range(25))

    # 3. Front matter inside the limit (Contents@2) is skipped: Preface runs to Chapter 1.
    p3 = _parsed([[1, "Preface", 1], [1, "Contents", 2], [1, "Chapter 1", 6]], 20)
    s3 = outline_sections(p3)
    assert [(s.heading_path, s.page_start, s.page_end) for s in s3] == [
        ("Preface", 0, 5),
        ("Chapter 1", 5, 20),
    ]
    assert sorted({i for s in s3 for i in range(s.page_start, s.page_end)}) == list(range(20))


@pytest.mark.parametrize(
    ("labels", "expected_label"),
    [
        (["1-6", "1-7"], "1-6–1-7"),  # fully labeled: unchanged printed range
        (["", ""], ""),  # no /PageLabels: PyMuPDF returns ''
        ([None, "1"], ""),  # partial: the surviving label must not understate the span
        (["A-", "A-"], ""),  # repeated folio across a 2-page span locates nothing
        (["1-6"], ""),  # label list shorter than the span: missing page is unlabeled
        (None, ""),
        (["2", "1"], ""),  # restarted /PageLabels: never a backwards range
        (["1-12", "2-1"], "1-12–2-1"),  # chapter-folio boundary advances
        (["ix", "x"], "ix–x"),  # roman front matter advances
        (["A-9", "B-1"], "A-9–B-1"),  # appendix letter advances
        (["xii", "1-1"], ""),  # style change: no order to prove the span
    ],
)
def test_make_chunks_stores_physical_span_and_honest_label(labels, expected_label):
    """page_start/page_end are 0-based inclusive; identity still pins page_start."""
    from mainframe_rag.ingest.chunk import make_chunk_id, make_chunks
    from mainframe_rag.ingest.ibm_pdf import ParsedDoc
    from mainframe_rag.ingest.identity import source_rev_key

    parsed = ParsedDoc(
        path=__import__("pathlib").Path("span.pdf"),
        sha256="1" * 64,
        doc_id="SA22-0000-01",
        title="Span",
        product="z/OS",
        version="9.9",
        vendor="IBM",
        toc=[[1, "Only chapter", 1]],
        page_count=2,
    )
    chunks = make_chunks(parsed, ["Alpha paragraph here.", "Beta paragraph here."], labels)
    assert len(chunks) == 1
    (chunk,) = chunks
    assert (chunk.page_start, chunk.page_end) == (0, 1)
    assert chunk.page_label == expected_label
    rev = source_rev_key("IBM", "z/OS", "9.9", "1" * 64)
    assert chunk.chunk_id == make_chunk_id(rev, "Only chapter", 0, 0)


def test_make_chunks_single_labeled_page_keeps_label():
    from mainframe_rag.ingest.chunk import _page_label_range

    assert _page_label_range(["A-"]) == "A-"
    assert _page_label_range([""]) == ""
    assert _page_label_range([]) == ""


@pytest.mark.parametrize(
    "labels",
    [["1", "2", "3", "1", "2"], ["3", "1", "2"], ["1", "2", "2"], ["1-3", "1-1", "1-4"]],
)
def test_page_label_range_is_empty_unless_every_page_advances(labels):
    from mainframe_rag.ingest.chunk import _page_label_range

    assert _page_label_range(labels) == ""


def test_restarted_page_labels_never_store_an_inverted_range(tmp_path):
    """Two /PageLabels rules label pages 1,2,3,1,2,3: a span reading '2–1' stores ''."""
    import pymupdf

    path = tmp_path / "WX10-0012-00_restart.pdf"
    doc = pymupdf.open()
    for i in range(1, 7):
        doc.new_page().insert_text((72, 72), f"Widget marker PG{i:02d} plain fixture prose.")
    doc.set_toc([[1, "Intro", 1], [1, "Body", 2], [1, "Tail", 5]])
    doc.set_page_labels([
        {"startpage": 0, "prefix": "", "style": "D", "firstpagenum": 1},
        {"startpage": 3, "prefix": "", "style": "D", "firstpagenum": 1},
    ])
    doc.save(path)
    doc.close()

    by_heading = {c.heading_path: c for c in _pipeline_chunks(path)}
    assert (by_heading["Body"].page_start, by_heading["Body"].page_end) == (1, 3)
    assert by_heading["Body"].page_label == ""
    assert by_heading["Intro"].page_label == "1"
    assert by_heading["Tail"].page_label == "2\u20133"


# Generated PDFs through parse_pdf -> _extract_page_texts -> strip_chrome -> make_chunks.


def _pipeline_chunks(path):
    import pymupdf

    from mainframe_rag.ingest.run_ingest import _extract_page_texts

    parsed = parse_pdf(path)
    with pymupdf.open(path) as doc:
        texts, labels = _extract_page_texts(doc)
    return make_chunks(parsed, strip_chrome(texts), labels)


# 1-based outline page -> (level, title). "Contents" is front matter inside the
# limit; "Step Index" / "Section Index" match SKIP_ALWAYS_RE; "" is empty.
_DEEP_TOC = [
    (1, "Contents", 1),
    (1, "Chapter 1 Overview", 2),
    (2, "Section 1.1 Setup", 3),
    (3, "Part 1.1.1 Install", 4),
    (4, "Step 1.1.1.1 Unpack", 5),
    (4, "Step Index", 6),
    (4, "", 7),
    (3, "Part 1.1.2 Verify", 8),
    (2, "Section Index", 9),
    (2, "Section 1.2 Tuning", 10),
    (1, "Chapter 2 Reference", 11),
    (1, "Chapter 3 Limits", 12),
]


def _deep_outline_pdf(path, label_rules=None):
    import pymupdf

    doc = pymupdf.open()
    for i in range(1, 13):
        doc.new_page().insert_text((72, 72), f"Widget marker PG{i:02d} original fixture text.")
    doc.set_toc([[level, title, page] for level, title, page in _DEEP_TOC])
    if label_rules:
        doc.set_page_labels(label_rules)
    doc.save(path)
    doc.close()
    return path


@pytest.mark.parametrize(
    "label_rules",
    [None, [{"startpage": 4, "prefix": "", "style": "D", "firstpagenum": 1}]],
    ids=["no-pagelabels", "labels-start-after-page-0"],
)
def test_deep_outline_pdf_chunks_each_page_once_under_deepest_kept_section(tmp_path, label_rules):
    """Unlabeled or partially labeled pages never fail the document or invent a label."""
    chunks = _pipeline_chunks(_deep_outline_pdf(tmp_path / "WX10-0010-00_deep.pdf", label_rules))
    paths = {c.heading_path for c in chunks}
    deepest = "Chapter 1 Overview > Section 1.1 Setup > Part 1.1.1 Install > Step 1.1.1.1 Unpack"
    assert deepest in paths
    owner = {}
    for page in range(2, 13):  # outline pages 2..12 carry body text; page 1 is front matter
        marker = f"PG{page:02d}"
        holders = [c.heading_path for c in chunks if marker in c.text]
        assert len(holders) == 1, f"{marker} chunked {len(holders)} times"
        owner[page] = holders[0]
    assert "PG01" not in "".join(c.text for c in chunks)
    # Skipped entries' pages stay with the kept section that precedes them.
    assert owner[6] == owner[7] == deepest
    assert owner[9] == "Chapter 1 Overview > Section 1.1 Setup > Part 1.1.2 Verify"
    assert owner[10] == "Chapter 1 Overview > Section 1.2 Tuning"
    assert owner[12] == "Chapter 3 Limits"
    by_start = {c.page_start: c for c in chunks}
    if label_rules is None:
        assert {c.page_label for c in chunks} == {""}
    else:
        # Pages 0-3 precede the first label rule: no label, never a guess.
        assert all(c.page_label == "" for c in chunks if c.page_start < 4)
        assert by_start[10].page_label == "7" and by_start[11].page_label == "8"


def _prose_pdf(path, toc, pages=5):
    import pymupdf

    doc = pymupdf.open()
    for i in range(1, pages + 1):
        doc.new_page().insert_text(
            (72, 72), f"Widget marker PG{i:02d} describes the fixture queue in plain prose."
        )
    doc.set_toc(toc)
    doc.set_metadata({"title": "Widget Queue Guide"})
    doc.save(path)
    doc.close()
    return path


@pytest.mark.parametrize(
    ("toc", "dropped", "owners"),
    [
        # One late bookmark. Pages 1-4 have no entry at all.
        ([[1, "Appendix A", 5]], set(), {1: "Widget Queue Guide", 4: "Widget Queue Guide",
                                         5: "Appendix A"}),
        # Named front matter inside the limit (max(2, 0.15 * 5) = 2) is still
        # skipped; the pages it would claim past the limit are body.
        ([[1, "Contents", 1], [1, "Appendix A", 5]], {1, 2},
         {3: "Widget Queue Guide", 4: "Widget Queue Guide", 5: "Appendix A"}),
        # Every entry skipped: the document must not vanish.
        ([[1, "Contents", 1]], {1, 2}, {3: "Widget Queue Guide", 5: "Widget Queue Guide"}),
        # An always-skipped heading before the first kept entry.
        ([[1, "Notices", 1], [1, "Chapter 1", 4]], {1, 2},
         {3: "Widget Queue Guide", 4: "Chapter 1", 5: "Chapter 1"}),
        # An un-bookmarked cover before the named front matter.
        ([[1, "Contents", 2], [1, "Chapter 1", 3]], {2},
         {1: "Widget Queue Guide", 3: "Chapter 1"}),
    ],
    ids=["late-entry", "front-matter-then-late-entry", "all-skipped", "notices-first",
         "cover-then-contents"],
)
def test_partial_outline_chunks_every_body_page(tmp_path, toc, dropped, owners):
    """Only named front matter inside the limit is skipped; pages no kept entry covers go
    under the document title."""
    chunks = _pipeline_chunks(_prose_pdf(tmp_path / "WX10-0011-00_partial.pdf", toc))
    for page in range(1, 6):
        holders = [c.heading_path for c in chunks if f"PG{page:02d}" in c.text]
        assert len(holders) == (0 if page in dropped else 1), f"PG{page:02d}: {holders}"
        if page in owners:
            assert holders == [owners[page]]


def _table_pdf(path):
    """Each column is drawn whole, so plain extraction yields column lists, not rows."""
    import pymupdf

    columns = [
        ("Parameter", ["MAXJOBS", "MAXUSERS", "MAXWAIT", "MAXQ"]),
        ("Default", ["200", "50", "30", "10"]),
        ("Meaning", ["Maximum queued jobs", "Maximum signed on users",
                     "Seconds before timeout", "Queue depth"]),
    ]
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 60), "Chapter 1 Limits", fontsize=12)
    x = 72
    for head, cells in columns:
        page.insert_text((x, 100), head, fontsize=10)
        for row, cell in enumerate(cells, start=1):
            page.insert_text((x, 100 + 14 * row), cell, fontsize=10)
        x += 140
    doc.set_toc([[1, "Chapter 1 Limits", 1]])
    doc.save(path)
    doc.close()
    return path


_TABLE_ROWS = [
    ("MAXJOBS", "200", "Maximum queued jobs"),
    ("MAXUSERS", "50", "Maximum signed on users"),
    ("MAXWAIT", "30", "Seconds before timeout"),
    ("MAXQ", "10", "Queue depth"),
]


def test_column_major_table_pdf_keeps_text_cells_and_location(tmp_path):
    chunks = _pipeline_chunks(_table_pdf(tmp_path / "WX10-0011-00_table.pdf"))
    assert [(c.heading_path, c.page_start) for c in chunks] == [("Chapter 1 Limits", 0)]
    text = chunks[0].text
    for head in ("Parameter", "Default", "Meaning"):
        assert head in text
    for name, _default, meaning in _TABLE_ROWS:
        assert name in text and meaning in text
    lines = text.splitlines()
    for name, default, meaning in _TABLE_ROWS:
        assert f"{name}  {default}  {meaning}" in lines
    assert "Parameter  Default  Meaning" in lines
    order = [lines.index(f"{n}  {d}  {m}") for n, d, m in _TABLE_ROWS]
    assert order == sorted(order)


def _split_table_pdf(path, rows):
    """One column-major table, drawn column by column on a tall page, long enough to split."""
    import pymupdf

    doc = pymupdf.open()
    page = doc.new_page(height=60 + 14 * (len(rows) + 6))
    page.insert_text((72, 60), "Chapter 1 Limits", fontsize=12)
    for c in range(len(rows[0])):
        for r, row in enumerate(rows):
            page.insert_text((72 + 140 * c, 100 + 14 * r), row[c], fontsize=10)
    doc.set_toc([[1, "Chapter 1 Limits", 1]])
    doc.save(path)
    doc.close()
    return path


def test_rebuilt_table_rows_are_typed_table_stored_whole_and_carry_their_header(tmp_path):
    rows = [("Parameter", "Default", "Meaning")]
    rows += [(f"PARM{i:03d}", str(10 * i), f"Meaning of value {i}") for i in range(160)]
    chunks = _pipeline_chunks(_split_table_pdf(tmp_path / "WX10-0020-00_split.pdf", rows))
    want = {" ".join(row) for row in rows}
    holding = [c for c in chunks if any(ln.startswith("PARM") for ln in c.text.splitlines())]
    assert len(holding) > 1, "the table must need several chunks or the test is vacuous"
    assert {c.chunk_type for c in holding} == {"table"}
    stored = {" ".join(ln.split()) for c in holding for ln in c.text.splitlines() if ln.startswith("PARM")}
    assert stored == want - {" ".join(rows[0])}, "a row was cut or changed"
    assert {" ".join(c.text.splitlines()[0].split()) for c in holding[1:]} == {" ".join(rows[0])}


def test_a_split_column_table_opens_each_continuation_chunk_with_its_heading_row():
    table = _table_para(200)
    chunks = _chunked_pages(table)
    assert len(chunks) > 2
    assert all(c.text.startswith(table.splitlines()[0] + "\n") for c in chunks)
    # A first row that names no table heading is a data row: nothing is carried.
    first, *rest = table.splitlines()[1:]
    later = _chunked_pages("\n".join([first, *rest]))[1:]
    assert later and not any(c.text.startswith(first + "\n") for c in later)


def test_a_bar_row_holding_a_code_mark_stays_a_row_of_its_table():
    """A cell may hold a JCL comment card or a semicolon: no code rule cuts a row, in either of
    the Word tool's forms (one paragraph of rows, with its header carried; one row per paragraph,
    each row standing alone, where only the prose overlap opening a chunk is a part of a row)."""
    header = "| Card | Meaning |"
    rows = [f"| //S{i:03d} EXEC | step {i}; data follows and /* ends it |" for i in range(90)]
    for page, carried in (("\n".join([header, *rows]), True), ("\n\n".join([header, *rows]), False)):
        chunks = _chunked_pages(page)
        assert len(chunks) > 1
        if carried:
            assert all(c.text.startswith(header + "\n") for c in chunks)
        else:
            assert not any(c.text.startswith(header + "\n") for c in chunks[1:])
        lines = [line for n, c in enumerate(chunks) for line in c.text.splitlines()[1 if n and not carried else 0 :] if line]
        assert set(lines) == {header, *rows}


def test_a_row_over_the_size_limit_is_split_by_size_and_every_piece_reaches_the_answer():
    """No table rule makes a chunk too big to pack: a row within the limit is whole; a longer row
    is cut into SECTION_MAX_CHARS pieces in order, each piece opening a chunk that carries its
    table's header. Rows of 3,000, 3,600, 4,100 and 9,000 characters in a headed bar table, a
    step table (one row per paragraph, a code mark in a cell) and a headed column table (the form
    the PDF extractor rebuilds). Every piece must be inside what answer packing takes."""
    from mainframe_rag.agent.answer import _select_range
    from mainframe_rag.ingest.chunk import SECTION_MAX_CHARS, SPLIT_OVERLAP_CHARS, units_for_text

    def filler(n: int, key: str) -> str:
        words = (f"{key} keeps the archive pool count and the restart window. " * (n // 40 + 2))
        return words[:n]

    sizes = (3000, 3600, 4100, 9000)
    bar_head = "| Name | Purpose |"
    bar = [f"| B{n} | {filler(n - 8 - len(str(n)), f'b{n}')} |" for n in sizes]
    step = [f"| S{n} | {filler(n - 22 - len(str(n)), f's{n}')}; then /* ends |" for n in sizes]
    col_head = "Parameter  Default  Meaning"
    col = [f"C{n}  {n}  {filler(n - 5 - 2 * len(str(n)), f'c{n}')}" for n in sizes]
    assert [len(r) for r in (*bar, *step, *col)] == [*sizes] * 3
    page = "\n\n".join(["\n".join([bar_head, *bar]), bar_head, *step, "\n".join([col_head, *col])])
    chunks = _chunked_pages(page)
    bound = SECTION_MAX_CHARS + SPLIT_OVERLAP_CHARS
    assert max(len(c.text) for c in chunks) <= bound
    taken = []
    for c in chunks:
        text = c.text.strip()
        spans = tuple(c.units) if c.units is not None else units_for_text(text)
        selected = _select_range(text, spans, 4000, None)
        assert selected is not None, f"chunk {c.ordinal} cannot be packed"
        taken.append(text[selected[0] : selected[1]])
    for head, rows in ((bar_head, bar), (None, step), (col_head, col)):
        for row in rows:
            pieces = [row] if len(row) <= SECTION_MAX_CHARS else [
                row[i : i + SECTION_MAX_CHARS] for i in range(0, len(row), SECTION_MAX_CHARS)
            ]
            for piece in pieces:
                holder = [t for t in taken if piece.strip() in t]  # packing reads stripped text
                assert holder, f"a piece of {row[:8]!r} is not packable"
                if head is not None and len(row) > SECTION_MAX_CHARS:
                    assert any(t.startswith(head + "\n") for t in holder), f"{row[:8]!r} piece lacks its header"


def test_a_piece_of_a_long_row_carries_the_header_only_where_the_two_fit():
    from mainframe_rag.ingest.chunk import SECTION_MAX_CHARS, SPLIT_OVERLAP_CHARS

    head = "| Name | " + "the purpose of this column, written out at length " * 10 + "|"
    row = "| R1 | " + "keeps the archive pool count and the restart window " * 170 + "|"
    assert len(head) > SPLIT_OVERLAP_CHARS and len(row) > 2 * SECTION_MAX_CHARS
    chunks = _chunked_pages(f"{head}\n| R0 | short |\n{row}")
    pieces = [row[i : i + SECTION_MAX_CHARS] for i in range(0, len(row), SECTION_MAX_CHARS)]
    for piece in pieces:
        holder = next(c for c in chunks if piece.strip() in c.text)
        carried = holder.text.startswith(head + "\n")
        assert carried is (len(head) + 1 + len(piece) <= SECTION_MAX_CHARS + SPLIT_OVERLAP_CHARS)
        assert len(holder.text) <= SECTION_MAX_CHARS + SPLIT_OVERLAP_CHARS


def test_an_overlap_never_opens_a_chunk_with_rows_of_a_table_that_has_ended():
    """A table, a short note, then a long paragraph: the chunk the paragraph opens does not
    begin with the table's last rows standing without their header."""
    header = "| Volume | Pool |"
    rows = [f"| VOL{i:03d} | pool {i} holds the nightly archive copies of the batch window jobs |" for i in range(38)]
    note = "Short note."
    prose = "The archive pools rotate weekly. " * 40
    chunks = _chunked_pages("\n".join([header, *rows]) + "\n\n" + note + "\n\n" + prose)
    assert len(chunks) == 2 and prose.strip() in chunks[1].text
    assert [line for line in chunks[1].text.splitlines() if line in rows] == []


def test_an_overlap_starting_on_a_row_boundary_never_opens_a_chunk_without_its_heading_row():
    """Two pieces of a column table, each under its heading row; the sizes put the start of the
    400-character overlap exactly on a row of the first piece. Every row a chunk holds stands
    under a heading row in that chunk."""
    head = "Parameter  Default  Meaning"
    first = [f"PRM{i:03d}  {i * 7}  limit {i} for the queue" + "x" * (i * 2 % 5) for i in range(85)]
    second = [f"PRM{i:03d}  {i * 7}  limit {i} for the queue" for i in range(85, 145)]
    from mainframe_rag.ingest.chunk import SPLIT_OVERLAP_CHARS

    chunks = _chunked_pages("\n".join([head, *first]) + "\n\n" + "\n".join([head, *second]))
    assert len(chunks) > 1
    tail = chunks[0].text[-SPLIT_OVERLAP_CHARS:]
    assert tail.startswith(("PRM", "\n")), "the sizes no longer put the overlap's start on a row boundary"
    for chunk in chunks:
        lines = chunk.text.split("\n")
        rows = [n for n, line in enumerate(lines) if line.startswith("PRM")]
        assert rows and head in lines[: rows[0]], f"chunk {chunk.ordinal} opens on rows without the heading row"


def _change_bar_pdf(path):
    import pymupdf

    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 60), "Chapter 1 Limits", fontsize=12)
    y = 100
    for i in range(6):
        page.insert_text((50, y), "|", fontsize=10)
        page.insert_text((72, y), f"Revised sentence {i} about the widget limit.", fontsize=10)
        y += 14
    for _ in range(8):
        page.insert_text((50, y), "|", fontsize=10)
        y += 12
    doc.set_toc([[1, "Chapter 1 Limits", 1]])
    doc.save(path)
    doc.close()
    return path


def test_change_bar_pdf_keeps_prose_in_order(tmp_path):
    (chunk,) = _pipeline_chunks(_change_bar_pdf(tmp_path / "WX10-0012-00_bars.pdf"))
    assert chunk.heading_path == "Chapter 1 Limits"
    prose = [ln for ln in chunk.text.splitlines() if ln.startswith("Revised sentence")]
    assert prose == [f"Revised sentence {i} about the widget limit." for i in range(6)]
    assert not [ln for ln in chunk.text.splitlines() if ln.strip() == "|"]


def _bars_beside(page, bar_x, text_x, y0, lines, leading=14):
    for i, line in enumerate(lines):
        page.insert_text((bar_x, y0 + leading * i), "|", fontsize=10)
        page.insert_text((text_x, y0 + leading * i), line, fontsize=10)


def test_change_bars_past_ten_percent_beside_hanging_headings_are_removed(tmp_path):
    prose = [f"Revised sentence {i} about the widget limit." for i in range(5)]

    def draw(page):
        page.insert_text((40, 86), "Hanging heading", fontsize=11)
        _bars_beside(page, 64, 160, 100, prose)

    (chunk,) = _pipeline_chunks(_one_page_pdf(tmp_path / "WX10-0013-00_hang.pdf", draw))
    assert not [ln for ln in chunk.text.splitlines() if ln.strip() == "|"]
    assert [ln for ln in chunk.text.splitlines() if ln.startswith("Revised")] == prose


def test_change_bars_in_a_column_gutter_are_removed(tmp_path):
    left = [f"Left column sentence {i} stays as it was." for i in range(5)]
    right = [f"Right column sentence {i} was revised." for i in range(5)]

    def draw(page):
        for i, line in enumerate(left):
            page.insert_text((60, 100 + 14 * i), line, fontsize=9)
        _bars_beside(page, 300, 312, 100, right)

    (chunk,) = _pipeline_chunks(_one_page_pdf(tmp_path / "WX10-0014-00_gutter.pdf", draw))
    lines = chunk.text.splitlines()
    assert not [ln for ln in lines if ln.strip() == "|"]
    assert all(s in lines for s in left + right)


def test_gutter_bars_beside_table_cells_are_kept(tmp_path):
    cells = ["LFAREA", "PROGxx", "IEASYSxx", "SMFPRMxx", "CONSOLxx"]

    def draw(page):
        for i, cell in enumerate(cells):
            page.insert_text((60, 100 + 14 * i), cell, fontsize=10)
        _bars_beside(page, 300, 312, 100, [f"value {i}" for i in range(5)])

    (chunk,) = _pipeline_chunks(_one_page_pdf(tmp_path / "WX10-0015-00_cells.pdf", draw))
    assert chunk.text.splitlines().count("|") == 5


def test_gutter_bars_beside_table_prose_cells_are_removed(tmp_path):
    keys = ["LFAREA", "PROGxx", "IEASYSxx", "SMFPRMxx", "CONSOLxx"]
    sentences = [f"Setting {i} controls the storage limit." for i in range(5)]

    def draw(page):
        for i, key in enumerate(keys):
            page.insert_text((60, 100 + 14 * i), key, fontsize=10)
        _bars_beside(page, 200, 212, 100, sentences)

    (chunk,) = _pipeline_chunks(_one_page_pdf(tmp_path / "WX10-0016-00_prose_cells.pdf", draw))
    lines = chunk.text.splitlines()
    assert "|" not in [ln.strip() for ln in lines]
    assert all(any(s in ln for ln in lines) for s in sentences + keys)


def _draw_columns(page, columns, x0=72, y0=100, step=140, leading=14, wrapped=()):
    """'|' in a cell starts a continuation line; rows in `wrapped` (0-based) reserve one extra
    line in every column."""
    for c, (head, cells) in enumerate(columns):
        x = x0 + step * c
        page.insert_text((x, y0), head, fontsize=10)
        for row, cell in enumerate(cells):
            top = y0 + leading * (row + 1 + sum(1 for w in wrapped if w < row))
            for k, piece in enumerate(cell.split("|")):
                page.insert_text((x, top + leading * k), piece, fontsize=10)


def _one_page_pdf(path, draw):
    import pymupdf

    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 60), "Chapter 1 Limits", fontsize=12)
    draw(page)
    doc.set_toc([[1, "Chapter 1 Limits", 1]])
    doc.save(path)
    doc.close()
    return path


def test_column_major_wrapped_rows_and_repeated_headers(tmp_path):
    cols = [
        ("Name", ["ALPHA", "BETA", "Name", "GAMMA", "DELTA"]),
        ("Value", ["11", "22", "Value", "33", "44"]),
        ("Note", ["first note", "second note|continues here", "Note", "third note", "fourth note"]),
    ]
    path = _one_page_pdf(
        tmp_path / "WX10-0013-00_wrap.pdf",
        lambda page: _draw_columns(page, cols, wrapped=(1,)),
    )
    (chunk,) = _pipeline_chunks(path)
    lines = chunk.text.splitlines()
    for row in ("ALPHA  11  first note", "BETA  22  second note", "GAMMA  33  third note",
                "DELTA  44  fourth note"):
        assert row in lines, row
    assert lines.count("Name  Value  Note") == 2  # header + repeat, both whole rows
    assert "continues here" in lines  # wrapped tail kept, directly after its row
    assert lines.index("continues here") == lines.index("BETA  22  second note") + 1
    # The row rebuild only reorders words: none added or lost.
    import collections

    ((plain, extracted),) = _plain_vs_extracted(path)
    assert extracted != plain
    assert collections.Counter(extracted.split()) == collections.Counter(plain.split())


def test_prose_beside_table_is_not_merged_into_rows(tmp_path):
    cols = [
        ("Key", ["K1", "K2", "K3"]),
        ("Val", ["7", "8", "9"]),
    ]

    def draw(page):
        import pymupdf

        _draw_columns(page, cols, step=60)
        page.insert_textbox(
            pymupdf.Rect(260, 90, 540, 200),
            "This sidebar paragraph explains in ordinary running prose how the "
            "listed keys are chosen and why their values matter to operators.",
            fontsize=10,
        )

    (chunk,) = _pipeline_chunks(_one_page_pdf(tmp_path / "WX10-0014-00_side.pdf", draw))
    lines = chunk.text.splitlines()
    for row in ("K1  7", "K2  8", "K3  9"):
        assert row in lines
    prose = " ".join(ln for ln in lines if ln not in {"Key  Val", "K1  7", "K2  8", "K3  9"})
    assert "This sidebar paragraph explains in ordinary running prose how the" in prose


def _plain_vs_extracted(path):
    import pymupdf

    from mainframe_rag.ingest.ibm_pdf import extract_page_text

    with pymupdf.open(path) as doc:
        return [(p.get_text(), extract_page_text(p)) for p in doc]


def test_multicolumn_prose_extraction_is_byte_identical_to_plain(tmp_path):
    import pymupdf

    doc = pymupdf.open()
    boxed = doc.new_page()
    for rect, text in (
        (pymupdf.Rect(50, 50, 280, 200), "Left column paragraph one. " * 12),
        (pymupdf.Rect(310, 50, 540, 200), "Right column paragraph one. " * 12),
        (pymupdf.Rect(50, 230, 280, 400), "Left column paragraph two. " * 12),
        (pymupdf.Rect(310, 230, 540, 400), "Right column paragraph two. " * 12),
    ):
        boxed.insert_textbox(rect, text, fontsize=10)
    lined = doc.new_page()
    for col, x in (("Left", 50), ("Right", 310)):
        for i in range(10):
            lined.insert_text((x, 100 + 12 * i), f"{col} line {i} of the {col} column text here", fontsize=10)
    single = doc.new_page()
    for i in range(10):
        single.insert_text((72, 100 + 14 * i), f"Single column sentence number {i} runs the full width.", fontsize=10)
    path = tmp_path / "WX10-0015-00_prose.pdf"
    doc.save(path)
    doc.close()
    pairs = _plain_vs_extracted(path)
    assert len(pairs) == 3
    for plain, extracted in pairs:
        assert extracted == plain


def test_row_major_drawn_table_cells_share_a_line(tmp_path):
    rows = [("Name", "Value", "Note"), ("A1", "1", "one"), ("B2", "2", "two"), ("C3", "3", "three")]

    def draw(page):
        for r, cells in enumerate(rows):
            for c, cell in enumerate(cells):
                page.insert_text((72 + 140 * c, 100 + 14 * r), cell, fontsize=10)

    (chunk,) = _pipeline_chunks(_one_page_pdf(tmp_path / "WX10-0016-00_rowmajor.pdf", draw))
    lines = chunk.text.splitlines()
    for r in rows:
        assert "  ".join(r) in lines


def test_lone_header_pair_on_one_baseline_is_not_merged(tmp_path):

    def draw(page):
        page.insert_text((72, 780), "Widget Guide", fontsize=9)
        page.insert_text((480, 780), "Page 3", fontsize=9)
        page.insert_text((72, 100), "Plain body sentence one.", fontsize=10)

    ((plain, extracted),) = _plain_vs_extracted(_one_page_pdf(tmp_path / "WX10-0018-00_hdr.pdf", draw))
    assert extracted == plain


@pytest.mark.parametrize("columns", [
    (["If the system fails,", "do not restart it.", "First preserve the dump.", "Then call the owner."],
     ["During normal scheduled work,", "restart is usually permitted.", "Check the approved window.", "Record the completed action."]),
])
def test_short_independent_column_procedures_keep_original_sequence(tmp_path, columns):
    import pymupdf

    from mainframe_rag.ingest.ibm_pdf import extract_page_text

    with pymupdf.open() as doc:
        page = doc.new_page(width=612, height=792)
        for x, lines in zip((55, 325), columns, strict=True):
            page.insert_text((x, 90), "\n".join(lines), fontsize=12, lineheight=1.5)
        assert extract_page_text(page) == page.get_text()
        path = tmp_path / "independent-procedures.pdf"
        doc.save(path)
    joined = "\n".join(c.text for c in _pipeline_chunks(path))
    for lines in columns:
        assert "\n".join(lines) in joined


def test_short_prose_beside_captioned_table_keeps_associations(tmp_path):
    cols = [("Key", ["K1", "K2", "K3"]), ("Value", ["7", "8", "9"])]
    sidebar = ["If the system fails,", "do not restart it.", "First preserve the dump.", "Then call the owner."]

    def draw(page):
        page.insert_text((72, 82), "Table 1. Approved limits", fontsize=10)
        _draw_columns(page, cols, step=60)
        page.insert_text((325, 100), "\n".join(sidebar), fontsize=10, lineheight=1.4)

    (chunk,) = _pipeline_chunks(_one_page_pdf(tmp_path / "caption-sidebar.pdf", draw))
    lines = chunk.text.splitlines()
    assert "Table 1. Approved limits" in lines
    assert all(row in lines for row in ("Key  Value", "K1  7", "K2  8", "K3  9"))
    assert "\n".join(sidebar) in chunk.text
    assert lines.index("Table 1. Approved limits") < lines.index("Key  Value")


def test_centered_multiword_headings_keep_wrapped_row_associations(tmp_path):
    columns = [
        (84, 72, "Parameter name", ["MAXJOBS", "RESVBUF", "DYNALLOC"]),
        (234, 250, "Default value", ["200", "64", "32"]),
        (370, 350, "Description", ["Maximum queued jobs.", "Reserved buffers|continues here.", "Allocation slots."]),
    ]

    def draw(page):
        page.insert_text((72, 70), "Table 1. Original example", fontsize=10)
        for heading_x, data_x, heading, values in columns:
            page.insert_text((heading_x, 100), heading, fontsize=10)
            for row, value in enumerate(values):
                y = 114 + 14 * (row + int(row > 1))
                for continuation, line in enumerate(value.split("|")):
                    page.insert_text((data_x, y + 14 * continuation), line, fontsize=10)
        for row, line in enumerate(["Keep this note.", "Read before use.", "Then proceed."]):
            page.insert_text((510, 114 + 14 * row), line, fontsize=10)

    (chunk,) = _pipeline_chunks(_one_page_pdf(tmp_path / "centered-heading-table.pdf", draw))
    lines = chunk.text.splitlines()
    for expected in ["MAXJOBS  200  Maximum queued jobs.", "RESVBUF  64  Reserved buffers", "DYNALLOC  32  Allocation slots."]:
        assert expected in lines
    assert lines.index("continues here.") == lines.index("RESVBUF  64  Reserved buffers") + 1
    assert chunk.text.index("Table 1. Original example") < chunk.text.index("MAXJOBS  200")
    assert "Keep this note.\nRead before use.\nThen proceed." in chunk.text


def test_overlapping_headings_cannot_share_one_inferred_data_column(tmp_path):
    def draw(page):
        for x, heading in [(84, "Parameter"), (110, "Value"), (350, "Description")]:
            page.insert_text((x, 100), heading, fontsize=10)
        for x, values in [(116, ["K1", "K2", "K3"]), (250, ["200", "64", "32"]),
                          (350, ["First limit", "Second limit", "Third limit"])]:
            for row, value in enumerate(values):
                page.insert_text((x, 114 + 14 * row), value, fontsize=10)

    ((plain, extracted),) = _plain_vs_extracted(_one_page_pdf(tmp_path / "ambiguous-headings.pdf", draw))
    assert extracted == plain


def test_standalone_diagram_bar_in_body_is_preserved(tmp_path):
    def draw(page):
        for y, text in ((100, "Input"), (114, "|"), (128, "Output")):
            page.insert_text((220, y), text, fontsize=10)
        page.insert_text((50, 114), "|", fontsize=10)  # one glyph alone is not a change-bar run

    ((plain, extracted),) = _plain_vs_extracted(_one_page_pdf(tmp_path / "diagram.pdf", draw))
    assert extracted == plain
    (chunk,) = _pipeline_chunks(tmp_path / "diagram.pdf")
    assert "Input\n|\nOutput" in chunk.text and chunk.text.splitlines().count("|") == 2


@pytest.mark.parametrize(("font", "labels"), [
    ("cour", ["branch alpha", "branch beta", "branch gamma"]),
])
def test_margin_positioned_diagram_wall_keeps_its_bars(tmp_path, font, labels):
    def draw(page):
        for y, label in zip((90, 106, 122), labels, strict=True):
            page.insert_text((40, y), "|", fontsize=12, fontname=font)
            page.insert_text((80, y), label, fontsize=12, fontname=font)

    ((plain, extracted),) = _plain_vs_extracted(_one_page_pdf(tmp_path / "margin-wall.pdf", draw))
    assert extracted == plain and extracted.splitlines().count("|") == 3


def test_table_associations_round_trip_through_stored_and_queried_payload(tmp_path):
    from contextlib import closing

    from qdrant_client import QdrantClient, models

    from mainframe_rag.config import Settings
    from mainframe_rag.ingest.qdrant_io import upsert_chunks

    path = _table_pdf(tmp_path / "original-table.pdf")
    chunks = _pipeline_chunks(path)
    settings = Settings(qdrant_collection="fidelity", dense_dim=2, _env_file=None)
    with closing(QdrantClient(":memory:")) as client:
        client.create_collection("fidelity", vectors_config={"dense": models.VectorParams(size=2, distance=models.Distance.COSINE)},
                                 sparse_vectors_config={"bm25": models.SparseVectorParams()})
        upsert_chunks(client, settings, parse_pdf(path), chunks,
                      [([1.0, 0.0], ([1], [1.0])) for _ in chunks])
        stored = client.retrieve("fidelity", ids=[chunks[0].chunk_id], with_payload=True)[0]
        hit = client.query_points("fidelity", using="dense", query=[1.0, 0.0], with_payload=True).points[0]
        assert stored.id == hit.id == chunks[0].chunk_id
        assert stored.payload == hit.payload
        lines = hit.payload["text"].splitlines()
        assert "Parameter  Default  Meaning" in lines
        for name, default, meaning in _TABLE_ROWS:
            assert f"{name}  {default}  {meaning}" in lines
        assert hit.payload["page_start"] == hit.payload["page_end"] == 0


# --- Same-page bookmarks: when page text shows their title lines in outline order, each
# same-page bookmark gets its own character range; otherwise the page stays whole.


def _parsed_doc(toc, page_count, name="widget-messages"):
    from mainframe_rag.ingest.ibm_pdf import ParsedDoc

    return ParsedDoc(
        path=__import__("pathlib").Path(f"{name}.pdf"),
        sha256="7" * 64,
        doc_id=name,
        title="Widget Messages",
        product="Widget",
        version="1.0",
        vendor="Example",
        toc=toc,
        page_count=page_count,
    )


_MSG_PAGE = (
    "WID101E\nWIDGET TABLE FULL\nExplanation: The widget table has no free slot.\n"
    "See message WID103E for the related limit.\n"
    "WID102E\nWIDGET NAME INVALID\nExplanation: The name has a character outside A-Z.\n"
    "WID103E\nWIDGET LIMIT REACHED\nExplanation: The configured widget limit was reached.\n"
)


def test_same_page_bookmarks_each_get_their_own_section():
    toc = [
        [1, "Widget messages", 1],
        [2, "WID100E to WID199E", 2],
        [3, "WID101E", 2],
        [3, "WID102E", 2],
        [3, "WID103E", 2],
        [3, "WID104E", 3],
    ]
    pages = ["Overview of widget messages.", "WID100E to WID199E\n" + _MSG_PAGE, "WID104E\nWIDGET OFFLINE\n"]
    sections = outline_sections(_parsed_doc(toc, 3), pages)
    prefix = "Widget messages > WID100E to WID199E > "
    assert [(s.heading_path, s.page_start, s.page_end) for s in sections] == [
        ("Widget messages", 0, 1),
        # The range header shares the page with its first child: it folds into WID101E.
        (prefix + "WID101E", 1, 2),
        (prefix + "WID102E", 1, 2),
        (prefix + "WID103E", 1, 2),
        (prefix + "WID104E", 2, 3),
    ]
    # The shared page is cut exactly once per bookmark: no byte lost or repeated.
    shared = [s for s in sections if s.page_start == 1]
    assert "".join(pages[1][s.start_char : s.end_char] for s in shared) == pages[1]

    chunks = make_chunks(_parsed_doc(toc, 3), pages, ["1", "2", "3"])
    by_leaf = {c.heading_path.rsplit(" > ", 1)[-1]: c for c in chunks}
    for msg in ("WID101E", "WID102E", "WID103E"):
        chunk = by_leaf[msg]
        assert chunk.text.splitlines()[0 if msg != "WID101E" else 1] == msg
        assert chunk.page_label == "2"
    # A cross-reference is not a definition and does not move the cut.
    assert "WID102E" not in by_leaf["WID101E"].text
    assert "See message WID103E" in by_leaf["WID101E"].text
    assert by_leaf["WID103E"].text.startswith("WID103E\nWIDGET LIMIT REACHED")
    assert len({c.chunk_id for c in chunks}) == len(chunks)
    assert [c.chunk_id for c in chunks] == [c.chunk_id for c in make_chunks(_parsed_doc(toc, 3), pages, ["1", "2", "3"])]


@pytest.mark.parametrize(
    "page, why",
    [
        ("WID101E\nA.\nWID103E\nC.\n", "a later bookmark's title line is missing"),
        ("WID101E\nA.\nWID103E\nC.\nWID102E\nB.\n", "title lines out of outline order"),
    ],
)
def test_same_page_bookmarks_fall_back_to_the_whole_page(page, why):
    toc = [[1, "WID101E", 1], [1, "WID102E", 1], [1, "WID103E", 1]]
    sections = outline_sections(_parsed_doc(toc, 1), [page])
    assert [(s.heading_path, s.start_char, s.end_char) for s in sections] == [("WID103E", 0, None)], why


def test_same_page_split_needs_page_text_and_distinct_headings():
    toc = [[1, "WID101E", 1], [1, "WID102E", 1]]
    page = "WID101E\nA.\nWID102E\nB.\n"
    # Callers without page text keep the page-granular behavior.
    assert [s.heading_path for s in outline_sections(_parsed_doc(toc, 1))] == ["WID102E"]
    # Two identical headings on one page would mint one chunk key twice.
    dup = [[1, "Notes", 1], [1, "Notes", 1]]
    assert [s.heading_path for s in outline_sections(_parsed_doc(dup, 1), ["Notes\nA.\nNotes\nB.\n"])] == ["Notes"]
    # A piece holding only its own title line folds into the next bookmark.
    bare = outline_sections(_parsed_doc(toc, 1), ["WID101E\nWID102E\nB.\n"])
    assert [(s.heading_path, s.start_char) for s in bare] == [("WID102E", 0)]
    split = outline_sections(_parsed_doc(toc, 1), [page])
    assert [(s.heading_path, page[s.start_char : s.end_char]) for s in split] == [
        ("WID101E", "WID101E\nA.\n"),
        ("WID102E", "WID102E\nB.\n"),
    ]


def test_same_page_message_bookmarks_end_to_end(tmp_path):
    import pymupdf

    from mainframe_rag.ingest.ibm_pdf import _extract_page_texts

    path = tmp_path / "widget-messages.pdf"
    doc = pymupdf.open()
    bodies = [
        ["Widget messages", "This part lists the widget messages."],
        ["WID101E", "WIDGET TABLE FULL", "Explanation: The widget table has no free slot.",
         "WID102E", "WIDGET NAME INVALID", "Explanation: The name has a character outside A-Z.",
         "WID103E", "WIDGET LIMIT REACHED", "Explanation: The configured widget limit was reached."],
        ["WID104E", "WIDGET OFFLINE", "Explanation: The widget server stopped responding."],
    ]
    for lines in bodies:
        page = doc.new_page()
        for i, line in enumerate(lines):
            page.insert_text((72, 90 + 18 * i), line, fontsize=11)
    doc.set_toc([[1, "Widget messages", 1], [2, "WID101E", 2], [2, "WID102E", 2], [2, "WID103E", 2], [2, "WID104E", 3]])
    doc.save(path)
    doc.close()

    parsed = parse_pdf(path)
    doc = pymupdf.open(path)
    try:
        texts, labels = _extract_page_texts(doc)
    finally:
        doc.close()
    chunks = make_chunks(parsed, strip_chrome(texts), labels)
    cited = {c.heading_path: c for c in chunks}
    for msg in ("WID101E", "WID102E", "WID103E", "WID104E"):
        chunk = cited[f"Widget messages > {msg}"]
        assert chunk.chunk_type == "message"
        assert chunk.text.startswith(msg)
        assert [m for m in chunk.message_ids if m.startswith("WID")] == [msg]
    assert sum(c.text.count("Explanation:") for c in chunks) == 4


def test_recurring_subsection_titles_do_not_open_pieces():
    """Titles repeated under every entry stay with it, avoiding tiny context-free duplicates."""
    toc = [
        [1, "Macros", 1],
        [2, "WIDGETA", 2], [3, "Restrictions", 2], [3, "Performance implications", 2],
        [2, "WIDGETB", 2], [3, "Restrictions", 2], [3, "Performance implications", 2],
        [2, "WIDGETC", 3],
    ]
    page = (
        "WIDGETA\nAllocates a widget.\nRestrictions\nNone.\nPerformance implications\nNone.\n"
        "WIDGETB\nFrees a widget.\nRestrictions\nNone.\nPerformance implications\nNone.\n"
    )
    pages = ["Macro overview.", page, "WIDGETC\nResets a widget.\n"]
    sections = outline_sections(_parsed_doc(toc, 3), pages)
    shared = [s for s in sections if s.page_start == 1]
    assert [s.heading_path for s in shared] == ["Macros > WIDGETA", "Macros > WIDGETB"]
    assert [page[s.start_char : s.end_char] for s in shared] == [
        "WIDGETA\nAllocates a widget.\nRestrictions\nNone.\nPerformance implications\nNone.\n",
        "WIDGETB\nFrees a widget.\nRestrictions\nNone.\nPerformance implications\nNone.\n",
    ]
    chunks = make_chunks(_parsed_doc(toc, 3), pages, ["1", "2", "3"])
    assert len({c.text for c in chunks}) == len(chunks)


def test_same_page_bookmarks_keep_outline_order_for_heading_paths():
    toc = [
        [1, "DD statement", 1],
        [2, "DEST parameter", 2],
        [3, "Example of the DEST parameter", 2],
        [2, "DISP parameter", 2],
        [2, "DLM parameter", 3],
    ]
    page = (
        "DEST parameter\nRoutes output.\nExample of the DEST parameter\nDEST=NODE1\n"
        "DISP parameter\nSets disposition.\n"
    )
    pages = ["DD statement overview.", page, "DLM parameter\nDelimiter.\n"]
    sections = outline_sections(_parsed_doc(toc, 3), pages)
    shared = [s for s in sections if s.page_start == 1]
    assert [s.heading_path for s in shared] == [
        "DD statement > DEST parameter > Example of the DEST parameter",
        "DD statement > DISP parameter",
    ]
    assert page[shared[1].start_char : shared[1].end_char].startswith("DISP parameter")
    # No page text: page-granular, still the last page-mate's real path.
    assert [s.heading_path for s in outline_sections(_parsed_doc(toc, 3)) if s.page_start == 1] == [
        "DD statement > DISP parameter"
    ]


# --- Identifiers of a chunk's own heading leaf ------------------------------------------------
@pytest.fixture(scope="module")
def generated(tmp_path_factory):
    from tests.helpers_generated_documents import generated_documents

    return generated_documents(tmp_path_factory.mktemp("generated"))


def _lists_as_before(chunk):
    """How the two lists were set before the heading leaf counted: from the chunk's text alone."""
    from dataclasses import replace

    from mainframe_rag.regexes import find_members, find_message_ids

    return replace(chunk, message_ids=find_message_ids(chunk.text), members=find_members(chunk.text))


def _payloads(generated, as_before: bool = False) -> list[dict]:
    from mainframe_rag.ingest.payload import point_payload

    return [point_payload(parsed, _lists_as_before(c) if as_before else c, "v")
            for parsed, chunks in generated.values() for c in chunks]


def _scrolled(payloads: list[dict], flt) -> list[tuple[str, str, int]]:
    """(doc_id, heading_path, ordinal) of the stored chunks a filter admits, in local-mode Qdrant."""
    from qdrant_client import QdrantClient, models

    client = QdrantClient(":memory:")
    client.create_collection(
        "c", vectors_config={"dense": models.VectorParams(size=2, distance=models.Distance.COSINE)}
    )
    client.upsert("c", [models.PointStruct(id=i, vector={"dense": [1.0, 0.0]}, payload={**p, "n": i})
                        for i, p in enumerate(payloads)])
    points, _ = client.scroll("c", scroll_filter=flt, limit=1000)
    return sorted((p.payload["doc_id"], p.payload["heading_path"], p.payload["n"]) for p in points)


def test_a_chunk_also_carries_the_one_identifier_its_own_outline_leaf_names(generated):
    """Old against new through the real parse and chunk step: every stored field but the two
    lists is the same, nothing is lost, and the gains are exactly the single identifier of an
    outline leaf that the chunk's text does not repeat. No gain under a leaf naming two or more,
    a cut leaf, a parent heading, a page's lead line or the document title."""
    from mainframe_rag.ingest.payload import point_payload

    gained = {}
    for kind, (parsed, chunks) in generated.items():
        for chunk in chunks:
            before = _lists_as_before(chunk)
            new, old = point_payload(parsed, chunk, "v"), point_payload(parsed, before, "v")
            assert {key for key in new if new[key] != old[key]} <= {"message_ids", "members"}
            assert set(old["message_ids"]) <= set(new["message_ids"])
            assert set(old["members"]) <= set(new["members"])
            added = sorted({*new["message_ids"], *new["members"]} - {*old["message_ids"], *old["members"]})
            if added:
                gained[(kind, chunk.heading_path, chunk.ordinal)] = added
    assert gained == {
        ("library", "COMMND00", 0): ["COMMND00"],
        ("library", "IEASYS00", 0): ["IEASYS00"],
        ("library", "PROG00", 0): ["PROG00"],
        ("manual", "Messages > ZZA500I", 1): ["ZZA500I"],
        ("manual", "Messages > ZZA500I", 2): ["ZZA500I"],
        ("manual", "Messages > ZZA501E", 1): ["ZZA501E"],
        ("manual", "Messages > ZZA501E", 2): ["ZZA501E"],
        **{("ranges", "Other messages > XYZ700I", n): ["XYZ700I"] for n in range(1, 6)},
        ("markdown", "עדכון IEASYS02", 1): ["IEASYS02"],
        # A text document's file-name title heads every chunk without an outline leaf.
        **{("member", "SITE-PARMLIB-IEASYS03", c.ordinal): ["IEASYS03"] for c in generated["member"][1]},
    }
    assert len(generated["member"][1]) > 1


def test_no_chunk_stores_an_identifier_that_is_not_its_own_entry_and_not_in_its_text(generated):
    """Range, pair and cross-reference bookmarks, a bookmark cut at the title bound, and the lead
    lines of a PDF without an outline (one cut at 100 characters across an id) add nothing: each
    such chunk stores exactly the identifiers its text names."""
    from mainframe_rag.regexes import find_members, find_message_ids
    from tests.helpers_generated_documents import (
        CUT_LEAF,
        MULTI_LEAVES,
        RANGE_CHAPTER,
        SINGLE_ENTRY,
    )

    ranges, ranges_chunks = generated["ranges"]
    for kind in ("ranges", "no_outline"):
        _, chunks = generated[kind]
        for chunk in chunks:
            own = {"XYZ700I"} if chunk.heading_path.endswith(SINGLE_ENTRY) else set()
            assert set(chunk.message_ids) == set(find_message_ids(chunk.text)) | own, chunk.heading_path
            assert set(chunk.members) == set(find_members(chunk.text)), chunk.heading_path
    leaves = {RANGE_CHAPTER, *(f"Other messages > {leaf}" for leaf in MULTI_LEAVES)}
    assert {c.heading_path for c in ranges_chunks} >= leaves
    # The cut lead line's tail of IGD17040I is stored nowhere; a range's end id only where written.
    stored = [(c, i) for _, chunks in generated.values() for c in chunks for i in (*c.message_ids, *c.members)]
    assert not [c for c, i in stored if i == "IGD17"]
    assert ranges.toc_cut == {[title for _, title, _ in ranges.toc].index(CUT_LEAF[:200].rsplit(" ", 1)[0])}
    assert all(i in c.text for c, i in stored if i in ("XYZ699I", "XYZ899I", "XYZ519I", "XYZ521I", "XYZ539I"))


def test_every_stored_identifier_is_in_the_text_or_names_the_chunks_own_entry(generated):
    """Over every generated document: what a chunk stores beyond its text is the one identifier
    of its own outline leaf, or, with no leaf, of a text document's file name, as written by the
    generator."""
    from mainframe_rag.regexes import find_members, find_message_ids
    from tests.helpers_generated_documents import HEBREW_HEADED, LIBRARY_MEMBERS, SINGLE_ENTRY

    own_entry = {**{name: name for name in LIBRARY_MEMBERS}, "Messages > ZZA500I": "ZZA500I",
                 "Messages > ZZA501E": "ZZA501E", f"Other messages > {SINGLE_ENTRY}": SINGLE_ENTRY,
                 f"עדכון {HEBREW_HEADED}": HEBREW_HEADED, "SITE-PARMLIB-IEASYS03": "IEASYS03"}
    for parsed, chunks in generated.values():
        for chunk in chunks:
            beyond = {*chunk.message_ids, *chunk.members} - {*find_message_ids(chunk.text), *find_members(chunk.text)}
            assert beyond <= {own_entry.get(chunk.heading_path)}, (parsed.doc_id, chunk.heading_path)


def test_a_text_file_name_adds_its_identifier_only_when_it_is_the_title_and_names_one(tmp_path):
    """A name holding two identifiers adds none; a Markdown title from its first heading is not
    the file name and adds none; a file-name title adds its one identifier."""
    from mainframe_rag.ingest.text_doc import read_text_document
    from mainframe_rag.regexes import find_members

    body = "\n\n".join(["The invented valve stays shut until the operator opens it."] * 90) + "\n"
    cases = {
        "SITE-IEASYS04-IEASYS05.txt": (body, []),
        "SITE-NOTE-20261209.md": ("# IEASYS06 settings\n\n" + body, []),
        "SITE-PARMLIB-IEASYS07.md": ("Text before any heading.\n\n" + body, ["IEASYS07"]),
    }
    for name, (source, expected) in cases.items():
        path = tmp_path / name
        path.write_text(source, encoding="utf-8")
        text = read_text_document(path)
        chunks = make_chunks(text.parsed, list(text.page_texts), None)
        assert len(chunks) > 1
        for chunk in chunks:
            assert set(chunk.members) == {*expected, *find_members(chunk.text)}, name
            assert chunk.message_ids == []
        assert not expected or any(expected[0] not in c.text for c in chunks)


def test_the_build_path_reads_a_pdf_outline_as_parse_pdf_does(generated):
    """Ingest's open-document parse carries the same outline and cut marks as parse_pdf, so a
    cut title adds no identifier on the path that stores chunks either."""
    import pymupdf

    from mainframe_rag.ingest.ibm_pdf import parse_pdf
    from mainframe_rag.ingest.run_ingest import _parse_open_pdf

    pdfs = [parsed.path for parsed, _ in generated.values() if parsed.path.suffix == ".pdf"]
    assert len(pdfs) == 4
    for path in pdfs:
        with pymupdf.open(path) as doc:
            built = _parse_open_pdf(doc, path)
        assert built == parse_pdf(path), path.name
    assert any(parse_pdf(path).toc_cut for path in pdfs)


def test_a_heading_cut_at_the_title_bound_adds_no_identifier(tmp_path):
    """The Markdown reader bounds a heading as the PDF reader bounds a bookmark, and says so."""
    from mainframe_rag.ingest.text_doc import read_text_document

    long_heading = "XYZ540I " + "and the invented valve condition reported on the console " * 4 + "XYZ549I"
    path = tmp_path / "SITE-NOTE-20261209.md"
    body = "\n\n".join(["The invented valve stays shut until the operator opens it."] * 90)
    path.write_text(f"# Title\n\n## {long_heading}\n\n{body}\n\n## XYZ541I\n\n{body}\n", encoding="utf-8")
    text = read_text_document(path)
    assert text.parsed.toc_cut == {0} and len(text.parsed.toc[0][1]) <= 200
    chunks = make_chunks(text.parsed, list(text.page_texts), None)
    assert [c.message_ids for c in chunks if c.heading_path != "XYZ541I"][1:] == [[]] * (len(chunks) // 2 - 1)
    assert all(c.message_ids == ["XYZ541I"] for c in chunks if c.heading_path == "XYZ541I")


def test_a_member_is_found_by_its_own_name_through_the_identifier_filter(generated):
    """A manual chunk that names the member makes the filter non-empty, so the relaxed retry
    never runs: before, the member's own chunk was filtered out by its own name."""
    from mainframe_rag.retrieve.filters import build_filter, parse_query, query_kind
    from tests.helpers_generated_documents import (
        HEBREW_STEM,
        LIBRARY_MEMBERS,
        LIBRARY_STEM,
        MANUAL_ID,
    )

    def returned(as_before: bool, name: str) -> list[tuple[str, str]]:
        identifiers = parse_query(name.lower())
        assert query_kind(identifiers) == "identifier"
        return [(d, h) for d, h, _ in _scrolled(_payloads(generated, as_before), build_filter(identifiers))]

    for name in LIBRARY_MEMBERS:
        own = (LIBRARY_STEM, name)
        assert own not in returned(True, name)
        assert own in returned(False, name)
    # The Hebrew procedure names IEASYS00 straight after a one-letter prefix (a Hebrew letter ends a word).
    procedure = (HEBREW_STEM, "הכנות")
    assert returned(True, "IEASYS00") == [procedure, (MANUAL_ID, "Parameters > Choosing a parameter list")]
    assert returned(False, "IEASYS00") == [
        procedure, (LIBRARY_STEM, "IEASYS00"), (MANUAL_ID, "Parameters > Choosing a parameter list")]
    # A plain-text member is found by its own file name: all of its chunks, none before.
    member = [("SITE-PARMLIB-IEASYS03", "SITE-PARMLIB-IEASYS03")] * len(generated["member"][1])
    assert returned(True, "IEASYS03") == []
    assert returned(False, "IEASYS03") == member


def test_the_readers_see_a_gained_identifier_only_on_its_own_entry(generated):
    """Each reader once: the prefetch filter, the relaxed retry and neighbour packing."""
    from mainframe_rag.agent.answer_expand import _carries, named_identifiers
    from mainframe_rag.retrieve.filters import build_fallback_filter, build_filter, parse_query
    from tests.helpers_generated_documents import (
        NO_OUTLINE_ID,
        RANGE_CHAPTER,
        RANGES_ID,
        SINGLE_ENTRY,
    )

    payloads = _payloads(generated)
    entry = f"Other messages > {SINGLE_ENTRY}"
    entry_chunks = [n for n, p in enumerate(payloads) if p["heading_path"] == entry]
    assert len(entry_chunks) == 6
    # Prefetch filter: the entry's id admits all of the entry's chunks and nothing else; a range's
    # end id admits only the chunk whose text names it, never the sections the range heads.
    assert [n for _, _, n in _scrolled(payloads, build_filter(parse_query("xyz700i")))] == entry_chunks
    admitted = _scrolled(payloads, build_filter(parse_query("XYZ699I")))
    assert [(d, h.split(" > ")[0]) for d, h, _ in admitted] == [(NO_OUTLINE_ID, "Invented messages without an outline")]
    assert "XYZ699I" in payloads[admitted[0][2]]["text"]
    # Relaxed retry: an id inside the range that no chunk stores keeps every chunk of the range
    # section whose text names no other id (an end id stored on them would exclude them all).
    relaxed = _scrolled(payloads, build_fallback_filter(parse_query("XYZ450I")))
    section = [n for n, p in enumerate(payloads) if p["doc_id"] == RANGES_ID and p["heading_path"] == RANGE_CHAPTER]
    kept = [n for _, _, n in relaxed if n in section]
    assert kept == [n for n in section if not payloads[n]["message_ids"]] and len(kept) == 6
    # Neighbour packing: a range entry's id qualifies only the chunk that names it; the single
    # entry's id qualifies every chunk of that entry.
    named = named_identifiers("What does XYZ400I mean?", None)
    assert [n for n in section if _carries(payloads[n], named)] == section[:1]
    named = named_identifiers("What does XYZ700I mean?", None)
    assert [n for n, p in enumerate(payloads) if _carries(p, named)] == entry_chunks
