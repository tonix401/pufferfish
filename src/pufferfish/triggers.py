"""Triggers: start process runs on a schedule, from a webhook, or when something happens in a space.

A trigger belongs to a process space and acts with the authority of the agent that created it (checked again
every time it fires; a revoked agent or lost write access disables it). Runs are started with an idempotency key
per firing slot, so a crash, a retry or two ticks never start the same slot twice.

  schedule  {"cron": "0 7 * * *", "tz": "Europe/Berlin"}  or  {"every_seconds": 3600}.  A slot that was missed
            (server down) fires once on the next tick; there is no catch-up of every missed slot.
  webhook   {"min_interval_seconds": 5}.  POST /hooks/<id> with the token (shown once at creation) as a bearer
            token or X-Pufferfish-Token. The JSON body becomes the run input `payload`.
  event     {"space": "#inbox", "actions": ["item.create"], "ignore_agents": ["me"]}.  Fires for each matching audit
            event after the trigger was created, with inputs {item, action, agent, seq}. The agent that created the
            trigger is ignored by default, so a process cannot start itself by writing to the space it watches.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import secrets
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import audit, db, errors, processes, spaces
from .auth import NAME_RE, Agent

log = logging.getLogger("pufferfish.triggers")

KINDS = ("schedule", "webhook", "event")
MIN_EVERY = 60
MAX_BODY = 64 * 1024
DEFAULT_EVENT_ACTIONS = ["item.create", "message.post", "note.create"]
TICK_SECONDS = 15
BATCH = 200


# ---------------------------------------------------------------- cron

def _field(spec: str, lo: int, hi: int, name: str) -> set[int]:
    out: set[int] = set()
    for part in spec.split(","):
        step = 1
        if "/" in part:
            part, s = part.split("/", 1)
            if not s.isdigit() or int(s) < 1:
                raise errors.Invalid(f"cron {name}: bad step {s!r}")
            step = int(s)
        if part in ("*", ""):
            a, b = lo, hi
        elif "-" in part:
            x, y = part.split("-", 1)
            if not (x.isdigit() and y.isdigit()):
                raise errors.Invalid(f"cron {name}: bad range {part!r}")
            a, b = int(x), int(y)
        elif part.isdigit():
            a = int(part)
            b = hi if step > 1 else a
        else:
            raise errors.Invalid(f"cron {name}: cannot read {part!r}")
        if not (lo <= a <= hi and lo <= b <= hi and a <= b):
            raise errors.Invalid(f"cron {name}: {part!r} is outside {lo}-{hi}")
        out |= set(range(a, b + 1, step))
    return out


class Cron:
    """Five fields: minute hour day-of-month month day-of-week (0 or 7 = Sunday). Like cron, a day matches when the
    day-of-month OR the day-of-week matches if both are restricted."""

    def __init__(self, spec: str) -> None:
        parts = spec.split()
        if len(parts) != 5:
            raise errors.Invalid("cron needs five fields: minute hour day-of-month month day-of-week")
        self.minutes = sorted(_field(parts[0], 0, 59, "minute"))
        self.hours = sorted(_field(parts[1], 0, 23, "hour"))
        self.dom = _field(parts[2], 1, 31, "day-of-month")
        self.months = _field(parts[3], 1, 12, "month")
        self.dow = {d % 7 for d in _field(parts[4], 0, 7, "day-of-week")}
        self.dom_any, self.dow_any = parts[2] == "*", parts[4] == "*"

    def _day_ok(self, d: datetime) -> bool:
        if d.month not in self.months:
            return False
        dom, dow = d.day in self.dom, (d.isoweekday() % 7) in self.dow
        if self.dom_any and self.dow_any:
            return True
        if self.dom_any:
            return dow
        if self.dow_any:
            return dom
        return dom or dow

    def next_after(self, after: datetime) -> datetime:
        """The first matching minute strictly after `after` (an aware datetime), in its own time zone."""
        start = after.replace(second=0, microsecond=0)
        for offset in range(0, 366 * 5):
            day = (start + timedelta(days=offset)).replace(hour=0, minute=0)
            if not self._day_ok(day):
                continue
            for h in self.hours:
                for m in self.minutes:
                    cand = day.replace(hour=h, minute=m)
                    if cand > after:
                        return cand
        raise errors.Invalid("this cron expression never fires")


def _tz(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as e:
        raise errors.Invalid(f"unknown time zone {name!r} (e.g. Europe/Berlin, UTC)") from e


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def next_due(config: dict[str, Any], after: datetime) -> datetime:
    if "every_seconds" in config:
        return after + timedelta(seconds=config["every_seconds"])
    tz = _tz(config.get("tz", "UTC"))
    return Cron(config["cron"]).next_after(after.astimezone(tz)).astimezone(timezone.utc)


# ---------------------------------------------------------------- definition

def _check_config(conn: sqlite3.Connection, kind: str, config: Any, srow: sqlite3.Row, creator: str) -> dict[str, Any]:
    if kind not in KINDS:
        raise errors.Invalid(f"kind is one of {', '.join(KINDS)}")
    if not isinstance(config, dict):
        raise errors.Invalid("config must be an object")
    if kind == "schedule":
        extra = set(config) - {"cron", "every_seconds", "tz"}
        if extra or ("cron" in config) == ("every_seconds" in config):
            raise errors.Invalid('schedule config is {"cron": "0 7 * * *", "tz"?: "Europe/Berlin"} or {"every_seconds": 3600}')
        if "every_seconds" in config:
            n = config["every_seconds"]
            if not isinstance(n, int) or isinstance(n, bool) or n < MIN_EVERY:
                raise errors.Invalid(f"every_seconds must be a whole number of at least {MIN_EVERY}")
            if "tz" in config:
                raise errors.Invalid("tz goes with cron")
        else:
            Cron(config["cron"])
            _tz(config.get("tz", "UTC"))
        return config
    if kind == "webhook":
        extra = set(config) - {"min_interval_seconds"}
        n = config.get("min_interval_seconds", 5)
        if extra or not isinstance(n, int) or isinstance(n, bool) or not 0 <= n <= 86400:
            raise errors.Invalid('webhook config is {"min_interval_seconds"?: 0-86400}')
        return {"min_interval_seconds": n}
    extra = set(config) - {"space", "actions", "ignore_agents"}
    if extra or not isinstance(config.get("space"), str):
        raise errors.Invalid('event config is {"space": "#name", "actions"?: [..], "ignore_agents"?: [..]}')
    watched = conn.execute("SELECT id FROM spaces WHERE '#' || name = ?", (config["space"],)).fetchone()
    if watched is None:
        raise errors.NotFound(f"no space {config['space']}")
    if watched["id"] == srow["id"]:
        raise errors.Invalid("a trigger cannot watch the process space it starts runs in")
    actions = config.get("actions", DEFAULT_EVENT_ACTIONS)
    ignore = config.get("ignore_agents", [creator])
    if not (isinstance(actions, list) and actions and all(isinstance(a, str) for a in actions)):
        raise errors.Invalid("actions is a non-empty list of audit actions, e.g. item.create")
    if not (isinstance(ignore, list) and all(isinstance(a, str) for a in ignore)):
        raise errors.Invalid("ignore_agents is a list of agent names")
    return {"space": config["space"], "actions": actions, "ignore_agents": ignore}


def create(
    conn: sqlite3.Connection, agent: Agent, space: str, name: str, kind: str, config: dict[str, Any] | None = None,
    *, title: str | None = None, inputs: dict[str, Any] | None = None, now: datetime | None = None,
) -> dict[str, Any]:
    """Create a trigger on a process space. A webhook's token is in the result once and never again."""
    if not NAME_RE.match(name):
        raise errors.Invalid("name must be 1-64 of a-z 0-9 _ -")
    if inputs is not None and (not isinstance(inputs, dict) or len(json.dumps(inputs)) > 16000):
        raise errors.Invalid("inputs must be an object of at most 16 KB")
    now = now or datetime.now(timezone.utc)
    with db.tx(conn):
        srow = spaces.find_shared(conn, agent, space, type="process")
        spaces.require_write(conn, agent, srow["id"], space)
        if conn.execute("SELECT 1 FROM triggers WHERE name = ?", (name,)).fetchone():
            raise errors.Conflict(f"a trigger named {name} exists")
        cfg = _check_config(conn, kind, config or {}, srow, agent.name)
        token = secrets.token_urlsafe(32) if kind == "webhook" else None
        due = _iso(next_due(cfg, now)) if kind == "schedule" else None
        cursor = conn.execute("SELECT coalesce(max(seq), 0) FROM events").fetchone()[0] if kind == "event" else None
        tid = conn.execute(
            "INSERT INTO triggers (name, space_id, kind, config, title, inputs, created_by, created_at, next_due, cursor,"
            " token_hash) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (name, srow["id"], kind, json.dumps(cfg), (title or name)[:500], json.dumps(inputs or {}), agent.name,
             _iso(now), due, cursor, hashlib.sha256(token.encode()).hexdigest() if token else None)).lastrowid
        audit.record(conn, agent=agent.name, action="trigger.create", target=f"space:{srow['id']}",
                     payload={"trigger": name, "kind": kind})
        out = describe(conn, conn.execute("SELECT * FROM triggers WHERE id = ?", (tid,)).fetchone())
        if token:
            out["token"] = token
            out["url_path"] = f"/hooks/{tid}"
        return out


