import json
import sys
from collections import Counter
from contextlib import closing
from pathlib import Path

import duckdb
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from evals.rag.run_eval import MINI, ROOT, evaluate  # noqa: E402 -- Repo-Wurzel für Namespace-Pakete
from stacks.rag.embedder import HashNGramEmbedder  # noqa: E402 -- Repo-Wurzel für Namespace-Pakete
from stacks.rag.hybrid_index import HybridIndex, rrf  # noqa: E402 -- Repo-Wurzel für Namespace-Pakete
from stacks.rag.ingest import chunks, digest, ingest  # noqa: E402 -- Repo-Wurzel für Namespace-Pakete


def test_chunks() -> None:
    assert not list(chunks("   "))
    assert list(chunks("<pre>SELECT 1</pre>")) == ["SELECT 1"]
    parts = list(chunks(" ".join(map(str, range(950)))))
    assert len(parts) == 2 and parts[0].split()[-50:] == parts[1].split()[:50]


def test_ingest(tmp_path: Path) -> None:
    source = tmp_path / "raw.parquet"
    output = tmp_path / "corpus.parquet"
    with duckdb.connect() as db:
        db.sql("""SELECT id, 'Title' Title, 'Question **Tags:** unwanted' ThreadText,
            'synthetic' ContentLicense, 3 AcceptedAnswerId, id+2 Score,
            CASE WHEN id=4 THEN '<other>' ELSE '<postgresql>' END Tags,
            [{'Id':3, 'IsAccepted':id<>5,'Body':'Answer','ContentLicense':'synthetic'}] Answers
            FROM range(1,6) t(id)""").write_parquet(str(source))
        with pytest.raises(ValueError, match="Hash"):
            ingest(source, output, 1, [])
        for bad in (4, 5):
            with pytest.raises(ValueError, match="Post"):
                ingest(source, output, 1, [bad], expected_sha=digest(source))
        for _ in range(2):
            ingest(source, output, 1, [1], expected_sha=digest(source))
            assert db.execute(
                "SELECT chunk_id,body FROM read_parquet(?)", [str(output)]
            ).fetchall() == [("1#c0", "Title Question Answer")]
            manifest = json.loads((tmp_path / "manifest.json").read_text())
            assert manifest["doc_count"] == manifest["chunk_count"] == 1
            assert manifest["sha256"] == digest(output)


def test_rrf() -> None:
    ranking = rrf(["a", "a", "b"], ["c", "b"])
    assert list(ranking) == ["b", "a", "c"]
    assert ranking["b"] == 2 / 62


def test_pipeline(tmp_path: Path) -> None:
    assert MINI.stat().st_size < 3_000_000
    queries = [
        json.loads(line) for line in (ROOT / "golden_queries.jsonl").read_text().splitlines()
    ]
    assert Counter(q["kind"] for q in queries) == dict(lexical=10, semantic=10, hybrid=5, abstain=5)
    path = tmp_path / "index.parquet"
    with closing(HybridIndex(MINI, HashNGramEmbedder())) as index:
        assert index.db.execute(
            "SELECT count(DISTINCT doc_id) FROM vectors WHERE license='synthetic'"
        ).fetchall() == [(250,)]
        assert index.search('pg_stat_activity " * OR - (', "bm25").ids[0] == "syn002"
        assert index.search('"" - *').abstain
        assert index.search("pg_stat_activity", min_score=1).abstain
        with pytest.raises(ValueError, match="Fehlende"):
            evaluate(index, True)
        scores = evaluate(index)
        assert scores["hybrid_recall_at_5"] >= 0.5
        assert scores["hybrid_abstain"] >= 0.8
        index.save(path)
    with closing(HybridIndex(path, HashNGramEmbedder())) as restored:
        assert scores == evaluate(restored)


def test_sql_token_budget() -> None:
    sql = "SELECT id::text,lower(col) FROM data; " * 80 + "ANSWER"
    parts = list(chunks(sql, token_count=len))
    assert all(len(p) <= 510 for p in parts)
    assert parts[-1].endswith("ANSWER")


def test_semantic_only(monkeypatch: pytest.MonkeyPatch) -> None:
    with closing(HybridIndex(MINI, HashNGramEmbedder())) as index:
        row = index.db.execute("SELECT embedding FROM vectors WHERE doc_id='syn015'").fetchone()
        assert row
        monkeypatch.setattr(index.model, "embed_texts", lambda texts: [row[0]])
        result = index.search("unseenword")
        assert result.ids[0] == "syn015" and not result.abstain


def test_reference_alignment() -> None:
    with duckdb.connect() as db:
        texts = dict(db.execute("SELECT doc_id,body FROM read_parquet(?)", [str(MINI)]).fetchall())
    assert "huge pages" in texts["syn002"].lower()
    assert "rename" in texts["syn013"].lower()
    assert "default" in texts["syn021"].lower() and "bug" in texts["syn021"].lower()
