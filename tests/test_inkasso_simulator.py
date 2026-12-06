"""Unabhaengige Golden-Tests fuer den Inkasso-Makro-Simulator (Issue #3, PR 2).

Alle erwarteten Werte sind von Hand aus Gesetz (BGB), historischen Referenzdaten
(Destatis VPI, Bundesbank-Basiszinssatz) und dem Schnittstellenvertrag hergeleitet,
NICHT aus der Implementierung abgelesen. Die Herleitung steht jeweils im Kommentar.

- Nicht markierte Tests: reine Domain-/Kalender-Logik (DB-frei).
- `pg_integration`: echte PostgreSQL-18-Instanz (gleiche `PG_TEST_*`-Konvention wie
  `tests/test_inkasso_pg_integration.py`), CLI als frischer Subprozess je Aufruf.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import time
from collections.abc import Iterator, Mapping
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Final, Literal, LiteralString

import psycopg
import pytest
from psycopg import sql

from dq_check import run_dq_checks
from simulator.cli import main as cli_main
from simulator.domain import (
    CENT,
    RLS_FEE_EUR,
    TILGUNGS_REIHENFOLGE,
    DebtorAddressHistory,
    DebtorAddressRecord,
    ForderungLedger,
    TilgungsBuchung,
    allocate_payment_367,
    compute_inkassoverguetung,
    compute_verjaehrung_datum,
    compute_verzugszinsen,
    default_interest_rate_pct,
    reverse_payment_rls,
)
from simulator.engine import PROFILES, SIMULATOR_ADVISORY_LOCK_KEY
from simulator.macro_calendar import (
    BASISZINSSATZ_SCHEDULE,
    VPI_DE_2020_BASE,
    MacroMultipliers,
    get_basiszinssatz_pct,
    get_macro_multipliers,
    get_vpi,
    vpi_index_factor,
)

SchuldnerTyp = Literal["privatperson", "gewerbe"]
Tilgungsart = Literal["inkassoverguetung", "mahngebuehren", "verzugszinsen", "hauptforderung"]

REPO_ROOT: Final = Path(__file__).resolve().parent.parent
STACK_DIR: Final = REPO_ROOT / "stacks" / "inkasso"
SQL_DIR: Final = STACK_DIR / "sql"
DQ_SCRIPT: Final = STACK_DIR / "dq_check.py"

D = Decimal
ZERO: Final = Decimal("0.00")
ONE: Final = Decimal("1.00")


def _tb(forderung_id: int, tilgungsart: Tilgungsart, betrag: str) -> TilgungsBuchung:
    return TilgungsBuchung(forderung_id=forderung_id, tilgungsart=tilgungsart, betrag_eur=D(betrag))


def _assert_cent_exact(buchungen: list[TilgungsBuchung]) -> None:
    for buchung in buchungen:
        assert buchung.betrag_eur == buchung.betrag_eur.quantize(CENT), buchung


# =====================================================================================
# 1. § 367 Abs. 1 BGB: Kosten -> Zinsen -> Hauptforderung (+ Ruecklastschrift)
# =====================================================================================


def test_tilgungs_constants_match_contract() -> None:
    # § 367 Abs. 1 BGB: Kosten -> Zinsen -> Hauptleistung; Binnenreihenfolge der Kosten
    # (inkassoverguetung vor mahngebuehren) ist dokumentierte synthetische Modellannahme.
    assert TILGUNGS_REIHENFOLGE == (
        "inkassoverguetung",
        "mahngebuehren",
        "verzugszinsen",
        "hauptforderung",
    )
    assert D("0.01") == CENT
    assert D("6.00") == RLS_FEE_EUR


def test_golden_367_payment_rls_and_nachzahlung_cent_exact() -> None:
    ledger = ForderungLedger(
        forderung_id=1,
        ursprungsbetrag_eur=D("200.00"),
        inkassoverguetung_eur=D("49.00"),
        mahngebuehren_eur=D("10.00"),
        verzugszinsen_eur=D("12.34"),
    )
    # Gesamt = 200.00 + 49.00 + 10.00 + 12.34 = 271.34
    assert ledger.gesamtforderung_eur == D("271.34")
    assert ledger.getilgt_gesamt_eur == ZERO
    assert ledger.restbetrag_eur == D("271.34")
    assert ledger.forderungsstatus == "offen"

    # --- Zahlung 1: 100.00 ---------------------------------------------------------
    # 100.00 - 49.00 (Inkasso) = 51.00; - 10.00 (Mahn) = 41.00; - 12.34 (Zins) = 28.66 -> HF
    zahlung_1 = allocate_payment_367([ledger], D("100.00"))
    assert zahlung_1 == [
        _tb(1, "inkassoverguetung", "49.00"),
        _tb(1, "mahngebuehren", "10.00"),
        _tb(1, "verzugszinsen", "12.34"),
        _tb(1, "hauptforderung", "28.66"),
    ]
    _assert_cent_exact(zahlung_1)
    assert sum((b.betrag_eur for b in zahlung_1), ZERO) == D("100.00")
    # Rest = 271.34 - 100.00 = 171.34 (davon offene HF 200.00 - 28.66 = 171.34)
    assert ledger.getilgt_gesamt_eur == D("100.00")
    assert ledger.restbetrag_eur == D("171.34")
    assert ledger.offen_inkassoverguetung_eur == ZERO
    assert ledger.offen_mahngebuehren_eur == ZERO
    assert ledger.offen_verzugszinsen_eur == ZERO
    assert ledger.offen_hauptforderung_eur == D("171.34")
    assert ledger.forderungsstatus == "teilbezahlt"

    # --- SEPA-Ruecklastschrift auf Zahlung 1 (Gebuehr 6.00) ------------------------
    # Exakte Spiegelung auf den ORIGINALEN tilgungsarten (nie 'korrektur'), Vorzeichen negativ.
    rls = reverse_payment_rls([ledger], zahlung_1, rls_fee_eur=D("6.00"))
    assert rls == [
        _tb(1, "inkassoverguetung", "-49.00"),
        _tb(1, "mahngebuehren", "-10.00"),
        _tb(1, "verzugszinsen", "-12.34"),
        _tb(1, "hauptforderung", "-28.66"),
    ]
    assert all(str(b.tilgungsart) != "korrektur" for b in rls)
    _assert_cent_exact(rls)
    assert sum((b.betrag_eur for b in rls), ZERO) == D("-100.00")
    # Mahngebuehren 10.00 + 6.00 RLS-Gebuehr = 16.00; getilgt 100.00 - 100.00 = 0.00
    # Rest = 200.00 + 49.00 + 16.00 + 12.34 - 0.00 = 277.34
    assert ledger.mahngebuehren_eur == D("16.00")
    assert ledger.getilgt_gesamt_eur == ZERO
    assert ledger.gesamtforderung_eur == D("277.34")
    assert ledger.restbetrag_eur == D("277.34")
    assert ledger.forderungsstatus == "offen"

    # --- Nachzahlung: 120.00 --------------------------------------------------------
    # 120.00 - 49.00 = 71.00; - 16.00 = 55.00; - 12.34 = 42.66 -> HF
    nachzahlung = allocate_payment_367([ledger], D("120.00"))
    assert nachzahlung == [
        _tb(1, "inkassoverguetung", "49.00"),
        _tb(1, "mahngebuehren", "16.00"),
        _tb(1, "verzugszinsen", "12.34"),
        _tb(1, "hauptforderung", "42.66"),
    ]
    # Rest = 277.34 - 120.00 = 157.34 (= offene HF 200.00 - 42.66)
    assert ledger.restbetrag_eur == D("157.34")
    assert ledger.offen_hauptforderung_eur == D("157.34")
    assert ledger.forderungsstatus == "teilbezahlt"

    # --- Schlusszahlung: 157.34 -> nur noch Hauptforderung offen ---------------------
    schluss = allocate_payment_367([ledger], D("157.34"))
    assert schluss == [_tb(1, "hauptforderung", "157.34")]
    assert ledger.restbetrag_eur == ZERO
    # getilgt netto = 100.00 - 100.00 + 120.00 + 157.34 = 277.34 = gesamt
    assert ledger.getilgt_gesamt_eur == D("277.34")
    assert ledger.getilgt_inkassoverguetung_eur == D("49.00")
    assert ledger.getilgt_mahngebuehren_eur == D("16.00")
    assert ledger.getilgt_verzugszinsen_eur == D("12.34")
    assert ledger.getilgt_hauptforderung_eur == D("200.00")
    assert ledger.forderungsstatus == "beglichen"


def test_367_multi_claim_allocation_in_sequence_order_and_rls_fee_on_first_claim() -> None:
    # Reihenfolge zwischen mehreren Forderungen (§ 366 Abs. 2 BGB) bestimmt der Aufrufer
    # ueber die Sequenz; stornierte/ausgebuchte Forderungen werden uebersprungen.
    storniert = ForderungLedger(
        forderung_id=9, ursprungsbetrag_eur=D("500.00"), forderungsstatus="storniert"
    )
    ausgebucht = ForderungLedger(
        forderung_id=8, ursprungsbetrag_eur=D("400.00"), forderungsstatus="ausgebucht"
    )
    f1 = ForderungLedger(
        forderung_id=1, ursprungsbetrag_eur=D("100.00"), mahngebuehren_eur=D("10.00")
    )
    f2 = ForderungLedger(
        forderung_id=2, ursprungsbetrag_eur=D("50.00"), verzugszinsen_eur=D("5.00")
    )

    # 130.00: F1 Mahn 10.00 + HF 100.00 = 110.00 -> Rest 20.00: F2 Zins 5.00 + HF 15.00
    buchungen = allocate_payment_367([storniert, ausgebucht, f1, f2], D("130.00"))
    assert buchungen == [
        _tb(1, "mahngebuehren", "10.00"),
        _tb(1, "hauptforderung", "100.00"),
        _tb(2, "verzugszinsen", "5.00"),
        _tb(2, "hauptforderung", "15.00"),
    ]
    assert storniert.getilgt_gesamt_eur == ZERO
    assert storniert.forderungsstatus == "storniert"
    assert ausgebucht.getilgt_gesamt_eur == ZERO
    assert ausgebucht.forderungsstatus == "ausgebucht"
    assert f1.restbetrag_eur == ZERO
    assert f1.forderungsstatus == "beglichen"
    # F2: 55.00 - 20.00 = 35.00
    assert f2.restbetrag_eur == D("35.00")
    assert f2.forderungsstatus == "teilbezahlt"

    # RLS ohne expliziten Gebuehren-Parameter -> Default RLS_FEE_EUR (6.00) nur auf F1
    rls = reverse_payment_rls([f1, f2], buchungen)
    assert rls == [
        _tb(1, "mahngebuehren", "-10.00"),
        _tb(1, "hauptforderung", "-100.00"),
        _tb(2, "verzugszinsen", "-5.00"),
        _tb(2, "hauptforderung", "-15.00"),
    ]
    # F1: 100.00 + (10.00 + 6.00) = 116.00 offen; F2 unveraendert 55.00 offen
    assert f1.mahngebuehren_eur == D("16.00")
    assert f1.restbetrag_eur == D("116.00")
    assert f1.forderungsstatus == "offen"
    assert f2.mahngebuehren_eur == ZERO
    assert f2.restbetrag_eur == D("55.00")
    assert f2.forderungsstatus == "offen"


def test_367_overpayment_is_capped_at_total_open_amount() -> None:
    ledger = ForderungLedger(
        forderung_id=1,
        ursprungsbetrag_eur=D("200.00"),
        inkassoverguetung_eur=D("49.00"),
        mahngebuehren_eur=D("10.00"),
        verzugszinsen_eur=D("12.34"),
    )
    # 300.00 > 271.34 offen -> es werden exakt 271.34 zugeordnet, nie mehr
    buchungen = allocate_payment_367([ledger], D("300.00"))
    assert sum((b.betrag_eur for b in buchungen), ZERO) == D("271.34")
    assert buchungen[-1] == _tb(1, "hauptforderung", "200.00")
    assert ledger.restbetrag_eur == ZERO
    assert ledger.forderungsstatus == "beglichen"
    # Weitere Zahlung auf eine beglichene Forderung ordnet nichts zu
    assert allocate_payment_367([ledger], D("5.00")) == []
    assert ledger.getilgt_gesamt_eur == D("271.34")


@pytest.mark.parametrize("betrag", [D("0.00"), D("0"), D("-0.01"), D("-100.00")])
def test_367_rejects_zero_or_negative_payment(betrag: Decimal) -> None:
    ledger = ForderungLedger(forderung_id=1, ursprungsbetrag_eur=D("100.00"))
    with pytest.raises(ValueError):
        allocate_payment_367([ledger], betrag)
    assert ledger.getilgt_gesamt_eur == ZERO
    assert ledger.forderungsstatus == "offen"


def test_rls_rejects_reversal_of_never_allocated_amount_negative() -> None:
    ledger = ForderungLedger(forderung_id=1, ursprungsbetrag_eur=D("100.00"))
    # Unterlauf: Gegenbuchung ohne vorherige Tilgung waere ein negativer getilgt-Saldo
    with pytest.raises(ValueError):
        reverse_payment_rls([ledger], [_tb(1, "hauptforderung", "10.00")])


def test_inkassoverguetung_is_positive_cent_quantized_and_monotonic() -> None:
    # Vereinfachte RVG-Staffel ist synthetische Modellannahme -> nur Struktur-Invarianten.
    betraege = [D(x) for x in ("10.00", "50.00", "200.00", "500.00", "1000.00", "5000.00")]
    verguetungen = [compute_inkassoverguetung(b) for b in betraege]
    for verguetung in verguetungen:
        assert verguetung > ZERO
        assert verguetung == verguetung.quantize(CENT)
    assert verguetungen == sorted(verguetungen)


# =====================================================================================
# 2. § 288 BGB i. V. m. § 247 BGB: Verzugszins-Stichtage & act/365
# =====================================================================================

# (Stichtag, Schuldnertyp, Basiszinssatz laut Bundesbank/DUeG, erwarteter Verzugszins p. a.)
INTEREST_GOLDEN: Final[list[tuple[date, SchuldnerTyp, Decimal]]] = [
    # § 288 Abs. 1 BGB a. F. (bis 30.04.2000): fester Satz 4 %, unabhaengig vom Diskontsatz
    (date(1996, 1, 1), "privatperson", D("4.00")),
    (date(1999, 12, 31), "privatperson", D("4.00")),
    (date(1999, 12, 31), "gewerbe", D("4.00")),
    (date(2000, 4, 30), "privatperson", D("4.00")),
    (date(2000, 4, 30), "gewerbe", D("4.00")),
    # Gesetz zur Beschleunigung faelliger Zahlungen (ab 01.05.2000): DUeG-Basis 3.42 + 5 = 8.42
    (date(2000, 5, 1), "privatperson", D("8.42")),
    (date(2000, 5, 1), "gewerbe", D("8.42")),
    # 01.09.2001: Basis 3.62 -> 8.62 (Gewerbe vor SchRModG ebenfalls nur +5)
    (date(2001, 12, 31), "privatperson", D("8.62")),
    (date(2001, 12, 31), "gewerbe", D("8.62")),
    # SchRModG ab 01.01.2002: § 247 BGB Basis 2.57; Verbraucher +5 = 7.57, Gewerbe +8 = 10.57
    (date(2002, 1, 1), "privatperson", D("7.57")),
    (date(2002, 1, 1), "gewerbe", D("10.57")),
    # Zahlungsverzugsgesetz 2014: +9 erst ab 29.07.2014 (Basis -0.73)
    (date(2014, 7, 28), "gewerbe", D("7.27")),  # -0.73 + 8.00
    (date(2014, 7, 29), "gewerbe", D("8.27")),  # -0.73 + 9.00
    (date(2014, 7, 28), "privatperson", D("4.27")),  # -0.73 + 5.00
    (date(2014, 7, 29), "privatperson", D("4.27")),
    # Negativzins-Plateau 01.07.2016 - 31.12.2022: Basis -0.88
    (date(2016, 7, 1), "privatperson", D("4.12")),
    (date(2016, 7, 1), "gewerbe", D("8.12")),
    (date(2019, 6, 15), "privatperson", D("4.12")),
    (date(2022, 12, 31), "privatperson", D("4.12")),
    (date(2022, 12, 31), "gewerbe", D("8.12")),
    # Zinswende: 01.01.2023 Basis 1.62, 01.07.2023 Basis 3.12
    (date(2023, 1, 1), "privatperson", D("6.62")),
    (date(2023, 7, 1), "gewerbe", D("12.12")),
    # 01.01.2024: Basis 3.62
    (date(2024, 1, 1), "privatperson", D("8.62")),
    (date(2024, 1, 1), "gewerbe", D("12.62")),
    # 01.07.2025: Basis 1.27
    (date(2025, 7, 1), "privatperson", D("6.27")),
    (date(2025, 7, 1), "gewerbe", D("10.27")),
]


@pytest.mark.parametrize(("as_of", "schuldner_typ", "expected"), INTEREST_GOLDEN)
def test_default_interest_rate_on_statutory_boundaries(
    as_of: date, schuldner_typ: SchuldnerTyp, expected: Decimal
) -> None:
    assert default_interest_rate_pct(as_of, schuldner_typ) == expected


def test_verzugszinsen_gewerbe_across_2014_07_29_regime_boundary() -> None:
    # [2014-07-01, 2014-07-29): 28 Tage zu 7.27 %; [2014-07-29, 2014-08-01): 3 Tage zu 8.27 %
    # 1000 * 7.27 % * 28/365 = 2035.6 / 365 = 5.576986...
    # 1000 * 8.27 % *  3/365 =  248.1 / 365 = 0.679726...
    # Summe = 2283.7 / 365 = 6.256712... -> ROUND_HALF_UP 6.26
    result = compute_verzugszinsen(D("1000.00"), date(2014, 7, 1), date(2014, 8, 1), "gewerbe")
    assert result == D("6.26")


def test_verzugszinsen_privatperson_across_2024_basiszins_change() -> None:
    # [2023-12-15, 2024-01-01): 17 Tage zu 8.12 % (Basis 3.12 + 5)
    # [2024-01-01, 2024-01-15): 14 Tage zu 8.62 % (Basis 3.62 + 5)
    # 1000 * (8.12 % * 17 + 8.62 % * 14) / 365 = (1380.4 + 1206.8) / 365 = 7.088219... -> 7.09
    result = compute_verzugszinsen(
        D("1000.00"), date(2023, 12, 15), date(2024, 1, 15), "privatperson"
    )
    assert result == D("7.09")


def test_verzugszinsen_privatperson_across_2000_05_01_statutory_change() -> None:
    # [2000-04-20, 2000-05-01): 11 Tage zu 4.00 % (§ 288 a. F.)
    # [2000-05-01, 2000-05-10):  9 Tage zu 8.42 % (DUeG-Basis 3.42 + 5)
    # 1000 * (4.00 % * 11 + 8.42 % * 9) / 365 = (440.0 + 757.8) / 365 = 3.281643... -> 3.28
    result = compute_verzugszinsen(
        D("1000.00"), date(2000, 4, 20), date(2000, 5, 10), "privatperson"
    )
    assert result == D("3.28")


def test_verzugszinsen_gewerbe_across_2002_schuldrechtsreform() -> None:
    # [2001-12-20, 2002-01-01): 12 Tage zu 8.62 % (Basis 3.62 + 5, alter Gewerbesatz)
    # [2002-01-01, 2002-01-10):  9 Tage zu 10.57 % (Basis 2.57 + 8)
    # 1000 * (8.62 % * 12 + 10.57 % * 9) / 365 = (1034.4 + 951.3) / 365 = 5.440273... -> 5.44
    result = compute_verzugszinsen(D("1000.00"), date(2001, 12, 20), date(2002, 1, 10), "gewerbe")
    assert result == D("5.44")


def test_verzugszinsen_pre_2000_fixed_rate_ignores_1999_basiszins_changes() -> None:
    # 1999 aendert sich der DUeG-Basiszins (01.01. 2.50, 01.05. 1.95), § 288 a. F. bleibt 4 %:
    # [1999-01-01, 2000-01-01) = 365 Tage -> 1000 * 4 % * 365/365 = 40.00
    result = compute_verzugszinsen(D("1000.00"), date(1999, 1, 1), date(2000, 1, 1), "privatperson")
    assert result == D("40.00")


def test_verzugszinsen_rounds_half_up_not_half_even() -> None:
    # 2017 = 365 Tage, Satz 4.12 % (Basis -0.88 + 5): 1287.50 * 0.0412 = 53.0450 exakt
    # ROUND_HALF_UP -> 53.05 (ROUND_HALF_EVEN/Bankers Rounding ergaebe 53.04)
    result = compute_verzugszinsen(D("1287.50"), date(2017, 1, 1), date(2018, 1, 1), "privatperson")
    assert result == D("53.05")


def test_verzugszinsen_quantizes_once_at_end_not_per_segment() -> None:
    # [2022-12-01, 2023-01-01): 31 Tage zu 4.12 %; [2023-01-01, 2023-02-01): 31 Tage zu 6.62 %
    # 100.32 * 4.12 * 31 / 36500 = 12812.8704 / 36500 = 0.351037... (einzeln gerundet 0.35)
    # 100.32 * 6.62 * 31 / 36500 = 20587.6704 / 36500 = 0.564045... (einzeln gerundet 0.56)
    # Summe exakt 33400.5408 / 36500 = 0.915083... -> 0.92 (Segment-Rundung ergaebe falsch 0.91)
    result = compute_verzugszinsen(D("100.32"), date(2022, 12, 1), date(2023, 2, 1), "privatperson")
    assert result == D("0.92")


@pytest.mark.parametrize(
    ("principal", "start", "end"),
    [
        (D("0.00"), date(2024, 1, 1), date(2024, 6, 1)),
        (D("-50.00"), date(2024, 1, 1), date(2024, 6, 1)),
        (D("1000.00"), date(2024, 1, 1), date(2024, 1, 1)),
        (D("1000.00"), date(2024, 6, 1), date(2024, 1, 1)),
    ],
)
def test_verzugszinsen_degenerate_inputs_return_zero(
    principal: Decimal, start: date, end: date
) -> None:
    assert compute_verzugszinsen(principal, start, end, "gewerbe") == ZERO


@pytest.mark.parametrize(
    ("faelligkeit", "uebergabe", "expected"),
    [
        # § 195 BGB (3 Jahre) + § 199 Abs. 1 BGB (Ultimo-Verjaehrung zum Jahresende)
        (date(2021, 3, 15), None, date(2024, 12, 31)),
        (date(2021, 1, 1), None, date(2024, 12, 31)),
        (date(2021, 12, 31), None, date(2024, 12, 31)),
        (date(1996, 2, 29), None, date(1999, 12, 31)),
        # Untergrenze: Verjaehrung nie vor Uebergabe (CHECK verjaehrung_datum >= uebergabe_datum)
        (date(2021, 3, 15), date(2022, 1, 10), date(2024, 12, 31)),
        (date(2021, 3, 15), date(2024, 12, 31), date(2024, 12, 31)),
        (date(2021, 3, 15), date(2025, 2, 1), date(2025, 2, 1)),
    ],
)
def test_verjaehrung_195_199_bgb_with_uebergabe_floor(
    faelligkeit: date, uebergabe: date | None, expected: date
) -> None:
    assert compute_verjaehrung_datum(faelligkeit, uebergabe_datum=uebergabe) == expected


# =====================================================================================
# 3. Cross-Case SCD2-Adresshistorie
# =====================================================================================


def _address_valid_on(records: list[DebtorAddressRecord], stichtag: date) -> DebtorAddressRecord:
    matches = [
        r
        for r in records
        if r.gueltig_ab <= stichtag and (r.gueltig_bis is None or stichtag <= r.gueltig_bis)
    ]
    assert len(matches) == 1, (stichtag, matches)
    return matches[0]


def _initial_history() -> DebtorAddressHistory:
    initial = DebtorAddressRecord(
        adresse_id=1,
        schuldner_id=7,
        strasse="Altweg",
        hausnummer="1",
        plz="10115",
        ort="Berlin",
        gueltig_ab=date(2019, 1, 1),
        gueltig_bis=None,
        ist_aktuell=True,
    )
    return DebtorAddressHistory(schuldner_id=7, records=[initial])


def test_scd2_address_history_across_multiple_cases_is_contiguous() -> None:
    history = _initial_history()

    closed, new = history.apply_address_change(
        new_adresse_id=2,
        change_date=date(2020, 6, 15),
        strasse="Ahrweg",
        hausnummer="3a",
        plz="53474",
        ort="Bad Neuenahr-Ahrweiler",
    )
    # Vorgaenger endet am Vortag (2020-06-14), Status Default 'unbekannt_verzogen'
    assert closed.adresse_id == 1
    assert closed.gueltig_ab == date(2019, 1, 1)
    assert closed.gueltig_bis == date(2020, 6, 14)
    assert closed.ist_aktuell is False
    assert closed.adressstatus == "unbekannt_verzogen"
    assert new.adresse_id == 2
    assert new.schuldner_id == 7
    assert new.gueltig_ab == date(2020, 6, 15)
    assert new.gueltig_bis is None
    assert new.ist_aktuell is True
    assert new.adressstatus == "gueltig"
    assert new.land == "DE"

    history.apply_address_change(
        new_adresse_id=3,
        change_date=date(2022, 3, 1),
        strasse="Rheinufer",
        hausnummer="10",
        plz="50667",
        ort="Koeln",
        old_status="postruecklaeufer",
    )
    # Schaltjahr: Wechsel am 2024-03-01 schliesst den Vorgaenger am 2024-02-29
    closed_leap, _ = history.apply_address_change(
        new_adresse_id=4,
        change_date=date(2024, 3, 1),
        strasse="Marienplatz",
        hausnummer="8",
        plz="80331",
        ort="Muenchen",
    )
    assert closed_leap.gueltig_bis == date(2024, 2, 29)

    records = list(history.records)
    assert [r.adresse_id for r in records] == [1, 2, 3, 4]
    assert [r.ist_aktuell for r in records] == [False, False, False, True]
    assert records[1].adressstatus == "postruecklaeufer"
    assert records[-1].gueltig_bis is None
    # Streng monoton, lueckenlos, ueberschneidungsfrei: bis(i) + 1 Tag == ab(i+1)
    for prev, nxt in zip(records, records[1:], strict=False):
        assert prev.gueltig_bis is not None
        assert prev.gueltig_ab <= prev.gueltig_bis < nxt.gueltig_ab
        assert prev.gueltig_bis + timedelta(days=1) == nxt.gueltig_ab

    # Drei Akten desselben Schuldners mit verschiedenen Uebergabedaten -> jeweils genau eine
    # gueltige Adresse (Cross-Case-Aufloesung wie macro_3 im DQ-Check)
    assert _address_valid_on(records, date(2019, 11, 4)).plz == "10115"
    assert _address_valid_on(records, date(2021, 7, 20)).plz == "53474"
    assert _address_valid_on(records, date(2024, 2, 29)).plz == "50667"
    assert _address_valid_on(records, date(2025, 5, 2)).plz == "80331"


@pytest.mark.parametrize("change_date", [date(2019, 1, 1), date(2018, 12, 31)])
def test_scd2_rejects_change_not_after_current_gueltig_ab_negative(change_date: date) -> None:
    history = _initial_history()
    with pytest.raises(ValueError):
        history.apply_address_change(
            new_adresse_id=2,
            change_date=change_date,
            strasse="Neuweg",
            hausnummer="2",
            plz="20095",
            ort="Hamburg",
        )
    # Fehlerfall darf die Historie nicht veraendern
    records = list(history.records)
    assert len(records) == 1
    assert records[0].ist_aktuell is True
    assert records[0].gueltig_bis is None


# =====================================================================================
# 4. Makro-Kalender: VPI, Basiszinssatz, Krisenregime
# =====================================================================================


def test_vpi_destatis_2020_base_reference_values() -> None:
    # Destatis GENESIS 61111-0001, Jahresdurchschnitt, 2020 = 100
    assert set(VPI_DE_2020_BASE) == set(range(1996, 2026))
    assert get_vpi(2020) == D("100.0")
    assert get_vpi(2021) == D("103.1")
    assert get_vpi(2022) == D("110.2")
    assert get_vpi(2023) == D("116.7")
    assert get_vpi(2024) == D("119.3")
    # 1996 lag laut Destatis bei 72.0; Toleranzband gegen Rundungs-/Revisionsstaende
    assert D("70.0") <= get_vpi(1996) <= D("74.0")
    assert get_vpi(2025) > get_vpi(1996)
    # Jahresdurchschnitt ist in DE 1996-2025 jedes Jahr gestiegen (auch 2009 und 2020)
    werte = [get_vpi(y) for y in range(1996, 2026)]
    assert all(a < b for a, b in zip(werte, werte[1:], strict=False))
    # Clamping ausserhalb der Referenzreihe
    assert get_vpi(1990) == get_vpi(1996)
    assert get_vpi(2031) == get_vpi(2025)
    assert vpi_index_factor(date(2020, 6, 30)) == D("1")
    assert vpi_index_factor(date(2022, 1, 1)) == D("1.102")


def test_basiszinssatz_schedule_matches_bundesbank_history() -> None:
    termine = [d for d, _ in BASISZINSSATZ_SCHEDULE]
    assert termine == sorted(termine)
    assert len(set(termine)) == len(termine)
    assert termine[0] == date(1996, 1, 1)
    assert BASISZINSSATZ_SCHEDULE[-1] == (date(2026, 1, 1), D("1.27"))
    golden = {
        date(2000, 5, 1): D("3.42"),
        date(2002, 1, 1): D("2.57"),
        date(2014, 7, 28): D("-0.73"),
        date(2016, 7, 1): D("-0.88"),
        date(2022, 12, 31): D("-0.88"),
        date(2023, 1, 1): D("1.62"),
        date(2023, 6, 30): D("1.62"),
        date(2023, 7, 1): D("3.12"),
        date(2024, 1, 1): D("3.62"),
        date(2024, 7, 1): D("3.37"),
        date(2025, 1, 1): D("2.27"),
        date(2025, 7, 1): D("1.27"),
        date(2026, 6, 30): D("1.27"),
    }
    for stichtag, satz in golden.items():
        assert get_basiszinssatz_pct(stichtag) == satz, stichtag


NEUTRAL_FIELDS: Final = (
    "case_volume_mult",
    "rls_rate_mult",
    "payment_prob_mult",
    "plan_default_mult",
)


def _is_neutral(mult: MacroMultipliers) -> bool:
    return all(getattr(mult, f) == ONE for f in NEUTRAL_FIELDS) and mult.active_crises == ()


@pytest.mark.parametrize(
    ("as_of", "plz", "branche"),
    [
        (date(2017, 6, 15), None, None),
        (date(2017, 6, 15), "53474", "energie"),
        (date(1997, 3, 3), None, None),
        (date(2007, 12, 31), None, None),
        (date(2010, 1, 1), None, None),
        (date(2024, 1, 1), "50667", "energie"),
    ],
)
def test_macro_calm_baseline_is_neutral(as_of: date, plz: str | None, branche: str | None) -> None:
    mult = get_macro_multipliers(as_of, plz=plz, branche=branche)
    assert _is_neutral(mult), mult


@pytest.mark.parametrize(
    ("as_of", "crisis"),
    [
        (date(2001, 1, 1), "dotcom"),
        (date(2003, 12, 31), "dotcom"),
        (date(2008, 1, 1), "gfc"),
        (date(2009, 12, 31), "gfc"),
        (date(2020, 3, 1), "covid"),
        (date(2021, 6, 30), "covid"),
        (date(2022, 1, 1), "energie_inflation"),
        (date(2023, 12, 31), "energie_inflation"),
    ],
)
def test_macro_national_crisis_regimes(as_of: date, crisis: str) -> None:
    mult = get_macro_multipliers(as_of)
    assert mult.active_crises == (crisis,)
    assert not _is_neutral(mult)


def test_macro_crisis_strengths_and_regional_flood_and_energy_branch() -> None:
    # GFC: Volumenspitze >= 1.55x
    assert get_macro_multipliers(date(2008, 10, 15)).case_volume_mult >= D("1.55")
    # Energie/Inflation: Volumen >= 1.45x, Branche 'energie' zusaetzlich verstaerkt
    energie_allg = get_macro_multipliers(date(2022, 9, 1))
    energie_branche = get_macro_multipliers(date(2022, 9, 1), branche="energie")
    assert energie_allg.case_volume_mult >= D("1.45")
    assert energie_branche.case_volume_mult > energie_allg.case_volume_mult
    assert "energie_inflation" in energie_branche.active_crises

    # Ahrtal-Flut 2021: nur PLZ 50*-54*, 2021-07-01..2021-12-31, Volumen >= 3.0x
    for plz in ("50667", "51105", "52062", "53474", "54290"):
        for tag in (date(2021, 7, 1), date(2021, 9, 15), date(2021, 12, 31)):
            flut = get_macro_multipliers(tag, plz=plz)
            assert flut.active_crises == ("flut_2021",), (plz, tag)
            assert flut.case_volume_mult >= D("3.0"), (plz, tag)
    for plz in ("10115", "49074", "55116", "80331"):
        assert _is_neutral(get_macro_multipliers(date(2021, 9, 15), plz=plz)), plz
    # Ausserhalb des Flutfensters wirkt die Ahr-PLZ nicht
    assert get_macro_multipliers(date(2021, 6, 30), plz="53474").active_crises == ("covid",)
    assert "flut_2021" not in get_macro_multipliers(date(2022, 1, 1), plz="53474").active_crises


def test_engine_constants_match_contract() -> None:
    assert SIMULATOR_ADVISORY_LOCK_KEY == 301032026
    assert {"mini", "pilot10", "gb"} <= set(PROFILES)


# =====================================================================================
# PG18-Integration: Aequivalenz bulk-init vs. bulk-init + tick, Lifecycle, 30 Jahre
# =====================================================================================

BUSINESS_TABLES: Final = (
    "mandanten",
    "schuldner",
    "schuldner_adressen",
    "akten",
    "forderungen",
    "mahnstufen_verlauf",
    "zahlungsplaene",
    "zahlungen",
    "tilgungs_zuordnungen",
)

PK_COLUMNS: Final = (
    ("mandanten", "mandant_id"),
    ("schuldner", "schuldner_id"),
    ("schuldner_adressen", "adresse_id"),
    ("akten", "akte_id"),
    ("forderungen", "forderung_id"),
    ("mahnstufen_verlauf", "mahnereignis_id"),
    ("zahlungsplaene", "zahlungsplan_id"),
    ("zahlungen", "zahlung_id"),
    ("tilgungs_zuordnungen", "zuordnung_id"),
    ("simulator_laeufe", "lauf_id"),
)

# Kanonische Fach-Snapshots: Surrogat-IDs durch Fachschluessel ersetzt, technische
# Zeitstempel (erstellt_am/aktualisiert_am) ausgeschlossen, vollstaendig sortiert.
CANONICAL_SNAPSHOT_SQL: Final[dict[str, LiteralString]] = {
    "mandanten": """
        SELECT mandant_nr, firmenname, branche, vertragsmodell, erfolgshonorar_prozent,
               mahnfrist_tage, aktiv
        FROM inkasso.mandanten
        ORDER BY 1, 2, 3, 4, 5, 6, 7
    """,
    "schuldner": """
        SELECT schuldner_nr, schuldner_typ, anrede, vorname, nachname, firmenname, geburtsdatum,
               bonitaets_score, risikoklasse, insolvenz_flag, kommunikationssperre
        FROM inkasso.schuldner
        ORDER BY 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11
    """,
    "schuldner_adressen": """
        SELECT s.schuldner_nr, a.strasse, a.hausnummer, a.plz, a.ort, a.land, a.adressstatus,
               a.gueltig_ab, a.gueltig_bis, a.ist_aktuell
        FROM inkasso.schuldner_adressen a
        JOIN inkasso.schuldner s ON s.schuldner_id = a.schuldner_id
        ORDER BY 1, 8, 9, 2, 3, 4, 5, 6, 7, 10
    """,
    "akten": """
        SELECT a.aktenzeichen, m.mandant_nr, s.schuldner_nr, a.sachbearbeiter_team, a.aktenstatus,
               a.uebergabe_datum, a.verjaehrung_datum, a.risikoklasse, a.abgeschlossen_am
        FROM inkasso.akten a
        JOIN inkasso.mandanten m ON m.mandant_id = a.mandant_id
        JOIN inkasso.schuldner s ON s.schuldner_id = a.schuldner_id
        ORDER BY 1, 2, 3, 4, 5, 6, 7, 8, 9
    """,
    "forderungen": """
        SELECT a.aktenzeichen, f.rechnungs_nr, f.forderungsart, f.ursprungsbetrag_eur,
               f.mahngebuehren_eur, f.verzugszinsen_eur, f.inkassoverguetung_eur, f.waehrung,
               f.rechnungsdatum, f.faelligkeitsdatum, f.verzug_seit, f.ist_bestritten,
               f.bestreitungsgrund, f.forderungsstatus
        FROM inkasso.forderungen f
        JOIN inkasso.akten a ON a.akte_id = f.akte_id
        ORDER BY 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14
    """,
    "mahnstufen_verlauf": """
        SELECT a.aktenzeichen, mv.mahnstufe, mv.kanal, mv.versendet_am, mv.frist_bis,
               mv.zustellstatus, mv.gebuehr_eur, mv.notiz
        FROM inkasso.mahnstufen_verlauf mv
        JOIN inkasso.akten a ON a.akte_id = mv.akte_id
        ORDER BY 1, 4, 2, 3, 5, 6, 7, 8
    """,
    "zahlungsplaene": """
        SELECT a.aktenzeichen, zp.vereinbart_am, zp.gesamtbetrag_eur, zp.raten_anzahl,
               zp.ratenbetrag_eur, zp.faelligkeitstag_im_monat, zp.erste_rate_am, zp.status,
               zp.verpasste_raten_folge
        FROM inkasso.zahlungsplaene zp
        JOIN inkasso.akten a ON a.akte_id = zp.akte_id
        ORDER BY 1, 2, 3, 4, 5, 6, 7, 8, 9
    """,
    "zahlungen": """
        SELECT z.zahlungs_ref, a.aktenzeichen, plan_akte.aktenzeichen AS plan_aktenzeichen,
               zp.vereinbart_am AS plan_vereinbart_am, z.betrag_eur, z.buchungsdatum,
               z.wertstellungsdatum, z.zahlungsweg, z.verwendungszweck, z.zahlungsstatus,
               z.ruecklaeufer_grund, orig.zahlungs_ref AS storno_von_ref
        FROM inkasso.zahlungen z
        JOIN inkasso.akten a ON a.akte_id = z.akte_id
        LEFT JOIN inkasso.zahlungsplaene zp ON zp.zahlungsplan_id = z.zahlungsplan_id
        LEFT JOIN inkasso.akten plan_akte ON plan_akte.akte_id = zp.akte_id
        LEFT JOIN inkasso.zahlungen orig ON orig.zahlung_id = z.storno_von_zahlung_id
        ORDER BY 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12
    """,
    "tilgungs_zuordnungen": """
        SELECT z.zahlungs_ref, a.aktenzeichen, f.rechnungs_nr, t.tilgungsart, t.betrag_eur,
               t.zugeordnet_am
        FROM inkasso.tilgungs_zuordnungen t
        JOIN inkasso.zahlungen z ON z.zahlung_id = t.zahlung_id
        JOIN inkasso.forderungen f ON f.forderung_id = t.forderung_id
        JOIN inkasso.akten a ON a.akte_id = f.akte_id
        ORDER BY 1, 2, 3, 4, 5, 6
    """,
}


def _pg_cfg() -> dict[str, Any]:
    return {
        "host": os.environ.get("PG_TEST_HOST", "127.0.0.1"),
        "port": int(os.environ.get("PG_TEST_PORT", "5432")),
        "dbname": os.environ.get("PG_TEST_DB", "inkasso"),
        "admin_user": os.environ.get("PG_TEST_ADMIN_USER", "inkasso_admin"),
        "admin_password": os.environ.get("PG_TEST_ADMIN_PASSWORD", "test_password_admin_ci_only"),
        "app_password": os.environ.get("PG_TEST_APP_PASSWORD", "test_password_app_ci_only"),
        "ro_password": os.environ.get("PG_TEST_RO_PASSWORD", "test_password_ro_ci_only"),
    }


def _connect(user: str, password: str) -> psycopg.Connection[tuple[Any, ...]]:
    cfg = _pg_cfg()
    return psycopg.connect(
        host=cfg["host"],
        port=cfg["port"],
        dbname=cfg["dbname"],
        user=user,
        password=password,
        autocommit=True,
        connect_timeout=5,
    )


def _apply_all_sql_scripts(conn: psycopg.Connection[tuple[Any, ...]]) -> None:
    cfg = _pg_cfg()
    with conn.transaction(), conn.cursor() as cur:
        cur.execute((SQL_DIR / "01_inkasso_schema.sql").read_text(encoding="utf-8"))
        cur.execute((SQL_DIR / "02_inkasso_indexes.sql").read_text(encoding="utf-8"))
        cur.execute("SELECT set_config('inkasso.app_pw', %s, true)", (cfg["app_password"],))
        cur.execute("SELECT set_config('inkasso.ro_pw', %s, true)", (cfg["ro_password"],))
        cur.execute((SQL_DIR / "03_inkasso_roles.sql").read_text(encoding="utf-8"))
        cur.execute((SQL_DIR / "04_post_bulk_finalize.sql").read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def admin_conn() -> Iterator[psycopg.Connection[tuple[Any, ...]]]:
    cfg = _pg_cfg()
    with _connect(cfg["admin_user"], cfg["admin_password"]) as conn:
        _apply_all_sql_scripts(conn)
        yield conn


@pytest.fixture()
def clean_db(
    admin_conn: psycopg.Connection[tuple[Any, ...]],
) -> Iterator[psycopg.Connection[tuple[Any, ...]]]:
    # Bootstrap erneut anwenden (stellt u. a. Sekundaer-Indizes wieder her, falls ein
    # vorheriger Test nach dem Prepare-Schritt abgebrochen ist), dann sauber leeren.
    _apply_all_sql_scripts(admin_conn)
    with admin_conn.transaction(), admin_conn.cursor() as cur:
        cur.execute(
            """
            TRUNCATE TABLE
                inkasso.tilgungs_zuordnungen,
                inkasso.zahlungen,
                inkasso.zahlungsplaene,
                inkasso.mahnstufen_verlauf,
                inkasso.forderungen,
                inkasso.akten,
                inkasso.schuldner_adressen,
                inkasso.schuldner,
                inkasso.mandanten,
                inkasso.simulator_laeufe
            RESTART IDENTITY CASCADE
            """
        )
    yield admin_conn


def _sim_env(hash_seed: int = 0) -> dict[str, str]:
    cfg = _pg_cfg()
    env = dict(os.environ)
    env.update(
        {
            "PYTHONPATH": str(STACK_DIR),
            # Variierender Hash-Seed beweist Unabhaengigkeit von PYTHONHASHSEED
            "PYTHONHASHSEED": str(hash_seed),
            "INKASSO_PGHOST": str(cfg["host"]),
            "INKASSO_PGPORT": str(cfg["port"]),
            "INKASSO_PGDATABASE": str(cfg["dbname"]),
            "INKASSO_PGUSER": "inkasso_app",
            "INKASSO_PGPASSWORD": str(cfg["app_password"]),
            "INKASSO_ADMIN_USER": str(cfg["admin_user"]),
            "INKASSO_ADMIN_PASSWORD": str(cfg["admin_password"]),
            "INKASSO_PG_HOST": str(cfg["host"]),
            "INKASSO_PG_PORT": str(cfg["port"]),
            "INKASSO_PG_DB": str(cfg["dbname"]),
            "INKASSO_PG_USER": "inkasso_etl_ro",
            "INKASSO_ETL_RO_PASSWORD": str(cfg["ro_password"]),
        }
    )
    return env


def _run_sim(
    *args: str, hash_seed: int = 0, timeout: int = 300
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "simulator", *args],
        cwd=STACK_DIR,
        env=_sim_env(hash_seed),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _run_dq_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(DQ_SCRIPT), "--db", *args],
        cwd=REPO_ROOT,
        env=_sim_env(),
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
    )


def _bulk_init(
    start: date, end: date, *, profile: str = "mini", seed: int = 123, hash_seed: int = 0
) -> subprocess.CompletedProcess[str]:
    return _run_sim(
        "bulk-init",
        "--profile",
        profile,
        "--start-date",
        start.isoformat(),
        "--end-date",
        end.isoformat(),
        "--seed",
        str(seed),
        "--dq-script",
        str(DQ_SCRIPT),
        hash_seed=hash_seed,
    )


def _tick(
    stichtag: date, *, profile: str = "mini", seed: int = 123, hash_seed: int = 0
) -> subprocess.CompletedProcess[str]:
    return _run_sim(
        "tick",
        "--stichtag",
        stichtag.isoformat(),
        "--profile",
        profile,
        "--seed",
        str(seed),
        hash_seed=hash_seed,
    )


def _assert_exit(proc: subprocess.CompletedProcess[str], expected: int) -> None:
    assert proc.returncode == expected, (
        f"exit={proc.returncode} (erwartet {expected})\n"
        f"cmd={proc.args}\nstdout={proc.stdout[-4000:]}\nstderr={proc.stderr[-4000:]}"
    )


def _snapshot(conn: psycopg.Connection[tuple[Any, ...]]) -> dict[str, list[tuple[Any, ...]]]:
    snapshot: dict[str, list[tuple[Any, ...]]] = {}
    with conn.cursor() as cur:
        for table, query in CANONICAL_SNAPSHOT_SQL.items():
            cur.execute(query)
            snapshot[table] = cur.fetchall()
    return snapshot


def _row_counts(conn: psycopg.Connection[tuple[Any, ...]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    with conn.cursor() as cur:
        for table in BUSINESS_TABLES:
            cur.execute(sql.SQL("SELECT count(*) FROM inkasso.{}").format(sql.Identifier(table)))
            row = cur.fetchone()
            assert row is not None
            counts[table] = int(row[0])
    return counts


def _laeufe(conn: psycopg.Connection[tuple[Any, ...]]) -> list[tuple[str, str, date]]:
    with conn.cursor() as cur:
        cur.execute("SELECT modus, status, stichtag FROM inkasso.simulator_laeufe ORDER BY lauf_id")
        return [(str(m), str(s), d) for m, s, d in cur.fetchall()]


def _daterange(start: date, end_inclusive: date) -> list[date]:
    return [start + timedelta(days=i) for i in range((end_inclusive - start).days + 1)]


EQ_START: Final = date(2024, 1, 20)
EQ_SPLIT: Final = date(2024, 1, 29)  # letzter Tag des verkuerzten bulk-init (inklusiv)
EQ_END: Final = date(2024, 2, 8)  # 20 Tage inkl. Monatswechsel (Zinslauf am 1. Februar)


@pytest.mark.pg_integration
@pytest.mark.parametrize("profile", ["mini", "pilot10"])
def test_equivalence_bulk_init_vs_bulk_init_plus_daily_ticks(
    clean_db: psycopg.Connection[tuple[Any, ...]], profile: str
) -> None:
    # A) Ein durchgehender bulk-init ueber 20 Tage
    _assert_exit(_bulk_init(EQ_START, EQ_END, profile=profile, hash_seed=1), 0)
    snapshot_bulk = _snapshot(clean_db)
    assert snapshot_bulk["akten"], "Aequivalenztest ohne Akten waere trivial"
    assert snapshot_bulk["forderungen"]

    # Reset ueber den offiziellen Admin-Pfad
    _assert_exit(_run_sim("admin-reset", "--confirm"), 0)
    assert all(n == 0 for n in _row_counts(clean_db).values())

    # B) Verkuerzter bulk-init + taegliche Ticks in jeweils frischen Prozessen
    _assert_exit(_bulk_init(EQ_START, EQ_SPLIT, profile=profile, hash_seed=2), 0)
    tick_days = _daterange(EQ_SPLIT + timedelta(days=1), EQ_END)
    assert len(tick_days) == 10
    for i, stichtag in enumerate(tick_days):
        _assert_exit(_tick(stichtag, profile=profile, hash_seed=100 + i), 0)
    snapshot_tick = _snapshot(clean_db)

    for table in BUSINESS_TABLES:
        assert len(snapshot_tick[table]) == len(snapshot_bulk[table]), table
        assert snapshot_tick[table] == snapshot_bulk[table], table

    laeufe = _laeufe(clean_db)
    completed_ticks = sorted(d for m, s, d in laeufe if m == "tick" and s == "completed")
    assert completed_ticks == tick_days
    assert [s for m, s, _ in laeufe if m == "bulk_init"] == ["completed"]


@pytest.mark.pg_integration
def test_advisory_lock_held_elsewhere_fails_fast_with_exit_3(
    clean_db: psycopg.Connection[tuple[Any, ...]], monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _pg_cfg()
    with _connect(cfg["admin_user"], cfg["admin_password"]) as holder, holder.cursor() as cur:
        cur.execute("SELECT pg_advisory_lock(%s)", (301032026,))

        started = time.monotonic()
        _assert_exit(_bulk_init(date(2024, 1, 1), date(2024, 1, 5)), 3)
        _assert_exit(_tick(date(2024, 1, 6)), 3)
        # Fail-Fast statt Blockieren
        assert time.monotonic() - started < 60

        # In-Process-Aufruf ueber die oeffentliche CLI-API liefert denselben Exit-Code
        for key, value in _sim_env().items():
            if key.startswith("INKASSO_") or key == "POSTGRES_PASSWORD":
                monkeypatch.setenv(key, value)
        exit_code = cli_main(
            [
                "bulk-init",
                "--profile",
                "mini",
                "--start-date",
                "2024-01-01",
                "--end-date",
                "2024-01-05",
                "--seed",
                "123",
                "--dq-script",
                str(DQ_SCRIPT),
            ]
        )
        assert exit_code == 3

    # Lock zuerst: kein Lauf-Datensatz und keine Fachdaten angelegt
    assert _laeufe(clean_db) == []
    assert all(n == 0 for n in _row_counts(clean_db).values())

    # Nach Freigabe laeuft derselbe Aufruf normal durch
    _assert_exit(_bulk_init(date(2024, 1, 1), date(2024, 1, 5)), 0)


@pytest.mark.pg_integration
@pytest.mark.parametrize("aborted_status", ["running", "loaded", "failed"])
def test_aborted_bulk_init_blocks_bulk_init_and_tick_until_admin_reset(
    clean_db: psycopg.Connection[tuple[Any, ...]], aborted_status: str
) -> None:
    with clean_db.cursor() as cur:
        cur.execute(
            """
            INSERT INTO inkasso.simulator_laeufe (modus, status, profil, stichtag, seed)
            VALUES ('bulk_init', %s, 'mini', DATE '2024-01-10', 123)
            """,
            (aborted_status,),
        )

    _assert_exit(_bulk_init(date(2024, 1, 1), date(2024, 1, 10)), 2)
    _assert_exit(_tick(date(2024, 1, 11)), 2)
    # Weiterhin blockiert (kein Selbstheilen durch wiederholte Aufrufe)
    _assert_exit(_bulk_init(date(2024, 1, 1), date(2024, 1, 10)), 2)
    assert all(n == 0 for n in _row_counts(clean_db).values())
    assert not any(s == "completed" for _, s, _ in _laeufe(clean_db))

    # admin-reset ohne --confirm ist kein Reset
    assert _run_sim("admin-reset").returncode != 0
    _assert_exit(_bulk_init(date(2024, 1, 1), date(2024, 1, 10)), 2)

    _assert_exit(_run_sim("admin-reset", "--confirm"), 0)
    _assert_exit(_bulk_init(date(2024, 1, 1), date(2024, 1, 10)), 0)
    _assert_exit(_tick(date(2024, 1, 11)), 0)


@pytest.mark.pg_integration
def test_tick_guards_without_bulk_init_and_on_non_monotonic_stichtag(
    clean_db: psycopg.Connection[tuple[Any, ...]],
) -> None:
    # Ohne completed bulk_init ist kein Tick erlaubt
    _assert_exit(_tick(date(2024, 1, 11)), 2)
    assert _laeufe(clean_db) == []

    _assert_exit(_bulk_init(date(2024, 1, 1), date(2024, 1, 10)), 0)
    counts = _row_counts(clean_db)
    # Luecke > 1 Tag
    _assert_exit(_tick(date(2024, 1, 12)), 2)
    # Rueckwaerts in den bulk-init-Zeitraum
    _assert_exit(_tick(date(2024, 1, 5)), 2)
    assert _row_counts(clean_db) == counts
    assert not any(m == "tick" and s == "completed" for m, s, _ in _laeufe(clean_db))


@pytest.mark.pg_integration
def test_repeated_bulk_init_and_tick_are_idempotent_noops(
    clean_db: psycopg.Connection[tuple[Any, ...]],
) -> None:
    _assert_exit(_bulk_init(date(2024, 1, 1), date(2024, 1, 10)), 0)
    after_bulk = _row_counts(clean_db)
    snapshot_bulk = _snapshot(clean_db)

    _assert_exit(_bulk_init(date(2024, 1, 1), date(2024, 1, 10)), 0)
    assert _row_counts(clean_db) == after_bulk
    assert _snapshot(clean_db) == snapshot_bulk

    _assert_exit(_tick(date(2024, 1, 11)), 0)
    after_tick = _row_counts(clean_db)
    snapshot_tick = _snapshot(clean_db)

    _assert_exit(_tick(date(2024, 1, 11)), 0)
    assert _row_counts(clean_db) == after_tick
    assert _snapshot(clean_db) == snapshot_tick

    laeufe = _laeufe(clean_db)
    assert sum(1 for m, s, _ in laeufe if m == "bulk_init" and s == "completed") == 1
    assert sum(1 for m, s, d in laeufe if m == "tick" and s == "completed") == 1


@pytest.mark.pg_integration
def test_failing_dq_marks_bulk_init_failed_never_completed(
    clean_db: psycopg.Connection[tuple[Any, ...]], tmp_path: Path
) -> None:
    failing_dq = tmp_path / "failing_dq.py"
    failing_dq.write_text(
        "import sys\nprint('component_balances: injected failure')\nsys.exit(1)\n",
        encoding="utf-8",
    )
    proc = _run_sim(
        "bulk-init",
        "--profile",
        "mini",
        "--start-date",
        "2024-01-01",
        "--end-date",
        "2024-01-10",
        "--seed",
        "123",
        "--dq-script",
        str(failing_dq),
    )
    _assert_exit(proc, 1)

    laeufe = _laeufe(clean_db)
    assert [s for m, s, _ in laeufe if m == "bulk_init"] == ["failed"]
    assert not any(s == "completed" for _, s, _ in laeufe)
    with clean_db.cursor() as cur:
        cur.execute("SELECT beendet_am IS NOT NULL FROM inkasso.simulator_laeufe")
        assert cur.fetchall() == [(True,)]

    # Fehlgeschlagener Lauf blockiert Folgelaeufe bis admin-reset
    _assert_exit(_bulk_init(date(2024, 1, 1), date(2024, 1, 10)), 2)
    _assert_exit(_tick(date(2024, 1, 11)), 2)


SECONDARY_INDEX_RE: Final = re.compile(r"CREATE\s+INDEX\s+IF\s+NOT\s+EXISTS\s+(\w+)", re.IGNORECASE)
MB: Final = 1024 * 1024


@pytest.mark.pg_integration
def test_full_30_year_mini_profile_bulk_init_size_indexes_sequences_and_dq(
    clean_db: psycopg.Connection[tuple[Any, ...]],
) -> None:
    proc = _run_sim(
        "bulk-init",
        "--profile",
        "mini",
        "--start-date",
        "1996-01-01",
        "--end-date",
        "2026-01-01",
        "--seed",
        "42",
        timeout=1800,
    )
    _assert_exit(proc, 0)

    with clean_db.cursor() as cur:
        cur.execute(
            """
            SELECT status, profil, seed, beendet_am IS NOT NULL
            FROM inkasso.simulator_laeufe
            WHERE modus = 'bulk_init'
            """
        )
        assert cur.fetchall() == [("completed", "mini", 42, True)]

        # Profil mini: ~2.500-3.500 Akten ueber 30 Jahre (+/- 10 % Toleranz)
        cur.execute(
            "SELECT count(*), min(uebergabe_datum), max(uebergabe_datum) FROM inkasso.akten"
        )
        row = cur.fetchone()
        assert row is not None
        akten, first_case, last_case = int(row[0]), row[1], row[2]
        assert 2_250 <= akten <= 3_850, akten
        assert first_case < date(1997, 1, 1)
        assert last_case >= date(2025, 1, 1)

        # Speicherbudget: Schema (Tabellen + Indizes + TOAST) < 20 MB, Datenbank < 25 MB
        cur.execute(
            """
            SELECT coalesce(sum(pg_total_relation_size(c.oid)), 0)::bigint
            FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = 'inkasso' AND c.relkind = 'r'
            """
        )
        schema_row = cur.fetchone()
        assert schema_row is not None
        assert int(schema_row[0]) < 20 * MB, schema_row
        cur.execute("SELECT pg_database_size(current_database())")
        db_row = cur.fetchone()
        assert db_row is not None
        assert int(db_row[0]) < 25 * MB, db_row

        # Finalize: alle Sekundaer-Indizes aus 02_inkasso_indexes.sql wiederhergestellt & gueltig
        expected_indexes = set(
            SECONDARY_INDEX_RE.findall(
                (SQL_DIR / "02_inkasso_indexes.sql").read_text(encoding="utf-8")
            )
        )
        assert len(expected_indexes) >= 20
        cur.execute(
            """
            SELECT ci.relname, ix.indisvalid AND ix.indisready
            FROM pg_index ix
            JOIN pg_class ci ON ci.oid = ix.indexrelid
            JOIN pg_namespace n ON n.oid = ci.relnamespace
            WHERE n.nspname = 'inkasso'
            """
        )
        present = {str(name): bool(ok) for name, ok in cur.fetchall()}
        assert expected_indexes <= set(present), expected_indexes - set(present)
        assert all(present[name] for name in expected_indexes)

        # Finalize: IDENTITY-Sequences auf max(pk) synchronisiert
        for table, pk in PK_COLUMNS:
            cur.execute(
                sql.SQL("SELECT coalesce(max({}), 0) FROM inkasso.{}").format(
                    sql.Identifier(pk), sql.Identifier(table)
                )
            )
            max_row = cur.fetchone()
            assert max_row is not None
            max_id = int(max_row[0])
            cur.execute("SELECT pg_get_serial_sequence(%s, %s)", (f"inkasso.{table}", pk))
            seq_row = cur.fetchone()
            assert seq_row is not None and seq_row[0] is not None
            seq_name = str(seq_row[0]).split(".", 1)[1].strip('"')
            cur.execute(
                """
                SELECT last_value FROM pg_sequences
                WHERE schemaname = 'inkasso' AND sequencename = %s
                """,
                (seq_name,),
            )
            last_row = cur.fetchone()
            assert last_row is not None
            if max_id > 0:
                assert last_row[0] is not None and int(last_row[0]) >= max_id, (table, last_row)

    # Volle DQ inkl. aller 4 Makro-Schock-Checks: CLI und Python-API
    _assert_exit(_run_dq_cli(), 0)
    cfg = _pg_cfg()
    with _connect("inkasso_etl_ro", cfg["ro_password"]) as ro_conn:
        report = run_dq_checks(ro_conn)
    names = {check.name for check in report.checks}
    assert {
        "component_balances",
        "rls_mirror_integrity",
        "scd2_address_integrity",
        "chronology_integrity",
        "macro_1_vpi_amount_growth",
        "macro_2_crisis_volume_spikes",
        "macro_3_flut_2021_regional_plz",
        "macro_4_interest_regime_shift",
    } <= names
    failed: Mapping[str, str] = {c.name: c.message for c in report.checks if not c.passed}
    assert report.passed, failed


# =============================================================================
# 7. Regressionstests aus Cross-Model-Review (Codex P1/P2)
# =============================================================================


def test_macro_window_coverage_rejects_partial_20_year_range_without_1996_1999() -> None:
    from simulator.engine import _covers_full_macro_windows

    assert _covers_full_macro_windows(date(1996, 1, 1), date(2026, 1, 1)) is True
    assert _covers_full_macro_windows(date(1996, 1, 1), date(2025, 12, 31)) is True
    assert _covers_full_macro_windows(date(2006, 1, 1), date(2026, 1, 1)) is False
    assert _covers_full_macro_windows(date(1996, 1, 1), date(2024, 12, 31)) is False


def test_mid_month_payoff_accrues_interest_before_allocation_and_settles() -> None:
    from simulator.engine import (
        AkteState,
        ChangeBuffer,
        DebtorState,
        ForderungState,
        RunCounters,
        SimulationState,
        _record_payment,
    )

    state = SimulationState()
    addr = DebtorAddressRecord(
        adresse_id=1,
        schuldner_id=1,
        strasse="Testweg",
        hausnummer="1",
        plz="10115",
        ort="Berlin",
        gueltig_ab=date(2024, 1, 1),
        gueltig_bis=None,
        ist_aktuell=True,
    )
    state.debtors_by_id[1] = DebtorState(
        schuldner_id=1,
        schuldner_typ="privatperson",
        risikoklasse="B",
        current_address=addr,
    )
    ledger = ForderungLedger(
        forderung_id=1,
        ursprungsbetrag_eur=D("1000.00"),
        verzugszinsen_eur=D("0.00"),
    )
    akte = AkteState(
        akte_id=1,
        aktenzeichen="IK-2024-00000001",
        mandant_id=1,
        schuldner_id=1,
        sachbearbeiter_team="vorgerichtlich_a",
        aktenstatus="vorgerichtlich",
        uebergabe_datum=date(2024, 1, 1),
        verjaehrung_datum=date(2027, 12, 31),
        risikoklasse="B",
        forderungen=[
            ForderungState(
                forderung_id=1,
                akte_id=1,
                rechnungs_nr="RE-1",
                forderungsart="warenlieferung",
                rechnungsdatum=date(2023, 12, 1),
                faelligkeitsdatum=date(2023, 12, 15),
                verzug_seit=date(2023, 12, 16),
                ledger=ledger,
            )
        ],
    )
    buf = ChangeBuffer()
    counters = RunCounters()

    # Zahlung am 16. Januar (15 Tage zu 8.62 % p.a. auf 1000 EUR = 3.54 EUR)
    expected_interest = compute_verzugszinsen(
        D("1000.00"), date(2024, 1, 1), date(2024, 1, 16), "privatperson"
    )
    assert expected_interest == D("3.54")

    settled = _record_payment(
        state,
        akte,
        date(2024, 1, 16),
        D("1000.00"),
        zahlungsweg="ueberweisung",
        zahlungsplan_id=None,
        verwendungszweck="Vollzahlung",
        buf=buf,
        counters=counters,
        full_payoff=True,
    )
    assert settled is True
    assert ledger.verzugszinsen_eur == D("3.54")
    assert ledger.restbetrag_eur == ZERO
    assert akte.aktenstatus == "abgeschlossen_bezahlt"
    assert akte.last_interest_event_date == date(2024, 1, 16)


def test_installment_plan_evaluates_erste_rate_am_even_when_day_differs() -> None:
    from simulator.engine import (
        AkteState,
        ChangeBuffer,
        DebtorState,
        ForderungState,
        MandantRecord,
        RunCounters,
        SimulationState,
        ZahlungsplanState,
        _process_installment_plans,
        make_day_rng,
    )

    state = SimulationState()
    state.register_mandant(
        MandantRecord(
            mandant_id=1,
            mandant_nr="MND-001",
            firmenname="Test GmbH",
            branche="e_commerce",
            vertragsmodell="erfolgshonorar",
            erfolgshonorar_prozent=D("12.00"),
            mahnfrist_tage=14,
            aktiv=True,
        )
    )
    addr = DebtorAddressRecord(
        adresse_id=1,
        schuldner_id=1,
        strasse="Testweg",
        hausnummer="1",
        plz="10115",
        ort="Berlin",
        gueltig_ab=date(2024, 1, 1),
        gueltig_bis=None,
        ist_aktuell=True,
    )
    state.debtors_by_id[1] = DebtorState(
        schuldner_id=1,
        schuldner_typ="privatperson",
        risikoklasse="A",
        current_address=addr,
    )
    plan = ZahlungsplanState(
        zahlungsplan_id=1,
        akte_id=1,
        vereinbart_am=date(2024, 1, 10),
        gesamtbetrag_eur=D("300.00"),
        raten_anzahl=3,
        ratenbetrag_eur=D("100.00"),
        faelligkeitstag_im_monat=10,
        erste_rate_am=date(2024, 1, 17),
    )
    akte = AkteState(
        akte_id=1,
        aktenzeichen="IK-2024-00000001",
        mandant_id=1,
        schuldner_id=1,
        sachbearbeiter_team="ratenzahlung",
        aktenstatus="ratenzahlung",
        uebergabe_datum=date(2024, 1, 1),
        verjaehrung_datum=date(2027, 12, 31),
        risikoklasse="A",
        forderungen=[
            ForderungState(
                forderung_id=1,
                akte_id=1,
                rechnungs_nr="RE-1",
                forderungsart="warenlieferung",
                rechnungsdatum=date(2023, 12, 1),
                faelligkeitsdatum=date(2023, 12, 15),
                verzug_seit=date(2023, 12, 16),
                ledger=ForderungLedger(forderung_id=1, ursprungsbetrag_eur=D("300.00")),
            )
        ],
        active_plan=plan,
    )
    state.open_akten[1] = akte
    buf = ChangeBuffer()
    counters = RunCounters()
    closed: list[int] = []

    _process_installment_plans(
        state,
        date(2024, 1, 17),
        make_day_rng(1, "mini", date(2024, 1, 17)),
        buf,
        counters,
        closed,
    )
    assert counters.neue_zahlungen == 1 or plan.verpasste_raten_folge == 1

    # Kein zweiter Einzug im selben Monat wie erste_rate_am (z. B. 2024-02-05 + Tag 20)
    plan_feb = ZahlungsplanState(
        zahlungsplan_id=2,
        akte_id=1,
        vereinbart_am=date(2024, 1, 20),
        gesamtbetrag_eur=D("100.00"),
        raten_anzahl=2,
        ratenbetrag_eur=D("100.00"),
        faelligkeitstag_im_monat=20,
        erste_rate_am=date(2024, 2, 5),
    )
    akte.active_plan = plan_feb
    akte.forderungen[0].ledger = ForderungLedger(forderung_id=1, ursprungsbetrag_eur=D("100.00"))
    akte.last_interest_event_date = None
    buf2 = ChangeBuffer()
    counters2 = RunCounters()
    closed2: list[int] = []
    # Am 20.02. (selber Monat wie erste_rate_am 05.02.) darf kein zweiter Versuch laufen
    _process_installment_plans(
        state,
        date(2024, 2, 20),
        make_day_rng(1, "mini", date(2024, 2, 20)),
        buf2,
        counters2,
        closed2,
    )
    assert counters2.neue_zahlungen == 0
    assert plan_feb.verpasste_raten_folge == 0

    # Schlussrate am 05.02. beruecksichtigt aufgelaufene Zinsen und schliesst den Plan ab
    _process_installment_plans(
        state,
        date(2024, 2, 5),
        make_day_rng(1, "mini", date(2024, 2, 5)),
        buf2,
        counters2,
        closed2,
    )
    assert akte.forderungen[0].ledger.verzugszinsen_eur > ZERO
    assert akte.forderungen[0].ledger.restbetrag_eur == ZERO
    assert plan_feb.status == "erfuellt"

    # Folgemonats-Wiederaufnahme: Plan bleibt nach Rate 1 (05.02.) aktiv -> Rate 2 am 20.03.
    plan_recur = ZahlungsplanState(
        zahlungsplan_id=3,
        akte_id=1,
        vereinbart_am=date(2024, 1, 20),
        gesamtbetrag_eur=D("300.00"),
        raten_anzahl=3,
        ratenbetrag_eur=D("100.00"),
        faelligkeitstag_im_monat=20,
        erste_rate_am=date(2024, 2, 5),
    )
    akte.aktenstatus = "ratenzahlung"
    akte.abgeschlossen_am = None
    akte.active_plan = plan_recur
    akte.forderungen[0].ledger = ForderungLedger(forderung_id=1, ursprungsbetrag_eur=D("300.00"))
    akte.last_interest_event_date = None
    buf3 = ChangeBuffer()
    counters3 = RunCounters()
    closed3: list[int] = []
    _process_installment_plans(
        state, date(2024, 2, 5), make_day_rng(1, "mini", date(2024, 2, 5)), buf3, counters3, closed3
    )
    assert plan_recur.status == "aktiv"
    after_feb5 = counters3.neue_zahlungen + plan_recur.verpasste_raten_folge
    assert after_feb5 == 1
    _process_installment_plans(
        state,
        date(2024, 3, 20),
        make_day_rng(1, "mini", date(2024, 3, 20)),
        buf3,
        counters3,
        closed3,
    )
    assert counters3.neue_zahlungen + plan_recur.verpasste_raten_folge == 2


@pytest.mark.pg_integration
def test_interrupted_running_tick_recovers_without_reset_and_preserves_history(
    clean_db: psycopg.Connection[tuple[Any, ...]],
) -> None:
    """Regression: verwaister 'running'-Tick blockiert Folgelauf nicht und schuetzt Historie."""
    _assert_exit(_bulk_init(date(2024, 1, 1), date(2024, 1, 10)), 0)
    before_counts = _row_counts(clean_db)
    assert before_counts["akten"] > 0

    with clean_db.cursor() as cur:
        cur.execute(
            """
            INSERT INTO inkasso.simulator_laeufe (modus, status, profil, stichtag, seed)
            VALUES ('tick', 'running', 'mini', DATE '2024-01-11', 123)
            """
        )

    _assert_exit(_tick(date(2024, 1, 11)), 0)
    after_counts = _row_counts(clean_db)
    assert after_counts["akten"] >= before_counts["akten"]

    laeufe = _laeufe(clean_db)
    assert ("tick", "failed", date(2024, 1, 11)) in laeufe
    assert ("tick", "completed", date(2024, 1, 11)) in laeufe


@pytest.mark.pg_integration
def test_bulk_init_preflight_bad_admin_credentials_leaves_db_unblocked(
    clean_db: psycopg.Connection[tuple[Any, ...]],
) -> None:
    """Regression: fehlende/falsche Admin-Credentials scheitern im Pre-Flight ohne DB-Mutation."""
    bad_env = _sim_env()
    wrong_val = f"invalid_{bad_env['INKASSO_ADMIN_PASSWORD']}"
    bad_env["INKASSO_ADMIN_PASSWORD"] = wrong_val
    bad_env["POSTGRES_PASSWORD"] = wrong_val
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "simulator",
            "bulk-init",
            "--profile",
            "mini",
            "--start-date",
            "2024-01-01",
            "--end-date",
            "2024-01-05",
            "--seed",
            "123",
            "--dq-script",
            str(DQ_SCRIPT),
        ],
        cwd=STACK_DIR,
        env=bad_env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    _assert_exit(proc, 1)
    assert _laeufe(clean_db) == []
    assert all(n == 0 for n in _row_counts(clean_db).values())

    # Danach laeuft bulk-init mit gueltigen Credentials ohne admin-reset sofort sauber durch
    _assert_exit(_bulk_init(date(2024, 1, 1), date(2024, 1, 5)), 0)
