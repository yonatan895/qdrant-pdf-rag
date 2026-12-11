"""Embeddings behind the Embedder protocol, dispatched once by build_embedder().

VllmEmbedder (prod): dense via the internal vLLM endpoint, sparse via local FastEmbed bm25
with weights baked into the image. HashEmbedder: deterministic hashing, CI/dev only.
No Qdrant Cloud inference and no runtime weight downloads."""

from __future__ import annotations

import functools
import hashlib
import json
import logging
import math
import re
import time
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait

import httpx2

from mainframe_rag.config import HASH_EMBED_DIM, Settings, bearer_auth_headers, new_http_client
from mainframe_rag.ingest.bounds import require_embed_inputs_within
from mainframe_rag.ingest.chunk import Chunk

# The embedded strings' recipe is a rule module: an edit to it moves the rules version.
from mainframe_rag.ingest.embed_text import dense_embed_input, sparse_embed_input
from mainframe_rag.logs import error_type
from mainframe_rag.ports import Embedder, SparseVector

log = logging.getLogger("embed")
_TOKEN_RE = re.compile(r"[A-Za-z0-9]{2,}")
_DENSE_PERSON = b"dense"
_SPARSE_PERSON = b"spars"


def _token_counts(text: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    for tok in _TOKEN_RE.findall(text):
        low = tok.lower()
        counts[low] = counts.get(low, 0) + 1
    return counts


def _bucket(token: str, person: bytes, dim: int) -> int:
    digest = hashlib.blake2b(token.encode(), digest_size=8, person=person).digest()
    return int.from_bytes(digest, "big") % dim


def hash_dense_embed(texts: list[str], dim: int = HASH_EMBED_DIM) -> list[list[float]]:
    """Deterministic hashed bag-of-words dense vectors, L2 normalized."""
    out: list[list[float]] = []
    for text in texts:
        vec = [0.0] * dim
        for token, count in _token_counts(text).items():
            vec[_bucket(token, _DENSE_PERSON, dim)] += 1.0 + math.log(count)
        norm = math.sqrt(sum(v * v for v in vec))
        if norm > 0:
            vec = [v / norm for v in vec]
        out.append(vec)
    return out


def hash_sparse_embed(texts: list[str]) -> list[SparseVector]:
    """Deterministic hashed sparse count vectors (Qdrant applies IDF)."""
    out: list[SparseVector] = []
    for text in texts:
        buckets: dict[int, float] = {}
        for token, count in _token_counts(text).items():
            idx = _bucket(token, _SPARSE_PERSON, 1 << 31)
            buckets[idx] = buckets.get(idx, 0.0) + float(count)
        indices = sorted(buckets)
        out.append((indices, [buckets[i] for i in indices]))
    return out


class HashEmbedder:
    """CI/dev-only implementer: no network, no weights, no vLLM env needed."""

    def dense(self, texts: list[str]) -> list[list[float]]:
        return hash_dense_embed(texts)

    def dense_query(self, queries: list[str]) -> list[list[float]]:
        return self.dense(queries)

    def sparse(self, texts: list[str]) -> list[SparseVector]:
        return hash_sparse_embed(texts)

    def sparse_query(self, queries: list[str]) -> list[SparseVector]:
        # Same as sparse: a separate query encoding would move the hash baselines.
        return self.sparse(queries)


def embed_request_groups(texts: list[str], max_chars: int, max_inputs: int) -> list[list[str]]:
    """Split texts, in order, into requests of at most max_inputs texts and max_chars chars.
    A longer text goes alone, never truncated or skipped (embed_max_input_chars bounds it)."""
    groups: list[list[str]] = []
    current: list[str] = []
    size = 0
    for text in texts:
        if current and (len(current) >= max_inputs or size + len(text) > max_chars):
            groups.append(current)
            current, size = [], 0
        current.append(text)
        size += len(text)
    if current:
        groups.append(current)
    return groups


@functools.lru_cache(maxsize=1)
def _bm25_model(model_name: str, cache_dir: str | None):
    from fastembed import SparseTextEmbedding

    return SparseTextEmbedding(model_name=model_name, cache_dir=cache_dir)


class VllmEmbedder:
    """Prod implementer: dense from the internal vLLM endpoint, sparse from local BM25.
    Endpoint/model resolve lazily: agent startup validates them, ingest workers on first use."""

    def __init__(self, settings: Settings, client: httpx2.Client | None = None) -> None:
        self._settings = settings
        self._base_url: str | None = None
        self._model: str | None = None
        self._bm25_model_name = settings.bm25_model
        self._bm25_cache_dir = settings.bm25_cache_dir
        self._client = client

    def _resolve(self) -> tuple[str, str]:
        if self._base_url is None or self._model is None:
            self._base_url, self._model = self._settings.require_embed()
        return self._base_url, self._model

    def _http(self) -> httpx2.Client:
        # Bounded connect retries; no request-level retries on POST /embeddings.
        if self._client is None:
            self._client = new_http_client(
                self._settings.embed_timeout_s, self._settings.http_connect_retries
            )
        return self._client

    def dense(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        # The one remote-embed boundary: refuse oversize input before the POST, never truncate.
        require_embed_inputs_within(texts, self._settings.embed_max_input_chars)
        base_url, model = self._resolve()
        groups = embed_request_groups(
            texts,
            self._settings.embed_request_max_chars,
            self._settings.embed_request_max_inputs,
        )
        # Counts and timings only, never text; "slow" is over half the client timeout.
        slow_s = self._settings.embed_timeout_s / 2
        streams = min(self._settings.embed_request_streams, len(groups))
        url = f"{base_url.rstrip('/')}/embeddings"
        started = time.monotonic()
        if streams == 1:
            results = [self._post_group(url, model, group, slow_s) for group in groups]
        else:
            results = self._post_groups_in_parallel(url, model, groups, slow_s, streams)
        vectors = [vector for group_vectors, _elapsed in results for vector in group_vectors]
        if len(groups) > 1:
            summary = {
                "action": "embed_requests", "requests": len(groups), "inputs": len(texts),
                "chars": sum(map(len, texts)),
                "max_request_ms": round(max(elapsed for _vectors, elapsed in results) * 1000),
                "elapsed_ms": round((time.monotonic() - started) * 1000),
            }
            if streams > 1:
                summary["streams"] = streams
            log.info(json.dumps(summary))
        return vectors

    def _post_group(
        self, url: str, model: str, group: list[str], slow_s: float
    ) -> tuple[list[list[float]], float]:
        """One POST: its vectors in input order and its own elapsed seconds. A failure logs
        the request's shape and re-raises; nothing retries a POST."""
        shape = {"inputs": len(group), "chars": sum(map(len, group))}
        sent = time.monotonic()
        try:
            resp = self._http().post(
                url,
                json={"model": model, "input": group},
                headers=bearer_auth_headers(self._settings.embed_api_key),
            )
            resp.raise_for_status()
        except Exception as exc:
            response = getattr(exc, "response", None)
            log.warning(json.dumps({
                "action": "embed_request", "result": "error", "error_type": error_type(exc),
                "status": getattr(response, "status_code", None), **shape,
                "elapsed_ms": round((time.monotonic() - sent) * 1000),
            }))
            raise
        elapsed = time.monotonic() - sent
        if elapsed > slow_s:
            log.warning(json.dumps({
                "action": "embed_request", "result": "slow", **shape,
                "elapsed_ms": round(elapsed * 1000),
            }))
        data = resp.json()["data"]
        ordered = sorted(data, key=lambda d: d["index"])
        return [d["embedding"] for d in ordered], elapsed

    def _post_groups_in_parallel(
        self, url: str, model: str, groups: list[list[str]], slow_s: float, streams: int
    ) -> list[tuple[list[list[float]], float]]:
        """Every group's result, indexed as the groups, with at most `streams` POSTs in
        flight. A group starts only while no failure is known; after one, the groups in
        flight end and the first failed group in input order raises its own error."""
        self._http()  # One shared client, created before any thread can race to create it.
        results: dict[int, tuple[list[list[float]], float]] = {}
        failures: dict[int, BaseException] = {}
        next_group = 0
        with ThreadPoolExecutor(max_workers=streams, thread_name_prefix="embed") as pool:
            in_flight: dict[Future[tuple[list[list[float]], float]], int] = {}
            while True:
                while not failures and next_group < len(groups) and len(in_flight) < streams:
                    future = pool.submit(self._post_group, url, model, groups[next_group], slow_s)
                    in_flight[future] = next_group
                    next_group += 1
                if not in_flight:
                    break
                done, _pending = wait(in_flight, return_when=FIRST_COMPLETED)
                for future in done:
                    index = in_flight.pop(future)
                    failure = future.exception()  # raised below, once the others end
                    if failure is None:
                        results[index] = future.result()
                    else:
                        failures[index] = failure
        if failures:
            raise failures[min(failures)]
        return [results[index] for index in range(len(groups))]

    def dense_query(self, queries: list[str]) -> list[list[float]]:
        if not queries:
            return []
        prefix = self._settings.dense_query_prefix
        prefixed = [f"{prefix}{q}" for q in queries] if prefix else queries
        return self.dense(prefixed)

    def sparse(self, texts: list[str]) -> list[SparseVector]:
        if not texts:
            return []
        model = _bm25_model(self._bm25_model_name, self._bm25_cache_dir)
        return [(doc.indices.tolist(), doc.values.tolist()) for doc in model.embed(texts)]

    def sparse_query(self, queries: list[str]) -> list[SparseVector]:
        """BM25 query encoding: each distinct query term at
        weight 1, and Qdrant applies IDF. `sparse` is the document encoder
        (term-frequency saturation, length normalization) and must never
        encode a query."""
        if not queries:
            return []
        model = _bm25_model(self._bm25_model_name, self._bm25_cache_dir)
        return [
            (q.indices.tolist(), [float(v) for v in q.values.tolist()])
            for q in model.query_embed(queries)
        ]


def build_embedder(settings: Settings, client: httpx2.Client | None = None) -> Embedder:
    """The single dispatch point for embed_mode. Never branch on embed_mode
    anywhere else. Construction is cheap and side-effect free; env fail-fast
    happens on first use."""
    if settings.embed_mode == "hash":
        return HashEmbedder()
    return VllmEmbedder(settings, client)


def embed_batch(
    chunks: list[Chunk],
    product: str | None,
    version: str | None,
    title: str,
    embedder: Embedder,
    contexts: dict[str, str] | None = None,
) -> list[tuple[list[float], SparseVector]]:
    """Dense + sparse vectors for a batch of chunks, aligned by index. Which leg takes the
    contextual prefix (dense only) is `embed_text`'s rule, as is the dense string whose
    digest each point stores."""
    dense_texts = [
        dense_embed_input(
            c, product, version, title, contexts.get(c.chunk_id) if contexts else None
        )
        for c in chunks
    ]
    dense = embedder.dense(dense_texts)
    sparse_texts = [sparse_embed_input(c, product, version, title) for c in chunks]
    sparse = embedder.sparse(sparse_texts)
    return list(zip(dense, sparse, strict=True))
