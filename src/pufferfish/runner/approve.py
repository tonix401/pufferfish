"""stdio MCP server that Claude Code uses as --permission-prompt-tool: it asks the dashboard.

Runs as a child of the runner (env PF_URL, PF_KEY, PF_SESSION). Allow/deny comes from the dashboard user;
no answer within WAIT_SECONDS counts as a deny.
"""

from __future__ import annotations

import json
import os
import ssl
import time
from typing import Any

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.server import MCPServer
from mcp.types import TextContent

WAIT_SECONDS = 600


async def ask(tool_name: str, tool_input: dict[str, Any]) -> dict[str, Any]:
    cafile = os.environ.get("PF_CAFILE")
    verify: Any = ssl.create_default_context(cafile=cafile) if cafile else True
    async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {os.environ['PF_KEY']}"}, verify=verify,
                                  timeout=90) as http:
        async with Client(streamable_http_client(os.environ["PF_URL"], http_client=http)) as client:
            async def call(name: str, args: dict[str, Any]) -> dict[str, Any]:
                r = await client.call_tool(name, args)
                if r.is_error:
                    raise RuntimeError(" ".join(getattr(c, "text", "") for c in r.content))
                return r.structured_content or {}

            ap = await call("session_approval_request", {"id": int(os.environ["PF_SESSION"]), "tool": tool_name,
                                                         "input": tool_input})
            deadline = time.monotonic() + WAIT_SECONDS
            while ap["status"] == "pending" and time.monotonic() < deadline:
                ap = await call("session_approval", {"approval_id": ap["id"], "wait_seconds": 25})
    if ap["status"] == "approved":
        return {"behavior": "allow", "updatedInput": tool_input}
    why = ap.get("reason") or ("no answer from the dashboard" if ap["status"] == "pending" else "denied in the dashboard")
    return {"behavior": "deny", "message": f"Not allowed: {why}"}


def build() -> MCPServer:
    server = MCPServer("pfapprove")

    @server.tool()
    async def approve(tool_name: str, input: dict[str, Any], tool_use_id: str | None = None) -> list[TextContent]:
        """Ask the pufferfish dashboard whether this tool call may run.

        Returns exactly one plain text block: Claude Code rejects a result that also carries structured content.
        """
        try:
            answer = await ask(tool_name, input)
        except Exception as e:  # noqa: BLE001  (fail closed)
            answer = {"behavior": "deny", "message": f"approval service unavailable: {e}"}
        return [TextContent(type="text", text=json.dumps(answer))]

    return server


if __name__ == "__main__":
    build().run("stdio")
