"""Search and links over items: full-text (FTS5), semantic (embeddings) and a wikilink graph.

The index is derived data. `sync` makes it match the items table (by item version), so it can
be dropped and rebuilt at any time (`pufferfish reindex`) and no write path has to know about it.

What is indexed: every item of a list (not jobs, not process steps). Its text is all string values of
the body. A `[[target]]` / `[[target|label]]` / `[[target#heading]]` anywhere in that text is a link
(code spans and fenced code are ignored). A link resolves to an item whose `path` (or any trailing part
of it), `title` or `name` equals the target, ignoring case and a trailing ".md" - like Obsidian.
Same-space matches win, then the shortest path match, then the oldest item.

Ranking: BM25 (whole item) and semantic similarity (best chunk of the item) are fused by reciprocal rank
fusion or a weighted sum of normalised scores; the link graph can then pull in notes linked from the best
hits (personalized PageRank). Defaults are in `DEFAULTS`.
"""

from __future__ import annotations

import json
import re
import sqlite3
from typing import Any

from . import db, embed, errors, spaces
from .auth import Agent

WIKILINK = re.compile(r"\[\[([^\[\]\n|#^]+?)(?:[#^][^\[\]\n|]*)?(?:\|[^\[\]\n]*)?\]\]")
_CODE = re.compile(r"```.*?```|~~~.*?~~~|`[^`\n]*`", re.S)
INDEXABLE = "s.type = 'list' AND s.item_type != 'job'"
BATCH = 200
RRF_K = 60
MIN_SIMILARITY = 0.2  # default floor for semantic hits: cosine ranks, but near-zero matches are noise
MODES = ("hybrid", "text", "semantic")
FUSIONS = ("rrf", "weighted")
# Server-wide ranking defaults; each search call can override them. Chosen with scripts/eval_search.py.
DEFAULTS: dict[str, Any] = {"fusion": "weighted", "alpha": 0.6, "expand": 0.0}
SEEDS = 5         # best hits that the graph expansion starts from
PPR_DAMPING = 0.5
CENTER_MIN_DOCS = 10  # the mean direction of fewer documents says nothing
SUGGEST_MIN = 0.5  # default similarity for suggesting a link between two unlinked items


# ---------------------------------------------------------------- extraction


def norm(ref: str) -> str:
    """Normal form of a link target or path: no .md, single spaces, no outer slashes, case-folded."""
    ref = re.sub(r"\.md$", "", ref.strip().replace("\\", "/"), flags=re.I)
    return re.sub(r"\s+", " ", ref).strip("/ ").casefold()


def _strings(value: Any, out: list[str]) -> None:
    if isinstance(value, str):
        out.append(value)
    elif isinstance(value, list):
        for v in value:
            _strings(v, out)
    elif isinstance(value, dict):
        for v in value.values():
            _strings(v, out)


NOT_TEXT = frozenset({"sha256", "mime", "text_status"})  # metadata of documents: no words in it


def text_of(body: dict[str, Any]) -> str:
    parts: list[str] = []
    _strings({k: v for k, v in body.items() if k not in NOT_TEXT}, parts)
    return "\n".join(parts)


def text_for(conn: sqlite3.Connection, item_id: int, body: dict[str, Any]) -> str:
    """Everything searchable about an item: its body text plus, for documents, the text of the file."""
    text = text_of(body)
    row = conn.execute("SELECT text FROM doc_text WHERE item_id = ?", (item_id,)).fetchone()
    return f"{text}\n\n{row[0].replace(chr(12), chr(10) * 2)}" if row else text


def title_of(body: dict[str, Any], fallback: str = "") -> str:
    for k in ("title", "name"):
        if isinstance(body.get(k), str) and body[k].strip():
            return body[k].strip()
    path = body.get("path")
    if isinstance(path, str) and path.strip():
        return re.sub(r"\.md$", "", path.strip().rsplit("/", 1)[-1], flags=re.I)
    return fallback


