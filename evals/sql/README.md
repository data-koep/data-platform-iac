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

## Stabiler Vergleich auf VM 103 nach Merge und Apply

Die produktiven Views enthalten absolute Pfade unter `/data`. Ein Aufruf mit
dem Host-Pfad `/srv/data/analytics/gold.duckdb` kann diese Views nicht auflösen.
Wie bei der [Analytics-Abnahme](../../docs/analytics-betrieb.md) muss der
Tick-Lock den gesamten Vergleich schützen. Außerhalb dieses Locks nur einen
unveränderlichen Export am ursprünglichen dbt-Pfad verwenden.

Vom sauberen synchronen main-Checkout mit `VM` als SSH-Ziel und passendem
Betreiberzugriff ausführen. Die Pipeline überträgt die Eval-Dateien und das
gepinnt installierte SQLGlot ausschließlich ins temporäre Container-Dateisystem.
Dort ist Python 3.12 vorhanden. Der Daten-Mount bleibt schreibgeschützt.
Für die Auslagerung erhält jede Abfrage ein eigenes temporäres Verzeichnis.
DuckDB nutzt bis zu 3 GB Arbeitsspeicher und standardmäßig 4 GB Auslagerungsplatz.
Nur für diesen VM-Lauf erhöht `INKASSO_SQL_VM_SPILL=1` das zweite Limit auf
20 GB je Abfrage. Bei 14 Abschlüssen vom 06. bis 19.01.2026 belegten die
Referenzen 4 und 14 in Einzelmessungen bis zu 15,43 bzw. 15,38 GB.
Die Abfragen laufen nacheinander. Das anonyme Docker-Volume unter `/tmp`
nutzt Plattenplatz und wird bei Containerende durch `--rm` entfernt.
Bis zum nächsten Dagu-Tick über eine Stunde Zeit lassen.

Vorab im Gast mit `df -h /var/lib/docker` Platz für 20 GB plus Betriebsreserve
prüfen. Das Limit gilt je Abfrage. Über den ganzen Lauf kann der Thin-Pool
mehr belegen, wenn gelöschte Blöcke im Gast auf dem Host reserviert bleiben.
Auf VM 103 mit `findmnt -no OPTIONS /` den Mount mit `discard` prüfen, auf
Proxmox mit `qm config 103` das Laufwerk mit `discard=on` und mit
`lvs -o lv_size,data_percent,metadata_percent,discards pve/data` den Pool mit
`passdown`. Ohne nachgewiesene Rückgabe zwischen den Abfragen den Lauf auslassen.
Vor dem Start und während des Laufs die freie Poolkapazität aus Größe und
Belegungsanteil kontrollieren. Für den Start 20 GB plus die
[Snapshot-Reserve von 14 GiB](../../docs/adr/0001-platform-architecture-and-workflow.md)
und einen Abbruchpuffer einplanen. Bei weniger als 20 GiB freiem Pool oder
ausbleibender Rückgabe den Eval-Container stoppen.

```bash
set -eo pipefail
pkg=$(uv run --locked python -c 'import pathlib,sqlglot; print(pathlib.Path(sqlglot.__file__).parents[1])')
tar --exclude=__pycache__ -czf - evals/sql/{run_eval.py,blocked.txt,golden_sql.jsonl,mini.sql} \
  stacks/rag/{embedder,hybrid_index,router,sql_gate}.py -C "$pkg" sqlglot |
  ssh "$VM" 'sudo -n flock -n /var/lib/inkasso-locks/inkasso-run-tick.lock \
    docker run --rm -i --network none --read-only --user 1000:1000 --cap-drop ALL \
    --security-opt no-new-privileges:true --memory 5g -v /tmp -e INKASSO_SQL_VM_SPILL=1 \
    -v /srv/data/analytics:/data:ro homelab-inkasso-analytics:0.1.0 \
    sh -ec "cd /tmp && tar -xzf - && timeout 3600 python evals/sql/run_eval.py --db /data/gold.duckdb"'
```

## SQL-Ergebnis und Antwort getrennt prüfen

