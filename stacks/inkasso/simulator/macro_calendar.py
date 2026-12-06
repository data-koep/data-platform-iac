"""Historischer Makro-Kalender (Deutschland, 1996-2026) fuer den Inkasso-Simulator.

Strikte Trennung in drei Ebenen:
(a) Gesetzliche Vorgaben (Statutory Law):
    - Diskontsatz (1996-1998), Diskontsatz-Ueberleitungs-Gesetz DUEG (1999-2001)
      und Basiszinssatz nach Paragraph 247 BGB (ab 2002-01-01).
(b) Statische historische Referenzdaten (Historical Reference Data):
    - Verbraucherpreisindex Deutschland (Destatis GENESIS 61111-0001, Basis 2020 = 100.0).
    - Historische Zinszeitreihe der Deutschen Bundesbank (1996-01-01 bis 2026-01-01).
(c) Synthetische Modellannahmen (Synthetic Model Assumptions):
    - Krisen-Multiplikatoren fuer 5 historische Stressphasen (dotcom, gfc, covid,
      flut_2021, energie_inflation) inkl. regionaler PLZ- und Branchen-Gewichtung.
"""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from types import MappingProxyType

_QUANT_2 = Decimal("0.01")
_HUNDRED = Decimal("100")

# ---------------------------------------------------------------------------
# (b) Statische historische Referenzdaten: Destatis VPI Deutschland (2020=100)
# Quelle: Statistisches Bundesamt (Destatis), GENESIS-Tabelle 61111-0001
#         Jahresdurchschnitte Verbraucherpreisindex fuer Deutschland (1996-2025)
# ---------------------------------------------------------------------------

_VPI_MIN_YEAR = 1996
_VPI_MAX_YEAR = 2025

VPI_DE_2020_BASE: Mapping[int, Decimal] = MappingProxyType(
    {
        1996: Decimal("71.8"),
        1997: Decimal("73.2"),
        1998: Decimal("73.9"),
        1999: Decimal("74.3"),
        2000: Decimal("75.4"),
        2001: Decimal("76.9"),
        2002: Decimal("78.0"),
        2003: Decimal("78.8"),
        2004: Decimal("80.1"),
        2005: Decimal("81.3"),
        2006: Decimal("82.6"),
        2007: Decimal("84.5"),
        2008: Decimal("86.7"),
        2009: Decimal("87.0"),
        2010: Decimal("87.9"),
        2011: Decimal("89.8"),
        2012: Decimal("91.6"),
        2013: Decimal("92.9"),
        2014: Decimal("93.8"),
        2015: Decimal("94.3"),
        2016: Decimal("94.8"),
        2017: Decimal("96.2"),
        2018: Decimal("97.9"),
        2019: Decimal("99.3"),
        2020: Decimal("100.0"),
        2021: Decimal("103.1"),
        2022: Decimal("110.2"),
        2023: Decimal("116.7"),
        2024: Decimal("119.3"),
        2025: Decimal("121.9"),
    }
)


def get_vpi(year: int) -> Decimal:
    """Liefert den Destatis-VPI (Basis 2020 = 100.0); klemmt ausserhalb 1996..2025."""
    clamped = min(max(year, _VPI_MIN_YEAR), _VPI_MAX_YEAR)
    return VPI_DE_2020_BASE[clamped]


def vpi_index_factor(as_of: date) -> Decimal:
    """Liefert den VPI-Skalierungsfaktor relativ zum Basisjahr 2020 (2020 -> 1.0)."""
    return get_vpi(as_of.year) / _HUNDRED


# ---------------------------------------------------------------------------
# (a)+(b) Gesetzlicher Referenzzinssatz & historische Bundesbank-Zeitreihe:
#   - 1996-01-01 bis 1998-12-31: Diskontsatz der Deutschen Bundesbank
#   - 1999-01-01 bis 2001-12-31: Basiszinssatz nach DUEG
#   - ab 2002-01-01:             Basiszinssatz nach Paragraph 247 BGB
# ---------------------------------------------------------------------------

