"""Dashboard login: OIDC authorization code flow with PKCE, then a signed session cookie.

The dashboard is for humans, so it does not use the bearer tokens of the MCP endpoint. Only users on
the admin allow-list get in; everyone else who can log in at the identity provider sees a 403.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any

ALGORITHMS = ["RS256", "RS384", "RS512", "ES256", "ES384", "PS256", "EdDSA"]
LOGIN_COOKIE = "pf_login"
SESSION_COOKIE = "pf_session"
LOGIN_TTL = 600


@dataclass
class UiConfig:
    issuer: str
    client_id: str
    admins: tuple[str, ...]
    client_secret: str | None = None
    secret: bytes = field(default_factory=lambda: secrets.token_bytes(32))
    user_claim: str = "preferred_username"
    scope: str = "openid profile email"
    secure_cookies: bool = True
    session_seconds: int = 8 * 3600

    def allows(self, claims: dict[str, Any]) -> bool:
        """Admins are matched against the user claim, e-mail and subject, case-insensitively."""
        allowed = {a.casefold() for a in self.admins}
        mine = {str(claims.get(k)).casefold() for k in (self.user_claim, "email", "sub") if claims.get(k)}
        return bool(allowed & mine)


# ---------------------------------------------------------------- signed cookies


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def sign(secret: bytes, data: dict[str, Any], *, ttl: int) -> str:
    body = _b64(json.dumps({**data, "exp": int(time.time()) + ttl}, separators=(",", ":")).encode())
    return f"{body}.{_b64(hmac.new(secret, body.encode(), hashlib.sha256).digest())}"


def unsign(secret: bytes, token: str | None) -> dict[str, Any] | None:
    if not token or token.count(".") != 1:
        return None
    body, sig = token.split(".")
    good = _b64(hmac.new(secret, body.encode(), hashlib.sha256).digest())
    if not hmac.compare_digest(sig, good):
        return None
    try:
        data = json.loads(_unb64(body))
    except ValueError:
        return None
    return data if isinstance(data, dict) and data.get("exp", 0) > time.time() else None


# ---------------------------------------------------------------- identity provider (tests replace these two)


def fetch_json(url: str) -> dict[str, Any]:
    with urllib.request.urlopen(url, timeout=10) as r:  # noqa: S310 (issuer is operator configuration)
        return json.load(r)


def post_form(url: str, data: dict[str, str]) -> dict[str, Any]:
    req = urllib.request.Request(url, data=urllib.parse.urlencode(data).encode(), method="POST",
                                 headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:  # noqa: S310
            return json.load(r)
    except urllib.error.HTTPError as e:
        # the provider's error (e.g. invalid_grant) explains a failed login; it holds no secrets
        raise RuntimeError(f"token endpoint answered {e.code}: {e.read(500).decode(errors='replace')}") from e


def signing_key(jwks_uri: str, token: str) -> Any:
    import jwt

    return jwt.PyJWKClient(jwks_uri, cache_keys=True, lifespan=300).get_signing_key_from_jwt(token).key


class Oidc:
    """Talks to the identity provider. Blocking calls: run them with asyncio.to_thread."""

    def __init__(self, cfg: UiConfig):
        self.cfg = cfg
        self._meta: dict[str, Any] | None = None

    def meta(self) -> dict[str, Any]:
        if self._meta is None:
            self._meta = fetch_json(self.cfg.issuer.rstrip("/") + "/.well-known/openid-configuration")
        return self._meta

    def start(self, redirect_uri: str) -> tuple[str, dict[str, str]]:
        """Returns the provider URL to send the browser to, and the state to keep in the login cookie."""
        state, nonce = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
        verifier = secrets.token_urlsafe(48)  # 64 characters; RFC 7636 requires 43-128
        challenge = _b64(hashlib.sha256(verifier.encode()).digest())
        query = urllib.parse.urlencode({
            "response_type": "code", "client_id": self.cfg.client_id, "redirect_uri": redirect_uri,
            "scope": self.cfg.scope, "state": state, "nonce": nonce,
            "code_challenge": challenge, "code_challenge_method": "S256",
        })
        return f"{self.meta()['authorization_endpoint']}?{query}", {"state": state, "nonce": nonce, "verifier": verifier}

    def finish(self, code: str, redirect_uri: str, saved: dict[str, Any]) -> dict[str, Any]:
        """Exchange the code, verify the ID token and return its claims."""
        import jwt

        form = {"grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri,
                "client_id": self.cfg.client_id, "code_verifier": saved["verifier"]}
        if self.cfg.client_secret:
            form["client_secret"] = self.cfg.client_secret
        meta = self.meta()
        tokens = post_form(meta["token_endpoint"], form)
        id_token = tokens["id_token"]
        claims = jwt.decode(
            id_token, signing_key(meta["jwks_uri"], id_token), algorithms=ALGORITHMS, audience=self.cfg.client_id,
            issuer=self.cfg.issuer.rstrip("/"), options={"require": ["exp", "iss", "aud"]},
        )
        if not hmac.compare_digest(str(claims.get("nonce", "")), saved["nonce"]):
            raise ValueError("nonce mismatch")
        return claims
