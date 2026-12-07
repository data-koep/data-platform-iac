UPDATE inkasso.forderungen SET mahngebuehren_eur=6;

INSERT INTO inkasso.zahlungen (akte_id,zahlungs_ref,betrag_eur,buchungsdatum,wertstellungsdatum,
    zahlungsweg,verwendungszweck,zahlungsstatus,storno_von_zahlung_id) VALUES (102,'FEB',-150,'2026-02-04','2026-02-04',
    'lastschrift','Test','ruecklastschrift',1);

INSERT INTO inkasso.tilgungs_zuordnungen (zahlung_id,forderung_id,tilgungsart,betrag_eur,zugeordnet_am)
    SELECT 2,forderung_id,tilgungsart,-betrag_eur,'2026-02-04' FROM inkasso.tilgungs_zuordnungen;

UPDATE inkasso.schuldner_adressen SET gueltig_bis='2026-02-03',ist_aktuell=false;

INSERT INTO inkasso.schuldner_adressen (schuldner_id,strasse,hausnummer,plz,ort,gueltig_ab)
    VALUES (1,'Neuer Weg','2','10115','Berlin','2026-02-04');

INSERT INTO inkasso.simulator_laeufe (modus,status,stichtag,seed) VALUES ('tick','completed','2026-02-04',1);
