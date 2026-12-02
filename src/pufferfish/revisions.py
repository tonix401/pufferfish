"""Item history stored as reverse deltas.

Every write keeps the state it replaces (version n) as a delta that turns the new body (version n+1) back into
the old one. The current body stays whole in `items`; older versions are rebuilt by walking back from it. Every
KEYFRAME-th version, and whenever a delta would not be smaller, the old body is stored whole (zlib), so rebuilding
never applies more than KEYFRAME deltas.

Bodies are canonical JSON, where a note's newlines are the two characters backslash-n. The text is cut into pieces
after each of them (lines, for Markdown) and diffed with difflib. A delta is a list of [start, end] pieces to copy
from the newer text and strings to insert, as zlib-compressed JSON. Cutting and joining are exact, so the result is
byte-identical whatever the content.

Row kinds in item_revisions: "full" (plain text; rows from before deltas), "zfull" (zlib text), "delta".
Jobs are not versioned: their heartbeats would only fill the table.
"""

from __future__ import annotations

import difflib
import json
import re
import sqlite3
import zlib
from typing import Any

from . import errors

KEYFRAME = 32          # a whole copy at least every KEYFRAME versions
MAX_PIECES = 20_000    # above this, diffing gets slow: store a whole copy
_CUT = re.compile(r"(?<=\\n)")  # after every escaped newline in the JSON text


def pieces(text: str) -> list[str]:
    return _CUT.split(text)


def make_delta(newer: str, older: str) -> bytes | None:
    """Delta that rebuilds older from newer, or None when it is not worth it (too big to diff)."""
    a, b = pieces(newer), pieces(older)
    if len(a) > MAX_PIECES or len(b) > MAX_PIECES:
        return None
    ops: list[Any] = []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if tag == "equal":
            ops.append([i1, i2])
        elif tag in ("replace", "insert"):
            ops.append("".join(b[j1:j2]))
    return zlib.compress(json.dumps(ops, ensure_ascii=False, separators=(",", ":")).encode(), 9)


def apply_delta(newer: str, delta: bytes) -> str:
    a = pieces(newer)
    out = []
    for op in json.loads(zlib.decompress(delta)):
        out.append("".join(a[op[0]:op[1]]) if isinstance(op, list) else op)
    return "".join(out)


def record(conn: sqlite3.Connection, row: sqlite3.Row, new_body: str, writer: str) -> None:
    """Keep row's current state (about to be replaced by new_body) in the history."""
    old = row["body"]
    whole = zlib.compress(old.encode(), 9)
    delta = None if row["version"] % KEYFRAME == 0 else make_delta(new_body, old)
    kind, data = ("delta", delta) if delta is not None and len(delta) < len(whole) else ("zfull", whole)
    conn.execute(
        "INSERT OR IGNORE INTO item_revisions (item_id, version, kind, data, status, assignee, agent, ts)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (row["id"], row["version"], kind, data, row["status"], row["assignee"], writer, row["updated_at"]))


def _whole(r: sqlite3.Row) -> str:
    return r["data"] if r["kind"] == "full" else zlib.decompress(r["data"]).decode()


def all_bodies(conn: sqlite3.Connection, item_id: int, current_body: str, current_version: int,
               down_to: int = 1) -> list[tuple[sqlite3.Row, str]]:
    """(row, body text) of the stored versions from down_to up to below current_version, newest first, rebuilt
    from current_body (the body of current_version)."""
    out = []
    newer_text, newer_version = current_body, current_version
    for r in conn.execute("SELECT * FROM item_revisions WHERE item_id = ? AND version >= ? AND version < ?"
                          " ORDER BY version DESC", (item_id, down_to, current_version)):
        if r["kind"] == "delta":
            if r["version"] != newer_version - 1:
                raise errors.Invalid(f"history of item {item_id} has a gap at version {r['version'] + 1}")
            text = apply_delta(newer_text, r["data"])
        else:
            text = _whole(r)
        out.append((r, text))
        newer_text, newer_version = text, r["version"]
    return out


def body_at(conn: sqlite3.Connection, item_id: int, version: int, current_body: str,
            current_version: int) -> tuple[sqlite3.Row, str] | None:
    """One stored version, rebuilt from the nearest whole copy above it (at most KEYFRAME steps)."""
    target = conn.execute("SELECT * FROM item_revisions WHERE item_id = ? AND version = ?", (item_id, version)).fetchone()
    if target is None:
        return None
    if target["kind"] != "delta":
        return target, _whole(target)
    base = conn.execute("SELECT version FROM item_revisions WHERE item_id = ? AND version > ? AND kind != 'delta'"
                        " ORDER BY version LIMIT 1", (item_id, version)).fetchone()
    if base is None:
        return all_bodies(conn, item_id, current_body, current_version, down_to=version)[-1]
    row = conn.execute("SELECT * FROM item_revisions WHERE item_id = ? AND version = ?", (item_id, base[0])).fetchone()
    chain = all_bodies(conn, item_id, _whole(row), base[0], down_to=version)
    return chain[-1]


def stats(conn: sqlite3.Connection) -> dict[str, Any]:
    """Rows and bytes per kind (for reports)."""
    return {r["kind"]: {"rows": r["n"], "bytes": r["b"]} for r in conn.execute(
        "SELECT kind, count(*) AS n, sum(length(data)) AS b FROM item_revisions GROUP BY kind")}
