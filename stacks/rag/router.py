"""Lokale CLI für kontrollierte Inkasso-Fragen und PostgreSQL-Quellen."""

import argparse
import json
import re
from contextlib import closing
from pathlib import Path

from stacks.rag.embedder import FastEmbedder, HashNGramEmbedder
from stacks.rag.hybrid_index import HybridIndex
from stacks.rag.sql_gate import execute_readonly_duckdb

# Kontrolliertes Vokabular. Kein freier Text gelangt in die Abfrage.
MEASURES = {
    "akten": ("fct_akten_stichtag", "count(*)", ""),
    "zahlungen": ("fct_zahlungen", "count(*)", ""),
    "restbetrag": ("fct_akten_stichtag", "sum(restbetrag_eur)", ""),
    "tilgung": ("fct_akten_stichtag", "sum(getilgt)", ""),
    "bruttoforderung": ("fct_forderungen", "sum(gesamt)", ""),
    "mahngebühren": ("fct_forderungen", "sum(mahngebuehren_eur)", ""),
    "inkassovergütung": ("fct_forderungen", "sum(inkassoverguetung_eur)", ""),
    "offene hauptforderung": (
        "fct_forderungskomponenten",
        "sum(offen)",
        " AND tilgungsart='hauptforderung'",
    ),
    "offenen verzugszinsen": (
        "fct_forderungskomponenten",
        "sum(offen)",
        " AND tilgungsart='verzugszinsen'",
    ),
    "nettozahlungseingang": ("fct_zahlungen", "sum(betrag_eur)", ""),
    "negativer zahlungen mit stornobezug": (
        "fct_zahlungen",
        "sum(betrag_eur)",
        " AND betrag_eur<0 AND storno_von_zahlung_id IS NOT NULL",
    ),
}


def translate(question: str) -> str | None:
    text = " ".join(question.casefold().rstrip("?").split())
    if text == "wie viele adressversionen von schuldner 1 enthalten noch adressdaten":
        return (
            "SELECT count(*) FROM dim_adresse_scd2 WHERE schuldner_id=1 "
            "AND coalesce(strasse,hausnummer,plz,ort) IS NOT NULL"
        )
    if text == "wie viele saldenänderungen gibt es insgesamt":
        return "SELECT count(*) FROM int_aktensalden"
    if text == "wie viele tilgungsrangverletzungen gibt es insgesamt":
        return "SELECT count(*) FROM tilgungsrang_verletzungen"
    match = re.fullmatch(
        r"(?:wie hoch ist (?:der |die )?(?:summe (?:der )?)?|wie viele )"
        r"(.+?)(?: gibt es)? am (ersten|letzten) stichtag",
        text,
    )
    if not match or match[1] not in MEASURES:
        return None
    table, aggregate, extra = MEASURES[match[1]]
    if text.startswith("wie viele") != aggregate.startswith("count"):
        return None
    day = "min" if match[2] == "ersten" else "max"
    return (
        f"SELECT {aggregate} FROM {table} WHERE stichtag="  # noqa: S608 -- feste MEASURES
        f"(SELECT {day}(stichtag) FROM fct_akten_stichtag){extra}"
    )


def route(
    question: str, db: Path | None, corpus: Path | None, fast: bool = False
) -> dict[str, object]:
    sql = translate(question)
    if sql and db:
        return {"route": "sql", **execute_readonly_duckdb(db, sql)._asdict()}
    if (
        not sql
        and corpus
        and re.search(
            r"\b(postgres(?:ql)?|pg_\w+|sql|wal|dbeaver|jsonb|vacuum|replication|search_path)\b",
            question,
            re.I,
        )
    ):
        with closing(HybridIndex(corpus, FastEmbedder() if fast else HashNGramEmbedder())) as index:
            result = index.search(question)
            if not result.abstain:
                sources = [
                    index.db.execute(
                        "SELECT source_url,license FROM vectors WHERE doc_id=? LIMIT 1", [doc]
                    ).fetchone()
                    for doc in result.ids
                ]
                return {
                    "route": "rag",
                    "sources": [
                        dict(doc_id=doc, url=row[0], license=row[1])
                        for doc, row in zip(result.ids, sources, strict=True)
                        if row
                    ],
                }
    return {"route": "abstain"}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("question")
    parser.add_argument("--db", type=Path)
    parser.add_argument("--corpus", type=Path)
    parser.add_argument("--fastembed", action="store_true")
    args = parser.parse_args()
    print(json.dumps(route(args.question, args.db, args.corpus, args.fastembed), default=str))
