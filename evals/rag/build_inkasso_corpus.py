"""Deterministischer Builder und Anti-Leak-Guard für den Inkasso-Fachkorpus."""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import duckdb

ROOT = Path(__file__).resolve().parent
REPO_ROOT = ROOT.parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from stacks.rag.ingest import chunks, digest  # noqa: E402 -- Repo-Wurzel für Namespace-Pakete

DEFAULT_SOURCE = ROOT / "inkasso_domain_docs.jsonl"
DEFAULT_SQL_DIR = ROOT.parent / "sql"
REQUIRED_FIELDS = ("doc_id", "source_url", "license", "body")
APPROVED_SOURCE_PREFIXES = ("repo://dbt/models/", "internal://inkasso-domain/")

_FIXTURE_DATE = r"\b(?:2026-01-31|2026-02-04|2026-02-05|31\.01\.2026|04\.02\.2026|05\.02\.2026)\b"
_FIXTURE_AMOUNT = (
    r"(?<!\d)(?:156[.,]00|150[.,]00|48[.,]75|100[.,]25|54[.,]75|51[.,]50|800[.,]00"
    r"|6[.,]00|1[.,]00|0[.,]50)(?!\d)"
    r"|(?<!\d)(?:156|150|800|200|100|51|6|1)\s*(?:€|eur\b)"
)
_FIXTURE_ID = r"\b(?:akte_id\s*=\s*102|akte\s+102|schuldner_id\s*=\s*1|schuldner\s+1)\b"
_DBA_MARKER = (
    r"dba\.stackexchange\.com|synthetic://fixture/|\bpg_stat_activity\b"
    r"|\bcreate\s+index\s+concurrently\b|\bdba_pg_mini\b"
)

FORBIDDEN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("Fixture-Datum", re.compile(_FIXTURE_DATE)),
    ("Fixture-Betrag", re.compile(_FIXTURE_AMOUNT, re.IGNORECASE)),
    ("Fixture-ID", re.compile(_FIXTURE_ID, re.IGNORECASE)),
    ("PostgreSQL-DBA-Marker", re.compile(_DBA_MARKER, re.IGNORECASE)),
)


def _normalize_sql(text: str) -> str:
    collapsed = re.sub(r"\s+", " ", text.casefold()).strip().rstrip(";")
    return re.sub(r"\s*([(),=<>+\-])\s*", r"\1", collapsed)


def _load_forbidden_sql(sql_dir: Path) -> list[str]:
    queries: list[str] = []
    for name in ("golden_sql.jsonl", "draft_cases.jsonl"):
        path = sql_dir / name
        if not path.is_file():
            raise ValueError(f"SQL-Referenzdatei fehlt: {path}")
        file_queries = [
            _normalize_sql(sql)
            for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip() and isinstance(sql := json.loads(line).get("sql"), str) and sql.strip()
        ]
        if not file_queries:
            raise ValueError(f"Keine Referenz-SQL-Abfragen in {path}")
        queries.extend(file_queries)
    return queries


def _check_text_clean(doc_id: str, haystack: str, forbidden_sql: Sequence[str]) -> None:
    for label, pattern in FORBIDDEN_PATTERNS:
        if match := pattern.search(haystack):
            raise ValueError(f"Anti-Leak-Verstoß ({label}) in {doc_id}: {match.group(0)!r}")
    normalized = _normalize_sql(haystack)
    if any(sql in normalized for sql in forbidden_sql):
        raise ValueError(f"Anti-Leak-Verstoß (Referenz-SQL) in {doc_id}")


def validate_no_leaks(docs: Sequence[dict[str, str]], *, sql_dir: Path | None = None) -> None:
    """Prüft Roh- und bereinigte Chunk-Texte sowie Quell-Allowlist fail-closed auf Leaks."""
    forbidden_sql = _load_forbidden_sql(sql_dir or DEFAULT_SQL_DIR)
    for index, doc in enumerate(docs):
        doc_id = doc.get("doc_id", f"#{index}")
        source_url = doc.get("source_url", "")
        if not source_url.startswith(APPROVED_SOURCE_PREFIXES):
            raise ValueError(f"Nicht freigegebene Quelle in {doc_id}: {source_url!r}")
        raw_haystack = "\n".join(doc.get(field, "") for field in ("doc_id", "source_url", "body"))
        _check_text_clean(doc_id, raw_haystack, forbidden_sql)
        cleaned_body = " ".join(chunks(doc.get("body", "")))
        _check_text_clean(doc_id, f"{doc_id}\n{source_url}\n{cleaned_body}", forbidden_sql)


def _load_docs(source: Path) -> list[dict[str, str]]:
    docs: list[dict[str, str]] = []
    seen_ids: set[str] = set()
    for line_no, raw in enumerate(source.read_text(encoding="utf-8").splitlines(), start=1):
        try:
            row = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Ungültiges JSON in {source}:{line_no}") from exc
        if not isinstance(row, dict):
            raise ValueError(f"JSON-Objekt erforderlich in {source}:{line_no}")
        cleaned: dict[str, str] = {}
        for field in REQUIRED_FIELDS:
            value = row.get(field)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"Pflichtfeld '{field}' fehlt oder leer in {source}:{line_no}")
            cleaned[field] = value.strip()
        if cleaned["doc_id"] in seen_ids:
            raise ValueError(f"Doppelte doc_id: {cleaned['doc_id']}")
        seen_ids.add(cleaned["doc_id"])
        docs.append(cleaned)
    if not docs:
        raise ValueError(f"Keine Dokumente in {source}")
    return docs


def build_corpus(
    source: Path, output: Path, *, manifest_path: Path | None = None
) -> dict[str, Any]:
    """Erzeugt deterministisches ZSTD-Parquet samt Manifest für HybridIndex."""
    docs = _load_docs(source)
    validate_no_leaks(docs)
    rows: list[tuple[str, str, str, str, str]] = []
    for doc in docs:
        parts = list(chunks(doc["body"]))
        if not parts:
            raise ValueError(f"Keine Chunks erzeugt für {doc['doc_id']}")
        rows.extend(
            (f"{doc['doc_id']}#c{i}", doc["doc_id"], doc["source_url"], doc["license"], part)
            for i, part in enumerate(parts)
        )
    output.parent.mkdir(parents=True, exist_ok=True)
    with duckdb.connect(config={"threads": 1}) as db:
        db.execute(
            "CREATE TABLE corpus(chunk_id VARCHAR PRIMARY KEY, doc_id VARCHAR, "
            "source_url VARCHAR, license VARCHAR, body VARCHAR)"
        )
        db.executemany("INSERT INTO corpus VALUES (?, ?, ?, ?, ?)", rows)
        db.table("corpus").order("chunk_id").write_parquet(str(output), compression="zstd")
    manifest_file = manifest_path or output.with_name("manifest.json")
    manifest_file.parent.mkdir(parents=True, exist_ok=True)
    manifest: dict[str, Any] = {
        "doc_count": len(docs),
        "chunk_count": len(rows),
        "sha256": digest(output),
        "source_sha256": digest(source),
        "licenses": sorted({doc["license"] for doc in docs}),
        "draft": True,
    }
    manifest_file.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=DEFAULT_SOURCE)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--manifest", type=Path)
    args = parser.parse_args(argv)
    print(json.dumps(build_corpus(args.source, args.output, manifest_path=args.manifest), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
