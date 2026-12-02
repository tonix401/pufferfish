"""Process steps that branch (when), retry, record a result and wait for a human decision (approval)."""

import pytest

from pufferfish import auth, db, errors, items, processes, spaces
from pufferfish.auth import Agent

ALICE = Agent("alice", ["read", "write"])
TOM = Agent("tom", ["read", "write", "approve"])


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path / "pf.db")
    auth.create_agent(c, "alice", scopes=ALICE.scopes)
    auth.create_agent(c, "tom", scopes=TOM.scopes)
    yield c
    c.close()


def make(conn, steps, name="p"):
    spaces.create(conn, ALICE, name, type="process", definition={"steps": steps})
    return "#" + name


def step_status(conn, run_id):
    return {s["body"]["step"]: s for s in processes.status(conn, ALICE, run_id)["steps"]}


def finish(conn, run_id, step, **kw):
    return processes.advance(conn, ALICE, run_id, step, **kw)


# ---------------------------------------------------------------- when

def test_a_false_condition_skips_the_step_and_unblocks_what_follows(conn):
    sp = make(conn, [
        {"id": "build", "title": "build"},
        {"id": "deploy", "title": "deploy", "needs": ["build"], "when": {"input": "env", "equals": "prod"}},
        {"id": "notify", "title": "notify", "needs": ["deploy"]},
    ])
    run = processes.start(conn, ALICE, sp, "r", inputs={"env": "test"})["run"]["id"]
    finish(conn, run, "build")
    st = step_status(conn, run)
    assert st["deploy"]["status"] == "done" and st["deploy"]["body"]["skipped"] is True
    assert st["notify"]["status"] == "open"


def test_a_true_condition_opens_the_step(conn):
    sp = make(conn, [
        {"id": "a", "title": "a"},
        {"id": "b", "title": "b", "needs": ["a"], "when": {"input": "env", "in": ["prod", "stage"]}},
    ])
    run = processes.start(conn, ALICE, sp, "r", inputs={"env": "stage"})["run"]["id"]
    finish(conn, run, "a")
    assert step_status(conn, run)["b"]["status"] == "open"


def test_branch_on_the_result_of_an_earlier_step(conn):
    sp = make(conn, [
        {"id": "check", "title": "check"},
        {"id": "fix", "title": "fix", "needs": ["check"], "when": {"step": "check", "equals": "broken"}},
        {"id": "ok", "title": "all fine", "needs": ["check"], "when": {"not": {"step": "check", "equals": "broken"}}},
    ])
    run = processes.start(conn, ALICE, sp, "r")["run"]["id"]
    finish(conn, run, "check", result="broken")
    st = step_status(conn, run)
    assert st["fix"]["status"] == "open" and st["ok"]["body"].get("skipped") is True


def test_conditions_combine_and_skipped_steps_show_as_result_skipped(conn):
    sp = make(conn, [
        {"id": "a", "title": "a"},
        {"id": "b", "title": "b", "needs": ["a"], "when": {"input": "x", "equals": 1}},
        {"id": "c", "title": "c", "needs": ["b"], "when": {"any": [{"step": "b", "equals": "skipped"}, {"input": "y", "exists": True}]}},
    ])
    run = processes.start(conn, ALICE, sp, "r", inputs={"x": 2})["run"]["id"]
    finish(conn, run, "a")
    assert step_status(conn, run)["c"]["status"] == "open"
    assert processes.status(conn, ALICE, run)["run"]["status"] == "in_progress"


def test_a_run_whose_remaining_steps_are_all_skipped_is_done(conn):
    sp = make(conn, [{"id": "a", "title": "a"}, {"id": "b", "title": "b", "needs": ["a"], "when": {"input": "go", "equals": True}}])
    run = processes.start(conn, ALICE, sp, "r", inputs={"go": False})["run"]["id"]
    assert finish(conn, run, "a")["run"]["status"] == "done"


@pytest.mark.parametrize("when,msg", [
    ({"input": "x"}, "one of input/step"),
    ({"input": "x", "equals": 1, "in": [1]}, "one of input/step"),
    ({"step": "nope", "equals": 1}, "unknown step"),
    ({"all": []}, "non-empty"),
    ({"input": "x", "in": 3}, "takes a list"),
    ({"input": "x", "equals": 1, "field": "result"}, "belongs to step"),
])
def test_bad_conditions_are_refused(conn, when, msg):
    with pytest.raises(errors.Invalid, match=msg):
        spaces.create(conn, ALICE, "bad", type="process",
                      definition={"steps": [{"id": "a", "title": "a"}, {"id": "b", "title": "b", "needs": ["a"], "when": when}]})


def test_a_condition_must_only_read_steps_the_step_waits_for(conn):
    with pytest.raises(errors.Invalid, match="does not wait for"):
        spaces.create(conn, ALICE, "bad", type="process", definition={"steps": [
            {"id": "a", "title": "a"}, {"id": "b", "title": "b"},
            {"id": "c", "title": "c", "needs": ["a"], "when": {"step": "b", "equals": "x"}}]})


# ---------------------------------------------------------------- retries