def describe(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    space = conn.execute("SELECT name FROM spaces WHERE id = ?", (row["space_id"],)).fetchone()
    return {"id": row["id"], "name": row["name"], "space": "#" + space["name"], "kind": row["kind"],
            "config": json.loads(row["config"]), "title": row["title"], "inputs": json.loads(row["inputs"]),
            "enabled": bool(row["enabled"]), "created_by": row["created_by"], "next_due": row["next_due"],
            "last_fired_at": row["last_fired_at"], "last_run": row["last_run"], "fires": row["fires"],
            "last_error": row["last_error"]}


def _mine(conn: sqlite3.Connection, agent: Agent, name: str, *, write: bool) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM triggers WHERE name = ?", (name,)).fetchone()
    if row is None:
        raise errors.NotFound(f"no trigger {name}")
    label = "#" + conn.execute("SELECT name FROM spaces WHERE id = ?", (row["space_id"],)).fetchone()["name"]
    spaces.find_shared(conn, agent, label, type="process")  # invisible spaces look missing
    if write:
        spaces.require_write(conn, agent, row["space_id"], label)
    return row


def list_for(conn: sqlite3.Connection, agent: Agent | None, space: str | None = None) -> list[dict[str, Any]]:
    out = []
    for row in conn.execute("SELECT * FROM triggers ORDER BY id"):
        d = describe(conn, row)
        if space and d["space"] != space:
            continue
        if agent is not None:
            try:
                spaces.find_shared(conn, agent, d["space"], type="process")
            except errors.PufferError:
                continue
        out.append(d)
    return out


def set_enabled(conn: sqlite3.Connection, agent: Agent, name: str, enabled: bool, *, now: datetime | None = None) -> dict[str, Any]:
    with db.tx(conn):
        row = _mine(conn, agent, name, write=True)
        cfg = json.loads(row["config"])
        due = row["next_due"]
        if enabled and row["kind"] == "schedule":
            due = _iso(next_due(cfg, now or datetime.now(timezone.utc)))  # no catch-up for the time it was off
        cursor = row["cursor"]
        if enabled and row["kind"] == "event":
            cursor = conn.execute("SELECT coalesce(max(seq), 0) FROM events").fetchone()[0]
        conn.execute("UPDATE triggers SET enabled = ?, next_due = ?, cursor = ?, last_error = NULL WHERE id = ?",
                     (int(enabled), due, cursor, row["id"]))
        audit.record(conn, agent=agent.name, action="trigger.enable" if enabled else "trigger.disable",
                     target=f"space:{row['space_id']}", payload={"trigger": name})
        return describe(conn, conn.execute("SELECT * FROM triggers WHERE id = ?", (row["id"],)).fetchone())


def delete(conn: sqlite3.Connection, agent: Agent, name: str) -> dict[str, Any]:
    with db.tx(conn):
        row = _mine(conn, agent, name, write=True)
        conn.execute("DELETE FROM triggers WHERE id = ?", (row["id"],))
        audit.record(conn, agent=agent.name, action="trigger.delete", target=f"space:{row['space_id']}",
                     payload={"trigger": name})
        return {"deleted": name}


# ---------------------------------------------------------------- firing

class _Safe(dict):
    def __missing__(self, key: str) -> str:
        return "{" + key + "}"


def _title(row: sqlite3.Row, inputs: dict[str, Any], now: datetime) -> str:
    flat = {k: v for k, v in inputs.items() if isinstance(v, (str, int, float, bool))}
    try:
        text = row["title"].format_map(_Safe(name=row["name"], time=now.strftime("%Y-%m-%d %H:%M"), date=now.strftime("%Y-%m-%d"),
                                             **flat))
    except (ValueError, IndexError, KeyError, AttributeError):
        text = row["title"]
    return text[:500]


def _creator(conn: sqlite3.Connection, name: str) -> Agent | None:
    r = conn.execute("SELECT name, scopes FROM agents WHERE name = ? AND revoked_at IS NULL", (name,)).fetchone()
    return Agent(r["name"], r["scopes"].split()) if r else None


def fire(
    conn: sqlite3.Connection, row: sqlite3.Row, extra: dict[str, Any] | None = None, *, slot: str, now: datetime | None = None,
) -> int:
    """Start one run for a trigger as its creator. Returns the run id. Raises on a failure (the caller records it)."""
    now = now or datetime.now(timezone.utc)
    agent = _creator(conn, row["created_by"])
    if agent is None:
        raise errors.Forbidden(f"{row['created_by']} no longer exists or is revoked")
    space = "#" + conn.execute("SELECT name FROM spaces WHERE id = ?", (row["space_id"],)).fetchone()["name"]
    inputs = {**json.loads(row["inputs"]), **(extra or {})}
    run = processes.start(conn, agent, space, _title(row, inputs, now), inputs=inputs or None,
                          idem_key=f"trigger:{row['id']}:{slot}")["run"]["id"]
    with db.tx(conn):
        conn.execute("UPDATE triggers SET last_fired_at = ?, last_run = ?, fires = fires + 1, last_error = NULL WHERE id = ?",
                     (_iso(now), run, row["id"]))
        audit.record(conn, agent=row["created_by"], action="trigger.fire", target=f"space:{row['space_id']}",
                     payload={"trigger": row["name"], "run": run, "slot": slot})
    return run


def _failed(conn: sqlite3.Connection, row: sqlite3.Row, e: Exception, *, disable: bool = False) -> None:
    with db.tx(conn):
        conn.execute("UPDATE triggers SET last_error = ?, enabled = CASE WHEN ? THEN 0 ELSE enabled END WHERE id = ?",
                     (f"{type(e).__name__}: {e}"[:500], int(disable), row["id"]))
    log.warning("trigger %s failed: %s", row["name"], e)


def fire_now(conn: sqlite3.Connection, agent: Agent, name: str, inputs: dict[str, Any] | None = None) -> dict[str, Any]:
    """Start a run from a trigger by hand (to test it); acts as the caller, not the creator."""
    with db.tx(conn):
        row = _mine(conn, agent, name, write=True)
    now = datetime.now(timezone.utc)
    run = processes.start(conn, agent, "#" + conn.execute("SELECT name FROM spaces WHERE id = ?", (row["space_id"],)).fetchone()["name"],
                          _title(row, inputs or {}, now), inputs={**json.loads(row["inputs"]), **(inputs or {})} or None,
                          idem_key=None)["run"]["id"]
    with db.tx(conn):
        conn.execute("UPDATE triggers SET last_fired_at = ?, last_run = ?, fires = fires + 1 WHERE id = ?", (_iso(now), run, row["id"]))
        audit.record(conn, agent=agent.name, action="trigger.fire", target=f"space:{row['space_id']}",
                     payload={"trigger": name, "run": run, "slot": "manual"})
    return {"run": run}


def tick(conn: sqlite3.Connection, now: datetime | None = None) -> int:
    """Fire what is due: schedules whose time came, events since each event trigger's cursor. Returns runs started."""
    now = now or datetime.now(timezone.utc)
    started = 0
    for row in conn.execute("SELECT * FROM triggers WHERE enabled = 1 AND kind = 'schedule' AND next_due <= ?", (_iso(now),)).fetchall():
        slot = row["next_due"]
        try:
            fire(conn, row, slot=slot, now=now)
            started += 1
        except errors.Forbidden as e:  # the creator is gone or lost access: stop instead of failing forever
            _failed(conn, row, e, disable=True)
            continue
        except Exception as e:  # noqa: BLE001  (a bad definition must not stop the other triggers)
            _failed(conn, row, e)
        with db.tx(conn):  # next slot, whatever happened: a failing trigger must not spin
            conn.execute("UPDATE triggers SET next_due = ? WHERE id = ?", (_iso(next_due(json.loads(row["config"]), now)), row["id"]))
    for row in conn.execute("SELECT * FROM triggers WHERE enabled = 1 AND kind = 'event'").fetchall():
        started += _scan_events(conn, row, now)
    return started


def _scan_events(conn: sqlite3.Connection, row: sqlite3.Row, now: datetime) -> int:
    cfg = json.loads(row["config"])
    watched = conn.execute("SELECT id FROM spaces WHERE '#' || name = ?", (cfg["space"],)).fetchone()
    head = conn.execute("SELECT coalesce(max(seq), 0) FROM events").fetchone()[0]
    if watched is None or head <= row["cursor"]:
        return 0
    marks = ",".join("?" * len(cfg["actions"]))
    events = conn.execute(f"SELECT seq, agent, action, payload FROM events WHERE seq > ? AND target = ? AND action IN ({marks})"
                          " ORDER BY seq LIMIT ?", (row["cursor"], f"space:{watched['id']}", *cfg["actions"], BATCH)).fetchall()
    cursor = events[-1]["seq"] if len(events) >= BATCH else head
    started = 0
    for ev in events:
        if ev["agent"] in cfg["ignore_agents"]:
            continue
        payload = json.loads(ev["payload"])
        extra = {"item": payload.get("item") or payload.get("id"), "action": ev["action"], "agent": ev["agent"], "seq": ev["seq"]}
        try:
            fire(conn, row, extra, slot=f"e{ev['seq']}", now=now)
            started += 1
        except errors.Forbidden as e:
            _failed(conn, row, e, disable=True)
            break
        except Exception as e:  # noqa: BLE001
            _failed(conn, row, e)
    with db.tx(conn):
        conn.execute("UPDATE triggers SET cursor = ? WHERE id = ?", (cursor, row["id"]))
    return started


async def scheduler(store: db.Store, interval: float = TICK_SECONDS, on_fire: Any = None) -> None:
    """Background loop: tick every `interval` seconds until cancelled."""
    while True:
        try:
            n = await store.run(tick)
            if n and on_fire is not None:
                await on_fire()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.warning("trigger tick failed", exc_info=True)
        await asyncio.sleep(interval)


# ---------------------------------------------------------------- webhook

def check_webhook(conn: sqlite3.Connection, trigger_id: int, token: str, *, now: datetime | None = None) -> sqlite3.Row:
    """The trigger row for a valid token; raises Forbidden (wrong token, disabled) or Conflict (too soon)."""
    row = conn.execute("SELECT * FROM triggers WHERE id = ? AND kind = 'webhook'", (trigger_id,)).fetchone()
    expected = row["token_hash"] if row else hashlib.sha256(b"x").hexdigest()
    ok = hmac.compare_digest(hashlib.sha256(token.encode()).hexdigest(), expected)
    if row is None or not ok or not row["enabled"]:
        raise errors.Forbidden("unknown webhook or wrong token")
    now = now or datetime.now(timezone.utc)
    wait = json.loads(row["config"]).get("min_interval_seconds", 5)
    if row["last_fired_at"] and (now - datetime.fromisoformat(row["last_fired_at"])).total_seconds() < wait:
        raise errors.Conflict(f"this webhook accepts one call every {wait} s")
    return row


def webhook_fire(conn: sqlite3.Connection, row: sqlite3.Row, payload: Any, idem: str | None) -> int:
    extra = {"payload": payload} if payload not in (None, {}) else {}
    return fire(conn, row, extra, slot=f"w:{idem}" if idem else f"w:{secrets.token_hex(8)}")
