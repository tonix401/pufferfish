"""POST /hooks/<id>: start a run from outside (a webhook trigger). The trigger's secret token is the credential."""

from __future__ import annotations

import json
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from . import db, errors, triggers


def routes(store: db.Store, notify: Any = None) -> list[Route]:
    async def hook(request: Request) -> Response:
        token = request.headers.get("x-pufferfish-token") or ""
        auth_header = request.headers.get("authorization", "")
        if not token and auth_header.lower().startswith("bearer "):
            token = auth_header[7:].strip()
        try:
            declared = request.headers.get("content-length")
            if declared and declared.isdigit() and int(declared) > triggers.MAX_BODY:
                raise errors.Invalid("body too large")
            raw = b""
            async for chunk in request.stream():
                raw += chunk
                if len(raw) > triggers.MAX_BODY:
                    raise errors.Invalid("body too large")
            try:
                payload = json.loads(raw) if raw.strip() else None
            except ValueError as e:
                raise errors.Invalid("the body must be JSON") from e
            idem = request.headers.get("idempotency-key")
            if idem and not 0 < len(idem) <= 100:
                raise errors.Invalid("Idempotency-Key is 1-100 characters")
            tid = request.path_params["id"]

            def go(conn: Any) -> int:
                row = triggers.check_webhook(conn, tid, token)
                return triggers.webhook_fire(conn, row, payload, idem)

            run = await store.run(go)
        except errors.Forbidden:
            return JSONResponse({"error": "unknown webhook or wrong token"}, 403)
        except errors.Conflict as e:
            return JSONResponse({"error": str(e)}, 429, headers={"Retry-After": "5"})
        except errors.PufferError as e:
            return JSONResponse({"error": str(e)}, 400)
        if notify is not None:
            await notify()
        return JSONResponse({"run": run}, 202)

    return [Route("/hooks/{id:int}", hook, methods=["POST"])]
