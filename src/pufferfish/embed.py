"""Text embeddings for semantic search. Optional: the server works without one (full-text search only).

An embedder is anything with a `name` and `encode(texts) -> list of float sequences`; an optional
`encode_query(texts)` embeds queries differently from documents (some models want a prefix).
Built in:

- `model2vec:<model>`: static embedding models (a token lookup table, ~30 MB, about a millisecond per
  text, no GPU). Extra: `pip install 'pufferfish[semantic]'`.
- `transformers:<model>[:cls|mean]`: a small transformer such as bge-small or MiniLM (much slower to
  embed, noticeably better). Extra: `pip install 'pufferfish[transformer]'`.

Documents are embedded in chunks (see `embed_chunks`); the search scores a document by its best chunk.
"""

from __future__ import annotations

import math
from array import array
from typing import Protocol, Sequence

DEFAULT_MODEL = "minishlab/potion-base-8M"
CHUNK_CHARS = 1200   # pieces of about this size; transformers read only ~256 tokens of a piece
MAX_CHUNKS = 400  # a 200-page lecture PDF is about 330 chunks
CONTEXT_PREFIX = True  # start every chunk with the document title, so a chunk knows what it is part of
QUERY_PREFIXES = {"bge": "Represent this sentence for searching relevant passages: "}


class Embedder(Protocol):
    name: str

    def encode(self, texts: list[str]) -> Sequence[Sequence[float]]: ...


class Model2Vec:
    def __init__(self, model: str):
        try:
            from model2vec import StaticModel
        except ImportError as e:
            raise RuntimeError("this embedder needs the 'semantic' extra: pip install 'pufferfish[semantic]'") from e
        self.name = f"model2vec:{model}"
        self._model = StaticModel.from_pretrained(model)

    def encode(self, texts: list[str]) -> Sequence[Sequence[float]]:
        return self._model.encode(texts).tolist()


class Transformers:
    """A Hugging Face encoder with CLS or mean pooling and unit-length output (local cache or a directory)."""

    def __init__(self, model: str, pooling: str | None = None, max_length: int = 256, batch: int = 16):
        try:
            import torch
            from transformers import AutoModel, AutoTokenizer
        except ImportError as e:
            raise RuntimeError("this embedder needs the 'transformer' extra: pip install 'pufferfish[transformer]'") from e
        self._torch = torch
        self.pooling = pooling or ("cls" if "bge" in model.lower() else "mean")
        if self.pooling not in ("cls", "mean"):
            raise ValueError(f"pooling must be cls or mean, not {self.pooling!r}")
        self.name = f"transformers:{model}:{self.pooling}"
        self.max_length, self.batch = max_length, batch
        self._tok = AutoTokenizer.from_pretrained(model)
        self._model = AutoModel.from_pretrained(model).eval()
        self.query_prefix = next((p for k, p in QUERY_PREFIXES.items() if k in model.lower()), "")

    def _run(self, texts: list[str]) -> list[list[float]]:
        torch = self._torch
        out: list[list[float]] = []
        with torch.inference_mode():
            for i in range(0, len(texts), self.batch):
                x = self._tok(texts[i:i + self.batch], padding=True, truncation=True,
                              max_length=self.max_length, return_tensors="pt")
                h = self._model(**x).last_hidden_state
                if self.pooling == "cls":
                    e = h[:, 0]
                else:
                    m = x["attention_mask"].unsqueeze(-1).float()
                    e = (h * m).sum(1) / m.sum(1).clamp(min=1)
                out += torch.nn.functional.normalize(e, dim=-1).tolist()
        return out

    def encode(self, texts: list[str]) -> Sequence[Sequence[float]]:
        return self._run(texts)

    def encode_query(self, texts: list[str]) -> Sequence[Sequence[float]]:
        return self._run([self.query_prefix + t for t in texts])


def load(spec: str | None) -> Embedder | None:
    """spec: "model2vec:<hf repo or dir>", "transformers:<hf repo or dir>[:cls|mean]", a bare model2vec
    model name, or empty for none."""
    if not spec:
        return None
    kind, _, rest = spec.partition(":")
    if kind == "model2vec":
        return Model2Vec(rest or DEFAULT_MODEL)
    if kind == "transformers":
        model, _, last = rest.rpartition(":")
        if last not in ("cls", "mean"):
            model, last = rest, ""
        if not model:
            raise ValueError("transformers: needs a model name or directory")
        return Transformers(model, last or None)
    return Model2Vec(spec)


def chunks(text: str) -> list[str]:
    """Split on paragraph boundaries into pieces of about CHUNK_CHARS."""
    out: list[str] = []
    cur = ""
    for para in text.split("\n\n"):
        para = para.strip()
        if not para:
            continue
        if cur and len(cur) + len(para) > CHUNK_CHARS:
            out.append(cur)
            cur = ""
        while len(para) > CHUNK_CHARS * 2:  # one huge paragraph (a table, a log)
            out.append(para[:CHUNK_CHARS])
            para = para[CHUNK_CHARS:]
        cur = f"{cur}\n\n{para}" if cur else para
    if cur:
        out.append(cur)
    return out[:MAX_CHUNKS]


def chunk_texts(title: str, text: str) -> list[str]:
    """The pieces a document is embedded as (and what a semantic hit's snippet is taken from)."""
    pieces = chunks(text) or [""]
    if CONTEXT_PREFIX and title:
        pieces = [f"{title}\n\n{p}".strip() for p in pieces]
    return [p for p in pieces if p.strip()]


def unit(vec: Sequence[float]) -> array:
    norm = math.sqrt(sum(x * x for x in vec))
    return array("f", (x / norm for x in vec) if norm else vec)


def embed_chunks(emb: Embedder, title: str, text: str) -> list[array]:
    """One unit vector per chunk, in chunk order (a chunk without direction gets an all-zero vector)."""
    pieces = chunk_texts(title, text)
    return [unit(v) for v in emb.encode(pieces)] if pieces else []


def mean_vector(vecs: Sequence[Sequence[float]]) -> array | None:
    """The unit-length average of vectors: one vector for a whole document."""
    if not len(vecs):
        return None
    dim = len(vecs[0])
    out = unit([sum(v[i] for v in vecs) / len(vecs) for i in range(dim)])
    return out if any(out) else None


def embed_document(emb: Embedder, title: str, text: str) -> array | None:
    return mean_vector(embed_chunks(emb, title, text))


def embed_query(emb: Embedder, query: str) -> array | None:
    encode = getattr(emb, "encode_query", emb.encode)
    vecs = encode([query])
    return unit(vecs[0]) if len(vecs) and any(vecs[0]) else None


def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    return sum(x * y for x, y in zip(a, b))
