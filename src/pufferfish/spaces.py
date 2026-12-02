"""Spaces: shared ones ("#name": boards, todo lists) and DMs ("@agent", see messages)."""

from __future__ import annotations

import sqlite3
from typing import Any

from . import audit, db, errors, schemas
from .auth import NAME_RE, Agent

SHARED_TYPES = ("board", "list", "process")
ALIASES = {"todo_list": ("list", "todo"), "document_list": ("list", "document"), "note_list": ("list", "note")}  # type -> (type, item_type)

# Rows visible to :me. Expects the spaces table aliased as s.
# Dashboard users act as "ui:<user>" (a name no agent can have) and see every space.
VISIBLE = "(:me GLOB 'ui:*' OR s.visibility = 'public' OR EXISTS (SELECT 1 FROM members m WHERE m.space_id = s.id AND m.agent = :me))"


def is_ui(agent: Agent) -> bool:
    """The dashboard's administrator. Agent names match NAME_RE, which has no ':'."""
    return agent.name.startswith("ui:")


def check_name(name: str) -> None:
    if not NAME_RE.match(name):
        raise errors.Invalid(f"invalid name {name!r}: use 1-64 of a-z 0-9 _ -, starting with a letter or digit")


def channel_label(stype: str, sname: str, viewer: str) -> str:
    """Channel name as seen by viewer: "#shared" or "@other-party"."""
    if stype == "dm":
        a, b = sname.split(",")
        return "@" + (b if a == viewer else a)
    return "#" + sname


ROLES = ("owner", "writer", "reader")
VISIBILITY = {"public": "public", "private": "members"}  # API value -> stored value


def _require_active(conn: sqlite3.Connection, name: str) -> None:
    if not conn.execute("SELECT 1 FROM agents WHERE name = ? AND revoked_at IS NULL", (name,)).fetchone():
        raise errors.NotFound(f"no active agent {name!r}")


def _check_roles(conn: sqlite3.Connection, members: dict[str, str]) -> None:
    for name, role in members.items():
        if role not in ROLES:
            raise errors.Invalid(f"unknown role {role!r} for {name}; valid: {', '.join(ROLES)}")
        _require_active(conn, name)


