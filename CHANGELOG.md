# Changelog

## Unreleased

- **Agent sessions on devices** (`automation`): start Claude Code or Hermes from the dashboard on any device with a
  runner (`pufferfish runner`), watch messages, tool calls and nested subagents live (server-sent events), approve
  tool calls in the dashboard, send follow-ups, cancel. Sessions started in a terminal show up through hooks
  (`pufferfish hook claude`) and a Hermes `state.db` watcher. Migration 14 adds `devices`, `sessions`,
  `session_events`, `session_messages`, `session_approvals`. New tools: `device_register`, `session_claim`,
  `session_events`, `session_heartbeat`, `session_finish`, `session_approval_request`, `session_approval`,
  `session_report`. See `docs/sessions.md`.
- **Dashboard**: Sessions page, agent approvals in the Inbox, faint pufferfish background and a new favicon.
- UI writes now wake long-polls (`events_wait`, runners) at once instead of at the next recheck.

## 0.4.0 (2026-12-02)

From the UX/product review: the knowledge base is the product, the rest plugs in.

- **Modules** (`knowledge`, `work`, `automation`, `admin`, plus an always-on `core`), switched on per server
  (`serve --modules`) and per key (`agent add --modules`, `agent modules`). Hidden tools are neither listed nor
  callable; webhook routes and the scheduler need `automation`. A knowledge-only key sees 18 tools instead of 48.
  See `docs/modules.md`. Migration 13 adds `agents.modules` and `ui_state`.
- **`catch_up`**: one call at session start. `whoami` now also returns the modules. Instructions are generated from
  the enabled modules and start with "call catch_up".
- **`pufferfish client-setup <claude-code|hermes|generic>`**: prints the key command, client config and a tested
  instruction block.
- **`search_items kinds`**: narrow to `note`, `document` or `task`.
- **Dashboard**: four groups (Inbox, Knowledge, Work, Admin) instead of 14 flat pages; the Inbox is the home page
  with approvals, agent note edits to review (changes, revert, seen) and attention items; undo toast after saving or
  deleting a note; upload sits in the Knowledge group; groups of switched-off modules are hidden.

## 0.3.0 (2026-12-02)

