"""Remote agent sessions: started from the dashboard, run by a runner on a device, observed live.

Server side only coordinates. A runner (its own agent key) registers a device with an allowlist of
profiles, claims queued sessions for that device and streams events back. The dashboard picks a profile,
never a command. Events are stored outside the audit chain; the chain records starts, finishes, cancels
and approvals.
"""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import timedelta
from typing import Any

from . import audit, db, errors, items
from .auth import Agent

RUNTIMES = ("claude", "hermes")
KINDS = ("user_message", "assistant_message", "thinking", "tool_call", "tool_result", "subagent_start",
         "subagent_end", "approval", "status", "error")
FINISHED = items.FINISHED
ACTIVE = ("queued", "running", "waiting_approval")
ONLINE_SECONDS = 90
HOOK_IDLE_SECONDS = 900
KEEP_DAYS = 30
MAX_TEXT = 4000
MAX_PAYLOAD = 16_000
MAX_BATCH = 200
PLACEHOLDER = "(started in a terminal)"
NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
SECRET = re.compile(r"(pf_[A-Za-z0-9_-]{8,}|sk-[A-Za-z0-9_-]{16,}|Bearer\s+[A-Za-z0-9._~+/=-]{16,}|"
                    r"(?i:(?:api[_-]?key|token|secret|password)[\"']?\s*[:=]\s*[\"']?)[^\s\"',]{6,})")


def _now() -> str:
    return items.utcnow().isoformat(timespec="microseconds")


def _plus(seconds: int) -> str:
    return (items.utcnow() + timedelta(seconds=seconds)).isoformat(timespec="microseconds")


def redact(value: Any) -> Any:
    """Truncate long strings and blank out anything that looks like a credential."""
    if isinstance(value, str):
        value = SECRET.sub("[redacted]", value)
        return value if len(value) <= MAX_TEXT else value[:MAX_TEXT] + f"… [{len(value) - MAX_TEXT} more characters]"
    if isinstance(value, dict):
        return {str(k): redact(v) for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v) for v in value[:100]]
    return value


def _payload(value: Any) -> str:
    text = audit.canonical(redact(value if isinstance(value, dict) else {"value": value}))
    if len(text) > MAX_PAYLOAD:
        text = audit.canonical({"truncated": True, "text": text[:MAX_PAYLOAD]})
    return text


def _stale(r: sqlite3.Row) -> bool:
    if r["status"] not in ("running", "waiting_approval"):
        return False
    if r["lease_until"]:
        return r["lease_until"] < _now()
    return r["updated_at"] < _plus(-HOOK_IDLE_SECONDS)


def _session(r: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": r["id"], "runtime": r["runtime"], "device": r["device"], "profile": r["profile"],
        "prompt": r["prompt"], "cwd": r["cwd"], "status": r["status"], "origin": r["origin"],
        "created_by": r["created_by"], "created_at": r["created_at"], "updated_at": r["updated_at"],
        "finished_at": r["finished_at"], "external_id": r["external_id"],
        "cancel_requested": bool(r["cancel_requested"]), "stale": _stale(r),
        "result": json.loads(r["result"]) if r["result"] else None,
    }


