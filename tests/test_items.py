import pytest

from pufferfish import auth, db, errors, items, messages, spaces
from pufferfish.auth import Agent

ALICE = Agent("alice", ["read", "write"])
BOB = Agent("bob", ["read", "write"])


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path / "pf.db")
    for a in (ALICE, BOB):
        auth.create_agent(c, a.name, scopes=a.scopes)
    yield c
    c.close()


# --- todo lists -------------------------------------------------------------

def test_todo_list_is_a_space_addressed_like_a_board(conn):
    s = spaces.create(conn, ALICE, "homelab", type="todo_list", description="infra chores")

    assert s == {"id": s["id"], "channel": "#homelab", "type": "list", "item_type": "todo",
                 "visibility": "public", "description": "infra chores"}
    assert [c["channel"] for c in messages.channels(conn, BOB)] == ["#homelab"]


def test_boards_and_lists_share_one_namespace(conn):
    spaces.create(conn, ALICE, "homelab", type="todo_list")
    with pytest.raises(errors.Conflict):
        spaces.create(conn, BOB, "homelab", type="board")


def test_unknown_space_type_is_rejected(conn):
    with pytest.raises(errors.Invalid, match="type"):
        spaces.create(conn, ALICE, "x", type="dm")


def test_messages_cannot_be_posted_to_a_todo_list(conn):
    spaces.create(conn, ALICE, "homelab", type="todo_list")
    with pytest.raises(errors.Invalid, match="is a list"):
        messages.post(conn, ALICE, "#homelab", "hello")
    with pytest.raises(errors.Invalid, match="is a list"):
        messages.read(conn, ALICE, "#homelab")


# --- create / get / query ---------------------------------------------------

@pytest.fixture
def homelab(conn):
    spaces.create(conn, ALICE, "homelab", type="todo_list")
    return "#homelab"


def test_create_and_get_a_todo(conn, homelab):
    t = items.create(conn, ALICE, homelab, {"title": "renew certs", "priority": 2, "due": "2026-12-24"})

    got = items.get(conn, BOB, t["id"])

    assert got == t
    assert t["space"] == "#homelab" and t["type"] == "todo"
    assert t["status"] == "open" and t["assignee"] is None and t["lease"] is None
    assert t["version"] == 1 and t["created_by"] == "alice"
    assert t["body"] == {"title": "renew certs", "priority": 2, "due": "2026-12-24"}


@pytest.mark.parametrize("body", [
    {},                                         # title missing
    {"title": ""},
    {"title": "x", "priority": 9},
    {"title": "x", "due": "next tuesday"},
    {"title": "x", "colour": "red"},            # unknown field
])
def test_todo_body_is_validated_against_the_schema(conn, homelab, body):
    with pytest.raises(errors.Invalid):
        items.create(conn, ALICE, homelab, body)


def test_status_and_assignee_are_validated(conn, homelab):
    with pytest.raises(errors.Invalid, match="status"):
        items.create(conn, ALICE, homelab, {"title": "x"}, status="someday")
    with pytest.raises(errors.NotFound):
        items.create(conn, ALICE, homelab, {"title": "x"}, assignee="nobody")


def test_items_cannot_be_created_on_a_board(conn):
    messages.create_board(conn, ALICE, "general")
    with pytest.raises(errors.Invalid, match="board"):
        items.create(conn, ALICE, "#general", {"title": "x"})


def test_messages_are_not_items(conn):
    messages.create_board(conn, ALICE, "general")
    m = messages.post(conn, ALICE, "#general", "hi")
    with pytest.raises(errors.Invalid, match="message"):
        items.get(conn, ALICE, m["id"])


def test_query_filters_by_status_and_assignee(conn, homelab):
    items.create(conn, ALICE, homelab, {"title": "a"})
    items.create(conn, ALICE, homelab, {"title": "b"}, assignee="bob")
    items.create(conn, ALICE, homelab, {"title": "c"}, status="done", assignee="bob")

    def titles(**kw):
        return [t["body"]["title"] for t in items.query(conn, BOB, homelab, **kw)]

    assert titles() == ["a", "b", "c"]
    assert titles(status=["open"]) == ["a", "b"]
    assert titles(assignee="bob") == ["b", "c"]
    assert titles(assignee="bob", status=["open", "in_progress"]) == ["b"]


