"""backend/retriever.py — 纯手搓 3C 电商商品双路混合检索（Hybrid RAG）。

三段式生产级检索链路（零重型向量库依赖，每一行透明可控）：
  1. SQL 结构化硬过滤：price <= max_price、stock > 0 先在数据库层绝对精确滤死；
  2. 双路并行召回：
     - 路 A（词法路 BM25）：中英文混合分词（ASCII 词/数字 + 中文单字 + 中文 2-gram）手搓 Okapi BM25，
       精准命中型号（P002）、功率（100W）、协议（PD3.1 / Qi2 / 40Gbps）等硬参数；
     - 路 B（语义向量路 Dense Vector）：默认对接通义 DashScope text-embedding-v3（OpenAI 兼容协议），
       将商品向量按 (product_id, model, content_hash) 缓存到 SQLite product_embeddings 表（商品不变零重复开销，
       商品改文案自动基于 sha256 失效刷新）；未配置 Key 或离线异常时自动优雅降级为本地字符特征向量，绝不阻塞主流程；
  3. RRF 倒数排名融合（Reciprocal Rank Fusion, k=60）：将词法排名与语义排名无量纲融合，输出 Top-K 商品。
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

from dotenv import load_dotenv
from openai import OpenAI

from backend import db

DEFAULT_EMBEDDING_BASE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1"
DEFAULT_EMBEDDING_MODEL = "text-embedding-v3"
DEFAULT_EMBEDDING_DIMENSIONS = 512

# 语义向量最低相似度阈值（防止完全不相关的词强行召回无关商品）
MIN_DENSE_COSINE_SCORE = 0.25
MIN_LOCAL_COSINE_SCORE = 0.08
RRF_K = 60


class Embedder(Protocol):
    """可插拔向量生成器接口（方便无缝切换 DashScope / 硅基流动 / Ollama / 测试 Mock）。"""

    model_name: str
    is_dense_remote: bool

    def embed(self, texts: list[str]) -> list[list[float]]:
        ...


# ==============================================================================
# 1. 文档构造与中英文轻量分词（供 BM25 与本地降级向量复用）
# ==============================================================================

def build_product_document(product: dict[str, Any]) -> str:
    """将商品结构化字段拼成适合 BM25 与语义 Embedding 的统一文档文本。"""
    no_reason = "支持7天无理由退货" if product.get("supports_7day_no_reason") else "不支持7天无理由退货"
    activation = "拆封激活后不可退" if product.get("activation_voids_return") else "常规售后"
    return (
        f"商品编号:{product['product_id']} "
        f"名称:{product['name']} "
        f"品类:{product['category']} "
        f"价格:{product['price']}元 "
        f"参数与卖点:{product['specs']} "
        f"售后:{no_reason} {activation} 质保{product['warranty_days']}天"
    )


def _content_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def tokenize_zh_en(text: str) -> list[str]:
    """轻量中英文混合分词：
    - 英文与数字型号/参数整体保留（如 p002, 100w, pd3.1, macbook, qi2, 40gbps）；
    - 中文抽取连续片段的单字 + 2-gram（如“充电头”-> 充,电,头,充电,电头），
      既能精准匹配参数词，又能自然覆盖中文子串重叠，无需引入重型分词库。
    """
    low = text.lower()
    tokens: list[str] = []

    # 英文/数字/版本号 token
    for m in re.findall(r"[a-z0-9]+(?:\.[a-z0-9]+)*", low):
        tokens.append(m)

    # 中文单字 + 2-gram
    for seg in re.findall(r"[\u4e00-\u9fff]+", low):
        for ch in seg:
            tokens.append(ch)
        for i in range(len(seg) - 1):
            tokens.append(seg[i : i + 2])

    return tokens


# ==============================================================================
# 2. 路 A：手搓 Okapi BM25 词法召回
# ==============================================================================

def compute_bm25_scores(
    query: str,
    documents: list[str],
    k1: float = 1.5,
    b: float = 0.75,
) -> list[float]:
    """对候选商品文档集合计算标准 Okapi BM25 相关性得分。"""
    n_docs = len(documents)
    if n_docs == 0:
        return []

    query_tokens = tokenize_zh_en(query)
    if not query_tokens:
        return [0.0] * n_docs

    doc_token_lists = [tokenize_zh_en(d) for d in documents]
    doc_lens = [len(t) for t in doc_token_lists]
    avgdl = (sum(doc_lens) / n_docs) if n_docs else 1.0
    if avgdl == 0:
        return [0.0] * n_docs

    doc_freqs: Counter[str] = Counter()
    doc_term_counts: list[Counter[str]] = []
    for toks in doc_token_lists:
        cnt = Counter(toks)
        doc_term_counts.append(cnt)
        for term in cnt.keys():
            doc_freqs[term] += 1

    scores: list[float] = []
    unique_query_tokens = list(dict.fromkeys(query_tokens))
    for i in range(n_docs):
        score = 0.0
        dl = doc_lens[i]
        tf_map = doc_term_counts[i]
        for term in unique_query_tokens:
            tf = tf_map.get(term, 0)
            if tf == 0:
                continue
            df = doc_freqs.get(term, 0)
            idf = math.log((n_docs - df + 0.5) / (df + 0.5) + 1.0)
            denom = tf + k1 * (1.0 - b + b * (dl / avgdl))
            score += idf * (tf * (k1 + 1.0)) / denom
        scores.append(round(score, 6))

    return scores


# ==============================================================================
# 3. 路 B：通义 DashScope text-embedding-v3 真向量 + SQLite 缓存 + 本地降级
# ==============================================================================

def cosine_similarity(vec_a: list[float], vec_b: list[float]) -> float:
    if not vec_a or not vec_b or len(vec_a) != len(vec_b):
        return 0.0
    dot = sum(a * b for a, b in zip(vec_a, vec_b))
    norm_a = math.sqrt(sum(a * a for a in vec_a))
    norm_b = math.sqrt(sum(b * b for b in vec_b))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return dot / (norm_a * norm_b)


class OpenAICompatibleEmbedder:
    """对接通义 DashScope text-embedding-v3（OpenAI 兼容 /embeddings 协议）。"""

    is_dense_remote = True

    def __init__(
        self,
        api_key: str,
        base_url: str = DEFAULT_EMBEDDING_BASE_URL,
        model: str = DEFAULT_EMBEDDING_MODEL,
        dimensions: int | None = DEFAULT_EMBEDDING_DIMENSIONS,
    ) -> None:
        self.model_name = f"{model}:{dimensions}" if dimensions else model
        self._model = model
        self._dimensions = dimensions
        self._client = OpenAI(
            api_key=api_key,
            base_url=base_url,
            timeout=6.0,
            max_retries=0,
        )

    def embed(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        kwargs: dict[str, Any] = {
            "model": self._model,
            "input": texts,
            "encoding_format": "float",
        }
        if self._dimensions:
            kwargs["dimensions"] = self._dimensions
        resp = self._client.embeddings.create(**kwargs)
        # 严格按 index 排序，防止接口乱序返回
        ordered = sorted(resp.data, key=lambda item: item.index)
        return [list(item.embedding) for item in ordered]


class LocalFallbackEmbedder:
    """离线零依赖兜底向量器（未配 EMBEDDING_API_KEY 或离线单测时使用，哈希特征向量）。"""

    model_name = "local-char-ngram-v1"
    is_dense_remote = False

    def __init__(self, dim: int = 256) -> None:
        self._dim = dim

    def embed(self, texts: list[str]) -> list[list[float]]:
        vectors: list[list[float]] = []
        for text in texts:
            vec = [0.0] * self._dim
            for tok in tokenize_zh_en(text):
                # 2-gram 与英文词权重高于单字
                weight = 2.0 if len(tok) >= 2 else 1.0
                idx = int(hashlib.md5(tok.encode("utf-8")).hexdigest()[:8], 16) % self._dim
                vec[idx] += weight
            norm = math.sqrt(sum(v * v for v in vec))
            if norm > 0:
                vec = [v / norm for v in vec]
            vectors.append(vec)
        return vectors


def create_default_embedder() -> Embedder:
    """从 .env 读取通义 DashScope 配置；未配置有效 Key 或处于离线测试模式时自动降级到本地向量器。"""
    if os.getenv("EMBEDDING_OFFLINE_ONLY", "").strip().lower() in ("1", "true", "yes"):
        return LocalFallbackEmbedder()
    load_dotenv()
    api_key = os.getenv("EMBEDDING_API_KEY", "").strip()
    if not api_key or api_key == "your_dashscope_api_key_here":
        return LocalFallbackEmbedder()

    base_url = os.getenv("EMBEDDING_BASE_URL", DEFAULT_EMBEDDING_BASE_URL).strip()
    model = os.getenv("EMBEDDING_MODEL", DEFAULT_EMBEDDING_MODEL).strip()
    raw_dim = os.getenv("EMBEDDING_DIMENSIONS", str(DEFAULT_EMBEDDING_DIMENSIONS)).strip()
    dimensions = int(raw_dim) if raw_dim.isdigit() and int(raw_dim) > 0 else None
    return OpenAICompatibleEmbedder(
        api_key=api_key,
        base_url=base_url,
        model=model,
        dimensions=dimensions,
    )


def _ensure_embeddings_table(db_path: Path) -> None:
    with db.get_connection(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS product_embeddings (
                product_id TEXT NOT NULL,
                model TEXT NOT NULL,
                content_hash TEXT NOT NULL,
                vector_json TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (product_id, model)
            )
            """
        )


