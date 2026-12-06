"""Strictly decoupled SQL-pushdown Data-Quality checker for the Inkasso OLTP database.

Operates strictly read-only (`SELECT` only, designed for role `inkasso_etl_ro`)
against the schema defined in `stacks/inkasso/sql/01_inkasso_schema.sql`.
Zero imports from the simulator package.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, LiteralString

import psycopg
from psycopg.rows import dict_row

MAX_SAMPLES = 50

MACRO_1_VPI_MIN_RATIO = Decimal("1.35")
MACRO_2_CRISIS_MIN_RATIO = Decimal("1.15")
MACRO_3_FLUT_MIN_RATIO = Decimal("1.25")
MACRO_4_INTEREST_MIN_RATIO = Decimal("1.15")

_DAYS_2008_2009 = Decimal("731")
_DAYS_2022_2023 = Decimal("730")
_DAYS_2015_2019 = Decimal("1826")


@dataclass(frozen=True)
class DQCheckResult:
    """Result of a single SQL-pushdown data-quality check."""

    name: str
    passed: bool
    violation_count: int
    message: str
    samples: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True)
class DQReport:
    """Aggregated data-quality report across all executed checks."""

    passed: bool
    checks: tuple[DQCheckResult, ...]


_SQL_COMPONENT_BALANCES: LiteralString = """
WITH tilg_by_ford_art AS (
    SELECT
        forderung_id,
        tilgungsart,
        SUM(betrag_eur)::numeric(14, 2) AS net_betrag_eur
    FROM inkasso.tilgungs_zuordnungen
    GROUP BY forderung_id, tilgungsart
),
component_violations AS (
    SELECT
        'component_bounds' AS violation_type,
        1 AS sort_group,
        t.forderung_id AS sort_id,
        t.tilgungsart AS sort_key,
        jsonb_build_object(
            'forderung_id', t.forderung_id,
            'tilgungsart', t.tilgungsart,
            'net_betrag_eur', t.net_betrag_eur,
            'billed_eur',
            CASE t.tilgungsart
                WHEN 'inkassoverguetung' THEN f.inkassoverguetung_eur
                WHEN 'mahngebuehren' THEN f.mahngebuehren_eur
                WHEN 'verzugszinsen' THEN f.verzugszinsen_eur
                WHEN 'hauptforderung' THEN f.ursprungsbetrag_eur
                ELSE 0.00::numeric(12, 2)
            END
        ) AS details
    FROM tilg_by_ford_art t
    JOIN inkasso.forderungen f ON f.forderung_id = t.forderung_id
    WHERE t.net_betrag_eur < 0.00
       OR t.net_betrag_eur > CASE t.tilgungsart
           WHEN 'inkassoverguetung' THEN f.inkassoverguetung_eur
           WHEN 'mahngebuehren' THEN f.mahngebuehren_eur
           WHEN 'verzugszinsen' THEN f.verzugszinsen_eur
           WHEN 'hauptforderung' THEN f.ursprungsbetrag_eur
           ELSE 0.00::numeric(12, 2)
       END
),
tilg_by_ford AS (
    SELECT
        forderung_id,
        SUM(net_betrag_eur)::numeric(14, 2) AS getilgt_eur
    FROM tilg_by_ford_art
    GROUP BY forderung_id
),
forderung_status_violations AS (
    SELECT
        'forderung_status_mismatch' AS violation_type,
        2 AS sort_group,
        f.forderung_id AS sort_id,
        f.forderungsstatus AS sort_key,
        jsonb_build_object(
            'forderung_id', f.forderung_id,
            'akte_id', f.akte_id,
            'forderungsstatus', f.forderungsstatus,
            'gesamt_eur', (
                f.ursprungsbetrag_eur
                + f.mahngebuehren_eur
                + f.verzugszinsen_eur
                + f.inkassoverguetung_eur
            ),
            'getilgt_eur', COALESCE(t.getilgt_eur, 0.00),
            'restbetrag_eur', (
                f.ursprungsbetrag_eur
                + f.mahngebuehren_eur
                + f.verzugszinsen_eur
                + f.inkassoverguetung_eur
                - COALESCE(t.getilgt_eur, 0.00)
            )
        ) AS details
    FROM inkasso.forderungen f
    LEFT JOIN tilg_by_ford t ON t.forderung_id = f.forderung_id
    WHERE (
        f.forderungsstatus = 'beglichen'
        AND (
            f.ursprungsbetrag_eur
            + f.mahngebuehren_eur
            + f.verzugszinsen_eur
            + f.inkassoverguetung_eur
            - COALESCE(t.getilgt_eur, 0.00)
        ) <> 0.00
    )
    OR (
        f.forderungsstatus = 'offen'
        AND COALESCE(t.getilgt_eur, 0.00) <> 0.00
    )
    OR (
        f.forderungsstatus = 'teilbezahlt'
        AND NOT (
            COALESCE(t.getilgt_eur, 0.00) > 0.00
            AND COALESCE(t.getilgt_eur, 0.00) < (
                f.ursprungsbetrag_eur
                + f.mahngebuehren_eur
                + f.verzugszinsen_eur
                + f.inkassoverguetung_eur
            )
        )
    )
    OR (
        f.forderungsstatus = 'storniert'
        AND COALESCE(t.getilgt_eur, 0.00) <> 0.00
    )
    OR COALESCE(t.getilgt_eur, 0.00) < 0.00
    OR COALESCE(t.getilgt_eur, 0.00) > (
        f.ursprungsbetrag_eur
        + f.mahngebuehren_eur
        + f.verzugszinsen_eur
        + f.inkassoverguetung_eur
    )
),
akten_saldo_violations AS (
    SELECT
        'akten_saldo_violation' AS violation_type,
        3 AS sort_group,
        v.akte_id AS sort_id,
        v.aktenstatus AS sort_key,
        jsonb_build_object(
            'akte_id', v.akte_id,
            'aktenzeichen', v.aktenzeichen,
            'aktenstatus', v.aktenstatus,
            'gesamtforderung_eur', v.gesamtforderung_eur,
            'getilgt_eur', v.getilgt_eur,
            'restbetrag_eur', v.restbetrag_eur
        ) AS details
    FROM inkasso.v_akten_saldo v
    WHERE (v.aktenstatus = 'abgeschlossen_bezahlt' AND v.restbetrag_eur <> 0.00)
       OR v.restbetrag_eur < 0.00
),
tilg_by_zahlung AS (
    SELECT
        zahlung_id,
        SUM(betrag_eur)::numeric(14, 2) AS allocated_eur
    FROM inkasso.tilgungs_zuordnungen
    GROUP BY zahlung_id
),
zahlung_allocation_violations AS (
    SELECT
        'zahlung_allocation_mismatch' AS violation_type,
        4 AS sort_group,
        z.zahlung_id AS sort_id,
        z.zahlungsstatus AS sort_key,
        jsonb_build_object(
            'zahlung_id', z.zahlung_id,
            'akte_id', z.akte_id,
            'zahlungs_ref', z.zahlungs_ref,
            'zahlungsstatus', z.zahlungsstatus,
            'betrag_eur', z.betrag_eur,
            'allocated_eur', COALESCE(tz.allocated_eur, 0.00)
        ) AS details
    FROM inkasso.zahlungen z
    LEFT JOIN tilg_by_zahlung tz ON tz.zahlung_id = z.zahlung_id
    WHERE z.betrag_eur <> COALESCE(tz.allocated_eur, 0.00)
),
cross_case_allocation_violations AS (
    SELECT
        'cross_case_allocation' AS violation_type,
        5 AS sort_group,
        t.zuordnung_id AS sort_id,
        t.tilgungsart AS sort_key,
        jsonb_build_object(
            'zuordnung_id', t.zuordnung_id,
            'zahlung_id', t.zahlung_id,
            'zahlung_akte_id', z.akte_id,
            'forderung_id', t.forderung_id,
            'forderung_akte_id', f.akte_id,
            'betrag_eur', t.betrag_eur
        ) AS details
    FROM inkasso.tilgungs_zuordnungen t
    JOIN inkasso.zahlungen z ON z.zahlung_id = t.zahlung_id
    JOIN inkasso.forderungen f ON f.forderung_id = t.forderung_id
    WHERE z.akte_id <> f.akte_id
),
all_violations AS (
    SELECT violation_type, sort_group, sort_id, sort_key, details FROM component_violations
    UNION ALL
    SELECT violation_type, sort_group, sort_id, sort_key, details FROM forderung_status_violations
    UNION ALL
    SELECT violation_type, sort_group, sort_id, sort_key, details FROM akten_saldo_violations
    UNION ALL
    SELECT violation_type, sort_group, sort_id, sort_key, details FROM zahlung_allocation_violations
    UNION ALL
    SELECT violation_type, sort_group, sort_id, sort_key, details
    FROM cross_case_allocation_violations
)
SELECT
    violation_type,
    details,
    COUNT(*) OVER () AS total_violations
