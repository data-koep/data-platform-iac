-- Synthetischer Auszug aus dem lokalen dbt-Build der Januar-/Februar-Fixture.
CREATE TABLE dim_adresse_scd2 (
    adresse_id BIGINT,
    schuldner_id BIGINT,
    gueltig_ab DATE,
    gueltig_bis DATE,
    stichtag DATE,
    naechste_beobachtung DATE,
    strasse VARCHAR,
    hausnummer VARCHAR,
    plz VARCHAR,
    ort VARCHAR
);
INSERT INTO dim_adresse_scd2 VALUES
    (1, 1, '2020-01-01', '2026-02-03', '2026-02-04', '2026-02-05', NULL, NULL, NULL, NULL),
    (1, 1, '2020-01-01', NULL, '2026-01-31', '2026-02-04', NULL, NULL, NULL, NULL),
    (2, 1, '2026-02-04', NULL, '2026-02-04', '2026-02-05', NULL, NULL, NULL, NULL),
    (2, 1, '2026-02-04', NULL, '2026-02-05', NULL, NULL, NULL, NULL, NULL);

CREATE TABLE fct_akten_stichtag (
    stichtag DATE,
    akte_id BIGINT,
    schuldner_id BIGINT,
    adresse_id BIGINT,
    gesamt DECIMAL(38,2),
    getilgt DECIMAL(38,2),
    anzahl_forderungen HUGEINT,
    anzahl_tilgungen HUGEINT,
    restbetrag_eur DECIMAL(38,2)
);
INSERT INTO fct_akten_stichtag VALUES
    ('2026-01-31', 102, 1, 1, '150.00', '150.00', 1, 3, '0.00'),
    ('2026-02-04', 102, 1, 2, '156.00', '0.00', 1, 6, '156.00'),
    ('2026-02-05', 102, 1, 2, '156.00', '0.00', 1, 6, '156.00');

CREATE TABLE fct_forderungen (
    stichtag DATE,
    akte_id BIGINT,
    forderung_id BIGINT,
    inkassoverguetung_eur DECIMAL(12,2),
    mahngebuehren_eur DECIMAL(12,2),
    verzugszinsen_eur DECIMAL(12,2),
    ursprungsbetrag_eur DECIMAL(12,2),
    gesamt DECIMAL(15,2)
);
INSERT INTO fct_forderungen VALUES
    ('2026-01-31', 102, 1, '48.75', '0.00', '1.00', '100.25', '150.00'),
    ('2026-02-04', 102, 1, '48.75', '6.00', '1.00', '100.25', '156.00'),
    ('2026-02-05', 102, 1, '48.75', '6.00', '1.00', '100.25', '156.00');

CREATE TABLE fct_forderungskomponenten (
    stichtag DATE,
    forderung_id BIGINT,
    tilgungsart VARCHAR,
    tilgungsrang INTEGER,
    getilgt DECIMAL(38,2),
    offen DECIMAL(38,2)
);
INSERT INTO fct_forderungskomponenten VALUES
    ('2026-01-31', 1, 'hauptforderung', 4, '100.25', '0.00'),
    ('2026-01-31', 1, 'inkassoverguetung', 1, '48.75', '0.00'),
    ('2026-01-31', 1, 'mahngebuehren', 2, '0.00', '0.00'),
    ('2026-01-31', 1, 'verzugszinsen', 3, '1.00', '0.00'),
    ('2026-02-04', 1, 'hauptforderung', 4, '0.00', '100.25'),
    ('2026-02-04', 1, 'inkassoverguetung', 1, '0.00', '48.75'),
    ('2026-02-04', 1, 'mahngebuehren', 2, '0.00', '6.00'),
    ('2026-02-04', 1, 'verzugszinsen', 3, '0.00', '1.00'),
    ('2026-02-05', 1, 'hauptforderung', 4, '0.00', '100.25'),
    ('2026-02-05', 1, 'inkassoverguetung', 1, '0.00', '48.75'),
    ('2026-02-05', 1, 'mahngebuehren', 2, '0.00', '6.00'),
    ('2026-02-05', 1, 'verzugszinsen', 3, '0.00', '1.00');

CREATE TABLE fct_zahlungen (
    stichtag DATE,
    zahlung_id BIGINT,
    akte_id BIGINT,
    buchungsdatum DATE,
    betrag_eur DECIMAL(12,2),
    storno_von_zahlung_id BIGINT
);
INSERT INTO fct_zahlungen VALUES
    ('2026-01-31', 1, 102, '2026-01-30', '150.00', NULL),
    ('2026-02-04', 1, 102, '2026-01-30', '150.00', NULL),
    ('2026-02-04', 2, 102, '2026-02-04', '-150.00', 1),
    ('2026-02-05', 1, 102, '2026-01-30', '150.00', NULL),
    ('2026-02-05', 2, 102, '2026-02-04', '-150.00', 1);

CREATE TABLE int_aktensalden (
    akte_id BIGINT,
    stichtag DATE,
    gesamt DECIMAL(38,2),
    getilgt DECIMAL(38,2),
    anzahl_forderungen HUGEINT,
    anzahl_tilgungen HUGEINT
);
INSERT INTO int_aktensalden VALUES
    (102, '2026-01-31', '150.00', '150.00', 1, 3),
    (102, '2026-02-04', '156.00', '0.00', 1, 6);

CREATE TABLE tilgungsrang_verletzungen (
    stichtag DATE,
    forderung_id BIGINT,
    tilgungsart VARCHAR
);
