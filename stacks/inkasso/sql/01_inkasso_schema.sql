-- Inkasso-OLTP-Quellsystem (VM 103 / inkasso-pg, PostgreSQL 18)
-- 9 normalisierte Fachtabellen + Betriebs-Steuertabelle simulator_laeufe + Diagnose-Views.
-- Alle Primaerschluessel nutzen GENERATED ALWAYS AS IDENTITY (COPY unterstuetzt explizite IDs).
-- Idempotent ausfuehrbar unter Rolle inkasso_admin.

CREATE SCHEMA IF NOT EXISTS inkasso;

-- Generische Trigger-Funktion fuer technische Aenderungszeit (HWM fuer inkrementelle ETL)
CREATE OR REPLACE FUNCTION inkasso.setze_aktualisiert_am() RETURNS trigger AS $$
BEGIN
    NEW.aktualisiert_am := now();
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

-- 1. Mandanten (Glaeubiger / Auftraggeber)
CREATE TABLE IF NOT EXISTS inkasso.mandanten (
    mandant_id              BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    mandant_nr              TEXT NOT NULL UNIQUE,
    firmenname              TEXT NOT NULL,
    branche                 TEXT NOT NULL CHECK (branche IN (
                                'e_commerce', 'telekommunikation', 'energie', 'gesundheit', 'verlag'
                            )),
    vertragsmodell          TEXT NOT NULL CHECK (vertragsmodell IN ('erfolgshonorar', 'pauschale', 'hybrid')),
    erfolgshonorar_prozent  NUMERIC(5, 2) NOT NULL CHECK (erfolgshonorar_prozent >= 0 AND erfolgshonorar_prozent <= 50),
    mahnfrist_tage          INT NOT NULL DEFAULT 14 CHECK (mahnfrist_tage BETWEEN 7 AND 60),
    aktiv                   BOOLEAN NOT NULL DEFAULT TRUE,
    erstellt_am             TIMESTAMPTZ NOT NULL DEFAULT now(),
    aktualisiert_am         TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- 2. Schuldner (Privatpersonen & Gewerbe – 100 % synthetisch, keine echten PII)
CREATE TABLE IF NOT EXISTS inkasso.schuldner (
    schuldner_id          BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    schuldner_nr          TEXT NOT NULL UNIQUE,
    schuldner_typ         TEXT NOT NULL CHECK (schuldner_typ IN ('privatperson', 'gewerbe')),
    anrede                TEXT NOT NULL CHECK (anrede IN ('Frau', 'Herr', 'Firma')),
    vorname               TEXT,
    nachname              TEXT,
    firmenname            TEXT,
    geburtsdatum          DATE,
    bonitaets_score       INT NOT NULL CHECK (bonitaets_score BETWEEN 100 AND 600),
    risikoklasse          CHAR(1) NOT NULL CHECK (risikoklasse IN ('A', 'B', 'C', 'D')),
    insolvenz_flag        BOOLEAN NOT NULL DEFAULT FALSE,
    kommunikationssperre  BOOLEAN NOT NULL DEFAULT FALSE,
    erstellt_am           TIMESTAMPTZ NOT NULL DEFAULT now(),
    aktualisiert_am       TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK (
        (schuldner_typ = 'gewerbe' AND anrede = 'Firma' AND firmenname IS NOT NULL)
        OR (
            schuldner_typ = 'privatperson'
            AND anrede IN ('Frau', 'Herr')
            AND vorname IS NOT NULL
            AND nachname IS NOT NULL
        )
    )
);

-- 3. Schuldner-Adressen (Gueltigkeitszeit / SCD-Type-2-Quelle fuer DWH & DSGVO-Tombstoning)
CREATE TABLE IF NOT EXISTS inkasso.schuldner_adressen (
    adresse_id        BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    schuldner_id      BIGINT NOT NULL REFERENCES inkasso.schuldner(schuldner_id) ON DELETE CASCADE,
    strasse           TEXT NOT NULL,
    hausnummer        TEXT NOT NULL,
    plz               TEXT NOT NULL CHECK (plz ~ '^[0-9]{5}$'),
    ort               TEXT NOT NULL,
    land              CHAR(2) NOT NULL DEFAULT 'DE',
    adressstatus      TEXT NOT NULL DEFAULT 'gueltig' CHECK (adressstatus IN (
                          'gueltig', 'unbekannt_verzogen', 'postruecklaeufer'
                      )),
    gueltig_ab        DATE NOT NULL,
    gueltig_bis       DATE,
    ist_aktuell       BOOLEAN NOT NULL DEFAULT TRUE,
    erstellt_am       TIMESTAMPTZ NOT NULL DEFAULT now(),
    aktualisiert_am   TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK (gueltig_bis IS NULL OR gueltig_bis >= gueltig_ab),
    CHECK (ist_aktuell = (gueltig_bis IS NULL))
);

CREATE UNIQUE INDEX IF NOT EXISTS schuldner_adressen_eine_aktuelle_idx
    ON inkasso.schuldner_adressen (schuldner_id)
    WHERE ist_aktuell = TRUE;

-- 4. Inkasso-Akten (Vorgaenge)
CREATE TABLE IF NOT EXISTS inkasso.akten (
    akte_id             BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    aktenzeichen        TEXT NOT NULL UNIQUE,
    mandant_id          BIGINT NOT NULL REFERENCES inkasso.mandanten(mandant_id),
    schuldner_id        BIGINT NOT NULL REFERENCES inkasso.schuldner(schuldner_id),
    sachbearbeiter_team TEXT NOT NULL CHECK (sachbearbeiter_team IN (
                            'vorgerichtlich_a', 'vorgerichtlich_b', 'ratenzahlung', 'gericht_vollstreckung'
                        )),
    aktenstatus         TEXT NOT NULL CHECK (aktenstatus IN (
                            'neu', 'vorgerichtlich', 'ratenzahlung', 'gerichtlich', 'tituliert',
                            'abgeschlossen_bezahlt', 'abgeschlossen_uneinbringlich', 'storniert'
                        )),
    uebergabe_datum     DATE NOT NULL,
    verjaehrung_datum   DATE NOT NULL,
    risikoklasse        CHAR(1) NOT NULL CHECK (risikoklasse IN ('A', 'B', 'C', 'D')),
    abgeschlossen_am    DATE,
    erstellt_am         TIMESTAMPTZ NOT NULL DEFAULT now(),
    aktualisiert_am     TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK (verjaehrung_datum >= uebergabe_datum),
    CHECK (abgeschlossen_am IS NULL OR abgeschlossen_am >= uebergabe_datum),
    CHECK (
        (
            aktenstatus IN ('abgeschlossen_bezahlt', 'abgeschlossen_uneinbringlich', 'storniert')
            AND abgeschlossen_am IS NOT NULL
        )
        OR (
            aktenstatus NOT IN ('abgeschlossen_bezahlt', 'abgeschlossen_uneinbringlich', 'storniert')
            AND abgeschlossen_am IS NULL
        )
    )
);

-- 5. Forderungen (Einzelforderungen pro Akte – 1:n; Betraege ab 1996 durchgaengig in EUR normiert)
CREATE TABLE IF NOT EXISTS inkasso.forderungen (
    forderung_id          BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    akte_id               BIGINT NOT NULL REFERENCES inkasso.akten(akte_id) ON DELETE CASCADE,
    rechnungs_nr          TEXT NOT NULL,
    forderungsart         TEXT NOT NULL CHECK (forderungsart IN (
                              'warenlieferung', 'dienstleistung', 'telekommunikation', 'energie', 'abo'
                          )),
    ursprungsbetrag_eur   NUMERIC(12, 2) NOT NULL CHECK (ursprungsbetrag_eur > 0),
    mahngebuehren_eur     NUMERIC(12, 2) NOT NULL DEFAULT 0.00 CHECK (mahngebuehren_eur >= 0),
    verzugszinsen_eur     NUMERIC(12, 2) NOT NULL DEFAULT 0.00 CHECK (verzugszinsen_eur >= 0),
    inkassoverguetung_eur NUMERIC(12, 2) NOT NULL DEFAULT 0.00 CHECK (inkassoverguetung_eur >= 0),
    waehrung              CHAR(3) NOT NULL DEFAULT 'EUR',
    rechnungsdatum        DATE NOT NULL,
    faelligkeitsdatum     DATE NOT NULL,
    verzug_seit           DATE NOT NULL,
    ist_bestritten        BOOLEAN NOT NULL DEFAULT FALSE,
    bestreitungsgrund     TEXT,
    forderungsstatus      TEXT NOT NULL DEFAULT 'offen' CHECK (forderungsstatus IN (
                              'offen', 'teilbezahlt', 'beglichen', 'ausgebucht', 'storniert'
                          )),
    erstellt_am           TIMESTAMPTZ NOT NULL DEFAULT now(),
    aktualisiert_am       TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (akte_id, rechnungs_nr),
    CHECK (faelligkeitsdatum >= rechnungsdatum),
    CHECK (verzug_seit >= faelligkeitsdatum)
);

-- 6. Mahnstufen-Verlauf (Eskalations- & Kommunikationsereignisse)
CREATE TABLE IF NOT EXISTS inkasso.mahnstufen_verlauf (
    mahnereignis_id  BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    akte_id          BIGINT NOT NULL REFERENCES inkasso.akten(akte_id) ON DELETE CASCADE,
    mahnstufe        TEXT NOT NULL CHECK (mahnstufe IN (
                         'zahlungserinnerung', 'mahnung_1', 'mahnung_2', 'mahnung_3',
                         'inkasso_erstschreiben', 'mahnbescheid', 'vollstreckungsbescheid',
                         'gerichtsvollzieher'
                     )),
    kanal            TEXT NOT NULL CHECK (kanal IN ('brief', 'email', 'sms', 'telefon', 'gericht')),
    versendet_am     DATE NOT NULL,
    frist_bis        DATE NOT NULL,
    zustellstatus    TEXT NOT NULL DEFAULT 'zugestellt' CHECK (zustellstatus IN (
                         'zugestellt', 'unzustellbar', 'offen'
                     )),
    gebuehr_eur      NUMERIC(10, 2) NOT NULL DEFAULT 0.00 CHECK (gebuehr_eur >= 0),
    notiz            TEXT,
    erstellt_am      TIMESTAMPTZ NOT NULL DEFAULT now(),
    aktualisiert_am  TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK (frist_bis >= versendet_am)
);

-- 7. Zahlungsplaene (Ratenzahlungsvereinbarungen)
CREATE TABLE IF NOT EXISTS inkasso.zahlungsplaene (
    zahlungsplan_id          BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    akte_id                  BIGINT NOT NULL REFERENCES inkasso.akten(akte_id) ON DELETE CASCADE,
    vereinbart_am            DATE NOT NULL,
    gesamtbetrag_eur         NUMERIC(12, 2) NOT NULL CHECK (gesamtbetrag_eur > 0),
    raten_anzahl             INT NOT NULL CHECK (raten_anzahl BETWEEN 2 AND 48),
    ratenbetrag_eur          NUMERIC(12, 2) NOT NULL CHECK (ratenbetrag_eur > 0),
    faelligkeitstag_im_monat INT NOT NULL CHECK (faelligkeitstag_im_monat BETWEEN 1 AND 28),
    erste_rate_am            DATE NOT NULL,
    status                   TEXT NOT NULL DEFAULT 'aktiv' CHECK (status IN (
                                 'aktiv', 'erfuellt', 'geplatzt', 'widerrufen'
                             )),
    verpasste_raten_folge    INT NOT NULL DEFAULT 0 CHECK (verpasste_raten_folge >= 0),
    erstellt_am              TIMESTAMPTZ NOT NULL DEFAULT now(),
    aktualisiert_am          TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK (erste_rate_am >= vereinbart_am)
);

-- 8. Zahlungen (Zahlungseingaenge, SEPA-Ruecklastschriften & Stornos)
CREATE TABLE IF NOT EXISTS inkasso.zahlungen (
    zahlung_id             BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    akte_id                BIGINT NOT NULL REFERENCES inkasso.akten(akte_id) ON DELETE CASCADE,
    zahlungsplan_id        BIGINT REFERENCES inkasso.zahlungsplaene(zahlungsplan_id) ON DELETE SET NULL,
    zahlungs_ref           TEXT NOT NULL UNIQUE,
    betrag_eur             NUMERIC(12, 2) NOT NULL CHECK (betrag_eur <> 0),
    buchungsdatum          DATE NOT NULL,
    wertstellungsdatum     DATE NOT NULL,
    zahlungsweg            TEXT NOT NULL CHECK (zahlungsweg IN (
                               'ueberweisung', 'lastschrift', 'gerichtsvollzieher', 'mandant_direktzahlung'
                           )),
    verwendungszweck       TEXT NOT NULL,
    zahlungsstatus         TEXT NOT NULL CHECK (zahlungsstatus IN (
                               'verbucht', 'teilzugeordnet', 'ruecklastschrift', 'storniert'
                           )),
    ruecklaeufer_grund     TEXT,
    storno_von_zahlung_id  BIGINT REFERENCES inkasso.zahlungen(zahlung_id) ON DELETE SET NULL,
    erstellt_am            TIMESTAMPTZ NOT NULL DEFAULT now(),
    aktualisiert_am        TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK (
        (
            zahlungsstatus = 'ruecklastschrift'
            AND betrag_eur < 0
            AND storno_von_zahlung_id IS NOT NULL
        )
        OR (
            zahlungsstatus <> 'ruecklastschrift'
            AND betrag_eur > 0
            AND storno_von_zahlung_id IS NULL
        )
    )
);

-- 9. Tilgungs-Zuordnungen
--    Gesetzliche Vorgabe (Paragraph 367 Abs. 1 BGB): Kosten -> Zinsen -> Hauptforderung.
--    Synthetische Modellannahme fuer Binnenreihenfolge der Kosten: inkassoverguetung -> mahngebuehren.
--    Ruecklastschrift-Gegenbuchungen uebernehmen die originale tilgungsart mit negativem betrag_eur.
CREATE TABLE IF NOT EXISTS inkasso.tilgungs_zuordnungen (
    zuordnung_id     BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    zahlung_id       BIGINT NOT NULL REFERENCES inkasso.zahlungen(zahlung_id) ON DELETE CASCADE,
    forderung_id     BIGINT NOT NULL REFERENCES inkasso.forderungen(forderung_id) ON DELETE CASCADE,
    tilgungsart      TEXT NOT NULL CHECK (tilgungsart IN (
                         'inkassoverguetung', 'mahngebuehren', 'verzugszinsen', 'hauptforderung', 'korrektur'
                     )),
    betrag_eur       NUMERIC(12, 2) NOT NULL CHECK (betrag_eur <> 0),
    zugeordnet_am    DATE NOT NULL,
    aktualisiert_am  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Betriebs-Metadatentabelle fuer Lifecycle, Idempotenz & Recovery (Prepare -> Bulk-Load -> Finalize + DQ)
-- Status 'completed' darf erst nach erfolgreicher Finalisierung und DQ-Pruefung gesetzt werden.
CREATE TABLE IF NOT EXISTS inkasso.simulator_laeufe (
    lauf_id            BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    gestartet_am       TIMESTAMPTZ NOT NULL DEFAULT now(),
    beendet_am         TIMESTAMPTZ,
    modus              TEXT NOT NULL CHECK (modus IN ('bulk_init', 'tick')),
    status             TEXT NOT NULL DEFAULT 'running' CHECK (status IN (
                           'running', 'loaded', 'completed', 'failed'
                       )),
    profil             TEXT NOT NULL DEFAULT 'default',
    stichtag           DATE NOT NULL,
    seed               BIGINT NOT NULL,
    neue_akten         BIGINT NOT NULL DEFAULT 0 CHECK (neue_akten >= 0),
    neue_mahnungen     BIGINT NOT NULL DEFAULT 0 CHECK (neue_mahnungen >= 0),
    neue_zahlungen     BIGINT NOT NULL DEFAULT 0 CHECK (neue_zahlungen >= 0),
    neue_ruecklaeufer  BIGINT NOT NULL DEFAULT 0 CHECK (neue_ruecklaeufer >= 0),
    dauer_ms           BIGINT NOT NULL DEFAULT 0 CHECK (dauer_ms >= 0),
    parameter_json     JSONB NOT NULL DEFAULT '{}'::jsonb,
    notiz              TEXT,
    CHECK (beendet_am IS NULL OR beendet_am >= gestartet_am)
);

-- Harte Lifecycle-Unique-Constraints: hoechstens ein abgeschlossener bulk_init und ein completed tick je Stichtag
CREATE UNIQUE INDEX IF NOT EXISTS simulator_laeufe_eine_bulk_init_completed_idx
    ON inkasso.simulator_laeufe (modus)
    WHERE modus = 'bulk_init' AND status = 'completed';

CREATE UNIQUE INDEX IF NOT EXISTS simulator_laeufe_tick_stichtag_completed_idx
    ON inkasso.simulator_laeufe (stichtag)
    WHERE modus = 'tick' AND status = 'completed';

-- aktualisiert_am-Trigger auf allen 9 Fachtabellen
DO $$
DECLARE
    tbl TEXT;
BEGIN
    FOREACH tbl IN ARRAY ARRAY[
        'mandanten', 'schuldner', 'schuldner_adressen', 'akten', 'forderungen',
        'mahnstufen_verlauf', 'zahlungsplaene', 'zahlungen', 'tilgungs_zuordnungen'
    ]
    LOOP
        EXECUTE format('DROP TRIGGER IF EXISTS trg_%s_touch ON inkasso.%I;', tbl, tbl);
        EXECUTE format(
            'CREATE TRIGGER trg_%s_touch BEFORE UPDATE ON inkasso.%I '
            'FOR EACH ROW EXECUTE FUNCTION inkasso.setze_aktualisiert_am();',
            tbl, tbl
        );
    END LOOP;
END $$;

-- Diagnose-Views fuer Betriebs- & ETL-Pruefung (read-only)
CREATE OR REPLACE VIEW inkasso.v_akten_saldo AS
WITH ford AS (
    SELECT
        akte_id,
        count(*)::bigint AS anzahl_forderungen,
        coalesce(sum(ursprungsbetrag_eur), 0)::numeric(14, 2) AS summe_hauptforderung_eur,
        coalesce(sum(mahngebuehren_eur + verzugszinsen_eur + inkassoverguetung_eur), 0)::numeric(14, 2)
            AS summe_nebenkosten_eur,
        coalesce(
            sum(ursprungsbetrag_eur + mahngebuehren_eur + verzugszinsen_eur + inkassoverguetung_eur),
            0
        )::numeric(14, 2) AS gesamtforderung_eur
    FROM inkasso.forderungen
    WHERE forderungsstatus <> 'storniert'
    GROUP BY akte_id
),
tilg AS (
    SELECT
        f.akte_id,
        coalesce(sum(t.betrag_eur), 0)::numeric(14, 2) AS getilgt_eur
    FROM inkasso.tilgungs_zuordnungen t
    JOIN inkasso.forderungen f ON f.forderung_id = t.forderung_id
    GROUP BY f.akte_id
)
SELECT
    a.akte_id,
    a.aktenzeichen,
    a.aktenstatus,
    a.risikoklasse,
    m.firmenname AS mandant,
    coalesce(f.anzahl_forderungen, 0)::bigint AS anzahl_forderungen,
    coalesce(f.gesamtforderung_eur, 0)::numeric(14, 2) AS gesamtforderung_eur,
    coalesce(t.getilgt_eur, 0)::numeric(14, 2) AS getilgt_eur,
    (coalesce(f.gesamtforderung_eur, 0) - coalesce(t.getilgt_eur, 0))::numeric(14, 2) AS restbetrag_eur
FROM inkasso.akten a
JOIN inkasso.mandanten m ON m.mandant_id = a.mandant_id
LEFT JOIN ford f ON f.akte_id = a.akte_id
LEFT JOIN tilg t ON t.akte_id = a.akte_id;

CREATE OR REPLACE VIEW inkasso.v_tages_kennzahlen AS
SELECT
    (SELECT count(*)::bigint FROM inkasso.mandanten) AS anzahl_mandanten,
    (SELECT count(*)::bigint FROM inkasso.schuldner) AS anzahl_schuldner,
    (SELECT count(*)::bigint FROM inkasso.schuldner_adressen) AS anzahl_adressen,
    (SELECT count(*)::bigint FROM inkasso.akten) AS anzahl_akten,
    (SELECT count(*)::bigint FROM inkasso.forderungen) AS anzahl_forderungen,
    (SELECT count(*)::bigint FROM inkasso.mahnstufen_verlauf) AS anzahl_mahnereignisse,
    (SELECT count(*)::bigint FROM inkasso.zahlungsplaene) AS anzahl_zahlungsplaene,
    (SELECT count(*)::bigint FROM inkasso.zahlungen) AS anzahl_zahlungen,
    (SELECT count(*)::bigint FROM inkasso.tilgungs_zuordnungen) AS anzahl_tilgungen,
    (
        SELECT coalesce(
            sum(ursprungsbetrag_eur + mahngebuehren_eur + verzugszinsen_eur + inkassoverguetung_eur),
            0
        )::numeric(16, 2)
        FROM inkasso.forderungen
        WHERE forderungsstatus <> 'storniert'
    ) AS gesamtforderung_eur,
    (
        SELECT coalesce(sum(betrag_eur), 0)::numeric(16, 2)
        FROM inkasso.tilgungs_zuordnungen
    ) AS getilgt_gesamt_eur,
    (
        SELECT max(stichtag)
        FROM inkasso.simulator_laeufe
        WHERE status = 'completed'
    ) AS letzter_stichtag;