FROM all_violations
ORDER BY sort_group, sort_id, sort_key
LIMIT %s
"""

_SQL_RLS_MIRROR_INTEGRITY: LiteralString = """
WITH rls_payments AS (
    SELECT
        r.zahlung_id AS rls_zahlung_id,
        r.akte_id AS rls_akte_id,
        r.zahlungs_ref AS rls_ref,
        r.betrag_eur AS rls_betrag_eur,
        r.storno_von_zahlung_id,
        orig.zahlung_id AS orig_zahlung_id,
        orig.akte_id AS orig_akte_id,
        orig.zahlungsstatus AS orig_status,
        orig.betrag_eur AS orig_betrag_eur
    FROM inkasso.zahlungen r
    LEFT JOIN inkasso.zahlungen orig ON orig.zahlung_id = r.storno_von_zahlung_id
    WHERE r.zahlungsstatus = 'ruecklastschrift'
),
rls_header_violations AS (
    SELECT
        'rls_header_mismatch' AS violation_type,
        1 AS sort_group,
        rls_zahlung_id AS sort_id,
        '' AS sort_key,
        jsonb_build_object(
            'rls_zahlung_id', rls_zahlung_id,
            'rls_ref', rls_ref,
            'rls_betrag_eur', rls_betrag_eur,
            'storno_von_zahlung_id', storno_von_zahlung_id,
            'orig_status', orig_status,
            'orig_betrag_eur', orig_betrag_eur,
            'rls_akte_id', rls_akte_id,
            'orig_akte_id', orig_akte_id
        ) AS details
    FROM rls_payments
    WHERE orig_zahlung_id IS NULL
       OR orig_status <> 'storniert'
       OR orig_betrag_eur <> -rls_betrag_eur
       OR orig_akte_id <> rls_akte_id
),
rls_duplicate_target_violations AS (
    SELECT
        'rls_duplicate_target' AS violation_type,
        2 AS sort_group,
        storno_von_zahlung_id AS sort_id,
        '' AS sort_key,
        jsonb_build_object(
            'storno_von_zahlung_id', storno_von_zahlung_id,
            'rls_count', COUNT(*)
        ) AS details
    FROM rls_payments
    WHERE storno_von_zahlung_id IS NOT NULL
    GROUP BY storno_von_zahlung_id
    HAVING COUNT(*) > 1
),
rls_alloc AS (
    SELECT
        r.rls_zahlung_id,
        t.forderung_id,
        t.tilgungsart,
        SUM(t.betrag_eur)::numeric(14, 2) AS rls_betrag_eur
    FROM rls_payments r
    JOIN inkasso.tilgungs_zuordnungen t ON t.zahlung_id = r.rls_zahlung_id
    WHERE r.orig_zahlung_id IS NOT NULL
    GROUP BY r.rls_zahlung_id, t.forderung_id, t.tilgungsart
),
orig_alloc AS (
    SELECT
        r.rls_zahlung_id,
        t.forderung_id,
        t.tilgungsart,
        SUM(t.betrag_eur)::numeric(14, 2) AS orig_betrag_eur
    FROM rls_payments r
    JOIN inkasso.tilgungs_zuordnungen t ON t.zahlung_id = r.orig_zahlung_id
    WHERE r.orig_zahlung_id IS NOT NULL
    GROUP BY r.rls_zahlung_id, t.forderung_id, t.tilgungsart
),
rls_mirror_violations AS (
    SELECT
        'rls_tilgungsart_mirror_mismatch' AS violation_type,
        3 AS sort_group,
        COALESCE(ra.rls_zahlung_id, oa.rls_zahlung_id) AS sort_id,
        COALESCE(ra.tilgungsart, oa.tilgungsart) AS sort_key,
        jsonb_build_object(
            'rls_zahlung_id', COALESCE(ra.rls_zahlung_id, oa.rls_zahlung_id),
            'forderung_id', COALESCE(ra.forderung_id, oa.forderung_id),
            'tilgungsart', COALESCE(ra.tilgungsart, oa.tilgungsart),
            'rls_betrag_eur', COALESCE(ra.rls_betrag_eur, 0.00),
            'orig_betrag_eur', COALESCE(oa.orig_betrag_eur, 0.00)
        ) AS details
    FROM rls_alloc ra
    FULL OUTER JOIN orig_alloc oa
        ON oa.rls_zahlung_id = ra.rls_zahlung_id
       AND oa.forderung_id = ra.forderung_id
       AND oa.tilgungsart = ra.tilgungsart
    WHERE COALESCE(ra.rls_betrag_eur, 0.00) + COALESCE(oa.orig_betrag_eur, 0.00) <> 0.00
),
rls_korrektur_violations AS (
    SELECT
        'rls_forbidden_korrektur' AS violation_type,
        4 AS sort_group,
        t.zuordnung_id AS sort_id,
        t.tilgungsart AS sort_key,
        jsonb_build_object(
            'zuordnung_id', t.zuordnung_id,
            'zahlung_id', t.zahlung_id,
            'forderung_id', t.forderung_id,
            'tilgungsart', t.tilgungsart,
            'betrag_eur', t.betrag_eur
        ) AS details
    FROM inkasso.tilgungs_zuordnungen t
    JOIN inkasso.zahlungen z ON z.zahlung_id = t.zahlung_id
    WHERE z.zahlungsstatus = 'ruecklastschrift'
      AND t.tilgungsart = 'korrektur'
),
orphaned_storniert_violations AS (
    SELECT
        'rls_orphaned_storniert' AS violation_type,
        5 AS sort_group,
        orig.zahlung_id AS sort_id,
        orig.zahlungsstatus AS sort_key,
        jsonb_build_object(
            'zahlung_id', orig.zahlung_id,
            'akte_id', orig.akte_id,
            'zahlungs_ref', orig.zahlungs_ref,
            'betrag_eur', orig.betrag_eur
        ) AS details
    FROM inkasso.zahlungen orig
    LEFT JOIN inkasso.zahlungen rls
        ON rls.storno_von_zahlung_id = orig.zahlung_id
       AND rls.zahlungsstatus = 'ruecklastschrift'
    WHERE orig.zahlungsstatus = 'storniert'
      AND rls.zahlung_id IS NULL
),
all_violations AS (
    SELECT violation_type, sort_group, sort_id, sort_key, details FROM rls_header_violations
    UNION ALL
    SELECT violation_type, sort_group, sort_id, sort_key, details
    FROM rls_duplicate_target_violations
    UNION ALL
    SELECT violation_type, sort_group, sort_id, sort_key, details FROM rls_mirror_violations
    UNION ALL
    SELECT violation_type, sort_group, sort_id, sort_key, details FROM rls_korrektur_violations
    UNION ALL
    SELECT violation_type, sort_group, sort_id, sort_key, details
    FROM orphaned_storniert_violations
)
SELECT
    violation_type,
    details,
    COUNT(*) OVER () AS total_violations