def keys_of(body: dict[str, Any]) -> dict[str, int]:
    """Names this item can be linked by, with a rank (lower = better): the full path, shorter path
    suffixes, then its title/name."""
    keys: dict[str, int] = {}
    path = body.get("path")
    if isinstance(path, str) and norm(path):
        segs = norm(path).split("/")
        for i in range(len(segs)):
            keys.setdefault("/".join(segs[i:]), i)
    for k in ("title", "name"):
        if isinstance(body.get(k), str) and norm(body[k]):
            keys.setdefault(norm(body[k]), 1)
    if isinstance(body.get("filename"), str) and norm(body["filename"]):
        keys.setdefault(norm(body["filename"]), 2)
    return keys


def links_in(text: str) -> dict[str, str]:
    """{target as written: normal key} for every wikilink outside code."""
    out: dict[str, str] = {}
    for m in WIKILINK.finditer(_CODE.sub("", text)):
        target = re.sub(r"\s+", " ", m.group(1).strip())
        if norm(target):
            out.setdefault(target, norm(target))
    return out


# ---------------------------------------------------------------- indexing


def sync(conn: sqlite3.Connection, embedder: embed.Embedder | None = None) -> int:
    """Bring the index up to date with the items table. Returns how many items were (re)indexed."""
    done = 0
    while True:
        rows = conn.execute(
            "SELECT i.id, i.version, i.body FROM items i JOIN spaces s ON s.id = i.space_id"
            " LEFT JOIN item_index x ON x.item_id = i.id AND x.version = i.version"
            f" WHERE x.item_id IS NULL AND {INDEXABLE} ORDER BY i.id LIMIT {BATCH}"
        ).fetchall()
        if not rows:
            break
        with db.tx(conn):
            for r in rows:
                _index(conn, r["id"], r["version"], json.loads(r["body"]))
        done += len(rows)
    if embedder is not None:
        _sync_vectors(conn, embedder)
    return done


def _index(conn: sqlite3.Connection, item_id: int, version: int, body: dict[str, Any]) -> None:
    text = text_for(conn, item_id, body)
    conn.execute("DELETE FROM item_fts WHERE rowid = ?", (item_id,))
    conn.execute("INSERT INTO item_fts (rowid, title, text) VALUES (?, ?, ?)",
                 (item_id, title_of(body), text))
    conn.execute("DELETE FROM item_keys WHERE item_id = ?", (item_id,))
    conn.executemany("INSERT INTO item_keys (item_id, key, rank) VALUES (?, ?, ?)",
                     [(item_id, k, rank) for k, rank in keys_of(body).items()])
    conn.execute("DELETE FROM item_links WHERE src_id = ?", (item_id,))
    conn.executemany("INSERT INTO item_links (src_id, target, key) VALUES (?, ?, ?)",
                     [(item_id, t, k) for t, k in links_in(text).items()])
    conn.execute("INSERT OR REPLACE INTO item_index (item_id, version) VALUES (?, ?)", (item_id, version))


def _sync_vectors(conn: sqlite3.Connection, embedder: embed.Embedder) -> None:
    """One vector per chunk of every indexed item, for the embedder's model. Rows of other models are dropped."""
    if conn.execute("SELECT 1 FROM item_chunks WHERE model != ? LIMIT 1", (embedder.name,)).fetchone():
        with db.tx(conn):
            conn.execute("DELETE FROM item_chunks WHERE model != ?", (embedder.name,))
    while True:
        rows = conn.execute(
            "SELECT i.id, i.version, i.body FROM items i JOIN item_index x ON x.item_id = i.id AND x.version = i.version"
            " WHERE NOT EXISTS (SELECT 1 FROM item_chunks c WHERE c.item_id = i.id AND c.version = i.version"
            " AND c.model = ?) ORDER BY i.id LIMIT 25", (embedder.name,)
        ).fetchall()
        if not rows:
            return
        made: list[tuple[int, str, int, int, bytes]] = []
        for r in rows:
            body = json.loads(r["body"])
            vecs = embed.embed_chunks(embedder, title_of(body), text_for(conn, r["id"], body))
            # an item without any text still gets one (empty) row, so it counts as done
            made += [(r["id"], embedder.name, no, r["version"], v.tobytes() if any(v) else b"")
                     for no, v in enumerate(vecs)] or [(r["id"], embedder.name, 0, r["version"], b"")]
        with db.tx(conn):
            conn.executemany("DELETE FROM item_chunks WHERE item_id = ? AND model = ?",
                             sorted({(m[0], m[1]) for m in made}))
            conn.executemany(
                "INSERT INTO item_chunks (item_id, model, chunk_no, version, vec) VALUES (?, ?, ?, ?, ?)", made)


