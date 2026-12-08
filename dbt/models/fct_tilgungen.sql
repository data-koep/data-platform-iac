-- # MANAGED BY ANSIBLE
select
    d.stichtag,
    t.zuordnung_id,
    t.zahlung_id,
    t.forderung_id,
    t.tilgungsart,
    t.betrag_eur
from {{ ref('tagesabschluesse') }} as d
inner join {{ ref('stg_tilgungs_zuordnungen') }} as t on {{ observed('t', 'd.stichtag') }}
