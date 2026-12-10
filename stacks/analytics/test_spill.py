"""Ein zweiter dbt-Cursor muss auch bei aktivem Disk-Spill geöffnet werden können."""

from importlib import import_module
from pathlib import Path

import yaml
from jinja2 import Template


def test_cursor_after_spill(tmp_path: Path) -> None:
    settings = {
        "INKASSO_ANALYTICS_ROOT": str(tmp_path),
        "INKASSO_DUCKDB_MEMORY_LIMIT": "8MB",
    }
    template = Template(Path("dbt/profiles.yml").read_text())
    profile = yaml.safe_load(template.render(env_var=settings.get))["inkasso"]["outputs"]["local"]
    profile.pop("type")
    profile.pop("threads")  # dbt-Profilparameter, kein Adapter-Credential
    credentials = import_module("dbt.adapters.duckdb.credentials").DuckDBCredentials(**profile)
    env = import_module("dbt.adapters.duckdb.environments.local").LocalEnvironment(credentials)
    first = env.handle()
    try:
        # Eine temporäre Tabelle hält reale Spill-Dateien bis zum zweiten Cursor offen.
        first.cursor().execute(
            "CREATE TEMP TABLE spill_fixture AS SELECT md5(i::varchar) AS v FROM range(350000) t(i)"
        )
        assert any(p.stat().st_size for p in (tmp_path / "spill").iterdir())
        second = env.handle()
        try:
            assert second.cursor().execute("SELECT 1").fetchone() == (1,)
        finally:
            second.close()
    finally:
        first.close()
