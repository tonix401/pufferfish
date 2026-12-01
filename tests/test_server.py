"""End-to-end over real HTTP: uvicorn + Streamable HTTP + bearer auth."""

import socket
from contextlib import asynccontextmanager
import threading
import time

import httpx2
import pytest
import uvicorn

from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from pufferfish import auth, db, server


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def hub(tmp_path):
    path = tmp_path / "pf.db"
    conn = db.connect(path)
    keys = {
        "alice": auth.create_agent(conn, "alice", scopes=["read", "write"]),
        "bob": auth.create_agent(conn, "bob", scopes=["read"]),
    }
    port = _free_port()
    url = f"http://127.0.0.1:{port}"
    app = server.build_app(db.Store(path), public_url=url)
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    t = threading.Thread(target=srv.run, daemon=True)
    t.start()
    deadline = time.monotonic() + 10
    while not srv.started:
        assert time.monotonic() < deadline, "server did not start"
        time.sleep(0.02)
    yield {"url": url + "/mcp", "keys": keys, "conn": conn}
    srv.should_exit = True
    t.join(5)
    conn.close()


@asynccontextmanager
async def _client(url: str, key: str):
    async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {key}"}) as http:
        async with Client(streamable_http_client(url, http_client=http)) as c:
            yield c


async def test_request_without_token_is_rejected(hub):
    async with httpx2.AsyncClient() as http:
        r = await http.post(hub["url"], json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
    assert r.status_code == 401


async def test_bad_token_is_rejected_and_audited(hub):
    async with httpx2.AsyncClient(headers={"Authorization": "Bearer pf_forged"}) as http:
        r = await http.post(hub["url"], json={"jsonrpc": "2.0", "id": 1, "method": "ping"})

    assert r.status_code == 401
    row = hub["conn"].execute("SELECT agent, action FROM events WHERE action = 'auth.fail'").fetchone()
    assert tuple(row) == ("anonymous", "auth.fail")


async def test_whoami_returns_the_calling_agent(hub):
    async with _client(hub["url"], hub["keys"]["alice"]) as c:
        alice = await c.call_tool("whoami", {})
    async with _client(hub["url"], hub["keys"]["bob"]) as c:
        bob = await c.call_tool("whoami", {})

    assert alice.structured_content == {"agent": "alice", "scopes": ["read", "write"]}
    assert bob.structured_content == {"agent": "bob", "scopes": ["read"]}