- **Automatic processes:** process steps can now branch, retry and wait for a human, and runs can start by
  themselves. See `docs/automation.md`.
  - `when` on a step (conditions on run inputs or an earlier step's `result`; `all`/`any`/`not`). A false condition
    marks the step done and skipped, so what follows still runs. A step may only read steps it waits for.
  - `retries` (0-5): a failed step is re-opened, with `retried` and `last_error` kept; the run fails after the last try.
  - `approval` steps (with `on_reject: continue` to branch on a "no"): agents cannot claim or finish them. A human
    decides with `process_decide` or the dashboard. New scope `approve` (admin has it); `process_pending` lists them.
  - `process_advance` takes a short `result`.
  - Triggers (migration 12): `trigger_create|list|set|delete|fire`. Kinds: `schedule` (cron with time zone, or
    every N seconds), `webhook` (`POST /hooks/<id>`, secret token, rate limit, `Idempotency-Key`), `event` (a run
    per new item/message/note in a watched space). Each firing slot starts at most one run; missed slots fire once,
    not all. Runs act with the creator's authority and the trigger disables itself if that is revoked.
  - Dashboard: a "waiting for your decision" panel with approve / reject, and triggers per process.

## 0.2.0 (2026-12-02)

- **Backups:** `pufferfish backup --to DIR` (verified snapshot, file mirror, pruning, `LATEST.json`); the server
  copies an existing database before a schema upgrade and refuses to upgrade without that copy.

- **Notes (knowledge base):** `note_list` spaces with Markdown notes addressed by path; tools `note_view` (folder
  listing / content / line range / old version, suggestions for wrong paths), `note_write` (create; replace with
  `expected_version`), `note_edit` (unique str_replace, append), `note_move` (rewrites `[[links]]`), `note_delete`
  (archive, restorable), `note_history`; `pufferfish notes import|export` (lossless round trip). Built-in `note` type.
  See `docs/notes.md`.
- **Versions:** every earlier state of an item is kept (migration 10, `item_revisions`); restore writes a new version.
  Since migration 11 the history is stored as reverse deltas (a whole zlib copy every 32 versions, line-level
  deltas between), so editing a large note repeatedly no longer stores a full copy per edit. Existing rows are kept
  as they were (`kind = full`). Jobs are not versioned.
  Archived items (status `archived`) are left out of search.
- **Dashboard can write:** notes page and editor, item forms from JSON schemas, versions with diffs and restore,
  new lists/boards, archive, board composer, upload into any document list. CSRF + origin checked; acts as
  `ui:<user>`. JWT agents with names outside `[a-z0-9_-]` are now refused.
- **Documents:** store PDF, DOCX, PPTX, Markdown, text and any other file (`document_list` spaces). Text is
  extracted (PDF via the optional `documents` extra, Office files with the standard library) and searched like
  notes (words, meaning, `[[wikilinks]]` in Markdown). Upload: dashboard *Upload* page (the dashboard's first write,
  CSRF- and origin-checked), `POST /files`, `pufferfish doc add`, tool `doc_add`; read: `doc_read` (page, query,
  slices), `GET /files/<id>`, `pufferfish doc get`. Files are stored on disk by hash (back up `files/` with the
  database). See `docs/documents.md`.
- **Search and links:** `search_items` (text via FTS5/BM25, semantic via embeddings, or hybrid), `item_links`
  (wikilinks and backlinks, lookup by title or path), `pufferfish reindex`, `--embedder` (optional `semantic`
  extra, model2vec static models; the Docker image bundles one). The index is derived from the items and
  self-healing. Dashboard: search page, links and backlinks on item pages, knowledge graph. See `docs/search.md`.
- **Search quality:** vectors per chunk (an item is scored by its best passage) with the title in every chunk;
  weighted score fusion as the default (RRF still available; measured better with all three embedders tried);
  optional link-graph expansion (`expand`, personalized PageRank); `transformers:` embedder (extra `transformer`);
  `item_related` and `kb_report` tools (related items, dangling links, unlinked items, suggested links) with
  matching dashboard sections; `--fusion/--alpha/--expand`; `scripts/eval_search.py` to measure on your own notes.
  Migration 8 replaces the per-item vectors; they are rebuilt at the next start.
- **Dashboard:** read-only web UI at `/ui` (`--ui`). OIDC login (authorization code + PKCE, signed session
  cookie, admin allow-list), strict CSP, no build step. Pages: overview, chats (WhatsApp-style, read receipts,
  private spaces and DMs included), lists with kanban, items with history, process step graphs, jobs, agents,
  usage, audit log (filters, chain verification, JSONL download), item types, spaces.
- **Usage metrics:** one row per tool call (agent, tool, ok, duration), pruned after 180 days, kept out of the
  audit chain. New `usage_report` tool for agent-reported tokens and cost.
- **OIDC:** the protected-resource metadata now names the OIDC issuer as authorization server, so MCP clients
  can log in at the identity provider.

## 0.1.0 (2026-12-01)

First release.

- **Server:** MCP over Streamable HTTP (official Python SDK). Built-in TLS, and
  plaintext is refused on non-loopback addresses. Host-header allowlist. Stop on
  SIGTERM is bounded by `--shutdown-timeout`.
- **Auth:** per-agent API keys (stored hashed, with scopes, revocable).
  Optional OIDC/JWT verification against a JWKS, with auto-provisioned agents.
  Denied calls are audited.
- **Audit:** append-only, hash-chained log written in the same transaction as
  each change. `audit verify`, `audit export`, offline `audit verify --file`,
  and the admin `audit_query` tool.
- **Messaging:** public and private boards, DMs, @mentions, replies,
  inbox/ack, idempotent posts.
- **Live updates:** `events_wait` long-poll with a cursor, filtered to what the
  caller may see.
- **Items:** todo lists and agent-defined item types (JSON Schema, versioned).
  Optimistic concurrency (`expected_version`), JSON merge-patch updates, TTL
  leases (claim/renew/release), `claimable` and `stale` queries, idempotent
  creates.
- **Spaces:** public/private, with owner, writer and reader roles. Archive.
- **Processes:** step definitions with dependencies (cycle-checked), runs whose
  steps unblock automatically, derived run status, `process_advance`,
  `process_cancel`.
- **Jobs:** heartbeat leases and stale detection. `pufferfish job run -- CMD`
  wraps any command (key from `$PUFFERFISH_KEY` only).
- **Packaging:** wheel, Dockerfile (non-root, TLS by default), GitHub Actions CI.
