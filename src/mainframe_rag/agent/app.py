"""Agent API (v1): /healthz, /v1/search, /v1/answer. In-cluster only.

/v1/search never calls an LLM. Errors are a stable {"code", "message"}; logs never carry query text.
SSE (?stream=true): `token` deltas, then exactly one terminal `final`; a mid-stream failure sends
`error` and no `final`, so a stream ending without `final` is a failure.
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
from dataclasses import dataclass, replace
from functools import partial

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
from starlette.routing import BaseRoute

from mainframe_rag.agent import state_of_play, where_used
from mainframe_rag.agent.admission import (
    AdmissionController,
    AdmissionRejected,
    AdmissionTicket,
    BodyBudget,
    BodyLease,
)
from mainframe_rag.agent.answer import (
    REASON_MISSING_FINISH,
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
    local_search_queries,
    plan_search,
    retrieve_for_answer,
)
from mainframe_rag.agent.answer_tools import (
    SOURCE_TOOLS,
    Observation,
    carries_source_observation,
    read_bound,
    run_tool_research,
    start_catalogue,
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
from mainframe_rag.agent.core_ports import ModelDone, RetrievalResult
from mainframe_rag.agent.currency import currency_lines, currency_text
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
from mainframe_rag.agent.gitlab_gateway import GitLabGateway, GitLabToolError
from mainframe_rag.agent.gitlab_gateway import read as gitlab_read
from mainframe_rag.agent.gitlab_tool import GitLabObservation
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
    audit_gitlab_read,
    audit_manuals_search,
    audit_splunk_search,
    cut_short_read,
    docs_question_target,
    docs_read_tag,
    observe_docs_question,
    read_named_dataset,
    tool_research_entry_tag,
)
from mainframe_rag.agent.metrics import (
    endpoint_for_path,
    record_admission,
    record_admission_rejected,
    record_request,
    setup_metrics,
)
from mainframe_rag.agent.prompt_frames import observation_markers
from mainframe_rag.agent.request_text import BoundedRequestText
from mainframe_rag.agent.resources import AgentResources
from mainframe_rag.agent.serving import ServingGate, ServingGeneration
from mainframe_rag.agent.splunk_gateway import SplunkGateway, SplunkToolError
from mainframe_rag.agent.splunk_gateway import search as splunk_search
from mainframe_rag.agent.splunk_tool import (
    SiteOffer,
    SplunkObservation,
    SplunkOffer,
    audit_name,
    offers_from_listing,
)
from mainframe_rag.agent.sse import (
    KEEPALIVE_FRAME,
    KEEPALIVE_INTERVAL_S,
    MODEL_TIMEOUT_CODE,
    MODEL_TIMEOUT_MESSAGE,
    SSE_ERROR_CODE,
    SSE_ERROR_MESSAGE,
    empty_final_payload,
    error_payload,
    format_openai_chunk,
    format_openai_done,
    format_openai_error,
    format_openai_progress,
    format_sse_event,
    output_final_payload,
)
from mainframe_rag.agent.tokenizer import build_tokenizer
from mainframe_rag.agent.user_message import derive_retrieval_query
from mainframe_rag.agent.where_used import WhereUsedRequest, WhereUsedResponse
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
from mainframe_rag.feedback.rating import UiFeedbackRequest, rating_response
from mainframe_rag.feedback.store import AnswerRecord
from mainframe_rag.feedback.store import Endpoint as FeedbackEndpoint
from mainframe_rag.ingest.bounds import EmbedInputTooLarge, require_embed_inputs_within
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
from mainframe_rag.retrieve.name_sweep import scope_filter as sweep_scope
from mainframe_rag.retrieve.name_sweep import sweep as name_sweep
from mainframe_rag.retrieve.query import SearchHit, embedded_texts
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

log = logging.getLogger("agent")

settings: Settings
http: httpx2.AsyncClient
http_sync: httpx2.Client
qdrant: AsyncQdrantReader
embedder: Embedder
llm: LLMClient
tokenizer: Tokenizer
reranker: Reranker | None = None
# Last rerank readiness (monotonic ts, up); reset per lifespan so verdicts never leak.
rerank_health: tuple[float, bool] | None = None
zowe_mcp: ZoweMCP | None = None
# The tool-research catalogue (ADR-0017 D3): fixed in lifespan until restart; empty refuses
# the mode.
tool_catalogue: tuple[str, ...] = ()
# The Splunk tool (ADR-0017 D3, D4): the agent's client of the Splunk gateway and the SMF
# templates the gateway lists for it, fixed in lifespan; None and empty while the tool is not
# listed.
splunk_gateway: SplunkGateway | None = None
splunk_offers: tuple[SplunkOffer, ...] = ()
# The GitLab tools (ADR-0017 D3, D4): the agent's client of the GitLab gateway and the input
# schemas the gateway lists for it, fixed in lifespan; None while no GitLab tool is listed.
gitlab_gateway: GitLabGateway | None = None
gitlab_schemas: dict | None = None
# Built in lifespan only when FEEDBACK_ENABLED; None means no record on any path.
feedback: FeedbackClient | None = None
# Built in lifespan from Settings unless a test injected one first.
serving_gate: ServingGate | None = None
# Rebuilt in lifespan; the import-time instance is unlimited.
admission: AdmissionController = AdmissionController()
body_budget: BodyBudget = BodyBudget()
# Exact-evidence entitlement: shared-corpus mode; per-source entitlement would replace it.
evidence_access: EvidenceAccess = SharedCorpusAccess()
# No-op proxy tracer until lifespan installs a provider.
tracer: trace.Tracer = trace.get_tracer("mainframe-rag.agent")
bind_module_tracer(__name__, "tracer", "mainframe-rag.agent")


def _span_error(span: trace.Span, exc: BaseException) -> None:
    """Record the failure type on the active span; never record_exception, whose
    message/stack text can carry query text, URLs or paths."""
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
        # Admission slot and total deadline, set by _admit.
        self.ticket: AdmissionTicket | None = None
        self.deadline_s: float | None = None
        self.deadline_scope: asyncio.Timeout | None = None
        self.deadline_terminal = False
        self.terminal_delivery_until: float | None = None
        # Keepalive window of a stream-first chat turn: it closes at the first answer token, the
        # final or error frames, or a producer deadline.
        self.answer_started = False
        self.stream_terminal = False
        # A stream-first chat turn whose response has started and whose answer has not begun
        # (`answer_begins`): until it has, a client that leaves is recorded as one that left
        # before the headers.
        self.before_answer = False

    def remaining(self) -> float | None:
        """Seconds left of the total request deadline (None = no deadline;
        may be <= 0 when it has already passed)."""
        if self.deadline_s is None:
            return None
        return self.deadline_s - (time.monotonic() - self.started)

    def rebound(self, deadline_s: float) -> None:
        """Replace the total deadline with an operation's own, still counted from handler
        entry: the handler's pending timeout moves with it, and every later wait reads it."""
        self.deadline_s = deadline_s
        if self.deadline_scope is not None:
            left = deadline_s - (time.monotonic() - self.started)
            self.deadline_scope.reschedule(asyncio.get_running_loop().time() + left)

    def deadline_failed(self):
        self.deadline_terminal = True
        if self.terminal_delivery_until is None:
            self.terminal_delivery_until = time.monotonic() + 1.0

    def end(self):
        if not self.ended:
            self.ended = True
            # Exactly-once slot release on every terminal path.
            ticket, self.ticket = self.ticket, None
            try:
                if ticket is not None:
                    held = ticket.held
                    ticket.release()
                    if held:
                        record_admission(self.endpoint, delta=-1)
            finally:
                self.span.end()

    def answer_begins(self) -> None:
        """The answer core is about to call the model (or to send the fixed text of a turn
        with no excerpts): a client that leaves from here on leaves an answer."""
        self.before_answer = False

    def abort(self):
        if getattr(self.request.state, "red_recorded", False):
            return
        request_id = getattr(self.request.state, "request_id", "unknown")
        if self.streaming and not self.before_answer:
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

    def stream(self, source, *, query_class="unknown", hits=None, keepalive=False, **kwargs):
        """The SSE response. `keepalive` (a stream-first chat turn) adds the keepalive; without it
        (the /v1/answer stream) the response carries only its source's frames."""
        response = _RequestStreamingResponse(_SpanStream(source, self), **kwargs)
        self.query_class = query_class
        self.hits = hits
        self.streaming = True
        response.keepalive = keepalive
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
                # The response owns its closing body send; its finally closes source/span/ticket
                # after delivery, timeout or cancellation.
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


class _KeepaliveSend:
    """A stream-first chat turn's ASGI send, serialized with an idle ticker: after
    KEEPALIVE_INTERVAL_S without a body send it sends one KEEPALIVE_FRAME, from the headers until
    the first answer token, the terminal frames, a producer deadline or the closing body. Comments go through the
    same bounded send, so they never extend the deadline, and never add an event or content."""

    _BODY = KEEPALIVE_FRAME.encode()

    def __init__(self, send, owner: _RequestSpan) -> None:
        self._send = send
        self._owner = owner
        self._lock = asyncio.Lock()
        self._last: float | None = None  # loop time of the last completed send
        self._closed = False

    def _done(self) -> bool:
        owner = self._owner
        return (self._closed or owner.answer_started or owner.stream_terminal
                or owner.deadline_terminal)

    async def send(self, message) -> None:
        async with self._lock:
            if message["type"] == "http.response.body" and not message.get("more_body", False):
                self._closed = True
            await self._send(message)
            self._last = asyncio.get_running_loop().time()

    async def tick(self) -> None:
        loop = asyncio.get_running_loop()
        while not self._done():
            last = self._last
            due = KEEPALIVE_INTERVAL_S if last is None else last + KEEPALIVE_INTERVAL_S - loop.time()
            if due > 0:
                await asyncio.sleep(due)
                continue
            async with self._lock:
                last = self._last
                if self._done() or last is None or loop.time() - last < KEEPALIVE_INTERVAL_S:
                    continue
                try:
                    await self._send(
                        {"type": "http.response.body", "body": self._BODY, "more_body": True}
                    )
                except Exception as exc:  # noqa: BLE001 — a comment carries no data
                    # The main path meets the same transport fault or deadline on its next send.
                    log.info(json_log(
                        getattr(self._owner.request.state, "request_id", "unknown"),
                        "stream_keepalive_stopped", error=error_type(exc),
                    ))
                    return
                self._last = loop.time()


