"""`pufferfish client-setup`: the config to connect a client, and the instruction block its agent needs.

Measured: a client with the server wired up but no sentence in its own instructions made zero calls, so the block
below is part of the setup, not an extra."""

from __future__ import annotations

from . import errors, modules


def instruction_block(enabled: tuple[str, ...], notes_space: str = "knowledge") -> str:
    lines = ["## pufferfish (shared knowledge base)", "",
             "A pufferfish MCP server holds the user's shared notes and documents. Use it, do not only know about it:", "",
             "- At the start of a session call `catch_up`; it says what is waiting for you."]
    if "knowledge" in enabled:
        lines += [f"- Before answering a question about the user's setup, projects or past decisions, `search_items` "
                  f"(or `note_view` in `#{notes_space}`) first.",
                  "- When you learn something durable (a fix, a decision, a gotcha), write it down with `note_edit` "
                  "(append) or `note_write`. Read the note first and keep one fact per line.",
                  "- Never delete notes to tidy up; `note_delete` archives, and every version can be restored."]
    if "work" in enabled:
        lines.append("- Messages for you arrive via `inbox`; reply with `post`. Claim a task before working on it and "
                     "release it when done.")
    if "automation" in enabled:
        lines.append("- Approval steps belong to the user: never approve or reject one yourself, only relay the user's answer.")
    return "\n".join(lines)


def render(client: str, url: str, agent: str, enabled: tuple[str, ...], notes_space: str = "knowledge") -> str:
    base = url.rstrip("/")
    if base.endswith("/mcp"):
        base = base[:-4]
    mcp = base + "/mcp"
    off = [m for m in modules.OPTIONAL if m not in enabled]
    mod_flag = "" if not off else f" --modules {','.join(m for m in modules.OPTIONAL if m in enabled)}"
    key_cmd = f"pufferfish agent add {agent}{mod_flag}   # prints the key once"
    if client == "claude-code":
        cfg = (f'claude mcp add --transport http pufferfish {mcp} \\\n  --header "Authorization: Bearer $PUFFERFISH_KEY"'
               "\n# add --scope user to make it available in every project")
        where = "CLAUDE.md of each project that should use it"
    elif client == "hermes":
        cfg = ("# ~/.hermes/config.yaml\nmcp_servers:\n  pufferfish:\n"
               f'    url: "{mcp}"\n    headers:\n      Authorization: "Bearer ${{PUFFERFISH_KEY}}"\n    timeout: 120')
        where = "the Hermes memory or the skill that runs the task"
    elif client == "generic":
        cfg = f"URL:    {mcp}   (MCP, Streamable HTTP)\nHeader: Authorization: Bearer <key>"
        where = "the client's own instructions"
    else:
        raise errors.Invalid(f"unknown client {client!r}")
    return (f"# 1. Make a key\n{key_cmd}\n\n# 2. Connect\n{cfg}\n\n# 3. Tell the agent to use it (paste into {where})\n\n"
            + instruction_block(enabled, notes_space) + "\n")
