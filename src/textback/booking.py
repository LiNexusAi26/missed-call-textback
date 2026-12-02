"""Booking backends. The real one talks to receptionist-mcp over MCP, so the SMS flow and
the voice agent share one calendar, one set of business rules, and one caller history."""

from __future__ import annotations

import json
import os
import shlex
import sys
from typing import Any, Protocol


class BookingError(Exception):
    """Expected failure the customer should hear about (slot taken, closed, etc.)."""


class BookingBackend(Protocol):
    def next_slots(self, service_id: str, limit: int = 3) -> list[str]: ...
    def book(self, phone: str, name: str, service_id: str, starts_at: str, notes: str) -> dict: ...
    def lookup(self, phone: str) -> dict: ...


class ReceptionistMCP:
    """MCP client for receptionist-mcp (github.com/LiNexusAi26/receptionist-mcp).

    target: a streamable-HTTP URL ("http://127.0.0.1:8000/mcp"), or a command line that
    starts the server over stdio ("receptionist-mcp --config business.json --db r.db").
    """

    def __init__(self, target: str) -> None:
        self.target = target

    def _call(self, tool: str, args: dict[str, Any]) -> dict:
        import anyio

        try:
            return anyio.run(self._acall, tool, args)
        except BaseExceptionGroup as group:  # surface the real cause, not "errors in a TaskGroup"
            leaf = group
            while isinstance(leaf, BaseExceptionGroup):
                leaf = leaf.exceptions[0]
            raise leaf from None

    async def _acall(self, tool: str, args: dict[str, Any]) -> dict:
        from mcp import StdioServerParameters
        from mcp.client import Client
        from mcp.client.stdio import stdio_client

        if self.target.startswith(("http://", "https://")):
            transport: Any = self.target
        else:
            parts = shlex.split(self.target)
            params = StdioServerParameters(command=parts[0], args=parts[1:], env=dict(os.environ))
            transport = stdio_client(params, errlog=sys.stderr)
        async with Client(transport) as client:
            result = await client.call_tool(tool, args)
        text = result.content[0].text if result.content else ""
        if result.is_error:
            raise BookingError(text.removeprefix(f"Error executing tool {tool}: "))
        data = result.structured_content or json.loads(text)
        return data.get("result", data) if isinstance(data, dict) else data

    def next_slots(self, service_id, limit=3):
        return self._call("check_availability", {"service_id": service_id})["slots"][:limit]

    def book(self, phone, name, service_id, starts_at, notes):
        return self._call("book_appointment", {"phone": phone, "name": name, "service_id": service_id,
                                               "starts_at": starts_at, "notes": notes})

    def lookup(self, phone):
        return self._call("lookup_caller", {"phone": phone})
