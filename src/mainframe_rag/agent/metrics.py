"""OpenTelemetry metrics setup and the RED/domain instruments (`rag.` prefix).

Off by default (`/metrics` 404s); pull model via a process-global Prometheus
reader. Single uvicorn worker only: the OTel exporter has no multiprocess
support. Recording is fail-open; labels come only from bounded enums.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from opentelemetry import metrics
from opentelemetry.exporter.prometheus import PrometheusMetricReader
from opentelemetry.metrics import Counter, Histogram, Meter, UpDownCounter
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.view import ExplicitBucketHistogramAggregation, View
from prometheus_client import GCCollector, PlatformCollector, ProcessCollector

from mainframe_rag.agent.answer import VERIFICATION_STATES
from mainframe_rag.feedback.store import ENDPOINTS, RATINGS, REASONS
from mainframe_rag.logs import error_type

log = logging.getLogger("otel.metrics")

# Bucket shapes, not limits: duration up to the 300 s answer tail, hits to the 40-hit cap.
DURATION_BOUNDARIES_S: tuple[float, ...] = (
    0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0, 120.0, 300.0,
)
TTFT_BOUNDARIES_MS: tuple[float, ...] = (
    10.0, 50.0, 100.0, 250.0, 500.0, 1000.0, 2500.0, 5000.0, 10000.0, 30000.0, 60000.0,
)
HITS_BOUNDARIES: tuple[float, ...] = (0.0, 1.0, 2.0, 3.0, 5.0, 8.0, 13.0, 21.0, 40.0)

# The only endpoints RED instruments observe; scrapes, probes and /ui pages stay out.
_METRIC_ENDPOINTS: dict[str, tuple[str, ...]] = {
    "search": ("/v1/search",),
    "evidence": (),  # prefix route /v1/evidence/{reference}, see endpoint_for_path
    "sources": ("/v1/sources",),
    "answer": ("/v1/answer",),
    "chat": ("/v1/chat", "/v1/chat/completions"),
    "console": ("/ui/chat", "/ui/chat/stream"),
}

# Labels never carry the reference segment.
_EVIDENCE_PREFIX = "/v1/evidence/"

_provider: MeterProvider | None = None
_platform_collectors_registered = False


@dataclass(frozen=True)
class Instruments:
    """The RED/domain instrument set, built once per provider."""

    requests: Counter
    duration: Histogram
    hits: Histogram
    ttft: Histogram
    admission_inflight: UpDownCounter
    admission_wait: Histogram
    admission_rejected: Counter
    feedback_ratings: Counter
    feedback_records: Counter


_instruments: Instruments | None = None


def _views() -> list[View]:
    return [
        View(
            instrument_name="rag.request.duration",
            aggregation=ExplicitBucketHistogramAggregation(DURATION_BOUNDARIES_S),
        ),
        View(
            instrument_name="rag.llm.ttft",
            aggregation=ExplicitBucketHistogramAggregation(TTFT_BOUNDARIES_MS),
        ),
        View(
            instrument_name="rag.retrieval.hits",
            aggregation=ExplicitBucketHistogramAggregation(HITS_BOUNDARIES),
        ),
    ]


def create_instruments(meter: Meter | None = None) -> Instruments:
    """Build the instrument set on `meter` (default: the global one)."""
    meter = meter if meter is not None else metrics.get_meter("mainframe-rag")
    return Instruments(
        requests=meter.create_counter(
            "rag.requests.total",
            description="Agent requests by endpoint, query class, and outcome",
            unit="1",
        ),
        duration=meter.create_histogram(
            "rag.request.duration",
            description="Agent request latency in seconds",
            unit="s",
        ),
        hits=meter.create_histogram(
            "rag.retrieval.hits",
            description="Retrieved hits per request",
            unit="1",
        ),
        ttft=meter.create_histogram(
            "rag.llm.ttft",
            description="Reasoning-model time to first token in milliseconds",
            unit="ms",
        ),
        admission_inflight=meter.create_up_down_counter(
            "rag.admission.inflight",
            description="Requests holding an admission slot",
            unit="1",
        ),
        admission_wait=meter.create_histogram(
            "rag.admission.wait",
            description="Admission queue wait in seconds (queued requests only)",
            unit="s",
        ),
        admission_rejected=meter.create_counter(
            "rag.admission.rejected",
            description="Requests refused by admission, by endpoint and reason",
            unit="1",
        ),
        feedback_ratings=meter.create_counter(
            "rag.feedback.ratings",
            description=("Accepted console rating submissions (re-ratings included; the store keeps the "
                         "latest per answer) by rating, reason, endpoint and answer state (issue #780)"),
            unit="1",
        ),
        feedback_records=meter.create_counter(
            "rag.feedback.records",
            description="Answer records sent to the feedback store, by outcome (issue #780)",
            unit="1",
        ),
    )


def endpoint_for_path(path: str) -> str | None:
    """A request path's RED endpoint label, or None for a non-product path."""
    clean = path.rstrip("/") or "/"
    if clean.startswith(_EVIDENCE_PREFIX):
        return "evidence"
    for endpoint, routes in _METRIC_ENDPOINTS.items():
        if clean in routes:
            return endpoint
    return None


