-- # MANAGED BY ANSIBLE
with dateien as (
    select
        regexp_extract(file, 'stichtag=([0-9-]+)', 1)::date as stichtag,
        parse_filename(file) as dateiname
    from glob('{{ env_var("INKASSO_ANALYTICS_ROOT") }}/bronze/stichtag=*/*')
)

select stichtag
from dateien
group by stichtag
having
    list_sort(list(dateiname)) != [
        'akten.parquet', 'forderungen.parquet', 'mahnstufen_verlauf.parquet', 'mandanten.parquet',
        'manifest.json', 'schuldner.parquet', 'schuldner_adressen.parquet', 'simulator_laeufe.parquet',
        'tilgungs_zuordnungen.parquet', 'zahlungen.parquet', 'zahlungsplaene.parquet'
    ]
union all
select stichtag
from {{ ref('tagesabschluesse') }}
qualify vorgaenger is distinct from lag(stichtag) over (order by stichtag)
