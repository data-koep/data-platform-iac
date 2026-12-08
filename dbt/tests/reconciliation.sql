-- # MANAGED BY ANSIBLE
with gold as (
    select
        stichtag,
        count(*) as akten,
        sum(anzahl_forderungen) as forderungen,
        sum(anzahl_tilgungen) as tilgungen,
        sum(gesamt) as gesamt,
        sum(getilgt) as getilgt
    from {{ ref('fct_akten_stichtag') }}
    group by stichtag
),

bronze as (
    select
        d.stichtag,
        (select count(*) from {{ ref('stg_akten') }} as a where {{ observed('a', 'd.stichtag') }}) as akten,
        (
            select count(*) from {{ ref('fct_forderungen') }} as f
            where f.stichtag = d.stichtag
        ) as forderungen,
        (
            select sum(f.gesamt) from {{ ref('fct_forderungen') }} as f
            where f.stichtag = d.stichtag
        ) as gesamt,
        (
            select count(*) from {{ ref('fct_tilgungen') }} as t
            where t.stichtag = d.stichtag
        ) as tilgungen,
        (
            select sum(t.betrag_eur) from {{ ref('fct_tilgungen') }} as t
            where t.stichtag = d.stichtag)
            as getilgt
    from {{ ref('tagesabschluesse') }} as d
)

select d.stichtag
from {{ ref('tagesabschluesse') }} as d
left join bronze as b on d.stichtag = b.stichtag
left join gold as g on d.stichtag = g.stichtag
where
    {% for metric in ['akten','forderungen','tilgungen','gesamt','getilgt'] %}
        d.{{ metric }} is distinct from coalesce(b.{{ metric }}, 0)
        or d.{{ metric }} is distinct from coalesce(g.{{ metric }}, 0)
        {% if not loop.last %} or {% endif %}
    {% endfor %}
