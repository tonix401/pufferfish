# Search, links and the knowledge graph

Items in lists can be searched by words and by meaning, and `[[wikilinks]]` inside them are real links with
backlinks and a graph. It is meant for lists of notes (a vault, a wiki, runbooks), but works for any list.

## What is indexed

Every item of a list, except jobs and process steps. Its text is all string values of the body. The index is
derived data: it is kept in step with the items (by item version) after every write, can be rebuilt at any time
(`pufferfish reindex --full`) and is brought up to date at server start. Nothing has to be done after an upgrade.

## Notes

A list of notes needs an item type with a text field. A suggested shape (define it with `type_define`):

```json
{"type": "object", "required": ["title", "content"], "additionalProperties": false,
 "properties": {"title": {"type": "string"}, "content": {"type": "string"},
                "path": {"type": "string"}, "folder": {"type": "string"}}}
```

`title` (or `name`, or the file name of `path`) is what shows in results. The dashboard shows a `content` field
as text with working links.

## Search

MCP tool `search_items(query, mode="hybrid", space=None, limit=10, fusion=None, alpha=None, expand=None)`:

| mode | how |
|---|---|
| `text` | words, stemmed, prefix-matched, ranked by BM25 over the whole item, title weighted 8x. Common words (stopwords) are ignored. Hits in snippets are wrapped in « » |
| `semantic` | meaning: cosine similarity of the query to the item's best-matching chunk. Needs an embedder. Hits below the model's similarity floor (0.2 for model2vec) are dropped (cosine ranks, it does not gate) |
| `hybrid` | both, combined by `fusion` |

`fusion` is `weighted` (default: `alpha` x semantic + (1 - `alpha`) x text, each min-max normalised over the
candidates; `alpha` 0.6) or `rrf` (reciprocal rank fusion, k = 60). `expand` > 0 adds that weight of personalized
PageRank over the link graph, seeded with the five best hits, so notes linked from the best hits can surface
(`found_by: ["link"]`). Server defaults: `--fusion`, `--alpha`, `--expand` (or `PUFFERFISH_FUSION`, `_ALPHA`, `_EXPAND`).

Results hold `id`, `space`, `title`, `path`, `snippet`, `score`, `found_by` and (semantic) `similarity`; read one
with `item_get`. A semantic hit's snippet is the best-matching chunk. Search sees only the spaces the caller can see
(private spaces need membership, archived ones are hidden). The dashboard searches everything, like the rest of the
admin view.

### Why these defaults (measured)

`scripts/eval_search.py` ran 71 questions against the 142 notes of the maintainer's vault (5 exact-term, 41
paraphrases, 25 that share no words with their note). hit@5 = the right note is in the top 5; 95% intervals are
about +-8 points, so only the larger gaps mean something.

| embedder | text only | semantic only | RRF | weighted alpha 0.6 | hit@1 weighted |
|---|---|---|---|---|---|
| model2vec potion-base-8M | 79% | 80% | 82% | 85% | 65% |
| bge-small-en-v1.5 | 79% | 85% | 83% | 89% | 72% |
| all-MiniLM-L6-v2 | 79% | 90% | 86% | 93% | 79% |

- Weighted fusion beat RRF with every model (+3 to +7 points hit@5, higher MRR), as Bruch et al. (2210.11934) report.
  alpha 0.5-0.7 were all close; 0.8-0.9 got worse.
- Starting every chunk with the note's title ("contextual" chunks) helped a little (+1 to +3 points hit@1).
  Chunks of 600 or 1200 characters were indistinguishable.
- Link expansion (`expand`) changed nothing on this question set: each question has one right note, and the
  feature is for answers spread over linked notes. It is off by default; try it on your own questions.
- A transformer embedder is +4 to +8 points better than the static model, but builds the index about 100x slower
  (48 s against 0.4 s for 142 notes on two CPU threads; only changed notes are re-embedded) and needs torch.

Measure your own corpus before trusting any of this: write 30-70 questions, run the script, compare.

