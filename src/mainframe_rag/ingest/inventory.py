"""Ingest inventory: JSONL progress log (path, sha256, doc_id, pages, chunks, status).

Used to resume runs and to report per-file results. One JSON object per line;
writes are append-only small lines so concurrent workers are safe enough.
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
    rules_version: str | None = None  # extraction-rules version (issue #124)
    # Completion binding (issue #359): the committed generation this record
    # was verified against. Additive — records predating it carry None and
    # never satisfy the bound skip; the planner re-verifies in Qdrant.
    generation_id: str | None = None
    chunk_ids_digest: str | None = None
    content_digest: str | None = None
    # Representation contract the doc was committed under (issue #362).
    # Additive — records predating it carry None and lose nothing.
    manifest_digest: str | None = None
    # Source-revision provenance (issue #361): vendor|product|version|sha256
    # (normalized) for the 361B selector migration. Additive — records
    # predating it carry None and lose nothing.
    source_rev: str | None = None
    finished_at: float = Field(default_factory=time.time)


# Statuses that certify a committed document (should_skip, approvals, coverage).
COMPLETE_STATUSES = ("upserted", "skipped")


def _read_records(progress_path: Path) -> Iterator[InventoryRecord]:
    """Every parseable record in file order; a torn or foreign line is
    skipped, not fatal."""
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
    """Latest record per path from an existing JSONL file.

    Crash-survival contract: records are appended one JSON object per line
    with an open/close per append (never buffered in-process), so a crash
    mid-run leaves every completed record on disk; a torn final line is
    ignored, not fatal."""
    return {rec.path: rec for rec in _read_records(progress_path)}


def complete_revision_history(progress_path: Path) -> dict[str, dict[str, str]]:
    """Every source revision a complete record ever stamped, per path, with
    the content digest that record carried: {path: {source_rev: sha256}}.
    Reads the existing ledger as it is: records predating
    revision stamps carry no source_rev and contribute nothing."""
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
    """Refresh lineage per path (docs/ingest.md, refresh lineage rule): the
    revisions a refresh of that path may replace. It is the latest record's
    source_rev, whatever its status, plus every revision a complete record
    of the path ever stamped. A failed, empty, dry or rolled-back latest
    record therefore never erases the revision the path last published.

    Cross-path guard: a revision from the history (not the latest record's
    own) is left out when another path names it in its own history or latest
    record, or when its recorded bytes are walked under another path in this
    run. Another path may serve the same revision, and one path's history
    never replaces another path's document. A left-out revision is handled
    by the committed-sibling and residue rules."""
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
    """Skip when this exact file already finished under the SAME extraction
    rules (issue #124): the record carries the rules version its payloads
    were extracted with, and a content-unchanged file must still re-ingest
    when the rules changed — otherwise a regex widening desyncs queries
    (new rules) from payloads (old rules) and recall collapses silently.
    Records from before versioning carry no field and never skip.
    A latest status of `skipped` counts as finished exactly like
    `upserted`: the writer records it only when the document was
    already complete, so re-parsing it every run would never let the
    ledger converge (issue #1215).
    `--reingest` (issue #179) forces re-extraction of every doc, so a
    forced run never skips on the progress file."""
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
