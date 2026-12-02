"""Notes: a knowledge base of Markdown files by path, with history, edits, moves that fix links, and import/export."""

import os
import subprocess
import sys
from pathlib import Path

import pytest
from test_server_messaging import error_text

from pufferfish import auth, db, errors, items, notes, search, spaces
from pufferfish.auth import Agent

ALICE = Agent("alice", ["read", "write"])
BOB = Agent("bob", ["read", "write"])
UI = Agent("ui:tom", ["read", "write", "admin"])


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path / "pf.db")
    for a in (ALICE, BOB):
        auth.create_agent(c, a.name, scopes=a.scopes)
    spaces.create(c, ALICE, "kb", type="note_list")
    yield c
    c.close()


def w(conn, path, content, **kw):
    return notes.write(conn, ALICE, "#kb", path, content, **kw)


# ---------------------------------------------------------------- paths and reading


def test_paths_are_normalised_and_checked():
    assert notes.norm_path("/projects/Ideas") == "projects/Ideas.md"
    assert notes.norm_path("a\\b.md") == "a/b.md"
    for bad in ("", "../etc/passwd", "a//b.md", "a/./b.md", "a\x00.md"):
        with pytest.raises(errors.Invalid):
            notes.norm_path(bad)


def test_write_then_view_a_note_and_its_folders(conn):
    made = w(conn, "projects/pufferfish.md", "---\ntags: [mcp]\n---\n# Pufferfish\nAn MCP server.")
    w(conn, "projects/old/2024.md", "old")
    w(conn, "inbox.md", "todo")

    note = notes.view(conn, ALICE, "#kb", "projects/pufferfish")
    top = notes.view(conn, ALICE, "#kb", "")
    sub = notes.view(conn, ALICE, "#kb", "projects/")

    assert made["created"] is True and made["title"] == "pufferfish"
    assert note["content"].startswith("---\ntags: [mcp]") and note["version"] == 1 and note["lines"] == 5
    assert top["folders"] == [{"path": "projects", "notes": 2}] and [n["path"] for n in top["notes"]] == ["inbox.md"]
    assert sub["folders"] == [{"path": "projects/old", "notes": 1}]
    assert [n["path"] for n in sub["notes"]] == ["projects/pufferfish.md"] and "content" not in sub["notes"][0]
    assert notes.view(conn, ALICE, "#kb", "projects/pufferfish.md", start_line=4, end_line=5)["content"] == "# Pufferfish\nAn MCP server."


def test_unknown_paths_suggest_what_was_meant(conn):
    w(conn, "reference/Homelab Backups.md", "borg")

    with pytest.raises(errors.NotFound, match="did you mean reference/Homelab Backups.md"):
        notes.view(conn, ALICE, "#kb", "Homelab Backups.md")
    with pytest.raises(errors.NotFound):
        notes.view(conn, ALICE, "#kb", "nowhere/")


def test_only_note_lists_hold_notes(conn):
    spaces.create(conn, ALICE, "chores", type="todo_list")
    with pytest.raises(errors.Invalid, match="note list"):
        notes.view(conn, ALICE, "#chores", "")


# ---------------------------------------------------------------- writing


def test_overwriting_needs_the_version_you_read(conn):
    w(conn, "a.md", "one")
    with pytest.raises(errors.Conflict, match="expected_version=1"):
        w(conn, "a.md", "two")
    w(conn, "a.md", "two", expected_version=1)
    with pytest.raises(errors.Conflict, match="version 2"):
        w(conn, "a.md", "three", expected_version=1)
    assert notes.view(conn, ALICE, "#kb", "a.md")["content"] == "two"


