"""End-to-End-Abnahme über Monatsgrenze, Adresswechsel und Löschfall."""

import os
import subprocess
from decimal import Decimal
from pathlib import Path

import duckdb
import pytest
from test_bronze import build_observed_days


def test_gold(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    build_observed_days(tmp_path, monkeypatch)
    subprocess.run(["dbt", "parse", "--project-dir", "dbt", "--profiles-dir", "dbt"], check=True)
    subprocess.run(["sqlfluff", "lint", "dbt/models", "dbt/tests"], check=True)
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

    (tmp_path / "bronze/stichtag=2026-02-04/mandanten.parquet").unlink()
    failure = subprocess.run(
        [
            "dbt",
            "test",
            "--select",
            "partitionen_vollstaendig",
            "--project-dir",
            "dbt",
            "--profiles-dir",
            "dbt",
        ],
        capture_output=True,
        text=True,
    )
    assert failure.returncode == 1 and "Got 1 result" in failure.stdout
