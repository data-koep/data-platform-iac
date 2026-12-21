import ast
import json
import sys
from contextlib import closing
from pathlib import Path

import duckdb
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from evals.rag import build_inkasso_corpus as builder  # noqa: E402 -- Repo-Wurzel für Namespace-Pakete
from stacks.rag.embedder import HashNGramEmbedder  # noqa: E402 -- Repo-Wurzel für Namespace-Pakete
from stacks.rag.hybrid_index import HybridIndex  # noqa: E402 -- Repo-Wurzel für Namespace-Pakete
from stacks.rag.ingest import digest  # noqa: E402 -- Repo-Wurzel für Namespace-Pakete


def _write_jsonl(path: Path, rows: list[dict[str, object]]) -> Path:
    path.write_text(
        "\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n",
        encoding="utf-8",
    )
    return path


def test_build_corpus_is_deterministic_and_leak_free(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    raw = builder.DEFAULT_SOURCE.read_text(encoding="utf-8")
    for forbidden in (
        "156.00",
        "150.00",
        "48.75",
        "100.25",
        "54.75",
        "2026-01-31",
        "2026-02-04",
        "2026-02-05",
        "102",
        "Schuldner 1",
        "800",
        "51.50",
        "Erfolgsquote",
        "durchschnittlicher Erlös",
        "Kampagnenkosten",
    ):
        assert forbidden not in raw

    docs = [json.loads(line) for line in raw.splitlines()]
    builder.validate_no_leaks(docs)

    out1 = tmp_path / "run1" / "corpus.parquet"
    out2 = tmp_path / "run2" / "corpus.parquet"
    custom_manifest = tmp_path / "run2" / "custom-manifest.json"
    m1 = builder.build_corpus(builder.DEFAULT_SOURCE, out1)
    m2 = builder.build_corpus(builder.DEFAULT_SOURCE, out2, manifest_path=custom_manifest)

    assert m1 == m2
    assert out1.read_bytes() == out2.read_bytes()
    assert m1["doc_count"] == len(docs)
    assert 8 <= m1["doc_count"] <= 12
    assert m1["chunk_count"] >= m1["doc_count"]
    assert m1["sha256"] == digest(out1)
    assert m1["source_sha256"] == digest(builder.DEFAULT_SOURCE)
    assert m1["licenses"] == ["MIT"]
    assert m1["draft"] is True
    assert json.loads((tmp_path / "run1" / "manifest.json").read_text(encoding="utf-8")) == m1
    assert json.loads(custom_manifest.read_text(encoding="utf-8")) == m2

    cli_out = tmp_path / "cli" / "corpus.parquet"
    assert builder.main(["--output", str(cli_out)]) == 0
    assert json.loads(capsys.readouterr().out) == m1


@pytest.mark.parametrize(
    ("overrides", "match"),
    [
        (
            {
                "body": (
                    "Abfrage: SELECT COUNT(DISTINCT akte_id) FROM fct_akten_stichtag "
                    "WHERE stichtag = (SELECT MAX(stichtag) FROM fct_akten_stichtag);"
                )
            },
            "Referenz-SQL",
        ),
        ({"body": "Stichtag 2026-02-05 darf nicht im Fachkorpus stehen."}, "Fixture-Datum"),
        ({"body": "Der offene Betrag ist 156.00 EUR."}, "Fixture-Betrag"),
        ({"body": "Mahngebühren: 6.00 € und Zinsen: 1,00 €."}, "Fixture-Betrag"),
        ({"body": "Endbestand 800 € am Jahresende."}, "Fixture-Betrag"),
        ({"body": "Beispiel für Akte 102 im Testbestand."}, "Fixture-ID"),
        ({"body": "HTML-Entity Akte&nbsp;102 nach Bereinigung."}, "Fixture-ID"),
        (
            {"body": "SQL mit Markup: SELECT COUNT(akte_id) <br>FROM int_aktensalden"},
            "Referenz-SQL",
        ),
        ({"body": "Adressen von Schuldner 1 sind maskiert."}, "Fixture-ID"),
        (
            {"source_url": "https://dba.stackexchange.com/questions/32890"},
            "Nicht freigegebene Quelle",
        ),
        ({"body": "In pg_stat_activity sieht man wartende Sessions."}, "PostgreSQL-DBA-Marker"),
        (
            {"body": "Index mit CREATE INDEX CONCURRENTLY aufbauen."},
            "PostgreSQL-DBA-Marker",
        ),
    ],
)
def test_anti_leak_guard_fails_closed(
    tmp_path: Path, overrides: dict[str, str], match: str
) -> None:
    base_doc: dict[str, object] = {
        "doc_id": "leak-doc",
        "source_url": "internal://inkasso-domain/test",
        "license": "MIT",
        "body": "Neutraler Fachtext.",
    }
    source = _write_jsonl(tmp_path / "bad.jsonl", [base_doc | overrides])
    output = tmp_path / "corpus.parquet"
    with pytest.raises(ValueError, match=match):
        builder.build_corpus(source, output)
    assert not output.exists()


def test_validate_no_leaks_checks_draft_cases_and_missing_sql_dir(tmp_path: Path) -> None:
    sql_dir = tmp_path / "sql"
    sql_dir.mkdir()
    _write_jsonl(sql_dir / "golden_sql.jsonl", [{"sql": "SELECT COUNT(*) FROM fct_zahlungen"}])
    _write_jsonl(
        sql_dir / "draft_cases.jsonl",
        [{"id": 1, "sql": "SELECT SUM(offen) FROM fct_forderungskomponenten"}],
    )
    leaking = [
        {
            "doc_id": "draft-leak",
            "source_url": "internal://inkasso-domain/test",
            "license": "MIT",
            "body": "Lösung: select sum( offen ) from fct_forderungskomponenten;",
        }
    ]
    with pytest.raises(ValueError, match="Referenz-SQL"):
        builder.validate_no_leaks(leaking, sql_dir=sql_dir)
    with pytest.raises(ValueError, match="fehlt"):
        builder.validate_no_leaks(leaking, sql_dir=tmp_path / "missing")

    # Einzelne leere SQL-Referenzdatei muss fail-closed scheitern
    empty_golden = tmp_path / "empty_golden"
    empty_golden.mkdir()
    (empty_golden / "golden_sql.jsonl").write_text("", encoding="utf-8")
    _write_jsonl(
        empty_golden / "draft_cases.jsonl",
        [{"id": 1, "sql": "SELECT SUM(offen) FROM fct_forderungskomponenten"}],
    )
    with pytest.raises(ValueError, match="Keine Referenz-SQL-Abfragen"):
        builder.validate_no_leaks(leaking, sql_dir=empty_golden)

    # Echte Zeile aus dba_pg_mini.parquet muss vollständig abgewiesen werden
    dba_parquet = builder.ROOT / "fixtures" / "dba_pg_mini.parquet"
    with duckdb.connect(config={"threads": 1}) as conn:
        row = conn.execute(
            "SELECT doc_id, source_url, license, body FROM read_parquet(?) "
            "WHERE doc_id = 'syn000' LIMIT 1",
            [str(dba_parquet)],
        ).fetchone()
    assert row is not None
    dba_doc = dict(zip(builder.REQUIRED_FIELDS, row, strict=True))
    with pytest.raises(ValueError, match="Nicht freigegebene Quelle"):
        builder.validate_no_leaks([dba_doc])


def test_build_corpus_rejects_duplicate_ids_and_missing_fields(tmp_path: Path) -> None:
    doc: dict[str, object] = {
        "doc_id": "dup-1",
        "source_url": "internal://inkasso-domain/test",
        "license": "MIT",
        "body": "Neutraler Fachtext.",
    }
    dup_source = _write_jsonl(tmp_path / "dup.jsonl", [doc, doc])
    with pytest.raises(ValueError, match="Doppelte doc_id"):
        builder.build_corpus(dup_source, tmp_path / "dup.parquet")

    missing_source = _write_jsonl(
        tmp_path / "missing.jsonl", [{k: v for k, v in doc.items() if k != "license"}]
    )
    with pytest.raises(ValueError, match="Pflichtfeld 'license'"):
        builder.build_corpus(missing_source, tmp_path / "missing.parquet")


def test_dense_retrieval_finds_domain_docs_and_abstains(tmp_path: Path) -> None:
    parquet = tmp_path / "inkasso_corpus.parquet"
    builder.build_corpus(builder.DEFAULT_SOURCE, parquet)
    with closing(HybridIndex(parquet, HashNGramEmbedder())) as index:
        cases = [
            (
                "Tilgungsrang nach § 367 BGB inkassoverguetung mahngebuehren "
                "verzugszinsen hauptforderung",
                "inkasso-fct-forderungskomponenten",
            ),
            (
                "bitemporale Adresshistorie dim_adresse_scd2 gueltig_ab gueltig_bis "
                "naechste_beobachtung",
                "inkasso-dim-adresse-scd2",
            ),
            (
                "SEPA-Rücklastschrift Storno storno_von_zahlung_id fct_zahlungen",
                "inkasso-fct-zahlungen",
            ),
        ]
        for query, expected_doc in cases:
            result = index.search(query, mode="dense")
            assert not result.abstain
            assert result.ids[0] == expected_doc

        for short_query, expected_doc in [
            ("Tilgungsrang § 367 BGB", "inkasso-fct-forderungskomponenten"),
            ("bitemporale Adresshistorie", "inkasso-dim-adresse-scd2"),
            ("Rücklastschrift Storno", "inkasso-fct-zahlungen"),
        ]:
            assert index.search(short_query, mode="dense").ids[0] == expected_doc

        unrelated = index.search("Wetterbericht morgen in Rom", mode="dense")
        assert unrelated.abstain


def test_builder_is_python_312_compatible() -> None:
    assert builder.__file__
    ast.parse(Path(builder.__file__).read_text(encoding="utf-8"), feature_version=(3, 12))
