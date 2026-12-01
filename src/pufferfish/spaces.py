"""Spaces: shared ones ("#name": boards, todo lists) and DMs ("@agent", see messages)."""

from __future__ import annotations

import sqlite3
from typing import Any

from . import audit, db, errors
from .auth import NAME_RE, Agent

SHARED_TYPES = ("board", "todo_list")

# Rows visible to :me. Expects the spaces table aliased as s.
VISIBLE = "(s.visibility = 'public' OR EXISTS (SELECT 1 FROM members m WHERE m.space_id = s.id AND m.agent = :me))"


def check_name(name: str) -> None:
    if not NAME_RE.match(name):
        raise errors.Invalid(f"invalid name {name!r}: use 1-64 of a-z 0-9 _ -, starting with a letter or digit")


def channel_label(stype: str, sname: str, viewer: str) -> str:
    """Channel name as seen by viewer: "#shared" or "@other-party"."""
    if stype == "dm":
        a, b = sname.split(",")
        return "@" + (b if a == viewer else a)
    return "#" + sname


def create(
    conn: sqlite3.Connection, agent: Agent, name: str, *, type: str = "board", description: str = ""
) -> dict[str, Any]:
    if type not in SHARED_TYPES:
        raise errors.Invalid(f"unknown space type {type!r}; valid: {', '.join(SHARED_TYPES)}")
    check_name(name)
    with db.tx(conn):
        existing = conn.execute("SELECT type FROM spaces WHERE type != 'dm' AND name = ?", (name,)).fetchone()
        if existing:
            raise errors.Conflict(f"#{name} exists (a {existing['type']})")
        cur = conn.execute(
            "INSERT INTO spaces (type, name, description, visibility, created_by, created_at)"
            " VALUES (?, ?, ?, 'public', ?, ?)",
            (type, name, description, agent.name, audit.now()),
        )
        sid = cur.lastrowid
        audit.record(conn, agent=agent.name, action="space.create", target=f"space:{sid}",
                     payload={"type": type, "name": name})
    return {"id": sid, "channel": f"#{name}", "type": type, "description": description}


def find_shared(conn: sqlite3.Connection, channel: str, *, type: str | None = None) -> sqlite3.Row:
    """Resolve "#name" to its space row. With type, also require that type."""
    if not channel.startswith("#"):
        raise errors.Invalid(f"expected a '#name' space, got {channel!r}")
    row = conn.execute(
        "SELECT * FROM spaces WHERE type != 'dm' AND name = ? AND archived = 0", (channel[1:],)
    ).fetchone()
    if row is None:
        raise errors.NotFound(f"no space {channel}")
    if type is not None and row["type"] != type:
        raise errors.Invalid(f"{channel} is a {row['type']}, not a {type}")
    return row


def channels(conn: sqlite3.Connection, agent: Agent) -> list[dict[str, Any]]:
    """Shared spaces plus the agent's own DMs; shared first, then by name."""
    rows = conn.execute(
        f"SELECT s.* FROM spaces s WHERE s.archived = 0 AND {VISIBLE}", {"me": agent.name}
    ).fetchall()
    out = [
        {"channel": channel_label(r["type"], r["name"], agent.name), "type": r["type"],
         "description": r["description"]}
        for r in rows
    ]
    return sorted(out, key=lambda c: (c["type"] == "dm", c["channel"]))
