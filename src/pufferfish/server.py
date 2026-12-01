"""MCP server: tools on top of the store, served over Streamable HTTP with bearer auth."""

from __future__ import annotations

from urllib.parse import urlsplit

from mcp.server import MCPServer
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.settings import AuthSettings
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import AnyHttpUrl, BaseModel
from starlette.applications import Starlette

from . import __version__, auth, db

INSTRUCTIONS = (
    "pufferfish is a shared coordination server for agents: message board, direct messages, "
    "todo lists, processes and jobs. Every call is attributed to your agent identity and audited."
)


class WhoAmI(BaseModel):
    agent: str
    scopes: list[str]


def _caller() -> auth.Agent:
    tok = get_access_token()
    if tok is None:  # only reachable if the server is mounted without auth
        raise PermissionError("unauthenticated")
    return auth.Agent(tok.client_id, list(tok.scopes))


def build_server(store: db.Store, *, public_url: str) -> MCPServer:
    resource = public_url.rstrip("/") + "/mcp"
    mcp = MCPServer(
        "pufferfish",
        version=__version__,
        instructions=INSTRUCTIONS,
        token_verifier=auth.ApiKeyVerifier(store),
        auth=AuthSettings(
            # API keys are issued by pufferfish itself, so the server is its own issuer.
            issuer_url=AnyHttpUrl(public_url),
            resource_server_url=AnyHttpUrl(resource),
            required_scopes=["read"],
            validate_token_resource=False,
        ),
    )

    @mcp.tool()
    def whoami() -> WhoAmI:
        """Return the agent identity and scopes of the current API key."""
        a = _caller()
        return WhoAmI(agent=a.name, scopes=a.scopes)

    return mcp


def build_app(store: db.Store, *, public_url: str, allowed_hosts: list[str] | None = None) -> Starlette:
    netloc = urlsplit(public_url).netloc
    hosts: list[str] = sorted({netloc, "127.0.0.1:*", "localhost:*", "[::1]:*", *(allowed_hosts or [])})
    security = TransportSecuritySettings(allowed_hosts=hosts, allowed_origins=[])
    return build_server(store, public_url=public_url).streamable_http_app(transport_security=security)