FROM all_violations
ORDER BY sort_group, sort_id, sort_key
LIMIT %s
"""

_SQL_SCD2_ADDRESS_INTEGRITY: LiteralString = """
WITH debtor_address_counts AS (
    SELECT
        s.schuldner_id,
        COUNT(a.adresse_id) AS address_count,
        COUNT(*) FILTER (WHERE a.ist_aktuell) AS current_count
    FROM inkasso.schuldner s
    LEFT JOIN inkasso.schuldner_adressen a ON a.schuldner_id = s.schuldner_id
    GROUP BY s.schuldner_id
),
count_violations AS (
    SELECT
        'scd2_current_address_count' AS violation_type,
        1 AS sort_group,
        schuldner_id AS sort_id,
        '' AS sort_key,
        jsonb_build_object(
            'schuldner_id', schuldner_id,
            'address_count', address_count,
            'current_count', current_count
        ) AS details
    FROM debtor_address_counts
    WHERE address_count < 1 OR current_count <> 1
),
ordered_addresses AS (
    SELECT
        adresse_id,
        schuldner_id,
        gueltig_ab,
        gueltig_bis,
        LAG(adresse_id) OVER (
            PARTITION BY schuldner_id
            ORDER BY gueltig_ab, adresse_id
        ) AS prev_adresse_id,
        LAG(gueltig_ab) OVER (
            PARTITION BY schuldner_id
            ORDER BY gueltig_ab, adresse_id
        ) AS prev_ab,
        LAG(gueltig_bis) OVER (
            PARTITION BY schuldner_id
            ORDER BY gueltig_ab, adresse_id
        ) AS prev_bis
    FROM inkasso.schuldner_adressen
),
overlap_violations AS (
    SELECT
        'scd2_window_overlap' AS violation_type,
        2 AS sort_group,
        schuldner_id AS sort_id,
        adresse_id::text AS sort_key,
        jsonb_build_object(
            'schuldner_id', schuldner_id,
            'prev_adresse_id', prev_adresse_id,
            'prev_ab', prev_ab,
            'prev_bis', prev_bis,
            'adresse_id', adresse_id,
            'gueltig_ab', gueltig_ab,
            'gueltig_bis', gueltig_bis
        ) AS details
    FROM ordered_addresses
    WHERE prev_adresse_id IS NOT NULL
      AND (prev_bis IS NULL OR prev_bis >= gueltig_ab)
),
all_violations AS (
    SELECT violation_type, sort_group, sort_id, sort_key, details FROM count_violations
    UNION ALL
    SELECT violation_type, sort_group, sort_id, sort_key, details FROM overlap_violations
)
SELECT
    violation_type,
    details,
    COUNT(*) OVER () AS total_violations
