-- # MANAGED BY ANSIBLE
with akten as (
    select
        d.stichtag,
        a.akte_id,
        a.schuldner_id
    from {{ ref('tagesabschluesse') }} as d
    inner join {{ ref('stg_akten') }} as a on {{ observed('a', 'd.stichtag') }}
)

select
    a.*,
    s.adresse_id,
    coalesce(b.gesamt, 0) as gesamt,
    coalesce(b.getilgt, 0) as getilgt,
    coalesce(b.anzahl_forderungen, 0) as anzahl_forderungen,
    coalesce(b.anzahl_tilgungen, 0) as anzahl_tilgungen,
    coalesce(b.gesamt, 0) - coalesce(b.getilgt, 0) as restbetrag_eur
from akten as a
asof left join {{ ref('int_aktensalden') }} as b on a.akte_id = b.akte_id and a.stichtag >= b.stichtag
left join {{ ref('dim_adresse_scd2') }} as s
    on
        a.schuldner_id = s.schuldner_id and {{ observed('s', 'a.stichtag') }}
        and a.stichtag >= s.gueltig_ab and (s.gueltig_bis is null or a.stichtag <= s.gueltig_bis)
