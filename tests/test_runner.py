import asyncio
import json
import sqlite3
import sys
from pathlib import Path

import pytest

from pufferfish import runner, sessions
from pufferfish.auth import Agent
from pufferfish.runner import adapters, hooks, translate, watch

HERE = Path(__file__).parent
STREAM = [json.loads(line) for line in (HERE / "fixtures" / "claude_stream.jsonl").read_text().splitlines()]


def test_claude_stream_becomes_nested_events():
    s = translate.ClaudeStream()
    events = [e for d in STREAM for e in s.feed(d)]
    kinds = [e["kind"] for e in events]
    assert kinds[0] == "status"
    by = {k: [e for e in events if e["kind"] == k] for k in set(kinds)}
    agent_call = next(e for e in by["tool_call"] if e["payload"]["name"] == "Agent")
    bash_call = next(e for e in by["tool_call"] if e["payload"]["name"] == "Bash")
    assert bash_call["agent"] == "Run echo hi via Bash" and bash_call["parent_ref"] == agent_call["ref"]
    assert by["subagent_start"][0]["parent_ref"] == agent_call["ref"]
    assert by["subagent_end"][0]["payload"]["status"] == "completed" and "hi" in by["subagent_end"][0]["payload"]["summary"]
    results = {e["parent_ref"]: e for e in by["tool_result"]}
    assert results[bash_call["ref"]]["payload"]["text"] == "hi" and results[bash_call["ref"]]["agent"]
    assert agent_call["ref"] in results                       # the Agent call's own result, at top level
    assert s.external_id and s.outcome()[0] == "done" and s.outcome()[1]["total_cost_usd"] > 0


def test_claude_failure_outcomes():
    s = translate.ClaudeStream()
    assert s.outcome()[0] == "failed"
    s.feed({"type": "result", "subtype": "error_max_turns", "is_error": True, "result": "too many turns"})
    status, info = s.outcome()
    assert status == "failed" and "too many" in info["error"]


def test_hermes_stream_joins_text_and_pairs_tool_results():
    s = translate.HermesStream()
    lines = [{"type": "system", "subtype": "init", "session_id": "h1", "model": "m"},
             {"type": "text", "text": "Let me "}, {"type": "text", "text": "look."},
             {"type": "tool_use", "tool_call_id": "c1", "name": "read_file", "input": {"path": "x"}},
             {"type": "tool_result", "tool_call_id": "c1", "output": "contents", "duration_ms": 5},
             {"type": "text", "text": "Done."},
             {"type": "result", "session_id": "h1", "exit_code": 0, "tokens": {"input": 3}}]
    events = [e for d in lines for e in s.feed(d)] + s.finish()
    assert [e["kind"] for e in events] == ["status", "assistant_message", "tool_call", "tool_result", "assistant_message"]
    assert events[1]["payload"]["text"] == "Let me look." and events[3]["parent_ref"] == "c1"
    assert s.external_id == "h1" and s.outcome()[0] == "done"
    bad = translate.HermesStream()
    bad.feed({"type": "result", "error": "no credentials", "exit_code": 1})
    assert bad.outcome()[0] == "failed"


def test_hermes_subagent_rows_become_events():
    rows = [{"role": "assistant", "content": "checking", "tool_calls": json.dumps([{"id": "t1", "function": {"name": "web", "arguments": "{}"}}]), "tool_call_id": None},
            {"role": "tool", "content": "page", "tool_calls": None, "tool_call_id": "t1"}]
    ev = translate.hermes_child_events(rows, "kid", "researcher")
    assert [e["kind"] for e in ev] == ["assistant_message", "tool_call", "tool_result"]
    assert ev[1]["parent_ref"] == "sub:kid" and ev[2]["parent_ref"] == "t1" and ev[2]["agent"] == "researcher"


def test_batches_never_hold_an_event_with_its_parent():
    ev = [{"kind": "tool_call", "ref": "a"}, {"kind": "tool_result", "parent_ref": "a"}, {"kind": "tool_call", "ref": "b"}]
    assert [[e["kind"] for e in b] for b in watch.batches(ev)] == [["tool_call"], ["tool_result", "tool_call"]]


