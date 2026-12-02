"""HTTP endpoints for files, next to the MCP endpoint: upload and download with an agent's API key.

    POST /files?space=%23uni&filename=lecture3.pdf[&title=..&notes=..&tags=a,b&path=uni/ml]   body = the raw file
    GET  /files/<id>

MCP tool calls are the wrong place for megabytes of base64, so agents (and `pufferfish doc add`) send files here.
Authentication is the same bearer key as for /mcp; uploads need the write scope, downloads the read scope.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any
from urllib.parse import quote

from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.routing import Route

from . import db, documents, errors, search
from .auth import Agent

log = logging.getLogger("pufferfish.files")

STATUS = {errors.Invalid: 400, errors.NotFound: 404, errors.Forbidden: 403, errors.Conflict: 409}
# Files are untrusted content: never rendered as a page of ours, never sniffed, never cached.
FILE_HEADERS = {"X-Content-Type-Options": "nosniff", "Cache-Control": "no-store",
                "Content-Security-Policy": "sandbox; default-src 'none'; style-src 'unsafe-inline'; img-src data:"}


def error_response(e: errors.PufferError) -> JSONResponse:
    code = next((c for t, c in STATUS.items() if isinstance(e, t)), 400)
    return JSONResponse({"error": str(e)}, code)


async def read_body(request: Request, limit: int) -> bytes:
    """The request body, refused as soon as it passes limit bytes."""
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > limit:
        raise errors.Invalid(f"the file is larger than the {limit // 1024} KiB limit")
    parts: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            raise errors.Invalid(f"the file is larger than the {limit // 1024} KiB limit")
        parts.append(chunk)
    return b"".join(parts)


def file_response(path: Any, filename: str, mime: str) -> Response:
    inline = mime in documents.INLINE_MIME
    return FileResponse(path, media_type=mime if inline else "application/octet-stream",
                        headers={**FILE_HEADERS,
                                 "Content-Disposition": f"{'inline' if inline else 'attachment'}; "
                                                        f"filename*=UTF-8''{quote(filename)}"})


def upload_args(request: Request) -> dict[str, Any]:
    q = request.query_params
    filename = q.get("filename") or request.headers.get("x-filename") or ""
    tags = [t.strip() for t in (q.get("tags") or "").split(",") if t.strip()]
    return {"filename": filename, "title": q.get("title"), "notes": q.get("notes"), "tags": tags or None,
            "path": q.get("path")}


async def save(
    store: db.Store, agent: Agent, space: str, data: bytes, args: dict[str, Any], *, override_acl: bool = False,
) -> dict[str, Any]:
    """Check, read, store and register an upload (shared by the agent endpoint, the tool and the dashboard)."""
    prepared = await asyncio.to_thread(documents.prepare, args["filename"], data,
                                       **{k: v for k, v in args.items() if k != "filename"})
    await asyncio.to_thread(documents.store_file, store.files_dir, prepared)
    item = await store.run(documents.add, agent, space, prepared, files_dir=store.files_dir, override_acl=override_acl)
    try:  # the document is committed; a failing index must not make the upload look failed
        await store.run(search.sync, store.embedder)
    except Exception:  # noqa: BLE001
        log.warning("search index update failed after an upload", exc_info=True)
    return item


def routes(store: db.Store, verifier: Any) -> list[Route]:
    async def authenticate(request: Request, scope: str) -> Agent | Response:
        header = request.headers.get("authorization", "")
        token = header[7:].strip() if header.lower().startswith("bearer ") else ""
        tok = await verifier.verify_token(token) if token else None
        if tok is None:
            return JSONResponse({"error": "missing or invalid API key"}, 401, headers={"WWW-Authenticate": "Bearer"})
        agent = Agent(tok.client_id, list(tok.scopes))
        if scope not in agent.scopes and "admin" not in agent.scopes:
            return JSONResponse({"error": f"this call needs the '{scope}' scope"}, 403)
        return agent

    async def upload(request: Request) -> Response:
        agent = await authenticate(request, "write")
        if isinstance(agent, Response):
            return agent
        space = request.query_params.get("space")
        if not space:
            return JSONResponse({"error": "pass ?space=%23name (a document list) and ?filename="}, 400)
        try:
            data = await read_body(request, documents.MAX_BYTES)
            item = await save(store, agent, space, data, upload_args(request))
        except errors.PufferError as e:
            return error_response(e)
        return JSONResponse(item, 200 if item["duplicate"] else 201)

    async def download(request: Request) -> Response:
        agent = await authenticate(request, "read")
        if isinstance(agent, Response):
            return agent
        try:
            path, filename, mime = await store.run(documents.file_info, agent, request.path_params["id"],
                                                   store.files_dir)
        except errors.PufferError as e:
            return error_response(e)
        return file_response(path, filename, mime)

    return [Route("/files", upload, methods=["POST"]), Route("/files/{id:int}", download, methods=["GET"])]
