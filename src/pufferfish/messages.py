"""Message board and direct messages.

Channels: "#name" is a board (public space), "@agent" is a DM (members-only space).
Messages are items in a space; they are append-only.
"""

from __future__ import annotations

import json
import re
import sqlite3
from typing import Any

from . import audit, db, errors
from .auth import NAME_RE, Agent

MAX_TEXT = 16_000


def _check_name(name: str) -> None:
    if not NAME_RE.match(name):
        raise errors.Invalid(f"invalid name {name!r}: use 1-64 of a-z 0-9 _ -, starting with a letter or digit")


def create_board(conn: sqlite3.Connection, agent: Agent, name: str, description: str = "") -> dict[str, Any]:
    _check_name(name)
    with db.tx(conn):
        if conn.execute("SELECT 1 FROM spaces WHERE type = 'board' AND name = ?", (name,)).fetchone():
            raise errors.Conflict(f"board #{name} exists")
        cur = conn.execute(
            "INSERT INTO spaces (type, name, description, visibility, created_by, created_at)"
            " VALUES ('board', ?, ?, 'public', ?, ?)",
            (name, description, agent.name, audit.now()),
        )
        sid = cur.lastrowid
        audit.record(conn, agent=agent.name, action="space.create", target=f"space:{sid}",
                     payload={"type": "board", "name": name})
    return {"id": sid, "channel": f"#{name}", "description": description}


def _dm_name(a: str, b: str) -> str:
    return ",".join(sorted((a, b)))


def _resolve(conn: sqlite3.Connection, agent: Agent, channel: str, *, create: bool = False) -> sqlite3.Row | None:
    """Find the space behind a channel name, enforcing visibility.

    For DMs, returns None if the conversation does not exist yet and create is False.
    """
    if channel.startswith("#"):
        row = conn.execute(
            "SELECT * FROM spaces WHERE type = 'board' AND name = ? AND archived = 0", (channel[1:],)
        ).fetchone()
        if row is None:
            raise errors.NotFound(f"no board {channel}")
        return row
    if channel.startswith("@"):
        other = channel[1:]
        if other == agent.name:
            raise errors.Invalid("cannot DM yourself")
        if not conn.execute(
            "SELECT 1 FROM agents WHERE name = ? AND revoked_at IS NULL", (other,)
        ).fetchone():
            raise errors.NotFound(f"no active agent {channel}")
        name = _dm_name(agent.name, other)
        row = conn.execute("SELECT * FROM spaces WHERE type = 'dm' AND name = ?", (name,)).fetchone()
        if row is None and create:
            cur = conn.execute(
                "INSERT INTO spaces (type, name, visibility, created_by, created_at)"
                " VALUES ('dm', ?, 'members', ?, ?)",
                (name, agent.name, audit.now()),
            )
            conn.executemany(
                "INSERT INTO members (space_id, agent) VALUES (?, ?)",
                [(cur.lastrowid, agent.name), (cur.lastrowid, other)],
            )
            audit.record(conn, agent=agent.name, action="space.create", target=f"space:{cur.lastrowid}",
                         payload={"type": "dm", "members": sorted((agent.name, other))})
            row = conn.execute("SELECT * FROM spaces WHERE id = ?", (cur.lastrowid,)).fetchone()
        return row
    raise errors.Invalid(f"channel must start with '#' (board) or '@' (agent): {channel!r}")


MENTION_RE = re.compile(r"(?<![\w@.])@([a-z0-9][a-z0-9_-]{0,63})")

# Items an agent may see: public spaces, or spaces it is a member of. Expects aliases i (items), s (spaces).
VISIBLE = "(s.visibility = 'public' OR EXISTS (SELECT 1 FROM members m WHERE m.space_id = s.id AND m.agent = :me))"


def channel_label(stype: str, sname: str, viewer: str) -> str:
    """Channel name as seen by viewer: "#board" or "@other-party"."""
    if stype == "dm":
        a, b = sname.split(",")
        return "@" + (b if a == viewer else a)
    return "#" + sname


def as_message(row: sqlite3.Row, channel: str) -> dict[str, Any]:
    body = json.loads(row["body"])
    return {
        "id": row["id"],
        "channel": channel,
        "author": row["created_by"],
        "text": body["text"],
        "mentions": body.get("mentions", []),
        "reply_to": row["parent_id"],
        "created_at": row["created_at"],
    }


def _mentions(conn: sqlite3.Connection, author: str, text: str) -> list[str]:
    names = sorted(set(MENTION_RE.findall(text)) - {author})
    if not names:
        return []
    marks = ",".join("?" * len(names))
    rows = conn.execute(
        f"SELECT name FROM agents WHERE revoked_at IS NULL AND name IN ({marks}) ORDER BY name", names
    ).fetchall()
    return [r["name"] for r in rows]


