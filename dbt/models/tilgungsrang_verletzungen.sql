-- # MANAGED BY ANSIBLE
-- Zwischen beobachteten Abschlüssen mit unverändertem Brutto und reinen Zugängen
-- muss neu geleistete Tilgung alle vorrangigen offenen Komponenten decken.
with delta as (
    select
        *,
        getilgt - lag(getilgt) over verlauf as zuwachs,
        offen + getilgt - lag(offen + getilgt) over verlauf as bruttoaenderung
    from {{ ref('fct_forderungskomponenten') }}
    window verlauf as (partition by forderung_id, tilgungsart order by stichtag)
)

select
    stichtag,
    forderung_id,
    tilgungsart
from delta
window tag as (partition by stichtag, forderung_id)
qualify
    zuwachs > 0 and tilgungsrang is not null
    and bool_and(zuwachs >= 0 and bruttoaenderung = 0 and tilgungsrang is not null) over tag
    and max(offen) over (
        partition by stichtag, forderung_id order by tilgungsrang
        rows between unbounded preceding and 1 preceding
    ) > 0