def rebuild(conn: sqlite3.Connection, embedder: embed.Embedder | None = None) -> int:
    """Drop the whole index and build it again."""
    with db.tx(conn):
        for t in ("item_index", "item_fts", "item_keys", "item_links", "item_chunks"):
            conn.execute(f"DELETE FROM {t}")
    return sync(conn, embedder)


# ---------------------------------------------------------------- vectors


def _load_chunks(conn: sqlite3.Connection, vis: str, params: dict[str, Any], model: str):
    """(item ids, chunk numbers, matrix) of all visible chunk vectors of a model. Needs numpy (any embedder brings it)."""
    import numpy as np

    rows = conn.execute(
        "SELECT c.item_id, c.chunk_no, c.vec FROM item_chunks c JOIN items i ON i.id = c.item_id"
        f" JOIN spaces s ON s.id = i.space_id WHERE c.model = :m AND c.vec != x'' AND {vis}", {**params, "m": model}
    ).fetchall()
    if not rows:
        return np.zeros(0, dtype=np.int64), np.zeros(0, dtype=np.int64), np.zeros((0, 1), dtype=np.float32)
    ids = np.array([r[0] for r in rows], dtype=np.int64)
    nos = np.array([r[1] for r in rows], dtype=np.int64)
    mat = np.frombuffer(b"".join(r[2] for r in rows), dtype=np.float32).reshape(len(rows), -1)
    return ids, nos, mat


def _best_chunks(conn: sqlite3.Connection, vis: str, params: dict[str, Any], model: str, qv) -> dict[int, tuple[float, int]]:
    """{item id: (similarity of its best chunk, that chunk's number)}, best first."""
    import numpy as np

    ids, nos, mat = _load_chunks(conn, vis, params, model)
    if not len(ids):
        return {}
    sims = mat @ np.asarray(qv, dtype=np.float32)
    best: dict[int, tuple[float, int]] = {}
    for idx in np.argsort(-sims):
        best.setdefault(int(ids[idx]), (float(sims[idx]), int(nos[idx])))
    return best


def _doc_vectors(conn: sqlite3.Connection, vis: str, params: dict[str, Any], model: str, center: bool = True):
    """(item ids, unit matrix): one vector per item, the mean of its chunk vectors."""
    import numpy as np

    ids, _, mat = _load_chunks(conn, vis, params, model)
    if not len(ids):
        return [], np.zeros((0, 1), dtype=np.float32)
    uniq, inv = np.unique(ids, return_inverse=True)
    sums = np.zeros((len(uniq), mat.shape[1]), dtype=np.float32)
    np.add.at(sums, inv, mat)
    norms = np.linalg.norm(sums, axis=1, keepdims=True)
    norms[norms == 0] = 1
    docs = sums / norms
    if center and len(docs) >= CENTER_MIN_DOCS:
        # embeddings share a common direction, so every pair looks alike; remove it before comparing documents
        docs = docs - docs.mean(axis=0)
        norms = np.linalg.norm(docs, axis=1, keepdims=True)
        norms[norms == 0] = 1
        docs = docs / norms
    return uniq.tolist(), docs


# ---------------------------------------------------------------- searching


