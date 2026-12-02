"""The device runner: claims dashboard sessions for this device, runs them, streams events back.

    pufferfish runner --config ~/.config/pufferfish/runner.json      (key from $PUFFERFISH_KEY)

The config is the allowlist: the dashboard can only choose a device, a runtime and a profile defined here.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import ssl
import sys
from pathlib import Path
from typing import Any

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from . import adapters, hooks, watch

BEAT_SECONDS = 4   # also how fast a cancel or follow-up message reaches the agent
BATCH_SECONDS = 0.4
BATCH_MAX = 100


def log(msg: str) -> None:
    print(f"pufferfish runner: {msg}", file=sys.stderr, flush=True)


def load_config(path: str | Path) -> dict[str, Any]:
    cfg = json.loads(Path(path).expanduser().read_text())
    for need in ("url", "device", "profiles"):
        if need not in cfg:
            raise SystemExit(f"{path}: missing '{need}'")
    runtimes = set()
    for name, prof in cfg["profiles"].items():
        for rt in ("claude", "hermes"):
            if rt in prof:
                runtimes.add(rt)
    cfg["runtimes"] = sorted(runtimes)
    if not cfg["runtimes"]:
        raise SystemExit(f"{path}: no profile defines a 'claude' or 'hermes' section")
    cfg.setdefault("max_sessions", 2)
    return cfg


class Hub:
    """Calls pufferfish tools; raises on tool errors so callers decide what to do."""

    def __init__(self, client: Client):
        self.client = client

    async def call(self, tool: str, args: dict[str, Any]) -> dict[str, Any]:
        r = await self.client.call_tool(tool, args)
        if r.is_error:
            raise RuntimeError(f"{tool}: {' '.join(getattr(c, 'text', '') for c in r.content)}")
        return r.structured_content or {}


class SessionLink:
    """One running session: batches events to the server, heartbeats, and collects what the dashboard asks for."""

    def __init__(self, hub: Hub, sess: dict[str, Any], ttl: int = 90, mine: set[str] | None = None):
        self.hub, self.sess, self.ttl = hub, sess, ttl
        self.mine = mine if mine is not None else set()   # runtime session ids this runner started itself
        if sess.get("external_id"):
            self.mine.add(sess["external_id"])
        self.id: int = sess["id"]
        self.cancelled = asyncio.Event()
        self.messages: list[str] = []
        self._queue: list[dict[str, Any]] = []
        self._seq: dict[str, int] = {}   # ref -> server seq
        self._external: str | None = None
        self._wake = asyncio.Event()
        self._tasks: list[asyncio.Task[None]] = []

    def start(self) -> None:
        self._tasks = [asyncio.create_task(self._beat()), asyncio.create_task(self._pump())]

    def emit(self, events: list[dict[str, Any]], external_id: str | None = None) -> None:
        self._queue.extend(events)
        self._external = external_id or self._external
        if external_id:
            self.mine.add(external_id)
        self._wake.set()

    def take_messages(self) -> list[str]:
        msgs, self.messages = self.messages, []
        return msgs

    async def _beat(self) -> None:
        while True:
            await asyncio.sleep(BEAT_SECONDS)
            try:
                r = await self.hub.call("session_heartbeat", {"id": self.id, "ttl_seconds": self.ttl})
            except Exception as e:  # noqa: BLE001  (network trouble: keep going, the lease is generous)
                log(f"heartbeat for session {self.id} failed: {e}")
                continue
            self.messages.extend(m["text"] for m in r.get("messages", []))
            if r.get("cancel"):
                self.cancelled.set()

    async def _pump(self) -> None:
        while True:
            await self._wake.wait()
            await asyncio.sleep(BATCH_SECONDS)
            self._wake.clear()
            await self.flush()

    async def flush(self) -> None:
        while self._queue:
            n, refs = 0, set()
            for e in self._queue[:BATCH_MAX]:  # an event goes after its parent's batch, so parent_seq is known
                if e.get("parent_ref") in refs:
                    break
                if e.get("ref"):
                    refs.add(e["ref"])
                n += 1
            batch, self._queue = self._queue[:n], self._queue[n:]
            wire = []
            for e in batch:
                w = {"kind": e["kind"], "payload": e.get("payload") or {}}
                if e.get("agent"):
                    w["agent"] = e["agent"]
                if e.get("parent_ref") and e["parent_ref"] in self._seq:
                    w["parent_seq"] = self._seq[e["parent_ref"]]
                wire.append(w)
            try:
                r = await self.hub.call("session_events", {"id": self.id, "events": wire,
                                                           "external_id": self._external})
            except Exception as e:  # noqa: BLE001
                log(f"could not send {len(batch)} events of session {self.id}: {e}")
                continue
            for e, seq in zip(batch, r.get("seqs", [])):
                if e.get("ref"):
                    self._seq[e["ref"]] = seq

    async def close(self, status: str, result: dict[str, Any]) -> None:
        for t in self._tasks:
            t.cancel()
        for t in self._tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await t
        await self.flush()
        try:
            await self.hub.call("session_finish", {"id": self.id, "status": status, "result": result})
        except Exception as e:  # noqa: BLE001
            log(f"could not finish session {self.id}: {e}")


async def run_one(hub: Hub, cfg: dict[str, Any], sess: dict[str, Any], mine: set[str]) -> None:
    link = SessionLink(hub, sess, mine=mine)
    link.start()
    status, result = "failed", {"error": "runner error"}
    try:
        prof = cfg["profiles"].get(sess["profile"])
        if prof is None or sess["runtime"] not in prof:
            status, result = "failed", {"error": f"profile {sess['profile']} has no {sess['runtime']} section here"}
        else:
            status, result = await adapters.ADAPTERS[sess["runtime"]](cfg, prof, sess, link)
    except asyncio.CancelledError:
        status, result = "cancelled", {"error": "runner stopped"}
        raise
    except Exception as e:  # noqa: BLE001
        log(f"session {sess['id']} crashed: {e!r}")
        status, result = "failed", {"error": repr(e)[:500]}
    finally:
        await asyncio.shield(link.close("cancelled" if link.cancelled.is_set() and status == "done" else status, result))


async def serve(cfg: dict[str, Any], key: str, *, once: bool = False) -> int:
    verify: Any = ssl.create_default_context(cafile=cfg["cafile"]) if cfg.get("cafile") else True
    async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {key}"}, verify=verify, timeout=90) as http:
        async with Client(streamable_http_client(cfg["url"], http_client=http)) as client:
            hub = Hub(client)
            running: set[asyncio.Task[None]] = set()
            mine: set[str] = set()
            shipper = watch.Shipper(hub, cfg["device"], hooks.spool_dir())
            watcher = None
            if cfg.get("hermes_watch"):
                w = cfg["hermes_watch"]
                watcher = watch.HermesWatcher(hub, cfg["device"], Path(w.get("state_db", "~/.hermes/state.db")).expanduser(),
                                              w.get("sources", ["local", "cli"]), mine)

            async def mirror() -> None:
                while True:
                    for src in (shipper, watcher):
                        if src is None:
                            continue
                        try:
                            await src.ship()
                        except Exception as e:  # noqa: BLE001
                            log(f"mirroring failed: {e}")
                    await asyncio.sleep(2)

            mirror_task = asyncio.create_task(mirror())

            async def register() -> None:
                while True:
                    await asyncio.sleep(45)
                    try:
                        await hub.call("device_register", {"name": cfg["device"], "runtimes": cfg["runtimes"],
                                                           "profiles": sorted(cfg["profiles"])})
                    except Exception as e:  # noqa: BLE001
                        log(f"register failed: {e}")

            await hub.call("device_register", {"name": cfg["device"], "runtimes": cfg["runtimes"],
                                                "profiles": sorted(cfg["profiles"])})  # before the first claim
            reg = asyncio.create_task(register())
            log(f"device {cfg['device']} serving {', '.join(cfg['runtimes'])}; profiles: {', '.join(cfg['profiles'])}")
            try:
                while True:
                    if len(running) >= cfg["max_sessions"]:
                        await asyncio.wait(running, return_when=asyncio.FIRST_COMPLETED)
                        continue
                    try:
                        got = (await hub.call("session_claim", {"device": cfg["device"], "wait_seconds": 25,
                                                                "ttl_seconds": 90})).get("session")
                    except Exception as e:  # noqa: BLE001
                        log(f"claim failed: {e}")
                        await asyncio.sleep(5)
                        continue
                    if got:
                        log(f"session {got['id']}: {got['runtime']}/{got['profile']}")
                        t = asyncio.create_task(run_one(hub, cfg, got, mine))
                        running.add(t)
                        t.add_done_callback(running.discard)
                        if once:
                            await t
                            return 0
            finally:
                reg.cancel()
                mirror_task.cancel()
                for t in running:
                    t.cancel()


def main(args: Any) -> int:
    key = os.environ.get("PUFFERFISH_KEY")
    if not key:
        print("error: set PUFFERFISH_KEY to the runner's API key (never an argument)", file=sys.stderr)
        return 2
    cfg = load_config(args.config)
    try:
        return asyncio.run(serve(cfg, key, once=args.once))
    except KeyboardInterrupt:
        return 130
