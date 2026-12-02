"""SQLite connection, schema migrations and transactions."""

from __future__ import annotations

import asyncio
import sqlite3
import threading
import time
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
    # 6: usage metrics (one row per tool call, kept out of the audit chain) and agent-reported LLM usage
    """
    CREATE TABLE usage (
        id     INTEGER PRIMARY KEY,
        ts     TEXT NOT NULL,
        agent  TEXT NOT NULL,
        tool   TEXT NOT NULL,
        ok     INTEGER NOT NULL,
        ms     INTEGER NOT NULL
    );
    CREATE INDEX usage_ts ON usage (ts);
    CREATE INDEX usage_agent ON usage (agent, ts);

    CREATE TABLE usage_reports (
        id             INTEGER PRIMARY KEY,
        ts             TEXT NOT NULL,
        agent          TEXT NOT NULL,
        model          TEXT NOT NULL,
        input_tokens   INTEGER NOT NULL DEFAULT 0,
        output_tokens  INTEGER NOT NULL DEFAULT 0,
        cost_usd       REAL,
        session        TEXT,
        note           TEXT
    );
    CREATE INDEX usage_reports_ts ON usage_reports (ts);
    """,
    # 7: search index over items (rebuilt from items at any time by search.sync): full text, wikilinks, vectors
    """
    CREATE TABLE item_index (
        item_id  INTEGER PRIMARY KEY REFERENCES items(id),
        version  INTEGER NOT NULL
    );

    CREATE VIRTUAL TABLE item_fts USING fts5(title, text, tokenize = 'porter unicode61 remove_diacritics 2');

    CREATE TABLE item_keys (
        item_id  INTEGER NOT NULL REFERENCES items(id),
        key      TEXT NOT NULL,
        rank     INTEGER NOT NULL,
        PRIMARY KEY (item_id, key)
    );
    CREATE INDEX item_keys_key ON item_keys (key);

    CREATE TABLE item_links (
        src_id  INTEGER NOT NULL REFERENCES items(id),
        target  TEXT NOT NULL,
        key     TEXT NOT NULL,
        PRIMARY KEY (src_id, target)
    );
    CREATE INDEX item_links_key ON item_links (key);

    CREATE TABLE item_vec (
        item_id  INTEGER PRIMARY KEY REFERENCES items(id),
        version  INTEGER NOT NULL,
        model    TEXT NOT NULL,
        vec      BLOB NOT NULL
    );
    """,
    # 8: vectors per chunk (a document is scored by its best chunk) instead of one per item
    """
    DROP TABLE item_vec;

    CREATE TABLE item_chunks (
        item_id   INTEGER NOT NULL REFERENCES items(id),
        model     TEXT NOT NULL,
        chunk_no  INTEGER NOT NULL,
        version   INTEGER NOT NULL,
        vec       BLOB NOT NULL,
        PRIMARY KEY (item_id, model, chunk_no)
    );
    CREATE INDEX item_chunks_model ON item_chunks (model);
    """,
    # 9: extracted text of documents (files live on disk, see documents.py); source data, not part of the index
    """
    CREATE TABLE doc_text (
        item_id  INTEGER PRIMARY KEY REFERENCES items(id),
        text     TEXT NOT NULL,
        pages    INTEGER
    );
    """,
    # 10: every earlier state of an item (history with contents, restore); notes are addressed by path
    """
    CREATE TABLE item_revisions (
        item_id   INTEGER NOT NULL REFERENCES items(id),
        version   INTEGER NOT NULL,
        body      TEXT NOT NULL,
        status    TEXT,
        assignee  TEXT,
        agent     TEXT NOT NULL,             -- who wrote this version
        ts        TEXT NOT NULL,             -- when this version was written
        PRIMARY KEY (item_id, version)
    );
    CREATE INDEX items_path ON items (space_id, json_extract(body, '$.path'));
    """,
    # 11: history as reverse deltas (see revisions.py); rows written so far stay whole ("full")
    """
    CREATE TABLE item_revisions_new (
        item_id   INTEGER NOT NULL REFERENCES items(id),
        version   INTEGER NOT NULL,
        kind      TEXT NOT NULL,             -- full | zfull | delta
        data      BLOB NOT NULL,             -- the body, zlib(body), or zlib(delta from version + 1)
        status    TEXT,
        assignee  TEXT,
        agent     TEXT NOT NULL,
        ts        TEXT NOT NULL,
        PRIMARY KEY (item_id, version)
    );
    INSERT INTO item_revisions_new (item_id, version, kind, data, status, assignee, agent, ts)
        SELECT item_id, version, 'full', body, status, assignee, agent, ts FROM item_revisions;
    DROP TABLE item_revisions;
    ALTER TABLE item_revisions_new RENAME TO item_revisions;
    """,
    # 12: triggers start process runs (see triggers.py)
    """
    CREATE TABLE triggers (
        id            INTEGER PRIMARY KEY,
        name          TEXT NOT NULL UNIQUE,
        space_id      INTEGER NOT NULL REFERENCES spaces(id),
        kind          TEXT NOT NULL,              -- schedule | webhook | event
        config        TEXT NOT NULL,
        title         TEXT NOT NULL,              -- run title; {name} {date} {time} and scalar inputs are filled in
        inputs        TEXT NOT NULL DEFAULT '{}',
        enabled       INTEGER NOT NULL DEFAULT 1,
        created_by    TEXT NOT NULL,              -- the agent whose authority the runs are started with
        created_at    TEXT NOT NULL,
        next_due      TEXT,                       -- schedules: next slot (UTC)
        cursor        INTEGER,                    -- events: last audit seq looked at
        token_hash    TEXT,                       -- webhooks: sha256 of the secret
        last_fired_at TEXT,
        last_run      INTEGER,
        fires         INTEGER NOT NULL DEFAULT 0,
        last_error    TEXT
    );
    CREATE INDEX triggers_due ON triggers (kind, enabled, next_due);
    """,
    # 13: per-key modules (NULL = everything the server has) and dashboard state (what the user has reviewed)
    """
    ALTER TABLE agents ADD COLUMN modules TEXT;
    CREATE TABLE ui_state (
        user  TEXT NOT NULL,
        key   TEXT NOT NULL,
        value TEXT NOT NULL,
        PRIMARY KEY (user, key)
    );
    """,
    # 14: remote agent sessions. Events live outside the audit chain (which cannot be pruned); the chain only
    # records start, finish, cancel and approvals.
    """
    CREATE TABLE devices (
        name          TEXT PRIMARY KEY,
        runtimes      TEXT NOT NULL,             -- JSON list: claude, hermes
        profiles      TEXT NOT NULL,             -- JSON list: allowlist of profile names the runner offers
        registered_by TEXT NOT NULL,             -- the runner's agent name; only it may claim for this device
        last_seen     TEXT NOT NULL
    );
    CREATE TABLE sessions (
        id               INTEGER PRIMARY KEY AUTOINCREMENT,
        runtime          TEXT NOT NULL,
        device           TEXT NOT NULL,
        profile          TEXT NOT NULL,
        prompt           TEXT NOT NULL,
        cwd              TEXT,
        status           TEXT NOT NULL,          -- queued running waiting_approval done failed cancelled
        origin           TEXT NOT NULL,          -- dashboard | hook
        created_by       TEXT NOT NULL,
        created_at       TEXT NOT NULL,
        updated_at       TEXT NOT NULL,
        finished_at      TEXT,
        lease_owner      TEXT,
        lease_until      TEXT,
        external_id      TEXT,                   -- the runtime's own session id
        cancel_requested INTEGER NOT NULL DEFAULT 0,
        result           TEXT
    );
    CREATE INDEX sessions_device ON sessions (device, status);
    CREATE INDEX sessions_external ON sessions (device, runtime, external_id);
    CREATE TABLE session_events (
        session_id INTEGER NOT NULL REFERENCES sessions(id),
        seq        INTEGER NOT NULL,
        ts         TEXT NOT NULL,
        kind       TEXT NOT NULL,
        parent_seq INTEGER,                      -- tool calls and subagent turns nest under another event
        agent      TEXT,                         -- which (sub)agent produced it
        payload    TEXT NOT NULL,
        PRIMARY KEY (session_id, seq)
    );
    CREATE TABLE session_messages (
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        session_id INTEGER NOT NULL REFERENCES sessions(id),
        text       TEXT NOT NULL,
        created_by TEXT NOT NULL,
        created_at TEXT NOT NULL,
        delivered  INTEGER NOT NULL DEFAULT 0
    );
    CREATE TABLE session_approvals (
        id           INTEGER PRIMARY KEY AUTOINCREMENT,
        session_id   INTEGER NOT NULL REFERENCES sessions(id),
        tool         TEXT NOT NULL,
        input        TEXT NOT NULL,
        status       TEXT NOT NULL DEFAULT 'pending',   -- pending approved denied
        requested_at TEXT NOT NULL,
        decided_by   TEXT,
        decided_at   TEXT,
        reason       TEXT
    );
    CREATE INDEX approvals_pending ON session_approvals (status);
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


KEEP_MIGRATION_BACKUPS = 5


def _db_file(conn: sqlite3.Connection) -> Path | None:
    row = conn.execute("PRAGMA database_list").fetchone()
    return Path(row[2]) if row and row[2] else None


def _backup_before_migrating(conn: sqlite3.Connection, current: int) -> Path | None:
    """Copy an existing database next to itself before a schema upgrade rewrites it (some migrations drop and
    recreate tables). Refuses to migrate when the copy cannot be made. Keeps the newest KEEP_MIGRATION_BACKUPS."""
    file = _db_file(conn)
    if file is None:  # in-memory
        return None
    folder = file.parent / "backups"
    try:
        folder.mkdir(exist_ok=True)
    except OSError as e:
        raise RuntimeError(f"not migrating {file.name}: the pre-migration backup failed ({e})") from e
    target = folder / f"{file.stem}-pre-migration-v{current}-to-v{len(MIGRATIONS)}-{time.strftime('%Y%m%d-%H%M%S')}.db"
    dest = sqlite3.connect(target)
    try:
        conn.backup(dest)
    except (sqlite3.Error, OSError) as e:
        dest.close()
        target.unlink(missing_ok=True)
        raise RuntimeError(f"not migrating {file.name}: the pre-migration backup failed ({e})") from e
    dest.close()
    old = sorted(folder.glob(f"{file.stem}-pre-migration-*.db"), key=lambda f: f.stat().st_mtime)
    for f in old[:-KEEP_MIGRATION_BACKUPS]:
        f.unlink(missing_ok=True)
    return target


def _migrate(conn: sqlite3.Connection) -> None:
    current = conn.execute("PRAGMA user_version").fetchone()[0]
    if 0 < current < len(MIGRATIONS):  # an existing database that is about to change shape
        _backup_before_migrating(conn, current)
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

    def __init__(self, path: str | Path, embedder: Any = None):
        self.path = Path(path)
        self.conn = connect(self.path)
        self.embedder = embedder  # an embed.Embedder for semantic search, or None
        self.files_dir = self.path.parent / "files"  # uploaded documents (see documents.py)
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
