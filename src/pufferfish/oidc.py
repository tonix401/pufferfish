"""Optional external identities: JWT access tokens from an OIDC issuer.

Tokens are verified against the issuer's JWKS (signature, iss, aud, exp). The
agent name comes from a claim (default "sub"); scopes from "scope" (space
separated) or "scp" (list), limited to pufferfish's scopes. External agents are
provisioned into the agents table on first use so they can be addressed, and
revoking them there locks them out even with a valid token.

Requires the "oidc" extra (PyJWT with crypto).
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import urllib.request
from typing import Any

from mcp.server.auth.provider import AccessToken

from . import audit, auth, db

ALGORITHMS = ["RS256", "RS384", "RS512", "ES256", "ES384", "PS256", "EdDSA"]
EXTERNAL_PREFIX = "ext:"  # key_hash marker: can never equal a sha256 hex digest


def _provision(conn: sqlite3.Connection, name: str, issuer: str) -> bool:
    """Ensure an agents row exists. Returns False if the agent is revoked."""
    row = conn.execute("SELECT revoked_at FROM agents WHERE name = ?", (name,)).fetchone()
    if row is not None:
        return row["revoked_at"] is None
    with db.tx(conn):
        conn.execute(
            "INSERT INTO agents (name, key_hash, scopes, created_at) VALUES (?, ?, '', ?)",
            (name, EXTERNAL_PREFIX + name, audit.now()),
        )
        audit.record(conn, agent=name, action="agent.provision", target=f"agent:{name}", payload={"issuer": issuer})
    return True


def _fail(conn: sqlite3.Connection, reason: str) -> None:
    with db.tx(conn):
        audit.record(conn, agent="anonymous", action="auth.fail", target="auth", payload={"jwt": reason[:200]})


class JwtVerifier:
    def __init__(
        self, store: db.Store, *, issuer: str, audience: str, jwks_url: str | None = None,
        agent_claim: str = "sub",
    ):
        import jwt  # optional dependency

        self._jwt = jwt
        self.store = store
        self.issuer = issuer.rstrip("/")
        self.audience = audience
        self.agent_claim = agent_claim
        self._jwks_url = jwks_url
        self._client: Any = None

    def _jwks_client(self) -> Any:
        if self._client is None:
            url = self._jwks_url
            if url is None:  # OIDC discovery
                with urllib.request.urlopen(f"{self.issuer}/.well-known/openid-configuration", timeout=10) as r:
                    url = json.load(r)["jwks_uri"]
            self._client = self._jwt.PyJWKClient(url, cache_keys=True, lifespan=300)
        return self._client

    def _claims(self, token: str) -> tuple[dict[str, Any] | None, str]:
        """Network + crypto only (no DB). Returns (claims, "") or (None, reason)."""
        jwt = self._jwt
        try:
            key = self._jwks_client().get_signing_key_from_jwt(token)
            claims = jwt.decode(
                token, key.key, algorithms=ALGORITHMS, audience=self.audience, issuer=self.issuer,
                options={"require": ["exp", "iss", "aud"]},
            )
        except (jwt.PyJWTError, OSError, KeyError, ValueError) as e:
            return None, f"{type(e).__name__}: {e}"
        name = claims.get(self.agent_claim)
        if not isinstance(name, str) or not auth.NAME_RE.match(name):
            return None, f"claim {self.agent_claim!r} is not a valid agent name: {name!r}"
        return claims, ""

    def _admit(self, conn: sqlite3.Connection, claims: dict[str, Any]) -> bool:
        name = claims[self.agent_claim]
        if not isinstance(name, str) or not auth.NAME_RE.match(name):  # e.g. "ui:x" would act as the dashboard
            _fail(conn, f"token names an invalid agent {str(name)[:80]!r}")
            return False
        if _provision(conn, name, self.issuer):
            return True
        _fail(conn, f"agent {name} is revoked")
        return False

    async def verify_token(self, token: str) -> AccessToken | None:
        # The JWKS fetch may block on the network, so it runs off the event loop and outside the DB lock.
        claims, reason = await asyncio.to_thread(self._claims, token)
        if claims is None:
            await self.store.run(_fail, reason)
            return None
        if not await self.store.run(self._admit, claims):
            return None
        raw = claims.get("scope", claims.get("scp", []))
        granted = raw.split() if isinstance(raw, str) else list(raw)
        return AccessToken(
            token=token, client_id=claims[self.agent_claim], scopes=[s for s in auth.SCOPES if s in granted],
            expires_at=claims.get("exp"), subject=claims.get("sub"), claims={"iss": claims.get("iss")},
        )


class ChainVerifier:
    """API keys ("pf_...") go to the key verifier, everything else to the JWT verifier."""

    def __init__(self, keys: auth.ApiKeyVerifier, jwt: JwtVerifier):
        self.keys, self.jwt = keys, jwt

    async def verify_token(self, token: str) -> AccessToken | None:
        if token.startswith(auth.KEY_PREFIX):
            return await self.keys.verify_token(token)
        return await self.jwt.verify_token(token)
