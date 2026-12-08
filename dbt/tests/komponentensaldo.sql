-- # MANAGED BY ANSIBLE
with komponenten as (
    select
        stichtag,
        forderung_id,
        sum(offen) as offen,
        sum(getilgt) as getilgt
    from {{ ref('fct_forderungskomponenten') }}
    group by stichtag, forderung_id
),

zahlungen as (
    select
        stichtag,
        forderung_id,
        sum(betrag_eur) as getilgt
    from {{ ref('fct_tilgungen') }}
    group by stichtag, forderung_id
)

select
    f.stichtag,
    f.forderung_id
from {{ ref('fct_forderungen') }} as f
left join komponenten as k on f.stichtag = k.stichtag and f.forderung_id = k.forderung_id
left join zahlungen as z on f.stichtag = z.stichtag and f.forderung_id = z.forderung_id
where
    k.getilgt is distinct from coalesce(z.getilgt, 0)
    or k.offen is distinct from f.gesamt - coalesce(z.getilgt, 0)
