"""
title: Rosetta
author: mainframe-rag
version: 0.1.0
required_open_webui_version: 0.13.4
license: Apache-2.0
description: The documentation corpus through the agent's /v1/chat, with its validated citations, abstention and verification state.
"""

# Open WebUI Pipe: a stateless translator to the agent's streaming POST /v1/chat; no
# tools, model calls, logging or other network. No identity leaves it: with z/OS reads on,
# only a keyed hash of the user id does (ZOS_AUDIT_ENV), plus the read secret. The frontmatter has no `requirements:` line:
# Open WebUI would pip-install at load time. Contract: docs/agent.md#openwebui-docs-pipe.
# The tool-research entry sends the same keyed hash, with z/OS reads on or off, plus the
# mode's secret in the read secret's place.

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any, NamedTuple

import httpx
from pydantic import BaseModel, Field

OPEN_WEBUI_VERSION = "0.13.4"
CHAT_PATH = "/v1/chat"
ERROR_BODY_MAX_BYTES = 65536

Emitter = Callable[[dict[str, Any]], Awaitable[Any]]
# Anything Open WebUI could render as a link (scheme, bare `http`, `//`, `www.`).
_URL_LIKE = re.compile(r"\s*(?:http|www\.|//|[a-z][a-z0-9+.\-]*:)", re.IGNORECASE)

# Fixed user-visible texts: only the agent's stable `code` selects one, never its message.
_REJECTED = ("The documentation service rejected the request. Ask an administrator to check "
             "the Rosetta Pipe configuration.")
ERROR_MESSAGES: dict[str, str] = {
    "invalid_request": "The request was refused as invalid. Shorten or rephrase the question "
                       "and retry.",
    "prompt_budget_exceeded": "The question and conversation are too long for the model. "
                              "Start a new chat or shorten the question.",
    "upstream_error": "The documentation service could not complete this request. "
                      "Retry in a moment.",
    "model_timeout": "The reasoning model did not respond in time. Retry in a moment.",
    "deadline_exceeded": "The request took longer than the service allows. "
                         "Retry, or ask a narrower question.",
    "overloaded": "The documentation service is at capacity. Retry in a moment.",
    "not_configured": "The documentation service has no reasoning model configured. "
                      "Contact the operators.",
    "representation_unavailable": "The documentation index is not available right now. "
                                  "Retry later.",
    "internal": "The documentation service hit an internal error. Retry; if it persists, "
                "contact the operators.",
    "not_found": _REJECTED,
    "method_not_allowed": _REJECTED,
    "http_error": _REJECTED,
    "unsupported_reasoning_effort": "This deployment does not offer this answer depth. "
                                    "Choose another Rosetta model and retry.",
    # One text for every image refusal reason.
    "unsupported_image": "Rosetta could not use this image. Paste a screenshot of an accepted "
                         "type (PNG, JPEG or WebP by default), within the size and count "
                         "limits, in your latest message and retry.",
    # The research entry reached an agent whose switch is off (rollout skew): never a retry
    # without the field, never an ordinary answer.
    "research_mode_disabled": "Research mode is not available in this deployment. "
                              "Choose another Rosetta model and retry.",
    # The same for the tool-research entry: the mode off, no tool in its catalogue, or the
    # secret and the tag not accepted (the agent gives one refusal for all three).
    "tool_research_disabled": "Tool research is not available in this deployment. "
                              "Choose another Rosetta model and retry.",
    # The state-of-play entry (its two refusals that can reach it; it always streams).
    "state_of_play_disabled": "State of play is not available in this deployment.",
    "state_of_play_observation_chat": "State of play is not available in this chat, because an "
                                      "answer in it read from z/OS. A summary would repeat that "
                                      "reading as if it were still true. Look at the system "
                                      "again instead.",
}
UNREACHABLE = ("The documentation service could not be reached. Retry; if it persists, "
               "contact the operators.")
TRUNCATED = ("The answer stream ended before it completed. "
             "Treat any text above as incomplete and retry.")
NO_TEXT_TURN = "Ask a question in plain text; attachments and images are not supported."
TRIMMED = "Earlier messages in this chat were not sent"
# The agent omitted the middle of an over-long question (`message_omitted_chars` > 0).
SHORTENED = "Your message was too long for the model; its middle part was not read"
DEFAULT_MAX_BODY_CHARS = 131072  # the agent's Settings.chat_max_body_chars default
# The last message alone exceeds the request-size guard; states the limit, never text.
TOO_LONG = ("This message is longer than the documentation service accepts "
            "({limit} characters). Shorten it and retry.")
NO_EXCERPT = "Excerpt text is not available in this response."
# House guides: a corpus doc-id naming convention, not vendor parsing.
HOUSE_DOC_PREFIX = "HOUSE-"
HOUSE_NOTE = "house guidance"
TASK_REPLY = "Docs question"

# Answer depths as Open WebUI manifold entries (`<Function id>.<id>`). The id is stored in
# chats and model grants, so it never changes; it is sent as the symbolic `reasoning_depth`,
# which the agent resolves. The first entry is the default (chart DEFAULT_MODELS).
class Depth(NamedTuple):
    id: str
    name: str


DEPTHS: tuple[Depth, ...] = (
    Depth("standard", "Rosetta"),
    Depth("quick", "Rosetta \N{EN DASH} quick"),
    Depth("thorough", "Rosetta \N{EN DASH} thorough"),
)
_DEPTH_IDS = frozenset(depth.id for depth in DEPTHS)

# Research mode (ADR-0013 D5): one entry that is not an answer depth, listed last only while
# the Open WebUI pod has RAG_RESEARCH_MODE=true (the chart sets it with the agent's switch).
# It answers at the standard depth and adds `research_mode: true`; the agent runs the
# follow-up searches and reports only their count, which the final banner shows.
RESEARCH_ENV = "RAG_RESEARCH_MODE"
RESEARCH = Depth("research", "Rosetta \N{EN DASH} research")
RESEARCH_DEPTH = "standard"
RESEARCH_MAX_SEARCHES = 7  # the agent's ceiling, first search included
RESEARCH_NOTE = "Research mode"

