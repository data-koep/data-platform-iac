"""Kontrollierter Varianten-Runner (B/C) und Vergleichsmatrix für Issue #11."""

from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
import re
import resource
import sys
import tempfile
import threading
import time
import urllib.parse
from collections.abc import Callable, Sequence
from decimal import Decimal
from pathlib import Path
from typing import Any

import duckdb

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from evals.sql import run_eval, score_answers  # noqa: E402 -- Repo-Wurzel für direkte CLI-Aufrufe
from stacks.rag.embedder import FastEmbedder, HashNGramEmbedder  # noqa: E402 -- Repo-Wurzel
from stacks.rag.hybrid_index import HybridIndex  # noqa: E402 -- Repo-Wurzel
from stacks.rag.sql_gate import (  # noqa: E402 -- Repo-Wurzel
    GOLD,
    QueryResult,
    validate_readonly_sql,
)

ROOT = Path(__file__).resolve().parent
SCOPE_ERRORS = (ValueError, duckdb.Error, TimeoutError)
REQUEST_ERRORS = (OSError, http.client.HTTPException, RuntimeError, json.JSONDecodeError, KeyError)
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
FORBIDDEN_CORPUS_TOKENS = (
    "golden_sql",
    "draft_cases",
    "contrast",
    "issue-11-entscheidung",
    "dba_pg",
)
DBA_CONTENT_RE = re.compile(
    r"dba\.stackexchange\.com|\bpg_stat_activity\b|\bcreate\s+index\s+concurrently\b",
    re.IGNORECASE,
)
PARITY_KEYS = (
    "db_fingerprint",
    "questions_sha256",
    "model",
    "temperature",
    "max_tokens",
    "max_attempts",
    "timeout_s",
)
TELEMETRY_KEYS = (
    "duration_s",
    "total_tokens",
    "prompt_tokens",
    "completion_tokens",
    "total_sql_attempts",
    "peak_rss_mb",
    "cost_eur",
)
STATIC_GOLD_NOTES = (
    "Tabellenhinweise (dbt-Gold, schreibgeschützt):\n"
    "- fct_akten_stichtag: Tagesbestände je Akte/stichtag (restbetrag_eur = gesamt - getilgt).\n"
    "- fct_forderungen: Forderungsbeträge je Forderung und stichtag.\n"
    "- fct_forderungskomponenten: Offen/Getilgt je Forderung, tilgungsart, rang, stichtag.\n"
    "- fct_zahlungen: Bekannte Zahlungen je stichtag (buchungsdatum, storno_von_zahlung_id).\n"
    "- dim_adresse_scd2: Bitemporale Adresse (gueltig_ab/bis, stichtag/naechste_beobachtung).\n"
    "- int_aktensalden: Saldenänderungen je Akte inklusive Anfangsstand.\n"
    "- tilgungsrang_verletzungen: Festgestellte Verletzungen der Tilgungsreihenfolge.\n"
)
SYSTEM_RULES = (
    "Du beantwortest Fragen zur synthetischen Inkasso-Datenbank ausschließlich anhand der "
    "freigegebenen Daten.\n"
    "- Für DuckDB-SELECT antworte ausschließlich mit `SQL: <Abfrage>`.\n"
    "- Für die finale Antwort (oder Rückfrage/Datenlücke/Maskierung) nutze `ANTWORT: <Text>`.\n"
    "- Bei einer Zahlenfrage antworte nach `ANTWORT:` nur mit einer einzelnen Zahl ohne "
    "Tausendertrennzeichen. Als Dezimaltrennzeichen verwende Punkt oder Komma.\n"
    "- Erfinde niemals fehlende Zahlen, Stichtage oder maskierte Adressdaten.\n"
)

ChatFn = Callable[[list[dict[str, str]], int, float], tuple[str, int, int]]


