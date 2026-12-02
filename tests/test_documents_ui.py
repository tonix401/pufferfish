"""Documents in the dashboard: the one write (upload) is guarded; download and text viewer are read-only."""

import pytest
from starlette.testclient import TestClient
from test_documents import ALICE, make_pdf
from test_ui import BASE, cfg, login_as  # noqa: F401  (fixtures)

from pufferfish import auth, db, search, server, spaces


@pytest.fixture
def store(tmp_path):
    s = db.Store(tmp_path / "pf.db")
    auth.create_agent(s.conn, "alice", scopes=["read", "write"])
    spaces.create(s.conn, ALICE, "uni", type="document_list")
    spaces.create(s.conn, ALICE, "secret", type="document_list", visibility="private")
    yield s
    s.close()


@pytest.fixture
def ui(store, cfg):  # noqa: F811
    app = server.build_app(store, public_url=BASE, ui=cfg)
    with TestClient(app, base_url=BASE, follow_redirects=False) as c:
        login_as(c, cfg)
        yield c


GOOD = {"Origin": BASE, "X-CSRF-Token": "t"}  # login_as signs a session whose CSRF token is "t"


def test_upload_through_the_dashboard_then_view_download_and_search(ui, store):
    data = make_pdf(["Entropy never decreases in an isolated system"])

    r = ui.post("/ui/api/upload", params={"space": "#uni", "filename": "thermo.pdf", "title": "Thermodynamics"},
                content=data, headers=GOOD)
    doc = r.json()
    text = ui.get(f"/ui/api/docs/{doc['id']}/text", params={"page": 1}).json()
    found = ui.get(f"/ui/api/docs/{doc['id']}/text", params={"q": "entropy"}).json()
    got = ui.get(f"/ui/files/{doc['id']}")
    detail = ui.get(f"/ui/api/items/{doc['id']}").json()

    assert r.status_code == 201 and doc["created_by"] == "ui:tom" and doc["body"]["title"] == "Thermodynamics"
    assert "Entropy never decreases" in text["text"] and found["matches"][0]["page"] == 1
    assert got.content == data and got.headers["x-content-type-options"] == "nosniff"
    assert detail["item"]["type"] == "document" and "related" in detail
    assert [x["id"] for x in search.run_search(store.conn, None, "entropy isolated", mode="text")["results"]] == [doc["id"]]


def test_dashboard_may_upload_to_private_lists_it_is_not_a_member_of(ui):
    r = ui.post("/ui/api/upload", params={"space": "#secret", "filename": "a.txt"}, content=b"private notes", headers=GOOD)
    assert r.status_code == 201


def test_upload_needs_session_origin_and_csrf_token(ui, cfg):  # noqa: F811
    q = {"space": "#uni", "filename": "a.txt"}
    assert ui.post("/ui/api/upload", params=q, content=b"x", headers={"Origin": BASE}).status_code == 403
    assert ui.post("/ui/api/upload", params=q, content=b"x", headers={"X-CSRF-Token": "t"}).status_code == 403
    assert ui.post("/ui/api/upload", params=q, content=b"x", headers={"Origin": "https://evil.example", "X-CSRF-Token": "t"}).status_code == 403
    assert ui.post("/ui/api/upload", params=q, content=b"x", headers={"Origin": BASE, "X-CSRF-Token": "wrong"}).status_code == 403
    ui.cookies.clear()
    assert ui.post("/ui/api/upload", params=q, content=b"x", headers=GOOD).status_code == 401
    assert ui.get("/ui/files/1").status_code == 303
    assert ui.get("/ui/api/docs/1/text").status_code == 401


def test_upload_errors_are_reported_as_json(ui):
    assert ui.post("/ui/api/upload", params={"filename": "a.txt"}, content=b"x", headers=GOOD).status_code == 400
    r = ui.post("/ui/api/upload", params={"space": "#nowhere", "filename": "a.txt"}, content=b"x", headers=GOOD)
    assert r.status_code == 404 and "no space" in r.json()["error"]
    assert ui.get("/ui/api/docs/999/text").status_code == 404
    assert ui.get("/ui/files/999").status_code == 404


def test_dashboard_has_the_upload_view(ui):
    js = ui.get("/ui/app.js").text
    assert "uploadView" in js and "X-CSRF-Token" in js and "docPanel" in js
