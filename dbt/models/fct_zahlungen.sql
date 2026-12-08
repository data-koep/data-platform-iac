-- # MANAGED BY ANSIBLE
select
    d.stichtag,
    z.zahlung_id,
    z.akte_id,
    z.buchungsdatum,
    z.betrag_eur,
    z.storno_von_zahlung_id
from {{ ref('tagesabschluesse') }} as d
inner join {{ ref('stg_zahlungen') }} as z on {{ observed('z', 'd.stichtag') }}
