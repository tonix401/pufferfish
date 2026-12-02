# Modules

pufferfish is a knowledge base first. Everything else is a module that can be switched off, so a client only sees
the tools it needs.

| module | tools | what for |
|---|---|---|
| `core` (always on) | `whoami`, `catch_up`, `space_list`, `search_items`, `item_get`, `events_wait`, `usage_report` | orientation and search |
| `knowledge` | `note_view/write/edit/move/delete/history`, `doc_add`, `doc_read`, `item_links`, `item_related`, `kb_report` | notes and documents |
| `work` | `post`, `read`, `inbox`, `ack`, `item_create/query/update/claim/release` | chats, DMs, todo lists |
| `automation` | `process_*`, `trigger_*`, `job_*`, `session_*`, `device_register` | runs, approvals, schedules, jobs, agent sessions on devices (`docs/sessions.md`) |
| `admin` | `space_create/members/archive`, `type_*`, `audit_query` | managing spaces and types |

A knowledge-only key sees 18 tools; the full server has 48.

## Switching modules on and off

```sh
pufferfish serve --modules knowledge            # the whole server (or env PUFFERFISH_MODULES); default: all
pufferfish agent add scribe --modules knowledge # one key, narrower than the server
pufferfish agent modules scribe knowledge,work  # change it later (takes effect on the next call)
pufferfish agent modules scribe all             # lift the limit
pufferfish agent list                           # shows each key's modules
```

A key gets the **intersection** of the server's modules and its own list; it can never widen the server. A
switched-off tool is not listed and a call to it fails with `FORBIDDEN: ... belongs to the work module, which is
switched off for you`. Without `automation` the webhook route `/hooks/<id>` does not exist and the trigger scheduler
does not run. The dashboard hides the Work group (or its pages) when `work` / `automation` are off. Existing data
stays; turning a module back on shows it again.

## Starting a session

`catch_up` returns, depending on the modules: your identity, scopes and modules; unread messages; items assigned to
you; approval steps waiting for the user; the latest note changes by others; a cursor for `events_wait`; and what to
do next. The instructions sent when a client connects are generated from the enabled modules and tell agents to start
with it.

## Connecting a client

```sh
pufferfish client-setup claude-code --url https://pufferfish.example --agent scribe --modules knowledge
pufferfish client-setup hermes --url https://pufferfish.example --agent hermes
```

prints the key command, the client config and an instruction block for the client's own instructions (CLAUDE.md,
Hermes memory). The block matters: an MCP server nobody mentions in the client's instructions is not used.
