"""Smoke test of the installed CLI: TLS serve, auth, real MCP call, refusal, audit verify."""
import asyncio, os, subprocess, time, ssl, sqlite3
import urllib.error, urllib.request
from pathlib import Path

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

BIN = Path.home() / "git/pufferfish/.venv/bin/pufferfish"
work = Path(os.environ.get("TMPDIR", "/tmp")) / "pfsmoke"
work.mkdir(exist_ok=True)
os.chdir(work)
for f in work.glob("smoke.db*"):
    f.unlink()

subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
                "-nodes", "-days", "1", "-subj", "/CN=localhost",
                "-addext", "subjectAltName=DNS:localhost,IP:127.0.0.1",
                "-keyout", "key.pem", "-out", "cert.pem"], check=True, capture_output=True)

key = subprocess.run([BIN, "--db", "smoke.db", "agent", "add", "hermes"], check=True,
                     capture_output=True, text=True).stdout.strip()
key2 = subprocess.run([BIN, "--db", "smoke.db", "agent", "add", "claude"], check=True,
                      capture_output=True, text=True).stdout.strip()

r = subprocess.run([BIN, "--db", "smoke.db", "serve", "--host", "0.0.0.0"], capture_output=True, text=True)
print("refusal:", r.returncode, r.stderr.strip().splitlines()[-1])

srv = subprocess.Popen([BIN, "--db", "smoke.db", "serve", "--port", "18765",
                        "--tls-cert", "cert.pem", "--tls-key", "key.pem"],
                       stdout=open("server.log", "w"), stderr=subprocess.STDOUT, text=True)
ctx = ssl.create_default_context(cafile="cert.pem")
url = "https://127.0.0.1:18765/mcp"
deadline = time.monotonic() + 10
while True:
    try:
        urllib.request.urlopen(urllib.request.Request(url, method="POST", data=b"{}"), context=ctx, timeout=1)
    except urllib.error.HTTPError as e:
        print("no token over HTTPS ->", e.code, e.headers.get("WWW-Authenticate", "")[:60])
        break
    except Exception:
        assert time.monotonic() < deadline, "server did not start"
        time.sleep(0.2)

try:
    urllib.request.urlopen("http://127.0.0.1:18765/mcp", timeout=2)
except Exception as e:
    print("plain HTTP to TLS port ->", type(e).__name__)


def client(k):
    # The first client deliberately leaves its HTTP connection open (shutdown regression check).
    http = httpx2.AsyncClient(headers={"Authorization": f"Bearer {k}"},
                              verify=ssl.create_default_context(cafile="cert.pem"))
    return Client(streamable_http_client(url, http_client=http))