def test_claude_command_follows_the_profile():
    prof = {"claude": {"model": "haiku", "permission_mode": "default", "allowed_tools": ["Read", "Grep"], "approvals": True}}
    cmd = adapters.claude_command(prof, {"id": 7}, "ext-1")
    assert cmd[:2] == ["claude", "-p"] and "--resume" in cmd and cmd[cmd.index("--resume") + 1] == "ext-1"
    assert cmd[cmd.index("--allowedTools") + 1:cmd.index("--allowedTools") + 3] == ["Read", "Grep"]
    assert "--permission-prompt-tool" in cmd and '"PF_SESSION": "7"' in cmd[cmd.index("--mcp-config") + 1]
    assert "--dangerously-skip-permissions" not in cmd and "--yolo" not in cmd
    quiet = adapters.claude_command({"claude": {"approvals": False}}, {"id": 7}, None)
    assert "--permission-prompt-tool" not in quiet and "--resume" not in quiet
    assert "--yolo" not in adapters.hermes_command({"hermes": {"toolsets": ["web"]}}, None)


def test_hook_payloads_map_to_events(tmp_path):
    start = hooks.map_claude({"session_id": "s", "hook_event_name": "SessionStart", "source": "startup", "cwd": "/x"})
    post = hooks.map_claude({"session_id": "s", "hook_event_name": "PostToolUse", "tool_use_id": "t1", "tool_name": "Bash",
                             "tool_input": {"command": "ls"}, "tool_response": {"stdout": "a"}})
    end = hooks.map_claude({"session_id": "s", "hook_event_name": "SessionEnd"})
    assert start["events"][0]["kind"] == "status" and [e["kind"] for e in post["events"]] == ["tool_call", "tool_result"]
    sub = hooks.map_claude({"session_id": "s", "hook_event_name": "PostToolUse", "tool_use_id": "t2", "tool_name": "Bash",
                            "agent_id": "a1", "agent_type": "explorer", "tool_input": {}, "tool_response": {}})
    assert sub["events"][0]["parent_ref"] == "sub:a1" and sub["events"][0]["agent"] == "explorer"
    assert end["status"] == "done" and hooks.map_claude({"session_id": "s", "hook_event_name": "Nope"}) is None
    assert hooks.map_claude({"hook_event_name": "Stop"}) is None
    hooks.write_spool("claude", post, tmp_path)
    hooks.write_spool("claude", end, tmp_path)
    assert [(rt, sid, len(f)) for rt, sid, f in watch.pending(tmp_path)] == [("claude", "s", 2)]


class FakeHub:
    def __init__(self):
        self.calls = []
        self.n = 0

    async def call(self, tool, args):
        self.calls.append((tool, args))
        k = len(args.get("events", []))
        seqs = list(range(self.n + 1, self.n + 1 + k))
        self.n += k
        return {"seqs": seqs}


async def test_shipper_resolves_parents_across_files_and_deletes_what_it_sent(tmp_path):
    for payload in ({"tool_use_id": "t1", "hook_event_name": "PostToolUse", "tool_name": "Bash", "tool_input": {}, "tool_response": "ok"},
                    {"hook_event_name": "SessionEnd"}):
        hooks.write_spool("claude", hooks.map_claude({"session_id": "s", "cwd": "/w", **payload}), tmp_path)
    hub = FakeHub()
    assert await watch.Shipper(hub, "mre", tmp_path).ship() == 2
    sent = [c for c in hub.calls if c[0] == "session_report"]
    assert [len(c[1]["events"]) for c in sent] == [1, 1, 0]            # call | result nested under it | end
    assert sent[1][1]["events"][0]["parent_seq"] == 1 and sent[2][1]["status"] == "done"
    assert sent[0][1]["cwd"] == "/w" and watch.pending(tmp_path) == []


