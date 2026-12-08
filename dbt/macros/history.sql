-- # MANAGED BY ANSIBLE
{% macro versions(table, key) %}
    select *
    from (
        select
            *,
            lead(stichtag) over (
                partition by {{ key }} order by stichtag
            ) as naechste_beobachtung
        from read_parquet(
            '{{ env_var("INKASSO_ANALYTICS_ROOT") }}/bronze/stichtag=*/{{ table }}.parquet',
            hive_partitioning = true
        )
    ) as history
    where not entfernt
{% endmacro %}

{% macro observed(alias, day) %}
    {{ day }} >= {{ alias }}.stichtag
    and ({{ alias }}.naechste_beobachtung is null or {{ day }} < {{ alias }}.naechste_beobachtung)
{% endmacro %}