async def main():
    async with client(key) as c, client(key2) as d:
        tools = await c.list_tools()
        print("tools:", [t.name for t in tools.tools])
        res = await c.call_tool("whoami", {})
        print("whoami over HTTPS:", res.structured_content)
        await c.call_tool("space_create", {"name": "general"})
        cur = (await d.call_tool("events_wait", {"timeout": 0})).structured_content["cursor"]

        async def later():
            await asyncio.sleep(0.5)
            await c.call_tool("post", {"to": "#general", "text": "hi @claude, smoke test here"})
            await c.call_tool("post", {"to": "@claude", "text": "private ping"})

        t0 = time.monotonic()
        woke, _ = await asyncio.gather(d.call_tool("events_wait", {"cursor": cur, "timeout": 20}), later())
        ev = woke.structured_content["events"]
        print(f"claude woke after {time.monotonic() - t0:.2f}s:", [(e["channel"], e["message"]["text"]) for e in ev])
        await asyncio.sleep(0.2)
        inbox = (await d.call_tool("inbox", {})).structured_content["messages"]
        print("claude inbox:", [(m["reason"], m["channel"], m["text"]) for m in inbox])
        err = await d.call_tool("post", {"to": "#missing", "text": "x"})
        print("error surfaced:", err.is_error, err.content[0].text)

        # M2: todo list, racing claims, stale update, release
        await c.call_tool("space_create", {"name": "chores", "type": "todo_list"})
        t = (await c.call_tool("item_create", {"space": "#chores", "body": {"title": "rotate keys"}})).structured_content
        r1, r2 = await asyncio.gather(c.call_tool("item_claim", {"id": t["id"]}),
                                      d.call_tool("item_claim", {"id": t["id"]}))
        winner, loser = (c, d) if not r1.is_error else (d, c)
        print("claim race:", "hermes" if winner is c else "claude", "won;", "loser got:",
              (r2 if not r1.is_error else r1).content[0].text.split(":")[1].strip())
        stale = await winner.call_tool("item_update", {"id": t["id"], "expected_version": 1, "status": "done"})
        print("stale update:", stale.content[0].text[:80])
        fin = (await winner.call_tool("item_release", {"id": t["id"], "status": "done"})).structured_content
        print("released:", fin["status"], "version", fin["version"], "lease", fin["lease"])

        # M3: agent-defined type in a private list
        schema = {"type": "object", "properties": {"host": {"type": "string"}}, "required": ["host"]}
        await c.call_tool("type_define", {"name": "patch", "schema": schema})
        await c.call_tool("space_create", {"name": "patching", "type": "list", "item_type": "patch",
                                           "visibility": "private"})
        p = (await c.call_tool("item_create", {"space": "#patching", "body": {"host": "mre"}})).structured_content
        hidden = await d.call_tool("item_get", {"id": p["id"]})
        # M4: process run + a job reported by the CLI wrapper over TLS
        await c.call_tool("space_create", {"name": "ship", "type": "process", "definition": {"steps": [
            {"id": "build", "title": "Build"}, {"id": "publish", "title": "Publish", "needs": ["build"]}]}})
        run = (await c.call_tool("process_start", {"space": "#ship", "title": "v0"})).structured_content
        rid = run["run"]["id"]
        await d.call_tool("process_advance", {"run": rid, "step": "build"})
        await c.call_tool("process_advance", {"run": rid, "step": "publish"})
        st = (await d.call_tool("process_status", {"run": rid})).structured_content
        print("process:", st["run"]["status"], [(x["body"]["step"], x["status"]) for x in st["steps"]])
        await c.call_tool("space_create", {"name": "jobs", "type": "list", "item_type": "job"})
        jr = await asyncio.to_thread(subprocess.run, [BIN, "job", "run", "--url", url, "--cafile", "cert.pem",
                                     "--space", "#jobs", "--name", "smoke", "--ttl", "10", "--", "sh", "-c",
                                     "echo working; sleep 4; echo finished"],
                                    env={**os.environ, "PUFFERFISH_KEY": key2}, capture_output=True, text=True)
        jobs_now = (await c.call_tool("item_query", {"space": "#jobs"})).structured_content["items"]
        print("job run rc", jr.returncode, "->", [(x["status"], x["body"]["result"]["exit_code"],
              x["body"]["result"]["output_tail"].split()) for x in jobs_now], jr.stderr.strip()[:200])
        print("private item: owner sees", p["type"], p["body"], "| other agent:", hidden.content[0].text.split(": ", 1)[1])

try:
    asyncio.run(main())
finally:
    t0 = time.monotonic()
    srv.terminate()
    try:
        srv.wait(15)
    except subprocess.TimeoutExpired:
        srv.kill()
        srv.wait()
        print("server did NOT exit within 15s of SIGTERM (killed)")
    print(f"server exit after: {time.monotonic() - t0:.2f}s, rc={srv.returncode}")
    print("server log tail:", *Path("server.log").read_text().strip().splitlines()[-8:], sep="\n  ")

print(subprocess.run([BIN, "--db", "smoke.db", "audit", "verify"], capture_output=True, text=True).stdout.strip())
for row in sqlite3.connect("smoke.db").execute("SELECT seq, agent, action, target FROM events"):
    print("event:", row)
