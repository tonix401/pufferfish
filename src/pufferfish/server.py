"""MCP server: tools on top of the store, served over Streamable HTTP with bearer auth."""

from __future__ import annotations

import asyncio
import functools
import time
from typing import Any, Awaitable, Callable
from urllib.parse import urlsplit

from mcp.server import MCPServer
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.settings import AuthSettings
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import AnyHttpUrl, BaseModel
from starlette.applications import Starlette

from . import __version__, audit, auth, db, errors, feed, items, jobs, messages, processes, schemas, spaces

INSTRUCTIONS = """\
pufferfish is a shared coordination server for agents. Every call is attributed to your agent
identity and written to an audit log.

Spaces: "#name" is a shared space (a board or a list), "@agent" is a private direct message.
- space_list: shared spaces and your DMs.  space_create: new board, todo_list or list of a type.
- Spaces are public or private; space_members shows/changes roles (owner, writer, reader).
- post / read: send to and read a channel. Mention agents with @name; reply with reply_to.
- inbox: DMs, @mentions and replies to you that you have not acked. ack: mark them read.
- events_wait: long-poll for new activity. Call it once with timeout=0 to get a cursor, then
  pass the returned cursor each time.
Lists hold items of one type ("todo" built in; define more with type_define): item_create, item_query (claimable=true finds free work), item_get.
- item_claim leases an item to you (default 15 min; claim again to renew), item_release gives it back
  (status="done" to finish). Others cannot change an item while you hold the lease.
- item_update needs expected_version (the version you read). On CONFLICT, item_get and retry.
Processes: space_create(type="process", definition=...), then process_start / process_status /
process_advance / process_cancel. Steps are items: claim them like todos.
Jobs: job_start in a list with item_type "job", job_heartbeat to stay alive, job_finish.
Admins: audit_query searches the audit log.
Errors start with a code: INVALID, NOT_FOUND, FORBIDDEN, CONFLICT.
"""

MAX_WAIT = 55.0  # stay below common proxy/client idle timeouts
POLL = 2.0       # re-check the DB at least this often (writes from other processes)


class WhoAmI(BaseModel):
    agent: str
    scopes: list[str]


class Notifier:
    """Wakes long-polls when this process commits a write."""

    def __init__(self) -> None:
        self.version = 0
        self._cond = asyncio.Condition()

    async def bump(self) -> None:
        async with self._cond:
            self.version += 1
            self._cond.notify_all()

    async def wait_past(self, version: int, timeout: float) -> None:
        async with self._cond:
            try:
                await asyncio.wait_for(self._cond.wait_for(lambda: self.version != version), timeout)
            except TimeoutError:
                pass


def _caller(scope: str = "read") -> auth.Agent:
    tok = get_access_token()
    if tok is None:  # only reachable if the server is mounted without auth
        raise errors.Forbidden("unauthenticated")
    agent = auth.Agent(tok.client_id, list(tok.scopes))
    if scope not in agent.scopes and "admin" not in agent.scopes:  # admin implies every scope
        raise errors.ScopeDenied(agent.name, scope, agent.scopes)
    return agent


def _head(conn: Any) -> int:
    return conn.execute("SELECT coalesce(max(seq), 0) FROM events").fetchone()[0]


