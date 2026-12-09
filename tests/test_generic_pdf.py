"""Generic PDFs (no IBM form number, no outline) must still ingest."""

import random
import re
import time
from typing import Any

from mainframe_rag.ingest.chrome import strip_chrome
from mainframe_rag.ingest.chunk import make_chunks
from mainframe_rag.ingest.ibm_pdf import parse_pdf
from mainframe_rag.ingest.walk import detect_vendor, infer_from_path


def test_plain_pdf_uses_filename_stem_and_chunks_without_outline(plain_pdf):
    import pymupdf

    parsed = parse_pdf(plain_pdf)
    assert parsed.doc_id == "widget-guide"
    assert parsed.vendor == "unknown"
    assert parsed.title
    assert parsed.toc == ()
    doc = pymupdf.open(plain_pdf)
    try:
        texts = [p.get_text() for p in doc]
        labels = [p.get_label() for p in doc]
    finally:
        doc.close()
    chunks = make_chunks(parsed, strip_chrome(texts), labels)
    assert chunks
    bodies = " ".join(c.text for c in chunks).lower()
    assert "widget" in bodies or "torque" in bodies
    assert all(len(c.chunk_id) == 36 for c in chunks)


def test_path_layout_vendor_product_version(tmp_path, plain_pdf):
    import shutil

    dest = tmp_path / "acme" / "widget" / "1.0" / "guide.pdf"
    dest.parent.mkdir(parents=True)
    shutil.copy(plain_pdf, dest)
    v, p, ver = infer_from_path(dest, tmp_path)
    assert (v, p, ver) == ("acme", "widget", "1.0")
    parsed = parse_pdf(dest, corpus_root=tmp_path)
    # The layout supplies product and version but not vendor (no marker below the root).
    assert parsed.vendor == "unknown"
    assert parsed.product == "widget"
    assert parsed.version == "1.0"



def test_path_layout_applies_only_at_exactly_four_levels(tmp_path, plain_pdf):
    # An IBM kit tree (kit/form/doc/pdf/x.pdf) must not have its folder names read as product/version.
    import shutil

    kit = ("zos_v22_pdfs", "zosv2r2kitpdfs", "c27843006", "SC27-8430-06", "pdf")
    for depth in (6, 5, 3, 2, 1):
        root = tmp_path / f"depth{depth}"
        dest = root.joinpath(*kit[: depth - 1], "guide.pdf")
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(plain_pdf, dest)
        assert infer_from_path(dest, root) == ("unknown", "unknown", ""), depth
        parsed = parse_pdf(dest, corpus_root=root)
        assert (parsed.product, parsed.version) == (None, None), depth

def test_detect_vendor_reads_only_the_path_below_the_corpus_root(tmp_path):
    # Markers in the mount never decide the vendor; "/ca/" still matches a top-level directory.
    for mount in ("precisely", "bmc-share", "ca", "plain"):
        root = tmp_path / mount
        assert detect_vendor(root / "manual.pdf", root) == "unknown"
        assert detect_vendor(root / "IBM" / "zOS" / "2.5" / "x.pdf", root) == "IBM"
        assert detect_vendor(root / "ca" / "x.pdf", root) == "Broadcom"
        assert detect_vendor(root / "ca-7" / "ibm" / "x.pdf", root) == "Broadcom"
    assert detect_vendor(tmp_path / "elsewhere" / "ibm.pdf", tmp_path / "plain") == "unknown"
    assert detect_vendor(tmp_path / "precisely" / "x.pdf", None) == "unknown"
    assert detect_vendor(tmp_path / "plain" / "redhat-guide.pdf", None) == "Red Hat"


# The version pattern the first-pages scan used before it read a blank run once (its cost grew
# with the square of a run of blanks after "V" and digits). The scan must find exactly the same
# matches and groups for every text.
_VR_AS_BEFORE = re.compile(r"\bV(\d+)\s*\.?\s*R(\d+)\b")


def _vr_matches(pattern: re.Pattern[str], text: str) -> list[tuple[tuple[int, int], tuple[Any, ...]]]:
    return [(m.span(), m.groups()) for m in pattern.finditer(text)]


def test_the_version_pattern_matches_every_text_as_the_pattern_it_replaces():
    from itertools import product

    from mainframe_rag.ingest.ibm_pdf import GENERIC_VR_RE

    alphabet = ("V", "v", "R", "1", "\N{ARABIC-INDIC DIGIT THREE}", " ", "\n", "\N{NO-BREAK SPACE}", ".", "x")
    checked = 0
    for length in range(7):
        for chars in product(alphabet, repeat=length):
            text = "".join(chars)
            assert _vr_matches(GENERIC_VR_RE, text) == _vr_matches(_VR_AS_BEFORE, text), repr(text)
            checked += 1
    assert checked == sum(len(alphabet) ** n for n in range(7))
    blanks = [chr(c) for c in range(0x3001) if chr(c).isspace()]
    pieces = ("V", "R", "V1", "R2", "12", ".", ". ", "x", "_", "z/OS ", *blanks)
    rng = random.Random(20261209)
    for _ in range(20_000):
        text = "".join(rng.choice(pieces) for _ in range(rng.randint(0, 30)))
        assert _vr_matches(GENERIC_VR_RE, text) == _vr_matches(_VR_AS_BEFORE, text), repr(text)


def test_a_long_blank_run_after_a_version_start_is_scanned_in_linear_time():
    """The replaced pattern took about five seconds on these runs; the scan now takes a few
    milliseconds."""
    from mainframe_rag.ingest.ibm_pdf import GENERIC_VR_RE

    texts = ["V1" + " " * 100_000 + "x", "V1" + " " * 50_000 + "." + " " * 50_000 + "x"]
    started = time.perf_counter()
    assert [GENERIC_VR_RE.search(text) for text in texts] == [None, None]
    assert time.perf_counter() - started < 1.0
