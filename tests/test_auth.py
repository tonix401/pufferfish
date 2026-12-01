import pytest

from pufferfish import auth, db


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path / "pf.db")
    yield c
    c.close()


def test_created_key_authenticates_its_agent(conn):
    key = auth.create_agent(conn, "alice", scopes=["read", "write"])

    agent = auth.lookup(conn, key)
    assert agent is not None

    assert key.startswith("pf_")
    assert agent.name == "alice"
    assert agent.scopes == ["read", "write"]


def test_only_a_hash_of_the_key_is_stored(conn):
    key = auth.create_agent(conn, "alice", scopes=["read"])

    dump = "\n".join(conn.iterdump())

    assert key not in dump
    assert key[3:] not in dump


def test_unknown_and_revoked_keys_are_rejected(conn):
    key = auth.create_agent(conn, "alice", scopes=["read"])
    assert auth.lookup(conn, "pf_nope") is None

    auth.revoke_agent(conn, "alice", by="admin")

    assert auth.lookup(conn, key) is None


def test_agent_names_are_unique(conn):
    auth.create_agent(conn, "alice", scopes=["read"])
    with pytest.raises(auth.AuthError, match="exists"):
        auth.create_agent(conn, "alice", scopes=["read"])


def test_unknown_scope_is_rejected(conn):
    with pytest.raises(auth.AuthError, match="scope"):
        auth.create_agent(conn, "alice", scopes=["root"])


def test_agent_lifecycle_is_audited(conn):
    auth.create_agent(conn, "alice", scopes=["read"], by="admin")
    auth.revoke_agent(conn, "alice", by="admin")

    rows = conn.execute("SELECT agent, action, target FROM events ORDER BY seq").fetchall()

    assert [tuple(r) for r in rows] == [
        ("admin", "agent.create", "agent:alice"),
        ("admin", "agent.revoke", "agent:alice"),
    ]


async def test_token_verifier_maps_key_to_access_token(tmp_path, conn):
    key = auth.create_agent(conn, "alice", scopes=["read", "write"])
    store = db.Store(tmp_path / "pf.db")
    verifier = auth.ApiKeyVerifier(store)

    tok = await verifier.verify_token(key)
    bad = await verifier.verify_token("pf_wrong")
    store.close()
    assert tok is not None

    assert tok.client_id == "alice"
    assert tok.scopes == ["read", "write"]
    assert bad is None


@pytest.mark.parametrize("name", ["", "Alice", "a b", "@bob", "x" * 65])
def test_agent_names_must_be_addressable(conn, name):
    with pytest.raises(auth.AuthError, match="name"):
        auth.create_agent(conn, name, scopes=["read"])
