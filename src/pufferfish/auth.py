"""Per-agent API keys and the MCP TokenVerifier that checks them."""

from __future__ import annotations

import hashlib
import re
import secrets
import sqlite3
from dataclasses import dataclass

from mcp.server.auth.provider import AccessToken

from . import audit, db
from . import modules as _modules

SCOPES = ("read", "write", "approve", "admin")
KEY_PREFIX = "pf_"
# Agent names appear in "@name" mentions and DM channels, so they share the channel-name rules.
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


class AuthError(Exception):
    pass


@dataclass(frozen=True)
class Agent:
    name: str
    scopes: list[str]


def _hash(key: str) -> str:
    # Keys are 256-bit random values, so a fast hash is sufficient (no password stretching needed).
    return hashlib.sha256(key.encode()).hexdigest()


def create_agent(
    conn: sqlite3.Connection, name: str, *, scopes: list[str], by: str = "system", modules: list[str] | None = None,
) -> str:
    """Create an agent and return its API key. The key is not stored and cannot be shown again."""
    if not NAME_RE.match(name):
        raise AuthError(f"invalid agent name {name!r}: use 1-64 of a-z 0-9 _ -, starting with a letter or digit")
    bad = [s for s in scopes if s not in SCOPES]
    if bad:
        raise AuthError(f"unknown scope(s): {', '.join(bad)}; valid: {', '.join(SCOPES)}")
    mods = None if modules is None else " ".join(m for m in _modules.parse(modules) if m != _modules.CORE)
    key = KEY_PREFIX + secrets.token_urlsafe(32)
    with db.tx(conn):
        if conn.execute("SELECT 1 FROM agents WHERE name = ?", (name,)).fetchone():
            raise AuthError(f"agent {name!r} exists")
        conn.execute(
            "INSERT INTO agents (name, key_hash, scopes, created_at, modules) VALUES (?, ?, ?, ?, ?)",
            (name, _hash(key), " ".join(scopes), audit.now(), mods),
        )
        audit.record(conn, agent=by, action="agent.create", target=f"agent:{name}",
                     payload={"scopes": scopes, **({"modules": mods.split()} if mods is not None else {})})
    return key


def revoke_agent(conn: sqlite3.Connection, name: str, *, by: str = "system") -> None:
    with db.tx(conn):
        cur = conn.execute(
            "UPDATE agents SET revoked_at = ? WHERE name = ? AND revoked_at IS NULL", (audit.now(), name)
        )
        if cur.rowcount == 0:
            raise AuthError(f"no active agent {name!r}")
        audit.record(conn, agent=by, action="agent.revoke", target=f"agent:{name}", payload={})


def lookup(conn: sqlite3.Connection, key: str) -> Agent | None:
    if not key.startswith(KEY_PREFIX):
        return None
    row = conn.execute(
        "SELECT name, scopes FROM agents WHERE key_hash = ? AND revoked_at IS NULL", (_hash(key),)
    ).fetchone()
    return Agent(row["name"], row["scopes"].split()) if row else None


def list_agents(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute("SELECT name, scopes, created_at, revoked_at, modules FROM agents ORDER BY name").fetchall()


def agent_modules(conn: sqlite3.Connection, name: str) -> list[str] | None:
    """The modules a key is limited to; None = no limit of its own (OIDC agents have no row, so no limit)."""
    row = conn.execute("SELECT modules FROM agents WHERE name = ?", (name,)).fetchone()
    return None if row is None or row["modules"] is None else row["modules"].split()


def set_agent_modules(conn: sqlite3.Connection, name: str, modules: list[str] | None, *, by: str = "system") -> list[str] | None:
    """Limit a key to some modules (None or ["all"] lifts the limit). core is always available."""
    mods = None if modules is None or list(modules) == ["all"] else [m for m in _modules.parse(modules) if m != _modules.CORE]
    with db.tx(conn):
        cur = conn.execute("UPDATE agents SET modules = ? WHERE name = ? AND revoked_at IS NULL",
                           (None if mods is None else " ".join(mods), name))
        if cur.rowcount == 0:
            raise AuthError(f"no active agent {name!r}")
        audit.record(conn, agent=by, action="agent.modules", target=f"agent:{name}", payload={"modules": mods})
    return mods


def _check_key(conn: sqlite3.Connection, token: str) -> Agent | None:
    agent = lookup(conn, token)
    if agent is None:
        # Record a fingerprint only, never the presented secret.
        with db.tx(conn):
            audit.record(
                conn, agent="anonymous", action="auth.fail", target="auth",
                payload={"key_fp": _hash(token)[:12]},
            )
    return agent


def record_denial(conn: sqlite3.Connection, agent: str, tool: str, scope: str) -> None:
    with db.tx(conn):
        audit.record(conn, agent=agent, action="auth.denied", target=f"tool:{tool}", payload={"scope": scope})


class ApiKeyVerifier:
    """mcp TokenVerifier backed by the agents table. Failed attempts are audited."""

    def __init__(self, store: db.Store):
        self.store = store

    async def verify_token(self, token: str) -> AccessToken | None:
        agent = await self.store.run(_check_key, token)
        if agent is None:
            return None
        return AccessToken(token=token, client_id=agent.name, scopes=agent.scopes)
