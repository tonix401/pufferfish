"""`pufferfish job run`: wrap any command as a job, end to end against a real server."""

import json
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path

from pufferfish import auth, spaces
from pufferfish.auth import Agent

BIN = Path(sys.executable).with_name("pufferfish")


def run_job(hub, *cmd, ttl="10", key=None, extra=()):
    env = {**os.environ, "PUFFERFISH_KEY": key or hub["keys"]["alice"]}
    return subprocess.run(
        [BIN, "job", "run", "--url", hub["url"], "--space", "#jobs", "--name", "test-job", "--ttl", ttl,
         *extra, "--", *cmd],
        env=env, capture_output=True, text=True, timeout=60,
    )


def jobs_list(hub):
    rows = hub["conn"].execute(
        "SELECT i.status, i.body, i.lease_owner FROM items i JOIN spaces s ON s.id = i.space_id"
        " WHERE s.name = 'jobs' ORDER BY i.id"
    ).fetchall()
    return [(r["status"], json.loads(r["body"]), r["lease_owner"]) for r in rows]


def make_jobs_space(hub):
    spaces.create(hub["conn"], Agent("alice", ["read", "write"]), "jobs", type="list", item_type="job")


def test_successful_command_is_recorded_as_done(hub):
    make_jobs_space(hub)

    r = run_job(hub, sys.executable, "-c", "print('hello from the job')")

    assert r.returncode == 0, r.stderr
    assert "hello from the job" in r.stdout  # output is passed through
    [(status, body, lease)] = jobs_list(hub)
    assert status == "done" and lease is None
    assert body["name"] == "test-job" and body["result"]["exit_code"] == 0
    assert "hello from the job" in body["result"]["output_tail"]
    assert shlex.split(body["command"]) == [sys.executable, "-c", "print('hello from the job')"]


def test_failing_command_keeps_its_exit_code_and_is_marked_failed(hub):
    make_jobs_space(hub)

    r = run_job(hub, sys.executable, "-c", "import sys; print('boom', file=sys.stderr); sys.exit(3)")

    assert r.returncode == 3
    [(status, body, _)] = jobs_list(hub)
    assert status == "failed" and body["result"]["exit_code"] == 3 and "boom" in body["result"]["output_tail"]


def test_long_command_sends_heartbeats(hub):
    make_jobs_space(hub)
    t0 = time.monotonic()

    r = run_job(hub, sys.executable, "-c", "import time; time.sleep(4.2)", ttl="10")

    assert r.returncode == 0 and time.monotonic() - t0 >= 4
    beats = hub["conn"].execute("SELECT count(*) FROM events WHERE action = 'job.heartbeat'").fetchone()[0]
    assert beats >= 1


def test_missing_key_is_an_error_and_the_key_is_never_an_argument(hub):
    env = {k: v for k, v in os.environ.items() if k != "PUFFERFISH_KEY"}
    r = subprocess.run([BIN, "job", "run", "--url", hub["url"], "--space", "#jobs", "--name", "x", "--", "true"],
                       env=env, capture_output=True, text=True, timeout=30)
    help_text = subprocess.run([BIN, "job", "run", "--help"], capture_output=True, text=True).stdout

    assert r.returncode == 2 and "PUFFERFISH_KEY" in r.stderr
    assert "--key" not in help_text


def test_command_still_runs_when_the_server_is_unreachable(hub):
    env = {**os.environ, "PUFFERFISH_KEY": hub["keys"]["alice"]}
    r = subprocess.run(
        [BIN, "job", "run", "--url", "http://127.0.0.1:9/mcp", "--space", "#jobs", "--name", "x",
         "--", sys.executable, "-c", "print('ran anyway')"],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert r.returncode == 0 and "ran anyway" in r.stdout and "not recorded" in r.stderr
