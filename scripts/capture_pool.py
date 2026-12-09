#!/usr/bin/env python3
"""Record live prefetch pools (retrieve/query.py's own prefetch legs, optional CE scores) for offline replay.

Records never carry chunk text (log contract) but do carry query text, so a site's pools stay inside the gap.

Usage: .venv/bin/python scripts/capture_pool.py --golden evals/golden.jsonl --out /tmp/pools.jsonl [--no-ce] [--depth 200]
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[1]
if str(REPO / "scripts") not in sys.path:
    # No import in this module needs scripts/ on sys.path (the venue checks live in mainframe_rag.eval.datasets).
    sys.path.insert(0, str(REPO / "scripts"))

from mainframe_rag.eval.datasets import (
    DEV_GOLDEN_PATH,
    DatasetError,
    is_generated_source,
    read_golden_text,
    require_rc_for_collection,
    require_rc_for_golden,
)

# Bounds a capture's Qdrant reads while still sweeping deeper than production prefetch.
MAX_CAPTURE_DEPTH = 200
# rerank_candidates is capped at 100 (config.py), so deeper CE scores could never be replayed.
CE_DEPTH_MAX = 100

# Live-only imports stay inside functions so unit collection never needs qdrant-client or weights.


def legs_to_record(
    query: str,
    query_kind: str,
    legs: list[dict[str, Any]],
    ce_by_id: dict[str, float],
    meta: dict[str, Any],
) -> dict[str, Any]:
    """Serialize prefetch legs (rank-ordered dense/sparse ScoredPoints) to a replayable record; no I/O.

    Raises ValueError on a non-finite CE score (a corrupt capture).
    """
    if not isinstance(query, str) or not query:
        raise ValueError("record needs a non-empty query string")
    if not isinstance(legs, list) or not legs:
        raise ValueError("record needs at least one leg")
    chunks: dict[str, dict[str, Any]] = {}
    leg_rows = []
    for pos, leg in enumerate(legs):
        if not isinstance(leg, dict):
            raise TypeError(f"leg {pos}: must be a dict")
        for key in ("dense", "sparse"):
            points = leg.get(key)
            if not isinstance(points, list):
                raise TypeError(f"leg {pos}: {key!r} must be a point list")
            for point in points:
                pid = str(point.id)
                if pid not in chunks:
                    payload = point.payload or {}
                    ctype = payload.get("chunk_type", "narrative")
                    if ctype is None:
                        ctype = "narrative"  # mirrors _to_hit defaulting
                    if not isinstance(ctype, str):
                        raise TypeError(f"chunk {pid!r}: 'chunk_type' must be a string")
                    chunks[pid] = {
                        "doc_id": str(payload.get("doc_id") or ""),
                        "page": str(payload.get("page_label") or ""),
                        "chunk_type": ctype,
                    }
                    # Live diversification buckets by the physical page (query._page_key), not the label.
                    page_start = payload.get("page_start")
                    if type(page_start) is int and page_start >= 0:
                        chunks[pid]["page_start"] = page_start
        leg_rows.append(
            {
                "effective_text": str(leg.get("effective_text") or ""),
                "filter_fallback": bool(leg.get("filter_fallback", False)),
                "dense": [str(p.id) for p in leg["dense"]],
                "sparse": [str(p.id) for p in leg["sparse"]],
            }
        )
    ce: dict[str, float] = {}
    for cid, score in ce_by_id.items():
        if isinstance(score, bool) or not isinstance(score, (int, float)):
            raise TypeError(f"chunk {cid!r}: CE score must be a number")
        if not math.isfinite(score):
            raise ValueError(f"chunk {cid!r}: CE score must be finite")
        ce[str(cid)] = float(score)
    return {
        "query": query,
        "query_kind": query_kind,
        "legs": leg_rows,
        "chunks": chunks,
        "ce": ce,
        "_meta": dict(meta),
    }


def _require_rank(value: Any, row_id: str, leg: str) -> int | None:
    if value is None:
        return None
    if type(value) is not int or value < 0:
        raise ValueError(f"replay row {row_id!r}: {leg}_rank must be a non-negative int")
    return value


def replay_pool(rows: list[dict[str, Any]]) -> tuple[list, list, dict[str, float | None]]:
    """Validate recorded rows and rebuild (dense, sparse, ce_by_id) legs in recorded rank order.

    Raises TypeError for wrong shapes and ValueError for bad values; never silently ranks.
    """
    from qdrant_client.http import models

    if not isinstance(rows, list):
        raise TypeError("replay pool must be a list of row dicts")
    seen_ids: set[str] = set()
    seen_ranks: dict[str, set[int]] = {"dense": set(), "sparse": set()}
    dense_ranked: list[tuple[int, dict[str, Any]]] = []
    sparse_ranked: list[tuple[int, dict[str, Any]]] = []
    ce_by_id: dict[str, float | None] = {}
    for pos, row in enumerate(rows):
        if not isinstance(row, dict):
            raise TypeError(f"replay row {pos}: must be a dict")
        row_id = row.get("id")
        if not isinstance(row_id, str) or not row_id:
            raise ValueError(f"replay row {pos}: 'id' must be a non-empty string")
        if row_id in seen_ids:
            raise ValueError(f"replay row {row_id!r}: duplicate id")
        seen_ids.add(row_id)
        dense_rank = _require_rank(row.get("dense_rank"), row_id, "dense")
        sparse_rank = _require_rank(row.get("sparse_rank"), row_id, "sparse")
        if dense_rank is None and sparse_rank is None:
            raise ValueError(f"replay row {row_id!r}: needs a rank on at least one leg")
        for leg, rank in (("dense", dense_rank), ("sparse", sparse_rank)):
            if rank is not None:
                if rank in seen_ranks[leg]:
                    raise ValueError(f"replay row {row_id!r}: duplicate {leg}_rank {rank}")
                seen_ranks[leg].add(rank)
        ce = row.get("ce")
        if ce is None:
            ce_by_id[row_id] = None  # CE-less recording: RRF-only replay
        else:
            if isinstance(ce, bool) or not isinstance(ce, (int, float)) or not math.isfinite(ce):
                raise ValueError(f"replay row {row_id!r}: 'ce' must be a finite number")
            ce_by_id[row_id] = float(ce)
        chunk_type = row.get("chunk_type", "narrative")
        if chunk_type is None:
            chunk_type = "narrative"  # mirrors _to_hit defaulting
        if not isinstance(chunk_type, str):
            raise TypeError(f"replay row {row_id!r}: 'chunk_type' must be a string")
        doc_id = row.get("doc_id", row_id)
        if not isinstance(doc_id, str) or not doc_id:
            raise ValueError(f"replay row {row_id!r}: 'doc_id' must be a non-empty string")
        page = row.get("page", "1")
        if not isinstance(page, str) or not page:
            raise ValueError(f"replay row {row_id!r}: 'page' must be a non-empty string")
        heading = row.get("heading", f"Replay > {row_id}")
        if not isinstance(heading, str):
            raise TypeError(f"replay row {row_id!r}: 'heading' must be a string")
        page_start = row.get("page_start")
        if page_start is not None and (type(page_start) is not int or page_start < 0):
            raise ValueError(f"replay row {row_id!r}: 'page_start' must be a non-negative int")
        point = models.ScoredPoint(
            id=row_id,
            version=1,
            score=1.0,
            payload={
                "doc_id": doc_id,
                "title": f"Replay {doc_id}",
                "heading_path": heading,
                "page_label": page,
                "chunk_type": chunk_type,
                "message_ids": [],
                "text": "",
                # Legacy rows keep the printed-label bucket, like live points without page_start.
                **({"page_start": page_start} if page_start is not None else {}),
            },
        )
        if dense_rank is not None:
            dense_ranked.append((dense_rank, {"point": point}))
        if sparse_rank is not None:
            sparse_ranked.append((sparse_rank, {"point": point}))
    dense = [entry["point"] for _, entry in sorted(dense_ranked, key=lambda t: t[0])]
    sparse = [entry["point"] for _, entry in sorted(sparse_ranked, key=lambda t: t[0])]
    return dense, sparse, ce_by_id


def record_to_rows(
    record: dict[str, Any],
    leg: int = 0,
    max_rank: int | None = None,
    headings: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Convert one recorded leg to ``replay_pool`` rows; ranks are per-leg, so legs are never merged.

    ``max_rank`` trims to the replayed config's prefetch depth; ``headings`` (chunk id -> heading_path)
    replaces the placeholder heading. Unscored chunks get ``ce=None``."""
    if not isinstance(record, dict):
        raise TypeError("record must be a dict")
    legs = record.get("legs")
    if not isinstance(legs, list) or not legs:
        raise ValueError("record needs at least one leg")
    if isinstance(leg, bool) or not isinstance(leg, int) or not 0 <= leg < len(legs):
        raise ValueError(f"leg index {leg!r} out of range for {len(legs)} legs")
    chunks = record.get("chunks")
    if not isinstance(chunks, dict):
        raise TypeError("record 'chunks' must be a dict")
    ce = record.get("ce", {})
    if not isinstance(ce, dict):
        raise TypeError("record 'ce' must be a dict")
    leg_rec = legs[leg]
    dense_ids = leg_rec.get("dense", [])
    sparse_ids = leg_rec.get("sparse", [])
    if not isinstance(dense_ids, list) or not isinstance(sparse_ids, list):
        raise TypeError("leg 'dense'/'sparse' must be id lists")
    if max_rank is not None:
        if isinstance(max_rank, bool) or not isinstance(max_rank, int) or max_rank < 1:
            raise ValueError(f"max_rank must be a positive int, got {max_rank!r}")
        dense_ids = dense_ids[:max_rank]
        sparse_ids = sparse_ids[:max_rank]
    dense_rank = {cid: rank for rank, cid in enumerate(dense_ids)}
    sparse_rank = {cid: rank for rank, cid in enumerate(sparse_ids)}
    rows = []
    for cid in list(dense_ids) + [c for c in sparse_ids if c not in dense_rank]:
        if cid not in chunks:
            raise ValueError(f"chunk {cid!r}: missing from record 'chunks'")
        info = chunks[cid]
        score = ce.get(cid)
        row = {
            "id": cid,
            "doc_id": info.get("doc_id") or cid,
            "page": info.get("page") or "1",
            "chunk_type": info.get("chunk_type") or "narrative",
            "page_start": info.get("page_start"),
            "dense_rank": dense_rank.get(cid),
            "sparse_rank": sparse_rank.get(cid),
            "ce": score,
        }
        if headings is not None:
            if cid not in headings:
                raise ValueError(f"chunk {cid!r}: missing from the heading join")
            row["heading"] = headings[cid]
        rows.append(row)
    return rows


