import json

import pytest
from starlette.testclient import TestClient
from test_ui import BASE, cfg, login_as  # noqa: F401  (fixtures)

from pufferfish import auth, db, errors, items, server, sessions
from pufferfish.auth import Agent

RUNNER = Agent("runner-mre", ["read", "write"])
OTHER = Agent("runner-box", ["read", "write"])
UI = Agent("ui:tom", ["read", "write", "admin"])
GOOD = {"Origin": BASE, "X-CSRF-Token": "t"}


class Clock:
    def __init__(self):
        from datetime import datetime, timezone
        self.t = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)

    def __call__(self):
        return self.t

    def advance(self, seconds):
        from datetime import timedelta
        self.t += timedelta(seconds=seconds)


@pytest.fixture
def clock(monkeypatch):
    c = Clock()
    monkeypatch.setattr(items, "utcnow", c)
    return c


@pytest.fixture
def conn(tmp_path, clock):
    c = db.connect(tmp_path / "pf.db")
    for a in (RUNNER, OTHER):
        auth.create_agent(c, a.name, scopes=a.scopes)
    sessions.register_device(c, RUNNER, "mre", ["claude", "hermes"], ["readonly", "repo-edit"])
    yield c
    c.close()


def start(conn, **kw):
    args = {"runtime": "claude", "device": "mre", "profile": "readonly", "prompt": "list the repo"} | kw
    return sessions.create(conn, UI, **args)


def test_create_checks_the_device_runtime_and_profile(conn):
    with pytest.raises(errors.NotFound):
        start(conn, device="nope")
    with pytest.raises(errors.Invalid, match="profile"):
        start(conn, profile="yolo")
    with pytest.raises(errors.Invalid, match="does not offer"):
        start(conn, runtime="aider")
    with pytest.raises(errors.Invalid, match="prompt"):
        start(conn, prompt="  ")
    assert start(conn)["status"] == "queued"


def test_only_the_owning_runner_claims_and_writes(conn):
    s = start(conn)
    with pytest.raises(errors.Forbidden):
        sessions.claim(conn, OTHER, "mre")
    got = sessions.claim(conn, RUNNER, "mre")
    assert got["id"] == s["id"] and got["status"] == "running"
    assert sessions.claim(conn, RUNNER, "mre") is None
    with pytest.raises(errors.Forbidden):
        sessions.add_events(conn, OTHER, s["id"], [{"kind": "status", "payload": {}}])
    with pytest.raises(errors.Conflict):
        sessions.register_device(conn, OTHER, "mre", ["claude"], ["readonly"])


def test_events_nest_and_secrets_and_long_text_are_cleaned(conn):
    s = start(conn)
    sessions.claim(conn, RUNNER, "mre")
    out = sessions.add_events(conn, RUNNER, s["id"], [
        {"kind": "tool_call", "payload": {"name": "Bash", "input": {"command": "curl -H 'Authorization: Bearer abcdefghijklmnop1234' x"}}},
        {"kind": "subagent_start", "agent": "explorer", "payload": {"task": "look around"}},
        {"kind": "tool_result", "agent": "explorer", "parent_seq": 2, "payload": {"text": "x" * 9000}},
    ], external_id="abc")
    got = sessions.get(conn, s["id"])
    texts = json.dumps(got["events"])
    assert out["seqs"] == [3, 4, 5]  # 1 = the prompt, 2 = running
    assert "abcdefghijklmnop1234" not in texts and "[redacted]" in texts
    assert "more characters" in texts and got["external_id"] == "abc"
    assert [e["parent_seq"] for e in got["events"]][-1] == 2
    assert sessions.list_sessions(conn)[0]["subagents"] == 1
    with pytest.raises(errors.Invalid):
        sessions.add_events(conn, RUNNER, s["id"], [{"kind": "bogus", "payload": {}}])


def test_heartbeat_delivers_messages_once_and_cancel(conn, clock):
    s = start(conn)
    sessions.claim(conn, RUNNER, "mre", ttl_seconds=30)
    sessions.message(conn, UI, s["id"], "also check tests")
    first = sessions.heartbeat(conn, RUNNER, s["id"], ttl_seconds=30)
    assert [m["text"] for m in first["messages"]] == ["also check tests"] and not first["cancel"]
    assert sessions.heartbeat(conn, RUNNER, s["id"])["messages"] == []
    sessions.cancel(conn, UI, s["id"])
    assert sessions.heartbeat(conn, RUNNER, s["id"])["cancel"] is True
    assert sessions.finish(conn, RUNNER, s["id"], status="done")["status"] == "cancelled"  # cancel wins over done
    with pytest.raises(errors.Invalid):
        sessions.cancel(conn, UI, s["id"])


def test_cancel_of_a_queued_session_and_stale_runner(conn, clock):
    q = start(conn)
    assert sessions.cancel(conn, UI, q["id"])["status"] == "cancelled"
    assert sessions.claim(conn, RUNNER, "mre") is None
    r = start(conn)
    sessions.claim(conn, RUNNER, "mre", ttl_seconds=30)
    assert not sessions.get(conn, r["id"])["stale"]
    clock.advance(31)
    assert sessions.get(conn, r["id"])["stale"]


def test_approval_flow(conn):
    s = start(conn)
    sessions.claim(conn, RUNNER, "mre")
    ap = sessions.request_approval(conn, RUNNER, s["id"], "Bash", {"command": "rm -rf build"})
    assert sessions.get(conn, s["id"])["status"] == "waiting_approval"
    assert [a["id"] for a in sessions.pending_approvals(conn)] == [ap["id"]]
    done = sessions.decide(conn, UI, ap["id"], True)
    assert done["status"] == "approved" and done["decided_by"] == "ui:tom"
    assert sessions.get(conn, s["id"])["status"] == "running"
    assert sessions.approval_status(conn, RUNNER, ap["id"])["status"] == "approved"
    with pytest.raises(errors.Conflict):
        sessions.decide(conn, UI, ap["id"], False)
    with pytest.raises(errors.Forbidden):
        sessions.approval_status(conn, OTHER, ap["id"])


