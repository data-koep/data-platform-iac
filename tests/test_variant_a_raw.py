"""Tests für Variante A: Rohdaten-SQL-Gate, historischer Snapshot und Maskierungsparität."""

import ast
import hashlib
import json
import sys
from datetime import date
from decimal import Decimal
from pathlib import Path
from string import Template

import duckdb
import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
from evals.sql import raw_snapshot as snap  # noqa: E402 -- Repo-Wurzel
from stacks.rag import sql_gate as gate  # noqa: E402 -- Repo-Wurzel

BLOCKED = (REPO_ROOT / "evals/sql/blocked.txt").read_text(encoding="utf-8").splitlines()
_GOLD_VIEW_SQL = Template(
    """
    CREATE VIEW geloeschte_schuldner AS
    SELECT unnest(content::BIGINT[]) AS schuldner_id
    FROM read_text('${erased}');
    CREATE VIEW dim_adresse_scd2 AS
    SELECT a.adresse_id, a.schuldner_id, a.gueltig_ab, a.gueltig_bis,
           a.stichtag::DATE AS stichtag,
           a.naechste_beobachtung::DATE AS naechste_beobachtung,
           CASE WHEN e.schuldner_id IS NULL THEN a.strasse END AS strasse,
           CASE WHEN e.schuldner_id IS NULL THEN a.hausnummer END AS hausnummer,
           CASE WHEN e.schuldner_id IS NULL THEN a.plz END AS plz,
           CASE WHEN e.schuldner_id IS NULL THEN a.ort END AS ort
    FROM (
        SELECT * FROM (
            SELECT *, lead(stichtag) OVER (PARTITION BY adresse_id ORDER BY stichtag)
                AS naechste_beobachtung
            FROM read_parquet('${bronze}/stichtag=*/schuldner_adressen.parquet',
                              hive_partitioning=true, hive_types={'stichtag':'DATE'})
        ) WHERE NOT entfernt
    ) AS a
    LEFT JOIN geloeschte_schuldner AS e ON a.schuldner_id = e.schuldner_id;
    """
)


def _write_parquet(
    db: duckdb.DuckDBPyConnection, sql: str, dest: Path, *, empty: bool = False
) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    rel = db.sql(sql)
    if empty:
        rel = rel.filter("false")
    rel.write_parquet(str(dest))