def capture_query(
    client,
    embedder,
    collection: str,
    query: str,
    settings,
    *,
    score_ce: bool = True,
    reranker=None,
    depth: int | None = None,
) -> dict:
    """Run async_search's own prefetch legs for one query and serialize the pool; replay owns ranking.

    Trap/identifier queries record CE-less pools; CE scores stop at ``CE_DEPTH_MAX`` per leg.
    """
    import asyncio

    from mainframe_rag.ports import AsyncReaderAdapter
    from mainframe_rag.retrieve.filters import parse_query, query_kind
    from mainframe_rag.retrieve.query import (
        _dense_search_params,
        _effective_query,
        _prefetch_leg_points,
        _prefetch_limit_for,
        _query_filters,
        _resolve_active_reranker,
        _split_paths_for,
        _to_hit,
        name_phrase_filter,
        sparse_query_text,
    )
    from mainframe_rag.retrieve.rerank import format_rerank_text

    identifiers = parse_query(query)
    kind = query_kind(identifiers)
    flt, fallback_flt = _query_filters(identifiers, None, None)
    active_reranker, rerank_active, bypass_reason = _resolve_active_reranker(
        settings, reranker, query, identifiers.has_identifiers
    )
    sub_queries, _split_mode = _split_paths_for(settings, query)
    eff_query = _effective_query(settings, query)
    eff_legs = (
        [_effective_query(settings, p) for p in sub_queries] if len(sub_queries) > 1 else [eff_query]
    )
    prefetch_limit = max(_prefetch_limit_for(settings, rerank_active), depth or 0)

    leg_vecs = []
    for eq in eff_legs:
        dense_vec = embedder.dense_query([eq])[0]
        sparse_idx, sparse_val = embedder.sparse_query([sparse_query_text(settings, eq)])[0]
        leg_vecs.append((dense_vec, sparse_idx, sparse_val))
    prefetched = asyncio.run(_prefetch_leg_points(
        AsyncReaderAdapter(client), collection, leg_vecs, flt, fallback_flt, prefetch_limit,
        _dense_search_params(settings), name_phrase_filter(settings, query),
    ))
    legs: list[dict[str, Any]] = [
        {"effective_text": eq, "filter_fallback": retried, "dense": dense, "sparse": sparse}
        for eq, (dense, sparse, retried) in zip(eff_legs, prefetched, strict=False)
    ]

    ce_by_id: dict[str, float] = {}
    ce_scored = False
    ce_depth = min(prefetch_limit, CE_DEPTH_MAX)
    if score_ce and rerank_active and active_reranker is not None:
        # Score the prefetched union down to ce_depth per leg (a superset of every replayable fusion subset), against the
        # acronym-expanded question as rerank does; fusing here would truncate under placeholder weights.
        seen: dict[str, Any] = {}
        for leg in legs:
            for point in list(leg["dense"])[:ce_depth] + list(leg["sparse"])[:ce_depth]:
                seen.setdefault(str(point.id), point)
        hits = [_to_hit(point, 0.0) for point in seen.values()]
        texts = [format_rerank_text(hit) for hit in hits]
        scores = active_reranker.score(eff_query, texts)
        if len(scores) != len(hits):
            raise RuntimeError(
                f"Reranker returned {len(scores)} scores for {len(hits)} captured hits"
            )
        ce_by_id = {hit.chunk_id: float(score) for hit, score in zip(hits, scores, strict=False)}
        ce_scored = True

    meta = {
        "collection": collection,
        "embed_mode": settings.embed_mode if settings is not None else "unknown",
        "ce_scored": ce_scored,
        "bypass_reason": bypass_reason if not rerank_active else None,
        "legs": len(legs),
        "split_mode": _split_mode,
        "depth": prefetch_limit,
        "ce_depth": ce_depth if ce_scored else None,
    }
    try:
        meta["dense_dim"] = settings.require_dense_dim() if settings is not None else None
    except RuntimeError:
        meta["dense_dim"] = None
    return legs_to_record(query, kind, legs, ce_by_id, meta)


