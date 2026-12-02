"""Ranking options, per-chunk vectors, link expansion, related items and the link report."""

import pytest
from test_search import ALICE, BOB, FakeEmbedder, ids, note  # noqa: F401  (conn fixture comes from test_search)
from test_search import conn  # noqa: F401

from pufferfish import db, embed, errors, items, search, spaces


# --- migration ---------------------------------------------------------------

def test_v7_vectors_are_replaced_by_chunk_vectors(tmp_path, monkeypatch):
    path = tmp_path / "pf.db"
    full = list(db.MIGRATIONS)
    monkeypatch.setattr(db, "MIGRATIONS", full[:7])
    old = db.connect(path)
    old.close()
    monkeypatch.setattr(db, "MIGRATIONS", full)
    new = db.connect(path)
    tables = {r[0] for r in new.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    new.close()

    assert "item_chunks" in tables and "item_vec" not in tables


# --- per-chunk vectors -------------------------------------------------------

def test_a_document_is_found_by_its_best_chunk_not_the_average(conn, monkeypatch):
    monkeypatch.setattr(embed, "CHUNK_CHARS", 120)
    pets = "\n\n".join(["kitten feline cuddles " * 4] * 6)
    mixed = note(conn, "Mixed", pets + "\n\n" + "automobile vehicle " * 6)
    note(conn, "Pets", pets)

    r = search.run_search(conn, ALICE, "car", mode="semantic", embedder=FakeEmbedder())

    assert ids(r) == [mixed]  # one car paragraph among six cat ones still makes the note a hit
    assert "automobile" in r["results"][0]["snippet"]  # and the snippet is that paragraph


def test_changed_notes_get_new_chunk_rows_and_old_models_are_dropped(conn):
    n = note(conn, "Pets", "kitten")
    search.sync(conn, FakeEmbedder())
    other = FakeEmbedder()
    other.name = "fake:other"
    search.sync(conn, other)

    assert {r[0] for r in conn.execute("SELECT DISTINCT model FROM item_chunks")} == {"fake:other"}
    items.update(conn, ALICE, n, expected_version=1, body={"content": "automobile"})
    search.sync(conn, other)
    assert conn.execute("SELECT DISTINCT version FROM item_chunks WHERE item_id = ?", (n,)).fetchall()[0][0] == 2


def test_title_prefix_gives_chunks_their_context(conn, monkeypatch):
    texts = embed.chunk_texts("Quickshell", "some body")
    assert texts == ["Quickshell\n\nsome body"]
    monkeypatch.setattr(embed, "CONTEXT_PREFIX", False)
    assert embed.chunk_texts("Quickshell", "some body") == ["some body"]


# --- fusion ------------------------------------------------------------------

def test_weighted_fusion_trades_text_against_meaning(conn):
    words = note(conn, "Cars", "car car car")                   # matches the word, and the meaning
    meaning = note(conn, "Garage", "automobile vehicle")       # matches only the meaning
    emb = FakeEmbedder()

    text_heavy = search.run_search(conn, ALICE, "car", embedder=emb, fusion="weighted", alpha=0.0)
    meaning_heavy = search.run_search(conn, ALICE, "car", embedder=emb, fusion="weighted", alpha=1.0)

    assert ids(text_heavy)[0] == words and set(ids(meaning_heavy)) == {words, meaning}
    assert meaning_heavy["results"][0]["score"] == pytest.approx(1.0)


def test_unknown_fusion_is_rejected(conn):
    with pytest.raises(errors.Invalid, match="fusion"):
        search.run_search(conn, ALICE, "x", fusion="magic")


def test_server_defaults_apply_and_calls_override(conn, monkeypatch):
    note(conn, "Cars", "car")
    assert search.run_search(conn, ALICE, "car", mode="text")["results"][0]["score"] == pytest.approx(1.0)  # weighted
    monkeypatch.setitem(search.DEFAULTS, "fusion", "rrf")

    assert search.run_search(conn, ALICE, "car", mode="text")["results"][0]["score"] < 0.1
    assert search.run_search(conn, ALICE, "car", mode="text", fusion="weighted")["results"][0]["score"] == pytest.approx(1.0)


# --- link expansion ----------------------------------------------------------

def test_expand_surfaces_notes_linked_from_the_best_hits(conn):
    hit = note(conn, "Backups", "borg nightly [[Restore Steps]]")
    steps = note(conn, "Restore Steps", "mount the snapshot then copy")
    note(conn, "Unrelated", "zebra")

    plain = search.run_search(conn, ALICE, "borg", mode="text")
    wide = search.run_search(conn, ALICE, "borg", mode="text", expand=0.5)

    assert ids(plain) == [hit]
    assert ids(wide) == [hit, steps]
    assert wide["results"][1]["found_by"] == ["link"] and wide["results"][0]["found_by"] == ["text"]


def test_expand_does_not_cross_into_private_spaces(conn):
    spaces.create(conn, ALICE, "secret", type="list", item_type="kbnote", visibility="private")
    note(conn, "Backups", "borg [[Hidden]]")
    note(conn, "Hidden", "launch codes", space="#secret")

    assert [r["title"] for r in search.run_search(conn, BOB, "borg", mode="text", expand=1.0)["results"]] == ["Backups"]


# --- related and the report --------------------------------------------------

def test_related_by_meaning_flags_what_is_already_linked(conn):
    a = note(conn, "Garage", "automobile vehicle [[Car Care]]")
    b = note(conn, "Car Care", "car vehicle")
    c = note(conn, "Showroom", "automobile car")
    note(conn, "Pets", "kitten feline cuddles")

    out = search.related(conn, ALICE, a, embedder=FakeEmbedder())

    assert out["by"] == "meaning"
    rel = {r["id"]: r["linked"] for r in out["related"]}
    assert rel[b] is True and rel[c] is False
    assert out["related"][-1]["title"] == "Pets"


def test_related_without_embedder_follows_links(conn):
    a = note(conn, "A", "[[B]]")
    b = note(conn, "B", "[[C]]")
    c = note(conn, "C", "end")

    out = search.related(conn, ALICE, a)

    assert out["by"] == "links" and [r["id"] for r in out["related"]] == [b, c]


def test_report_lists_dangling_unlinked_and_suggested_links(conn):
    a = note(conn, "Garage", "automobile vehicle [[Nowhere]]")
    b = note(conn, "Showroom", "automobile car")
    lonely = note(conn, "Pets", "kitten feline cuddles")

    r = search.report(conn, ALICE, embedder=FakeEmbedder(), min_similarity=0.9)

    assert [(d["item"]["id"], d["target"]) for d in r["dangling"]] == [(a, "Nowhere")]
    assert {u["id"] for u in r["unlinked"]} == {a, b, lonely}
    assert [(s["a"]["id"], s["b"]["id"]) for s in r["suggestions"]] == [(a, b)]
    assert r["counts"] == {"items": 3, "links": 0, "dangling": 1, "unlinked": 3}

    note(conn, "Linker", "[[Garage]] [[Showroom]]")
    again = search.report(conn, ALICE, embedder=FakeEmbedder(), min_similarity=0.9)
    assert [(s["a"]["id"], s["b"]["id"]) for s in again["suggestions"]] == [(a, b)]  # still not linked to each other
    items.update(conn, ALICE, a, expected_version=1, body={"content": "automobile vehicle [[Showroom]]"})
    assert not search.report(conn, ALICE, embedder=FakeEmbedder(), min_similarity=0.9)["suggestions"]


def test_related_removes_the_direction_all_documents_share(conn):
    cars = [note(conn, f"Car note {i}", "automobile vehicle shared common words here " * 2) for i in range(6)]
    cats = [note(conn, f"Cat note {i}", "kitten feline shared common words here " * 2) for i in range(6)]

    out = search.related(conn, ALICE, cars[0], embedder=FakeEmbedder(), limit=5)

    assert {r["id"] for r in out["related"]} == set(cars[1:])
    assert all(r["score"] > 0.5 for r in out["related"])
    assert not any(s["a"]["id"] in cars and s["b"]["id"] in cats
                   for s in search.report(conn, ALICE, embedder=FakeEmbedder(), limit=100, min_similarity=0.3)["suggestions"])
