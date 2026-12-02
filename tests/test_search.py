"""Search (text, semantic, hybrid) and wikilinks over items."""

import pytest

from pufferfish import auth, db, embed, errors, items, schemas, search, spaces
from pufferfish.auth import Agent

ALICE = Agent("alice", ["read", "write"])
BOB = Agent("bob", ["read", "write"])

NOTE = {
    "type": "object",
    "properties": {"path": {"type": "string"}, "title": {"type": "string"}, "content": {"type": "string"}},
    "required": ["title", "content"],
}

CONCEPTS = {"car": 0, "automobile": 0, "vehicle": 0, "cat": 1, "kitten": 1, "feline": 1, "dns": 2, "resolver": 2}


class FakeEmbedder:
    """Words in the same CONCEPTS group point the same way: stands in for a real model."""

    name = "fake:concepts"

    def encode(self, texts):
        out = []
        for t in texts:
            v = [0.0] * 4
            for w in t.lower().split():
                v[CONCEPTS.get(w.strip(".,"), 3)] += 1.0
            out.append(v)
        return out


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path / "pf.db")
    for a in (ALICE, BOB):
        auth.create_agent(c, a.name, scopes=a.scopes)
    schemas.define(c, ALICE, "kbnote", NOTE)
    spaces.create(c, ALICE, "kb", type="list", item_type="kbnote")
    yield c
    c.close()


def note(conn, title, content, path=None, space="#kb", agent=ALICE):
    body = {"title": title, "content": content}
    if path:
        body["path"] = path
    return items.create(conn, agent, space, body)["id"]


def ids(result):
    return [r["id"] for r in result["results"]]


# --- text search ------------------------------------------------------------

def test_text_search_ranks_stems_and_prefixes_and_marks_hits(conn):
    a = note(conn, "Backups", "Nightly borg backups of the homelab")
    b = note(conn, "Network", "The router runs pfSense")

    r = search.run_search(conn, ALICE, "backup", mode="text")

    assert ids(r) == [a]
    assert "«" in r["results"][0]["snippet"] and b not in ids(r)
    assert search.run_search(conn, ALICE, "pfs", mode="text")["results"][0]["id"] == b  # prefix


def test_title_matches_outrank_body_matches(conn):
    body_hit = note(conn, "Misc", "we should talk about wireguard sometime")
    title_hit = note(conn, "Wireguard", "tunnel config")

    assert ids(search.run_search(conn, ALICE, "wireguard", mode="text"))[:2] == [title_hit, body_hit]


def test_stopwords_do_not_drown_the_real_words(conn):
    noise = note(conn, "Noise", "how to do it from the start")
    real = note(conn, "Backups", "borg restore")

    assert ids(search.run_search(conn, ALICE, "how do I restore from backup", mode="text")) == [real]
    assert ids(search.run_search(conn, ALICE, "how to do", mode="text")) == [noise]  # only stopwords: still searched


def test_query_syntax_characters_do_not_break_search(conn):
    note(conn, "Odd", "a (strange) \"quoted\" thing: AND OR NOT *")

    assert search.run_search(conn, ALICE, '"(AND OR', mode="text")["results"]


def test_empty_query_and_unknown_mode_are_rejected(conn):
    with pytest.raises(errors.Invalid, match="empty"):
        search.run_search(conn, ALICE, "   ")
    with pytest.raises(errors.Invalid, match="mode"):
        search.run_search(conn, ALICE, "x", mode="fuzzy")


def test_updates_reach_the_index(conn):
    n = note(conn, "Plan", "nothing yet")
    assert not search.run_search(conn, ALICE, "zebra", mode="text")["results"]

    items.update(conn, ALICE, n, expected_version=1, body={"content": "zebra crossing"})

    assert ids(search.run_search(conn, ALICE, "zebra", mode="text")) == [n]
    assert not search.run_search(conn, ALICE, "nothing", mode="text")["results"]


