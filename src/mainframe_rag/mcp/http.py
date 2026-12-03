"""HTTP transport launch shared by the MCP entry points.

Only HTTP configures logging: stdio owns stdout for JSON-RPC framing.
"""

from __future__ import annotations

from typing import Any

from mainframe_rag.logs import configure_logging

_HTTP_LOG_LEVEL = "warning"


def serve_http(app: Any, host: str, port: int) -> None:
    """Run one MCP ASGI app under uvicorn with the repository JSON log; `log_config=None`
    stops uvicorn replacing the JSON handler with its plain-text ones."""
    import uvicorn

    configure_logging(_HTTP_LOG_LEVEL)
    uvicorn.run(app, host=host, port=port, log_level=_HTTP_LOG_LEVEL, log_config=None)