def test_edit_replaces_one_unique_piece_or_appends(conn):
    w(conn, "log.md", "# Log\n- first\n- first again\n")

    notes.edit(conn, ALICE, "#kb", "log.md", "", "- second")
    notes.edit(conn, ALICE, "#kb", "log.md", "- first again", "- first, again")

    assert notes.view(conn, ALICE, "#kb", "log.md")["content"] == "# Log\n- first\n- first, again\n- second"
    with pytest.raises(errors.Invalid, match="occurs 2 times"):
        notes.edit(conn, ALICE, "#kb", "log.md", "first", "x")
    with pytest.raises(errors.Invalid, match="does not occur"):
        notes.edit(conn, ALICE, "#kb", "log.md", "third", "x")


def test_every_version_is_kept_and_readable(conn):
    w(conn, "a.md", "one")
    w(conn, "a.md", "two", expected_version=1)
    notes.edit(conn, BOB, "#kb", "a.md", "two", "three")

    hist = notes.history(conn, ALICE, "#kb", "a.md")

    assert [(h["version"], h["agent"], h["chars"]) for h in hist] == [(3, "bob", 5), (2, "alice", 3), (1, "alice", 3)]
    assert notes.view(conn, ALICE, "#kb", "a.md", version=1)["content"] == "one"
    item = notes.view(conn, ALICE, "#kb", "a.md")["id"]
    items.restore(conn, ALICE, item, version=1, expected_version=3)
    assert notes.view(conn, ALICE, "#kb", "a.md")["content"] == "one"
    assert notes.history(conn, ALICE, "#kb", "a.md")[0]["version"] == 4


def test_delete_archives_and_frees_the_path(conn):
    w(conn, "gone.md", "secret plans")

    notes.delete(conn, ALICE, "#kb", "gone.md")

    assert notes.view(conn, ALICE, "#kb", "")["notes"] == []
    assert search.run_search(conn, ALICE, "secret plans", mode="text")["results"] == []
    assert w(conn, "gone.md", "new start")["created"] is True


def test_move_renames_and_fixes_links_in_other_notes(conn):
    w(conn, "Backups.md", "# Backups")
    w(conn, "index.md", "See [[Backups]], [[backups|the backups]] and [[Backups#Restore]]. `[[Backups]]` stays.")
    w(conn, "other.md", "Nothing here [[Elsewhere]]")

    out = notes.move(conn, ALICE, "#kb", "Backups.md", "ops/Homelab Backups.md")

    assert out["links_updated"] == 1 and out["title"] == "Homelab Backups"
    assert notes.view(conn, ALICE, "#kb", "index.md")["content"] == (
        "See [[Homelab Backups]], [[Homelab Backups|the backups]] and [[Homelab Backups#Restore]]. `[[Backups]]` stays.")
    assert notes.view(conn, ALICE, "#kb", "other.md")["version"] == 1
    with pytest.raises(errors.NotFound):
        notes.view(conn, ALICE, "#kb", "Backups.md")
    search.sync(conn)
    assert [b["id"] for b in search.links(conn, ALICE, out["id"])["backlinks"]] == [notes.view(conn, ALICE, "#kb", "index.md")["id"]]


def test_move_refuses_to_overwrite(conn):
    w(conn, "a.md", "a")
    w(conn, "b.md", "b")
    with pytest.raises(errors.Conflict):
        notes.move(conn, ALICE, "#kb", "a.md", "b.md")


def test_private_note_lists_and_the_dashboard_user(conn):
    spaces.create(conn, ALICE, "diary", type="note_list", visibility="private")
    notes.write(conn, ALICE, "#diary", "today.md", "dear diary")

    with pytest.raises(errors.NotFound):
        notes.view(conn, BOB, "#diary", "today.md")
    with pytest.raises(errors.NotFound):
        notes.write(conn, BOB, "#diary", "x.md", "x")
    assert notes.view(conn, UI, "#diary", "today.md")["content"] == "dear diary"  # the dashboard sees everything
    notes.edit(conn, UI, "#diary", "today.md", "dear", "Dear")


