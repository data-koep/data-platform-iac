"""Kern-Engine des deterministischen 30-Jahre-Inkasso-Simulators.

Verantwortlichkeiten:
- Gemeinsame `simulate_day()`-Schleife fuer 100 % Aequivalenz zwischen `bulk-init` und `tick`.
- Chunked `COPY ... FROM STDIN` (explizite IDs auf GENERATED ALWAYS) unter `inkasso_app`.
- Transaktionales `tick`-Persistence-Layer unter `inkasso_app`.
- Lifecycle-Orchestrierung: Advisory Lock (301032026), Fail-Fast-Guards, Prepare (`inkasso_admin`),
  Bulk-Load (`inkasso_app`), Finalize (`inkasso_admin`), DQ-Check (`inkasso_etl_ro` Subprocess).
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
import random
import subprocess
import sys
import time
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal

import psycopg
from psycopg import sql

from simulator.domain import (
    CENT,
    RLS_FEE_EUR,
    DebtorAddressHistory,
    DebtorAddressRecord,
    ForderungLedger,
    SchuldnerTyp,
    Tilgungsart,
    TilgungsBuchung,
    allocate_payment_367,
    compute_inkassoverguetung,
    compute_verjaehrung_datum,
    compute_verzugszinsen,
    reverse_payment_rls,
)
from simulator.macro_calendar import (
    FLUT_2021_PLZ_PREFIXES,
    get_macro_multipliers,
    vpi_index_factor,
)

# ---------------------------------------------------------------------------
# Oeffentliche Konstanten & Profile
# ---------------------------------------------------------------------------

SIMULATOR_ADVISORY_LOCK_KEY: int = 301032026

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_GUARD = 2
EXIT_LOCKED = 3

_ZERO = Decimal("0.00")
_RECENT_DEBTOR_WINDOW = 2000
_RLS_LOOKBACK_DAYS = 14
_TERMINAL_AKTEN_STATUSES: frozenset[str] = frozenset(
    {"abgeschlossen_bezahlt", "abgeschlossen_uneinbringlich", "storniert"}
)
_OPEN_FORDERUNG_STATUSES: frozenset[str] = frozenset({"offen", "teilbezahlt"})

_STACK_ROOT = Path(__file__).resolve().parent.parent
_SQL_DIR = _STACK_ROOT / "sql"
_DEFAULT_DQ_SCRIPT = _STACK_ROOT / "dq_check.py"

# Exakte Liste der Sekundaer-Indizes aus stacks/inkasso/sql/02_inkasso_indexes.sql.
# PKs und UNIQUE-Constraints aus 01_inkasso_schema.sql werden NIEMALS gedroppt.
_SECONDARY_INDEX_NAMES: tuple[str, ...] = (
    "mandanten_aktualisiert_idx",
    "schuldner_aktualisiert_idx",
    "schuldner_adressen_aktualisiert_idx",
    "schuldner_adressen_schuldner_idx",
    "akten_aktualisiert_idx",
    "akten_status_idx",
    "akten_mandant_idx",
    "akten_schuldner_idx",
    "akten_uebergabe_idx",
    "forderungen_aktualisiert_idx",
    "forderungen_akte_idx",
    "forderungen_status_idx",
    "mahnstufen_aktualisiert_idx",
    "mahnstufen_akte_datum_idx",
    "zahlungsplaene_aktualisiert_idx",
    "zahlungsplaene_akte_status_idx",
    "zahlungen_aktualisiert_idx",
    "zahlungen_akte_datum_idx",
    "zahlungen_storno_idx",
    "tilgungen_aktualisiert_idx",
    "tilgungen_zahlung_idx",
    "tilgungen_forderung_idx",
    "simulator_laeufe_stichtag_idx",
)


@dataclass(frozen=True)
class ProfileConfig:
    """Konfiguration eines Simulations-Profils."""

    name: str
    base_daily_cases: float
    description: str


PROFILES: Mapping[str, ProfileConfig] = MappingProxyType(
    {
        "mini": ProfileConfig(
            name="mini",
            base_daily_cases=0.25,
            description="~3.000 Akten ueber 30 Jahre (< 20 MB PGDATA, inkl. Makro-Schocks)",
        ),
        "pilot10": ProfileConfig(
            name="pilot10",
            base_daily_cases=9.6,
            description="~120.000 Akten ueber 30 Jahre (10-%-Pilot)",
        ),
        "gb": ProfileConfig(
            name="gb",
            base_daily_cases=96.0,
            description="~1.200.000 Akten ueber 30 Jahre (~3.5-5.0 GiB PGDATA)",
        ),
    }
)


# ---------------------------------------------------------------------------
# Statische synthetische Stammdaten (100 % synthetisch, keine echten PII)
# ---------------------------------------------------------------------------

_BRANCHEN: tuple[str, ...] = (
    "e_commerce",
    "telekommunikation",
    "energie",
    "gesundheit",
    "verlag",
)

_BRANCHE_TO_FORDERUNGSART: Mapping[str, str] = MappingProxyType(
    {
        "e_commerce": "warenlieferung",
        "telekommunikation": "telekommunikation",
        "energie": "energie",
        "gesundheit": "dienstleistung",
        "verlag": "abo",
    }
)

_BRANCHE_AMOUNT_RANGE_2020: Mapping[str, tuple[float, float]] = MappingProxyType(
    {
        "e_commerce": (75.0, 460.0),
        "telekommunikation": (55.0, 310.0),
        "energie": (180.0, 920.0),
        "gesundheit": (110.0, 680.0),
        "verlag": (45.0, 220.0),
    }
)

_MANDANTEN_CATALOG: tuple[tuple[str, str, str, Decimal, int], ...] = (
    ("Nordkauf Versand GmbH", "e_commerce", "erfolgshonorar", Decimal("12.50"), 14),
    ("Rheinmarkt Online AG", "e_commerce", "hybrid", Decimal("9.00"), 14),
    ("Alpenware Direkt GmbH", "e_commerce", "pauschale", Decimal("4.50"), 21),
    ("Spreenetz Mobil GmbH", "telekommunikation", "erfolgshonorar", Decimal("14.00"), 14),
    ("Elbcom Glasfaser AG", "telekommunikation", "hybrid", Decimal("10.00"), 14),
    ("Mainfunk Festnetz GmbH", "telekommunikation", "pauschale", Decimal("5.00"), 14),
    ("RheinStrom Versorgung AG", "energie", "erfolgshonorar", Decimal("11.00"), 21),
    ("NordGas Stadtwerke GmbH", "energie", "hybrid", Decimal("8.50"), 14),
    ("IsarWaerme Energie GmbH", "energie", "pauschale", Decimal("4.00"), 21),
    ("MedPraxis Abrechnung GmbH", "gesundheit", "erfolgshonorar", Decimal("15.00"), 21),
    ("VitaLab Diagnostik AG", "gesundheit", "hybrid", Decimal("10.50"), 21),
    ("DentCare Abrechnungsstelle GmbH", "gesundheit", "pauschale", Decimal("6.00"), 14),
    ("HansePresse Verlag GmbH", "verlag", "erfolgshonorar", Decimal("16.00"), 14),
    ("Suedblatt Medien AG", "verlag", "hybrid", Decimal("11.50"), 14),
    ("Buecherkreis Fachverlag GmbH", "verlag", "pauschale", Decimal("5.50"), 21),
)

_VORNAMEN_W: tuple[str, ...] = (
    "Anna",
    "Lena",
    "Mia",
    "Sophie",
    "Laura",
    "Julia",
    "Hannah",
    "Sabine",
    "Petra",
    "Claudia",
    "Kathrin",
    "Monika",
)
_VORNAMEN_M: tuple[str, ...] = (
    "Lukas",
    "Jonas",
    "Felix",
    "Maximilian",
    "Paul",
    "Thomas",
    "Michael",
    "Stefan",
    "Andreas",
    "Markus",
    "Christian",
    "Martin",
)
_NACHNAMEN: tuple[str, ...] = (
    "Mueller",
    "Schmidt",
    "Schneider",
    "Fischer",
    "Weber",
    "Meyer",
    "Wagner",
    "Becker",
    "Schulz",
    "Hoffmann",
    "Schaefer",
    "Koch",
    "Bauer",
    "Richter",
    "Klein",
    "Wolf",
    "Schroeder",
    "Neumann",
    "Braun",
    "Zimmermann",
)
_FIRMEN_PREFIX: tuple[str, ...] = (
    "Rhein",
    "Nord",
    "Sued",
    "Elb",
    "Main",
    "Hanse",
    "Alpen",
    "Spree",
    "Neckar",
    "Weser",
)
_FIRMEN_SUFFIX: tuple[str, ...] = (
    "Handels GmbH",
    "Bau UG",
    "Logistik KG",
    "Service GmbH",
    "Technik OHG",
    "Gastronomie GmbH",
    "Montage GmbH",
    "Beratung UG",
)
_STRASSEN: tuple[str, ...] = (
    "Hauptstrasse",
    "Bahnhofstrasse",
    "Gartenweg",
    "Lindenallee",
    "Kirchplatz",
    "Schulstrasse",
    "Ringstrasse",
    "Waldweg",
    "Bergstrasse",
    "Marktplatz",
    "Parkstrasse",
    "Muehlenweg",
)

# PLZ 50*-54* (Flutregion 2021 NRW/RLP) vs. uebriges Bundesgebiet
_FLOOD_CITIES: tuple[tuple[str, str], ...] = (
    ("50667", "Koeln"),
    ("50931", "Koeln"),
    ("51373", "Leverkusen"),
    ("52062", "Aachen"),
    ("52349", "Dueren"),
    ("53111", "Bonn"),
    ("53474", "Bad Neuenahr-Ahrweiler"),
    ("53879", "Euskirchen"),
    ("54290", "Trier"),
    ("54550", "Daun"),
)
_OTHER_CITIES: tuple[tuple[str, str], ...] = (
    ("10115", "Berlin"),
    ("10719", "Berlin"),
    ("20095", "Hamburg"),
    ("28195", "Bremen"),
    ("30159", "Hannover"),
    ("40213", "Duesseldorf"),
    ("44135", "Dortmund"),
    ("60311", "Frankfurt am Main"),
    ("70173", "Stuttgart"),
    ("80331", "Muenchen"),
    ("90402", "Nuernberg"),
    ("04109", "Leipzig"),
    ("01067", "Dresden"),
)

_FLOOD_REGION_BASE_SHARE = 0.18

# Eskalationsleiter: (mahnstufe, kanal, gebuehr_eur, neuer_aktenstatus, neues_team)
_ESCALATION_STEPS: tuple[tuple[str, str, Decimal, str, str], ...] = (
    ("inkasso_erstschreiben", "brief", Decimal("0.00"), "vorgerichtlich", "vorgerichtlich_a"),
    ("mahnung_1", "email", Decimal("5.00"), "vorgerichtlich", "vorgerichtlich_a"),
    ("mahnung_2", "brief", Decimal("7.50"), "vorgerichtlich", "vorgerichtlich_b"),
    ("mahnung_3", "brief", Decimal("10.00"), "vorgerichtlich", "vorgerichtlich_b"),
    ("mahnbescheid", "gericht", Decimal("25.00"), "gerichtlich", "gericht_vollstreckung"),
    ("vollstreckungsbescheid", "gericht", Decimal("20.00"), "tituliert", "gericht_vollstreckung"),
    ("gerichtsvollzieher", "gericht", Decimal("30.00"), "tituliert", "gericht_vollstreckung"),
)
_ESCALATION_INDEX: Mapping[str, int] = MappingProxyType(
    {step[0]: idx for idx, step in enumerate(_ESCALATION_STEPS)}
)

_RISK_SPONTANEOUS_PAY_PROB: Mapping[str, float] = MappingProxyType(
    {"A": 0.022, "B": 0.015, "C": 0.009, "D": 0.005}
)
_RISK_PLAN_PAY_MULT: Mapping[str, float] = MappingProxyType(
    {"A": 1.06, "B": 1.00, "C": 0.90, "D": 0.78}
)
_RISK_RLS_MULT: Mapping[str, float] = MappingProxyType({"A": 0.65, "B": 1.00, "C": 1.45, "D": 1.95})


# ---------------------------------------------------------------------------
# Interne Datencontainer (100 % aus den 9 PG-Tabellen rekonstruierbar)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MandantRecord:
    mandant_id: int
    mandant_nr: str
    firmenname: str
    branche: str
    vertragsmodell: str
    erfolgshonorar_prozent: Decimal
    mahnfrist_tage: int
    aktiv: bool = True


@dataclass(frozen=True)
class SchuldnerInsert:
    schuldner_id: int
    schuldner_nr: str
    schuldner_typ: SchuldnerTyp
    anrede: str
    vorname: str | None
    nachname: str | None
    firmenname: str | None
    geburtsdatum: date | None
    bonitaets_score: int
    risikoklasse: str
    insolvenz_flag: bool = False
    kommunikationssperre: bool = False


@dataclass
class DebtorState:
    schuldner_id: int
    schuldner_typ: SchuldnerTyp
    risikoklasse: str
    current_address: DebtorAddressRecord


@dataclass
class ForderungState:
    forderung_id: int
    akte_id: int
    rechnungs_nr: str
    forderungsart: str
    rechnungsdatum: date
    faelligkeitsdatum: date
    verzug_seit: date
    ledger: ForderungLedger
    ist_bestritten: bool = False
    bestreitungsgrund: str | None = None


@dataclass(frozen=True)
class MahnungRecord:
    mahnereignis_id: int
    akte_id: int
    mahnstufe: str
    kanal: str
    versendet_am: date
    frist_bis: date
    zustellstatus: str
    gebuehr_eur: Decimal
    notiz: str | None = None


@dataclass
class ZahlungsplanState:
    zahlungsplan_id: int
    akte_id: int
    vereinbart_am: date
    gesamtbetrag_eur: Decimal
    raten_anzahl: int
    ratenbetrag_eur: Decimal
    faelligkeitstag_im_monat: int
    erste_rate_am: date
    status: str = "aktiv"
    verpasste_raten_folge: int = 0


@dataclass
class ZahlungRecord:
    zahlung_id: int
    akte_id: int
    zahlungsplan_id: int | None
    zahlungs_ref: str
    betrag_eur: Decimal
    buchungsdatum: date
    wertstellungsdatum: date
    zahlungsweg: str
    verwendungszweck: str
    zahlungsstatus: str
    ruecklaeufer_grund: str | None = None
    storno_von_zahlung_id: int | None = None


@dataclass(frozen=True)
class EligibleLastschrift:
    zahlung_id: int
    akte_id: int
    zahlungsplan_id: int | None
    betrag_eur: Decimal
    buchungsdatum: date
    buchungen: tuple[TilgungsBuchung, ...]


@dataclass(frozen=True)
class TilgungRecord:
    zuordnung_id: int
    zahlung_id: int
    forderung_id: int
    tilgungsart: Tilgungsart
    betrag_eur: Decimal
    zugeordnet_am: date


@dataclass
class AkteState:
    akte_id: int
    aktenzeichen: str
    mandant_id: int
    schuldner_id: int
    sachbearbeiter_team: str
    aktenstatus: str
    uebergabe_datum: date
    verjaehrung_datum: date
    risikoklasse: str
    abgeschlossen_am: date | None = None
    forderungen: list[ForderungState] = field(default_factory=list)
    last_mahnung_stufe: str | None = None
    last_mahnung_frist_bis: date | None = None
    active_plan: ZahlungsplanState | None = None
    eligible_lastschriften: list[EligibleLastschrift] = field(default_factory=list)
    last_interest_event_date: date | None = None


@dataclass
class RunCounters:
    neue_akten: int = 0
    neue_mahnungen: int = 0
    neue_zahlungen: int = 0
    neue_ruecklaeufer: int = 0


@dataclass
class ChangeBuffer:
    """Puffert alle Inserts & Updates fuer Chunk-COPY (bulk-init) und Transaktions-Insert (tick)."""

    new_mandanten: dict[int, MandantRecord] = field(default_factory=dict)
    new_schuldner: dict[int, SchuldnerInsert] = field(default_factory=dict)
    new_adressen: dict[int, DebtorAddressRecord] = field(default_factory=dict)
    new_akten: dict[int, AkteState] = field(default_factory=dict)
    new_forderungen: dict[int, ForderungState] = field(default_factory=dict)
    new_mahnungen: dict[int, MahnungRecord] = field(default_factory=dict)
    new_zahlungsplaene: dict[int, ZahlungsplanState] = field(default_factory=dict)
    new_zahlungen: dict[int, ZahlungRecord] = field(default_factory=dict)
    new_tilgungen: dict[int, TilgungRecord] = field(default_factory=dict)

    # Updates fuer bereits in PostgreSQL persistierte Zeilen (nach PK koalesziert)
    upd_adressen: dict[int, DebtorAddressRecord] = field(default_factory=dict)
    upd_akten: dict[int, AkteState] = field(default_factory=dict)
    upd_forderungen: dict[int, ForderungState] = field(default_factory=dict)
    upd_zahlungsplaene: dict[int, ZahlungsplanState] = field(default_factory=dict)
    upd_zahlungen_status: dict[int, str] = field(default_factory=dict)

    def pending_new_rows(self) -> int:
        return (
            len(self.new_mandanten)
            + len(self.new_schuldner)
            + len(self.new_adressen)
            + len(self.new_akten)
            + len(self.new_forderungen)
            + len(self.new_mahnungen)
            + len(self.new_zahlungsplaene)
            + len(self.new_zahlungen)
            + len(self.new_tilgungen)
        )

    def clear(self) -> None:
        self.new_mandanten.clear()
        self.new_schuldner.clear()
        self.new_adressen.clear()
        self.new_akten.clear()
        self.new_forderungen.clear()
        self.new_mahnungen.clear()
        self.new_zahlungsplaene.clear()
        self.new_zahlungen.clear()
        self.new_tilgungen.clear()
        self.upd_adressen.clear()
        self.upd_akten.clear()
        self.upd_forderungen.clear()
        self.upd_zahlungsplaene.clear()
        self.upd_zahlungen_status.clear()

    def mark_address_closed(self, closed_addr: DebtorAddressRecord) -> None:
        if closed_addr.adresse_id in self.new_adressen:
            self.new_adressen[closed_addr.adresse_id] = closed_addr
        else:
            self.upd_adressen[closed_addr.adresse_id] = closed_addr

    def mark_akte_dirty(self, akte: AkteState) -> None:
        if akte.akte_id not in self.new_akten:
            self.upd_akten[akte.akte_id] = akte

    def mark_forderung_dirty(self, ford: ForderungState) -> None:
        if ford.forderung_id not in self.new_forderungen:
            self.upd_forderungen[ford.forderung_id] = ford

    def mark_plan_dirty(self, plan: ZahlungsplanState) -> None:
        if plan.zahlungsplan_id not in self.new_zahlungsplaene:
            self.upd_zahlungsplaene[plan.zahlungsplan_id] = plan

    def mark_zahlung_storniert(self, zahlung_id: int) -> None:
        if zahlung_id in self.new_zahlungen:
            self.new_zahlungen[zahlung_id].zahlungsstatus = "storniert"
        else:
            self.upd_zahlungen_status[zahlung_id] = "storniert"


@dataclass
class SimulationState:
    """Vollstaendiger deterministischer Simulationszustand (1:1 aus PG rekonstruierbar)."""

    mandanten: dict[int, MandantRecord] = field(default_factory=dict)
    mandanten_by_branche: dict[str, list[MandantRecord]] = field(default_factory=dict)
    debtors_by_id: dict[int, DebtorState] = field(default_factory=dict)
    recent_debtor_ids: deque[int] = field(
        default_factory=lambda: deque(maxlen=_RECENT_DEBTOR_WINDOW)
    )
    open_akten: dict[int, AkteState] = field(default_factory=dict)

    next_mandant_id: int = 1
    next_schuldner_id: int = 1
    next_adresse_id: int = 1
    next_akte_id: int = 1
    next_forderung_id: int = 1
    next_mahnereignis_id: int = 1
    next_zahlungsplan_id: int = 1
    next_zahlung_id: int = 1
    next_zuordnung_id: int = 1

    def register_mandant(self, rec: MandantRecord) -> None:
        self.mandanten[rec.mandant_id] = rec
        bucket = self.mandanten_by_branche.setdefault(rec.branche, [])
        bucket.append(rec)

    def prune_evictable_debtors(self) -> None:
        """Entfernt geschlossene Schuldner ausserhalb des Recent-Fensters aus dem RAM."""
        if len(self.debtors_by_id) <= _RECENT_DEBTOR_WINDOW + len(self.open_akten) + 512:
            return
        keep: set[int] = set(self.recent_debtor_ids)
        for akte in self.open_akten.values():
            keep.add(akte.schuldner_id)
        for sid in list(self.debtors_by_id):
            if sid not in keep:
                del self.debtors_by_id[sid]


# ---------------------------------------------------------------------------
# Deterministische Zufallsfunktionen (PYTHONHASHSEED-unabhaengig)
# ---------------------------------------------------------------------------


def make_day_rng(seed: int, profile_name: str, day: date) -> random.Random:
    """Erzeugt einen pro Stichtag unabhaengigen, reproduzierbaren PRNG via SHA-256."""
    payload = f"{seed}|{profile_name}|{day.isoformat()}".encode()
    digest = hashlib.sha256(payload).digest()
    return random.Random(int.from_bytes(digest, "big"))


def _sample_poisson(rng: random.Random, lam: float) -> int:
    """Exakte Poisson-Ziehung ueber Chunking (stabil auch fuer hohe Raten im gb-Profil)."""
    if lam <= 0.0:
        return 0
    total = 0
    remaining = lam
    while remaining > 0.0:
        chunk = min(remaining, 20.0)
        limit = math.exp(-chunk)
        k = 0
        prod = 1.0
        while True:
            k += 1
            prod *= rng.random()
            if prod <= limit:
                break
        total += k - 1
        remaining -= chunk
    return total


def _q2(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def _pick_city(rng: random.Random, *, flood_region: bool) -> tuple[str, str]:
    pool = _FLOOD_CITIES if flood_region else _OTHER_CITIES
    return rng.choice(pool)


def _is_flood_plz(plz: str) -> bool:
    return len(plz) >= 2 and plz[:2] in FLUT_2021_PLZ_PREFIXES


def _akte_open_balance(akte: AkteState) -> Decimal:
    total = _ZERO
    for ford in akte.forderungen:
        if ford.ledger.forderungsstatus not in ("storniert", "ausgebucht"):
            total += ford.ledger.restbetrag_eur
    return total


def _close_akte_bezahlt(akte: AkteState, day: date, buf: ChangeBuffer) -> None:
    akte.aktenstatus = "abgeschlossen_bezahlt"
    akte.abgeschlossen_am = day
    akte.eligible_lastschriften.clear()
    buf.mark_akte_dirty(akte)


def _close_akte_uneinbringlich(akte: AkteState, day: date, buf: ChangeBuffer) -> None:
    akte.aktenstatus = "abgeschlossen_uneinbringlich"
    akte.abgeschlossen_am = day
    akte.eligible_lastschriften.clear()
    buf.mark_akte_dirty(akte)
    for ford in akte.forderungen:
        if ford.ledger.forderungsstatus in _OPEN_FORDERUNG_STATUSES:
            ford.ledger.forderungsstatus = "ausgebucht"
            buf.mark_forderung_dirty(ford)


# ---------------------------------------------------------------------------
# Gemeinsame Tages-Simulationsfunktion (bulk-init & tick 100 % identisch)
# ---------------------------------------------------------------------------


def _ensure_mandanten(state: SimulationState, buf: ChangeBuffer) -> None:
    if state.mandanten:
        return
    for firmenname, branche, modell, honorar, frist in _MANDANTEN_CATALOG:
        mid = state.next_mandant_id
        state.next_mandant_id += 1
        rec = MandantRecord(
            mandant_id=mid,
            mandant_nr=f"MND-{mid:03d}",
            firmenname=firmenname,
            branche=branche,
            vertragsmodell=modell,
            erfolgshonorar_prozent=honorar,
            mahnfrist_tage=frist,
            aktiv=True,
        )
        state.register_mandant(rec)
        buf.new_mandanten[mid] = rec


def _accrue_akte_interest_until(
    state: SimulationState,
    akte: AkteState,
    day: date,
    buf: ChangeBuffer,
    *,
    period_start: date | None = None,
) -> None:
    """Schreibt Verzugszinsen seit dem letzten Zinsanker bis `day` cent-genau fort."""
    if akte.uebergabe_datum >= day:
        return
    base_start = period_start if period_start is not None else day.replace(day=1)
    accrual_start = max(akte.uebergabe_datum, base_start)
    if akte.last_interest_event_date is not None and akte.last_interest_event_date > accrual_start:
        accrual_start = akte.last_interest_event_date
    if accrual_start >= day:
        return

    debtor = state.debtors_by_id[akte.schuldner_id]
    for ford in akte.forderungen:
        if ford.ledger.forderungsstatus not in _OPEN_FORDERUNG_STATUSES:
            continue
        principal = ford.ledger.offen_hauptforderung_eur
        if principal <= _ZERO:
            continue
        delta = compute_verzugszinsen(principal, accrual_start, day, debtor.schuldner_typ)
        if delta > _ZERO:
            ford.ledger.verzugszinsen_eur += delta
            ford.ledger.refresh_status()
            buf.mark_forderung_dirty(ford)


def _accrue_monthly_interest(state: SimulationState, day: date, buf: ChangeBuffer) -> None:
    if day.day != 1:
        return
    prev_month_first = (day - timedelta(days=1)).replace(day=1)
    for akte_id in sorted(state.open_akten):
        _accrue_akte_interest_until(
            state,
            state.open_akten[akte_id],
            day,
            buf,
            period_start=prev_month_first,
        )


def _process_rls(
    state: SimulationState,
    day: date,
    rng: random.Random,
    buf: ChangeBuffer,
    counters: RunCounters,
) -> None:
    cutoff = day - timedelta(days=_RLS_LOOKBACK_DAYS)
    for akte_id in sorted(state.open_akten):
        akte = state.open_akten[akte_id]
        if not akte.eligible_lastschriften:
            continue

        debtor = state.debtors_by_id[akte.schuldner_id]
        mandant = state.mandanten[akte.mandant_id]
        mult = get_macro_multipliers(day, plz=debtor.current_address.plz, branche=mandant.branche)
        risk_mult = _RISK_RLS_MULT[akte.risikoklasse]
        daily_rls_prob = min(0.18, 0.015 * risk_mult * float(mult.rls_rate_mult))

        remaining_eligible: list[EligibleLastschrift] = []
        ledgers = [f.ledger for f in akte.forderungen]
        ford_by_id = {f.forderung_id: f for f in akte.forderungen}

        for item in akte.eligible_lastschriften:
            if item.buchungsdatum < cutoff:
                continue
            age_days = (day - item.buchungsdatum).days
            if 3 <= age_days <= 10 and rng.random() < daily_rls_prob:
                _accrue_akte_interest_until(state, akte, day, buf)
                reversals = reverse_payment_rls(ledgers, item.buchungen, rls_fee_eur=RLS_FEE_EUR)
                akte.last_interest_event_date = day
                buf.mark_zahlung_storniert(item.zahlung_id)

                rls_zid = state.next_zahlung_id
                state.next_zahlung_id += 1
                reason = rng.choice(("AM04", "AC04", "MD01", "MS03"))
                rls_zahlung = ZahlungRecord(
                    zahlung_id=rls_zid,
                    akte_id=akte.akte_id,
                    zahlungsplan_id=item.zahlungsplan_id,
                    zahlungs_ref=f"RLS-{day.strftime('%Y%m%d')}-{rls_zid:09d}",
                    betrag_eur=-item.betrag_eur,
                    buchungsdatum=day,
                    wertstellungsdatum=day,
                    zahlungsweg="lastschrift",
                    verwendungszweck=f"Ruecklastschrift zu Zahlung {item.zahlung_id}",
                    zahlungsstatus="ruecklastschrift",
                    ruecklaeufer_grund=reason,
                    storno_von_zahlung_id=item.zahlung_id,
                )
                buf.new_zahlungen[rls_zid] = rls_zahlung

                for rev in reversals:
                    tid = state.next_zuordnung_id
                    state.next_zuordnung_id += 1
                    buf.new_tilgungen[tid] = TilgungRecord(
                        zuordnung_id=tid,
                        zahlung_id=rls_zid,
                        forderung_id=rev.forderung_id,
                        tilgungsart=rev.tilgungsart,
                        betrag_eur=rev.betrag_eur,
                        zugeordnet_am=day,
                    )
                    buf.mark_forderung_dirty(ford_by_id[rev.forderung_id])

                if (
                    akte.active_plan is not None
                    and item.zahlungsplan_id == akte.active_plan.zahlungsplan_id
                ):
                    akte.active_plan.verpasste_raten_folge += 1
                    if akte.active_plan.verpasste_raten_folge >= 2:
                        akte.active_plan.status = "geplatzt"
                        buf.mark_plan_dirty(akte.active_plan)
                        akte.active_plan = None
                        akte.aktenstatus = "vorgerichtlich"
                        akte.sachbearbeiter_team = "vorgerichtlich_b"
                        buf.mark_akte_dirty(akte)
                    else:
                        buf.mark_plan_dirty(akte.active_plan)

                counters.neue_ruecklaeufer += 1
            else:
                remaining_eligible.append(item)

        akte.eligible_lastschriften = remaining_eligible


def _record_payment(
    state: SimulationState,
    akte: AkteState,
    day: date,
    amount: Decimal,
    *,
    zahlungsweg: str,
    zahlungsplan_id: int | None,
    verwendungszweck: str,
    buf: ChangeBuffer,
    counters: RunCounters,
    full_payoff: bool = False,
) -> bool:
    """Verbucht eine Zahlung via Paragraph 367 Abs. 1 BGB. Gibt True zurueck wenn Akte bezahlt."""
    _accrue_akte_interest_until(state, akte, day, buf)
    effective_amount = _akte_open_balance(akte) if full_payoff else amount
    if effective_amount <= _ZERO:
        return False
    ledgers = [f.ledger for f in akte.forderungen]
    buchungen = allocate_payment_367(ledgers, effective_amount)
    actual_paid = sum((b.betrag_eur for b in buchungen), _ZERO)
    if actual_paid <= _ZERO:
        return False
    akte.last_interest_event_date = day

    new_rest = _akte_open_balance(akte)
    is_settled = new_rest <= _ZERO
    effective_weg = "ueberweisung" if (is_settled and zahlungsweg == "lastschrift") else zahlungsweg

    zid = state.next_zahlung_id
    state.next_zahlung_id += 1
    zahlung = ZahlungRecord(
        zahlung_id=zid,
        akte_id=akte.akte_id,
        zahlungsplan_id=zahlungsplan_id,
        zahlungs_ref=f"ZLG-{day.strftime('%Y%m%d')}-{zid:09d}",
        betrag_eur=actual_paid,
        buchungsdatum=day,
        wertstellungsdatum=day,
        zahlungsweg=effective_weg,
        verwendungszweck=verwendungszweck,
        zahlungsstatus="verbucht",
    )
    buf.new_zahlungen[zid] = zahlung

    ford_by_id = {f.forderung_id: f for f in akte.forderungen}
    for b in buchungen:
        tid = state.next_zuordnung_id
        state.next_zuordnung_id += 1
        buf.new_tilgungen[tid] = TilgungRecord(
            zuordnung_id=tid,
            zahlung_id=zid,
            forderung_id=b.forderung_id,
            tilgungsart=b.tilgungsart,
            betrag_eur=b.betrag_eur,
            zugeordnet_am=day,
        )
        buf.mark_forderung_dirty(ford_by_id[b.forderung_id])

    counters.neue_zahlungen += 1

    if is_settled:
        if akte.active_plan is not None:
            akte.active_plan.status = "erfuellt"
            buf.mark_plan_dirty(akte.active_plan)
            akte.active_plan = None
        _close_akte_bezahlt(akte, day, buf)
        return True

    if effective_weg == "lastschrift":
        akte.eligible_lastschriften.append(
            EligibleLastschrift(
                zahlung_id=zid,
                akte_id=akte.akte_id,
                zahlungsplan_id=zahlungsplan_id,
                betrag_eur=actual_paid,
                buchungsdatum=day,
                buchungen=tuple(buchungen),
            )
        )
    return False


def _process_installment_plans(
    state: SimulationState,
    day: date,
    rng: random.Random,
    buf: ChangeBuffer,
    counters: RunCounters,
    closed_ids: list[int],
) -> None:
    for akte_id in sorted(state.open_akten):
        akte = state.open_akten[akte_id]
        plan = akte.active_plan
        if plan is None:
            continue
        is_first_due = day == plan.erste_rate_am
        is_recurring_due = (day.year, day.month) > (
            plan.erste_rate_am.year,
            plan.erste_rate_am.month,
        ) and day.day == plan.faelligkeitstag_im_monat
        if not (is_first_due or is_recurring_due):
            continue

        rest = _akte_open_balance(akte)
        if rest <= _ZERO:
            plan.status = "erfuellt"
            buf.mark_plan_dirty(plan)
            akte.active_plan = None
            _close_akte_bezahlt(akte, day, buf)
            closed_ids.append(akte_id)
            continue

        debtor = state.debtors_by_id[akte.schuldner_id]
        mandant = state.mandanten[akte.mandant_id]
        mult = get_macro_multipliers(day, plz=debtor.current_address.plz, branche=mandant.branche)
        pay_prob = (
            0.85
            * _RISK_PLAN_PAY_MULT[akte.risikoklasse]
            * float(mult.payment_prob_mult)
            / math.sqrt(max(1.0, float(mult.plan_default_mult)))
        )
        pay_prob = min(0.95, max(0.25, pay_prob))

        if rng.random() < pay_prob:
            plan.verpasste_raten_folge = 0
            buf.mark_plan_dirty(plan)
            is_final_installment = plan.ratenbetrag_eur >= rest
            pay_amount = min(plan.ratenbetrag_eur, rest)
            weg = "lastschrift" if rng.random() < 0.70 else "ueberweisung"
            settled = _record_payment(
                state,
                akte,
                day,
                pay_amount,
                zahlungsweg=weg,
                zahlungsplan_id=plan.zahlungsplan_id,
                verwendungszweck=f"Rate {akte.aktenzeichen}",
                buf=buf,
                counters=counters,
                full_payoff=is_final_installment,
            )
            if settled:
                closed_ids.append(akte_id)
        else:
            plan.verpasste_raten_folge += 1
            if plan.verpasste_raten_folge >= 2:
                plan.status = "geplatzt"
                buf.mark_plan_dirty(plan)
                akte.active_plan = None
                akte.aktenstatus = "vorgerichtlich"
                akte.sachbearbeiter_team = "vorgerichtlich_b"
                buf.mark_akte_dirty(akte)
            else:
                buf.mark_plan_dirty(plan)


def _apply_scd2_move(
    state: SimulationState,
    debtor: DebtorState,
    day: date,
    rng: random.Random,
    buf: ChangeBuffer,
) -> None:
    if day <= debtor.current_address.gueltig_ab:
        return
    stay_flood = _is_flood_plz(debtor.current_address.plz)
    # 90 % bleiben in derselben Region (Flutregion vs. uebriges Bundesgebiet)
    target_flood = stay_flood if rng.random() < 0.90 else (not stay_flood)
    plz, ort = _pick_city(rng, flood_region=target_flood)
    strasse = rng.choice(_STRASSEN)
    hausnummer = str(rng.randint(1, 140))

    new_aid = state.next_adresse_id
    state.next_adresse_id += 1
    history = DebtorAddressHistory(debtor.schuldner_id, [debtor.current_address])
    closed_prev, new_rec = history.apply_address_change(
        new_adresse_id=new_aid,
        change_date=day,
        strasse=strasse,
        hausnummer=hausnummer,
        plz=plz,
        ort=ort,
        old_status="unbekannt_verzogen",
        new_status="gueltig",
    )
    debtor.current_address = new_rec
    buf.mark_address_closed(closed_prev)
    buf.new_adressen[new_aid] = new_rec


def _process_open_cases(
    state: SimulationState,
    day: date,
    rng: random.Random,
    buf: ChangeBuffer,
    counters: RunCounters,
    closed_ids: list[int],
) -> None:
    closed_set = set(closed_ids)
    for akte_id in sorted(state.open_akten):
        if akte_id in closed_set:
            continue
        akte = state.open_akten[akte_id]
        if akte.active_plan is not None:
            continue

        rest = _akte_open_balance(akte)
        if rest <= _ZERO:
            _close_akte_bezahlt(akte, day, buf)
            closed_ids.append(akte_id)
            continue

        debtor = state.debtors_by_id[akte.schuldner_id]
        mandant = state.mandanten[akte.mandant_id]
        mult = get_macro_multipliers(day, plz=debtor.current_address.plz, branche=mandant.branche)

        # (a) Spontanzahlung (Voll- oder Teilzahlung)
        if day > akte.uebergabe_datum:
            spont_prob = _RISK_SPONTANEOUS_PAY_PROB[akte.risikoklasse] * float(
                mult.payment_prob_mult
            )
            if rng.random() < spont_prob:
                full_prob = 0.55 if akte.risikoklasse in ("A", "B") else 0.30
                is_full_payoff = rng.random() < full_prob or rest <= Decimal("25.00")
                if is_full_payoff:
                    pay_amount = rest
                    if akte.aktenstatus in ("gerichtlich", "tituliert") and rng.random() < 0.20:
                        weg = "gerichtsvollzieher"
                    elif rng.random() < 0.15:
                        weg = "mandant_direktzahlung"
                    else:
                        weg = "ueberweisung"
                else:
                    ratio = Decimal(str(round(rng.uniform(0.25, 0.60), 2)))
                    pay_amount = min(rest, max(Decimal("10.00"), _q2(rest * ratio)))
                    weg = "lastschrift" if rng.random() < 0.45 else "ueberweisung"

                settled = _record_payment(
                    state,
                    akte,
                    day,
                    pay_amount,
                    zahlungsweg=weg,
                    zahlungsplan_id=None,
                    verwendungszweck=f"Zahlung {akte.aktenzeichen}",
                    buf=buf,
                    counters=counters,
                    full_payoff=is_full_payoff,
                )
                if settled:
                    closed_ids.append(akte_id)
                    continue
                rest = _akte_open_balance(akte)

        # (b) Ratenzahlungsvereinbarung
        if (
            day > akte.uebergabe_datum
            and akte.aktenstatus in ("vorgerichtlich", "gerichtlich")
            and rest >= Decimal("80.00")
            and rng.random() < (0.004 * float(mult.payment_prob_mult))
        ):
            raten_anzahl = rng.randint(3, 12)
            ratenbetrag = max(
                Decimal("15.00"),
                _q2(rest / Decimal(raten_anzahl)),
            )
            pid = state.next_zahlungsplan_id
            state.next_zahlungsplan_id += 1
            raw_first_due = day + timedelta(days=rng.randint(7, 25))
            if raw_first_due.day > 28:
                next_year = raw_first_due.year + (1 if raw_first_due.month == 12 else 0)
                next_month = (raw_first_due.month % 12) + 1
                erste_rate_am = date(next_year, next_month, 1)
            else:
                erste_rate_am = raw_first_due
            plan = ZahlungsplanState(
                zahlungsplan_id=pid,
                akte_id=akte.akte_id,
                vereinbart_am=day,
                gesamtbetrag_eur=rest,
                raten_anzahl=raten_anzahl,
                ratenbetrag_eur=ratenbetrag,
                faelligkeitstag_im_monat=erste_rate_am.day,
                erste_rate_am=erste_rate_am,
                status="aktiv",
                verpasste_raten_folge=0,
            )
            akte.active_plan = plan
            akte.aktenstatus = "ratenzahlung"
            akte.sachbearbeiter_team = "ratenzahlung"
            buf.new_zahlungsplaene[pid] = plan
            buf.mark_akte_dirty(akte)
            continue

        # (c) Mahneskalation & SCD2-Adresswechsel bei Unzustellbarkeit
        if akte.last_mahnung_stufe is None:
            if day >= akte.uebergabe_datum + timedelta(days=1):
                stufe, kanal, gebuehr, new_status, new_team = _ESCALATION_STEPS[0]
                mid = state.next_mahnereignis_id
                state.next_mahnereignis_id += 1
                frist_bis = day + timedelta(days=mandant.mahnfrist_tage)
                buf.new_mahnungen[mid] = MahnungRecord(
                    mahnereignis_id=mid,
                    akte_id=akte.akte_id,
                    mahnstufe=stufe,
                    kanal=kanal,
                    versendet_am=day,
                    frist_bis=frist_bis,
                    zustellstatus="zugestellt",
                    gebuehr_eur=gebuehr,
                )
                akte.last_mahnung_stufe = stufe
                akte.last_mahnung_frist_bis = frist_bis
                akte.aktenstatus = new_status
                akte.sachbearbeiter_team = new_team
                buf.mark_akte_dirty(akte)
                counters.neue_mahnungen += 1
        elif akte.last_mahnung_frist_bis is not None and day > akte.last_mahnung_frist_bis:
            cur_idx = _ESCALATION_INDEX.get(akte.last_mahnung_stufe, len(_ESCALATION_STEPS) - 1)
            if cur_idx >= len(_ESCALATION_STEPS) - 1:
                if day > akte.last_mahnung_frist_bis + timedelta(days=14):
                    _close_akte_uneinbringlich(akte, day, buf)
                    closed_ids.append(akte_id)
                    continue
            else:
                stufe, kanal, gebuehr, new_status, new_team = _ESCALATION_STEPS[cur_idx + 1]
                zustell = "zugestellt"
                if kanal == "brief" and rng.random() < 0.08:
                    zustell = "unzustellbar"
                    _apply_scd2_move(state, debtor, day, rng, buf)

                if gebuehr > _ZERO:
                    for ford in akte.forderungen:
                        if ford.ledger.forderungsstatus in _OPEN_FORDERUNG_STATUSES:
                            ford.ledger.mahngebuehren_eur += gebuehr
                            ford.ledger.refresh_status()
                            buf.mark_forderung_dirty(ford)
                            break

                mid = state.next_mahnereignis_id
                state.next_mahnereignis_id += 1
                frist_bis = day + timedelta(days=mandant.mahnfrist_tage)
                buf.new_mahnungen[mid] = MahnungRecord(
                    mahnereignis_id=mid,
                    akte_id=akte.akte_id,
                    mahnstufe=stufe,
                    kanal=kanal,
                    versendet_am=day,
                    frist_bis=frist_bis,
                    zustellstatus=zustell,
                    gebuehr_eur=gebuehr,
                )
                akte.last_mahnung_stufe = stufe
                akte.last_mahnung_frist_bis = frist_bis
                akte.aktenstatus = new_status
                akte.sachbearbeiter_team = new_team
                buf.mark_akte_dirty(akte)
                counters.neue_mahnungen += 1

        # (d) Verjaehrungs-Ausbuchung
        if day >= akte.verjaehrung_datum and akte.aktenstatus not in ("tituliert", "ratenzahlung"):
            _close_akte_uneinbringlich(akte, day, buf)
            closed_ids.append(akte_id)


def _create_new_debtor(
    state: SimulationState,
    day: date,
    rng: random.Random,
    *,
    flood_region: bool,
    buf: ChangeBuffer,
) -> DebtorState:
    sid = state.next_schuldner_id
    state.next_schuldner_id += 1
    styp: SchuldnerTyp = "gewerbe" if rng.random() < 0.20 else "privatperson"

    score = rng.randint(120, 580)
    if score >= 450:
        risiko = "A"
    elif score >= 320:
        risiko = "B"
    elif score >= 210:
        risiko = "C"
    else:
        risiko = "D"

    if styp == "gewerbe":
        anrede = "Firma"
        vorname = None
        nachname = None
        firmenname: str | None = f"{rng.choice(_FIRMEN_PREFIX)}-{rng.choice(_FIRMEN_SUFFIX)}"
        geburtsdatum = None
    else:
        if rng.random() < 0.50:
            anrede = "Frau"
            vorname = rng.choice(_VORNAMEN_W)
        else:
            anrede = "Herr"
            vorname = rng.choice(_VORNAMEN_M)
        nachname = rng.choice(_NACHNAMEN)
        firmenname = None
        birth_year = max(1925, day.year - rng.randint(20, 70))
        birth_month = rng.randint(1, 12)
        birth_day = rng.randint(1, 28)
        geburtsdatum = date(birth_year, birth_month, birth_day)

    buf.new_schuldner[sid] = SchuldnerInsert(
        schuldner_id=sid,
        schuldner_nr=f"SCH-{sid:08d}",
        schuldner_typ=styp,
        anrede=anrede,
        vorname=vorname,
        nachname=nachname,
        firmenname=firmenname,
        geburtsdatum=geburtsdatum,
        bonitaets_score=score,
        risikoklasse=risiko,
    )

    aid = state.next_adresse_id
    state.next_adresse_id += 1
    plz, ort = _pick_city(rng, flood_region=flood_region)
    addr = DebtorAddressRecord(
        adresse_id=aid,
        schuldner_id=sid,
        strasse=rng.choice(_STRASSEN),
        hausnummer=str(rng.randint(1, 140)),
        plz=plz,
        ort=ort,
        gueltig_ab=day - timedelta(days=rng.randint(30, 720)),
        gueltig_bis=None,
        ist_aktuell=True,
        land="DE",
        adressstatus="gueltig",
    )
    buf.new_adressen[aid] = addr

    debtor = DebtorState(
        schuldner_id=sid,
        schuldner_typ=styp,
        risikoklasse=risiko,
        current_address=addr,
    )
    state.debtors_by_id[sid] = debtor
    state.recent_debtor_ids.append(sid)
    return debtor


def _generate_new_cases(
    state: SimulationState,
    day: date,
    rng: random.Random,
    profile: ProfileConfig,
    buf: ChangeBuffer,
    counters: RunCounters,
) -> None:
    buckets: list[tuple[bool, str, float]] = []
    total_lambda = 0.0
    for is_flood, reg_share, sample_plz in (
        (True, _FLOOD_REGION_BASE_SHARE, "53111"),
        (False, 1.0 - _FLOOD_REGION_BASE_SHARE, "10115"),
    ):
        for branche in _BRANCHEN:
            mult = get_macro_multipliers(day, plz=sample_plz, branche=branche)
            lam = profile.base_daily_cases * reg_share * 0.20 * float(mult.case_volume_mult)
            buckets.append((is_flood, branche, lam))
            total_lambda += lam

    n_new = _sample_poisson(rng, total_lambda)
    if n_new <= 0:
        return

    weights = [b[2] for b in buckets]
    vpi_factor = vpi_index_factor(day)

    for _ in range(n_new):
        is_flood, branche, _ = rng.choices(buckets, weights=weights, k=1)[0]
        mandant = rng.choice(state.mandanten_by_branche[branche])

        # 25 % Wiederholungsschuldner aus deterministischem Recent-Window (gleiche Region)
        debtor: DebtorState | None = None
        if state.recent_debtor_ids and rng.random() < 0.25:
            candidates = [
                sid
                for sid in state.recent_debtor_ids
                if _is_flood_plz(state.debtors_by_id[sid].current_address.plz) == is_flood
            ]
            if candidates:
                debtor = state.debtors_by_id[rng.choice(candidates)]

        if debtor is None:
            debtor = _create_new_debtor(state, day, rng, flood_region=is_flood, buf=buf)

        aid = state.next_akte_id
        state.next_akte_id += 1
        team = "vorgerichtlich_a" if rng.random() < 0.60 else "vorgerichtlich_b"
        n_claims = 1 if rng.random() < 0.65 else 2

        lo, hi = _BRANCHE_AMOUNT_RANGE_2020[branche]
        forderungsart = _BRANCHE_TO_FORDERUNGSART[branche]
        forderungen: list[ForderungState] = []
        verjaehrung_dates: list[date] = []

        for _claim_idx in range(n_claims):
            fid = state.next_forderung_id
            state.next_forderung_id += 1
            rechnungsdatum = day - timedelta(days=rng.randint(60, 105))
            faelligkeitsdatum = rechnungsdatum + timedelta(days=14)
            verzug_seit = faelligkeitsdatum + timedelta(days=1)

            base_2020 = Decimal(str(round(rng.uniform(lo, hi), 2)))
            b2b_mult = Decimal("1.75") if debtor.schuldner_typ == "gewerbe" else Decimal("1.00")
            ursprung = max(Decimal("15.00"), _q2(base_2020 * b2b_mult * vpi_factor))
            zinsen = compute_verzugszinsen(ursprung, verzug_seit, day, debtor.schuldner_typ)
            inkasso_fee = compute_inkassoverguetung(ursprung)
            mahn_fee = Decimal("5.00")

            ledger = ForderungLedger(
                forderung_id=fid,
                ursprungsbetrag_eur=ursprung,
                mahngebuehren_eur=mahn_fee,
                verzugszinsen_eur=zinsen,
                inkassoverguetung_eur=inkasso_fee,
                forderungsstatus="offen",
            )
            fstate = ForderungState(
                forderung_id=fid,
                akte_id=aid,
                rechnungs_nr=f"RE-{day.year}-{fid:08d}",
                forderungsart=forderungsart,
                rechnungsdatum=rechnungsdatum,
                faelligkeitsdatum=faelligkeitsdatum,
                verzug_seit=verzug_seit,
                ledger=ledger,
            )
            forderungen.append(fstate)
            buf.new_forderungen[fid] = fstate
            verjaehrung_dates.append(
                compute_verjaehrung_datum(faelligkeitsdatum, uebergabe_datum=day)
            )

        akte = AkteState(
            akte_id=aid,
            aktenzeichen=f"IK-{day.year}-{aid:07d}",
            mandant_id=mandant.mandant_id,
            schuldner_id=debtor.schuldner_id,
            sachbearbeiter_team=team,
            aktenstatus="neu",
            uebergabe_datum=day,
            verjaehrung_datum=max(verjaehrung_dates),
            risikoklasse=debtor.risikoklasse,
            abgeschlossen_am=None,
            forderungen=forderungen,
        )
        state.open_akten[aid] = akte
        buf.new_akten[aid] = akte
        counters.neue_akten += 1


def simulate_day(
    state: SimulationState,
    day: date,
    rng: random.Random,
    profile: ProfileConfig,
    buf: ChangeBuffer,
    counters: RunCounters,
) -> None:
    """Fuehrt exakt einen deterministischen Simulationstag aus (bulk-init & tick identisch)."""
    _ensure_mandanten(state, buf)
    _accrue_monthly_interest(state, day, buf)
    _process_rls(state, day, rng, buf, counters)

    closed_ids: list[int] = []
    _process_installment_plans(state, day, rng, buf, counters, closed_ids)
    _process_open_cases(state, day, rng, buf, counters, closed_ids)

    for cid in closed_ids:
        state.open_akten.pop(cid, None)

    _generate_new_cases(state, day, rng, profile, buf, counters)
    state.prune_evictable_debtors()


# ---------------------------------------------------------------------------
# PostgreSQL-Verbindungen & Umgebungsvariablen
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PgRoleConfig:
    host: str
    port: int
    dbname: str
    user: str
    password: str


def _env_first(*keys: str, default: str = "") -> str:
    for key in keys:
        val = os.environ.get(key)
        if val is not None and val != "":
            return val
    return default


def resolve_app_pg_config() -> PgRoleConfig:
    return PgRoleConfig(
        host=_env_first("INKASSO_PGHOST", "INKASSO_PG_HOST", "PG_TEST_HOST", default="127.0.0.1"),
        port=int(_env_first("INKASSO_PGPORT", "INKASSO_PG_PORT", "PG_TEST_PORT", default="5432")),
        dbname=_env_first(
            "INKASSO_PGDATABASE", "INKASSO_PG_DB", "POSTGRES_DB", "PG_TEST_DB", default="inkasso"
        ),
        user=_env_first("INKASSO_PGUSER", default="inkasso_app"),
        password=_env_first("INKASSO_PGPASSWORD", "PG_TEST_APP_PASSWORD", default=""),
    )


def resolve_admin_pg_config() -> PgRoleConfig:
    return PgRoleConfig(
        host=_env_first("INKASSO_PGHOST", "INKASSO_PG_HOST", "PG_TEST_HOST", default="127.0.0.1"),
        port=int(_env_first("INKASSO_PGPORT", "INKASSO_PG_PORT", "PG_TEST_PORT", default="5432")),
        dbname=_env_first(
            "INKASSO_PGDATABASE", "INKASSO_PG_DB", "POSTGRES_DB", "PG_TEST_DB", default="inkasso"
        ),
        user=_env_first(
            "INKASSO_ADMIN_USER", "POSTGRES_USER", "PG_TEST_ADMIN_USER", default="inkasso_admin"
        ),
        password=_env_first(
            "INKASSO_ADMIN_PASSWORD",
            "POSTGRES_PASSWORD",
            "PG_TEST_ADMIN_PASSWORD",
            default="",
        ),
    )


def resolve_ro_pg_config() -> PgRoleConfig:
    return PgRoleConfig(
        host=_env_first("INKASSO_PG_HOST", "INKASSO_PGHOST", "PG_TEST_HOST", default="127.0.0.1"),
        port=int(_env_first("INKASSO_PG_PORT", "INKASSO_PGPORT", "PG_TEST_PORT", default="5432")),
        dbname=_env_first("INKASSO_PG_DB", "INKASSO_PGDATABASE", "PG_TEST_DB", default="inkasso"),
        user=_env_first("INKASSO_PG_USER", default="inkasso_etl_ro"),
        password=_env_first("INKASSO_ETL_RO_PASSWORD", "PG_TEST_RO_PASSWORD", default=""),
    )


def _connect(cfg: PgRoleConfig, *, autocommit: bool = True) -> psycopg.Connection[tuple[Any, ...]]:
    return psycopg.connect(
        host=cfg.host,
        port=cfg.port,
        dbname=cfg.dbname,
        user=cfg.user,
        password=cfg.password,
        autocommit=autocommit,
        connect_timeout=10,
    )


def _try_acquire_advisory_lock(conn: psycopg.Connection[tuple[Any, ...]]) -> bool:
    with conn.cursor() as cur:
        cur.execute("SELECT pg_try_advisory_lock(%s)", (SIMULATOR_ADVISORY_LOCK_KEY,))
        row = cur.fetchone()
    return bool(row and row[0])


def _release_advisory_lock(conn: psycopg.Connection[tuple[Any, ...]]) -> None:
    with contextlib.suppress(psycopg.Error), conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_unlock(%s)", (SIMULATOR_ADVISORY_LOCK_KEY,))


# ---------------------------------------------------------------------------
# Persistenz: Bulk-COPY Flush (inkasso_app) & Tick INSERT/UPDATE (inkasso_app)
# ---------------------------------------------------------------------------


def _apply_pending_address_updates(
    cur: psycopg.Cursor[tuple[Any, ...]],
    buf: ChangeBuffer,
) -> None:
    if not buf.upd_adressen:
        return
    cur.executemany(
        """
        UPDATE inkasso.schuldner_adressen
        SET gueltig_bis = %s, ist_aktuell = %s, adressstatus = %s
        WHERE adresse_id = %s
        """,
        [
            (a.gueltig_bis, a.ist_aktuell, a.adressstatus, a.adresse_id)
            for a in buf.upd_adressen.values()
        ],
    )


def _apply_pending_non_address_updates(
    cur: psycopg.Cursor[tuple[Any, ...]],
    buf: ChangeBuffer,
) -> None:
    if buf.upd_akten:
        cur.executemany(
            """
            UPDATE inkasso.akten
            SET sachbearbeiter_team = %s, aktenstatus = %s, abgeschlossen_am = %s
            WHERE akte_id = %s
            """,
            [
                (a.sachbearbeiter_team, a.aktenstatus, a.abgeschlossen_am, a.akte_id)
                for a in buf.upd_akten.values()
            ],
        )

    if buf.upd_forderungen:
        cur.executemany(
            """
            UPDATE inkasso.forderungen
            SET mahngebuehren_eur = %s, verzugszinsen_eur = %s, forderungsstatus = %s
            WHERE forderung_id = %s
            """,
            [
                (
                    f.ledger.mahngebuehren_eur,
                    f.ledger.verzugszinsen_eur,
                    f.ledger.forderungsstatus,
                    f.forderung_id,
                )
                for f in buf.upd_forderungen.values()
            ],
        )

    if buf.upd_zahlungsplaene:
        cur.executemany(
            """
            UPDATE inkasso.zahlungsplaene
            SET status = %s, verpasste_raten_folge = %s
            WHERE zahlungsplan_id = %s
            """,
            [
                (p.status, p.verpasste_raten_folge, p.zahlungsplan_id)
                for p in buf.upd_zahlungsplaene.values()
            ],
        )

    if buf.upd_zahlungen_status:
        cur.executemany(
            """
            UPDATE inkasso.zahlungen
            SET zahlungsstatus = %s
            WHERE zahlung_id = %s
            """,
            [(status, zid) for zid, status in buf.upd_zahlungen_status.items()],
        )


def _flush_bulk_copy(conn: psycopg.Connection[tuple[Any, ...]], buf: ChangeBuffer) -> None:
    """Persistiert einen Chunk FK-sicher via COPY FROM STDIN (explizite IDs) + Batch-UPDATEs."""
    if (
        buf.pending_new_rows() == 0
        and not buf.upd_adressen
        and not buf.upd_akten
        and not buf.upd_forderungen
        and not buf.upd_zahlungsplaene
        and not buf.upd_zahlungen_status
    ):
        return

    with conn.transaction(), conn.cursor() as cur:
        # 1. Zuerst bestehende aktuelle Adressen schliessen (Unique-Index ist_aktuell = TRUE)
        _apply_pending_address_updates(cur, buf)

        # 2. Neue Zeilen in strikter FK-Reihenfolge via COPY mit expliziten PKs laden
        if buf.new_mandanten:
            with cur.copy(
                """
                COPY inkasso.mandanten
                    (mandant_id, mandant_nr, firmenname, branche, vertragsmodell,
                     erfolgshonorar_prozent, mahnfrist_tage, aktiv)
                FROM STDIN
                """
            ) as cp:
                for m in buf.new_mandanten.values():
                    cp.write_row(
                        (
                            m.mandant_id,
                            m.mandant_nr,
                            m.firmenname,
                            m.branche,
                            m.vertragsmodell,
                            m.erfolgshonorar_prozent,
                            m.mahnfrist_tage,
                            m.aktiv,
                        )
                    )

        if buf.new_schuldner:
            with cur.copy(
                """
                COPY inkasso.schuldner
                    (schuldner_id, schuldner_nr, schuldner_typ, anrede, vorname, nachname,
                     firmenname, geburtsdatum, bonitaets_score, risikoklasse,
                     insolvenz_flag, kommunikationssperre)
                FROM STDIN
                """
            ) as cp:
                for s in buf.new_schuldner.values():
                    cp.write_row(
                        (
                            s.schuldner_id,
                            s.schuldner_nr,
                            s.schuldner_typ,
                            s.anrede,
                            s.vorname,
                            s.nachname,
                            s.firmenname,
                            s.geburtsdatum,
                            s.bonitaets_score,
                            s.risikoklasse,
                            s.insolvenz_flag,
                            s.kommunikationssperre,
                        )
                    )

        if buf.new_adressen:
            with cur.copy(
                """
                COPY inkasso.schuldner_adressen
                    (adresse_id, schuldner_id, strasse, hausnummer, plz, ort, land,
                     adressstatus, gueltig_ab, gueltig_bis, ist_aktuell)
                FROM STDIN
                """
            ) as cp:
                for a in buf.new_adressen.values():
                    cp.write_row(
                        (
                            a.adresse_id,
                            a.schuldner_id,
                            a.strasse,
                            a.hausnummer,
                            a.plz,
                            a.ort,
                            a.land,
                            a.adressstatus,
                            a.gueltig_ab,
                            a.gueltig_bis,
                            a.ist_aktuell,
                        )
                    )

        if buf.new_akten:
            with cur.copy(
                """
                COPY inkasso.akten
                    (akte_id, aktenzeichen, mandant_id, schuldner_id, sachbearbeiter_team,
                     aktenstatus, uebergabe_datum, verjaehrung_datum, risikoklasse,
                     abgeschlossen_am)
                FROM STDIN
                """
            ) as cp:
                for ak in buf.new_akten.values():
                    cp.write_row(
                        (
                            ak.akte_id,
                            ak.aktenzeichen,
                            ak.mandant_id,
                            ak.schuldner_id,
                            ak.sachbearbeiter_team,
                            ak.aktenstatus,
                            ak.uebergabe_datum,
                            ak.verjaehrung_datum,
                            ak.risikoklasse,
                            ak.abgeschlossen_am,
                        )
                    )

        if buf.new_forderungen:
            with cur.copy(
                """
                COPY inkasso.forderungen
                    (forderung_id, akte_id, rechnungs_nr, forderungsart, ursprungsbetrag_eur,
                     mahngebuehren_eur, verzugszinsen_eur, inkassoverguetung_eur,
                     rechnungsdatum, faelligkeitsdatum, verzug_seit,
                     ist_bestritten, bestreitungsgrund, forderungsstatus)
                FROM STDIN
                """
            ) as cp:
                for f in buf.new_forderungen.values():
                    cp.write_row(
                        (
                            f.forderung_id,
                            f.akte_id,
                            f.rechnungs_nr,
                            f.forderungsart,
                            f.ledger.ursprungsbetrag_eur,
                            f.ledger.mahngebuehren_eur,
                            f.ledger.verzugszinsen_eur,
                            f.ledger.inkassoverguetung_eur,
                            f.rechnungsdatum,
                            f.faelligkeitsdatum,
                            f.verzug_seit,
                            f.ist_bestritten,
                            f.bestreitungsgrund,
                            f.ledger.forderungsstatus,
                        )
                    )

        if buf.new_mahnungen:
            with cur.copy(
                """
                COPY inkasso.mahnstufen_verlauf
                    (mahnereignis_id, akte_id, mahnstufe, kanal, versendet_am, frist_bis,
                     zustellstatus, gebuehr_eur, notiz)
                FROM STDIN
                """
            ) as cp:
                for mh in buf.new_mahnungen.values():
                    cp.write_row(
                        (
                            mh.mahnereignis_id,
                            mh.akte_id,
                            mh.mahnstufe,
                            mh.kanal,
                            mh.versendet_am,
                            mh.frist_bis,
                            mh.zustellstatus,
                            mh.gebuehr_eur,
                            mh.notiz,
                        )
                    )

        if buf.new_zahlungsplaene:
            with cur.copy(
                """
                COPY inkasso.zahlungsplaene
                    (zahlungsplan_id, akte_id, vereinbart_am, gesamtbetrag_eur, raten_anzahl,
                     ratenbetrag_eur, faelligkeitstag_im_monat, erste_rate_am,
                     status, verpasste_raten_folge)
                FROM STDIN
                """
            ) as cp:
                for zp in buf.new_zahlungsplaene.values():
                    cp.write_row(
                        (
                            zp.zahlungsplan_id,
                            zp.akte_id,
                            zp.vereinbart_am,
                            zp.gesamtbetrag_eur,
                            zp.raten_anzahl,
                            zp.ratenbetrag_eur,
                            zp.faelligkeitstag_im_monat,
                            zp.erste_rate_am,
                            zp.status,
                            zp.verpasste_raten_folge,
                        )
                    )

        if buf.new_zahlungen:
            with cur.copy(
                """
                COPY inkasso.zahlungen
                    (zahlung_id, akte_id, zahlungsplan_id, zahlungs_ref, betrag_eur,
                     buchungsdatum, wertstellungsdatum, zahlungsweg, verwendungszweck,
                     zahlungsstatus, ruecklaeufer_grund, storno_von_zahlung_id)
                FROM STDIN
                """
            ) as cp:
                for z in buf.new_zahlungen.values():
                    cp.write_row(
                        (
                            z.zahlung_id,
                            z.akte_id,
                            z.zahlungsplan_id,
                            z.zahlungs_ref,
                            z.betrag_eur,
                            z.buchungsdatum,
                            z.wertstellungsdatum,
                            z.zahlungsweg,
                            z.verwendungszweck,
                            z.zahlungsstatus,
                            z.ruecklaeufer_grund,
                            z.storno_von_zahlung_id,
                        )
                    )

        if buf.new_tilgungen:
            with cur.copy(
                """
                COPY inkasso.tilgungs_zuordnungen
                    (zuordnung_id, zahlung_id, forderung_id, tilgungsart,
                     betrag_eur, zugeordnet_am)
                FROM STDIN
                """
            ) as cp:
                for t in buf.new_tilgungen.values():
                    cp.write_row(
                        (
                            t.zuordnung_id,
                            t.zahlung_id,
                            t.forderung_id,
                            t.tilgungsart,
                            t.betrag_eur,
                            t.zugeordnet_am,
                        )
                    )

        # 3. Bestehende Zeilen aktualisieren
        _apply_pending_non_address_updates(cur, buf)

    buf.clear()


def _fetch_inserted_id(cur: psycopg.Cursor[tuple[Any, ...]], table: str) -> int:
    row = cur.fetchone()
    if row is None:
        raise RuntimeError(f"INSERT in inkasso.{table} lieferte keine ID zurueck")
    return int(row[0])


def _flush_tick_inserts(cur: psycopg.Cursor[tuple[Any, ...]], buf: ChangeBuffer) -> None:
    """Persistiert einen einzelnen Tick per regulaerem INSERT (GENERATED ALWAYS) + UPDATE."""
    _apply_pending_address_updates(cur, buf)

    mandant_map: dict[int, int] = {}
    for m in buf.new_mandanten.values():
        cur.execute(
            """
            INSERT INTO inkasso.mandanten
                (mandant_nr, firmenname, branche, vertragsmodell,
                 erfolgshonorar_prozent, mahnfrist_tage, aktiv)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            RETURNING mandant_id
            """,
            (
                m.mandant_nr,
                m.firmenname,
                m.branche,
                m.vertragsmodell,
                m.erfolgshonorar_prozent,
                m.mahnfrist_tage,
                m.aktiv,
            ),
        )
        mandant_map[m.mandant_id] = _fetch_inserted_id(cur, "mandanten")

    schuldner_map: dict[int, int] = {}
    for s in buf.new_schuldner.values():
        cur.execute(
            """
            INSERT INTO inkasso.schuldner
                (schuldner_nr, schuldner_typ, anrede, vorname, nachname,
                 firmenname, geburtsdatum, bonitaets_score, risikoklasse,
                 insolvenz_flag, kommunikationssperre)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING schuldner_id
            """,
            (
                s.schuldner_nr,
                s.schuldner_typ,
                s.anrede,
                s.vorname,
                s.nachname,
                s.firmenname,
                s.geburtsdatum,
                s.bonitaets_score,
                s.risikoklasse,
                s.insolvenz_flag,
                s.kommunikationssperre,
            ),
        )
        schuldner_map[s.schuldner_id] = _fetch_inserted_id(cur, "schuldner")

    for a in buf.new_adressen.values():
        cur.execute(
            """
            INSERT INTO inkasso.schuldner_adressen
                (schuldner_id, strasse, hausnummer, plz, ort, land,
                 adressstatus, gueltig_ab, gueltig_bis, ist_aktuell)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                schuldner_map.get(a.schuldner_id, a.schuldner_id),
                a.strasse,
                a.hausnummer,
                a.plz,
                a.ort,
                a.land,
                a.adressstatus,
                a.gueltig_ab,
                a.gueltig_bis,
                a.ist_aktuell,
            ),
        )

    akte_map: dict[int, int] = {}
    for ak in buf.new_akten.values():
        cur.execute(
            """
            INSERT INTO inkasso.akten
                (aktenzeichen, mandant_id, schuldner_id, sachbearbeiter_team,
                 aktenstatus, uebergabe_datum, verjaehrung_datum, risikoklasse,
                 abgeschlossen_am)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING akte_id
            """,
            (
                ak.aktenzeichen,
                mandant_map.get(ak.mandant_id, ak.mandant_id),
                schuldner_map.get(ak.schuldner_id, ak.schuldner_id),
                ak.sachbearbeiter_team,
                ak.aktenstatus,
                ak.uebergabe_datum,
                ak.verjaehrung_datum,
                ak.risikoklasse,
                ak.abgeschlossen_am,
            ),
        )
        akte_map[ak.akte_id] = _fetch_inserted_id(cur, "akten")

    forderung_map: dict[int, int] = {}
    for f in buf.new_forderungen.values():
        cur.execute(
            """
            INSERT INTO inkasso.forderungen
                (akte_id, rechnungs_nr, forderungsart, ursprungsbetrag_eur,
                 mahngebuehren_eur, verzugszinsen_eur, inkassoverguetung_eur,
                 rechnungsdatum, faelligkeitsdatum, verzug_seit,
                 ist_bestritten, bestreitungsgrund, forderungsstatus)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING forderung_id
            """,
            (
                akte_map.get(f.akte_id, f.akte_id),
                f.rechnungs_nr,
                f.forderungsart,
                f.ledger.ursprungsbetrag_eur,
                f.ledger.mahngebuehren_eur,
                f.ledger.verzugszinsen_eur,
                f.ledger.inkassoverguetung_eur,
                f.rechnungsdatum,
                f.faelligkeitsdatum,
                f.verzug_seit,
                f.ist_bestritten,
                f.bestreitungsgrund,
                f.ledger.forderungsstatus,
            ),
        )
        forderung_map[f.forderung_id] = _fetch_inserted_id(cur, "forderungen")

    for mh in buf.new_mahnungen.values():
        cur.execute(
            """
            INSERT INTO inkasso.mahnstufen_verlauf
                (akte_id, mahnstufe, kanal, versendet_am, frist_bis,
                 zustellstatus, gebuehr_eur, notiz)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                akte_map.get(mh.akte_id, mh.akte_id),
                mh.mahnstufe,
                mh.kanal,
                mh.versendet_am,
                mh.frist_bis,
                mh.zustellstatus,
                mh.gebuehr_eur,
                mh.notiz,
            ),
        )

    plan_map: dict[int, int] = {}
    for zp in buf.new_zahlungsplaene.values():
        cur.execute(
            """
            INSERT INTO inkasso.zahlungsplaene
                (akte_id, vereinbart_am, gesamtbetrag_eur, raten_anzahl,
                 ratenbetrag_eur, faelligkeitstag_im_monat, erste_rate_am,
                 status, verpasste_raten_folge)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING zahlungsplan_id
            """,
            (
                akte_map.get(zp.akte_id, zp.akte_id),
                zp.vereinbart_am,
                zp.gesamtbetrag_eur,
                zp.raten_anzahl,
                zp.ratenbetrag_eur,
                zp.faelligkeitstag_im_monat,
                zp.erste_rate_am,
                zp.status,
                zp.verpasste_raten_folge,
            ),
        )
        plan_map[zp.zahlungsplan_id] = _fetch_inserted_id(cur, "zahlungsplaene")

    zahlung_map: dict[int, int] = {}
    for z in buf.new_zahlungen.values():
        mapped_plan = (
            plan_map.get(z.zahlungsplan_id, z.zahlungsplan_id)
            if z.zahlungsplan_id is not None
            else None
        )
        mapped_storno = (
            zahlung_map.get(z.storno_von_zahlung_id, z.storno_von_zahlung_id)
            if z.storno_von_zahlung_id is not None
            else None
        )
        cur.execute(
            """
            INSERT INTO inkasso.zahlungen
                (akte_id, zahlungsplan_id, zahlungs_ref, betrag_eur,
                 buchungsdatum, wertstellungsdatum, zahlungsweg, verwendungszweck,
                 zahlungsstatus, ruecklaeufer_grund, storno_von_zahlung_id)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING zahlung_id
            """,
            (
                akte_map.get(z.akte_id, z.akte_id),
                mapped_plan,
                z.zahlungs_ref,
                z.betrag_eur,
                z.buchungsdatum,
                z.wertstellungsdatum,
                z.zahlungsweg,
                z.verwendungszweck,
                z.zahlungsstatus,
                z.ruecklaeufer_grund,
                mapped_storno,
            ),
        )
        zahlung_map[z.zahlung_id] = _fetch_inserted_id(cur, "zahlungen")

    for t in buf.new_tilgungen.values():
        cur.execute(
            """
            INSERT INTO inkasso.tilgungs_zuordnungen
                (zahlung_id, forderung_id, tilgungsart, betrag_eur, zugeordnet_am)
            VALUES (%s, %s, %s, %s, %s)
            """,
            (
                zahlung_map.get(t.zahlung_id, t.zahlung_id),
                forderung_map.get(t.forderung_id, t.forderung_id),
                t.tilgungsart,
                t.betrag_eur,
                t.zugeordnet_am,
            ),
        )

    _apply_pending_non_address_updates(cur, buf)


# ---------------------------------------------------------------------------
# Zustands-Rekonstruktion aus den 9 PostgreSQL-Tabellen (fuer `tick`)
# ---------------------------------------------------------------------------


def _narrow_tilgungsart(raw: str) -> Tilgungsart | None:
    if raw == "inkassoverguetung":
        return "inkassoverguetung"
    if raw == "mahngebuehren":
        return "mahngebuehren"
    if raw == "verzugszinsen":
        return "verzugszinsen"
    if raw == "hauptforderung":
        return "hauptforderung"
    return None


def _next_pk(cur: psycopg.Cursor[tuple[Any, ...]], table: str, pk_col: str) -> int:
    query = sql.SQL("SELECT COALESCE(MAX({}), 0) + 1 FROM inkasso.{}").format(
        sql.Identifier(pk_col),
        sql.Identifier(table),
    )
    cur.execute(query)
    row = cur.fetchone()
    return int(row[0]) if row is not None else 1


def load_state_from_db(
    cur: psycopg.Cursor[tuple[Any, ...]],
    stichtag: date,
) -> SimulationState:
    """Rekonstruiert den exakt aequivalenzfaehigen Simulationszustand aus den 9 PG-Tabellen."""
    state = SimulationState(
        next_mandant_id=_next_pk(cur, "mandanten", "mandant_id"),
        next_schuldner_id=_next_pk(cur, "schuldner", "schuldner_id"),
        next_adresse_id=_next_pk(cur, "schuldner_adressen", "adresse_id"),
        next_akte_id=_next_pk(cur, "akten", "akte_id"),
        next_forderung_id=_next_pk(cur, "forderungen", "forderung_id"),
        next_mahnereignis_id=_next_pk(cur, "mahnstufen_verlauf", "mahnereignis_id"),
        next_zahlungsplan_id=_next_pk(cur, "zahlungsplaene", "zahlungsplan_id"),
        next_zahlung_id=_next_pk(cur, "zahlungen", "zahlung_id"),
        next_zuordnung_id=_next_pk(cur, "tilgungs_zuordnungen", "zuordnung_id"),
    )

    # 1. Mandanten
    cur.execute(
        """
        SELECT mandant_id, mandant_nr, firmenname, branche, vertragsmodell,
               erfolgshonorar_prozent, mahnfrist_tage, aktiv
        FROM inkasso.mandanten
        ORDER BY mandant_id ASC
        """
    )
    for row in cur.fetchall():
        state.register_mandant(
            MandantRecord(
                mandant_id=int(row[0]),
                mandant_nr=str(row[1]),
                firmenname=str(row[2]),
                branche=str(row[3]),
                vertragsmodell=str(row[4]),
                erfolgshonorar_prozent=Decimal(row[5]),
                mahnfrist_tage=int(row[6]),
                aktiv=bool(row[7]),
            )
        )

    # 2. Offene Akten
    cur.execute(
        """
        SELECT akte_id, aktenzeichen, mandant_id, schuldner_id, sachbearbeiter_team,
               aktenstatus, uebergabe_datum, verjaehrung_datum, risikoklasse, abgeschlossen_am
        FROM inkasso.akten
        WHERE aktenstatus NOT IN (
            'abgeschlossen_bezahlt', 'abgeschlossen_uneinbringlich', 'storniert'
        )
        ORDER BY akte_id ASC
        """
    )
    open_debtor_ids: set[int] = set()
    for row in cur.fetchall():
        aid = int(row[0])
        sid = int(row[3])
        open_debtor_ids.add(sid)
        state.open_akten[aid] = AkteState(
            akte_id=aid,
            aktenzeichen=str(row[1]),
            mandant_id=int(row[2]),
            schuldner_id=sid,
            sachbearbeiter_team=str(row[4]),
            aktenstatus=str(row[5]),
            uebergabe_datum=row[6],
            verjaehrung_datum=row[7],
            risikoklasse=str(row[8]),
            abgeschlossen_am=row[9],
        )

    # 3. Recent-Schuldner-Fenster (letzte 2000 nach schuldner_id DESC, dann aufsteigend)
    cur.execute(
        """
        SELECT schuldner_id
        FROM inkasso.schuldner
        ORDER BY schuldner_id DESC
        LIMIT %s
        """,
        (_RECENT_DEBTOR_WINDOW,),
    )
    recent_desc = [int(r[0]) for r in cur.fetchall()]
    for sid in reversed(recent_desc):
        state.recent_debtor_ids.append(sid)

    needed_debtors = sorted(open_debtor_ids | set(state.recent_debtor_ids))
    if needed_debtors:
        cur.execute(
            """
            SELECT s.schuldner_id, s.schuldner_typ, s.risikoklasse,
                   a.adresse_id, a.strasse, a.hausnummer, a.plz, a.ort,
                   a.gueltig_ab, a.gueltig_bis, a.ist_aktuell, a.land, a.adressstatus
            FROM inkasso.schuldner s
            JOIN inkasso.schuldner_adressen a
              ON a.schuldner_id = s.schuldner_id AND a.ist_aktuell = TRUE
            WHERE s.schuldner_id = ANY(%s)
            ORDER BY s.schuldner_id ASC
            """,
            (needed_debtors,),
        )
        for row in cur.fetchall():
            sid = int(row[0])
            styp_raw = str(row[1])
            styp: SchuldnerTyp = "gewerbe" if styp_raw == "gewerbe" else "privatperson"
            addr = DebtorAddressRecord(
                adresse_id=int(row[3]),
                schuldner_id=sid,
                strasse=str(row[4]),
                hausnummer=str(row[5]),
                plz=str(row[6]),
                ort=str(row[7]),
                gueltig_ab=row[8],
                gueltig_bis=row[9],
                ist_aktuell=bool(row[10]),
                land=str(row[11]),
                adressstatus=str(row[12]),
            )
            state.debtors_by_id[sid] = DebtorState(
                schuldner_id=sid,
                schuldner_typ=styp,
                risikoklasse=str(row[2]),
                current_address=addr,
            )

    if not state.open_akten:
        return state

    # 4. Forderungen + aggregierte Tilgungen offener Akten
    cur.execute(
        """
        SELECT t.forderung_id, t.tilgungsart, COALESCE(SUM(t.betrag_eur), 0)
        FROM inkasso.tilgungs_zuordnungen t
        JOIN inkasso.forderungen f ON f.forderung_id = t.forderung_id
        JOIN inkasso.akten a ON a.akte_id = f.akte_id
        WHERE a.aktenstatus NOT IN (
            'abgeschlossen_bezahlt', 'abgeschlossen_uneinbringlich', 'storniert'
        )
        GROUP BY t.forderung_id, t.tilgungsart
        """
    )
    paid_by_ford: dict[int, dict[str, Decimal]] = {}
    for row in cur.fetchall():
        fid = int(row[0])
        paid_by_ford.setdefault(fid, {})[str(row[1])] = Decimal(row[2])

    cur.execute(
        """
        SELECT f.forderung_id, f.akte_id, f.rechnungs_nr, f.forderungsart,
               f.ursprungsbetrag_eur, f.mahngebuehren_eur, f.verzugszinsen_eur,
               f.inkassoverguetung_eur, f.rechnungsdatum, f.faelligkeitsdatum,
               f.verzug_seit, f.ist_bestritten, f.bestreitungsgrund, f.forderungsstatus
        FROM inkasso.forderungen f
        JOIN inkasso.akten a ON a.akte_id = f.akte_id
        WHERE a.aktenstatus NOT IN (
            'abgeschlossen_bezahlt', 'abgeschlossen_uneinbringlich', 'storniert'
        )
        ORDER BY f.forderung_id ASC
        """
    )
    for row in cur.fetchall():
        fid = int(row[0])
        aid = int(row[1])
        paid = paid_by_ford.get(fid, {})
        ledger = ForderungLedger(
            forderung_id=fid,
            ursprungsbetrag_eur=Decimal(row[4]),
            mahngebuehren_eur=Decimal(row[5]),
            verzugszinsen_eur=Decimal(row[6]),
            inkassoverguetung_eur=Decimal(row[7]),
            getilgt_inkassoverguetung_eur=paid.get("inkassoverguetung", _ZERO),
            getilgt_mahngebuehren_eur=paid.get("mahngebuehren", _ZERO),
            getilgt_verzugszinsen_eur=paid.get("verzugszinsen", _ZERO),
            getilgt_hauptforderung_eur=paid.get("hauptforderung", _ZERO),
            forderungsstatus=str(row[13]),
        )
        state.open_akten[aid].forderungen.append(
            ForderungState(
                forderung_id=fid,
                akte_id=aid,
                rechnungs_nr=str(row[2]),
                forderungsart=str(row[3]),
                rechnungsdatum=row[8],
                faelligkeitsdatum=row[9],
                verzug_seit=row[10],
                ledger=ledger,
                ist_bestritten=bool(row[11]),
                bestreitungsgrund=str(row[12]) if row[12] is not None else None,
            )
        )

    # 5. Letzte Mahnung je offener Akte
    cur.execute(
        """
        SELECT DISTINCT ON (m.akte_id)
               m.akte_id, m.mahnstufe, m.frist_bis
        FROM inkasso.mahnstufen_verlauf m
        JOIN inkasso.akten a ON a.akte_id = m.akte_id
        WHERE a.aktenstatus NOT IN (
            'abgeschlossen_bezahlt', 'abgeschlossen_uneinbringlich', 'storniert'
        )
        ORDER BY m.akte_id, m.versendet_am DESC, m.mahnereignis_id DESC
        """
    )
    for row in cur.fetchall():
        aid = int(row[0])
        state.open_akten[aid].last_mahnung_stufe = str(row[1])
        state.open_akten[aid].last_mahnung_frist_bis = row[2]

    # 6. Aktive Zahlungsplaene je offener Akte
    cur.execute(
        """
        SELECT p.zahlungsplan_id, p.akte_id, p.vereinbart_am, p.gesamtbetrag_eur,
               p.raten_anzahl, p.ratenbetrag_eur, p.faelligkeitstag_im_monat,
               p.erste_rate_am, p.status, p.verpasste_raten_folge
        FROM inkasso.zahlungsplaene p
        JOIN inkasso.akten a ON a.akte_id = p.akte_id
        WHERE p.status = 'aktiv'
          AND a.aktenstatus NOT IN (
              'abgeschlossen_bezahlt', 'abgeschlossen_uneinbringlich', 'storniert'
          )
        ORDER BY p.zahlungsplan_id ASC
        """
    )
    for row in cur.fetchall():
        aid = int(row[1])
        state.open_akten[aid].active_plan = ZahlungsplanState(
            zahlungsplan_id=int(row[0]),
            akte_id=aid,
            vereinbart_am=row[2],
            gesamtbetrag_eur=Decimal(row[3]),
            raten_anzahl=int(row[4]),
            ratenbetrag_eur=Decimal(row[5]),
            faelligkeitstag_im_monat=int(row[6]),
            erste_rate_am=row[7],
            status=str(row[8]),
            verpasste_raten_folge=int(row[9]),
        )

    # 7. RLS-faehige Lastschriften der letzten 14 Tage auf offenen Akten
    cutoff = stichtag - timedelta(days=_RLS_LOOKBACK_DAYS)
    cur.execute(
        """
        SELECT z.zahlung_id, z.akte_id, z.zahlungsplan_id, z.betrag_eur, z.buchungsdatum
        FROM inkasso.zahlungen z
        JOIN inkasso.akten a ON a.akte_id = z.akte_id
        WHERE z.zahlungsweg = 'lastschrift'
          AND z.zahlungsstatus = 'verbucht'
          AND z.buchungsdatum >= %s
          AND a.aktenstatus NOT IN (
              'abgeschlossen_bezahlt', 'abgeschlossen_uneinbringlich', 'storniert'
          )
        ORDER BY z.zahlung_id ASC
        """,
        (cutoff,),
    )
    ls_rows = cur.fetchall()
    if ls_rows:
        ls_ids = [int(r[0]) for r in ls_rows]
        cur.execute(
            """
            SELECT zahlung_id, forderung_id, tilgungsart, betrag_eur
            FROM inkasso.tilgungs_zuordnungen
            WHERE zahlung_id = ANY(%s)
            ORDER BY zuordnung_id ASC
            """,
            (ls_ids,),
        )
        buch_by_z: dict[int, list[TilgungsBuchung]] = {}
        for trow in cur.fetchall():
            art = _narrow_tilgungsart(str(trow[2]))
            if art is None:
                continue
            buch_by_z.setdefault(int(trow[0]), []).append(
                TilgungsBuchung(
                    forderung_id=int(trow[1]),
                    tilgungsart=art,
                    betrag_eur=Decimal(trow[3]),
                )
            )

        for r in ls_rows:
            zid = int(r[0])
            aid = int(r[1])
            state.open_akten[aid].eligible_lastschriften.append(
                EligibleLastschrift(
                    zahlung_id=zid,
                    akte_id=aid,
                    zahlungsplan_id=int(r[2]) if r[2] is not None else None,
                    betrag_eur=Decimal(r[3]),
                    buchungsdatum=r[4],
                    buchungen=tuple(buch_by_z.get(zid, [])),
                )
            )

    # 8. Letztes Zahlungs-/RLS-Ereignisdatum je offener Akte (Zinsanker)
    cur.execute(
        """
        SELECT z.akte_id, MAX(z.buchungsdatum)
        FROM inkasso.zahlungen z
        JOIN inkasso.akten a ON a.akte_id = z.akte_id
        WHERE z.buchungsdatum < %s
          AND a.aktenstatus NOT IN (
              'abgeschlossen_bezahlt', 'abgeschlossen_uneinbringlich', 'storniert'
          )
        GROUP BY z.akte_id
        """,
        (stichtag,),
    )
    for row in cur.fetchall():
        aid = int(row[0])
        if aid in state.open_akten:
            state.open_akten[aid].last_interest_event_date = row[1]

    return state


# ---------------------------------------------------------------------------
# Admin-Schritte: Prepare, Finalize, Reset & DQ-Subprocess (inkasso_etl_ro)
# ---------------------------------------------------------------------------


def _preflight_check_role(cfg: PgRoleConfig, role_label: str) -> None:
    """Prueft DB-Verbindung und Authentifizierung einer Rolle vor jeder Mutation."""
    try:
        with _connect(cfg) as conn, conn.cursor() as cur:
            cur.execute("SELECT 1")
            cur.fetchone()
    except psycopg.Error as exc:
        raise RuntimeError(
            f"Pre-Flight-Verbindungspruefung fuer {role_label} ({cfg.user}@{cfg.host}:{cfg.port}/"
            f"{cfg.dbname}) fehlgeschlagen: {exc}"
        ) from exc


def _covers_full_macro_windows(start_date: date, end_date: date) -> bool:
    """Prueft, ob [start_date, end_date] alle vier Makro-DQ-Kalenderfenster abdeckt."""
    return start_date <= date(1996, 1, 1) and end_date >= date(2025, 12, 31)


def _run_prepare_drop_secondary_indexes(admin_cfg: PgRoleConfig) -> None:
    with _connect(admin_cfg) as admin_conn, admin_conn.transaction(), admin_conn.cursor() as cur:
        for idx_name in _SECONDARY_INDEX_NAMES:
            cur.execute(sql.SQL("DROP INDEX IF EXISTS inkasso.{}").format(sql.Identifier(idx_name)))


def _run_finalize_indexes_and_sequences(admin_cfg: PgRoleConfig) -> None:
    idx_sql = (_SQL_DIR / "02_inkasso_indexes.sql").read_text(encoding="utf-8")
    fin_sql = (_SQL_DIR / "04_post_bulk_finalize.sql").read_text(encoding="utf-8")
    with _connect(admin_cfg) as admin_conn, admin_conn.transaction(), admin_conn.cursor() as cur:
        cur.execute(idx_sql)
        cur.execute(fin_sql)


def _run_dq_subprocess(
    ro_cfg: PgRoleConfig,
    *,
    dq_script: Path,
    skip_macro_checks: bool,
) -> None:
    resolved_script = dq_script.resolve()
    if not resolved_script.is_file():
        raise FileNotFoundError(f"DQ-Skript nicht gefunden: {resolved_script}")

    cmd = [sys.executable, str(resolved_script), "--db"]
    if skip_macro_checks:
        cmd.append("--skip-macro-checks")

    dq_env = dict(os.environ)
    dq_env.update(
        {
            "INKASSO_PG_HOST": ro_cfg.host,
            "INKASSO_PG_PORT": str(ro_cfg.port),
            "INKASSO_PG_DB": ro_cfg.dbname,
            "INKASSO_PG_USER": ro_cfg.user,
            "INKASSO_ETL_RO_PASSWORD": ro_cfg.password,
            "INKASSO_PGHOST": ro_cfg.host,
            "INKASSO_PGPORT": str(ro_cfg.port),
            "INKASSO_PGDATABASE": ro_cfg.dbname,
            "INKASSO_PGUSER": ro_cfg.user,
            "INKASSO_PGPASSWORD": ro_cfg.password,
        }
    )

    result = subprocess.run(  # noqa: S603 -- validated local DQ script invoked without shell
        cmd,
        env=dq_env,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        details = (result.stderr or result.stdout or "").strip()
        raise RuntimeError(f"DQ-Check fehlgeschlagen (Exit {result.returncode}): {details}")


# ---------------------------------------------------------------------------
# Oeffentliche Lifecycle-Operationen: bulk_init, run_tick, admin_reset
# ---------------------------------------------------------------------------


def _update_run_row(
    conn: psycopg.Connection[tuple[Any, ...]],
    lauf_id: int,
    *,
    status: Literal["running", "loaded", "completed", "failed"],
    counters: RunCounters,
    dauer_ms: int,
    finished: bool,
    notiz: str | None = None,
) -> None:
    with conn.transaction(), conn.cursor() as cur:
        if finished:
            cur.execute(
                """
                UPDATE inkasso.simulator_laeufe
                SET status = %s,
                    beendet_am = now(),
                    neue_akten = %s,
                    neue_mahnungen = %s,
                    neue_zahlungen = %s,
                    neue_ruecklaeufer = %s,
                    dauer_ms = %s,
                    notiz = %s
                WHERE lauf_id = %s
                """,
                (
                    status,
                    counters.neue_akten,
                    counters.neue_mahnungen,
                    counters.neue_zahlungen,
                    counters.neue_ruecklaeufer,
                    dauer_ms,
                    notiz,
                    lauf_id,
                ),
            )
        else:
            cur.execute(
                """
                UPDATE inkasso.simulator_laeufe
                SET status = %s,
                    neue_akten = %s,
                    neue_mahnungen = %s,
                    neue_zahlungen = %s,
                    neue_ruecklaeufer = %s,
                    dauer_ms = %s,
                    notiz = %s
                WHERE lauf_id = %s
                """,
                (
                    status,
                    counters.neue_akten,
                    counters.neue_mahnungen,
                    counters.neue_zahlungen,
                    counters.neue_ruecklaeufer,
                    dauer_ms,
                    notiz,
                    lauf_id,
                ),
            )


def run_bulk_init(
    *,
    profile: str = "mini",
    start_date: date = date(1996, 1, 1),
    end_date: date = date(2026, 1, 1),
    seed: int = 42,
    chunk_size: int = 5000,
    dq_script: Path | None = None,
) -> int:
    """Fuehrt den vollstaendigen bulk-init-Lifecycle (Prepare -> COPY -> Finalize -> DQ) aus."""
    if profile not in PROFILES:
        print(f"Fehler: Unbekanntes Profil '{profile}'.", file=sys.stderr)
        return EXIT_GUARD
    if start_date > end_date:
        print(
            f"Fehler: start-date ({start_date}) darf nicht nach end-date ({end_date}) liegen.",
            file=sys.stderr,
        )
        return EXIT_GUARD
    if chunk_size <= 0:
        print("Fehler: chunk-size muss groesser als 0 sein.", file=sys.stderr)
        return EXIT_GUARD

    app_cfg = resolve_app_pg_config()
    admin_cfg = resolve_admin_pg_config()
    ro_cfg = resolve_ro_pg_config()
    profile_cfg = PROFILES[profile]
    effective_dq_script = dq_script if dq_script is not None else _DEFAULT_DQ_SCRIPT

    try:
        app_conn = _connect(app_cfg)
    except psycopg.Error as exc:
        print(f"Fehler bei DB-Verbindung (inkasso_app): {exc}", file=sys.stderr)
        return EXIT_ERROR

    locked = False
    try:
        locked = _try_acquire_advisory_lock(app_conn)
        if not locked:
            print(
                f"Advisory Lock {SIMULATOR_ADVISORY_LOCK_KEY} bereits belegt; Abbruch.",
                file=sys.stderr,
            )
            return EXIT_LOCKED

        # Guard-Pruefung auf simulator_laeufe
        with app_conn.cursor() as cur:
            cur.execute(
                """
                SELECT status, stichtag
                FROM inkasso.simulator_laeufe
                WHERE modus = 'bulk_init'
                ORDER BY lauf_id ASC
                """
            )
            bulk_rows = cur.fetchall()

        statuses = [str(r[0]) for r in bulk_rows]
        if any(s in ("running", "loaded", "failed") for s in statuses):
            print(
                "Fail-Fast: Abgebrochener oder unvollstaendiger bulk_init-Lauf erkannt "
                f"(Status: {statuses}). Bitte zuerst `admin-reset --confirm` ausfuehren.",
                file=sys.stderr,
            )
            return EXIT_GUARD
        if "completed" in statuses:
            print("Idempotenter No-Op: bulk_init ist bereits als 'completed' abgeschlossen.")
            return EXIT_OK

        # Pre-Flight-Pruefung aller fuer bulk-init benoetigten Rollen vor jeder DB-Mutation
        try:
            _preflight_check_role(admin_cfg, "inkasso_admin")
            _preflight_check_role(ro_cfg, "inkasso_etl_ro")
        except RuntimeError as exc:
            print(f"Fehler vor bulk_init-Start: {exc}", file=sys.stderr)
            return EXIT_ERROR

        params_json = json.dumps(
            {
                "profile": profile,
                "start_date": start_date.isoformat(),
                "end_date": end_date.isoformat(),
                "seed": seed,
                "chunk_size": chunk_size,
            }
        )
        t0 = time.monotonic()
        with app_conn.transaction(), app_conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO inkasso.simulator_laeufe
                    (modus, status, profil, stichtag, seed, parameter_json)
                VALUES ('bulk_init', 'running', %s, %s, %s, %s::jsonb)
                RETURNING lauf_id
                """,
                (profile, end_date, seed, params_json),
            )
            row = cur.fetchone()
            if row is None:
                raise RuntimeError("INSERT simulator_laeufe lieferte keine lauf_id")
            lauf_id = int(row[0])

        counters = RunCounters()
        try:
            # 1. Prepare (inkasso_admin): Sekundaer-Indizes droppen
            _run_prepare_drop_secondary_indexes(admin_cfg)

            # 2. Bulk-Load (inkasso_app): deterministische Tages-Schleife + Chunk-COPY
            state = SimulationState()
            buf = ChangeBuffer()
            current = start_date
            while current <= end_date:
                rng = make_day_rng(seed, profile, current)
                simulate_day(state, current, rng, profile_cfg, buf, counters)
                if buf.pending_new_rows() >= chunk_size:
                    _flush_bulk_copy(app_conn, buf)
                current += timedelta(days=1)
            _flush_bulk_copy(app_conn, buf)

            # Status -> loaded
            _update_run_row(
                app_conn,
                lauf_id,
                status="loaded",
                counters=counters,
                dauer_ms=int((time.monotonic() - t0) * 1000),
                finished=False,
            )

            # 3. Finalize (inkasso_admin): Indizes + IDENTITY-Sequences + ANALYZE
            _run_finalize_indexes_and_sequences(admin_cfg)

            # 4. DQ-Check (inkasso_etl_ro Subprocess)
            skip_macro = not _covers_full_macro_windows(start_date, end_date)
            _run_dq_subprocess(
                ro_cfg,
                dq_script=effective_dq_script,
                skip_macro_checks=skip_macro,
            )

            # 5. Abschluss erst nach gruenem Finalize & DQ
            dauer_ms = int((time.monotonic() - t0) * 1000)
            _update_run_row(
                app_conn,
                lauf_id,
                status="completed",
                counters=counters,
                dauer_ms=dauer_ms,
                finished=True,
                notiz="bulk_init erfolgreich finalisiert und DQ-geprueft",
            )
            print(
                f"bulk_init abgeschlossen ({profile}, {start_date}..{end_date}): "
                f"akten={counters.neue_akten}, mahnungen={counters.neue_mahnungen}, "
                f"zahlungen={counters.neue_zahlungen}, rls={counters.neue_ruecklaeufer}, "
                f"dauer_ms={dauer_ms}"
            )
            return EXIT_OK
        except Exception as exc:
            dauer_ms = int((time.monotonic() - t0) * 1000)
            with contextlib.suppress(psycopg.Error):
                app_conn.rollback()
            try:
                _update_run_row(
                    app_conn,
                    lauf_id,
                    status="failed",
                    counters=counters,
                    dauer_ms=dauer_ms,
                    finished=True,
                    notiz=str(exc)[:1000],
                )
            except psycopg.Error as log_exc:
                print(
                    f"Warnung: Konnte failed-Status nicht schreiben: {log_exc}",
                    file=sys.stderr,
                )
            print(f"Fehler waehrend bulk_init: {exc}", file=sys.stderr)
            return EXIT_ERROR
    finally:
        if locked:
            _release_advisory_lock(app_conn)
        app_conn.close()


