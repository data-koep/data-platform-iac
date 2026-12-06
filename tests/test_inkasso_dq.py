"""Unabhaengige Positiv-/Fault-Injection-Tests fuer den entkoppelten DQ-Check (Issue #3, PR 2).

- Statischer Entkopplungs-Guard (AST): `stacks/inkasso/dq_check.py` importiert nie `simulator`.
- `pg_integration`: Ein von Hand konstruierter, fachlich korrekter Golden-Datensatz
  (§ 367 BGB inkl. Ruecklastschrift, SCD2-Umzug, Ratenplan) muss gruen sein; jede Injektion
  GENAU EINES Defekts muss den zugehoerigen Check mit Samples rot machen (CLI Exit 1).
- Makro-Schocks: ein synthetischer 30-Jahres-Datensatz mit allen vier Schocks ist gruen;
  das Entfernen eines einzelnen Schocks macht genau den zugehoerigen Makro-Check rot, ein
  flacher (schockfreier) Datensatz macht alle vier Makro-Checks rot.
"""

from __future__ import annotations

import ast
import os
import subprocess
import sys
from collections.abc import Callable, Iterator
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any, Final

import psycopg
import pytest

from dq_check import DQCheckResult, DQReport, main, run_dq_checks

REPO_ROOT: Final = Path(__file__).resolve().parent.parent
STACK_DIR: Final = REPO_ROOT / "stacks" / "inkasso"
SQL_DIR: Final = STACK_DIR / "sql"
DQ_SCRIPT: Final = STACK_DIR / "dq_check.py"

STRUCTURAL_CHECKS: Final = (
    "component_balances",
    "rls_mirror_integrity",
    "scd2_address_integrity",
    "chronology_integrity",
)
MACRO_CHECKS: Final = (
    "macro_1_vpi_amount_growth",
    "macro_2_crisis_volume_spikes",
    "macro_3_flut_2021_regional_plz",
    "macro_4_interest_regime_shift",
)

Cursor = psycopg.Cursor[tuple[Any, ...]]
Conn = psycopg.Connection[tuple[Any, ...]]


# =====================================================================================
# 1. Statischer Entkopplungs-Guard (ohne Datenbank)
# =====================================================================================


def _imported_modules(tree: ast.AST) -> list[str]:
    modules: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            modules.append("." * node.level + (node.module or ""))
            modules.extend(f"{node.module or ''}.{alias.name}" for alias in node.names)
        elif isinstance(node, ast.Call):
            func = node.func
            is_dynamic_import = (isinstance(func, ast.Name) and func.id == "__import__") or (
                isinstance(func, ast.Attribute) and func.attr == "import_module"
            )
            if is_dynamic_import and node.args:
                first = node.args[0]
                if isinstance(first, ast.Constant) and isinstance(first.value, str):
                    modules.append(first.value)
    return modules


def test_dq_check_has_zero_simulator_imports() -> None:
    tree = ast.parse(DQ_SCRIPT.read_text(encoding="utf-8"), filename=str(DQ_SCRIPT))
    modules = _imported_modules(tree)
    assert modules, "AST-Guard hat keine Importe gefunden - Parser defekt?"
    offending = [m for m in modules if "simulator" in m.split(".")]
    assert offending == []


def test_dq_check_imports_only_stdlib_and_psycopg() -> None:
    tree = ast.parse(DQ_SCRIPT.read_text(encoding="utf-8"), filename=str(DQ_SCRIPT))
    top_level: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            top_level.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, "Relative Importe koppeln dq_check an Paketstruktur"
            top_level.add((node.module or "").split(".")[0])
    allowed = set(sys.stdlib_module_names) | {"__future__", "psycopg"}
    assert top_level - allowed == set()


def test_ast_guard_detects_simulator_imports_negative() -> None:
    # Gegenprobe: der Guard selbst muss alle Import-Formen erkennen
    for source in (
        "import simulator\n",
        "import simulator.domain as d\n",
        "from simulator import domain\n",
        "from simulator.engine import PROFILES\n",
        "import importlib\nimportlib.import_module('simulator.domain')\n",
        "__import__('simulator')\n",
    ):
        modules = _imported_modules(ast.parse(source))
        assert any("simulator" in m.split(".") for m in modules), source


def test_dq_cli_connection_error_exits_2(monkeypatch: pytest.MonkeyPatch) -> None:
    # Port 1 auf Loopback: sofortiges "connection refused" -> Nutzungs-/Verbindungsfehler = 2
    monkeypatch.setenv("INKASSO_PG_HOST", "127.0.0.1")
    monkeypatch.setenv("INKASSO_PG_PORT", "1")
    monkeypatch.setenv("INKASSO_PG_DB", "inkasso")
    monkeypatch.setenv("INKASSO_PG_USER", "inkasso_etl_ro")
    monkeypatch.setenv("INKASSO_ETL_RO_PASSWORD", "unused_test_value")
    assert main(["--db"]) == 2


