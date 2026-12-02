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


# ---- conditions ("when") ----------------------------------------------------------------------------------------
#   {"input": "env", "equals": "prod"}   {"step": "review", "field": "result", "in": ["ok", "fine"]}
#   {"all": [..]}  {"any": [..]}  {"not": {..}}      operators: equals, not_equals, in, exists
OPS = ("equals", "not_equals", "in", "exists")


def check_condition(cond: Any, step_ids: set[str], where: str, depth: int = 0) -> set[str]:
    """Validate a condition; returns the step ids it reads."""
    if not isinstance(cond, dict) or depth > 6:
        raise errors.Invalid(f"step {where!r}: when must be an object (nested at most 6 deep)")
    if "all" in cond or "any" in cond:
        key = "all" if "all" in cond else "any"
        if set(cond) != {key} or not isinstance(cond[key], list) or not cond[key]:
            raise errors.Invalid(f"step {where!r}: {key} takes a non-empty list of conditions and nothing else")
        refs: set[str] = set()
        for c in cond[key]:
            refs |= check_condition(c, step_ids, where, depth + 1)
        return refs
    if "not" in cond:
        if set(cond) != {"not"}:
            raise errors.Invalid(f"step {where!r}: not takes one condition and nothing else")
        return check_condition(cond["not"], step_ids, where, depth + 1)
    subject = [k for k in ("input", "step") if k in cond]
    ops = [k for k in OPS if k in cond]
    allowed = {"input", "step", "field", *OPS}
    if len(subject) != 1 or len(ops) != 1 or set(cond) - allowed or not isinstance(cond[subject[0]], str):
        raise errors.Invalid(f"step {where!r}: a condition is one of input/step plus one of {', '.join(OPS)} (or all/any/not)")
    if ops[0] == "in" and not isinstance(cond["in"], list):
        raise errors.Invalid(f"step {where!r}: in takes a list")
    if ops[0] == "exists" and not isinstance(cond["exists"], bool):
        raise errors.Invalid(f"step {where!r}: exists takes true or false")
    if "field" in cond and (subject[0] != "step" or cond["field"] not in ("result", "status")):
        raise errors.Invalid(f"step {where!r}: field (result | status) belongs to step conditions")
    if subject[0] == "step":
        if cond["step"] not in step_ids:
            raise errors.Invalid(f"step {where!r}: when reads unknown step {cond['step']!r}")
        return {cond["step"]}
    return set()


def eval_condition(cond: dict[str, Any], inputs: dict[str, Any], steps: dict[str, dict[str, Any]]) -> bool:
    if "all" in cond:
        return all(eval_condition(c, inputs, steps) for c in cond["all"])
    if "any" in cond:
        return any(eval_condition(c, inputs, steps) for c in cond["any"])
    if "not" in cond:
        return not eval_condition(cond["not"], inputs, steps)
    if "input" in cond:
        present, value = cond["input"] in inputs, inputs.get(cond["input"])
    else:
        info = steps.get(cond["step"], {})
        value = info.get(cond.get("field", "result"))
        present = value is not None
    if "exists" in cond:
        return present == cond["exists"]
    if "equals" in cond:
        return present and value == cond["equals"]
    if "not_equals" in cond:
        return not present or value != cond["not_equals"]
    return present and value in cond["in"]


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
        extra = set(st) - {"id", "title", "needs", "assignee", "ttl_seconds", "when", "retries", "approval", "on_reject",
                           "description"}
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
        retries = st.get("retries")
        if retries is not None and not (isinstance(retries, int) and not isinstance(retries, bool) and 0 <= retries <= 5):
            raise errors.Invalid(f"step {st['id']!r}: retries must be 0-5")
        if st.get("approval") is not None and not isinstance(st["approval"], bool):
            raise errors.Invalid(f"step {st['id']!r}: approval must be true or false")
        if st.get("approval") and (retries or st.get("assignee")):
            raise errors.Invalid(f"step {st['id']!r}: an approval step is decided by a human; it takes no retries or assignee")
        if st.get("on_reject") is not None and (st["on_reject"] not in ("fail", "continue") or not st.get("approval")):
            raise errors.Invalid(f"step {st['id']!r}: on_reject (fail | continue) belongs to approval steps")
        if st.get("description") is not None and not isinstance(st["description"], str):
            raise errors.Invalid(f"step {st['id']!r}: description must be text")
        steps.append({k: v for k, v in {**st, "needs": needs}.items() if v is not None})
    ids = {st["id"] for st in steps}
    for st in steps:
        unknown = [n for n in st["needs"] if n not in ids]
        if unknown:
            raise errors.Invalid(f"step {st['id']!r} needs unknown step(s) {unknown}")
    needs_of = {st["id"]: set(st["needs"]) for st in steps}

    def reach(step_id: str) -> set[str]:  # everything a step transitively waits for
        out: set[str] = set()
        todo = list(needs_of[step_id])
        while todo:
            n = todo.pop()
            if n not in out:
                out.add(n)
                todo.extend(needs_of[n])
        return out

    for st in steps:
        if "when" in st:
            refs = check_condition(st["when"], ids, st["id"])
            outside = sorted(refs - reach(st["id"]))
            if outside:
                raise errors.Invalid(f"step {st['id']!r}: when reads step(s) {outside} that it does not wait for; add them to needs")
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
            for k in ("ttl_seconds", "when", "retries", "approval", "on_reject", "description"):
                if k in st:
                    sbody[k] = st[k]
            items.insert(conn, agent, srow, "process_step", sbody, parent_id=run_id,
                         status="blocked" if st["needs"] else "open", assignee=st.get("assignee"),
                         action="process.step")
        return _status(conn, agent, run_id)


