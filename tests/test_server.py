"""End-to-end over real HTTP: uvicorn + Streamable HTTP + bearer auth."""

import httpx2

async def test_request_without_token_is_rejected(hub):
    async with httpx2.AsyncClient() as http:
        r = await http.post(hub["url"], json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
    assert r.status_code == 401


async def test_bad_token_is_rejected_and_audited(hub):
    async with httpx2.AsyncClient(headers={"Authorization": "Bearer pf_forged"}) as http:
        r = await http.post(hub["url"], json={"jsonrpc": "2.0", "id": 1, "method": "ping"})

    assert r.status_code == 401
    row = hub["conn"].execute("SELECT agent, action FROM events WHERE action = 'auth.fail'").fetchone()
    assert tuple(row) == ("anonymous", "auth.fail")


async def test_whoami_returns_the_calling_agent(connect):
    async with connect("alice") as c:
        alice = await c.call_tool("whoami", {})
    async with connect("viewer") as c:
        viewer = await c.call_tool("whoami", {})

    assert alice.structured_content == {"agent": "alice", "scopes": ["read", "write"], "modules": ["core", "knowledge", "work", "automation", "admin"]}
    assert viewer.structured_content == {"agent": "viewer", "scopes": ["read"], "modules": ["core", "knowledge", "work", "automation", "admin"]}