BASISZINSSATZ_SCHEDULE: tuple[tuple[date, Decimal], ...] = (
    (date(1996, 1, 1), Decimal("3.00")),
    (date(1996, 4, 19), Decimal("2.50")),
    (date(1999, 1, 1), Decimal("2.50")),
    (date(1999, 5, 1), Decimal("1.95")),
    (date(2000, 1, 1), Decimal("2.68")),
    (date(2000, 5, 1), Decimal("3.42")),
    (date(2000, 9, 1), Decimal("4.26")),
    (date(2001, 9, 1), Decimal("3.62")),
    (date(2002, 1, 1), Decimal("2.57")),
    (date(2002, 7, 1), Decimal("2.47")),
    (date(2003, 1, 1), Decimal("1.97")),
    (date(2003, 7, 1), Decimal("1.22")),
    (date(2004, 1, 1), Decimal("1.14")),
    (date(2004, 7, 1), Decimal("1.13")),
    (date(2005, 1, 1), Decimal("1.21")),
    (date(2005, 7, 1), Decimal("1.17")),
    (date(2006, 1, 1), Decimal("1.37")),
    (date(2006, 7, 1), Decimal("1.95")),
    (date(2007, 1, 1), Decimal("2.70")),
    (date(2007, 7, 1), Decimal("3.19")),
    (date(2008, 1, 1), Decimal("3.32")),
    (date(2008, 7, 1), Decimal("3.19")),
    (date(2009, 1, 1), Decimal("1.62")),
    (date(2009, 7, 1), Decimal("0.12")),
    (date(2011, 7, 1), Decimal("0.37")),
    (date(2012, 1, 1), Decimal("0.12")),
    (date(2013, 1, 1), Decimal("-0.13")),
    (date(2013, 7, 1), Decimal("-0.38")),
    (date(2014, 1, 1), Decimal("-0.63")),
    (date(2014, 7, 1), Decimal("-0.73")),
    (date(2015, 1, 1), Decimal("-0.83")),
    (date(2016, 7, 1), Decimal("-0.88")),
    (date(2023, 1, 1), Decimal("1.62")),
    (date(2023, 7, 1), Decimal("3.12")),
    (date(2024, 1, 1), Decimal("3.62")),
    (date(2024, 7, 1), Decimal("3.37")),
    (date(2025, 1, 1), Decimal("2.27")),
    (date(2025, 7, 1), Decimal("1.27")),
    (date(2026, 1, 1), Decimal("1.27")),
)

_BASISZINSSATZ_DATES: tuple[date, ...] = tuple(entry[0] for entry in BASISZINSSATZ_SCHEDULE)


def get_basiszinssatz_pct(as_of: date) -> Decimal:
    """Liefert den historischen Basiszinssatz (in Prozent p.a.) zum Stichtag."""
    idx = bisect_right(_BASISZINSSATZ_DATES, as_of) - 1
    if idx < 0:
        return BASISZINSSATZ_SCHEDULE[0][1]
    return BASISZINSSATZ_SCHEDULE[idx][1]


# ---------------------------------------------------------------------------
# (c) Synthetische Modellannahmen: Historische Stress- & Krisen-Multiplikatoren
# Diese Faktoren sind keine amtlichen Statistiken, sondern dokumentierte
# Simulationsannahmen fuer realistische Makro-Schocks im Inkasso-Portfolio.
# ---------------------------------------------------------------------------

FLUT_2021_PLZ_PREFIXES: frozenset[str] = frozenset({"50", "51", "52", "53", "54"})

_ONE = Decimal("1.00")


@dataclass(frozen=True)
class MacroMultipliers:
    """Aggregierte Krisen-Multiplikatoren fuer einen Stichtag (+ PLZ / Branche)."""

    case_volume_mult: Decimal
    rls_rate_mult: Decimal
    payment_prob_mult: Decimal
    plan_default_mult: Decimal
    active_crises: tuple[str, ...]


@dataclass(frozen=True)
class _CrisisWindow:
    name: str
    start_date: date
    end_date: date
    case_volume_mult: Decimal
    rls_rate_mult: Decimal
    payment_prob_mult: Decimal
    plan_default_mult: Decimal
    plz_prefixes: frozenset[str] | None = None


