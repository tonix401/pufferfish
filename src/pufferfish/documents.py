"""Documents: files (PDF, DOCX, PPTX, Markdown, text, anything else) kept on disk, with searchable text.

A document is an item of the built-in type "document" in a list (create one with
`space_create(type="document_list")`). The bytes live in `<database directory>/files/<sha256[:2]>/<sha256>`
(identical files are stored once). The item body holds the metadata; the extracted text is kept in `doc_text`
(out of the body, so listings stay small) and is indexed together with the item, so documents are found by
`search_items` like notes: by words, by meaning, through [[wikilinks]] in Markdown files. Pages (PDF) and
slides (PPTX) are separated by form feeds in the stored text.

Extraction is best effort: PDF needs the optional `pypdf` (extra `documents`); DOCX and PPTX are read with the
standard library; text and Markdown are decoded as UTF-8. A scanned PDF has no text layer and is stored without
text (`text_status: "empty"`); there is no OCR.
"""

from __future__ import annotations

import hashlib
import io
import json
import mimetypes
import os
import re
import secrets
import sqlite3
import zipfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any
from xml.etree import ElementTree as ET

from . import db, errors, items, search, spaces
from .auth import Agent

MAX_BYTES = 50 * 1024 * 1024        # one upload (agents over HTTP and the dashboard)
MAX_INLINE = 5 * 1024 * 1024         # one upload through the doc_add tool (base64 inside a tool call)
MAX_TEXT_CHARS = 4_000_000           # extracted text kept per document
MAX_PAGES = 3000
MAX_XML_BYTES = 64 * 1024 * 1024     # uncompressed size of one XML part of an Office file

MIME = {
    ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".md": "text/markdown", ".markdown": "text/markdown", ".txt": "text/plain",
}
INLINE_MIME = ("application/pdf", "text/plain")  # shown in the browser; everything else is downloaded
TEXT_SUFFIXES = (".md", ".markdown", ".txt")
_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"


@dataclass
class Prepared:
    """An upload that was checked and read, ready to store."""

    filename: str
    mime: str
    data: bytes = field(repr=False)
    sha256: str
    text: str
    pages: int | None
    status: str          # ok | empty | none (type has no text) | unavailable (extractor missing) | error: ...
    title: str
    notes: str | None = None
    tags: list[str] | None = None
    path: str | None = None


# ---------------------------------------------------------------- extraction


def _xml(zf: zipfile.ZipFile, name: str) -> ET.Element:
    info = zf.getinfo(name)
    if info.file_size > MAX_XML_BYTES:
        raise ValueError(f"{name} is too large")
    raw = zf.read(name)
    if b"<!DOCTYPE" in raw[:2048].upper() or b"<!ENTITY" in raw[:4096].upper():
        raise ValueError(f"{name} declares entities")
    return ET.fromstring(raw)


def _paragraphs(root: ET.Element, para: str, run: str) -> list[str]:
    return ["".join(t.text or "" for t in p.iter(run)) for p in root.iter(para)]


def _docx(data: bytes) -> tuple[str, int | None]:
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        root = _xml(zf, "word/document.xml")
    return "\n".join(_paragraphs(root, _W + "p", _W + "t")), None


def _slide_no(name: str) -> int:
    m = re.search(r"(\d+)\.xml$", name)
    return int(m.group(1)) if m else 0


def _pptx(data: bytes) -> tuple[str, int | None]:
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        slides = sorted((n for n in zf.namelist() if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)), key=_slide_no)
        pages = ["\n".join(x for x in _paragraphs(_xml(zf, n), _A + "p", _A + "t") if x) for n in slides[:MAX_PAGES]]
    return "\f".join(pages), len(pages)


def _pdf(data: bytes) -> tuple[str, int | None]:
    from pypdf import PdfReader  # optional dependency, imported when needed

    reader = PdfReader(io.BytesIO(data))
    if reader.is_encrypted and not reader.decrypt(""):
        raise ValueError("the PDF is password protected")
    pages = [(page.extract_text() or "") for page in reader.pages[:MAX_PAGES]]
    return "\f".join(pages), len(pages)


