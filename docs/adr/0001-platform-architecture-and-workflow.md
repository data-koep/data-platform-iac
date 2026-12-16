# 0001 – Plattform-Architektur, Quality Gates & Arbeitsweise

Dieses Monorepo baut eine schlanke, reproduzierbare **Data-Engineering-Referenzplattform** (synthetische deutsche Inkasso-Domäne, `0 €` Zusatzkosten) auf einer isolierten Proxmox-VM (**VM 103 / `de-platform`**) auf und verbindet sie mit einem **empirischen, mechanisch abgesicherten KI-Harness**. Das Repo wird **Public auf GitHub Free** gehostet, um kostenlose Branch Rulesets auf `main` und Portfolio-Reife zu nutzen.

## Kern-Entscheidungen

### 1. Harter Scope-Deckel (max. 5 Kern-Bausteine)
1. **Quelle (VM 103):** Dedizierter gehärteter PostgreSQL-18-Container (`inkasso-pg`) mit dem aus `homelab-iac` gezielt bereinigt portierten 9-Tabellen-Inkasso-Schema (§ 367 BGB, SCD2-fähige Adresshistorie, SEPA-Rücklastschriften & Stornos), erweitert um eine **deterministische 30-Jahres-Makro-Simulation (`1996–2026`)** inkl. historischer Krisen/Schocks und Bulk-Load für echte GB-Volumen (`2–10 GB` / Multi-Millionen-Zeilen).
2. **Orchestrierung (VM 103):** **Dagu** – Übernahme der gehärteten Sicherheitsarchitektur aus `homelab-iac` (SHA256-gepinntes Binary, `systemd` mit `ProtectSystem=strict`, eigener System-User ohne `docker`-Gruppe, argumentfreie Sudoers-Allowlist für Job-Wrapper), jedoch vollständig ohne Control-VM-/Plane-Altlasten.
3. **Analytics & Transformation (Local-First auf VM 103):** **DuckDB + ZSTD-partitioniertes Parquet (nach Stichtag) + dbt Core** mit Cent-genauer OLTP↔Gold-Reconciliation (`0,00 €`), DSGVO Art. 17 Tombstoning in SCD2 und Out-of-Core-Scale-Benchmarks.
4. **Provisioning, Anti-Drift & Remote-Zugriff:** Minimales **Ansible direkt von der Workstation (`192.168.0.59`)** – ein isoliertes **Day-0-Playbook (`ansible/playbooks/00-proxmox-vm103.yml`)** für Proxmox (VM 101 & VM 102 stoppen + `Autostart: Nein`, VM 103 aus Template `9000` anlegen) strikt getrennt vom regulären VM-103-Stack-Deploy (`site.yml`). **Tailscale** läuft direkt auf VM 103. Der Deploy-Wrapper (`scripts/run-playbook.sh`) erzwingt **„Merge first, Deploy second“**: sauberen `git status`, für echtes Apply zwingend `Branch == main` und `HEAD == origin/main` (kein Bypass-Flag; Feature-Branches nur `--check --diff`), `--check --diff` vor Apply sowie einen automatischen Proxmox-Snapshot (`pre_deploy_<ts>_<sha>`) vor jedem VM-103-Apply (mit Warnung ab > 3 `pre_deploy`-Snapshots); jede verwaltete Datei trägt `# MANAGED BY ANSIBLE`.
5. **Planung & Enforcement (0 Eigenbau):** **GitHub Issues** (Ziel-Issues statt Lauf-Protokolle), **GitHub Projects (`WIP = 1`)**, **GitHub Rulesets** auf `main` und **GitHub Actions CI**.

### 2. Hardware- & Speicherbudget (verifizierter Proxmox-Stand)
- Proxmox-Host (`192.168.0.50`, `i3-6100T`, `15 GiB` RAM, `local-lvm` `69,3 GiB` frei): VM 101 & VM 102 bleiben unangetastet ausgeschaltet (`Autostart: Nein`).
- **VM 103:** `4 vCPU`, `12 GiB RAM`, **`55 GiB` Disk auf `local-lvm`** (`~45 GiB` Nutzplatz, `~14 GiB` Thin-Pool-Reserve für Proxmox-Snapshots).
- **Workstation-Limit (`7,3 GiB` frei):** Lokal liegen ausschließlich kleine Test-Fixtures (`< 50 MB`); GB-Datenmengen entstehen ausschließlich auf VM 103.

### 3. Quality Gates & Risikoklassen
Leitprinzip: **Probabilistic Generation → Independent Verification → Deterministic Enforcement.**

| Risikoklasse | Auslösende Pfade (automatisch durch `scripts/ci/risk_gate.py`) | Erforderliche Gates |
|---|---|---|
| **`LOW`** | Reine Doku (`docs/`, `*.md` außer `AGENTS.md`) | CI (`pre-commit` + GitHub Actions) |
| **`STANDARD`** | Regulärer Python-Code, Tests, Hilfsskripte | CI + PR-Review |
| **`HIGH`** | `dbt/`, `stacks/*/sql/`, `compose*.yml`, `ansible/roles/`, `pyproject.toml` | CI + Pre-Merge-Evidenz (`--check --diff` / Mini-Fixtures) + **Cross-Model-Review** (`ai-review.yml` / frischer Chat) + 1-Klick-Label `verified:high` |
| **`CRITICAL`** | `.github/`, `scripts/hooks/`, `scripts/ci/`, `scripts/run-playbook.sh`, `.agents/`, `AGENTS.md`, `00-proxmox*`, Hook-/Policy-Tests | Wie `HIGH` + Negativtest des betroffenen Guards + 1-Klick-Label `verified:critical` |