def create(
    conn: sqlite3.Connection, agent: Agent, name: str, *, type: str = "board", description: str = "",
    item_type: str | None = None, visibility: str = "public", members: dict[str, str] | None = None,
    definition: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Create a shared space; the creator becomes its owner.

    Lists hold items of one item_type ("todo" or an agent-defined type). Private spaces are
    visible only to their members.
    """
    if type in ALIASES:
        type, item_type = ALIASES[type]
    if type not in SHARED_TYPES:
        raise errors.Invalid(f"unknown space type {type!r}; valid: {', '.join(SHARED_TYPES + tuple(ALIASES))}")
    if type == "list" and not item_type:
        raise errors.Invalid("a list needs an item_type (e.g. \"todo\", or one made with type_define)")
    if type != "list" and item_type:
        raise errors.Invalid("item_type only applies to lists")
    if (type == "process") != (definition is not None):
        raise errors.Invalid("a process space needs a definition, and only process spaces take one")
    if item_type in schemas.INTERNAL:
        raise errors.Invalid(f"{item_type!r} is internal; use a process space")
    if visibility not in VISIBILITY:
        raise errors.Invalid(f"unknown visibility {visibility!r}; valid: {', '.join(VISIBILITY)}")
    check_name(name)
    # the creator owns it; the dashboard user ("ui:...") is no agent and sees every space anyway
    members = {**(members or {})} if is_ui(agent) else {**(members or {}), agent.name: "owner"}
    with db.tx(conn):
        if item_type and not schemas.exists(conn, item_type):
            raise errors.NotFound(f"no item type {item_type!r}")
        _check_roles(conn, members)
        config = None
        if definition is not None:
            from . import processes  # processes builds on spaces

            config = audit.canonical(processes.check_definition(conn, definition))
        existing = conn.execute("SELECT type FROM spaces WHERE type != 'dm' AND name = ?", (name,)).fetchone()
        if existing:
            raise errors.Conflict(f"#{name} exists")
        cur = conn.execute(
            "INSERT INTO spaces (type, name, description, visibility, item_type, config, created_by, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (type, name, description, VISIBILITY[visibility], item_type, config, agent.name, audit.now()),
        )
        sid = cur.lastrowid
        conn.executemany("INSERT INTO members (space_id, agent, role) VALUES (?, ?, ?)",
                         [(sid, n, r) for n, r in sorted(members.items())])
        audit.record(conn, agent=agent.name, action="space.create", target=f"space:{sid}",
                     payload={"type": type, "name": name, "item_type": item_type,
                              "visibility": visibility, "members": members})
    return {"id": sid, "channel": f"#{name}", "type": type, "item_type": item_type,
            "visibility": visibility, "description": description}


def role(conn: sqlite3.Connection, agent: Agent, space_id: int) -> str | None:
    """owner | writer | reader for this agent in this space, or None if it may not see it.

    Public spaces grant "writer" to everyone; the key's scopes still apply on top.
    """
    if is_ui(agent):
        return "owner"
    s = conn.execute("SELECT visibility FROM spaces WHERE id = ?", (space_id,)).fetchone()
    m = conn.execute("SELECT role FROM members WHERE space_id = ? AND agent = ?", (space_id, agent.name)).fetchone()
    if m:
        return m["role"]
    return "writer" if s and s["visibility"] == "public" else None


def require_write(conn: sqlite3.Connection, agent: Agent, space_id: int, label: str) -> None:
    if role(conn, agent, space_id) not in ("owner", "writer"):
        raise errors.Forbidden(f"you have read-only access to {label}")


def find_shared(
    conn: sqlite3.Connection, agent: Agent, channel: str, *, type: str | None = None, any_visibility: bool = False
) -> sqlite3.Row:
    """Resolve "#name" to its space row, as seen by agent. Invisible spaces look like missing ones."""
    if not channel.startswith("#"):
        raise errors.Invalid(f"expected a '#name' space, got {channel!r}")
    row = conn.execute(
        "SELECT * FROM spaces WHERE type != 'dm' AND name = ? AND archived = 0", (channel[1:],)
    ).fetchone()
    if row is None or (not any_visibility and role(conn, agent, row["id"]) is None):
        raise errors.NotFound(f"no space {channel}")
    if type is not None and row["type"] != type:
        raise errors.Invalid(f"{channel} is a {row['type']}, not a {type}")
    return row


def _manageable(conn: sqlite3.Connection, agent: Agent, channel: str) -> sqlite3.Row:
    is_admin = "admin" in agent.scopes
    row = find_shared(conn, agent, channel, any_visibility=is_admin)
    if not is_admin and role(conn, agent, row["id"]) != "owner":
        raise errors.Forbidden(f"only owners of {channel} or admins may do this")
    return row


def members(conn: sqlite3.Connection, agent: Agent, channel: str) -> list[dict[str, str]]:
    row = find_shared(conn, agent, channel, any_visibility="admin" in agent.scopes)
    return [dict(agent=r["agent"], role=r["role"]) for r in conn.execute(
        "SELECT agent, role FROM members WHERE space_id = ? ORDER BY agent", (row["id"],))]


def set_members(
    conn: sqlite3.Connection, agent: Agent, channel: str, *,
    set: dict[str, str] | None = None, remove: list[str] | None = None,
) -> list[dict[str, str]]:
    """Add/change members (agent -> role) and remove members. Owners and admins only."""
    set, remove = set or {}, remove or []
    if not set and not remove:
        raise errors.Invalid("nothing to change: pass set and/or remove")
    with db.tx(conn):
        row = _manageable(conn, agent, channel)
        _check_roles(conn, set)
        for name, r in set.items():
            conn.execute(
                "INSERT INTO members (space_id, agent, role) VALUES (?, ?, ?)"
                " ON CONFLICT (space_id, agent) DO UPDATE SET role = excluded.role",
                (row["id"], name, r),
            )
        for name in remove:
            conn.execute("DELETE FROM members WHERE space_id = ? AND agent = ?", (row["id"], name))
        if not conn.execute("SELECT 1 FROM members WHERE space_id = ? AND role = 'owner'", (row["id"],)).fetchone():
            raise errors.Invalid(f"{channel} must keep at least one owner")
        audit.record(conn, agent=agent.name, action="space.members", target=f"space:{row['id']}",
                     payload={"set": set, "remove": remove})
    return members(conn, agent, channel)


def archive(conn: sqlite3.Connection, agent: Agent, channel: str) -> dict[str, Any]:
    """Hide a space and stop all writes to it. Owners and admins only. History stays in the DB."""
    with db.tx(conn):
        row = _manageable(conn, agent, channel)
        conn.execute("UPDATE spaces SET archived = 1 WHERE id = ?", (row["id"],))
        audit.record(conn, agent=agent.name, action="space.archive", target=f"space:{row['id']}", payload={})
    return {"channel": channel, "archived": True}


def channels(conn: sqlite3.Connection, agent: Agent) -> list[dict[str, Any]]:
    """Shared spaces plus the agent's own DMs; shared first, then by name."""
    rows = conn.execute(
        f"SELECT s.* FROM spaces s WHERE s.archived = 0 AND {VISIBLE}", {"me": agent.name}
    ).fetchall()
    out = [
        {"channel": channel_label(r["type"], r["name"], agent.name), "type": r["type"],
         "item_type": r["item_type"], "visibility": "public" if r["visibility"] == "public" else "private",
         "description": r["description"]}
        for r in rows
    ]
    return sorted(out, key=lambda c: (c["type"] == "dm", c["channel"]))
