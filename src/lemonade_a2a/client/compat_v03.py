"""Minimal outbound A2A 0.3 JSON-RPC client for trusted remote agents.

This intentionally keeps remote transport separate from the Lemonade inference
backend. Full 1.x outbound support can be added as another transport adapter.
"""

from __future__ import annotations

import uuid
from typing import Any

import httpx

from lemonade_a2a.client._ssrf_transport import SSRFGuardedTransport
from lemonade_a2a.client.errors import (
    AgentAuthenticationError,
    AgentDiscoveryError,
    RemoteAgentUnavailable,
    TaskExecutionError,
)
from lemonade_a2a.discovery import SSRFError, validate_remote_url

AUTH_STATUSES = frozenset({401, 403})


class RemoteA2AError(TaskExecutionError):
    """Remote A2A invocation returned an invalid response.

    Kept for callers written against the previous API; it is now part of the
    stable :mod:`lemonade_a2a.client.errors` taxonomy (a ``TaskExecutionError``).
    """


class RemoteA2AClient:
    def __init__(self, endpoint: str, *, timeout: float = 30.0, allow_local: bool = False) -> None:
        try:
            self.endpoint = validate_remote_url(endpoint, allow_local=allow_local)
        except ValueError as exc:  # includes SSRFError
            raise AgentDiscoveryError(f"remote agent endpoint is not allowed: {exc}") from exc
        self.timeout = timeout
        self.allow_local = allow_local

    async def send_message(self, parts: list[dict[str, Any]]) -> dict[str, Any]:
        """Send protocol 0.3 message parts to a trusted A2A endpoint.

        The reusable API takes protocol parts, not merchant-specific actions.
        Callers own negotiation of the remote Agent Card and protocol version.
        """
        if not parts or any(not isinstance(part, dict) or "kind" not in part for part in parts):
            raise ValueError("At least one well-formed A2A message part is required")
        request_id = uuid.uuid4().hex
        payload = {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": "message/send",
            "params": {
                "message": {
                    "messageId": uuid.uuid4().hex,
                    "role": "user",
                    "parts": parts,
                }
            },
        }
        transport = SSRFGuardedTransport(allow_local=self.allow_local)
        async with httpx.AsyncClient(
            timeout=self.timeout, follow_redirects=False, transport=transport, trust_env=False
        ) as client:
            try:
                response = await client.post(self.endpoint, json=payload)
                response.raise_for_status()
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code in AUTH_STATUSES:
                    raise AgentAuthenticationError(
                        f"remote agent refused the caller (HTTP {exc.response.status_code})"
                    ) from exc
                raise RemoteA2AError(
                    f"remote agent rejected the request (HTTP {exc.response.status_code})"
                ) from exc
            except SSRFError as exc:
                raise AgentDiscoveryError(f"remote agent address is not allowed: {exc}") from exc
            except httpx.HTTPError as exc:  # timeouts, DNS, refused connections
                raise RemoteAgentUnavailable("remote agent could not be contacted") from exc
            try:
                envelope = response.json()
            except ValueError as exc:
                raise RemoteA2AError("Remote A2A response is not JSON") from exc
        if not isinstance(envelope, dict) or envelope.get("jsonrpc") != "2.0":
            raise RemoteA2AError("Unexpected remote JSON-RPC response")
        if envelope.get("id") != request_id:
            raise RemoteA2AError("Remote JSON-RPC response identifier mismatch")
        if envelope.get("error"):
            raise RemoteA2AError(f"Remote A2A error: {envelope['error']}")
        if not isinstance(envelope.get("result"), dict):
            raise RemoteA2AError("Remote A2A result is missing or invalid")
        return envelope["result"]

    async def send_data(self, action: str, inputs: dict[str, Any]) -> dict[str, Any]:
        """Convenience wrapper for provider-defined action/input DataParts.

        The action/input convention is not defined by the A2A protocol.
        """
        if not action or not isinstance(inputs, dict):
            raise ValueError("action and inputs are required")
        return await self.send_message(
            [{"kind": "data", "data": {"action": action, "input": inputs}}]
        )