FROM all_violations
ORDER BY sort_group, sort_id, sort_key
LIMIT %s
"""

_SQL_CHRONOLOGY_INTEGRITY: LiteralString = """
WITH all_violations AS (
    SELECT
        'mahnung_before_uebergabe' AS violation_type,
        1 AS sort_group,
        m.mahnereignis_id AS sort_id,
        jsonb_build_object(
            'mahnereignis_id', m.mahnereignis_id,
            'akte_id', m.akte_id,
            'versendet_am', m.versendet_am,
            'uebergabe_datum', a.uebergabe_datum
        ) AS details
    FROM inkasso.mahnstufen_verlauf m
    JOIN inkasso.akten a ON a.akte_id = m.akte_id
    WHERE m.versendet_am < a.uebergabe_datum

    UNION ALL

    SELECT
        'zahlungsplan_before_uebergabe' AS violation_type,
        2 AS sort_group,
        p.zahlungsplan_id AS sort_id,
        jsonb_build_object(
            'zahlungsplan_id', p.zahlungsplan_id,
            'akte_id', p.akte_id,
            'vereinbart_am', p.vereinbart_am,
            'uebergabe_datum', a.uebergabe_datum
        ) AS details
    FROM inkasso.zahlungsplaene p
    JOIN inkasso.akten a ON a.akte_id = p.akte_id
    WHERE p.vereinbart_am < a.uebergabe_datum

    UNION ALL

    SELECT
        'zahlung_before_uebergabe' AS violation_type,
        3 AS sort_group,
        z.zahlung_id AS sort_id,
        jsonb_build_object(
            'zahlung_id', z.zahlung_id,
            'akte_id', z.akte_id,
            'buchungsdatum', z.buchungsdatum,
            'uebergabe_datum', a.uebergabe_datum
        ) AS details
    FROM inkasso.zahlungen z
    JOIN inkasso.akten a ON a.akte_id = z.akte_id
    WHERE z.buchungsdatum < a.uebergabe_datum

    UNION ALL

    SELECT
        'tilgung_before_uebergabe' AS violation_type,
        4 AS sort_group,
        t.zuordnung_id AS sort_id,
        jsonb_build_object(
            'zuordnung_id', t.zuordnung_id,
            'zahlung_id', t.zahlung_id,
            'forderung_id', t.forderung_id,
            'akte_id', f.akte_id,
            'zugeordnet_am', t.zugeordnet_am,
            'uebergabe_datum', a.uebergabe_datum
        ) AS details
    FROM inkasso.tilgungs_zuordnungen t
    JOIN inkasso.forderungen f ON f.forderung_id = t.forderung_id
    JOIN inkasso.akten a ON a.akte_id = f.akte_id
    WHERE t.zugeordnet_am < a.uebergabe_datum

    UNION ALL

    SELECT
        'rls_before_original_zahlung' AS violation_type,
        5 AS sort_group,
        r.zahlung_id AS sort_id,
        jsonb_build_object(
            'rls_zahlung_id', r.zahlung_id,
            'storno_von_zahlung_id', r.storno_von_zahlung_id,
            'rls_buchungsdatum', r.buchungsdatum,
            'orig_buchungsdatum', orig.buchungsdatum
        ) AS details
    FROM inkasso.zahlungen r
    JOIN inkasso.zahlungen orig ON orig.zahlung_id = r.storno_von_zahlung_id
    WHERE r.zahlungsstatus = 'ruecklastschrift'
      AND r.buchungsdatum < orig.buchungsdatum

    UNION ALL

    SELECT
        'zahlung_after_abgeschlossen' AS violation_type,
        6 AS sort_group,
        z.zahlung_id AS sort_id,
        jsonb_build_object(
            'zahlung_id', z.zahlung_id,
            'akte_id', z.akte_id,
            'buchungsdatum', z.buchungsdatum,
            'abgeschlossen_am', a.abgeschlossen_am
        ) AS details
    FROM inkasso.zahlungen z
    JOIN inkasso.akten a ON a.akte_id = z.akte_id
    WHERE a.abgeschlossen_am IS NOT NULL
      AND z.buchungsdatum > a.abgeschlossen_am
)
SELECT
    violation_type,
    details,
    COUNT(*) OVER () AS total_violations
