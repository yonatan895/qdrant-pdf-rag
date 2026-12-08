"""Recursive corpus walk: PDFs, and text documents where the caller asks for them.

`walk_pdfs` collects *.pdf only and ignores .pdx/.idx catalogs. `walk_documents` adds the
text suffixes it is given (a subset of `TEXT_SUFFIXES`); which suffixes a run asks for is the
operator's choice (`ingest.corpus_scan.text_suffixes`), which reader a walked file gets is
decided here, by its suffix alone."""

from __future__ import annotations

from pathlib import Path

VENDOR_MARKERS = {
    "broadcom": "Broadcom",
    "ca-": "Broadcom",
    "/ca/": "Broadcom",
    "bmc": "BMC",
    "precisely": "Precisely",
    "ibm": "IBM",
    "red-hat": "Red Hat",
    "redhat": "Red Hat",
}

# Dot-prefixed dirs are already excluded by the startswith(".") check; these
# are the non-dot dirs to skip.
_IGNORED_DIRS = {"__MACOSX", "lost+found"}

PDF_SUFFIX = ".pdf"
# Text documents (`ingest.text_doc`): Markdown, whose headings give the title and the
# heading path, and plain text, in which no line is structure. One spelling each; a file
# with any other suffix is not a document.
MARKDOWN_SUFFIX = ".md"
PLAIN_TEXT_SUFFIX = ".txt"
TEXT_SUFFIXES: tuple[str, ...] = (MARKDOWN_SUFFIX, PLAIN_TEXT_SUFFIX)


def is_text_document(path: Path) -> bool:
    """True for a file the text reader takes, False for one the PDF parser takes."""
    return path.suffix.lower() in TEXT_SUFFIXES


def infer_from_path(pdf: Path, root: Path) -> tuple[str, str, str]:
    """If the file is exactly root/vendor/product/version/file.pdf, use that.
    Else unknown: a deeper tree (an IBM kit's kit/form/doc/pdf folders) is
    not this layout, and reading it as one stores folder names as product
    and version (issue #849)."""
    try:
        rel = pdf.resolve().relative_to(root.resolve())
    except ValueError:
        return "unknown", "unknown", ""
    parts = rel.parts
    if len(parts) == 4:
        return parts[0], parts[1], parts[2]
    return "unknown", "unknown", ""


def detect_vendor(path: Path, root: Path | None) -> str:
    """Vendor from VENDOR_MARKERS, searched only in the path below the corpus
    root (issue #839): the mount's own name never decides a file's vendor, so
    moving the corpus keeps every source revision. With no root, only the
    file name is searched; a path outside the root is unknown."""
    if root is None:
        rel = path.name
    else:
        try:
            rel = path.resolve().relative_to(root.resolve()).as_posix()
        except ValueError:
            return "unknown"
    # The leading "/" lets the "/ca/" marker match a top-level directory.
    p = "/" + rel.lower().replace("\\", "/")
    for marker, vendor in VENDOR_MARKERS.items():
        if marker in p:
            return vendor
    return "unknown"


def walk_pdfs(root: Path) -> list[Path]:
    return walk_documents(root)


def walk_documents(root: Path, text_suffixes: tuple[str, ...] = ()) -> list[Path]:
    """PDFs plus the files with one of `text_suffixes`, in one sorted order. With no text
    suffix this is the PDF walk, path for path."""
    unknown = set(text_suffixes) - set(TEXT_SUFFIXES)
    if unknown:
        raise ValueError(f"not a text document suffix: {sorted(unknown)}")
    wanted = {PDF_SUFFIX, *text_suffixes}
    pdfs: list[Path] = []
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        # Issue #594: filter only parts below root. Checking absolute
        # path.parts skips every file when the corpus root itself sits
        # under a dot-directory (e.g. ~/.config/...).
        try:
            rel_parts = path.relative_to(root).parts
        except ValueError:
            continue
        if any(part.startswith(".") or part in _IGNORED_DIRS for part in rel_parts):
            continue
        if path.suffix.lower() not in wanted:
            continue
        pdfs.append(path)
    return pdfs
