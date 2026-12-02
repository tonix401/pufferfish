"""Item types: built-in ones defined in code, agent-defined ones stored in the DB.

A type is a JSON Schema (Draft 2020-12) for item bodies. Types are versioned;
a new version applies to writes from then on, existing items are not rewritten.
"""

from __future__ import annotations

import json
import sqlite3
from functools import lru_cache
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker
from jsonschema.exceptions import SchemaError

from . import audit, db, errors
from .auth import NAME_RE, Agent

MAX_SCHEMA_BYTES = 64_000

BUILTIN: dict[str, dict[str, Any]] = {
    "todo": {
        "description": "A task: title plus optional notes, due date, priority and tags.",
        "schema": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "minLength": 1, "maxLength": 500},
                "notes": {"type": "string", "maxLength": 16000},
                "due": {"type": "string", "format": "date"},
                "priority": {"type": "integer", "minimum": 1, "maximum": 5},
                "tags": {"type": "array", "items": {"type": "string", "maxLength": 64}, "maxItems": 20},
            },
            "required": ["title"],
            "additionalProperties": False,
        },
    },
}


BUILTIN.update({
    "note": {
        "description": "A Markdown note addressed by its path (\"projects/pufferfish.md\"), like a file in an Obsidian "
                       "vault. Frontmatter stays in content. Read and write with note_view / note_write / note_edit.",
        "schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "minLength": 1, "maxLength": 500},
                "title": {"type": "string", "minLength": 1, "maxLength": 500},
                "content": {"type": "string", "maxLength": 500000},
                "folder": {"type": "string", "maxLength": 500},
            },
            "required": ["path", "title", "content"],
            "additionalProperties": False,
        },
    },
    "document": {
        "description": "A stored file (PDF, DOCX, PPTX, Markdown, text, ...) with searchable text; made by doc_add, "
                       "the upload endpoint or the dashboard, never by item_create.",
        "schema": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "minLength": 1, "maxLength": 500},
                "filename": {"type": "string", "minLength": 1, "maxLength": 200},
                "mime": {"type": "string", "maxLength": 200},
                "size": {"type": "integer", "minimum": 0},
                "sha256": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
                "pages": {"type": "integer", "minimum": 0},
                "text_status": {"type": "string", "maxLength": 200},
                "path": {"type": "string", "maxLength": 500},
                "notes": {"type": "string", "maxLength": 16000},
                "tags": {"type": "array", "items": {"type": "string", "maxLength": 64}, "maxItems": 20},
            },
            "required": ["title", "filename", "mime", "size", "sha256"],
            "additionalProperties": False,
        },
    },
    "job": {
        "description": "A running or finished job (see job_start / job_heartbeat / job_finish).",
        "schema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "minLength": 1, "maxLength": 200},
                "command": {"type": "string", "maxLength": 4000},
                "host": {"type": "string", "maxLength": 200},
                "progress": {"type": "number", "minimum": 0, "maximum": 1},
                "message": {"type": "string", "maxLength": 4000},
                "result": {"type": "object"},
            },
            "required": ["name"],
            "additionalProperties": False,
        },
    },
    "process_run": {
        "description": "One run of a process (internal; created by process_start).",
        "schema": {
            "type": "object",
            "properties": {"title": {"type": "string", "minLength": 1, "maxLength": 500},
                           "inputs": {"type": "object"}},
            "required": ["title"],
            "additionalProperties": False,
        },
    },
    "process_step": {
        "description": "One step of a process run (internal; created by process_start).",
        "schema": {
            "type": "object",
            "properties": {
                "step": {"type": "string"},
                "title": {"type": "string"},
                "needs": {"type": "array", "items": {"type": "string"}},
                "ttl_seconds": {"type": "integer"},
                "note": {"type": "string", "maxLength": 16000},
                "when": {"type": "object"},
                "retries": {"type": "integer", "minimum": 0, "maximum": 5},
                "retried": {"type": "integer", "minimum": 0},
                "last_error": {"type": "string", "maxLength": 16000},
                "approval": {"type": "boolean"},
                "on_reject": {"type": "string", "enum": ["fail", "continue"]},
                "description": {"type": "string", "maxLength": 4000},
                "result": {"type": "string", "maxLength": 200},
                "skipped": {"type": "boolean"},
                "decided_by": {"type": "string", "maxLength": 100},
            },
            "required": ["step", "title", "needs"],
            "additionalProperties": False,
        },
    },
})
# Types that only pufferfish itself creates; lists cannot use them.
INTERNAL = {"process_run", "process_step"}


def _external_refs(node: Any) -> list[str]:
    """$ref / $dynamicRef values that point outside the schema document."""
    found: list[str] = []
    if isinstance(node, dict):
        for k, v in node.items():
            if k in ("$ref", "$dynamicRef") and isinstance(v, str) and not v.startswith("#"):
                found.append(v)
            else:
                found += _external_refs(v)
    elif isinstance(node, list):
        for v in node:
            found += _external_refs(v)
    return found


