"""Vergleich der Rankings vor Abstention und der separaten Antwortentscheidung."""

import argparse
import json
import sys
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from stacks.rag.embedder import FastEmbedder, HashNGramEmbedder
from stacks.rag.hybrid_index import HybridIndex

ROOT = Path(__file__).resolve().parent
MINI = ROOT / "fixtures/dba_pg_mini.parquet"


def evaluate(index: HybridIndex, external: bool = False) -> dict[str, float]:
    queries = [
        json.loads(line) for line in (ROOT / "golden_queries.jsonl").read_text().splitlines()
    ]
    targets = [
        ([q["external_id"]] if external and q["expected_doc_ids"] else q["expected_doc_ids"])
        for q in queries
    ]
    docs = {row[0] for row in index.db.execute("SELECT DISTINCT doc_id FROM vectors").fetchall()}
    missing = {x for ids in targets for x in ids} - docs
    if missing:
        raise ValueError(f"Fehlende Dokumente: {sorted(missing)}")
    metrics = {}
    for mode in ("bm25", "dense", "hybrid"):
        recall = mrr = hit = abstain = answered = 0.0
        positives = sum(bool(t) for t in targets)
        for q, ids in zip(queries, targets, strict=True):
            result = index.search(q["query"], mode)
            if not ids:
                abstain += result.abstain
                continue
            answered += not result.abstain
            ranks = [i for i, key in enumerate(result.ids, 1) if key in ids]
            if ranks:
                recall += len(ranks) / len(ids)
                mrr += 1 / ranks[0]
                hit += ranks[0] == 1
        values = (
            recall / positives,
            mrr / positives,
            hit / positives,
            abstain / (len(queries) - positives),
            answered / positives,
        )
        for name, value in zip(
            ("recall_at_5", "mrr_at_5", "hit_at_1", "abstain", "coverage"), values, strict=True
        ):
            metrics[f"{mode}_{name}"] = round(value, 4)
    return metrics


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--fixture", type=Path, default=MINI)
    parser.add_argument("--external", action="store_true")
    parser.add_argument("--embedder", choices=["hash", "fastembed"], default="hash")
    parser.add_argument("--out", type=Path)
    parser.add_argument("--save-index", type=Path)
    args = parser.parse_args()
    model = FastEmbedder() if args.embedder == "fastembed" else HashNGramEmbedder()
    with closing(HybridIndex(args.fixture, model)) as index:
        scores = evaluate(index, args.external)
        if args.save_index:
            index.save(args.save_index)
    print("mode     Recall@5  MRR@5  Hit@1  Abstain  Coverage")
    for mode in ("bm25", "dense", "hybrid"):
        print(f"{mode:8}", *(f"{v:6.3f}" for k, v in scores.items() if k.startswith(mode)))
    if args.out:
        args.out.write_text(
            json.dumps({"embedder": args.embedder, "external": args.external, **scores}, indent=2)
            + "\n"
        )
