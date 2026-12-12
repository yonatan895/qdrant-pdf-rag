# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""Shared answer pipeline for single-turn answer and OpenAI-compatible chat:
one budget, prompt, retrieval and inference logic.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncGenerator, Callable
from dataclasses import dataclass, replace
from itertools import zip_longest
from typing import Any, Literal, Protocol, TypedDict

from opentelemetry import trace
from opentelemetry.context import Context
from opentelemetry.trace import SpanKind, Status, StatusCode

from mainframe_rag.agent import (
    answer_expand,
    answer_research,
    answer_select,
    answer_whole,
    identifier_lookups,
)
from mainframe_rag.agent.answer import (
    REASON_MALFORMED_FRAME,
    REASON_MISSING_FINISH,
    ParsedAnswer,
    PreparedPrompt,
    PromptBudgetExceeded,
    PromptEvidence,
    SuppliedExcerpt,
    TruncatedStreamError,
    VerificationState,
    assert_reasoning_model,
    build_chat_messages,
    build_messages,
    classify_query_complexity,
    coding_mode_applies,
    condense_query,
    names_identifier,
    parse_answer,
    spl_mode_applies,
    verification_state_for,
)
from mainframe_rag.agent.answer_tools import ToolLedger
from mainframe_rag.agent.chat_turn import (
    chat_body_chars as chat_body_chars,  # noqa: PLC0414 — preserve the existing helper import
)
from mainframe_rag.agent.chat_turn import is_unsearchable_query, prepare_chat_turn
from mainframe_rag.agent.core_ports import (
    AnswerModel,
    IdentifierLookup,
    ModelDone,
    ModelToken,
    PromptBuilder,
    RetrievalResult,
    Retriever,
    StoredChunkReader,
)
from mainframe_rag.agent.images import TurnImages, image_count
from mainframe_rag.agent.live_state import ZosObservation
from mainframe_rag.agent.user_message import derive_retrieval_query
from mainframe_rag.config import REASONING_EFFORTS, ReasoningEffort, Settings
from mainframe_rag.logs import error_type
from mainframe_rag.ports import ChatMessage, Tokenizer, TokenUsage
from mainframe_rag.retrieve.filters import parse_query
from mainframe_rag.retrieve.hebrew import marker_prefixes
from mainframe_rag.retrieve.query import SearchHit, window_slot
from mainframe_rag.retrieve.screen import screen_query
from mainframe_rag.tracing import bind_module_tracer, start_as_current_span

VALID_REASONING_EFFORTS: frozenset[ReasoningEffort] = frozenset(REASONING_EFFORTS)

tracer: trace.Tracer = trace.get_tracer("mainframe-rag.agent")
bind_module_tracer(__name__, "tracer", "mainframe-rag.agent")
log = logging.getLogger(__name__)

_EMPTY_ANSWER_MAX_TERMS = 5


def empty_hits_answer(query: str) -> str:
    """Message for the no-hits path; identifier queries name the missing codes (capped).

    Not an unfiltered-serve fallback: that would serve the must_not sibling.
    """
    ids = parse_query(query)
    terms = ids.message_ids + ids.doc_ids + ids.members
    if not terms:
        return "No supporting manual excerpts were found for this question."
    shown = ", ".join(terms[:_EMPTY_ANSWER_MAX_TERMS])
    if len(terms) > _EMPTY_ANSWER_MAX_TERMS:
        shown += f", +{len(terms) - _EMPTY_ANSWER_MAX_TERMS} more"
    return f"No manual excerpts carry {shown}."


@dataclass
class AnswerCoreInput:
    query: str
    messages: list[ChatMessage] | None = None
    product: str | None = None
    version: str | None = None
    splunk_context: str | None = None
    temperature: float | None = None
    is_chat: bool = False
    hits: list[SearchHit] | None = None
    query_kind: str | None = None
    timings: dict[str, int] | None = None
    reasoning_effort: ReasoningEffort | None = None
    # The condensed query of a chat follow-up; None: the message's own retrieval query.
    search_query: str | None = None
    # The latest user message's images and their reads (/v1/chat only).
    images: TurnImages | None = None
    # Per-request research mode opt-in (ADR-0013, /v1/chat* only).
    research_mode: bool = False
    # This turn's z/OS dataset read (ADR-0012, Docs routes only).
    zos: ZosObservation | None = None
    # Fixed line opening a follow-up's answer in an observation-bearing chat.
    answer_notice: str | None = None
    # Per-request tool-research opt-in (ADR-0017, streaming /v1/chat* only), the texts the
    # turn searched, and the stage's ledger once it ran (it then replaces `zos`).
    tool_research: bool = False
    searched_texts: tuple[str, ...] = ()
    tool_ledger: ToolLedger | None = None
    # The turn's identifier lookups (IDENTIFIER_LOOKUPS_ENABLED); None when none ran.
    identifier_lookups: identifier_lookups.LookupOutcome | None = None
    # The turn's read-whole stage (READ_WHOLE_ENABLED); None when it did not run.
    read_whole: answer_whole.WholeOutcome | None = None


class ComplexityClassifier(Protocol):
    """The complexity seam: `classify_query_complexity`'s shape."""

    def __call__(self, query: str, hebrew_prefixes: tuple[str, ...] = (), /) -> str: ...


