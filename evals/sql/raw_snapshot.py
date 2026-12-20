"""Historischer Rohdaten-Snapshot und Maskierungsabgleich für Variante A."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
from collections.abc import Iterator
from datetime import date
from pathlib import Path
from string import Template
from typing import Any

import duckdb

REPO_ROOT = Path(__file__).resolve().parents[2]
SOURCE_TABLES = (
    "akten",
    "forderungen",
    "schuldner",
    "schuldner_adressen",
    "zahlungen",
    "tilgungs_zuordnungen",
)
ADDRESS_PII = ("strasse", "hausnummer", "plz", "ort")
_BATCH_SIZE = 4096
_IDENT = re.compile(r"^[a-z][a-z0-9_]*$")
_PART = re.compile(r"^stichtag=(\d{4}-\d{2}-\d{2})$")

_MASK = Template(
    "CASE WHEN h.schuldner_id IN (SELECT id FROM erased_ids) THEN NULL ELSE h.${c} END AS ${c}"
)
_BUILD_SQL = Template(
    "CREATE TABLE raw_${t} AS "
    "SELECT d.stichtag, h.* EXCLUDE (stichtag, entfernt, naechste_beobachtung) ${repl} "
    "FROM observed_days AS d INNER JOIN ("
    " SELECT * FROM ("
    "  SELECT *, lead(stichtag) OVER (PARTITION BY ${k} ORDER BY stichtag) AS naechste_beobachtung "
    "  FROM read_parquet(getvariable('files'), hive_partitioning=true,"
    "   hive_types={'stichtag':'DATE'})"
    " ) AS history WHERE NOT entfernt"
    ") AS h ON d.stichtag >= h.stichtag "
    " AND (h.naechste_beobachtung IS NULL OR d.stichtag < h.naechste_beobachtung) "
    "ORDER BY d.stichtag, h.${k}"
)
_COUNT = Template("SELECT count(*) FROM ${t}")
_LEAK = Template(
    "SELECT count(*) FROM raw_${t} WHERE schuldner_id IN (SELECT id FROM erased_ids) AND (${p})"
)
_DAYS = Template("SELECT DISTINCT stichtag::DATE FROM ${t} WHERE stichtag IS NOT NULL")
_RAW_VERSIONS = (
    "SELECT adresse_id, schuldner_id, gueltig_ab, gueltig_bis, stichtag::DATE AS stichtag, "
    "strasse, hausnummer, plz, ort FROM raw_schuldner_adressen "
    "ORDER BY stichtag, adresse_id, schuldner_id, gueltig_ab, gueltig_bis"
)
_GOLD_VERSIONS = (
    "SELECT a.adresse_id, a.schuldner_id, a.gueltig_ab, a.gueltig_bis, d.stichtag, "
    "a.strasse, a.hausnummer, a.plz, a.ort "
    "FROM unnest(?::DATE[]) AS d(stichtag) INNER JOIN dim_adresse_scd2 AS a "
    "ON d.stichtag >= a.stichtag::DATE "
    "AND (a.naechste_beobachtung IS NULL OR d.stichtag < a.naechste_beobachtung::DATE) "
    "ORDER BY d.stichtag, a.adresse_id, a.schuldner_id, a.gueltig_ab, a.gueltig_bis"
)


def _ident(name: str) -> str:
    if not _IDENT.fullmatch(name):
        raise ValueError(f"Ungültiger Bezeichner: {name}")
    return name


def _spill_cap() -> str:
    return "20GB" if os.getenv("INKASSO_SQL_VM_SPILL") == "1" else "4GB"


def _partitions(bronze_dir: Path) -> list[tuple[date, Path]]:
    root = bronze_dir.resolve()
    if not root.is_dir():
        raise ValueError(f"Bronze-Verzeichnis nicht gefunden: {root}")
    found: list[tuple[date, Path]] = []
    for entry in sorted(root.iterdir()):
        if entry.is_dir() and entry.name.startswith("stichtag="):
            match = _PART.fullmatch(entry.name)
            if not match:
                raise ValueError(f"Ungültige Bronze-Partition: {entry.name}")
            found.append((date.fromisoformat(match.group(1)), entry))
    if not found:
        raise ValueError(f"Keine Bronze-Partitionen in {root}")
    found.sort(key=lambda item: item[0])
    expected_prev: str | None = None
    for day, part in found:
        for table in SOURCE_TABLES:
            if not (part / f"{table}.parquet").is_file():
                raise ValueError(f"Fehlende Bronze-Datei: {part / f'{table}.parquet'}")
        manifest_path = part / "manifest.json"
        if not manifest_path.is_file():
            raise ValueError(f"Fehlendes Bronze-Manifest: {manifest_path}")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if manifest.get("stichtag") != day.isoformat():
            raise ValueError(f"Manifest-Stichtag widerspricht Partition: {manifest_path}")
        if manifest.get("vorgaenger") != expected_prev:
            raise ValueError(
                f"Lückenhafte Bronze-Vorgängerkette bei {day.isoformat()}: "
                f"erwartet {expected_prev!r}, gefunden {manifest.get('vorgaenger')!r}"
            )
        expected_prev = day.isoformat()
    return found


def _erased_ids(bronze_dir: Path, erased_path: Path | None) -> list[int]:
    resolved = (
        erased_path if erased_path is not None else bronze_dir.resolve().parent / "erased.json"
    )
    if not resolved.is_file():
        raise ValueError(f"Verbindliches Löschregister fehlt: {resolved}")
    raw = json.loads(resolved.read_text(encoding="utf-8"))
    if not isinstance(raw, list) or any(type(x) is not int for x in raw):
        raise ValueError("erased.json muss eine Liste ganzer Zahlen enthalten")
    return sorted(set(raw))


def build_raw_snapshot(
    bronze_dir: Path,
    erased_path: Path | None,
    output_db: Path,
    *,
    gold_db: Path | None = None,
) -> dict[str, Any]:
    """Erzeugt eine isolierte, DSGVO-bereinigte Rohdaten-DB (erst nach Parität veröffentlicht)."""
    analytics = str(REPO_ROOT / "stacks" / "analytics")
    if analytics not in sys.path:
        sys.path.insert(0, analytics)
    import bronze

    parts = _partitions(bronze_dir)
    erased = _erased_ids(bronze_dir, erased_path)
    target = output_db.resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    counts: dict[str, int] = {}
    with tempfile.TemporaryDirectory(dir=target.parent, prefix=".raw-snapshot-") as work:
        pending = Path(work) / "raw.duckdb"
        with duckdb.connect(
            str(pending),
            config={
                "threads": 2,
                "memory_limit": "2GB",
                "temp_directory": f"{work}/spill",
                "max_temp_directory_size": _spill_cap(),
            },
        ) as db:
            db.execute("CREATE TEMP TABLE observed_days (stichtag DATE PRIMARY KEY)")
            db.executemany("INSERT INTO observed_days VALUES (?)", [(d,) for d, _ in parts])
            db.execute("CREATE TEMP TABLE erased_ids (id BIGINT PRIMARY KEY)")
            if erased:
                db.executemany("INSERT INTO erased_ids VALUES (?)", [(i,) for i in erased])
            for table in SOURCE_TABLES:
                t, k = _ident(table), _ident(bronze.KEYS[table])
                pii = tuple(_ident(c) for c in bronze.PII.get(table, ()))
                repl = f"REPLACE ({', '.join(_MASK.substitute(c=c) for c in pii)})" if pii else ""
                db.execute("SET VARIABLE files = ?", [[str(p / f"{t}.parquet") for _, p in parts]])
                db.execute(_BUILD_SQL.substitute(t=t, k=k, repl=repl))
                if pii and erased:
                    pred = " OR ".join(f"{c} IS NOT NULL" for c in pii)
                    leaked = db.execute(_LEAK.substitute(t=t, p=pred)).fetchone()
                    if leaked is None or int(leaked[0]) != 0:
                        raise ValueError(f"Unmaskierte PII nach Löschung in raw_{t}")
                row = db.execute(_COUNT.substitute(t=f"raw_{t}")).fetchone()
                counts[f"raw_{t}"] = int(row[0]) if row else 0
        parity = verify_masking_parity(pending, gold_db) if gold_db is not None else None
        with pending.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        pending.replace(target)
    result: dict[str, Any] = {
        "observed_days": [d.isoformat() for d, _ in parts],
        "tables": counts,
        "erased_count": len(erased),
        "db_sha256": digest,
    }
    if parity is not None:
        result["masking_parity"] = parity
    return result


def _open_ro(path: Path, spill: str, *, gold_views: bool) -> duckdb.DuckDBPyConnection:
    db = duckdb.connect(
        str(path),
        read_only=True,
        config={
            "threads": 2,
            "memory_limit": "3GB",
            "temp_directory": spill,
            "max_temp_directory_size": _spill_cap(),
        },
    )
    if gold_views:
        db.execute("SET allowed_directories = ?", [[str(path.parent / "bronze") + "/"]])
        db.execute("SET allowed_paths = ?", [[str(path.parent / "erased.json")]])
    db.execute("SET enable_external_access = false")
    db.execute("SET lock_configuration = true")
    return db


def _iter_validated_versions(
    cursor: duckdb.DuckDBPyConnection, label: str
) -> Iterator[tuple[tuple[object, ...], tuple[object, ...]]]:
    """Streamt sortierte Adressversionen in begrenzten Batches und prüft Stichtag/Duplikate."""
    prev_pk: tuple[object, object] | None = None
    while batch := cursor.fetchmany(_BATCH_SIZE):
        for row in batch:
            if not isinstance(row[4], date):
                raise ValueError(f"Ungültiger Stichtag in {label}: {row[4]!r}")
            pk = (row[4], row[0])
            if pk == prev_pk:
                raise ValueError(
                    f"Doppelte Adressversion in {label}: adresse_id={row[0]} am {row[4]}"
                )
            prev_pk = pk
            yield row[:5], row[5:]


def verify_masking_parity(raw_db: Path, gold_db: Path) -> dict[str, int | bool]:
    """Gleicht jede Adressversion streaming-basiert gegen dim_adresse_scd2 ab."""
    raw_path, gold_path = raw_db.resolve(strict=True), gold_db.resolve(strict=True)
    with (
        tempfile.TemporaryDirectory(prefix="parity-spill-") as spill,
        _open_ro(raw_path, f"{spill}/raw", gold_views=False) as raw_conn,
        _open_ro(gold_path, f"{spill}/gold", gold_views=True) as gold_conn,
    ):
        tq = "SELECT table_name FROM information_schema.tables WHERE table_schema = 'main'"
        raw_tbls = {str(r[0]).lower() for r in raw_conn.execute(tq).fetchall()}
        gold_tbls = {str(r[0]).lower() for r in gold_conn.execute(tq).fetchall()}
        if "raw_schuldner_adressen" not in raw_tbls or "dim_adresse_scd2" not in gold_tbls:
            raise ValueError("raw_schuldner_adressen oder dim_adresse_scd2 fehlt")
        bad_gold = gold_conn.execute(
            "SELECT count(*) FROM dim_adresse_scd2 WHERE stichtag IS NULL "
            "OR (naechste_beobachtung IS NOT NULL AND naechste_beobachtung <= stichtag)"
        ).fetchone()
        if bad_gold is None or int(bad_gold[0]) != 0:
            raise ValueError("Ungültiges Beobachtungsintervall in dim_adresse_scd2")

        raw_days = {
            d
            for t in SOURCE_TABLES
            if f"raw_{t}" in raw_tbls
            for (d,) in raw_conn.execute(_DAYS.substitute(t=f"raw_{t}")).fetchall()
            if isinstance(d, date)
        }
        gold_dim_days = {
            r[0]
            for r in gold_conn.execute(
                "SELECT DISTINCT stichtag::DATE FROM dim_adresse_scd2 UNION "
                "SELECT DISTINCT naechste_beobachtung::DATE FROM dim_adresse_scd2 "
                "WHERE naechste_beobachtung IS NOT NULL"
            ).fetchall()
            if isinstance(r[0], date)
        }
        ref = next((t for t in ("tagesabschluesse", "fct_akten_stichtag") if t in gold_tbls), None)
        if ref is not None:
            ref_days = {
                d
                for (d,) in gold_conn.execute(_DAYS.substitute(t=ref)).fetchall()
                if isinstance(d, date)
            }
            if raw_days != (ref_days | gold_dim_days):
                raise ValueError("Beobachtete Stichtage zwischen Rohdaten und Gold weichen ab")
        elif not gold_dim_days <= raw_days:
            raise ValueError("Gold-Stichtage fehlen in Rohdaten-DB")
        observed = sorted(raw_days)
        if not observed:
            raise ValueError("Keine beobachteten Stichtage für Maskierungsabgleich")

        raw_iter = _iter_validated_versions(raw_conn.execute(_RAW_VERSIONS), "raw")
        gold_iter = _iter_validated_versions(gold_conn.execute(_GOLD_VERSIONS, [observed]), "gold")
        checked = masked = unmasked = 0
        while True:
            raw_item = next(raw_iter, None)
            gold_item = next(gold_iter, None)
            if raw_item is None and gold_item is None:
                break
            if raw_item is None or gold_item is None:
                raise ValueError("Adressversionen zwischen Rohdaten und Gold weichen ab")
            raw_key, raw_pii = raw_item
            gold_key, gold_pii = gold_item
            if raw_key != gold_key:
                raise ValueError("Adressversionen zwischen Rohdaten und Gold weichen ab")
            if raw_pii != gold_pii:
                cols = ",".join(
                    c for c, r, g in zip(ADDRESS_PII, raw_pii, gold_pii, strict=True) if r != g
                )
                raise ValueError(
                    f"Maskierungsabweichung am {gold_key[4]} (adresse_id={gold_key[0]}, {cols})"
                )
            checked += 1
            masked += all(v is None for v in raw_pii)
            unmasked += any(v is not None for v in raw_pii)

    if checked == 0:
        raise ValueError("Adressversionen zwischen Rohdaten und Gold weichen ab")
    return {
        "matched": True,
        "observed_days": len(observed),
        "checked_versions": checked,
        "masked_versions": masked,
        "unmasked_versions": unmasked,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    bp = sub.add_parser("build", help="Rohdaten-Snapshot aus Bronze bauen")
    for flag in ("--bronze", "--output"):
        bp.add_argument(flag, type=Path, required=True)
    for flag in ("--erased", "--gold", "--manifest-out"):
        bp.add_argument(flag, type=Path)
    vp = sub.add_parser("verify", help="Maskierungsparität gegen Gold prüfen")
    for flag in ("--raw", "--gold"):
        vp.add_argument(flag, type=Path, required=True)
    args = parser.parse_args(argv)
    if args.command == "build":
        result = build_raw_snapshot(args.bronze, args.erased, args.output, gold_db=args.gold)
        if args.manifest_out is not None:
            args.manifest_out.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    else:
        result = verify_masking_parity(args.raw, args.gold)
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
