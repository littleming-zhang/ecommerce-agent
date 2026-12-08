"""Reproducible retrieval diagnostics for the 300 unreviewed annotation candidates.

Only evidence recall is scored. Unknown, refusal, live-tool and final-answer quality
need a separate end-to-end run; they must not be treated as retrieval misses.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Callable

from backend.kb_retriever import search_knowledge_base
from backend.retriever import create_default_embedder
from evals.kb_retrieval_eval import _first_complete_rank
from knowledge_base.build_embeddings import OUTPUT as DOC_VECTORS

BASE = Path(__file__).resolve().parent
CASES = BASE / "kb_annotation_candidates.json"
CACHE = BASE / "kb_candidate_query_embeddings.json"


def case_split(case: dict) -> str:
    """Both phrasings of an intent stay in the same deterministic partition."""
    bucket = int(hashlib.sha256(case["intent_group"].encode()).hexdigest()[:8], 16) % 10
    return "development" if bucket < 7 else "holdout"


def _query_hash(cases: list[dict]) -> str:
    return hashlib.sha256(json.dumps(
        [[c["id"], c["query"]] for c in cases if c["evidence_sets"]],
        ensure_ascii=False, separators=(",", ":"),
    ).encode()).hexdigest()


def build_query_vectors() -> dict:
    data = json.loads(CASES.read_text(encoding="utf-8"))
    cases = [c for c in data["cases"] if c["evidence_sets"]]
    embedder = create_default_embedder()
    if not embedder.is_dense_remote:
        raise RuntimeError("混合检索评测需要有效的 EMBEDDING_API_KEY")
    document_model = json.loads(DOC_VECTORS.read_text(encoding="utf-8"))["model"]
    if embedder.model_name != document_model:
        raise ValueError("查询向量模型与 PDF 页向量模型不一致")
    vectors = {}
    for start in range(0, len(cases), 10):
        batch = cases[start:start + 10]
        embedded = embedder.embed([c["query"] for c in batch])
        if len(embedded) != len(batch):
            raise ValueError("查询 Embedding 数量不完整")
        vectors.update((c["id"], vector) for c, vector in zip(batch, embedded))
    CACHE.write_text(json.dumps({
        "model": embedder.model_name,
        "queries_sha256": _query_hash(cases),
        "vectors": vectors,
    }, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")
    return {"model": embedder.model_name, "queries": len(cases), "cache": str(CACHE)}


def _load_vectors(cases: list[dict]) -> dict[str, list[float]]:
    if not CACHE.is_file():
        raise FileNotFoundError(f"查询向量缓存不存在，先运行 --build-vectors: {CACHE}")
    payload = json.loads(CACHE.read_text(encoding="utf-8"))
    document_model = json.loads(DOC_VECTORS.read_text(encoding="utf-8"))["model"]
    if payload["model"] != document_model or payload["queries_sha256"] != _query_hash(cases):
        raise ValueError("查询向量缓存过期或向量模型不一致，请重新运行 --build-vectors")
    return payload["vectors"]


def evaluate(*, split: str = "development", mode: str = "bm25",
             search_fn: Callable[..., dict] | None = None) -> dict:
    data = json.loads(CASES.read_text(encoding="utf-8"))
    cases = data["cases"]
    selected = [c for c in cases if split == "all" or case_split(c) == split]
    answerable = [c for c in selected if c["evidence_sets"]]
    vectors = _load_vectors(cases) if mode == "hybrid" and search_fn is None else {}
    if mode not in ("bm25", "hybrid"):
        raise ValueError("mode must be bm25 or hybrid")
    if not answerable:
        raise ValueError("No answerable cases in selected split")

    hits = Counter()
    by_category = defaultdict(Counter)
    by_group: dict[str, list[bool]] = defaultdict(list)
    misses = []
    elapsed = []
    retrieval_modes = Counter()
    for case in answerable:
        start = time.perf_counter()
        if search_fn is not None:
            result = search_fn(case["query"], top_k=6)
        else:
            result = search_knowledge_base(case["query"], top_k=6, use_dense=mode == "hybrid",
                                           query_vector=vectors.get(case["id"]))
        elapsed.append((time.perf_counter() - start) * 1000)
        retrieval_modes[result.get("retrieval_mode", "test_double")] += 1
        ranked = [row["section_id"] for row in result["results"]]
        rank = _first_complete_rank(ranked, case["evidence_sets"])
        family = case["category"]
        by_category[family]["total"] += 1
        if family == "single":
            for k in (1, 3, 5):
                hit = bool(rank and rank <= k)
                hits[f"single_at_{k}"] += hit
                by_category[family][f"at_{k}"] += hit
            passed = bool(rank and rank <= 5)
        else:
            passed = bool(rank and rank <= 6)
            hits["multi_at_6"] += passed
            by_category[family]["at_6"] += passed
        by_group[case["intent_group"]].append(passed)
        if not passed:
            misses.append({"id": case["id"], "intent_group": case["intent_group"],
                           "query": case["query"], "expected": case["evidence_sets"], "got": ranked})

    singles = by_category["single"]["total"]
    multis = by_category["multi_evidence"]["total"]
    elapsed.sort()
    return {
        "dataset": str(CASES), "label_status": data["split"],
        "split": split, "mode": mode,
        "selected_cases": len(selected), "answerable_cases": len(answerable),
        "intent_groups": len({c["intent_group"] for c in selected}),
        "unscored_behavior_counts": dict(Counter(c["category"] for c in selected if not c["evidence_sets"])),
        "single_count": singles,
        "single_recall_at_1": round(hits["single_at_1"] / singles, 4) if singles else None,
        "single_recall_at_3": round(hits["single_at_3"] / singles, 4) if singles else None,
        "single_recall_at_5": round(hits["single_at_5"] / singles, 4) if singles else None,
        "multi_count": multis,
        "multi_complete_at_6": round(hits["multi_at_6"] / multis, 4) if multis else None,
        "group_both_variants_pass_rate": round(sum(all(v) for v in by_group.values()) / len(by_group), 4),
        "retrieval_modes": dict(retrieval_modes),
        "avg_search_ms_excludes_embedding_api": round(sum(elapsed) / len(elapsed), 2),
        "p95_search_ms_excludes_embedding_api": round(elapsed[min(len(elapsed)-1, int(len(elapsed)*0.95))], 2),
        "misses": misses,
        "scope": "retrieval only; labels unreviewed; final answers, abstention, live tool safety and live API latency unscored",
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--build-vectors", action="store_true")
    parser.add_argument("--split", choices=("development", "holdout", "all"), default="development")
    parser.add_argument("--mode", choices=("bm25", "hybrid"), default="bm25")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.build_vectors:
        print(json.dumps(build_query_vectors(), ensure_ascii=False, indent=2))
    else:
        report = evaluate(split=args.split, mode=args.mode)
        if args.output:
            args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(json.dumps({k: v for k, v in report.items() if k != "misses"}, ensure_ascii=False, indent=2))
