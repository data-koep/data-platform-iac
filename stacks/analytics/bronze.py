# MANAGED BY ANSIBLE
"""Veröffentlicht einen beobachteten OLTP-Abschluss als atomare Parquet-Partition."""

import argparse
import fcntl
import json
import os
import shutil
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory

import duckdb
import psycopg
from psycopg import sql

KEYS = {
    "mandanten": "mandant_id",
    "schuldner": "schuldner_id",
    "schuldner_adressen": "adresse_id",
    "akten": "akte_id",
    "forderungen": "forderung_id",
    "mahnstufen_verlauf": "mahnereignis_id",
    "zahlungsplaene": "zahlungsplan_id",
    "zahlungen": "zahlung_id",
    "tilgungs_zuordnungen": "zuordnung_id",
    "simulator_laeufe": "lauf_id",
}
PII = {
    "schuldner": ("schuldner_nr", "anrede", "vorname", "nachname", "geburtsdatum", "firmenname"),
    "schuldner_adressen": ("strasse", "hausnummer", "plz", "ort"),
}
TYPES = {
    "bigint": "BIGINT",
    "character varying": "VARCHAR",
    "smallint": "SMALLINT",
    "integer": "INTEGER",
    "text": "VARCHAR",
    "character": "VARCHAR",
    "boolean": "BOOLEAN",
    "date": "DATE",
    "timestamp with time zone": "TIMESTAMPTZ",
    "jsonb": "VARCHAR",
}


def snapshot_date(cur: psycopg.Cursor, requested: date | None) -> date:
    cur.execute("SELECT max(stichtag) FROM inkasso.simulator_laeufe WHERE status='completed'")
    row = cur.fetchone()
    day = row[0] if row else None
    if not isinstance(day, date) or requested not in (None, day):
        raise ValueError(f"Stichtag der Quelle ist {day}, angefordert {requested}")
    return day


def read_table(
    cur: psycopg.Cursor, db: duckdb.DuckDBPyConnection, table: str, spool: Path, erased: list[int]
) -> None:
    cur.execute(
        """SELECT column_name,data_type,numeric_precision,numeric_scale
        FROM information_schema.columns WHERE table_schema='inkasso' AND table_name=%s
        ORDER BY ordinal_position""",
        (table,),
    )
    metadata = cur.fetchall()
    for name, typ, _, _ in metadata:
        if typ != "numeric" and typ not in TYPES:
            raise ValueError(f"Unbekannter Quelltyp {typ} in {table}.{name}")
    columns = {
        name: f"DECIMAL({p},{s})" if typ == "numeric" else TYPES[typ]
        for name, typ, p, s in metadata
    }
    # Unstrukturierte Freitexte werden für die Analytik nicht benötigt.
    for field in (
        "verwendungszweck",
        "notiz",
        "bestreitungsgrund",
        "ruecklaeufer_grund",
        "parameter_json",
    ):
        columns.pop(field, None)
    fields: list[sql.Composable] = []
    for name in columns:
        identifier = sql.Identifier(name)
        if erased and name in PII.get(table, ()):
            fields.append(
                sql.SQL("CASE WHEN schuldner_id = ANY({}::bigint[]) THEN NULL ELSE {} END").format(
                    sql.Literal(erased), identifier
                )
            )
        else:
            fields.append(identifier)
    predicate = sql.SQL(" WHERE status='completed'") if table == "simulator_laeufe" else sql.SQL("")
    query = sql.SQL(
        "COPY (SELECT {} FROM inkasso.{}{}) TO STDOUT WITH (FORMAT CSV, NULL '\\N', FORCE_QUOTE *)"
    ).format(sql.SQL(",").join(fields), sql.Identifier(table), predicate)
    with spool.open("wb") as stream, cur.copy(query) as data:
        for chunk in data:
            stream.write(chunk)
    db.execute(
        "CREATE OR REPLACE TEMP TABLE raw AS SELECT * FROM read_csv(?, columns=?, header=false,"
        "auto_detect=false, nullstr='\\N', allow_quoted_nulls=false)",
        [str(spool), columns],
    )
    spool.unlink()
    if table == "simulator_laeufe":
        db.execute("ALTER TABLE raw RENAME stichtag TO lauf_stichtag")