def test_a_failed_step_is_reopened_until_its_retries_are_used(conn):
    sp = make(conn, [{"id": "flaky", "title": "flaky", "retries": 2}])
    run = processes.start(conn, ALICE, sp, "r")["run"]["id"]
    for attempt in (1, 2):
        out = finish(conn, run, "flaky", status="failed", note=f"boom {attempt}")
        s = step_status(conn, run)["flaky"]
        assert s["status"] == "open" and s["body"]["retried"] == attempt and s["body"]["last_error"] == f"boom {attempt}"
        assert out["run"]["status"] == "open"
    assert finish(conn, run, "flaky", status="failed", note="boom 3")["run"]["status"] == "failed"


def test_a_retried_step_can_still_succeed(conn):
    sp = make(conn, [{"id": "a", "title": "a", "retries": 1}, {"id": "b", "title": "b", "needs": ["a"]}])
    run = processes.start(conn, ALICE, sp, "r")["run"]["id"]
    finish(conn, run, "a", status="failed")
    finish(conn, run, "a")
    assert step_status(conn, run)["b"]["status"] == "open"


# ---------------------------------------------------------------- approval

APPROVAL = [
    {"id": "draft", "title": "draft"},
    {"id": "ok", "title": "Publish?", "needs": ["draft"], "approval": True, "description": "Send the weekly report"},
    {"id": "send", "title": "send", "needs": ["ok"]},
]


def test_an_approval_step_opens_but_cannot_be_worked_by_agents(conn):
    sp = make(conn, APPROVAL)
    run = processes.start(conn, ALICE, sp, "weekly")["run"]["id"]
    finish(conn, run, "draft")
    step = step_status(conn, run)["ok"]
    assert step["status"] == "open"
    with pytest.raises(errors.Invalid, match="human decision"):
        items.claim(conn, ALICE, step["id"])
    with pytest.raises(errors.Invalid, match="human decision"):
        finish(conn, run, "ok")
    with pytest.raises(errors.Invalid, match="human decision"):
        items.update(conn, ALICE, step["id"], expected_version=step["version"], status="done")


def test_pending_lists_what_waits_for_a_human(conn):
    sp = make(conn, APPROVAL)
    run = processes.start(conn, ALICE, sp, "weekly", inputs={"week": 49})["run"]["id"]
    assert processes.pending(conn, ALICE) == []
    finish(conn, run, "draft")
    (p,) = processes.pending(conn, ALICE)
    assert (p["run"], p["step"], p["run_title"], p["inputs"], p["description"]) == (run, "ok", "weekly", {"week": 49}, "Send the weekly report")


def test_approving_continues_the_run(conn):
    sp = make(conn, APPROVAL)
    run = processes.start(conn, ALICE, sp, "weekly")["run"]["id"]
    finish(conn, run, "draft")
    out = processes.decide(conn, TOM, run, "ok", "approve", comment="looks good")
    s = {x["body"]["step"]: x for x in out["steps"]}
    assert s["ok"]["status"] == "done" and s["ok"]["body"]["result"] == "approved" and s["ok"]["body"]["decided_by"] == "tom"
    assert s["send"]["status"] == "open"
    assert processes.pending(conn, ALICE) == []


def test_rejecting_fails_the_run_by_default(conn):
    sp = make(conn, APPROVAL)
    run = processes.start(conn, ALICE, sp, "weekly")["run"]["id"]
    finish(conn, run, "draft")
    assert processes.decide(conn, TOM, run, "ok", "reject")["run"]["status"] == "failed"


def test_a_rejection_can_be_a_branch(conn):
    sp = make(conn, [
        {"id": "ok", "title": "Publish?", "approval": True, "on_reject": "continue"},
        {"id": "send", "title": "send", "needs": ["ok"], "when": {"step": "ok", "equals": "approved"}},
        {"id": "archive", "title": "archive", "needs": ["ok"], "when": {"step": "ok", "equals": "rejected"}},
    ])
    run = processes.start(conn, ALICE, sp, "r")["run"]["id"]
    out = processes.decide(conn, TOM, run, "ok", "reject")
    s = {x["body"]["step"]: x["status"] for x in out["steps"]}
    assert s == {"ok": "done", "send": "done", "archive": "open"} and out["run"]["status"] == "in_progress"


def test_only_an_open_approval_step_can_be_decided(conn):
    sp = make(conn, APPROVAL)
    run = processes.start(conn, ALICE, sp, "weekly")["run"]["id"]
    with pytest.raises(errors.Invalid, match="blocked"):
        processes.decide(conn, TOM, run, "ok", "approve")
    finish(conn, run, "draft")
    with pytest.raises(errors.Invalid, match="not an approval step"):
        processes.decide(conn, TOM, run, "draft", "approve")
    with pytest.raises(errors.Invalid, match="approve or reject"):
        processes.decide(conn, TOM, run, "ok", "maybe")
    processes.decide(conn, TOM, run, "ok", "approve")
    with pytest.raises(errors.Invalid, match="done"):
        processes.decide(conn, TOM, run, "ok", "approve")


def test_an_approval_step_takes_no_assignee_or_retries(conn):
    with pytest.raises(errors.Invalid, match="decided by a human"):
        make(conn, [{"id": "a", "title": "a", "approval": True, "retries": 1}], "bad")
    with pytest.raises(errors.Invalid, match="on_reject"):
        make(conn, [{"id": "a", "title": "a", "on_reject": "continue"}], "bad2")
