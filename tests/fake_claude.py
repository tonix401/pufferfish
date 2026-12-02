#!/usr/bin/env python3
"""Stands in for `claude -p`: replays the recorded stream-json, or fails/waits as the prompt asks."""
import json
import sys
import time
from pathlib import Path

prompt = sys.stdin.read()
args = sys.argv[1:]
if "SLEEP" in prompt:
    print(json.dumps({"type": "system", "subtype": "init", "session_id": "fake-session", "model": "fake"}), flush=True)
    time.sleep(60)
    sys.exit(0)
for line in (Path(__file__).parent / "fixtures" / "claude_stream.jsonl").read_text().splitlines():
    d = json.loads(line)
    if d.get("type") == "system" and d.get("subtype") == "init":
        d["session_id"] = "fake-session"
    if d.get("type") == "result":
        d["result"] = f"args={' '.join(args)} | prompt={prompt[:60]}"
    print(json.dumps(d), flush=True)
