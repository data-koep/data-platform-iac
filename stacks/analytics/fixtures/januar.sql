UPDATE inkasso.forderungen SET ursprungsbetrag_eur=100.25, inkassoverguetung_eur=48.75, verzugszinsen_eur=1, mahngebuehren_eur=0;

INSERT INTO inkasso.zahlungen (akte_id,zahlungs_ref,betrag_eur,buchungsdatum,wertstellungsdatum,
    zahlungsweg,verwendungszweck,zahlungsstatus) VALUES (102,'JAN',150,'2026-01-30','2026-01-30',
    'lastschrift','Test','verbucht');

INSERT INTO inkasso.tilgungs_zuordnungen (zahlung_id,forderung_id,tilgungsart,betrag_eur,zugeordnet_am)
    SELECT 1,1,art,betrag,'2026-01-30' FROM (VALUES ('hauptforderung',100.25),('inkassoverguetung',48.75),('verzugszinsen',1)) t(art,betrag);

INSERT INTO inkasso.simulator_laeufe (modus,status,stichtag,seed) VALUES ('bulk_init','completed','2026-01-31',1);