@dataclass
class AnswerCoreDeps:
    settings: Settings
    llm: AnswerModel
    retrieve: Retriever
    tokenizer: Tokenizer | None = None
    build_messages_fn: PromptBuilder[str] | None = None
    build_chat_messages_fn: PromptBuilder[list[ChatMessage]] | None = None
    classify_query_complexity_fn: ComplexityClassifier | None = None
    # Neighbour expansion reads (ANSWER_EXPAND_ENABLED); None: the stage falls back.
    neighbours: StoredChunkReader | None = None
    # Exact identifier lookups of a long message (IDENTIFIER_LOOKUPS_ENABLED); None: none run.
    lookup: IdentifierLookup | None = None


def _query_complexity(deps: AnswerCoreDeps, search_text: str) -> str:
    """The complexity class. The Hebrew words' prefixes are passed only while
    QUERY_HEBREW_MARKERS_ENABLED is on, so with the key off the seam is called as before."""
    classify_fn = deps.classify_query_complexity_fn or classify_query_complexity
    prefixes = marker_prefixes(deps.settings)
    return classify_fn(search_text, prefixes) if prefixes else classify_fn(search_text)


def _prepare_chat_input(input_data: AnswerCoreInput, settings: Settings) -> AnswerCoreInput:
    if not input_data.is_chat:
        return input_data
    turn = prepare_chat_turn(input_data.messages or [], settings, input_data.splunk_context)
    return replace(input_data, query=turn.query, messages=turn.messages)


class LLMChatError(Exception):
    """Raised when the LLM chat invocation fails."""

    def __init__(self, original: Exception) -> None:
        super().__init__(str(original))
        self.original = original


class RetrievalError(Exception):
    """Raised when the retrieval leg fails; mapped to /v1/search's 502 shape."""

    def __init__(self, original: Exception) -> None:
        super().__init__(str(original))
        self.original = original


async def resolve_search_query(
    input_data: AnswerCoreInput,
    deps: AnswerCoreDeps,
    parent_span: trace.Span | None = None,
) -> str:
    """The one owner of the follow-up condensation rule (CHAT_CONDENSE_ENABLED).

    Every other turn searches its derived retrieval query, never a model call."""
    input_data = _prepare_chat_input(input_data, deps.settings)
    history = _condensed_from(input_data, deps.settings)
    if history is not None:
        ctx = trace.set_span_in_context(parent_span) if parent_span is not None else None
        with start_as_current_span(tracer, "chat.condense", kind=SpanKind.CLIENT, context=ctx):
            return await condense_query(deps.llm, history, deps.settings)
    return derive_retrieval_query(input_data.query, deps.settings)


def _condensed_from(input_data: AnswerCoreInput, settings: Settings) -> list[ChatMessage] | None:
    """The messages a follow-up's search query is condensed from, else None."""
    messages = input_data.messages
    if input_data.is_chat and messages and len(messages) > 1 and settings.chat_condense_enabled:
        return messages
    return None


def local_search_queries(input_data: AnswerCoreInput, settings: Settings) -> list[str]:
    """What `plan_search` will search that needs no model call to know, in leg order: the
    derived retrieval query unless the follow-up is condensed, then the anchor."""
    input_data = _prepare_chat_input(input_data, settings)
    queries = (
        [] if _condensed_from(input_data, settings) is not None
        else [derive_retrieval_query(input_data.query, settings)]
    )
    anchor = _anchor_query(input_data, settings)
    return queries if anchor is None else [*queries, anchor]


type FollowUpMode = Literal["literal", "condensed", "anchored"]


@dataclass(frozen=True)
class SearchPlan:
    """What one turn searches: `query` always, `anchor` (previous user message) in
    `anchored` mode; `mode` is the text-free span label."""

    mode: FollowUpMode
    query: str
    anchor: str | None = None

    @property
    def search_text(self) -> str:
        return f"{self.anchor}\n{self.query}" if self.anchor is not None else self.query


def _anchor_query(input_data: AnswerCoreInput, settings: Settings) -> str | None:
    """The previous user message's retrieval query to anchor a follow-up, else None.

    Never for identifier or trap messages, an unsearchable antecedent, or the same text."""
    messages = input_data.messages or []
    if not (input_data.is_chat and settings.chat_followup_anchor_enabled and len(messages) > 1):
        return None
    literal = derive_retrieval_query(input_data.query, settings)
    if names_identifier(literal) or screen_query(literal, settings=settings) == "trap":
        return None
    earlier = next((m.content for m in reversed(messages[:-1]) if m.role == "user"), "")
    if is_unsearchable_query(earlier):
        return None
    earlier = earlier.strip()
    anchor = derive_retrieval_query(earlier, settings)
    if anchor == literal or screen_query(anchor, settings=settings) == "trap":
        return None
    return anchor


async def plan_search(
    input_data: AnswerCoreInput,
    deps: AnswerCoreDeps,
    parent_span: trace.Span | None = None,
) -> SearchPlan:
    """The one owner of what a turn searches, for the core branch and every chat route.

    The mode is set on `parent_span` for chat follow-ups as a fixed label, never text."""
    input_data = _prepare_chat_input(input_data, deps.settings)
    literal = derive_retrieval_query(input_data.query, deps.settings)
    query = await resolve_search_query(input_data, deps, parent_span)
    anchor = _anchor_query(input_data, deps.settings)
    mode: FollowUpMode = (
        "anchored" if anchor is not None else "condensed" if query != literal else "literal"
    )
    if parent_span is not None and input_data.is_chat and len(input_data.messages or []) > 1:
        parent_span.set_attribute("rag.followup_mode", mode)
    return SearchPlan(mode, query, anchor)


