import pytest

from pufferfish import auth, db, errors, items, jobs, spaces
from pufferfish.auth import Agent

ALICE = Agent("alice", ["read", "write"])
BOB = Agent("bob", ["read", "write"])


class Clock:
    def __init__(self):
        from datetime import datetime, timezone
        self.t = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)

    def __call__(self):
        return self.t

    def advance(self, seconds):
        from datetime import timedelta
        self.t += timedelta(seconds=seconds)


@pytest.fixture
def clock(monkeypatch):
    c = Clock()
    monkeypatch.setattr(items, "utcnow", c)
    return c


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path / "pf.db")
    for a in (ALICE, BOB):
        auth.create_agent(c, a.name, scopes=a.scopes)
    spaces.create(c, ALICE, "jobs", type="list", item_type="job")
    yield c
    c.close()


def test_job_start_creates_a_leased_running_job(conn, clock):
    j = jobs.start(conn, BOB, "#jobs", "nightly-backup", command="restic backup /", host="mre", ttl_seconds=60)

    assert j["type"] == "job" and j["status"] == "in_progress"
    assert j["body"] == {"name": "nightly-backup", "command": "restic backup /", "host": "mre"}
    assert j["lease"] == {"owner": "bob", "until": "2026-12-01T12:01:00.000000+00:00"}
    assert j["stale"] is False


def test_heartbeat_renews_the_lease_and_records_progress(conn, clock):
    j = jobs.start(conn, BOB, "#jobs", "backup", ttl_seconds=60)
    clock.advance(45)

    h = jobs.heartbeat(conn, BOB, j["id"], progress=0.5, message="halfway", ttl_seconds=60)

    assert h["lease"]["until"] == "2026-12-01T12:01:45.000000+00:00"
    assert h["body"]["progress"] == 0.5 and h["body"]["message"] == "halfway"
    with pytest.raises(errors.Conflict):
        jobs.heartbeat(conn, ALICE, j["id"])


def test_finish_records_the_result_and_releases(conn, clock):
    j = jobs.start(conn, BOB, "#jobs", "backup")

    f = jobs.finish(conn, BOB, j["id"], status="failed", result={"exit_code": 3}, message="disk full")

    assert f["status"] == "failed" and f["lease"] is None and f["stale"] is False
    assert f["body"]["result"] == {"exit_code": 3} and f["body"]["message"] == "disk full"
    with pytest.raises(errors.Invalid, match="status"):
        jobs.finish(conn, BOB, jobs.start(conn, BOB, "#jobs", "x")["id"], status="open")


def test_job_without_heartbeat_becomes_stale(conn, clock):
    alive = jobs.start(conn, BOB, "#jobs", "alive", ttl_seconds=60)
    dead = jobs.start(conn, BOB, "#jobs", "dead", ttl_seconds=60)
    clock.advance(50)
    jobs.heartbeat(conn, BOB, alive["id"], ttl_seconds=60)
    clock.advance(30)

    assert items.get(conn, ALICE, dead["id"])["stale"] is True
    assert items.get(conn, ALICE, alive["id"])["stale"] is False
    assert [j["body"]["name"] for j in items.query(conn, ALICE, "#jobs", stale=True)] == ["dead"]


def test_stale_applies_to_any_abandoned_claim(conn, clock):
    spaces.create(conn, ALICE, "chores", type="todo_list")
    t = items.create(conn, ALICE, "#chores", {"title": "x"})
    items.claim(conn, BOB, t["id"], ttl_seconds=60)
    clock.advance(61)
    assert items.get(conn, ALICE, t["id"])["stale"] is True


def test_jobs_need_a_job_list(conn, clock):
    spaces.create(conn, ALICE, "chores", type="todo_list")
    with pytest.raises(errors.Invalid, match="job"):
        jobs.start(conn, BOB, "#chores", "x")


def test_job_start_and_finish_reach_the_feed_but_heartbeats_do_not(conn, clock):
    from pufferfish import feed

    start = conn.execute("SELECT max(seq) FROM events").fetchone()[0]
    j = jobs.start(conn, BOB, "#jobs", "backup")
    jobs.heartbeat(conn, BOB, j["id"], progress=0.5)
    jobs.finish(conn, BOB, j["id"])

    assert [e["action"] for e in feed.since(conn, ALICE, start)["events"]] == ["job.start", "job.finish"]
