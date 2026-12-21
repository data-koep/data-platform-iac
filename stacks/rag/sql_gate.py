"""Enger SQL-Dialekt für freigegebene Gold- und Rohdaten-Modelle."""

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
RAW_TABLES = frozenset(
    {
        "raw_akten",
        "raw_forderungen",
        "raw_schuldner",
        "raw_schuldner_adressen",
        "raw_zahlungen",
        "raw_tilgungs_zuordnungen",
    }
)
SAFE_JOIN_KINDS = frozenset({"", "INNER", "OUTER"})
SAFE_JOIN_SIDES = frozenset({"", "LEFT", "RIGHT", "FULL"})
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


def _validate_safe_join(node: exp.Join) -> None:
    kind = node.kind.upper()
    side = node.side.upper()
    has_on = bool(node.args.get("on"))
    has_using = bool(node.args.get("using"))
    if (
        node.method
        or kind not in SAFE_JOIN_KINDS
        or side not in SAFE_JOIN_SIDES
        or (kind == "OUTER" and not side)
        or isinstance(node.this, exp.Lateral)
        or has_on == has_using
    ):
        raise ValueError("Nur explizite INNER-/OUTER-JOINs mit ON oder USING zulässig")


def validate_readonly_sql(
    sql: str,
    *,
    allowed_tables: frozenset[str],
    max_limit: int = 100,
    allow_joins: bool = False,
) -> str:
    allowed_nodes = NODES | {"join"} if allow_joins else NODES
    try:
        expressions = sqlglot.parse(sql, read="duckdb")
        if len(expressions) != 1 or not isinstance(
            query := expressions[0], (exp.Select, exp.Union, exp.Intersect, exp.Except)
        ):
            raise ValueError("Genau eine SELECT-Abfrage erforderlich")
        for node in query.walk():
            if node.key not in allowed_nodes or node.args.get("recursive"):
                raise ValueError(f"Unzulässiger SQL-Knoten: {node.key}")
            if isinstance(node, exp.Join):
                _validate_safe_join(node)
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
        # Nur lokal aufgelöste CTE-Referenzen dürfen von der Freigabeliste abweichen.
        sources: list[exp.Table] = []
        for scope in traverse_scope(query):
            for _, source in scope.selected_sources.values():
                if isinstance(source, exp.Table):
                    sources.append(source)
            for source in scope.sources.values():
                if isinstance(source, exp.Table):
                    sources.append(source)
        if not sources or any(t.name.lower() not in allowed_tables for t in sources):
            raise ValueError("Freigegebene Tabelle erforderlich")
        if max_limit < 1:
            raise ValueError("Ungültiges Limit")
        limit = query.args.get("limit")
        if limit is None or int(limit.expression.this) > max_limit:
            query = query.limit(max_limit)
        return query.sql(dialect="duckdb", comments=False)
    except SqlglotError as exc:
        raise ValueError("Ungültiges SQL") from exc


def execute_readonly_duckdb(
    db_path: Path,
    sql: str,
    *,
    allowed_tables: frozenset[str] = GOLD,
    allow_joins: bool = False,
) -> QueryResult:
    safe = validate_readonly_sql(sql, allowed_tables=allowed_tables, allow_joins=allow_joins)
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
        if allowed_tables <= GOLD:
            # dbt-Views lesen Bronze und die Löschliste neben gold.duckdb.
            db.execute("SET allowed_directories = ?", [[str(path.parent / "bronze") + "/"]])
            db.execute("SET allowed_paths = ?", [[str(path.parent / "erased.json")]])
        db.execute("SET enable_external_access = false")
        db.execute("SET lock_configuration = true")
        cursor = db.execute(safe)
        return QueryResult(safe, [c[0] for c in cursor.description], cursor.fetchall())