def _get_or_compute_product_vectors(
    products: list[dict[str, Any]],
    docs: list[str],
    embedder: Embedder,
    db_path: Path,
) -> list[list[float]]:
    """带 content_hash 失效校验的 SQLite 商品向量缓存：商品文案未变则 0 API 调用。"""
    _ensure_embeddings_table(db_path)
    hashes = [_content_hash(d) for d in docs]
    model_key = embedder.model_name

    cached_map: dict[str, tuple[str, list[float]]] = {}
    with db.get_connection(db_path) as conn:
        rows = conn.execute(
            "SELECT product_id, content_hash, vector_json FROM product_embeddings WHERE model = ?",
            (model_key,),
        ).fetchall()
        for r in rows:
            cached_map[r["product_id"]] = (r["content_hash"], json.loads(r["vector_json"]))

    vectors: list[list[float] | None] = [None] * len(products)
    missing_indices: list[int] = []
    missing_docs: list[str] = []

    for i, (prod, chash, doc) in enumerate(zip(products, hashes, docs)):
        hit = cached_map.get(prod["product_id"])
        if hit is not None and hit[0] == chash:
            vectors[i] = hit[1]
        else:
            missing_indices.append(i)
            missing_docs.append(doc)

    if missing_docs:
        fresh_vecs = embedder.embed(missing_docs)
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        to_upsert = []
        for idx, vec in zip(missing_indices, fresh_vecs):
            vectors[idx] = vec
            to_upsert.append(
                (
                    products[idx]["product_id"],
                    model_key,
                    hashes[idx],
                    json.dumps(vec),
                    now,
                )
            )
        with db.get_connection(db_path) as conn:
            conn.executemany(
                """
                INSERT INTO product_embeddings (product_id, model, content_hash, vector_json, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(product_id, model) DO UPDATE SET
                    content_hash = excluded.content_hash,
                    vector_json = excluded.vector_json,
                    updated_at = excluded.updated_at
                """,
                to_upsert,
            )

    return [v or [] for v in vectors]


