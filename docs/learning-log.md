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

## 2026-12-01 – Issue #2: Proxmox Day-0 (VM 103), VM-Basis, Tailscale & CI-Stufe 1 (`CRITICAL`)
- **Plattform- & IaC-Erkenntnis:** Der reale Erstlauf auf der frischen Ubuntu-`resolute`-VM 103 deckte zwei klassische Check-Mode-/Idempotenz-Fallen auf: (1) Handler (`Restart docker` / `Restart fail2ban`) liefen im Pre-Flight-`--check` vor Erstinstallation der Pakete auf Fehler und brauchten explizite `ansible_check_mode`-Guards; (2) `ansible.builtin.get_url` meldete beim Tailscale-GPG-Key hinter CloudFront ohne `Last-Modified` im `--check`-Modus fälschlich `changed=1`. Durch SHA-256-Pinning beider GPG-Keys (Docker + Tailscale) sind sowohl Supply-Chain-Integrität als auch strikte Idempotenz (`ok=39, changed=0`) garantiert.
- **KI-Harness-Beobachtung:** Das `production`-Profil von `ansible-lint` fing sofort 16 `name[template]`-Abweichungen ab und erzwang konsistente `.yamllint.yml`-Regeln. Der verpflichtende Pre-Flight-`--check --diff` im Clean-Git-Wrapper [run-playbook.sh](../scripts/run-playbook.sh) machte den Handler-Guard-Bug noch vor dem ersten echten Apply sichtbar.
- **Nächste Hypothese:** Auf der frisch gesicherten VM-103-Basis (`s01_vm103_base`, `49 GiB` frei) greift die bereits in `test_repo_policies.py` aktive Container-Hardening-Policy zusammen mit `docker compose config` ab dem ersten Daten-Stack (`inkasso-pg`) ohne Nacharbeit.