def _visible(agent: Agent | None) -> tuple[str, dict[str, Any]]:
    """SQL for "this space may be seen". agent=None is the administrator's view: everything, archived too."""
    if agent is None:
        return "i.status IS NOT 'archived'", {}
    return f"s.archived = 0 AND i.status IS NOT 'archived' AND {spaces.VISIBLE}", {"me": agent.name}


def _scoped(agent: Agent | None, space: str | None) -> tuple[str, dict[str, Any]]:
    vis, params = _visible(agent)
    if space is not None:
        params["space"] = space.lstrip("#")
        vis += " AND s.name = :space"
    return vis, params


STOPWORDS = frozenset(
    "a an and are as at be but by do does for from how i if in is it me my of on or so that the this to was we what "
    "when where which who why will with you your".split())


def _fts_query(query: str) -> str | None:
    """Words OR-ed together and ranked by BM25. Stopwords are dropped (unless the query is only stopwords)."""
    words = re.findall(r"\w+", query)
    words = ([w for w in words if w.lower() not in STOPWORDS] or words)[:12]
    return " OR ".join(f'"{w}"*' if len(w) > 2 else f'"{w}"' for w in words) or None


def _snippet(text: str, n: int = 200) -> str:
    text = re.sub(r"^---\n.*?\n---\n", "", text, flags=re.S)  # frontmatter
    return re.sub(r"\s+", " ", text).strip()[:n]


def _minmax(scores: dict[int, float]) -> dict[int, float]:
    if not scores:
        return {}
    lo, hi = min(scores.values()), max(scores.values())
    return {k: (v - lo) / (hi - lo) if hi > lo else 1.0 for k, v in scores.items()}


def _ppr(adj: dict[int, set[int]], seeds: dict[int, float], damping: float = PPR_DAMPING, iters: int = 30) -> dict[int, float]:
    """Personalized PageRank: where a random walk that keeps jumping back to the seeds ends up."""
    total = sum(seeds.values())
    if total <= 0:
        return {}
    restart = {k: v / total for k, v in seeds.items()}
    p = dict(restart)
    for _ in range(iters):
        nxt = {k: (1 - damping) * v for k, v in restart.items()}
        for u, mass in p.items():
            nb = adj.get(u)
            if nb:
                share = damping * mass / len(nb)
                for w in nb:
                    nxt[w] = nxt.get(w, 0.0) + share
            else:  # dead end: back to the seeds
                for k, v in restart.items():
                    nxt[k] = nxt.get(k, 0.0) + damping * mass * v
        p = nxt
    return p


KIND_TYPES = {"note": ("note",), "document": ("document",), "task": ("todo", "job")}