def _load(conn: sqlite3.Connection, session_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
    if row is None:
        raise errors.NotFound(f"no session {session_id}")
    return row


def _owned(conn: sqlite3.Connection, agent: Agent, session_id: int) -> sqlite3.Row:
    """A session this runner may write to: its device is registered by the caller."""
    row = _load(conn, session_id)
    dev = conn.execute("SELECT registered_by FROM devices WHERE name = ?", (row["device"],)).fetchone()
    if dev is None or dev["registered_by"] != agent.name:
        raise errors.Forbidden(f"session {session_id} runs on device {row['device']}, which is not yours")
    return row


def _touch(conn: sqlite3.Connection, session_id: int, **fields: Any) -> None:
    fields["updated_at"] = _now()
    sets = ", ".join(f"{k} = ?" for k in fields)
    conn.execute(f"UPDATE sessions SET {sets} WHERE id = ?", (*fields.values(), session_id))


# ---------------------------------------------------------------- devices

def register_device(conn: sqlite3.Connection, agent: Agent, name: str, runtimes: list[str],
                    profiles: list[str]) -> dict[str, Any]:
    if not NAME.match(name):
        raise errors.Invalid("device names are lowercase letters, digits, '.', '_' or '-'")
    bad = [r for r in runtimes if r not in RUNTIMES]
    if bad or not runtimes:
        raise errors.Invalid(f"runtimes must be a non-empty list of: {', '.join(RUNTIMES)}")
    if not profiles or any(not NAME.match(p) for p in profiles):
        raise errors.Invalid("profiles must be a non-empty list of names like 'readonly' or 'repo-edit'")
    with db.tx(conn):
        row = conn.execute("SELECT registered_by FROM devices WHERE name = ?", (name,)).fetchone()
        if row is not None and row["registered_by"] != agent.name:
            raise errors.Conflict(f"device {name} belongs to {row['registered_by']}")
        conn.execute(
            "INSERT INTO devices (name, runtimes, profiles, registered_by, last_seen) VALUES (?, ?, ?, ?, ?)"
            " ON CONFLICT(name) DO UPDATE SET runtimes = excluded.runtimes, profiles = excluded.profiles,"
            " last_seen = excluded.last_seen",
            (name, json.dumps(sorted(set(runtimes))), json.dumps(sorted(set(profiles))), agent.name, _now()))
        if row is None:
            audit.record(conn, agent=agent.name, action="device.register", target=f"device:{name}",
                         payload={"runtimes": runtimes, "profiles": profiles})
        cutoff = _plus(-KEEP_DAYS * 86400)
        conn.execute("DELETE FROM session_events WHERE session_id IN"
                     " (SELECT id FROM sessions WHERE finished_at IS NOT NULL AND finished_at < ?)", (cutoff,))
    return devices(conn, name=name)[0]


def devices(conn: sqlite3.Connection, *, name: str | None = None) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT * FROM devices" + (" WHERE name = ?" if name else "") + " ORDER BY name",
                        (name,) if name else ()).fetchall()
    cutoff = _plus(-ONLINE_SECONDS)
    out = []
    for r in rows:
        busy = conn.execute("SELECT count(*) FROM sessions WHERE device = ? AND status IN ('running','waiting_approval')",
                            (r["name"],)).fetchone()[0]
        out.append({"name": r["name"], "runtimes": json.loads(r["runtimes"]), "profiles": json.loads(r["profiles"]),
                    "registered_by": r["registered_by"], "last_seen": r["last_seen"], "online": r["last_seen"] >= cutoff,
                    "running": busy})
    return out


def _seen(conn: sqlite3.Connection, device: str) -> None:
    conn.execute("UPDATE devices SET last_seen = ? WHERE name = ?", (_now(), device))


# ---------------------------------------------------------------- dashboard side

def create(conn: sqlite3.Connection, actor: Agent, *, runtime: str, device: str, profile: str, prompt: str,
           cwd: str | None = None) -> dict[str, Any]:
    prompt = (prompt or "").strip()
    if not prompt:
        raise errors.Invalid("write a prompt")
    if len(prompt) > 20_000:
        raise errors.Invalid("the prompt is too long (20000 characters at most)")
    dev = conn.execute("SELECT * FROM devices WHERE name = ?", (device,)).fetchone()
    if dev is None:
        raise errors.NotFound(f"no device {device}")
    if runtime not in json.loads(dev["runtimes"]):
        raise errors.Invalid(f"{device} does not offer {runtime}")
    if profile not in json.loads(dev["profiles"]):
        raise errors.Invalid(f"{device} has no profile {profile}; it offers {', '.join(json.loads(dev['profiles']))}")
    if cwd is not None and (len(cwd) > 300 or "\0" in cwd):
        raise errors.Invalid("invalid working directory")
    with db.tx(conn):
        now = _now()
        cur = conn.execute(
            "INSERT INTO sessions (runtime, device, profile, prompt, cwd, status, origin, created_by, created_at,"
            " updated_at) VALUES (?, ?, ?, ?, ?, 'queued', 'dashboard', ?, ?, ?)",
            (runtime, device, profile, prompt, cwd or None, actor.name, now, now))
        sid = cur.lastrowid
        audit.record(conn, agent=actor.name, action="session.create", target=f"session:{sid}",
                     payload={"runtime": runtime, "device": device, "profile": profile,
                              "prompt": redact(prompt[:200])})
        _event(conn, sid, "user_message", {"text": prompt}, None, actor.name)
    return _session(_load(conn, sid))


