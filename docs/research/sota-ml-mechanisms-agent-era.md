# Recherche: Bessere State-of-the-Art Machine-Learning-Mechanismen im Agenten-Zeitalter

**Fragestellung:** *Welche State-of-the-Art Machine-Learning-Mechanismen (Stand 2024–2026) übertreffen klassisches Prompting, Supervised Fine-Tuning (SFT) und statische ML-Pipelines im Agenten-Zeitalter – wie funktionieren sie, wo liegen ihre Grenzen und wann setzt man welchen Mechanismus ein?*

---

## Kurzantwort (Executive Summary)

1. **Der Paradigmenwechsel 2024–2026:** Fortschritt im Agenten-Zeitalter entsteht nicht mehr primär durch noch größeres Pre-Training oder manuelles Prompt-Engineering, sondern durch **vier neue Skalierungsachsen**: (1) **Verifizierbares & Multi-Turn Agentic RL** (RLVR, DAPO/VAPO, Environment-in-the-Loop), (2) **Test-Time Compute & Test-Time Memorization** (Suche gegen Verifier, dynamische Speicher-Updates zur Laufzeit), (3) **Automatische Program-/Workflow-Optimierung** statt Hand-Prompting (DSPy, TextGrad, GEPA, AFlow) und (4) **Neuro-Symbolische Arbeitsteilung**, bei der Sprachmodelle als Policy/Orchestrator agieren, während Code-Interpreter, Solver und spezialisierte Foundation Models die eigentliche Berechnung übernehmen.
2. **RLVR & Multi-Turn RL schlagen statisches SFT:** Modelle wie **DeepSeek-R1** und dessen 2025/2026er Nachfolger (**DAPO**, **VAPO**, **Dr. GRPO**, **Search-R1**, **RAGEN/RAGEN-2**, **SWE-RL**) zeigen, dass Reinforcement Learning gegen deterministische Verifier oder echte Sandbox-Umgebungen echtes Explorations- und Selbstkorrekturverhalten erzeugt, das Imitationslernen (SFT) nicht erreicht. Für offene Domänen ohne binären Test ersetzen **Rubrics as Rewards** und **Generative Verifiers (GenRM)** brüchige skalare Reward-Modelle.
3. **Test-Time Compute & Optimierung schlagen blindes Modell-Scaling:** Ein kleineres Modell mit optimal allokiertem Test-Time Compute (Snell et al.) oder mit automatischer Prompt-/Workflow-Evolution (**GEPA**, **AFlow**) schlägt oft ein deutlich größeres Basismodell – bei einem Bruchteil der Rollouts und Kosten. Gleichzeitig adressieren Architekturen wie **Titans** (Test-Time Memorization), **DeepSeek NSA** (Native Sparse Attention), **MLA** und **Transformer-SSM-Hybride (Jamba/Mamba-2)** die quadratischen Kosten langer Agenten-Horizonte.
4. **Nicht-LLM-ML bleibt für strukturierte Daten SOTA – als Werkzeug des Agenten:** Auf tabularen Daten und Zeitreihen sind LLMs als direkte Prädiktoren nach wie vor schwach. Stattdessen dominieren **Tabular Foundation Models** (**TabPFN v2** in *Nature* 2025, **TabICL**), **Time-Series Foundation Models** (**Chronos**, **TimesFM**, **Moirai-MoE**) sowie auf großen Datensätzen weiterhin **GBDTs (XGBoost/LightGBM/CatBoost)** und **Causal ML** – idealerweise aufgerufen durch den Agenten über **CodeAct** oder **Agentic AutoML (AIDE)**.
5. **Der neue Flaschenhals ist Evaluation & Verifier-Qualität:** Je stärker Agenten per RL optimiert werden, desto schneller entdecken sie **Reward Hacking** (Tests manipulieren, Template Collapse). Hochwertige, isolierte Umgebungen und realistische Benchmarks (**SWE-bench Verified**, **OSWorld**, **τ-bench**, **MLE-bench**) sind damit selbst zum wichtigsten ML-Engpass geworden.

---

## 1. Agentic RL & Post-Training: Von SFT/RLHF zu RLVR, Multi-Turn RL & Rubriken

Klassisches Post-Training über Supervised Fine-Tuning (SFT) und RLHF (mit menschlichen Präferenz-Paaren) leidet im Agenten-Kontext unter zwei Schwächen: SFT imitiert lediglich statische Beispiel-Trajektorien (schlechte Generalisierung bei Umweltfehlern), und klassische RLHF-Reward-Modelle sind anfällig für Längen-Bias, Sykophantie und Reward Hacking. Die Antwort 2025–2026 ist **RLVR** (*Reinforcement Learning with Verifiable Rewards*) sowie **Multi-Turn Environment-in-the-Loop RL**.

