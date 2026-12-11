"""Dokumentranking über Chunk-Treffer mit BM25, Kosinus und RRF."""

import re
import sqlite3
from collections import defaultdict
from pathlib import Path
from typing import NamedTuple

import duckdb

from stacks.rag.embedder import Embedder

STOP_WORDS = (
    "a an and are as at be by can do does for from how i if in is it my of on or that the "
    "to when where which who why with what will would"
)
STOP = frozenset(STOP_WORDS.split())


class Result(NamedTuple):
    ids: list[str]
    abstain: bool


def rrf(*rankings: list[str]) -> dict[str, float]:
    scores: dict[str, float] = defaultdict(float)
    for ranking in rankings:
        for i, key in enumerate(dict.fromkeys(ranking), 1):
            scores[key] += 1 / (60 + i)
    return dict(sorted(scores.items(), key=lambda x: (-x[1], x[0])))


class HybridIndex:
    def __init__(self, path: Path, embedder: Embedder) -> None:
        self.model = embedder
        self.db = duckdb.connect(config={"threads": 2})
        self.lex = sqlite3.connect(":memory:")
        self.lex.execute(
            "CREATE VIRTUAL TABLE docs USING fts5(id UNINDEXED,body,tokenize='porter')"
        )
        self.db.execute("""CREATE TABLE vectors(chunk_id VARCHAR PRIMARY KEY,doc_id VARCHAR,
            source_url VARCHAR,license VARCHAR,body VARCHAR,embedding FLOAT[384])""")
        if "embedding" in self.db.read_parquet(str(path)).columns:
            models = self.db.execute(
                "SELECT DISTINCT model FROM read_parquet(?)", [str(path)]
            ).fetchall()
            if models != [(type(embedder).__name__,)]:
                raise ValueError("Index und Embedder passen nicht zusammen")
            self.db.execute(
                "INSERT INTO vectors BY NAME SELECT * EXCLUDE(model) FROM read_parquet(?)",
                [str(path)],
            )
            self.lex.executemany(
                "INSERT INTO docs VALUES (?,?)",
                self.db.execute("SELECT doc_id,body FROM vectors ORDER BY chunk_id").fetchall(),
            )
            self.lex.commit()
            return
        reader = self.db.cursor().execute(
            """
            SELECT chunk_id,doc_id,source_url,license,body FROM read_parquet(?) ORDER BY chunk_id
        """,
            [str(path)],
        )
        while rows := reader.fetchmany(128):
            self.lex.executemany("INSERT INTO docs VALUES (?,?)", [(r[1], r[4]) for r in rows])
            vectors = embedder.embed_texts([r[4] for r in rows])
            self.db.execute(
                """INSERT INTO vectors SELECT unnest(?),unnest(?),unnest(?),
                unnest(?),unnest(?),unnest(?)""",
                [*map(list, zip(*rows, strict=True)), vectors],
            )
        self.lex.commit()

    def save(self, path: Path) -> None:
        self.db.execute(
            "COPY (SELECT *,? AS model FROM vectors ORDER BY chunk_id) "
            "TO ? (FORMAT parquet, COMPRESSION zstd)",
            [type(self.model).__name__, str(path)],
        )

    def close(self) -> None:
        self.db.close()
        self.lex.close()

    def search(
        self, query: str, mode: str = "hybrid", top_k: int = 5, min_score: float | None = None
    ) -> Result:
        if mode not in {"bm25", "dense", "hybrid"} or top_k < 1:
            raise ValueError("Ungültige Suchparameter")
        terms = [w for w in re.findall(r"\w+", query.casefold()) if w not in STOP]
        if not terms:
            return Result([], True)
        size = max(50, top_k)
        lexical: dict[str, float] = {}
        dense: dict[str, float] = {}
        if mode != "dense":
            expr = " OR ".join(f'"{t}"' for t in terms)
            for key, score in self.lex.execute(
                "SELECT id,-rank FROM docs WHERE docs MATCH ? ORDER BY rank,id", (expr,)
            ):
                lexical.setdefault(key, score)
                if len(lexical) == size:
                    break
        if mode != "bm25":
            vector = self.model.embed_texts([query])[0]
            dense = dict(
                self.db.execute(
                    """
                SELECT doc_id,max(array_cosine_similarity(embedding,?::FLOAT[384])) AS score
                FROM vectors GROUP BY doc_id ORDER BY score DESC,doc_id LIMIT ?
            """,
                    [vector, size],
                ).fetchall()
            )
        scores = {"bm25": lexical, "dense": dense, "hybrid": rrf(list(lexical), list(dense))}[mode]
        threshold = (
            min_score
            if min_score is not None
            else {"bm25": 2.5, "dense": 0.55, "hybrid": 0.03}[mode]
        )
        if not scores:
            return Result([], True)
        best = next(iter(scores))
        abstain = scores[best] < threshold
        if mode == "hybrid" and min_score is None and dense.get(best, 0) >= 0.55:
            abstain = False
        return Result(list(scores)[:top_k], abstain)