def run_search(
    conn: sqlite3.Connection, agent: Agent | None, query: str, *, mode: str = "hybrid", space: str | None = None,
    limit: int = 10, embedder: embed.Embedder | None = None, fusion: str | None = None,
    alpha: float | None = None, expand: float | None = None, kinds: list[str] | None = None,
) -> dict[str, Any]:
    """Rank items for a query. kinds narrows to note | document | task (or any item type name).

    hybrid fuses the text and semantic rankings: fusion "rrf" (reciprocal rank fusion) or "weighted"
    (alpha * semantic + (1 - alpha) * text, both min-max normalised). expand > 0 adds that weight of
    personalized PageRank from the best hits over the link graph, so notes linked from them surface.
    """
    fusion = fusion or str(DEFAULTS["fusion"])
    alpha = float(DEFAULTS["alpha"]) if alpha is None else float(alpha)
    expand = float(DEFAULTS["expand"]) if expand is None else float(expand)
    if mode not in MODES:
        raise errors.Invalid(f"unknown mode {mode!r}; valid: {', '.join(MODES)}")
    if fusion not in FUSIONS:
        raise errors.Invalid(f"unknown fusion {fusion!r}; valid: {', '.join(FUSIONS)}")
    if not query.strip():
        raise errors.Invalid("query is empty")
    if mode == "semantic" and embedder is None:
        raise errors.Invalid("semantic search is not enabled on this server (it needs an embedder: see --embedder)")
    limit = max(1, min(limit, 50))
    sync(conn, embedder)
    vis, params = _scoped(agent, space)
    if kinds:
        types = sorted({t for k in kinds for t in KIND_TYPES.get(k, (k,))})
        vis += " AND s.item_type IN (" + ",".join(f":kind{n}" for n in range(len(types))) + ")"
        params = {**params, **{f"kind{n}": t for n, t in enumerate(types)}}
    pool = max(limit * 5, 50)

    text_hits: dict[int, dict[str, Any]] = {}
    if mode in ("hybrid", "text") and (expr := _fts_query(query)):
        for r in conn.execute(
            "SELECT f.rowid AS id, bm25(item_fts, 8.0, 1.0) AS score, snippet(item_fts, -1, '«', '»', '…', 24) AS snip"
            " FROM item_fts f JOIN items i ON i.id = f.rowid JOIN spaces s ON s.id = i.space_id"
            f" WHERE item_fts MATCH :q AND {vis} ORDER BY score LIMIT :n", {**params, "q": expr, "n": pool}
        ):
            text_hits[r["id"]] = {"snippet": r["snip"], "score": -r["score"]}  # bm25() is lower = better
    ranked_text = list(text_hits)

    sem: dict[int, float] = {}
    best_chunk: dict[int, int] = {}
    if mode in ("hybrid", "semantic") and embedder is not None and (qv := embed.embed_query(embedder, query)) is not None:
        floor = getattr(embedder, "min_similarity", MIN_SIMILARITY)
        for iid, (sim, no) in _best_chunks(conn, vis, params, embedder.name, qv).items():
            if sim >= floor:
                sem[iid], best_chunk[iid] = sim, no
    ranked_sem = sorted(sem, key=lambda i: -sem[i])[:pool]

    fused: dict[int, float] = {}
    if fusion == "rrf":
        for ranking in (ranked_text, ranked_sem):
            for pos, iid in enumerate(ranking):
                fused[iid] = fused.get(iid, 0.0) + 1.0 / (RRF_K + pos + 1)
    else:
        tn = _minmax({i: text_hits[i]["score"] for i in ranked_text})
        sn = _minmax({i: sem[i] for i in ranked_sem})
        both = bool(tn) and bool(sn)
        for iid in set(tn) | set(sn):
            fused[iid] = alpha * sn.get(iid, 0.0) + (1 - alpha) * tn.get(iid, 0.0) if both else tn.get(iid, sn.get(iid, 0.0))

    linked: set[int] = set()
    if expand > 0 and fused:
        top = sorted(fused, key=lambda i: -fused[i])[:SEEDS]
        peak = fused[top[0]] or 1.0
        ppr = _ppr(_adjacency(conn, vis, params), {i: fused[i] / peak for i in top})
        ppr_peak = max(ppr.values(), default=0.0) or 1.0
        base = {i: v / peak for i, v in fused.items()}
        fused = {i: base.get(i, 0.0) + expand * ppr.get(i, 0.0) / ppr_peak for i in set(base) | set(ppr)}
        linked = {i for i in fused if i not in text_hits and i not in sem}
    top = sorted(fused, key=lambda i: -fused[i])[:limit]

    results = []
    for iid in top:
        row = conn.execute(
            "SELECT i.id, i.body, i.status, s.name AS space FROM items i JOIN spaces s ON s.id = i.space_id WHERE i.id = ?",
            (iid,)).fetchone()
        body = json.loads(row["body"])
        found = [k for k, hit in (("text", iid in text_hits), ("semantic", iid in sem), ("link", iid in linked)) if hit]
        snippet = text_hits.get(iid, {}).get("snippet")
        if not snippet and iid in best_chunk:
            pieces = embed.chunks(text_for(conn, iid, body))
            snippet = _snippet(pieces[best_chunk[iid]]) if best_chunk[iid] < len(pieces) else None
        results.append({
            "id": iid, "space": "#" + row["space"], "title": title_of(body, f"item {iid}"),
            "path": body.get("path") or body.get("filename"),
            "snippet": snippet or _snippet(text_for(conn, iid, body)),
            "score": round(fused[iid], 5), "found_by": found,
            **({"similarity": round(sem[iid], 3)} if iid in sem else {}),
        })
    return {"query": query, "mode": mode, "semantic_enabled": embedder is not None, "results": results}


