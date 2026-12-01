"""Processes: a definition of steps with dependencies, run as items.

A run is an item in the process space; each step is a child item. Steps whose
`needs` are not all done are `blocked`. Agents work steps like any item
(item_claim / item_release / item_update, or process_advance); after every step
change `recompute` unblocks ready steps and derives the run status, in the same
transaction.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from . import audit, db, errors, items, spaces
from .auth import NAME_RE, Agent

MAX_STEPS = 100


def check_definition(conn: sqlite3.Connection, definition: Any) -> dict[str, Any]:
    """Validate a process definition and return it normalised (needs default to [])."""
    if not isinstance(definition, dict) or not isinstance(definition.get("steps"), list):
        raise errors.Invalid('definition must be {"steps": [{"id", "title", "needs"?, "assignee"?, "ttl_seconds"?}]}')
    raw = definition["steps"]
    if not 1 <= len(raw) <= MAX_STEPS:
        raise errors.Invalid(f"a process needs 1-{MAX_STEPS} steps")
    steps: list[dict[str, Any]] = []
    seen: set[str] = set()
    for st in raw:
        if not isinstance(st, dict) or not isinstance(st.get("id"), str) or not NAME_RE.match(st["id"]):
            raise errors.Invalid(f"step id must be 1-64 of a-z 0-9 _ -: {st!r}")
        if st["id"] in seen:
            raise errors.Invalid(f"duplicate step id {st['id']!r}")
        seen.add(st["id"])
        if not isinstance(st.get("title"), str) or not st["title"].strip():
            raise errors.Invalid(f"step {st['id']!r} needs a title")
        extra = set(st) - {"id", "title", "needs", "assignee", "ttl_seconds"}
        if extra:
            raise errors.Invalid(f"step {st['id']!r} has unknown fields: {sorted(extra)}")
        needs = st.get("needs", [])
        if not isinstance(needs, list) or not all(isinstance(n, str) for n in needs):
            raise errors.Invalid(f"step {st['id']!r}: needs must be a list of step ids")
        ttl = st.get("ttl_seconds")
        if ttl is not None and not (isinstance(ttl, int) and items.MIN_TTL <= ttl <= items.MAX_TTL):
            raise errors.Invalid(f"step {st['id']!r}: ttl_seconds must be {items.MIN_TTL}-{items.MAX_TTL}")
        if st.get("assignee") is not None:
            items._check_assignee(conn, st["assignee"])
        steps.append({k: v for k, v in {**st, "needs": needs}.items() if v is not None})
    ids = {st["id"] for st in steps}
    for st in steps:
        unknown = [n for n in st["needs"] if n not in ids]
        if unknown:
            raise errors.Invalid(f"step {st['id']!r} needs unknown step(s) {unknown}")
    # Kahn's algorithm: every step must be reachable without a cycle.
    pending = {st["id"]: set(st["needs"]) for st in steps}
    while pending:
        ready = [k for k, v in pending.items() if not v]
        if not ready:
            raise errors.Invalid(f"dependency cycle among steps {sorted(pending)}")
        for k in ready:
            del pending[k]
        for v in pending.values():
            v.difference_update(ready)
    return {"steps": steps}


def _steps(conn: sqlite3.Connection, run_id: int) -> list[sqlite3.Row]:
    return conn.execute(f"{items._SELECT} WHERE i.parent_id = ? ORDER BY i.id", (run_id,)).fetchall()


def _status(conn: sqlite3.Connection, agent: Agent, run_id: int) -> dict[str, Any]:
    run = items._load(conn, agent, run_id)
    if items._item_type(run) != "process_run":
        raise errors.Invalid(f"item {run_id} is not a process run")
    return {"run": items.as_item(run), "steps": [items.as_item(r) for r in _steps(conn, run_id)]}


def status(conn: sqlite3.Connection, agent: Agent, run_id: int) -> dict[str, Any]:
    return _status(conn, agent, run_id)


def start(
    conn: sqlite3.Connection, agent: Agent, space: str, title: str, *,
    inputs: dict[str, Any] | None = None, idem_key: str | None = None,
) -> dict[str, Any]:
    with db.tx(conn):
        if (prev := items.find_idem(conn, agent, idem_key)) is not None:
            return _status(conn, agent, prev["id"])
        srow = spaces.find_shared(conn, agent, space, type="process")
        spaces.require_write(conn, agent, srow["id"], space)
        definition = json.loads(srow["config"])
        body: dict[str, Any] = {"title": title}
        if inputs:
            body["inputs"] = inputs
        run_id = items.insert(conn, agent, srow, "process_run", body, idem_key=idem_key, action="process.start")
        for st in definition["steps"]:
            sbody = {"step": st["id"], "title": st["title"], "needs": st["needs"]}
            if "ttl_seconds" in st:
                sbody["ttl_seconds"] = st["ttl_seconds"]
            items.insert(conn, agent, srow, "process_step", sbody, parent_id=run_id,
                         status="blocked" if st["needs"] else "open", assignee=st.get("assignee"),
                         action="process.step")
        return _status(conn, agent, run_id)


def recompute(conn: sqlite3.Connection, agent: Agent, run_id: int) -> None:
    """Unblock steps whose needs are done and derive the run status. Inside the caller's transaction."""
    steps = _steps(conn, run_id)
    done = {json.loads(r["body"])["step"] for r in steps if r["status"] == "done"}
    for r in steps:
        if r["status"] == "blocked" and set(json.loads(r["body"])["needs"]) <= done:
            items._commit(conn, agent, r, "item.update", {"status": "open"}, cascade=False)
    states = [r["status"] for r in _steps(conn, run_id)]
    run = conn.execute(f"{items._SELECT} WHERE i.id = ?", (run_id,)).fetchone()
    if run["status"] == "cancelled":
        return
    if "failed" in states:
        new = "failed"
    elif all(s in ("done", "cancelled") for s in states):
        new = "done"
    elif any(s not in ("open", "blocked") for s in states):
        new = "in_progress"
    else:
        new = "open"
    if new != run["status"]:
        items._commit(conn, agent, run, "item.update", {"status": new}, cascade=False)