def _build_synthetic_bronze_and_gold(root: Path) -> tuple[Path, Path, Path, Path]:
    """Erzeugt 3 Tage mit Adresswechsel, Löschung (entfernt=true) und DSGVO-Maskierung."""
    bronze = root / "bronze"
    erased = root / "erased.json"
    erased.write_text(json.dumps([1]), encoding="utf-8")
    d1, d2, d3 = (
        bronze / "stichtag=2026-01-31",
        bronze / "stichtag=2026-02-04",
        bronze / "stichtag=2026-02-05",
    )
    with duckdb.connect() as db:
        # akten: Tag 1 initial, Tag 2 und Tag 3 leere Deltas (Fortschreibung testen)
        akten_d1 = (
            "SELECT 102::BIGINT AS akte_id, 1::BIGINT AS schuldner_id, false AS entfernt "
            "UNION ALL SELECT 103::BIGINT, 2::BIGINT, false"
        )
        _write_parquet(db, akten_d1, d1 / "akten.parquet")
        _write_parquet(db, akten_d1, d2 / "akten.parquet", empty=True)
        _write_parquet(db, akten_d1, d3 / "akten.parquet", empty=True)

        # forderungen: Tag 2 erhöht Mahngebühren für Akte 102
        ford_d1 = (
            "SELECT 1::BIGINT AS forderung_id, 102::BIGINT AS akte_id, "
            "100.25::DECIMAL(12,2) AS ursprungsbetrag_eur, "
            "0.00::DECIMAL(12,2) AS mahngebuehren_eur, false AS entfernt UNION ALL "
            "SELECT 2::BIGINT, 103::BIGINT, 200.00::DECIMAL(12,2), 0.00::DECIMAL(12,2), false"
        )
        ford_d2 = (
            "SELECT 1::BIGINT AS forderung_id, 102::BIGINT AS akte_id, "
            "100.25::DECIMAL(12,2) AS ursprungsbetrag_eur, "
            "6.00::DECIMAL(12,2) AS mahngebuehren_eur, false AS entfernt"
        )
        _write_parquet(db, ford_d1, d1 / "forderungen.parquet")
        _write_parquet(db, ford_d2, d2 / "forderungen.parquet")
        _write_parquet(db, ford_d2, d3 / "forderungen.parquet", empty=True)

        # schuldner: Schuldner 1 hat noch Klartext-PII in Bronze (muss rückwirkend genullt werden)
        sch_d1 = (
            "SELECT 1::BIGINT AS schuldner_id, 'S-001'::VARCHAR AS schuldner_nr, "
            "'Frau'::VARCHAR AS anrede, 'Erika'::VARCHAR AS vorname, "
            "'Muster'::VARCHAR AS nachname, DATE '1980-01-01' AS geburtsdatum, "
            "NULL::VARCHAR AS firmenname, false AS entfernt UNION ALL "
            "SELECT 2::BIGINT, 'S-002', 'Herr', 'Max', 'Aktiv', DATE '1985-06-15', NULL, false"
        )
        _write_parquet(db, sch_d1, d1 / "schuldner.parquet")
        _write_parquet(db, sch_d1, d2 / "schuldner.parquet", empty=True)
        _write_parquet(db, sch_d1, d3 / "schuldner.parquet", empty=True)

        # schuldner_adressen: Adresswechsel + Löschung bei Schuldner 1, stabil bei Schuldner 2
        adr_d1 = (
            "SELECT 1::BIGINT AS adresse_id, 1::BIGINT AS schuldner_id, "
            "DATE '2020-01-01' AS gueltig_ab, NULL::DATE AS gueltig_bis, "
            "'Altweg'::VARCHAR AS strasse, '1'::VARCHAR AS hausnummer, "
            "'10115'::VARCHAR AS plz, 'Berlin'::VARCHAR AS ort, false AS entfernt UNION ALL "
            "SELECT 3::BIGINT, 2::BIGINT, DATE '2021-05-01', NULL::DATE, "
            "'Marktplatz', '7', '20095', 'Hamburg', false"
        )
        adr_d2 = (
            "SELECT 1::BIGINT AS adresse_id, 1::BIGINT AS schuldner_id, "
            "DATE '2020-01-01' AS gueltig_ab, DATE '2026-02-03' AS gueltig_bis, "
            "'Altweg'::VARCHAR AS strasse, '1'::VARCHAR AS hausnummer, "
            "'10115'::VARCHAR AS plz, 'Berlin'::VARCHAR AS ort, false AS entfernt UNION ALL "
            "SELECT 2::BIGINT, 1::BIGINT, DATE '2026-02-04', NULL::DATE, "
            "'Neustr', '2', '10117', 'Berlin', false"
        )
        adr_d3 = (
            "SELECT 1::BIGINT AS adresse_id, 1::BIGINT AS schuldner_id, "
            "DATE '2020-01-01' AS gueltig_ab, DATE '2026-02-03' AS gueltig_bis, "
            "'Altweg'::VARCHAR AS strasse, '1'::VARCHAR AS hausnummer, "
            "'10115'::VARCHAR AS plz, 'Berlin'::VARCHAR AS ort, true AS entfernt UNION ALL "
            "SELECT 2::BIGINT, 1::BIGINT, DATE '2026-02-04', NULL::DATE, "
            "'Neustr', '2', '10117', 'Potsdam', false"
        )
        _write_parquet(db, adr_d1, d1 / "schuldner_adressen.parquet")
        _write_parquet(db, adr_d2, d2 / "schuldner_adressen.parquet")
        _write_parquet(db, adr_d3, d3 / "schuldner_adressen.parquet")

        # zahlungen & tilgungs_zuordnungen
        zahl_d1 = (
            "SELECT 1::BIGINT AS zahlung_id, 102::BIGINT AS akte_id, "
            "100.25::DECIMAL(12,2) AS betrag_eur, false AS entfernt"
        )
        zahl_d2 = (
            "SELECT 2::BIGINT AS zahlung_id, 102::BIGINT AS akte_id, "
            "-100.25::DECIMAL(12,2) AS betrag_eur, false AS entfernt"
        )
        _write_parquet(db, zahl_d1, d1 / "zahlungen.parquet")
        _write_parquet(db, zahl_d2, d2 / "zahlungen.parquet")
        _write_parquet(db, zahl_d1, d3 / "zahlungen.parquet", empty=True)

        tilg_d1 = (
            "SELECT 1::BIGINT AS zuordnung_id, 1::BIGINT AS zahlung_id, "
            "1::BIGINT AS forderung_id, 100.25::DECIMAL(12,2) AS betrag_eur, false AS entfernt"
        )
        _write_parquet(db, tilg_d1, d1 / "tilgungs_zuordnungen.parquet")
        _write_parquet(db, tilg_d1, d2 / "tilgungs_zuordnungen.parquet", empty=True)
        _write_parquet(db, tilg_d1, d3 / "tilgungs_zuordnungen.parquet", empty=True)

    # Bronze-Manifeste mit Vorgängerkette (inkl. legitimem Kalenderabstand 31.01. -> 04.02.)
    for part, day_s, prev_s in (
        (d1, "2026-01-31", None),
        (d2, "2026-02-04", "2026-01-31"),
        (d3, "2026-02-05", "2026-02-04"),
    ):
        (part / "manifest.json").write_text(
            json.dumps({"stichtag": day_s, "vorgaenger": prev_s}), encoding="utf-8"
        )

    # Materialisierte Gold-DB (analog mini.sql)
    gold_mat = root / "gold_mat.duckdb"
    with duckdb.connect(str(gold_mat)) as gdb:
        gdb.execute("""
            CREATE TABLE fct_akten_stichtag (stichtag DATE, akte_id BIGINT, schuldner_id BIGINT);
            INSERT INTO fct_akten_stichtag VALUES
                ('2026-01-31', 102, 1), ('2026-01-31', 103, 2),
                ('2026-02-04', 102, 1), ('2026-02-04', 103, 2),
                ('2026-02-05', 102, 1), ('2026-02-05', 103, 2);
            CREATE TABLE dim_adresse_scd2 (
                adresse_id BIGINT, schuldner_id BIGINT, gueltig_ab DATE, gueltig_bis DATE,
                stichtag DATE, naechste_beobachtung DATE,
                strasse VARCHAR, hausnummer VARCHAR, plz VARCHAR, ort VARCHAR
            );
            INSERT INTO dim_adresse_scd2 VALUES
                (1, 1, '2020-01-01', NULL,         '2026-01-31', '2026-02-04',
                 NULL, NULL, NULL, NULL),
                (1, 1, '2020-01-01', '2026-02-03', '2026-02-04', '2026-02-05',
                 NULL, NULL, NULL, NULL),
                (2, 1, '2026-02-04', NULL,         '2026-02-04', '2026-02-05',
                 NULL, NULL, NULL, NULL),
                (2, 1, '2026-02-04', NULL,         '2026-02-05', NULL,
                 NULL, NULL, NULL, NULL),
                (3, 2, '2021-05-01', NULL,         '2026-01-31', NULL,
                 'Marktplatz', '7', '20095', 'Hamburg');
        """)

    # View-basierte Gold-DB (wie dbt auf VM 103)
    gold_views = root / "gold_views.duckdb"
    with duckdb.connect(str(gold_views)) as vdb:
        vdb.execute(_GOLD_VIEW_SQL.substitute(erased=erased, bronze=bronze))
    return bronze, erased, gold_mat, gold_views


