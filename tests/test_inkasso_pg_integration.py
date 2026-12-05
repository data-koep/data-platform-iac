"""Echte PostgreSQL-18-Integrationstests fuer Schema, Constraints, Rollen & COPY (Issue #3).

Laeuft verpflichtend im GitHub-CI-Gate (`PostgreSQL Integration Tests`) sowie gegen
eine lokale/VM-103-Testinstanz via `uv run pytest -m pg_integration`.
"""

from __future__ import annotations

import io
import os
import time
from collections.abc import Iterator
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import psycopg
import pytest
from psycopg import errors, sql

REPO_ROOT = Path(__file__).resolve().parent.parent
SQL_DIR = REPO_ROOT / "stacks" / "inkasso" / "sql"

EXPECTED_TABLES = {
    "mandanten",
    "schuldner",
    "schuldner_adressen",
    "akten",
    "forderungen",
    "mahnstufen_verlauf",
    "zahlungsplaene",
    "zahlungen",
    "tilgungs_zuordnungen",
    "simulator_laeufe",
}
EXPECTED_VIEWS = {"v_akten_saldo", "v_tages_kennzahlen"}


def _pg_cfg() -> dict[str, Any]:
    return {
        "host": os.environ.get("PG_TEST_HOST", "127.0.0.1"),
        "port": int(os.environ.get("PG_TEST_PORT", "5432")),
        "dbname": os.environ.get("PG_TEST_DB", "inkasso"),
        "admin_user": os.environ.get("PG_TEST_ADMIN_USER", "inkasso_admin"),
        "admin_password": os.environ.get("PG_TEST_ADMIN_PASSWORD", "test_password_admin_ci_only"),
        "app_password": os.environ.get("PG_TEST_APP_PASSWORD", "test_password_app_ci_only"),
        "ro_password": os.environ.get("PG_TEST_RO_PASSWORD", "test_password_ro_ci_only"),
    }


def _connect(user: str, password: str) -> psycopg.Connection[tuple[Any, ...]]:
    cfg = _pg_cfg()
    return psycopg.connect(
        host=cfg["host"],
        port=cfg["port"],
        dbname=cfg["dbname"],
        user=user,
        password=password,
        autocommit=True,
        connect_timeout=5,
    )


