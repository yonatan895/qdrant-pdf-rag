"""One active-user boundary for chat routes, retrieval and prompt builders."""

from __future__ import annotations

import re
from dataclasses import dataclass

from mainframe_rag.config import Settings
from mainframe_rag.ports import ChatMessage

# NUL and C0 controls except \t \n \r; DEL and C1 are allowed (\x85 counts as whitespace).
_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def is_unsearchable_query(text: str) -> bool:
    """True for text blank after strip() or holding NUL/C0 controls.

    A predicate only: callers search the text unmodified."""
    return not text.strip() or _CONTROL_CHARS.search(text) is not None


def replace_control_chars(text: str) -> str:
    """`text` with each NUL/C0 control replaced by a space: for model-built text
    only; caller text is refused instead."""
    return _CONTROL_CHARS.sub(" ", text)


def has_lone_surrogate(text: str) -> bool:
    """True when text holds an unpaired surrogate, which cannot be UTF-8 encoded
    and would fail later at the prompt/model boundary."""
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return True
    return False


def validate_request_text(
    settings: Settings,
    *,
    query: str | None = None,
    product: str | None = None,
    version: str | None = None,
    splunk_context: str | None = None,
    messages: list[ChatMessage] | None = None,
) -> None:
    """Bound and UTF-8-check caller prompt text before retrieval or any model call.

    Raises ValueError (RequestTooLarge for chat bodies over chat_max_body_chars)
    with a fixed message that never echoes the input."""
    for value in (product, version):
        if value is not None and len(value) > settings.query_max_chars:
            raise ValueError("field exceeds the character limit")
    if messages is not None and (
        chat_body_chars(messages, splunk_context, product, version) > settings.chat_max_body_chars
    ):
        raise RequestTooLarge(settings.chat_max_body_chars)
    texts = [query, product, version, splunk_context, *(m.content for m in messages or [])]
    if any(t is not None and has_lone_surrogate(t) for t in texts):
        raise ValueError("field contains an unpaired surrogate")


class InvalidChatTurn(ValueError):
    """Invalid conversation input; HTTP adapters supply the fixed 422 envelope."""


class RequestTooLarge(InvalidChatTurn):
    """The request-size guard refusal; carries the configured limit only, never input text."""

    def __init__(self, limit: int) -> None:
        super().__init__("request exceeds the character limit")
        self.limit = limit


def too_large_message(limit: int) -> str:
    """Fixed client message for the request-size guard; states the limit."""
    return f"request exceeds the {limit}-character limit"


@dataclass(frozen=True)
class PreparedChatTurn:
    """`query` is the latest user message, whole: prompt content. What
    retrieval searches is derived from it (`user_message.derive_retrieval_query`)."""

    query: str
    history: tuple[ChatMessage, ...]

    @property
    def messages(self) -> list[ChatMessage]:
        return [*self.history, ChatMessage(role="user", content=self.query)]


def chat_body_chars(
    messages: list[ChatMessage],
    splunk_context: str | None = None,
    product: str | None = None,
    version: str | None = None,
) -> int:
    """Count the complete supplied body, including entries omitted from prompts."""
    extra = sum(len(v) for v in (splunk_context, product, version) if v)
    return sum(len(m.content) for m in messages) + extra


def prepare_chat_turn(
    messages: list[ChatMessage],
    settings: Settings | None = None,
    splunk_context: str | None = None,
) -> PreparedChatTurn:
    """Select and validate the latest user message, keeping only its earlier history.

    Raw body size is checked before any entry is excluded; caller system
    messages never enter the model prompt."""
    if settings is not None and chat_body_chars(messages, splunk_context) > settings.chat_max_body_chars:
        raise RequestTooLarge(settings.chat_max_body_chars)
    active = next((i for i in range(len(messages) - 1, -1, -1) if messages[i].role == "user"), None)
    if active is None:
        raise InvalidChatTurn("a user message is required")
    if is_unsearchable_query(messages[active].content):
        raise InvalidChatTurn("the active user message is blank or has control characters")
    # No length refusal below the request-size guard: long messages are budgeted, not rejected.
    return PreparedChatTurn(
        query=messages[active].content.strip(),
        history=tuple(m for m in messages[:active] if m.role != "system"),
    )
