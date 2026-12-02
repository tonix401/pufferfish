"""Documents: text extraction, storage, access rules, search, and the HTTP, tool and CLI paths in.

Sample files are built in the tests (a hand-written PDF, DOCX and PPTX as zip files), so nothing binary is committed.
"""

import base64
import hashlib
import io
import os
import subprocess
import sys
import zipfile
from pathlib import Path

import httpx2
import pytest
from test_server_messaging import error_text

from pufferfish import auth, db, documents, errors, items, search, spaces
from pufferfish.auth import Agent

ALICE = Agent("alice", ["read", "write"])
BOB = Agent("bob", ["read", "write"])
VIEWER = Agent("viewer", ["read"])


# ---------------------------------------------------------------- sample files


def make_pdf(pages: list[str]) -> bytes:
    """A minimal PDF with one line of text per page."""
    objs: list[bytes] = [b"<< /Type /Catalog /Pages 2 0 R >>", b"", b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    kids = []
    for i, text in enumerate(pages):
        page_no, content_no = 4 + 2 * i, 5 + 2 * i
        kids.append(f"{page_no} 0 R")
        stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode()
        objs.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents {content_no} 0 R "
                    f"/Resources << /Font << /F1 3 0 R >> >> >>".encode())
        objs.append(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
    objs[1] = f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {len(pages)} >>".encode()
    out, offsets = b"%PDF-1.4\n", []
    for n, body in enumerate(objs, 1):
        offsets.append(len(out))
        out += f"{n} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    out += b"".join(b"%010d 00000 n \n" % o for o in offsets)
    return out + f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()


def make_docx(paragraphs: list[str]) -> bytes:
    body = "".join(f"<w:p><w:r><w:t>{p}</w:t></w:r></w:p>" for p in paragraphs)
    xml = f'<?xml version="1.0"?><w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>{body}</w:body></w:document>'
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("word/document.xml", xml)
    return buf.getvalue()


def make_pptx(slides: list[list[str]]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for n, lines in reversed(list(enumerate(slides, 1))):  # written out of order on purpose
            paras = "".join(f"<a:p><a:r><a:t>{t}</a:t></a:r></a:p>" for t in lines)
            zf.writestr(f"ppt/slides/slide{n}.xml", f'<p:sld xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
                        f'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main"><p:cSld><p:spTree>'
                        f"<p:sp><p:txBody>{paras}</p:txBody></p:sp></p:spTree></p:cSld></p:sld>")
    return buf.getvalue()


# ---------------------------------------------------------------- extraction


def test_text_and_markdown_are_decoded():
    text, pages, status = documents.extract("notes.md", "# Café\r\nüber".encode())
    assert (text, pages, status) == ("# Café\nüber", None, "ok")


def test_pdf_text_by_page():
    text, pages, status = documents.extract("slides.pdf", make_pdf(["Gradient descent", "Backpropagation"]))
    assert status == "ok" and pages == 2
    assert [p.strip() for p in text.split("\f")] == ["Gradient descent", "Backpropagation"]


def test_docx_paragraphs_and_pptx_slides_in_order():
    text, pages, status = documents.extract("essay.docx", make_docx(["First", "Second"]))
    assert (text, pages, status) == ("First\nSecond", None, "ok")
    text, pages, status = documents.extract("deck.pptx", make_pptx([["Intro", "Goals"], ["Results"]]))
    assert (text, pages, status) == ("Intro\nGoals\fResults", 2, "ok")


def test_unreadable_and_unknown_files_are_still_stored_with_a_status():
    assert documents.extract("broken.pdf", b"not a pdf")[2].startswith("error:")
    assert documents.extract("broken.docx", b"not a zip")[2].startswith("error:")
    assert documents.extract("pic.png", b"\x89PNG")[2] == "none"
    assert documents.extract("empty.pdf", make_pdf([""]))[2] == "empty"  # a scan: pages but no text


def test_office_files_that_declare_entities_are_refused():
    evil = io.BytesIO()
    with zipfile.ZipFile(evil, "w") as zf:
        zf.writestr("word/document.xml", '<!DOCTYPE d [<!ENTITY x "boom">]><d>&x;</d>')
    assert "entities" in documents.extract("evil.docx", evil.getvalue())[2]


def test_prepare_checks_name_size_and_title():
    p = documents.prepare("../../etc/Lecture 3.PDF", make_pdf(["x"]), tags=["ml"])
    assert (p.filename, p.title, p.mime, p.tags) == ("Lecture 3.PDF", "Lecture 3", "application/pdf", ["ml"])
    assert p.sha256 == hashlib.sha256(p.data).hexdigest()
    with pytest.raises(errors.Invalid, match="empty"):
        documents.prepare("a.txt", b"")
    with pytest.raises(errors.Invalid, match="limit"):
        documents.prepare("a.txt", b"x" * 20, max_bytes=10)
    with pytest.raises(errors.Invalid, match="filename"):
        documents.prepare("...", b"x")


# ---------------------------------------------------------------- storing and access


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path / "pf.db")
    for a in (ALICE, BOB, VIEWER):
        auth.create_agent(c, a.name, scopes=a.scopes)
    spaces.create(c, ALICE, "uni", type="document_list")
    yield c
    c.close()


@pytest.fixture
def files(tmp_path):
    return tmp_path / "files"


def put(conn, files, filename, data, space="#uni", agent=ALICE, **meta):
    p = documents.prepare(filename, data, **meta)
    documents.store_file(files, p)
    return documents.add(conn, agent, space, p, files_dir=files)


def test_a_document_is_an_item_with_metadata_and_the_file_on_disk(conn, files):
    data = make_pdf(["Gradient descent", "Backpropagation"])

    doc = put(conn, files, "ml-lecture3.pdf", data, title="ML lecture 3", path="uni/ml", tags=["ml"])

    body = doc["body"]
    assert doc["type"] == "document" and doc["duplicate"] is False
    assert body["title"] == "ML lecture 3" and body["pages"] == 2 and body["size"] == len(data)
    assert body["text_status"] == "ok" and body["path"] == "uni/ml" and "text" not in body
    assert documents.blob_path(files, body["sha256"]).read_bytes() == data
    path, name, mime = documents.file_info(conn, ALICE, doc["id"], files)
    assert (name, mime) == ("ml-lecture3.pdf", "application/pdf") and path.read_bytes() == data


def test_the_same_file_is_one_blob_and_one_item_per_list(conn, files):
    spaces.create(conn, ALICE, "other", type="document_list")
    a = put(conn, files, "a.txt", b"same bytes")
    again = put(conn, files, "renamed.txt", b"same bytes")
    elsewhere = put(conn, files, "a.txt", b"same bytes", space="#other")

    assert again["duplicate"] is True and again["id"] == a["id"]
    assert elsewhere["id"] != a["id"]
    assert len(list(files.rglob("*"))) == 2  # one directory + one blob


def test_only_document_lists_take_documents_and_documents_cannot_be_faked(conn, files):
    spaces.create(conn, ALICE, "chores", type="todo_list")
    with pytest.raises(errors.Invalid, match="document list"):
        put(conn, files, "a.txt", b"x", space="#chores")
    with pytest.raises(errors.Invalid, match="doc_add"):
        items.create(conn, ALICE, "#uni", {"title": "fake", "filename": "x.pdf", "mime": "a/b", "size": 1, "sha256": "0" * 64})
    doc = put(conn, files, "a.txt", b"x")
    with pytest.raises(errors.Invalid, match="stored file"):
        items.update(conn, ALICE, doc["id"], expected_version=1, body={"sha256": "1" * 64})
    ok = items.update(conn, ALICE, doc["id"], expected_version=1, body={"notes": "exam relevant", "tags": ["exam"]})
    assert ok["body"]["notes"] == "exam relevant"


def test_private_lists_and_read_only_agents(conn, files):
    spaces.create(conn, ALICE, "secret", type="document_list", visibility="private")
    doc = put(conn, files, "a.txt", b"launch codes", space="#secret")

    with pytest.raises(errors.NotFound):
        put(conn, files, "b.txt", b"x", space="#secret", agent=BOB)
    with pytest.raises(errors.NotFound):
        documents.read(conn, BOB, doc["id"])
    with pytest.raises(errors.NotFound):
        documents.file_info(conn, BOB, doc["id"], files)
    spaces.set_members(conn, ALICE, "#secret", set={"bob": "reader"})
    with pytest.raises(errors.Forbidden):
        put(conn, files, "c.txt", b"y", space="#secret", agent=BOB)  # a reader may read, not add
    assert documents.read(conn, BOB, doc["id"])["text"] == "launch codes"
    assert documents.read(conn, VIEWER, put(conn, files, "d.txt", b"hello")["id"])["text"] == "hello"


def test_a_missing_blob_is_reported(conn, files):
    doc = put(conn, files, "a.txt", b"x")
    documents.blob_path(files, doc["body"]["sha256"]).unlink()
    with pytest.raises(errors.NotFound, match="missing"):
        documents.file_info(conn, ALICE, doc["id"], files)


# ---------------------------------------------------------------- reading


def test_read_by_page_by_query_and_in_slices(conn, files):
    doc = put(conn, files, "lec.pdf", make_pdf(["Intro to optimisation", "Gradient descent converges", "Gradient clipping"]))

    one = documents.read(conn, ALICE, doc["id"], page=2)
    found = documents.read(conn, ALICE, doc["id"], query="gradient descent")
    whole = documents.read(conn, ALICE, doc["id"], limit=20)

    assert one["text"].strip() == "Gradient descent converges" and one["pages"] == 3
    assert [m["page"] for m in found["matches"]] == [2, 3]
    assert "Gradient descent" in found["matches"][0]["snippet"]
    assert whole["next_offset"] == 20 and len(whole["text"]) <= 20 + len("\n\n--- page break ---\n\n")
    with pytest.raises(errors.Invalid, match="page 9"):
        documents.read(conn, ALICE, doc["id"], page=9)


# ---------------------------------------------------------------- search and links


def test_documents_are_found_by_their_content_and_not_by_their_hash(conn, files):
    pdf = put(conn, files, "ml.pdf", make_pdf(["Support vector machines maximise the margin"]), title="Lecture 4")
    put(conn, files, "other.txt", b"cooking pasta")

    hit = search.run_search(conn, ALICE, "support vector margin", mode="text")["results"]
    by_hash = search.run_search(conn, ALICE, pdf["body"]["sha256"][:12], mode="text")["results"]

    assert [r["id"] for r in hit] == [pdf["id"]] and hit[0]["path"] == "ml.pdf"
    assert "margin" in hit[0]["snippet"].lower() and by_hash == []


def test_markdown_documents_link_to_each_other_by_file_name(conn, files):
    a = put(conn, files, "week1.md", b"see [[week2]] and [[Missing]]")
    b = put(conn, files, "week2.md", b"# Week 2")

    out = search.links(conn, ALICE, a["id"])

    assert [(l["target"], (l["item"] or {}).get("id")) for l in out["outgoing"]] == [("Missing", None), ("week2", b["id"])]
    assert [x["id"] for x in search.links(conn, ALICE, b["id"])["backlinks"]] == [a["id"]]


def test_long_documents_are_found_deep_inside_by_meaning(conn, files):
    from test_search import FakeEmbedder

    filler = "\n\n".join(["kitten feline cuddles " * 50] * 30)
    doc = put(conn, files, "long.txt", (filler + "\n\nautomobile vehicle " * 20).encode())

    r = search.run_search(conn, ALICE, "car", mode="semantic", embedder=FakeEmbedder())

    assert [x["id"] for x in r["results"]] == [doc["id"]] and "automobile" in r["results"][0]["snippet"]


# ---------------------------------------------------------------- through the server


def base_url(hub):
    return hub["url"].rsplit("/mcp", 1)[0]


def headers(hub, who="alice"):
    return {"Authorization": f"Bearer {hub['keys'][who]}"}


@pytest.fixture
def doc_space(hub):
    spaces.create(hub["conn"], ALICE, "uni", type="document_list")
    spaces.create(hub["conn"], ALICE, "secret", type="document_list", visibility="private")


def test_upload_search_download_over_http(hub, doc_space):
    data = make_pdf(["Eigenvalues of symmetric matrices are real"])
    with httpx2.Client(base_url=base_url(hub)) as c:
        r = c.post("/files", params={"space": "#uni", "filename": "linalg.pdf", "title": "Linear algebra", "tags": "math,exam"},
                   content=data, headers=headers(hub))
        again = c.post("/files", params={"space": "#uni", "filename": "linalg.pdf"}, content=data, headers=headers(hub))
        got = c.get(f"/files/{r.json()['id']}", headers=headers(hub, "viewer"))

    assert r.status_code == 201 and r.json()["body"]["tags"] == ["math", "exam"] and r.json()["body"]["text_status"] == "ok"
    assert again.status_code == 200 and again.json()["duplicate"] is True
    assert got.content == data and got.headers["content-type"] == "application/pdf"
    assert got.headers["x-content-type-options"] == "nosniff" and "sandbox" in got.headers["content-security-policy"]
    found = search.run_search(hub["conn"], None, "symmetric matrices eigenvalues", mode="text")["results"]
    assert [x["id"] for x in found] == [r.json()["id"]]


def test_upload_rules_over_http(hub, doc_space, monkeypatch):
    with httpx2.Client(base_url=base_url(hub)) as c:
        q = {"space": "#uni", "filename": "a.txt"}
        assert c.post("/files", params=q, content=b"x").status_code == 401
        assert c.post("/files", params=q, content=b"x", headers={"Authorization": "Bearer pf_wrong"}).status_code == 401
        assert c.post("/files", params=q, content=b"x", headers=headers(hub, "viewer")).status_code == 403
        assert c.post("/files", params={"filename": "a.txt"}, content=b"x", headers=headers(hub)).status_code == 400
        assert c.post("/files", params={"space": "#nope", "filename": "a.txt"}, content=b"x", headers=headers(hub)).status_code == 404
        assert c.post("/files", params=q, content=b"", headers=headers(hub)).status_code == 400
        monkeypatch.setattr(documents, "MAX_BYTES", 100)
        big = c.post("/files", params=q, content=b"x" * 101, headers=headers(hub))
        assert big.status_code == 400 and "limit" in big.json()["error"]


def test_private_documents_are_invisible_to_other_agents_over_http(hub, doc_space):
    with httpx2.Client(base_url=base_url(hub)) as c:
        made = c.post("/files", params={"space": "#secret", "filename": "a.txt"}, content=b"secret", headers=headers(hub))
        assert c.get(f"/files/{made.json()['id']}", headers=headers(hub)).status_code == 200
        assert c.get(f"/files/{made.json()['id']}", headers=headers(hub, "bob")).status_code == 404
        assert c.post("/files", params={"space": "#secret", "filename": "b.txt"}, content=b"x",
                      headers=headers(hub, "bob")).status_code == 404
        assert c.get("/files/99999", headers=headers(hub)).status_code == 404


async def test_tools_add_and_read_documents(connect, hub, doc_space):
    data = base64.b64encode(make_docx(["Normal distributions are symmetric", "Variance measures spread"])).decode()
    async with connect("alice") as c:
        made = await c.call_tool("doc_add", {"space": "#uni", "filename": "stats.docx", "data_base64": data, "title": "Stats"})
        doc = made.structured_content
        read = (await c.call_tool("doc_read", {"id": doc["id"]})).structured_content
        asked = (await c.call_tool("doc_read", {"id": doc["id"], "query": "variance spread"})).structured_content
        found = (await c.call_tool("search_items", {"query": "variance", "mode": "text"})).structured_content
        bad = await c.call_tool("doc_add", {"space": "#uni", "filename": "x.txt", "data_base64": "***"})
        faked = await c.call_tool("item_create", {"space": "#uni", "body": {"title": "x"}})

    assert doc["body"]["text_status"] == "ok" and "Variance measures spread" in read["text"]
    assert asked["matches"][0]["snippet"].startswith("Normal distributions") or "Variance" in asked["matches"][0]["snippet"]
    assert [r["id"] for r in found["results"]] == [doc["id"]]
    assert bad.is_error and "base64" in error_text(bad)
    assert faked.is_error and "doc_add" in error_text(faked)


async def test_tool_refuses_files_over_the_inline_limit(connect, doc_space, monkeypatch):
    monkeypatch.setattr(documents, "MAX_INLINE", 10)
    async with connect("alice") as c:
        r = await c.call_tool("doc_add", {"space": "#uni", "filename": "a.txt",
                                          "data_base64": base64.b64encode(b"x" * 11).decode()})
    assert r.is_error and "POST" in error_text(r)


# ---------------------------------------------------------------- command line


def run_cli(hub, *args, key="alice"):
    env = {**os.environ, "PUFFERFISH_KEY": hub["keys"][key]}
    return subprocess.run([Path(sys.executable).with_name("pufferfish"), "doc", "--url", hub["url"], *args],
                          env=env, capture_output=True, text=True, timeout=60)


def test_cli_adds_and_fetches_documents(hub, doc_space, tmp_path):
    src = tmp_path / "week1.md"
    src.write_text("# Week 1\nSee [[week2]]")

    added = run_cli(hub, "add", str(src), "--space", "#uni", "--title", "Week one", "--tags", "uni,notes")
    again = run_cli(hub, "add", str(src), "--space", "#uni")
    out = tmp_path / "back.md"
    fetched = run_cli(hub, "get", added.stdout.split("\t")[0], "-o", str(out))
    nope = run_cli(hub, "add", str(src), "--space", "#missing")
    missing_file = run_cli(hub, "add", str(tmp_path / "nothing.pdf"), "--space", "#uni")

    assert added.returncode == 0 and added.stdout.split("\t")[1:] == ["Week one", "stored", "text: ok\n"]
    assert "already there" in again.stdout
    assert fetched.returncode == 0 and out.read_text() == "# Week 1\nSee [[week2]]"
    assert nope.returncode == 1 and "no space" in nope.stderr
    assert missing_file.returncode == 2
    assert run_cli(hub, "add", str(src), "--space", "#uni", key="viewer").returncode == 1
