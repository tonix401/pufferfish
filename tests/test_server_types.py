"""M3 tools end to end over real HTTP: dynamic types and per-space access control."""

from test_server_messaging import error_text

M3_TOOLS = {"type_define", "type_update", "type_list", "space_members", "space_archive"}

INCIDENT = {
    "type": "object",
    "properties": {"service": {"type": "string"}, "sev": {"type": "integer", "minimum": 1, "maximum": 4}},
    "required": ["service", "sev"],
}


async def test_m3_tools_are_listed(connect):
    async with connect("alice") as c:
        names = {t.name for t in (await c.list_tools()).tools}
    assert M3_TOOLS <= names


async def test_agent_defines_a_type_and_uses_it(connect):
    async with connect("alice") as a, connect("bob") as b:
        t = await a.call_tool("type_define", {"name": "incident", "schema": INCIDENT, "description": "outages"})
        await a.call_tool("space_create", {"name": "incidents", "type": "list", "item_type": "incident"})
        ok = await b.call_tool("item_create", {"space": "#incidents", "body": {"service": "dns", "sev": 2}})
        bad = await b.call_tool("item_create", {"space": "#incidents", "body": {"service": "dns", "sev": 9}})
        types = (await b.call_tool("type_list", {})).structured_content["types"]
        v2 = await a.call_tool("type_update", {"name": "incident", "expected_version": 1,
                                               "schema": {**INCIDENT, "required": ["service"]}})

    assert t.structured_content["version"] == 1
    assert ok.structured_content["type"] == "incident"
    assert "INVALID" in error_text(bad)
    assert {"todo", "incident"} <= {x["name"] for x in types}
    assert v2.structured_content["version"] == 2


async def test_private_space_over_http(connect):
    async with connect("alice") as a:
        await a.call_tool("space_create", {"name": "ops", "type": "todo_list", "visibility": "private",
                                           "members": {"viewer": "reader"}})
        await a.call_tool("item_create", {"space": "#ops", "body": {"title": "rotate keys"}})
    async with connect("bob") as b:
        hidden = await b.call_tool("item_query", {"space": "#ops"})
        listed = (await b.call_tool("space_list", {})).structured_content["channels"]
    async with connect("viewer") as v:
        seen = (await v.call_tool("item_query", {"space": "#ops"})).structured_content["items"]
        members = (await v.call_tool("space_members", {"space": "#ops"})).structured_content["members"]

    assert "NOT_FOUND" in error_text(hidden)
    assert "#ops" not in [c["channel"] for c in listed]
    assert [i["body"]["title"] for i in seen] == ["rotate keys"]
    assert members == [{"agent": "alice", "role": "owner"}, {"agent": "viewer", "role": "reader"}]


async def test_membership_management_and_archive(connect):
    async with connect("alice") as a, connect("bob") as b:
        await a.call_tool("space_create", {"name": "ops", "type": "board", "visibility": "private"})
        denied = await b.call_tool("space_members", {"space": "#ops", "set": {"bob": "owner"}})
        added = await a.call_tool("space_members", {"space": "#ops", "set": {"bob": "writer"}})
        posted = await b.call_tool("post", {"to": "#ops", "text": "in"})
        archived = await a.call_tool("space_archive", {"space": "#ops"})
        after = await b.call_tool("read", {"channel": "#ops"})

    assert "NOT_FOUND" in error_text(denied)  # bob could not even see the private board yet
    assert {"agent": "bob", "role": "writer"} in added.structured_content["members"]
    assert not posted.is_error
    assert archived.structured_content == {"channel": "#ops", "archived": True}
    assert "NOT_FOUND" in error_text(after)


async def test_read_only_key_cannot_define_types(connect):
    async with connect("viewer") as v:
        r = await v.call_tool("type_define", {"name": "x", "schema": INCIDENT})
    assert "FORBIDDEN" in error_text(r)
