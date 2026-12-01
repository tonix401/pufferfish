"""Jobs: items of the built-in "job" type, kept alive by heartbeats.

A job holds a lease while it runs; each heartbeat renews it. If heartbeats stop,
the lease runs out and the job shows `stale: true`.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import timedelta
from typing import Any

from . import audit, db, errors, items, schemas, spaces
from .auth import Agent


def _lease_until(ttl_seconds: int) -> str:
    if not items.MIN_TTL <= ttl_seconds <= items.MAX_TTL:
        raise errors.Invalid(f"ttl_seconds must be between {items.MIN_TTL} and {items.MAX_TTL}")
    return (items.utcnow() + timedelta(seconds=ttl_seconds)).isoformat(timespec="microseconds")


def _own_job(conn: sqlite3.Connection, agent: Agent, job_id: int) -> sqlite3.Row:
    row = items._load(conn, agent, job_id)
    if items._item_type(row) != "job":
        raise errors.Invalid(f"item {job_id} is not a job")
    spaces.require_write(conn, agent, row["space_id"], "#" + row["s_name"])
    lease = items._active_lease(row)
    if lease and lease["owner"] != agent.name:
        raise errors.Conflict(f"job {job_id} is run by {lease['owner']}")
    if row["lease_owner"] != agent.name:
        raise errors.Conflict(f"job {job_id} is not yours (started by {row['created_by']})")
    if row["status"] in items.FINISHED:
        raise errors.Invalid(f"job {job_id} is already {row['status']}")
    return row


def start(
    conn: sqlite3.Connection, agent: Agent, space: str, name: str, *,
    command: str | None = None, host: str | None = None, ttl_seconds: int = 120,
    idem_key: str | None = None,
) -> dict[str, Any]:
    until = _lease_until(ttl_seconds)
    body = {k: v for k, v in {"name": name, "command": command, "host": host}.items() if v is not None}
    with db.tx(conn):
        if (prev := items.find_idem(conn, agent, idem_key)) is not None:
            return items.as_item(prev)
        srow = items._space_for_items(conn, agent, space)
        if srow["item_type"] != "job":
            raise errors.Invalid(f"{space} holds {srow['item_type']} items; jobs need a list with item_type job")
        spaces.require_write(conn, agent, srow["id"], space)
        iid = items.insert(conn, agent, srow, "job", body, status="in_progress", assignee=agent.name,
                           idem_key=idem_key, action="job.start", lease_until=until)
        return items.as_item(items._load(conn, agent, iid))


def heartbeat(
    conn: sqlite3.Connection, agent: Agent, job_id: int, *,
    progress: float | None = None, message: str | None = None, ttl_seconds: int = 120,
) -> dict[str, Any]:
    until = _lease_until(ttl_seconds)
    with db.tx(conn):
        row = _own_job(conn, agent, job_id)
        fields: dict[str, Any] = {"lease_owner": agent.name, "lease_until": until}
        patch = {k: v for k, v in {"progress": progress, "message": message}.items() if v is not None}
        if patch:
            body = {**json.loads(row["body"]), **patch}
            schemas.validate(conn, "job", body)
            fields["body"] = audit.canonical(body)
        return items._commit(conn, agent, row, "job.heartbeat", fields)


def finish(
    conn: sqlite3.Connection, agent: Agent, job_id: int, *, status: str = "done",
    result: dict[str, Any] | None = None, message: str | None = None,
) -> dict[str, Any]:
    if status not in items.FINISHED:
        raise errors.Invalid(f"finish needs a final status: {', '.join(items.FINISHED)}")
    with db.tx(conn):
        row = _own_job(conn, agent, job_id)
        body = {**json.loads(row["body"]),
                **{k: v for k, v in {"result": result, "message": message}.items() if v is not None}}
        schemas.validate(conn, "job", body)
        return items._commit(conn, agent, row, "job.finish", {
            "status": status, "body": audit.canonical(body), "lease_owner": None, "lease_until": None,
        })
