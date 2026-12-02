"""Dashboard writes: guarded like the upload, acting as ui:<user>, through the same rules as the agents' tools."""

import pytest
from starlette.testclient import TestClient
from test_ui import BASE, cfg, login_as  # noqa: F401  (fixtures)

from pufferfish import auth, db, items, notes, server, spaces
from pufferfish.auth import Agent

ALICE = Agent("alice", ["read", "write"])
GOOD = {"Origin": BASE, "X-CSRF-Token": "t"}


@pytest.fixture
def store(tmp_path):
    s = db.Store(tmp_path / "pf.db")
    auth.create_agent(s.conn, "alice", scopes=["read", "write"])
    spaces.create(s.conn, ALICE, "kb", type="note_list")
    spaces.create(s.conn, ALICE, "secret", type="note_list", visibility="private")
    spaces.create(s.conn, ALICE, "chores", type="todo_list")
    spaces.create(s.conn, ALICE, "general", type="board")
    yield s
    s.close()


@pytest.fixture
def ui(store, cfg):  # noqa: F811
    app = server.build_app(store, public_url=BASE, ui=cfg)
    with TestClient(app, base_url=BASE, follow_redirects=False) as c:
        login_as(c, cfg)
        yield c


def post(ui, path, data, headers=GOOD):
    return ui.post("/ui/api/" + path, json=data, headers=headers)


def test_every_write_needs_session_origin_and_csrf(ui):
    for path in ("items", "items/1/update", "items/1/restore", "notes/save", "notes/delete", "spaces/create",
                 "spaces/1/archive", "chats/1/post", "sessions/create", "sessions/1/cancel", "sessions/1/message",
                 "session-approvals/1/decide"):
        assert post(ui, path, {}, headers={"Origin": BASE}).status_code == 403, path
        assert post(ui, path, {}, headers={"Origin": "https://evil.example", "X-CSRF-Token": "t"}).status_code == 403
    ui.cookies.clear()
    assert post(ui, "notes/save", {"space": "#kb", "path": "a.md"}).status_code == 401


def test_create_edit_move_and_delete_a_note(ui, store):
    made = post(ui, "notes/save", {"space": "#kb", "path": "inbox/Idea.md", "content": "# Idea"}).json()
    post(ui, "notes/save", {"space": "#kb", "path": "index.md", "content": "see [[Idea]]"})
    saved = post(ui, "notes/save", {"space": "#kb", "path": "inbox/Idea.md", "new_path": "projects/Big Idea.md",
                                    "content": "# Big idea", "expected_version": 1})
    stale = post(ui, "notes/save", {"space": "#kb", "path": "projects/Big Idea.md", "content": "x", "expected_version": 1})
    tree = ui.get("/ui/api/notes/tree", params={"space": "#kb"}).json()

    assert saved.status_code == 200 and saved.json()["version"] == 3  # moved (v2), then written (v3)
    assert stale.status_code == 409 and "changed meanwhile" in stale.json()["error"]
    assert notes.view(store.conn, ALICE, "#kb", "index.md")["content"] == "see [[Big Idea]]"
    assert [n["path"] for n in tree["notes"]] == ["index.md", "projects/Big Idea.md"]
    assert items.get(store.conn, ALICE, made["id"])["created_by"] == "ui:tom"

    post(ui, "notes/delete", {"space": "#kb", "path": "projects/Big Idea.md"})
    tree = ui.get("/ui/api/notes/tree", params={"space": "#kb"}).json()
    assert [n["path"] for n in tree["deleted"]] == ["projects/Big Idea.md"]
    undo = post(ui, f"items/{made['id']}/update", {"expected_version": 4, "status": "open"})
    assert undo.status_code == 200 and notes.view(store.conn, ALICE, "#kb", "projects/Big Idea.md")["version"] == 5


def test_undelete_refuses_when_the_path_was_taken(ui):
    a = post(ui, "notes/save", {"space": "#kb", "path": "a.md", "content": "one"}).json()
    post(ui, "notes/delete", {"space": "#kb", "path": "a.md"})
    post(ui, "notes/save", {"space": "#kb", "path": "a.md", "content": "two"})
    r = post(ui, f"items/{a['id']}/update", {"expected_version": 2, "status": "open"})
    assert r.status_code == 409 and "move it first" in r.json()["error"]


