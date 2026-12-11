"""Dense reuse across an extraction-rules change: report mode (docs/ingest.md#dense-reuse).

A forced rebuild over a live generation of other rules could take a chunk's dense vector from live
instead of the embedding endpoint when its point id and stored `dense_input_sha256` equal this
build's and the declared embedder is the same. This module answers whether a live generation is
eligible, runs the drift guard (does the endpoint reproduce a sample of live's stored vectors?),
and looks stored vectors up by id and digest. Report mode observes only: every chunk is still
embedded and written as with the key unset, and nothing here writes to any collection. Taking a
stored vector is not built.

Not a rule module (`rules_version._RULE_MODULES`): nothing here changes what a point stores."""

from __future__ import annotations

import json
import logging
import math
import random
import statistics
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING

from mainframe_rag.config import Settings
from mainframe_rag.ingest.completion import completion_collection_for
from mainframe_rag.ingest.embed_text import build_embed_text, dense_embed_input, dense_input_sha256
from mainframe_rag.ingest.representation import (
    STATE_COMMITTED,
    build_manifest,
    compare_manifests,
    read_manifest_record,
)
from mainframe_rag.logs import error_type
from mainframe_rag.ports import Embedder, QdrantReader, SparseVector

if TYPE_CHECKING:
    from mainframe_rag.ingest.chunk import Chunk
    from mainframe_rag.ingest.ibm_pdf import ParsedDoc

log = logging.getLogger("ingest")

# The drift guard: the 100 live points with the longest stored text and 100 drawn uniformly
# (seeded by the build), each admitted only when its payload rebuilds its stored digest.
GUARD_LONGEST = 100
GUARD_UNIFORM = 100
GUARD_MIN_ADMITTED = 150
GUARD_MIN_MEDIAN = 0.9995
GUARD_MIN_COSINE = 0.99
_LOOKUP_BATCH = 256
_DIGEST = "dense_input_sha256"


def cosine(a: list[float], b: list[float]) -> float:
    """Cosine of two dense vectors; 0.0 when either is zero or their lengths differ."""
    if len(a) != len(b):
        return 0.0
    norms = math.sumprod(a, a) * math.sumprod(b, b)
    return math.sumprod(a, b) / math.sqrt(norms) if norms > 0 else 0.0


def _dense_of(record) -> list[float] | None:
    vector = getattr(record, "vector", None)
    dense = vector.get("dense") if isinstance(vector, dict) else None
    return list(dense) if isinstance(dense, list) else None


def _dense_params(client: QdrantReader, collection: str) -> tuple[object, object]:
    vectors = client.get_collection(collection).config.params.vectors
    dense = vectors.get("dense") if isinstance(vectors, dict) else None
    return getattr(dense, "size", None), getattr(dense, "distance", None)


def ineligible_reason(
    client: QdrantReader, settings: Settings, *, live: str | None, staging: str, rules_v: str
) -> str | None:
    """Why the live generation cannot be a source of stored vectors for this build, or None.
    The declared embedder must equal live's committed manifest on every re-embed field but
    the extraction rules, which must differ (a repair on unchanged rules never looks up), and
    live's dense vectors must have this build's size and distance as the server reports them.
    The digest is checked by the guard's scan."""
    if live is None:
        return "no_live"
    stored = read_manifest_record(client, completion_collection_for(live))
    if stored is None or stored.state != STATE_COMMITTED:
        return "no_live"
    _, fields = compare_manifests(stored.manifest, build_manifest(settings, rules_v))
    if [f for f in fields if f != "extraction_rules"]:
        return "manifest_differs"
    if "extraction_rules" not in fields:
        return "rules_equal"
    if _dense_params(client, live) != _dense_params(client, staging):
        return "vector_config_differs"
    return None


