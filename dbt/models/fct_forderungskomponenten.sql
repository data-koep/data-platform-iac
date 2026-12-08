-- # MANAGED BY ANSIBLE
with zugeordnet as (
    select
        stichtag,
        forderung_id,
        tilgungsart,
        sum(betrag_eur) as getilgt
    from {{ ref('fct_tilgungen') }}
    group by stichtag, forderung_id, tilgungsart
)

select
    f.stichtag,
    f.forderung_id,
    k.tilgungsart,
    k.tilgungsrang,
    coalesce(z.getilgt, 0) as getilgt,
    k.bruttobetrag - coalesce(z.getilgt, 0) as offen
from {{ ref('fct_forderungen') }} as f
cross join
    lateral (
        values
            ('inkassoverguetung', 1, f.inkassoverguetung_eur),
            ('mahngebuehren', 2, f.mahngebuehren_eur),
            ('verzugszinsen', 3, f.verzugszinsen_eur),
            ('hauptforderung', 4, f.ursprungsbetrag_eur),
            ('korrektur', null, 0)
    ) as k (tilgungsart, tilgungsrang, bruttobetrag)
left join zugeordnet as z
    on f.stichtag = z.stichtag and f.forderung_id = z.forderung_id and k.tilgungsart = z.tilgungsart
where k.tilgungsrang is not null or z.getilgt is not null