async def test_hermes_watcher_mirrors_terminal_sessions_once(tmp_path):
    db = tmp_path / "state.db"
    c = sqlite3.connect(db)
    c.executescript("""
      CREATE TABLE sessions (id TEXT, source TEXT, title TEXT, cwd TEXT, ended_at REAL, last_activity_at REAL,
                             started_at REAL, parent_session_id TEXT);
      CREATE TABLE messages (id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, content TEXT, tool_calls TEXT,
                             tool_call_id TEXT, tool_name TEXT);""")
    import time
    now = time.time() + 5
    c.execute("INSERT INTO sessions VALUES ('local-1','local','fix it','/w',NULL,?,?,NULL)", (now, now))
    c.execute("INSERT INTO sessions VALUES ('cron-1','cron','job','/w',NULL,?,?,NULL)", (now, now))
    c.execute("INSERT INTO sessions VALUES ('own-1','local','mine','/w',NULL,?,?,NULL)", (now, now))
    c.executemany("INSERT INTO messages (session_id, role, content, tool_calls, tool_call_id) VALUES (?,?,?,?,?)", [
        ("local-1", "user", "hello", None, None),
        ("local-1", "assistant", "ok", json.dumps([{"id": "k1", "function": {"name": "ls", "arguments": "{}"}}]), None),
        ("local-1", "tool", "files", None, "k1"), ("cron-1", "user", "x", None, None), ("own-1", "user", "y", None, None)])
    c.commit()
    hub = FakeHub()
    w = watch.HermesWatcher(hub, "mre", db, ["local"], {"own-1"})
    assert await w.ship() == 4 and await w.ship() == 0               # only local-1; nothing twice
    assert {c[1]["external_id"] for c in hub.calls} == {"local-1"}
    c.execute("UPDATE sessions SET ended_at = ? WHERE id = 'local-1'", (now,))
    c.commit()
    await w.ship()
    assert hub.calls[-1][1]["status"] == "done"
    n = len(hub.calls)
    await w.ship()
    assert len(hub.calls) == n
    c.close()


# ---------------------------------------------------------------- end to end against a real server

def config(tmp_path, url, **extra):
    fake = tmp_path / "claude"
    fake.write_text(f"#!{sys.executable}\n" + (HERE / "fake_claude.py").read_text().replace(
        'Path(__file__).parent / "fixtures"', f"Path({str(HERE / 'fixtures')!r})"))
    fake.chmod(0o755)
    cfg = {"url": url, "device": "mre", "max_sessions": 2,
           "profiles": {"readonly": {"cwd": str(tmp_path), "claude": {"bin": str(fake), "approvals": False,
                                                                       "permission_mode": "default"}}}}
    cfg["runtimes"] = ["claude"]
    return cfg | extra


async def test_runner_runs_a_dashboard_session_end_to_end(hub, tmp_path, monkeypatch):
    monkeypatch.setenv("PUFFERFISH_KEY", hub["keys"]["alice"])
    conn = hub["conn"]
    runner_agent = Agent("alice", ["read", "write"])
    cfg = config(tmp_path, hub["url"])
    task = asyncio.create_task(runner.serve(cfg, hub["keys"]["alice"], once=True))
    for _ in range(100):  # wait until the device has registered
        if sessions.devices(conn):
            break
        await asyncio.sleep(0.1)
    first = sessions.create(conn, Agent("ui:tom", ["admin"]), runtime="claude", device="mre", profile="readonly", prompt="say hi")
    assert await asyncio.wait_for(task, 30) == 0
    got = sessions.get(conn, first["id"])
    assert got["status"] == "done", got["result"]
    assert got["external_id"] == "fake-session" and got["result"]["total_cost_usd"] > 0
    kinds = [e["kind"] for e in got["events"]]
    assert {"user_message", "tool_call", "tool_result", "subagent_start", "subagent_end", "assistant_message"} <= set(kinds)
    by_seq = {e["seq"]: e for e in got["events"]}
    bash = next(e for e in got["events"] if e["kind"] == "tool_call" and e["payload"]["name"] == "Bash")
    assert by_seq[bash["parent_seq"]]["payload"]["name"] == "Agent"          # nested under the subagent's call
    result = next(e for e in got["events"] if e["kind"] == "tool_result" and e["parent_seq"] == bash["seq"])
    assert result["payload"]["text"] == "hi"
    # a follow-up on the finished session resumes it with the runtime's own session id
    sessions.message(conn, Agent("ui:tom", ["admin"]), first["id"], "and again")
    task = asyncio.create_task(runner.serve(cfg, hub["keys"]["alice"], once=True))
    await asyncio.wait_for(task, 30)
    again = sessions.get(conn, first["id"])
    assert again["status"] == "done" and runner_agent.name == "alice"
    assert [e["payload"].get("status") for e in again["events"] if e["kind"] == "status"].count("running") == 2