# Tool-directed research (ADR-0017 D10): one more entry that is not an answer depth, listed
# last only while the Open WebUI pod has RAG_TOOL_RESEARCH=true (the chart sets it with the
# agent's switch). It answers at the standard depth and adds `tool_research: true`. The agent
# runs the mode only for a request with the mode's own secret and one audit tag (ADR-0017
# D4), so without both this entry makes no call. The agent plans and reads; its ledger
# arrives as the answer's first text.
TOOL_RESEARCH_ENV = "RAG_TOOL_RESEARCH"
TOOL_RESEARCH = Depth("tool_research", "Rosetta \N{EN DASH} tool research")
TOOL_RESEARCH_DEPTH = "standard"
# The mode's secret (the read secret's shape, never its value) travels in the read secret's
# header on this entry's calls, in the read secret's place.
TOOL_RESEARCH_SECRET_ENV = "RAG_TOOL_RESEARCH_ENTRY_SECRET"
# With z/OS reads off the entry's audit tag is keyed by this key; with them on, by the read's.
TOOL_RESEARCH_AUDIT_KEY_ENV = "RAG_TOOL_RESEARCH_AUDIT_KEY"

# State of play (docs/agent.md#state-of-play): one entry that is not an answer depth, listed
# last only while the Open WebUI pod has RAG_STATE_OF_PLAY=true (the chart sets it with the
# agent's switch). It sends the whole chat with `state_of_play: true` and never trims it: a chat
# over the body cap gets one fixed line and no call, so the agent's z/OS check sees every message.
STATE_OF_PLAY_ENV = "RAG_STATE_OF_PLAY"
STATE_OF_PLAY = Depth("state_of_play", "State of play")
STATE_OF_PLAY_DEPTH = "standard"
STATE_OF_PLAY_TOO_LONG = ("This chat is longer than the entry can read ({limit} characters), "
                          "so no state of play was written.")

WORKING = "Searching the documentation…"
# Progress frames (ADR-0017 D6): empty `choices` and one `progress` object from the agent's
# closed vocabularies (agent/sse.py; a test pins this copy). The tool-research entry shows
# each as one fixed status; a frame selects a text and gives a step number, nothing more.
PROGRESS_TEXTS: dict[tuple[str, str], str] = {
    ("search", "started"): WORKING,
    ("search", "done"): "Searched the documentation",
    ("planning", "started"): "Planning the next step…",
    ("planning", "done"): "Planned the next step",
    ("read", "started"): "Reading a live source…",
    ("read", "done"): "Live read finished",
    ("answering", "started"): "Writing the answer…",
    ("answering", "done"): "Answer written",
}
PROGRESS = "Step {step}: {text}"
PROGRESS_MAX_STEP = 99
FAILED = "Request failed"
STATE_LABELS: dict[str, str] = {
    "insufficient_evidence": "Insufficient evidence — not operational guidance",
    "unverified_draft": "Unverified draft — no eligible citation",
    "generation_incomplete": "Incomplete generation — output was cut off",
}
UNKNOWN_STATE = "Unverified — verification state unknown"

# Hide the model's own unvalidated citations section; the agent appends its validated list.
# Copies of agent/cites.py patterns (the Pipe cannot import the agent); a test pins them equal.
_CITATIONS_HEADER = re.compile(
    r"^[^\S\r\n]*(?:#{1,6}[^\S\r\n]*)?[*_`]*Citations?[*_`]*:[*_`]*[^\S\r\n]*$",
    re.IGNORECASE | re.MULTILINE,
)
_ALIAS_HEADER = re.compile(
    r"^\s*(?:#{1,6}\s*)?[*_`]*(?:Sources?|References?)[*_`]*:[*_`]*\s*$",
    re.IGNORECASE,
)
_LIST_MARKER = re.compile(r"^(?:[-*•]\s+|\d+[.)]\s+|\[\d+\]:?\s*)+")
# A section line with a `, ` gap before a `, p. ` tail is a citation (a superset of cites.py).
_PAGE_TAIL = re.compile(r",\s+p\.\s")
_COMMA_GAP = re.compile(r",\s+.")
# Matches any prefix of a header line, so only such a line start is held.
_HEADER_START = re.compile(
    r"[^\S\n]*(?:#+[^\S\n]*)?[*_`]*([A-Za-z]*)([*_`]*:?[*_`]*[^\S\n]*)"
)
_HEADER_WORDS = ("citation", "citations", "source", "sources", "reference", "references")
HEADER_MAX_CHARS = 64  # a longer line is never treated as a header
HOLD_MAX_CHARS = 2048  # a longer undecided line inside a section is prose
_FENCES = ("```", "~~~")
INFERRED = "Inferred citations — bracket provenance, not grounding"
SCRIPT_REVIEW = "Human review required — draft script, not certified executable"

# Open WebUI gives a rating Action only the message content, so with RAG_ANSWER_REFERENCE=true
# an answer ends with this request-id line; rating_action.py reads it back (a test pins both).
REFERENCE_ENV = "RAG_ANSWER_REFERENCE"
REFERENCE_LINE = "\n\nAnswer reference: `{request_id}`"
REFERENCE_RE = re.compile(r"\n\nAnswer reference: `([0-9a-f]{12})`[ \t\r\n]*\Z")
_CHUNK_ID = re.compile(r"chatcmpl-([0-9a-f]{12})\Z")
_REQUEST_ID_KEY = "__request_id"  # set on `final` by _deltas, never by the agent

# Pasted images (RAG_CHAT_IMAGES=true, temporary chats only): only the last user turn's
# `data:image/` URLs are sent; earlier images are replaced by the agent's transcripts, carried
# in the answer, so nothing is re-sent and the Pipe stays stateless.
IMAGES_ENV = "RAG_CHAT_IMAGES"
DEFAULT_MAX_IMAGE_BYTES = 5242880  # the agent's Settings.chat_image_max_bytes default
DEFAULT_MAX_IMAGES = 3  # the agent's Settings.chat_image_max_count default
# The agent's IMAGE_ONLY_QUESTION length (agent images.py); a test pins the two.
IMAGE_ONLY_QUESTION_CHARS = 54
IMAGES_OFF = ("Rosetta does not read images in this deployment. Type the question, or the "
              "text from the screen, and retry.")
IMAGE_UNUSABLE = ("Rosetta reads pasted images only in a temporary chat. Paste the image into "
                  "a temporary chat, or type the text from the screen, and retry.")
