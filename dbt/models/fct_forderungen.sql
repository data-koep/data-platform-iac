-- # MANAGED BY ANSIBLE
select
    d.stichtag,
    f.akte_id,
    f.forderung_id,
    f.inkassoverguetung_eur,
    f.mahngebuehren_eur,
    f.verzugszinsen_eur,
    f.ursprungsbetrag_eur,
    case
        when f.forderungsstatus = 'storniert' then 0
        else f.ursprungsbetrag_eur + f.inkassoverguetung_eur + f.mahngebuehren_eur + f.verzugszinsen_eur
    end as gesamt
from {{ ref('tagesabschluesse') }} as d
inner join {{ ref('stg_forderungen') }} as f on {{ observed('f', 'd.stichtag') }}