def record_request(
    endpoint: str,
    outcome: str,
    *,
    query_class: str = "unknown",
    elapsed_s: float = 0.0,
    hits: int | None = None,
    ttft_ms: int | None = None,
    llm_model: str | None = None,
    verification_state: str | None = None,
) -> None:
    """Record one finished request; fail-open, a no-op unless enabled.

    None hits/ttft are unmeasured, never zero; an unknown verification_state goes unlabeled."""
    instruments = _instruments
    if instruments is None or endpoint not in _METRIC_ENDPOINTS:
        return
    try:
        base = {"endpoint": endpoint, "query_class": query_class, "outcome": outcome}
        if isinstance(verification_state, str) and verification_state in VERIFICATION_STATES:
            base["verification_state"] = verification_state
        instruments.requests.add(1, base)
        instruments.duration.record(max(elapsed_s, 0.0), base)
        if hits is not None:
            instruments.hits.record(
                max(hits, 0), {"endpoint": endpoint, "query_class": query_class}
            )
        if ttft_ms is not None and llm_model is not None:
            instruments.ttft.record(max(ttft_ms, 0), {"model": llm_model})
    except Exception as exc:  # noqa: BLE001
        log.debug("otel record_request dropped: %s", error_type(exc))


def record_admission(endpoint: str, *, wait_s: float | None = None, delta: int = 0) -> None:
    """Admission slots: `delta` +1 admit / -1 release; `wait_s` only when queued."""
    instruments = _instruments
    if instruments is None or endpoint not in _METRIC_ENDPOINTS:
        return
    try:
        if delta:
            instruments.admission_inflight.add(delta, {"endpoint": endpoint})
        if wait_s is not None:
            instruments.admission_wait.record(max(wait_s, 0.0), {"endpoint": endpoint})
    except Exception as exc:  # noqa: BLE001
        log.debug("otel record_admission dropped: %s", error_type(exc))


def record_admission_rejected(endpoint: str, reason: str) -> None:
    """One refused request; `reason` is a fixed admission label."""
    instruments = _instruments
    if instruments is None or endpoint not in _METRIC_ENDPOINTS:
        return
    try:
        instruments.admission_rejected.add(1, {"endpoint": endpoint, "reason": reason})
    except Exception as exc:  # noqa: BLE001
        log.debug("otel record_admission_rejected dropped: %s", error_type(exc))


# Feedback labels come from the store's bounded vocabularies, never text or ids.
FEEDBACK_RECORD_OUTCOMES = ("recorded", "duplicate", "dropped", "failed")


def record_feedback_rating(
    rating: str, reasons: list[str], *, endpoint: str, verification_state: str | None
) -> None:
    """One rating submission, one count per known reason (`none` if none); re-ratings count
    again (the store is the authority on rated answers). Other unknown labels fall to `unknown`."""
    instruments = _instruments
    if instruments is None:
        return
    try:
        base = {
            "rating": rating if rating in RATINGS else "unknown",
            "endpoint": endpoint if endpoint in ENDPOINTS else "unknown",
            "verification_state": (verification_state if isinstance(verification_state, str)
                                   and verification_state in VERIFICATION_STATES else "unknown"),
        }
        for reason in [r for r in reasons if r in REASONS] or ["none"]:
            instruments.feedback_ratings.add(1, {**base, "reason": reason})
    except Exception as exc:  # noqa: BLE001
        log.debug("otel record_feedback_rating dropped: %s", error_type(exc))


def record_feedback_record(outcome: str) -> None:
    """One answer-record delivery outcome (feedback pipeline health)."""
    instruments = _instruments
    if instruments is None or outcome not in FEEDBACK_RECORD_OUTCOMES:
        return
    try:
        instruments.feedback_records.add(1, {"outcome": outcome})
    except Exception as exc:  # noqa: BLE001
        log.debug("otel record_feedback_record dropped: %s", error_type(exc))


def setup_metrics(enabled: bool) -> MeterProvider | None:
    """Build the process-global meter provider, or None when disabled.

    Idempotent: re-registering the reader's collector would raise."""
    global _provider, _platform_collectors_registered, _instruments
    if not enabled:
        return None
    if _provider is not None:
        return _provider
    provider = MeterProvider(metric_readers=[PrometheusMetricReader()], views=_views())
    try:
        metrics.set_meter_provider(provider)
    except Exception as exc:  # noqa: BLE001
        log.warning("otel global meter provider already set: %s", error_type(exc))
    if not _platform_collectors_registered:
        # prometheus_client may auto-register these on import; re-registering raises.
        for collector in (GCCollector, PlatformCollector, ProcessCollector):
            try:
                collector()
            except ValueError:
                log.debug("otel platform collector already registered: %s", collector.__name__)
        _platform_collectors_registered = True
    _provider = provider
    _instruments = create_instruments(provider.get_meter("mainframe-rag"))
    log.info("otel metrics enabled: prometheus exposition on /metrics")
    return provider