_CRISIS_WINDOWS: tuple[_CrisisWindow, ...] = (
    # Synthetische Modellannahme: Dotcom- & Arbeitsmarktkrise (2001-2003)
    _CrisisWindow(
        name="dotcom",
        start_date=date(2001, 1, 1),
        end_date=date(2003, 12, 31),
        case_volume_mult=Decimal("1.25"),
        rls_rate_mult=Decimal("1.20"),
        payment_prob_mult=Decimal("0.90"),
        plan_default_mult=Decimal("1.25"),
    ),
    # Synthetische Modellannahme: Globale Finanzkrise (2008-2009, starker Volumen-Spike >= 1.55x)
    _CrisisWindow(
        name="gfc",
        start_date=date(2008, 1, 1),
        end_date=date(2009, 12, 31),
        case_volume_mult=Decimal("1.65"),
        rls_rate_mult=Decimal("1.50"),
        payment_prob_mult=Decimal("0.80"),
        plan_default_mult=Decimal("1.60"),
    ),
    # Synthetische Modellannahme: COVID-19-Lockdowns (2020-03 bis 2021-06)
    _CrisisWindow(
        name="covid",
        start_date=date(2020, 3, 1),
        end_date=date(2021, 6, 30),
        case_volume_mult=Decimal("1.20"),
        rls_rate_mult=Decimal("1.30"),
        payment_prob_mult=Decimal("0.88"),
        plan_default_mult=Decimal("1.35"),
    ),
    # Synthetische Modellannahme: Ahrtal-/NRW-/RLP-Flutkatastrophe (2021 H2, nur PLZ 50*-54*)
    _CrisisWindow(
        name="flut_2021",
        start_date=date(2021, 7, 1),
        end_date=date(2021, 12, 31),
        case_volume_mult=Decimal("3.50"),
        rls_rate_mult=Decimal("3.20"),
        payment_prob_mult=Decimal("0.65"),
        plan_default_mult=Decimal("2.00"),
        plz_prefixes=FLUT_2021_PLZ_PREFIXES,
    ),
    # Synthetische Modellannahme: Energie- & Inflationsschock (2022-2023, Volumen >= 1.45x)
    _CrisisWindow(
        name="energie_inflation",
        start_date=date(2022, 1, 1),
        end_date=date(2023, 12, 31),
        case_volume_mult=Decimal("1.50"),
        rls_rate_mult=Decimal("1.40"),
        payment_prob_mult=Decimal("0.82"),
        plan_default_mult=Decimal("1.45"),
    ),
)

# Zusaetzlicher Branchen-Boost fuer Energieversorger waehrend energie_inflation
_ENERGIE_SECTOR_VOLUME_BOOST = Decimal("1.30")
_ENERGIE_SECTOR_RLS_BOOST = Decimal("1.15")
_ENERGIE_SECTOR_PAYMENT_FACTOR = Decimal("0.92")
_ENERGIE_SECTOR_PLAN_DEFAULT_BOOST = Decimal("1.15")


def _q2(value: Decimal) -> Decimal:
    return value.quantize(_QUANT_2, rounding=ROUND_HALF_UP)


def get_macro_multipliers(
    as_of: date,
    *,
    plz: str | None = None,
    branche: str | None = None,
) -> MacroMultipliers:
    """Berechnet die aktiven Makro-Multiplikatoren fuer Stichtag, PLZ und Branche."""
    case_vol = _ONE
    rls_mult = _ONE
    pay_mult = _ONE
    plan_def = _ONE
    active: list[str] = []

    plz_prefix = plz[:2] if plz is not None and len(plz) >= 2 else None

    for window in _CRISIS_WINDOWS:
        if not (window.start_date <= as_of <= window.end_date):
            continue
        if window.plz_prefixes is not None and plz_prefix not in window.plz_prefixes:
            continue

        active.append(window.name)
        case_vol *= window.case_volume_mult
        rls_mult *= window.rls_rate_mult
        pay_mult *= window.payment_prob_mult
        plan_def *= window.plan_default_mult

        if window.name == "energie_inflation" and branche == "energie":
            case_vol *= _ENERGIE_SECTOR_VOLUME_BOOST
            rls_mult *= _ENERGIE_SECTOR_RLS_BOOST
            pay_mult *= _ENERGIE_SECTOR_PAYMENT_FACTOR
            plan_def *= _ENERGIE_SECTOR_PLAN_DEFAULT_BOOST

    if not active:
        return MacroMultipliers(
            case_volume_mult=_ONE,
            rls_rate_mult=_ONE,
            payment_prob_mult=_ONE,
            plan_default_mult=_ONE,
            active_crises=(),
        )

    return MacroMultipliers(
        case_volume_mult=_q2(case_vol),
        rls_rate_mult=_q2(rls_mult),
        payment_prob_mult=_q2(pay_mult),
        plan_default_mult=_q2(plan_def),
        active_crises=tuple(active),
    )