def _being_cancelled() -> bool:
    """True when the running task has a cancellation requested that it has not yet met."""
    task = asyncio.current_task()
    return task is not None and task.cancelling() > 0


async def _stop_ticker(ticker: asyncio.Task) -> None:
    """Cancel the keepalive ticker and wait (bounded, shielded) until it has ended."""
    ticker.cancel()
    with anyio.move_on_after(1.0, shield=True):
        await asyncio.wait({ticker})


def _retrieve_exception(work: asyncio.Task) -> None:
    if not work.cancelled():
        work.exception()


async def _stop_work(work: asyncio.Task) -> None:
    """Cancel a turn's work before the answer, once, and wait (bounded, shielded) for it to
    end: a cancelled leg starts no further step. Work that takes longer than the wait to unwind
    is left to end on its own, after the request: its exception is retrieved whenever it ends,
    so asyncio never logs it, and a retrieval failure it meets by then is not recorded
    (`_retrieval_failed`)."""
    if work.done():
        return _retrieve_exception(work)
    if work.cancelling():
        return None  # stopped before, and waited for once
    work.cancel()
    work.add_done_callback(_retrieve_exception)
    with anyio.move_on_after(1.0, shield=True):
        await asyncio.wait({work})
    return None


class _RequestStreamingResponse(StreamingResponse):
    # Set by _RequestSpan.stream for a stream-first chat turn only.
    keepalive = False

    async def stream_response(self, send):
        owner = self.body_iterator.owner

        async def bounded_send(message):
            budget = owner.remaining()
            if budget is None:
                return await send(message)
            # A producer deadline may already have made a terminal error: give it a bounded
            # delivery chance, so a stalled receiver cannot hold admission beyond it.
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

        sender, ticker = bounded_send, None
        if self.keepalive:
            channel = _KeepaliveSend(bounded_send, owner)
            sender, ticker = channel.send, asyncio.create_task(channel.tick())
        try:
            try:
                await super().stream_response(sender)
            finally:
                if ticker is not None:
                    await _stop_ticker(ticker)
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
    """Refuse overlong, blank or control-character /v1/search queries before embed or
    retrieval, with the body-validation code; the query is never normalised or logged."""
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
    """Admit an answer-path message: blank/control text is refused as on search; length only by
    the request-size guard (splunk_context counted up to its prompt cap). Logs counts, not text."""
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
    """Refuse a query over the embed-input bound (prefix + query; 0 = unbounded) with the fixed 422
    before any model call; the embedder re-checks each effective text it sends."""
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
    """Map the common chat-input validation to the API error contract."""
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


# Fixed client text for the two lifecycle refusals.
_OVERLOADED = "the service is at capacity; retry later"
_DEADLINE_EXCEEDED = "request deadline exceeded"


class RequestDeadlineExceeded(Exception):
    """The total request deadline expired mid-stream (headers already sent):
    the SSE route turns it into its terminal error frame."""


async def _admit(owner: _RequestSpan) -> None:
    """Take an admission slot and start the deadline: the first await of every product handler.

    Refuses with the stable 503 `overloaded` + Retry-After; `owner.end()` releases the slot once."""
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
    """Await `work` within the remaining request deadline; on expiry cancel it and raise the 504.

    Sync legs already in a worker thread run on unwaited; other TimeoutErrors propagate as-is."""
    budget = owner.remaining()
    if budget is None:
        return await work
    try:
        async with asyncio.timeout(budget) as scope:
            owner.deadline_scope = scope
            try:
                return await work
            finally:
                owner.deadline_scope = None
    except TimeoutError as exc:
        if scope.expired():
            raise _deadline_error(owner) from exc
        raise


async def _deadline_iter(owner: _RequestSpan, events: AsyncIterator) -> AsyncGenerator:
    """Yield `events` items, each within the remaining deadline, else RequestDeadlineExceeded.
    The timeout scope never spans a yield."""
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
    """Snapshot the lifespan-published clients per request; closes nothing (lifespan owns them)."""
    return AgentResources(
        settings=settings, qdrant=qdrant, embedder=embedder, reranker=reranker,
        llm=llm, tokenizer=tokenizer, search=retrieve_search,
    )


def core_deps(res: AgentResources | None = None) -> AnswerCoreDeps:
    """Answer-core deps over a resource view; prompt builders are read from this module at call
    time, so a monkeypatched app_mod drives the production seam."""
    return replace(
        (res or resources()).core_deps(),
        build_messages_fn=build_messages,
        build_chat_messages_fn=build_chat_messages,
        classify_query_complexity_fn=classify_query_complexity,
    )


# One fixed refusal for every non-servable state; outcome and physical go to the log only.
_REPRESENTATION_UNAVAILABLE = "the retrieval generation is not available"


async def serving_generation() -> ServingGeneration:
    """Resolve the configured alias through the TTL-cached gate to a servable generation,
    else raise the stable 503 before any retrieval or stream opens."""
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
    the one gate for /v1/answer and /v1/chat*."""
    rsc = rsc or resources()
    return replace(core_deps(rsc), settings=await serving_settings())


def _timing_parts(
    timings: dict, llm_ms: int | None = None, ttft_ms: int | None = None
) -> list[str]:
    """Server-Timing parts: retrieval legs always, LLM legs only on the non-streaming answer."""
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
        # Counts only, never cite text (rag.hits - rag.evidence = packing omission);
        # no per-document ids in span attributes.
        "rag.evidence": evidence,
        "rag.citations": citations,
        "rag.has_script": has_script,
    }


def _output_log_fields(
    output: AnswerCoreOutput, kind: str, timings: dict, started: float, *, stream: bool
) -> dict:
    """Finalized answer log fields, one key set for the JSON and SSE finals (stream=True marks SSE).
    Counts and labels only, never text."""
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
        "cites_rejected_fragment": output.parsed.cites_rejected_fragment,
        "elapsed_ms": int((time.monotonic() - started) * 1000),
    }
    if stream:
        fields["stream"] = True
    if output.ttft_ms is not None:
        fields["ttft_ms"] = output.ttft_ms
    return fields


def _start_tool_catalogue(
    bridge: ZoweMCP | None, offers: tuple[SplunkOffer, ...] | None = None,
    schemas: dict | None = None,
) -> tuple[str, ...]:
    """The tool-research catalogue for this process (ADR-0017 D3): the operator's list checked
    against the bridge's own tools/list and, for the Splunk tool, the templates the gateway
    lists (`offers`, None when they could not be read) and, for a GitLab tool, the schemas the
    GitLab gateway lists for the agent (`schemas`, None likewise). A list that cannot be read or does
    not register a listed tool leaves the mode refused until restart; the agent still starts."""
    if not settings.tool_research_enabled:
        return ()
    registered: list[str] | None = None
    list_tools = getattr(bridge, "list_tools", None)
    if callable(list_tools):
        try:
            registered = list(list_tools())
        except Exception as exc:  # noqa: BLE001 — fail closed, never block startup
            log.warning(json_log("lifespan", "tool_research_catalogue", error=error_type(exc)))
    catalogue = start_catalogue(settings, registered, offers, schemas)
    log.info(json_log("lifespan", "tool_research_catalogue", tools=len(catalogue),
                      listed=len(settings.tool_research_tool_names())))
    return catalogue


def _unpublish_feedback() -> None:
    global feedback
    feedback = None


# z/OS observation turns (flagged, marker in history or in the answer) are kept out of
# _record_feedback, so z/OS data never enters the feedback store or its exports.


def _messages_carry_zos_observation(messages: Sequence[ChatMessage]) -> bool:
    return any(ZOS_OBSERVATION_MARKER in (msg.content or "") for msg in messages)


def _mark_observation_history(request: Request, messages: Sequence[ChatMessage]) -> None:
    """A chat that carries an observation citation stays out of the feedback store; one that
    carries a z/OS citation also opens a z/OS read's answer with the history notice. The
    Splunk citation is looked for whatever the tool switch says, as the z/OS one is."""
    if _messages_carry_zos_observation(messages):
        request.state.feedback_suppressed = True
        request.state.zos_history = True
    elif carries_source_observation(messages):
        request.state.feedback_suppressed = True


def build_gitlab_gateway(url: str, secret: str) -> GitLabGateway:
    """The agent's GitLab gateway client (a seam: the qualification command binds its fixture)."""
    return GitLabGateway(url, secret)


async def _start_gitlab_schemas(gateway: GitLabGateway) -> dict | None:
    """The GitLab tools the gateway lists for the agent, name to input schema; None when they
    could not be read (the catalogue then fails closed until restart; the agent still starts)."""
    try:
        return dict(await gateway.list_tools())
    except GitLabToolError as exc:
        log.warning(json_log("lifespan", "tool_research_gitlab", error=exc.code))
        return None


async def _start_splunk_offers(gateway: SplunkGateway) -> tuple[SplunkOffer, ...] | None:
    """The templates the gateway lists for the agent, the SMF ones and the site templates its
    operator marked (ADR-0017 S13), None when they could not be read (the catalogue then fails
    closed until restart; the agent still starts). When the gateway lists a site template, one
    line counts those offered and those this agent cannot represent, which are not offered."""
    try:
        listing = await gateway.listing()
    except SplunkToolError as exc:
        log.warning(json_log("lifespan", "tool_research_splunk", error=exc.code))
        return None
    offers, refused = offers_from_listing(listing)
    sites = sum(isinstance(offer, SiteOffer) for offer in offers)
    if sites or refused:
        (log.warning if refused else log.info)(json_log(
            "lifespan", "tool_research_splunk_site_templates", offered=sites, not_offered=refused))
    return offers


def _zos_read_tag(request: Request) -> str | None:
    """The request's z/OS read audit tag (`live_state.docs_read_tag`), decided once so the read and
    the response fields agree; None takes the reads-off path."""
    state = request.state
    if not getattr(state, "zos_read_decided", False):
        state.zos_read_tag = docs_read_tag(settings, request.scope.get("headers") or ())
        state.zos_read_decided = True
    return state.zos_read_tag


