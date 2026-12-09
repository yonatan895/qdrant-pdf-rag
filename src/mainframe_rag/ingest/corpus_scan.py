"""Corpus planning scan: confinement and readability around `walk_documents`.

`walk_documents` (a rules-version module) follows file symlinks anywhere and its `rglob`
hides unreadable directories; publication certifies the whole corpus, so the planner refuses
both before any parse. Messages carry corpus-relative paths and fixed text only.

Which text documents a run walks beside the PDFs is the operator's two switches, turned into
suffixes here and nowhere else (`text_suffixes`): the plan, the publication prewalk and the
readability probe all take that one answer."""

from __future__ import annotations

import hashlib
import json
import logging
import os
from dataclasses import dataclass
from pathlib import Path

from mainframe_rag.ingest.ibm_pdf import sha256_file
from mainframe_rag.ingest.walk import (
    _IGNORED_DIRS,
    MARKDOWN_SUFFIX,
    PDF_SUFFIX,
    PLAIN_TEXT_SUFFIX,
    walk_documents,
)

log = logging.getLogger(__name__)


def text_suffixes(*, markdown: bool, plain: bool) -> tuple[str, ...]:
    """The text suffixes a run walks: `ingest_text_md_enabled` and `ingest_text_txt_enabled`
    (operator keys INGEST_TEXT_MD_ENABLED and INGEST_TEXT_TXT_ENABLED)."""
    return (*((MARKDOWN_SUFFIX,) if markdown else ()), *((PLAIN_TEXT_SUFFIX,) if plain else ()))


UNREADABLE_FILE_TYPE = "UnreadableFile"
UNREADABLE_FILE_MESSAGE = "source file unreadable (permission or I/O error); document not ingested"


class CorpusScanError(RuntimeError):
    """Fail-closed planning refusal (stable `code`); the run never starts."""

    code = "corpus_scan"


class OutOfRootLinkError(CorpusScanError):
    code = "corpus_symlink_outside_root"

    def __init__(self, rels: list[str]) -> None:
        self.rels = rels
        super().__init__(
            f"{self.code}: {len(rels)} corpus file(s) are symlinks resolving outside the "
            f"corpus root (refusing before any parse): {', '.join(rels[:10])}"
        )


class UnreadableSubtreeError(CorpusScanError):
    code = "corpus_subtree_unreadable"

    def __init__(self, rels: list[str]) -> None:
        self.rels = rels
        super().__init__(
            f"{self.code}: {len(rels)} corpus director(ies)/file(s) cannot be traversed, so "
            f"the walk would be partial (refusing before any publication): {', '.join(rels[:10])}"
        )


class WalkedFileMovedError(CorpusScanError):
    """Parse-time re-check: the walked path now resolves outside the corpus root."""

    code = "walked_file_outside_root"

    def __init__(self) -> None:
        super().__init__(f"{self.code}: walked file no longer resolves inside the corpus root")


class WalkedFileChangedError(CorpusScanError):
    """Parse-time re-check: the file's bytes differ from the walk-time digest."""

    code = "walked_file_changed"

    def __init__(self) -> None:
        super().__init__(f"{self.code}: walked file changed after the corpus scan")


class ParseScratchError(RuntimeError):
    """The private verified copy could not be written; fixed text, no errno or path."""

    code = "parse_scratch_failed"

    def __init__(self) -> None:
        super().__init__(f"{self.code}: the private copy of the document could not be written")


def require_inside_root(path: Path, corpus_root: str | None) -> None:
    """Worker-side confinement re-check right before parsing (TOCTOU)."""
    if corpus_root and not path.resolve().is_relative_to(Path(corpus_root).resolve()):
        raise WalkedFileMovedError


