"""Agent API (v1): /healthz, /v1/search, /v1/answer. In-cluster only.

/v1/search never calls an LLM. /v1/answer retrieves, then calls the reasoning
model with retrieved chunks and validates its citations against the hit set.
Errors return a stable JSON shape {"code", "message"} — never a stack trace
(issue #20 PR C). Logs: request_id, query_kind, hit count, timings. Never the
query text.

SSE contract (?stream=true): zero or more `event: token` deltas, then exactly
one terminal `event: final` carrying the same verified citations/script as the
JSON mode (schema is identical for the empty-hits path too). A mid-stream
failure emits `event: error` and the stream ends WITHOUT a final event —
clients must treat "stream ended with no final" as failure.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import email.message
import json
import logging
import math
import os
import time
import uuid
from collections.abc import (
    AsyncGenerator,
    AsyncIterator,
    Awaitable,
    Callable,
    Iterable,
    Iterator,
    Sequence,
)
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import replace

import anyio
import httpx2
from fastapi import FastAPI, Query, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from opentelemetry import trace
from opentelemetry.trace import SpanKind, Status, StatusCode
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    SerializeAsAny,
    StrictBool,
    ValidationError,
    field_validator,
    model_validator,
)
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.requests import ClientDisconnect

from mainframe_rag.agent.admission import (
    AdmissionController,
    AdmissionRejected,
    AdmissionTicket,
    BodyBudget,
    BodyLease,
)
from mainframe_rag.agent.answer import (
    HttpxLLMClient,
    PromptBudgetExceeded,
    SuppliedExcerpt,
    TruncatedStreamError,
    assert_reasoning_model,
    build_chat_messages,
    build_messages,
    classify_query_complexity,
    is_model_timeout,
    truncation_alert_detail,
)
from mainframe_rag.agent.answer_core import (
    AnswerCoreDeps,
    AnswerCoreInput,
    AnswerCoreOutput,
    LLMChatError,
    SearchPlan,
    execute_answer_core,
    execute_answer_core_stream,
    plan_search,
    retrieve_for_answer,
)
from mainframe_rag.agent.chat_turn import (
    InvalidChatTurn,
    PreparedChatTurn,
    RequestTooLarge,
    chat_body_chars,
    is_unsearchable_query,
    prepare_chat_turn,
    too_large_message,
)
from mainframe_rag.agent.evidence import (
    PUBLIC_FAILURES,
    SOURCES_LIMIT_MAX,
    SOURCES_PUBLIC_FAILURES,
    EvidenceAccess,
    EvidenceFailure,
    EvidenceService,
    SharedCorpusAccess,
    TrustedCaller,
)
from mainframe_rag.agent.images import (
    IMAGE_ONLY_QUESTION,
    IMAGE_READ_FAILED_MESSAGE,
    UNSUPPORTED_IMAGE_CODE,
    TurnImage,
    TurnImages,
    UnsupportedImage,
    read_images,
    span_attributes,
    split_chat_images,
)
from mainframe_rag.agent.live_state import (
    ZOS_HISTORY_NOTICE,
    ZOS_OBSERVATION_MARKER,
    docs_read_tag,
    observe_docs_question,
)
from mainframe_rag.agent.metrics import (
    endpoint_for_path,
    record_admission,
    record_admission_rejected,
    record_request,
    setup_metrics,
)
from mainframe_rag.agent.request_text import BoundedRequestText
from mainframe_rag.agent.resources import AgentResources
from mainframe_rag.agent.serving import ServingGate, ServingGeneration
from mainframe_rag.agent.sse import (
    MODEL_TIMEOUT_CODE,
    MODEL_TIMEOUT_MESSAGE,
    SSE_ERROR_CODE,
    SSE_ERROR_MESSAGE,
    empty_final_payload,
    error_payload,
    format_openai_chunk,
    format_openai_done,
    format_openai_error,
    format_sse_event,
    output_final_payload,
)
from mainframe_rag.agent.tokenizer import build_tokenizer
from mainframe_rag.agent.user_message import derive_retrieval_query
from mainframe_rag.agent.zowe_mcp import build_zowe_mcp, probe_zowe_mcp
from mainframe_rag.config import (
    QDRANT_CLIENT_KEEPALIVE_EXPIRY_S,
    ReasoningDepth,
    ReasoningEffort,
    Settings,
    bearer_auth_headers,
    load_settings,
)
from mainframe_rag.feedback.client import FeedbackClient
from mainframe_rag.feedback.store import AnswerRecord
from mainframe_rag.feedback.store import Endpoint as FeedbackEndpoint
from mainframe_rag.ingest.bounds import EmbedInputTooLarge
from mainframe_rag.ingest.embed import build_embedder
from mainframe_rag.ingest.representation import require_attested_revision
from mainframe_rag.ingest.rules_version import extraction_rules_version
from mainframe_rag.logs import configure_logging, error_type, json_log
from mainframe_rag.ports import (
    AsyncQdrantReader,
    ChatMessage,
    Embedder,
    LLMClient,
    Reranker,
    Tokenizer,
    TokenUsage,
    ZoweMCP,
    maybe_await,
)
from mainframe_rag.retrieve.query import SearchHit
from mainframe_rag.retrieve.query import async_search as retrieve_search
from mainframe_rag.retrieve.rerank import build_reranker, probe_reranker
from mainframe_rag.tracing import (
    bind_module_tracer,
    parent_context,
    setup_tracing,
    shutdown_tracing,
    start_as_current_span,
    start_span,
    use_span,
)
from mainframe_rag.webui.routes import UiFeedbackRequest, rating_response
from mainframe_rag.webui.routes import router as webui_router

log = logging.getLogger("agent")

settings: Settings
http: httpx2.AsyncClient
http_sync: httpx2.Client
qdrant: AsyncQdrantReader
embedder: Embedder
llm: LLMClient
tokenizer: Tokenizer
reranker: Reranker | None = None
# Last rerank readiness outcome as (monotonic timestamp, up) — issue #578.
# Reset at lifespan startup so one lifespan's verdict never leaks into the next.
rerank_health: tuple[float, bool] | None = None
zowe_mcp: ZoweMCP | None = None
# Answer feedback client (issue #780): built in lifespan only when
# FEEDBACK_ENABLED; None means no record and no call on any path.
feedback: FeedbackClient | None = None
# Serving-generation gate (issues #391 F3/F4): created in lifespan from
# Settings, or injected by tests before startup (never overwritten then).
serving_gate: ServingGate | None = None
# Request admission (issue #374): rebuilt from Settings in lifespan; the
# import-time instance is unlimited (pre-#374 behaviour) so anything that
# runs without a lifespan is unchanged. Tests inject a controller directly.
admission: AdmissionController = AdmissionController()
# Request-body budget (issue #1352): rebuilt from Settings in lifespan like
# admission; the import-time instance is unlimited.
body_budget: BodyBudget = BodyBudget()
# Exact-evidence entitlement authority (issue #405). SharedCorpusAccess is the
# explicit shared-corpus mode of today's deployment; per-source entitlement
# (#373) replaces this object. Tests inject restrictive/unavailable doubles.
evidence_access: EvidenceAccess = SharedCorpusAccess()
# Tracer starts as the API proxy (no-op until a real provider is installed).
# Lifespan reassigns it when tracing is enabled (issue #83); tests swap it
# directly with a tracer backed by InMemorySpanExporter.
tracer: trace.Tracer = trace.get_tracer("mainframe-rag.agent")
bind_module_tracer(__name__, "tracer", "mainframe-rag.agent")


def _span_error(span: trace.Span, exc: Exception) -> None:
    """Record a failure on the active span. Observability only — never on
    the client response path (export errors surface in logs, if at all).
    Type only (issue #529 OBS-1A): the SDK's record_exception would export
    the exception message and stack text, which routinely carry query text,
    URLs, or file paths."""
    span.add_event("exception", {"exception.type": error_type(exc)})
    span.set_status(Status(StatusCode.ERROR, error_type(exc)))


class _RequestSpan:
    """Own a request root until completion or transfer to its response body."""

    def __init__(self, request, span, endpoint, started):
        self.request = request
        self.span = span
        self.endpoint = endpoint
        self.started = started
        self.streaming = False
        self.ended = False
        self.query_class = "unknown"
        self.hits = None
        # Admission slot and total deadline (issue #374), set by _admit.
        self.ticket: AdmissionTicket | None = None
        self.deadline_s: float | None = None
        self.deadline_terminal = False
        self.terminal_delivery_until: float | None = None

    def remaining(self) -> float | None:
        """Seconds left of the total request deadline (None = no deadline;
        may be <= 0 when it has already passed)."""
        if self.deadline_s is None:
            return None
        return self.deadline_s - (time.monotonic() - self.started)

    def deadline_failed(self):
        self.deadline_terminal = True
        if self.terminal_delivery_until is None:
            self.terminal_delivery_until = time.monotonic() + 1.0

    def end(self):
        if not self.ended:
            self.ended = True
            # Exactly-once slot release on every terminal path (normal
            # completion, error, deadline, disconnect, stream close).
            ticket, self.ticket = self.ticket, None
            try:
                if ticket is not None:
                    held = ticket.held
                    ticket.release()
                    if held:
                        record_admission(self.endpoint, delta=-1)
            finally:
                self.span.end()

    def abort(self):
        if getattr(self.request.state, "red_recorded", False):
            return
        request_id = getattr(self.request.state, "request_id", "unknown")
        if self.streaming:
            _record_stream_abort(
                self.request,
                request_id,
                self.endpoint,
                self.started,
                self.query_class,
                self.hits,
                self.span,
            )
        else:
            self.span.set_attribute("rag.request_aborted", True)
            log.warning(json_log(request_id, self.endpoint, outcome="client_disconnect"))
            _record_endpoint(self.request, self.endpoint, "client_disconnect", self.started)

    def stream(self, source, *, query_class="unknown", hits=None, **kwargs):
        response = _RequestStreamingResponse(_SpanStream(source, self), **kwargs)
        self.query_class = query_class
        self.hits = hits
        self.streaming = True
        return response


class _SpanStream:
    """Own the source until response completion, cancellation or close."""

    def __init__(self, source, owner):
        self.source = source
        self.owner = owner
        self.closed = False

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self.closed:
            raise StopAsyncIteration
        with use_span(self.owner.span, end_on_exit=False):
            try:
                return await self.source.__anext__()
            except StopAsyncIteration:
                # The response still owns its closing ASGI body send.
                # Its finally closes the source/span/ticket after delivery,
                # timeout or cancellation of that final send.
                raise
            except BaseException:
                await self.aclose()
                raise

    async def aclose(self):
        if self.closed:
            return
        self.closed = True
        with use_span(self.owner.span, end_on_exit=False):
            with anyio.move_on_after(1.0, shield=True):
                try:
                    await self.source.aclose()
                finally:
                    try:
                        self.owner.abort()
                    finally:
                        self.owner.end()


class _RequestStreamingResponse(StreamingResponse):
    async def stream_response(self, send):
        owner = self.body_iterator.owner

        async def bounded_send(message):
            budget = owner.remaining()
            if budget is None:
                return await send(message)
            # A producer deadline may already have made a terminal error.
            # Give that frame a bounded delivery opportunity; a stalled
            # receiver cannot hold admission beyond it.
            if owner.deadline_terminal:
                assert owner.terminal_delivery_until is not None
                budget = owner.terminal_delivery_until - time.monotonic()
            try:
                async with asyncio.timeout(budget) as timeout:
                    await send(message)
            except TimeoutError as exc:
                if timeout.expired():
                    raise RequestDeadlineExceeded from exc
                raise

        try:
            await super().stream_response(bounded_send)
        except RequestDeadlineExceeded as exc:
            if not getattr(owner.request.state, "red_recorded", False):
                with use_span(owner.span, end_on_exit=False):
                    _record_stream_failure(
                        owner, owner.endpoint, "stream_delivery", owner.query_class,
                        owner.hits or 0, exc,
                    )
        finally:
            await self.body_iterator.aclose()

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            await self.body_iterator.aclose()


@contextlib.contextmanager
def _request_span(request, span, endpoint, started):
    owner = _RequestSpan(request, span, endpoint, started)
    with use_span(span, end_on_exit=False):
        try:
            yield owner
        except asyncio.CancelledError, GeneratorExit:
            owner.abort()
            raise
        except AppError as exc:
            if not getattr(request.state, "red_recorded", False):
                if exc.status >= 500:
                    _span_error(span, exc)
                log.warning(
                    json_log(
                        request.state.request_id, endpoint, error=error_type(exc), code=exc.code
                    )
                )
            raise
        except Exception as exc:
            if not getattr(request.state, "red_recorded", False):
                _span_error(span, exc)
                event = json_log(request.state.request_id, "unhandled", error=error_type(exc))
                log.exception(event)
                request.state.failure_logged = True
            raise
        finally:
            if not owner.streaming:
                owner.end()

class AppError(Exception):
    """Operator-facing API error: stable code + message, no internals."""

    def __init__(
        self, status: int, code: str, message: str, headers: dict[str, str] | None = None
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.headers = headers


def _require_query_length(request_id: str, query: str) -> None:
    """Fail closed on overlong (issue #87), blank or control-character
    (issue #579) /v1/search queries before any embed or retrieval work. The
    answer path shares the blank/control refusal through `_require_message`
    and has no query-length refusal (issue #1192).
    Code and message deliberately match the pydantic body-validation failure
    — such a query IS a validation failure, and no new client-visible shape
    is introduced. The query is only inspected, never normalised, and never
    logged."""
    if is_unsearchable_query(query):
        log.warning(json_log(request_id, "query_unsearchable", chars=len(query)))
        raise AppError(422, "invalid_request", "request body failed validation")
    if len(query) > settings.query_max_chars:
        log.warning(json_log(request_id, "query_too_long", chars=len(query)))
        raise AppError(422, "invalid_request", "request body failed validation")
    _require_embed_input(request_id, query)


def _require_message(
    request_id: str, message: str, splunk_context: str | None, *extra: str | None
) -> None:
    """Admit an answer-path message (issue #1192). Blank and control-character
    messages are refused as on search. Length is refused only by the
    request-size guard (`chat_max_body_chars` over the message plus the other
    caller text), with a fixed message that states the limit. `splunk_context`
    counts at no more than `splunk_context_max_chars`, the part that can reach
    the prompt, so a caller with a large context stays accepted. A message over
    `query_max_chars` is answered: retrieval gets the derived query, never the
    raw text, and the embed-input bound is checked on that query. Counts are
    logged, never text."""
    if is_unsearchable_query(message):
        log.warning(json_log(request_id, "query_unsearchable", chars=len(message)))
        raise AppError(422, "invalid_request", "request body failed validation")
    limit = settings.chat_max_body_chars
    context = min(len(splunk_context or ""), settings.splunk_context_max_chars)
    size = len(message) + context + sum(len(v) for v in extra if v)
    if size > limit:
        log.warning(json_log(request_id, "request_too_large", chars=size, limit=limit))
        raise AppError(422, "invalid_request", too_large_message(limit))
    _retrieval_query(request_id, message)


def _retrieval_query(request_id: str, message: str) -> None:
    """Embed-bound check on the retrieval query this message derives."""
    query = derive_retrieval_query(message, settings)
    if query != message:
        log.info(
            json_log(request_id, "long_message", chars=len(message), retrieval_chars=len(query))
        )
    _require_embed_input(request_id, query)


def _require_embed_input(request_id: str, query: str) -> None:
    """Embed-input bound on the query path (issue #374), checked before any
    model call (condensation, embedding, rerank): the exact dense text is the
    query prefix plus the query. 0 = unbounded (legacy). A refusal is the
    same fixed 422 as every other request-body failure, never a truncation.
    The effective query (acronym expansion, split legs, condensation output)
    can still exceed this; the embedder re-checks each text it would send."""
    limit = settings.embed_max_input_chars
    if limit <= 0:
        return
    size = len(settings.dense_query_prefix) + len(query)
    if size > limit:
        log.warning(
            json_log(request_id, "embed_input_too_large", chars=size, limit=limit)
        )
        raise AppError(422, "invalid_request", "request body failed validation")


def prepare_chat_request(
    request_id: str, messages: list[ChatMessage], splunk_context: str | None = None
) -> PreparedChatTurn:
    """Map the common chat-input validation to the API/console error contract."""
    try:
        turn = prepare_chat_turn(messages, settings, splunk_context)
    except RequestTooLarge as exc:
        log.warning(json_log(request_id, "request_too_large", limit=exc.limit))
        raise AppError(422, "invalid_request", too_large_message(exc.limit)) from exc
    except InvalidChatTurn as exc:
        log.warning(json_log(request_id, "invalid_chat_turn", reason=error_type(exc)))
        raise AppError(422, "invalid_request", "request body failed validation") from exc
    _retrieval_query(request_id, turn.query)
    return turn


# Fixed client text for the two lifecycle refusals (issue #374): stable code,
# fixed message, never upstream/exception text.
_OVERLOADED = "the service is at capacity; retry later"
_DEADLINE_EXCEEDED = "request deadline exceeded"


class RequestDeadlineExceeded(Exception):
    """The total request deadline expired mid-stream (headers already sent):
    the SSE route turns it into its terminal error frame."""


async def _admit(owner: _RequestSpan) -> None:
    """Admission + deadline start for one product request (issue #374):
    the first await of every product handler, before the serving gate and
    any model work. On `/v1/chat*` it also precedes the body read and all
    validation (issue #1352); on the other product routes FastAPI has
    already read and validated the (small) body by then. Takes a slot
    (queueing within the bounded queue and never beyond the remaining
    deadline) or refuses with the stable 503 `overloaded` + Retry-After. The
    slot is released exactly once by `owner.end()` — when the handler
    returns for buffered responses, when the response closes for SSE. With
    no limit selected this admits immediately."""
    request_id = owner.request.state.request_id
    owner.deadline_s = settings.request_deadline_s or None
    try:
        ticket = await admission.acquire(owner.remaining())
    except AdmissionRejected as exc:
        record_admission_rejected(owner.endpoint, exc.reason)
        log.warning(
            json_log(
                request_id,
                owner.endpoint,
                outcome="overloaded",
                reason=exc.reason,
                active=admission.active,
                queued=admission.queued,
            )
        )
        raise AppError(
            503, "overloaded", _OVERLOADED, headers={"Retry-After": "1"}
        ) from exc
    owner.ticket = ticket
    if ticket.held:
        record_admission(
            owner.endpoint, delta=1, wait_s=ticket.waited_s if ticket.waited_s > 0 else None
        )


def _deadline_error(owner: _RequestSpan) -> AppError:
    """The stable 504 for a request whose total deadline expired before its
    response began; the error handler records the single RED observation."""
    log.warning(
        json_log(
            owner.request.state.request_id,
            owner.endpoint,
            outcome="deadline_exceeded",
            deadline_s=owner.deadline_s,
        )
    )
    return AppError(504, "deadline_exceeded", _DEADLINE_EXCEEDED)


async def _within_deadline(owner: _RequestSpan, work: Awaitable):
    """Await `work` inside what is left of the request deadline. On expiry
    the awaiting task is cancelled (async legs — Qdrant, reasoning model —
    stop and release their connections); sync legs already running in a
    worker thread (embed, BM25, rerank, prompt build) cannot be interrupted
    and finish within their own per-leg timeouts, but nothing waits for them
    and the slot is released. Only expiry of THIS deadline becomes the 504;
    any other TimeoutError is not ours to reinterpret."""
    budget = owner.remaining()
    if budget is None:
        return await work
    try:
        async with asyncio.timeout(budget) as scope:
            return await work
    except TimeoutError as exc:
        if scope.expired():
            raise _deadline_error(owner) from exc
        raise


async def _deadline_iter(owner: _RequestSpan, events: AsyncIterator) -> AsyncGenerator:
    """Yield `events` items, each awaited within the remaining deadline; on
    expiry raise RequestDeadlineExceeded (the caller's mid-stream failure
    path emits the terminal error frame). The timeout scope never spans a
    yield, so it is always entered and left within one task step."""
    iterator = events.__aiter__()
    while True:
        budget = owner.remaining()
        try:
            if budget is None:
                item = await anext(iterator)
            else:
                async with asyncio.timeout(budget) as scope:
                    item = await anext(iterator)
        except StopAsyncIteration:
            return
        except TimeoutError as exc:
            if budget is not None and scope.expired():
                raise RequestDeadlineExceeded from exc
            raise
        yield item


def resources() -> AgentResources:
    """Snapshot what the lifespan published, once per request. Handlers pass
    this view explicitly; a request that captured it keeps those clients even
    if the module names are replaced mid-flight (tests swap them), and nothing
    here ever closes a client — the lifespan is the only owner."""
    return AgentResources(
        settings=settings, qdrant=qdrant, embedder=embedder, reranker=reranker,
        llm=llm, tokenizer=tokenizer, search=retrieve_search,
    )


def core_deps(res: AgentResources | None = None) -> AnswerCoreDeps:
    """Shared-engine dependency bag over an explicit resource view (default:
    the current snapshot). The prompt builders are read from this module at
    call time so tests that monkeypatch app_mod (build_messages, ...) drive
    the core through the same seam as production, and the operator console
    reuses the identical retrieval/LLM wiring."""
    return replace(
        (res or resources()).core_deps(),
        build_messages_fn=build_messages,
        build_chat_messages_fn=build_chat_messages,
        classify_query_complexity_fn=classify_query_complexity,
    )


# One fixed refusal for every non-servable generation state; the outcome and
# physical name go to the log only (error contract: stable code + message,
# never internals).
_REPRESENTATION_UNAVAILABLE = "the retrieval generation is not available"


async def serving_generation() -> ServingGeneration:
    """The one serving boundary (issues #391 F3/F4): resolve the configured
    alias through the TTL-cached gate and return the validated, servable
    generation. Raises the stable 503 before any retrieval or stream opens —
    an unverified or incompatible generation is never queried."""
    assert serving_gate is not None, "lifespan must initialize the serving gate"
    try:
        generation = await serving_gate.generation(qdrant, settings, extraction_rules_version())
    except Exception as exc:
        log.error(
            json_log("serving", "representation_unavailable", error_type=type(exc).__name__)
        )
        raise AppError(503, "representation_unavailable", _REPRESENTATION_UNAVAILABLE) from exc
    if not generation.servable:
        log.warning(
            json_log(
                "serving",
                "representation_unavailable",
                outcome=generation.outcome,
                physical=generation.physical or "",
            )
        )
        raise AppError(503, "representation_unavailable", _REPRESENTATION_UNAVAILABLE)
    return generation


def bound_settings(generation: ServingGeneration) -> Settings:
    """Settings bound to the generation's validated physical collection, so
    an alias swap cannot redirect the request that holds them."""
    assert generation.physical is not None
    return settings.model_copy(update={"qdrant_collection": generation.physical})


async def serving_settings() -> Settings:
    """Settings bound to the validated physical generation (serving_generation)."""
    return bound_settings(await serving_generation())


async def serving_deps(rsc: AgentResources | None = None) -> AnswerCoreDeps:
    """Shared answer-core deps bound to the validated physical generation —
    the one gate for /v1/answer, /v1/chat*, and the operator console."""
    rsc = rsc or resources()
    return replace(core_deps(rsc), settings=await serving_settings())


def _timing_parts(
    timings: dict, llm_ms: int | None = None, ttft_ms: int | None = None
) -> list[str]:
    """Server-Timing parts shared by /v1/search and every /v1/answer path
    (JSON, empty-hits, SSE headers): retrieval legs always, LLM legs only on
    the non-streaming answer path that measured them."""
    parts = []
    if timings.get("embed_ms") is not None:
        parts.append(f"embed;dur={timings['embed_ms']}")
    if timings.get("qdrant_ms") is not None:
        parts.append(f"qdrant;dur={timings['qdrant_ms']}")
    if timings.get("rerank_ms") is not None:
        parts.append(f"rerank;dur={timings['rerank_ms']}")
    if llm_ms is not None:
        parts.append(f"llm;dur={llm_ms}")
    if ttft_ms is not None:
        parts.append(f"ttft;dur={ttft_ms}")
    return parts


def _answer_span_attrs(
    kind: str,
    hits: list[SearchHit],
    citations: int,
    has_script: bool,
    evidence: int = 0,
) -> dict:
    return {
        "rag.query_kind": kind,
        "rag.hits": len(hits),
        # Supplied excerpts (issue #364): counts only, never cite text. The
        # gap between rag.hits and rag.evidence is packing/trim omission.
        # Per-document identifiers stay out of span attributes (issue #529
        # OBS-1A); request_id joins logs to traces.
        "rag.evidence": evidence,
        "rag.citations": citations,
        "rag.has_script": has_script,
    }


def _output_log_fields(
    output: AnswerCoreOutput, kind: str, timings: dict, started: float, *, stream: bool
) -> dict:
    """Finalized answer log fields shared by the JSON and SSE finals: identical
    keys so log consumers see one shape; stream=True only marks the SSE one.
    The citation-attempt counters (issue #299) let the eval split zero-cite
    rows into malformed vs fabricated vs never-attempted without putting
    model output on the wire. `evidence` is the supplied-excerpt count from
    the final prompt manifest (issue #364) — counts only, never text.
    `verification_state` (issue #365) is the finalized label, so log joins
    can split accepted vs draft vs incomplete answers without re-deriving.
    `budget_verified` (issue #368) marks remote-tokenizer-confirmed window
    compliance; `units_omitted` counts whole atomic units dropped by packing
    across packed excerpts, so truncation depth is countable from logs."""
    fields: dict = {
        "query_kind": kind,
        "query_complexity": output.complexity,
        "hits": len(output.hits),
        "evidence": output.evidence.supplied_count,
        "embed_ms": timings.get("embed_ms"),
        "qdrant_ms": timings.get("qdrant_ms"),
        "rerank_ms": timings.get("rerank_ms"),
        "llm_ms": output.llm_ms,
        "citations": len(output.citations),
        "has_script": output.script is not None,
        "finish_reason": output.finish_reason,
        "verification_state": output.verification_state,
        "budget_verified": output.budget_verified,
        "units_omitted": output.evidence.units_omitted,
        "prompt_tokens": output.usage.prompt_tokens,
        "completion_tokens": output.usage.completion_tokens,
        "reasoning_tokens": output.usage.reasoning_tokens,
        "total_tokens": output.usage.total_tokens,
        "inline_bracket_present": output.parsed.inline_bracket_present,
        "citations_header_present": output.parsed.citations_header_present,
        "cites_rejected_shape_bad": output.parsed.cites_rejected_shape_bad,
        "cites_rejected_unmapped": output.parsed.cites_rejected_unmapped,
        "elapsed_ms": int((time.monotonic() - started) * 1000),
    }
    if stream:
        fields["stream"] = True
    if output.ttft_ms is not None:
        fields["ttft_ms"] = output.ttft_ms
    return fields


def _unpublish_feedback() -> None:
    global feedback
    feedback = None


# `ZOS_OBSERVATION_MARKER` is the fixed citation marker for z/OS pilot
# observations (ADR-0012 D6, Option 7A; owned by agent/live_state.py). Any
# turn flagged via `request.state.feedback_suppressed`, carrying this
# marker in prior chat history, or emitting it in the answer is suppressed from
# `_record_feedback` so z/OS data never enters the 180-day feedback store or
# `feedback/exchange.py` exports.


def _messages_carry_zos_observation(messages: Sequence[ChatMessage]) -> bool:
    return any(ZOS_OBSERVATION_MARKER in (msg.content or "") for msg in messages)


def _zos_read_tag(request: Request) -> str | None:
    """The request's audit tag when it may plan a z/OS read (ADR-0012
    D3(d), D3(e); `live_state.docs_read_tag`: reads on, the docs Pipe's
    secret and one audit tag), else None. Decided once per request, so the
    read and the response fields agree. None takes the reads-off path."""
    state = request.state
    if not getattr(state, "zos_read_decided", False):
        state.zos_read_tag = docs_read_tag(settings, request.scope.get("headers") or ())
        state.zos_read_decided = True
    return state.zos_read_tag


async def _attach_zos_observation(
    owner: _RequestSpan, core_input: AnswerCoreInput, question: str
) -> None:
    """The Docs routes' z/OS dataset read (ADR-0012 D1, D6; /v1/answer and
    /v1/chat*, never the console). With ZOWE_MCP_ENABLED off, or for a
    request without the docs Pipe's secret and an audit tag (D3(e)), this
    does nothing. Otherwise a turn that retrieved excerpts and whose own question
    names an exact dataset gets one read: its observation rides the core
    input, and the turn is kept out of the feedback store whatever the
    outcome. A follow-up in an observation-bearing chat carries the marker
    forward, so the chat stays marked when its first turns are trimmed.

    `question` is the user's own text for this turn: never the searched,
    condensed or image-read text, Splunk context or history."""
    request = owner.request
    tag = _zos_read_tag(request)
    if tag is None:
        return
    if getattr(request.state, "feedback_suppressed", False):
        core_input.answer_notice = ZOS_HISTORY_NOTICE
    if core_input.hits:
        with use_span(owner.span, end_on_exit=False):
            observation = await asyncio.to_thread(
                observe_docs_question, settings, zowe_mcp, request.state.request_id, question, tag
            )
        if observation is not None:
            request.state.feedback_suppressed = True
            core_input.zos = observation


def _zos_fields(request: Request, output: AnswerCoreOutput) -> dict:
    """Response fields of a z/OS observation turn (ADR-0012): the observation
    facts, and `feedback_suppressed` so the docs Pipe omits its answer
    reference. Empty on every other turn, whenever ZOWE_MCP_ENABLED is off
    and for a request that may not read (D3(e)), so those responses keep
    the reads-off bytes."""
    if _zos_read_tag(request) is None:
        return {}
    fields: dict = {}
    if output.zos_observation is not None:
        fields["zos_observation"] = output.zos_observation
    if getattr(request.state, "feedback_suppressed", False):
        fields["feedback_suppressed"] = True
    return fields


def _json_with(response: Response | None, body: BaseModel, extra: dict):
    """`body` unchanged, or with `extra` merged into its JSON when there is
    any (the injected response's Server-Timing header is kept)."""
    if not extra:
        return body
    timing = response.headers.get("server-timing") if response is not None else None
    return JSONResponse(
        content={**jsonable_encoder(body), **extra},
        headers={"Server-Timing": timing} if timing else None,
    )


def _record_feedback(
    request: Request, endpoint: FeedbackEndpoint, output: AnswerCoreOutput, fields: dict
) -> None:
    """Hand one finalized answer to the feedback client (issue #780). The
    query is the one this request's core input carried (request.state, set by
    the route); telemetry is the finalized log fields (scalars only) plus the
    model identities. Best-effort: nothing here may slow or fail the answer."""
    client = feedback
    query = getattr(request.state, "feedback_query", None)
    if client is None or not isinstance(query, str):
        return
    if getattr(request.state, "feedback_suppressed", False) or ZOS_OBSERVATION_MARKER in output.answer:
        return
    request_id = request.state.request_id
    try:
        # An image turn's record keeps `image_count` only (#1287 decision 10).
        telemetry = {k: v for k, v in fields.items()
                     if (v is None or isinstance(v, (bool, int, float, str)))
                     and (k == "image_count" or not k.startswith("image_"))}
        telemetry.update(
            reasoning_effort=output.reasoning_effort,
            llm_model=settings.llm_model_reasoning,
            embed_model=settings.embed_model,
            embed_model_revision=settings.embed_model_revision or None,
            extraction_rules_version=extraction_rules_version(),
            release=os.environ.get("IMAGE_SHA", "").strip() or None,
        )
        client.submit(AnswerRecord(
            request_id=request_id, endpoint=endpoint, query=query, answer=output.answer,
            script=output.script, citations=list(output.citations),
            supplied=[excerpt.citation for excerpt in output.supplied],
            telemetry=telemetry, finalized_at=time.time(),
        ))
    except Exception as exc:  # noqa: BLE001 — best-effort by contract
        log.warning(json_log(request_id, "feedback_record", error=error_type(exc)))


def _alert_finish_reason_non_stop(request_id: str, finish_reason: str) -> None:
    """Per-request alert when the reasoning model stops abnormally: the JSON
    warning is the real, worker-safe log signal; the countable signal is the
    OTel rag.requests counter (single uvicorn worker only, see metrics.py).
    Shared by the JSON and SSE finals so the alert cannot diverge copies."""
    if finish_reason != "stop":
        log.warning(
            json_log(
                request_id,
                "answer_alert",
                alert="finish_reason_non_stop",
                finish_reason=finish_reason,
            )
        )


def _record_stream_abort(
    request: Request,
    request_id: str,
    endpoint: str,
    started: float,
    kind: str,
    hits: int | None,
    span: trace.Span,
) -> None:
    """Client disconnect or cancellation before a terminal frame (issue #365):
    partial tokens already left the server as provisional output, so the only
    honest state is `generation_incomplete`. No frame can follow a disconnect;
    the countable signals are the alert log and the RED outcome. Counts only —
    never response text."""
    span.set_attribute("rag.stream_aborted", True)
    log.warning(
        json_log(
            request_id,
            "answer_alert",
            alert="client_disconnect",
            endpoint=endpoint,
            verification_state="generation_incomplete",
        )
    )
    _record_endpoint(
        request,
        endpoint,
        "client_disconnect",
        started,
        query_class=kind,
        hits=hits,
        verification_state="generation_incomplete",
    )


async def _close_client(client: object) -> None:
    """Close one lifespan-created client: `aclose`, else `close`; awaited when
    the result is awaitable (sync doubles keep working). `close()` never nulls
    a pool, so a post-shutdown call raises instead of silently rebuilding."""
    closer = getattr(client, "aclose", None) or getattr(client, "close", None)
    if closer is None:
        return
    await maybe_await(closer())


@asynccontextmanager
async def lifespan(_app: FastAPI):
    global settings, http, http_sync, qdrant, embedder, llm, tokenizer, reranker, zowe_mcp
    global rerank_health
    global serving_gate, admission, body_budget, feedback
    settings = load_settings()
    configure_logging(settings.log_level)
    # Startup fail-fast (issue #20 PR D): the agent refuses to listen on a
    # misconfigured embed path rather than failing per-request. Hash mode is
    # CI/dev only and must be explicitly allowed.
    if settings.embed_mode not in ("hash", "vllm"):
        raise RuntimeError(f"EMBED_MODE={settings.embed_mode!r} is not one of hash|vllm")
    if settings.embed_mode == "hash" and not settings.allow_hash_mode:
        raise RuntimeError(
            "EMBED_MODE=hash is CI/dev only; set ALLOW_HASH_MODE=true (CI overlay) to allow it"
        )
    if settings.embed_mode == "vllm":
        settings.require_dense_dim()
        settings.require_embed()
        # Operator attestation (issue #362 req 3): a mutable gateway alias
        # is not a model identity. Fail fast here (config error, before any
        # client is built) like every other embed-path misconfiguration.
        require_attested_revision(settings)
    async with AsyncExitStack() as owned:
        http_limits = httpx2.Limits(
            max_keepalive_connections=settings.http_max_keepalive_connections,
            max_connections=settings.http_max_connections,
        )
        http_client = httpx2.AsyncClient(
            timeout=settings.embed_timeout_s,
            transport=httpx2.AsyncHTTPTransport(retries=settings.http_connect_retries),
            limits=http_limits,
        )
        owned.push_async_callback(_close_client, http_client)
        http = http_client
        # Sync pool for the retrieval leg (embedder / tokenizer / reranker): the
        # Embedder/Reranker/Tokenizer protocols are sync, so their calls run
        # inside asyncio.to_thread off the event loop. Bounded limits like the
        # async pool; closed on shutdown. One pool on purpose — same shape as the
        # pre-async stack (review S4).
        http_sync_client = httpx2.Client(
            timeout=settings.embed_timeout_s,
            transport=httpx2.HTTPTransport(retries=settings.http_connect_retries),
            limits=http_limits,
        )
        owned.push_async_callback(_close_client, http_sync_client)
        http_sync = http_sync_client
        # One dispatch point for embed_mode; the reasoning-model client owns its
        # own connection pool with its own (long) timeout. LLM env stays
        # request-time fail-fast (assert_reasoning_model in /v1/answer).
        embedder = build_embedder(settings, http_sync)
        # Off the event loop: LLM_TOKEN_COUNT_SOURCE=auto runs its startup
        # count check here (#1266; warn-only, never a refusal to start).
        tokenizer = await asyncio.to_thread(build_tokenizer, settings, http_sync)
        reranker = build_reranker(settings, http_sync)
        rerank_health = None
        if reranker is not None:
            # Best-effort reachability ping (warn-only): a mispointed
            # RERANK_BASE_URL should surface as one loud startup line, not as
            # per-request failures. Never fail-closed here — rerank is opt-in
            # and must not keep the agent from listening at startup.
            # Off the event loop like every other sync leg.
            probe_error = await asyncio.to_thread(probe_reranker, reranker)
            if probe_error is not None:
                log.warning(json_log("lifespan", "reranker_unreachable", error=probe_error[:200]))
        # Live z/OS state (ADR-0003, phase 2): default-off client, built only
        # when enabled. Same warn-only probe discipline as the reranker — a
        # dead bridge or a surprising tool registration must not keep the
        # agent from listening. No endpoint calls it yet (phase 3 wiring).
        zowe_mcp = build_zowe_mcp(settings)
        if zowe_mcp is not None:
            owned.push_async_callback(_close_client, zowe_mcp)
            probe_error = await asyncio.to_thread(probe_zowe_mcp, zowe_mcp)
            if probe_error is not None:
                log.warning(json_log("lifespan", "zowe_mcp_unreachable", error=probe_error[:200]))
        # Ownership: `owned` closes exactly the objects THIS lifespan created —
        # on startup failure, shutdown and cancellation, once each — never a test
        # double that later replaced a published name.
        llm_client = HttpxLLMClient(settings)
        owned.push_async_callback(_close_client, llm_client)
        llm = llm_client

        # The agent is async end to end: production always gets AsyncQdrantClient.
        # No runtime sniffing of the module attribute — a swapped class (vendored
        # shim, test double) is used as-is and sync doubles keep working through
        # ports.maybe_await (review S2).
        import qdrant_client

        # Uncompressed responses: Qdrant answers a gzip request as a chunked
        # body written after its headers, and the agent then waited out a
        # ~40 ms delayed-ACK stall on most payload-carrying reads (search p50
        # 47 -> 4 ms in the bench harness with identity).
        # Own limits: idle connections expire before Qdrant closes them (#1128).
        qdrant_client_inst = qdrant_client.AsyncQdrantClient(
            url=settings.qdrant_url,
            api_key=settings.qdrant_api_key,
            timeout=settings.qdrant_timeout_s,
            limits=httpx2.Limits(
                max_keepalive_connections=settings.http_max_keepalive_connections,
                max_connections=settings.http_max_connections,
                keepalive_expiry=QDRANT_CLIENT_KEEPALIVE_EXPIRY_S,
            ),
            headers={"Accept-Encoding": "identity"},
        )
        owned.push_async_callback(_close_client, qdrant_client_inst)
        qdrant = qdrant_client_inst
        # Admission controller (issue #374): fresh per lifespan so no slot or
        # waiter from a previous lifespan can leak into this one. All limits
        # default to 0 = unlimited (pre-#374 behaviour).
        admission = AdmissionController(
            settings.request_max_concurrent,
            settings.request_queue_max,
            settings.request_queue_wait_s,
        )
        body_budget = BodyBudget(settings.request_body_budget_bytes)
        # Serving-generation gate (issues #391 F3/F4): one instance per process,
        # created from Settings unless a test injected its own (never overwritten
        # then). The cache is invalidated at every startup so a validation from a
        # previous lifespan can never leak into this one.
        if serving_gate is None:
            serving_gate = ServingGate(settings.representation_cache_ttl_s)
        else:
            serving_gate.invalidate()
        # Startup gate: refuse to listen when the RESOLVED physical generation is
        # known-incompatible (drift, legacy, or a pending migration — issue #391
        # F2). An unreachable store reports unknown and the process starts; every
        # request still passes the same gate, so an unverifiable state is refused
        # (503) rather than served (F3). /healthz re-evaluates per scrape.
        try:
            generation = await serving_gate.generation(
                qdrant, settings, extraction_rules_version(), fresh=True
            )
        except Exception as exc:  # noqa: BLE001 — exotic transports report unknown
            generation = ServingGeneration(None, "unknown", (type(exc).__name__,))
        if generation.outcome in ("reembed_required", "legacy", "pending"):
            remedy = (
                "this stored data is no longer supported — build the corpus into a new "
                "collection"
                if generation.outcome == "legacy"
                else "re-run ingest with --reingest under these settings to re-embed"
            )
            raise RuntimeError(
                f"agent refuses a {generation.outcome} collection "
                f"{settings.qdrant_collection!r} "
                f"({', '.join(generation.details) or 'no contract'}): "
                f"{remedy}, then restart (never serve queries against incompatible vectors)."
            )
        if generation.outcome in ("record_only_drift", "unknown"):
            log.warning(
                json_log(
                    "lifespan",
                    "representation_not_proven",
                    outcome=generation.outcome,
                    details=",".join(generation.details),
                )
            )
        # OTel tracing (issue #83): OFF unless OTEL_EXPORTER_OTLP_ENDPOINT is set.
        # The provider/exporter live for the process; flush + shutdown at lifespan
        # exit so in-flight spans land even on graceful shutdown. Every bounded
        # knob comes from Settings — no magic numbers here.
        global tracer
        tracer = setup_tracing(
            settings.otel_exporter_otlp_endpoint,
            sample_ratio=settings.otel_sample_ratio,
            export_queue_size=settings.otel_export_queue_size,
            export_timeout_ms=settings.otel_export_timeout_ms,
        )
        owned.callback(shutdown_tracing)
        # Prometheus metrics (issue #187): process-global provider + reader for
        # UWM scrapes of GET /metrics. Pull model — nothing to flush, so no
        # shutdown step; idempotent across lifespan re-entry.
        setup_metrics(settings.metrics_enabled)
        # Feedback (issue #780): last in, first out — the bounded drain runs
        # before the shared clients close on shutdown.
        feedback = None
        if settings.feedback_enabled:
            feedback_client = FeedbackClient(settings)
            feedback_client.start()
            owned.push_async_callback(feedback_client.aclose)
            # LIFO: unpublish first, so no late submit lands in a closing queue.
            owned.callback(_unpublish_feedback)
            feedback = feedback_client
        yield


app = FastAPI(title="mainframe-rag agent", version="0.1.0", lifespan=lifespan)
# ADR-0004 operator console: same process, same image, same Route. The router
# fails closed (stable 404 envelope) while Settings.ui_enabled is False.
app.include_router(webui_router)


class SearchRequest(BoundedRequestText):
    query: str = Field(min_length=1)
    product: str | None = None
    version: str | None = None
    limit: int = Field(default=8, ge=1, le=40)


class EvidenceSearchHit(SearchHit):
    """A search hit plus the opaque exact-evidence reference (issue #405).
    `reference` is null when no exact read can be promised for that hit (the
    serving generation has no build binding, or the stored payload cannot form
    a complete envelope); it is never a placeholder."""

    reference: str | None = None


class SearchResponse(BaseModel):
    request_id: str
    query_kind: str
    hits: list[EvidenceSearchHit]

    @field_validator("hits", mode="before")
    @classmethod
    def accept_search_hits(cls, hits):
        """Existing callers can supply the retrieval owner's SearchHit.
        Preserve additive evidence fields when already present."""
        if isinstance(hits, (list, tuple)):
            return [hit.model_dump() if isinstance(hit, SearchHit) else hit for hit in hits]
        return hits


class EvidenceLocation(BaseModel):
    """Stored chunk page span: one-based physical pages, inclusive. Not a
    byte-to-page map (the ingest path does not retain one)."""

    physical_page_start: int
    physical_page_end: int | None
    printed_label: str | None


class AtomicSpan(BaseModel):
    start: int
    end: int


class EvidenceResponse(BaseModel):
    request_id: str
    reference: str
    digest: str
    completeness: str
    build_id: str
    chunk_id: str
    generation_fingerprint: str
    source_revision: str
    source_sha256: str
    doc_id: str
    title: str
    product: str | None
    version: str | None
    heading: str
    chunk_type: str
    text: str
    text_bytes: int
    atomic_spans: list[AtomicSpan] | None
    location: EvidenceLocation


class SourcePages(BaseModel):
    """One-based physical pages, inclusive (the exact-read convention)."""

    first: int
    last: int


class SourceLabels(BaseModel):
    """Printed labels at the span edges; null where no honest label exists."""

    first: str | None
    last: str | None


class SourceItem(BaseModel):
    source_revision: str
    source_sha256: str
    doc_id: str
    title: str
    product: str | None
    version: str | None
    chunk_count: int
    physical_pages: SourcePages
    page_labels: SourceLabels
    indexed_pages: int


class SourcesResponse(BaseModel):
    """One page of the served build's sources (#828). `next_cursor: null` is
    the only end signal; there is no total and no count of omitted sources."""

    request_id: str
    build_id: str
    sources: list[SourceItem]
    next_cursor: str | None


class AnswerRequest(BoundedRequestText):
    query: str = Field(min_length=1)
    product: str | None = None
    version: str | None = None
    splunk_context: str | None = None
    stream: bool = False
    # Optional per-request temperature override (issue #596): None keeps the
    # configured Settings.llm_temperature (production default 0.2). The
    # answer eval pins 0 for comparison stability; production callers omit it.
    # Bounded like Settings.llm_temperature so client input errors 422 before
    # retrieval instead of surfacing as upstream 502s.
    temperature: float | None = Field(default=None, ge=0.0, le=2.0, allow_inf_nan=False)


class AnswerResponse(BaseModel):
    request_id: str
    answer: str
    citations: list[str]
    # Provenance (issue #269): true when every citation was mapped from bare
    # bracket markers with no explicit citation line — surfaced so clients
    # and the eval never mistake inferred provenance for grounding.
    citations_inferred: bool = False
    # Which supplied [n] prompt labels the inferred citations came from,
    # 1-based (issues #299/#364): the bool says the cites were inferred, this
    # says from where, so right-doc/wrong-index is measurable. Labels come
    # from the final evidence manifest, never the retrieval list. Empty on
    # every other path, so the schema is identical on JSON and SSE.
    inferred_indices: list[int] = Field(default_factory=list)
    script: str | None
    # Language tag of the extracted script fence (issue #336), None when
    # no script was extracted.
    script_lang: str | None = None
    # Verification state (issue #365): insufficient_evidence |
    # unverified_draft | generation_incomplete | accepted. Additive with a
    # closed default (never `accepted`): every route passes the
    # core-computed label; direct constructions stay non-accepted.
    verification_state: str = "unverified_draft"
    # True whenever a script fence was extracted (issue #365): scripts pass
    # through unvalidated, so a surfaced script is a human-review-required
    # draft, never certified-executable guidance.
    script_review_required: bool = False
    # Request-local supplied-evidence projection (issue #635): the excerpts
    # actually shipped in the final prompt, bounded; `evidence_omitted` counts
    # retrieved excerpts that did not survive packing. Additive; never the
    # retrieval list. See docs/agent.md.
    supplied_evidence: list[SuppliedExcerpt] = Field(default_factory=list)
    evidence_omitted: int = 0
    # Characters of the user's message left out of the prompt to fit the
    # model window (issue #1192): 0 when the message was sent whole. A count
    # only, never text. Clients show a fixed note when it is positive.
    message_omitted_chars: int = 0


class ChatRequest(BoundedRequestText):
    model_config = ConfigDict(extra="forbid")

    messages: list[ChatMessage] = Field(min_length=1)
    model: str | None = None
    stream: bool = False
    temperature: float | None = Field(default=None, ge=0.0, le=2.0, allow_inf_nan=False)
    max_tokens: int | None = Field(
        default=None,
        description="OpenAI-compat parameter; token limits are managed server-side by the reasoning profile.",
    )
    splunk_context: str | None = None
    product: str | None = None
    version: str | None = None
    # Optional answer depth (#1255, the Open WebUI docs Pipe's entries): one of
    # LLM_REASONING_EFFORTS, sent to the model verbatim; omitted keeps the
    # configured simple/complex effort. Same refusal as the console (#748).
    reasoning_effort: ReasoningEffort | None = None
    # Symbolic answer depth (#1289, what the docs Pipe sends): resolved from
    # LLM_REASONING_EFFORTS by Settings.reasoning_depth_effort. Exclusive with
    # reasoning_effort: both at once is the fixed invalid_request 422.
    reasoning_depth: ReasoningDepth | None = None
    # Research mode opt-in (ADR-0013 D5 / #1325; /v1/chat* only, separate from
    # reasoning_depth / reasoning_effort). An explicit null is absent; any
    # boolean while RESEARCH_MODE_ENABLED is off fails closed with 422
    # research_mode_disabled before retrieval or any model call.
    research_mode: StrictBool | None = None
    # The latest user message's validated images (#1287), split out of its
    # content parts before the text model validates; empty with
    # CHAT_IMAGES_ENABLED off, where a content list stays today's 422.
    _images: tuple[TurnImage, ...] = PrivateAttr(default=())

    @model_validator(mode="wrap")
    @classmethod
    def _split_images(cls, data: object, handler):
        normalised, images = split_chat_images(data, settings)
        model = handler(normalised)
        model._images = images
        return model

    @property
    def images(self) -> tuple[TurnImage, ...]:
        return self._images

    @model_validator(mode="after")
    def _one_effort_selector(self) -> ChatRequest:
        if self.reasoning_depth is not None and self.reasoning_effort is not None:
            raise ValueError("reasoning_depth and reasoning_effort are exclusive")
        return self


class ChatMessageResponse(BaseModel):
    role: str = "assistant"
    content: str


class ChatCompletionChoice(BaseModel):
    index: int = 0
    message: ChatMessageResponse
    finish_reason: str = "stop"


class ChatCompletionsResponse(BaseModel):
    id: str
    object: str = "chat.completion"
    created: int
    model: str
    choices: list[ChatCompletionChoice]
    usage: TokenUsage = Field(default_factory=TokenUsage)
    citations: list[str] = Field(default_factory=list)
    citations_inferred: bool = False
    inferred_indices: list[int] = Field(default_factory=list)
    # Serialized by each hit's own type: a neighbour hit (issue #1314) keeps
    # its `neighbour_of`, as the stream's `final` does; a retrieved hit's
    # keys and the schema are unchanged.
    hits: list[SerializeAsAny[SearchHit]] = Field(default_factory=list)
    # Verification state (issue #365): same vocabulary as AnswerResponse.
    verification_state: str = "unverified_draft"
    # Scripts ride chat too (issue #365): previously dropped on both chat
    # paths, now surfaced with the review-required flag, like answers.
    script: str | None = None
    script_lang: str | None = None
    script_review_required: bool = False
    # Request-local supplied-evidence projection (issue #635): the excerpts
    # actually shipped in the final prompt, bounded; `evidence_omitted` counts
    # retrieved excerpts that did not survive packing. Additive; never the
    # retrieval list. See docs/agent.md.
    supplied_evidence: list[SuppliedExcerpt] = Field(default_factory=list)
    evidence_omitted: int = 0
    # Characters of the user's message left out of the prompt to fit the
    # model window (issue #1192): 0 when the message was sent whole. A count
    # only, never text. Clients show a fixed note when it is positive.
    message_omitted_chars: int = 0


class HealthzResponse(BaseModel):
    status: str = "ok"
    qdrant: bool
    embed: bool | None = None
    # Stored-representation readiness (issue #362): compatible |
    # record_only_drift | empty (servable) vs reembed_required | legacy |
    # unknown (degraded — smoke.sh fails closed on degraded). Lifespan
    # refuses the hard cases at startup; this is the live per-scrape
    # signal for stores that change under a running agent.
    representation: str | None = None
    # Rerank-leg readiness (issue #578): `None` when rerank is disabled,
    # else whether the configured endpoint(s) answered a 1x1 score probe
    # within the TTL cache window. `false` degrades readiness.
    rerank: bool | None = None


class ErrorEnvelope(BaseModel):
    code: str
    message: str


class RequestBodyDeadline(Exception):
    """The request deadline expired while a non-chat body was still being
    read (issue #1352, D-A). Raised from the counting receive; no text."""


class RequestBodyTooLarge(Exception):
    """A body without a declared length streamed past REQUEST_MAX_BODY_BYTES
    (issue #1352). Raised from the counting receive; never carries text."""


def _too_large_body_message(limit: int) -> str:
    return f"request body exceeds the {limit}-byte limit"


# Routes whose handler takes the body budget itself, after admission, then
# reads and parses the body (issue #1352). Every other body-bearing request
# takes it in RequestBodyMiddleware before the framework reads the body.
_ADMIT_FIRST_BODY_PATHS = frozenset({"/v1/chat", "/v1/chat/completions"})
_BODYLESS_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


class _BodyGate:
    """One request's body accounting (issue #1352): its declared length (None
    when it has none, so the cap is reserved), the budget lease, taken at most
    once, and the bytes streamed so far."""

    __slots__ = ("charge", "lease", "received", "refusal")

    def __init__(self, declared: int | None, cap: int) -> None:
        self.charge = cap if declared is None else declared
        self.lease: BodyLease | None = None
        self.received = 0
        # (status, code, message, log reason) once the middleware refuses the
        # body mid-read; the framework's reaction is then replaced by it.
        self.refusal: tuple[int, str, str, str] | None = None

    async def take(self) -> None:
        """Reserve this body's bytes, waiting at most REQUEST_QUEUE_WAIT_S;
        raises AdmissionRejected(body_budget). Reads the module globals per
        request: the lifespan and tests replace them."""
        if self.lease is None:
            self.lease = await body_budget.acquire(self.charge, settings.request_queue_wait_s)

    def release(self) -> None:
        lease, self.lease = self.lease, None
        if lease is not None:
            lease.release()


def _declared_body(headers) -> tuple[bool, int | None]:
    """(has a body, declared length). HTTP/1.1 framing: a request carries a
    body only with Content-Length > 0 or Transfer-Encoding. An unparsable
    length counts as undeclared (the server has already refused it)."""
    length: int | None = None
    chunked = False
    for name, value in headers:
        if name == b"content-length":
            try:
                length = int(value)
            except ValueError:
                chunked = True
        elif name == b"transfer-encoding":
            chunked = True
    if chunked:
        return True, None
    return bool(length), length


async def _refuse_body(scope, send, status: int, code: str, message: str, reason: str,
                       headers: dict[str, str] | None = None) -> None:
    """Send a fixed envelope from the middleware (the framework never saw the
    request, or its reaction was discarded) with the one RED record. The
    connection stays open: after the response uvicorn reads and discards
    the rest of the body (h11 Data events once the response is done are
    dropped, never buffered), so a client still uploading receives the
    envelope. Closing instead would reset a socket with unread data, and
    the client would see a reset rather than the envelope (#1356 review)."""
    request = Request(scope)
    request_id = getattr(request.state, "request_id", "unknown")
    log.warning(json_log(request_id, "request_body", outcome=code, reason=reason,
                         budget_in_use=body_budget.in_use, budget_waiting=body_budget.waiting))
    _record_handler_error(request, code, body_refusal=True)
    response = JSONResponse(
        status_code=status,
        content=ErrorEnvelope(code=code, message=message).model_dump(),
        headers=headers,
    )
    await response(scope, _no_receive, send)


async def _no_receive():  # pragma: no cover - buffered responses never receive
    return {"type": "http.disconnect"}


def _body_read_until(scope) -> float | None:
    """When a non-chat body read must end (issue #1352, D-A): the request
    deadline counted from arrival, so a stalled upload cannot hold its budget
    bytes past it. The framework reads these bodies before the handler, whose
    own deadline still starts at handler entry (#374). `/v1/chat*` reads its
    body inside its handler deadline instead. None when no deadline is set."""
    if scope["path"] in _ADMIT_FIRST_BODY_PATHS or settings.request_deadline_s <= 0:
        return None
    arrived = scope.get("state", {}).get("started", time.monotonic())
    return arrived + settings.request_deadline_s


class RequestBodyMiddleware:
    """Bound request-body memory before any parse (issue #1352).

    - A declared length above REQUEST_MAX_BODY_BYTES is refused before the
      app runs; a body without one is counted as it streams and refused once
      it passes the cap (fixed 413 `invalid_request`, never a parse).
    - Every body takes its bytes from the per-replica budget before its first
      read and holds them until the response ends (SSE: the stream closes).
      A request that cannot get them waits without reading (uvicorn stops
      reading the socket at its 64 KiB buffer) for at most
      REQUEST_QUEUE_WAIT_S, then gets the fixed 503 `overloaded`.
    - `/v1/chat*` takes the budget in its handler after admission, so the
      admission queue keeps its immediate refusals; its receive still
      counts and takes the budget if nothing did. Its read runs inside the
      handler's request deadline.
    - Other routes' body reads end at the request deadline counted from
      arrival (when one is set): a stalled upload gets the fixed 504
      `deadline_exceeded` and returns its bytes.
    Requests without a body (probes, GETs) pass straight through. Pure ASGI:
    send is awaited directly, with no body queue (see RequestIdentityMiddleware).
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] in _BODYLESS_METHODS:
            await self.app(scope, receive, send)
            return
        has_body, declared = _declared_body(scope["headers"])
        if not has_body:
            await self.app(scope, receive, send)
            return
        cap = settings.request_max_body_bytes
        too_large = (413, "invalid_request", _too_large_body_message(cap), "too_large")
        if declared is not None and declared > cap:
            await _refuse_body(scope, send, *too_large)
            return
        gate = _BodyGate(declared, cap)
        scope.setdefault("state", {})["body_gate"] = gate
        try:
            if scope["path"] not in _ADMIT_FIRST_BODY_PATHS:
                try:
                    await gate.take()
                except AdmissionRejected:
                    await _refuse_body(scope, send, 503, "overloaded", _OVERLOADED,
                                       "body_budget", {"Retry-After": "1"})
                    return
            started = False
            read_until = _body_read_until(scope)

            body_done = False

            async def counted_receive():
                nonlocal body_done
                await gate.take()
                if read_until is None or body_done:
                    # After the last body message a receive only waits for
                    # the disconnect (streaming responses): never bounded.
                    message = await receive()
                else:
                    try:
                        message = await asyncio.wait_for(receive(), max(read_until - time.monotonic(), 0.0))
                    except TimeoutError:
                        gate.refusal = (504, "deadline_exceeded", _DEADLINE_EXCEEDED, "body_deadline")
                        raise RequestBodyDeadline from None
                if message["type"] == "http.request":
                    gate.received += len(message.get("body", b""))
                    if gate.received > gate.charge:
                        gate.refusal = too_large
                        raise RequestBodyTooLarge
                    body_done = not message.get("more_body", False)
                return message

            async def guarded_send(message):
                nonlocal started
                if gate.refusal is not None and not started:
                    return  # the framework's reaction to the refusal is replaced below
                if message["type"] == "http.response.start":
                    started = True
                await send(message)

            await self.app(scope, counted_receive, guarded_send)
            if gate.refusal is not None and not started:
                await _refuse_body(scope, send, *gate.refusal)
        finally:
            gate.release()


class RequestIdentityMiddleware:
    """Attach correlation state without interposing a response-body queue.
    The stream lifetime owner must await the actual ASGI send for its deadline
    and cleanup to include receiver backpressure."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            state = scope.setdefault("state", {})
            state["request_id"] = uuid.uuid4().hex[:12]
            state["started"] = time.monotonic()
        await self.app(scope, receive, send)


# Order: identity is outermost (added last), so the body middleware's refusals
# carry the request id and arrival time.
app.add_middleware(RequestBodyMiddleware)
app.add_middleware(RequestIdentityMiddleware)


_framework_openapi = app.openapi


def _openapi_with_chat_body() -> dict:
    """The framework schema plus the /v1/chat* request body: those handlers
    read and validate `ChatRequest` themselves after admission (issue
    #1352), so the framework no longer sees a body parameter. The body, its
    schemas and the 422 response come from FastAPI's own generator (a probe
    app with `ChatRequest` as a body parameter), so the published document
    is exactly what a body parameter produces."""
    if app.openapi_schema is not None:
        return app.openapi_schema
    spec = _framework_openapi()
    probe = FastAPI()

    @probe.post("/chat")
    async def _probe_chat(req: ChatRequest) -> None:  # pragma: no cover - schema only
        return None

    probe_spec = probe.openapi()
    probe_operation = probe_spec["paths"]["/chat"]["post"]
    spec.setdefault("components", {}).setdefault("schemas", {}).update(probe_spec["components"]["schemas"])
    for path in _ADMIT_FIRST_BODY_PATHS:
        operation = spec["paths"][path]["post"]
        operation["requestBody"] = copy.deepcopy(probe_operation["requestBody"])
        operation["responses"].setdefault("422", copy.deepcopy(probe_operation["responses"]["422"]))
    return spec


app.openapi = _openapi_with_chat_body  # type: ignore[method-assign]


def _record_handler_error(request: Request, code: str, *, body_refusal: bool = False) -> None:
    """RED outcome for every error-handler response. One helper serves all
    six handlers so a new error shape cannot forget its series; non-product
    paths (scrapes, probes, unknown routes) map to no endpoint and are
    skipped. query_class is unknown here by construction — the handlers run
    for requests whose retrieval leg may never have started. Skipped when
    the endpoint already recorded a richer series (kind/hits known) before
    raising — each request counts exactly once."""
    if getattr(request.state, "red_recorded", False):
        return
    # A body refused mid-read (#1352): the framework's reaction is replaced
    # by the middleware's envelope, which is the one recorded.
    gate = getattr(request.state, "body_gate", None)
    if gate is not None and gate.refusal is not None and not body_refusal:
        return
    # getattr, not attribute access: the handler also serves synthetic
    # requests (tests) that carry no URL — telemetry degrades to skipping.
    url = getattr(request, "url", None)
    path = getattr(url, "path", "") if url is not None else ""
    endpoint = endpoint_for_path(path)
    if endpoint is None or (endpoint == "console" and not settings.ui_enabled):
        return
    started = getattr(request.state, "started", None)
    elapsed = time.monotonic() - started if started is not None else 0.0
    request.state.red_recorded = True
    record_request(endpoint, code, elapsed_s=elapsed)


def _record_endpoint(
    request: Request,
    endpoint: str,
    outcome: str,
    started: float,
    *,
    query_class: str = "unknown",
    hits: int | None = None,
    ttft_ms: int | None = None,
    llm_model: str | None = None,
    verification_state: str | None = None,
) -> None:
    """RED record for endpoint-leg outcomes (success and raised errors).
    Marks the request so the error handler does not double-count the
    AppError that follows a recorded raise."""
    if getattr(request.state, "red_recorded", False):
        return
    request.state.red_recorded = True
    record_request(
        endpoint,
        outcome,
        query_class=query_class,
        elapsed_s=time.monotonic() - started,
        hits=hits,
        ttft_ms=ttft_ms,
        llm_model=llm_model,
        verification_state=verification_state,
    )


@app.exception_handler(AppError)
async def app_error_handler(request: Request, exc: AppError) -> JSONResponse:
    _record_handler_error(request, exc.code)
    return JSONResponse(
        status_code=exc.status,
        content=ErrorEnvelope(code=exc.code, message=exc.message).model_dump(),
        headers=exc.headers,
    )


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    # Fixed message on purpose: nothing in src/ raises HTTPException, this
    # only fires from framework internals, and exc.detail must never reach a
    # client body (the "no internals" rule is structural, not incidental).
    if exc.status_code == 400:
        # Starlette's body-parse failure (invalid UTF-8, issue #1031): the
        # same fixed envelope as every other malformed body, never `detail`.
        _record_handler_error(request, "invalid_request")
        return JSONResponse(
            status_code=422,
            content=ErrorEnvelope(
                code="invalid_request", message="request body failed validation"
            ).model_dump(),
        )
    _record_handler_error(request, "http_error")
    return JSONResponse(
        status_code=exc.status_code,
        content=ErrorEnvelope(code="http_error", message="request failed").model_dump(),
    )


def _validation_refusal(errors) -> tuple[str, str]:
    """(code, message) of a body-validation failure. The request-size guard
    states its limit (issue #1192): the configured number only, read off the
    typed refusal, never any input text. A refused pasted image (#1287) has
    its own stable code and fixed per-reason text, which states only the
    configured limit. Shared by the framework's handler and /v1/chat*, which
    validates its own body after admission (#1352)."""
    for error in errors:
        cause = (error.get("ctx") or {}).get("error")
        if isinstance(cause, RequestTooLarge):
            return "invalid_request", too_large_message(cause.limit)
        if isinstance(cause, UnsupportedImage):
            return UNSUPPORTED_IMAGE_CODE, cause.message
    return "invalid_request", "request body failed validation"


@app.exception_handler(RequestValidationError)
async def validation_error_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    code, message = _validation_refusal(exc.errors())
    _record_handler_error(request, code)
    return JSONResponse(
        status_code=422,
        content=ErrorEnvelope(code=code, message=message).model_dump(),
    )


@app.exception_handler(Exception)
async def unhandled_error_handler(request: Request, exc: Exception) -> JSONResponse:
    # Full trace stays in server logs; the client never sees internals.
    _record_handler_error(request, "internal")
    span = trace.get_current_span()
    if span is not None and span.is_recording():
        _span_error(span, exc)
    request_id = getattr(request.state, "request_id", "unknown")
    if not getattr(request.state, "failure_logged", False):
        log.exception(json_log(request_id, "unhandled", error=error_type(exc)))
    return JSONResponse(
        status_code=500,
        content=ErrorEnvelope(code="internal", message="internal error").model_dump(),
    )


# Router-level 404/405 raise Starlette's HTTPException, which the FastAPI
# subclass handler does not cover — key these by status code.
@app.exception_handler(404)
async def not_found_handler(request: Request, _exc: Exception) -> JSONResponse:
    _record_handler_error(request, "not_found")
    return JSONResponse(
        status_code=404, content=ErrorEnvelope(code="not_found", message="not found").model_dump()
    )


@app.exception_handler(405)
async def method_not_allowed_handler(request: Request, _exc: Exception) -> JSONResponse:
    _record_handler_error(request, "method_not_allowed")
    return JSONResponse(
        status_code=405,
        content=ErrorEnvelope(code="method_not_allowed", message="method not allowed").model_dump(),
    )


@app.get("/metrics")
async def metrics() -> Response:
    """Prometheus text exposition for UWM scrapes (issue #187). Opt-in via
    Settings.metrics_enabled — disabled serves the stable 404 envelope, so
    scanners learn nothing about the process. Scrape failures are a fixed
    503; upstream text never reaches the client body. No trace span: scrapes
    must not pollute request traces."""
    if not settings.metrics_enabled:
        raise AppError(404, "not_found", "not found")
    try:
        from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

        body = generate_latest()
    except Exception as exc:
        log.warning(json_log("metrics", "scrape_failed", error=error_type(exc)))
        raise AppError(503, "metrics_unavailable", "metrics are not available") from exc
    return Response(content=body, media_type=CONTENT_TYPE_LATEST)


async def probe_rerank_health() -> bool:
    """Rerank-leg readiness (issue #578). The probe is the startup 1x1 score
    ping (`probe_reranker`, so endpoint order and fallback are the serving
    ones), run off the event loop and bounded by `health_rerank_timeout_s`.
    Both outcomes are cached for `health_rerank_ttl_s`: a kubelet tick must
    not become a GPU request, and one slow answer is cached as down only for
    that window. Only the error type is logged, never upstream text."""
    global rerank_health
    now = time.monotonic()
    cached = rerank_health
    if cached is not None and now - cached[0] < settings.health_rerank_ttl_s:
        return cached[1]
    assert reranker is not None
    try:
        error = await asyncio.wait_for(
            asyncio.to_thread(probe_reranker, reranker), settings.health_rerank_timeout_s
        )
    except Exception as exc:  # noqa: BLE001 — TimeoutError included
        error = type(exc).__name__
        log.warning(json_log("healthz", "health", rerank_error=error))
    else:
        if error is not None:
            # probe_reranker returns "<ExcType>: <text>"; the text is upstream.
            log.warning(json_log("healthz", "health", rerank_error=error.split(":", 1)[0][:60]))
    rerank_health = (time.monotonic(), error is None)
    return error is None


async def evaluate_healthz() -> tuple[HealthzResponse, int]:
    """Readiness evaluation shared by GET /healthz and the console badge:
    returns (body, HTTP status). A degraded body is an HTTP failure (issue
    #391 F3) — Kubernetes HTTP probes treat 200-399 as success, so the
    previous degraded-but-200 label never made a pod unready. `empty` stays
    ready on purpose: the deploy -> ingest sequence waits for the agent
    before any data exists, and requests are still refused by the serving
    gate while empty (bootstrap must not deadlock)."""
    qdrant_ok = False
    embed_ok: bool | None = None
    try:
        base = settings.qdrant_url.rstrip("/")
        # The pooled async client from lifespan only — no sync-call fallback.
        # A blocking GET on the event loop would stall every in-flight
        # request; if the pool is missing that is a startup bug, not
        # something to paper over (review S2). The shared pool keeps the 5 s
        # default expiry, so this probe never leaves a Qdrant connection idle
        # in it: each scrape opens its own and closes it (#1128).
        resp = await http.get(
            f"{base}/readyz",
            timeout=settings.health_qdrant_timeout_s,
            headers={"Connection": "close"},
        )
        qdrant_ok = resp.status_code == 200 and resp.text.strip().lower() == "all shards are ready"
        if not qdrant_ok:
            # Upstream response bodies stay out of logs and client bodies
            # alike (issue #529 OBS-1A); the status code is the diagnosis.
            log.warning(json_log("healthz", "health", qdrant_status=resp.status_code))
    except Exception as exc:
        log.warning(json_log("healthz", "health", error=error_type(exc)))
        raise AppError(503, "qdrant_unready", "qdrant is not ready") from exc

    if settings.embed_base_url and settings.embed_model:
        try:
            resp = await http.post(
                f"{settings.embed_base_url.rstrip('/')}/embeddings",
                json={"model": settings.embed_model, "input": ["ping"]},
                timeout=settings.health_embed_timeout_s,
                headers=bearer_auth_headers(settings.embed_api_key),
            )
            embed_ok = resp.status_code == 200
        except Exception as exc:  # noqa: BLE001
            embed_ok = False
            log.warning(json_log("healthz", "health", embed_error=error_type(exc)))

    # Readiness is the live, uncached evaluation (F4): probe scrapes must see
    # an alias rollback or a degraded contract immediately, not a cached
    # generation. Request paths keep the TTL cache for cost.
    representation = "unknown"
    try:
        assert serving_gate is not None, "lifespan must initialize the serving gate"
        generation = await serving_gate.generation(
            qdrant, settings, extraction_rules_version(), fresh=True
        )
        representation = generation.outcome
    except Exception as exc:  # noqa: BLE001 — exotic doubles report unknown
        log.warning(json_log("healthz", "health", representation_error=type(exc).__name__))

    # Rerank fails search closed on exhaustion, so an enabled-but-down leg
    # makes the pod unready even though identifier lookups (which bypass
    # rerank) would still serve; disabled leaves readiness untouched.
    rerank_ok: bool | None = None
    if settings.rerank_enabled and reranker is not None:
        rerank_ok = await probe_rerank_health()

    representation_ok = representation in ("compatible", "record_only_drift", "empty")
    status = (
        "ok"
        if qdrant_ok and embed_ok is not False and representation_ok and rerank_ok is not False
        else "degraded"
    )
    return (
        HealthzResponse(
            status=status,
            qdrant=qdrant_ok,
            embed=embed_ok,
            representation=representation,
            rerank=rerank_ok,
        ),
        200 if status == "ok" else 503,
    )


@app.get("/healthz", response_model=HealthzResponse)
async def healthz(response: Response) -> HealthzResponse:
    body, code = await evaluate_healthz()
    response.status_code = code
    return body


@app.get("/livez")
async def livez() -> dict[str, str]:
    """Process liveness (issue #391 F3): always 200 while the event loop is
    serving. Data-serving readiness lives in /healthz — a non-servable
    generation must never restart an otherwise healthy process, so the
    livenessProbe points here and the readinessProbe at /healthz."""
    return {"status": "alive"}


@app.post("/v1/search", response_model=SearchResponse)
async def v1_search(request: Request, req: SearchRequest, response: Response) -> SearchResponse:
    request_id = request.state.request_id
    started = time.monotonic()
    # One SERVER span per request (issue #529 OBS-1B §4.3): created before
    # the fail-fast gates so length rejections and serving refusals are
    # covered by the same trace as admitted work.
    root_span = start_span(
        tracer,
        "v1.search",
        context=parent_context(request.headers),
        kind=SpanKind.SERVER,
        attributes={"http.request_id": request_id, "rag.limit": req.limit},
    )
    with _request_span(request, root_span, "search", started) as owner:
        await _admit(owner)
        return await _within_deadline(owner, _search_response(req, response, owner))


async def _search_response(req, response, owner):
    request = owner.request
    root_span = owner.span
    request_id = request.state.request_id
    started = owner.started
    _require_query_length(request_id, req.query)
    # Gate before any retrieval work (issue #391 F3/F4): 503 when the
    # resolved generation is not validated; otherwise bind to its physical.
    rsc = resources()
    generation = await serving_generation()
    bound = bound_settings(generation)
    with use_span(root_span, end_on_exit=False):
        try:
            found = await rsc.retrieve(
                req.query, product=req.product, version=req.version,
                settings=bound, limit=req.limit,
            )
            hits, kind, timings = found.hits, found.kind, found.timings
        except Exception as exc:
            refused = _embed_input_refusal(owner, "search", exc)
            if refused is not None:
                raise refused from exc
            _span_error(root_span, exc)
            _record_endpoint(request, "search", "upstream_error", started)
            log.error(json_log(request_id, "search", error=error_type(exc)))
            raise AppError(502, "upstream_error", "retrieval failed") from exc
        root_span.set_attributes({"rag.query_kind": kind, "rag.hits": len(hits)})
        log.info(
            json_log(
                request_id,
                "search",
                query_kind=kind,
                hits=len(hits),
                embed_ms=timings.get("embed_ms"),
                qdrant_ms=timings.get("qdrant_ms"),
                rerank_ms=timings.get("rerank_ms"),
                elapsed_ms=int((time.monotonic() - started) * 1000),
            )
        )
    timing_parts = _timing_parts(timings)
    if timing_parts:
        response.headers["Server-Timing"] = ", ".join(timing_parts)
    references = await _mint_references(request_id, generation, hits)
    _record_endpoint(request, "search", "ok", started, query_class=kind, hits=len(hits))
    return SearchResponse(
        request_id=request_id,
        query_kind=kind,
        hits=[
            EvidenceSearchHit(**hit.model_dump(), reference=references.get(hit.chunk_id))
            for hit in hits
        ],
    )


def evidence_service() -> EvidenceService:
    """The shared exact-evidence service over the module's read-only client,
    built at call time so tests and the lifespan swap seams the same way as
    core_deps()."""
    return EvidenceService(qdrant, settings, evidence_access)


async def _mint_references(
    request_id: str, generation: ServingGeneration, hits: list[SearchHit]
) -> dict[str, str]:
    """Best-effort exact-read references for the hits just served from the
    validated generation. A fault here costs the references, never the
    search: the response then carries `reference: null` and the log the
    error type only."""
    try:
        return await evidence_service().mint_references(generation, [h.chunk_id for h in hits])
    except Exception as exc:  # noqa: BLE001
        log.warning(json_log(request_id, "evidence_mint", error=error_type(exc)))
        return {}


@app.get("/v1/evidence/{reference}", response_model=EvidenceResponse)
async def v1_evidence(
    request: Request,
    reference: str,
    max_bytes: int | None = Query(default=None, ge=1, le=1048576),
    product: str | None = None,
    version: str | None = None,
) -> EvidenceResponse:
    """Exact stored evidence for one cited chunk: no model, embed, rerank or
    search call; read-only storage access (docs/evidence-contract.md)."""
    request_id = request.state.request_id
    started = time.monotonic()
    root_span = start_span(
        tracer,
        "v1.evidence",
        context=parent_context(request.headers),
        kind=SpanKind.SERVER,
        attributes={"http.request_id": request_id},
    )
    with _request_span(request, root_span, "evidence", started) as owner:
        await _admit(owner)
        return await _within_deadline(
            owner, _evidence_response(owner, reference, max_bytes, product, version)
        )


async def _evidence_response(owner, reference, max_bytes, product, version):
    request = owner.request
    request_id, started = owner.request.state.request_id, owner.started
    try:
        evidence = await evidence_service().read_evidence(
            TrustedCaller(), reference, max_bytes=max_bytes, product=product, version=version,
        )
    except EvidenceFailure as exc:
        status, code, message = PUBLIC_FAILURES[exc.kind]
        log.warning(json_log(request_id, "evidence", outcome=code, reason=exc.reason))
        _record_endpoint(request, "evidence", code, started)
        raise AppError(status, code, message) from exc
    log.info(json_log(request_id, "evidence", outcome="ok", text_bytes=evidence.text_bytes))
    _record_endpoint(request, "evidence", "ok", started)
    return EvidenceResponse(
        request_id=request_id,
        reference=evidence.reference,
        digest=evidence.digest,
        completeness="complete",
        build_id=evidence.build_id,
        chunk_id=evidence.chunk_id,
        generation_fingerprint=evidence.generation_fingerprint,
        source_revision=evidence.source_revision,
        source_sha256=evidence.source_sha256,
        doc_id=evidence.doc_id,
        title=evidence.title,
        product=evidence.product,
        version=evidence.version,
        heading=evidence.heading_path,
        chunk_type=evidence.chunk_type,
        text=evidence.text,
        text_bytes=evidence.text_bytes,
        atomic_spans=None
        if evidence.atomic_spans is None
        else [AtomicSpan(start=a, end=b) for a, b in evidence.atomic_spans],
        location=EvidenceLocation(
            physical_page_start=evidence.physical_page_start,
            physical_page_end=evidence.physical_page_end,
            printed_label=evidence.printed_label,
        ),
    )

@app.get("/v1/sources", response_model=SourcesResponse)
async def v1_sources(
    request: Request,
    limit: int = Query(default=50, ge=1, le=SOURCES_LIMIT_MAX),
    cursor: str | None = Query(default=None, max_length=64),
    product: str | None = None,
    version: str | None = None,
) -> SourcesResponse:
    """Sources of the served build from its publish-time catalog: metadata
    only, no model, embed, rerank or search call; read-only storage access
    (docs/evidence-contract.md, Sources)."""
    request_id = request.state.request_id
    started = time.monotonic()
    root_span = start_span(
        tracer,
        "v1.sources",
        context=parent_context(request.headers),
        kind=SpanKind.SERVER,
        attributes={"http.request_id": request_id},
    )
    with _request_span(request, root_span, "sources", started) as owner:
        await _admit(owner)
        return await _within_deadline(
            owner, _sources_response(owner, limit, cursor, product, version)
        )


async def _sources_response(owner, limit, cursor, product, version):
    request = owner.request
    request_id, started = request.state.request_id, owner.started
    # The first page lists the build the serving gate validated; a cursor
    # page never consults the serving alias (the cursor pins its build).
    served = None
    if cursor is None:
        generation = await serving_generation()
        if generation.binding is None:  # servable generations are bound; never guess
            raise AppError(503, "representation_unavailable", _REPRESENTATION_UNAVAILABLE)
        served = generation.binding.build_id
    try:
        page = await evidence_service().list_sources(
            TrustedCaller(), limit=limit, cursor=cursor, served_build=served,
            product=product, version=version,
        )
    except EvidenceFailure as exc:
        status, code, message = SOURCES_PUBLIC_FAILURES[exc.kind]
        log.warning(json_log(request_id, "sources", outcome=code, reason=exc.reason))
        _record_endpoint(request, "sources", code, started)
        raise AppError(status, code, message) from exc
    log.info(json_log(request_id, "sources", outcome="ok", sources=len(page.sources),
                      more=page.next_cursor is not None))
    _record_endpoint(request, "sources", "ok", started)
    return SourcesResponse(
        request_id=request_id,
        build_id=page.build_id,
        sources=[SourceItem.model_validate(entry.wire()) for entry in page.sources],
        next_cursor=page.next_cursor,
    )

# Orchestration shared by /v1/answer and /v1/chat (issue #583). Each helper
# owns one step both routes perform identically; the endpoint label and the
# log action names are the only per-route parameters, so a gate, terminal
# frame or observation cannot be fixed on one route and forgotten on the
# other. Step order inside the routes is unchanged.


def _require_reasoning_model(request_id: str, action: str) -> None:
    """Fail fast before any retrieval: the reasoning model (and its endpoint)
    must be configured; nothing else is callable. Config errors get a fixed
    client message; the exception text stays in the log. The error handler
    records the single terminal observation."""
    try:
        assert_reasoning_model(settings)
    except RuntimeError as exc:
        log.warning(json_log(request_id, action, error=error_type(exc)))
        raise AppError(503, "not_configured", "reasoning model is not configured") from exc


def require_offered_effort(effort: ReasoningEffort | None) -> None:
    """Refuse an effort the served template does not accept (#748) before
    any retrieval or model call, so it is never reported as a model outage.
    Shared by /v1/chat* (#1255) and the console routes."""
    if effort is not None and effort not in settings.reasoning_efforts():
        raise AppError(
            422, "unsupported_reasoning_effort", "the reasoning effort is not offered by this deployment"
        )


def require_research_mode(requested: bool | None) -> None:
    """Refuse a /v1/chat* request carrying `research_mode` while
    RESEARCH_MODE_ENABLED is off (ADR-0013 D5 / #1325) before retrieval or
    any model call — never a silent ordinary answer."""
    if requested is not None and not settings.research_mode_enabled:
        raise AppError(
            422, "research_mode_disabled", "research mode is not enabled on this deployment"
        )


def _embed_input_refusal(owner: _RequestSpan, endpoint: str, exc: Exception) -> AppError | None:
    """The embedder refused an over-bound input before calling the model
    (issue #374): a request-body fault, not an upstream one — the same fixed
    422 as the early query-path check. None for any other exception."""
    if not isinstance(exc, EmbedInputTooLarge):
        return None
    _record_endpoint(owner.request, endpoint, "invalid_request", owner.started)
    log.warning(
        json_log(
            owner.request.state.request_id,
            endpoint,
            error=error_type(exc),
            limit=exc.limit,
            largest=exc.largest,
        )
    )
    return AppError(422, "invalid_request", "request body failed validation")


def _retrieval_failed(owner: _RequestSpan, endpoint: str, action: str, exc: Exception) -> AppError:
    """Terminal observation for a failed retrieval leg: the same fault maps to
    the same code+message on every endpoint ("retrieval failed", as on
    /v1/search). The caller raises the returned error from `exc`."""
    refused = _embed_input_refusal(owner, endpoint, exc)
    if refused is not None:
        return refused
    _span_error(owner.span, exc)
    _record_endpoint(owner.request, endpoint, "upstream_error", owner.started)
    log.error(json_log(owner.request.state.request_id, action, error=error_type(exc)))
    return AppError(502, "upstream_error", "retrieval failed")


def _set_server_timing(headers, timings: dict, **llm_legs: int | None) -> None:
    """Server-Timing on a response or SSE header mapping, when any leg ran."""
    parts = _timing_parts(timings, **llm_legs)
    if parts:
        headers["Server-Timing"] = ", ".join(parts)


async def _execute_core_or_raise(
    core_input: AnswerCoreInput,
    deps: AnswerCoreDeps,
    owner: _RequestSpan,
    endpoint: str,
    action: str,
    kind: str,
    hit_count: int,
):
    """Run the shared core for a JSON response. A model failure maps to
    "answer failed" (never a retrieval code); an irreducible prompt-budget
    overflow maps to the explicit 422 budget contract (issue #368) — never
    silent, never a model call; a prompt-build failure stays an internal 500."""
    root_span = owner.span
    request_id = owner.request.state.request_id
    try:
        return await execute_answer_core(core_input, deps, parent_span=root_span)
    except PromptBudgetExceeded as exc:
        _span_error(root_span, exc)
        with use_span(root_span, end_on_exit=False):
            log.warning(json_log(request_id, action, error=error_type(exc)))
        _record_endpoint(
            owner.request,
            endpoint,
            "prompt_budget_exceeded",
            owner.started,
            query_class=kind,
            hits=hit_count,
        )
        raise AppError(
            422, "prompt_budget_exceeded", "prompt exceeds the model token budget"
        ) from exc
    except LLMChatError as exc:
        timed_out = is_model_timeout(exc.original)
        _span_error(root_span, exc.original)
        with use_span(root_span, end_on_exit=False):
            (log.warning if timed_out else log.error)(
                json_log(request_id, action, error=error_type(exc))
            )
        _record_endpoint(
            owner.request,
            endpoint,
            "model_timeout" if timed_out else "upstream_error",
            owner.started,
            query_class=kind,
            hits=hit_count,
        )
        if timed_out:
            raise AppError(504, MODEL_TIMEOUT_CODE, MODEL_TIMEOUT_MESSAGE) from exc
        raise AppError(502, "upstream_error", "answer failed") from exc


def _answer_metadata(output: AnswerCoreOutput, *, hits: list | None = None) -> dict:
    """Shared JSON/chat-final fields, preserving the no-evidence defaults."""
    has_hits = bool(output.hits)
    return {
        "citations": output.citations if has_hits else [],
        "citations_inferred": output.citations_inferred if has_hits else False,
        "inferred_indices": output.inferred_indices if has_hits else [],
        **({"hits": hits} if hits is not None else {}),
        "verification_state": output.verification_state,
        "script": output.script if has_hits else None,
        "script_lang": output.script_lang if has_hits else None,
        "script_review_required": output.script_review_required,
        "supplied_evidence": [e.model_dump() for e in output.supplied] if has_hits else [],
        "evidence_omitted": len(output.evidence.omitted_indices) if has_hits else 0,
        "message_omitted_chars": output.message_omitted_chars if has_hits else 0,
    }


def _record_no_hits(
    owner: _RequestSpan, endpoint: str, kind: str, output: AnswerCoreOutput
) -> None:
    """RED record of the no-evidence terminal (nothing was retrieved)."""
    _record_endpoint(
        owner.request,
        endpoint,
        "ok",
        owner.started,
        query_class=kind,
        hits=0,
        verification_state=output.verification_state,
    )


def _record_answered(
    owner: _RequestSpan, endpoint: str, kind: str, output: AnswerCoreOutput, llm_model: str
) -> None:
    """RED record of a successfully finalized answer."""
    _record_endpoint(
        owner.request,
        endpoint,
        "ok",
        owner.started,
        query_class=kind,
        hits=len(output.hits),
        ttft_ms=output.ttft_ms,
        llm_model=llm_model,
        verification_state=output.verification_state,
    )


def _record_stream_failure(
    owner: _RequestSpan, endpoint: str, action: str, kind: str, hit_count: int, exc: Exception
) -> None:
    """Terminal observation of a stream that failed after headers were sent.
    The wire frame is the caller's (it is the only per-route part): the
    fault is labeled budget for a pre-token prompt-budget overflow, else
    upstream. Truncation observability: the partial prefix already went out
    as token events, so the answer_alert carries the fixed reason label
    only — never response text or the exception body."""
    request_id = owner.request.state.request_id
    _span_error(owner.span, exc)
    budget = isinstance(exc, PromptBudgetExceeded)
    expired = isinstance(exc, RequestDeadlineExceeded)
    timed_out = is_model_timeout(exc)
    if expired:
        owner.deadline_failed()
    if isinstance(exc, TruncatedStreamError):
        log.warning(
            json_log(
                request_id,
                "answer_alert",
                alert="stream_truncated",
                detail=truncation_alert_detail(exc),
            )
        )
    _record_endpoint(
        owner.request,
        endpoint,
        "prompt_budget_exceeded"
        if budget
        else "deadline_exceeded"
        if expired
        else "model_timeout"
        if timed_out
        else "upstream_error",
        owner.started,
        query_class=kind,
        hits=hit_count,
        verification_state="generation_incomplete",
    )
    (log.warning if budget or expired or timed_out else log.error)(
        json_log(request_id, action, error=error_type(exc))
    )


def stream_error_fields(exc: BaseException) -> tuple[str, str]:
    """Fixed (code, message) of a stream's terminal error frame: a model wait
    that expired is `model_timeout` (issue #868); every other fault keeps the
    generic stream failure. Never derived from exception text."""
    if is_model_timeout(exc):
        return MODEL_TIMEOUT_CODE, MODEL_TIMEOUT_MESSAGE
    return SSE_ERROR_CODE, SSE_ERROR_MESSAGE


async def _stream_answer_core(
    core_input: AnswerCoreInput,
    deps: AnswerCoreDeps,
    owner: _RequestSpan,
    *,
    endpoint: str,
    action: str,
    kind: str,
    hit_count: int,
    token_frame: Callable[[str], str],
    final_frames: Callable[[AnswerCoreOutput], Iterator[str]],
    error_frames: Callable[[str, str], Iterable[str]],
) -> AsyncIterator[str]:
    """The one SSE generator behind /v1/answer and /v1/chat. The route
    supplies only the wire mapping (token frame, the final frames with their
    side effects, the terminal error frames); the core loop, the terminal
    failure observation and the core close are shared.

    A final or error frame is terminal. If the generator is closed before
    one is produced, the client saw only provisional tokens: the root-span
    owner records the abort as generation_incomplete (issue #365). A handled
    error counts as terminal — its frame already carries the incomplete
    state."""
    core_events = execute_answer_core_stream(core_input, deps, parent_span=owner.span)
    bounded = _deadline_iter(owner, core_events)
    try:
        async for item in bounded:
            if item["type"] == "token":
                delta = item["delta"]
                if delta:
                    yield token_frame(delta)
            elif item["type"] == "final":
                for frame in final_frames(item["output"]):
                    yield frame
    except Exception as exc:  # noqa: BLE001 — streaming SSE generator traps upstream error
        _record_stream_failure(owner, endpoint, action, kind, hit_count, exc)
        for frame in error_frames(*stream_error_fields(exc)):
            yield frame
    finally:
        await bounded.aclose()
        await core_events.aclose()


def _answer_final_frames(
    owner: _RequestSpan, kind: str, timings: dict, llm_model: str, output: AnswerCoreOutput
) -> Iterator[str]:
    """The `final` frame of an answer stream, with its terminal side effects
    (log, span attributes, RED record) performed in their fixed order."""
    root_span = owner.span
    request_id = owner.request.state.request_id
    if not output.hits:
        root_span.set_attributes({"rag.query_kind": kind, "rag.hits": 0})
        _record_no_hits(owner, "answer", kind, output)
        log.info(
            json_log(
                request_id, "answer", query_kind=kind, hits=0, rerank_ms=timings.get("rerank_ms")
            )
        )
        _record_feedback(owner.request, "answer_stream", output,
                         _output_log_fields(output, kind, timings, owner.started, stream=True))
        yield format_sse_event(
            "final",
            empty_final_payload(
                request_id,
                output.answer,
                kind,
                verification_state=output.verification_state,
                script_review_required=output.script_review_required,
            ),
        )
        return

    _alert_finish_reason_non_stop(request_id, output.finish_reason)

    fields = _output_log_fields(output, kind, timings, owner.started, stream=True)
    log.info(json_log(request_id, "answer", **fields))
    _record_feedback(owner.request, "answer_stream", output, fields)

    final = {**output_final_payload(request_id, output, kind),
             **_zos_fields(owner.request, output)}
    root_span.set_attributes(
        _answer_span_attrs(
            kind,
            output.hits,
            len(output.citations),
            output.script is not None,
            evidence=output.evidence.supplied_count,
        )
    )
    _record_answered(owner, "answer", kind, output, llm_model)
    yield format_sse_event("final", final)


@app.post("/v1/answer", response_model=None)
async def v1_answer(
    request: Request,
    req: AnswerRequest,
    response: Response,
    stream: bool | None = Query(default=None),
) -> Response | AnswerResponse:
    request_id = request.state.request_id
    started = time.monotonic()
    is_stream = stream if stream is not None else req.stream
    # One SERVER span per request (issue #83, #529 OBS-1B §4.3): the root
    # span starts before the cheap fail-fast gates and lives until the
    # response body is produced, so early rejections share the admitted
    # trace. For SSE it is ended inside the generator so the LLM stage (the
    # longest leg) is a child of the same trace, not a detached one.
    root_span = start_span(
        tracer,
        "v1.answer",
        context=parent_context(request.headers),
        kind=SpanKind.SERVER,
        attributes={"http.request_id": request_id, "rag.stream": is_stream},
    )
    with _request_span(request, root_span, "answer", started) as owner:
        await _admit(owner)
        return await _within_deadline(owner, _answer_response(req, response, is_stream, owner))


async def _answer_response(req, response, is_stream, owner):
    request = owner.request
    root_span = owner.span
    request_id = request.state.request_id
    started = owner.started
    _require_message(request_id, req.query, req.splunk_context, req.product, req.version)
    _require_reasoning_model(request_id, "answer")
    # Serving gate before retrieval and before the root stream opens (issue
    # #391 F3/F4): the request binds to the validated physical generation.
    rsc = resources()
    bound = await serving_settings()
    llm_model = settings.require_reasoning_model()

    # Retrieval and LLM legs are guarded separately: the same fault must map
    # to the same code+message on every endpoint — a retrieval failure reads
    # "retrieval failed" here exactly as it does on /v1/search, and a model or
    # parse failure must not be mislabeled as a retrieval fault (AGENTS rule 2).
    deps = replace(core_deps(rsc), settings=bound)
    try:
        # retrieve.* stage spans must land under this request's trace, so the
        # root is made current for the retrieval leg (the root span itself is
        # not created "as current" — the SSE generator outlives this block).
        with use_span(root_span, end_on_exit=False):
            # One literal search of the derived retrieval query, then the
            # answer-path stage owner (candidate selection, #1309; off = this
            # one retrieval, unchanged).
            found = await retrieve_for_answer(
                SearchPlan("literal", derive_retrieval_query(req.query, bound)),
                AnswerCoreInput(query=req.query, product=req.product, version=req.version),
                deps, root_span,
            )
            hits, kind, timings = found.hits, found.kind, found.timings
    except Exception as exc:
        raise _retrieval_failed(owner, "answer", "answer", exc) from exc

    owner.request.state.feedback_query = req.query
    core_input = AnswerCoreInput(
        query=req.query,
        product=req.product,
        version=req.version,
        splunk_context=req.splunk_context,
        temperature=req.temperature,
        is_chat=False,
        hits=hits,
        query_kind=kind,
        timings=timings,
    )
    await _attach_zos_observation(owner, core_input, req.query)

    if not is_stream:
        output = await _execute_core_or_raise(
            core_input, deps, owner, "answer", "answer", kind, len(hits)
        )

        _alert_finish_reason_non_stop(request_id, output.finish_reason)

        if not output.hits:
            _record_no_hits(owner, "answer", kind, output)
            _set_server_timing(response.headers, timings)
            with use_span(root_span, end_on_exit=False):
                root_span.set_attributes({"rag.query_kind": kind, "rag.hits": 0})
                log.info(
                    json_log(
                        request_id,
                        "answer",
                        query_kind=kind,
                        hits=0,
                        rerank_ms=timings.get("rerank_ms"),
                    )
                )
            _record_feedback(owner.request, "answer", output,
                             _output_log_fields(output, kind, timings, started, stream=False))
            return AnswerResponse(
                request_id=request_id,
                answer=output.answer,
                **_answer_metadata(output),
            )

        _set_server_timing(response.headers, timings, llm_ms=output.llm_ms, ttft_ms=output.ttft_ms)

        with use_span(root_span, end_on_exit=False):
            fields = _output_log_fields(output, kind, timings, started, stream=False)
            log.info(json_log(request_id, "answer", **fields))
            _record_feedback(owner.request, "answer", output, fields)
            root_span.set_attributes(
                _answer_span_attrs(
                    kind,
                    output.hits,
                    len(output.citations),
                    output.script is not None,
                    evidence=output.evidence.supplied_count,
                )
            )
        _record_answered(owner, "answer", kind, output, llm_model)
        return _json_with(response, AnswerResponse(
            request_id=request_id,
            answer=output.answer,
            **_answer_metadata(output),
        ), _zos_fields(request, output))

    # SSE streaming path
    headers = {
        "Cache-Control": "no-cache",
        "X-Accel-Buffering": "no",
    }
    _set_server_timing(headers, timings)
    return owner.stream(
        _stream_answer_core(
            core_input,
            deps,
            owner,
            endpoint="answer",
            action="answer_stream",
            kind=kind,
            hit_count=len(hits),
            token_frame=lambda delta: format_sse_event(
                "token", {"type": "token", "delta": delta, "token": delta}
            ),
            final_frames=lambda output: _answer_final_frames(
                owner, kind, timings, llm_model, output
            ),
            error_frames=lambda code, message: (
                format_sse_event("error", error_payload(code, message)),
            ),
        ),
        query_class=kind,
        hits=len(hits),
        media_type="text/event-stream",
        headers=headers,
    )


@app.post("/v1/feedback", response_model=None)
async def rate_answer(req: UiFeedbackRequest) -> JSONResponse:
    """UI-agnostic rating of one recorded answer (#1255, ADR-0005 amendment of
    ADR-0003): Open WebUI's repository rating Action posts here, with no
    credential, like the docs Pipe's /v1/chat. Same body, validation, fixed
    codes and store call as the console's /ui/feedback, but it does not need
    the console (UI_ENABLED). No rater identity: a caller-asserted user proves
    nothing on this port (ADR-0005 D5)."""
    return await rating_response(feedback, req)


@app.post("/v1/chat", response_model=None)
@app.post("/v1/chat/completions", response_model=None)
async def chat_completions(request: Request, response: Response):
    """Multi-turn chat completions: native POST /v1/chat and its
    OpenAI-compatible alias POST /v1/chat/completions.

    Supports non-streaming JSON and streaming SSE (OpenAI `data: {...}` chunks
    terminated by `data: [DONE]`). Follow-up turns condense only when
    CHAT_CONDENSE_ENABLED is on; retrieval, prompt assembly, reasoning
    generation, and turn-local citation validation all run through the shared
    answer core.

    """
    # The body (a ChatRequest, up to three pasted images) is read only after
    # admission and the body budget, then parsed and validated off the event
    # loop; the raw bytes and the parsed JSON are dropped once the validated
    # request exists (issue #1352). Refusals keep the framework's envelopes.
    # (A comment, not docstring text: the docstring is the published
    # /openapi.json description, unchanged by #1352.)
    request_id = getattr(request.state, "request_id", uuid.uuid4().hex[:12])
    started = getattr(request.state, "started", time.monotonic())

    # One SERVER span per request (issue #529 OBS-1B §4.3): created before
    # turn validation and the fail-fast gates so rejections share the trace.
    root_span = start_span(
        tracer,
        "v1.chat",
        context=parent_context(request.headers),
        kind=SpanKind.SERVER,
        attributes={"http.request_id": request_id},
    )
    with _request_span(request, root_span, "chat", started) as owner:
        await _admit(owner)
        return await _within_deadline(owner, _chat_from_body(request, response, owner))


async def _chat_from_body(request: Request, response: Response, owner: _RequestSpan):
    req = await _read_chat_request(request, owner)
    owner.span.set_attribute("rag.stream", req.stream)
    return await _chat_response(req, response, owner)


async def _read_chat_request(request: Request, owner: _RequestSpan) -> ChatRequest:
    """Body budget, read and validation of one admitted chat (issue #1352),
    inside its slot and deadline. The bytes are collected locally, never
    cached on the Request (which lives as long as the response), and parsed
    in a worker thread."""
    gate = getattr(request.state, "body_gate", None)
    if gate is not None:
        try:
            await gate.take()
        except AdmissionRejected as exc:
            log.warning(
                json_log(
                    getattr(request.state, "request_id", "unknown"),
                    owner.endpoint,
                    outcome="overloaded",
                    reason=exc.reason,
                    budget_in_use=body_budget.in_use,
                    budget_waiting=body_budget.waiting,
                )
            )
            raise AppError(
                503, "overloaded", _OVERLOADED, headers={"Retry-After": "1"}
            ) from exc
    body = bytearray()
    try:
        async for chunk in request.stream():
            body += chunk
    except RequestBodyTooLarge as exc:
        raise AppError(
            413, "invalid_request", _too_large_body_message(settings.request_max_body_bytes)
        ) from exc
    except ClientDisconnect:
        owner.abort()
        raise AppError(422, "invalid_request", "request body failed validation") from None
    return await asyncio.to_thread(_parse_chat_body, body, request.headers.get("content-type"))


def _is_json_content_type(value: str | None) -> bool:
    """FastAPI's strict JSON body rule: application/json or application/*+json."""
    if not value:
        return False
    message = email.message.Message()
    message["content-type"] = value
    if message.get_content_maintype() != "application":
        return False
    subtype = message.get_content_subtype()
    return subtype == "json" or subtype.endswith("+json")


def _parse_chat_body(body: bytearray, content_type: str | None) -> ChatRequest:
    """The framework's JSON-body handling for `ChatRequest`, with the same
    refusals: an empty, non-JSON or undecodable body is the fixed
    `invalid_request` 422, and a validation failure maps through
    `_validation_refusal` exactly as the exception handler does."""
    if not body or not _is_json_content_type(content_type):
        raise AppError(422, "invalid_request", "request body failed validation")
    try:
        data = json.loads(body)
    except ValueError:  # JSONDecodeError, UnicodeDecodeError
        raise AppError(422, "invalid_request", "request body failed validation") from None
    try:
        return ChatRequest.model_validate(data)
    except ValidationError as exc:
        code, message = _validation_refusal(exc.errors())
        raise AppError(422, code, message) from None


def _with_image_fields(fields: dict, images: TurnImages | None) -> dict:
    """An image turn's finalized log fields add the image counts (#1287 §3.9;
    the feedback record's telemetry reads `image_count`, decision 10): never
    bytes, hashes or transcript text. Other turns keep their exact keys."""
    if images is not None:
        fields.update(images.log_fields())
    return fields


def _chat_json(
    images: TurnImages | None, body: ChatCompletionsResponse, extra: dict | None = None
):
    """A buffered chat response; an image turn's body adds `image_reads`
    (#1287), a z/OS observation turn's its fields (ADR-0012), and other
    turns return the model unchanged."""
    if images is None:
        return _json_with(None, body, extra or {})
    return JSONResponse(
        content={**jsonable_encoder(body), **images.final_fields(), **(extra or {})})


def _chat_final_frames(
    owner: _RequestSpan,
    chat_id: str,
    kind: str,
    timings: dict,
    llm_model: str,
    output: AnswerCoreOutput,
    images: TurnImages | None = None,
) -> Iterator[str]:
    """The terminal OpenAI chunks of a chat stream (citations delta, the
    finish chunk carrying the answer metadata, then [DONE]), with their
    terminal side effects performed in their fixed order. An image turn's
    finish chunk also carries `image_reads` (#1287)."""
    root_span = owner.span
    request_id = owner.request.state.request_id
    if not output.hits:
        yield format_openai_chunk(chat_id, llm_model, delta_content=output.answer)
        extra_meta = {**_answer_metadata(output, hits=[]), **_zos_fields(owner.request, output)}
        if images is not None:
            extra_meta.update(images.final_fields())
        root_span.set_attributes({"rag.query_kind": kind, "rag.hits": 0})
        _record_no_hits(owner, "chat", kind, output)
        log.info(json_log(request_id, "chat", query_kind=kind, hits=0, stream=True))
        _record_feedback(owner.request, "chat_stream", output, _with_image_fields(
            _output_log_fields(output, kind, timings, owner.started, stream=True), images))
        yield format_openai_chunk(chat_id, llm_model, finish_reason="stop", extra=extra_meta)
        yield format_openai_done()
        return

    if output.citations:
        cites_delta = "\n\n**Citations:**\n" + "\n".join(f"- {c}" for c in output.citations)
        yield format_openai_chunk(chat_id, llm_model, delta_content=cites_delta)

    extra_meta = {**_answer_metadata(output, hits=[h.model_dump() for h in output.hits]),
                  **_zos_fields(owner.request, output)}
    if images is not None:
        extra_meta.update(images.final_fields())
    _record_answered(owner, "chat", kind, output, llm_model)
    fields = _with_image_fields(
        _output_log_fields(output, kind, timings, owner.started, stream=True), images)
    log.info(json_log(request_id, "chat", **fields))
    _record_feedback(owner.request, "chat_stream", output, fields)
    yield format_openai_chunk(
        chat_id, llm_model, finish_reason=output.finish_reason, extra=extra_meta
    )
    yield format_openai_done()


async def prepare_chat_core(
    owner: _RequestSpan,
    messages: list[ChatMessage],
    *,
    splunk_context: str | None,
    product: str | None,
    version: str | None,
    temperature: float | None = None,
    reasoning_effort: ReasoningEffort | None = None,
    images: tuple[TurnImage, ...] = (),
    research_mode: bool = False,
) -> tuple[AnswerCoreInput, AnswerCoreDeps, str]:
    """One chat turn up to the answer core, shared by /v1/chat* and both
    console routes so the same fault maps to the same code, outcome and log
    level on each (issue #985): turn validation, the reasoning-model gate,
    the serving gate, condensation and retrieval. Returns the core input
    carrying the retrieved hits, the bound deps and the reasoning model.

    `images` (#1287, /v1/chat only) are the latest user message's validated
    images: each is read once by the reasoning model after the serving gate,
    and the reads join what retrieval searches; the question stays the
    user's own words.

    The turn's RED endpoint is `owner.endpoint`. A retrieval-leg failure
    (condensation included) is recorded here and raised as the stable
    AppError; earlier refusals are AppErrors the terminal owner records."""
    request_id = owner.request.state.request_id
    turn = prepare_chat_request(request_id, messages, splunk_context)
    _require_reasoning_model(request_id, owner.endpoint)
    # The response `model` reports what actually ran: inference is always
    # the reasoning model (issue #313), so the caller-supplied OpenAI-compat
    # field stays accepted-and-ignored, exactly like `max_tokens`.
    llm_model = settings.require_reasoning_model()

    # Serving gate before the stream opens (issue #391 F3/F4): bind the
    # request to the validated physical generation or refuse with the
    # stable 503. The error handler records the single terminal
    # observation (same series the explicit record produced).
    rsc = resources()
    deps = await serving_deps(rsc)

    turn_images = (
        await _read_turn_images(owner, deps, images, turn.query) if images else None
    )

    owner.request.state.feedback_query = turn.query
    if _messages_carry_zos_observation(messages):
        owner.request.state.feedback_suppressed = True
    core_input = AnswerCoreInput(
        query=turn.query,
        messages=turn.messages,
        product=product,
        version=version,
        splunk_context=splunk_context,
        temperature=temperature,
        is_chat=True,
        reasoning_effort=reasoning_effort,
        research_mode=research_mode,
    )
    # An image turn searches the typed text plus what was read from each
    # image (#1287 §3.4): the plan reads that text as the active message, so
    # condensation, anchoring and the identifier bypass all see it.
    search_input = core_input
    if turn_images is not None:
        core_input.images = turn_images
        # The body cap counts the caller's text only: the search turn gets
        # whatever room the history leaves, which always holds the typed text.
        room = settings.chat_max_body_chars - chat_body_chars(list(turn.history), splunk_context)
        searched = turn_images.search_text(room)
        if searched and searched != turn.query:
            search_input = replace(
                core_input,
                query=searched,
                messages=[*turn.history, ChatMessage(role="user", content=searched)],
            )

    try:
        with use_span(owner.span, end_on_exit=False):
            plan = await plan_search(search_input, deps, parent_span=owner.span)
            found = await retrieve_for_answer(plan, search_input, deps, owner.span)
    except Exception as exc:
        raise _retrieval_failed(owner, owner.endpoint, f"{owner.endpoint}_retrieval", exc) from exc

    core_input.hits = found.hits
    core_input.query_kind = found.kind
    core_input.timings = found.timings
    core_input.search_query = plan.search_text
    return core_input, deps, llm_model


async def _read_turn_images(
    owner: _RequestSpan, deps: AnswerCoreDeps, images: tuple[TurnImage, ...], question: str,
) -> TurnImages:
    """Read the turn's images (#1287 §3.3): one reasoning-model call per
    distinct image, inside this request's slot and deadline. Logs and spans
    carry counts and fixed labels only. A turn with typed text continues when
    a read fails (the final frame says so); an image-only turn with nothing
    read fails with the stable model codes, since there is nothing to search."""
    request_id = owner.request.state.request_id
    turn = TurnImages(images=images, typed="" if question == IMAGE_ONLY_QUESTION else question)

    def left() -> float:
        remaining = owner.remaining()
        return math.inf if remaining is None else remaining

    with start_as_current_span(
        tracer,
        "chat.image_read",
        kind=SpanKind.CLIENT,
        context=trace.set_span_in_context(owner.span),
        attributes={"rag.image_count": len(images)},
    ):
        await read_images(deps.llm.chat, turn, settings, deadline_left_s=left)
    owner.span.set_attributes(dict(span_attributes(turn)))
    log.info(json_log(request_id, "image_read", **turn.log_fields()))
    if turn.typed or turn.usable_reads:
        return turn
    failure = (
        AppError(504, MODEL_TIMEOUT_CODE, MODEL_TIMEOUT_MESSAGE)
        if turn.timed_out
        else AppError(502, "upstream_error", IMAGE_READ_FAILED_MESSAGE)
    )
    _record_endpoint(owner.request, owner.endpoint, failure.code, owner.started)
    raise failure


async def _chat_response(req, response, owner):
    root_span = owner.span
    request_id = owner.request.state.request_id
    started = owner.started
    effort = (req.reasoning_effort if req.reasoning_depth is None
              else settings.reasoning_depth_effort(req.reasoning_depth))
    require_offered_effort(effort)
    require_research_mode(req.research_mode)
    core_input, deps, llm_model = await prepare_chat_core(
        owner,
        req.messages,
        splunk_context=req.splunk_context,
        product=req.product,
        version=req.version,
        temperature=req.temperature,
        reasoning_effort=effort,
        images=req.images,
        research_mode=bool(req.research_mode),
    )
    hits, kind, timings = core_input.hits, core_input.query_kind, core_input.timings
    is_stream = req.stream
    images = core_input.images
    await _attach_zos_observation(owner, core_input, core_input.query)

    if not is_stream:
        if any(not math.isfinite(h.score) for h in hits):
            # Strict JSON: a NaN/Infinity score would 500 in the encoder.
            raise AppError(502, "upstream_error", "retrieval failed")
        output = await _execute_core_or_raise(
            core_input, deps, owner, "chat", "chat_answer", kind, len(hits)
        )

        _alert_finish_reason_non_stop(request_id, output.finish_reason)

        if not output.hits:
            _record_no_hits(owner, "chat", kind, output)
            with use_span(root_span, end_on_exit=False):
                root_span.set_attributes({"rag.query_kind": kind, "rag.hits": 0})
                log.info(json_log(request_id, "chat", query_kind=kind, hits=0))
            _record_feedback(owner.request, "chat", output, _with_image_fields(
                _output_log_fields(output, kind, timings, started, stream=False), images))
            return _chat_json(images, ChatCompletionsResponse(
                id=f"chatcmpl-{request_id}",
                created=int(time.time()),
                model=llm_model,
                choices=[
                    ChatCompletionChoice(
                        index=0,
                        message=ChatMessageResponse(role="assistant", content=output.answer),
                        finish_reason="stop",
                    )
                ],
                usage=TokenUsage(),
                hits=[],
                **_answer_metadata(output),
            ), _zos_fields(owner.request, output))

        content = output.answer
        # parse_answer moves SCRIPT_LANGS fences into `script`; a buffered
        # chat client reads only `message.content`, so the script comes back
        # as one fence tagged with its language, in the console's re-append
        # format (#1276 maintainer decision 1). Streams keep the raw deltas.
        if output.script is not None:
            content += f"\n\n```{output.script_lang or ''}\n{output.script}\n```"
        if output.citations:
            content += "\n\n**Citations:**\n" + "\n".join(f"- {c}" for c in output.citations)

        with use_span(root_span, end_on_exit=False):
            fields = _with_image_fields(
                _output_log_fields(output, kind, timings, started, stream=False), images)
            log.info(json_log(request_id, "chat", **fields))
            _record_feedback(owner.request, "chat", output, fields)
        _record_answered(owner, "chat", kind, output, llm_model)

        return _chat_json(images, ChatCompletionsResponse(
            id=f"chatcmpl-{request_id}",
            created=int(time.time()),
            model=llm_model,
            choices=[
                ChatCompletionChoice(
                    index=0,
                    message=ChatMessageResponse(role="assistant", content=content),
                    finish_reason=output.finish_reason,
                )
            ],
            usage=output.usage,
            hits=output.hits,
            **_answer_metadata(output),
        ), _zos_fields(owner.request, output))

    chat_id = f"chatcmpl-{request_id}"
    return owner.stream(
        _stream_answer_core(
            core_input,
            deps,
            owner,
            endpoint="chat",
            action="chat_stream",
            kind=kind,
            hit_count=len(hits),
            token_frame=lambda delta: format_openai_chunk(chat_id, llm_model, delta_content=delta),
            final_frames=lambda output: _chat_final_frames(
                owner, chat_id, kind, timings, llm_model, output, images
            ),
            error_frames=lambda code, message: (
                format_openai_error(code, message), format_openai_done()
            ),
        ),
        query_class=kind,
        hits=len(hits),
        media_type="text/event-stream",
    )