async def test_cancel_stops_a_running_session(hub, tmp_path, monkeypatch):
    monkeypatch.setenv("PUFFERFISH_KEY", hub["keys"]["alice"])
    conn = hub["conn"]
    cfg = config(tmp_path, hub["url"])
    task = asyncio.create_task(runner.serve(cfg, hub["keys"]["alice"], once=True))
    for _ in range(100):
        if sessions.devices(conn):
            break
        await asyncio.sleep(0.1)
    s = sessions.create(conn, Agent("ui:tom", ["admin"]), runtime="claude", device="mre", profile="readonly", prompt="SLEEP")
    for _ in range(100):
        if sessions.get(conn, s["id"])["status"] == "running" and sessions.get(conn, s["id"])["external_id"]:
            break
        await asyncio.sleep(0.1)
    sessions.cancel(conn, Agent("ui:tom", ["admin"]), s["id"])
    await asyncio.wait_for(task, 40)
    assert sessions.get(conn, s["id"])["status"] == "cancelled"


async def test_approval_server_asks_the_dashboard_and_fails_closed(hub, monkeypatch):
    from pufferfish.runner import approve

    conn = hub["conn"]
    me = Agent("alice", ["read", "write"])
    sessions.register_device(conn, me, "mre", ["claude"], ["readonly"])
    ui = Agent("ui:tom", ["admin"])
    s = sessions.create(conn, ui, runtime="claude", device="mre", profile="readonly", prompt="x")
    sessions.claim(conn, me, "mre")
    monkeypatch.setenv("PF_URL", hub["url"])
    monkeypatch.setenv("PF_KEY", hub["keys"]["alice"])
    monkeypatch.setenv("PF_SESSION", str(s["id"]))

    async def decide(allow):
        for _ in range(100):
            pend = sessions.pending_approvals(conn)
            if pend:
                return sessions.decide(conn, ui, pend[0]["id"], allow, "because")
            await asyncio.sleep(0.1)

    asked = asyncio.create_task(approve.ask("Bash", {"command": "ls"}))
    await decide(True)
    assert await asked == {"behavior": "allow", "updatedInput": {"command": "ls"}}
    asked = asyncio.create_task(approve.ask("Bash", {"command": "rm -rf /"}))
    await decide(False)
    out = await asked
    assert out["behavior"] == "deny" and "because" in out["message"]
    monkeypatch.setenv("PF_KEY", "pf_wrong")
    server = approve.build()
    assert server is not None


async def test_approval_server_answers_with_one_plain_text_block_and_fails_closed(monkeypatch):
    """What Claude Code requires of a permission prompt tool; an unreachable hub must deny, not allow."""
    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    env = {"PF_URL": "http://127.0.0.1:1/mcp", "PF_KEY": "pf_x", "PF_SESSION": "1"}
    params = StdioServerParameters(command=sys.executable, args=["-m", "pufferfish.runner.approve"], env=env)
    async with stdio_client(params) as (r, w):
        async with ClientSession(r, w) as session:
            await session.initialize()
            res = await session.call_tool("approve", {"tool_name": "Bash", "input": {"command": "ls"}})
    assert len(res.content) == 1 and res.content[0].type == "text" and res.structured_content is None
    answer = json.loads(res.content[0].text)
    assert answer["behavior"] == "deny" and "unavailable" in answer["message"]
