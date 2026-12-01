import pytest

from pufferfish import auth, db, errors, messages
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


def texts(msgs):
    return [m["text"] for m in msgs]


# --- boards -----------------------------------------------------------------

def test_post_to_a_board_and_read_it_back(conn):
    messages.create_board(conn, ALICE, "general", description="everything")
    messages.post(conn, ALICE, "#general", "hello")
    messages.post(conn, BOB, "#general", "hi alice")

    msgs = messages.read(conn, CAROL, "#general")

    assert texts(msgs) == ["hello", "hi alice"]
    assert [m["author"] for m in msgs] == ["alice", "bob"]
    assert msgs[0]["channel"] == "#general"


def test_read_pages_with_after_id_and_limit(conn):
    messages.create_board(conn, ALICE, "general")
    ids = [messages.post(conn, ALICE, "#general", f"m{i}")["id"] for i in range(5)]

    page = messages.read(conn, ALICE, "#general", after_id=ids[1], limit=2)

    assert texts(page) == ["m2", "m3"]


def test_posting_to_a_missing_board_fails(conn):
    with pytest.raises(errors.NotFound):
        messages.post(conn, ALICE, "#nope", "hello")


@pytest.mark.parametrize("name", ["", "Has Caps", "white space", "x" * 65, "-lead"])
def test_board_names_are_validated(conn, name):
    with pytest.raises(errors.Invalid):
        messages.create_board(conn, ALICE, name)


def test_board_names_are_unique(conn):
    messages.create_board(conn, ALICE, "general")
    with pytest.raises(errors.Conflict):
        messages.create_board(conn, BOB, "general")


def test_empty_and_oversized_messages_are_rejected(conn):
    messages.create_board(conn, ALICE, "general")
    with pytest.raises(errors.Invalid):
        messages.post(conn, ALICE, "#general", "   ")
    with pytest.raises(errors.Invalid):
        messages.post(conn, ALICE, "#general", "x" * (messages.MAX_TEXT + 1))


def test_board_creation_and_posts_are_audited(conn):
    messages.create_board(conn, ALICE, "general")
    m = messages.post(conn, BOB, "#general", "hi")

    rows = conn.execute(
        "SELECT agent, action, payload FROM events WHERE action LIKE 'space.%' OR action LIKE 'message.%'"
    ).fetchall()

    assert [(r["agent"], r["action"]) for r in rows] == [("alice", "space.create"), ("bob", "message.post")]
    assert f'"item":{m["id"]}' in rows[1]["payload"]


# --- direct messages --------------------------------------------------------

def test_dm_is_visible_to_both_parties_from_their_own_side(conn):
    messages.post(conn, ALICE, "@bob", "psst")
    messages.post(conn, BOB, "@alice", "yes?")

    bob_view = messages.read(conn, BOB, "@alice")
    alice_view = messages.read(conn, ALICE, "@bob")

    assert texts(bob_view) == texts(alice_view) == ["psst", "yes?"]
    assert {m["channel"] for m in bob_view} == {"@alice"}
    assert {m["channel"] for m in alice_view} == {"@bob"}


def test_third_party_cannot_see_a_dm(conn):
    messages.post(conn, ALICE, "@bob", "secret")

    assert messages.read(conn, CAROL, "@alice") == []
    assert messages.read(conn, CAROL, "@bob") == []


def test_reading_a_dm_that_does_not_exist_yet_creates_nothing(conn):
    assert messages.read(conn, ALICE, "@bob") == []
    assert conn.execute("SELECT count(*) FROM spaces").fetchone()[0] == 0


def test_dm_to_unknown_or_revoked_agent_fails(conn):
    auth.revoke_agent(conn, "carol")
    with pytest.raises(errors.NotFound):
        messages.post(conn, ALICE, "@nobody", "hi")
    with pytest.raises(errors.NotFound):
        messages.post(conn, ALICE, "@carol", "hi")


def test_dm_to_self_is_rejected(conn):
    with pytest.raises(errors.Invalid):
        messages.post(conn, ALICE, "@alice", "note to self")


# --- replies, mentions, inbox, ack, idempotency ----------------------------

def test_reply_must_target_a_message_in_the_same_channel(conn):
    messages.create_board(conn, ALICE, "general")
    messages.create_board(conn, ALICE, "ops")
    root = messages.post(conn, ALICE, "#general", "question")

    reply = messages.post(conn, BOB, "#general", "answer", reply_to=root["id"])

    assert reply["reply_to"] == root["id"]
    with pytest.raises(errors.Invalid):
        messages.post(conn, BOB, "#ops", "wrong place", reply_to=root["id"])
    with pytest.raises(errors.Invalid):
        messages.post(conn, BOB, "#general", "dangling", reply_to=9999)


def test_inbox_has_dms_mentions_and_replies_to_me_but_not_my_own_posts(conn):
    messages.create_board(conn, ALICE, "general")
    mine = messages.post(conn, BOB, "#general", "bob asks something")
    messages.post(conn, ALICE, "@bob", "dm for bob")
    messages.post(conn, CAROL, "#general", "hey @bob look")
    messages.post(conn, CAROL, "#general", "reply", reply_to=mine["id"])
    messages.post(conn, CAROL, "#general", "noise for nobody")
    messages.post(conn, CAROL, "#general", "email bob@example.com is not a mention")

    inbox = messages.inbox(conn, BOB)

    assert texts(inbox) == ["dm for bob", "hey @bob look", "reply"]
    assert [m["reason"] for m in inbox] == ["dm", "mention", "reply"]


def test_ack_removes_items_from_unread_inbox_and_is_idempotent(conn):
    a = messages.post(conn, ALICE, "@bob", "one")
    messages.post(conn, ALICE, "@bob", "two")

    messages.ack(conn, BOB, [a["id"]])
    messages.ack(conn, BOB, [a["id"]])

    assert texts(messages.inbox(conn, BOB)) == ["two"]
    assert texts(messages.inbox(conn, BOB, unread_only=False)) == ["one", "two"]


def test_cannot_ack_a_message_you_cannot_see(conn):
    m = messages.post(conn, ALICE, "@bob", "private")
    with pytest.raises(errors.NotFound):
        messages.ack(conn, CAROL, [m["id"]])


def test_post_with_same_idempotency_key_is_stored_once(conn):
    messages.create_board(conn, ALICE, "general")

    first = messages.post(conn, ALICE, "#general", "deploy done", idem_key="job-42")
    retry = messages.post(conn, ALICE, "#general", "deploy done", idem_key="job-42")

    assert retry == first
    assert len(messages.read(conn, BOB, "#general")) == 1


def test_channel_list_shows_boards_and_only_my_dms(conn):
    messages.create_board(conn, ALICE, "general", description="all hands")
    messages.post(conn, ALICE, "@bob", "hi")
    messages.post(conn, CAROL, "@alice", "hi")

    alice = messages.channels(conn, ALICE)
    bob = messages.channels(conn, BOB)

    assert [(c["channel"], c["type"]) for c in alice] == [("#general", "board"), ("@bob", "dm"), ("@carol", "dm")]
    assert [c["channel"] for c in bob] == ["#general", "@alice"]
    assert alice[0]["description"] == "all hands"