def _tool_research_tag(request: Request) -> str | None:
    """The audit tag of a request admitted to the tool-research entry
    (`live_state.tool_research_entry_tag`: the mode's own secret and one tag), decided once.
    Every call of the admitted turn is logged with it, a z/OS read included: the ordinary
    read's gate, `_zos_read_tag`, is never asked about a tool-research turn."""
    state = request.state
    if not getattr(state, "tool_research_decided", False):
        state.tool_research_tag = tool_research_entry_tag(
            settings, request.scope.get("headers") or ()
        )
        state.tool_research_decided = True
    return state.tool_research_tag


def _mode_catalogue() -> tuple[str, ...]:
    """The tools an admitted tool-research turn may use (ADR-0017 D3, D4): the start-up
    catalogue, with a z/OS tool only while z/OS reads are on. Nothing of the request is
    asked: the mode's secret admitted it, and which sources are open is the deployment's to
    say (the z/OS switch with its render and deploy guards, and the operator's tool list)."""
    if settings.zowe_mcp_enabled:
        return tool_catalogue
    return tuple(name for name in tool_catalogue if SOURCE_TOOLS[name] != "zos")


async def _attach_zos_observation(
    owner: _RequestSpan, core_input: AnswerCoreInput, question: str, *,
    step: int | None = None, timeout_s: float | None = None,
    on_step: Callable[[str, str], None] | None = None, tag: str | None = None,
) -> None:
    """The Docs routes' z/OS dataset read (ADR-0012): one read when enabled and
    allowed, excerpts were retrieved and `question` (the user's own text) names an exact dataset.
    Such a turn, and its follow-ups via the carried marker, stay out of the feedback store.
    `timeout_s` (tool-research turns only) ends the wait for the read, which is then recorded
    as `unavailable`; at zero or less no read is made. `on_step` (a stream) is told when a
    read of a named dataset starts and when it ends, and nothing when no read is made. `tag`
    is the audit tag of an admitted tool-research turn that may read; without it (every
    ordinary turn) the read's own gate decides."""
    request = owner.request
    if tag is None:
        tag = _zos_read_tag(request)
    if tag is None:
        return
    if getattr(request.state, "zos_history", False):
        core_input.answer_notice = ZOS_HISTORY_NOTICE
    if core_input.hits and (timeout_s is None or timeout_s > 0):
        # The target runs the trap screen over the whole message (seconds at the body limit with
        # the Hebrew shapes on): once per read, in a worker thread like the read itself.
        target = await asyncio.to_thread(docs_question_target, question, settings=settings)
        say = on_step if target is not None else None
        if say is not None:
            say("read", "started")
        with use_span(owner.span, end_on_exit=False):
            # An ordinary turn makes the call exactly as before tool research existed.
            observe = observe_docs_question if step is None and timeout_s is None else partial(
                observe_docs_question, step=step, timeout_s=timeout_s)
            reading = asyncio.to_thread(
                observe, settings, zowe_mcp, request.state.request_id, question, tag,
            )
            if timeout_s is None:
                observation = await reading
            else:
                try:
                    async with asyncio.timeout(timeout_s):
                        observation = await reading
                except TimeoutError:
                    observation = None if target is None else cut_short_read(target)
        if say is not None:
            say("read", "done")
        if observation is not None:
            request.state.feedback_suppressed = True
            core_input.zos = observation


async def _attach_tool_research(
    owner: _RequestSpan, core_input: AnswerCoreInput, deps: AnswerCoreDeps,
    on_step: Callable[[str, str], None] | None = None,
) -> None:
    """The tool-research stage of an opted-in turn (ADR-0017), after retrieval and step 0,
    inside the response stream: the loop's reads join the turn's ledger, the hits of its
    manuals searches join the turn's evidence after the first-round hits, and a turn that made
    any source call stays out of the feedback store. Every count and check is the stage's own;
    `on_step` is told each planning call, read and search as it starts and as it ends. No wait
    in the stage outlasts the answer reserve. Cancelling it (the client left, or the turn
    failed) cancels the call in flight and starts no further step."""
    request = owner.request
    tag = _tool_research_tag(request)
    if tag is None:  # unreachable past require_tool_research; a call is never untagged
        return
    catalogue = _mode_catalogue()

    async def read(tool: str, target: str, step: int, timeout_s: float) -> Observation:
        if tool not in catalogue or SOURCE_TOOLS.get(tool) not in ("zos", "splunk", "gitlab"):
            raise RuntimeError("tool is not offered")
        if SOURCE_TOOLS[tool] == "splunk":
            return await _splunk_search(request, target, step, timeout_s, tag)
        if SOURCE_TOOLS[tool] == "gitlab":
            return await _gitlab_read(request, tool, target, step, timeout_s, tag)
        with use_span(owner.span, end_on_exit=False):
            return await asyncio.to_thread(
                partial(read_named_dataset, step=step, timeout_s=timeout_s),
                settings, zowe_mcp, request.state.request_id, target, tag,
            )

    async def search(query: str, step: int) -> RetrievalResult:
        """One screened model-written query through the turn's own retrieval call: the
        request's product and version, the server's limits, nothing from the model but the
        text. A failure is the fixed retrieval failure of a first-round search."""
        degraded: str | None = "timeout"  # the stage stopped waiting before the search ended
        try:
            with use_span(owner.span, end_on_exit=False):
                found = await deps.retrieve(
                    query, product=core_input.product, version=core_input.version,
                    settings=deps.settings,
                )
            degraded = None
            return found
        except Exception as exc:
            degraded = "upstream_error"
            raise _retrieval_failed(
                owner, owner.endpoint, f"{owner.endpoint}_retrieval", exc
            ) from exc
        finally:
            audit_manuals_search(request.state.request_id, tag, step=step, degraded=degraded)

    ledger = await run_tool_research(
        searched=core_input.searched_texts,
        hits=core_input.hits or [],
        step0=core_input.zos,
        catalogue=catalogue,
        read=read,
        search=search,
        deps=deps,
        parent_span=owner.span,
        deadline_left=owner.remaining,
        on_step=on_step,
        splunk_offers=splunk_offers,
        gitlab_schemas=gitlab_schemas,
    )
    core_input.tool_ledger = ledger
    core_input.zos = None
    if ledger.searches:
        # Ordinary retrieval hits (ADR-0013 D7): appended, first-round order untouched.
        core_input.hits = [*(core_input.hits or []), *ledger.added]
        timings = dict(core_input.timings or {})
        for key, value in ledger.search_timings.items():
            timings[key] = timings.get(key, 0) + value
        core_input.timings = timings
    if ledger.observations:
        request.state.feedback_suppressed = True


async def _splunk_search(
    request: Request, target: str, step: int, timeout_s: float, tag: str
) -> SplunkObservation:
    """One Splunk search of a tool-research turn (ADR-0017 D4): the canonical target's template
    and parameters through the gateway as the agent's own caller, with the turn's audit tag.
    The audit line names the template and outcome only; rows are never logged or kept."""
    observation: SplunkObservation | None = None
    try:
        observation = await splunk_search(splunk_gateway, splunk_offers, target, tag, timeout_s)
        return observation
    finally:
        # A search the stage stopped waiting for is audited as the timeout it is stated as.
        audit_splunk_search(
            request.state.request_id, tag, step=step, template=audit_name(target),
            byte_count=0 if observation is None else observation.byte_count,
            degraded="timeout" if observation is None
            else None if observation.has_content else observation.code,
        )


async def _gitlab_read(
    request: Request, tool: str, target: str, step: int, timeout_s: float, tag: str
) -> GitLabObservation:
    """One GitLab read of a tool-research turn (ADR-0017 D4): the canonical target's arguments
    through the gateway as the agent's own caller, with the turn's audit tag. The audit line
    names the tool and outcome only; the text is never logged or kept."""
    observation: GitLabObservation | None = None
    try:
        observation = await gitlab_read(gitlab_gateway, gitlab_schemas or {}, tool, target, tag,
                                        timeout_s)
        return observation
    finally:
        # A read the stage stopped waiting for is audited as the timeout it is stated as.
        audit_gitlab_read(
            request.state.request_id, tag, step=step, tool=tool,
            byte_count=0 if observation is None else observation.byte_count,
            degraded="timeout" if observation is None
            else None if observation.has_content else observation.code,
        )


def _zos_fields(request: Request, output: AnswerCoreOutput) -> dict:
    """Response fields of a z/OS observation turn (ADR-0012) and of a tool-research turn
    (ADR-0017), including `feedback_suppressed`; empty on every other turn, so those keep the
    reads-off bytes."""
    if _zos_read_tag(request) is None and not getattr(request.state, "tool_research_turn", False):
        return {}
    fields: dict = {}
    if output.zos_observation is not None:
        fields["zos_observation"] = output.zos_observation
    if output.observations is not None:
        fields["observations"] = output.observations
    if output.tool_research is not None:
        fields["tool_research"] = output.tool_research
    if getattr(request.state, "feedback_suppressed", False):
        fields["feedback_suppressed"] = True
    return fields


def _research_fields(request: Request) -> dict:
    """`research_searches` on a research turn (ADR-0013 D8: a count, never query text);
    empty on every other turn, so those keep their response keys."""
    searches = getattr(request.state, "research_searches", None)
    return {"research_searches": searches} if isinstance(searches, int) else {}


def _keep_stage_counts(request: Request, found: RetrievalResult) -> None:
    """The retrieval stages' counts for the terminal frame (_stage_fields)."""
    request.state.stage_counts = {
        "select_offered": found.select_offered,
        "select_fallback": found.select_fallback,
        "window_added": found.window_added,
        "read_whole_documents": None if found.read_whole is None else len(found.read_whole.units),
    }


