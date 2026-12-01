# data-platform-iac

Schmales, reproduzierbares **Data-Engineering-Monorepo** (synthetische deutsche Inkasso-Domäne, `0 €` Cloud-Zusatzkosten) mit Ansible-Deployment auf einer isolierten Proxmox-VM (**VM 103 / `de-platform`**) und mechanisch durchgesetzten Quality Gates.

## 5-Bausteine-Kern
1. **Quelle (VM 103):** Gehärtetes PostgreSQL 18 (`inkasso-pg`, 9-Tabellen-Schema nach § 367 BGB, 30-Jahres-Makro-Simulation für GB-Volumen).
2. **Orchestrierung (VM 103):** Gehärtetes **Dagu** (SHA256-Binary, `systemd` `ProtectSystem=strict`, argumentfreie Job-Wrapper).
3. **Analytics & Transformation:** **DuckDB + ZSTD-partitioniertes Parquet + dbt Core** (Cent-genaue `0,00 €`-Reconciliation, DSGVO Art. 17 SCD2-Tombstoning, Scale-Benchmarks).
4. **Provisioning & Anti-Drift:** Isoliertes Proxmox Day-0-Playbook getrennt vom Clean-Git-Ansible-Deploy (`site.yml`) + **Tailscale** auf VM 103.
5. **Governance & Quality Gates:** GitHub Issues (`WIP = 1`), GitHub Rulesets auf `main`, gepinnte CI-Checks (`ruff`, `mypy --strict`, `yamllint`, `shellcheck`, `pip-audit`, `gitleaks`, `pytest`) und pfadbasiertes **`risk-gate`**.

## Lokal starten & prüfen
```bash
uv sync --locked
ln -sf ../../scripts/hooks/pre-commit .git/hooks/pre-commit
uv run ruff check && uv run ruff format --check
uv run mypy scripts tests
uv run yamllint -c .yamllint.yml .
uv run pytest
```

## Dokumentation
- Architektur- & Workflow-Entscheidungen: [docs/adr/0001-platform-architecture-and-workflow.md](docs/adr/0001-platform-architecture-and-workflow.md)
- Lern- & KI-Harness-Log: [docs/learning-log.md](docs/learning-log.md) & [docs/harness-log.csv](docs/harness-log.csv)
- Agenten-Leitplanken: [AGENTS.md](AGENTS.md)
