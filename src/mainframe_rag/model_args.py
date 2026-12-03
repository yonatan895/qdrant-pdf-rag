"""Operator-supplied model request arguments (extra body JSON, effort transport).

One `ModelRequestArgs` shapes both the generation and the token count, so the count
renders the template the generation renders. Validation is startup-only and fails
closed; messages name fields, never values (docs/agent.md, model request arguments).
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Literal, get_args

EffortTransport = Literal["top_level", "chat_template", "none"]
EFFORT_TRANSPORTS: tuple[EffortTransport, ...] = get_args(EffortTransport)

TEMPLATE_KWARGS_KEY = "chat_template_kwargs"
EFFORT_KEY = "reasoning_effort"
# Bounded like every other setting: the body rides on every chat request.
EXTRA_BODY_MAX_CHARS = 4096

# The application builds these; no configuration may replace them.
PROTECTED_BODY_KEYS = frozenset({"model", "messages", "stream", "stream_options"})
# Fields with their own setting; an extra-body copy would be a silent second owner.
OWNED_BODY_KEYS: dict[str, str] = {
    "max_tokens": "LLM_RESERVED_OUTPUT_TOKENS and the thinking reserves",
    "max_completion_tokens": "LLM_RESERVED_OUTPUT_TOKENS and the thinking reserves",
    "temperature": "LLM_TEMPERATURE",
    EFFORT_KEY: "LLM_EFFORT_TRANSPORT and the effort settings",
}


def _reject_constant(_name: str) -> Any:
    raise ValueError("non-finite number")


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result or not key:
            raise ValueError("duplicate or empty key")
        result[key] = value
    return result


def _finite(value: Any) -> bool:
    if isinstance(value, float):
        return math.isfinite(value)
    if isinstance(value, dict):
        return all(_finite(item) for item in value.values())
    if isinstance(value, list):
        return all(_finite(item) for item in value)
    return True


def parse_body_fields(raw: str, *, name: str, allow_owned: bool = False) -> dict[str, Any]:
    """Parse one JSON object of chat-request body fields ("" is none). Raises ValueError for
    non-objects, duplicate/empty keys, non-finite numbers, oversize, protected keys, owned
    keys (unless ``allow_owned``) and a non-object `chat_template_kwargs`."""
    text = raw.strip()
    if not text:
        return {}
    if len(text) > EXTRA_BODY_MAX_CHARS:
        raise ValueError(f"{name} must be at most {EXTRA_BODY_MAX_CHARS} characters")
    shape = f"{name} must be one JSON object with unique, nonempty keys and finite numbers"
    try:
        parsed = json.loads(text, object_pairs_hook=_unique_object, parse_constant=_reject_constant)
        # An unpaired surrogate escape cannot be sent as a request body.
        json.dumps(parsed, ensure_ascii=False).encode("utf-8")
    except (ValueError, RecursionError):
        raise ValueError(shape) from None
    if not isinstance(parsed, dict) or not _finite(parsed):
        raise ValueError(shape)
    for key in sorted(PROTECTED_BODY_KEYS & parsed.keys()):
        raise ValueError(f"{name} must not set the protected field {key}")
    if not allow_owned:
        for key in sorted(OWNED_BODY_KEYS.keys() & parsed.keys()):
            raise ValueError(f"{name} must not set {key}; use {OWNED_BODY_KEYS[key]}")
    if TEMPLATE_KWARGS_KEY in parsed and not isinstance(parsed[TEMPLATE_KWARGS_KEY], dict):
        raise ValueError(f"{name} {TEMPLATE_KWARGS_KEY} must be a JSON object")
    return parsed


@dataclass(frozen=True)
class ModelRequestArgs:
    """Extra body fields plus the effort transport; the default adds only a top-level effort."""

    extra_body: Mapping[str, Any] = field(default_factory=dict)
    effort_transport: EffortTransport = "top_level"

    def __post_init__(self) -> None:
        if self.effort_transport not in EFFORT_TRANSPORTS:
            raise ValueError("LLM_EFFORT_TRANSPORT must be top_level, chat_template or none")
        kwargs = self.extra_body.get(TEMPLATE_KWARGS_KEY, {})
        if self.effort_transport != "none" and EFFORT_KEY in kwargs:
            raise ValueError(
                f"LLM_EXTRA_BODY {TEMPLATE_KWARGS_KEY}.{EFFORT_KEY} requires LLM_EFFORT_TRANSPORT=none"
            )

    def effort_fields(self, effort: str | None) -> dict[str, Any]:
        """Top-level effort field, or nothing for other transports or no effort."""
        if effort and self.effort_transport == "top_level":
            return {EFFORT_KEY: effort}
        return {}

    def extra_fields(self, effort: str | None) -> dict[str, Any]:
        """A fresh copy of the extra body, effort merged into `chat_template_kwargs` on that
        transport."""
        fields = json.loads(json.dumps(self.extra_body))
        if effort and self.effort_transport == "chat_template":
            fields[TEMPLATE_KWARGS_KEY] = {**fields.get(TEMPLATE_KWARGS_KEY, {}), EFFORT_KEY: effort}
        return fields

    def template_kwargs(self, effort: str | None) -> dict[str, Any]:
        """Template arguments the generation renders with, for `/tokenize`. On `top_level` the
        server maps the effort into the template and enables thinking unless the effort is
        `none`, so the count states both."""
        if self.effort_transport != "top_level":
            return dict(self.extra_fields(effort).get(TEMPLATE_KWARGS_KEY, {}))
        implied: dict[str, Any] = (
            {EFFORT_KEY: effort, "enable_thinking": effort != "none"} if effort else {}
        )
        return {**implied, **self.extra_fields(effort).get(TEMPLATE_KWARGS_KEY, {})}


DEFAULT_MODEL_REQUEST_ARGS = ModelRequestArgs()


def chat_request_body(
    model: str,
    serialized: list[dict[str, Any]],
    reasoning_effort: str | None,
    temperature: float | None,
    *,
    stream: bool,
    max_tokens: int | None = None,
    args: ModelRequestArgs = DEFAULT_MODEL_REQUEST_ARGS,
) -> dict[str, Any]:
    """The one chat-completion body builder, shared by every chat path and the
    completion-usage count so a request-shape change cannot diverge copies."""
    body: dict[str, Any] = {"model": model, "messages": serialized}
    body.update(args.effort_fields(reasoning_effort))
    if temperature is not None:
        body["temperature"] = temperature
    if max_tokens is not None:
        body["max_tokens"] = max_tokens
    body.update(args.extra_fields(reasoning_effort))
    if stream:
        body["stream"] = True
        body["stream_options"] = {"include_usage": True}
    return body