def advance(
    conn: sqlite3.Connection, agent: Agent, run_id: int, step: str, *,
    status: str = "done", note: str | None = None,
) -> dict[str, Any]:
    """Finish a step (done | failed | cancelled), releasing your lease if you hold one."""
    if status not in items.FINISHED:
        raise errors.Invalid(f"advance sets a final status: {', '.join(items.FINISHED)}")
    with db.tx(conn):
        _status(conn, agent, run_id)  # visibility + it is a run
        row = next((r for r in _steps(conn, run_id) if json.loads(r["body"])["step"] == step), None)
        if row is None:
            raise errors.NotFound(f"run {run_id} has no step {step!r}")
        items._guard(row, agent, None, conn)
        items._process_guard(row, status=status)
        fields: dict[str, Any] = {"status": status, "lease_owner": None, "lease_until": None}
        if note is not None:
            fields["body"] = audit.canonical({**json.loads(row["body"]), "note": note})
        items._commit(conn, agent, row, "item.update", fields)
        return _status(conn, agent, run_id)


def cancel(conn: sqlite3.Connection, agent: Agent, run_id: int) -> dict[str, Any]:
    """Cancel a run: unfinished steps become cancelled (leases dropped), the run becomes cancelled."""
    with db.tx(conn):
        run_info = _status(conn, agent, run_id)
        run = items._load(conn, agent, run_id)
        spaces.require_write(conn, agent, run["space_id"], run_info["run"]["space"])
        if run["status"] in items.FINISHED:
            raise errors.Invalid(f"run {run_id} is already {run['status']}")
        for r in _steps(conn, run_id):
            if r["status"] not in items.FINISHED:
                items._commit(conn, agent, r, "item.update",
                              {"status": "cancelled", "lease_owner": None, "lease_until": None}, cascade=False)
        items._commit(conn, agent, run, "item.update", {"status": "cancelled"}, cascade=False)
        return _status(conn, agent, run_id)
