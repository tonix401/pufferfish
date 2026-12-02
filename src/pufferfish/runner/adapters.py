"""Run one session with a runtime and translate what it prints into session events."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any, Awaitable, Callable

from . import translate

KILL_GRACE = 5
Adapter = Callable[[dict[str, Any], dict[str, Any], dict[str, Any], Any], Awaitable[tuple[str, dict[str, Any]]]]


def _cwd(prof: dict[str, Any], sess: dict[str, Any]) -> str | None:
    cwd = sess.get("cwd") if prof.get("allow_cwd") and sess.get("cwd") else prof.get("cwd")
    return str(Path(cwd).expanduser()) if cwd else None


def _prompt(sess: dict[str, Any], first: bool) -> str:
    msgs = sess.get("messages") or []
    if first and not sess.get("external_id"):
        return "\n\n".join([sess["prompt"], *msgs])
    return "\n\n".join(msgs) or "continue"


async def _drain_stderr(stream: asyncio.StreamReader, tail: list[str]) -> None:
    while line := await stream.readline():
        tail.append(line.decode(errors="replace"))
        del tail[:-40]


async def _stop(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is not None:
        return
    proc.terminate()
    try:
        await asyncio.wait_for(proc.wait(), KILL_GRACE)
    except TimeoutError:
        proc.kill()
        await proc.wait()


async def _run_process(cmd: list[str], stdin_text: str, cwd: str | None, env: dict[str, str],
                       feed: Callable[[dict[str, Any]], None], link: Any) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        cwd=cwd, env=env, limit=8 * 1024 * 1024)
    assert proc.stdin and proc.stdout and proc.stderr
    proc.stdin.write(stdin_text.encode())
    await proc.stdin.drain()
    proc.stdin.close()
    err: list[str] = []
    err_task = asyncio.create_task(_drain_stderr(proc.stderr, err))

    async def watch_cancel() -> None:
        await link.cancelled.wait()
        await _stop(proc)

    cancel_task = asyncio.create_task(watch_cancel())
    try:
        while line := await proc.stdout.readline():
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if isinstance(d, dict):
                feed(d)
        rc = await proc.wait()
    finally:
        cancel_task.cancel()
        await _stop(proc)
        await err_task
        with contextlib.suppress(asyncio.CancelledError):
            await cancel_task
    return rc, "".join(err)[-1500:]


def claude_command(prof: dict[str, Any], sess: dict[str, Any], external_id: str | None) -> list[str]:
    c = prof["claude"]
    cmd = [c.get("bin", "claude"), "-p", "--output-format", "stream-json", "--verbose"]
    if external_id:
        cmd += ["--resume", external_id]
    if c.get("model"):
        cmd += ["--model", c["model"]]
    if c.get("permission_mode"):
        cmd += ["--permission-mode", c["permission_mode"]]
    if c.get("allowed_tools"):
        cmd += ["--allowedTools", *c["allowed_tools"]]
    if c.get("disallowed_tools"):
        cmd += ["--disallowedTools", *c["disallowed_tools"]]
    if c.get("max_budget_usd"):
        cmd += ["--max-budget-usd", str(c["max_budget_usd"])]
    if c.get("approvals", True):
        server = {"command": sys.executable, "args": ["-m", "pufferfish.runner.approve"],
                  "env": {"PF_SESSION": str(sess["id"])}}
        cmd += ["--mcp-config", json.dumps({"mcpServers": {"pfapprove": server}}),
                "--permission-prompt-tool", "mcp__pfapprove__approve"]
    return cmd


async def run_claude(cfg: dict[str, Any], prof: dict[str, Any], sess: dict[str, Any],
                     link: Any) -> tuple[str, dict[str, Any]]:
    external = sess.get("external_id")
    env = {**os.environ, "PF_URL": cfg["url"], "PF_KEY": os.environ["PUFFERFISH_KEY"]}
    if cfg.get("cafile"):
        env["PF_CAFILE"] = cfg["cafile"]
    first = True
    status, result = "done", {}
    while True:
        stream = translate.ClaudeStream()

        def feed(d: dict[str, Any]) -> None:
            link.emit(stream.feed(d), stream.external_id)

        rc, err = await _run_process(claude_command(prof, sess, external), _prompt(sess, first), _cwd(prof, sess), env,
                                     feed, link)
        first = False
        external = stream.external_id or external
        status, result = stream.outcome()
        if stream.result is None and err:
            result["error"] = err
        if link.cancelled.is_set():
            return "cancelled", result
        if status != "done":
            return status, result
        msgs = link.take_messages()
        if not msgs:
            return status, result
        sess = {**sess, "messages": msgs, "external_id": external}  # follow-ups: another turn in the same session


def hermes_command(prof: dict[str, Any], external_id: str | None) -> list[str]:
    h = prof["hermes"]
    cmd = [h.get("bin", "hermes"), "chat", "--query-file", "-", "--format", "stream-json"]
    if external_id:
        cmd += ["--resume", external_id]
    if h.get("model"):
        cmd += ["-m", h["model"]]
    if h.get("toolsets"):
        cmd += ["-t", ",".join(h["toolsets"])]
    if h.get("max_turns"):
        cmd += ["--max-turns", str(h["max_turns"])]
    if h.get("run_budget_seconds"):
        cmd += ["--run-budget", str(h["run_budget_seconds"])]
    return cmd  # never --yolo: dangerous commands stay denied in a headless run


def _children(db: Path, parent: str, seen: dict[str, int]) -> list[dict[str, Any]]:
    """Events for Hermes subagent sessions of `parent`, read from its state.db (read only). `seen` = rows done."""
    out: list[dict[str, Any]] = []
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2)
    except sqlite3.Error:
        return out
    conn.row_factory = sqlite3.Row
    try:
        for ch in conn.execute("SELECT id, title FROM sessions WHERE parent_session_id = ? ORDER BY started_at", (parent,)):
            label = ch["title"] or "subagent"
            if ch["id"] not in seen:
                seen[ch["id"]] = 0
                out.append({"kind": "subagent_start", "agent": label, "ref": "sub:" + ch["id"],
                            "payload": {"session": ch["id"]}})
            rows = [dict(r) for r in conn.execute(
                "SELECT role, content, tool_calls, tool_call_id FROM messages WHERE session_id = ? AND id > ?"
                " ORDER BY id", (ch["id"], seen[ch["id"]]))]
            last = conn.execute("SELECT max(id) FROM messages WHERE session_id = ?", (ch["id"],)).fetchone()[0]
            if rows:
                out += translate.hermes_child_events([r for r in rows if r["role"] != "system"], ch["id"], label)
                seen[ch["id"]] = last or seen[ch["id"]]
    except sqlite3.Error:
        pass
    finally:
        conn.close()
    return out


async def run_hermes(cfg: dict[str, Any], prof: dict[str, Any], sess: dict[str, Any],
                     link: Any) -> tuple[str, dict[str, Any]]:
    external = sess.get("external_id")
    db = Path(prof["hermes"].get("state_db", "~/.hermes/state.db")).expanduser()
    first = True
    while True:
        stream = translate.HermesStream()
        seen: dict[str, int] = {}

        def feed(d: dict[str, Any]) -> None:
            link.emit(stream.feed(d), stream.external_id)

        async def children() -> None:
            while True:
                await asyncio.sleep(2)
                if stream.external_id:
                    ev = await asyncio.to_thread(_children, db, stream.external_id, seen)
                    if ev:
                        link.emit(ev)

        poll = asyncio.create_task(children())
        try:
            rc, err = await _run_process(hermes_command(prof, external), _prompt(sess, first), _cwd(prof, sess),
                                         dict(os.environ), feed, link)
        finally:
            poll.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await poll
        if stream.external_id:
            link.emit(await asyncio.to_thread(_children, db, stream.external_id, seen))
        link.emit(stream.finish())
        first = False
        external = stream.external_id or external
        status, result = stream.outcome()
        if stream.result is None and err:
            result["error"] = err
        if link.cancelled.is_set():
            return "cancelled", result
        if status != "done":
            return status, result
        msgs = link.take_messages()
        if not msgs:
            return status, result
        sess = {**sess, "messages": msgs, "external_id": external}


ADAPTERS: dict[str, Adapter] = {"claude": run_claude, "hermes": run_hermes}
