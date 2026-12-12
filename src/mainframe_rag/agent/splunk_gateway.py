# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""The agent's client of the Splunk gateway (ADR-0017 D4): the tool-research Splunk search's
only network path, kept apart from the stage (`answer_tools`), which never holds a client."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any, Final

import httpx2

from mainframe_rag.agent.splunk_tool import (
    OUTCOME_CODES,
    SiteOffer,
    SplunkObservation,
    SplunkOffer,
    failed,
    observation_from_result,
    parse_target,
    target_days,
    utc_now,
)


class SplunkToolError(Exception):
    """A failed gateway call: a stable code only, never upstream text."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


AUDIT_TAG_HEADER: Final = "X-Rag-Audit-Tag"


class SplunkGateway:
    """The agent's client of the Splunk gateway: JSON-RPC over one POST per call, with the
    agent's own bearer secret; the user's audit tag on every tool call. The secret is never
    logged or shown (no repr of it)."""

    def __init__(
        self, url: str, secret: str, *, transport: httpx2.AsyncBaseTransport | None = None
    ) -> None:
        self._url = url.rstrip("/") + "/mcp"
        self._secret = secret.strip()
        self._transport = transport
        self._ids = 0

    def __repr__(self) -> str:
        return "SplunkGateway()"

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
            raise SplunkToolError("timeout") from None
        except httpx2.HTTPError:
            raise SplunkToolError("upstream_error") from None
        if reply.status_code in (401, 403):
            raise SplunkToolError("unauthorized")
        try:
            doc = reply.json()
        except ValueError:
            raise SplunkToolError("upstream_error") from None
        if reply.status_code != 200 or not isinstance(doc, dict) or "result" not in doc:
            raise SplunkToolError("upstream_error")
        return doc["result"]

    async def listing(self, timeout_s: float = 10.0) -> dict[str, Mapping[str, Any]]:
        """The gateway's tools for this caller, name to its whole entry (description, input
        schema and, for a site template, `_meta`)."""
        result = await self._rpc("tools/list", {}, None, timeout_s)
        tools = result.get("tools") if isinstance(result, dict) else None
        if not isinstance(tools, list):
            raise SplunkToolError("upstream_error")
        return {t["name"]: t for t in tools if isinstance(t, dict) and isinstance(t.get("name"), str)}

    async def list_tools(self, timeout_s: float = 10.0) -> dict[str, Mapping[str, Any]]:
        """The gateway's tools for this caller, name to input schema."""
        return {name: entry.get("inputSchema") or {} for name, entry in (await self.listing(timeout_s)).items()}

    async def call(
        self, tool: str, arguments: Mapping[str, Any], tag: str, timeout_s: float
    ) -> Mapping[str, Any]:
        """One tool call; an `isError` answer raises its fixed gateway code."""
        result = await self._rpc("tools/call", {"name": tool, "arguments": dict(arguments)}, tag, timeout_s)
        if not isinstance(result, dict):
            raise SplunkToolError("upstream_error")
        if result.get("isError"):
            code = "upstream_error"
            content = result.get("content")
            if isinstance(content, list) and content and isinstance(content[0], dict):
                try:
                    found = json.loads(content[0].get("text") or "").get("code")
                except (ValueError, AttributeError):
                    found = None
                code = found if found in OUTCOME_CODES else ("timeout" if found == "upstream_timeout" else code)
                # upstream_protocol, internal and any code this client does not know: upstream_error.
            raise SplunkToolError(code)
        return result


async def search(
    gateway: SplunkGateway | None, offers: Sequence[SplunkOffer], target: str, tag: str,
    timeout_s: float,
) -> SplunkObservation:
    """One search of a canonical target (`splunk_tool.validated_target`): its template and
    parameters through the gateway with the user's audit tag, as an observation. A target that
    does not parse back, or no client, is `denied` with no call; a failed call is its fixed
    outcome with no rows. A site template is called by its own name with its parameters, window
    and rows; its observation names the template and the window only (ADR-0017 S13)."""
    days = target_days(target)
    parsed = parse_target(target, offers)
    if parsed is None or gateway is None:
        return failed(target, days, "invalid_arguments")
    offer, arguments = parsed
    tool = offer.name if isinstance(offer, SiteOffer) else offer.tool
    try:
        result = await gateway.call(tool, arguments, tag, timeout_s)
    except SplunkToolError as exc:
        return failed(target, days, exc.code, utc_now())
    lag = offer.lag_s if isinstance(offer, SiteOffer) and offer.lags_into(arguments["latest"]) else None
    return observation_from_result(target, days, result, lag)
