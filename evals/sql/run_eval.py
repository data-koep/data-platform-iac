"""Execution-Match auf Mini-Gold oder gegen Referenz-SQL auf einem dbt-Build."""

import argparse
import http.client
import json
import sys
import tempfile
from decimal import Decimal
from pathlib import Path

import duckdb

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from stacks.rag.router import translate
from stacks.rag.sql_gate import GOLD, execute_readonly_duckdb, validate_readonly_sql

ROOT = Path(__file__).resolve().parent
CANDIDATE_ERRORS = (ValueError, duckdb.Error)


def build_mini(db: Path) -> None:
    if db.exists():
        raise FileExistsError(db)
    with duckdb.connect(str(db)) as conn:
        conn.execute((ROOT / "mini.sql").read_text())


def generate(question: str, model: str) -> str:
    # Nur die Spaltendefinitionen und die synthetische Frage gehen an das lokale Modell.
    definitions = [s for s in (ROOT / "mini.sql").read_text().split(";") if "CREATE TABLE" in s]
    prompt = (
        "Return only one DuckDB SELECT with a single exact numeric result. No markdown. "
        "Use fct_akten_stichtag for the first or last snapshot date.\n" + ";".join(definitions)
    )
    payload = json.dumps(
        {
            "model": model,
            "temperature": 0,
            "messages": [
                {"role": "system", "content": prompt},
                {"role": "user", "content": question},
            ],
        }
    )
    client = http.client.HTTPConnection("127.0.0.1", 1234, timeout=90)
    try:
        client.request(
            "POST", "/v1/chat/completions", payload, {"Content-Type": "application/json"}
        )
        response = client.getresponse()
        if response.status != 200:
            raise RuntimeError(f"Lokales Modell meldet HTTP {response.status}")
        return str(json.load(response)["choices"][0]["message"]["content"])
    finally:
        client.close()


def scalar(db: Path, sql: str) -> Decimal:
    rows = execute_readonly_duckdb(db, sql).rows
    if len(rows) != 1 or len(rows[0]) != 1:
        raise ValueError("Ein Skalar erforderlich")
    value = rows[0][0]
    if isinstance(value, bool) or not isinstance(value, (int, Decimal)):
        raise ValueError("Ein exakter numerischer Wert erforderlich")
    return Decimal(value)


def evaluate(db: Path, *, mini: bool, model: str | None = None) -> dict[str, object]:
    blocked = (ROOT / "blocked.txt").read_text().splitlines()
    rejected = 0
    for sql in blocked:
        try:
            validate_readonly_sql(sql, allowed_tables=GOLD)
        except ValueError:
            rejected += 1
    cases = [json.loads(line) for line in (ROOT / "golden_sql.jsonl").read_text().splitlines()]
    failures = []
    for i, case in enumerate(cases, 1):
        reference = scalar(db, case["sql"])
        if mini and reference != Decimal(case["expected"]):
            raise ValueError(f"Referenz {i} widerspricht der Fixture")
        question = case["question"]
        candidate = generate(question, model) if model else translate(question)
        try:
            if not candidate or scalar(db, candidate) != reference:
                failures.append(i)
        except CANDIDATE_ERRORS:
            failures.append(i)
    return dict(
        generator=model or "rules",
        scope="mini" if mini else "db",
        sql_eval=f"{len(cases) - len(failures)}/{len(cases)}",
        gate_blocks=f"{rejected}/{len(blocked)}",
        failures=failures,
        passed=len(cases) == 15 and not failures and rejected == len(blocked) > 0,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", type=Path)
    parser.add_argument("--model", help="Lokales OpenAI-kompatibles Modell auf Port 1234")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        path = args.db or Path(tmp) / "gold.duckdb"
        if not args.db:
            build_mini(path)
        result = evaluate(path, mini=not args.db, model=args.model)
    print(json.dumps(result))
    if args.out:
        args.out.write_text(json.dumps(result, indent=2) + "\n")
    sys.exit(0 if result["passed"] else 1)
