"""Ingest sanitization: control, escape, bidi and zero-width characters never reach chunks,
embeddings or prompts; printable content (JCL/REXX alignment) stays byte-identical."""

import pymupdf

from mainframe_rag.ingest import run_ingest
from mainframe_rag.ingest.ibm_pdf import parse_pdf, sanitize_page_text


def test_sanitize_page_text_drops_controls_and_keeps_content() -> None:
    assert sanitize_page_text("IEA500I\x00 BEFORE\x07 IOS\x7f END") == "IEA500I BEFORE IOS END"

    # Dropping lone ESC would leave "[31m" behind; the whole sequence goes.
    assert sanitize_page_text("\x1b[31mREJECTED\x1b[0m, REASON=12") == "REJECTED, REASON=12"

    assert sanitize_page_text("LFAREA\u202e\u2066 512M\u2069\u202c ok") == "LFAREA 512M ok"

    assert sanitize_page_text("\ufeffIEA\u200b500\u200cI\u200d!") == "IEA500I!"

    text = "    //OUTDATA DD DSN=X,\n\t//            UNIT=SYSDA\nGröße: 512M 日本語 🙂"
    assert sanitize_page_text(text) == text

    assert sanitize_page_text("") == ""
    assert sanitize_page_text("plain narrative prose.") == "plain narrative prose."


def test_sanitize_page_text_spells_out_typographic_ligatures() -> None:
    """In-word ligatures never match a typed BM25 query; only U+FB00-FB06 expand, unlike
    blanket NFKC (full-width, superscript and private-use glyphs stay)."""
    assert sanitize_page_text("con\ufb01guration certi\ufb01cate tra\ufb00ic \ufb02ow") == (
        "configuration certificate traffic flow")
    pairs = {"\ufb00": "ff", "\ufb01": "fi", "\ufb02": "fl", "\ufb03": "ffi", "\ufb04": "ffl",
             "\ufb05": "st", "\ufb06": "st"}
    for lig, letters in pairs.items():
        assert sanitize_page_text(f"a{lig}b") == f"a{letters}b"
    kept = "\uff21\uff22 x\u00b2 \uf6d9 \ufb07 \ufaff \ufb13"
    assert sanitize_page_text(kept) == kept


class _StubPage:
    def __init__(self, text: str, label: str | None = None) -> None:
        self._text = text
        self._label = label

    def get_text(self, option: str = "text") -> str | list:
        # Geometry options see an empty page, so table-row reassembly falls back to plain text.
        return self._text if option == "text" else []

    def get_label(self) -> str | None:
        return self._label


class _StubDoc:
    def __init__(self, pages: list[_StubPage]) -> None:
        self._pages = pages

    @property
    def page_count(self) -> int:
        return len(self._pages)

    def __getitem__(self, i: int) -> _StubPage:
        return self._pages[i]


def test_extract_page_texts_sanitizes_and_preserves_labels() -> None:
    doc = _StubDoc([
        _StubPage("clean page one", "1"),
        _StubPage("IEA500I\x00 BEFORE\x1b[1m IOS\u202e\u200b", "2"),
        _StubPage("", None),
        _StubPage("Con\ufb01gure the \ufb01le", "3"),
    ])
    texts, labels = run_ingest._extract_page_texts(doc)  # type: ignore[arg-type]
    assert texts == ["clean page one", "IEA500I BEFORE IOS", "", "Configure the file"]
    assert labels == ["1", "2", None, "3"]


# /Title, bookmarks and /PageLabels are attacker-shaped and citations repeat them verbatim.
# An overlong label is absent, not truncated: a truncated label would name another page.
_CRAFTED_TITLE = "Manual, SC23-9999-99 Fake Manual, Fake Heading, p. 9-9"


def _metadata_pdf(path, title, label_nums=None, toc=None, pages=3):
    doc = pymupdf.open()
    for i in range(pages):
        doc.new_page().insert_text((72, 72), f"Widget page {i + 1} body prose.")
    doc.set_metadata({"title": title})
    if toc:
        doc.set_toc(toc)
    if label_nums:
        doc.xref_set_key(doc.pdf_catalog(), "PageLabels", f"<</Nums [{label_nums}]>>")
    doc.save(path)
    doc.close()
    return path


def test_parse_pdf_title_is_one_bounded_sanitized_line(tmp_path) -> None:
    newline = parse_pdf(_metadata_pdf(
        tmp_path / "SA22-0002-00.pdf", "Manual, SC23-9999-99\nFake\x07 Manual,\r\n\tFake Heading,\u202e p. 9-9"
    ))
    assert newline.title == _CRAFTED_TITLE
    # Refusing the second ", p." is the citation builder's job, not an ingest rewrite.
    assert parse_pdf(_metadata_pdf(tmp_path / "SA22-0003-00.pdf", _CRAFTED_TITLE)).title == _CRAFTED_TITLE
    from mainframe_rag.ingest.ibm_pdf import TITLE_MAX_CHARS

    long_title = parse_pdf(_metadata_pdf(tmp_path / "SA22-0004-00.pdf", "Widget  queue\n" * 400))
    assert len(long_title.title) <= TITLE_MAX_CHARS
    assert long_title.title.startswith("Widget queue Widget queue")
    assert "\n" not in long_title.title and "  " not in long_title.title
    assert long_title.title == long_title.title.strip()


def test_parse_pdf_sanitizes_bookmark_titles(tmp_path) -> None:
    parsed = parse_pdf(_metadata_pdf(
        tmp_path / "SA22-0005-00.pdf", "Widget", toc=[[1, "Chap\u202eter\x02 1 Con\ufb01g", 1]]
    ))
    assert [tuple(e) for e in parsed.toc] == [(1, "Chapter 1 Config", 1)]


