"""Ingest inventory: JSONL progress log (path, sha256, doc_id, pages, chunks, status).

Resumes runs and reports per-file results. Appends are one small line each, so
concurrent workers are safe enough.
"""

from __future__ import annotations

import time
from collections.abc import Iterable, Iterator
from pathlib import Path

from pydantic import BaseModel, Field, ValidationError


class InventoryRecord(BaseModel):
    path: str
    sha256: str
    doc_id: str | None = None
    pages: int = 0
    chunks: int = 0
    status: str = "pending"  # upserted | skipped | dry | error | empty | retired (set before append)
    seconds: float = 0.0
    error: str | None = None
    error_type: str | None = None  # exception class name, for typed triage
    rules_version: str | None = None
    # Completion binding: a record without it never satisfies the bound skip; the planner
    # re-verifies in Qdrant.
    generation_id: str | None = None
    chunk_ids_digest: str | None = None
    content_digest: str | None = None
    # Representation contract at commit, recorded for audit; nothing reads it (the forced-resume
    # gate compares the completion marker's digest).
    manifest_digest: str | None = None
    # Source revision: vendor|product|version|sha256 (normalized); None on older records.
    source_rev: str | None = None
    finished_at: float = Field(default_factory=time.time)


# Statuses that certify a committed document; the writer records `skipped` only for one
# already complete, so it counts as finished (otherwise the ledger never converges).
COMPLETE_STATUSES = ("upserted", "skipped")


def _read_records(progress_path: Path) -> Iterator[InventoryRecord]:
    """Every parseable record in file order; a torn or foreign line is skipped, not fatal."""
    if not progress_path.exists():
        return
    for line in progress_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            yield InventoryRecord.model_validate_json(line)
        except (ValidationError, ValueError):
            continue


def load_inventory(progress_path: Path) -> dict[str, InventoryRecord]:
    """Latest record per path. Each append opens and closes the file (never buffered), so a
    crash mid-run leaves every completed record on disk."""
    return {rec.path: rec for rec in _read_records(progress_path)}


def complete_revision_history(progress_path: Path) -> dict[str, dict[str, str]]:
    """{path: {source_rev: sha256}} for every revision a complete record of the path stamped;
    records without source_rev contribute nothing."""
    history: dict[str, dict[str, str]] = {}
    for rec in _read_records(progress_path):
        if rec.status in COMPLETE_STATUSES and rec.source_rev is not None:
            history.setdefault(rec.path, {})[rec.source_rev] = rec.sha256
    return history


def refresh_lineage(
    latest: dict[str, InventoryRecord],
    history: dict[str, dict[str, str]],
    walked: Iterable[tuple[str, str]],
) -> dict[str, frozenset[str]]:
    """Revisions a refresh of each path may replace: the latest record's source_rev plus every
    revision a complete record of the path stamped, minus history revisions another path claims
    or walks this run (docs/ingest.md, refresh lineage rule)."""
    claims: dict[str, set[str]] = {}
    for path, stamped in history.items():
        for rev in stamped:
            claims.setdefault(rev, set()).add(path)
    for path, rec in latest.items():
        if rec.source_rev is not None:
            claims.setdefault(rec.source_rev, set()).add(path)
    walked_by_sha: dict[str, set[str]] = {}
    for path, sha in walked:
        walked_by_sha.setdefault(sha, set()).add(path)
    lineage: dict[str, frozenset[str]] = {}
    for path, rec in latest.items():
        revs = {
            rev
            for rev, sha in history.get(path, {}).items()
            if not (claims.get(rev, set()) - {path}) and not (walked_by_sha.get(sha, set()) - {path})
        }
        if rec.source_rev is not None:
            revs.add(rec.source_rev)
        lineage[path] = frozenset(revs)
    return lineage


def should_skip(
    record: InventoryRecord | None,
    sha256: str,
    allow_dry: bool = False,
    rules_version: str | None = None,
    force_reingest: bool = False,
) -> bool:
    """Skip when this exact file already finished under the same extraction rules version:
    unchanged bytes must re-ingest after a rules change, or queries desync from payloads and
    recall collapses silently. `force_reingest` (`--reingest`) never skips."""
    if force_reingest:
        return False
    if not (record and record.sha256 == sha256):
        return False
    if record.rules_version != rules_version:
        return False
    return record.status in COMPLETE_STATUSES or (allow_dry and record.status == "dry")


def append_record(progress_path: Path, record: InventoryRecord) -> None:
    progress_path.parent.mkdir(parents=True, exist_ok=True)
    with open(progress_path, "a", encoding="utf-8") as f:
        f.write(record.model_dump_json() + "\n")