def test_gold_still_blocks_joins_raw_tables_and_blocked_queries() -> None:
    expected_raw = frozenset(
        {
            "raw_akten",
            "raw_forderungen",
            "raw_schuldner",
            "raw_schuldner_adressen",
            "raw_zahlungen",
            "raw_tilgungs_zuordnungen",
        }
    )
    assert "geloeschte_schuldner" not in gate.RAW_TABLES
    assert expected_raw == gate.RAW_TABLES
    for sql in (
        "SELECT a.akte_id FROM fct_akten_stichtag a "
        "INNER JOIN fct_forderungen f ON a.akte_id = f.akte_id",
        "SELECT a.akte_id FROM fct_akten_stichtag a "
        "LEFT JOIN fct_forderungen f ON a.akte_id = f.akte_id",
        "SELECT * FROM raw_akten",
        "SELECT * FROM raw_schuldner_adressen",
        *BLOCKED,
    ):
        with pytest.raises(ValueError):
            gate.validate_readonly_sql(sql, allowed_tables=gate.GOLD)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT a.akte_id, f.forderung_id FROM raw_akten a "
        "INNER JOIN raw_forderungen f ON a.akte_id = f.akte_id AND a.stichtag = f.stichtag",
        "SELECT a.akte_id, s.ort FROM raw_akten a "
        "LEFT JOIN raw_schuldner_adressen s ON a.schuldner_id = s.schuldner_id "
        "AND a.stichtag = s.stichtag",
        "SELECT a.akte_id FROM raw_akten a JOIN raw_forderungen f USING (akte_id)",
        "SELECT a.akte_id FROM raw_akten a "
        "FULL OUTER JOIN raw_forderungen f ON a.akte_id = f.akte_id",
        "WITH a AS (SELECT akte_id, stichtag FROM raw_akten) "
        "SELECT a.akte_id FROM a INNER JOIN raw_forderungen f "
        "ON a.akte_id = f.akte_id AND a.stichtag = f.stichtag",
    ],
)
def test_raw_gate_allows_safe_joins(sql: str) -> None:
    safe = gate.validate_readonly_sql(sql, allowed_tables=gate.RAW_TABLES, allow_joins=True)
    assert safe.endswith("LIMIT 100")


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM raw_akten CROSS JOIN raw_forderungen",
        "SELECT * FROM raw_akten a CROSS JOIN raw_forderungen f ON a.akte_id = f.akte_id",
        "SELECT * FROM raw_akten NATURAL JOIN raw_forderungen",
        "SELECT * FROM raw_akten NATURAL LEFT JOIN raw_forderungen",
        "SELECT * FROM raw_akten JOIN raw_forderungen",
        "SELECT * FROM raw_akten, raw_forderungen",
        "SELECT * FROM raw_akten LEFT JOIN LATERAL (SELECT 1) t ON 1 = 1",
        "SELECT * FROM raw_akten a SEMI JOIN raw_forderungen f ON a.akte_id = f.akte_id",
        "SELECT * FROM raw_akten a ANTI JOIN raw_forderungen f ON a.akte_id = f.akte_id",
        "SELECT * FROM raw_akten a ASOF LEFT JOIN raw_forderungen f ON a.akte_id = f.akte_id",
        "SELECT * FROM raw_akten a JOIN geloeschte_schuldner g ON a.schuldner_id = g.schuldner_id",
        "SELECT * FROM raw_akten a JOIN fct_akten_stichtag g ON a.akte_id = g.akte_id",
        "SELECT * FROM raw_akten a JOIN dim_adresse_scd2 d ON a.schuldner_id = d.schuldner_id",
        "SELECT * FROM raw_akten a JOIN (SELECT * FROM geloeschte_schuldner) g "
        "ON a.schuldner_id = g.schuldner_id",
        "WITH g AS (SELECT * FROM geloeschte_schuldner) "
        "SELECT * FROM raw_akten a JOIN g ON a.schuldner_id = g.schuldner_id",
        "WITH raw_akten AS (SELECT * FROM raw_forderungen) SELECT * FROM raw_akten",
        *BLOCKED,
        *[
            q.replace("fct_zahlungen", "raw_zahlungen").replace("fct_akten_stichtag", "raw_akten")
            for q in BLOCKED
        ],
    ],
)
def test_raw_gate_rejects_unsafe_joins_forbidden_tables_and_blocked(sql: str) -> None:
    with pytest.raises(ValueError):
        gate.validate_readonly_sql(sql, allowed_tables=gate.RAW_TABLES, allow_joins=True)


