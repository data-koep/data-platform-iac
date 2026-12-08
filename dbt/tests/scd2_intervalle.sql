-- # MANAGED BY ANSIBLE
select
    a.adresse_id,
    b.adresse_id as ueberlappende_adresse
from {{ ref('dim_adresse_scd2') }} as a
inner join {{ ref('dim_adresse_scd2') }} as b
    on
        a.schuldner_id = b.schuldner_id and a.adresse_id < b.adresse_id
        and (a.naechste_beobachtung is null or a.naechste_beobachtung > b.stichtag)
        and (b.naechste_beobachtung is null or a.stichtag < b.naechste_beobachtung)
        and (a.gueltig_bis is null or a.gueltig_bis >= b.gueltig_ab)
        and (b.gueltig_bis is null or a.gueltig_ab <= b.gueltig_bis)
