"""Item history as reverse deltas: exact round trips, keyframes, restore, and rows written before deltas existed."""

import json
import random
import zlib

import pytest

from pufferfish import auth, db, items, notes, revisions, spaces
from pufferfish.auth import Agent

ALICE = Agent("alice", ["read", "write"])


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path / "pf.db")
    auth.create_agent(c, ALICE.name, scopes=ALICE.scopes)
    spaces.create(c, ALICE, "kb", type="note_list")
    yield c
    c.close()


def rewrite(conn, path, content, version):
    return notes.write(conn, ALICE, "#kb", path, content, expected_version=version)


def lines(rng, n):
    words = ["alpha", "beta", "gamma", "delta", "Ünïcode ✓", "quote \" and \\ slash", "tab\there", "日本語"]
    return [" ".join(rng.choice(words) for _ in range(rng.randint(1, 8))) for _ in range(n)]


def test_delta_round_trip_is_exact_for_random_edits():
    rng = random.Random(7)
    for _ in range(200):
        old = json.dumps({"content": "\n".join(lines(rng, rng.randint(0, 40))), "n": rng.random()}, ensure_ascii=False)
        new_lines = old.split("\\n")
        for _ in range(rng.randint(0, 5)):  # a few edits
            i = rng.randrange(len(new_lines) + 1)
            new_lines.insert(i, rng.choice(["x", "y y", "ü", ""]))
            if new_lines and rng.random() < 0.4:
                new_lines.pop(rng.randrange(len(new_lines)))
        new = "\\n".join(new_lines)
        delta = revisions.make_delta(new, old)
        assert delta is not None
        assert revisions.apply_delta(new, delta) == old


def test_unchanged_text_makes_a_tiny_delta():
    text = json.dumps({"content": "\\n".join(f"line {i}" for i in range(2000))})
    delta = revisions.make_delta(text, text)
    assert delta is not None and len(delta) < 100


def test_every_version_of_a_long_history_is_rebuilt_exactly(conn):
    rng = random.Random(1)
    content = "\n".join(lines(rng, 60))
    made = notes.write(conn, ALICE, "#kb", "a.md", content)
    seen = {1: content}
    for v in range(2, 80):  # crosses two keyframes (every 32 versions)
        parts = content.split("\n")
        parts.insert(rng.randrange(len(parts) + 1), f"edit {v}")
        if rng.random() < 0.3:
            parts.pop(rng.randrange(len(parts)))
        content = "\n".join(parts)
        rewrite(conn, "a.md", content, v - 1)
        seen[v] = content
    item_id = made["id"]
    hist = items.revisions(conn, ALICE, item_id)
    assert [h["version"] for h in hist] == list(range(79, 0, -1))
    for h in hist:
        assert h["body"]["content"] == seen[h["version"]]
    kinds = revisions.stats(conn)
    assert kinds["delta"]["rows"] > kinds.get("zfull", {"rows": 0})["rows"]  # mostly deltas
    # restoring an old version needs at most KEYFRAME steps and writes a new version
    cur = hist[0]["version"]
    restored = items.restore(conn, ALICE, item_id, version=5, expected_version=cur)
    assert restored["body"]["content"] == seen[5]
    assert restored["version"] == cur + 1
    assert items.revisions(conn, ALICE, item_id)[1]["body"]["content"] == seen[79]  # nothing was lost


def test_history_is_much_smaller_than_whole_copies(conn):
    rng = random.Random(3)
    content = "\n".join(lines(rng, 400))
    made = notes.write(conn, ALICE, "#kb", "big.md", content)
    for v in range(40):
        content += f"\nnew line {v}"
        rewrite(conn, "big.md", content, v + 1)
    stored = sum(r[0] for r in conn.execute("SELECT length(data) FROM item_revisions WHERE item_id = ?", (made["id"],)))
    whole = sum(len(zlib.compress(h["body"]["content"].encode())) for h in items.revisions(conn, ALICE, made["id"])[1:])
    assert stored < whole / 3


def test_rows_written_before_deltas_are_still_read(conn):
    made = notes.write(conn, ALICE, "#kb", "old.md", "v1")
    rewrite(conn, "old.md", "v2", 1)
    rewrite(conn, "old.md", "v3", 2)
    iid = made["id"]
    row = conn.execute("SELECT * FROM item_revisions WHERE item_id = ? AND version = 1", (iid,)).fetchone()
    cur_body = conn.execute("SELECT body FROM items WHERE id = ?", (iid,)).fetchone()[0]
    found = revisions.body_at(conn, iid, 1, cur_body, 3)
    assert found is not None
    body_v1 = found[1]
    with conn:  # rewrite version 1 as migration 11 leaves old rows: plain text, kind "full"
        conn.execute("UPDATE item_revisions SET kind = 'full', data = ? WHERE item_id = ? AND version = 1", (body_v1, iid))
    hist = items.revisions(conn, ALICE, iid)
    assert [h["body"]["content"] for h in hist] == ["v3", "v2", "v1"]
    assert row["version"] == 1


def test_a_gap_in_the_chain_is_reported_not_guessed(conn):
    made = notes.write(conn, ALICE, "#kb", "gap.md", "a\nb\nc")
    for i in range(3):
        rewrite(conn, "gap.md", f"a\nb\nc{i}", i + 1)
    with conn:
        conn.execute("DELETE FROM item_revisions WHERE item_id = ? AND version = 2", (made["id"],))
    with pytest.raises(Exception, match="gap"):
        items.revisions(conn, ALICE, made["id"])