def _fuse_by_rank(
    literal: RetrievalResult, anchored: RetrievalResult, hit_limit: int,
) -> RetrievalResult:
    """Interleave two ranked lists literal-first, by rank: scores of different queries
    are not comparable."""
    limit = max(hit_limit, len(literal.hits), len(anchored.hits))
    seen: set[str] = set()
    hits: list[SearchHit] = []
    for pair in zip_longest(literal.hits, anchored.hits):
        for hit in pair:
            if hit is not None and hit.chunk_id not in seen:
                seen.add(hit.chunk_id)
                hits.append(hit)
    timings = dict(literal.timings)
    for key, value in anchored.timings.items():
        timings[key] = timings.get(key, 0) + value
    return RetrievalResult(hits[:limit], literal.kind, timings)


async def _retrieve_legs(
    plan: SearchPlan, source: AnswerCoreInput, deps: AnswerCoreDeps, limit: int | None,
) -> tuple[RetrievalResult, RetrievalResult | None]:
    """A plan's searches, unfused, run concurrently; either leg failing fails the turn."""
    async def _run_leg(query: str) -> RetrievalResult:
        if limit is None:
            return await deps.retrieve(
                query, product=source.product, version=source.version, settings=deps.settings,
            )
        return await deps.retrieve(
            query, product=source.product, version=source.version, settings=deps.settings,
            limit=limit,
        )

    if plan.anchor is None:
        return await _run_leg(plan.query), None
    literal_task = asyncio.create_task(_run_leg(plan.query))
    anchor_task = asyncio.create_task(_run_leg(plan.anchor))
    try:
        found, anchored = await asyncio.gather(literal_task, anchor_task)
    except BaseException:
        for task in (literal_task, anchor_task):
            if not task.done():
                task.cancel()
        await asyncio.gather(literal_task, anchor_task, return_exceptions=True)
        raise
    return found, anchored


def _fuse_legs(
    found: RetrievalResult, anchored: RetrievalResult | None, settings: Settings,
    limit: int | None,
) -> RetrievalResult:
    if anchored is None:
        return found
    return _fuse_by_rank(found, anchored, settings.answer_hit_limit if limit is None else limit)


async def retrieve_planned(
    plan: SearchPlan, source: AnswerCoreInput, deps: AnswerCoreDeps,
    limit: int | None = None,
) -> RetrievalResult:
    """Run a plan's retrieval, fused literal-first; `limit`, when given, replaces
    `answer_hit_limit` for each leg and the fused cut."""
    found, anchored = await _retrieve_legs(plan, source, deps, limit)
    return _fuse_legs(found, anchored, deps.settings, limit)


async def retrieve_for_answer(
    plan: SearchPlan,
    source: AnswerCoreInput,
    deps: AnswerCoreDeps,
    parent_span: trace.Span | None = None,
    *,
    on_step: Callable[[str, str], None] | None = None,
    deadline_left: Callable[[], float | None] | None = None,
) -> RetrievalResult:
    """The hits one answer turn is packed from: retrieval, candidate selection or research,
    identifier lookups, neighbour expansion, then read whole, each behind its flag. Neither
    selection, expansion nor read-whole failures fail the turn (a research follow-up search
    failure does); `parent_span` gets fixed labels and counts, never text. `on_step` (a chat
    stream) is handed to research mode's stage; `deadline_left` (the request's remaining
    seconds) bounds read whole."""
    found, stage_deadline = await _retrieve_selected(plan, source, deps, parent_span)
    if deps.settings.research_mode_enabled and source.research_mode:
        offered, fallback = found.select_offered, found.select_fallback
        found, research = await answer_research.run_research(
            plan, found, source, deps, parent_span, span_tracer=tracer, on_step=on_step,
            stage_deadline=stage_deadline,
        )
        found = replace(found, research_searches=research.searches, select_offered=offered,
                        select_fallback=fallback)
    if deps.settings.identifier_lookups_enabled and deps.lookup is not None:
        found = await identifier_lookups.run_identifier_lookups(
            source.query, found, lookup=deps.lookup, product=source.product,
            version=source.version, settings=deps.settings, parent_span=parent_span,
        )
    ctx = trace.set_span_in_context(parent_span) if parent_span is not None else None
    if deps.settings.answer_expand_enabled:
        with start_as_current_span(
            tracer, "answer.expand", kind=SpanKind.CLIENT, context=ctx,
            attributes={"rag.expand_parents": len(found.hits)},
        ):
            hits, expanded = await answer_expand.expand_hits(
                deps.neighbours, deps.settings, found.hits,
                product=source.product, version=source.version,
                query=plan.query, anchor=plan.anchor,
            )
        if parent_span is not None:
            parent_span.set_attributes(expanded.span_attributes())
        found = replace(found, hits=hits, window_added=expanded.window_added)
    if deps.settings.read_whole_enabled:
        with start_as_current_span(
            tracer, "answer.read_whole", kind=SpanKind.CLIENT, context=ctx,
            attributes={"rag.read_whole_parents": len(found.hits)},
        ):
            hits, whole = await answer_whole.read_whole(
                deps.neighbours, deps.settings, found.hits,
                product=source.product, version=source.version, deadline_left=deadline_left,
            )
        if parent_span is not None and whole is not None:
            parent_span.set_attributes(whole.span_attributes())
        found = replace(found, hits=hits, read_whole=whole)
    return found