def cancel(conn: sqlite3.Connection, actor: Agent, session_id: int) -> dict[str, Any]:
    with db.tx(conn):
        row = _load(conn, session_id)
        if row["status"] in FINISHED:
            raise errors.Invalid(f"session {session_id} is already {row['status']}")
        if row["status"] == "queued":
            _touch(conn, session_id, status="cancelled", finished_at=_now())
            _event(conn, session_id, "status", {"status": "cancelled"}, None, actor.name)
        else:
            _touch(conn, session_id, cancel_requested=1)
            conn.execute("UPDATE session_approvals SET status = 'denied', decided_by = ?, decided_at = ?,"
                         " reason = 'session cancelled' WHERE session_id = ? AND status = 'pending'",
                         (actor.name, _now(), session_id))
        audit.record(conn, agent=actor.name, action="session.cancel", target=f"session:{session_id}", payload={})
    return _session(_load(conn, session_id))


def message(conn: sqlite3.Connection, actor: Agent, session_id: int, text: str) -> dict[str, Any]:
    text = (text or "").strip()
    if not text:
        raise errors.Invalid("write a message")
    if len(text) > 20_000:
        raise errors.Invalid("the message is too long")
    with db.tx(conn):
        row = _load(conn, session_id)
        if row["origin"] != "dashboard":
            raise errors.Invalid("only sessions started from the dashboard take follow-up messages")
        requeue = row["status"] in FINISHED
        if requeue and not row["external_id"]:
            raise errors.Invalid(f"session {session_id} is already {row['status']} and cannot be resumed")
        conn.execute("INSERT INTO session_messages (session_id, text, created_by, created_at) VALUES (?, ?, ?, ?)",
                     (session_id, text, actor.name, _now()))
        _event(conn, session_id, "user_message", {"text": text}, None, actor.name)
        if requeue:  # a finished session is resumed by the runner with the runtime's own session id
            _touch(conn, session_id, status="queued", finished_at=None, cancel_requested=0, result=None)
        else:
            _touch(conn, session_id)
        audit.record(conn, agent=actor.name, action="session.message", target=f"session:{session_id}", payload={})
    return _session(_load(conn, session_id))


def decide(conn: sqlite3.Connection, actor: Agent, approval_id: int, allow: bool,
           reason: str | None = None) -> dict[str, Any]:
    with db.tx(conn):
        ap = conn.execute("SELECT * FROM session_approvals WHERE id = ?", (approval_id,)).fetchone()
        if ap is None:
            raise errors.NotFound(f"no approval {approval_id}")
        if ap["status"] != "pending":
            raise errors.Conflict(f"approval {approval_id} is already {ap['status']}")
        status = "approved" if allow else "denied"
        conn.execute("UPDATE session_approvals SET status = ?, decided_by = ?, decided_at = ?, reason = ? WHERE id = ?",
                     (status, actor.name, _now(), (reason or "")[:500] or None, approval_id))
        sess = _load(conn, ap["session_id"])
        if sess["status"] == "waiting_approval":
            _touch(conn, sess["id"], status="running")
        _event(conn, sess["id"], "approval", {"approval": approval_id, "tool": ap["tool"], "decision": status,
                                              "by": actor.name, "reason": reason}, None, actor.name)
        audit.record(conn, agent=actor.name, action="session.approval.decide", target=f"session:{sess['id']}",
                     payload={"approval": approval_id, "tool": ap["tool"], "decision": status})
    return approval(conn, approval_id)


def approval(conn: sqlite3.Connection, approval_id: int) -> dict[str, Any]:
    r = conn.execute("SELECT * FROM session_approvals WHERE id = ?", (approval_id,)).fetchone()
    if r is None:
        raise errors.NotFound(f"no approval {approval_id}")
    return _approval(r)


def _approval(r: sqlite3.Row) -> dict[str, Any]:
    return {"id": r["id"], "session_id": r["session_id"], "tool": r["tool"], "input": json.loads(r["input"]),
            "status": r["status"], "requested_at": r["requested_at"], "decided_by": r["decided_by"],
            "decided_at": r["decided_at"], "reason": r["reason"]}