def test_versions_diff_and_restore(ui, store):
    a = post(ui, "notes/save", {"space": "#kb", "path": "a.md", "content": "one"}).json()
    post(ui, "notes/save", {"space": "#kb", "path": "a.md", "content": "two", "expected_version": 1})

    revs = ui.get(f"/ui/api/items/{a['id']}/revisions").json()
    r = post(ui, f"items/{a['id']}/restore", {"version": 1, "expected_version": 2})

    assert [(x["version"], x["body"]["content"], x["current"]) for x in revs] == [(2, "two", True), (1, "one", False)]
    assert r.status_code == 200 and notes.view(store.conn, ALICE, "#kb", "a.md")["content"] == "one"
    assert post(ui, f"items/{a['id']}/restore", {"version": 9, "expected_version": 3}).status_code == 404


def test_items_lists_and_boards(ui, store):
    todo = post(ui, "items", {"space": "#chores", "body": {"title": "Water plants", "priority": 2}, "assignee": "alice"})
    bad = post(ui, "items", {"space": "#chores", "body": {"priority": 9}})
    upd = post(ui, f"items/{todo.json()['id']}/update", {"expected_version": 1, "status": "done", "body": {"priority": None}})
    made = post(ui, "spaces/create", {"name": "uni", "type": "document_list", "visibility": "private",
                                      "members": {"alice": "writer"}})
    dup = post(ui, "spaces/create", {"name": "uni", "type": "board"})
    msg = post(ui, f"chats/{spaces.find_shared(store.conn, ALICE, '#general')['id']}/post", {"text": "hi @alice"})

    assert todo.status_code == 200 and todo.json()["assignee"] == "alice"
    assert bad.status_code == 400 and "invalid todo" in bad.json()["error"]
    assert upd.json()["status"] == "done" and "priority" not in upd.json()["body"]
    assert made.status_code == 200 and made.json()["visibility"] == "private" and dup.status_code == 409
    assert spaces.members(store.conn, ALICE, "#uni") == [{"agent": "alice", "role": "writer"}]
    assert msg.status_code == 200 and msg.json()["author"] == "ui:tom"
    archived = post(ui, f"spaces/{made.json()['id']}/archive", {})
    assert archived.json()["archived"] is True


def test_the_dashboard_may_write_private_spaces_but_not_agent_dms(ui, store):
    from pufferfish import messages

    auth.create_agent(store.conn, "bob", scopes=["read", "write"])
    dm = messages.post(store.conn, ALICE, "@bob", "psst")
    dm_space = store.conn.execute("SELECT space_id FROM items WHERE id = ?", (dm["id"],)).fetchone()[0]

    assert post(ui, "notes/save", {"space": "#secret", "path": "x.md", "content": "mine"}).status_code == 200
    r = post(ui, f"chats/{dm_space}/post", {"text": "hello"})
    assert r.status_code == 400 and "read-only" in r.json()["error"]


def test_bad_requests_are_explained(ui):
    assert ui.post("/ui/api/items", content=b"not json", headers=GOOD).json()["error"] == "the request is not JSON"
    assert post(ui, "items/1/update", {}).status_code == 400
    assert post(ui, "notes/save", {"space": "#chores", "path": "a.md"}).status_code == 400


def test_agents_cannot_pose_as_the_dashboard():
    from pufferfish import errors

    assert not auth.NAME_RE.match("ui:tom")
    c = db.connect(":memory:")
    try:
        with pytest.raises((auth.AuthError, errors.Invalid)):
            auth.create_agent(c, "ui:tom", scopes=["read"])
    finally:
        c.close()