@dataclass(frozen=True)
class Guard:
    """The drift guard's figures: points sampled, samples admitted, and the median and
    minimum cosine of each admitted sample's fresh vector with its stored one."""

    sampled: int
    admitted: int
    median: float | None
    minimum: float | None

    @property
    def result(self) -> str:
        if self.sampled == 0:
            return "no_digest"
        if self.admitted < GUARD_MIN_ADMITTED:
            return "guard_unusable"
        assert self.median is not None and self.minimum is not None
        if self.median >= GUARD_MIN_MEDIAN and self.minimum >= GUARD_MIN_COSINE:
            return "pass"
        return "guard_failed"

    def fields(self) -> dict[str, object]:
        return {"sampled": self.sampled, "admitted": self.admitted,
                "median": _rounded(self.median), "minimum": _rounded(self.minimum)}


def _rounded(value: float | None) -> float | None:
    return None if value is None else round(value, 6)


def _rebuilt_input(payload: Mapping[str, object]) -> str | None:
    """The dense string a stored point's payload rebuilds (embed_text's recipe), or None."""
    try:
        return build_embed_text(
            payload.get("product") or None, payload.get("version") or None,  # type: ignore[arg-type]
            str(payload["doc_id"]), str(payload.get("title") or ""),
            str(payload.get("heading_path") or ""), str(payload["text"]),
            context=payload.get("context") or None,  # type: ignore[arg-type]
        )
    except (KeyError, TypeError):
        return None


def run_guard(
    client: QdrantReader, embedder: Embedder, live: str, *, seed: str, page_size: int
) -> Guard:
    """Sample live once and compare: one payload scan for the text lengths of the points that
    carry a digest, then the sampled points read whole. A sample is admitted only when its
    payload rebuilds its stored digest, so a recipe change cannot fake one. Writes nothing."""
    lengths: list[tuple[int, str]] = []
    offset = None
    while True:
        page, offset = client.scroll(live, limit=page_size, with_payload=["text", _DIGEST], offset=offset)
        for record in page:
            payload = record.payload or {}
            if isinstance(payload.get(_DIGEST), str):
                lengths.append((len(str(payload.get("text") or "")), str(record.id)))
        if offset is None:
            break
    if not lengths:
        return Guard(0, 0, None, None)
    by_length = sorted(lengths, key=lambda item: (-item[0], item[1]))
    longest = [pid for _, pid in by_length[:GUARD_LONGEST]]
    rest = sorted(pid for _, pid in by_length[GUARD_LONGEST:])
    uniform = random.Random(seed).sample(rest, min(GUARD_UNIFORM, len(rest)))
    sampled = longest + uniform
    texts: list[str] = []
    stored: list[list[float]] = []
    for record in client.retrieve(live, sampled, with_payload=True, with_vectors=True):
        payload = record.payload or {}
        text, dense = _rebuilt_input(payload), _dense_of(record)
        if text is not None and dense is not None and dense_input_sha256(text) == payload.get(_DIGEST):
            texts.append(text)
            stored.append(dense)
    if not texts:
        return Guard(len(sampled), 0, None, None)
    scores = [cosine(fresh, old) for fresh, old in zip(embedder.dense(texts), stored, strict=True)]
    return Guard(len(sampled), len(texts), statistics.median(scores), min(scores))


def lookup(client: QdrantReader, live: str, wanted: Mapping[str, str]) -> dict[str, list[float]]:
    """Live's dense vector for each wanted point id whose stored digest equals the wanted one,
    paired by the id the server returns (never by position). Any other point is a miss."""
    found: dict[str, list[float]] = {}
    ids = list(wanted)
    for start in range(0, len(ids), _LOOKUP_BATCH):
        batch = ids[start : start + _LOOKUP_BATCH]
        for record in client.retrieve(live, batch, with_payload=[_DIGEST], with_vectors=True):
            pid = str(record.id)
            dense = _dense_of(record)
            if pid in wanted and dense is not None and (record.payload or {}).get(_DIGEST) == wanted[pid]:
                found[pid] = dense
    return found