TOO_MANY_IMAGES = "Attach at most {limit} images to one message and retry."
IMAGE_TOO_LARGE = "Each image must be at most {limit} MB. Paste a smaller screenshot and retry."
IMAGE_READ_FAILED = "An image could not be read, so the search did not use it"
EARLIER_IMAGE = "An earlier image was not re-sent"
IMAGE_READS_SUMMARY = "What Rosetta read from your image"
IMAGE_CARRIED = "[Image {index}, as read by the model]: {text}"
# Open WebUI v0.13.4's details tokenizer counts raw `<details` anywhere and html-decodes the
# block, so each transcript is escaped in a fence longer than any backtick run in it.
_READS_OPEN = f"\n\n<details>\n<summary>{IMAGE_READS_SUMMARY}</summary>\n"
_READS_CLOSE = "</details>"
_READ_HEAD = re.compile(r"\n\*\*Image ([1-9][0-9]?)\*\*\n\n(`{3,})\n")
_ESCAPES = (("&", "&amp;"), ("<", "&lt;"), (">", "&gt;"))
# Open WebUI's add_file_context block (utils/middleware.py); only that exact shape is removed.
_ATTACHED_FILES = re.compile(r"<attached_files>\n.*?\n</attached_files>\n\n", re.DOTALL)


# z/OS audit tag (ADR-0012 D3(d)), on only with RAG_ZOS_AUDIT_TAG=true: X-Zos-Audit-Tag is
# HMAC-SHA256(RAG_ZOS_AUDIT_KEY, user id). On without a long enough key or a user id: no call.
ZOS_AUDIT_ENV = "RAG_ZOS_AUDIT_TAG"
ZOS_AUDIT_KEY_ENV = "RAG_ZOS_AUDIT_KEY"
ZOS_AUDIT_HEADER = "X-Zos-Audit-Tag"
ZOS_AUDIT_KEY_MIN_BYTES = 32
# The read secret (ADR-0012 D3(e)): the agent plans a z/OS read only for a request carrying it,
# and only when it is at least 32 of A-Z a-z 0-9 _ - after stripping (the agent's rule too).
ZOS_PIPE_SECRET_ENV = "RAG_ZOS_PIPE_SECRET"
ZOS_PIPE_SECRET_HEADER = "X-Zos-Pipe-Secret"
_PIPE_SECRET = re.compile(r"[A-Za-z0-9_-]{32,}")
AUDIT_UNAVAILABLE = ("Rosetta cannot answer in this deployment: its z/OS audit setup is "
                     "incomplete. Contact the operators.")
# Status part for an answer whose prompt held live observation text (ADR-0017 D7): one part
# counting the observations of each source, in the order the agent's `observations` first
# names them; its single `zos_observation` counts as one z/OS read when the list holds none.
# The one z/OS read text is unchanged from before; the rest is proposed wording. A source missing from the label table shows under the generic label.
OBSERVATION_LABELS: dict[str, str] = {"zos": "z/OS", "splunk": "Splunk", "gitlab": "GitLab"}
OBSERVATION_GENERIC_LABEL = "live"
OBSERVATION_ONE = "a {label} observation"
OBSERVATION_MANY = "{count} {label} observations"
OBSERVATION_NOTE_ONE = "Includes {observations} — live text, not a manual citation"
OBSERVATION_NOTE_MANY = "Includes {observations} — live text, not manual citations"
_TEXT_OUTCOMES = ("complete", "truncated")


def audit_tag(key: bytes, user_id: str) -> str:
    """HMAC-SHA256 of the user id's UTF-8 bytes, as 64 lower-case hex."""
    return hmac.new(key, user_id.encode("utf-8"), hashlib.sha256).hexdigest()


def _audit_headers(user: object) -> dict[str, str] | None:
    """Extra headers: {} with the switch off, the tag (and usable secret) with it on,
    or None when on and no tag can be computed (no agent call)."""
    if os.environ.get(ZOS_AUDIT_ENV) != "true":
        return {}
    user_id = user.get("id") if isinstance(user, dict) else None
    try:
        key = os.environ.get(ZOS_AUDIT_KEY_ENV, "").strip().encode("utf-8")
        if len(key) < ZOS_AUDIT_KEY_MIN_BYTES or not isinstance(user_id, str) or not user_id:
            return None
        headers = {ZOS_AUDIT_HEADER: audit_tag(key, user_id)}
    except ValueError:  # an id or key that is not encodable text
        return None
    secret = os.environ.get(ZOS_PIPE_SECRET_ENV, "").strip()
    if _PIPE_SECRET.fullmatch(secret):
        headers[ZOS_PIPE_SECRET_HEADER] = secret
    return headers


def _tool_research_headers(user: object, audit: dict[str, str]) -> dict[str, str] | None:
    """The header pair of the tool-research entry's call (ADR-0017 D4): one audit tag and the
    mode's own secret, in the pair the z/OS read uses. The mode's secret takes the secret
    header's place, so this call never carries the z/OS read's. The tag is `audit`'s (the
    z/OS read's) when that is on, so a user has one tag on every audit line; else the same
    keyed hash under the mode's key. None when the tag or the secret cannot be given (no
    agent call)."""
    headers = {name: value for name, value in audit.items() if name == ZOS_AUDIT_HEADER}
    if not headers:
        user_id = user.get("id") if isinstance(user, dict) else None
        try:
            key = os.environ.get(TOOL_RESEARCH_AUDIT_KEY_ENV, "").strip().encode("utf-8")
            if len(key) < ZOS_AUDIT_KEY_MIN_BYTES or not isinstance(user_id, str) or not user_id:
                return None
            headers[ZOS_AUDIT_HEADER] = audit_tag(key, user_id)
        except ValueError:  # an id or key that is not encodable text
            return None
    secret = os.environ.get(TOOL_RESEARCH_SECRET_ENV, "").strip()
    if not _PIPE_SECRET.fullmatch(secret):
        return None
    headers[ZOS_PIPE_SECRET_HEADER] = secret
    return headers


class _Failure(Exception):
    """A fixed user-visible failure; carries the fixed text, never upstream text."""

    def __init__(self, text: str, *, incomplete: bool) -> None:
        super().__init__(text)
        self.text = text
        self.incomplete = incomplete


def _error_text(code: object) -> str:
    return ERROR_MESSAGES.get(code, UNREACHABLE) if isinstance(code, str) else UNREACHABLE


