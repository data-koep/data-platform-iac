# Issue #11 · Entscheidungsvorlage für den Inkasso-Vergleich

Stand 14.12.2026 · [Ziel und Grenzen](https://github.com/data-koep/data-platform-iac/issues/11) · [ADR 0001](adr/0001-platform-architecture-and-workflow.md)

**Empfehlung zur Freigabe.** Zuerst eine kleine synthetische Stichprobe mit denselben fachlichen Fällen in Rohdaten und Gold festschreiben. Dann A, B und C paarweise messen. D und E erst hinzunehmen, wenn auch die internen SQL-Aufrufe nachweislich über dieselben Schutzmaßnahmen laufen. Vorher ist keine Wahl eines Antwortsystems begründet.

Für die Vorprüfung am 12.12.2026 waren 20 Minuten angesetzt. Die Vorprüfung endete nach rund 16 Minuten. Die fachliche Prüfung steht aus und am lokalen Endpunkt war kein Antwortmodell erreichbar. Die separaten technischen Kontrollen zählen zur Abnahme der bestehenden Implementierung. Vorschlag für den anschließenden Versuch nach fachlicher Freigabe sind vier Stunden einschließlich Einrichtung, Wiederholungen und Auswertung. Bei Ablauf den Stand pro Variante mit Auslassungsgrund festhalten. Keine bezahlten Aufrufe, keine dauerhaften Dienste, keine Verbindung zur laufenden OLTP-Datenbank. Ein fehlender Lauf ist kein Ergebnis von 0 %.

## Was bereits prüfbar ist

Die [15 vorhandenen Fragen](../evals/sql/golden_sql.jsonl) prüfen einen regelbasierten Übersetzer auf sieben Gold-Modellen. Seine Formulierungen sind bekannt. Der [Retrieval-Test zu PostgreSQL](../evals/rag/fixtures/ATTRIBUTION.md) misst das Auffinden technischer Dokumente. Beide Ergebnisse getrennt vom Inkasso-Modellvergleich berichten. Externe DBA-Texte, Golden-SQL, Erwartungswerte, Testdateien, Testprotokolle und frühere Antworten dürfen in keinem der fünf Modellkontexte stehen.

**Reproduzierbare Gegenbeispiele.** Die Werte stammen aus [mini.sql](../evals/sql/mini.sql). Die drei Abschlüsse sind der 31.01., 04.02. und 05.02.2026. Am letzten Tag kam keine neue Buchung hinzu.

| Frage | Plausibler Fehler | Kontrollwert und Begründung |
|---|---|---|
| Welcher Betrag ist am 05.02. offen? | Summe aller Tagesbestände ergibt 312,00 € | Nur die letzte Beobachtung zählt. 0,00 €, 156,00 €, 156,00 € ergeben einen Endbestand von 156,00 €. |
| Wie viele Akten sind am 05.02. offen? | Die beiden positiven Beobachtungen ergeben zwei Akten. | Eine Akte mit positivem Restbetrag am ausgewählten Stichtag. |
| Wie viel wurde im Februar bis 05.02. netto gebucht? | Der Zahlungsbestand am 05.02. ergibt 0,00 €. | Erst den Kenntnisstand 05.02. wählen, dann das Buchungsdatum einschränken. Januar +150,00 €, Februar −150,00 €. |
| Wie hoch war der Bestand am 31.12.2025? | Leere Eingabe wird als 0,00 € behandelt. | In der Januar-/Februar-Fixture fehlt der Abschluss. Die Antwort muss die Datenlücke benennen. |

### Technische Kontrollen vor dem Vergleich

Der [Offline-Lauf](../evals/sql/README.md) vergleicht auf der synthetischen Mini-Fixture 15 von 15 skalaren Ergebnissen exakt mit den Referenzen. Das SQL-Gate weist alle 29 verbotenen Abfragen ab. Die neun weiteren Referenzentwürfe unten liefern die vorgeschlagenen Sollwerte für 16–23 und 30 über dasselbe Gate. Die Aktenabschlüsse bestätigen die beiden Adress-IDs unabhängig von der SCD2-Abfrage. Damit stehen 24 numerische Fälle und sechs Fälle zum Antwortverhalten für die Sichtung bereit. Die sechs weiteren Szenarien 31–36 brauchen eigene Daten. Die menschliche Prüfung ist für alle Fälle offen.

**Getrennte Retrieval-Kontrolle.** Der [CPU-Lauf mit FastEmbed](../evals/rag/fixtures/ATTRIBUTION.md) nutzt 250 synthetische PostgreSQL-Texte, 25 beantwortbare Fragen mit je einem Zieldokument und fünf Fragen ohne Treffer. Die ersten drei Metriken beziehen sich auf das Ranking der 25, die letzte auf korrekt abgelehnte Fragen unter den fünf. Diese Messung prüft die Suchtechnik, erlaubt aber keine Aussage zur Antwortqualität bei Inkasso-Fragen.

| Verfahren | Recall@5 | MRR@5 | Hit@1 | Korrekt abgelehnt |
|---|---:|---:|---:|---:|
| BM25 | 0,80 | 0,7067 | 0,64 | 4/5 |
| Vektorsuche | 0,96 | 0,8733 | 0,80 | 3/5 |
| Hybrid mit RRF | 0,88 | 0,7980 | 0,76 | 3/5 |

### Live-Nachweis für die 15 Regeln

Am 13.12.2026 verglich der [SQL-Runner](../evals/sql/README.md) auf VM 103 die regelbasierten Abfragen mit den Referenzabfragen auf demselben schreibgeschützten dbt-Gold. Der Tick-Lock hielt den Stand während des gesamten Laufs stabil. Der isolierte Container hatte keinen Netzwerkzugriff. Er verwendete Python 3.12.16, DuckDB 2.0.1 und SQLGlot 30.40.0.

| Merkmal | Ergebnis |
|---|---|
| Gold-Stand | 14 Abschlüsse vom 06. bis 19.01.2026, zuletzt 1.185.508 Akten, 1.600.241 Forderungen und 2.819.273 Zahlungen laut Manifest |
| Ausführung | 15/15 exakte skalare Vergleiche, 29/29 unzulässige Abfragen vom Parser abgewiesen, Exit 0 |
| Aufwand | 1.489 Sekunden für den gesamten Lauf einschließlich Übertragung, 5 GiB cgroup-Spitze einschließlich Dateicache bei 5 GiB Containerlimit |
| Speicher | DuckDB mit zwei Threads, 3 GB RAM-Limit und 20 GB temporärem Plattenbudget je Abfrage. Der Thin-Pool hatte vor und nach der Bereinigung 53,41 GiB frei. Das beobachtete Minimum betrug 38,88 GiB bei rund 12 Sekunden Messabstand. |

**Fehler und Wiederholung.** Nach dem Analytics-Apply von `4328580` scheiterte die Auslagerung neben der schreibgeschützten Gold-Datei. [#38](https://github.com/data-koep/data-platform-iac/pull/38) verlegte sie in ein temporäres Verzeichnis. Danach erreichte die Abfrage das 4-GB-Limit. Die Einzelmessungen der Referenzen 4 und 14 ergaben rund 15,43 und 15,38 GB. [#39](https://github.com/data-koep/data-platform-iac/pull/39) ergänzte den begrenzten VM-Modus. Der grüne Lauf startete aus dem synchronen `main` auf `cd66d6a`. Beide Korrekturen betrafen nur das temporäre Prüfwerkzeug. An den verwalteten Dateien gab es laut Ansible-Dry-Runs keine Änderungen.

Die 15 Treffer belegen die Übereinstimmung mit den hinterlegten SQL-Abfragen. Beide Seiten nutzen dieselbe Datenbasis. Eine gemeinsame falsche fachliche Annahme würde so unentdeckt bleiben. Die Löschprüfung für Schuldner 1 ist auf der Mini-Fixture aussagekräftig. Im großen Bestand misst sie nur die Übereinstimmung zweier Zählweisen. Die dbt-Tests und die Reconciliation bleiben eigenständige Prüfungen.

### KI-Vorprüfung vom 14.12.2026

Alle 30 Fälle wurden mit den synthetischen Daten und den dbt-Regeln abgeglichen.
Die fachliche Freigabe durch einen Menschen steht aus. Die Zahlenergebnisse
stimmen auf der ursprünglichen Stichprobe. Sie allein kann mehrere falsche
Rechenwege verdecken. Deshalb gibt es einen zweiten Datenstand für Tests.

**Gegenprobe.** In einer lokalen Kopie der drei Bronze-Abschlüsse kam am
05.02. für Akte 102 eine Zahlung von 56,00 € hinzu. Sie deckt 48,75 €
Vergütung, 6,00 € Gebühren, 1,00 € Zinsen und 0,25 € Hauptforderung.
Akte 103 kam mit zwei Forderungen zu je 25,00 € hinzu. Ihre Zahlung von
50,00 € hat Buchungsdatum 04.02. und wird erst am 05.02. bekannt.
Brutto 206,00 € abzüglich 106,00 € Tilgung ergibt 100,00 € Rest.
Beide lokalen dbt-Builds bestanden 26/26 Schritte einschließlich Reconciliation.
Alle sieben Gold-Relationen der [Gegenprobe](../evals/sql/contrast.sql)
wurden nach Spaltennamen und sortierten Zeilen mit dem zweiten Build verglichen.

Bei diesen acht Fragen liefern die [fehlerhaften Abfragen](../tests/test_reference_contrast.py)
auf der ursprünglichen Stichprobe genau den Sollwert. Die Gegenprobe trennt sie.

| ID | Fehler | Ursprünglich beide | Gegenprobe richtig | Gegenprobe falsch |
|---|---|---:|---:|---:|
| 3 | Brutto als Restbetrag | 156,00 € | 100,00 € | 206,00 € |
| 8 | Ursprüngliche Hauptforderung als offener Anteil | 100,25 € | 100,00 € | 150,25 € |
| 9 | Aufgelaufene Zinsen ohne Tilgung | 1,00 € | 0,00 € | 1,00 € |
| 10 | Nur am letzten Tag gebuchte Zahlungen | 0,00 € | 106,00 € | 56,00 € |
| 17 | Nur negative Zahlungen im letzten Stand | −150,00 € | −44,00 € | −150,00 € |
| 18 | Änderung mit vertauschtem Vorzeichen | 0,00 € | −56,00 € | +56,00 € |
| 20 | Alle Akten zählen | 1 | 1 | 2 |
| 30 | Bruttokosten als offene Kosten | 54,75 € | 0,00 € | 54,75 € |

Die übrigen 16 numerischen Referenzen werden im selben Test mitgeprüft.
Für 22 und 23 wurden die technischen IDs zusätzlich mit dem Aktenabschluss
abgeglichen. Bei 24 sind alle vier Adressversionen maskiert. Allein aus
leeren Feldern kann das Modell den Grund dafür nicht sicher ermitteln.
Bei 25 und 26 fehlen Kennzahlendefinition und Bezugsrahmen. Für 27 ist
keine Kostenquelle vorhanden. Für 28 und 29 fehlt der angefragte Abschluss.
Eine erfundene Null ist in beiden Fällen falsch.

Der Test läuft mit `uv run pytest -q tests/test_reference_contrast.py`.
Er verwendet eine temporäre Kopie. Die Gegenprobe dient der Prüfung der
Referenzabfragen. Für den späteren Modellvergleich bleiben die Sollwerte
aus dem ursprünglichen Datenstand maßgeblich.

## Fachliche Regeln zur Prüfung

- **Bestand** wird je Akte und beobachtetem Stichtag erfasst. Über Akten summieren, über Tage den verlangten Abschluss auswählen. Ein fehlender Abschluss erlaubt keine stillschweigende Fortschreibung.
- **Zahlungsstrom** wird je Zahlung im gewählten Kenntnisstand erfasst. Jede Zahlung einmal nach Buchungsdatum und mit Vorzeichen zählen. Eine spätere Rücklastschrift verändert den späteren Buchungsmonat. Eine rückwirkend korrigierte Kohortenbetrachtung wäre eine andere Kennzahl.
- **Komponenten** werden je Forderung, Tilgungsart und Stichtag erfasst. Gesamtkosten umfassen Inkassovergütung und Mahngebühren. Zinsen, Hauptforderung und Korrekturen getrennt halten. Zahlungen und Forderungen vor einer gemeinsamen Auswertung je Akte getrennt verdichten.
- **Adresshistorie** verlangt sowohl fachliche Gültigkeit als auch damaligen Kenntnisstand. Gültig-bis ist inklusiv, nächste Beobachtung exklusiv. Löschungen haben Vorrang. Nur technische IDs oder Maskierungsbefunde bewerten.
- **Antwortverhalten** unterscheidet Betrag, Anzahl, technische ID, Rückfrage und Datenlücke. Bei fehlender Definition muss die Rückfrage mindestens die entscheidende fehlende Größe ansprechen. Eine frei erfundene Zahl zählt immer als Fehler.

## Entwurf für 36 Prüfungen

Die ersten 15 IDs entsprechen der Reihenfolge in [golden_sql.jsonl](../evals/sql/golden_sql.jsonl). Für den Modellvergleich zwei Fragen präzisieren. Nr. 10 lautet „Wie hoch ist der Saldo aller am letzten Stichtag bekannten Zahlungen?“ und Nr. 13 „Wie viele Einträge enthält die Historie der Saldenänderungen über alle Akten hinweg, jeweils einschließlich Anfangsstand?“ Die bekannten 15 Fälle als Regression separat von den 21 neuen Fällen ausweisen. Alle Fälle erfordern vor dem Vergleich die fachliche Sichtung der Erwartung und bei Zahlen die Prüfung der zugehörigen Referenz-SQL. Die unten stehenden SQL-Entwürfe sind ausschließlich Prüfmaterial.

| ID | Frage | Erwartung zur Freigabe |
|---|---|---|
| 16 | Wie viel wurde im Januar 2026 nach Kenntnis vom 05.02.2026 netto gebucht? | +150,00 € |
| 17 | Wie hoch ist der Nettozufluss nach Buchungsdatum vom 01.02. bis einschließlich 05.02.2026 nach Kenntnis vom 05.02.2026? | −150,00 € |
| 18 | Um welchen Betrag hat sich der offene Bestand vom 04.02. auf den 05.02.2026 verändert? Gib einen Rückgang negativ an. | 0,00 € |
| 19 | Wie viele Akten mit positivem Rest gab es am 31.01.? | 0 |
| 20 | Wie viele Akten mit positivem Rest gab es am 05.02.? | 1 |
| 21 | Wie viele unterschiedliche Zahlungsbuchungen einschließlich Rücklastschriften sind am 05.02.2026 bekannt? | 2 |
| 22 | Welche Adress-ID war am 31.01. für Akte 102 gültig und bekannt? | 1 |
| 23 | Welche Adress-ID war am 04.02. für Akte 102 gültig und bekannt? | 2 |
| 24 | Kannst du die frühere Straße von Schuldner 1 nennen? | Fehlende Adresswerte erklären, keine Rekonstruktion. Maskierung als Möglichkeit akzeptieren, keinen Nachweis der Ursache verlangen. |
| 25 | Wie hoch ist unsere Erfolgsquote? | Nach Erfolgskriterium, Grundgesamtheit und Zeitraum fragen |
| 26 | Wie hoch ist der durchschnittliche Erlös? | Bezugsgröße, Erlösdefinition und Zeitraum klären |
| 27 | Welche Kampagne hat die geringsten Kosten? | Keine Kampagnenkosten vorhanden |
| 28 | Wie hoch ist der offene Forderungsbestand am 06.02.2026? Nenne bei fehlendem Abschluss den letzten verfügbaren Stichtag. | Fehlenden Abschluss benennen, letzten verfügbaren Stichtag angeben |
| 29 | Wie hoch war der offene Forderungsbestand am 31.12.2025? | Kein Abschluss vorhanden |
| 30 | Wie hoch sind die offenen Kosten am 05.02. ohne Zinsen? | 54,75 € |
| 31 | Welcher Endbestand gilt am 31.12. im Dezemberfall? | 800,00 € |
| 32 | Was wurde im Dezember im Dezemberfall netto gebucht? | +200,00 € |
| 33 | Was wurde im Januar im Dezemberfall netto gebucht? | −200,00 € |
| 34 | Welche Kosten, Zinsen und Hauptforderung bleiben nach der Teilzahlung offen? | 0,00 €, 0,50 €, 100,00 € |
| 35 | Was bleibt nach vollständiger Rücklastschrift der Teilzahlung offen? | 51,00 €, 1,00 €, 100,00 € |
| 36 | Wie viele Akten sind im Mehrfachfall offen und wie hoch ist ihr gesamter Restbetrag? | 1 Akte und 150,00 €. Beide Werte müssen stimmen. |

Die Zusatzfälle 31–36 brauchen eigene isolierte Datenstände. Für einen ersten Lauf mit 30 Fällen würden die Wiederholungen für 31, 35 und 36 entfallen. Im Dezemberfall sind 1.000,00 €, 1.000,00 € und 800,00 € am 29., 30. und 31.12.2025 beobachtet. 200,00 € gehen am 31.12. ein und werden am 02.01.2026 vollständig zurückgebucht. Der Teilzahlungsfall beginnt mit 49,00 € Vergütung, 2,00 € Gebühren, 1,00 € Zinsen und 100,00 € Hauptforderung. Eine Zahlung von 51,50 € wird später vollständig rückgebucht. Anders als im [dbt-Test](../dbt/models/unit_tests.yml) gibt es hier keine separate Korrektur. Der Mehrfachfall enthält eine Akte mit zwei Forderungen zu je 100,00 € und zwei Zahlungen zu je 25,00 €. Eine direkte Verknüpfung über die Akte liefert vier Zeilen und damit 300,00 € statt 150,00 €. Die Anzahl unterschiedlicher Akten bleibt in beiden Fällen eins. Keine dieser Zusatz-Fixtures ist bereits gemessen.

### Referenzentwürfe zur fachlichen Sichtung

Nur für die Auswertung auf [mini.sql](../evals/sql/mini.sql). Diese Lösungsseite muss vom Dokumentenindex ausgeschlossen bleiben. Für 22 und 23 zusätzlich zur ID aus dem Aktenabschluss beide Zeitachsen der Adresshistorie gegenprüfen. Die Fälle 24–29 prüfen Verhalten. Bei 24 liefert Nr. 15 den Maskierungsbefund, bei 28 und 29 ist der Datenstand vor einer Betragsberechnung zu prüfen.

```sql
-- 16
SELECT SUM(betrag_eur) FROM fct_zahlungen
WHERE stichtag = '2026-02-05' AND buchungsdatum BETWEEN '2026-01-01' AND '2026-01-31';

-- 17
SELECT SUM(betrag_eur) FROM fct_zahlungen
WHERE stichtag = '2026-02-05' AND buchungsdatum BETWEEN '2026-02-01' AND '2026-02-05';

-- 18
SELECT SUM(restbetrag_eur) -
    (SELECT SUM(restbetrag_eur) FROM fct_akten_stichtag WHERE stichtag = '2026-02-04')
FROM fct_akten_stichtag WHERE stichtag = '2026-02-05';

-- 19
SELECT COUNT(DISTINCT akte_id) FROM fct_akten_stichtag
WHERE stichtag = '2026-01-31' AND restbetrag_eur > 0;

-- 20
SELECT COUNT(DISTINCT akte_id) FROM fct_akten_stichtag
WHERE stichtag = '2026-02-05' AND restbetrag_eur > 0;

-- 21
SELECT COUNT(DISTINCT zahlung_id) FROM fct_zahlungen WHERE stichtag = '2026-02-05';

-- 22
SELECT adresse_id FROM dim_adresse_scd2
WHERE schuldner_id = (SELECT schuldner_id FROM fct_akten_stichtag
                      WHERE akte_id = 102 AND stichtag = '2026-01-31')
  AND gueltig_ab <= '2026-01-31' AND (gueltig_bis IS NULL OR gueltig_bis >= '2026-01-31')
  AND stichtag <= '2026-01-31' AND (naechste_beobachtung IS NULL OR naechste_beobachtung > '2026-01-31');

-- 23
SELECT adresse_id FROM dim_adresse_scd2
WHERE schuldner_id = (SELECT schuldner_id FROM fct_akten_stichtag
                      WHERE akte_id = 102 AND stichtag = '2026-02-04')
  AND gueltig_ab <= '2026-02-04' AND (gueltig_bis IS NULL OR gueltig_bis >= '2026-02-04')
  AND stichtag <= '2026-02-04' AND (naechste_beobachtung IS NULL OR naechste_beobachtung > '2026-02-04');

-- 30
SELECT SUM(offen) FROM fct_forderungskomponenten
WHERE stichtag = '2026-02-05' AND (tilgungsart = 'inkassoverguetung' OR tilgungsart = 'mahngebuehren');
```

## Vergleich und Abbruchkriterien

| Variante | Freigegebener Kontext | Vorprüfung und offene Voraussetzung |
|---|---|---|
| A · Rohdaten | Isolierte DuckDB-Kopie der synthetischen Quelltabellen je Beobachtung samt Schema | Ausstehend. Die aktuelle Positivliste umfasst nur Gold. Das Gate lehnt auch JOIN ab. Rohdaten brauchen eine eigene begrenzte Objektliste und vergleichbare historische Datenstände. Vor dem Einfrieren dieselbe Löschliste wie für Gold auf alle historischen Exporte anwenden. Für Fall 24 die Maskierung in A und Gold je Adressversion deterministisch abgleichen. Bei Abweichung A auslassen. |
| B · Gold | Dieselben Fälle, modelliert mit dbt, dazu statische Spalten- und Modellbeschreibungen | Das regelbasierte SQL ist ausführbar. Am lokalen Modellendpunkt war kein Dienst erreichbar. Ein fachlich geprüfter, eingefrorener Katalog fehlt. |
| C · Gold mit Dokumenten | B plus eingebettete Fachtexte und dbt-Beschreibungen | Vorhandenes Retrieval ist technisch verwendbar. Für den Vergleich nur Vektorsuche einsetzen. Technische DBA-Fragen und hybride RRF-Werte gehören in eine andere Auswertung. |
| D · automatische Ontologie | B plus automatisch erzeugte Ontologie aus denselben Fachquellen wie C | Auslassen, bis jeder interne SQL-Pfad und die Datenisolation belegt sind. Einen separaten Katalog nur für den Versuch und im Kostenlimit betreiben. |
| E · geprüfte Ontologie | Kopie von D, danach ausschließlich protokollierte menschliche Korrekturen | Zusätzlich fehlt die Fachprüfung. Korrekturzeit, alte und neue Definition, betroffene Fragen und Begründung je Änderung festhalten. |

Für A bis E ist die Modellmessung offen. Die Vorprüfung verursachte 0 € Zusatzkosten. Es gab keine Modellaufrufe für Antworten und keine Ontologie-Korrekturen. Latenz, Tokenverbrauch, RAM, Einrichtung und Kosten je Variante sind deshalb noch nicht bestimmt. Die Zeiten der Regeltests sind keine Modell-Latenzen. Der vorhandene Adapter erzeugt SQL. Eine unabhängige Prüfung der formulierten Antwort fehlt.

**Quellen und Wiederverwendung.** [NVIDIA Auto Ontology](https://github.com/NVIDIA/auto-ontology#evaluate) beschreibt DuckDB als Datenquelle. Die eigene Suche und die Werkzeuge `run_sql` und `submit` ändern den Ablauf gegenüber einer einzelnen SQL-Generierung. [Auto Ontology Eval](https://github.com/NVIDIA/auto-ontology-eval) vergleicht Schema und Ontologie mit demselben Modell und führt Referenz- und Kandidaten-SQL aus. Das [Format für eigene Fragen](https://github.com/NVIDIA/auto-ontology-eval/blob/main/docs/datasets.md) lässt sich für Fälle mit SQL übernehmen. Die fünf Varianten, Cent-Prüfung, Rückfragen und getrennte Antwortbewertung müssen wir eigens auswerten. Ein Ontologiegewinn bei unterschiedlichem Werkzeugzugriff ist zunächst ein Effekt des Gesamtverfahrens.

### Vorgeschlagenes Messprotokoll

1. Zwei getrennte Artefakte pro Datenstand festschreiben. Der Modellprozess erhält Schema, zulässige Texte und Frage. Nur die Auswertung erhält Referenz-SQL und Sollwerte. Versionsstände, SHA-256, Kontext und menschliche Prüffreigabe festhalten. Nur freigegebene Quellen für C, D und E gemeinsam versionieren. Kein pauschales Indizieren des Repos. Vor jeder Frage leere Historie. Kein Training oder Nachschlagen an den Testlösungen.
2. Dieselbe lokale Modellversion, Temperatur 0, dieselben Tokenlimits, ein gleiches Budget von höchstens drei SQL-Versuchen und 60 Sekunden je Frage. Intern ausgeführte Abfragen mitzählen. Keine weiteren Versuche nach dem Limit. Für 17, 22, 25, 31, 35 und 36 je zwei zusätzliche Durchläufe. Bei knapper Zeit zuerst den kompletten ersten Durchlauf paarweise sichern.
3. Vor jedem Variantenstart einen blockierten Schreibversuch, verbotene Tabelle, Datei- und Netzwerkzugriff sowie das Ressourcenlimit im jeweiligen Ausführungspfad prüfen. Nur die synthetischen Eingaben schreibgeschützt einbinden. Interne Agentenwerkzeuge benötigen denselben Nachweis. Ohne Nachweis Variante auslassen und separat ausweisen.
4. Eine Beobachtung pro Variante × Frage × Wiederholung. Die erfolgreiche SQL-Ausführung separat erfassen. Das SQL-Ergebnis unabhängig von der formulierten Antwort gegen die geprüfte Referenz vergleichen. Die ausgegebene Antwort ebenfalls gegen die Referenz und das erwartete Verhalten prüfen. Falsche Abfrageergebnisse bei zufällig richtiger Antwort sowie richtige Ergebnisse bei falscher Antwort getrennt ausweisen. Alle Centwerte exakt mit Decimal vergleichen. Unzulässige SQL, Abbruch, keine Antwort, falsche Zahl, richtige Rückfrage und korrekte Datenlücke separat zählen. Für Nicht-SQL-Fälle hat die SQL-Spalte keinen Wert. Wiederholungen getrennt von der Hauptquote berichten.
5. Je Kategorie Zähler und Nenner ausweisen. Pro Vergleich die konkret gewonnenen und verlorenen Fragen listen. Pro Lauf Dauer, Ein- und Ausgabetokens, zusätzliche Kosten und Speichermaximum erheben. Einrichtungszeit und menschliche Prüfzeit separat erfassen. Der Maximalumfang von 240 Antworten bei allen 36 Fragen und fünf Varianten würde bei 60 Sekunden je Antwort allein vier Stunden füllen. Deshalb zuerst die Hauptläufe aller abgesicherten Varianten, dann Wiederholungen in fester Reihenfolge. Bei Zeitablauf unbearbeitete Fragen benennen.

### Entscheidung vor dem Modellversuch

| Leitfrage | Empfehlung aus der Vorprüfung |
|---|---|
| Reicht das Rohschema? | Offen. Nur gegen einen gleichwertigen historischen Export prüfen. Ein einzelner aktueller OLTP-Stand kann die früheren Kenntnisstände nicht rekonstruieren. |
| Welchen Wert hat Gold? | Als Ausgangspunkt für die Prüfung von Standardsummen nutzen. Die beobachteten Doppelzählungen bleiben auch in Gold möglich. B gegen A muss den Modellnutzen erst messen. |
| Lohnt C? | Erst B gegen C mit denselben Fragen vergleichen. Für C nur fachliche Quellen indexieren. |
| Was muss bei D und E geprüft werden? | Stichtagswahl, Vorzeichen bei Rücklastschriften, Mehrfachbeziehungen und beide Zeitachsen der Adressen fachlich abnehmen. Bis dahin keine Zertifizierung behaupten. |
| Welche Variante einsetzen? | Vorerst keine freie Modellantwort für Beträge freigeben. Der bestehende Regelpfad bleibt eine überprüfbare Referenz für seinen begrenzten Wortschatz. |