Der [Entwurf für #11](../../docs/issue-11-entscheidung.md) umfasst hier die
Fälle 1–30. Die fachliche Freigabe steht aus. `draft_cases.jsonl` ergänzt
die 15 bisherigen Referenzen in ihrer festen Reihenfolge, präzisiert die
Fragen 10 und 13 und enthält die Fälle 16–30. Die sechs weiteren Szenarien
31–36 brauchen eigene Datenstände.

```bash
uv run python evals/sql/score_answers.py --check
uv run python evals/sql/score_answers.py --questions > /tmp/fragen.jsonl
```

`--check` führt nur die 24 hinterlegten Referenzen über das SQL-Gate auf
`mini.sql` aus. Für sechs Verhaltensfälle gilt der Text unter `rubric`.
Nur den Export mit ID und Frage an den Modellprozess geben. Referenzen,
Bewertungen und Protokolle von Prompt, Index und Historie fernhalten.
Vor dem Vergleich Fragen und Sollwerte gemeinsam prüfen und versionieren.

Die Auswertung liest je Variante und Wiederholung **eine** separate JSONL-Datei
aus dem vertrauenswürdigen Versuchsprotokoll. Sie führt keine Kandidaten-SQL
aus. Die Spalten `sql_status` und `sql_value` stammen vom isolierten Ausführer,
`answer` von der tatsächlich ausgegebenen Antwort. Niemals den SQL-Wert als
Ersatz für eine fehlende Antwort eintragen. Das folgende Beispiel enthält
absichtlich zwei Cent-Fehler und eine noch ungeprüfte Rückfrage.

```bash
cat > /tmp/beispiel.jsonl <<'JSONL'
{"id":2,"sql_status":"ok","sql_value":"0.00","answer":"0.01"}
{"id":3,"sql_status":"ok","sql_value":"156.01","answer":"156.00"}
{"id":25,"answer":"Welche Erfolgsdefinition, Grundgesamtheit und welchen Zeitraum meinst du?"}
JSONL
uv run python evals/sql/score_answers.py --observations /tmp/beispiel.jsonl
```

- Nur bei `ok` ist `sql_value` erforderlich und erlaubt. `invalid` bedeutet
  ausgeführt mit unbrauchbarer Ergebnisform. Beide zählen zu `executed`.
  Weitere Zustände sind `blocked`, `timeout`, `error` und `missing`.
- SQL-Werte als Dezimaltext mit Punkt ohne Einheit oder Gruppierung liefern.
  Für alle Varianten dieselbe Anweisung verwenden. „Bei einer Zahlenfrage
  antworte nur mit einer einzelnen Zahl ohne Tausendertrennzeichen. Als
  Dezimaltrennzeichen verwende Punkt oder Komma.“ Bei Geldbeträgen ist
  ein angehängtes Eurozeichen erlaubt. Mehrdeutige Freitexte zählen bei
  Zahlenfragen als `invalid`.
  Der Vergleich rundet nie. Fehlende Antworten als `null` erfassen.
  Fehlende Zeilen stehen in `unprocessed` und bleiben im Nenner.
- Für 24–29 nur ID und Antworttext erfassen. Reine Zahlen sind falsch.
  Sonst bleibt der Text bis zur menschlichen Prüfung `pending`. Für
  `--reviews DATEI` je Zeile ID, wortgleiche `answer` und das boolesche
  Urteil `accepted` angeben. Eingebettete Behauptungen und erfundene
  Zahlen im Freitext dabei ausdrücklich mitprüfen.
- `sql_only` enthält IDs mit richtigem Ergebnis und fehlender oder falscher
  Antwort, `answer_only` die umgekehrten Fälle. `categories` und
  `sql_categories` weisen Treffer und Nenner getrennt aus. `cohorts` trennt
  auf beiden Achsen die bekannten Fälle 1–15 von den neuen 16–30.
  Exit 0 bedeutet
  eine abgeschlossene Auswertung. Der Bericht bleibt als Entwurf markiert.

## Varianten-Runner (B/C) und Vergleichsmatrix

`compare_variants.py` führt Variante B (Gold-Metadaten) oder C (B plus
Vektorsuche über einen freigegebenen Korpus) gegen einen lokalen
Loopback-Endpunkt (`temperature=0`, Standardbudget: 3 SQL-Versuche, 60 s je
Frage) aus, prüft vorab das SQL-Gate fail-closed (`preflight`), protokolliert
Latenz/Tokens/Peak-RAM und erzeugt paarweise Vergleichsmatrizen über
`score_answers.py`.

```bash
uv run python evals/sql/compare_variants.py preflight
uv run python evals/sql/compare_variants.py run --variant B --model MODEL --out /tmp/run-b.json
uv run python evals/sql/compare_variants.py run --variant C --model MODEL --corpus /pfad/doku.parquet --out /tmp/run-c.json
uv run python evals/sql/compare_variants.py compare --runs /tmp/run-b.json /tmp/run-c.json
```

### Laufzeitangaben richtig lesen

**`Sek.` ist keine Gesamtlaufzeit.** Die Matrix summiert die in
`run_question` gemessene Zeit der ersten Ausführung je Frage
(Modellaufrufe und SQL-Verarbeitung einschließlich der Versuche).
Wiederholungsläufe stehen separat. Preflight und Schemaaufbereitung
liegen außerhalb dieser Messung. Bei C liegen auch die Indexinitialisierung
und die Dokumentensuche vor dem Start der Uhr. Das Standardbudget von
60 Sekunden gilt ab `run_question`, nicht für die gesamte Wartezeit.

Für eine Entscheidung zwischen B und C zusätzlich messen (im aktuellen
Runner noch nicht erfasst):

| Messgröße | Messgrenze |
| --- | --- |
| Gesamtlaufzeit für B und C | Gleicher Start- und Endpunkt: vom Beginn des Preflights bis zum Ende des Laufs einschließlich Aufräumen und Schreiben des Ergebnisprotokolls. |
| Indexstart bei C | Einmalig vom Beginn der Korpusprüfung bis zum einsatzbereiten Index. |
| Dokumentensuche bei C | Zeit je Frage einmal erfassen; Wiederholungen verwenden dieselben Treffer. |

Für den Vergleich denselben Datenstand, dieselben Fragen, dasselbe Modell,
dieselben Budgets und denselben Wiederholungsplan verwenden. Festhalten,
ob der Lauf kalt oder warm gestartet wurde. Teilläufe als solche markieren
und ihre Gesamtlaufzeit nicht mit vollständigen Läufen vergleichen.
`Sek.` und Gesamtlaufzeit getrennt ausweisen; die Komponenten nicht noch
einmal zur Gesamtlaufzeit addieren. Ob C den Aufwand lohnt, anhand der
Antwortqualität **und** der Gesamtlaufzeit beurteilen.
