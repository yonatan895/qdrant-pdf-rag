"""PDF opening: doc number when present, otherwise filename stem.

Works for IBM-style manuals and any other text-layer PDF. PyMuPDF only.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable
from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path

import pymupdf

from mainframe_rag.ingest.classify import TABLE_HEADINGS
from mainframe_rag.ingest.walk import detect_vendor, infer_from_path
from mainframe_rag.regexes import DOCNO_RE

PRODUCT_VERSION_RE = re.compile(
    r"\b(z/?OS|z/?VM|z/?VSE|z/?TPF)\s+(?:V(\d+)\s*R(\d+)|(\d+\.\d+))",
    re.IGNORECASE,
)
# One blank run, then the dot and its own blank run only when the dot is there: the same matches
# and groups as `\bV(\d+)\s*\.?\s*R(\d+)\b`, without trying every split of a blank run between
# two blank quantifiers (a cost that grew with the square of the run).
GENERIC_VR_RE = re.compile(r"\bV(\d+)\s*(?:\.\s*)?R(\d+)\b")
# Deliberately anchored, not regexes.DOCNO_RE: filename stems need the
# start anchor + trailing-guard, and doc_id feeds UUID5 point ids — folding
# this into the text-search form risks identity churn, not a cleanup.
FILENAME_DOCNO_RE = re.compile(r"^([A-Z]{2,4}\d{2}-\d{4}(?:-\d{2})?)(?![\d-])")

# Invisible / control characters stripped from extracted page text (issue
# #87): terminal escape sequences first (dropping lone ESC would leave
# "[31m" behind), then C0 controls and DEL, Unicode bidi overrides (visual
# spoofing), and zero-width / BOM characters (token smuggling that also
# fractures sparse matching). \t and \n are preserved; every printable
# character — including JCL alignment whitespace — is byte-identical,
# pinned by the verbatim code-card tests.
_CSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_BIDI_RE = re.compile(r"[\u202a-\u202e\u2066-\u2069]")
_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200d\ufeff]")
# The tag block U+E0000-E007F: invisible, and able to spell text a reader never sees. Only this
# block: the variation selectors (U+FE00-FE0F, U+E0100-E01EF), U+00AD and the direction marks stay.
_TAG_RE = re.compile("[\U000e0000-\U000e007f]")
# Typographic ligatures some fonts emit inside words ("con\ufb01guration"):
# spelled out so a typed query matches (#870). Only U+FB00-FB06; blanket NFKC
# would also rewrite full-width, superscript and other forms the corpus uses.
_LIGATURES = str.maketrans({
    "\ufb00": "ff", "\ufb01": "fi", "\ufb02": "fl", "\ufb03": "ffi",
    "\ufb04": "ffl", "\ufb05": "st", "\ufb06": "st",
})


def sanitize_page_text(text: str) -> str:
    """Drop control, bidi-override, zero-width and tag characters from text
    extracted from a PDF page, and spell typographic ligatures out (#870).
    Other printable content is untouched."""
    return drop_tag_characters(sanitize_keeping_tags(text))


def sanitize_keeping_tags(text: str) -> str:
    """`sanitize_page_text` without its tag rule: the text a text document's structure is read
    on (text_doc), so a line is a heading, a fence or a field exactly when it was before the tag
    rule; what is stored then loses the tags (`drop_tag_characters`)."""
    text = _CSI_RE.sub("", text)
    text = _CONTROL_RE.sub("", text)
    text = _BIDI_RE.sub("", text)
    return _ZERO_WIDTH_RE.sub("", text).translate(_LIGATURES)


def drop_tag_characters(text: str) -> str:
    """`text` without the tag block U+E0000-E007F."""
    return _TAG_RE.sub("", text)


def tag_characters(text: str) -> int:
    """How many tag characters `sanitize_page_text` drops from `text`: a count for logs and
    reports, never the characters."""
    return len(_TAG_RE.findall(text))


@dataclass(frozen=True, slots=True)
class ParsedDoc:
    path: Path
    sha256: str
    doc_id: str
    title: str
    product: str | None = None
    version: str | None = None
    vendor: str = "unknown"
    toc: tuple[tuple[int, str, int], ...] = ()
    page_count: int = 0
    # Indices into toc of the entries whose title was cut at TITLE_MAX_CHARS (decided where
    # the title is bounded). The chunker takes identifiers from an outline leaf only when its
    # title is whole, so a cut never stores a truncated identifier or half a range.
    toc_cut: frozenset[int] = frozenset()
    # The title is the text document's file name (text_doc: a plain-text file, or a Markdown file
    # without a leading level-1 heading), never cut (a longer name is refused). For the chunker it
    # is the heading of every chunk without an outline leaf of its own. False for every PDF.
    title_from_name: bool = False
    # A text document's header-block fields as (payload key, value) pairs
    # (text_doc.header_fields); empty for a PDF.
    header_fields: tuple[tuple[str, str], ...] = ()
    # How a text document was read, "markdown" or "plain_text" (text_doc); empty for a PDF.
    text_kind: str = ""
    # A count for the ingest log and reports, never stored: tag characters the sanitizer dropped
    # from the page text (a text document: from the whole file).
    tag_characters_dropped: int = 0


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _first_pages_text(doc: pymupdf.Document, pages: int = 4) -> str:
    """One helper for every first-pages scan (doc numbers, product/version):
    two regexes over one join will diverge, and the divergence is the bug."""
    return "\n".join(doc[i].get_text() for i in range(min(pages, doc.page_count)))


def _doc_id_from_text(text: str) -> str | None:
    matches = DOCNO_RE.findall(text)
    if not matches:
        return None
    # sorted() before max(): equal-count ties must not depend on set iteration
    # order — PYTHONHASHSEED differs per spawn worker, so an unsorted tie break
    # flips doc_id between runs and churns the resume path (found on a real
    # z/OS corpus: DCF books carry several form numbers with equal counts).
    return max(sorted(set(matches)), key=matches.count)


def _doc_id_from_doc(doc: pymupdf.Document, path: Path) -> str | None:
    m = FILENAME_DOCNO_RE.match(path.stem.upper())
    if m:
        return m.group(1)
    return _doc_id_from_text(_first_pages_text(doc))


def extract_doc_id(doc: pymupdf.Document, path: Path) -> str | None:
    """Doc id from an open document (parse path)."""
    return _doc_id_from_doc(doc, path)


def resolve_doc_id(path: Path) -> str | None:
    """Best-effort doc id for the planning prescan (issue #361): the
    filename-form match needs no open; otherwise open and scan the first
    pages through the same helper the parse path resolves through, so
    prescan keys and worker doc_ids cannot diverge — including the
    filename-stem fallback (``parse_pdf`` resolves
    ``extract_doc_id(...) or path.stem``). Returns None only when the file
    cannot be opened or read: prescan validates identity, never file
    health, so it never raises — the parse worker owns that error, and an
    unreadable file must neither cause nor hide a collision (a file that
    cannot be read can never become a delete/upsert writer, so excluding
    it misses nothing)."""
    path = Path(path)
    m = FILENAME_DOCNO_RE.match(path.stem.upper())
    if m:
        return m.group(1)
    try:
        doc = pymupdf.open(path)
    except Exception:  # noqa: BLE001 — unreadable input is the worker's error, not prescan's
        return None
    try:
        return _doc_id_from_text(_first_pages_text(doc)) or path.stem
    except Exception:  # noqa: BLE001 — same: never fail planning on file health
        return None
    finally:
        doc.close()


def extract_product_version(doc: pymupdf.Document) -> tuple[str | None, str | None]:
    text = _first_pages_text(doc)
    m = PRODUCT_VERSION_RE.search(text)
    if m:
        product = "z/OS" if m.group(1).lower().replace("/", "") == "zos" else m.group(1)
        version = f"{m.group(2)}.{m.group(3)}" if m.group(2) else m.group(4)
        return product, version
    m = GENERIC_VR_RE.search(text)
    if m:
        return None, f"{m.group(1)}.{m.group(2)}"
    return None, None


# Issue #998: /Title, bookmark titles and /PageLabels are free-form metadata
# that citations repeat verbatim, so each is one sanitized line. A title or
# bookmark title (one heading_path element) is cut at a word boundary, which
# keeps it a title-line prefix for same-page splitting; an overlong printed
# label is absent instead (a truncated label would name another page).
TITLE_MAX_CHARS = 200
PAGE_LABEL_MAX_CHARS = 32
_WHITESPACE_RE = re.compile(r"\s+")


def _metadata_line(text: str) -> str:
    """Sanitized (sanitize_page_text), whitespace-collapsed, stripped."""
    return _WHITESPACE_RE.sub(" ", sanitize_page_text(text)).strip()


def _bounded_toc(
    entries: Iterable[tuple[int, str, int]],
) -> tuple[tuple[tuple[int, str, int], ...], frozenset[int]]:
    """Outline entries with bounded titles, and the indices of those that were cut."""
    toc: list[tuple[int, str, int]] = []
    cut: set[int] = set()
    for level, raw, page in entries:
        title = _metadata_line(raw)
        if len(title) > TITLE_MAX_CHARS:
            cut.add(len(toc))
        toc.append((level, _bounded_title(title), page))
    return tuple(toc), frozenset(cut)


def _bounded_title(title: str) -> str:
    if len(title) <= TITLE_MAX_CHARS:
        return title
    cut = title[: TITLE_MAX_CHARS + 1]
    return (cut.rsplit(" ", 1)[0] if " " in cut else cut[:TITLE_MAX_CHARS]).rstrip()


def extract_title(doc: pymupdf.Document, doc_id: str | None) -> str:
    meta_title = _metadata_line((doc.metadata or {}).get("title") or "")
    if meta_title:
        return _bounded_title(meta_title)
    first = doc[0].get_text().strip().splitlines() if doc.page_count else []
    for raw in first[:10]:
        line = _metadata_line(raw)
        if line and not DOCNO_RE.search(line):
            return _bounded_title(line)
    return doc_id or "Untitled"


def parse_pdf(
    path: Path,
    vendor: str | None = None,
    product: str | None = None,
    version: str | None = None,
    corpus_root: Path | None = None,
    sha256: str | None = None,
) -> ParsedDoc:
    """sha256: caller-supplied digest to avoid re-reading the file — callers
    that already hashed for the inventory skip-check pass it through."""
    path = Path(path)
    doc = pymupdf.open(path)
    try:
        doc_id = extract_doc_id(doc, path) or path.stem
        text_product, text_version = extract_product_version(doc)
        lp, lver = ("unknown", "")
        if corpus_root is not None:
            _, lp, lver = infer_from_path(path, corpus_root)
        # The layout's vendor segment is not used (issue #839): vendor comes
        # from markers below the root only, the rule the build path has
        # always stored.
        vendor_f = vendor or detect_vendor(path, corpus_root)
        product_f = product or (lp if lp != "unknown" else text_product)
        version_f = version or lver or text_version
        toc, toc_cut = _bounded_toc(doc.get_toc(simple=True))
        return ParsedDoc(
            path=path,
            sha256=sha256 or sha256_file(path),
            doc_id=doc_id,
            title=extract_title(doc, doc_id),
            product=product_f,
            version=version_f or None,
            vendor=vendor_f or "unknown",
            toc=toc,
            toc_cut=toc_cut,
            page_count=doc.page_count,
        )
    finally:
        doc.close()


# --- Page text extraction (issues #85, #87, #271) ---------------------------
# Lives here, not in run_ingest.py, because this module is hashed into
# extraction_rules_version: a payload-changing extraction rule outside the
# hashed modules would let resumed ingests silently keep stale payloads.

# Short lines are only candidates: independent prose columns can be short too.
# Admission additionally requires aligned table headings and a compact key/value
# column; ambiguous regions retain content-stream order.
_CELL_MEAN_WORDS = 5.0
_CELL_MAX_WORDS = 8
# A column set is only reassembled into rows when at least this many
# baselines carry two or more cells: header/footer pairs and
# a lone "title ... page" line stay untouched.
_MIN_TABLE_ROWS = 3
# Consecutive cell-like blocks join one column set while each lies within this
# many line heights of the set's vertical extent (MuPDF splits a column into
# several blocks wherever a wrapped row opens a larger gap).
_MAX_GAP_LINES = 1.5
# A rebuilt row's cells are parted by two blanks and its rows stand as a paragraph of their own,
# so the chunker reads them as the column table they are (classify.is_table_block): typed
# `table`, split only between rows, and its heading row carried onto continuation chunks.
ROW_CELL_SEPARATOR = "  "
_COMPACT_VALUE = re.compile(r"(?:[A-Z][A-Z0-9_./-]*|[+-]?\d+(?:\.\d+)?%?)\Z")
_COLUMN_TOLERANCE = 3.0


def _margin_bar_lines(
    page: pymupdf.Page,
    blocks: list,
    line_boxes: dict[tuple[int, int], tuple[float, float, float, float]],
) -> set[tuple[int, int]]:
    """Only repeated isolated bars in whitespace beside prose: a page margin or
    a column gutter.

    A bar is a candidate when no text on its own row comes within half a line
    height of it (or its row holds no text), so it sits in whitespace, not in
    a line. Issue #864: the earlier rule (left of every body line and inside
    the outer 10% of the page) missed bars beside an indented body under
    hanging headings and bars in a two-column gutter. A run must also
    accompany nonmonospaced prose sentences. A standalone glyph in
    code/diagrams, a lone margin glyph, and ambiguous runs remain content.
    Margin position alone does not establish revision markup.
    """
    bars = {
        (b[5], i) for b in blocks for i, ln in enumerate(b[4].split("\n"))
        if ln.strip() == "|" and (b[5], i) in line_boxes
    }
    if not bars:
        return set()
    body = [box for key, box in line_boxes.items() if key not in bars]
    if not body:
        return set()
    monospaced = {
        (b["number"], i) for b in page.get_text("dict")["blocks"] if b["type"] == 0
        for i, line in enumerate(b["lines"])
        if any(span["flags"] & pymupdf.TEXT_FONT_MONOSPACED for span in line["spans"])
    }
    prose = {
        (b[5], i) for b in blocks for i, ln in enumerate(b[4].split("\n"))
        if len(ln.split()) >= 4 and ln.rstrip().endswith((".", "?", "!"))
        and (b[5], i) not in monospaced and (b[5], i) in line_boxes
    }
    candidates = []
    for key in bars:
        if key in monospaced:
            continue
        x0, y0, x1, y1 = line_boxes[key]
        height = y1 - y0
        clear = height / 2
        on_row = [box for box in body if min(y1, box[3]) - max(y0, box[1]) > 0.3 * height]
        if all(box[2] <= x0 - clear or box[0] >= x1 + clear for box in on_row):
            candidates.append((key, x0, y0, y1))
    accepted: set[tuple[int, int]] = set()
    remaining = {c[0] for c in candidates}
    geometry = {c[0]: c[1:] for c in candidates}
    while remaining:
        pending = [remaining.pop()]
        run = set(pending)
        while pending:
            key = pending.pop()
            x0, y0, y1 = geometry[key]
            neighbours = {
                other for other in remaining
                if abs(geometry[other][0] - x0) <= 1
                and abs((geometry[other][1] + geometry[other][2] - y0 - y1) / 2) <= 2 * (y1 - y0)
            }
            remaining.difference_update(neighbours)
            run.update(neighbours)
            pending.extend(neighbours)
        paired = sum(any(_same_row((geometry[key][1], geometry[key][2]),
                                   (line_boxes[p][1], line_boxes[p][3])) for p in prose) for key in run)
        if len(run) >= 3 and paired >= 3:
            accepted.update(run)
    return accepted


def _is_cell_block(text: str) -> bool:
    lines = [ln for ln in text.split("\n") if ln.strip()]
    if not lines:
        return False
    counts = [len(ln.split()) for ln in lines]
    return max(counts) <= _CELL_MAX_WORDS and sum(counts) / len(counts) <= _CELL_MEAN_WORDS


def _same_row(a: tuple[float, float], b: tuple[float, float]) -> bool:
    ca, cb = (a[0] + a[1]) / 2, (b[0] + b[1]) / 2
    return a[0] <= cb <= a[1] and b[0] <= ca <= b[1]


def _table_rows(
    group: list[tuple[int, str]],
    line_boxes: dict[tuple[int, int], tuple[float, float, float, float]],
) -> tuple[list[str], set[int]] | None:
    """Rebuild row lines from a set of column blocks, or None when the
    geometry does not describe a table (then the caller keeps stream
    order). group: (block_no, block text) in stream order."""
    cells: list[tuple[float, float, float, int, str, float]] = []  # y0, y1, x0, block, text, x1
    for block_no, text in group:
        for line_no, ln in enumerate(text.split("\n")):
            if not ln.strip():
                continue
            box = line_boxes.get((block_no, line_no))
            if box is None:
                return None
            cells.append((box[1], box[3], box[0], block_no, ln.strip(), box[2]))
    cells.sort(key=lambda c: (c[0], c[2]))
    rows: list[list[tuple[float, float, float, int, str, float]]] = []
    for cell in cells:
        if rows and _same_row((rows[-1][0][0], rows[-1][0][1]), (cell[0], cell[1])):
            rows[-1].append(cell)
        else:
            rows.append([cell])
    headers = [[c for c in r if c[4].casefold() in TABLE_HEADINGS] for r in rows]
    header = next((r for r in headers if len(r) >= 2), None)
    if header is None:
        return None
    data = [c for c in cells if c[0] > header[0][0] and c[4].casefold() not in TABLE_HEADINGS]
    # PDF headings are often centered over left/right-aligned data. Infer the
    # repeated data start beneath each heading's horizontal span rather than
    # requiring the heading itself to have that start. A compact column still
    # has to be established independently; headings alone do not admit prose.
    anchors: list[float] = []
    compact_column = False
    for heading in header:
        beneath = [c for c in data if c[2] <= heading[5] + _COLUMN_TOLERANCE
                   and c[5] >= heading[2] - _COLUMN_TOLERANCE]
        starts = [c[2] for c in beneath]
        if not starts:
            return None
        anchor = max(starts, key=lambda x: sum(abs(v - x) <= _COLUMN_TOLERANCE for v in starts))
        anchors.append(anchor)
        values = [c[4] for c in data if abs(c[2] - anchor) <= _COLUMN_TOLERANCE]
        if len(values) >= _MIN_TABLE_ROWS - 1 and all(_COMPACT_VALUE.fullmatch(v) for v in values):
            compact_column = True
    if any(right - left <= _COLUMN_TOLERANCE for left, right in pairwise(anchors)):
        return None
    if not compact_column:
        return None

    def aligned(cell: tuple[float, float, float, int, str, float]) -> bool:
        return cell in header or any(abs(cell[2] - x) <= _COLUMN_TOLERANCE for x in anchors)

    selected = {c[3] for c in cells if c[0] >= header[0][0] - 0.5 and aligned(c)}
    # Never split/reorder a block that mixes a table column and unrelated prose.
    if any(c[3] in selected and (c[0] < header[0][0] - 0.5
           or not aligned(c)) for c in cells):
        return None
    table = [[c for c in r if c[3] in selected] for r in rows]
    table = [r for r in table if r]
    if sum(len(r) >= 2 for r in table) < _MIN_TABLE_ROWS:
        return None
    return [ROW_CELL_SEPARATOR.join(c[4] for c in sorted(r, key=lambda c: c[2])) for r in table], selected


def extract_page_text(page: pymupdf.Page) -> str:
    """Page text, with column-major drawn tables reassembled into rows.

    Plain ``get_text()`` follows content-stream order. A table drawn column
    by column therefore extracts as one list per column and the row/value
    association (``MAXJOBS 200 Maximum queued jobs``) is lost before
    chunking (issue #85). ``get_text(sort=True)`` is not the fix: in current
    PyMuPDF it simulates layout (padding, blank lines, cross-column lines)
    and interleaves multi-column prose line by line.

    Short-line blocks are candidates only. Aligned table headings, shared
    baselines and a consistent compact key/value column must establish the
    supported table shape; ambiguous columns keep stream order. Isolated
    bars are removed only with repeated margin geometry. If block text does
    not exactly reproduce plain extraction, the complete page stays plain.
    """
    plain = page.get_text()
    blocks = [b for b in page.get_text("blocks") if len(b) >= 7 and b[6] == 0]
    if not blocks or "".join(b[4] for b in blocks) != plain:
        return plain

    line_boxes: dict[tuple[int, int], tuple[float, float, float, float]] = {}
    for w in page.get_text("words"):
        key = (w[5], w[6])
        x0, y0, x1, y1 = line_boxes.get(key, (w[0], w[1], w[2], w[3]))
        line_boxes[key] = (min(x0, w[0]), min(y0, w[1]), max(x1, w[2]), max(y1, w[3]))
    bars = _margin_bar_lines(page, blocks, line_boxes)

    # (block_no, bbox, text without change bars, original text); blocks that
    # were nothing but change bars vanish here.
    entries = []
    for b in blocks:
        stripped = "\n".join(ln for i, ln in enumerate(b[4].split("\n")) if (b[5], i) not in bars)
        entries.append((b[5], (b[0], b[1], b[2], b[3]), stripped, b[4]))
    groups: list[tuple[int, int]] = []  # [start, end) indexes into entries
    i = 0
    while i < len(entries):
        if not _is_cell_block(entries[i][2]):
            i += 1
            continue
        j = i + 1
        y0, y1 = entries[i][1][1], entries[i][1][3]
        while j < len(entries) and _is_cell_block(entries[j][2]):
            _, by0, _, by1 = entries[j][1]
            lines = max(1, sum(1 for ln in entries[j][2].split("\n") if ln.strip()))
            gap = max(by0 - y1, y0 - by1)  # negative when the ranges overlap
            if gap > _MAX_GAP_LINES * (by1 - by0) / lines:
                break
            y0, y1 = min(y0, by0), max(y1, by1)
            j += 1
        groups.append((i, j))
        i = max(j, i + 1)
    if not groups:
        return "".join(e[2] for e in entries)

    out: list[str] = []
    cursor = 0
    for start, end in groups:
        out.extend(e[2] for e in entries[cursor:start])
        # Word-based line indexes only line up with unmodified block text, so
        # a block that also carried change-bar lines keeps stream order.
        rebuilt = None
        if all(e[2] == e[3] for e in entries[start:end]):
            rebuilt = _table_rows([(e[0], e[2]) for e in entries[start:end]], line_boxes)
        if rebuilt is None:
            out.extend(e[2] for e in entries[start:end])
        else:
            rows, selected = rebuilt
            emitted = False
            for e in entries[start:end]:
                if e[0] not in selected:
                    out.append(e[2])
                elif not emitted:
                    # Blank lines part the rows from the text around them (ROW_CELL_SEPARATOR).
                    out.append(("\n" if out else "") + "\n".join(rows) + "\n\n")
                    emitted = True
        cursor = end
    out.extend(e[2] for e in entries[cursor:])
    return "".join(out)


# A /PageLabels prefix written as a PDF hex string: get_label() returns it
# verbatim ("<FEFF0033002D>1"), the printed label being "3-1" (issue #863).
_HEX_LABEL_PREFIX_RE = re.compile(r"<([0-9A-Fa-f\s]+)>")


def _decode_hex_label_prefix(label: str) -> str | None:
    """Decode a leading PDF hex-string prefix. get_label() renders a literal
    prefix "(<B>)" and a hex one "<B>" the same way, so only unambiguous forms
    decode: UTF-16BE after the FEFF byte-order mark (no printed label starts
    with it; a final odd digit is padded with 0, as the PDF spec says), or an
    even-length PDFDocEncoding string that decodes to printable ASCII.
    Undecodable UTF-16 is absent (None), never guessed; anything else is
    returned unchanged."""
    match = _HEX_LABEL_PREFIX_RE.match(label)
    if match is None:
        return label
    digits = re.sub(r"\s", "", match.group(1))
    rest = label[match.end():]
    if digits[:4].upper() == "FEFF":
        try:
            return bytes.fromhex(digits[4:] + "0" * (len(digits) % 2)).decode("utf-16-be") + rest
        except UnicodeDecodeError:
            return None
    if len(digits) % 2:
        return label
    prefix = bytes.fromhex(digits).decode("latin-1")
    return prefix + rest if prefix.isascii() and prefix.isprintable() else label


def _page_label(page: pymupdf.Page) -> str | None:
    """Printed label, or None when the page has none (issue #271).

    A /PageLabels tree whose first rule starts after page 0 leaves the
    earlier pages unlabeled, and PyMuPDF's get_label() raises IndexError on
    them instead of returning ''. Treat that page's label as absent rather
    than failing the whole document: chunking cites a physical-page
    fallback for any span that is not fully labeled. A hex-string prefix is
    decoded to the printed text (issue #863), then made one sanitized line;
    a label longer than PAGE_LABEL_MAX_CHARS is absent (issue #998)."""
    try:
        label = page.get_label()
    except IndexError:
        return None
    if not label:
        return label
    decoded = _decode_hex_label_prefix(label)
    if decoded is None:
        return None
    line = _metadata_line(decoded)
    return line if len(line) <= PAGE_LABEL_MAX_CHARS else None


def _extract_page_texts(doc: pymupdf.Document) -> tuple[list[str], list[str | None]]:
    """Page texts and page labels (`extract_page_texts_counted` without the count)."""
    texts, labels, _ = extract_page_texts_counted(doc)
    return texts, labels


def extract_page_texts_counted(doc: pymupdf.Document) -> tuple[list[str], list[str | None], int]:
    """Page texts sanitized at extraction plus page labels, in page order, and the number of
    tag characters dropped from the page texts (a count for the ingest log).

    Lives beside the other payload rules (hashed into extraction_rules_version)
    and is unit-testable with a stub document: control/bidi/zero-width
    characters are dropped by sanitize_page_text (issue #87) before chrome
    detection sees the text, since those characters would also fracture
    chrome line-matching. Table rows are rebuilt by extract_page_text
    (issue #85). Labels are decoded and made one bounded, sanitized line;
    an unreadable or overlong label is absent (see _page_label).
    """
    page_texts: list[str] = []
    page_labels: list[str | None] = []
    tags = 0  # tag characters dropped from the page texts: a count for the log
    for i in range(doc.page_count):
        page = doc[i]
        raw = extract_page_text(page)
        tags += tag_characters(raw)
        page_texts.append(sanitize_page_text(raw))
        page_labels.append(_page_label(page))
    return page_texts, page_labels, tags
