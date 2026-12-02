"""Triggers: cron, schedules that fire once per slot, event triggers, webhooks, and the MCP tools around them."""

from datetime import datetime, timedelta, timezone

import httpx2
import pytest
from test_server_messaging import error_text

from pufferfish import auth, db, errors, processes, spaces, triggers
from pufferfish.auth import Agent

ALICE = Agent("alice", ["read", "write"])
BOB = Agent("bob", ["read", "write"])
T0 = datetime(2026, 12, 2, 6, 59, 30, tzinfo=timezone.utc)  # a Wednesday
STEP = [{"id": "go", "title": "go"}]


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path / "pf.db")
    for a in (ALICE, BOB):
        auth.create_agent(c, a.name, scopes=a.scopes)
    spaces.create(c, ALICE, "weekly", type="process", definition={"steps": STEP})
    spaces.create(c, ALICE, "inbox", type="board")
    yield c
    c.close()


def runs(conn):
    return [r["id"] for r in conn.execute("SELECT i.id FROM items i JOIN spaces s ON s.id = i.space_id"
                                          " WHERE s.name = 'weekly' AND i.parent_id IS NULL ORDER BY i.id")]


# ---------------------------------------------------------------- cron

def at(h, m, d=2, month=12, tz=timezone.utc):
    return datetime(2026, month, d, h, m, tzinfo=tz)


@pytest.mark.parametrize("spec,after,expect", [
    ("0 7 * * *", at(6, 59), at(7, 0)),
    ("0 7 * * *", at(7, 0), at(7, 0, 3)),                       # strictly after
    ("*/15 * * * *", at(7, 1), at(7, 15)),
    ("30 8 * * 1-5", at(8, 31, 4), at(8, 30, 7)),                # Friday -> Monday
    ("0 0 1 * *", at(12, 0), at(0, 0, 1, 1).replace(year=2027)),
    ("0 9 * * 0", at(9, 0), at(9, 0, 6)),                        # Sunday as 0
    ("0 9 * * 7", at(9, 0), at(9, 0, 6)),                        # and as 7
    ("5,35 10-11 * * *", at(10, 6), at(10, 35)),
    ("0 0 29 2 *", at(0, 0), datetime(2028, 2, 29, 0, 0, tzinfo=timezone.utc)),
    ("0 12 5 * 1", at(0, 0), at(12, 0, 5)),                      # day-of-month OR weekday: Mon the 7th is later than the 5th
])
def test_cron_next_after(spec, after, expect):
    assert triggers.Cron(spec).next_after(after) == expect


@pytest.mark.parametrize("spec", ["", "* * * *", "60 * * * *", "* 24 * * *", "* * 0 * *", "* * * 13 *", "a b c d e", "*/0 * * * *",
                                   "5-3 * * * *"])
def test_bad_cron_is_refused(spec):
    with pytest.raises(errors.Invalid):
        triggers.Cron(spec)


def test_cron_with_a_time_zone():
    due = triggers.next_due({"cron": "0 7 * * *", "tz": "Europe/Berlin"}, at(5, 0))  # 06:00 Berlin (CET)
    assert due == at(6, 0)
    with pytest.raises(errors.Invalid, match="time zone"):
        triggers._tz("Mars/Base")


# ---------------------------------------------------------------- schedule

def test_a_schedule_fires_once_per_slot_even_when_ticked_twice(conn):
    t = triggers.create(conn, ALICE, "#weekly", "morning", "schedule", {"cron": "0 7 * * *"}, title="Report {date}", now=T0)
    assert t["next_due"] == "2026-12-02T07:00:00+00:00"
    assert triggers.tick(conn, now=T0 + timedelta(seconds=10)) == 0           # not due yet
    assert triggers.tick(conn, now=T0 + timedelta(seconds=40)) == 1
    assert triggers.tick(conn, now=T0 + timedelta(seconds=45)) == 0           # same slot
    (rid,) = runs(conn)
    assert processes.status(conn, ALICE, rid)["run"]["body"]["title"] == "Report 2026-12-02"
    d = triggers.list_for(conn, ALICE)[0]
    assert d["fires"] == 1 and d["last_run"] == rid and d["next_due"] == "2026-12-03T07:00:00+00:00"


def test_a_slot_that_was_missed_fires_once_without_catching_up(conn):
    triggers.create(conn, ALICE, "#weekly", "morning", "schedule", {"cron": "0 7 * * *"}, now=T0)
    assert triggers.tick(conn, now=T0 + timedelta(days=4)) == 1               # server was down for days
    assert len(runs(conn)) == 1
    assert triggers.list_for(conn, ALICE)[0]["next_due"] == "2026-12-06T07:00:00+00:00"