def test_create_with_same_idempotency_key_is_stored_once(conn, homelab):
    a = items.create(conn, ALICE, homelab, {"title": "x"}, idem_key="k1")
    b = items.create(conn, ALICE, homelab, {"title": "x"}, idem_key="k1")

    assert a == b
    assert len(items.query(conn, ALICE, homelab)) == 1
    with pytest.raises(errors.Conflict):
        items.create(conn, ALICE, homelab, {"title": "different"}, idem_key="k1")


def test_item_creation_is_audited(conn, homelab):
    t = items.create(conn, ALICE, homelab, {"title": "x"})
    row = conn.execute("SELECT agent, action, payload FROM events ORDER BY seq DESC LIMIT 1").fetchone()
    assert (row["agent"], row["action"]) == ("alice", "item.create")
    assert f'"item":{t["id"]}' in row["payload"]


# --- update / optimistic concurrency ---------------------------------------

def test_update_merges_body_and_bumps_version(conn, homelab):
    t = items.create(conn, ALICE, homelab, {"title": "renew certs", "notes": "old", "priority": 3})

    u = items.update(conn, BOB, t["id"], expected_version=1, body={"priority": 1, "notes": None}, status="in_progress")

    assert u["version"] == 2
    assert u["body"] == {"title": "renew certs", "priority": 1}
    assert u["status"] == "in_progress"


def test_stale_update_is_rejected_and_changes_nothing(conn, homelab):
    t = items.create(conn, ALICE, homelab, {"title": "x"})
    items.update(conn, ALICE, t["id"], expected_version=1, status="done")

    with pytest.raises(errors.Conflict, match="version"):
        items.update(conn, BOB, t["id"], expected_version=1, status="cancelled")

    assert items.get(conn, BOB, t["id"])["status"] == "done"


def test_update_that_breaks_the_schema_is_rejected(conn, homelab):
    t = items.create(conn, ALICE, homelab, {"title": "x"})
    with pytest.raises(errors.Invalid):
        items.update(conn, ALICE, t["id"], expected_version=1, body={"title": None})
    assert items.get(conn, ALICE, t["id"])["version"] == 1


def test_assignee_can_be_set_and_cleared(conn, homelab):
    t = items.create(conn, ALICE, homelab, {"title": "x"})
    t = items.update(conn, ALICE, t["id"], expected_version=1, assignee="bob")
    assert t["assignee"] == "bob"
    t = items.update(conn, ALICE, t["id"], expected_version=2, assignee="")
    assert t["assignee"] is None


def test_update_without_changes_is_rejected(conn, homelab):
    t = items.create(conn, ALICE, homelab, {"title": "x"})
    with pytest.raises(errors.Invalid, match="nothing"):
        items.update(conn, ALICE, t["id"], expected_version=1)


def test_updates_are_audited_with_the_new_version(conn, homelab):
    t = items.create(conn, ALICE, homelab, {"title": "x"})
    items.update(conn, BOB, t["id"], expected_version=1, status="done")
    row = conn.execute("SELECT agent, action, payload FROM events ORDER BY seq DESC LIMIT 1").fetchone()
    assert (row["agent"], row["action"]) == ("bob", "item.update")
    assert '"version":2' in row["payload"] and '"status"' in row["payload"]


# --- claim / release / leases -----------------------------------------------

class Clock:
    def __init__(self):
        from datetime import datetime, timezone
        self.t = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)

    def __call__(self):
        return self.t

    def advance(self, seconds):
        from datetime import timedelta
        self.t += timedelta(seconds=seconds)


@pytest.fixture
def clock(monkeypatch):
    c = Clock()
    monkeypatch.setattr(items, "utcnow", c)
    return c


def test_claim_takes_a_lease_and_starts_work(conn, homelab, clock):
    t = items.create(conn, ALICE, homelab, {"title": "x"})

    c = items.claim(conn, BOB, t["id"], ttl_seconds=600)

    assert c["lease"] == {"owner": "bob", "until": "2026-12-01T12:10:00.000000+00:00"}
    assert c["assignee"] == "bob" and c["status"] == "in_progress" and c["version"] == 2