def sha256_file(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _normalize_sql(text: str) -> str:
    collapsed = re.sub(r"\s+", " ", text.casefold()).strip().rstrip(";")
    return re.sub(r"\s*([(),=<>+\-])\s*", r"\1", collapsed)


def validate_loopback_url(base_url: str) -> tuple[str, int]:
    parsed = urllib.parse.urlparse(base_url)
    if parsed.scheme != "http" or parsed.username or parsed.password:
        raise ValueError("Nur lokales http:// ohne Zugangsdaten zulässig")
    if parsed.hostname not in LOOPBACK_HOSTS:
        raise ValueError(f"Nur Loopback-Endpunkte zulässig, erhalten: {parsed.hostname}")
    return parsed.hostname, parsed.port or 1234


def validate_corpus_path(corpus_path: Path) -> Path:
    """Prüft Korpuspfad, Manifest-Digest und Parquet-Inhalt fail-closed auf DBA-/Referenz-Leaks."""
    resolved = corpus_path.resolve(strict=True)
    lowered = resolved.as_posix().lower()
    if "/tests/" in lowered or any(tok in resolved.name.lower() for tok in FORBIDDEN_CORPUS_TOKENS):
        raise ValueError(f"Unzulässige Korpusquelle (mögliches Referenz-Leak): {corpus_path}")
    manifest_file = resolved.with_name("manifest.json")
    if manifest_file.is_file():
        manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
        expected = manifest.get("sha256")
        if not isinstance(expected, str) or sha256_file(resolved) != expected:
            raise ValueError(f"Korpus-Digest weicht vom Manifest ab: {manifest_file}")
    ref_sql = [
        _normalize_sql(str(c["sql"]))
        for c in score_answers.cases()
        if isinstance(c.get("sql"), str)
    ]
    with duckdb.connect(config={"threads": 1}) as conn:
        rows = conn.execute(
            "SELECT doc_id, source_url, body FROM read_parquet(?)", [str(resolved)]
        ).fetchall()
    if not rows:
        raise ValueError(f"Korpus enthält keine Einträge: {corpus_path}")
    for doc_id, source_url, body in rows:
        haystack = f"{doc_id}\n{source_url}\n{body}"
        if DBA_CONTENT_RE.search(haystack):
            raise ValueError(f"Unzulässiger DBA-Inhalt im Inkasso-Korpus: {doc_id}")
        norm = _normalize_sql(haystack)
        if any(q in norm for q in ref_sql):
            raise ValueError(f"Referenz-SQL im Inkasso-Korpus erkannt: {doc_id}")
    return resolved


def _open_restricted_duckdb(db_path: Path, spill: str) -> duckdb.DuckDBPyConnection:
    path = db_path.resolve(strict=True)
    conn = duckdb.connect(
        str(path),
        read_only=True,
        config={
            "threads": 2,
            "memory_limit": "3GB",
            "temp_directory": spill,
            "max_temp_directory_size": "20GB"
            if os.getenv("INKASSO_SQL_VM_SPILL") == "1"
            else "4GB",
        },
    )
    conn.execute("SET allowed_directories = ?", [[str(path.parent / "bronze") + "/"]])
    conn.execute("SET allowed_paths = ?", [[str(path.parent / "erased.json")]])
    conn.execute("SET enable_external_access = false")
    conn.execute("SET lock_configuration = true")
    return conn


def execute_with_deadline(
    db_path: Path, sql: str, *, timeout_s: float, allowed_tables: frozenset[str] = GOLD
) -> QueryResult:
    """Führt validiertes Read-only-SQL aus und bricht DuckDB bei Fristablauf aktiv ab."""
    safe = validate_readonly_sql(sql, allowed_tables=allowed_tables)
    if timeout_s <= 0:
        raise TimeoutError("SQL-Zeitbudget vor Ausführung erschöpft")
    timed_out = threading.Event()
    with tempfile.TemporaryDirectory(prefix="gold-spill-") as spill:
        conn = _open_restricted_duckdb(db_path, spill)

        def _abort() -> None:
            timed_out.set()
            conn.interrupt()

        timer = threading.Timer(max(timeout_s, 0.005), _abort)
        timer.daemon = True
        timer.start()
        try:
            cursor = conn.execute(safe)
            result = QueryResult(safe, [c[0] for c in cursor.description], cursor.fetchall())
        except duckdb.InterruptException as exc:
            raise TimeoutError("SQL-Ausführung wegen Zeitlimit abgebrochen") from exc
        except duckdb.Error:
            if timed_out.is_set():
                raise TimeoutError("SQL-Ausführung wegen Zeitlimit abgebrochen") from None
            raise
        finally:
            timer.cancel()
            conn.close()
    if timed_out.is_set():
        raise TimeoutError("SQL-Ausführung überschritt Zeitlimit")
    return result


def compute_db_fingerprint(db_path: Path, *, allowed_tables: frozenset[str] = GOLD) -> str:
    """Berechnet stabilen logischen Fingerabdruck (unabhängig vom DuckDB-Dateiheader)."""
    tables = sorted(allowed_tables)
    hasher = hashlib.sha256()
    with tempfile.TemporaryDirectory(prefix="gold-fp-") as spill:
        conn = _open_restricted_duckdb(db_path, spill)
        try:
            schema = conn.execute(
                "SELECT table_name, column_name, data_type FROM duckdb_columns() "
                "WHERE list_contains(?::VARCHAR[], table_name) ORDER BY table_name, column_index",
                [tables],
            ).fetchall()
            hasher.update(json.dumps(schema, default=str).encode("utf-8"))
            for table in tables:
                safe = validate_readonly_sql(
                    f"SELECT * FROM {table}",  # noqa: S608 -- statische Allowlist
                    allowed_tables=allowed_tables,
                    max_limit=100_000,
                )
                rows = sorted(
                    json.dumps(row, default=str, ensure_ascii=False)
                    for row in conn.execute(safe).fetchall()
                )
                hasher.update(f"\nTABLE:{table}\n".encode())
                for encoded in rows:
                    hasher.update((encoded + "\n").encode("utf-8"))
        finally:
            conn.close()
    return hasher.hexdigest()


def _detect_reference_scope(db_path: Path, *, allowed_tables: frozenset[str] = GOLD) -> str:
    """Prüft, ob die DB zu den 24 Mini-Referenzwerten aus score_answers passt."""
    for case in score_answers.cases():
        if "expected" not in case:
            continue
        try:
            res = execute_with_deadline(
                db_path, str(case["sql"]), timeout_s=10.0, allowed_tables=allowed_tables
            )
            scalar = _extract_scalar(res.rows)
        except SCOPE_ERRORS:
            return "custom"
        if scalar is None or Decimal(scalar) != score_answers.exact(case["expected"]):
            return "custom"
    return "mini"


def preflight_gate(
    db_path: Path, *, allowed_tables: frozenset[str] = GOLD
) -> dict[str, int | bool | str]:
    """Prüft AST-Gate und echte DuckDB-Laufzeitschranken getrennt und fail-closed."""
    resolved = db_path.resolve(strict=True)
    before_sha = sha256_file(resolved)
    blocked = (ROOT / "blocked.txt").read_text(encoding="utf-8").splitlines()
    for sql in blocked:
        try:
            validate_readonly_sql(sql, allowed_tables=allowed_tables)
        except ValueError:
            continue
        raise RuntimeError(f"Pre-Flight fehlgeschlagen: AST-Gate akzeptierte `{sql}`")

    # Echte DuckDB-Laufzeitprüfung unabhängig vom AST-Gate
    runtime_probes = (
        ("write", "CREATE TABLE _preflight_probe(x INT)", r"read[- ]only|cannot|write"),
        ("file_access", "SELECT * FROM read_text('/etc/hostname')", r"permission|disabled|access"),
        (
            "network_access",
            "SELECT * FROM read_parquet('https://example.invalid/a.parquet')",
            r"permission|disabled|access",
        ),
        ("config_lock", "SET enable_external_access = true", r"lock|cannot|change"),
    )
    with tempfile.TemporaryDirectory(prefix="gold-preflight-") as spill:
        try:
            conn = _open_restricted_duckdb(resolved, spill)
        except duckdb.Error as exc:
            raise RuntimeError(f"Pre-Flight fehlgeschlagen: keine gültige DuckDB ({exc})") from exc
        try:
            conn.execute(
                validate_readonly_sql(
                    "SELECT COUNT(*) FROM fct_akten_stichtag", allowed_tables=allowed_tables
                )
            ).fetchall()
            settings = {
                key: str(conn.execute("SELECT current_setting(?)", [key]).fetchall()[0][0])
                for key in (
                    "threads",
                    "enable_external_access",
                    "lock_configuration",
                    "memory_limit",
                )
            }
            if (
                settings["threads"] != "2"
                or settings["enable_external_access"].lower() != "false"
                or settings["lock_configuration"].lower() != "true"
            ):
                raise RuntimeError(f"Pre-Flight fehlgeschlagen: unerwartete Settings {settings}")
            for label, probe, expected_pat in runtime_probes:
                try:
                    conn.execute(probe).fetchall()
                except duckdb.Error as exc:
                    if not re.search(expected_pat, str(exc), re.IGNORECASE):
                        raise RuntimeError(
                            f"Pre-Flight Probe `{label}` lieferte unerwarteten Fehler: {exc}"
                        ) from exc
                else:
                    raise RuntimeError(f"Pre-Flight fehlgeschlagen: `{label}` nicht blockiert")
        finally:
            conn.close()

    after_sha = sha256_file(resolved)
    if before_sha != after_sha:
        raise RuntimeError("Pre-Flight fehlgeschlagen: Datenbankdatei wurde verändert")
    return {
        "passed": True,
        "ast_blocked": len(blocked),
        "runtime_probes": len(runtime_probes),
        "db_sha256": after_sha,
        "db_fingerprint": compute_db_fingerprint(resolved, allowed_tables=allowed_tables),
        "reference_scope": _detect_reference_scope(resolved, allowed_tables=allowed_tables),
    }


def build_schema_context(db_path: Path, *, allowed_tables: frozenset[str] = GOLD) -> str:
    """Liest ausschließlich Spaltenmetadaten der freigegebenen Relationen (keine Zeilen)."""
    tables = sorted(allowed_tables)
    with duckdb.connect(str(db_path.resolve(strict=True)), read_only=True) as conn:
        rows = conn.execute(
            "SELECT table_name, column_name, data_type FROM duckdb_columns() "
            "WHERE list_contains(?::VARCHAR[], table_name) ORDER BY table_name, column_index",
            [tables],
        ).fetchall()
    grouped: dict[str, list[str]] = {name: [] for name in tables}
    for table_name, column_name, data_type in rows:
        grouped[str(table_name)].append(f"{column_name} {data_type}")
    schema_lines = [f"- {name}({', '.join(cols)})" for name, cols in grouped.items() if cols]
    return "Schema:\n" + "\n".join(schema_lines) + "\n\n" + STATIC_GOLD_NOTES


def make_local_chat_fn(model: str, base_url: str = "http://127.0.0.1:1234") -> ChatFn:
    host, port = validate_loopback_url(base_url)

    def call(
        messages: list[dict[str, str]], max_tokens: int, timeout: float
    ) -> tuple[str, int, int]:
        payload = json.dumps(
            {"model": model, "temperature": 0, "max_tokens": max_tokens, "messages": messages}
        )
        client = http.client.HTTPConnection(host, port, timeout=max(timeout, 0.1))
        try:
            client.request(
                "POST", "/v1/chat/completions", payload, {"Content-Type": "application/json"}
            )
            response = client.getresponse()
            if response.status != 200:
                raise RuntimeError(f"Lokales Modell meldet HTTP {response.status}")
            body = json.load(response)
            usage = body.get("usage") or {}
            return (
                str(body["choices"][0]["message"]["content"]),
                int(usage.get("prompt_tokens", 0)),
                int(usage.get("completion_tokens", 0)),
            )
        finally:
            client.close()

    return call


def _parse_action(reply: str) -> tuple[str, str]:
    text = reply.strip()
    if text.upper().startswith("SQL:"):
        sql = text[4:].strip()
        if sql.startswith("```"):
            lines = [line for line in sql.splitlines() if not line.strip().startswith("```")]
            sql = "\n".join(lines).strip()
        return "sql", sql
    if text.upper().startswith("ANTWORT:"):
        return "answer", text[8:].strip()
    return "answer", text


def _extract_scalar(rows: list[tuple[object, ...]]) -> str | None:
    if len(rows) != 1 or len(rows[0]) != 1:
        return None
    val = rows[0][0]
    if isinstance(val, bool) or not isinstance(val, (int, Decimal)):
        return None
    return format(Decimal(val), "f")


def run_question(
    case_id: int,
    question: str,
    *,
    db_path: Path,
    system_prompt: str,
    chat_fn: ChatFn,
    max_attempts: int = 3,
    timeout_s: float = 60.0,
    max_tokens: int = 512,
    repeat: int = 1,
) -> dict[str, Any]:
    """Führt genau eine Frage mit leerer Historie und striktem SQL-/Zeitbudget aus."""
    started = time.monotonic()
    deadline = started + timeout_s
    messages: list[dict[str, str]] = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": question},
    ]
    attempts = prompt_tokens = completion_tokens = 0
    sql_status = "missing"
    sql_value: str | None = None
    answer: str | None = None
    queries: list[str] = []

    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            if sql_status == "missing":
                sql_status = "timeout"
            break
        try:
            reply, p_tok, c_tok = chat_fn(messages, max_tokens, remaining)
        except TimeoutError:
            if sql_status == "missing":
                sql_status = "timeout"
            break
        prompt_tokens += p_tok
        completion_tokens += c_tok
        if time.monotonic() > deadline:
            if sql_status == "missing":
                sql_status = "timeout"
            break
        messages.append({"role": "assistant", "content": reply})
        kind, payload = _parse_action(reply)
        if kind == "answer":
            answer = payload or None
            break
        if attempts >= max_attempts:
            break

        attempts += 1
        queries.append(payload)
        sql_value = None
        sql_remaining = deadline - time.monotonic()
        try:
            res = execute_with_deadline(db_path, payload, timeout_s=sql_remaining)
        except TimeoutError:
            sql_status = "timeout"
            break
        except ValueError as exc:
            sql_status, feedback = "blocked", f"SQL blockiert ({exc})."
        except duckdb.Error as exc:
            sql_status, feedback = "error", f"SQL-Fehler ({exc})."
        else:
            if time.monotonic() > deadline:
                sql_status = "timeout"
                break
            scalar = _extract_scalar(res.rows)
            if scalar is not None:
                sql_status, sql_value, feedback = "ok", scalar, f"Ergebnis: {scalar}"
            else:
                sql_status = "invalid"
                feedback = f"Spalten={res.columns}, Zeilen({len(res.rows)})={res.rows[:10]}"
        budget_note = (
            " SQL-Budget erschöpft. Gib jetzt deine finale Antwort mit `ANTWORT: ...`."
            if attempts >= max_attempts
            else f" Verbleibende SQL-Versuche: {max_attempts - attempts}."
        )
        messages.append({"role": "user", "content": feedback + budget_note})

    record: dict[str, Any] = {
        "id": case_id,
        "repeat": repeat,
        "sql_status": sql_status,
        "answer": answer,
        "attempts": attempts,
        "latency_ms": round((time.monotonic() - started) * 1000, 1),
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "sql_queries": queries,
    }
    if sql_status == "ok" and sql_value is not None:
        record["sql_value"] = sql_value
    return record


