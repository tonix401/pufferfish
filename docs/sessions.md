# Agent sessions on devices

Start an agent from the dashboard, run it on any connected device, and watch it live: messages, tool calls and
subagents, with approvals decided in the dashboard. Needs the `automation` module and `--ui`.

```
dashboard ──create──▶ pufferfish ◀──claim/stream── runner (one per device) ──▶ claude -p / hermes chat
    ▲                      │                            ▲
    └── SSE transcript ◀───┘          hook spool + Hermes state.db (sessions started in a terminal)
```

pufferfish only coordinates. The runner on the device starts the process, so the dashboard never sends a command:
it picks a **device**, a **runtime** (`claude`, `hermes`) and a **profile** from the allowlist the runner registered.

## Run a runner

1. Make a key for the runner (own agent, `automation` only):
   `pufferfish agent add runner-mre --scopes read,write` then `pufferfish agent modules runner-mre automation`.
2. Write `~/.config/pufferfish/runner.json` (the allowlist):

   ```json
   {
     "url": "https://hub.example/mcp",
     "device": "mre",
     "max_sessions": 2,
     "profiles": {
       "readonly": {"cwd": "~", "claude": {"allowed_tools": ["Read", "Grep", "Glob"], "approvals": true},
                    "hermes": {"max_turns": 40}},
       "work":     {"cwd": "~/git", "claude": {"approvals": true}}
     },
     "hermes_watch": {"sources": ["local", "cli"]}
   }
   ```

3. `PUFFERFISH_KEY=pf_... pufferfish runner` (a systemd user unit is the usual way; the key stays in an env file).

Profile fields: `cwd` (the dashboard may change it only with `"allow_cwd": true`), and per runtime:
- `claude`: `model`, `permission_mode`, `allowed_tools`, `disallowed_tools`, `max_budget_usd`, `approvals`
  (default true), `bin`.
- `hermes`: `model`, `toolsets`, `max_turns`, `run_budget_seconds`, `state_db`, `bin`.

Nothing runs with `--dangerously-skip-permissions` or `--yolo`.

## Approvals

With `approvals` on, Claude Code asks pufferfish before any tool call that its permission rules would prompt for
(`--permission-prompt-tool`, a small stdio server the runner starts). The session shows `waiting_approval`; the
request appears in the dashboard Inbox and on the session page. Allow or Deny answers it. No answer within ten
minutes, a network failure or a finished session all count as a deny. Tools in `allowed_tools` never ask.
Hermes has no approval gate in a headless run: dangerous commands stay denied, and the profile's toolsets bound it.

## What you see

Each session is a transcript: your prompt, assistant messages, thinking, tool calls with their results nested under
them, and subagents with their own calls nested under the `Agent` call. The page follows a server-sent event stream
(`/ui/api/sessions/{id}/stream`), so it updates without polling. A message sent to a running session is delivered
after the current turn; a message sent to a finished session resumes it (`--resume`) on the same device.

Sessions started in a terminal show up too, marked "terminal", with the same transcript:
- **Hermes**: the runner reads Hermes' `state.db` read-only (`hermes_watch`).
- **Claude Code**: add hooks that run `pufferfish hook claude` for `SessionStart`, `UserPromptSubmit`,
  `PostToolUse`, `SubagentStart`, `SubagentStop`, `Stop` and `SessionEnd`. A hook only writes a small file to
  `~/.local/state/pufferfish/spool`; the runner ships it, so hooks are fast and survive an outage.

## Tools (module `automation`, for runners)

`device_register`, `session_claim` (waits for work), `session_events`, `session_heartbeat` (returns cancel and
follow-up messages), `session_finish`, `session_approval_request`, `session_approval`, `session_report` (hooks).
The dashboard creates, cancels, messages and decides; agents cannot start sessions.

## Data and security

- Events are stored in `session_events`, outside the audit chain, because the chain cannot be pruned. They are
  truncated (4000 characters a text, 16 kB an event), credential-like strings are blanked, and they are deleted
  30 days after the session ends. The chain records `session.create`, `session.start`, `session.cancel`,
  `session.message`, `session.approval.request|decide`, `session.finish` and `device.register`.
- A dashboard admin can now cause work on devices. Limits: the runner's profile allowlist, one key per device that
  can only claim its own device, approvals on by default, cancel at any time (the runner notices within seconds),
  and a lease: a runner that stops heartbeating shows the session as `stale`.