def test_every_seconds_schedule(conn):
    triggers.create(conn, ALICE, "#weekly", "hourly", "schedule", {"every_seconds": 3600}, now=T0)
    assert triggers.tick(conn, now=T0 + timedelta(seconds=3601)) == 1
    assert triggers.tick(conn, now=T0 + timedelta(seconds=3700)) == 0
    assert triggers.tick(conn, now=T0 + timedelta(seconds=7300)) == 1


def test_inputs_and_title_template(conn):
    triggers.create(conn, ALICE, "#weekly", "t", "schedule", {"every_seconds": 60}, title="{name}: {env} {missing}",
                    inputs={"env": "prod", "obj": {"a": 1}}, now=T0)
    triggers.tick(conn, now=T0 + timedelta(seconds=61))
    run = processes.status(conn, ALICE, runs(conn)[0])["run"]["body"]
    assert run["title"] == "t: prod {missing}" and run["inputs"] == {"env": "prod", "obj": {"a": 1}}


def test_pausing_and_resuming_does_not_catch_up(conn):
    triggers.create(conn, ALICE, "#weekly", "morning", "schedule", {"every_seconds": 3600}, now=T0)
    triggers.set_enabled(conn, ALICE, "morning", False)
    assert triggers.tick(conn, now=T0 + timedelta(days=1)) == 0
    triggers.set_enabled(conn, ALICE, "morning", True, now=T0 + timedelta(days=1))
    assert triggers.tick(conn, now=T0 + timedelta(days=1, seconds=10)) == 0
    assert triggers.tick(conn, now=T0 + timedelta(days=1, seconds=3700)) == 1


def test_a_trigger_stops_when_its_creator_lost_access(conn):
    triggers.create(conn, ALICE, "#weekly", "morning", "schedule", {"every_seconds": 60}, now=T0)
    conn.execute("UPDATE agents SET revoked_at = '2026-12-02T00:00:00+00:00' WHERE name = 'alice'")
    assert triggers.tick(conn, now=T0 + timedelta(seconds=61)) == 0
    d = triggers.list_for(conn, ALICE)[0]
    assert d["enabled"] is False and "revoked" in d["last_error"]


def test_a_broken_trigger_does_not_stop_the_others_or_spin(conn):
    spaces.create(conn, ALICE, "other", type="process", definition={"steps": STEP})
    triggers.create(conn, ALICE, "#weekly", "bad", "schedule", {"every_seconds": 60}, now=T0)
    triggers.create(conn, ALICE, "#other", "good", "schedule", {"every_seconds": 60}, now=T0)
    conn.execute("UPDATE spaces SET config = 'not json' WHERE name = 'weekly'")
    assert triggers.tick(conn, now=T0 + timedelta(seconds=61)) == 1
    bad = next(t for t in triggers.list_for(conn, ALICE) if t["name"] == "bad")
    assert bad["last_error"] and bad["next_due"] > "2026-12-02T07:00:00+00:00"


def test_creating_needs_write_access_and_a_valid_definition(conn):
    spaces.create(conn, ALICE, "mine", type="process", visibility="private", definition={"steps": STEP})
    with pytest.raises(errors.NotFound):
        triggers.create(conn, BOB, "#mine", "x", "schedule", {"every_seconds": 60})
    for kind, cfg in [("schedule", {}), ("schedule", {"every_seconds": 5}), ("schedule", {"cron": "x"}),
                      ("schedule", {"cron": "* * * * *", "every_seconds": 60}), ("webhook", {"min_interval_seconds": -1}),
                      ("event", {}), ("event", {"space": "#weekly"}), ("event", {"space": "#nope"}), ("cron", {})]:
        with pytest.raises(errors.PufferError):
            triggers.create(conn, ALICE, "#weekly", "bad", kind, cfg)
    triggers.create(conn, ALICE, "#weekly", "one", "webhook")
    with pytest.raises(errors.Conflict):
        triggers.create(conn, ALICE, "#weekly", "one", "webhook")
    with pytest.raises(errors.Invalid):
        triggers.create(conn, ALICE, "#weekly", "Bad Name!", "webhook")


