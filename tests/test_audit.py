import sqlite3

import pytest

from pufferfish import audit, db


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path / "pf.db")
    yield c
    c.close()


def test_events_form_a_hash_chain(conn):
    with db.tx(conn):
        e1 = audit.record(conn, agent="alice", action="post", target="space:1", payload={"text": "hi"})
        e2 = audit.record(conn, agent="bob", action="post", target="space:1", payload={"text": "yo"})

    assert e1.seq == 1 and e2.seq == 2
    assert e1.prev_hash == audit.GENESIS
    assert e2.prev_hash == e1.hash
    assert audit.verify(conn) == (True, None)


def test_verify_reports_first_tampered_event(conn):
    with db.tx(conn):
        for i in range(3):
            audit.record(conn, agent="a", action="x", target="t", payload={"i": i})

    # Bypass the append-only triggers the way an attacker with file access would.
    conn.execute("DROP TRIGGER events_no_update")
    conn.execute("UPDATE events SET payload = '{\"i\": 99}' WHERE seq = 2")

    assert audit.verify(conn) == (False, 2)


def test_events_table_rejects_update_and_delete(conn):
    with db.tx(conn):
        audit.record(conn, agent="a", action="x", target="t", payload={})

    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        conn.execute("UPDATE events SET agent = 'mallory'")
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        conn.execute("DELETE FROM events")


def test_failed_transaction_writes_no_event(conn):
    with pytest.raises(RuntimeError):
        with db.tx(conn):
            audit.record(conn, agent="a", action="x", target="t", payload={})
            raise RuntimeError("boom")

    assert conn.execute("SELECT count(*) FROM events").fetchone()[0] == 0