def run_tick(
    *,
    stichtag: date,
    profile: str | None = None,
    seed: int | None = None,
) -> int:
    """Fuehrt genau einen deterministischen Tages-Tick unter inkasso_app aus."""
    if profile is not None and profile not in PROFILES:
        print(f"Fehler: Unbekanntes Profil '{profile}'.", file=sys.stderr)
        return EXIT_GUARD

    app_cfg = resolve_app_pg_config()
    try:
        app_conn = _connect(app_cfg)
    except psycopg.Error as exc:
        print(f"Fehler bei DB-Verbindung (inkasso_app): {exc}", file=sys.stderr)
        return EXIT_ERROR

    locked = False
    try:
        locked = _try_acquire_advisory_lock(app_conn)
        if not locked:
            print(
                f"Advisory Lock {SIMULATOR_ADVISORY_LOCK_KEY} bereits belegt; Abbruch.",
                file=sys.stderr,
            )
            return EXIT_LOCKED

        # Guard-Pruefungen
        with app_conn.cursor() as cur:
            cur.execute(
                """
                SELECT modus, status, profil, stichtag, seed
                FROM inkasso.simulator_laeufe
                ORDER BY lauf_id ASC
                """
            )
            all_rows = cur.fetchall()

        bulk_rows = [r for r in all_rows if str(r[0]) == "bulk_init"]
        if any(str(r[1]) in ("running", "loaded", "failed") for r in bulk_rows):
            print(
                "Fail-Fast: Abgebrochener/unvollstaendiger bulk_init-Lauf erkannt. "
                "Bitte zuerst `admin-reset --confirm` ausfuehren.",
                file=sys.stderr,
            )
            return EXIT_GUARD

        completed_bulk = [r for r in bulk_rows if str(r[1]) == "completed"]
        if not completed_bulk:
            print(
                "Fail-Fast: Kein abgeschlossener bulk_init vorhanden; tick nicht zulaessig.",
                file=sys.stderr,
            )
            return EXIT_GUARD

        bulk_profile = str(completed_bulk[0][2])
        bulk_end_date: date = completed_bulk[0][3]
        bulk_seed = int(completed_bulk[0][4])

        tick_rows = [r for r in all_rows if str(r[0]) == "tick"]
        # Unter exklusivem Advisory Lock sind verbliebene 'running'-Ticks verwaist
        # (vorheriger Prozess abgebrochen, Fachdaten wurden von PG zurueckgerollt).
        if any(str(r[1]) == "running" for r in tick_rows):
            with app_conn.transaction(), app_conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE inkasso.simulator_laeufe
                    SET status = 'failed',
                        beendet_am = COALESCE(beendet_am, now()),
                        notiz = 'abgebrochener tick-Lauf unter Advisory Lock bereinigt'
                    WHERE modus = 'tick' AND status = 'running'
                    """
                )

        completed_tick_dates = {r[3] for r in tick_rows if str(r[1]) == "completed"}
        if stichtag in completed_tick_dates:
            print(f"Idempotenter No-Op: tick fuer Stichtag {stichtag} bereits abgeschlossen.")
            return EXIT_OK

        last_completed = max([bulk_end_date, *completed_tick_dates])
        expected_next = last_completed + timedelta(days=1)
        if stichtag != expected_next:
            print(
                f"Fail-Fast: Ungueltiger/nicht-monotoner Stichtag {stichtag} "
                f"(erwartet: {expected_next}, letzter abgeschlossener Tag: {last_completed}).",
                file=sys.stderr,
            )
            return EXIT_GUARD

        effective_profile = profile if profile is not None else bulk_profile
        effective_seed = seed if seed is not None else bulk_seed
        if effective_profile not in PROFILES:
            print(f"Fehler: Unbekanntes Profil '{effective_profile}'.", file=sys.stderr)
            return EXIT_GUARD
        profile_cfg = PROFILES[effective_profile]

        t0 = time.monotonic()
        params_json = json.dumps(
            {
                "profile": effective_profile,
                "stichtag": stichtag.isoformat(),
                "seed": effective_seed,
            }
        )
        counters = RunCounters()
        try:
            # Atomare Transaktion: Marker + Fachdaten + Abschluss gemeinsam committen
            with app_conn.transaction(), app_conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO inkasso.simulator_laeufe
                        (modus, status, profil, stichtag, seed, parameter_json)
                    VALUES ('tick', 'running', %s, %s, %s, %s::jsonb)
                    RETURNING lauf_id
                    """,
                    (effective_profile, stichtag, effective_seed, params_json),
                )
                row = cur.fetchone()
                if row is None:
                    raise RuntimeError("INSERT simulator_laeufe lieferte keine lauf_id")
                lauf_id = int(row[0])

                state = load_state_from_db(cur, stichtag)
                buf = ChangeBuffer()
                rng = make_day_rng(effective_seed, effective_profile, stichtag)
                simulate_day(state, stichtag, rng, profile_cfg, buf, counters)
                _flush_tick_inserts(cur, buf)

                dauer_ms = int((time.monotonic() - t0) * 1000)
                cur.execute(
                    """
                    UPDATE inkasso.simulator_laeufe
                    SET status = 'completed',
                        beendet_am = GREATEST(gestartet_am, clock_timestamp()),
                        neue_akten = %s,
                        neue_mahnungen = %s,
                        neue_zahlungen = %s,
                        neue_ruecklaeufer = %s,
                        dauer_ms = %s,
                        notiz = 'tick erfolgreich abgeschlossen'
                    WHERE lauf_id = %s
                    """,
                    (
                        counters.neue_akten,
                        counters.neue_mahnungen,
                        counters.neue_zahlungen,
                        counters.neue_ruecklaeufer,
                        dauer_ms,
                        lauf_id,
                    ),
                )
            print(
                f"tick abgeschlossen ({effective_profile}, {stichtag}): "
                f"akten={counters.neue_akten}, mahnungen={counters.neue_mahnungen}, "
                f"zahlungen={counters.neue_zahlungen}, rls={counters.neue_ruecklaeufer}"
            )
            return EXIT_OK
        except Exception as exc:
            dauer_ms = int((time.monotonic() - t0) * 1000)
            with (
                contextlib.suppress(psycopg.Error),
                app_conn.transaction(),
                app_conn.cursor() as cur,
            ):
                cur.execute(
                    """
                    INSERT INTO inkasso.simulator_laeufe
                        (modus, status, profil, stichtag, seed, beendet_am,
                         dauer_ms, parameter_json, notiz)
                    VALUES ('tick', 'failed', %s, %s, %s, now(), %s, %s::jsonb, %s)
                    """,
                    (
                        effective_profile,
                        stichtag,
                        effective_seed,
                        dauer_ms,
                        params_json,
                        str(exc)[:1000],
                    ),
                )
            print(f"Fehler waehrend tick ({stichtag}): {exc}", file=sys.stderr)
            return EXIT_ERROR
    finally:
        if locked:
            _release_advisory_lock(app_conn)
        app_conn.close()


