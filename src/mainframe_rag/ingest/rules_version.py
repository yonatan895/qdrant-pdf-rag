"""Extraction-rules version: sha256 over the exact source bytes of the payload-producing
rule modules, never a hand-bumped string. Ingest skips unchanged files on file sha plus this
version, so a rules change must change it or payloads silently keep the old rules.
The set is closed under package imports (a rule module imports only rule modules);
tests/test_rules_version.py enforces the closure."""

from __future__ import annotations

import hashlib
from functools import lru_cache
from pathlib import Path

_RULE_MODULES: tuple[str, ...] = (
    "regexes.py",
    "ingest/ibm_pdf.py",
    "ingest/chrome.py",
    "ingest/chunk.py",
    "ingest/classify.py",
    "ingest/walk.py",  # vendor/product/version labels from path and markers
    "ingest/identity.py",  # source-revision key and label normalization
    "ingest/payload.py",  # the stored field mapping
    "ingest/text_doc.py",  # what a text document stores: normalisation, title, pages, outline
    "ingest/embed_text.py",  # the string each chunk embeds
)


def rule_module_paths() -> tuple[Path, ...]:
    """Absolute paths of the rule modules; raises RuntimeError when one is missing."""
    pkg_root = Path(__file__).resolve().parent.parent  # .../mainframe_rag
    paths = []
    for rel in _RULE_MODULES:
        p = pkg_root / rel
        if not p.exists():
            raise RuntimeError(f"extraction rules module missing: {rel}")
        paths.append(p)
    return tuple(paths)


def hash_rule_files(paths: tuple[Path, ...]) -> str:
    """sha256 (first 16 hex) over (name, bytes) pairs; the name is folded in so a
    module swap between paths cannot collide."""
    digest = hashlib.sha256()
    for p in sorted(paths, key=lambda x: x.name):
        digest.update(p.name.encode("utf-8"))
        digest.update(b"\0")
        digest.update(p.read_bytes())
    return digest.hexdigest()[:16]


@lru_cache(maxsize=1)
def extraction_rules_version() -> str:
    """Version of the rules on disk, cached per process; a mid-run tree switch is
    caught by the shell-safety rule, not by this cache."""
    return hash_rule_files(rule_module_paths())