def _stage_fields(request: Request) -> dict:
    """Counts of what the answer path's optional stages did on this turn (docs/agent.md
    "Stage counts"; the scheduled site evaluation reads them): the candidates offered to the
    selection call, the chunks the reading window added, the documents read whole; and, only
    while ANSWER_SELECT_TIMEOUT_S is set, the selection fallback's fixed reason label. Each key
    only when its stage ran, so a turn where none did keeps its response keys."""
    counts = getattr(request.state, "stage_counts", None) or {}
    return {key: value for key, value in counts.items() if isinstance(value, int | str)}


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
    """Hand one finalized answer to the feedback client; best-effort, never slows or fails it."""
    client = feedback
    query = getattr(request.state, "feedback_query", None)
    if client is None or not isinstance(query, str):
        return
    # Every source's marker, from the one frame table (z/OS's included), read when called.
    if getattr(request.state, "feedback_suppressed", False) or any(
            marker in output.answer for marker in observation_markers()):
        return
    request_id = request.state.request_id
    try:
        # An image turn's record keeps `image_count` only.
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
    """Warn per request when the reasoning model stops abnormally; used by the answer finals and
    the chat JSON final (the chat SSE final does not call it)."""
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
    """Record a disconnect or cancellation before a terminal frame as `generation_incomplete`;
    counts only, never response text."""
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
    """Close one lifespan-created client: `aclose`, else `close`, awaited when awaitable.
    `close()` never nulls a pool, so a post-shutdown call raises instead of rebuilding."""
    closer = getattr(client, "aclose", None) or getattr(client, "close", None)
    if closer is None:
        return
    await maybe_await(closer())


@asynccontextmanager
async def lifespan(_app: FastAPI):
    global settings, http, http_sync, qdrant, embedder, llm, tokenizer, reranker, zowe_mcp
    global tool_catalogue, splunk_gateway, splunk_offers, gitlab_gateway, gitlab_schemas
    global rerank_health
    global serving_gate, admission, body_budget, feedback
    settings = load_settings()
    configure_logging(settings.log_level)
    log.info(json_log("lifespan", "settings_away_from_default", settings=settings.away_from_default()))
    # Startup fail-fast on a misconfigured embed path; hash mode is CI/dev only and opt-in.
    if settings.embed_mode not in ("hash", "vllm"):
        raise RuntimeError(f"EMBED_MODE={settings.embed_mode!r} is not one of hash|vllm")
    if settings.embed_mode == "hash" and not settings.allow_hash_mode:
        raise RuntimeError(
            "EMBED_MODE=hash is CI/dev only; set ALLOW_HASH_MODE=true (CI overlay) to allow it"
        )
    if settings.embed_mode == "vllm":
        settings.require_dense_dim()
        settings.require_embed()
        # A mutable gateway alias is not a model identity: fail fast before any client is built.
        require_attested_revision(settings)
    async with AsyncExitStack() as owned:
        # On the transports: a client's own limits= is ignored once a transport is given.
        http_limits = httpx2.Limits(
            max_keepalive_connections=settings.http_max_keepalive_connections,
            max_connections=settings.http_max_connections,
        )
        http_client = httpx2.AsyncClient(
            timeout=settings.embed_timeout_s,
            transport=httpx2.AsyncHTTPTransport(
                retries=settings.http_connect_retries, limits=http_limits
            ),
        )
        owned.push_async_callback(_close_client, http_client)
        http = http_client
        # Sync pool: Embedder/Reranker/Tokenizer calls run in asyncio.to_thread off the loop.
        http_sync_client = httpx2.Client(
            timeout=settings.embed_timeout_s,
            transport=httpx2.HTTPTransport(retries=settings.http_connect_retries, limits=http_limits),
        )
        owned.push_async_callback(_close_client, http_sync_client)
        http_sync = http_sync_client
        # One dispatch point for embed_mode; the reasoning-model client has its own pool and
        # timeout. LLM env stays request-time fail-fast (assert_reasoning_model).
        embedder = build_embedder(settings, http_sync)
        # Off-loop: LLM_TOKEN_COUNT_SOURCE=auto runs its warn-only startup count check here.
        tokenizer = await asyncio.to_thread(build_tokenizer, settings, http_sync)
        reranker = build_reranker(settings, http_sync)
        rerank_health = None
        if reranker is not None:
            # Warn-only rerank ping: a mispointed RERANK_BASE_URL logs once at startup; rerank is
            # opt-in and must never keep the agent from listening.
            probe_error = await asyncio.to_thread(probe_reranker, reranker)
            if probe_error is not None:
                log.warning(json_log("lifespan", "reranker_unreachable", error=probe_error[:200]))
        # Live z/OS state (ADR-0003), default-off; warn-only probe so a dead bridge never blocks.
        zowe_mcp = build_zowe_mcp(settings)
        if zowe_mcp is not None:
            owned.push_async_callback(_close_client, zowe_mcp)
            probe_error = await asyncio.to_thread(probe_zowe_mcp, zowe_mcp)
            if probe_error is not None:
                log.warning(json_log("lifespan", "zowe_mcp_unreachable", error=probe_error[:200]))
        # The Splunk tools (ADR-0017 D4), only when the operator lists one: the agent's own
        # gateway client and the templates the gateway lists for it, read once.
        splunk_gateway, splunk_offers = None, ()
        offers: tuple[SplunkOffer, ...] | None = None
        if settings.tool_research_enabled and any(
            SOURCE_TOOLS.get(name) == "splunk" for name in settings.tool_research_tool_names()
        ):
            splunk_gateway = SplunkGateway(
                settings.tool_research_splunk_url or "", settings.tool_research_splunk_secret or ""
            )
            offers = await _start_splunk_offers(splunk_gateway)
            splunk_offers = offers or ()
        # The GitLab tools (ADR-0017 D4), only when the operator lists one: the agent's own
        # gateway client and the schemas the gateway lists for it, read once.
        gitlab_gateway, gitlab_schemas = None, None
        if settings.tool_research_enabled and any(
            SOURCE_TOOLS.get(name) == "gitlab" for name in settings.tool_research_tool_names()
        ):
            gitlab_gateway = build_gitlab_gateway(
                settings.tool_research_gitlab_url or "", settings.tool_research_gitlab_secret or ""
            )
            gitlab_schemas = await _start_gitlab_schemas(gitlab_gateway)
        tool_catalogue = await asyncio.to_thread(
            _start_tool_catalogue, zowe_mcp, offers, gitlab_schemas
        )
        # `owned` closes exactly what THIS lifespan created, once each, never a test double that
        # later replaced a published name.
        llm_client = HttpxLLMClient(settings)
        owned.push_async_callback(_close_client, llm_client)
        llm = llm_client

        # No runtime class sniffing: a swapped test double is used as-is (sync via maybe_await).
        import qdrant_client

        # Uncompressed: Qdrant sends a gzip response as a chunked body after headers (~40 ms
        # delayed-ACK stall). Own limits: idle connections expire before Qdrant closes them.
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
        # Fresh per lifespan so no slot or waiter leaks across lifespans; 0 = unlimited.
        admission = AdmissionController(
            settings.request_max_concurrent,
            settings.request_queue_max,
            settings.request_queue_wait_s,
        )
        body_budget = BodyBudget(settings.request_body_budget_bytes)
        # One gate per process (a test-injected one is kept), invalidated at every startup.
        if serving_gate is None:
            serving_gate = ServingGate(settings.representation_cache_ttl_s)
        else:
            serving_gate.invalidate()
        # Refuse to listen on a known-incompatible RESOLVED generation; an unreachable store starts
        # as unknown and every request still passes the gate (503).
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
        # OTel tracing only when OTEL_EXPORTER_OTLP_ENDPOINT is set; flushed at lifespan exit.
        global tracer
        tracer = setup_tracing(
            settings.otel_exporter_otlp_endpoint,
            sample_ratio=settings.otel_sample_ratio,
            export_queue_size=settings.otel_export_queue_size,
            export_timeout_ms=settings.otel_export_timeout_ms,
        )
        owned.callback(shutdown_tracing)
        # Process-global Prometheus provider for GET /metrics: pull model, idempotent on re-entry.
        setup_metrics(settings.metrics_enabled)
        # Feedback last in, first out: its bounded drain runs before shared clients close.
        feedback = None
        if settings.feedback_enabled:
            feedback_client = FeedbackClient(settings)
            feedback_client.start()
            owned.push_async_callback(feedback_client.aclose)
            # LIFO: unpublish first, so no late submit lands in a closing queue.
            owned.callback(_unpublish_feedback)
            feedback = feedback_client
        # POST /v1/where-used exists only while NAME_SWEEP_ENABLED is on (agent/where_used.py):
        # unset, every route and response is that of a deployment without it.
        if settings.name_sweep_enabled:
            owned.callback(_remove_route, _add_where_used_route())
        yield


app = FastAPI(title="mainframe-rag agent", version="0.1.0", lifespan=lifespan)


class SearchRequest(BoundedRequestText):
    query: str = Field(min_length=1)
    product: str | None = None
    version: str | None = None
    limit: int = Field(default=8, ge=1, le=40)


class EvidenceSearchHit(SearchHit):
    """A search hit plus the opaque exact-evidence reference.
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
    """One page of the served build's sources. `next_cursor: null` is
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
    # None keeps llm_temperature; bounded so bad input is a 422, not an upstream 502.
    temperature: float | None = Field(default=None, ge=0.0, le=2.0, allow_inf_nan=False)