def _envelope_text(raw: bytes) -> str:
    try:
        body = json.loads(raw)
    except ValueError:
        return UNREACHABLE
    return _error_text(body.get("code")) if isinstance(body, dict) else UNREACHABLE


def _valve(valves: object, name: str) -> str:
    value = valves.get(name) if isinstance(valves, dict) else getattr(valves, name, None)
    return value.strip() if isinstance(value, str) else ""


def _is_task(task: object, metadata: object, body: dict[str, Any]) -> bool:
    """A background task call; metadata and body are checked too, in case Open WebUI
    leaves the reserved `__task__` argument empty."""
    body_metadata = body.get("metadata")
    return any((
        task,
        isinstance(metadata, dict) and metadata.get("task"),
        body.get("task"),
        isinstance(body_metadata, dict) and body_metadata.get("task"),
    ))


def _text(content: object) -> str:
    """Text parts joined by newlines, minus Open WebUI's `<attached_files>` block."""
    if isinstance(content, str):
        if match := _ATTACHED_FILES.match(content):
            content = content[match.end():]
        return content if content.strip() else ""
    if not isinstance(content, list):
        return ""
    parts = [p.get("text") for p in content if isinstance(p, dict) and p.get("type") == "text"]
    joined = "\n".join(t for t in parts if isinstance(t, str) and t.strip()
                       and not _ATTACHED_FILES.fullmatch(t))
    return joined if joined.strip() else ""


def _image_urls(content: object) -> list[object]:
    if not isinstance(content, list):
        return []
    urls: list[object] = []
    for part in content:
        if isinstance(part, dict) and part.get("type") == "image_url":
            image = part.get("image_url")
            urls.append(image.get("url") if isinstance(image, dict) else image)
    return urls


def _decoded_bytes(url: str) -> int:
    """Decoded size of a base64 data URL by length arithmetic; 0 for any other shape."""
    header, comma, payload = url.partition(",")
    if not comma or not header.endswith(";base64"):
        return 0
    padding = min(len(payload) - len(payload.rstrip("=")), 2)
    return len(payload) * 3 // 4 - padding


def _escape(text: str) -> str:
    for raw, escaped in _ESCAPES:
        text = text.replace(raw, escaped)
    return text


def _unescape(text: str) -> str:
    for raw, escaped in reversed(_ESCAPES):
        text = text.replace(escaped, raw)
    return text


def _image_reads_block(final: dict[str, Any]) -> str:
    reads = final.get("image_reads")
    items = [(r["index"], r["text"]) for r in reads if isinstance(r, dict)
             and type(r.get("index")) is int and 1 <= r["index"] <= 99
             and isinstance(r.get("text"), str) and r["text"].strip()
             ] if isinstance(reads, list) else []
    if not items:
        return ""
    parts = [_READS_OPEN]
    for index, text in items:
        runs = [len(run) for run in re.findall("`+", text)]
        fence = "`" * max(3, max(runs, default=0) + 1)
        parts.append(f"\n**Image {index}**\n\n{fence}\n{_escape(text)}\n{fence}\n")
    parts.append(_READS_CLOSE)
    return "".join(parts)


def _split_reads(text: str) -> tuple[str, list[tuple[int, str]]]:
    """Text without its trailing image-reads block, and that block's transcripts
    ([] when absent or unparsable). Open WebUI trims history, so trailing whitespace is tolerated."""
    stripped = text.rstrip()
    start = stripped.rfind(_READS_OPEN)
    if start < 0 or not stripped.endswith(_READS_CLOSE):
        return text, []
    body = stripped[start + len(_READS_OPEN):-len(_READS_CLOSE)]
    reads: list[tuple[int, str]] = []
    pos = 0
    while pos < len(body):
        head = _READ_HEAD.match(body, pos)
        close = body.find(f"\n{head.group(2)}\n", head.end()) if head else -1
        if head is None or close < 0:
            reads = []
            break
        if transcript := _unescape(body[head.end():close]):
            reads.append((int(head.group(1)), transcript))
        pos = close + len(head.group(2)) + 2
    return stripped[:start], reads


def _hidden_tool_turn(message: dict[str, Any]) -> bool:
    """Open WebUI (v0.13.1+, native function calling) replays tool pairs after the user's
    message, so a tool turn can be last; they are never sent."""
    role = message.get("role")
    return role == "tool" or (role == "assistant" and bool(message.get("tool_calls"))
                              and not _text(message.get("content")))


def _build(messages: object, user_valves: object, *, images_on: bool, max_images: int,
           max_image_bytes: int) -> tuple[dict[str, Any] | str, bool]:
    """(request body or fixed text instead of a call, whether an earlier image was dropped
    without its transcript)."""
    items = [m for m in messages if isinstance(m, dict) and not _hidden_tool_turn(m)] \
        if isinstance(messages, list) else []
    if not items or items[-1].get("role") != "user":
        return NO_TEXT_TURN, False
    last = items[-1].get("content")
    question, urls = _text(last), _image_urls(last)
    content: str | list[dict[str, Any]] = question
    if urls:
        if not images_on:
            return IMAGES_OFF, False
        if not all(isinstance(u, str) and u.startswith("data:image/") for u in urls):
            return IMAGE_UNUSABLE, False
        data_urls = [u for u in urls if isinstance(u, str)]
        if len(data_urls) > max_images:
            return TOO_MANY_IMAGES.format(limit=max_images), False
        if any(_decoded_bytes(u) > max_image_bytes for u in data_urls):
            return IMAGE_TOO_LARGE.format(limit=f"{max_image_bytes / 1048576:.3g}"), False
        content = ([{"type": "text", "text": question}] if question else []) + [
            {"type": "image_url", "image_url": {"url": u}} for u in data_urls]
    elif not question:
        return NO_TEXT_TURN, False
    turns: list[dict[str, Any]] = []
    dropped = False
    for i, message in enumerate(items[:-1]):
        role, text = message.get("role"), _text(message.get("content"))
        if role == "assistant":
            text = REFERENCE_RE.sub("", text)
            if i and items[i - 1].get("role") == "user" and _image_urls(
                    items[i - 1].get("content")):
                text = _split_reads(text)[0]
        elif role == "user" and (count := len(_image_urls(message.get("content")))):
            # Never re-send an earlier image: its carried transcript takes its place.
            following = items[i + 1]
            reads = (_split_reads(REFERENCE_RE.sub("", _text(following.get("content"))))[1]
                     if following.get("role") == "assistant" else [])
            dropped = dropped or not set(range(1, count + 1)) <= {n for n, _ in reads}
            carried = [IMAGE_CARRIED.format(index=n, text=t) for n, t in reads]
            text = "\n\n".join([text, *carried] if text else carried)
        if role in ("user", "assistant") and text:
            turns.append({"role": role, "content": text})
    turns.append({"role": "user", "content": content})
    body: dict[str, Any] = {"messages": turns, "stream": True}
    for name in ("product", "version"):
        if value := _valve(user_valves, name):
            body[name] = value
    return body, dropped