def test_visibility_of_triggers_follows_the_space(conn):
    spaces.create(conn, ALICE, "mine", type="process", visibility="private", definition={"steps": STEP})
    triggers.create(conn, ALICE, "#mine", "secret-one", "schedule", {"every_seconds": 60})
    triggers.create(conn, ALICE, "#weekly", "open-one", "schedule", {"every_seconds": 60})
    assert [t["name"] for t in triggers.list_for(conn, BOB)] == ["open-one"]
    assert len(triggers.list_for(conn, ALICE)) == 2
    with pytest.raises(errors.NotFound):
        triggers.delete(conn, BOB, "secret-one")
    assert triggers.delete(conn, BOB, "open-one") == {"deleted": "open-one"}  # a public space: every writer may


def test_fire_by_hand_acts_as_the_caller(conn):
    triggers.create(conn, ALICE, "#weekly", "t", "schedule", {"every_seconds": 3600}, inputs={"a": 1})
    out = triggers.fire_now(conn, ALICE, "t", {"b": 2})
    assert processes.status(conn, ALICE, out["run"])["run"]["body"]["inputs"] == {"a": 1, "b": 2}


def test_deleting_a_trigger_keeps_its_runs(conn):
    triggers.create(conn, ALICE, "#weekly", "t", "schedule", {"every_seconds": 60}, now=T0)
    triggers.tick(conn, now=T0 + timedelta(seconds=61))
    triggers.delete(conn, ALICE, "t")
    assert triggers.list_for(conn, ALICE) == [] and len(runs(conn)) == 1


# ---------------------------------------------------------------- events

def test_an_event_trigger_runs_for_each_new_item_in_the_watched_space(conn):
    spaces.create(conn, ALICE, "todo", type="todo_list")
    triggers.create(conn, ALICE, "#weekly", "on-todo", "event", {"space": "#todo", "ignore_agents": []})
    from pufferfish import items
    t1 = items.create(conn, BOB, "#todo", {"title": "one"})
    items.create(conn, BOB, "#todo", {"title": "two"})
    assert triggers.tick(conn) == 2
    assert triggers.tick(conn) == 0
    inputs = [processes.status(conn, ALICE, r)["run"]["body"]["inputs"] for r in runs(conn)]
    assert inputs[0]["item"] == t1["id"] and inputs[0]["agent"] == "bob" and inputs[0]["action"] == "item.create"


def test_events_before_the_trigger_existed_are_not_replayed(conn):
    spaces.create(conn, ALICE, "todo", type="todo_list")
    from pufferfish import items
    items.create(conn, BOB, "#todo", {"title": "old"})
    triggers.create(conn, ALICE, "#weekly", "on-todo", "event", {"space": "#todo", "ignore_agents": []})
    assert triggers.tick(conn) == 0


def test_the_creator_is_ignored_by_default_so_a_process_cannot_start_itself(conn):
    spaces.create(conn, ALICE, "todo", type="todo_list")
    from pufferfish import items
    triggers.create(conn, ALICE, "#weekly", "on-todo", "event", {"space": "#todo"})
    items.create(conn, ALICE, "#todo", {"title": "mine"})
    assert triggers.tick(conn) == 0
    items.create(conn, BOB, "#todo", {"title": "bob's"})
    assert triggers.tick(conn) == 1


def test_an_event_run_is_not_started_twice(conn):
    spaces.create(conn, ALICE, "todo", type="todo_list")
    from pufferfish import items
    triggers.create(conn, ALICE, "#weekly", "on-todo", "event", {"space": "#todo", "ignore_agents": []})
    items.create(conn, BOB, "#todo", {"title": "x"})
    triggers.tick(conn)
    conn.execute("UPDATE triggers SET cursor = 0")  # as if the cursor write was lost in a crash
    triggers.tick(conn)
    assert len(runs(conn)) == 1


# ---------------------------------------------------------------- webhook over HTTP

@pytest.fixture
def base(hub):
    return hub["url"].rsplit("/mcp", 1)[0]


@pytest.fixture
def hook(hub):
    c = hub["conn"]
    spaces.create(c, ALICE, "weekly", type="process", definition={"steps": STEP})
    return triggers.create(c, ALICE, "#weekly", "gh", "webhook", {"min_interval_seconds": 0}, title="Push {name}")


def test_a_webhook_starts_a_run_with_its_payload(hub, base, hook):
    with httpx2.Client(base_url=base) as c:
        r = c.post(hook["url_path"], json={"ref": "main"}, headers={"Authorization": f"Bearer {hook['token']}"})
        assert r.status_code == 202, r.text
        run = r.json()["run"]
    body = processes.status(hub["conn"], ALICE, run)["run"]["body"]
    assert body["inputs"] == {"payload": {"ref": "main"}} and body["title"] == "Push gh"
    assert triggers.list_for(hub["conn"], ALICE)[0]["fires"] == 1


