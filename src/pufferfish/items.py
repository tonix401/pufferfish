"""Items in shared spaces: todos (M2); agent-defined types follow in M3.

Every change bumps `version`. Updates must name the version they were based on
(optimistic concurrency); claims take a time-limited lease.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

from . import audit, db, errors, revisions as history, schemas, spaces
from .auth import Agent

STATUSES = ("open", "in_progress", "done", "cancelled", "blocked", "failed", "archived")  # archived: deleted, restorable
FINISHED = ("done", "cancelled", "failed")
OPEN_STATUSES = ("open", "in_progress")

def utcnow() -> datetime:
    """Clock used for leases; tests replace it."""
    return datetime.now(timezone.utc)


def _check_status(status: str) -> None:
    if status not in STATUSES:
        raise errors.Invalid(f"unknown status {status!r}; valid: {', '.join(STATUSES)}")


def _check_assignee(conn: sqlite3.Connection, assignee: str | None) -> None:
    if assignee is not None and not conn.execute(
        "SELECT 1 FROM agents WHERE name = ? AND revoked_at IS NULL", (assignee,)
    ).fetchone():
        raise errors.NotFound(f"no active agent {assignee!r}")


def _active_lease(row: sqlite3.Row) -> dict[str, str] | None:
    if row["lease_owner"] and row["lease_until"] and datetime.fromisoformat(row["lease_until"]) > utcnow():
        return {"owner": row["lease_owner"], "until": row["lease_until"]}
    return None


def _item_type(row: sqlite3.Row) -> str:
    if row["s_type"] == "process":
        return "process_step" if row["parent_id"] else "process_run"
    return row["s_item_type"]


def as_item(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "space": "#" + row["s_name"],
        "type": _item_type(row),
        "parent": row["parent_id"],
        "body": json.loads(row["body"]),
        "status": row["status"],
        "assignee": row["assignee"],
        "version": row["version"],
        "lease": _active_lease(row),
        # claimed, then abandoned: the lease ran out while the item was in progress
        "stale": row["status"] == "in_progress" and bool(row["lease_owner"]) and _active_lease(row) is None,
        "created_by": row["created_by"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


_SELECT = (
    "SELECT i.*, s.type AS s_type, s.name AS s_name, s.item_type AS s_item_type"
    " FROM items i JOIN spaces s ON s.id = i.space_id"
)


def _load(conn: sqlite3.Connection, agent: Agent, item_id: int) -> sqlite3.Row:
    row = conn.execute(
        f"{_SELECT} WHERE i.id = :id AND s.archived = 0 AND {spaces.VISIBLE}", {"id": item_id, "me": agent.name}
    ).fetchone()
    if row is None:
        raise errors.NotFound(f"no item {item_id}")
    if row["s_type"] not in ("list", "process"):
        raise errors.Invalid(f"item {item_id} is a message; use read")
    return row


def _space_for_items(conn: sqlite3.Connection, agent: Agent, space: str) -> sqlite3.Row:
    row = spaces.find_shared(conn, agent, space)
    if row["type"] not in ("list", "process"):
        raise errors.Invalid(f"{space} is a {row['type']}; items live in lists")
    return row


def insert(
    conn: sqlite3.Connection, agent: Agent, srow: sqlite3.Row, item_type: str, body: dict[str, Any], *,
    status: str = "open", assignee: str | None = None, idem_key: str | None = None,
    parent_id: int | None = None, action: str = "item.create", lease_until: str | None = None,
) -> int:
    """Validate and insert one item inside the caller's transaction. Returns its id.

    lease_until: start with a lease held by the creator (jobs).
    """
    schemas.validate(conn, item_type, body)
    _check_status(status)
    _check_assignee(conn, assignee)
    ts = audit.now()
    cur = conn.execute(
        "INSERT INTO items (space_id, parent_id, body, status, assignee, idem_key, lease_owner, lease_until,"
        " created_by, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (srow["id"], parent_id, audit.canonical(body), status, assignee, idem_key,
         agent.name if lease_until else None, lease_until, agent.name, ts, ts),
    )
    iid = cur.lastrowid
    assert iid is not None
    audit.record(conn, agent=agent.name, action=action, target=f"space:{srow['id']}",
                 payload={"item": iid, "version": 1})
    return iid


def find_idem(conn: sqlite3.Connection, agent: Agent, idem_key: str | None) -> sqlite3.Row | None:
    if idem_key is None:
        return None
    return conn.execute(f"{_SELECT} WHERE i.created_by = ? AND i.idem_key = ?", (agent.name, idem_key)).fetchone()


def create(
    conn: sqlite3.Connection, agent: Agent, space: str, body: dict[str, Any], *,
    status: str = "open", assignee: str | None = None, idem_key: str | None = None,
) -> dict[str, Any]:
    with db.tx(conn):
        if (prev := find_idem(conn, agent, idem_key)) is not None:
            if json.loads(prev["body"]) != body:
                raise errors.Conflict(f"idem_key {idem_key!r} was already used for a different item")
            return as_item(prev)
        srow = _space_for_items(conn, agent, space)
        if srow["type"] == "process":
            raise errors.Invalid(f"{space} is a process; start runs with process_start")
        if srow["item_type"] == "document":
            raise errors.Invalid(f"{space} holds documents; add files with doc_add (or the upload endpoint)")
        spaces.require_write(conn, agent, srow["id"], space)
        iid = insert(conn, agent, srow, srow["item_type"], body, status=status, assignee=assignee, idem_key=idem_key)
        return as_item(_load(conn, agent, iid))


def get(conn: sqlite3.Connection, agent: Agent, item_id: int) -> dict[str, Any]:
    return as_item(_load(conn, agent, item_id))


def query(
    conn: sqlite3.Connection, agent: Agent, space: str, *,
    status: list[str] | None = None, assignee: str | None = None, claimable: bool = False, stale: bool = False,
    after_id: int = 0, limit: int = 50,
) -> list[dict[str, Any]]:
    """List items in a space. claimable: open/in_progress items without an active lease.
    stale: in_progress items whose lease ran out (abandoned work, dead jobs)."""
    srow = _space_for_items(conn, agent, space)
    where, params = ["i.space_id = ?", "i.id > ?"], [srow["id"], after_id]
    if claimable:
        # lease_until is stored in one fixed ISO format, so string comparison orders correctly.
        where.append("i.status IN ('open', 'in_progress') AND (i.lease_until IS NULL OR i.lease_until <= ?)")
        params.append(utcnow().isoformat(timespec="microseconds"))
    if stale:
        where.append("i.status = 'in_progress' AND i.lease_owner IS NOT NULL AND i.lease_until <= ?")
        params.append(utcnow().isoformat(timespec="microseconds"))
    if status:
        for s in status:
            _check_status(s)
        where.append(f"i.status IN ({','.join('?' * len(status))})")
        params += status
    if assignee is not None:
        where.append("i.assignee = ?")
        params.append(assignee)
    rows = conn.execute(
        f"{_SELECT} WHERE {' AND '.join(where)} ORDER BY i.id LIMIT ?", [*params, max(1, min(limit, 200))]
    ).fetchall()
    return [as_item(r) for r in rows]


def _merge(body: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    """JSON merge patch (RFC 7386): keys set to None are removed."""
    out = dict(body)
    for k, v in patch.items():
        if v is None:
            out.pop(k, None)
        elif isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def _guard(row: sqlite3.Row, agent: Agent, expected_version: int | None, conn: sqlite3.Connection) -> None:
    """Reject writes without write access, based on a stale version, or to an item leased by someone else."""
    spaces.require_write(conn, agent, row["space_id"], "#" + row["s_name"])
    if expected_version is not None and row["version"] != expected_version:
        current = audit.canonical(as_item(row))
        raise errors.Conflict(
            f"item {row['id']} is at version {row['version']}, you sent {expected_version}; current: {current}"
        )
    lease = _active_lease(row)
    if lease and lease["owner"] != agent.name:
        raise errors.Conflict(f"item {row['id']} is leased by {lease['owner']} until {lease['until']}")


DOC_FIXED = ("filename", "mime", "size", "sha256", "pages", "text_status")  # describe the stored file

STEP_FIXED = ("step", "title", "needs", "ttl_seconds", "when", "retries", "approval", "description", "on_reject")


def _process_guard(row: sqlite3.Row, *, status: str | None = None, body: dict[str, Any] | None = None) -> None:
    """Rules for process items when agents change them (the engine itself bypasses these)."""
    if row["s_type"] != "process":
        return
    if not row["parent_id"]:
        raise errors.Invalid(f"item {row['id']} is a process run, managed by pufferfish; use process_cancel")
    if status == "blocked":
        raise errors.Invalid("steps become blocked/unblocked automatically from their needs")
    if json.loads(row["body"]).get("approval") and status is not None:
        raise errors.Invalid("this step needs a human decision: process_decide (scope approve), not a status change")
    if status is not None and row["status"] == "blocked":
        needs = json.loads(row["body"])["needs"]
        raise errors.Invalid(f"step is blocked until {needs} are done")
    if body and any(k in body for k in STEP_FIXED):
        raise errors.Invalid(f"step fields {', '.join(STEP_FIXED)} come from the process definition")


def _commit(
    conn: sqlite3.Connection, agent: Agent, row: sqlite3.Row, action: str, fields: dict[str, Any],
    *, cascade: bool = True,
) -> dict[str, Any]:
    """Write fields, bump version, audit. Runs inside the caller's transaction.

    For process steps, cascade lets the engine react (unblock steps, derive the run status).
    """
    version = row["version"] + 1
    if row["s_item_type"] != "job":  # keep the state this write replaces (every version, so deltas chain)
        history.record(conn, row, fields.get("body", row["body"]), _last_writer(conn, row))
    sets = ", ".join(f"{k} = ?" for k in fields)
    cur = conn.execute(
        f"UPDATE items SET {sets}, version = ?, updated_at = ? WHERE id = ? AND version = ?",
        [*fields.values(), version, audit.now(), row["id"], row["version"]],
    )
    if cur.rowcount != 1:  # cannot happen under BEGIN IMMEDIATE; kept as a safety net
        raise errors.Conflict(f"item {row['id']} changed concurrently")
    changes = sorted(k if k != "lease_owner" else "lease" for k in fields if k != "lease_until")
    audit.record(conn, agent=agent.name, action=action, target=f"space:{row['space_id']}",
                 payload={"item": row["id"], "version": version, "changes": changes})
    if cascade and row["s_type"] == "process" and row["parent_id"]:
        from . import processes  # processes builds on items

        processes.recompute(conn, agent, row["parent_id"])
    return as_item(_load(conn, agent, row["id"]))


def _last_writer(conn: sqlite3.Connection, row: sqlite3.Row) -> str:
    """Who wrote the item's current version (from the audit log; the creator for version 1)."""
    if row["version"] == 1:
        return row["created_by"]
    ev = conn.execute(
        "SELECT agent FROM events WHERE json_extract(payload, '$.item') = ? AND json_extract(payload, '$.version') = ?"
        " ORDER BY seq DESC LIMIT 1", (row["id"], row["version"])).fetchone()
    return ev["agent"] if ev else row["created_by"]


