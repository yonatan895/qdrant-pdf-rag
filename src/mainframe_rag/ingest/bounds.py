"""Explicit size bounds for embedding input and ingested documents.

Every bound is opt-in (0 = unbounded) and refuses, never truncates. Errors carry
counts only (no manual text, paths or upstream text), so they are safe in records,
logs and client responses. Not a rule module: nothing here changes chunk content.
"""

from __future__ import annotations

from collections.abc import Iterable


class EmbedInputTooLarge(ValueError):
    """An embedding input exceeds `embed_max_input_chars`; no model was called."""

    def __init__(self, limit: int, largest: int, count: int) -> None:
        super().__init__(
            f"embed input exceeds bound: {count} input(s) over {limit} chars (largest {largest})"
        )
        self.limit = limit
        self.largest = largest
        self.count = count


class DocumentTooLarge(ValueError):
    """A document exceeds a per-document ingest bound; it is not ingested."""

    def __init__(self, dimension: str, limit: int, actual: int) -> None:
        super().__init__(f"document exceeds ingest bound: {dimension} {actual} > {limit}")
        self.dimension = dimension
        self.limit = limit
        self.actual = actual


def require_embed_inputs_within(texts: Iterable[str], limit: int, *, extra: int = 0) -> None:
    """Refuse the whole batch when any text (plus `extra` characters the
    caller will still prepend/append, e.g. a context allowance) exceeds
    `limit`. `limit <= 0` means unbounded."""
    if limit <= 0:
        return
    largest = 0
    over = 0
    for text in texts:
        size = len(text) + extra
        largest = max(largest, size)
        if size > limit:
            over += 1
    if over:
        raise EmbedInputTooLarge(limit, largest, over)


def require_document_within(dimension: str, actual: int, limit: int) -> None:
    """Refuse a document whose `dimension` (pdf_bytes/pages/chunks) exceeds
    `limit`. `limit <= 0` means unbounded."""
    if limit > 0 and actual > limit:
        raise DocumentTooLarge(dimension, limit, actual)
