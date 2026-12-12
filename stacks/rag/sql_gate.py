"""Enger SQL-Dialekt für die sieben vertrauenswürdigen Gold-Modelle."""

import os
import re
import tempfile
from pathlib import Path
from typing import NamedTuple

import duckdb
import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.scope import traverse_scope

GOLD = frozenset(
    {
        "fct_akten_stichtag",
        "fct_forderungen",
        "fct_forderungskomponenten",
        "fct_zahlungen",
        "dim_adresse_scd2",
        "int_aktensalden",
        "tilgungsrang_verletzungen",
    }
)
NODE_NAMES = """
    select union intersect except with cte subquery from table tablealias identifier
    column star alias distinct where group having order ordered limit literal null
    eq neq lt lte gt gte between is not and or paren add sub neg
    count sum min max coalesce
"""
NODES = frozenset(NODE_NAMES.split())


class QueryResult(NamedTuple):
    sql: str
    columns: list[str]
    rows: list[tuple[object, ...]]


def validate_readonly_sql(sql: str, *, allowed_tables: frozenset[str], max_limit: int = 100) -> str:
    try:
        expressions = sqlglot.parse(sql, read="duckdb")
        if len(expressions) != 1 or not isinstance(
            query := expressions[0], (exp.Select, exp.Union, exp.Intersect, exp.Except)
        ):
            raise ValueError("Genau eine SELECT-Abfrage erforderlich")
        for node in query.walk():
            if node.key not in NODES or node.args.get("recursive"):
                raise ValueError(f"Unzulässiger SQL-Knoten: {node.key}")
            if isinstance(node, exp.Identifier) and not re.fullmatch(
                r"[A-Za-z_][A-Za-z0-9_]*", node.name
            ):
                raise ValueError("Ungültiger Bezeichner")
            if isinstance(node, exp.Table) and (
                len(node.parts) != 1 or not isinstance(node.this, exp.Identifier)
            ):
                raise ValueError("Nur einfache Tabellennamen")
            if isinstance(node, exp.CTE) and node.alias.lower() in allowed_tables | {
                "geloeschte_schuldner"
            }:
                raise ValueError("CTE überdeckt Modell")
            if isinstance(node, exp.Limit) and not (
                isinstance(node.expression, exp.Literal) and node.expression.is_int
            ):
                raise ValueError("Konstantes LIMIT erforderlich")
        # Nur lokal aufgelöste CTE-Referenzen dürfen von der Gold-Liste abweichen.
        sources = [
            source
            for scope in traverse_scope(query)
            for _, source in scope.selected_sources.values()
            if isinstance(source, exp.Table)
        ]
        if not sources or any(t.name.lower() not in allowed_tables for t in sources):
            raise ValueError("Gold-Tabelle erforderlich")
        if max_limit < 1:
            raise ValueError("Ungültiges Limit")
        limit = query.args.get("limit")
        if limit is None or int(limit.expression.this) > max_limit:
            query = query.limit(max_limit)
        return query.sql(dialect="duckdb", comments=False)
    except SqlglotError as exc:
        raise ValueError("Ungültiges SQL") from exc


def execute_readonly_duckdb(db_path: Path, sql: str) -> QueryResult:
    safe = validate_readonly_sql(sql, allowed_tables=GOLD)
    path = db_path.resolve(strict=True)
    # Größere Fensterfunktionen müssen auch bei schreibgeschütztem Gold auslagern.
    with (
        tempfile.TemporaryDirectory(prefix="gold-spill-") as spill,
        duckdb.connect(
            str(path),
            read_only=True,
            config={
                "threads": 2,
                "memory_limit": "3GB",
                "temp_directory": spill,
                "max_temp_directory_size": "20GB"
                if os.getenv("INKASSO_SQL_VM_SPILL") == "1"
                else "4GB",
            },
        ) as db,
    ):
        # dbt-Views lesen Bronze und die Löschliste neben gold.duckdb.
        db.execute("SET allowed_directories = ?", [[str(path.parent / "bronze") + "/"]])
        db.execute("SET allowed_paths = ?", [[str(path.parent / "erased.json")]])
        db.execute("SET enable_external_access = false")
        db.execute("SET lock_configuration = true")
        cursor = db.execute(safe)
        return QueryResult(safe, [c[0] for c in cursor.description], cursor.fetchall())
