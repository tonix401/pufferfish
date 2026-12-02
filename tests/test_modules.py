"""Modules: the knowledge base is the product, the rest plugs in. Tool lists, enforcement, per-key limits,
catch_up, generated instructions, client-setup."""

import pytest
from test_server_messaging import error_text

from pufferfish import auth, cli, clientsetup, db, errors, modules, server, spaces
from pufferfish.auth import Agent

ALICE = Agent("alice", ["read", "write"])


# ---------------------------------------------------------------- the registry

def test_every_tool_belongs_to_exactly_one_module(tmp_path):
    store = db.Store(tmp_path / "x.db")
    mcp = server.build_server(store, public_url="http://x")
    names = set(mcp._tool_manager._tools) if hasattr(mcp._tool_manager, "_tools") else {t.name for t in mcp._tool_manager.list_tools()}
    store.close()
    assert names == set(modules.TOOL_MODULE), (names ^ set(modules.TOOL_MODULE))


def test_parse_and_effective():
    assert modules.parse(None) == modules.ALL and modules.parse("all") == modules.ALL
    assert modules.parse("knowledge") == ("core", "knowledge")
    assert modules.parse("work, knowledge") == ("core", "knowledge", "work")
    assert modules.parse("") == ("core",)
    with pytest.raises(errors.Invalid, match="unknown module"):
        modules.parse("knowlege")
    assert modules.effective(modules.ALL, ["work"]) == ("core", "work")
    assert modules.effective(("core", "knowledge"), ["work"]) == ("core",)      # a key cannot widen the server
    assert modules.effective(modules.ALL, None) == modules.ALL


def test_a_knowledge_only_key_sees_a_small_tool_surface():
    names = modules.tools_for(modules.parse("knowledge"))
    assert "note_edit" in names and "catch_up" in names and "search_items" in names
    assert not names & {"process_cancel", "type_update", "post", "trigger_create", "job_start", "audit_query"}
    assert len(names) < 20


def test_instructions_follow_the_modules():
    full = modules.instructions(modules.ALL, "knowledge")
    kb = modules.instructions(modules.parse("knowledge"), "wiki")
    assert full.index("START HERE") < full.index("Notes") and "catch_up" in kb
    assert "#wiki" in kb and "process_advance" not in kb and "inbox" not in kb
    assert "Switched off on this server: work, automation, admin" in kb
    assert "process_advance" in full and "Switched off" not in full


# ---------------------------------------------------------------- over MCP

@pytest.fixture
def kb_hub(tmp_path):
    """A server with only the knowledge module on."""
    import threading
    import time

    import uvicorn
    from conftest import _free_port

    path = tmp_path / "kb.db"
    conn = db.connect(path)
    key = auth.create_agent(conn, "alice", scopes=["read", "write", "admin"])
    port = _free_port()
    url = f"http://127.0.0.1:{port}"
    store = db.Store(path)
    srv = uvicorn.Server(uvicorn.Config(server.build_app(store, public_url=url, enabled_modules=modules.parse("knowledge")),
                                        host="127.0.0.1", port=port, log_level="warning"))
    t = threading.Thread(target=srv.run, daemon=True)
    t.start()
    while not srv.started:
        time.sleep(0.02)
    yield {"url": url + "/mcp", "key": key, "conn": conn, "base": url}
    srv.should_exit = True
    t.join(5)
    store.close()
    conn.close()


@pytest.mark.asyncio
async def test_a_switched_off_module_is_neither_listed_nor_callable(kb_hub):
    from conftest import client_for

    async with client_for(kb_hub["url"], kb_hub["key"]) as c:
        listed = {t.name for t in (await c.list_tools()).tools}
        assert listed == modules.tools_for(modules.parse("knowledge"))
        out = await c.call_tool("post", {"to": "#general", "text": "hi"})
        assert out.is_error and "work module" in error_text(out)
        out = await c.call_tool("space_create", {"name": "x", "type": "board"})
        assert out.is_error and "admin module" in error_text(out)
        me = (await c.call_tool("whoami", {})).structured_content
        assert me["modules"] == ["core", "knowledge"]
    assert "Switched off on this server" in (await _instructions(kb_hub))


async def _instructions(hub):
    from conftest import client_for

    async with client_for(hub["url"], hub["key"]) as c:
        return c.instructions or ""


@pytest.mark.asyncio
async def test_hooks_are_off_without_the_automation_module(kb_hub):
    import httpx2

    async with httpx2.AsyncClient(base_url=kb_hub["base"]) as http:
        assert (await http.post("/hooks/1")).status_code in (404, 405)


@pytest.mark.asyncio
async def test_a_key_can_be_limited_below_the_server(hub, connect):
    conn = hub["conn"]
    hub["keys"]["scribe"] = auth.create_agent(conn, "scribe", scopes=["read", "write"], modules=["knowledge"])
    async with connect("scribe") as c:
        listed = {t.name for t in (await c.list_tools()).tools}
        assert listed == modules.tools_for(modules.parse("knowledge"))
        assert (await c.call_tool("post", {"to": "#x", "text": "t"})).is_error
    async with connect("alice") as c:  # unaffected
        assert "post" in {t.name for t in (await c.list_tools()).tools}