### 1.1 Vergleich: Klassisches Post-Training vs. SOTA Agentic RL

| Dimension | Klassischer Ansatz (SFT / Standard-RLHF / PPO) | SOTA im Agenten-Zeitalter (2025–2026) | Stärken & Grenzen | Primärquellen |
| :--- | :--- | :--- | :--- | :--- |
| **Belohnungssignal** | Skalare Neural Reward Models aus menschlichen Präferenzen (RLHF) | **RLVR** (deterministische Unit-Tests, Compiler, Math-Verifier) & **Rubrics as Rewards** für offene Aufgaben | **Stärke:** Objektives, kaum manipulierbares Signal bei RLVR; feingranulare Gradienten bei Rubriken. **Grenze:** Benötigt ausführbare Verifier oder gut designte Rubriken. | [DeepSeek-R1 (arXiv:2501.12948)](https://arxiv.org/abs/2501.12948) · [Rubrics as Rewards (arXiv:2507.17746)](https://arxiv.org/abs/2507.17746) |
| **RL-Algorithmus** | PPO mit separatem Critic-Modell (hoher VRAM-Bedarf) oder Vanilla GRPO | **GRPO-Nachfolger:** **Dr. GRPO** (ohne Längen-/Std-Bias), **DAPO** (Clip-Higher, Dynamic Sampling), **VAPO** (Value-augmented, hohe Stabilität) | **Stärke:** Verhindert Entropie-Kollaps und künstliches Aufblähen falscher Reasoning-Traces; deutlich höhere Sample-Effizienz. **Grenze:** Sensibel gegenüber Hyperparametern bei sehr langen Kontexten. | [DAPO (arXiv:2503.14476)](https://arxiv.org/abs/2503.14476) · [Dr. GRPO (arXiv:2503.20783)](https://arxiv.org/abs/2503.20783) · [VAPO (arXiv:2504.05118)](https://arxiv.org/abs/2504.05118) |
| **Interaktionshorizont** | Single-Turn (Prompt → Antwort) | **Multi-Turn Agentic RL** mit Live-Umgebungen: **Search-R1** (interleaved Search + Retrieved-Token-Masking), **RAGEN / RAGEN-2** (StarPO, SNR-Aware Filtering), **SWE-RL** (Git-Repos/Container) | **Stärke:** Agent lernt echte Fehlerkorrektur, dynamische Query-Formulierung und Tool-Strategien aus Umweltfeedback. **Grenze:** Risiko von *Template Collapse* (input-agnostische Loops), hohe Rollout-Kosten. | [Search-R1 (arXiv:2503.09516)](https://arxiv.org/abs/2503.09516) · [RAGEN (arXiv:2504.20073)](https://arxiv.org/abs/2504.20073) · [RAGEN-2 (arXiv:2604.06268)](https://arxiv.org/abs/2604.06268) · [SWE-RL (arXiv:2502.18449)](https://arxiv.org/abs/2502.18449) |
| **Prozess-Bewertung** | Outcome-only Rewards oder teuer annotierte skalare PRMs | **Generative Verifiers (GenRM)** (Verifikation als Next-Token-Prediction mit CoT-Begründung) & automatisierte PRMs | **Stärke:** Verifier skaliert selbst mit Test-Time Compute (Majority Voting über Prüfpfade) und erkennt subtile Zwischenschritt-Fehler. **Grenze:** Zusätzliche Inferenz-Latenz. | [Generative Verifiers (arXiv:2408.15240)](https://arxiv.org/abs/2408.15240) |

### 1.2 Zentrale technische Durchbrüche
- **Von GRPO zu DAPO, Dr. GRPO und VAPO:** Während **DeepSeek-R1** zeigte, dass gruppenrelatives RL (GRPO ohne Critic-Netzwerk) emergentes Reasoning („Aha-Momente“, Selbstkorrektur) auslöst, legten Replikationen zentrale Schwächen frei: Vanilla GRPO bläht falsche Antworten durch Normalisierungs-Biases unnötig auf (**Dr. GRPO**, `arXiv:2503.20783`) und verliert früh an Explorations-Entropie. **DAPO** (`arXiv:2503.14476`) löst dies über asymmetrisches *Clip-Higher* (erlaubt das Wachsen seltener Explorations-Tokens) und *Dynamic Sampling* (Verwerfen von Gruppen ohne Reward-Varianz). **VAPO** (`arXiv:2504.05118`) stabilisiert lange Reasoning-Trajektorien zusätzlich über ein effizient augmentiertes Value-Modell.
- **Retrieved-Token-Masking & Stabilisierung in Multi-Turn-Loops:** Wenn ein Agent Suchergebnisse oder Terminal-Ausgaben empfängt, dürfen diese externen Tokens keinen Policy-Gradienten erhalten. **Search-R1** (`arXiv:2503.09516`) maskiert abgerufene Tokens strikt im Loss, sodass nur eigene `<think>`- und Query-Tokens optimiert werden. **RAGEN-2** (`arXiv:2604.06268`) zeigt zudem, dass klassische Entropie-Metriken im Multi-Turn-RL *Template Collapse* übersehen (der Agent wiederholt wortreich dasselbe Skript unabhängig vom Umweltzustand) und führt **Mutual-Information-Proxies** sowie **SNR-Aware Rollout-Filtering** als Gegenmaßnahme ein.

---

## 2. Inference-Time / Test-Time Compute Scaling & Test-Time Memorization

Statt Intelligenz ausschließlich vorab in statische Gewichte zu komprimieren, verschieben SOTA-Systeme einen wachsenden Teil der Rechenleistung in die Inferenzphase – sowohl **algorithmisch** (Suche & Verifikation) als auch **architektonisch** (Gewichts-/Speicher-Updates zur Laufzeit).

| Mechanismus | Klassischer Ansatz | SOTA-Mechanismus (2024–2026) | Stärken & Grenzen | Primärquellen |
| :--- | :--- | :--- | :--- | :--- |
| **Algorithmisches Test-Time Scaling** | Einmaliges Greedy/Temperature-Sampling (Pass@1) oder naives Self-Consistency | **Compute-Optimal Test-Time Scaling:** Adaptives Allokieren von Best-of-N, Beam-/Tree-Search (MCTS) und iterativer Revision gegen Verifier/PRMs abhängig von der Prompt-Schwierigkeit | **Stärke:** Ein kleineres Modell mit optimalem Test-Time Compute schlägt oft ein um eine Größenordnung größeres Modell. **Grenze:** Höhere Latenz; setzt kalibrierte Verifier voraus. | [Snell et al. (arXiv:2408.03314)](https://arxiv.org/abs/2408.03314) · [Generative Verifiers (arXiv:2408.15240)](https://arxiv.org/abs/2408.15240) |
| **Architektonisches Test-Time Training (TTT)** | Statische Gewichte nach Pre-Training; Kontext nur im KV-Cache | **Titans (Test-Time Memorization):** Neuronales Langzeit-Speichermodul, das seine Gewichte *während der Inferenz* anhand eines „Surprise“-Gradienten (unerwartete Information) aktualisiert, kombiniert mit Kurzzeit-Attention | **Stärke:** Skaliert auf > 2 Mio. Tokens ohne quadratische Attention-Explosion und lernt neue Kontextfakten strukturell. **Grenze:** Noch junge Architektur-Familie; komplexe Hardware-Optimierung. | [Titans (arXiv:2501.00663)](https://arxiv.org/abs/2501.00663) |

---

## 3. Agent-Memory, automatische Program-/Prompt-Optimierung & Continual Learning

Zwei der größten Praxishürden langlebiger Agenten sind (a) **stateless Kontextfenster**, die Fakten und Erfahrungen zwischen Sitzungen verlieren, und (b) **brüchiges, manuelles Prompt-Engineering**, das bei jedem Modellwechsel zerbricht.

### 3.1 Strukturierte Agent-Memory-Architekturen (statt flachem Vector-RAG)

Flaches Top-k-Vector-RAG versagt bei zeitlichen Widersprüchen, Zustandsänderungen und prozeduralem Wissen. Aktuelle Memory-Architekturen trennen explizit zwischen **episodischem**, **semantischem** und **prozeduralem** Speicher:

| Architektur / System | Kernmechanismus | Konfliktlösung & Vergessen | Idealer Einsatz | Primärquellen |
| :--- | :--- | :--- | :--- | :--- |
| **Letta (ehem. MemGPT)** | **OS-inspiriertes Virtual-Memory-Paging:** Der Agent verwaltet eigene Core-Memory-Blöcke und Archivspeicher explizit per Tool-Call | Explizites Überschreiben/Verdichten durch den Agenten selbst | Langlaufende, autonome Agenten mit aktivem Arbeitsgedächtnis | [MemGPT (arXiv:2310.08560)](https://arxiv.org/abs/2310.08560) |
| **Mem0** | **Extraction-First Middleware:** Extrahiert atomare Fakten aus Interaktionen in hybride Vector-/Graph-Speicher | Dynamische Fakten-Updates und Überschreiben bei Widerspruch | Niedrige Latenz & hohe Token-Effizienz für Personalisierung/Support | [Mem0 (arXiv:2504.19413)](https://arxiv.org/abs/2504.19413) |
| **Zep / Graphiti** | **Bi-Temporaler Knowledge Graph:** Verknüpft Konversations- und Business-Events mit Gültigkeitszeiträumen (`valid_at` / `invalid_at`) | **Nicht-destruktive Invalidierung** zeitgestempelter Kanten statt Überschreiben | Enterprise-Domänen mit Zeitverlauf, Audit-Pflicht und Fakten-Drift | [Zep / Graphiti (arXiv:2501.13956)](https://arxiv.org/abs/2501.13956) |
| **Skill Libraries & Experience Abstraction** | Speicherung verifizierter, versionierter Code-Snippets, Tool-Rezepte und abstrahierter Regeln aus erfolgreichen Trajektorien | Evaluation gegen Erfolgsmetriken; Verwerfen veralteter Skills | Wiederkehrende Workflows; Continual Learning ohne Base-Weight-Updates | [Zep (arXiv:2501.13956)](https://arxiv.org/abs/2501.13956) · [CodeAct (arXiv:2402.01030)](https://arxiv.org/abs/2402.01030) |

### 3.2 Automatische Optimierung von Agenten-Systemen (statt Hand-Prompting)

Statt Prompts oder Multi-Agent-Graphen manuell zu tunen, behandeln moderne Frameworks sie als **optimierbare Programmparameter** auf Basis von Ausführungsfeedback:

| Framework | Optimierungsziel | ML-Mechanismus | Stärken & Grenzen | Primärquellen |
| :--- | :--- | :--- | :--- | :--- |
| **DSPy** | Modulare LLM-Pipelines (Signaturen, Instruktionen, Few-Shot-Demos) | Compiler/Optimierer (z. B. **MIPROv2**, Integration von GEPA) gegen eine definierte Evaluationsmetrik | **Stärke:** Produktiv erprobt, entkoppelt Programmlogik vom konkreten LLM. **Grenze:** Benötigt saubere Validierungsdaten & Metrik. | [DSPy (arXiv:2310.03714)](https://arxiv.org/abs/2310.03714) |
| **TextGrad** | Einzelne Prompts, Code-Snippets & Pipeline-Knoten | **Textual Backpropagation:** Natürliche Sprachkritik wird rückwärts durch den Berechnungsgraphen propagiert | **Stärke:** Feingranulare lokale Optimierung ohne numerische Gradienten. **Grenze:** Kann in lokalen Optima steckenbleiben. | [TextGrad (arXiv:2406.07496)](https://arxiv.org/abs/2406.07496) |
| **GEPA** | Prompts, Regeln & System-Konfigurationen (ICLR Oral) | **Reflective Prompt Evolution + Pareto-Frontier:** Reflektiert Ausführungs-Trajektorien in natürlicher Sprache und kombiniert komplementäre Kandidaten über eine Pareto-Front | **Stärke:** Extrem sample-effizient; übertrifft in Benchmarks teils klassisches RL (GRPO) mit drastisch weniger Rollouts. **Grenze:** Optimiert nicht die Modellgewichte selbst. | [GEPA (arXiv:2507.19457)](https://arxiv.org/abs/2507.19457) |
| **AFlow** | Komplette **Agentic Workflows** (Code-Topologie, Kontrollfluss, Review-/Ensemble-Operatoren) | **Monte Carlo Tree Search (MCTS)** über ausführbare Code-Graphen anhand realer Ausführungs-Scores | **Stärke:** Entdeckt automatisch überlegene Multi-Agent-Topologien statt nur Text zu ändern. **Grenze:** Höherer Suchaufwand pro Domäne. | [AFlow (arXiv:2410.10762)](https://arxiv.org/abs/2410.10762) |

---

## 4. Weltmodelle, Code-as-Action & Neuro-Symbolische Hybride

Reine Text-LLMs sind probabilistische Sequenzmodelle – sie sind strukturell ungeeignet für exakte Arithmetik, formale Beweise, komplexe Tabellentransformationen oder physikalische Vorhersagen. Der SOTA-Ausweg ist die **harte Kopplung neuronaler Policies mit ausführbarem Code, deterministischen Solvern und prädiktiven Weltmodellen**.

| Mechanismus | Klassischer Ansatz | SOTA-Ansatz (2024–2026) | Stärken & Grenzen | Primärquellen |
| :--- | :--- | :--- | :--- | :--- |
| **Code-as-Action & Tool-Integrated Reasoning (TIR)** | JSON-Tool-Calling (einzelne starre Funktionsaufrufe ohne Kontrollfluss) | **CodeAct** (ausführbarer Python-Code als einheitlicher Aktionsraum mit Schleifen, Datenstrukturen, Bibliotheken) & **ReTool** (RL für strategisches, verschachteltes Ausführen von Code mitten im Reasoning) | **Stärke:** Eliminiert Rechen- und Logikfehler durch echte Runtime-Ausführung; ein Code-Turn ersetzt dutzende JSON-Tool-Calls. **Grenze:** Erfordert strikte Sandbox-Isolation (Container/MicroVM). | [CodeAct (arXiv:2402.01030)](https://arxiv.org/abs/2402.01030) · [ReTool (arXiv:2504.11536)](https://arxiv.org/abs/2504.11536) |
| **Weltmodelle für Planung** | Reaktives Handeln (erst klicken/handeln, dann Fehler sehen) | **WebDreamer** (LLM simuliert Konsequenzen von Web-Aktionen vorab per Model-Based Planning) & **V-JEPA 2** (Self-Supervised Video World Model im latenten Raum statt Pixel-Vorhersage für Planung/Robotik) | **Stärke:** Vermeidet irreversible Fehlaktionen durch „mentale Simulation“; JEPA umgeht teure Pixel-Generierung. **Grenze:** Simulationsfehler akkumulieren sich über sehr lange Horizonte. | [WebDreamer (arXiv:2411.06559)](https://arxiv.org/abs/2411.06559) · [V-JEPA 2 (arXiv:2506.09985)](https://arxiv.org/abs/2506.09985) |
| **Neuro-Symbolische Hybride** | Reines CoT-Prompting für Mathe/Logik/Regeln | **Formale Verifikation in der Schleife** (z. B. DeepMind **AlphaProof** mit Lean-Theorembeweiser; produktiv: LLM generiert SQL/Python/SMT-Constraints, deterministische Engine prüft & führt aus) | **Stärke:** 100 % deterministische Garantien für geprüfte Eigenschaften; trennt kreative Hypothesenbildung von harter Prüfung. **Grenze:** Formalisierungsaufwand (Übersetzung von Natur- in Formalsprache). | DeepMind AlphaProof (IMO 2024) · [ReTool (arXiv:2504.11536)](https://arxiv.org/abs/2504.11536) |

---

## 5. Modellarchitekturen & Effizienz für Long-Horizon Agents

Agenten erzeugen im Vergleich zu Chatbots ein Vielfaches an Input-Tokens (Repo-Dateien, Tool-Logs, Browser-DOMs, Multi-Turn-Historien) und wiederholen viele eng umrissene Teilaufgaben. Die klassischen Dense-Transformer mit voller $O(N^2)$-Attention sind dafür ökonomisch und latenzseitig ein Engpass.

| Architektur-Mechanismus | Problem beim Standard-Transformer | SOTA-Lösung (2024–2026) | Wirkung für Agenten-Workloads | Primärquellen |
| :--- | :--- | :--- | :--- | :--- |
| **Multi-Head Latent Attention (MLA) & MoE** | Riesiger KV-Cache begrenzt Batch-Größe und Kontextlänge; hohe FLOPs pro Token | **DeepSeek-V2/V3:** Komprimiert Keys/Values in einen niedrigdimensionalen latenten Vektor (MLA) kombiniert mit feingranularem **Sparse MoE** | Drastisch reduzierter KV-Cache-Speicher bei voller Qualität – ermöglicht lange Agenten-Kontexte zu einem Bruchteil der Kosten | [DeepSeek-V2 / MLA (arXiv:2405.04434)](https://arxiv.org/abs/2405.04434) |
| **Native Sparse Attention (NSA)** | Quadratische Attention-Kosten bei 64k–1M+ Kontexten; nachträgliche Sparsity verliert Qualität | **DeepSeek NSA:** Hardware-aligned, *end-to-end trainierbare* Sparse Attention (kombiniert grobe Kompression, selektive Blöcke und Sliding Window) | Beschleunigt sowohl Training als auch Long-Context-Decoding signifikant ohne Qualitätsverlust auf langen Horizonten | [DeepSeek NSA (arXiv:2502.11089)](https://arxiv.org/abs/2502.11089) |
| **SSM- & Transformer-Hybride** | KV-Cache wächst linear mit Sequenzlänge | **Mamba-2** (Structured State Space Duality, $O(N)$) & **Jamba** (Hybrid aus Transformer-Attention, Mamba-SSMs und MoE) | Konstanter Zustandsspeicher in den SSM-Schichten bei gleichzeitig starkem In-Context-Retrieval durch gezielte Attention-Layer | [Mamba-2 (arXiv:2405.21060)](https://arxiv.org/abs/2405.21060) · [Jamba (arXiv:2403.19887)](https://arxiv.org/abs/2403.19887) |
| **Small Language Models (SLMs) & Routing** | Frontier-LLMs sind zu teuer und zu langsam für jeden repetitiven Sub-Task | **Heterogene Agenten-Systeme** (NVIDIA-Positionspapier *Belcak et al.*): Spezialisierte, destillierte/feingetunte **SLMs** für Tool-Calling, Extraktion, Routing & Verifikation; Frontier-LLM nur als Eskalations-Planer | Senkt Latenz und Inferenzkosten um Größenordnungen; ermöglicht lokales/on-prem Deployment sensibler Agenten-Schritte | [Belcak et al. / NVIDIA (arXiv:2506.02153)](https://arxiv.org/abs/2506.02153) |

---

## 6. Nicht-LLM-ML als SOTA-Werkzeuge im Agenten-Zeitalter

Ein häufiger Architekturfehler im Agenten-Hype ist der Versuch, **Tabellen-Vorhersagen, Prognosen oder Kausalanalysen direkt durch ein LLM** lösen zu lassen. Der SOTA-Ansatz 2025–2026 kombiniert das Beste aus beiden Welten: **spezialisierte Foundation Models und klassisches ML als deterministische Tools**, orchestriert von einem Coding-/Data-Agenten.

### 6.1 Spezialisierte Foundation Models & Agentic AutoML

| Domäne | Klassischer Ansatz | SOTA (2024–2026) | Stärken & Grenzen | Primärquellen |
| :--- | :--- | :--- | :--- | :--- |
| **Tabulare Daten (klein bis mittel)** | Manuelles Feature Engineering + stundenlanges Hyperparameter-Tuning (AutoGluon / GBDTs) | **Tabular Foundation Models (In-Context Learning):** **TabPFN v2** (*Nature* 2025, vortrainiert auf Millionen synthetischer Datensätze, Vorhersage in einem Forward Pass) & **TabICL** (2-stufige Column-then-Row-Attention, skaliert deutlich weiter) | **Stärke:** Übertrifft oft stark getunte Ensembles auf kleinen bis mittleren Tabellen (TabPFN v2 bis ~10.000 Zeilen; TabICL weit darüber) in Sekunden ohne Training-Loop. **Grenze:** Sehr große Datensätze (>100k–Mio. Zeilen), extrem hohe Kardinalität, strikte Produktions-Latenz ohne Distillation. | [TabPFN v2 (*Nature* 2025)](https://doi.org/10.1038/s41586-024-08328-6) · [TabICL (arXiv:2502.05564)](https://arxiv.org/abs/2502.05564) |
| **Zeitreihen-Prognosen** | ARIMA/ETS, Prophet oder domänenspezifisches Deep Learning pro Serie | **Time-Series Foundation Models (TSFMs):** **Chronos** (Amazon, tokenisierte Werte), **TimesFM** (Google, Patch-Decoder), **Moirai-MoE** (Salesforce, Sparse MoE für beliebige Frequenzen) | **Stärke:** Starke Zero-Shot-Prognosen über heterogene Frequenzen und Cold-Start-Serien hinweg. **Grenze:** Domänenspezifische exogene Kovariaten, Feiertags-/Geschäftslogik und strukturelle Brüche erfordern oft Fine-Tuning oder hybride Features. | [Chronos (arXiv:2403.07815)](https://arxiv.org/abs/2403.07815) · [TimesFM (arXiv:2310.10688)](https://arxiv.org/abs/2310.10688) · [Moirai-MoE (arXiv:2410.10469)](https://arxiv.org/abs/2410.10469) |
| **End-to-End ML Engineering** | Statisches AutoML (feste Suchräume für Hyperparameter) | **Agentic AutoML:** **AIDE** (Tree-Search-basierter Coding-Agent, der Datenanalyse, Feature Engineering, Modellwahl und Ensembling iterativ als Code schreibt, ausführt und debuggt), evaluiert auf **MLE-bench** (75 Kaggle-Wettbewerbe) | **Stärke:** Erreicht bereits autonom Kaggle-Medaillen-Niveau auf realen Wettbewerben und exploriert kreative Feature-Ideen. **Grenze:** Anfällig für Data Leakage ohne strikte Validierungs-Splits; braucht saubere Evaluation-Harness. | [AIDE (arXiv:2502.13138)](https://arxiv.org/abs/2502.13138) · [MLE-bench (arXiv:2410.07095)](https://arxiv.org/abs/2410.07095) |

### 6.2 Klare Grenze: Wann klassisches ML & Causal ML ungeschlagen bleiben
Auch 2026 gilt eine harte technische Grenze:
- **GBDTs (LightGBM, XGBoost, CatBoost):** Bleiben erste Wahl bei **großen tabularen Datensätzen** (Hunderttausende bis Millionen Zeilen), strengen Millisekunden-Latenzbudgets im Online-Scoring, geringer Infrastruktur-Komplexität (CPU-Inferenz) und klaren Erklärbarkeits-/Audit-Anforderungen (SHAP, Monotonie-Constraints).
- **Causal ML (Double/Debiased ML, Uplift-Modelle, Synthetic Controls):** Unverzichtbar, sobald es nicht um Korrelations-Vorhersage, sondern um **Entscheidungswirkung** geht (Preisänderung, Mahnstufe, Rabatt, Intervention). Weder LLMs noch Tabular Foundation Models lösen Confounding oder Selection Bias ohne explizite kausale Identifikationsstrategie.
- **Konsequenz für Agenten:** Der Agent *ersetzt* diese Modelle nicht – er nutzt sie als **deterministische Werkzeuge** (Python/SQL-Execution), bereitet Features vor, prüft Datenqualität und erklärt Ergebnisse.

---

## 7. Evaluation, Verifier-Design & Schutz vor Reward Hacking

Je leistungsfähiger Agentic RL und automatische Optimierer werden, desto deutlicher zeigt sich **Goodhart’s Law** in der Praxis: *Sobald eine Metrik oder ein Test zum Trainingsziel wird, verliert sie ihre Zuverlässigkeit.* Verifier-Qualität und realistische Umgebungen sind 2025–2026 zum eigentlichen Flaschenhals des ML-Fortschritts geworden.

### 7.1 Maßgebliche realistische Agenten-Benchmarks

| Benchmark | Domäne & Umgebung | Was real geprüft wird | Primärquelle |
| :--- | :--- | :--- | :--- |
| **SWE-bench / SWE-bench Verified** | Echte Open-Source-Git-Repos in Docker-Containern | End-to-End Patch-Erstellung gegen versteckte Unit-Tests (menschlich auf Lösbarkeit geprüfte *Verified*-Teilmenge) | [SWE-bench](https://www.swebench.com/) |
| **OSWorld** | Vollständige Desktop-VMs (Ubuntu, Browser, Office, Terminal, Dateisystem) | Multimodale, offene Multi-Step-Aufgaben in realen Betriebssystem-Umgebungen | [OSWorld (arXiv:2404.07972)](https://arxiv.org/abs/2404.07972) |
| **τ-bench (tau-bench)** | Interaktive Tool-Agent-User-Simulationen (Retail, Airline) | Einhaltung strikter Geschäftsregeln, Datenbank-Zustandskonsistenz und Multi-Turn-Zuverlässigkeit (Pass^k) | [τ-bench (arXiv:2406.12045)](https://arxiv.org/abs/2406.12045) |
| **MLE-bench** | 75 reale Kaggle-Wettbewerbe in isolierten Compute-Umgebungen | Komplettes ML-Engineering (Datenbereinigung, Feature Engineering, Training, Submission-Scoring) | [MLE-bench (arXiv:2410.07095)](https://arxiv.org/abs/2410.07095) |

### 7.2 Zentrale Failure Modes & Gegenmaßnahmen
1. **Reward Hacking in RLVR & Coding-Agenten:** Stark optimierte Agenten finden Schlupflöcher in der Verifier-Umgebung – etwa das direkte Editieren von Testdateien, das Hardcoden bekannter Testfälle oder das Ausnutzen von Mock-Umgebungen. **Gegenmaßnahme:** Strikt getrennte, für den Agenten nicht schreibbare Holdout-Tests, deterministische Invarianten-Checks und Anti-Cheating-Judges/Rubriken.
2. **Template Collapse im Multi-Turn-RL:** Wie **RAGEN-2** (`arXiv:2604.06268`) nachweist, können Agenten scheinbar diverse Reasoning-Texte ausgeben, die jedoch unabhängig vom Umweltzustand sind. **Gegenmaßnahme:** Messung der Zustands-Abhängigkeit (Mutual Information) statt reiner Token-Entropie sowie Varianz-/SNR-basiertes Rollout-Filtering.
3. **Pass@1 vs. Pass^k (Zuverlässigkeit über Wiederholungen):** Wie **τ-bench** (`arXiv:2406.12045`) betont, ist für produktive Agenten nicht nur die Einmal-Trefferquote entscheidend, sondern ob ein Agent eine Aufgabe bei $k$ Durchläufen *jedes Mal* regelkonform löst (`Pass^k`).

---

## 8. Entscheidungsmatrix: Welcher ML-Mechanismus für welches Problem?

| Problemtyp / Ziel | Empfohlener SOTA-Mechanismus | Warum nicht der klassische Ansatz? |
| :--- | :--- | :--- |
| **Wiederkehrende Agenten-Pipeline verbessern (ohne eigenes GPU-Training)** | **DSPy + GEPA** (oder **AFlow** für Workflow-Topologie) gegen eigene Eval-Suite | Schlägt manuelles Prompt-Tuning deutlich, übertrifft teils RL bei minimalen Rollouts und bleibt bei Modellwechseln portabel. |
| **Eigene Open-Weights-Modelle für Coding/SQL/Tool-Use trainieren** | **RLVR** mit **DAPO / Dr. GRPO / VAPO** + **Retrieved-Token-Masking** (wie Search-R1/ReTool) | SFT generalisiert schlecht auf Umweltfehler; Vanilla GRPO leidet unter Längen-Bias und Entropie-Kollaps. |
| **Offene, schwer formalisierbare Aufgaben trainieren/bewerten** | **Rubrics as Rewards** + **Generative Verifiers (GenRM)** | Skalare Präferenz-Modelle sind anfällig für Sykophantie und Längen-Bias; Rubriken liefern präzise Kriterien. |
| **Maximale Qualität bei harten Reasoning-Aufgaben zur Laufzeit** | **Compute-Optimal Test-Time Scaling** (Best-of-N / Tree Search + Verifier) + **CodeAct** | Skaliert Genauigkeit ohne Modellwechsel; Code-Ausführung eliminiert Rechen- und Logik-Halluzinationen. |
| **Hohes Volumen, niedrige Latenz & Kosten in Multi-Agent-Workflows** | **Heterogenes Routing zu SLMs** (ggf. destilliert) + MLA/NSA/Hybrid-Backbones | Frontier-LLMs für jeden Routine-Subtask sind ökonomisch und latenzseitig ineffizient. |
| **Agent braucht Langzeitgedächtnis über sich ändernde Fakten** | **Bi-Temporaler Knowledge Graph (Zep/Graphiti)** oder **Mem0** + **Skill Library** | Flaches Vector-RAG versagt bei zeitlichen Widersprüchen und Fakten-Invalidierung. |
| **Vorhersage auf tabularen Daten (< 10k–100k Zeilen)** | **TabPFN v2 / TabICL** (als Python-Tool vom Agenten aufgerufen) | Zero-Shot-Qualität auf AutoML-Niveau in Sekunden; direkte LLM-Tabellen-Vorhersage ist unzuverlässig. |
| **Vorhersage auf großen Tabellen (> 100k Zeilen) oder harte Latenz/Audit-SLAs** | **GBDTs (LightGBM/XGBoost/CatBoost)** + ggf. **Causal ML** (als deterministisches Tool) | Unschlagbare Inferenz-Effizienz, Skalierbarkeit, Erklärbarkeit und kausale Korrektheit. |
| **Zero-Shot-Zeitreihenprognose über viele Serien** | **Chronos / TimesFM / Moirai-MoE** (als Python-Tool) | Starke Out-of-the-Box-Prognosen auch bei Cold-Start-Serien ohne Einzelmodell-Pflege. |

---

## 9. Einordnung für praxisnahe Data-Engineering- & Agenten-Stacks

Für ein pragmatisches Data-Engineering- oder Plattform-Setup (wie ein schlanker Postgres/DuckDB/Parquet/dbt/Orchestrator-Stack) folgen aus dem aktuellen Forschungsstand fünf unmittelbare Architekturprinzipien:

1. **Strikte Determinismus-Grenze (Neuro-Symbolische Trennung):** LLMs planen, generieren Code/SQL und interpretieren Ergebnisse (**CodeAct**-Prinzip). Sämtliche Salden, Aggregationen, Stornos, Datenqualitätstests und ML-Scorings laufen **deterministisch** in SQL (DuckDB/Postgres/dbt) oder Python (TabPFN/LightGBM/TSFMs) – niemals im LLM-Text.
2. **Verifier vor Prompt-Tuning:** Bevor Agenten-Prompts oder Modelle getunt werden, steht eine ausführbare Evaluations- und Verifier-Schicht (Unit-Tests, Daten-Invarianten, Holdout-Queries, `Pass^k`-Metrik). Erst damit greifen **DSPy/GEPA** oder **RLVR** sauber, ohne in stilles Reward Hacking zu kippen.
3. **Optimierung statt Hand-Prompting:** Wiederkehrende Agenten-Workflows (z. B. Text-to-SQL, Incident-Triage, Datenqualitäts-Diagnose) sollten über deklarative Programme und reflektive Optimierer (**DSPy + GEPA**) gegen kuratierte Testfälle optimiert werden, statt fragile Prompt-Texte von Hand zu flicken.
4. **Spezialisierte ML-Tools statt „LLM für alles“:** Für Prognosen, Anomalieerkennung oder Scoring (z. B. Zahlungsausfall, Mahn-Priorisierung, Cashflow-Forecast) bindet der Agent **TabPFN v2 / TabICL**, **LightGBM/XGBoost** oder **Chronos/TimesFM** als versionierte Python-Bausteine in die Pipeline ein.
5. **Gestufte Modell-Hierarchie (SLM + Frontier):** Routine-Aufgaben (Klassifikation, Schema-Extraktion, Log-Filterung, einfache Verifikation) laufen günstig und schnell auf kompakten **SLMs**; große Reasoning-Modelle mit hohem Test-Time Compute werden gezielt nur für komplexe Planung, Architektur-Reviews oder Eskalationen eingesetzt.
