# PostgreSQL-Retrieval für Issue #11

`dba_pg_mini.parquet` enthält ausschließlich synthetische englische Texte. 25 kurze
Erklärungen und 225 Ablenktexte (15 Themen × 15 Betriebssituationen) bilden die
Offline-Fixture. Die IDs `syn000` bis `syn249` und die URLs mit `synthetic://`
sind intern. Die 30 Fragen sind selbst formuliert. Pro beantwortbarer Frage
gibt es genau ein bewertetes Zieldokument. Weitere passende Antworten sind möglich.

`external_id` verweist auf den einschlägigen Thread unter
`https://dba.stackexchange.com/questions/<external_id>`. Die externen Texte stammen
aus [HuggingFaceTB/stackexchange_2025_md](https://huggingface.co/datasets/HuggingFaceTB/stackexchange_2025_md/tree/main/dba.stackexchange.com).
Der Import verbindet Frage und akzeptierte Antwort, bereinigt Markup und teilt den
Text in überlappende Abschnitte. Der Link führt zum Original mit Autoren und
Versionshistorie. Die Lizenzen der beiden Beiträge stehen am Chunk
([CC BY-SA 2.5](https://creativecommons.org/licenses/by-sa/2.5/),
[3.0](https://creativecommons.org/licenses/by-sa/3.0/) oder
[4.0](https://creativecommons.org/licenses/by-sa/4.0/)). Korpus, Index und
Modellcache bleiben außerhalb der Versionsverwaltung.

## Lokale Messung ab Repo-Wurzel

```bash
uv run python evals/rag/run_eval.py --embedder hash --out /tmp/rag-ci.json
scripts/gate.sh --full --metrics-file /tmp/rag-ci.json
uv venv --python 3.14 .scratch/rag-env
uv pip install --python .scratch/rag-env/bin/python -r stacks/rag/requirements.lock
.scratch/rag-env/bin/python evals/rag/run_eval.py --embedder fastembed --out /tmp/rag-cpu.json
```

Der Hash-Embedder prüft den Ablauf offline. FastEmbed lädt beim ersten Mal
BAAI/bge-small-en-v1.5 als quantisiertes ONNX-Modell. Danach ist ein Lauf mit
`HF_HUB_OFFLINE=1` möglich. Der CLI-Import begrenzt jeden Chunk mit dem BGE-Tokenizer auf 510 Tokens
und reserviert zwei weitere für das Modell. Die Wortfenster umfassen höchstens
500 Wörter und überlappen sich um bis zu 50 Wörter.

## Externer Lauf auf VM 103 nach Merge

Nur auf VM 103 die Datei `dba.stackexchange.com/train-00000-of-00001.parquet`
bereitstellen. Der Import prüft den SHA-256 der Datei vor dem Lesen.
Für einen repräsentativen Vergleich müssen alle 25 Referenzen im Slice liegen.

```bash
ids=$(python -c 'import json; print(*(json.loads(s)["external_id"] for s in open("evals/rag/golden_queries.jsonl") if "external_id" in s))')
python stacks/rag/ingest.py "$SOURCE" "$DIR/corpus.parquet" --limit 10000 --include-ids $ids
python evals/rag/run_eval.py --fixture "$DIR/corpus.parquet" --external --embedder fastembed --save-index "$DIR/index.parquet" --out "$DIR/metrics.json"
```

`SOURCE` bezeichnet die Quelldatei und `DIR` das externe Datenverzeichnis.
Ein gespeicherter Index lässt sich mit `--fixture` und demselben Embedder laden.
Das Limit ist eine Obergrenze. Maßgeblich sind die Zählungen im Manifest.

Recall@5, MRR@5 und Hit@1 bewerten die Dokumentränge vor der Antwortentscheidung.
Abstain misst den Anteil der fünf Negativfragen, die zurückgewiesen wurden.
Coverage misst den Anteil der 25 positiven Fragen, bei denen eine Antwort
zugelassen wurde. Die Schwellen sind experimentell. Der Vergleich prüft
die RRF-Hypothese ohne einen Hybrid-Sieg vorauszusetzen. Bei der hybriden
Suche genügt standardmäßig ein RRF-Wert ab 0,03 oder eine Kosinusähnlichkeit
des Erstplatzierten ab 0,55. Ein explizites `min_score` prüft nur den Rangwert.