def test_existing_note_items_with_a_folder_field_still_work(conn):
    with db.tx(conn):
        items.insert(conn, ALICE, spaces.find_shared(conn, ALICE, "#kb"), "note",
                     {"path": "a/b.md", "title": "b", "folder": "a", "content": "imported"})
    notes.edit(conn, ALICE, "#kb", "a/b.md", "imported", "edited")
    assert notes.view(conn, ALICE, "#kb", "a/")["notes"][0]["title"] == "b"


# ---------------------------------------------------------------- over MCP and the command line


@pytest.fixture
def kb(hub):
    spaces.create(hub["conn"], ALICE, "knowledge", type="note_list")


async def test_note_tools_default_to_the_knowledge_list(connect, kb):
    async with connect("alice") as c:
        made = (await c.call_tool("note_write", {"path": "ideas.md", "content": "# Ideas\n- one"})).structured_content
        await c.call_tool("note_edit", {"path": "ideas.md", "old_str": "", "new_str": "- two"})
        read = (await c.call_tool("note_view", {"path": "ideas"})).structured_content
        listing = (await c.call_tool("note_view", {})).structured_content
        hist = (await c.call_tool("note_history", {"path": "ideas.md"})).structured_content
        clash = await c.call_tool("note_write", {"path": "ideas.md", "content": "x"})
        moved = (await c.call_tool("note_move", {"path": "ideas.md", "new_path": "archive/ideas.md"})).structured_content
        found = (await c.call_tool("search_items", {"query": "ideas", "mode": "text"})).structured_content
        gone = (await c.call_tool("note_delete", {"path": "archive/ideas.md"})).structured_content

    assert made["created"] and read["content"] == "# Ideas\n- one\n- two" and read["version"] == 2
    assert listing["notes"][0]["path"] == "ideas.md"
    assert [h["version"] for h in hist["result"]] == [2, 1]
    assert clash.is_error and "expected_version=2" in error_text(clash)
    assert moved["path"] == "archive/ideas.md" and found["results"][0]["path"] == "archive/ideas.md"
    assert gone["deleted"] is True


async def test_read_only_keys_cannot_write_notes(connect, kb):
    async with connect("viewer") as c:
        r = await c.call_tool("note_write", {"path": "x.md", "content": "x"})
    assert r.is_error and "FORBIDDEN" in error_text(r)


def cli(hub, *args):
    env = {**os.environ, "PUFFERFISH_KEY": hub["keys"]["alice"]}
    return subprocess.run([Path(sys.executable).with_name("pufferfish"), "notes", "--url", hub["url"], *args],
                          env=env, capture_output=True, text=True, timeout=60)


def test_import_is_an_upsert_and_export_round_trips(hub, kb, tmp_path):
    src = tmp_path / "vault"
    (src / "reference").mkdir(parents=True)
    (src / ".obsidian").mkdir()
    (src / "skills").mkdir()
    (src / "Home.md").write_text("---\ndate: 2026-12-02\n---\nSee [[Backups]]")
    (src / "reference" / "Backups.md").write_text("# Backups\nborg")
    (src / ".obsidian" / "workspace.md").write_text("ignored")
    (src / "skills" / "x.md").write_text("excluded")

    first = cli(hub, "import", str(src), "--exclude", "skills/")
    (src / "Home.md").write_text("changed")
    (src / "reference" / "Backups.md").unlink()
    dry = cli(hub, "import", str(src), "--exclude", "skills/", "--delete", "--dry-run")
    second = cli(hub, "import", str(src), "--exclude", "skills/", "--delete")
    out = tmp_path / "out"
    exported = cli(hub, "export", str(out))

    assert first.returncode == 0, first.stderr
    assert "2 files: 2 created, 0 updated, 0 unchanged" in first.stdout
    assert "1 would be updated" in dry.stdout and "1 would be deleted" in dry.stdout
    assert "1 updated" in second.stdout and "1 deleted" in second.stdout
    assert exported.returncode == 0 and sorted(p.relative_to(out).as_posix() for p in out.rglob("*.md")) == ["Home.md"]
    assert (out / "Home.md").read_text() == "changed"