def pending_approvals(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    return [_approval(r) for r in conn.execute(
        "SELECT a.* FROM session_approvals a JOIN sessions s ON s.id = a.session_id"
        " WHERE a.status = 'pending' AND s.status = 'waiting_approval' ORDER BY a.id")]


def list_sessions(conn: sqlite3.Connection, *, device: str | None = None, status: str | None = None,
                  limit: int = 100) -> list[dict[str, Any]]:
    q, args = "SELECT * FROM sessions WHERE 1=1", []
    if device:
        q += " AND device = ?"; args.append(device)  # noqa: E702
    if status:
        q += " AND status = ?"; args.append(status)  # noqa: E702
    rows = conn.execute(q + " ORDER BY id DESC LIMIT ?", (*args, max(1, min(limit, 500)))).fetchall()
    out = []
    for r in rows:
        s = _session(r)
        last = conn.execute("SELECT kind, payload FROM session_events WHERE session_id = ? AND kind != 'status'"
                            " ORDER BY seq DESC LIMIT 1", (r["id"],)).fetchone()
        s["last"] = {"kind": last["kind"], "payload": json.loads(last["payload"])} if last else None
        s["events"] = conn.execute("SELECT count(*) FROM session_events WHERE session_id = ?", (r["id"],)).fetchone()[0]
        s["subagents"] = conn.execute("SELECT count(*) FROM session_events WHERE session_id = ? AND kind = 'subagent_start'",
                                      (r["id"],)).fetchone()[0]
        s["tool_calls"] = conn.execute("SELECT count(*) FROM session_events WHERE session_id = ? AND kind = 'tool_call'",
                                       (r["id"],)).fetchone()[0]
        out.append(s)
    return out


def get(conn: sqlite3.Connection, session_id: int, *, after_seq: int = 0, limit: int = 500) -> dict[str, Any]:
    s = _session(_load(conn, session_id))
    rows = conn.execute("SELECT * FROM session_events WHERE session_id = ? AND seq > ? ORDER BY seq LIMIT ?",
                        (session_id, after_seq, max(1, min(limit, 2000)))).fetchall()
    s["events"] = [event_dict(r) for r in rows]
    s["approvals"] = [_approval(r) for r in conn.execute(
        "SELECT * FROM session_approvals WHERE session_id = ? AND status = 'pending'", (session_id,))]
    return s


def event_dict(r: sqlite3.Row) -> dict[str, Any]:
    return {"seq": r["seq"], "ts": r["ts"], "kind": r["kind"], "parent_seq": r["parent_seq"], "agent": r["agent"],
            "payload": json.loads(r["payload"])}


# ---------------------------------------------------------------- runner side

def _event(conn: sqlite3.Connection, session_id: int, kind: str, payload: Any, parent_seq: int | None,
           agent: str | None) -> int:
    if kind not in KINDS:
        raise errors.Invalid(f"event kind must be one of: {', '.join(KINDS)}")
    seq = conn.execute("SELECT coalesce(max(seq), 0) + 1 FROM session_events WHERE session_id = ?",
                       (session_id,)).fetchone()[0]
    conn.execute("INSERT INTO session_events (session_id, seq, ts, kind, parent_seq, agent, payload)"
                 " VALUES (?, ?, ?, ?, ?, ?, ?)",
                 (session_id, seq, _now(), kind, parent_seq, (agent or "")[:80] or None, _payload(payload)))
    return seq


def claim(conn: sqlite3.Connection, agent: Agent, device: str, *, ttl_seconds: int = 120) -> dict[str, Any] | None:
    """Take the oldest queued session for `device` (which must be registered by the caller)."""
    if not items.MIN_TTL <= ttl_seconds <= items.MAX_TTL:
        raise errors.Invalid(f"ttl_seconds must be between {items.MIN_TTL} and {items.MAX_TTL}")
    with db.tx(conn):
        dev = conn.execute("SELECT * FROM devices WHERE name = ?", (device,)).fetchone()
        if dev is None or dev["registered_by"] != agent.name:
            raise errors.Forbidden(f"register device {device} first (device_register)")
        _seen(conn, device)
        row = conn.execute("SELECT * FROM sessions WHERE device = ? AND status = 'queued' AND origin = 'dashboard'"
                           " ORDER BY id LIMIT 1", (device,)).fetchone()
        if row is None:
            return None
        _touch(conn, row["id"], status="running", lease_owner=agent.name, lease_until=_plus(ttl_seconds))
        _event(conn, row["id"], "status", {"status": "running"}, None, agent.name)
        msgs = [m["text"] for m in conn.execute(
            "SELECT text FROM session_messages WHERE session_id = ? AND delivered = 0 ORDER BY id", (row["id"],))]
        conn.execute("UPDATE session_messages SET delivered = 1 WHERE session_id = ?", (row["id"],))
        audit.record(conn, agent=agent.name, action="session.start", target=f"session:{row['id']}",
                     payload={"device": device, "runtime": row["runtime"], "profile": row["profile"]})
    return {**_session(_load(conn, row["id"])), "messages": msgs}


def add_events(conn: sqlite3.Connection, agent: Agent, session_id: int, events: list[dict[str, Any]], *,
               external_id: str | None = None) -> dict[str, Any]:
    """Append events (kind, payload, optional parent_seq and agent). Returns the new seq numbers."""
    if not events or len(events) > MAX_BATCH:
        raise errors.Invalid(f"send between 1 and {MAX_BATCH} events")
    with db.tx(conn):
        row = _owned(conn, agent, session_id)
        if row["status"] in FINISHED:
            raise errors.Invalid(f"session {session_id} is already {row['status']}")
        seqs = []
        for e in events:
            if not isinstance(e, dict):
                raise errors.Invalid("each event is an object with kind and payload")
            seqs.append(_event(conn, session_id, str(e.get("kind")), e.get("payload", {}), e.get("parent_seq"),
                               e.get("agent")))
        fields: dict[str, Any] = {}
        if external_id:
            fields["external_id"] = external_id[:200]
        _touch(conn, session_id, **fields)
        _seen(conn, row["device"])
    return {"seqs": seqs}


def heartbeat(conn: sqlite3.Connection, agent: Agent, session_id: int, *, ttl_seconds: int = 120) -> dict[str, Any]:
    """Renew the lease. Returns what the dashboard wants: cancel, and follow-up messages not yet delivered."""
    if not items.MIN_TTL <= ttl_seconds <= items.MAX_TTL:
        raise errors.Invalid(f"ttl_seconds must be between {items.MIN_TTL} and {items.MAX_TTL}")
    with db.tx(conn):
        row = _owned(conn, agent, session_id)
        if row["status"] in FINISHED:
            return {"cancel": True, "messages": [], "status": row["status"]}
        _touch(conn, session_id, lease_owner=agent.name, lease_until=_plus(ttl_seconds))
        _seen(conn, row["device"])
        msgs = [{"id": m["id"], "text": m["text"]} for m in conn.execute(
            "SELECT id, text FROM session_messages WHERE session_id = ? AND delivered = 0 ORDER BY id", (session_id,))]
        if msgs:
            conn.execute("UPDATE session_messages SET delivered = 1 WHERE session_id = ?", (session_id,))
    return {"cancel": bool(row["cancel_requested"]), "messages": msgs, "status": row["status"]}


def finish(conn: sqlite3.Connection, agent: Agent, session_id: int, *, status: str = "done",
           result: dict[str, Any] | None = None) -> dict[str, Any]:
    if status not in FINISHED:
        raise errors.Invalid(f"status must be one of: {', '.join(FINISHED)}")
    with db.tx(conn):
        row = _owned(conn, agent, session_id)
        if row["status"] in FINISHED:
            return _session(row)
        if row["cancel_requested"] and status == "done":
            status = "cancelled"
        _touch(conn, session_id, status=status, finished_at=_now(), lease_until=None, lease_owner=None,
               result=_payload(result or {}))
        _event(conn, session_id, "status", {"status": status}, None, agent.name)
        conn.execute("UPDATE session_approvals SET status = 'denied', reason = 'session ended' WHERE session_id = ?"
                     " AND status = 'pending'", (session_id,))
        audit.record(conn, agent=agent.name, action="session.finish", target=f"session:{session_id}",
                     payload={"status": status})
    return _session(_load(conn, session_id))


def request_approval(conn: sqlite3.Connection, agent: Agent, session_id: int, tool: str,
                     tool_input: dict[str, Any] | None = None) -> dict[str, Any]:
    with db.tx(conn):
        row = _owned(conn, agent, session_id)
        if row["status"] in FINISHED:
            raise errors.Invalid(f"session {session_id} is already {row['status']}")
        cur = conn.execute("INSERT INTO session_approvals (session_id, tool, input, requested_at) VALUES (?, ?, ?, ?)",
                           (session_id, tool[:200], _payload(tool_input or {}), _now()))
        _touch(conn, session_id, status="waiting_approval")
        _event(conn, session_id, "approval", {"approval": cur.lastrowid, "tool": tool[:200], "decision": "pending",
                                              "input": tool_input or {}}, None, agent.name)
        audit.record(conn, agent=agent.name, action="session.approval.request", target=f"session:{session_id}",
                     payload={"approval": cur.lastrowid, "tool": tool[:200]})
    return approval(conn, cur.lastrowid)


def approval_status(conn: sqlite3.Connection, agent: Agent, approval_id: int) -> dict[str, Any]:
    ap = approval(conn, approval_id)
    _owned(conn, agent, ap["session_id"])
    return ap


# ---------------------------------------------------------------- terminal-started sessions (hooks)

def report(conn: sqlite3.Connection, agent: Agent, *, device: str, runtime: str, external_id: str,
           events: list[dict[str, Any]], cwd: str | None = None, prompt: str | None = None,
           status: str | None = None) -> dict[str, Any]:
    """Show a session that was started in a terminal: find or create it by (device, runtime, external_id)."""
    if runtime not in RUNTIMES:
        raise errors.Invalid(f"runtime must be one of: {', '.join(RUNTIMES)}")
    if not external_id or len(external_id) > 200:
        raise errors.Invalid("external_id is the runtime's own session id")
    if status is not None and status not in FINISHED:
        raise errors.Invalid(f"status, when given, must be one of: {', '.join(FINISHED)}")
    if len(events) > MAX_BATCH:
        raise errors.Invalid(f"send at most {MAX_BATCH} events")
    with db.tx(conn):
        dev = conn.execute("SELECT * FROM devices WHERE name = ?", (device,)).fetchone()
        if dev is None or dev["registered_by"] != agent.name:
            raise errors.Forbidden(f"register device {device} first (device_register)")
        row = conn.execute("SELECT * FROM sessions WHERE device = ? AND runtime = ? AND external_id = ?",
                           (device, runtime, external_id)).fetchone()
        if row is None:
            now = _now()
            cur = conn.execute(
                "INSERT INTO sessions (runtime, device, profile, prompt, cwd, status, origin, created_by, created_at,"
                " updated_at, external_id) VALUES (?, ?, 'terminal', ?, ?, 'running', 'hook', ?, ?, ?, ?)",
                (runtime, device, (prompt or PLACEHOLDER)[:20_000], cwd, agent.name, now, now, external_id))
            sid = cur.lastrowid
            audit.record(conn, agent=agent.name, action="session.start", target=f"session:{sid}",
                         payload={"device": device, "runtime": runtime, "origin": "hook"})
            row = _load(conn, sid)
        sid = row["id"]
        if prompt and row["prompt"] == PLACEHOLDER:  # the first spooled event is SessionStart, the prompt comes later
            _touch(conn, sid, prompt=prompt[:20_000])
        if row["status"] in FINISHED:
            if not events:
                return {**_session(row), "seqs": []}
            _touch(conn, sid, status="running", finished_at=None)  # a resumed session
        seqs = []
        for e in events:
            if not isinstance(e, dict):
                raise errors.Invalid("each event is an object with kind and payload")
            seqs.append(_event(conn, sid, str(e.get("kind")), e.get("payload", {}), e.get("parent_seq"), e.get("agent")))
        _touch(conn, sid)
        _seen(conn, device)
        if status:
            _touch(conn, sid, status=status, finished_at=_now())
            _event(conn, sid, "status", {"status": status}, None, agent.name)
            audit.record(conn, agent=agent.name, action="session.finish", target=f"session:{sid}",
                         payload={"status": status})
    return {**_session(_load(conn, sid)), "seqs": seqs}
