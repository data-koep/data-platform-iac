"""Integration mit dem isolierten PostgreSQL-Testdienst und echten Parquet-Dateien."""

import json
import os
from datetime import date
from decimal import Decimal
from pathlib import Path

import duckdb
import pytest
from bronze import export_day
from test_inkasso_pg_integration import _apply_all_sql_scripts, _connect, _seed_minimal_case

FIXTURES = Path(__file__).parent / "fixtures"


def build_observed_days(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("INKASSO_ANALYTICS_ROOT", str(tmp_path))
    monkeypatch.setenv("INKASSO_PG_HOST", "127.0.0.1")
    monkeypatch.setenv("INKASSO_PG_PORT", os.environ.get("PG_TEST_PORT", "5432"))
    monkeypatch.setenv("INKASSO_ETL_RO_PASSWORD", "test_password_ro_ci_only")
    with _connect("inkasso_admin", "test_password_admin_ci_only") as admin:
        _apply_all_sql_scripts(admin)
        with admin.transaction(), admin.cursor() as cur:
            cur.execute(
                "TRUNCATE inkasso.mandanten, inkasso.schuldner, "
                "inkasso.simulator_laeufe RESTART IDENTITY CASCADE"
            )
            cur.execute("ALTER TABLE inkasso.akten ALTER COLUMN akte_id RESTART WITH 102")
            _seed_minimal_case(cur)
            cur.execute((FIXTURES / "januar.sql").read_text())
        jan = date(2026, 1, 31)
        feb = date(2026, 2, 4)
        export_day(jan)
        january = tmp_path / "bronze/stichtag=2026-01-31"
        before = {p.name: p.read_bytes() for p in january.iterdir()}
        export_day(jan)
        assert before == {p.name: p.read_bytes() for p in january.iterdir()}
        assert json.loads(before["manifest.json"])["gesamt"] == "150.00"

        with duckdb.connect() as db:
            assert db.execute(
                "SELECT ursprungsbetrag_eur FROM read_parquet(?)",
                [str(january / "forderungen.parquet")],
            ).fetchone() == (Decimal("100.25"),)
        with admin.cursor() as cur:
            cur.execute("UPDATE inkasso.mandanten SET firmenname='Geändert'")
        with pytest.raises(ValueError, match="verändert"):
            export_day(jan)
        with admin.transaction(), admin.cursor() as cur:
            cur.execute((FIXTURES / "februar.sql").read_text())
        with pytest.raises(ValueError, match="Stichtag"):
            export_day(jan)
        with monkeypatch.context() as failed:

            def interrupt_publish(source: Path, target: Path) -> None:
                raise OSError("Abbruch vor Publish")

            failed.setattr(Path, "rename", interrupt_publish)
            with pytest.raises(OSError, match="Abbruch"):
                export_day(feb)
        assert sorted(p.name for p in (tmp_path / "bronze").iterdir()) == ["stichtag=2026-01-31"]
        export_day(feb)
        # Partiell maskierte historische Adressen behalten weiterhin andere PII.
        address = january / "schuldner_adressen.parquet"
        with duckdb.connect() as db:
            db.execute(
                "COPY (SELECT * REPLACE(NULL::VARCHAR AS strasse) "
                "FROM read_parquet(?, hive_partitioning=false)) TO ? (FORMAT PARQUET)",
                [str(address), str(address.with_suffix(".tmp"))],
            )
        address.with_suffix(".tmp").replace(address)
        (tmp_path / "tombstones.txt").write_text("1\n")
        export_day(feb)
        (tmp_path / "tombstones.txt").unlink()
        export_day(feb)
        with duckdb.connect() as db:
            assert db.execute(
                "select vorname from read_parquet(?)",
                [str(tmp_path / "bronze/stichtag=2026-01-31/schuldner.parquet")],
            ).fetchone() == (None,)
        with duckdb.connect() as db:
            assert db.execute("SELECT plz,ort FROM read_parquet(?)", [str(address)]).fetchone() == (
                None,
                None,
            )
        # Ein fachlich unveränderter nächster Tag darf nur Laufmetadaten ergänzen.
        with admin.cursor() as cur:
            cur.execute("DELETE FROM inkasso.schuldner_adressen WHERE adresse_id=1")
            cur.execute(
                "UPDATE inkasso.schuldner_adressen SET ort='Testort', "
                "adressstatus='postruecklaeufer' WHERE adresse_id=2"
            )
            cur.execute("""INSERT INTO inkasso.simulator_laeufe (modus,status,stichtag,seed)
                VALUES ('tick','completed','2026-02-05',1)""")
        export_day(date(2026, 2, 5))
        with duckdb.connect() as db:
            assert db.execute(
                "SELECT count(*) FROM read_parquet(?)",
                [str(tmp_path / "bronze/stichtag=2026-02-05/akten.parquet")],
            ).fetchone() == (0,)
            assert db.execute(
                "SELECT adresse_id, entfernt, ort FROM read_parquet(?) ORDER BY 1",
                [str(tmp_path / "bronze/stichtag=2026-02-05/schuldner_adressen.parquet")],
            ).fetchall() == [(1, True, None), (2, False, None)]
        future = tmp_path / "bronze/stichtag=2099-01-01"
        future.mkdir()
        with pytest.raises(ValueError, match="vor der veröffentlichten Historie"):
            export_day()
        future.rmdir()
        with admin.cursor() as cur:
            cur.execute("ALTER VIEW inkasso.v_tages_kennzahlen RENAME TO kennzahlen_fixture")
            try:
                cur.execute("""CREATE VIEW inkasso.v_tages_kennzahlen AS SELECT
                    anzahl_akten + 1 AS anzahl_akten, anzahl_forderungen, anzahl_tilgungen,
                    gesamtforderung_eur, getilgt_gesamt_eur FROM inkasso.kennzahlen_fixture""")
                cur.execute("GRANT SELECT ON inkasso.v_tages_kennzahlen TO inkasso_etl_ro")
                with pytest.raises(ValueError, match="Bronze-Akten"):
                    export_day()
            finally:
                cur.execute("DROP VIEW IF EXISTS inkasso.v_tages_kennzahlen")
                cur.execute("ALTER VIEW inkasso.kennzahlen_fixture RENAME TO v_tages_kennzahlen")
        assert sum(p.stat().st_size for p in tmp_path.rglob("*.parquet")) < 50_000_000


@pytest.mark.pg_integration
def test_bronze(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    build_observed_days(tmp_path, monkeypatch)
