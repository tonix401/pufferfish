"""Shared fixtures: a real pufferfish server over HTTP."""

import socket
import threading
import time
from contextlib import asynccontextmanager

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
        "bob": auth.create_agent(conn, "bob", scopes=["read", "write"]),
        "viewer": auth.create_agent(conn, "viewer", scopes=["read"]),
        "root": auth.create_agent(conn, "root", scopes=["read", "write", "admin"]),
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
async def client_for(url: str, key: str):
    async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {key}"}) as http:
        async with Client(streamable_http_client(url, http_client=http)) as c:
            yield c


@pytest.fixture
def connect(hub):
    """connect(agent_name) -> async context manager yielding an MCP Client."""
    return lambda name: client_for(hub["url"], hub["keys"][name])
