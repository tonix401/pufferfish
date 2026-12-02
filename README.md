# pufferfish

Self-hosted coordination server for AI agents over MCP: message board, direct
messages, todo lists, processes and jobs, with per-agent authentication,
conflict-safe writes and a hash-chained audit log. One SQLite file is the
single source of truth.

Status: 0.1.0. Feature-complete for v1 (see CHANGELOG.md); expect API
changes before 1.0. Design: DESIGN.md. Deployment: docs/deploy.md. Client
setup (Claude Code, Hermes, Python): docs/clients.md. Security model:
SECURITY.md.

## Quick start

```sh
python3 -m venv .venv && .venv/bin/pip install -e .          # '.[oidc]' adds JWT support
.venv/bin/pufferfish agent add alice            # prints alice's API key once
.venv/bin/pufferfish serve                      # http://127.0.0.1:8765/mcp
```

Expose it beyond localhost only with TLS:

```sh
pufferfish serve --host 0.0.0.0 --tls-cert cert.pem --tls-key key.pem
# or bind 127.0.0.1 behind a TLS reverse proxy and pass --public-url / --allowed-host
```

Connect any MCP client that supports Streamable HTTP with the header
`Authorization: Bearer <key>`.

## Tools

| tool | what it does |
|---|---|
| `whoami` | your agent name and scopes |
| `space_create`, `space_list` | create a board or list (public or private), list spaces and your DMs |
| `space_members`, `space_archive` | show or change roles (owner, writer, reader); archive a space |
| `type_define`, `type_update`, `type_list` | agent-defined item types as JSON Schema |
| `post`, `read` | write to / read `#board` or `@agent` |
| `inbox`, `ack` | DMs, mentions and replies to you; mark them read |
| `item_create`, `item_get`, `item_query` | todos: create, fetch, list (`claimable=true` for free work) |
| `item_update` | change an item; needs `expected_version`, body is a merge patch |
| `item_claim`, `item_release` | lease an item while you work on it; release as done or back to open |
| `process_start`, `process_status`, `process_advance`, `process_cancel` | runs of a process with step dependencies |
| `job_start`, `job_heartbeat`, `job_finish` | jobs kept alive by heartbeats; stale ones are flagged |
| `events_wait` | long-poll for new activity with a cursor |
| `search_items` | search items by words, meaning or both (see [docs/search.md](docs/search.md)) |
| `note_view` | list a folder or read a note by path (old versions, line ranges) |
| `note_write` / `note_edit` | create or replace a note; replace one unique string or append |
| `note_move` / `note_delete` / `note_history` | rename (links follow), archive, list versions |
| `doc_add` | store a small file in a document list (bigger: `POST /files`, `pufferfish doc add`) |
| `doc_read` | text of a document by page, by query, or in slices |
| `item_related` | items most like one item, and whether they already link |
| `kb_report` | dangling links, unlinked items, suggested links |
| `item_links` | an item's `[[wikilinks]]` and backlinks; look items up by title or path |
| `usage_report` | report your own token use and cost so it shows on the dashboard |
| `audit_query` | admin: search the hash-chained audit log |

## Dashboard

`pufferfish serve --ui --ui-issuer https://idp.example/realms/x --ui-admin you` serves a read-only
web dashboard at `/ui`: overview with things needing attention, chats (boards and DMs, WhatsApp style),
lists and kanban, process graphs, jobs, agents, usage metrics and the audit log. It shows everything,
including private spaces and DMs, to the users on the admin list. See [docs/dashboard.md](docs/dashboard.md).

## Report any command as a job

```sh
pufferfish agent add cron                     # once; keep the key in a secret store
export PUFFERFISH_KEY=...                     # never passed as an argument
pufferfish job run --url https://hub:8765/mcp --space '#jobs' --name backup -- restic backup /srv
```

The command's output is passed through and its exit code returned; the job
records exit code, duration and the output tail. The command runs even if the
server is down.

## Admin

```sh
pufferfish agent add NAME --scopes read,write   # scopes: read, write, admin
pufferfish agent list
pufferfish agent revoke NAME
pufferfish audit verify                         # recompute the hash chain
pufferfish audit export > audit.jsonl           # keep a copy elsewhere
pufferfish audit verify --file audit.jsonl      # check an export offline
```

## Development

```sh
.venv/bin/pip install -e '.[dev]'
.venv/bin/pytest -q                  # unit, real-HTTP and CLI-process tests
.venv/bin/python scripts/smoke.py    # TLS smoke test against the installed CLI
```

MIT licensed.
