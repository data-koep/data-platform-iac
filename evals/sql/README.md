# Inkasso-Fragen auf DuckDB

Der Offline-Lauf übersetzt deutsche Fragen mit einem kleinen Regelwortschatz.
Die 15 Referenzen prüfen die Ausführung auf je einem skalaren Ergebnis. Es ist
ein Regressionstest mit bekannten Formulierungen, kein Nachweis für die
Generalisierung eines Sprachmodells.

```bash
uv run python evals/sql/run_eval.py --out /tmp/sql-eval.json
scripts/gate.sh --full --metrics-file /tmp/sql-eval.json
uv run python -m stacks.rag.router 'Wie hoch ist der Restbetrag am letzten Stichtag?' --db "$GOLD"
uv run python -m stacks.rag.router 'Why does pg_stat_activity show COMMIT?' --corpus evals/rag/fixtures/dba_pg_mini.parquet
```

`mini.sql` enthält die sieben synthetischen Gold-Relationen aus dem lokalen
dbt-Build nach `build_observed_days` in `stacks/analytics/test_bronze.py`.
Der erste Abschluss ist der 31. Januar 2026, der letzte der 5. Februar 2026.
Die Rücklastschrift vom 4. Februar zählt im letzten Bestand genau einmal.
Die vier historischen Adressversionen für Schuldner 1 sind vollständig maskiert.
Bei der Mini-Fixture müssen auch die Referenzen den festen Sollwerten entsprechen.
Ein Cent Abweichung, Float, NULL, eine zweite Zeile oder eine zweite Spalte
gelten als Fehler. Der Prozess liefert bei fehlenden Treffern Exitcode 1.

Mit `--db "$GOLD"` wird gegen die Referenzabfragen auf einer bestehenden
vertrauenswürdigen Gold-Datenbank geprüft. Für die Views müssen die
ursprünglichen Bronze-Dateien und die Löschliste verfügbar sein. Der Lauf
vergleicht Ergebnisse und nimmt keine Mini-Sollwerte für andere Bestände an.
Die Prüfung der DSGVO-Maskierung für alle tatsächlich gelöschten Personen
bleibt Aufgabe der dbt-Tests.

Für einen getrennten Modellvergleich unterstützt der Runner `--model NAME`
über einen bereits laufenden OpenAI-kompatiblen Dienst auf 127.0.0.1 Port 1234.
Er erhält nur Tabellendefinitionen und die synthetische Frage. Die generierte
Abfrage durchläuft dasselbe Gate. Der Router nutzt ausschließlich die Regeln.
Für FastEmbed im Router müssen die optionalen Pakete aus
`stacks/rag/requirements.lock` und der SQLGlot-Pin gemeinsam installiert sein.

Der zulässige SQL-Umfang ist bewusst klein. Dazu gehören SELECT,
Mengenoperationen, einfache CTEs und Aggregate auf den sieben Gold-Modellen.
Die Ausgabe ist auf 100 Zeilen begrenzt. Das Limit begrenzt keine Rechenzeit.
Die Datenbank öffnet schreibgeschützt. Für dbt-Views sind nur das benachbarte
Verzeichnis `bronze/` und `erased.json` vom Dateizugriffsverbot ausgenommen.
Dateifunktionen sind in der übergebenen Abfrage selbst gesperrt.
