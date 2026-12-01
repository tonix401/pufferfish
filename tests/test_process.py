"""The real CLI process: shutdown must not hang on lingering TLS client connections.

Found in smoke testing: with TLS, an MCP client that leaves its keep-alive connection open
made uvicorn wait forever in "Waiting for connections to close".
"""

import asyncio
import os
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import time
from pathlib import Path

import httpx2
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

BIN = Path(sys.executable).with_name("pufferfish")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def tls_pair(tmp_path):
    if not shutil.which("openssl"):
        pytest.skip("openssl not available")
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
         "-nodes", "-days", "1", "-subj", "/CN=localhost",
         "-addext", "subjectAltName=IP:127.0.0.1", "-keyout", key, "-out", cert],
        check=True, capture_output=True,
    )
    return cert, key


async def test_sigterm_exits_despite_lingering_tls_client(tmp_path, tls_pair):
    cert, tls_key = tls_pair
    db = str(tmp_path / "pf.db")
    key = subprocess.run([BIN, "--db", db, "agent", "add", "a"], check=True,
                         capture_output=True, text=True).stdout.strip()
    port = _free_port()
    srv = subprocess.Popen(
        [BIN, "--db", db, "serve", "--port", str(port), "--tls-cert", cert, "--tls-key", tls_key,
         "--shutdown-timeout", "1"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    http = httpx2.AsyncClient(headers={"Authorization": f"Bearer {key}"}, verify=ssl.create_default_context(cafile=str(cert)))
    try:
        deadline = time.monotonic() + 10
        while True:
            try:
                socket.create_connection(("127.0.0.1", port), timeout=1).close()
                break
            except OSError:
                assert time.monotonic() < deadline, "server did not start"
                await asyncio.sleep(0.05)

        async with Client(streamable_http_client(f"https://127.0.0.1:{port}/mcp", http_client=http)) as c:
            await c.call_tool("whoami", {})
        # http client deliberately left open: its keep-alive connection lingers.

        t0 = time.monotonic()
        os.kill(srv.pid, signal.SIGTERM)
        try:
            await asyncio.to_thread(srv.wait, 10)
        except subprocess.TimeoutExpired:
            pytest.fail("server still running 10s after SIGTERM")
        assert time.monotonic() - t0 < 5
    finally:
        await http.aclose()
        if srv.poll() is None:
            srv.kill()
            srv.wait()
