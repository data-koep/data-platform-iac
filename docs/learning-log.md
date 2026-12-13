# Learning Log – Data Platform & KI-Harness

Kurze Meilenstein-Reflexionen (5–8 Zeilen pro abgeschlossenem Issue oder gezielter Harness-Änderung). Maschinenlesbare Kennzahlen stehen ergänzend in [harness-log.csv](./harness-log.csv).

## Format
- **Datum / Issue / Risikoklasse**
- **Data-Engineering- / Plattform-Erkenntnis:** Was hat funktioniert, wo lag der Fallstrick?
- **KI-Harness-Beobachtung:** Welche Regel, welcher Hook oder welches Gate hat geholfen bzw. gestört?
- **Nächste Hypothese (max. 1 Änderung gleichzeitig):** Was testen wir als Nächstes?

---

## 2026-12-01 – Bootstrap / Architektur-Klärung (`ADR 0001`, `CRITICAL`)
- **Plattform-Erkenntnis:** Ein Live-Check auf Proxmox (`local-lvm`: `69,3 GiB` frei) und der Workstation (`7,3 GiB` frei) hat sofort zwei stille Risiken aufgedeckt: Thin-Pool-Headroom begrenzt VM 103 sinnvoll auf `55 GiB`, und GB-Testdaten dürfen nie lokal auf der Workstation erzeugt werden. Zudem erwiesen sich die 9-Tabellen-Inkasso-Domäne (§ 367 BGB) und die gehärtete Dagu-`systemd`-Architektur aus `homelab-iac` als erhaltenswerter Kern, während VM 102 und ein Dagu-Drift-DAG wegfallen.
- **KI-Harness-Beobachtung:** Ohne mechanische Durchsetzung verkommen Risikoklassen und Cross-Model-Reviews zu unverbindlichen Wunschlisten. Die Kombination aus pfadbasiertem CI-`risk-gate`, GitHub Rulesets auf `main` und 1-Klick-Labels (`verified:high`/`verified:critical`) mit Auto-Reset bei neuem Commit erzwingt das Review-Gate technisch ohne eigenen Bot-Server.
- **Nächste Hypothese:** Stufe-0-Qualitätsfundament (`uv.lock`, strenge Linter, Hook-/Policy-Negativtests, `risk-gate`) komplett lokal grün verifizieren und durch echte Live-Negativtests gegen das GitHub Ruleset absichern.

## 2026-12-01 – Issue #1 / PR #12 & PR #13: Stufe-0-CI, Ruleset & Automatisches PR-Review (`CRITICAL`)
- **Plattform- & Security-Erkenntnis:** Negativtests zahlen sich ab Tag 1 aus – [test_agent_hooks.py](../tests/test_agent_hooks.py) deckte sofort auf, dass Passwörter mit `!` im alten `secret_patterns.py` durchrutschten; der Live-Push-Negativtest deckte ein anfangs nicht aktives Ruleset auf und bestätigte danach serverseitig `GH013`. Zudem zeigte das SHA-256-GitHub-Repo (`git init --object-format=sha256`), dass alle gepinnten CI-Actions (`checkout`, `setup-uv`, `gitleaks`) damit sauber laufen.
- **KI-Harness-Beobachtung:** Ohne Workflow-Split liefen `Quality Checks` und `Gitleaks` bei jedem PR-Edit/Label-Klick unnötig neu. Der Split (`ci.yml` vs. `risk-gate.yml`) reduzierte das Re-Check-Gate auf ~10 Sekunden. Der automatische Gemini-PR-Reviewer (`ai-review.yml`) fand auf seinem ersten Lauf direkt ein echtes `HIGH`-Design-Finding (`ODER` statt `UND` in `risk_gate.py`), lieferte aber auch ein Cutoff-False-Positive (`gemini-4-hydrogen` angeblich 404) und stieß im AI-Studio-Free-Tier auf `503`-Spitzen bzw. `429` bei `gemini-4-argon` – beides löst die Free-Tier-Fallback-Kette + Gate-6-Prüfung sauber.
- **Nächste Hypothese:** Mit dem Workflow-Split, `pr_link.py` (inkl. automatischem Learning-Log-Häkchen) und Free-Tier-Fallbacks bleibt der PR-Aufwand bei Issue #2 (Proxmox Day-0 & VM 103) unter 30 Sekunden pro `HIGH`/`CRITICAL`-Freigabe.

