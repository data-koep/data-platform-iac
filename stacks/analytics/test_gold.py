"""End-to-End-Abnahme über Monatsgrenze, Adresswechsel und Löschfall."""

import json
import os
import subprocess
from decimal import Decimal
from pathlib import Path

import duckdb
import pytest
from test_bronze import build_observed_days


@pytest.mark.pg_integration
def test_gold(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    build_observed_days(tmp_path, monkeypatch)
    subprocess.run(["dbt", "parse", "--project-dir", "dbt", "--profiles-dir", "dbt"], check=True)
    subprocess.run(["sqlfluff", "lint", "dbt/models", "dbt/tests", "dbt/macros"], check=True)
    subprocess.run(
        ["dbt", "build", "--project-dir", "dbt", "--profiles-dir", "dbt"],
        check=True,
        env={**os.environ, "DBT_SEND_ANONYMOUS_USAGE_STATS": "false"},
    )
    with duckdb.connect(str(tmp_path / "gold.duckdb")) as db:
        assert db.execute(
            "select restbetrag_eur,adresse_id from fct_akten_stichtag order by stichtag"
        ).fetchall() == [(Decimal("0"), 1), (Decimal("156"), 2), (Decimal("156"), 2)]
        assert db.execute("SELECT count(*) FROM int_aktensalden").fetchone() == (2,)

        assert db.execute("""SELECT count(*) FROM dim_adresse_scd2 WHERE schuldner_id=1
            AND coalesce(strasse,hausnummer,plz,ort) IS NOT NULL""").fetchone() == (0,)
        expected = db.execute("FROM fct_akten_stichtag ORDER BY ALL").fetchall()
        changes = db.execute("FROM int_aktensalden ORDER BY ALL").fetchall()
    cmd = ["dbt", "build", "--project-dir", "dbt", "--profiles-dir", "dbt"]
    subprocess.run(cmd, check=True)
    with duckdb.connect(str(tmp_path / "gold.duckdb")) as db:
        assert db.execute("FROM fct_akten_stichtag ORDER BY ALL").fetchall() == expected
        assert db.execute("FROM int_aktensalden ORDER BY ALL").fetchall() == changes
        assert db.execute(
            "SELECT count(*) FROM fct_zahlungen WHERE betrag_eur<0 "
            "AND storno_von_zahlung_id IS NOT NULL"
        ).fetchone() == (2,)

    def rejected(name: str) -> None:
        result = subprocess.run(
            ["dbt", "test", "--select", name, *cmd[2:]], capture_output=True, text=True
        )
        assert result.returncode == 1 and "Got " in result.stdout, result.stdout

    manifest = tmp_path / "bronze/stichtag=2026-02-04/manifest.json"
    original = manifest.read_bytes()
    for field, value, guard in [
        ("gesamt", "156.01", "reconciliation"),
        ("vorgaenger", "2026-01-30", "partitionen_vollstaendig"),
    ]:
        manifest.write_text(json.dumps({**json.loads(original), field: value}))
        rejected(guard)
        manifest.write_bytes(original)
    with duckdb.connect(str(tmp_path / "gold.duckdb")) as db:
        db.execute("""CREATE OR REPLACE VIEW dim_adresse_scd2 AS SELECT * REPLACE
            (NULL::DATE AS gueltig_bis) FROM stg_schuldner_adressen""")
    rejected("scd2_intervalle")
    (tmp_path / "bronze/stichtag=2026-02-04/mandanten.parquet").unlink()
    rejected("partitionen_vollstaendig")