# ==============================================================================
# 4. RRF 倒数排名融合与对外统一检索入口
# ==============================================================================

def _rrf_fuse(
    bm25_scores: list[float],
    semantic_scores: list[float],
    min_semantic: float,
    k: int = RRF_K,
) -> list[tuple[int, float]]:
    """将 BM25 与语义余弦相似度按 RRF 融合排序，仅保留至少在一路达标的候选索引。"""
    n = len(bm25_scores)
    bm25_ranked = [
        idx for idx, s in sorted(enumerate(bm25_scores), key=lambda x: x[1], reverse=True)
        if s > 0.0
    ]
    sem_ranked = [
        idx for idx, s in sorted(enumerate(semantic_scores), key=lambda x: x[1], reverse=True)
        if s >= min_semantic
    ]

    rrf_map: dict[int, float] = {}
    for rank, idx in enumerate(bm25_ranked, start=1):
        rrf_map[idx] = rrf_map.get(idx, 0.0) + 1.0 / (k + rank)
    for rank, idx in enumerate(sem_ranked, start=1):
        rrf_map[idx] = rrf_map.get(idx, 0.0) + 1.0 / (k + rank)

    return sorted(rrf_map.items(), key=lambda x: x[1], reverse=True)


def retrieve_products_hybrid(
    keyword: str = "",
    max_price: float | None = None,
    in_stock_only: bool = False,
    top_k: int = 5,
    db_path: Path = db.DEFAULT_DB_PATH,
    embedder: Embedder | None = None,
) -> dict[str, Any]:
    """执行三段式 Hybrid RAG：SQL 硬过滤 -> BM25 + 向量双路召回 -> RRF 融合。"""
    # Step 1: SQL 结构化硬过滤（价格、库存 100% 精确）
    candidates = db.filter_products_sql(
        max_price=max_price,
        in_stock_only=in_stock_only,
        db_path=db_path,
    )
    if not candidates:
        return {"mode": "sql_empty", "products": [], "scores": []}

    clean_query = keyword.strip()
    if not clean_query:
        return {
            "mode": "sql_filter_only",
            "products": candidates[:top_k] if top_k > 0 else candidates,
            "scores": [],
        }

    # Step 2A: 词法路 BM25
    docs = [build_product_document(p) for p in candidates]
    bm25_scores = compute_bm25_scores(clean_query, docs)

    # Step 2B: 语义向量路（默认通义 DashScope text-embedding-v3；失败时平滑降级本地向量）
    active_embedder = embedder or create_default_embedder()
    mode = f"hybrid:{active_embedder.model_name}"
    min_sem = MIN_DENSE_COSINE_SCORE if active_embedder.is_dense_remote else MIN_LOCAL_COSINE_SCORE

    try:
        prod_vecs = _get_or_compute_product_vectors(candidates, docs, active_embedder, db_path)
        query_vec = active_embedder.embed([clean_query])[0]
        sem_scores = [round(cosine_similarity(query_vec, pv), 6) for pv in prod_vecs]
    except Exception as exc:
        logging.warning("远程 Embedding 调用失败，自动降级到本地向量召回: %s", exc)
        fallback = LocalFallbackEmbedder()
        mode = f"hybrid_fallback:{fallback.model_name}"
        min_sem = MIN_LOCAL_COSINE_SCORE
        prod_vecs = _get_or_compute_product_vectors(candidates, docs, fallback, db_path)
        query_vec = fallback.embed([clean_query])[0]
        sem_scores = [round(cosine_similarity(query_vec, pv), 6) for pv in prod_vecs]

    # Step 3: RRF 倒数排名融合
    fused = _rrf_fuse(bm25_scores, sem_scores, min_semantic=min_sem)
    top_hits = fused[:top_k] if top_k > 0 else fused

    products_out = [candidates[idx] for idx, _ in top_hits]
    scores_out = [
        {
            "product_id": candidates[idx]["product_id"],
            "name": candidates[idx]["name"],
            "bm25": bm25_scores[idx],
            "semantic": sem_scores[idx],
            "rrf": round(rrf_score, 6),
        }
        for idx, rrf_score in top_hits
    ]

    return {
        "mode": mode,
        "products": products_out,
        "scores": scores_out,
    }