@pytest.mark.asyncio
async def test_changing_a_keys_modules_takes_effect_at_once(hub, connect):
    conn = hub["conn"]
    hub["keys"]["flex"] = auth.create_agent(conn, "flex", scopes=["read", "write"])
    async with connect("flex") as c:
        assert "post" in {t.name for t in (await c.list_tools()).tools}
        auth.set_agent_modules(conn, "flex", ["knowledge"])
        assert "post" not in {t.name for t in (await c.list_tools()).tools}
        auth.set_agent_modules(conn, "flex", ["all"])
        assert "post" in {t.name for t in (await c.list_tools()).tools}
    assert auth.agent_modules(conn, "flex") is None
    with pytest.raises(errors.Invalid):
        auth.set_agent_modules(conn, "flex", ["nope"])
    with pytest.raises(auth.AuthError):
        auth.set_agent_modules(conn, "ghost", ["work"])


# ---------------------------------------------------------------- catch_up

@pytest.mark.asyncio
async def test_catch_up_summarises_what_is_waiting(hub, connect):
    conn = hub["conn"]
    spaces.create(conn, ALICE, "kb", type="note_list")
    spaces.create(conn, ALICE, "chores", type="todo_list")
    spaces.create(conn, ALICE, "weekly", type="process", definition={"steps": [{"id": "ok", "title": "Publish?", "approval": True}]})
    async with connect("bob") as bob:
        await bob.call_tool("note_write", {"path": "a.md", "content": "# A\ntext", "space": "#kb"})
        await bob.call_tool("post", {"to": "@alice", "text": "ping"})
        await bob.call_tool("item_create", {"space": "#chores", "body": {"title": "water plants"}, "assignee": "alice"})
        await bob.call_tool("process_start", {"space": "#weekly", "title": "wk"})
    async with connect("alice") as c:
        r = (await c.call_tool("catch_up", {})).structured_content
    assert r["agent"] == "alice" and r["modules"] == list(modules.ALL) and r["cursor"] > 0
    assert r["inbox"]["unread"] == 1 and r["inbox"]["messages"][0]["text"] == "ping"
    assert [a["title"] for a in r["assigned"]] == ["water plants"]
    assert [w["step"] for w in r["waiting_for_a_human"]] == ["ok"]
    assert any(ch["path"] == "a.md" and ch["by"] == "bob" for ch in r["knowledge"]["recent_changes_by_others"]) or r["knowledge"]["space"]
    assert "approval" in r["note"] and r["next"]


@pytest.mark.asyncio
async def test_catch_up_on_a_knowledge_only_key_has_no_work_sections(hub, connect):
    hub["keys"]["scribe"] = auth.create_agent(hub["conn"], "scribe", scopes=["read", "write"], modules=["knowledge"])
    async with connect("scribe") as c:
        r = (await c.call_tool("catch_up", {})).structured_content
    assert r["modules"] == ["core", "knowledge"] and "inbox" not in r and "waiting_for_a_human" not in r and "knowledge" in r
    assert r["next"] == ["nothing is waiting; continue with the user's request"]


@pytest.mark.asyncio
async def test_search_can_be_narrowed_to_kinds(hub, connect):
    spaces.create(hub["conn"], ALICE, "kb", type="note_list")
    spaces.create(hub["conn"], ALICE, "chores", type="todo_list")
    async with connect("alice") as c:
        await c.call_tool("note_write", {"path": "plants.md", "content": "# Plants\nwater the ficus", "space": "#kb"})
        await c.call_tool("item_create", {"space": "#chores", "body": {"title": "water the ficus"}})
        both = (await c.call_tool("search_items", {"query": "ficus", "mode": "text"})).structured_content["results"]
        notes = (await c.call_tool("search_items", {"query": "ficus", "mode": "text", "kinds": ["note"]})).structured_content["results"]
        tasks = (await c.call_tool("search_items", {"query": "ficus", "mode": "text", "kinds": ["task"]})).structured_content["results"]
    assert len(both) == 2 and [r["space"] for r in notes] == ["#kb"] and [r["space"] for r in tasks] == ["#chores"]


# ---------------------------------------------------------------- cli

def test_cli_agent_modules_and_listing(tmp_path, capsys):
    db_path = str(tmp_path / "c.db")
    assert cli.main(["--db", db_path, "agent", "add", "scribe", "--modules", "knowledge"]) == 0
    assert cli.main(["--db", db_path, "agent", "add", "plain"]) == 0
    assert cli.main(["--db", db_path, "agent", "modules", "plain", "work"]) == 0
    assert cli.main(["--db", db_path, "agent", "modules", "plain", "bogus"]) == 2
    capsys.readouterr()
    assert cli.main(["--db", db_path, "agent", "list"]) == 0
    out = capsys.readouterr().out
    assert "scribe" in out and "modules: knowledge" in out and "modules: work" in out


def test_client_setup_prints_config_and_a_matching_instruction_block():
    kb = clientsetup.render("claude-code", "https://pf.example", "scribe", modules.parse("knowledge"), "wiki")
    assert "claude mcp add --transport http pufferfish https://pf.example/mcp" in kb
    assert "pufferfish agent add scribe --modules knowledge" in kb and "catch_up" in kb and "`#wiki`" in kb
    assert "inbox" not in kb and "approve" not in kb
    full = clientsetup.render("hermes", "https://pf.example/mcp", "hermes", modules.ALL)
    assert "mcp_servers:" in full and 'url: "https://pf.example/mcp"' in full and "never approve" in full
    assert "--modules" not in full
    with pytest.raises(errors.Invalid):
        clientsetup.render("vim", "x", "a", modules.ALL)


def test_cli_client_setup_command(capsys):
    assert cli.main(["client-setup", "generic", "--url", "http://h:1", "--modules", "knowledge"]) == 0
    assert "http://h:1/mcp" in capsys.readouterr().out
