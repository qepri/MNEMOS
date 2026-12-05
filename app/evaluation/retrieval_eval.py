"""Retrieval evaluation: recall@k and MRR over a set of labelled questions.

Retrieval changes used to be judged by feel. This measures them: each case is
a question, the documents it is scoped to, and the chunks that answer it. A
case is a hit when any expected chunk is among the top-k *primary* results
(neighbor chunks pulled in for context do not count - they are not hits).
Every report names the embedding model and the reranker that produced it.

Programmatic use (tests): ``evaluate(rag, cases, k)`` and
``evaluate_rerankers(rag, cases, k, ["none", "<model id>", ...])``.

CLI against the live stack (inside the app container)::

    python -m app.evaluation.retrieval_eval cases.json --k 10
    python -m app.evaluation.retrieval_eval cases.json --k 10 \\
        --reranker BAAI/bge-reranker-v2-m3 --reranker Qwen/Qwen3-Reranker-0.6B --reranker none

Each ``--reranker`` is evaluated in turn, in one process, over the same cases
(``none`` = fused order, no reranking). Without it, the configured settings
are used, as before.

where cases.json is a list of
``{"question": str, "document_ids": [uuid], "expected": [{"document_id": uuid, "chunk_index": int}], "tag": str?}``.
"""
import argparse
import json
import sys
from collections import defaultdict
from typing import Dict, List, Optional


def _key(document_id, chunk_index):
    return (str(document_id), int(chunk_index))


def evaluate(rag, cases: List[Dict], k: int = 10) -> Dict:
    from config.settings import settings
    from app.services import reranker

    per_case = []
    by_tag = defaultdict(list)

    for case in cases:
        expected = {_key(e["document_id"], e["chunk_index"]) for e in case["expected"]}
        results = rag.search_similar_chunks(
            case["question"], document_ids=case.get("document_ids") or None, top_k=k
        )
        primary = [c for c in results if not getattr(c, "_is_context_neighbor", False)][:k]
        ranks = [i for i, c in enumerate(primary) if _key(c.document_id, c.chunk_index) in expected]
        hit = bool(ranks)
        rr = 1.0 / (ranks[0] + 1) if ranks else 0.0

        row = {"question": case["question"], "tag": case.get("tag", ""), "hit": hit, "rr": rr,
               "returned": len(primary)}
        per_case.append(row)
        by_tag[row["tag"]].append(row)

    def _agg(rows):
        n = len(rows) or 1
        return {"n": len(rows), "recall": sum(r["hit"] for r in rows) / n,
                "mrr": sum(r["rr"] for r in rows) / n}

    return {
        "k": k,
        **_agg(per_case),
        "by_tag": {tag: _agg(rows) for tag, rows in sorted(by_tag.items())},
        "cases": per_case,
        "embedding_model": settings.EMBEDDING_MODEL,
        "embedding_dimension": settings.EMBEDDING_DIMENSION,
        # Read after the run, so a model that failed to load shows as unavailable.
        "reranker": reranker.active_model(),
    }


def evaluate_rerankers(rag, cases: List[Dict], k: int, rerankers: List[str]) -> List[Dict]:
    """One evaluation per reranker ("none" = fused order), settings restored after."""
    from config.settings import settings
    from app.services import reranker

    saved = (settings.RERANKER_MODEL, settings.RERANKER_ENABLED)
    runs = []
    try:
        for name in rerankers:
            if name == "none":
                settings.RERANKER_ENABLED = "false"
            else:
                settings.RERANKER_ENABLED = "true"
                settings.RERANKER_MODEL = name
            reranker.reset()  # also frees the previous model's VRAM
            runs.append(evaluate(rag, cases, k=k))
    finally:
        settings.RERANKER_MODEL, settings.RERANKER_ENABLED = saved
        reranker.reset()
    return runs


def _format_run(report: Dict) -> List[str]:
    label = report["reranker"]
    if label == "none":
        label = "none (fused)"
    lines = [f"reranker {label:<34} recall@{report['k']}: {report['recall']:.3f}   MRR: {report['mrr']:.3f}"]
    for tag, agg in report["by_tag"].items():
        lines.append(f"  {tag or '(untagged)':<28} recall={agg['recall']:.3f} mrr={agg['mrr']:.3f} n={agg['n']}")
    for row in report["cases"]:
        if not row["hit"]:
            lines.append(f"  MISS [{row['tag']}] {row['question']} (returned {row['returned']})")
    return lines


def format_report(report) -> str:
    """Text report for one run (dict) or several (list), headed by the models."""
    runs = report if isinstance(report, list) else [report]
    if not runs:
        return "no runs"
    head = runs[0]
    lines = [f"embedding: {head['embedding_model']} ({head['embedding_dimension']})"
             f"   k={head['k']}   n={head['n']}"]
    for run in runs:
        lines.extend(_format_run(run))
    return "\n".join(lines)


def _run(cases: List[Dict], k: int, rerankers: Optional[List[str]]) -> List[Dict]:
    from app import create_app
    from app.extensions import db
    from app.services.rag import RAGService

    app = create_app()
    with app.app_context():
        rag = RAGService(db.session)
        if rerankers:
            return evaluate_rerankers(rag, cases, k, rerankers)
        return [evaluate(rag, cases, k=k)]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("cases", help="Path to a JSON list of evaluation cases")
    parser.add_argument("--k", type=int, default=10)
    parser.add_argument("--json", action="store_true", help="Print the raw report as JSON")
    parser.add_argument("--reranker", action="append", default=None, metavar="MODEL_OR_none",
                        help="Evaluate with this reranker; repeat to compare several ('none' = fused order)")
    args = parser.parse_args(argv)

    with open(args.cases, encoding="utf-8") as f:
        cases = json.load(f)

    runs = _run(cases, args.k, args.reranker)

    if args.json:
        print(json.dumps(runs[0] if len(runs) == 1 else runs, indent=2))
    else:
        print(format_report(runs))
    return 0


if __name__ == "__main__":
    sys.exit(main())