def build_request(messages: object, user_valves: object) -> dict[str, Any] | None:
    """The agent ChatRequest body from Open WebUI messages, or None (no call) unless the
    last message is a user turn with text or, with images on, usable images."""
    built, _dropped = _build(messages, user_valves,
                             images_on=os.environ.get(IMAGES_ENV) == "true",
                             max_images=DEFAULT_MAX_IMAGES, max_image_bytes=DEFAULT_MAX_IMAGE_BYTES)
    return built if isinstance(built, dict) else None


def _research_on() -> bool:
    return os.environ.get(RESEARCH_ENV) == "true"


def is_research(model: object) -> bool:
    """True for model id `<Function id>.research` while the research switch is on."""
    return (_research_on() and isinstance(model, str) and "." in model
            and model.split(".", 1)[1] == RESEARCH.id)


def is_tool_research(model: object) -> bool:
    """True for model id `<Function id>.tool_research` while the tool-research switch is on."""
    return (os.environ.get(TOOL_RESEARCH_ENV) == "true" and isinstance(model, str)
            and "." in model and model.split(".", 1)[1] == TOOL_RESEARCH.id)


def is_state_of_play(model: object) -> bool:
    """True for model id `<Function id>.state_of_play` while the state-of-play switch is on."""
    return (os.environ.get(STATE_OF_PLAY_ENV) == "true" and isinstance(model, str)
            and "." in model and model.split(".", 1)[1] == STATE_OF_PLAY.id)


def _progress_text(progress: object) -> str | None:
    """The fixed status of one progress object; None for anything outside the vocabulary."""
    if not isinstance(progress, dict):
        return None
    step, kind, state = progress.get("step"), progress.get("kind"), progress.get("state")
    if type(step) is not int or not 1 <= step <= PROGRESS_MAX_STEP:
        return None
    if not isinstance(kind, str) or not isinstance(state, str):
        return None
    text = PROGRESS_TEXTS.get((kind, state))
    return None if text is None else PROGRESS.format(step=step, text=text)


def _research_note(final: dict[str, Any]) -> str:
    """The banner part of a research answer: the agent's search count, never query text."""
    count = final.get("research_searches")
    if type(count) is int and 1 <= count <= RESEARCH_MAX_SEARCHES:
        return f"{RESEARCH_NOTE}: {count} search" + ("" if count == 1 else "es")
    return RESEARCH_NOTE


def selected_depth(model: object) -> str | None:
    """The `reasoning_depth` for model id `<Function id>.<depth>`; None for an unknown depth."""
    if not isinstance(model, str) or "." not in model:
        return None
    depth = model.split(".", 1)[1]
    return depth if depth in _DEPTH_IDS else None


def _chars(content: str | list[dict[str, Any]]) -> int:
    """Characters of one turn as the agent counts them (image-only: its fixed question)."""
    if isinstance(content, str):
        return len(content)
    texts = [p["text"] for p in content if p.get("type") == "text"]
    if not texts:
        return IMAGE_ONLY_QUESTION_CHARS
    return sum(len(t) for t in texts) + len(texts) - 1


def fit_request(request: dict[str, Any], max_chars: int) -> tuple[dict[str, Any] | None, bool]:
    """Fit a request to the agent's body cap, counted as the agent counts it, dropping oldest
    turns and any leading assistant turn. Returns (request, trimmed); (None, False) when
    the last turn alone does not fit."""
    turns: list[dict[str, Any]] = request["messages"]
    budget = max_chars - sum(len(request.get(name, "")) for name in ("product", "version"))
    if _chars(turns[-1]["content"]) > budget:
        return None, False
    total = sum(_chars(t["content"]) for t in turns)
    start = 0
    while start < len(turns) - 1 and (total > budget or turns[start]["role"] != "user"):
        total -= _chars(turns[start]["content"])
        start += 1
    if start == 0:
        return request, False
    return {**request, "messages": turns[start:]}, True


def _plain(value: object) -> object:
    if isinstance(value, str) and _URL_LIKE.match(value):
        return "Citation: " + value
    return value


def _source_events(final: dict[str, Any]) -> list[dict[str, Any]]:
    citations = final.get("citations")
    if not isinstance(citations, list):
        return []
    supplied = [e for e in final.get("supplied_evidence") or [] if isinstance(e, dict)]
    base = "inferred, not grounding" if final.get("citations_inferred") is True else "source-matched"
    mark_house = _source_matched(final)
    events: list[dict[str, Any]] = []
    for citation in citations:
        if not isinstance(citation, str):
            continue
        matches = [e for e in supplied if e.get("citation") == citation]
        house = mark_house and any(_is_house(e) for e in matches)
        label = f"{base}, {HOUSE_NOTE}" if house else base
        documents = [str(e.get("text", "")) for e in matches] or [NO_EXCERPT]
        metadata: list[dict[str, Any]] = [
            {"source": _plain(citation), "name": f"[{e.get('index')}] {_plain(citation)}",
             "doc_id": _plain(e.get("doc_id")), "page_label": e.get("page_label"),
             "product": e.get("product"), "version": e.get("version"), "label": label}
            for e in matches
        ] or [{"source": _plain(citation), "name": _plain(citation), "label": label}]
        doc_id = matches[0].get("doc_id") if matches else None
        name = _plain(citation)
        events.append({"type": "source", "data": {
            "source": {"name": f"{name} ({HOUSE_NOTE})" if house else name,
                       "id": _plain(doc_id if isinstance(doc_id, str) else citation)},
            "document": documents,
            "metadata": metadata,
        }})
    return events


def _is_house(excerpt: dict[str, Any]) -> bool:
    doc_id = excerpt.get("doc_id")
    return isinstance(doc_id, str) and doc_id.startswith(HOUSE_DOC_PREFIX)


