# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""The agent's client of the GitLab gateway (ADR-0017 D4): the tool-research GitLab reads' only
network path, kept apart from the stage (`answer_tools`), which never holds a client."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any, Final

import httpx2

from mainframe_rag.agent.gitlab_tool import (
    OUTCOME_CODES,
    GitLabObservation,
    arguments_of,
    failed,
    observation_from_result,
    validated_target,
)
from mainframe_rag.agent.splunk_tool import utc_now

AUDIT_TAG_HEADER: Final = "X-Rag-Audit-Tag"


class GitLabToolError(Exception):
    """A failed gateway call: a stable code only, never upstream text."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class GitLabGateway:
    """JSON-RPC over one POST per call, with the agent's own bearer secret and the user's audit
    tag on every tool call. The secret is never logged or shown (no repr of it)."""

    def __init__(self, url: str, secret: str, *, transport: httpx2.AsyncBaseTransport | None = None) -> None:
        self._url = url.rstrip("/") + "/mcp"
        self._secret = secret.strip()
        self._transport = transport
        self._ids = 0

    def __repr__(self) -> str:
        return "GitLabGateway()"

    async def _rpc(self, method: str, params: Mapping[str, Any], tag: str | None, timeout_s: float) -> Any:
        self._ids += 1
        headers = {"Authorization": f"Bearer {self._secret}", "Accept": "application/json"}
        if tag is not None:
            headers[AUDIT_TAG_HEADER] = tag
        payload = {"jsonrpc": "2.0", "id": self._ids, "method": method, "params": dict(params)}
        try:
            async with httpx2.AsyncClient(transport=self._transport, timeout=timeout_s,
                                          follow_redirects=False, trust_env=False) as client:
                reply = await client.post(self._url, json=payload, headers=headers)
        except httpx2.TimeoutException:
            raise GitLabToolError("timeout") from None
        except httpx2.HTTPError:
            raise GitLabToolError("upstream_error") from None
        if reply.status_code in (401, 403):
            raise GitLabToolError("unauthorized")
        try:
            doc = reply.json()
        except ValueError:
            raise GitLabToolError("upstream_error") from None
        if reply.status_code != 200 or not isinstance(doc, dict) or "result" not in doc:
            raise GitLabToolError("upstream_error")
        return doc["result"]

    async def list_tools(self, timeout_s: float = 10.0) -> dict[str, Mapping[str, Any]]:
        """The gateway's tools for this caller, name to input schema."""
        result = await self._rpc("tools/list", {}, None, timeout_s)
        tools = result.get("tools") if isinstance(result, dict) else None
        if not isinstance(tools, list):
            raise GitLabToolError("upstream_error")
        return {t["name"]: t.get("inputSchema") or {} for t in tools
                if isinstance(t, dict) and isinstance(t.get("name"), str)}

    async def call(self, tool: str, arguments: Mapping[str, Any], tag: str, timeout_s: float) -> Mapping[str, Any]:
        """One tool call; an `isError` answer raises its fixed gateway code."""
        result = await self._rpc("tools/call", {"name": tool, "arguments": dict(arguments)}, tag, timeout_s)
        if not isinstance(result, dict):
            raise GitLabToolError("upstream_error")
        if result.get("isError"):
            content = result.get("content")
            found = None
            if isinstance(content, list) and content and isinstance(content[0], dict):
                try:
                    found = json.loads(content[0].get("text") or "").get("code")
                except (ValueError, AttributeError):
                    found = None
            # upstream_timeout is this client's timeout; any code it does not know: upstream_error.
            found = "timeout" if found == "upstream_timeout" else found
            raise GitLabToolError(found if found in OUTCOME_CODES else "upstream_error")
        return result


async def read(gateway: GitLabGateway | None, schemas: Mapping[str, Mapping[str, Any]], tool: str,
               target: str, tag: str, timeout_s: float) -> GitLabObservation:
    """One read of a canonical target (`gitlab_tool.validated_target`) through the gateway with
    the user's audit tag, as an observation. A target that does not check again, or no client,
    is `denied` with no call; a failed call is its fixed outcome with no text."""
    arguments = arguments_of(tool, target)
    if gateway is None or validated_target(tool, arguments, schemas) != target:
        return failed(tool, target, "invalid_arguments")
    try:
        result = await gateway.call(tool, arguments, tag, timeout_s)
    except GitLabToolError as exc:
        return failed(tool, target, exc.code, utc_now())
    return observation_from_result(tool, target, result)
