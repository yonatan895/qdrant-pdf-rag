"""One JSON-per-line logging config for ingest and agent (uvicorn included).

Callers log ids, counts, timings and error *types* only: never secrets, manual text,
queries, prompts, evidence, responses, headers or source paths. Tracebacks render as
frame locations without messages or source text.
"""

from __future__ import annotations

import json
import logging
import re
import time
import traceback

from mainframe_rag.tracing import current_trace_ids


def json_log(request_id: str, action: str, **fields: object) -> str:
    """One JSON log line body: request id, action, then bounded fields."""
    return json.dumps({"request_id": request_id, "action": action, **fields})


def error_type(exc: BaseException | None) -> str:
    """Stable telemetry label for a failure: the class name only. Messages carry query
    text, URLs, paths and upstream bodies, so no telemetry surface exports str(exc)."""
    if exc is None:
        return "Error"
    return type(exc).__name__ or "Error"


def _frame_locations(exc_info) -> list[str]:
    """path:function:line per frame, outermost first; no messages, locals or source."""
    _, _, tb = exc_info
    locations = []
    for frame in traceback.extract_tb(tb):
        locations.append(f"{frame.filename}:{frame.name}:{frame.lineno}")
    return locations


_TRACEBACK_HEAD = "Traceback (most recent call last):"
_RENDERED_FRAME = re.compile(r'^\s*File "([^"]+)", line (\d+), in (\S+)', re.MULTILINE)
_RENDERED_TRACEBACK = "rendered traceback withheld"


def _withhold_rendered_traceback(message: str) -> tuple[str, dict[str, str]]:
    """Strip a rendered traceback from a plain message (uvicorn logs Starlette's
    format_exc() text on lifespan failure) to head text, error type and frame locations."""
    head, found, rendered = message.partition(_TRACEBACK_HEAD)
    if not found:
        return message, {}
    trace = "\n".join(
        f"{path}:{function}:{line}" for path, line, function in _RENDERED_FRAME.findall(rendered)
    )
    final = next((ln for ln in reversed(rendered.splitlines()) if ln.strip()), "")
    name = final.split(":", 1)[0].strip().rsplit(".", 1)[-1]
    return head.strip() or _RENDERED_TRACEBACK, {
        "error_type": name if name.isidentifier() else "Error",
        "trace": trace,
    }


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(record.created)),
            "level": record.levelname,
            "logger": record.name,
        }
        message = record.getMessage()
        try:
            parsed = json.loads(message)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            # Envelope last so an event dict never shadows ts/level/logger.
            payload = {**parsed, **payload}
        else:
            payload["message"], rendered = _withhold_rendered_traceback(message)
            payload.update(rendered)
        # An explicit caller trace id wins over the ambient span context.
        for key, value in current_trace_ids().items():
            payload.setdefault(key, value)
        if record.exc_info:
            payload["error_type"] = error_type(record.exc_info[1])
            payload["trace"] = "\n".join(_frame_locations(record.exc_info))
        return json.dumps(payload, separators=(",", ":"), default=str)


_SERVER_LOGGERS = ("uvicorn", "uvicorn.error", "uvicorn.access")


def configure_logging(level: str = "INFO") -> None:
    """Install the JSON handler on the root logger (idempotent)."""
    try:
        resolved = logging.getLevelNamesMapping()[level.upper()]
    except KeyError:
        raise ValueError(
            f"LOG_LEVEL must be a standard level name, got {level!r}"
        ) from None
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(resolved)
    # Uvicorn's own plain-text handlers would print full tracebacks; route them through
    # JSON. A logger uvicorn disabled (--no-access-log) stays disabled.
    for name in _SERVER_LOGGERS:
        server = logging.getLogger(name)
        if not server.handlers and not server.propagate:
            continue
        server.handlers = []
        server.propagate = True
