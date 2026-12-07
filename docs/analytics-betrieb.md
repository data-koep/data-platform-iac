# Analytics auf VM 103

Der tägliche Dagu-Tick hält seinen Lock über die gesamte Catch-up-Schleife. Vor dem ersten Tick und nach jedem abgeschlossenen Tick prüft der Wrapper die OLTP-Daten, exportiert den beobachteten Stand und baut dbt. Bei einem Fehler endet die Schleife. Der nächste Lauf prüft und veröffentlicht denselben Quellstand erneut, bevor er fortfährt. Der erste Export ist der Basisstand. Frühere Tage sind nur aus einem bereits veröffentlichten Export auswertbar.

Für einen synthetischen Löschfall die technischen Schuldner-IDs zeilenweise in `/srv/data/analytics/tombstones.txt` hinterlegen. Der nächste Export übernimmt sie in das kumulative Register, bereinigt alle historischen Schuldner- und Adresspartitionen und maskiert Folgeexporte. Die Testdatenbank und Proxmox-Snapshots liegen außerhalb dieses Analytics-Bestands.

## Live-Abnahme nach dem Merge

Nach dem Apply vom synchronen `main` auf VM 103 die folgenden drei Läufe ausführen. Der gemeinsame Lock schützt den Stichtag während der gesamten Messreihe.

```bash
sudo flock -n /var/lib/inkasso-locks/inkasso-run-tick.lock bash -ec '
  runner=/usr/local/sbin/inkasso-run-analytics
  du -sb /srv/data/analytics
  INKASSO_DUCKDB_MEMORY_LIMIT=3GB "$runner"
  INKASSO_DUCKDB_MEMORY_LIMIT=768MB "$runner"
  INKASSO_DUCKDB_MEMORY_LIMIT=3GB "$runner"
  du -sb /srv/data/analytics
'
```

Die JSON-Zeile je Phase enthält Laufzeit, Peak-RSS, cgroup-Speicherspitze und den höchsten beobachteten Plattenverbrauch der DuckDB-Spilldateien. Ein positiver Spillwert und ein erfolgreiches dbt-Ergebnis belegen Out-of-Core-Verarbeitung. Bei einem Messwert von null ist der Nachweis offen. Die Anzahl beobachteter Abschlüsse, OLTP-Zeilen und Cent-Kontrollwerte stehen in den Tagesmanifesten unter `/srv/data/analytics/bronze`. Für Issue #5 den realen Datenumfang, alle drei Läufe, die dbt-Reconciliation und den Plattenverbrauch dokumentieren.
