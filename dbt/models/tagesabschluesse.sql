-- # MANAGED BY ANSIBLE
select
    stichtag::date as stichtag,
    vorgaenger::date as vorgaenger,
    akten,
    forderungen,
    tilgungen,
    gesamt::decimal(18, 2) as gesamt,
    getilgt::decimal(18, 2) as getilgt
from read_json_auto('{{ env_var("INKASSO_ANALYTICS_ROOT") }}/bronze/stichtag=*/manifest.json')