def masked(table: str) -> str:
    if table not in PII:
        return "SELECT * FROM raw"
    values = ", ".join(f"CASE WHEN erased THEN NULL ELSE {col} END AS {col}" for col in PII[table])
    return f"""SELECT * EXCLUDE(erased) REPLACE ({values})
        FROM (SELECT *, schuldner_id IN (SELECT id FROM erased_ids) AS erased FROM raw)"""


def scrub_history(db: duckdb.DuckDBPyConnection, days: list[Path]) -> None:
    for day in days:
        for table in PII:
            path = day / f"{table}.parquet"
            db.execute("SET VARIABLE source_file = ?", [str(path)])
            db.execute(
                "CREATE OR REPLACE TEMP VIEW raw AS FROM read_parquet("
                "getvariable('source_file'), hive_partitioning=false)"
            )
            remaining = " OR ".join(f"{col} IS NOT NULL" for col in PII[table])
            if db.execute(
                f"SELECT count(*) FROM raw JOIN erased_ids ON schuldner_id=id WHERE {remaining}"
            ).fetchall()[0][0]:
                tmp = path.with_suffix(".pending")
                db.execute(
                    f"COPY ({masked(table)}) TO ? (FORMAT PARQUET, COMPRESSION ZSTD)", [str(tmp)]
                )
                tmp.replace(path)
            db.execute("DROP VIEW raw")