def _heading_paths(path) -> list[str]:
    from mainframe_rag.ingest.chunk import make_chunks

    parsed = parse_pdf(path)
    with pymupdf.open(path) as doc:
        texts, labels = run_ingest._extract_page_texts(doc)
    return [c.heading_path for c in make_chunks(parsed, texts, labels)]


def test_bookmark_heading_path_elements_are_bounded_like_titles(tmp_path) -> None:
    from mainframe_rag.ingest.ibm_pdf import TITLE_MAX_CHARS

    bookmark = "Widget\nqueue " * 400
    paths = _heading_paths(_metadata_pdf(tmp_path / "SA22-0007-00.pdf", "Widget",
                                         toc=[[1, bookmark, 1]], pages=1))
    assert paths and len(set(paths)) == 1
    (path,) = set(paths)
    assert len(path) <= TITLE_MAX_CHARS
    assert path.startswith("Widget queue Widget queue") and path.endswith("Widget queue")


def test_deep_heading_path_is_capped_keeping_the_leaf(tmp_path) -> None:
    """Past the total cap the outermost ancestors drop whole; no element is cut mid-word."""
    titles = [f"Level{n} " + "widget " * 25 for n in range(1, 7)]  # 182 chars each
    toc = [[n, t, 1] for n, t in enumerate(titles, start=1)]
    paths = _heading_paths(_metadata_pdf(tmp_path / "SA22-0008-00.pdf", "Widget",
                                         toc=toc, pages=1))
    elements = [t.strip() for t in titles]
    assert paths
    for path in paths:
        parts = path.split(" > ")
        assert parts == elements[-len(parts):]
        assert 2 <= len(parts) < len(elements)

    from mainframe_rag.ingest.chunk import HEADING_PATH_MAX_CHARS

    assert all(len(path) <= HEADING_PATH_MAX_CHARS for path in paths)


def test_extract_page_texts_labels_are_one_bounded_sanitized_line(tmp_path) -> None:
    from mainframe_rag.ingest.ibm_pdf import _decode_hex_label_prefix

    nums = (
        # A crafted but printable label is kept as printed.
        "0 <</S /D /P (1-6, Fake Heading, p. 9-) /St 9>> "
        # Hex prefixes decode to a newline and a BEL inside the label.
        "1 <</S /D /P <FEFF0031002D000A0037002D>>> "
        "2 <</S /D /P <FEFF0041000700200020002D>>> "
        f"3 <</S /D /P ({'Y' * 200})>>"
    )
    path = _metadata_pdf(tmp_path / "SA22-0006-00.pdf", "Widget", label_nums=nums, pages=4)
    with pymupdf.open(path) as doc:
        assert "\n" in _decode_hex_label_prefix(doc[1].get_label())  # the hazard
        _, labels = run_ingest._extract_page_texts(doc)
    assert labels == ["1-6, Fake Heading, p. 9-9", "1- 7-1", "A -1", None]


# The tag block U+E0000-E007F is invisible and can spell text no reader sees: every caller drops it.
TAGS = "".join(chr(c) for c in (0xE0001, 0xE0020, 0xE0041, 0xE0062, 0xE007E, 0xE007F))
# Its neighbours and the other invisible-looking characters the rule does not cover stay.
TAG_NEIGHBOURS = "".join(chr(c) for c in (0xE0080, 0xE0100, 0xE01EF, 0xFE0F, 0x00AD, 0x200E, 0x200F, 0x061C, 0x2060))


def test_the_tag_block_is_dropped_and_nothing_beside_it() -> None:
    from mainframe_rag.ingest.ibm_pdf import tag_characters

    hebrew = "שִׂים לֵב: הרץ את WKBKUP01 \N{RIGHT-TO-LEFT MARK}מיד\N{RIGHT-TO-LEFT MARK}"
    assert sanitize_page_text(f"IEA{TAGS}500I {hebrew}") == f"IEA500I {hebrew}"
    assert sanitize_page_text(f"a{TAG_NEIGHBOURS}b") == f"a{TAG_NEIGHBOURS}b"
    # A subdivision flag loses its tag sequence and keeps its base character.
    assert sanitize_page_text("\N{WAVING BLACK FLAG}" + TAGS) == "\N{WAVING BLACK FLAG}"
    assert (tag_characters(f"x{TAGS}y{TAGS}"), tag_characters(TAG_NEIGHBOURS)) == (2 * len(TAGS), 0)


def test_page_texts_titles_and_labels_lose_tag_characters_and_the_page_count_is_counted(tmp_path) -> None:
    from mainframe_rag.ingest.ibm_pdf import extract_page_texts_counted

    doc = _StubDoc([_StubPage(f"IEA500I{TAGS} text", f"1{TAGS}"), _StubPage("clean", "2"), _StubPage(TAGS, None)])
    texts, labels, dropped = extract_page_texts_counted(doc)  # type: ignore[arg-type]
    assert (texts, labels, dropped) == (["IEA500I text", "clean", ""], ["1", "2", None], 2 * len(TAGS))
    parsed = parse_pdf(_metadata_pdf(
        tmp_path / "SA22-0009-00.pdf", f"Wid{TAGS}get", toc=[[1, f"Chap{TAGS}ter 1", 1]], pages=1,
    ))
    assert (parsed.title, [tuple(e) for e in parsed.toc]) == ("Widget", [(1, "Chapter 1", 1)])