class AnswerResponse(BaseModel):
    request_id: str
    answer: str
    citations: list[str]
    # True when every citation came from bare bracket markers.
    citations_inferred: bool = False
    # 1-based evidence-manifest [n] labels of inferred citations; empty otherwise.
    inferred_indices: list[int] = Field(default_factory=list)
    script: str | None
    script_lang: str | None = None
    # insufficient_evidence | unverified_draft | generation_incomplete | accepted; closed default.
    verification_state: str = "unverified_draft"
    # True whenever a script was extracted: scripts are unvalidated human-review drafts.
    script_review_required: bool = False
    # Excerpts shipped in the final prompt, bounded; see docs/agent.md.
    supplied_evidence: list[SuppliedExcerpt] = Field(default_factory=list)
    evidence_omitted: int = 0
    # Characters of the user's message left out to fit the model window (count only).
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
    # One of LLM_REASONING_EFFORTS, sent verbatim; omitted keeps the configured effort.
    reasoning_effort: ReasoningEffort | None = None
    # Symbolic depth (Settings.reasoning_depth_effort); with reasoning_effort it is a 422.
    reasoning_depth: ReasoningDepth | None = None
    # Research mode opt-in (ADR-0013, /v1/chat* only); null is absent; any boolean while
    # RESEARCH_MODE_ENABLED is off is a 422 before retrieval.
    research_mode: StrictBool | None = None
    # Tool-directed research opt-in (ADR-0017, streaming /v1/chat* only); null is absent. Any
    # boolean is the same fixed 422 while the mode is off or the request lacks the docs
    # Pipe's secret and audit tag.
    tool_research: StrictBool | None = None
    # State of play opt-in (docs/agent.md#state-of-play, streaming /v1/chat* only); absent is
    # an ordinary turn, an explicit null the fixed 422 a body without the field had for it, and
    # any boolean while STATE_OF_PLAY_ENABLED is off a 422 before any model call.
    state_of_play: StrictBool | None = None
    # Validated images of the latest user message; a content list is a 422 with images off.
    _images: tuple[TurnImage, ...] = PrivateAttr(default=())

    @field_validator("state_of_play", mode="before")
    @classmethod
    def _state_of_play_not_null(cls, value: object) -> object:
        if value is None:
            raise ValueError("state_of_play must be a boolean")
        return value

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
    # Serialized by each hit's own type, so a neighbour hit keeps its
    # `neighbour_of`, as the stream's `final` does.
    hits: list[SerializeAsAny[SearchHit]] = Field(default_factory=list)
    verification_state: str = "unverified_draft"
    script: str | None = None
    script_lang: str | None = None
    script_review_required: bool = False
    # Same meaning as on AnswerResponse.
    supplied_evidence: list[SuppliedExcerpt] = Field(default_factory=list)
    evidence_omitted: int = 0
    message_omitted_chars: int = 0


class HealthzResponse(BaseModel):
    status: str = "ok"
    qdrant: bool
    embed: bool | None = None
    # compatible | record_only_drift | empty read ok (empty is bootstrap: ready, not servable);
    # any other state is degraded (smoke.sh fails closed). Live per-scrape signal.
    representation: str | None = None
    # None when rerank is disabled, else whether the 1x1 score probe answered; false degrades.
    rerank: bool | None = None
    # Fixed text while the served build carries a retirement tombstone; never degrades.
    # Absent otherwise, so the ordinary body keeps its shape.
    serving_warning: str | None = Field(default=None, exclude_if=lambda value: value is None)


class ErrorEnvelope(BaseModel):
    code: str
    message: str


class RequestBodyDeadline(Exception):
    """The request deadline expired while a non-chat body was still being
    read. Raised from the counting receive; no text."""


class RequestBodyTooLarge(Exception):
    """A body without a declared length streamed past REQUEST_MAX_BODY_BYTES.
    Raised from the counting receive; never carries text."""


def _too_large_body_message(limit: int) -> str:
    return f"request body exceeds the {limit}-byte limit"


# Routes taking the body budget in the handler after admission; others take it in middleware.
_ADMIT_FIRST_BODY_PATHS = frozenset({"/v1/chat", "/v1/chat/completions"})
_BODYLESS_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


class _BodyGate:
    """One request's body accounting: declared length (None reserves the cap), lease, bytes read."""

    __slots__ = ("charge", "lease", "received", "refusal")

    def __init__(self, declared: int | None, cap: int) -> None:
        self.charge = cap if declared is None else declared
        self.lease: BodyLease | None = None
        self.received = 0
        # (status, code, message, log reason) set when the middleware refuses mid-read.
        self.refusal: tuple[int, str, str, str] | None = None

    async def take(self) -> None:
        """Reserve this body's bytes within REQUEST_QUEUE_WAIT_S, else raise AdmissionRejected.
        Reads the module globals per request (lifespan and tests replace them)."""
        if self.lease is None:
            self.lease = await body_budget.acquire(self.charge, settings.request_queue_wait_s)

    def release(self) -> None:
        lease, self.lease = self.lease, None
        if lease is not None:
            lease.release()


def _declared_body(headers) -> tuple[bool, int | None]:
    """(has a body, declared length): a body needs Content-Length > 0 or Transfer-Encoding;
    an unparsable length counts as undeclared."""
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
    """Send a fixed envelope from the middleware with the one RED record. The connection stays open
    (uvicorn discards the rest of the body): closing with unread data would reset the client."""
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
    """End of a non-chat body read: the request deadline from arrival, so a stalled upload cannot
    hold budget bytes past it (/v1/chat* reads inside its handler). None without a deadline."""
    if scope["path"] in _ADMIT_FIRST_BODY_PATHS or settings.request_deadline_s <= 0:
        return None
    arrived = scope.get("state", {}).get("started", time.monotonic())
    return arrived + settings.request_deadline_s


class RequestBodyMiddleware:
    """Bound request-body memory before any parse: an over-cap body gets the fixed 413; every body
    holds per-replica budget bytes (waiting unread up to REQUEST_QUEUE_WAIT_S, then 503) until its
    response ends. `/v1/chat*` takes the budget in its handler; stalled reads end at the deadline."""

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
                    # After the last body message a receive only awaits disconnect: never bounded.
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
    """Attach correlation state without a response-body queue, so stream deadlines and cleanup
    include receiver backpressure."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            state = scope.setdefault("state", {})
            state["request_id"] = uuid.uuid4().hex[:12]
            state["started"] = time.monotonic()
        await self.app(scope, receive, send)


# Identity is outermost (added last), so body-middleware refusals carry the request id.
app.add_middleware(RequestBodyMiddleware)
app.add_middleware(RequestIdentityMiddleware)


_framework_openapi = app.openapi


def _openapi_with_chat_body() -> dict:
    """The framework schema plus the /v1/chat* body, which those handlers validate themselves;
    generated by FastAPI from a probe app, so it matches a real body parameter."""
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
    """RED outcome for every error-handler response, once per request: non-product paths and
    endpoints that already recorded are skipped."""
    if getattr(request.state, "red_recorded", False):
        return
    # A body refused mid-read: the middleware's envelope replaces the framework's.
    gate = getattr(request.state, "body_gate", None)
    if gate is not None and gate.refusal is not None and not body_refusal:
        return
    # getattr: synthetic requests (tests) carry no URL; telemetry then skips.
    url = getattr(request, "url", None)
    path = getattr(url, "path", "") if url is not None else ""
    endpoint = endpoint_for_path(path)
    if endpoint is None:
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
    """RED record for endpoint-leg outcomes; marks the request so the error handler does not
    double-count the AppError that follows."""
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
    # Fixed message: exc.detail comes from framework internals and must never reach a client.
    if exc.status_code == 400:
        # Starlette's body-parse failure (invalid UTF-8): same fixed envelope, never `detail`.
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
    """(code, message) of a body-validation failure, shared by the framework handler and /v1/chat*;
    messages state configured limits only, never input text."""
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


# Router 404/405 raise Starlette's HTTPException, missed by the FastAPI handler: key by status.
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
    """Prometheus text exposition for UWM scrapes. Opt-in via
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
    """Rerank-leg readiness via the startup 1x1 score probe, off-loop, bounded by its timeout.
    Both outcomes are cached for health_rerank_ttl_s so a kubelet tick is not a GPU request."""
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


# Served on purpose (serve and signal); the recovery is the disposal runbook's.
_SERVING_BUILD_TOMBSTONED = (
    "serving_build_tombstoned: the serving alias names a build that data disposal "
    "tombstoned; recovery: docs/ingest.md#tombstoned-serving-build"
)


async def evaluate_healthz() -> tuple[HealthzResponse, int]:
    """Readiness for GET /healthz: (body, status). Degraded is non-2xx since
    Kubernetes probes treat 200-399 as success; `empty` stays ready so deploy can precede ingest."""
    qdrant_ok = False
    embed_ok: bool | None = None
    try:
        base = settings.qdrant_url.rstrip("/")
        # Pooled async client only (a sync GET would stall the loop); each scrape opens and closes
        # its own connection, so none idles in the shared pool.
        resp = await http.get(
            f"{base}/readyz",
            timeout=settings.health_qdrant_timeout_s,
            headers={"Connection": "close"},
        )
        qdrant_ok = resp.status_code == 200 and resp.text.strip().lower() == "all shards are ready"
        if not qdrant_ok:
            # Upstream bodies stay out of logs and client bodies; the status code is the diagnosis.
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

    # Uncached: probes must see an alias rollback or a degraded contract immediately.
    representation = "unknown"
    serving_warning: str | None = None
    try:
        assert serving_gate is not None, "lifespan must initialize the serving gate"
        generation = await serving_gate.generation(
            qdrant, settings, extraction_rules_version(), fresh=True
        )
        representation = generation.outcome
        if generation.servable and generation.retirement is not None:
            serving_warning = _SERVING_BUILD_TOMBSTONED
    except Exception as exc:  # noqa: BLE001 — exotic doubles report unknown
        log.warning(json_log("healthz", "health", representation_error=type(exc).__name__))

    # Rerank fails search closed on exhaustion, so an enabled-but-down leg makes the pod unready;
    # disabled leaves readiness untouched.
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
            serving_warning=serving_warning,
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
    """Process liveness: always 200 while the event loop is
    serving. Data-serving readiness lives in /healthz — a non-servable
    generation must never restart an otherwise healthy process, so the
    livenessProbe points here and the readinessProbe at /healthz."""
    return {"status": "alive"}


@app.post("/v1/search", response_model=SearchResponse)
async def v1_search(request: Request, req: SearchRequest, response: Response) -> SearchResponse:
    request_id = request.state.request_id
    started = time.monotonic()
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


async def v1_where_used(request: Request, req: WhereUsedRequest) -> WhereUsedResponse:
    """Every stored chunk that holds one exact name, grouped, with the coverage line
    (agent/where_used.py): no model, embed or rerank call. Added by the lifespan only while
    NAME_SWEEP_ENABLED is on; logs and spans carry counts, never the name or text."""
    request_id = request.state.request_id
    started = time.monotonic()
    root_span = start_span(
        tracer,
        "v1.where_used",
        context=parent_context(request.headers),
        kind=SpanKind.SERVER,
        attributes={"http.request_id": request_id},
    )
    with _request_span(request, root_span, "where_used", started) as owner:
        await _admit(owner)
        return await _within_deadline(owner, _where_used_response(owner, req))