# ---------------------------------------------------------------- links


def _pick(cands: list[sqlite3.Row] | list[tuple[int, int, int]], space_id: int) -> int | None:
    """Best of several items a link could mean: same space, then best key rank, then oldest."""
    if not cands:
        return None
    return min(cands, key=lambda c: (c[1] != space_id, c[2], c[0]))[0]


def _resolve(conn: sqlite3.Connection, agent: Agent | None, space_id: int, key: str) -> int | None:
    vis, params = _visible(agent)
    rows = conn.execute(
        "SELECT i.id, i.space_id, k.rank FROM item_keys k JOIN items i ON i.id = k.item_id"
        f" JOIN spaces s ON s.id = i.space_id WHERE k.key = :k AND {vis}", {**params, "k": key}).fetchall()
    return _pick([(r[0], r[1], r[2]) for r in rows], space_id)


def _brief(conn: sqlite3.Connection, item_id: int) -> dict[str, Any]:
    row = conn.execute("SELECT i.id, i.body, s.name AS space, s.id AS space_id FROM items i"
                       " JOIN spaces s ON s.id = i.space_id WHERE i.id = ?", (item_id,)).fetchone()
    body = json.loads(row["body"])
    return {"id": row["id"], "space": "#" + row["space"], "title": title_of(body, f"item {item_id}"),
            "path": body.get("path") or body.get("filename")}


def find(conn: sqlite3.Connection, agent: Agent | None, ref: str | int, space: str | None = None) -> int:
    """An item id from an id, or a title/path ("Host System", "reference/Host System.md")."""
    sync(conn)
    if isinstance(ref, int) or str(ref).strip().isdigit():
        iid = int(ref)
        vis, params = _visible(agent)
        if conn.execute(f"SELECT 1 FROM items i JOIN spaces s ON s.id = i.space_id WHERE i.id = :id AND {vis}",
                        {**params, "id": iid}).fetchone():
            return iid
        raise errors.NotFound(f"no item {iid}")
    vis, params = _scoped(agent, space)
    rows = conn.execute(
        "SELECT i.id, i.space_id, k.rank FROM item_keys k JOIN items i ON i.id = k.item_id"
        f" JOIN spaces s ON s.id = i.space_id WHERE k.key = :k AND {vis}", {**params, "k": norm(str(ref))}).fetchall()
    if not rows:
        raise errors.NotFound(f"no item called {ref!r}" + (f" in {space}" if space else ""))
    return min(rows, key=lambda r: (r[2], r[0]))[0]


def links(conn: sqlite3.Connection, agent: Agent | None, item_id: int) -> dict[str, Any]:
    """What an item links to (resolved or not) and what links to it."""
    sync(conn)
    vis, params = _visible(agent)
    row = conn.execute(f"SELECT i.id, i.space_id FROM items i JOIN spaces s ON s.id = i.space_id WHERE i.id = :id AND {vis}",
                       {**params, "id": item_id}).fetchone()
    if row is None:
        raise errors.NotFound(f"no item {item_id}")
    outgoing = []
    for l in conn.execute("SELECT target, key FROM item_links WHERE src_id = ? ORDER BY target", (item_id,)):
        dst = _resolve(conn, agent, row["space_id"], l["key"])
        outgoing.append({"target": l["target"], "item": _brief(conn, dst) if dst is not None else None})
    mine = [r["key"] for r in conn.execute("SELECT key FROM item_keys WHERE item_id = ?", (item_id,))]
    back: dict[int, dict[str, Any]] = {}
    if mine:
        marks = ",".join("?" * len(mine))
        for l in conn.execute(
            f"SELECT l.src_id, l.key, i.space_id FROM item_links l JOIN items i ON i.id = l.src_id WHERE l.key IN ({marks})",
            mine,
        ):
            if l["src_id"] != item_id and l["src_id"] not in back and _visible_item(conn, agent, l["src_id"]) \
                    and _resolve(conn, agent, l["space_id"], l["key"]) == item_id:
                back[l["src_id"]] = _brief(conn, l["src_id"])
    return {"item": _brief(conn, item_id), "outgoing": outgoing,
            "backlinks": sorted(back.values(), key=lambda b: b["title"].casefold())}