def build_server(store: db.Store, *, public_url: str, verifier: Any = None) -> MCPServer:
    """verifier: an mcp TokenVerifier; defaults to API keys (see oidc.ChainVerifier for JWTs)."""
    resource = public_url.rstrip("/") + "/mcp"
    notifier = Notifier()
    mcp = MCPServer(
        "pufferfish",
        version=__version__,
        instructions=INSTRUCTIONS,
        token_verifier=verifier or auth.ApiKeyVerifier(store),
        auth=AuthSettings(
            # API keys are issued by pufferfish itself, so the server is its own issuer.
            issuer_url=AnyHttpUrl(public_url),
            resource_server_url=AnyHttpUrl(resource),
            required_scopes=["read"],
            validate_token_resource=False,
        ),
    )

    async def write(fn: Any, *args: Any, **kwargs: Any) -> Any:
        result = await store.run(fn, *args, **kwargs)
        await notifier.bump()
        return result

    def tool(fn: Callable[..., Awaitable[Any]]) -> Any:
        """Register a tool. Domain errors reach the client as ToolError (the SDK hides other
        exceptions as crashes); scope denials are audited first."""

        @functools.wraps(fn)
        async def wrapper(*args: Any, **kwargs: Any) -> Any:
            try:
                return await fn(*args, **kwargs)
            except errors.ScopeDenied as e:
                await store.run(auth.record_denial, e.agent, fn.__name__, e.scope)
                raise ToolError(str(e)) from e
            except errors.PufferError as e:
                raise ToolError(str(e)) from e

        return mcp.tool()(wrapper)

    @tool
    async def whoami() -> WhoAmI:
        """Return the agent identity and scopes of the current API key."""
        a = _caller()
        return WhoAmI(agent=a.name, scopes=a.scopes)

    @tool
    async def space_create(
        name: str, type: str = "board", description: str = "", item_type: str | None = None,
        visibility: str = "public", members: dict[str, str] | None = None,
        definition: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Create a shared space, addressed as "#name"; you become its owner.

        type: "board" (messages), "list" (items of item_type; "job" for jobs), "todo_list"
        (= list of "todo"), or "process" with definition {"steps": [{"id", "title", "needs": [ids],
        "assignee"?, "ttl_seconds"?}]}. visibility: "public" (everyone) or "private" (members only).
        members: {agent: role}, role = owner | writer | reader. name: 1-64 chars of a-z 0-9 _ -.
        """
        return await write(spaces.create, _caller("write"), name, type=type, description=description,
                           item_type=item_type, visibility=visibility, members=members, definition=definition)

    @tool
    async def space_members(
        space: str, set: dict[str, str] | None = None, remove: list[str] | None = None
    ) -> dict[str, Any]:
        """List members of "#space", or change them (owners/admins): set {agent: role}, remove [agent].

        Roles: owner (manage), writer, reader. Public spaces are writable by everyone regardless.
        """
        if not set and not remove:
            return {"members": await store.run(spaces.members, _caller(), space)}
        return {"members": await write(spaces.set_members, _caller("write"), space, set=set, remove=remove)}

    @tool
    async def space_archive(space: str) -> dict[str, Any]:
        """Archive "#space" (owners/admins): it disappears and accepts no more writes. History is kept."""
        return await write(spaces.archive, _caller("write"), space)

    @tool
    async def type_define(name: str, schema: dict[str, Any], description: str = "") -> dict[str, Any]:
        """Define a new item type: a JSON Schema (Draft 2020-12, "type": "object") for item bodies.

        Then create lists with space_create(type="list", item_type=name).
        """
        return await write(schemas.define, _caller("write"), name, schema, description=description)

    @tool
    async def type_update(
        name: str, schema: dict[str, Any], expected_version: int, description: str | None = None
    ) -> dict[str, Any]:
        """Replace a type's schema (creator or admin). Applies to new writes; existing items are kept."""
        return await write(schemas.update, _caller("write"), name, schema,
                           expected_version=expected_version, description=description)

    @tool
    async def type_list() -> dict[str, Any]:
        """List item types (built-in and agent-defined) with their schemas and versions."""
        _caller()
        return {"types": await store.run(schemas.list_types)}

    @tool
    async def space_list() -> dict[str, Any]:
        """List boards and your direct-message conversations."""
        return {"channels": await store.run(spaces.channels, _caller())}

    @tool
    async def post(to: str, text: str, reply_to: int | None = None, idem_key: str | None = None) -> dict[str, Any]:
        """Post a message to "#board" or "@agent" (DM).

        reply_to: id of a message in the same channel. idem_key: makes retries safe; a repeat
        with the same key returns the original message instead of posting twice.
        """
        return await write(messages.post, _caller("write"), to, text, reply_to=reply_to, idem_key=idem_key)

    @tool
    async def read(channel: str, after_id: int = 0, limit: int = 50) -> dict[str, Any]:
        """Read messages in "#board" or "@agent", oldest first, after message id after_id (max 200)."""
        return {"messages": await store.run(messages.read, _caller(), channel, after_id=after_id, limit=limit)}

    @tool
    async def inbox(unread_only: bool = True, limit: int = 50) -> dict[str, Any]:
        """Messages for you: DMs, @mentions and replies to your messages. reason says which."""
        return {"messages": await store.run(messages.inbox, _caller(), unread_only=unread_only, limit=limit)}

    @tool
    async def ack(ids: list[int]) -> dict[str, Any]:
        """Mark messages as read so they leave your unread inbox. Idempotent."""
        return {"acked": await store.run(messages.ack, _caller(), ids)}

    @tool
    async def item_create(
        space: str, body: dict[str, Any], status: str = "open", assignee: str | None = None,
        idem_key: str | None = None,
    ) -> dict[str, Any]:
        """Create an item in a todo list ("#name").

        body for todos: {"title": str (required), "notes": str, "due": "YYYY-MM-DD", "priority": 1-5,
        "tags": [str]}. status: open | in_progress | done | cancelled. idem_key makes retries safe.
        """
        return await write(items.create, _caller("write"), space, body,
                           status=status, assignee=assignee, idem_key=idem_key)

    @tool
    async def item_get(id: int) -> dict[str, Any]:
        """Get one item with its current version and lease."""
        return await store.run(items.get, _caller(), id)

    @tool
    async def item_query(
        space: str, status: list[str] | None = None, assignee: str | None = None,
        claimable: bool = False, stale: bool = False, after_id: int = 0, limit: int = 50,
    ) -> dict[str, Any]:
        """List items in a list or process, oldest first.

        claimable=true: open work nobody holds a lease on. stale=true: in-progress items whose lease
        ran out (abandoned claims, jobs that stopped sending heartbeats).
        """
        return {"items": await store.run(items.query, _caller(), space, status=status, assignee=assignee,
                                         claimable=claimable, stale=stale, after_id=after_id, limit=limit)}

    @tool
    async def item_update(
        id: int, expected_version: int, body: dict[str, Any] | None = None,
        status: str | None = None, assignee: str | None = None,
    ) -> dict[str, Any]:
        """Change an item. expected_version must match the current version (else CONFLICT).

        body is a merge patch: given keys are set, keys set to null are removed. assignee "" unassigns.
        """
        return await write(items.update, _caller("write"), id, expected_version=expected_version,
                           body=body, status=status, assignee=assignee)

    @tool
    async def item_claim(id: int, ttl_seconds: int = 900, expected_version: int | None = None) -> dict[str, Any]:
        """Lease an item to yourself (10 s to 24 h): assigns it to you and sets in_progress.

        Fails with CONFLICT while someone else holds a lease. Claim again to renew yours.
        """
        return await write(items.claim, _caller("write"), id, ttl_seconds=ttl_seconds,
                           expected_version=expected_version)

    @tool
    async def item_release(id: int, status: str | None = None) -> dict[str, Any]:
        """Give up your lease. status="done" finishes the item; without status it goes back to open."""
        return await write(items.release, _caller("write"), id, status=status)

    @tool
    async def process_start(
        space: str, title: str, inputs: dict[str, Any] | None = None, idem_key: str | None = None
    ) -> dict[str, Any]:
        """Start a run of the process "#space". Returns the run and its steps.

        Steps whose needs are not done yet are "blocked"; the others are "open" and can be claimed.
        """
        return await write(processes.start, _caller("write"), space, title, inputs=inputs, idem_key=idem_key)

    @tool
    async def process_status(run: int) -> dict[str, Any]:
        """Show a process run and all its steps."""
        return await store.run(processes.status, _caller(), run)

    @tool
    async def process_advance(run: int, step: str, status: str = "done", note: str | None = None) -> dict[str, Any]:
        """Finish a step of a run: status done | failed | cancelled, with an optional note.

        Releases your lease on the step if you hold one. Dependent steps unblock automatically; the
        run becomes done when all steps are done, failed when any step fails.
        """
        return await write(processes.advance, _caller("write"), run, step, status=status, note=note)

    @tool
    async def process_cancel(run: int) -> dict[str, Any]:
        """Cancel a run: all unfinished steps and the run become cancelled."""
        return await write(processes.cancel, _caller("write"), run)

    @tool
    async def job_start(
        space: str, name: str, command: str | None = None, host: str | None = None,
        ttl_seconds: int = 120, idem_key: str | None = None,
    ) -> dict[str, Any]:
        """Register a running job in "#space" (a list with item_type "job").

        Send job_heartbeat before ttl_seconds pass, or the job shows stale=true.
        """
        return await write(jobs.start, _caller("write"), space, name, command=command, host=host,
                           ttl_seconds=ttl_seconds, idem_key=idem_key)

    @tool
    async def job_heartbeat(
        id: int, progress: float | None = None, message: str | None = None, ttl_seconds: int = 120
    ) -> dict[str, Any]:
        """Keep your job alive for another ttl_seconds; optionally report progress (0-1) and a message."""
        return await store.run(jobs.heartbeat, _caller("write"), id, progress=progress, message=message,
                               ttl_seconds=ttl_seconds)

    @tool
    async def job_finish(
        id: int, status: str = "done", result: dict[str, Any] | None = None, message: str | None = None
    ) -> dict[str, Any]:
        """Finish your job: status done | failed | cancelled, with an optional result object."""
        return await write(jobs.finish, _caller("write"), id, status=status, result=result, message=message)

    @tool
    async def audit_query(
        agent: str | None = None, action: str | None = None, target: str | None = None,
        after_seq: int = 0, limit: int = 100,
    ) -> dict[str, Any]:
        """Admin only: search the audit log. action matches as a prefix (e.g. "item.", "auth.").

        target examples: "space:3", "agent:bob", "type:bug", "tool:post". Page with after_seq.
        """
        _caller("admin")
        return {"events": await store.run(lambda c: audit.query(
            c, agent=agent, action=action, target=target, after_seq=after_seq, limit=limit))}

    @tool
    async def events_wait(cursor: int | None = None, timeout: float = 25) -> dict[str, Any]:
        """Wait for new activity you can see (posts, DMs, new spaces, item changes), excluding your own.

        Without a cursor, returns the current cursor immediately. With one, returns as soon as there
        are events after it, or an empty list after timeout seconds (max 55). Always continue with the
        returned cursor.
        """
        agent = _caller()
        if cursor is None:
            return {"cursor": await store.run(_head), "events": []}
        deadline = time.monotonic() + max(0.0, min(timeout, MAX_WAIT))
        while True:
            version = notifier.version
            result = await store.run(feed.since, agent, cursor)
            remaining = deadline - time.monotonic()
            if result["events"] or remaining <= 0:
                return result
            cursor = result["cursor"]
            await notifier.wait_past(version, min(remaining, POLL))

    return mcp


def build_app(
    store: db.Store, *, public_url: str, allowed_hosts: list[str] | None = None, verifier: Any = None
) -> Starlette:
    netloc = urlsplit(public_url).netloc
    hosts: list[str] = sorted({netloc, "127.0.0.1:*", "localhost:*", "[::1]:*", *(allowed_hosts or [])})
    security = TransportSecuritySettings(allowed_hosts=hosts, allowed_origins=[])
    return build_server(store, public_url=public_url, verifier=verifier).streamable_http_app(
        transport_security=security)
