"""External identities: JWTs from an OIDC issuer, verified against its JWKS."""

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm

from pufferfish import auth, db, modules, oidc

ISS = "https://idp.example"
AUD = "https://hub.example/mcp"


@pytest.fixture(scope="module")
def keys():
    good = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    evil = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return good, evil


@pytest.fixture
def jwks_url(keys):
    jwk = json.loads(RSAAlgorithm.to_jwk(keys[0].public_key()))
    body = json.dumps({"keys": [{**jwk, "kid": "k1", "use": "sig", "alg": "RS256"}]}).encode()

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{srv.server_port}/jwks.json"
    srv.shutdown()
    srv.server_close()


@pytest.fixture
def store(tmp_path):
    s = db.Store(tmp_path / "pf.db")
    yield s
    s.close()


def token(key, **over):
    now = int(time.time())
    claims = {"iss": ISS, "aud": AUD, "sub": "ci-bot", "scope": "read write openid", "iat": now, "exp": now + 300}
    claims.update(over)
    claims = {k: v for k, v in claims.items() if v is not None}
    return jwt.encode(claims, key, algorithm="RS256", headers={"kid": "k1"})


@pytest.fixture
def verifier(store, jwks_url):
    return oidc.JwtVerifier(store, issuer=ISS, audience=AUD, jwks_url=jwks_url)


async def test_valid_token_maps_to_an_agent_with_token_scopes(verifier, keys, store):
    tok = await verifier.verify_token(token(keys[0]))

    assert tok is not None and tok.client_id == "ci-bot" and tok.scopes == ["read", "write"]
    row = store.conn.execute("SELECT name FROM agents WHERE name = 'ci-bot'").fetchone()
    assert row is not None  # provisioned, so others can DM and assign it
    await verifier.verify_token(token(keys[0]))
    n = store.conn.execute("SELECT count(*) FROM events WHERE action = 'agent.provision'").fetchone()[0]
    assert n == 1


@pytest.mark.parametrize("over, signer", [
    ({"aud": "https://other/mcp"}, 0),
    ({"iss": "https://evil.example"}, 0),
    ({"exp": int(time.time()) - 10}, 0),
    ({"exp": None}, 0),                     # exp is required
    ({"sub": "Not A Valid Name"}, 0),
    ({}, 1),                                # signed by an unknown key
])
async def test_bad_tokens_are_rejected_and_audited(verifier, keys, store, over, signer):
    assert await verifier.verify_token(token(keys[signer], **over)) is None
    assert store.conn.execute("SELECT count(*) FROM events WHERE action = 'auth.fail'").fetchone()[0] == 1


async def test_revoked_external_agent_is_rejected(verifier, keys, store):
    await verifier.verify_token(token(keys[0]))
    auth.revoke_agent(store.conn, "ci-bot")
    assert await verifier.verify_token(token(keys[0])) is None


async def test_scp_list_claim_and_custom_agent_claim(store, jwks_url, keys):
    v = oidc.JwtVerifier(store, issuer=ISS, audience=AUD, jwks_url=jwks_url, agent_claim="client_id")
    tok = await v.verify_token(token(keys[0], scope=None, scp=["read", "admin"], client_id="deployer"))
    assert tok is not None and tok.client_id == "deployer" and tok.scopes == ["read", "admin"]


async def test_chain_accepts_api_keys_and_jwts(store, jwks_url, keys):
    key = auth.create_agent(store.conn, "alice", scopes=["read"])
    chain = oidc.ChainVerifier(auth.ApiKeyVerifier(store),
                               oidc.JwtVerifier(store, issuer=ISS, audience=AUD, jwks_url=jwks_url))

    a = await chain.verify_token(key)
    b = await chain.verify_token(token(keys[0]))

    assert a is not None and a.client_id == "alice"
    assert b is not None and b.client_id == "ci-bot"


async def test_jwt_works_end_to_end_over_http(tmp_path, jwks_url, keys):
    import socket

    import httpx2
    import uvicorn
    from mcp import Client
    from mcp.client.streamable_http import streamable_http_client

    from pufferfish import server

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    store = db.Store(tmp_path / "pf.db")
    verifier = oidc.ChainVerifier(auth.ApiKeyVerifier(store),
                                  oidc.JwtVerifier(store, issuer=ISS, audience=url + "/mcp", jwks_url=jwks_url))
    app = server.build_app(store, public_url=url, verifier=verifier)
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    th = threading.Thread(target=srv.run, daemon=True)
    th.start()
    while not srv.started:
        time.sleep(0.02)
    try:
        tok = token(keys[0], aud=url + "/mcp")
        async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {tok}"}) as http:
            async with Client(streamable_http_client(url + "/mcp", http_client=http)) as c:
                me = (await c.call_tool("whoami", {})).structured_content
        async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {token(keys[1])}"}) as http:
            r = await http.post(url + "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
    finally:
        srv.should_exit = True
        th.join(5)
        store.close()

    assert me == {"agent": "ci-bot", "scopes": ["read", "write"], "modules": list(modules.ALL)}
    assert r.status_code == 401


def test_serve_builds_an_oidc_verifier_from_flags(tmp_path):
    from pufferfish import cli

    args = cli.parser().parse_args([
        "--db", str(tmp_path / "pf.db"), "serve", "--oidc-issuer", ISS, "--oidc-jwks-url", "http://x/jwks",
        "--oidc-agent-claim", "client_id",
    ])
    store = db.Store(args.db)
    v = cli.make_verifier(args, store, public_url="https://hub.example")
    store.close()

    assert isinstance(v, oidc.ChainVerifier)
    assert v.jwt.audience == "https://hub.example/mcp" and v.jwt.agent_claim == "client_id"


def test_protected_resource_metadata_names_the_oidc_issuer(tmp_path):
    from starlette.testclient import TestClient

    from pufferfish import server

    store = db.Store(tmp_path / "pf.db")
    try:
        for issuer, expected in ((None, "https://hub.example/"), (ISS, ISS)):
            app = server.build_app(store, public_url="https://hub.example", issuer_url=issuer)
            with TestClient(app, base_url="https://hub.example") as c:
                meta = c.get("/.well-known/oauth-protected-resource/mcp").json()
            assert meta["resource"] == "https://hub.example/mcp"
            assert [u.rstrip("/") for u in meta["authorization_servers"]] == [expected.rstrip("/")]
    finally:
        store.close()