# =====================================================================================
# PG18-Infrastruktur (gleiche PG_TEST_*-Konvention wie test_inkasso_pg_integration.py)
# =====================================================================================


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


def _connect(user: str, password: str) -> Conn:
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


def _apply_all_sql_scripts(conn: Conn) -> None:
    cfg = _pg_cfg()
    with conn.transaction(), conn.cursor() as cur:
        cur.execute((SQL_DIR / "01_inkasso_schema.sql").read_text(encoding="utf-8"))
        cur.execute((SQL_DIR / "02_inkasso_indexes.sql").read_text(encoding="utf-8"))
        cur.execute("SELECT set_config('inkasso.app_pw', %s, true)", (cfg["app_password"],))
        cur.execute("SELECT set_config('inkasso.ro_pw', %s, true)", (cfg["ro_password"],))
        cur.execute((SQL_DIR / "03_inkasso_roles.sql").read_text(encoding="utf-8"))
        cur.execute((SQL_DIR / "04_post_bulk_finalize.sql").read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def admin_conn() -> Iterator[Conn]:
    cfg = _pg_cfg()
    with _connect(cfg["admin_user"], cfg["admin_password"]) as conn:
        _apply_all_sql_scripts(conn)
        yield conn


@pytest.fixture()
def clean_db(admin_conn: Conn) -> Iterator[Conn]:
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


def _ro_report(*, include_macro_checks: bool) -> DQReport:
    cfg = _pg_cfg()
    with _connect("inkasso_etl_ro", cfg["ro_password"]) as ro_conn:
        return run_dq_checks(ro_conn, include_macro_checks=include_macro_checks)


def _run_dq_cli(*args: str) -> subprocess.CompletedProcess[str]:
    cfg = _pg_cfg()
    env = dict(os.environ)
    env.update(
        {
            "INKASSO_PG_HOST": str(cfg["host"]),
            "INKASSO_PG_PORT": str(cfg["port"]),
            "INKASSO_PG_DB": str(cfg["dbname"]),
            "INKASSO_PG_USER": "inkasso_etl_ro",
            "INKASSO_ETL_RO_PASSWORD": str(cfg["ro_password"]),
        }
    )
    return subprocess.run(
        [sys.executable, str(DQ_SCRIPT), "--db", *args],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )


def _check(report: DQReport, name: str) -> DQCheckResult:
    matches = [c for c in report.checks if c.name == name]
    assert len(matches) == 1, (name, [c.name for c in report.checks])
    return matches[0]


def _failed_names(report: DQReport) -> set[str]:
    return {c.name for c in report.checks if not c.passed}


def _fetch_id(cur: Cursor) -> int:
    row = cur.fetchone()
    assert row is not None
    return int(row[0])


# =====================================================================================
# 2. Golden-Datensatz (von Hand gerechnet, fachlich korrekt)
# =====================================================================================


def _seed_golden_case(cur: Cursor) -> dict[str, int]:
    """Zwei Akten, alle Betraege cent-genau von Hand hergeleitet.

    Akte A1 (Schuldnerin S1, Uebergabe 2024-03-01), Forderung F1:
      HF 200.00, Inkasso 49.00, Mahn 10.00 (+6.00 RLS-Gebuehr = 16.00), Zins 12.34
      Z1 100.00 (spaeter storniert):  49.00 / 10.00 / 12.34 / HF 28.66
      R1 -100.00 (RLS auf Z1):        exakte Spiegelung auf ORIGINALEN tilgungsarten
      Z2 120.00:                      49.00 / 16.00 / 12.34 / HF 42.66
      Z3 157.34:                      HF 157.34 -> getilgt 277.34 = gesamt -> beglichen
    Akte A2 (Gewerbe S2, Uebergabe 2024-05-01), Forderung F2:
      HF 300.00, Mahn 5.00, Zins 7.50 = 312.50; Ratenplan 5 x 62.50
      Z4 62.50 (Rate 1):              Mahn 5.00 / Zins 7.50 / HF 50.00 -> teilbezahlt
    """
    cur.execute(
        """
        INSERT INTO inkasso.mandanten
            (mandant_nr, firmenname, branche, vertragsmodell, erfolgshonorar_prozent)
        VALUES ('MND-DQ-1', 'Golden Mandant GmbH', 'e_commerce', 'erfolgshonorar', 12.50)
        RETURNING mandant_id
        """
    )
    mandant_id = _fetch_id(cur)

    cur.execute(
        """
        INSERT INTO inkasso.schuldner
            (schuldner_nr, schuldner_typ, anrede, vorname, nachname, geburtsdatum,
             bonitaets_score, risikoklasse)
        VALUES ('SCH-DQ-1', 'privatperson', 'Frau', 'Anna', 'Mueller', '1990-05-10', 420, 'B')
        RETURNING schuldner_id
        """
    )
    s1 = _fetch_id(cur)
    cur.execute(
        """
        INSERT INTO inkasso.schuldner
            (schuldner_nr, schuldner_typ, anrede, firmenname, bonitaets_score, risikoklasse)
        VALUES ('SCH-DQ-2', 'gewerbe', 'Firma', 'Beispiel Bau GmbH', 310, 'C')
        RETURNING schuldner_id
        """
    )
    s2 = _fetch_id(cur)

    # SCD2: S1 zieht zum 2022-06-01 um (Vorgaenger endet 2022-05-31), S2 eine Adresse
    cur.execute(
        """
        INSERT INTO inkasso.schuldner_adressen
            (schuldner_id, strasse, hausnummer, plz, ort, adressstatus,
             gueltig_ab, gueltig_bis, ist_aktuell)
        VALUES (%s, 'Altweg', '1', '10115', 'Berlin', 'unbekannt_verzogen',
                '2019-01-01', '2022-05-31', FALSE)
        RETURNING adresse_id
        """,
        (s1,),
    )
    s1_alt = _fetch_id(cur)
    cur.execute(
        """
        INSERT INTO inkasso.schuldner_adressen
            (schuldner_id, strasse, hausnummer, plz, ort, gueltig_ab, ist_aktuell)
        VALUES (%s, 'Hauptstrasse', '12', '53474', 'Bad Neuenahr-Ahrweiler', '2022-06-01', TRUE),
               (%s, 'Industriestrasse', '5', '80331', 'Muenchen', '2018-01-01', TRUE)
        """,
        (s1, s2),
    )

    cur.execute(
        """
        INSERT INTO inkasso.akten
            (aktenzeichen, mandant_id, schuldner_id, sachbearbeiter_team, aktenstatus,
             uebergabe_datum, verjaehrung_datum, risikoklasse, abgeschlossen_am)
        VALUES ('IK-DQ-000001', %s, %s, 'vorgerichtlich_a', 'abgeschlossen_bezahlt',
                '2024-03-01', '2027-12-31', 'B', '2024-06-15')
        RETURNING akte_id
        """,
        (mandant_id, s1),
    )
    a1 = _fetch_id(cur)
    cur.execute(
        """
        INSERT INTO inkasso.akten
            (aktenzeichen, mandant_id, schuldner_id, sachbearbeiter_team, aktenstatus,
             uebergabe_datum, verjaehrung_datum, risikoklasse)
        VALUES ('IK-DQ-000002', %s, %s, 'ratenzahlung', 'ratenzahlung',
                '2024-05-01', '2027-12-31', 'C')
        RETURNING akte_id
        """,
        (mandant_id, s2),
    )
    a2 = _fetch_id(cur)

    cur.execute(
        """
        INSERT INTO inkasso.forderungen
            (akte_id, rechnungs_nr, forderungsart, ursprungsbetrag_eur, mahngebuehren_eur,
             verzugszinsen_eur, inkassoverguetung_eur, rechnungsdatum, faelligkeitsdatum,
             verzug_seit, forderungsstatus)
        VALUES (%s, 'RE-1', 'warenlieferung', 200.00, 16.00, 12.34, 49.00,
                '2024-01-01', '2024-01-15', '2024-01-16', 'beglichen')
        RETURNING forderung_id
        """,
        (a1,),
    )
    f1 = _fetch_id(cur)
    cur.execute(
        """
        INSERT INTO inkasso.forderungen
            (akte_id, rechnungs_nr, forderungsart, ursprungsbetrag_eur, mahngebuehren_eur,
             verzugszinsen_eur, inkassoverguetung_eur, rechnungsdatum, faelligkeitsdatum,
             verzug_seit, forderungsstatus)
        VALUES (%s, 'RE-2', 'dienstleistung', 300.00, 5.00, 7.50, 0.00,
                '2024-02-01', '2024-02-15', '2024-02-16', 'teilbezahlt')
        RETURNING forderung_id
        """,
        (a2,),
    )
    f2 = _fetch_id(cur)

    cur.execute(
        """
        INSERT INTO inkasso.mahnstufen_verlauf
            (akte_id, mahnstufe, kanal, versendet_am, frist_bis, gebuehr_eur)
        VALUES (%s, 'inkasso_erstschreiben', 'brief', '2024-03-02', '2024-03-16', 0.00),
               (%s, 'inkasso_erstschreiben', 'brief', '2024-05-02', '2024-05-16', 0.00)
        """,
        (a1, a2),
    )
    cur.execute(
        """
        INSERT INTO inkasso.zahlungsplaene
            (akte_id, vereinbart_am, gesamtbetrag_eur, raten_anzahl, ratenbetrag_eur,
             faelligkeitstag_im_monat, erste_rate_am, status)
        VALUES (%s, '2024-05-20', 312.50, 5, 62.50, 1, '2024-06-01', 'aktiv')
        RETURNING zahlungsplan_id
        """,
        (a2,),
    )
    plan = _fetch_id(cur)

    def zahlung(
        akte: int,
        ref: str,
        betrag: str,
        tag: str,
        weg: str,
        status: str,
        *,
        plan_id: int | None = None,
        storno_von: int | None = None,
        grund: str | None = None,
    ) -> int:
        cur.execute(
            """
            INSERT INTO inkasso.zahlungen
                (akte_id, zahlungsplan_id, zahlungs_ref, betrag_eur, buchungsdatum,
                 wertstellungsdatum, zahlungsweg, verwendungszweck, zahlungsstatus,
                 ruecklaeufer_grund, storno_von_zahlung_id)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING zahlung_id
            """,
            (akte, plan_id, ref, Decimal(betrag), tag, tag, weg, ref, status, grund, storno_von),
        )
        return _fetch_id(cur)

    def tilgung(zahlung_id: int, forderung_id: int, art: str, betrag: str, tag: str) -> None:
        cur.execute(
            """
            INSERT INTO inkasso.tilgungs_zuordnungen
                (zahlung_id, forderung_id, tilgungsart, betrag_eur, zugeordnet_am)
            VALUES (%s, %s, %s, %s, %s)
            """,
            (zahlung_id, forderung_id, art, Decimal(betrag), tag),
        )

    z1 = zahlung(a1, "ZLG-DQ-1", "100.00", "2024-03-10", "lastschrift", "storniert")
    for art, betrag in (
        ("inkassoverguetung", "49.00"),
        ("mahngebuehren", "10.00"),
        ("verzugszinsen", "12.34"),
        ("hauptforderung", "28.66"),
    ):
        tilgung(z1, f1, art, betrag, "2024-03-10")

    r1 = zahlung(
        a1,
        "RLS-DQ-1",
        "-100.00",
        "2024-03-15",
        "lastschrift",
        "ruecklastschrift",
        storno_von=z1,
        grund="AM04",
    )
    for art, betrag in (
        ("inkassoverguetung", "-49.00"),
        ("mahngebuehren", "-10.00"),
        ("verzugszinsen", "-12.34"),
        ("hauptforderung", "-28.66"),
    ):
        tilgung(r1, f1, art, betrag, "2024-03-15")

    z2 = zahlung(a1, "ZLG-DQ-2", "120.00", "2024-04-02", "ueberweisung", "verbucht")
    for art, betrag in (
        ("inkassoverguetung", "49.00"),
        ("mahngebuehren", "16.00"),
        ("verzugszinsen", "12.34"),
        ("hauptforderung", "42.66"),
    ):
        tilgung(z2, f1, art, betrag, "2024-04-02")

    z3 = zahlung(a1, "ZLG-DQ-3", "157.34", "2024-06-15", "ueberweisung", "verbucht")
    tilgung(z3, f1, "hauptforderung", "157.34", "2024-06-15")

    z4 = zahlung(a2, "ZLG-DQ-4", "62.50", "2024-06-01", "ueberweisung", "verbucht", plan_id=plan)
    for art, betrag in (
        ("mahngebuehren", "5.00"),
        ("verzugszinsen", "7.50"),
        ("hauptforderung", "50.00"),
    ):
        tilgung(z4, f2, art, betrag, "2024-06-01")

    return {
        "mandant_id": mandant_id,
        "s1": s1,
        "s2": s2,
        "s1_alt_adresse": s1_alt,
        "a1": a1,
        "a2": a2,
        "f1": f1,
        "f2": f2,
        "z1": z1,
        "r1": r1,
        "z2": z2,
        "z3": z3,
        "z4": z4,
    }


@pytest.fixture()
def golden_db(clean_db: Conn) -> Iterator[tuple[Conn, dict[str, int]]]:
    with clean_db.transaction(), clean_db.cursor() as cur:
        ids = _seed_golden_case(cur)
    yield clean_db, ids


@pytest.mark.pg_integration
def test_golden_case_balances_match_hand_calculation(
    golden_db: tuple[Conn, dict[str, int]],
) -> None:
    conn, _ = golden_db
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT aktenzeichen, gesamtforderung_eur, getilgt_eur, restbetrag_eur
            FROM inkasso.v_akten_saldo ORDER BY aktenzeichen
            """
        )
        # A1: 200.00 + 49.00 + 16.00 + 12.34 = 277.34; getilgt 100 - 100 + 120 + 157.34
        # A2: 300.00 + 5.00 + 7.50 = 312.50; getilgt 62.50 -> Rest 250.00
        assert cur.fetchall() == [
            ("IK-DQ-000001", Decimal("277.34"), Decimal("277.34"), Decimal("0.00")),
            ("IK-DQ-000002", Decimal("312.50"), Decimal("62.50"), Decimal("250.00")),
        ]


@pytest.mark.pg_integration
def test_valid_golden_dataset_passes_structural_checks_api_and_cli(
    golden_db: tuple[Conn, dict[str, int]],
) -> None:
    report = _ro_report(include_macro_checks=False)
    names = [c.name for c in report.checks]
    assert set(STRUCTURAL_CHECKS) <= set(names)
    assert not set(MACRO_CHECKS) & set(names)
    for check in report.checks:
        assert check.passed, (check.name, check.message, check.samples)
        assert check.violation_count == 0
        assert check.samples == ()
    assert report.passed

    proc = _run_dq_cli("--skip-macro-checks")
    assert proc.returncode == 0, proc.stdout + proc.stderr


@pytest.mark.pg_integration
def test_macro_checks_on_small_dataset_fail_instead_of_vacuous_pass(
    golden_db: tuple[Conn, dict[str, int]],
) -> None:
    # Leere Vergleichsperioden duerfen nie als "gruen" durchgehen
    report = _ro_report(include_macro_checks=True)
    assert set(MACRO_CHECKS) <= _failed_names(report)
    assert not report.passed
    proc = _run_dq_cli()
    assert proc.returncode == 1, proc.stdout + proc.stderr


# --- Fault Injection: jeweils GENAU EIN Defekt in einem sonst validen Datensatz --------

Injection = Callable[[Cursor, dict[str, int]], None]


def _inject_over_allocation(cur: Cursor, ids: dict[str, int]) -> None:
    # (a1) +1.00 HF auf Z3: netto HF 201.00 > 200.00 und Z3 157.34 != 158.34 Zuordnung
    cur.execute(
        """
        INSERT INTO inkasso.tilgungs_zuordnungen
            (zahlung_id, forderung_id, tilgungsart, betrag_eur, zugeordnet_am)
        VALUES (%s, %s, 'hauptforderung', 1.00, '2024-06-15')
        """,
        (ids["z3"], ids["f1"]),
    )


def _inject_payment_amount_mismatch(cur: Cursor, ids: dict[str, int]) -> None:
    # (a2) Zahlung 120.01 bei Zuordnungssumme 120.00
    cur.execute(
        "UPDATE inkasso.zahlungen SET betrag_eur = 120.01 WHERE zahlung_id = %s", (ids["z2"],)
    )


def _inject_rls_korrektur(cur: Cursor, ids: dict[str, int]) -> None:
    # (b) RLS-Gegenbuchung als 'korrektur' statt auf der originalen tilgungsart
    cur.execute(
        """
        UPDATE inkasso.tilgungs_zuordnungen SET tilgungsart = 'korrektur'
        WHERE zahlung_id = %s AND tilgungsart = 'hauptforderung'
        """,
        (ids["r1"],),
    )


def _inject_scd2_overlap_extended_bis(cur: Cursor, ids: dict[str, int]) -> None:
    # (c1) Alte Adresse bis 2022-07-31 ueberlappt die ab 2022-06-01 gueltige aktuelle
    cur.execute(
        "UPDATE inkasso.schuldner_adressen SET gueltig_bis = '2022-07-31' WHERE adresse_id = %s",
        (ids["s1_alt_adresse"],),
    )


def _inject_scd2_overlap_extra_record(cur: Cursor, ids: dict[str, int]) -> None:
    # (c2) Historischer Datensatz 2017-06-01..2018-06-30 ueberlappt aktuelle ab 2018-01-01
    cur.execute(
        """
        INSERT INTO inkasso.schuldner_adressen
            (schuldner_id, strasse, hausnummer, plz, ort, adressstatus,
             gueltig_ab, gueltig_bis, ist_aktuell)
        VALUES (%s, 'Lagerweg', '9', '20095', 'Hamburg', 'postruecklaeufer',
                '2017-06-01', '2018-06-30', FALSE)
        """,
        (ids["s2"],),
    )


def _inject_payment_before_uebergabe(cur: Cursor, ids: dict[str, int]) -> None:
    # (d1) Z4 gebucht 2024-04-30 < Uebergabe A2 2024-05-01
    cur.execute(
        "UPDATE inkasso.zahlungen SET buchungsdatum = '2024-04-30' WHERE zahlung_id = %s",
        (ids["z4"],),
    )


def _inject_mahnung_before_uebergabe(cur: Cursor, ids: dict[str, int]) -> None:
    # (d2) Mahnung 2024-02-20 < Uebergabe A1 2024-03-01 (frist_bis 2024-03-16 bleibt gueltig)
    cur.execute(
        "UPDATE inkasso.mahnstufen_verlauf SET versendet_am = '2024-02-20' WHERE akte_id = %s",
        (ids["a1"],),
    )


def _inject_rls_before_original(cur: Cursor, ids: dict[str, int]) -> None:
    # (d3) RLS 2024-03-05 vor Originalzahlung 2024-03-10 (aber nach Uebergabe 2024-03-01)
    cur.execute(
        "UPDATE inkasso.zahlungen SET buchungsdatum = '2024-03-05' WHERE zahlung_id = %s",
        (ids["r1"],),
    )


def _inject_payment_after_abschluss(cur: Cursor, ids: dict[str, int]) -> None:
    # (d4) Akte A1 abgeschlossen 2024-06-01, Z3 aber erst 2024-06-15 gebucht
    cur.execute(
        "UPDATE inkasso.akten SET abgeschlossen_am = '2024-06-01' WHERE akte_id = %s",
        (ids["a1"],),
    )


FAULT_INJECTIONS: Final[list[tuple[str, Injection, str]]] = [
    ("a1_over_allocation", _inject_over_allocation, "component_balances"),
    ("a2_payment_amount_mismatch", _inject_payment_amount_mismatch, "component_balances"),
    ("b_rls_korrektur", _inject_rls_korrektur, "rls_mirror_integrity"),
    ("c1_scd2_overlap_extended_bis", _inject_scd2_overlap_extended_bis, "scd2_address_integrity"),
    ("c2_scd2_overlap_extra_record", _inject_scd2_overlap_extra_record, "scd2_address_integrity"),
    ("d1_payment_before_uebergabe", _inject_payment_before_uebergabe, "chronology_integrity"),
    ("d2_mahnung_before_uebergabe", _inject_mahnung_before_uebergabe, "chronology_integrity"),
    ("d3_rls_before_original", _inject_rls_before_original, "chronology_integrity"),
    ("d4_payment_after_abschluss", _inject_payment_after_abschluss, "chronology_integrity"),
]


@pytest.mark.pg_integration
@pytest.mark.parametrize(
    ("inject", "expected_check"),
    [pytest.param(fn, check, id=case_id) for case_id, fn, check in FAULT_INJECTIONS],
)
def test_single_fault_injection_flags_specific_check_with_samples(
    golden_db: tuple[Conn, dict[str, int]], inject: Injection, expected_check: str
) -> None:
    conn, ids = golden_db
    with conn.transaction(), conn.cursor() as cur:
        inject(cur, ids)

    report = _ro_report(include_macro_checks=False)
    assert not report.passed
    result = _check(report, expected_check)
    assert result.passed is False
    assert result.violation_count >= 1
    assert 1 <= len(result.samples) <= 50
    assert all(isinstance(sample, dict) and sample for sample in result.samples)

    proc = _run_dq_cli("--skip-macro-checks")
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert expected_check in proc.stdout + proc.stderr


# =====================================================================================
# 3. Makro-Schocks: synthetischer 30-Jahres-Datensatz (1996-2025)
# =====================================================================================

ALL_SHOCKS: Final = frozenset({"amount", "volume", "flut", "interest"})
SHOCK_TO_CHECK: Final = {
    "amount": "macro_1_vpi_amount_growth",
    "volume": "macro_2_crisis_volume_spikes",
    "flut": "macro_3_flut_2021_regional_plz",
    "interest": "macro_4_interest_regime_shift",
}
MACRO_ID_OFFSET: Final = 100_000


def _seed_macro_dataset(cur: Cursor, shocks: frozenset[str]) -> None:
    """Deterministischer 30-Jahres-Datensatz mit an-/abschaltbaren Schocks.

    Basis je Monat: 2 neue Akten, Hauptforderung 100.00, Zinsquote 5 %, PLZ-Anteil 50*-54*
    = 25 % (Akte 0 in ungeraden Monaten in 53474, sonst 10115). Erwartete Quotienten:
    - amount:   2022-2025 HF 150.00 -> Mittel 150/100 = 1.50 >= 1.35 (flach: 1.00)
    - volume:   2008-2009 & 2022-2023 je 3 Akten/Monat -> 3/2 = 1.50 >= 1.15 (flach: 1.00)
    - flut:     2021-07..12 alle Akten in 53474 -> Anteil 100 % / 25 % = 4.0 >= 1.25 (flach 1.0)
    - interest: Uebergabe 2023-2025 Zinsquote 8 % vs. 5 % (2016-2021) = 1.60 >= 1.15 (flach 1.0)
    Alle Forderungen 'offen' ohne Zahlungen -> strukturelle Checks bleiben gruen.
    """
    mandant_id = MACRO_ID_OFFSET
    cur.execute(
        """
        INSERT INTO inkasso.mandanten
            (mandant_id, mandant_nr, firmenname, branche, vertragsmodell, erfolgshonorar_prozent)
        OVERRIDING SYSTEM VALUE
        VALUES (%s, 'MND-MAC-1', 'Makro Mandant AG', 'e_commerce', 'erfolgshonorar', 10.00)
        """,
        (mandant_id,),
    )

    schuldner: list[tuple[Any, ...]] = []
    adressen: list[tuple[Any, ...]] = []
    akten: list[tuple[Any, ...]] = []
    forderungen: list[tuple[Any, ...]] = []
    seq = 0
    for year in range(1996, 2026):
        for month in range(1, 13):
            n_cases = 2
            if "volume" in shocks and year in (2008, 2009, 2022, 2023):
                n_cases = 3
            for k in range(n_cases):
                seq += 1
                ident = MACRO_ID_OFFSET + seq
                flut_window = year == 2021 and month >= 7
                if "flut" in shocks and flut_window:
                    plz = "53474"
                else:
                    plz = "53474" if (k == 0 and month % 2 == 1) else "10115"
                amount = (
                    Decimal("150.00") if "amount" in shocks and year >= 2022 else Decimal("100.00")
                )
                quote = (
                    Decimal("0.08") if "interest" in shocks and year >= 2023 else Decimal("0.05")
                )
                zinsen = (amount * quote).quantize(Decimal("0.01"))
                uebergabe = date(year, month, 10 + k)

                schuldner.append((ident, f"SCH-MAC-{seq:06d}", "Herr", "Max", f"Muster{seq}"))
                adressen.append((ident, ident, "Teststrasse", str(k + 1), plz, "Testort"))
                akten.append(
                    (
                        ident,
                        f"IK-MAC-{seq:06d}",
                        mandant_id,
                        ident,
                        uebergabe,
                        date(year + 4, 12, 31),
                    )
                )
                forderungen.append(
                    (
                        ident,
                        ident,
                        amount,
                        zinsen,
                        date(year, month, 1),
                        date(year, month, 5),
                        date(year, month, 6),
                    )
                )

    cur.executemany(
        """
        INSERT INTO inkasso.schuldner
            (schuldner_id, schuldner_nr, schuldner_typ, anrede, vorname, nachname,
             bonitaets_score, risikoklasse)
        OVERRIDING SYSTEM VALUE
        VALUES (%s, %s, 'privatperson', %s, %s, %s, 400, 'B')
        """,
        schuldner,
    )
    cur.executemany(
        """
        INSERT INTO inkasso.schuldner_adressen
            (adresse_id, schuldner_id, strasse, hausnummer, plz, ort, gueltig_ab, ist_aktuell)
        OVERRIDING SYSTEM VALUE
        VALUES (%s, %s, %s, %s, %s, %s, '1995-01-01', TRUE)
        """,
        adressen,
    )
    cur.executemany(
        """
        INSERT INTO inkasso.akten
            (akte_id, aktenzeichen, mandant_id, schuldner_id, sachbearbeiter_team, aktenstatus,
             uebergabe_datum, verjaehrung_datum, risikoklasse)
        OVERRIDING SYSTEM VALUE
        VALUES (%s, %s, %s, %s, 'vorgerichtlich_b', 'vorgerichtlich', %s, %s, 'B')
        """,
        akten,
    )
    cur.executemany(
        """
        INSERT INTO inkasso.forderungen
            (forderung_id, akte_id, rechnungs_nr, forderungsart, ursprungsbetrag_eur,
             verzugszinsen_eur, rechnungsdatum, faelligkeitsdatum, verzug_seit, forderungsstatus)
        OVERRIDING SYSTEM VALUE
        VALUES (%s, %s, 'RE-1', 'warenlieferung', %s, %s, %s, %s, %s, 'offen')
        """,
        forderungen,
    )


def _seed_golden_plus_macro(conn: Conn, shocks: frozenset[str]) -> None:
    with conn.transaction(), conn.cursor() as cur:
        _seed_golden_case(cur)
        _seed_macro_dataset(cur, shocks)


@pytest.mark.pg_integration
def test_fully_shocked_30_year_dataset_passes_all_eight_checks(clean_db: Conn) -> None:
    _seed_golden_plus_macro(clean_db, ALL_SHOCKS)

    report = _ro_report(include_macro_checks=True)
    names = {c.name for c in report.checks}
    assert set(STRUCTURAL_CHECKS) | set(MACRO_CHECKS) <= names
    assert _failed_names(report) == set(), [(c.name, c.message) for c in report.checks]
    assert report.passed

    proc = _run_dq_cli()
    assert proc.returncode == 0, proc.stdout + proc.stderr


@pytest.mark.pg_integration
@pytest.mark.parametrize("missing_shock", sorted(ALL_SHOCKS))
def test_removing_one_macro_shock_fails_exactly_its_check(
    clean_db: Conn, missing_shock: str
) -> None:
    _seed_golden_plus_macro(clean_db, ALL_SHOCKS - {missing_shock})

    report = _ro_report(include_macro_checks=True)
    assert _failed_names(report) == {SHOCK_TO_CHECK[missing_shock]}
    assert not report.passed

    proc = _run_dq_cli()
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert SHOCK_TO_CHECK[missing_shock] in proc.stdout + proc.stderr


@pytest.mark.pg_integration
def test_flat_shock_free_30_year_dataset_fails_all_macro_checks(clean_db: Conn) -> None:
    _seed_golden_plus_macro(clean_db, frozenset())

    report = _ro_report(include_macro_checks=True)
    assert _failed_names(report) == set(MACRO_CHECKS)
    for name in STRUCTURAL_CHECKS:
        assert _check(report, name).passed, name
    assert not report.passed

    proc = _run_dq_cli()
    assert proc.returncode == 1, proc.stdout + proc.stderr
    # Ohne Makro-Checks ist derselbe Datensatz strukturell gruen
    assert _run_dq_cli("--skip-macro-checks").returncode == 0


@pytest.mark.pg_integration
def test_cross_case_payment_allocation_fails_component_balances_negative(clean_db: Conn) -> None:
    """Regression: Zahlung auf Akte C, zugeordnet auf Forderung f2 in Akte A2."""
    with clean_db.transaction(), clean_db.cursor() as cur:
        ids = _seed_golden_case(cur)
        cur.execute(
            """
            INSERT INTO inkasso.akten
                (aktenzeichen, mandant_id, schuldner_id, sachbearbeiter_team,
                 aktenstatus, uebergabe_datum, verjaehrung_datum, risikoklasse)
            VALUES ('IK-2024-CROSS-C', %s, %s, 'vorgerichtlich_a',
                    'vorgerichtlich', DATE '2024-05-01', DATE '2027-12-31', 'B')
            RETURNING akte_id
            """,
            (ids["mandant_id"], ids["s1"]),
        )
        akte_c_id = _fetch_id(cur)

        # Zahlung haengt an Akte C, Tilgung auf offene Forderung f2 in Akte A2 (Summen passen!)
        cur.execute(
            """
            INSERT INTO inkasso.zahlungen
                (akte_id, zahlungs_ref, betrag_eur, buchungsdatum, wertstellungsdatum,
                 zahlungsweg, verwendungszweck, zahlungsstatus)
            VALUES (%s, 'ZLG-CROSS-CASE', 25.00, DATE '2024-06-05', DATE '2024-06-05',
                    'ueberweisung', 'Fehlzuordnung ueber Aktengrenze', 'verbucht')
            RETURNING zahlung_id
            """,
            (akte_c_id,),
        )
        z_cross_id = _fetch_id(cur)

        cur.execute(
            """
            INSERT INTO inkasso.tilgungs_zuordnungen
                (zahlung_id, forderung_id, tilgungsart, betrag_eur, zugeordnet_am)
            VALUES (%s, %s, 'hauptforderung', 25.00, DATE '2024-06-05')
            """,
            (z_cross_id, ids["f2"]),
        )

    report = _ro_report(include_macro_checks=False)
    assert not report.passed
    assert _failed_names(report) == {"component_balances"}
    check = _check(report, "component_balances")
    assert any(s.get("violation_type") == "cross_case_allocation" for s in check.samples)
    assert _run_dq_cli("--skip-macro-checks").returncode == 1


@pytest.mark.pg_integration
def test_orphaned_storniert_payment_without_rls_fails_rls_mirror_integrity_negative(
    clean_db: Conn,
) -> None:
    """Regression: Zahlung mit Status 'storniert' ohne passende RLS-Gegenbuchung."""
    with clean_db.transaction(), clean_db.cursor() as cur:
        ids = _seed_golden_case(cur)
        cur.execute(
            "UPDATE inkasso.zahlungen SET zahlungsstatus = 'storniert' WHERE zahlung_id = %s",
            (ids["z2"],),
        )

    report = _ro_report(include_macro_checks=False)
    assert not report.passed
    assert _failed_names(report) == {"rls_mirror_integrity"}
    check = _check(report, "rls_mirror_integrity")
    assert any(s.get("violation_type") == "rls_orphaned_storniert" for s in check.samples)
    assert _run_dq_cli("--skip-macro-checks").returncode == 1
