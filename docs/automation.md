# Automatic processes

A process is a list of steps with dependencies (`needs`). Agents claim open steps, do them and call
`process_advance`. This page covers what makes a run branch, retry, wait for a person, and start by itself.

## Step options

```json
{"steps": [
  {"id": "fetch",  "title": "Fetch the papers", "retries": 2},
  {"id": "write",  "title": "Write the summary", "needs": ["fetch"], "when": {"step": "fetch", "equals": "new"}},
  {"id": "ok",     "title": "Publish?", "needs": ["write"], "approval": true,
   "description": "Send the summary to WhatsApp", "on_reject": "continue"},
  {"id": "send",   "title": "Send", "needs": ["ok"], "when": {"step": "ok", "equals": "approved"}},
  {"id": "discard","title": "Discard", "needs": ["ok"], "when": {"step": "ok", "equals": "rejected"}}
]}
```

- **`when`**: `{"input": "env", "equals": "prod"}` reads a run input; `{"step": "fetch", "equals": "new"}` reads the
  `result` an earlier step gave to `process_advance` (`"field": "status"` reads its status; a skipped step has result
  `skipped`). Operators: `equals`, `not_equals`, `in` (a list), `exists` (true/false). Combine with `all`, `any`,
  `not`. A step with a false condition becomes done + skipped and the steps after it still run. A condition may only
  read steps its step waits for (directly or through other steps), so the value is final when it is checked.
- **`retries`**: 0-5. A failed step goes back to `open` (its note is kept as `last_error`, `retried` counts) until the
  tries are used up; then the run fails.
- **`approval`**: the step opens but cannot be claimed or finished by an agent. A person decides:
  `process_decide(run, step, "approve"|"reject", comment)` (needs the `approve` scope; admin has it), or the buttons
  on the dashboard's Processes page. Approve gives result `approved`; reject fails the run, unless the step has
  `on_reject: "continue"`, where it gives result `rejected` and later steps branch on it. Agents should only relay the
  user's decision. `process_pending` lists what waits.

Give an agent the `approve` scope only on purpose: `pufferfish agent add NAME --scopes read,write,approve`.

## Triggers

| kind | config | what starts a run |
|---|---|---|
| `schedule` | `{"cron": "0 7 * * 1-5", "tz": "Europe/Berlin"}` or `{"every_seconds": 3600}` | the clock |
| `webhook` | `{"min_interval_seconds": 5}` | `POST /hooks/<id>` with the token |
| `event` | `{"space": "#inbox", "actions": ["item.create"], "ignore_agents": ["me"]}` | each matching event in that space |

- Runs start with the creator's authority; if the agent is revoked or loses write access the trigger turns itself
  off (`last_error` says why). Title templates: `{name} {date} {time}` and scalar inputs.
- **Schedules** fire once per slot (also across restarts and two servers on one database). After downtime a missed
  slot runs once; the slots in between are not replayed. Pausing and resuming does not catch up either. Cron is the
  usual five fields; if both day-of-month and weekday are given, either matching is enough.
- **Webhooks**: the secret token is returned once by `trigger_create`; only its hash is stored. Send it as
  `Authorization: Bearer ...` or `X-Pufferfish-Token`. The JSON body (up to 64 KB) becomes input `payload`. Calls
  within `min_interval_seconds` get 429. An `Idempotency-Key` header makes a retried delivery return the same run.
- **Events**: only events after the trigger was created; the inputs are `item`, `action`, `agent`, `seq`. The creator
  is ignored by default, and a trigger cannot watch its own process space, so a process cannot start itself.
- `trigger_fire` starts a run by hand, `trigger_set` pauses and resumes, `trigger_list` shows state and errors.

Example, the weekly review every Monday at 08:00 with a human OK before anything is sent:

```
trigger_create(space="#weekly-review", name="monday", kind="schedule",
               config={"cron": "0 8 * * 1", "tz": "Europe/Berlin"}, title="Weekly review {date}")
```

The scheduler runs inside the server (every 15 s). It does nothing about agents: a step is still done by whichever
agent claims it, so an agent has to be told (or poll `process_pending`/`item_query`) that work is waiting.