async def _retrieve_selected(
    plan: SearchPlan, source: AnswerCoreInput, deps: AnswerCoreDeps,
    parent_span: trace.Span | None,
) -> tuple[RetrievalResult, float | None]:
    """Retrieval, then candidate selection; bypassed when research mode runs (ADR-0013 D1),
    unless `research_select_enabled` keeps it. A research turn that keeps it starts its stage
    clock before the selection call (`time.monotonic`, run_research's clock), so the call
    spends the stage budget; the deadline is returned for run_research, else None."""
    settings = deps.settings
    if not settings.answer_select_enabled:
        return await retrieve_planned(plan, source, deps), None
    research = settings.research_mode_enabled and source.research_mode
    reason: answer_select.SelectReason | None = (
        "research_mode"
        if research and not settings.research_select_enabled
        else "tool_research"
        if settings.tool_research_enabled and source.tool_research
        else answer_select.bypass_reason(plan.query, plan.anchor, settings=settings)
    )
    if reason is None and settings.answer_select_candidates <= settings.answer_hit_limit:
        reason = "few_candidates"
    stage_deadline: float | None = None
    if reason is not None:
        found = await retrieve_planned(plan, source, deps)
        outcome = answer_select.SelectOutcome("bypass", len(found.hits), reason=reason)
    else:
        wide = settings.answer_select_candidates
        literal, anchored = await _retrieve_legs(plan, source, deps, wide)
        found = _fuse_legs(literal, anchored, settings, wide)
        pinned = (
            answer_select.pinned_hits(found.hits, anchored.hits, settings.answer_hit_limit)
            if anchored is not None and answer_select.pins_anchor(plan.anchor) else []
        )
        ctx = trace.set_span_in_context(parent_span) if parent_span is not None else None
        budget_s: float | None = None
        if research:
            budget_s = settings.research_stage_budget_s
            stage_deadline = time.monotonic() + budget_s
        with start_as_current_span(
            tracer, "answer.select", kind=SpanKind.CLIENT, context=ctx,
            attributes={"rag.select_candidates": len(found.hits)},
        ):
            hits, outcome = await answer_select.select_candidates(
                deps.llm, settings, plan.query, plan.anchor, found.hits, pinned, budget_s=budget_s
            )
        found = RetrievalResult(
            hits, found.kind, found.timings,
            select_offered=None if outcome.mode == "bypass" else outcome.candidates - outcome.pinned,
            select_fallback=outcome.reason
            if outcome.mode == "fallback" and settings.answer_select_timeout_s else None)
    if parent_span is not None:
        parent_span.set_attributes(outcome.span_attributes())
    return found, stage_deadline


@dataclass
class AnswerCoreOutput:
    answer: str
    citations: list[str]
    citations_inferred: bool
    inferred_indices: list[int]
    script: str | None
    script_lang: str | None
    # Eligibility, not semantic proof; computed once so every transport agrees.
    verification_state: VerificationState
    # Scripts pass through unvalidated, so any extracted script needs human review.
    script_review_required: bool
    query_kind: str
    hits: list[SearchHit]
    finish_reason: str
    usage: TokenUsage
    timings: dict[str, int]
    llm_ms: int
    ttft_ms: int | None
    complexity: str
    parsed: ParsedAnswer
    # What the citation allowlist was derived from (`hits` stays the retrieval list).
    evidence: PromptEvidence
    # True only for a remote tokenizer measurement of the final prompt.
    budget_verified: bool = False
    supplied: tuple[SuppliedExcerpt, ...] = ()
    reasoning_effort: str | None = None
    # Characters of the user's message left out of the prompt to fit the window.
    message_omitted_chars: int = 0
    # The turn's z/OS observation facts (ADR-0012), never text.
    zos_observation: dict[str, Any] | None = None
    # A tool-research turn's calls in order and its loop summary (ADR-0017), never text.
    observations: list[dict[str, Any]] | None = None
    tool_research: dict[str, str | int] | None = None


class CoreToken(TypedDict):
    type: Literal["token"]
    delta: str
    ttft_ms: int | None


class CoreFinal(TypedDict):
    type: Literal["final"]
    output: AnswerCoreOutput


type CoreEvent = CoreToken | CoreFinal


def _resolve_reasoning_effort(
    input_data: AnswerCoreInput, settings: Settings, complexity: str
) -> ReasoningEffort:
    """Explicit override wins when valid; else the complexity default."""
    if input_data.reasoning_effort in VALID_REASONING_EFFORTS:
        return input_data.reasoning_effort
    return (
        settings.llm_reasoning_effort_complex
        if complexity == "complex"
        else settings.llm_reasoning_effort_simple
    )


def _prompt_token_upper_bound(messages: list[ChatMessage]) -> int:
    """A non-undercounting upper bound on the rendered prompt's tokens (UTF-8 bytes
    plus chat-template overhead); the estimator can undercount dense text several-fold."""
    return (
        sum(
            len(message.role.encode("utf-8")) + len(message.content.encode("utf-8"))
            for message in messages
        )
        + 8 * len(messages)
        + 16
    )


def _image_tokens(settings: Settings, messages: list[ChatMessage]) -> int:
    """Images priced at LLM_IMAGE_TOKEN_RESERVE each; text counts never see them."""
    return image_count(messages) * settings.llm_image_token_reserve


