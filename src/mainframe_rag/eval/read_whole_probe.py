"""Read-whole site probe (docs/deploy.md#read-whole): one named document read whole, one fixed
question, a text-free receipt.

    python -m mainframe_rag.eval.read_whole_probe --document DOC_ID [--member MEMBER] [--receipt PATH]

Run in the agent pod, as its own process, with the pod's environment: the serving (read-only)
Qdrant key, the reasoning model and its gateway key. It reads the serving generation the agent
validates, takes one stored chunk of the named text document (or of MEMBER of the named
library) as the only hit, runs the answer path's read-whole stage on it with READ_WHOLE_ENABLED
on and every other key as the pod holds it, and streams one answer to a fixed question. No
serving route is called and nothing is written. Only the named document or member is judged;
companions the pod's READ_WHOLE_COMPANIONS bring are counted apart. The receipt (probe_receipt) holds counts,
milliseconds, a closed finish word and digests: never the question, the answer, a document's
text or its name. Exit codes: 0 read whole and finished, 1 not, 2 refused input, 3 probe error.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import os
import re
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from mainframe_rag.probe_receipt import EXIT_REFUSED, Receipt, write_receipt

PROBE = "read_whole"
CHECK = "read_whole.one_document"
# The one question (fixed; never printed). It asks for the whole document, so the answer
# needs its far parts.
QUESTION = "Summarise this document from its first step to its last, citing the excerpts."
FINISHES = ("stop", "length", "content_filter", "tool_calls", "abort")
# Points counted for chunks_stored, at most (a document past it is counted as this).
def digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:12]


def _conditions(document: str, member: str | None) -> list[Any]:
    from qdrant_client import models

    must = [models.FieldCondition(key="doc_id", match=models.MatchValue(value=document))]
    if member is not None:
        must.append(models.FieldCondition(key="heading_path", match=models.MatchValue(value=member)))
    return must


async def _stored(store: Any, collection: str, must: list[Any]) -> int:
    from qdrant_client import models

    result = await store.count(collection, count_filter=models.Filter(must=must), exact=True)
    return int(result.count)


async def probe(
    settings: Any, document: str, member: str | None, *, store: Any, model: Any, tokenizer: Any,
    release: str, clock: Callable[[], float] = time.monotonic,
) -> Receipt:
    """One read and one answer; `settings` is bound to the serving physical collection."""
    from qdrant_client import models

    from mainframe_rag.agent.answer_core import (
        AnswerCoreDeps,
        AnswerCoreInput,
        execute_answer_core_stream,
    )
    from mainframe_rag.agent.answer_whole import read_whole
    from mainframe_rag.agent.model_adapter import ModelAdapter
    from mainframe_rag.retrieve.query import hit_from_payload

    receipt = Receipt(PROBE)
    named = digest(document if member is None else f"{document}({member})")
    identity = {"document": named, "release": digest(release) if release else "unknown",
                "model": digest(str(settings.llm_model_reasoning))}
    update: dict[str, Any] = {"read_whole_enabled": True}
    if member is not None:
        update["read_whole_libraries"] = document
    settings = settings.model_copy(update=update)
    seed, _ = await store.scroll(settings.qdrant_collection, scroll_filter=models.Filter(
        must=_conditions(document, member)), limit=1, with_payload=True)
    if not seed:
        receipt.add(CHECK, "fail", reason="not_found", **identity)
        return receipt
    payload = seed[0].payload or {}
    source_rev = str(payload.get("source_rev", ""))
    unit = [models.FieldCondition(key="source_rev", match=models.MatchValue(value=source_rev))]
    if member is not None:
        unit.append(models.FieldCondition(key="heading_path", match=models.MatchValue(value=member)))
    stored = await _stored(store, settings.qdrant_collection, unit)
    started = clock()
    hits, outcome = await read_whole(store, settings, [hit_from_payload(str(seed[0].id), payload, 1.0)],
                                     product=None, version=None)
    stage_ms = round((clock() - started) * 1000)
    deps = AnswerCoreDeps(settings=settings, llm=ModelAdapter(model), retrieve=_no_search,
                          tokenizer=tokenizer, neighbours=store)
    source = AnswerCoreInput(query=QUESTION, hits=hits, query_kind="probe", timings={}, read_whole=outcome)
    first: float | None = None
    output: Any = None
    started = clock()
    async for event in execute_answer_core_stream(source, deps):
        if event["type"] == "token" and event["ttft_ms"] is not None and first is None:
            first = clock()
        elif event["type"] == "final":
            output = event["output"]
    total_ms = round((clock() - started) * 1000)
    # Only the probed unit is judged; companions the pod's settings bring are reported apart.
    seed_id = str(seed[0].id)
    units = list(outcome.units) if outcome is not None else []
    probed = next((unit for unit in units if seed_id in unit), (seed_id,))
    entries = output.evidence.entries
    untrimmed = {e.chunk_id for e in entries if e.start_char == 0 and e.included_chars == e.source_chars > 0}
    packed = len(untrimmed.intersection(probed))
    whole = probed in units and packed == stored
    companions = [unit for unit in outcome.whole_units(entries) if unit != probed] if outcome else []
    finish = output.finish_reason if output.finish_reason in FINISHES else "other"
    receipt.add(
        CHECK, "pass" if whole and finish == "stop" else "fail",
        read_whole=whole, chunks_stored=stored, chunks_packed=packed,
        companions_read=len(companions), companion_chunks=sum(len(unit) for unit in companions),
        prompt_tokens=output.usage.prompt_tokens or None, stage_ms=stage_ms,
        first_token_ms=None if first is None else round((first - started) * 1000),
        total_ms=total_ms, finish=finish, **identity)
    return receipt


async def _no_search(*args: Any, **kwargs: Any) -> Any:
    raise AssertionError("the probe makes no search")


async def _main(document: str, member: str | None) -> Receipt:  # pragma: no cover - site only
    from qdrant_client import AsyncQdrantClient

    from mainframe_rag.agent.answer import HttpxLLMClient
    from mainframe_rag.agent.serving import ServingGate
    from mainframe_rag.agent.tokenizer import build_tokenizer
    from mainframe_rag.config import Settings, qdrant_pool_limits
    from mainframe_rag.ingest.rules_version import extraction_rules_version

    settings = Settings()
    store = AsyncQdrantClient(url=settings.qdrant_url, api_key=settings.qdrant_api_key,
                              timeout=settings.qdrant_timeout_s,
                              limits=qdrant_pool_limits(settings.qdrant_url),
                              headers={"Accept-Encoding": "identity"})
    model = HttpxLLMClient(settings)
    try:
        generation = await ServingGate(0.0).generation(store, settings, extraction_rules_version(), fresh=True)
        if not generation.servable:
            receipt = Receipt(PROBE)
            receipt.add(CHECK, "fail", reason="not_servable")
            return receipt
        bound = settings.model_copy(update={"qdrant_collection": generation.physical})
        tokenizer = await asyncio.to_thread(build_tokenizer, bound)
        return await probe(bound, document, member, store=store, model=model, tokenizer=tokenizer,
                           release=os.environ.get("IMAGE_SHA", ""))
    finally:
        await store.close()
        closer = getattr(model, "aclose", None) or getattr(model, "close", None)
        if closer is not None:
            result = closer()
            if asyncio.iscoroutine(result):
                await result


def main(argv: list[str] | None = None) -> int:  # pragma: no cover - site only
    from mainframe_rag.config import (
        READ_WHOLE_DOC_ID,
        READ_WHOLE_DOC_ID_MAX_CHARS,
        READ_WHOLE_MEMBER,
    )

    parser = argparse.ArgumentParser(description="Read one document whole and print a text-free receipt.")
    parser.add_argument("--document", required=True)
    parser.add_argument("--member")
    parser.add_argument("--receipt", type=Path)
    args = parser.parse_args(argv)
    if not re.fullmatch(READ_WHOLE_DOC_ID, args.document) or len(args.document) > READ_WHOLE_DOC_ID_MAX_CHARS or (
            args.member is not None and not re.fullmatch(READ_WHOLE_MEMBER, args.member)):
        print("read_whole_probe: --document must be a document id and --member a member name",
              file=sys.stderr)
        return EXIT_REFUSED
    receipt = Receipt(PROBE)
    try:
        receipt = asyncio.run(_main(args.document, args.member))
    except Exception as exc:  # noqa: BLE001 — the receipt keeps the class only
        receipt.abort(exc, (CHECK,))
    write_receipt(receipt, sys.stdout, args.receipt)
    return receipt.exit_code()


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
