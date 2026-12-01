import pytest

from pufferfish import auth, db, feed, messages
from pufferfish.auth import Agent

ALICE = Agent("alice", ["read", "write"])
BOB = Agent("bob", ["read", "write"])
CAROL = Agent("carol", ["read", "write"])


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path / "pf.db")
    for a in (ALICE, BOB, CAROL):
        auth.create_agent(c, a.name, scopes=a.scopes)
    yield c
    c.close()


def head(conn):
    return conn.execute("SELECT max(seq) FROM events").fetchone()[0]


def test_feed_shows_others_activity_that_the_agent_may_see(conn):
    start = head(conn)
    messages.create_board(conn, ALICE, "general")
    messages.post(conn, ALICE, "#general", "board post")
    messages.post(conn, ALICE, "@bob", "dm to bob")
    messages.post(conn, BOB, "#general", "bob's own post")

    bob = feed.since(conn, BOB, start)
    carol = feed.since(conn, CAROL, start)

    assert [(e["action"], e.get("channel")) for e in bob["events"]] == [
        ("space.create", "#general"),
        ("message.post", "#general"),
        ("message.post", "@alice"),
    ]
    assert [e["message"]["text"] for e in bob["events"] if "message" in e] == ["board post", "dm to bob"]
    assert [e.get("channel") for e in carol["events"]] == ["#general", "#general", "#general"]
    assert all("dm to bob" != e.get("message", {}).get("text") for e in carol["events"])


def test_cursor_advances_past_invisible_events(conn):
    start = head(conn)
    messages.post(conn, ALICE, "@bob", "private")

    r = feed.since(conn, CAROL, start)

    assert r["events"] == []
    assert r["cursor"] == head(conn)
    assert feed.since(conn, CAROL, r["cursor"])["events"] == []


def test_cursor_is_unchanged_when_nothing_happened(conn):
    h = head(conn)
    assert feed.since(conn, BOB, h) == {"cursor": h, "events": []}


def test_feed_is_paged(conn):
    messages.create_board(conn, ALICE, "general")
    start = head(conn)
    for i in range(5):
        messages.post(conn, ALICE, "#general", f"m{i}")

    first = feed.since(conn, BOB, start, limit=2)
    rest = feed.since(conn, BOB, first["cursor"], limit=10)

    assert [e["message"]["text"] for e in first["events"]] == ["m0", "m1"]
    assert [e["message"]["text"] for e in rest["events"]] == ["m2", "m3", "m4"]


def test_feed_includes_todo_activity_with_current_item_state(conn):
    from pufferfish import items, spaces

    spaces.create(conn, ALICE, "homelab", type="todo_list")
    start = head(conn)
    t = items.create(conn, ALICE, "#homelab", {"title": "renew certs"})
    items.claim(conn, ALICE, t["id"])

    ev = feed.since(conn, BOB, start)["events"]

    assert [(e["action"], e["channel"], e["item"]["id"]) for e in ev] == [
        ("item.create", "#homelab", t["id"]),
        ("item.claim", "#homelab", t["id"]),
    ]
    assert ev[1]["changes"] == ["assignee", "lease", "status"]
    assert ev[-1]["item"]["lease"]["owner"] == "alice"