def test_search_respects_private_and_archived_spaces(conn):
    spaces.create(conn, ALICE, "secret", type="list", item_type="kbnote", visibility="private")
    spaces.create(conn, ALICE, "old", type="list", item_type="kbnote")
    hidden = note(conn, "Hidden", "launch codes", space="#secret")
    gone = note(conn, "Gone", "launch codes too", space="#old")
    spaces.archive(conn, ALICE, "#old")

    assert set(ids(search.run_search(conn, ALICE, "launch", mode="text"))) == {hidden}
    assert not search.run_search(conn, BOB, "launch", mode="text")["results"]
    admin = search.run_search(conn, None, "launch", mode="text")  # dashboard view
    assert set(ids(admin)) == {hidden, gone}


def test_space_filter(conn):
    spaces.create(conn, ALICE, "other", type="list", item_type="kbnote")
    a = note(conn, "One", "needle")
    note(conn, "Two", "needle", space="#other")

    assert ids(search.run_search(conn, ALICE, "needle", space="#kb", mode="text")) == [a]


def test_jobs_and_process_steps_are_not_indexed(conn):
    spaces.create(conn, ALICE, "jobs", type="list", item_type="job")
    items.create(conn, ALICE, "#jobs", {"name": "needle-job"})

    assert not search.run_search(conn, ALICE, "needle", mode="text")["results"]


# --- semantic search --------------------------------------------------------

def test_semantic_search_finds_meaning_without_shared_words(conn):
    cars = note(conn, "Garage", "automobile vehicle maintenance")
    cats = note(conn, "Pets", "kitten feline cuddles")
    emb = FakeEmbedder()

    r = search.run_search(conn, ALICE, "car", mode="semantic", embedder=emb)

    assert ids(r) == [cars] and r["results"][0]["similarity"] > 0.5
    assert cats not in ids(r)  # unrelated meaning stays below the similarity floor
    assert not search.run_search(conn, ALICE, "car", mode="text")["results"]  # no word overlap


def test_semantic_mode_without_embedder_is_a_clear_error(conn):
    with pytest.raises(errors.Invalid, match="not enabled"):
        search.run_search(conn, ALICE, "car", mode="semantic")


def test_hybrid_falls_back_to_text_without_embedder_and_fuses_with_one(conn):
    exact = note(conn, "Resolver", "dns resolver config")
    related = note(conn, "Garage", "automobile vehicle")

    plain = search.run_search(conn, ALICE, "car", mode="hybrid")
    fused = search.run_search(conn, ALICE, "car dns", mode="hybrid", embedder=FakeEmbedder())

    assert plain["semantic_enabled"] is False and plain["results"] == []
    assert {exact, related} <= set(ids(fused))
    assert any(set(r["found_by"]) == {"semantic"} for r in fused["results"])


def test_vectors_follow_item_versions_and_model_changes(conn):
    n = note(conn, "Pets", "kitten")
    emb = FakeEmbedder()
    search.sync(conn, emb)
    first = conn.execute("SELECT vec, version FROM item_chunks WHERE item_id = ?", (n,)).fetchone()

    items.update(conn, ALICE, n, expected_version=1, body={"content": "automobile"})
    search.sync(conn, emb)
    second = conn.execute("SELECT vec, version FROM item_chunks WHERE item_id = ?", (n,)).fetchone()

    assert first["version"] == 1 and second["version"] == 2 and first["vec"] != second["vec"]


def test_long_documents_are_embedded_in_chunks():
    emb = FakeEmbedder()
    text = "\n\n".join(["automobile " * 100] * 5 + ["kitten " * 100] * 5)

    v = embed.embed_document(emb, "t", text)

    assert v is not None and v[0] > 0.5 and v[1] > 0.5  # both halves count, not just the first


# --- links ------------------------------------------------------------------

def test_wikilinks_resolve_by_title_path_alias_and_heading(conn):
    host = note(conn, "Host System", "the box", path="reference/Host System.md")
    net = note(conn, "Network", "see [[Host System]], [[reference/Host System|the host]], "
               "[[host system#Disks]], [[Missing Page]]", path="reference/Network.md")

    out = search.links(conn, ALICE, net)

    resolved = {l["target"]: (l["item"] or {}).get("id") for l in out["outgoing"]}
    assert resolved == {"Host System": host, "reference/Host System": host, "host system": host,
                        "Missing Page": None}
    assert [b["id"] for b in search.links(conn, ALICE, host)["backlinks"]] == [net]


