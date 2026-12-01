# AGENTS.md – homelab-2-data-iac

Schmales Data-Engineering-Monorepo (Ziel: VM 103 `de-platform`; 5-Bausteine-Kern: `inkasso-pg`, Dagu, DuckDB/Parquet/dbt, minimales Ansible/Tailscale, GitHub CI/Issues).

## Kontext-Zeiger (bei Bedarf lesen)
- **Architektur, Scope-Deckel, Risikoklassen & geparkte Ideen:** Lies [docs/adr/0001-platform-architecture-and-workflow.md](docs/adr/0001-platform-architecture-and-workflow.md) vor Stack-, Infra-, CI- oder Scope-Entscheidungen.
- **Lern- & Harness-Tracking:** Nach jedem abgeschlossenen Issue einen knappen Eintrag in [docs/learning-log.md](docs/learning-log.md) und [docs/harness-log.csv](docs/harness-log.csv) vorschlagen.

## Wahrheitsquellen & Arbeitsweise
- **Aufgaben & `WIP = 1`:** Ausschließlich GitHub Issues & Projects (Ziel-Issues statt Lauf-Protokolle); Historie liegt im `git log`.
- **Sollzustand:** Ausschließlich dieses Repo (`ansible/`, `stacks/`, `dbt/`, `dagu/`, `.github/`). VM 103 wird ausschließlich über den Clean-Git-Ansible-Wrapper aus Git verändert; jede verwaltete Datei trägt `# MANAGED BY ANSIBLE`.
- **DE-Kern & Entscheidungsvorlage:** Datenmodell, dbt-SQL und Fach-Invarianten baut der Mensch standardmäßig selbst (KI liefert Sparring/Review). Wenn der Mensch eine Abkürzung wählt, erstelle vor der ersten Codezeile eine ausführliche **Entscheidungsvorlage** (Grain, Fach-Invarianten, Edge Cases, Alternativen, Testfälle) zur Freigabe.
- **`red`-to-`green` & Determinismus-Grenze:** Zahlen, Salden, Stornos, DSGVO-Regeln und Quality Gates deterministisch in SQL, Python oder Tests prüfen. Ein Issue endet erst nach `red`-to-`green`-Nachweis am realen Zielumfang (nicht nur auf Mini-Fixtures).
- **Kleine PRs & `risk-gate`:** Änderungen laufen über Feature-Branch und PR gegen `main` (~300–500 Zeilen Fachcode). `scripts/ci/risk_gate.py` bestimmt die Risikoklasse pfadbasiert; `HIGH`/`CRITICAL` erfordern Evidenz-Block plus Cross-Model-Review im frischen Chat (`code-review`-Skill) und menschliches Label (`verified:high`/`verified:critical`).

## Sicherheit, Container & Ressourcen
- **Container & DB:** Non-Root, `read_only: true`, `cap_drop: [ALL]`, `no-new-privileges:true`, `mem_limit`, gepinnte Image-Tags (Digest/Patch), keine `0.0.0.0`-Ports (Remote-Zugriff nur über Tailscale). DB-Zugriff nur über Least-Privilege-Rollen.
- **Public Repo & Secrets:** Ausschließlich 100 % synthetische Daten; Secrets liegen nur in lokaler gitignored `.env` (`0600`) oder GitHub Secrets (geschützt durch `.agents/hooks.json`, `scripts/hooks/pre-commit` und CI-Secret-Scans).
- **Workstation-Limit:** Lokal nur Mini-Fixtures (`< 50 MB`); GB-Datenmengen laufen ausschließlich auf VM 103.
- **Abgeleitete Sichten:** Lokale Hilfsansichten wie `floorplan/` bleiben gitignored und gelten nicht als Wahrheitsquelle.
