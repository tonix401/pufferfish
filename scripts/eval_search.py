#!/usr/bin/env python3
"""Measure search quality on a set of notes with known answers, and compare ranking settings.

    python scripts/eval_search.py --vault ~/knowledge --queries queries.json --embedder model2vec:minishlab/potion-base-8M

queries.json is a list of [question, [substring of the right note's path, ...], optional group]. A result
counts as right when its path (lowercased) contains one of the substrings. The notes are loaded into a
throw-away database; nothing touches a running server.

Reported per variant: hit@1, hit@5, hit@10 and MRR over all questions (and hit@5 per group), the 95%
bootstrap interval of hit@5, and milliseconds per query. With about 70 questions, differences under ~10
points are noise. Question authoring matters: questions written from a note's description are friendlier to
every method than real ones, so keep a group of questions that share no words with their note.
"""

from __future__ import annotations

import argparse
import json
import random
import sys
import tempfile
import time
from collections import defaultdict
from pathlib import Path

SKIP_DIRS = {".git", ".claude", ".obsidian", ".github", "templates", "node_modules"}

VARIANTS: dict[str, dict] = {
    "text": {"mode": "text"},
    "semantic": {"mode": "semantic"},
    "rrf": {"fusion": "rrf", "expand": 0.0},
    "weighted a=0.3": {"fusion": "weighted", "alpha": 0.3, "expand": 0.0},
    "weighted a=0.5": {"fusion": "weighted", "alpha": 0.5, "expand": 0.0},
    "weighted a=0.6": {"fusion": "weighted", "alpha": 0.6, "expand": 0.0},
    "weighted a=0.7": {"fusion": "weighted", "alpha": 0.7, "expand": 0.0},
    "weighted a=0.8": {"fusion": "weighted", "alpha": 0.8, "expand": 0.0},
    "weighted a=0.9": {"fusion": "weighted", "alpha": 0.9, "expand": 0.0},
    "rrf + graph 0.2": {"fusion": "rrf", "expand": 0.2},
    "rrf + graph 0.5": {"fusion": "rrf", "expand": 0.5},
    "rrf + graph 1.0": {"fusion": "rrf", "expand": 1.0},
    "weighted a=0.5 + graph 0.2": {"fusion": "weighted", "alpha": 0.5, "expand": 0.2},
    "weighted a=0.5 + graph 0.5": {"fusion": "weighted", "alpha": 0.5, "expand": 0.5},
    "weighted a=0.7 + graph 0.2": {"fusion": "weighted", "alpha": 0.7, "expand": 0.2},
    "weighted a=0.7 + graph 0.5": {"fusion": "weighted", "alpha": 0.7, "expand": 0.5},
}


def load_notes(vault: Path) -> list[dict]:
    notes = []
    for p in sorted(vault.rglob("*.md")):
        rel = p.relative_to(vault)
        if any(part in SKIP_DIRS for part in rel.parts):
            continue
        notes.append({"path": rel.as_posix(), "title": p.stem, "content": p.read_text(encoding="utf-8", errors="replace")})
    return notes


def build(notes: list[dict], embedder):
    from pufferfish import auth, db, items, schemas, search, spaces

    tmp = tempfile.mkdtemp(prefix="pf-eval-")
    conn = db.connect(Path(tmp) / "eval.db")
    auth.create_agent(conn, "eval", scopes=["read", "write", "admin"])
    me = auth.Agent("eval", ["read", "write", "admin"])
    schemas.define(conn, me, "note", {"type": "object", "required": ["title", "content"], "properties": {
        "path": {"type": "string"}, "title": {"type": "string"}, "content": {"type": "string"}}})
    spaces.create(conn, me, "notes", type="list", item_type="note")
    for n in notes:
        items.create(conn, me, "#notes", n)
    t = time.perf_counter()
    search.sync(conn)
    text_s = time.perf_counter() - t
    t = time.perf_counter()
    search.sync(conn, embedder)
    return conn, me, text_s, time.perf_counter() - t


def rank_of(results: list[dict], needles: list[str]) -> int | None:
    for pos, r in enumerate(results, 1):
        path = (r.get("path") or r["title"]).lower()
        if any(n.lower() in path for n in needles):
            return pos
    return None