def test_finish_denies_open_approvals_and_audits_only_the_milestones(conn):
    s = start(conn)
    sessions.claim(conn, RUNNER, "mre")
    ap = sessions.request_approval(conn, RUNNER, s["id"], "Bash", {})
    sessions.add_events(conn, RUNNER, s["id"], [{"kind": "assistant_message", "payload": {"text": "hi"}}])
    sessions.finish(conn, RUNNER, s["id"], status="failed", result={"error": "boom"})
    assert sessions.approval(conn, ap["id"])["status"] == "denied"
    actions = [r[0] for r in conn.execute("SELECT action FROM events WHERE action LIKE 'session.%' ORDER BY seq")]
    assert actions == ["session.create", "session.start", "session.approval.request", "session.finish"]


def test_terminal_sessions_are_found_or_created_by_external_id(conn, clock):
    ev = [{"kind": "tool_call", "payload": {"name": "Read"}}]
    a = sessions.report(conn, RUNNER, device="mre", runtime="claude", external_id="s-1", events=ev, cwd="/tmp",
                        prompt="fix the bug")
    b = sessions.report(conn, RUNNER, device="mre", runtime="claude", external_id="s-1", events=ev)
    late = sessions.report(conn, RUNNER, device="mre", runtime="claude", external_id="s-2", events=ev)
    assert late["prompt"] == "(started in a terminal)"
    late = sessions.report(conn, RUNNER, device="mre", runtime="claude", external_id="s-2", events=[], prompt="the real prompt")
    assert late["prompt"] == "the real prompt"
    assert a["id"] == b["id"] and a["origin"] == "hook" and a["profile"] == "terminal"
    assert len(sessions.get(conn, a["id"])["events"]) == 2
    ended = sessions.report(conn, RUNNER, device="mre", runtime="claude", external_id="s-1", events=[], status="done")
    assert ended["status"] == "done"
    assert sessions.claim(conn, RUNNER, "mre") is None  # hook sessions are never run by the runner
    with pytest.raises(errors.Forbidden):
        sessions.report(conn, OTHER, device="mre", runtime="claude", external_id="x", events=[])
    clock.advance(1000)
    live = sessions.report(conn, RUNNER, device="mre", runtime="hermes", external_id="h-1", events=ev)
    clock.advance(1000)
    assert sessions.get(conn, live["id"])["stale"]  # no lease: stale after 15 idle minutes


def test_devices_show_online_then_offline_and_old_events_are_pruned(conn, clock):
    assert sessions.devices(conn)[0]["online"]
    clock.advance(100)
    assert not sessions.devices(conn)[0]["online"]
    s = start(conn)
    sessions.claim(conn, RUNNER, "mre")
    sessions.finish(conn, RUNNER, s["id"])
    clock.advance(31 * 86400)
    sessions.register_device(conn, RUNNER, "mre", ["claude"], ["readonly"])
    assert sessions.get(conn, s["id"])["events"] == []


# ---------------------------------------------------------------- dashboard

@pytest.fixture
def store(tmp_path):
    s = db.Store(tmp_path / "pf.db")
    auth.create_agent(s.conn, "runner-mre", scopes=["read", "write"])
    sessions.register_device(s.conn, RUNNER, "mre", ["claude"], ["readonly"])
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


def test_dashboard_starts_watches_and_controls_a_session(ui, store):
    made = post(ui, "sessions/create", {"runtime": "claude", "device": "mre", "profile": "readonly", "prompt": "hi"})
    assert made.status_code == 200 and made.json()["created_by"] == "ui:tom"
    sid = made.json()["id"]
    bad = post(ui, "sessions/create", {"runtime": "claude", "device": "mre", "profile": "root", "prompt": "hi"})
    assert bad.status_code == 400
    sessions.claim(store.conn, RUNNER, "mre")
    ap = sessions.request_approval(store.conn, RUNNER, sid, "Bash", {"command": "ls"})
    assert ui.get("/ui/api/inbox").json()["session_approvals"][0]["id"] == ap["id"]
    assert post(ui, f"session-approvals/{ap['id']}/decide", {"allow": "yes"}).status_code == 400
    assert post(ui, f"session-approvals/{ap['id']}/decide", {"allow": True}).json()["status"] == "approved"
    assert post(ui, f"sessions/{sid}/message", {"text": "go on"}).status_code == 200
    got = ui.get(f"/ui/api/sessions/{sid}").json()
    assert got["status"] == "running" and [e["kind"] for e in got["events"]][:2] == ["user_message", "status"]
    assert ui.get("/ui/api/sessions", params={"status": "running"}).json()[0]["id"] == sid
    assert ui.get("/ui/api/devices").json()[0]["name"] == "mre"
    assert post(ui, f"sessions/{sid}/cancel", {}).json()["cancel_requested"] is True
    sessions.finish(store.conn, RUNNER, sid)
    stream = ui.get(f"/ui/api/sessions/{sid}/stream")
    assert stream.headers["content-type"].startswith("text/event-stream")
    assert "event: event" in stream.text and "event: end" in stream.text
    assert ui.get("/ui/api/sessions/999/stream").status_code == 404
    ui.cookies.clear()
    assert ui.get(f"/ui/api/sessions/{sid}/stream").status_code == 401
