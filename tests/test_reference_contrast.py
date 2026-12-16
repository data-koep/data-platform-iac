"""Dieselbe Referenz-SQL auf zwei synthetischen Gold-Datenständen."""

import sys
from decimal import Decimal
from pathlib import Path

import duckdb

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from evals.sql import run_eval, score_answers  # noqa: E402 -- Repo-Wurzel

# Plausible Fehler, die auf mini.sql zufällig den richtigen Wert ergeben.
WRONG = {
    3: "SELECT SUM(gesamt) FROM fct_akten_stichtag WHERE stichtag='2026-02-05'",
    8: "SELECT SUM(ursprungsbetrag_eur) FROM fct_forderungen WHERE stichtag='2026-02-05'",
    9: "SELECT SUM(verzugszinsen_eur) FROM fct_forderungen WHERE stichtag='2026-02-05'",
    10: "SELECT COALESCE(SUM(betrag_eur),0) FROM fct_zahlungen "
    "WHERE stichtag='2026-02-05' AND buchungsdatum='2026-02-05'",
    17: "SELECT SUM(betrag_eur) FROM fct_zahlungen WHERE stichtag='2026-02-05' AND betrag_eur<0",
    18: "SELECT SUM(restbetrag_eur) - (SELECT SUM(restbetrag_eur) FROM fct_akten_stichtag "
    "WHERE stichtag='2026-02-05') FROM fct_akten_stichtag WHERE stichtag='2026-02-04'",
    20: "SELECT COUNT(*) FROM fct_akten_stichtag WHERE stichtag='2026-02-05'",
    30: "SELECT SUM(inkassoverguetung_eur + mahngebuehren_eur) FROM fct_forderungen "
    "WHERE stichtag='2026-02-05'",
}

# Unveränderte Fälle behalten ihren Mini-Sollwert.
CHANGED = {
    1: "2",
    3: "100.00",
    5: "206.00",
    8: "100.00",
    9: "0.00",
    10: "106.00",
    13: "4",
    17: "-44.00",
    18: "-56.00",
    21: "4",
    30: "0.00",
}


def test_reference_contrast(tmp_path: Path) -> None:
    db = tmp_path / "gold.duckdb"
    run_eval.build_mini(db)
    cases = {c["id"]: c for c in score_answers.cases() if "sql" in c}
    assert len(cases) == 24
    for key, wrong in WRONG.items():
        assert run_eval.scalar(db, wrong) == Decimal(cases[key]["expected"]), key

    with duckdb.connect(str(db)) as conn:
        conn.execute((run_eval.ROOT / "contrast.sql").read_text())

    for key, case in cases.items():
        expected = Decimal(CHANGED.get(key, case["expected"]))
        assert run_eval.scalar(db, case["sql"]) == expected, key
        if key in WRONG:
            assert run_eval.scalar(db, WRONG[key]) != expected, key
