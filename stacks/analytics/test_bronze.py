"""Integration mit dem isolierten PostgreSQL-Testdienst und echten Parquet-Dateien."""

import os
from datetime import date
from pathlib import Path

import duckdb
import pytest
from bronze import export_day
from test_inkasso_pg_integration import _apply_all_sql_scripts, _connect, _seed_minimal_case

FIXTURES = Path(__file__).parent / "fixtures"


def build_observed_days(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("INKASSO_ANALYTICS_ROOT", str(tmp_path))
    monkeypatch.setenv("INKASSO_PG_HOST", "127.0.0.1")
    monkeypatch.setenv("INKASSO_PG_PORT", os.environ["PG_TEST_PORT"])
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
        (tmp_path / "tombstones.txt").write_text("1\n")
        export_day(feb)
        (tmp_path / "tombstones.txt").unlink()
        export_day(feb)
        with duckdb.connect() as db:
            assert db.execute(
                "select vorname from read_parquet(?)",
                [str(tmp_path / "bronze/stichtag=2026-01-31/schuldner.parquet")],
            ).fetchone() == (None,)
        # Ein fachlich unveränderter nächster Tag darf nur Laufmetadaten ergänzen.
        with admin.cursor() as cur:
            cur.execute("""INSERT INTO inkasso.simulator_laeufe (modus,status,stichtag,seed)
                VALUES ('tick','completed','2026-02-05',1)""")
        export_day(date(2026, 2, 5))
        with duckdb.connect() as db:
            assert db.execute(
                "SELECT count(*) FROM read_parquet(?)",
                [str(tmp_path / "bronze/stichtag=2026-02-05/akten.parquet")],
            ).fetchone() == (0,)
        assert sum(p.stat().st_size for p in tmp_path.rglob("*.parquet")) < 50_000_000


def test_bronze(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    build_observed_days(tmp_path, monkeypatch)
