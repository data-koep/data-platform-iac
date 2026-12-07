-- # MANAGED BY ANSIBLE
select unnest(content::bigint[]) as schuldner_id
from read_text('{{ env_var("INKASSO_ANALYTICS_ROOT") }}/erased.json')
