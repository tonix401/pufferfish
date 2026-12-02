"""catch_up: everything an agent needs at the start of a session, in one call."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from . import messages, modules, processes, search
from .auth import Agent

LIMIT = 10


def run(conn: sqlite3.Connection, agent: Agent, enabled: tuple[str, ...], *, notes_space: str = "knowledge") -> dict[str, Any]:
    head = conn.execute("SELECT coalesce(max(seq), 0) FROM events").fetchone()[0]
    out: dict[str, Any] = {"agent": agent.name, "scopes": agent.scopes, "modules": list(enabled), "cursor": head}
    todo: list[str] = []

    if "work" in enabled:
        unread = messages.inbox(conn, agent, unread_only=True, limit=LIMIT + 1)
        out["inbox"] = {"unread": min(len(unread), LIMIT), "more": len(unread) > LIMIT, "messages": unread[:LIMIT]}
        if unread:
            todo.append("read your unread messages (inbox), then ack them")
    if "work" in enabled or "automation" in enabled:
        rows = conn.execute(
            "SELECT i.id, i.status, i.body, i.version, s.name AS space, i.lease_until FROM items i JOIN spaces s ON s.id = i.space_id"
            " WHERE i.assignee = ? AND i.status IN ('open', 'in_progress') AND s.archived = 0 ORDER BY i.id LIMIT ?",
            (agent.name, LIMIT)).fetchall()
        out["assigned"] = [{"id": r["id"], "space": "#" + r["space"], "status": r["status"], "version": r["version"],
                            "title": search.title_of(json.loads(r["body"]), f"item {r['id']}")} for r in rows]
        if rows:
            todo.append("work on the items assigned to you")
    if "automation" in enabled:
        pend = processes.pending(conn, agent)
        out["waiting_for_a_human"] = [{"run": p["run"], "step": p["step"], "title": p["title"]} for p in pend[:LIMIT]]
        out["note"] = "approval steps wait for the user; do not decide them yourself" if pend else None
        if pend:
            todo.append("an approval is waiting for the user; mention it if it is relevant")
    if "knowledge" in enabled:
        rows = conn.execute(
            "SELECT e.seq, e.ts, e.agent, e.action, e.payload FROM events e JOIN spaces s ON e.target = 'space:' || s.id"
            " WHERE e.action IN ('note.create', 'note.write', 'note.edit', 'note.move', 'note.delete') AND e.agent != ?"
            " AND s.name = ? ORDER BY e.seq DESC LIMIT ?", (agent.name, notes_space, LIMIT)).fetchall()
        changes = []
        for r in rows:
            p = json.loads(r["payload"])
            it = conn.execute("SELECT body FROM items WHERE id = ?", (p.get("item"),)).fetchone()
            body = json.loads(it["body"]) if it else {}
            changes.append({"ts": r["ts"], "by": r["agent"], "action": r["action"], "item": p.get("item"),
                            "path": body.get("path"), "version": p.get("version")})
        out["knowledge"] = {"space": "#" + notes_space, "recent_changes_by_others": changes}
    out["next"] = todo or ["nothing is waiting; continue with the user's request"]
    out["how"] = ("search_items to find things, note_view/note_edit for notes, events_wait(cursor) to follow activity"
                  if "knowledge" in enabled else "events_wait(cursor) follows activity")
    return {k: v for k, v in out.items() if v is not None}
