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