def _body(row: sqlite3.Row) -> dict[str, Any]:
    return json.loads(row["body"])


def recompute(conn: sqlite3.Connection, agent: Agent, run_id: int) -> None:
    """Move a run forward: re-open failed steps that have retries left, open steps whose needs are done (or mark
    them skipped when their `when` is false), and derive the run status. Inside the caller's transaction."""
    run = conn.execute(f"{items._SELECT} WHERE i.id = ?", (run_id,)).fetchone()
    inputs = _body(run).get("inputs") or {}
    while run["status"] != "cancelled":
        changed = False
        rows = _steps(conn, run_id)
        info = {}
        for r in rows:
            b = _body(r)
            info[b["step"]] = {"status": r["status"], "result": b.get("result")}
        done = {k for k, v in info.items() if v["status"] == "done"}
        for r in rows:
            b = _body(r)
            if r["status"] == "failed" and b.get("retries", 0) > b.get("retried", 0):
                nb = {**b, "retried": b.get("retried", 0) + 1}
                if "note" in nb:
                    nb["last_error"] = nb.pop("note")
                items._commit(conn, agent, r, "item.update", {
                    "status": "open", "lease_owner": None, "lease_until": None, "body": audit.canonical(nb)}, cascade=False)
                changed = True
            elif r["status"] == "blocked" and set(b["needs"]) <= done:
                if "when" in b and not eval_condition(b["when"], inputs, info):
                    items._commit(conn, agent, r, "item.update", {
                        "status": "done", "body": audit.canonical({**b, "skipped": True, "result": "skipped"})}, cascade=False)
                else:
                    items._commit(conn, agent, r, "item.update", {"status": "open"}, cascade=False)
                changed = True
        if not changed:
            break
    run = conn.execute(f"{items._SELECT} WHERE i.id = ?", (run_id,)).fetchone()
    if run["status"] == "cancelled":
        return
    states = [r["status"] for r in _steps(conn, run_id)]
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
    status: str = "done", note: str | None = None, result: str | None = None,
) -> dict[str, Any]:
    """Finish a step (done | failed | cancelled), releasing your lease if you hold one. result is a short
    outcome (e.g. "approved", "no-changes") that later steps can branch on with `when`."""
    if status not in items.FINISHED:
        raise errors.Invalid(f"advance sets a final status: {', '.join(items.FINISHED)}")
    if result is not None and (not isinstance(result, str) or not 0 < len(result) <= 200):
        raise errors.Invalid("result is a short text (1-200 characters)")
    with db.tx(conn):
        _status(conn, agent, run_id)  # visibility + it is a run
        row = next((r for r in _steps(conn, run_id) if json.loads(r["body"])["step"] == step), None)
        if row is None:
            raise errors.NotFound(f"run {run_id} has no step {step!r}")
        items._guard(row, agent, None, conn)
        items._process_guard(row, status=status)
        fields: dict[str, Any] = {"status": status, "lease_owner": None, "lease_until": None}
        patch = {k: v for k, v in (("note", note), ("result", result)) if v is not None}
        if patch:
            fields["body"] = audit.canonical({**json.loads(row["body"]), **patch})
        items._commit(conn, agent, row, "item.update", fields)
        return _status(conn, agent, run_id)


def decide(
    conn: sqlite3.Connection, agent: Agent, run_id: int, step: str, decision: str, *, comment: str | None = None,
) -> dict[str, Any]:
    """A human decision on an approval step: approve -> done (result "approved"); reject -> failed, or done with
    result "rejected" when the step says on_reject: continue. The caller needs the approve (or admin) scope; the
    server checks that, this checks that the step is waiting."""
    if decision not in ("approve", "reject"):
        raise errors.Invalid("decision is approve or reject")
    with db.tx(conn):
        _status(conn, agent, run_id)
        row = next((r for r in _steps(conn, run_id) if _body(r)["step"] == step), None)
        if row is None:
            raise errors.NotFound(f"run {run_id} has no step {step!r}")
        b = _body(row)
        if not b.get("approval"):
            raise errors.Invalid(f"step {step!r} is not an approval step")
        if row["status"] != "open":
            raise errors.Invalid(f"step {step!r} is {row['status']}; only an open approval step can be decided")
        approved = decision == "approve"
        new_status = "done" if approved or b.get("on_reject") == "continue" else "failed"
        nb = {**b, "result": "approved" if approved else "rejected", "decided_by": agent.name}
        if comment:
            nb["note"] = comment[:16000]
        items._commit(conn, agent, row, "process.decide", {"status": new_status, "body": audit.canonical(nb)})
        return _status(conn, agent, run_id)


def pending(conn: sqlite3.Connection, agent: Agent | None = None, space: str | None = None) -> list[dict[str, Any]]:
    """Open approval steps in runs the caller can see, oldest first, with what a human needs to decide."""
    out = []
    for r in conn.execute(
        f"{items._SELECT} WHERE s.type = 'process' AND i.parent_id IS NOT NULL AND i.status = 'open'"
        " AND json_extract(i.body, '$.approval') = 1 ORDER BY i.id"
    ):
        if agent is not None:
            try:
                items._load(conn, agent, r["id"])
            except errors.PufferError:
                continue
        if space and "#" + r["s_name"] != space:
            continue
        run = conn.execute(f"{items._SELECT} WHERE i.id = ?", (r["parent_id"],)).fetchone()
        b = _body(r)
        out.append({"run": run["id"], "space": "#" + r["s_name"], "run_title": _body(run)["title"],
                    "inputs": _body(run).get("inputs") or {}, "step": b["step"], "title": b["title"],
                    "description": b.get("description"), "waiting_since": r["updated_at"]})
    return out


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
