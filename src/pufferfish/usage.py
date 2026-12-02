"""Usage metrics: one row per tool call, plus usage that agents report about themselves.

Tool-call rows are operational data, not history, so they stay out of the hash-chained audit log
(reads would otherwise flood it) and are pruned after RETENTION_DAYS. Agent reports are audited.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

from . import audit, db, errors
from .auth import Agent

RETENTION_DAYS = 180
MAX_TOKENS = 10**12


def record(conn: sqlite3.Connection, agent: str, tool: str, ok: bool, ms: int) -> None:
    with db.tx(conn):
        conn.execute(
            "INSERT INTO usage (ts, agent, tool, ok, ms) VALUES (?, ?, ?, ?, ?)", (audit.now(), agent, tool, int(ok), ms)
        )


def prune(conn: sqlite3.Connection, *, days: int = RETENTION_DAYS) -> int:
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="microseconds")
    with db.tx(conn):
        return conn.execute("DELETE FROM usage WHERE ts < ?", (cutoff,)).rowcount


def report(
    conn: sqlite3.Connection, agent: Agent, *, model: str, input_tokens: int = 0, output_tokens: int = 0,
    cost_usd: float | None = None, session: str | None = None, note: str | None = None,
) -> dict[str, Any]:
    """Store LLM usage an agent reports about itself (not measured by pufferfish)."""
    if not model.strip() or len(model) > 100:
        raise errors.Invalid("model must be 1-100 characters")
    if not (0 <= input_tokens <= MAX_TOKENS and 0 <= output_tokens <= MAX_TOKENS):
        raise errors.Invalid("token counts must be between 0 and 10^12")
    if cost_usd is not None and not (0 <= cost_usd <= 10**9):
        raise errors.Invalid("cost_usd must be between 0 and 10^9")
    if session is not None and len(session) > 200 or note is not None and len(note) > 1000:
        raise errors.Invalid("session is limited to 200 and note to 1000 characters")
    with db.tx(conn):
        cur = conn.execute(
            "INSERT INTO usage_reports (ts, agent, model, input_tokens, output_tokens, cost_usd, session, note)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (audit.now(), agent.name, model, input_tokens, output_tokens, cost_usd, session, note),
        )
        audit.record(conn, agent=agent.name, action="usage.report", target=f"agent:{agent.name}",
                     payload={"report": cur.lastrowid, "model": model, "input_tokens": input_tokens,
                              "output_tokens": output_tokens, "cost_usd": cost_usd})
    return {"id": cur.lastrowid, "model": model, "input_tokens": input_tokens, "output_tokens": output_tokens,
            "cost_usd": cost_usd}
