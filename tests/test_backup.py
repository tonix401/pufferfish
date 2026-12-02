"""pufferfish backup: consistent snapshot, verified file mirror, pruning, restore."""

import hashlib
import json
import sqlite3
import time

import pytest

from pufferfish import auth, backup, cli, db, documents, spaces
from pufferfish.auth import Agent

ALICE = Agent("alice", ["read", "write"])


@pytest.fixture
def store(tmp_path):
    path = tmp_path / "data" / "pufferfish.db"
    path.parent.mkdir()
    conn = db.connect(path)
    auth.create_agent(conn, "alice", scopes=ALICE.scopes)
    spaces.create(conn, ALICE, "docs", type="document_list")
    files = path.parent / "files"
    for name, data in (("a.md", b"# one"), ("b.md", b"# two")):
        p = documents.prepare(name, data)
        documents.store_file(files, p)
        documents.add(conn, ALICE, "#docs", p, files_dir=files)
    conn.close()
    return path


def test_backup_copies_database_and_files(store, tmp_path):
    info = backup.run(store, tmp_path / "out")
    snap = tmp_path / "out" / info["snapshot"]
    c = sqlite3.connect(snap)
    assert c.execute("SELECT count(*) FROM items").fetchone()[0] == info["items"] == 2
    assert c.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    c.close()
    assert info["files_copied"] == 2 and info["ok"]
    for blob in (tmp_path / "out" / "files").rglob("*"):
        if blob.is_file():
            assert hashlib.sha256(blob.read_bytes()).hexdigest() == blob.name
    assert json.loads((tmp_path / "out" / "LATEST.json").read_text())["snapshot"] == info["snapshot"]


def test_second_run_copies_no_files_again(store, tmp_path):
    backup.run(store, tmp_path / "out")
    time.sleep(1.1)
    again = backup.run(store, tmp_path / "out")
    assert again["files_copied"] == 0 and again["files_present"] == 2


def test_old_snapshots_are_pruned(store, tmp_path):
    for _ in range(3):
        backup.run(store, tmp_path / "out", keep=2)
        time.sleep(1.1)
    assert len(list((tmp_path / "out").glob("pufferfish-*.db"))) == 2


def test_a_document_without_its_file_is_reported(store, tmp_path):
    for blob in (store.parent / "files").rglob("*"):
        if blob.is_file():
            blob.unlink()
            break
    info = backup.run(store, tmp_path / "out")
    assert info["ok"] is False and len(info["files_missing"]) == 1


def test_cli_exit_codes(store, tmp_path, capsys):
    assert cli.main(["--db", str(store), "backup", "--to", str(tmp_path / "out")]) == 0
    assert "2 copied" in capsys.readouterr().out
    assert cli.main(["--db", str(tmp_path / "nope.db"), "backup", "--to", str(tmp_path / "o2")]) == 1


def test_a_restored_snapshot_opens_and_serves_its_documents(store, tmp_path):
    info = backup.run(store, tmp_path / "out")
    restored = tmp_path / "restored"
    restored.mkdir()
    (restored / "pufferfish.db").write_bytes((tmp_path / "out" / info["snapshot"]).read_bytes())
    import shutil
    shutil.copytree(tmp_path / "out" / "files", restored / "files")
    conn = db.connect(restored / "pufferfish.db")
    row = conn.execute("SELECT id FROM items WHERE json_extract(body, '$.filename') = 'a.md'").fetchone()
    path, name, mime = documents.file_info(conn, None, row[0], restored / "files")
    assert path.read_bytes() == b"# one" and name == "a.md"
    conn.close()