def revisions(conn: sqlite3.Connection, agent: Agent | None, item_id: int) -> list[dict[str, Any]]:
    """Every version of a visible item, newest first, with full bodies (the current one included)."""
    row = conn.execute(f"{_SELECT} WHERE i.id = ?", (item_id,)).fetchone() if agent is None else _load(conn, agent, item_id)
    if row is None:
        raise errors.NotFound(f"no item {item_id}")
    cur = {"version": row["version"], "body": json.loads(row["body"]), "status": row["status"],
           "assignee": row["assignee"], "agent": _last_writer(conn, row), "ts": row["updated_at"], "current": True}
    old = [{"version": r["version"], "body": json.loads(text), "status": r["status"], "assignee": r["assignee"],
            "agent": r["agent"], "ts": r["ts"], "current": False}
           for r, text in history.all_bodies(conn, item_id, row["body"], row["version"])]
    return [cur, *old]


def restore(conn: sqlite3.Connection, agent: Agent, item_id: int, *, version: int, expected_version: int) -> dict[str, Any]:
    """Make an earlier version current again (as a new version; nothing is lost)."""
    with db.tx(conn):
        row = _load(conn, agent, item_id)
        _guard(row, agent, expected_version, conn)
        if row["s_type"] == "process":
            raise errors.Invalid("process runs and steps cannot be restored")
        found = history.body_at(conn, item_id, version, row["body"], row["version"])
        if found is None:
            raise errors.NotFound(f"item {item_id} has no stored version {version}")
        old, body = found
        schemas.validate(conn, _item_type(row), json.loads(body))
        return _commit(conn, agent, row, "item.restore", {"body": body, "status": old["status"]})


