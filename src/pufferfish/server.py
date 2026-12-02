"""MCP server: tools on top of the store, served over Streamable HTTP with bearer auth."""

from __future__ import annotations

import asyncio
import functools
import logging
import time
from contextlib import asynccontextmanager, suppress
from typing import Any, Awaitable, Callable
from urllib.parse import urlsplit

from mcp.server import MCPServer
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.settings import AuthSettings
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import AnyHttpUrl, BaseModel
from starlette.applications import Starlette

from . import (__version__, audit, auth, catchup, db, documents, errors, feed, fileapi, hookapi, items, jobs, messages, sessions,
               modules, notes, processes, schemas, search, spaces, triggers, usage)

log = logging.getLogger("pufferfish")

MAX_WAIT = 55.0  # stay below common proxy/client idle timeouts
POLL = 2.0       # re-check the DB at least this often (writes from other processes)


class WhoAmI(BaseModel):
    agent: str
    scopes: list[str]
    modules: list[str] = []


class PufferServer(MCPServer):
    """MCPServer that lists only the tools the calling key may use (see modules.py)."""

    allowed_for: Callable[[], Awaitable[set[str]]]

    async def list_tools(self) -> list[Any]:
        allowed = await self.allowed_for()
        return [t for t in await super().list_tools() if t.name in allowed]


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