class Report:
    """One build attempt's report: per document, what reuse would take, and the cosine of each
    hit's fresh vector with its stored one. Thread-safe (upsert streams share it); never raises
    into the build."""

    def __init__(self, live: str) -> None:
        self.live = live
        self._lock = threading.Lock()
        self._documents = 0
        self._chunks = 0
        self._hits = 0
        self._errors = 0
        self._scores: list[float] = []

    def observe(
        self,
        client: QdrantReader,
        parsed: ParsedDoc,
        chunks: list[Chunk],
        vectors: list[tuple[list[float], SparseVector]],
        contexts: dict[str, str] | None,
    ) -> None:
        """Look this document's chunks up in live and compare; called after its completion."""
        try:
            wanted = {
                str(c.chunk_id): dense_input_sha256(dense_embed_input(
                    c, parsed.product, parsed.version, parsed.title,
                    contexts.get(c.chunk_id) if contexts else None))
                for c in chunks
            }
            found = lookup(client, self.live, wanted)
            scores = [cosine(vec, found[str(c.chunk_id)])
                      for c, (vec, _sparse) in zip(chunks, vectors, strict=True) if str(c.chunk_id) in found]
        except Exception as exc:  # noqa: BLE001 - report mode observes; it never fails a document
            with self._lock:
                self._errors += 1
            log.warning(json.dumps({"action": "dense_reuse_doc", "doc_id": parsed.doc_id,
                                    "result": "error", "error_type": error_type(exc)}))
            return
        with self._lock:
            self._documents += 1
            self._chunks += len(chunks)
            self._hits += len(scores)
            self._scores.extend(scores)
        log.info(json.dumps({"action": "dense_reuse_doc", "doc_id": parsed.doc_id,
                             "chunks": len(chunks), "hits": len(scores)}))

    def log_done(self) -> None:
        """The attempt's totals: documents and chunks looked up, hits, the hit rate and the
        distribution of the hits' fresh-against-stored cosine."""
        with self._lock:
            scores = sorted(self._scores)
            done = {"action": "dense_reuse_done", "mode": "report", "documents": self._documents,
                    "chunks": self._chunks, "hits": self._hits,
                    "hit_rate": round(self._hits / self._chunks, 4) if self._chunks else None,
                    "cosine": _distribution(scores), "errors": self._errors}
        log.info(json.dumps(done))


def _distribution(scores: list[float]) -> dict[str, float | None] | None:
    if not scores:
        return None

    def at(q: float) -> float | None:
        return _rounded(scores[min(len(scores) - 1, int(q * len(scores)))])

    return {"min": _rounded(scores[0]), "p1": at(0.01), "p10": at(0.10),
            "median": _rounded(statistics.median(scores)), "max": _rounded(scores[-1])}


def start_report(
    client: QdrantReader,
    settings: Settings,
    embedder: Embedder,
    *,
    live: str | None,
    staging: str,
    rules_v: str,
) -> Report | None:
    """At the start of a forced build attempt with INGEST_DENSE_REUSE=report, before any
    document: the eligibility check and, for an eligible live, the guard; one
    `action: dense_reuse` line. Returns the attempt's report when lookups are to run: for an
    eligible live whose points carry the digest, whatever the guard found (report mode takes
    nothing, so the hit rate is measured either way). A failure here logs and returns None."""
    line: dict[str, object] = {"action": "dense_reuse", "mode": "report", "live": live}
    try:
        reason = ineligible_reason(client, settings, live=live, staging=staging, rules_v=rules_v)
        guard = None
        if reason is None:
            assert live is not None
            guard = run_guard(client, embedder, live, seed=staging, page_size=settings.ingest_scan_page_size)
            if guard.result != "pass":
                reason = guard.result
    except Exception as exc:  # noqa: BLE001 - report mode observes; it never fails a build
        log.warning(json.dumps({**line, "result": "fresh", "reason": "error", "error_type": error_type(exc)}))
        return None
    looks_up = guard is not None and guard.result != "no_digest"
    line |= {"result": "report" if looks_up else "fresh", "reason": reason,
             "guard": guard.fields() if guard is not None and guard.sampled else None}
    log.info(json.dumps(line))
    return Report(live) if looks_up and live is not None else None
