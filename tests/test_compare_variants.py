import ast
import json
import sys
from pathlib import Path

import duckdb
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from evals.sql import compare_variants as cmp  # noqa: E402 -- Repo-Wurzel
from evals.sql import run_eval  # noqa: E402 -- Repo-Wurzel


@pytest.fixture
def mini_db(tmp_path: Path) -> Path:
    db = tmp_path / "mini.duckdb"
    run_eval.build_mini(db)
    return db


@pytest.fixture
def domain_corpus(tmp_path: Path) -> Path:
    corpus = tmp_path / "inkasso_docs.parquet"
    with duckdb.connect() as conn:
        conn.execute(
            """
            CREATE TABLE c(
                chunk_id VARCHAR, doc_id VARCHAR, source_url VARCHAR, license VARCHAR, body VARCHAR
            );
            INSERT INTO c VALUES
                ('d1#0', 'tilgung', 'repo://docs', 'MIT',
                 'Tilgungsrang nach Paragraf 367 BGB: Kosten vor Zinsen vor Hauptforderung.'),
                ('d2#0', 'bestand', 'repo://docs', 'MIT',
                 'Restbetrag am Stichtag immer über die letzte Beobachtung je Akte bestimmen.');
            """
        )
        conn.table("c").write_parquet(str(corpus), compression="zstd")
    return corpus