def _output_cap(settings: Settings, complexity: str, prepared: PreparedPrompt) -> int | None:
    """Completion cap bounding `real prompt + cap <= window - safety margin`, or None.

    Estimator-only counts send the full cap only if it fits beside the byte upper
    bound, else none: a smaller cap would cut answers (the bound overstates ~4x)."""
    thinking = (
        settings.llm_thinking_reserve_tokens_complex
        if complexity == "complex"
        else settings.llm_thinking_reserve_tokens_simple
    )
    full = settings.llm_reserved_output_tokens + thinking
    if prepared.budget_verified:
        return full
    if prepared.prompt_tokens is None:
        return None
    room = (
        settings.llm_max_model_len
        - _prompt_token_upper_bound(prepared.messages)
        - _image_tokens(settings, prepared.messages)
        - settings.llm_token_safety_margin
    )
    return full if room >= full else None


async def _build_prepared_prompt(
    input_data: AnswerCoreInput,
    deps: AnswerCoreDeps,
    hits: list[SearchHit],
    complexity: str,
    effort: str,
    root_ctx: Context | None,
    temperature: float | None = None,
    coding: bool = False,
    spl: bool = False,
) -> PreparedPrompt:
    """One prompt-build owner for the JSON and streaming executors."""
    prepared = await _prepare_prompt(
        input_data, deps, hits, complexity, effort, root_ctx, temperature, coding, spl)
    # Reading-window chunks the prompt budget left out (docs/agent.md#reading-window); the
    # attribute exists only on a turn that offered window chunks to packing.
    window = [i for i, hit in enumerate(hits, 1) if window_slot(hit) is not None]
    if window and root_ctx is not None:
        supplied = {entry.prompt_index for entry in prepared.evidence.entries}
        trace.get_current_span(root_ctx).set_attribute(
            "rag.expand_window_token_cut", sum(1 for i in window if i not in supplied))
    return prepared


async def _prepare_prompt(
    input_data: AnswerCoreInput,
    deps: AnswerCoreDeps,
    hits: list[SearchHit],
    complexity: str,
    effort: str,
    root_ctx: Context | None,
    temperature: float | None = None,
    coding: bool = False,
    spl: bool = False,
) -> PreparedPrompt:
    settings = deps.settings
    # Optional keywords are passed only when they apply, so other calls keep
    # their exact keyword set. SPL takes precedence over coding.
    mode_kw: dict[str, Any] = {"spl": True} if spl else ({"coding": True} if coding else {})
    if input_data.tool_ledger is not None:
        with_text = tuple(o for o in input_data.tool_ledger.observations if o.has_content)
        if with_text:
            mode_kw = {**mode_kw, "zos": with_text}
    elif input_data.zos is not None and input_data.zos.has_content:
        mode_kw = {**mode_kw, "zos": input_data.zos}
    max_context = (
        settings.prompt_max_context_chars_complex
        if complexity == "complex"
        else settings.prompt_max_context_chars
    )
    with start_as_current_span(
        tracer,
        "prompt.build",
        context=root_ctx,
        attributes={
            "rag.query_complexity": complexity,
            "rag.reasoning_effort": effort,
            "rag.max_context_chars": max_context,
        },
    ):
        if input_data.is_chat and input_data.messages:
            build_chat_fn = deps.build_chat_messages_fn or build_chat_messages
            # A literal plan's search_text is exactly derive_retrieval_query(query).
            searched = _search_text(input_data, settings)
            extra = (
                {"search_query": searched}
                if searched != derive_retrieval_query(input_data.query, settings)
                else {}
            )
            image_kw: dict[str, Any] = (
                {"images": input_data.images} if input_data.images is not None else {}
            )
            return await asyncio.to_thread(
                build_chat_fn,
                input_data.messages,
                hits,
                product=input_data.product,
                version=input_data.version,
                splunk_context=input_data.splunk_context,
                max_context_chars=max_context,
                max_chunk_chars=settings.prompt_max_chunk_chars,
                max_chunk_chars_narrative=(
                    settings.prompt_max_chunk_chars_complex if complexity == "complex" else None
                ),
                splunk_context_max_chars=settings.splunk_context_max_chars,
                complexity=complexity,
                tokenizer=deps.tokenizer,
                settings=settings,
                order=settings.prompt_order,
                reasoning_effort=effort,
                temperature=temperature,
                **extra,
                **mode_kw,
                **image_kw,
            )
        build_msg_fn = deps.build_messages_fn or build_messages
        return await asyncio.to_thread(
            build_msg_fn,
            input_data.query,
            hits,
            product=input_data.product,
            version=input_data.version,
            splunk_context=input_data.splunk_context,
            max_context_chars=max_context,
            max_chunk_chars=settings.prompt_max_chunk_chars,
            max_chunk_chars_narrative=(
                settings.prompt_max_chunk_chars_complex if complexity == "complex" else None
            ),
            splunk_context_max_chars=settings.splunk_context_max_chars,
            complexity=complexity,
            tokenizer=deps.tokenizer,
            settings=settings,
            order=settings.prompt_order,
            reasoning_effort=effort,
            temperature=temperature,
            **mode_kw,
        )


class EvidenceBudgetExceeded(PromptBudgetExceeded):
    """Hits were retrieved but packing supplied no usable excerpt.

    A subtype so transports keep the one budget mapping; carries no prompt or manual text."""

    def __init__(self, retrieved: int) -> None:
        Exception.__init__(
            self, f"no retrieved excerpt fit the prompt budget ({retrieved} retrieved)"
        )
        self.used = 0
        self.limit = 0
        self.retrieved = retrieved


def _require_supplied_evidence(prepared: PreparedPrompt, retrieved: int) -> None:
    """Never ask the model to answer from zero supplied (non-empty) excerpts."""
    if not any(entry.included_chars > 0 for entry in prepared.evidence.entries):
        raise EvidenceBudgetExceeded(retrieved)