def _read_queries(golden_path: str, max_queries: int | None) -> tuple[list[str], bool]:
    """Returns (queries, whether ANY row of the file, not only the first max_queries, is generated gold)."""
    queries: list[str] = []
    generated = False
    capped = False
    for line in read_golden_text(golden_path).splitlines():
        line = line.strip()
        if not line:
            continue
        if capped:
            # Past the cap only the marker is read, so an unparseable line is not an error here.
            try:
                row = json.loads(line)
            except ValueError:
                continue
            generated = generated or (isinstance(row, dict) and is_generated_source(row.get("source")))
            continue
        row = json.loads(line)
        generated = generated or is_generated_source(row.get("source"))
        queries.append(row["query"])
        capped = max_queries is not None and len(queries) >= max_queries
    return queries, generated


def _open_pool(path: str, private: bool) -> Any:
    """A set with generated rows gets a new mode-0600 file, never an overwrite or a symlink target."""
    if not private:
        return open(path, "w", encoding="utf-8")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    os.fchmod(fd, 0o600)
    return os.fdopen(fd, "w", encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Record live prefetch pools for offline replay.")
    parser.add_argument("--golden", default=None, help="Golden jsonl file (uses each entry's query).")
    parser.add_argument("--out", default=None, help="Output JSONL path (one record per line).")
    parser.add_argument(
        "--bundle-dir", default=None,
        help="select dev-golden and pools-YYYYMMDD.jsonl defaults in this directory; explicit paths win",
    )
    parser.add_argument("--max-queries", type=int, default=None)
    parser.add_argument("--no-ce", action="store_true", help="Skip cross-encoder scoring (RRF-only pools).")
    parser.add_argument(
        "--depth", type=int, default=None,
        help=f"record each leg this deep (never below production; max {MAX_CAPTURE_DEPTH})",
    )
    args = parser.parse_args(argv)
    if args.depth is not None and not 1 <= args.depth <= MAX_CAPTURE_DEPTH:
        parser.error(f"--depth must be between 1 and {MAX_CAPTURE_DEPTH}")
    if args.bundle_dir == "":
        parser.error("--bundle-dir must not be empty")
    if args.bundle_dir is None and (args.golden is None or args.out is None):
        parser.error("--golden and --out are required unless --bundle-dir is supplied")
    if args.golden is None:
        args.golden = str(DEV_GOLDEN_PATH)
    if args.out is None:
        args.out = str(Path(args.bundle_dir) / f"pools-{time.strftime('%Y%m%d')}.jsonl")

    import httpx2
    from qdrant_client import QdrantClient

    from mainframe_rag.config import load_settings
    from mainframe_rag.ingest.embed import build_embedder

    settings = load_settings()
    try:
        # Venue rule: the frozen holdout and the real-corpus collection are RC-only instruments.
        require_rc_for_golden([args.golden])
        require_rc_for_collection(settings.qdrant_collection)
        queries, generated = _read_queries(args.golden, args.max_queries)
    except DatasetError as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        return 2
    if generated:
        # Pools hold query text and generated questions derive from manual text, so the set's report
        # rule applies; checked before the bundle directory or any client exists.
        from mainframe_rag.eval.retrieval import refuse_generated_report_path

        refusal = refuse_generated_report_path(Path(args.out))
        if refusal is not None:
            print(refusal, file=sys.stderr)
            return 2
    if args.bundle_dir is not None:
        # A refusal must not replace a prior capture or start clients; only the selected bundle is
        # created, other OUT parents must already exist.
        Path(args.bundle_dir).mkdir(parents=True, exist_ok=True)
    client = QdrantClient(
        url=settings.qdrant_url,
        api_key=settings.qdrant_api_key,
        timeout=settings.qdrant_timeout_s,
    )
    embedder = build_embedder(settings)

    failures = 0
    started = time.perf_counter()
    with _open_pool(args.out, generated) as fh:
        for query in queries:
            try:
                record = capture_query(
                    client, embedder, settings.qdrant_collection, query, settings,
                    score_ce=not args.no_ce,
                    depth=args.depth,
                )
                fh.write(json.dumps(record) + "\n")
            except (httpx2.HTTPError, RuntimeError, OSError, ValueError) as exc:
                failures += 1
                fh.write(json.dumps({"query": query, "error": str(exc)[:200]}) + "\n")
    elapsed = round(time.perf_counter() - started, 2)
    print(json.dumps({"queries": len(queries), "failures": failures, "elapsed_s": elapsed}))
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