def extract(filename: str, data: bytes) -> tuple[str, int | None, str]:
    """(text, page count or None, status) for a file. Never raises."""
    suffix = PurePosixPath(filename.lower()).suffix
    try:
        if suffix == ".pdf":
            try:
                text, pages = _pdf(data)
            except ImportError:
                return "", None, "unavailable"
        elif suffix == ".docx":
            text, pages = _docx(data)
        elif suffix == ".pptx":
            text, pages = _pptx(data)
        elif suffix in TEXT_SUFFIXES:
            text, pages = data.decode("utf-8", errors="replace"), None
        else:
            return "", None, "none"
    except Exception as e:  # noqa: BLE001  (corrupt file, encrypted, hostile XML ...: store it anyway)
        return "", None, f"error: {type(e).__name__}: {str(e)[:120]}"
    text = text.replace("\r\n", "\n").replace("\x00", "")
    if len(text) > MAX_TEXT_CHARS:
        text = text[:MAX_TEXT_CHARS]
    return text, pages, "ok" if text.replace("\f", "").strip() else "empty"


# ---------------------------------------------------------------- storing


def clean_filename(name: str) -> str:
    name = PurePosixPath(name.replace("\\", "/")).name
    name = re.sub(r"[\x00-\x1f\x7f]", "", name).strip().lstrip(".")
    if not name:
        raise errors.Invalid("a filename is needed (e.g. lecture3.pdf)")
    return name[:200]


def prepare(
    filename: str, data: bytes, *, title: str | None = None, notes: str | None = None,
    tags: list[str] | None = None, path: str | None = None, max_bytes: int | None = None,
) -> Prepared:
    """Check an upload and read its text. Slow for big files: call it outside the database lock."""
    limit = MAX_BYTES if max_bytes is None else max_bytes
    filename = clean_filename(filename)
    if not data:
        raise errors.Invalid("the file is empty")
    if len(data) > limit:
        raise errors.Invalid(f"the file is {len(data) // 1024} KiB; the limit is {limit // 1024} KiB")
    suffix = PurePosixPath(filename.lower()).suffix
    mime = MIME.get(suffix) or mimetypes.guess_type(filename)[0] or "application/octet-stream"
    text, pages, status = extract(filename, data)
    title = (title or "").strip() or PurePosixPath(filename).stem
    return Prepared(filename=filename, mime=mime, data=data, sha256=hashlib.sha256(data).hexdigest(), text=text,
                    pages=pages, status=status, title=title[:500], notes=(notes or None), tags=tags or None,
                    path=(path.strip().strip("/") if path and path.strip() else None))


def blob_path(files_dir: Path, sha256: str) -> Path:
    return files_dir / sha256[:2] / sha256


def store_file(files_dir: Path, p: Prepared) -> None:
    """Write the bytes (once per distinct content). Atomic: a half-written file is never visible."""
    target = blob_path(files_dir, p.sha256)
    if target.exists():
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".tmp-{secrets.token_hex(6)}")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(p.data)
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)


def _doc_list(conn: sqlite3.Connection, agent: Agent, space: str, override: bool) -> sqlite3.Row:
    srow = spaces.find_shared(conn, agent, space, any_visibility=override)
    if srow["type"] != "list" or srow["item_type"] != "document":
        raise errors.Invalid(f"{space} is not a document list: create one with space_create(type=\"document_list\")")
    if not override:
        spaces.require_write(conn, agent, srow["id"], space)
    return srow