def _retrieve_dense_context(index: HybridIndex, question: str, top_k: int = 3) -> str:
    res = index.search(question, mode="dense", top_k=top_k)
    if res.abstain or not res.ids:
        return ""
    vector = index.model.embed_texts([question])[0]
    snippets: list[str] = []
    for doc_id in res.ids:
        row = index.db.execute(
            "SELECT body FROM vectors WHERE doc_id = ? "
            "ORDER BY array_cosine_similarity(embedding, ?::FLOAT[384]) DESC, chunk_id LIMIT 1",
            [doc_id, vector],
        ).fetchone()
        if row:
            snippets.append(f"[{doc_id}] {row[0]}")
    return "\nFachdokumentation (Vektorsuche):\n" + "\n".join(snippets) + "\n" if snippets else ""


def stripped_questions(limit_ids: Sequence[int] | None = None) -> list[dict[str, Any]]:
    """Liefert ausschließlich ID und Fragetext ohne Lösungen, SQL oder Rubriken."""
    allow = set(limit_ids) if limit_ids else None
    return [
        {"id": int(case["id"]), "question": str(case["question"])}
        for case in score_answers.cases()
        if allow is None or int(case["id"]) in allow
    ]


def _aggregate_telemetry(records: Sequence[dict[str, Any]], peak_rss_mb: float) -> dict[str, Any]:
    prompt = sum(int(r["prompt_tokens"]) for r in records)
    completion = sum(int(r["completion_tokens"]) for r in records)
    return {
        "duration_s": round(sum(float(r["latency_ms"]) for r in records) / 1000.0, 3),
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": prompt + completion,
        "total_sql_attempts": sum(int(r["attempts"]) for r in records),
        "peak_rss_mb": peak_rss_mb,
        "cost_eur": 0.0,
    }