FROM all_violations
ORDER BY sort_group, sort_id
LIMIT %s
"""

_SQL_MACRO_1_VPI: LiteralString = """
SELECT
    COUNT(*) FILTER (
        WHERE a.uebergabe_datum BETWEEN DATE '1996-01-01' AND DATE '1999-12-31'
    ) AS early_count,
    AVG(f.ursprungsbetrag_eur) FILTER (
        WHERE a.uebergabe_datum BETWEEN DATE '1996-01-01' AND DATE '1999-12-31'
    ) AS early_mean,
    COUNT(*) FILTER (
        WHERE a.uebergabe_datum BETWEEN DATE '2022-01-01' AND DATE '2025-12-31'
    ) AS late_count,
    AVG(f.ursprungsbetrag_eur) FILTER (
        WHERE a.uebergabe_datum BETWEEN DATE '2022-01-01' AND DATE '2025-12-31'
    ) AS late_mean
FROM inkasso.forderungen f
JOIN inkasso.akten a ON a.akte_id = f.akte_id
WHERE (a.uebergabe_datum BETWEEN DATE '1996-01-01' AND DATE '1999-12-31')
   OR (a.uebergabe_datum BETWEEN DATE '2022-01-01' AND DATE '2025-12-31')
"""

_SQL_MACRO_2_CRISIS_VOLUMES: LiteralString = """
SELECT
    COUNT(*) FILTER (
        WHERE uebergabe_datum BETWEEN DATE '2008-01-01' AND DATE '2009-12-31'
    ) AS gfc_count,
    COUNT(*) FILTER (
        WHERE uebergabe_datum BETWEEN DATE '2022-01-01' AND DATE '2023-12-31'
    ) AS energy_count,
    COUNT(*) FILTER (
        WHERE uebergabe_datum BETWEEN DATE '2015-01-01' AND DATE '2019-12-31'
    ) AS baseline_count
FROM inkasso.akten
WHERE (uebergabe_datum BETWEEN DATE '2008-01-01' AND DATE '2009-12-31')
   OR (uebergabe_datum BETWEEN DATE '2022-01-01' AND DATE '2023-12-31')
   OR (uebergabe_datum BETWEEN DATE '2015-01-01' AND DATE '2019-12-31')
"""

_SQL_MACRO_3_FLUT_2021: LiteralString = """
WITH target_akten AS (
    SELECT
        a.akte_id,
        a.schuldner_id,
        a.uebergabe_datum,
        CASE
            WHEN a.uebergabe_datum BETWEEN DATE '2021-07-01' AND DATE '2021-12-31'
            THEN 'flut'
            ELSE 'baseline'
        END AS period_name
    FROM inkasso.akten a
    WHERE (a.uebergabe_datum BETWEEN DATE '2021-07-01' AND DATE '2021-12-31')
       OR (a.uebergabe_datum BETWEEN DATE '2016-01-01' AND DATE '2019-12-31')
),
akten_plz AS (
    SELECT
        ta.period_name,
        addr.plz
    FROM target_akten ta
    LEFT JOIN LATERAL (
        SELECT sa.plz
        FROM inkasso.schuldner_adressen sa
        WHERE sa.schuldner_id = ta.schuldner_id
          AND (
              (
                  sa.gueltig_ab <= ta.uebergabe_datum
                  AND (sa.gueltig_bis IS NULL OR sa.gueltig_bis >= ta.uebergabe_datum)
              )
              OR sa.ist_aktuell = TRUE
          )
        ORDER BY
            CASE
                WHEN sa.gueltig_ab <= ta.uebergabe_datum
                 AND (sa.gueltig_bis IS NULL OR sa.gueltig_bis >= ta.uebergabe_datum)
                THEN 0
                ELSE 1
            END,
            sa.gueltig_ab DESC,
            sa.adresse_id DESC
        LIMIT 1
    ) addr ON TRUE
)
SELECT
    COUNT(*) FILTER (WHERE period_name = 'flut') AS flut_total,
    COUNT(*) FILTER (
        WHERE period_name = 'flut'
          AND LEFT(plz, 2) IN ('50', '51', '52', '53', '54')
    ) AS flut_region,
    COUNT(*) FILTER (WHERE period_name = 'baseline') AS baseline_total,
    COUNT(*) FILTER (
        WHERE period_name = 'baseline'
          AND LEFT(plz, 2) IN ('50', '51', '52', '53', '54')
    ) AS baseline_region
FROM akten_plz
"""

_SQL_MACRO_4_INTEREST_REGIME: LiteralString = """
SELECT
    COUNT(*) FILTER (
        WHERE a.uebergabe_datum BETWEEN DATE '2016-01-01' AND DATE '2021-12-31'
    ) AS low_rate_count,
    AVG(f.verzugszinsen_eur / f.ursprungsbetrag_eur) FILTER (
        WHERE a.uebergabe_datum BETWEEN DATE '2016-01-01' AND DATE '2021-12-31'
    ) AS low_rate_avg,
    COUNT(*) FILTER (
        WHERE a.uebergabe_datum BETWEEN DATE '2023-01-01' AND DATE '2025-12-31'
    ) AS high_rate_count,
    AVG(f.verzugszinsen_eur / f.ursprungsbetrag_eur) FILTER (
        WHERE a.uebergabe_datum BETWEEN DATE '2023-01-01' AND DATE '2025-12-31'
    ) AS high_rate_avg
FROM inkasso.forderungen f
JOIN inkasso.akten a ON a.akte_id = f.akte_id
WHERE f.ursprungsbetrag_eur > 0
  AND (
      (a.uebergabe_datum BETWEEN DATE '2016-01-01' AND DATE '2021-12-31')
      OR (a.uebergabe_datum BETWEEN DATE '2023-01-01' AND DATE '2025-12-31')
  )