## 2026-12-01 – Issue #2 / PR #16: Proxmox Day-0 (VM 103), VM-Basis, Tailscale & CI-Stufe 1 (`CRITICAL`)
- **Plattform- & IaC-Erkenntnis:** Der reale Erstlauf auf der frischen Ubuntu-`resolute`-VM 103 deckte zwei klassische Check-Mode-/Idempotenz-Fallen auf: (1) Handler (`Restart docker` / `Restart fail2ban`) liefen im Pre-Flight-`--check` vor Erstinstallation der Pakete auf Fehler und brauchten explizite `ansible_check_mode`-Guards; (2) `ansible.builtin.get_url` meldete beim Tailscale-GPG-Key hinter CloudFront ohne `Last-Modified` im `--check`-Modus fälschlich `changed=1`. Durch SHA-256-Pinning beider GPG-Keys (Docker + Tailscale) sind sowohl Supply-Chain-Integrität als auch strikte Idempotenz (`ok=39, changed=0`) garantiert.
- **KI-Harness-Beobachtung:** Das `production`-Profil von `ansible-lint` fing sofort 16 `name[template]`-Abweichungen ab und erzwang konsistente `.yamllint.yml`-Regeln. Der verpflichtende Pre-Flight-`--check --diff` im Clean-Git-Wrapper [run-playbook.sh](../scripts/run-playbook.sh) machte den Handler-Guard-Bug noch vor dem ersten echten Apply sichtbar.
- **Nächste Hypothese:** Auf der frisch gesicherten VM-103-Basis (`s01_vm103_base`, `49 GiB` frei) greift die bereits in `test_repo_policies.py` aktive Container-Hardening-Policy zusammen mit `docker compose config` ab dem ersten Daten-Stack (`inkasso-pg`) ohne Nacharbeit.

