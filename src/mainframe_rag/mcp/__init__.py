"""Read-only Zowe MCP bridge over FTP (ADR-0003).

stdio and Streamable HTTP framing around the four allowlisted read tools in
`bridge.py`. The dispatch table is the capability lock: `tools/call` rejects
any other tool before touching the network.
"""

from __future__ import annotations
