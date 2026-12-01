"""M4 tools end to end over real HTTP: processes and jobs."""

import asyncio

from test_server_messaging import error_text

M4_TOOLS = {"process_start", "process_status", "process_advance", "process_cancel",
            "job_start", "job_heartbeat", "job_finish"}

DEPLOY = {"steps": [
    {"id": "build", "title": "Build"},
    {"id": "deploy", "title": "Deploy", "needs": ["build"]},
]}


async def test_m4_tools_are_listed(connect):
    async with connect("alice") as c:
        names = {t.name for t in (await c.list_tools()).tools}
    assert M4_TOOLS <= names


async def test_process_run_over_http(connect):
    async with connect("alice") as a, connect("bob") as b:
        await a.call_tool("space_create", {"name": "deploy", "type": "process", "definition": DEPLOY})
        run = (await a.call_tool("process_start", {"space": "#deploy", "title": "prod", "inputs": {"ref": "abc"}}))
        run = run.structured_content
        rid = run["run"]["id"]
        early = await b.call_tool("process_advance", {"run": rid, "step": "deploy"})
        await b.call_tool("process_advance", {"run": rid, "step": "build", "note": "ok"})
        mid = (await a.call_tool("process_status", {"run": rid})).structured_content
        await b.call_tool("process_advance", {"run": rid, "step": "deploy"})
        end = (await a.call_tool("process_status", {"run": rid})).structured_content

    assert [s["status"] for s in run["steps"]] == ["open", "blocked"]
    assert "INVALID" in error_text(early) and "blocked" in error_text(early)
    assert [s["status"] for s in mid["steps"]] == ["done", "open"]
    assert end["run"]["status"] == "done"


async def test_process_cancel_over_http(connect):
    async with connect("alice") as a:
        await a.call_tool("space_create", {"name": "deploy", "type": "process", "definition": DEPLOY})
        rid = (await a.call_tool("process_start", {"space": "#deploy", "title": "x"})).structured_content["run"]["id"]
        r = (await a.call_tool("process_cancel", {"run": rid})).structured_content
    assert r["run"]["status"] == "cancelled" and {s["status"] for s in r["steps"]} == {"cancelled"}


async def test_job_lifecycle_over_http(connect):
    async with connect("alice") as a, connect("bob") as b:
        await a.call_tool("space_create", {"name": "jobs", "type": "list", "item_type": "job"})
        cursor = (await b.call_tool("events_wait", {"timeout": 0})).structured_content["cursor"]
        j = (await a.call_tool("job_start", {"space": "#jobs", "name": "backup", "ttl_seconds": 60}))
        j = j.structured_content
        h = (await a.call_tool("job_heartbeat", {"id": j["id"], "progress": 0.4})).structured_content
        other = await b.call_tool("job_heartbeat", {"id": j["id"]})
        f = (await a.call_tool("job_finish", {"id": j["id"], "status": "done", "result": {"files": 12}}))
        seen = (await b.call_tool("events_wait", {"cursor": cursor, "timeout": 5})).structured_content
        stale = (await b.call_tool("item_query", {"space": "#jobs", "stale": True})).structured_content

    assert j["lease"]["owner"] == "alice" and h["body"]["progress"] == 0.4
    assert "CONFLICT" in error_text(other)
    assert f.structured_content["body"]["result"] == {"files": 12}
    assert [e["action"] for e in seen["events"]] == ["job.start", "job.finish"]
    assert stale["items"] == []


async def test_events_wait_sees_process_progress(connect):
    async with connect("alice") as a, connect("bob") as b:
        await a.call_tool("space_create", {"name": "deploy", "type": "process", "definition": DEPLOY})
        rid = (await a.call_tool("process_start", {"space": "#deploy", "title": "x"})).structured_content["run"]["id"]
        cursor = (await b.call_tool("events_wait", {"timeout": 0})).structured_content["cursor"]

        async def later():
            await asyncio.sleep(0.2)
            await a.call_tool("process_advance", {"run": rid, "step": "build"})

        r, _ = await asyncio.gather(b.call_tool("events_wait", {"cursor": cursor, "timeout": 5}), later())

    ev = [(e["item"]["type"], e["item"]["status"]) for e in r.structured_content["events"]]
    assert ("process_step", "open") in ev  # deploy got unblocked
