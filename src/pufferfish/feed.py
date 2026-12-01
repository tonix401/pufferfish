"""Per-agent activity feed derived from the audit log, for events_wait."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from . import items, messages
from .auth import Agent

NOTIFY = ("message.post", "space.create", "item.create", "item.update", "item.claim", "item.release", "process.start",
          "job.start", "job.finish")  # heartbeats are deliberately not announced
SCAN = 1000  # audit rows scanned per call


def since(conn: sqlite3.Connection, agent: Agent, cursor: int, *, limit: int = 100) -> dict[str, Any]:
    """Events after `cursor` that `agent` may see, excluding its own.

    The returned cursor moves past invisible events too, so callers never rescan them.
    """
    limit = max(1, min(limit, 500))
    rows = conn.execute(
        """
        SELECT e.seq, e.ts, e.agent, e.action, e.payload, s.id AS sid, s.type AS stype, s.name AS sname,
               (s.visibility = 'public'
                OR EXISTS (SELECT 1 FROM members m WHERE m.space_id = s.id AND m.agent = :me)) AS visible
        FROM events e LEFT JOIN spaces s ON e.target = 'space:' || s.id
        WHERE e.seq > :cursor
        ORDER BY e.seq LIMIT :scan
        """,
        {"me": agent.name, "cursor": cursor, "scan": SCAN},
    ).fetchall()
    out: list[dict[str, Any]] = []
    new_cursor = cursor
    for r in rows:
        if len(out) == limit:
            break
        new_cursor = r["seq"]
        if r["agent"] == agent.name or r["action"] not in NOTIFY or not r["visible"]:
            continue
        if r["action"] == "space.create" and r["stype"] != "board":
            continue  # a new DM is announced by its first message
        ev: dict[str, Any] = {
            "seq": r["seq"], "ts": r["ts"], "agent": r["agent"], "action": r["action"],
            "channel": messages.channel_label(r["stype"], r["sname"], agent.name),
        }
        if r["action"] == "message.post":
            item = conn.execute(
                "SELECT * FROM items WHERE id = ?", (json.loads(r["payload"])["item"],)
            ).fetchone()
            ev["message"] = messages.as_message(item, ev["channel"])
        elif r["action"].startswith(("item.", "process.", "job.")):
            payload = json.loads(r["payload"])
            row = conn.execute(f"{items._SELECT} WHERE i.id = ?", (payload["item"],)).fetchone()
            ev["item"] = items.as_item(row)  # current state; payload["version"] is the version this event made
            ev["version"] = payload["version"]
            ev["changes"] = payload.get("changes", [])
        out.append(ev)
    return {"cursor": new_cursor, "events": out}
