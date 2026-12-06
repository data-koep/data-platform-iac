"""Reine, DB-freie Inkasso-Fachtransformationen (geteilt zwischen bulk-init & tick).

Strikte Trennung zwischen:
- Gesetzlichen Vorgaben (Paragraph 288, 247, 195/199, 367 Abs. 1 BGB)
- Dokumentierten synthetischen Modellannahmen (Binnenreihenfolge der Kosten,
  vereinfachte RVG-Gebuehrentabelle, pauschale RLS-Gebuehr).
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from dataclasses import dataclass, replace
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Literal

from simulator.macro_calendar import BASISZINSSATZ_SCHEDULE, get_basiszinssatz_pct

SchuldnerTyp = Literal["privatperson", "gewerbe"]
Tilgungsart = Literal[
    "inkassoverguetung",
    "mahngebuehren",
    "verzugszinsen",
    "hauptforderung",
]

CENT = Decimal("0.01")
_ZERO = Decimal("0.00")
_HUNDRED = Decimal("100")
_DAYS_PER_YEAR = Decimal("365")

# Synthetische Modellannahme: pauschale Bank-/Bearbeitungsgebuehr je SEPA-Ruecklastschrift
RLS_FEE_EUR = Decimal("6.00")

# Gesetzliche Vorgabe (Paragraph 367 Abs. 1 BGB): Kosten -> Zinsen -> Hauptforderung.
# Synthetische Modellannahme fuer Kosten-Binnenreihenfolge: inkassoverguetung -> mahngebuehren.
TILGUNGS_REIHENFOLGE: tuple[Tilgungsart, ...] = (
    "inkassoverguetung",
    "mahngebuehren",
    "verzugszinsen",
    "hauptforderung",
)

# Gesetzliche Stichtage Paragraph 288 BGB
_DATE_BGB_288_REFORM_2000 = date(2000, 5, 1)
_DATE_SMG_2002 = date(2002, 1, 1)
_DATE_ZAHLUNGSVERZUG_2014 = date(2014, 7, 29)

_STATUTORY_RATE_BOUNDARIES: tuple[date, ...] = (
    _DATE_BGB_288_REFORM_2000,
    _DATE_SMG_2002,
    _DATE_ZAHLUNGSVERZUG_2014,
)

_ALL_INTEREST_BOUNDARIES: tuple[date, ...] = tuple(
    sorted({entry[0] for entry in BASISZINSSATZ_SCHEDULE} | set(_STATUTORY_RATE_BOUNDARIES))
)

# Synthetische Modellannahme: vereinfachte RVG-Streitwertstaffel fuer Inkassoverguetung
_RVG_BRACKETS: tuple[tuple[Decimal, Decimal], ...] = (
    (Decimal("500.00"), Decimal("49.00")),
    (Decimal("1000.00"), Decimal("88.00")),
    (Decimal("1500.00"), Decimal("126.50")),
    (Decimal("2000.00"), Decimal("165.00")),
    (Decimal("3000.00"), Decimal("221.00")),
    (Decimal("5000.00"), Decimal("333.00")),
    (Decimal("10000.00"), Decimal("558.00")),
)

_CLOSED_FORDERUNG_STATUSES: frozenset[str] = frozenset({"storniert", "ausgebucht"})


def _q_cent(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def default_interest_rate_pct(
    as_of: date,
    schuldner_typ: SchuldnerTyp,
) -> Decimal:
    """Liefert den gesetzlichen Verzugszinssatz (% p.a.) nach Paragraph 288 i.V.m. 247 BGB."""
    if schuldner_typ not in ("privatperson", "gewerbe"):
        raise ValueError(f"Unbekannter schuldner_typ: {schuldner_typ!r}")

    if as_of < _DATE_BGB_288_REFORM_2000:
        return Decimal("4.00")

    basis = get_basiszinssatz_pct(as_of)
    if schuldner_typ == "privatperson" or as_of < _DATE_SMG_2002:
        markup = Decimal("5.00")
    elif as_of < _DATE_ZAHLUNGSVERZUG_2014:
        markup = Decimal("8.00")
    else:
        markup = Decimal("9.00")

    return max(_ZERO, _q_cent(basis + markup))


def compute_verzugszinsen(
    principal_eur: Decimal,
    start_date: date,
    end_date: date,
    schuldner_typ: SchuldnerTyp,
) -> Decimal:
    """Berechnet stueckweise taegliche Verzugszinsen (act/365) ueber [start_date, end_date).

    Beruecksichtigt alle Basiszinssatz- und Paragraph-288-BGB-Stichtage im Intervall.
    Summiert die exakten Segmentzinsen und rundet genau einmal am Ende (ROUND_HALF_UP, 0.01).
    """
    if principal_eur <= _ZERO or end_date <= start_date:
        return _ZERO

    boundaries = [b for b in _ALL_INTEREST_BOUNDARIES if start_date < b < end_date]
    points = [start_date, *boundaries, end_date]

    total_exact = Decimal("0")
    for seg_start, seg_end in zip(points[:-1], points[1:], strict=True):
        days = (seg_end - seg_start).days
        rate_pct = default_interest_rate_pct(seg_start, schuldner_typ)
        total_exact += principal_eur * (rate_pct / _HUNDRED) * Decimal(days) / _DAYS_PER_YEAR

    return _q_cent(total_exact)


def compute_verjaehrung_datum(
    faelligkeitsdatum: date,
    *,
    uebergabe_datum: date | None = None,
) -> date:
    """Berechnet die Regelverjaehrung nach Paragraphen 195, 199 BGB (3 Jahre zum Jahresende).

    Falls `uebergabe_datum` spaeter liegt, wird das Verjaehrungsdatum darauf angehoben,
    um die Schema-Invariante `verjaehrung_datum >= uebergabe_datum` einzuhalten.
    """
    regulaer = date(faelligkeitsdatum.year + 3, 12, 31)
    if uebergabe_datum is not None and uebergabe_datum > regulaer:
        return uebergabe_datum
    return regulaer


def compute_inkassoverguetung(ursprungsbetrag_eur: Decimal) -> Decimal:
    """Synthetische Modellannahme: vereinfachte RVG-Staffel fuer Inkassoverguetung (0.01 EUR)."""
    if ursprungsbetrag_eur <= _ZERO:
        return _ZERO
    for threshold, fee in _RVG_BRACKETS:
        if ursprungsbetrag_eur <= threshold:
            return fee
    excess = ursprungsbetrag_eur - Decimal("10000.00")
    return _q_cent(Decimal("558.00") + excess * Decimal("0.04"))


@dataclass
class ForderungLedger:
    """Komponenten-genaues Forderungskonto einer Einzelforderung."""

    forderung_id: int
    ursprungsbetrag_eur: Decimal
    mahngebuehren_eur: Decimal = _ZERO
    verzugszinsen_eur: Decimal = _ZERO
    inkassoverguetung_eur: Decimal = _ZERO
    getilgt_inkassoverguetung_eur: Decimal = _ZERO
    getilgt_mahngebuehren_eur: Decimal = _ZERO
    getilgt_verzugszinsen_eur: Decimal = _ZERO
    getilgt_hauptforderung_eur: Decimal = _ZERO
    forderungsstatus: str = "offen"

    @property
    def offen_inkassoverguetung_eur(self) -> Decimal:
        return self.inkassoverguetung_eur - self.getilgt_inkassoverguetung_eur

    @property
    def offen_mahngebuehren_eur(self) -> Decimal:
        return self.mahngebuehren_eur - self.getilgt_mahngebuehren_eur

    @property
    def offen_verzugszinsen_eur(self) -> Decimal:
        return self.verzugszinsen_eur - self.getilgt_verzugszinsen_eur

    @property
    def offen_hauptforderung_eur(self) -> Decimal:
        return self.ursprungsbetrag_eur - self.getilgt_hauptforderung_eur

    @property
    def gesamtforderung_eur(self) -> Decimal:
        return (
            self.ursprungsbetrag_eur
            + self.mahngebuehren_eur
            + self.verzugszinsen_eur
            + self.inkassoverguetung_eur
        )

    @property
    def getilgt_gesamt_eur(self) -> Decimal:
        return (
            self.getilgt_inkassoverguetung_eur
            + self.getilgt_mahngebuehren_eur
            + self.getilgt_verzugszinsen_eur
            + self.getilgt_hauptforderung_eur
        )

    @property
    def restbetrag_eur(self) -> Decimal:
        return self.gesamtforderung_eur - self.getilgt_gesamt_eur

    def get_open_component(self, art: Tilgungsart) -> Decimal:
        if art == "inkassoverguetung":
            return self.offen_inkassoverguetung_eur
        if art == "mahngebuehren":
            return self.offen_mahngebuehren_eur
        if art == "verzugszinsen":
            return self.offen_verzugszinsen_eur
        return self.offen_hauptforderung_eur

    def get_paid_component(self, art: Tilgungsart) -> Decimal:
        if art == "inkassoverguetung":
            return self.getilgt_inkassoverguetung_eur
        if art == "mahngebuehren":
            return self.getilgt_mahngebuehren_eur
        if art == "verzugszinsen":
            return self.getilgt_verzugszinsen_eur
        return self.getilgt_hauptforderung_eur

    def add_paid_component(self, art: Tilgungsart, delta: Decimal) -> None:
        if art == "inkassoverguetung":
            self.getilgt_inkassoverguetung_eur += delta
        elif art == "mahngebuehren":
            self.getilgt_mahngebuehren_eur += delta
        elif art == "verzugszinsen":
            self.getilgt_verzugszinsen_eur += delta
        else:
            self.getilgt_hauptforderung_eur += delta

    def refresh_status(self) -> None:
        """Synchronisiert `forderungsstatus` deterministisch mit dem Komponenten-Saldo."""
        if self.forderungsstatus in _CLOSED_FORDERUNG_STATUSES:
            return
        if self.restbetrag_eur <= _ZERO:
            self.forderungsstatus = "beglichen"
        elif self.getilgt_gesamt_eur > _ZERO:
            self.forderungsstatus = "teilbezahlt"
        else:
            self.forderungsstatus = "offen"


@dataclass(frozen=True)
class TilgungsBuchung:
    """Einzelne Tilgungs- oder RLS-Gegenbuchung auf einer Forderungskomponente."""

    forderung_id: int
    tilgungsart: Tilgungsart
    betrag_eur: Decimal


def allocate_payment_367(
    forderungen: Sequence[ForderungLedger],
    betrag_eur: Decimal,
) -> list[TilgungsBuchung]:
    """Ordnet eine Zahlung strikt nach Paragraph 367 Abs. 1 BGB auf offene Forderungen zu.

    Reihenfolge je Forderung: inkassoverguetung -> mahngebuehren -> verzugszinsen -> hauptforderung.
    Ueberallokation ist ausgeschlossen (`sum == min(betrag_eur, sum_open)`).
    """
    if betrag_eur <= _ZERO:
        raise ValueError("betrag_eur muss groesser als 0 sein")
    remaining = _q_cent(betrag_eur)
    if remaining <= _ZERO:
        raise ValueError("betrag_eur muss mindestens 0.01 EUR betragen")

    buchungen: list[TilgungsBuchung] = []
    for forderung in forderungen:
        if remaining <= _ZERO:
            break
        if forderung.forderungsstatus in _CLOSED_FORDERUNG_STATUSES:
            continue

        for art in TILGUNGS_REIHENFOLGE:
            if remaining <= _ZERO:
                break
            offen = forderung.get_open_component(art)
            if offen <= _ZERO:
                continue
            alloc = min(remaining, offen)
            forderung.add_paid_component(art, alloc)
            remaining -= alloc
            buchungen.append(
                TilgungsBuchung(
                    forderung_id=forderung.forderung_id,
                    tilgungsart=art,
                    betrag_eur=alloc,
                )
            )

        forderung.refresh_status()

    return buchungen


def reverse_payment_rls(
    forderungen: Sequence[ForderungLedger],
    original_buchungen: Sequence[TilgungsBuchung],
    *,
    rls_fee_eur: Decimal = RLS_FEE_EUR,
) -> list[TilgungsBuchung]:
    """Spiegelt jede Original-Tilgungsbuchung exakt negativ auf derselben tilgungsart.

    Niemals `tilgungsart = 'korrektur'`. Addiert `rls_fee_eur` zu `mahngebuehren_eur`
    der ersten betroffenen Forderung und aktualisiert den Forderungsstatus.
    """
    if not original_buchungen:
        raise ValueError("original_buchungen darf nicht leer sein")
    if rls_fee_eur < _ZERO:
        raise ValueError("rls_fee_eur darf nicht negativ sein")

    by_id: dict[int, ForderungLedger] = {f.forderung_id: f for f in forderungen}

    # Atomare Vorpruefung aller Positionen vor Zustandsmutation
    pending_totals: dict[tuple[int, Tilgungsart], Decimal] = {}
    for entry in original_buchungen:
        if entry.forderung_id not in by_id:
            raise ValueError(f"Forderung {entry.forderung_id} nicht in forderungen enthalten")
        if entry.betrag_eur <= _ZERO:
            raise ValueError("Original-Buchungsbetrag fuer RLS muss positiv sein")
        if entry.tilgungsart not in TILGUNGS_REIHENFOLGE:
            raise ValueError(f"Ungueltige tilgungsart fuer RLS-Spiegelung: {entry.tilgungsart!r}")
        key = (entry.forderung_id, entry.tilgungsart)
        pending_totals[key] = pending_totals.get(key, _ZERO) + entry.betrag_eur

    for (fid, art), total_rev in pending_totals.items():
        current_paid = by_id[fid].get_paid_component(art)
        if current_paid - total_rev < _ZERO:
            raise ValueError(
                f"RLS-Unterlauf auf Forderung {fid} ({art}): "
                f"getilgt={current_paid} < storno={total_rev}"
            )

    reversals: list[TilgungsBuchung] = []
    affected_ids: set[int] = set()
    for entry in original_buchungen:
        ledger = by_id[entry.forderung_id]
        ledger.add_paid_component(entry.tilgungsart, -entry.betrag_eur)
        affected_ids.add(entry.forderung_id)
        reversals.append(
            TilgungsBuchung(
                forderung_id=entry.forderung_id,
                tilgungsart=entry.tilgungsart,
                betrag_eur=-entry.betrag_eur,
            )
        )

    fee = _q_cent(rls_fee_eur)
    if fee > _ZERO:
        first_ledger = by_id[original_buchungen[0].forderung_id]
        first_ledger.mahngebuehren_eur += fee
        affected_ids.add(first_ledger.forderung_id)

    for fid in affected_ids:
        by_id[fid].refresh_status()

    return reversals


@dataclass(frozen=True)
class DebtorAddressRecord:
    """Einzelne SCD-Type-2-Adressversion eines Schuldners."""

    adresse_id: int
    schuldner_id: int
    strasse: str
    hausnummer: str
    plz: str
    ort: str
    gueltig_ab: date
    gueltig_bis: date | None
    ist_aktuell: bool
    land: str = "DE"
    adressstatus: str = "gueltig"


@dataclass
class DebtorAddressHistory:
    """Verwaltet die lueckenlose, ueberlappungsfreie SCD-Type-2-Adresshistorie eines Schuldners."""

    schuldner_id: int
    records: list[DebtorAddressRecord]

    def __post_init__(self) -> None:
        if not self.records:
            raise ValueError("DebtorAddressHistory benoetigt mindestens einen Adressdatensatz")

        self.records = sorted(self.records, key=lambda r: (r.gueltig_ab, r.adresse_id))
        current_count = 0
        for idx, rec in enumerate(self.records):
            if rec.schuldner_id != self.schuldner_id:
                raise ValueError("Alle Adressen einer Historie muessen dieselbe schuldner_id haben")
            if rec.ist_aktuell != (rec.gueltig_bis is None):
                raise ValueError("ist_aktuell muss genau (gueltig_bis is None) entsprechen")
            if rec.gueltig_bis is not None and rec.gueltig_bis < rec.gueltig_ab:
                raise ValueError("gueltig_bis darf nicht vor gueltig_ab liegen")
            if rec.ist_aktuell:
                current_count += 1
            if idx > 0:
                prev = self.records[idx - 1]
                if prev.gueltig_bis is None or prev.gueltig_bis >= rec.gueltig_ab:
                    raise ValueError("Ueberlappende SCD2-Adressfenster erkannt")

        if current_count != 1 or not self.records[-1].ist_aktuell:
            raise ValueError("Genau der letzte Adressdatensatz muss ist_aktuell=True sein")

    @property
    def current(self) -> DebtorAddressRecord:
        return self.records[-1]

    def __len__(self) -> int:
        return len(self.records)

    def __iter__(self) -> Iterator[DebtorAddressRecord]:
        return iter(self.records)

    def apply_address_change(
        self,
        *,
        new_adresse_id: int,
        change_date: date,
        strasse: str,
        hausnummer: str,
        plz: str,
        ort: str,
        old_status: str = "unbekannt_verzogen",
        new_status: str = "gueltig",
    ) -> tuple[DebtorAddressRecord, DebtorAddressRecord]:
        """Schliesst die aktuelle Adresse zum Vortag und haengt die neue SCD2-Version an."""
        prev = self.records[-1]
        if change_date <= prev.gueltig_ab:
            raise ValueError(
                f"change_date ({change_date}) muss strikt nach gueltig_ab ({prev.gueltig_ab}) "
                "der aktuellen Adresse liegen"
            )

        closed_prev = replace(
            prev,
            gueltig_bis=change_date - timedelta(days=1),
            ist_aktuell=False,
            adressstatus=old_status,
        )
        new_rec = DebtorAddressRecord(
            adresse_id=new_adresse_id,
            schuldner_id=self.schuldner_id,
            strasse=strasse,
            hausnummer=hausnummer,
            plz=plz,
            ort=ort,
            gueltig_ab=change_date,
            gueltig_bis=None,
            ist_aktuell=True,
            land=prev.land,
            adressstatus=new_status,
        )
        self.records[-1] = closed_prev
        self.records.append(new_rec)
        return closed_prev, new_rec
