"""Command line client for documents: `pufferfish doc add FILE... --space '#uni'` and `pufferfish doc get ID`.

Talks to the server's /files endpoints with the agent's key from $PUFFERFISH_KEY (never an argument).
"""

from __future__ import annotations

import json
import ssl
import sys
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import quote, unquote, urlencode


def base_url(url: str) -> str:
    """The server root from an MCP endpoint (http://host:8765/mcp) or a bare root."""
    url = url.rstrip("/")
    return url[:-4] if url.endswith("/mcp") else url


def _open(req: urllib.request.Request, cafile: str | None):
    ctx = ssl.create_default_context(cafile=cafile) if req.full_url.startswith("https") else None
    return urllib.request.urlopen(req, timeout=600, context=ctx)


def _fail(e: urllib.error.HTTPError) -> str:
    try:
        return json.loads(e.read().decode()).get("error", str(e))
    except Exception:  # noqa: BLE001
        return str(e)


def upload(
    url: str, key: str, space: str, file: Path, *, title: str | None = None, notes: str | None = None,
    tags: str | None = None, path: str | None = None, cafile: str | None = None,
) -> dict:
    extra = {k: v for k, v in (("title", title), ("notes", notes), ("tags", tags), ("path", path)) if v}
    query = urlencode({"space": space, "filename": file.name, **extra}, quote_via=quote)
    req = urllib.request.Request(f"{base_url(url)}/files?{query}", data=file.read_bytes(), method="POST",
                                 headers={"Authorization": f"Bearer {key}", "Content-Type": "application/octet-stream"})
    with _open(req, cafile) as r:
        return json.loads(r.read())


def download(url: str, key: str, doc_id: int, out: Path | None, *, cafile: str | None = None) -> Path:
    req = urllib.request.Request(f"{base_url(url)}/files/{doc_id}", headers={"Authorization": f"Bearer {key}"})
    with _open(req, cafile) as r:
        if out is None:
            disp = r.headers.get("Content-Disposition", "")
            name = unquote(disp.split("filename*=UTF-8''", 1)[1]) if "filename*=UTF-8''" in disp else f"document-{doc_id}"
            out = Path(Path(name).name)
        out.write_bytes(r.read())
    return out


def run(args, key: str) -> int:
    try:
        if args.doc_cmd == "add":
            for f in args.files:
                item = upload(args.url, key, args.space, Path(f), title=args.title if len(args.files) == 1 else None,
                              notes=args.notes, tags=args.tags, path=args.path, cafile=args.cafile)
                state = "already there" if item["duplicate"] else "stored"
                print(f"{item['id']}\t{item['body']['title']}\t{state}\ttext: {item['body']['text_status']}")
        else:
            print(download(args.url, key, args.id, args.output, cafile=args.cafile))
    except urllib.error.HTTPError as e:
        print(f"error: {_fail(e)}", file=sys.stderr)
        return 1
    except OSError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 0