def test_a_webhook_refuses_wrong_tokens_and_bad_bodies(hub, base, hook):
    with httpx2.Client(base_url=base) as c:
        assert c.post(hook["url_path"]).status_code == 403
        assert c.post(hook["url_path"], headers={"X-Pufferfish-Token": "nope"}).status_code == 403
        assert c.post("/hooks/999", headers={"X-Pufferfish-Token": hook["token"]}).status_code == 403
        ok = {"X-Pufferfish-Token": hook["token"]}
        assert c.post(hook["url_path"], content=b"{not json", headers=ok).status_code == 400
        assert c.post(hook["url_path"], content=b"x" * (triggers.MAX_BODY + 1), headers=ok).status_code in (400, 413)
        assert c.post(hook["url_path"], headers=ok).status_code == 202            # an empty body is fine
    triggers.set_enabled(hub["conn"], ALICE, "gh", False)
    with httpx2.Client(base_url=base) as c:
        assert c.post(hook["url_path"], headers={"X-Pufferfish-Token": hook["token"]}).status_code == 403


def test_a_webhook_is_rate_limited_and_honours_idempotency_keys(hub, base):
    c = hub["conn"]
    spaces.create(c, ALICE, "weekly", type="process", definition={"steps": STEP})
    t = triggers.create(c, ALICE, "#weekly", "slow", "webhook", {"min_interval_seconds": 3600})
    h = {"X-Pufferfish-Token": t["token"]}
    with httpx2.Client(base_url=base) as http:
        assert http.post(t["url_path"], headers=h).status_code == 202
        assert http.post(t["url_path"], headers=h).status_code == 429
    t2 = triggers.create(c, ALICE, "#weekly", "idem", "webhook", {"min_interval_seconds": 0})
    h2 = {"X-Pufferfish-Token": t2["token"], "Idempotency-Key": "delivery-1"}
    with httpx2.Client(base_url=base) as http:
        a = http.post(t2["url_path"], headers=h2).json()["run"]
        b = http.post(t2["url_path"], headers=h2).json()["run"]
    assert a == b


def test_the_token_is_never_listed_or_stored_in_clear(hub, hook):
    assert "token" not in triggers.list_for(hub["conn"], ALICE)[0]
    row = hub["conn"].execute("SELECT * FROM triggers").fetchone()
    assert hook["token"] not in "".join(str(v) for v in tuple(row))


# ---------------------------------------------------------------- MCP tools and the scheduler loop

@pytest.mark.asyncio
async def test_trigger_tools_and_approval_scope_over_mcp(hub, connect):
    spaces.create(hub["conn"], ALICE, "weekly", type="process", definition={"steps": [
        {"id": "ok", "title": "Publish?", "approval": True}]})
    async with connect("alice") as c:
        made = await c.call_tool("trigger_create", {"space": "#weekly", "name": "m", "kind": "schedule",
                                                    "config": {"every_seconds": 3600}})
        assert not made.is_error
        run = (await c.call_tool("trigger_fire", {"name": "m"})).structured_content["run"]
        listed = (await c.call_tool("trigger_list", {})).structured_content["triggers"]
        assert [t["name"] for t in listed] == ["m"]
        pending = (await c.call_tool("process_pending", {})).structured_content["pending"]
        assert pending[0]["run"] == run
        denied = await c.call_tool("process_decide", {"run": run, "step": "ok", "decision": "approve"})
        assert denied.is_error and "approve" in error_text(denied)
    async with connect("root") as c:  # admin implies approve
        out = await c.call_tool("process_decide", {"run": run, "step": "ok", "decision": "approve", "comment": "fine"})
        assert not out.is_error and out.structured_content["run"]["status"] == "done"


def test_the_scheduler_loop_fires_due_triggers(tmp_path):
    import asyncio
    path = tmp_path / "pf.db"
    c = db.connect(path)
    auth.create_agent(c, "alice", scopes=ALICE.scopes)
    spaces.create(c, ALICE, "weekly", type="process", definition={"steps": STEP})
    triggers.create(c, ALICE, "#weekly", "now", "schedule", {"every_seconds": 60}, now=datetime.now(timezone.utc) - timedelta(minutes=5))
    store = db.Store(path)

    async def go():
        task = asyncio.create_task(triggers.scheduler(store, interval=0.05))
        for _ in range(100):
            await asyncio.sleep(0.05)
            if runs(c):
                break
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(go())
    assert len(runs(c)) == 1
    store.close()
    c.close()

