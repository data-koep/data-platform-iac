-- Nur auf einer frischen Testkopie von mini.sql ausführen.
-- Auszug aus dem zweiten synthetischen dbt-Build, Stand 05.02.2026.
-- Akte 102 erhält eine Teilzahlung. Akte 103 erscheint mit einem Nachtrag.
UPDATE fct_akten_stichtag
SET getilgt = 56.00, anzahl_tilgungen = 10, restbetrag_eur = 100.00
WHERE akte_id = 102 AND stichtag = '2026-02-05';
INSERT INTO fct_akten_stichtag VALUES
    ('2026-02-05', 103, 1, 2, 50.00, 50.00, 2, 2, 0.00);

INSERT INTO int_aktensalden VALUES
    (102, '2026-02-05', 156.00, 56.00, 1, 10),
    (103, '2026-02-05', 50.00, 50.00, 2, 2);

INSERT INTO fct_zahlungen VALUES
    ('2026-02-05', 3, 102, '2026-02-05', 56.00, NULL),
    ('2026-02-05', 4, 103, '2026-02-04', 50.00, NULL);

INSERT INTO fct_forderungen VALUES
    ('2026-02-05', 103, 2, 0.00, 0.00, 0.00, 25.00, 25.00),
    ('2026-02-05', 103, 3, 0.00, 0.00, 0.00, 25.00, 25.00);

DELETE FROM fct_forderungskomponenten WHERE stichtag = '2026-02-05';
INSERT INTO fct_forderungskomponenten VALUES
    ('2026-02-05', 1, 'inkassoverguetung', 1, 48.75, 0.00),
    ('2026-02-05', 1, 'mahngebuehren', 2, 6.00, 0.00),
    ('2026-02-05', 1, 'verzugszinsen', 3, 1.00, 0.00),
    ('2026-02-05', 1, 'hauptforderung', 4, 0.25, 100.00),
    ('2026-02-05', 2, 'inkassoverguetung', 1, 0.00, 0.00),
    ('2026-02-05', 2, 'mahngebuehren', 2, 0.00, 0.00),
    ('2026-02-05', 2, 'verzugszinsen', 3, 0.00, 0.00),
    ('2026-02-05', 2, 'hauptforderung', 4, 25.00, 0.00),
    ('2026-02-05', 3, 'inkassoverguetung', 1, 0.00, 0.00),
    ('2026-02-05', 3, 'mahngebuehren', 2, 0.00, 0.00),
    ('2026-02-05', 3, 'verzugszinsen', 3, 0.00, 0.00),
    ('2026-02-05', 3, 'hauptforderung', 4, 25.00, 0.00);
