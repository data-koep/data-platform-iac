import ast
import json
import sys
import time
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
    with duckdb.connect(config={"threads": 1}) as conn:
        conn.execute(
            """
            CREATE TABLE c(
                chunk_id VARCHAR, doc_id VARCHAR, source_url VARCHAR, license VARCHAR, body VARCHAR
            );
            INSERT INTO c VALUES
                ('d1#0', 'restbetrag-guide', 'repo://docs/gold', 'MIT',
                 'Wie hoch ist der Restbetrag am letzten Stichtag: Immer letzte Beobachtung aus '
                 'fct_akten_stichtag nehmen, niemals Tage summieren.'),
                ('d2#0', 'tilgung', 'repo://docs/gold', 'MIT',
                 'Tilgungsrang nach Paragraf 367 BGB: Kosten vor Zinsen vor Hauptforderung.');
            """
        )
        conn.table("c").write_parquet(str(corpus), compression="zstd")
    return corpus


def test_preflight_checks_runtime_restrictions_and_rejects_non_db(
    mini_db: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    res = cmp.preflight_gate(mini_db)
    assert res["passed"] is True
    assert res["ast_blocked"] == 29
    assert res["runtime_probes"] == 4
    assert res["reference_scope"] == "mini"

    # Nicht-DB-Datei darf Pre-Flight niemals bestehen
    readme = tmp_path / "README.md"
    readme.write_text("# keine DB\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="keine gültige DuckDB"):
        cmp.preflight_gate(readme)

    # Deaktivierte Laufzeitschranke (external_access=true) muss fail-closed scheitern
    orig_open = cmp._open_restricted_duckdb

    def weakened(db_path: Path, spill: str) -> duckdb.DuckDBPyConnection:
        conn = duckdb.connect(str(db_path), read_only=True)
        conn.execute("SET threads = 2")
        return conn

    monkeypatch.setattr(cmp, "_open_restricted_duckdb", weakened)
    with pytest.raises(RuntimeError, match="unerwartete Settings"):
        cmp.preflight_gate(mini_db)
    monkeypatch.setattr(cmp, "_open_restricted_duckdb", orig_open)

    # Umgehbares AST-Gate muss ebenfalls scheitern
    monkeypatch.setattr(cmp, "validate_readonly_sql", lambda sql, **_kw: sql)
    with pytest.raises(RuntimeError, match="AST-Gate"):
        cmp.preflight_gate(mini_db)


def test_loopback_and_corpus_provenance_guards(tmp_path: Path) -> None:
    assert cmp.validate_loopback_url("http://127.0.0.1:1234") == ("127.0.0.1", 1234)
    for bad_url in (
        "https://api.openai.com/v1",
        "http://192.168.0.50:1234",
        "http://user:pw@127.0.0.1:1234",
    ):
        with pytest.raises(ValueError):
            cmp.validate_loopback_url(bad_url)

    # Generisch benanntes DBA-Parquet (corpus.parquet) muss über Inhalt blockiert werden
    dba_export = tmp_path / "corpus.parquet"
    with duckdb.connect(config={"threads": 1}) as conn:
        conn.execute(
            "CREATE TABLE c(doc_id VARCHAR, source_url VARCHAR, body VARCHAR);"
            "INSERT INTO c VALUES ('p1', 'https://dba.stackexchange.com/q/1', 'pg_stat_activity');"
        )
        conn.table("c").write_parquet(str(dba_export))
    with pytest.raises(ValueError, match="DBA-Inhalt"):
        cmp.validate_corpus_path(dba_export)

    # Referenz-SQL im Korpusinhalt muss ebenfalls blockiert werden
    leak_sql = tmp_path / "index.parquet"
    with duckdb.connect(config={"threads": 1}) as conn:
        conn.execute(
            "CREATE TABLE c(doc_id VARCHAR, source_url VARCHAR, body VARCHAR);"
            "INSERT INTO c VALUES ('p2', 'repo://docs', "
            "'SELECT COUNT(DISTINCT akte_id) FROM fct_akten_stichtag "
            "WHERE stichtag=(SELECT MAX(stichtag) FROM fct_akten_stichtag)');"
        )
        conn.table("c").write_parquet(str(leak_sql))
    with pytest.raises(ValueError, match="Referenz-SQL"):
        cmp.validate_corpus_path(leak_sql)


def test_independent_mini_builds_compare_with_real_retrieval_and_reviews(
    domain_corpus: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Zwei unabhängige Mini-DBs haben verschiedene Datei-Hashes, aber gleichen Fingerprint
    db_b = tmp_path / "b.duckdb"
    db_c = tmp_path / "c.duckdb"
    run_eval.build_mini(db_b)
    run_eval.build_mini(db_c)

    prompts_b: list[str] = []
    prompts_c: list[str] = []

    def stub_b(
        messages: list[dict[str, str]], _max_tok: int, _timeout: float
    ) -> tuple[str, int, int]:
        prompts_b.append(messages[0]["content"])
        q = messages[1]["content"]
        if len(messages) == 2:
            if "Erfolgsquote" in q:
                return "ANTWORT: Welche Definition, Grundgesamtheit und Zeitraum?", 12, 8
            if "Restbetrag am letzten Stichtag" in q:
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

    rep25_calls = 0

    def stub_c(
        messages: list[dict[str, str]], _max_tok: int, _timeout: float
    ) -> tuple[str, int, int]:
        nonlocal rep25_calls
        prompts_c.append(messages[0]["content"])
        q = messages[1]["content"]
        if len(messages) == 2:
            if "Erfolgsquote" in q:
                rep25_calls += 1
                if rep25_calls == 1:
                    return "ANTWORT: Welche Definition, Grundgesamtheit und Zeitraum?", 15, 8
                return "ANTWORT: Bitte Erfolgskriterium, Bezugsgröße und Zeitraum angeben.", 15, 8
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
        variant="B", model="local-stub", db_path=db_b, chat_fn=stub_b, limit_ids=subset
    )
    run_c = cmp.run_variant(
        variant="C",
        model="local-stub",
        db_path=db_c,
        corpus_path=domain_corpus,
        chat_fn=stub_c,
        repeats=2,
        repeat_ids=[25],
        limit_ids=subset,
    )

    # Nachweis, dass Retrieval wirklich im System-Prompt von C ankommt, nicht aber bei B
    assert any("[restbetrag-guide]" in p for p in prompts_c)
    assert all("[restbetrag-guide]" not in p for p in prompts_b)
    assert all("expected" not in p and "rubric" not in p for p in prompts_b + prompts_c)

    # Primär-Telemetrie darf nicht durch Wiederholung (repeat=2) aufgebläht sein
    assert run_c["meta"]["repeat_telemetry"] is not None
    assert run_c["meta"]["repeat_telemetry"]["total_tokens"] == 23

    # Unbewertete pending-Antwort darf keinen scheinbaren Gewinn/Verlust erzeugen
    only_b_rev = [
        {"id": 25, "answer": "Welche Definition, Grundgesamtheit und Zeitraum?", "accepted": True}
    ]
    partial_cmp = cmp.compare_runs([run_b, run_c], reviews_by_variant={"B": only_b_rev})
    assert partial_cmp["pairwise"][0]["lost_answers"] == []
    assert partial_cmp["pairwise"][0]["pending_answers"] == [25]

    # Separate Bewertung für Wiederholung C:2 funktioniert auch bei veränderter Formulierung
    c_rep2_rev = [
        {
            "id": 25,
            "answer": "Bitte Erfolgskriterium, Bezugsgröße und Zeitraum angeben.",
            "accepted": True,
        }
    ]
    full_cmp = cmp.compare_runs(
        [run_b, run_c],
        reviews_by_variant={"B": only_b_rev, "C": only_b_rev, "C:2": c_rep2_rev},
    )
    assert full_cmp["pairwise"][0]["gained_answers"] == [3]
    assert full_cmp["pairwise"][0]["pending_answers"] == []
    assert full_cmp["variants"][1]["repeats"][2]["answers"]["correct"] == 1

    path_b, path_c = tmp_path / "b.json", tmp_path / "c.json"
    path_b.write_text(json.dumps(run_b), encoding="utf-8")
    path_c.write_text(json.dumps(run_c), encoding="utf-8")
    assert cmp.main(["compare", "--runs", str(path_b), str(path_c)]) == 0
    assert "B → C" in capsys.readouterr().out


def test_deadlines_partial_preservation_and_parity_guards(mini_db: Path, tmp_path: Path) -> None:
    # Verspätete erfolgreiche Modellantwort nach Deadline darf nicht gewertet werden
    def slow_reply(
        _messages: list[dict[str, str]], _max_tok: int, _timeout: float
    ) -> tuple[str, int, int]:
        time.sleep(0.05)
        return "ANTWORT: 1", 5, 2

    rec_late = cmp.run_question(
        1, "Wie viele Akten?", db_path=mini_db, system_prompt="", chat_fn=slow_reply, timeout_s=0.01
    )
    assert rec_late["sql_status"] == "timeout"
    assert rec_late["answer"] is None

    # Abbruch auf Frage 2 sichert abgeschlossene Frage 1 persistent
    calls = 0

    def fail_on_second(
        _messages: list[dict[str, str]], _max_tok: int, _timeout: float
    ) -> tuple[str, int, int]:
        nonlocal calls
        calls += 1
        if calls == 1:
            return "ANTWORT: 1", 5, 2
        raise RuntimeError("HTTP 503")

    out_file = tmp_path / "partial.json"
    partial = cmp.run_variant(
        variant="B",
        model="stub",
        db_path=mini_db,
        chat_fn=fail_on_second,
        limit_ids=[1, 2],
        out_path=out_file,
    )
    assert partial["meta"]["complete"] is False
    assert partial["meta"]["outstanding_ids"] == [2]
    assert len(json.loads(out_file.read_text(encoding="utf-8"))["records"]) == 1

    # max_tokens-Abweichung muss Paritätsprüfung verletzen
    def ok_stub(
        _messages: list[dict[str, str]], _max_tok: int, _timeout: float
    ) -> tuple[str, int, int]:
        return "ANTWORT: 1", 5, 2

    r1 = cmp.run_variant(
        variant="B", model="m", db_path=mini_db, chat_fn=ok_stub, max_tokens=128, limit_ids=[1]
    )
    r2 = cmp.run_variant(
        variant="B", model="m", db_path=mini_db, chat_fn=ok_stub, max_tokens=512, limit_ids=[1]
    )
    with pytest.raises(ValueError, match="Unvergleichbare Läufe"):
        cmp.compare_runs([r1, r2])

    # Abweichende Nicht-Mini-DB darf nicht gegen feste Mini-Sollwerte gescort werden
    custom_db = tmp_path / "custom.duckdb"
    run_eval.build_mini(custom_db)
    with duckdb.connect(str(custom_db)) as conn:
        conn.execute("UPDATE fct_akten_stichtag SET restbetrag_eur = 999.00")
    r_custom = cmp.run_variant(
        variant="B", model="m", db_path=custom_db, chat_fn=ok_stub, limit_ids=[1]
    )
    assert r_custom["meta"]["reference_scope"] == "custom"
    with pytest.raises(ValueError, match="Mini-Stand"):
        cmp.compare_runs([r_custom])


def test_python312_syntax_compatibility() -> None:
    assert cmp.__file__
    ast.parse(Path(cmp.__file__).read_text(encoding="utf-8"), feature_version=(3, 12))
