-- # MANAGED BY ANSIBLE
select forderung_id from {{ ref('tilgungsrang_verletzungen') }}
