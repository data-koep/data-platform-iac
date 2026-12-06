"""CLI-Einstiegspunkt fuer den Inkasso-Simulator (`python -m simulator`)."""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from datetime import date
from pathlib import Path

from simulator.engine import PROFILES, run_admin_reset, run_bulk_init, run_tick


def _parse_iso_date(raw: str) -> date:
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"Ungueltiges ISO-Datum '{raw}' (erwartet YYYY-MM-DD)"
        ) from exc


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m simulator",
        description="Deterministischer 30-Jahre-Makro-Simulator fuer das Inkasso-OLTP-System.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # bulk-init
    p_bulk = sub.add_parser(
        "bulk-init",
        help="Historische Erstsynchronisation (Prepare -> COPY -> Finalize -> DQ).",
    )
    p_bulk.add_argument(
        "--profile",
        choices=tuple(PROFILES.keys()),
        default="mini",
        help="Simulationsprofil (default: mini).",
    )
    p_bulk.add_argument(
        "--start-date",
        type=_parse_iso_date,
        default=date(1996, 1, 1),
        help="Startdatum inklusiv im Format YYYY-MM-DD (default: 1996-01-01).",
    )
    p_bulk.add_argument(
        "--end-date",
        type=_parse_iso_date,
        default=date(2026, 1, 1),
        help="Enddatum inklusiv im Format YYYY-MM-DD (default: 2026-01-01).",
    )
    p_bulk.add_argument(
        "--seed",
        type=int,
        default=42,
        help="Deterministischer Basis-Seed (default: 42).",
    )
    p_bulk.add_argument(
        "--chunk-size",
        type=int,
        default=5000,
        help="Chunk-Groesse fuer COPY-Flushes (default: 5000).",
    )
    p_bulk.add_argument(
        "--dq-script",
        type=Path,
        default=None,
        help="Optionaler Pfad zum DQ-Check-Skript (default: stacks/inkasso/dq_check.py).",
    )

    # tick
    p_tick = sub.add_parser(
        "tick",
        help="Inkrementeller Tageslauf fuer einen einzelnen Stichtag.",
    )
    p_tick.add_argument(
        "--stichtag",
        type=_parse_iso_date,
        required=True,
        help="Zu simulierender Stichtag im Format YYYY-MM-DD.",
    )
    p_tick.add_argument(
        "--profile",
        choices=tuple(PROFILES.keys()),
        default=None,
        help="Simulationsprofil (default: uebernommen aus abgeschlossenem bulk_init).",
    )
    p_tick.add_argument(
        "--seed",
        type=int,
        default=None,
        help="Deterministischer Basis-Seed (default: uebernommen aus abgeschlossenem bulk_init).",
    )

    # admin-reset
    p_reset = sub.add_parser(
        "admin-reset",
        help="Leert alle Inkasso-Tabellen explizit unter inkasso_admin (--confirm erforderlich).",
    )
    p_reset.add_argument(
        "--confirm",
        action="store_true",
        help="Explizite Bestaetigung fuer das Zuruecksetzen aller Tabellen.",
    )

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "bulk-init":
        return run_bulk_init(
            profile=args.profile,
            start_date=args.start_date,
            end_date=args.end_date,
            seed=args.seed,
            chunk_size=args.chunk_size,
            dq_script=args.dq_script,
        )
    if args.command == "tick":
        return run_tick(
            stichtag=args.stichtag,
            profile=args.profile,
            seed=args.seed,
        )
    if args.command == "admin-reset":
        return run_admin_reset(confirm=bool(args.confirm))
    return 2
