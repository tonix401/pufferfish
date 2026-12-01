"""Append-only, hash-chained audit log."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterable, Iterator

GENESIS = "0" * 64


@dataclass(frozen=True)
class Event:
    seq: int
    ts: str
    agent: str
    action: str
    target: str
    payload: dict[str, Any]
    prev_hash: str
    hash: str


def canonical(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _digest(prev_hash: str, seq: int, ts: str, agent: str, action: str, target: str, payload_json: str) -> str:
    body = canonical([seq, ts, agent, action, target, payload_json])
    return hashlib.sha256((prev_hash + body).encode()).hexdigest()


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def record(
    conn: sqlite3.Connection, *, agent: str, action: str, target: str, payload: dict[str, Any]
) -> Event:
    """Append one event. Call inside db.tx() together with the change it describes."""
    if not conn.in_transaction:
        raise RuntimeError("audit.record must run inside a write transaction")
    last = conn.execute("SELECT seq, hash FROM events ORDER BY seq DESC LIMIT 1").fetchone()
    seq, prev_hash = (last["seq"] + 1, last["hash"]) if last else (1, GENESIS)
    ts = now()
    payload_json = canonical(payload)
    h = _digest(prev_hash, seq, ts, agent, action, target, payload_json)
    conn.execute(
        "INSERT INTO events (seq, ts, agent, action, target, payload, prev_hash, hash)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (seq, ts, agent, action, target, payload_json, prev_hash, h),
    )
    return Event(seq, ts, agent, action, target, payload, prev_hash, h)


def _event_dict(r: sqlite3.Row) -> dict[str, Any]:
    return {"seq": r["seq"], "ts": r["ts"], "agent": r["agent"], "action": r["action"], "target": r["target"],
            "payload": json.loads(r["payload"]), "prev_hash": r["prev_hash"], "hash": r["hash"]}


def verify_rows(rows: Iterable[dict[str, Any]]) -> tuple[bool, int | None]:
    """Recompute the chain over exported rows (dicts). Returns (ok, seq of the first broken event)."""
    prev = GENESIS
    expected_seq = 1
    for r in rows:
        h = _digest(prev, r["seq"], r["ts"], r["agent"], r["action"], r["target"], canonical(r["payload"]))
        if r["seq"] != expected_seq or r["prev_hash"] != prev or r["hash"] != h:
            return False, r["seq"]
        prev, expected_seq = r["hash"], expected_seq + 1
    return True, None


def verify(conn: sqlite3.Connection) -> tuple[bool, int | None]:
    """Recompute the chain in the DB. Returns (ok, seq of the first broken event)."""
    prev = GENESIS
    expected_seq = 1
    for r in conn.execute("SELECT * FROM events ORDER BY seq"):
        h = _digest(prev, r["seq"], r["ts"], r["agent"], r["action"], r["target"], r["payload"])
        if r["seq"] != expected_seq or r["prev_hash"] != prev or r["hash"] != h:
            return False, r["seq"]
        prev, expected_seq = r["hash"], expected_seq + 1
    return True, None


def query(
    conn: sqlite3.Connection, *, agent: str | None = None, action: str | None = None, target: str | None = None,
    after_seq: int = 0, limit: int = 100,
) -> list[dict[str, Any]]:
    """Filter the audit log. action matches as a prefix ("item." finds all item events)."""
    where, params = ["seq > ?"], [after_seq]
    if agent is not None:
        where.append("agent = ?")
        params.append(agent)
    if action is not None:
        where.append("substr(action, 1, length(?)) = ?")
        params += [action, action]
    if target is not None:
        where.append("target = ?")
        params.append(target)
    rows = conn.execute(
        f"SELECT * FROM events WHERE {' AND '.join(where)} ORDER BY seq LIMIT ?", [*params, max(1, min(limit, 1000))]
    )
    return [_event_dict(r) for r in rows]


def export(conn: sqlite3.Connection) -> Iterator[str]:
    """The whole log as JSON lines, verifiable offline with verify_rows."""
    for r in conn.execute("SELECT * FROM events ORDER BY seq"):
        yield canonical(_event_dict(r))
