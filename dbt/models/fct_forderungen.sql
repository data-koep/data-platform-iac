-- # MANAGED BY ANSIBLE
with aktiv as (
    select
        d.stichtag,
        f.akte_id,
        f.forderung_id,
        case when f.forderungsstatus = 'storniert' then 0 else f.inkassoverguetung_eur end
            as inkassoverguetung_eur,
        case when f.forderungsstatus = 'storniert' then 0 else f.mahngebuehren_eur end as mahngebuehren_eur,
        case when f.forderungsstatus = 'storniert' then 0 else f.verzugszinsen_eur end as verzugszinsen_eur,
        case when f.forderungsstatus = 'storniert' then 0 else f.ursprungsbetrag_eur end
            as ursprungsbetrag_eur
    from {{ ref('tagesabschluesse') }} as d
    inner join {{ ref('stg_forderungen') }} as f on {{ observed('f', 'd.stichtag') }}
)

select
    *,
    inkassoverguetung_eur + mahngebuehren_eur + verzugszinsen_eur + ursprungsbetrag_eur as gesamt
from aktiv