async def _where_used_response(owner, req):
    request_id, started = owner.request.state.request_id, owner.started
    physical = bound_settings(await serving_generation()).qdrant_collection
    index = await where_used.phrase_index_state(qdrant, physical)
    if index == "unreadable":
        log.warning(json_log(request_id, "where_used", outcome="index_unreadable"))
        raise AppError(503, where_used.UNREADABLE_INDEX_CODE, where_used.UNREADABLE_INDEX_MESSAGE)
    if index != "present":
        log.warning(json_log(request_id, "where_used", outcome="no_phrase_index", index=index))
        raise AppError(422, where_used.NO_INDEX_CODE, where_used.NO_INDEX_MESSAGE)
    try:
        result = await name_sweep(
            qdrant, physical, req.name, where_used.sweep_limits(settings),
            scope=sweep_scope(req.product, req.version, req.doc_id),
            prefixes=where_used.sweep_prefixes(settings),
        )
    except Exception as exc:
        _span_error(owner.span, exc)
        log.error(json_log(request_id, "where_used", error=error_type(exc)))
        raise AppError(502, "upstream_error", "retrieval failed") from exc
    owner.span.set_attributes({"rag.where_used.chunks": result.chunks, "rag.where_used.cut": result.cut})
    log.info(
        json_log(
            request_id,
            "where_used",
            outcome="ok",
            chunks=result.chunks,
            groups=len(result.groups),
            documents=result.documents,
            candidates=result.candidates,
            pages=result.pages,
            cut=result.cut,
            elapsed_ms=int((time.monotonic() - started) * 1000),
        )
    )
    return where_used.response(request_id, result)


def _add_where_used_route() -> BaseRoute:
    app.router.add_api_route(
        where_used.PATH, v1_where_used, methods=["POST"], response_model=WhereUsedResponse,
        include_in_schema=False,
    )
    return app.router.routes[-1]


def _remove_route(route: BaseRoute) -> None:
    with contextlib.suppress(ValueError):
        app.router.routes.remove(route)


def evidence_service() -> EvidenceService:
    """The exact-evidence service, built at call time so seams swap as for core_deps()."""
    return EvidenceService(qdrant, settings, evidence_access)


async def _mint_references(
    request_id: str, generation: ServingGeneration, hits: list[SearchHit]
) -> dict[str, str]:
    """Best-effort exact-read references for served hits; a fault yields `reference: null`."""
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
    # The first page lists the gate-validated build; a cursor page is pinned to its own build.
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

# Orchestration shared by /v1/answer and /v1/chat, so a gate cannot be fixed on one route
# only; each route supplies its endpoint label, log action names and wire frames.


def _require_reasoning_model(request_id: str, action: str) -> None:
    """Fail fast before retrieval unless the reasoning model is configured; fixed client message,
    exception text to the log only."""
    try:
        assert_reasoning_model(settings)
    except RuntimeError as exc:
        log.warning(json_log(request_id, action, error=error_type(exc)))
        raise AppError(503, "not_configured", "reasoning model is not configured") from exc


def require_offered_effort(effort: ReasoningEffort | None) -> None:
    """Refuse an effort the served template does not accept before any retrieval or model call,
    so it is never reported as a model outage."""
    if effort is not None and effort not in settings.reasoning_efforts():
        raise AppError(
            422, "unsupported_reasoning_effort", "the reasoning effort is not offered by this deployment"
        )


def require_research_mode(requested: bool | None) -> None:
    """Refuse `research_mode` while RESEARCH_MODE_ENABLED is off (ADR-0013), before any
    retrieval or model call."""
    if requested is not None and not settings.research_mode_enabled:
        raise AppError(
            422, "research_mode_disabled", "research mode is not enabled on this deployment"
        )


def require_tool_research(request: Request, req: ChatRequest) -> bool:
    """Whether this turn runs the tool-research stage (ADR-0017 D1, D4, D6), decided before
    any retrieval or model call. The first refusal is the same for a deployment with the mode
    off, a request without the mode's own secret and one audit tag (the z/OS read's secret is
    not the mode's) and a deployment with no tool to use, so a caller that bypasses the Pipe
    learns nothing from the later ones."""
    if req.tool_research is None:
        return False
    if (
        not settings.tool_research_enabled
        or _tool_research_tag(request) is None
        or not _mode_catalogue()
    ):
        raise AppError(
            422, "tool_research_disabled", "tool research is not enabled on this deployment"
        )
    # A request that names the field is compared with the mode's secret and no other: the
    # ordinary read's gate is closed for it, so an explicit false is an ordinary turn that
    # plans no read.
    request.state.zos_read_tag, request.state.zos_read_decided = None, True
    if not req.tool_research:
        return False
    if req.research_mode:
        raise AppError(
            422, "research_modes_exclusive", "research_mode and tool_research are exclusive"
        )
    if not req.stream:
        raise AppError(
            422, "tool_research_stream_only", "tool research needs a streaming request"
        )
    request.state.tool_research_turn = True
    return True


def _embed_input_refusal(owner: _RequestSpan, endpoint: str, exc: Exception) -> AppError | None:
    """The fixed 422 when the embedder refused an over-bound input pre-model, else None."""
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
    """Terminal observation for a failed retrieval leg; returns the same "retrieval failed" error
    on every endpoint, for the caller to raise from `exc`. A leg that fails after its request
    has ended (stream work that outlasted `_stop_work`) records nothing: the request has its
    record, and its span is closed."""
    if owner.ended:
        return AppError(502, "upstream_error", "retrieval failed")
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
    """Run the shared core for a JSON response: a model failure is "answer failed" (a model
    timeout the 504 model_timeout), a prompt-budget overflow the 422 budget contract, a
    prompt-build failure an internal 500."""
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
    """Terminal observation of a stream that failed after headers (budget, deadline or model
    timeout, else upstream); the alert carries a fixed reason label, never response text."""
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
    """Fixed (code, message) of a stream's terminal error frame: `model_timeout` for an expired
    model wait, else the generic failure; never exception text."""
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
) -> AsyncGenerator[str]:
    """The one SSE generator behind /v1/answer and /v1/chat; the route supplies the wire frames.
    Closed before a final or error frame, the turn is recorded as generation_incomplete."""
    core_events = execute_answer_core_stream(
        core_input, deps, parent_span=owner.span, on_answer=owner.answer_begins
    )
    bounded = _deadline_iter(owner, core_events)
    try:
        async for item in bounded:
            if item["type"] == "token":
                delta = item["delta"]
                if item.get("ttft_ms") is not None:
                    # A model token (the read notice carries none): the keepalive window closes.
                    owner.answer_started = True
                if delta:
                    yield token_frame(delta)
            elif item["type"] == "final":
                owner.stream_terminal = True
                for frame in final_frames(item["output"]):
                    yield frame
    except Exception as exc:  # noqa: BLE001 — streaming SSE generator traps upstream error
        owner.stream_terminal = True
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
             **_zos_fields(owner.request, output), **_stage_fields(owner.request)}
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
    # One SERVER span per request, started before the fail-fast gates so rejections share the
    # trace; for SSE it ends inside the generator so the LLM stage stays its child.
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
    rsc = resources()
    bound = await serving_settings()
    llm_model = settings.require_reasoning_model()

    # Retrieval and LLM legs guarded separately: one fault maps to one code on every endpoint.
    deps = replace(core_deps(rsc), settings=bound)
    try:
        # Make the root current for the retrieval leg so retrieve.* spans join this trace (it is
        # not created as current: the SSE generator outlives this block).
        with use_span(root_span, end_on_exit=False):
            # One literal search of the derived query, then the answer-path stage owner.
            found = await retrieve_for_answer(
                SearchPlan("literal", derive_retrieval_query(req.query, bound)),
                AnswerCoreInput(query=req.query, product=req.product, version=req.version),
                deps, root_span, deadline_left=owner.remaining,
            )
            hits, kind, timings = found.hits, found.kind, found.timings
    except Exception as exc:
        raise _retrieval_failed(owner, "answer", "answer", exc) from exc

    _keep_stage_counts(owner.request, found)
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
        identifier_lookups=found.identifier_lookups,
        read_whole=found.read_whole,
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
        ), {**_zos_fields(request, output), **_stage_fields(request)})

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
    """UI-agnostic rating of one recorded answer (ADR-0005 amendment of
    ADR-0003): Open WebUI's repository rating Action posts here, with no
    credential, like the docs Pipe's /v1/chat. The body, its validation, the
    fixed codes and the store call are the rating contract's
    (mainframe_rag.feedback.rating). No rater identity: a caller-asserted user
    proves nothing on this port (ADR-0005 D5)."""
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
    # Body read after admission and the body budget, parsed off-loop; raw bytes dropped once
    # validated. A comment because the docstring is the published OpenAPI description.
    request_id = getattr(request.state, "request_id", uuid.uuid4().hex[:12])
    started = getattr(request.state, "started", time.monotonic())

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
    """Body budget, read and validation of one admitted chat in its slot and deadline; bytes stay
    local (never cached on the long-lived Request) and parse in a worker thread."""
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
    """The framework's JSON-body handling for `ChatRequest`, with the same fixed 422 refusals."""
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
    """Add image counts to an image turn's log fields; never bytes, hashes or transcripts."""
    if images is not None:
        fields.update(images.log_fields())
    return fields


def _chat_json(
    images: TurnImages | None, body: ChatCompletionsResponse, extra: dict | None = None
):
    """A buffered chat response, plus `image_reads` or z/OS fields (ADR-0012) on those turns."""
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
    """The terminal OpenAI chunks of a chat stream (citations, finish with metadata, [DONE]),
    with their side effects in fixed order."""
    root_span = owner.span
    request_id = owner.request.state.request_id
    if not output.hits:
        yield format_openai_chunk(chat_id, llm_model, delta_content=output.answer)
        extra_meta = {**_answer_metadata(output, hits=[]), **_zos_fields(owner.request, output),
                      **_research_fields(owner.request), **_stage_fields(owner.request)}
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
        if settings.answer_currency_line_enabled and (
                lines := currency_lines(output.citations, output.hits)):
            # its own delta before the list, so a client still reads the last delta as that list
            yield format_openai_chunk(chat_id, llm_model, delta_content=currency_text(lines))
        cites_delta = "\n\n**Citations:**\n" + "\n".join(f"- {c}" for c in output.citations)
        yield format_openai_chunk(chat_id, llm_model, delta_content=cites_delta)

    _alert_finish_reason_non_stop(request_id, output.finish_reason)
    extra_meta = {**_answer_metadata(output, hits=[h.model_dump() for h in output.hits]),
                  **_zos_fields(owner.request, output), **_research_fields(owner.request),
                  **_stage_fields(owner.request)}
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