def test_raw_snapshot_scrubbing_join_execution_and_masking_parity(tmp_path: Path) -> None:
    bronze, erased, gold_mat, gold_views = _build_synthetic_bronze_and_gold(tmp_path)
    raw_db = tmp_path / "raw.duckdb"

    manifest = snap.build_raw_snapshot(bronze, erased, raw_db)
    assert manifest["observed_days"] == ["2026-01-31", "2026-02-04", "2026-02-05"]
    assert manifest["erased_count"] == 1
    assert set(manifest["tables"]) == set(gate.RAW_TABLES)
    assert manifest["tables"]["raw_akten"] == 6
    assert manifest["tables"]["raw_schuldner_adressen"] == 7
    assert manifest["db_sha256"] == hashlib.sha256(raw_db.read_bytes()).hexdigest()

    # Nur die 6 raw_* Tabellen existieren, keine Löschliste und keine Temp-Reste
    with duckdb.connect(str(raw_db), read_only=True) as conn:
        tables = {r[0] for r in conn.execute("SHOW TABLES").fetchall()}
        assert tables == set(gate.RAW_TABLES)
        erased_debtor = conn.execute(
            "SELECT DISTINCT schuldner_nr, vorname, nachname, geburtsdatum "
            "FROM raw_schuldner WHERE schuldner_id = 1"
        ).fetchall()
        assert erased_debtor == [(None, None, None, None)]
        erased_addr = conn.execute(
            "SELECT stichtag, adresse_id, strasse, hausnummer, plz, ort "
            "FROM raw_schuldner_adressen WHERE schuldner_id = 1 ORDER BY 1, 2"
        ).fetchall()
        assert erased_addr == [
            (date(2026, 1, 31), 1, None, None, None, None),
            (date(2026, 2, 4), 1, None, None, None, None),
            (date(2026, 2, 4), 2, None, None, None, None),
            (date(2026, 2, 5), 2, None, None, None, None),
        ]
        active_addr = conn.execute(
            "SELECT stichtag, ort FROM raw_schuldner_adressen "
            "WHERE schuldner_id = 2 ORDER BY stichtag"
        ).fetchall()
        assert active_addr == [
            (date(2026, 1, 31), "Hamburg"),
            (date(2026, 2, 4), "Hamburg"),
            (date(2026, 2, 5), "Hamburg"),
        ]

    # Echte JOIN-Ausführung im Raw-Modus (und Blockade im Gold-Modus)
    join_sql = (
        "SELECT a.akte_id, f.ursprungsbetrag_eur + f.mahngebuehren_eur AS gesamt, s.ort "
        "FROM raw_akten a "
        "INNER JOIN raw_forderungen f ON a.akte_id = f.akte_id AND a.stichtag = f.stichtag "
        "LEFT JOIN raw_schuldner_adressen s "
        "ON a.schuldner_id = s.schuldner_id AND a.stichtag = s.stichtag "
        "WHERE a.stichtag = '2026-02-05' ORDER BY a.akte_id"
    )
    res = gate.execute_readonly_duckdb(
        raw_db, join_sql, allowed_tables=gate.RAW_TABLES, allow_joins=True
    )
    assert res.rows == [(102, Decimal("106.25"), None), (103, Decimal("200.00"), "Hamburg")]
    with pytest.raises(ValueError):
        gate.execute_readonly_duckdb(raw_db, join_sql)

    # Maskierungsparität gegen materialisiertes Gold UND View-basiertes Gold
    for gold in (gold_mat, gold_views):
        parity = snap.verify_masking_parity(raw_db, gold)
        assert parity == {
            "matched": True,
            "observed_days": 3,
            "checked_versions": 7,
            "masked_versions": 4,
            "unmasked_versions": 3,
        }

    # CLI-Smoke-Test (build + --gold + verify)
    cli_db = tmp_path / "cli_raw.duckdb"
    cli_manifest = tmp_path / "manifest.json"
    assert (
        snap.main(
            [
                "build",
                "--bronze",
                str(bronze),
                "--erased",
                str(erased),
                "--output",
                str(cli_db),
                "--gold",
                str(gold_mat),
                "--manifest-out",
                str(cli_manifest),
            ]
        )
        == 0
    )
    assert json.loads(cli_manifest.read_text(encoding="utf-8"))["masking_parity"]["matched"] is True
    assert snap.main(["verify", "--raw", str(cli_db), "--gold", str(gold_views)]) == 0

    # Negativtest 1: Einzelne PII-Spalte in raw_schuldner_adressen mutieren -> fail closed
    with duckdb.connect(str(raw_db)) as conn:
        conn.execute(
            "UPDATE raw_schuldner_adressen SET ort = 'Leakstadt' "
            "WHERE adresse_id = 1 AND stichtag = '2026-01-31'"
        )
    with pytest.raises(ValueError, match="Maskierungsabweichung"):
        snap.verify_masking_parity(raw_db, gold_mat)

    # Negativtest 2: Fehlende Adressversion -> fail closed
    snap.build_raw_snapshot(bronze, erased, raw_db)
    with duckdb.connect(str(raw_db)) as conn:
        conn.execute(
            "DELETE FROM raw_schuldner_adressen WHERE adresse_id = 1 AND stichtag = '2026-01-31'"
        )
    with pytest.raises(ValueError, match="Adressversionen"):
        snap.verify_masking_parity(raw_db, gold_mat)

    # Negativtest 3: Zusätzliche unmaskierte Zeile -> fail closed
    snap.build_raw_snapshot(bronze, erased, raw_db)
    with duckdb.connect(str(raw_db)) as conn:
        conn.execute(
            "INSERT INTO raw_schuldner_adressen VALUES "
            "('2026-02-05', 99, 1, '2026-02-05', NULL, 'Leak', '1', '10115', 'Berlin')"
        )
    with pytest.raises(ValueError, match="Adressversionen"):
        snap.verify_masking_parity(raw_db, gold_mat)

    # Raw-Gate erlaubt keinerlei Dateizugriff über manipulierte Views (nicht einmal auf bronze/)
    with duckdb.connect(str(raw_db)) as conn:
        conn.execute("DROP TABLE raw_akten")
        conn.read_parquet(str(bronze / "stichtag=2026-01-31/akten.parquet")).create_view(
            "raw_akten"
        )
    with pytest.raises(duckdb.Error, match="(?i)permission|disabled"):
        gate.execute_readonly_duckdb(
            raw_db, "SELECT * FROM raw_akten", allowed_tables=gate.RAW_TABLES, allow_joins=True
        )


