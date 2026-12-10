"""The strings each chunk embeds, and the digest stored for the dense one: an extraction-rules
module (`rules_version._RULE_MODULES`), so an edit to the recipe, to which leg takes the
contextual prefix, or to the digest moves the extraction rules version, and a collection is never
resumed with two recipes in it. It imports only rule modules and the standard library."""

from __future__ import annotations

import hashlib

from mainframe_rag.ingest.chunk import Chunk


def build_embed_text(
    product: str | None,
    version: str | None,
    doc_id: str,
    title: str,
    heading_path: str,
    body: str,
    context: str | None = None,
) -> str:
    """Embed this string, not the body alone (architecture.md section 4.2).
    The optional contextual prefix sits between the heading path
    and the body so the chunk's own terms keep the tail position."""
    header = " ".join(p for p in (product, version, doc_id) if p)
    return "\n".join(p for p in (header, title, heading_path, context, body) if p)


def chunk_embed_text(
    chunk: Chunk,
    product: str | None,
    version: str | None,
    title: str,
    context: str | None = None,
) -> str:
    return build_embed_text(
        product, version, chunk.doc_id, title, chunk.heading_path, chunk.text,
        context=context,
    )


def dense_embed_input(
    chunk: Chunk, product: str | None, version: str | None, title: str, context: str | None
) -> str:
    """The exact string the dense leg embeds for one chunk: the recipe with the contextual prefix
    when one was used. The embed call and the stored digest both take it from here."""
    return chunk_embed_text(chunk, product, version, title, context=context)


def sparse_embed_input(chunk: Chunk, product: str | None, version: str | None, title: str) -> str:
    """The sparse (BM25) leg never takes the contextual prefix: it must keep matching the raw
    terms operators type, never model prose."""
    return chunk_embed_text(chunk, product, version, title)


def dense_input_sha256(text: str) -> str:
    """Stored as `dense_input_sha256`: SHA-256, 64 lower-case hex, of the UTF-8 bytes of
    `dense_embed_input`'s string. Anything an embedder adds after it (a server-side prefix,
    truncation, pooling) is not bound."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()