def private_verified_copy(path: Path, corpus_root: str, walk_sha: str, tmp_dir: str) -> tuple[Path, Path]:
    """Copy the walked file once into a private root, hashing the copied bytes; raises
    WalkedFileChangedError unless they equal `walk_sha`. Returns (lexical path, private root),
    with in-root symlinks recreated so the parser sees the same stem, layout and identity."""
    root = Path(corpus_root)
    try:
        resolved_rel = path.resolve().relative_to(root.resolve())
    except ValueError:
        raise WalkedFileMovedError from None
    try:
        lexical_rel = path.relative_to(root)
    except ValueError:
        lexical_rel = resolved_rel
    private_root = Path(tmp_dir) / "root"
    target = private_root / resolved_rel
    digest = hashlib.sha256()
    # Only scratch-side errors become ParseScratchError; source read errors keep their type.
    with open(path, "rb") as src:
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            dst = open(target, "wb")  # noqa: SIM115 — closed in the finally below
        except OSError:
            raise ParseScratchError from None
        try:
            for block in iter(lambda: src.read(1 << 20), b""):
                digest.update(block)
                try:
                    dst.write(block)
                except OSError:
                    raise ParseScratchError from None
        finally:
            try:
                dst.close()
            except OSError:
                raise ParseScratchError from None
    if digest.hexdigest() != walk_sha:
        raise WalkedFileChangedError
    if lexical_rel == resolved_rel:
        return target, private_root
    link = private_root / lexical_rel
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(target)
    return link, private_root


@dataclass(frozen=True)
class CorpusScan:
    entries: list[tuple[str, str]]  # (path, sha256) of readable documents
    unreadable: list[str]


def _rel(path: Path | str, root: Path) -> str:
    try:
        return Path(path).relative_to(root).as_posix()
    except ValueError:
        return "<outside-root>"


def _traversal_problems(root: Path, suffixes: tuple[str, ...]) -> list[str]:
    """Unlistable directories and un-stat-able document names, both of which `rglob` hides."""
    bad: list[str] = []

    def onerror(exc: OSError) -> None:
        bad.append(_rel(exc.filename or root, root))

    for dirpath, dirnames, filenames in os.walk(root, onerror=onerror):
        here = Path(dirpath)
        kept = []
        for name in sorted(dirnames):
            if name.startswith(".") or name in _IGNORED_DIRS:
                continue
            if (here / name).is_symlink():
                log.info(
                    json.dumps(
                        {"action": "symlinked_dir_skipped", "path": _rel(here / name, root)}
                    )
                )
                continue
            kept.append(name)
        dirnames[:] = kept
        for name in filenames:
            if name.startswith(".") or not name.lower().endswith(suffixes):
                continue
            try:
                os.stat(here / name)
            except PermissionError:
                bad.append(_rel(here / name, root))
            except OSError:
                pass  # dangling link: not a file to the walker either
    return sorted(set(bad))


def confined_documents(src: Path, text: tuple[str, ...] = ()) -> list[Path]:
    """`walk_documents(src, text)` unchanged when every document resolves inside the root and
    the tree is fully traversable; otherwise raises a typed `CorpusScanError`. With no text
    suffix the corpus is its PDFs."""
    bad_tree = _traversal_problems(src, (PDF_SUFFIX, *text))
    if bad_tree:
        raise UnreadableSubtreeError(bad_tree)
    pdfs = walk_documents(src, text)
    real_root = src.resolve()
    outside = [p for p in pdfs if not p.resolve().is_relative_to(real_root)]
    if outside:
        raise OutOfRootLinkError([_rel(p, src) for p in outside])
    return pdfs


def split_readable(pdfs: list[Path]) -> tuple[list[Path], list[Path]]:
    readable: list[Path] = []
    unreadable: list[Path] = []
    for p in pdfs:
        try:
            with open(p, "rb") as handle:
                handle.read(1)
        except OSError:
            unreadable.append(p)
        else:
            readable.append(p)
    return readable, unreadable


def scan_corpus(src: Path, *, limit: int | None = None, text: tuple[str, ...] = ()) -> CorpusScan:
    """Confined walk + hash; an unreadable file is reported, not raised."""
    pdfs = confined_documents(src, text)
    if limit:
        pdfs = pdfs[:limit]
    entries: list[tuple[str, str]] = []
    unreadable: list[str] = []
    for p in pdfs:
        try:
            entries.append((str(p), sha256_file(p)))
        except OSError:
            unreadable.append(str(p))
    return CorpusScan(entries, unreadable)


def unreadable_paths(src: Path, text: tuple[str, ...] = ()) -> list[str]:
    """Readability probe for a pre-hashed (publication) walk."""
    return [str(p) for p in split_readable(confined_documents(src, text))[1]]
