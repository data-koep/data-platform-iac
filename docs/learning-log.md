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



