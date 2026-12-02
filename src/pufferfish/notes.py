"""Notes: Markdown files in a note list, addressed by path, read and edited like files.

The shape follows what agents already know from file tools and Anthropic's memory tool (view a folder or a
file, create, replace a unique string, rename, delete): no ids to remember, no JSON bodies to rebuild, small
edits instead of whole rewrites. A note is an item of the built-in type "note" ({path, title, content, folder});
frontmatter stays inside content, so a note round-trips to a .md file unchanged.

Paths are relative POSIX paths ending in ".md" ("reference/Homelab Backups.md"). Deleting archives the item
(status "archived"); every earlier version stays in item_revisions (as deltas, see revisions.py) and can be read or restored.
"""

from __future__ import annotations

import difflib
import json
import re
import sqlite3
from pathlib import PurePosixPath
from typing import Any

from . import audit, db, errors, items, revisions, search, spaces
from .auth import Agent

MAX_LIST = 500


def norm_path(path: str) -> str:
    """'/a/b' -> 'a/b.md'. Refuses '..', empty parts and control characters."""
    p = (path or "").strip().replace("\\", "/").strip("/")
    if not p:
        raise errors.Invalid("a note path is needed, e.g. \"projects/ideas.md\"")
    parts = p.split("/")
    if any(x in ("", ".", "..") for x in parts) or re.search(r"[\x00-\x1f\x7f]", p):
        raise errors.Invalid(f"invalid note path {path!r}")
    if not p.lower().endswith(".md"):
        p += ".md"
    if len(p) > 500:
        raise errors.Invalid("note paths are at most 500 characters")
    return p


def norm_folder(folder: str | None) -> str:
    f = (folder or "").strip().replace("\\", "/").strip("/")
    if f and any(x in ("", ".", "..") for x in f.split("/")):
        raise errors.Invalid(f"invalid folder {folder!r}")
    return f


def _stem(path: str) -> str:
    return PurePosixPath(path).stem


def _folder(path: str) -> str:
    parent = str(PurePosixPath(path).parent)
    return "" if parent == "." else parent


def _list(conn: sqlite3.Connection, agent: Agent, space: str, *, write: bool = False) -> sqlite3.Row:
    srow = spaces.find_shared(conn, agent, space)
    if srow["type"] != "list" or srow["item_type"] != "note":
        raise errors.Invalid(f"{space} is not a note list: create one with space_create(type=\"note_list\")")
    if write:
        spaces.require_write(conn, agent, srow["id"], space)
    return srow


def _find(conn: sqlite3.Connection, srow: sqlite3.Row, path: str) -> sqlite3.Row | None:
    return conn.execute(
        f"{items._SELECT} WHERE i.space_id = ? AND json_extract(i.body, '$.path') = ? AND i.status IS NOT 'archived'"
        " ORDER BY i.id DESC LIMIT 1", (srow["id"], path)).fetchone()


def _paths(conn: sqlite3.Connection, srow: sqlite3.Row) -> list[str]:
    return [r[0] for r in conn.execute(
        "SELECT json_extract(body, '$.path') FROM items WHERE space_id = ? AND status IS NOT 'archived'", (srow["id"],))]


def _missing(conn: sqlite3.Connection, srow: sqlite3.Row, path: str) -> errors.NotFound:
    """A not-found error that suggests the likely meant notes (agents guess paths)."""
    paths = _paths(conn, srow)
    stem = _stem(path).lower()
    close = [p for p in paths if _stem(p).lower() == stem]
    close += [p for p in difflib.get_close_matches(path, paths, n=3, cutoff=0.6) if p not in close]
    hint = f"; did you mean {', '.join(close[:3])}?" if close else "; note_view(\"\") lists the folders"
    return errors.NotFound(f"no note {path} in #{srow['name']}{hint}")


def _note(row: sqlite3.Row, content: bool = True) -> dict[str, Any]:
    body = json.loads(row["body"])
    out = {"id": row["id"], "space": "#" + row["s_name"], "path": body["path"], "title": body.get("title"),
           "version": row["version"], "updated_at": row["updated_at"], "chars": len(body.get("content", ""))}
    if content:
        out["content"] = body.get("content", "")
    return out


# ---------------------------------------------------------------- reading