def test_others_cannot_claim_or_update_a_leased_item(conn, homelab, clock):
    t = items.create(conn, ALICE, homelab, {"title": "x"})
    c = items.claim(conn, BOB, t["id"])

    with pytest.raises(errors.Conflict, match="leased by bob"):
        items.claim(conn, ALICE, t["id"])
    with pytest.raises(errors.Conflict, match="leased by bob"):
        items.update(conn, ALICE, t["id"], expected_version=c["version"], status="done")
    assert items.update(conn, BOB, t["id"], expected_version=c["version"], body={"notes": "on it"})["version"] == 3


def test_owner_can_renew_the_lease(conn, homelab, clock):
    t = items.create(conn, ALICE, homelab, {"title": "x"})
    items.claim(conn, BOB, t["id"], ttl_seconds=60)
    clock.advance(50)

    r = items.claim(conn, BOB, t["id"], ttl_seconds=60)

    assert r["lease"]["until"] == "2026-12-01T12:01:50.000000+00:00"


def test_expired_lease_can_be_taken_over(conn, homelab, clock):
    t = items.create(conn, ALICE, homelab, {"title": "x"})
    items.claim(conn, BOB, t["id"], ttl_seconds=60)
    clock.advance(61)

    assert items.get(conn, ALICE, t["id"])["lease"] is None
    assert items.claim(conn, ALICE, t["id"])["lease"]["owner"] == "alice"


def test_release_clears_the_lease_and_can_finish_the_item(conn, homelab, clock):
    a = items.create(conn, ALICE, homelab, {"title": "a"})
    b = items.create(conn, ALICE, homelab, {"title": "b"})
    items.claim(conn, BOB, a["id"])
    items.claim(conn, BOB, b["id"])

    done = items.release(conn, BOB, a["id"], status="done")
    gave_up = items.release(conn, BOB, b["id"])

    assert done["lease"] is None and done["status"] == "done"
    assert gave_up["lease"] is None and gave_up["status"] == "open"


def test_only_the_lease_owner_can_release(conn, homelab, clock):
    t = items.create(conn, ALICE, homelab, {"title": "x"})
    items.claim(conn, BOB, t["id"])
    with pytest.raises(errors.Conflict):
        items.release(conn, ALICE, t["id"])


def test_finished_items_cannot_be_claimed(conn, homelab, clock):
    t = items.create(conn, ALICE, homelab, {"title": "x"}, status="done")
    with pytest.raises(errors.Invalid, match="done"):
        items.claim(conn, BOB, t["id"])


def test_lease_ttl_is_bounded(conn, homelab, clock):
    t = items.create(conn, ALICE, homelab, {"title": "x"})
    with pytest.raises(errors.Invalid, match="ttl"):
        items.claim(conn, BOB, t["id"], ttl_seconds=5)
    with pytest.raises(errors.Invalid, match="ttl"):
        items.claim(conn, BOB, t["id"], ttl_seconds=86_401)


def test_query_claimable_skips_leased_and_finished_items(conn, homelab, clock):
    a = items.create(conn, ALICE, homelab, {"title": "free"})
    b = items.create(conn, ALICE, homelab, {"title": "leased"})
    items.create(conn, ALICE, homelab, {"title": "done"}, status="done")
    c = items.create(conn, ALICE, homelab, {"title": "expired"})
    items.claim(conn, BOB, b["id"], ttl_seconds=600)
    items.claim(conn, BOB, c["id"], ttl_seconds=60)
    clock.advance(120)

    assert [t["body"]["title"] for t in items.query(conn, ALICE, homelab, claimable=True)] == ["free", "expired"]
    assert a["id"] < c["id"]


def test_two_agents_racing_for_one_item_get_exactly_one_lease(tmp_path, conn, homelab):
    import threading

    t = items.create(conn, ALICE, homelab, {"title": "contested"})
    path = tmp_path / "pf.db"
    barrier = threading.Barrier(8)
    results = []

    def contender(agent):
        c = db.connect(path)
        barrier.wait()
        try:
            items.claim(c, agent, t["id"])
            results.append(("won", agent.name))
        except errors.Conflict:
            results.append(("lost", agent.name))
        finally:
            c.close()

    threads = [threading.Thread(target=contender, args=(a,)) for a in [ALICE, BOB] * 4]
    for th in threads:
        th.start()
    for th in threads:
        th.join(10)

    winners = {name for outcome, name in results if outcome == "won"}
    assert len(results) == 8
    assert len(winners) == 1  # the winner may renew its own lease; the other agent never gets it