def test_the_dashboard_decides_approvals_and_lists_triggers(ui, store):
    from pufferfish import processes, triggers

    spaces.create(store.conn, ALICE, "weekly", type="process", definition={"steps": [
        {"id": "ok", "title": "Publish?", "approval": True, "description": "Send it"}]})
    triggers.create(store.conn, ALICE, "#weekly", "mon", "schedule", {"cron": "0 7 * * 1"})
    run = processes.start(store.conn, ALICE, "#weekly", "wk 49")["run"]["id"]
    seen = ui.get("/ui/api/approvals").json()
    listed = next(p for p in ui.get("/ui/api/processes").json() if p["label"] == "#weekly")
    bad = post(ui, f"runs/{run}/decide", {"step": "ok", "decision": "maybe"})
    done = post(ui, f"runs/{run}/decide", {"step": "ok", "decision": "approve", "comment": "ok"})

    assert [(a["run"], a["step"], a["description"]) for a in seen] == [(run, "ok", "Send it")]
    assert [t["name"] for t in listed["triggers"]] == ["mon"]
    assert bad.status_code == 400 and done.json()["run"]["status"] == "done"
    assert ui.get("/ui/api/approvals").json() == []


def test_the_inbox_lists_agent_note_edits_until_reviewed(ui, store):
    from pufferfish import auth as a, notes

    bob = Agent("bob", ["read", "write"])
    a.create_agent(store.conn, "bob", scopes=bob.scopes)
    notes.write(store.conn, bob, "#kb", "plan.md", "# Plan\none")
    notes.write(store.conn, bob, "#kb", "plan.md", "# Plan\none\ntwo", expected_version=1)
    notes.write(store.conn, bob, "#kb", "fresh.md", "# Fresh")
    post(ui, "notes/save", {"space": "#kb", "path": "mine.md", "content": "by the dashboard"})   # ui:tom is not reviewed

    inbox = ui.get("/ui/api/inbox").json()
    edits = {e["path"]: e for e in inbox["review"]["edits"]}
    assert set(edits) == {"plan.md", "fresh.md"}
    plan = edits["plan.md"]
    assert plan["agents"] == ["bob"] and plan["changes"] == 2 and plan["created"] and plan["current_version"] == 2
    assert edits["fresh.md"]["before_version"] is None and inbox["approvals"] == [] and inbox["chain"]["ok"]

    done = post(ui, "review/done", {"seq": plan["last_seq"], "item": plan["item"]})   # one note: the others stay
    after = {e["path"] for e in ui.get("/ui/api/inbox").json()["review"]["edits"]}
    assert done.json()["reviewed_seq"] == plan["last_seq"] and after == {"fresh.md"}
    assert post(ui, "review/done", {"seq": 1, "item": plan["item"]}).json()["reviewed_seq"] == plan["last_seq"]  # never back
    assert post(ui, "review/done", {}).status_code == 400
    notes.write(store.conn, bob, "#kb", "plan.md", "# Plan\nthree", expected_version=2)            # a new edit shows again
    assert {e["path"] for e in ui.get("/ui/api/inbox").json()["review"]["edits"]} == {"plan.md", "fresh.md"}
    post(ui, "review/done", {"seq": inbox["review"]["head"] + 99})                                 # everything
    assert ui.get("/ui/api/inbox").json()["review"]["edits"] == []


def test_review_knows_the_version_before_an_edit_and_deleted_notes(ui, store):
    from pufferfish import auth as a, notes

    bob = Agent("bob", ["read", "write"])
    a.create_agent(store.conn, "bob", scopes=bob.scopes)
    notes.write(store.conn, ALICE, "#kb", "old.md", "# Old\nv1")
    head = store.conn.execute("SELECT max(seq) FROM events").fetchone()[0]
    post(ui, "review/done", {"seq": head})
    notes.write(store.conn, bob, "#kb", "old.md", "# Old\nv2", expected_version=1)
    notes.delete(store.conn, bob, "#kb", "old.md")
    (e,) = ui.get("/ui/api/inbox").json()["review"]["edits"]
    assert e["before_version"] == 1 and e["deleted"] is True and e["created"] is False


def test_the_dashboard_reports_its_modules(ui):
    me = ui.get("/ui/api/me").json()
    assert me["modules"] == ["core", "knowledge", "work", "automation", "admin"] and me["notes_space"] == "knowledge"
