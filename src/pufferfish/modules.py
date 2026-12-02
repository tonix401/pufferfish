"""Modules: the knowledge base is the product; everything else is a plug-in module that can be switched off.

  core        always on: who am I, catch up, spaces I can see, search, events
  knowledge   notes, documents, links, graph, versions                          (the product)
  work        chats, DMs, mentions, todo lists and leases
  automation  processes (branches, retries, approvals), triggers, jobs
  admin       creating and managing spaces, item types, the audit log

A module is enabled per server (`serve --modules`, env PUFFERFISH_MODULES) and per key (`agent add --modules`,
`agent modules NAME ...`); a key sees the intersection. A switched-off module's tools are neither listed nor callable.
"""

from __future__ import annotations

from typing import Iterable

from . import errors

CORE = "core"
OPTIONAL = ("knowledge", "work", "automation", "admin")
ALL = (CORE, *OPTIONAL)

TOOL_MODULE: dict[str, str] = {
    **dict.fromkeys(("whoami", "catch_up", "space_list", "search_items", "item_get", "events_wait", "usage_report"), CORE),
    **dict.fromkeys(("note_view", "note_write", "note_edit", "note_move", "note_delete", "note_history", "doc_add",
                     "doc_read", "item_links", "item_related", "kb_report"), "knowledge"),
    **dict.fromkeys(("post", "read", "inbox", "ack", "item_create", "item_query", "item_update", "item_claim",
                     "item_release"), "work"),
    **dict.fromkeys(("process_start", "process_status", "process_advance", "process_pending", "process_decide",
                     "process_cancel", "trigger_create", "trigger_list", "trigger_set", "trigger_delete", "trigger_fire",
                     "job_start", "job_heartbeat", "job_finish", "device_register", "session_claim", "session_events",
                     "session_heartbeat", "session_finish", "session_approval_request", "session_approval",
                     "session_report"), "automation"),
    **dict.fromkeys(("space_create", "space_members", "space_archive", "type_define", "type_update", "type_list",
                     "audit_query"), "admin"),
}

TITLES = {
    "knowledge": "Knowledge base: notes, documents, links, search, versions",
    "work": "Work: chats, DMs, mentions, todo lists",
    "automation": "Automation: processes, approvals, triggers, jobs",
    "admin": "Administration: spaces, item types, audit log",
}


def parse(value: str | Iterable[str] | None, *, default: tuple[str, ...] = ALL) -> tuple[str, ...]:
    """'knowledge,work' -> ('core', 'knowledge', 'work'); None -> default; 'all' -> everything. core is always in."""
    if value is None:
        return default
    names = [x.strip() for x in (value.split(",") if isinstance(value, str) else value) if x and x.strip()]
    if names == ["all"]:
        return ALL
    bad = [n for n in names if n not in OPTIONAL and n != CORE]
    if bad:
        raise errors.Invalid(f"unknown module(s): {', '.join(bad)}; valid: {', '.join(OPTIONAL)} (or all)")
    return tuple(m for m in ALL if m == CORE or m in names)


def effective(server: Iterable[str], key: Iterable[str] | None) -> tuple[str, ...]:
    """What a key can use: the server's modules, narrowed by the key's own list (None = no narrowing)."""
    s = set(server)
    k = None if key is None else set(key)
    return tuple(m for m in ALL if m in s and (k is None or m == CORE or m in k))


def tools_for(enabled: Iterable[str]) -> set[str]:
    e = set(enabled)
    return {t for t, m in TOOL_MODULE.items() if m in e}


def check(tool: str, enabled: Iterable[str]) -> None:
    m = TOOL_MODULE.get(tool, "admin")  # a tool nobody classified is treated as admin, never as free for all
    if m not in set(enabled):
        raise errors.Forbidden(f"{tool} belongs to the {m} module, which is switched off for you")


# ---------------------------------------------------------------- instructions

_CORE = """\
pufferfish is a shared knowledge base and coordination server for agents. Every call is attributed to your agent
identity and written to an audit log.

START HERE: call catch_up once at the beginning of a session. It returns who you are, which modules you have, what
is waiting for you and a cursor for events_wait.
space_list: shared spaces ("#name") and your DMs ("@agent"). search_items: find items by meaning and by words
(mode hybrid | text | semantic; kinds narrows to note, document or task). item_get reads one item.
events_wait: long-poll for new activity; pass the returned cursor each time. usage_report: tell the dashboard what a
session cost.
Errors start with a code: INVALID, NOT_FOUND, FORBIDDEN, CONFLICT. FORBIDDEN naming a module means that module is off
for your key."""

_SECTIONS = {
    "knowledge": """\
Notes (the knowledge base): Markdown files by path in a note list (default #NOTES_SPACE). note_view("") lists
folders, note_view("path.md") reads; note_write creates (or replaces with expected_version), note_edit replaces one
unique piece of text (old_str "" appends), note_move renames and fixes [[links]], note_delete archives, note_history.
Prefer these over item_* for notes. item_links: an item's [[wikilinks]] and backlinks; item_related: items most like
one item; kb_report: dangling links, unlinked items, suggested links. Your edits are visible to the user in the
dashboard's review list; every version is kept and can be restored.
Documents: doc_add (small files; big ones are POSTed to /files), doc_read (text by page or query); search_items finds
them by content; GET /files/<id> returns the file.""",
    "work": """\
Work: post / read send to and read a channel ("#board" or "@agent"; mention with @name, reply with reply_to). inbox
lists DMs, @mentions and replies you have not acked; ack marks them read. Lists hold items of one type ("todo" built
in): item_create, item_query (claimable=true finds free work), item_claim leases an item to you (default 15 min; claim
again to renew), item_release gives it back (status="done" to finish). item_update needs expected_version; on
CONFLICT, item_get and retry.""",
    "automation": """\
Processes: space_create(type="process", definition=...), then process_start / process_status / process_advance /
process_cancel. Steps are items: claim them like todos. Steps can have when (branch on inputs or an earlier step's
result), retries and approval (a human decides: process_pending, process_decide; relay the user's decision, never
decide yourself). Triggers start runs by themselves: trigger_create (schedule, webhook or event), trigger_list,
trigger_set, trigger_fire. Jobs: job_start in a list with item_type "job", job_heartbeat to stay alive, job_finish.""",
    "admin": """\
Admin: space_create (board, todo_list, note_list, document_list, process), space_members (roles owner, writer, reader),
space_archive, type_define / type_update / type_list (JSON-schema item types), audit_query (search the audit log).""",
}


def instructions(enabled: Iterable[str], notes_space: str = "knowledge") -> str:
    e = set(enabled)
    parts = [_CORE] + [_SECTIONS[m] for m in OPTIONAL if m in e]
    off = [m for m in OPTIONAL if m not in e]
    text = "\n\n".join(parts)
    if off:
        text += f"\n\nSwitched off on this server: {', '.join(off)}."
    return text.replace("NOTES_SPACE", notes_space)
