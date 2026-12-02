"""`pufferfish notes import DIR` / `pufferfish notes export DIR`: a folder of Markdown files <-> a note list, over MCP.

Import is an upsert by path: new files are created, changed files replace the note (with its version, so a note
edited meanwhile is reported, not overwritten), unchanged files are skipped. --delete also deletes (archives) notes
whose file is gone. Export writes every note to DIR/<path>, which makes a git backup or an Obsidian vault of it.
The API key comes from $PUFFERFISH_KEY only.
"""

from __future__ import annotations

import fnmatch
import ssl
import sys
from pathlib import Path
from typing import Any

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

SKIP_DIRS = (".git", ".obsidian", ".trash", "node_modules")


class Fail(Exception):
    pass


async def _call(c: Client, tool: str, args: dict[str, Any]) -> Any:
    r = await c.call_tool(tool, args)
    if r.is_error:
        raise Fail(" ".join(getattr(x, "text", "") for x in r.content))
    if r.structured_content is None:
        return None
    sc = r.structured_content
    return sc["result"] if isinstance(sc, dict) and set(sc) == {"result"} else sc


def local_files(root: Path, exclude: list[str]) -> dict[str, Path]:
    out = {}
    for f in sorted(root.rglob("*.md")):
        rel = f.relative_to(root).as_posix()
        if any(part in SKIP_DIRS or part.startswith(".") for part in f.relative_to(root).parts):
            continue
        if any(fnmatch.fnmatch(rel, pat) or rel.startswith(pat.rstrip("/") + "/") for pat in exclude):
            continue
        out[rel] = f
    return out


async def all_notes(c: Client, space: str, folder: str = "") -> list[dict[str, Any]]:
    view = await _call(c, "note_view", {"path": folder + "/" if folder else "", "space": space})
    found = list(view["notes"])
    for sub in view["folders"]:
        found += await all_notes(c, space, sub["path"])
    return found


async def do_import(c: Client, space: str, root: Path, exclude: list[str], delete: bool, dry: bool) -> int:
    files = local_files(root, exclude)
    created = changed = same = failed = 0
    for rel, f in files.items():
        text = f.read_text(encoding="utf-8", errors="replace")
        try:
            try:
                cur = await _call(c, "note_view", {"path": rel, "space": space})
            except Fail as e:
                if "NOT_FOUND" not in str(e):
                    raise
                cur = None
            if cur is None:
                created += 1
                if not dry:
                    await _call(c, "note_write", {"path": rel, "content": text, "space": space})
            elif cur["content"] != text:
                changed += 1
                if not dry:
                    await _call(c, "note_write", {"path": rel, "content": text, "space": space,
                                                  "expected_version": cur["version"]})
            else:
                same += 1
        except Fail as e:
            failed += 1
            print(f"{rel}: {e}", file=sys.stderr)
    deleted = 0
    if delete:
        for n in await all_notes(c, space):
            if n["path"] not in files and not any(fnmatch.fnmatch(n["path"], p) for p in exclude):
                deleted += 1
                if not dry:
                    await _call(c, "note_delete", {"path": n["path"], "space": space})
    verb = "would be " if dry else ""
    print(f"{len(files)} files: {created} {verb}created, {changed} {verb}updated, {same} unchanged, "
          f"{deleted} {verb}deleted, {failed} failed")
    return 1 if failed else 0


async def do_export(c: Client, space: str, root: Path) -> int:
    n = 0
    for meta in await all_notes(c, space):
        note = await _call(c, "note_view", {"path": meta["path"], "space": space})
        target = (root / note["path"]).resolve()
        if root.resolve() not in target.parents:  # paths are checked by the server; stay safe anyway
            print(f"skipped {note['path']}: outside {root}", file=sys.stderr)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(note["content"], encoding="utf-8")
        n += 1
    print(f"exported {n} notes to {root}")
    return 0


async def run(args: Any, key: str) -> int:
    verify: Any = ssl.create_default_context(cafile=args.cafile) if args.cafile else True
    root = Path(args.dir)
    space = args.space if args.space.startswith("#") else "#" + args.space
    async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {key}"}, verify=verify, timeout=120) as http:
        async with Client(streamable_http_client(args.url, http_client=http)) as c:
            try:
                if args.notes_cmd == "import":
                    return await do_import(c, space, root, args.exclude or [], args.delete, args.dry_run)
                return await do_export(c, space, root)
            except Fail as e:
                print(f"error: {e}", file=sys.stderr)
                return 1