def test_links_in_code_are_ignored(conn):
    a = note(conn, "A", "```\n[[B]]\n```\nand `[[B]]` inline")
    note(conn, "B", "b")

    assert search.links(conn, ALICE, a)["outgoing"] == []


def test_dangling_links_start_working_when_the_target_appears(conn):
    a = note(conn, "A", "to [[Later]]")
    assert search.links(conn, ALICE, a)["outgoing"][0]["item"] is None

    later = note(conn, "Later", "here now")

    assert search.links(conn, ALICE, a)["outgoing"][0]["item"]["id"] == later


def test_same_space_wins_and_shortest_path_beats_longer(conn):
    spaces.create(conn, ALICE, "other", type="list", item_type="kbnote")
    other = note(conn, "Index", "other", space="#other")
    mine = note(conn, "Index", "mine", path="work/Index.md")
    deep = note(conn, "Index", "deep", path="a/b/Index.md")
    src = note(conn, "Src", "[[Index]]")

    assert search.links(conn, ALICE, src)["outgoing"][0]["item"]["id"] in (mine, deep)
    assert search.links(conn, ALICE, src)["outgoing"][0]["item"]["id"] != other
    only_other = note(conn, "Src2", "[[Index]]", space="#other")
    assert search.links(conn, ALICE, only_other)["outgoing"][0]["item"]["id"] == other


def test_links_do_not_leak_private_items(conn):
    spaces.create(conn, ALICE, "secret", type="list", item_type="kbnote", visibility="private")
    secret = note(conn, "Secret", "[[Public]]", space="#secret")
    public = note(conn, "Public", "[[Secret]]")

    assert search.links(conn, BOB, public)["outgoing"][0]["item"] is None
    assert search.links(conn, ALICE, public)["backlinks"][0]["id"] == secret
    assert search.links(conn, BOB, public)["backlinks"] == []
    with pytest.raises(errors.NotFound):
        search.links(conn, BOB, secret)


def test_find_by_id_title_and_path(conn):
    n = note(conn, "Host System", "x", path="reference/Host System.md")

    assert search.find(conn, ALICE, n) == n and search.find(conn, ALICE, str(n)) == n
    assert search.find(conn, ALICE, "host system") == n
    assert search.find(conn, ALICE, "Reference/Host System.md") == n
    with pytest.raises(errors.NotFound):
        search.find(conn, ALICE, "nope")


def test_graph_has_nodes_resolved_edges_and_counts_dangling(conn):
    a = note(conn, "A", "[[B]] [[B]] [[Nowhere]]", path="x/A.md")
    b = note(conn, "B", "[[A]]", path="y/B.md")
    c = note(conn, "C", "alone")

    g = search.graph(conn, ALICE)

    assert {n["id"] for n in g["nodes"]} == {a, b, c}
    assert g["edges"] == [(a, b), (b, a)] and g["unresolved"] == 1
    degree = {n["id"]: (n["in"], n["out"]) for n in g["nodes"]}
    assert degree == {a: (1, 1), b: (1, 1), c: (0, 0)}
    assert {n["id"]: n["group"] for n in g["nodes"]}[a] == "x"


# --- index maintenance -------------------------------------------------------

def test_rebuild_restores_a_dropped_index(conn):
    n = note(conn, "Plan", "zebra [[Other]]")
    note(conn, "Other", "x")
    search.sync(conn)
    conn.execute("DELETE FROM item_fts")
    conn.execute("DELETE FROM item_links")

    assert search.rebuild(conn) == 2

    assert ids(search.run_search(conn, ALICE, "zebra", mode="text")) == [n]
    assert search.links(conn, ALICE, n)["outgoing"][0]["item"]["title"] == "Other"


def test_sync_is_idempotent_and_cheap_when_current(conn):
    note(conn, "A", "a")

    assert search.sync(conn) == 1
    assert search.sync(conn) == 0
