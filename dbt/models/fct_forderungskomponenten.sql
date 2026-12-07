-- # MANAGED BY ANSIBLE
select
    stichtag,
    forderung_id,
    tilgungsart,
    case tilgungsart
        when 'inkassoverguetung' then 1
        when 'mahngebuehren' then 2
        when 'verzugszinsen' then 3
        when 'hauptforderung' then 4
    end as tilgungsrang,
    sum(betrag_eur) as getilgt
from {{ ref('fct_tilgungen') }}
group by stichtag, forderung_id, tilgungsart
