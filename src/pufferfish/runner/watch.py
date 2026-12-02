"""Mirror sessions that were not started by the dashboard: the hook spool (Claude) and Hermes' state.db."""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Any

from . import translate

MAX_SHIP = 100
STALE_SPOOL_SECONDS = 7 * 86400


def pending(root: Path) -> list[tuple[str, str, list[Path]]]:
    """(runtime, session id, files oldest first) for every spool folder with something in it."""
    out = []
    if not root.is_dir():
        return out
    for rt in sorted(p for p in root.iterdir() if p.is_dir()):
        for folder in sorted(p for p in rt.iterdir() if p.is_dir()):
            files = sorted(f for f in folder.iterdir() if f.suffix == ".json")
            if files:
                out.append((rt.name, folder.name, files[:MAX_SHIP]))
            elif time.time() - folder.stat().st_mtime > STALE_SPOOL_SECONDS:
                folder.rmdir()
    return out


def batches(events: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Split so that no event shares a batch with its parent (the parent's seq is only known after its batch)."""
    out: list[list[dict[str, Any]]] = []
    cur: list[dict[str, Any]] = []
    refs: set[str] = set()
    for e in events:
        if cur and (e.get("parent_ref") in refs or len(cur) >= MAX_SHIP):
            out.append(cur)
            cur, refs = [], set()
        cur.append(e)
        if e.get("ref"):
            refs.add(e["ref"])
    if cur:
        out.append(cur)
    return out


def wire(batch: list[dict[str, Any]], refs: dict[str, int]) -> list[dict[str, Any]]:
    out = []
    for e in batch:
        w: dict[str, Any] = {"kind": e["kind"], "payload": e.get("payload") or {}}
        if e.get("agent"):
            w["agent"] = e["agent"]
        if e.get("parent_ref") in refs:
            w["parent_seq"] = refs[e["parent_ref"]]
        out.append(w)
    return out


async def report(hub: Any, args: dict[str, Any], events: list[dict[str, Any]], refs: dict[str, int],
                 status: str | None) -> int:
    """session_report for `events` (in parent-safe batches); `status` goes with the last batch."""
    parts = batches(events) or [[]]
    for i, batch in enumerate(parts):
        call = {**args, "events": wire(batch, refs)}
        if status and i == len(parts) - 1:
            call["status"] = status
        r = await hub.call("session_report", call)
        for e, seq in zip(batch, r.get("seqs", [])):
            if e.get("ref"):
                refs[e["ref"]] = seq
    return len(events)


class Shipper:
    """Sends spooled hook events. Keeps ref -> seq per session so nesting survives across files and batches."""

    def __init__(self, hub: Any, device: str, root: Path):
        self.hub, self.device, self.root = hub, device, root
        self.refs: dict[tuple[str, str], dict[str, int]] = {}

    async def ship(self) -> int:
        n = 0
        for runtime, sid, files in pending(self.root):
            refs = self.refs.setdefault((runtime, sid), {})
            for f in files:
                try:
                    it = json.loads(f.read_text())
                except (OSError, ValueError):
                    f.unlink(missing_ok=True)
                    continue
                args: dict[str, Any] = {"device": self.device, "runtime": runtime, "external_id": sid}
                if it.get("cwd"):
                    args["cwd"] = it["cwd"]
                if it.get("prompt"):
                    args["prompt"] = it["prompt"]
                n += await report(self.hub, args, it.get("events") or [], refs, it.get("status"))
                f.unlink(missing_ok=True)
        return n


class HermesWatcher:
    """Reports Hermes sessions that run outside the runner (terminal chats, cron) from state.db, read only."""

    def __init__(self, hub: Any, device: str, db: Path, sources: list[str], skip: "set[str]"):
        self.hub, self.device, self.db, self.sources, self.skip = hub, device, db, sources, skip
        self.cursor: dict[str, int] = {}   # session id -> last message id shipped
        self.refs: dict[str, dict[str, int]] = {}
        self.started = time.time()
        self.done: set[str] = set()

    def _read(self) -> list[tuple[dict[str, Any], list[dict[str, Any]]]]:
        try:
            conn = sqlite3.connect(f"file:{self.db}?mode=ro", uri=True, timeout=2)
        except sqlite3.Error:
            return []
        conn.row_factory = sqlite3.Row
        out = []
        try:
            q = ",".join("?" * len(self.sources))
            for s in conn.execute(
                    f"SELECT id, source, title, cwd, ended_at, last_activity_at, started_at FROM sessions"
                    f" WHERE source IN ({q}) AND parent_session_id IS NULL AND coalesce(last_activity_at, started_at) > ?"
                    " ORDER BY started_at", (*self.sources, self.started - 3600)):
                if s["id"] in self.skip:
                    continue
                rows = [dict(r) for r in conn.execute(
                    "SELECT id, role, content, tool_calls, tool_call_id, tool_name FROM messages WHERE session_id = ?"
                    " AND id > ? AND role != 'system' ORDER BY id", (s["id"], self.cursor.get(s["id"], 0)))]
                out.append((dict(s), rows))
        except sqlite3.Error:
            pass
        finally:
            conn.close()
        return out

    async def ship(self) -> int:
        import asyncio

        n = 0
        for s, rows in await asyncio.to_thread(self._read):
            ended = s["ended_at"] is not None
            if s["id"] in self.done or (not rows and not (ended and s["id"] in self.cursor)):
                continue
            refs = self.refs.setdefault(s["id"], {})
            events: list[dict[str, Any]] = []
            for m in rows:
                if m["role"] == "user" and m["content"]:
                    events.append({"kind": "user_message", "payload": {"text": m["content"]}})
                elif m["role"] == "assistant":
                    if m["content"]:
                        events.append({"kind": "assistant_message", "payload": {"text": m["content"]}})
                    for c in json.loads(m["tool_calls"] or "[]"):
                        fn = c.get("function") or {}
                        events.append({"kind": "tool_call", "ref": c.get("id"),
                                       "payload": {"name": fn.get("name"), "input": fn.get("arguments")}})
                elif m["role"] == "tool":
                    events.append({"kind": "tool_result", "parent_ref": m["tool_call_id"],
                                   "payload": {"text": m["content"] or "", "is_error": False}})
            args: dict[str, Any] = {"device": self.device, "runtime": "hermes", "external_id": s["id"],
                                    "cwd": s["cwd"], "prompt": s["title"] or None}
            n += await report(self.hub, args, events, refs, "done" if ended else None)
            if ended:
                self.done.add(s["id"])
            if rows:
                self.cursor[s["id"]] = rows[-1]["id"]
            else:
                self.cursor.setdefault(s["id"], 0)
        return n