def _visible_item(conn: sqlite3.Connection, agent: Agent | None, item_id: int) -> bool:
    vis, params = _visible(agent)
    return conn.execute(f"SELECT 1 FROM items i JOIN spaces s ON s.id = i.space_id WHERE i.id = :id AND {vis}",
                        {**params, "id": item_id}).fetchone() is not None


def _edges(conn: sqlite3.Connection, vis: str, params: dict[str, Any]) -> tuple[set[tuple[int, int]], list[tuple[int, str]]]:
    """Resolved links between visible items as (source, target) pairs, and the dangling ones as (source, text)."""
    keymap: dict[str, list[tuple[int, int, int]]] = {}
    space_of: dict[int, int] = {}
    for r in conn.execute(
        "SELECT k.item_id, k.key, k.rank, i.space_id FROM item_keys k JOIN items i ON i.id = k.item_id"
        f" JOIN spaces s ON s.id = i.space_id WHERE {vis}", params
    ):
        keymap.setdefault(r["key"], []).append((r["item_id"], r["space_id"], r["rank"]))
        space_of[r["item_id"]] = r["space_id"]
    edges: set[tuple[int, int]] = set()
    dangling: list[tuple[int, str]] = []
    for l in conn.execute(
        "SELECT l.src_id, l.target, l.key, i.space_id FROM item_links l JOIN items i ON i.id = l.src_id"
        f" JOIN spaces s ON s.id = i.space_id WHERE {vis} ORDER BY l.src_id, l.target", params
    ):
        dst = _pick(keymap.get(l["key"], []), l["space_id"])
        if dst is None:
            dangling.append((l["src_id"], l["target"]))
        elif dst != l["src_id"]:
            edges.add((l["src_id"], dst))
    return edges, dangling


def _adjacency(conn: sqlite3.Connection, vis: str, params: dict[str, Any]) -> dict[int, set[int]]:
    """Undirected neighbours of every linked item."""
    adj: dict[int, set[int]] = {}
    for a, b in _edges(conn, vis, params)[0]:
        adj.setdefault(a, set()).add(b)
        adj.setdefault(b, set()).add(a)
    return adj


def graph(conn: sqlite3.Connection, agent: Agent | None, space: str | None = None, limit: int = 3000) -> dict[str, Any]:
    """All indexed items as nodes and resolved links as edges (within one space if given)."""
    sync(conn)
    vis, params = _scoped(agent, space)
    nodes: dict[int, dict[str, Any]] = {}
    for r in conn.execute(
        "SELECT i.id, i.space_id, i.body, s.name AS space FROM items i JOIN item_index x ON x.item_id = i.id"
        f" JOIN spaces s ON s.id = i.space_id WHERE {vis} ORDER BY i.id LIMIT :n", {**params, "n": limit}
    ):
        body = json.loads(r["body"])
        path = body.get("path") if isinstance(body.get("path"), str) else (
            body.get("filename") if isinstance(body.get("filename"), str) else None)
        folder = path.rsplit("/", 1)[0] if path and "/" in path else ""
        nodes[r["id"]] = {"id": r["id"], "title": title_of(body, f"item {r['id']}"), "space": "#" + r["space"],
                          "space_id": r["space_id"], "path": path, "group": folder.split("/")[0] if folder else "",
                          "chars": len(text_of(body)), "in": 0, "out": 0}
    edges, dangling = _edges(conn, vis, params)
    kept = sorted((a, b) for a, b in edges if a in nodes and b in nodes)
    for a, b in kept:
        nodes[a]["out"] += 1
        nodes[b]["in"] += 1
    return {"nodes": list(nodes.values()), "edges": kept, "unresolved": sum(1 for s, _ in dangling if s in nodes)}


