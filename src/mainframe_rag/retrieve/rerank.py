"""Cross-encoder reranking of RRF-fused candidates.

HttpReranker calls vLLM/TEI (/v1/score or /v1/rerank); HashReranker is the
deterministic in-process scorer for CI/dev and hash mode.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Any

import httpx2

from mainframe_rag.config import bearer_auth_headers, new_http_client
from mainframe_rag.logs import error_type

if TYPE_CHECKING:
    from mainframe_rag.config import Settings
    from mainframe_rag.retrieve.query import SearchHit

from mainframe_rag.ports import Reranker

_TOKEN_RE = re.compile(r"[A-Za-z0-9]{2,}")

# Server window is 2048 tokens; at the corpus worst case (1.18 chars/token) a few 3000-char
# passages overflow it and no 2000-char one does, so a batch every leg 4xx-rejects retries at 2000.
RERANK_PASSAGE_MAX_CHARS = 3000

RERANK_RETRY_PASSAGE_MAX_CHARS = 2000


def _rerank_body_label(chunk_type: str) -> str | None:
    if chunk_type == "syntax":
        return "Syntax:"
    if chunk_type == "table":
        return "Table:"
    return None


def format_rerank_text(hit: SearchHit) -> str:
    """Format candidate metadata and body into a cross-encoder passage.

    Capped at RERANK_PASSAGE_MAX_CHARS: the header lines stay whole, the body tail is cut.
    """
    meta = " ".join(p for p in (hit.product, hit.version, hit.doc_id) if p)
    tags = " ".join(t for t in (f"[{hit.chunk_type}]", *hit.message_ids) if t)
    header = " ".join(p for p in (meta, tags) if p)
    label = _rerank_body_label(hit.chunk_type)
    head = "\n".join(p for p in (header, hit.title, hit.heading, label) if p)
    if not hit.text:
        return head[:RERANK_PASSAGE_MAX_CHARS]
    budget = RERANK_PASSAGE_MAX_CHARS - (len(head) + 1 if head else 0)
    if budget < 0:
        return head[:RERANK_PASSAGE_MAX_CHARS]
    return head + "\n" + hit.text[:budget] if head else hit.text[:budget]


class HashReranker:
    """Deterministic in-process scorer for CI and hash mode (query token overlap)."""

    def score(self, query: str, texts: list[str]) -> list[float]:
        if not texts:
            return []
        query_tokens = [t.lower() for t in _TOKEN_RE.findall(query)]
        if not query_tokens:
            return [0.0] * len(texts)
        q_set = set(query_tokens)
        scores: list[float] = []
        for text in texts:
            t_tokens = [t.lower() for t in _TOKEN_RE.findall(text)]
            if not t_tokens:
                scores.append(0.0)
                continue
            matches = sum(1 for tok in t_tokens if tok in q_set)
            overlap = matches / (len(query_tokens) + math.log1p(len(t_tokens)))
            scores.append(round(overlap, 4))
        return scores


def _is_client_error(exc: BaseException) -> bool:
    """True for an HTTP 4xx status failure (not 5xx, transport or shape)."""
    return isinstance(exc, httpx2.HTTPStatusError) and 400 <= exc.response.status_code < 500


class HttpReranker:
    """Production reranker: sends candidate pairs to vLLM or TEI scoring endpoint."""

    def __init__(
        self,
        settings: Settings,
        client: httpx2.Client | None = None,
    ) -> None:
        self._settings = settings
        self._base_url = settings.rerank_base_url or settings.embed_base_url
        self._model = settings.rerank_model
        self._batch_size = settings.rerank_batch_size
        self._timeout = settings.rerank_timeout_s
        self._client = client

    def _http(self) -> httpx2.Client:
        if self._client is None:
            self._client = new_http_client(self._timeout, self._settings.http_connect_retries)
        return self._client

    def score(self, query: str, texts: list[str]) -> list[float]:
        if not texts:
            return []
        if not self._base_url:
            raise RuntimeError("RERANK_BASE_URL (or EMBED_BASE_URL) must be set for HttpReranker")

        base = self._base_url.rstrip("/")
        headers = bearer_auth_headers(self._settings.rerank_api_key)
        scores: list[float] = []
        client = self._http()
        if self._settings.rerank_endpoint_order == "rerank_first":
            legs: tuple[
                Callable[[httpx2.Client, str, dict[str, str], str, list[str]], list[float] | None],
                Callable[[httpx2.Client, str, dict[str, str], str, list[str]], list[float] | None],
            ] = (self._rerank_batch, self._score_batch)
        else:
            legs = (self._score_batch, self._rerank_batch)

        for i in range(0, len(texts), self._batch_size):
            batch_texts = texts[i : i + self._batch_size]
            outcomes: list[bool] = []
            try:
                batch_scores = self._run_legs(
                    legs, client, base, headers, query, batch_texts, outcomes
                )
            except (
                httpx2.HTTPStatusError,
                httpx2.RequestError,
                ValueError,
                KeyError,
                RuntimeError,
            ):
                # Retry once with cut passages only when every leg was rejected with 4xx.
                if len(outcomes) != len(legs) or not all(outcomes):
                    raise
                cut = [t[:RERANK_RETRY_PASSAGE_MAX_CHARS] for t in batch_texts]
                batch_scores = self._run_legs(legs, client, base, headers, query, cut, [])
            scores.extend(batch_scores)

        return scores

    def _run_legs(
        self,
        legs: Sequence[Callable[..., list[float] | None]],
        client: httpx2.Client,
        base: str,
        headers: dict[str, str],
        query: str,
        batch_texts: list[str],
        outcomes: list[bool],
    ) -> list[float]:
        """Score one batch through the ordered legs, failing closed when the last fails.

        `outcomes` gets one entry per failed leg: True for an HTTP 4xx rejection."""
        batch_scores: list[float] | None = None
        for index, leg in enumerate(legs):
            last = index == len(legs) - 1
            rejected: list[BaseException] = []
            try:
                if leg == self._score_batch:
                    batch_scores = self._score_batch(
                        client, base, headers, query, batch_texts, rejected
                    )
                else:
                    batch_scores = leg(client, base, headers, query, batch_texts)
            except (
                httpx2.HTTPStatusError,
                httpx2.RequestError,
                ValueError,
                KeyError,
                RuntimeError,
            ) as exc:
                outcomes.append(_is_client_error(exc))
                if last:
                    raise
                batch_scores = None
            else:
                if batch_scores is None:
                    outcomes.append(bool(rejected) and _is_client_error(rejected[-1]))
            if batch_scores is not None:
                break
        if batch_scores is None:
            # The score leg returns None instead of raising: fail closed, not empty.
            raise RuntimeError(
                f"Reranker endpoints under {base} returned no usable scores "
                f"for a batch of {len(batch_texts)} texts"
            )
        return batch_scores

    def _score_batch(
        self,
        client: httpx2.Client,
        base: str,
        headers: dict[str, str],
        query: str,
        batch_texts: list[str],
        rejected: list[BaseException] | None = None,
    ) -> list[float] | None:
        """vLLM `/v1/score` leg; None when unusable, never raises for server behavior.

        An HTTP status failure is appended to `rejected` when given."""
        url = f"{base}/score" if base.endswith("/v1") else f"{base}/v1/score"
        payload = {
            "model": self._model,
            "text_1": query,
            "text_2": batch_texts,
        }
        batch_scores: list[float] | None = None
        try:
            resp = client.post(url, json=payload, timeout=self._timeout, headers=headers)
            resp.raise_for_status()
            data = resp.json()
            if isinstance(data, dict) and "data" in data and isinstance(data["data"], list):
                items = data["data"]
                if all(isinstance(d, dict) for d in items):
                    batch_scores = _scores_by_index(
                        [(d.get("index"), d["score"]) for d in items], len(batch_texts)
                    )
        except httpx2.HTTPStatusError as exc:
            if rejected is not None:
                rejected.append(exc)
            batch_scores = None
        except (httpx2.RequestError, ValueError, KeyError, TypeError, AttributeError):
            batch_scores = None
        return batch_scores

    def _rerank_batch(
        self,
        client: httpx2.Client,
        base: str,
        headers: dict[str, str],
        query: str,
        batch_texts: list[str],
    ) -> list[float]:
        """Cohere/TEI `/v1/rerank` leg; raises on anything unusable."""
        rerank_url = f"{base}/rerank" if base.endswith("/v1") else f"{base}/v1/rerank"
        rerank_payload = {
            "model": self._model,
            "query": query,
            "documents": batch_texts,
        }
        resp = client.post(rerank_url, json=rerank_payload, timeout=self._timeout, headers=headers)
        resp.raise_for_status()
        r_data = resp.json()
        results = r_data.get("results") if isinstance(r_data, dict) else None
        if not isinstance(results, list) or len(results) != len(batch_texts):
            raise RuntimeError(
                f"Reranker endpoint {rerank_url} returned invalid or mismatched results: {r_data}"
            )
        try:
            if not all(isinstance(r, dict) for r in results):
                raise KeyError("results")
            batch_scores = _scores_by_index(
                [
                    (r.get("index"), r["relevance_score"] if "relevance_score" in r else r["score"])
                    for r in results
                ],
                len(batch_texts),
            )
        except (AttributeError, KeyError):
            batch_scores = None
        if batch_scores is None:
            raise RuntimeError(
                f"Reranker endpoint {rerank_url} returned indexes that are not a "
                f"permutation of the batch or non-finite scores"
            )
        return batch_scores


def _scores_by_index(pairs: list[tuple[Any, Any]], n: int) -> list[float] | None:
    """Scores in batch order; None unless indexes are 0..n-1 once each with finite scores."""
    if len(pairs) != n:
        return None
    out: list[float | None] = [None] * n
    for idx, raw in pairs:
        if type(idx) is not int or not 0 <= idx < n or out[idx] is not None:
            return None
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            return None
        score = float(raw)
        if not math.isfinite(score):
            return None
        out[idx] = score
    return [s for s in out if s is not None]


def probe_reranker(reranker: Reranker) -> str | None:
    """Best-effort 1x1 score ping for startup: None when healthy, else a short error.

    Warn-only: rerank is opt-in, so a dead endpoint must never block startup.
    """
    try:
        scores = reranker.score("probe", ["probe"])
    except Exception as exc:  # noqa: BLE001
        return error_type(exc)
    if len(scores) != 1:
        return f"expected 1 score, got {len(scores)}"
    return None


def build_reranker(settings: Settings, client: httpx2.Client | None = None) -> Reranker | None:
    """The single dispatch point for reranking. Never branch on reranker flags elsewhere.

    An explicit RERANK_BASE_URL opts into HttpReranker even in hash mode.
    """
    if not settings.rerank_enabled:
        return None
    if settings.embed_mode == "hash" and not settings.rerank_base_url:
        return HashReranker()
    if settings.rerank_base_url or settings.embed_base_url:
        return HttpReranker(settings, client)
    if settings.allow_hash_mode:
        return HashReranker()
    raise RuntimeError(
        "RERANK_ENABLED is true but neither RERANK_BASE_URL nor EMBED_BASE_URL is configured. "
        "Set RERANK_BASE_URL (or EMBED_BASE_URL), or ALLOW_HASH_MODE=true for CI/dev."
    )


def _minmax(values: Sequence[float]) -> list[float]:
    """Min-max normalize; a constant list maps to 0.5 so the other leg decides."""
    lo = min(values)
    hi = max(values)
    if hi == lo:
        return [0.5] * len(values)
    span = hi - lo
    if not math.isfinite(span):
        # Extremes like +/-1.7e308 overflow `hi - lo` to inf; halving keeps keys finite.
        lo, hi = lo / 2.0, hi / 2.0
        span = hi - lo
        return [(v / 2.0 - lo) / span for v in values]
    return [(v - lo) / span for v in values]


def rerank_candidates(
    query: str,
    candidates: Sequence[SearchHit],
    reranker: Reranker,
    top_k: int | None = None,
    alpha: float = 1.0,
) -> list[SearchHit]:
    """Sort candidates by ``alpha`` * normalized cross-encoder + (1 - alpha) * normalized RRF.

    ``alpha`` clamps to [0, 1]; 0.0 keeps RRF order exactly. Truncates to ``top_k`` if given.
    """
    if not candidates:
        return []
    alpha = min(1.0, max(0.0, alpha))
    texts = [format_rerank_text(c) for c in candidates]
    scores = reranker.score(query, texts)
    if len(scores) != len(candidates):
        raise RuntimeError(
            f"Reranker returned {len(scores)} scores for {len(candidates)} candidates"
        )
    ce_norm = _minmax(scores)
    rrf_norm = _minmax([c.score for c in candidates])
    ranked: list[tuple[float, float, float, str, SearchHit]] = []
    for cand, ce, cn, rn in zip(candidates, scores, ce_norm, rrf_norm, strict=True):
        blend = alpha * cn + (1.0 - alpha) * rn
        ranked.append((blend, ce, cand.score, cand.chunk_id, cand.model_copy(update={"rerank_score": ce})))
    # At alpha=0.0 a CE/chunk_id tie-break would reorder RRF ties; stable sort keeps input order.
    if alpha == 0.0:
        ranked.sort(key=lambda t: (t[0], t[2]), reverse=True)
    else:
        ranked.sort(key=lambda t: (t[0], t[1], t[2], t[3]), reverse=True)
    out = [t[4] for t in ranked]
    if top_k is not None:
        return out[:top_k]
    return out
