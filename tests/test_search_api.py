"""Search and links through the dashboard API and the MCP tools."""

import pytest
from starlette.testclient import TestClient
from test_search import ALICE, NOTE, FakeEmbedder
from test_server_messaging import error_text
from test_ui import BASE, cfg, login_as  # noqa: F401  (fixtures)

from pufferfish import auth, db, items, schemas, server, spaces


@pytest.fixture
def store(tmp_path):
    s = db.Store(tmp_path / "pf.db", FakeEmbedder())
    auth.create_agent(s.conn, "alice", scopes=["read", "write"])
    schemas.define(s.conn, ALICE, "kbnote", NOTE)
    spaces.create(s.conn, ALICE, "kb", type="list", item_type="kbnote")
    spaces.create(s.conn, ALICE, "secret", type="list", item_type="kbnote", visibility="private")
    yield s
    s.close()


@pytest.fixture
def api(store, cfg):  # noqa: F811
    app = server.build_app(store, public_url=BASE, ui=cfg)
    with TestClient(app, base_url=BASE, follow_redirects=False) as c:
        login_as(c, cfg)
        yield c


def add(store, title, content, path=None, space="#kb"):
    body = {"title": title, "content": content, **({"path": path} if path else {})}
    return items.create(store.conn, ALICE, space, body)["id"]


def test_search_endpoint_finds_by_words_and_by_meaning_and_includes_private_spaces(api, store):
    cars = add(store, "Garage", "automobile vehicle")
    hidden = add(store, "Vault", "automobile secrets", space="#secret")

    text = api.get("/ui/api/search", params={"q": "garage", "mode": "text"}).json()
    sem = api.get("/ui/api/search", params={"q": "car", "mode": "semantic"}).json()

    assert [r["id"] for r in text["results"]] == [cars]
    assert {r["id"] for r in sem["results"]} == {cars, hidden}  # the dashboard is the admin's view
    assert sem["semantic_enabled"] is True


def test_search_endpoint_validates_and_needs_a_session(api, cfg):  # noqa: F811
    assert api.get("/ui/api/search", params={"q": "x", "mode": "bogus"}).status_code == 400
    assert api.get("/ui/api/search", params={"q": " "}).status_code == 400
    api.cookies.clear()
    assert api.get("/ui/api/search", params={"q": "x"}).status_code == 401
    assert api.get("/ui/api/graph").status_code == 401


def test_graph_endpoint(api, store):
    a = add(store, "A", "[[B]] [[Nowhere]]", path="x/A.md")
    b = add(store, "B", "back to [[A]]", path="x/B.md")

    g = api.get("/ui/api/graph").json()

    assert {n["id"] for n in g["nodes"]} == {a, b}
    assert g["edges"] == [[a, b], [b, a]] and g["unresolved"] == 1
    assert api.get("/ui/api/graph", params={"space": "#secret"}).json()["nodes"] == []


def test_item_detail_carries_links_and_backlinks(api, store):
    a = add(store, "A", "see [[B]] and [[Gone]]")
    b = add(store, "B", "plain")

    detail = api.get(f"/ui/api/items/{a}").json()
    back = api.get(f"/ui/api/items/{b}").json()

    assert [(l["target"], (l["item"] or {}).get("id")) for l in detail["links"]["outgoing"]] == [("B", b), ("Gone", None)]
    assert [x["id"] for x in back["links"]["backlinks"]] == [a]


def test_dashboard_assets_contain_the_new_views(api):
    js = api.get("/ui/app.js").text
    assert "graphView" in js and "searchView" in js
    assert 'id="q"' in api.get("/ui/").text


# --- MCP tools --------------------------------------------------------------

