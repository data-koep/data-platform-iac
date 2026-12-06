# Recherche: Generative UI für Dashboards & Talk to your Data (All-in-One-Lösungen, Datenmodell & DWH-Vorbereitung)

**Fragestellung:** *Generative UI für Dashboards + Talk to your Data All-in-One-Lösungen. Braucht es dafür ein besonderes Datenmodell? Oder Vorbereitung der Daten auf einem DWH?*

---

## Kurzantwort (Executive Summary)

1. **Braucht es ein besonderes Datenmodell?**
   **Kein exotisches Spezialmodell, aber zwingend ein sauber geschnittenes analytisches Modell plus ein Semantic Layer.** Alle untersuchten Primärquellen (Databricks, Snowflake, dbt, Wren AI, Cube, Looker, Metabase) raten explizit davon ab, LLMs direkt auf normalisierte OLTP-/3NF-Rohdaten loszulassen. Als physische Basis gilt ein **Kimball Star Schema** (klare Fakten mit eindeutigem Grain + denormalisierte Dimensionen) als robustester Standard; für eng begrenzte Einzeldomänen funktionieren auch **denormalisierte Marts / One Big Table (OBT)**. Mindestens genauso entscheidend wie das physische Modell ist jedoch der **Semantic Layer** (explizite Metriken, Dimensionen, Join-Pfade/Entities, Synonyme, Geschäftsdefinitionen und *Verified/Golden Queries*).
2. **Braucht es Vorbereitung der Daten auf einem DWH?**
   **Ja – für verlässliche, reproduzierbare und sichere Antworten ist Data-Engineering-/DWH-Vorbereitung der größte Qualitätshebel.** Ohne kuratierte Gold-Marts, deterministisch vorab berechnete Fachlogik, gepflegte Tabellen-/Spaltenkommentare, Datenqualitätstests, Voraggregationen und Read-Only-/RLS-Governance kippen Text-to-SQL- und Generative-UI-Systeme in stille Ergebnisfehler (*Fan Traps*, *Chasm Traps*, *Metric Drift*, plausibel wirkende Halluzinationen), hohe Latenz/Kosten oder Sicherheitsrisiken. Direkt auf Roh-OLTP oder unaufbereiteten CSV/Parquet-Dateien funktioniert zuverlässig nur einfaches Ad-hoc-Prototyping auf einzelnen, flachen Tabellen.

---

## 1. Markt- & Architekturüberblick: All-in-One-Lösungen & Bausteine

In der Praxis haben sich zwei Lager etabliert: **All-in-One-Analytics-Plattformen** (die Semantic Layer, NLQ/Text-to-SQL, Governance und dynamische Chart-/Dashboard-Ausgabe bündeln) und **modulare Generative-UI-Baukästen** (die Protokolle und Frontend-Komponenten liefern, aber Datenmodell, Query-Engine und Governance dem eigenen Stack überlassen).

### 1.1 Open-Source- / Self-Hostable-Lösungen