def add(
    conn: sqlite3.Connection, agent: Agent, space: str, p: Prepared, *, files_dir: Path, override_acl: bool = False,
) -> dict[str, Any]:
    """Create the document item (after store_file). The same file in the same list returns the existing item
    with duplicate=true. override_acl: the dashboard administrator may write to any list."""
    if not blob_path(files_dir, p.sha256).exists():
        raise errors.Invalid("the file was not stored")
    with db.tx(conn):
        srow = _doc_list(conn, agent, space, override_acl)
        dup = conn.execute(f"{items._SELECT} WHERE i.space_id = ? AND json_extract(i.body, '$.sha256') = ?",
                           (srow["id"], p.sha256)).fetchone()
        if dup is not None:
            return {**items.as_item(dup), "duplicate": True}
        body: dict[str, Any] = {"title": p.title, "filename": p.filename, "mime": p.mime, "size": len(p.data),
                                "sha256": p.sha256, "text_status": p.status}
        for k, v in (("pages", p.pages), ("notes", p.notes), ("tags", p.tags), ("path", p.path)):
            if v:
                body[k] = v
        iid = items.insert(conn, agent, srow, "document", body, action="doc.add")
        conn.execute("INSERT INTO doc_text (item_id, text, pages) VALUES (?, ?, ?)", (iid, p.text, p.pages))
        row = conn.execute(f"{items._SELECT} WHERE i.id = ?", (iid,)).fetchone()
        return {**items.as_item(row), "duplicate": False}


# ---------------------------------------------------------------- reading


def _doc_row(conn: sqlite3.Connection, agent: Agent | None, item_id: int) -> sqlite3.Row:
    vis, params = search._visible(agent)
    row = conn.execute(f"{items._SELECT} WHERE i.id = :id AND s.item_type = 'document' AND {vis}",
                       {**params, "id": item_id}).fetchone()
    if row is None:
        raise errors.NotFound(f"no document {item_id}")
    return row


def file_info(conn: sqlite3.Connection, agent: Agent | None, item_id: int, files_dir: Path) -> tuple[Path, str, str]:
    """(path on disk, filename, mime) of a visible document."""
    body = json.loads(_doc_row(conn, agent, item_id)["body"])
    path = blob_path(files_dir, body["sha256"])
    if not path.is_file():
        raise errors.NotFound(f"the file of document {item_id} is missing on disk")
    return path, body["filename"], body["mime"]


def _words(text: str) -> list[str]:
    return [w for w in re.findall(r"\w+", text.lower()) if len(w) > 2 and w not in search.STOPWORDS]


def _page_snippet(page: str, words: set[str], n: int = 240) -> str:
    low = page.lower()
    hits = [low.find(w) for w in words if w in low]
    start = max(0, min(hits) - 60) if hits else 0
    return re.sub(r"\s+", " ", page[start:start + n]).strip()


def read(
    conn: sqlite3.Connection, agent: Agent | None, item_id: int, *, page: int | None = None, query: str | None = None,
    offset: int = 0, limit: int = 20000,
) -> dict[str, Any]:
    """The text of a document: one page (1-based), the pages that best match a query, or a slice of it all."""
    row = _doc_row(conn, agent, item_id)
    meta = items.as_item(row)
    t = conn.execute("SELECT text FROM doc_text WHERE item_id = ?", (item_id,)).fetchone()
    text = t["text"] if t else ""
    pages = text.split("\f") if "\f" in text else [text]
    out: dict[str, Any] = {"id": item_id, "title": meta["body"]["title"], "filename": meta["body"]["filename"],
                           "pages": len(pages) if meta["body"].get("pages") else None,
                           "text_status": meta["body"].get("text_status"), "chars": len(text),
                           "download": f"/files/{item_id}"}
    limit = max(1, min(limit, 100_000))
    if query:
        words = set(_words(query))
        scored = []
        for no, pg in enumerate(pages, 1):
            low = pg.lower()
            score = sum(min(low.count(w), 5) for w in words)
            if score:
                scored.append((score, no, pg))
        scored.sort(key=lambda s: (-s[0], s[1]))
        out["matches"] = [{"page": no, "score": sc, "snippet": _page_snippet(pg, words)} for sc, no, pg in scored[:8]]
    elif page is not None:
        if not 1 <= page <= len(pages):
            raise errors.Invalid(f"page {page} does not exist; the document has {len(pages)}")
        out.update(page=page, text=pages[page - 1][:100_000])
    else:
        offset = max(0, offset)
        out.update(offset=offset, text=text[offset:offset + limit].replace("\f", "\n\n--- page break ---\n\n"),
                   next_offset=offset + limit if offset + limit < len(text) else None)
    return out
