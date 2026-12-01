import pytest

from pufferfish import auth, db, errors, items, schemas, spaces
from pufferfish.auth import Agent

ALICE = Agent("alice", ["read", "write"])
BOB = Agent("bob", ["read", "write"])
ROOT = Agent("root", ["read", "write", "admin"])

BUG = {
    "type": "object",
    "properties": {
        "summary": {"type": "string", "minLength": 1},
        "severity": {"enum": ["low", "high"]},
    },
    "required": ["summary"],
    "additionalProperties": False,
}


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path / "pf.db")
    for a in (ALICE, BOB, ROOT):
        auth.create_agent(c, a.name, scopes=a.scopes)
    yield c
    c.close()


def test_agent_defined_type_validates_items_in_its_lists(conn):
    t = schemas.define(conn, ALICE, "bug", BUG, description="defects")
    spaces.create(conn, ALICE, "bugs", type="list", item_type="bug")

    ok = items.create(conn, BOB, "#bugs", {"summary": "crash on start", "severity": "high"})

    assert t["name"] == "bug" and t["version"] == 1 and t["builtin"] is False
    assert ok["type"] == "bug"
    with pytest.raises(errors.Invalid, match="severity"):
        items.create(conn, BOB, "#bugs", {"summary": "x", "severity": "meh"})


def test_todo_list_is_an_alias_for_a_list_of_todos(conn):
    s = spaces.create(conn, ALICE, "chores", type="todo_list")
    assert (s["type"], s["item_type"]) == ("list", "todo")
    assert items.create(conn, ALICE, "#chores", {"title": "x"})["type"] == "todo"


@pytest.mark.parametrize("schema", [
    {"type": "array"},                      # items must be objects
    {"type": "object", "properties": 5},    # not a valid JSON Schema
    "not a schema",
])
def test_invalid_schemas_are_rejected(conn, schema):
    with pytest.raises(errors.Invalid):
        schemas.define(conn, ALICE, "thing", schema)


def test_type_names_are_unique_and_builtins_are_reserved(conn):
    schemas.define(conn, ALICE, "bug", BUG)
    with pytest.raises(errors.Conflict):
        schemas.define(conn, BOB, "bug", BUG)
    with pytest.raises(errors.Conflict, match="built-in"):
        schemas.define(conn, BOB, "todo", BUG)


def test_list_with_unknown_item_type_is_rejected(conn):
    with pytest.raises(errors.NotFound, match="type"):
        spaces.create(conn, ALICE, "x", type="list", item_type="nope")
    with pytest.raises(errors.Invalid, match="item_type"):
        spaces.create(conn, ALICE, "y", type="list")


def test_type_update_is_versioned_and_applies_to_new_writes(conn):
    schemas.define(conn, ALICE, "bug", BUG)
    spaces.create(conn, ALICE, "bugs", type="list", item_type="bug")
    old = items.create(conn, ALICE, "#bugs", {"summary": "a", "severity": "low"})

    loose = {**BUG, "properties": {**BUG["properties"], "severity": {"enum": ["low", "high", "critical"]}}}
    t = schemas.update(conn, ALICE, "bug", loose, expected_version=1)

    assert t["version"] == 2
    assert items.create(conn, ALICE, "#bugs", {"summary": "b", "severity": "critical"})["body"]["severity"] == "critical"
    assert items.get(conn, ALICE, old["id"])["body"] == {"summary": "a", "severity": "low"}
    with pytest.raises(errors.Conflict, match="version"):
        schemas.update(conn, ALICE, "bug", BUG, expected_version=1)


def test_only_the_creator_or_an_admin_may_change_a_type(conn):
    schemas.define(conn, ALICE, "bug", BUG)
    with pytest.raises(errors.Forbidden):
        schemas.update(conn, BOB, "bug", BUG, expected_version=1)
    assert schemas.update(conn, ROOT, "bug", BUG, expected_version=1)["version"] == 2


def test_builtin_types_cannot_be_updated(conn):
    with pytest.raises(errors.Forbidden, match="built-in"):
        schemas.update(conn, ROOT, "todo", BUG, expected_version=1)


def test_type_list_shows_builtins_and_custom_types(conn):
    schemas.define(conn, ALICE, "bug", BUG, description="defects")
    listed = {t["name"]: t for t in schemas.list_types(conn)}
    assert listed["todo"]["builtin"] is True
    assert listed["bug"]["description"] == "defects"
    assert listed["bug"]["schema"] == BUG


def test_type_changes_are_audited(conn):
    schemas.define(conn, ALICE, "bug", BUG)
    schemas.update(conn, ALICE, "bug", BUG, expected_version=1)
    actions = [r[0] for r in conn.execute("SELECT action FROM events WHERE target = 'type:bug' ORDER BY seq")]
    assert actions == ["type.define", "type.update"]


def test_remote_refs_are_never_fetched_and_rejected_cleanly(conn, monkeypatch):
    import urllib.request

    def no_network(*a, **k):
        raise AssertionError("schema validation tried to fetch a URL")

    monkeypatch.setattr(urllib.request, "urlopen", no_network)
    evil = {"type": "object", "properties": {"x": {"$ref": "https://evil.example/schema.json"}}}

    with pytest.raises(errors.Invalid, match="ref"):
        schemas.define(conn, ALICE, "evil", evil)


def test_local_refs_still_work(conn):
    schema = {
        "type": "object",
        "$defs": {"host": {"type": "string", "pattern": "^[a-z0-9.-]+$"}},
        "properties": {"host": {"$ref": "#/$defs/host"}},
        "required": ["host"],
    }
    schemas.define(conn, ALICE, "server", schema)
    spaces.create(conn, ALICE, "servers", type="list", item_type="server")
    assert items.create(conn, ALICE, "#servers", {"host": "mre"})["body"] == {"host": "mre"}
    with pytest.raises(errors.Invalid):
        items.create(conn, ALICE, "#servers", {"host": "Bad Host!"})