async def test_tools_search_and_resolve_links(connect):
    async with connect("alice") as c:
        await c.call_tool("space_create", {"name": "docs", "type": "todo_list"})
        for title, notes in (("Host System", "the box, see [[Backups]]"), ("Backups", "nightly borg")):
            r = await c.call_tool("item_create", {"space": "#docs", "body": {"title": title, "notes": notes}})
            assert not r.is_error, error_text(r)

        found = (await c.call_tool("search_items", {"query": "borg", "mode": "text"})).structured_content
        links = (await c.call_tool("item_links", {"ref": "host system"})).structured_content
        back = (await c.call_tool("item_links", {"ref": "Backups", "space": "#docs"})).structured_content
        semantic = await c.call_tool("search_items", {"query": "borg", "mode": "semantic"})
        missing = await c.call_tool("item_links", {"ref": "nope"})

    assert [r["title"] for r in found["results"]] == ["Backups"] and found["semantic_enabled"] is False
    assert [(l["target"], l["item"]["title"]) for l in links["outgoing"]] == [("Backups", "Backups")]
    assert [b["title"] for b in back["backlinks"]] == ["Host System"]
    assert semantic.is_error and "not enabled" in error_text(semantic)
    assert missing.is_error and "NOT_FOUND" in error_text(missing)


async def test_read_only_agents_can_search(connect):
    async with connect("viewer") as c:
        r = await c.call_tool("search_items", {"query": "anything"})
    assert not r.is_error


# --- CLI --------------------------------------------------------------------

def test_cli_reindex_builds_the_index_and_reports_a_missing_embedder(store, capsys):
    from pufferfish import cli

    add(store, "A", "zebra")
    store.conn.execute("DELETE FROM item_index")

    assert cli.main(["--db", str(store.path), "reindex", "--full"]) == 0
    assert "indexed 1 items (text only)" in capsys.readouterr().out
    assert store.conn.execute("SELECT count(*) FROM item_fts WHERE item_fts MATCH 'zebra'").fetchone()[0] == 1
    with pytest.raises(SystemExit, match="cannot load embedder"):
        cli.make_embedder("model2vec:/no/such/model")


# --- related, report, ranking options -----------------------------------------

def test_item_page_carries_related_items_and_report_endpoint(api, store):
    a = add(store, "Garage", "automobile vehicle [[Nowhere]]")
    b = add(store, "Showroom", "automobile car")

    detail = api.get(f"/ui/api/items/{a}").json()
    rep = api.get("/ui/api/report", params={"min_similarity": 0.9}).json()

    assert detail["related"]["by"] == "meaning" and detail["related"]["related"][0]["id"] == b
    assert rep["dangling"][0]["target"] == "Nowhere" and rep["counts"]["items"] == 2
    assert api.get("/ui/api/report", params={"min_similarity": "x"}).status_code == 400


def test_search_endpoint_passes_ranking_options(api, store):
    add(store, "Cars", "car car")

    ok = api.get("/ui/api/search", params={"q": "car", "fusion": "weighted", "alpha": "0.9", "expand": "0.5"})

    assert ok.status_code == 200 and ok.json()["results"]
    assert api.get("/ui/api/search", params={"q": "car", "fusion": "nope"}).status_code == 400
    assert api.get("/ui/api/search", params={"q": "car", "alpha": "high"}).status_code == 400


async def test_tools_related_report_and_ranking_options(connect):
    async with connect("alice") as c:
        await c.call_tool("space_create", {"name": "docs", "type": "todo_list"})
        for title, notes in (("Backups", "borg [[Restore]] [[Missing]]"), ("Restore", "copy the snapshot back")):
            await c.call_tool("item_create", {"space": "#docs", "body": {"title": title, "notes": notes}})

        rel = (await c.call_tool("item_related", {"ref": "Backups"})).structured_content
        rep = (await c.call_tool("kb_report", {})).structured_content
        wide = (await c.call_tool("search_items", {"query": "borg", "mode": "text", "expand": 0.5})).structured_content
        bad = await c.call_tool("search_items", {"query": "borg", "fusion": "x"})

    assert rel["by"] == "links" and [r["title"] for r in rel["related"]] == ["Restore"]
    assert [d["target"] for d in rep["dangling"]] == ["Missing"] and rep["counts"]["links"] == 1
    assert [r["title"] for r in wide["results"]] == ["Backups", "Restore"]
    assert bad.is_error and "fusion" in error_text(bad)