## 2026-12-05 – PR #18: Main-Only Deploy-Guard, Auto-Snapshot & 2-Stufen-Workflow (`CRITICAL`)
- **Plattform- & Betriebs-Erkenntnis:** Um Drift und versehentliche Feature-Branch-Deploys auf VM 103 auszuschließen, erzwingt [run-playbook.sh](../scripts/run-playbook.sh) jetzt strikt „Merge first, Deploy second“: Feature-Branches dürfen nur `--check --diff` ausführen; echtes Apply erfordert `HEAD == origin/main` auf sauberem `main` und zieht davor automatisch einen Proxmox-Snapshot (`pre_deploy_*`).
- **KI-Harness-Beobachtung:** Die Kombination aus technischem Guard im Wrapper und Negativtests in `test_repo_policies.py` eliminiert eine wiederkehrende menschliche Stolperfalle (Branch-Verwechslung vor Deploy) vollständig. Gleichzeitig fiel auf, dass das Learning-Log bei eigenständigen Harness-PRs ohne `Closes #<n>` leicht untergeht.
- **Nächste Hypothese:** Der erste echte Daten-Stack (`inkasso-pg`, Teil 1/2 zu Issue #3) lässt sich mit dem neuen 2-Stufen-Workflow (PR-Merge + anschließendes `main`-Apply mit Auto-Snapshot) störungsfrei auf VM 103 ausrollen.

## 2026-12-06 – Issue #3 (Teil 1/2) / PR #17: Gehärtetes `inkasso-pg`, 9-Tabellen-Schema & PG18-CI-Gate (`HIGH`)
- **Plattform- & DE-Erkenntnis:** Das bereinigte 9-Tabellen-Inkasso-Schema (inkl. Least-Privilege-Rollen `inkasso_app` / `inkasso_etl_ro`, entzogenem `PUBLIC`-Zugriff, UID/GID `70:70` und `read_only: true`) lief sowohl gegen den echten PostgreSQL-18-Service in `ci.yml` als auch im produktiven `main`-Deploy auf VM 103 (`pre_deploy_20261206_002703_73caa58`, `ok=53 changed=0`) sauber durch.
- **KI-Harness-Beobachtung:** Cross-Model-Review deckte zwei reale Ansible-`--check`-Mode-Kantenfälle auf (`chdir` auf noch nicht angelegtem Stack-Verzeichnis sowie symbolischer vs. numerischer UID/GID `70` für `PGDATA`). Das PG18-CI-Gate verifizierte Schema, Rollen und Constraints deterministisch vor dem Merge.
- **Nächste Hypothese:** Teil 2/2 zu Issue #3 (30-Jahres-Makro-Simulator mit 3,5–5 GiB Zielvolumen) lässt sich sauber gegen das laufende `inkasso-pg` auf VM 103 fahren und schließt Issue #3 ab.

## 2026-12-06 – PR #19: Teil-Review-Schutz, Diff-Limit & `Refs`-Standard in `pr_link.py` (`CRITICAL`)
- **Plattform- & CI-Erkenntnis:** Bei größeren PRs schnitt `ai_review.py` den Diff stillschweigend ab und setzte trotzdem den normalen Review-Marker; zudem erzeugte `pr_link.py` zu leicht `Closes #<n>` bei VM-103-Änderungen. Jetzt markiert `ai_review.py` gekürzte Reviews explizit als `partial` (fail-closed bei zu großem Diff), nutzt NUL-separiertes `git diff --no-relative --no-renames -z` mit `:(top,literal)`-Pathspecs und `pr_link.py` nutzt standardmäßig `Refs #<n>`.
- **KI-Harness-Beobachtung:** Mehrstufiges Cross-Model-Review fand 6 echte Edge-Case-Bugs (u. a. Marker-Prüfung nur auf erster Zeile, `--files`-Bypass, Pfad-Decoding bei Sonderzeichen). Da `risk_gate.py` das Learning-Log bislang nur bei `Closes #<n>` erinnerte, wurde der Log-Eintrag bei PR #18 und PR #19 übersprungen — das schärfen wir jetzt direkt im Gate und in `AGENTS.md`.
- **Nächste Hypothese:** Durch den automatischen `risk_gate.py`-Hinweis auch bei Harness-/CI-Änderungen (ohne `Closes #<n>`) bleibt `docs/harness-log.csv` ab sofort lückenlos aktuell.

## 2026-12-06 – Issue #3 (Abschluss, Teil 2/2) / PR #24: 30-Jahres-Makro-Simulator, SQL-Pushdown-DQ & Live-GB-Lauf (`HIGH`)
- **Data-Engineering- & Plattform-Erkenntnis:** Der 2-stufige Pilot-Ansatz (`pilot10`: `447 MiB` / `3.948 B/Akte` → `gb`: `4,16 GiB` DB / `22,35 Mio.` Zeilen / `3.777 B/Akte` in `92,6 min`, `inkasso-sim` `< 100 MiB` Peak-RAM) landete exakt im Zielkorridor `3,5–5,0 GiB`; der produktive App-only-`tick` (`2026-01-02`) auf `22,3 Mio.` Zeilen brauchte `3,77 s` bei `8/8` grüner SQL-Pushdown-DQ (VPI `1,63x`, GFC `1,66x`, Energie `1,60x`, Flut PLZ `50*–54*` `2,45x`, Zinsregime `1,64x`) und `ok=14 changed=0` Ansible-Idempotenz. Echte Live-PG18-Integrationstests deckten sofort einen `psycopg`-v3-`autocommit=False`-Savepoint-Deadlock zwischen `inkasso_app` und `inkasso_admin` (`DROP INDEX`) auf, den reine Unit-Tests nie gesehen hätten.
- **KI-Harness-Beobachtung:** Der 3-Worker-Swarm mit disjunktem Dateibesitz, verbindlichem Schnittstellen-Vertrag und unabhängig gerechneten Golden-/Fault-Injection-Tests harmonierte konfliktfrei (`79/79` Unit-Tests im ersten Lauf grün). Das lokale Cross-Model-Review ([local_review.py](../scripts/local_review.py) / Codex) erwies sich dem Single-Shot-Free-Tier-Bot ([ai_review.py](../scripts/ci/ai_review.py), fail-closed Abbruch ab `180k` Zeichen bei `293k` Diff) klar überlegen und fand 7 echte P1/P2-Betriebs- und Fachbugs (u. a. fehlende Container-Bootstrap-Credentials, blockierende abgebrochene Ticks, Schlussraten-Zinsen und `clock_timestamp()`-Clamping).
- **Nächste Hypothese:** In Issue #4 (Dagu-Orchestrierung auf VM 103) lässt sich der tägliche `inkasso-sim tick` + `dq_check.py`-Lauf über die gehärtete `systemd`-/Sudoers-Allowlist ohne Docker-Gruppe automatisieren, wobei PRs wieder kompakter (`< 180k` Diff) geschnitten werden.

## 2026-12-07 – Issue #4 / PR #26: Gehärtetes Dagu (`v2.28.1`), Sudoers-Allowlist & Tailscale-HTTPS (`CRITICAL`)
- **Plattform- & Security-Erkenntnis:** Empirisches Verifizieren statt Spekulieren verhinderte gleich mehrere reale VM-103-Ausfälle vor dem Merge: `NoNewPrivileges=true` blockiert `setuid`-`sudo` auf Kernel-Ebene (`PR_SET_NO_NEW_PRIVS`), Ubuntu-`visudo-rs` lehnt `!requiretty` ab, `ProtectSystem=strict` macht `/run/lock` selbst für `sudo`-Root-Kindprozesse read-only (daher root-only `/var/lib/inkasso-locks` in `ReadWritePaths`), und Dagu `v2.28.1` erwartet bei read-only `dags_dir` ein explizites schreibbares `paths.wiki_dir`. Das produktive `main`-Apply (`pre_deploy_*_c7a81ae`, `ok=111 changed=23`) lief auf Anhieb durch, konvergierte mit `ok=92 changed=0` und bestand beide Live-DAG-Läufe (`inkasso-dq-smoke`, `inkasso-daily` inkl. Tages-Idempotenz) hinter Tailscale-HTTPS + Basic Auth (`401`/`200`) ohne `docker`-Gruppe für `dagu`.
- **KI-Harness-Beobachtung:** Der 2-Worker-Swarm (`Neon High` für `ansible/roles/dagu/`, `Hydrogen High` für DAGs + Policy-/Check-Mode-Tests) spaltete Infra und unabhängige Tests konfliktfrei. Lokales Cross-Model-Review (`scripts/local_review.py` / Codex) deckte u. a. die fehlende Basic-Auth/HTTPS-Fronting-Schicht, eine `DOCKER_CONFIG`-Vertrauensgrenze unter `PrivateTmp`, `docker compose`-CWD-`.env`-Loading und `tailscale serve`-Fail-Closed-Kantenfälle auf; ab Runde 5 kippte das Review in theoretische Randfälle, sodass ein expliziter Stopp sinnvoll war.
- **Nächste Hypothese:** Für Issue #5 (DuckDB-/Parquet-Export- & dbt-Schicht) genügt eine feste Obergrenze von max. 2–3 Cross-Model-Review-Runden pro PR, kombiniert mit frühen empirischen Smoke-Tests echter Ziel-Binaries.

## 2026-12-07 – Harness-Änderung: Review-Loop-Deckel & Homelab-Maßstab (`AGENTS.md`, `CRITICAL`)
- **Plattform- & Prozess-Erkenntnis:** In Issue #4 lief der lokale Cross-Model-Review-Loop 6 Runden, weil anfangs der GitHub-Issue-Body fehlte (`gh`-Output leer), ein echter Dagu-Startup-Blocker (`paths.wiki_dir` bei read-only `dags_dir`) erst in Runde 4 statt über einen frühen Binary-Smoke-Test auffiel und ab Runde 3 zunehmend theoretische Single-Node-Randfälle als P1/P2 gemeldet wurden.
- **KI-Harness-Beobachtung:** Ohne expliziten Runden-Deckel und Systemmaßstab optimiert ein mehrstufiges Cross-Model-Review auf hypothetische Multi-Tenant-/Fremd-Service-Kantenfälle und erzeugt Guard-/Test-Bloat. Mit Pre-Review-Hygiene (vollständiger Issue-Body + Binary-Smoke-Test vor Runde 1), dem harten 3-Runden-Severity-Trichter (`P1`/`P2` → `P1`/reale Betriebs-`P2` → nur noch nachgewiesene `P1`) und der Regel **Homelab-Maßstab** in [AGENTS.md](../AGENTS.md) bleiben Findings streng auf reale VM-103-Risiken begrenzt.
- **Nächste Hypothese:** In Issue #5 (DuckDB-/Parquet-Export & dbt) konvergiert jeder PR mit höchstens 2–3 lokalen Review-Runden bei deutlich weniger Guard-/Test-Churn.

## 2026-12-08 – Review PR #31

Die Gold-Abnahme läuft bereits im PostgreSQL-18-CI-Job dieser Scheibe. Sie baut dieselben Tagesstände zweimal und prüft die drei Datenqualitätsregeln mit gezielt beschädigten Mini-Fixtures. Das Storno wird an den historischen Salden geprüft.

## 2026-12-11 – Issue #5, Live-Abnahme auf VM 103

- **Risikoklasse:** HIGH für den dbt-Profilfix in PR #33.
- **KI-Harness-Beobachtung:** Erst der 768-MB-Lauf am GB-Bestand zeigte den Cursorfehler nach realem Spill. Eine lokale 8-MB-Regression reproduzierte ihn. Nach dem Fix lief derselbe VM-Test mit 0,00 € Differenz und 1.219.923.968 Bytes beobachtetem dbt-Spill durch.
- **Nächste Hypothese:** Die kleine Cursor-Regression erkennt eine erneute Fehlkonfiguration des Spill-Verzeichnisses bereits in CI.

## 2026-12-11 – Lokale Workflow-Prüfungen

Das Gate bindet die Evidenz an HEAD, Merge-Base und einen sauberen Arbeitsbaum. Ein roter Lauf entfernt den alten Nachweis. Ergo wurde mit simulierten API-Antworten geprüft. Der Live-Vergleich mit Codex steht aus.

## 2026-12-13 – Harness-Änderung: Ergo-Bedrock-Profil, Kosten-Tracking & Ticket-Preistag (`CRITICAL`)
- **Plattform- & Betriebs-Erkenntnis:** Der erste echte Live-Aufruf gegen Amazon Bedrock (`global.amazon.ergo-1.0` in `eu-north-1` über `aws login`-Profil `homelab`) deckte sofort drei Lücken der rein gemockten Ergo-Anbindung auf: (1) `ergo-1.0` liefert vor dem Textblock einen `reasoningContent`-Block (ohne `"text"`-Key), was vorher auf `KeyError` lief; (2) Bedrock legt Prompts automatisch im `cacheWriteInputTokens`-Bucket ab, weshalb reine `inputTokens`-Anzeigen verzerrt waren; (3) ohne `--cli-read-timeout 180` greift bei längeren Diffs das 60-s-CLI-Timeout mit automatischem Retry und doppelter Abrechnung.
- **KI-Harness-Beobachtung:** Über `aws bedrock-runtime converse` (ohne neue Python-Dependencies), lokales Kosten-Ledger (`.git/review-costs.jsonl`), kostenlose Guthaben-Abfrage (`aws freetier get-account-plan-state`) und `--cost` / `pr_link.py` lassen sich Einzel- und Ticket-Kosten direkt als Preistag am PR/Issue dokumentieren. Hinweis aus dem Live-Lauf: Ergo 1.0 meldete Python-3.14-PEP-758 (`except A, B:`) noch als P1-False-Positive.
- **Nächste Hypothese:** Durch das direkte Preistag pro Ticket/PR bleiben Review-Kosten bei mehrstufigen Cross-Model-Reviews transparent und im Free-Tier-Budget planbar.
