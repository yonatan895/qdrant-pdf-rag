"""Process-wide logging state a test may change, put back for the next test.

``mainframe_rag.logs.configure_logging`` (run by every agent lifespan) replaces the root
handlers with one bound to the ``sys.stderr`` of that moment and lowers the root level.
Under capsys that stream is a capture file closed when the test ends, so a later test's
INFO record (an httpx2 request line) would print a "Logging error" report, with the
caller's stack, into whatever that test captures.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager

# The server loggers configure_logging reroutes (mainframe_rag.logs._SERVER_LOGGERS);
# named here so tests that never start a server do not import the tracing stack.
SERVER_LOGGERS = ("uvicorn", "uvicorn.error", "uvicorn.access")


def _pytest_owned(handler: logging.Handler) -> bool:
    return type(handler).__module__.startswith("_pytest")


@contextmanager
def restored_logging() -> Iterator[None]:
    """Restore the root handlers and level and the server loggers' routing on exit."""
    root = logging.getLogger()
    servers = [logging.getLogger(name) for name in SERVER_LOGGERS]
    handlers, level = root.handlers[:], root.level
    routing = [(server.handlers[:], server.propagate) for server in servers]
    try:
        yield
    finally:
        # pytest adds and removes its own capture handlers around each phase.
        added_by_pytest = [h for h in root.handlers if h not in handlers and _pytest_owned(h)]
        root.handlers[:] = [*handlers, *added_by_pytest]
        root.setLevel(level)
        for server, (server_handlers, propagate) in zip(servers, routing, strict=True):
            server.handlers[:] = server_handlers
            server.propagate = propagate
