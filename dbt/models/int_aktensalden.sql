-- # MANAGED BY ANSIBLE
{{ config(materialized='table') }}

with forderungen as (
    select
        akte_id,
        forderung_id,
        stichtag,
        naechste_beobachtung,
        case
            when forderungsstatus = 'storniert' then 0
            else ursprungsbetrag_eur + inkassoverguetung_eur + mahngebuehren_eur + verzugszinsen_eur
        end as gesamt
    from {{ ref('stg_forderungen') }}
),

beitraege as (
    select
        akte_id,
        stichtag,
        naechste_beobachtung,
        gesamt,
        0::decimal(18, 2) as getilgt,
        1 as forderungen,
        0 as tilgungen
    from forderungen
    union all
    select
        f.akte_id,
        greatest(t.stichtag, f.stichtag) as stichtag,
        least(t.naechste_beobachtung, f.naechste_beobachtung) as naechste_beobachtung,
        0 as gesamt,
        t.betrag_eur as getilgt,
        0 as forderungen,
        1 as tilgungen
    from {{ ref('stg_tilgungs_zuordnungen') }} as t
    inner join forderungen
        as f on t.forderung_id = f.forderung_id
    and (t.naechste_beobachtung is null or t.naechste_beobachtung > f.stichtag)
    and (f.naechste_beobachtung is null or t.stichtag < f.naechste_beobachtung)
),

bewegungen as (
    select
        akte_id,
        stichtag,
        gesamt,
        getilgt,
        forderungen,
        tilgungen
    from beitraege
    union all
    select
        akte_id,
        naechste_beobachtung,
        -gesamt as gesamt,
        -getilgt as getilgt,
        -forderungen as forderungen,
        -tilgungen as tilgungen
    from beitraege
    where naechste_beobachtung is not null
),

tagesdelta as (
    select
        akte_id,
        stichtag,
        sum(gesamt) as gesamt,
        sum(getilgt) as getilgt,
        sum(forderungen) as forderungen,
        sum(tilgungen) as tilgungen
    from bewegungen
    group by akte_id, stichtag
    having (sum(gesamt), sum(getilgt), sum(forderungen), sum(tilgungen)) != (0, 0, 0, 0)
)

select
    akte_id,
    stichtag,
    sum(gesamt) over verlauf as gesamt,
    sum(getilgt) over verlauf as getilgt,
    sum(forderungen) over verlauf as anzahl_forderungen,
    sum(tilgungen) over verlauf as anzahl_tilgungen
from tagesdelta
window verlauf as (partition by akte_id order by stichtag rows unbounded preceding)