# ---------------------------------------------------------------- related items and a health report


def related(
    conn: sqlite3.Connection, agent: Agent | None, item_id: int, *, limit: int = 10, embedder: embed.Embedder | None = None,
) -> dict[str, Any]:
    """Items most like this one: by meaning when there is an embedder, else by link-graph proximity.
    `linked` says whether the two already link to each other (either direction)."""
    sync(conn, embedder)
    if not _visible_item(conn, agent, item_id):
        raise errors.NotFound(f"no item {item_id}")
    vis, params = _visible(agent)
    adj = _adjacency(conn, vis, params)
    scored: dict[int, float] = {}
    if embedder is not None:
        ids, mat = _doc_vectors(conn, vis, params, embedder.name)
        if item_id in ids:
            sims = mat @ mat[ids.index(item_id)]
            scored = {i: float(s) for i, s in zip(ids, sims) if i != item_id}
    if not scored:
        scored = {i: v for i, v in _ppr(adj, {item_id: 1.0}).items() if i != item_id}
    out = []
    for iid in sorted(scored, key=lambda i: -scored[i])[:max(1, min(limit, 50))]:
        out.append({**_brief(conn, iid), "score": round(scored[iid], 3), "linked": iid in adj.get(item_id, ())})
    return {"item": _brief(conn, item_id), "by": "meaning" if embedder is not None and scored else "links", "related": out}


def report(
    conn: sqlite3.Connection, agent: Agent | None, *, space: str | None = None, embedder: embed.Embedder | None = None,
    limit: int = 20, min_similarity: float = SUGGEST_MIN,
) -> dict[str, Any]:
    """Link health: dangling links, unlinked items, and (with an embedder) pairs of similar items that do not link."""
    sync(conn, embedder)
    vis, params = _scoped(agent, space)
    indexed = {r["id"] for r in conn.execute(
        "SELECT i.id FROM items i JOIN item_index x ON x.item_id = i.id JOIN spaces s ON s.id = i.space_id"
        f" WHERE {vis}", params)}
    edges, dangling = _edges(conn, vis, params)
    adj: dict[int, set[int]] = {}
    for a, b in edges:
        adj.setdefault(a, set()).add(b)
        adj.setdefault(b, set()).add(a)
    suggestions: list[dict[str, Any]] = []
    if embedder is not None:
        ids, mat = _doc_vectors(conn, vis, params, embedder.name)
        if len(ids) > 1:
            import numpy as np

            sims = np.triu(mat @ mat.T, k=1)
            for flat in np.argsort(-sims, axis=None)[:max(limit * 10, 200)]:
                i, j = divmod(int(flat), len(ids))
                if sims[i, j] < min_similarity or len(suggestions) >= limit:
                    break
                if ids[j] not in adj.get(ids[i], ()):
                    suggestions.append({"a": _brief(conn, ids[i]), "b": _brief(conn, ids[j]), "similarity": round(float(sims[i, j]), 3)})
    orphans = sorted(indexed - set(adj))
    return {
        "dangling": [{"item": _brief(conn, s), "target": t} for s, t in dangling if s in indexed][:200],
        "unlinked": [_brief(conn, i) for i in orphans][:200],
        "suggestions": suggestions,
        "counts": {"items": len(indexed), "links": len(edges), "dangling": len(dangling), "unlinked": len(orphans)},
    }