def _apply_all_sql_scripts(conn: psycopg.Connection[tuple[Any, ...]]) -> None:
    cfg = _pg_cfg()
    with conn.transaction(), conn.cursor() as cur:
        cur.execute((SQL_DIR / "01_inkasso_schema.sql").read_text(encoding="utf-8"))
        cur.execute((SQL_DIR / "02_inkasso_indexes.sql").read_text(encoding="utf-8"))
        cur.execute("SELECT set_config('inkasso.app_pw', %s, true)", (cfg["app_password"],))
        cur.execute("SELECT set_config('inkasso.ro_pw', %s, true)", (cfg["ro_password"],))
        cur.execute((SQL_DIR / "03_inkasso_roles.sql").read_text(encoding="utf-8"))
        cur.execute((SQL_DIR / "04_post_bulk_finalize.sql").read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def admin_conn() -> Iterator[psycopg.Connection[tuple[Any, ...]]]:
    cfg = _pg_cfg()
    with _connect(cfg["admin_user"], cfg["admin_password"]) as conn:
        _apply_all_sql_scripts(conn)
        yield conn


@pytest.fixture()
def clean_tables(
    admin_conn: psycopg.Connection[tuple[Any, ...]],
) -> Iterator[psycopg.Connection[tuple[Any, ...]]]:
    with admin_conn.transaction(), admin_conn.cursor() as cur:
        cur.execute(
            """
            TRUNCATE TABLE
                inkasso.tilgungs_zuordnungen,
                inkasso.zahlungen,
                inkasso.zahlungsplaene,
                inkasso.mahnstufen_verlauf,
                inkasso.forderungen,
                inkasso.akten,
                inkasso.schuldner_adressen,
                inkasso.schuldner,
                inkasso.mandanten,
                inkasso.simulator_laeufe
            RESTART IDENTITY CASCADE
            """
        )
    yield admin_conn


def _seed_minimal_case(cur: psycopg.Cursor[tuple[Any, ...]]) -> dict[str, int]:
    cur.execute(
        """
        INSERT INTO inkasso.mandanten
            (mandant_nr, firmenname, branche, vertragsmodell, erfolgshonorar_prozent)
        VALUES ('MND-001', 'Test Mandant GmbH', 'e_commerce', 'erfolgshonorar', 12.50)
        RETURNING mandant_id
        """
    )
    row = cur.fetchone()
    assert row is not None
    mandant_id = int(row[0])

    cur.execute(
        """
        INSERT INTO inkasso.schuldner
            (schuldner_nr, schuldner_typ, anrede, vorname, nachname,
             geburtsdatum, bonitaets_score, risikoklasse)
        VALUES ('SCH-000001', 'privatperson', 'Frau', 'Anna', 'Mueller', '1990-05-10', 420, 'B')
        RETURNING schuldner_id
        """
    )
    row = cur.fetchone()
    assert row is not None
    schuldner_id = int(row[0])

    cur.execute(
        """
        INSERT INTO inkasso.schuldner_adressen
            (schuldner_id, strasse, hausnummer, plz, ort, gueltig_ab, ist_aktuell)
        VALUES (%s, 'Hauptstrasse', '12', '53474', 'Bad Neuenahr-Ahrweiler', '2020-01-01', TRUE)
        """,
        (schuldner_id,),
    )

    cur.execute(
        """
        INSERT INTO inkasso.akten
            (aktenzeichen, mandant_id, schuldner_id, sachbearbeiter_team,
             aktenstatus, uebergabe_datum, verjaehrung_datum, risikoklasse)
        VALUES ('IK-2024-000001', %s, %s, 'vorgerichtlich_a',
                'vorgerichtlich', '2024-03-01', '2027-12-31', 'B')
        RETURNING akte_id
        """,
        (mandant_id, schuldner_id),
    )
    row = cur.fetchone()
    assert row is not None
    akte_id = int(row[0])

    cur.execute(
        """
        INSERT INTO inkasso.forderungen
            (akte_id, rechnungs_nr, forderungsart, ursprungsbetrag_eur,
             mahngebuehren_eur, verzugszinsen_eur, inkassoverguetung_eur,
             rechnungsdatum, faelligkeitsdatum, verzug_seit)
        VALUES (%s, 'RE-001', 'warenlieferung', 200.00, 5.00, 10.90, 44.10,
                '2024-01-01', '2024-01-15', '2024-01-16')
        RETURNING forderung_id
        """,
        (akte_id,),
    )
    row = cur.fetchone()
    assert row is not None
    forderung_id = int(row[0])

    return {
        "mandant_id": mandant_id,
        "schuldner_id": schuldner_id,
        "akte_id": akte_id,
        "forderung_id": forderung_id,
    }


@pytest.mark.pg_integration
def test_sql_scripts_are_idempotent_and_create_expected_objects(
    admin_conn: psycopg.Connection[tuple[Any, ...]],
) -> None:
    # Zweiter voller Lauf muss fehlerfrei und idempotent durchlaufen
    _apply_all_sql_scripts(admin_conn)

    with admin_conn.cursor() as cur:
        cur.execute(
            """
            SELECT table_name, table_type
            FROM information_schema.tables
            WHERE table_schema = 'inkasso'
            """
        )
        rows = cur.fetchall()

    tables = {name for name, ttype in rows if ttype == "BASE TABLE"}
    views = {name for name, ttype in rows if ttype == "VIEW"}
    assert tables == EXPECTED_TABLES
    assert views == EXPECTED_VIEWS


@pytest.mark.pg_integration
def test_schema_constraints_reject_invalid_domain_states_negative(
    clean_tables: psycopg.Connection[tuple[Any, ...]],
) -> None:
    with clean_tables.transaction(), clean_tables.cursor() as cur:
        ids = _seed_minimal_case(cur)

        # 1. Gewerbe ohne Firmenname verboten
        with pytest.raises(errors.CheckViolation), clean_tables.transaction():
            cur.execute(
                """
                INSERT INTO inkasso.schuldner
                    (schuldner_nr, schuldner_typ, anrede, bonitaets_score, risikoklasse)
                VALUES ('SCH-BAD-1', 'gewerbe', 'Firma', 300, 'C')
                """
            )

        # 2. SCD2: ist_aktuell=TRUE mit gueltig_bis IS NOT NULL verboten
        with pytest.raises(errors.CheckViolation), clean_tables.transaction():
            cur.execute(
                """
                INSERT INTO inkasso.schuldner_adressen
                    (schuldner_id, strasse, hausnummer, plz, ort,
                     gueltig_ab, gueltig_bis, ist_aktuell)
                VALUES (%s, 'Testweg', '1', '10115', 'Berlin', '2021-01-01', '2021-12-31', TRUE)
                """,
                (ids["schuldner_id"],),
            )

        # 3. SCD2: Zweite aktuelle Adresse fuer selben Schuldner verboten
        with pytest.raises(errors.UniqueViolation), clean_tables.transaction():
            cur.execute(
                """
                INSERT INTO inkasso.schuldner_adressen
                    (schuldner_id, strasse, hausnummer, plz, ort, gueltig_ab, ist_aktuell)
                VALUES (%s, 'Ringstrasse', '5', '10115', 'Berlin', '2022-01-01', TRUE)
                """,
                (ids["schuldner_id"],),
            )

        # 4. Akte abgeschlossen ohne abgeschlossen_am verboten
        with pytest.raises(errors.CheckViolation), clean_tables.transaction():
            cur.execute(
                """
                INSERT INTO inkasso.akten
                    (aktenzeichen, mandant_id, schuldner_id, sachbearbeiter_team,
                     aktenstatus, uebergabe_datum, verjaehrung_datum, risikoklasse)
                VALUES ('IK-BAD-1', %s, %s, 'vorgerichtlich_a',
                        'abgeschlossen_bezahlt', '2024-03-01', '2027-12-31', 'B')
                """,
                (ids["mandant_id"], ids["schuldner_id"]),
            )

        # 5. Forderung: verzug_seit < faelligkeitsdatum verboten
        with pytest.raises(errors.CheckViolation), clean_tables.transaction():
            cur.execute(
                """
                INSERT INTO inkasso.forderungen
                    (akte_id, rechnungs_nr, forderungsart, ursprungsbetrag_eur,
                     rechnungsdatum, faelligkeitsdatum, verzug_seit)
                VALUES (%s, 'RE-BAD', 'warenlieferung', 50.00,
                        '2024-01-10', '2024-01-20', '2024-01-19')
                """,
                (ids["akte_id"],),
            )

        # 6. Zahlung: positive Ruecklastschrift verboten
        with pytest.raises(errors.CheckViolation), clean_tables.transaction():
            cur.execute(
                """
                INSERT INTO inkasso.zahlungen
                    (akte_id, zahlungs_ref, betrag_eur, buchungsdatum, wertstellungsdatum,
                     zahlungsweg, verwendungszweck, zahlungsstatus)
                VALUES (%s, 'RLS-BAD-POS', 50.00, '2024-04-01', '2024-04-01',
                        'lastschrift', 'Fehlerhafte RLS', 'ruecklastschrift')
                """,
                (ids["akte_id"],),
            )

        # 7. Zahlung: negative Normalzahlung verboten
        with pytest.raises(errors.CheckViolation), clean_tables.transaction():
            cur.execute(
                """
                INSERT INTO inkasso.zahlungen
                    (akte_id, zahlungs_ref, betrag_eur, buchungsdatum, wertstellungsdatum,
                     zahlungsweg, verwendungszweck, zahlungsstatus)
                VALUES (%s, 'ZLG-BAD-NEG', -50.00, '2024-04-01', '2024-04-01',
                        'ueberweisung', 'Fehlerhafte Zahlung', 'verbucht')
                """,
                (ids["akte_id"],),
            )

        # 8. Lifecycle: zweiter completed-Tick fuer selben Stichtag verboten (failed erlaubt)
        cur.execute(
            """
            INSERT INTO inkasso.simulator_laeufe (modus, status, stichtag, seed)
            VALUES ('tick', 'failed', '2026-01-02', 42),
                   ('tick', 'completed', '2026-01-02', 42)
            """
        )
        with pytest.raises(errors.UniqueViolation), clean_tables.transaction():
            cur.execute(
                """
                INSERT INTO inkasso.simulator_laeufe (modus, status, stichtag, seed)
                VALUES ('tick', 'completed', '2026-01-02', 42)
                """
            )


@pytest.mark.pg_integration
def test_copy_explicit_ids_with_generated_always_and_finalize_sequence_sync(
    clean_tables: psycopg.Connection[tuple[Any, ...]],
) -> None:
    cfg = _pg_cfg()
    csv_payload = (
        "100\tMND-100\tBulk Mandant Eins\tenergie\tpauschale\t5.00\t14\tt\n"
        "101\tMND-101\tBulk Mandant Zwei\tverlag\terfolgshonorar\t15.00\t14\tt\n"
    )

    with _connect("inkasso_app", cfg["app_password"]) as app_conn:
        with (
            app_conn.transaction(),
            app_conn.cursor() as cur,
            # COPY muss explizite IDs auch bei GENERATED ALWAYS AS IDENTITY akzeptieren
            cur.copy(
                """
                COPY inkasso.mandanten
                    (mandant_id, mandant_nr, firmenname, branche, vertragsmodell,
                     erfolgshonorar_prozent, mahnfrist_tage, aktiv)
                FROM STDIN
                """
            ) as copy,
        ):
            copy.write(io.StringIO(csv_payload).read())

        # Direktes INSERT mit expliziter ID muss von GENERATED ALWAYS abgelehnt werden
        with (
            pytest.raises(errors.GeneratedAlways),
            app_conn.transaction(),
            app_conn.cursor() as cur,
        ):
            cur.execute(
                """
                INSERT INTO inkasso.mandanten
                    (mandant_id, mandant_nr, firmenname, branche, vertragsmodell,
                     erfolgshonorar_prozent)
                VALUES (102, 'MND-102', 'Illegal Override', 'energie', 'pauschale', 5.00)
                """
            )

    # Admin fuehrt Post-Bulk-Finalize aus (setval + ANALYZE)
    with clean_tables.transaction(), clean_tables.cursor() as cur:
        cur.execute((SQL_DIR / "04_post_bulk_finalize.sql").read_text(encoding="utf-8"))

    # Danach vergibt INSERT durch inkasso_app automatisch ID 102 ohne Kollision
    with (
        _connect("inkasso_app", cfg["app_password"]) as app_conn,
        app_conn.transaction(),
        app_conn.cursor() as cur,
    ):
        cur.execute(
            """
                INSERT INTO inkasso.mandanten
                    (mandant_nr, firmenname, branche, vertragsmodell, erfolgshonorar_prozent)
                VALUES ('MND-102', 'Folge Mandant', 'gesundheit', 'hybrid', 8.00)
                RETURNING mandant_id
                """
        )
        row = cur.fetchone()
        assert row is not None
        assert int(row[0]) == 102


@pytest.mark.pg_integration
def test_aktualisiert_am_trigger_and_views_cent_accuracy(
    clean_tables: psycopg.Connection[tuple[Any, ...]],
) -> None:
    cfg = _pg_cfg()
    with _connect("inkasso_app", cfg["app_password"]) as app_conn:
        with app_conn.transaction(), app_conn.cursor() as cur:
            ids = _seed_minimal_case(cur)
            cur.execute(
                "SELECT aktualisiert_am FROM inkasso.forderungen WHERE forderung_id = %s",
                (ids["forderung_id"],),
            )
            before_row = cur.fetchone()
            assert before_row is not None
            before_ts = before_row[0]

            # Zahlung 100 EUR (44.10 Inkasso + 5.00 Mahn + 10.90 Zins + 40.00 HF)
            cur.execute(
                """
                INSERT INTO inkasso.zahlungen
                    (akte_id, zahlungs_ref, betrag_eur, buchungsdatum, wertstellungsdatum,
                     zahlungsweg, verwendungszweck, zahlungsstatus)
                VALUES (%s, 'ZLG-1', 100.00, '2024-03-10', '2024-03-09',
                        'lastschrift', 'Teilzahlung', 'storniert')
                RETURNING zahlung_id
                """,
                (ids["akte_id"],),
            )
            z_row = cur.fetchone()
            assert z_row is not None
            z1_id = int(z_row[0])

            fid = ids["forderung_id"]
            stichtag = date(2024, 3, 10)
            cur.executemany(
                """
                INSERT INTO inkasso.tilgungs_zuordnungen
                    (zahlung_id, forderung_id, tilgungsart, betrag_eur, zugeordnet_am)
                VALUES (%s, %s, %s, %s, %s)
                """,
                [
                    (z1_id, fid, "inkassoverguetung", Decimal("44.10"), stichtag),
                    (z1_id, fid, "mahngebuehren", Decimal("5.00"), stichtag),
                    (z1_id, fid, "verzugszinsen", Decimal("10.90"), stichtag),
                    (z1_id, fid, "hauptforderung", Decimal("40.00"), stichtag),
                ],
            )

            # Exakte Ruecklastschrift auf originalen tilgungsarten -> Netto-Tilgung 0.00 EUR
            cur.execute(
                """
                INSERT INTO inkasso.zahlungen
                    (akte_id, zahlungs_ref, betrag_eur, buchungsdatum, wertstellungsdatum,
                     zahlungsweg, verwendungszweck, zahlungsstatus, ruecklaeufer_grund,
                     storno_von_zahlung_id)
                VALUES (%s, 'RLS-1', -100.00, '2024-03-15', '2024-03-15',
                        'lastschrift', 'RLS zu ZLG-1', 'ruecklastschrift', 'AM04', %s)
                RETURNING zahlung_id
                """,
                (ids["akte_id"], z1_id),
            )
            r_row = cur.fetchone()
            assert r_row is not None
            rls_id = int(r_row[0])

            cur.execute(
                """
                INSERT INTO inkasso.tilgungs_zuordnungen
                    (zahlung_id, forderung_id, tilgungsart, betrag_eur, zugeordnet_am)
                SELECT %s, forderung_id, tilgungsart, -betrag_eur, DATE '2024-03-15'
                FROM inkasso.tilgungs_zuordnungen
                WHERE zahlung_id = %s
                """,
                (rls_id, z1_id),
            )

        # Zweite Transaktion mit leichtem Abstand prueft Trigger setze_aktualisiert_am()
        time.sleep(0.02)
        with app_conn.transaction(), app_conn.cursor() as cur:
            cur.execute(
                """
                UPDATE inkasso.forderungen
                SET mahngebuehren_eur = mahngebuehren_eur + 6.00
                WHERE forderung_id = %s
                RETURNING aktualisiert_am
                """,
                (ids["forderung_id"],),
            )
            after_row = cur.fetchone()
            assert after_row is not None
            assert after_row[0] > before_ts

    # Read-Only-Pruefung ueber inkasso_etl_ro gegen beide Views
    with _connect("inkasso_etl_ro", cfg["ro_password"]) as ro_conn, ro_conn.cursor() as cur:
        cur.execute(
            "SELECT gesamtforderung_eur, getilgt_eur, restbetrag_eur FROM inkasso.v_akten_saldo"
        )
        saldo = cur.fetchone()
        # 200.00 + (5.00 + 6.00) + 10.90 + 44.10 = 266.00; getilgt nach RLS = 0.00
        assert saldo == (Decimal("266.00"), Decimal("0.00"), Decimal("266.00"))

        cur.execute(
            "SELECT anzahl_akten, gesamtforderung_eur, getilgt_gesamt_eur "
            "FROM inkasso.v_tages_kennzahlen"
        )
        tages = cur.fetchone()
        assert tages == (1, Decimal("266.00"), Decimal("0.00"))


@pytest.mark.pg_integration
def test_least_privilege_roles_and_public_hardening_negative(
    clean_tables: psycopg.Connection[tuple[Any, ...]],
) -> None:
    cfg = _pg_cfg()
    with clean_tables.transaction(), clean_tables.cursor() as cur:
        _seed_minimal_case(cur)

    # 1. inkasso_etl_ro: SELECT OK auf allen Tabellen/Views; Schreiben/DDL verboten
    with _connect("inkasso_etl_ro", cfg["ro_password"]) as ro_conn:
        with ro_conn.cursor() as cur:
            for obj in sorted(EXPECTED_TABLES | EXPECTED_VIEWS):
                query = sql.SQL("SELECT count(*) FROM inkasso.{}").format(sql.Identifier(obj))
                cur.execute(query)
                assert cur.fetchone() is not None

        for forbidden_sql in (
            "INSERT INTO inkasso.mandanten (mandant_nr, firmenname, branche, vertragsmodell, "
            "erfolgshonorar_prozent) VALUES ('RO-X', 'X', 'energie', 'pauschale', 1.00)",
            "UPDATE inkasso.mandanten SET aktiv = FALSE",
            "DELETE FROM inkasso.mandanten",
            "CREATE TABLE inkasso.ro_forbidden (id int)",
            "CREATE TABLE public.ro_forbidden (id int)",
        ):
            with (
                pytest.raises(errors.InsufficientPrivilege),
                ro_conn.transaction(),
                ro_conn.cursor() as cur,
            ):
                cur.execute(forbidden_sql)

    # 2. inkasso_app: kein DELETE, kein TRUNCATE, kein DDL, kein setval() (SEQUENCE UPDATE)
    with _connect("inkasso_app", cfg["app_password"]) as app_conn:
        for forbidden_sql in (
            "DELETE FROM inkasso.mandanten",
            "TRUNCATE TABLE inkasso.mandanten",
            "DROP TABLE inkasso.simulator_laeufe",
            "CREATE TABLE inkasso.app_forbidden (id int)",
            "CREATE TABLE public.app_forbidden (id int)",
            "SELECT setval(pg_get_serial_sequence('inkasso.mandanten', 'mandant_id'), 999, true)",
        ):
            with (
                pytest.raises(errors.InsufficientPrivilege),
                app_conn.transaction(),
                app_conn.cursor() as cur,
            ):
                cur.execute(forbidden_sql)

    # 3. PUBLIC-Hardening: Rolle ohne explizite Grants darf nicht auf DB zugreifen
    probe_pw = "test_password_probe_ci_only"
    try:
        with clean_tables.transaction(), clean_tables.cursor() as cur:
            cur.execute(
                """
                DO $$
                BEGIN
                    IF NOT EXISTS (
                        SELECT 1 FROM pg_roles WHERE rolname = 'inkasso_public_probe'
                    ) THEN
                        CREATE ROLE inkasso_public_probe LOGIN
                            PASSWORD 'test_password_probe_ci_only';
                    END IF;
                END $$;
                """
            )
        with pytest.raises(psycopg.OperationalError):
            _connect("inkasso_public_probe", probe_pw)
    finally:
        with clean_tables.transaction(), clean_tables.cursor() as cur:
            cur.execute("DROP ROLE IF EXISTS inkasso_public_probe")
