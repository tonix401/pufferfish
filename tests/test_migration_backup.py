"""A schema upgrade of an existing database is preceded by a copy of it."""

import sqlite3
import time

import pytest

from pufferfish import db


def old_db(path, version):
    c = sqlite3.connect(path)
    for v, script in enumerate(db.MIGRATIONS[:version], start=1):
        for stmt in db._split(script):
            c.execute(stmt)
        c.execute(f"PRAGMA user_version = {v}")
    c.commit()
    c.close()


def test_a_fresh_database_needs_no_backup(tmp_path):
    db.connect(tmp_path / "pf.db").close()
    assert not (tmp_path / "backups").exists()


def test_upgrading_keeps_a_copy_at_the_old_version(tmp_path):
    old_db(tmp_path / "pf.db", len(db.MIGRATIONS) - 2)
    c = db.connect(tmp_path / "pf.db")
    assert c.execute("PRAGMA user_version").fetchone()[0] == len(db.MIGRATIONS)
    c.close()
    (backup,) = (tmp_path / "backups").glob("pf-pre-migration-*.db")
    b = sqlite3.connect(backup)
    assert b.execute("PRAGMA user_version").fetchone()[0] == len(db.MIGRATIONS) - 2
    b.close()


def test_an_up_to_date_database_is_not_copied_again(tmp_path):
    old_db(tmp_path / "pf.db", len(db.MIGRATIONS) - 1)
    db.connect(tmp_path / "pf.db").close()
    db.connect(tmp_path / "pf.db").close()
    assert len(list((tmp_path / "backups").glob("*.db"))) == 1


def test_only_the_newest_backups_are_kept(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "KEEP_MIGRATION_BACKUPS", 2)
    old_db(tmp_path / "pf.db", len(db.MIGRATIONS) - 1)
    for _ in range(4):
        c = sqlite3.connect(tmp_path / "pf.db")
        db._backup_before_migrating(c, len(db.MIGRATIONS) - 1)
        c.close()
        time.sleep(1.1)  # file names carry seconds
    assert len(list((tmp_path / "backups").glob("*.db"))) == 2


def test_no_migration_when_the_backup_cannot_be_made(tmp_path):
    old_db(tmp_path / "pf.db", len(db.MIGRATIONS) - 1)
    (tmp_path / "backups").write_text("a file where the folder should be")
    with pytest.raises(RuntimeError, match="pre-migration backup failed"):
        db.connect(tmp_path / "pf.db")
    c = sqlite3.connect(tmp_path / "pf.db")
    assert c.execute("PRAGMA user_version").fetchone()[0] == len(db.MIGRATIONS) - 1  # untouched
    c.close()