def update(
    conn: sqlite3.Connection, agent: Agent, item_id: int, *, expected_version: int,
    body: dict[str, Any] | None = None, status: str | None = None, assignee: str | None = None,
) -> dict[str, Any]:
    """Change an item. body is a merge patch (null removes a key); assignee "" unassigns."""
    with db.tx(conn):
        row = _load(conn, agent, item_id)
        _guard(row, agent, expected_version, conn)
        _process_guard(row, status=status, body=body)
        if row["s_item_type"] == "document" and body and any(k in body for k in DOC_FIXED):
            raise errors.Invalid(f"{', '.join(DOC_FIXED)} describe the stored file; only title, notes, tags and path can change")
        fields: dict[str, Any] = {}
        if body is not None:
            merged = _merge(json.loads(row["body"]), body)
            schemas.validate(conn, _item_type(row), merged)
            fields["body"] = audit.canonical(merged)
        if status is not None:
            _check_status(status)
            fields["status"] = status
        if assignee is not None:
            _check_assignee(conn, assignee or None)
            fields["assignee"] = assignee or None
        if not fields:
            raise errors.Invalid("nothing to update: pass body, status or assignee")
        return _commit(conn, agent, row, "item.update", fields)


MIN_TTL, MAX_TTL = 10, 86_400