def _check_schema(schema: Any) -> str:
    if not isinstance(schema, dict):
        raise errors.Invalid("schema must be a JSON object")
    if refs := _external_refs(schema):
        raise errors.Invalid(f"only local $ref (\"#/...\") is allowed; found {refs[:3]}")
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError as e:
        raise errors.Invalid(f"not a valid JSON Schema: {e.message}") from e
    if schema.get("type") != "object":
        raise errors.Invalid('item bodies are JSON objects: the schema needs "type": "object"')
    text = audit.canonical(schema)
    if len(text.encode()) > MAX_SCHEMA_BYTES:
        raise errors.Invalid(f"schema larger than {MAX_SCHEMA_BYTES} bytes")
    return text


def _row(conn: sqlite3.Connection, name: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM types WHERE name = ?", (name,)).fetchone()


def _as_type(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "name": row["name"], "description": row["description"], "schema": json.loads(row["schema"]),
        "version": row["version"], "builtin": False, "created_by": row["created_by"],
    }


def _builtin(name: str) -> dict[str, Any]:
    b = BUILTIN[name]
    return {"name": name, "description": b["description"], "schema": b["schema"],
            "version": 1, "builtin": True, "created_by": None}


def exists(conn: sqlite3.Connection, name: str) -> bool:
    return name in BUILTIN or _row(conn, name) is not None


def get(conn: sqlite3.Connection, name: str) -> dict[str, Any]:
    if name in BUILTIN:
        return _builtin(name)
    row = _row(conn, name)
    if row is None:
        raise errors.NotFound(f"no item type {name!r}")
    return _as_type(row)


def list_types(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    custom = [_as_type(r) for r in conn.execute("SELECT * FROM types ORDER BY name") if r["name"] not in BUILTIN]
    return [_builtin(n) for n in sorted(BUILTIN)] + custom


def define(
    conn: sqlite3.Connection, agent: Agent, name: str, schema: Any, *, description: str = ""
) -> dict[str, Any]:
    if not NAME_RE.match(name):
        raise errors.Invalid(f"invalid type name {name!r}: use 1-64 of a-z 0-9 _ -")
    text = _check_schema(schema)
    with db.tx(conn):
        if name in BUILTIN:
            raise errors.Conflict(f"{name!r} is a built-in type")
        if _row(conn, name) is not None:
            raise errors.Conflict(f"type {name!r} exists; use type_update")
        ts = audit.now()
        conn.execute(
            "INSERT INTO types (name, schema, description, version, created_by, created_at, updated_at)"
            " VALUES (?, ?, ?, 1, ?, ?, ?)",
            (name, text, description, agent.name, ts, ts),
        )
        audit.record(conn, agent=agent.name, action="type.define", target=f"type:{name}",
                     payload={"version": 1, "schema": schema})
        return _as_type(_row(conn, name))  # type: ignore[arg-type]


def update(
    conn: sqlite3.Connection, agent: Agent, name: str, schema: Any, *,
    expected_version: int, description: str | None = None,
) -> dict[str, Any]:
    if name in BUILTIN:
        raise errors.Forbidden(f"{name!r} is a built-in type and cannot be changed")
    text = _check_schema(schema)
    with db.tx(conn):
        row = _row(conn, name)
        if row is None:
            raise errors.NotFound(f"no item type {name!r}")
        if row["created_by"] != agent.name and "admin" not in agent.scopes:
            raise errors.Forbidden(f"only {row['created_by']} or an admin may change type {name!r}")
        if row["version"] != expected_version:
            raise errors.Conflict(f"type {name!r} is at version {row['version']}, you sent {expected_version}")
        version = row["version"] + 1
        conn.execute(
            "UPDATE types SET schema = ?, description = ?, version = ?, updated_at = ? WHERE name = ?",
            (text, row["description"] if description is None else description, version, audit.now(), name),
        )
        audit.record(conn, agent=agent.name, action="type.update", target=f"type:{name}",
                     payload={"version": version, "schema": schema})
        return _as_type(_row(conn, name))  # type: ignore[arg-type]


@lru_cache(maxsize=256)
def _validator(name: str, version: int, schema_text: str) -> Draft202012Validator:
    return Draft202012Validator(json.loads(schema_text), format_checker=FormatChecker())


def validate(conn: sqlite3.Connection, name: str, body: Any) -> None:
    t = get(conn, name)
    v = _validator(name, t["version"], audit.canonical(t["schema"]))
    try:
        errs = sorted(v.iter_errors(body), key=lambda e: list(e.path))
    except Exception as e:  # e.g. a local $ref that does not resolve
        raise errors.Invalid(f"type {name!r} cannot be applied: {type(e).__name__}: {e}") from e
    if errs:
        detail = "; ".join(f"{'/'.join(map(str, e.path)) or 'body'}: {e.message}" for e in errs[:5])
        raise errors.Invalid(f"invalid {name}: {detail}")
