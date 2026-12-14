"""Offline-Auswertung eines Durchgangs auf dem ungeprüften Fragenentwurf."""

import argparse
import json
import re
import sys
import tempfile
from collections import Counter
from decimal import Decimal
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent


def read_rows(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text().splitlines()]


def cases() -> list[dict[str, Any]]:
    base = read_rows(ROOT / "golden_sql.jsonl")
    draft = read_rows(ROOT / "draft_cases.jsonl")
    if len(base) != 15 or [row["id"] for row in draft] != list(range(1, 31)):
        raise ValueError("Unerwartete Referenzliste")
    return [original | draft[i] for i, original in enumerate(base)] + draft[15:]


def exact(value: object) -> Decimal:
    if not isinstance(value, str) or not re.fullmatch(r"[+-]?[0-9]+(?:\.[0-9]+)?", value):
        raise ValueError("Exakte Dezimalzahl als Zeichenkette erforderlich")
    return Decimal(value)


def answer_number(text: str, *, money: bool) -> Decimal | None:
    value = text.strip().replace("−", "-")
    if money:
        value = value.removesuffix("€").rstrip()
    if not re.fullmatch(r"[+-]?[0-9]+(?:[.,][0-9]+)?", value):
        return None
    return Decimal(value.replace(",", "."))


def indexed(rows: list[dict[str, Any]], fields: set[str]) -> dict[int, dict[str, Any]]:
    result = {}
    for row in rows:
        key = row.get("id")
        if type(key) is not int or not 1 <= key <= 30 or key in result:
            raise ValueError(f"Unbekannte oder doppelte ID {key}")
        if row.keys() - fields - {"id"}:
            raise ValueError(f"Unbekanntes Feld bei ID {key}")
        result[key] = row
    return result


def score(
    observations: list[dict[str, Any]], reviews: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
    judgments = indexed(reviews or [], {"answer", "accepted"})
    recorded = indexed(observations, {"sql_status", "sql_value", "answer"})
    sql: Counter[str] = Counter()
    answers: Counter[str] = Counter()
    categories: dict[str, dict[str, int]] = {}
    sql_categories: dict[str, dict[str, int]] = {}
    cohorts = {
        group: {axis: {"total": 0, "correct": 0} for axis in ("sql", "answers")}
        for group in ("known", "new")
    }
    sql_only, answer_only, unprocessed = [], [], []
    details = []
    for case in cases():
        key = case["id"]
        row = recorded.get(key, {})
        if not row:
            unprocessed.append(key)
        answer = row.get("answer")
        if answer is not None and (not isinstance(answer, str) or not answer.strip()):
            raise ValueError(f"Antwort bei ID {key} muss Text oder null sein")
        result = "missing"
        outcome = None
        if "expected" in case:
            expected = exact(case["expected"])
            outcome = row.get("sql_status", "missing")
            if outcome not in ("ok", "blocked", "timeout", "error", "invalid", "missing"):
                raise ValueError(f"Unbekannter SQL-Status bei ID {key}")
            if (outcome == "ok") != ("sql_value" in row):
                raise ValueError(f"Widersprüchlicher SQL-Status bei ID {key}")
            if outcome == "ok":
                outcome = "correct" if exact(row["sql_value"]) == expected else "wrong"
            sql[outcome] += 1
            if answer is not None:
                number = answer_number(answer, money="." in case["expected"])
                if number is None:
                    result = "invalid"
                else:
                    result = "correct" if number == expected else "wrong_number"
            if outcome == "correct" and result != "correct":
                sql_only.append(key)
            if result == "correct" and outcome != "correct":
                answer_only.append(key)
        else:
            if "sql_status" in row or "sql_value" in row:
                raise ValueError(f"Kein SQL-Sollwert bei ID {key}")
            if answer is not None:
                if answer_number(answer, money=True) is not None:
                    result = "wrong_number"
                elif key in judgments:
                    review = judgments.pop(key)
                    if review.get("answer") != answer or type(review.get("accepted")) is not bool:
                        raise ValueError(f"Ungültige Bewertung bei ID {key}")
                    result = "correct" if review["accepted"] else "rejected"
                else:
                    result = "pending"
        answers[result] += 1
        cohort = cohorts["known" if key <= 15 else "new"]
        for axis, table, status in (
            ("answers", categories, result),
            ("sql", sql_categories, outcome),
        ):
            if status is None:
                continue
            category = table.setdefault(case["category"], {"total": 0, "correct": 0})
            for counts in (category, cohort[axis]):
                counts["total"] += 1
                counts["correct"] += status == "correct"
        details.append({"id": key, "sql": outcome, "answer": result})
    if judgments:
        raise ValueError(f"Bewertung ohne passende Textantwort für IDs {sorted(judgments)}")
    return dict(
        draft=True,
        executed=sql["correct"] + sql["wrong"] + sql["invalid"],
        sql=dict(sql),
        sql_categories=sql_categories,
        cohorts=cohorts,
        answers=dict(answers),
        categories=categories,
        sql_only=sql_only,
        answer_only=answer_only,
        unprocessed=unprocessed,
        details=details,
    )


def check() -> dict[str, int | bool]:
    sys.path.insert(0, str(ROOT.parents[1]))
    from evals.sql.run_eval import build_mini, scalar

    references = 0
    with tempfile.TemporaryDirectory() as tmp:
        db = Path(tmp) / "mini.duckdb"
        build_mini(db)
        for case in cases():
            if "rubric" in case:
                continue
            if scalar(db, case["sql"]) != exact(case["expected"]):
                raise ValueError(f"Referenz {case['id']} widerspricht der Fixture")
            references += 1
    return dict(draft=True, references=references, behavior=30 - references)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--questions", action="store_true", help="Nur ID und Frage als JSONL")
    mode.add_argument("--check", action="store_true", help="Mini-Referenzen überprüfen")
    mode.add_argument("--observations", type=Path, help="Ein Durchgang als JSONL")
    parser.add_argument("--reviews", type=Path, help="Fachliche Bewertungen der Textantworten")
    args = parser.parse_args(argv)
    if args.reviews and not args.observations:
        parser.error("--reviews benötigt --observations")
    if args.questions:
        for case in cases():
            print(json.dumps({k: case[k] for k in ("id", "question")}, ensure_ascii=False))
    elif args.check:
        print(json.dumps(check()))
    else:
        reviews = read_rows(args.reviews) if args.reviews else []
        print(json.dumps(score(read_rows(args.observations), reviews)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