def run_admin_reset(*, confirm: bool) -> int:
    """Leert alle Inkasso-Tabellen explizit unter inkasso_admin (nur mit --confirm)."""
    if not confirm:
        print(
            "Fehler: admin-reset erfordert explizit --confirm (destruktive Aktion).",
            file=sys.stderr,
        )
        return EXIT_GUARD

    admin_cfg = resolve_admin_pg_config()
    try:
        admin_conn = _connect(admin_cfg)
    except psycopg.Error as exc:
        print(f"Fehler bei DB-Verbindung (inkasso_admin): {exc}", file=sys.stderr)
        return EXIT_ERROR

    locked = False
    try:
        locked = _try_acquire_advisory_lock(admin_conn)
        if not locked:
            print(
                f"Advisory Lock {SIMULATOR_ADVISORY_LOCK_KEY} bereits belegt; Abbruch.",
                file=sys.stderr,
            )
            return EXIT_LOCKED

        idx_sql = (_SQL_DIR / "02_inkasso_indexes.sql").read_text(encoding="utf-8")
        fin_sql = (_SQL_DIR / "04_post_bulk_finalize.sql").read_text(encoding="utf-8")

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
            cur.execute(idx_sql)
            cur.execute(fin_sql)

        print(
            "admin-reset abgeschlossen: Alle Inkasso-Tabellen geleert und Indizes synchronisiert."
        )
        return EXIT_OK
    except Exception as exc:
        print(f"Fehler waehrend admin-reset: {exc}", file=sys.stderr)
        return EXIT_ERROR
    finally:
        if locked:
            _release_advisory_lock(admin_conn)
        admin_conn.close()
