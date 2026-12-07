-- # MANAGED BY ANSIBLE
select
    a.adresse_id,
    a.schuldner_id,
    a.gueltig_ab,
    a.gueltig_bis,
    a.stichtag,
    a.naechste_beobachtung,
    case when e.schuldner_id is null then a.strasse end as strasse,
    case when e.schuldner_id is null then a.hausnummer end as hausnummer,
    case when e.schuldner_id is null then a.plz end as plz,
    case when e.schuldner_id is null then a.ort end as ort
from {{ ref('stg_schuldner_adressen') }} as a
left join {{ ref('geloeschte_schuldner') }} as e on a.schuldner_id = e.schuldner_id
