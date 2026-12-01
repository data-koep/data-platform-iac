-- Post-Bulk-Finalize (ausgefuehrt unter inkasso_admin nach COPY-Bulk-Load & Index-Build):
-- 1. Synchronisiert alle IDENTITY-Sequences deterministisch auf max(pk) (auch fuer leere Tabellen sicher).
-- 2. Aktualisiert Planner-Statistiken via ANALYZE auf allen 10 Tabellen.

DO $$
DECLARE
    rec RECORD;
    seq_name TEXT;
    max_id BIGINT;
BEGIN
    FOR rec IN
        SELECT *
        FROM (VALUES
            ('mandanten', 'mandant_id'),
            ('schuldner', 'schuldner_id'),
            ('schuldner_adressen', 'adresse_id'),
            ('akten', 'akte_id'),
            ('forderungen', 'forderung_id'),
            ('mahnstufen_verlauf', 'mahnereignis_id'),
            ('zahlungsplaene', 'zahlungsplan_id'),
            ('zahlungen', 'zahlung_id'),
            ('tilgungs_zuordnungen', 'zuordnung_id'),
            ('simulator_laeufe', 'lauf_id')
        ) AS t(tbl_name, pk_col)
    LOOP
        seq_name := pg_get_serial_sequence('inkasso.' || rec.tbl_name, rec.pk_col);
        IF seq_name IS NULL THEN
            RAISE EXCEPTION 'Keine IDENTITY-Sequence gefunden fuer inkasso.%.%', rec.tbl_name, rec.pk_col;
        END IF;

        EXECUTE format('SELECT max(%I) FROM inkasso.%I', rec.pk_col, rec.tbl_name) INTO max_id;
        IF max_id IS NULL THEN
            PERFORM setval(seq_name, 1, false);
        ELSE
            PERFORM setval(seq_name, max_id, true);
        END IF;
    END LOOP;
END $$;

ANALYZE inkasso.mandanten;
ANALYZE inkasso.schuldner;
ANALYZE inkasso.schuldner_adressen;
ANALYZE inkasso.akten;
ANALYZE inkasso.forderungen;
ANALYZE inkasso.mahnstufen_verlauf;
ANALYZE inkasso.zahlungsplaene;
ANALYZE inkasso.zahlungen;
ANALYZE inkasso.tilgungs_zuordnungen;
ANALYZE inkasso.simulator_laeufe;