def claim(
    conn: sqlite3.Connection, agent: Agent, item_id: int, *,
    ttl_seconds: int = 900, expected_version: int | None = None,
) -> dict[str, Any]:
    """Take (or renew) a time-limited lease: assigns the item to you and marks it in_progress."""
    if not MIN_TTL <= ttl_seconds <= MAX_TTL:
        raise errors.Invalid(f"ttl_seconds must be between {MIN_TTL} and {MAX_TTL}")
    with db.tx(conn):
        row = _load(conn, agent, item_id)
        _guard(row, agent, expected_version, conn)
        if row["s_type"] == "process" and not row["parent_id"]:
            _process_guard(row)
        if row["s_type"] == "process" and row["parent_id"] and json.loads(row["body"]).get("approval"):
            raise errors.Invalid("this step needs a human decision: process_decide (scope approve); it cannot be claimed")
        if row["status"] not in OPEN_STATUSES:
            raise errors.Invalid(f"item {item_id} is {row['status']}; only open or in_progress items can be claimed")
        until = (utcnow() + timedelta(seconds=ttl_seconds)).isoformat(timespec="microseconds")
        return _commit(conn, agent, row, "item.claim", {
            "lease_owner": agent.name, "lease_until": until, "assignee": agent.name, "status": "in_progress",
        })


def release(
    conn: sqlite3.Connection, agent: Agent, item_id: int, *, status: str | None = None
) -> dict[str, Any]:
    """Give up your lease. Pass status="done" to finish; without status the item goes back to open."""
    with db.tx(conn):
        row = _load(conn, agent, item_id)
        spaces.require_write(conn, agent, row["space_id"], "#" + row["s_name"])
        _process_guard(row, status=status)
        lease = _active_lease(row)
        if lease is None or lease["owner"] != agent.name:
            holder = f"held by {lease['owner']}" if lease else "not leased"
            raise errors.Conflict(f"you hold no lease on item {item_id} ({holder})")
        if status is not None:
            _check_status(status)
        new_status = status or ("open" if row["status"] == "in_progress" else row["status"])
        return _commit(conn, agent, row, "item.release",
                       {"lease_owner": None, "lease_until": None, "status": new_status})
