"""The string each chunk embeds, on both legs: an extraction-rules module
(`rules_version._RULE_MODULES`), so an edit to the recipe moves the extraction rules version
and a collection is never resumed with two recipes in it. It imports only rule modules.

Which leg takes the optional contextual prefix (dense only) is `embed.embed_batch`'s decision
and is not part of the recipe."""

from __future__ import annotations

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
