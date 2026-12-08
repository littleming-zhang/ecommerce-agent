"""按可接受证据组评估 PDF 检索；只测召回，不把它当成回答正确率。"""

from __future__ import annotations

import argparse
import json
import time
from collections import defaultdict
from pathlib import Path
from typing import Callable

from backend.kb_retriever import search_knowledge_base
from backend.retriever import compute_bm25_scores

CASES = Path(__file__).with_name("kb_groundtruth.json")


def legacy_search(query: str, *, top_k: int) -> dict:
    """优化前冻结的逐页 BM25 排序，用同一套新标签重新计分。"""
    path = Path(__file__).resolve().parent.parent / "knowledge_base/index/chunks.jsonl"
    chunks = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    docs = [f"{c['title']} {c['heading']} {c['title']} {c['heading']} {c['text']}" for c in chunks]
    scores = compute_bm25_scores(query, docs)
    ranked = sorted(zip(chunks, scores), key=lambda pair: (-pair[1], pair[0]["section_id"]))
    return {"results": [{"section_id": c["section_id"]} for c, score in ranked[:top_k] if score > 0]}


def _first_complete_rank(ranked_ids: list[str], evidence_sets: list[list[str]]) -> int | None:
    for rank in range(1, len(ranked_ids) + 1):
        found = set(ranked_ids[:rank])
        if any(set(group) <= found for group in evidence_sets):
            return rank
    return None


def evaluate(
    cases_path: Path = CASES,
    search_fn: Callable[..., dict] = search_knowledge_base,
) -> dict:
    cases = json.loads(cases_path.read_text(encoding="utf-8"))["cases"]
    single = [c for c in cases if c["type"] == "single"]
    multihop = [c for c in cases if c["type"] == "multihop"]
    negative = [c for c in cases if c["type"] == "unanswerable"]
    hit1 = hit3 = hit5 = complete6 = 0
    reciprocal = 0.0
    misses = []
    category_stats: dict[str, dict[str, int]] = defaultdict(lambda: {"total": 0, "hit_at_3": 0})
    latencies = []

    for case in single + multihop:
        top_k = 5 if case["type"] == "single" else 6
        start = time.perf_counter()
        got = [r["section_id"] for r in search_fn(case["query"], top_k=top_k)["results"]]
        latencies.append((time.perf_counter() - start) * 1000)
        rank = _first_complete_rank(got, case["evidence_sets"])
        if case["type"] == "single":
            hit1 += bool(rank and rank <= 1)
            hit3 += bool(rank and rank <= 3)
            hit5 += bool(rank and rank <= 5)
            reciprocal += 1 / rank if rank else 0
            category = case["evidence_locations"][0]["path"].split("/")[1]
            category_stats[category]["total"] += 1
            category_stats[category]["hit_at_3"] += bool(rank and rank <= 3)
            if not rank or rank > 3:
                misses.append({"id": case["id"], "query": case["query"], "evidence_sets": case["evidence_sets"], "top3": got[:3]})
        else:
            complete6 += bool(rank and rank <= 6)

    latencies.sort()
    return {
        "dataset": "evals/kb_groundtruth.json" if cases_path == CASES else str(cases_path),
        "dataset_review_status": "pending_business_owner_review",
        "single_count": len(single), "multihop_count": len(multihop), "unanswerable_count": len(negative),
        "single_recall_at_1": round(hit1 / len(single), 4),
        "single_recall_at_3": round(hit3 / len(single), 4),
        "single_recall_at_5": round(hit5 / len(single), 4),
        "single_mrr_at_5": round(reciprocal / len(single), 4),
        "multihop_all_evidence_at_6": round(complete6 / len(multihop), 4),
        "category_recall_at_3": {name: {**stats, "rate": round(stats["hit_at_3"] / stats["total"], 4)} for name, stats in sorted(category_stats.items())},
        "avg_search_ms": round(sum(latencies) / len(latencies), 2),
        "p95_search_ms": round(latencies[min(len(latencies) - 1, int(len(latencies) * 0.95))], 2),
        "misses_at_3": misses,
        "scope": "retrieval_only; answer accuracy, abstention, financial safety and live model behavior are not scored",
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=Path(__file__).with_name("kb_retrieval_optimized.json"))
    parser.add_argument("--hybrid", action="store_true", help="使用已构建的 PDF 向量索引")
    parser.add_argument("--legacy", action="store_true", help="使用优化前的 BM25 排序")
    parser.add_argument("--cached-query-vectors", type=Path, help="开发集查询向量缓存，避免重复 API 调用")
    args = parser.parse_args()
    if args.hybrid and args.legacy:
        parser.error("--hybrid 与 --legacy 不能同时使用")
    if args.legacy:
        search_fn = legacy_search
    elif args.hybrid:
        vectors_by_query = {}
        if args.cached_query_vectors:
            from evals.build_kb_query_embeddings import query_hash
            from knowledge_base.build_embeddings import OUTPUT as DOC_EMBEDDINGS

            cached_data = json.loads(args.cached_query_vectors.read_text(encoding="utf-8"))
            cases = json.loads(CASES.read_text(encoding="utf-8"))["cases"]
            doc_model = json.loads(DOC_EMBEDDINGS.read_text(encoding="utf-8"))["model"]
            if cached_data["model"] != doc_model or cached_data["queries_sha256"] != query_hash(cases):
                parser.error("查询向量缓存与当前问题或文档向量模型不匹配")
            cached = cached_data["vectors"]
            vectors_by_query = {case["query"]: cached[case["id"]] for case in cases if case["id"] in cached}
        search_fn = lambda query, top_k: search_knowledge_base(query, top_k=top_k, use_dense=True, query_vector=vectors_by_query.get(query))
    else:
        search_fn = search_knowledge_base
    report = evaluate(search_fn=search_fn)
    report["mode"] = "pdf_bm25_v1" if args.legacy else ("pdf_hybrid" if args.hybrid else "pdf_bm25_optimized")
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({k: v for k, v in report.items() if k != "misses_at_3"}, ensure_ascii=False, indent=2))