def _cites_house(final: dict[str, Any], citations: list[Any]) -> bool:
    supplied = [e for e in final.get("supplied_evidence") or [] if isinstance(e, dict)]
    return any(_is_house(e) and e.get("citation") in citations for e in supplied)


def _source_matched(final: dict[str, Any]) -> bool:
    citations = final.get("citations")
    return (final.get("verification_state") == "accepted" and isinstance(citations, list)
            and bool(citations) and final.get("citations_inferred") is not True)


def _status_text(final: dict[str, Any]) -> str:
    state = final.get("verification_state")
    citations = final.get("citations")
    count = len(citations) if isinstance(citations, list) else 0
    if _source_matched(final) and isinstance(citations, list):
        parts = [f"Source-matched · {count} citation" + ("" if count == 1 else "s")
                 + (f" (incl. {HOUSE_NOTE})" if _cites_house(final, citations) else "")]
    else:
        parts = [STATE_LABELS.get(state, UNKNOWN_STATE) if isinstance(state, str)
                 else UNKNOWN_STATE]
    if note := _observation_note(final):
        parts.append(note)
    if final.get("citations_inferred") is True:
        parts.append(INFERRED)
    if final.get("script_review_required") is True:
        parts.append(SCRIPT_REVIEW)
    return " · ".join(parts)


def _observation_note(final: dict[str, Any]) -> str | None:
    """The live-observation part: every entry of `observations` whose text reached the prompt,
    counted per source label; the single `zos_observation` counts as one z/OS read when the list
    holds none. None when no observation text was in the prompt."""
    counts: dict[str, int] = {}
    entries = final.get("observations")
    for entry in entries if isinstance(entries, list) else []:
        if isinstance(entry, dict) and entry.get("outcome") in _TEXT_OUTCOMES:
            source = entry.get("source")
            label = (OBSERVATION_LABELS.get(source, OBSERVATION_GENERIC_LABEL)
                     if isinstance(source, str) else OBSERVATION_GENERIC_LABEL)
            counts[label] = counts.get(label, 0) + 1
    single = final.get("zos_observation")
    zos = OBSERVATION_LABELS["zos"]
    if isinstance(single, dict) and single.get("outcome") in _TEXT_OUTCOMES and zos not in counts:
        counts = {zos: 1, **counts}
    if not counts:
        return None
    named = [OBSERVATION_ONE.format(label=label) if count == 1
             else OBSERVATION_MANY.format(count=count, label=label)
             for label, count in counts.items()]
    listed = named[0] if len(named) == 1 else f"{', '.join(named[:-1])} and {named[-1]}"
    note = OBSERVATION_NOTE_ONE if sum(counts.values()) == 1 else OBSERVATION_NOTE_MANY
    return note.format(observations=listed)


def _validated_list(final: dict[str, Any]) -> str | None:
    """The validated-list delta as agent/app.py _chat_final_frames spells it; None without citations."""
    citations = final.get("citations")
    if not isinstance(citations, list) or not citations:
        return None
    if not all(isinstance(c, str) for c in citations):
        return None
    return "\n\n**Citations:**\n" + "\n".join(f"- {c}" for c in citations)


async def _deltas(lines: AsyncIterator[str], final: dict[str, Any], agent_list: list[str],
                  progress: Callable[[str], Awaitable[None]] | None = None,
                  ) -> AsyncIterator[str]:
    """Content deltas of a chat stream; `final` gets the terminal choice. Error, malformed,
    unfinished or [DONE]-less streams raise _Failure. At the terminal frame a held delta equal
    to the agent's validated list goes to `agent_list`, not model text; otherwise the list's
    rendering, if any, is added there. `progress`, when given, gets the fixed status of each
    progress frame; such a frame is never content."""
    finished = False
    held: str | None = None
    async for line in lines:
        if not line.startswith("data:"):
            continue  # blank lines, `:` keepalives, other SSE fields
        data = line[5:].strip()
        if data == "[DONE]":
            if not finished:
                break
            return
        try:
            frame = json.loads(data)
        except ValueError:
            frame = None
        if not isinstance(frame, dict):
            if held is not None:
                yield held
            raise _Failure(TRUNCATED, incomplete=True)
        if "error" in frame:
            if held is not None:
                yield held
            error = frame["error"]
            raise _Failure(_error_text(error.get("code") if isinstance(error, dict) else None),
                           incomplete=True)
        choices = frame.get("choices")
        if not isinstance(choices, list) or not choices:
            # An include_usage-style frame, or a progress frame.
            if progress is not None and (shown := _progress_text(frame.get("progress"))):
                await progress(shown)
            continue
        choice = choices[0] if isinstance(choices[0], dict) else {}
        delta = choice.get("delta")
        content = delta.get("content") if isinstance(delta, dict) else None
        if isinstance(content, str) and content:
            if held is not None:
                yield held
            held = content
        if choice.get("finish_reason") is not None:
            final.clear()
            final.update(choice)
            final.pop(_REQUEST_ID_KEY, None)  # only the chunk id may set it
            chunk_id = frame.get("id")
            if isinstance(chunk_id, str) and (match := _CHUNK_ID.match(chunk_id)):
                final[_REQUEST_ID_KEY] = match.group(1)
            finished = True
            rendering = _validated_list(final)
            if held is not None and held == rendering:
                agent_list.append(held)
            else:
                if held is not None:
                    yield held
                if rendering is not None and not agent_list:
                    agent_list.append(rendering)
            held = None
    if held is not None:
        yield held
    raise _Failure(TRUNCATED, incomplete=True)


def _citation_like(line: str) -> bool:
    """Linear: the last `, p. ` tail, and a `, ` gap before it."""
    tails = [m.start() for m in _PAGE_TAIL.finditer(line)]
    return bool(tails) and _COMMA_GAP.search(line, 0, tails[-1]) is not None


