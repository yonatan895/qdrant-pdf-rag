"""HTTP transport launch shared by the MCP entry points.

Only the HTTP branch configures logging: the stdio transports own stdout for
JSON-RPC framing, so it must stay free of log lines.
"""

from __future__ import annotations

from typing import Any

from mainframe_rag.logs import configure_logging

_HTTP_LOG_LEVEL = "warning"


def serve_http(app: Any, host: str, port: int) -> None:
    """Run one MCP ASGI app under uvicorn with the repository JSON log.

    uvicorn's default log config installs plain-text handlers on `uvicorn`,
    `uvicorn.error` and `uvicorn.access`, which print rendered tracebacks.
    So configure the JSON handler first and pass `log_config=None`: uvicorn
    still applies the warning level and its access-log switch but never
    replaces the handler.
    """
    import uvicorn

    configure_logging(_HTTP_LOG_LEVEL)
    uvicorn.run(app, host=host, port=port, log_level=_HTTP_LOG_LEVEL, log_config=None)