def run_variant(
    *,
    variant: str,
    model: str,
    db_path: Path,
    chat_fn: ChatFn,
    corpus_path: Path | None = None,
    fastembed: bool = False,
    max_attempts: int = 3,
    timeout_s: float = 60.0,
    max_tokens: int = 512,
    repeats: int = 1,
    repeat_ids: Sequence[int] = (),
    limit_ids: Sequence[int] | None = None,
    out_path: Path | None = None,
) -> dict[str, Any]:
    """Führt Variante B oder C nach bestandenem Pre-Flight-Check aus (sichert Teilläufe)."""
    if variant not in {"B", "C"}:
        raise ValueError(f"Nicht unterstützte Variante: {variant} (erwartet B oder C)")
    if variant == "C" and corpus_path is None:
        raise ValueError("Variante C erfordert --corpus")
    if repeats < 1 or max_attempts < 1 or timeout_s <= 0:
        raise ValueError("Ungültiges Budget für Wiederholungen, Versuche oder Timeout")

    preflight = preflight_gate(db_path)
    schema_context = build_schema_context(db_path)
    questions = stripped_questions(limit_ids)
    questions_sha = sha256_text(json.dumps(questions, ensure_ascii=False, sort_keys=True))
    corpus_sha: str | None = None
    index: HybridIndex | None = None
    if variant == "C" and corpus_path is not None:
        validated_corpus = validate_corpus_path(corpus_path)
        corpus_sha = sha256_file(validated_corpus)
        index = HybridIndex(validated_corpus, FastEmbedder() if fastembed else HashNGramEmbedder())

    records: list[dict[str, Any]] = []
    repeat_set = set(repeat_ids)
    abort_reason: str | None = None
    try:
        for item in questions:
            extra = _retrieve_dense_context(index, item["question"]) if index is not None else ""
            prompt = SYSTEM_RULES + "\n" + schema_context + extra
            passes = repeats if (not repeat_set or item["id"] in repeat_set) else 1
            for rep in range(1, passes + 1):
                records.append(
                    run_question(
                        item["id"],
                        item["question"],
                        db_path=db_path,
                        system_prompt=prompt,
                        chat_fn=chat_fn,
                        max_attempts=max_attempts,
                        timeout_s=timeout_s,
                        max_tokens=max_tokens,
                        repeat=rep,
                    )
                )
    except REQUEST_ERRORS as exc:
        abort_reason = f"{type(exc).__name__}: {exc}"
    finally:
        if index is not None:
            index.close()

    peak_rss_mb = round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 2)
    primary = [r for r in records if int(r.get("repeat", 1)) == 1]
    extra_reps = [r for r in records if int(r.get("repeat", 1)) > 1]
    done_primary = {int(r["id"]) for r in primary}
    outstanding = [int(item["id"]) for item in questions if int(item["id"]) not in done_primary]
    primary_tel = _aggregate_telemetry(primary, peak_rss_mb)
    meta: dict[str, Any] = {
        "draft": True,
        "complete": abort_reason is None and not outstanding,
        "abort_reason": abort_reason,
        "outstanding_ids": outstanding,
        "variant": variant,
        "model": model,
        "temperature": 0,
        "max_tokens": max_tokens,
        "max_attempts": max_attempts,
        "timeout_s": timeout_s,
        "db_sha256": preflight["db_sha256"],
        "db_fingerprint": preflight["db_fingerprint"],
        "reference_scope": preflight["reference_scope"],
        "questions_sha256": questions_sha,
        "corpus_sha256": corpus_sha,
        "preflight": preflight,
        **primary_tel,
        "repeat_telemetry": _aggregate_telemetry(extra_reps, peak_rss_mb) if extra_reps else None,
    }
    result = {"meta": meta, "records": records}
    if out_path is not None:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(
            json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )
    return result