def test_python_312_ast_compatibility() -> None:
    for rel in ("stacks/rag/sql_gate.py", "evals/sql/raw_snapshot.py"):
        source = (REPO_ROOT / rel).read_text(encoding="utf-8")
        ast.parse(source, filename=rel, feature_version=(3, 12))


def test_erasure_register_atomic_publish_chain_spill_and_batching(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bronze, erased, gold_mat, _ = _build_synthetic_bronze_and_gold(tmp_path)
    out = tmp_path / "raw_auto.duckdb"

    # 1. Weggelassenes --erased löst benachbartes erased.json auf und maskiert Schuldner 1
    monkeypatch.setattr(snap, "_BATCH_SIZE", 2)  # Erzwingt mehrfache Batch-Übergänge
    manifest = snap.build_raw_snapshot(bronze, None, out, gold_db=gold_mat)
    assert manifest["erased_count"] == 1
    assert manifest["masking_parity"]["matched"] is True

    # 2. Fehlendes Löschregister muss fail-closed scheitern
    erased_backup = erased.read_text(encoding="utf-8")
    erased.unlink()
    with pytest.raises(ValueError, match="Löschregister fehlt"):
        snap.build_raw_snapshot(bronze, None, tmp_path / "fail.duckdb")
    erased.write_text(erased_backup, encoding="utf-8")

    # 3. Fehlgeschlagener Paritätsabgleich darf bestehende Zieldatei NICHT überschreiben
    verified_bytes = out.read_bytes()
    bad_gold = tmp_path / "bad_gold.duckdb"
    bad_gold.write_bytes(gold_mat.read_bytes())
    with duckdb.connect(str(bad_gold)) as conn:
        conn.execute("UPDATE dim_adresse_scd2 SET ort = 'Falsch' WHERE adresse_id = 3")
    with pytest.raises(ValueError, match="Maskierungsabweichung"):
        snap.build_raw_snapshot(bronze, erased, out, gold_db=bad_gold)
    assert out.read_bytes() == verified_bytes

    # 4. Lückenhafte Bronze-Vorgängerkette (fehlende Zwischenpartition) muss scheitern
    broken_bronze = tmp_path / "broken" / "bronze"
    for name in ("stichtag=2026-01-31", "stichtag=2026-02-05"):
        src = bronze / name
        dst = broken_bronze / name
        dst.mkdir(parents=True)
        for item in src.iterdir():
            (dst / item.name).write_bytes(item.read_bytes())
    with pytest.raises(ValueError, match="Vorgängerkette"):
        snap.build_raw_snapshot(broken_bronze, erased, tmp_path / "broken.duckdb")

    # 5. Builder setzt explizites max_temp_directory_size (4GB bzw. 20GB bei VM-Flag)
    seen_caps: list[str] = []
    real_connect = duckdb.connect

    def spy_connect(
        path: str,
        *,
        read_only: bool = False,
        config: dict[str, str | bool | int | float | list[str]] | None = None,
    ) -> duckdb.DuckDBPyConnection:
        if config and "max_temp_directory_size" in config:
            seen_caps.append(str(config["max_temp_directory_size"]))
        return real_connect(path, read_only=read_only, config=config or {})

    monkeypatch.delenv("INKASSO_SQL_VM_SPILL", raising=False)
    monkeypatch.setattr(duckdb, "connect", spy_connect)
    snap.build_raw_snapshot(bronze, erased, tmp_path / "cap_default.duckdb")
    monkeypatch.setenv("INKASSO_SQL_VM_SPILL", "1")
    snap.build_raw_snapshot(bronze, erased, tmp_path / "cap_vm.duckdb")
    assert seen_caps == ["4GB", "20GB"]