def export_day(requested: date | None = None) -> None:
    root = Path(os.environ["INKASSO_ANALYTICS_ROOT"]).resolve()
    bronze = root / "bronze"
    bronze.mkdir(exist_ok=True, parents=True)
    with (root / "export.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        stage = root / "export-staging"
        if stage.exists():
            shutil.rmtree(stage)
        stage.mkdir(mode=0o700)
        with (
            TemporaryDirectory(dir=stage) as work,
            duckdb.connect() as db,
            psycopg.connect(
                host=os.environ["INKASSO_PG_HOST"],
                port=int(os.environ["INKASSO_PG_PORT"]),
                dbname=os.environ.get("INKASSO_PG_DB", "inkasso"),
                user="inkasso_etl_ro",
                password=os.environ["INKASSO_ETL_RO_PASSWORD"],
                connect_timeout=10,
            ) as pg,
            pg.cursor() as cur,
        ):
            db.execute("SET memory_limit = ?", [os.getenv("INKASSO_DUCKDB_MEMORY_LIMIT", "2GB")])
            db.execute("SET threads=2")
            db.execute("SET temp_directory = ?", [work + "/spill"])
            cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            day = snapshot_date(cur, requested)
            days = sorted(bronze.glob("stichtag=*"))
            target = bronze / f"stichtag={day}"
            if days and days[-1].name > target.name:
                raise ValueError("Stichtag liegt vor der veröffentlichten Historie")
            ids = root / "tombstones.txt"
            db.execute("CREATE TEMP TABLE erased_ids (id BIGINT PRIMARY KEY)")
            register = root / "erased.json"
            known = set(json.loads(register.read_text())) if register.exists() else set()
            requested_ids = set(map(int, ids.read_text().split())) if ids.exists() else set()
            erased = sorted(known | requested_ids)
            if set(erased) != known or not register.exists():
                pending = register.with_suffix(".pending")
                pending.write_text(json.dumps(erased))
                pending.replace(register)
            if erased:
                db.executemany("INSERT INTO erased_ids VALUES (?)", [(i,) for i in erased])
                scrub_history(db, days)
            cur.execute("""SELECT anzahl_akten, anzahl_forderungen, anzahl_tilgungen,
                gesamtforderung_eur, getilgt_gesamt_eur FROM inkasso.v_tages_kennzahlen""")
            controls = cur.fetchone()
            if controls is None:
                raise ValueError("OLTP-Kontrollwerte fehlen")
            n_cases, n_claims, n_alloc, claims, paid = controls
            row_counts: dict[str, int] = {}
            manifest = dict(
                stichtag=str(day),
                akten=n_cases,
                forderungen=n_claims,
                tilgungen=n_alloc,
                gesamt=str(claims),
                getilgt=str(paid),
                tables=row_counts,
            )
            if target.exists():
                manifest["vorgaenger"] = json.loads((target / "manifest.json").read_text())[
                    "vorgaenger"
                ]
            else:
                manifest["vorgaenger"] = days[-1].name.split("=")[1] if days else None
            publish = Path(work) / "publish"
            publish.mkdir()
            for table, key in KEYS.items():
                read_table(cur, db, table, Path(work) / "source.csv", erased)
                row_counts[table] = db.execute("SELECT count(*) FROM raw").fetchall()[0][0]
                if table == "akten" and row_counts[table] != n_cases:
                    raise ValueError("Bronze-Akten weichen von OLTP ab")
                if table == "forderungen":
                    total = db.execute("""SELECT coalesce(sum(ursprungsbetrag_eur
                        + verzugszinsen_eur
                        + inkassoverguetung_eur + mahngebuehren_eur),0) FROM raw
                        WHERE forderungsstatus <> 'storniert'""").fetchall()[0][0]
                    if total != claims or row_counts[table] != n_claims:
                        raise ValueError("Bronze-Forderungen weichen von OLTP ab")
                if table == "tilgungs_zuordnungen":
                    amounts = db.execute("SELECT coalesce(sum(betrag_eur),0) FROM raw")
                    total = amounts.fetchall()[0][0]
                    if total != paid or row_counts[table] != n_alloc:
                        raise ValueError("Bronze-Tilgungen weichen von OLTP ab")
                delta = "SELECT *,false AS entfernt FROM raw"
                if days:
                    files = [str(d / f"{table}.parquet") for d in days]
                    db.execute("SET VARIABLE files = ?", [files])
                    db.execute(f"""CREATE OR REPLACE TEMP VIEW previous AS
                        SELECT * EXCLUDE(stichtag,entfernt)
                        FROM (FROM read_parquet(getvariable('files'),hive_partitioning=true)
                        QUALIFY row_number() OVER (PARTITION BY {key} ORDER BY stichtag DESC)=1)
                        WHERE NOT entfernt""")
                    delta = f"""SELECT c.*,false AS entfernt FROM raw c
                        LEFT JOIN previous p USING ({key})
                        WHERE c IS DISTINCT FROM p
                        UNION ALL SELECT p.*,true AS entfernt FROM previous p
                        ANTI JOIN raw c USING ({key})"""
                if target.exists():
                    if db.execute(f"SELECT EXISTS (FROM ({delta}) LIMIT 1)").fetchall()[0][0]:
                        raise ValueError(
                            f"Quelldaten für veröffentlichten Stichtag verändert: {table}"
                        )
                else:
                    db.execute(
                        f"COPY ({delta}) TO ? (FORMAT PARQUET, COMPRESSION ZSTD)",
                        [str(publish / f"{table}.parquet")],
                    )
                db.execute("DROP TABLE raw")
            if target.exists():
                if json.loads((target / "manifest.json").read_text()) != manifest:
                    raise ValueError("Kontrollwerte des veröffentlichten Stichtags verändert")
                return
            (publish / "manifest.json").write_text(json.dumps(manifest, sort_keys=True))
            publish.rename(target)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--stichtag", type=date.fromisoformat)
    export_day(parser.parse_args().stichtag)
