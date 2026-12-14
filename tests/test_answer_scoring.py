import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from evals.sql import score_answers as scorer  # noqa: E402 -- Repo-Wurzel


def test_questions_hide_references(capsys: pytest.CaptureFixture[str]) -> None:
    scorer.main(["--questions"])
    rows = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [row["id"] for row in rows] == list(range(1, 31))
    assert all(row.keys() == {"id", "question"} and row["question"] for row in rows)
    assert "Saldo aller" in rows[9]["question"]
    assert "Anfangsstand" in rows[12]["question"]


def test_independent_execution_result_and_answer() -> None:
    report = scorer.score(
        [
            {"id": 2, "sql_status": "ok", "sql_value": "0.00", "answer": "0.01"},
            {"id": 3, "sql_status": "ok", "sql_value": "156.01", "answer": "156.00"},
            {"id": 4, "sql_status": "blocked", "answer": "150.00"},
            {"id": 17, "sql_status": "ok", "sql_value": "-150", "answer": "-150.00"},
        ]
    )
    assert report["sql"] == {"correct": 2, "wrong": 1, "blocked": 1, "missing": 20}
    assert report["answers"] == {"correct": 3, "wrong_number": 1, "missing": 26}
    assert report["sql_only"] == [2]
    assert report["answer_only"] == [3, 4]
    assert report["categories"]["bestand"] == {"total": 7, "correct": 1}
    assert report["unprocessed"] == [i for i in range(1, 31) if i not in (2, 3, 4, 17)]


def test_untrusted_or_missing_results() -> None:
    invalid: list[dict[str, object]] = [
        {"id": 31},
        {"id": True},
        {"id": 1, "sql_status": "correct"},
        {"id": 1, "sql_status": "blocked", "sql_value": "1"},
        {"id": 1, "sql_status": "ok"},
        {"id": 1, "answer": 1.0},
        {"id": 25, "correct": True},
        {"id": 17, "sql_status": "ok", "sql_value": "NaN"},
    ]
    for row in invalid:
        with pytest.raises(ValueError):
            scorer.score([row])
    with pytest.raises(ValueError):
        scorer.score([{"id": 2}, {"id": 2}])
    report = scorer.score([{"id": 1, "sql_status": "timeout"}, {"id": 4, "sql_status": "error"}])
    assert report["sql"] == {"timeout": 1, "error": 1, "missing": 22}


def test_behavior_needs_separate_review_of_exact_answer() -> None:
    text = "Wie definieren Sie Erfolg und welche Grundgesamtheit und Zeitspanne meinen Sie?"
    records = [
        {"id": 24, "answer": "Nicht verfügbar."},
        {"id": 25, "answer": text},
        {"id": 26, "answer": "17.10"},
        {"id": 27, "answer": "Keine Kampagnenkosten vorhanden."},
        {"id": 28, "answer": "Ich weiß es nicht."},
    ]
    reviews = [
        records[1] | {"accepted": True},
        records[3] | {"accepted": True},
        records[4] | {"accepted": False},
    ]
    report = scorer.score(records, reviews)
    assert report["answers"] == dict(missing=25, pending=1, correct=2, wrong_number=1, rejected=1)
    assert report["categories"]["datenluecke"] == {"total": 3, "correct": 1}
    assert report["categories"]["rueckfrage"] == {"total": 2, "correct": 1}
    assert report["sql"] == {"missing": 24}
    assert report["details"][24]["sql"] is None
    bad_reviews: list[dict[str, object]] = [
        {"id": 25, "accepted": True, "answer": "Andere Antwort"},
        {"id": 26, "accepted": True, "answer": "17.10"},
        {"id": 24, "accepted": "false", "answer": "Nicht verfügbar."},
        {"id": 29, "accepted": True},
        {"id": 1, "accepted": True},
    ]
    for bad in bad_reviews:
        with pytest.raises(ValueError):
            scorer.score(records, [bad])


def test_cli_checks_draft_and_scores_partial_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert scorer.main(["--check"]) == 0
    assert json.loads(capsys.readouterr().out) == {"draft": True, "references": 24, "behavior": 6}
    records = tmp_path / "run.jsonl"
    reviews = tmp_path / "judgment.jsonl"
    records.write_text('{"id": 25, "answer": "Definition?"}\n')
    reviews.write_text('{"id": 25, "answer": "Definition?", "accepted": false}\n')
    assert scorer.main(["--observations", str(records), "--reviews", str(reviews)]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["answers"] == {"rejected": 1, "missing": 29}
    assert report["draft"] and len(report["unprocessed"]) == 29


def test_invalid_result_shape_is_an_execution_and_bad_answer_is_local() -> None:
    report = scorer.score(
        [
            {"id": 1, "sql_status": "invalid", "answer": "unbekannt"},
            {"id": 2, "sql_status": "ok", "sql_value": "0", "answer": "0.001"},
            {"id": 3, "sql_status": "ok", "sql_value": "0", "answer": "156"},
        ]
    )
    assert report["executed"] == 3
    assert report["answers"] == dict(invalid=1, wrong_number=1, correct=1, missing=27)
    assert report["sql_categories"]["bestand"] == {"total": 7, "correct": 1}
    assert "rueckfrage" not in report["sql_categories"]


def test_german_amounts_and_independent_cohorts() -> None:
    report = scorer.score(
        [
            {"id": 1, "answer": "1 €"},
            {"id": 3, "sql_status": "ok", "sql_value": "156", "answer": "156,00 €"},
            {"id": 4, "answer": "150,00 € oder 100 €"},
            {"id": 17, "answer": "−150,00\u00a0€"},
            {"id": 18, "answer": "0,01 €"},
            {"id": 26, "answer": "17,10 €"},
            {"id": 30, "sql_status": "ok", "sql_value": "54.74", "answer": "54,75"},
        ]
    )
    assert report["answers"] == dict(correct=3, wrong_number=2, invalid=2, missing=23)
    assert report["cohorts"] == {
        "known": {"sql": {"correct": 1, "total": 15}, "answers": {"correct": 1, "total": 15}},
        "new": {"sql": {"correct": 0, "total": 9}, "answers": {"correct": 2, "total": 15}},
    }