def view(
    conn: sqlite3.Connection, agent: Agent, space: str, path: str = "", *, version: int | None = None,
    start_line: int | None = None, end_line: int | None = None,
) -> dict[str, Any]:
    """A note (optionally an earlier version or a range of lines, 1-based, inclusive), or a folder listing:
    its subfolders with note counts and its notes. "" is the top folder."""
    srow = _list(conn, agent, space)
    raw = (path or "").strip().strip("/")
    if raw:
        p = norm_path(raw)
        row = _find(conn, srow, p)
        if row is not None:
            out = _note(row)
            if version is not None and version != row["version"]:
                found = revisions.body_at(conn, row["id"], version, row["body"], row["version"])
                if found is None:
                    raise errors.NotFound(f"{p} has no version {version}; note_history lists them")
                out.update(version=version, content=json.loads(found[1]).get("content", ""), current_version=row["version"])
            lines = out["content"].split("\n")
            out["lines"] = len(lines)
            if start_line is not None or end_line is not None:
                a = max(1, start_line or 1)
                b = min(len(lines), end_line or len(lines))
                out.update(content="\n".join(lines[a - 1:b]), start_line=a, end_line=b)
            return out
        if raw.lower().endswith(".md"):
            raise _missing(conn, srow, p)
    folder = norm_folder(raw)
    prefix = folder + "/" if folder else ""
    sub: dict[str, int] = {}
    here = []
    for r in conn.execute(
        f"{items._SELECT} WHERE i.space_id = ? AND i.status IS NOT 'archived'"
        " AND substr(json_extract(i.body, '$.path'), 1, ?) = ? ORDER BY json_extract(i.body, '$.path')",
        (srow["id"], len(prefix), prefix)):
        rest = json.loads(r["body"])["path"][len(prefix):]
        if "/" in rest:
            name = rest.split("/", 1)[0]
            sub[name] = sub.get(name, 0) + 1
        else:
            here.append(_note(r, content=False))
    if not sub and not here and folder:
        raise _missing(conn, srow, norm_path(folder))
    return {"space": "#" + srow["name"], "folder": folder,
            "folders": [{"path": prefix + k, "notes": n} for k, n in sorted(sub.items())],
            "notes": here[:MAX_LIST], "truncated": len(here) > MAX_LIST}


def history(conn: sqlite3.Connection, agent: Agent, space: str, path: str) -> list[dict[str, Any]]:
    srow = _list(conn, agent, space)
    p = norm_path(path)
    row = _find(conn, srow, p)
    if row is None:
        raise _missing(conn, srow, p)
    return [{"version": r["version"], "agent": r["agent"], "ts": r["ts"], "status": r["status"],
             "path": r["body"].get("path"), "chars": len(r["body"].get("content", "")), "current": r["current"]}
            for r in items.revisions(conn, agent, row["id"])]


# ---------------------------------------------------------------- writing


def _create(conn: sqlite3.Connection, agent: Agent, srow: sqlite3.Row, path: str, content: str,
            title: str | None) -> dict[str, Any]:
    body = {"path": path, "title": (title or "").strip() or _stem(path), "content": content}
    if _folder(path):
        body["folder"] = _folder(path)
    iid = items.insert(conn, agent, srow, "note", body, action="note.create")
    return {**_note(conn.execute(f"{items._SELECT} WHERE i.id = ?", (iid,)).fetchone(), content=False), "created": True}


def _set(conn: sqlite3.Connection, agent: Agent, row: sqlite3.Row, body: dict[str, Any], action: str) -> dict[str, Any]:
    items._guard(row, agent, None, conn)
    from . import schemas

    schemas.validate(conn, "note", body)
    out = items._commit(conn, agent, row, action, {"body": audit.canonical(body)})
    return {"id": out["id"], "path": body["path"], "title": body["title"], "version": out["version"],
            "chars": len(body["content"]), "created": False}


def write(
    conn: sqlite3.Connection, agent: Agent, space: str, path: str, content: str, *,
    expected_version: int | None = None, title: str | None = None,
) -> dict[str, Any]:
    """Create a note, or replace the whole content of an existing one (then expected_version is required)."""
    p = norm_path(path)
    with db.tx(conn):
        srow = _list(conn, agent, space, write=True)
        row = _find(conn, srow, p)
        if row is None:
            if expected_version is not None:
                raise _missing(conn, srow, p)
            return _create(conn, agent, srow, p, content, title)
        if expected_version is None:
            raise errors.Conflict(f"{p} exists (version {row['version']}): pass expected_version={row['version']} to "
                                  "replace it, or change part of it with note_edit")
        if row["version"] != expected_version:
            raise errors.Conflict(f"{p} is at version {row['version']}, you sent {expected_version}: read it again")
        body = json.loads(row["body"])
        body["content"] = content
        if title:
            body["title"] = title.strip()
        return _set(conn, agent, row, body, "note.write")


