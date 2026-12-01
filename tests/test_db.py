from pufferfish import db, items, spaces
from pufferfish.auth import Agent

ALICE = Agent("alice", ["read", "write"])


def test_m2_database_is_upgraded_in_place(tmp_path, monkeypatch):
    path = tmp_path / "pf.db"
    full = list(db.MIGRATIONS)

    # Build an M2-era database (3 migrations) with rows as M2 code wrote them.
    monkeypatch.setattr(db, "MIGRATIONS", full[:3])
    old = db.connect(path)
    ts = "2026-12-01T12:00:00.000000+00:00"
    old.executescript(f"""
        INSERT INTO agents (name, key_hash, scopes, created_at) VALUES ('alice', 'h1', 'read write', '{ts}');
        INSERT INTO agents (name, key_hash, scopes, created_at) VALUES ('bob', 'h2', 'read write', '{ts}');
        INSERT INTO spaces (id, type, name, visibility, created_by, created_at)
            VALUES (1, 'board', 'general', 'public', 'alice', '{ts}');
        INSERT INTO spaces (id, type, name, visibility, created_by, created_at)
            VALUES (2, 'todo_list', 'chores', 'public', 'alice', '{ts}');
        INSERT INTO spaces (id, type, name, visibility, created_by, created_at)
            VALUES (3, 'dm', 'alice,bob', 'members', 'alice', '{ts}');
        INSERT INTO members (space_id, agent, role) VALUES (3, 'alice', 'member'), (3, 'bob', 'member');
        INSERT INTO items (space_id, body, status, created_by, created_at, updated_at)
            VALUES (2, '{{"title":"old chore"}}', 'open', 'alice', '{ts}', '{ts}');
    """)
    old.close()

    monkeypatch.setattr(db, "MIGRATIONS", full)
    new = db.connect(path)

    assert new.execute("PRAGMA user_version").fetchone()[0] == len(full)
    chans = {c["channel"]: c for c in spaces.channels(new, ALICE)}
    assert (chans["#chores"]["type"], chans["#chores"]["item_type"]) == ("list", "todo")
    assert chans["#general"]["type"] == "board" and "@bob" in chans
    assert {r[0] for r in new.execute("SELECT role FROM members")} == {"writer"}
    assert items.query(new, ALICE, "#chores")[0]["body"] == {"title": "old chore"}
    new.close()
