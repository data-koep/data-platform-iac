import http.client
import sys
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock

import duckdb
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from evals.sql import run_eval as runner  # noqa: E402 -- Repo-Wurzel
from stacks.rag import router
from stacks.rag import sql_gate as gate  # noqa: E402 -- Repo-Wurzel

BLOCKED = (Path(__file__).parents[1] / "evals/sql/blocked.txt").read_text().splitlines()


@pytest.mark.parametrize("sql", BLOCKED)
def test_blocked(sql: str) -> None:
    with pytest.raises(ValueError):
        gate.validate_readonly_sql(sql, allowed_tables=gate.GOLD)


@pytest.fixture
def gold(tmp_path: Path) -> Path:
    db = tmp_path / "gold.duckdb"
    runner.build_mini(db)
    return db


def test_scope_and_caps(gold: Path) -> None:
    query = "WITH z AS (SELECT * FROM fct_zahlungen) SELECT * FROM z"
    assert len(gate.execute_readonly_duckdb(gold, query).rows) == 5
    with pytest.raises(ValueError):
        gate.validate_readonly_sql(query, allowed_tables=frozenset({"fct_forderungen"}))
    for op in ("UNION ALL", "INTERSECT", "EXCEPT"):
        part = "SELECT akte_id FROM fct_zahlungen"
        compound = f"{part} {op} {part}"
        for suffix, expected in [("", 2), (" LIMIT 500", 2), (" LIMIT 1", 1)]:
            safe = gate.validate_readonly_sql(
                compound + suffix, allowed_tables=gate.GOLD, max_limit=2
            )
            assert safe.endswith(f" LIMIT {expected}")
    with pytest.raises(ValueError):
        gate.execute_readonly_duckdb(gold, "DELETE FROM fct_zahlungen")


def test_view_file_boundary(gold: Path) -> None:
    outside = gold.parent / "outside.csv"
    outside.write_text("id\n1\n")
    with duckdb.connect(str(gold)) as db:
        db.execute("DROP TABLE fct_zahlungen")
        db.read_csv(str(outside)).create_view("fct_zahlungen")
    with pytest.raises(duckdb.Error, match="(?i)permission|disabled"):
        gate.execute_readonly_duckdb(gold, "SELECT * FROM fct_zahlungen")


def test_match_and_masking(gold: Path) -> None:
    before = gold.read_bytes()
    result = runner.evaluate(gold, mini=True)
    assert result["sql_eval"] == "15/15" and result["passed"]
    assert result["gate_blocks"] == f"{len(BLOCKED)}/{len(BLOCKED)}"
    assert before == gold.read_bytes()
    with duckdb.connect(str(gold)) as db:
        db.execute("UPDATE dim_adresse_scd2 SET ort='Testort'")
    with pytest.raises(ValueError, match="Referenz 15"):
        runner.evaluate(gold, mini=True)


def test_cent_difference(gold: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    original = router.translate

    def changed(question: str) -> str | None:
        if "Restbetrag" in question:
            return "SELECT 156.01 FROM fct_akten_stichtag LIMIT 1"
        return original(question)

    monkeypatch.setattr(runner, "translate", changed)
    result = runner.evaluate(gold, mini=True)
    assert not result["passed"] and result["failures"] == [2, 3]


def test_local_model(gold: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client = Mock()
    response = client.getresponse.return_value
    response.status = 200
    response.read.return_value = b'{"choices":[{"message":{"content":"DROP TABLE fct_zahlungen"}}]}'
    monkeypatch.setattr(http.client, "HTTPConnection", lambda *a, **kw: client)
    result = runner.evaluate(gold, mini=True, model="stub")
    assert result["sql_eval"] == "0/15" and not result["passed"]
    assert "INSERT INTO" not in client.request.call_args.args[2]
    assert runner.scalar(gold, "SELECT count(*) FROM fct_zahlungen") == 5


def test_routes(gold: Path) -> None:
    corpus = runner.ROOT.parent / "rag/fixtures/dba_pg_mini.parquet"
    result = router.route("Wie hoch ist der Restbetrag am letzten Stichtag?", gold, corpus)
    assert result["route"] == "sql" and result["rows"] == [(Decimal("156.00"),)]
    assert router.route("Why does pg_stat_activity show COMMIT?", gold, corpus)["route"] == "rag"
    for unknown in ("Wetterbericht?", "SELECT * FROM fct_zahlungen", "Saldo für Akte 123?"):
        assert router.route(unknown, gold, corpus) == {"route": "abstain"}


def test_keyword_free_retrieval(gold: Path) -> None:
    corpus = runner.ROOT.parent / "rag/fixtures/dba_pg_mini.parquet"
    question = "Does CREATE INDEX CONCURRENTLY take longer while writers stay online?"
    result = router.route(question, gold, corpus)
    assert result["route"] == "rag"
    assert isinstance(result["sources"], list) and result["sources"][0]["doc_id"] == "syn020"


def test_analytics_runtime() -> None:
    import ast

    for module in (runner, router, gate):
        assert module.__file__
        ast.parse(Path(module.__file__).read_text(), feature_version=(3, 12))


def test_bronze_view(gold: Path) -> None:
    bronze = gold.parent / "bronze"
    bronze.mkdir()
    with duckdb.connect(str(gold)) as db:
        db.table("fct_zahlungen").write_parquet(str(bronze / "zahlungen.parquet"))
        db.execute("DROP TABLE fct_zahlungen")
        db.read_parquet(str(bronze / "zahlungen.parquet")).create_view("fct_zahlungen")
    assert runner.scalar(gold, "SELECT count(*) FROM fct_zahlungen") == 5


@pytest.mark.parametrize("restrict_spill", [False, True])
@pytest.mark.parametrize(("flag", "limit"), [(None, "4GB"), ("1", "20GB"), ("99GB", "4GB")])
def test_readonly_spill(
    gold: Path, monkeypatch: pytest.MonkeyPatch, restrict_spill: bool, flag: str | None, limit: str
) -> None:
    if flag is None:
        monkeypatch.delenv("INKASSO_SQL_VM_SPILL", raising=False)
    else:
        monkeypatch.setenv("INKASSO_SQL_VM_SPILL", flag)
    with duckdb.connect(str(gold)) as db:
        db.execute("DROP TABLE fct_zahlungen")
        db.execute("""CREATE VIEW fct_zahlungen AS
            SELECT row_number() OVER (ORDER BY md5(i::VARCHAR)) AS n
            FROM range(250000) AS t(i)""")
    # Blockiert DuckDBs Standardpfad auch wenn CI als root läuft.
    reserved = gold.with_suffix(".duckdb.tmp")
    reserved.write_text("read-only")
    connect = duckdb.connect

    def constrained(
        path: str, *, read_only: bool, config: dict[str, int | str]
    ) -> duckdb.DuckDBPyConnection:
        assert config["max_temp_directory_size"] == limit
        if restrict_spill:
            config["max_temp_directory_size"] = "1MB"
        return connect(path, read_only=read_only, config={**config, "memory_limit": "32MB"})

    monkeypatch.setattr(duckdb, "connect", constrained)
    sql = "SELECT max(n) FROM fct_zahlungen"
    if restrict_spill:
        with pytest.raises(duckdb.OutOfMemoryException, match="max_temp_directory_size"):
            runner.scalar(gold, sql)
    else:
        assert runner.scalar(gold, sql) == 250000
    assert reserved.read_text() == "read-only"