def _finalize_answer(
    content: str,
    prepared: PreparedPrompt,
    *,
    hits: list[SearchHit],
    kind: str,
    timings: dict[str, int],
    complexity: str,
    finish_reason: str,
    usage: TokenUsage,
    llm_ms: int,
    ttft_ms: int | None,
    reasoning_effort: str | None = None,
) -> AnswerCoreOutput:
    """One finalize owner for both executors: citation parsing and the verification state."""
    parsed = parse_answer(content, prepared.evidence)
    return AnswerCoreOutput(
        answer=parsed.answer,
        citations=parsed.citations,
        citations_inferred=parsed.citations_inferred,
        inferred_indices=parsed.inferred_indices,
        script=parsed.script,
        script_lang=parsed.script_lang,
        verification_state=verification_state_for(
            answer=parsed.answer,
            citations=parsed.citations,
            citations_inferred=parsed.citations_inferred,
            finish_reason=finish_reason,
            abstained=parsed.abstained,
            empty_hits=False,
            script_present=bool(parsed.script),
            supplied=prepared.evidence.allowed_citations,
            doc_ids=prepared.evidence.doc_ids,
        ),
        script_review_required=parsed.script is not None,
        query_kind=kind,
        hits=hits,
        finish_reason=finish_reason,
        usage=usage,
        timings=timings,
        llm_ms=llm_ms,
        ttft_ms=ttft_ms,
        complexity=complexity,
        parsed=parsed,
        evidence=prepared.evidence,
        budget_verified=prepared.budget_verified,
        supplied=prepared.supplied,
        reasoning_effort=reasoning_effort,
        message_omitted_chars=prepared.message_omitted_chars,
    )


def _join_notice(first: str | None, second: str | None) -> str | None:
    if second is None:
        return first
    return second if first is None else f"{first}\n\n{second}"


def _lookup_line(
    input_data: AnswerCoreInput, hits: list[SearchHit], prepared: PreparedPrompt | None
) -> str | None:
    """The identifier-lookup line for the text of the excerpts the model was given (each
    entry's retained range, after selection, expansion and packing); None when no lookups ran."""
    outcome = input_data.identifier_lookups
    if outcome is None:
        return None
    if prepared is None:
        return outcome.line(())
    by_chunk = {hit.chunk_id: hit for hit in hits}
    return outcome.line([
        (by_chunk[e.chunk_id].text.strip()[e.start_char:e.included_chars], e.doc_id)
        for e in prepared.evidence.entries
        if e.included_chars > 0 and e.chunk_id in by_chunk
    ])


def _answer_notice(
    input_data: AnswerCoreInput, prepared: PreparedPrompt, hits: list[SearchHit]
) -> tuple[str | None, dict[str, Any] | None]:
    """The agent-written lines opening this turn's answer: the read's notice, the
    identifier-lookup line, then the read-whole line; and the observation facts (ADR-0012)."""
    notice, facts = _read_notice(input_data, prepared)
    notice = _join_notice(notice, _lookup_line(input_data, hits, prepared))
    whole = input_data.read_whole
    return _join_notice(
        notice, None if whole is None else whole.line(prepared.evidence.entries)
    ), facts


def _read_notice(
    input_data: AnswerCoreInput, prepared: PreparedPrompt
) -> tuple[str | None, dict[str, Any] | None]:
    """The agent-written line opening this turn's answer and the observation facts (ADR-0012)."""
    ledger = input_data.tool_ledger
    if ledger is not None:
        # The ledger opens the answer; the single-read field keeps naming the first read
        # whose text reached the prompt, so a reader of that field never sees none.
        # A search's line counts its excerpts in the final packed prompt, not the hits appended.
        supplied = {e.chunk_id for e in prepared.evidence.entries if e.included_chars > 0}
        text = ledger.text(prepared.zos_omitted_each, supplied)
        facts = ledger.facts(prepared.zos_omitted_each)
        if input_data.answer_notice is not None and not any(
            o.has_content for o in ledger.observations
        ):
            text = (
                input_data.answer_notice if text is None
                else f"{input_data.answer_notice}\n\n{text}"
            )
        # The single-read field names z/OS reads only: a Splunk search is in `observations`.
        reads = [f for f in facts if f["source"] == "zos"]
        first = next((f for f in reads if f["outcome"] in ("complete", "truncated")), None)
        single = first or (reads[0] if reads else None)
        if single is not None:
            single = {k: v for k, v in single.items() if k not in ("source", "tool")}
        return text, single
    zos = input_data.zos
    if zos is None:
        return input_data.answer_notice, None
    omitted = prepared.zos_omitted_chars
    notice = zos.notice(omitted)
    if input_data.answer_notice is not None and not zos.has_content:
        # A marked chat stays marked when this turn's own read brought no text.
        notice = f"{input_data.answer_notice}\n\n{notice}"
    return notice, zos.fields(omitted)


def _with_notice(
    output: AnswerCoreOutput, notice: str | None, facts: dict[str, Any] | None
) -> AnswerCoreOutput:
    """Added after parsing, so the model's text can neither supply nor remove the notice."""
    if notice is None:
        return output
    return replace(output, answer=f"{notice}\n\n{output.answer}", zos_observation=facts)


def _with_tools(
    output: AnswerCoreOutput, input_data: AnswerCoreInput, prepared: PreparedPrompt
) -> AnswerCoreOutput:
    """The tool-research facts of the turn (ADR-0017); every other turn is returned as is."""
    ledger = input_data.tool_ledger
    if ledger is None:
        return output
    return replace(
        output,
        observations=ledger.facts(prepared.zos_omitted_each),
        tool_research=ledger.summary(),
    )