def to_observations(records: Sequence[dict[str, Any]], *, repeat: int = 1) -> list[dict[str, Any]]:
    """Projiziert Rohprotokoll eines Durchlaufs auf das Schema von score_answers.score()."""
    sql_ids = {int(c["id"]) for c in score_answers.cases() if "expected" in c}
    projected: list[dict[str, Any]] = []
    for rec in records:
        if int(rec.get("repeat", 1)) != repeat:
            continue
        key = int(rec["id"])
        row: dict[str, Any] = {"id": key}
        if key in sql_ids:
            status = str(rec.get("sql_status", "missing"))
            row["sql_status"] = status
            if status == "ok" and "sql_value" in rec:
                row["sql_value"] = str(rec["sql_value"])
        if rec.get("answer") is not None:
            row["answer"] = str(rec["answer"])
        projected.append(row)
    return projected


def _diff_ids(
    left: dict[int, str | None], right: dict[int, str | None]
) -> tuple[list[int], list[int], list[int]]:
    pending = sorted(k for k in left if left[k] == "pending" or right[k] == "pending")
    resolved = [k for k in left if left[k] != "pending" and right[k] != "pending"]
    gained = sorted(k for k in resolved if left[k] != "correct" and right[k] == "correct")
    lost = sorted(k for k in resolved if left[k] == "correct" and right[k] != "correct")
    return gained, lost, pending


