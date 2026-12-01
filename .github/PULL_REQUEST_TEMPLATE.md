## Zusammenfassung & Issue

- **Issue:** Closes #
- **Zusammenarbeits-Modus:** <!-- DE-Kern selbst gebaut / DE-Abkürzung mit Entscheidungsvorlage / Pair / KI-Entwurf -->
- **Kurzbeschreibung:** <!-- Was löst dieser PR und was bewusst NICHT? -->

## Verification & Review Evidence

<!-- Pflichtfeld bei Risikoklasse HIGH / CRITICAL (wird deterministisch durch risk_gate.py geprüft). -->
<!-- Bitte konkrete Nachweise eintragen (keine Platzhalter wie TBD/TODO). -->

- **Cross-Model-Review (bei HIGH/CRITICAL):** <!-- Modellfamilie, frischer Chat via code-review-Skill, Befund / 0 Critical/High offen -->
- **Real-Scope-Verification (`red`-to-`green`):** <!-- Konkretes Kommando + echter Output, z. B. `ansible --check` changed=0, `diff=0.00 EUR`, `pytest` Negativtests -->

## Checkliste

- [ ] PR bleibt kompakt (~300–500 Zeilen Fachcode) und entspricht den Non-Goals des Issues
- [ ] Keine unbegründeten `# noqa`, `# type: ignore`, `@pytest.mark.skip` oder abgeschwächten Tests
- [ ] Bei DE-Abkürzung: Entscheidungsvorlage vorab abgestimmt
- [ ] Bei Issue-Abschluss: kurzer Eintrag in `docs/learning-log.md` und `docs/harness-log.csv` ergänzt
