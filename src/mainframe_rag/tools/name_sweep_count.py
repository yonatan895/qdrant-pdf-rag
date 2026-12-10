"""Name-sweep counts for one name: the read-only site check (docs/retrieval.md#name-sweep).

In the agent pod, under its serving credentials:

    python -m mainframe_rag.tools.name_sweep_count NAME [--doc-id ID] [--product P] [--version V]

It sweeps the served generation as POST /v1/where-used would, with the same ceilings
(NAME_SWEEP_MAX_CHUNKS, NAME_SWEEP_MAX_PAGES, NAME_SWEEP_TIMEOUT_S), and needs no
NAME_SWEEP_ENABLED: it writes nothing and serves nothing. It prints one JSON object of counts
and states only: never the name, a chunk's text, a document id or a heading.

Exit codes: 0 swept (complete or cut, see `cut`), 2 a usage error (argparse), 3 no phrase
index as ingest builds it, 4 the served generation or its index state is not available or
could not be read, 5 not one exact name.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from typing import Any

from mainframe_rag.agent.serving import ServingGate
from mainframe_rag.agent.where_used import phrase_index_state, sweep_limits, sweep_prefixes
from mainframe_rag.config import Settings, load_settings, qdrant_pool_limits
from mainframe_rag.ingest.rules_version import extraction_rules_version
from mainframe_rag.logs import error_type
from mainframe_rag.retrieve.name_sweep import scope_filter, sweep, sweep_name


async def counts(
    client: Any, settings: Settings, name: str, *, doc_id: str | None = None,
    product: str | None = None, version: str | None = None, gate: Any = None,
) -> tuple[int, dict[str, Any]]:
    """(exit code, the printed object) of one sweep of the served generation."""
    gate = gate if gate is not None else ServingGate(0.0)
    generation = await gate.generation(client, settings, extraction_rules_version(), fresh=True)
    if not generation.servable:
        return 4, {"outcome": "not_servable"}
    index = await phrase_index_state(client, generation.physical)
    if index == "unreadable":
        return 4, {"outcome": "index_unreadable"}
    if index != "present":
        return 3, {"outcome": "no_phrase_index", "index": index}
    result = await sweep(
        client, generation.physical, name, sweep_limits(settings),
        scope=scope_filter(product, version, doc_id), prefixes=sweep_prefixes(settings),
    )
    return 0, {
        "outcome": "swept",
        "documents": result.documents,
        "members_or_sections": len(result.groups),
        "chunks": result.chunks,
        "mentions": result.mentions,
        "candidates": result.candidates,
        "pages": result.pages,
        "cut": result.cut,
        "seconds": result.seconds,
    }


async def _run(args: argparse.Namespace, name: str) -> tuple[int, dict[str, Any]]:
    from qdrant_client import AsyncQdrantClient

    settings = load_settings()
    client = AsyncQdrantClient(
        url=settings.qdrant_url, api_key=settings.qdrant_api_key,
        timeout=settings.qdrant_timeout_s, limits=qdrant_pool_limits(settings.qdrant_url),
    )
    try:
        return await counts(client, settings, name, doc_id=args.doc_id,
                            product=args.product, version=args.version)
    finally:
        await client.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m mainframe_rag.tools.name_sweep_count",
                                     description="Counts of one name sweep (no text printed).")
    parser.add_argument("name", help="one data set name, or one member, procedure or program name")
    parser.add_argument("--doc-id", help="only this document (a converted library is one)")
    parser.add_argument("--product")
    parser.add_argument("--version")
    args = parser.parse_args(argv)
    name = sweep_name(args.name)
    if name is None:
        code, out = 5, {"outcome": "invalid_name"}
    else:
        try:
            code, out = asyncio.run(_run(args, name))
        except Exception as exc:  # noqa: BLE001 - a type, never a message, is printed
            code, out = 4, {"outcome": "unreadable", "error": error_type(exc)}
    print(json.dumps(out, sort_keys=True))
    return code


if __name__ == "__main__":
    sys.exit(main())