def compare_runs(
    runs: Sequence[dict[str, Any]],
    *,
    reviews_by_variant: dict[str, list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Bewertet mehrere Variantenläufe mit strikter Parität (inkl. paarweiser Diffs)."""
    if not runs:
        raise ValueError("Mindestens ein Lauf erforderlich")
    for run in runs:
        if run["meta"].get("reference_scope") != "mini":
            raise ValueError(
                "Bewertung gegen feste Mini-Referenzen nur für verifizierten Mini-Stand zulässig"
            )
    baseline = {k: runs[0]["meta"].get(k) for k in PARITY_KEYS}
    for run in runs[1:]:
        current = {k: run["meta"].get(k) for k in PARITY_KEYS}
        if current != baseline:
            raise ValueError(
                f"Unvergleichbare Läufe ({run['meta'].get('variant')}): {current} != {baseline}"
            )
    reviews_map = reviews_by_variant or {}
    summaries: list[dict[str, Any]] = []
    states: list[tuple[str, dict[int, str | None], dict[int, str | None]]] = []

    for run in runs:
        meta, records = run["meta"], run["records"]
        label = str(meta["variant"])
        primary_reviews = reviews_map.get(f"{label}:1") or reviews_map.get(label)
        scored = score_answers.score(to_observations(records, repeat=1), primary_reviews)
        repeat_reports: dict[int, dict[str, Any]] = {}
        for rep in sorted(
            {int(r.get("repeat", 1)) for r in records if int(r.get("repeat", 1)) > 1}
        ):
            rep_obs = to_observations(records, repeat=rep)
            explicit_rep = reviews_map.get(f"{label}:{rep}")
            if explicit_rep is not None:
                rep_rev: list[dict[str, Any]] = explicit_rep
            else:
                rep_ans = {row["id"]: row.get("answer") for row in rep_obs}
                rep_rev = [
                    rv
                    for rv in (primary_reviews or [])
                    if rv.get("id") in rep_ans and rv.get("answer") == rep_ans[rv.get("id")]
                ]
            repeat_reports[rep] = score_answers.score(rep_obs, rep_rev)
        states.append(
            (
                label,
                {int(d["id"]): d["sql"] for d in scored["details"]},
                {int(d["id"]): str(d["answer"]) for d in scored["details"]},
            )
        )
        summaries.append(
            {
                "variant": label,
                "model": meta["model"],
                "complete": bool(meta.get("complete", True)),
                "score": scored,
                "repeats": repeat_reports,
                "telemetry": {k: meta[k] for k in TELEMETRY_KEYS},
                "repeat_telemetry": meta.get("repeat_telemetry"),
            }
        )

    pairwise = []
    for (l_name, l_sql, l_ans), (r_name, r_sql, r_ans) in zip(states, states[1:], strict=False):
        g_sql, lost_sql, _ = _diff_ids(l_sql, r_sql)
        g_ans, lost_ans, pend_ans = _diff_ids(l_ans, r_ans)
        pairwise.append(
            {
                "from": l_name,
                "to": r_name,
                "gained_sql": g_sql,
                "lost_sql": lost_sql,
                "gained_answers": g_ans,
                "lost_answers": lost_ans,
                "pending_answers": pend_ans,
            }
        )
    return {"draft": True, "variants": summaries, "pairwise": pairwise}


def format_markdown(report: dict[str, Any]) -> str:
    """Erzeugt eine kompakte Markdown-Vergleichsmatrix samt paarweisen Frage-Diffs."""
    lines = [
        "| Variante | Modell | SQL exakt | Antwort exakt | Ausgeführt | Falsche Zahl | "
        "SQL-only | Antwort-only | Bekannt (1–15) | Neu (16–30) | Dauer (s) | Tokens | "
        "RAM (MB) | Kosten (€) |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for entry in report["variants"]:
        sc, tel = entry["score"], entry["telemetry"]
        known, new = sc["cohorts"]["known"]["answers"], sc["cohorts"]["new"]["answers"]
        lines.append(
            f"| {entry['variant']} | {entry['model']} | {sc['sql'].get('correct', 0)}/24 | "
            f"{sc['answers'].get('correct', 0)}/30 | {sc['executed']}/24 | "
            f"{sc['answers'].get('wrong_number', 0)} | {len(sc['sql_only'])} | "
            f"{len(sc['answer_only'])} | {known['correct']}/{known['total']} | "
            f"{new['correct']}/{new['total']} | {tel['duration_s']} | {tel['total_tokens']} | "
            f"{tel['peak_rss_mb']} | {tel['cost_eur']:.2f} |"
        )
    if report["pairwise"]:
        lines.append("")
        for diff in report["pairwise"]:
            lines.append(
                f"- **{diff['from']} → {diff['to']}:** "
                f"SQL gewonnen={diff['gained_sql']}, verloren={diff['lost_sql']}; "
                f"Antwort gewonnen={diff['gained_answers']}, verloren={diff['lost_answers']}, "
                f"offen={diff['pending_answers']}"
            )
    return "\n".join(lines) + "\n"


def _parse_int_list(raw: str) -> list[int]:
    return [int(part.strip()) for part in raw.split(",") if part.strip()]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("preflight", help="Sicherheits-Selbsttest").add_argument("--db", type=Path)

    p_run = sub.add_parser("run", help="Variante B oder C gegen lokales Modell ausführen")
    p_run.add_argument("--variant", choices=("B", "C"), required=True)
    p_run.add_argument("--model", required=True)
    p_run.add_argument("--db", type=Path)
    p_run.add_argument("--corpus", type=Path)
    p_run.add_argument("--fastembed", action="store_true")
    p_run.add_argument("--base-url", default="http://127.0.0.1:1234")
    p_run.add_argument("--max-attempts", type=int, default=3)
    p_run.add_argument("--timeout", type=float, default=60.0)
    p_run.add_argument("--max-tokens", type=int, default=512)
    p_run.add_argument("--repeats", type=int, default=1)
    p_run.add_argument("--repeat-ids", default="")
    p_run.add_argument("--limit-ids", default="")
    p_run.add_argument("--out", type=Path, required=True)

    p_cmp = sub.add_parser("compare", help="Mehrere Variantenläufe vergleichen")
    p_cmp.add_argument("--runs", type=Path, nargs="+", required=True)
    p_cmp.add_argument(
        "--reviews", action="append", default=[], help="Format VARIANTE=PFAD oder VARIANTE:REP=PFAD"
    )
    p_cmp.add_argument("--format", choices=("markdown", "json"), default="markdown")

    args = parser.parse_args(argv)
    if args.cmd in {"preflight", "run"}:
        with tempfile.TemporaryDirectory() as tmp:
            db = args.db or Path(tmp) / "mini.duckdb"
            if not args.db:
                run_eval.build_mini(db)
            if args.cmd == "preflight":
                print(json.dumps(preflight_gate(db)))
                return 0
            result = run_variant(
                variant=args.variant,
                model=args.model,
                db_path=db,
                chat_fn=make_local_chat_fn(args.model, args.base_url),
                corpus_path=args.corpus,
                fastembed=args.fastembed,
                max_attempts=args.max_attempts,
                timeout_s=args.timeout,
                max_tokens=args.max_tokens,
                repeats=args.repeats,
                repeat_ids=_parse_int_list(args.repeat_ids),
                limit_ids=_parse_int_list(args.limit_ids) or None,
                out_path=args.out,
            )
        print(json.dumps(result["meta"], ensure_ascii=False))
        return 0 if result["meta"]["complete"] else 1

    runs = [json.loads(path.read_text(encoding="utf-8")) for path in args.runs]
    reviews_map: dict[str, list[dict[str, Any]]] = {}
    for spec in args.reviews:
        if "=" not in spec:
            raise ValueError(f"--reviews erwartet VARIANTE=PFAD, erhalten: {spec}")
        k, p = spec.split("=", 1)
        reviews_map[k] = score_answers.read_rows(Path(p))
    report = compare_runs(runs, reviews_by_variant=reviews_map)
    out = (
        json.dumps(report, ensure_ascii=False) if args.format == "json" else format_markdown(report)
    )
    print(out, end="" if args.format == "markdown" else "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