def edit(
    conn: sqlite3.Connection, agent: Agent, space: str, path: str, old_str: str, new_str: str, *,
    expected_version: int | None = None,
) -> dict[str, Any]:
    """Replace the one occurrence of old_str with new_str. old_str "" appends new_str (on a new line)."""
    p = norm_path(path)
    with db.tx(conn):
        srow = _list(conn, agent, space, write=True)
        row = _find(conn, srow, p)
        if row is None:
            raise _missing(conn, srow, p)
        if expected_version is not None and row["version"] != expected_version:
            raise errors.Conflict(f"{p} is at version {row['version']}, you sent {expected_version}: read it again")
        body = json.loads(row["body"])
        text = body.get("content", "")
        if old_str == "":
            body["content"] = text + ("" if not text or text.endswith("\n") else "\n") + new_str
        else:
            n = text.count(old_str)
            if n == 0:
                stripped = text.count(old_str.strip()) if old_str.strip() else 0
                hint = " (it does occur without the leading/trailing whitespace)" if stripped else ""
                raise errors.Invalid(f"old_str does not occur in {p}{hint}; note_view it and copy the text exactly")
            if n > 1:
                raise errors.Invalid(f"old_str occurs {n} times in {p}; include more surrounding text so it is unique")
            body["content"] = text.replace(old_str, new_str, 1)
        return _set(conn, agent, row, body, "note.edit")


def _retarget(text: str, old_keys: set[str], new_target: str) -> tuple[str, int]:
    """Point [[old]] / [[old|alias]] / [[old#heading]] at new_target. Code spans are left alone."""
    count = 0
    pieces = re.split(f"({search._CODE.pattern})", text, flags=re.S)

    def fix(m: re.Match) -> str:
        nonlocal count
        if search.norm(m.group(1)) not in old_keys:
            return m.group(0)
        count += 1
        return "[[" + new_target + m.group(0)[2 + len(m.group(1)):]

    for i in range(0, len(pieces), 2):  # even pieces are outside code (split keeps the code as odd pieces)
        pieces[i] = search.WIKILINK.sub(fix, pieces[i])
    return "".join(pieces), count


def move(
    conn: sqlite3.Connection, agent: Agent, space: str, path: str, new_path: str, *, update_links: bool = True,
) -> dict[str, Any]:
    """Rename or move a note. Links to it ([[Old name]], [[folder/Old name]]) in other notes are updated."""
    p, q = norm_path(path), norm_path(new_path)
    with db.tx(conn):
        srow = _list(conn, agent, space, write=True)
        row = _find(conn, srow, p)
        if row is None:
            raise _missing(conn, srow, p)
        if p == q:
            return {**_note(row, content=False), "links_updated": 0}
        if _find(conn, srow, q) is not None:
            raise errors.Conflict(f"{q} exists")
        body = json.loads(row["body"])
        old_title = body.get("title")
        body["path"] = q
        if old_title in (None, _stem(p)):
            body["title"] = _stem(q)
        if _folder(q):
            body["folder"] = _folder(q)
        else:
            body.pop("folder", None)
        out = _set(conn, agent, row, body, "note.move")
        changed = 0
        if update_links:
            old_keys = {search.norm(x) for x in (_stem(p), p[:-3], p) if search.norm(x)}
            if old_title:
                old_keys.add(search.norm(old_title))
            unique_stem = sum(1 for x in _paths(conn, srow) if _stem(x).lower() == _stem(q).lower()) == 1
            target = _stem(q) if unique_stem else q[:-3]
            for r in conn.execute(f"{items._SELECT} WHERE i.space_id = ? AND i.status IS NOT 'archived' AND i.id != ?"
                                  " AND json_extract(i.body, '$.content') LIKE '%[[%'", (srow["id"], row["id"])).fetchall():
                b = json.loads(r["body"])
                text, n = _retarget(b.get("content", ""), old_keys, target)
                if n:
                    b["content"] = text
                    _set(conn, agent, r, b, "note.relink")
                    changed += 1
        return {**out, "links_updated": changed}


def delete(conn: sqlite3.Connection, agent: Agent, space: str, path: str) -> dict[str, Any]:
    """Archive a note. Its versions stay; the dashboard can restore it."""
    p = norm_path(path)
    with db.tx(conn):
        srow = _list(conn, agent, space, write=True)
        row = _find(conn, srow, p)
        if row is None:
            raise _missing(conn, srow, p)
        items._guard(row, agent, None, conn)
        out = items._commit(conn, agent, row, "note.delete", {"status": "archived"})
        return {"id": out["id"], "path": p, "deleted": True, "version": out["version"]}
