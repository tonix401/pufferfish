"""Hooks for sessions started in a terminal.

`pufferfish hook claude` is a Claude Code hook command: it reads the hook JSON on stdin and drops one small
file into a local spool. The runner on the same device ships the spool to pufferfish, so a hook costs a few
milliseconds and nothing is lost while the server is unreachable. Hermes terminal sessions are mirrored by the
runner itself from Hermes' state.db (see watch.py), so Hermes needs no hook.
"""

from __future__ import annotations

import json
import os
import sys
import time
import uuid
from pathlib import Path
from typing import Any

DEFAULT_SPOOL = "~/.local/state/pufferfish/spool"


def spool_dir() -> Path:
    return Path(os.environ.get("PUFFERFISH_SPOOL", DEFAULT_SPOOL)).expanduser()


def map_claude(d: dict[str, Any]) -> dict[str, Any] | None:
    """One Claude Code hook payload -> {"session", "cwd", "events", "status"?, "prompt"?} or None to ignore."""
    sid, ev = d.get("session_id"), d.get("hook_event_name")
    if not sid or not ev:
        return None
    out: dict[str, Any] = {"session": sid, "cwd": d.get("cwd"), "events": []}
    ref = d.get("tool_use_id")
    if ev == "SessionStart":
        out["events"].append({"kind": "status", "payload": {"status": "started", "source": d.get("source"),
                                                            "model": d.get("model")}})
    elif ev == "UserPromptSubmit":
        out["prompt"] = d.get("prompt")
        out["events"].append({"kind": "user_message", "payload": {"text": d.get("prompt")}})
    elif ev == "PostToolUse":
        agent = d.get("agent_type") or d.get("agent_id")
        sub = "sub:" + str(d["agent_id"]) if d.get("agent_id") else None   # a subagent's calls nest under its start
        out["events"] += [
            {"kind": "tool_call", "agent": agent, "ref": ref, "parent_ref": sub,
             "payload": {"name": d.get("tool_name"), "input": d.get("tool_input")}},
            {"kind": "tool_result", "agent": agent, "parent_ref": ref,
             "payload": {"text": json.dumps(d.get("tool_response"), default=str)[:4000], "is_error": False}}]
    elif ev == "PostToolUseFailure":
        out["events"] += [
            {"kind": "tool_call", "ref": ref, "payload": {"name": d.get("tool_name"), "input": d.get("tool_input")}},
            {"kind": "tool_result", "parent_ref": ref, "payload": {"text": str(d.get("error") or ""), "is_error": True}}]
    elif ev == "SubagentStart":
        out["events"].append({"kind": "subagent_start", "agent": d.get("agent_type"), "ref": "sub:" + str(d.get("agent_id")),
                              "payload": {"type": d.get("agent_type"), "id": d.get("agent_id")}})
    elif ev == "SubagentStop":
        out["events"].append({"kind": "subagent_end", "agent": d.get("agent_type"), "parent_ref": "sub:" + str(d.get("agent_id")),
                              "payload": {"summary": d.get("last_assistant_message")}})
    elif ev == "Stop":
        if d.get("last_assistant_message"):
            out["events"].append({"kind": "assistant_message", "payload": {"text": d["last_assistant_message"]}})
    elif ev == "SessionEnd":
        out["status"] = "done"
    else:
        return None
    return out


def write_spool(runtime: str, item: dict[str, Any], root: Path | None = None) -> Path:
    root = root or spool_dir()
    folder = root / runtime / str(item["session"]).replace("/", "_")
    folder.mkdir(parents=True, exist_ok=True)
    name = f"{time.time_ns()}-{uuid.uuid4().hex[:6]}.json"
    tmp = folder / (name + ".tmp")
    tmp.write_text(json.dumps(item))
    final = folder / name
    tmp.rename(final)
    return final


def main(args: Any) -> int:
    """Never fails the hook: a broken spool must not stop Claude Code."""
    try:
        d = json.load(sys.stdin)
        item = map_claude(d) if args.runtime == "claude" else None
        if item:
            write_spool(args.runtime, item)
    except Exception as e:  # noqa: BLE001
        print(f"pufferfish hook: {e}", file=sys.stderr)
    return 0