async def _retrieve_inputs(
    source: AnswerCoreInput, deps: AnswerCoreDeps, parent_span: trace.Span | None,
) -> tuple[AnswerCoreInput, RetrievalResult]:
    if source.hits is not None:
        return source, RetrievalResult(
            source.hits, source.query_kind or "unknown", source.timings or {}
        )
    plan = await plan_search(source, deps, parent_span)
    try:
        found = await retrieve_for_answer(plan, source, deps, parent_span)
    except Exception as exc:
        raise RetrievalError(exc) from exc
    return replace(
        source, search_query=plan.search_text, identifier_lookups=found.identifier_lookups,
        read_whole=found.read_whole,
    ), found


def _coding_text(input_data: AnswerCoreInput) -> str:
    """The user's message plus any image screen text (a JCL screenshot is pasted code)."""
    if input_data.images is None:
        return input_data.query
    return input_data.images.coding_text(input_data.query)


def _search_text(input_data: AnswerCoreInput, settings: Settings) -> str:
    if input_data.search_query is not None:
        return input_data.search_query
    return derive_retrieval_query(input_data.query, settings)


def _empty_output(query: str, kind: str, timings: dict[str, int], complexity: str) -> AnswerCoreOutput:
    empty_text = empty_hits_answer(query)
    return AnswerCoreOutput(
        answer=empty_text,
        citations=[],
        citations_inferred=False,
        inferred_indices=[],
        script=None,
        script_lang=None,
        verification_state="insufficient_evidence",
        script_review_required=False,
        query_kind=kind,
        hits=[],
        finish_reason="stop",
        usage=TokenUsage(),
        timings=timings,
        llm_ms=0,
        ttft_ms=None,
        complexity=complexity,
        parsed=ParsedAnswer(answer=empty_text),
        evidence=PromptEvidence(),
    )


async def execute_answer_core(
    input_data: AnswerCoreInput,
    deps: AnswerCoreDeps,
    parent_span: trace.Span | None = None,
) -> AnswerCoreOutput:
    """Execute the non-streaming core pipeline: retrieval, prompt build, LLM inference, and citation parsing."""
    settings = deps.settings
    input_data = _prepare_chat_input(input_data, settings)
    _base_url, llm_model = assert_reasoning_model(settings)
    root_ctx = trace.set_span_in_context(parent_span) if parent_span is not None else None

    input_data, retrieved = await _retrieve_inputs(input_data, deps, parent_span)
    hits, kind, timings = retrieved.hits, retrieved.kind, retrieved.timings

    search_text = _search_text(input_data, settings)
    mode_text = _coding_text(input_data)
    spl = spl_mode_applies(mode_text, settings)
    coding = not spl and coding_mode_applies(mode_text, settings)
    complexity = "complex" if (spl or coding) else _query_complexity(deps, search_text)

    if not hits:
        # A marked chat stays marked through a no-evidence answer.
        return _with_notice(
            _empty_output(search_text, kind, timings, complexity),
            _join_notice(input_data.answer_notice, _lookup_line(input_data, hits, None)), None,
        )

    # Resolved before the prompt build: a completion-usage count sends the generation's body.
    effort = _resolve_reasoning_effort(input_data, settings, complexity)
    temperature = (
        input_data.temperature if input_data.temperature is not None else settings.llm_temperature
    )
    prepared = await _build_prepared_prompt(
        input_data, deps, hits, complexity, effort, root_ctx, temperature, coding, spl
    )
    _require_supplied_evidence(prepared, len(hits))

    t0 = time.monotonic()
    with start_as_current_span(
        tracer,
        "llm.chat",
        kind=SpanKind.CLIENT,
        context=root_ctx,
        attributes={"llm.model": llm_model, "llm.reasoning_effort": effort},
    ) as llm_span:
        try:
            chat_res = await deps.llm.chat(
                prepared.messages,
                reasoning_effort=effort,
                temperature=temperature,
                max_tokens=_output_cap(settings, complexity, prepared),
            )
            llm_span.set_attributes(
                {
                    "llm.ttft_ms": chat_res.ttft_ms if chat_res.ttft_ms is not None else 0,
                    "llm.finish_reason": chat_res.finish_reason,
                    "llm.prompt_tokens": chat_res.usage.prompt_tokens,
                    "llm.completion_tokens": chat_res.usage.completion_tokens,
                    "llm.reasoning_tokens": chat_res.usage.reasoning_tokens,
                    "llm.total_tokens": chat_res.usage.total_tokens,
                }
            )
        except Exception as exc:
            llm_span.add_event("exception", {"exception.type": error_type(exc)})
            llm_span.set_status(Status(StatusCode.ERROR, error_type(exc)))
            raise LLMChatError(exc) from exc

    llm_ms = int((time.monotonic() - t0) * 1000)
    return _with_tools(_with_notice(_finalize_answer(
        chat_res.content,
        prepared,
        hits=hits,
        kind=kind,
        timings=timings,
        complexity=complexity,
        reasoning_effort=effort,
        finish_reason=chat_res.finish_reason,
        usage=chat_res.usage,
        llm_ms=llm_ms,
        ttft_ms=chat_res.ttft_ms,
    ), *_answer_notice(input_data, prepared, hits)), input_data, prepared)


