"""OpenTelemetry tracing: off unless OTEL_EXPORTER_OTLP_ENDPOINT is set; a bounded batch
queue so a dead collector cannot grow the heap; OTLP/HTTP only (no grpcio in the air-gap
wheelhouse). Span attributes follow logs.py: ids, labels, counts, timings; never query,
prompt, evidence, response, header, credential, path or manual text.
"""

from __future__ import annotations

import logging
import os
import sys
from typing import Final

from opentelemetry import propagate, trace
from opentelemetry.context import Context
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.sdk.trace.sampling import ParentBased, TraceIdRatioBased

log = logging.getLogger("otel")

DEFAULT_SERVICE_NAME: Final = "mainframe-rag-agent"
DEFAULT_OTLP_TRACES_PATH: Final = "/v1/traces"
# Inbound tracestate longer than this is dropped before extraction
# (GHSA-xcq7-p3pf-p88h: the SDK's parser is O(N^2) on whitespace runs).
MAX_TRACESTATE_CHARS: Final = 512


def start_as_current_span(tracer, name: str, **kwargs):
    """Open a child span that never auto-exports exception bodies: the SDK would record
    message and stack text, while failure telemetry here is type-only (logs.error_type)."""
    kwargs.setdefault("record_exception", False)
    kwargs.setdefault("set_status_on_exception", False)
    return tracer.start_as_current_span(name, **kwargs)


def start_span(tracer, name: str, **kwargs):
    """Detached-span variant of start_as_current_span, same no-auto-export rule."""
    kwargs.setdefault("record_exception", False)
    kwargs.setdefault("set_status_on_exception", False)
    return tracer.start_span(name, **kwargs)


def use_span(span: trace.Span, *, end_on_exit: bool = False):
    """Attach a span without automatic exception events or status text (attachment has
    its own SDK exception policy, independent of creation)."""
    return trace.use_span(
        span,
        end_on_exit=end_on_exit,
        record_exception=False,
        set_status_on_exception=False,
    )


_provider: TracerProvider | None = None

# (module, attr, tracer scope) of module-global tracers rebound on each setup: the API
# refuses to replace the global provider, so after a re-setup they would emit into the
# shut-down provider and silently drop spans.
_tracer_bindings: list[tuple[str, str, str]] = []


def bind_module_tracer(module_name: str, attr: str, tracer_name: str) -> None:
    """Register a module-global tracer for lifespan re-binding; idempotent."""
    entry = (module_name, attr, tracer_name)
    if entry not in _tracer_bindings:
        _tracer_bindings.append(entry)


def _rebind_module_tracers(provider: TracerProvider) -> None:
    # Test doubles must never permanently rebind live module globals.
    if not isinstance(provider, TracerProvider):
        return
    for module_name, attr, tracer_name in _tracer_bindings:
        module = sys.modules.get(module_name)
        if module is None:
            continue
        try:
            setattr(module, attr, provider.get_tracer(tracer_name))
        except Exception:  # noqa: BLE001
            log.debug("otel tracer rebind skipped for %s.%s", module_name, attr)


def trace_enabled(endpoint: str | None) -> bool:
    """Enabled iff an endpoint is configured."""
    return bool(endpoint and endpoint.strip())


def parent_context(headers) -> Context:
    """Upstream W3C parent Context for a request's root span, or an empty Context (new
    root) for a missing or bad header; never raises. A combined tracestate over
    MAX_TRACESTATE_CHARS is dropped before parsing; traceparent is kept."""
    try:
        carrier: dict[str, str] = {}
        state: list[str] = []
        for name, value in headers.items():
            if name.lower() == "tracestate":
                state.append(value)
            else:
                carrier[name] = value
        combined = ",".join(state)
        if state and len(combined) <= MAX_TRACESTATE_CHARS:
            carrier["tracestate"] = combined
        return propagate.extract(carrier)
    except Exception:  # noqa: BLE001
        log.debug("otel ingress extract failed; starting a new root")
        return Context()


def current_trace_ids() -> dict[str, str]:
    """trace_id/span_id of the active recording span for log correlation, else {}.
    Unsampled IDs are withheld: they are unqueryable and would look like backend loss."""
    try:
        span = trace.get_current_span()
        ctx = span.get_span_context()
    except Exception:  # noqa: BLE001
        return {}
    if not ctx.is_valid or not span.is_recording():
        return {}
    return {
        "trace_id": trace.format_trace_id(ctx.trace_id),
        "span_id": trace.format_span_id(ctx.span_id),
    }


def setup_tracing(
    endpoint: str | None,
    sample_ratio: float = 1.0,
    export_queue_size: int = 2048,
    export_timeout_ms: int = 5000,
    service_name: str | None = None,
) -> trace.Tracer:
    """Build the lifespan tracer; idempotent so exporters never stack. service_name falls
    back to OTEL_SERVICE_NAME, then DEFAULT_SERVICE_NAME; sample_ratio is the head ratio."""
    global _provider
    if not trace_enabled(endpoint):
        return trace.get_tracer("mainframe-rag")
    if _provider is not None:
        return _provider.get_tracer("mainframe-rag")

    service_name = service_name or os.environ.get("OTEL_SERVICE_NAME", DEFAULT_SERVICE_NAME)
    # Unset identity values are omitted, never empty attributes.
    resource_attrs = {"service.name": service_name}
    image_sha = os.environ.get("IMAGE_SHA", "").strip()
    if image_sha:
        resource_attrs["service.version"] = image_sha
    deployment_env = os.environ.get("OTEL_DEPLOYMENT_ENVIRONMENT", "").strip()
    if deployment_env:
        resource_attrs["deployment.environment"] = deployment_env
    provider = TracerProvider(
        resource=Resource.create(resource_attrs),
        sampler=ParentBased(TraceIdRatioBased(sample_ratio)),
    )
    assert endpoint is not None
    origin = endpoint.rstrip("/")
    traces_url = (
        origin if origin.endswith(DEFAULT_OTLP_TRACES_PATH)
        else origin + DEFAULT_OTLP_TRACES_PATH
    )
    exporter = OTLPSpanExporter(endpoint=traces_url)
    provider.add_span_processor(
        BatchSpanProcessor(
            exporter,
            max_queue_size=export_queue_size,
            export_timeout_millis=export_timeout_ms,
            max_export_batch_size=512,
        )
    )
    _provider = provider
    # Upgrades import-time proxy tracers; the API refuses a second set per process.
    try:
        trace.set_tracer_provider(provider)
    except Exception as exc:  # noqa: BLE001
        log.warning("otel global tracer provider already set: %s", type(exc).__name__)
    _rebind_module_tracers(provider)
    log.info("otel tracing enabled: endpoint=%s service=%s", endpoint, service_name)
    return provider.get_tracer("mainframe-rag")


def flush_tracing(timeout_ms: int = 5000) -> None:
    """Force-flush pending spans (interactive CLI); errors are swallowed."""
    if _provider is None:
        return
    try:
        _provider.force_flush(timeout_millis=timeout_ms)
    except Exception as exc:  # noqa: BLE001
        log.warning("otel flush failed: %s", type(exc).__name__)


def shutdown_tracing() -> None:
    """Flush and shut down, bounded by the exporter timeout; errors are swallowed."""
    global _provider
    if _provider is None:
        return
    try:
        _provider.force_flush(timeout_millis=5000)
        _provider.shutdown()
    except Exception as exc:  # noqa: BLE001
        log.warning("otel flush on shutdown failed: %s", type(exc).__name__)
    _provider = None