class _CitationsFilter:
    """Model text minus its own citations sections, delimited as agent/cites.py
    extract_body_and_citations does. Bounded: only the undecided current line is held
    (HEADER_MAX_CHARS outside a section, HOLD_MAX_CHARS inside)."""

    def __init__(self) -> None:
        self._line = ""  # the held, undecided start of the current line
        self._open = False  # the current line is prose and streams through
        self._head = ""  # the current line's first characters (fence check)
        self._fence = False
        self._section: str | None = None  # None, "canonical" or "alias"
        self._has_cites = False
        self._alias_header: str | None = None  # kept if prose follows it
        self._newlines = 0  # line ends not yet emitted
        self.emitted = False

    def feed(self, text: str) -> str:
        out: list[str] = []
        for i, part in enumerate(text.split("\n")):
            if i:
                self._end_line(out)
            if part:
                self._add(part, out)
        return "".join(out)

    def close(self) -> str:
        out: list[str] = []
        if not self._open and self._line:
            self._decide(self._line, out, terminated=False)
        self._line, self._open = "", False
        return "".join(out)

    def newlines(self) -> str:
        text, self._newlines = "\n" * self._newlines, 0
        return text

    def _emit(self, text: str, out: list[str]) -> None:
        if text:
            out.append("\n" * self._newlines + text)
            self._newlines = 0
            self.emitted = True

    def _add(self, part: str, out: list[str]) -> None:
        if len(self._head) < 8:
            self._head += part[: 8 - len(self._head)]
        if self._open:
            self._emit(part, out)
            return
        self._line += part
        if self._fence or not self._holdable(self._line):
            self._end_section(out)
            self._emit(self._line, out)
            self._line, self._open = "", True

    def _holdable(self, line: str) -> bool:
        if self._section is not None:
            return len(self._alias_header or "") + len(line) <= HOLD_MAX_CHARS
        match = _HEADER_START.fullmatch(line) if len(line) <= HEADER_MAX_CHARS else None
        if match is None:
            return False
        word = match.group(1).lower()
        return any(w == word if match.group(2) else w.startswith(word) for w in _HEADER_WORDS)

    def _end_line(self, out: list[str]) -> None:
        if self._open:
            self._newlines += 1
            self._open = False
        else:
            self._decide(self._line, out, terminated=True)
        if self._head.lstrip().startswith(_FENCES):
            self._fence = not self._fence
        self._line, self._head = "", ""

    def _end_section(self, out: list[str]) -> None:
        if self._section is not None and self._alias_header is not None:
            self._emit(self._alias_header, out)
            self._newlines += 1
        self._section, self._alias_header = None, None

    def _decide(self, raw: str, out: list[str], *, terminated: bool) -> None:
        line = raw.removesuffix("\r")
        if not self._fence and len(line) <= HEADER_MAX_CHARS:
            canonical = bool(_CITATIONS_HEADER.match(line))
            if canonical or _ALIAS_HEADER.match(line):
                self._section = "canonical" if canonical else "alias"
                self._alias_header = None if canonical else raw
                self._has_cites = False
                return
        if self._section is not None:
            stripped = line.strip()
            if not stripped:
                if self._has_cites:  # a blank after a citation ends the section
                    self._section, self._alias_header = None, None
                    self._newlines += 1
                return
            bullet = self._section == "canonical" and bool(_LIST_MARKER.match(stripped))
            if bullet or _citation_like(stripped):
                self._has_cites, self._alias_header = True, None
                return
            self._end_section(out)
        self._emit(raw, out)
        if terminated:
            self._newlines += 1


async def _chunks(texts: AsyncIterator[str]) -> AsyncIterator[dict[str, Any]]:
    """Each text as an OpenAI chunk dict: Open WebUI forwards a yielded `data:` string as a
    raw SSE frame, so a model delta as a string could forge an event."""
    async for text in texts:
        yield {"object": "chat.completion.chunk",
               "choices": [{"index": 0, "delta": {"content": text}, "finish_reason": None}]}


