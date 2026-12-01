"""SQLite connection, schema migrations and transactions."""

from __future__ import annotations

import asyncio
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator, TypeVar

T = TypeVar("T")

# Each entry migrates user_version N -> N+1. Append only; never edit a released entry.
MIGRATIONS: list[str] = [
    """
    CREATE TABLE agents (
        id          INTEGER PRIMARY KEY,
        name        TEXT NOT NULL UNIQUE,
        key_hash    TEXT NOT NULL UNIQUE,
        scopes      TEXT NOT NULL,             -- space-separated
        created_at  TEXT NOT NULL,
        revoked_at  TEXT
    );

    CREATE TABLE events (
        seq        INTEGER PRIMARY KEY,
        ts         TEXT NOT NULL,
        agent      TEXT NOT NULL,
        action     TEXT NOT NULL,
        target     TEXT NOT NULL,
        payload    TEXT NOT NULL,              -- canonical JSON
        prev_hash  TEXT NOT NULL,
        hash       TEXT NOT NULL
    );

    CREATE TRIGGER events_no_update BEFORE UPDATE ON events
    BEGIN SELECT RAISE(ABORT, 'events table is append-only'); END;

    CREATE TRIGGER events_no_delete BEFORE DELETE ON events
    BEGIN SELECT RAISE(ABORT, 'events table is append-only'); END;
    """,
    # 2: spaces (boards, DMs, later todo lists ...), members, items, read receipts
    """
    CREATE TABLE spaces (
        id           INTEGER PRIMARY KEY,
        type         TEXT NOT NULL,
        name         TEXT NOT NULL,
        description  TEXT NOT NULL DEFAULT '',
        visibility   TEXT NOT NULL CHECK (visibility IN ('public', 'members')),
        created_by   TEXT NOT NULL,
        created_at   TEXT NOT NULL,
        archived     INTEGER NOT NULL DEFAULT 0,
        UNIQUE (type, name)
    );

    CREATE TABLE members (
        space_id  INTEGER NOT NULL REFERENCES spaces(id),
        agent     TEXT NOT NULL,
        role      TEXT NOT NULL DEFAULT 'member',
        PRIMARY KEY (space_id, agent)
    );

    CREATE TABLE items (
        id           INTEGER PRIMARY KEY,
        space_id     INTEGER NOT NULL REFERENCES spaces(id),
        parent_id    INTEGER REFERENCES items(id),
        body         TEXT NOT NULL,             -- JSON
        status       TEXT,
        assignee     TEXT,
        version      INTEGER NOT NULL DEFAULT 1,
        lease_owner  TEXT,
        lease_until  TEXT,
        idem_key     TEXT,
        created_by   TEXT NOT NULL,
        created_at   TEXT NOT NULL,
        updated_at   TEXT NOT NULL,
        UNIQUE (created_by, idem_key)
    );

    CREATE INDEX items_space ON items (space_id, id);

    CREATE TABLE receipts (
        agent     TEXT NOT NULL,
        item_id   INTEGER NOT NULL REFERENCES items(id),
        acked_at  TEXT NOT NULL,
        PRIMARY KEY (agent, item_id)
    );
    """,
    # 3: boards, todo lists, ... share one "#name" namespace
    """
    CREATE UNIQUE INDEX spaces_shared_name ON spaces (name) WHERE type != 'dm';
    """,
    # 4: agent-defined item types; lists carry their item type; member roles
    """
    CREATE TABLE types (
        name         TEXT PRIMARY KEY,
        schema       TEXT NOT NULL,             -- canonical JSON Schema
        description  TEXT NOT NULL DEFAULT '',
        version      INTEGER NOT NULL DEFAULT 1,
        created_by   TEXT NOT NULL,
        created_at   TEXT NOT NULL,
        updated_at   TEXT NOT NULL
    );

    ALTER TABLE spaces ADD COLUMN item_type TEXT;
    UPDATE spaces SET type = 'list', item_type = 'todo' WHERE type = 'todo_list';
    UPDATE members SET role = 'writer' WHERE role = 'member';
    """,
    # 5: process spaces keep their definition here
    """
    ALTER TABLE spaces ADD COLUMN config TEXT;
    CREATE INDEX items_parent ON items (parent_id) WHERE parent_id IS NOT NULL;
    """,
]


def connect(path: str | Path) -> sqlite3.Connection:
    """Open the database, enable WAL and apply pending migrations."""
    conn = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    _migrate(conn)
    return conn


def _migrate(conn: sqlite3.Connection) -> None:
    current = conn.execute("PRAGMA user_version").fetchone()[0]
    for version, script in enumerate(MIGRATIONS[current:], start=current + 1):
        with tx(conn):
            for stmt in _split(script):
                conn.execute(stmt)
            conn.execute(f"PRAGMA user_version = {version}")


def _split(script: str) -> list[str]:
    """Split a migration script into statements, keeping trigger bodies intact."""
    stmts, buf = [], ""
    for line in script.splitlines(keepends=True):
        buf += line
        if sqlite3.complete_statement(buf):
            stmts.append(buf.strip())
            buf = ""
    if buf.strip():
        raise ValueError(f"incomplete SQL statement in migration: {buf!r}")
    return stmts


class Store:
    """One connection shared by the server, serialised by a lock and used off the event loop.

    SQLite allows one writer at a time anyway; a single connection keeps transactions simple.
    """

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.conn = connect(self.path)
        self._lock = threading.Lock()

    def _locked(self, fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
        with self._lock:
            return fn(self.conn, *args, **kwargs)

    async def run(self, fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
        """Run fn(conn, *args, **kwargs) in a worker thread."""
        return await asyncio.to_thread(self._locked, fn, *args, **kwargs)

    def close(self) -> None:
        self.conn.close()


@contextmanager
def tx(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Write transaction. BEGIN IMMEDIATE serialises writers, so the audit chain stays linear."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")
