-- Sekundaer-Indizes fuer operative Abfragen, FK-Joins & High-Water-Mark-Extraktion (aktualisiert_am).
-- Getrennt von 01_inkasso_schema.sql, damit der GB-Bulk-Load voruebergehend ohne Sekundaer-Index-Overhead
-- laufen und die Indizes im Finalize-Schritt idempotent wiederherstellen kann.

CREATE INDEX IF NOT EXISTS mandanten_aktualisiert_idx
    ON inkasso.mandanten (aktualisiert_am);

CREATE INDEX IF NOT EXISTS schuldner_aktualisiert_idx
    ON inkasso.schuldner (aktualisiert_am);

CREATE INDEX IF NOT EXISTS schuldner_adressen_aktualisiert_idx
    ON inkasso.schuldner_adressen (aktualisiert_am);
CREATE INDEX IF NOT EXISTS schuldner_adressen_schuldner_idx
    ON inkasso.schuldner_adressen (schuldner_id);

CREATE INDEX IF NOT EXISTS akten_aktualisiert_idx
    ON inkasso.akten (aktualisiert_am);
CREATE INDEX IF NOT EXISTS akten_status_idx
    ON inkasso.akten (aktenstatus);
CREATE INDEX IF NOT EXISTS akten_mandant_idx
    ON inkasso.akten (mandant_id);
CREATE INDEX IF NOT EXISTS akten_schuldner_idx
    ON inkasso.akten (schuldner_id);
CREATE INDEX IF NOT EXISTS akten_uebergabe_idx
    ON inkasso.akten (uebergabe_datum);

CREATE INDEX IF NOT EXISTS forderungen_aktualisiert_idx
    ON inkasso.forderungen (aktualisiert_am);
CREATE INDEX IF NOT EXISTS forderungen_akte_idx
    ON inkasso.forderungen (akte_id);
CREATE INDEX IF NOT EXISTS forderungen_status_idx
    ON inkasso.forderungen (forderungsstatus);

CREATE INDEX IF NOT EXISTS mahnstufen_aktualisiert_idx
    ON inkasso.mahnstufen_verlauf (aktualisiert_am);
CREATE INDEX IF NOT EXISTS mahnstufen_akte_datum_idx
    ON inkasso.mahnstufen_verlauf (akte_id, versendet_am DESC);

CREATE INDEX IF NOT EXISTS zahlungsplaene_aktualisiert_idx
    ON inkasso.zahlungsplaene (aktualisiert_am);
CREATE INDEX IF NOT EXISTS zahlungsplaene_akte_status_idx
    ON inkasso.zahlungsplaene (akte_id, status);

CREATE INDEX IF NOT EXISTS zahlungen_aktualisiert_idx
    ON inkasso.zahlungen (aktualisiert_am);
CREATE INDEX IF NOT EXISTS zahlungen_akte_datum_idx
    ON inkasso.zahlungen (akte_id, buchungsdatum DESC);
CREATE INDEX IF NOT EXISTS zahlungen_storno_idx
    ON inkasso.zahlungen (storno_von_zahlung_id)
    WHERE storno_von_zahlung_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS tilgungen_aktualisiert_idx
    ON inkasso.tilgungs_zuordnungen (aktualisiert_am);
CREATE INDEX IF NOT EXISTS tilgungen_zahlung_idx
    ON inkasso.tilgungs_zuordnungen (zahlung_id);
CREATE INDEX IF NOT EXISTS tilgungen_forderung_idx
    ON inkasso.tilgungs_zuordnungen (forderung_id);

CREATE INDEX IF NOT EXISTS simulator_laeufe_stichtag_idx
    ON inkasso.simulator_laeufe (stichtag DESC);
