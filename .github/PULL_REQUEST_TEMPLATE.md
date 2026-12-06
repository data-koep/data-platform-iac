## Zusammenfassung & Issue

- **Issue:** Refs # <!-- Bei VM-103-Änderungen `Refs #` nutzen (Issue erst nach Merge + main-Deploy + Live-Verify schließen); `Closes #` nur bei reinen Code-/Doku-PRs ohne VM-103-Deploy -->
- **Zusammenarbeits-Modus:** <!-- DE-Kern selbst gebaut / DE-Abkürzung mit Entscheidungsvorlage / Pair / KI-Entwurf -->
- **Kurzbeschreibung:** <!-- Was löst dieser PR und was bewusst NICHT? -->

## Verification & Review Evidence

<!-- Pflichtfeld bei Risikoklasse HIGH / CRITICAL (wird deterministisch durch risk_gate.py geprüft). -->
<!-- Bitte konkrete Nachweise eintragen (keine Platzhalter wie TBD/TODO). -->

- **Cross-Model-Review (bei HIGH/CRITICAL):** <!-- Modellfamilie, frischer Chat via code-review-Skill oder Bot-Review, Befund / 0 Critical/High offen -->
- **Pre-Merge-Verification (`red`-to-`green` / Dry-Run):** <!-- Konkretes Kommando + echter Output, z. B. `scripts/run-playbook.sh site.yml --check --diff`, `pytest` inkl. Negativtests, Mini-Fixture-Reconciliation (`diff=0.00 EUR`) -->

## Checkliste

- [ ] PR bleibt kompakt (~300–500 Zeilen Fachcode) und entspricht den Non-Goals des Issues
- [ ] Keine unbegründeten `# noqa`, `# type: ignore`, `@pytest.mark.skip` oder abgeschwächten Tests
- [ ] Bei DE-Abkürzung: Entscheidungsvorlage vorab abgestimmt
- [ ] Bei VM-103-Änderungen: Produktiv-Apply erfolgt erst **nach Merge** von `main` (`git pull --ff-only && scripts/run-playbook.sh ...`); Issue bleibt bis nach dem Live-Verify offen
- [ ] Bei Issue-Abschluss oder Harness-/CI-Änderung: kurzer Eintrag in `docs/learning-log.md` und `docs/harness-log.csv` ergänzt