| Lösung | Typ & Kernarchitektur | Semantic Layer / Datenkontext | Generative UI / Visualisierung | Primärquellen |
| :--- | :--- | :--- | :--- | :--- |
| **Wren AI** | Open-Source GenBI / Text-to-SQL Engine (Wren Engine + UI + MCP) | **MDL (Modeling Definition Language)** in YAML/Markdown: Models, Calculated Fields, explizite Relationships, Metrics | Automatische Chart-Generierung aus Abfrageergebnissen via **Apache ECharts** (zuvor Vega-Lite): Bar, Line, Area, Scatter, Pie, Heatmap, Map, KPI-Cards; Pinning in Dashboards | [Wren AI Docs](https://docs.getwren.ai) · [GitHub: Canner/WrenAI](https://github.com/Canner/WrenAI) |
| **Lightdash** | Open-Source BI direkt auf dbt | **dbt-YAML / dbt Semantic Layer** (Metriken, Dimensionen, Joins als Single Source of Truth); MCP-Server + **AI Writeback** (Agent öffnet PRs für fehlende Metriken/Beschreibungen) | **AI Agents** erzeugen und verfeinern Charts direkt im Dialog (Tabellen, Bar, Line, Scatter, Pie/Donut, Funnel) und überführen sie in Dashboards | [Lightdash Docs](https://docs.lightdash.com) · [GitHub: lightdash/lightdash](https://github.com/lightdash/lightdash) |
| **Metabase** | Self-Hostable BI + Data Studio + **Metabot** | **Data Studio Semantic Layer**: Models, Transforms (SQL/Python), Metrics, Segments, Glossary, Published Library; Metabot lässt sich auf kuratierte/verifizierte Inhalte einschränken; MCP-Support | Chat-gestützte Auswertungen & Visualisierungen mit vollständig inspizierbarer Query/SQL-Transparenz und direkter Weiterbearbeitung im Notebook-/SQL-Editor | [Metabase Docs](https://www.metabase.com/docs/latest) · [GitHub: metabase/metabase](https://github.com/metabase/metabase) |
| **Apache Superset** | Open-Source Enterprise BI mit nativem **MCP-Server** (ab 5.0+, FastMCP / Library-first) | Superset Datasets, Metriken, Spalten-Metadaten; strikte Durchsetzung bestehender **RBAC & Row-Level Security (RLS)** über native DAOs/Security Manager | Preview-first Chart-Generierung (`generate_chart` / `update_chart` mit `save_chart=False` als Default) über MCP-Clients (Claude, Cursor etc.) mit interaktivem Explore-Link | [Apache Superset Docs](https://superset.apache.org/docs/intro) · [GitHub: apache/superset](https://github.com/apache/superset) |
| **Vanna 2.0** | Open-Source Full-Stack Agentic Text-to-SQL Framework (Python + Web Component) | **ToolMemory / Agent Memory** (automatisch lernende sowie manuell gepflegte Frage-SQL-Paare), User-Aware Identity & RLS; unterstützt u. a. PostgreSQL, DuckDB, Snowflake, BigQuery | Framework-agnostische Web Component (`<vanna-chat>`) mit SSE-Streaming, interaktiven Tabellen, rollenbasierten SQL-Blöcken sowie `VisualizeDataTool` / `ChartComponent` (**Plotly** & **Vega-Lite**) | [GitHub: vanna-ai/vanna](https://github.com/vanna-ai/vanna) · [Vanna Docs](https://vanna.ai) |
| **Cube** | Universeller Headless Semantic Layer + Agentic Analytics Plattform | **Cubes & Views** (YAML/JS), Compile-Time Access Control & RLS, **Pre-Aggregations** (Rollups, Aggregate Awareness, Lambda), **Analytics MCP Server** (`cubecloud.dev/mcp`) | Liefert keine feste Endnutzer-Dashboard-UI, sondern dient als governierte, hochperformante Query- & MCP-Schicht für BI-Tools, AI-Agenten und eigene GenUI-Frontends | [Cube Docs](https://cube.dev/docs) · [GitHub: cube-js/cube](https://github.com/cube-js/cube) |

### 1.2 Cloud- / Enterprise-Referenzen

| Plattform | Architektur (NLQ + UI) | Semantic Layer & Governance | Visualisierung / Generative UI | Primärquellen |
| :--- | :--- | :--- | :--- | :--- |
| **Databricks AI/BI (Genie & Dashboards)** | **AI/BI Genie** (Genie Spaces / Agents) für Ad-hoc-Dialog + **AI/BI Dashboards** für kuratiertes Reporting | **Unity Catalog** (Tabellen-/Spaltenkommentare, informatorische PK/FK-Constraints, Lineage) + **Metric Views** (lokal im Dashboard oder global im Catalog) + Example SQL + Benchmarks | **Genie Code** generiert Widgets, Charts und migriert bestehende Dashboards; Genie liefert Inline-Tabellen & Charts auf Basis kuratierter Spaces | [Databricks Genie Best Practices](https://docs.databricks.com/en/genie/best-practices.html) · [Databricks Docs](https://docs.databricks.com/) |
| **Snowflake Cortex Analyst & Snowflake Intelligence** | **Cortex Analyst** (API-first Text-to-SQL) + **Cortex Agents / Snowflake Intelligence** (Orchestrierung & Chat-UI) | **Semantic Model Spec (YAML)** oder **Semantic Views (SQL DDL)** mit logischen Tabellen, Dimensionen, Measures, Relationships, Synonymen & **Verified Query Repository (`verified_queries` / `AI_VERIFIED_QUERIES`)** | Proaktive Inline-Charts (Line, Bar, Scatter, Pie/Donut) & KPI-Cards bei ≥ 3 Ergebniszeilen, NL-Chart-Prompts („Visualize Data“) oder Custom-Apps via **Streamlit + Plotly** | [Snowflake Docs](https://docs.snowflake.com/) |
| **Looker Conversational Analytics** | Gemini-gestützter Chat direkt auf Explores & Dashboards + **Conversational Analytics API** | **LookML Semantic Model** + versionierte **Data Agents** direkt im LookML-Code (Custom Instructions, LookML Constants, Development Mode; bis zu 5 Explores pro Explore-Agent) | Interaktive Exploration & Visualisierung im Chat auf Basis der LookML-Definitionen; API für Einbettung in eigene React-/Agent-Apps | [Conversational Analytics Overview](https://cloud.google.com/looker/docs/conversational-analytics-overview) · [LookML Data Agents](https://cloud.google.com/looker/docs/create-and-manage-data-agents-lookml-dashboards) · [Explore Data Agents](https://cloud.google.com/looker/docs/create-and-manage-explore-data-agents) · [Query an Explore in NL](https://cloud.google.com/looker/docs/query-explore-natural-language) |
| **Hex (Threads)** | Kollaborative SQL/Python-Notebooks + **Threads** (Conversational UI für Business-User) | **Context Studio** (Warehouse-Metadaten, endorsed Sources, bestehende Notebooks) + Integration mit externen Semantic Layers (z. B. **dbt Semantic Layer**) | Dialogbasierte Antworten mit Charts/Tabellen in Threads; nahtloser Übergang in vollwertige Multi-Language-Data-Apps in Hex-Notebooks | [Hex Docs](https://learn.hex.tech/) |
| **Omni** | Governierte BI-Plattform mit eingebetteten AI-Agenten (Omni Agent, Workbook Agent, Modeling Agent) | 3-Schichten-**YAML-Semantic-Layer** (Schema → Shared Model → Workbook Model); AI fragt ausschließlich das governierte Modell ab | Ein konsistentes Modell speist Dashboards, Tabellenkalkulationen, SQL-Workbooks und KI-generierte Auswertungen/Charts | [Omni Docs](https://docs.omni.co/) |
| **GoodData** | Headless, API-first Enterprise-Analytics-Plattform für Embedded BI & AI | **Logical Data Model (LDM)** & Metrics-as-Code als deterministischer Anker für Multi-Tenant-Governance | API- und SDK-getriebene Visualisierungen und Agentic-NLQ-Integrationen in eigene Softwareprodukte | [GoodData Docs](https://www.gooddata.com/docs) |

### 1.3 Generative-UI-Frameworks & -Protokolle als Baukasten vs. All-in-One

Wer keine fertige BI-Suite einsetzen will, baut heute typischerweise einen **3-Schichten-Stack** (Agent/Data-Tools ↔ Transportprotokoll ↔ UI-Renderer):

- **Vercel AI SDK – Generative UI** ([ai-sdk.dev](https://ai-sdk.dev/docs/ai-sdk-ui/generative-user-interfaces)): Der produktive Ansatz nutzt `streamText` + typisierte `tools` (Zod-Schemas) im Backend und `useChat` (`message.parts` / `tool-invocation`) im Frontend (statt des veralteten experimentellen RSC-Streamings). Das LLM ruft ein Daten-Tool auf; das Frontend mappt das typisierte Ergebnis deterministisch auf eigene React-Chart-Komponenten.
- **AG-UI & CopilotKit** ([ag-ui.com](https://ag-ui.com) · [GitHub: ag-ui-protocol/ag-ui](https://github.com/ag-ui-protocol/ag-ui) · [CopilotKit Docs](https://docs.copilotkit.ai/)): **AG-UI** (*Agent-User Interaction Protocol*) standardisiert den bidirektionalen Event-Stream zwischen Agent-Backend und Frontend (Tokens, Tool-Calls, State-Updates, UI-Intents). **CopilotKit** implementiert AG-UI und unterscheidet drei Muster: *Controlled* (feste Frontend-Komponenten), *Declarative* (z. B. A2UI-Kataloge) und *Open-ended* (MCP Apps).
- **MCP Apps (`ext-apps`)** ([modelcontextprotocol.io](https://modelcontextprotocol.io) · [GitHub: modelcontextprotocol/ext-apps](https://github.com/modelcontextprotocol/ext-apps)): Offizielle Erweiterung des Model Context Protocol. MCP-Server können zu einem Tool-Aufruf eine `ui://`-HTML-Ressource mitliefern, die im Host-Client sicher in einem **sandboxed Iframe** (z. B. interaktives Chart oder Mini-Dashboard) gerendert wird – ohne eigenes Frontend-Mapping im Host.
- **Thesys C1 / OpenUI** ([Thesys Docs](https://docs.thesys.dev)): Spezialisierte Generative-UI-API/Middleware zwischen LLM und Frontend, die Modellantworten in streambare, strukturierte UI-Schemas (Charts, Tabellen, KPI-Layouts, Formulare) übersetzt.
- **Deklarative Chart-Specs (Vega-Lite & Apache ECharts)** ([Vega-Lite](https://vega.github.io/vega-lite/) · [Apache ECharts](https://echarts.apache.org/)): Statt das LLM unsicheren JavaScript-/HTML-Code schreiben zu lassen, generiert es eine **validierbare JSON-Spezifikation** (z. B. Vega-Lite-Grammar oder ECharts-Option-Objekt), die der Client sicher rendert. Genau dieses Muster nutzen auch All-in-One-Tools wie Wren AI (ECharts/Vega-Lite) und Vanna 2.0 (Plotly/Vega-Lite).

| Kriterium | All-in-One-Lösung (z. B. Genie, Lightdash, Wren AI, Metabase) | Modularer GenUI-Baukasten (MCP + Semantic Layer + AI SDK / AG-UI / Vega-Lite) |
| :--- | :--- | :--- |
| **Time-to-Value** | Hoch (Chat, Charting, Dashboard-Speicherung, RBAC out-of-the-box) | Mittel bis niedrig (Frontend, Auth, State, Error-Handling selbst bauen) |
| **UI-Flexibilität** | Begrenzt auf unterstützte Chart-Typen & Plattform-Layout | Maximal (beliebige Domain-Widgets, Design-System, Embedded Apps) |
| **Datenmodell- & DWH-Anforderung** | **Identisch hoch** – ohne saubere Marts & Semantic Layer halluzinieren beide | **Identisch hoch** – GenUI löst nur die Darstellung, nicht die Datensemantik |

---

## 2. Braucht es ein besonderes Datenmodell?

### 2.1 Physisches Datenmodell: 3NF (OLTP) vs. Star Schema (Kimball) vs. One Big Table (OBT)

Die Primärquellen sind sich bemerkenswert einig: **Das physische Datenmodell muss für analytische Abfragen und geringe Join-Komplexität optimiert sein – nicht für transaktionale Normalisierung (3NF).**

| Modellierungsansatz | Bewertung für Talk-to-your-Data & GenUI | Stärken | Schwächen / Bruchstellen | Primärquellen-Belege |
| :--- | :--- | :--- | :--- | :--- |
| **3NF / Roh-OLTP** | **Ungeeignet** für direkten LLM-Zugriff | Verlustfreie Schreib-Konsistenz im Quellsystem | Tiefe Join-Ketten, kryptische Spaltennamen, unklare Grains, hohe Gefahr von **Fan Traps & Chasm Traps** sowie Schema-Halluzinationen | [Databricks Genie Best Practices](https://docs.databricks.com/en/genie/best-practices.html) · [Snowflake Docs](https://docs.snowflake.com/) |
| **Star Schema (Kimball)** | **Standardempfehlung** für produktive & Multi-Domänen-Stacks | Eindeutiges Grain je Faktentabelle, wenige 1:n-Joins zu flachen Dimensionen, modular, unterstützt mehrere Fakten-Grains (z. B. Aufträge + Zahlungen) ohne Zeilenduplizierung | Erfordert saubere Schlüssel- & Join-Deklarationen im Semantic Layer (Entities / PK-FK) | [Databricks Genie Best Practices](https://docs.databricks.com/en/genie/best-practices.html) · [Snowflake Docs](https://docs.snowflake.com/) · [dbt MetricFlow Docs](https://docs.getdbt.com/docs/build/metricflow-introduction) |
| **One Big Table (OBT) / Breite Marts** | **Sehr stark für Einzeldomänen & schnellen Start** | Null Runtime-Joins → LLM kann keine Join-Pfade halluzinieren; minimales Risiko für Fan/Chasm Traps; geringe Token-Last im Kontext | Bricht bei **Multi-Grain-Analysen** (z. B. Kundenziele + Einzelpositionen in einer Tabelle führen zu Duplikaten und falschen Summen); unflexibel bei vielen Dimensionen | [dbt Semantic Layer Docs](https://docs.getdbt.com/docs/use-dbt-semantic-layer/sl-overview) · [Databricks Genie Best Practices](https://docs.databricks.com/en/genie/best-practices.html) |

**Praxis-Muster aus der dbt- und Cloud-DWH-Dokumentation:** In `staging`/`intermediate`-Schichten wird sauber normalisiert transformiert und getestet; im **Gold-/Marts-Layer** entstehen entweder **Star Schemas** (`fct_*`, `dim_*`) – ideal in Kombination mit einem Semantic Layer wie dbt MetricFlow, Cube oder Snowflake Semantic Views – oder gezielt **vor-gejointe, flache Mart-Views/OBTs** für klar abgegrenzte Fachdomänen.

### 2.2 Die Schlüsselrolle des Semantic Layer (wichtiger als OBT vs. Star Schema)

Sämtliche Enterprise- und modernen Open-Source-Primärquellen zeigen, dass ein physisches Tabellenmodell allein nicht ausreicht. Erst der **Semantic Layer** übersetzt zwischen menschlicher Fachsprache und deterministischem SQL:

1. **Verbindliche Metriken & Dimensionen (Single Source of Truth):** Geschäftsbegriffe wie *Nettoumsatz*, *ARR* oder *offene Forderung* werden einmalig als Code definiert (z. B. in [dbt MetricFlow](https://docs.getdbt.com/docs/use-dbt-semantic-layer/sl-overview), [Cube YAML/JS](https://cube.dev/docs), [Wren AI MDL](https://docs.getwren.ai), [LookML](https://cloud.google.com/looker/docs/conversational-analytics-overview) oder [Databricks Metric Views](https://docs.databricks.com/)). Das LLM rät keine Formeln, sondern ruft definierte Metriken ab.
2. **Explizite Join-Graphen & Granularity Protection:** Systeme wie [dbt MetricFlow](https://docs.getdbt.com/docs/build/metricflow-introduction) (über `entities`) und [Snowflake Cortex Analyst](https://docs.snowflake.com/) (über gerichtete Granularitätsgraphen und explizite `relationships`) berechnen gültige Join-Pfade deterministisch und blockieren unzulässige Multi-Fact-Joins (Schutz gegen Fan/Chasm Traps).
3. **Synonyme & Fachbeschreibungen als LLM-Kontext:** [Snowflake Cortex Analyst](https://docs.snowflake.com/) nutzt explizite `synonyms`-Arrays und Business-Beschreibungen in YAML; [Metabase](https://www.metabase.com/docs/latest) pflegt ein zentrales **Glossary**; [Databricks Genie](https://docs.databricks.com/en/genie/best-practices.html) behandelt Unity-Catalog-Tabellen- und Spaltenkommentare direkt als Prompt-Kontext.
4. **Verified / Golden Queries (Few-Shot-Anker & Evaluierung):**
   - **Snowflake Cortex Analyst** bietet das *Verified Query Repository* (`verified_queries` im YAML bzw. `AI_VERIFIED_QUERIES` in DDL), das verifizierte Frage-SQL-Paare (auf logischen Namen) als Few-Shot-Beispiele, Onboarding-Prompts (`use_as_onboarding_question`) und Evaluations-Grundwahrheit nutzt ([Snowflake Docs](https://docs.snowflake.com/)).
   - **Databricks Genie** empfiehlt kuratierte *Example SQL Queries* (5–10+ Kernfragen) plus **Genie Benchmarks** zur kontinuierlichen Genauigkeitsmessung – und betont ausdrücklich: **Struktur (Metadaten, SQL-Ausdrücke, Beispiel-SQL) schlägt freie Text-Instruktionen** ([Databricks Genie Best Practices](https://docs.databricks.com/en/genie/best-practices.html)).
   - **Vanna 2.0** bildet dieses Muster über `ToolMemory` ab, das verifizierte Frage-SQL-Paare in einem Vektor-Speicher ablegt und adaptiv abruft ([GitHub: vanna-ai/vanna](https://github.com/vanna-ai/vanna)).
5. **Strikte Domänen-Begrenzung (Context-Window-Hygiene):**
   - [Databricks Genie](https://docs.databricks.com/en/genie/best-practices.html) empfiehlt **5–10 Tabellen (generell unter 25)** pro Genie Space, klar zugeschnitten auf eine Fachdomäne.
   - [Snowflake Cortex Analyst](https://docs.snowflake.com/) empfiehlt ebenfalls **5–10 Tabellen** zum Start sowie ein Maximum von rund **100.000 Tokens** pro Semantic-Model-YAML, da übergroße Modelle zu Kontext-Pruning, höherer Latenz und schlechterer Trefferquote führen.

---

## 3. Braucht es Vorbereitung der Daten auf einem DWH?

**Ja.** Die Primärquellen belegen, dass Generative UI und Talk-to-your-Data die Anforderungen an sauberes Data Engineering **nicht senken, sondern erhöhen** – weil ein Mensch im Zweifel einen offensichtlichen Schemafehler erkennt, ein LLM aber syntaktisch gültiges SQL mit plausibel wirkenden, fachlich falschen Zahlen produziert.

### 3.1 Konkrete DWH- & DE-Vorbereitungen laut Primärquellen

1. **Kuratierter Gold-Layer / Marts statt Rohdaten:**
   - Nur bereinigte, fachlich geschnittene Tabellen/Views für AI-Agenten freigeben; technische Systemspalten, irrelevante Backoffice-Zeilen und unnötige PII vorab herausfiltern ([Databricks Genie Best Practices](https://docs.databricks.com/en/genie/best-practices.html) · [Metabase Docs](https://www.metabase.com/docs/latest)).
2. **Deterministische Fachlogik upstream statt LLM-SQL-Raterei:**
   - Komplexe `CASE`-Regeln, Fiskalkalender, Status-Dekodierungen, Storno-/Netto-Berechnungen und Historisierung (z. B. SCD Typ 2) gehören in die Upstream-Pipeline (z. B. dbt / Materialized Views), nicht in dynamisch vom LLM geratene Subqueries oder Window Functions ([Databricks Genie Best Practices](https://docs.databricks.com/en/genie/best-practices.html) · [Snowflake Docs](https://docs.snowflake.com/)).
3. **Eindeutige Namenskonventionen & gepflegte Metadaten:**
   - Sprechende Spaltennamen (`order_date`, `gross_revenue` statt `ord_dt_x`) sowie vollständige Tabellen- und Spaltenkommentare (inkl. Wertelisten wie `1 = Active, 2 = Suspended, 3 = Closed` und exakter Zeitstempel-Semantik) ([Databricks Genie Best Practices](https://docs.databricks.com/en/genie/best-practices.html) · [Snowflake Docs](https://docs.snowflake.com/)).
4. **Deklarierte Schlüsselbeziehungen (PK/FK):**
   - Selbst wenn eine analytische Engine PK/FK-Constraints nicht hart beim Schreiben erzwingt, nutzen AI-Layer sie direkt zur Join-Konstruktion (z. B. informatorische PK/FK-Constraints in Databricks Unity Catalog, `entities` in dbt MetricFlow, `relationships` in Snowflake YAML und Wren MDL) ([Databricks Genie Best Practices](https://docs.databricks.com/en/genie/best-practices.html) · [dbt MetricFlow Docs](https://docs.getdbt.com/docs/build/metricflow-introduction)).
5. **Voraggregationen & physische Optimierung (Latenz & Kosten):**
   - Conversational Analytics und Agenten erzeugen hohe Nebenläufigkeit und iterative Rückfragen („Drill-down“, „nochmal nach Region“). Primärquellen empfehlen daher physische Optimierungen wie **Pre-Aggregations / Rollups mit Aggregate Awareness** ([Cube Docs](https://cube.dev/docs)), **Materialized Views / Liquid Clustering** ([Databricks Docs](https://docs.databricks.com/)) oder persistierte Transforms/Models ([Metabase Docs](https://www.metabase.com/docs/latest)).
6. **Datenqualitätstests & NLQ-Evaluierung:**
   - Upstream-Tests auf Grain-Eindeutigkeit (`unique`, `not_null`), referentielle Integrität und Wertebereiche verhindern stille Aggregationsfehler; ergänzt durch automatisierte NLQ-Benchmarks gegen ein Golden Dataset ([Databricks Genie Best Practices](https://docs.databricks.com/en/genie/best-practices.html) · [Snowflake Docs](https://docs.snowflake.com/)).
7. **Governance, Least-Privilege & Row-Level Security (RLS):**
   - AI-Agenten dürfen niemals mit privilegierten Admin-Rechten laufen. Gefordert sind **Read-Only-Rollen**, nutzergebundene Rechtevererbung ohne Privilege Escalation und deterministisches RLS vor Query-Ausführung ([Apache Superset Docs](https://superset.apache.org/docs/intro) · [Cube Docs](https://cube.dev/docs) · [Metabase Docs](https://www.metabase.com/docs/latest) · [GitHub: vanna-ai/vanna](https://github.com/vanna-ai/vanna)).

### 3.2 Was ohne DWH-Vorbereitung funktioniert – und wo es bricht

- **Was funktioniert:** Schnelle explorative Fragen auf einer **einzelnen, flachen, sauberen CSV- oder Parquet-Datei** bzw. einer einzelnen bereits aufbereiteten Tabelle (z. B. Prototyping, erste Datenexploration durch Analysten, die das generierte SQL selbst gegenprüfen).
- **Wo es laut Primärquellen systematisch bricht:**
  - **Fan Traps (1:n:m-Joins) & Chasm Traps (Multi-Fact-Joins über gemeinsame Dimension):** Das generierte SQL läuft fehlerfrei durch, multipliziert aber Kennzahlen stillschweigend (z. B. Auftragssumme × Anzahl Positionen oder Umsatz × Support-Tickets).
  - **Plausible Falsehoods (Schema-, Spalten- & Join-Halluzinationen):** Ohne eindeutige Metadaten und Schlüssel erfindet das LLM falsche Join-Bedingungen oder wählt semantisch unpassende Betrags-/Datumsspalten; das fertige Chart sieht professionell aus, ist aber fachlich falsch.
  - **Metric Drift & Nicht-Determinismus:** Leicht umformulierte Fragen liefern unterschiedliche Filter, Storno-Behandlungen oder Aggregationspfade.
  - **OLTP-Überlastung & Kostenexplosion:** Ungefilterte analytische Full-Table-Scans durch Agenten gefährden produktive Transaktionsdatenbanken und sprengen Latenz- oder Compute-Budgets.
  - **Sicherheits- & Datenschutzrisiken:** Direkter Zugriff auf Rohdaten ohne kuratierte Views und RLS exponiert PII oder unberechtigte Mandantendaten im LLM-Kontext.

---

## 4. Kurze Einordnung für diesen Stack (`homelab-2-data-iac`)

Im hiesigen Repository (`AGENTS.md`) besteht der Kern-Stack aus **`inkasso-pg` (PostgreSQL als Quell-/OLTP-Datenbank)** und dem analytischen Layer aus **DuckDB + Parquet + dbt** (orchestriert via Dagu auf VM 103).

Aus den recherchierten Primärquellen ergeben sich für genau diesen Zuschnitt drei direkte Schlussfolgerungen (ohne künftige Architektur-Entscheidungen vorwegzunehmen):

1. **Die bestehende Trennung OLTP vs. analytischer Layer ist bereits die wichtigste Grundvoraussetzung:** Ein potenzieller Talk-to-your-Data- oder GenUI-Baustein sollte **nicht** direkt auf `inkasso-pg` (3NF/OLTP) abfragen, sondern ausschließlich auf kuratierten, über **dbt** gebauten und getesteten **Gold-Marts (DuckDB/Parquet)** – abgesichert über Read-Only-Zugriff und Least-Privilege-Rollen.
2. **Die „Determinismus-Grenze“ aus `AGENTS.md` entspricht exakt den Enterprise-Best-Practices:** Salden, Stornos, Status-Mappings und Fach-Invarianten gehören weiterhin deterministisch in dbt-SQL und automatisierte Tests – nicht in LLM-generiertes Ad-hoc-SQL. Ein Star Schema (oder pro klarer Fachfrage eng geschnittene Mart-Views) in DuckDB/Parquet liefert dabei bereits sehr hohe Scan-Geschwindigkeit ohne schwergewichtiges Cloud-DWH.
3. **Der fehlende Baustein für zuverlässiges Talk-to-your-Data wäre kein neues DWH, sondern ein schlanker Semantic-/Kontext-Layer:** Gepflegte dbt-`schema.yml`-Dokumentation (Tabellen-/Spaltenbeschreibungen, Grain, Schlüsselbeziehungen, Tests) legt dafür bereits das Fundament. Darauf ließe sich perspektivisch – je nach gewünschtem Betriebsaufwand – entweder ein leichtgewichtiges All-in-One-Tool mit DuckDB-/dbt-Anbindung (z. B. Wren AI, Lightdash, Vanna 2.0 oder Metabase) oder ein schlanker MCP- + deklarativer Chart-Spec-Ansatz (Vega-Lite/ECharts) aufsetzen, ergänzt um eine kleine Sammlung verifizierter Golden Queries als Benchmark.

---

## Quellenverzeichnis (Primärquellen)

- **Databricks AI/BI & Genie:** [Curate an effective Genie Agent / Best Practices](https://docs.databricks.com/en/genie/best-practices.html) · [Databricks Documentation](https://docs.databricks.com/)
- **Snowflake Cortex Analyst & Snowflake Intelligence:** [Snowflake Documentation](https://docs.snowflake.com/)
- **Looker Conversational Analytics:** [Overview](https://cloud.google.com/looker/docs/conversational-analytics-overview) · [LookML Data Agents](https://cloud.google.com/looker/docs/create-and-manage-data-agents-lookml-dashboards) · [Explore Data Agents](https://cloud.google.com/looker/docs/create-and-manage-explore-data-agents) · [Query an Explore in Natural Language](https://cloud.google.com/looker/docs/query-explore-natural-language)
- **dbt Semantic Layer, MetricFlow & MCP:** [dbt Semantic Layer Overview](https://docs.getdbt.com/docs/use-dbt-semantic-layer/sl-overview) · [MetricFlow Introduction](https://docs.getdbt.com/docs/build/metricflow-introduction) · [dbt MCP Server](https://docs.getdbt.com/docs/dbt-ai/about-mcp)
- **Wren AI:** [Wren AI Documentation](https://docs.getwren.ai) · [GitHub: Canner/WrenAI](https://github.com/Canner/WrenAI)
- **Lightdash:** [Lightdash Documentation](https://docs.lightdash.com) · [GitHub: lightdash/lightdash](https://github.com/lightdash/lightdash)
- **Metabase:** [Metabase Documentation](https://www.metabase.com/docs/latest) · [GitHub: metabase/metabase](https://github.com/metabase/metabase)
- **Apache Superset:** [Apache Superset Documentation](https://superset.apache.org/docs/intro) · [GitHub: apache/superset](https://github.com/apache/superset)
- **Vanna 2.0:** [GitHub: vanna-ai/vanna](https://github.com/vanna-ai/vanna) · [Vanna Documentation](https://vanna.ai)
- **Cube:** [Cube Documentation](https://cube.dev/docs) · [GitHub: cube-js/cube](https://github.com/cube-js/cube)
- **Hex, Omni & GoodData:** [Hex Documentation](https://learn.hex.tech/) · [Omni Documentation](https://docs.omni.co/) · [GoodData Documentation](https://www.gooddata.com/docs)
- **Generative UI Frameworks, Protokolle & Chart-Specs:** [Vercel AI SDK – Generative UI](https://ai-sdk.dev/docs/ai-sdk-ui/generative-user-interfaces) · [CopilotKit Docs](https://docs.copilotkit.ai/) · [AG-UI Protocol](https://ag-ui.com) · [GitHub: ag-ui-protocol/ag-ui](https://github.com/ag-ui-protocol/ag-ui) · [Model Context Protocol](https://modelcontextprotocol.io) · [GitHub: modelcontextprotocol/ext-apps (MCP Apps)](https://github.com/modelcontextprotocol/ext-apps) · [Thesys Docs](https://docs.thesys.dev) · [Vega-Lite](https://vega.github.io/vega-lite/) · [Apache ECharts](https://echarts.apache.org/)