```
python scripts/eval_search.py --vault ~/notes --queries questions.json --embedder model2vec:minishlab/potion-base-8M
```

`questions.json` is `[["how do I restore a backup", ["homelab backups"], "paraphrase"], ...]`: the question, a list
of lowercase substrings of the right note's path, and an optional group name for the per-group columns. Keep one group
of questions that share no words with their note; questions copied from a note's description flatter every method.

## Embeddings (semantic search)

Optional. Install an extra and name a model:

```
pip install 'pufferfish[semantic]'
pufferfish serve --embedder model2vec:minishlab/potion-base-8M      # or env PUFFERFISH_EMBEDDER

pip install 'pufferfish[transformer]'                               # torch: large
pufferfish serve --embedder transformers:sentence-transformers/all-MiniLM-L6-v2
pufferfish serve --embedder transformers:BAAI/bge-small-en-v1.5:cls  # pooling cls|mean; bge gets its query prefix
```

`model2vec` models are static token lookup tables (30 MB for potion-base-8M, 256 dimensions, about a millisecond per
text). `transformers` loads a Hugging Face encoder from the cache, the hub or a directory.
Documents are embedded in chunks of about 1200 characters (at most 40), each starting with the item's title, and one
vector is stored per chunk (`item_chunks`) per item version and model; an item is scored by its best chunk.
Changing the model re-embeds everything at the next start. Any object with a `name` and `encode(texts)` works as an
embedder (see `pufferfish/embed.py`); an `encode_query` method embeds queries differently, `min_similarity` overrides
the floor.

The Docker image contains the `semantic` extra and potion-base-8M, and sets `PUFFERFISH_EMBEDDER`, so it needs no
network at runtime. Building a transformer into the image adds several hundred MB (torch).

Static embeddings are coarse: they find related notes well and tell topics apart, but they are not a reranker.
That is why `hybrid` is the default.

## Links

`[[Target]]`, `[[Target|label]]`, `[[Target#heading]]` and `[[folder/Target]]` anywhere in an item's text. Links in
code spans and fenced code are ignored. A link resolves to an item whose `path` (or the tail of it), `title` or `name`
equals the target, ignoring case and a trailing `.md`, like Obsidian. If several match: same list first, then the
shortest path, then the oldest item. A link whose target does not exist yet is *dangling*; it starts working when
the target is created. Links never cross into spaces the caller cannot see.

MCP tool `item_links(ref, space=None)`: `ref` is an id or a title/path (`"Host System"`,
`"reference/Host System.md"`). It returns the item, its outgoing links (`item: null` = dangling) and its backlinks.

`item_related(ref, limit=10)`: the items most like this one by meaning (`by: "meaning"`; without an embedder: by
link proximity, `by: "links"`), each flagged `linked` if the two already link to each other. Document vectors are
the mean of the chunk vectors with the average of all documents removed (embeddings share a common direction that
makes every pair look alike); this needs at least 10 items.

`kb_report(space=None, limit=20, min_similarity=0.5)`: link health. Dangling `[[links]]`, items with no links in
or out, and pairs of similar items that do not link to each other (suggestions for where to add a link).

## Dashboard

- **Search** (header box, or `/`): same modes as the tool, results with highlighted snippets and similarity.
- **Search options**: ranking (default / rank fusion / weighted) and *follow links*.
- **Item page**: the text with clickable links (dangling ones are dotted), plus *Links*, *Backlinks* and *Related*
  (similar items, marked *not linked* where a link may be missing).
- **Graph**: every note as a node (size = number of links, colour = top-level folder, or the list), links as
  edges. Drag nodes, scroll to zoom, drag the background to pan, click a node to open it, hover to highlight its
  neighbours, filter by list, highlight by name, hide unlinked items. The layout runs in the browser. Below it, *Link health* lists dangling links, unlinked
  items and suggested links.

## CLI

`pufferfish reindex [--full] [--embedder SPEC]`: update the index (`--full`: drop and rebuild it).
