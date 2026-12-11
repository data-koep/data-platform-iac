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

## Live-Abnahme vom 11. Dezember 2026 auf VM 103

Produktiver Stand `main@3acb965`, Snapshot `pre_deploy_20261210_233914_3acb965` (UTC). Das Playbook mit Tags `analytics,dagu` meldete `ok=52 changed=9 failed=0`. Proxmox meldete mehr als drei Deploy-Snapshots.

Der erste beobachtete Abschluss ist der **6. Januar 2026**. PostgreSQL umfasste 4.474.083.007 Bytes. Das OLTP-Manifest enthält 1.184.297 Akten, 1.598.580 Forderungen und 8.777.446 Tilgungszuordnungen. Aus 697.789.729,82 € aktiver Gesamtforderung und 462.300.100,15 € Tilgung ergibt sich ein Rest von 235.489.629,67 €.

| Lauf | Export / dbt (s) | cgroup-Spitze Export / dbt (Bytes) | Spill Export / dbt (Bytes) | Ergebnis |
|---|---:|---:|---:|---|
| Basis, 3 GB | 68,87 / 32,80 | 1.820.028.928 / 2.897.547.264 | 0 / 0 | 26/26 grün, Differenz 0,00 € |
| Stress, 768 MB | 73,39 / 26,31 | 1.832.570.880 / 1.907.658.752 | 821.334.016 / 862.523.392 | Export erfolgreich, dbt Exit 2 |
| Doppellauf A, 3 GB | 64,86 / 32,56 | 1.930.117.120 / 2.996.809.728 | 0 / 0 | 26/26 grün |
| Doppellauf B, 3 GB | 76,38 / 32,56 | 1.935.978.496 / 2.929.496.064 | 0 / 0 | 26/26 grün |

Beim separaten Doppellauf unter demselben Tick-Lock waren Zeilenzahl und Anzahl eindeutiger Akten jeweils 1.184.297. Die Restsumme betrug beide Male 235.489.629,67 €. Der Standvergleich endete mit Exit 0.

**Befund vor PR #33:** Beim Stresstest öffnete dbt nach dem ersten Spill einen weiteren Cursor. Das erneute Setzen von `temp_directory` scheiterte und dbt übersprang die Reconciliation. Für den Abschluss von Issue #5 muss der korrigierte Stand auf VM 103 den 768-MB-Lauf einschließlich Reconciliation und nachgewiesenem Spill bestehen.

### Erfolgreiche Wiederholung nach PR #33

Am 11. Dezember 2026 wurde `main@736e0af` mit dem Tag `analytics` auf VM 103 ausgerollt. Pre-Deploy-Snapshot: `pre_deploy_20261210_235930_736e0af` (UTC). Apply: `ok=8 changed=2 unreachable=0 failed=0`. Die drei Läufe verwendeten unter durchgehendem Tick-Lock denselben Abschluss vom 6. Januar 2026 und denselben OLTP-Bestand von 4.474.083.007 Bytes.

| Lauf | Export / dbt (s) | cgroup-Spitze Export / dbt (Bytes) | Beobachteter Spill Export / dbt (Bytes) | OLTP ↔ Bronze ↔ Gold |
|---|---:|---:|---:|---:|
| Normal, 3 GB | 66,36 / 33,32 | 1.920.577.536 / 2.899.136.512 | 0 / 0 | 0,00 € |
| Stress, 768 MB | 72,39 / 50,87 | 1.850.773.504 / 2.257.203.200 | 837.353.472 / 1.219.923.968 | 0,00 € |
| Wiederholung, 3 GB | 65,11 / 34,31 | 1.907.957.760 / 2.802.814.976 | 0 / 0 | 0,00 € |

Jeder dbt-Build bestand alle 26 Schritte einschließlich des singulären Reconciliation-Tests. Der erste und letzte Lauf lieferten jeweils 1.184.297 Zeilen, 1.184.297 eindeutige Akten und 235.489.629,67 € Restsaldo. Der Vergleich endete mit Exit 0. Der Analytics-Bestand belegte laut `du -sb` vor der Reihe 182.473.267 und danach 182.735.411 Bytes.
