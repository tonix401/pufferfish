from pufferfish import auth, db, messages, spaces
from pufferfish.auth import Agent


def test_older_database_is_upgraded_in_place(tmp_path, monkeypatch):
    path = tmp_path / "pf.db"
    full = list(db.MIGRATIONS)

    monkeypatch.setattr(db, "MIGRATIONS", full[:2])  # an M1-era database
    old = db.connect(path)
    auth.create_agent(old, "alice", scopes=["read", "write"])
    messages.create_board(old, Agent("alice", ["read", "write"]), "general")
    old.close()

    monkeypatch.setattr(db, "MIGRATIONS", full)
    new = db.connect(path)

    assert new.execute("PRAGMA user_version").fetchone()[0] == len(full)
    assert [c["channel"] for c in spaces.channels(new, Agent("alice", ["read"]))] == ["#general"]
    new.close()
