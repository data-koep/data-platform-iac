# Analytics auf VM 103

Der tägliche Dagu-Tick hält seinen Lock über die gesamte Catch-up-Schleife. Vor dem ersten Tick und nach jedem abgeschlossenen Tick prüft der Wrapper die OLTP-Daten, exportiert den beobachteten Stand und baut dbt. Bei einem Fehler endet die Schleife. Der nächste Lauf prüft und veröffentlicht denselben Quellstand erneut, bevor er fortfährt. Der erste Export ist der Basisstand. Frühere Tage sind nur aus einem bereits veröffentlichten Export auswertbar.

Für einen synthetischen Löschfall die technischen Schuldner-IDs zeilenweise in `/srv/data/analytics/tombstones.txt` hinterlegen. Der nächste Export übernimmt sie in das kumulative Register, bereinigt alle historischen Schuldner- und Adresspartitionen und maskiert Folgeexporte. Die Testdatenbank und Proxmox-Snapshots liegen außerhalb dieses Analytics-Bestands.

## Live-Abnahme nach dem Merge

Nach dem Apply vom synchronen `main` auf VM 103 die folgenden drei Läufe ausführen. Der gemeinsame Lock schützt den Stichtag während der gesamten Messreihe.

```bash
sudo flock -n /var/lib/inkasso-locks/inkasso-run-tick.lock bash -ec '
  runner=/usr/local/sbin/inkasso-run-analytics
  goldstand() {
    docker run --rm --network none --read-only --user 1000:1000 --cap-drop ALL \
      --security-opt no-new-privileges:true --memory 2g --tmpfs /tmp:size=256m \
      -v /srv/data/analytics:/data:ro homelab-inkasso-analytics:0.1.0 python -c \
      "import duckdb
db = duckdb.connect(\"/data/gold.duckdb\", read_only=True)
for row in db.execute(\"SELECT stichtag, count(*), count(DISTINCT akte_id), sum(restbetrag_eur) FROM fct_akten_stichtag GROUP BY stichtag ORDER BY stichtag\").fetchall():
    print(*row)
    if row[1] != row[2]: raise SystemExit(1)"
  }
  du -sb /srv/data/analytics
  INKASSO_DUCKDB_MEMORY_LIMIT=3GB "$runner"
  vorher=$(goldstand)
  echo "$vorher"
  INKASSO_DUCKDB_MEMORY_LIMIT=768MB "$runner"
  INKASSO_DUCKDB_MEMORY_LIMIT=3GB "$runner"
  nachher=$(goldstand)
  echo "$nachher"
  test "$vorher" = "$nachher"
  du -sb /srv/data/analytics
'
```

Die JSON-Zeile je Phase enthält Laufzeit, Peak-RSS, cgroup-Speicherspitze und den höchsten beobachteten Plattenverbrauch der DuckDB-Spilldateien. Ein positiver Spillwert und ein erfolgreiches dbt-Ergebnis belegen Out-of-Core-Verarbeitung. Bei einem Messwert von null ist der Nachweis offen. Die Anzahl beobachteter Abschlüsse, OLTP-Zeilen und Cent-Kontrollwerte stehen in den Tagesmanifesten unter `/srv/data/analytics/bronze`. Für Issue #5 den realen Datenumfang, alle drei Läufe, die dbt-Reconciliation und den Plattenverbrauch dokumentieren.
