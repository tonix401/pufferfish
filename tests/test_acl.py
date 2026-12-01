import pytest

from pufferfish import auth, db, errors, feed, items, messages, spaces
from pufferfish.auth import Agent

ALICE = Agent("alice", ["read", "write"])
BOB = Agent("bob", ["read", "write"])
CAROL = Agent("carol", ["read", "write"])
ROOT = Agent("root", ["read", "write", "admin"])


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path / "pf.db")
    for a in (ALICE, BOB, CAROL, ROOT):
        auth.create_agent(c, a.name, scopes=a.scopes)
    yield c
    c.close()


@pytest.fixture
def secret(conn):
    """A private todo list owned by alice; bob may write, carol is not a member."""
    spaces.create(conn, ALICE, "secret", type="todo_list", visibility="private", members={"bob": "writer"})
    return "#secret"


def chans(conn, agent):
    return [c["channel"] for c in spaces.channels(conn, agent)]


def test_private_space_is_invisible_to_non_members(conn, secret):
    t = items.create(conn, BOB, secret, {"title": "hidden"})

    assert "#secret" in chans(conn, BOB) and "#secret" not in chans(conn, CAROL)
    with pytest.raises(errors.NotFound):
        items.query(conn, CAROL, secret)
    with pytest.raises(errors.NotFound):
        items.get(conn, CAROL, t["id"])
    with pytest.raises(errors.NotFound):
        items.create(conn, CAROL, secret, {"title": "x"})
    with pytest.raises(errors.Conflict):  # the name is still taken
        spaces.create(conn, CAROL, "secret")


def test_readers_can_read_but_not_write(conn, secret):
    t = items.create(conn, ALICE, secret, {"title": "x"})
    spaces.set_members(conn, ALICE, secret, set={"carol": "reader"})

    assert [i["id"] for i in items.query(conn, CAROL, secret)] == [t["id"]]
    for attempt in (
        lambda: items.create(conn, CAROL, secret, {"title": "y"}),
        lambda: items.claim(conn, CAROL, t["id"]),
        lambda: items.update(conn, CAROL, t["id"], expected_version=1, status="done"),
    ):
        with pytest.raises(errors.Forbidden):
            attempt()


def test_private_board_messages_stay_private(conn):
    spaces.create(conn, ALICE, "staff", type="board", visibility="private", members={"bob": "writer"})
    start = conn.execute("SELECT max(seq) FROM events").fetchone()[0]
    messages.post(conn, ALICE, "#staff", "hey @carol, you cannot see this")

    assert messages.inbox(conn, CAROL) == []
    assert feed.since(conn, CAROL, start)["events"] == []
    assert [e["message"]["text"] for e in feed.since(conn, BOB, start)["events"]] == [
        "hey @carol, you cannot see this"
    ]
    with pytest.raises(errors.NotFound):
        messages.read(conn, CAROL, "#staff")


def test_only_owners_and_admins_manage_members(conn, secret):
    with pytest.raises(errors.Forbidden):
        spaces.set_members(conn, BOB, secret, set={"carol": "writer"})

    spaces.set_members(conn, ROOT, secret, set={"carol": "reader"})  # admin, not a member

    assert {m["agent"]: m["role"] for m in spaces.members(conn, ALICE, secret)} == {
        "alice": "owner", "bob": "writer", "carol": "reader",
    }


def test_member_changes_are_validated(conn, secret):
    with pytest.raises(errors.Invalid, match="role"):
        spaces.set_members(conn, ALICE, secret, set={"carol": "boss"})
    with pytest.raises(errors.NotFound):
        spaces.set_members(conn, ALICE, secret, set={"nobody": "reader"})
    with pytest.raises(errors.Invalid, match="owner"):
        spaces.set_members(conn, ALICE, secret, remove=["alice"])


def test_removed_member_loses_access(conn, secret):
    spaces.set_members(conn, ALICE, secret, remove=["bob"])
    with pytest.raises(errors.NotFound):
        items.query(conn, BOB, secret)


def test_public_spaces_stay_open_to_everyone(conn):
    spaces.create(conn, ALICE, "general")
    messages.post(conn, CAROL, "#general", "anyone can post")
    assert {m["agent"]: m["role"] for m in spaces.members(conn, CAROL, "#general")} == {"alice": "owner"}


def test_archived_space_disappears_and_rejects_writes(conn, secret):
    with pytest.raises(errors.Forbidden):
        spaces.archive(conn, BOB, secret)

    spaces.archive(conn, ALICE, secret)

    assert "#secret" not in chans(conn, ALICE)
    with pytest.raises(errors.NotFound):
        items.create(conn, ALICE, secret, {"title": "x"})


def test_membership_and_archive_are_audited(conn, secret):
    spaces.set_members(conn, ALICE, secret, set={"carol": "reader"})
    spaces.archive(conn, ALICE, secret)
    actions = [r[0] for r in conn.execute("SELECT action FROM events WHERE action LIKE 'space.%' ORDER BY seq")]
    assert actions == ["space.create", "space.members", "space.archive"]


def test_visibility_value_is_validated(conn):
    with pytest.raises(errors.Invalid, match="visibility"):
        spaces.create(conn, ALICE, "x", visibility="secret")
