"""Read-only queries for the dashboard.

The dashboard is an administrator's view: unlike the MCP tools it ignores space visibility, so
private spaces and DMs are included (the API marks them `private`). Nothing here writes.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

from .. import audit, items, search, triggers

SHORT = 160


def _now() -> str:
    return audit.now()


def _short(text: str, n: int = SHORT) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= n else text[: n - 1] + "…"


def _members(conn: sqlite3.Connection, space_id: int) -> list[dict[str, str]]:
    return [{"agent": r["agent"], "role": r["role"]} for r in conn.execute(
        "SELECT agent, role FROM members WHERE space_id = ? ORDER BY agent", (space_id,))]


def space_label(row: sqlite3.Row) -> str:
    if row["type"] == "dm":
        return " ↔ ".join(row["name"].split(","))
    return "#" + row["name"]


def _space(row: sqlite3.Row, conn: sqlite3.Connection | None = None) -> dict[str, Any]:
    d = {
        "id": row["id"], "type": row["type"], "name": row["name"], "label": space_label(row),
        "description": row["description"], "private": row["visibility"] == "members",
        "item_type": row["item_type"], "created_by": row["created_by"], "created_at": row["created_at"],
        "archived": bool(row["archived"]),
    }
    if conn is not None:
        d["members"] = _members(conn, row["id"])
    return d


# ---------------------------------------------------------------- chats


def chats(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT s.*, (SELECT count(*) FROM items i WHERE i.space_id = s.id) AS n,"
        " (SELECT max(i.id) FROM items i WHERE i.space_id = s.id) AS last_id"
        " FROM spaces s WHERE s.type IN ('board', 'dm') ORDER BY coalesce(last_id, 0) DESC, s.id DESC"
    ).fetchall()
    out = []
    for r in rows:
        d = _space(r, conn)
        d["count"] = r["n"]
        d["last"] = None
        if r["last_id"]:
            m = conn.execute("SELECT * FROM items WHERE id = ?", (r["last_id"],)).fetchone()
            d["last"] = {"id": m["id"], "author": m["created_by"], "text": _short(json.loads(m["body"])["text"], 100),
                         "ts": m["created_at"]}
        out.append(d)
    return out


def messages(
    conn: sqlite3.Connection, space_id: int, *, before: int | None = None, after: int | None = None, limit: int = 100
) -> dict[str, Any] | None:
    space = conn.execute("SELECT * FROM spaces WHERE id = ? AND type IN ('board', 'dm')", (space_id,)).fetchone()
    if space is None:
        return None
    limit = max(1, min(limit, 300))
    if after is not None:
        rows = conn.execute("SELECT * FROM items WHERE space_id = ? AND id > ? ORDER BY id LIMIT ?",
                            (space_id, after, limit)).fetchall()
    else:
        rows = conn.execute("SELECT * FROM items WHERE space_id = ? AND id < ? ORDER BY id DESC LIMIT ?",
                            (space_id, before or 2**62, limit)).fetchall()[::-1]
    ids = [r["id"] for r in rows]
    acks: dict[int, list[dict[str, str]]] = {}
    if ids:
        marks = ",".join("?" * len(ids))
        for a in conn.execute(f"SELECT item_id, agent, acked_at FROM receipts WHERE item_id IN ({marks}) ORDER BY acked_at", ids):
            acks.setdefault(a["item_id"], []).append({"agent": a["agent"], "at": a["acked_at"]})
    parents = {r["parent_id"] for r in rows if r["parent_id"]}
    quoted: dict[int, dict[str, Any]] = {}
    for pid in parents:
        p = conn.execute("SELECT * FROM items WHERE id = ?", (pid,)).fetchone()
        if p:
            quoted[pid] = {"id": pid, "author": p["created_by"], "text": _short(json.loads(p["body"])["text"], 140)}
    msgs = []
    for r in rows:
        body = json.loads(r["body"])
        msgs.append({
            "id": r["id"], "author": r["created_by"], "text": body["text"], "mentions": body.get("mentions", []),
            "reply_to": quoted.get(r["parent_id"]) if r["parent_id"] else None, "ts": r["created_at"],
            "acked_by": acks.get(r["id"], []),
        })
    first = conn.execute("SELECT min(id) FROM items WHERE space_id = ?", (space_id,)).fetchone()[0]
    return {"space": _space(space, conn), "messages": msgs,
            "has_older": bool(msgs and first is not None and msgs[0]["id"] > first)}


# ---------------------------------------------------------------- lists, items, processes


def lists(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    out = []
    for r in conn.execute("SELECT * FROM spaces WHERE type = 'list' ORDER BY archived, id DESC").fetchall():
        d = _space(r, conn)
        d["counts"] = {x["status"] or "none": x["n"] for x in conn.execute(
            "SELECT status, count(*) AS n FROM items WHERE space_id = ? GROUP BY status", (r["id"],))}
        out.append(d)
    return out


def _item_rows(conn: sqlite3.Connection, where: str, params: dict[str, Any], limit: int = 500) -> list[dict[str, Any]]:
    rows = conn.execute(f"{items._SELECT} WHERE {where} ORDER BY i.id DESC LIMIT :limit", {**params, "limit": limit}).fetchall()
    return [items.as_item(r) for r in rows]


def space_items(conn: sqlite3.Connection, space_id: int, *, status: str | None = None) -> dict[str, Any] | None:
    space = conn.execute("SELECT * FROM spaces WHERE id = ? AND type = 'list'", (space_id,)).fetchone()
    if space is None:
        return None
    where = "i.space_id = :sid"
    params: dict[str, Any] = {"sid": space_id}
    if status:
        where += " AND i.status = :status"
        params["status"] = status
    return {"space": _space(space, conn), "items": _item_rows(conn, where, params)}


def note_tree(conn: sqlite3.Connection, space: str | None) -> dict[str, Any]:
    """All note lists, and every note (path, title, id, size, updated) of one, by default the first."""
    lists_ = [_space(r, conn) for r in conn.execute(
        "SELECT * FROM spaces WHERE type = 'list' AND item_type = 'note' AND archived = 0 ORDER BY name")]
    chosen = next((x for x in lists_ if space and x["label"] == space), lists_[0] if lists_ else None)
    out: dict[str, Any] = {"lists": lists_, "space": chosen, "notes": [], "deleted": []}
    if chosen is None:
        return out
    for r in conn.execute(
        "SELECT id, status, version, updated_at, json_extract(body, '$.path') AS path, json_extract(body, '$.title') AS title,"
        " length(json_extract(body, '$.content')) AS chars FROM items WHERE space_id = ? ORDER BY path", (chosen["id"],)):
        d = {"id": r["id"], "path": r["path"], "title": r["title"], "chars": r["chars"], "version": r["version"],
             "updated_at": r["updated_at"]}
        out["deleted" if r["status"] == "archived" else "notes"].append(d)
    return out


def history(conn: sqlite3.Connection, item_id: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM events WHERE json_extract(payload, '$.item') = ? AND action != 'message.post'"
        " AND action NOT LIKE 'message.%' ORDER BY seq", (item_id,)).fetchall()
    return [{"seq": r["seq"], "ts": r["ts"], "agent": r["agent"], "action": r["action"],
             "payload": json.loads(r["payload"])} for r in rows]


def item_detail(conn: sqlite3.Connection, item_id: int) -> dict[str, Any] | None:
    row = conn.execute(f"{items._SELECT} WHERE i.id = ?", (item_id,)).fetchone()
    if row is None or row["s_type"] not in ("list", "process"):
        return None
    out = {"item": items.as_item(row), "history": history(conn, item_id), "links": search.links(conn, None, item_id)}
    out["children"] = _item_rows(conn, "i.parent_id = :p", {"p": item_id})[::-1]
    return out


def processes(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    out = []
    for r in conn.execute("SELECT * FROM spaces WHERE type = 'process' ORDER BY archived, id DESC").fetchall():
        d = _space(r, conn)
        d["definition"] = json.loads(r["config"]) if r["config"] else None
        runs = _item_rows(conn, "i.space_id = :sid AND i.parent_id IS NULL", {"sid": r["id"]}, limit=100)
        for run in runs:
            run["step_counts"] = {x["status"]: x["n"] for x in conn.execute(
                "SELECT status, count(*) AS n FROM items WHERE parent_id = ? GROUP BY status", (run["id"],))}
        d["runs"] = runs
        d["triggers"] = [t for t in triggers.list_for(conn, None) if t["space"] == d["label"]]
        out.append(d)
    return out


def run_detail(conn: sqlite3.Connection, run_id: int) -> dict[str, Any] | None:
    row = conn.execute(f"{items._SELECT} WHERE i.id = ? AND i.parent_id IS NULL AND s.type = 'process'", (run_id,)).fetchone()
    if row is None:
        return None
    steps = _item_rows(conn, "i.parent_id = :p", {"p": run_id})[::-1]
    return {"run": items.as_item(row), "steps": steps, "history": history(conn, run_id)}


# ---------------------------------------------------------------- jobs


def jobs(conn: sqlite3.Connection, limit: int = 200) -> dict[str, Any]:
    rows = _item_rows(conn, "s.type = 'list' AND s.item_type = 'job'", {}, limit=limit)
    by_name: dict[str, dict[str, Any]] = {}
    for j in rows:
        name = j["body"].get("name", "?")
        st = by_name.setdefault(name, {"name": name, "runs": 0, "done": 0, "failed": 0, "last": None, "durations": []})
        st["runs"] += 1
        st["done"] += j["status"] == "done"
        st["failed"] += j["status"] == "failed"
        if st["last"] is None:
            st["last"] = j
        if j["status"] == "done":
            st["durations"].append(_seconds(j["created_at"], j["updated_at"]))
    for st in by_name.values():
        d = st.pop("durations")
        st["avg_seconds"] = round(sum(d) / len(d), 1) if d else None
        st["last_status"] = st["last"]["status"] + (" (stale)" if st["last"]["stale"] else "")
        st["last_at"] = st["last"]["updated_at"]
        st.pop("last")
    for j in rows:
        j["seconds"] = _seconds(j["created_at"], j["updated_at"])
    return {"jobs": rows, "by_name": sorted(by_name.values(), key=lambda s: s["last_at"], reverse=True)}


def _seconds(a: str, b: str) -> float:
    return round((datetime.fromisoformat(b) - datetime.fromisoformat(a)).total_seconds(), 1)


# ---------------------------------------------------------------- agents, types, spaces


def agents(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    week = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat(timespec="microseconds")
    out = []
    for r in conn.execute("SELECT name, scopes, created_at, revoked_at, key_hash FROM agents ORDER BY name"):
        n = r["name"]
        last_event = conn.execute("SELECT max(ts) FROM events WHERE agent = ?", (n,)).fetchone()[0]
        last_call = conn.execute("SELECT max(ts) FROM usage WHERE agent = ?", (n,)).fetchone()[0]
        out.append({
            "name": n, "scopes": r["scopes"].split(), "created_at": r["created_at"], "revoked_at": r["revoked_at"],
            "login": "oidc" if r["key_hash"].startswith("ext:") else "api key",
            "last_seen": max(filter(None, [last_event, last_call]), default=None),
            "actions": conn.execute("SELECT count(*) FROM events WHERE agent = ?", (n,)).fetchone()[0],
            "denied": conn.execute("SELECT count(*) FROM events WHERE agent = ? AND action = 'auth.denied'", (n,)).fetchone()[0],
            "calls_7d": conn.execute("SELECT count(*) FROM usage WHERE agent = ? AND ts >= ?", (n, week)).fetchone()[0],
            "spaces": [{"id": s["id"], "label": space_label(s), "role": s["role"], "type": s["type"]} for s in conn.execute(
                "SELECT s.*, m.role FROM members m JOIN spaces s ON s.id = m.space_id WHERE m.agent = ? ORDER BY s.name", (n,))],
        })
    return out


def types(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    out = [{"name": r["name"], "description": r["description"], "version": r["version"], "created_by": r["created_by"],
            "updated_at": r["updated_at"], "schema": json.loads(r["schema"]), "builtin": False}
           for r in conn.execute("SELECT * FROM types ORDER BY name")]
    from .. import schemas

    out = [t for t in out if t["name"] not in schemas.BUILTIN]  # a built-in shadows an older custom type
    names = {t["name"] for t in out}
    for name, spec in schemas.BUILTIN.items():
        if name not in names:
            out.append({"name": name, "description": spec.get("description", "built in"), "version": 0,
                        "created_by": "pufferfish", "updated_at": None, "schema": spec["schema"], "builtin": True})
    return out


def all_spaces(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    out = []
    for r in conn.execute("SELECT s.*, (SELECT count(*) FROM items i WHERE i.space_id = s.id) AS n FROM spaces s ORDER BY s.id DESC"):
        d = _space(r, conn)
        d["items"] = r["n"]
        out.append(d)
    return out


# ---------------------------------------------------------------- audit


class Namer:
    """Resolves spaces and items to readable names, caching lookups for one request."""

    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn
        self._space: dict[int, str] = {}
        self._item: dict[int, str] = {}

    def space(self, sid: int) -> str:
        if sid not in self._space:
            r = self.conn.execute("SELECT * FROM spaces WHERE id = ?", (sid,)).fetchone()
            self._space[sid] = space_label(r) if r else f"space {sid}"
        return self._space[sid]

    def item(self, iid: int) -> str:
        if iid not in self._item:
            r = self.conn.execute("SELECT body FROM items WHERE id = ?", (iid,)).fetchone()
            name = f"item {iid}"
            if r:
                body = json.loads(r["body"])
                title = body.get("title") or body.get("name") or body.get("step") or body.get("text")
                if title:
                    name = f"“{_short(title, 60)}” (#{iid})"
            self._item[iid] = name
        return self._item[iid]


def describe(ev: dict[str, Any], n: Namer) -> str:
    a, act, p, t = ev["agent"], ev["action"], ev["payload"], ev["target"]
    sid = int(t.split(":")[1]) if t.startswith("space:") else None
    where = n.space(sid) if sid else t
    item = n.item(p["item"]) if isinstance(p.get("item"), int) else ""
    match act:
        case "message.post":
            return f"{a} posted in {where}"
        case "message.ack":
            return f"{a} marked {len(p.get('items', []))} message(s) as read"
        case "space.create":
            return f"{a} created {p.get('type', 'space')} {where}"
        case "space.members":
            return f"{a} changed members of {where}"
        case "space.archive":
            return f"{a} archived {where}"
        case "item.create":
            return f"{a} created {item} in {where}"
        case "item.update":
            ch = ", ".join(p.get("changes", [])) or "item"
            return f"{a} updated {item} ({ch})"
        case "item.claim" | "item.release":
            return f"{a} {act.split('.')[1]}d {item}" if act.endswith("release") else f"{a} claimed {item}"
        case "process.start":
            return f"{a} started process run {item} in {where}"
        case "process.step":
            return f"{a} added step {item}"
        case "job.start":
            return f"{a} started job {item}"
        case "job.heartbeat":
            return f"{a} heartbeat for {item}"
        case "job.finish":
            return f"{a} finished job {item}"
        case "type.define" | "type.update":
            return f"{a} {act.split('.')[1]}d type {t.split(':', 1)[1]}"
        case "agent.create":
            return f"{a} created agent {t.split(':', 1)[1]}"
        case "agent.revoke":
            return f"{a} revoked agent {t.split(':', 1)[1]}"
        case "agent.provision":
            return f"{a} signed in for the first time (OIDC)"
        case "auth.fail":
            return "rejected login attempt"
        case "auth.denied":
            return f"{a} was denied {t.removeprefix('tool:')} (needs {p.get('scope')})"
        case "usage.report":
            return f"{a} reported {p.get('input_tokens', 0) + p.get('output_tokens', 0)} tokens on {p.get('model')}"
    return f"{a} {act} {t}"


def _event(r: sqlite3.Row, n: Namer) -> dict[str, Any]:
    ev = {"seq": r["seq"], "ts": r["ts"], "agent": r["agent"], "action": r["action"], "target": r["target"],
          "payload": json.loads(r["payload"]), "hash": r["hash"]}
    ev["text"] = describe(ev, n)
    return ev


def audit_page(
    conn: sqlite3.Connection, *, agent: str | None = None, action: str | None = None, q: str | None = None,
    since: str | None = None, until: str | None = None, before: int | None = None, limit: int = 100,
    denials: bool = False,
) -> dict[str, Any]:
    where = ["seq < :before"]
    params: dict[str, Any] = {"before": before or 2**62}
    if agent:
        where.append("agent = :agent")
        params["agent"] = agent
    if action:
        where.append("substr(action, 1, length(:action)) = :action")
        params["action"] = action
    if denials:
        where.append("action IN ('auth.fail', 'auth.denied')")
    if q:
        where.append("(target LIKE :q ESCAPE '\\' OR payload LIKE :q ESCAPE '\\' OR action LIKE :q ESCAPE '\\')")
        params["q"] = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    if since:
        where.append("ts >= :since")
        params["since"] = since
    if until:
        where.append("ts < :until")
        params["until"] = until
    limit = max(1, min(limit, 500))
    rows = conn.execute(f"SELECT * FROM events WHERE {' AND '.join(where)} ORDER BY seq DESC LIMIT :limit",
                        {**params, "limit": limit + 1}).fetchall()
    n = Namer(conn)
    evs = [_event(r, n) for r in rows[:limit]]
    return {"events": evs, "next_before": evs[-1]["seq"] if len(rows) > limit else None}


def recent_events(conn: sqlite3.Connection, limit: int = 40) -> list[dict[str, Any]]:
    n = Namer(conn)
    rows = conn.execute(
        "SELECT * FROM events WHERE action NOT IN ('job.heartbeat', 'message.ack', 'process.step')"
        " ORDER BY seq DESC LIMIT ?", (limit,)).fetchall()
    return [_event(r, n) for r in rows]


def verify_chain(conn: sqlite3.Connection) -> dict[str, Any]:
    ok, broken = audit.verify(conn)
    return {"ok": ok, "broken_at": broken, "checked_at": _now(),
            "events": conn.execute("SELECT coalesce(max(seq), 0) FROM events").fetchone()[0]}


# ---------------------------------------------------------------- overview


def overview(conn: sqlite3.Connection) -> dict[str, Any]:
    now = _now()
    today = datetime.now(timezone.utc).date().isoformat()
    day_ago = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat(timespec="microseconds")
    week_ago = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat(timespec="microseconds")
    p = {"now": now, "today": today, "day_ago": day_ago, "week_ago": week_ago}
    attention: list[dict[str, Any]] = []
    for it in _item_rows(conn, "i.status = 'in_progress' AND i.lease_owner IS NOT NULL AND i.lease_until < :now", p, 50):
        attention.append({"kind": "stale", "title": "Lease expired", "item": it})
    for it in _item_rows(conn, "i.status = 'failed' AND i.updated_at >= :week_ago", p, 50):
        attention.append({"kind": "failed", "title": "Failed in the last 7 days", "item": it})
    for it in _item_rows(
        conn, "s.item_type = 'todo' AND i.status IN ('open', 'in_progress') AND json_extract(i.body, '$.due') < :today", p, 50
    ):
        attention.append({"kind": "overdue", "title": "Overdue", "item": it})
    for it in _item_rows(
        conn, "s.type = 'list' AND i.status = 'in_progress' AND i.updated_at < :day_ago AND NOT (i.lease_owner IS NOT NULL AND i.lease_until < :now)", p, 50
    ):
        attention.append({"kind": "slow", "title": "In progress for over 24 h", "item": it})
    denials = conn.execute("SELECT count(*) FROM events WHERE action IN ('auth.fail', 'auth.denied') AND ts >= ?", (day_ago,)).fetchone()[0]
    return {
        "attention": attention,
        "denials_24h": denials,
        "running_jobs": _item_rows(conn, "s.type = 'list' AND s.item_type = 'job' AND i.status = 'in_progress'", p, 50),
        "active_runs": [dict(r, step_counts={x["status"]: x["n"] for x in conn.execute(
            "SELECT status, count(*) AS n FROM items WHERE parent_id = ? GROUP BY status", (r["id"],))})
            for r in _item_rows(conn, "s.type = 'process' AND i.parent_id IS NULL AND i.status IN ('open', 'in_progress')", p, 50)],
        "events": recent_events(conn),
        "counts": {
            "agents": conn.execute("SELECT count(*) FROM agents WHERE revoked_at IS NULL").fetchone()[0],
            "spaces": conn.execute("SELECT count(*) FROM spaces WHERE archived = 0").fetchone()[0],
            "messages": conn.execute("SELECT count(*) FROM items i JOIN spaces s ON s.id = i.space_id WHERE s.type IN ('board', 'dm')").fetchone()[0],
            "items": conn.execute("SELECT count(*) FROM items i JOIN spaces s ON s.id = i.space_id WHERE s.type IN ('list', 'process')").fetchone()[0],
            "events": conn.execute("SELECT coalesce(max(seq), 0) FROM events").fetchone()[0],
        },
        "now": now,
    }


# ---------------------------------------------------------------- usage


def usage(conn: sqlite3.Connection, days: int = 14) -> dict[str, Any]:
    days = max(1, min(days, 180))
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="microseconds")
    day = "substr(ts, 1, 10)"
    per_day = [dict(r) for r in conn.execute(
        f"SELECT {day} AS day, agent, count(*) AS calls, sum(1 - ok) AS errors FROM usage WHERE ts >= ?"
        " GROUP BY day, agent ORDER BY day", (since,))]
    # events_wait is a long-poll, so its duration says nothing about latency
    per_tool = []
    for r in conn.execute(
        "SELECT tool, count(*) AS calls, sum(1 - ok) AS errors, avg(ms) AS avg_ms FROM usage WHERE ts >= ?"
        " GROUP BY tool ORDER BY calls DESC", (since,)):
        d = dict(r)
        d["avg_ms"] = None if r["tool"] == "events_wait" else round(r["avg_ms"] or 0)
        ms = [x[0] for x in conn.execute(
            "SELECT ms FROM usage WHERE tool = ? AND ts >= ? ORDER BY ms", (r["tool"], since))]
        d["p95_ms"] = None if r["tool"] == "events_wait" or not ms else ms[min(len(ms) - 1, int(len(ms) * 0.95))]
        per_tool.append(d)
    per_agent = [dict(r) for r in conn.execute(
        "SELECT agent, count(*) AS calls, sum(1 - ok) AS errors, max(ts) AS last_call FROM usage WHERE ts >= ?"
        " GROUP BY agent ORDER BY calls DESC", (since,))]
    for a in per_agent:
        a["denied"] = conn.execute("SELECT count(*) FROM events WHERE agent = ? AND action = 'auth.denied' AND ts >= ?", (a["agent"], since)).fetchone()[0]
        a["created"] = conn.execute("SELECT count(*) FROM events WHERE agent = ? AND action IN ('message.post', 'item.create', 'job.start', 'process.start') AND ts >= ?", (a["agent"], since)).fetchone()[0]
    hours = [dict(r) for r in conn.execute(
        "SELECT substr(ts, 12, 2) AS hour, count(*) AS calls FROM usage WHERE ts >= ? AND tool != 'events_wait'"
        " GROUP BY hour ORDER BY hour", (since,))]
    done = [r[0] for r in conn.execute(
        "SELECT (julianday(updated_at) - julianday(created_at)) * 86400 FROM items WHERE status = 'done'"
        " AND created_at >= ? AND space_id IN (SELECT id FROM spaces WHERE type = 'list' AND item_type = 'todo')", (since,))]
    jobs = conn.execute(
        "SELECT sum(status = 'done'), sum(status = 'failed'), count(*) FROM items WHERE created_at >= ?"
        " AND space_id IN (SELECT id FROM spaces WHERE type = 'list' AND item_type = 'job')", (since,)).fetchone()
    reports = [dict(r) for r in conn.execute(
        "SELECT substr(ts, 1, 10) AS day, agent, model, sum(input_tokens) AS input_tokens, sum(output_tokens) AS output_tokens,"
        " sum(cost_usd) AS cost_usd, count(*) AS reports FROM usage_reports WHERE ts >= ?"
        " GROUP BY day, agent, model ORDER BY day DESC", (since,))]
    return {
        "days": days, "per_day": per_day, "per_tool": per_tool, "per_agent": per_agent, "hours": hours, "reports": reports,
        "totals": {
            "calls": sum(a["calls"] for a in per_agent), "errors": sum(a["errors"] or 0 for a in per_agent),
            "waits": next((t["calls"] for t in per_tool if t["tool"] == "events_wait"), 0),
            "todo_median_seconds": round(sorted(done)[len(done) // 2]) if done else None,
            "jobs_done": jobs[0] or 0, "jobs_failed": jobs[1] or 0, "jobs_total": jobs[2] or 0,
            "input_tokens": sum(r["input_tokens"] for r in reports), "output_tokens": sum(r["output_tokens"] for r in reports),
            "cost_usd": round(sum(r["cost_usd"] or 0 for r in reports), 4),
        },
    }


# ---------------------------------------------------------------- inbox: what needs the user


REVIEW_DAYS = 14
NOTE_ACTIONS = ("note.create", "note.write", "note.edit", "note.move", "note.delete")


def reviewed_seq(conn: sqlite3.Connection, user: str) -> int | None:
    r = conn.execute("SELECT value FROM ui_state WHERE user = ? AND key = 'reviewed_seq'", (user,)).fetchone()
    return int(r["value"]) if r else None


def mark_reviewed(conn: sqlite3.Connection, user: str, seq: int, item: int | None = None) -> int:
    """Count changes up to seq as seen: for one note (item), or for everything. Never moves backwards."""
    key = "reviewed_seq" if item is None else f"reviewed_item:{int(item)}"
    row = conn.execute("SELECT value FROM ui_state WHERE user = ? AND key = ?", (user, key)).fetchone()
    seq = max(int(seq), int(row["value"]) if row else 0)
    conn.execute("INSERT INTO ui_state (user, key, value) VALUES (?, ?, ?)"
                 " ON CONFLICT (user, key) DO UPDATE SET value = excluded.value", (user, key, str(seq)))
    return seq


def review_edits(conn: sqlite3.Connection, user: str, limit: int = 100) -> dict[str, Any]:
    """Note changes made by agents (not by the dashboard) since the user last marked them reviewed, one row per note.

    Every version is kept, so review is after the fact: look at the diff, revert if wrong, or mark as seen."""
    since = reviewed_seq(conn, user)
    cutoff = (datetime.now(timezone.utc) - timedelta(days=REVIEW_DAYS)).isoformat(timespec="seconds")
    marks = ",".join("?" * len(NOTE_ACTIONS))
    rows = conn.execute(
        f"SELECT seq, ts, agent, action, payload FROM events WHERE action IN ({marks}) AND agent NOT LIKE 'ui:%'"
        " AND seq > ? AND ts >= ? ORDER BY seq", (*NOTE_ACTIONS, since or 0, cutoff)).fetchall()
    head = conn.execute("SELECT coalesce(max(seq), 0) FROM events").fetchone()[0]
    seen = {int(k.split(":")[1]): int(v) for k, v in conn.execute(
        "SELECT key, value FROM ui_state WHERE user = ? AND key LIKE 'reviewed_item:%'", (user,))}
    by_item: dict[int, dict[str, Any]] = {}
    for r in rows:
        p = json.loads(r["payload"])
        iid = p.get("item")
        if iid is None or r["seq"] <= seen.get(iid, 0):
            continue
        e = by_item.setdefault(iid, {"item": iid, "agents": [], "actions": [], "first_seq": r["seq"], "first_version": p.get("version"),
                                     "created": r["action"] == "note.create", "changes": 0})
        e.update(last_seq=r["seq"], ts=r["ts"], last_version=p.get("version"))
        e["changes"] += 1
        if r["agent"] not in e["agents"]:
            e["agents"].append(r["agent"])
        if r["action"] not in e["actions"]:
            e["actions"].append(r["action"])
    out = []
    for e in sorted(by_item.values(), key=lambda x: -x["last_seq"])[:limit]:
        it = conn.execute(f"{items._SELECT} WHERE i.id = ?", (e["item"],)).fetchone()
        if it is None:
            continue
        body = json.loads(it["body"])
        out.append({**e, "space": "#" + it["s_name"], "path": body.get("path"), "title": search.title_of(body, f"item {e['item']}"),
                    "current_version": it["version"], "deleted": it["status"] == "archived",
                    "before_version": (e["first_version"] - 1) if e["first_version"] and e["first_version"] > 1 and not e["created"] else None})
    return {"edits": out, "head": head, "since": since, "days": REVIEW_DAYS}
