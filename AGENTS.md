# AGENTS.md – homelab-2-data-iac

Schmales Data-Engineering-Monorepo (Ziel: VM 103 `de-platform`; 5-Bausteine-Kern: `inkasso-pg`, Dagu, DuckDB/Parquet/dbt, minimales Ansible/Tailscale, GitHub CI/Issues).

## Kontext-Zeiger (bei Bedarf lesen)
- **Architektur, Scope-Deckel, Risikoklassen & geparkte Ideen:** Lies [docs/adr/0001-platform-architecture-and-workflow.md](docs/adr/0001-platform-architecture-and-workflow.md) vor Stack-, Infra-, CI- oder Scope-Entscheidungen.
- **Lern- & Harness-Tracking:** Nach jedem abgeschlossenen Issue sowie bei jeder gezielten Harness-/CI-Änderung (`AGENTS.md`, `.github/workflows/`, `scripts/ci/`, `scripts/hooks/`, `scripts/run-playbook.sh`) einen knappen Eintrag in [docs/learning-log.md](docs/learning-log.md) und [docs/harness-log.csv](docs/harness-log.csv) vorschlagen.

## Wahrheitsquellen & Arbeitsweise
- **Aufgaben & `WIP = 1`:** Ausschließlich GitHub Issues & Projects (Ziel-Issues statt Lauf-Protokolle); Historie liegt im `git log`.
- **Sollzustand & „Merge first, Deploy second“:** Ausschließlich dieses Repo (`ansible/`, `stacks/`, `dbt/`, `dagu/`, `.github/`). VM 103 wird ausschließlich über `scripts/run-playbook.sh` aus Git verändert; jede verwaltete Datei trägt `# MANAGED BY ANSIBLE`. Auf Feature-Branches sind ausschließlich Dry-Runs (`--check --diff`) zulässig; echtes Apply auf VM 103 erfolgt strikt erst nach PR-Merge vom synchronen `main`-Branch (`HEAD == origin/main`) inkl. automatischem Proxmox-Snapshot (`pre_deploy_*`).
- **DE-Kern & Entscheidungsvorlage:** Datenmodell, dbt-SQL und Fach-Invarianten baut der Mensch standardmäßig selbst (KI liefert Sparring/Review). Wenn der Mensch eine Abkürzung wählt, erstelle vor der ersten Codezeile eine ausführliche **Entscheidungsvorlage** (Grain, Fach-Invarianten, Edge Cases, Alternativen, Testfälle) zur Freigabe.
- **2-stufiges `red`-to-`green` & Determinismus-Grenze:** Zahlen, Salden, Stornos, DSGVO-Regeln und Quality Gates deterministisch in SQL, Python oder Tests prüfen. Stufe 1 (PR-Merge): CI, Mini-Fixtures, Cross-Model-Review und Ansible `--check --diff` (PR nutzt `Refs #<n>` statt `Closes #<n>` bei VM-103-Änderungen). Stufe 2 (Issue-Abschluss): Erst nach Merge, produktivem `main`-Apply und grünem Live-Nachweis am realen Zielumfang auf VM 103 wird das Issue geschlossen.
- **Kleine PRs & `risk-gate`:** Änderungen laufen über Feature-Branch und PR gegen `main` (~300–500 Zeilen Fachcode). `scripts/ci/risk_gate.py` bestimmt die Risikoklasse pfadbasiert; `HIGH`/`CRITICAL` erfordern Evidenz-Block plus Cross-Model-Review (lokal via `scripts/local_review.py`, Bot-Review oder frischer `code-review`-Chat) und menschliches Label (`verified:high`/`verified:critical`).

## Sicherheit, Container & Ressourcen
- **Container & DB:** Non-Root, `read_only: true`, `cap_drop: [ALL]`, `no-new-privileges:true`, `mem_limit`, gepinnte Image-Tags (Digest/Patch), keine `0.0.0.0`-Ports (Remote-Zugriff nur über Tailscale). DB-Zugriff nur über Least-Privilege-Rollen.
- **Public Repo & Secrets:** Ausschließlich 100 % synthetische Daten; Secrets liegen nur in lokaler gitignored `.env` (`0600`) oder GitHub Secrets (geschützt durch `.agents/hooks.json`, `scripts/hooks/pre-commit` und CI-Secret-Scans).
- **Workstation-Limit:** Lokal nur Mini-Fixtures (`< 50 MB`); GB-Datenmengen laufen ausschließlich auf VM 103.
- **Abgeleitete Sichten:** Lokale Hilfsansichten wie `floorplan/` bleiben gitignored und gelten nicht als Wahrheitsquelle.

## Code Review Rules
- **Architektur & Einfachheit:** Hinterfrage Annahmen und Architekturentscheidungen gegen [docs/adr/0001-platform-architecture-and-workflow.md](docs/adr/0001-platform-architecture-and-workflow.md). Markiere Overengineering, unnötige Abstraktionen und Eigenentwicklungen dort, wo etablierte Bordmittel (PostgreSQL, DuckDB, dbt, Ansible, GitHub Actions) ausreichen.
- **Data-Engineering-Risiken:** Prüfe gezielt auf Idempotenz, Datenintegrität/Reconciliation, inkrementelle Verarbeitung, Schema-Evolution, Fehlerbehandlung und operative Komplexität.
- **Test-Abdeckung:** Benenne konkrete ungetestete Fehlerpfade, fehlende Negativtests für Guards oder Lücken im `red`-to-`green`-Nachweis. Reproduzierbare Blocker-/Risiko-Findings erhalten vor dem Fix zuerst einen minimalen Regression-Test.
- **Evidenz & Trennschärfe:** Belege jedes Finding mit Datei und Zeile und trenne strikt in **Blocker** (nachgewiesener Fehler/Sicherheitslücke), **Risiko** (wahrscheinlicher Betriebs-/Datenbug) und **Hinweis** (subjektive Präferenz). Überspringe reine Linter-/Formatierungsfragen und melde „keine Findings“, wenn nichts Substantielles vorliegt.
