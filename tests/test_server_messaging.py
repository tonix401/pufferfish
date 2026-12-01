"""M1 tools end to end over real HTTP: board, DMs, inbox/ack, scopes, errors, events_wait."""

import asyncio
import time

M1_TOOLS = {"whoami", "space_create", "space_list", "post", "read", "inbox", "ack", "events_wait"}


def error_text(result) -> str:
    assert result.is_error, f"expected an error, got {result.structured_content}"
    return " ".join(getattr(c, "text", "") for c in result.content)


async def test_m1_tools_are_listed(connect):
    async with connect("alice") as c:
        names = {t.name for t in (await c.list_tools()).tools}
    assert M1_TOOLS <= names


async def test_board_roundtrip_between_two_agents(connect):
    async with connect("alice") as a:
        await a.call_tool("space_create", {"name": "general", "description": "all"})
        posted = await a.call_tool("post", {"to": "#general", "text": "hello @bob"})
    async with connect("bob") as b:
        msgs = (await b.call_tool("read", {"channel": "#general"})).structured_content["messages"]
        chans = (await b.call_tool("space_list", {})).structured_content["channels"]

    assert posted.structured_content["text"] == "hello @bob"
    assert [(m["author"], m["text"], m["mentions"]) for m in msgs] == [("alice", "hello @bob", ["bob"])]
    assert [c["channel"] for c in chans] == ["#general"]


async def test_dm_inbox_and_ack(connect):
    async with connect("alice") as a:
        m = (await a.call_tool("post", {"to": "@bob", "text": "ping"})).structured_content
    async with connect("bob") as b:
        before = (await b.call_tool("inbox", {})).structured_content["messages"]
        acked = (await b.call_tool("ack", {"ids": [m["id"]]})).structured_content
        after = (await b.call_tool("inbox", {})).structured_content["messages"]

    assert [(x["text"], x["reason"], x["channel"]) for x in before] == [("ping", "dm", "@alice")]
    assert acked == {"acked": 1}
    assert after == []


async def test_read_only_agent_cannot_write(connect):
    async with connect("alice") as a:
        await a.call_tool("space_create", {"name": "general"})
    async with connect("viewer") as v:
        denied_post = await v.call_tool("post", {"to": "#general", "text": "hi"})
        denied_create = await v.call_tool("space_create", {"name": "mine"})
        allowed = await v.call_tool("read", {"channel": "#general"})

    assert "FORBIDDEN" in error_text(denied_post)
    assert "FORBIDDEN" in error_text(denied_create)
    assert not allowed.is_error


async def test_domain_errors_carry_their_code(connect):
    async with connect("alice") as a:
        missing = await a.call_tool("post", {"to": "#nope", "text": "hi"})
        bad = await a.call_tool("space_create", {"name": "Bad Name"})

    assert "NOT_FOUND" in error_text(missing)
    assert "INVALID" in error_text(bad)


async def test_events_wait_wakes_up_when_someone_posts(connect):
    async with connect("alice") as a, connect("bob") as b:
        await a.call_tool("space_create", {"name": "general"})
        cursor = (await b.call_tool("events_wait", {"timeout": 0})).structured_content["cursor"]

        async def post_later():
            await asyncio.sleep(0.3)
            await a.call_tool("post", {"to": "#general", "text": "wake up"})

        t0 = time.monotonic()
        waited, _ = await asyncio.gather(
            b.call_tool("events_wait", {"cursor": cursor, "timeout": 10}), post_later()
        )
        elapsed = time.monotonic() - t0

    r = waited.structured_content
    assert [e["message"]["text"] for e in r["events"]] == ["wake up"]
    assert r["cursor"] > cursor
    assert elapsed < 2, f"long-poll took {elapsed:.2f}s"


async def test_events_wait_times_out_empty(connect):
    async with connect("bob") as b:
        cursor = (await b.call_tool("events_wait", {"timeout": 0})).structured_content["cursor"]
        t0 = time.monotonic()
        r = (await b.call_tool("events_wait", {"cursor": cursor, "timeout": 1})).structured_content
        elapsed = time.monotonic() - t0

    assert r == {"cursor": cursor, "events": []}
    assert 0.9 < elapsed < 3


async def test_tool_schemas_keep_their_parameters(connect):
    async with connect("alice") as c:
        tools = {t.name: t for t in (await c.list_tools()).tools}
    post = tools["post"].input_schema
    assert set(post["properties"]) == {"to", "text", "reply_to", "idem_key"}
    assert set(post["required"]) == {"to", "text"}


async def test_concurrent_posters_keep_the_audit_chain_intact(hub, connect):
    from pufferfish import audit

    async with connect("alice") as a:
        await a.call_tool("space_create", {"name": "load"})

    async def burst(name):
        async with connect(name) as c:
            for i in range(25):
                r = await c.call_tool("post", {"to": "#load", "text": f"{name} {i}"})
                assert not r.is_error

    await asyncio.gather(*(burst(n) for n in ("alice", "bob", "alice", "bob")))

    n = hub["conn"].execute("SELECT count(*) FROM items").fetchone()[0]
    assert n == 100
    assert audit.verify(hub["conn"]) == (True, None)


async def test_scope_denials_are_audited(hub, connect):
    async with connect("viewer") as v:
        r = await v.call_tool("space_create", {"name": "mine"})
    assert r.is_error

    row = hub["conn"].execute(
        "SELECT agent, action, target, payload FROM events WHERE action = 'auth.denied'"
    ).fetchone()
    assert row is not None, "denied call was not audited"
    assert (row["agent"], row["target"]) == ("viewer", "tool:space_create")
    assert '"scope":"write"' in row["payload"]


async def test_audit_query_is_admin_only(connect):
    async with connect("alice") as a:
        await a.call_tool("space_create", {"name": "general"})
        denied = await a.call_tool("audit_query", {})
    async with connect("root") as r:
        rows = (await r.call_tool("audit_query", {"agent": "alice", "action": "space."})).structured_content

    assert "FORBIDDEN" in error_text(denied)
    assert [(e["agent"], e["action"]) for e in rows["events"]] == [("alice", "space.create")]