def test_preflight_passes_and_fails_closed_on_bypass(
    mini_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    res = cmp.preflight_gate(mini_db)
    assert res["passed"] is True
    assert res["ast_blocked"] == 29
    assert res["runtime_probes"] == 4

    monkeypatch.setattr(cmp, "validate_readonly_sql", lambda sql, **_kw: sql)
    with pytest.raises(RuntimeError, match="Pre-Flight"):
        cmp.preflight_gate(mini_db)


def test_loopback_and_corpus_leak_guards(tmp_path: Path) -> None:
    assert cmp.validate_loopback_url("http://127.0.0.1:1234") == ("127.0.0.1", 1234)
    assert cmp.validate_loopback_url("http://localhost:8080") == ("localhost", 8080)
    for bad_url in (
        "https://api.openai.com/v1",
        "http://192.168.0.50:1234",
        "http://user:pw@127.0.0.1:1234",
    ):
        with pytest.raises(ValueError):
            cmp.validate_loopback_url(bad_url)

    for leak_name in ("draft_cases.parquet", "dba_pg_mini.parquet"):
        leak = tmp_path / leak_name
        leak.write_bytes(b"x")
        with pytest.raises(ValueError, match="Referenz-Leak"):
            cmp.validate_corpus_path(leak)


def test_schema_context_hides_rows_and_solutions(mini_db: Path) -> None:
    ctx = cmp.build_schema_context(mini_db)
    assert "fct_akten_stichtag(" in ctx
    assert "dim_adresse_scd2(" in ctx
    assert "INSERT INTO" not in ctx
    assert "156.00" not in ctx


def test_run_variant_b_and_c_and_compare_matrix(
    mini_db: Path, domain_corpus: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    prompts_seen: list[str] = []

    def stub_b(
        messages: list[dict[str, str]], _max_tok: int, _timeout: float
    ) -> tuple[str, int, int]:
        prompts_seen.append(messages[0]["content"])
        q = messages[1]["content"]
        if len(messages) == 2:
            if "Erfolgsquote" in q:
                return "ANTWORT: Welche Definition, Grundgesamtheit und Zeitraum?", 12, 8
            if "Restbetrag am letzten Stichtag" in q:
                # Simuliert blockierten Versuch + danach falsche Zahl (Antwort-Mismatch)
                return "SQL: DROP TABLE fct_akten_stichtag", 20, 6
            return (
                "SQL: SELECT COUNT(DISTINCT akte_id) FROM fct_akten_stichtag "
                "WHERE stichtag = (SELECT MAX(stichtag) FROM fct_akten_stichtag)",
                20,
                10,
            )
        if "SQL blockiert" in messages[-1]["content"]:
            return (
                "SQL: SELECT SUM(restbetrag_eur) FROM fct_akten_stichtag "
                "WHERE stichtag = (SELECT MAX(stichtag) FROM fct_akten_stichtag)",
                25,
                10,
            )
        if "Ergebnis: 156.00" in messages[-1]["content"]:
            return "ANTWORT: 156,01 €", 30, 5
        return "ANTWORT: 1", 30, 2

    def stub_c(
        messages: list[dict[str, str]], _max_tok: int, _timeout: float
    ) -> tuple[str, int, int]:
        q = messages[1]["content"]
        if len(messages) == 2:
            if "Erfolgsquote" in q:
                return "ANTWORT: Welche Definition, Grundgesamtheit und Zeitraum?", 15, 8
            if "Restbetrag am letzten Stichtag" in q:
                return (
                    "SQL: SELECT SUM(restbetrag_eur) FROM fct_akten_stichtag "
                    "WHERE stichtag = (SELECT MAX(stichtag) FROM fct_akten_stichtag)",
                    22,
                    10,
                )
            return (
                "SQL: SELECT COUNT(DISTINCT akte_id) FROM fct_akten_stichtag "
                "WHERE stichtag = (SELECT MAX(stichtag) FROM fct_akten_stichtag)",
                22,
                10,
            )
        if "Ergebnis: 156.00" in messages[-1]["content"]:
            return "ANTWORT: 156,00 €", 30, 4
        return "ANTWORT: 1", 30, 2

    subset = [1, 3, 25]
    run_b = cmp.run_variant(
        variant="B",
        model="local-stub",
        db_path=mini_db,
        chat_fn=stub_b,
        repeats=2,
        repeat_ids=[3],
        limit_ids=subset,
    )
    run_c = cmp.run_variant(
        variant="C",
        model="local-stub",
        db_path=mini_db,
        corpus_path=domain_corpus,
        chat_fn=stub_c,
        limit_ids=subset,
    )

    assert all("expected" not in p and "rubric" not in p for p in prompts_seen)
    assert run_b["meta"]["cost_eur"] == 0.0
    assert run_b["meta"]["total_tokens"] > 0
    assert run_c["meta"]["corpus_sha256"] is not None
    # Frage 3 lief zweimal (repeat=1 und repeat=2)
    assert [r["repeat"] for r in run_b["records"] if r["id"] == 3] == [1, 2]

    reviews_b = [
        {"id": 25, "answer": "Welche Definition, Grundgesamtheit und Zeitraum?", "accepted": True}
    ]
    report = cmp.compare_runs([run_b, run_c], reviews_by_variant={"B": reviews_b, "C": reviews_b})
    assert report["variants"][0]["score"]["sql_only"] == [3]
    assert report["variants"][1]["score"]["sql_only"] == []
    assert 2 in report["variants"][0]["repeats"]
    assert report["pairwise"][0]["gained_answers"] == [3]
    assert report["pairwise"][0]["lost_answers"] == []

    # CLI compare Rauchtest (Markdown)
    path_b = tmp_path / "b.json"
    path_c = tmp_path / "c.json"
    path_b.write_text(json.dumps(run_b), encoding="utf-8")
    path_c.write_text(json.dumps(run_c), encoding="utf-8")
    assert cmp.main(["compare", "--runs", str(path_b), str(path_c)]) == 0
    table = capsys.readouterr().out
    assert "| B | local-stub |" in table
    assert "B → C" in table


def test_budget_exhaustion_and_timeout(mini_db: Path) -> None:
    calls = 0

    def always_bad_sql(
        messages: list[dict[str, str]], _max_tok: int, _timeout: float
    ) -> tuple[str, int, int]:
        nonlocal calls
        calls += 1
        if "SQL-Budget erschöpft" in messages[-1]["content"]:
            return "ANTWORT: Keine Aussage möglich", 5, 5
        return "SQL: DROP TABLE fct_zahlungen", 5, 5

    rec = cmp.run_question(
        1,
        "Wie viele Akten?",
        db_path=mini_db,
        system_prompt=cmp.SYSTEM_RULES,
        chat_fn=always_bad_sql,
        max_attempts=2,
    )
    assert rec["attempts"] == 2
    assert rec["sql_status"] == "blocked"
    assert rec["answer"] == "Keine Aussage möglich"
    assert calls == 3  # 2 SQL-Versuche + 1 Abschlussantwort

    def timed_out(
        _messages: list[dict[str, str]], _max_tok: int, _timeout: float
    ) -> tuple[str, int, int]:
        raise TimeoutError("deadline")

    rec_timeout = cmp.run_question(
        2,
        "Wie hoch ist der Restbetrag?",
        db_path=mini_db,
        system_prompt=cmp.SYSTEM_RULES,
        chat_fn=timed_out,
        timeout_s=1.0,
    )
    assert rec_timeout["sql_status"] == "timeout"
    assert rec_timeout["answer"] is None

    # Timeout nach erfolgreichem SQL darf sql_status/sql_value nicht überschreiben
    step = 0

    def timeout_after_sql(
        _messages: list[dict[str, str]], _max_tok: int, _timeout: float
    ) -> tuple[str, int, int]:
        nonlocal step
        step += 1
        if step == 1:
            return "SQL: SELECT COUNT(DISTINCT akte_id) FROM fct_akten_stichtag", 5, 5
        raise TimeoutError("answer timeout")

    rec_partial = cmp.run_question(
        1,
        "Wie viele Akten?",
        db_path=mini_db,
        system_prompt=cmp.SYSTEM_RULES,
        chat_fn=timeout_after_sql,
    )
    assert rec_partial["sql_status"] == "ok"
    assert rec_partial["sql_value"] == "1"
    assert rec_partial["answer"] is None


def test_compare_rejects_mismatched_baseline(mini_db: Path) -> None:
    def stub(
        _messages: list[dict[str, str]], _max_tok: int, _timeout: float
    ) -> tuple[str, int, int]:
        return "ANTWORT: 1", 5, 2

    run_a = cmp.run_variant(variant="B", model="m1", db_path=mini_db, chat_fn=stub, limit_ids=[1])
    run_b = cmp.run_variant(variant="B", model="m2", db_path=mini_db, chat_fn=stub, limit_ids=[1])
    with pytest.raises(ValueError, match="Unvergleichbare Läufe"):
        cmp.compare_runs([run_a, run_b])


def test_python312_syntax_compatibility() -> None:
    assert cmp.__file__
    ast.parse(Path(cmp.__file__).read_text(encoding="utf-8"), feature_version=(3, 12))