async def execute_answer_core_stream(
    input_data: AnswerCoreInput,
    deps: AnswerCoreDeps,
    parent_span: trace.Span | None = None,
    *,
    on_answer: Callable[[], None] | None = None,
) -> AsyncGenerator[CoreEvent]:
    """Execute the streaming core pipeline: yields token deltas, then terminal citation/metadata record.

    `on_answer` is called once, where the answer begins: just before the model's stream call,
    after the prompt is built and a read's notice is yielded, or before the fixed text of a
    turn with no excerpts."""
    settings = deps.settings
    input_data = _prepare_chat_input(input_data, settings)
    _base_url, llm_model = assert_reasoning_model(settings)
    root_ctx = trace.set_span_in_context(parent_span) if parent_span is not None else None

    input_data, retrieved = await _retrieve_inputs(input_data, deps, parent_span)
    hits, kind, timings = retrieved.hits, retrieved.kind, retrieved.timings

    search_text = _search_text(input_data, settings)
    mode_text = _coding_text(input_data)
    spl = spl_mode_applies(mode_text, settings)
    coding = not spl and coding_mode_applies(mode_text, settings)
    complexity = "complex" if (spl or coding) else _query_complexity(deps, search_text)

    # Empty hits yield only the terminal record (/v1/answer's stream contract).
    if not hits:
        if on_answer is not None:
            on_answer()
        yield {"type": "final", "output": _with_notice(
            _empty_output(search_text, kind, timings, complexity),
            _join_notice(input_data.answer_notice, _lookup_line(input_data, hits, None)), None,
        )}
        return

    # Resolved before the prompt build: a completion-usage count sends the generation's body.
    effort = _resolve_reasoning_effort(input_data, settings, complexity)
    temperature = (
        input_data.temperature if input_data.temperature is not None else settings.llm_temperature
    )
    prepared = await _build_prepared_prompt(
        input_data, deps, hits, complexity, effort, root_ctx, temperature, coding, spl
    )
    _require_supplied_evidence(prepared, len(hits))

    # First text of the stream, so a read's outcome is stated even if generation fails.
    notice, zos_facts = _answer_notice(input_data, prepared, hits)
    if notice is not None:
        yield {"type": "token", "delta": f"{notice}\n\n", "ttft_ms": None}

    t0 = time.monotonic()
    ttft_ms: int | None = None
    content_parts: list[str] = []
    # Complete only with an explicit non-empty done finish; None means incomplete.
    finish_reason: str | None = None
    usage = TokenUsage()

    if on_answer is not None:
        on_answer()
    stream_gen = deps.llm.stream(
        prepared.messages, effort, temperature, _output_cap(settings, complexity, prepared)
    )

    with start_as_current_span(
        tracer,
        "llm.chat",
        kind=SpanKind.CLIENT,
        context=root_ctx,
        attributes={"llm.model": llm_model, "llm.reasoning_effort": effort},
    ) as llm_span:
        try:
            async for item in stream_gen:
                # Runtime boundary: a second terminal must not erase a finish or add late text.
                if (finish_reason is not None or not isinstance(item, (ModelToken, ModelDone))
                        or (item.ttft_ms is not None and type(item.ttft_ms) is not int)):
                    raise TruncatedStreamError(len(content_parts), REASON_MALFORMED_FRAME)
                if isinstance(item, ModelToken):
                    if not isinstance(item.delta, str):
                        raise TruncatedStreamError(len(content_parts), REASON_MALFORMED_FRAME)
                    if item.delta:
                        if ttft_ms is None:
                            ttft_ms = item.ttft_ms or int((time.monotonic() - t0) * 1000)
                        content_parts.append(item.delta)
                        yield {"type": "token", "delta": item.delta, "ttft_ms": ttft_ms}
                else:
                    if (not isinstance(item.finish_reason, str) or not item.finish_reason
                            or not isinstance(item.usage, TokenUsage)):
                        raise TruncatedStreamError(len(content_parts), REASON_MALFORMED_FRAME)
                    finish_reason = item.finish_reason
                    usage = item.usage
                    if ttft_ms is None and item.ttft_ms is not None:
                        ttft_ms = item.ttft_ms

            if finish_reason is None:
                # No valid done item arrived: never finalize tokens as "stop".
                raise TruncatedStreamError(len(content_parts), REASON_MISSING_FINISH)

            llm_span.set_attributes(
                {
                    "llm.ttft_ms": ttft_ms if ttft_ms is not None else 0,
                    "llm.finish_reason": finish_reason,
                    "llm.prompt_tokens": usage.prompt_tokens,
                    "llm.completion_tokens": usage.completion_tokens,
                    "llm.reasoning_tokens": usage.reasoning_tokens,
                    "llm.total_tokens": usage.total_tokens,
                }
            )
        except Exception as exc:
            llm_span.add_event("exception", {"exception.type": error_type(exc)})
            llm_span.set_status(Status(StatusCode.ERROR, error_type(exc)))
            raise
        finally:
            await stream_gen.aclose()

    full_content = "".join(content_parts)
    llm_ms = int((time.monotonic() - t0) * 1000)
    output = _finalize_answer(
        full_content,
        prepared,
        hits=hits,
        kind=kind,
        timings=timings,
        complexity=complexity,
        reasoning_effort=effort,
        finish_reason=finish_reason,
        usage=usage,
        llm_ms=llm_ms,
        ttft_ms=ttft_ms,
    )
    yield {"type": "final", "output": _with_tools(
        _with_notice(output, notice, zos_facts), input_data, prepared
    )}
