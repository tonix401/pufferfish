"""Web dashboard for pufferfish, served under /ui next to the MCP endpoint.

Pages are static files that fetch JSON from /ui/api/*. Reads are GET. Writes are POST and need the session,
its CSRF token (X-CSRF-Token) and an Origin equal to the public URL; they act as "ui:<user>", a name no agent can
have, which may see and change every space, and go through the same functions (validation, versions, audit) as
the agents' tools.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from importlib import resources
from typing import Any, Awaitable, Callable

from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from starlette.routing import Route

from urllib.parse import urlsplit

from .. import (audit, db, documents, errors, fileapi, items, messages, modules, notes, processes, search, sessions,
                  spaces, triggers)
from ..auth import Agent
from . import queries
from .session import LOGIN_COOKIE, LOGIN_TTL, SESSION_COOKIE, Oidc, UiConfig, sign, unsign

__all__ = ["UiConfig", "routes"]

log = logging.getLogger("pufferfish.ui")

CSP = ("default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
       "frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
HEADERS = {"Content-Security-Policy": CSP, "X-Content-Type-Options": "nosniff", "Referrer-Policy": "same-origin",
           "Cache-Control": "no-store"}
CHAIN_TTL = 120  # seconds a chain verification result is reused


def _static(name: str) -> bytes:
    return (resources.files(__package__) / "static" / name).read_bytes()


def _page(title: str, body: str, status: int = 200) -> HTMLResponse:
    html = (f"<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
            f"<link rel=icon type=image/svg+xml href=/ui/favicon.svg><link rel=stylesheet href=/ui/style.css><title>{title}</title><main class=plain>{body}</main>")
    return HTMLResponse(html, status, headers=HEADERS)


def routes(store: db.Store, cfg: UiConfig, public_url: str, enabled: tuple[str, ...] = modules.ALL,
           notes_space: str = "knowledge", notifier: Any = None) -> list[Route]:
    oidc = Oidc(cfg)
    redirect_uri = public_url.rstrip("/") + "/ui/callback"
    chain: dict[str, Any] = {"at": 0.0, "value": None}

    def cookie(resp: Response, name: str, value: str, ttl: int) -> None:
        resp.set_cookie(name, value, max_age=ttl, path="/ui", httponly=True, secure=cfg.secure_cookies, samesite="lax")

    def session(request: Request) -> dict[str, Any] | None:
        return unsign(cfg.secret, request.cookies.get(SESSION_COOKIE))

    async def login(request: Request) -> Response:
        try:
            url, saved = await asyncio.to_thread(oidc.start, redirect_uri)
        except Exception:  # noqa: BLE001
            log.exception("dashboard login: identity provider unreachable")
            return _page("Sign-in unavailable", "<h1>Sign-in unavailable</h1><p>The identity provider could not be reached.</p>", 502)
        resp = RedirectResponse(url, 303, headers=HEADERS)
        cookie(resp, LOGIN_COOKIE, sign(cfg.secret, saved, ttl=LOGIN_TTL), LOGIN_TTL)
        return resp

    async def callback(request: Request) -> Response:
        saved = unsign(cfg.secret, request.cookies.get(LOGIN_COOKIE))
        q = request.query_params
        if saved is None or q.get("state") != saved.get("state") or not q.get("code"):
            return _page("Sign-in failed", "<h1>Sign-in failed</h1><p>The login expired or was not started here. "
                         "<a href=/ui/login>Try again</a>.</p>", 400)
        try:
            claims = await asyncio.to_thread(oidc.finish, q["code"], redirect_uri, saved)
        except Exception:  # noqa: BLE001
            log.warning("dashboard login: token exchange failed", exc_info=True)
            return _page("Sign-in failed", "<h1>Sign-in failed</h1><p><a href=/ui/login>Try again</a>.</p>", 400)
        user = str(claims.get(cfg.user_claim) or claims.get("email") or claims.get("sub"))
        if not cfg.allows(claims):
            log.warning("dashboard login: %s is not on the admin list", user)
            return _page("Not allowed", f"<h1>Not allowed</h1><p>{_esc(user)} is not on this dashboard's admin list.</p>"
                         "<p><a href=/ui/logout>Sign out</a></p>", 403)
        resp = RedirectResponse("/ui/", 303, headers=HEADERS)
        cookie(resp, SESSION_COOKIE, sign(cfg.secret, {"user": user, "csrf": _token()}, ttl=cfg.session_seconds),
               cfg.session_seconds)
        resp.delete_cookie(LOGIN_COOKIE, path="/ui")
        return resp

    async def logout(request: Request) -> Response:
        resp = _page("Signed out", "<h1>Signed out</h1><p><a href=/ui/login>Sign in again</a></p>")
        resp.delete_cookie(SESSION_COOKIE, path="/ui")
        return resp

    async def index(request: Request) -> Response:
        if session(request) is None:
            return RedirectResponse("/ui/login", 303, headers=HEADERS)
        return HTMLResponse(_static("index.html"), headers=HEADERS)

    def asset(name: str, media: str) -> Callable[[Request], Awaitable[Response]]:
        body = _static(name)

        async def handler(request: Request) -> Response:
            return Response(body, media_type=media, headers={**HEADERS, "Cache-Control": "no-cache"})

        return handler

    def api(fn: Callable[..., Any]) -> Callable[[Request], Awaitable[Response]]:
        """Wrap a read-only query: needs a session, runs on the store thread, returns JSON."""

        async def handler(request: Request) -> Response:
            if session(request) is None:
                return JSONResponse({"error": "not signed in"}, 401, headers=HEADERS)
            try:
                data = await store.run(lambda _conn: fn(request))
            except (ValueError, errors.Invalid) as e:
                return JSONResponse({"error": str(e)}, 400, headers=HEADERS)
            except errors.NotFound:
                data = None
            if data is None:
                return JSONResponse({"error": "not found"}, 404, headers=HEADERS)
            return JSONResponse(data, headers=HEADERS)

        return handler

    def _int(request: Request, key: str) -> int | None:
        v = request.query_params.get(key)
        if v in (None, ""):
            return None
        try:
            return int(v)
        except ValueError:
            raise ValueError(f"{key} must be a number") from None

    def _float(request: Request, key: str) -> float | None:
        v = request.query_params.get(key)
        if v in (None, ""):
            return None
        try:
            return float(v)
        except ValueError:
            raise ValueError(f"{key} must be a number") from None

    def me(request: Request) -> dict[str, Any]:
        s = session(request) or {}
        return {"user": s.get("user"), "csrf": s.get("csrf"), "version": _version(), "modules": list(enabled),
                "notes_space": notes_space}

    def overview(request: Request) -> dict[str, Any]:
        data = queries.overview(store.conn)
        if time.monotonic() - chain["at"] > CHAIN_TTL or chain["value"] is None:
            chain.update(at=time.monotonic(), value=queries.verify_chain(store.conn))
        return {**data, "chain": chain["value"]}

    def verify(request: Request) -> dict[str, Any]:
        chain.update(at=time.monotonic(), value=queries.verify_chain(store.conn))
        return chain["value"]

    def audit_query(request: Request) -> dict[str, Any]:
        p = request.query_params
        return queries.audit_page(
            store.conn, agent=p.get("agent") or None, action=p.get("action") or None, q=p.get("q") or None,
            since=p.get("since") or None, until=p.get("until") or None, before=_int(request, "before"),
            limit=_int(request, "limit") or 100, denials=p.get("denials") == "1")

    def export(request: Request) -> Response:
        if session(request) is None:
            return JSONResponse({"error": "not signed in"}, 401, headers=HEADERS)

        async def lines():
            rows = await store.run(lambda c: list(audit.export(c)))
            for r in rows:
                yield r + "\n"

        return StreamingResponse(lines(), media_type="application/x-ndjson", headers={
            **HEADERS, "Content-Disposition": 'attachment; filename="pufferfish-audit.jsonl"'})

    def find(request: Request) -> dict[str, Any]:
        p = request.query_params
        return search.run_search(store.conn, None, p.get("q") or "", mode=p.get("mode") or "hybrid",
                                 space=p.get("space") or None, limit=_int(request, "limit") or 20,
                                 embedder=store.embedder, fusion=p.get("fusion") or None,
                                 alpha=_float(request, "alpha"), expand=_float(request, "expand"))

    def doc_text(request: Request) -> dict[str, Any]:
        p = request.query_params
        return documents.read(store.conn, None, request.path_params["id"], page=_int(request, "page"),
                              query=p.get("q") or None, offset=_int(request, "offset") or 0, limit=_int(request, "limit") or 20000)

    async def download(request: Request) -> Response:
        if session(request) is None:
            return RedirectResponse("/ui/login", 303, headers=HEADERS)
        try:
            path, filename, mime = await store.run(documents.file_info, None, request.path_params["id"], store.files_dir)
        except errors.PufferError as e:
            return fileapi.error_response(e)
        return fileapi.file_response(path, filename, mime)

    origin_ok = f"{urlsplit(public_url).scheme}://{urlsplit(public_url).netloc}"

    def guard(request: Request) -> tuple[dict[str, Any] | None, Response | None]:
        """The session of a write request, or the response refusing it."""
        s = session(request)
        if s is None:
            return None, JSONResponse({"error": "not signed in"}, 401, headers=HEADERS)
        if request.headers.get("origin") != origin_ok or request.headers.get("x-csrf-token") != s.get("csrf"):
            return None, JSONResponse({"error": "rejected: not a same-origin request from the dashboard"}, 403,
                                      headers=HEADERS)
        return s, None

    def actor(s: dict[str, Any]) -> Agent:
        return Agent("ui:" + str(s.get("user")), ["read", "write", "admin"])

    def writer(fn: Callable[[Request, Agent, dict[str, Any]], Any]) -> Callable[[Request], Awaitable[Response]]:
        """Wrap a dashboard write: guarded, JSON in and out, runs on the store thread, then updates the index."""

        async def handler(request: Request) -> Response:
            s, refused = guard(request)
            if refused is not None:
                return refused
            try:
                raw = await fileapi.read_body(request, 2 * 1024 * 1024)
                payload = json.loads(raw or b"{}")
                if not isinstance(payload, dict):
                    raise errors.Invalid("send a JSON object")
                data = await store.run(lambda _c: fn(request, actor(s), payload))  # type: ignore[arg-type]
            except json.JSONDecodeError:
                return JSONResponse({"error": "the request is not JSON"}, 400, headers=HEADERS)
            except errors.PufferError as e:
                r = fileapi.error_response(e)
                r.headers.update(HEADERS)
                return r
            try:
                await store.run(search.sync, store.embedder)
            except Exception:  # noqa: BLE001
                log.warning("search index update failed after a dashboard write", exc_info=True)
            if notifier is not None:
                await notifier.bump()  # wake runners and live session views
            return JSONResponse(data, headers=HEADERS)

        return handler

    def _label(space_id: int) -> str:
        row = store.conn.execute("SELECT type, name FROM spaces WHERE id = ?", (space_id,)).fetchone()
        if row is None:
            raise errors.NotFound(f"no space {space_id}")
        if row["type"] == "dm":
            raise errors.Invalid("direct messages between agents are read-only here")
        return "#" + row["name"]

    def _opt_int(payload: dict[str, Any], key: str) -> int | None:
        v = payload.get(key)
        if v is None:
            return None
        if not isinstance(v, int) or isinstance(v, bool):
            raise errors.Invalid(f"{key} must be a number")
        return v

    def item_create(request: Request, who: Agent, p: dict[str, Any]) -> dict[str, Any]:
        return items.create(store.conn, who, str(p.get("space") or ""), p.get("body") or {},
                            status=p.get("status") or "open", assignee=p.get("assignee") or None)

    def item_update(request: Request, who: Agent, p: dict[str, Any]) -> dict[str, Any]:
        iid = request.path_params["id"]
        version = _opt_int(p, "expected_version")
        if version is None:
            raise errors.Invalid("expected_version is needed")
        row = store.conn.execute(f"{items._SELECT} WHERE i.id = ?", (iid,)).fetchone()
        if row is not None and row["s_item_type"] == "note" and p.get("status") and p["status"] != "archived" \
                and row["status"] == "archived":  # undelete: the path must be free again
            path = json.loads(row["body"])["path"]
            if notes._find(store.conn, store.conn.execute("SELECT * FROM spaces WHERE id = ?", (row["space_id"],)).fetchone(), path):
                raise errors.Conflict(f"another note uses {path} now; move it first")
        return items.update(store.conn, who, iid, expected_version=version, body=p.get("body"),
                            status=p.get("status"), assignee=p.get("assignee"))

    def item_restore(request: Request, who: Agent, p: dict[str, Any]) -> dict[str, Any]:
        version, expected = _opt_int(p, "version"), _opt_int(p, "expected_version")
        if version is None or expected is None:
            raise errors.Invalid("version and expected_version are needed")
        return items.restore(store.conn, who, request.path_params["id"], version=version, expected_version=expected)

    def note_save(request: Request, who: Agent, p: dict[str, Any]) -> dict[str, Any]:
        """Create or save a note; a changed path moves it first (links follow)."""
        space, path = str(p.get("space") or ""), str(p.get("path") or "")
        new_path = p.get("new_path")
        version = _opt_int(p, "expected_version")
        content, title = str(p.get("content") or ""), (p.get("title") or None)
        if version is not None:
            cur = notes.view(store.conn, who, space, path)
            if cur["version"] != version:
                raise errors.Conflict(f"the note changed meanwhile (now version {cur['version']}); reload it")
            if new_path and notes.norm_path(new_path) != notes.norm_path(path):
                moved = notes.move(store.conn, who, space, path, new_path)
                path, version = new_path, moved["version"]
                cur = notes.view(store.conn, who, space, path)
            if cur["content"] == content and (title is None or title == cur["title"]):
                return {"id": cur["id"], "path": cur["path"], "title": cur["title"], "version": cur["version"],
                        "created": False}
        return notes.write(store.conn, who, space, path, content, expected_version=version, title=title)

    def note_delete(request: Request, who: Agent, p: dict[str, Any]) -> dict[str, Any]:
        return notes.delete(store.conn, who, str(p.get("space") or ""), str(p.get("path") or ""))

    def space_create(request: Request, who: Agent, p: dict[str, Any]) -> dict[str, Any]:
        return spaces.create(store.conn, who, str(p.get("name") or ""), type=str(p.get("type") or "board"),
                             description=str(p.get("description") or ""), item_type=p.get("item_type") or None,
                             visibility=str(p.get("visibility") or "public"),
                             members={str(k): str(v) for k, v in (p.get("members") or {}).items()})

    def space_archive(request: Request, who: Agent, p: dict[str, Any]) -> dict[str, Any]:
        return spaces.archive(store.conn, who, _label(request.path_params["id"]))

    def chat_post(request: Request, who: Agent, p: dict[str, Any]) -> dict[str, Any]:
        return messages.post(store.conn, who, _label(request.path_params["id"]), str(p.get("text") or ""),
                             reply_to=_opt_int(p, "reply_to"))

    def inbox(request: Request) -> dict[str, Any]:
        s = session(request) or {}
        user = "ui:" + str(s.get("user"))
        data = queries.overview(store.conn)
        if time.monotonic() - chain["at"] > CHAIN_TTL or chain["value"] is None:
            chain.update(at=time.monotonic(), value=queries.verify_chain(store.conn))
        out: dict[str, Any] = {"attention": data["attention"], "chain": chain["value"], "approvals": [], "review": None,
                               "session_approvals": []}
        if "automation" in enabled:
            out["approvals"] = processes.pending(store.conn)
            out["session_approvals"] = sessions.pending_approvals(store.conn)
        if "knowledge" in enabled:
            out["review"] = queries.review_edits(store.conn, user)
        return out

    def review_done(request: Request, who: Agent, p: dict[str, Any]) -> dict[str, Any]:
        seq = _opt_int(p, "seq")
        if seq is None:
            raise errors.Invalid("seq is needed")
        with db.tx(store.conn):
            return {"reviewed_seq": queries.mark_reviewed(store.conn, who.name, seq, _opt_int(p, "item"))}

    def run_decide(request: Request, who: Agent, p: dict[str, Any]) -> dict[str, Any]:
        return processes.decide(store.conn, who, request.path_params["id"], str(p.get("step") or ""),
                                str(p.get("decision") or ""), comment=str(p["comment"]) if p.get("comment") else None)

    def note_tree(request: Request) -> dict[str, Any]:
        return queries.note_tree(store.conn, request.query_params.get("space") or None)

    async def upload(request: Request) -> Response:
        """A document upload (raw file body; metadata in the query string)."""
        s, refused = guard(request)
        if refused is not None or s is None:
            return refused  # type: ignore[return-value]
        space = request.query_params.get("space")
        if not space:
            return JSONResponse({"error": "choose a document list"}, 400, headers=HEADERS)
        try:
            data = await fileapi.read_body(request, documents.MAX_BYTES)
            item = await fileapi.save(store, actor(s), space, data, fileapi.upload_args(request), override_acl=True)
        except errors.PufferError as e:
            r = fileapi.error_response(e)
            r.headers.update(HEADERS)
            return r
        return JSONResponse(item, 200 if item["duplicate"] else 201, headers=HEADERS)

    def item(request: Request) -> dict[str, Any] | None:
        data = queries.item_detail(store.conn, request.path_params["id"])
        if data is not None and data["item"]["type"] not in ("job", "process_step", "process_run"):
            data["related"] = search.related(store.conn, None, request.path_params["id"], limit=8,
                                             embedder=store.embedder)
        return data

    def report(request: Request) -> dict[str, Any]:
        return search.report(store.conn, None, space=request.query_params.get("space") or None,
                             embedder=store.embedder, limit=_int(request, "limit") or 30,
                             min_similarity=_float(request, "min_similarity") or search.SUGGEST_MIN)

    def session_create(request: Request, who: Agent, p: dict[str, Any]) -> dict[str, Any]:
        return sessions.create(store.conn, who, runtime=str(p.get("runtime") or ""), device=str(p.get("device") or ""),
                               profile=str(p.get("profile") or ""), prompt=str(p.get("prompt") or ""),
                               cwd=str(p["cwd"]) if p.get("cwd") else None)

    def session_cancel(request: Request, who: Agent, p: dict[str, Any]) -> dict[str, Any]:
        return sessions.cancel(store.conn, who, request.path_params["id"])

    def session_message(request: Request, who: Agent, p: dict[str, Any]) -> dict[str, Any]:
        return sessions.message(store.conn, who, request.path_params["id"], str(p.get("text") or ""))

    def approval_decide(request: Request, who: Agent, p: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(p.get("allow"), bool):
            raise errors.Invalid("allow must be true or false")
        return sessions.decide(store.conn, who, request.path_params["id"], p["allow"],
                               str(p["reason"]) if p.get("reason") else None)

    async def session_stream(request: Request) -> Response:
        """Server-sent events: the session's new events as they land, until it is finished."""
        if session(request) is None:
            return JSONResponse({"error": "not signed in"}, 401, headers=HEADERS)
        sid = request.path_params["id"]
        try:
            last = int(request.query_params.get("after") or request.headers.get("last-event-id") or 0)
        except ValueError:
            return JSONResponse({"error": "after must be a number"}, 400, headers=HEADERS)
        try:
            await store.run(lambda _c: sessions.get(store.conn, sid, after_seq=last, limit=1))
        except errors.NotFound:
            return JSONResponse({"error": "not found"}, 404, headers=HEADERS)

        async def gen() -> Any:
            nonlocal last
            idle = 0.0
            while not await request.is_disconnected():
                version = notifier.version if notifier is not None else 0
                data = await store.run(lambda _c: sessions.get(store.conn, sid, after_seq=last))
                for e in data["events"]:
                    last = e["seq"]
                    yield f"id: {last}\nevent: event\ndata: {json.dumps(e)}\n\n"
                head = {k: data[k] for k in ("id", "status", "stale", "cancel_requested", "approvals", "updated_at")}
                yield f"event: state\ndata: {json.dumps(head)}\n\n"
                if data["status"] in sessions.FINISHED and not data["events"]:
                    yield "event: end\ndata: {}\n\n"
                    return
                if notifier is not None:
                    await notifier.wait_past(version, 10)
                else:
                    await asyncio.sleep(2)
                idle += 10
                if idle >= 600:
                    return

        return StreamingResponse(gen(), media_type="text/event-stream",
                                 headers={**HEADERS, "Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    c = lambda: store.conn  # noqa: E731  (the Store lock is held while fn runs)
    return [
        Route("/ui", index), Route("/ui/", index),
        Route("/ui/login", login), Route("/ui/callback", callback), Route("/ui/logout", logout),
        Route("/ui/app.js", asset("app.js", "text/javascript")), Route("/ui/style.css", asset("style.css", "text/css")),
        Route("/ui/pufferfish.svg", asset("pufferfish.svg", "image/svg+xml")),
        Route("/ui/favicon.svg", asset("favicon.svg", "image/svg+xml")),
        Route("/ui/audit.jsonl", export),
        Route("/ui/api/me", api(me)),
        Route("/ui/api/overview", api(overview)),
        Route("/ui/api/chats", api(lambda r: queries.chats(c()))),
        Route("/ui/api/chats/{id:int}", api(lambda r: queries.messages(
            c(), r.path_params["id"], before=_int(r, "before"), after=_int(r, "after"), limit=_int(r, "limit") or 100))),
        Route("/ui/api/lists", api(lambda r: queries.lists(c()))),
        Route("/ui/api/lists/{id:int}", api(lambda r: queries.space_items(
            c(), r.path_params["id"], status=r.query_params.get("status") or None))),
        Route("/ui/api/items/{id:int}", api(item)),
        Route("/ui/api/items/{id:int}/revisions", api(lambda r: items.revisions(c(), None, r.path_params["id"]))),
        Route("/ui/api/items", writer(item_create), methods=["POST"]),
        Route("/ui/api/items/{id:int}/update", writer(item_update), methods=["POST"]),
        Route("/ui/api/items/{id:int}/restore", writer(item_restore), methods=["POST"]),
        Route("/ui/api/notes/tree", api(note_tree)),
        Route("/ui/api/notes/save", writer(note_save), methods=["POST"]),
        Route("/ui/api/notes/delete", writer(note_delete), methods=["POST"]),
        Route("/ui/api/spaces/create", writer(space_create), methods=["POST"]),
        Route("/ui/api/spaces/{id:int}/archive", writer(space_archive), methods=["POST"]),
        Route("/ui/api/chats/{id:int}/post", writer(chat_post), methods=["POST"]),
        Route("/ui/api/report", api(report)),
        Route("/ui/api/docs/{id:int}/text", api(doc_text)),
        Route("/ui/api/upload", upload, methods=["POST"]),
        Route("/ui/files/{id:int}", download),
        Route("/ui/api/search", api(find)),
        Route("/ui/api/graph", api(lambda r: search.graph(c(), None, r.query_params.get("space") or None))),
        Route("/ui/api/processes", api(lambda r: queries.processes(c()))),
        Route("/ui/api/approvals", api(lambda r: processes.pending(c()))),
        Route("/ui/api/inbox", api(inbox)),
        Route("/ui/api/review/done", writer(review_done), methods=["POST"]),
        Route("/ui/api/runs/{id:int}/decide", writer(run_decide), methods=["POST"]),
        Route("/ui/api/runs/{id:int}", api(lambda r: queries.run_detail(c(), r.path_params["id"]))),
        Route("/ui/api/jobs", api(lambda r: queries.jobs(c()))),
        Route("/ui/api/devices", api(lambda r: sessions.devices(c()))),
        Route("/ui/api/sessions", api(lambda r: sessions.list_sessions(
            c(), device=r.query_params.get("device") or None, status=r.query_params.get("status") or None))),
        Route("/ui/api/sessions/create", writer(session_create), methods=["POST"]),
        Route("/ui/api/sessions/{id:int}", api(lambda r: sessions.get(c(), r.path_params["id"], after_seq=_int(r, "after") or 0))),
        Route("/ui/api/sessions/{id:int}/stream", session_stream),
        Route("/ui/api/sessions/{id:int}/cancel", writer(session_cancel), methods=["POST"]),
        Route("/ui/api/sessions/{id:int}/message", writer(session_message), methods=["POST"]),
        Route("/ui/api/session-approvals/{id:int}/decide", writer(approval_decide), methods=["POST"]),
        Route("/ui/api/agents", api(lambda r: queries.agents(c()))),
        Route("/ui/api/usage", api(lambda r: queries.usage(c(), _int(r, "days") or 14))),
        Route("/ui/api/audit", api(audit_query)),
        Route("/ui/api/audit/verify", api(verify)),
        Route("/ui/api/types", api(lambda r: queries.types(c()))),
        Route("/ui/api/spaces", api(lambda r: queries.all_spaces(c()))),
    ]


def _token() -> str:
    import secrets

    return secrets.token_urlsafe(24)


def _esc(text: str) -> str:
    import html

    return html.escape(text)


def _version() -> str:
    from .. import __version__

    return __version__
