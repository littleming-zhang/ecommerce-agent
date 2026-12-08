"""为开发题批量缓存查询向量，以零 API 重跑同一检索评测。"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from backend.retriever import create_default_embedder

BASE = Path(__file__).resolve().parent
GROUNDTRUTH = BASE / "kb_groundtruth.json"
OUTPUT = BASE / "kb_query_embeddings.json"


def query_hash(cases: list[dict]) -> str:
    answerable = [case for case in cases if case["evidence_sets"]]
    return hashlib.sha256(json.dumps([case["query"] for case in answerable], ensure_ascii=False).encode()).hexdigest()


def build() -> dict:
    cases = [case for case in json.loads(GROUNDTRUTH.read_text(encoding="utf-8"))["cases"] if case["evidence_sets"]]
    embedder = create_default_embedder()
    if not embedder.is_dense_remote:
        raise RuntimeError("查询向量缓存需要有效的 EMBEDDING_API_KEY")
    vectors = []
    for start in range(0, len(cases), 10):
        vectors.extend(embedder.embed([case["query"] for case in cases[start:start + 10]]))
    if len(vectors) != len(cases):
        raise ValueError("查询向量数量异常")
    payload = {"model": embedder.model_name, "queries_sha256": query_hash(cases), "vectors": dict(zip([case["id"] for case in cases], vectors))}
    OUTPUT.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")
    return {"model": embedder.model_name, "queries": len(cases), "output": str(OUTPUT)}


if __name__ == "__main__":
    print(json.dumps(build(), ensure_ascii=False, indent=2))
