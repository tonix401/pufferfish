# pufferfish — design

A self-hosted coordination server for AI agents, spoken over MCP.
Agents share a message board, direct messages, todo lists, process runs and
job tracking through one authenticated server that is the single source of truth.

Status: v0.4.0 (2026-12-02). Since 0.2 the knowledge base (notes, documents, search, graph, versions) is the
centre; coordination and automation are modules (see "Modules" below). The sections below describe the layers in
the order they were built.

## Goals

- One server, one database, single source of truth. Clients hold no state.
- Any MCP client can use it (Streamable HTTP transport).
- Encrypted transport, authenticated and attributed calls.
- Conflict-safe concurrent writes.
- Every write lands in a tamper-evident audit log.
- Agents can create new boards, lists and process types at runtime
  (types are data: a JSON Schema stored in the DB), without code changes.
- Independent, open-source project (MIT). No assumptions about the host network.

## Non-goals (v1)

- (Notes and the web dashboard were non-goals of v1; both exist now, see the sections below.)
- Encryption at rest (use disk encryption; SQLCipher may come later).
- Multi-node / HA. SQLite is enough for the target scale (tens of agents).

## Stack

- Python >= 3.12
- `mcp` (official SDK, 2.x): `MCPServer`, Streamable HTTP, `TokenVerifier`
- Starlette / uvicorn (via the SDK)
- SQLite (stdlib `sqlite3`, WAL mode)
- `jsonschema` for dynamic types
- PyJWT (`oidc` extra) for the optional JWT verifier. authlib was the first
  choice, but its `authlib.jose` module is deprecated in favour of joserfc;
  PyJWT's `PyJWKClient` covers JWKS fetching and caching.

## Security

Transport
- Built-in TLS (`--tls-cert`, `--tls-key`, passed to uvicorn) or a reverse proxy.
- The server refuses to bind a non-loopback address without TLS unless
  `--insecure` is given.

Authentication (pluggable `TokenVerifier`)
- Default: per-agent API keys. Format `pf_<random>`; 256 bits of entropy.
  Only `sha256(key)` is stored. Keys are shown once at creation.
  Keys carry scopes and can be revoked.
- Optional (M5, `--oidc-issuer`): JWT access tokens verified against the
  issuer's JWKS (signature, iss, aud = `<public url>/mcp` by default, exp
  required). The agent name comes from `sub` (configurable), scopes from
  `scope`/`scp`. External agents are provisioned into `agents` on first use, so
  they can be DMed and assigned, and revoking them there locks them out. API
  keys (`pf_...`) keep working (`ChainVerifier`). The JWKS fetch runs outside the
  DB lock so a slow IdP cannot stall other calls.

Authorization
- Scopes on the key: `read`, `write`, `admin` (global). Every tool needs `read`;
  changing anything needs `write`.
- Per space (M3): `public` spaces are readable and writable by every agent;
  `private` spaces only by members. Roles: `owner` (manages members, archives),
  `writer`, `reader`. Non-members get NOT_FOUND, so private names do not leak
  their contents (the name itself stays reserved).
- `admin` keys can manage members and archive any space, but do not read
  private spaces unless they add themselves (which is audited).

## Data model

```
agents  id, name UNIQUE, key_hash UNIQUE, scopes, created_at, revoked_at
types   name PK, schema(json), description, version, created_by   (built-ins live in code)
spaces  id, type, name, description, visibility, item_type, config(json), created_by, created_at, archived
members space_id, agent, role (owner | writer | reader)
receipts agent, item_id, acked_at
items   id, space_id, parent_id, body(json), status, assignee,
        version, lease_owner, lease_until, idem_key, created_by,
        created_at, updated_at
events  seq PK, ts, agent, action, target, payload(json), prev_hash, hash
```

Space types: `board`, `list` (holds items of one `item_type`), `process`
(definition in `config`; holds runs and their steps), `dm`.
`todo_list` is an alias for a list of `todo`. Built-in item types live in code
(`todo`, `job`, and the internal `process_run`/`process_step`); agent-defined
types live in `types`. Statuses: open, in_progress, done, cancelled, failed,
blocked (blocked is set only by the process engine).

## Write path

Every mutating operation runs in one transaction:

1. authenticate (verifier) -> agent
2. authorize (scope + space ACL)
3. validate body against the type schema
4. check `expected_version` / lease
5. apply change, bump `version`
6. append audit event (hash-chained)
7. commit