@dataclass(frozen=True)
class _ChatLocal:
    """What a chat turn's local checks decided: the validated turn, the deps bound to the
    serving generation, and the model the response reports."""

    turn: PreparedChatTurn
    deps: AnswerCoreDeps
    llm_model: str


async def _prepare_chat_local(
    owner: _RequestSpan, messages: list[ChatMessage], splunk_context: str | None
) -> _ChatLocal:
    """What the agent decides alone about a chat turn, each an ordinary HTTP error: the turn's
    validation, the configured reasoning model, the serving gate. Nothing here waits on the
    model, the embedder or the z/OS bridge."""
    request_id = owner.request.state.request_id
    turn = prepare_chat_request(request_id, messages, splunk_context)
    _require_reasoning_model(request_id, owner.endpoint)
    # `model` reports what ran (always the reasoning model); the caller field is ignored.
    llm_model = settings.require_reasoning_model()

    rsc = resources()
    deps = await serving_deps(rsc)
    return _ChatLocal(turn, deps, llm_model)


def _require_embed_legs(
    owner: _RequestSpan, local: _ChatLocal, splunk_context: str | None
) -> None:
    """A streaming chat turn's embed-bound refusal that needs no model call, before the
    headers: each text the first retrieval will embed that is already known (the follow-up's
    anchor and every acronym-expanded form; not a condensed query, not an image turn's), checked
    as the embedder checks its leg, with the 422, record and log line of the buffered route."""
    prefix = settings.dense_query_prefix
    source = AnswerCoreInput(
        query=local.turn.query, messages=local.turn.messages, splunk_context=splunk_context,
        is_chat=True,
    )
    for query in local_search_queries(source, local.deps.settings):
        texts = [f"{prefix}{text}" for text in embedded_texts(local.deps.settings, query)]
        try:
            require_embed_inputs_within(texts, settings.embed_max_input_chars)
        except EmbedInputTooLarge as exc:
            raise _retrieval_failed(
                owner, owner.endpoint, f"{owner.endpoint}_retrieval", exc
            ) from exc


async def _prepare_chat_remote(
    owner: _RequestSpan,
    local: _ChatLocal,
    messages: list[ChatMessage],
    *,
    splunk_context: str | None,
    product: str | None,
    version: str | None,
    temperature: float | None = None,
    reasoning_effort: ReasoningEffort | None = None,
    images: tuple[TurnImage, ...] = (),
    research_mode: bool = False,
    tool_research: bool = False,
    on_step: Callable[[str, str], None] | None = None,
) -> AnswerCoreInput:
    """The rest of a chat turn up to the answer core: every wait on the model, the embedder or
    Qdrant before the answer.

    `images` (/v1/chat*) are each read once and join what retrieval searches. A retrieval-leg
    failure is recorded here (`owner.endpoint`) and raised as AppError. `on_step` (a stream) is
    told when the search starts, and each planning call and follow-up search of research
    mode's stage as it starts and ends; the caller states the end of the last open step."""
    turn, deps = local.turn, local.deps

    turn_images = (
        await _read_turn_images(owner, deps, images, turn.query) if images else None
    )

    owner.request.state.feedback_query = turn.query
    _mark_observation_history(owner.request, messages)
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
        tool_research=tool_research,
    )
    # An image turn searches typed text plus image reads, as the active message, so
    # condensation, anchoring and the identifier bypass see it.
    search_input = core_input
    if turn_images is not None:
        core_input.images = turn_images
        # The body cap counts caller text only; the search turn gets the room history leaves.
        room = settings.chat_max_body_chars - chat_body_chars(list(turn.history), splunk_context)
        searched = turn_images.search_text(room)
        if searched and searched != turn.query:
            search_input = replace(
                core_input,
                query=searched,
                messages=[*turn.history, ChatMessage(role="user", content=searched)],
            )

    if on_step is not None:
        on_step("search", "started")
    try:
        with use_span(owner.span, end_on_exit=False):
            plan = await plan_search(search_input, deps, parent_span=owner.span)
            found = await retrieve_for_answer(
                plan, search_input, deps, owner.span, on_step=on_step,
                deadline_left=owner.remaining,
            )
    except Exception as exc:
        raise _retrieval_failed(owner, owner.endpoint, f"{owner.endpoint}_retrieval", exc) from exc

    core_input.hits = found.hits
    core_input.query_kind = found.kind
    core_input.timings = found.timings
    core_input.search_query = plan.search_text
    core_input.identifier_lookups = found.identifier_lookups
    core_input.read_whole = found.read_whole
    _keep_stage_counts(owner.request, found)
    if found.research_searches is not None:
        owner.request.state.research_searches = found.research_searches
    if tool_research:
        core_input.searched_texts = tuple(
            text for text in (plan.anchor, plan.query) if text is not None
        )
    return core_input


async def _read_turn_images(
    owner: _RequestSpan, deps: AnswerCoreDeps, images: tuple[TurnImage, ...], question: str,
) -> TurnImages:
    """Read each distinct image once with the reasoning model, in the slot and deadline. A failed
    read is tolerated when the turn has typed text; an image-only turn with nothing read fails."""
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


def _record_in_stream_error(owner: _RequestSpan, exc: AppError) -> None:
    """What `_request_span` and `app_error_handler` do for an AppError raised before the
    headers, for one raised inside a stream: the span status (5xx only), the one log line and
    the RED outcome by code, each only when the failing leg has not recorded itself."""
    request = owner.request
    if getattr(request.state, "red_recorded", False):
        return
    if exc.status >= 500:
        _span_error(owner.span, exc)
    log.warning(
        json_log(request.state.request_id, owner.endpoint, error=error_type(exc), code=exc.code)
    )
    _record_handler_error(request, exc.code)


class _StepFrames:
    """The live progress of one streaming chat turn (ADR-0017 D6): a frame when a step starts
    and, unless it ends the turn, a frame when it ends, with one number per step. The answer
    call has its start only, and a step that fails the turn has no end frame: the error frame
    follows its start. No frame is written after the fact. At most one step is open; a step
    that starts ends the one before it. `emit` None (frames off) only counts."""

    def __init__(self, emit: Callable[[str], None] | None, chat_id: str, model: str) -> None:
        self._emit = emit
        self._chat_id = chat_id
        self._model = model
        self._number = 0
        self._open: str | None = None

    def __call__(self, kind: str, state: str) -> None:
        self.close()
        if state == "started":
            self._number += 1
            self._open = kind
            self._frame(kind, state)

    def close(self) -> None:
        """State the open step, if any, as ended."""
        if self._open is not None:
            kind, self._open = self._open, None
            self._frame(kind, "done")

    def _frame(self, kind: str, state: str) -> None:
        if self._emit is not None:
            self._emit(format_openai_progress(self._chat_id, self._model, self._number, kind, state))


# Queued after a turn's last progress frame: its work before the answer has ended.
_WORK_ENDED = object()


def _chat_stream_first(req, owner: _RequestSpan, effort, local: _ChatLocal, *, tool_research: bool):
    """The response of a streaming chat turn, started once the request is validated and
    admitted: everything that waits on the model, the embedder, Qdrant or the z/OS bridge runs
    inside it (`_chat_stream`), under the keepalive."""
    frames: asyncio.Queue = asyncio.Queue()
    # Progress frames: a tool-research turn by its mode alone; any other turn while the
    # stream-progress switch is on. The keepalive is every streaming chat turn's.
    stated = tool_research or settings.chat_stream_progress_enabled
    steps = _StepFrames(
        frames.put_nowait if stated else None,
        f"chatcmpl-{owner.request.state.request_id}", local.llm_model,
    )
    owner.before_answer = True
    return owner.stream(
        _chat_stream(req, owner, effort, local, steps, frames, tool_research=tool_research),
        keepalive=True,
        media_type="text/event-stream",
    )