def build_server(
    store: db.Store, *, public_url: str, verifier: Any = None, issuer_url: str | None = None,
    notes_space: str = "knowledge", enabled_modules: tuple[str, ...] = modules.ALL,
    notifier: Notifier | None = None,
) -> MCPServer:
    """verifier: an mcp TokenVerifier; defaults to API keys (see oidc.ChainVerifier for JWTs).

    issuer_url: the OIDC issuer to advertise as authorization server in the protected-resource
    metadata, so MCP clients can log in there. Defaults to this server (API keys only)."""
    resource = public_url.rstrip("/") + "/mcp"
    notifier = notifier or Notifier()
    server_modules = modules.parse(enabled_modules)
    mcp = PufferServer(
        "pufferfish",
        version=__version__,
        instructions=modules.instructions(server_modules, notes_space),
        token_verifier=verifier or auth.ApiKeyVerifier(store),
        auth=AuthSettings(
            # API keys are issued by pufferfish itself, so without an OIDC issuer the server is its own.
            issuer_url=AnyHttpUrl(issuer_url or public_url),
            resource_server_url=AnyHttpUrl(resource),
            required_scopes=["read"],
            validate_token_resource=False,
        ),
    )

    async def write(fn: Any, *args: Any, **kwargs: Any) -> Any:
        result = await store.run(fn, *args, **kwargs)
        await notifier.bump()
        try:  # the write is committed; a failing index must not make it look failed
            await store.run(search.sync, store.embedder)
        except Exception:  # noqa: BLE001
            log.warning("search index update failed", exc_info=True)
        return result

    async def _count(tool_name: str, ok: bool, started: float) -> None:
        """Usage metrics must never break a tool call."""
        try:
            tok = get_access_token()
            if tok is not None:
                await store.run(usage.record, tok.client_id, tool_name, ok, int((time.monotonic() - started) * 1000))
        except Exception:  # noqa: BLE001
            log.warning("could not record usage for %s", tool_name, exc_info=True)

    async def my_modules() -> tuple[str, ...]:
        """What the calling key may use: the server's modules narrowed by the key's own list."""
        tok = get_access_token()
        key = await store.run(auth.agent_modules, tok.client_id) if tok is not None else None
        return modules.effective(server_modules, key)

    async def allowed_tools() -> set[str]:
        return modules.tools_for(await my_modules())

    mcp.allowed_for = allowed_tools

    def tool(fn: Callable[..., Awaitable[Any]]) -> Any:
        """Register a tool. Domain errors reach the client as ToolError (the SDK hides other
        exceptions as crashes); scope denials are audited first."""

        @functools.wraps(fn)
        async def wrapper(*args: Any, **kwargs: Any) -> Any:
            started, ok = time.monotonic(), False
            try:
                modules.check(fn.__name__, await my_modules())
                result = await fn(*args, **kwargs)
                ok = True
                return result
            except errors.ScopeDenied as e:
                await store.run(auth.record_denial, e.agent, fn.__name__, e.scope)
                raise ToolError(str(e)) from e
            except errors.PufferError as e:
                raise ToolError(str(e)) from e
            finally:
                await _count(fn.__name__, ok, started)

        return mcp.tool()(wrapper)

    @tool
    async def whoami() -> WhoAmI:
        """Return the agent identity and scopes of the current API key."""
        a = _caller()
        return WhoAmI(agent=a.name, scopes=a.scopes, modules=list(await my_modules()))

    @tool
    async def catch_up() -> dict[str, Any]:
        """Start of a session, one call: who you are, your modules, unread messages, items assigned to you, approvals
        waiting for the user, recent knowledge-base changes by others, and a cursor for events_wait."""
        agent = _caller()
        enabled = await my_modules()
        return await store.run(catchup.run, agent, enabled, notes_space=notes_space)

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
    async def search_items(
        query: str, mode: str = "hybrid", space: str | None = None, limit: int = 10,
        fusion: str | None = None, alpha: float | None = None, expand: float | None = None,
        kinds: list[str] | None = None,
    ) -> dict[str, Any]:
        """Search items in the spaces you can see. mode: hybrid (default) | text | semantic.

        kinds narrows to ["note"], ["document"] or ["task"] (messages are not indexed).

        text = words (stemmed, prefix-matched, ranked by BM25, snippets mark hits with « »); semantic =
        meaning, by embedding similarity of the best-matching passage (only if the server has an embedder;
        check semantic_enabled); hybrid fuses both. space limits it to one list ("#notes"). Returns ids;
        read them with item_get. The server's ranking defaults rarely need changing; fusion (rrf | weighted),
        alpha (weight of meaning in weighted) and expand (pull in notes linked from the best hits, 0-1)
        override them for one call. found_by says why an item matched: text, semantic or link.
        """
        agent = _caller()
        return await store.run(search.run_search, agent, query, mode=mode, space=space, limit=limit,
                               embedder=store.embedder, fusion=fusion, alpha=alpha, expand=expand, kinds=kinds)

    @tool
    async def item_links(ref: str, space: str | None = None) -> dict[str, Any]:
        """Links of one item: what it links to ([[wikilinks]] in its text; item=null means dangling) and its backlinks.

        ref: an item id, or a title / path ("Host System", "reference/Host System.md"); space narrows a title.
        """
        agent = _caller()

        def go(conn: Any) -> dict[str, Any]:
            return search.links(conn, agent, search.find(conn, agent, ref, space))

        return await store.run(go)

    @tool
    async def item_related(ref: str, space: str | None = None, limit: int = 10) -> dict[str, Any]:
        """Items most like one item: by meaning (or by link proximity without an embedder), with `linked` saying
        whether they already link to each other. ref: an item id or a title / path."""
        agent = _caller()

        def go(conn: Any) -> dict[str, Any]:
            return search.related(conn, agent, search.find(conn, agent, ref, space), limit=limit,
                                  embedder=store.embedder)

        return await store.run(go)

    @tool
    async def kb_report(space: str | None = None, limit: int = 20, min_similarity: float = search.SUGGEST_MIN) -> dict[str, Any]:
        """Health of a list of linked notes: dangling [[links]], items nothing links to or from, and (with an
        embedder) pairs of similar items that do not link yet (suggestions: add a [[link]] where it helps)."""
        agent = _caller()
        return await store.run(search.report, agent, space=space, embedder=store.embedder, limit=limit,
                               min_similarity=min_similarity)

    def _notes(space: str | None) -> str:
        return space or "#" + notes_space

    @tool
    async def note_view(
        path: str = "", space: str | None = None, version: int | None = None,
        start_line: int | None = None, end_line: int | None = None,
    ) -> dict[str, Any]:
        """Read a note or list a folder. path "" lists the top folder; "projects/" a subfolder (its folders with
        note counts, and its notes with titles and sizes); "projects/ideas.md" (".md" optional) returns the
        content and version. start_line/end_line (1-based) read part of a long note; version reads an older one.
        Unknown paths fail with suggestions. Find notes by topic with search_items."""
        return await store.run(notes.view, _caller(), _notes(space), path, version=version,
                               start_line=start_line, end_line=end_line)

    @tool
    async def note_write(
        path: str, content: str, expected_version: int | None = None, title: str | None = None,
        space: str | None = None,
    ) -> dict[str, Any]:
        """Create a note at path with this Markdown content (frontmatter included, as in a .md file). To replace
        an existing note completely pass the expected_version you read; for small changes use note_edit.
        Link other notes with [[Note name]]."""
        return await write(notes.write, _caller("write"), _notes(space), path, content,
                           expected_version=expected_version, title=title)

    @tool
    async def note_edit(
        path: str, old_str: str, new_str: str, space: str | None = None, expected_version: int | None = None,
    ) -> dict[str, Any]:
        """Replace the one occurrence of old_str in a note with new_str (copy old_str exactly, with enough context
        to be unique; new_str "" deletes it). old_str "" appends new_str at the end, e.g. a new log line."""
        return await write(notes.edit, _caller("write"), _notes(space), path, old_str, new_str,
                           expected_version=expected_version)

    @tool
    async def note_move(path: str, new_path: str, space: str | None = None, update_links: bool = True) -> dict[str, Any]:
        """Rename or move a note. [[Links]] to it in other notes are rewritten (links_updated counts the notes)."""
        return await write(notes.move, _caller("write"), _notes(space), path, new_path, update_links=update_links)

    @tool
    async def note_delete(path: str, space: str | None = None) -> dict[str, Any]:
        """Delete a note. It is archived with all versions; a person can restore it in the dashboard."""
        return await write(notes.delete, _caller("write"), _notes(space), path)

    @tool
    async def note_history(path: str, space: str | None = None) -> list[dict[str, Any]]:
        """Versions of a note, newest first: who wrote each and when. note_view(path, version=n) reads one."""
        return await store.run(notes.history, _caller(), _notes(space), path)

    @tool
    async def doc_add(
        space: str, filename: str, data_base64: str, title: str | None = None, notes: str | None = None,
        tags: list[str] | None = None, path: str | None = None,
    ) -> dict[str, Any]:
        """Store a small file (up to 5 MB) in a document list ("#uni", made with space_create(type="document_list")).

        data_base64: the file's bytes, base64. For bigger files POST them to /files (see docs/documents.md;
        `pufferfish doc add` does it). PDF, DOCX, PPTX, Markdown and text are read, so search_items finds them
        by content; other types are stored without text. The same file twice in one list returns the first
        (duplicate=true). path (e.g. "uni/ml/slides") groups documents in the graph.
        """
        import base64
        import binascii

        agent = _caller("write")
        try:
            data = base64.b64decode(data_base64, validate=True)
        except (binascii.Error, ValueError) as e:
            raise ToolError("INVALID: data_base64 is not valid base64") from e
        if len(data) > documents.MAX_INLINE:
            raise ToolError(f"INVALID: tool calls carry at most {documents.MAX_INLINE // 1024 // 1024} MB; "
                            "POST bigger files to /files")
        try:
            item = await fileapi.save(store, agent, space, data, {"filename": filename, "title": title, "notes": notes,
                                                                   "tags": tags, "path": path})
        except errors.PufferError as e:
            raise ToolError(str(e)) from e
        await notifier.bump()
        return item

    @tool
    async def doc_read(
        id: int, page: int | None = None, query: str | None = None, offset: int = 0, limit: int = 20000,
    ) -> dict[str, Any]:
        """Read the text of a document: a page or slide (page=3), the pages that best match words (query="..."),
        or the text from character offset in slices of limit (follow next_offset). Includes `download`, the path
        to GET with your API key for the original file."""
        agent = _caller()
        return await store.run(documents.read, agent, id, page=page, query=query, offset=offset, limit=limit)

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
    async def process_advance(
        run: int, step: str, status: str = "done", note: str | None = None, result: str | None = None,
    ) -> dict[str, Any]:
        """Finish a step of a run: status done | failed | cancelled, with an optional note and result.

        Releases your lease on the step if you hold one. Dependent steps unblock automatically; the
        run becomes done when all steps are done, failed when any step fails (after its retries). result is a
        short outcome that later steps can branch on with `when`.
        """
        return await write(processes.advance, _caller("write"), run, step, status=status, note=note, result=result)

    @tool
    async def process_pending(space: str | None = None) -> dict[str, Any]:
        """Approval steps waiting for a human decision, in runs you can see: run, step, what it is about, since when."""
        agent = _caller()
        return {"pending": await store.run(processes.pending, agent, space)}

    @tool
    async def process_decide(run: int, step: str, decision: str, comment: str | None = None) -> dict[str, Any]:
        """Approve or reject an approval step (decision: approve | reject). Needs the approve scope, which an agent
        only has when the user gave it on purpose: relay the user's decision, never decide on your own."""
        return await write(processes.decide, _caller("approve"), run, step, decision, comment=comment)

    @tool
    async def process_cancel(run: int) -> dict[str, Any]:
        """Cancel a run: all unfinished steps and the run become cancelled."""
        return await write(processes.cancel, _caller("write"), run)

    @tool
    async def trigger_create(
        space: str, name: str, kind: str, config: dict[str, Any] | None = None, title: str | None = None,
        inputs: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Start runs of the process "#space" automatically. kind and config:
        schedule {"cron": "0 7 * * *", "tz": "Europe/Berlin"} or {"every_seconds": 3600};
        webhook {} (the result has a token, shown once; POST /hooks/<id> with it; the JSON body becomes input payload);
        event {"space": "#inbox", "actions": ["item.create"]} (a run per matching event in that space).
        title may use {name} {date} {time} and scalar inputs. Runs act with your authority, so keep your write access.
        """
        return await write(triggers.create, _caller("write"), space, name, kind, config, title=title, inputs=inputs)

    @tool
    async def trigger_list(space: str | None = None) -> dict[str, Any]:
        """Triggers on the processes you can see: kind, config, enabled, next_due, last run, last_error. No secrets."""
        agent = _caller()
        return {"triggers": await store.run(triggers.list_for, agent, space)}

    @tool
    async def trigger_set(name: str, enabled: bool) -> dict[str, Any]:
        """Pause (enabled=false) or resume a trigger. Resuming does not catch up on what was missed."""
        return await write(triggers.set_enabled, _caller("write"), name, enabled)

    @tool
    async def trigger_delete(name: str) -> dict[str, Any]:
        """Delete a trigger (its past runs stay)."""
        return await write(triggers.delete, _caller("write"), name)

    @tool
    async def trigger_fire(name: str, inputs: dict[str, Any] | None = None) -> dict[str, Any]:
        """Start a run from a trigger now (to test it), as yourself. inputs are added to the trigger's inputs."""
        return await write(triggers.fire_now, _caller("write"), name, inputs)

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
    async def device_register(name: str, runtimes: list[str], profiles: list[str]) -> dict[str, Any]:
        """Runner: announce this device (call every minute or so; it also shows the device online).

        runtimes: claude and/or hermes. profiles: the allowlist of profile names you will run, e.g.
        "readonly", "repo-edit". The dashboard can only pick from these. Only you can claim for the device.
        """
        return await write(sessions.register_device, _caller("write"), name, runtimes, profiles)

    @tool
    async def session_claim(device: str, wait_seconds: float = 25, ttl_seconds: int = 120) -> dict[str, Any]:
        """Runner: take the next queued dashboard session for your device, waiting up to wait_seconds (max 55).

        Returns {"session": {...}} or {"session": null}. A claimed session needs session_heartbeat within
        ttl_seconds, or it shows stale.
        """
        agent = _caller("write")
        deadline = time.monotonic() + max(0.0, min(wait_seconds, MAX_WAIT))
        while True:
            version = notifier.version
            got = await write(sessions.claim, agent, device, ttl_seconds=ttl_seconds)
            remaining = deadline - time.monotonic()
            if got is not None or remaining <= 0:
                return {"session": got}
            await notifier.wait_past(version, min(remaining, POLL))

    @tool
    async def session_events(id: int, events: list[dict[str, Any]], external_id: str | None = None) -> dict[str, Any]:
        """Runner: append events to your session (up to 200 per call).

        Each event: {"kind", "payload", "agent"?, "parent_seq"?}. kind is one of user_message, assistant_message,
        thinking, tool_call, tool_result, subagent_start, subagent_end, approval, status, error. Nest a tool_result
        or a subagent's turns under the event that started them with parent_seq. Long text is truncated and
        credentials are blanked on the server. external_id is the runtime's own session id.
        """
        return await write(sessions.add_events, _caller("write"), id, events, external_id=external_id)

    @tool
    async def session_heartbeat(id: int, ttl_seconds: int = 120) -> dict[str, Any]:
        """Runner: keep your session alive. Returns {"cancel": bool, "messages": [{"id","text"}], "status"}.

        If cancel is true, stop the agent and call session_finish with status cancelled. Messages are
        follow-up prompts from the dashboard, delivered once.
        """
        return await store.run(sessions.heartbeat, _caller("write"), id, ttl_seconds=ttl_seconds)

    @tool
    async def session_finish(id: int, status: str = "done", result: dict[str, Any] | None = None) -> dict[str, Any]:
        """Runner: end your session: status done | failed | cancelled, with an optional result object."""
        return await write(sessions.finish, _caller("write"), id, status=status, result=result)

    @tool
    async def session_approval_request(id: int, tool: str, input: dict[str, Any] | None = None) -> dict[str, Any]:
        """Runner: ask the dashboard to allow a tool call. Poll session_approval until status is not pending."""
        return await write(sessions.request_approval, _caller("write"), id, tool, input)

    @tool
    async def session_approval(approval_id: int, wait_seconds: float = 25) -> dict[str, Any]:
        """Runner: the state of an approval request (pending | approved | denied), waiting up to wait_seconds."""
        agent = _caller("write")
        deadline = time.monotonic() + max(0.0, min(wait_seconds, MAX_WAIT))
        while True:
            version = notifier.version
            ap = await store.run(sessions.approval_status, agent, approval_id)
            remaining = deadline - time.monotonic()
            if ap["status"] != "pending" or remaining <= 0:
                return ap
            await notifier.wait_past(version, min(remaining, POLL))

    @tool
    async def session_report(
        device: str, runtime: str, external_id: str, events: list[dict[str, Any]], cwd: str | None = None,
        prompt: str | None = None, status: str | None = None,
    ) -> dict[str, Any]:
        """Hooks: show a session started in a terminal. Creates it on first call, then appends events.

        external_id is the runtime's own session id. status (done | failed | cancelled) ends it.
        """
        return await write(sessions.report, _caller("write"), device=device, runtime=runtime,
                           external_id=external_id, events=events, cwd=cwd, prompt=prompt, status=status)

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
    async def usage_report(
        model: str, input_tokens: int = 0, output_tokens: int = 0, cost_usd: float | None = None,
        session: str | None = None, note: str | None = None,
    ) -> dict[str, Any]:
        """Report your own LLM usage (tokens, cost) so it shows on the dashboard. Call once per session or task.

        pufferfish cannot measure this itself; it only stores what agents report about themselves.
        """
        return await write(usage.report, _caller("write"), model=model, input_tokens=input_tokens,
                           output_tokens=output_tokens, cost_usd=cost_usd, session=session, note=note)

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
    store: db.Store, *, public_url: str, allowed_hosts: list[str] | None = None, verifier: Any = None,
    issuer_url: str | None = None, ui: Any = None, notes_space: str = "knowledge", scheduler: bool = True,
    scheduler_interval: float = triggers.TICK_SECONDS, enabled_modules: tuple[str, ...] = modules.ALL,
) -> Starlette:
    """ui: a pufferfish.ui.UiConfig to serve the read-only dashboard under /ui."""
    netloc = urlsplit(public_url).netloc
    hosts: list[str] = sorted({netloc, "127.0.0.1:*", "localhost:*", "[::1]:*", *(allowed_hosts or [])})
    security = TransportSecuritySettings(allowed_hosts=hosts, allowed_origins=[])
    notifier = Notifier()
    app = build_server(store, public_url=public_url, verifier=verifier, issuer_url=issuer_url,
                       notes_space=notes_space, enabled_modules=enabled_modules,
                       notifier=notifier).streamable_http_app(
        transport_security=security)
    app.router.routes[0:0] = fileapi.routes(store, verifier or auth.ApiKeyVerifier(store))
    on = modules.parse(enabled_modules)
    if "automation" in on:
        app.router.routes[0:0] = hookapi.routes(store)
    if scheduler and "automation" in on:
        inner = app.router.lifespan_context

        @asynccontextmanager
        async def lifespan(a: Any) -> Any:
            async with inner(a):
                task = asyncio.create_task(triggers.scheduler(store, scheduler_interval))
                try:
                    yield
                finally:
                    task.cancel()
                    with suppress(asyncio.CancelledError):
                        await task

        app.router.lifespan_context = lifespan
    if ui is not None:
        from . import ui as dashboard

        app.router.routes[0:0] = dashboard.routes(store, ui, public_url, on, notes_space, notifier)
    return app