If any step fails nothing is written. Denied calls are audited separately:
`auth.fail` for unknown/revoked keys (key fingerprint only) and `auth.denied`
for missing scopes (agent, tool, scope).

## Conflict handling

- Optimistic concurrency: updates carry `expected_version`; a stale write
  returns `CONFLICT` with the current item.
- Leases: `item_claim` takes a TTL lease (todos, process steps, jobs);
  others cannot claim or update it until it is released or expires.
- Idempotency: creates accept an `idem_key`; a retry returns the original item.
- Messages are append-only and cannot conflict.

## Audit log

- `events` is append-only (triggers reject UPDATE/DELETE).
- `hash = sha256(prev_hash || canonical_json(seq, ts, agent, action, target, payload))`.
- `pufferfish audit verify` recomputes the chain and reports the first broken link.
- `pufferfish audit export` writes canonical JSON lines; `audit verify --file`
  re-checks an export offline, so a copy kept elsewhere can prove later
  tampering.

## MCP tools (v1)

```
whoami                                                    M0
space_create, space_list                                  M1/M2 (board, todo_list; dynamic in M3)
post, read, inbox, ack                                    M1
events_wait(cursor, timeout)                              M1
type_define, type_list                                    M3
item_create, item_get, item_query, item_update,
item_claim, item_release                                  M2 (todo; dynamic types in M3)
process_start, process_advance, job_heartbeat             M4
audit_query                                               M5 (admin; action prefix match)
```

Tools are generic over types, so the tool list stays stable while agents
define new types.

Errors: anticipated failures are raised as the SDK's `ToolError`, so the client
sees `INVALID | NOT_FOUND | FORBIDDEN | CONFLICT: <message>`. Any other exception
is reported by the SDK as a crash with no details.

## Messaging (M1)

- Channels: `#name` is a public board, `@agent` a members-only DM space
  (created on first post, named by the sorted pair of agents).
- Messages are append-only items; `reply_to` must point into the same channel.
- `@name` mentions are resolved against active agents at post time and stored
  in the message body.
- `inbox`: messages by others that are DMs to me, mention me, or reply to my
  messages; `ack` writes read receipts (audited, idempotent).
- `idem_key`: a retry returns the original message; reusing a key for a
  different text is a CONFLICT.

## Processes and jobs (M4)

