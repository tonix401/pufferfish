"""Turn a runtime's own output into pufferfish session events. Pure functions, tested against recorded streams.

An event is {"kind", "payload", "agent"?, "ref"?, "parent_ref"?}. `ref` names the event (a tool call id) and
`parent_ref` says which earlier event it belongs under; the sender turns those into server seq numbers.
"""

from __future__ import annotations

from typing import Any


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    return ""


class ClaudeStream:
    """`claude -p --output-format stream-json --verbose`: one JSON object per line."""

    def __init__(self) -> None:
        self.external_id: str | None = None
        self.model: str | None = None
        self.result: dict[str, Any] | None = None
        self._label: dict[str, str] = {}      # Agent tool_use id -> readable name of that subagent

    def feed(self, d: dict[str, Any]) -> list[dict[str, Any]]:
        t, st = d.get("type"), d.get("subtype")
        parent = d.get("parent_tool_use_id")
        agent = self._label.get(parent) if parent else None
        out: list[dict[str, Any]] = []
        if t == "system":
            if st == "init":
                self.external_id, self.model = d.get("session_id"), d.get("model")
                out.append({"kind": "status", "payload": {"status": "started", "model": self.model,
                                                          "session": self.external_id, "cwd": d.get("cwd")}})
            elif st == "task_started":
                label = d.get("description") or d.get("subagent_type") or "subagent"
                self._label[d.get("tool_use_id", "")] = label
                out.append({"kind": "subagent_start", "agent": label, "parent_ref": d.get("tool_use_id"),
                            "ref": "task:" + str(d.get("task_id")),
                            "payload": {"type": d.get("subagent_type"), "description": d.get("description"),
                                        "prompt": d.get("prompt")}})
            elif st == "task_notification":
                out.append({"kind": "subagent_end", "agent": self._label.get(d.get("tool_use_id", "")),
                            "parent_ref": d.get("tool_use_id"),
                            "payload": {"status": d.get("status"), "summary": d.get("summary")}})
        elif t == "assistant":
            for b in (d.get("message") or {}).get("content") or []:
                if not isinstance(b, dict):
                    continue
                if b.get("type") == "text" and b.get("text", "").strip():
                    out.append({"kind": "assistant_message", "agent": agent, "parent_ref": parent,
                                "payload": {"text": b["text"]}})
                elif b.get("type") == "thinking" and b.get("thinking", "").strip():
                    out.append({"kind": "thinking", "agent": agent, "parent_ref": parent,
                                "payload": {"text": b["thinking"]}})
                elif b.get("type") == "tool_use":
                    out.append({"kind": "tool_call", "agent": agent, "ref": b.get("id"), "parent_ref": parent,
                                "payload": {"name": b.get("name"), "input": b.get("input")}})
        elif t == "user":
            for b in (d.get("message") or {}).get("content") or []:
                if isinstance(b, dict) and b.get("type") == "tool_result":
                    out.append({"kind": "tool_result", "agent": agent, "parent_ref": b.get("tool_use_id"),
                                "payload": {"text": _text(b.get("content")), "is_error": bool(b.get("is_error"))}})
        elif t == "result":
            self.result = d
        return out

    def outcome(self) -> tuple[str, dict[str, Any]]:
        """(status, result) once the process has ended."""
        r = self.result
        if r is None:
            return "failed", {"error": "claude ended without a result"}
        info = {k: r[k] for k in ("total_cost_usd", "duration_ms", "num_turns", "stop_reason") if k in r}
        if r.get("is_error") or r.get("subtype") not in (None, "success"):
            info["error"] = str(r.get("result") or r.get("subtype"))[:500]
            return "failed", info
        return "done", info


class HermesStream:
    """`hermes chat -q ... --format stream-json`: system/text/tool_use/tool_result/result lines."""

    def __init__(self) -> None:
        self.external_id: str | None = None
        self.result: dict[str, Any] | None = None
        self._text: list[str] = []

    def _flush(self) -> list[dict[str, Any]]:
        if not self._text:
            return []
        text, self._text = "".join(self._text), []
        return [{"kind": "assistant_message", "payload": {"text": text}}] if text.strip() else []

    def feed(self, d: dict[str, Any]) -> list[dict[str, Any]]:
        t = d.get("type")
        if t == "text":
            self._text.append(d.get("text") or "")
            return []
        out = self._flush()
        if t == "system" and d.get("subtype") == "init":
            self.external_id = d.get("session_id") or self.external_id
            out.append({"kind": "status", "payload": {"status": "started", "model": d.get("model"),
                                                      "session": d.get("session_id")}})
        elif t == "tool_use":
            out.append({"kind": "tool_call", "ref": d.get("tool_call_id"),
                        "payload": {"name": d.get("name"), "input": d.get("input"), "preview": d.get("preview")}})
        elif t == "tool_result":
            out.append({"kind": "tool_result", "parent_ref": d.get("tool_call_id"),
                        "payload": {"text": str(d.get("output") or ""), "is_error": bool(d.get("is_error")),
                                    "duration_ms": d.get("duration_ms")}})
        elif t == "result":
            self.result = d
            self.external_id = d.get("session_id") or self.external_id
        return out

    def finish(self) -> list[dict[str, Any]]:
        return self._flush()

    def outcome(self) -> tuple[str, dict[str, Any]]:
        r = self.result
        if r is None:
            return "failed", {"error": "hermes ended without a result"}
        info = {k: r[k] for k in ("tokens", "exit_code") if k in r}
        if r.get("error") or r.get("exit_code") not in (None, 0):
            info["error"] = str(r.get("error") or f"exit code {r.get('exit_code')}")[:500]
            return "failed", info
        return "done", info


def hermes_child_events(rows: list[dict[str, Any]], child: str, label: str) -> list[dict[str, Any]]:
    """Events for the messages of a Hermes subagent session (state.db `messages` rows, oldest first)."""
    import json

    out: list[dict[str, Any]] = []
    for m in rows:
        if m["role"] == "assistant":
            if m.get("content"):
                out.append({"kind": "assistant_message", "agent": label, "parent_ref": "sub:" + child,
                            "payload": {"text": m["content"]}})
            for c in json.loads(m["tool_calls"] or "[]"):
                fn = c.get("function") or {}
                out.append({"kind": "tool_call", "agent": label, "ref": c.get("id"), "parent_ref": "sub:" + child,
                            "payload": {"name": fn.get("name"), "input": fn.get("arguments")}})
        elif m["role"] == "tool":
            out.append({"kind": "tool_result", "agent": label, "parent_ref": m.get("tool_call_id"),
                        "payload": {"text": m.get("content") or "", "is_error": False}})
    return out
