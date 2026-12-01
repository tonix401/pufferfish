"""`pufferfish job run`: run a command and report it as a job over MCP.

The command always runs, even if the server is unreachable; reporting is best effort.
The API key comes from $PUFFERFISH_KEY only, so it never shows up in process listings.
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import shlex
import socket
import ssl
import sys
import time
from typing import Any

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

TAIL_CHARS = 4000


def _warn(msg: str) -> None:
    print(f"pufferfish: {msg}", file=sys.stderr, flush=True)


class _Reporter:
    """Thin wrapper over an MCP session that never raises: failures become warnings."""

    def __init__(self, client: Client | None):
        self.client = client
        self.job_id: int | None = None

    async def call(self, tool: str, args: dict[str, Any]) -> dict[str, Any] | None:
        if self.client is None:
            return None
        try:
            r = await self.client.call_tool(tool, args)
        except Exception as e:  # network trouble: keep the command running
            _warn(f"{tool} failed: {e}")
            return None
        if r.is_error:
            _warn(f"{tool} failed: {' '.join(getattr(c, 'text', '') for c in r.content)}")
            return None
        return r.structured_content


async def _pump(stream: asyncio.StreamReader, tail: collections.deque[str]) -> None:
    while line := await stream.readline():
        text = line.decode(errors="replace")
        sys.stdout.write(text)
        sys.stdout.flush()
        tail.append(text)


async def _heartbeats(rep: _Reporter, ttl: int) -> None:
    while True:
        await asyncio.sleep(max(1.0, ttl / 3))
        if rep.job_id is not None:
            await rep.call("job_heartbeat", {"id": rep.job_id, "ttl_seconds": ttl})


async def _run(rep: _Reporter, space: str, name: str, cmd: list[str], ttl: int) -> int:
    started = await rep.call("job_start", {
        "space": space, "name": name, "command": shlex.join(cmd)[:4000], "host": socket.gethostname(),
        "ttl_seconds": ttl,
    })
    if started is None:
        _warn("job not recorded; running the command anyway")
    else:
        rep.job_id = started["id"]

    t0 = time.monotonic()
    tail: collections.deque[str] = collections.deque(maxlen=200)
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
        )
    except OSError as e:
        _warn(f"cannot start {cmd[0]!r}: {e}")
        if rep.job_id is not None:
            await rep.call("job_finish", {"id": rep.job_id, "status": "failed", "message": str(e)})
        return 127
    beat = asyncio.create_task(_heartbeats(rep, ttl))
    try:
        assert proc.stdout is not None
        await _pump(proc.stdout, tail)
        rc = await proc.wait()
    finally:
        beat.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await beat

    if rep.job_id is not None:
        result = {"exit_code": rc, "duration_s": round(time.monotonic() - t0, 3),
                  "output_tail": "".join(tail)[-TAIL_CHARS:]}
        await rep.call("job_finish", {"id": rep.job_id, "status": "done" if rc == 0 else "failed",
                                      "result": result})
    return rc


async def run(url: str, key: str, space: str, name: str, cmd: list[str], *, ttl: int, cafile: str | None) -> int:
    verify: Any = ssl.create_default_context(cafile=cafile) if cafile else True
    async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {key}"}, verify=verify) as http:
        try:
            async with Client(streamable_http_client(url, http_client=http)) as client:
                return await _run(_Reporter(client), space, name, cmd, ttl)
        except Exception as e:
            # Connecting failed before the command started: still run it, unreported.
            if isinstance(e, KeyboardInterrupt):
                raise
            _warn(f"cannot reach {url}: {e}")
            return await _run(_Reporter(None), space, name, cmd, ttl)
