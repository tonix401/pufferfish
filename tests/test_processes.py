import pytest

from pufferfish import auth, db, errors, items, processes, spaces
from pufferfish.auth import Agent

ALICE = Agent("alice", ["read", "write"])
BOB = Agent("bob", ["read", "write"])

RELEASE = {
    "steps": [
        {"id": "build", "title": "Build artifacts"},
        {"id": "test", "title": "Run tests", "needs": ["build"]},
        {"id": "docs", "title": "Build docs", "needs": ["build"]},
        {"id": "ship", "title": "Publish", "needs": ["test", "docs"], "assignee": "alice"},
    ]
}


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path / "pf.db")
    for a in (ALICE, BOB):
        auth.create_agent(c, a.name, scopes=a.scopes)
    yield c
    c.close()


@pytest.fixture
def release(conn):
    spaces.create(conn, ALICE, "release", type="process", definition=RELEASE)
    return "#release"


def steps_by_id(run):
    return {s["body"]["step"]: s for s in run["steps"]}


# --- definitions ------------------------------------------------------------

@pytest.mark.parametrize("definition, match", [
    ({"steps": []}, "step"),
    ({"steps": [{"id": "a", "title": "A"}, {"id": "a", "title": "again"}]}, "duplicate"),
    ({"steps": [{"id": "a", "title": "A", "needs": ["zzz"]}]}, "unknown"),
    ({"steps": [{"id": "a", "title": "A", "needs": ["b"]}, {"id": "b", "title": "B", "needs": ["a"]}]}, "cycle"),
    ({"steps": [{"id": "Bad Id", "title": "x"}]}, "id"),
    ({"steps": [{"id": "a", "title": "A", "assignee": "nobody"}]}, "nobody"),
    ({"steps": [{"id": "a"}]}, "title"),
])
def test_invalid_definitions_are_rejected(conn, definition, match):
    with pytest.raises((errors.Invalid, errors.NotFound), match=match):
        spaces.create(conn, ALICE, "p", type="process", definition=definition)


def test_definition_is_only_for_process_spaces(conn):
    with pytest.raises(errors.Invalid, match="definition"):
        spaces.create(conn, ALICE, "p", type="process")
    with pytest.raises(errors.Invalid, match="definition"):
        spaces.create(conn, ALICE, "b", type="board", definition=RELEASE)


# --- starting runs ----------------------------------------------------------

def test_start_creates_a_run_with_steps_blocked_until_their_needs_are_done(conn, release):
    run = processes.start(conn, BOB, release, "v1.2", inputs={"tag": "v1.2"})

    s = steps_by_id(run)
    assert run["run"]["type"] == "process_run" and run["run"]["status"] == "open"
    assert run["run"]["body"] == {"title": "v1.2", "inputs": {"tag": "v1.2"}}
    assert {k: v["status"] for k, v in s.items()} == {
        "build": "open", "test": "blocked", "docs": "blocked", "ship": "blocked",
    }
    assert s["ship"]["assignee"] == "alice" and s["ship"]["body"]["needs"] == ["test", "docs"]
    assert all(st["type"] == "process_step" for st in run["steps"])


def test_items_cannot_be_created_in_a_process_space_directly(conn, release):
    with pytest.raises(errors.Invalid, match="process_start"):
        items.create(conn, ALICE, release, {"title": "x"})


def test_status_shows_run_and_steps(conn, release):
    run = processes.start(conn, BOB, release, "v1.2")
    again = processes.status(conn, ALICE, run["run"]["id"])
    assert again == run


def test_start_is_idempotent_with_a_key(conn, release):
    a = processes.start(conn, BOB, release, "v1.2", idem_key="rel-1.2")
    b = processes.start(conn, BOB, release, "v1.2", idem_key="rel-1.2")
    assert a == b
    assert len(items.query(conn, BOB, release)) == 5  # 1 run + 4 steps


# --- engine -----------------------------------------------------------------

def finish(conn, agent, run, step, status="done"):
    sid = steps_by_id(processes.status(conn, agent, run["run"]["id"]))[step]["id"]
    items.claim(conn, agent, sid)
    items.release(conn, agent, sid, status=status)


def statuses(conn, run):
    r = processes.status(conn, ALICE, run["run"]["id"])
    return r["run"]["status"], {k: v["status"] for k, v in steps_by_id(r).items()}