def bootstrap(hits: list[int], n: int = 2000) -> tuple[float, float]:
    rng = random.Random(1)
    means = sorted(sum(rng.choices(hits, k=len(hits))) / len(hits) for _ in range(n))
    return means[int(0.025 * n)], means[int(0.975 * n)]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--vault", required=True, type=Path)
    ap.add_argument("--queries", required=True, type=Path)
    ap.add_argument("--embedder", default=None, help="e.g. model2vec:minishlab/potion-base-8M or transformers:/path/to/bge-small")
    ap.add_argument("--variants", default=None, help="comma-separated names (default: all that apply)")
    ap.add_argument("--chunk-chars", type=int, default=None)
    ap.add_argument("--no-prefix", action="store_true", help="do not start chunks with the note title")
    ap.add_argument("--extra-path", action="append", default=[], help="site-packages to append to sys.path (e.g. for torch)")
    ap.add_argument("--json", type=Path, help="write the results here")
    args = ap.parse_args()
    for p in args.extra_path:
        sys.path.append(p)

    from pufferfish import embed, search

    if args.chunk_chars:
        embed.CHUNK_CHARS = args.chunk_chars
    if args.no_prefix:
        embed.CONTEXT_PREFIX = False
    embedder = embed.load(args.embedder)
    notes = load_notes(args.vault)
    gold = [(q[0], q[1], q[2] if len(q) > 2 else "all") for q in json.loads(args.queries.read_text())]
    paths = [n["path"].lower() for n in notes]
    dead = [q for q, needles, _ in gold if not any(n.lower() in p for n in needles for p in paths)]
    if dead:
        print(f"warning: {len(dead)} questions have no matching note and always miss: {dead[:3]}...", file=sys.stderr)

    conn, me, text_s, vec_s = build(notes, embedder)
    n_chunks = conn.execute("SELECT count(*) FROM item_chunks").fetchone()[0]
    print(f"{len(notes)} notes, {len(gold)} questions, embedder {embedder.name if embedder else 'none'}, "
          f"chunks {n_chunks}, index {text_s:.1f}s text + {vec_s:.1f}s vectors, "
          f"chunk {embed.CHUNK_CHARS} chars, title prefix {embed.CONTEXT_PREFIX}")

    names = args.variants.split(",") if args.variants else list(VARIANTS)
    out: dict[str, dict] = {}
    groups = sorted({g for _, _, g in gold})
    print(f"\n{'variant':<28} {'hit@1':>6} {'hit@5':>6} {'hit@10':>6} {'MRR':>6} {'hit@5 95% CI':>14} {'ms/q':>6}   "
          + "  ".join(f"@5 {g}" for g in groups))
    for name in names:
        kw = VARIANTS[name]
        if embedder is None and name != "text":
            continue
        ranks, t0 = [], time.perf_counter()
        for q, needles, _ in gold:
            res = search.run_search(conn, me, q, limit=10, embedder=embedder, **kw)["results"]
            ranks.append(rank_of(res, needles))
        ms = (time.perf_counter() - t0) / len(gold) * 1000
        h1, h5, h10 = ([1 if r is not None and r <= k else 0 for r in ranks] for k in (1, 5, 10))
        lo, hi = bootstrap(h5)
        mrr = sum(1 / r for r in ranks if r) / len(ranks)
        by_group = defaultdict(list)
        for (_, _, g), h in zip(gold, h5):
            by_group[g].append(h)
        o = out[name] = {"hit1": sum(h1) / len(gold), "hit5": sum(h5) / len(gold), "hit10": sum(h10) / len(gold),
                         "mrr": mrr, "ci": [lo, hi], "ms": ms, "groups": {g: sum(v) / len(v) for g, v in by_group.items()}}
        print(f"{name:<28} {o['hit1']:>6.0%} {o['hit5']:>6.0%} {o['hit10']:>6.0%} {mrr:>6.3f} {f'{lo:.0%}-{hi:.0%}':>14} {ms:>6.1f}   "
              + "  ".join(f"{o['groups'][g]:>{len(g) + 3}.0%}" for g in groups))
    if args.json:
        args.json.write_text(json.dumps(out, indent=2))
    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