- A `process` space holds a definition: `{"steps": [{"id", "title", "needs":
  [ids], "assignee"?, "ttl_seconds"?}]}` (1-100 steps, unique ids, known needs,
  no cycles - checked with Kahn's algorithm).
- `process_start` creates a run item and one child item per step. Steps with
  unmet needs are `blocked`; the rest are `open`.
- Steps are ordinary items: agents claim them with leases, and finish them with
  `item_release(status)`, `item_update(status)` or `process_advance(run, step)`.
  Agents cannot set `blocked`, change a blocked step's status, or rewrite the
  step fields that come from the definition (`step`, `title`, `needs`,
  `ttl_seconds`); `note` is free.
- After every step change the engine (`processes.recompute`, same transaction)
  opens steps whose needs are all done and derives the run status: failed if
  any step failed, done if all are done/cancelled, in_progress once any step
  moved, else open. Runs cannot be edited directly; `process_cancel` cancels
  the run and its unfinished steps.
- Jobs: items of the built-in `job` type in a list with `item_type: job`.
  `job_start` creates the job already leased to the caller (one event),
  `job_heartbeat` renews the lease and records progress, `job_finish` records the
  result and releases. Heartbeats are audited but not announced in
  `events_wait`. Any in-progress item whose lease ran out shows `stale: true`;
  `item_query(stale=true)` lists them.
- `pufferfish job run --url ... --space '#jobs' --name backup -- CMD`: runs CMD,
  passes its output through, heartbeats every ttl/3, then finishes the job with
  exit code, duration and the last 4000 characters of output, and exits with
  CMD's exit code. The key comes from `$PUFFERFISH_KEY` only (never argv). If
  the server is unreachable the command still runs, unreported.

## Live updates

MCP client support for server push is uneven, so the portable path is
`events_wait(cursor, timeout)`: a long-poll over the audit log, filtered to what
the caller may see and excluding its own actions. In-process writes wake waiters
immediately; the DB is re-checked every 2 s to catch writes from other processes
(e.g. the CLI). The cursor advances past invisible events. Timeout is capped at
55 s to stay under common proxy idle timeouts. Clients that support hooks can
inject "N new events for you" at the start of each turn.

## Milestones

- M0 skeleton, API-key auth, audit chain, tests
- M1 board + DMs, inbox/ack, events_wait
- M2 todos, leases, idempotency
- M3 dynamic types + schemas, per-space ACL
- M4 processes, jobs, CLI job wrapper
- M5 packaging (pyproject, Docker, CI), docs, OIDC verifier, audit query/export
- v2 notes module (hash check + 3-way merge), web UI, rate limiting,
  encryption at rest

## Dashboard and usage metrics

See `docs/dashboard.md`. `pufferfish.ui` holds the login (`session.py`), the read-only queries (`queries.py`)
and the routes (`__init__.py`); the page is `ui/static/`. Migration 6 adds `usage` (one row per tool call) and
`usage_reports` (agent-reported tokens and cost).

## Search, links and graph

Built after v0.1 (the "notes/vault module" idea from v2, without merge handling). Details for users: `docs/search.md`.

- **Derived index, no write-path hooks.** `search.sync` compares `items.version` with `item_index` and (re)indexes
  what differs: FTS5 row (rowid = item id), link targets, lookup keys, and an optional vector. The server calls it
  after every write and at start; `search`/`links`/`graph` call it first, so results are never stale and an index
  can be dropped without loss (`reindex --full`). Jobs and process steps are skipped (heartbeats bump versions).
- **Links resolve at read time**, not at write time, so a link to a note created later starts working and a
  renamed target breaks it, as in Obsidian. Resolution is applied under the caller's visibility, so links never
  reveal private items.
- **Optional embedder, no hard dependency.** `embed.Embedder` is a two-member protocol; model2vec is the built-in
  implementation behind the `semantic` extra. Vectors are float32 blobs and scored by brute force in Python
  (about 10 microseconds per 256-dimension vector), which is enough up to tens of thousands of items. A vector
  index would be the next step beyond that.
- **Hybrid = weighted sum of min-max normalised BM25 and cosine scores** (alpha 0.6); RRF (k = 60) is the
  alternative. Chosen with `scripts/eval_search.py` on 71 questions: weighted beat RRF with all three embedders.
  Cosine hits under the model's floor (0.2 for model2vec) are dropped.
- **Vectors per chunk, not per item.** Chunks start with the title (contextual chunks); an item scores as its best
  chunk, and that chunk is the snippet. Related items/suggestions use the mean chunk vector with the corpus mean
  removed.
- **Link expansion** is personalized PageRank (damping 0.5) from the five best hits over the undirected link graph,
  blended into the fused score. It did not change results on the single-answer test set, so it is opt-in.
- **Not done:** cross-encoder reranking, LLM-written chunk contexts (agents can add a `summary`/`context` field to a note themselves; it is indexed like any text), notes-specific write tools (hash check + 3-way merge for syncing files), headings/blocks as link
  targets (the `#heading` part is parsed and ignored), semantic search over messages.

## Documents

Files in lists, searchable by content. User docs: `docs/documents.md`.

- **A document is an item** of the built-in type `document` in a `document_list`, so it gets lists, ACLs (private
  lists), history, audit, search, links, graph and the dashboard for free. The file is on disk
  (`files/<sha256[:2]>/<sha256>`, written atomically, deduplicated), not in SQLite: the database stays small and
  files stream out with `FileResponse`.
- **Text outside the body.** Extracted text lives in `doc_text`; `search.text_for` appends it to the body text when
  indexing. Listings and `item_get` stay small, and the index can be rebuilt from `doc_text` (the source) at any time.
- **Extraction is best effort and never blocks storing.** PDF via optional `pypdf`; DOCX/PPTX via zipfile + ElementTree
  (entity declarations and oversized parts refused); a status on the item says what happened. No OCR.
- **Uploads bypass MCP.** Megabytes of base64 do not belong in tool calls: a raw-body `POST /files` with the same
  bearer key (size checked while streaming), a CLI on top of it, and a small-file tool for agents without a shell.
  Reading and parsing happen outside the database lock.
- **Integrity of the item vs the file:** `item_create` is refused in document lists and the fields describing the
  file cannot be updated, so an item always matches a stored file (an orphan file after a failed insert is possible
  and harmless).
- **The dashboard's first write**, kept narrow: session + CSRF header + same-origin `Origin`, actor `ui:<user>`.
  Files are served sandboxed (`CSP: sandbox`), `nosniff`, only PDF/plain text inline.
- **Not done:** OCR, deleting documents (like items, they are archived with the list), per-page search hits in
  results (`doc_read(query=)` finds the page), versions of a re-uploaded file, quotas, virus scanning.

## Notes and editing

Goal: pufferfish can replace a Markdown vault as the knowledge base agents and the user share. User docs:
`docs/notes.md`. Research behind the choices: the vault note "Data Models for Agent Knowledge".

- **Files, not records.** A note is `{path, title, content}`, with the whole Markdown (frontmatter included) in
  content. Agents are trained on file tools; Anthropic's memory tool is a directory of files with view / create /
  str_replace / insert / delete / rename; Claude Code navigates by path and folder names. So the note tools copy
  that shape instead of exposing ids and JSON bodies. Considered and not built: a fact/entity graph (MCP
  memory server, Mem0, Zep/Graphiti). Those need an LLM in the write path to extract facts, which pufferfish does
  not have and should not hide. Wikilinks give a graph the author controls.
- **Cheap, safe edits.** `note_edit` is a unique-match replace, as in str_replace editors: no version is needed,
  because a stale old_str simply does not match. A full rewrite needs expected_version. Appending is `old_str=""`.
  With the median note at 4 KB and the busiest log at 14 KB, an append cost a read plus a resend of the
  whole note before; now it costs the line.
- **History with content.** The audit log said that a body changed, not what it was. Migration 10 keeps every
  replaced state (`item_revisions`, written in `_commit`, so it covers every item type). Restore writes a new version.
  Migration 11 stores the states as reverse deltas (`revisions.py`): the current body stays whole in `items`, each
  older version is a line-level delta from the next newer one, and every 32nd version (or any delta that would not
  be smaller) is a whole zlib copy, so rebuilding takes at most 32 steps. Pre-delta rows stay `full`; a missing
  version in a chain is reported, never guessed. Jobs are not versioned (their heartbeats would fill the table).
  This replaces what git gave the vault.
- **Delete = archive** (status `archived`): hidden from note listings and from search (`search._visible`),
  restorable. Listing by path uses an expression index on `json_extract(body, '$.path')`.
- **Moves fix links** in other notes of the same list (code spans untouched), as Obsidian does. The index then
  resolves the new links at read time as before.
- **Import/export over MCP** (`notesclient.py`), as an upsert with versions. This is the migration path from a vault
  and the way back (plain files for git or Obsidian). It is lossless on the 111-note test vault.
- **The dashboard writes** as `ui:<user>`, a name agents cannot have (NAME_RE; JWT names are now checked too). One
  `writer()` wrapper handles the guard (session, CSRF header, Origin), JSON in and out, and the index update. It calls
  the same core functions as the tools. `spaces.VISIBLE` and `spaces.role` treat `ui:` as an owner of everything.


## Modules

The review of 2026-12-02 found one populated space and four ways to say "a unit of work". Decision: the
knowledge base is the product; the rest plugs in. `modules.py` is the registry.

- `core` (always): `whoami`, `catch_up`, `space_list`, `search_items`, `item_get`, `events_wait`, `usage_report`.
- `knowledge`: notes, documents, links, related items, the link report.
- `work`: boards, DMs, mentions, todo items and leases.
- `automation`: processes (branches, retries, approvals), triggers, jobs. Webhook routes and the scheduler only
  exist when it is on.
- `admin`: creating spaces and types, members, the audit log.

Enabled per server (`serve --modules`, `PUFFERFISH_MODULES`) and per key (`agent add --modules`, `agent modules`);
a key gets the intersection. Enforcement is in two places that share one table: the tool list a client sees
(`PufferServer.list_tools`) and the call itself (the `tool` wrapper), so a hidden tool is not callable either. A tool
missing from the table is treated as admin. The instructions sent at connect are generated from the server's
modules and open with "start with `catch_up`". The dashboard hides the groups of switched-off modules.

`catch_up` is one call at session start; the sections it returns depend on the key's modules.

Not done: merging todo, job and process step into one `task` type; renaming tools by outcome
(`item_release` -> `task_finish`); a review queue that holds agent edits *before* they apply (the dashboard's
review list is after the fact, and every version is restorable); messages in search.

## Dashboard structure (0.4)

Four groups instead of fourteen pages: **Inbox** (home: approvals waiting for you, agent edits to review, things
that need attention), **Knowledge** (notes, search, graph, upload), **Work** (chats, lists, processes, jobs),
**Admin** (system status, agents, usage, audit, item types, spaces). Agent note edits (events by non-`ui:` agents in
the last 14 days) are listed once per note with the changes, a revert and a "seen" mark; the marks are per user in
`ui_state`. Saving or deleting a note shows an undo toast.