def test_finishing_steps_unblocks_dependents_and_completes_the_run(conn, release):
    run = processes.start(conn, BOB, release, "v1")

    finish(conn, BOB, run, "build")
    assert statuses(conn, run) == ("in_progress", {"build": "done", "test": "open", "docs": "open", "ship": "blocked"})

    finish(conn, BOB, run, "test")
    assert statuses(conn, run)[1]["ship"] == "blocked"  # still waiting for docs

    finish(conn, BOB, run, "docs")
    assert statuses(conn, run)[1]["ship"] == "open"

    finish(conn, ALICE, run, "ship")
    assert statuses(conn, run) == ("done", {"build": "done", "test": "done", "docs": "done", "ship": "done"})


def test_claiming_the_first_step_starts_the_run(conn, release):
    run = processes.start(conn, BOB, release, "v1")
    items.claim(conn, BOB, steps_by_id(run)["build"]["id"])
    assert statuses(conn, run)[0] == "in_progress"


def test_blocked_steps_cannot_be_claimed_or_forced_open(conn, release):
    run = processes.start(conn, BOB, release, "v1")
    test_step = steps_by_id(run)["test"]

    with pytest.raises(errors.Invalid, match="blocked"):
        items.claim(conn, BOB, test_step["id"])
    with pytest.raises(errors.Invalid, match="blocked"):
        items.update(conn, BOB, test_step["id"], expected_version=1, status="open")


def test_agents_cannot_block_steps_or_rewrite_their_definition(conn, release):
    run = processes.start(conn, BOB, release, "v1")
    build = steps_by_id(run)["build"]

    with pytest.raises(errors.Invalid, match="blocked"):
        items.update(conn, BOB, build["id"], expected_version=1, status="blocked")
    with pytest.raises(errors.Invalid, match="needs"):
        items.update(conn, BOB, build["id"], expected_version=1, body={"needs": []})
    assert items.update(conn, BOB, build["id"], expected_version=1, body={"note": "cache warm"})["body"]["note"] == "cache warm"


def test_a_failed_step_fails_the_run_and_keeps_dependents_blocked(conn, release):
    run = processes.start(conn, BOB, release, "v1")
    finish(conn, BOB, run, "build", status="failed")
    assert statuses(conn, run) == ("failed", {"build": "failed", "test": "blocked", "docs": "blocked", "ship": "blocked"})


def test_advance_finishes_a_step_with_or_without_a_lease(conn, release):
    run = processes.start(conn, BOB, release, "v1")
    s = steps_by_id(run)

    processes.advance(conn, BOB, run["run"]["id"], "build", note="built in 3m")
    items.claim(conn, ALICE, s["test"]["id"])
    with pytest.raises(errors.Conflict, match="leased by alice"):
        processes.advance(conn, BOB, run["run"]["id"], "test")
    processes.advance(conn, ALICE, run["run"]["id"], "test")

    r = steps_by_id(processes.status(conn, BOB, run["run"]["id"]))
    assert r["build"]["status"] == "done" and r["build"]["body"]["note"] == "built in 3m"
    assert r["test"]["status"] == "done" and r["test"]["lease"] is None
    with pytest.raises(errors.NotFound, match="step"):
        processes.advance(conn, BOB, run["run"]["id"], "nope")


def test_runs_are_managed_by_the_engine_and_can_be_cancelled(conn, release):
    run = processes.start(conn, BOB, release, "v1")
    with pytest.raises(errors.Invalid, match="process_cancel"):
        items.update(conn, BOB, run["run"]["id"], expected_version=1, status="done")
    with pytest.raises(errors.Invalid, match="process_cancel"):
        items.claim(conn, BOB, run["run"]["id"])

    finish(conn, BOB, run, "build")
    processes.cancel(conn, BOB, run["run"]["id"])

    assert statuses(conn, run) == ("cancelled", {"build": "done", "test": "cancelled", "docs": "cancelled",
                                                 "ship": "cancelled"})


def test_engine_changes_appear_in_the_feed(conn, release):
    from pufferfish import feed

    run = processes.start(conn, BOB, release, "v1")
    start = conn.execute("SELECT max(seq) FROM events").fetchone()[0]
    finish(conn, BOB, run, "build")

    ev = [(e["item"]["type"], e["item"]["body"].get("step"), e["item"]["status"], e["action"])
          for e in feed.since(conn, ALICE, start)["events"]]
    assert ("process_step", "test", "open", "item.update") in ev
    assert ("process_run", None, "in_progress", "item.update") in ev


def test_process_start_appears_in_the_feed(conn, release):
    from pufferfish import feed

    start = conn.execute("SELECT max(seq) FROM events").fetchone()[0]
    run = processes.start(conn, BOB, release, "v1")
    ev = feed.since(conn, ALICE, start)["events"]
    assert [(e["action"], e["item"]["id"]) for e in ev] == [("process.start", run["run"]["id"])]
