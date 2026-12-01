"""Append-only, hash-chained audit log."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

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


def verify(conn: sqlite3.Connection) -> tuple[bool, int | None]:
    """Recompute the chain. Returns (ok, seq of the first broken event)."""
    prev = GENESIS
    expected_seq = 1
    for r in conn.execute("SELECT * FROM events ORDER BY seq"):
        h = _digest(prev, r["seq"], r["ts"], r["agent"], r["action"], r["target"], r["payload"])
        if r["seq"] != expected_seq or r["prev_hash"] != prev or r["hash"] != h:
            return False, r["seq"]
        prev, expected_seq = r["hash"], expected_seq + 1
    return True, None
