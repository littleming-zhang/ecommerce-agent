"""为 PDF 页预生成向量；只在显式运行时调用 Embedding API。"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from backend.retriever import create_default_embedder

BASE = Path(__file__).resolve().parent
CHUNKS = BASE / "index/chunks.jsonl"
OUTPUT = BASE / "index/embeddings.json"


def clean_page_text(text: str) -> str:
    """移除每页重复的页眉、页脚和通用声明，保留原文主体。"""
    lines = text.splitlines()
    return "\n".join(lines[4:-1]).strip() if len(lines) > 5 else text.strip()


def document_text(chunk: dict) -> str:
    return f"{chunk['title']}\n{chunk['heading']}\n{clean_page_text(chunk['text'])}"


def build() -> dict:
    embedder = create_default_embedder()
    if not embedder.is_dense_remote:
        raise RuntimeError("需要配置有效的 EMBEDDING_API_KEY；离线模式不会生成远程向量索引")
    source_bytes = CHUNKS.read_bytes()
    chunks = [json.loads(line) for line in source_bytes.decode("utf-8").splitlines()]
    texts = [document_text(chunk) for chunk in chunks]
    vectors: list[list[float]] = []
    for start in range(0, len(texts), 10):  # 阿里云 text-embedding-v3 同步接口每批最多 10 条
        vectors.extend(embedder.embed(texts[start:start + 10]))
    if len(vectors) != len(chunks) or len({len(v) for v in vectors}) != 1:
        raise ValueError("Embedding 返回数量或维度异常")
    payload = {
        "model": embedder.model_name,
        "source_sha256": hashlib.sha256(source_bytes).hexdigest(),
        "dimension": len(vectors[0]),
        "vectors": {chunk["section_id"]: vector for chunk, vector in zip(chunks, vectors)},
    }
    OUTPUT.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")
    from knowledge_base.build import build as rebuild_bundle
    bundle_info = rebuild_bundle()
    if payload["source_sha256"] != hashlib.sha256(CHUNKS.read_bytes()).hexdigest():
        raise ValueError("重建打包后 PDF 文本变化，请重新生成向量")
    return {"model": embedder.model_name, "pages": len(chunks), "dimension": len(vectors[0]), "output": str(OUTPUT), "bundle": bundle_info["bundle"]}


if __name__ == "__main__":
    print(json.dumps(build(), ensure_ascii=False, indent=2))
