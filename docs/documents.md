# Documents

Store files (lecture slides, papers, essays, notes) next to everything else. PDF, DOCX, PPTX, Markdown and text
files are read, so they are found by `search_items` by content, by words and by meaning, like notes.

## Set up a list

```
space_create(name="uni", type="document_list")                     # public
space_create(name="uni-private", type="document_list", visibility="private", members={"claude-code": "writer"})
```

A document list is a list whose items have the built-in type `document`. Public and private work as for every
list (private: members only, roles owner / writer / reader).

## Adding files

| way | for |
|---|---|
| Dashboard, *Upload* page | you: choose or drop files, pick the list, optional folder, tags, notes |
| `pufferfish doc add FILE... --space '#uni' [--title T] [--path uni/ml] [--tags a,b] [--notes N]` | agents and scripts with a shell; key from `$PUFFERFISH_KEY`, server from `--url`/`$PUFFERFISH_URL` |
| `POST /files?space=%23uni&filename=x.pdf[&title=&notes=&tags=&path=]` with the raw file as body and `Authorization: Bearer <key>` | anything that can speak HTTP; needs the write scope; 201 = stored, 200 = the same file was already in that list |
| MCP tool `doc_add(space, filename, data_base64, ...)` | small files (up to 5 MB) from agents without a shell |

Up to 50 MB per file (`documents.MAX_BYTES`). Adding the same file twice to a list returns the existing item
(`duplicate: true`); the bytes are stored once per distinct content even across lists. There is no delete: like
every item, documents can only be archived with their list.

## Reading

- `search_items(query)` finds documents among everything else (`path` in the result is the folder path or file name).
- `doc_read(id, page=3)` returns one page or slide; `doc_read(id, query="gradient descent")` returns the pages that
  match best, with snippets; `doc_read(id)` returns the text in slices (`next_offset`).
- `GET /files/<id>` (bearer key, read scope) or `pufferfish doc get <id> [-o out]` returns the original file.
- The dashboard item page shows the file with a download link, a find-in-document box and the text page by page,
  with working `[[wikilinks]]` for Markdown files; plus related documents and backlinks like any note.

## What is read

| type | text | pages |
|---|---|---|
| `.pdf` | text layer via `pypdf` (extra `documents`; the Docker image has it) | one per PDF page |
| `.docx` | paragraphs of the main body (standard library) | none |
| `.pptx` | text of every slide, in slide order (standard library) | one per slide |
| `.md`, `.markdown`, `.txt` | UTF-8 | none |
| anything else | stored, no text (`text_status: "none"`) | none |

`text_status` on the item says what happened: `ok`, `empty` (no text found: a scanned PDF; there is no OCR),
`unavailable` (PDF without `pypdf`) or `error: ...` (corrupt, password protected). The file is stored in every case.
Text is capped at 4 million characters per document, 3000 pages. Office files with XML entity declarations are
refused as text (not as files).

## Where things live

- The bytes: `<database directory>/files/<sha256[:2]>/<sha256>`, mode 0600. In Docker that is the `/data` volume.
  **Back up the `files` directory together with the database**; the database alone has the text and metadata but not
  the originals.
- Metadata: the item body (`title`, `filename`, `mime`, `size`, `sha256`, `pages`, `text_status`, optional `path`,
  `notes`, `tags`). `title`, `notes`, `tags` and `path` can be changed with `item_update`; the others describe the
  file and cannot. `item_create` is refused in document lists.
- Text: table `doc_text`, outside the item body so listings stay small. It is the source of the search index.

## Security

- Files are served with `X-Content-Type-Options: nosniff`, `Cache-Control: no-store` and a CSP of
  `sandbox; default-src 'none'`. Only PDF and plain text open in the browser; everything else downloads. A hostile
  HTML upload cannot run script in the dashboard's origin.
- The dashboard upload is its first write. It needs the signed-in session, the session's CSRF token in
  `X-CSRF-Token` and an `Origin` header equal to the public URL. It writes as `ui:<user>` (visible in history and
  audit), may write to any document list, and goes through the same checks as every other upload.
- Uploads are read into memory (at most the size limit) and refused early on `Content-Length`. Put a body-size limit
  on a reverse proxy if the server is exposed.

## Search and the index

Documents use the same index as notes: BM25 over title, file name, notes, tags and the whole text; semantic search
over chunks of the text (up to 400 chunks per item, about 480 000 characters), so a passage deep in a long PDF is
found by meaning. Result snippets show the matching passage. `doc_read(query=...)` then finds the page.
A long document costs embedding time: potion-base-8M does a 300-page PDF in about a second, a transformer model takes
minutes. Upload and search index are updated before the call returns.
