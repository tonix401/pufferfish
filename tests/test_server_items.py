"""M2 tools end to end over real HTTP: todo lists, versions, leases."""

import asyncio

from test_server_messaging import error_text

M2_TOOLS = {"item_create", "item_get", "item_query", "item_update", "item_claim", "item_release"}


async def make_list(c, name="homelab"):
    r = await c.call_tool("space_create", {"name": name, "type": "todo_list"})
    assert not r.is_error, error_text(r)
    return "#" + name


async def test_m2_tools_are_listed(connect):
    async with connect("alice") as c:
        names = {t.name for t in (await c.list_tools()).tools}
    assert M2_TOOLS <= names


async def test_todo_lifecycle(connect):
    async with connect("alice") as a, connect("bob") as b:
        space = await make_list(a)
        t = (await a.call_tool("item_create", {"space": space, "body": {"title": "renew certs", "priority": 2}}))
        t = t.structured_content
        c = (await b.call_tool("item_claim", {"id": t["id"], "ttl_seconds": 600})).structured_content
        u = (await b.call_tool("item_update", {"id": t["id"], "expected_version": c["version"],
                                                "body": {"notes": "certbot renew"}})).structured_content
        done = (await b.call_tool("item_release", {"id": t["id"], "status": "done"})).structured_content
        listed = (await a.call_tool("item_query", {"space": space, "status": ["done"]})).structured_content
        got = (await a.call_tool("item_get", {"id": t["id"]})).structured_content

    assert c["lease"]["owner"] == "bob" and c["status"] == "in_progress"
    assert u["body"] == {"title": "renew certs", "priority": 2, "notes": "certbot renew"}
    assert done["status"] == "done" and done["lease"] is None and done["version"] == 4
    assert [i["id"] for i in listed["items"]] == [t["id"]]
    assert got == done


async def test_concurrent_claims_over_http_have_one_winner(connect):
    async with connect("alice") as a, connect("bob") as b:
        space = await make_list(a)
        t = (await a.call_tool("item_create", {"space": space, "body": {"title": "contested"}})).structured_content
        ra, rb = await asyncio.gather(
            a.call_tool("item_claim", {"id": t["id"]}), b.call_tool("item_claim", {"id": t["id"]})
        )

    outcomes = sorted([ra.is_error, rb.is_error])
    assert outcomes == [False, True]
    loser = ra if ra.is_error else rb
    assert "CONFLICT" in error_text(loser) and "leased by" in error_text(loser)


async def test_stale_update_returns_conflict_with_current_state(connect):
    async with connect("alice") as a, connect("bob") as b:
        space = await make_list(a)
        t = (await a.call_tool("item_create", {"space": space, "body": {"title": "x"}})).structured_content
        await a.call_tool("item_update", {"id": t["id"], "expected_version": 1, "status": "done"})
        stale = await b.call_tool("item_update", {"id": t["id"], "expected_version": 1, "status": "cancelled"})

    text = error_text(stale)
    assert "CONFLICT" in text and "version 2" in text and '"status":"done"' in text


async def test_read_only_agent_can_query_but_not_change_items(connect):
    async with connect("alice") as a:
        space = await make_list(a)
        t = (await a.call_tool("item_create", {"space": space, "body": {"title": "x"}})).structured_content
    async with connect("viewer") as v:
        q = await v.call_tool("item_query", {"space": space})
        denied = [
            await v.call_tool("item_create", {"space": space, "body": {"title": "y"}}),
            await v.call_tool("item_claim", {"id": t["id"]}),
            await v.call_tool("item_update", {"id": t["id"], "expected_version": 1, "status": "done"}),
        ]

    assert not q.is_error
    assert all("FORBIDDEN" in error_text(r) for r in denied)


async def test_events_wait_reports_todo_changes(connect):
    async with connect("alice") as a, connect("bob") as b:
        space = await make_list(a)
        cursor = (await b.call_tool("events_wait", {"timeout": 0})).structured_content["cursor"]

        async def later():
            await asyncio.sleep(0.2)
            await a.call_tool("item_create", {"space": space, "body": {"title": "new chore"}})

        r, _ = await asyncio.gather(b.call_tool("events_wait", {"cursor": cursor, "timeout": 10}), later())

    ev = r.structured_content["events"]
    assert [(e["action"], e["item"]["body"]["title"]) for e in ev] == [("item.create", "new chore")]