- **Stufenweiser Ausbau:** Stufe 0 (sofort: `uv.lock`, SHA-gepinnte Actions, `secret_patterns.py` + `gitleaks`, `ruff` streng + Format, `mypy`, `yamllint`, `shellcheck`, `pip-audit`, `pytest` inkl. Hook- & Policy-Negativtests, `risk-gate` mit Auto-Reset der `verified:*`-Labels bei neuen Commits) → Stufe 1 (mit `ansible/`/`stacks/`: `ansible-lint`, `--syntax-check`, `docker compose config`, Container-Hardening-Pytest) → Stufe 2 (mit `dbt/`/SQL: `sqlfluff`, `dbt parse`, `dbt test`, optional `Hypothesis`).
- **Kein stilles Abschwächen:** Unbegründete `# noqa`, `# type: ignore` oder `@pytest.mark.skip` blockieren die Policy-Suite.

### 4. Arbeitsteilung & Empirisches Lernen
- **DE-Kern:** Datenmodell, dbt-SQL und Fach-Invarianten baut der Mensch standardmäßig selbst (KI = Sparring/Review). Bei bewussten Abkürzungen liefert die KI zwingend vorab eine **ausführliche Entscheidungsvorlage** (Grain, Invarianten, Edge Cases, Alternativen, Testfälle) zur Freigabe.
- **Learning Log:** Knappe Gotcha-/Konsequenz-Reflexionen nach abgeschlossenem Issue (Stufe 2) oder echter Harness-Änderung in [docs/learning-log.md](../learning-log.md); maschinelle Metriken kommen on-demand aus `git log` bzw. `.git/review-costs.jsonl` statt aus einer manuell gepflegten CSV. Ein reproduzierbarer Mini-Benchmark (`evals/`) wird erst angelegt, sobald 3–5 echte DE-Bausteine stehen.

## Considered Options (bewusst verworfen)
- **Zwei getrennte Repos (Infra vs. DE):** Zu hoher Sync-/CI-Overhead für 1 Person; Berechtigungstrennung geschieht über lokale Credentials (`0600` `.env`, kein GitHub-Write-Token für den Agenten) und Pfad-Risikoklassen statt Repo-Splits.
- **Steuer-VM 102 behalten / Plane-Tickets migrieren:** Bindet unnötig an Altlasten aus `homelab-iac`; Ansible läuft direkt von der Workstation.
- **Dagu-Drift-Check-DAG auf VM 103:** Würde Host-SSH/Sudo aus dem gehärteten Orchestrator-Container zurück auf VM 103 erfordern und Container-Isolation brechen.
- **Schwere Enterprise-Zusatztools (OPA/Conftest, SonarQube, Molecule, Great Expectations, mutmut, eigener Review-Bot):** Redundant zu Python-Policy-Tests, dbt-Tests, GitHub Rulesets und manuellem Cross-Model-Review im frischen Antigravity-Chat.
- **Dauerhafte Dashboard-/RAG-„Showbühnen“:** Hohes Scope-Creep-Risiko; werden strikt als zeitlich begrenzte Spikes nach Abschluss des 5-Bausteine-Kerns geparkt.

## Offene Hypothese & Geparkte Zukunftsideen (erst nach produktivem Kern)
- **Stufe-3-Spike (offene Hypothese):** Apache Iceberg (lokaler Catalog vs. GCS Always-Free US-Region + BigQuery Always-Free mit hartem `maximum_bytes_billed`, `0 €`-Grenze) → Entscheidung als `ADR 0002`.
- **Geparkte `inbox`-Issues (nicht Teil des 5-Bausteine-Kerns):**
  1. CDC-Streaming (`wal_level=logical`) statt HWM-Polling.
  2. Schmale FastAPI Double-Entry-Ledger-Schreibschicht vor `inkasso-pg`.
  3. What-if-Szenario-/Kohorten-Simulation & ML-/Survival-Forecasting auf der 30-Jahres-Historie.
  4. Timeboxed Dashboard-Evaluations-Spike (Streamlit vs. Plotly Dash / Evidence – max. 1 Gewinner).
  5. Timeboxed Talk-to-your-Data / RAG-Spike hinter harter Read-Only-SQL-Determinismus-Grenze.

## Consequences
- **Public-Repo-Hygiene:** Alle Daten bleiben zu 100 % synthetisch; Secrets liegen ausschließlich in gitignored `.env` (`0600`) und im Passwortmanager (niemals auch nur verschlüsselt im Repo).
- **Aktives Mensch-Gate bei `HIGH`/`CRITICAL`:** Neue Commits entfernen `verified:high`/`verified:critical` automatisch, sodass kein veraltetes Review durchrutscht.
- **2-stufiger Issue-Abschluss („Merge first, Deploy second“):** Bei VM-103-Änderungen schließt der PR das Issue nicht automatisch (`Refs #<n>`). Erst nach PR-Merge, produktivem `main`-Apply via `scripts/run-playbook.sh` und grünem `red`-to-`green`-Check am realen Zielumfang auf VM 103 wird das Issue geschlossen.
