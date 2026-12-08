"""Hybrid search: meaning (vector similarity) plus exact words (BM25,
weighted by how much of the query they cover)."""

from __future__ import annotations

import math
import re
from dataclasses import asdict, dataclass

import numpy as np

from .embed import Embedder
from .store import Store

POOL = 60
KEYWORD_WEIGHT = 0.5   # a perfect keyword match is worth 0.5 cosine similarity
OPEN_BONUS = 0.02      # per log(1 + times opened)

# Words that carry no search signal, in English and Italian.
STOPWORDS = frozenset("""
a an and are as at be but by did do does for from had has have how i in is it
my of on or that the this to was were what when where which who why with
che chi come con cosa da dal dei del della delle di dove e era gli ho il in la
le lo mi nel nella non per quale quando quel quella quello su un una uno
""".split())


@dataclass(slots=True)
class Result:
    rank: int
    path: str
    name: str
    kind: str
    start_line: int
    end_line: int
    score: float
    similarity: float | None   # cosine similarity, when a vector matched
    preview: list[tuple[int, str]]  # (line number, text)
    text: str = ""             # the whole chunk; not included in to_dict()

    @property
    def location(self) -> str:
        if self.kind == "cell":
            return f"cell {self.start_line}"
        if self.start_line == self.end_line:
            return f"line {self.start_line}"
        return f"lines {self.start_line}-{self.end_line}"

    def to_dict(self) -> dict:
        data = asdict(self)
        data.pop("text")
        data["preview"] = [{"line": n, "text": t} for n, t in self.preview]
        return data


class VectorCache:
    """Keeps the vector matrix in memory between searches (for the window,
    which stays open) and reloads it when another process updates the index."""

    def __init__(self) -> None:
        self._key = None
        self._value = None

    def get(self, store: Store, model: str):
        version = store.db.execute("PRAGMA data_version").fetchone()[0]
        if (model, version) != self._key:
            ids, matrix = store.vector_matrix(model)
            position = {int(chunk_id): i for i, chunk_id in enumerate(ids)}
            self._key, self._value = (model, version), (ids, matrix, position)
        return self._value


def query_terms(query: str) -> list[str]:
    words = re.findall(r"\w+", query.lower(), flags=re.UNICODE)
    terms: list[str] = []
    for word in words:
        # `load_data` is indexed as two tokens, so search it as two.
        for part in word.split("_"):
            if len(part) > 1 and part not in STOPWORDS and part not in terms:
                terms.append(part)
    return terms


def fts_query(terms: list[str]) -> str:
    # Prefix matching on longer terms: "loader" also finds "loaders".
    return " OR ".join(f'"{t}"*' if len(t) >= 4 else f'"{t}"' for t in terms)


def _preview(text: str, start_line: int, kind: str, terms: list[str],
             max_lines: int = 3) -> list[tuple[int, str]]:
    """The chunk's first meaningful line, plus the lines that best match."""
    lines = text.splitlines()
    numbered = [
        (i if kind == "cell" else start_line + i - 1, line.rstrip())
        for i, line in enumerate(lines, start=1)
        if line.strip()
    ]
    if not numbered:
        return []
    chosen = {0}
    scored = sorted(
        ((sum(t in line.lower() for t in terms), -idx)
         for idx, (_, line) in enumerate(numbered)),
        reverse=True,
    )
    for hits, neg_idx in scored:
        if hits == 0 or len(chosen) >= max_lines:
            break
        chosen.add(-neg_idx)
    for idx in range(len(numbered)):  # pad with the opening lines
        if len(chosen) >= max_lines:
            break
        chosen.add(idx)
    return [(numbered[i][0], numbered[i][1][:160]) for i in sorted(chosen)]


def search(
    store: Store,
    embedder: Embedder | None,
    query: str,
    *,
    limit: int = 8,
    kind: str | None = None,
    path_contains: str | None = None,
    cache: VectorCache | None = None,
) -> list[Result]:
    """Search the index. With `embedder=None` only exact words are matched."""
    terms = query_terms(query)
    filtered = bool(kind or path_contains)
    pool = POOL * 6 if filtered else POOL

    keyword = store.keyword_hits(fts_query(terms), pool) if terms else []
    best_bm25 = max((score for _, score in keyword), default=0.0) or 1.0
    bm25 = {chunk_id: score / best_bm25 for chunk_id, score in keyword}

    similarity: dict[int, float] = {}
    if embedder is not None:
        ids, matrix, position = (cache or VectorCache()).get(store, embedder.name)
        if len(ids):
            scores = matrix @ embedder.embed([query])[0]
            wanted = set(bm25)
            wanted.update(int(ids[i]) for i in np.argsort(-scores)[:pool])
            similarity = {
                chunk_id: float(scores[position[chunk_id]])
                for chunk_id in wanted if chunk_id in position
            }

    candidate_ids = list(set(bm25) | set(similarity))
    rows = store.chunk_rows(candidate_ids)
    needle = path_contains.lower().replace("/", "\\") if path_contains else None
    candidates = []
    for chunk_id in candidate_ids:
        row = rows.get(chunk_id)
        if row is None:
            continue
        if kind and row["kind"] != kind:
            continue
        if needle and needle not in row["path"].lower().replace("/", "\\"):
            continue
        score = max(similarity.get(chunk_id, 0.0), 0.0)
        if chunk_id in bm25:
            # A keyword hit counts for how many of the query's words it
            # covers: matching one common word out of eight is nearly noise,
            # matching the exact identifier you typed is decisive.
            haystack = f"{row['name']} {row['path']} {row['text']}".lower()
            coverage = sum(t in haystack for t in terms) / len(terms)
            score += KEYWORD_WEIGHT * coverage ** 2 * bm25[chunk_id]
        # Things you have opened before float up, gently.
        score += OPEN_BONUS * math.log1p(row["opens"])
        candidates.append((score, row))
    candidates.sort(key=lambda item: -item[0])

    results = []
    for rank, (score, row) in enumerate(candidates[:limit], start=1):
        results.append(
            Result(
                rank=rank,
                path=row["path"],
                name=row["name"],
                kind=row["kind"],
                start_line=row["start_line"],
                end_line=row["end_line"],
                score=round(score, 5),
                similarity=similarity.get(row["id"]),
                preview=_preview(row["text"], row["start_line"], row["kind"], terms),
                text=row["text"],
            )
        )
    return results