async def _chat_stream(
    req, owner: _RequestSpan, effort, local: _ChatLocal, steps: _StepFrames,
    frames: asyncio.Queue, *, tool_research: bool,
) -> AsyncIterator[str]:
    """One streaming chat turn after its headers. The work before the answer (image reads,
    condensation, the first retrieval, a stage, a z/OS read) runs as one task while this
    generator forwards its progress frames, within the request deadline. A failure of that
    work ends the stream with the one error frame carrying the code and message its HTTP
    error has, then [DONE], and the turn is recorded as the HTTP error is; a leg that raises a
    cancellation nobody asked for is the fixed `internal` failure. The work is cancelled
    before that frame and has ended by then, unless it takes longer to unwind than
    `_stop_work` waits: it is then left behind and records nothing. Closing the stream (the
    client left) cancels the work the same way. Then the answer core streams as on every
    route; the turn is an answer from where the core calls the model
    (`_RequestSpan.answer_begins`), and until then a client that leaves left before one."""
    request = owner.request
    request_id = request.state.request_id
    chat_id = f"chatcmpl-{request_id}"
    llm_model, deps = local.llm_model, local.deps

    async def before_answer() -> AnswerCoreInput:
        try:
            core_input = await _prepare_chat_remote(
                owner, local, req.messages, splunk_context=req.splunk_context,
                product=req.product, version=req.version, temperature=req.temperature,
                reasoning_effort=effort, images=req.images,
                research_mode=bool(req.research_mode), tool_research=tool_research,
                on_step=steps,
            )
            steps.close()
            owner.query_class = core_input.query_kind or "unknown"
            owner.hits = len(core_input.hits or [])
            if tool_research:
                # Step 0 is the ordinary read of the user's own question, made in the mode
                # only while the mode may read z/OS at all (dataset_read offered) and logged
                # with the turn's tag. It is skipped when no time is left before the answer
                # reserve, and bounded by it otherwise.
                if "dataset_read" in _mode_catalogue():
                    await _attach_zos_observation(
                        owner, core_input, core_input.query,
                        step=0, timeout_s=read_bound(settings, owner.remaining), on_step=steps,
                        tag=_tool_research_tag(request),
                    )
                await _attach_tool_research(owner, core_input, deps, on_step=steps)
                # A manuals search of the stage may have added hits and retrieval time.
                owner.hits = len(core_input.hits or [])
            else:
                await _attach_zos_observation(
                    owner, core_input, core_input.query, on_step=steps
                )
            return core_input
        finally:
            frames.put_nowait(_WORK_ENDED)

    work = asyncio.ensure_future(before_answer())
    failure: AppError | None = None
    core_input: AnswerCoreInput
    try:
        while True:
            budget = owner.remaining()
            try:
                if budget is None:
                    item = await frames.get()
                else:
                    async with asyncio.timeout(budget) as scope:
                        item = await frames.get()
            except TimeoutError:
                if budget is None or not scope.expired():
                    raise
                # The work ends first: no step may start after the terminal frame, and the
                # frame's delivery window opens only once it is ready to be sent.
                await _stop_work(work)
                # A leg that failed while it was being stopped is the turn's failure, as it
                # was the HTTP error's: one failure in the frame and in the record.
                failed = work.exception() if work.done() and not work.cancelled() else None
                failure = failed if isinstance(failed, AppError) else _deadline_error(owner)
                owner.deadline_failed()
                break
            if item is _WORK_ENDED:
                break
            yield item
        if failure is None:
            try:
                core_input = work.result()
            except AppError as exc:
                failure = exc
            except (Exception, asyncio.CancelledError) as exc:
                # A cancellation here is a leg's own: only `_stop_work` cancels the work, and a
                # client that left cancels this generator at a wait, not at a finished task.
                if isinstance(exc, asyncio.CancelledError) and _being_cancelled():
                    raise
                # The fixed-text boundary of the stream. As before the headers: the trace stays in the server log, the span is marked,
                # the outcome is `internal`, and the client gets the fixed envelope's text.
                _span_error(owner.span, exc)
                log.error(json_log(request_id, "unhandled", error=error_type(exc)), exc_info=exc)
                _record_handler_error(request, "internal")
                failure = AppError(500, "internal", "internal error")
    finally:
        await _stop_work(work)
    if failure is not None:
        owner.stream_terminal = True
        _record_in_stream_error(owner, failure)
        yield format_openai_error(failure.code, failure.message)
        yield format_openai_done()
        return

    steps("answering", "started")
    while not frames.empty():
        item = frames.get_nowait()
        if item is not _WORK_ENDED:
            yield item
    kind, timings = core_input.query_kind or "unknown", core_input.timings or {}
    images = core_input.images
    answer = _stream_answer_core(
        core_input,
        deps,
        owner,
        endpoint="chat",
        action="chat_stream",
        kind=kind,
        hit_count=len(core_input.hits or []),
        token_frame=lambda delta: format_openai_chunk(chat_id, llm_model, delta_content=delta),
        final_frames=lambda output: _chat_final_frames(
            owner, chat_id, kind, timings, llm_model, output, images
        ),
        error_frames=lambda code, message: (
            format_openai_error(code, message), format_openai_done()
        ),
    )
    try:
        async for frame in answer:
            yield frame
    finally:
        await answer.aclose()


async def _chat_response(req, response, owner):
    root_span = owner.span
    request_id = owner.request.state.request_id
    started = owner.started
    effort = (req.reasoning_effort if req.reasoning_depth is None
              else settings.reasoning_depth_effort(req.reasoning_depth))
    require_offered_effort(effort)
    if require_state_of_play(req):
        return _state_of_play_response(req, owner, effort)
    require_research_mode(req.research_mode)
    tool_research = require_tool_research(owner.request, req)
    if tool_research and settings.tool_research_deadline_s > 0:
        # The mode's own operation deadline (ADR-0017 D6) bounds the turn from here on.
        owner.rebound(settings.tool_research_deadline_s)
    local = await _prepare_chat_local(owner, req.messages, req.splunk_context)
    if req.stream:
        if not req.images:
            _require_embed_legs(owner, local, req.splunk_context)
        # The response starts here, before anything that waits on the model, the embedder,
        # Qdrant or the z/OS bridge (ADR-0017 D6): that work runs inside the stream.
        return _chat_stream_first(req, owner, effort, local, tool_research=tool_research)
    # A buffered answer is one JSON document with a real status (never a tool-research turn:
    # `tool_research_stream_only`).
    deps, llm_model = local.deps, local.llm_model
    core_input = await _prepare_chat_remote(
        owner,
        local,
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
    images = core_input.images
    await _attach_zos_observation(owner, core_input, core_input.query)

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
        ), {**_zos_fields(owner.request, output), **_research_fields(owner.request), **_stage_fields(owner.request)})

    content = output.answer
    # parse_answer moves script fences into `script`; buffered chat clients read only content,
    # so the script returns as one language-tagged fence. Streams keep raw deltas.
    if output.script is not None:
        content += f"\n\n```{output.script_lang or ''}\n{output.script}\n```"
    if output.citations:
        if settings.answer_currency_line_enabled:
            content += currency_text(currency_lines(output.citations, output.hits))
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
    ), {**_zos_fields(owner.request, output), **_research_fields(owner.request), **_stage_fields(owner.request)})


def require_state_of_play(req: ChatRequest) -> bool:
    """Whether this turn writes a state of play (docs/agent.md#state-of-play), decided before any
    model, search or z/OS call. Each refusal is a fixed 422; the mode reads chat text only, so
    research, tool research, images and a Splunk context are refused with it."""
    if req.state_of_play is None:
        return False
    if not settings.state_of_play_enabled:
        raise AppError(422, *state_of_play.DISABLED)
    if not req.state_of_play:
        return False
    if not req.stream:
        raise AppError(422, *state_of_play.STREAM_ONLY)
    if req.research_mode or req.tool_research or req.images or req.splunk_context is not None:
        raise AppError(422, "invalid_request", "request body failed validation")
    return True


def _state_of_play_response(req: ChatRequest, owner: _RequestSpan, effort):
    """A state of play: the chat is checked, framed and cut to the window before the headers,
    then one streamed model call. No serving gate, retrieval, embedding, history packing, z/OS
    read or feedback record; the request-size guard applied at validation."""
    request = owner.request
    request_id = request.state.request_id
    try:
        prepare_chat_turn(req.messages)
    except InvalidChatTurn as exc:
        log.warning(json_log(request_id, "invalid_chat_turn", reason=error_type(exc)))
        raise AppError(422, "invalid_request", "request body failed validation") from exc
    _require_reasoning_model(request_id, owner.endpoint)
    llm_model = settings.require_reasoning_model()
    cap = settings.state_of_play_max_tokens + settings.llm_thinking_reserve_tokens_simple
    try:
        draft = state_of_play.plan(
            req.messages, strip_zos=settings.state_of_play_zos_strip_enabled,
            room_tokens=settings.llm_max_model_len - cap - settings.llm_token_safety_margin,
        )
    except state_of_play.ObservationChat:
        raise AppError(422, *state_of_play.OBSERVATION_CHAT) from None
    except state_of_play.TooLargeForWindow:
        log.warning(json_log(request_id, "state_of_play", error="PromptBudgetExceeded"))
        raise AppError(
            422, "prompt_budget_exceeded", "prompt exceeds the model token budget"
        ) from None
    request.state.feedback_suppressed = True
    temperature = req.temperature if req.temperature is not None else settings.llm_temperature
    owner.before_answer = True
    return owner.stream(
        _state_of_play_stream(
            owner, draft, effort or settings.llm_reasoning_effort_simple, temperature, cap,
            llm_model,
        ),
        keepalive=True,
        media_type="text/event-stream",
    )


async def _state_of_play_stream(
    owner: _RequestSpan, draft: state_of_play.Draft, effort: str, temperature: float, cap: int,
    llm_model: str,
) -> AsyncIterator[str]:
    """The label first; the model's text whole once it has ended (a citations section of its own
    is removed, which needs all of it), then the coverage line and the carried-over citations;
    the final frame of an unverified draft. The keepalive holds the wait. A failure after the
    label is the stream's error frame (stream first)."""
    request_id = owner.request.state.request_id
    chat_id = f"chatcmpl-{request_id}"
    yield format_openai_chunk(chat_id, llm_model, delta_content=f"{state_of_play.LABEL}\n\n")
    owner.answer_begins()
    parts: list[str] = []
    finish: str | None = None
    ttft_ms: int | None = None
    events = core_deps().llm.stream(draft.messages, effort, temperature, cap)
    bounded = _deadline_iter(owner, events)
    try:
        async for item in bounded:
            if isinstance(item, ModelDone):
                finish, ttft_ms = item.finish_reason, item.ttft_ms
            else:
                parts.append(item.delta)
        if finish is None:
            raise TruncatedStreamError(len(parts), REASON_MISSING_FINISH)
    except Exception as exc:  # noqa: BLE001 - the stream's fixed-text boundary
        owner.stream_terminal = True
        _record_stream_failure(owner, "chat", "state_of_play", "unknown", 0, exc)
        yield format_openai_error(*stream_error_fields(exc))
        yield format_openai_done()
        return
    finally:
        await bounded.aclose()
        await events.aclose()
    owner.stream_terminal = True
    body = state_of_play.draft_body("".join(parts))
    # A draft the model did not finish, or left empty, is marked as an ordinary answer cut the
    # same way is; an empty one gets no coverage or citations, so it never reads as a draft.
    state = ("unverified_draft" if finish == "stop" and body.strip()
             else "generation_incomplete")
    if body.strip():
        yield format_openai_chunk(chat_id, llm_model, delta_content=draft.closing(body))
    _record_endpoint(owner.request, "chat", "ok", owner.started, hits=0, ttft_ms=ttft_ms,
                     llm_model=llm_model, verification_state=state)
    log.info(json_log(request_id, "chat", mode="state_of_play", stream=True,
                      finish_reason=finish, verification_state=state, **draft.log_fields()))
    yield format_openai_chunk(
        chat_id, llm_model, finish_reason=finish, extra=state_of_play.final_fields(state)
    )
    yield format_openai_done()
