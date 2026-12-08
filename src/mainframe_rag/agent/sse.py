"""SSE event builders for answer, chat and console streams: pure constructors, no spans,
logs or state.

Both `final` call sites build here, so the schema matches on normal and empty-hits paths.
"""

from __future__ import annotations

import json
import time
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from mainframe_rag.ports import TokenUsage

if TYPE_CHECKING:
    from mainframe_rag.agent.answer import SuppliedExcerpt
    from mainframe_rag.agent.answer_core import AnswerCoreOutput
    from mainframe_rag.retrieve.query import SearchHit

# One fixed client-side shape for every mid-stream failure; detail stays in logs.
SSE_ERROR_CODE = "upstream_error"
SSE_ERROR_MESSAGE = "stream failed"
# The model leg exceeded `answer_timeout_s`: same code on JSON (504) and on an open stream.
MODEL_TIMEOUT_CODE = "model_timeout"
MODEL_TIMEOUT_MESSAGE = "model response timed out"
# An SSE comment line: every SSE client ignores a line that starts with ":" (the event-stream
# grammar), so it gives idle-limited hops traffic without adding an event or any content.
KEEPALIVE_FRAME = ": keepalive\n\n"
# Seconds without a frame on an open stream before the agent sends KEEPALIVE_FRAME: below the
# smallest idle limit a hop on the supported path falls back to (the OpenShift router's 30 s).
KEEPALIVE_INTERVAL_S = 15.0


def format_sse_event(name: str, payload: dict[str, Any]) -> str:
    """One SSE frame: `event: <name>` + JSON data + blank-line terminator."""
    return f"event: {name}\ndata: {json.dumps(payload, allow_nan=False)}\n\n"


def error_payload(
    code: str = SSE_ERROR_CODE, message: str = SSE_ERROR_MESSAGE
) -> dict[str, str]:
    """Mid-stream `error` event; the state is hardcoded `generation_incomplete` so no
    error path can relabel a failed stream as accepted."""
    return {
        "type": "error",
        "code": code,
        "message": message,
        "verification_state": "generation_incomplete",
    }


def empty_final_payload(
    request_id: str,
    answer: str,
    query_kind: str,
    verification_state: str = "insufficient_evidence",
    script_review_required: bool = False,
) -> dict[str, Any]:
    """Terminal `final` for the no-hits path: same keys as final_payload, null
    ttft_ms, zero usage; state and script review default closed."""
    return final_payload(
        request_id, answer, [], False, None, query_kind, [], "stop", None, TokenUsage(),
        verification_state=verification_state,
        script_review_required=script_review_required,
    )


def final_payload(
    request_id: str,
    answer: str,
    citations: list[str],
    citations_inferred: bool,
    script: str | None,
    query_kind: str,
    hits: list[SearchHit],
    finish_reason: str,
    ttft_ms: int | None,
    usage: TokenUsage,
    inferred_indices: list[int] | None = None,
    script_lang: str | None = None,
    verification_state: str = "unverified_draft",
    script_review_required: bool = False,
    supplied_evidence: Sequence[SuppliedExcerpt] = (),
    evidence_omitted: int = 0,
    message_omitted_chars: int = 0,
) -> dict[str, Any]:
    """Terminal `final` for the streamed answer, same shape as JSON mode and the empty-hits path.

    `inferred_indices` are 1-based evidence-manifest `[n]` labels (not retrieval rank);
    `verification_state` defaults closed (`unverified_draft`)."""
    return {
        "type": "final",
        "request_id": request_id,
        "answer": answer,
        "citations": citations,
        "citations_inferred": citations_inferred,
        "inferred_indices": list(inferred_indices or []),
        "verification_state": verification_state,
        "script": script,
        "script_lang": script_lang,
        "script_review_required": script_review_required,
        "supplied_evidence": [e.model_dump() for e in supplied_evidence],
        "evidence_omitted": evidence_omitted,
        "message_omitted_chars": message_omitted_chars,
        "query_kind": query_kind,
        "hits": [h.model_dump() for h in hits],
        "finish_reason": finish_reason,
        "ttft_ms": ttft_ms,
        "usage": {
            "prompt_tokens": usage.prompt_tokens,
            "completion_tokens": usage.completion_tokens,
            "reasoning_tokens": usage.reasoning_tokens,
            "total_tokens": usage.total_tokens,
        },
    }


def format_openai_chunk(
    request_id: str,
    model: str,
    delta_content: str | None = None,
    finish_reason: str | None = None,
    extra: dict[str, Any] | None = None,
) -> str:
    """One OpenAI `chat.completion.chunk` SSE frame."""
    choice: dict[str, Any] = {
        "index": 0,
        "delta": {"content": delta_content} if delta_content is not None else {},
        "finish_reason": finish_reason,
    }
    if extra:
        choice.update(extra)
    payload = {
        "id": request_id,
        "object": "chat.completion.chunk",
        "created": int(time.time()),
        "model": model,
        "choices": [choice],
    }
    return f"data: {json.dumps(payload, allow_nan=False)}\n\n"


# Progress of an opted-in chat stream: closed vocabularies, so a frame never carries a name, a
# query, an argument or model text. ADR-0017 D6's kinds: a manuals search, planning, answering
# and a source read.
PROGRESS_KINDS = ("search", "planning", "answering", "read")
PROGRESS_STATES = ("started", "done")


def format_openai_progress(request_id: str, model: str, step: int, kind: str, state: str) -> str:
    """One progress frame: an OpenAI chunk with empty `choices` (no content, no finish) and one
    `progress` object; anything outside the closed vocabularies is a programming error."""
    if type(step) is not int or step < 1 or kind not in PROGRESS_KINDS or state not in PROGRESS_STATES:
        raise ValueError("progress outside the closed vocabulary")
    payload = {
        "id": request_id,
        "object": "chat.completion.chunk",
        "created": int(time.time()),
        "model": model,
        "choices": [],
        "progress": {"step": step, "kind": kind, "state": state},
    }
    return f"data: {json.dumps(payload, allow_nan=False)}\n\n"


def format_openai_done() -> str:
    """Terminal marker for OpenAI chat completion streams."""
    return "data: [DONE]\n\n"


def format_openai_error(code: str = SSE_ERROR_CODE, message: str = SSE_ERROR_MESSAGE) -> str:
    """OpenAI-compatible SSE error frame: strict OpenAI `error` object plus an additive
    top-level `verification_state` hardcoded `generation_incomplete`."""
    payload = {
        "error": {"code": code, "message": message},
        "verification_state": "generation_incomplete",
    }
    return f"data: {json.dumps(payload, allow_nan=False)}\n\n"


def output_final_payload(
    request_id: str, output: AnswerCoreOutput, query_kind: str
) -> dict[str, Any]:
    """Terminal `final` for a core output: the one mapping shared by the /v1/answer
    and console streams, so a new core field reaches both."""
    return final_payload(
        request_id,
        output.answer,
        output.citations,
        output.citations_inferred,
        output.script,
        query_kind,
        output.hits,
        output.finish_reason,
        output.ttft_ms,
        output.usage,
        inferred_indices=output.inferred_indices,
        script_lang=output.script_lang,
        verification_state=output.verification_state,
        script_review_required=output.script_review_required,
        supplied_evidence=output.supplied,
        evidence_omitted=len(output.evidence.omitted_indices),
        message_omitted_chars=output.message_omitted_chars,
    )