def post(
    conn: sqlite3.Connection, agent: Agent, to: str, text: str,
    *, reply_to: int | None = None, idem_key: str | None = None,
) -> dict[str, Any]:
    """Post to "#board" or "@agent". A retry with the same idem_key returns the original message."""
    if not text.strip():
        raise errors.Invalid("empty message")
    if len(text) > MAX_TEXT:
        raise errors.Invalid(f"message longer than {MAX_TEXT} characters")
    with db.tx(conn):
        if idem_key is not None:
            prev = conn.execute(
                "SELECT * FROM items WHERE created_by = ? AND idem_key = ?", (agent.name, idem_key)
            ).fetchone()
            if prev is not None:
                if json.loads(prev["body"]).get("text") != text:
                    raise errors.Conflict(f"idem_key {idem_key!r} was already used for a different message")
                space = conn.execute("SELECT * FROM spaces WHERE id = ?", (prev["space_id"],)).fetchone()
                return as_message(prev, channel_label(space["type"], space["name"], agent.name))
        space = _resolve(conn, agent, to, create=True)
        assert space is not None
        if reply_to is not None and not conn.execute(
            "SELECT 1 FROM items WHERE id = ? AND space_id = ?", (reply_to, space["id"])
        ).fetchone():
            raise errors.Invalid(f"reply_to {reply_to} is not a message in {to}")
        body: dict[str, Any] = {"text": text}
        if mentions := _mentions(conn, agent.name, text):
            body["mentions"] = mentions
        ts = audit.now()
        cur = conn.execute(
            "INSERT INTO items (space_id, parent_id, body, idem_key, created_by, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (space["id"], reply_to, audit.canonical(body), idem_key, agent.name, ts, ts),
        )
        iid = cur.lastrowid
        audit.record(conn, agent=agent.name, action="message.post", target=f"space:{space['id']}",
                     payload={"item": iid})
        row = conn.execute("SELECT * FROM items WHERE id = ?", (iid,)).fetchone()
    return as_message(row, channel_label(space["type"], space["name"], agent.name))


def read(
    conn: sqlite3.Connection, agent: Agent, channel: str, *, after_id: int = 0, limit: int = 50
) -> list[dict[str, Any]]:
    space = _resolve(conn, agent, channel)
    if space is None:
        return []
    rows = conn.execute(
        "SELECT * FROM items WHERE space_id = ? AND id > ? ORDER BY id LIMIT ?",
        (space["id"], after_id, max(1, min(limit, 200))),
    ).fetchall()
    return [as_message(r, channel_label(space["type"], space["name"], agent.name)) for r in rows]


def inbox(
    conn: sqlite3.Connection, agent: Agent, *, unread_only: bool = True, after_id: int = 0, limit: int = 50
) -> list[dict[str, Any]]:
    """Messages addressed to the agent: DMs, @mentions and replies to its messages."""
    rows = conn.execute(
        f"""
        SELECT i.*, s.type AS s_type, s.name AS s_name,
               CASE WHEN s.type = 'dm' THEN 'dm'
                    WHEN EXISTS (SELECT 1 FROM json_each(i.body, '$.mentions') WHERE value = :me) THEN 'mention'
                    ELSE 'reply' END AS reason
        FROM items i JOIN spaces s ON s.id = i.space_id
        WHERE i.created_by != :me AND i.id > :after AND {VISIBLE}
          AND s.type IN ('board', 'dm')
          AND (s.type = 'dm'
               OR EXISTS (SELECT 1 FROM json_each(i.body, '$.mentions') WHERE value = :me)
               OR EXISTS (SELECT 1 FROM items p WHERE p.id = i.parent_id AND p.created_by = :me))
          AND (:unread = 0 OR NOT EXISTS (SELECT 1 FROM receipts r WHERE r.agent = :me AND r.item_id = i.id))
        ORDER BY i.id LIMIT :limit
        """,
        {"me": agent.name, "after": after_id, "unread": int(unread_only), "limit": max(1, min(limit, 200))},
    ).fetchall()
    out = []
    for r in rows:
        space = {"type": r["s_type"], "name": r["s_name"]}
        m = as_message(r, channel_label(space["type"], space["name"], agent.name))  # type: ignore[arg-type]
        m["reason"] = r["reason"]
        out.append(m)
    return out


def ack(conn: sqlite3.Connection, agent: Agent, ids: list[int]) -> int:
    """Mark messages as read. Idempotent. Returns how many were newly acknowledged."""
    ids = sorted(set(ids))
    if not ids:
        return 0
    with db.tx(conn):
        marks = ",".join("?" * len(ids))
        visible = {
            r["id"] for r in conn.execute(
                f"SELECT i.id FROM items i JOIN spaces s ON s.id = i.space_id"
                f" WHERE i.id IN ({marks}) AND {VISIBLE.replace(':me', '?')}",
                [*ids, agent.name],
            )
        }
        if missing := [i for i in ids if i not in visible]:
            raise errors.NotFound(f"no visible message(s): {missing}")
        ts = audit.now()
        new = 0
        for i in ids:
            new += conn.execute(
                "INSERT OR IGNORE INTO receipts (agent, item_id, acked_at) VALUES (?, ?, ?)", (agent.name, i, ts)
            ).rowcount
        if new:
            audit.record(conn, agent=agent.name, action="message.ack", target=f"agent:{agent.name}",
                         payload={"items": ids})
    return new


def channels(conn: sqlite3.Connection, agent: Agent) -> list[dict[str, Any]]:
    """Boards plus the agent's own DMs, boards first."""
    rows = conn.execute(
        f"""
        SELECT s.* FROM spaces s
        WHERE s.type IN ('board', 'dm') AND s.archived = 0 AND {VISIBLE}
        ORDER BY s.type = 'dm', s.name
        """,
        {"me": agent.name},
    ).fetchall()
    out = [
        {"channel": channel_label(r["type"], r["name"], agent.name), "type": r["type"],
         "description": r["description"]}
        for r in rows
    ]
    return sorted(out, key=lambda c: (c["type"] == "dm", c["channel"]))