class Pipe:
    class Valves(BaseModel):
        AGENT_URL: str = Field(
            default="http://rag-agent:8080",
            description="Agent base URL (in-cluster Service). The only host this Pipe calls.",
        )
        TIMEOUT_S: float = Field(
            default=300.0, gt=0,
            description="Read timeout for one answer, seconds (connect is bounded at 10 s).",
        )
        MAX_BODY_CHARS: int = Field(
            default=DEFAULT_MAX_BODY_CHARS, ge=1000, le=1048576,
            description="Request body cap in characters. Must equal the deployed agent's "
                        "chat_max_body_chars; older turns are dropped to fit it.",
        )
        MAX_IMAGE_BYTES: int = Field(
            default=DEFAULT_MAX_IMAGE_BYTES, ge=1024, le=20971520,
            description="Per-image cap in decoded bytes (pasted images, RAG_CHAT_IMAGES). "
                        "Must equal the deployed agent's chat_image_max_bytes.",
        )
        MAX_IMAGES: int = Field(
            default=DEFAULT_MAX_IMAGES, ge=1, le=8,
            description="Images per message (pasted images, RAG_CHAT_IMAGES). Must equal "
                        "the deployed agent's chat_image_max_count.",
        )

    class UserValves(BaseModel):
        product: str = Field(default="", description="Restrict answers to this product.")
        version: str = Field(default="", description="Restrict answers to this version.")

    def __init__(self) -> None:
        self.valves = self.Valves()
        # Tests inject a fake agent here; Open WebUI never sets it.
        self._transport: httpx.AsyncBaseTransport | None = None

    def pipes(self) -> list[dict[str, str]]:
        entries = (*DEPTHS, RESEARCH) if _research_on() else DEPTHS
        if os.environ.get(TOOL_RESEARCH_ENV) == "true":
            entries = (*entries, TOOL_RESEARCH)
        if os.environ.get(STATE_OF_PLAY_ENV) == "true":
            entries = (*entries, STATE_OF_PLAY)
        return [{"id": entry.id, "name": entry.name} for entry in entries]

    async def pipe(
        self,
        body: dict[str, Any],
        __user__: dict[str, Any] | None = None,
        __event_emitter__: Emitter | None = None,
        __task__: str | None = None,
        __metadata__: dict[str, Any] | None = None,
    ) -> str | AsyncIterator[dict[str, Any]]:
        if _is_task(__task__, __metadata__, body):
            # Never an agent call: it would retrieve, record a turn and carry user content.
            return TASK_REPLY
        user_valves = (__user__ or {}).get("valves")
        images_on = os.environ.get(IMAGES_ENV) == "true"
        built, earlier_dropped = _build(
            body.get("messages"), user_valves, images_on=images_on,
            max_images=self.valves.MAX_IMAGES, max_image_bytes=self.valves.MAX_IMAGE_BYTES)
        request = built if isinstance(built, dict) else None
        if request is None:  # a fixed text instead of a call
            return built if isinstance(built, str) else NO_TEXT_TURN
        research = is_research(body.get("model"))
        tools = is_tool_research(body.get("model"))
        draft = is_state_of_play(body.get("model"))
        if research:
            request["reasoning_depth"] = RESEARCH_DEPTH
            request["research_mode"] = True
        elif tools:
            request["reasoning_depth"] = TOOL_RESEARCH_DEPTH
            request["tool_research"] = True
        elif draft:
            request["reasoning_depth"] = STATE_OF_PLAY_DEPTH
            request["state_of_play"] = True
        elif depth := selected_depth(body.get("model")):
            request["reasoning_depth"] = depth
        if draft:
            size = sum(_chars(t["content"]) for t in request["messages"]) + sum(
                len(request.get(name, "")) for name in ("product", "version"))
            if size > self.valves.MAX_BODY_CHARS:
                return STATE_OF_PLAY_TOO_LONG.format(limit=self.valves.MAX_BODY_CHARS)
            trimmed = False
        else:
            request, trimmed = fit_request(request, self.valves.MAX_BODY_CHARS)
            if request is None:
                return TOO_LONG.format(limit=self.valves.MAX_BODY_CHARS)
        audit = _audit_headers(__user__)
        if audit is None:
            return AUDIT_UNAVAILABLE
        if tools:
            audit = _tool_research_headers(__user__, audit)
            if audit is None:
                # Never an unattributed mode request: the agent would refuse it with this code.
                return ERROR_MESSAGES["tool_research_disabled"]
        answer = self._answer(request, __event_emitter__, trimmed,
                              earlier_dropped=earlier_dropped, images_on=images_on, audit=audit,
                              research=research, tools=tools, draft=draft)
        if body.get("stream") is True:
            return _chunks(answer)
        return "".join([text async for text in answer])

    async def _answer(self, request: dict[str, Any], emit: Emitter | None,
                      trimmed: bool = False, *, earlier_dropped: bool = False,
                      images_on: bool = False,
                      audit: dict[str, str] | None = None,
                      research: bool = False, tools: bool = False,
                      draft: bool = False) -> AsyncIterator[str]:
        async def event(payload: dict[str, Any]) -> None:
            if emit is None:
                return
            try:
                await emit(payload)
            except Exception:  # noqa: BLE001 - Open WebUI's emitter, not our state
                return  # a lost banner must not fail or leak into the answer

        last_status: str | None = None

        async def status(text: str, done: bool) -> None:
            nonlocal last_status
            last_status = text
            await event({"type": "status", "data": {"description": text, "done": done}})

        async def step(text: str) -> None:
            # The Pipe's own first status already states the first step: a progress frame
            # that would repeat the status on show is not shown twice.
            if text != last_status:
                await status(text, False)

        shown = _CitationsFilter()
        try:
            if trimmed:
                await status(TRIMMED, False)
            if earlier_dropped:
                await status(EARLIER_IMAGE, False)
            # The tool-research entry numbers its steps (the agent's progress frames): its
            # first status, shown before the request, is the first step's.
            # A state of play searches nothing: no first status.
            if not draft:
                await status(PROGRESS.format(step=1, text=WORKING) if tools else WORKING, False)
            final: dict[str, Any] = {}
            timeout = httpx.Timeout(self.valves.TIMEOUT_S, connect=10.0)
            async with (
                httpx.AsyncClient(
                    base_url=self.valves.AGENT_URL.rstrip("/"), timeout=timeout,
                    transport=self._transport, trust_env=False, follow_redirects=False,
                ) as client,
                client.stream("POST", CHAT_PATH, json=request,
                              headers={"accept": "text/event-stream", **(audit or {})},
                              ) as response,
            ):
                if response.status_code != 200:
                    raw = b""
                    async for chunk in response.aiter_bytes():
                        raw += chunk
                        if len(raw) > ERROR_BODY_MAX_BYTES:
                            break
                    raise _Failure(_envelope_text(raw[:ERROR_BODY_MAX_BYTES]), incomplete=False)
                agent_list: list[str] = []
                async for delta in _deltas(response.aiter_lines(), final, agent_list,
                                           step if tools else None):
                    if text := shown.feed(delta):
                        yield text
            if text := shown.close():
                yield text
            # These replace pending line ends; the reference line stays last (the rating Action reads it there).
            request_id = final.get(_REQUEST_ID_KEY)
            # No reference on a turn kept out of the feedback store (ADR-0012 D6): it cannot be rated.
            reference = (REFERENCE_LINE.format(request_id=request_id)
                         if os.environ.get(REFERENCE_ENV) == "true" and isinstance(request_id, str)
                         and final.get("feedback_suppressed") is not True
                         else "")
            reads = _image_reads_block(final) if images_on else ""
            pending = "" if reference or reads else shown.newlines()
            if text := (agent_list[0] if agent_list else pending) + reads + reference:
                yield text
            for source in _source_events(final):
                await event(source)
            omitted = final.get("message_omitted_chars")
            shortened = type(omitted) is int and omitted > 0
            read_failed = images_on and final.get("image_read_failed") is True
            await status(_status_text(final)
                         + (f" · {_research_note(final)}" if research else "")
                         + (f" · {SHORTENED}" if shortened else "")
                         + (f" · {IMAGE_READ_FAILED}" if read_failed else "")
                         + (f" · {EARLIER_IMAGE}" if earlier_dropped else "")
                         + (f" · {TRIMMED}" if trimmed else ""), True)
        except _Failure as failure:
            text = shown.close() + shown.newlines()
            yield text + ("\n\n" if shown.emitted else "") + failure.text
            # "Cut off" only when some answer text was shown before the failure; a stream
            # that failed before any (the agent reports failures of its work before the
            # answer in the stream) is a failed request.
            await status(STATE_LABELS["generation_incomplete"]
                         if failure.incomplete and shown.emitted else FAILED, True)
        except Exception:  # noqa: BLE001 - the fixed-text boundary
            # Never raise into Open WebUI: it would show the exception text.
            try:
                text = shown.close() + shown.newlines()
            except Exception:  # noqa: BLE001 - the boundary must not raise
                text = ""
            yield text + ("\n\n" if shown.emitted else "") + UNREACHABLE
            await status(FAILED, True)