"""


def _normalize_sample(row: dict[str, Any]) -> dict[str, Any]:
    sample: dict[str, Any] = {"violation_type": str(row["violation_type"])}
    details = row.get("details")
    if isinstance(details, dict):
        sample.update(details)
    return sample


def _run_violation_check(
    conn: psycopg.Connection[Any],
    *,
    name: str,
    query: LiteralString,
    ok_message: str,
) -> DQCheckResult:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(query, (MAX_SAMPLES,))
        rows = cur.fetchall()

    if not rows:
        return DQCheckResult(
            name=name,
            passed=True,
            violation_count=0,
            message=ok_message,
            samples=(),
        )

    total_violations = int(rows[0]["total_violations"])
    samples = tuple(_normalize_sample(row) for row in rows)
    return DQCheckResult(
        name=name,
        passed=False,
        violation_count=total_violations,
        message=f"{total_violations} violation(s) detected (showing {len(samples)} sample(s))",
        samples=samples,
    )


def _check_macro_1_vpi(conn: psycopg.Connection[Any]) -> DQCheckResult:
    name = "macro_1_vpi_amount_growth"
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(_SQL_MACRO_1_VPI)
        row = cur.fetchone()

    early_count = int(row["early_count"]) if row and row["early_count"] is not None else 0
    late_count = int(row["late_count"]) if row and row["late_count"] is not None else 0
    early_mean = Decimal(str(row["early_mean"])) if row and row["early_mean"] is not None else None
    late_mean = Decimal(str(row["late_mean"])) if row and row["late_mean"] is not None else None

    if (
        early_count == 0
        or late_count == 0
        or early_mean is None
        or late_mean is None
        or early_mean <= 0
    ):
        sample = {
            "early_count": early_count,
            "early_mean_eur": str(early_mean) if early_mean is not None else None,
            "late_count": late_count,
            "late_mean_eur": str(late_mean) if late_mean is not None else None,
            "threshold": str(MACRO_1_VPI_MIN_RATIO),
        }
        return DQCheckResult(
            name=name,
            passed=False,
            violation_count=1,
            message="Insufficient claims in 1996-1999 or 2022-2025 to verify VPI growth",
            samples=(sample,),
        )

    ratio = late_mean / early_mean
    passed = ratio >= MACRO_1_VPI_MIN_RATIO
    sample = {
        "early_count": early_count,
        "early_mean_eur": f"{early_mean:.2f}",
        "late_count": late_count,
        "late_mean_eur": f"{late_mean:.2f}",
        "ratio": f"{ratio:.4f}",
        "threshold": str(MACRO_1_VPI_MIN_RATIO),
    }
    if passed:
        return DQCheckResult(
            name=name,
            passed=True,
            violation_count=0,
            message=(
                f"VPI amount growth ratio {ratio:.4f} >= {MACRO_1_VPI_MIN_RATIO} "
                f"(1996-1999 mean {early_mean:.2f} EUR -> 2022-2025 mean {late_mean:.2f} EUR)"
            ),
            samples=(),
        )
    return DQCheckResult(
        name=name,
        passed=False,
        violation_count=1,
        message=(
            f"VPI amount growth ratio {ratio:.4f} < {MACRO_1_VPI_MIN_RATIO} "
            f"(1996-1999 mean {early_mean:.2f} EUR -> 2022-2025 mean {late_mean:.2f} EUR)"
        ),
        samples=(sample,),
    )


def _check_macro_2_crisis_volumes(conn: psycopg.Connection[Any]) -> DQCheckResult:
    name = "macro_2_crisis_volume_spikes"
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(_SQL_MACRO_2_CRISIS_VOLUMES)
        row = cur.fetchone()

    gfc_count = int(row["gfc_count"]) if row and row["gfc_count"] is not None else 0
    energy_count = int(row["energy_count"]) if row and row["energy_count"] is not None else 0
    baseline_count = int(row["baseline_count"]) if row and row["baseline_count"] is not None else 0

    if gfc_count == 0 or energy_count == 0 or baseline_count == 0:
        sample = {
            "gfc_count": gfc_count,
            "energy_count": energy_count,
            "baseline_count": baseline_count,
            "threshold": str(MACRO_2_CRISIS_MIN_RATIO),
        }
        return DQCheckResult(
            name=name,
            passed=False,
            violation_count=1,
            message="Empty case volume in 2008-2009, 2022-2023, or 2015-2019 baseline",
            samples=(sample,),
        )

    gfc_rate = Decimal(gfc_count) / _DAYS_2008_2009
    energy_rate = Decimal(energy_count) / _DAYS_2022_2023
    baseline_rate = Decimal(baseline_count) / _DAYS_2015_2019
    gfc_ratio = gfc_rate / baseline_rate
    energy_ratio = energy_rate / baseline_rate

    failures: list[dict[str, Any]] = []
    if gfc_ratio < MACRO_2_CRISIS_MIN_RATIO:
        failures.append(
            {
                "period": "2008-2009_gfc",
                "count": gfc_count,
                "daily_rate": f"{gfc_rate:.4f}",
                "baseline_daily_rate": f"{baseline_rate:.4f}",
                "ratio": f"{gfc_ratio:.4f}",
                "threshold": str(MACRO_2_CRISIS_MIN_RATIO),
            }
        )
    if energy_ratio < MACRO_2_CRISIS_MIN_RATIO:
        failures.append(
            {
                "period": "2022-2023_energy_inflation",
                "count": energy_count,
                "daily_rate": f"{energy_rate:.4f}",
                "baseline_daily_rate": f"{baseline_rate:.4f}",
                "ratio": f"{energy_ratio:.4f}",
                "threshold": str(MACRO_2_CRISIS_MIN_RATIO),
            }
        )

    if not failures:
        return DQCheckResult(
            name=name,
            passed=True,
            violation_count=0,
            message=(
                f"Crisis volume spikes verified: GFC {gfc_ratio:.4f}x, "
                f"Energy/Inflation {energy_ratio:.4f}x (min {MACRO_2_CRISIS_MIN_RATIO}x)"
            ),
            samples=(),
        )
    return DQCheckResult(
        name=name,
        passed=False,
        violation_count=len(failures),
        message=(
            f"Crisis volume spike check failed: GFC {gfc_ratio:.4f}x, "
            f"Energy/Inflation {energy_ratio:.4f}x (min {MACRO_2_CRISIS_MIN_RATIO}x)"
        ),
        samples=tuple(failures),
    )


def _check_macro_3_flut_2021(conn: psycopg.Connection[Any]) -> DQCheckResult:
    name = "macro_3_flut_2021_regional_plz"
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(_SQL_MACRO_3_FLUT_2021)
        row = cur.fetchone()

    flut_total = int(row["flut_total"]) if row and row["flut_total"] is not None else 0
    flut_region = int(row["flut_region"]) if row and row["flut_region"] is not None else 0
    baseline_total = int(row["baseline_total"]) if row and row["baseline_total"] is not None else 0
    baseline_region = (
        int(row["baseline_region"]) if row and row["baseline_region"] is not None else 0
    )

    if flut_total == 0 or baseline_total == 0 or baseline_region == 0:
        sample = {
            "flut_total": flut_total,
            "flut_plz_50_54": flut_region,
            "baseline_total": baseline_total,
            "baseline_plz_50_54": baseline_region,
            "threshold": str(MACRO_3_FLUT_MIN_RATIO),
        }
        return DQCheckResult(
            name=name,
            passed=False,
            violation_count=1,
            message="Insufficient cases in 2021-H2 or 2016-2019 PLZ 50*-54* baseline",
            samples=(sample,),
        )

    flut_share = Decimal(flut_region) / Decimal(flut_total)
    baseline_share = Decimal(baseline_region) / Decimal(baseline_total)
    ratio = flut_share / baseline_share

    if ratio >= MACRO_3_FLUT_MIN_RATIO:
        return DQCheckResult(
            name=name,
            passed=True,
            violation_count=0,
            message=(
                f"Flut 2021 PLZ 50*-54* share ratio {ratio:.4f}x >= {MACRO_3_FLUT_MIN_RATIO}x "
                f"({flut_share:.4%} vs baseline {baseline_share:.4%})"
            ),
            samples=(),
        )
    sample = {
        "flut_total": flut_total,
        "flut_plz_50_54": flut_region,
        "flut_share": f"{flut_share:.6f}",
        "baseline_total": baseline_total,
        "baseline_plz_50_54": baseline_region,
        "baseline_share": f"{baseline_share:.6f}",
        "ratio": f"{ratio:.4f}",
        "threshold": str(MACRO_3_FLUT_MIN_RATIO),
    }
    return DQCheckResult(
        name=name,
        passed=False,
        violation_count=1,
        message=(
            f"Flut 2021 PLZ 50*-54* share ratio {ratio:.4f}x < {MACRO_3_FLUT_MIN_RATIO}x "
            f"({flut_share:.4%} vs baseline {baseline_share:.4%})"
        ),
        samples=(sample,),
    )


def _check_macro_4_interest_regime(conn: psycopg.Connection[Any]) -> DQCheckResult:
    name = "macro_4_interest_regime_shift"
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(_SQL_MACRO_4_INTEREST_REGIME)
        row = cur.fetchone()

    low_count = int(row["low_rate_count"]) if row and row["low_rate_count"] is not None else 0
    high_count = int(row["high_rate_count"]) if row and row["high_rate_count"] is not None else 0
    low_avg = Decimal(str(row["low_rate_avg"])) if row and row["low_rate_avg"] is not None else None
    high_avg = (
        Decimal(str(row["high_rate_avg"])) if row and row["high_rate_avg"] is not None else None
    )

    if (
        low_count == 0
        or high_count == 0
        or low_avg is None
        or high_avg is None
        or low_avg <= 0
        or high_avg <= 0
    ):
        sample = {
            "low_rate_count": low_count,
            "low_rate_avg": str(low_avg) if low_avg is not None else None,
            "high_rate_count": high_count,
            "high_rate_avg": str(high_avg) if high_avg is not None else None,
            "threshold": str(MACRO_4_INTEREST_MIN_RATIO),
        }
        return DQCheckResult(
            name=name,
            passed=False,
            violation_count=1,
            message="Insufficient positive interest claims in 2016-2021 or 2023-2025",
            samples=(sample,),
        )

    ratio = high_avg / low_avg
    if ratio >= MACRO_4_INTEREST_MIN_RATIO:
        return DQCheckResult(
            name=name,
            passed=True,
            violation_count=0,
            message=(
                f"Interest regime shift ratio {ratio:.4f}x >= {MACRO_4_INTEREST_MIN_RATIO}x "
                f"(2016-2021 avg {low_avg:.6f} -> 2023-2025 avg {high_avg:.6f})"
            ),
            samples=(),
        )
    sample = {
        "low_rate_count": low_count,
        "low_rate_avg": f"{low_avg:.6f}",
        "high_rate_count": high_count,
        "high_rate_avg": f"{high_avg:.6f}",
        "ratio": f"{ratio:.4f}",
        "threshold": str(MACRO_4_INTEREST_MIN_RATIO),
    }
    return DQCheckResult(
        name=name,
        passed=False,
        violation_count=1,
        message=(
            f"Interest regime shift ratio {ratio:.4f}x < {MACRO_4_INTEREST_MIN_RATIO}x "
            f"(2016-2021 avg {low_avg:.6f} -> 2023-2025 avg {high_avg:.6f})"
        ),
        samples=(sample,),
    )


def run_dq_checks(
    conn: psycopg.Connection[Any],
    *,
    include_macro_checks: bool = True,
) -> DQReport:
    """Execute all SQL-pushdown data-quality checks using SELECT-only queries."""
    checks: list[DQCheckResult] = [
        _run_violation_check(
            conn,
            name="component_balances",
            query=_SQL_COMPONENT_BALANCES,
            ok_message="All component bounds, claim statuses, case balances, and payments match",
        ),
        _run_violation_check(
            conn,
            name="rls_mirror_integrity",
            query=_SQL_RLS_MIRROR_INTEGRITY,
            ok_message="All RLS payments cleanly mirror original tilgungsart without korrektur",
        ),
        _run_violation_check(
            conn,
            name="scd2_address_integrity",
            query=_SQL_SCD2_ADDRESS_INTEGRITY,
            ok_message="All debtors have exactly one current address and non-overlapping windows",
        ),
        _run_violation_check(
            conn,
            name="chronology_integrity",
            query=_SQL_CHRONOLOGY_INTEGRITY,
            ok_message="All events satisfy case handover, RLS, and closure chronology",
        ),
    ]

    if include_macro_checks:
        checks.extend(
            [
                _check_macro_1_vpi(conn),
                _check_macro_2_crisis_volumes(conn),
                _check_macro_3_flut_2021(conn),
                _check_macro_4_interest_regime(conn),
            ]
        )

    all_passed = all(check.passed for check in checks)
    return DQReport(passed=all_passed, checks=tuple(checks))


def _env_first(keys: Sequence[str], default: str) -> str:
    for key in keys:
        value = os.environ.get(key)
        if value is not None and value != "":
            return value
    return default


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="dq_check.py",
        description="Read-only SQL-pushdown data-quality checker for inkasso-pg.",
    )
    parser.add_argument(
        "--db",
        action="store_true",
        help="Run DQ checks against the PostgreSQL database (required).",
    )
    parser.add_argument(
        "--host",
        default=None,
        help="PostgreSQL host (default: $INKASSO_PG_HOST -> $INKASSO_PGHOST -> 127.0.0.1).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="PostgreSQL port (default: $INKASSO_PG_PORT -> $INKASSO_PGPORT -> 5432).",
    )
    parser.add_argument(
        "--dbname",
        default=None,
        help="PostgreSQL database (default: $INKASSO_PG_DB -> $INKASSO_PGDATABASE -> inkasso).",
    )
    parser.add_argument(
        "--user",
        default=None,
        help="PostgreSQL user (default: $INKASSO_PG_USER -> inkasso_etl_ro).",
    )
    parser.add_argument(
        "--skip-macro-checks",
        action="store_true",
        help="Skip the 4 30-year macro-shock statistical checks.",
    )
    parser.add_argument(
        "--json",
        dest="json_output",
        action="store_true",
        help="Emit the DQ report as JSON on stdout.",
    )
    return parser


def _report_to_dict(report: DQReport) -> dict[str, Any]:
    return {
        "passed": report.passed,
        "checks": [
            {
                "name": check.name,
                "passed": check.passed,
                "violation_count": check.violation_count,
                "message": check.message,
                "samples": list(check.samples),
            }
            for check in report.checks
        ],
    }


def _print_text_report(report: DQReport) -> None:
    for check in report.checks:
        status = "PASS" if check.passed else "FAIL"
        print(f"[{status}] {check.name}: {check.message}")
        for sample in check.samples[:5]:
            print(f"  sample: {json.dumps(sample, default=str, sort_keys=True)}")
        if len(check.samples) > 5:
            print(f"  ... ({len(check.samples) - 5} more sample(s) omitted; use --json for all)")
    overall = "PASSED" if report.passed else "FAILED"
    print(f"DQ overall: {overall} ({sum(c.passed for c in report.checks)}/{len(report.checks)})")


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint returning 0 (all green), 1 (DQ failed), or 2 (usage/connection error)."""
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 2
        return 0 if code == 0 else 2

    if not args.db:
        print("Error: --db is required.", file=sys.stderr)
        return 2

    host = args.host or _env_first(("INKASSO_PG_HOST", "INKASSO_PGHOST"), "127.0.0.1")
    if args.port is not None:
        port = int(args.port)
    else:
        raw_port = _env_first(("INKASSO_PG_PORT", "INKASSO_PGPORT"), "5432")
        try:
            port = int(raw_port)
        except ValueError:
            print(f"Error: invalid PostgreSQL port: {raw_port!r}", file=sys.stderr)
            return 2
    dbname = args.dbname or _env_first(("INKASSO_PG_DB", "INKASSO_PGDATABASE"), "inkasso")
    user = args.user or _env_first(("INKASSO_PG_USER",), "inkasso_etl_ro")
    password = _env_first(("INKASSO_ETL_RO_PASSWORD", "INKASSO_PGPASSWORD"), "")

    try:
        with psycopg.connect(
            host=host,
            port=port,
            dbname=dbname,
            user=user,
            password=password,
            autocommit=True,
            connect_timeout=10,
            options="-c default_transaction_read_only=on",
        ) as conn:
            report = run_dq_checks(conn, include_macro_checks=not args.skip_macro_checks)
    except psycopg.Error as exc:
        print(f"Database error: {exc}", file=sys.stderr)
        return 2

    if args.json_output:
        print(json.dumps(_report_to_dict(report), indent=2, default=str))
    else:
        _print_text_report(report)

    return 0 if report.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
