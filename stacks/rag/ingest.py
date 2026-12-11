"""Reproduzierbarer PostgreSQL-Slice aus dem DBA-Parquet."""

import argparse
import hashlib
import html
import json
import re
import sys
from collections.abc import Callable, Iterator
from pathlib import Path

import duckdb

SOURCE_SHA = "4a4bb6faf3532cfbddf28aa2dbf00ad64c8a122fe83939c3f94be97a5e1f8c0d"


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def chunks(
    text: str, token_count: Callable[[str], int] = lambda s: len(s.split())
) -> Iterator[str]:
    cleaned = re.sub(
        r"</?(?:p|br|div|pre|code|li|ul|ol|a|strong|em|img)\b[^>]*>|\x60{3}", " ", text, flags=re.I
    )
    words = html.unescape(cleaned).split()
    start = 0
    while start < len(words):
        end = min(start + 500, len(words))
        while token_count(part := " ".join(words[start:end])) > 510:
            if end == start + 1:
                raise ValueError("Einzelwort überschreitet Tokenbudget")
            end = (start + end) // 2
        yield part
        if end == len(words):
            break
        start = end - min(50, (end - start) // 4)


def ingest(
    source: Path,
    output: Path,
    limit: int,
    include: list[int],
    *,
    expected_sha: str = SOURCE_SHA,
    token_count: Callable[[str], int] = len,
) -> None:
    if limit < 1 or len(set(include)) > limit or digest(source) != expected_sha:
        raise ValueError("Limit oder Quell-Hash ungültig")
    with duckdb.connect() as db:
        rows = db.execute(
            """
            SELECT Id, Title, split_part(ThreadText, '**Tags:**', 1) || ' ' || a.Body,
                   ContentLicense, a.ContentLicense
            FROM read_parquet(?) AS q, UNNEST(q.Answers) AS t(a)
            WHERE contains(lower(Tags),'<postgresql>') AND Score>=2
              AND a.IsAccepted AND a.Id=q.AcceptedAnswerId AND trim(ThreadText)<>''
              AND trim(a.Body)<>''
            ORDER BY list_contains(?::BIGINT[],Id) DESC, Score DESC, Id LIMIT ?
        """,
            [str(source), include, limit],
        ).fetchall()
        db.execute("""CREATE TABLE corpus(chunk_id VARCHAR PRIMARY KEY,doc_id VARCHAR,
            source_url VARCHAR,license VARCHAR,body VARCHAR)""")
        docs: set[int] = set()
        for post, title, text, license_q, license_a in rows:
            if not license_q or not license_a:
                raise ValueError("Lizenz fehlt")
            for i, body in enumerate(chunks(f"{title} {text}", token_count)):
                docs.add(post)
                db.execute(
                    "INSERT INTO corpus VALUES (?,?,?,?,?)",
                    [
                        f"{post}#c{i}",
                        str(post),
                        f"https://dba.stackexchange.com/questions/{post}",
                        " / ".join(sorted({license_q, license_a})),
                        body,
                    ],
                )
        if not docs or set(include) - docs:
            raise ValueError("Post fehlt im Slice")
        output.parent.mkdir(parents=True, exist_ok=True)
        db.table("corpus").order("chunk_id").write_parquet(str(output), compression="zstd")
        count = db.execute("SELECT count(*) FROM corpus").fetchone()
        manifest = dict(
            doc_count=len(docs),
            chunk_count=count[0] if count else 0,
            sha256=digest(output),
            source_sha256=expected_sha,
            licenses=[
                r[0]
                for r in db.execute(
                    "SELECT DISTINCT license FROM corpus ORDER BY license"
                ).fetchall()
            ],
        )
        output.with_name("manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("source", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--limit", type=int, default=10000)
    parser.add_argument("--include-ids", type=int, nargs="+", default=[])
    args = parser.parse_args()
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from stacks.rag.embedder import FastEmbedder

    ingest(
        args.source,
        args.output,
        args.limit,
        args.include_ids,
        token_count=FastEmbedder().token_count,
    )
